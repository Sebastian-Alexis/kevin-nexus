"""The agent loop: look at the screen, ask the planner, act through the device, wait for the screen to settle.

The rails live here, between the model and the keyboard:
- an action aimed outside the picture is never sent;
- Enter on freshly typed text is held until a second look confirms the text sits in an input the task calls for;
- a stop request is honoured before every turn and before every batch, and releases all keys and buttons;
- typed text never reaches the log, the step list or the run folder;
- a screen that stays pixel-identical while actions are sent ends the run instead of using up its turns.
"""
import json
import os
import time

from PIL import ImageChops

from .device import DeviceError
from .planner import PlannerError

ENTER = {"enter", "return"}
DEAD_TURNS = 4   # turns of actions with a pixel-identical screen before the run gives up


def describe(a):
    """One action as a short log string. Typed text is replaced by its length: it may be a password."""
    t = a.get("type")
    if t == "type":
        return f"type <{len(str(a.get('text', '')))} chars>"
    if t == "key":
        return f"key {a.get('combo')}"
    if t == "click":
        extra = "".join(f" {k}={a[k]}" for k in ("button", "count") if a.get(k) not in (None, "left", 1))
        return f"click ({a.get('x')},{a.get('y')}){extra}"
    if t == "scroll":
        return f"scroll {a.get('ticks')} at ({a.get('x')},{a.get('y')})"
    if t == "drag":
        return f"drag ({a.get('x')},{a.get('y')})->({a.get('to_x')},{a.get('to_y')})"
    if t == "wait":
        return f"wait {a.get('ms')}ms"
    return str(t)


def to_device(a, w, h):
    """A planner action (pixels of the w x h screenshot) -> a device action, or ValueError saying why not."""
    def point(kx, ky):
        x, y = a.get(kx), a.get(ky)
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            raise ValueError(f"needs {kx} and {ky}")
        if not (0 <= x < w and 0 <= y < h):
            raise ValueError(f"({x},{y}) is outside the {w}x{h} screen")
        return {kx: x, ky: y}

    t = a.get("type")
    if t == "click":
        if a.get("button", "left") not in ("left", "right", "middle"):
            raise ValueError(f"unknown button {a.get('button')!r}")
        return {"type": "click", **point("x", "y"), "width": w, "height": h, "button": a.get("button", "left"),
                "count": min(max(int(a.get("count") or 1), 1), 3)}
    if t == "scroll":
        if not isinstance(a.get("ticks"), int) or a["ticks"] == 0:
            raise ValueError("needs non-zero ticks")
        return {"type": "scroll", **point("x", "y"), "width": w, "height": h, "ticks": max(min(a["ticks"], 30), -30)}
    if t == "drag":
        return {"type": "drag", **point("x", "y"), **point("to_x", "to_y"), "width": w, "height": h}
    if t == "type":
        if not isinstance(a.get("text"), str) or not a["text"]:
            raise ValueError("needs text")
        return {"type": "type", "text": a["text"]}
    if t == "key":
        if not isinstance(a.get("combo"), str) or not a["combo"].strip():
            raise ValueError("needs combo")
        return {"type": "key", "combo": a["combo"].strip()}
    if t == "wait":
        return {"type": "wait", "ms": max(min(int(a.get("ms") or 500), 5000), 0)}
    raise ValueError(f"unknown action type {t!r}")


def same(a, b, tolerance=0.01):
    """Two frames show the same screen: under 1% of a 160x90 thumbnail changed (a blinking cursor does not count)."""
    diff = ImageChops.difference(a.convert("L").resize((160, 90)), b.convert("L").resize((160, 90)))
    changed = sum(diff.histogram()[25:])
    return changed < tolerance * 160 * 90


def identical(a, b):
    """Not one pixel differs. Stricter than `same` on purpose: a single typed character is real progress."""
    return a.size == b.size and ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox() is None


def settle(device, timeout=2.5, interval=0.15):
    """The frame once the screen has stopped changing (or after `timeout`): what the next turn should look at."""
    prev = device.screenshot()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(interval)
        cur = device.screenshot()
        if same(prev, cur):
            return cur
        prev = cur
    return prev


