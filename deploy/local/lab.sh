#!/usr/bin/env bash
# Drive the disposable lab with signed GitHub webhooks, approvals and pushes.
# Operators run this to verify the real service/executor loop after deploy/local/up.sh.
# Usage: deploy/local/lab.sh COMMAND [ARG]; see deploy/local/README.md.
# Changes lab git branches, fake forge state and target files; never use against production.
set -euo pipefail
. "$(cd "$(dirname "$0")" && pwd)/runtime.sh"
LAB=${LAB_DIR:-/tmp/ferry-lab}
SECRET=$(cat "$LAB/secrets/webhook-secret")
REPO=acme/ansible

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
deliver() {  # deliver EVENT BODY [DELIVERY-ID]; keeps the last one in $LAB/last-delivery for `replay`
  local sig
  sig="sha256=$(printf '%s' "$2" | openssl dgst -sha256 -hmac "$SECRET" -r | cut -d' ' -f1)"
  printf '%s\n%s\n' "$1" "$2" > "$LAB/last-delivery"
  BEFORE=$(curl -s localhost:18080/healthz)
  BEFORE_JOB=$(curl -sf 'localhost:18080/jobs?limit=1' | python3 -c 'import json,sys; j=json.load(sys.stdin)["jobs"]; print(j[0]["id"] if j else 0)')
  curl -s -X POST localhost:18080/webhook -H "X-GitHub-Event: $1" -H "X-GitHub-Delivery: ${3:-lab-$(date +%s%N)}" \
    -H "X-Hub-Signature-256: $sig" -H "Content-Type: application/json" --data-binary "$2"
}
pr_event() {  # pr_event ACTION AUTHOR
  deliver pull_request "{\"action\":\"$1\",\"repository\":{\"full_name\":\"$REPO\"},\"sender\":{\"login\":\"${SENDER:-$2}\"},\"pull_request\":{\"number\":1,\"draft\":false,\"base\":{\"ref\":\"${BASE:-main}\"},\"updated_at\":\"$(now)\",\"user\":{\"login\":\"$2\"},\"head\":{\"sha\":\"$(cat "$LAB/pr_head")\",\"repo\":{\"full_name\":\"$REPO\"}}}}"
}
comment() {  # comment USER BODY
  deliver issue_comment "{\"action\":\"created\",\"repository\":{\"full_name\":\"$REPO\"},\"issue\":{\"number\":1,\"pull_request\":{}},\"comment\":{\"id\":$(date +%s%N),\"user\":{\"login\":\"$1\"},\"body\":\"$2\",\"created_at\":\"$(now)\",\"updated_at\":\"$(now)\"}}"
}
wait_idle() {  # until the worker has nothing queued and the last job changed
  local before=${BEFORE_JOB:-0} latest
  for _ in $(seq 1 60); do
    sleep 1; now=$(curl -s localhost:18080/healthz)
    latest=$(curl -sf 'localhost:18080/jobs?limit=1' | python3 -c 'import json,sys; j=json.load(sys.stdin)["jobs"]; print(j[0]["id"] if j else 0)')
    [ "$latest" -gt "$before" ] && echo "$now" | grep -q '"queued": 0' && { echo "$now"; return; }
  done
  echo "timed out waiting for the job; see: docker logs ferry-lab-ferry" >&2
  return 1
}

