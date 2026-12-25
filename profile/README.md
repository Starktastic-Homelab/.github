<p align="center">
  <img src="../docs/diagrams/banner.svg" alt="Starktastic Homelab: infrastructure as code. One server, five repositories, 35 workflows, three K3s nodes, 77 apps.">
</p>

<p align="center">
  <a href="https://github.com/Starktastic-Homelab/packer/actions/workflows/build.yml"><img src="https://github.com/Starktastic-Homelab/packer/actions/workflows/build.yml/badge.svg" alt="packer build"></a>
  <a href="https://github.com/Starktastic-Homelab/terraform/actions/workflows/apply.yml"><img src="https://github.com/Starktastic-Homelab/terraform/actions/workflows/apply.yml/badge.svg" alt="terraform apply"></a>
  <a href="https://github.com/Starktastic-Homelab/ansible/actions/workflows/deploy.yml"><img src="https://github.com/Starktastic-Homelab/ansible/actions/workflows/deploy.yml/badge.svg" alt="ansible deploy"></a>
  <a href="https://github.com/Starktastic-Homelab/apps/actions/workflows/refresh.yaml"><img src="https://github.com/Starktastic-Homelab/apps/actions/workflows/refresh.yaml/badge.svg" alt="apps refresh"></a>
</p>

One tower in my home runs a three-node Kubernetes cluster with 62 self-hosted services behind single
sign-on, intrusion detection, automatic TLS and full observability. Every layer is code in one of five
repositories, and the repositories are wired together so that a merged pull request rebuilds whatever
sits below it.

## From image to running apps

<p align="center">
  <img src="../docs/diagrams/delivery-chain.svg" alt="Delivery chain: packer opens a manifest pull request in terraform; terraform's apply sends a repository dispatch to ansible; ansible's deploy installs K3s and Argo CD, which pulls the apps repository.">
</p>

Each repository owns one stage and hands the next stage exactly one thing.

