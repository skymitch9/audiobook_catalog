"""The CUDA libraries come from pip wheels, and on Linux only LD_LIBRARY_PATH tells the
loader where they are. It is read once, when a process starts, so a process that lacks it
has to start itself again. The image sets it; this is for a run outside the image."""

from __future__ import annotations

import os
import sys
import sysconfig
from pathlib import Path

PARTS = ("cublas", "cudnn", "cuda_nvrtc")
MARK = "TRANSCRIBE_LIBS_SET"


def dirs(site: Path | None = None) -> list[str]:
    base = (site or Path(sysconfig.get_paths()["purelib"])) / "nvidia"
    return [str(base / p / "lib") for p in PARTS if (base / p / "lib").is_dir()]


def with_path(env: dict, wanted: list[str]) -> dict | None:
    """The environment to start again with, or None when nothing is missing."""
    have = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
    missing = [d for d in wanted if d not in have]
    if not missing or env.get(MARK):
        return None
    return {**env, MARK: "1", "LD_LIBRARY_PATH": ":".join([*missing, *have])}


def ensure(argv: list[str], platform: str = sys.platform, execve=os.execve) -> None:
    env = with_path(dict(os.environ), dirs()) if platform.startswith("linux") else None
    if env:
        execve(sys.executable, [sys.executable, *argv], env)
