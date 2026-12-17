"""Visible editable strokes under later opaque rectangles on a flat vector page."""

from __future__ import annotations

from collections import Counter, defaultdict
import math

from .pdfcadcore.drawing_clips import (
    _axis_rectangle,
    _clip_contour,
    _contours,
    _quad_corners,
    _rect,
)


def _clip_box(row):
    items = row.get("items", ())
    if len(items) != 1 or len(items[0]) < 2:
        return None
    op = items[0]
    if op[0] == "re":
        return _rect(op[1])
    if op[0] == "qu":
        corners = _quad_corners(op[1])
        edges = zip(corners, corners[1:] + corners[:1], strict=True)
        if all(a[0] == b[0] or a[1] == b[1] for a, b in edges):
            return _axis_rectangle(corners)
    return None


def stroke_windows(rows, page_box):
    scopes = []
    pens = {}
    for row in rows:
        depth = row.get("level", 0)
        if type(depth) is not int or depth < 0:
            return {}
        scopes = [scope for scope in scopes if scope[0] < depth]
        kind = row.get("type")
        if kind in ("group", "clip"):
            scopes.append((depth, kind, _clip_box(row) if kind == "clip" else None))
            continue
        if kind != "s" or depth != len(scopes) or not scopes:
            continue
        boxes = [box for _, role, box in scopes if role == "clip"]
        items = row.get("items", ())
        if (
            not boxes
            or None in boxes
            or row.get("closePath")
            or tuple(row.get("lineCap") or ()) != (0, 0, 0)
            or row.get("dashes") != "[] 0"
            or len(items) != 1
            or len(items[0]) != 3
            or items[0][0] != "l"
        ):
            continue
        boxes.append(page_box)
        bounds = (
            max(b[0] for b in boxes),
            max(b[1] for b in boxes),
            min(b[2] for b in boxes),
            min(b[3] for b in boxes),
        )
        seq = row.get("seqno")
        if type(seq) is int:
            pens[seq] = bounds
    return pens


def _source_pens(page, fitz, candidates):
    """Bind source pen width and linear CTM to the renderer's stroke order and bounds.

    get_drawings() supplies one scaled width even for a sheared stroke. In that
    case its true footprint on the page is a parallelogram.
    """
    api = fitz.mupdf
    strokes = [
        (seq, bbox)
        for seq, (kind, bbox, *_) in enumerate(page.get_bboxlog())
        if kind == "stroke-path"
    ]

    class StrokePens(api.FzDevice2):
        def stroke_path(
            self, ctx, path, style, matrix, colorspace, color, alpha, params
        ):
            index = self.index
            self.index += 1
            if index >= len(strokes):
                return
            seq, expected = strokes[index]
            if seq not in candidates:
                return
            try:
                actual = api.ll_fz_bound_path(path, style, matrix)
                values = (actual.x0, actual.y0, actual.x1, actual.y1)
                pairs = zip(values, expected, strict=True)
                if all(
                    math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-4) for a, b in pairs
                ):
                    self.pens[seq] = (
                        matrix.a,
                        matrix.b,
                        matrix.c,
                        matrix.d,
                        style.linewidth,
                    )
            except (AttributeError, TypeError, ValueError, RuntimeError):
                return

    dev = StrokePens()
    dev.index = 0
    dev.pens = {}
    dev.use_virtual_stroke_path()
    try:
        matrix = api.FzMatrix(*page.derotation_matrix)
        api.fz_run_page(page.this, dev, matrix, api.FzCookie())
    finally:
        api.fz_close_device(dev)
    return dev.pens if dev.index == len(strokes) else {}


