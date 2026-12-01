"""The HTTPS half of fetch_estate_directory (scripts/drive_role_parity.py).

Two promises. Anything that is not exactly a good answer leaves the roster
UNKNOWN, and an UNKNOWN roster changes nobody's access. A good answer gives the
same decisions as the wrangler path for the same people.

No network: the fake takes the place of urllib's HTTPS handler, so the redirect
rule, the status rule and the request itself are the real ones. The host is one
the suite's tripwire would report if anything asked for it.
"""

from __future__ import annotations

import email.message
import io
import json
import ssl
import subprocess
import types
import urllib.request
import urllib.response

import pytest

from scripts import drive_role_parity as parity

KEY = "drivedir_SECRET-KEY-VALUE"
URL = "https://auth.heygabi.ai/api/machine/drive-directory"

PEOPLE = [
    ("owner@example.com", "approved", 1, 1),
    ("approver@example.com", "approved", 1, 0),
    ("writer@example.com", "approved", 0, 0),
    ("member@example.com", "approved", 0, 0),
    ("guest@example.com", "approved", 0, 0),
    ("pending@example.com", "pending", 0, 0),
    ("revoked@example.com", "revoked", 0, 1),
    ("Mixed.Case@Example.com", "revoked", 0, 0),
    ("nodrive@example.com", "revoked", 0, 0),
]


def good():
    users = [{"email": e, "status": s} for e, s, _, _ in PEOPLE]
    return {"generated_at": "2026-12-01T20:00:00.000Z", "count": len(users), "users": users}


class FakeHttps(urllib.request.HTTPSHandler):
    """Stands where urllib's own HTTPS handler stands, and comes before it."""

    handler_order = 100

    def __init__(self, status=200, body=b"", headers=None, error=None):
        super().__init__()
        self.status, self.body, self.headers, self.error = status, body, headers or {}, error
        self.requests = []

    def https_open(self, req):
        self.requests.append(req)
        if self.error:
            raise self.error
        head = email.message.Message()
        for name, value in self.headers.items():
            head[name] = value
        resp = urllib.response.addinfourl(io.BytesIO(self.body), head, req.full_url, self.status)
        resp.msg = "x"
        return resp

    def http_open(self, req):
        self.requests.append(req)
        raise AssertionError("plain http was opened")


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.delenv(parity.DIRECTORY_URL_ENV, raising=False)
    monkeypatch.delenv(parity.DIRECTORY_KEY_ENV, raising=False)


@pytest.fixture
def answer(monkeypatch):
    """Both names set; ``answer(body, ...)`` is what the address will say."""
    monkeypatch.setenv(parity.DIRECTORY_URL_ENV, URL)
    monkeypatch.setenv(parity.DIRECTORY_KEY_ENV, KEY)
    real = parity._directory_opener

    def set_(body=b"", **kw):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        fake = FakeHttps(body=body, **kw)

        def opener():
            o = real()
            o.add_handler(fake)
            return o

        monkeypatch.setattr(parity, "_directory_opener", opener)
        return fake

    return set_


@pytest.fixture
def wrangler(monkeypatch, tmp_path):
    """The wrangler path, recorded. Nothing is started."""
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        rows = [{"email": e, "status": s, "is_approver": a, "is_devops": d} for e, s, a, d in PEOPLE]
        out = json.dumps([{"success": True, "results": rows}])
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(parity, "AUTH_WORKER_DIR", tmp_path)
    monkeypatch.setattr(parity.proc_tree, "run", run)
    return calls


# ── which path ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("url,key", [(None, None), ("", ""), ("  ", ""), ("", "\n")])
def test_neither_set_is_the_wrangler_path_exactly_as_it_was(monkeypatch, wrangler, url, key):
    for name, value in ((parity.DIRECTORY_URL_ENV, url), (parity.DIRECTORY_KEY_ENV, key)):
        if value is not None:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(parity, "_directory_opener", lambda: pytest.fail("the address was asked"))
    rows, error = parity.fetch_estate_directory()
    assert error is None and len(rows) == len(PEOPLE)
    assert rows["approver@example.com"] == {"status": "approved", "is_approver": True, "is_devops": False}
    ((cmd, kw),) = wrangler
    assert cmd == [
        "npx", "wrangler", "d1", "execute", "estate_auth", "--remote", "--command",
        "SELECT email, status, is_approver, is_devops FROM estate_user;", "--json",
    ]
    assert kw["timeout"] == 60 and kw["cwd"] == str(parity.AUTH_WORKER_DIR)


