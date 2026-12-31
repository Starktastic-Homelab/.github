# Starktastic Homelab: system overview

Cross-repo guide. It lives in the `.github` repo and is symlinked as `~/Projects/homelab/CLAUDE.md`, so it
loads for every repo under that folder; each repo's own `CLAUDE.md` has its commands and gotchas.
`profile/README.md` is the public, human-readable overview; keep it consistent with this file.

## Repos

| Repo | Does | What `main` triggers |
|---|---|---|
| `packer` | Debian 13 Proxmox templates: 900 (base), 901 (k3s) and 902 (storage) | push → real build (`build.yml`) |
| `terraform` | K3s VMs and the storage VM, cloned from the templates | PR merge → apply (`apply.yml`), gated by the check `Apply gate` |
| `ansible` | Proxmox host, storage VM, K3s, ArgoCD bootstrap | push or dispatch → full deploy (`deploy.yml`); storage paths or `storage-changed` → storage reconcile (`storage.yml`) |
| `apps` | ArgoCD GitOps workloads | ArgoCD pulls `main`; push → refresh (`refresh.yaml`) and Jellyfin plugin sync (`jellyfin-plugins.yaml`) |
| `.github` | Org profile, diagrams, this file, shared Claude settings | PR → README image check (`readme-images.yml`) |

## Trigger chain

1. packer `build.yml` (push to `main`, `workflow_dispatch`) builds the base, k3s and storage templates,
   publishes a release and opens one PR `packer-build-<run>` in terraform. It carries the `k3s` and
   `storage` entries of `packer-manifest.json`; a failed build keeps its old entry. There is no dispatch here.
2. Someone merges that PR (or any terraform PR). terraform `apply.yml` (`pull_request: closed`)
   applies the saved plans of the k3s root and `storage/` and, if the k3s root's apply changed anything, sends
   `repository_dispatch` event `infrastructure-changed` with payload key `drained_nodes` to ansible. A
   `storage/` change alone sends nothing (`apply.yml` "Apply the storage root"). A PR may change both roots only for a
   joint rebuild (`generation` + 1 on the `packer-build-<run>` PR): one run replaces the storage VM, then the k3s VMs.
3. ansible `deploy.yml` (`repository_dispatch: infrastructure-changed`, push, `workflow_dispatch`) installs the
   lock tools on VM300, runs `k3s.yml`, prepares the storage VM if it is new (`storage-pending.yml`), installs ArgoCD with a root app on apps `bootstrap/`, copies the fencer
   token and CA to the storage VM (job `fencer-token`), and rewrites the org secret `KUBECONFIG_RAW` for terraform
   and apps.
4. ArgoCD reconciles apps `main` through RollingSync; apps `refresh.yaml` refreshes touched apps on push.

Storage VM (ADR 0017): apps `storage-dispatch.yaml` sends `repository_dispatch` event `storage-changed` to
ansible when `retained-volumes.json` changes on `main`. ansible `storage.yml` reconciles the storage VM on that
event, hourly (`5 * * * *`), on push and on `workflow_dispatch`; `storage-expiry.yml` runs daily (`5 10 * * *`).
GitHub drops most scheduled runs, so a pve timer (`roles/proxmox_workflow_dispatch`) dispatches both as a backstop.

Side channels: packer and ansible `i915-compat.yml` read each other's i915 pins from `main`; terraform
`drift.yml` (daily), packer `check-debian-iso.yml` (weekly) and apps `jellyfin-plugins.yaml` (daily) open
issues and PRs; ansible `i915-sriov-upgrade.yml` takes the maintenance lock (`ansible-i915-upgrade`) and reboots
the Proxmox host when the host pin changes; the lock stays held until post-reboot `i915-acceptance.yml` starts.