def _cut(row, box, pen, *, square=False):
    a, b, c, d, width = pen
    det = a * d - b * c
    if (
        not all(math.isfinite(v) for v in pen)
        or not det
        or width <= 0
        or not math.isclose(
            row["width"], width * math.sqrt(abs(det)), rel_tol=1e-5, abs_tol=1e-7
        )
    ):
        return row
    # An axis-aligned centerline can already have been shortened at the page
    # boundary. Reconstruct the transformed pen from the original endpoints.
    endpoints = row.get("page_line_clip_proof", {}).get(
        "source_points", row["items"][0][1:]
    )
    (x, y), (xx, yy) = endpoints
    # Express the normal in pen coordinates, then transform it back to page coordinates.
    dx, dy = xx - x, yy - y
    u, v = (d * dx - c * dy) / det, (a * dy - b * dx) / det
    length = math.hypot(u, v)
    if not length or not math.isfinite(length):
        return row
    half = width / (2 * length)
    nx, ny = (-a * v + c * u) * half, (-b * v + d * u) * half
    if square:
        # A projecting cap extends by half a pen width along the source tangent.
        tx, ty = (a*u + c*v)*half, (b*u + d*v)*half
        x, y, xx, yy = x-tx, y-ty, xx+tx, yy+ty
    polygon = [
        (x + nx, y + ny),
        (xx + nx, yy + ny),
        (xx - nx, yy - ny),
        (x - nx, y - ny),
    ]
    if not square and all(box[0] <= px <= box[2] and box[1] <= py <= box[3] for px, py in polygon):
        return row
    if box[0] >= box[2] or box[1] >= box[3]:
        return None
    cut = _clip_contour(polygon, box)
    if len(cut) < 3:
        return None
    # The intersection is convex. Translate before summing to keep tiny real corner slivers.
    ox, oy = cut[0]
    area2 = sum(
        (ax - ox) * (by - oy) - (ay - oy) * (bx - ox)
        for (ax, ay), (bx, by) in zip(cut, cut[1:] + cut[:1], strict=True)
    )
    if area2 == 0:
        return None
    return dict(row, bcs_clipped_stroke_polygon=tuple(cut), bcs_stroke_clip_box=box)


def _opaque_paints(page, fitz, candidates, log, path_clip_depths=None):
    """Bind the renderer's unmasked, non-overprinting fills to source paint order."""
    api = fitz.mupdf
    fills = [(i, box) for i, (kind, box) in enumerate(log) if kind == "fill-path"]

    class Device(api.FzDevice2):
        def enter(self, *args):
            self.depth += 1

        def leave(self, *args):
            self.depth -= 1

        # A finished soft mask becomes a clip and stays active until pop_clip.
        def clip_path(self, *args):
            self.clips.append(True)

        def other_clip(self, *args):
            self.clips.append(False)

        def pop_clip(self, *args):
            self.clips.pop()

        clip_stroke_path = clip_text = clip_stroke_text = clip_image_mask = begin_mask = other_clip
        begin_group = begin_layer = enter
        end_group = end_layer = leave

        def begin_tile(self, *args):
            self.enter()
            return 0

        end_tile = leave

        def fill_path(self, ctx, path, rule, matrix, colorspace, color, alpha, params):
            index = self.index
            self.index += 1
            if self.depth or alpha != 1 or params.op or index >= len(fills):
                return
            seq, logged = fills[index]
            if seq not in candidates or not all(self.clips):
                return
            if len(self.clips) != (path_clip_depths or {}).get(seq, 0):
                return
            bounds = api.ll_fz_bound_path(path, None, matrix)
            actual = (bounds.x0, bounds.y0, bounds.x1, bounds.y1)
            if all(
                math.isclose(a, b, abs_tol=1e-4, rel_tol=1e-7)
                for a, b in zip(actual, logged, strict=True)
            ):
                self.opaque.add(seq)

    device = Device()
    device.depth = device.index = 0
    device.opaque = set()
    device.clips = []
    for event in (
        "clip_path",
        "clip_stroke_path",
        "clip_text",
        "clip_stroke_text",
        "clip_image_mask",
        "begin_mask",
        "pop_clip",
        "begin_group",
        "end_group",
        "begin_layer",
        "end_layer",
        "begin_tile",
        "end_tile",
        "fill_path",
    ):
        getattr(device, "use_virtual_" + event)()
    try:
        api.fz_run_page(
            page.this, device, api.FzMatrix(*page.derotation_matrix), api.FzCookie()
        )
    finally:
        api.fz_close_device(device)
    return device.opaque if device.index == len(fills) and device.depth == 0 else set()


def _bounds(points):
    xs, ys = zip(*points, strict=True)
    return min(xs), min(ys), max(xs), max(ys)


