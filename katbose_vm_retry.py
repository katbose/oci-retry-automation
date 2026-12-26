"""Provision exactly one katbose-vm from the separate Hyderabad VCN."""
import base64
import hashlib
import json
import os
import sys
import time
import uuid

import oci

REGION = "ap-hyderabad-1"
TENANCY_SHA256 = "a361f5fac0985e29b6063e76bb3c436069fc13762b0854a2201e01e5b8529fa6"
AD = "ilTs:AP-HYDERABAD-1-AD-1"
NAME = "katbose-vm"
SHAPE = "VM.Standard.A1.Flex"
VOLUME_GB = 180
HARDENING = """#cloud-config
disable_root: true
ssh_pwauth: false
package_update: true
package_upgrade: true
write_files:
  - path: /etc/ssh/sshd_config.d/00-katbose.conf
    owner: root:root
    permissions: '0644'
    content: |
      PermitRootLogin no
      PasswordAuthentication no
      KbdInteractiveAuthentication no
runcmd:
  - [sh, -ec, '/usr/sbin/sshd -t && systemctl reload ssh']
"""

def main():
    mode = os.environ["KATBOSE_VM_MODE"]
    if mode not in {"check", "launch"}:
        raise ValueError("Unknown workflow mode")
    settings = json.loads(os.environ["KATBOSE_VM_CONFIG"])
    if hashlib.sha256(settings["tenancy"].encode("ascii")).hexdigest() != TENANCY_SHA256:
        raise ValueError("Unexpected tenancy")
    public_key = settings["ssh_public_key"].strip()
    if not public_key.startswith("ssh-ed25519 ") or any(x in public_key for x in "\n\r"):
        raise ValueError("Expected the dedicated SSH public key")
    config = {k: settings[k] for k in ("tenancy", "user", "fingerprint")}
    config.update(region=REGION, key_content=os.environ["KATBOSE_VM_KEY"])
    oci.config.validate_config(config)
    compute = oci.core.ComputeClient(config, timeout=(10, 35))
    network = oci.core.VirtualNetworkClient(config, timeout=(10, 25))
    compartment = settings["compartment"]
    subnet = network.get_subnet(settings["subnet"]).data
    if (subnet.compartment_id != compartment or subnet.display_name != "katbose-subnet"
            or subnet.lifecycle_state != "AVAILABLE"):
        raise ValueError("Unexpected subnet")
    image = compute.get_image(settings["image"]).data
    if (image.operating_system != "Canonical Ubuntu"
            or image.operating_system_version != "24.04"
            or "aarch64" not in image.display_name.lower()):
        raise ValueError("Expected the pinned Ubuntu 24.04 Arm image")
    current = oci.pagination.list_call_get_all_results(
        compute.list_instances, compartment, display_name=NAME
    ).data
    live = [item for item in current if item.lifecycle_state != "TERMINATED"]
    if len(live) > 1:
        raise ValueError("Multiple matching instances. Review in OCI.")
    if live:
        instance = live[0]
    elif mode == "check":
        print("OCI verified the target subnet, image and empty instance inventory.")
        return
    else:
        models = oci.core.models
        details = models.LaunchInstanceDetails(
            availability_domain=AD,
            compartment_id=compartment,
            display_name=NAME,
            shape=SHAPE,
            shape_config=models.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12),
            source_details=models.InstanceSourceViaImageDetails(
                image_id=image.id, boot_volume_size_in_gbs=VOLUME_GB
            ),
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=subnet.id, display_name="katbose-vnic",
                assign_public_ip=True, hostname_label="katbose-vm"
            ),
            metadata={
                "ssh_authorized_keys": public_key,
                "user_data": base64.b64encode(HARDENING.encode()).decode("ascii"),
            },
            instance_options=models.InstanceOptions(are_legacy_imds_endpoints_disabled=True),
            freeform_tags={"workload": NAME},
        )
        try:
            instance = compute.launch_instance(
                details, opc_retry_token=str(uuid.uuid4()),
                retry_strategy=oci.retry.NoneRetryStrategy()
            ).data
        except oci.exceptions.ServiceError as error:
            message = error.message.lower()
            if "out of host capacity" in message or "out of capacity" in message or error.status == 429:
                print(f"Oracle deferred the launch ({error.status}). Next scheduled run will retry.")
                return
            raise
        print("Oracle accepted the launch.")
    if (instance.shape != SHAPE or instance.availability_domain != AD
            or instance.shape_config.ocpus != 2 or instance.shape_config.memory_in_gbs != 12):
        raise ValueError("Existing instance does not match the requested configuration")
    if mode == "launch":
        for _ in range(12):
            if instance.lifecycle_state != "PROVISIONING":
                break
            time.sleep(15)
            instance = compute.get_instance(instance.id).data
    print(f"{NAME}: {instance.lifecycle_state}")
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
