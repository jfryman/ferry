"""ferry.yaml: per-repo configuration.

Everything has a default so a repo with an empty ferry.yaml and an `inventories/<name>/` layout works.
The file lives in the *config* repo (the one holding playbooks), but in CI it is read from the MR's
checkout, so treat it as untrusted input: nothing here can name a command to run.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path, PurePosixPath

import yaml

from .sshkeys import sensitive_globs


# In a field's metadata: the default it had in the first release with it.
_CAME_WITH = "ferry_came_with"


def later(came_with, **kw):
    """A ferry.yaml key added after 0.19.0 (#81): `key: type = later(<default>)`. While it has that value it is
    left out of Config.digest(), so plans from before the key stay valid. If a later release changes the
    default, write `later(<the first default>, default=<the new one>)`: the digest then changes, as it must."""
    if not kw:
        kw = {"default_factory": lambda: deepcopy(came_with)}
    return field(metadata={_CAME_WITH: came_with}, **kw)


def _digested(value):
    """asdict(), without the later() fields that say nothing new."""
    if is_dataclass(value):
        return {f.name: _digested(getattr(value, f.name)) for f in fields(value)
                if _CAME_WITH not in f.metadata
                or _json(_digested(getattr(value, f.name))) != _json(_digested(f.metadata[_CAME_WITH]))}
    if isinstance(value, (list, tuple)):
        return [_digested(v) for v in value]
    if isinstance(value, dict):
        return {k: _digested(v) for k, v in value.items()}
    return value


def _json(value) -> str:
    return json.dumps(value, sort_keys=True)


# What an inventory may override from the top-level `apply` (#27): who may apply it, how many approvals.
INVENTORY_APPLY_KEYS = ("allowed_users", "min_approvals", "run_allowed", "auto_pass_unchanged")


@dataclass
class PlaybookConfig:
    name: str | None
    path: str
    inventory: str | None = None
    autoplan: bool = True


@dataclass
class InventoryConfig:
    name: str
    path: str  # directory (or file) relative to the repo root, passed to ansible -i
    # Overrides of the top-level apply rules for this inventory: allowed_users, min_approvals.
    apply: dict = field(default_factory=dict)


@dataclass
class ScopeConfig:
    # Changed files matching these never affect hosts (docs, CI, tests).
    ignore: list[str] = field(
        default_factory=lambda: [
            "*.md",
            "docs/**",
            "lode/**",
            "tests/**",
            ".gitlab-ci.yml",
            ".gitignore",
            ".yamllint*",
            ".ansible-lint*",
            "ci/**",
        ]
    )
    roles_dir: str = "roles"


@dataclass
class RedactConfig:
    # Regexes whose matches are replaced in any text ferry posts (plan/apply comments).
    patterns: list[str] = field(default_factory=list)
    # Exact values of these environment variables are masked wherever they appear.
    env_vars: list[str] = field(default_factory=list)
    # Diffs for files matching these globs are never shown, only "changed".
    sensitive_paths: list[str] = field(
        default_factory=lambda: [
            "/etc/shadow*",
            "/etc/gshadow*",
            "*.key",
            "*.pem",
            "*/.vault-token",
            "*/id_rsa*",
            *sensitive_globs(),  # every SSH key type ferry can generate (sshkeys.py)
            "*/ssh_host_*_key",
        ]
    )


@dataclass
class ApplyConfig:
    # CLI requires an explicit matching subject or group for each inventory (both modes).
    run_allowed: list[str] = field(default_factory=list)
    min_approvals: int = 1
    # If false, the MR author's own approval doesn't count.
    allow_author_approval: bool = False
    # Empty: anyone with Developer+ on the project may apply.
    allowed_users: list[str] = field(default_factory=list)
    # Refuse to apply when the plan had failed/unreachable/guard-blocked hosts.
    require_clean_plan: bool = True
    # A plan older than this must be re-run (hosts may have moved since).
    max_plan_age_hours: float = 24.0
    # Refuse to apply a PR that is behind its base branch (Atlantis `undiverged`): ansible applies
    # whole roles, so a stale branch would put the hosts back to what the base had before.
    require_up_to_date: bool = True
    # With several inventories, a bare apply (no inventory named) is refused: name each one.
    require_inventory: bool = False
    # A clean, whole-change plan of the MR head that changes nothing (0 changed tasks, every host
    # reached, no --limit/--tags, not behind the base) sets this inventory's `ferry/apply` status to
    # success by itself, and a bare apply skips it: there is nothing to apply. Off: a person applies it.
    auto_pass_unchanged: bool = False
    # An MR behind its base is rebased by ferry with the code host's own rebase (never a force-push)
    # when the rebase is conflict-free, instead of refused; the new head is planned again. GitLab only.
    auto_rebase: bool = False
    # An approval of an earlier head still counts when the MR's diff against its base is unchanged
    # since then (a pure rebase); any change to the diff needs a fresh approval. GitLab only.
    keep_approval_on_same_diff: bool = False


@dataclass
class GuardConfig:
    # A failed task whose message starts with this marker means "host refused to be touched"
    # (e.g. a 3D printer mid-print), not a broken run. Shown as blocked, not failed.
    busy_marker: str = "FERRY_HOST_BUSY"
    # The host fact a guard sets before it fails to say "defer this host, don't fail it" (#154):
    # {"reasons": [str, ...], "until": "<ISO-8601>" (optional)}. A deferred host keeps the plan clean
    # and apply skips it. Reasons are opaque text; ferry knows nothing else about them.
    defer_fact: str = "ferry_defer"


@dataclass
class DriftConfig:
    textfile_dir: str = "/var/lib/prometheus/node-exporter"
    textfile_name: str = "ansible_drift.prom"
    # Role run on each host before ferry writes the drift textfile (e.g. the printer guard).
    # Empty string disables.
    report_pre_role: str = ""
    become: bool = True


@dataclass
class PolicyConfig:
    # Paths (globs) where `check_mode: false` is allowed (read-only probes that must run in plan).
    check_mode_false_allow: list[str] = field(default_factory=list)
    # Regexes that are never allowed anywhere in playbooks/roles.
    deny_patterns: list[str] = field(
        default_factory=lambda: [
            r"lookup\(\s*['\"]pipe['\"]",
            r"query\(\s*['\"]pipe['\"]",
            r"(^|\s)(ansible\.builtin\.)?reboot\s*:",
        ]
    )
    scan_globs: list[str] = field(
        default_factory=lambda: ["*.yml", "*.yaml", "playbooks/**/*.yml", "roles/**/*.yml", "roles/**/*.yaml"]
    )


@dataclass
class ReportConfig:
    """How plan/apply results are reported (#146). Presentation only: not part of the plan digest."""
    # Inventory groups that are machine classes, in priority order: a host belongs to the first one it
    # is in, or to `unclassified`. Empty: each host's smallest group (by planned hosts) stands in.
    classes: list[str] = field(default_factory=list)
    # The comment's size target when the full report is published elsewhere (a GitHub check run, a
    # GitLab upload). Without one, the comment may use max_comment_chars.
    comment_chars: int = 10000
    # Publish the full report next to the comment. Off: everything goes in the comment, as before.
    publish: bool = True


@dataclass
class SSHConfig:
    known_hosts: str | None = None


@dataclass
class Config:
    ssh: SSHConfig = field(default_factory=SSHConfig)
    playbook: str = "site.yml"
    # Named projects replace the legacy single playbook; the first remains the drift default.
    playbooks: list[PlaybookConfig] = later([])
    inventories: list[InventoryConfig] = field(
        default_factory=lambda: [InventoryConfig("default", "inventory")]
    )
    scope: ScopeConfig = field(default_factory=ScopeConfig)
    redact: RedactConfig = field(default_factory=RedactConfig)
    apply: ApplyConfig = field(default_factory=ApplyConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)
    drift: DriftConfig = field(default_factory=DriftConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    report: ReportConfig = field(default_factory=ReportConfig)
    max_comment_chars: int = 60000
    # Base branches ferry handles besides the default branch. A PR into any other branch is never
    # planned or applied: that branch's merge rules (usually none) would be the only review gate.
    # The service reads this from the default branch's ferry.yaml, so a PR can't add its own base.
    base_branches: list[str] = field(default_factory=list)

    # Not a key: a digest of what ferry.yaml itself says, set by load(). It tells a changed file from a
    # ferry that reads the same file differently (#81), and decides nothing.
    file_digest = ""

    def inventory(self, name: str | None) -> InventoryConfig:
        if name is None:
            return self.inventories[0]
        for inv in self.inventories:
            if inv.name == name:
                return inv
        raise KeyError(f"unknown inventory {name!r}; known: {[i.name for i in self.inventories]}")

    def projects(self, inventory: str | None = None) -> list[PlaybookConfig]:
        """Configured projects, optionally restricted to one inventory's name."""
        projects = self.playbooks or [PlaybookConfig(None, self.playbook)]
        return [p for p in projects if inventory is None or p.inventory in (None, inventory)]

    def select_playbook(self, name: str | None) -> str | None:
        """Normalize a selection to its project name (None only in legacy mode)."""
        if name is None:
            return self.playbooks[0].name if self.playbooks else None
        if not self.playbooks and name == self.playbook:
            return None
        if isinstance(name, str) and any(p.name == name for p in self.playbooks):
            return name
        names = ", ".join(str(p.name or p.path) for p in self.projects())
        raise ValueError(f"that playbook isn't in ferry.yaml's `playbooks`; ferry can run: {names}")

    def playbook_path(self, identity: str | None) -> str:
        """Resolve a normalized project identity to the Ansible playbook path."""
        selected = self.select_playbook(identity)
        return next(p.path for p in self.projects() if p.name == selected)

    def apply_for(self, inventory: str | None) -> ApplyConfig:
        """The apply rules for one inventory: the top-level ones with its overrides."""
        inv = self.inventory(inventory)
        if not inv.apply:
            return self.apply
        return ApplyConfig(**{**asdict(self.apply), **inv.apply})

    def digest(self) -> str:
        """Stable hash: a plan made under one config is not valid for an apply under another."""
        # `report` only changes how results are shown (#146): a plan stays valid across it.
        # Keys added since 0.19.0 are left out while they have their first default (later(), #81).
        return _hash({k: v for k, v in _digested(self).items() if k != "report"})


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()[:16]


PLAYBOOK_RE = re.compile(r"\A(?!-)[A-Za-z0-9_./-]{1,200}\.ya?ml\Z")


def playbook_problem(name) -> str | None:
    """Why `name` can't be a playbook path, or None. It becomes an ansible-playbook argument."""
    if not isinstance(name, str) or not PLAYBOOK_RE.match(name):
        return "must be a .yml or .yaml path of letters, digits and _ . / - that doesn't start with -"
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or str(path) != name:
        return "must be a plain path relative to the repository root"
    return None


def _merge(cls, data: dict | None):
    data = data or {}
    obj = cls()
    for key, value in data.items():
        if not hasattr(obj, key):
            raise ValueError(f"{cls.__name__}: unknown key {key!r}")
        setattr(obj, key, value)
    return obj


def _check_inventory_apply(inv: InventoryConfig) -> None:
    where = f"ferry.yaml: inventory {inv.name!r}: apply"
    if not isinstance(inv.apply, dict):
        raise ValueError(f"{where} must be a mapping")
    for key, value in inv.apply.items():
        if key not in INVENTORY_APPLY_KEYS:
            raise ValueError(f"{where}: only {', '.join(INVENTORY_APPLY_KEYS)} can be set per inventory, not {key!r}")
    users = inv.apply.get("allowed_users", [])
    if not isinstance(users, list) or not all(isinstance(u, str) and u for u in users):
        raise ValueError(f"{where}: allowed_users must be a list of usernames")
    allowed = inv.apply.get("run_allowed", [])
    if not isinstance(allowed, list) or not all(isinstance(x, str) and x for x in allowed):
        raise ValueError(f"{where}: run_allowed must be a list of subjects/groups")
    if not isinstance(inv.apply.get("auto_pass_unchanged", False), bool):
        raise ValueError(f"{where}: auto_pass_unchanged must be true or false")
    n = inv.apply.get("min_approvals", 0)
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError(f"{where}: min_approvals must be a whole number >= 0")


def load(path: str | Path) -> Config:
    path = Path(path)
    raw = yaml.safe_load(path.read_text()) if path.exists() else {}
    raw = raw or {}
    cfg = Config()
    for key, value in raw.items():
        if key == "inventories":
            cfg.inventories = [InventoryConfig(**i) for i in value]
        elif key in ("scope", "redact", "apply", "guard", "drift", "policy", "ssh", "report"):
            sub = getattr(cfg, key)
            setattr(cfg, key, _merge(type(sub), value))
        elif key in Config.__dataclass_fields__:
            setattr(cfg, key, value)
        else:
            raise ValueError(f"ferry.yaml: unknown key {key!r}")
    known = cfg.ssh.known_hosts
    if known is not None and (not isinstance(known, str) or not known.strip()
            or "\\" in known or PurePosixPath(known).is_absolute()
            or any(ord(c) < 32 for c in known) or ".." in PurePosixPath(known).parts):
        raise ValueError("ferry.yaml: ssh.known_hosts must be a repository-relative path without traversal")
    if not cfg.inventories:
        raise ValueError("ferry.yaml: at least one inventory is required")
    if not isinstance(cfg.playbooks, list) or ("playbooks" in raw and not cfg.playbooks):
        raise ValueError("ferry.yaml: playbooks must be a nonempty list of named project mappings")
    if "playbooks" in raw and "playbook" in raw:
        raise ValueError("ferry.yaml: use playbooks or playbook, not both")
    projects = []
    for entry in cfg.playbooks:
        if not isinstance(entry, dict) or set(entry) - {"name", "path", "inventory", "autoplan"}:
            raise ValueError("ferry.yaml: playbooks entries must be named project mappings with name, path, inventory, autoplan")
        name = entry.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", name):
            raise ValueError("ferry.yaml: playbooks name must be a plain project name")
        bad = playbook_problem(entry.get("path"))
        if bad:
            raise ValueError(f"ferry.yaml: playbooks path {bad}")
        inventory = entry.get("inventory")
        if inventory is not None and (not isinstance(inventory, str) or inventory not in [i.name for i in cfg.inventories]):
            raise ValueError("ferry.yaml: playbooks inventory must name a configured inventory")
        if not isinstance(entry.get("autoplan", True), bool):
            raise ValueError("ferry.yaml: playbooks autoplan must be true or false")
        projects.append(PlaybookConfig(**entry))
    if len({p.name for p in projects}) != len(projects):
        raise ValueError("ferry.yaml: playbooks names must be unique")
    cfg.playbooks = projects
    if projects:
        cfg.playbook = projects[0].path
    for inv in cfg.inventories:
        _check_inventory_apply(inv)
    if not isinstance(cfg.apply.run_allowed, list) or not all(
            isinstance(x, str) and x for x in cfg.apply.run_allowed):
        raise ValueError("ferry.yaml: apply.run_allowed must be a list of subjects/groups")
    for key in ("auto_pass_unchanged", "auto_rebase", "keep_approval_on_same_diff"):
        if not isinstance(getattr(cfg.apply, key), bool):
            raise ValueError(f"ferry.yaml: apply.{key} must be true or false")
    classes = cfg.report.classes
    if not isinstance(classes, list) or not all(isinstance(c, str) and c.strip() for c in classes):
        raise ValueError("ferry.yaml: report.classes must be a list of inventory group names")
    n = cfg.report.comment_chars
    if not isinstance(n, int) or isinstance(n, bool) or n < 2000:
        raise ValueError("ferry.yaml: report.comment_chars must be a whole number >= 2000")
    if not isinstance(cfg.report.publish, bool):
        raise ValueError("ferry.yaml: report.publish must be true or false")
    if not isinstance(cfg.base_branches, list) or not all(isinstance(b, str) and b for b in cfg.base_branches):
        raise ValueError("ferry.yaml: base_branches must be a list of branch names")
    cfg.file_digest = _hash({k: v for k, v in raw.items() if k != "report"})
    return cfg
