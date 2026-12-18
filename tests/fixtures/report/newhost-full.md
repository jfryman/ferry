# ferry plan&#58; lab &#64; 89a8601a

**✅ plan is clean** · 8/9 hosts change · 50 distinct changes (56 task results) · ⚠️ 2 unexpected

Classes: build 2, daq 3, pi 4

Expected (derived): roles `nebula_sync`, `pihole_ftl`, `pihole_install`; hosts `pi-01`

Changed files ferry can't tie to a role or host: inventories/lab/known&#95;hosts, site.yml

## Unexpected

### not from this change: ssh&#95;known&#95;hosts&#58; Fleet host keys (C47)

Hosts: daq-01, daq-02, daq-03, pi-02, pi-03, pi-04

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

### not from this change: macos&#95;base&#58; Pending base changes &#40;check mode&#41; (C50)

Hosts: build-02

_changed, no diff reported by the module_

## Changes

### C1 🟡 sshd&#58; Hardening drop-in

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/ssh/sshd_config.d/10-ansible-hardening.conf
+++ /etc/ssh/sshd_config.d/10-ansible-hardening.conf
@@ -0,0 +1,16 @@
+# Managed by Ansible (config repo) (sshd role)
+PermitRootLogin no
+PasswordAuthentication no
+KbdInteractiveAuthentication no
+PubkeyAuthentication yes
+PermitEmptyPasswords no
+MaxAuthTries 3
+LoginGraceTime 30
+ClientAliveInterval 300
+ClientAliveCountMax 2
+X11Forwarding no
+AllowAgentForwarding no
+PubkeyAcceptedAlgorithms -ssh-rsa*,rsa-sha2-*
+HostbasedAcceptedAlgorithms -ssh-rsa*,rsa-sha2-*
+CASignatureAlgorithms -ssh-rsa*,rsa-sha2-*
+HostKeyAlgorithms -ssh-rsa*,rsa-sha2-*
```

### C2 🟡 ssh&#95;user&#95;ca&#58; CA public key

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /etc/ssh/ansible_user_ca.pub
@@ -0,0 +1 @@
+ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY00FA1C0396
```

### C3 🟡 ssh&#95;user&#95;ca&#58; Principals directory

changed on pi 1/4

1 host(s): pi-01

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

### C4 🟡 ssh&#95;user&#95;ca&#58; Principals per account

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /etc/ssh/auth_principals/ansible
@@ -0,0 +1,2 @@
+# Managed by Ansible (config repo) (ssh_user_ca)
+ansible
```

### C5 🟡 ssh&#95;user&#95;ca&#58; CA drop-in

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/ssh/sshd_config.d/20-ansible-user-ca.conf
+++ /etc/ssh/sshd_config.d/20-ansible-user-ca.conf
@@ -0,0 +1,5 @@
+# Managed by Ansible (config repo) (ssh_user_ca)
+# Certificates from core OpenBao's ssh/ CA, only for the principals in /etc/ssh/auth_principals/<user>
+# (an account without that file accepts no certificates). authorized_keys keeps working as before.
+TrustedUserCAKeys /etc/ssh/ansible_user_ca.pub
+AuthorizedPrincipalsFile /etc/ssh/auth_principals/%u
```

### C6 🟡 chrony&#58; Chrony package

changed on pi 1/4

1 host(s): pi-01

```diff
Suggested packages:
  dnsutils networkd-dispatcher
The following packages will be REMOVED:
  systemd-timesyncd
The following NEW packages will be installed:
  chrony
0 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.
```

### C7 🟡 unattended&#95;upgrades&#58; Unattended-upgrades package

changed on pi 1/4

1 host(s): pi-01

```diff
The following additional packages will be installed:
  gir1.2-girepository-2.0 gir1.2-glib-2.0 libgirepository-1.0-1 python3-dbus
  python3-distro-info python3-gi
Suggested packages:
  python-dbus-doc bsd-mailx default-mta | mail-transport-agent needrestart
  powermgmt-base
The following NEW packages will be installed:
  gir1.2-girepository-2.0 gir1.2-glib-2.0 libgirepository-1.0-1 python3-dbus
  python3-distro-info python3-gi unattended-upgrades
0 upgraded, 7 newly installed, 0 to remove and 0 not upgraded.
```

### C8 🟡 unattended&#95;upgrades&#58; Periodic settings

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/apt/apt.conf.d/20auto-upgrades
+++ /etc/apt/apt.conf.d/20auto-upgrades
@@ -0,0 +1,4 @@
+// Managed by Ansible (unattended_upgrades role)
+APT::Periodic::Update-Package-Lists "1";
+APT::Periodic::Unattended-Upgrade "1";
+APT::Periodic::AutocleanInterval "7";
```

### C9 🟡 unattended&#95;upgrades&#58; Security-only origins, no automatic reboot

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/apt/apt.conf.d/52unattended-upgrades-ansible
+++ /etc/apt/apt.conf.d/52unattended-upgrades-ansible
@@ -0,0 +1,9 @@
+// Managed by Ansible (config repo) (unattended_upgrades role)
+// Security updates only; replaces the distro's origin list.
+#clear Unattended-Upgrade::Origins-Pattern;
+Unattended-Upgrade::Origins-Pattern {
+        "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
+        "origin=Debian,codename=${distro_codename},label=Debian-Security";
+};
+// Never reboot on our own; reboots are scheduled by a human.
+Unattended-Upgrade::Automatic-Reboot "false";
```

### C10 🟡 node&#95;exporter&#58; Node exporter packages

changed on pi 1/4

1 host(s): pi-01

```diff
The following additional packages will be installed:
  libio-pty-perl libipc-run-perl libtime-duration-perl libtimedate-perl
  moreutils python3-decorator python3-prometheus-client
Recommended packages:
  ipmitool jq nvme-cli smartmontools
The following NEW packages will be installed:
  libio-pty-perl libipc-run-perl libtime-duration-perl libtimedate-perl
  moreutils prometheus-node-exporter prometheus-node-exporter-collectors
  python3-decorator python3-prometheus-client
0 upgraded, 9 newly installed, 0 to remove and 0 not upgraded.
```

### C11 🟡 node&#95;exporter&#58; Install the wanted helpers

changed on pi 1/4

1 host(s): pi-01

```diff
The following additional packages will be installed:
  uuid-runtime
Suggested packages:
  gsmartcontrol smart-notifier mailx | mailutils
The following NEW packages will be installed:
  nvme-cli smartmontools uuid-runtime
0 upgraded, 3 newly installed, 0 to remove and 0 not upgraded.
```

### C12 🟡 node&#95;exporter&#58; Mask nvmf-autoconnect where NVMe-oF isn't configured &#40;nvme-cli enables it; it fails without config&#41;

changed on pi 1/4

1 host(s): pi-01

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

### C13 🟡 node&#95;exporter&#58; Host checks script

changed on pi 1/4

1 host(s): pi-01

```diff
--- /usr/local/sbin/node-exporter-host-checks
+++ /usr/local/sbin/node-exporter-host-checks
@@ -0,0 +1,51 @@
+#!/bin/sh
+# Managed by Ansible (config repo) (node_exporter role; port of Puppet profile::node_exporter host-checks.sh.epp)
+# Writes host-checks.prom (reboot, kernel) for node_exporter's textfile collector; atomic rename so
+# a half-written file is never scraped.
+set -eu
+out=/var/lib/prometheus/node-exporter/host-checks.prom
+tmp=$(mktemp "$out.XXXXXX")
+trap 'rm -f "$tmp"' EXIT
+
+{
+  # Debian trixie's prometheus-node-exporter-collectors (apt_info.py) already writes node_reboot_required
+  # to apt.prom. node_exporter rejects a metric family defined in two textfiles, so only emit it when
+  # apt.prom doesn't. _since_seconds is ours alone and always emitted.
+  if ! grep -qs '^node_reboot_required[ {]' /var/lib/prometheus/node-exporter/apt.prom; then
+    echo '# HELP node_reboot_required 1 while /var/run/reboot-required exists.'
+    echo '# TYPE node_reboot_required gauge'
+    if [ -f /var/run/reboot-required ]; then echo "node_reboot_required 1"; else echo "node_reboot_required 0"; fi
+  fi
+  echo '# HELP node_reboot_required_since_seconds mtime of /var/run/reboot-required (0 if absent).'
+  echo '# TYPE node_reboot_required_since_seconds gauge'
+  if [ -f /var/run/reboot-required ]; then
+    echo "node_reboot_required_since_seconds $(stat -c %Y /var/run/reboot-required)"
+  else
+    echo "node_reboot_required_since_seconds 0"
+  fi
+
+  # Newest installed kernel vs the running one. Raspberry Pi OS installs several kernel flavours
+  # side by side (…-rpi-v8, …-rpi-2712, …-v7l), so only compare kernels of the running flavour
+  # (the part after the last '-'); otherwise a Pi 4 would always "need" the Pi 5 kernel.
+  running=$(uname -r)
+  flavour=${running##*-}
+  latest=$(ls /boot/vmlinuz-* 2>/dev/null | sed 's|^/boot/vmlinuz-||' | grep -- "-${flavour}\$" | sort -V | tail -1 || true)
+  latest=${latest:-$running}
+  echo '# HELP node_kernel_info Running kernel and newest kernel of the same flavour installed in /boot.'
+  echo '# TYPE node_kernel_info gauge'
+  echo "node_kernel_info{running=\"$running\",latest=\"$latest\"} 1"
+  echo '# HELP node_kernel_update_pending 1 when a newer kernel than the running one is installed (reboot needed).'
+  echo '# TYPE node_kernel_update_pending gauge'
+  echo '# HELP node_kernel_update_pending_since_seconds mtime of the newest /boot/vmlinuz-* while pending (0 otherwise).'
+  echo '# TYPE node_kernel_update_pending_since_seconds gauge'
+  if [ "$latest" != "$running" ] && [ "$(printf '%s\n%s\n' "$running" "$latest" | sort -V | tail -1)" = "$latest" ]; then
+    echo "node_kernel_update_pending 1"
+    echo "node_kernel_update_pending_since_seconds $(stat -c %Y "/boot/vmlinuz-$latest")"
+  else
+    echo "node_kernel_update_pending 0"
+    echo "node_kernel_update_pending_since_seconds 0"
+  fi
+} > "$tmp"
+chmod 0644 "$tmp"
+mv "$tmp" "$out"
+trap - EXIT
```

### C14 🟡 node&#95;exporter&#58; Host checks units

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /etc/systemd/system/node-exporter-host-checks.service
@@ -0,0 +1,7 @@
+# Managed by Ansible (node_exporter role)
+[Unit]
+Description=Textfile metrics for node_exporter: reboot required, kernel
+
+[Service]
+Type=oneshot
+ExecStart=/usr/local/sbin/node-exporter-host-checks

