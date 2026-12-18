# KEVIN on Nexus

**KEVIN gives an AI agent a keyboard, a mouse and a monitor on any computer.** A small device plugs into the
computer's display and USB ports; the computer sees ordinary peripherals, and the agent sees the screen. Nothing is
installed on the machine, so it works on lock screens, locked-down laptops and computers you are not allowed to
modify.

This repository is the agent side, rebuilt for the Fireworks Ultra-fast Buildathon (Startup track): every decision is
made by **Fireworks Nexus Auto**. One model call reads the screenshot, decides what to do and gives the pixel to
click. The whole setup is the device plus one Fireworks key: no private gateway, no local GPU, no separate grounding
model.

Site: https://kevin.sebastianalexis.com

## Measured this week

All runs go through the normal loop against the virtual device (below), 1280x720, graded against ground truth: the
file on disk, or a number the task could only get from the screen. Never the model's own "done".

| task | passed | turns (median) | seconds (median) |
| --- | --- | --- | --- |
| calc-product: multiply two random numbers in the calculator | 3/3 | 2 | 3.4 |
| calc-chain: add, then multiply the result | 3/3 | 3 | 5.5 |
| terminal-write: create a file with given contents | 3/3 | 2 | 5.4 |
| terminal-read: read a random number out of a file | 3/3 | 2 | 3.5 |
| editor-save: type a sentence, save it through the Save dialog | 3/3 | 6 | 8.5 |
| read-screen: name the open windows without touching anything | 3/3 | 1 | 1.2 |
| cross-app: compute in the calculator, type the result into the editor | 3/3 | 5 | 8.6 |

- 21/21 task runs passed; median task 4.9 s end to end.
- Planner latency over those 63 turns: **median 1.12 s, p90 1.45 s, max 2.51 s** (about 1,480 tokens in, 195 out).
- Nexus Auto served every one of them from `deepseek-v4p1-flash-1214-ultrafast`.
- Enter gate (below): 8/8 cases judged correctly, median 1.44 s.

Raw results are in `bench/results.json`. Reproduce with `python -m kevin.bench --repeat 3` and
`python -m kevin.bench --gate`.

## Try it without the hardware

`kevin.sim` is a virtual KEVIN: it serves the same device API from a headless X display, so the loop cannot tell it
from the real thing. Needs Linux with `Xvfb`, `xdotool`, `openbox` and ImageMagick; the bench also uses
`gnome-calculator`, `gedit`, `xterm` and `dbus-run-session`.

```bash
python -m venv .venv && .venv/bin/pip install -e '.[mcp,dev]'
export FIREWORKS_API_KEY=fw_...

.venv/bin/python -m kevin.bench                    # desktop + 7 graded tasks
.venv/bin/python -m pytest                         # device, rails and HTTP tests (no key needed)

# or by hand: a desktop on :77, then a task
.venv/bin/python -m kevin.sim --port 8080 --display :77 &
until curl -sf http://127.0.0.1:8080/health >/dev/null; do sleep 0.2; done   # the desktop takes a second to start
DISPLAY=:77 xterm & sleep 1
.venv/bin/python -m kevin "In the terminal, run the command date and tell me what it printed" --device http://127.0.0.1:8080
```

## Use it from an agent

```bash
.venv/bin/python -m kevin.serve --device http://<device>:8080 --port 8090          # HTTP
.venv/bin/python -m kevin.serve --device http://<device>:8080 --mcp --port 8090    # MCP at /mcp
.venv/bin/python -m kevin.serve --device http://<device>:8080 --mcp                # MCP over stdio
```

```bash
curl -N -X POST http://127.0.0.1:8090/run -d '{"task": "Use the calculator to work out 12 times 12 and tell me the result."}'
{"step": "turn 1: deepseek-v4p1-flash-1214-ultrafast 1.1s | Calculator is open on the left with a blank display ... -> click (70,475); click (140,..."}
{"step": "turn 2: deepseek-v4p1-flash-1214-ultrafast 0.9s | Calculator display shows 12×12 = 144. -> nothing"}
{"done": true, "fail": null, "text": "144", "turns": 2, "seconds": 2.9, ...}
```

(Output abridged.)

MCP tools: `run(task)` does a whole task and returns the answer, the steps and the final screenshot; `stop()` halts
the run; `screenshot()` shows the screen without touching it. One computer runs one task at a time (a second `/run`
gets 409).

## How it works

