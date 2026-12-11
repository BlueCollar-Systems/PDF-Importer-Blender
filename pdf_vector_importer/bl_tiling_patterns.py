"""Editable opaque vector cells from MuPDF's tiling device events."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .pdfcadcore.drawing_clips import _clip_contour, _contours
from .bl_visible_strokes import _bounds, _overlap


@dataclass
class _Tile:
    start: int
    area: object
    view: object
    dx: float
    dy: float
    matrix: object
    unsupported: bool
    stop: int = 0


def _spans(page, fitz):
    """Bind each tile to get_drawings' paint sequence (including non-path paint)."""
    api = fitz.mupdf

    class Tiles(api.FzDevice2):
        def paint(self, *args):
            self.order += 1

        fill_text = stroke_text = ignore_text = fill_shade = fill_image = (
            fill_image_mask
        ) = paint

        def fill_path(self, ctx, path, rule, matrix, space, color, alpha, params):
            if self.stack and params.op:
                self.stack[-1].unsupported = True
            self.order += 1

        def stroke_path(self, ctx, path, style, matrix, space, color, alpha, params):
            if self.stack:
                a, b, c, d = matrix.a, matrix.b, matrix.c, matrix.d
                if (
                    params.op
                    or not math.isclose(a * a + b * b, c * c + d * d, rel_tol=1e-6)
                    or not math.isclose(a * c + b * d, 0.0, abs_tol=1e-8)
                ):
                    self.stack[-1].unsupported = True
            self.order += 1

        def clip_path(self, *args):
            self.clips.append(True)
            if self.stack:
                self.stack[-1].unsupported = True

        def unsupported_clip(self, *args):
            self.clips.append(False)
            if self.stack:
                self.stack[-1].unsupported = True

        begin_mask = clip_text = clip_stroke_text = clip_stroke_path = (
            clip_image_mask
        ) = unsupported_clip

        def pop_clip(self, *args):
            self.clips.pop()

        def begin_group(self, *args):
            self.groups += 1
            if self.stack:
                self.stack[-1].unsupported = True

        begin_layer = begin_group

        def end_group(self, *args):
            self.groups -= 1

        end_layer = end_group

        def begin_tile(self, ctx, area, view, dx, dy, matrix, *ids):
            transform = fitz.Matrix(
                matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f
            )
            if self.stack:
                self.stack[-1].unsupported = True
            self.stack.append(
                _Tile(
                    self.order,
                    fitz.Rect(area),
                    fitz.Rect(view),
                    dx,
                    dy,
                    transform,
                    bool(self.stack or self.groups or not all(self.clips)),
                )
            )
            return 0

        def end_tile(self, *args):
            tile = self.stack.pop()
            tile.stop = self.order
            self.spans.append(tile)

    device = Tiles()
    device.order = device.groups = 0
    device.stack, device.spans, device.clips = [], [], []
    for event in (
        "fill_path",
        "stroke_path",
        "fill_text",
        "stroke_text",
        "ignore_text",
        "fill_shade",
        "fill_image",
        "fill_image_mask",
        "begin_mask",
        "clip_text",
        "clip_stroke_text",
        "clip_path",
        "clip_stroke_path",
        "clip_image_mask",
        "pop_clip",
        "begin_group",
        "end_group",
        "begin_layer",
        "end_layer",
    ):
        getattr(device, "use_virtual_" + event)()
    device.use_virtual_begin_tile()
    device.use_virtual_end_tile()
    try:
        api.fz_run_page(
            page.this, device, api.FzMatrix(*page.derotation_matrix), api.FzCookie()
        )
    finally:
        api.fz_close_device(device)
    return device.spans


def _clip_boxes(row):
    """Disjoint strips of a simple rectilinear path, including re-entrant corners."""
    contours, curved = _contours(row["items"])
    if curved or len(contours) != 1:
        raise ValueError("complex pattern clip")
    points = contours[0]
    edges = list(zip(points, points[1:] + points[:1], strict=True))
    if len(edges) > 512 or any(x != u and y != v for (x, y), (u, v) in edges):
        raise ValueError("non-rectilinear pattern clip")
    levels = sorted({y for _, y in points})
    boxes = []
    for top, bottom in zip(levels, levels[1:], strict=False):
        middle = (top + bottom) / 2
        xs = sorted(x for (x, y), (_, v) in edges if min(y, v) < middle < max(y, v))
        boxes.extend(
            (l, top, r, bottom) for l, r in zip(xs[::2], xs[1::2], strict=True) if l < r
        )
    return boxes


