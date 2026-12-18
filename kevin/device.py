"""Client for a KEVIN device (hardware or `kevin.sim`): the API in docs/device-api.md."""
import io
import json
import urllib.error
import urllib.request

from PIL import Image


class DeviceError(RuntimeError):
    """The device refused a batch. `failed_index` is the action it stopped at (earlier ones ran)."""

    def __init__(self, message, failed_index=None):
        super().__init__(message)
        self.failed_index = failed_index


class Device:
    def __init__(self, base_url, timeout=10):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def health(self):
        with urllib.request.urlopen(self.base + "/health", timeout=self.timeout) as r:
            return json.load(r)

    def screenshot(self):
        with urllib.request.urlopen(self.base + "/screenshot", timeout=self.timeout) as r:
            return Image.open(io.BytesIO(r.read())).convert("RGB")

    def actions(self, actions):
        req = urllib.request.Request(self.base + "/actions", json.dumps({"actions": actions}).encode(),
                                     {"Content-Type": "application/json"})
        try:
            # a batch may hold waits and paced drags: allow far longer than a plain request
            with urllib.request.urlopen(req, timeout=max(self.timeout, 60)) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            # the device says which action failed and why; a bare "Bad Request" hides both
            try:
                body = json.loads(e.read().decode())
            except ValueError:
                raise DeviceError(f"device returned HTTP {e.code}") from None
            raise DeviceError(str(body.get("error", f"HTTP {e.code}")), body.get("failed_index")) from None
