### ferry plan: `lab` @ `89a8601a`

**❌ plan is not clean** (apply will be refused) · 10/12 hosts change · 3 distinct changes (18 task results) · ⚠️ 4 unexpected

**Classes:** `compute` 6 · `daq` 2 · `storage` 3 · `unclassified` 1

**Expected** (from this change's files): roles `sshd`

#### ⚠️ Unexpected

<details><summary>❌ <b>failed:</b> <code>sshd</code>: Hardening drop-in → <code>daq-01</code></summary>

```
Destination /etc/ssh not writable
```

</details>

<details><summary>🔀 <b>not from this change:</b> <code>unattended_upgrades</code>: Refresh the apt cache → compute 3/6</summary>

_changed, no diff reported by the module_

</details>

<details><summary>≠ <b>differs from its class peers:</b> <code>sshd</code>: Hardening drop-in → <code>storage-03</code> (storage, 2-line delta)</summary>

```diff
--- peers
+++ this host
@@ -4,2 +4,2 @@
 +PermitRootLogin no
-+PasswordAuthentication no
++PasswordAuthentication yes
```

</details>

<details><summary>∅ <b>missing on class peers:</b> <code>sshd</code>: Reload ssh → <code>compute-06</code> (compute&#58; 5/6 get it)</summary>

_changed, no diff reported by the module_

</details>

<details><summary>✔ As expected: 2 distinct changes, 15 task results</summary>

**`sshd`** (2)

<details><summary>Hardening drop-in → compute 6/6 · storage 3/3 · unclassified 1/1 · 5-line diff, 1 other variant(s)</summary>

```diff
--- /etc/ssh/sshd_config.d/hardening.conf
+++ /etc/ssh/sshd_config.d/hardening.conf
@@ -0,0 +1,2 @@
+PermitRootLogin no
+PasswordAuthentication no
```

</details>

- Reload ssh → compute 5/6 · changed, no diff reported by the module

</details>

**Cohorts:** `compute` A=3 (3 changes) B=2 (2 changes) C=1 (1 change) · `daq` A=1 (1 change) B=1 (0 changes) · `storage` A=2 (1 change) B=1 (1 change) · `unclassified` A=1 (1 change)

**Scope:** all · 1 changed file(s)

<details><summary>why</summary>

- roles/sshd/templates/hardening.conf.j2: role sshd -&#62; all

</details>

📄 **Full report:** [ferry plan (lab)](https://example.invalid/runs/1)

---
Apply: run the manual `ferry:apply` job in this MR's pipeline. It re-checks that this plan is for the MR head commit, is clean and recent, that the MR is approved and mergeable, and that this MR holds the inventory lock.

<!-- ferry:plan {"clean": false, "inventory": "lab", "sha": "89a8601a00000000000000000000000000000000", "v": 1} -->