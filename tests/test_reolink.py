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

    async def get_rtsp_stream_source(self, ch, stream=None):
        assert stream == "main"
        return f"rtsp://jarvis:pw@{self.addr}:554/h264Preview_{ch + 1:02d}_main"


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
    assert asyncio.run(reo.ReolinkProtocol().get_live_stream(_dev(None))) is None


def test_controls_are_refused():
    r = asyncio.run(reo.ReolinkProtocol().control(_dev("10.0.0.50#0"), "turn_on"))
    assert not r.success
