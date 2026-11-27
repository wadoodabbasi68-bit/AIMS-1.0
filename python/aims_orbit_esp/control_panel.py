"""Compatibility launcher for the main AIMS ORBIT Studio.

The old standalone UDP config panel targeted a receiver that is not part of the
current external runtime. Keep this entry point, but launch the real Studio UI.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys


def main() -> int:
    project_root = Path(__file__).resolve().parents[2]
    studio = project_root / "src" / "aim_assist_studio.py"
    if not studio.is_file():
        print(f"AIMS ORBIT Studio not found: {studio}", file=sys.stderr)
        return 2
    subprocess.Popen([sys.executable, str(studio)], cwd=project_root, close_fds=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
