"""Discovery, state and live view against a fake reolink_aio Host (no network)."""

import asyncio

import pytest
from jarvis_command_sdk import DiscoveredDevice

from device_families.reolink import protocol as reo

SECRETS = {"REOLINK_HOSTS": "10.0.0.50, 10.0.0.60 ,10.0.0.99", "REOLINK_USERNAME": "jarvis",
           "REOLINK_PASSWORD": "pw"}


class FakeHost:
    """A doorbell at .50, a two-channel NVR at .60; .99 is unreachable."""

    logouts = 0

    def __init__(self, addr, user, password):
        self.addr = addr
        if addr == "10.0.0.50":
            self.channels, self.is_nvr, self.uid, self.mac_address = [0], False, "95270000ABCD", "ec:71:db:00:00:01"
            self._names, self._online = ["Front Door"], [True]
        else:
            self.channels, self.is_nvr, self.uid, self.mac_address = [0, 1], True, "NVRUID", "ec:71:db:00:00:02"
            self._names, self._online = ["Driveway", "Backyard"], [True, False]

    async def get_host_data(self):
        if self.addr == "10.0.0.99":
            raise ConnectionError("unreachable")

    async def logout(self):
        FakeHost.logouts += 1

    def camera_name(self, ch):
        return self._names[ch]

    def camera_model(self, ch):
        return "Reolink Video Doorbell PoE" if not self.is_nvr else "RLC-810A"

    def camera_uid(self, ch):
        return f"CAMUID{ch}"

    def camera_online(self, ch):
        return self._online[ch]

    # Camera abilities and events: .50 is a doorbell with person detection.
    def is_doorbell(self, ch):
        return not self.is_nvr

    def supported(self, ch, cap):
        return cap == "two_way_audio" and not self.is_nvr

    def ai_supported_types(self, ch):
        return ["people", "vehicle"] if not self.is_nvr else []

    visitor = motion = person = False

    def visitor_detected(self, ch):
        return self.visitor

    def motion_detected(self, ch):
        return self.motion

    def ai_detected(self, ch, t):
        return self.person if t == "people" else False

    async def send(self, body, param, expected_response_type="json"):
        assert param == {"cmd": "Snap", "channel": 0, "snapType": "main"} and expected_response_type == "image/jpeg"
        return b"\xff\xd8" + self.addr.encode()

    async def get_rtsp_stream_source(self, ch, stream=None):
        assert stream in ("main", "sub")
        return f"rtsp://jarvis:pw@{self.addr}:554/h264Preview_{ch + 1:02d}_{stream}"


class FakeBaichuan:
    def __init__(self):
        self.callbacks, self.subscribed = {}, False

    def register_callback(self, cid, cb, cmd_id=None, channel=None):
        self.callbacks[cid] = cb

    def unregister_callback(self, cid):
        self.callbacks.pop(cid, None)

    async def subscribe_events(self):
        self.subscribed = True

    async def check_subscribe_events(self):
        pass

    async def unsubscribe_events(self):
        self.subscribed = False


FakeHost.baichuan = None


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    monkeypatch.setattr(reo._storage, "get_secret", lambda k: SECRETS.get(k))
    monkeypatch.setattr(reo, "_host", FakeHost)
    FakeHost.logouts = 0


def _dev(cloud_id):
    return DiscoveredDevice(name="x", domain="camera", manufacturer="Reolink", model="", protocol="reolink",
                            entity_id="camera.x", cloud_id=cloud_id)


def test_discover_every_channel_and_skips_unreachable():
    found = asyncio.run(reo.ReolinkProtocol().discover())
    assert [(d.name, d.cloud_id, d.entity_id) for d in found] == [
        ("Front Door", "10.0.0.50#0", "camera.reolink_95270000abcd_0"),
        ("Driveway", "10.0.0.60#0", "camera.reolink_camuid0_0"),
        ("Backyard", "10.0.0.60#1", "camera.reolink_camuid1_1"),
    ]
    assert all(d.domain == "camera" and d.local_ip for d in found)
    assert FakeHost.logouts == 3  # every session logs out, the failed one too


def test_discover_without_settings_finds_nothing(monkeypatch):
    monkeypatch.setattr(reo._storage, "get_secret", lambda k: None)
    assert asyncio.run(reo.ReolinkProtocol().discover()) == []


