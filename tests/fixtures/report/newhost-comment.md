### ferry plan: `lab` @ `89a8601a`

**✅ plan is clean** · 8/9 hosts change · 50 distinct changes (56 task results) · ⚠️ 2 unexpected

**Classes:** `build` 2 · `daq` 3 · `pi` 4

**Expected** (from this change's files): roles `nebula_sync`, `pihole_ftl`, `pihole_install`; hosts `pi-01`

#### ⚠️ Unexpected

<details><summary>🔀 <b>not from this change:</b> <code>ssh_known_hosts</code>: Fleet host keys → daq 3/3 · pi 3/4</summary>

```diff
--- /etc/ssh/ssh_known_hosts (content)
+++ /etc/ssh/ssh_known_hosts (content)
@@ -1,7 +1,8 @@
 # 192.0.2.19:22 SSH-2.0-OpenSSH_8.4p1 Raspbian-5+deb11u7
 daq-02,example.internal,192.0.2.19 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY071B19E058
 # 192.0.2.10:22 SSH-2.0-OpenSSH_9.2p1 Debian-2+deb12u10
-pi-01,example.internal,192.0.2.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY1121E77EB9
+pi-01,example.internal,192.0.2.10 192.0.2.10:22 SSH-2.0-OpenSSH_10.0p2
+ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY08B4B1BA0A
 # 192.0.2.20:22 SSH-2.0-OpenSSH_8.4p1 (daq-03; verified 2026-11-24 against ssh-keygen -lf over pi@: SHA256:EXAMPLEFINGERPRINT)
 daq-03,192.0.2.20 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY09123EE0E7
 pi-04,192.0.2.21 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY10D58517B6
```

</details>

<details><summary>🔀 <b>not from this change:</b> <code>macos_base</code>: Pending base changes &#40;check mode&#41; → build 1/2</summary>

_changed, no diff reported by the module_

</details>

<details><summary>✔ As expected: 48 distinct changes, 48 task results</summary>

**`sshd`** (2)

- Hardening drop-in → pi 1/4 · 19-line diff

- Reload ssh service → pi 1/4 · changed, no diff reported by the module

**`ssh_user_ca`** (5)

<details><summary>CA public key → pi 1/4 · 4-line diff</summary>

```diff
--- before
+++ /etc/ssh/ansible_user_ca.pub
@@ -0,0 +1 @@
+ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY00FA1C0396
```

</details>

<details><summary>Principals directory → pi 1/4 · 8-line diff</summary>

```diff
--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/etc/ssh/auth_principals",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

<details><summary>Principals per account → pi 1/4 · 5-line diff</summary>

```diff
--- before
+++ /etc/ssh/auth_principals/ansible
@@ -0,0 +1,2 @@
+# Managed by Ansible (config repo) (ssh_user_ca)
+ansible
```

</details>

- CA drop-in → pi 1/4 · 8-line diff

- Reload ssh service &#40;user CA&#41; → pi 1/4 · changed, no diff reported by the module

**`chrony`** (3)

<details><summary>Chrony package → pi 1/4 · 7-line diff</summary>

```diff
Suggested packages:
  dnsutils networkd-dispatcher
The following packages will be REMOVED:
  systemd-timesyncd
The following NEW packages will be installed:
  chrony
0 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.
```

</details>

- Chrony config → pi 1/4 · 54-line diff

- Restart chrony → pi 1/4 · changed, no diff reported by the module

**`unattended_upgrades`** (3)

- Unattended-upgrades package → pi 1/4 · 10-line diff

<details><summary>Periodic settings → pi 1/4 · 7-line diff</summary>

```diff
--- /etc/apt/apt.conf.d/20auto-upgrades
+++ /etc/apt/apt.conf.d/20auto-upgrades
@@ -0,0 +1,4 @@
+// Managed by Ansible (unattended_upgrades role)
+APT::Periodic::Update-Package-Lists "1";
+APT::Periodic::Unattended-Upgrade "1";
+APT::Periodic::AutocleanInterval "7";
```

</details>

- Security-only origins, no automatic reboot → pi 1/4 · 12-line diff

**`node_exporter`** (6)

- Node exporter packages → pi 1/4 · 10-line diff

<details><summary>Install the wanted helpers → pi 1/4 · 7-line diff</summary>

```diff
The following additional packages will be installed:
  uuid-runtime
Suggested packages:
  gsmartcontrol smart-notifier mailx | mailutils
The following NEW packages will be installed:
  nvme-cli smartmontools uuid-runtime
0 upgraded, 3 newly installed, 0 to remove and 0 not upgraded.
```

</details>

<details><summary>Mask nvmf-autoconnect where NVMe-oF isn't configured &#40;nvme-cli enables it; it fails without config&#41; → pi 1/4 · 8-line diff</summary>

```diff
--- /etc/systemd/system/nvmf-autoconnect.service
+++ /etc/systemd/system/nvmf-autoconnect.service
@@ -1,4 +1,4 @@
 {
   "path": "/etc/systemd/system/nvmf-autoconnect.service",
-  "state": "absent"
+  "state": "link"
 }
```

</details>

- Host checks script → pi 1/4 · 54-line diff

- Host checks units → pi 1/4 · 24-line diff

- Host checks timer running → pi 1/4 · changed, no diff reported by the module

**`syslog_forward`** (3)

- Rsyslog package → pi 1/4 · 10-line diff

- Forward config → pi 1/4 · 28-line diff

- Restart rsyslog → pi 1/4 · changed, no diff reported by the module

**`pihole_install`** (4)

<details><summary>Config directory → pi 1/4 · 8-line diff</summary>

```diff
--- /etc/pihole
+++ /etc/pihole
@@ -1,4 +1,4 @@
 {
   "path": "/etc/pihole",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

- Preseed pihole.toml &#40;unattended install, no random password&#41; → pi 1/4 · 11-line diff

- Pinned installer → pi 1/4 · changed, no diff reported by the module

- Set the web password → pi 1/4 · no_log task: changed, details hidden.

**`nebula_sync`** (5)

<details><summary>Release directory → pi 1/4 · 8-line diff</summary>

```diff
--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/usr/local/lib/nebula-sync/0.11.3",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

<details><summary>Config directory → pi 1/4 · 8-line diff</summary>

```diff
--- /etc/nebula-sync
+++ /etc/nebula-sync
@@ -1,4 +1,4 @@
 {
   "path": "/etc/nebula-sync",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

- Env file &#40;secrets&#41; → pi 1/4 · no_log task: changed, details hidden.

- Units → pi 1/4 · 36-line diff

- Timer → pi 1/4 · changed, no diff reported by the module

**`bao_agent`** (11)

- Create the binary and config directories → pi 1/4 · 35-line diff

- Install the helper scripts → pi 1/4 · 335-line diff

- Install bao-render &#40;install, notify, metrics&#41; → pi 1/4 · 380-line diff

<details><summary>Install bao-render-notify &#40;the consumer wrapper, same script&#41; → pi 1/4 · 8-line diff</summary>

```diff
--- /usr/local/sbin/bao-render-notify
+++ /usr/local/sbin/bao-render-notify
@@ -1,4 +1,4 @@
 {
   "path": "/usr/local/sbin/bao-render-notify",
-  "state": "absent"
+  "state": "link"
 }
```

</details>

<details><summary>Create the render manifest and state directories → pi 1/4 · 17-line diff</summary>

```diff
--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/etc/openbao-agent/renders",
-  "state": "absent"
+  "state": "directory"
 }

--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/var/lib/bao-agent/renders",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

<details><summary>Create the token and template directories of host-pi-01 → pi 1/4 · 8-line diff</summary>

```diff
--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/var/lib/bao-agent/host-pi-01",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

<details><summary>Create the identity directory of host-pi-01 → pi 1/4 · 8-line diff</summary>

```diff
--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/var/lib/bao-agent/host-pi-01/identity",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

- Write the agent config of host-pi-01 → pi 1/4 · 56-line diff

- Write the bootstrap facts of host-pi-01 → pi 1/4 · 13-line diff

- Write the systemd units of host-pi-01 → pi 1/4 · 85-line diff

- Report the seed &#40;check mode&#41;&#58; host-pi-01 → pi 1/4 · changed, no diff reported by the module

**`ssh_host_cert`** (3)

<details><summary>State directory of ssh-host-cert-renew → pi 1/4 · 8-line diff</summary>

```diff
--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/var/lib/ssh-host-cert-renew",
-  "state": "absent"
+  "state": "directory"
 }
```

</details>

- Host CA public key and the CA-only known&#95;hosts the check uses → pi 1/4 · 11-line diff

- Units of ssh-host-cert-renew → pi 1/4 · 33-line diff

**`ad_login`** (2)

- Kerberos client config &#40;krb5.conf&#41; → pi 1/4 · 20-line diff

- SSSD, adcli, Kerberos packages → pi 1/4 · 22-line diff

**`access_guard`** (1)

- Access is intact → pi 1/4 · changed, no diff reported by the module

_16 diff(s) only in the full report._

</details>

**Cohorts:** `build` A=1 (0 changes) B=1 (1 change) · `daq` A=3 (1 change) · `pi` A=3 (1 change) B=1 (49 changes)

**Scope:** all hosts · 8 changed file(s)

<details><summary>why</summary>

- inventories/lab/host&#95;vars/pi-01.yml: host pi-01
- inventories/lab/known&#95;hosts: not a known host/group/role file
- roles/nebula&#95;sync/tasks/main.yml: role nebula&#95;sync &#40;play in site.yml targets all&#58;&#33;build&#95;only&#41;
- roles/pihole&#95;ftl/tasks/main.yml: role pihole&#95;ftl &#40;play in site.yml targets all&#58;&#33;build&#95;only&#41;
- roles/pihole&#95;install/tasks/main.yml: role pihole&#95;install &#40;play in site.yml targets all&#58;&#33;build&#95;only&#41;
- site.yml: top-level playbook
- _2 ignored file(s) (docs, CI)_

</details>

📄 **Full report:** [ferry plan (lab)](https://example.invalid/runs/1)

---
Apply: run the manual `ferry:apply` job in this MR's pipeline. It re-checks that this plan is for the MR head commit, is clean and recent, that the MR is approved and mergeable, and that this MR holds the inventory lock.

<!-- ferry:plan {"clean": true, "inventory": "lab", "sha": "89a8601a00000000000000000000000000000000", "v": 1} -->