--- before
+++ /etc/systemd/system/node-exporter-host-checks.timer
@@ -0,0 +1,10 @@
+# Managed by Ansible (node_exporter role)
+[Unit]
+Description=Run node-exporter-host-checks every 5 minutes
+
+[Timer]
+OnBootSec=1min
+OnUnitActiveSec=5min
+
+[Install]
+WantedBy=timers.target
```

### C15 🟡 sshd&#58; Reload ssh service

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C16 🟡 ssh&#95;user&#95;ca&#58; Reload ssh service &#40;user CA&#41;

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C17 🟡 syslog&#95;forward&#58; Rsyslog package

changed on pi 1/4

1 host(s): pi-01

```diff
The following additional packages will be installed:
  libestr0 libfastjson4 liblognorm5
Suggested packages:
  rsyslog-doc rsyslog-mysql | rsyslog-pgsql rsyslog-mongodb
  rsyslog-elasticsearch rsyslog-kafka rsyslog-hiredis rsyslog-snmp
  rsyslog-kubernetes rsyslog-docker rsyslog-clickhouse rsyslog-openssl
  | rsyslog-gnutls rsyslog-gssapi rsyslog-relp
The following NEW packages will be installed:
  libestr0 libfastjson4 liblognorm5 rsyslog
0 upgraded, 4 newly installed, 0 to remove and 0 not upgraded.
```

### C18 🟡 pihole&#95;install&#58; Config directory

changed on pi 1/4

1 host(s): pi-01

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

### C19 🟡 pihole&#95;install&#58; Preseed pihole.toml &#40;unattended install, no random password&#41;

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/pihole/pihole.toml
+++ /etc/pihole/pihole.toml
@@ -0,0 +1,8 @@
+# Preseeded by ansible role pihole_install (written only when missing; FTL owns this file afterwards).
+[dns]
+  upstreams = ["8.8.8.8", "208.67.222.222", "9.9.9.9", "1.1.1.1"]
+  interface = "eth0"
+  listeningMode = "ALL"
+
+[webserver]
+  port = "8080o,443os,[::]:8080o,[::]:443os"
```

### C20 🟡 pihole&#95;install&#58; Pinned installer

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C21 🟡 nebula&#95;sync&#58; Release directory

changed on pi 1/4

1 host(s): pi-01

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

### C22 🟡 nebula&#95;sync&#58; Config directory

changed on pi 1/4

1 host(s): pi-01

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

### C23 🟡 nebula&#95;sync&#58; Env file &#40;secrets&#41;

changed on pi 1/4

1 host(s): pi-01

_no_log task: changed, details hidden._

### C24 🟡 nebula&#95;sync&#58; Units

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmpwv5ss2qz/nebula-sync.service.j2
@@ -0,0 +1,17 @@
+# Managed by ansible role nebula_sync (lode/pihole.md).
+[Unit]
+Description=nebula-sync: pull Pi-hole config from the primary
+Wants=network-online.target
+After=network-online.target pihole-FTL.service
+
+[Service]
+Type=oneshot
+EnvironmentFile=/etc/nebula-sync/nebula-sync.env
+ExecStart=/usr/local/lib/nebula-sync/0.11.3/nebula-sync run
+# Success timestamp for node_exporter's textfile collector (runs privileged: '+').
+ExecStartPost=+/bin/sh -c 'd=/var/lib/prometheus/node-exporter; [ -d "$d" ] || exit 0; printf "# HELP nebula_sync_last_success_timestamp_seconds Last successful nebula-sync run.\n# TYPE nebula_sync_last_success_timestamp_seconds gauge\nnebula_sync_last_success_timestamp_seconds %%s\n" "$(date +%%s)" > "$d/nebula_sync.prom.$$" && mv "$d/nebula_sync.prom.$$" "$d/nebula_sync.prom"'
+DynamicUser=yes
+ProtectSystem=strict
+ProtectHome=yes
+PrivateTmp=yes
+NoNewPrivileges=yes

--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmptxejmfid/nebula-sync.timer.j2
@@ -0,0 +1,12 @@
+# Managed by ansible role nebula_sync.
+[Unit]
+Description=nebula-sync schedule
+
+[Timer]
+OnBootSec=2min
+OnCalendar=hourly
+RandomizedDelaySec=60
+Persistent=true
+
+[Install]
+WantedBy=timers.target
```

### C25 🟡 bao&#95;agent&#58; Create the binary and config directories

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/usr/local/lib/openbao",
-  "state": "absent"
+  "state": "directory"
 }

--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/usr/local/lib/openbao/2.7.2",
-  "state": "absent"
+  "state": "directory"
 }

--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/etc/openbao-agent",
-  "state": "absent"
+  "state": "directory"
 }

--- before
+++ after
@@ -1,4 +1,4 @@
 {
   "path": "/var/lib/bao-agent",
-  "state": "absent"
+  "state": "directory"
 }
```

### C26 🟡 bao&#95;agent&#58; Install the helper scripts

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /var/lib/ferry/work/pr-101/roles/bao_agent/files/bao-agent-install
@@ -0,0 +1,14 @@
+#!/bin/sh
+# Install a pinned OpenBao binary (profile::bao_agent). Verifies the release tarball and the
+# extracted binary by sha256 before anything lands in place; a failed check changes nothing.
+# Usage: bao-agent-install <dest-binary> <binary-sha256> <tarball-url> <tarball-sha256>
+set -eu
+DEST=$1 BIN_SHA=$2 URL=$3 TGZ_SHA=$4
+[ "$(sha256sum "$DEST" 2>/dev/null | cut -d' ' -f1)" = "$BIN_SHA" ] && exit 0
+T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
+curl -fsSL --retry 3 -o "$T/bao.tgz" "$URL"
+echo "$TGZ_SHA  $T/bao.tgz" | sha256sum -c - >/dev/null
+tar -xzf "$T/bao.tgz" -C "$T" bao
+echo "$BIN_SHA  $T/bao" | sha256sum -c - >/dev/null
+install -m 0755 -o root -g root "$T/bao" "$DEST.new"
+mv -f "$DEST.new" "$DEST"

--- before
+++ /var/lib/ferry/work/pr-101/roles/bao_agent/files/bao-agent-renew
@@ -0,0 +1,93 @@
+# bao-agent-renew: line 1 (content elided in the fixture)
+# bao-agent-renew: line 2 (content elided in the fixture)
+# bao-agent-renew: line 3 (content elided in the fixture)
+# bao-agent-renew: line 4 (content elided in the fixture)
+# bao-agent-renew: line 5 (content elided in the fixture)
+# bao-agent-renew: line 6 (content elided in the fixture)
+# bao-agent-renew: line 7 (content elided in the fixture)
+# bao-agent-renew: line 8 (content elided in the fixture)
+# bao-agent-renew: line 9 (content elided in the fixture)
+# bao-agent-renew: line 10 (content elided in the fixture)
+# bao-agent-renew: line 11 (content elided in the fixture)
+# bao-agent-renew: line 12 (content elided in the fixture)
+# bao-agent-renew: line 13 (content elided in the fixture)
+# bao-agent-renew: line 14 (content elided in the fixture)
+# bao-agent-renew: line 15 (content elided in the fixture)
+# bao-agent-renew: line 16 (content elided in the fixture)
+# bao-agent-renew: line 17 (content elided in the fixture)
+# bao-agent-renew: line 18 (content elided in the fixture)
+# bao-agent-renew: line 19 (content elided in the fixture)
+# bao-agent-renew: line 20 (content elided in the fixture)
+# bao-agent-renew: line 21 (content elided in the fixture)
+# bao-agent-renew: line 22 (content elided in the fixture)
+# bao-agent-renew: line 23 (content elided in the fixture)
+# bao-agent-renew: line 24 (content elided in the fixture)
+# bao-agent-renew: line 25 (content elided in the fixture)
+# bao-agent-renew: line 26 (content elided in the fixture)
+# bao-agent-renew: line 27 (content elided in the fixture)
+# bao-agent-renew: line 28 (content elided in the fixture)
+# bao-agent-renew: line 29 (content elided in the fixture)
+# bao-agent-renew: line 30 (content elided in the fixture)
+# bao-agent-renew: line 31 (content elided in the fixture)
+# bao-agent-renew: line 32 (content elided in the fixture)
+# bao-agent-renew: line 33 (content elided in the fixture)
+# bao-agent-renew: line 34 (content elided in the fixture)
+# bao-agent-renew: line 35 (content elided in the fixture)
+# bao-agent-renew: line 36 (content elided in the fixture)
+# bao-agent-renew: line 37 (content elided in the fixture)
+# bao-agent-renew: line 38 (content elided in the fixture)
+# bao-agent-renew: line 39 (content elided in the fixture)
+# bao-agent-renew: line 40 (content elided in the fixture)
+# bao-agent-renew: line 41 (content elided in the fixture)
+# bao-agent-renew: line 42 (content elided in the fixture)
+# bao-agent-renew: line 43 (content elided in the fixture)
+# bao-agent-renew: line 44 (content elided in the fixture)
+# bao-agent-renew: line 45 (content elided in the fixture)
+# bao-agent-renew: line 46 (content elided in the fixture)
+# bao-agent-renew: line 47 (content elided in the fixture)
+# bao-agent-renew: line 48 (content elided in the fixture)
+# bao-agent-renew: line 49 (content elided in the fixture)
+# bao-agent-renew: line 50 (content elided in the fixture)
+# bao-agent-renew: line 51 (content elided in the fixture)
+# bao-agent-renew: line 52 (content elided in the fixture)
+# bao-agent-renew: line 53 (content elided in the fixture)
+# bao-agent-renew: line 54 (content elided in the fixture)
+# bao-agent-renew: line 55 (content elided in the fixture)
+# bao-agent-renew: line 56 (content elided in the fixture)
+# bao-agent-renew: line 57 (content elided in the fixture)
+# bao-agent-renew: line 58 (content elided in the fixture)
+# bao-agent-renew: line 59 (content elided in the fixture)
+# bao-agent-renew: line 60 (content elided in the fixture)
+# bao-agent-renew: line 61 (content elided in the fixture)
+# bao-agent-renew: line 62 (content elided in the fixture)
+# bao-agent-renew: line 63 (content elided in the fixture)
+# bao-agent-renew: line 64 (content elided in the fixture)
+# bao-agent-renew: line 65 (content elided in the fixture)
+# bao-agent-renew: line 66 (content elided in the fixture)
+# bao-agent-renew: line 67 (content elided in the fixture)
+# bao-agent-renew: line 68 (content elided in the fixture)
+# bao-agent-renew: line 69 (content elided in the fixture)
+# bao-agent-renew: line 70 (content elided in the fixture)
+# bao-agent-renew: line 71 (content elided in the fixture)
+# bao-agent-renew: line 72 (content elided in the fixture)
+# bao-agent-renew: line 73 (content elided in the fixture)
+# bao-agent-renew: line 74 (content elided in the fixture)
+# bao-agent-renew: line 75 (content elided in the fixture)
+# bao-agent-renew: line 76 (content elided in the fixture)
+# bao-agent-renew: line 77 (content elided in the fixture)
+# bao-agent-renew: line 78 (content elided in the fixture)
+# bao-agent-renew: line 79 (content elided in the fixture)
+# bao-agent-renew: line 80 (content elided in the fixture)
+# bao-agent-renew: line 81 (content elided in the fixture)
+# bao-agent-renew: line 82 (content elided in the fixture)
+# bao-agent-renew: line 83 (content elided in the fixture)
+# bao-agent-renew: line 84 (content elided in the fixture)
+# bao-agent-renew: line 85 (content elided in the fixture)
+# bao-agent-renew: line 86 (content elided in the fixture)
+# bao-agent-renew: line 87 (content elided in the fixture)
+# bao-agent-renew: line 88 (content elided in the fixture)
+# bao-agent-renew: line 89 (content elided in the fixture)
+# bao-agent-renew: line 90 (content elided in the fixture)
+# bao-agent-renew: line 91 (content elided in the fixture)
+# bao-agent-renew: line 92 (content elided in the fixture)
+# bao-agent-renew: line 93 (content elided in the fixture)

