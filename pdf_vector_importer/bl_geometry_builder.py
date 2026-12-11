# -*- coding: utf-8 -*-
# bl_geometry_builder.py — Convert pdfcadcore Primitives to Blender objects
# Copyright (c) 2024-2026 BlueCollar Systems — BUILT. NOT BOUGHT.
# License: MIT
"""
Builds Blender geometry (Curves, Meshes, Collections, Materials)
from the host-neutral pdfcadcore Primitive/PageData structures.

Coordinate mapping:
  PDF X  -> Blender X
  PDF Y  -> Blender Y  (already flipped by extractor)
  Z      -> 0
"""
from __future__ import annotations

import math
from typing import Dict, Optional, Tuple

import bpy
import bmesh

from .visual_style import preview_color, scene_linear_color
from .pdfcadcore.import_bounds import sheet_xy
from .pdfcadcore.primitives import PageData, Primitive

# mm -> m conversion (Blender world units are meters by default)
MM_TO_M = 0.001
# PDF user-space points -> mm at page scale 1.0. pdfcadcore already converts
# coordinates and line_width with ``MM_PER_PT * scale`` but hands
# ``Primitive.dash_pattern`` / ``dash_phase`` through in raw PDF points (the
# shared core is byte-identical across hosts); this adapter converts them once.
MM_PER_PT = 25.4 / 72.0

# PDF/normalized line width (mm) -> Blender bevel depth (m).
# bevel_depth is a *radius*, so 1 mm line width -> 0.5 mm radius -> correct
# 1 mm displayed width.  Using MM_TO_M directly doubled every lineweight.
_LINEWIDTH_SCALE = MM_TO_M * 0.5
_MIN_BEVEL_DEPTH = 0.0000125  # 0.0125 mm radius -> ~0.025 mm visible hairline
_DEFAULT_HAIRLINE_BEVEL_DEPTH = 0.000025  # PDF zero-width strokes render as ~0.05 mm
# Dense E-size sheets batch tens of thousands of strokes onto one Curve.
# SketchUp-style chunks keep bound_box / viewport updates usable.
_MAX_OPEN_CURVE_RUNS_PER_OBJECT = 400

# Number of sample points for arc approximation
_ARC_SAMPLE_COUNT = 32
_MIN_DASH_MM = 0.05
_MIN_PATTERN_CYCLE_MM = 0.25
_MAX_DASH_STEPS = 20000
_BACKGROUND_FILL_AREA_RATIO = 0.92


def _line_bevel_depth(line_width: Optional[float]) -> float:
    """Map PDF line width in mm to Blender curve bevel radius in meters."""
    try:
        if line_width is not None and float(line_width) > 0.0:
            return max(float(line_width) * _LINEWIDTH_SCALE, _MIN_BEVEL_DEPTH)
    except (TypeError, ValueError):
        pass
    return _DEFAULT_HAIRLINE_BEVEL_DEPTH


def _use_paper_space_tubes(config: Optional[dict]) -> bool:
    """Preserve visible source-width strokes by default.

    A curve with zero bevel has no drawable surface in solid/material views.
    Keep the PDF's thin stroke radius; affine-carrier axes are hidden separately.
    Explicit zero-bevel configuration remains available for wire-only workflows.
    """
    for key in ("paper_space_tubes", "line_bevel"):
        if config and key in config:
            return bool(config[key])
    return True


def _curve_bevel_depth(line_width: Optional[float], use_tubes: bool) -> float:
    """Bevel radius for stroked curves; zero keeps paper-space sheets flat."""
    if not use_tubes:
        return 0.0
    return _line_bevel_depth(line_width)


def _configure_sheet_curve(curve_data, use_tubes: bool) -> None:
    """Keep paper-space strokes on the XY sheet unless tubes are opted in."""
    curve_data.resolution_u = 12
    if use_tubes:
        curve_data.dimensions = "3D"
        return
    curve_data.dimensions = "2D"
    try:
        curve_data.fill_mode = "NONE"
    except (AttributeError, TypeError):
        pass


def _points_m_from_mm(points) -> list:
    """Convert source mm points onto the sheet plane, then to Blender meters."""
    out = []
    for pt in points or ():
        xy = sheet_xy(pt)
        if xy is None:
            continue
        out.append((xy[0] * MM_TO_M, xy[1] * MM_TO_M))
    return out


# ── Material cache ───────────────────────────────────────────────────

def _color_key(color: Optional[Tuple[float, float, float]]) -> str:
    """Share only identical source colors, including the default black paint.

    PDF stroke and fill conversions can differ below three decimal places.
    Rounding their cache identity replaced one actual paint with the other and
    made the source-fill verification reject an otherwise valid page.
    """
    rgb = color if color is not None else (0.0, 0.0, 0.0)
    return "_".join(float(value).hex() for value in rgb)


def _normalize_style(style: str) -> str:
    key = (style or "source").strip().lower()
    if key in {"source", "blueprint", "high_contrast"}:
        return key
    return "source"


def _styled_color(
    color: Optional[Tuple[float, float, float]],
    style: str,
) -> Tuple[float, float, float]:
    """Use the same palette for knockout fills, linework and native text."""
    base = color if color is not None else (0.0, 0.0, 0.0)
    return preview_color(base, _normalize_style(style))


def _material_key(color: Optional[Tuple[float, float, float]], style: str) -> str:
    return f"{_normalize_style(style)}:{_color_key(color)}"


def _get_or_create_material(
    color: Optional[Tuple[float, float, float]],
    cache: Dict[str, bpy.types.Material],
    style: str = "source",
) -> bpy.types.Material:
    """Return a shared material for the given RGB color, creating if needed."""
    key = _material_key(color, style)
    if key in cache:
        return cache[key]

    r, g, b = _styled_color(color, style)
    # The material name keeps the display numbers. The shader stores the
    # scene-linear value so Workbench and EEVEE show the PDF color.
    linear_r, linear_g, linear_b = scene_linear_color((r, g, b))
    style_key = _normalize_style(style)
    name = f"PDF_{style_key}_{r:.2f}_{g:.2f}_{b:.2f}"
    mat = bpy.data.materials.new(name=name)
    mat.diffuse_color = (linear_r, linear_g, linear_b, 1.0)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    nodes.clear()
    emission = nodes.new(type="ShaderNodeEmission")
    emission.inputs["Color"].default_value = (linear_r, linear_g, linear_b, 1.0)
    emission.inputs["Strength"].default_value = 1.0
    out = nodes.new(type="ShaderNodeOutputMaterial")
    links.new(emission.outputs["Emission"], out.inputs["Surface"])
    cache[key] = mat
    return mat


# ── Collection helpers ───────────────────────────────────────────────

def _get_or_create_child_collection(
    parent: bpy.types.Collection,
    name: str,
    cache: Optional[Dict[Tuple[int, str], bpy.types.Collection]] = None,
) -> bpy.types.Collection:
    """Return a child collection by name, creating if it does not exist."""
    cache_key = (id(parent), name)
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    for child in parent.children:
        if child.name == name:
            if cache is not None:
                cache[cache_key] = child
            return child
    col = bpy.data.collections.new(name)
    parent.children.link(col)
    if cache is not None:
        cache[cache_key] = col
    return col


