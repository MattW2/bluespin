#!/usr/bin/env python3
"""Compatibility wrapper: use ``python -m fleet doctor`` instead."""

from fleet.doctor import main

if __name__ == "__main__":
    raise SystemExit(main())
