"""Changed files -> the hosts/groups a plan must cover.

Rules, in order (first match wins per file):
  ignore globs (docs, CI, tests)            -> nothing
  <inv>/host_vars/<h>[.yml|/...]            -> host h
  <inv>/group_vars/<g>[.yml|/...]           -> group g   (all -> everything)
  roles/<r>/...                             -> hosts of every play that uses r, directly, through
                                               include_role/import_role, or through role deps
  a playbook in the site.yml import graph   -> that playbook's plays' hosts (site.yml -> everything)
  anything else (inventory file, ansible.cfg, requirements, ferry.yaml, plugins, unknown) -> everything

Over-approximation is the safe direction: a play with a complex host pattern (`a:&b`, `!c`)
widens to everything rather than risk planning less than will be applied. When every "everything"
comes from plays' host patterns, though, `Scope.narrow` keeps those patterns (and the plain ones):
the plan resolves them with Ansible against its inventory (#120), and an inventory where they match
no host is out of scope. `everything` and `limit` stay static: apply re-checks them without a runner.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import yaml

ROLE_INCLUDE_KEYS = (
    "include_role",
    "import_role",
    "ansible.builtin.include_role",
    "ansible.builtin.import_role",
)
IMPORT_PLAYBOOK_KEYS = ("import_playbook", "ansible.builtin.import_playbook")
TASK_LIST_KEYS = ("tasks", "pre_tasks", "post_tasks", "handlers", "block", "rescue", "always")


@dataclass
class Scope:
    everything: bool = False
    patterns: set[str] = field(default_factory=set)
    reasons: list[tuple[str, str]] = field(default_factory=list)
    # #120: with everything, the Ansible patterns that still bound it (play host patterns, groups,
    # hosts), each resolved on its own; None when something really means every host.
    narrow: list[str] | None = None
    # Set by the plan: narrow resolved to no host in this inventory.
    resolved_empty: bool = False
    # What the change touches, for the report's "expected" (#146): roles (with the roles that pull
    # them in), hosts (host_vars) and groups (group_vars; `all` = every host).
    roles: set[str] = field(default_factory=set)
    hosts: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)

    @property
    def empty(self) -> bool:
        return self.resolved_empty or (not self.everything and not self.patterns)

    @property
    def limit(self) -> str | None:
        """Value for --limit; None means no limit (all hosts)."""
        if self.everything:
            return None
        return ":".join(sorted(self.patterns))

    def describe(self) -> str:
        if self.resolved_empty:
            what = "the changed plays' host patterns" if self.everything else ", ".join(sorted(self.patterns))
            return f"no hosts ({what} match no host in this inventory)"
        if self.everything:
            return "all hosts"
        if self.empty:
            return "no hosts"
        return ", ".join(sorted(self.patterns))


class _ScopeLoader(yaml.SafeLoader):
    """Inspect YAML structure only; never evaluate templates, decrypt, or construct Python objects."""


# Custom-tagged values are opaque. They are harmless in vars and module arguments,
# but must not be mistaken for a static host, role name, import, or list of plays.
_TAGGED = object()
_ScopeLoader.add_constructor(None, lambda loader, node: _TAGGED)


def _load_yaml(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ScopeLoader)


_READ_ERRORS = (OSError, UnicodeError, yaml.YAMLError, ValueError, TypeError, RecursionError)


def _role_name(entry) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return entry.get("role") or entry.get("name")
    return None


def _roles_in_tasks(tasks) -> set[str]:
    found: set[str] = set()
    if tasks is None:
        return found
    if not isinstance(tasks, list):
        raise ValueError("invalid tasks")
    for task in tasks:
        if not isinstance(task, dict):
            continue
        for key in ROLE_INCLUDE_KEYS:
            if key in task:
                name = _role_name(task[key])
                if not isinstance(name, str) or "{{" in name or "{%" in name:
                    raise ValueError("dynamic role")
                found.add(name)
        for key in ("block", "rescue", "always"):
            found |= _roles_in_tasks(task.get(key))
    return found


def _pattern(hosts) -> str:
    """Play hosts as one Ansible pattern (a list's items are one pattern list: `,`-joined)."""
    if isinstance(hosts, list):
        return ",".join(str(h) for h in hosts)
    return str(hosts)


def _simple_pattern(hosts) -> list[str] | None:
    """Play hosts -> plain names, or None when the pattern needs set algebra."""
    if isinstance(hosts, list):
        parts = [str(h) for h in hosts]
    else:
        parts = [p for p in str(hosts).replace(",", ":").split(":") if p]
    if any(p.startswith(("&", "!")) or "*" in p or "{{" in p or "~" in p for p in parts):
        return None
    return parts


@dataclass
class Play:
    file: str
    hosts: list[str] | None  # None: complex pattern -> everything
    roles: set[str]
    pattern: str = "all"  # the play's hosts, as written

    @property
    def targets(self) -> str:
        return "targets all" if self.pattern == "all" else f"targets {self.pattern}"


class RepoGraph:
    def __init__(self, repo: Path, playbook: str, roles_dir: str = "roles"):
        self.repo = repo
        self.roles_dir = roles_dir
        self.plays: list[Play] = []
        self.playbook_files: set[str] = set()
        self.play_errors: set[str] = set()
        self.role_errors: set[str] = set()
        self.imports: dict[str, set[str]] = {}
        self._walk(PurePosixPath(playbook))
        try:
            self.role_deps = self._role_deps()
        except _READ_ERRORS:
            self.role_errors.add(roles_dir)
            self.role_deps = {}

    def _walk(self, rel: PurePosixPath):
        key = str(rel)
        if key in self.playbook_files:
            return
        self.playbook_files.add(key)
        try:
            path = (self.repo / rel).resolve()
            if not path.is_relative_to(self.repo.resolve()):
                raise ValueError("import outside checkout")
            data = _load_yaml(path)
            if data is None:
                return
            if not isinstance(data, list):
                raise ValueError("invalid playbook")
            for play in data:
                if not isinstance(play, dict):
                    raise ValueError("invalid play")
                imported = next((k for k in IMPORT_PLAYBOOK_KEYS if k in play), None)
                if imported:
                    name = play[imported]
                    if not isinstance(name, str) or "{{" in name or "{%" in name:
                        raise ValueError("dynamic import")
                    target = (path.parent / name).resolve().relative_to(self.repo.resolve())
                    self.imports.setdefault(key, set()).add(target.as_posix())
                    self._walk(PurePosixPath(target))
                    continue
                roles = self._role_names(play.get("roles"))
                for k in ("tasks", "pre_tasks", "post_tasks", "handlers"):
                    roles |= _roles_in_tasks(play.get(k))
                hosts = play.get("hosts")
                if (not isinstance(hosts, (str, list)) or not hosts
                        or isinstance(hosts, list) and any(not isinstance(h, str) for h in hosts)
                        or _simple_pattern(hosts) == []):
                    raise ValueError("invalid hosts")
                self.plays.append(Play(key, _simple_pattern(hosts), roles, _pattern(hosts)))
        except (*_READ_ERRORS, RuntimeError):
            self.play_errors.add(key)

    @staticmethod
    def _role_names(entries) -> set[str]:
        if entries is None:
            return set()
        if not isinstance(entries, list):
            raise ValueError("invalid roles")
        names = {_role_name(e) for e in entries}
        if any(not isinstance(n, str) or "{{" in n or "{%" in n for n in names):
            raise ValueError("dynamic role")
        return names

    def descendants(self, key: str) -> set[str]:
        seen: set[str] = set()
        pending = [key]
        while pending:
            book = pending.pop()
            if book not in seen:
                seen.add(book)
                pending.extend(self.imports.get(book, ()))
        return seen

    def _role_deps(self) -> dict[str, set[str]]:
        deps: dict[str, set[str]] = {}
        root = self.repo / self.roles_dir
        if not root.is_dir():
            return deps
        for role in sorted(p for p in root.iterdir() if p.is_dir()):
            names: set[str] = set()
            for meta_file in (role / "meta" / "main.yml", role / "meta" / "main.yaml", role / "meta" / "main.json"):
                try:
                    meta = _load_yaml(meta_file)
                    if meta is not None:
                        if not isinstance(meta, dict):
                            raise ValueError("invalid role metadata")
                        names |= self._role_names(meta.get("dependencies"))
                except FileNotFoundError:
                    pass  # role metadata is optional
                except _READ_ERRORS:
                    self.role_errors.add(meta_file.relative_to(self.repo).as_posix())
            for tasks_file in sorted((role / "tasks").rglob("*")):
                if tasks_file.suffix not in (".yml", ".yaml", ".json"):
                    continue
                try:
                    names |= _roles_in_tasks(_load_yaml(tasks_file))
                except _READ_ERRORS:
                    self.role_errors.add(tasks_file.relative_to(self.repo).as_posix())
            deps[role.name] = names
        return deps

    def roles_using(self, role: str) -> set[str]:
        """role plus every role that (transitively) pulls it in."""
        users = {role}
        changed = True
        while changed:
            changed = False
            for name, deps in self.role_deps.items():
                if name not in users and deps & users:
                    users.add(name)
                    changed = True
        return users


def _first_component(rest: str) -> str:
    name = rest.split("/", 1)[0]
    for ext in (".yml", ".yaml", ".json"):
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def compute(
    repo: str | Path,
    changed_files: list[str],
    inventory_path: str,
    playbook: str,
    ignore: list[str],
    roles_dir: str = "roles",
    inert: dict[str, str] | None = None,
    base_repo: Path | None = None,
) -> Scope:
    """`inert`: changed files known to change no host, with the reason (e.g. a ferry.yaml whose
    only change is display settings, #150); treated like ignored files."""
    repo = Path(repo)
    graph = RepoGraph(repo, playbook, roles_dir)
    base = RepoGraph(base_repo, playbook, roles_dir) if base_repo is not None else None
    scope = Scope()
    inv = inventory_path.rstrip("/")
    inv_dir = inv if (repo / inv).is_dir() else str(PurePosixPath(inv).parent)
    vars_roots = [f"{inv_dir}/host_vars/", "host_vars/"], [f"{inv_dir}/group_vars/", "group_vars/"]

    play_patterns: set[str] = set()
    narrowable = True  # False once something means every host whatever the plays say
    complex_play = False  # resolving only helps when a play's pattern can exclude hosts

    def everything(reason: str, f: str, play: Play | None = None):
        nonlocal narrowable, complex_play
        scope.everything = True
        scope.reasons.append((f, reason))
        if play is None or "{{" in play.pattern or "{%" in play.pattern:
            narrowable = False
        else:
            play_patterns.add(play.pattern)
            complex_play = complex_play or play.hosts is None

    for f in sorted(set(changed_files)):
        if any(fnmatch.fnmatch(f, g) for g in ignore):
            scope.reasons.append((f, "ignored"))
            continue
        if inert and f in inert:
            scope.reasons.append((f, f"ignored: {inert[f]}"))
            continue
        host_root = next((r for r in vars_roots[0] if f.startswith(r)), None)
        group_root = next((r for r in vars_roots[1] if f.startswith(r)), None)
        if host_root:
            h = _first_component(f[len(host_root):])
            scope.patterns.add(h)
            scope.hosts.add(h)
            scope.reasons.append((f, f"host {h}"))
            continue
        if group_root:
            g = _first_component(f[len(group_root):])
            scope.groups.add(g)
            if g == "all":
                everything("group all", f)
            else:
                scope.patterns.add(g)
                scope.reasons.append((f, f"group {g}"))
            continue
        if f.startswith(f"{roles_dir}/"):
            role = f[len(roles_dir) + 1:].split("/", 1)[0]
            for side, g in (("head", graph), ("base", base)):
                if g is not None:
                    for problem in sorted(g.play_errors | g.role_errors):
                        everything(f"could not inspect {side} role usage in {problem}", f)
            users = graph.roles_using(role)
            scope.roles.update(users)
            plays = [p for p in graph.plays if p.roles & users]
            if not plays:
                scope.reasons.append((f, f"role {role} is not used by any play"))
                continue
            for p in plays:
                if p.hosts is None or "all" in p.hosts:
                    everything(f"role {role} (play in {p.file} {p.targets})", f, p)
                else:
                    scope.patterns.update(p.hosts)
                    scope.reasons.append((f, f"role {role} -> {', '.join(p.hosts)}"))
            continue
        if f == playbook:
            for side, g in (("head", graph), ("base", base)):
                if g is not None:
                    for problem in sorted(g.play_errors):
                        everything(f"could not inspect {side} playbook {problem}", f)
            everything("top-level playbook", f)
            continue
        if f in graph.playbook_files or (base and f in base.playbook_files):
            plays = []
            for side, g in (("head", graph), ("base", base)):
                if g is not None:
                    descendants = g.descendants(f)
                    for problem in sorted(g.play_errors & descendants):
                        everything(f"could not inspect {side} playbook {problem}", f)
                    plays.extend(p for p in g.plays if p.file in descendants and p not in plays)
            for p in plays:
                if p.hosts is None or "all" in p.hosts:
                    everything(f"playbook {f} {p.targets}", f, p)
                else:
                    scope.patterns.update(p.hosts)
                    scope.reasons.append((f, f"playbook -> {', '.join(p.hosts)}"))
            continue
        everything("not a known host/group/role file", f)

    if scope.everything:
        if narrowable and complex_play:
            scope.narrow = sorted(play_patterns | scope.patterns)
        scope.patterns.clear()
    return scope