def _intersection(a, b):
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def _outer_loop(points, half_width):
    """Offset a convex filled loop along its outward normals for a miter pen."""
    area = sum(
        x * v - y * u
        for (x, y), (u, v) in zip(points, points[1:] + points[:1], strict=True)
    )
    sign = 1 if area > 0 else -1
    normals = []
    for (x, y), (u, v) in zip(points, points[1:] + points[:1], strict=True):
        length = math.hypot(u - x, v - y)
        if not length:
            raise ValueError("degenerate cell path")
        normals.append((sign * (v - y) / length, sign * (x - u) / length))
    result = []
    turn = 0.0
    for i, (x, y) in enumerate(points):
        a, b = normals[i - 1]
        c, d = normals[i]
        turn += math.atan2(a * d - b * c, a * c + b * d)
        divisor = 1 + a * c + b * d
        if (
            sign * (a * d - b * c) < -1e-7
            or divisor <= 0
            or (half_width and divisor < 1)
        ):
            raise ValueError("nonconvex or sharp stroked cell path")
        result.append(
            (x + half_width * (a + c) / divisor, y + half_width * (b + d) / divisor)
        )
    if not math.isclose(abs(turn), math.tau, abs_tol=1e-6):
        raise ValueError("self-intersecting cell contour")
    return result


def _cell_polygons(row):
    """Isolated butt-ended segments and disjoint convex fills with optional outlines."""
    stroked = "s" in row["type"]
    filled = "f" in row["type"]
    if (
        stroked
        and (
            row["dashes"] != "[] 0"
            or row["stroke_opacity"] != 1
            or row["width"] <= 0
            or tuple(row["lineCap"]) != (0, 0, 0)
        )
    ) or (filled and row["fill_opacity"] != 1):
        raise ValueError("unsupported pattern pen or opacity")
    items = row["items"]
    if all(item[0] == "l" for item in items) and all(
        a[-1] != b[1] for a, b in zip(items, items[1:], strict=False)
    ):
        if not stroked:
            return []
        polygons = []
        for _, (x, y), (u, v) in items:
            length = math.hypot(u - x, v - y)
            if length:
                scale = row["width"] / (2 * length)
                nx, ny = (y - v) * scale, (u - x) * scale
                polygons.append(
                    [
                        (x + nx, y + ny),
                        (u + nx, v + ny),
                        (u - nx, v - ny),
                        (x - nx, y - ny),
                    ]
                )
        return polygons
    if not filled or (
        stroked and (row["color"] != row["fill"] or row["lineJoin"] != 0)
    ):
        raise ValueError("unsupported compound cell pen")
    loops, _ = _contours(items)
    if not loops or len(loops) > 2048:
        raise ValueError("unsupported cell contours")
    # Nested subpaths can be holes. Do not turn them into independently filled faces.
    boxes = sorted(_bounds(loop) for loop in loops)
    active = []
    for box in boxes:
        active = [b for b in active if b[2] > box[0]]
        if any(_overlap(b, box) for b in active):
            raise ValueError("overlapping cell contours")
        active.append(box)
    return [_outer_loop(loop, row["width"] / 2 if stroked else 0.0) for loop in loops]


def _transform(points, matrix):
    a, b, c, d, e, f = matrix
    return [(a * x + c * y + e, b * x + d * y + f) for x, y in points]


def _corners(box):
    l, t, r, b = box
    return [(l, t), (r, t), (r, b), (l, b)]


def _expand(span, rows, scopes, sheet):
    area, view, dx, dy, matrix = span.area, span.view, span.dx, span.dy, span.matrix
    if (
        span.unsupported
        or matrix.a * matrix.d == matrix.b * matrix.c
        or dx == 0
        or dy == 0
        or not all(math.isfinite(v) for v in (*area, *view, *matrix, dx, dy))
    ):
        raise ValueError("unsupported tile transform, pen or compositing scope")
    inverse = ~matrix
    cell = tuple(view)
    boxes = [sheet]
    for scope in scopes:
        if scope["type"] != "clip":
            raise ValueError("pattern in compositing group")
        boxes = [
            _intersection(a, b)
            for b in _clip_boxes(scope)
            for a in boxes
            if _overlap(a, b)
        ]
    if not rows or sum(len(row["type"]) for row in rows) != span.stop - span.start:
        raise ValueError("non-vector pattern cell")
    sx, sy = abs(dx), abs(dy)
    if sx < view.width or sy < view.height:
        raise ValueError("overlapping pattern cells")
    layers = []
    work = 0
    for row in rows:
        if row["level"] != len(scopes) or row.get("layer"):
            raise ValueError("nested cell clip or layer")
        pieces = [
            _clip_contour(_transform(p, inverse), cell) for p in _cell_polygons(row)
        ]
        pieces = [(p, _bounds(p)) for p in pieces if p]
        faces = []
        for clip in boxes:
            bounds = _bounds(_transform(_corners(clip), inverse))
            if not pieces or not _overlap(bounds, area):
                continue
            box = _intersection(bounds, area)
            xs = range(
                math.floor((box[0] - cell[2]) / sx) + 1,
                math.ceil((box[2] - cell[0]) / sx),
            )
            ys = range(
                math.floor((box[1] - cell[3]) / sy) + 1,
                math.ceil((box[3] - cell[1]) / sy),
            )
            work += len(xs) * len(ys) * sum(len(p) for p, _ in pieces)
            if work > 1_000_000:
                raise ValueError("pattern expansion exceeds vertex budget")
            for i in xs:
                for j in ys:
                    tx, ty = i * sx, j * sy
                    local = (box[0] - tx, box[1] - ty, box[2] - tx, box[3] - ty)
                    for poly, bounds in pieces:
                        if _overlap(bounds, local):
                            cut = _clip_contour(poly, local)
                            if cut:
                                painted = _transform(
                                    [(x + tx, y + ty) for x, y in cut], matrix
                                )
                                clipped = _clip_contour(painted, clip)
                                if clipped:
                                    faces.append(clipped)
        if faces:
            layers.append((row["seqno"], row.get("color") or row["fill"], faces))
    return layers


