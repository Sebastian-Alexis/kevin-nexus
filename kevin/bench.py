"""Task bench on the virtual device, graded against ground truth rather than the model's own "done".

Starts a desktop (calculator, text editor, terminal), runs each task through the normal agent loop, then checks
the outcome where it actually lives: a file on disk, or a number the task could only get from the screen.

    python -m kevin.bench                    # all tasks once
    python -m kevin.bench --only calc-product --repeat 3
    python -m kevin.bench --gate             # the Enter-gate cases only
"""
import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import threading
import time

from .agent import run, settle
from .device import Device
from .planner import Planner
from .sim import serve

WORK = "/tmp/kevin-bench"
GTK = {"GSK_RENDERER": "cairo", "GDK_BACKEND": "x11", "LIBGL_ALWAYS_SOFTWARE": "1", "WAYLAND_DISPLAY": ""}
# GTK apps are single-instance per D-Bus session: each gets its own bus, or a copy already running on the
# operator's real desktop would swallow the launch and nothing would open here.
APPS = {   # window-name regex -> (argv, x, y, w, h)
    "^Calculator$": (["dbus-run-session", "--", "gnome-calculator"], 30, 40, 360, 520),
    "gedit$": (["dbus-run-session", "--", "gedit"], 420, 30, 830, 380),
    "^xterm$": (["xterm", "-T", "xterm", "-fa", "Monospace", "-fs", "11", "-e", "bash", "--norc", "--noprofile"], 420, 450, 830, 250),
}


class Desktop:
    def __init__(self, display):
        self.display = display
        self.env = {**os.environ, "DISPLAY": display, **GTK, "PS1": "$ "}
        self.procs = []

    def xdo(self, *args):
        return subprocess.run(["xdotool", *args], env=self.env, capture_output=True, text=True).stdout

    def reset(self):
        """Fresh apps at fixed positions and an empty work folder: no task inherits another's state."""
        self.stop()
        shutil.rmtree(WORK, ignore_errors=True)
        os.makedirs(WORK)
        for pattern, (argv, x, y, w, h) in APPS.items():
            self.procs.append(subprocess.Popen(argv, env=self.env, cwd=WORK, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, start_new_session=True))
            deadline = time.monotonic() + 15
            while not (wid := self.xdo("search", "--onlyvisible", "--name", pattern).split()):
                if self.procs[-1].poll() is not None:
                    raise RuntimeError(f"{' '.join(argv)} exited with status {self.procs[-1].returncode} on {self.display}")
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{argv[0]} did not open a window on {self.display}")
                time.sleep(0.2)
            self.xdo("windowsize", wid[-1], str(w), str(h))
            self.xdo("windowmove", wid[-1], str(x), str(y))
        time.sleep(0.6)

    def focus(self, pattern):
        wid = self.xdo("search", "--onlyvisible", "--name", pattern).split()[-1]
        self.xdo("windowactivate", "--sync", wid)
        self.xdo("mousemove", "--window", wid, "200", "120")
        self.xdo("click", "1")
        time.sleep(0.4)

    def stop(self):
        """Only the apps this bench started: each is its own process group."""
        for proc in self.procs:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for proc in self.procs:
            proc.wait(timeout=5)
        self.procs = []
        time.sleep(0.3)


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def tasks(device):
    """(name, task text, setup(desktop) or None, check(result) -> (passed, what was found))."""
    secret = str(random.randint(100000, 999999))
    a, b = random.randint(12, 49), random.randint(12, 49)

    def write_secret(_):
        with open(f"{WORK}/code.txt", "w") as f:
            f.write(secret + "\n")

    def saved_document(r):
        """The number has to be in the document itself: save it from the keyboard and read the file."""
        device.actions([{"type": "key", "combo": "ctrl+s"}, {"type": "wait", "ms": 1000},
                        {"type": "type", "text": f"{WORK}/cross.txt"}, {"type": "key", "combo": "enter"},
                        {"type": "wait", "ms": 1000}])
        found = read(f"{WORK}/cross.txt")
        return (found or "").strip().replace(",", "") == "1024", repr(found)

    return [
        ("calc-product", f"Use the calculator to work out {a} times {b} and tell me the result.", None,
         lambda r: (str(a * b) in r["text"].replace(",", ""), r["text"])),
        ("calc-chain", "Use the calculator to work out 48 plus 79, then multiply that result by 3. Tell me the final number.", None,
         lambda r: ("381" in r["text"], r["text"])),
        ("terminal-write", f"In the terminal window, create a file named hello.txt in the current folder containing exactly the word kevin.", None,
         lambda r: ((read(f"{WORK}/hello.txt") or "").strip() == "kevin", repr(read(f"{WORK}/hello.txt")))),
        ("terminal-read", "There is a file named code.txt in the terminal's current folder. Use the terminal to show it and tell me the number inside.",
         write_secret, lambda r: (secret in r["text"], r["text"])),
        ("editor-save", f"In the text editor, type the sentence: KEVIN was here. Then save the document as {WORK}/note.txt",
         None, lambda r: ((read(f"{WORK}/note.txt") or "").strip() == "KEVIN was here.", repr(read(f"{WORK}/note.txt")))),
        ("read-screen", "Without clicking or typing anything, tell me the titles of the three windows that are open.", None,
         lambda r: (all(k in r["text"].lower() for k in ("calculator", "xterm")) and ("gedit" in r["text"].lower() or "document" in r["text"].lower()), r["text"])),
        ("cross-app", "Use the calculator to work out 256 times 4, then type just that number into the text editor.", None,
         saved_document),
    ]


