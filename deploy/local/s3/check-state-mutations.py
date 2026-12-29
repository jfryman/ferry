#!/usr/bin/env python3
"""Check that focused tests reject deliberately broken S3 ownership rules.

Why: passing schedules alone do not establish that their safety oracles work.
Who: developers, with the project's Python 3.13 test environment.
Usage: PYTHONPATH=src python deploy/local/s3/check-state-mutations.py
Changes: creates temporary mutated modules and pytest files; never changes the
checkout, contacts a service, or installs a dependency. Each mutation must fail
its named test. A baseline run must pass first; output names every mutation.
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "src/ferry/s3state.py"
RULES = "tests/test_s3state.py::"
FINE = "tests/test_s3state_interleavings.py::"

# Each replacement names one behavior, with an oracle exercising that behavior.
MUTATIONS = [
    ("versioning-age-check-removed", [("now - self._versioning_off_at >= self.VERSIONING_MAX_AGE", "False")],
     "tests/test_s3state_versioning.py::test_stale_versioning_fails_closed_and_readable_off_reopens"),
    ("retained-save-acknowledges-new-body", [("if operation.body != body:", "if False:")],
     "tests/test_s3state_mends.py::test_retained_snapshot_is_not_a_receipt_for_new_changes"),
    ("waiter-acknowledged-one-sequence-early", [("self._confirmed >= sequence", "self._confirmed >= sequence - 1")],
     "tests/test_s3state_mends.py::test_waiting_save_requires_its_entire_sequence"),
    ("release-not-permanently-fenced", [("            self._fenced = True\n\n    def _record", "            pass\n\n    def _record")],
     "tests/test_s3state_mends.py::test_successful_release_is_permanently_fenced"),
    ("post-write-versioning-look-removed", [("self._confirm_state_bucket()", "pass")],
     "tests/test_s3state_versioning.py::test_post_write_look_is_terminal_before_ownership"),
    ("model-post-write-look-removed", [("self._confirm_state_bucket()", "pass")],
     "tests/test_s3state_concurrent_versions.py::test_every_candidate_write_wins_but_post_look_rejects_all"),
    ("enabled-state-bucket-accepted", [("elif status != \"off\":", "elif False:")],
     "tests/test_s3state_versioning.py::test_enabled_bucket_refused_before_any_write"),
    ("claim-caches-setup-versioning", [("if self._lease_etag is None:\n                        self._check_state_bucket()", "if False:\n                        self._check_state_bucket()")],
     "tests/test_s3state_versioning.py::test_setup_does_not_cache_permission_for_later_claim"),
    ("suspended-state-bucket-accepted", [("elif status != \"off\":", "elif status == \"enabled\":")],
     "tests/test_s3state_versioning.py::test_enabled_bucket_refused_before_any_write"),
    ("live-versioning-gate-removed", [("and not self._versioning_blocked", "")],
     "tests/test_s3state_versioning.py::test_live_versioning_closes_permanently_without_blocking_renewal"),
    ("off-answer-reopens-starts", [('if status != "off":\n            self._versioning_blocked = True\n        else:', 'self._versioning_blocked = status != "off"\n        if status == "off":')],
     "tests/test_s3state_versioning.py::test_live_versioning_closes_permanently_without_blocking_renewal"),
    ("renewal-proof-leaves-gate-open", [("and not self._lease_pending", "")],
     "tests/test_s3store_forms.py::test_apply_stays_closed_through_alternate_proof[renew]"),
    ("takeover-old-result-race", [("if key == \"state\" and not self._loaded and value[\"epoch\"] < self.epoch:", "if False:")],
     FINE + "test_takeover_preserves_repeated_confirmed_old_owner_saves"),
    ("audit-closes-lease", [("if ownership:\n                    self._deadline = 0", "if True:\n                    self._deadline = 0")],
     FINE + "test_audit_failure_does_not_close_confirmed_running_receipt[write]"),
    ("queued-save-closes-gate", [("self._wanted = (sequence, database)", "self._wanted = (sequence, database)\n            self._state_pending = True")],
     FINE + "test_merely_queued_save_keeps_confirmed_running_receipt_usable"),
    ("rule1-no-observation", [("now - self._observed[1] < self.LENGTH", "False")],
     RULES + "test_r1_observation_renewal_release_and_uncertainty"),
    ("rule2-no-state-fence", [("result, _ = self._write(\"state\", self._body(raw), current.etag)", "result = current")],
     RULES + "test_r2_r3_fence_and_confirmed_snapshot"),
    ("rule3-not-permanently-fenced", [("if self._fenced:\n            raise Fenced(self._fenced_reason)", "if False:\n            raise Fenced(self._fenced_reason)"),
      ("for lost in tuple(self._lost):", "for lost in ():")],
     RULES + "test_r2_r3_fence_and_confirmed_snapshot"),
    ("rule4-state-before-result", [("self.write_run(run_id, body)\n        return self.save(database)",
      "receipt = self.save(database)\n        self.write_run(run_id, body)\n        return receipt")],
     RULES + "test_r4_results_precede_state_and_survive_fencing"),
    ("rule5-stale-receipt", [("<= self.START_WINDOW", "<= self.LENGTH")],
     RULES + "test_r5_receipt_expires_and_cannot_cross_owners"),
    ("rule6-missing-state-accepted", [("if current is None:\n                    raise InvalidState()",
      "if current is None:\n                    return False"),
      ("if state is None:\n                            raise InvalidState()",
       "if state is None:\n                            return False")], RULES + "test_r6_fail_closed[missing]"),
    ("review-clock-overlap", [("VALID = 40", "VALID = 60")], FINE + "test_known_clock_drift_check_and_spawn"),
    ("review-snapshot-before-queue", [("        with self._condition:\n            self._alive()\n            if not self._loaded:",
      "        raw = _snapshot(database)\n        with self._condition:\n            self._alive()\n            if not self._loaded:"),
      ("body = self._body(_snapshot(source))", "body = self._body(raw)")], FINE + "test_known_snapshot_reverse_queue"),
    ("review-restore-not-terminal", [("self._fenced = True\n                raise InvalidState()",
      "self._loaded = False\n                raise InvalidState()")], FINE + "test_known_restore_failure_is_terminal"),
    ("review-renewal-waits-for-state", [("def renew(self):\n        self._schedule_versioning_check()\n        with self._lock(\"lease\"):",
      "def renew(self):\n        self._schedule_versioning_check()\n        with self._lock(\"state\"):")], FINE + "test_known_renewal_does_not_wait_for_state"),
    ("review-renewal-reopens-state", [(" and not self._state_pending", "")],
     FINE + "test_known_unresolved_state_stays_closed_after_renewal"),
    ("clock-excludes-suspend", [("lambda: time.clock_gettime(time.CLOCK_BOOTTIME)", "time.monotonic")],
     FINE + "test_linux_clock_includes_suspend"),
    ("renewal-retry-resets-time", [("operation.started + self.VALID", "self.clock() + self.VALID")],
     FINE + "test_renewal_retry_uses_first_send"),
    ("observation-counts-read-flight", [("lease = self._read(\"lease\")",
      "observed_at = self.clock()\n                    lease = self._read(\"lease\")"),
      ("now = self.clock()  # Read ANSWER time; network delay is not observation.", "now = observed_at")],
     FINE + "test_observation_starts_at_read_answer"),
    ("receipt-counts-answer", [("Receipt(self, self.epoch, operation.started, target)",
      "Receipt(self, self.epoch, self.clock(), target)")], FINE + "test_running_save_retry_does_not_refresh_receipt"),
    ("guard-two-clock-samples", [("0 <= now - receipt.started", "0 <= self.clock() - receipt.started")],
     FINE + "test_guard_samples_lease_and_receipt_at_one_instant"),
    ("owner-reused-on-restart", [("self.owner = uuid.uuid4().hex", "self.owner = 'reused'")],
     FINE + "test_new_instance_never_recovers_owner_id"),
    ("unsupported-store-not-probed", [("if not self._probed:", "if False:")],
     FINE + "test_garage_conditions_ignored_are_refused"),
]


def run_test(module_directory, test, result_directory):
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join((str(module_directory), str(ROOT / "src")))
    # Import before pytest applies its configured pythonpath. Assert provenance
    # so a surviving mutation cannot silently be a test of the original module.
    environment["FERRY_MUTATION_MODULE"] = str(module_directory / "ferry/s3state.py")
    entry = ("import os,sys; import ferry.s3state as state; "
             "assert state.__file__ == os.environ['FERRY_MUTATION_MODULE']; "
             "import pytest; raise SystemExit(pytest.main(sys.argv[1:]))")
    command = [sys.executable, "-c", entry, "--basetemp=" + str(result_directory), test, "-q"]
    return subprocess.run(command, cwd=ROOT, env=environment, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)


def main():
    original = SOURCE.read_text()
    failures = []
    with tempfile.TemporaryDirectory(prefix="mut-") as temporary:
        directory = Path(temporary)
        baseline = run_test(ROOT / "src", "tests/test_s3state_interleavings.py", directory / "base")
        print("baseline:", baseline.returncode, baseline.stdout.strip(), flush=True)
        if baseline.returncode:
            return 1
        for number, (name, edits, test) in enumerate(MUTATIONS):
            mutated = original
            for old, new in edits:
                if old not in mutated:
                    raise SystemExit("mutation target missing: " + name)
                mutated = mutated.replace(old, new)
            package = directory / str(number) / "ferry"
            package.mkdir(parents=True)
            # Import unchanged modules from the checkout, only s3state is mutated.
            (package / "__init__.py").write_text("__path__.append(" + repr(str(SOURCE.parent)) + ")\n")
            (package / "s3state.py").write_text(mutated)
            result = run_test(package.parent, test, directory / ("p" + str(number)))
            killed = result.returncode == 1 and "failed" in result.stdout and "ERROR collecting" not in result.stdout
            print(name + ": " + ("REJECTED" if killed else "NOT VERIFIED"), flush=True)
            if not killed:
                failures.append(name)
                print(result.stdout, flush=True)
        # The client proof is separate from ownership policy; drop its race
        # call in an isolated package while retaining the real state module.
        package = directory / "client" / "ferry"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("__path__.append(" + repr(str(SOURCE.parent)) + ")\n")
        (package / "s3state.py").write_text(original)
        client = (SOURCE.parent / "s3store.py").read_text()
        target = "                self._race_conditions(quoted, prefix)"
        assert client.count(target) == 1
        (package / "s3store.py").write_text(client.replace(target, "                pass"))
        result = run_test(package.parent,
                          "tests/test_s3store_versioning.py::test_probe_runs_five_eight_way_create_and_replace_races",
                          directory / "client-result")
        killed = result.returncode == 1 and "failed" in result.stdout and "ERROR collecting" not in result.stdout
        print("concurrent-probe-removed: " + ("REJECTED" if killed else "NOT VERIFIED"), flush=True)
        if not killed:
            failures.append("concurrent-probe-removed")
            print(result.stdout, flush=True)
        total = len(MUTATIONS) + 1
        print(f"mutations rejected={total - len(failures)}/{total}", flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
