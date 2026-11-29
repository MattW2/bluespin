"""Tests for the receiver-side dashboard server.

Everything that would touch the Pi (OpenRC, amixer, lbu, /proc) is monkeypatched,
so this suite runs on any developer machine.
"""

import json
import threading
from http import HTTPStatus
from http.client import HTTPConnection
from pathlib import Path

import pytest

import dashboard_server as ds


@pytest.fixture
def roc_config(tmp_path, monkeypatch):
    """A writable stand-in for /etc/roc-receivers.json."""
    path = tmp_path / "roc-receivers.json"
    path.write_text(
        json.dumps(
            {
                "kitchen": {
                    "latency_ms": 80,
                    "fec_code": "rs8m",
                    "source_port": 10001,
                    "repair_port": 10002,
                    "control_port": 10003,
                    "target_node": "roc://127.0.0.1:10001/",
                },
                "deck": {
                    "latency_ms": 100,
                    "fec_code": "disable",
                    "source_port": 10011,
                    "repair_port": 10012,
                    "control_port": 10013,
                    "target_node": "roc://127.0.0.1:10011/",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ds, "ROC_CONFIG_PATH", str(path))
    return path


@pytest.fixture
def fake_shell(monkeypatch):
    """Record every shell command the server would run instead of running it."""
    calls = []

    def fake_run_cmd(cmd, timeout=None):
        calls.append(list(cmd))
        return 0, "", ""

    monkeypatch.setattr(ds, "run_cmd", fake_run_cmd)
    return calls


class TestTailLines:
    def test_missing_file_is_not_an_error(self, tmp_path):
        assert ds.tail_lines(str(tmp_path / "nope.log")) == []

    def test_returns_trailing_lines(self, tmp_path):
        path = tmp_path / "a.log"
        path.write_text("\n".join(f"line {i}" for i in range(500)) + "\n", encoding="utf-8")
        lines = ds.tail_lines(str(path), count=5)
        assert lines == [f"line {i}" for i in range(495, 500)]

    def test_read_is_bounded_for_runaway_logs(self, tmp_path):
        path = tmp_path / "big.log"
        path.write_text(("x" * 200 + "\n") * 5000, encoding="utf-8")  # ~1 MB
        lines = ds.tail_lines(str(path), count=1000, max_bytes=4096)
        assert len(lines) < 1000
        assert all(line == "x" * 200 for line in lines)


class TestAtomicWrite:
    def test_previous_copy_is_kept(self, tmp_path):
        path = tmp_path / "cfg.json"
        path.write_text(json.dumps({"old": True}), encoding="utf-8")
        ds.write_json_atomic(str(path), {"new": True})
        assert json.loads(path.read_text(encoding="utf-8")) == {"new": True}
        backup = json.loads((tmp_path / "cfg.json.bak").read_text(encoding="utf-8"))
        assert backup == {"old": True}

    def test_no_temp_file_left_behind(self, tmp_path):
        path = tmp_path / "cfg.json"
        ds.write_json_atomic(str(path), {"a": 1}, backup=False)
        assert [p.name for p in tmp_path.iterdir()] == ["cfg.json"]


class TestValidateRocPayload:
    def test_accepts_a_full_valid_payload(self):
        zone, latency, fec, err = ds.validate_roc_payload(
            {"zone": "kitchen", "latency_ms": 120, "fec_code": "rs8m"}
        )
        assert err is None
        assert (zone, latency, fec) == ("kitchen", 120, "rs8m")

    def test_rejects_unknown_zone(self):
        _, _, _, err = ds.validate_roc_payload({"zone": "bedroom", "latency_ms": 100})
        assert err and "bedroom" in err

    def test_rejects_out_of_range_latency(self):
        for bad in (1, 99999, "lots", None):
            _, _, _, err = ds.validate_roc_payload({"zone": "deck", "latency_ms": bad})
            assert err, bad

    def test_latency_bounds_are_inclusive(self):
        for good in (10, 500):
            _, _, _, err = ds.validate_roc_payload({"zone": "deck", "latency_ms": good})
            assert err is None, good

    def test_rejects_unsupported_fec(self):
        _, _, _, err = ds.validate_roc_payload({"zone": "deck", "fec_code": "ldpc"})
        assert err and "ldpc" in err

    def test_rejects_a_non_object_body(self):
        _, _, _, err = ds.validate_roc_payload(["kitchen"])
        assert err


class TestApplyRocConfig:
    def test_writes_and_restarts_once(self, roc_config, fake_shell):
        ok, msg, zones = ds.apply_roc_config("deck", 40, "rs8m")
        assert ok, msg
        on_disk = json.loads(roc_config.read_text(encoding="utf-8"))
        assert on_disk["deck"]["latency_ms"] == 40
        assert on_disk["deck"]["fec_code"] == "rs8m"
        assert on_disk["kitchen"]["latency_ms"] == 80  # other zone untouched
        restarts = [c for c in fake_shell if c[:2] == ["rc-service", "roc-receivers"]]
        assert restarts == [["rc-service", "roc-receivers", "restart"]]
        # The renderer must run before the receivers are bounced.
        configure_at = next(i for i, c in enumerate(fake_shell) if c == ["/usr/bin/configure-roc-receivers"])
        restart_at = fake_shell.index(["rc-service", "roc-receivers", "restart"])
        assert configure_at < restart_at

    def test_bad_command_leaves_the_config_valid(self, roc_config, monkeypatch):
        def failing(cmd, timeout=None):
            if cmd[:2] == ["rc-service", "roc-receivers"]:
                return 1, "", "roc-receiver: bad node uri"
            return 0, "", ""

        monkeypatch.setattr(ds, "run_cmd", failing)
        ok, msg, _ = ds.apply_roc_config("kitchen", 120, "rs8m")
        assert not ok
        assert "bad node uri" in msg
        assert "previous config restored" in msg
        # The rollback must put the old value back, not leave 120 on disk.
        on_disk = json.loads(roc_config.read_text(encoding="utf-8"))
        assert on_disk["kitchen"]["latency_ms"] == 80
        assert on_disk["kitchen"]["fec_code"] == "rs8m"

    def test_noop_apply_does_not_restart_audio(self, roc_config, fake_shell):
        ok, msg, _ = ds.apply_roc_config("kitchen", 80, "rs8m")
        assert ok
        assert "already matches" in msg
        assert not any(c[:2] == ["rc-service", "roc-receivers"] for c in fake_shell)

    def test_surfaces_a_corrupt_config_file(self, tmp_path, monkeypatch):
        path = tmp_path / "roc.json"
        path.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(ds, "ROC_CONFIG_PATH", str(path))
        monkeypatch.setattr(ds, "run_cmd", lambda cmd, timeout=None: (0, "", ""))
        status = ds.get_roc_status()
        assert status["config_error"]
        assert status["valid_fec_codes"] == list(ds.VALID_ROC_FEC)


class TestSetZoneVolume:
    def test_unknown_zone_is_rejected_before_touching_alsa(self, fake_shell):
        ok, msg, state = ds.set_zone_volume("bedroom", percent=50)
        assert not ok and state is None
        assert "bedroom" in msg
        assert not any(c[0] == "amixer" for c in fake_shell)

    def test_missing_card_is_reported(self, monkeypatch):
        monkeypatch.setattr(ds, "ZONES", [dict(ds.ZONES[0])])
        monkeypatch.setattr(ds, "zone_config", lambda zone: {"card": 63, "mixer": "Headphone"})
        monkeypatch.setattr(ds, "run_cmd", lambda cmd, timeout=None: (0, "", ""))
        ok, msg, _ = ds.set_zone_volume(ds.ZONES[0]["id"], percent=50)
        assert not ok and "not present" in msg


class TestLogSourcePath:
    def test_zone_and_aux_services_are_routable(self, monkeypatch):
        monkeypatch.setattr(ds, "ZONES", [dict(ds.ZONES[0])])
        assert ds.log_source_path(ds.ZONES[0]["service"]) == ds.ZONES[0]["log"]
        assert ds.log_source_path("roc-receivers") == "/var/log/roc-receivers.log"

    def test_unknown_or_log_less_service_returns_none(self):
        assert ds.log_source_path("definitely-not-a-service") is None
        assert ds.log_source_path("sshd") is None


class TestRocStatus:
    def test_reports_configured_and_unknown_zones(self, roc_config):
        path = Path(roc_config)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["patio"] = {"latency_ms": 40}
        path.write_text(json.dumps(data), encoding="utf-8")

        status = ds.get_roc_status()
        assert status["configured_zones"] == ["kitchen", "deck"]
        assert status["unknown_zones"] == ["patio"]
        assert status["allowed_zones"] == list(ds.ROC_ZONES)

    def test_config_error_is_surfaced(self, tmp_path, monkeypatch):
        path = tmp_path / "roc.json"
        path.write_text("{broken", encoding="utf-8")
        monkeypatch.setattr(ds, "ROC_CONFIG_PATH", str(path))
        status = ds.get_roc_status()
        assert "invalid" in status["config_error"]
        assert status["configured_zones"] == []


class TestStatusCache:
    def test_invalidate_clears_the_snapshot(self):
        with ds._STATUS_LOCK:
            ds._STATUS_CACHE["payload"] = {"system": {"hostname": "stale"}}
            ds._STATUS_CACHE["collected"] = 123.0
        ds.invalidate_status_cache()
        assert ds._STATUS_CACHE["payload"] is None
        assert ds._STATUS_CACHE["collected"] == 0.0

    def test_cached_payload_is_reused_within_the_window(self, monkeypatch):
        calls = []

        def counting():
            calls.append(1)
            return {"hostname": "test"}

        # collect_full_status reads /proc, /sys and statvfs; stub it down to one
        # observable call so the caching behaviour is what is under test.
        monkeypatch.setattr(ds, "get_system_info", counting)
        for name in (
            "scan_processes",
            "get_cpu_metrics",
            "get_thermal_and_power",
            "get_memory_metrics",
            "get_storage_metrics",
            "get_network_metrics",
            "get_zones_status",
            "get_roc_status",
            "get_aux_services_status",
        ):
            monkeypatch.setattr(ds, name, lambda *a, **k: {})
        monkeypatch.setattr(ds, "get_alsa_cards", lambda: {})
        ds.invalidate_status_cache()
        first = ds.collect_full_status()
        second = ds.collect_full_status()
        assert first is second
        assert len(calls) == 1


class TestHttpApi:
    """Drives the real handler over a real socket."""

    @pytest.fixture
    def server(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ds, "ZONES", [dict(z) for z in ds.ZONES])
        for zone in ds.ZONES:
            log = tmp_path / f"{zone['service']}.log"
            log.write_text("2026-01-01 00:00:00 INFO hello\n", encoding="utf-8")
            zone["log"] = str(log)

        monkeypatch.setattr(
            ds, "collect_full_status", lambda max_age_s=1.5: {"system": {"hostname": "test-box"}}
        )
        monkeypatch.setattr(ds, "get_roc_status", lambda: {"zones": {}, "config_error": None})

        class QuietHandler(ds.DashboardHandler):
            def log_message(self, fmt, *args):
                pass

        httpd = ds.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd.server_address[1]
        httpd.shutdown()
        httpd.server_close()

    def request(self, port, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {}
        payload = None
        if body is not None:
            payload = body if isinstance(body, (str, bytes)) else json.dumps(body)
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
        return resp.status, parsed

    def test_health_and_status(self, server):
        status, body = self.request(server, "GET", "/api/health")
        assert status == 200 and body["ok"] is True
        status, body = self.request(server, "GET", "/api/status")
        assert status == 200 and body["system"]["hostname"] == "test-box"

    def test_unknown_route_is_404(self, server):
        assert self.request(server, "GET", "/api/nope")[0] == HTTPStatus.NOT_FOUND

    def test_logs_endpoint_validates_and_serves(self, server):
        status, body = self.request(server, "GET", "/api/logs?service=nope")
        assert status == HTTPStatus.BAD_REQUEST and "nope" in body["error"]

        status, body = self.request(server, "GET", "/api/logs?service=sendspin.boss&tail=lots")
        assert status == HTTPStatus.BAD_REQUEST

        status, body = self.request(server, "GET", "/api/logs?service=sendspin.boss&tail=50")
        assert status == 200 and body["lines"] == ["2026-01-01 00:00:00 INFO hello"]

    def test_restart_requires_an_allowed_service(self, server):
        status, body = self.request(server, "POST", "/api/action/restart/dnsmasq")
        assert status == HTTPStatus.BAD_REQUEST and "dnsmasq" in body["message"]

    def test_volume_and_mute_validate_their_input(self, server):
        bad = [
            {"zone": "kitchen"},
            {"zone": "kitchen", "percent": "loud"},
            {"zone": "kitchen", "percent": 500},
            {"zone": "kitchen", "muted": "yes"},
        ]
        for payload in bad:
            status, _ = self.request(server, "POST", "/api/action/volume", payload)
            assert status == HTTPStatus.BAD_REQUEST, payload
        status, _ = self.request(server, "POST", "/api/action/mute", {"zone": "kitchen", "muted": "yes"})
        assert status == HTTPStatus.BAD_REQUEST

    def test_volume_rejects_an_unknown_zone(self, server, monkeypatch):
        monkeypatch.setattr(ds, "run_cmd", lambda cmd, timeout=None: (0, "", ""))
        status, body = self.request(server, "POST", "/api/action/volume",
                                    {"zone": "attic", "percent": 40})
        assert status == HTTPStatus.BAD_REQUEST and "attic" in body["message"]

    def test_non_object_json_body_is_a_400_not_a_dropped_connection(self, server):
        for payload in ("[1, 2]", '"kitchen"', "42"):
            status, body = self.request(server, "POST", "/api/action/volume", payload)
            assert status == HTTPStatus.BAD_REQUEST, payload
            assert "JSON object" in body["message"]

    def test_lbu_commit_uses_dev_shm_and_a_long_timeout(self, server, monkeypatch):
        seen = []

        def fake_run_cmd(cmd, timeout=None):
            seen.append((list(cmd), timeout))
            return 0, "", ""

        monkeypatch.setattr(ds, "run_cmd", fake_run_cmd)
        status, body = self.request(server, "POST", "/api/action/lbu-commit")
        assert status == 200 and body["ok"] is True
        assert seen == [(ds.LBU_COMMAND, ds.LBU_TIMEOUT)]
        assert seen[0][0][:2] == ["env", "TMPDIR=/dev/shm"]

    def test_roc_config_rejects_junk_then_accepts_a_valid_edit(self, server, roc_config, fake_shell):
        raw = self.request(server, "POST", "/api/roc/config", "{ not json")
        assert raw[0] == HTTPStatus.BAD_REQUEST

        status, body = self.request(server, "POST", "/api/roc/config",
                                    {"zone": "kitchen", "latency_ms": 99999})
        assert status == HTTPStatus.BAD_REQUEST

        status, body = self.request(server, "POST", "/api/roc/config",
                                    {"zone": "kitchen", "latency_ms": 60, "fec_code": "rs8m"})
        assert status == 200 and body["ok"] is True
        on_disk = json.loads(roc_config.read_text(encoding="utf-8"))
        assert on_disk["kitchen"]["latency_ms"] == 60
