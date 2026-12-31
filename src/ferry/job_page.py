"""A job's own page (#198): `/runs/job/<id>`, one link that works from the first comment to the record.

A run has a page only once ansible starts (live.py): before that there is no run id, and a job may never
get one. The job's page covers the rest: what the job waits for, what it prepares, why it ended without
a run. While its only inventory runs, and once the job is over and recorded, the run stands on this page
(`JobPage.target`): nobody is sent to the run's own address, which doesn't know how the job ends. A job over
several inventories keeps an overview; a run opened from it stands at `/runs/job/<id>/<run>` while it goes on.

The state is one small JSON document per job, next to the live runs in the audit database, saved at every
change: after a restart the link still answers. A browser follows it over the same stream and the same
caps as a live run. The page shows ferry's own words and what the change's comment says, nothing more: after
a restart it ends when the change has been told, with the same words, and is held open until then (`hold`).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from urllib.parse import urlencode

from .live import STATE_WORD, _e, duration, sse

log = logging.getLogger("ferry.live")

# How a job ended (metrics.RESULTS, plus what ferry's own stop and restart leave behind).
OUTCOME = {"ok": "✅ Done", "refused": "⛔ Refused", "failed": "❌ Failed", "error": "❌ Error",
           "skipped": "⏭️ Not run", "stopped": "⚠️ Stopped", "interrupted": "⚠️ Interrupted"}
INV_WORD = {"waiting": "◌ waiting", "record": "recorded", "unrecorded": "⚠️ not recorded",
            "unsaved": "⚠️ not all of it was saved", "nothing": "☑️ nothing to do", "refused": "⛔ refused", "notrun": "⏭️ not run",
            "blocked": "⛔ inventory blocked", "cut": "⚠️ no record", "lost": "◌ not known"}
OPEN = ("waiting", "running")  # an inventory in one of these isn't settled


class JobPage:
    """One job's page: its state, a version that goes up with every change, and its viewers."""

    def __init__(self, hub, pid: str, state: dict, base: str = ""):
        self.hub = hub
        self.id = pid
        self.state = state
        self.base = base  # the pages' path prefix (AuditSink.base_path)
        self.version = 1
        self.ahead = (0, 0)  # jobs before it: (running, waiting). Only while it waits, never stored
        self.cond = threading.Condition(threading.RLock())
        self.subscribers = 0
        self.late = False  # an earlier process's job (LiveHub.adopt_job): when it stopped isn't known
        self.unsaved = False  # the last change isn't in the database

    @property
    def ended(self) -> float | None:
        return self.state.get("ended")

    def _inv(self, name: str) -> dict | None:
        return next((i for i in self.state["invs"] if i["name"] == name), None)

    def _changed(self, save: bool = True) -> None:
        """Call with self.cond held."""
        self.version += 1
        if save:
            self.hub.save_job(self)
        self.cond.notify_all()

    # -- what the service tells it --

    def queue(self, running: int, waiting: int) -> None:
        with self.cond:
            if self.ended is None and not self.state.get("started") and self.ahead != (running, waiting):
                self.ahead = (running, waiting)
                self._changed(save=False)

    def begin(self, job: int, row: float) -> None:
        """The job's row says that it runs. `job` and `row` (when that row was opened) find this page after a
        restart: a row that couldn't be written when the job was queued is newer than the page."""
        with self.cond:
            if self.ended is None and not self.state.get("started"):
                self.state.update(started=self.hub.clock(), job=job, row=row)
                self._changed()

    def hold(self, word: str, text: str) -> None:
        """Not over, and not going on: ferry stops or restarted, and the change hasn't been told how it ended."""
        with self.cond:
            if self.ended is None and self.state["held"] != [word, text]:
                self.state["held"] = [word, text]
                self._changed()

    def restarted(self, note: str) -> None:
        """What a restart told the change about this job. It stands here too, below anything said before."""
        with self.cond:
            if self.ended is None:
                self.end("interrupted", note=note)
            elif self.state["note"] != note:
                self.state["note"] = note
                self._changed()

    def step(self, text: str) -> None:
        with self.cond:
            if self.ended is None:
                self.state["steps"].append([self.hub.clock(), text])
                self._changed()

    def inventories(self, names: list[str]) -> None:
        with self.cond:
            if self.ended is None and [i["name"] for i in self.state["invs"]] != names:
                self.state["invs"] = [_new_inv(n) for n in names]
                self._changed()

    def variables(self, text: str) -> None:
        """Typed, redacted extra variables from the request or the signed applied plan."""
        with self.cond:
            if self.ended is None:
                self.state["extra_vars"] = text
                self._changed()

    def run(self, inv: str, rid: str) -> None:
        with self.cond:
            i = self._inv(inv)
            if i is not None and self.ended is None:
                i.update(state="running", run=rid, at=self.hub.clock())
                self._changed()

    def settle(self, inv: str, state: str, reasons: list[str] = (), run: str | None = None,
               verdict: str | None = None) -> None:
        """How it ended for one inventory. The first word stands. `verdict`: in place of the record's."""
        with self.cond:
            i = self._inv(inv)
            if i is not None and i["state"] in OPEN:
                i.update(state=state, reasons=list(reasons), run=run,
                         verdict=verdict if verdict is not None else self._verdict(run) or "")
                self._changed()

    def _verdict(self, run: str | None) -> str | None:
        """A record's verdict; None without a record; "" if that can't be told now (its link still answers)."""
        try:
            return self.hub.store.verdict(run) if run else None
        except Exception:  # noqa: BLE001 - the page's own state still has to change
            log.exception("job page %s: no verdict for run %s", self.id, run)
            return ""

    def tell(self, reason: str) -> None:
        """What the change is told, saved before it is posted: a kill right after doesn't lose it."""
        with self.cond:
            if self.ended is None:
                self.state["reason"] = reason
                self._changed()

    def end(self, outcome: str, reason: str = "", note: str = "") -> None:
        """The job is over. The first end stands. `reason` counts where the change was told nothing before;
        `note` is what a restart added."""
        with self.cond:
            if self.ended is not None:
                return
            for i in self.state["invs"]:
                if i["run"] and i["state"] == "running":  # cut off, or ended before it was settled
                    verdict = self._verdict(i["run"])
                    i.update(state="cut" if verdict is None else "record", verdict=verdict or "")
                elif i["state"] == "waiting" and len(self.state["invs"]) > 1:
                    i["state"] = "lost" if self.late else "notrun"  # an earlier process may have got further
            self.state.update(ended=self.hub.clock(), outcome=outcome, reason=self.state["reason"] or reason,
                              note=note, held=None, late=self.late)
            self._changed()

    # -- what it shows --

    def record(self, inv: str) -> str | None:
        """The run id of an inventory's record, once it has one."""
        with self.cond:
            i = self._inv(inv)
            return i["run"] if i is not None and i["state"] == "record" else None

    def target(self, chosen: str | None = None) -> str | None:
        """The run that this page shows now. Live: its only inventory's, or the one `chosen` on the overview.
        Its record only once the job is over: before, the job may still end in another way than Ansible did (what
        an apply leaves for later can't be saved, the change can't be told, ferry is killed). None when there is
        no run, and when the job has more to say than the record."""
        with self.cond:
            s, invs = self.state, self.state["invs"]
            if s["held"] or s["note"]:
                return None
            if self.ended is None:
                return next((i["run"] for i in invs if (len(invs) == 1 or i["run"] == chosen) and _live(self, i)), None)
            told = len(invs) == 1 and invs[0]["state"] == "record" and s["outcome"] in ("ok", "failed")
            return invs[0]["run"] if told else None

    def frame(self, last: int) -> tuple[int, bytes, bool]:
        """(version, the event-stream bytes a viewer at version `last` needs, whether that was the end)."""
        with self.cond:
            if self.target():
                return self.version, sse(self.version, "move", "{}"), True
            if self.version <= last and self.ended is None:
                return last, b"", False
            out = [_patch({"op": "html", "id": "bar", "html": render_bar(self, self.hub.clock())}),
                   _patch({"op": "html", "id": "job", "html": render_body(self)}),
                   _patch({"op": "title", "text": title(self)}, self.version)]
            if self.ended is not None:
                out.append(sse(None, "end", json.dumps({"op": "end", "word": word(self)})))
            return self.version, b"".join(out), self.ended is not None

    def wait(self, last: int, timeout: float) -> None:
        with self.cond:
            if self.version <= last and self.ended is None:
                self.cond.wait(timeout)


