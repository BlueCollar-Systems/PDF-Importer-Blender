import pytest

from pdf_vector_importer.compound_paint_order import _svg_covered_clips
from pdf_vector_importer.image_paint_order import _svg_images
from pdf_vector_importer.opaque_rectangle_proof import _svg_rects
from pdf_vector_importer.triangle_paint_order import _svg_triangles


@pytest.mark.parametrize("read_proof", [_svg_rects, _svg_triangles, _svg_covered_clips,
                                       lambda svg: _svg_images(svg, None)])
def test_invalid_character_reference_declines_the_optional_paint_proof(read_proof):
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><text>&#x14;</text></svg>'
    assert read_proof(svg) == []
