"""Top-level entry point for PyInstaller standalone build."""

from pathlib import Path
import sys

if not getattr(sys, "frozen", False):
    _ROOT = str(Path(__file__).resolve().parent)
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)

from apex_clipper.app import main

if __name__ == "__main__":
    raise SystemExit(main())
