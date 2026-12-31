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

    @property
    def targets(self) -> str:
        return "targets all" if self.pattern == "all" else f"targets {self.pattern}"


class RepoGraph:
    def __init__(self, repo: Path, playbook: str, roles_dir: str = "roles"):
        self.repo = repo
        self.roles_dir = roles_dir
        self.plays: list[Play] = []
        self.playbook_files: set[str] = set()
        self.imports_resolved = True
        self._walk(PurePosixPath(playbook))
        self.role_deps = self._role_deps()

    def _walk(self, rel: PurePosixPath):
        key = posixpath.normpath(str(rel))
        path = self.repo / key
        if ("{{" in key or "{%" in key or not path.is_file()
                or not path.resolve().is_relative_to(self.repo.resolve())
                or path.resolve() != self.repo.resolve() / key):
            self.imports_resolved = False
        if key in self.playbook_files:
            return
        self.playbook_files.add(key)
        rel = PurePosixPath(key)
        data = _load_yaml(path)
        if not isinstance(data, list) or not data:
            self.imports_resolved = False
            return
        for play in data:
            if not isinstance(play, dict):
                continue
            imported = next((play[k] for k in IMPORT_PLAYBOOK_KEYS if k in play), None)
            if imported:
                self._walk(PurePosixPath(rel.parent, str(imported)))
                continue
            roles = {r for r in (_role_name(e) for e in play.get("roles", []) or []) if r}
            for k in ("tasks", "pre_tasks", "post_tasks", "handlers"):
                roles |= _roles_in_tasks(play.get(k))
            hosts = play.get("hosts", "all")
            self.plays.append(Play(key, _simple_pattern(hosts), roles, _pattern(hosts)))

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
            for tasks_file in sorted((role / "tasks").glob("*.y*ml")) if (role / "tasks").is_dir() else []:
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


@dataclass
class Reach:
    """A conservative file-to-project answer, independent of a plan or change number."""
    reaches: bool
    reasons: list[tuple[str, str]] = field(default_factory=list)


def _changes_inventory(repo: Path, graph: RepoGraph) -> bool:
    """Recognized static mutation tasks in this graph, not runtime dependency discovery."""
    class AnsibleDataLoader(yaml.SafeLoader):
        pass

    def plain_data(loader, node):
        return getattr(loader, f"construct_{node.id}")(node)

    for tag in ("!vault", "!vault-encrypted", "!unsafe"):
        AnsibleDataLoader.add_constructor(tag, plain_data)
    plays = {(repo / name).resolve() for name in graph.playbook_files}
    pending = list(plays)
    tasks: set[Path] = set()
    roles = {r for play in graph.plays for r in play.roles}
    seen: set[tuple[Path, str]] = set()
    seen_roles: set[str] = set()
    mutations = {prefix + name for prefix in ("", "ansible.builtin.", "ansible.legacy.")
                 for name in ("add_host", "group_by")}
    imports = {"include_tasks", "import_tasks", "ansible.builtin.include_tasks", "ansible.builtin.import_tasks"}
    while pending or roles:
        for role in roles - seen_roles:
            root = repo / graph.roles_dir / role
            if "{{" in role or "{%" in role or not root.is_dir():
                raise ValueError("unresolved role")
            for path in root.rglob("*"):
                if path.suffix in {".yml", ".yaml", ".json"}:
                    pending.append(path)
                    if any(path.is_relative_to(root / directory) for directory in ("tasks", "handlers")):
                        tasks.add(path.resolve())
        new_roles = roles - seen_roles
        seen_roles |= roles
        roles = {dep for role in new_roles for dep in graph.role_deps.get(role, ())} - seen_roles
        if not pending:
            continue
        path = pending.pop().resolve()
        context = "plays" if path in plays else "tasks" if path in tasks else "data"
        # A file read as role data can later be imported as executable tasks.
        visit = (path, context)
        if visit in seen:
            continue
        if not path.is_relative_to(repo.resolve()):
            raise ValueError("task import outside checkout")
        seen.add(visit)
        data = yaml.load(path.read_text(), Loader=AnsibleDataLoader)
        if path.parent.name == "meta" and isinstance(data, dict):
            dependencies = data.get("dependencies", [])
            if not isinstance(dependencies, list):
                raise ValueError("unresolved role dependencies")
            names = {_role_name(entry) for entry in dependencies}
            if any(not isinstance(name, str) for name in names):
                raise ValueError("unresolved role dependency")
            roles.update(names)
        nodes = []
        if path in plays:
            for play in data:
                if isinstance(play, dict):
                    nodes.extend(play.get(key, []) for key in ("tasks", "pre_tasks", "post_tasks", "handlers"))
        elif path in tasks:
            nodes = [data]
        seen_nodes: set[int] = set()
        while nodes:
            node = nodes.pop()
            if isinstance(node, (dict, list)):
                if id(node) in seen_nodes:
                    continue
                seen_nodes.add(id(node))
            if isinstance(node, list):
                nodes.extend(node)
            elif isinstance(node, dict):
                if mutations & node.keys():
                    return True
                for action in (node.get("action"), node.get("local_action")):
                    if isinstance(action, dict):
                        if mutations & action.keys():
                            return True
                        action = action.get("module")
                    words = action.split(None, 1) if isinstance(action, str) else []
                    if words and words[0] in mutations:
                        return True
                for key, value in node.items():
                    if key in ROLE_INCLUDE_KEYS:
                        name = _role_name(value)
                        if not isinstance(name, str):
                            raise ValueError("unresolved role include")
                        roles.add(name)
                    if key in imports:
                        name = value.get("file") if isinstance(value, dict) else value
                        if not isinstance(name, str) or "{{" in name or "{%" in name:
                            raise ValueError("unresolved task import")
                        target = (path.parent / name).resolve()
                        tasks.add(target)
                        pending.append(target)
                    if key in ("block", "rescue", "always"):
                        nodes.append(value)
    return False


