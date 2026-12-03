"""BlueZ D-Bus A2DP Sink manager with pinless SSP Just Works pairing."""

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .config import AppStatus, BlueSpinConfig

logger = logging.getLogger(__name__)

AGENT_PATH = "/org/bluespin/agent"
BLUEZ_SERVICE = "org.bluez"
DEFAULT_ADAPTER_PATH = "/org/bluez/hci0"
SYSFS_BLUETOOTH = Path("/sys/class/bluetooth")


def select_adapter(controllers: dict[str, str], preferred: str = "") -> str | None:
    """Choose a BlueZ controller name from {name: bus}.

    ``preferred`` accepts "hci1" or "/org/bluez/hci1". Otherwise a USB
    controller wins over the onboard UART one, so the dongle is used even when
    the kernel enumerates the built-in controller first.
    """
    if preferred:
        name = preferred.strip().rsplit("/", 1)[-1]
        if name in controllers:
            return name
        logger.warning("BLUESPIN_ADAPTER=%r is not a present controller (%s); "
                       "falling back to auto-selection",
                       preferred, ", ".join(sorted(controllers)) or "none")
    usb = sorted(name for name, bus in controllers.items() if bus == "usb")
    if usb:
        return usb[0]
    return sorted(controllers)[0] if controllers else None


def detect_controllers() -> dict[str, str]:
    """Map hciN -> "usb" | "uart" | "unknown" from sysfs (empty off-Linux)."""
    found: dict[str, str] = {}
    try:
        entries = sorted(SYSFS_BLUETOOTH.iterdir())
    except OSError:
        return found
    for entry in entries:
        name = entry.name
        if not name.startswith("hci") or not name[3:].isdigit():
            continue
        try:
            target = os.path.realpath(entry / "device")
        except OSError:
            target = ""
        if "/usb" in target:
            found[name] = "usb"
        elif "serial" in target or "platform" in target:
            found[name] = "uart"
        else:
            found[name] = "unknown"
    return found


def resolve_adapter(preferred: str = "") -> tuple[str, str]:
    """Return (D-Bus path, bus) for the controller BlueSpin should drive."""
    controllers = detect_controllers()
    name = select_adapter(controllers, preferred)
    if name is None:
        return DEFAULT_ADAPTER_PATH, "unknown"
    return f"/org/bluez/{name}", controllers.get(name, "unknown")


try:
    from dbus_fast import BusType, DBusError, Variant
    from dbus_fast.aio import MessageBus
    from dbus_fast.service import ServiceInterface, method

    DBUS_AVAILABLE = True
except (ImportError, AttributeError):  # pragma: no cover - non-Linux dev environments
    DBUS_AVAILABLE = False
    BusType = Any  # type: ignore[misc, assignment]
    DBusError = Exception  # type: ignore[misc, assignment]
    Variant = Any  # type: ignore[misc, assignment]
    MessageBus = Any  # type: ignore[misc, assignment]

    class ServiceInterface:  # type: ignore[no-redef]
        def __init__(self, name: str) -> None:
            self.name = name

    def method(name: str | None = None) -> Callable[[Any], Any]:  # type: ignore[no-redef]
        return lambda fn: fn


def parse_avrcp_volume(raw_value: Any) -> int:
    """Convert BlueZ MediaTransport1.Volume (float 0.0-1.0 or uint 0-127) to 0-100%."""
    if isinstance(raw_value, float):
        return max(0, min(100, round(raw_value * 100)))
    return max(0, min(100, round(int(raw_value) * 100 / 127)))


