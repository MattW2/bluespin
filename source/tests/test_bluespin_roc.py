"""Local unit tests for BlueSpin ROC Source Pi (runnable on Windows/Linux)."""

from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import time
from pathlib import Path

import aiohttp
import pytest

from bluespin_pi import roc_transport
from bluespin_pi.app import BlueSpinApp
from bluespin_pi.bluetooth_manager import BluetoothManager, parse_avrcp_volume
from bluespin_pi.config import (
    LATENCY_PRESETS,
    AppStatus,
    BlueSpinConfig,
    interface_for_target,
    parse_wireless_level,
)
from bluespin_pi.level_monitor import compute_rms_percent
from bluespin_pi.roc_transport import (
    CHANNEL_POSITIONS,
    ROC_SINK_NAME,
    RocTransportManager,
    render_roc_sink_conf,
)

BLUEZ_NODE = "bluez_input.AA_BB_CC_DD_EE_FF"


@pytest.fixture(autouse=True)
def _clean_bluespin_env(monkeypatch) -> None:
    """Start every test from a clean BLUESPIN_* environment."""
    for key in [k for k in os.environ if k.startswith("BLUESPIN_")]:
        monkeypatch.delenv(key, raising=False)


def test_config_zone_presets_and_persistence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUESPIN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BLUESPIN_TARGET_ZONE", "deck")
    monkeypatch.setenv("BLUESPIN_ALLOW_CONNECT", "false")
    cfg = BlueSpinConfig.from_env()
    assert cfg.target_zone == "deck"
    assert cfg.roc_source_port == 10011
    assert cfg.roc_repair_port == 10012
    assert cfg.roc_control_port == 10013
    assert cfg.allow_device_connect is False

    cfg.apply_zone_preset("kitchen")
    cfg.latency_preset = "low"
    cfg.fec_mode = "disable"
    cfg.save_persisted_settings()
    assert not (tmp_path / "settings.json.tmp").exists()

    monkeypatch.setenv("BLUESPIN_TARGET_ZONE", "deck")
    monkeypatch.delenv("BLUESPIN_ALLOW_CONNECT")
    reloaded = BlueSpinConfig.from_env()
    assert reloaded.target_zone == "kitchen"
    assert reloaded.roc_source_port == 10001
    assert reloaded.latency_preset == "low"
    assert reloaded.fec_mode == "disable"
    assert reloaded.allow_device_connect is False


