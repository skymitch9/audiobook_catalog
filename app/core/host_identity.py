"""Which machine is this? ONE answer, used by every lock and record.

There were nine copies of ``os.getenv("COMPUTERNAME") or os.getenv("HOSTNAME")
or "unknown"`` (some without the middle part). On Linux ``HOSTNAME`` is a shell
variable a scheduled job usually does not have, so two different machines were
both "unknown" — equal, exactly when being different matters.

``PIPELINE_HOST_ID`` overrides, and a CONTAINER must set it: its own host name is
a new random id every time it is recreated. Windows needs nothing: the value is
COMPUTERNAME, as it has always been, so locks written before this module compare
equal.
"""

from __future__ import annotations

import os
import socket


def host_id() -> str:
    """This machine's name. Never empty, and never a value two machines share
    by default."""
    for value in (os.getenv("PIPELINE_HOST_ID"), os.getenv("COMPUTERNAME"), socket.gethostname()):
        if value and value.strip():
            return value.strip()
    return "unknown"


def same_host(a: str, b: str) -> bool:
    """Host names are case-insensitive."""
    return a.strip().casefold() == b.strip().casefold()


def pid_namespace() -> str:
    """Which set of process ids this process can see; "" where there is only one.

    Two containers on one machine each have their own pid 7. A pid recorded in
    one means nothing in the other, so a lock carries this and a lock from a
    different namespace is never judged by its pid (app/core/pipeline_lock.py).
    ⚠️ No boot id in it on purpose: a plain Linux host keeps the same namespace
    across a reboot, and its pid check must keep working there."""
    try:
        return os.readlink("/proc/self/ns/pid")
    except (OSError, ValueError, AttributeError):
        return ""