```
 computer  --HDMI-->  KEVIN device  <--task--   your agent (MCP / HTTP)
           <--USB---   (or kevin.sim) --steps-->
                            |
                      kevin.agent loop: screenshot -> Nexus Auto -> actions -> wait for the screen to settle
```

- `kevin/planner.py` — one Chat Completions call to model `auto` per turn, with the screenshot and a JSON schema
  for the reply (`observe`, `actions`, `done`, `answer`, `fail`). Coordinates are pixels of the screenshot.
- `kevin/agent.py` — the loop and the rails.
- `kevin/device.py` — client for the device API (`docs/device-api.md`).
- `kevin/sim.py` — the virtual device.
- `kevin/serve.py` — HTTP and MCP front ends.
- `kevin/bench.py` — the graded tasks and gate cases.
- `hardware/pi/` — firmware for the physical device (Raspberry Pi 4: HDMI capture in, USB HID gadget out).

### Rails

An agent with a real keyboard can do real damage, so these checks sit between the model and the device:

- **Enter gate.** Before Enter is pressed on freshly typed text, a second Nexus Auto call looks at the screen and
  names the input that has focus, then judges whether the task calls for submitting text there. A terminal or chat
  box that merely happened to have focus does not get it. The typed text is not included in that question.
- **No blind clicks.** An action aimed outside the picture is never sent; the planner is told why.
- **Stop means stop.** A stop request is honoured before every turn and every batch and releases all keys and
  buttons. A client that drops the `/run` connection stops the run the same way.
- **Typed text is never logged.** Logs, step lists and run folders record `type <N chars>`.
- **Named failures.** "USB leg is down" and "no video" are reported as such before any model call, and a screen
  that stays pixel-identical through four turns of actions ends the run instead of using up its turns.

## How Fireworks Nexus is used

Nexus Auto (`auto` on `https://api.fireworks.ai/inference/v1`) is the only model endpoint in the product:

1. **Planning and grounding in one call.** The original KEVIN needed a reasoning model to plan, a second
   fine-tuned model to turn "the Save button" into a pixel, and a third call to verify. Here one Auto call does all
   of it in about 1.1 s, which is what makes a 3-second calculator task possible.
2. **The Enter gate** is a second, smaller Auto call with its own schema.
3. **The serving model is recorded per turn** from the response's `model` field, in the log and in each run's
   `events.jsonl`, so a run can always say which model made which decision.

Things learned about the endpoint while building: structured output (`response_format: json_schema`) works with
images; the open models reason before answering, so `max_tokens` has to cover reasoning plus the JSON (a 120-token
budget returned empty content); Anthropic's native `computer` tool type is rejected on `/v1/messages` with an
open-model-only key, which is why the action grammar here is plain JSON.

## What is new and what is prior work

Built during the buildathon week (December 14 onward), all in this repository's history:
the Nexus Auto planner, the agent loop and its rails, the virtual device, the HTTP and MCP front ends, the graded
bench and the tests. The project site was also built this week; it lives outside this repository and its charts
are the October measurements on a MacBook, not the numbers above.

Prior work, carried over and credited: KEVIN was first built at Cal Hacks 13.0 (October 2026) by Sebastian Alexis
and Andrew Zhang. From that project this repository reuses the **device firmware** in `hardware/pi/` unchanged, the
**device HTTP API** it defines (now written down in `docs/device-api.md`), and design ideas the new code
re-implements from scratch: settle-before-looking, the Enter gate, per-action logs with typed text redacted. The
October agent ran on a private model gateway plus two locally hosted models; none of that code is here.

AI assistance: the code was written with a coding agent (Claude, in the omp harness) directed by the author. That
agent was not routed through Nexus; Nexus's part in this project is the product's runtime, as described above.

## Limits a judge should know

- **This week's measurements are on the virtual device only**: a Linux desktop with three apps. The hardware device
  speaks the same API and the October build drove a real MacBook through it, but the physical device was not
  available during the build week, so the new planner has not been run against hardware yet.
- Seven short tasks, three runs each. That is evidence the loop works, not a benchmark of general computer use.
- Every turn so far was served by one model. Auto may pick others; a text-only model would not be able to plan.
- The Enter gate costs one extra call (about 1.4 s) each time typed text is submitted.
- Screenshots go to Fireworks. Typed text is kept out of logs, but it is visible on screen like anything else.
- No authentication on `kevin.serve`: it binds to loopback by default and should stay behind a private network.
