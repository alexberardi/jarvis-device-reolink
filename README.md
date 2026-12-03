# jarvis-device-reolink

Reolink cameras and doorbells in [Jarvis Automation](https://github.com/alexberardi/jarvis-server):
live view in the Jarvis app, straight from the camera over your network (no Reolink cloud).

## What it does

- **Discovers** the cameras at the addresses you give it: a camera, a doorbell, or an NVR
  (each NVR channel becomes its own camera).
- **Live view:** opening a camera in the app plays its main RTSP stream.
- **Online state** for each camera.

Not yet: doorbell presses, motion and person events, talk-back, PTZ, battery cameras (they have
no RTSP stream).

## Setup

1. Give each camera (or the NVR) a fixed address on your network.
2. Turn RTSP on: Reolink app → Settings → Network → Advanced → Server Settings (port 554).
3. Add a **Guest** (view-only) user on the camera for Jarvis. Reolink has no stream tokens, so
   the stream address Jarvis plays contains this user's password: give it one that can only watch.
4. In the Jarvis app, set **Camera addresses** (comma-separated), **Username** and **Password**,
   then scan for devices.

## Development

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install "jarvis-command-sdk @ git+https://github.com/alexberardi/jarvis-command-sdk@main" \
  "jarvis-developer-toolkit @ git+https://github.com/alexberardi/jarvis-developer-toolkit@main" \
  pytest reolink-aio==0.23.2
python -m pytest -q tests && jdt test .
```

Uses [reolink-aio](https://github.com/starkillerOG/reolink_aio) (MIT), the library behind Home
Assistant's Reolink integration.
