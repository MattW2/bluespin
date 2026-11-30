"""Checks for the receiver payload tree and the dashboard template loader."""

from __future__ import annotations

import dashboard_server as ds

from fleet.deploy import dashboard, receiver


def test_every_system_file_exists_and_is_nonempty() -> None:
    for relative_path, remote_path, _mode in receiver.SYSTEM_FILES:
        local = receiver.SYSTEM_DIR / relative_path
        assert local.is_file(), f"missing {relative_path} for {remote_path}"
        assert local.stat().st_size > 0, f"empty {relative_path}"


def test_remote_paths_are_unique() -> None:
    remotes = [remote for _local, remote, _mode in receiver.SYSTEM_FILES]
    assert len(remotes) == len(set(remotes))


def test_sendspin_init_renders_the_binary_path() -> None:
    text = receiver.read_system_file("init.d/sendspin")
    assert receiver.SENDSPIN_PATH_TOKEN in text
    rendered = receiver.render_system_file(
        text, {"SENDSPIN_PATH": "/usr/bin/sendspin"}
    )
    assert "@@" not in rendered
    assert 'command="/usr/bin/sendspin"' in rendered


def test_rendering_refuses_unresolved_tokens() -> None:
    try:
        receiver.render_system_file("command=@@MISSING@@", {})
    except Exception as exc:  # PiError, kept loose so the test needs no SSH import order
        assert "placeholder" in str(exc).lower()
    else:
        raise AssertionError("unresolved placeholder was accepted")


def test_upload_covers_every_payload_without_tokens(monkeypatch) -> None:
    calls = []

    def fake_upload(client, content, remote_path, *, mode=0o644, label=""):
        calls.append((remote_path, mode, content))

    monkeypatch.setattr(receiver.pc, "upload_text", fake_upload)
    receiver.upload_system_files(None, "/usr/bin/sendspin")

    assert [path for path, _mode, _text in calls] == [
        remote for _local, remote, _mode in receiver.SYSTEM_FILES
    ]
    assert all("@@" not in text for _path, _mode, text in calls)
    modes = {path: mode for path, mode, _text in calls}
    assert modes["/usr/bin/configure-roc-receivers"] == 0o755
    assert modes["/etc/init.d/sendspin"] == 0o755


def test_dashboard_payload_files_exist() -> None:
    assert dashboard.LOCAL_DASHBOARD.is_file()
    assert dashboard.LOCAL_TEMPLATE.is_file()
    assert "#!/sbin/openrc-run" in dashboard.read_system_file("init.d/pi-dashboard")
    assert "MAX_KB=2048" in dashboard.read_system_file("crond/cap-audio-logs")


def test_dashboard_page_loads_from_the_repo_template() -> None:
    template = dashboard.LOCAL_TEMPLATE.read_text(encoding="utf-8")
    assert template.lstrip().startswith("<!DOCTYPE html>")
    assert template == ds.HTML_PAGE
