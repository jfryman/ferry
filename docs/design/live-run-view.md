# Live run view: UX design

Status: **built in 0.17.0** ([#156](https://github.com/jfryman/ferry/issues/156)). The five open
questions below were answered with the recommendations. User-facing description:
[docs/audit.md](../audit.md#while-the-run-happens-the-live-view); what the build does differently from
this design is under [As built](#as-built).
Builds on the change-first report ([#146](https://github.com/jfryman/ferry/issues/146)), audit
pages ([docs/audit.md](../audit.md)) and deferred hosts
([#154](https://github.com/jfryman/ferry/issues/154)).

`/runs/<id>` shows a run while it happens and is the audit record once it ends. One URL for the
whole life of a run.

**Try it:** open [live-run-prototype/index.html](live-run-prototype/index.html) in a browser. It
replays a recorded run at 1x, 10x or 60x and needs no server. What in it is recorded and what is
modelled is in its [README](live-run-prototype/README.md).

| Mid-run, phone | Mid-run, desktop |
|---|---|
| <img src="live-run-prototype/screenshots/phone-mid-run.png" width="260"> | <img src="live-run-prototype/screenshots/desktop-mid-run.png" width="640"> |

## The idea in four lines

1. **The live page is the audit page, filling in.** Same sections, same order, same anchors. When
   the run ends nothing moves: the hash appears and the page stops updating.
2. **A pinned bar answers the first four questions.** The page below it is for "what changed".
3. **Classes, not hosts.** Each class is one row. A host gets its own name on screen only when the
   class is small or the host needs a look.
4. **The page never moves what you are reading.** New things arrive collapsed and below; a pill
   says how many.

## What the reader asks, in order

| # | Question | Where the answer is |
|---|---|---|
| 1 | Is it running? | Bar, first word: Queued, Preparing, Planning, Applying, or the verdict. Also the tab title. |
| 2 | Where is it? | Bar, second line: `Task 10 of 50 · node_exporter: Node exporter packages · 4 of 5 hosts answered`. |
| 3 | Is anything wrong? | Bar, last line: failed and unreachable hosts by name, the host the run is waiting on, deferred count. Each links to its detail. Empty reads "Nothing needs attention." |
| 4 | When will it finish? | Bar, next to the progress bar: a range, or a plain "no estimate". See [ETA](#eta). |
| 5 | What changed? | Roll-up: class board, Unexpected, then Changes, one row per distinct change. |

Questions 1 to 4 fit in the bar, so they stay on screen however far down the reader scrolls. On a
390 px phone the bar is four to five lines.

## Page layout

Top to bottom. The right column is what the same slot holds on today's audit page.

| Slot | While live | Audit page today |
|---|---|---|
| Pinned bar | state, task, progress, ETA, what is wrong | (new) verdict, duration, what was wrong, short sha256 |
| Run details | collapsed; sha256 reads "pending: the record is sealed when the run ends" | header table, sha256 with its verification |
| Roll-up: counts | "So far: 1/9 hosts changed · 10 distinct changes" | verdict line |
| Roll-up: classes | the [host board](#host-board) | "Classes: build 2, daq 3, pi 4" |
| Roll-up: Unexpected | failures, unreachable, changes not from this change, outliers, deferred | Unexpected |
| Roll-up: Changes | one collapsed row per distinct change, coverage counting up | Changes |
| Cohorts, Hosts | not shown: the board covers them | tables |
| Catch-up | appears when the run ends with deferred hosts | Catch-up of deferred hosts |
| Full output | one collapsible per host, filling in | Full output |

Nothing above the reader is added at the end except the two tables, which land below the changes.

## States

What each state shows above the fold. "Bar" is the first word of the pinned bar.

| State | Bar | Above the fold |
|---|---|---|
| Queued | ◌ Queued | Why it waits ("1 run ahead on this inventory's lock"), how long it has waited, "usually 11–12 min once it starts". Board with every host as waiting. "Nothing has run yet." |
| Preparing | Preparing | "No host has been touched yet." Same board. |
| Planning | Planning | Task, hosts answered, ETA, board, changes arriving. |
| Waiting for approval | ✅ Plan is clean | The sealed plan record, plus one line above the details: "Waiting for approval (0 of 1) on #101. Once approved, comment `/ferry apply lab`." That line is about the change, sits outside the record and its hash, and goes away once the apply starts (it then links the apply's run). |
| Applying | Applying | As planning. Task count comes from the approved plan, so "of 50" is exact. |
| Deferred hosts pending catch-up | the verdict | Sealed record. Bar says "1 deferred, catch-up pending: pi-03" and links to the Catch-up section, which gains a line each time ferry re-checks. The record and its hash do not change. |
| Done, clean | ✅ Applied | Verdict, duration, short sha256 "verified". |
| Done, with failures | ❌ Apply failed | Verdict, failed hosts by name with links, sha256. Failed hosts' output starts open. |
| Refused | ⛔ Refused | One card: "Nothing ran", the reason, and what to do next. No record, no hash, and the page says so. |
| Superseded | ↪ Superseded | One card: why, and a link to the run that replaced it. |

Refused and superseded pages exist only when a run id was already handed out (the comment links
it). A refusal answered straight from the webhook keeps today's behaviour: a comment, no page.

Screenshots: [queued](live-run-prototype/screenshots/phone-queued.png),
[waiting for approval](live-run-prototype/screenshots/desktop-plan-waiting-for-approval.png),
[refused](live-run-prototype/screenshots/phone-refused.png),
[superseded](live-run-prototype/screenshots/phone-superseded.png),
[done with failures, desktop](live-run-prototype/screenshots/desktop-end.png) and
[phone](live-run-prototype/screenshots/phone-end.png).

## Host board

One row per class, in `classes:` order, `unclassified` last. The row scales by one rule:

- **A class of 12 hosts or fewer** shows every host as a chip: a glyph, the name, and a count of
  changes. Nine pets in three classes is three rows.
- **A larger class** shows counts and a bar: `✕ 1 failed · ⚠ 1 unreachable · ± 118 changed so far`.
  Only hosts that need a look are named next to it: failed, unreachable, deferred, slow, or
  different from their class. 200 hosts in three classes and eight pets is four rows.

Opening a row lists its **cohorts** (hosts with the same changes and the same outcome), live. A
chip links to that host's full output.

![200 hosts](live-run-prototype/screenshots/desktop-fleet-200.png)

Two things the board is honest about:

- **Hosts do not finish one by one.** With Ansible's default strategy every host runs task 1, then
  every host runs task 2. So the run's progress is counted in tasks, and the board shows what has
  happened to each class *so far*, not hosts done. If a play uses `serial`, the bar would say
  "batch 2 of 5" instead.
- **"Waiting on pi-04".** When one host holds a task up well past its peers, the bar names it and
  counts ("for 1m 16s, peers took ~24s") and its chip reads "slow". This is the commonest answer to
  "why is it stuck", and today nothing shows it. It clears when the host answers and is not kept
  in the record.

### Alternatives considered

| Option | Why not |
|---|---|
| A table with one row per host (the issue's first sketch) | Nine near-identical rows for pets, 200 for a fleet. The interesting host is somewhere in the middle. |
| A grid of one coloured square per host | Looks good at 200, but meaning is colour-only, names need hover (no hover on a phone), and it says nothing about classes. |
| **Class rows, exceptions named** (chosen) | Same component from 9 to 200 hosts, the outliers are the only names on screen, and it is the live form of the "Classes:" line the audit page already has. |

## The stream

What streams is **changes, not log lines**. A row appears the first time a distinct change (same
role, task and diff, as in #146) lands on any host. As more hosts get the same change, the row's
coverage counts up (`compute 87/120`); no new row. The diff is sent and rendered once per change,
on open.

`ok` and `skipped` results are counted, never listed live. They are all in the sealed record.

Rules that keep the page still:

- **Rows arrive collapsed, at the bottom, in run order.** That is the order of the audit record,
  so nothing re-sorts at the end.
- **What you are reading does not move.** When something is added above your place (an Unexpected
  item, a taller bar), the page corrects the scroll position by the same amount. The anchor is the
  open item in view, or else whatever is nearest the middle of the screen. In the prototype, a
  diff held open through the rest of a run at 60x, including the moment it seals, moved by 0.2 px
  on desktop and 1.6 px on a phone.
- **"N new changes ↓" pill** when rows have arrived below the screen. Tapping it goes to the first
  unread one. New rows carry a left edge until they have been on screen.
- **Follow new changes** is a checkbox, off by default. On, the page keeps the newest row in
  view. Scrolling up turns it off.
- **Hold updates** freezes the lists (the bar keeps going) and counts what is waiting. For reading
  something carefully, and for anyone who finds moving content hard.
- An open row or host stays open, through the end of the run too.

![changes](live-run-prototype/screenshots/desktop-mid-run-changes.png)

### Alternatives considered

| Option | Why not |
|---|---|
| A terminal: tail of ansible-playbook's output | Familiar, but it is the per-host noise #146 removed: the same change printed once per host, no diff structure, and following it means the page always moves. It stays available as `output.txt` in the record. |
| Per-host sections filling in (the audit page's Full output, live) | Fine for one host, pets-first for a fleet. Kept, below the changes, as the drill-down. |
| **One row per distinct change** (chosen) | The row count is the number of *different* things happening, which stays small when the fleet grows. |

## ETA

- **Source:** the wall time of earlier finished runs with the same action, inventory and scope
  (all hosts, or the same limit). Not this run's own pace: task durations are too uneven to
  extrapolate from (a package install is 30 times a file edit).
- **Shown as a range**, the middle half of the last five such runs: "about 7–8 min left · usually
  11–12 min". What it is based on is a tooltip, and a line in Run details for phones.
- **Fewer than three earlier runs:** "No estimate: no earlier apply of fleet at this scope". No
  guess.
- **Past the range:** "Longer than usual (usually 11–12 min)". It never counts down to zero and
  sits there.
- **Queued:** "Usually 11–12 min once it starts".
- The progress bar is tasks done, with "Task 10 of 50" next to it. For an apply the count comes
  from the approved plan. For a plan it comes from the last plan of the same inventory and is
  marked approximate.

## The moment the run ends

No reload. In one update:

- the bar's first word becomes the verdict (❌ Apply failed), the timer becomes "took 12m 28s",
  the progress bar and ETA go;
- `🔒 sha256 82ce3789656c…bdfbee verified` appears in the bar, and the full hash in Run details;
- "So far: …" becomes the verdict line; Cohorts and Hosts tables, Downloads and Raw events appear
  in their audit-page places, all at or below the changes;
- the tab title becomes `❌ ferry apply: lab`, so a background tab shows it ended and how;
- scroll position and everything the reader opened stay as they were.

The bar stays pinned on the sealed record. It is the one thing this design adds to the audit page:
verdict and hash in view while reading a long record.

A page opened after the run ended is rendered by the server in this same end state.

## Failures and the unexpected

- A failed or unreachable host appears in three places at once: by name in the bar (red, with ✕
  or ⚠, linking down), as the first item under **Unexpected** with its error message in full, and
  as a red-edged chip in its class row. Its full output starts open.
- The Unexpected item says what happens next: "This host stopped here. The other hosts carry on."
- Order under Unexpected: failed and unreachable, then changes not from this change and outliers,
  then deferred. New items go to the end of their group.
- Nothing flashes, and nothing makes a sound. The tab title gains a ✕ on the first failure.

## Phone

Designed at 390 px first.

- Bar: state, inventory and elapsed on line one; task on line two (cut with an ellipsis); progress
  bar; ETA; what is wrong, with the detail in brackets dropped.
- The page title is not repeated under the bar, and Run details stays collapsed, so the class
  board starts about a third of the way down the first screen.
- Change rows are at least 44 px tall and wrap coverage onto its own line. Host chips are smaller
  (about 30 px): they are a shortcut, and the same host is always reachable under Full output.
- Diffs and tables scroll sideways inside themselves; the page never does. Error messages wrap.
- The "N new" pill sits at the bottom centre, in thumb reach.

## Accessibility

- **No colour-only status.** Every state has its own glyph and a word: ✓ ok, ± changed, ✕ failed,
  ⚠ unreachable, ⏳ deferred, ▶ running, ◌ waiting, ◔ slow. The class bar is decoration; the
  counts next to it are the content, and the bar is hidden from screen readers.
- **Reduced motion:** with `prefers-reduced-motion`, no pulse, no highlight fade, no smooth
  scrolling, no progress-bar easing.
- **Screen readers:** a polite live region announces only state changes, failures and the end
  ("Run ended: apply failed. Record sealed."). Not every result.
- **Moving content can be stopped:** Hold updates (WCAG 2.2.2).
- Focus is never moved by an update. Rows and chips are native `<details>` and links, so the page
  works from the keyboard without script-made widgets.
- **Without JavaScript** the server-rendered page is a correct snapshot with a "reload to update"
  line.

## The comment on the change

One comment per run, edited at most three times.

When the run is accepted:

```
⚙️ ferry apply lab @ 89a8601a · queued, 1 run ahead · by alice
Live: https://ferry.example/runs/01KCRB6V1E…  (becomes the audit record when the run ends)
```

When it starts, the first line becomes `· running since 21:53 UTC · usually 11–12 min`. Leave the
estimate out when there is none.

On the first failure, once, while still running:

```
⚙️ ferry apply lab @ 89a8601a · running · ❌ 1 host failed so far: daq-02
```

When it ends, today's change-first comment replaces the body, and the same URL is now labelled
`🔒 Audit:`.

No per-host or per-task edits: the page is for that, and every edit of a long thread costs API
calls and readers' attention.

## What this asks of the backend

Out of scope here, but the design depends on these:

- A run id before the run starts, and a page for refused and superseded runs that already have
  one.
- A task-start event with the number of hosts targeted, and a way to know hosts answered per
  task. The second is what "waiting on pi-04" is derived from.
- `ok` and `skipped` results sent as counts, not one event each. At 200 hosts and 200 tasks that
  is 40,000 events nobody reads live.
- A diff sent once per distinct change, not once per host.
- Duration of earlier runs by action, inventory and scope, for the ETA.
- The expected task count, from the approved plan.

## Open questions for James

1. **Seal in place, or reload?** #156 says the page reloads into the audit view. Recommendation:
   **in place**, as prototyped. A reload loses the reader's scroll position and open diffs at the
   moment they most want to keep reading.
2. **Changes collapsed on the audit page?** Today the audit page prints every diff open. For the
   live rows and the audit rows to be the same thing, the sealed page needs them collapsed, with
   "Expand all". Recommendation: **collapsed, Unexpected open**. It also makes a 340 KB record
   readable on a phone.
3. **Edit the comment on the first failure?** Recommendation: **yes, once**. It is the one thing
   worth knowing before the end, and an edit does not notify anyone.
4. **How much history for the ETA?** Recommendation: **last five runs of the same action,
   inventory and scope; nothing shown under three**. An alternative is to weight by host count
   when the scope differs; that is more code for a number people only glance at.
5. **Does the pinned bar stay on sealed records?** Recommendation: **yes**: verdict and hash stay
   in view. Alternative: pinned only while live, and the sealed page is exactly today's layout.

## Not in this design

Dark mode (the audit page has none), browser notifications, cancelling a run from the page, and
the `/runs` index beyond "running runs first, each with its bar's first line".

## As built

**From 0.19.0 on** ([#198](https://github.com/jfryman/ferry/issues/198)) the first comment has a link after
all, to a page of the *job*, `/runs/job/<id>`: queued, preparing, refused, superseded. It shows the run as
soon as there is one, and how the job ends. The run id is still handed out late, so the first two points below hold for the
run's page only. See [audit pages](../audit.md#from-the-first-comment-on-the-jobs-page).
Pictures: [waiting](job-page/waiting.png), [preparing](job-page/preparing.png),
[refused](job-page/refused.png), [several inventories](job-page/overview.png),
[cut off by a restart](job-page/interrupted.png), [change not read yet after one](job-page/checking.png),
[applied, but not all saved](job-page/unsaved.png).

0.17.0 follows this design, with these differences:

- **The run id is handed out when ansible is about to start**, after every gate. The "queued"
  comment has no link yet; the "running" edit adds it. So there are no refused or superseded pages:
  a run refused before it started has no id, and its comment says so as before. A run that got an
  id and then ended without a record (nothing to plan in this inventory, an error, a restart) has a
  page that says "No record was sealed" and why.
- **One comment edit when the run starts, one on the first failure**, as designed; with several
  inventories in one job the comment lists one Live link per inventory as each starts.
- **Live rows include failed, unreachable and blocked results** as rows of their own (as the record's
  Changes do), so the change ids are the record's ids and nothing re-sorts at the seal.
- **The live page has no per-host Full output** while running. Failures are shown in full under
  Unexpected; every host's results appear when the record seals.
- **Divergent variants and gaps** (a host whose diff differs from its class, peers that miss a
  change) are only in the sealed record; live, Unexpected has failures, changes not from this change
  or outside the expected classes, and deferred hosts.
- **Without a configured `report.classes`** the live board uses each host's smallest group among
  the hosts seen so far, so a host can move rows early in a run; the sealed board uses the record's
  classes.
- **The task total for a plan** comes from the last sealed run of the same action, inventory and
  scope (marked `~`); for an apply, from its approved plan. Past the total the bar drops it.
- **"Waiting on"** needs a play event with the play's hosts (ferry's callback sends it from 0.17.0).
- **Screen readers, Safari and Firefox** are untested; the build was checked in headless Chromium at
  1280×900 and 390×844.
