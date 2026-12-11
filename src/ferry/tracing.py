"""OpenTelemetry traces for `ferry serve` jobs: off unless an OTLP endpoint is configured.

One trace per job: a root `ferry.job` span, a child per phase (intake, queue wait, checkout,
credentials, scope, lock, limit, ansible.run, results.parse, comment, status), and under
`ansible.run` a span per Ansible play and task.

Play and task spans are built here, in the service, from the timestamps the ferry_events callback
writes to its events file. The callback runs inside ansible-playbook, often in the executor's
container (executor.py), whose Python needn't have OpenTelemetry; the events file already comes
back over the executor socket. The job's W3C `traceparent` also goes into ansible-playbook's
environment as TRACEPARENT (over the socket, in the request's env), so a callback that knows
OpenTelemetry (community.general.opentelemetry) can join the same trace.

Configuration is the standard OTEL_* environment: OTEL_EXPORTER_OTLP_ENDPOINT or
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT turns it on; OTEL_EXPORTER_OTLP_(TRACES_)PROTOCOL picks
http/protobuf (default) or grpc; OTEL_SERVICE_NAME (default `ferry`), OTEL_RESOURCE_ATTRIBUTES,
OTEL_SDK_DISABLED and OTEL_TRACES_EXPORTER=none behave as usual. Needs `pip install
'ferry[tracing]'`; without it, or without an endpoint, every helper here is a no-op.

Attributes are a fixed, small set: no task arguments, results, diffs or messages, and nothing
credential-shaped (attribute names that look like a secret are dropped by `_clean`). Exceptions are
recorded as their type name only: their text can carry hosts, paths or worse.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import time
from typing import Callable, Iterator

from . import __version__

log = logging.getLogger("ferry.tracing")

_tracer = None
_provider = None

# Attribute names that must never be set, whatever the value (checked on every span).
SECRET_WORDS = ("token", "password", "secret", "jwt", "private", "signed_key", "credential_value", "vault_pass")
MAX_NAME = 120


def configured(env=None) -> bool:
    env = os.environ if env is None else env
    if env.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    if env.get("OTEL_TRACES_EXPORTER", "").strip().lower() == "none":
        return False
    return bool(env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT"))


def enabled() -> bool:
    return _tracer is not None


def _exporter(env):
    proto = (env.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL") or env.get("OTEL_EXPORTER_OTLP_PROTOCOL")
             or "http/protobuf").strip().lower()
    if proto == "grpc":
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    return OTLPSpanExporter()  # endpoint, headers, timeout: from the OTEL_* environment


def setup(exporter=None, env=None) -> bool:
    """Install ferry's tracer. `exporter`: tests pass an in-memory one (exported synchronously).
    Returns whether tracing is on."""
    global _tracer, _provider
    env = os.environ if env is None else env
    if exporter is None and not configured(env):
        return False
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
        processor = SimpleSpanProcessor(exporter) if exporter is not None else BatchSpanProcessor(_exporter(env))
    except ImportError as e:
        log.warning("an OTLP endpoint is set, but OpenTelemetry isn't installed (%s): tracing is off; "
                    "install ferry[tracing]", e.name)
        return False
    resource = Resource.create({"service.name": env.get("OTEL_SERVICE_NAME") or "ferry",
                                "service.version": __version__})
    shutdown()
    _provider = TracerProvider(resource=resource)
    _provider.add_span_processor(processor)
    _tracer = _provider.get_tracer("ferry", __version__)
    if exporter is None:
        log.info("tracing on: OTLP %s", "configured endpoint")
    return True


def shutdown() -> None:
    """Flush and stop (on service exit; tests between cases)."""
    global _tracer, _provider
    if _provider is not None:
        try:
            _provider.shutdown()
        except Exception:  # a collector that's gone never blocks the exit
            log.warning("couldn't flush traces on shutdown")
    _tracer, _provider = None, None


def _secretish(key: str) -> bool:
    k = key.lower()
    return any(w in k for w in SECRET_WORDS)


def _clean(attrs: dict | None) -> dict:
    out = {}
    for k, v in (attrs or {}).items():
        if v is None or _secretish(k):
            continue
        if isinstance(v, (bool, int, float, str)):
            out[k] = v
        else:
            out[k] = str(v)
    return out


class _Noop:
    """What the span helpers hand out when tracing is off."""

    def set_attribute(self, key, value):
        pass

    def set_attributes(self, attrs):
        pass

    def is_recording(self):
        return False

    def error(self, description: str) -> None:
        pass


class _Span:
    """A thin wrapper that applies `_clean` to every attribute."""

    def __init__(self, span):
        self._span = span

    def set_attribute(self, key, value):
        self._span.set_attributes(_clean({key: value}))

    def set_attributes(self, attrs):
        self._span.set_attributes(_clean(attrs))

    def is_recording(self):
        return self._span.is_recording()

    def error(self, description: str) -> None:
        from opentelemetry.trace import Status, StatusCode
        self._span.set_status(Status(StatusCode.ERROR, description))


def _error(span, e: BaseException) -> None:
    from opentelemetry.trace import Status, StatusCode
    span.set_status(Status(StatusCode.ERROR, type(e).__name__))
    span.set_attribute("error.type", type(e).__name__)


@contextlib.contextmanager
def span(name: str, attrs: dict | None = None, start_ns: int | None = None) -> Iterator[_Span | _Noop]:
    """A child of the current span (or a root, if there is none), current while the block runs."""
    if _tracer is None:
        yield _Noop()
        return
    with _tracer.start_as_current_span(name, attributes=_clean(attrs), start_time=start_ns,
                                       record_exception=False, set_status_on_exception=False) as s:
        try:
            yield _Span(s)
        except BaseException as e:
            _error(s, e)
            raise


def timed(name: str, start_ns: int | None, end_ns: int | None, attrs: dict | None = None,
          error: bool = False, parent=None):
    """A finished child span with explicit times (things measured before the trace's span existed,
    or reconstructed from events). Returns the span (for parenting further timed spans), or None."""
    if _tracer is None or start_ns is None or end_ns is None:
        return None
    from opentelemetry import trace
    ctx = trace.set_span_in_context(parent) if parent is not None else None
    s = _tracer.start_span(name, context=ctx, attributes=_clean(attrs), start_time=start_ns)
    if error:
        from opentelemetry.trace import Status, StatusCode
        s.set_status(Status(StatusCode.ERROR))
    s.end(end_time=max(end_ns, start_ns))
    return s


def trace_id() -> str | None:
    """The current trace's id, as 32 hex digits, or None when tracing is off."""
    if _tracer is None:
        return None
    from opentelemetry import trace
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else None


