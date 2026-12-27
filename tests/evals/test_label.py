import json

from evals.label import load_labels


def test_review_keeps_the_blind_label_recoverable(tmp_path):
    p = tmp_path / "labels.jsonl"
    rows = [{"case": "a", "label": "pass", "round": "blind"},
            {"case": "b", "label": "fail", "round": "blind"},
            {"case": "a", "label": "fail", "round": "review"}]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert load_labels(p) == {"a": "fail", "b": "fail"}
    assert load_labels(p, first=True) == {"a": "pass", "b": "fail"}
