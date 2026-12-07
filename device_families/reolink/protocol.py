"""Reolink cameras, doorbells and NVRs on the LAN: discovery, online state, live view (RTSP),
doorbell presses and detections (Baichuan push events), and snapshots."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, AsyncIterator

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

try:  # SDK 0.22.0+: on an older node the package keeps live view, without events or snapshots
    from jarvis_command_sdk import CameraCapabilities, CameraEvent, IJarvisCamera
except ImportError:  # pragma: no cover
    CameraCapabilities = CameraEvent = None  # type: ignore[assignment,misc]

    class IJarvisCamera:  # type: ignore[no-redef]
        pass

_storage = JarvisStorage("reolink")
_log = logging.getLogger("reolink")

# reolink-aio's AI detection types -> CameraEvent kinds.
_AI_KINDS = {"people": "person", "person": "person", "vehicle": "vehicle", "dog_cat": "animal",
             "package": "package"}
# How often a watched camera's reachability is checked, and how many misses mean offline.
_CHECK_EVERY_S = 30.0
_OFFLINE_AFTER = 3
# Wait before logging in again after a refused or failed login (doubles, capped): a camera locks
# the account after a few bad logins.
_RETRY_FIRST_S, _RETRY_MAX_S = 30.0, 600.0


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
        await _close(self.host)


def _flags(h: Any, ch: int) -> dict[str, bool]:
    """The camera's event states now, by CameraEvent kind (several AI types can map to one)."""
    out = {"ring": bool(h.is_doorbell(ch) and h.visitor_detected(ch)), "motion": bool(h.motion_detected(ch))}
    for ai in h.ai_supported_types(ch):
        kind = _AI_KINDS.get(ai)
        if kind:
            out[kind] = out.get(kind, False) or bool(h.ai_detected(ch, ai))
    return out


def _rising(before: dict[str, bool], now: dict[str, bool]) -> list[str]:
    """The kinds that just turned on: one event per press or detection, not per push."""
    return [k for k, on in now.items() if on and not before.get(k, False)]


def _entity_id(h: Any, addr: str, ch: int) -> str:
    uid = h.camera_uid(ch) if h.is_nvr else (h.uid or h.mac_address or addr)
    return f"camera.reolink_{_slug(str(uid or addr))}_{ch}"


def _capabilities(h: Any, ch: int) -> Any:
    if CameraCapabilities is None:
        return None
    doorbell = bool(h.is_doorbell(ch))
    events = {"motion", "online", "offline"} | {_AI_KINDS[t] for t in h.ai_supported_types(ch) if t in _AI_KINDS}
    if doorbell:
        events.add("ring")
    return CameraCapabilities(doorbell=doorbell, talk=bool(h.supported(ch, "two_way_audio")),
                              snapshot=True, events=events)


async def _reachable(addr: str, port: int = 9000) -> bool:
    """A TCP connect to the camera's Baichuan port: no login, so no session used up."""
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(addr, port), 5)
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()
    return True


async def _watch(addr: str, user: str, password: str, out: asyncio.Queue) -> None:
    """One camera or NVR: logged in once, subscribed to its push events, each press or detection
    put on out as a CameraEvent; offline/online when it stops or starts answering. Runs until
    cancelled."""
    retry, was_online = _RETRY_FIRST_S, True
    ids: dict[int, str] = {}  # entity_id by channel, from the last login (none before the first)
    while True:
        h = _host(addr, user, password)
        try:
            await h.get_host_data()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await _close(h)
            if was_online and not await _reachable(addr):
                was_online = False
                for eid in ids.values():
                    await out.put(CameraEvent(entity_id=eid, kind="offline"))
            _log.warning("reolink %s: login failed (%s); again in %ds", addr, type(e).__name__, int(retry))
            await asyncio.sleep(retry)
            retry = min(retry * 2, _RETRY_MAX_S)
            continue
        retry = _RETRY_FIRST_S
        ids = {ch: _entity_id(h, addr, ch) for ch in h.channels}
        if not was_online:
            was_online = True
            for eid in ids.values():
                await out.put(CameraEvent(entity_id=eid, kind="online"))
        state = {ch: _flags(h, ch) for ch in h.channels}

        def pushed(ch: int) -> None:  # reolink-aio calls this, in the loop, after updating its states
            now = _flags(h, ch)
            for kind in _rising(state[ch], now):
                out.put_nowait(CameraEvent(entity_id=ids[ch], kind=kind))
            state[ch] = now

        for ch in h.channels:
            h.baichuan.register_callback(f"jarvis-{ch}", lambda ch=ch: pushed(ch), None, ch)
        try:
            await h.baichuan.subscribe_events()
            misses = 0
            while misses < _OFFLINE_AFTER:
                await asyncio.sleep(_CHECK_EVERY_S)
                misses = 0 if await _reachable(addr) else misses + 1
                if misses == 0:
                    await h.baichuan.check_subscribe_events()
        finally:
            for ch in h.channels:
                h.baichuan.unregister_callback(f"jarvis-{ch}")
            try:
                await asyncio.wait_for(h.baichuan.unsubscribe_events(), 5)
            except Exception:
                pass
            await _close(h)
        was_online = False
        for eid in ids.values():
            await out.put(CameraEvent(entity_id=eid, kind="offline"))


async def _close(h: Any) -> None:
    try:
        await asyncio.wait_for(h.logout(), 5)
    except Exception:
        pass


class ReolinkProtocol(IJarvisDeviceProtocol, IJarvisCamera):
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
                found.append(DiscoveredDevice(
                    entity_id=_entity_id(h, addr, ch),
                    name=name, domain="camera", protocol=self.protocol_name,
                    manufacturer="Reolink", model=h.camera_model(ch) or "",
                    local_ip=addr, mac_address=h.mac_address or None,
                    cloud_id=_cloud_id(addr, ch),
                    extra={"capabilities": _capabilities(h, ch)} if CameraCapabilities else {},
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
            sub = await h.get_rtsp_stream_source(ch, "sub") if url else None
        if not url:
            return None
        try:  # sub_url is SDK 0.23.0: the low-resolution stream Jarvis can watch continuously
            return LiveStream(url, sub_url=sub or None)
        except TypeError:  # an older SDK
            return LiveStream(url)

    def camera_capabilities(self, device: DiscoveredDevice) -> Any:
        # Read at scan time, while logged in; a device from elsewhere gets the plain camera.
        caps = (device.extra or {}).get("capabilities")
        return caps if isinstance(caps, CameraCapabilities) else CameraCapabilities(snapshot=True)

    async def get_snapshot(self, device: DiscoveredDevice) -> bytes | None:
        where = _parse_cloud_id(device.cloud_id)
        _, user, password = _secrets()
        if where is None:
            return None
        addr, ch = where
        # A doorbell press waits on this: ask for the picture straight after the login that send()
        # does, without get_host_data's full state read (1.4 s of the 3 s on a D340W).
        h = _host(addr, user, password)
        try:
            jpeg = await h.send([{}], {"cmd": "Snap", "channel": ch, "snapType": "main"},
                                expected_response_type="image/jpeg")
        finally:
            await _close(h)
        return jpeg if isinstance(jpeg, bytes) and jpeg[:2] == b"\xff\xd8" else None

    async def watch_events(self) -> AsyncIterator[Any]:
        hosts, user, password = _secrets()
        out: asyncio.Queue = asyncio.Queue()
        tasks = [asyncio.create_task(_watch(addr, user, password, out)) for addr in hosts]
        try:
            while True:
                yield await out.get()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