def _overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _rect_difference(rect, cover):
    if not _overlap(rect, cover):
        return [rect]
    x, y, u, v = rect
    l, t = max(x, cover[0]), max(y, cover[1])
    r, b = min(u, cover[2]), min(v, cover[3])
    return [
        part
        for part in ((x, y, l, v), (r, y, u, v), (l, y, r, t), (l, b, r, v))
        if part[0] < part[2] and part[1] < part[3]
    ]


def _outside(poly, box):
    """Intersect the convex pen with the four disjoint strips outside the paint."""
    bounds = _bounds(poly)
    if not _overlap(bounds, box) or not _clip_contour(poly, box):
        return [poly]
    x, y, u, v = bounds
    l, t, r, b = box
    strips = [
        (x, y, min(u, l), v),
        (max(x, r), y, u, v),
        (max(x, l), y, min(u, r), min(v, t)),
        (max(x, l), max(y, b), min(u, r), v),
    ]
    parts = []
    for strip in strips:
        if strip[0] >= strip[2] or strip[1] >= strip[3]:
            continue
        part = _clip_contour(poly, strip)
        if part:
            # A rectangle touching only a corner/edge has no painted area.
            ox, oy = part[0]
            if any(
                (x - ox) * (yy - oy) != (y - oy) * (xx - ox)
                for (x, y), (xx, yy) in zip(part, part[1:], strict=False)
            ):
                parts.append(tuple(part))
    return parts


def _painted_dashes(row, visible, fitz):
    """Intersect the surviving line intervals with the source dash cycle."""
    # MuPDF returns dash lengths and phase already transformed to page units.
    spec, separator, offset = row["dashes"].partition("]")
    if not separator or not spec.startswith("["):
        return row
    try:
        pattern = [float(value) for value in spec[1:].split()]
        phase = float(offset)
    except ValueError:
        return row
    if (
        not pattern
        or any(not math.isfinite(v) or v <= 0 for v in pattern)
        or not math.isfinite(phase)
    ):
        return row
    if len(pattern) % 2:
        pattern *= 2
    period = sum(pattern)
    if not math.isfinite(period):
        return row
    phase %= period
    start, end = row["items"][0][1:]
    axis = 0 if start.y == end.y else 1
    sign = 1 if end[axis] > start[axis] else -1
    painted = []
    for _, a, b in visible:
        lo, hi = sign * (a[axis] - start[axis]), sign * (b[axis] - start[axis])
        # A very fine dashed CAD wire stays compact in its native representation.
        if (hi - lo) / period * len(pattern) + len(painted) > 8192:
            return row
        for cycle in range(
            math.floor((lo + phase) / period), math.ceil((hi + phase) / period)
        ):
            pos = cycle * period - phase
            for index, length in enumerate(pattern):
                left, right = max(pos, lo), min(pos + length, hi)
                if index % 2 == 0 and left < right:
                    p, q = fitz.Point(start), fitz.Point(start)
                    p[axis], q[axis] = (
                        start[axis] + sign * left,
                        start[axis] + sign * right,
                    )
                    painted.append(("l", p, q))
                pos += length
    return dict(row, items=painted, dashes="[] 0")


def _covered_segments(row, boxes, fitz, map_dashes):
    """Keep straight CAD centerlines up to the edges of opaque label backgrounds."""
    if (
        row.get("closePath")
        or (row.get("dashes") != "[] 0" and len(row["items"]) != 1)
        or tuple(row.get("lineCap") or ()) != (0, 0, 0)
        or any(item[0] != "l" or len(item) != 3 for item in row["items"])
    ):
        return row
    half = row["width"] / 2
    visible = []
    changed = False
    for op, start, end in row["items"]:
        axis = 0 if start.y == end.y else 1 if start.x == end.x else None
        if axis is None or start == end:
            visible.append((op, start, end))
            continue
        cross = start[1 - axis]
        lo, hi = sorted((start[axis], end[axis]))
        cuts = sorted(
            (max(lo, box[axis]), min(hi, box[axis + 2]))
            for box in boxes
            if box[1 - axis] < cross - half
            and cross + half < box[3 - axis]
            and box[axis] < hi
            and lo < box[axis + 2]
        )
        if not cuts:
            visible.append((op, start, end))
            continue
        changed = True
        ranges = []
        pos = lo
        for left, right in cuts:
            if pos < left:
                ranges.append((pos, left))
            pos = max(pos, right)
        if pos < hi:
            ranges.append((pos, hi))
        if start[axis] > end[axis]:
            ranges = [(b, a) for a, b in reversed(ranges)]
        for a, b in ranges:
            points = ((a, cross), (b, cross)) if axis == 0 else ((cross, a), (cross, b))
            visible.append((op, fitz.Point(*points[0]), fitz.Point(*points[1])))
    if not changed:
        return row
    if map_dashes and row["dashes"] != "[] 0":
        return _painted_dashes(row, visible, fitz)
    return dict(row, items=visible)