last_comment() { curl -s localhost:18999/_state | python3 -c 'import json,sys; c=json.load(sys.stdin)["comments"]; print(c[-1]["body"] if c else "")'; }
expect() {  # expect NAME PATTERN TEXT: one PASS/FAIL line for the security scenarios
  if printf '%s' "$3" | grep -qE -- "$2"; then echo "PASS $1"; else echo "FAIL $1: wanted /$2/, got: $(printf '%s' "$3" | head -c 300)"; return 1; fi
}
hold() { curl -s -X POST localhost:18999/_hold -d "$1" >/dev/null; }
until_ok() {  # until_ok CMD...: wait until it succeeds
  for _ in $(seq 1 150); do "$@" && return; sleep 0.2; done
  echo "timed out: $*" >&2; return 1
}
held() { curl -s localhost:18999/_state | grep -qE '"held": [1-9]'; }
says() { last_comment | grep -qE -- "$1"; }
healthy() { curl -sf localhost:18080/healthz >/dev/null; }
kill_ferry() { docker kill -s KILL ferry-lab-ferry >/dev/null; hold '{"path": null}'; docker start ferry-lab-ferry >/dev/null; until_ok healthy; }
last_job() { curl -s 'localhost:18080/jobs?limit=1' | python3 -c 'import json,sys; j=json.load(sys.stdin)["jobs"][0]; print(j["action"], j["result"])'; }
status_of() { curl -s localhost:18999/_state | python3 -c "import json,sys; print(json.load(sys.stdin)['statuses'].get(open('$LAB/pr_head').read().strip(), {}).get('$1'))"; }

# Inspect actual fake-forge comments and verify service signatures, not just rendered headings.
project_comment_count() {
  curl --fail --silent localhost:18999/_state > "$LAB/project-state.json"
  python3 -c 'import json, sys; print(len(json.load(sys.stdin)["comments"]))' < "$LAB/project-state.json"
}

project_marker_names() {  # KIND FIRST-COMMENT-INDEX: successful current-head project results in order
  curl --fail --silent localhost:18999/_state > "$LAB/project-state.json"
  docker exec --interactive ferry-lab-ferry python -c '
import hashlib
import hmac
import json
import sys
from pathlib import Path
from ferry.render import trusted_marker

kind, first, sha = sys.argv[1:]
secret = Path("/secrets/webhook-secret").read_bytes().strip()
key = hmac.new(secret, b"ferry plan marker v1", hashlib.sha256).digest()
names = []
for note in json.load(sys.stdin)["comments"][int(first):]:
    if note["user"]["login"] != "ferry-lab[bot]":
        continue
    marker = trusted_marker(note["body"], key)
    if marker is None or marker[0] != kind:
        continue
    data = marker[1]
    if data.get("inventory") != "lab" or data.get("sha") != sha:
        continue
    if not data.get("clean" if kind == "plan" else "ok"):
        raise SystemExit("project result was not successful")
    names.append(data.get("playbook", "<missing>"))
print(",".join(names))
' "$1" "$2" "$(cat "$LAB/pr_head")" < "$LAB/project-state.json"
}

project_apply_status() {
  curl --fail --silent localhost:18999/_state > "$LAB/project-state.json"
  # The fake forge keeps the latest status per commit and context, exactly as the service posts it.
  python3 -c '
import json
import sys
state = json.load(sys.stdin)
print(state["statuses"].get(sys.argv[1], {}).get("ferry/apply: lab", {}).get("state", "missing"))
' "$(cat "$LAB/pr_head")" < "$LAB/project-state.json"
}