def project_reach(repo: str | Path, changed_files: list[str], inventory_path: str,
                  playbook: str, ignore: list[str], runner, roles_dir: str = "roles",
                  inert: dict[str, str] | None = None, playbooks: list[str] | None = None) -> Reach:
    """Whether existing file scope reaches a project's plays, with reasons for the answer.

    Call after policy checks, with the executor-backed runner under serve. Like today's
    limited plans, this does not discover hostvars reads of hosts outside the plays.
    Unknown inventory membership counts as reaching, never as a negative answer.
    """
    from .limits import resolve_hosts

    repo = Path(repo)
    try:
        sc = compute(repo, changed_files, inventory_path, playbook, ignore, roles_dir, inert, playbooks)
        if sc.empty:
            return Reach(False, sc.reasons)
        # Inventory, plugins, configuration, playbooks and roles retain today's reach rules.
        if sc.everything or not (sc.hosts or sc.groups):
            return Reach(True, sc.reasons)
        graph = RepoGraph(repo, playbook, roles_dir)
        if not graph.imports_resolved or not graph.plays:
            return Reach(True, [(playbook, "project play graph is unknown; conservatively reaches project")])
        # A task can create inventory members after resolution. Only this project's
        # imported plays, used roles/dependencies and task imports can do so.
        if _changes_inventory(repo, graph):
            return Reach(True, [(playbook, "runtime inventory mutation may change membership; conservatively reaches project")])
        patterns = sorted({p.pattern for p in graph.plays})
        project_hosts = resolve_hosts(runner, inventory_path, patterns, strict=True)
        # Resolve separately: an unknown group among known ones must not disappear into a union.
        changed_hosts = []
        for pattern in sorted(sc.patterns):
            hosts = resolve_hosts(runner, inventory_path, [pattern], strict=True)
            if not hosts:
                return Reach(True, [(pattern, "host/group membership is unknown; conservatively reaches project")])
            changed_hosts.extend(hosts)
        if not project_hosts:
            return Reach(True, [(playbook, "play host membership is unknown; conservatively reaches project")])
        matched = bool(set(project_hosts) & set(changed_hosts))
        why = ("Ansible resolved changed variables to project play hosts" if matched else
               "Ansible resolved no overlap with project play hosts (external hostvars reads are not tracked)")
        return Reach(matched, [(f, why) for f, reason in sc.reasons if reason != "ignored"])
    except (OSError, UnicodeError, yaml.YAMLError, ValueError, TypeError, RecursionError):
        return Reach(True, [(playbook, "project reach is unknown; conservatively reaches project")])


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
    only change is display settings, #150); treated like ignored files."""
    repo = Path(repo)
    graph = RepoGraph(repo, playbook, roles_dir)
    foreign = {}  # files of the other listed playbooks, only with fully resolved imports
    for other in playbooks or []:
        if not graph.imports_resolved:
            break
        if other != playbook:
            other_graph = RepoGraph(repo, other, roles_dir)
            if not other_graph.imports_resolved:
                foreign.clear()
                break
            for name in other_graph.playbook_files:
                foreign.setdefault(name, other)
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
        if f in graph.playbook_files:
            for p in (p for p in graph.plays if p.file == f):
                if p.hosts is None or "all" in p.hosts:
                    everything(f"playbook {f} {p.targets}", f, p)
                else:
                    scope.patterns.update(p.hosts)
                    scope.reasons.append((f, f"playbook -> {', '.join(p.hosts)}"))
            continue
        if f in foreign:
            scope.reasons.append((f, f"belongs to playbook {foreign[f]}"))
            continue
        everything("not a known host/group/role file", f)

    if scope.everything:
        if narrowable and complex_play:
            scope.narrow = sorted(play_patterns | scope.patterns)
        scope.patterns.clear()
    return scope