def _fill_box(row):
    if (
        row.get("type") not in ("f", "fs")
        or row.get("level") != 0
        or row.get("fill_opacity") != 1
    ):
        return None
    items = row["items"]
    if len(items) == 1 and items[0][0] == "re":
        return tuple(items[0][1])
    # A PDF producer can spell the rectangle with ordinary lines. Fill closes
    # the last edge implicitly. Four corners alone would also admit a bow tie.
    if len(items) not in (3, 4) or any(i[0] != "l" or len(i) != 3 for i in items):
        return None
    points = [tuple(items[0][1])]
    for _, a, b in items:
        if tuple(a) != points[-1]:
            return None
        points.append(tuple(b))
    if points[-1] == points[0]:
        points.pop()
    if any(
        a[0] != b[0] and a[1] != b[1]
        for a, b in zip(points, points[1:] + points[:1], strict=True)
    ):
        return None
    return _axis_rectangle(points)


def _clip_boxes(row):
    """Disjoint strips of a simple rectilinear path, including re-entrant corners."""
    if any(item[0] not in ("re", "qu", "l") for item in row["items"]):
        raise ValueError("curved clip boundary")
    contours, curved = _contours(row["items"])
    # Rectangle orientation can be lost in get_drawings. Even-odd paths
    # depend only on crossing parity, so their holes are still unambiguous.
    if curved or not contours or (len(contours) > 1 and not row.get("even_odd")):
        raise ValueError("complex pattern clip")
    edges = [
        edge
        for points in contours
        for edge in zip(points, points[1:] + points[:1], strict=True)
    ]
    if len(edges) > 512 or any(x != u and y != v for (x, y), (u, v) in edges):
        raise ValueError("non-rectilinear pattern clip")
    levels = sorted({point[1] for point, _ in edges})
    boxes = []
    for top, bottom in zip(levels, levels[1:], strict=False):
        middle = (top + bottom) / 2
        crossings = defaultdict(int)
        for (x, y), (_, v) in edges:
            if min(y, v) < middle < max(y, v):
                crossings[x] += 1 if y < v else -1
        winding = 0
        left = None
        for x, delta in sorted(crossings.items()):
            winding += delta
            inside = winding % 2 if row.get("even_odd") else winding
            if inside and left is None:
                left = x
            elif not inside and left is not None:
                boxes.append((left, top, x, bottom))
                left = None
    return boxes


def _intersection(a, b):
    return (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))


def _sheet_cells(box, sheet):
    def index(value, origin, extent):
        return max(0, min(15, int((value - origin) * 16 / extent)))

    for x in range(
        index(box[0], sheet.x0, sheet.width),
        index(box[2], sheet.x0, sheet.width) + 1,
    ):
        for y in range(
            index(box[1], sheet.y0, sheet.height),
            index(box[3], sheet.y0, sheet.height) + 1,
        ):
            yield x, y