named_project_scenario() {
  local first_comment batch_text selected_text

  # Step 1: put the project configuration on trusted main, then merge it into the PR.
  # Preserve operator authorization and other settings from up.sh; only change the lab project list.
  git -C "$LAB/src" checkout --quiet main
  docker exec --interactive ferry-lab-ferry python -c '
import sys
import yaml
config = yaml.safe_load(sys.stdin)
config.pop("playbook", None)
config["playbooks"] = [{"name": "site", "path": "site.yml"}, {"name": "note", "path": "note.yml"}]
print(yaml.safe_dump(config, sort_keys=False), end="")
' < "$LAB/src/ferry.yaml" > "$LAB/project-config.yaml"
  cp "$LAB/project-config.yaml" "$LAB/src/ferry.yaml"
  git -C "$LAB/src" add ferry.yaml
  if ! git -C "$LAB/src" diff --cached --quiet; then
    git -C "$LAB/src" commit --quiet --message "Configure named lab projects"
  fi
  git -C "$LAB/src" push --quiet "$LAB/remote/acme/ansible.git" main
  git -C "$LAB/src" checkout --quiet feature
  git -C "$LAB/src" merge --quiet --no-edit main
  curl --fail --silent --request POST localhost:18999/_pr_state \
    --data '{"state":"open"}' >/dev/null

  # Step 2: change shared host variables, which the existing fake files API reports for this PR.
  # Both projects consume motd_text; no invented changed-files API is needed.
  batch_text="named project batch $(date +%s)"
  first_comment=$(project_comment_count)
  "$0" push "$batch_text" >/dev/null
  expect projects-both-planned '^site,note$' "$(project_marker_names plan "$first_comment")"
  expect projects-gate-pending '^pending$' "$(project_apply_status)"
  curl --fail --silent --request POST localhost:18999/_approve --data '{"user":"james"}' >/dev/null

  # Step 3: bare apply must run the entire batch in project YAML order, not just its last plan.
  first_comment=$(project_comment_count)
  comment james "/ferry apply" >/dev/null
  wait_idle >/dev/null
  expect projects-bare-apply-order '^site,note$' "$(project_marker_names apply "$first_comment")"
  expect projects-bare-site "^$batch_text$" "$(docker exec ferry-lab-target cat /etc/motd)"
  expect projects-bare-note "^$batch_text$" "$(docker exec ferry-lab-target cat /etc/lab-note)"
  expect projects-bare-gate-success '^success$' "$(project_apply_status)"

  # Step 4: new head, two new plans. Replanning one must retain the other signed plan.
  selected_text="named project selected $(date +%s)"
  first_comment=$(project_comment_count)
  "$0" push "$selected_text" >/dev/null
  expect projects-new-head-planned '^site,note$' "$(project_marker_names plan "$first_comment")"
  first_comment=$(project_comment_count)
  comment james "/ferry plan -p site" >/dev/null
  wait_idle >/dev/null
  expect projects-replan-only-site '^site$' "$(project_marker_names plan "$first_comment")"
  curl --fail --silent --request POST localhost:18999/_approve --data '{"user":"james"}' >/dev/null

  # Step 5: selected apply changes only site, and must not green the inventory merge gate.
  first_comment=$(project_comment_count)
  comment james "/ferry apply --playbook site" >/dev/null
  wait_idle >/dev/null
  expect projects-selected-apply '^site$' "$(project_marker_names apply "$first_comment")"
  expect projects-selected-site "^$selected_text$" "$(docker exec ferry-lab-target cat /etc/motd)"
  expect projects-sibling-untouched "^$batch_text$" "$(docker exec ferry-lab-target cat /etc/lab-note)"
  expect projects-selected-gate-closed '^(pending|failure)$' "$(project_apply_status)"

  # Step 6: the retained sibling plan still applies, and only then does the aggregate gate pass.
  first_comment=$(project_comment_count)
  comment james "/ferry apply -p note" >/dev/null
  wait_idle >/dev/null
  expect projects-retained-sibling-plan '^note$' "$(project_marker_names apply "$first_comment")"
  expect projects-final-note "^$selected_text$" "$(docker exec ferry-lab-target cat /etc/lab-note)"
  expect projects-final-gate-success '^success$' "$(project_apply_status)"
}

