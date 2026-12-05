import hashlib

import pymupdf as fitz

from pdf_vector_importer.masked_image_display import _matching_pixels, _owned_paint, render_masked_image_displays


def test_only_identical_fully_opaque_pixels_are_eligible():
    opaque = bytes((22, 44, 88, 255))
    translucent = bytes((9, 8, 7, 33))
    later = bytes((200, 10, 20, 255))
    pixels, count = _matching_pixels(opaque + translucent + opaque, opaque + translucent + later)
    assert count == 1
    assert pixels == opaque + bytes(8)


def test_render_keeps_later_text_and_transparent_image_pixels_editable(tmp_path):
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=80)
        page.draw_line((5, 35), (90, 35), color=(0, 0, 0), width=3)
        rgb = bytes((255, 255, 255)) * 2400
        rgb_png = fitz.Pixmap(fitz.csRGB, 60, 40, rgb, False).tobytes("png")
        mask = bytes(60) * 2 + bytes((255,)) * 2280
        mask_png = fitz.Pixmap(fitz.csGRAY, 60, 40, mask, False).tobytes("png")
        xref = page.insert_image((10, 10, 70, 50), stream=rgb_png, mask=mask_png)
        page.insert_text((18, 38), "TEST", color=(1, 0, 0))
        asset = {"xref": xref, "source_soft_mask_xref": page.get_images()[0][1], "page_number": 1}
        (display, record), = render_masked_image_displays(page, [asset], tmp_path, fitz)
        packed = (tmp_path / f"verified_opaque_{record['png_sha256']}.png").read_bytes()
        assert hashlib.sha256(packed).hexdigest() == record["png_sha256"]
        pixels = fitz.Pixmap(packed)
        assert pixels.pixel(2, 0)[3] == 0
        assert pixels.pixel(2, 10) == (255, 255, 255, 255)
        assert 0 < record["verified_opaque_pixels"] < 2280
        assert len(record["source_paint_indices"]) == 1
        assert display["source_kind"] == "verified_opaque_display"
        page.set_rotation(90)
        assert not list(render_masked_image_displays(page, [asset], tmp_path, fitz))
        page.set_rotation(0)
        page.insert_image((70, 10, 100, 30), xref=xref)
        # Refresh the renderer's per-page image inventory after the edit.
        page = doc.reload_page(page)
        assert not list(render_masked_image_displays(page, [asset], tmp_path, fitz))


def test_shading_requires_a_contained_unique_renderer_image_and_adjacent_stroke():
    bounds = (10, 10, 90, 90)
    image = {"bbox": bounds}
    mark = {"xref": 0, "bbox": (25, 25, 36, 36), "width": 11, "height": 11}
    log = [("fill-path", bounds), ("fill-image", bounds), ("fill-shade", (-100, -100, 100, 100)),
           ("stroke-path", (25, 24.8, 36, 36)), ("fill-text", bounds)]
    assert _owned_paint(log, [mark], image) == (1, 2, 3)
    assert _owned_paint(log, [mark, mark], image) == (1,)
    assert _owned_paint(log + [("fill-image", bounds)], [mark], image) == ()
    assert _owned_paint(log[1:], [mark], image) == ()