def run(task, device, planner, max_turns=30, log=print, should_stop=lambda: False, save_dir=None, gate=True):
    t0 = time.monotonic()
    steps, history, models = [], [], {}

    def say(line):
        steps.append(line)
        log(line)

    def result(done, fail=None, text="", turns=0):
        return {"done": done, "fail": fail, "text": text, "turns": turns, "seconds": round(time.monotonic() - t0, 1),
                "steps": steps, "models": models}

    def stopped(turns):
        try:
            device.actions([{"type": "release"}])
        except (DeviceError, OSError):
            pass
        say("stopped: keys and buttons released")
        return result(False, "stopped", turns=turns)

    try:
        health = device.health()
    except OSError as e:
        return result(False, f"device unreachable: {e}")
    if health.get("usb") != "configured":
        return result(False, "computer not attached: USB leg is down")
    if not health.get("signal"):
        return result(False, "no video from the computer")
    if save_dir:
        os.makedirs(save_dir, exist_ok=True)

    frame, typed_pending, idle, dead = None, False, 0, 0
    for turn in range(1, max_turns + 1):
        if should_stop():
            return stopped(turn - 1)
        frame = frame or device.screenshot()
        w, h = frame.size
        try:
            t = planner.plan(task, frame, history)
        except PlannerError as e:
            say(f"turn {turn}: planner failed: {e}")
            return result(False, f"planner: {e}", turns=turn - 1)
        models[t.model] = models.get(t.model, 0) + 1
        if save_dir:
            frame.save(os.path.join(save_dir, f"turn{turn:02d}.jpg"), quality=80)

        batch, shown, notes = [], [], []
        for a in t.actions:
            try:
                batch.append(to_device(a, w, h))
                shown.append(describe(a))
            except (ValueError, TypeError) as e:
                notes.append(f"refused {describe(a)}: {e}")

        sent = 0
        if batch:
            if should_stop():
                return stopped(turn - 1)
            start = 0
            try:
                for i, a in enumerate(batch):
                    if a["type"] == "type":
                        typed_pending = True
                    elif a["type"] in ("click", "drag"):
                        typed_pending = False
                    elif a["type"] == "key" and a["combo"].lower() in ENTER and typed_pending:
                        if gate:
                            if i > start:
                                device.actions(batch[start:i])
                                sent, start = i, i
                            fits, where = planner.gate(task, settle(device, timeout=1.0))
                            if not fits:
                                notes.append(f'Enter was not pressed: the text is in "{where}", which this task does not call for')
                                batch = batch[:i]
                                break
                        typed_pending = False
                if batch[start:]:
                    device.actions(batch[start:])
                    sent = len(batch)
            except DeviceError as e:
                at = start + e.failed_index if e.failed_index is not None else None
                notes.append(f"the computer refused {shown[at] if at is not None and at < len(shown) else 'an action'}: {e}; later actions did not run")
                sent = at or sent
            except PlannerError as e:
                notes.append(f"Enter was not pressed: the check before it failed ({e})")

        did = "; ".join(shown[:sent]) or "nothing"
        line = f"turn {turn}: {t.model} {t.seconds:.1f}s | {t.observe} -> {did}" + "".join(f" | {n}" for n in notes)
        say(line)
        history.append(f"{turn}. saw: {t.observe} | did: {did}" + "".join(f" | {n}" for n in notes))
        if save_dir:
            with open(os.path.join(save_dir, "events.jsonl"), "a") as f:
                f.write(json.dumps({"t": time.time(), "turn": turn, "model": t.model, "seconds": round(t.seconds, 2),
                                    "tokens_in": t.tokens_in, "tokens_out": t.tokens_out, "observe": t.observe,
                                    "actions": shown[:sent], "notes": notes, "done": t.done}) + "\n")

        if t.fail and not batch:
            return result(False, t.fail, turns=turn)
        if t.done and not batch:
            return result(True, text=t.answer, turns=turn)
        if not batch:
            idle += 1
            if idle >= 2:
                return result(False, "the planner stopped acting without finishing", turns=turn)
            history[-1] += " | you gave no actions and did not set done"
        else:
            idle = 0
        before, frame = frame, settle(device) if sent else None
        if sent and identical(before, frame):
            dead += 1
            if dead >= DEAD_TURNS:
                return result(False, f"the screen did not change at all over {DEAD_TURNS} turns of actions: "
                                     "the computer is not responding to input, or shows nothing", turns=turn)
            history[-1] += " | the screen did not change at all after these actions"
        elif sent:
            dead = 0
    return result(False, "max turns reached", turns=max_turns)