@pytest.mark.parametrize("url,key", [(URL, None), (None, KEY), (URL, ""), ("", KEY), (URL, "  "), (" ", KEY)])
def test_one_without_the_other_is_unknown_and_asks_nobody(monkeypatch, wrangler, url, key):
    for name, value in ((parity.DIRECTORY_URL_ENV, url), (parity.DIRECTORY_KEY_ENV, key)):
        if value is not None:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(parity, "_directory_opener", lambda: pytest.fail("the address was asked"))
    rows, reason = parity.fetch_estate_directory()
    assert rows is None and "is not set" in reason
    assert KEY not in reason and URL not in reason
    assert wrangler == []


def test_both_set_never_starts_wrangler_and_needs_no_sibling_checkout(monkeypatch, wrangler, answer, tmp_path):
    monkeypatch.setattr(parity, "AUTH_WORKER_DIR", tmp_path / "not-here")
    answer(good())
    rows, error = parity.fetch_estate_directory()
    assert error is None and len(rows) == len(PEOPLE)
    assert wrangler == []


# ── the request ─────────────────────────────────────────────────────────────


def test_one_get_with_the_key_in_the_header_and_nowhere_else(answer, monkeypatch, capsys):
    monkeypatch.setenv(parity.DIRECTORY_KEY_ENV, f" {KEY}\n")  # as a file or a paste leaves it
    fake = answer(good())
    assert parity.fetch_estate_directory()[1] is None
    (req,) = fake.requests
    assert req.get_method() == "GET" and req.data is None
    assert req.full_url == URL
    assert req.get_header("Authorization") == f"Bearer {KEY}"
    assert req.timeout == 30
    assert not req.get_header("User-agent").startswith("Python-urllib")  # refused at the edge
    assert KEY not in "".join(capsys.readouterr())


def test_the_certificate_and_the_name_are_checked(monkeypatch):
    contexts = []
    real = urllib.request.HTTPSHandler

    class Handler(real):
        def __init__(self, *a, context=None, **k):
            contexts.append(context)
            super().__init__(*a, context=context, **k)

    monkeypatch.setattr(urllib.request, "HTTPSHandler", Handler)
    parity._directory_opener()
    assert [c.verify_mode for c in contexts if c] == [ssl.CERT_REQUIRED]
    assert all(c.check_hostname for c in contexts if c)


@pytest.mark.parametrize("url", [
    "http://auth.heygabi.ai/api/machine/drive-directory", "HTTP://auth.heygabi.ai/x", "file:///etc/passwd",
    "ftp://auth.heygabi.ai/x", "auth.heygabi.ai/x", "https://", "https://user:pw@auth.heygabi.ai/x", "https://[bad/x",
])
def test_only_a_plain_https_address_is_asked(answer, monkeypatch, url):
    fake = answer(good())
    monkeypatch.setenv(parity.DIRECTORY_URL_ENV, url)
    rows, reason = parity.fetch_estate_directory()
    assert rows is None and "https" in reason and url not in reason
    assert fake.requests == []


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("to", ["https://elsewhere.example.com/x", "http://auth.heygabi.ai/x", URL])
def test_a_redirect_is_not_followed(answer, code, to):
    fake = answer(good(), status=code, headers={"Location": to})
    rows, reason = parity.fetch_estate_directory()
    assert rows is None and reason == f"the estate directory answered HTTP {code}"
    assert len(fake.requests) == 1


def test_the_size_limit_is_one_megabyte_exactly(answer):
    body = json.dumps(good()).encode()
    answer(body + b" " * (1024 * 1024 - len(body)))
    assert parity.fetch_estate_directory()[1] is None
    answer(body + b" " * (1024 * 1024 - len(body) + 1))
    assert parity.fetch_estate_directory() == (None, "the estate directory answered more than 1 MB")


def test_a_slow_drip_ends_at_the_deadline(answer, monkeypatch):
    clock = iter([0, 31])
    monkeypatch.setattr(parity.time, "monotonic", lambda: next(clock))
    answer(good())
    assert parity.fetch_estate_directory() == (None, "the estate directory took longer than 30s")


