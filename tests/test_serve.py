"""The HTTP front end: one run at a time, a streamed result, and a client that vanishes stops the computer."""
import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from kevin.serve import Service, make_handler


class SlowService(Service):
    """A run that reports one step, then keeps 'working' until told to stop."""

    def __init__(self):
        self.lock, self._stop, self.device = threading.Lock(), threading.Event(), None

    def run(self, task, max_turns=30, log=lambda line: None):
        if not self.lock.acquire(blocking=False):
            raise BlockingIOError("busy")
        try:
            self._stop.clear()
            log("turn 1: looking")
            stopped = self._stop.wait(timeout=10)
            return {"done": not stopped, "fail": "stopped" if stopped else None, "text": "", "turns": 1, "seconds": 0,
                    "steps": ["turn 1: looking"], "models": {}}
        finally:
            self.lock.release()


@pytest.fixture
def server():
    service = SlowService()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield service, httpd.server_address[1]
    service.stop()
    httpd.shutdown()


def start_run(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", "/run", json.dumps({"task": "anything"}), {"Content-Type": "application/json"})
    return conn, conn.getresponse()


def test_a_second_run_is_refused_while_one_is_going(server):
    service, port = server
    first, response = start_run(port)
    assert json.loads(response.readline())["step"] == "turn 1: looking"
    _, second = start_run(port)
    assert second.status == 409
    first.close()


def test_stop_ends_the_stream_with_the_result_line(server):
    service, port = server
    conn, response = start_run(port)
    response.readline()
    stop = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    stop.request("POST", "/stop")
    assert json.loads(stop.getresponse().read()) == {"stopping": True}
    lines = [json.loads(line) for line in response.read().decode().splitlines() if line.strip()]
    assert lines[-1]["fail"] == "stopped" and lines[-1]["done"] is False


def test_a_client_that_disconnects_stops_the_run(server):
    service, port = server
    conn, response = start_run(port)
    response.readline()
    assert service.busy
    response.close()
    conn.close()
    deadline = time.monotonic() + 5   # noticed on the next heartbeat write
    while service.busy and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not service.busy


def test_a_run_without_a_task_is_a_400(server):
    _, port = server
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/run", "{}")
    assert conn.getresponse().status == 400