class _PinlessAgent(ServiceInterface):
    """BlueZ Agent1 implementing NoInputNoOutput SSP gated by the pairing window."""

    def __init__(self, manager: "BluetoothManager") -> None:
        super().__init__("org.bluez.Agent1")
        self._mgr = manager

    @method()
    def Release(self) -> None:  # noqa: N802
        logger.debug("BlueZ agent released")

    @method()
    def RequestConfirmation(self, device: "o", passkey: "u") -> None:  # type: ignore[valid-type]
        if not self._mgr.status.bt_pairing_open:
            logger.warning("Rejected SSP confirmation from %s (pairing window closed)", device)
            raise DBusError("org.bluez.Error.Rejected", "Pairing window is closed")
        logger.info("Accepted pinless SSP pairing for %s (passkey=%06d)", device, passkey)

    @method()
    def RequestAuthorization(self, device: "o") -> None:  # type: ignore[valid-type]
        if not self._mgr.status.bt_pairing_open and not self._mgr.is_device_paired(device):
            raise DBusError("org.bluez.Error.Rejected", "Pairing window is closed")

    @method()
    def AuthorizeService(self, device: "o", uuid: "s") -> None:  # type: ignore[valid-type]
        if not self._mgr.status.bt_allow_connect and not self._mgr.status.bt_pairing_open:
            raise DBusError("org.bluez.Error.Rejected", "Device connections disabled")
        logger.debug("Authorized service %s for %s", uuid, device)

    @method()
    def Cancel(self) -> None:  # noqa: N802
        logger.debug("BlueZ agent canceled")


