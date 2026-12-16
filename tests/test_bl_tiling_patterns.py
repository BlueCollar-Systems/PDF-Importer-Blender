"""Paint a generated tile into a stepped clip and check its actual visible faces."""

import pymupdf as fitz
import pytest

from pdf_vector_importer.bl_tiling_patterns import pattern_layers


def tiled_page(art, matrix="1 0 0 1 3 2"):
    doc = fitz.open()
    page = doc.new_page(width=100, height=80)
    ref = doc.get_new_xref()
    doc.update_object(
        ref,
        f"""<< /Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1
        /BBox [0 0 8 8] /XStep 10 /YStep 10 /Matrix [{matrix}] /Resources << >> >>""",
    )
    doc.update_stream(ref, art)
    doc.xref_set_key(page.xref, "Resources", f"<< /Pattern << /Cell {ref} 0 R >> >>")
    stream = doc.get_new_xref()
    doc.update_object(stream, "<< >>")
    doc.update_stream(
        stream,
        b"/Pattern cs /Cell scn 17 12 m 85 12 l 85 32 l 53 32 l 53 62 l 17 62 l h f",
    )
    page.set_contents(stream)
    return doc


def inside(point, polygon):
    x, y = point
    return (
        sum(
            (a[1] > y) != (b[1] > y)
            and x < a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            for a, b in zip(polygon, polygon[1:] + polygon[:1], strict=True)
        )
        % 2
    )


@pytest.mark.parametrize("matrix", ["1 0 0 1 3 2", "0 1 -1 0 4 3"])
@pytest.mark.parametrize(
    "art",
    [
        b"1 0 0 rg 0 0 8 8 re f 0 0 0 RG 1 w -2 3 m 10 3 l S",
        # The cell clip follows the pattern. Q restores the full cell for black.
        b"q 1 0 3 8 re W n 1 0 0 rg 0 0 8 8 re f Q 0 g 6 1 1 5 re f",
        # Intersect two cell-local clips, one with an even-odd hole.
        b"q 0 0 6 8 re W n 1 1 7 6 re 2 3 2 3 re W* n "
        b"1 0 0 rg 0 0 8 8 re f Q 0 g 6 1 1 5 re f",
    ],
)
def test_cell_phase_gaps_and_reentrant_clip_match_pdf_renderer(matrix, art):
    with tiled_page(art, matrix) as doc:
        page = doc[0]
        layers, consumed, issues = pattern_layers(page)
        assert not issues
        assert len(layers) == len(consumed) == 2
        pix = page.get_pixmap(matrix=fitz.Matrix(4, 4))
        for x in range(10, 94, 2):
            for y in range(11, 76, 2):
                point = (x + 0.25, y + 0.25)
                color = (1.0, 1.0, 1.0)
                for _, ink, faces in layers:
                    if any(inside(point, face) for face in faces):
                        color = ink
                assert pix.pixel(x * 4 + 1, y * 4 + 1) == pytest.approx(
                    [255 * c for c in color], abs=2
                )


def test_unsupported_cell_pen_is_reported_without_offering_template_geometry():
    with tiled_page(b"0 0 0 RG [2 2] 0 d 1 w 0 1 m 8 7 l S") as doc:
        layers, consumed, issues = pattern_layers(doc[0])
        assert not layers
        assert consumed == {0}
        assert issues[0]["source_draw_order"] == 0


def test_stroked_cubic_dots_repeat_at_their_painted_diameter():
    dot = (
        b"0.8 g 0 0 8 8 re f 0 G 0 g 1 w 5 4 m "
        b"5 4.5523 4.5523 5 4 5 c 3.4477 5 3 4.5523 3 4 c "
        b"3 3.4477 3.4477 3 4 3 c 4.5523 3 5 3.4477 5 4 c h B"
    )
    with tiled_page(dot) as doc:
        layers, _, issues = pattern_layers(doc[0])
        assert not issues
        assert len(layers) == 2
        dots = layers[1][2]
        interior = [face for face in dots if inside((37.0, 44.0), face)]
        assert len(interior) == 1
        xs, ys = zip(*interior[0], strict=True)
        assert max(xs) - min(xs) == pytest.approx(3.0, abs=0.015)
        assert max(ys) - min(ys) == pytest.approx(3.0, abs=0.015)
