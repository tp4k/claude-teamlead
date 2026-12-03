#!/usr/bin/env python3
"""Run CI's lint job as one of the suites, so the suite loop catches it.

The README's check is "every scripts/test_*.py, then ruff check .", and the
second half is easy to skip: a branch went to a PR with E501 errors that only
CI's lint job reported. This suite runs `ruff check .` at the version CI pins.
A different ruff version fails: newer releases select fewer rules by default,
so they can pass code the pinned one rejects. Under CI the lint job owns this
check and the test matrix installs no ruff, so the suite skips there.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    if os.environ.get("CI") and not shutil.which("ruff"):
        print("SKIP  ruff not installed under CI: the lint job runs it")
        return 0
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    pin = re.search(r"pip install ruff==(\S+)", ci)
    if not pin:
        print("FAIL  ci.yml pins no ruff version (`pip install ruff==<v>`)")
        return 1
    if not shutil.which("ruff"):
        print(f"FAIL  ruff not on PATH: pip install ruff=={pin.group(1)}")
        return 1
    version = subprocess.run(["ruff", "--version"], capture_output=True,
                             text=True, check=False).stdout.split()[-1:]
    if version != [pin.group(1)]:
        print(f"FAIL  ruff {' '.join(version) or '?'} is not CI's {pin.group(1)}: "
              f"pip install ruff=={pin.group(1)}")
        return 1
    proc = subprocess.run(["ruff", "check", "."], cwd=ROOT, capture_output=True,
                          text=True, check=False)
    if proc.returncode:
        print(proc.stdout + proc.stderr)
        print("FAIL  ruff check .")
        return 1
    print(f"PASS  ruff {pin.group(1)} check .")
    return 0


if __name__ == "__main__":
    sys.exit(main())
