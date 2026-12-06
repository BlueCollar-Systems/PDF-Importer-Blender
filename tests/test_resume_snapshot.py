import json
from pathlib import Path

import pytest

from pdf_vector_importer.resume_snapshot import ResumeSnapshot


def test_completed_rollback_survives_later_mutations_and_a_missing_file(tmp_path):
    live = {"completed_pages": [1], "aggregate_stats": {"by_kind": {"curve": 2}},
            "text_delivery_items": [{"item_id": "one", "entities": ["A", "B"]}]}
    original = json.loads(json.dumps(live))
    snapshot = ResumeSnapshot(live)
    live["completed_pages"].append(2)
    live["aggregate_stats"]["by_kind"]["curve"] += 5
    live["text_delivery_items"][0]["entities"].append("C")
    path = tmp_path / "resume.json"
    snapshot.publish(path)
    assert json.loads(path.read_bytes()) == original
    path.unlink()
    assert ResumeSnapshot.restore(snapshot.packed) == original


def test_atomic_failure_preserves_last_verified_checkpoint(tmp_path, monkeypatch):
    path = tmp_path / "resume.json"
    ResumeSnapshot({"pages": [1]}).publish(path)
    before = path.read_bytes()

    def fail_replace(self, target):
        raise OSError("replace unavailable")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="replace unavailable"):
        ResumeSnapshot({"pages": [1, 2]}).publish(path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]

def test_streamed_report_has_identical_bytes_and_preserves_last_valid_report(tmp_path):
    from pdf_vector_importer.pdfcadcore.import_report import ImportReport
    from pdf_vector_importer.resume_snapshot import write_import_report_json

    target = tmp_path / "report.json"
    report = ImportReport(extra={"items": [{"value": "wide \u2605", "offset": -0.0}] * 1500})
    expected = (report.to_json() + "\n").encode("utf-8")
    write_import_report_json(report, target)
    assert target.read_bytes() == expected
    report.extra["no_finite_location"] = float("inf")
    with pytest.raises(ValueError, match="no_finite_location"):
        write_import_report_json(report, target)
    assert target.read_bytes() == expected
