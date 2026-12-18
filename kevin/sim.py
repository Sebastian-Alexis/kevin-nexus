"""Virtual KEVIN device: the device API (docs/device-api.md) served from an X display.

The hardware device captures HDMI and types over USB. This one captures an Xvfb display and types with xdotool,
behind the same HTTP API, so the agent loop can be run, tested and benchmarked with no hardware attached.

    python -m kevin.sim --port 8080                 # starts its own 1280x720 desktop
    python -m kevin.sim --display :99 --no-desktop  # attach to a display that already exists
"""
import argparse
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEYS = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape", "tab": "Tab",
    "backspace": "BackSpace", "delete": "Delete", "space": "space", "up": "Up", "down": "Down",
    "left": "Left", "right": "Right", "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
    "insert": "Insert", "minus": "minus", "plus": "plus", "equal": "equal", "comma": "comma", "period": "period",
    "slash": "slash",
}
MODIFIERS = {"ctrl": "ctrl", "control": "ctrl", "shift": "shift", "alt": "alt", "option": "alt",
             "cmd": "super", "super": "super", "win": "super", "meta": "super"}
BUTTONS = {"left": "1", "middle": "2", "right": "3"}


def keysym(name):
    n = name.strip().lower()
    if n in KEYS:
        return KEYS[n]
    if len(n) > 1 and n[0] == "f" and n[1:].isdigit() and 1 <= int(n[1:]) <= 12:
        return "F" + n[1:]
    if len(name.strip()) == 1:
        return name.strip()
    raise ValueError(f"unknown key {name!r}")


def chord(combo):
    """`ctrl+shift+t` -> the xdotool spelling; an unknown name is an error, not a silently dropped key."""
    flat = combo.replace(" ", "")
    names = [p for p in flat.split("+") if p] + (["plus"] if flat.endswith("+") else [])
    if not names:
        raise ValueError(f"empty key combo {combo!r}")
    *mods, key = names
    for m in mods:
        if m.lower() not in MODIFIERS:
            raise ValueError(f"unknown modifier {m!r} in {combo!r}")
    last = MODIFIERS[key.lower()] if key.lower() in MODIFIERS else keysym(key)
    return "+".join([MODIFIERS[m.lower()] for m in mods] + [last])


def _xdo(display, *args):
    r = subprocess.run(["xdotool", *args], env={**os.environ, "DISPLAY": display}, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"xdotool {args[0]}: {r.stderr.strip() or r.returncode}")
    return r.stdout


def _point(a, kx, ky, screen):
    """Device coordinates: a 0..1 fraction of the screen, or pixels of an image `width` x `height`."""
    w, h = a.get("width"), a.get("height")
    x, y = float(a[kx]), float(a[ky])
    fx, fy = (x / w, y / h) if w and h else (x, y)
    return (min(max(round(fx * screen[0]), 0), screen[0] - 1), min(max(round(fy * screen[1]), 0), screen[1] - 1))