def _new_inv(name: str) -> dict:
    return {"name": name, "state": "waiting", "run": None, "verdict": "", "reasons": []}


def new_state(meta: dict, now: float) -> dict:
    """`meta`: job (its number), row (when its row was opened), action, repo, change, sha, user, inventory,
    limit, tags, skip_tags."""
    return {"job": None, "row": None, **meta, "opened": now, "started": None, "ended": None, "outcome": None,
            "reason": "", "note": "", "held": None, "late": False, "steps": [],
            "invs": [_new_inv(meta["inventory"])] if meta.get("inventory") else []}


def _patch(data: dict, seq: int | None = None) -> bytes:
    return sse(seq, "patch", json.dumps(data, separators=(",", ":"), ensure_ascii=False))


# ---- rendering ------------------------------------------------------------------------------------------

def _md(text: str) -> str:
    """ferry's comment text as HTML. It is escaped first; the numeric entities that render.inline writes for
    markup characters are let through, so they show as those characters."""
    from .audit import markdown_html
    return re.sub(r"&amp;(#[0-9]{1,7};)", r"&\1", markdown_html(text))


def _clock(at) -> str:
    return time.strftime("%H:%M:%S UTC", time.gmtime(float(at)))


def _live(page: JobPage, i: dict):
    """The LiveRun of an inventory that Ansible works on now, or None."""
    run = page.hub.get(i["run"]) if i["state"] == "running" else None
    return run if run is not None and not run.over else None