def test_state():
    p = reo.ReolinkProtocol()
    assert asyncio.run(p.get_state(_dev("10.0.0.60#0"))) == {"state": "online", "online": True}
    assert asyncio.run(p.get_state(_dev("10.0.0.60#1"))) == {"state": "offline", "online": False}
    off = asyncio.run(p.get_state(_dev("10.0.0.99#0")))
    assert off["online"] is False and off["state"] == "offline"
    assert "error" in asyncio.run(p.get_state(_dev("garbage")))


def test_live_stream_is_the_main_rtsp_stream():
    s = asyncio.run(reo.ReolinkProtocol().get_live_stream(_dev("10.0.0.60#1")))
    assert s.url == "rtsp://jarvis:pw@10.0.0.60:554/h264Preview_02_main"
    if "sub_url" in reo.LiveStream.__dataclass_fields__:  # SDK 0.23.0
        assert s.sub_url == "rtsp://jarvis:pw@10.0.0.60:554/h264Preview_02_sub"
    assert asyncio.run(reo.ReolinkProtocol().get_live_stream(_dev(None))) is None


def test_controls_are_refused():
    r = asyncio.run(reo.ReolinkProtocol().control(_dev("10.0.0.50#0"), "turn_on"))
    assert not r.success


def test_scan_reports_camera_capabilities():
    p = reo.ReolinkProtocol()
    door, drive, _ = asyncio.run(p.discover())
    assert p.camera_capabilities(door).to_dict() == {
        "doorbell": True, "talk": True, "snapshot": True, "chime_mute": False,
        "events": ["motion", "offline", "online", "person", "ring", "vehicle"]}
    assert p.camera_capabilities(drive).doorbell is False
    assert p.camera_capabilities(_dev("10.0.0.50#0")).snapshot  # not from a scan: the plain camera


def test_snapshot_without_reading_the_whole_camera(monkeypatch):
    async def slow(self):
        raise AssertionError("a snapshot mustn't read the whole camera (get_host_data)")

    monkeypatch.setattr(FakeHost, "get_host_data", slow)
    assert asyncio.run(reo.ReolinkProtocol().get_snapshot(_dev("10.0.0.50#0"))) == b"\xff\xd810.0.0.50"
    assert FakeHost.logouts == 1  # the session is logged out
    assert asyncio.run(reo.ReolinkProtocol().get_snapshot(_dev(None))) is None


def test_rising_edges_only():
    assert reo._rising({"ring": False, "motion": True}, {"ring": True, "motion": True}) == ["ring"]
    assert reo._rising({"ring": True}, {"ring": True}) == []


def test_watch_events_reports_presses_and_detections_once(monkeypatch):
    """A press and a person arrive as pushes: one event each, however many pushes repeat the state;
    the session is subscribed while watched and logged out when the watcher stops."""
    monkeypatch.setattr(reo._storage, "get_secret", lambda k: {**SECRETS, "REOLINK_HOSTS": "10.0.0.50"}.get(k))
    made = []

    def host(addr, user, password):
        h = FakeHost(addr, user, password)
        h.baichuan = FakeBaichuan()
        made.append(h)
        return h

    monkeypatch.setattr(reo, "_host", host)
    monkeypatch.setattr(reo, "_reachable", lambda addr: asyncio.sleep(0, True))

    async def run():
        gen = reo.ReolinkProtocol().watch_events()
        first = asyncio.ensure_future(gen.__anext__())
        while not (made and made[0].baichuan.subscribed):
            await asyncio.sleep(0)
        h, push = made[0], made[0].baichuan.callbacks["jarvis-0"]
        h.visitor = True
        push(); push()  # the camera repeats the state: still one press
        ring = await first
        h.visitor, h.person = False, True
        push()
        person = await gen.__anext__()
        await gen.aclose()
        return h, ring, person

    h, ring, person = asyncio.run(run())
    assert (ring.kind, ring.entity_id) == ("ring", "camera.reolink_95270000abcd_0")
    assert person.kind == "person"
    assert not h.baichuan.subscribed and FakeHost.logouts == 1 and not h.baichuan.callbacks