--- before
+++ /var/lib/ferry/work/pr-101/roles/bao_agent/files/bao-agent-metrics
@@ -0,0 +1,120 @@
+# bao-agent-metrics: line 1 (content elided in the fixture)
+# bao-agent-metrics: line 2 (content elided in the fixture)
+# bao-agent-metrics: line 3 (content elided in the fixture)
+# bao-agent-metrics: line 4 (content elided in the fixture)
+# bao-agent-metrics: line 5 (content elided in the fixture)
+# bao-agent-metrics: line 6 (content elided in the fixture)
+# bao-agent-metrics: line 7 (content elided in the fixture)
+# bao-agent-metrics: line 8 (content elided in the fixture)
+# bao-agent-metrics: line 9 (content elided in the fixture)
+# bao-agent-metrics: line 10 (content elided in the fixture)
+# bao-agent-metrics: line 11 (content elided in the fixture)
+# bao-agent-metrics: line 12 (content elided in the fixture)
+# bao-agent-metrics: line 13 (content elided in the fixture)
+# bao-agent-metrics: line 14 (content elided in the fixture)
+# bao-agent-metrics: line 15 (content elided in the fixture)
+# bao-agent-metrics: line 16 (content elided in the fixture)
+# bao-agent-metrics: line 17 (content elided in the fixture)
+# bao-agent-metrics: line 18 (content elided in the fixture)
+# bao-agent-metrics: line 19 (content elided in the fixture)
+# bao-agent-metrics: line 20 (content elided in the fixture)
+# bao-agent-metrics: line 21 (content elided in the fixture)
+# bao-agent-metrics: line 22 (content elided in the fixture)
+# bao-agent-metrics: line 23 (content elided in the fixture)
+# bao-agent-metrics: line 24 (content elided in the fixture)
+# bao-agent-metrics: line 25 (content elided in the fixture)
+# bao-agent-metrics: line 26 (content elided in the fixture)
+# bao-agent-metrics: line 27 (content elided in the fixture)
+# bao-agent-metrics: line 28 (content elided in the fixture)
+# bao-agent-metrics: line 29 (content elided in the fixture)
+# bao-agent-metrics: line 30 (content elided in the fixture)
+# bao-agent-metrics: line 31 (content elided in the fixture)
+# bao-agent-metrics: line 32 (content elided in the fixture)
+# bao-agent-metrics: line 33 (content elided in the fixture)
+# bao-agent-metrics: line 34 (content elided in the fixture)
+# bao-agent-metrics: line 35 (content elided in the fixture)
+# bao-agent-metrics: line 36 (content elided in the fixture)
+# bao-agent-metrics: line 37 (content elided in the fixture)
+# bao-agent-metrics: line 38 (content elided in the fixture)
+# bao-agent-metrics: line 39 (content elided in the fixture)
+# bao-agent-metrics: line 40 (content elided in the fixture)
+# bao-agent-metrics: line 41 (content elided in the fixture)
+# bao-agent-metrics: line 42 (content elided in the fixture)
+# bao-agent-metrics: line 43 (content elided in the fixture)
+# bao-agent-metrics: line 44 (content elided in the fixture)
+# bao-agent-metrics: line 45 (content elided in the fixture)
+# bao-agent-metrics: line 46 (content elided in the fixture)
+# bao-agent-metrics: line 47 (content elided in the fixture)
+# bao-agent-metrics: line 48 (content elided in the fixture)
+# bao-agent-metrics: line 49 (content elided in the fixture)
+# bao-agent-metrics: line 50 (content elided in the fixture)
+# bao-agent-metrics: line 51 (content elided in the fixture)
+# bao-agent-metrics: line 52 (content elided in the fixture)
+# bao-agent-metrics: line 53 (content elided in the fixture)
+# bao-agent-metrics: line 54 (content elided in the fixture)
+# bao-agent-metrics: line 55 (content elided in the fixture)
+# bao-agent-metrics: line 56 (content elided in the fixture)
+# bao-agent-metrics: line 57 (content elided in the fixture)
+# bao-agent-metrics: line 58 (content elided in the fixture)
+# bao-agent-metrics: line 59 (content elided in the fixture)
+# bao-agent-metrics: line 60 (content elided in the fixture)
+# bao-agent-metrics: line 61 (content elided in the fixture)
+# bao-agent-metrics: line 62 (content elided in the fixture)
+# bao-agent-metrics: line 63 (content elided in the fixture)
+# bao-agent-metrics: line 64 (content elided in the fixture)
+# bao-agent-metrics: line 65 (content elided in the fixture)
+# bao-agent-metrics: line 66 (content elided in the fixture)
+# bao-agent-metrics: line 67 (content elided in the fixture)
+# bao-agent-metrics: line 68 (content elided in the fixture)
+# bao-agent-metrics: line 69 (content elided in the fixture)
+# bao-agent-metrics: line 70 (content elided in the fixture)
+# bao-agent-metrics: line 71 (content elided in the fixture)
+# bao-agent-metrics: line 72 (content elided in the fixture)
+# bao-agent-metrics: line 73 (content elided in the fixture)
+# bao-agent-metrics: line 74 (content elided in the fixture)
+# bao-agent-metrics: line 75 (content elided in the fixture)
+# bao-agent-metrics: line 76 (content elided in the fixture)
+# bao-agent-metrics: line 77 (content elided in the fixture)
+# bao-agent-metrics: line 78 (content elided in the fixture)
+# bao-agent-metrics: line 79 (content elided in the fixture)
+# bao-agent-metrics: line 80 (content elided in the fixture)
+# bao-agent-metrics: line 81 (content elided in the fixture)
+# bao-agent-metrics: line 82 (content elided in the fixture)
+# bao-agent-metrics: line 83 (content elided in the fixture)
+# bao-agent-metrics: line 84 (content elided in the fixture)
+# bao-agent-metrics: line 85 (content elided in the fixture)
+# bao-agent-metrics: line 86 (content elided in the fixture)
+# bao-agent-metrics: line 87 (content elided in the fixture)
+# bao-agent-metrics: line 88 (content elided in the fixture)
+# bao-agent-metrics: line 89 (content elided in the fixture)
+# bao-agent-metrics: line 90 (content elided in the fixture)
+# bao-agent-metrics: line 91 (content elided in the fixture)
+# bao-agent-metrics: line 92 (content elided in the fixture)
+# bao-agent-metrics: line 93 (content elided in the fixture)
+# bao-agent-metrics: line 94 (content elided in the fixture)
+# bao-agent-metrics: line 95 (content elided in the fixture)
+# bao-agent-metrics: line 96 (content elided in the fixture)
+# bao-agent-metrics: line 97 (content elided in the fixture)
+# bao-agent-metrics: line 98 (content elided in the fixture)
+# bao-agent-metrics: line 99 (content elided in the fixture)
+# bao-agent-metrics: line 100 (content elided in the fixture)
+# bao-agent-metrics: line 101 (content elided in the fixture)
+# bao-agent-metrics: line 102 (content elided in the fixture)
+# bao-agent-metrics: line 103 (content elided in the fixture)
+# bao-agent-metrics: line 104 (content elided in the fixture)
+# bao-agent-metrics: line 105 (content elided in the fixture)
+# bao-agent-metrics: line 106 (content elided in the fixture)
+# bao-agent-metrics: line 107 (content elided in the fixture)
+# bao-agent-metrics: line 108 (content elided in the fixture)
+# bao-agent-metrics: line 109 (content elided in the fixture)
+# bao-agent-metrics: line 110 (content elided in the fixture)
+# bao-agent-metrics: line 111 (content elided in the fixture)
+# bao-agent-metrics: line 112 (content elided in the fixture)
+# bao-agent-metrics: line 113 (content elided in the fixture)
+# bao-agent-metrics: line 114 (content elided in the fixture)
+# bao-agent-metrics: line 115 (content elided in the fixture)
+# bao-agent-metrics: line 116 (content elided in the fixture)
+# bao-agent-metrics: line 117 (content elided in the fixture)
+# bao-agent-metrics: line 118 (content elided in the fixture)
+# bao-agent-metrics: line 119 (content elided in the fixture)
+# bao-agent-metrics: line 120 (content elided in the fixture)

