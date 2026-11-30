#!/usr/bin/env python3
"""Compatibility wrapper: use ``python -m fleet deploy source`` instead."""

from fleet.deploy.source import main

if __name__ == "__main__":
    raise SystemExit(main())