def _resolve_collection(
    page_col: bpy.types.Collection,
    prim: Primitive,
    group_by_color: bool,
    collection_cache: Optional[Dict[Tuple[int, str], bpy.types.Collection]] = None,
) -> bpy.types.Collection:
    """
    Determine the target collection for a primitive.

    Priority: OCG layer name > color group > page collection.
    """
    target = page_col

    # OCG / layer sub-collection
    if prim.layer_name:
        target = _get_or_create_child_collection(target, prim.layer_name, cache=collection_cache)

    # Color sub-collection
    if group_by_color and prim.stroke_color:
        r, g, b = prim.stroke_color
        color_name = f"Color_{r:.2f}_{g:.2f}_{b:.2f}"
        target = _get_or_create_child_collection(target, color_name, cache=collection_cache)

    return target


# ── Curve builders ───────────────────────────────────────────────────

def _write_spline_points(spline, points_m, z_offset_m: float = 0.0) -> None:
    """Store POLY/NURBS coordinates so Blender 3.2 actually keeps them.

    ``spline.points[i].co = (x, y, z, w)`` is a no-op on the default first
    point in Blender 3.2. Every stroke then starts at world origin and Top
    Orthographic at the grid becomes a starburst instead of the sheet.
    ``foreach_set("co", ...)`` writes the runtime array on 3.2 through 5.2.
    """
    xy_m = []
    for pt in points_m or ():
        xy = sheet_xy(pt)
        if xy is None:
            continue
        xy_m.append(xy)
    count = len(xy_m)
    if count < 1:
        return
    existing = len(spline.points)
    if existing < count:
        spline.points.add(count - existing)
    flat = []
    z_value = float(z_offset_m)
    for x_m, y_m in xy_m:
        flat.extend((float(x_m), float(y_m), z_value, 1.0))
    writer = getattr(spline.points, "foreach_set", None)
    if callable(writer):
        writer("co", flat)
    # Blender 3.2 can leave the default first point at the origin even after
    # foreach_set. Pin every vertex by component so origin-starburst cannot
    # survive a partial write.
    for index, (x_m, y_m) in enumerate(xy_m):
        co = spline.points[index].co
        try:
            co[0] = float(x_m)
            co[1] = float(y_m)
            co[2] = z_value
            co[3] = 1.0
        except (TypeError, AttributeError, IndexError):
            spline.points[index].co = (float(x_m), float(y_m), z_value, 1.0)


def _create_poly_curve(
    name: str,
    points: list,
    closed: bool,
    collection: bpy.types.Collection,
    line_width: Optional[float],
    material: bpy.types.Material,
    z_offset_m: float = 0.0,
    use_tubes: bool = False,
) -> bpy.types.Object:
    """Create a Curve object with a POLY spline from a list of 2D points."""
    points_m = _points_m_from_mm(points)
    if len(points_m) < 2:
        return None

    curve_data = bpy.data.curves.new(name=name, type="CURVE")
    _configure_sheet_curve(curve_data, use_tubes)

    curve_data.bevel_depth = _curve_bevel_depth(line_width, use_tubes)

    spline = curve_data.splines.new("POLY")
    _write_spline_points(spline, points_m, z_offset_m=z_offset_m)
    spline.use_cyclic_u = closed

    # Material
    curve_data.materials.append(material)

    obj = bpy.data.objects.new(name, curve_data)
    collection.objects.link(obj)
    return obj


def _create_multi_poly_curve(
    name: str,
    runs: list,
    collection: bpy.types.Collection,
    line_width: Optional[float],
    material: bpy.types.Material,
    z_offset_m: float = 0.0,
    use_tubes: bool = False,
) -> Optional[bpy.types.Object]:
    """
    Create one Curve object containing multiple POLY splines.
    Used for dashed polylines to avoid creating one object per dash segment.
    """
    valid_runs = [run for run in (runs or []) if len(run) >= 2]
    if not valid_runs:
        return None

    curve_data = bpy.data.curves.new(name=name, type="CURVE")
    _configure_sheet_curve(curve_data, use_tubes)

    curve_data.bevel_depth = _curve_bevel_depth(line_width, use_tubes)

    for run in valid_runs:
        pts_m = _points_m_from_mm(run)
        if len(pts_m) < 2:
            continue
        spline = curve_data.splines.new("POLY")
        _write_spline_points(spline, pts_m, z_offset_m=z_offset_m)
        spline.use_cyclic_u = False

    curve_data.materials.append(material)
    obj = bpy.data.objects.new(name, curve_data)
    collection.objects.link(obj)
    return obj


def _create_compound_clip_fill(name, contours, collection, material, even_odd):
    """Fill the clip's contours together so native Curve tessellation keeps holes."""
    runs = []
    for contour in contours:
        points = _points_m_from_mm(contour)
        if len(points) > 1 and points[0] == points[-1]:
            points = points[:-1]
        if len(points) < 3 or len(points) != len(contour) - (contour[0] == contour[-1]):
            raise ValueError("Clip fill contains a degenerate or non-finite contour")
        runs.append(points)
    if not runs:
        raise ValueError("Clip fill contains no contours")
    if not even_odd and len(runs) > 1:
        raise ValueError("Compound nonzero clip fill requires a winding-aware intersection")

    curve_data = bpy.data.curves.new(name=name, type="CURVE")
    obj = None
    try:
        curve_data.dimensions = "2D"
        curve_data.fill_mode = "BOTH"
        curve_data.bevel_depth = 0.0
        curve_data.extrude = 0.0
        for points in runs:
            spline = curve_data.splines.new("POLY")
            _write_spline_points(spline, points)
            spline.use_cyclic_u = True
        curve_data.materials.append(material)
        obj = bpy.data.objects.new(name, curve_data)
        obj["bcs_compound_clip_fill"] = True
        obj["bcs_clip_fill_even_odd"] = bool(even_odd)
        obj["bcs_clip_fill_contour_count"] = len(runs)
        collection.objects.link(obj)
    except Exception:
        # An outer ring left behind without its holes would flood the shape.
        _discard_partial_clip_fill(obj, curve_data)
        raise
    return obj


def _discard_partial_clip_fill(obj, curve_data) -> None:
    """Best-effort removal of a clip fill that was not built completely."""
    try:
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
    except Exception:
        pass
    try:
        if curve_data is not None:
            bpy.data.curves.remove(curve_data)
    except Exception:
        pass


def _clip_fill_build_drop(page_data, group_id, prim, error) -> dict:
    """Host-side clip-fill issue record: one fill the builder could not build.

    ``paint_rect`` is the resolved row's rect here, i.e. the fill's visible
    (clipped) bounds; a resolved row no longer carries the rectangle the PDF painted.
    Writing the record must not raise: it runs while a drop is being handled.
    """
    record = {
        "seqno": None,
        "reason": "host-build-error",
        "action": "dropped-unsupported",
        "exact": False,
        "severity": "warning",
        "dropped": True,
        "detail": type(error).__name__,
        "paint_rect": [],
        "fill": None,
        "fill_opacity": None,
        "stage": "host-build",
    }
    try:
        record["detail"] = f"{type(error).__name__}: {error}"
    except Exception:
        pass  # str(error) raised; the type name still says what happened
    try:
        seqno = prim.source_draw_order
        if seqno is None:
            try:
                seqno = int(str(group_id).rpartition(":")[2])
            except ValueError:
                seqno = None
        record["seqno"] = seqno
        fill = prim.source_fill_color or prim.fill_color
        record["fill"] = list(fill) if fill is not None else None
        record["fill_opacity"] = prim.fill_opacity
        for row in getattr(page_data, "_source_drawings", None) or ():
            if isinstance(row, dict) and row.get("bcs_clip_fill_group_id") == group_id:
                record["paint_rect"] = [float(value) for value in tuple(row.get("rect") or ())[:4]]
                break
    except Exception:
        pass  # a shorter record still reports the drop
    return record


