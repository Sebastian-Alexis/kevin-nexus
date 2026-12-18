"""The virtual device against a real X display: every assertion is an effect observed on that display."""
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
from PIL import Image

from kevin.device import Device, DeviceError
from kevin.sim import chord

DISPLAY = ":78"
pytestmark = pytest.mark.skipif(not all(shutil.which(b) for b in ("Xvfb", "xdotool", "openbox", "import", "xterm")),
                                reason="needs Xvfb, xdotool, openbox, ImageMagick and xterm")


def pointer():
    out = subprocess.run(["xdotool", "getmouselocation"], env={**os.environ, "DISPLAY": DISPLAY},
                         capture_output=True, text=True).stdout
    return tuple(int(part.split(":")[1]) for part in out.split()[:2])


@pytest.fixture(scope="module")
def device():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "kevin.sim", "--port", str(port), "--display", DISPLAY])
    dev = Device(f"http://127.0.0.1:{port}")
    try:
        for _ in range(100):
            try:
                dev.health()
                break
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        else:
            raise RuntimeError("sim did not come up")
        yield dev
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_health_and_frame_match_the_hardware_shape(device):
    h = device.health()
    assert h["sim"] is True and h["usb"] == "configured" and h["signal"] is True
    assert h["resolution"] == [1280, 720]
    assert device.screenshot().size == (1280, 720)


def test_fractional_and_pixel_coordinates_land_on_the_same_scale(device):
    device.actions([{"type": "move", "x": 0.5, "y": 0.5}])
    assert pointer() == (640, 360)
    device.actions([{"type": "move", "x": 100, "y": 50, "width": 640, "height": 360}])
    assert pointer() == (200, 100)


def test_typed_text_and_enter_reach_the_focused_window(device, tmp_path):
    out = tmp_path / "typed.txt"
    term = subprocess.Popen(["xterm", "-geometry", "80x24+100+100"], env={**os.environ, "DISPLAY": DISPLAY})
    try:
        time.sleep(1.0)
        device.actions([{"type": "click", "x": 300, "y": 250, "width": 1280, "height": 720},
                        {"type": "type", "text": f"echo kevin-ok > {out}"}, {"type": "key", "combo": "enter"}])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not out.exists():
            time.sleep(0.05)
        assert out.read_text().strip() == "kevin-ok"
    finally:
        term.terminate()


def test_a_bad_action_stops_the_batch_and_names_its_index(device):
    with pytest.raises(DeviceError) as e:
        device.actions([{"type": "move", "x": 0.25, "y": 0.25}, {"type": "teleport"}, {"type": "move", "x": 0.9, "y": 0.9}])
    assert e.value.failed_index == 1
    assert pointer() == (320, 180)   # the first ran, the third did not


@pytest.mark.parametrize("combo, expected", [
    ("enter", "Return"), ("cmd+space", "super+space"), ("ctrl+shift+t", "ctrl+shift+t"), ("F5", "F5"),
    ("ctrl++", "ctrl+plus"), ("alt+f4", "alt+F4"),
])
def test_device_key_names_map_to_x_keys(combo, expected):
    assert chord(combo) == expected


def test_an_unknown_key_is_refused_rather_than_dropped():
    with pytest.raises(ValueError):
        chord("ctrl+hyperdrive")