class BluetoothManager:
    """Manages BlueZ adapter, pairing window, A2DP connection state, and AVRCP volume."""

    def __init__(
        self,
        config: BlueSpinConfig,
        status: AppStatus,
        on_streaming_changed: Callable[[bool], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self.status = status
        self._on_streaming_changed = on_streaming_changed
        self._bus: MessageBus | None = None
        self._agent: _PinlessAgent | None = None
        self._pairing_timer: asyncio.Task[None] | None = None
        self._pairing_deadline: float = 0.0
        self._poll_task: asyncio.Task[None] | None = None
        self._paired_paths: set[str] = set()
        self._current_device_path: str | None = None
        self._last_device_path: str | None = None
        self._running = False
        # Resolve once at startup: prefer the USB dongle, allow an explicit pin.
        self._adapter_path, self._adapter_bus = resolve_adapter(config.adapter)
        self._adapter_name = self._adapter_path.rsplit("/", 1)[-1]
        self.status.bt_adapter = f"{self._adapter_name} ({self._adapter_bus})"

    def is_device_paired(self, device_path: str) -> bool:
        return device_path in self._paired_paths

    async def start(self) -> None:
        self._running = True
        self.status.bt_allow_connect = self._config.allow_device_connect
        if not DBUS_AVAILABLE:
            logger.warning("dbus-fast not available; BluetoothManager running in stub mode")
            return

        try:
            self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
            self._agent = _PinlessAgent(self)
            self._bus.export(AGENT_PATH, self._agent)

            agent_mgr_intro = await self._bus.introspect(BLUEZ_SERVICE, "/org/bluez")
            agent_mgr_proxy = self._bus.get_proxy_object(
                BLUEZ_SERVICE, "/org/bluez", agent_mgr_intro
            )
            agent_mgr = agent_mgr_proxy.get_interface("org.bluez.AgentManager1")
            with contextlib.suppress(DBusError):
                await agent_mgr.call_unregister_agent(AGENT_PATH)
            await agent_mgr.call_register_agent(AGENT_PATH, "NoInputNoOutput")
            await agent_mgr.call_request_default_agent(AGENT_PATH)

            await self._configure_adapter()
            await self.refresh_state()
            self._poll_task = asyncio.create_task(self._poll_loop(), name="bt-poll")
            logger.info(
                "BlueZ A2DP manager started (name=%s, controller=%s on %s)",
                self._config.friendly_name,
                self._adapter_name,
                self._adapter_bus,
            )
        except Exception:
            logger.exception("Failed to initialize BlueZ D-Bus manager")

    async def stop(self) -> None:
        self._running = False
        if self._pairing_timer is not None:
            self._pairing_timer.cancel()
            self._pairing_timer = None
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None
        if self.status.bt_pairing_open:
            self.status.bt_pairing_open = False
            self.status.bt_pairing_remaining_s = 0
            await self._set_scan_mode(discoverable=False, pairable=False)
        if self._bus is not None:
            self._bus.disconnect()
            self._bus = None

    async def _configure_adapter(self) -> None:
        assert self._bus is not None
        intro = await self._bus.introspect(BLUEZ_SERVICE, self._adapter_path)
        proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, self._adapter_path, intro)
        props = proxy.get_interface("org.freedesktop.DBus.Properties")
        await props.call_set("org.bluez.Adapter1", "Powered", Variant("b", True))
        await props.call_set(
            "org.bluez.Adapter1", "Alias", Variant("s", self._config.friendly_name)
        )
        await props.call_set("org.bluez.Adapter1", "Pairable", Variant("b", False))
        await props.call_set("org.bluez.Adapter1", "Discoverable", Variant("b", False))
        await props.call_set("org.bluez.Adapter1", "PairableTimeout", Variant("u", 0))
        await props.call_set("org.bluez.Adapter1", "DiscoverableTimeout", Variant("u", 0))

    async def start_pairing(self, duration_s: float | None = None) -> None:
        window = float(duration_s if duration_s is not None else self._config.pairing_window_s)
        window = max(0.05, window)
        if self._pairing_timer is not None and not self._pairing_timer.done():
            self._pairing_timer.cancel()
        self._pairing_deadline = time.monotonic() + window
        self.status.bt_pairing_open = True
        self.status.bt_pairing_remaining_s = int(round(window))
        await self._set_scan_mode(discoverable=True, pairable=True)
        logger.info("Opened Bluetooth pairing window for %.1f s", window)

        async def _expire() -> None:
            try:
                await asyncio.sleep(window)
                await self.stop_pairing()
            except asyncio.CancelledError:
                pass

        self._pairing_timer = asyncio.create_task(_expire(), name="bt-pair-expire")

    async def stop_pairing(self) -> None:
        current_task = asyncio.current_task()
        if self._pairing_timer is not None and self._pairing_timer is not current_task:
            self._pairing_timer.cancel()
        self._pairing_timer = None
        self._pairing_deadline = 0.0
        was_open = self.status.bt_pairing_open
        self.status.bt_pairing_open = False
        self.status.bt_pairing_remaining_s = 0
        await self._set_scan_mode(discoverable=False, pairable=False)
        if was_open:
            logger.info("Closed Bluetooth pairing window")

    async def _set_scan_mode(self, *, discoverable: bool, pairable: bool) -> None:
        if self._bus is None:
            return
        try:
            intro = await self._bus.introspect(BLUEZ_SERVICE, self._adapter_path)
            proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, self._adapter_path, intro)
            props = proxy.get_interface("org.freedesktop.DBus.Properties")
            await props.call_set("org.bluez.Adapter1", "Pairable", Variant("b", pairable))
            await props.call_set("org.bluez.Adapter1", "Discoverable", Variant("b", discoverable))
        except Exception:
            logger.exception("Failed to update BlueZ scan mode")

    async def set_allow_connect(self, allow: bool) -> None:
        self.status.bt_allow_connect = allow
        self._config.allow_device_connect = allow
        try:
            self._config.save_persisted_settings()
        except OSError:
            logger.exception("Could not persist allow_device_connect=%s", allow)
        logger.info("Device connections %s", "allowed" if allow else "blocked")

    async def _set_device_trusted(self, device_path: str) -> None:
        if self._bus is None:
            return
        try:
            intro = await self._bus.introspect(BLUEZ_SERVICE, device_path)
            proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, device_path, intro)
            props = proxy.get_interface("org.freedesktop.DBus.Properties")
            await props.call_set("org.bluez.Device1", "Trusted", Variant("b", True))
            logger.info("Marked paired device %s as Trusted", device_path)
        except Exception:
            logger.debug("Failed to set Trusted on %s", device_path, exc_info=True)

    async def disconnect_current(self) -> None:
        if self._bus is None or self._current_device_path is None:
            return
        try:
            intro = await self._bus.introspect(BLUEZ_SERVICE, self._current_device_path)
            proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, self._current_device_path, intro)
            dev = proxy.get_interface("org.bluez.Device1")
            await dev.call_disconnect()
        except Exception:
            logger.exception("Failed to disconnect %s", self._current_device_path)

    async def reconnect_last(self) -> None:
        if self._bus is None:
            return
        target = self._last_device_path or (next(iter(self._paired_paths), None))
        if target is None:
            logger.warning("No paired Bluetooth device to reconnect")
            return
        try:
            intro = await self._bus.introspect(BLUEZ_SERVICE, target)
            proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, target, intro)
            dev = proxy.get_interface("org.bluez.Device1")
            await dev.call_connect()
        except Exception:
            logger.exception("Failed to reconnect %s", target)

    async def forget_all(self) -> None:
        if self._bus is None:
            self._paired_paths.clear()
            self.status.bt_paired_count = 0
            return
        try:
            intro = await self._bus.introspect(BLUEZ_SERVICE, self._adapter_path)
            proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, self._adapter_path, intro)
            adapter = proxy.get_interface("org.bluez.Adapter1")
            for path in list(self._paired_paths):
                with contextlib.suppress(DBusError):
                    await adapter.call_remove_device(path)
            await self.refresh_state()
        except Exception:
            logger.exception("Failed to forget paired devices")

    async def refresh_state(self) -> None:
        if self.status.bt_pairing_open and self._pairing_deadline > 0.0:
            self.status.bt_pairing_remaining_s = max(
                0, int(round(self._pairing_deadline - time.monotonic()))
            )
        else:
            self.status.bt_pairing_remaining_s = 0

        if self._bus is None:
            return

        intro = await self._bus.introspect(BLUEZ_SERVICE, "/")
        proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
        obj_mgr = proxy.get_interface("org.freedesktop.DBus.ObjectManager")
        objects: dict[str, dict[str, dict[str, Variant]]] = await obj_mgr.call_get_managed_objects()

        paired: set[str] = set()
        paired_names: list[str] = []
        connected_path: str | None = None
        connected_name = "None"
        connected_mac = ""
        streaming = False
        vol_pct = self.status.bt_volume_pct

        for path, ifaces in objects.items():
            if "org.bluez.Device1" in ifaces:
                dev = ifaces["org.bluez.Device1"]
                is_paired = bool(dev.get("Paired", Variant("b", False)).value)
                is_trusted = bool(dev.get("Trusted", Variant("b", False)).value)
                is_conn = bool(dev.get("Connected", Variant("b", False)).value)
                if is_paired:
                    paired.add(path)
                    alias = str(dev.get("Alias", Variant("s", "")).value)
                    address = str(dev.get("Address", Variant("s", "")).value)
                    paired_names.append(f"{alias or 'unnamed'} ({address})")
                    if not is_trusted:
                        await self._set_device_trusted(path)
                if is_conn:
                    connected_path = path
                    connected_mac = str(dev.get("Address", Variant("s", "")).value)
                    connected_name = str(dev.get("Alias", Variant("s", connected_mac)).value)

            if "org.bluez.MediaTransport1" in ifaces:
                mt = ifaces["org.bluez.MediaTransport1"]
                state = str(mt.get("State", Variant("s", "idle")).value)
                if state in ("active", "pending"):
                    streaming = True
                vol_val = mt.get("Volume")
                if vol_val is not None:
                    vol_pct = parse_avrcp_volume(vol_val.value)

        self._paired_paths = paired
        self.status.bt_paired_count = len(paired)
        self.status.bt_paired_devices = sorted(paired_names)

        device_changed = connected_path != self._current_device_path
        self._current_device_path = connected_path
        if connected_path is not None:
            self._last_device_path = connected_path

        self.status.bt_connected = connected_path is not None
        self.status.bt_device_name = connected_name if connected_path else "None"
        self.status.bt_device_mac = connected_mac if connected_path else ""
        # PipeWire's pw-dump is the authority on the negotiated codec (SBC, AAC,
        # ...). Here we only reset or placeholder it on connect/disconnect so the
        # two writers cannot flap the label every few seconds.
        if not connected_path:
            self.status.bt_codec = "Idle"
        elif device_changed:
            self.status.bt_codec = "A2DP"
        self.status.bt_volume_pct = vol_pct

        prev_streaming = self.status.bt_streaming
        self.status.bt_streaming = streaming
        if prev_streaming != streaming and self._on_streaming_changed is not None:
            await self._on_streaming_changed(streaming)

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self.refresh_state()
            except Exception:
                logger.debug("BlueZ poll error", exc_info=True)
            await asyncio.sleep(1.0)