def visible_strokes(page, rows, fitz, partitioned_fills, *, map_dashes=True):
    candidates = {
        r["seqno"]: box
        for r in rows
        if not r.get("layer") and (box := _fill_box(r)) is not None
    }
    if not candidates or page.parent.get_ocgs():
        return rows, []
    log = page.get_bboxlog()
    opaque = _opaque_paints(page, fitz, candidates, log)
    if not opaque:
        return rows, []
    sheet = page.rect * page.derotation_matrix
    grid = defaultdict(set)
    labels = set()
    for seq in opaque:
        for cell in _sheet_cells(candidates[seq], sheet):
            grid[cell].add(seq)
        if (
            seq + 1 < len(log)
            and log[seq + 1][0] == "fill-text"
            and _overlap(candidates[seq], log[seq + 1][1])
        ):
            labels.add(seq)
    # A sheared or anisotropic pen cannot be cut from the viewport's scalar
    # line width. Keep that CAD wire intact; clipped hatch faces already carry
    # the true transformed footprint from the source device.
    ordinary = {
        row["seqno"]
        for row in rows
        if row.get("type") == "s"
        and not row.get("bcs_clipped_stroke_polygon")
        and (labels or row.get("dashes") != "[] 0")
    }
    uniform = set()
    if ordinary:
        for seq, (a, b, c, d, _) in _source_pens(page, fitz, ordinary).items():
            if math.isclose(
                math.hypot(a, b), math.hypot(c, d), rel_tol=1e-7
            ) and math.isclose(a * c + b * d, 0.0, abs_tol=1e-10):
                uniform.add(seq)
    has_hatches = any(row.get("bcs_clipped_stroke_polygon") for row in rows)
    result, changes = [], []
    for row in rows:
        # On hatch drawings the background and its knockouts may both be simple
        # fill operations on the same native plane. Preserve only visible faces.
        bounds = None
        if (
            has_hatches
            and row.get("type") == "f"
            and not row.get("bcs_compound_clip_fill")
        ):
            if row.get("level") == 0:
                bounds = _fill_box(row)
            elif len(row["items"]) == 1 and row["items"][0][0] == "re":
                bounds = tuple(row["items"][0][1])
        if (
            bounds
            and not row.get("layer")
            and not (
                bounds[0] <= sheet.x0
                and bounds[1] <= sheet.y0
                and bounds[2] >= sheet.x1
                and bounds[3] >= sheet.y1
            )
        ):
            nearby = set().union(*(grid.get(cell, ()) for cell in _sheet_cells(bounds, sheet)))
            covers = sorted(
                s
                for s in nearby
                if s > row["seqno"] and _overlap(bounds, candidates[s])
            )
            if covers:
                parts = [bounds]
                for seq in covers:
                    parts = [
                        piece
                        for part in parts
                        for piece in _rect_difference(part, candidates[seq])
                    ]
                    if not parts or len(parts) > 1024:
                        break
                if len(parts) <= 1024:
                    partitioned_fills.add(row["seqno"])
                    for part in parts:
                        rect = fitz.Rect(part)
                        result.append(dict(row, items=[("re", rect, 1)], rect=rect))
                    continue
        if row.get("type") != "s":
            result.append(row)
            continue
        polygon = row.get("bcs_clipped_stroke_polygon")
        if not polygon and row["seqno"] not in uniform:
            result.append(row)
            continue
        bounds = _bounds(polygon) if polygon else tuple(row["rect"])
        nearby = set().union(*(grid.get(cell, ()) for cell in _sheet_cells(bounds, sheet)))
        dashed_line = row.get("dashes") != "[] 0" and len(row["items"]) == 1
        covers = sorted(
            seq
            for seq in nearby
            if seq > row["seqno"]
            and (polygon or dashed_line or seq in labels)
            and _overlap(bounds, candidates[seq])
        )
        if not covers:
            result.append(row)
            continue
        if polygon:
            parts = [polygon]
            for seq in covers:
                parts = [
                    piece for part in parts for piece in _outside(part, candidates[seq])
                ]
            updated = row
            if not parts:
                updated = None
            elif parts != [polygon]:
                updated = dict(row, bcs_visible_pen_parts=parts)
        else:
            updated = _covered_segments(
                row, [candidates[seq] for seq in covers], fitz, map_dashes
            )
            if not updated["items"]:
                updated = None
        if updated is not row:
            changes.append(
                {
                    "stroke": row["seqno"],
                    "later_rectangles": covers,
                    "fully_covered": updated is None,
                }
            )
        if updated is not None:
            result.append(updated)
    return result, changes


