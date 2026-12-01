"""--only 8 and its file of directory settings: read into its own process, or refused."""

from __future__ import annotations

import os

import pytest

from scripts import run_estate_steps as runner

URL, KEY = runner.DIRECTORY_NAMES
SECRET = "k-SECRET-value"
LINES = [f"{URL}=https://directory.example.invalid/x", f"{KEY}={SECRET}"]
GOOD = "\n".join(LINES) + "\n"


@pytest.fixture(autouse=True)
def own_environment(monkeypatch):
    for name in (*runner.DIRECTORY_NAMES, runner.DIRECTORY_FILE, "ESTATE_STEPS", "DRIVE_PARITY", "ESTATE_OTHER"):
        monkeypatch.setenv(name, "x")  # so that monkeypatch puts back what the code sets
        monkeypatch.delenv(name)


@pytest.fixture
def given(monkeypatch, tmp_path):
    def write(content):
        path = tmp_path / "directory.env"
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        monkeypatch.setenv(runner.DIRECTORY_FILE, str(path))

    return write


@pytest.mark.parametrize("text", [GOOD, "\n".join(LINES), "\r\n".join(LINES), f"\n{GOOD}\n\n", "\n".join(reversed(LINES)),
                                  f"  {LINES[0]}  \n{KEY}=  {SECRET}\n"])
def test_a_good_file_is_read_into_this_process(given, text):
    given(text)
    assert runner.settle(["--only", "8"]) == "8"
    assert os.environ[URL] == "https://directory.example.invalid/x" and os.environ[KEY] == SECRET


def test_a_value_may_contain_an_equals_sign(given):
    given(GOOD.replace(SECRET, SECRET + "=="))
    runner.settle(["--only", "8"])
    assert os.environ[KEY] == SECRET + "=="


@pytest.mark.parametrize("text", [
    "", "\n", LINES[0], LINES[1], GOOD + "ESTATE_OTHER=1\n", GOOD + f"{KEY}=again\n", f"{LINES[1]}\n{LINES[1]}\n",
    GOOD.replace(SECRET, ""), GOOD.replace(SECRET, "  "), f"{URL}=\n{LINES[1]}", GOOD.replace(KEY, KEY.lower()),
    "export " + GOOD, GOOD + "# a remark\n", f"{URL}\n{KEY}\n", " ".join(LINES), GOOD.replace(f"{KEY}=", f"{KEY} ="),
    GOOD + " " * 5000, GOOD.replace(SECRET, SECRET * 400), b"\xff\xfe" + GOOD.encode(),
    GOOD.replace(SECRET, SECRET + "\0"),
])
def test_anything_else_is_refused_before_anything_and_nothing_of_it_is_said_or_set(given, capsys, text):
    given(text)
    with pytest.raises(SystemExit) as end:
        runner.settle(["--only", "8"])
    out = "".join(capsys.readouterr())
    assert end.value.code == 2 and "[REFUSED]" in out and "Nothing done" in out
    assert "SECRET" not in out and "directory.example" not in out and "ESTATE_OTHER" not in out
    assert not {URL, KEY, "ESTATE_OTHER"} & set(os.environ)


@pytest.mark.parametrize("missing", ["nowhere/directory.env", "."])
def test_a_file_that_is_not_there_is_refused(monkeypatch, tmp_path, missing, capsys):
    monkeypatch.setenv(runner.DIRECTORY_FILE, str(tmp_path / missing))
    with pytest.raises(SystemExit) as end:
        runner.settle(["--only", "8"])
    assert end.value.code == 2 and "cannot be read" in capsys.readouterr().out


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_file_named_changes_nothing(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(runner.DIRECTORY_FILE, value)
    assert runner.settle(["--only", "8"]) == "8"
    assert not {URL, KEY} & set(os.environ)


@pytest.mark.parametrize("argv", [[], ["--only", "9"], ["--only", "11"]])
def test_no_other_step_reads_the_file(given, argv):
    given(GOOD)
    runner.settle(argv)
    assert not {URL, KEY} & set(os.environ)


def test_the_compose_file_names_a_path_and_neither_setting():
    from app.config import PROJECT_ROOT

    text = (PROJECT_ROOT / "compose.homelab.yml").read_text(encoding="utf-8")
    assert "ESTATE_DIRECTORY_FILE: ${ESTATE_DIRECTORY_FILE:-}" in text
    assert not any(name in text for name in runner.DIRECTORY_NAMES)
