import xml.etree.ElementTree as ET

import pytest

from pdf_vector_importer.compound_paint_order import _svg_covered_clips
from pdf_vector_importer.image_paint_order import _svg_images
from pdf_vector_importer.opaque_rectangle_proof import _svg_rects
from pdf_vector_importer.pdf_paint_proof import parse_paint_svg
from pdf_vector_importer.triangle_paint_order import _svg_triangles


@pytest.mark.parametrize("read_proof", [_svg_rects, _svg_triangles, _svg_covered_clips,
                                       lambda svg: _svg_images(svg, None)])
def test_invalid_paint_attribute_declines_the_optional_paint_proof(read_proof):
    svg = '<svg xmlns="http://www.w3.org/2000/svg" opacity="&#x14;"/>'
    assert read_proof(svg) == []


@pytest.mark.parametrize("label", [
    '<text><tspan>A&#x14;</tspan>&#20;</text>',
    '<use href="#glyph" data-text="&#20;"/>',
])
def test_bad_renderer_text_label_keeps_other_paint_evidence(label):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg">' + label
           + '<path d="M2 3H8V10H2Z" fill="#ab2122"/></svg>')
    clean = svg.replace("&#x14;", "X").replace("&#20;", "X")
    expected = _svg_rects(clean)
    assert expected
    assert _svg_rects(svg) == expected


@pytest.mark.parametrize("content", [
    '<path d="&#x14;"/>', '<text fill="&#20;">T</text>', '<g>&#20;</g>',
    '<use data-text="ok" href="&#x14;"/>', '<text>&#x14;</text><g>',
    '<text>&#x14;</text><path clip-path="url(#&#x14;)"/>',
])
def test_unsupported_malformed_renderer_output_stays_unverified(content):
    with pytest.raises(ET.ParseError):
        parse_paint_svg('<svg xmlns="http://www.w3.org/2000/svg">' + content + '</svg>')
