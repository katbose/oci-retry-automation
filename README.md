# OCI retry automation

## katbose-vm

The personal VM workflow uses `VM.Standard.A1.Flex` in Hyderabad AD-1 with 2 OCPUs, 12 GB RAM, Ubuntu 24.04 Arm and a 180 GB boot volume. It uses the dedicated `katbose-vm` compartment and the `katbose-subnet` subnet in `katbose-vcn`. OCI creates the primary interface `katbose-vnic` at launch.

The workflow checks for an existing instance before attempting a launch. GitHub schedules it at minutes 00, 15, 30 and 45. The schedule and manual launches require `KATBOSE_VM_RETRY_ENABLED=true`. The manual **check** mode validates the subnet, image and current instance without launching. Store the scoped OCI configuration and signing key in `KATBOSE_VM_CONFIG` and `KATBOSE_VM_KEY`. GitHub disables this workflow after OCI confirms the instance is running. Confirm the VM is reachable via the approved SSH path and verify the first-boot security settings before installing applications.

Each launch run checks for an existing VM before every attempt. The katbose-vm target uses a five-minute interval for up to 25 minutes because Oracle rate-limited every second launch at one-minute intervals. HTTP 429 starts a fresh pause of at least three minutes or the configured interval, whichever is longer. An accepted launch ends the launch loop and the runner checks the instance state. The workflow allows only one active run per VM. The next quarter-hour check can fall inside a running window.

The [AWS backup timer](backup-scheduler/katbose-vm.yml) checks the same quarter-hour slots in Asia/Kolkata. It uses the existing repository-scoped GitHub Actions token in Mumbai Parameter Store and explicitly dispatches `mode=launch` when the workflow is active and the slot is uncovered. A backup run appears as `workflow_dispatch`. The function logs the run URL under `/aws/lambda/katbose-vm-backup-trigger`. Disabling the GitHub workflow stops dispatches. The AWS schedule is managed separately by the `katbose-vm-github-schedule-backup` stack.

## Adding a separate OCI account

For each eligible account, add one `targets/<name>-vm.json` based on the Hyderabad example. Set its own home region, availability domain, subnet, VNIC, boot size and SHA-256 of the tenancy OCID. The shared runner checks the tenancy before calling OCI. It supports the 2 OCPU, 12 GB A1 profile on Ubuntu 24.04 Arm.

Copy `.github/workflows/katbose-vm-retry.yml` to `<name>-vm-retry.yml` and replace the target, display name, concurrency group, enable flag and both secret references. Use a dedicated OCI identity and a fresh pair of secrets. The config JSON requires `tenancy`, `user`, `fingerprint`, `compartment`, `subnet`, `image` and `ssh_public_key`. Store only the OCI signing key in the second secret. Keep the private SSH key on the operator's PC. Run **check** on main before enabling the account's launch flag. A separate AWS fallback requires separate resource names, an explicit workflow path and an approved repository token.

## WACRM

The WACRM server is running. Both WACRM workflows and the AWS WACRM timer are disabled. The following instructions describe the original setup.

This repository schedules retries for `rgss-wacrm-stack` in Oracle Resource Manager. It verifies that a Terraform plan creates exactly one `rgss-wacrm` instance with `VM.Standard.A1.Flex`, 2 OCPUs, 12 GB of RAM, and a 150 GB boot volume in Mumbai AD-1. It submits the Apply against that specific plan. Terraform owns the state throughout.

The WACRM A1 retry workflow uses the tutorial’s native `*/15 * * * *` schedule at minutes 00, 15, 30 and 45 of each hour. Each run has a 25-minute retry window, with 60 seconds between checks and a 180-second pause after an Oracle HTTP 429. Runs queue behind one another. The workflow checks Oracle's job history before submitting a job and waits for active jobs to finish. If a Plan or Apply outlasts the window, the next run resumes from Oracle's job history. A blocking error fails the current run. The next scheduled run checks the stack again. When Oracle verifies the VM is `RUNNING`, Gmail sends its OCID and any public IP assigned to its primary VNIC. The workflow disables itself after Gmail accepts the message. If Gmail fails, the next scheduled run retries the alert. GitHub can delay scheduled runs and disables schedules in public repositories after 60 days without repository activity. [GitHub scheduling rules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## Run and monitor

When provisioning is needed, open **Actions → WACRM A1 retry** and use **Enable workflow** to resume the timer. **Run workflow** starts a provisioning window immediately. Use **Disable workflow** to pause it. [Scheduled run history](https://github.com/katbose/oci-retry-automation/actions/workflows/oci-sniper.yml?query=event%3Aschedule)

For diagnostics, open **Actions → Retry WACRM on Oracle Cloud → Run workflow**. Choose `check` for a read-only stack check or `email-check` to verify Gmail authentication.

## Backup schedule

The [AWS backup template](backup-scheduler/template.yml) checks the existing GitHub workflow at minutes 00, 15, 30 and 45 in India Standard Time. It requests a run only when the workflow is active and no run is active or already recorded for that slot. GitHub’s concurrency group serializes provisioning if a native run arrives late. Backup launches appear as `workflow_dispatch` in Actions. AWS logs record the run URL when GitHub returns it.

The backup requires a fine-grained GitHub token scoped to this repository, with **Actions → Read and write**. Store it in Mumbai Parameter Store as the Standard SecureString `/wacrm/backup/github-actions-token`. AWS uses this token to call GitHub. The WACRM workflow uses its existing Oracle and Gmail secrets in GitHub. Renew the token before expiration to keep the backup working.

Set the Actions repository variable `WACRM_STACK_COMPARTMENT` to the OCID of the compartment that holds the Resource Manager stack. Leave it empty for a stack in the tenancy's root compartment. The workflow creates and verifies the WACRM VM in the root compartment in either case.

The workflow reads `WACRM_OCI_KEY`, `WACRM_OCI_USER`, `WACRM_OCI_TENANCY`, and `WACRM_OCI_FINGERPRINT` from encrypted Actions secrets. The signing identity is separate from the local retry runner. Keep the signing key and OCI profile out of commits, logs, and artifacts.

## Gmail alert

Create a Google app password on an eligible account with 2-Step Verification. Add the Gmail address as `WACRM_SMTP_USER` and the app password as `WACRM_SMTP_PASSWORD` in this repository's Actions secrets. The alert goes to that same Gmail address. Run the workflow in `email-check` mode to verify Gmail authentication without sending email or contacting Oracle. [Google app passwords](https://support.google.com/accounts/answer/185833) · [Repository Actions secrets](https://github.com/katbose/oci-retry-automation/settings/secrets/actions)

The workflow uses a standard `ubuntu-latest` runner with a 35-minute job timeout and caches Python package downloads between provisioning runs. Standard GitHub-hosted runners are free for public repositories. [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)

The approach was informed by Ghost Dev’s retry tutorial. Oracle Resource Manager applies the plan already associated with this stack. [Tutorial and source](https://www.ghostdevexplains.com/blog/oracle-cloud-out-of-host-capacity-fix) · [Oracle plan-based Apply](https://docs.oracle.com/en-us/iaas/Content/ResourceManager/Tasks/create-job-apply.htm)
