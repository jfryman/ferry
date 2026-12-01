"""Trusted host-key pins: never consult the change checkout."""
from pathlib import Path
import shlex

MAX_KNOWN_HOSTS = 256 * 1024


def known_hosts(config, trusted_root):
    """Return validated (path, exact UTF-8 content), or (None, None)."""
    if config.ssh.known_hosts is None:
        return None, None
    root = Path(trusted_root).resolve()
    path = (root / config.ssh.known_hosts).resolve()
    if not path.is_relative_to(root):
        raise ValueError("ssh.known_hosts must remain inside the trusted repository")
    try:
        if not path.is_file() or path.stat().st_size > MAX_KNOWN_HOSTS:
            raise ValueError()
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        if not text.strip():
            raise ValueError()
    except (OSError, ValueError):
        raise ValueError("configured ssh.known_hosts must be a readable, nonempty UTF-8 file (at most 256 KiB)") from None
    return path, text


def host_key_env(path):
    if path is None:
        return {}
    return {"ANSIBLE_HOST_KEY_CHECKING": "True",
            "ANSIBLE_SSH_COMMON_ARGS": "-o UserKnownHostsFile=" + shlex.quote(str(path))
                + " -o GlobalKnownHostsFile=/dev/null -o StrictHostKeyChecking=yes"}