--- before
+++ /var/lib/ferry/work/pr-101/roles/bao_agent/files/bao-agent-unwrap
@@ -0,0 +1,93 @@
+# bao-agent-unwrap: line 1 (content elided in the fixture)
+# bao-agent-unwrap: line 2 (content elided in the fixture)
+# bao-agent-unwrap: line 3 (content elided in the fixture)
+# bao-agent-unwrap: line 4 (content elided in the fixture)
+# bao-agent-unwrap: line 5 (content elided in the fixture)
+# bao-agent-unwrap: line 6 (content elided in the fixture)
+# bao-agent-unwrap: line 7 (content elided in the fixture)
+# bao-agent-unwrap: line 8 (content elided in the fixture)
+# bao-agent-unwrap: line 9 (content elided in the fixture)
+# bao-agent-unwrap: line 10 (content elided in the fixture)
+# bao-agent-unwrap: line 11 (content elided in the fixture)
+# bao-agent-unwrap: line 12 (content elided in the fixture)
+# bao-agent-unwrap: line 13 (content elided in the fixture)
+# bao-agent-unwrap: line 14 (content elided in the fixture)
+# bao-agent-unwrap: line 15 (content elided in the fixture)
+# bao-agent-unwrap: line 16 (content elided in the fixture)
+# bao-agent-unwrap: line 17 (content elided in the fixture)
+# bao-agent-unwrap: line 18 (content elided in the fixture)
+# bao-agent-unwrap: line 19 (content elided in the fixture)
+# bao-agent-unwrap: line 20 (content elided in the fixture)
+# bao-agent-unwrap: line 21 (content elided in the fixture)
+# bao-agent-unwrap: line 22 (content elided in the fixture)
+# bao-agent-unwrap: line 23 (content elided in the fixture)
+# bao-agent-unwrap: line 24 (content elided in the fixture)
+# bao-agent-unwrap: line 25 (content elided in the fixture)
+# bao-agent-unwrap: line 26 (content elided in the fixture)
+# bao-agent-unwrap: line 27 (content elided in the fixture)
+# bao-agent-unwrap: line 28 (content elided in the fixture)
+# bao-agent-unwrap: line 29 (content elided in the fixture)
+# bao-agent-unwrap: line 30 (content elided in the fixture)
+# bao-agent-unwrap: line 31 (content elided in the fixture)
+# bao-agent-unwrap: line 32 (content elided in the fixture)
+# bao-agent-unwrap: line 33 (content elided in the fixture)
+# bao-agent-unwrap: line 34 (content elided in the fixture)
+# bao-agent-unwrap: line 35 (content elided in the fixture)
+# bao-agent-unwrap: line 36 (content elided in the fixture)
+# bao-agent-unwrap: line 37 (content elided in the fixture)
+# bao-agent-unwrap: line 38 (content elided in the fixture)
+# bao-agent-unwrap: line 39 (content elided in the fixture)
+# bao-agent-unwrap: line 40 (content elided in the fixture)
+# bao-agent-unwrap: line 41 (content elided in the fixture)
+# bao-agent-unwrap: line 42 (content elided in the fixture)
+# bao-agent-unwrap: line 43 (content elided in the fixture)
+# bao-agent-unwrap: line 44 (content elided in the fixture)
+# bao-agent-unwrap: line 45 (content elided in the fixture)
+# bao-agent-unwrap: line 46 (content elided in the fixture)
+# bao-agent-unwrap: line 47 (content elided in the fixture)
+# bao-agent-unwrap: line 48 (content elided in the fixture)
+# bao-agent-unwrap: line 49 (content elided in the fixture)
+# bao-agent-unwrap: line 50 (content elided in the fixture)
+# bao-agent-unwrap: line 51 (content elided in the fixture)
+# bao-agent-unwrap: line 52 (content elided in the fixture)
+# bao-agent-unwrap: line 53 (content elided in the fixture)
+# bao-agent-unwrap: line 54 (content elided in the fixture)
+# bao-agent-unwrap: line 55 (content elided in the fixture)
+# bao-agent-unwrap: line 56 (content elided in the fixture)
+# bao-agent-unwrap: line 57 (content elided in the fixture)
+# bao-agent-unwrap: line 58 (content elided in the fixture)
+# bao-agent-unwrap: line 59 (content elided in the fixture)
+# bao-agent-unwrap: line 60 (content elided in the fixture)
+# bao-agent-unwrap: line 61 (content elided in the fixture)
+# bao-agent-unwrap: line 62 (content elided in the fixture)
+# bao-agent-unwrap: line 63 (content elided in the fixture)
+# bao-agent-unwrap: line 64 (content elided in the fixture)
+# bao-agent-unwrap: line 65 (content elided in the fixture)
+# bao-agent-unwrap: line 66 (content elided in the fixture)
+# bao-agent-unwrap: line 67 (content elided in the fixture)
+# bao-agent-unwrap: line 68 (content elided in the fixture)
+# bao-agent-unwrap: line 69 (content elided in the fixture)
+# bao-agent-unwrap: line 70 (content elided in the fixture)
+# bao-agent-unwrap: line 71 (content elided in the fixture)
+# bao-agent-unwrap: line 72 (content elided in the fixture)
+# bao-agent-unwrap: line 73 (content elided in the fixture)
+# bao-agent-unwrap: line 74 (content elided in the fixture)
+# bao-agent-unwrap: line 75 (content elided in the fixture)
+# bao-agent-unwrap: line 76 (content elided in the fixture)
+# bao-agent-unwrap: line 77 (content elided in the fixture)
+# bao-agent-unwrap: line 78 (content elided in the fixture)
+# bao-agent-unwrap: line 79 (content elided in the fixture)
+# bao-agent-unwrap: line 80 (content elided in the fixture)
+# bao-agent-unwrap: line 81 (content elided in the fixture)
+# bao-agent-unwrap: line 82 (content elided in the fixture)
+# bao-agent-unwrap: line 83 (content elided in the fixture)
+# bao-agent-unwrap: line 84 (content elided in the fixture)
+# bao-agent-unwrap: line 85 (content elided in the fixture)
+# bao-agent-unwrap: line 86 (content elided in the fixture)
+# bao-agent-unwrap: line 87 (content elided in the fixture)
+# bao-agent-unwrap: line 88 (content elided in the fixture)
+# bao-agent-unwrap: line 89 (content elided in the fixture)
+# bao-agent-unwrap: line 90 (content elided in the fixture)
+# bao-agent-unwrap: line 91 (content elided in the fixture)
+# bao-agent-unwrap: line 92 (content elided in the fixture)
+# bao-agent-unwrap: line 93 (content elided in the fixture)
```

### C27 🟡 bao&#95;agent&#58; Install bao-render &#40;install, notify, metrics&#41;

changed on pi 1/4

1 host(s): pi-01

```diff
--- /usr/local/sbin/bao-render
+++ /var/lib/ferry/work/pr-101/roles/bao_agent/files/bao-render
@@ -0,0 +1,377 @@
+# bao-render: line 1 (content elided in the fixture)
+# bao-render: line 2 (content elided in the fixture)
+# bao-render: line 3 (content elided in the fixture)
+# bao-render: line 4 (content elided in the fixture)
+# bao-render: line 5 (content elided in the fixture)
+# bao-render: line 6 (content elided in the fixture)
+# bao-render: line 7 (content elided in the fixture)
+# bao-render: line 8 (content elided in the fixture)
+# bao-render: line 9 (content elided in the fixture)
+# bao-render: line 10 (content elided in the fixture)
+# bao-render: line 11 (content elided in the fixture)
+# bao-render: line 12 (content elided in the fixture)
+# bao-render: line 13 (content elided in the fixture)
+# bao-render: line 14 (content elided in the fixture)
+# bao-render: line 15 (content elided in the fixture)
+# bao-render: line 16 (content elided in the fixture)
+# bao-render: line 17 (content elided in the fixture)
+# bao-render: line 18 (content elided in the fixture)
+# bao-render: line 19 (content elided in the fixture)
+# bao-render: line 20 (content elided in the fixture)
+# bao-render: line 21 (content elided in the fixture)
+# bao-render: line 22 (content elided in the fixture)
+# bao-render: line 23 (content elided in the fixture)
+# bao-render: line 24 (content elided in the fixture)
+# bao-render: line 25 (content elided in the fixture)
+# bao-render: line 26 (content elided in the fixture)
+# bao-render: line 27 (content elided in the fixture)
+# bao-render: line 28 (content elided in the fixture)
+# bao-render: line 29 (content elided in the fixture)
+# bao-render: line 30 (content elided in the fixture)
+# bao-render: line 31 (content elided in the fixture)
+# bao-render: line 32 (content elided in the fixture)
+# bao-render: line 33 (content elided in the fixture)
+# bao-render: line 34 (content elided in the fixture)
+# bao-render: line 35 (content elided in the fixture)
+# bao-render: line 36 (content elided in the fixture)
+# bao-render: line 37 (content elided in the fixture)
+# bao-render: line 38 (content elided in the fixture)
+# bao-render: line 39 (content elided in the fixture)
+# bao-render: line 40 (content elided in the fixture)
+# bao-render: line 41 (content elided in the fixture)
+# bao-render: line 42 (content elided in the fixture)
+# bao-render: line 43 (content elided in the fixture)
+# bao-render: line 44 (content elided in the fixture)
+# bao-render: line 45 (content elided in the fixture)
+# bao-render: line 46 (content elided in the fixture)
+# bao-render: line 47 (content elided in the fixture)
+# bao-render: line 48 (content elided in the fixture)
+# bao-render: line 49 (content elided in the fixture)
+# bao-render: line 50 (content elided in the fixture)
+# bao-render: line 51 (content elided in the fixture)
+# bao-render: line 52 (content elided in the fixture)
+# bao-render: line 53 (content elided in the fixture)
+# bao-render: line 54 (content elided in the fixture)
+# bao-render: line 55 (content elided in the fixture)
+# bao-render: line 56 (content elided in the fixture)
+# bao-render: line 57 (content elided in the fixture)
+# bao-render: line 58 (content elided in the fixture)
+# bao-render: line 59 (content elided in the fixture)
+# bao-render: line 60 (content elided in the fixture)
+# bao-render: line 61 (content elided in the fixture)
+# bao-render: line 62 (content elided in the fixture)
+# bao-render: line 63 (content elided in the fixture)
+# bao-render: line 64 (content elided in the fixture)
+# bao-render: line 65 (content elided in the fixture)
+# bao-render: line 66 (content elided in the fixture)
+# bao-render: line 67 (content elided in the fixture)
+# bao-render: line 68 (content elided in the fixture)
+# bao-render: line 69 (content elided in the fixture)
+# bao-render: line 70 (content elided in the fixture)
+# bao-render: line 71 (content elided in the fixture)
+# bao-render: line 72 (content elided in the fixture)
+# bao-render: line 73 (content elided in the fixture)
+# bao-render: line 74 (content elided in the fixture)
+# bao-render: line 75 (content elided in the fixture)
+# bao-render: line 76 (content elided in the fixture)
+# bao-render: line 77 (content elided in the fixture)
+# bao-render: line 78 (content elided in the fixture)
+# bao-render: line 79 (content elided in the fixture)
+# bao-render: line 80 (content elided in the fixture)
+# bao-render: line 81 (content elided in the fixture)
+# bao-render: line 82 (content elided in the fixture)
+# bao-render: line 83 (content elided in the fixture)
+# bao-render: line 84 (content elided in the fixture)
+# bao-render: line 85 (content elided in the fixture)
+# bao-render: line 86 (content elided in the fixture)
+# bao-render: line 87 (content elided in the fixture)
+# bao-render: line 88 (content elided in the fixture)
+# bao-render: line 89 (content elided in the fixture)
+# bao-render: line 90 (content elided in the fixture)
+# bao-render: line 91 (content elided in the fixture)
+# bao-render: line 92 (content elided in the fixture)
+# bao-render: line 93 (content elided in the fixture)
+# bao-render: line 94 (content elided in the fixture)
+# bao-render: line 95 (content elided in the fixture)
+# bao-render: line 96 (content elided in the fixture)
+# bao-render: line 97 (content elided in the fixture)
+# bao-render: line 98 (content elided in the fixture)
+# bao-render: line 99 (content elided in the fixture)
+# bao-render: line 100 (content elided in the fixture)
+# bao-render: line 101 (content elided in the fixture)
+# bao-render: line 102 (content elided in the fixture)
+# bao-render: line 103 (content elided in the fixture)
+# bao-render: line 104 (content elided in the fixture)
+# bao-render: line 105 (content elided in the fixture)
+# bao-render: line 106 (content elided in the fixture)
+# bao-render: line 107 (content elided in the fixture)
+# bao-render: line 108 (content elided in the fixture)
+# bao-render: line 109 (content elided in the fixture)
+# bao-render: line 110 (content elided in the fixture)
+# bao-render: line 111 (content elided in the fixture)
+# bao-render: line 112 (content elided in the fixture)
+# bao-render: line 113 (content elided in the fixture)
+# bao-render: line 114 (content elided in the fixture)
+# bao-render: line 115 (content elided in the fixture)
+# bao-render: line 116 (content elided in the fixture)
+# bao-render: line 117 (content elided in the fixture)
+# bao-render: line 118 (content elided in the fixture)
+# bao-render: line 119 (content elided in the fixture)
+# bao-render: line 120 (content elided in the fixture)
+# bao-render: line 121 (content elided in the fixture)
+# bao-render: line 122 (content elided in the fixture)
+# bao-render: line 123 (content elided in the fixture)
+# bao-render: line 124 (content elided in the fixture)
+# bao-render: line 125 (content elided in the fixture)
+# bao-render: line 126 (content elided in the fixture)
+# bao-render: line 127 (content elided in the fixture)
+# bao-render: line 128 (content elided in the fixture)
+# bao-render: line 129 (content elided in the fixture)
+# bao-render: line 130 (content elided in the fixture)
+# bao-render: line 131 (content elided in the fixture)
+# bao-render: line 132 (content elided in the fixture)
+# bao-render: line 133 (content elided in the fixture)
+# bao-render: line 134 (content elided in the fixture)
+# bao-render: line 135 (content elided in the fixture)
+# bao-render: line 136 (content elided in the fixture)
+# bao-render: line 137 (content elided in the fixture)
+# bao-render: line 138 (content elided in the fixture)
+# bao-render: line 139 (content elided in the fixture)
+# bao-render: line 140 (content elided in the fixture)
+# bao-render: line 141 (content elided in the fixture)
+# bao-render: line 142 (content elided in the fixture)
+# bao-render: line 143 (content elided in the fixture)
+# bao-render: line 144 (content elided in the fixture)
+# bao-render: line 145 (content elided in the fixture)
+# bao-render: line 146 (content elided in the fixture)
+# bao-render: line 147 (content elided in the fixture)
+# bao-render: line 148 (content elided in the fixture)
+# bao-render: line 149 (content elided in the fixture)
+# bao-render: line 150 (content elided in the fixture)
+# bao-render: line 151 (content elided in the fixture)
+# bao-render: line 152 (content elided in the fixture)
+# bao-render: line 153 (content elided in the fixture)
+# bao-render: line 154 (content elided in the fixture)
+# bao-render: line 155 (content elided in the fixture)
+# bao-render: line 156 (content elided in the fixture)
+# bao-render: line 157 (content elided in the fixture)
+# bao-render: line 158 (content elided in the fixture)
+# bao-render: line 159 (content elided in the fixture)
+# bao-render: line 160 (content elided in the fixture)
+# bao-render: line 161 (content elided in the fixture)
+# bao-render: line 162 (content elided in the fixture)
+# bao-render: line 163 (content elided in the fixture)
+# bao-render: line 164 (content elided in the fixture)
+# bao-render: line 165 (content elided in the fixture)
+# bao-render: line 166 (content elided in the fixture)
+# bao-render: line 167 (content elided in the fixture)
+# bao-render: line 168 (content elided in the fixture)
+# bao-render: line 169 (content elided in the fixture)
+# bao-render: line 170 (content elided in the fixture)
+# bao-render: line 171 (content elided in the fixture)
+# bao-render: line 172 (content elided in the fixture)
+# bao-render: line 173 (content elided in the fixture)
+# bao-render: line 174 (content elided in the fixture)
+# bao-render: line 175 (content elided in the fixture)
+# bao-render: line 176 (content elided in the fixture)
+# bao-render: line 177 (content elided in the fixture)
+# bao-render: line 178 (content elided in the fixture)
+# bao-render: line 179 (content elided in the fixture)
+# bao-render: line 180 (content elided in the fixture)
+# bao-render: line 181 (content elided in the fixture)
+# bao-render: line 182 (content elided in the fixture)
+# bao-render: line 183 (content elided in the fixture)
+# bao-render: line 184 (content elided in the fixture)
+# bao-render: line 185 (content elided in the fixture)
+# bao-render: line 186 (content elided in the fixture)
+# bao-render: line 187 (content elided in the fixture)
+# bao-render: line 188 (content elided in the fixture)
+# bao-render: line 189 (content elided in the fixture)
+# bao-render: line 190 (content elided in the fixture)
+# bao-render: line 191 (content elided in the fixture)
+# bao-render: line 192 (content elided in the fixture)
+# bao-render: line 193 (content elided in the fixture)
+# bao-render: line 194 (content elided in the fixture)
+# bao-render: line 195 (content elided in the fixture)
+# bao-render: line 196 (content elided in the fixture)
+# bao-render: line 197 (content elided in the fixture)
+# bao-render: line 198 (content elided in the fixture)
+# bao-render: line 199 (content elided in the fixture)
+# bao-render: line 200 (content elided in the fixture)
+# bao-render: line 201 (content elided in the fixture)
+# bao-render: line 202 (content elided in the fixture)
+# bao-render: line 203 (content elided in the fixture)
+# bao-render: line 204 (content elided in the fixture)
+# bao-render: line 205 (content elided in the fixture)
+# bao-render: line 206 (content elided in the fixture)
+# bao-render: line 207 (content elided in the fixture)
+# bao-render: line 208 (content elided in the fixture)
+# bao-render: line 209 (content elided in the fixture)
+# bao-render: line 210 (content elided in the fixture)
+# bao-render: line 211 (content elided in the fixture)
+# bao-render: line 212 (content elided in the fixture)
+# bao-render: line 213 (content elided in the fixture)
+# bao-render: line 214 (content elided in the fixture)
+# bao-render: line 215 (content elided in the fixture)
+# bao-render: line 216 (content elided in the fixture)
+# bao-render: line 217 (content elided in the fixture)
+# bao-render: line 218 (content elided in the fixture)
+# bao-render: line 219 (content elided in the fixture)
+# bao-render: line 220 (content elided in the fixture)
+# bao-render: line 221 (content elided in the fixture)
+# bao-render: line 222 (content elided in the fixture)
+# bao-render: line 223 (content elided in the fixture)
+# bao-render: line 224 (content elided in the fixture)
+# bao-render: line 225 (content elided in the fixture)
+# bao-render: line 226 (content elided in the fixture)
+# bao-render: line 227 (content elided in the fixture)
+# bao-render: line 228 (content elided in the fixture)
+# bao-render: line 229 (content elided in the fixture)
+# bao-render: line 230 (content elided in the fixture)
+# bao-render: line 231 (content elided in the fixture)
+# bao-render: line 232 (content elided in the fixture)
+# bao-render: line 233 (content elided in the fixture)
+# bao-render: line 234 (content elided in the fixture)
+# bao-render: line 235 (content elided in the fixture)
+# bao-render: line 236 (content elided in the fixture)
+# bao-render: line 237 (content elided in the fixture)
+# bao-render: line 238 (content elided in the fixture)
+# bao-render: line 239 (content elided in the fixture)
+# bao-render: line 240 (content elided in the fixture)
+# bao-render: line 241 (content elided in the fixture)
+# bao-render: line 242 (content elided in the fixture)
+# bao-render: line 243 (content elided in the fixture)
+# bao-render: line 244 (content elided in the fixture)
+# bao-render: line 245 (content elided in the fixture)
+# bao-render: line 246 (content elided in the fixture)
+# bao-render: line 247 (content elided in the fixture)
+# bao-render: line 248 (content elided in the fixture)
+# bao-render: line 249 (content elided in the fixture)
+# bao-render: line 250 (content elided in the fixture)
+# bao-render: line 251 (content elided in the fixture)
+# bao-render: line 252 (content elided in the fixture)
+# bao-render: line 253 (content elided in the fixture)
+# bao-render: line 254 (content elided in the fixture)
+# bao-render: line 255 (content elided in the fixture)
+# bao-render: line 256 (content elided in the fixture)
+# bao-render: line 257 (content elided in the fixture)
+# bao-render: line 258 (content elided in the fixture)
+# bao-render: line 259 (content elided in the fixture)
+# bao-render: line 260 (content elided in the fixture)
+# bao-render: line 261 (content elided in the fixture)
+# bao-render: line 262 (content elided in the fixture)
+# bao-render: line 263 (content elided in the fixture)
+# bao-render: line 264 (content elided in the fixture)
+# bao-render: line 265 (content elided in the fixture)
+# bao-render: line 266 (content elided in the fixture)
+# bao-render: line 267 (content elided in the fixture)
+# bao-render: line 268 (content elided in the fixture)
+# bao-render: line 269 (content elided in the fixture)
+# bao-render: line 270 (content elided in the fixture)
+# bao-render: line 271 (content elided in the fixture)
+# bao-render: line 272 (content elided in the fixture)
+# bao-render: line 273 (content elided in the fixture)
+# bao-render: line 274 (content elided in the fixture)
+# bao-render: line 275 (content elided in the fixture)
+# bao-render: line 276 (content elided in the fixture)
+# bao-render: line 277 (content elided in the fixture)
+# bao-render: line 278 (content elided in the fixture)
+# bao-render: line 279 (content elided in the fixture)
+# bao-render: line 280 (content elided in the fixture)
+# bao-render: line 281 (content elided in the fixture)
+# bao-render: line 282 (content elided in the fixture)
+# bao-render: line 283 (content elided in the fixture)
+# bao-render: line 284 (content elided in the fixture)
+# bao-render: line 285 (content elided in the fixture)
+# bao-render: line 286 (content elided in the fixture)
+# bao-render: line 287 (content elided in the fixture)
+# bao-render: line 288 (content elided in the fixture)
+# bao-render: line 289 (content elided in the fixture)
+# bao-render: line 290 (content elided in the fixture)
+# bao-render: line 291 (content elided in the fixture)
+# bao-render: line 292 (content elided in the fixture)
+# bao-render: line 293 (content elided in the fixture)
+# bao-render: line 294 (content elided in the fixture)
+# bao-render: line 295 (content elided in the fixture)
+# bao-render: line 296 (content elided in the fixture)
+# bao-render: line 297 (content elided in the fixture)
+# bao-render: line 298 (content elided in the fixture)
+# bao-render: line 299 (content elided in the fixture)
+# bao-render: line 300 (content elided in the fixture)
+# bao-render: line 301 (content elided in the fixture)
+# bao-render: line 302 (content elided in the fixture)
+# bao-render: line 303 (content elided in the fixture)
+# bao-render: line 304 (content elided in the fixture)
+# bao-render: line 305 (content elided in the fixture)
+# bao-render: line 306 (content elided in the fixture)
+# bao-render: line 307 (content elided in the fixture)
+# bao-render: line 308 (content elided in the fixture)
+# bao-render: line 309 (content elided in the fixture)
+# bao-render: line 310 (content elided in the fixture)
+# bao-render: line 311 (content elided in the fixture)
+# bao-render: line 312 (content elided in the fixture)
+# bao-render: line 313 (content elided in the fixture)
+# bao-render: line 314 (content elided in the fixture)
+# bao-render: line 315 (content elided in the fixture)
+# bao-render: line 316 (content elided in the fixture)
+# bao-render: line 317 (content elided in the fixture)
+# bao-render: line 318 (content elided in the fixture)
+# bao-render: line 319 (content elided in the fixture)
+# bao-render: line 320 (content elided in the fixture)
+# bao-render: line 321 (content elided in the fixture)
+# bao-render: line 322 (content elided in the fixture)
+# bao-render: line 323 (content elided in the fixture)
+# bao-render: line 324 (content elided in the fixture)
+# bao-render: line 325 (content elided in the fixture)
+# bao-render: line 326 (content elided in the fixture)
+# bao-render: line 327 (content elided in the fixture)
+# bao-render: line 328 (content elided in the fixture)
+# bao-render: line 329 (content elided in the fixture)
+# bao-render: line 330 (content elided in the fixture)
+# bao-render: line 331 (content elided in the fixture)
+# bao-render: line 332 (content elided in the fixture)
+# bao-render: line 333 (content elided in the fixture)
+# bao-render: line 334 (content elided in the fixture)
+# bao-render: line 335 (content elided in the fixture)
+# bao-render: line 336 (content elided in the fixture)
+# bao-render: line 337 (content elided in the fixture)
+# bao-render: line 338 (content elided in the fixture)
+# bao-render: line 339 (content elided in the fixture)
+# bao-render: line 340 (content elided in the fixture)
+# bao-render: line 341 (content elided in the fixture)
+# bao-render: line 342 (content elided in the fixture)
+# bao-render: line 343 (content elided in the fixture)
+# bao-render: line 344 (content elided in the fixture)
+# bao-render: line 345 (content elided in the fixture)
+# bao-render: line 346 (content elided in the fixture)
+# bao-render: line 347 (content elided in the fixture)
+# bao-render: line 348 (content elided in the fixture)
+# bao-render: line 349 (content elided in the fixture)
+# bao-render: line 350 (content elided in the fixture)
+# bao-render: line 351 (content elided in the fixture)
+# bao-render: line 352 (content elided in the fixture)
+# bao-render: line 353 (content elided in the fixture)
+# bao-render: line 354 (content elided in the fixture)
+# bao-render: line 355 (content elided in the fixture)
+# bao-render: line 356 (content elided in the fixture)
+# bao-render: line 357 (content elided in the fixture)
+# bao-render: line 358 (content elided in the fixture)
+# bao-render: line 359 (content elided in the fixture)
+# bao-render: line 360 (content elided in the fixture)
+# bao-render: line 361 (content elided in the fixture)
+# bao-render: line 362 (content elided in the fixture)
+# bao-render: line 363 (content elided in the fixture)
+# bao-render: line 364 (content elided in the fixture)
+# bao-render: line 365 (content elided in the fixture)
+# bao-render: line 366 (content elided in the fixture)
+# bao-render: line 367 (content elided in the fixture)
+# bao-render: line 368 (content elided in the fixture)
+# bao-render: line 369 (content elided in the fixture)
+# bao-render: line 370 (content elided in the fixture)
+# bao-render: line 371 (content elided in the fixture)
+# bao-render: line 372 (content elided in the fixture)
+# bao-render: line 373 (content elided in the fixture)
+# bao-render: line 374 (content elided in the fixture)
+# bao-render: line 375 (content elided in the fixture)
+# bao-render: line 376 (content elided in the fixture)
+# bao-render: line 377 (content elided in the fixture)
```

### C28 🟡 bao&#95;agent&#58; Install bao-render-notify &#40;the consumer wrapper, same script&#41;

changed on pi 1/4

1 host(s): pi-01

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

### C29 🟡 bao&#95;agent&#58; Create the render manifest and state directories

changed on pi 1/4

1 host(s): pi-01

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

### C30 🟡 bao&#95;agent&#58; Create the token and template directories of host-pi-01

changed on pi 1/4

1 host(s): pi-01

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

### C31 🟡 bao&#95;agent&#58; Create the identity directory of host-pi-01

changed on pi 1/4

1 host(s): pi-01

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

### C32 🟡 bao&#95;agent&#58; Write the agent config of host-pi-01

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmpsv7vmokk/agent.hcl.j2
@@ -0,0 +1,53 @@
+# Managed by Ansible (config repo) (bao_agent host-pi-01). OpenBao Agent, TLS cert auth.
+#   /var/lib/bao-agent/host-pi-01/identity/client.{crt,key} --auth/cert role host-pi-01--​> token -> /var/lib/bao-agent/host-pi-01/token
+#   The cert is re-issued from pki-identity/issue/host-pi-01 by bao-agent-renew-host-pi-01.timer.
+# Bootstrap / re-bootstrap after the cert expired: break-glass (config-repo lode/bao-agent.md).
+
+vault {
+  address = "https://vault.example.internal:8200"
+  retry {
+    num_retries = -1
+  }
+}
+
+auto_auth {
+  method "cert" {
+    mount_path = "auth/cert"
+    config = {
+      name        = "host-pi-01"
+      client_cert = "/var/lib/bao-agent/host-pi-01/identity/client.crt"
+      client_key  = "/var/lib/bao-agent/host-pi-01/identity/client.key"
+      reload      = true
+    }
+  }
+
+  sink "file" {
+    config = {
+      path = "/var/lib/bao-agent/host-pi-01/token"
+      mode = 0600
+    }
+  }
+}
+
+template_config {
+  # Never exit on a failed fetch: keep the current files, keep retrying; alerts watch the expiry.
+  exit_on_retry_failure = false
+}
+
+# The identity cert itself is re-issued by bao-agent-renew-host-pi-01, not by a pkiCert
+# template here: consul-template re-fetches PKI certs at a random 85-95% of their life, which
+# leaves too little room for an outage.
+
+# Metrics only (auth success/failure, token renewals). No API proxy, no cache.
+listener "tcp" {
+  address     = "127.0.0.1:9106"
+  tls_disable = true
+  role        = "metrics_only"
+}
+
+# auth_success/failure only move at login (at least every 72h, the token max TTL). go-metrics drops a
+# series not updated within the retention, so it must outlive the longest gap between logins.
+telemetry {
+  prometheus_retention_time = "80h"
+  disable_hostname          = true
+}
```

