#!/usr/bin/env python3
"""Keeps server.py running: restarts it if it exits, crashes, or stops answering.

systemd (or launchd / Task Scheduler) keeps *this* process alive and starts it at login.
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("MOVIENIGHT_ROOT") or APP.parent)
LOG = ROOT / "logs" / "supervisor.log"
LOG.parent.mkdir(parents=True, exist_ok=True)
child = None
stopping = False


def say(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def port():
    try:
        st = json.loads((ROOT / "status.json").read_text())
        return int(st["server"]["port"])
    except Exception:  # noqa: BLE001
        try:
            return int(json.loads((ROOT / "config.json").read_text()).get("port", 8765))
        except Exception:  # noqa: BLE001
            return 8765


def healthy(p):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{p}/api/health", timeout=8) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def stop_child():
    if child and child.poll() is None:
        try:
            child.terminate()
            child.wait(timeout=10)
        except Exception:  # noqa: BLE001
            child.kill()


def on_signal(signum, _frame):
    global stopping
    stopping = True
    say(f"supervisor stopping (signal {signum})")
    stop_child()
    sys.exit(0)


def main():
    global child
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    restarts = []
    first = True
    while not stopping:
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        if first and os.environ.get("MOVIENIGHT_SELFTEST_ON_START") == "1":
            env["MOVIENIGHT_SELFTEST"] = "1"
        first = False
        say("starting server")
        child = subprocess.Popen([sys.executable, str(APP / "server.py")], env=env, cwd=str(APP))
        started = time.time()
        fails = 0
        while child.poll() is None and not stopping:
            time.sleep(5)
            if time.time() - started < 20:
                continue
            if healthy(port()):
                fails = 0
            else:
                fails += 1
                if fails >= 6:  # ~30 s without an answer: it's hung
                    say("server stopped answering; restarting it")
                    stop_child()
        if stopping:
            break
        say(f"server exited with code {child.returncode}")
        now = time.time()
        restarts = [t for t in restarts if now - t < 300] + [now]
        time.sleep(min(30, 1 if len(restarts) < 3 else 2 ** min(len(restarts), 5)))


if __name__ == "__main__":
    main()
