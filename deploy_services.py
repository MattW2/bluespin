#!/usr/bin/env python3
"""Compatibility wrapper: use ``python -m fleet deploy receiver`` instead."""

from fleet.deploy.receiver import main

if __name__ == "__main__":
    raise SystemExit(main())