def _dash_pattern_to_model_mm(
    dash_pattern,
    dash_phase,
    pt_to_model_mm: float,
) -> Tuple[Optional[list], float]:
    """Convert a pdfcadcore dash array + phase (PDF points) to model mm.

    ``pt_to_model_mm`` is ``MM_PER_PT * page_scale``: the same factor the
    extractor applied to coordinates and ``line_width``. Consuming the raw
    point values as mm drew every pattern 72/25.4 = 2.83x too long (1011:
    31.2 mm centerline pitch for a 31.2 pt pattern; 15 mm bolt centerlines
    solid because the first 'dash' alone was 19.2 mm).
    """
    if not dash_pattern:
        return None, 0.0
    try:
        factor = float(pt_to_model_mm)
    except (TypeError, ValueError):
        factor = MM_PER_PT
    if not math.isfinite(factor) or factor <= 0.0:
        factor = MM_PER_PT
    try:
        pattern = [float(value) * factor for value in dash_pattern]
    except (TypeError, ValueError):
        return None, 0.0
    if not pattern:
        return None, 0.0
    try:
        phase = float(dash_phase or 0.0) * factor
    except (TypeError, ValueError):
        phase = 0.0
    if not math.isfinite(phase) or phase < 0.0:
        phase = 0.0
    return pattern, phase


def _sanitize_dash_pattern(dash_pattern) -> Optional[list]:
    """Normalize a dash pattern list to positive lengths in mm."""
    if not dash_pattern:
        return None
    try:
        vals = [float(v) for v in dash_pattern if float(v) > 0.0]
    except (TypeError, ValueError):
        return None
    if not vals:
        return None
    # Clamp pathological tiny dash entries that can create huge split loops.
    vals = [max(v, _MIN_DASH_MM) for v in vals]
    # PDF semantics: odd-length dash arrays are repeated.
    if len(vals) % 2 == 1:
        vals = vals * 2
    # If the whole pattern cycle is effectively sub-pixel at CAD scales,
    # treat as solid to avoid runaway splitting with no visual benefit.
    if sum(vals) < _MIN_PATTERN_CYCLE_MM:
        return None
    return vals


def _dash_polyline(points: list, dash_pattern: list, dash_phase: float = 0.0) -> list:
    """
    Split a polyline into visible dash runs according to dash_pattern (mm).
    Returns a list of point runs suitable for individual curve objects.

    *dash_phase* offsets the pattern start (in mm) for visual accuracy with
    PDF dash-phase values.
    """
    if len(points) < 2:
        return []

    pattern = _sanitize_dash_pattern(dash_pattern)
    if not pattern:
        return [points]

    # Preflight safety: estimate step count and bail out to solid when the
    # dash pattern is too dense for practical runtime.
    eps = 1e-9
    min_dash = max(min(pattern), eps)
    est_steps = 0.0
    for i in range(len(points) - 1):
        x0, y0 = points[i]
        x1, y1 = points[i + 1]
        est_steps += math.hypot(x1 - x0, y1 - y0) / min_dash
        if est_steps > _MAX_DASH_STEPS:
            return [points]

    runs = []
    current_run = []
    pattern_index = 0
    pattern_pos = 0.0
    draw_on = True

    # Apply dash phase offset: advance through the pattern by dash_phase mm
    # so the first visible dash starts at the correct offset.
    if dash_phase and dash_phase > 0.0:
        phase_remaining = float(dash_phase)
        cycle_len = sum(pattern)
        if cycle_len > 0:
            phase_remaining = phase_remaining % cycle_len
        while phase_remaining > eps:
            seg_remain = pattern[pattern_index] - pattern_pos
            if phase_remaining >= seg_remain:
                phase_remaining -= seg_remain
                pattern_pos = 0.0
                draw_on = not draw_on
                pattern_index = (pattern_index + 1) % len(pattern)
            else:
                pattern_pos += phase_remaining
                phase_remaining = 0.0
    step_counter = 0

    for i in range(len(points) - 1):
        x0, y0 = points[i]
        x1, y1 = points[i + 1]
        dx = x1 - x0
        dy = y1 - y0
        seg_len = math.hypot(dx, dy)
        if seg_len <= eps:
            continue

        ux = dx / seg_len
        uy = dy / seg_len
        remaining = seg_len
        cx = x0
        cy = y0

        while remaining > eps:
            step_counter += 1
            if step_counter > _MAX_DASH_STEPS:
                # Safety fallback: preserve geometry as solid instead of hanging.
                return [points]
            pat_len = max(pattern[pattern_index] - pattern_pos, eps)
            step = min(remaining, pat_len)
            nx = cx + ux * step
            ny = cy + uy * step

            if draw_on:
                if not current_run:
                    current_run.append((cx, cy))
                if (not current_run) or math.hypot(nx - current_run[-1][0], ny - current_run[-1][1]) > eps:
                    current_run.append((nx, ny))
            else:
                if len(current_run) >= 2:
                    runs.append(current_run)
                current_run = []

            remaining -= step
            cx, cy = nx, ny
            pattern_pos += step

            if pattern_pos >= pattern[pattern_index] - eps:
                pattern_index = (pattern_index + 1) % len(pattern)
                pattern_pos = 0.0
                draw_on = not draw_on

    if len(current_run) >= 2:
        runs.append(current_run)

    return runs


def _draw_stroked_polyline(
    name: str,
    points: list,
    closed: bool,
    collection: bpy.types.Collection,
    line_width: Optional[float],
    material: bpy.types.Material,
    dash_pattern=None,
    dash_phase: float = 0.0,
    z_offset_m: float = 0.0,
    use_tubes: bool = False,
) -> int:
    """
    Draw a solid or dashed polyline and return number of curve objects created.
    """
    if not points or len(points) < 2:
        return 0

    if closed:
        _create_poly_curve(
            name,
            points,
            True,
            collection,
            line_width,
            material,
            z_offset_m=z_offset_m,
            use_tubes=use_tubes,
        )
        return 1

    runs = _dash_polyline(points, dash_pattern, dash_phase=dash_phase) if dash_pattern else [points]
    if not runs:
        return 0
    valid_runs = [r for r in runs if len(r) >= 2]
    if not valid_runs:
        return 0
    if len(valid_runs) == 1:
        _create_poly_curve(
            name,
            valid_runs[0],
            False,
            collection,
            line_width,
            material,
            z_offset_m=z_offset_m,
            use_tubes=use_tubes,
        )
        return 1

    created = _create_multi_poly_curve(
        name,
        valid_runs,
        collection,
        line_width,
        material,
        z_offset_m=z_offset_m,
        use_tubes=use_tubes,
    )
    return 1 if created is not None else 0


def _batch_width_key(line_width: Optional[float]):
    """Stable grouping key for paper-space line widths."""
    if line_width is None:
        return None
    try:
        return round(float(line_width), 6)
    except (TypeError, ValueError):
        return None


def _sample_arc_points(
    center: Tuple[float, float],
    radius: float,
    start_angle: float,
    end_angle: float,
    num_points: int = _ARC_SAMPLE_COUNT,
) -> list:
    """Sample the core's DXF-style degree angles along a counterclockwise arc."""
    cx, cy = center
    # Normalize angle sweep
    start_angle = math.radians(start_angle)
    end_angle = math.radians(end_angle)
    sweep = end_angle - start_angle
    if sweep <= 0:
        sweep += 2.0 * math.pi

    pts = []
    for i in range(num_points + 1):
        t = i / float(num_points)
        angle = start_angle + t * sweep
        x = cx + radius * math.cos(angle)
        y = cy + radius * math.sin(angle)
        pts.append((x, y))
    return pts


