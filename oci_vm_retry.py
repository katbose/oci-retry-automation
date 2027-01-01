"""Provision one OCI VM using an account-specific target and credentials."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

import oci

SHAPE = "VM.Standard.A1.Flex"
DEFAULT_RETRY_SECONDS = 60
THROTTLE_SECONDS = 180
HARDENING = """#cloud-config
disable_root: true
ssh_pwauth: false
package_update: true
package_upgrade: true
write_files:
  - path: /etc/ssh/sshd_config.d/00-oci-vm.conf
    owner: root:root
    permissions: '0644'
    content: |
      PermitRootLogin no
      PasswordAuthentication no
      KbdInteractiveAuthentication no
runcmd:
  - [sh, -ec, '/usr/sbin/sshd -t && systemctl reload ssh']
"""

def read_target(name, settings):
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,50}-vm", name):
        raise ValueError("Invalid VM target")
    target = json.loads((Path(__file__).parent / "targets" / (name + ".json")).read_text())
    if hashlib.sha256(settings["tenancy"].encode("ascii")).hexdigest() != target["tenancy_sha256"]:
        raise ValueError("Unexpected tenancy")
    if not 50 <= target["boot_gb"] <= 200:
        raise ValueError("Invalid boot volume")
    if target.get("retry_window_minutes", 0) not in (0, 25):
        raise ValueError("Invalid retry window")
    interval = target.get("retry_interval_seconds", DEFAULT_RETRY_SECONDS)
    if type(interval) is not int or not 60 <= interval <= 900:
        raise ValueError("Invalid retry interval")
    return target


def find_instance(compute, compartment, name):
    current = oci.pagination.list_call_get_all_results(
        compute.list_instances, compartment, display_name=name,
        retry_strategy=oci.retry.NoneRetryStrategy(),
    ).data
    live = [item for item in current if item.lifecycle_state != "TERMINATED"]
    if len(live) > 1:
        raise ValueError("Multiple matching instances. Review in OCI.")
    return live[0] if live else None


def launch_window(compute, details, minutes, interval):
    """Recheck inventory before each launch. Only retry explicit capacity or throttle errors."""
    deadline = time.monotonic() + minutes * 60
    attempt = 0
    while True:
        started = time.monotonic()
        if attempt and started >= deadline:
            break
        attempt += 1
        launching = False
        try:
            instance = find_instance(compute, details.compartment_id, details.display_name)
            if instance:
                return instance
            if minutes and time.monotonic() >= deadline:
                break
            launching = True
            print(f"Launch attempt {attempt} for {details.display_name}.", flush=True)
            instance = compute.launch_instance(
                details, opc_retry_token=str(uuid.uuid4()),
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ).data
            print("Oracle accepted the launch.", flush=True)
            return instance
        except oci.exceptions.ServiceError as error:
            message = (error.message or "").lower()
            if error.status == 429:
                next_try = time.monotonic() + max(THROTTLE_SECONDS, interval)
                reason = "rate limit"
            elif launching and ("out of host capacity" in message or "out of capacity" in message):
                next_try = started + interval
                reason = "insufficient host capacity"
            else:
                raise
            print(f"Oracle deferred the attempt ({error.status}, {reason}).", flush=True)
        now = time.monotonic()
        if next_try >= deadline or now >= deadline:
            break
        time.sleep(max(0, next_try - now))
    print("Retry window ended. The next scheduled run will recheck Oracle.", flush=True)
    return None


def main():
    mode = os.environ["OCI_VM_MODE"]
    if mode not in {"check", "launch"}:
        raise ValueError("Unknown workflow mode")
    settings = json.loads(os.environ["OCI_VM_CONFIG"])
    name = os.environ["OCI_VM_NAME"]
    target = read_target(name, settings)
    public_key = settings["ssh_public_key"].strip()
    if not public_key.startswith("ssh-ed25519 ") or any(x in public_key for x in "\n\r"):
        raise ValueError("Expected the dedicated SSH public key")
    config = {k: settings[k] for k in ("tenancy", "user", "fingerprint")}
    config.update(region=target["region"], key_content=os.environ["OCI_VM_KEY"])
    oci.config.validate_config(config)
    compute = oci.core.ComputeClient(config, timeout=(10, 35))
    network = oci.core.VirtualNetworkClient(config, timeout=(10, 25))
    compartment = settings["compartment"]
    subnet = network.get_subnet(settings["subnet"]).data
    if (subnet.compartment_id != compartment or subnet.display_name != target["subnet_name"]
            or subnet.lifecycle_state != "AVAILABLE"):
        raise ValueError("Unexpected subnet")
    image = compute.get_image(settings["image"]).data
    if (image.operating_system != "Canonical Ubuntu"
            or image.operating_system_version != "24.04"
            or "aarch64" not in image.display_name.lower()):
        raise ValueError("Expected the pinned Ubuntu 24.04 Arm image")
    if mode == "check":
        instance = find_instance(compute, compartment, name)
        if instance is None:
            print("OCI verified the target subnet, image and empty instance inventory.")
            return
    else:
        models = oci.core.models
        details = models.LaunchInstanceDetails(
            availability_domain=target["availability_domain"],
            compartment_id=compartment,
            display_name=name,
            shape=SHAPE,
            shape_config=models.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12),
            source_details=models.InstanceSourceViaImageDetails(
                image_id=image.id, boot_volume_size_in_gbs=target["boot_gb"]
            ),
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=subnet.id, display_name=target["vnic_name"],
                assign_public_ip=True, hostname_label=name
            ),
            metadata={
                "ssh_authorized_keys": public_key,
                "user_data": base64.b64encode(HARDENING.encode()).decode("ascii"),
            },
            instance_options=models.InstanceOptions(are_legacy_imds_endpoints_disabled=True),
            freeform_tags={"workload": name},
        )
        instance = launch_window(
            compute, details, target.get("retry_window_minutes", 0),
            target.get("retry_interval_seconds", DEFAULT_RETRY_SECONDS),
        )
        if instance is None:
            return
    if (instance.shape != SHAPE or instance.availability_domain != target["availability_domain"]
            or instance.shape_config.ocpus != 2 or instance.shape_config.memory_in_gbs != 12):
        raise ValueError("Existing instance does not match the requested configuration")
    if mode == "launch":
        for _ in range(12):
            if instance.lifecycle_state != "PROVISIONING":
                break
            time.sleep(15)
            instance = compute.get_instance(instance.id).data
    print(f"{name}: {instance.lifecycle_state}")
    if instance.lifecycle_state == "RUNNING" and mode == "launch":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("running=true\n")

if __name__ == "__main__":
    try:
        main()
    except oci.exceptions.ServiceError as error:
        print(f"OCI {error.operation_name} failed ({error.status}, {error.code}).", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print(f"Provisioning check failed: {type(error).__name__}.", file=sys.stderr)
        sys.exit(1)
