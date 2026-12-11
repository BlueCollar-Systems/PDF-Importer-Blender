"""Normal extraction of clipped pen areas and opaque CAD label backgrounds."""

import pytest

from pdf_vector_importer.pdfcadcore.primitive_extractor import extract_page
from pdf_vector_importer.bl_visible_strokes import apply_visible_paint

fitz = pytest.importorskip("pymupdf")


def extract_visible(page, page_num, *, scale, map_dashes=True):
    result = extract_page(page, page_num, scale=scale)
    apply_visible_paint(page, result, scale, True, map_dashes)
    return result


def drawing(content, rotate=0):
    doc = fitz.open()
    page = doc.new_page(width=100, height=100)
    page.insert_font(fontname="helv")
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, content.encode("ascii"))
    page.set_contents(xref)
    page.set_rotation(rotate)
    return doc


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_hatch_and_background_cut_out_only_later_opaque_rectangle(rotate):
    content = (
        "q 10 10 80 80 re W n 0.8 g 10 10 80 80 re f "
        "1 0 0 RG 2 w 0 50 m 100 50 l S Q 1 g 40 30 20 40 re f"
    )
    with drawing(content, rotate) as doc:
        result = extract_visible(doc[0], 1, scale=72 / 25.4)
        ink = [p for p in result.primitives if getattr(p, "source_stroke_face", False)]
        assert len(ink) == 2
        assert sum(abs(p.area) for p in ink) == pytest.approx(120)
        background = [p for p in result.primitives if p.source_draw_order == 0]
        assert sum(abs(p.area) for p in background) == pytest.approx(80 * 80 - 20 * 40)
        assert all(p.source_draw_order == 1 for p in ink)
        assert len(result._source_drawings) == 3
        from pdf_vector_importer.bl_compound_fills import grouped_fill_primitives

        assert grouped_fill_primitives(result) == result.primitives


def test_dash_phase_and_continuous_wire_option_across_label():
    content = (
        "1 w [7 3] 2 d 5 50 m 95 50 l S 1 g 40 30 20 40 re f "
        "0 g BT /helv 6 Tf 43 48 Td (A) Tj ET"
    )
    with drawing(content) as doc:

        def endpoints(map_dashes):
            page = extract_visible(doc[0], 1, scale=72 / 25.4, map_dashes=map_dashes)
            assert page.text_items[0].text == "A"
            return [
                (round(p.points[0][0]), round(p.points[-1][0]))
                for p in page.primitives
                if p.source_draw_order == 0
            ]

        assert endpoints(False) == [(5, 40), (60, 95)]
        assert endpoints(True) == [
            (5, 10),
            (13, 20),
            (23, 30),
            (33, 40),
            (63, 70),
            (73, 80),
            (83, 90),
            (93, 95),
        ]


def test_unqualified_cover_retains_earlier_stroke():
    content = (
        "1 w 5 50 m 95 50 l S q 41 41 2 2 re W n 1 g 40 30 20 40 re f Q "
        "0 g BT /helv 6 Tf 43 48 Td (A) Tj ET"
    )
    with drawing(content) as doc:
        page = extract_visible(doc[0], 1, scale=72 / 25.4)
        stroke = next(p for p in page.primitives if p.source_draw_order == 0)
        start, end = stroke.points
        assert start == pytest.approx((5, 50))
        assert end == pytest.approx((95, 50))


def test_projecting_diagonal_is_cut_to_the_later_clipped_fill():
    # The larger rectangle paints only within its clip. The projecting end
    # and the parts of the diagonal outside that window must survive.
    content = ("2 J 2 w 10 10 m 50 50 l S q 20 20 15 15 re W n "
               "1 g 5 5 75 75 re f Q")
    with drawing(content) as doc:
        data = extract_visible(doc[0], 1, scale=72 / 25.4)
        ink = [p for p in data.primitives if p.source_draw_order == 0]
        assert all(p.source_stroke_face for p in ink)
        assert min(x for p in ink for x, y in p.points) == pytest.approx(10-2**.5)
        assert max(x for p in ink for x, y in p.points) == pytest.approx(50+2**.5)
        # Clipping the width-two diagonal strip from a 15-by-15 square
        # leaves two corner triangles outside the strip.
        covered = 15**2 - (15-2**.5)**2
        assert sum(p.area for p in ink) == pytest.approx((40*2**.5+2)*2-covered)
