# Live run view: replay prototype

A single page that replays a recorded ferry run the way the live run view would show it, then turns
into the audit record when the run ends. It goes with the design in
[../live-run-view.md](../live-run-view.md) ([#156](https://github.com/jfryman/ferry/issues/156)).

Open `index.html` in a browser. There is no build step and nothing is fetched: the page works from
a file, offline.

## Controls

The dashed box at the top is the replay's remote control. It is not part of the design.

- **Scenario**: an apply on 9 hosts with one failure and one deferred host (the default), the same
  apply clean, a plan that ends waiting for approval, an apply on 200 hosts, a refused run and a
  superseded run.
- **1x / 10x / 60x**: replay speed. The 9-host apply takes about 12 minutes at 1x.
- **Jump: mid-run / end**: go straight to a moment.

The same choices work from the URL, which is how the screenshots were taken:
`index.html#s=apply&t=mid&paused&bare` (`s` scenario, `t` seconds or `mid`/`end`/`after`, `speed`,
`paused`, `bare` hides the controls).

Things to try: scroll down into the changes and open a diff while it runs at 60x, and watch whether
anything you are reading moves. Tick "Follow new changes". Watch the top bar at the moment the run
ends.

## What is recorded and what is not

- **Recorded:** the task names, roles, hosts, classes, diffs and per-host totals of the 9-host
  scenarios. They come from `tests/fixtures/report/newhost-events.jsonl`, the sanitized recording
  of a real run that the report and audit tests use.
- **Modelled:** the timing. That recording has placeholder timestamps and predates task-start
  events, so the replay spaces the tasks itself (package installs slow, file edits fast), to the
  length an all-hosts run of a fleet this size takes. The recording only lists results that
  changed, so the replay's task list is those 50 tasks, and the ok and skipped counts advance
  toward the recorded totals.
- **Injected:** the failure on `daq-02`, the deferral of `pi-03`, the slow answer from `pi-04` and
  the catch-up lines after the run. "Apply, 9 hosts: clean" is the same run without them.
- **Synthetic:** the 200-host scenario. No public recording of a run that size exists. It reuses
  recorded task names and diffs.
- The sha256 shown at the end is the real sha256 of the events the page replayed, not a
  placeholder. The page does not re-verify it.

`build_fixture.py` regenerates the fixture and writes it into `index.html`. Its output is
deterministic.

## What the prototype does not do

No server, no SSE, no reconnect, no server-rendered first paint. The event names in the fixture
are a sketch of what the page needs, not a wire format.

## Screenshots

In `screenshots/`: desktop (1440x900) and phone (390x844), mid-run and at the end, plus the
200-host board and three more states.
