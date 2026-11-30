"""Host-side fleet tooling for the BlueSpin Raspberry Pi stack.

Entry point: ``python -m fleet`` (see ``__main__.py``). The root-level
``doctor.py`` and ``deploy_*.py`` files are thin compatibility wrappers.

Layout:
    fleet.pi            SSH/SFTP, secrets, host-key pinning, dry-run
    fleet.doctor        diagnostics and guarded maintenance
    fleet.deploy.*      provisioning drivers (receiver, dashboard, source, beszel)
"""

from __future__ import annotations

__all__ = ["pi", "doctor"]