| Repository | Owns | Hands over |
|---|---|---|
| [**packer**](https://github.com/Starktastic-Homelab/packer) | The Debian 13 VM templates: base (VM 900), K3s (VM 901, with the guest GPU driver baked in) and storage (VM 902) | A manifest, as a pull request in terraform |
| [**terraform**](https://github.com/Starktastic-Homelab/terraform) | The K3s VMs (one control plane and two workers) and the storage VM, cloned from the templates | A `repository_dispatch` to ansible |
| [**ansible**](https://github.com/Starktastic-Homelab/ansible) | The Proxmox host, the storage VM, K3s, and the Argo CD bootstrap | A root app pointing at apps, and the kubeconfig as an organization secret |
| [**apps**](https://github.com/Starktastic-Homelab/apps) | Every workload: 15 infrastructure apps and 62 services, reconciled by Argo CD | The running platform |
| [**.github**](https://github.com/Starktastic-Homelab/.github) | This page and the cross-repo contracts | |

The only manual step is the merge. Merging the manifest pull request replaces the three K3s VMs with
clones of the new image, the deploy reinstalls K3s on them, and Argo CD brings back all 77 apps from Git
in four ordered waves.

## Every workflow, one map

<p align="center">
  <img src="../docs/diagrams/workflow-map.svg" alt="Workflow map: all 35 GitHub Actions workflows in the five repositories, grouped by trigger, with the cross-repository links between them.">
</p>

Workflows on the self-hosted runner reach the Proxmox API and the cluster; the runner is itself a VM on
the same host. Terraform's apply and Ansible's deploy take the same maintenance lock, so the two never
run at once. Path filters are left out of the tables below; each repository's README has them.

<details>
<summary><b>packer</b>: 5 workflows</summary>

| Workflow | Runs on | What it does |
|---|---|---|
| `build.yml` | push to `main`, manual | Builds the base, K3s and storage templates, publishes a release, opens the manifest pull request in terraform |
| `validate.yml` | pull request | Validates the Packer templates |
| `i915-compat.yml` | pull request, manual | Checks the guest GPU driver pin against the host pin in ansible |
| `format.yml` | pull request, manual | Formats HCL, YAML, JSON and shell, and commits the result |
| `check-debian-iso.yml` | Fridays 09:00 UTC, manual | Opens a pull request when Debian publishes a new ISO |

</details>

<details>
<summary><b>terraform</b>: 6 workflows</summary>

| Workflow | Runs on | What it does |
|---|---|---|
| `validate-and-plan.yml` | pull request | Runs the tests, plans, saves the plan file under the head commit and comments the plan on the pull request |
| `apply.yml` | pull request closed, manual | Applies the plan saved for the merged head commit under the maintenance lock, and refuses a missing or stale one; dispatches ansible if anything changed; deletes the saved plans |
| `apply-gate.yml` | pull request, and each label change | The required check `Apply gate`: passes for packer's manifest pull request or with the label `apply-approved`; a new push removes the label |
| `drift.yml` | daily 08:00 UTC, manual | Plans against the live state; opens, updates or closes a drift issue |
| `format.yml` | pull request, manual | Formats Terraform, YAML and JSON, and commits the result |
| `readme-images.yml` | pull request that touches Markdown or `docs/diagrams/` | Checks that every image a Markdown file references exists |

</details>

<details>
<summary><b>ansible</b>: 16 workflows</summary>

| Workflow | Runs on | What it does |
|---|---|---|
| `deploy.yml` | dispatch from terraform, push to `main`, manual | Installs the lock tools on the runner, runs the K3s playbook under the maintenance lock, installs Argo CD, copies the fencer token to the storage VM, hands the kubeconfig to terraform and apps |
| `validate.yml` | pull request, manual | Lint, syntax check and the offline test suites |
| `i915-compat.yml` | pull request, manual | Checks the host GPU driver pin against the guest pin in packer, and builds the host driver against the pinned kernel; can call `i915-acceptance.yml` |
| `format.yml` | pull request | Formats YAML and JSON, and commits the result |
| `i915-sriov-upgrade.yml` | push that changes the host driver or kernel pin, manual | Takes the maintenance lock, installs the host GPU driver, pins the kernel, then reboots the host; post-reboot acceptance releases the lock |
| `proxmox-backup.yml` | push that changes the backup role, manual | Deploys the host-side backup |
| `proxmox-guest-startup.yml` | push that changes the startup role, manual | Sets guest boot order and the host's crash behaviour |
| `ser2net.yml` | push that changes the ser2net role, manual | Deploys the Zigbee serial bridge |
| `i915-acceptance.yml` | manual, or called | Proves GPU acceleration works on the running stack or after a reboot |
| `deploy-preflight.yml` | manual | Read-only check of the deployment token's Proxmox visibility and sealed-secret recovery |
| `storage.yml` | dispatch from apps, hourly, push that changes the storage role, manual | Reconciles the storage VM from the retained-volume inventory |
| `storage-expiry.yml` | daily 10:05 UTC, manual | Deletes removed volumes once their quarantine is over |
| `storage-bridge.yml` | push that changes the bridge role, manual | Adds the storage bridge on the Proxmox host |
| `proxmox-workflow-dispatch.yml` | push that changes the timer role, manual | Installs the host timers that dispatch the storage workflows as a backstop |
| `proxmox-zfs-trim.yml` | push that changes the trim role, manual | Installs the weekly ZFS trim timer on the host |
| `proxmox-node-exporter.yml` | push that changes the node-exporter role, manual | Installs node-exporter on the Proxmox host |

</details>

<details>
<summary><b>apps</b>: 7 workflows</summary>

| Workflow | Runs on | What it does |
|---|---|---|
| `validate-and-diff.yml` | pull request | Lint, schema validation, policy checks, and an Argo CD diff preview as a comment |
| `refresh.yaml` | push to `main`, manual | Tells Argo CD to refresh the apps a commit touched; it never syncs |
| `format.yaml` | pull request | Formats YAML, JSON and shell, and commits the result |
| `image-scan.yml` | Mondays 06:00 UTC, manual | Scans the referenced container images with Trivy and uploads the results to the Security tab |
| `jellyfin-plugins.yaml` | daily 04:17 UTC, push to `main`, manual | Reads the installed Jellyfin plugins from the cluster; opens a pull request when `plugins.yaml` drifts and an issue when a hand-updated plugin has a newer build |
| `readme-images.yml` | pull request that touches Markdown or `docs/diagrams/` | Checks that every image a Markdown file references exists |
| `storage-dispatch.yaml` | push that changes the retained-volume inventory | Dispatches `storage-changed` to ansible so the storage VM reconciles now |

</details>

<details>
<summary><b>.github</b>: 1 workflow</summary>

| Workflow | Runs on | What it does |
|---|---|---|
| `readme-images.yml` | pull request that touches Markdown or `docs/diagrams/` | Checks that every image a Markdown file references exists |

</details>

## The platform

<p align="center">
  <img src="../docs/diagrams/platform.svg" alt="Platform layers on one host: 62 services, the cluster platform delivered by Argo CD, six Proxmox VMs (the three K3s nodes and the storage VM among them) with three templates, and the hardware.">
</p>

| Component | What it is |
|---|---|
| **CPU** | Intel Core i7-12700K (12 cores, 20 threads) |
| **Memory** | 128 GB DDR4 |
| **GPU** | Intel UHD 770 split into seven SR-IOV virtual functions; each K3s worker gets one for transcoding and inference |
| **Hypervisor** | Proxmox VE on a mirrored pair of SSDs |
| **VM disks** | NVMe |
| **NAS** | TrueNAS in a VM with the disk controller passed through: 8× 14 TB HDD in two RAIDz1 pools |
| **Cluster storage** | Retained block volumes from a storage VM over iSCSI (ADR 0017), plus NFS from TrueNAS at `10.9.8.30` |
| **Network** | Management VLAN `10.9.9.0/24` and services VLAN `10.9.8.0/24`; every K3s VM has a NIC in each |
| **Kubernetes** | K3s v1.37 on three VMs: one control plane behind a kube-vip address, two workers |

## What is unusual here

- **The plan that was reviewed is the plan that runs.** `validate-and-plan.yml` saves the plan file of each
  head commit, and an ordinary merge applies the file of the merged commit and no other. A merge needs the
  `Apply gate` check: packer's manifest pull request passes by itself, any other needs the label
  `apply-approved`. Only the destroy mode and a manual run plan again.
- **Drift becomes an issue.** A daily plan against the live state opens an issue when the two differ and
  closes it when they agree again.
- **A GPU driver gate in two repositories.** The guest driver lives in the image and the host driver on
  Proxmox. Both repositories run the same checker on every pull request, each reading the other's pin,
  so an incompatible pair cannot merge.
- **Ordered bring-up from nothing.** Argo CD RollingSync deploys CRDs, then the foundation, then
  controllers, then services, so an empty cluster converges without hand-holding.
- **Secrets work on the first sync.** Ansible seeds the Sealed Secrets key before Argo CD starts, so the
  encrypted secrets already in Git decrypt immediately.
- **One lock for disruptive work.** Applies, deploys, storage reconciles, the host GPU driver upgrade and node
  retirement share a maintenance lock on the runner.
- **Backups that leave the building.** Volumes replicate to an encrypted USB pool, restic sends them
  off-site every night, and healthchecks.io watches every run. The
  [restore paths](https://github.com/Starktastic-Homelab/ansible/blob/main/docs/backup-and-restore.md) are
  written down.
- **Decisions are written down too.** 22 architecture decision records live in
  [apps/docs/adr](https://github.com/Starktastic-Homelab/apps/tree/main/docs/adr).

---

<p align="center">
  <b>Ben Faingold</b> · Senior DevOps Engineer<br>
  <sub>Product logos in the diagrams are trademarks of their owners and are used only to label the components.</sub>
</p>