def test_a_malformed_key_is_not_quoted(answer, monkeypatch):
    """http.client refuses the header and quotes it; the real one is used here."""
    import http.client

    class Conn(http.client.HTTPSConnection):
        def connect(self):
            raise AssertionError("it got as far as connecting")

    class Real(FakeHttps):
        def https_open(self, req):
            return self.do_open(Conn, req)

    bad = f"{KEY}\nX-Injected: 1"
    monkeypatch.setenv(parity.DIRECTORY_KEY_ENV, bad)
    real = parity._directory_opener

    def opener():
        o = real()
        o.add_handler(Real())
        return o

    monkeypatch.setattr(parity, "_directory_opener", opener)
    rows, reason = parity.fetch_estate_directory()
    assert rows is None and reason == "the estate directory could not be reached (ValueError)"


# ── every bad answer ────────────────────────────────────────────────────────


def with_(**kw):
    return {**good(), **kw}


def rows_(*rows):
    return {"generated_at": "t", "count": len(rows), "users": list(rows)}


ROW = {"email": "ann@example.com", "status": "approved"}

BAD_ANSWERS = {
    # not a 200
    **{f"http {c}": dict(body=good(), status=c) for c in (201, 203, 204, 206, 302, 400, 401, 403, 404, 429, 500, 503)},
    # not the answer
    "empty body": dict(body=b""),
    "html": dict(body=b"<html>ann@example.com</html>"),
    "not utf-8": dict(body=b'{"generated_at": "\xff"}'),
    "cut short": dict(body=json.dumps(good()).encode()[:-5]),
    "nested too deep": dict(body=b"[" * 200_000),
    "a list": dict(body=[ROW]),
    "null": dict(body=b"null"),
    "a wrangler answer": dict(body=[{"success": True, "results": [ROW]}]),
    "no generated_at": dict(body={"count": 1, "users": [ROW]}),
    "no count": dict(body={"generated_at": "t", "users": [ROW]}),
    "no users": dict(body={"generated_at": "t", "count": 1}),
    "an extra key": dict(body=with_(next="page2")),
    "generated_at not text": dict(body=with_(generated_at=5)),
    "users a dict": dict(body=with_(users={})),
    "users null": dict(body=with_(users=None)),
    "count low": dict(body=with_(count=len(PEOPLE) - 1)),
    "count high": dict(body=with_(count=len(PEOPLE) + 1)),
    "count text": dict(body=with_(count=str(len(PEOPLE)))),
    "count float": dict(body=with_(count=float(len(PEOPLE)))),
    "count true": dict(body={**rows_(ROW), "count": True}),
    "count null": dict(body=with_(count=None)),
    "nobody": dict(body=rows_()),
    # one bad row among good ones
    "row a list": dict(body=rows_(ROW, ["bob@example.com", "approved"])),
    "row null": dict(body=rows_(ROW, None)),
    "row without status": dict(body=rows_(ROW, {"email": "bob@example.com"})),
    "row without email": dict(body=rows_(ROW, {"status": "approved"})),
    "row with a third field": dict(body=rows_(ROW, {"email": "bob@example.com", "status": "approved", "is_approver": 1})),
    "row with a third text field": dict(body=rows_(ROW, {"email": "bob@example.com", "status": "approved", "note": "x"})),
    "email null": dict(body=rows_(ROW, {"email": None, "status": "approved"})),
    "email a number": dict(body=rows_(ROW, {"email": 5, "status": "approved"})),
    "status null": dict(body=rows_(ROW, {"email": "bob@example.com", "status": None})),
    "status a list": dict(body=rows_(ROW, {"email": "bob@example.com", "status": ["approved"]})),
    "email empty": dict(body=rows_(ROW, {"email": "", "status": "approved"})),
    "email blank": dict(body=rows_(ROW, {"email": " \t", "status": "approved"})),
    "email twice": dict(body=rows_(ROW, ROW)),
    "email twice in another case": dict(body=rows_(ROW, {"email": " ANN@Example.com ", "status": "revoked"})),
    "status unknown": dict(body=rows_(ROW, {"email": "bob@example.com", "status": "banned"})),
    "status in another case": dict(body=rows_(ROW, {"email": "bob@example.com", "status": "Approved"})),
    "status empty": dict(body=rows_(ROW, {"email": "bob@example.com", "status": ""})),
    # no answer at all
    "timeout": dict(error=TimeoutError(f"timed out {KEY} ann@example.com")),
    "refused": dict(error=urllib.error.URLError(ConnectionRefusedError(KEY))),
    "bad certificate": dict(error=urllib.error.URLError(ssl.SSLCertVerificationError(1, f"{KEY} {URL}"))),
    "words for a reason": dict(error=urllib.error.URLError(f"unknown {KEY}")),
    "anything else": dict(error=RuntimeError(f"{KEY} ann@example.com")),
}


