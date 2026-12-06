"""Stands in for the Modal trigger endpoint in local tests: takes {token, job} and runs the job in a
thread with ../gpu/enhance.py (software Vulkan works, slowly)."""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "gpu"))
import enhance  # noqa: E402

TOKEN = os.environ["TRIGGER_TOKEN"]


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("token") != TOKEN:
            answer = {"ok": False, "error": "unauthorized"}
        elif body.get("probe"):
            answer = {"ok": True, "probe": enhance.probe_machine()}
        else:
            threading.Thread(target=enhance.run_job, args=(body["job"],), daemon=True).start()
            answer = {"ok": True, "callId": "local"}
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT", "8790"))), Handler).serve_forever()