def _live_run(page: JobPage):
    """(inventory, LiveRun) of the run going on now, or None."""
    return next(((i["name"], run) for i in page.state["invs"] if (run := _live(page, i))), None)


def _finishing(page: JobPage) -> bool:
    """Ansible is done, with an inventory whose result isn't out yet or with all of them, and the job isn't over."""
    invs = page.state["invs"]
    return _live_run(page) is None and (any(i["state"] == "running" for i in invs) or
                                        any(i["run"] for i in invs) and all(i["state"] not in OPEN for i in invs))


def _nothing(page: JobPage) -> bool:
    return bool(page.state["invs"]) and all(i["state"] == "nothing" for i in page.state["invs"])


def word(page: JobPage) -> str:
    """The bar's first words: where the job is, or how it ended."""
    s = page.state
    if s["ended"] is not None:
        if s["outcome"] == "ok" and _nothing(page):
            return f"☑️ Nothing to {s['action']}"
        if s["outcome"] == "error" and any(i["state"] == "unsaved" for i in s["invs"]):
            return "⚠️ Not all of it was saved"
        return OUTCOME.get(s["outcome"], "Ended")
    if s["held"]:
        return s["held"][0]
    if s["started"] is None:
        return "◌ Waiting"
    live = _live_run(page)
    return f"▶ {STATE_WORD.get(live[1].state, live[1].state)}" if live else "⏳ Finishing" if _finishing(page) else "⚙️ Preparing"


def what(page: JobPage) -> str:
    s = page.state
    if len(s["invs"]) == 1:
        where = f": {s['invs'][0]['name']}"
    else:
        where = f": {len(s['invs'])} inventories" if s["invs"] else ""
    return f"ferry {s['action']}{where}"


def title(page: JobPage) -> str:
    return f"{word(page)}: {what(page)}"


def _jobs(n: int) -> str:
    return f"{n} job" + ("" if n == 1 else "s")


def _now_line(page: JobPage) -> str:
    s = page.state
    if s["ended"] is not None:
        if s["late"]:  # when it stopped isn't known, only when ferry was back
            return f"{'started' if s['started'] else 'queued'} {_e(_clock(s['started'] or s['opened']))}"
        if s["started"] is None:
            return "It never started."
        return f"took {_e(duration(s['ended'] - s['started']))}"
    if s["held"]:
        return "Its comment may be out of date."
    if s["started"] is None:
        running, waiting = page.ahead
        if not running + waiting:
            return "No job ahead of it: it starts now."
        parts = [f"{running} running"] * bool(running) + [f"{waiting} waiting"] * bool(waiting)
        return f"{_jobs(running + waiting)} ahead of it ({', '.join(parts)}). ferry runs one job at a time."
    live = _live_run(page)
    if live:
        return f"{_e(live[0])} runs now"
    if _finishing(page):
        return "Ansible is done. ferry posts the result."
    return _e(s["steps"][-1][1]) if s["steps"] else "Starting"


def render_bar(page: JobPage, now: float) -> str:
    s = page.state
    since = s["started"] or s["opened"]
    clock = "" if s["ended"] is not None or s["held"] else f" · <span data-tick=elapsed>{_e(duration(now - since))}</span>"
    return (f'<div id=bar class=bar data-started="{since:.3f}" data-now="{now:.3f}">'
            f'<div class=l1><strong class=st>{_e(word(page))}</strong> · {_e(what(page))}{clock}</div>'
            f'<div class=l2>{_now_line(page)}</div></div>')


def _run_link(page: JobPage, i: dict, text: str) -> str:
    return f'<a href="{_e(page.base)}/runs/{_e(i["run"])}">{text}</a>'


