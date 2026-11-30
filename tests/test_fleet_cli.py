"""Smoke tests for the fleet CLI and its repository-root paths."""

from __future__ import annotations

import sys
from pathlib import Path

from fleet import __main__ as cli
from fleet import doctor, pi
from fleet.deploy import source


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


def test_source_deploy_accepts_an_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / "secrets.rasp-04.env"
    args = source.build_parser().parse_args(
        ["--env-file", str(env_file), "--check-only"]
    )
    assert args.env_file == env_file
    assert args.check_only is True


def test_doctor_accepts_env_file_before_or_after_the_subcommand(tmp_path: Path) -> None:
    env_file = tmp_path / "secrets.rasp-04.env"
    before = doctor.build_parser().parse_args(
        ["--env-file", str(env_file), "source-status"]
    )
    after = doctor.build_parser().parse_args(
        ["source-status", "--env-file", str(env_file)]
    )
    assert before.env_file == env_file
    assert after.env_file == env_file
    assert doctor.build_parser().parse_args(["status"]).env_file is None


def test_source_config_can_read_a_named_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / "secrets.rasp-04.env"
    env_file.write_text(
        "PI_HOST=rasp-04.local\nPI_USER=admin\nPI_PASSWORD=test\n"
        "BLUESPIN_NAME=BlueSpin Deck\nBLUESPIN_TARGET_ZONE=deck\n",
        encoding="utf-8",
    )
    cfg = pi.source_config(env_file)
    assert cfg["host"] == "rasp-04.local"
    assert cfg["user"] == "admin"
    assert cfg["bluespin_env"]["BLUESPIN_NAME"] == "BlueSpin Deck"
    assert cfg["bluespin_env"]["BLUESPIN_TARGET_ZONE"] == "deck"


def test_source_main_passes_env_file_to_the_config(monkeypatch, tmp_path: Path) -> None:
    env_file = tmp_path / "secrets.rasp-04.env"
    seen = {}

    def fake_config(path):
        seen["path"] = path
        return {
            "role": "source",
            "host": "rasp-04.local",
            "user": "admin",
            "port": 22,
            "password": None,
            "bluespin_env": {},
            "raw": {},
        }

    class FakeClient:
        def close(self):
            pass

    monkeypatch.setattr(source.pc, "source_config", fake_config)
    monkeypatch.setattr(source.pc, "connect", lambda cfg: FakeClient())
    monkeypatch.setattr(source, "report", lambda client, cfg: None)
    monkeypatch.setattr(
        sys, "argv", ["fleet deploy source", "--env-file", str(env_file), "--check-only"]
    )

    assert source.main() == 0
    assert seen["path"] == env_file
