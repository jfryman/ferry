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
import posixpath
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


def _load_yaml(path: Path):
    try:
        return yaml.safe_load(path.read_text()) or []
    except (OSError, yaml.YAMLError):
        return []


def _role_name(entry) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return entry.get("role") or entry.get("name")
    return None


def _roles_in_tasks(tasks) -> set[str]:
    found: set[str] = set()
    if not isinstance(tasks, list):
        return found
    for task in tasks:
        if not isinstance(task, dict):
            continue
        for key in ROLE_INCLUDE_KEYS:
            if key in task:
                name = _role_name(task[key])
                if name:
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
    sources: set[str] = field(default_factory=set)

    @property
    def targets(self) -> str:
        return "targets all" if self.pattern == "all" else f"targets {self.pattern}"


class RepoGraph:
    def __init__(self, repo: Path, playbook: str, roles_dir: str = "roles"):
        self.repo = repo
        self.roles_dir = roles_dir
        self.plays: list[Play] = []
        self.playbook_files: set[str] = set()
        self.uncertain_sources = False
        self._walk(PurePosixPath(playbook))
        self.role_deps = self._role_deps()
        for play in self.plays:
            # Roles can load shared files too. Follow every statically reachable dependency.
            used = set(play.roles)
            for role in self.role_deps:
                if self.roles_using(role) & play.roles:
                    used.add(role)
            for role in used:
                root = PurePosixPath(self.roles_dir, role)
                for section in ("tasks", "handlers"):
                    directory = self.repo / root / section
                    if directory.is_dir():
                        for path in directory.rglob("*.y*ml"):
                            self._task_sources(_load_yaml(path), PurePosixPath(path.relative_to(self.repo)).parent,
                                               play.sources, set(), play.roles)

    def _task_sources(self, value, parent: PurePosixPath, sources: set[str], seen: set[str],
                      roles: set[str] | None = None):
        """Static task/variable dependencies; unknown dynamic paths forbid ownership exclusion."""
        if roles is not None:
            roles.update(_roles_in_tasks(value))
        if isinstance(value, list):
            for item in value:
                self._task_sources(item, parent, sources, seen, roles)
        elif isinstance(value, dict):
            for key, item in value.items():
                module = str(key).rsplit(".", 1)[-1]
                if module in ("include_role", "import_role") and "{{" in str(item):
                    self.uncertain_sources = True
                if module in ("action", "local_action"):
                    # These alternate task syntaxes can load files or roles without a module
                    # key. Do not claim another project's file is exclusively owned.
                    self.uncertain_sources = True
                if module in ("include_vars", "include_tasks", "import_tasks", "template", "copy"):
                    if module == "copy" and isinstance(item, dict) and "src" not in item:
                        self._task_sources(item, parent, sources, seen, roles)
                        continue
                    candidate = item
                    if isinstance(item, dict):
                        candidate = item.get("file", item.get("dir", item.get("src")))
                    if (not isinstance(candidate, str) or "{{" in candidate or "lookup(" in candidate
                            or any(character.isspace() for character in candidate) or "=" in candidate):
                        self.uncertain_sources = True
                        continue
                    # Several Ansible search roots may apply, especially inside a role. Include
                    # every matching repository path rather than asserting exclusive ownership.
                    key_path = posixpath.normpath(str(parent / candidate))
                    sources.add(key_path)
                    sources.add(posixpath.normpath(candidate))
                    # Prefix ownership survives deleted or renamed files and whole directories.
                    # copy.src may name a directory even after that directory has been removed.
                    directory_source = (module == "include_vars" and isinstance(item, dict) and "dir" in item
                                        or module == "copy")
                    if directory_source:
                        sources.add(key_path.rstrip("/") + "/")
                        sources.add(posixpath.normpath(candidate).rstrip("/") + "/")
                        if self.roles_dir in parent.parts:
                            index = parent.parts.index(self.roles_dir)
                            role_root = PurePosixPath(*parent.parts[:index + 2])
                            for section in ("", "files", "vars"):
                                sources.add(posixpath.normpath(str(role_root / section / candidate)).rstrip("/") + "/")
                    for path in self.repo.rglob(PurePosixPath(candidate).name):
                        if path.is_file():
                            sources.add(path.relative_to(self.repo).as_posix())
                        elif path.is_dir():
                            sources.add(path.relative_to(self.repo).as_posix().rstrip("/") + "/")
                            sources.update(child.relative_to(self.repo).as_posix()
                                           for child in path.rglob("*") if child.is_file())
                    if module in ("include_tasks", "import_tasks") and key_path not in seen:
                        self._task_sources(_load_yaml(self.repo / key_path), PurePosixPath(key_path).parent,
                                           sources, seen | {key_path}, roles)
                self._task_sources(item, parent, sources, seen, roles)
        elif isinstance(value, str) and "lookup(" in value:
            self.uncertain_sources = True

    def _walk(self, rel: PurePosixPath, ancestors: frozenset[str] = frozenset()):
        key = str(rel)
        if key in ancestors:
            return
        self.playbook_files.add(key)
        data = _load_yaml(self.repo / rel)
        if not isinstance(data, list):
            return
        for play in data:
            if not isinstance(play, dict):
                continue
            imported = next((play[k] for k in IMPORT_PLAYBOOK_KEYS if k in play), None)
            if imported:
                if "{{" in str(imported):
                    self.uncertain_sources = True
                imported_path = posixpath.normpath(str(rel.parent / str(imported)))
                self._walk(PurePosixPath(imported_path), ancestors | {key})
                continue
            roles = {r for r in (_role_name(e) for e in play.get("roles", []) or []) if r}
            if any("{{" in role for role in roles):
                self.uncertain_sources = True
            for k in ("tasks", "pre_tasks", "post_tasks", "handlers"):
                roles |= _roles_in_tasks(play.get(k))
            hosts = play.get("hosts", "all")
            sources = set(ancestors) | {key}
            variables = play.get("vars_files", []) or []
            if isinstance(variables, str):
                variables = [variables]
            if isinstance(variables, list):
                for variable in variables:
                    for candidate in variable if isinstance(variable, list) else [variable]:
                        if isinstance(candidate, str) and "{{" not in candidate:
                            sources.add(posixpath.normpath(str(rel.parent / candidate)))
                        else:
                            self.uncertain_sources = True
            for section in ("tasks", "pre_tasks", "post_tasks", "handlers"):
                self._task_sources(play.get(section), rel.parent, sources, set(), roles)
            self.plays.append(Play(key, _simple_pattern(hosts), roles, _pattern(hosts), sources))

    def _role_deps(self) -> dict[str, set[str]]:
        deps: dict[str, set[str]] = {}
        root = self.repo / self.roles_dir
        if not root.is_dir():
            return deps
        for role in sorted(p for p in root.iterdir() if p.is_dir()):
            names: set[str] = set()
            meta = _load_yaml(role / "meta" / "main.yml")
            if isinstance(meta, dict):
                names |= {r for r in (_role_name(e) for e in meta.get("dependencies", []) or []) if r}
            for tasks_file in sorted((role / "tasks").rglob("*.y*ml")) if (role / "tasks").is_dir() else []:
                names |= _roles_in_tasks(_load_yaml(tasks_file))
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
    playbooks: list[str] | None = None,
) -> Scope:
    """`inert`: changed files known to change no host, with the reason (e.g. a ferry.yaml whose
    only change is display settings, #150); treated like ignored files.
    `playbooks`: all configured project paths; files owned only by another project's import graph
    are inert here. Unknown files still widen conservatively.
    """
    repo = Path(repo)
    graph = RepoGraph(repo, playbook, roles_dir)
    foreign_files: set[str] = set()
    for other in playbooks or []:
        if other != playbook:
            foreign = RepoGraph(repo, other, roles_dir)
            foreign_files.update(foreign.playbook_files)
            for play in foreign.plays:
                foreign_files.update(play.sources)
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
            users = graph.roles_using(role)
            scope.roles.update(users)
            plays = [p for p in graph.plays if p.roles & users]
            if graph.uncertain_sources:
                everything("role dependencies are dynamic or use alternate task syntax", f)
                continue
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
            everything("top-level playbook", f)
            continue
        owners = [p for p in graph.plays if f in p.sources or any(
            source.endswith("/") and f.startswith(source) for source in p.sources)]
        if f in graph.playbook_files or owners:
            for p in owners:
                if p.hosts is None or "all" in p.hosts:
                    everything(f"playbook {f} {p.targets}", f, p)
                else:
                    scope.patterns.update(p.hosts)
                    scope.reasons.append((f, f"playbook -> {', '.join(p.hosts)}"))
            continue
        if (f in foreign_files or any(source.endswith("/") and f.startswith(source) for source in foreign_files)) and not graph.uncertain_sources:
            scope.reasons.append((f, "file belongs only to another playbook"))
            continue
        everything("not a known host/group/role file", f)

    if scope.everything:
        if narrowable and complex_play:
            scope.narrow = sorted(play_patterns | scope.patterns)
        scope.patterns.clear()
    return scope
