"""Lightweight aiohttp web dashboard & Home Assistant REST API for BlueSpin ROC."""

from __future__ import annotations

from dataclasses import asdict
import html
import logging

from aiohttp import web

from .bluetooth_manager import BluetoothManager
from .config import LATENCY_PRESETS, VALID_FEC_MODES, ZONE_PRESETS, AppStatus, BlueSpinConfig
from .roc_transport import RocTransportManager

logger = logging.getLogger(__name__)

_HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>__TITLE__</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 20px; }
    .wrap { max-width: 780px; margin: 0 auto; }
    .card { background: #1e293b; border-radius: 12px; padding: 16px 20px; margin-bottom: 16px; border: 1px solid #334155; }
    h1 { margin: 0 0 6px; font-size: 1.45rem; }
    h2 { margin: 0 0 12px; font-size: 0.95rem; color: #94a3b8; text-transform: uppercase; letter-spacing: .05em; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; }
    .kv { background: #0f172a; padding: 10px 12px; border-radius: 8px; }
    .k { font-size: 0.76rem; color: #94a3b8; }
    .v { font-size: 0.98rem; font-weight: 600; margin-top: 2px; word-break: break-word; }
    .btns { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
    button { background: #3b82f6; color: white; border: 0; padding: 9px 14px; border-radius: 8px; cursor: pointer; font-weight: 600; }
    button.sec { background: #475569; }
    button.warn { background: #dc2626; }
    .meter-wrap { height: 10px; background: #0f172a; border-radius: 999px; overflow: hidden; margin-top: 10px; border: 1px solid #334155; }
    .meter-bar { height: 100%; width: 0%; background: linear-gradient(90deg, #22c55e, #38bdf8); transition: width 0.2s ease; }
    .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; margin-top: 8px; }
    label { display: block; font-size: 0.78rem; color: #94a3b8; margin-bottom: 4px; }
    input, select { width: 100%; box-sizing: border-box; background: #0f172a; color: #e2e8f0; border: 1px solid #334155; border-radius: 8px; padding: 8px 10px; font-size: 0.92rem; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 700; }
    .ok { background: rgba(34,197,94,.18); color: #86efac; }
    .idle { background: rgba(148,163,184,.18); color: #cbd5e1; }
  </style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1 id="title">__TITLE__</h1>
    <div class="k" id="ip">Loading...</div>
  </div>

  <div class="card">
    <h2>Bluetooth &amp; Pairing</h2>
    <div class="grid">
      <div class="kv"><div class="k">Connected Device</div><div class="v" id="bt_dev">-</div></div>
      <div class="kv"><div class="k">Streaming</div><div class="v" id="bt_stream">-</div></div>
      <div class="kv"><div class="k">Codec</div><div class="v" id="bt_codec">-</div></div>
      <div class="kv"><div class="k">Pairing Window</div><div class="v" id="bt_pair">-</div></div>
      <div class="kv"><div class="k">AVRCP Volume</div><div class="v" id="bt_vol">-</div></div>
      <div class="kv"><div class="k">Paired Devices</div><div class="v" id="bt_cnt">-</div></div>
    </div>
    <div class="meter-wrap"><div class="meter-bar" id="lvl_bar"></div></div>
    <div class="btns">
      <button onclick="post('/api/bt/pair/start')">Start Pairing (120s)</button>
      <button class="sec" onclick="post('/api/bt/pair/stop')">Stop Pairing</button>
      <button class="sec" onclick="post('/api/bt/reconnect')">Reconnect Last</button>
      <button class="sec" onclick="post('/api/bt/disconnect')">Disconnect</button>
      <button class="warn" onclick="post('/api/bt/forget')">Forget All</button>
    </div>
  </div>

  <div class="card">
    <h2>ROC Network Audio Target</h2>
    <div class="grid">
      <div class="kv"><div class="k">Active Zone</div><div class="v" id="roc_zone">-</div></div>
      <div class="kv"><div class="k">Receiver Target</div><div class="v" id="roc_target">-</div></div>
      <div class="kv"><div class="k">Effective Latency / FEC</div><div class="v" id="roc_lat">-</div></div>
      <div class="kv"><div class="k">PipeWire Link</div><div class="v" id="roc_link">-</div></div>
    </div>

    <div class="form-grid" style="margin-top:14px">
      <div>
        <label for="f_zone">Target Zone</label>
        <select id="f_zone" onchange="toggleCustomPorts()">
          <option value="kitchen">Kitchen Media (10001)</option>
          <option value="deck">Deck Media (10011)</option>
          <option value="custom">Custom Ports</option>
        </select>
      </div>
      <div>
        <label for="f_host">Receiver IP / Host</label>
        <input id="f_host" type="text" value="192.168.1.17" />
      </div>
      <div>
        <label for="f_preset">Latency Preset</label>
        <select id="f_preset">
          <option value="auto">Auto (20ms Eth / 60ms Wi-Fi)</option>
          <option value="low">Low (20 ms Wired)</option>
          <option value="balanced">Balanced (40 ms)</option>
          <option value="wifi">Wi-Fi (80 ms)</option>
        </select>
      </div>
      <div>
        <label for="f_fec">FEC Mode</label>
        <select id="f_fec">
          <option value="auto">Auto (disable Eth / rs8m Wi-Fi)</option>
          <option value="disable">Disabled (Lowest Latency)</option>
          <option value="rs8m">Reed-Solomon (rs8m)</option>
        </select>
      </div>
    </div>
    <div class="form-grid" id="custom_ports" style="display:none">
      <div><label for="f_sport">Source Port</label><input id="f_sport" type="number" value="10001" /></div>
      <div><label for="f_rport">Repair Port</label><input id="f_rport" type="number" value="10002" /></div>
      <div><label for="f_cport">Control Port</label><input id="f_cport" type="number" value="10003" /></div>
    </div>
    <div class="btns">
      <button onclick="saveRocSettings()">Apply &amp; Sync Receiver</button>
    </div>
  </div>
</div>
<script>
let formInitialized = false;
function toggleCustomPorts() {
  document.getElementById('custom_ports').style.display =
    document.getElementById('f_zone').value === 'custom' ? 'grid' : 'none';
}
async function post(url, body) {
  await fetch(url, { method: 'POST', headers: {'Content-Type':'application/json'}, body: body ? JSON.stringify(body) : '{}' });
  refresh();
}
async function saveRocSettings() {
  const payload = {
    target_zone: document.getElementById('f_zone').value,
    receiver_host: document.getElementById('f_host').value.trim(),
    latency_preset: document.getElementById('f_preset').value,
    fec_mode: document.getElementById('f_fec').value,
    roc_source_port: parseInt(document.getElementById('f_sport').value || '10001', 10),
    roc_repair_port: parseInt(document.getElementById('f_rport').value || '10002', 10),
    roc_control_port: parseInt(document.getElementById('f_cport').value || '10003', 10),
  };
  await post('/api/roc/settings', payload);
}
async function refresh() {
  const r = await fetch('/api/status');
  const s = await r.json();
  document.getElementById('title').textContent = s.friendly_name;
  document.getElementById('ip').textContent = `IP: ${s.ip_address} (${s.net_interface}, ${s.net_is_wifi ? 'Wi-Fi' : 'Ethernet'})`;
  document.getElementById('bt_dev').textContent = s.bt_connected ? `${s.bt_device_name} (${s.bt_device_mac})` : 'Waiting...';
  document.getElementById('bt_stream').textContent = s.bt_streaming ? 'PLAYING' : 'IDLE';
  document.getElementById('bt_codec').textContent = s.bt_codec;
  document.getElementById('bt_pair').textContent = s.bt_pairing_open ? `OPEN (${s.bt_pairing_remaining_s}s)` : 'Closed';
  document.getElementById('bt_vol').textContent = s.bt_volume_pct + '%';
  document.getElementById('bt_cnt').textContent = s.bt_paired_count;
  document.getElementById('lvl_bar').style.width = Math.min(100, Math.max(0, s.audio_level_pct || 0)) + '%';
  document.getElementById('roc_zone').textContent = s.roc_target_zone_label;
  document.getElementById('roc_target').textContent = `${s.roc_receiver_host}:${s.roc_source_port}`;
  document.getElementById('roc_lat').textContent = `${s.roc_effective_latency_ms} ms / ${s.roc_fec_code}`;
  document.getElementById('roc_link').textContent = s.roc_linked ? 'LINKED' : (s.roc_sink_ready ? 'SINK READY' : 'INIT');

  if (!formInitialized) {
    document.getElementById('f_zone').value = s.roc_target_zone;
    document.getElementById('f_host').value = s.roc_receiver_host;
    document.getElementById('f_preset').value = s.roc_latency_preset;
    document.getElementById('f_fec').value = s.roc_fec_mode;
    document.getElementById('f_sport').value = s.roc_source_port;
    document.getElementById('f_rport').value = s.roc_repair_port;
    document.getElementById('f_cport').value = s.roc_control_port;
    toggleCustomPorts();
    formInitialized = true;
  }
}
refresh();
setInterval(refresh, 1500);
</script>
</body>
</html>"""


class WebUI:
    """HTTP dashboard & REST API for controlling BlueSpin ROC and Home Assistant integration."""

    def __init__(
        self,
        config: BlueSpinConfig,
        status: AppStatus,
        bt: BluetoothManager,
        roc: RocTransportManager,
    ) -> None:
        self._config = config
        self._status = status
        self._bt = bt
        self._roc = roc
        self._runner: web.AppRunner | None = None
        self.bound_port: int = config.web_port

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_post("/api/bt/pair/start", self._handle_pair_start)
        app.router.add_post("/api/bt/pair/stop", self._handle_pair_stop)
        app.router.add_post("/api/bt/disconnect", self._handle_disconnect)
        app.router.add_post("/api/bt/reconnect", self._handle_reconnect)
        app.router.add_post("/api/bt/forget", self._handle_forget)
        app.router.add_post("/api/bt/allow_connect", self._handle_allow_connect)
        app.router.add_post("/api/roc/settings", self._handle_roc_settings)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self._config.web_port)
        await site.start()
        if site._server and site._server.sockets:
            self.bound_port = int(site._server.sockets[0].getsockname()[1])
        logger.info("Web dashboard listening on http://0.0.0.0:%d/", self.bound_port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle_index(self, _request: web.Request) -> web.Response:
        page = _HTML_PAGE.replace("__TITLE__", html.escape(self._status.friendly_name))
        return web.Response(text=page, content_type="text/html")

    async def _handle_status(self, _request: web.Request) -> web.Response:
        return web.json_response(asdict(self._status))

    async def _handle_pair_start(self, request: web.Request) -> web.Response:
        duration_s: float | None = None
        if request.can_read_body:
            try:
                data = await request.json()
                if isinstance(data, dict) and data.get("duration_s") is not None:
                    duration_s = float(data["duration_s"])
            except Exception:
                pass
        await self._bt.start_pairing(duration_s=duration_s)
        return web.json_response({"ok": True, "bt_pairing_open": True})

    async def _handle_pair_stop(self, _request: web.Request) -> web.Response:
        await self._bt.stop_pairing()
        return web.json_response({"ok": True, "bt_pairing_open": False})

    async def _handle_disconnect(self, _request: web.Request) -> web.Response:
        await self._bt.disconnect_current()
        return web.json_response({"ok": True})

    async def _handle_reconnect(self, _request: web.Request) -> web.Response:
        await self._bt.reconnect_last()
        return web.json_response({"ok": True})

    async def _handle_forget(self, _request: web.Request) -> web.Response:
        await self._bt.forget_all()
        return web.json_response({"ok": True})

    async def _handle_allow_connect(self, request: web.Request) -> web.Response:
        data = await request.json()
        enabled = bool(data.get("enabled", True))
        await self._bt.set_allow_connect(enabled)
        return web.json_response({"ok": True, "allow_connect": enabled})

    async def _handle_roc_settings(self, request: web.Request) -> web.Response:
        data = await request.json()
        if "receiver_host" in data and str(data["receiver_host"]).strip():
            self._config.receiver_host = str(data["receiver_host"]).strip()
        if "receiver_web_port" in data:
            self._config.receiver_web_port = int(data["receiver_web_port"])

        if "target_zone" in data:
            zone = str(data["target_zone"]).lower().strip()
            if zone in ZONE_PRESETS:
                self._config.apply_zone_preset(zone)
            else:
                self._config.target_zone = "custom"
                if "roc_source_port" in data:
                    self._config.roc_source_port = int(data["roc_source_port"])
                if "roc_repair_port" in data:
                    self._config.roc_repair_port = int(data["roc_repair_port"])
                if "roc_control_port" in data:
                    self._config.roc_control_port = int(data["roc_control_port"])

        if "latency_preset" in data and str(data["latency_preset"]).lower() in LATENCY_PRESETS:
            self._config.latency_preset = str(data["latency_preset"]).lower()

        if "fec_mode" in data and str(data["fec_mode"]).lower() in VALID_FEC_MODES:
            self._config.fec_mode = str(data["fec_mode"]).lower()

        self._config.save_persisted_settings()
        await self._roc.apply_and_reload(sync_receiver=True)
        return web.json_response({"ok": True, "status": asdict(self._status)})
