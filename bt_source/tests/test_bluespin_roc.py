"""Local unit tests for BlueSpin ROC Source Pi (runnable on Windows/Linux)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import struct
import sys

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bluespin_pi.app import BlueSpinApp
from bluespin_pi.bluetooth_manager import BluetoothManager, parse_avrcp_volume
from bluespin_pi.config import AppStatus, BlueSpinConfig
from bluespin_pi.level_monitor import compute_rms_percent
from bluespin_pi.roc_transport import render_roc_sink_conf


def test_config_zone_presets_and_persistence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BLUESPIN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BLUESPIN_TARGET_ZONE", "deck")
    monkeypatch.setenv("BLUESPIN_OLED_ENABLED", "false")
    cfg = BlueSpinConfig.from_env()
    assert cfg.target_zone == "deck"
    assert cfg.roc_source_port == 10011
    assert cfg.roc_repair_port == 10012
    assert cfg.roc_control_port == 10013
    assert cfg.oled_enabled is False

    cfg.apply_zone_preset("kitchen")
    cfg.latency_preset = "low"
    cfg.fec_mode = "disable"
    cfg.save_persisted_settings()

    monkeypatch.setenv("BLUESPIN_TARGET_ZONE", "deck")
    reloaded = BlueSpinConfig.from_env()
    assert reloaded.target_zone == "kitchen"
    assert reloaded.roc_source_port == 10001
    assert reloaded.latency_preset == "low"
    assert reloaded.fec_mode == "disable"


def test_auto_roc_params_ethernet_vs_wifi(monkeypatch) -> None:
    cfg = BlueSpinConfig(latency_preset="auto", fec_mode="auto")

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


def test_compute_rms_percent() -> None:
    assert compute_rms_percent(b"") == 0.0
    assert compute_rms_percent(b"\x00" * 160) == 0.0
    loud = struct.pack("<4h", 16000, -16000, 16000, -16000)
    assert compute_rms_percent(loud) > 50.0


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
        oled_enabled=False,
    )
    app = BlueSpinApp(cfg)

    async def _exercise() -> None:
        await app.start()
        base = f"http://127.0.0.1:{app.web.bound_port}"
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/api/status") as r:
                assert r.status == 200
                data = await r.json()
                assert data["roc_target_zone"] == "kitchen"
                assert data["roc_source_port"] == 10001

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
        await app.stop()

    asyncio.run(_exercise())
