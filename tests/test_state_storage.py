import os
from pathlib import Path

import pytest

from ferry.state import SQLiteState


@pytest.mark.parametrize("fs", ["nfs", "nfs4", "cifs", "smb3", "ceph", "fuse.sshfs", "ext4", None])
def test_storage_warning_is_advisory(fs, tmp_path, caplog, monkeypatch):
    dev = tmp_path.stat().st_dev

    def mounts(path, **kwargs):
        assert path == Path("/proc/self/mountinfo")
        if not fs:
            raise PermissionError
        return (f"1 0 999:999 / /other rw - nfs server rw\n"
                f"2 0 {os.major(dev)}:{os.minor(dev)} / /data rw - {fs} source rw\n")

    monkeypatch.setattr(Path, "read_text", mounts)
    state = SQLiteState(tmp_path / "new.db")
    assert state.claim()
    state.release_claim()
    assert ("Network drives are unsupported" in caplog.text) == (fs not in ("ext4", None))