### C33 🟡 bao&#95;agent&#58; Write the bootstrap facts of host-pi-01

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /etc/openbao-agent/host-pi-01.json
@@ -0,0 +1,10 @@
+{
+  "address": "https://vault.example.internal:8200",
+  "ca_cert": "",
+  "common_name": "host.pi-01",
+  "group": "root",
+  "identity_dir": "/var/lib/bao-agent/host-pi-01/identity",
+  "name": "host-pi-01",
+  "unit": "bao-agent-host-pi-01.service",
+  "user": "root"
+}
```

### C34 🟡 bao&#95;agent&#58; Write the systemd units of host-pi-01

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmpd3zi11sb/bao-agent.service.j2
@@ -0,0 +1,23 @@
+# Managed by Ansible (config repo) (bao_agent host-pi-01)
+[Unit]
+Description=OpenBao Agent host-pi-01: TLS cert auth, self-renewing client cert
+After=network-online.target
+Wants=network-online.target
+
+[Service]
+Type=simple
+User=root
+Group=root
+ExecStart=/usr/local/lib/openbao/2.7.2/bao agent -config=/etc/openbao-agent/host-pi-01.hcl
+Restart=always
+RestartSec=15
+UMask=0077
+NoNewPrivileges=true
+PrivateTmp=true
+ProtectSystem=strict
+ReadWritePaths=/var/lib/bao-agent/host-pi-01/identity /var/lib/bao-agent/host-pi-01
+CapabilityBoundingSet=
+AmbientCapabilities=
+
+[Install]
+WantedBy=multi-user.target

--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmpiv1zms6z/bao-agent-renew.service.j2
@@ -0,0 +1,14 @@
+# Managed by Ansible (config repo) (bao_agent host-pi-01)
+[Unit]
+Description=Re-issue the client cert of OpenBao Agent host-pi-01 at 0.6 of its life
+After=bao-agent-host-pi-01.service
+
+[Service]
+Type=oneshot
+User=root
+Group=root
+UMask=0077
+NoNewPrivileges=true
+ProtectSystem=strict
+ReadWritePaths=/var/lib/bao-agent/host-pi-01/identity
+ExecStart=/usr/local/sbin/bao-agent-renew --address https://vault.example.internal:8200 --pki-mount pki-identity --role host-pi-01 --cn host.pi-01 --ttl 72h --dir /var/lib/bao-agent/host-pi-01/identity --sink /var/lib/bao-agent/host-pi-01/token --renew-at 0.6

--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmpqsj5sf00/bao-agent-renew.timer.j2
@@ -0,0 +1,11 @@
+# Managed by Ansible (config repo) (bao_agent host-pi-01)
+[Unit]
+Description=Check the client cert of OpenBao Agent host-pi-01 every 10min
+
+[Timer]
+OnBootSec=2min
+OnUnitActiveSec=10min
+RandomizedDelaySec=60
+
+[Install]
+WantedBy=timers.target

--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmpeybnbd0j/bao-agent-metrics.service.j2
@@ -0,0 +1,8 @@
+# Managed by Ansible (config repo) (bao_agent host-pi-01)
+[Unit]
+Description=bao_agent_* textfile metrics for OpenBao Agent host-pi-01
+
+[Service]
+Type=oneshot
+ExecStart=/usr/local/sbin/bao-agent-metrics --agent host-pi-01 --role host-pi-01 --unit bao-agent-host-pi-01.service --sink /var/lib/bao-agent/host-pi-01/token --url http://127.0.0.1:9106/agent/v1/metrics?format=prometheus --out /var/lib/prometheus/node-exporter/bao_agent_host-pi-01.prom --bootstrapped --cert client=/var/lib/bao-agent/host-pi-01/identity/client.crt=renew-timer=0.667
+

--- before
+++ /home/runner/.ansible/tmp/ansible-local-100382d05f04hy/tmp_peyzshv/bao-agent-metrics.timer.j2
@@ -0,0 +1,10 @@
+# Managed by Ansible (config repo) (bao_agent host-pi-01)
+[Unit]
+Description=bao_agent_* metrics for host-pi-01 every minute
+
+[Timer]
+OnBootSec=1min
+OnUnitActiveSec=1min
+
+[Install]
+WantedBy=timers.target
```