def _paced(display, p0, p1, steps):
    for i in range(1, steps + 1):
        _xdo(display, "mousemove", str(p0[0] + (p1[0] - p0[0]) * i // steps), str(p0[1] + (p1[1] - p0[1]) * i // steps))
        time.sleep(0.016)


def run_action(a, display, screen):
    t = a.get("type")
    button = BUTTONS.get(a.get("button", "left"))
    if button is None:
        raise ValueError(f"unknown button {a.get('button')!r}")
    if t == "move":
        _xdo(display, "mousemove", *map(str, _point(a, "x", "y", screen)))
    elif t == "click":
        if "x" in a:
            _xdo(display, "mousemove", *map(str, _point(a, "x", "y", screen)))
            time.sleep(0.02)
        mods = [MODIFIERS[m.lower()] for m in a.get("modifiers", [])]
        for m in mods:
            _xdo(display, "keydown", m)
        try:
            _xdo(display, "click", "--repeat", str(int(a.get("count", 1))), "--delay", "60", button)
        finally:
            for m in reversed(mods):
                _xdo(display, "keyup", m)
    elif t == "drag":
        p0, p1 = _point(a, "x", "y", screen), _point(a, "to_x", "to_y", screen)
        _xdo(display, "mousemove", *map(str, p0))
        time.sleep(0.05)
        _xdo(display, "mousedown", button)
        try:
            time.sleep(float(a.get("hold_ms", 120)) / 1000)
            _paced(display, p0, p1, int(a.get("steps", 24)))
            time.sleep(0.1)
        finally:
            _xdo(display, "mouseup", button)
    elif t == "mouse_down":
        _xdo(display, "mousedown", button)
    elif t == "mouse_up":
        _xdo(display, "mouseup", button)
    elif t == "glide":
        _paced(display, _point(a, "x", "y", screen), _point(a, "to_x", "to_y", screen), int(a.get("steps", 24)))
    elif t == "scroll":
        if "x" in a:
            _xdo(display, "mousemove", *map(str, _point(a, "x", "y", screen)))
        ticks = int(a["ticks"])
        if ticks:
            _xdo(display, "click", "--repeat", str(abs(ticks)), "--delay", "30", "4" if ticks > 0 else "5")
    elif t == "type":
        for i, line in enumerate(str(a["text"]).split("\n")):
            if i:
                _xdo(display, "key", "Return")
            if line:
                _xdo(display, "type", "--delay", "12", "--", line)
    elif t == "key":
        _xdo(display, "key", chord(str(a["combo"])))
    elif t == "release":
        for m in ("ctrl", "shift", "alt", "super"):
            _xdo(display, "keyup", m)
        for b in ("1", "2", "3"):
            _xdo(display, "mouseup", b)
    elif t == "wait":
        time.sleep(int(a["ms"]) / 1000)
    else:
        raise ValueError(f"unknown action type {t!r}")


def grab(display):
    r = subprocess.run(["import", "-display", display, "-window", "root", "-quality", "80", "jpeg:-"],
                       capture_output=True)
    if r.returncode or not r.stdout:
        raise RuntimeError(f"screen capture failed: {r.stderr.decode().strip()}")
    return r.stdout


def start_desktop(display, size):
    """An X server with a window manager on `display`; returns the processes to stop."""
    xvfb = subprocess.Popen(["Xvfb", display, "-screen", "0", f"{size[0]}x{size[1]}x24", "-nolisten", "tcp", "-noreset"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 10
    while True:
        if xvfb.poll() is not None:
            raise RuntimeError(f"Xvfb did not start on {display} (is the display already in use?)")
        try:
            _xdo(display, "getdisplaygeometry")
            break
        except RuntimeError:
            if time.monotonic() > deadline:
                xvfb.kill()
                raise RuntimeError(f"Xvfb on {display} never answered") from None
            time.sleep(0.1)
    env = {**os.environ, "DISPLAY": display}
    wm = subprocess.Popen(["openbox"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    subprocess.run(["xsetroot", "-solid", "#2e3440"], env=env, check=False)   # after the WM, which resets the root
    return [wm, xvfb]


def make_handler(display, boot_id):
    lock = threading.Lock()   # one batch at a time: two clients must not interleave keystrokes

    def screen():
        return tuple(int(v) for v in _xdo(display, "getdisplaygeometry").split())

    class Handler(BaseHTTPRequestHandler):
        server_version = "kevin-sim/0.1"

        def log_message(self, *a):
            pass

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._json(200, {"ok": True, "hid": True, "usb": "configured", "video": True, "signal": True,
                                 "resolution": list(screen()), "fps": 0, "boot_id": boot_id, "sim": True})
            elif self.path.startswith("/screenshot"):
                try:
                    jpg = grab(display)
                except RuntimeError as e:
                    return self._json(503, {"error": str(e)})
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.end_headers()
                self.wfile.write(jpg)
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/actions":
                return self._json(404, {"error": "not found"})
            try:
                actions = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["actions"]
                if not isinstance(actions, list):
                    raise ValueError("actions must be a list")
            except (ValueError, KeyError, TypeError) as e:
                return self._json(400, {"error": f"bad request: {e}"})
            t0 = time.monotonic()
            with lock:
                size = screen()
                for i, a in enumerate(actions):
                    try:
                        run_action(a, display, size)
                    except (ValueError, KeyError, TypeError, RuntimeError) as e:
                        return self._json(400, {"error": str(e) if not isinstance(e, KeyError) else f"missing field {e}",
                                                "failed_index": i})
            self._json(200, {"ok": True, "count": len(actions), "ms": round((time.monotonic() - t0) * 1000, 1)})

    return Handler


def serve(port, bind, display, size, desktop=True):
    procs = start_desktop(display, size) if desktop else []
    httpd = ThreadingHTTPServer((bind, port), make_handler(display, uuid.uuid4().hex))

    def stop(*_):
        raise KeyboardInterrupt
    if threading.current_thread() is threading.main_thread():   # so `kill` cleans up the desktop like Ctrl-C does
        signal.signal(signal.SIGTERM, stop)
    print(f"kevin.sim: device API on http://{bind}:{port} (display {display})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        for p in procs:
            p.terminate()


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--display", default=":77")
    p.add_argument("--size", default="1280x720", help="WxH of the desktop it starts (the hardware captures 1280x720)")
    p.add_argument("--no-desktop", action="store_true", help="attach to an existing display instead of starting Xvfb")
    a = p.parse_args()
    serve(a.port, a.bind, a.display, tuple(int(v) for v in a.size.lower().split("x")), desktop=not a.no_desktop)


if __name__ == "__main__":
    main()
