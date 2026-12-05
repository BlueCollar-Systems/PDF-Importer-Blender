"""Unrecoverable paint XML is reported and subsequent pages still import."""
from __future__ import annotations

import importlib
import json
from pathlib import Path

import pymupdf as fitz
import pytest

from pdf_vector_importer.compound_paint_order import plan_compound_fills
from pdf_vector_importer.image_paint_order import plan_opaque_images
from pdf_vector_importer.opaque_rectangle_proof import plan_opaque_rectangles
from pdf_vector_importer.pdf_paint_proof import (
    UNREADABLE_SVG_REASON,
    decline_unreadable_svg,
    declined_svg_warning,
)
from pdf_vector_importer.pdfcadcore.primitive_extractor import extract_page
from pdf_vector_importer.triangle_paint_order import plan_terminal_triangles
from test_clip_fill_degrade_blender import _FakeHost

SHA = "a" * 64
# A bad paint attribute cannot be recovered from independent text-label evidence.
DISALLOWED = '<path d="M0 0 L1 1" fill="&#x0014;"/>'


def _with_disallowed_reference(svg):
    head, end, tail = svg.rpartition("</svg>")
    return head + DISALLOWED + end + tail


def _png():
    pixels = fitz.Pixmap(fitz.csRGB, (0, 0, 4, 3), False)
    pixels.clear_with(255)
    return pixels.tobytes("png")


def _page(kind):
    """One synthetic page that reaches the named planner's SVG step."""
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    page.draw_line((5, 95), (95, 95), color=(0, 0, 0), width=1.0)
    page.draw_rect((10, 10, 30, 30), color=None, fill=(1, 1, 1))
    page.draw_polyline([(40, 40), (50, 40), (45, 50)], closePath=True, color=None, fill=(0, 0, 0))
    if kind == "compound":
        xref = page.get_contents()[0]
        doc.update_stream(xref, doc.xref_stream(xref)
                          + b"\nq 20 20 m 60 20 l 40 60 l h W* n 0 g 10 10 60 60 re f Q\n")
    elif kind == "image":
        page.insert_image((60, 60, 90, 85), stream=_png())
    doc = fitz.open("pdf", doc.tobytes())
    return doc, doc[0]


PLANNERS = {
    "opaque_rectangle_paint_order": (
        "plain", lambda page, data, **kw: plan_opaque_rectangles(page, SHA, **kw), []),
    "terminal_triangle_paint_order": (
        "plain", lambda page, data, **kw: plan_terminal_triangles(page, data, SHA, **kw), ([], [])),
    "compound_fill_paint_order": (
        "compound", lambda page, data, **kw: plan_compound_fills(page, data, SHA, **kw), ([], [])),
    "opaque_image_paint_order": (
        "image", lambda page, data, **kw: plan_opaque_images(page, data, **kw), []),
}


@pytest.mark.parametrize("analysis", sorted(PLANNERS))
def test_planner_declines_a_page_svg_that_is_not_valid_xml_and_reports_it(analysis):
    kind, plan, empty = PLANNERS[analysis]
    doc, page = _page(kind)
    data = extract_page(page, 1, detect_arcs=False)
    real_svg = page.get_svg_image
    exported = []

    def broken_svg(**kwargs):
        exported.append(kwargs)
        return _with_disallowed_reference(real_svg(**kwargs))

    page.get_svg_image = broken_svg
    declined = []

    assert plan(page, data, declined=declined) == empty
    assert exported, "the planner must reach its SVG step on this synthetic page"
    assert len(declined) == 1
    row = declined[0]
    assert (row["analysis"], row["status"], row["reason"]) == (analysis, "declined", UNREADABLE_SVG_REASON)
    assert row["detail"].startswith("ParseError: ")
    doc.close()


@pytest.mark.parametrize("analysis", sorted(PLANNERS))
def test_planner_records_nothing_when_the_page_svg_is_valid(analysis):
    kind, plan, _empty = PLANNERS[analysis]
    doc, page = _page(kind)
    declined = []

    plan(page, extract_page(page, 1, detect_arcs=False), declined=declined)

    assert declined == []
    doc.close()


