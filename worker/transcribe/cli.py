"""The command line. As a job, everything but the batch size comes from the job file."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import traceback
from pathlib import Path

from . import settings as S
from .check import is_relative_source
from .errors import EXIT_OK, EXIT_RETRY, JobError, Stopped, bounded
from .files import write_atomic
from .job import Job, default_work, run

STEM = re.compile(r"[a-z0-9_]{1,120}")
SHA = re.compile(r"[0-9a-f]{64}")
FAILURE_LOG = "failure.log"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="transcribe", description="Transcribe one audiobook (one m4b) in resumable chunks.")
    p.add_argument("--batch-size", type=int, default=S.DEFAULT_BATCH)
    p.add_argument("--model-dir", default=os.environ.get("TRANSCRIBE_MODEL_DIR") or "/models/large-v3")
    # Changes what a kill costs, never the transcript; made small to test exactly that.
    p.add_argument("--max-chunk-s", type=float, default=os.environ.get("TRANSCRIBE_MAX_CHUNK_S") or S.MAX_CHUNK_S)
    hand = p.add_argument_group("by hand (a job has these in its job file)")
    hand.add_argument("--input")
    hand.add_argument("--sha256")
    hand.add_argument("--stem")
    hand.add_argument("--source", help="the file's path inside the library")
    hand.add_argument("--out")
    hand.add_argument("--ckpt")
    hand.add_argument("--work")
    return p


def _from_job(env) -> dict:
    """What the job file says. The names are the queue's (API.md): inputs, payload."""
    try:
        doc = json.loads(Path(env["JOBQ_JOB"]).read_text(encoding="utf-8"))
        mine = [i for i in doc["inputs"] if i["name"] == S.INPUT_NAME]
        payload = doc["payload"]
        other = {k: payload[k] for k, v in S.MADE_WITH.items() if payload[k] != v}
        got = {"input": Path(env["JOBQ_INPUTS"]) / S.INPUT_NAME, "sha256": mine[0]["sha256"], "stem": payload["stem"],
               "source": payload["source"], "model_sha256": payload["model_sha256"], "out": Path(env["JOBQ_OUT"]), "ckpt": Path(env["JOBQ_CKPT"])}
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        raise JobError("job_file", f"the job file or its environment is not usable: {type(e).__name__}: {e}", usage=True)
    if other:
        raise JobError("job_file", f"the job wants to be made with {other}, and this worker does not do that", usage=True)
    return got


def make_job(argv: list[str], env=os.environ) -> Job:
    a = _parser().parse_args(argv)
    in_queue = bool(env.get("JOBQ_JOB"))
    if in_queue:
        got = _from_job(env)
    elif all((a.input, a.sha256, a.stem, a.source, a.out, a.ckpt)):
        got = {"input": Path(a.input), "sha256": a.sha256, "stem": a.stem, "source": a.source, "model_sha256": "", "out": Path(a.out),
               "ckpt": Path(a.ckpt)}
    else:
        raise JobError("arguments", "by hand, all of --input --sha256 --stem --source --out --ckpt are needed", usage=True)
    for ok, why in ((isinstance(got["stem"], str) and STEM.fullmatch(got["stem"]), "the stem is not a transcript name"),
                    (isinstance(got["sha256"], str) and SHA.fullmatch(got["sha256"]), "the SHA-256 is not one"),
                    (not in_queue or (isinstance(got["model_sha256"], str) and SHA.fullmatch(got["model_sha256"])), "the job names no weights"),
                    (is_relative_source(got["source"]), "the source is not a library-relative path"),
                    (1 <= a.max_chunk_s <= 24 * 3600, "the chunk length is out of range"),
                    (1 <= a.batch_size <= S.MAX_BATCH, "the batch size is out of range")):
        if not ok:
            raise JobError("arguments", why, usage=True)
    return Job(**got, work=Path(a.work) if a.work else default_work(), model_dir=Path(a.model_dir),
               batch_size=a.batch_size, handshake=in_queue, max_chunk_s=a.max_chunk_s)


def _stop(signum, frame):
    # One is enough: a second one must not interrupt the saving of what is finished.
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)
    raise Stopped(signal.Signals(signum).name)


def _fail(e: JobError, out: Path | None) -> int:
    """Everything that was said, then one line that says it all: whatever keeps only the
    end of it still has the reason."""
    trace = "".join(traceback.format_exception(e.__cause__)) if e.__cause__ else ""
    line = f"\nTRANSCRIBE FAILED {e.code}: {str(e)[:2000]}\n"
    text = bounded("\n".join(t for t in (e.detail, trace) if t), S.STDERR_MAX - len(line.encode())) + line
    sys.stderr.write(text)
    sys.stderr.flush()
    if out is not None:
        try:
            out.mkdir(parents=True, exist_ok=True)
            write_atomic(out / FAILURE_LOG, text.encode("utf-8", "replace"))
        except OSError:
            pass
    return e.exit_code


def main(argv: list[str], make_model=None) -> int:
    job = None
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, _stop)
        job = make_job(argv)
        # An earlier attempt's log must not travel with this attempt's result.
        (job.out / FAILURE_LOG).unlink(missing_ok=True)
        report = run(job, make_model) if make_model else run(job)
        print(f"DONE {len(report['chunks'])} chunks, {report['chunks_reused']} from an earlier attempt", flush=True)
        return EXIT_OK
    except JobError as e:
        return _fail(e, job.out if job else None)
    except Stopped as e:
        print(f"TRANSCRIBE STOPPED by {e}; finished chunks are kept", file=sys.stderr, flush=True)
        return EXIT_RETRY
    except Exception as e:
        # Not foreseen. Tried again, because the job's attempts bound that.
        wrapped = JobError("unexpected", f"{type(e).__name__}: {e}", retryable=True)
        wrapped.__cause__ = e
        return _fail(wrapped, job.out if job else None)
