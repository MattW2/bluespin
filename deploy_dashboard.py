#!/usr/bin/env python3
"""Compatibility wrapper: use ``python -m fleet deploy dashboard`` instead."""

from fleet.deploy.dashboard import main

if __name__ == "__main__":
    raise SystemExit(main())