def assert_says_nothing(text):
    for secret in (KEY, "SECRET", URL, "@", "example", "banned", "page2", "<html>"):
        assert secret not in text, text


@pytest.mark.parametrize("name", BAD_ANSWERS)
def test_every_bad_answer_is_unknown_and_the_reason_says_nothing_secret(answer, name, capsys):
    case = dict(BAD_ANSWERS[name])
    answer(case.pop("body", b""), **case)
    rows, reason = parity.fetch_estate_directory()
    assert rows is None
    assert reason and "\n" not in reason
    assert_says_nothing(reason)
    assert_says_nothing("".join(capsys.readouterr()))
    if name.startswith("http "):
        assert reason == f"the estate directory answered HTTP {name[5:]}"


# ── what UNKNOWN does, through main() ───────────────────────────────────────

DRIVE = {
    "writer@example.com": "reader",
    "member@example.com": "reader",
    "guest@example.com": "reader",
    "pending@example.com": "reader",
    "revoked@example.com": "writer",
    "mixed.case@example.com": "reader",
    "stranger@example.com": "reader",
    "approver@example.com": "reader",
}
SITE_ROLES = {
    "writer@example.com": "contributor",
    "approver@example.com": "moderator",
    "member@example.com": "member",
    "revoked@example.com": "admin",
}


class FakeDrive:
    """Google's permissions API, recording every call that would change access."""

    def __init__(self):
        self.changes = []

    def permissions(self):
        return self

    def list(self, **kw):
        perms = [{"id": f"id-{e}", "emailAddress": e, "role": r, "type": "user"} for e, r in DRIVE.items()]
        return types.SimpleNamespace(execute=lambda: {"permissions": perms})

    def _change(self, verb, kw):
        self.changes.append((verb, kw["permissionId"], kw.get("body")))
        return types.SimpleNamespace(execute=lambda: {})

    def delete(self, **kw):
        return self._change("delete", kw)

    def update(self, **kw):
        return self._change("update", kw)

    def create(self, **kw):
        raise AssertionError("this script never creates a permission")


@pytest.fixture
def run_main(monkeypatch, tmp_path, capsys):
    import sys

    exceptions = tmp_path / "drive-exceptions.json"
    exceptions.write_text(json.dumps({"measured_at": "2026-08-16"}), encoding="utf-8")
    perms = {e: {"role": r, "id": f"id-{e}", "displayName": ""} for e, r in DRIVE.items()}
    roles = {e: {"role": r, "uid": e, "displayName": ""} for e, r in SITE_ROLES.items()}
    monkeypatch.setattr(parity, "fetch_drive_permissions", lambda _: ("folder@example.com", dict(perms), []))
    monkeypatch.setattr(parity, "fetch_site_roles", lambda: dict(roles))
    monkeypatch.delenv(parity.FUSE_OVERRIDE_ENV, raising=False)
    # Even with the fuse open, so that it is not the fuse that stops the changes.
    monkeypatch.setattr(parity, "fuse_check", lambda planned, **kw: (True, "open for the test"))

    def run():
        drive = FakeDrive()
        auth = types.ModuleType("drive_auth")
        auth.DriveAuthError = type("DriveAuthError", (Exception,), {})
        auth.get_credentials = lambda: None
        discovery = types.ModuleType("googleapiclient.discovery")
        discovery.build = lambda *a, **k: drive
        monkeypatch.setitem(sys.modules, "drive_auth", auth)
        monkeypatch.setitem(sys.modules, "googleapiclient.discovery", discovery)
        monkeypatch.setattr(sys, "argv", [
            "drive_role_parity.py", "--exceptions-file", str(exceptions),
            "--commit", "--apply-to-drive", "--json-summary",
        ])
        assert parity.main() == 0
        out = "".join(capsys.readouterr())
        summary = json.loads(out.split("PARITY_JSON ", 1)[1])
        summary.pop("at")
        return drive.changes, summary, out

    return run


def test_the_scenario_changes_people_when_the_roster_is_readable(run_main, answer):
    """Without this, "nobody changed" below would prove nothing."""
    answer(good())
    changes, summary, _ = run_main()
    assert sorted(changes) == [
        ("delete", "id-mixed.case@example.com", None),
        ("delete", "id-pending@example.com", None),
        ("delete", "id-revoked@example.com", None),
        ("update", "id-approver@example.com", {"role": "writer"}),
        ("update", "id-writer@example.com", {"role": "writer"}),
    ]
    assert summary["estateUnreadable"] is None


