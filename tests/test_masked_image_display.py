import hashlib
import sys
import types

import pymupdf as fitz
import pytest

from pdf_vector_importer import masked_image_display
from pdf_vector_importer.masked_image_display import (
    _matching_pixels,
    _owned_paint,
    add_masked_image_displays,
    masked_image_display_warning,
    render_masked_image_displays,
)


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


# --- Step-down: a display plane that cannot be built or proven never costs the page ---

def _stamp_page(doc):
    """Fictional sheet: a line, then a soft-masked image over it, then later text."""
    page = doc.new_page(width=100, height=80)
    page.draw_line((5, 35), (90, 35), color=(0, 0, 0), width=3)
    rgb_png = fitz.Pixmap(fitz.csRGB, 60, 40, bytes((255, 255, 255)) * 2400, False).tobytes("png")
    mask_png = fitz.Pixmap(fitz.csGRAY, 60, 40, bytes(120) + bytes((255,)) * 2280, False).tobytes("png")
    xref = page.insert_image((10, 10, 70, 50), stream=rgb_png, mask=mask_png)
    page.insert_text((18, 38), "D042", color=(1, 0, 0))
    return page, {"xref": xref, "source_soft_mask_xref": page.get_images()[0][1], "page_number": 1}


class _Obj:
    def __init__(self, name):
        self.name = name
        self.props = {}

    def __setitem__(self, key, value):
        self.props[key] = value


class _LabelFails(_Obj):
    def __setitem__(self, key, value):
        raise TypeError("custom property refused")


class _Objects(list):
    def __init__(self, items, remove_works=True):
        super().__init__(items)
        self.remove_works = remove_works

    def remove(self, obj, do_unlink=False):
        assert do_unlink
        if not self.remove_works:
            raise RuntimeError("object is locked")
        list.remove(self, obj)


def _fake_blender(monkeypatch, objects):
    bpy = types.SimpleNamespace(
        data=types.SimpleNamespace(objects=objects),
        context=types.SimpleNamespace(view_layer=types.SimpleNamespace(update=lambda: None)),
    )
    monkeypatch.setitem(sys.modules, "bpy", bpy)
    monkeypatch.setitem(sys.modules, "mathutils", types.SimpleNamespace(Vector=lambda p: p))
    return bpy


@pytest.mark.parametrize("mode,reason,removed", [
    ("returns_none", "display_plane_not_created", 0),
    ("raises_after_link", "display_plane_failed", 1),
    ("label_fails", "display_plane_failed", 1),
])
def test_plane_that_cannot_be_built_steps_down_and_keeps_the_source_image(
    monkeypatch, tmp_path, mode, reason, removed
):
    source = _Obj("PDF_Image_1_D042")
    objects = _Objects([source])
    _fake_blender(monkeypatch, objects)
    collection = types.SimpleNamespace(all_objects=[])

    def create_plane(display, collection, *, z_offset_m, image_cache):
        assert display["source_kind"] == "verified_opaque_display"
        if mode == "returns_none":
            return None
        obj = _Obj("partial") if mode == "raises_after_link" else _LabelFails("partial")
        objects.append(obj)
        if mode == "raises_after_link":
            raise RuntimeError("texture could not be packed")
        return obj

    with fitz.open() as doc:
        page, asset = _stamp_page(doc)
        before = dict(asset)
        warnings = []
        records = add_masked_image_displays(page, [(source, asset)], collection, tmp_path, fitz,
                                            create_plane, None, "a" * 64, warnings=warnings)
    assert records == []
    assert list(objects) == [source]
    assert asset == before
    row, = warnings
    assert row["reason"] == reason
    assert (row["page"], row["xref"], row["mask_xref"]) == (1, asset["xref"], asset["source_soft_mask_xref"])
    assert row["delivered"] == "source_image_placement"
    assert row["partial_objects_removed"] == removed
    assert ("RuntimeError" in row["detail"]) is (mode == "raises_after_link")


