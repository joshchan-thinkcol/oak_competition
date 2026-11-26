"""Fail early with a clear message if the server is run outside the project venv."""
from __future__ import annotations

import importlib.util
import sys


def ensure(*modules: str, venv: str = ".venv") -> None:
    missing = [m for m in modules if importlib.util.find_spec(m) is None]
    if missing:
        sys.exit(
            f"Missing modules: {', '.join(missing)}. "
            f"Run with {venv}/bin/python, or: {venv}/bin/pip install {' '.join(missing)}"
        )