### C35 🟡 bao&#95;agent&#58; Report the seed &#40;check mode&#41;&#58; host-pi-01

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C36 🟡 ssh&#95;host&#95;cert&#58; State directory of ssh-host-cert-renew

changed on pi 1/4

1 host(s): pi-01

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

### C37 🟡 ssh&#95;host&#95;cert&#58; Host CA public key and the CA-only known&#95;hosts the check uses

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /etc/ssh/ssh_host_ca.pub
@@ -0,0 +1 @@
+ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY018B38AA16

--- before
+++ /etc/ssh/ssh_host_cert_renew.known_hosts
@@ -0,0 +1,3 @@
+# Managed by Ansible (config repo) (ssh_host_cert): what ssh-host-cert-renew trusts when it checks the cert sshd
+# serves: ONLY our host CA for this host's names, plus the reviewed @revoked lines from the inventory.
+@cert-authority 192.0.2.10,pi-01,example.internal ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY018B38AA16
```

### C38 🟡 ad&#95;login&#58; Kerberos client config &#40;krb5.conf&#41;

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/krb5.conf
+++ /etc/krb5.conf
@@ -0,0 +1,17 @@
+# Managed by Ansible (config repo) (ad_login)
+[libdefaults]
+    default_realm = example.internal
+    dns_lookup_realm = false
+    dns_lookup_kdc = true
+    rdns = false
+    udp_preference_limit = 0
+
+[realms]
+    example.internal = {
+        kdc = example.internal
+        kdc = example.internal
+    }
+
+[domain_realm]
+    .example.internal = example.internal
+    example.internal = example.internal
```

