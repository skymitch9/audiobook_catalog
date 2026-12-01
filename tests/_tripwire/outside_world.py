"""What a test must not touch, and how a process is watched for it.

Used twice: by tests/conftest.py in the test process, and by sitecustomize.py (in
this folder) in every Python process a test starts, at any depth, because
PYTHONPATH and OUTSIDE_WORLD_LOG are inherited.
"""

import ipaddress
import os
import shlex

CLOUD_TOOLS = frozenset({
    "node", "npx", "npm", "tsx", "wrangler", "docker", "rclone", "audible", "gh", "schtasks",
})
_GIT_REMOTE_VERBS = frozenset({"push", "pull", "fetch", "clone", "ls-remote"})
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", ""})


class OutsideWorldTouched(AssertionError):
    """A test reached for a cloud tool, a name or an address outside this machine."""


def cloud_command(cmd) -> "str | None":
    """The reason `cmd` is refused, or None when it is a local-only command."""
    if isinstance(cmd, (str, bytes, os.PathLike)):
        text = os.fsdecode(cmd)
        argv = [p.strip("\"'") for p in shlex.split(text, posix=False)] or [text]
    else:
        argv = [os.fsdecode(a) for a in cmd]
    tool = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        tool = tool.removesuffix(ext)
    if tool in CLOUD_TOOLS or any(a == "audible_cli" for a in argv):
        return f"cloud tool: {argv[:4]}"
    if tool == "git" and any(a in _GIT_REMOTE_VERBS for a in argv[1:]):
        return f"git remote command: {argv[:4]}"
    return None


def foreign_address(address) -> "str | None":
    host = str(address[0]) if isinstance(address, tuple) else ""
    return None if host in _LOOPBACK else f"socket: {host}"


def foreign_name(host) -> "str | None":
    """A name lookup already leaves the machine. An address is judged when it is
    connected to, and .invalid is reserved never to exist."""
    host = os.fsdecode(host) if host else ""
    if host in _LOOPBACK or host.endswith(".invalid"):
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        return f"name lookup: {host}"


def foreign_channel(target) -> "str | None":
    """A gRPC target, "host:port" or "dns:///host:port". Its connections are made in
    C, where no Python socket guard sees them."""
    host = str(target).rsplit("/", 1)[-1].rsplit(":", 1)[0].strip("[]")
    return None if host in _LOOPBACK or host.endswith(".invalid") else f"grpc: {host}"


def guard(report, setattr_=setattr) -> None:
    """Watch this process: ``report(why)`` is called, then the call is refused."""
    import socket
    import subprocess

    def refuse(why):
        report(why)
        raise OutsideWorldTouched(why)

    real_popen, real_connect, real_lookup = subprocess.Popen, socket.socket.connect, socket.getaddrinfo

    class GuardedPopen(real_popen):
        def __init__(self, args, *a, **k):
            why = cloud_command(args)
            if why:
                refuse(why)
            super().__init__(args, *a, **k)

    def connect(self, address):
        why = foreign_address(address)
        if why:
            refuse(why)
        return real_connect(self, address)

    def getaddrinfo(host, *a, **k):
        why = foreign_name(host)
        if why:
            refuse(why)
        return real_lookup(host, *a, **k)

    setattr_(subprocess, "Popen", GuardedPopen)
    setattr_(socket.socket, "connect", connect)
    setattr_(socket, "getaddrinfo", getaddrinfo)


def guard_grpc(report, setattr_=setattr) -> None:
    """The same for gRPC channels, when it is installed. Importing it takes a third
    of a second, so only the test process does this, not every child."""
    try:
        import grpc
    except ImportError:
        return

    def guarded(real):
        def open_channel(target, *a, **k):
            why = foreign_channel(target)
            if why:
                report(why)
                raise OutsideWorldTouched(why)
            return real(target, *a, **k)
        return open_channel

    for name in ("secure_channel", "insecure_channel"):
        setattr_(grpc, name, guarded(getattr(grpc, name)))
