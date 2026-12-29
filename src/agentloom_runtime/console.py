"""What differs between systems when a program of ours is started: the encoding of its pipes, and Python's name."""

from __future__ import annotations

import os
import sys

#: How a person on this system starts Python. On Windows ``python3`` opens the Microsoft Store.
PYTHON = "py -3" if os.name == "nt" else "python3"


def use_utf8(always: bool = False) -> None:
    """Read and write UTF-8 through pipes.

    On Windows a pipe has the encoding of the country (cp1252, cp936), and editors and agents talk to our programs
    through pipes, in UTF-8: a single character outside that encoding ended the program, and what came in was misread.
    A terminal keeps its own encoding, and so does what somebody asked for (``PYTHONIOENCODING``), unless a protocol
    says UTF-8 (``always``). What a terminal cannot show becomes ``?``. Windows calls NUL a terminal as well.
    """
    if os.environ.get("PYTHONIOENCODING") and not always:
        return
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if not hasattr(stream, "reconfigure"):
            continue
        if always or not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
        elif stream is sys.stdout:
            stream.reconfigure(errors="replace")