### C39 🟡 chrony&#58; Chrony config

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/chrony/chrony.conf
+++ /etc/chrony/chrony.conf
@@ -1,47 +1,12 @@
-# Welcome to the chrony configuration file. See chrony.conf(5) for more
-# information about usable directives.
+# Managed by Ansible (config repo) (chrony role, port of Puppet the legacy ntp module)
+# Preferred: satellite reference clock. Fallback: MAAS chrony (stratum 2, same source).
+server 192.0.2.11 iburst prefer trust
+server 192.0.2.12 iburst
 
-# Use Debian vendor zone.
-pool 2.debian.pool.ntp.org iburst
-
-# Use time sources from DHCP.
-sourcedir /run/chrony-dhcp
-
-# Use NTP sources found in /etc/chrony/sources.d.
-sourcedir /etc/chrony/sources.d
-
-# This directive specifies the location of the file containing ID/key pairs for
-# NTP authentication.
 keyfile /etc/chrony/chrony.keys
-
-# This directive specifies the file into which chronyd will store the rate
-# information.
 driftfile /var/lib/chrony/chrony.drift
-
-# Save NTS keys and cookies.
 ntsdumpdir /var/lib/chrony
-
-# Uncomment the following line to turn logging on.
-#log tracking measurements statistics
-
-# Log files location.
 logdir /var/log/chrony
-
-# Stop bad estimates upsetting machine clock.
 maxupdateskew 100.0
-
-# This directive enables kernel synchronisation (every 11 minutes) of the
-# real-time clock. Note that it can't be used along with the 'rtcfile' directive.
 rtcsync
-
-# Step the system clock instead of slewing it if the adjustment is larger than
-# one second, but only in the first three clock updates.
 makestep 1 3
-
-# Get TAI-UTC offset and leap seconds from the system tz database.
-# This directive must be commented out when using time sources serving
-# leap-smeared time.
-leapseclist /usr/share/zoneinfo/leap-seconds.list
-
-# Include configuration files found in /etc/chrony/conf.d.
-confdir /etc/chrony/conf.d
```

### C40 🟡 chrony&#58; Restart chrony

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C41 🟡 node&#95;exporter&#58; Host checks timer running

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C42 🟡 syslog&#95;forward&#58; Forward config

changed on pi 1/4

1 host(s): pi-01

```diff
--- /etc/rsyslog.d/60-loki-forward.conf
+++ /etc/rsyslog.d/60-loki-forward.conf
@@ -0,0 +1,25 @@
+# Managed by Ansible (config repo) (role syslog_forward). Forwards this host's log to Loki via the LAN syslog
+# listener (log-collector). Local logging is unchanged.
+
+ruleset(name="loki_forward") {
+  action(
+    type="omfwd"
+    target="192.0.2.13"
+    port="514"
+    protocol="tcp"
+    template="RSYSLOG_SyslogProtocol23Format"
+    action.resumeRetryCount="-1"
+    action.resumeInterval="10"
+    queue.type="LinkedList"
+    queue.size="20000"
+    queue.filename="loki_forward"
+    queue.maxDiskSpace="100m"
+    queue.saveOnShutdown="on"
+    queue.timeoutEnqueue="0"
+  )
+}
+
+# Everything but debug.
+if $syslogseverity <= 6 then {
+  call loki_forward
+}
```

### C43 🟡 syslog&#95;forward&#58; Restart rsyslog

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C44 🟡 nebula&#95;sync&#58; Timer

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C45 🟡 pihole&#95;install&#58; Set the web password

changed on pi 1/4

1 host(s): pi-01

_no_log task: changed, details hidden._

### C46 🟡 ssh&#95;host&#95;cert&#58; Units of ssh-host-cert-renew

changed on pi 1/4

1 host(s): pi-01

```diff
--- before
+++ /home/runner/.ansible/tmp/ansible-local-107723x7z0exrr/tmpa2lywhvf/ssh-host-cert-renew.service.j2
@@ -0,0 +1,15 @@
+# Managed by Ansible (config repo) (ssh_host_cert): the host re-signs its own SSH host cert with its OpenBao agent's
+# token (bao_agent identity host-pi-01). lode/ssh-host-ca.md "Renewal".
+[Unit]
+Description=Renew the SSH host cert via OpenBao agent host-pi-01 (< 30.0 days left)
+After=network-online.target bao-agent-host-pi-01.service
+
+[Service]
+Type=oneshot
+UMask=0022
+NoNewPrivileges=true
+PrivateTmp=true
+ProtectSystem=strict
+ProtectHome=true
+ReadWritePaths=/etc/ssh /var/lib/prometheus/node-exporter /var/lib/ssh-host-cert-renew /var/log /run
+ExecStart=/usr/local/sbin/ssh-host-cert-renew --identity host-pi-01 --address https://vault.example.internal:8200 --sink /var/lib/bao-agent/host-pi-01/token --sign-path ssh-host-signer/sign/host --principals 192.0.2.10,pi-01,example.internal --alias pi-01 --port 22 --ca-key /etc/ssh/ssh_host_ca.pub --known-hosts /etc/ssh/ssh_host_cert_renew.known_hosts --key /etc/ssh/ssh_host_ed25519_key.pub --cert /etc/ssh/ssh_host_ed25519_key-cert.pub --renew-before 2592000 --textfile-dir /var/lib/prometheus/node-exporter --audit-log /var/log/ssh-host-cert.log --state /var/lib/ssh-host-cert-renew

