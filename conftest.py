"""Pytest bootstrap for the src/ layout.

The project is zero-dependency and the documented unittest flow uses
``PYTHONPATH=src``. This conftest makes ``pytest`` work from the repository root
without an editable install as well.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