def _create_nurbs_circle(
    name: str,
    center: Tuple[float, float],
    radius: float,
    collection: bpy.types.Collection,
    line_width: Optional[float],
    material: bpy.types.Material,
    z_offset_m: float = 0.0,
    use_tubes: bool = False,
    dash_pattern=None,
    dash_phase=0.,
    source_points=(),
) -> bpy.types.Object:
    """Create a NURBS circle curve object."""
    curve_data = bpy.data.curves.new(name=name, type="CURVE")
    _configure_sheet_curve(curve_data, use_tubes)

    curve_data.bevel_depth = _curve_bevel_depth(line_width, use_tubes)

    from .capsule_nurbs import capsule_controls

    runs = _dash_polyline([(0., 0.), (math.tau * radius, 0.)], dash_pattern, dash_phase) if dash_pattern else None
    if runs is None or (len(runs) == 1 and runs[0][0][0] == 0 and runs[0][-1][0] == math.tau * radius):
        # A zero-length round-capped segment is four exact rational quarter arcs.
        _, controls = capsule_controls(dict(start=center, end=center, length=0, width=2 * radius))
        arcs = [(True, controls)]
    else:
        # Measure dash lengths on the circumference from the PDF path's seam,
        # in its original direction. Each open quadratic spans at most 90 degrees.
        cx, cy = center
        seam = math.atan2(source_points[0][1]-cy, source_points[0][0]-cx) if source_points else 0.
        winding = sum((x-cx)*(v-cy) - (u-cx)*(y-cy)
                      for (x, y), (u, v) in zip(source_points, source_points[1:], strict=False))
        direction = -1 if winding < 0 else 1
        arcs = []
        for run in runs:
            start = seam + direction * run[0][0] / radius
            sweep = direction * (run[-1][0] - run[0][0]) / radius
            pieces = max(1, math.ceil(abs(sweep) / (math.pi / 2)))
            step = sweep / pieces
            weight = math.cos(step / 2)
            for i in range(pieces):
                a = start + i * step
                controls = [(radius*math.cos(t)/w, radius*math.sin(t)/w, w)
                            for t, w in ((a, 1.), (a+step/2, weight), (a+step, 1.))]
                arcs.append((False, controls))
    for cyclic, controls in arcs:
        spline = curve_data.splines.new("NURBS")
        coordinates = [((center[0] + x) * MM_TO_M, (center[1] + y) * MM_TO_M)
                       for x, y, _ in controls]
        _write_spline_points(spline, coordinates, z_offset_m=z_offset_m)
        for point, (_, _, weight) in zip(spline.points, controls, strict=True):
            point.co[3] = weight
        spline.order_u = 3
        spline.use_endpoint_u = not cyclic
        spline.use_bezier_u = cyclic
        spline.use_cyclic_u = cyclic

    curve_data.materials.append(material)

    obj = bpy.data.objects.new(name, curve_data)
    collection.objects.link(obj)
    return obj


# ── Mesh face builder ────────────────────────────────────────────────

# PDF fills may be collinear, open after closure strip, or otherwise have no
# drawable face area. _create_face_mesh still refuses to deliver those as
# meshes; build_page turns the same refusals into per-fill skips so the page
# (and its text) still imports. Unrelated geometry errors keep aborting.
_SKIPPABLE_SOURCE_FILL_ERRORS = frozenset(
    {
        "Source fill lacks a finite native face boundary",
        "Native source fill has no positive face area",
        "Native source fill mesh has no positive face area",
    }
)


def _is_skippable_source_fill_error(error: BaseException) -> bool:
    return isinstance(error, ValueError) and str(error) in _SKIPPABLE_SOURCE_FILL_ERRORS


def _record_skipped_source_fill(stats: dict, page_data: PageData, prim: Primitive, error: BaseException,
                                points) -> None:
    """Non-fatal diagnostic: one source fill had no deliverable face area."""
    detail = type(error).__name__
    try:
        detail = f"{type(error).__name__}: {error}"
    except Exception:
        pass
    finite_boundary = all(len(p) == 2 and all(math.isfinite(v) for v in p) for p in points)
    contains_area = finite_boundary and _polygon_area(points) > 0.0
    stats.setdefault("geometry_delivery_issues", []).append(
        {
            "page": int(page_data.page_number),
            "primitive_id": int(prim.id),
            "requested_type": "source_fill",
            "source_primitive_type": str(prim.type or ""),
            "delivered_type": None,
            "status": "failed" if contains_area else "skipped",
            "reason": "positive_area_source_fill_missing" if contains_area else "zero_area_or_degenerate_source_fill",
            "verification": "native_face_has_no_area" if contains_area else "no_positive_face_area",
            "detail": detail,
        }
    )


def _create_face_mesh(
    name: str,
    points: list,
    collection: bpy.types.Collection,
    material: bpy.types.Material,
    z_offset_m: float = 0.0,
) -> bpy.types.Object:
    """Create and verify a nonempty face without changing canonical points."""
    boundary = list(points)
    # PDF paths commonly repeat their initial point explicitly. A face closes
    # itself; creating a second native vertex at the same point corrupts its
    # boundary. Remove only exact closure, never nearby or interior vertices.
    if len(boundary) > 1 and tuple(boundary[0]) == tuple(boundary[-1]):
        boundary.pop()
    if len(boundary) < 3 or not all(
        len(point) == 2 and all(math.isfinite(float(v)) for v in point)
        for point in boundary
    ) or not math.isfinite(z_offset_m):
        raise ValueError("Source fill lacks a finite native face boundary")
    # Blender mesh area can be a tiny positive float for collinear or bowtie
    # loops whose XY shoelace is exactly zero; refuse those before ownership.
    planar_area = _polygon_area(boundary)
    if not math.isfinite(planar_area) or planar_area <= 0.0:
        raise ValueError("Native source fill has no positive face area")

    try:
        return _build_face_mesh(name, boundary, collection, material, z_offset_m)
    except ValueError as error:
        if tuple(boundary[0]) == (0.0, 0.0) or str(error) not in {
            "Native source fill has no positive face area",
            "Native source fill mesh has no positive face area",
        }:
            raise
        # A thin triangle far from the page origin can collapse when absolute
        # coordinates round to Blender's float32 mesh vertices. Store offsets
        # from its first vertex and place the object at that same model point.
        return _build_face_mesh(name, boundary, collection, material, z_offset_m, origin=boundary[0])


def _build_face_mesh(name, boundary, collection, material, z_offset_m, origin=(0.0, 0.0)):
    mesh = obj = bm = None
    try:
        mesh = bpy.data.meshes.new(name=name)
        bm = bmesh.new()
        ox, oy = origin
        verts = [bm.verts.new(((x - ox) * MM_TO_M, (y - oy) * MM_TO_M, z_offset_m))
                 for x, y in boundary]
        bm.verts.ensure_lookup_table()
        face = bm.faces.new(verts)
        area = float(face.calc_area())
        if not math.isfinite(area) or area <= 0:
            raise ValueError("Native source fill has no positive face area")
        bm.to_mesh(mesh)
        mesh.update()
        if len(mesh.vertices) != len(boundary) or len(mesh.polygons) != 1:
            raise ValueError("Native source fill lost its face during mesh conversion")
        saved_area = float(mesh.polygons[0].area)
        if not math.isfinite(saved_area) or saved_area <= 0:
            raise ValueError("Native source fill mesh has no positive face area")
        mesh.materials.append(material)
        obj = bpy.data.objects.new(name, mesh)
        if ox or oy:
            obj.location.x = ox * MM_TO_M
            obj.location.y = oy * MM_TO_M
        collection.objects.link(obj)
        return obj
    except Exception:
        # No empty mesh may count as a delivered fill. Remove only this
        # attempt's datablocks and let the existing import failure propagate.
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None:
            bpy.data.meshes.remove(mesh)
        raise
    finally:
        if bm is not None:
            bm.free()