--- before
+++ /home/runner/.ansible/tmp/ansible-local-107723x7z0exrr/tmplhswawvr/ssh-host-cert-renew.timer.j2
@@ -0,0 +1,11 @@
+# Managed by Ansible (config repo) (ssh_host_cert)
+[Unit]
+Description=Check the SSH host cert every 1h and renew it when due
+
+[Timer]
+OnBootSec=5min
+OnUnitActiveSec=1h
+RandomizedDelaySec=300
+
+[Install]
+WantedBy=timers.target
```

### C47 🟡 ssh&#95;known&#95;hosts&#58; Fleet host keys

changed on daq 3/3 · pi 4/4 (unexpected)

variant 1: 6 host(s): daq-01, daq-02, daq-03, pi-02, pi-03, pi-04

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

variant 2: 1 host(s): pi-01

```diff
--- /etc/ssh/ssh_known_hosts (content)
+++ /etc/ssh/ssh_known_hosts (content)
@@ -0,0 +1,30 @@
+# BEGIN ANSIBLE MANAGED: fleet host keys (ssh_known_hosts role)
+# Reviewed SSH host keys for this inventory (ssh-keyscan at bootstrap, fingerprints checked
+# on the console). Used by CI as UserKnownHostsFile and deployed by the ssh_known_hosts role.
+# build-01 (2026-11-23): same key Pip's own SSH trusted when example set the Mac up.
+build-01,example.internal,192.0.2.14 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY022964F856
+# build-02 (2026-12-04): read as builder over Pip's key-authenticated SSH (/etc/ssh/ssh_host_ed25519_key.pub)
+# == what sshd serves on 192.0.2.15 (SHA256:EXAMPLEFINGERPRINT).
+build-02,example.internal,192.0.2.15 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY03BF6843DD
+# Pis (2026-11-24): ssh-keyscan -t ed25519 <ip> from controller, compared with ssh-keygen -lf on the host over pi@ SSH
+# (LAN, not console). pi-02 answers on eth0 192.0.2.11 and wlan0 192.0.2.16 with the same key.
+# 192.0.2.16:22 SSH-2.0-OpenSSH_10.0p2 Raspbian-7+deb13u4
+pi-02,example.internal,192.0.2.11,192.0.2.16 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY0473910CA3
+# 192.0.2.17:22 SSH-2.0-OpenSSH_9.2p1 Debian-2+deb12u10
+pi-03,example.internal,192.0.2.17 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY053331DB6C
+# 192.0.2.18:22 SSH-2.0-OpenSSH_10.0p2 Debian-7+deb13u4
+daq-01,example.internal,192.0.2.18 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY06609CBE4B
+# 192.0.2.19:22 SSH-2.0-OpenSSH_8.4p1 Raspbian-5+deb11u7
+daq-02,example.internal,192.0.2.19 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY071B19E058
+# 192.0.2.10:22 SSH-2.0-OpenSSH_10.0p2 (rebuilt on NVMe 2026-12-16; SHA256:EXAMPLEFINGERPRINT)
+pi-01,example.internal,192.0.2.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY08B4B1BA0A
+# 192.0.2.20:22 SSH-2.0-OpenSSH_8.4p1 (daq-03; verified 2026-11-24 against ssh-keygen -lf over pi@: SHA256:EXAMPLEFINGERPRINT)
+daq-03,192.0.2.20 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY09123EE0E7
+pi-04,192.0.2.21 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY10D58517B6
+# SSH host CA (2026-12-01, lode/ssh-host-ca.md): core OpenBao ssh-host-signer/ (SHA256:EXAMPLEFINGERPRINT,
+# fetched from https://vault.example.internal:8200/v1/ssh-host-signer/public_key over verified TLS). Trusted only for the fleet:
+# the Users LAN the Pis and the Mac are on, their router DNS names and inventory aliases. The CA signs only each host's
+# exact principal set (infra/terraform local.ssh_host_ca_hosts). The pinned lines above stay until every host has a cert
+# (removing them is its own MR). `@revoked` lines (old keys of rekeyed hosts) go below.
+@cert-authority 192.0.2.*,*.example.internal,pi-02,pi-03,daq-01,daq-02,pi-01,daq-03,pi-04,build-01,build-02 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEXAMPLEKEY018B38AA16
+# END ANSIBLE MANAGED: fleet host keys (ssh_known_hosts role)
```

### C48 🟡 ad&#95;login&#58; SSSD, adcli, Kerberos packages

changed on pi 1/4

1 host(s): pi-01

```diff
The following additional packages will be installed:
  libavahi-client3 libbasicobjects0t64 libcares2 libcollection4t64 libcrack2
  libdhash1t64 libgssrpc4t64 libini-config5t64 libkadm5clnt-mit12
  libkadm5srv-mit12 libkdb5-10t64 libldb2 libnfsidmap1 libpam-pwquality
  libpath-utils1t64 libpwquality-common libpwquality1 libref-array1t64
  libsasl2-modules-gssapi-mit libsmbclient0 libsss-certmap0 libsss-idmap0
  libsss-nss-idmap0 libtdb1 libtevent0t64 python3-sss python3-systemd
  samba-libs sssd-ad-common sssd-common sssd-krb5-common
Suggested packages:
  krb5-k5tls krb5-doc libsss-sudo
Recommended packages:
  krb5-config cracklib-runtime sssd sssd-dbus
The following NEW packages will be installed:
  adcli krb5-user libavahi-client3 libbasicobjects0t64 libcares2
  libcollection4t64 libcrack2 libdhash1t64 libgssrpc4t64 libini-config5t64
  libkadm5clnt-mit12 libkadm5srv-mit12 libkdb5-10t64 libldb2 libnfsidmap1
  libnss-sss libpam-pwquality libpam-sss libpath-utils1t64 libpwquality-common
  libpwquality1 libref-array1t64 libsasl2-modules-gssapi-mit libsmbclient0
  libsss-certmap0 libsss-idmap0 libsss-nss-idmap0 libtdb1 libtevent0t64
  python3-sss python3-systemd samba-libs sssd-ad sssd-ad-common sssd-common
  sssd-krb5-common sssd-tools
0 upgraded, 37 newly installed, 0 to remove and 0 not upgraded.
```

### C49 🟡 access&#95;guard&#58; Access is intact

changed on pi 1/4

1 host(s): pi-01

_changed, no diff reported by the module_

### C50 🟡 macos&#95;base&#58; Pending base changes &#40;check mode&#41;

changed on build 1/2 (unexpected)

1 host(s): build-02

_changed, no diff reported by the module_

## Cohorts

| class | cohort | hosts | changes |
|---|---|---|---|
| build | A | build-01 | 0 |
| build | B | build-02 | 1 |
| daq | A | daq-01, daq-02, daq-03 | 1 |
| pi | A | pi-02, pi-03, pi-04 | 1 |
| pi | B | pi-01 | 49 |

## Hosts

| host | class | state | changed | failed |
|---|---|---|---|---|
| build-01 | build | ✅ ok | 0 | 0 |
| build-02 | build | 🟡 changed | 1 | 0 |
| daq-01 | daq | 🟡 changed | 1 | 0 |
| daq-02 | daq | 🟡 changed | 1 | 0 |
| daq-03 | daq | 🟡 changed | 1 | 0 |
| pi-01 | pi | 🟡 changed | 49 | 0 |
| pi-02 | pi | 🟡 changed | 1 | 0 |
| pi-03 | pi | 🟡 changed | 1 | 0 |
| pi-04 | pi | 🟡 changed | 1 | 0 |

## Task results by host

### build-02
- 🟡 changed: Pending base changes &#40;check mode&#41; (macos&#95;base) → C50

### daq-01
- 🟡 changed: Fleet host keys (ssh&#95;known&#95;hosts) → C47

### daq-02
- 🟡 changed: Fleet host keys (ssh&#95;known&#95;hosts) → C47

### daq-03
- 🟡 changed: Fleet host keys (ssh&#95;known&#95;hosts) → C47

### pi-01
- 🟡 changed: Hardening drop-in (sshd) → C1
- 🟡 changed: CA public key (ssh&#95;user&#95;ca) → C2
- 🟡 changed: Principals directory (ssh&#95;user&#95;ca) → C3
- 🟡 changed: Principals per account (ssh&#95;user&#95;ca) → C4
- 🟡 changed: CA drop-in (ssh&#95;user&#95;ca) → C5
- 🟡 changed: Chrony package (chrony) → C6
- 🟡 changed: Unattended-upgrades package (unattended&#95;upgrades) → C7
- 🟡 changed: Periodic settings (unattended&#95;upgrades) → C8
- 🟡 changed: Security-only origins, no automatic reboot (unattended&#95;upgrades) → C9
- 🟡 changed: Node exporter packages (node&#95;exporter) → C10
- 🟡 changed: Install the wanted helpers (node&#95;exporter) → C11
- 🟡 changed: Mask nvmf-autoconnect where NVMe-oF isn't configured &#40;nvme-cli enables it; it fails without config&#41; (node&#95;exporter) → C12
- 🟡 changed: Host checks script (node&#95;exporter) → C13
- 🟡 changed: Host checks units (node&#95;exporter) → C14
- 🟡 changed: Reload ssh service (sshd) → C15
- 🟡 changed: Reload ssh service &#40;user CA&#41; (ssh&#95;user&#95;ca) → C16
- 🟡 changed: Rsyslog package (syslog&#95;forward) → C17
- 🟡 changed: Config directory (pihole&#95;install) → C18
- 🟡 changed: Preseed pihole.toml &#40;unattended install, no random password&#41; (pihole&#95;install) → C19
- 🟡 changed: Pinned installer (pihole&#95;install) → C20
- 🟡 changed: Release directory (nebula&#95;sync) → C21
- 🟡 changed: Config directory (nebula&#95;sync) → C22
- 🟡 changed: Env file &#40;secrets&#41; (nebula&#95;sync) → C23
- 🟡 changed: Units (nebula&#95;sync) → C24
- 🟡 changed: Create the binary and config directories (bao&#95;agent) → C25
- 🟡 changed: Install the helper scripts (bao&#95;agent) → C26
- 🟡 changed: Install bao-render &#40;install, notify, metrics&#41; (bao&#95;agent) → C27
- 🟡 changed: Install bao-render-notify &#40;the consumer wrapper, same script&#41; (bao&#95;agent) → C28
- 🟡 changed: Create the render manifest and state directories (bao&#95;agent) → C29
- 🟡 changed: Create the token and template directories of host-pi-01 (bao&#95;agent) → C30
- 🟡 changed: Create the identity directory of host-pi-01 (bao&#95;agent) → C31
- 🟡 changed: Write the agent config of host-pi-01 (bao&#95;agent) → C32
- 🟡 changed: Write the bootstrap facts of host-pi-01 (bao&#95;agent) → C33
- 🟡 changed: Write the systemd units of host-pi-01 (bao&#95;agent) → C34
- 🟡 changed: Report the seed &#40;check mode&#41;&#58; host-pi-01 (bao&#95;agent) → C35
- 🟡 changed: State directory of ssh-host-cert-renew (ssh&#95;host&#95;cert) → C36
- 🟡 changed: Host CA public key and the CA-only known&#95;hosts the check uses (ssh&#95;host&#95;cert) → C37
- 🟡 changed: Kerberos client config &#40;krb5.conf&#41; (ad&#95;login) → C38
- 🟡 changed: Chrony config (chrony) → C39
- 🟡 changed: Restart chrony (chrony) → C40
- 🟡 changed: Host checks timer running (node&#95;exporter) → C41
- 🟡 changed: Forward config (syslog&#95;forward) → C42
- 🟡 changed: Restart rsyslog (syslog&#95;forward) → C43
- 🟡 changed: Timer (nebula&#95;sync) → C44
- 🟡 changed: Set the web password (pihole&#95;install) → C45
- 🟡 changed: Units of ssh-host-cert-renew (ssh&#95;host&#95;cert) → C46
- 🟡 changed: Fleet host keys (ssh&#95;known&#95;hosts) → C47
- 🟡 changed: SSSD, adcli, Kerberos packages (ad&#95;login) → C48
- 🟡 changed: Access is intact (access&#95;guard) → C49

### pi-02
- 🟡 changed: Fleet host keys (ssh&#95;known&#95;hosts) → C47

### pi-03
- 🟡 changed: Fleet host keys (ssh&#95;known&#95;hosts) → C47

### pi-04
- 🟡 changed: Fleet host keys (ssh&#95;known&#95;hosts) → C47

## Scope

all hosts

- docs/dns.md: ignored
- lode/dns.md: ignored
- inventories/lab/host&#95;vars/pi-01.yml: host pi-01
- inventories/lab/known&#95;hosts: not a known host/group/role file
- roles/nebula&#95;sync/tasks/main.yml: role nebula&#95;sync &#40;play in site.yml targets all&#58;&#33;build&#95;only&#41;
- roles/pihole&#95;ftl/tasks/main.yml: role pihole&#95;ftl &#40;play in site.yml targets all&#58;&#33;build&#95;only&#41;
- roles/pihole&#95;install/tasks/main.yml: role pihole&#95;install &#40;play in site.yml targets all&#58;&#33;build&#95;only&#41;
- site.yml: top-level playbook
