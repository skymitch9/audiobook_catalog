"""The job queue, small and in this process, and a ready worker for it.

It follows the queue's API document, version 1, for the part the transcription uses:
submit, list, get, cancel, retry, results, verify; claim, heartbeat, files, blobs,
checkpoint, complete, fail, release; leases that can be lost. Written from the document,
not from the server, so that it can disagree with neither silently: what it does not
know it answers with 404.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlsplit

SUBMITTER, WORKER = "s" * 40, "w" * 40
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class No(Exception):
    def __init__(self, status, code, message="no"):
        self.status, self.code, self.message = status, code, message


class Queue:
    """The server's memory. A test reads and bends it directly."""

    def __init__(self, roots: dict[str, Path]):
        self.roots, self.lock = roots, threading.RLock()
        self.jobs: list[dict] = []
        self.blobs: dict[str, bytes] = {}
        self.paused = False
        self.calls: list[str] = []
        self.down = False                       # answer everything with 503
        self.corrupt: set[str] = set()          # result paths whose bytes are wrong on the way out
        self.before = {}                        # "METHOD /path-part" -> function called first
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # -- helpers of the tests
    def by_key(self, key):
        return next((j for j in self.jobs if j["key"] == key), None)

    def seen(self, text):
        return [c for c in self.calls if text in c]

    def put_result(self, job, files: dict[str, bytes], data=None):
        """As if a worker had completed it."""
        entries = []
        for path, content in files.items():
            self.blobs[sha(content)] = content
            entries.append({"path": path, "sha256": sha(content), "bytes": len(content)})
        job.update(state="uploaded", attempts=job["attempts"] + 1, result=self.manifest(entries, data))

    @staticmethod
    def manifest(entries, data):
        entries = sorted(entries, key=lambda f: f["path"])
        text = "".join(f"{f['sha256']}  {f['path']}\n" for f in entries) + "data:" + canonical(data)
        return {"sha256": sha(text.encode("utf-8")), "files": entries, "data": data, "cleaned": False}

    def lose_lease(self, job):
        """The lease ran out: the worker died or could not be reached."""
        job.update(lease=None, lost=job["lost"] + 1)
        if job["lost"] >= job["max_lost"] or job["attempts"] >= job["max_attempts"]:
            job.update(state="failed", error={"code": "worker_lost", "message": "the worker was lost"})
        else:
            job["state"] = "queued"

    # -- the protocol
    def view(self, job, full=True):
        hidden = {"lease", "spec", "done_lease", "prev"} | (set() if full else {"args", "code", "inputs", "payload", "checkpoint"})
        out = {k: v for k, v in job.items() if k not in hidden}
        if job["state"] not in ("uploaded", "done"):
            out["result"] = None
        elif not full:
            out["result"] = {**job["result"], "files": None}
        return out

    def submit(self, b):
        known = {"kind", "key", "priority", "args", "code", "inputs", "payload", "resources", "timeout_s", "max_attempts", "max_lost",
                 "resumable", "deterministic"}
        if set(b) - known or "kind" not in b:
            raise No(400, "bad_request", f"unknown field {sorted(set(b) - known)}")
        for i in b.get("inputs", []):
            src = i["source"]
            if not NAME.fullmatch(i["name"]) or set(i) != {"name", "sha256", "bytes", "source"} or src.get("root") not in self.roots:
                raise No(400, "bad_request", "input")
            if "\\" in src["path"] or any(p in ("", ".", "..") or p.startswith(".") for p in src["path"].split("/")):
                raise No(400, "bad_request", "input path is not allowed")
        if not 1 <= len(b["key"]) <= 200 or not b["key"].isprintable():
            raise No(400, "bad_request", "key")
        r = b["resources"]
        if set(r) - {"cpu", "ram_mb", "gpu", "vram_mb", "disk_mb", "workers", "threads_per_worker"} or not all(
                type(r[k]) is int for k in ("cpu", "ram_mb", "vram_mb", "disk_mb")) or not 1 <= b["timeout_s"] <= 86400:
            raise No(400, "bad_request", "resources")
        ident = canonical({k: b.get(k) for k in ("kind", "args", "code", "payload")} | {
            "inputs": sorted([i["name"], i["sha256"]] for i in b["inputs"])})
        old = next((j for j in self.jobs if j["kind"] == b["kind"] and j["key"] == b["key"]), None)
        if old:
            return 200, {"created": False, "same_request": old["spec"] == ident, "job": self.view(old)}
        job = {"id": "j" + secrets.token_hex(12), "state": "queued", "attempts": 0, "failures": 0, "lost": 0, "releases": 0,
               "progress": {"pct": None, "message": None}, "waiting": None, "checkpoint": None, "result": None, "error": None,
               "cancel_requested": False, "lease": None, "spec": ident, "done_lease": None, "prev": None, "code": None, **b}
        self.jobs.append(job)
        return 201, {"created": True, "job": self.view(job)}

    def list(self, q):
        jobs = [(n, j) for n, j in enumerate(self.jobs, 1)
                if all(j[k] == q[k] for k in ("kind", "state", "key") if q.get(k)) and (not q.get("after") or n < int(q["after"]))]
        jobs.reverse()
        limit = min(int(q.get("limit", 50)), self.page)
        more = len(jobs) > limit
        return 200, {"jobs": [self.view(j, full=False) for _, j in jobs[:limit]], "next": jobs[limit - 1][0] if more else None}

    page = 500

    def cancel(self, job, b):
        if job["state"] in ("done", "failed"):
            raise No(409, "finished")
        if job["state"] == "running":
            job["cancel_requested"] = True
        else:
            job.update(state="cancelled", result=None)
        return 200, {"job": self.view(job)}

    def retry(self, job, b):
        if job["state"] not in ("failed", "cancelled"):
            raise No(409, "not_failed")
        job.update(state="queued", attempts=0, failures=0, lost=0, releases=0, error=None, cancel_requested=False)
        return 200, {"job": self.view(job)}

    def verify(self, job, b):
        if b["accept"]:
            if job["state"] not in ("uploaded", "done") or job["result"]["sha256"] != b["result_sha256"]:
                raise No(409, "other_result")
            job["state"] = "done"
        elif not (job["state"] != "uploaded" and job["prev"] == b["result_sha256"]):
            if job["state"] != "uploaded" or job["result"]["sha256"] != b["result_sha256"]:
                raise No(409, "not_uploaded")
            job.update(prev=b["result_sha256"], result=None, done_lease=None, failures=job["failures"] + 1, checkpoint=None)
            self._failed(job, "rejected", b.get("reason", ""), b.get("retry", True))
        return 200, {"job": self.view(job)}

    @staticmethod
    def _failed(job, code, message, retryable):
        again = retryable and job["attempts"] < job["max_attempts"]
        job.update(state="queued" if again else "failed", lease=None, error={"code": code, "message": message[:4000]})

    def claim(self, b):
        fits = [j for j in self.jobs if j["state"] == "queued" and any(o["kind"] == j["kind"] for o in b["offers"])
                and all(j["resources"][k] <= b["free"][k] for k in ("cpu", "ram_mb", "vram_mb", "disk_mb"))
                and (b["free"]["gpu"] or not j["resources"]["gpu"])]
        if self.paused or not fits:
            return 200, {"job": None, "reason": "no work", "lease_s": 600}
        fits[0].update(state="running", lease=b["lease"], attempts=fits[0]["attempts"] + 1)
        return 200, {"job": self.view(fits[0]), "reason": "claimed", "lease_s": 600}

    def heartbeat(self, job, b):
        job["progress"] = b.get("progress") or job["progress"]
        return 200, {"action": "cancel" if job["cancel_requested"] else "continue", "lease_s": 600}

    def _have(self, files):
        for f in files:
            if not all(NAME.fullmatch(p) for p in f["path"].split("/")):
                raise No(400, "bad_request", f"path {f['path']}")
            if f["sha256"] not in self.blobs or len(self.blobs[f["sha256"]]) != f["bytes"]:
                raise No(422, "blob_missing")

    def checkpoint(self, job, b):
        self._have(b["files"])
        job["checkpoint"] = {"no": (job["checkpoint"] or {"no": 0})["no"] + 1, "files": b["files"], "note": b.get("note", "")}
        return 200, {"no": job["checkpoint"]["no"]}

    def complete(self, job, b):
        self._have(b["files"])
        result = self.manifest(b["files"], b.get("data"))
        if job["cancel_requested"]:
            job.update(state="cancelled", lease=None)
            raise No(409, "cancelled")
        job.update(state="uploaded", result=result, done_lease=job["lease"], lease=None)
        return 200, {"state": "uploaded", "result_sha256": result["sha256"]}

    def fail(self, job, b):
        job["failures"] += 1
        self._failed(job, b["code"], b["message"], b["retryable"])
        return 200, {"job": self.view(job)}

    def release(self, job, b):
        job.update(state="cancelled" if job["cancel_requested"] else "queued", lease=None, attempts=job["attempts"] - 1,
                   releases=job["releases"] + 1)
        return 200, {"job": self.view(job)}

    # -- HTTP
    def route(self, h, path, query):
        m = re.fullmatch(r"/v1/jobs/(j[0-9a-f]{24})(?:/(.*))?", path)
        role = {SUBMITTER: "submitter", WORKER: "worker"}.get((h.headers.get("Authorization") or "").removeprefix("Bearer "))
        if role is None:
            raise No(401, "unauthorized")
        if h.command == "GET" and path.startswith("/v1/files/") and role == "worker":
            _, _, _, root, rel = path.split("/", 4)
            return 200, (self.roots[root] / unquote(rel)).read_bytes()
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        parsed = json.loads(body) if body and h.headers.get("Content-Type") == "application/json" else {}
        if path == "/v1/jobs" and role == "submitter":
            return self.submit(parsed) if h.command == "POST" else self.list(query)
        if path == "/v1/claim" and role == "worker":
            return self.claim(parsed)
        if not m:
            raise No(404, "not_found")
        job = next((j for j in self.jobs if j["id"] == m[1]), None)
        if job is None:
            raise No(404, "not_found")
        return self.job_route(h, role, job, m[2] or "", parsed, body)

    def job_route(self, h, role, job, what, parsed, body):
        if role == "submitter":
            if h.command == "GET" and what == "":
                return 200, {"job": self.view(job)}
            if h.command == "GET" and what.startswith("results/"):
                entry = next((f for f in (job["result"] or {}).get("files", []) if f["path"] == what[8:]), None)
                if entry is None or job["state"] not in ("uploaded", "done"):
                    raise No(404, "not_found")
                data = self.blobs[entry["sha256"]]
                return 200, data[:-1] + b"!" if entry["path"] in self.corrupt else data
            if h.command == "POST" and what in ("cancel", "retry", "verify"):
                return getattr(self, what)(job, parsed)
            raise No(404, "not_found")
        if job["lease"] is None or h.headers.get("X-Lease") != job["lease"]:
            if what == "complete" and job["done_lease"] and h.headers.get("X-Lease") == job["done_lease"]:
                return 200, {"state": job["state"], "result_sha256": job["result"]["sha256"]}
            raise No(409, "stale_lease")
        if what.startswith("blobs/"):
            digest = what[6:]
            if h.command == "PUT":
                if sha(body) != digest:
                    raise No(422, "hash_mismatch")
                self.blobs[digest] = body
                return 201, {"sha256": digest, "bytes": len(body)}
            if digest not in self.blobs:
                raise No(404, "not_found")
            return 200, self.blobs[digest] if h.command == "GET" else b""
        if h.command == "POST" and what in ("heartbeat", "checkpoint", "complete", "fail", "release"):
            return getattr(self, what)(job, parsed)
        raise No(404, "not_found")

    def _handler(queue):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                try:
                    with queue.lock:
                        queue.calls.append(f"{self.command} {self.path}")
                        for text, act in list(queue.before.items()):
                            if text in queue.calls[-1]:
                                act()
                        if queue.down:
                            raise No(503, "down")
                        status, answer = queue.route(self, url.path, dict(parse_qsl(url.query)))
                except No as e:
                    status, answer = e.status, {"error": e.code, "message": e.message}
                data = answer if isinstance(answer, bytes) else json.dumps(answer).encode("utf-8")
                self.send_response_only(status)
                self.send_header("Content-Length", str(len(data)))
                if status == 302:
                    self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                self.close_connection = True

            do_HEAD = do_POST = do_PUT = do_GET

        return Handler


