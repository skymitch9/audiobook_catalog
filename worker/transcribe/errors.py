"""How a job ends. The exit codes are the queue's: 0 complete, 75 try again, other = do not."""

from __future__ import annotations

EXIT_OK = 0
EXIT_USAGE = 2          # wrong arguments or job file
EXIT_BAD = 65           # this input will not give a good transcript, however often it is tried
EXIT_RETRY = 75         # not the book's fault


class JobError(Exception):
    """The job ends here. ``detail`` is kept whole (bounded), not cut to a reason."""

    def __init__(self, code: str, message: str, *, retryable: bool = False, detail: str = "", usage: bool = False):
        super().__init__(message)
        self.code, self.detail = code, detail
        self.exit_code = EXIT_USAGE if usage else EXIT_RETRY if retryable else EXIT_BAD


class Stopped(BaseException):
    """SIGTERM or SIGINT. A BaseException, so that no ``except Exception`` swallows it."""


class Bounded:
    """Text of any length kept in bounded room: its beginning and its end.

    The first bytes hold the cause and the last ones the symptom. Keeping only the end
    once hid the cause of a failure for a week."""

    def __init__(self, limit: int):
        limit -= 64             # room for the line that says what was left out
        self.head_max, self.tail_max = limit // 4, limit - limit // 4
        self.head, self.tail, self.dropped = b"", b"", 0

    def add(self, data: bytes) -> None:
        room = self.head_max - len(self.head)
        if room > 0:
            self.head, data = self.head + data[:room], data[room:]
        self.tail += data
        over = len(self.tail) - self.tail_max
        if over > 0:
            self.tail, self.dropped = self.tail[over:], self.dropped + over

    def text(self) -> str:
        gap = f"\n[... {self.dropped} bytes left out ...]\n".encode() if self.dropped else b""
        return (self.head + gap + self.tail).decode("utf-8", "replace")


def bounded(text: str, limit: int) -> str:
    keep = Bounded(limit)
    keep.add(text.encode("utf-8", "replace"))
    return keep.text()
