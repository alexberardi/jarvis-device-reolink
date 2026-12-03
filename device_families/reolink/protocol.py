"""Reolink cameras, doorbells and NVRs on the LAN: discovery, online state and live view (RTSP)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from jarvis_command_sdk import (
    DeviceControlResult,
    DiscoveredDevice,
    IJarvisButton,
    IJarvisDeviceProtocol,
    IJarvisSecret,
    JarvisSecret,
    JarvisStorage,
)

try:  # SDK 0.20.0+
    from jarvis_command_sdk import LiveStream
except ImportError:  # pragma: no cover
    LiveStream = None  # type: ignore[assignment,misc]

_storage = JarvisStorage("reolink")


def _secrets() -> tuple[list[str], str, str]:
    raw = _storage.get_secret("REOLINK_HOSTS") or ""
    hosts = [h.strip() for h in raw.replace(";", ",").split(",") if h.strip()]
    return hosts, _storage.get_secret("REOLINK_USERNAME") or "", _storage.get_secret("REOLINK_PASSWORD") or ""


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _host(addr: str, user: str, password: str) -> Any:
    # Imported here so the protocol loads (and its tests run) without the library.
    from reolink_aio.api import Host

    return Host(addr, user, password, timeout=10)


def _cloud_id(addr: str, channel: int) -> str:
    return f"{addr}#{channel}"


def _parse_cloud_id(cloud_id: str | None) -> tuple[str, int] | None:
    addr, sep, ch = (cloud_id or "").rpartition("#")
    if not sep or not addr or not ch.isdigit():
        return None
    return addr, int(ch)


class _Session:
    """One logged-in connection for one call: the sidecar runs each call in its own event loop,
    so nothing (sessions, tokens) is kept between calls."""

    def __init__(self, addr: str, user: str, password: str) -> None:
        self.host = _host(addr, user, password)

    async def __aenter__(self) -> Any:
        try:
            await self.host.get_host_data()
        except BaseException:  # a failed or timed-out login still closes its session
            await self._close()
            raise
        return self.host

    async def __aexit__(self, *exc: Any) -> None:
        await self._close()

    async def _close(self) -> None:
        # Reolink devices allow only a few sessions, and one not logged out lingers for about
        # an hour, so every session is logged out, even after a timeout.
        try:
            await asyncio.wait_for(self.host.logout(), 5)
        except Exception:
            pass


class ReolinkProtocol(IJarvisDeviceProtocol):
    """Reolink cameras and doorbells, straight over the LAN."""

    protocol_name: str = "reolink"
    friendly_name: str = "Reolink cameras"
    supported_domains: list[str] = ["camera"]
    connection_type: str = "lan"
    setup_guide: str = """## Reolink cameras

Live view of your Reolink cameras and doorbells in the Jarvis app.

1. In the Reolink app, give each camera (or your NVR) a fixed address on your network.
2. Make sure RTSP is on: Settings > Network > Advanced > Server Settings (port 554).
3. Recommended: add a **Guest** (view-only) user on the camera for Jarvis. Its password is part
   of the stream address the camera understands, so give Jarvis one that can only watch.
4. Enter the addresses (comma-separated), the user and the password below, then scan.

Battery-powered Reolink cameras have no RTSP stream, so they have no live view here yet."""

    @property
    def required_secrets(self) -> list[IJarvisSecret]:
        return [
            JarvisSecret("REOLINK_HOSTS", "Camera or NVR addresses, comma-separated", "integration", "string",
                         is_sensitive=False, friendly_name="Camera addresses"),
            JarvisSecret("REOLINK_USERNAME", "A Reolink user for Jarvis (view-only Guest is enough)", "integration",
                         "string", is_sensitive=False, friendly_name="Username"),
            JarvisSecret("REOLINK_PASSWORD", "That user's password", "integration", "string",
                         is_sensitive=True, friendly_name="Password"),
        ]

    @property
    def supported_actions(self) -> list[IJarvisButton]:
        return []  # live view comes from the camera screen, not a button

    async def discover(self, timeout: float = 10.0) -> list[DiscoveredDevice]:
        hosts, user, password = _secrets()
        if not hosts or not user:
            return []
        # Every address at once, each capped: a wrong or offline address mustn't hold up the scan.
        results = await asyncio.gather(
            *(asyncio.wait_for(self._scan(addr, user, password), timeout) for addr in hosts),
            return_exceptions=True)
        return [d for r in results if isinstance(r, list) for d in r]

    async def _scan(self, addr: str, user: str, password: str) -> list[DiscoveredDevice]:
        found: list[DiscoveredDevice] = []
        async with _Session(addr, user, password) as h:
            for ch in h.channels:
                name = h.camera_name(ch) or f"Reolink {addr} {ch + 1}"
                uid = h.camera_uid(ch) if h.is_nvr else (h.uid or h.mac_address or addr)
                found.append(DiscoveredDevice(
                    entity_id=f"camera.reolink_{_slug(str(uid or addr))}_{ch}",
                    name=name, domain="camera", protocol=self.protocol_name,
                    manufacturer="Reolink", model=h.camera_model(ch) or "",
                    local_ip=addr, mac_address=h.mac_address or None,
                    cloud_id=_cloud_id(addr, ch),
                ))
        return found

    async def control(self, device: DiscoveredDevice, action: str,
                      params: dict[str, Any] | None = None) -> DeviceControlResult:
        return DeviceControlResult(success=False, entity_id=device.entity_id, action=action,
                                   error="Reolink cameras have no controls in Jarvis yet")

    async def get_state(self, device: DiscoveredDevice) -> dict[str, Any]:
        where = _parse_cloud_id(device.cloud_id)
        _, user, password = _secrets()
        if where is None:
            return {"error": "Unknown Reolink camera; scan again"}
        addr, ch = where
        try:
            async with _Session(addr, user, password) as h:
                online = bool(h.camera_online(ch))
        except Exception as e:
            return {"state": "offline", "online": False, "error": type(e).__name__}
        return {"state": "online" if online else "offline", "online": online}

    async def get_live_stream(self, device: DiscoveredDevice) -> "LiveStream | None":
        # shortcut: the RTSP URL carries the camera user's password (Reolink has no stream
        # tokens); Jarvis holds it only while someone watches. Upgrade if Reolink adds tokens.
        where = _parse_cloud_id(device.cloud_id)
        _, user, password = _secrets()
        if where is None or LiveStream is None:
            return None
        addr, ch = where
        async with _Session(addr, user, password) as h:
            url = await h.get_rtsp_stream_source(ch, "main")
        return LiveStream(url) if url else None