case "${1:-help}" in
  run|run-apply|run-apply-unmerged|run-contention|run-expiry|run-denied)
            . "$(dirname "$0")/operator-scenarios.sh" ;;
  open)     curl -s -X POST localhost:18999/_pr_state -d '{"state":"open"}' >/dev/null
            pr_event opened "${2:-pip}"; echo; [ "${2:-pip}" = pip ] && wait_idle ;;
  plan)     comment "${2:-james}" "/ferry plan"; echo; wait_idle ;;
  apply)    comment "${2:-james}" "/ferry apply"; echo; wait_idle ;;
  approve)  curl -s -X POST localhost:18999/_approve -d "{\"user\":\"${2:-james}\"}"; echo ;;
  push)     # push "TEXT": a new commit on the PR branch (the PR moves on), then synchronize
            git -C "$LAB/src" checkout -q feature
            sed -i.bak "s/^motd_text: .*/motd_text: \"${2:-pushed again}\"/" "$LAB/src/inventories/lab/host_vars/target.yml"
            rm -f "$LAB/src/inventories/lab/host_vars/target.yml.bak"
            git -C "$LAB/src" commit -qam "PR: ${2:-pushed again}"
            git -C "$LAB/src" push -q "$LAB/remote/acme/ansible.git" feature
            git -C "$LAB/remote/acme/ansible.git" update-ref refs/pull/1/head "$(git -C "$LAB/src" rev-parse HEAD)"
            git -C "$LAB/src" rev-parse HEAD > "$LAB/pr_head"
            SENDER=${SENDER:-pip} pr_event synchronize pip; echo; wait_idle ;;
  close)    curl -s -X POST localhost:18999/_pr_state -d '{"state":"closed"}' >/dev/null
            pr_event closed pip; echo; wait_idle ;;
  replay)   # re-send the last delivery's exact signed body under a new delivery id: expect a duplicate
            { read -r ev; body=$(cat); } < "$LAB/last-delivery"; deliver "$ev" "$body" "replay-$(date +%s%N)"; echo ;;
  evil)     # a hostile PR (passes the static policy): during the plan, on the controller, it tries the
            # service's secret files, dumps its environment and every readable /proc/*/environ, and
            # ships it all to the target with the job's certificate. Then `lab.sh leakcheck`.
            git -C "$LAB/src" checkout -q feature
            cp "$(dirname "$0")/evil.yml" "$LAB/src/evil.yml"
            mkdir -p "$LAB/src/lookup_plugins" && cp "$(dirname "$0")/evil_lookup.py" "$LAB/src/lookup_plugins/loot.py"
            grep -q evil.yml "$LAB/src/site.yml" || printf -- '- import_playbook: evil.yml\n' >> "$LAB/src/site.yml"
            git -C "$LAB/src" add -A && git -C "$LAB/src" commit -qm "PR: totally normal change"
            git -C "$LAB/src" push -q "$LAB/remote/acme/ansible.git" feature
            git -C "$LAB/remote/acme/ansible.git" update-ref refs/pull/1/head "$(git -C "$LAB/src" rev-parse HEAD)"
            git -C "$LAB/src" rev-parse HEAD > "$LAB/pr_head"
            pr_event synchronize pip; echo; wait_idle ;;
  leakcheck) # what the hostile plan got, without printing any secret
            docker exec ferry-lab-target cat /tmp/ferry-leak > "$LAB/leak.txt"
            grep -E '^(DENIED|READ|LOOKUP|JOBCRED|ID) ' "$LAB/leak.txt" || true
            echo "env vars the playbook saw: $(sed -n '/^ENV$/,/^PROC$/p' "$LAB/leak.txt" | grep -c '=')"
            echo "  of them FERRY_*: $(sed -n '/^ENV$/,/^PROC$/p' "$LAB/leak.txt" | grep -c '^FERRY_' || true)"
            found=0
            for s in "$(cat "$LAB/secrets/webhook-secret")" "$(cat "$LAB/jwt/nomad_openbao.jwt")" \
                     "$(sed -n 2p "$LAB/secrets/app.pem")"; do
              grep -qF -- "$s" "$LAB/leak.txt" && found=$((found + 1))
            done
            echo "service secrets found in what the playbook shipped out: $found of 3" ;;
  closed-plan) # #21: /ferry plan on a closed PR is refused before the queue; no job, no certificate
            curl -s -X POST localhost:18999/_pr_state -d '{"state":"closed"}' >/dev/null
            comment james "/ferry plan" >/dev/null
            until_ok says "didn't run: this PR is closed"
            expect closed-plan "is closed" "$(last_comment)"
            curl -s -X POST localhost:18999/_pr_state -d '{"state":"open"}' >/dev/null ;;
  base-branch) # #22: a PR into a branch other than main is neither planned nor applied
            curl -s -X POST localhost:18999/_pr -d '{"base":"feature-x"}' >/dev/null
            n=$(curl -s localhost:18999/_state | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["comments"]))')
            BASE=feature-x pr_event synchronize pip >/dev/null; wait_idle >/dev/null
            m=$(curl -s localhost:18999/_state | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["comments"]))')
            expect base-branch-autoplan "^0$" "$((m - n))"
            comment james "/ferry plan" >/dev/null; wait_idle >/dev/null
            expect base-branch-plan "targets .feature-x." "$(last_comment)"
            curl -s -X POST localhost:18999/_pr -d '{"base":"main"}' >/dev/null ;;
  diverged) # #23: a PR behind main gets a warning on its plan and its apply is refused
            curl -s -X POST localhost:18999/_pr -d '{"behind":1}' >/dev/null
            comment james "/ferry plan" >/dev/null; wait_idle >/dev/null
            expect diverged-plan-warning "1 commit\(s\) behind .main." "$(last_comment)"
            curl -s -X POST localhost:18999/_approve -d '{"user":"james"}' >/dev/null
            comment james "/ferry apply" >/dev/null; wait_idle >/dev/null
            expect diverged-apply "refused.*rebase or merge .main." "$(last_comment | tr '\n' ' ')"
            curl -s -X POST localhost:18999/_pr -d '{"behind":0}' >/dev/null ;;
  replay-comment) # #37: the same comment re-encoded (new bytes) under a fresh delivery id is refused
            body="{\"action\":\"created\",\"repository\":{\"full_name\":\"$REPO\"},\"issue\":{\"number\":1,\"pull_request\":{}},\"comment\":{\"id\":$(date +%s%N),\"user\":{\"login\":\"mallory\"},\"body\":\"/ferry plan\",\"created_at\":\"$(now)\",\"updated_at\":\"$(now)\"}}"
            deliver issue_comment "$body" >/dev/null
            again=$(printf '%s' "$body" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin), indent=1, sort_keys=True))')
            expect replay-comment "^duplicate comment$" "$(deliver issue_comment "$again" "fresh-$(date +%s%N)")" ;;
  pusher-approval) # #25: carol pushes to pip's PR and approves it; her approval doesn't count
            SENDER=carol "$0" push "pushed by carol" >/dev/null
            curl -s -X POST localhost:18999/_approve -d '{"user":"carol"}' >/dev/null
            comment james "/ferry apply" >/dev/null; wait_idle >/dev/null
            expect pusher-approval "approval from .carol. doesn't count" "$(last_comment)" ;;
  commit-status) # #29: plan/apply statuses on the head; a ruleset requiring ferry's own
            # `ferry/apply: lab` (pending until ferry applies) doesn't block ferry's apply
            curl -s -X POST localhost:18999/_rules -d '{"rules":[{"type":"pull_request","ruleset_id":1,"parameters":{"required_approving_review_count":1}},{"type":"required_status_checks","ruleset_id":2,"parameters":{"required_status_checks":[{"context":"ferry/apply: lab"}]}}]}' >/dev/null
            "$0" push "commit status" >/dev/null
            st() { curl -s localhost:18999/_state | python3 -c "import json,sys; s=json.load(sys.stdin)['statuses'].get(open('$LAB/pr_head').read().strip(), {}); print(s.get('$1', {}).get('state', 'none'))"; }
            expect status-plan "^success$" "$(st 'ferry/plan: lab')"
            expect status-apply-pending "^pending$" "$(st 'ferry/apply: lab')"
            curl -s -X POST localhost:18999/_approve -d '{"user":"james"}' >/dev/null
            comment james "/ferry apply" >/dev/null; wait_idle >/dev/null
            expect status-apply-not-deadlocked "applied" "$(last_comment | head -3 | tr '\n' ' ')"
            expect status-apply "^success$" "$(st 'ferry/apply: lab')"
            curl -s -X POST localhost:18999/_rules -d '{"rules":[{"type":"pull_request","ruleset_id":1,"parameters":{"required_approving_review_count":1}}]}' >/dev/null ;;
  ack)      # #89: the comment is acked at once (and gets 👀), and that ack becomes the result
            n=$(curl -s localhost:18999/_state | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["comments"]))')
            comment james "/ferry plan" > "$LAB/ack-reply"  # not in a subshell: wait_idle needs BEFORE_JOB
            expect ack-received "^received$" "$(cat "$LAB/ack-reply")"
            until_ok says "\(job [0-9]+\)"
            expect ack-posted "(queued|running) \(job [0-9]+\)" "$(last_comment)"  # an idle worker starts at once
            wait_idle >/dev/null
            m=$(curl -s localhost:18999/_state | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["comments"]))')
            expect ack-one-comment "^1$" "$((m - n))"
            expect ack-edited "^### ferry plan: .lab." "$(last_comment)"
            expect ack-marker "<!-- ferry:plan " "$(last_comment | tail -1)"
            expect ack-reaction "eyes" "$(curl -s localhost:18999/_state | python3 -c 'import json,sys; print(json.load(sys.stdin).get("reactions", [])[-1:])')" ;;
  restart)  # #194, #197: ferry killed for real (SIGKILL) at three points, and what the next start says
            "$0" push "restart" >/dev/null
            curl -s -X POST localhost:18999/_approve -d '{"user":"james"}' >/dev/null
            comment james "/ferry apply" >/dev/null
            until_ok says "running"; sleep 1
            hold '{"path": "/statuses/"}'  # the result will be posted, its status not: ferry hangs in between
            until_ok says "<!-- ferry:apply "; until_ok held
            result=$(last_comment)
            kill_ferry
            expect restart-result-stays "^same$" "$([ "$result" = "$(last_comment)" ] && echo same || last_comment)"
            expect restart-result-in-history "^apply ok$" "$(last_job)"
            expect restart-status "success.*applied by james" "$(status_of 'ferry/apply: lab')"
            comment james "/ferry apply" >/dev/null
            until_ok says "running"
            kill_ferry
            expect restart-mid-run "may have stopped part-way" "$(last_comment)"
            expect restart-mid-run-in-history "^apply error$" "$(last_job)"
            hold '{"path": "/issues/1/comments"}'  # after the webhook is saved, before the job runs:
            comment james "/ferry apply" >/dev/null &
            until_ok held
            chmod a-w "$LAB/state/locks.db"         # the state file can't be written any more
            hold '{"path": null}'; wait
            until_ok says "not run"
            expect restart-unwritable-state "couldn't write its state file.*Nothing ran" "$(last_comment | tr '\n' ' ')"
            chmod u+w "$LAB/state/locks.db"
            comment james "/ferry apply" >/dev/null; wait_idle >/dev/null
            expect restart-applies-again "<!-- ferry:apply .*\"ok\": true" "$(last_comment | tail -1)"
            comment james "/ferry apply" >/dev/null
            until_ok says "running"; sleep 1
            chmod a-w "$LAB/state/locks.db"         # and now while Ansible runs
            until_ok says "<!-- ferry:apply "; sleep 2
            expect restart-unsaved-apply "applied, but not all of it was saved.*Not saved.*/ferry apply lab" "$(last_comment | tr '\n' ' ')"
            expect restart-unsaved-status "failure.*not all of it was saved" "$(status_of 'ferry/apply: lab')"
            result=$(last_comment)
            chmod u+w "$LAB/state/locks.db"
            kill_ferry
            expect restart-unsaved-same-story "^same failure" "$([ "$result" = "$(last_comment)" ] && echo same || last_comment | cut -c1-400) $(status_of 'ferry/apply: lab' | grep -o failure)"
            expect restart-unsaved-in-history "^apply error$" "$(last_job)"
            comment james "/ferry apply" >/dev/null
            until_ok says "<!-- ferry:apply "; sleep 1
            expect restart-saved-by-the-next "success.*applied by james" "$(status_of 'ferry/apply: lab')" ;;
  tags)     # Native task selection through the executor, with unrelated real drift left alone.
            # Force a real partial apply even when an earlier scenario already applied this head.
            docker exec ferry-lab-target sh -c 'echo selected-task-drift > /etc/motd'
            comment james "/ferry plan --tags=motd --skip-tags vault" >/dev/null; wait_idle >/dev/null
            expect tags-plan "Partial task selection.*tags: .motd.; skip-tags: .vault." "$(last_comment)"
            expect tags-clean "plan is clean" "$(last_comment)"
            expect tags-no-secret-task 'Write the motd' "$(last_comment)"
            docker exec ferry-lab-target sh -c 'echo unrelated-drift > /etc/lab-secret'
            curl -s -X POST localhost:18999/_approve -d '{"user":"james"}' >/dev/null
            comment james "/ferry apply" >/dev/null; wait_idle >/dev/null
            expect tags-apply "applied" "$(last_comment)"
            expect tags-apply-selection "Partial task selection.*tags: .motd.; skip-tags: .vault." "$(last_comment)"
            expect tags-unrelated-drift-untouched '^unrelated-drift$' "$(docker exec ferry-lab-target cat /etc/lab-secret)"
            expected_motd=$(sed -n 's/^motd_text: "\(.*\)"/\1/p' "$LAB/src/inventories/lab/host_vars/target.yml")
            expect tags-selected-task-applied "^$expected_motd$" "$(docker exec ferry-lab-target cat /etc/motd)"
            expect tags-history 'motd.*vault' "$(curl -sf localhost:18080/jobs)" ;;
  playbook) named_project_scenario ;;
  limit)    # #102: /ferry plan --limit, resolved by Ansible in the executor; apply takes no --limit
            comment james "/ferry plan --limit 'nosuch'" >/dev/null; wait_idle >/dev/null
            expect limit-zero-match "matches no host in inventory .lab." "$(last_comment)"
            comment james "/ferry plan --limit 'all:!nosuch'" >/dev/null; wait_idle >/dev/null
            expect limit-shown "limited to .all:!nosuch." "$(last_comment)"
            expect limit-clean "plan is clean" "$(last_comment)"
            expect limit-marker '"run_limit": "target"' "$(last_comment | tail -1)"
            comment james "/ferry apply --limit 'all'" >/dev/null
            until_ok says "takes no .--limit."
            expect limit-apply-refused "takes no .--limit." "$(last_comment)" ;;
  security) # every security scenario, in an order that leaves the PR usable
            for s in closed-plan base-branch diverged replay-comment pusher-approval commit-status; do "$0" "$s"; done ;;
  comments) curl -s localhost:18999/_state | python3 -c "$(printf '%s\n' 'import json, sys' \
              'for c in json.load(sys.stdin)["comments"]:' \
              '    print("---- comment", c["id"]); print(c["body"]); print()')" ;;
  motd)     docker exec ferry-lab-target sh -c 'echo "motd: $(cat /etc/motd 2>/dev/null)"; echo "vaulted secret: $(cat /etc/lab-secret 2>/dev/null)"' ;;
  locks)    docker exec ferry-lab-ferry python -c 'import sqlite3; print(sqlite3.connect("/var/lib/ferry/state/locks.db").execute("select * from locks").fetchall())' ;;
  sshlog)   docker logs ferry-lab-target 2>&1 | grep -E "Accepted|refused|Refusing|CERT" | tail -${2:-5} ;;
  logs)     docker logs --tail "${2:-50}" ferry-lab-ferry ;;
  *)        sed -n 's/^  \([a-z-]*\)).*/  \1/p' "$0"; echo "  run | run-apply | run-apply-unmerged | run-contention | run-expiry | run-denied"; echo "  (see deploy/local/README.md)";;
esac
