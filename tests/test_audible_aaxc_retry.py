"""When the legacy AAX link gives no file, the download retries with AAXC
(owner, 2026-12-08: "Yes, build it"). Measured that evening: three jamie
purchases got HTML "No Library Record Found" from the AAX link on every tick,
and `--aaxc` downloaded all three at once. No network, no real download."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.tools import audible_download as ad
from app.tools.license_refused import REFUSAL_MARKER, is_license_refusal

NO_RECORD = "Wrong content type ... Got: text/html; Message: No Library Record Found"


@pytest.fixture
def rig(monkeypatch, tmp_path):
    """Fake audible-cli + ffmpeg. `rig.plan[(profile, mode)]` says what that
    attempt does: 'aax' / 'aaxc' writes that file, anything else fails with it."""
    state = SimpleNamespace(plan={}, calls=[], ffmpeg=[], leftovers_seen=[])

    def fake_audible(profile, *args, timeout=0):
        mode = args[3]
        out = Path(args[args.index("--output-dir") + 1])
        state.leftovers_seen.append(sorted(p.name for p in out.iterdir()))
        state.calls.append((profile, mode))
        what = state.plan.get((profile, mode), NO_RECORD)
        if what == "aax":
            (out / "book.aax").write_bytes(b"x")
        elif what == "aaxc":
            (out / "book.aaxc").write_bytes(b"x")
            (out / "book.voucher").write_text(json.dumps(
                {"content_license": {"license_response": {"key": "K", "iv": "I"}}}), encoding="utf-8")
        else:
            (out / "half-written.json").write_text("{}", encoding="utf-8")
            return SimpleNamespace(returncode=1, stdout="", stderr=f"error: {what}")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_run(cmd, timeout=0):
        state.ffmpeg.append(cmd)
        Path(cmd[-1]).write_bytes(b"m4b")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ad, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(ad, "_audible", fake_audible)
    monkeypatch.setattr(ad, "_run", fake_run)
    monkeypatch.setattr(ad, "activation_bytes", lambda p: "deadbeef")
    monkeypatch.setattr(ad, "_tag_new_file", lambda *a, **k: None)
    monkeypatch.setattr(ad, "ALL_PROFILES", ("skylar", "jamie"))
    state.out = tmp_path
    return state


def test_a_book_the_old_way_gets_never_asks_for_aaxc(rig):
    rig.plan[("jamie", ad.AAX_FIRST)] = "aax"
    dest = ad.download_and_convert("A1", "Book", "jamie", out_dir=rig.out)
    assert rig.calls == [("jamie", ad.AAX_FIRST)]
    assert "-activation_bytes" in rig.ffmpeg[0] and dest.name == "Book.m4b"


def test_no_library_record_on_the_aax_link_retries_with_aaxc(rig, capsys):
    rig.plan[("jamie", ad.AAXC_ONLY)] = "aaxc"
    dest = ad.download_and_convert("B0C5Y5Y375", "Savannah", "jamie", out_dir=rig.out)
    assert rig.calls == [("jamie", ad.AAX_FIRST), ("jamie", ad.AAXC_ONLY)]
    cmd = rig.ffmpeg[0]
    assert cmd[cmd.index("-audible_key") + 1] == "K" and cmd[cmd.index("-audible_iv") + 1] == "I"
    assert dest.name == "Savannah.m4b"
    assert "[AAXC] Savannah" in capsys.readouterr().out


def test_a_failed_attempts_leftovers_are_cleared_before_the_retry(rig):
    rig.plan[("jamie", ad.AAXC_ONLY)] = "aaxc"
    ad.download_and_convert("A1", "Book", "jamie", out_dir=rig.out)
    assert rig.leftovers_seen == [[], []]


def test_unknown_owner_tries_every_profile_the_old_way_before_any_aaxc(rig):
    rig.plan[("jamie", ad.AAXC_ONLY)] = "aaxc"
    ad.download_and_convert("A1", "Book", None, out_dir=rig.out)
    assert rig.calls == [
        ("skylar", ad.AAX_FIRST), ("jamie", ad.AAX_FIRST),
        ("skylar", ad.AAXC_ONLY), ("jamie", ad.AAXC_ONLY),
    ]


def test_a_real_refusal_still_reads_as_one_after_both_routes_fail(rig):
    """license_refused keys on audible-cli's AAXC wording; the message must
    carry every attempt's text, not just the last one."""
    rig.plan[("jamie", ad.AAXC_ONLY)] = f"{REFUSAL_MARKER} (returned book)"
    with pytest.raises(RuntimeError) as e:
        ad.download_and_convert("A1", "Book", "jamie", out_dir=rig.out)
    msg = str(e.value)
    assert "No Library Record Found" in msg and is_license_refusal(msg)
    assert not (rig.out / "_dl_A1").exists()
