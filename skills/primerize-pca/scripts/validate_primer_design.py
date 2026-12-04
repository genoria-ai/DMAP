#!/usr/bin/env python3
"""Compatibility entrypoint for PCA primer design validation.

The canonical validator is ``validate_primers.py``. This wrapper keeps older
agent plans that call ``validate_primer_design.py`` working.
"""

from __future__ import annotations

from validate_primers import main


if __name__ == "__main__":
    main()
