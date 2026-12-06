# jarvis-device-reolink

Reolink cameras and doorbells in [Jarvis Automation](https://github.com/alexberardi/jarvis-server):
live view in the Jarvis app, straight from the camera over your network (no Reolink cloud).

## What it does

- **Discovers** the cameras at the addresses you give it: a camera, a doorbell, or an NVR
  (each NVR channel becomes its own camera).
- **Live view:** opening a camera in the app plays its main RTSP stream.
- **Online state** for each camera.
- **Events** (on nodes with SDK 0.22+): doorbell presses, motion, and the camera's own person,
  vehicle, animal and package detections, pushed by the camera over its Baichuan port (9000)
  with one login per camera kept open; the camera going offline and coming back.
- **Snapshots** for notifications.

Not yet: chime mute, PTZ, battery cameras (they have no RTSP stream). Talk-back comes from Jarvis
itself over the stream (doorbells offer it to the Guest user).

Install it on an always-on node (the agent on the Jarvis server's machine is a good one): events
only arrive while that node runs. The doorbell keeps ringing its own chime regardless.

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
