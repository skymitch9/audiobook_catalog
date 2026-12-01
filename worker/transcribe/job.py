"""One job from its input file to its result files."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import assemble, audio, engine as E, settings as S
from .checkpoint import Checkpoint
from .errors import JobError
from .files import sha256_file
from .windows import Chunk, Plan, cut

PROGRESS_EVERY_S = 10.0


@dataclass(frozen=True)
class Job:
    input: Path
    sha256: str
    stem: str
    source: str
    out: Path
    ckpt: Path
    work: Path
    model_dir: Path
    batch_size: int = S.DEFAULT_BATCH
    handshake: bool = False
    max_chunk_s: float = S.MAX_CHUNK_S
    model_sha256: str = ""          # which weights the job wants; "" by hand


def default_work() -> Path:
    return Path(os.environ.get("TRANSCRIBE_WORK_DIR") or tempfile.gettempdir())


def progress(pct: float, text: str) -> None:
    print(f"JOBQ_PROGRESS {min(max(pct, 0.0), 100.0):.1f} {text}", flush=True)


def check_input(job: Job) -> None:
    if not job.input.is_file():
        raise JobError("input", f"the input {job.input.name} is not there", retryable=True)
    got = sha256_file(job.input)
    if got != job.sha256:
        raise JobError("input_hash", f"the input is not the file the job names: SHA-256 {got}, not {job.sha256}")


def _fingerprint(job: Job, pcm: Path, total: int, model) -> dict:
    """Everything the plan and the chunks depend on. Anything different, and nothing is reused."""
    return {"schema": 2, "input_sha256": job.sha256, "pcm_sha256": sha256_file(pcm), "total_samples": total,
            "model": S.MODEL, "compute_type": S.COMPUTE_TYPE, "options": S.OPTIONS, "batch_size": job.batch_size,
            "engine": model.version, "model_sha256": model.weights, "max_chunk_s": job.max_chunk_s}


def _planned(job: Job, ckpt: Checkpoint, model, pcm: Path, total: int, read: Callable) -> tuple[Plan, list[Chunk]]:
    mark = _fingerprint(job, pcm, total, model)
    got = ckpt.resume(mark)
    if got is None:
        plan = model.plan(read, total, lambda n: progress(0, f"finding speech, {n / S.SAMPLE_RATE / 3600:.2f} of "
                                                             f"{total / S.SAMPLE_RATE / 3600:.2f} h"))
        if not plan.windows:
            raise JobError("no_speech", "nobody speaks in this book")
        got = plan, cut(plan, job.batch_size, int(job.max_chunk_s * S.SAMPLE_RATE))
        ckpt.start(mark, *got)
    return got


class _Teller:
    """Progress in measured audio, never in time passed."""

    def __init__(self, n: int, total_s: float):
        self.n, self.total_s, self.last = n, total_s, time.monotonic()

    def inside(self, chunk: Chunk, at_s: float) -> None:
        if time.monotonic() - self.last >= PROGRESS_EVERY_S:
            self.say(at_s, f"chunk {chunk.index + 1} of {self.n}")

    def after(self, chunk: Chunk) -> None:
        done = chunk.index + 1 == self.n
        self.say(self.total_s if done else chunk.end / S.SAMPLE_RATE, f"chunk {chunk.index + 1} of {self.n} done")

    def say(self, at_s: float, what: str) -> None:
        self.last = time.monotonic()
        progress(100 * at_s / self.total_s, f"{what}, {at_s / 3600:.2f} of {self.total_s / 3600:.2f} h")


def _transcribe(job: Job, ckpt: Checkpoint, model, plan: Plan, chunks: list[Chunk], read: Callable, total: int) -> tuple[list[dict], int]:
    tell = _Teller(len(chunks), total / S.SAMPLE_RATE)
    results, reused, carry = [], 0, 0.0
    for chunk in chunks:
        body = ckpt.done(chunk, carry)
        if body is not None:
            reused += 1
        else:
            def heard(at_s: float, chunk=chunk) -> None:
                tell.inside(chunk, at_s)
                ckpt.flush()

            segments, after, wall = E.run_chunk(model, plan, chunk, read, job.batch_size, carry, heard)
            body = ckpt.save(chunk, segments, round(wall, 3), carry, after)
        carry = body["carry"]
        results.append(body)
        tell.after(chunk)
    return results, reused


def run(job: Job, make_model: Callable[[Path], object] = E.FasterWhisper) -> dict:
    """Returns the report. Raises JobError; nothing in ``out`` looks like a result then."""
    check_input(job)
    container_s = audio.probe_duration(job.input)
    job.work.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="transcribe-", dir=job.work))
    try:
        pcm = scratch / "book.pcm"
        progress(0, f"decoding {container_s / 3600:.2f} h")
        said = audio.decode(job.input, pcm)
        total = audio.sample_count(pcm)
        if total / S.SAMPLE_RATE < S.MIN_SPAN_RATIO * container_s:
            # Said here, before the card has spent an hour on it.
            raise JobError("truncated_audio", f"only {total / S.SAMPLE_RATE:.0f} s of {container_s:.0f} s could be decoded",
                           detail=said)
        model = make_model(job.model_dir)
        if job.model_sha256 and model.weights != job.model_sha256:
            raise JobError("model", f"the weights here are {model.weights}, the job wants {job.model_sha256}", retryable=True)
        ckpt = Checkpoint(job.ckpt, job.handshake)

        def read(start: int, end: int):
            return audio.read_samples(pcm, start, end)

        plan, chunks = _planned(job, ckpt, model, pcm, total, read)
        results, reused = _transcribe(job, ckpt, model, plan, chunks, read, total)
        doc = assemble.build(plan, results, source=job.source, batch_size=job.batch_size, gpu=E.gpu_name(),
                             container_s=container_s, total_samples=total)
        report = {"input_sha256": job.sha256, "engine": model.version, "model_sha256": model.weights, "total_samples": total, "chunks_reused": reused,
                  "windows": len(plan.windows), "speech_s": plan.seconds,
                  "chunks": [{**c.to_dict(), "segments": len(r["segments"]), "wall_s": r["wall_s"]}
                             for c, r in zip(chunks, results, strict=True)],
                  "ffmpeg_stderr": said}
        try:
            assemble.write(job.out, job.stem, doc, report, container_s)
        except JobError as e:
            e.detail = e.detail or said
            raise
        return report
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