@pytest.mark.parametrize("name", [*BAD_ANSWERS, "only the address", "only the key", "plain http"])
def test_an_unknown_roster_plans_nothing_and_changes_nobody(run_main, answer, monkeypatch, name):
    if name in BAD_ANSWERS:
        case = dict(BAD_ANSWERS[name])
        answer(case.pop("body", b""), **case)
    else:
        answer(good())
        if name == "plain http":
            monkeypatch.setenv(parity.DIRECTORY_URL_ENV, URL.replace("https", "http"))
        else:
            gone = parity.DIRECTORY_KEY_ENV if name == "only the address" else parity.DIRECTORY_URL_ENV
            monkeypatch.delenv(gone)
    changes, summary, out = run_main()
    assert changes == []
    assert summary["planned"] == 0 and summary["applied"] == [] and summary["failed"] == []
    assert summary["counts"]["ladder_shadow"]["total"] == 0
    assert summary["estateUnreadable"]
    assert_says_nothing(summary["estateUnreadable"])
    assert KEY not in out
    assert "UNREADABLE" in out


# ── a good answer decides exactly what wrangler's decides ───────────────────


def test_the_same_people_give_the_same_decisions_by_either_path(run_main, wrangler, answer, monkeypatch):
    answer(good())
    https = run_main()
    monkeypatch.delenv(parity.DIRECTORY_URL_ENV)
    monkeypatch.delenv(parity.DIRECTORY_KEY_ENV)
    wrangled = run_main()
    assert len(wrangler) == 1
    assert https[0] == wrangled[0] and https[0]
    assert https[1] == wrangled[1]


def test_the_same_people_give_the_same_buckets_plan_and_shadow(wrangler, answer, monkeypatch):
    answer(good())
    over_https, _ = parity.fetch_estate_directory()
    monkeypatch.delenv(parity.DIRECTORY_URL_ENV)
    monkeypatch.delenv(parity.DIRECTORY_KEY_ENV)
    over_wrangler, _ = parity.fetch_estate_directory()
    assert list(over_https) == list(over_wrangler)
    assert [set(r) for r in over_https.values()] == [set(r) for r in over_wrangler.values()]

    exc = {"measured_at": "2026-08-16", "pending_outreach": {}, "permanent_exceptions": {}, "estate_members_without_drive": set()}
    perms = {e: {"role": r, "id": e, "displayName": ""} for e, r in DRIVE.items()}
    roles = {e: {"role": r, "uid": e, "displayName": ""} for e, r in SITE_ROLES.items()}

    def decide(rows):
        buckets = parity.classify("folder@example.com", perms, rows, roles, exc, {})
        shape = {b: [{k: v for k, v in r.items() if k != "estate"} for r in found] for b, found in buckets.items()}
        return shape, parity.plan_drive_changes(buckets, exc), parity.shadow_plan(buckets, exc)

    assert decide(over_https) == decide(over_wrangler)
    assert decide(over_https)[1] and decide(over_https)[2]


def test_nobody_is_called_an_approver_in_this_mode(wrangler, answer, monkeypatch):
    answer(good())
    rows, _ = parity.fetch_estate_directory()
    assert {r["is_approver"] for r in rows.values()} == {False}
    assert {r["is_devops"] for r in rows.values()} == {False}
    said = " ".join(parity._estate_desc(r, rows) for r in rows.values())
    assert "approver" not in said and "devops" not in said
    monkeypatch.delenv(parity.DIRECTORY_URL_ENV)
    monkeypatch.delenv(parity.DIRECTORY_KEY_ENV)
    rows, _ = parity.fetch_estate_directory()
    assert "approver" in " ".join(parity._estate_desc(r, rows) for r in rows.values())


def test_a_wrangler_failure_is_still_the_same_unknown(monkeypatch, wrangler):
    def late(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr(parity.proc_tree, "run", late)
    assert parity.fetch_estate_directory() == (None, "wrangler d1 execute timed out after 60s")


def test_the_example_file_names_both_and_holds_neither():
    text = (parity.REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert "ESTATE_DIRECTORY_URL=" in text and "ESTATE_DIRECTORY_KEY=" in text