def _inv_row(page: JobPage, i: dict) -> str:
    from .audit import _inline_md
    if page.state["held"] and i["state"] in OPEN:
        return "<td>◌ not known yet</td><td></td>"
    if i["state"] == "running":
        run = _live(page, i)
        if run is None:
            return "<td>ending</td><td></td>"
        # Under the job's address: when the run is over, its reader is back on this overview (#198).
        return (f"<td>▶ {_e(STATE_WORD.get(run.state, run.state))} since {_e(_clock(run.started))}</td>"
                f'<td><a href="{_e(page.base)}/runs/job/{_e(page.id)}/{_e(run.id)}">follow the run</a></td>')
    if i["state"] == "record":
        return f"<td>{_inline_md(i['verdict'])}</td><td>{_run_link(page, i, 'record')}</td>"
    why = "".join(f"<li>{_md(r)}</li>" for r in i["reasons"])
    what = _inline_md(i["verdict"]) if i["verdict"] else _e(INV_WORD.get(i["state"], i["state"]))
    link = _run_link(page, i, "record") if i["state"] in ("unsaved", "blocked") and i["run"] else ""
    return f"<td>{what}{f'<ul>{why}</ul>' if why else ''}</td><td>{link}</td>"


def render_body(page: JobPage) -> str:
    """What stands under the bar: the reason it ended, the inventories, the steps so far."""
    s = page.state
    parts = ["<div id=job>"]
    parts += [f"<div class=card>{_md(text)}</div>" for text in ((s["held"] or ["", ""])[1], s["reason"], s["note"]) if text]
    if len(s["invs"]) == 1:
        [i] = s["invs"]
        if i["reasons"]:
            parts.append("<div class=card><ul>" + "".join(f"<li>{_md(r)}</li>" for r in i["reasons"]) + "</ul></div>")
        if i["run"] and i["state"] in ("record", "unsaved", "blocked"):
            parts.append(f"<p>{_run_link(page, i, 'The record of its run')}</p>")
    elif s["invs"]:
        parts.append("<h2 id=inventories>Inventories</h2><table><tr><th>inventory</th><th>state</th><th>run</th></tr>"
                     + "".join(f"<tr><td>{_e(i['name'])}</td>{_inv_row(page, i)}</tr>" for i in s["invs"]) + "</table>")
    if s["steps"]:
        last = len(s["steps"]) - 1
        now = s["ended"] is None and not s["held"] and _live_run(page) is None and not _finishing(page)
        parts.append("<h2 id=steps>Steps</h2><ul style=\"list-style:none;padding:0\">" + "".join(
            f"<li>{'▶' if now and n == last else '·'} {_e(_clock(at))} {_e(text)}</li>"
            for n, (at, text) in enumerate(s["steps"])) + "</ul>")
    elif s["ended"] is None and not s["held"]:
        parts.append("<p>Nothing has run yet. This page moves on by itself.</p>")
    parts.append("</div>")
    return "".join(parts)


def _details(page: JobPage) -> str:
    s = page.state
    idx = f'{page.base}/runs?{urlencode({"repo": s.get("repo") or "", "change": s.get("change") or ""})}'
    rows = [("Job", f'{_e(s.get("job") or "")} <code>{_e(page.id)}</code> · <a href="{_e(idx)}">all runs for this change</a>'),
            ("Action", _e(s["action"])), ("Repository", _e(s.get("repo"))), ("Change", _e(f"#{s.get('change')}")),
            ("Commit", f'<code>{_e(s.get("sha"))}</code>'), ("Inventory", _e(s.get("inventory") or "all")),
            *((name, _e(s[key])) for name, key in (("Limit", "limit"), ("Tags", "tags"), ("Skip-tags", "skip_tags"))
              if s.get(key)),
            ("Triggered by", _e(s.get("user"))),
            *([("Extra variables", f'<pre>{_e(s["extra_vars"])}</pre>')] if s.get("extra_vars") else []),
            ("Queued", _e(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(s["opened"]))))]
    return "<table class=hdr>" + "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows) + "</table>"


def render_job_page(page: JobPage, wrap) -> str:
    """The whole page. `wrap`: audit._page."""
    with page.cond:
        now = page.hub.clock()
        live = " data-live=1" if page.ended is None else ""
        note = ("<noscript><p class=card>This page is a snapshot of the job at load time: reload to update.</p>"
                "</noscript>" if live else "")
        body = (f'<main id=main data-job="{_e(page.id)}" data-seq="{page.version}" data-base="{_e(page.base)}"{live}>'
                f'{render_bar(page, now)}<details id=details><summary>Job details</summary>{_details(page)}</details>'
                f'{render_body(page)}{note}<div id=sr class=sr aria-live=polite></div></main>'
                f'<script src="{_e(page.base)}/runs/live.js"></script>')
        return wrap(title(page), body)
