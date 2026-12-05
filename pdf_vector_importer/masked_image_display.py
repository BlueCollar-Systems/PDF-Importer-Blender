"""Restore opaque source-image paint above native geometry at verified pixels."""

from array import array
import hashlib
import math
from pathlib import Path


_PAINT = {name: name.replace("_", "-") for name in (
    "fill_path", "stroke_path", "fill_text", "stroke_text", "ignore_text",
    "fill_image", "fill_shade", "fill_image_mask",
)}
_PAINT["fill_image_mask"] = "fill-imgmask"
_STATE = ("clip_path", "clip_stroke_path", "clip_image_mask", "pop_clip",
          "begin_group", "end_group", "render_flags", "set_default_colorspaces")
_UNSUPPORTED = ("clip_text", "clip_stroke_text", "begin_mask", "end_mask", "begin_tile", "end_tile")
_MAX_PIXELS = 1_000_000
_MAX_PAGE_PIXELS = 2_000_000


def _filtered_device(api, target, selected):
    """Replay selected non-text paint with the page's real clipping and transforms."""
    def callback(name):
        def receive(self, context, *args):
            try:
                if name in _PAINT:
                    index = len(self.events)
                    self.events.append(_PAINT[name])
                    if index not in selected:
                        return
                elif name in _UNSUPPORTED:
                    self.unsupported = True
                    return 0 if name == "begin_tile" else None
                getattr(api, "ll_fz_" + name)(target.m_internal, *args)
            except (AttributeError, TypeError, RuntimeError, ValueError):
                # Exceptions cannot safely escape a MuPDF device callback.
                self.unsupported = True
        return receive

    operations = (*_PAINT, *_STATE, *_UNSUPPORTED)
    device_type = type("SelectedImagePaint", (api.FzDevice2,),
                       {name: callback(name) for name in operations})
    device = device_type()
    device.events = []
    device.unsupported = False
    for name in operations:
        getattr(device, "use_virtual_" + name)()
    return device


def _contains(outer, inner):
    return all(math.isfinite(v) for v in (*outer, *inner)) and (
        outer[0] <= inner[0] < inner[2] <= outer[2]
        and outer[1] <= inner[1] < inner[3] <= outer[3])


def _same_bounds(left, right):
    return all(math.isclose(a, b, abs_tol=0.0001, rel_tol=0) for a, b in zip(left, right, strict=True))


def _owned_paint(log, inventory, image):
    bounds = image["bbox"]
    hits = [i for i, (kind, box) in enumerate(log)
            if kind == "fill-image" and _same_bounds(bounds, box)]
    if len(hits) != 1:
        return ()
    start, = hits
    if not any(kind in ("fill-text", "stroke-text", "fill-path", "stroke-path")
               and box[0] < bounds[2] and box[2] > bounds[0]
               and box[1] < bounds[3] and box[3] > bounds[1] for kind, box in log[:start]):
        return ()
    selected = [start]
    # MuPDF exposes a clipped shading as a synthetic inline image. Include its
    # source shading and outline only when the same footprint identifies one mark.
    marks = []
    for row in inventory:
        if row["xref"] == 0 and _contains(bounds, row["bbox"]) and row["width"] and row["height"]:
            x0, y0, x1, y1 = row["bbox"]
            # The shading image's device bounds round to whole pixels while its
            # separate source stroke can straddle the subpixel path boundary.
            dx, dy = 0.5 * (x1 - x0) / row["width"], 0.5 * (y1 - y0) / row["height"]
            marks.append((x0 - dx, y0 - dy, x1 + dx, y1 + dy))
    for index in range(start + 1, len(log) - 1):
        if log[index][0] == "fill-shade" and log[index + 1][0] == "stroke-path":
            matching = [box for box in marks if _contains(box, log[index + 1][1])]
            if len(matching) == 1:
                selected.extend((index, index + 1))
    return tuple(selected)


