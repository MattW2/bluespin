"""Smoke tests for the fleet CLI and its repository-root paths."""

from __future__ import annotations

from pathlib import Path

from fleet import __main__ as cli
from fleet import pi


def test_paths_point_at_repository_root() -> None:
    root = Path(__file__).resolve().parents[1]
    assert root == pi.ROOT_DIR
    assert root / "secrets.json" == pi.SECRETS_JSON
    assert root / "known_hosts" == pi.KNOWN_HOSTS


def test_help_lists_deploy_targets(capsys) -> None:
    assert cli.main(["--help"]) == 0
    output = capsys.readouterr().out.lower()
    assert "deploy targets" in output
    for target in ("receiver", "dashboard", "source", "beszel"):
        assert target in output


def test_unknown_deploy_target_is_an_error(capsys) -> None:
    assert cli.main(["deploy", "nope"]) == 2
    assert "unknown deploy target" in capsys.readouterr().err.lower()
