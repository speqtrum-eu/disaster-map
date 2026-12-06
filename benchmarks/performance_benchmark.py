#!/usr/bin/env python3
"""Combined benchmark entry point referenced by .github/CONTRIBUTING.md.

Thin wrapper around scripts/benchmark-slam.py and scripts/benchmark-latency.py
so `python benchmarks/performance_benchmark.py` runs both from one place.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def main() -> None:
    sys.argv = ["benchmark-slam.py", "--iterations", "100"]
    runpy.run_path(str(SCRIPTS_DIR / "benchmark-slam.py"), run_name="__main__")

    sys.argv = ["benchmark-latency.py", "--iterations", "20"]
    runpy.run_path(str(SCRIPTS_DIR / "benchmark-latency.py"), run_name="__main__")


if __name__ == "__main__":
    main()