def _render(page, fitz, image, selected, log):
    x0, y0, x1, y1 = image["bbox"]
    width, height = image["width"], image["height"]
    sx, sy = width / (x1 - x0), height / (y1 - y0)
    api = fitz.mupdf
    matrix = api.FzMatrix(sx, 0, 0, sy, -x0 * sx, -y0 * sy)
    pixmap = fitz.Pixmap(fitz.csRGB, (0, 0, width, height), True)
    pixmap.clear_with()
    draw = api.fz_new_draw_device(matrix, pixmap.this)
    device = draw if selected is None else _filtered_device(api, draw, selected)
    try:
        api.fz_run_page(page.this, device, api.FzMatrix(), api.FzCookie())
    finally:
        api.fz_close_device(draw)
    if selected is not None and (device.unsupported or device.events != [kind for kind, _ in log]):
        return None
    return pixmap


def _matching_pixels(isolated, final):
    """Keep exactly equal opaque RGBA pixels; later editable text stays independent."""
    owned = memoryview(isolated).cast("I")
    original = memoryview(final).cast("I")
    output = array("I", (a if a == b and isolated[i * 4 + 3] == 255 else 0
                         for i, (a, b) in enumerate(zip(owned, original, strict=True))))
    return output.tobytes(), len(output) - output.count(0)


def render_masked_image_displays(page, placements, image_dir, fitz):
    """Yield a certified display layer only for one-to-one source placements."""
    masked = [placement for placement in placements if placement.get("source_soft_mask_xref")]
    if not masked or page.rotation:
        return
    inventory = page.get_image_info(xrefs=True)
    log = page.get_bboxlog()
    remaining = _MAX_PAGE_PIXELS
    for placement in masked:
        xref = placement["xref"]
        matches = [row for row in inventory if row["xref"] == xref]
        if len(matches) != 1:
            continue
        image, = matches
        a, b, c, d, _, _ = image["transform"]
        width, height = image["width"], image["height"]
        if b != 0 or c != 0 or a <= 0 or d <= 0 or not (0 < width * height <= min(remaining, _MAX_PIXELS)):
            continue
        if not _contains(tuple(page.rect), image["bbox"]):
            continue
        selected = _owned_paint(log, inventory, image)
        if not selected:
            continue
        remaining -= width * height
        isolated = _render(page, fitz, image, selected, log)
        if isolated is None:
            continue
        final = _render(page, fitz, image, None, log)
        pixels, count = _matching_pixels(isolated.samples, final.samples)
        if not count:
            continue
        pix = fitz.Pixmap(fitz.csRGB, width, height, pixels, True)
        encoded = pix.tobytes("png")
        digest = hashlib.sha256(encoded).hexdigest()
        path = Path(image_dir) / f"verified_opaque_{digest}.png"
        path.write_bytes(encoded)
        yield ({**placement, "path": str(path), "source_kind": "verified_opaque_display",
                "source_content_sha256": digest, "source_image_count": 0},
               {"page": placement["page_number"], "xref": xref, "mask_xref": placement["source_soft_mask_xref"],
                "source_paint_indices": list(selected), "verified_opaque_pixels": count,
                "size": [width, height], "png_sha256": digest})


def add_masked_image_displays(page, native_images, collection, image_dir, fitz, create_plane, cache, source_sha256):
    placements = [p for _, p in native_images if p.get("source_soft_mask_xref")]
    if not placements:
        return []
    import bpy
    from mathutils import Vector

    records = []
    for display, record in render_masked_image_displays(page, placements, image_dir, fitz):
        bpy.context.view_layer.update()
        top = max((max((obj.matrix_world @ Vector(p)).z for p in obj.bound_box)
                   for obj in collection.all_objects
                   if obj.type in {"FONT", "CURVE", "MESH"} and not obj.hide_render), default=0)
        obj = create_plane(display, collection, z_offset_m=top + .00005, image_cache=cache)
        if obj is None:
            raise RuntimeError("Verified opaque display texture could not be packed")
        obj.name = f"PDF Verified Image Paint {record['page']}-{record['xref']}"
        obj["pdf_display_aid"] = "verified_opaque_image_paint"
        obj["pdf_source_paint_indices"] = record["source_paint_indices"]
        obj["pdf_verified_opaque_pixels"] = record["verified_opaque_pixels"]
        obj["pdf_source_document_sha256"] = source_sha256
        records.append({**record, "source_pdf_sha256": source_sha256, "object": obj.name})
    return records