def _square_pen_knockouts(page, rows, extended, fitz):
    """Cut projecting-cap pens at later opaque rectilinear paint boundaries."""
    pens = {row["seqno"]: row for row in rows if row.get("type") == "s"
            and tuple(row.get("lineCap") or ()) == (2, 2, 2) and row.get("stroke_opacity") == 1
            and row.get("dashes") == "[] 0" and not row.get("closePath")
            and len(row["items"]) == 1 and row["items"][0][0] == "l"}
    if not pens:
        return rows
    sheet = page.rect * page.derotation_matrix
    first_pen = min(pens)
    scopes, windows, covers, depths = [], {}, {}, {}
    for row in extended:
        scopes = scopes[:row["level"]]
        if row["type"] in ("clip", "group"):
            scopes.append(_clip_box(row) if row["type"] == "clip" else None)
            continue
        if None in scopes or len(scopes) != row["level"]:
            continue
        window = sheet
        for box in scopes:
            window = _intersection(window, box)
        seq = row["seqno"]
        if seq in pens:
            windows[seq] = window
        if row["type"] in ("fs", "f") and row["fill_opacity"] == 1 and seq > first_pen:
            try:
                boxes = _clip_boxes(row)
            except ValueError:
                continue
            covers[seq] = [_intersection(b, window) for b in boxes if _overlap(b, window)]
            depths[seq] = len(scopes)
    if not covers or not windows:
        return rows
    log = page.get_bboxlog()
    opaque = _opaque_paints(page, fitz, covers, log, depths)
    grid = defaultdict(set)
    for order in opaque:
        for box in covers[order]:
            for cell in _sheet_cells(box, sheet):
                grid[cell].add((order, box))
    if not grid:
        return rows
    actual = _source_pens(page, fitz, windows)
    changed = {}
    for seq, pen in actual.items():
        stroke = _cut(pens[seq], windows[seq], pen, square=True)
        if not stroke or "bcs_clipped_stroke_polygon" not in stroke:
            continue
        polygon = stroke["bcs_clipped_stroke_polygon"]
        bounds = _bounds(polygon)
        parts = [polygon]
        nearby = set().union(*(grid.get(cell, ()) for cell in _sheet_cells(bounds, sheet)))
        for order, box in sorted(nearby):
            if order > seq and _overlap(bounds, box):
                parts = [piece for part in parts for piece in _outside(part, box)]
            if not parts or len(parts) > 1024:
                break
        if len(parts) <= 1024 and parts != [polygon]:
            changed[seq] = [dict(stroke, bcs_visible_pen_parts=parts)] if parts else []
    return [part for row in rows for part in changed.get(row.get("seqno"), [row])]