def pattern_layers(page):
    """Return page-space faces, consumed cell orders and item-scoped failures."""
    import pymupdf as fitz

    if not isinstance(page, getattr(fitz, "Page", ())):
        return [], set(), []
    # The page resource dictionary may be inherited, or the pattern may live in a Form.
    doc = page.parent
    if (
        doc.xref_get_key(page.xref, "Resources")[0] != "null"
        and doc.xref_get_key(page.xref, "Resources/Pattern")[0] == "null"
    ):
        if doc.xref_get_key(page.xref, "Resources/XObject")[0] == "null":
            return [], set(), []
        forms = page.get_xobjects()
        if all(
            doc.xref_get_key(ref, "Resources/Pattern")[0] == "null" for ref, *_ in forms
        ):
            return [], set(), []
    spans = _spans(page, fitz)
    if not spans:
        return [], set(), []
    rows = page.get_drawings(extended=True)
    paints = {}
    ancestry = {}
    scopes = []
    for row in rows:
        scopes = scopes[: row["level"]]
        if row["type"] in ("clip", "group"):
            scopes.append(row)
        else:
            seq = row["seqno"]
            paints[seq] = row
            ancestry[seq] = tuple(scopes)
    layers, consumed, issues = [], set(), []
    sheet = tuple(page.rect * page.derotation_matrix)
    for span in sorted(spans, key=lambda s: (s.start, -s.stop)):
        start, stop = span.start, span.stop
        if start in consumed:
            continue
        orders = range(start, stop)
        consumed.update(orders)
        try:
            cell_rows = [paints[s] for s in orders if s in paints]
            layers.extend(_expand(span, cell_rows, ancestry.get(start, ()), sheet))
        except (ArithmeticError, ValueError) as exc:
            issues.append(
                dict(
                    stage="tiling_pattern",
                    source_draw_order=start,
                    status="failed",
                    reason=str(exc),
                )
            )
    return layers, consumed, issues


def build_patterns(page, page_data, layers, collection, config, scale, flip_y):
    """Batch one paint into one native mesh while retaining individual editable faces."""
    import bpy
    from .bl_geometry_builder import _get_or_create_material
    from .pdfcadcore.primitive_extractor import (
        _page_point_to_mm,
        _page_rotation_transform,
    )
    from .pdfcadcore.primitives import next_id

    rotation = _page_rotation_transform(page.rect, page.rotation_matrix)
    height = page.rect.height
    style = config["visual_style"]
    z = config.get("line_z_offset_m", 0.0) - 0.0005
    materials = {}
    count = 0
    issues = []
    for order, color, faces in layers:
        points, indices = [], []
        for face in faces:
            model = [
                _page_point_to_mm(x, y, rotation, height, flip_y, scale)
                for x, y in face
            ]
            indices.append(tuple(range(len(points), len(points) + len(face))))
            points.extend(model)
        mesh = bpy.data.meshes.new(f"PDF_Pattern_{order}")
        obj = None
        try:
            mesh.from_pydata(
                [(x * 0.001, y * 0.001, z) for x, y in points], [], indices
            )
            mesh.update()
            mesh.materials.append(
                _get_or_create_material(color, materials, style=style)
            )
            obj = bpy.data.objects.new(
                f"P{page_data.page_number}_pattern_{order}", mesh
            )
            collection.objects.link(obj)
            obj["pdf_tiling_pattern_order"] = order
            config.setdefault("_source_fill_objects", []).append(
                dict(
                    object=obj,
                    primitive_id=next_id(),
                    source_draw_order=order,
                    points_mm=points,
                    pattern_face_sizes=list(map(len, indices)),
                    fill_rgb=color,
                    fill_opacity=1.0,
                    visual_style=style,
                )
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            if obj is not None:
                bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(mesh)
            issues.append(
                dict(
                    stage="tiling_pattern_mesh",
                    page=page_data.page_number,
                    source_draw_order=order,
                    status="failed",
                    reason=str(exc),
                )
            )
            continue
        count += 1
    return count, issues
