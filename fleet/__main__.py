"""Command line entry point: ``python -m fleet <group> ...``.

    python -m fleet doctor status
    python -m fleet doctor source-status
    python -m fleet deploy receiver --dry-run
    python -m fleet deploy dashboard --yes
    python -m fleet deploy source --check-only
    python -m fleet deploy beszel

The old root-level wrappers (``doctor.py``, ``deploy_services.py``, ...) call
the same functions and keep working.
"""

from __future__ import annotations

import sys
from importlib import import_module

DEPLOY_TARGETS = {
    "receiver": "fleet.deploy.receiver",
    "dashboard": "fleet.deploy.dashboard",
    "source": "fleet.deploy.source",
    "beszel": "fleet.deploy.beszel",
}


def _print_help() -> None:
    print(__doc__.strip())
    print("\nDeploy targets:", ", ".join(sorted(DEPLOY_TARGETS)))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        _print_help()
        return 0

    group = args.pop(0)
    if group == "doctor":
        sys.argv = ["fleet doctor", *args]
        return import_module("fleet.doctor").main()

    if group == "deploy":
        if not args or args[0] in ("-h", "--help"):
            print("usage: python -m fleet deploy <target> [options]")
            print("targets:", ", ".join(sorted(DEPLOY_TARGETS)))
            return 0
        target = args.pop(0)
        module_name = DEPLOY_TARGETS.get(target)
        if not module_name:
            print(f"Unknown deploy target: {target}", file=sys.stderr)
            print("targets:", ", ".join(sorted(DEPLOY_TARGETS)), file=sys.stderr)
            return 2
        sys.argv = [f"fleet deploy {target}", *args]
        return import_module(module_name).main()

    print(f"Unknown command group: {group}", file=sys.stderr)
    _print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