def test_decline_rows_and_operator_sentence_name_only_the_affected_pages():
    declined = []
    assert decline_unreadable_svg(declined, "terminal_triangle_paint_order", []) is False
    assert declined == []
    error = SyntaxError("reference to invalid character number: line 1, column 9")
    assert decline_unreadable_svg(declined, "terminal_triangle_paint_order", [error]) is True
    assert decline_unreadable_svg(None, "terminal_triangle_paint_order", [error]) is True
    assert declined == [{
        "analysis": "terminal_triangle_paint_order", "status": "declined",
        "reason": UNREADABLE_SVG_REASON,
        "detail": "SyntaxError: reference to invalid character number: line 1, column 9",
    }]
    assert declined_svg_warning([]) == ""
    one = declined_svg_warning([{"page": 3}, {"page": 3}])
    assert one.startswith("Some paint-order checks could not run on page 3 because")
    assert "Review overlapping shapes" in one
    many = declined_svg_warning([{"page": p} for p in (12, 2, "x", None, 0, *range(20, 31))])
    assert many.startswith("Some paint-order checks could not run on pages 2, 12, 20, 21,")
    assert "and 3 more because" in many and "Review overlapping shapes" in many


def _three_sheets(fitz_module) -> bytes:
    """Sheet D042 three times: one line each (the planners still read every page SVG)."""
    doc = fitz_module.open()
    for _ in range(3):
        page = doc.new_page(width=100, height=100)
        page.draw_line((5, 95), (95, 95), color=(0, 0, 0), width=1.0)
    data = doc.tobytes()
    doc.close()
    return data


def test_import_keeps_every_page_when_one_page_svg_is_not_valid_xml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The all-pages import stopped on the bad sheet before; now it imports all three."""
    host = _FakeHost(monkeypatch, tmp_path, pdf=_three_sheets)
    fitz_loader = importlib.import_module("pdf_vector_importer.pdfcadcore.fitz_loader")
    page_type = fitz_loader.import_fitz().Page
    real_svg = page_type.get_svg_image
    exported = []

    def second_sheet_broken(self, *args, **kwargs):
        svg = real_svg(self, *args, **kwargs)
        exported.append(self.number + 1)
        # Both SVG flavours carried the reference on the real sheet.
        return _with_disallowed_reference(svg) if self.number == 1 else svg

    monkeypatch.setattr(page_type, "get_svg_image", second_sheet_broken)

    stats = host.run(pages="1-3")

    assert stats["cancelled"] is False and stats["pages_imported"] == 3
    assert len(host.batched_strokes) == 3  # Each sheet's line, the bad sheet included.
    assert 2 in exported
    rows = stats["optional_svg_checks_declined"]
    assert {row["page"] for row in rows} == {2}
    assert {row["analysis"] for row in rows} == {
        "opaque_rectangle_paint_order", "terminal_triangle_paint_order",
    }
    assert all(row["reason"] == UNREADABLE_SVG_REASON for row in rows)
    assert stats["optional_svg_warning"] == declined_svg_warning(rows)
    assert "page 2 " in stats["optional_svg_warning"]

    report = json.loads(host.report_path.read_text(encoding="utf-8"))
    assert report["extra"]["optional_svg_checks_declined"] == rows
    assert report["result"]["warnings"] == 1  # One page, however many checks it skipped.
    assert report["extra"]["result_status"] == "success"
    assert "terminal_failure" not in report["extra"]
    assert stats["optional_svg_warning"] in report["extra"]["human_summary"]


def test_import_report_lists_no_declines_when_every_page_svg_is_valid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host = _FakeHost(monkeypatch, tmp_path, pdf=_three_sheets)

    stats = host.run(pages="1-3")

    assert stats["pages_imported"] == 3
    assert "optional_svg_checks_declined" not in stats
    assert stats["optional_svg_warning"] == ""
    report = json.loads(host.report_path.read_text(encoding="utf-8"))
    assert report["extra"]["optional_svg_checks_declined"] == []
    assert report["result"]["warnings"] == 0


def test_recoverable_renderer_text_label_keeps_all_pages_and_skips_no_paint_check(monkeypatch, tmp_path):
    host = _FakeHost(monkeypatch, tmp_path, pdf=_three_sheets)
    fitz_loader = importlib.import_module("pdf_vector_importer.pdfcadcore.fitz_loader")
    page_type = fitz_loader.import_fitz().Page
    original = page_type.get_svg_image

    def svg_with_control(self, *args, **kwargs):
        svg = original(self, *args, **kwargs)
        if self.number == 1:
            svg = svg.replace("</svg>", "<text><tspan>&#x0014;</tspan></text></svg>")
        return svg

    monkeypatch.setattr(page_type, "get_svg_image", svg_with_control)
    stats = host.run(pages="1-3")
    assert stats["pages_imported"] == len(host.batched_strokes) == 3
    assert not stats.get("optional_svg_checks_declined")
    assert not stats["optional_svg_warning"]