def test_device_id_is_stable_across_restarts(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUESPIN_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("BLUESPIN_DEVICE_ID", raising=False)
    first = BlueSpinConfig.from_env().ensure_device_id()
    second = BlueSpinConfig.from_env().ensure_device_id()
    assert first and first == second

    monkeypatch.setenv("BLUESPIN_DEVICE_ID", "explicit-id")
    assert BlueSpinConfig.from_env().device_id == "explicit-id"


def test_from_env_survives_bad_values(monkeypatch) -> None:
    """Bad env values must be logged and defaulted, not raise at service start."""
    monkeypatch.setenv("BLUESPIN_WEB_PORT", "not-a-port")
    monkeypatch.setenv("BLUESPIN_PAIRING_WINDOW_S", "120s")
    monkeypatch.setenv("BLUESPIN_LATENCY_PRESET", "nope")
    monkeypatch.setenv("BLUESPIN_FEC_MODE", "ldpc")
    monkeypatch.setenv("BLUESPIN_ALLOW_CONNECT", "maybe")
    cfg = BlueSpinConfig.from_env()
    assert cfg.web_port == 8080
    assert cfg.pairing_window_s == 120
    assert cfg.latency_preset == "auto"
    assert cfg.fec_mode == "auto"
    assert cfg.allow_device_connect is True


def test_load_persisted_settings_rejects_bad_ports(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUESPIN_DATA_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        '{"target_zone": "custom", "roc_source_port": "abc", "roc_repair_port": 99999}',
        encoding="utf-8",
    )
    cfg = BlueSpinConfig.from_env()
    assert cfg.target_zone == "custom"
    assert cfg.roc_source_port == 10001  # kept at default, bad value ignored
    assert cfg.roc_repair_port == 10002  # out of range, kept


def test_interface_for_target_prefers_most_specific_route() -> None:
    routes = [
        ("eth0", "0.0.0.0", "0.0.0.0", 100),          # default route
        ("wlan0", "192.168.1.0", "255.255.255.0", 200),  # on-link LAN
    ]
    assert interface_for_target(routes, "192.168.1.17") == "wlan0"
    assert interface_for_target(routes, "8.8.8.8") == "eth0"
    assert interface_for_target([], "8.8.8.8") is None
    assert interface_for_target(routes, "not-an-ip") is None


def test_auto_roc_params_ethernet_vs_wifi(monkeypatch) -> None:
    cfg = BlueSpinConfig(latency_preset="auto", fec_mode="auto")
    monkeypatch.setattr("bluespin_pi.config.wifi_signal_dbm", lambda _iface: None)

    monkeypatch.setattr(
        "bluespin_pi.config.detect_outbound_interface",
        lambda _host: ("eth0", False),
    )
    lat, fec, iface, is_wifi = cfg.resolve_roc_params()
    assert (lat, fec, iface, is_wifi) == (20, "disable", "eth0", False)

    monkeypatch.setattr(
        "bluespin_pi.config.detect_outbound_interface",
        lambda _host: ("wlan0", True),
    )
    lat, fec, iface, is_wifi = cfg.resolve_roc_params()
    assert (lat, fec, iface, is_wifi) == (100, "rs8m", "wlan0", True)


def test_auto_latency_adds_buffer_on_weak_wifi(monkeypatch) -> None:
    """Measured: -70 dBm produced 152 ms RTT spikes, over a 100 ms buffer."""
    cfg = BlueSpinConfig(latency_preset="auto", fec_mode="auto")
    monkeypatch.setattr(
        "bluespin_pi.config.detect_outbound_interface",
        lambda _host: ("wlan0", True),
    )

    monkeypatch.setattr("bluespin_pi.config.wifi_signal_dbm", lambda _iface: -71)
    assert cfg.resolve_roc_params()[0] == 200

    monkeypatch.setattr("bluespin_pi.config.wifi_signal_dbm", lambda _iface: -50)
    assert cfg.resolve_roc_params()[0] == 100

    monkeypatch.setattr("bluespin_pi.config.wifi_signal_dbm", lambda _iface: None)
    assert cfg.resolve_roc_params()[0] == 100


def test_robust_preset_is_available_and_explicit() -> None:
    cfg = BlueSpinConfig(latency_preset="robust", fec_mode="auto")
    assert cfg.resolve_roc_params()[0] == 200
    assert "robust" in LATENCY_PRESETS


def test_parse_wireless_level() -> None:
    sample = (
        "Inter-| sta-|   Quality        |   Discarded packets\n"
        " face | tus | link level noise |  nwid  crypt   frag  retry\n"
        " wlan0: 0000   39.  -71.  -256        0      0      0      2\n"
        " wlan1: 0000   10.  -256. -256        0      0      0      0\n"
    )
    assert parse_wireless_level(sample, "wlan0") == -71
    assert parse_wireless_level(sample, "wlan1") is None   # unknown marker
    assert parse_wireless_level(sample, "eth0") is None
    assert parse_wireless_level("", "wlan0") is None


def test_select_adapter_prefers_usb_and_honours_override() -> None:
    from bluespin_pi.bluetooth_manager import select_adapter

    controllers = {"hci0": "uart", "hci1": "usb"}
    assert select_adapter(controllers) == "hci1"
    assert select_adapter(controllers, "hci0") == "hci0"
    assert select_adapter(controllers, "/org/bluez/hci1") == "hci1"
    assert select_adapter({"hci0": "uart"}) == "hci0"
    assert select_adapter({}) is None
    # A bogus override must not break startup.
    assert select_adapter(controllers, "hci9") == "hci1"


def test_avrcp_volume_variants() -> None:
    assert parse_avrcp_volume(0.0) == 0
    assert parse_avrcp_volume(0.5) == 50
    assert parse_avrcp_volume(1.0) == 100
    assert parse_avrcp_volume(0) == 0
    assert parse_avrcp_volume(64) == 50
    assert parse_avrcp_volume(127) == 100


def test_render_roc_sink_conf() -> None:
    conf = render_roc_sink_conf(
        receiver_host="192.168.1.17",
        source_port=10001,
        repair_port=10002,
        control_port=10003,
        fec_code="rs8m",
        zone_label="Kitchen Media",
    )
    assert "libpipewire-module-roc-sink" in conf
    assert 'remote.ip = "192.168.1.17"' in conf
    assert "remote.source.port = 10001" in conf
    assert 'fec.code = "rs8m"' in conf
    assert "Kitchen Media" in conf
    assert "audio.rate = 48000" in conf
    # The jitter buffer belongs to the receiver (sess.latency.target). A local
    # node.latency would add the same delay twice.
    assert "node.latency" not in conf

    tight = render_roc_sink_conf(
        receiver_host="10.0.0.2",
        source_port=10011,
        repair_port=10012,
        control_port=10013,
        fec_code="disable",
        zone_label="Deck Media",
    )
    assert 'fec.code = "disable"' in tight
    assert "node.latency" not in tight


def test_compute_rms_percent() -> None:
    assert compute_rms_percent(b"") == 0.0
    assert compute_rms_percent(b"\x00" * 160) == 0.0
    loud = struct.pack("<4h", 16000, -16000, 16000, -16000)
    assert compute_rms_percent(loud) > 50.0
    # A real A2DP feed is often ~-70 dBFS; the meter must still move.
    quiet = struct.pack("<4h", 13, -13, 13, -13)
    assert 20.0 < compute_rms_percent(quiet) < 40.0


def test_pairing_timer_expiry_reverts_scan_mode() -> None:
    """Regression test: expired pairing timer must not cancel itself before reverting scan mode."""
    cfg = BlueSpinConfig(pairing_window_s=1)
    st = AppStatus()
    bt = BluetoothManager(cfg, st)
    calls: list[tuple[bool, bool]] = []

    async def fake_scan_mode(*, discoverable: bool, pairable: bool) -> None:
        calls.append((discoverable, pairable))

    bt._set_scan_mode = fake_scan_mode  # type: ignore[method-assign]

    async def _exercise() -> None:
        await bt.start_pairing(duration_s=0.1)
        assert st.bt_pairing_open is True
        assert calls[-1] == (True, True)
        await asyncio.sleep(0.25)
        assert st.bt_pairing_open is False
        assert st.bt_pairing_remaining_s == 0
        assert calls[-1] == (False, False)

    asyncio.run(_exercise())


def test_app_web_api_and_zone_switch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    cfg = BlueSpinConfig(
        friendly_name="Test BlueSpin",
        web_port=0,
        data_dir=tmp_path,
        receiver_host="127.0.0.1",
        receiver_web_port=1,  # fast-fail sync in unit test
        target_zone="kitchen",
    )
    app = BlueSpinApp(cfg)

    async def _exercise() -> None:
        await app.start()
        assert app.level_monitor._running is True, "level monitor must be started by app.start()"
        base = f"http://127.0.0.1:{app.web.bound_port}"
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/api/status") as r:
                assert r.status == 200
                data = await r.json()
                assert data["roc_target_zone"] == "kitchen"
                assert data["roc_source_port"] == 10001
                # Identity/discovery fields used by the Home Assistant integration
                assert data["device_id"]
                assert data["hostname"]
                assert data["model"] == "ROC Source"
                assert data["api_version"] == 1
                assert sorted(data["zone_options"]) == ["deck", "kitchen"]
                assert "auto" in data["latency_options"]
                assert "robust" in data["latency_options"]
                assert "auto" in data["fec_options"]
                assert data["bt_adapter"].startswith("hci")
                assert "net_ssid" in data and "net_band" in data

            async with session.post(f"{base}/api/bt/pair/start", json={"duration_s": 30}) as r:
                assert r.status == 200
                assert app.status.bt_pairing_open is True

            async with session.post(f"{base}/api/bt/pair/stop", json={}) as r:
                assert r.status == 200
                assert app.status.bt_pairing_open is False

            async with session.post(
                f"{base}/api/roc/settings",
                json={"target_zone": "deck", "latency_preset": "low", "fec_mode": "disable"},
            ) as r:
                assert r.status == 200
                body = await r.json()
                assert body["status"]["roc_target_zone"] == "deck"
                assert body["status"]["roc_source_port"] == 10011
                assert body["status"]["roc_effective_latency_ms"] == 20
                assert body["status"]["roc_fec_code"] == "disable"

            async with session.post(f"{base}/api/roc/restart", json={}) as r:
                assert r.status == 200
                assert (await r.json())["ok"] is True
        await app.stop()

    asyncio.run(_exercise())


def test_web_api_validation_errors(tmp_path: Path, monkeypatch) -> None:
    """Bad payloads must return 400 with a message, not 500 or a silent partial save."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    cfg = BlueSpinConfig(
        friendly_name="Validation BlueSpin",
        web_port=0,
        data_dir=tmp_path,
        receiver_host="127.0.0.1",
        receiver_web_port=1,
    )
    app = BlueSpinApp(cfg)

    async def _exercise() -> None:
        await app.start()
        base = f"http://127.0.0.1:{app.web.bound_port}"
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{base}/api/roc/settings", json={"target_zone": "bedroom"}) as r:
                assert r.status == 400
                assert "bedroom" in (await r.json())["error"]

            async with session.post(
                f"{base}/api/roc/settings",
                json={"target_zone": "custom", "roc_source_port": 0},
            ) as r:
                assert r.status == 400

            async with session.post(
                f"{base}/api/roc/settings",
                json={"latency_preset": "ultra", "fec_mode": "ldpc"},
            ) as r:
                assert r.status == 400

            async with session.post(
                f"{base}/api/roc/settings",
                data="{not json",
                headers={"Content-Type": "application/json"},
            ) as r:
                assert r.status == 400

            async with session.post(f"{base}/api/bt/pair/start", json={"duration_s": 0}) as r:
                assert r.status == 400
                assert app.status.bt_pairing_open is False

            async with session.post(f"{base}/api/bt/allow_connect", json={"enabled": "sure"}) as r:
                assert r.status == 400

            async with session.post(f"{base}/api/bt/allow_connect", json={"enabled": False}) as r:
                assert r.status == 200
                assert (await r.json())["allow_connect"] is False

            async with session.get(f"{base}/api/logs?lines=5") as r:
                assert r.status == 200
                body = await r.json()
                assert "lines" in body

            async with session.get(f"{base}/api/status") as r:
                body = await r.json()
                assert body["bt_allow_connect"] is False
                assert "version" in body

            # A rejected request must not change anything that was already parsed.
            before = (cfg.receiver_host, cfg.target_zone, cfg.roc_source_port)
            async with session.post(
                f"{base}/api/roc/settings",
                json={"receiver_host": "10.0.0.9", "target_zone": "attic"},
            ) as r:
                assert r.status == 400
            assert (cfg.receiver_host, cfg.target_zone, cfg.roc_source_port) == before
        await app.stop()

    asyncio.run(_exercise())


def test_dashboard_template_is_packaged() -> None:
    """The extracted HTML template must ship inside the package."""
    from bluespin_pi.web_ui import _load_template

    page = _load_template()
    assert "ROC Network Audio Target" in page
    assert "__TITLE__" in page  # still a template placeholder
    assert "apiPost('/api/bt/forget'" in page


def _pw_objects(with_existing_link: bool) -> list[dict]:
    """pw-dump fragment with Ports listed before their owning Node."""
    objects = [
        {"type": "PipeWire:Interface:Port", "id": 96,
         "info": {"props": {"node.id": 95, "port.direction": "in", "audio.channel": "FL",
                            "port.name": "send_FL"}}},
        {"type": "PipeWire:Interface:Port", "id": 97,
         "info": {"props": {"node.id": 95, "port.direction": "in", "audio.channel": "FR",
                            "port.name": "send_FR"}}},
        {"type": "PipeWire:Interface:Node", "id": 95,
         "info": {"props": {"node.name": ROC_SINK_NAME}}},
        {"type": "PipeWire:Interface:Node", "id": 120,
         "info": {"props": {"node.name": BLUEZ_NODE, "api.bluez5.codec": "sbc"}}},
    ]
    if with_existing_link:
        objects.append({"type": "PipeWire:Interface:Link", "id": 130,
                        "info": {"output-node-id": 120, "input-node-id": 95}})
    return objects


@pytest.mark.parametrize(("with_existing_link", "expect_link_cmds"), [(False, True), (True, False)])
def test_reconcile_links_is_order_independent(
    monkeypatch, with_existing_link: bool, expect_link_cmds: bool
) -> None:
    """Ports that appear before their Node must not break detection or linking."""
    cfg = BlueSpinConfig(data_dir=Path("."))
    status = AppStatus()
    status.bt_connected = True
    roc = RocTransportManager(cfg, status)

    calls: list[tuple[str, ...]] = []

    async def fake_dump() -> list[dict]:
        return _pw_objects(with_existing_link)

    async def fake_run(*args: str, **kwargs) -> tuple[int, str, str]:
        calls.append(tuple(args))
        return (0, "", "")

    monkeypatch.setattr(roc, "_dump_pipewire", fake_dump)
    monkeypatch.setattr(roc_transport, "_run_cmd", fake_run)
    monkeypatch.setattr(roc_transport.shutil, "which", lambda name: f"/usr/bin/{name}")

    asyncio.run(roc._reconcile_links())

    assert status.roc_sink_ready is True
    assert status.roc_linked is True
    assert status.bt_codec == "SBC"
    link_cmds = [c for c in calls if c and c[0] == "pw-link"]
    assert bool(link_cmds) is expect_link_cmds
    if expect_link_cmds:
        assert (link_cmds[0][1], link_cmds[0][2]) == (
            f"{BLUEZ_NODE}:output_FL",
            f"{ROC_SINK_NAME}:send_FL",
        )


def test_reconcile_links_destroys_stale_duplicate_sink_nodes(monkeypatch) -> None:
    """A leaked roc_sink node would steal the by-name link and mute audio."""
    cfg = BlueSpinConfig(data_dir=Path("."))
    status = AppStatus()
    status.bt_connected = True
    roc = RocTransportManager(cfg, status)

    objects = [
        {"type": "PipeWire:Interface:Node", "id": 36,
         "info": {"props": {"node.name": ROC_SINK_NAME}}},          # stale
        {"type": "PipeWire:Interface:Node", "id": 85,
         "info": {"props": {"node.name": ROC_SINK_NAME}}},          # current
        {"type": "PipeWire:Interface:Node", "id": 120,
         "info": {"props": {"node.name": BLUEZ_NODE, "api.bluez5.codec": "sbc"}}},
        {"type": "PipeWire:Interface:Link", "id": 130,
         "info": {"output-node-id": 120, "input-node-id": 85}},
    ]
    calls: list[tuple[str, ...]] = []

    async def fake_dump() -> list[dict]:
        return objects

    async def fake_run(*args: str, **kwargs) -> tuple[int, str, str]:
        calls.append(tuple(args))
        return (0, "", "")

    monkeypatch.setattr(roc, "_dump_pipewire", fake_dump)
    monkeypatch.setattr(roc_transport, "_run_cmd", fake_run)
    monkeypatch.setattr(roc_transport.shutil, "which", lambda name: f"/usr/bin/{name}")

    asyncio.run(roc._reconcile_links())

    destroys = [c for c in calls if c[:2] == ("pw-cli", "destroy")]
    assert destroys == [("pw-cli", "destroy", "36")]
    # The surviving node is the newest, and the existing link to it is honoured.
    assert [c for c in calls if c[0] == "pw-link"] == []
    assert status.roc_linked is True


def test_watch_loop_restarts_dead_roc_sink(monkeypatch) -> None:
    cfg = BlueSpinConfig(data_dir=Path("."))
    roc = RocTransportManager(cfg, AppStatus())
    monkeypatch.setattr(roc, "_pw_available", lambda: True)

    class DeadProc:
        returncode = 1

    roc._proc = DeadProc()  # type: ignore[assignment]
    assert roc._roc_proc_died() is True

    restarted: list[str] = []

    async def fake_restart(conf_path) -> None:
        restarted.append(str(conf_path))
        roc._proc = None

    monkeypatch.setattr(roc, "_restart_roc_proc", fake_restart)
    monkeypatch.setattr(roc, "_reconcile_links", lambda: asyncio.sleep(0))

    async def _exercise() -> None:
        roc._running = True
        task = asyncio.create_task(roc._watch_loop())
        await asyncio.sleep(0.2)
        roc._running = False
        task.cancel()

    asyncio.run(_exercise())
    assert restarted, "watch loop must restart an exited roc-sink client"


def _live_proc() -> object:
    class LiveProc:
        returncode = None
        pid = 4242

    return LiveProc()


def test_wedged_sink_is_restarted(monkeypatch) -> None:
    """A live but spinning sink never exits, so CPU load is the only signal."""
    cfg = BlueSpinConfig(data_dir=Path("."))
    status = AppStatus()
    status.bt_streaming = True
    roc = RocTransportManager(cfg, status)
    monkeypatch.setattr(roc, "_pw_available", lambda: True)
    roc._proc = _live_proc()  # type: ignore[assignment]

    clock = {"t": 0.0}
    monkeypatch.setattr(roc_transport.time, "monotonic", lambda: clock["t"])

    cpu = {"seconds": 100.0}

    def fake_cpu() -> float:
        cpu["seconds"] += 2.5  # 2.5 s CPU per 5 s wall = 50 % of one core
        return cpu["seconds"]

    monkeypatch.setattr(roc, "_sink_cpu_seconds", fake_cpu)

    restarted: list[int] = []

    async def fake_restart(conf_path) -> None:
        restarted.append(1)
        roc._proc = _live_proc()  # type: ignore[assignment]

    monkeypatch.setattr(roc, "_restart_roc_proc", fake_restart)

    async def _exercise() -> None:
        for _ in range(6):
            clock["t"] += 5.0
            await roc._ensure_roc_proc_running()

    asyncio.run(_exercise())

    assert restarted == [1], "the spinning sink must be restarted exactly once"
    assert "wedged" in roc.status.roc_last_error


def test_healthy_sink_is_not_restarted(monkeypatch) -> None:
    cfg = BlueSpinConfig(data_dir=Path("."))
    status = AppStatus()
    status.bt_streaming = True
    roc = RocTransportManager(cfg, status)
    monkeypatch.setattr(roc, "_pw_available", lambda: True)
    roc._proc = _live_proc()  # type: ignore[assignment]

    clock = {"t": 0.0}
    monkeypatch.setattr(roc_transport.time, "monotonic", lambda: clock["t"])

    cpu = {"seconds": 100.0}

    def fake_cpu() -> float:
        cpu["seconds"] += 0.65  # ~13 % of a core, the measured healthy load
        return cpu["seconds"]

    monkeypatch.setattr(roc, "_sink_cpu_seconds", fake_cpu)

    restarted: list[int] = []

    async def fake_restart(conf_path) -> None:
        restarted.append(1)

    monkeypatch.setattr(roc, "_restart_roc_proc", fake_restart)

    async def _exercise() -> None:
        for _ in range(10):
            clock["t"] += 5.0
            await roc._ensure_roc_proc_running()

    asyncio.run(_exercise())
    assert restarted == []
    assert roc._sink_cpu_strikes == 0


def test_idle_sink_is_not_judged_by_cpu(monkeypatch) -> None:
    """With no stream, a quiet sink may legitimately burn little or no CPU."""
    cfg = BlueSpinConfig(data_dir=Path("."))
    status = AppStatus()
    status.bt_streaming = False
    roc = RocTransportManager(cfg, status)
    monkeypatch.setattr(roc, "_pw_available", lambda: True)
    roc._proc = _live_proc()  # type: ignore[assignment]
    monkeypatch.setattr(roc, "_sink_cpu_seconds", lambda: 999.0)
    assert roc._sink_is_wedged() is False


def test_periodic_sync_rebuilds_the_session_after_receiver_returns(monkeypatch) -> None:
    cfg = BlueSpinConfig(data_dir=Path("."))
    status = AppStatus()
    roc = RocTransportManager(cfg, status)

    async def fake_sync(*, latency_ms: int, fec_code: str) -> bool:
        status.roc_receiver_synced = True
        return True

    restarted: list[int] = []

    async def fake_force() -> None:
        restarted.append(1)

    monkeypatch.setattr(roc, "_sync_receiver", fake_sync)
    monkeypatch.setattr(roc, "force_restart", fake_force)

    status.roc_receiver_synced = False
    asyncio.run(roc.periodic_sync())
    assert restarted == [1], "a receiver that comes back must rebuild the session"
    assert status.roc_receiver_synced is True

    restarted.clear()
    asyncio.run(roc.periodic_sync())
    assert restarted == [], "a healthy receiver must not restart the sink"


@pytest.mark.parametrize(
    ("channels", "expected"),
    [
        (1, "[ MONO ]"),
        (2, "[ FL FR ]"),
        (6, "[ FL FR FC LFE RL RR ]"),
        (8, "[ FL FR FC LFE RL RR SL SR ]"),
        (99, "[ FL FR ]"),  # unsupported counts fall back to stereo, never mismatch
    ],
)
def test_render_roc_sink_conf_channel_layout(channels: int, expected: str) -> None:
    conf = render_roc_sink_conf(
        receiver_host="10.0.0.2",
        source_port=10001,
        repair_port=10002,
        control_port=10003,
        fec_code="disable",
        zone_label="X",
        channels=channels,
    )
    assert expected in conf
    assert f"audio.channels = {2 if channels == 99 else channels}" in conf


def test_channel_position_entries_match_their_channel_counts() -> None:
    for count, positions in CHANNEL_POSITIONS.items():
        assert len(positions) == count, count
        assert len(set(positions)) == count, f"duplicate position in {positions}"


def test_apply_and_reload_is_a_noop_when_nothing_changed(tmp_path, monkeypatch) -> None:
    """An unchanged save must not restart the sink or re-POST the receiver."""
    cfg = BlueSpinConfig(data_dir=tmp_path, receiver_host="127.0.0.1", receiver_web_port=1)
    roc = RocTransportManager(cfg, AppStatus())
    monkeypatch.setattr(roc, "_conf_path", lambda: tmp_path / "roc-sink.conf")
    monkeypatch.setattr(roc, "_pw_available", lambda: True)

    restarts: list[int] = []
    syncs: list[tuple[int, str]] = []

    class LiveProc:
        returncode = None

    async def fake_restart(conf_path) -> None:
        restarts.append(1)
        roc._proc = LiveProc()  # type: ignore[assignment]
        roc.status.roc_last_error = ""

    async def fake_sync(*, latency_ms: int, fec_code: str) -> bool:
        syncs.append((latency_ms, fec_code))
        return True

    monkeypatch.setattr(roc, "_restart_roc_proc", fake_restart)
    monkeypatch.setattr(roc, "_sync_receiver", fake_sync)

    asyncio.run(roc.apply_and_reload())
    assert restarts == [1], "first apply must start the sink"
    assert syncs, "first apply must push the receiver config"

    asyncio.run(roc.apply_and_reload())
    assert restarts == [1], "second identical apply must not restart audio"
    assert len(syncs) == 1, "second identical apply must not re-POST"

    cfg.receiver_host = "10.0.0.9"
    asyncio.run(roc.apply_and_reload())
    assert len(restarts) == 2 and len(syncs) == 2


def test_restart_backoff_after_repeated_crashes(monkeypatch) -> None:
    roc = RocTransportManager(BlueSpinConfig(data_dir=Path(".")), AppStatus())
    monkeypatch.setattr(roc, "_pw_available", lambda: True)

    class DeadProc:
        returncode = 1

    attempted: list[int] = []

    async def fake_restart(conf_path) -> None:
        attempted.append(1)
        roc._proc = DeadProc()  # stays dead -> counts as a failed restart

    monkeypatch.setattr(roc, "_restart_roc_proc", fake_restart)
    roc._proc = DeadProc()

    for _ in range(5):
        roc._next_restart_at = 0.0
        asyncio.run(roc._ensure_roc_proc_running())

    assert roc._restart_failures == 5
    assert "exited 5 times" in roc.status.roc_last_error
    # While backing off, the watchdog must not keep spawning processes.
    before = len(attempted)
    roc._next_restart_at = time.monotonic() + 300
    asyncio.run(roc._ensure_roc_proc_running())
    assert len(attempted) == before


def test_stderr_tail_is_bounded() -> None:
    roc = RocTransportManager(BlueSpinConfig(data_dir=Path(".")), AppStatus())
    for i in range(200):
        roc._stderr_lines.append(f"line {i}")
    assert len(roc._stderr_lines) == roc._stderr_lines.maxlen
    assert roc._stderr_tail(3) == "line 197 | line 198 | line 199"


def test_persisted_allow_connect_rejects_garbage(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUESPIN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BLUESPIN_ALLOW_CONNECT", "false")
    (tmp_path / "settings.json").write_text(
        json.dumps({"allow_device_connect": "definitely"}), encoding="utf-8"
    )
    assert BlueSpinConfig.from_env().allow_device_connect is False

    (tmp_path / "settings.json").write_text(
        json.dumps({"allow_device_connect": "false"}), encoding="utf-8"
    )
    assert BlueSpinConfig.from_env().allow_device_connect is False

    (tmp_path / "settings.json").write_text(
        json.dumps({"allow_device_connect": True}), encoding="utf-8"
    )
    assert BlueSpinConfig.from_env().allow_device_connect is True


def test_run_cmd_kills_a_hung_child() -> None:
    """A timed-out helper must not stay running on the Pi."""
    started = time.monotonic()
    rc, out, err = asyncio.run(
        roc_transport._run_cmd(
            sys.executable, "-c", "import time; time.sleep(30)", timeout=0.3
        )
    )
    assert rc != 0
    assert "failed" in err
    assert time.monotonic() - started < 10