class LeaseLost(Exception):
    pass


class ReadyWorker:
    """The part of a ready worker a job command can see. ``command`` is argv, ``env`` extra."""

    def __init__(self, queue: Queue, folder: Path, command: list[str], env: dict | None = None):
        self.queue, self.folder, self.command, self.env = queue, folder, command, env or {}
        self.on_commit = lambda: None           # called after each checkpoint reached the server
        self.progress: list[float] = []

    def call(self, method, path, obj=None, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", int(self.queue.url.rsplit(":", 1)[1]), timeout=30)
        headers = {"Authorization": "Bearer " + WORKER, "X-Lease": getattr(self, "lease", "")}
        if obj is not None:
            data, headers["Content-Type"] = json.dumps(obj).encode("utf-8"), "application/json"
        conn.request(method, path, body=data, headers=headers)
        answer = conn.getresponse()
        raw = answer.read()
        conn.close()
        if answer.status == 409:
            raise LeaseLost(json.loads(raw)["error"] if raw else "stale_lease")
        assert answer.status < 300 or (method == "HEAD" and answer.status == 404), (answer.status, raw)
        return raw if method == "GET" and "/blobs/" in path or "/files/" in path else answer.status if method == "HEAD" else json.loads(raw)

    def upload(self, folder: Path) -> list[dict]:
        out = []
        for path in sorted(p for p in folder.iterdir() if p.name != ".commit"):
            data = path.read_bytes()
            if self.call("HEAD", f"{self.base}/blobs/{sha(data)}") == 404:
                self.call("PUT", f"{self.base}/blobs/{sha(data)}", data=data)
            out.append({"path": path.name, "sha256": sha(data), "bytes": len(data)})
        return out

    def one_job(self) -> str | None:
        """Claim and run one job. How it ended, or None when there was none."""
        self.lease = secrets.token_hex(32)
        free = {"cpu": 16, "ram_mb": 24000, "gpu": True, "vram_mb": 12288, "disk_mb": 100000}
        job = self.call("POST", "/v1/claim", {"worker": "card-worker", "session": "test-session", "lease": self.lease, "free": free,
                                              "offers": [{"kind": "audiobook.transcribe"}]})["job"]
        if job is None:
            return None
        self.base = f"/v1/jobs/{job['id']}"
        try:
            return self._run(job)
        except LeaseLost as e:
            return str(e)

    def _run(self, job):
        self.call("POST", f"{self.base}/heartbeat", {})
        here = self.folder / f"{job['id']}-{job['attempts']}"
        inputs, out, ckpt = here / "in", here / "out", here / "ckpt"
        for d in (inputs, out, ckpt):
            d.mkdir(parents=True)
        for i in job["inputs"]:
            data = self.call("GET", f"/v1/files/{i['source']['root']}/{quote(i['source']['path'])}")
            (inputs / i["name"]).write_bytes(data)
        for f in (job["checkpoint"] or {"files": []})["files"]:
            (ckpt / f["path"]).write_bytes(self.call("GET", f"{self.base}/blobs/{f['sha256']}"))
        (here / "job.txt").write_text(json.dumps(job), encoding="utf-8")
        env = {**os.environ, "JOBQ_JOB": str(here / "job.txt"), "JOBQ_INPUTS": str(inputs), "JOBQ_OUT": str(out), "JOBQ_CKPT": str(ckpt),
               "JOBQ_WORKERS": "1", "JOBQ_THREADS": "1", "TRANSCRIBE_WORK_DIR": str(here / "work"), "PYTHONIOENCODING": "utf-8", **self.env}
        with open(here / "stdout", "wb") as so, open(here / "stderr", "wb") as se:
            proc = subprocess.Popen([*self.command, *job["args"]], env=env, stdout=so, stderr=se)
            try:
                self._watch(proc, ckpt)
            finally:
                proc.kill()
                proc.wait()
        self.said = (here / "stdout").read_text(encoding="utf-8")
        self.stderr = (here / "stderr").read_text(encoding="utf-8", errors="replace")
        self.progress = [float(line.split()[1]) for line in self.said.splitlines() if line.startswith("JOBQ_PROGRESS ")]
        if proc.returncode == 0:
            return self.call("POST", f"{self.base}/complete", {"files": self.upload(out), "data": {}})["state"]
        self.call("POST", f"{self.base}/fail", {"code": "command", "message": self.stderr[-4000:], "retryable": proc.returncode == 75})
        return f"failed {proc.returncode}"

    def _watch(self, proc, ckpt):
        beat = time.monotonic()
        while proc.poll() is None:
            if (ckpt / ".commit").exists():
                self.call("POST", f"{self.base}/checkpoint", {"files": self.upload(ckpt), "note": "test"})
                (ckpt / ".commit").unlink()
                self.on_commit()
            if time.monotonic() - beat > 0.1:
                beat = time.monotonic()
                if self.call("POST", f"{self.base}/heartbeat", {})["action"] == "cancel":
                    self.call("POST", f"{self.base}/release", {"reason": "cancelled"})
                    raise LeaseLost("cancelled")
            time.sleep(0.01)
