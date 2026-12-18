"""KEVIN as a service: hand it a task in words, get back the answer and every step.

    python -m kevin.serve --device http://127.0.0.1:8080 --port 8090          # HTTP
    python -m kevin.serve --device http://127.0.0.1:8080 --mcp                # MCP over stdio
    python -m kevin.serve --device http://127.0.0.1:8080 --mcp --port 8090    # MCP over streamable HTTP at /mcp

HTTP:
    POST /run  {"task": "...", "max_turns": 30}   one JSON line per step while it works, then the result line
    POST /stop                                    the run halts before its next action
    GET  /health                                  the device's health plus {"busy": bool}

One computer, one run at a time: a second /run while one is going gets 409.
"""
import argparse
import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .agent import run
from .device import Device
from .planner import Planner


class Service:
    """The one agent loop this process may run, with its stop switch."""

    def __init__(self, device_url, api_key, runs_dir=None):
        self.device, self.planner, self.runs_dir = Device(device_url), Planner(api_key), runs_dir
        self.lock, self._stop = threading.Lock(), threading.Event()

    @property
    def busy(self):
        return self.lock.locked()

    def stop(self):
        self._stop.set()

    def run(self, task, max_turns=30, log=lambda line: None):
        """Raises BlockingIOError when a run is already going."""
        if not self.lock.acquire(blocking=False):
            raise BlockingIOError("a run is already in progress on this computer")
        try:
            self._stop.clear()
            save = os.path.join(self.runs_dir, time.strftime("%Y%m%d-%H%M%S")) if self.runs_dir else None
            return run(task, self.device, self.planner, max_turns=max_turns, log=log,
                       should_stop=self._stop.is_set, save_dir=save)
        finally:
            self.lock.release()


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        server_version = "kevin/0.1"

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
            if self.path != "/health":
                return self._json(404, {"error": "not found"})
            try:
                self._json(200, {**service.device.health(), "busy": service.busy})
            except OSError as e:
                self._json(503, {"error": f"device unreachable: {e}", "busy": service.busy})

        def do_POST(self):
            if self.path == "/stop":
                service.stop()
                return self._json(200, {"stopping": True})
            if self.path != "/run":
                return self._json(404, {"error": "not found"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                task = str(body.get("task", "")).strip()
                max_turns = int(body.get("max_turns", 30))
            except (ValueError, AttributeError):
                return self._json(400, {"error": "body must be JSON"})
            if not task:
                return self._json(400, {"error": "task required"})
            if service.busy:
                return self._json(409, {"error": "a run is already in progress on this computer"})

            lines, box = queue.Queue(), {}

            def work():
                try:
                    box["result"] = service.run(task, max_turns, log=lines.put)
                except Exception as e:   # the client must get a final line whatever went wrong
                    box["result"] = {"done": False, "fail": f"{type(e).__name__}: {e}", "text": "", "turns": 0,
                                     "seconds": 0, "steps": [], "models": {}}
            worker = threading.Thread(target=work, daemon=True)
            worker.start()

            # no Content-Length: the body is the stream, ended by closing the connection
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while worker.is_alive() or not lines.empty():
                    try:
                        out = json.dumps({"step": lines.get(timeout=1.0)}) + "\n"
                    except queue.Empty:
                        out = "\n"   # heartbeat: a write to a dead socket is how a vanished client is noticed
                    self.wfile.write(out.encode())
                    self.wfile.flush()
                self.wfile.write((json.dumps(box["result"]) + "\n").encode())
            except (BrokenPipeError, ConnectionResetError):
                service.stop()   # nobody is listening any more: do not keep driving their computer
                worker.join()

    return Handler


def serve_http(service, bind, port):
    httpd = ThreadingHTTPServer((bind, port), make_handler(service))
    print(f"kevin: POST http://{bind}:{port}/run", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
        httpd.server_close()


def serve_mcp(service, bind, port):
    """MCP tools `run`, `stop`, `screenshot`. Needs the optional dependency: pip install 'kevin-nexus[mcp]'."""
    import asyncio
    import base64
    import io

    from mcp.server.fastmcp import Context, FastMCP
    from mcp.types import ImageContent, TextContent

    mcp = FastMCP("kevin", host=bind, port=port or 8090, stateless_http=True)

    def frame():
        buf = io.BytesIO()
        service.device.screenshot().save(buf, "JPEG", quality=75)
        return ImageContent(type="image", data=base64.b64encode(buf.getvalue()).decode(), mimeType="image/jpeg")

    @mcp.tool(description="Do a whole task on the computer KEVIN is plugged into and return the result. KEVIN looks at "
              "the screen and uses the keyboard and mouse itself; nothing is installed on that computer. Give the "
              "task in plain words, including anything it should report back. Returns the answer, the steps taken "
              "and the final screenshot.")
    async def run(task: str, ctx: Context, max_turns: int = 30) -> list:
        loop = asyncio.get_running_loop()

        def log(line):
            asyncio.run_coroutine_threadsafe(ctx.info(line[:400]), loop)
        try:
            r = await asyncio.to_thread(service.run, task, max_turns, log)
        except BlockingIOError as e:
            return [TextContent(type="text", text=f"not started: {e}")]
        head = "done" if r["done"] else f"not done: {r['fail']}"
        text = f"{head} in {r['turns']} turns, {r['seconds']} s\n\n{r['text']}\n\nsteps:\n" + "\n".join(r["steps"])
        try:
            return [TextContent(type="text", text=text), await asyncio.to_thread(frame)]
        except OSError:
            return [TextContent(type="text", text=text)]

    @mcp.tool(description="Stop the task KEVIN is running. It halts before its next action and releases all keys.")
    def stop() -> str:
        service.stop()
        return "stopping"

    @mcp.tool(description="The computer's screen right now, without touching it.")
    def screenshot() -> list:
        return [frame()]

    mcp.run(transport="streamable-http" if port else "stdio")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--device", default=os.environ.get("KEVIN_DEVICE", "http://127.0.0.1:8080"))
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=None, help="HTTP port (default 8090); with --mcp, serve MCP over HTTP here")
    p.add_argument("--mcp", action="store_true", help="serve MCP instead of the plain HTTP API")
    p.add_argument("--runs-dir", default="runs", help="per-run frames and events.jsonl ('' to keep nothing)")
    p.add_argument("--key-file", default="~/.config/fireworks/key")
    a = p.parse_args()
    key = os.environ.get("FIREWORKS_API_KEY") or open(os.path.expanduser(a.key_file)).readline().strip()
    service = Service(a.device, key, a.runs_dir or None)
    if a.mcp:
        serve_mcp(service, a.bind, a.port)
    else:
        serve_http(service, a.bind, a.port or 8090)


if __name__ == "__main__":
    main()
