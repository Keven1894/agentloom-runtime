"""The release scanner: a sample address does not hide a real one on the same line."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/oss_release/scan_internal_info.py"


def test_only_reserved_example_addresses_pass(tmp_path):
    spec = importlib.util.spec_from_file_location("scan_internal_info", SCRIPT)
    scan = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = scan
    spec.loader.exec_module(scan)
    at = "@"  # an address spelled out here would be a finding itself
    real = f"someone{at}corp-mail.test"
    lines = {
        "ana@example.com, ben@mail.example.org.": False,
        f"ana@example.com and {real}": True,
        f"ana{at}example.com.corp-mail.test": True,
        f"ana{at}notexample.com": True,
        f"ana{at}example.company": True,
    }
    page = tmp_path / "page.md"
    page.write_text("\n".join(lines))
    allowed = scan.load_allowlist(SCRIPT.with_name("allowlist.txt"))
    found = {f.line for f in scan.scan_file(page, scan.Ruleset.build(None), allowed, tmp_path) if not f.allowlisted}
    assert found == {n for n, bad in enumerate(lines.values(), start=1) if bad}
