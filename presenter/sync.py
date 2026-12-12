"""Tiny relay between the deck (demo.html) and the phone notes (notes.html).

The deck pushes its current slide and presenter cue; the phone reads it and can send
next / prev / start commands back. In memory only, standard library only, and separate
from the Doorman worker on purpose: when the worker is killed in the demo, the notes keep
working and tell the presenter how to restart it.

Run: python3 presenter/sync.py  (binds 127.0.0.1, port from SYNC_PORT, default 4613)
"""

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

LOCK = threading.Lock()
STATE = {"state": None, "at": 0.0}
CMDS = []  # [{"seq": n, "cmd": "next" | "prev" | "start", "at": t}]
ALLOWED = {"next", "prev", "start"}


# Restart button for the demo: starts app/run-worker.sh, and nothing else. It never kills, never
# runs anything when a worker already listens on APP_PORT, and takes no arguments.
APP_DIR = Path(__file__).resolve().parent.parent / "app"
APP_PORT = int(os.environ.get("APP_PORT", "4612"))
WORKER_LOG = APP_DIR / "worker.log"
_last_start = {"at": 0.0}


def worker_listening() -> bool:
    with socket.socket() as sk:
        sk.settimeout(0.5)
        return sk.connect_ex(("127.0.0.1", APP_PORT)) == 0


def start_worker() -> tuple[int, dict]:
    if worker_listening():
        return 409, {"error": "a worker is already running"}
    if time.time() - _last_start["at"] < 45:
        return 202, {"status": "already starting"}
    _last_start["at"] = time.time()
    log = open(WORKER_LOG, "a")
    log.write(f"\n=== restart from the deck button {time.strftime('%H:%M:%S')} ===\n")
    log.flush()
    subprocess.Popen([str(APP_DIR / "run-worker.sh")], cwd=APP_DIR, stdout=log, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    return 202, {"status": "starting"}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body=None):
        data = json.dumps(body if body is not None else {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self):
        n = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return None

    def do_OPTIONS(self):
        self._send(204)

    def do_GET(self):
        u = urlparse(self.path)
        with LOCK:
            if u.path == "/state":
                return self._send(200, {"state": STATE["state"], "age": time.time() - STATE["at"] if STATE["at"] else None})
            if u.path == "/cmd":
                after = int((parse_qs(u.query).get("after") or ["0"])[0])
                last = CMDS[-1]["seq"] if CMDS else 0
                return self._send(200, {"last": last, "cmds": [c for c in CMDS if c["seq"] > after]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        body = self._json()
        if body is None:
            return self._send(400, {"error": "bad json"})
        if self.path == "/worker/start":
            code, out = start_worker()
            return self._send(code, out)
        with LOCK:
            if self.path == "/state":
                STATE["state"], STATE["at"] = body, time.time()
                return self._send(200, {"ok": True})
            if self.path == "/cmd" and body.get("cmd") in ALLOWED:
                seq = (CMDS[-1]["seq"] if CMDS else 0) + 1
                CMDS.append({"seq": seq, "cmd": body["cmd"], "at": time.time()})
                del CMDS[:-50]
                return self._send(200, {"seq": seq})
        self._send(400, {"error": "unknown"})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("SYNC_PORT", "4613"))
    print(f"presenter sync on http://127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