def test_partial_plane_that_cannot_be_removed_stays_terminal(monkeypatch, tmp_path):
    source = _Obj("PDF_Image_1_D042")
    objects = _Objects([source], remove_works=False)
    _fake_blender(monkeypatch, objects)

    def create_plane(display, collection, **_kwargs):
        objects.append(_Obj("partial"))
        raise RuntimeError("texture could not be packed")

    with fitz.open() as doc:
        page, asset = _stamp_page(doc)
        with pytest.raises(RuntimeError, match="could not be removed"):
            add_masked_image_displays(page, [(source, asset)], types.SimpleNamespace(all_objects=[]),
                                      tmp_path, fitz, create_plane, None, "a" * 64, warnings=[])


def test_built_plane_is_labelled_and_recorded_without_a_warning(monkeypatch, tmp_path):
    source = _Obj("PDF_Image_1_D042")
    objects = _Objects([source])
    _fake_blender(monkeypatch, objects)

    def create_plane(display, collection, **_kwargs):
        obj = _Obj("plane")
        objects.append(obj)
        return obj

    with fitz.open() as doc:
        page, asset = _stamp_page(doc)
        warnings = []
        record, = add_masked_image_displays(page, [(source, asset)], types.SimpleNamespace(all_objects=[]),
                                            tmp_path, fitz, create_plane, None, "a" * 64, warnings=warnings)
    assert warnings == []
    plane = objects[-1]
    assert record["object"] == plane.name == f"PDF Verified Image Paint 1-{asset['xref']}"
    assert plane.props["pdf_display_aid"] == "verified_opaque_image_paint"


class _RendererFault(Exception):
    """MuPDF's own errors derive from Exception, not RuntimeError."""


@pytest.mark.parametrize("fault,reason", [
    ("render_raises", "proof_error"),
    ("replay_unverified", "paint_replay_not_verified"),
    ("too_large", "image_too_large_to_verify"),
    ("inventory_raises", "renderer_inventory_failed"),
])
def test_unprovable_masked_image_records_one_step_down_row(monkeypatch, tmp_path, fault, reason):
    def raise_fault(*_args, **_kwargs):
        raise _RendererFault("damaged content stream")

    if fault == "render_raises":
        monkeypatch.setattr(masked_image_display, "_render", raise_fault)
    elif fault == "replay_unverified":
        monkeypatch.setattr(masked_image_display, "_render", lambda *_a, **_k: None)
    elif fault == "too_large":
        monkeypatch.setattr(masked_image_display, "_MAX_PIXELS", 100)
    with fitz.open() as doc:
        page, asset = _stamp_page(doc)
        if fault == "inventory_raises":
            monkeypatch.setattr(page, "get_bboxlog", raise_fault)
        warnings = []
        assert list(render_masked_image_displays(page, [asset], tmp_path, fitz, warnings)) == []
    row, = warnings
    assert row["reason"] == reason
    assert row["xref"] == asset["xref"]
    assert ("_RendererFault" in row["detail"]) is (fault in {"render_raises", "inventory_raises"})
    assert not list(tmp_path.glob("verified_opaque_*.png"))


def test_image_not_painted_over_earlier_content_needs_no_display_and_no_warning(tmp_path):
    with fitz.open() as doc:
        page = doc.new_page(width=100, height=80)
        rgb_png = fitz.Pixmap(fitz.csRGB, 20, 20, bytes((255, 255, 255)) * 400, False).tobytes("png")
        mask_png = fitz.Pixmap(fitz.csGRAY, 20, 20, bytes((255,)) * 400, False).tobytes("png")
        xref = page.insert_image((10, 10, 30, 30), stream=rgb_png, mask=mask_png)
        asset = {"xref": xref, "source_soft_mask_xref": page.get_images()[0][1], "page_number": 1}
        warnings = []
        assert list(render_masked_image_displays(page, [asset], tmp_path, fitz, warnings)) == []
    assert warnings == []


def test_display_warning_sentence_names_pages_once():
    assert masked_image_display_warning([]) == ""
    one = masked_image_display_warning([{"page": 3}, {"page": 3}, {"page": None}])
    assert one.startswith("A masked image such as a review stamp could not be shown above the drawing on page 3.")
    assert "source image was still imported" in one
    many = masked_image_display_warning([{"page": p} for p in (12, 2, "x", 0, *range(20, 31))])
    assert "on pages 2, 12, 20, 21," in many and "and 3 more." in many
