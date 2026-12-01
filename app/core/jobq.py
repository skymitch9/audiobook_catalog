"""The job queue, seen from a submitter. Standard library only; the protocol is version 1 of
the queue's own API document, and nothing here goes beyond it.

Two kinds of failure, because what to do next differs:

    Refused      the server answered, and the answer was no. Repeating will not help.
    Unreachable  no usable answer (network, restart, 5xx). The next tick repeats it.

Every call has a timeout. Redirects are not followed: the token would travel with them.
The token comes from a file and is never in an address, a message or a repr.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import urllib.parse
from pathlib import Path

TIMEOUT_S = 60
BLOCK = 256 * 1024
MAX_JSON = 16 * 1024 * 1024
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")


class Refused(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code = status, code


class Unreachable(RuntimeError):
    pass


class BadBytes(RuntimeError):
    """A result file that is not the one the queue says it stored."""


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def result_sha256(files: list[dict], data) -> str:
    """The queue's checksum of a whole result: every path with its own, and the data."""
    lines = "".join(f"{f['sha256']}  {f['path']}\n" for f in sorted(files, key=lambda f: f["path"]))
    return hashlib.sha256((lines + "data:" + canonical(data)).encode("utf-8")).hexdigest()


def read_token(path: Path) -> str:
    token = Path(path).read_text(encoding="ascii").strip()
    if len(token) < 32:
        raise ValueError(f"{Path(path).name} does not hold a token")
    return token


class Client:
    def __init__(self, url: str, token: str, timeout: float = TIMEOUT_S):
        u = urllib.parse.urlsplit(url)
        if u.scheme != "http" or not u.hostname or u.path.strip("/") or u.query or u.username:
            raise ValueError("the queue's address must be http://host:port and nothing more")
        self._host, self._port, self._token, self._timeout = u.hostname, u.port or 80, token, timeout

    def __repr__(self) -> str:
        return "jobq.Client()"

    def _open(self, method: str, path: str, body: bytes | None = None):
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        headers = {"Authorization": "Bearer " + self._token, "Connection": "close"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=body, headers=headers)
            answer = conn.getresponse()
            if answer.status < 300:
                return conn, answer
            raw = answer.read(65536)
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            raise Unreachable(f"the queue did not answer ({type(e).__name__})") from None
        conn.close()
        try:
            said = json.loads(raw)
            code, message = str(said["error"]), str(said["message"])
        except (ValueError, KeyError, TypeError):
            code, message = "http_error", f"answer {answer.status}"
        if answer.status >= 500:
            raise Unreachable(f"the queue could not do it ({answer.status} {code})")
        raise Refused(answer.status, code, message)

    def call(self, method: str, path: str, obj=None) -> dict:
        conn, answer = self._open(method, path, None if obj is None else json.dumps(obj).encode("utf-8"))
        try:
            raw = answer.read(MAX_JSON + 1)
            if len(raw) > MAX_JSON:
                raise Unreachable("the queue's answer is far too long")
            got = json.loads(raw)
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise Unreachable(f"the queue's answer could not be read ({type(e).__name__})") from None
        finally:
            conn.close()
        if not isinstance(got, dict):
            raise Unreachable("the queue's answer is not what its document says")
        return got

    # -- jobs
    def submit(self, spec: dict) -> dict:
        return self.call("POST", "/v1/jobs", spec)

    def get(self, job_id: str) -> dict:
        return self.call("GET", f"/v1/jobs/{job_id}")["job"]

    def list(self, **filters) -> list[dict]:
        """Every job the filters name, all pages."""
        out: list[dict] = []
        after = None
        while True:
            query = {k: v for k, v in {**filters, "limit": 500, "after": after}.items() if v not in (None, "")}
            page = self.call("GET", "/v1/jobs?" + urllib.parse.urlencode(query))
            out += page["jobs"]
            after = page.get("next")
            if not after:
                return out

    def cancel(self, job_id: str) -> dict:
        return self.call("POST", f"/v1/jobs/{job_id}/cancel", {})["job"]

    def retry(self, job_id: str) -> dict:
        return self.call("POST", f"/v1/jobs/{job_id}/retry", {})["job"]

    def accept(self, job_id: str, result_sha: str) -> dict:
        return self.call("POST", f"/v1/jobs/{job_id}/verify", {"result_sha256": result_sha, "accept": True})["job"]

    def reject(self, job_id: str, result_sha: str, reason: str, *, retry: bool) -> dict:
        return self.call("POST", f"/v1/jobs/{job_id}/verify",
                         {"result_sha256": result_sha, "accept": False, "reason": reason[:2000], "retry": retry})["job"]

    # -- results
    def fetch(self, job_id: str, entry: dict, limit: int) -> bytes:
        """One result file, checked against the size and SHA-256 the queue states."""
        path, size = entry["path"], entry["bytes"]
        if not _NAME.fullmatch(path) or not isinstance(size, int) or not 0 <= size <= limit:
            raise BadBytes(f"the result lists {str(path)[:80]!r} with {size} bytes, which is not a transcript's file")
        conn, answer = self._open("GET", f"/v1/jobs/{job_id}/results/{path}")
        parts, got = [], 0
        try:
            while got <= size and (block := answer.read(BLOCK)):
                parts.append(block)
                got += len(block)
        except (OSError, http.client.HTTPException) as e:
            raise Unreachable(f"the result broke off ({type(e).__name__})") from None
        finally:
            conn.close()
        if got < size:
            raise Unreachable(f"the result broke off at {got} of {size} bytes")
        data = b"".join(parts)
        if len(data) != size or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise BadBytes(f"{path} does not match the checksum the queue states")
        return data
