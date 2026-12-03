"""Tests for the dashboard's uplink description (Wi-Fi SSID/band/signal)."""

from __future__ import annotations

from bluespin_pi.network import (
    band_from_freq,
    collect_link_info,
    parse_nmcli_wifi,
)


def test_band_from_freq() -> None:
    assert band_from_freq(2412) == "2.4 GHz"
    assert band_from_freq(2437) == "2.4 GHz"
    assert band_from_freq(5220) == "5 GHz"
    assert band_from_freq(5745) == "5 GHz"
    assert band_from_freq(5955) == "6 GHz"
    assert band_from_freq(None) == ""
    assert band_from_freq(0) == ""


def test_parse_nmcli_wifi_active_line() -> None:
    sample = (
        ":Neighbour:6:2437 MHz:90:130 Mbit/s\n"
        "*:CatBox:44:5220 MHz:49:270 Mbit/s\n"
    )
    assert parse_nmcli_wifi(sample) == {
        "ssid": "CatBox",
        "channel": 44,
        "freq_mhz": 5220,
        "signal_pct": 49,
        "link_mbps": 270,
    }


def test_parse_nmcli_wifi_escaped_colon_in_ssid() -> None:
    sample = "*:My\\:Network:1:2412 MHz:72:195 Mbit/s\n"
    parsed = parse_nmcli_wifi(sample)
    assert parsed is not None
    assert parsed["ssid"] == "My:Network"


def test_parse_nmcli_wifi_without_active_line() -> None:
    assert parse_nmcli_wifi(":Neighbour:1:2412 MHz:50:54 Mbit/s\n") is None
    assert parse_nmcli_wifi("") is None


def test_collect_wifi_details(monkeypatch) -> None:
    monkeypatch.setattr(
        "bluespin_pi.network._run_nmcli",
        lambda _args: "*:CatBox:44:5220 MHz:49:270 Mbit/s\n",
    )
    monkeypatch.setattr("bluespin_pi.network.wifi_signal_dbm", lambda _iface: -71)

    info = collect_link_info("wlan0", True)
    assert info.kind == "wifi"
    assert info.ssid == "CatBox"
    assert info.band == "5 GHz"
    assert info.channel == 44
    assert info.signal_dbm == -71
    assert info.signal_pct == 49
    assert info.link_mbps == 270


def test_collect_wifi_without_nmcli(monkeypatch) -> None:
    """nmcli missing (or no active line) must not break the status payload."""
    monkeypatch.setattr("bluespin_pi.network._run_nmcli", lambda _args: "")
    monkeypatch.setattr("bluespin_pi.network.wifi_signal_dbm", lambda _iface: -68)

    info = collect_link_info("wlan0", True)
    assert info.kind == "wifi"
    assert info.ssid == ""
    assert info.band == ""
    assert info.signal_dbm == -68


def test_collect_ethernet_speed(monkeypatch) -> None:
    monkeypatch.setattr("bluespin_pi.network._ethernet_speed", lambda _iface: 1000)
    info = collect_link_info("eth0", False)
    assert (info.kind, info.interface, info.speed_mbps) == ("ethernet", "eth0", 1000)
    assert info.ssid == ""


def test_collect_unknown_interface() -> None:
    info = collect_link_info("unknown", True)
    assert info.kind == "unknown"
    assert info.ssid == ""
