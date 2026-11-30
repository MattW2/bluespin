#!/usr/bin/env python3
"""Compatibility wrapper: use ``python -m fleet deploy beszel`` instead."""

from fleet.deploy.beszel import main

if __name__ == "__main__":
    raise SystemExit(main())