**Docs-only commits start nothing live** in packer, terraform and ansible. Docs means Markdown files (`*.md`,
any folder) and `docs/`. packer `build.yml` and ansible `deploy.yml` path-ignore them on push; terraform
`apply.yml` still runs on the merge, but `check-conditions` reads the PR's file list and applies nothing unless
the drain or destroy box is ticked (cleanup still deletes the saved plan). PR checks (`validate.yml`,
`validate-and-plan.yml`, `apply-gate.yml`, `readme-images.yml`) still run on docs, and a docs-only terraform PR
still needs the label `apply-approved`. A commit that also touches anything else is live; `[skip ci]` still skips
it.

## Contract index

| Contract | Producer | Consumer |
|---|---|---|
| Image manifest | packer `build-k3s.pkr.hcl`, `config.pkr.hcl`, `scripts/merge-manifest.sh`, `.github/workflows/build.yml` | terraform `packer-manifest.json`, `.github/workflows/{apply,validate-and-plan,drift}.yml`, `variables.tf`, `scripts/maintenance_apply.py` (reads `variables.base_vm_name`), `scripts/check_clone_source.py`; the `k3s` entry's `vm_name` is the k3s replace trigger and the template name check |
| k3s image | packer `variables.pkr.hcl` `k3s_vm_id` (901, built by `build-k3s.pkr.hcl`) | terraform `terraform.tfvars` `k3s_template_vmid`; pinned there, not read from the manifest's `artifact_id` as the storage image is; `scripts/check_clone_source.py` checks that its PVE name equals `base_vm_name`; `scripts/maintenance_apply.py` (reads `k3s_template_vmid` from `terraform.tfvars` as a bare integer) |
| Apply gate and saved plan key | packer `.github/workflows/build.yml` (branch `packer-build-<run>`, one commit that changes only `packer-manifest.json`); terraform `.github/workflows/validate-and-plan.yml` (plan saved under S3 `pr-<n>/<head sha>/`) | terraform `.github/workflows/apply-gate.yml` (check `Apply gate`: a packer-class PR, or the label `apply-approved`), `.github/workflows/apply.yml` and `scripts/apply_preflight.py` (apply the plan of the merged head commit and no other; refuse a stale one), branch protection of `main` |
| Apply → deploy dispatch | terraform `.github/workflows/apply.yml`, `scripts/maintenance_apply.py` | ansible `.github/workflows/deploy.yml`, `k3s.yml` |
| Lock operation and stages (`terraform-joint`, `applying-k3s`) | terraform `scripts/maintenance_apply.py` | ansible `docs/maintenance-lock-release.md` |
| VM tags, SSH address | terraform `main.tf`, `modules/vm/main.tf`, `storage/main.tf`, written by bpg `tags` and `initialization.ip_config` | ansible `inventory/proxmox.yml` (tag groups, including `storage`; `ansible_host` from `proxmox_ipconfig0`) |
| Maintenance lock | ansible `scripts/maintenance_lock.py` | terraform `.github/workflows/{apply,validate-and-plan}.yml`, `scripts/maintenance_apply.py`; ansible `.github/workflows/{deploy,storage,storage-expiry,validate,i915-sriov-upgrade,i915-acceptance}.yml`, `scripts/lock.sh`, `roles/k3s_node_retirement/`, `roles/storage_vm/tasks/lock-verify.yml` |
| Person's lock tools (argument order, operation prefix `storage-cutover:`, printed lines, install paths) | ansible `scripts/lock.sh` and `scripts/maintenance_lock.py`, copied by `.github/workflows/deploy.yml` (step `Install the lock tools on the runner host`) to `/var/lib/homelab-maintenance/bin/` on VM300 unless a lock is held; `roles/k3s_common/files/watch.sh`, installed on the masters as `/usr/local/sbin/cutover-watch.sh` | apps `docs/runbooks/storage-vm-{cutover,crashed-create,readonly-fs,restore,upgrade-held}.md`; ansible `docs/maintenance-lock-release.md`, `.github/workflows/storage.yml` (adopts the operation `storage-cutover:storage-restore`) |
| `KUBECONFIG_RAW` | ansible `.github/workflows/deploy.yml` (`handoff` job) | terraform `.github/workflows/apply.yml`; apps `.github/workflows/{refresh,jellyfin-plugins}.yaml` |
| i915 pins and checker | packer `debian.auto.pkrvars.hcl`; ansible `group_vars/proxmox_hosts/i915_sriov.yml` (driver and host kernel pin; the pin is Renovate-tracked from the Proxmox apt repo, `deb` datasource, and PR check `Build the host driver against the pinned kernel` builds the driver against its headers) | the other repo's `.github/workflows/i915-compat.yml`; `scripts/i915_compat.py` + test, byte-identical in both |
| Storage image | packer `build-storage.pkr.hcl` manifest (`storage` entry: `artifact_id`, `custom_data.vm_name`), `scripts/storage.sh` (the package set; restic baked in at `/usr/bin/restic`) | terraform `scripts/storage_template_env.sh` (`storage_template_vmid`, `storage_template_name`), `scripts/check_clone_source.py`; ansible `roles/storage_vm/tasks/main.yml` (`Find restic`, `Install restic`: installs restic only when the image lacks it) |
| Storage root disk | packer `source-base.pkr.hcl` `disks` (`disk_size`) | terraform `storage/main.tf` `virtio0` (`size`); must be equal, or the clone moves, grows or fails part-way; `scripts/check_clone_source.py` checks it at create |
| Retained inventory (schema, id pattern, claim rule, target IQN prefix) | apps `infrastructure/base-configs/files/retained-volumes.json`, `scripts/check-retained-inventory.py` (`ID_PATTERN`), `templates/globals.yaml` (`storageTargetIqnPrefix`), `.github/workflows/storage-dispatch.yaml` | ansible `roles/storage_vm/files/homelab_storage/{inventory,lio}.py` (`inventory.py` `ID_PATTERN`, equal to apps'), `storage.yml` (`storage-changed` dispatch); apps `infrastructure/base-configs/templates/retained-volumes.yaml` |
| Storage VM data-disk sizes | terraform `storage/terraform.tfvars` (`data_disks`: `size`, `serial` = VG) | apps `scripts/check-retained-inventory.py` (reads terraform `main`) |
| Startup order | terraform `storage/terraform.tfvars` (`vm_id`) | ansible `group_vars/proxmox_hosts/guest_startup.yml` (`proxmox_guest_startup` key `"101"`) |
| Guest auto-start retry | terraform `modules/vm/main.tf` (`on_boot`), `storage/main.tf` (bpg's default `on_boot`) | ansible `roles/proxmox_guest_startup/` (`homelab-guest-autostart.service` on pve: once per boot it starts a guest with `onboot` set that is stopped and not locked, and gives up after 30 min), `roles/proxmox_backup/files/homelab-backup.py` (the hourly health check reports a guest with `onboot` set that is not running) |
| Storage bridge | ansible `roles/proxmox_storage_bridge/` (`proxmox_storage_bridge_name`) | terraform `storage/terraform.tfvars` (`storage_bridge`), `terraform.tfvars` (`storage_nic.bridge`) |
| Storage network addresses | terraform `storage/terraform.tfvars` (`storage_ipv4`), `terraform.tfvars` (`storage_nic`) | ansible `group_vars/storage/storage_vm.yml` (`storage_vm_bridge_address` equals `storage_ipv4`; `storage_vm_workers` reads the worker `proxmox_ipconfigN` inside `storage_vm_bridge_subnet`); apps `templates/globals.yaml` (`storagePortal`), `services/operations/kube-prometheus-stack/manifests/storage-vm.yaml` (scrape target, checked by `scripts/check-alert-policy.py`) |
| Fencer credential | apps `infrastructure/system/democratic-csi/manifests/storage-fencer.yaml` (`storage-fencer-token` Secret) | ansible `roles/storage_vm/tasks/fencer-token.yml` (copies the token and CA to `/etc/storage-fencer/`), run by `.github/workflows/deploy.yml` (job `fencer-token`, playbook `storage-fencer-token.yml`) after every deploy and by `storage.yml` on every reconcile |
| Storage VM delete guard | apps `infrastructure/system/democratic-csi/manifests/values.yaml` (`csiDriver.name`); terraform `main.tf` (tag `k3s`, VM name = node name) | terraform `scripts/storage_delete_guard.py`, called by `scripts/maintenance_apply.py` before it deletes the storage VM |
| Fencer gauges and reason strings | ansible `roles/storage_vm/files/homelab_storage/fencer.py` (`storage_fencer_refusing{node,reason}`, `storage_hold_fence`), `fence_policy.py` (the reason set) | apps `services/operations/kube-prometheus-stack/manifests/storage-vm.yaml` (`StorageFencerRefusing`, `StorageHoldFence`), `scripts/check-alert-policy.py`, `docs/runbooks/storage-vm-fencing.md` |
| ArgoCD root app, notifications, metrics | ansible `roles/bootstrap_cluster/tasks/argocd.yml` (incl. appset/notifications metrics Services, `controller.metrics.application.conditions`) | apps `bootstrap/appsets/`, `infrastructure/configs/templates/argocd/`, `services/operations/kube-prometheus-stack/manifests/custom-rules.yaml` |
| Sealed-secrets key and cert | ansible `roles/bootstrap_cluster/tasks/main.yml` | apps `scripts/sealed-secrets-cert.pem`, `scripts/seal.sh`; ansible `deploy-preflight.yml` (pins apps by SHA) |
| Worker labels | ansible `roles/k3s_workers/tasks/main.yml` | apps `infrastructure/system/democratic-csi/manifests/values.yaml`, `infrastructure/system/intel-device-operator/manifests/gpu-device-plugin.yaml` |
| Cert backup → restore | apps `infrastructure/base-configs/templates/cert-backup/` | ansible `roles/bootstrap_cluster/tasks/restore-certs.yml` |
| Backup inputs (dumps, image names, Immich share, Pi repository, Terraform state) | apps `infrastructure/base-configs/templates/{pg-backup,cert-backup}/`, the Immich DB dump, `main/immich` share; the Pi `homelab-ws` (`~/.config/homelab-ws-backup/backup.sh`: restic repository on TrueNAS `main/homelab-ws`, NFS shares 15 rw / 16 ro, `last-ok` marker); terraform `storage/terraform.tfvars` (`data_disks`: storage VM retained and regen images), `providers.tf` and `storage/providers.tf` backends (Garage bucket `terraform-state` on VM300, keys `*.tfstate`); apps `infrastructure/base-configs/files/retained-volumes.json` (the ids the retained freshness check expects, read from pve's `/usbbk/git` mirror) | ansible `roles/proxmox_backup/defaults/main.yml` (`proxmox_backup_dump_rules`, `proxmox_backup_excludes`, `proxmox_backup_nfs_sources`, `proxmox_backup_tfstate_s3`, `proxmox_backup_retained_inventory_path`), `docs/backup-and-restore.md` |
| Local retained repo (rest-server address, TLS cert, credential, storage VM source address) | ansible `roles/proxmox_backup/defaults/main.yml` (`proxmox_backup_rest_listen`, `proxmox_backup_rest_allow` = storage VM LAN `/32`, `proxmox_backup_retained_secrets`), the rest-server unit; terraform `storage/terraform.tfvars` (the storage VM's LAN address) | ansible `roles/storage_vm/defaults/main.yml` (`storage_vm_backup_repository_host`), `tasks/backup-secrets.yml` (copies the password, credential and cert from pve) |
| pve metrics (exporter address, textfile metric names) | ansible `inventory/hosts.yml` (pve `ansible_host`), `roles/proxmox_node_exporter/defaults/main.yml` (port 9100), `roles/proxmox_backup/files/homelab-backup.py` (`write_metrics`: `homelab_backup_crash_records`, `homelab_backup_last_success_timestamp_seconds{mode}`) | apps `services/operations/kube-prometheus-stack/manifests/pve.yaml` (target `10.9.9.20:9100`, alerts), `scripts/check-alert-policy.py` |
| NFS server and path | ansible `group_vars/all/vars.yml` | apps `templates/globals.yaml`, `infrastructure/system/nfs-provisioner/values.yaml` (hand-kept copies, to be removed) |
| README image check (copies) | `.github` `scripts/check-readme-images.py`, `.github/workflows/readme-images.yml` | the same files in terraform and apps |

## Source of truth

| Facts | Owner |
|---|---|
| Template images and their package sets, guest i915 pair, Debian ISO | packer |
| VM count, sizes, IPs, VMIDs, tags, storage VM VMID, size and data disks, apply gate and plan key | terraform |
| K3s and kube-vip versions, host i915 pin, NFS server and path, storage VM role, fencer and LVM layout, fencer token copy, lock helper and the person's lock tools, guest auto-start retry, ArgoCD install, host backup (replica pool, restic, timers, crash guard) | ansible |
| Workloads, storage classes and PVs, image versions | apps |
| Cross-repo overview, diagrams, shared Claude settings | .github |

NFS server and path: ansible `group_vars/all/vars.yml` owns them (Ben, 2026-12-10). apps `templates/globals.yaml`
and `infrastructure/system/nfs-provisioner/values.yaml` are copies to be removed later; until then, change all three together.

## Shared rules

- **Runner:** every self-hosted job uses the bare `self-hosted` label. It is amd64 VM300 on the Proxmox host
  (maintenance state in `/var/lib/homelab-maintenance`), so a host reboot takes it down. It is not a
  Raspberry Pi (Ben, 2026-11-14).
- **Workstation `homelab-ws`:** a Raspberry Pi 4 on MGMT (`10.9.9.12`, an OPNsense Dnsmasq reservation outside the
  pool; access switch port 8, PoE) running Claude Remote Control around the clock (user service `claude-rc`, tmux
  session `claude`). Homelab sessions run here, not on the laptop. It holds the repos, `id_rsa` (so
  `get-kubeconfig.sh` works) and the repos' tools; `ssh pve` reaches the Proxmox host as root with a Pi-only key, and
  `qm guest exec` reaches the VMs. It is not the runner and runs no CI (Ben, 2026-12-15).
- **Headless browser on `homelab-ws`:** MCP server `playwright` (user scope, `http://127.0.0.1:8931/mcp`; unit
  `playwright-mcp`) runs `@playwright/mcp` and the apt `chromium-headless-shell` as OS user `pw-browser`, which can't
  read the home folder. It reaches only the hosts in `/etc/tinyproxy/filter`, enforced by nftables table
  `inet pw_browser` (that uid may only reach tinyproxy). It signs in as Authentik user `homelab-browser` (view-only:
  Grafana Viewer, ArgoCD readonly); its password is Ben's, in `/etc/pw-browser/secrets.env` (Ben, 2026-12-24).
- **Secrets:** all five repos are public. Refer to secrets by name only (`ORG_DISPATCH_TOKEN`,
  `KUBECONFIG_RAW`, the per-repo Proxmox, S3 and vault names); never read or print values. Never read
  `id_rsa*`, `pve-creds.txt`, `runner-ssh.sh`, `*.key` or `.recovery/` in the parent folder, or any
  `.vault_pass`, `.env`, kubeconfig, state file, vaulted file or `/etc/pw-browser/secrets.env` (pass secrets to the
  browser by name only). Keep secrets out of workflow artifacts,
  logs and the profile.
- **Apply policy:** merging a terraform PR applies the plan saved for that PR's head commit (S3
  `pr-<n>/<head sha>/`) and no other; a missing or stale plan is refused before the lock. The required check
  `Apply gate` passes only for a packer-class PR (changed files exactly `packer-manifest.json`, head branch
  `packer-build-*`, same repo) or with the label `apply-approved`. A push or a reopen removes the label. An edit
  of the PR's title, body (the mode boxes) or base removes the label too, as a push does. The
  person who merges sets the label after reading the plan comment of that head commit, and sets it last: when
  every other check of the head is done and the comment names that commit. An agent sets it only after Ben's OK
  for that PR and that head. A docs-only PR applies nothing and still needs the label. A re-run of the plan job
  saves a new plan under the same commit and keeps the label: once the plan has been read, re-run no job of that
  plan run; push instead. If `storage_hold_fence` is 0 and the plan replaces a k3s VM or VM 101: add `hold_fence`
  first, remove it last (apps `docs/runbooks/storage-vm-fencing.md`); a joint rebuild of both takes no hold. terraform `main` requires five checks (the
  plan, the format, `maintenance-tests`, `Offline cluster rebuild policy`, `Apply gate`), an up-to-date branch and
  a linear history; force pushes are off on terraform and packer `main`. Approvals stay at 0. The gate runs the
  PR's own copy of the workflow and admins can bypass it, so it guards against mistakes, not against a hostile PR.
- **Live operations:** `kubectl` and `helm` run from any machine with a route to the cluster: ansible
  `scripts/get-kubeconfig.sh` writes an admin `~/.kube/config` over SSH with `id_rsa` (Ben, 2026-12-15).
  Lock handling runs on the runner, which holds the lock state.
- **Post-merge Argo wait:** after every apps merge, wait with `~/Projects/homelab/argo-wait-synced.py <app> <merge-sha>`
  (a symlink to `.github` `scripts/argo-wait-synced.py`; exit 0 synced and Healthy, 1 timeout, 2 bad app or commit,
  3 sync failed, 4 not live: sync by hand). Exit 4 means Argo called a stale render Synced (an image the merge
  removed still runs in the app's live workloads and one it added does not) or the app is OutOfSync while RollingSync
  counts that revision as done; RollingSync rolls again only on a new revision (apps#2159, 2026-12-31). Pass the merge commit on `main`, not the PR head. A brand-new app gives exit 2 until the
  ApplicationSet creates it: retry. Don't write your own: jq isn't installed, multi-source apps leave
  `.status.sync.revision` empty, Argo reports the newest `main` (check ancestry, not equality), and the image field is
  a bare sha256. Its default timeout is 900 s, above the Bash tool's 120 s: run it in the background or pass a Bash
  timeout above `--timeout`. `--self-test` checks its logic offline.
- **Renovate:** nothing auto-merges and nothing soaks (no `renovate/stability-days` check) in any of the five repos:
  every Renovate PR waits for a person (Ben, 2026-12-19). packer, terraform and ansible Renovate PR bodies say what a
  merge triggers.

## Working across repos

- `~/Projects/homelab` is not a git repo: run git inside the specific repo (`git -C <repo> …`).
- Split a cross-repo change into matching per-repo commits, and list them (repo, files, message) for Ben.
- Use subagents for parallel per-repo investigation. Use plan mode for anything that spans repos or
  touches CI or dispatch wiring.
- Commit only when asked. Never push or open PRs unless asked. Never commit secrets.
- Codex leftovers (`codex/*` branches, `.worktrees/`, `docs/superpowers/`) are history; `~/.codex/worktrees/` was
  deleted on 2026-12-15. CI checks the lock helper out from ansible `main` (all eight copies), so ansible's
  `codex/storage-maintenance` is history too; delete it only with Ben's OK.
- README diagrams are hand-drawn SVGs in each repo's `docs/diagrams/`, committed as they are (no renderer, no
  generator). They all carry the same `<style>` block and colour meanings (animated blue = trigger, dashed
  violet = shared data, grey = structure, amber = a person): restyle them together, and re-count any number
  drawn into one when the thing it counts changes.
- Claude settings: each repo's `.claude/settings.json` and `.github/.claude/settings.json` (symlinked as
  `~/Projects/homelab/.claude`) are identical. Settings load only from the launch directory, so change all
  five together.
