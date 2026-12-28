# What ferry (f8b2e3f) does outwardly, and the state write that belongs to it

"First" = what happens first today. Under step 2 every "act first" row has to turn round or be made repeatable.

| Outward act | Where | Its state write | First |
|---|---|---|---|
| Webhook answer, GitHub | service.py:2126 | delivery key 659 / 848; job row 1008 | write. But the queue is memory (962), and an unlock for a closed change has no row at all: a 202, then a crash, and the redelivery is a "duplicate" |
| Webhook answer, GitLab | gitlab_service.py:105, before `dispatch()` at 107 | delivery key yes; job row 1008 comes later | **act** (known: test_gitlab_intake.py:189) |
| Webhook that raises before an answer | service.py:656-664 | delivery key stays; `forget` runs only for status >= 500, not for an exception | write without act: the redelivery is a "duplicate" |
| Ack comment "queued" | service.py:1017 | row 1008 before it; the comment's id 1024 after it | row first, id after: a crash between leaves "queued" standing for ever |
| Reaction, "queued" status | service.py:968, 540 | none of their own | - |
| Ack "running", status running | service.py:1071-1081 | "running" 1074, **failure swallowed** | write, if it worked |
| Lock (plan, apply) | locks.py:186 (service.py:1465, engine.py:436, 662) | is itself the write | write |
| Start of Ansible, apply | engine.py:682 -> runner.py:194 / executor.py:129 | "running" 1074, minutes earlier (checkout, credentials between); no limit in it | write, if it worked: the apply starts although it failed (tested) |
| Start of Ansible, drift and its report | engine.py `drift` (the report writes to hosts) | drift lock service.py:1543; job row only after the run (1280) | lock first, no "running" |
| Start of Ansible, catch-up | engine.py:727 | catch-up lock service.py:1738; job row after the run | lock first, no "running" |
| Audit link while a run is live | service.py:221-259 | live page row before it | write |
| Audit link in a result | engine.py:485, 704 | audit record engine.py:241; on failure the comment says "not recorded" | write |
| Result comment, plan or apply | engine.py:485, 704 (replaces the ack) | final job row service.py:1278 | **act** |
| Result status | service.py:1487 | final job row 1278 | **act** |
| "These hosts were deferred" in the result | engine.py:704 | applied_put / defer_put service.py:1589, 1605, failure swallowed (1490) | **act** |
| Follow-up "covered" on an earlier change | service.py:1594, 1650 | defer_drop 1593 | write |
| Unlock comment | service.py:1308 | release 1300/1302 | write |
| Refusals, help | service.py:764-801, 864, 888 | delivery and comment key | write |
| Rebase of the change | service.py:592 | none; only the code host knows | act only (repeatable: a second one finds nothing behind) |
| Merge | none: ferry doesn't merge | - | - |
| Operator run: certificate and lease | runs.py:387 | lock + run 332, active 381, issued 383 | write |
| Operator run: renewal | runs.py:172 | 171 | write |
| Operator run: finish | runs.py:184 | job row 98, release, delete (three separate commits) | write |