def traceparent() -> str | None:
    """W3C traceparent of the current span, for ansible-playbook's environment."""
    if _tracer is None:
        return None
    from opentelemetry import trace
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-{int(ctx.trace_flags):02x}"


def now_ns() -> int:
    return time.time_ns()


# ---- Ansible runs ---------------------------------------------------------------------------------


def _ns(t) -> int | None:
    return int(float(t) * 1e9) if isinstance(t, (int, float)) else None


def _name(kind: str, name, redact: Callable[[str], str | None] | None) -> str:
    text = str(name or "?")
    if redact is not None:
        text = redact(text) or "?"
    return f"{kind} {text}"[:MAX_NAME]


def ansible_spans(timeline: list[dict], parent, end_ns: int,
                  redact: Callable[[str], str | None] | None = None) -> int:
    """Play and task spans, children of `parent` (the ansible.run span), from the ferry_events
    timeline. Counts per task: hosts that reported, and how many were changed, failed (not
    ignored), unreachable, skipped or ok. Returns how many spans it made."""
    if _tracer is None or parent is None:
        return 0
    plays: list[dict] = []
    play = task = None
    by_name: dict = {}

    def close_task(t):
        nonlocal task
        if task is not None and task["end"] is None:
            task["end"] = t
        task = None

    def close_play(t):
        nonlocal play
        close_task(t)
        if play is not None and play["end"] is None:
            play["end"] = t
        play = None

    for ev in timeline:
        t = _ns(ev.get("t"))
        kind = ev.get("type")
        if t is None:
            continue
        if kind == "play":
            close_play(t)
            play = {"name": ev.get("play"), "start": t, "end": None, "tasks": []}
            plays.append(play)
            by_name = {}
        elif kind == "task":
            close_task(t)
            if play is None:
                play = {"name": ev.get("play"), "start": t, "end": None, "tasks": []}
                plays.append(play)
            task = {"name": ev.get("task"), "action": ev.get("action"), "role": ev.get("role"),
                    "handler": bool(ev.get("handler")), "start": t, "end": None, "hosts": set(),
                    "counts": {"changed": 0, "failed": 0, "ignored": 0, "unreachable": 0, "skipped": 0, "ok": 0}}
            play["tasks"].append(task)
            by_name[task["name"]] = task
        elif kind == "result":
            # Under the free strategy results arrive out of order: count them on the task they name.
            target = by_name.get(ev.get("task")) or task
            if target is None:
                continue
            target["hosts"].add(ev.get("host"))
            status = ev.get("status")
            if status in target["counts"]:
                target["counts"][status] += 1
            target["end"] = max(target["end"] or t, t) if target is not task else target["end"]
        elif kind == "stats":
            close_play(t)
    close_play(end_ns)

    made = 0
    for p in plays:
        hosts = set().union(*(tk["hosts"] for tk in p["tasks"])) if p["tasks"] else set()
        totals = {k: sum(tk["counts"][k] for tk in p["tasks"]) for k in ("changed", "failed", "unreachable")}
        ps = timed(_name("ansible.play", p["name"], redact), p["start"], p["end"] or end_ns,
                   {"ansible.play.name": _name("", p["name"], redact).strip(), "ansible.play.host_count": len(hosts),
                    "ansible.play.task_count": len(p["tasks"]), "ansible.play.changed_count": totals["changed"],
                    "ansible.play.failed_count": totals["failed"],
                    "ansible.play.unreachable_count": totals["unreachable"]},
                   error=bool(totals["failed"] or totals["unreachable"]), parent=parent)
        made += 1
        for tk in p["tasks"]:
            c = tk["counts"]
            timed(_name("ansible.task", tk["name"], redact), tk["start"], tk["end"] or p["end"] or end_ns,
                  {"ansible.task.name": _name("", tk["name"], redact).strip(), "ansible.task.action": tk["action"],
                   "ansible.task.role": tk["role"], "ansible.task.handler": tk["handler"],
                   "ansible.task.host_count": len(tk["hosts"]),
                   **{f"ansible.task.{k}_count": v for k, v in c.items()}},
                  error=bool(c["failed"] or c["unreachable"]), parent=ps)
            made += 1
    return made


def run(runner, req, redact: Callable[[str], str | None] | None = None):
    """runner.run(req) inside an `ansible.run` span, with TRACEPARENT in ansible's environment and
    the play/task spans added from the result's timeline."""
    if _tracer is None:
        return runner.run(req)
    attrs = {"ansible.playbook": os.path.basename(req.playbook), "ansible.check": bool(req.check),
             "ansible.limit_set": req.limit is not None, "ansible.tags_set": req.tags is not None,
             "ansible.skip_tags_set": req.skip_tags is not None}
    with span("ansible.run", attrs) as s:
        tp = traceparent()
        if tp:
            req = dataclasses.replace(req, extra_env={**req.extra_env, "TRACEPARENT": tp})
        result = runner.run(req)
        t = result.totals() if hasattr(result, "totals") else {}
        s.set_attributes({"ansible.rc": getattr(result, "rc", None), "ansible.host_count": t.get("hosts"),
                          "ansible.hosts_changed": t.get("changed"), "ansible.hosts_failed": t.get("failed"),
                          "ansible.hosts_unreachable": t.get("unreachable")})
        from opentelemetry import trace
        ansible_spans(getattr(result, "timeline", None) or [], trace.get_current_span(), now_ns(), redact)
    return result
