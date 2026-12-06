from __future__ import annotations

import time

import pytest

from pdf_vector_importer.pdfcadcore.primitives import NormalizedText, PageData
from pdf_vector_importer.pdfcadcore.resolved_scale import (
    _without_temporal_context,
    resolve_page_scale,
)


def _page(*values: str) -> PageData:
    return PageData(
        page_number=1,
        width=1000.0,
        height=700.0,
        text_items=[
            NormalizedText(
                id=index,
                text=value,
                normalized=value.upper(),
                insertion=(900.0, 100.0),
            )
            for index, value in enumerate(values, start=1)
        ],
    )


@pytest.mark.parametrize(
    "temporal_text",
    (
        "5/27/2016 9:10:47 AM",
        "9:10:47 AM",
        "PRINTED 9:10:47",
        "PRINTED 23:10:47",
        "ISSUED 5-27-2016",
        "PRINTED 9:10 AM",
    ),
)
def test_titleblock_dates_and_times_are_not_scale_evidence(temporal_text: str) -> None:
    resolved = resolve_page_scale(_page(temporal_text))

    assert resolved.factor == pytest.approx(1.0)
    assert resolved.source == "default"
    assert resolved.confidence == pytest.approx(0.0)


def test_temporal_noise_does_not_hide_valid_architectural_scale() -> None:
    resolved = resolve_page_scale(
        _page("5/27/2016 9:10:47 AM", 'SCALE: 1/4" = 1\'-0"')
    )

    assert resolved.factor == pytest.approx(48.0)
    assert resolved.source == "titleblock"


def test_temporal_noise_does_not_hide_valid_ratio_scale() -> None:
    resolved = resolve_page_scale(_page("9:10:47 AM", "SCALE 1:50"))

    assert resolved.factor == pytest.approx(50.0)
    assert resolved.source == "titleblock"


def test_same_text_item_date_does_not_hide_valid_ratio_scale() -> None:
    resolved = resolve_page_scale(_page("ISSUED 5/27/2016 SCALE 1:50"))

    assert resolved.factor == pytest.approx(50.0)
    assert resolved.source == "titleblock"
    assert resolved.notation == "ISSUED 5/27/2016 SCALE 1:50"


def test_same_text_item_date_does_not_hide_valid_architectural_scale() -> None:
    resolved = resolve_page_scale(_page('5/27/2016 SCALE: 1/4" = 1\'-0"'))

    assert resolved.factor == pytest.approx(48.0)
    assert resolved.source == "titleblock"
    assert resolved.notation == '5/27/2016 SCALE: 1/4" = 1\'-0"'


@pytest.mark.parametrize(
    "spacing_note",
    (
        "10@11=9'-2",
        "12@11=11'-0",
        "11@11=10'-1",
        "8@4=2'-8",
        "3@4=1'-0",
        '10 @ 11" = 9\'-2"',
        '10 SP @ 4" = 3\'-4"',
        '10 TREADS @ 11" = 9\'-2"',
        '6X11=5\'-6"',
        '6 x 11" = 5\'-6"',
        '(10) @ 11" = 9\'-2"',
        '10 BALUSTERS @ 4" = 3\'-4"',
        '10 SPCS @ 11" = 9\'-2"',
        '17R @ 7" = 9\'-11"',
        '16T @ 11" = 14\'-8"',
        "11 = 9'-2",
    ),
)
def test_spacing_and_repeat_count_notes_are_not_scale_evidence(spacing_note: str) -> None:
    resolved = resolve_page_scale(_page(spacing_note))

    assert resolved.factor == pytest.approx(1.0)
    assert resolved.source == "default"
    assert resolved.confidence == pytest.approx(0.0)


def test_spacing_note_on_same_line_does_not_hide_valid_scale() -> None:
    resolved = resolve_page_scale(_page('10@11=9\'-2 SCALE: 1/4" = 1\'-0"'))
    sheet_dim = resolve_page_scale(_page('24X36 SHEET: 1/4" = 1\'-0"'))
    plate_dim = resolve_page_scale(_page('PL 3/8 X 6 - SCALE: 1" = 1\'-0"'))

    assert resolved.factor == pytest.approx(48.0)
    assert resolved.source == "titleblock"
    assert sheet_dim.factor == pytest.approx(48.0)
    assert plate_dim.factor == pytest.approx(12.0)


def test_mixed_fraction_and_engineering_scales_remain_valid() -> None:
    mixed = resolve_page_scale(_page('1-1/2" = 1\'-0"'))
    eng = resolve_page_scale(_page('1" = 10\''))

    assert mixed.factor == pytest.approx(8.0)
    assert eng.factor == pytest.approx(120.0)


def test_spacing_regex_stays_linear_on_long_letter_runs_and_preserves_word_x_scales() -> None:
    for payload in ("1 " + "A" * 5000, "1 " + "X" * 5000, "1 " + "A." * 2500):
        t0 = time.monotonic()
        cleaned = _without_temporal_context(payload)
        elapsed = time.monotonic() - t0
        assert cleaned == payload
        assert elapsed < 0.5, f"spacing regex took {elapsed:.3f}s on {len(payload)} chars"

    assert resolve_page_scale(_page('2 BOX 3/4" = 1\'-0"')).factor == pytest.approx(16.0)
    assert resolve_page_scale(_page('TYP 2 APPROX 1/4" = 1\'-0"')).factor == pytest.approx(48.0)
    assert resolve_page_scale(_page('DETAIL 2 MAX 1" = 1\'-0"')).factor == pytest.approx(12.0)


def test_equal_spacing_dimensions_do_not_set_page_scale() -> None:
    for note in ("7@4=2'-4", '6 @ 3 1/2" = 1\u2032-9\u2033',
                 '3 @ 1/2 in = 1 1/2 inches', "4@3.5=14",
                 "4@1'-6=6'-0", '2 @ 1\u2032-2 1/2\u2033 = 2\u2032-5\u2033'):
        assert resolve_page_scale(_page(note)).source == "default", note


def test_scale_beside_equal_spacing_dimensions_is_preserved() -> None:
    note = "7@4=2'-4"
    for scale, expected in (("1:75", 75.0), ('1/8" = 1\'-0"', 96.0)):
        for text in (f"{note}  SCALE {scale}", f"SCALE {scale}  {note}"):
            assert resolve_page_scale(_page(text)).factor == expected, text


def test_unrelated_dimensions_before_a_real_scale_do_not_consume_its_equation() -> None:
    for note in ('4 x 4 POST', '4 @ 6" O.C.'):
        assert resolve_page_scale(_page(f'{note}  SCALE: 1/8" = 1\'-0"')).factor == 96.0


def test_written_spacing_units_leave_adjacent_scales_intact() -> None:
    for note in (
        "3 @ 1/2 in = 1 1/2 inches",
        "3 SPACES @ 1 ft 6 in. = 4 ft 6 in.",
        "3 @ 4 in. O.C. = 1 ft.",
    ):
        assert resolve_page_scale(_page(note)).source == "default", note
        for drawing_scale, factor in (("SCALE: 1:25", 25.0), ('1/4" = 1\'-0"', 48.0)):
            for text in (f"{note}; {drawing_scale}", f"{drawing_scale}; {note}"):
                assert resolve_page_scale(_page(text)).factor == factor, text


def test_spacing_clause_without_an_equation_preserves_long_whitespace() -> None:
    note = "3 @ 4" + " " * 5000 + "POST"
    start = time.monotonic()
    assert _without_temporal_context(note) == note
    assert time.monotonic() - start < 0.5
