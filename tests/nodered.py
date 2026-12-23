"""Starts a real Node-RED for tests, on 127.0.0.1 and with every other address blocked."""

import json
import os
import queue
import socket
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent.parent
RED = ROOT / "node_modules" / "node-red" / "red.js"


class NodeRed:
    def __enter__(self):
        (ROOT / ".nodered").mkdir(exist_ok=True)
        self.folder = tempfile.TemporaryDirectory(dir=ROOT / ".nodered", prefix="test-")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.log, self.runs = [], queue.Queue()
        self.process = subprocess.Popen(
            ["node", str(RED), "--userDir", self.folder.name, "--settings", str(ROOT / "tests" / "nodered_settings.js")],
            env={**os.environ, "PORT": str(self.port)}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self._started = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self._started.get(timeout=60)
        except queue.Empty:
            self.__exit__()
            raise RuntimeError("Node-RED did not start:\n" + "\n".join(self.log)) from None
        return self

    def __exit__(self, *_):
        self.process.terminate()
        self.process.wait(timeout=20)
        self.process.stdout.close()
        self.folder.cleanup()

    def _read(self):
        for line in self.process.stdout:
            if line.startswith("RUN "):
                self.runs.put(json.loads(line[4:]))
                continue
            self.log.append(line.rstrip())
            if "Started flows" in line:
                self._started.put(True)

    def request(self, method: str, path: str, body=None, headers=None):
        """(status, body), with JSON decoded."""
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data, method=method, headers={
            "Content-Type": "application/json", "Node-RED-API-Version": "v2", "Accept": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                status, text = reply.status, reply.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                status, text = error.code, error.read().decode()
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text

    def deploy(self, nodes: list[dict]) -> list[str]:
        """Load nodes as the editor's Deploy button does. Returns the log lines it caused."""
        before = len(self.log)
        status, body = self.request("POST", "/flows", {"flows": nodes})
        if status != 200:
            raise RuntimeError(f"deploy gave {status}: {body}")
        self._started.get(timeout=60)
        return self.log[before:]

    def inject(self, node_id: str, payload) -> None:
        """Press an Inject node's button with this payload."""
        body = {"__user_inject_props__": [{"p": "payload", "v": json.dumps(payload), "vt": "json"}]}
        status, text = self.request("POST", f"/inject/{node_id}", body)
        if status != 200:
            raise RuntimeError(f"inject gave {status}: {text}")
