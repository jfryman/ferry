"""Non-secret, allowlisted extra variables for one reviewed plan and its apply."""
import json
import math
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

MAX_BYTES = 4096
NAMED_PROJECT_REQUIRED = "extra_vars: put it on a named project under `playbooks`"
# Snapshot of ansible-core 2.20.12 get_reserved_names(include_private=True), including
# template globals. A dependency-comparison test detects drift; ferry need not import Ansible.
_ANSIBLE_RESERVED_2_20 = frozenset("""
action always any_errors_fatal args async async_val become become_exe become_flags
become_method become_user block changed_when check_mode collections connection cycler
debugger delay delegate_facts delegate_to dict diff environment fact_path failed_when
force_handlers gather_facts gather_timeout handlers hosts ignore_errors ignore_unreachable
joiner lipsum local_action lookup loop loop_control loop_with max_fail_percentage
module_defaults name namespace no_log notify now omit order poll port post_tasks pre_tasks
q query range register remote_user rescue retries roles run_once serial strategy tags tasks
throttle timeout undef until validate_argspec vars vars_files vars_prompt when with_
""".split())
# Additional magic variables and helpers, beyond the dependency's reserved play/task names.
_RESERVED = _ANSIBLE_RESERVED_2_20 | frozenset("""
action_groups environment group_names groups hostvars inventory_dir inventory_file
inventory_hostname inventory_hostname_short omit play_hosts playbook_dir playbook_name
playbook_basename role_name role_names role_path role_uuid role_params role_defaults
role_vars role_attr_flags role_collection_name role_definition role_dep_chain
parent_role_names parent_role_paths vars now q query lookup undef dict list range
""".split())


def validate_names(names):
    if not isinstance(names, list) or len(names) != len(set(str(n) for n in names)):
        raise ValueError("extra_vars must be a list of unique extra variable names")
    for name in names:
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                or name.startswith(("ansible_", "ferry_", "__")) or name in _RESERVED):
            raise ValueError("extra_vars names must be plain identifiers, not Ansible or ferry variables")
    return names


def _data(value, depth=0):
    if depth > 20:
        raise ValueError("extra variables are nested too deeply (maximum 20)")
    if isinstance(value, str):
        if any(marker in value for marker in ("{{", "{%", "{#")) or "#jinja2:" in value.lower():
            raise ValueError("extra variables must contain no template markers or override headers, including in keys")
    elif type(value) is dict:
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("extra variable object keys must be text")
            if key.lower().startswith("__ansible"):
                raise ValueError("extra variable object keys must not use Ansible JSON type tags")
            _data(key, depth + 1)
            _data(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _data(item, depth + 1)
    elif value is not None and type(value) not in (bool, int, float):
        raise ValueError("extra variables must be JSON data")
    elif type(value) is float and not math.isfinite(value):
        raise ValueError("extra variables must contain only finite numbers")


def validate(value, allowed=None):
    if value is None:
        return None
    if not isinstance(value, dict) or not value:
        raise ValueError("extra variables must be a nonempty JSON object")
    validate_names(list(value))
    _data(value)
    if len(json.dumps(value, ensure_ascii=True).encode()) > MAX_BYTES:
        raise ValueError("extra variables exceed the 4096-byte limit")
    if allowed is not None and set(value) - set(allowed):
        raise ValueError("extra variable name is not allowed by this project's default-branch extra_vars list")
    return value


def _pairs(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("the same extra variable name was supplied twice")
        result[name] = value
    return result


def parse(values):
    """Each already-unquoted value is NAME=TEXT or a JSON object; no shell interpretation."""
    if values is None:
        return None
    if not values or sum(len(v.encode()) for v in values) > MAX_BYTES:
        raise ValueError("extra variables exceed the 4096-byte limit or are empty")
    pairs = []
    for value in values:
        if value.startswith("{"):
            try:
                item = json.loads(value, object_pairs_hook=_pairs,
                                  parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON number")))
            except (ValueError, RecursionError) as exc:
                raise ValueError("extra variables need an unambiguous JSON object with unique names") from exc
            if not isinstance(item, dict):
                raise ValueError("extra variables need a JSON object")
            pairs.extend(item.items())
        else:
            name, sep, text = value.partition("=")
            if not sep:
                raise ValueError("extra variables need NAME=TEXT or a JSON object; no @file")
            pairs.append((name, text))
    return validate(_pairs(pairs))


def config_digest(digest, value):
    # 0.23.0 ignores unknown plan keys and v. Its existing config gate must refuse these plans.
    return digest + ":extra-vars-v1" if value is not None else digest


def identity(value):
    """JSON types matter: Python dictionary equality conflates false and zero."""
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)


@contextmanager
def data_file(value):
    """Only the filename reaches argv; the existing executor transports this file privately."""
    if value is None:
        yield None
        return
    validate(value)
    with TemporaryDirectory(prefix="ferry-extra-vars-") as directory:
        path = Path(directory) / "extra-vars.json"
        path.write_text(json.dumps(value, ensure_ascii=True))
        path.chmod(0o600)
        yield str(path)


def typed(value):
    """Stable JSON plus explicit top-level types for comments and authenticated pages."""
    names = {str: "text", bool: "boolean", int: "number", float: "number", list: "array", dict: "object", type(None): "null"}
    return "\n".join(f"{name} ({names[type(item)]}): {json.dumps(item, ensure_ascii=True, sort_keys=True)}"
                     for name, item in sorted(value.items()))
