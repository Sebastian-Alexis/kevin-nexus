"""The rails in the agent loop, with a scripted planner and a recording device: no network, no display."""
import json

from PIL import Image

from kevin.agent import run, to_device
from kevin.device import DeviceError
from kevin.planner import Turn

import pytest


class FakeDevice:
    def __init__(self, health=None, fail_on=None):
        self.sent, self._health, self._fail_on = [], health or {"usb": "configured", "signal": True}, fail_on

    def health(self):
        return self._health

    def screenshot(self):
        return Image.new("RGB", (1280, 720), "white")

    def actions(self, actions):
        if self._fail_on and any(a["type"] == self._fail_on for a in actions):
            raise DeviceError("endpoint shut down", 0)
        self.sent.append(actions)
        return {"ok": True}


class FakePlanner:
    def __init__(self, turns, gate=(True, "search field")):
        self.turns, self.calls, self.gate_calls, self._gate = list(turns), 0, 0, gate

    def plan(self, task, image, history):
        self.calls += 1
        return self.turns.pop(0) if self.turns else Turn(observe="finished", done=True, answer="ok", model="m")

    def gate(self, task, image):
        self.gate_calls += 1
        return self._gate


def flat(device):
    return [a for batch in device.sent for a in batch]


def test_a_click_outside_the_picture_is_never_sent_and_the_run_goes_on():
    device = FakeDevice()
    planner = FakePlanner([Turn(observe="x", model="m", actions=[{"type": "click", "x": 5000, "y": 10}, {"type": "click", "x": 20, "y": 10}])])
    result = run("t", device, planner, log=lambda _: None)
    assert [(a["x"], a["y"]) for a in flat(device)] == [(20, 10)]
    assert result["done"] and "outside the 1280x720 screen" in result["steps"][0]


def test_typed_text_never_reaches_steps_log_or_run_folder(tmp_path):
    device, logged = FakeDevice(), []
    planner = FakePlanner([Turn(observe="login form", model="m", actions=[{"type": "click", "x": 9, "y": 9}, {"type": "type", "text": "hunter2-secret"}])])
    result = run("log in", device, planner, log=logged.append, save_dir=str(tmp_path))
    assert {"type": "type", "text": "hunter2-secret"} in flat(device)   # the computer still gets it
    for text in (json.dumps(result), "\n".join(logged), (tmp_path / "events.jsonl").read_text()):
        assert "hunter2" not in text
    assert "type <14 chars>" in result["steps"][0]


def test_stop_before_a_batch_releases_everything_and_sends_none_of_it():
    device = FakeDevice()
    stops = iter([False, True])   # clear at the top of the turn, set once the planner has answered
    planner = FakePlanner([Turn(observe="x", model="m", actions=[{"type": "type", "text": "rm -rf /"}])])
    result = run("t", device, planner, log=lambda _: None, should_stop=lambda: next(stops))
    assert device.sent == [[{"type": "release"}]]
    assert result["fail"] == "stopped" and not result["done"]


def test_enter_on_typed_text_is_held_when_the_focused_input_does_not_fit_the_task():
    device = FakeDevice()
    planner = FakePlanner([Turn(observe="x", model="m", actions=[{"type": "type", "text": "weather"}, {"type": "key", "combo": "enter"}])],
                          gate=(False, "chat message box"))
    result = run("search the web for weather", device, planner, log=lambda _: None)
    assert [a["type"] for a in flat(device)] == ["type"]
    assert "chat message box" in result["steps"][0]


def test_enter_goes_through_when_the_input_fits_and_is_not_checked_after_a_click():
    device = FakeDevice()
    planner = FakePlanner([Turn(observe="x", model="m", actions=[{"type": "type", "text": "ls"}, {"type": "key", "combo": "enter"}]),
                           Turn(observe="y", model="m", actions=[{"type": "click", "x": 5, "y": 5}, {"type": "key", "combo": "enter"}])])
    run("list files in the terminal", device, planner, log=lambda _: None)
    assert [a["type"] for a in flat(device)] == ["type", "key", "click", "key"]
    assert planner.gate_calls == 1   # only the Enter that would submit typed text


def test_a_screen_that_never_changes_ends_the_run_instead_of_using_every_turn():
    device = FakeDevice()   # every screenshot is the same white frame
    planner = FakePlanner([Turn(observe="black", model="m", actions=[{"type": "click", "x": 5, "y": 5}]) for _ in range(20)])
    result = run("t", device, planner, max_turns=20, log=lambda _: None)
    assert not result["done"] and "did not change" in result["fail"]
    assert result["turns"] == 4 and planner.calls == 4


def test_an_unattached_computer_fails_before_any_model_call():
    planner = FakePlanner([])
    result = run("t", FakeDevice(health={"usb": "not attached", "signal": True}), planner, log=lambda _: None)
    assert result["fail"] == "computer not attached: USB leg is down" and planner.calls == 0


def test_a_refused_batch_is_reported_to_the_planner_and_the_run_continues():
    device = FakeDevice(fail_on="drag")
    planner = FakePlanner([Turn(observe="x", model="m", actions=[{"type": "drag", "x": 1, "y": 1, "to_x": 9, "to_y": 9}])])
    result = run("t", device, planner, log=lambda _: None)
    assert result["done"] and "endpoint shut down" in result["steps"][0] and planner.calls == 2


@pytest.mark.parametrize("action", [{"type": "click", "x": 10}, {"type": "type", "text": ""}, {"type": "scroll", "x": 1, "y": 1, "ticks": 0},
                                    {"type": "launch_missiles"}, {"type": "click", "x": 1, "y": 1, "button": "fourth"}])
def test_malformed_planner_actions_are_rejected(action):
    with pytest.raises(ValueError):
        to_device(action, 1280, 720)
