"""How this run may behave, and how it fails — one place, imported everywhere.

Incident 2026-11-30: the 08:00 run hung for almost 16 hours. The network dropped
at 08:50, the Google token refresh failed, and the code fell through into
``InstalledAppFlow.run_local_server()`` in the pipeline's own process — a web
server waiting for a browser nobody was at. ``SYNC_NON_INTERACTIVE=1`` was set
and nothing on that path read it. The lock stayed held by a live process.

So the rule here is structural, not a flag somebody must remember to check:
**no library call can open a browser.** The only way in is a person running
``python scripts/drive_auth.py`` at a terminal, and ``browser_allowed()`` still
refuses that when SYNC_NON_INTERACTIVE is set or stdin is not a terminal.

The exceptions live HERE and not in scripts/drive_auth.py because that file is
imported under two names (``drive_auth`` and ``scripts.drive_auth``) and an
exception class defined there would exist twice and not match itself.
"""

from __future__ import annotations

import os
import sys

_ON = ("1", "true", "yes", "on")

# Distinct exit codes, so a scheduler (and a person reading one) can tell the
# refusals apart. 1 stays "crashed" / "lock held", as before.
EXIT_AUTH = 3            # Google Drive could not be reached or needs a sign-in
EXIT_LIBRARY = 4         # the library is missing, empty or far too small
EXIT_NOT_WRITER = 5      # this machine is not the named active writer


def env_on(name: str) -> bool:
    """True only for an explicit on-word."""
    return (os.getenv(name) or "").strip().lower() in _ON


def env_mode(name: str) -> str:
    """A switch with a rehearsal: "on" for an on-word, "shadow" for that word, and
    "off" for everything else, a typing error included."""
    if env_on(name):
        return "on"
    return "shadow" if (os.getenv(name) or "").strip().lower() == "shadow" else "off"


def non_interactive() -> bool:
    """The explicit statement that nobody is at the keyboard."""
    return env_on("SYNC_NON_INTERACTIVE")


def stdin_is_terminal() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        # A closed or detached stdin can raise on some Windows hosts. Anything
        # that is not a confident "yes" is a no.
        return False


def browser_allowed() -> bool:
    """May THIS process open a sign-in page? A terminal, and no override."""
    return not non_interactive() and stdin_is_terminal()


ESTATE_STEP_NUMBERS = frozenset({9, 10, 11})


def estate_steps() -> frozenset[int]:
    """Which of STEPS 9, 10 and 11 belong to this machine?

    They are not audiobook work: they publish three repositories' local docs,
    mirror the estate's backups and write another app's database, and they need
    sibling checkouts, Node and a Cloudflare login that exist on ONE machine.

    ESTATE_STEPS=on|off, or a list such as "9,11", decides: three jobs that move to
    three different homes must be able to move one at a time. Unset (or a word that
    is none of these) means what has always happened: on Windows they run, anywhere
    else they do not exist. ⚠️ A list with anything unreadable in it runs NOTHING:
    it was written to keep a step off, and a typing error must not turn one on
    (STEP 10 bins Drive files, STEP 11 writes another app's database)."""
    want = (os.getenv("ESTATE_STEPS") or "").strip().lower()
    if want in _ON:
        return ESTATE_STEP_NUMBERS
    if want in ("0", "false", "no", "off"):
        return frozenset()
    if any(c.isdigit() for c in want):
        parts = want.replace(",", " ").split()
        got = frozenset(int(p) for p in parts if p in ("9", "10", "11"))
        return got if len(got) == len(set(parts)) else frozenset()
    return ESTATE_STEP_NUMBERS if os.name == "nt" else frozenset()


def estate_steps_stated() -> bool:
    """Was ESTATE_STEPS written so that it can be read? Unset, empty and a word that
    is none of on, off or a list are not: the job that runs these steps on its own
    then runs nothing, because "what has always happened" belongs to the pipeline."""
    want = (os.getenv("ESTATE_STEPS") or "").strip().lower()
    if want in _ON or want in ("0", "false", "no", "off"):
        return True
    return any(c.isdigit() for c in want) and bool(estate_steps())


def estate_steps_enabled() -> bool:
    """Does any of STEPS 9, 10 and 11 belong to this machine?"""
    return bool(estate_steps())


def drive_parity_enabled() -> bool:
    """Does STEP 8 (Drive access against the estate's roles) belong to this
    machine? It needs the exceptions file, a catalog-platform checkout and a
    database login. DRIVE_PARITY=off says it does not; anything else leaves it on."""
    return (os.getenv("DRIVE_PARITY") or "").strip().lower() not in ("0", "false", "no", "off")


def drive_parity_home() -> bool:
    """DRIVE_PARITY=home: STEP 8 lives on this machine although another one is the
    pipeline's writer. It takes away and gives Drive access, so it must run
    somewhere, on ONE machine, and only where a person said so."""
    return (os.getenv("DRIVE_PARITY") or "").strip().strip("\"'").strip().lower() == "home"


class RunRefused(RuntimeError):
    """A run that must stop, on purpose, with its own exit code. Every one of
    these propagates through the lock's ``finally``, so the lock is released."""

    exit_code = 1


class DriveAuthError(RunRefused):
    """Google Drive cannot be used by this run."""

    exit_code = EXIT_AUTH


class DriveUnavailable(DriveAuthError):
    """The stored sign-in is probably fine; Google could not be reached. The
    next run retries. Nothing was changed, the token file least of all."""


class DriveReauthRequired(DriveAuthError):
    """A person has to sign in: ``python scripts/drive_auth.py``."""