def _try_create_source_fill_face(
    name: str,
    points: list,
    collection: bpy.types.Collection,
    material: bpy.types.Material,
    *,
    z_offset_m: float,
    stats: dict,
    page_data: PageData,
    prim: Primitive,
) -> Optional[bpy.types.Object]:
    """Create a source fill face, or skip a zero-area/degenerate PDF fill."""
    try:
        return _create_face_mesh(
            name, points, collection, material, z_offset_m=z_offset_m
        )
    except ValueError as error:
        if not _is_skippable_source_fill_error(error):
            raise
        _record_skipped_source_fill(stats, page_data, prim, error, points)
        return None


def _polygon_area(points: list) -> float:
    if len(points) < 3:
        return 0.0
    ox, oy = points[0]
    return abs(math.fsum(
        (x0 - ox) * (y1 - oy) - (x1 - ox) * (y0 - oy)
        for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1], strict=True)
    )) * 0.5


def _dedupe_closed_points(points: list) -> list:
    pts = list(points or [])
    if len(pts) >= 2:
        first = pts[0]
        last = pts[-1]
        try:
            if abs(first[0] - last[0]) <= 1e-9 and abs(first[1] - last[1]) <= 1e-9:
                pts = pts[:-1]
        except Exception:
            pass
    return pts


def _create_extruded_mesh(
    name: str,
    points: list,
    collection: bpy.types.Collection,
    material: bpy.types.Material,
    depth_m: float,
    z_offset_m: float = 0.0,
) -> Optional[bpy.types.Object]:
    """Create a simple prism mesh from a closed 2D polygon."""
    pts = _dedupe_closed_points(points)
    if len(pts) < 3 or depth_m <= 0.0:
        return None

    mesh = bpy.data.meshes.new(name=name)
    obj = bpy.data.objects.new(name, mesh)
    collection.objects.link(obj)

    bm = bmesh.new()
    bottom = [bm.verts.new((x * MM_TO_M, y * MM_TO_M, z_offset_m)) for x, y in pts]
    top = [bm.verts.new((x * MM_TO_M, y * MM_TO_M, z_offset_m + depth_m)) for x, y in pts]
    bm.verts.ensure_lookup_table()

    try:
        bm.faces.new(bottom)
    except ValueError:
        pass
    try:
        bm.faces.new(list(reversed(top)))
    except ValueError:
        pass
    for i in range(len(pts)):
        j = (i + 1) % len(pts)
        try:
            bm.faces.new((bottom[i], bottom[j], top[j], top[i]))
        except ValueError:
            pass

    bm.to_mesh(mesh)
    bm.free()
    mesh.materials.append(material)
    return obj


def _primitive_area_ratio(prim: Primitive, page_area: float) -> float:
    """Best-effort area ratio of a primitive relative to the page area."""
    if page_area <= 1e-9:
        return 0.0
    try:
        if prim.area is not None:
            a = abs(float(prim.area))
            if a > 0.0 and math.isfinite(a):
                return a / page_area
    except Exception:
        pass

    pts = prim.points or []
    if len(pts) >= 3:
        try:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            a = abs((max(xs) - min(xs)) * (max(ys) - min(ys)))
            if a > 0.0 and math.isfinite(a):
                return a / page_area
        except Exception:
            pass
    return 0.0


def _model3d_mode(config: dict) -> str:
    mode = str(config.get("model3d_mode", "off") or "off").strip().lower()
    if mode in {"yes", "true", "on", "auto_if_evidence"}:
        return "auto"
    if mode in {"closed", "closed_shapes", "extrude_closed_shapes", "force"}:
        return "extrude"
    return mode if mode in {"off", "auto", "extrude"} else "off"


def _model3d_primitive_area(prim: Primitive, points: Optional[list] = None) -> float:
    try:
        if prim.area is not None and abs(float(prim.area)) > 0.0:
            return abs(float(prim.area))
    except Exception:
        pass
    if prim.type == "circle" and prim.radius:
        try:
            return math.pi * float(prim.radius) * float(prim.radius)
        except Exception:
            return 0.0
    return _polygon_area(points or prim.points or [])


def _model3d_should_extrude(
    prim: Primitive,
    page_area: float,
    has_fill: bool,
    config: dict,
    points: Optional[list] = None,
) -> bool:
    mode = _model3d_mode(config)
    if mode == "off":
        return False
    try:
        depth_m = float(config.get("model3d_depth_m", 0.0) or 0.0)
    except (TypeError, ValueError):
        depth_m = 0.0
    if depth_m <= 0.0:
        return False
    area = _model3d_primitive_area(prim, points)
    if area <= 1e-6:
        return False
    if page_area > 1e-9 and area / page_area >= 0.80:
        return False
    if mode == "auto":
        return bool(config.get("model3d_intent_feasible")) and has_fill
    return True


def _near_white_fill(color) -> bool:
    """True when a fill is paper white. A gray or colored page rect is ink."""
    if not color:
        return False
    try:
        channels = tuple(float(channel) for channel in tuple(color)[:3])
    except (TypeError, ValueError):
        return False
    return len(channels) == 3 and all(channel >= 0.97 for channel in channels)


def _is_background_fill_primitive(prim: Primitive, page_area: float) -> bool:
    """
    Identify giant near-white page-cover fills that should be skipped.

    Those rectangles are the paper. The display aid draws that white sheet.
    A gray or colored rectangle that covers the page is real paint and must
    stay, or transparent images composite on white instead of the PDF.
    Smaller fill-only details (hole markers, icons) are kept either way.
    """
    if prim.type not in ("rect", "closed_loop"):
        return False
    if not _near_white_fill(prim.fill_color):
        return False
    return _primitive_area_ratio(prim, page_area) >= _BACKGROUND_FILL_AREA_RATIO


def _circle_polygon_points(
    center: Tuple[float, float],
    radius: float,
    segments: int = 48,
) -> list:
    """Approximate a circle with polygon points for mesh-face fill rendering."""
    segs = max(12, int(segments))
    cx, cy = center
    pts = []
    for i in range(segs):
        angle = 2.0 * math.pi * i / segs
        pts.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return pts


# ── Main entry point ─────────────────────────────────────────────────

