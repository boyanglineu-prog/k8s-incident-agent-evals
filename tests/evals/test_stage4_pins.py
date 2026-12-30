"""Stage 4 replays a pinned record per fault, so new fault runs don't move its numbers."""

import json

import pytest

from evals.replay import is_pinned, load_recordings, pin

SPINE = "spineabc"


def _record(root, fault, stem, spine=SPINE, alert=True):
    d = root / fault
    d.mkdir(parents=True, exist_ok=True)
    ev = [{"id": "E1", "tool": "describe_resource", "args": {"kind": "Pod"}, "ok": True, "content": stem}]
    rec = {"alert": {"labels": {"alertname": "X"}} if alert else None,
           "investigation": {"kind": "spine", "spine_fingerprint": spine, "evidence": ev}}
    (d / f"{stem}.json").write_text(json.dumps(rec))


def test_unpinned_uses_latest_record_of_the_spine(tmp_path):
    root, pins = tmp_path / "rec", tmp_path / "pins.json"
    _record(root, "f1", "20260101T000000")
    _record(root, "f1", "20260102T000000")
    _record(root, "f1", "20260103T000000", spine="other")
    _record(root, "f1", "20260104T000000", alert=False)
    [r] = load_recordings(root, SPINE, pins=pins)
    assert r.record == "20260102T000000"


def test_pinned_record_wins_over_newer_runs(tmp_path, monkeypatch):
    root, pins = tmp_path / "rec", tmp_path / "pins.json"
    _record(root, "f1", "20260101T000000")
    monkeypatch.setattr("evals.replay.spine_fingerprint", lambda: SPINE)
    assert pin(root, pins) == {"f1": "20260101T000000"}
    assert is_pinned(SPINE, pins)
    _record(root, "f1", "20260105T000000")  # a later fault run
    _record(root, "f2", "20260105T000000")  # and a fault not in the pin
    rs = load_recordings(root, SPINE, pins=pins)
    assert [(r.fault_id, r.record) for r in rs] == [("f1", "20260101T000000")]


def test_pin_for_another_spine_is_ignored_and_kept(tmp_path, monkeypatch):
    root, pins = tmp_path / "rec", tmp_path / "pins.json"
    pins.write_text(json.dumps({"oldspine": {"f1": "x"}}))
    _record(root, "f1", "20260101T000000")
    assert not is_pinned(SPINE, pins)
    assert [r.record for r in load_recordings(root, SPINE, pins=pins)] == ["20260101T000000"]
    monkeypatch.setattr("evals.replay.spine_fingerprint", lambda: SPINE)
    pin(root, pins)
    assert set(json.loads(pins.read_text())) == {"oldspine", SPINE}


def test_missing_pinned_record_is_an_error(tmp_path):
    root, pins = tmp_path / "rec", tmp_path / "pins.json"
    (root / "f1").mkdir(parents=True)
    pins.write_text(json.dumps({SPINE: {"f1": "20260101T000000"}}))
    with pytest.raises(ValueError, match="pinned record f1/20260101T000000"):
        load_recordings(root, SPINE, pins=pins)


def test_held_out_fault_tuned_on_from_a_version():
    from evals.run import _version_at_least
    from faults.spec import load_library

    lr = next(f for f in load_library().faults if f.id == "limitrange-001")
    assert lr.held_out and lr.tuned_from == "v2.1"
    assert not _version_at_least("v2", "v2.1") and not _version_at_least("v0", "v2.1")
    assert _version_at_least("v2.1", "v2.1")
