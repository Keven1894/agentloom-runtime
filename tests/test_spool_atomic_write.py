"""The spool's atomic write must close its temp file before renaming it.

Windows refuses to rename an open file (``PermissionError: [WinError 32]``), and the spool writes on every
``resume`` in remote mode (the observed head), so a client on Windows could not resume. POSIX allows the
rename, so the tests below check the *order* of operations instead of relying on the platform to complain.
"""

from __future__ import annotations

import json
import os

import pytest

from agentloom_runtime.session import remote


def test_the_temp_file_is_closed_before_it_is_renamed(tmp_path, monkeypatch):
    opened, states = [], []
    real_ntf, real_replace = remote.tempfile.NamedTemporaryFile, os.replace

    def tracking(*args, **kwargs):
        handle = real_ntf(*args, **kwargs)
        opened.append(handle)
        return handle

    def checking_replace(src, dst):
        states.append([handle.closed for handle in opened])
        return real_replace(src, dst)

    monkeypatch.setattr(remote.tempfile, "NamedTemporaryFile", tracking)
    monkeypatch.setattr(remote.os, "replace", checking_replace)
    target = tmp_path / "heads" / "x.json"
    remote.Spool(tmp_path)._write(target, {"k": 1, "text": "d\u00e9j\u00e0"})
    assert states == [[True]], "os.replace ran while the temp file was still open"
    assert json.loads(target.read_text(encoding="utf-8")) == {"k": 1, "text": "d\u00e9j\u00e0"}
    assert not list(target.parent.glob(".pending-*"))


def test_a_failed_write_leaves_neither_a_temp_file_nor_a_target(tmp_path):
    target = tmp_path / "heads" / "y.json"
    with pytest.raises(TypeError):
        remote.Spool(tmp_path)._write(target, {"not json": object()})
    assert not target.exists() and not list(target.parent.glob(".pending-*"))


def test_an_existing_file_is_replaced_whole(tmp_path):
    target = tmp_path / "heads" / "z.json"
    spool = remote.Spool(tmp_path)
    spool._write(target, {"v": 1})
    spool._write(target, {"v": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"v": 2}
    assert not list(target.parent.glob(".pending-*"))
