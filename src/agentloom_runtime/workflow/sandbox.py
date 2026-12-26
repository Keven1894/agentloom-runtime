"""Run a package's own tests without the keys, without the network, and without this user's files.

macOS uses ``sandbox-exec``; Linux uses ``bwrap``. Where neither is there, nothing runs: the caller reports it, and
the person can run the tests in CI instead.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Sequence


class SandboxUnavailable(RuntimeError):
    """This machine offers no isolation this module knows, so the code was not run."""


def _seatbelt(work: Path, tmp: Path) -> str:
    q = lambda p: '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'  # noqa: E731
    readable = {work, tmp, Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}
    return "\n".join([
        "(version 1)", "(allow default)", "(deny network*)", "(deny file-write*)",
        # Contents and listings of the home folder are closed. Metadata stays readable: an interpreter that lives
        # under the home folder is reached through symbolic links.
        f"(deny file-read-data (subpath {q(Path.home().resolve())}))",
        *(f"(allow file-read-data (subpath {q(p)}))" for p in sorted(readable)),
        *(f"(allow file-write* (subpath {q(p)}))" for p in (work, tmp)),
        '(allow file-write* (literal "/dev/null"))',
    ])


def run_isolated(command: Sequence[str], work: Path | str, *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    """Run ``command`` in ``work``; it can write only there and in a temporary folder of its own."""
    work = Path(work).resolve()
    with tempfile.TemporaryDirectory(prefix="agentloom-sandbox-") as raw:
        tmp = Path(raw).resolve()
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp), "TMPDIR": str(tmp), "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1"}
        if sys.platform == "darwin" and shutil.which("sandbox-exec"):
            full = ["sandbox-exec", "-p", _seatbelt(work, tmp), *command]
        elif sys.platform.startswith("linux") and shutil.which("bwrap"):
            keep = sorted({"/usr", "/bin", "/lib", "/lib64", "/etc", sys.prefix, sys.base_prefix})
            full = ["bwrap", "--unshare-all", "--die-with-parent", "--proc", "/proc", "--dev", "/dev"]
            for path in keep:
                full += ["--ro-bind-try", path, path]
            # The sandbox's root is a throwaway tmpfs. Read-only, so that a write outside the two folders fails, as
            # it does on macOS, and is not lost in silence. The remount does not reach the bind mounts below it.
            full += ["--bind", str(work), str(work), "--bind", str(tmp), str(tmp), "--remount-ro", "/",
                     "--chdir", str(work), *command]
        else:
            raise SandboxUnavailable(f"no sandbox-exec or bwrap on this {sys.platform} machine")
        return subprocess.run(full, cwd=work, env=env, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, start_new_session=os.name == "posix")