def painted_rows(page, drawings, map_dashes, partitioned_fills):
    """Build editable geometry from the visible portions of source strokes.

    Keep the original rows for classification, paint-order proofs, and diagnostics.
    On older runtimes without the MuPDF device hooks, keep the normal CAD paths.
    """
    import logging

    try:
        import pymupdf as fitz
    except ImportError:
        return drawings
    if not isinstance(page, fitz.Page) or not hasattr(fitz, "mupdf"):
        return drawings
    try:
        if page.parent.get_ocgs() or page.get_images():
            return drawings
        extended = None
        if not any(row.get("type") == "s" and row.get("level", 0) for row in drawings):
            windows = {}
        else:
            extended = page.get_drawings(extended=True)
            windows = stroke_windows(
                extended,
                tuple(page.rect * page.derotation_matrix),
            )
        pens = _source_pens(page, fitz, windows) if windows else {}
        prepared = []
        for row in drawings:
            seq = row.get("seqno")
            if (
                seq in pens
                and row.get("type") == "s"
                and row.get("stroke_opacity") == 1
            ):
                row = _cut(row, windows[seq], pens[seq])
            if row is not None:
                prepared.append(row)
        painted, _ = visible_strokes(
            page, prepared, fitz, partitioned_fills, map_dashes=map_dashes
        )
        if any(tuple(row.get("lineCap") or ()) == (2, 2, 2) for row in painted):
            painted = _square_pen_knockouts(page, painted, extended or page.get_drawings(extended=True), fitz)
        result = []
        for row in painted:
            polygon = row.get("bcs_clipped_stroke_polygon")
            if not polygon:
                result.append(row)
                continue
            for part in row.get("bcs_visible_pen_parts", (polygon,)):
                points = [fitz.Point(*point) for point in part]
                items = [
                    ("l", a, b)
                    for a, b in zip(points, points[1:] + points[:1], strict=True)
                ]
                result.append(
                    dict(
                        row,
                        type="f",
                        items=items,
                        closePath=True,
                        color=None,
                        fill=row["color"],
                        fill_opacity=row["stroke_opacity"],
                        width=None,
                        bcs_pen_face=True,
                        bcs_preserve_source_edges=True,
                    )
                )
        return result
    except (
        AttributeError,
        ArithmeticError,
        IndexError,
        KeyError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as exc:
        partitioned_fills.clear()
        logging.getLogger(__name__).warning(
            "Keeping original strokes on page %s: %s", page.number + 1, exc
        )
        return drawings


def _replacement_primitives(rows, source, model_point):
    from dataclasses import replace
    from .pdfcadcore.primitives import next_id
    from .pdfcadcore.primitive_extractor import _polygon_area

    pieces = []
    for row in rows:
        fill = row["type"] == "f"
        chains = []
        if fill and row["items"][0][0] == "re":
            box = row["items"][0][1]
            chains.append([box.tl, box.tr, box.br, box.bl, box.tl])
        else:
            for _, start, end in row["items"]:
                if not chains or start != chains[-1][-1]:
                    chains.append([start])
                chains[-1].append(end)
        for chain in chains:
            points = [model_point(p) for p in chain]
            kind = (
                "closed_loop" if fill else ("line" if len(points) == 2 else "polyline")
            )
            piece = replace(
                source,
                id=next_id(),
                points=points,
                bbox=_bounds(points),
                type=kind,
                closed=fill,
                area=_polygon_area(points) if fill else None,
                center=None,
                radius=None,
                start_angle=None,
                end_angle=None,
            )
            if row.get("bcs_pen_face"):
                piece.fill_color, piece.stroke_color = source.stroke_color, None
                piece.source_fill_color, piece.source_stroke_color = (
                    source.source_stroke_color,
                    None,
                )
                piece.fill_opacity, piece.line_width = source.stroke_opacity, None
                piece.source_stroke_face = True
            if row.get("dashes") == "[] 0":
                piece.dash_pattern, piece.dash_phase = [], 0.0
            pieces.append(piece)
    return pieces


def apply_visible_paint(page, page_data, scale, flip_y, map_dashes):
    """Substitute only changed source occurrences in Blender's geometry list."""
    from .pdfcadcore.primitive_extractor import (
        _page_rotation_transform,
        _page_point_to_mm,
    )

    source_rows = getattr(page_data, "_source_drawings", ())
    if not source_rows:
        return
    partitioned = set()
    visible = painted_rows(page, source_rows, map_dashes, partitioned)
    if visible is source_rows:
        return
    by_order = defaultdict(list)
    for row in visible:
        by_order[row.get("seqno")].append(row)
    changed = {}
    occurrences = Counter(row.get("seqno") for row in source_rows)
    for row in source_rows:
        order = row.get("seqno")
        emitted = by_order.get(order, [])
        if (
            type(order) is int
            and occurrences[order] == 1
            and (len(emitted) != 1 or emitted[0] is not row)
        ):
            changed[order] = emitted
    if not changed:
        return
    height = page.rect.height
    rotation = _page_rotation_transform(page.rect, page.rotation_matrix)

    def model_point(point):
        return _page_point_to_mm(point.x, point.y, rotation, height, flip_y, scale)

    emitted = set()
    result = []
    for prim in page_data.primitives:
        order = prim.source_draw_order
        if order not in changed:
            result.append(prim)
        elif order not in emitted:
            result.extend(_replacement_primitives(changed[order], prim, model_point))
            emitted.add(order)
    page_data.primitives = result
    page_data._partitioned_fill_orders = partitioned.intersection(changed)
