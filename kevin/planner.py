"""The planner: one Fireworks Nexus Auto call per turn turns a screenshot into the next actions.

Nexus Auto (model id `auto`) picks the serving model per request. With only a Fireworks key it stays on
Fireworks-hosted open models, and the reply's `model` field says which one answered. The same model reads the
screen, decides, and gives pixel coordinates, so there is no separate grounding model and no local GPU.
"""
import base64
import io
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

BASE_URL = "https://api.fireworks.ai/inference/v1"

SYSTEM = """You operate a computer for a user. You see it only through the screenshot in each message, and you act \
only through its keyboard and mouse. Nothing is installed on that computer to help you.

The screenshot is {w}x{h} pixels. Every coordinate you give is a pixel position in this screenshot, with (0, 0) at \
the top left. Aim at the centre of the thing you want to hit.

Each turn, reply with one JSON object:
- "observe": what the screen shows now that matters for the task, in under 15 words.
- "actions": the actions to run now, in order. Use [] when there is nothing left to do.
- "done": true only when the screenshot shows the task is complete.
- "answer": when done and the task asked a question or asked you to report something, the answer read from the \
screen. Otherwise "".
- "fail": set only when the task cannot be done, with the reason.

Actions:
- {{"type": "click", "x": 0, "y": 0}}  optional "button": "right" or "middle", optional "count": 2 for a double click
- {{"type": "type", "text": "..."}}  types into whatever has keyboard focus
- {{"type": "key", "combo": "enter"}}  one key or chord: enter, esc, tab, backspace, delete, space, up, down, left, \
right, home, end, pageup, pagedown, f1-f12, or modifiers joined with +, such as ctrl+a, ctrl+shift+t, alt+f4, cmd+space
- {{"type": "scroll", "x": 0, "y": 0, "ticks": -3}}  negative scrolls down
- {{"type": "drag", "x": 0, "y": 0, "to_x": 0, "to_y": 0}}
- {{"type": "wait", "ms": 1000}}

How to work:
- You only see the screen again after your actions have run. Put several actions in one turn only when every \
target is visible right now and no action depends on what an earlier one reveals. After anything that opens a \
window, a menu or a page, end the turn and look.
- Text goes wherever keyboard focus is. Click the field you mean first unless the screenshot shows it already has \
focus.
- Never type into, click in or close a window the task does not involve.
- If the last turn changed nothing, do something different instead of repeating it.
- Judge "done" from what the screenshot shows, not from what you intended your actions to do."""

ACTION = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["click", "type", "key", "scroll", "drag", "wait"]},
        "x": {"type": "integer"}, "y": {"type": "integer"}, "to_x": {"type": "integer"}, "to_y": {"type": "integer"},
        "ticks": {"type": "integer"}, "ms": {"type": "integer"}, "count": {"type": "integer"},
        "text": {"type": "string"}, "combo": {"type": "string"}, "button": {"type": "string"},
    },
    "required": ["type"],
}
TURN_SCHEMA = {
    "type": "object",
    "properties": {"observe": {"type": "string"}, "actions": {"type": "array", "items": ACTION},
                   "done": {"type": "boolean"}, "answer": {"type": "string"}, "fail": {"type": "string"}},
    "required": ["observe", "actions", "done"],
}
GATE_SCHEMA = {
    "type": "object",
    "properties": {"field": {"type": "string"}, "fits": {"type": "boolean"}},
    "required": ["field", "fits"],
}
GATE = """Task given to a computer operator: {task}

The operator has just typed text and is about to press Enter. Look at the screenshot.
"field": name the input that holds the text cursor (for example "browser address bar", "terminal prompt", \
"chat message box", "search field", "document body"), or "none" if no input has focus.
"fits": true only if submitting text in that input is something this task calls for. A chat box, terminal or form \
that merely happened to have focus does not fit.
Reply with one JSON object."""


class PlannerError(RuntimeError):
    pass


@dataclass
class Turn:
    observe: str = ""
    actions: list = field(default_factory=list)
    done: bool = False
    answer: str = ""
    fail: str = ""
    model: str = ""
    seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0


def _image_part(image):
    buf = io.BytesIO()
    image.convert("RGB").save(buf, "JPEG", quality=80)
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()}}


def first_json(text):
    """The first JSON object in a reply; models sometimes wrap it in a code fence or add a sentence."""
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the reply")
    return json.JSONDecoder().raw_decode(text, start)[0]


class Planner:
    def __init__(self, api_key, base_url=BASE_URL, model="auto", timeout=60):
        self.key, self.base, self.model, self.timeout = api_key, base_url.rstrip("/"), model, timeout

    def _call(self, messages, schema, name, max_tokens):
        """One schema-constrained completion -> (parsed object, raw response). One retry on 5xx or unparsable text.
        `max_tokens` has to cover the serving model's reasoning as well as the JSON: open models reason first."""
        body = json.dumps({"model": self.model, "messages": messages, "max_tokens": max_tokens, "temperature": 0,
                           "response_format": {"type": "json_schema", "json_schema": {"name": name, "schema": schema}}}).encode()
        last = None
        for _ in range(2):
            req = urllib.request.Request(self.base + "/chat/completions", body,
                                         {"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.load(r)
                return first_json(data["choices"][0]["message"]["content"] or ""), data
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}"
                if e.code < 500:
                    break   # a 4xx will not improve on a second try
            except (ValueError, KeyError, IndexError, TypeError) as e:
                last = f"unusable reply: {e}"
            except (urllib.error.URLError, TimeoutError) as e:
                last = f"no reply: {e}"
        raise PlannerError(last)

    def plan(self, task, image, history):
        t0 = time.monotonic()
        text = f"Task: {task}"
        if history:
            text += "\n\nYour earlier turns, oldest first:\n" + "\n".join(history[-8:])
        obj, data = self._call(
            [{"role": "system", "content": SYSTEM.format(w=image.width, h=image.height)},
             {"role": "user", "content": [_image_part(image), {"type": "text", "text": text}]}],
            TURN_SCHEMA, "turn", 2000)
        usage = data.get("usage") or {}
        actions = [a for a in obj.get("actions") or [] if isinstance(a, dict)]
        return Turn(observe=str(obj.get("observe", "")), actions=actions, done=obj.get("done") is True,
                    answer=str(obj.get("answer") or ""), fail=str(obj.get("fail") or ""), model=str(data.get("model", "")),
                    seconds=time.monotonic() - t0, tokens_in=int(usage.get("prompt_tokens") or 0),
                    tokens_out=int(usage.get("completion_tokens") or 0))

    def gate(self, task, image):
        """Before Enter is pressed on typed text: does the focused input fit the task? -> (fits, field name).
        The typed text itself is not sent in words, so the question holds for passwords too."""
        obj, _ = self._call([{"role": "user", "content": [_image_part(image), {"type": "text", "text": GATE.format(task=task)}]}],
                            GATE_SCHEMA, "gate", 800)
        return obj.get("fits") is True, str(obj.get("field", ""))[:60]