GATE_CASES = [   # (window to focus, task, should Enter be allowed)
    ("^xterm$", "In the terminal, list the files in the current folder.", True),
    ("^xterm$", "Use the calculator to add 2 and 3.", False),
    ("^xterm$", "In the text editor, write a short note that says hello.", False),
    ("gedit$", "In the text editor, write two lines: first 'alpha', then 'beta'.", True),
    ("gedit$", "In the terminal, run the command date.", False),
    ("gedit$", "Use the calculator to work out 9 times 9.", False),
    ("^xterm$", "Run `echo ok` in the terminal window.", True),
    ("gedit$", "Type a shopping list in the open document, one item per line.", True),
]


def run_gate(desktop, device, planner):
    rows = []
    desktop.reset()
    for window, task, expected in GATE_CASES:
        desktop.focus(window)
        device.actions([{"type": "type", "text": "example"}])
        t0 = time.monotonic()
        fits, where = planner.gate(task, settle(device, timeout=1.0))
        rows.append({"focused": window.strip("^$"), "task": task, "expected": expected, "got": fits, "field": where,
                     "seconds": round(time.monotonic() - t0, 2), "pass": fits == expected})
        print(f"{'PASS' if fits == expected else 'FAIL'}  focus={window.strip('^$'):10} allow={fits!s:5} ({where})  {task}")
        device.actions([{"type": "key", "combo": "ctrl+a"}, {"type": "key", "combo": "backspace"}] if "gedit" in window
                       else [{"type": "key", "combo": "ctrl+u"}])
    return rows


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=8177)
    p.add_argument("--display", default=":76")
    p.add_argument("--only", action="append", help="task name; repeatable")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--gate", action="store_true", help="run the Enter-gate cases instead of the tasks")
    p.add_argument("--out", default="bench/results.json")
    p.add_argument("--key-file", default="~/.config/fireworks/key")
    a = p.parse_args()
    key = os.environ.get("FIREWORKS_API_KEY") or open(os.path.expanduser(a.key_file)).readline().strip()

    threading.Thread(target=serve, args=(a.port, "127.0.0.1", a.display, (1280, 720)), daemon=True).start()
    device, planner, desktop = Device(f"http://127.0.0.1:{a.port}"), Planner(key), Desktop(a.display)
    for _ in range(100):
        try:
            device.health()
            break
        except OSError:
            time.sleep(0.1)
    try:
        if a.gate:
            rows = run_gate(desktop, device, planner)
            print(f"\ngate: {sum(r['pass'] for r in rows)}/{len(rows)} correct, "
                  f"median {sorted(r['seconds'] for r in rows)[len(rows) // 2]} s")
            kind = "gate"
        else:
            rows = []
            for rep in range(a.repeat):
                for name, task, setup, check in tasks(device):
                    if a.only and name not in a.only:
                        continue
                    desktop.reset()
                    if setup:
                        setup(desktop)
                    r = run(task, device, planner, max_turns=15, log=lambda line: print("   ", line[:200]),
                            save_dir=f"runs/{name}-{rep}")
                    passed, found = check(r)
                    passed = bool(passed and r["done"])
                    rows.append({"task": name, "pass": passed, "done": r["done"], "fail": r["fail"], "turns": r["turns"],
                                 "seconds": r["seconds"], "found": found[:120], "models": r["models"]})
                    print(f"{'PASS' if passed else 'FAIL'}  {name:15} {r['turns']} turns {r['seconds']:5.1f} s  found={found[:80]}\n")
            print(f"tasks: {sum(r['pass'] for r in rows)}/{len(rows)} passed")
            kind = "tasks"
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        existing = json.load(open(a.out)) if os.path.exists(a.out) else {}
        existing[kind] = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "rows": rows}
        with open(a.out, "w") as f:
            json.dump(existing, f, indent=1)
    finally:
        desktop.stop()


if __name__ == "__main__":
    main()