def build_page(
    page_data: PageData,
    collection: bpy.types.Collection,
    config: Optional[dict] = None,
    progress_callback=None,
) -> dict:
    """
    Build Blender geometry from a PageData into the given collection.

    Args:
        page_data: Normalized page data from pdfcadcore extraction.
        collection: Target Blender collection for this page's objects.
        config: Import configuration dict with keys like
                'make_faces', 'group_by_color', 'detect_arcs'.

    Returns:
        Stats dict with counts of created objects.
    """
    if config is None:
        config = {}

    make_faces = config.get("make_faces", True)
    ignore_fill_only_shapes = bool(config.get("ignore_fill_only_shapes", True))
    group_by_color = config.get("group_by_color", True)
    map_dashes = config.get("map_dashes", True)
    visual_style = _normalize_style(config.get("visual_style", "source"))
    line_z_offset_m = float(config.get("line_z_offset_m", 0.0) or 0.0)
    # Points -> model mm for dash arrays; the engine passes MM_PER_PT *
    # user_scale (what the extractor used for coordinates and line_width).
    pt_to_model_mm = config.get("pt_to_model_mm", MM_PER_PT)
    # Keep source-width strokes visible; explicit wire-only configuration is optional.
    use_line_tubes = _use_paper_space_tubes(config)

    def _prim_dashes(prim: Primitive) -> Tuple[Optional[list], float]:
        """Dash array/phase for a primitive in model mm (None when unmapped)."""
        if not map_dashes:
            return None, 0.0
        return _dash_pattern_to_model_mm(
            prim.dash_pattern, prim.dash_phase, pt_to_model_mm
        )

    material_cache: Dict[str, bpy.types.Material] = {}
    collection_cache: Dict[Tuple[int, str], bpy.types.Collection] = {}
    stats = {
        "curves": 0,
        "meshes": 0,
        "circles": 0,
        "arcs": 0,
        "skipped_fill_only": 0,
        "batched_curve_primitives": 0,
        "batched_curve_runs": 0,
        "batched_curve_objects": 0,
        "model3d_solids": 0,
        "compound_clip_fills": 0,
        "compound_clip_contours": 0,
        "ordinary_compound_fills": 0,
        "ordinary_compound_contours": 0,
        "clip_fill_build_drops": [],
        "geometry_delivery_issues": [],
    }
    page_area = max(float(page_data.width or 0.0) * float(page_data.height or 0.0), 1e-9)
    from .bl_compound_fills import grouped_fill_primitives

    topology_limits = {
        name: int(config.get(f"compound_fill_{name}", default))
        for name, default in (("point_budget", 65536), ("work_budget", 131072),
                              ("candidate_budget", 32768), ("split_budget", 1024))
    }
    topology_cache = {}

    def _topology_checkpoint():
        # Splitting one large source fill must remain cancellable between the
        # ordinary per-primitive geometry heartbeats, before native allocation.
        return progress_callback(0.0) if progress_callback else None

    prims = grouped_fill_primitives(
        page_data, progress_callback=_topology_checkpoint,
        limits=topology_limits, topology_cache=topology_cache,
        nonzero_windings=config.get("_source_nonzero_windings"))
    clip_groups = {}
    for primitive in prims:
        if primitive.clip_fill_group_id:
            clip_groups.setdefault(primitive.clip_fill_group_id, []).append(primitive)
    built_clip_groups = set()
    total_prims = max(1, len(prims))
    from .import_session import cancel_heartbeat_interval

    configured_gap = max(1, int(config.get("geometry_heartbeat_every", 25) or 25))
    heartbeat_every = cancel_heartbeat_interval(
        total_prims,
        maximum_gap=min(25, configured_gap),
    )
    batch_open_curves = bool(config.get("batch_open_curves", True))
    open_curve_batches: Dict[Tuple[int, int, object, float], dict] = {}
    image_order_ids = set(config.get('_image_order_isolated_stroke_ids', ()))

    def _own_image_order_stroke(obj):
        if prim.id in image_order_ids and obj is not None:
            obj['pdf_image_order_primitive_id'] = prim.id
            config.setdefault('_image_order_stroke_objects', {}).setdefault(prim.id, []).append(obj)

    def _own_source_fill(obj, points):
        config.setdefault('_source_fill_objects', []).append({
            'object': obj, 'primitive_id': prim.id,
            'source_draw_order': getattr(prim, 'source_draw_order', None),
            'points_mm': [tuple(point) for point in points],
            'fill_rgb': tuple(prim.fill_color),
            'fill_opacity': getattr(prim, 'fill_opacity', None),
            'visual_style': visual_style,
        })

    def _queue_open_curve(
        name: str,
        points: list,
        target_col: bpy.types.Collection,
        line_width: Optional[float],
        material: bpy.types.Material,
        dash_pattern=None,
        dash_phase: float = 0.0,
    ) -> int:
        """Queue compatible open strokes into fewer Blender curve objects."""
        if not points or len(points) < 2:
            return 0
        if prim.id in image_order_ids:
            # A later source stroke must not share a native object with older
            # paint: that would raise unrelated geometry above an opaque image.
            runs = _dash_polyline(points, dash_pattern, dash_phase=dash_phase) if dash_pattern else [points]
            obj = _create_multi_poly_curve(
                name, runs, target_col, line_width, material,
                z_offset_m=line_z_offset_m, use_tubes=use_line_tubes,
            )
            _own_image_order_stroke(obj)
            return int(obj is not None)
        if not batch_open_curves:
            return _draw_stroked_polyline(
                name,
                points,
                False,
                target_col,
                line_width,
                material,
                dash_pattern=dash_pattern,
                dash_phase=dash_phase,
                z_offset_m=line_z_offset_m,
                use_tubes=use_line_tubes,
            )

        runs = _dash_polyline(points, dash_pattern, dash_phase=dash_phase) if dash_pattern else [points]
        valid_runs = [run for run in runs if len(run) >= 2]
        if not valid_runs:
            return 0

        key = (
            id(target_col),
            id(material),
            _batch_width_key(line_width),
            round(line_z_offset_m, 9),
        )
        batch = open_curve_batches.get(key)
        if batch is None:
            batch = {
                "name": name,
                "runs": [],
                "collection": target_col,
                "line_width": line_width,
                "material": material,
            }
            open_curve_batches[key] = batch
        batch["runs"].extend(valid_runs)
        stats["batched_curve_primitives"] += 1
        stats["batched_curve_runs"] += len(valid_runs)
        return 0

    def _flush_open_curve_batches() -> int:
        created = 0
        index = 0
        max_runs = max(1, int(_MAX_OPEN_CURVE_RUNS_PER_OBJECT))
        for batch in open_curve_batches.values():
            runs = batch["runs"]
            for start in range(0, len(runs), max_runs):
                chunk = runs[start : start + max_runs]
                index += 1
                obj_name = f"P{page_data.page_number}_batch_{index:03d}"
                obj = _create_multi_poly_curve(
                    obj_name,
                    chunk,
                    batch["collection"],
                    batch["line_width"],
                    batch["material"],
                    z_offset_m=line_z_offset_m,
                    use_tubes=use_line_tubes,
                )
                if obj is not None:
                    created += 1
        stats["batched_curve_objects"] = created
        stats["curves"] += created
        open_curve_batches.clear()
        return created

    for idx, prim in enumerate(prims):
        if progress_callback and (idx % heartbeat_every == 0):
            progress_result = None
            try:
                progress_result = progress_callback((idx + 1) / float(total_prims))
            except Exception:
                pass
            if progress_result is False:
                from .import_session import ImportCancelledError

                raise ImportCancelledError("PDF import cancelled during geometry building")
        if prim.clip_fill_group_id:
            group_id = prim.clip_fill_group_id
            if group_id in built_clip_groups:
                continue
            built_clip_groups.add(group_id)
            if not make_faces:
                continue
            members = clip_groups[group_id]
            if group_id.startswith("pdf-fill:"):
                # The extractor assigns IDs in source contour order. Its arc
                # detection pass can reorder primitives of different lengths.
                members = sorted(members, key=lambda member: member.id)
            obj = None
            try:
                if any(p.fill_color != prim.fill_color or p.clip_fill_even_odd != prim.clip_fill_even_odd for p in members):
                    raise ValueError("Clip fill contours disagree about their source fill")
                target_col = _resolve_collection(collection, prim, group_by_color, collection_cache=collection_cache)
                material = _get_or_create_material(prim.fill_color, material_cache, style=visual_style)
                fill_kind = "pdf_fill" if group_id.startswith("pdf-fill:") else "clip_fill"
                fill_contours=[p.points for p in members]
                if fill_kind == "pdf_fill":
                    from .bl_compound_fills import nonzero_fill_contours, split_self_crossing_contours
                    fill_contours = topology_cache.get(group_id)
                    if fill_contours is None:
                        topology = split_self_crossing_contours if prim.clip_fill_even_odd else nonzero_fill_contours
                        winding_args = {}
                        if not prim.clip_fill_even_odd:
                            windings = topology_cache.get(group_id+":winding")
                            if windings is None:
                                winding_args["directed_contours"] = topology_cache[group_id+":directed"]
                            else:
                                winding_args["source_windings"] = windings
                        fill_contours = topology(
                            [p.points for p in members], progress_callback=_topology_checkpoint,
                            **winding_args, **topology_limits)
                obj = _create_compound_clip_fill(
                    f"P{page_data.page_number}_{fill_kind}_{prim.id}",
                    fill_contours, target_col, material,
                    True if fill_kind == "pdf_fill" else prim.clip_fill_even_odd,
                )
                obj["bcs_clip_fill_group_id"] = group_id
                if fill_kind == "pdf_fill":
                    obj["bcs_ordinary_pdf_fill"] = True
                    obj["pdf_source_fill_rule"] = "evenodd" if prim.clip_fill_even_odd else "nonzero"
                    if not prim.clip_fill_even_odd:
                        obj["pdf_source_winding_proof"] = (
                            "unique_directed_source_svg" if topology_cache[group_id+":winding"] is not None
                            else "source_path_segments")
                    if (len(fill_contours) != len(members)
                            or sum(map(len, fill_contours)) != sum(
                                len(p.points) - int(p.points[0] == p.points[-1]) for p in members)):
                        import json

                        obj["pdf_original_fill_contours_mm"] = json.dumps([p.points for p in members])
            except Exception as error:
                from .import_session import ImportCancelledError

                if isinstance(error, ImportCancelledError):
                    raise
                # One fill this builder cannot express is left out and reported;
                # it never costs the page or the document.
                if obj is not None:
                    _discard_partial_clip_fill(obj, getattr(obj, "data", None))
                if group_id.startswith("pdf-fill:"):
                    # Never leave a false outer face behind. Original paths
                    # remain editable, but an unproven fill is a delivery
                    # failure, not a claimed visual or raster approximation.
                    target_col = _resolve_collection(collection, prim, group_by_color,
                                                     collection_cache=collection_cache)
                    material = _get_or_create_material(prim.fill_color, material_cache, style=visual_style)
                    source_obj = _create_compound_clip_fill(
                        f"P{page_data.page_number}_unsupported_source_fill_{prim.id}",
                        [p.points for p in members], target_col, material, True)
                    source_obj.data.fill_mode = "NONE"
                    source_obj["pdf_unsupported_fill_source_paths"] = True
                    source_obj["pdf_source_fill_reason"] = str(error)
                    stats["curves"] += 1
                    stats["geometry_delivery_issues"].append({
                        "page": page_data.page_number, "primitive_id": prim.id,
                        "primitive_ids": [p.id for p in members],
                        "source_draw_order": prim.source_draw_order,
                        "status": "failed", "stage": "ordinary_compound_topology",
                        "reason": str(error), "source_paths_retained": True,
                        "native_object": source_obj.name,
                        "raster_fallback": "Select Raster import mode for full-page appearance; "
                                           "an unproven crop could cover unrelated editable text",
                    })
                else:
                    stats["clip_fill_build_drops"].append(
                        _clip_fill_build_drop(page_data, group_id, prim, error)
                    )
                continue
            # Register only successfully built source paint; ownership errors
            # remain failures rather than reported geometric omissions.
            source_orders = {p.source_draw_order for p in members}
            source_opacities = {p.fill_opacity for p in members}
            config.setdefault('_source_compound_fill_objects', []).append({
                'object': obj, 'primitive_ids': [p.id for p in members],
                'contours_mm': [[tuple(point) for point in contour] for contour in fill_contours],
                'original_contours_mm': [[tuple(point) for point in p.points] for p in members],
                'source_draw_order': next(iter(source_orders)) if len(source_orders) == 1 else None,
                'fill_opacity': next(iter(source_opacities)) if len(source_opacities) == 1 else None,
                'fill_rgb': tuple(prim.fill_color), 'visual_style': visual_style,
                'even_odd': prim.clip_fill_even_odd,
            })
            stats["curves"] += 1
            if group_id.startswith("pdf-fill:"):
                stats["ordinary_compound_fills"] += 1
                stats["ordinary_compound_contours"] += len(members)
            else:
                stats["compound_clip_fills"] += 1
                stats["compound_clip_contours"] += len(members)
            continue

        has_fill_any = prim.fill_color is not None
        has_stroke_any = prim.stroke_color is not None
        if (
            ignore_fill_only_shapes
            and has_fill_any
            and not has_stroke_any
            and _is_background_fill_primitive(prim, page_area)
        ):
            stats["skipped_fill_only"] += 1
            continue

        target_col = _resolve_collection(
            collection,
            prim,
            group_by_color,
            collection_cache=collection_cache,
        )
        mat = _get_or_create_material(
            prim.stroke_color or prim.fill_color,
            material_cache,
            style=visual_style,
        )

        obj_name = f"P{page_data.page_number}_{prim.type}_{prim.id}"

        if prim.type == "line":
            dash_pattern_mm, dash_phase_mm = _prim_dashes(prim)
            created = _queue_open_curve(
                obj_name, prim.points, target_col,
                prim.line_width, mat,
                dash_pattern=dash_pattern_mm,
                dash_phase=dash_phase_mm,
            )
            stats["curves"] += created

        elif prim.type == "polyline":
            dash_pattern_mm, dash_phase_mm = _prim_dashes(prim)
            created = _queue_open_curve(
                obj_name, prim.points, target_col,
                prim.line_width, mat,
                dash_pattern=dash_pattern_mm,
                dash_phase=dash_phase_mm,
            )
            stats["curves"] += created

        elif prim.type == "arc":
            dash_pattern_mm, _dash_phase_mm = _prim_dashes(prim)
            if prim.center and prim.radius and prim.start_angle is not None and prim.end_angle is not None:
                arc_pts = _sample_arc_points(
                    prim.center, prim.radius,
                    prim.start_angle, prim.end_angle,
                    _ARC_SAMPLE_COUNT,
                )
                created = _queue_open_curve(
                    obj_name, arc_pts, target_col,
                    prim.line_width, mat,
                    dash_pattern=dash_pattern_mm,
                )
                stats["curves"] += created
                stats["arcs"] += 1
            elif prim.points and len(prim.points) >= 2:
                # Fallback: use polyline points
                created = _queue_open_curve(
                    obj_name, prim.points, target_col,
                    prim.line_width, mat,
                    dash_pattern=dash_pattern_mm,
                )
                stats["curves"] += created

        elif prim.type == "circle":
            has_fill = prim.fill_color is not None
            has_stroke = prim.stroke_color is not None
            fill_face_z = line_z_offset_m - max(0.0005, (_MIN_BEVEL_DEPTH * 1.5))

            if prim.center and prim.radius:
                circle_points = _circle_polygon_points(prim.center, prim.radius)
                if make_faces and has_fill:
                    fill_mat = _get_or_create_material(
                        prim.fill_color or prim.stroke_color,
                        material_cache,
                        style=visual_style,
                    )
                    face_obj = _try_create_source_fill_face(
                        obj_name + "_face",
                        circle_points,
                        target_col,
                        fill_mat,
                        z_offset_m=fill_face_z,
                        stats=stats,
                        page_data=page_data,
                        prim=prim,
                    )
                    if face_obj is not None:
                        _own_source_fill(face_obj, circle_points)
                        stats["meshes"] += 1
                if _model3d_should_extrude(prim, page_area, has_fill, config, circle_points):
                    solid_mat = _get_or_create_material(
                        prim.fill_color or prim.stroke_color,
                        material_cache,
                        style=visual_style,
                    )
                    if _create_extruded_mesh(
                        obj_name + "_solid",
                        circle_points,
                        target_col,
                        solid_mat,
                        float(config.get("model3d_depth_m", 0.0) or 0.0),
                        z_offset_m=fill_face_z,
                    ):
                        stats["meshes"] += 1
                        stats["model3d_solids"] += 1

                if has_stroke or not has_fill:
                    dash_pattern, phase = _prim_dashes(prim)
                    _create_nurbs_circle(
                        obj_name, prim.center, prim.radius, target_col, prim.line_width, mat,
                        z_offset_m=line_z_offset_m, use_tubes=use_line_tubes,
                        dash_pattern=dash_pattern, dash_phase=phase, source_points=prim.points,
                    )
                    stats["circles"] += 1
            elif prim.points and len(prim.points) >= 3:
                if make_faces and has_fill:
                    fill_mat = _get_or_create_material(
                        prim.fill_color or prim.stroke_color,
                        material_cache,
                        style=visual_style,
                    )
                    face_obj = _try_create_source_fill_face(
                        obj_name + "_face",
                        prim.points,
                        target_col,
                        fill_mat,
                        z_offset_m=fill_face_z,
                        stats=stats,
                        page_data=page_data,
                        prim=prim,
                    )
                    if face_obj is not None:
                        _own_source_fill(face_obj, prim.points)
                        stats["meshes"] += 1
                if _model3d_should_extrude(prim, page_area, has_fill, config, prim.points):
                    solid_mat = _get_or_create_material(
                        prim.fill_color or prim.stroke_color,
                        material_cache,
                        style=visual_style,
                    )
                    if _create_extruded_mesh(
                        obj_name + "_solid",
                        prim.points,
                        target_col,
                        solid_mat,
                        float(config.get("model3d_depth_m", 0.0) or 0.0),
                        z_offset_m=fill_face_z,
                    ):
                        stats["meshes"] += 1
                        stats["model3d_solids"] += 1
                if has_stroke or not has_fill:
                    # Closed polyline fallback
                    _create_poly_curve(
                        obj_name,
                        prim.points,
                        True,
                        target_col,
                        prim.line_width,
                        mat,
                        z_offset_m=line_z_offset_m,
                        use_tubes=use_line_tubes,
                    )
                    stats["curves"] += 1

        elif prim.type in ("closed_loop", "rect"):
            has_fill = prim.fill_color is not None
            has_stroke = prim.stroke_color is not None
            prim_area = abs(float(prim.area or 0.0))
            area_ratio = (prim_area / page_area) if page_area > 0.0 else 0.0
            # A near-white page-sized fill is paper. The display aid draws it.
            # Colored or gray page rectangles are ink and stay under the linework.
            is_giant_page_fill = area_ratio >= 0.92 and _near_white_fill(prim.fill_color)
            create_face = bool(make_faces and has_fill and len(prim.points) >= 3 and not is_giant_page_fill)
            create_outline = bool(len(prim.points) >= 2 and has_stroke)
            # Keep fills slightly below linework to avoid z-fighting.
            face_z = line_z_offset_m if getattr(prim, "source_stroke_face", False) else (
                line_z_offset_m - max(0.0005, (_MIN_BEVEL_DEPTH * 1.5))
            )

            if create_face:
                face_mat = _get_or_create_material(
                    prim.fill_color or prim.stroke_color,
                    material_cache,
                    style=visual_style,
                )
                outline_obj = None
                if create_outline:
                    outline_obj = _create_poly_curve(
                        obj_name + "_outline", prim.points, True, target_col,
                        prim.line_width, mat,
                        z_offset_m=line_z_offset_m,
                        use_tubes=use_line_tubes,
                    )
                face_obj = _try_create_source_fill_face(
                    obj_name + "_face",
                    prim.points,
                    target_col,
                    face_mat,
                    z_offset_m=face_z,
                    stats=stats,
                    page_data=page_data,
                    prim=prim,
                )
                if face_obj is not None:
                    # A clipped pen lies on the stroke plane, above the fill band.
                    if not getattr(prim, "source_stroke_face", False):
                        _own_source_fill(face_obj, prim.points)
                    if 0.0 < prim.fill_opacity < 1.0:
                        config.setdefault("_source_paint_objects", {})[prim.id] = (
                            face_obj,
                            outline_obj,
                        )
                    stats["meshes"] += 1
                    if _model3d_should_extrude(prim, page_area, has_fill, config, prim.points):
                        if _create_extruded_mesh(
                            obj_name + "_solid",
                            prim.points,
                            target_col,
                            face_mat,
                            float(config.get("model3d_depth_m", 0.0) or 0.0),
                            z_offset_m=face_z,
                        ):
                            stats["meshes"] += 1
                            stats["model3d_solids"] += 1
                if create_outline:
                    _own_image_order_stroke(outline_obj)
                    stats["curves"] += 1
            elif create_outline:
                outline_obj = _create_poly_curve(
                    obj_name, prim.points, True, target_col,
                    prim.line_width, mat,
                    z_offset_m=line_z_offset_m,
                    use_tubes=use_line_tubes,
                )
                _own_image_order_stroke(outline_obj)
                stats["curves"] += 1
                if _model3d_should_extrude(prim, page_area, has_fill, config, prim.points):
                    if _create_extruded_mesh(
                        obj_name + "_solid",
                        prim.points,
                        target_col,
                        mat,
                        float(config.get("model3d_depth_m", 0.0) or 0.0),
                        z_offset_m=face_z,
                    ):
                        stats["meshes"] += 1
                        stats["model3d_solids"] += 1

        else:
            # Preserve the source point path as geometry, but never hide that
            # the normalized primitive kind was not understood.  Unknown open
            # paths are built immediately (instead of batched) so delivery can
            # be verified for this exact primitive before it is reported.
            issue = {
                "page": int(page_data.page_number),
                "primitive_id": int(prim.id),
                "requested_type": "geometry",
                "source_primitive_type": str(prim.type or ""),
                "delivered_type": None,
                "status": "failed",
                "reason": "unknown_normalized_primitive_type",
                "verification": "not_created",
            }
            if prim.points and len(prim.points) >= 2:
                dash_pattern_mm, dash_phase_mm = _prim_dashes(prim)
                created = _draw_stroked_polyline(
                    obj_name, prim.points, bool(prim.closed), target_col,
                    prim.line_width, mat,
                    dash_pattern=dash_pattern_mm,
                    dash_phase=dash_phase_mm,
                    z_offset_m=line_z_offset_m,
                    use_tubes=use_line_tubes,
                )
                stats["curves"] += created
                if created > 0:
                    issue.update({
                        "delivered_type": "polyline_geometry",
                        "status": "verified",
                        "verification": "source_points_preserved",
                    })
            else:
                issue["reason"] = "unknown_primitive_without_polyline_points"
            stats["geometry_delivery_issues"].append(issue)

    _flush_open_curve_batches()

    if progress_callback:
        progress_result = None
        try:
            progress_result = progress_callback(1.0)
        except Exception:
            pass
        if progress_result is False:
            from .import_session import ImportCancelledError

            raise ImportCancelledError("PDF import cancelled after geometry building")
    return stats
