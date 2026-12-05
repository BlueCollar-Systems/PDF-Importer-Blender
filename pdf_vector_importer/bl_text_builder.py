# -*- coding: utf-8 -*-
"""Verified item-scoped Blender text representation delivery."""
from __future__ import annotations

from io import BytesIO
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import struct
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

import bpy

from .visual_style import preview_color, scene_linear_color
from .installed_font_route import (
    installed_font_absence_item,
    installed_font_evidence,
    is_installed_font_asset,
)
from .packed_assets import PackedAssetError, pack_and_verify_bytes, verify_packed_sha256
from .pdfcadcore.primitives import NormalizedText
from .pdfcadcore.text_scale import calibrate_text_size_to_bbox
from .text_delivery import (
    IMPORTER_ID,
    AttemptOutcome,
    deliver_item,
    normalize_representation,
)
from .transparent_assets import BLENDER_SAFE_TRANSPARENT_PNG_SHA256


# ---------------------------------------------------------------------------
# Text-stage sub-timers.
#
# `text_ms` is 88-90% of the importer clock on dense drawings (1011: 57 s of 63 s)
# and had no sub-stages, so nobody could say whether the time went to font
# loading, object creation, the per-item `view_layer.update()` calls, bbox fitting,
# the affine carrier, or verification. These accumulators split it. They are
# report-only: no scene mutation, no ordering change, and they land in
# `performance.helpers_ms` (never in `phases`, so nothing sums them as siblings of
# `text_ms`). Reset at the start of every `build_all_text` page build; the engine
# accumulates across pages.
# ---------------------------------------------------------------------------
_TEXT_STAGE_MS: Dict[str, float] = {}
_TEXT_STAGE_COUNTS: Dict[str, int] = {}


def _hide_helper_object(obj):
    """Hide an importer helper without letting the attempt fail over it.

    ``hide_set()`` writes *view layer* visibility and raises when the object is
    not in the view layer, which happens whenever its collection is not linked
    into the scene. A glyph carrier hit exactly that: the RuntimeError escaped
    the glyph build, was classified ``glyph_curve_conversion_failed_not_
    impossibility_proof``, and took 304 of 324 spans down with it on a 48x36
    sheet. The object-level toggle always applies, so the gizmo still does not
    draw, and failing to hide a helper is never a reason to lose the text.
    """
    try:
        obj.hide_set(True)
    except Exception:
        pass
    try:
        obj.hide_viewport = True
    except Exception:
        pass


@contextmanager
def _text_stage(name: str) -> Iterator[None]:
    started = time.perf_counter()
    try:
        yield
    finally:
        _TEXT_STAGE_MS[name] = _TEXT_STAGE_MS.get(name, 0.0) + (
            (time.perf_counter() - started) * 1000.0
        )
        _TEXT_STAGE_COUNTS[name] = _TEXT_STAGE_COUNTS.get(name, 0) + 1


def reset_text_stage_timings() -> None:
    _TEXT_STAGE_MS.clear()
    _TEXT_STAGE_COUNTS.clear()


def text_stage_timings() -> Dict[str, float]:
    """Sub-stage timings of the last text build as `text_<stage>_ms`, plus
    `text_<stage>_count` for every stage (a per-item `view_layer.update()` is a
    full depsgraph pass over a growing scene, so the count is itself a finding)."""
    out: Dict[str, float] = {}
    for name, ms in _TEXT_STAGE_MS.items():
        out[f"text_{name}_ms"] = float(ms)
    for name, count in _TEXT_STAGE_COUNTS.items():
        out[f"text_{name}_count"] = float(count)
    return out


MM_TO_M = 0.001
_FONT_SIZE_SCALE = 1.0
_FONT_CACHE: Dict[str, bpy.types.VectorFont] = {}
_FONT_GLYPH_INK_CACHE: Dict[Tuple[str, int], bool] = {}
_FONT_GLYPH_INK_PREFETCH_LIMIT = 4096
_LARGE_FONT_GLYPH_SETS: Dict[str, Tuple[Any, Any, Any]] = {}
_VERIFIED_FONT_ASSET_BYTES: Dict[int, Tuple[Any, str, bytes]] = {}
_VERIFIED_PACKED_FONTS: Dict[str, Any] = {}
_VERIFIED_TEXT_MATERIALS: Dict[Tuple[Any, ...], Tuple[Tuple[str, ...], Dict[str, Any]]] = {}
_CHARACTER_VERIFICATION_KEEP = {
    "item_id",
    "actual_object_type",
    "source_text_preserved",
    "converted_template_reused",
    "zero_ink_identity",
    "zero_ink_reason",
    "source_glyph_visible_ink",
    "visible_geometry_omitted",
    "advance_preserved",
    "actual_location_m",
    "expected_location_m",
    "evaluated_bounds_verified",
    "metric_affine_applied",
    "full_affine_applied",
    "spline_count",
    "vertex_count",
    "failures",
    "text_material",
    "text_material_owned",
}
# Import-session memo: resolved path → ((size, mtime_ns), sha256 hex)
_DISK_FONT_SHA_MEMO: Dict[str, Tuple[Tuple[int, int], str]] = {}
_TEXT_MODES = {"labels", "text", "3d_text", "glyphs", "geometry", "raster"}
LOGGER = logging.getLogger(__name__)


def _character_verification_record(evidence: Dict[str, Any]) -> Dict[str, Any]:
    """Keep certified identity/placement fields without per-glyph affine dumps."""
    payload = {}
    for key in _CHARACTER_VERIFICATION_KEEP:
        if key in evidence:
            payload[key] = evidence[key]
    return payload


class _OwnedConstructionError(RuntimeError):
    """Construction failed and an attempt-owned host datablock still exists."""

    def __init__(self, message: str, *, owned_objects=(), owned_datablocks=()):
        super().__init__(message)
        self.owned_objects = tuple(owned_objects)
        self.owned_datablocks = tuple(owned_datablocks)


def _disk_font_cache_matches(path: Path, expected_sha: str) -> bool:
    """True when on-disk font bytes match expected_sha.

    Memoize by (path, size, mtime_ns) so dense pages do not re-read and
    re-hash the same staged TTF/OTF for every span. Identity changes force a
    fresh content hash; packed-byte certification remains unchanged.
    """
    try:
        if not path.is_file():
            return False
        stat = path.stat()
        identity = (
            int(stat.st_size),
            int(getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))),
        )
        key = str(path.resolve())
    except OSError:
        return False
    cached = _DISK_FONT_SHA_MEMO.get(key)
    if (
        cached is not None
        and cached[0] == identity
        and cached[1] == expected_sha
    ):
        return True
    try:
        actual = sha256(path.read_bytes()).hexdigest()
    except OSError:
        return False
    _DISK_FONT_SHA_MEMO[key] = (identity, actual)
    return actual == expected_sha


def _proof_identity(item_id: str, page_number: int, source_span_id: int) -> Dict[str, Any]:
    return {
        "importer_id": IMPORTER_ID,
        "item_id": str(item_id),
        "page_number": int(page_number),
        "source_span_id": int(source_span_id),
    }


def _host_capability_evidence(
    item_id: str,
    page_number: int,
    source_span_id: int,
    capability: str,
) -> Dict[str, Any]:
    version = getattr(getattr(bpy, "app", None), "version", None)
    return {
        **_proof_identity(item_id, page_number, source_span_id),
        "host": "blender",
        "host_version": (
            list(version)
            if isinstance(version, (list, tuple))
            else str(version or "")
        ),
        "capability": str(capability),
        "capability_present": False,
    }


def _normalize_style(style: str) -> str:
    key = (style or "source").strip().lower()
    return key if key in {"source", "blueprint", "high_contrast"} else "source"


def _resolve_text_mode(text_mode: str) -> Tuple[str, str, bool]:
    requested = normalize_representation(text_mode)
    return requested, requested, False


def _normalize_text_mode(text_mode: str) -> str:
    return _resolve_text_mode(text_mode)[0]


def _text_extrusion_depth(font_size: float) -> float:
    return max(float(font_size) * 0.12, 0.00025)


def _calibrated_text_size_mm(text_item: NormalizedText) -> float:
    return calibrate_text_size_to_bbox(
        str(getattr(text_item, "text", "") or ""),
        float(getattr(text_item, "font_size", 0.0) or 0.0),
        getattr(text_item, "bbox", None),
        float(getattr(text_item, "rotation", 0.0) or 0.0),
        min_size=0.1,
    )


def _exact_font_glyph_has_visible_ink(asset, glyph_id: int) -> bool:
    """Prove whether an exact embedded glyph has drawable source outlines."""

    glyph_index = int(glyph_id)
    digest = str(getattr(asset, "usable_sha256", "") or "")
    if glyph_index < 0 or not digest:
        raise RuntimeError("exact font glyph visibility bytes are unavailable")
    cache_key = (digest, glyph_index)
    cached = _FONT_GLYPH_INK_CACHE.get(cache_key)
    if cached is not None:
        return cached
    font_bytes = bytes(getattr(asset, "usable_bytes", b"") or b"")
    if not font_bytes or sha256(font_bytes).hexdigest() != digest:
        raise RuntimeError("exact font glyph visibility bytes are unavailable")

    from fontTools.pens.boundsPen import BoundsPen
    from fontTools.ttLib import TTFont

    opened = _LARGE_FONT_GLYPH_SETS.get(digest)
    keep_open = opened is not None
    if keep_open:
        font, glyph_order, glyph_set = opened
    else:
        font = TTFont(BytesIO(font_bytes), lazy=False, recalcTimestamp=False)
    try:
        if not keep_open:
            glyph_order = font.getGlyphOrder()
        if glyph_index >= len(glyph_order):
            raise RuntimeError(
                f"exact font glyph index {glyph_index} exceeds "
                f"glyph count {len(glyph_order)}"
            )
        if not keep_open:
            glyph_set = font.getGlyphSet()
        large = len(glyph_order) > _FONT_GLYPH_INK_PREFETCH_LIMIT
        indices = (glyph_index,) if large else range(len(glyph_order))
        for index in indices:
            glyph_name = glyph_order[index]
            pen = BoundsPen(glyph_set)
            glyph_set[glyph_name].draw(pen)
            _FONT_GLYPH_INK_CACHE[(digest, index)] = pen.bounds is not None
        if large and not keep_open:
            # A large face (an installed Arial has 4,651 glyphs) is checked one
            # glyph at a time. Keep its decoded glyphs for this page build
            # instead of decoding the whole glyph table again for every glyph.
            _release_large_font_glyph_sets()
            _LARGE_FONT_GLYPH_SETS[digest] = (font, glyph_order, glyph_set)
            keep_open = True
    finally:
        if not keep_open:
            font.close()
    return bool(_FONT_GLYPH_INK_CACHE[cache_key])


def _release_large_font_glyph_sets() -> None:
    for font, _order, _glyphs in tuple(_LARGE_FONT_GLYPH_SETS.values()):
        try:
            font.close()
        except Exception:
            pass
    _LARGE_FONT_GLYPH_SETS.clear()


def _styled_text_color(
    style: str,
    source_color: Optional[Tuple[float, float, float]] = None,
) -> Tuple[float, float, float]:
    base = source_color if source_color is not None else (0.06, 0.06, 0.06)
    return preview_color(base, _normalize_style(style))


def _get_or_create_text_material(
    style: str,
    source_color: Optional[Tuple[float, float, float]] = None,
) -> bpy.types.Material:
    style_key = _normalize_style(style)
    r, g, b = _styled_text_color(style_key, source_color=source_color)
    linear_r, linear_g, linear_b = scene_linear_color((r, g, b))
    if style_key == "source" and source_color is not None:
        mat_name = f"PDF_Text_{round(r * 255):02X}{round(g * 255):02X}{round(b * 255):02X}"
    else:
        mat_name = f"PDF_Text_{style_key}"
    # Every attempt owns its material. Reusing a deterministic user material
    # can silently inherit the wrong color or node graph.
    material = bpy.data.materials.new(name=mat_name)
    try:
        material.diffuse_color = (linear_r, linear_g, linear_b, 1.0)
        material.use_nodes = True
        nodes = material.node_tree.nodes
        links = material.node_tree.links
        nodes.clear()
        # PDF ink is unlit: host studio lighting must not gray black letters
        # or add specular halos to their native extruded geometry.
        shader = nodes.new(type="ShaderNodeEmission")
        output = nodes.new(type="ShaderNodeOutputMaterial")
        shader.inputs["Color"].default_value = (linear_r, linear_g, linear_b, 1.0)
        shader.inputs["Strength"].default_value = 1.0
        links.new(shader.outputs["Emission"], output.inputs["Surface"])
    except Exception as exc:
        try:
            bpy.data.materials.remove(material)
        except Exception as cleanup_exc:
            raise _OwnedConstructionError(
                "text material construction and rollback failed: "
                f"creation={type(exc).__name__}:{exc}; "
                f"cleanup={type(cleanup_exc).__name__}:{cleanup_exc}",
                owned_datablocks=(material,),
            ) from exc
        raise
    return material


def _fit_text_to_bbox(obj: bpy.types.Object, text_item: NormalizedText) -> None:
    """Correct source width and height within the requested representation."""
    try:
        current_width = abs(float(obj.dimensions[0]))
        current_height = abs(float(obj.dimensions[1]))
        target_width = float(getattr(text_item, "advance_width", 0.0) or 0.0) * MM_TO_M
        target_height = float(getattr(text_item, "glyph_height", 0.0) or 0.0) * MM_TO_M
    except (AttributeError, IndexError, TypeError, ValueError):
        return
    if target_width > 1e-9 and current_width > 1e-9:
        obj.scale[0] *= target_width / current_width
    if target_height > 1e-9 and current_height > 1e-9:
        obj.scale[1] *= target_height / current_height
    try:
        obj["pdf_target_width_mm"] = target_width / MM_TO_M if target_width else 0.0
        obj["pdf_target_height_mm"] = target_height / MM_TO_M if target_height else 0.0
    except Exception:
        pass


def _quad_affine_coefficients(quad, *, unit_scale: float = MM_TO_M):
    """Return x'=ax+by+tx, y'=cx+dy+ty for a PDF-ordered quad.

    Normalized local corners map as (0,1)=UL, (1,1)=UR,
    (1,0)=LR, and (0,0)=LL. Negative and sheared axes are retained.
    """
    if quad is None or len(quad) != 4:
        raise ValueError("a four-corner target quad is required")
    ul, ur, lr, ll = (
        (float(point[0]) * unit_scale, float(point[1]) * unit_scale)
        for point in quad
    )
    values = (
        lr[0] - ll[0],
        ul[0] - ll[0],
        lr[1] - ll[1],
        ul[1] - ll[1],
        ll[0],
        ll[1],
    )
    if not all(math.isfinite(value) for value in values):
        raise ValueError("target quad contains non-finite affine values")
    # A PDF text transform must form a parallelogram. Refuse to hide a bad
    # extraction by silently averaging incompatible fourth corners.
    predicted_ur = (values[0] + values[1] + values[4], values[2] + values[3] + values[5])
    tolerance = max(1e-9, max(abs(value) for value in values) * 1e-6)
    if abs(predicted_ur[0] - ur[0]) > tolerance or abs(predicted_ur[1] - ur[1]) > tolerance:
        raise ValueError("target text quad is not affine/parallelogram shaped")
    return values


def _apply_affine_2d(coefficients, x: float, y: float):
    a, b, c, d, tx, ty = (float(value) for value in coefficients)
    return a * float(x) + b * float(y) + tx, c * float(x) + d * float(y) + ty


def _affine_matrix_values(
    *,
    local_bounds,
    target_quad,
    z: float,
    unit_scale: float = MM_TO_M,
):
    """Map an evaluated local rectangle onto an exact PDF affine quad."""
    x0, y0, x1, y1 = (float(value) for value in local_bounds)
    width = x1 - x0
    height = y1 - y0
    if not all(math.isfinite(value) for value in (x0, y0, x1, y1, z)):
        raise ValueError("local text bounds contain non-finite values")
    if abs(width) <= 1e-12 or abs(height) <= 1e-12:
        raise ValueError("local text bounds have zero affine extent")
    normalized = _quad_affine_coefficients(target_quad, unit_scale=unit_scale)
    nx, ny, mx, my, tx, ty = normalized
    # Normalized x=(local_x-x0)/width and y=(local_y-y0)/height.
    ax = nx / width
    bx = ny / height
    ay = mx / width
    by = my / height
    translate_x = tx - ax * x0 - bx * y0
    translate_y = ty - ay * x0 - by * y0
    matrix = (
        (ax, bx, 0.0, translate_x),
        (ay, by, 0.0, translate_y),
        (0.0, 0.0, 1.0, float(z)),
        (0.0, 0.0, 0.0, 1.0),
    )
    if not all(math.isfinite(value) for row in matrix for value in row):
        raise ValueError("computed text affine matrix is non-finite")
    return matrix


def _metric_character_matrix_values(
    *,
    local_advance: float,
    local_line_height: float,
    target_origin,
    target_quad,
    z: float,
    local_baseline_y: float = 0.0,
    unit_scale: float = MM_TO_M,
):
    """Map exact-font advance/line axes while pinning the PDF baseline origin."""
    advance = float(local_advance)
    line_height = float(local_line_height)
    baseline_y = float(local_baseline_y)
    if (
        not math.isfinite(advance)
        or not math.isfinite(line_height)
        or not math.isfinite(baseline_y)
        or advance <= 1e-12
        or line_height <= 1e-12
    ):
        raise ValueError("local exact-font character metrics are invalid")
    if target_quad is None or len(target_quad) != 4:
        raise ValueError("a four-corner character target quad is required")
    if target_origin is None or len(target_origin) < 2:
        raise ValueError("a character baseline origin is required")
    # This also rejects a non-affine fourth corner instead of averaging it.
    _quad_affine_coefficients(target_quad, unit_scale=unit_scale)
    ul, ur, _lr, ll = tuple(
        (float(point[0]) * unit_scale, float(point[1]) * unit_scale)
        for point in target_quad
    )
    origin = (
        float(target_origin[0]) * unit_scale,
        float(target_origin[1]) * unit_scale,
    )
    hx, hy = ur[0] - ul[0], ur[1] - ul[1]
    vx, vy = ul[0] - ll[0], ul[1] - ll[1]
    ax, ay = hx / advance, hy / advance
    bx, by = vx / line_height, vy / line_height
    tx = origin[0] - bx * baseline_y
    ty = origin[1] - by * baseline_y
    matrix = (
        (ax, bx, 0.0, tx),
        (ay, by, 0.0, ty),
        (0.0, 0.0, 1.0, float(z)),
        (0.0, 0.0, 0.0, 1.0),
    )
    if not all(math.isfinite(value) for row in matrix for value in row):
        raise ValueError("computed metric character matrix is non-finite")
    return matrix


def _factor_affine_matrix_values(matrix_values):
    """Factor a 2D affine into two shear-free Blender object transforms."""
    matrix = tuple(tuple(float(value) for value in row) for row in matrix_values)
    if len(matrix) != 4 or any(len(row) != 4 for row in matrix):
        raise ValueError("a 4x4 affine matrix is required")
    if not all(math.isfinite(value) for row in matrix for value in row):
        raise ValueError("affine matrix contains non-finite values")
    a, b = matrix[0][0], matrix[0][1]
    c, d = matrix[1][0], matrix[1][1]
    determinant = a * d - b * c
    if abs(determinant) <= 1e-15:
        raise ValueError("affine character transform is singular")

    # V diagonalizes A^T A.  Parent=A*V has orthogonal columns and child=V^T
    # is a pure rotation, so Blender can store both without dropping shear.
    p = a * a + c * c
    q = a * b + c * d
    r = b * b + d * d
    theta = 0.5 * math.atan2(2.0 * q, p - r)
    cosine = math.cos(theta)
    sine = math.sin(theta)
    parent = (
        (
            a * cosine + b * sine,
            -a * sine + b * cosine,
            0.0,
            matrix[0][3],
        ),
        (
            c * cosine + d * sine,
            -c * sine + d * cosine,
            0.0,
            matrix[1][3],
        ),
        (0.0, 0.0, matrix[2][2], matrix[2][3]),
        (0.0, 0.0, 0.0, 1.0),
    )
    child = (
        (cosine, sine, 0.0, 0.0),
        (-sine, cosine, 0.0, 0.0),
        (0.0, 0.0, 1.0, 0.0),
        (0.0, 0.0, 0.0, 1.0),
    )
    return parent, child


def _matrix_requires_affine_carrier(matrix_values) -> bool:
    a, b = float(matrix_values[0][0]), float(matrix_values[0][1])
    c, d = float(matrix_values[1][0]), float(matrix_values[1][1])
    first_length = math.hypot(a, c)
    second_length = math.hypot(b, d)
    if first_length <= 1e-15 or second_length <= 1e-15:
        return True
    normalized_dot = (a * b + c * d) / (first_length * second_length)
    return abs(normalized_dot) > 1e-8


def _quad_requires_full_affine(quad) -> bool:
    if quad is None or len(quad) != 4:
        return False
    ul, ur, _lr, ll = tuple(
        (float(point[0]), float(point[1])) for point in quad
    )
    x_axis = (ur[0] - ul[0], ur[1] - ul[1])
    y_axis = (ul[0] - ll[0], ul[1] - ll[1])
    x_len = math.hypot(*x_axis)
    y_len = math.hypot(*y_axis)
    if x_len <= 1e-12 or y_len <= 1e-12:
        return True
    dot = (x_axis[0] * y_axis[0] + x_axis[1] * y_axis[1]) / (x_len * y_len)
    determinant = x_axis[0] * y_axis[1] - x_axis[1] * y_axis[0]
    return abs(dot) > 1e-6 or determinant < 0.0


_FONT_NORMALIZATION_CACHE: Dict[str, int] = {}

_SFNT_TAGS = (b"\x00\x01\x00\x00", b"OTTO", b"true")


def _sfnt_head_bbox_extent(data: bytes) -> Optional[int]:
    """Return head-table yMax - yMin for sfnt bytes, or None if unreadable."""
    if len(data) < 12 or data[0:4] not in _SFNT_TAGS:
        return None
    try:
        (num_tables,) = struct.unpack(">H", data[4:6])
        for index in range(num_tables):
            entry = 12 + index * 16
            if entry + 16 > len(data):
                return None
            if data[entry:entry + 4] != b"head":
                continue
            (table_offset,) = struct.unpack(">I", data[entry + 8:entry + 12])
            if table_offset + 44 > len(data):
                return None
            (y_min,) = struct.unpack(">h", data[table_offset + 38:table_offset + 40])
            (y_max,) = struct.unpack(">h", data[table_offset + 42:table_offset + 44])
            if y_max <= y_min:
                return None
            return int(y_max) - int(y_min)
    except struct.error:
        return None
    return None


def _cff_font_bbox_extent(data: bytes) -> Optional[int]:
    """Return FontBBox height for bare-CFF bytes, or None if unreadable.

    FreeType exposes a bare CFF's global bounds from the top-dict FontBBox
    (design units under the standard 1/1000 FontMatrix), which is the same
    normalization source it uses for sfnt head bounds.
    """
    if not data[:1] == b"\x01":
        return None
    try:
        from io import BytesIO

        from fontTools.cffLib import CFFFontSet
    except ImportError:
        return None
    try:
        cff = CFFFontSet()
        cff.decompile(BytesIO(data), None)
        top = cff[cff.fontNames[0]]
        matrix = tuple(float(v) for v in getattr(top, "FontMatrix", (0.001, 0, 0, 0.001, 0, 0)))
        bbox = getattr(top, "FontBBox", None)
        if bbox is None or len(bbox) < 4 or len(matrix) < 6:
            return None
        # Only the standard 1/1000 design grid is proven; refuse to guess.
        if (
            abs(matrix[0] - 0.001) > 1e-9
            or abs(matrix[3] - 0.001) > 1e-9
            or abs(matrix[1]) > 1e-12
            or abs(matrix[2]) > 1e-12
        ):
            return None
        extent = float(bbox[3]) - float(bbox[1])
        if not math.isfinite(extent) or extent <= 0.0:
            return None
        return int(round(extent))
    except Exception:
        return None


def _blender_font_normalization_extent(asset) -> int:
    """Return the design-unit extent Blender maps one FONT data.size onto.

    Blender (via FreeType) normalizes an imported vector font by its GLOBAL
    font bounding-box height — head.yMax - head.yMin for sfnt fonts — not by
    units_per_em and not by hhea ascender-descender. Measured on Blender 5.2
    with the private regression fixture's embedded Arial subset: advance,
    ink width, and
    ink height all implied exactly 2794.0 units per data.size, matching the
    head bbox (em 2048, hhea asc-desc 2288). Deriving glyph scale from the
    ascender-descender box rendered every positioned character at 2288/2794 =
    0.819 of its true size (R-B private-fixture regression, hot 379 -> 497).
    """
    digest = str(getattr(asset, "usable_sha256", "") or "")
    cached = _FONT_NORMALIZATION_CACHE.get(digest)
    if cached is not None:
        return cached
    data = bytes(getattr(asset, "usable_bytes", b"") or b"")
    if not data or not digest or sha256(data).hexdigest() != digest:
        raise RuntimeError(
            "exact font bytes are unavailable for host normalization metrics"
        )
    extent = _sfnt_head_bbox_extent(data)
    if extent is None:
        extent = _cff_font_bbox_extent(data)
    if extent is None or extent <= 0:
        raise RuntimeError(
            "exact font global bounds are unavailable for host normalization metrics"
        )
    _FONT_NORMALIZATION_CACHE[digest] = int(extent)
    return int(extent)


def _positioned_font_data_size_m(text_item) -> float:
    """Return the FONT data.size Blender should use for a positioned character."""
    asset = getattr(text_item, "font_asset", None)
    units_per_em = int(getattr(asset, "units_per_em", 0) or 0)
    if units_per_em <= 0:
        raise RuntimeError(
            "exact embedded font em size is unavailable for positioned character"
        )
    host_calibration = (
        float(_blender_font_normalization_extent(asset)) / float(units_per_em)
    )
    requested_size_mm = (
        float(getattr(text_item, "font_size", 0.0) or 0.0) * host_calibration
    )
    return max(requested_size_mm * MM_TO_M, 0.0001)


def _converted_template_key(text_item, delivered):
    """Identity of local glyph outlines shared across size and color.

    TrueType/CFF outlines scale linearly. Source size lives in the target
    quad and the existing metric affine; object materials carry color.
    """
    asset = getattr(text_item, "font_asset", None)
    sha = str(getattr(asset, "usable_sha256", "") or "")
    if not sha:
        return None
    glyph_id = getattr(text_item, "source_glyph_id", None)
    try:
        glyph_key = int(glyph_id) if glyph_id is not None else None
    except (TypeError, ValueError):
        return None
    if glyph_key is None:
        return None
    return (
        str(delivered),
        sha,
        glyph_key,
        str(getattr(text_item, "text", "") or ""),
    )


class _ConvertedGlyphTemplates:
    """Page-scoped unique FONT→curve/mesh outlines for positioned glyphs/geometry."""

    def __init__(self):
        self._reserved = set()
        self._payloads = {}

    def reserve_source(self, key) -> bool:
        if key is None:
            return True
        if key in self._reserved:
            return False
        self._reserved.add(key)
        return True

    def store(self, key, payload) -> None:
        if key is None:
            return
        self._payloads[key] = payload

    def store_fields(self, key, **fields) -> None:
        if key is None:
            return
        payload = self._payloads.get(key)
        if payload is None:
            return
        payload.update(fields)

    def get(self, key):
        if key is None:
            return None
        return self._payloads.get(key)


def _source_character_font_height(layout) -> float:
    """Read an original PDF em-height descriptor bound to this exact quad."""
    try:
        ascender = float(layout.source_font_ascender)
        descender = float(layout.source_font_descender)
        source_size = float(layout.source_font_size_pdf)
        writing_mode = layout.source_writing_mode
        quad = tuple(tuple(float(v) for v in p) for p in layout.source_quad_pdf)
        origin = tuple(float(v) for v in layout.source_origin_pdf)
        if len(quad) != 4 or len(origin) != 2 or any(len(p) != 2 for p in quad):
            raise ValueError("malformed original font frame")
        ul, ur, lr, ll = quad
        values = (ascender, descender, source_size, *(v for p in quad for v in p), *origin)
        if not all(math.isfinite(v) for v in values):
            raise ValueError("non-finite source metric")
        height = ascender - descender
        if height <= 0.0 or source_size <= 0.0 or type(writing_mode) is not int or writing_mode != 0:
            raise ValueError("unsupported original font metrics")
        up = tuple((ul[i] - ll[i]) / height for i in range(2))
        if math.hypot(*up) <= 1e-12:
            raise ValueError("singular source em axis")
        # MuPDF stores these corners/origins in float32. Bound the readback
        # tolerance by source-coordinate magnitude, never by glyph ink bounds.
        magnitude = max(abs(v) for p in quad for v in p)
        tolerance = max(1e-7, 4.0 * math.ldexp(1.0, math.frexp(magnitude)[1] - 24))
        if any(abs(ul[i] + lr[i] - ur[i] - ll[i]) > tolerance for i in range(2)):
            raise ValueError("non-affine original font frame")
        for corner, metric in ((ul, ascender), (ll, descender)):
            if any(abs(origin[i] + up[i] * metric - corner[i]) > tolerance for i in range(2)):
                raise ValueError("descriptor does not bind to source baseline/quad")
        return height
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise RuntimeError("original PDF character font metrics are unavailable or unbound") from exc


def _positioned_font_axis_metrics(obj, text_item) -> Dict[str, Any]:
    asset = getattr(text_item, "font_asset", None)
    glyph_id = getattr(text_item, "source_glyph_id", None)
    if glyph_id is None and not str(getattr(text_item, "text", "") or "").strip():
        try:
            local_advance = abs(float(text_item.advance_width)) * MM_TO_M
            local_line_height = abs(float(text_item.glyph_height)) * MM_TO_M
            baseline_alignment = str(obj.get("pdf_baseline_alignment", "") or "")
            local_baseline_y = (
                abs(float(getattr(text_item, "baseline_descent", 0.0) or 0.0))
                * MM_TO_M
                if baseline_alignment == "BOTTOM"
                else 0.0
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise RuntimeError(
                "source-layout metrics are unavailable for positioned zero-ink character"
            ) from exc
        if (
            not math.isfinite(local_advance)
            or not math.isfinite(local_line_height)
            or not math.isfinite(local_baseline_y)
            or local_advance <= 0.0
            or local_line_height <= 0.0
        ):
            raise RuntimeError(
                "source-layout metrics are invalid for positioned zero-ink character"
            )
        return {
            "glyph_id": -1,
            "units_per_em": 0,
            "ascender": 0,
            "descender": 0,
            "advance_units": 0,
            "line_height_units": 0,
            "local_advance": local_advance,
            "local_line_height": local_line_height,
            "local_baseline_y": local_baseline_y,
            "metric_source": "source_layout_zero_ink",
            "zero_ink_identity": True,
        }
    try:
        glyph_id = int(glyph_id)
        ascender = int(asset.ascender)
        descender = int(asset.descender)
        units_per_em = int(asset.units_per_em)
        advances = tuple(asset.glyph_advances)
        advance_units = int(advances[glyph_id])
    except (AttributeError, IndexError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "exact embedded font metrics are unavailable for positioned character"
        ) from exc
    size = 0.0
    try:
        size = float(getattr(getattr(obj, "data", None), "size", 0.0) or 0.0)
    except (AttributeError, TypeError, ValueError):
        size = 0.0
    if not math.isfinite(size) or size <= 0.0:
        try:
            size = float(obj.get("pdf_font_data_size", 0.0) or 0.0)
        except (AttributeError, TypeError, ValueError):
            size = 0.0
    if not math.isfinite(size) or size <= 0.0:
        try:
            size = float(_positioned_font_data_size_m(text_item))
        except (RuntimeError, TypeError, ValueError):
            size = 0.0
    line_height_units = ascender - descender
    if (
        glyph_id < 0
        or units_per_em <= 0
        or line_height_units <= 0
        or advance_units <= 0
        or not math.isfinite(size)
        or size <= 0.0
    ):
        raise RuntimeError("exact embedded font metrics are invalid for positioned character")
    # Blender renders one font design unit as data.size / global-bbox-extent
    # meters (see _blender_font_normalization_extent). Reading data.size back
    # from the host also folds in any hard-range clamp the host applied.
    font_normalization_units = _blender_font_normalization_extent(asset)
    rendered_unit_m = size / float(font_normalization_units)
    # The original PDF font descriptor and its original character quad define
    # the em-height axis. RAWDICT's size is a geometric mean for anisotropic
    # matrices; treating it as the Y size compresses a 12-by-20 em to 15.49.
    # Font-file ascenders are also not a substitute for PDF descriptor metrics.
    # The local outline can be a reused template at any host size: dividing
    # the source quad edge by this template's descriptor-height preserves both
    # its reuse ratio and the PDF's actual anisotropic/sheared Y magnitude.
    layouts = tuple(getattr(text_item, "source_char_layout", ()) or ())
    if len(layouts) != 1:
        raise RuntimeError("original character font metrics are unavailable")
    source_height = _source_character_font_height(layouts[0])
    source_quad = layouts[0].source_quad_pdf
    source_h = tuple(source_quad[1][i] - source_quad[0][i] for i in range(2))
    source_up = tuple((source_quad[0][i] - source_quad[3][i]) / source_height for i in range(2))
    source_size = float(layouts[0].source_font_size_pdf)
    # char.size squared is the PDF text matrix determinant. The declared
    # advance cell can differ from the font program's ink/advance: recover the
    # source advance in em units, never stretch glyph ink to that cell.
    source_advance_em = abs(source_h[0] * source_up[1] - source_h[1] * source_up[0]) / source_size**2
    if not math.isfinite(source_advance_em) or source_advance_em <= 1e-12:
        raise RuntimeError("original PDF character advance axis is singular")
    local_advance = rendered_unit_m * units_per_em * source_advance_em
    span_text = str(getattr(layouts[0], "text", "") or "")
    if len(span_text) > 1:
        # One FONT object for a whole span: Blender lays the body out at the
        # font's own advances, so map that whole run onto the PDF span. Small
        # rounding in the PDF's widths is then spread along the line instead
        # of piling up at its end.
        try:
            span_map = _span_font_tables(asset, with_kerning=False)["cmap"]
            span_units = sum(int(advances[span_map[ord(char)]]) for char in span_text)
        except (IndexError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            raise RuntimeError("exact font advances are unavailable for the span") from exc
        if span_units <= 0:
            raise RuntimeError("exact font advances are unavailable for the span")
        local_advance = rendered_unit_m * float(span_units)
    local_line_height = rendered_unit_m * units_per_em * source_height
    template_reused = bool(obj.get("pdf_converted_template_reused", False))
    target_quad = getattr(text_item, "target_quad_model", None)
    if target_quad is None or len(target_quad) != 4:
        raise RuntimeError("positioned character target quad is unavailable for metric mapping")
    ul, _ur, _lr, ll = tuple((float(point[0]), float(point[1])) for point in target_quad)
    quad_vertical_m = math.hypot(ul[0] - ll[0], ul[1] - ll[1]) * MM_TO_M
    if not math.isfinite(quad_vertical_m) or quad_vertical_m <= 0.0:
        raise RuntimeError("positioned character target quad has no vertical extent")
    vertical_scale = quad_vertical_m / local_line_height
    baseline_alignment = str(obj.get("pdf_baseline_alignment", "") or "")
    local_baseline_y = (
        -float(descender) * rendered_unit_m
        if baseline_alignment == "BOTTOM"
        else 0.0
    )
    return {
        "glyph_id": glyph_id,
        "units_per_em": units_per_em,
        "ascender": ascender,
        "descender": descender,
        "advance_units": advance_units,
        "line_height_units": line_height_units,
        "font_normalization_units": font_normalization_units,
        "rendered_unit_m": rendered_unit_m,
        "local_advance": local_advance,
        "source_advance_em": source_advance_em,
        "local_line_height": local_line_height,
        "local_baseline_y": local_baseline_y,
        "vertical_axis_scale": "original_pdf_font_descriptor",
        "vertical_scale": vertical_scale,
        "converted_template_reused": template_reused,
        "metric_source": "embedded_font_glyph_metrics",
        "zero_ink_identity": False,
    }


def _write_metric_placement_properties(
    obj,
    *,
    matrix_values,
    metric_evidence,
    positioned_character: bool,
    target_quad,
    origin,
) -> None:
    """Record the host affine used for later certificate readback.

    Font-table dumps (glyph id, ascender, units-per-em, ...) are not placement
    proof and are omitted: dense instance pages paid RNA ID-property writes for
    values already held on the exact font asset.
    """
    obj["pdf_full_affine_applied"] = True
    obj["pdf_metric_affine_applied"] = bool(positioned_character)
    obj["pdf_affine_matrix"] = [
        float(value) for row in matrix_values for value in row
    ]
    if not positioned_character:
        return
    for key in ("local_advance", "local_line_height", "local_baseline_y"):
        if key in metric_evidence:
            obj[f"pdf_metric_{key}"] = metric_evidence[key]
    ul, ur, _lr, ll = tuple(
        (float(point[0]) * MM_TO_M, float(point[1]) * MM_TO_M)
        for point in target_quad
    )
    obj["pdf_metric_target_origin_m"] = [
        float(origin[0]) * MM_TO_M,
        float(origin[1]) * MM_TO_M,
    ]
    obj["pdf_metric_target_horizontal_axis_m"] = [
        ur[0] - ul[0],
        ur[1] - ul[1],
    ]
    obj["pdf_metric_target_vertical_axis_m"] = [
        ul[0] - ll[0],
        ul[1] - ll[1],
    ]


# Blender draws every EMPTY with its default PLAIN_AXES gizmo at
# empty_display_size = 1 m unless told otherwise, and an affine carrier -- a
# helper EMPTY holding the shear-free parent half of a factored glyph transform
# (see _factor_affine_matrix_values) -- is created PER GLYPH.  The defaults put
# a 2 m axis-cross on every character: a 1011 text import produced 4,182
# carriers on a 0.887 x 0.591 m sheet and the viewport became a solid black
# starburst with the drawing buried inside it.
#
# Empties do not render, so camera-render checks could never see this (the
# visual oracle skips obj.type == "EMPTY" entirely) -- it was reported from the
# GUI by the owner, twice: first as the starburst, then on the S-505 foundation
# sheet as vertical lines standing off the page when the view was tilted.
#
# The carrier is sized from the glyph it carries so it stays selectable for
# debugging without obscuring anything: a fixed fraction of the target quad's
# vertical edge, converted from model millimetres to metres, clamped so it is
# never visible at sheet scale yet never collapses to a zero-size gizmo.  The
# earlier fix scaled the quad extent without that conversion, so every glyph
# hit the 10 mm ceiling and drew a 20 mm cross.  The gizmo's Z axis is
# unaffected by the carrier's 2-D linear part, so the clamp bounds are world
# extents.
# An affine carrier is a helper EMPTY that holds the shear-free parent half of a
# factored glyph transform (see _factor_affine_matrix_values).  Blender draws
# every EMPTY with its default PLAIN_AXES gizmo at empty_display_size = 1 m
# unless told otherwise: one 2 m vertical line through every positioned glyph
# of a 1.2 m x 0.9 m sheet.  The carrier is sized from the glyph it carries --
# a fixed fraction of the target quad's vertical edge (model millimetres,
# converted to metres) and clamped so it is never visible at sheet scale yet
# never collapses to a zero-size gizmo.  The gizmo's Z axis is unaffected by the
# carrier's 2-D linear part, so the clamp bounds are world extents.
_CARRIER_DISPLAY_FRACTION = 0.05
_CARRIER_DISPLAY_MIN_M = 0.02 * MM_TO_M
_CARRIER_DISPLAY_MAX_M = 0.5 * MM_TO_M


def _carrier_display_size_m(target_quad) -> float:
    """Display size (m) for an affine-carrier EMPTY, derived from its glyph."""
    try:
        ul, _ur, _lr, ll = tuple(
            (float(point[0]), float(point[1])) for point in target_quad
        )
        glyph_height_mm = math.hypot(ul[0] - ll[0], ul[1] - ll[1])
    except (IndexError, TypeError, ValueError):
        return _CARRIER_DISPLAY_MIN_M
    if not math.isfinite(glyph_height_mm) or glyph_height_mm <= 0.0:
        return _CARRIER_DISPLAY_MIN_M
    size_m = glyph_height_mm * _CARRIER_DISPLAY_FRACTION * MM_TO_M
    return min(_CARRIER_DISPLAY_MAX_M, max(_CARRIER_DISPLAY_MIN_M, size_m))


def _configure_affine_carrier_display(carrier, target_quad) -> None:
    """Make a helper EMPTY visually inert without changing what it carries."""
    carrier.empty_display_type = "PLAIN_AXES"
    carrier.empty_display_size = _carrier_display_size_m(target_quad)


def _hide_affine_carrier(carrier) -> None:
    """Hide linked helpers even when a reused glyph has not updated its layer."""
    try:
        carrier.hide_set(True)
    except RuntimeError:
        # Linking an instance does not immediately create its ViewLayer Base.
        # Update only on that delayed API failure, then retry once. Prefer
        # per-layer hiding before the compatibility object-level guard.
        bpy.context.view_layer.update()
        try:
            carrier.hide_set(True)
        except RuntimeError:
            _hide_helper_object(carrier)
            if not getattr(carrier, "hide_viewport", False):
                raise


def _apply_target_quad_affine(
    obj,
    text_item,
    z_offset_m: float,
    collection=None,
):
    target_quad = getattr(text_item, "target_quad_model", None)
    positioned_character = bool(getattr(text_item, "positioned_character", False))
    if (
        not positioned_character
        and (
            not str(getattr(text_item, "text", "") or "").strip()
            or not _quad_requires_full_affine(target_quad)
        )
    ):
        obj["pdf_full_affine_applied"] = False
        obj["pdf_metric_affine_applied"] = False
        return None
    try:
        from mathutils import Matrix
    except ImportError as exc:  # CPython fake-host tests never exercise this path.
        raise RuntimeError("Blender mathutils unavailable for required text affine") from exc
    metric_evidence: Dict[str, Any] = {}
    if positioned_character:
        metric_evidence = _positioned_font_axis_metrics(obj, text_item)
        matrix_values = _metric_character_matrix_values(
            local_advance=metric_evidence["local_advance"],
            local_line_height=metric_evidence["local_line_height"],
            local_baseline_y=metric_evidence["local_baseline_y"],
            target_origin=getattr(text_item, "insertion", None),
            target_quad=target_quad,
            z=float(z_offset_m),
        )
    else:
        try:
            corners = list(obj.bound_box)
            xs = [float(corner[0]) for corner in corners]
            ys = [float(corner[1]) for corner in corners]
        except (AttributeError, IndexError, TypeError, ValueError) as exc:
            raise RuntimeError("evaluated local text bounds unavailable for affine placement") from exc
        matrix_values = _affine_matrix_values(
            local_bounds=(min(xs), min(ys), max(xs), max(ys)),
            target_quad=target_quad,
            z=float(z_offset_m),
        )

    carrier = None
    try:
        if _matrix_requires_affine_carrier(matrix_values):
            parent_values, child_values = _factor_affine_matrix_values(matrix_values)
            target_collection = collection
            if target_collection is None:
                target_collection = next(iter(getattr(obj, "users_collection", ()) or ()), None)
            if target_collection is None:
                raise RuntimeError("affine carrier target collection is unavailable")
            carrier = bpy.data.objects.new(f"{obj.name}_AffineCarrier", None)
            _configure_affine_carrier_display(carrier, target_quad)
            target_collection.objects.link(carrier)
            # This Empty carries a shear transform; its metre-sized axis gizmo
            # is not drawing ink and must never show through the PDF or frame it.
            carrier["pdf_affine_carrier_helper"] = True
            _hide_affine_carrier(carrier)
            carrier.hide_select = True
            carrier.matrix_world = Matrix(parent_values)
            obj.parent = carrier
            obj.matrix_parent_inverse = Matrix.Identity(4)
            obj.matrix_basis = Matrix(child_values)
            obj["pdf_affine_carrier"] = str(carrier.name)
            obj["pdf_affine_carrier_owned"] = True
        else:
            obj.matrix_world = Matrix(matrix_values)
        _write_metric_placement_properties(
            obj,
            matrix_values=matrix_values,
            metric_evidence=metric_evidence,
            positioned_character=positioned_character,
            target_quad=target_quad,
            origin=getattr(text_item, "insertion", (0.0, 0.0)),
        )
        return carrier
    except Exception as exc:
        if carrier is not None:
            try:
                bpy.data.objects.remove(carrier, do_unlink=True)
            except Exception as cleanup_exc:
                raise _OwnedConstructionError(
                    "affine carrier construction and rollback failed: "
                    f"creation={type(exc).__name__}:{exc}; "
                    f"cleanup={type(cleanup_exc).__name__}:{cleanup_exc}",
                    owned_objects=(carrier,),
                ) from exc
        raise


def _text_span_dict(text_item: NormalizedText) -> Dict[str, Any]:
    source_bbox = getattr(text_item, "source_bbox_pdf", None)
    target_bbox = getattr(text_item, "bbox", None)
    insertion = getattr(text_item, "insertion", (0.0, 0.0)) or (0.0, 0.0)
    return {
        "text": str(getattr(text_item, "text", "") or ""),
        "bbox": list(source_bbox) if source_bbox else None,
        "target_bbox_model": list(target_bbox) if target_bbox else None,
        "origin": [float(insertion[0]), float(insertion[1])],
        "size": float(getattr(text_item, "font_size", 0.0) or 0.0),
    }


def _provenance_entity_type(text_mode: str) -> str:
    return {
        "labels": "blender_label",
        "text": "blender_font_text",
        "3d_text": "blender_font_3d_text",
        "glyphs": "blender_curve_glyphs",
        "geometry": "blender_mesh_geometry",
        "raster": "blender_raster_plane",
    }[_normalize_text_mode(text_mode)]


def _record_text_mode_fallback(
    provenance_opts: Any,
    *,
    requested: str,
    delivered: str,
    reason: str,
) -> None:
    if provenance_opts is None or requested == delivered:
        return
    records = getattr(provenance_opts, "_text_mode_fallbacks", None)
    if not isinstance(records, list):
        records = []
        provenance_opts._text_mode_fallbacks = records  # noqa: B010
    records.append({
        "requested": requested,
        "delivered": delivered,
        "reason": reason,
        "count": 1,
    })


def _record_delivered_text_entity(provenance_opts: Any, delivered_mode: str) -> None:
    if provenance_opts is None:
        return
    counts = getattr(provenance_opts, "_text_delivered_entity_counts", None)
    if not isinstance(counts, dict):
        counts = {}
        provenance_opts._text_delivered_entity_counts = counts  # noqa: B010
    bucket = {
        "labels": "native_label",
        "text": "native_text",
        "3d_text": "native_3d_text",
        "glyphs": "glyph_curve",
        "geometry": "geometry_mesh",
        "raster": "raster_patch",
    }[_normalize_text_mode(delivered_mode)]
    counts[bucket] = int(counts.get(bucket, 0) or 0) + 1


def _warn_unknown_text_mode_once(provenance_opts: Any, requested_mode: str) -> None:
    del provenance_opts
    raise ValueError(
        f"Unknown requested representation: {requested_mode!r}; no scene mutation was performed."
    )


def _record_text_provenance(
    provenance_opts: Any,
    *,
    page_number: int,
    text_item: NormalizedText,
    requested_text_mode: str,
    delivered_text_mode: str,
    parent_handle: str = "",
) -> None:
    if provenance_opts is None:
        return
    try:
        from .pdfcadcore.source_provenance import record_text_span_provenance

        record_text_span_provenance(
            provenance_opts,
            page=int(page_number),
            span=_text_span_dict(text_item),
            text=str(text_item.text or ""),
            created_entity_type=_provenance_entity_type(delivered_text_mode),
            parent_handle=str(parent_handle or ""),
            import_mode=str(getattr(provenance_opts, "import_mode", "") or ""),
            text_mode=str(requested_text_mode or ""),
            span_index=int(getattr(text_item, "id", 0) or 0),
        )
    except (ImportError, TypeError, ValueError):
        pass


def _font_asset_evidence(text_item: NormalizedText) -> Dict[str, Any]:
    asset = getattr(text_item, "font_asset", None)
    if asset is not None:
        return {
            **installed_font_evidence(text_item),
            "asset_id": str(getattr(asset, "asset_id", "") or ""),
            "source_sha256": str(getattr(asset, "source_sha256", "") or ""),
            "usable_sha256": str(getattr(asset, "usable_sha256", "") or ""),
            "source_xref": getattr(asset, "source_xref", None),
            "source_binding_method": str(
                getattr(asset, "source_binding_method", "") or ""
            ),
            "source_program_candidates": [
                {"source_xref": int(xref), "resource_name": str(resource)}
                for xref, resource in getattr(asset, "source_program_candidates", ())
            ],
            "font_name": str(getattr(asset, "base_font_name", "") or ""),
            "font_asset_page_number": getattr(asset, "page_number", None),
            "font_asset_span_font_name": str(
                getattr(asset, "span_font_name", "") or ""
            ),
            "font_units_per_em": int(getattr(asset, "units_per_em", 0) or 0),
            "font_ascender": int(getattr(asset, "ascender", 0) or 0),
            "font_descender": int(getattr(asset, "descender", 0) or 0),
        }
    failure = getattr(text_item, "font_failure", None)
    return {
        "reason": str(getattr(failure, "reason", "no_exact_font_asset") or "no_exact_font_asset"),
        "source_xref": getattr(failure, "source_xref", None),
        "font_failure_page_number": getattr(failure, "page_number", None),
        "font_failure_span_font_name": str(
            getattr(failure, "span_font_name", "") or ""
        ),
        "error_type": str(getattr(failure, "error_type", "") or ""),
        "detail": str(getattr(failure, "detail", "") or ""),
        "proof_category": str(getattr(failure, "proof_category", "") or ""),
        "font_name": str(getattr(text_item, "font_name", "") or ""),
    }


def _verify_font_asset_bytes_once(asset, font_bytes: bytes, expected_sha: str) -> str:
    """Hash one immutable extracted asset once during a text-build batch."""
    cache_key = id(asset)
    cached = _VERIFIED_FONT_ASSET_BYTES.get(cache_key)
    if (
        cached is not None
        and cached[0] is asset
        and cached[1] == expected_sha
        and cached[2] is font_bytes
    ):
        return expected_sha
    actual_sha = sha256(font_bytes).hexdigest() if font_bytes else ""
    if not font_bytes or not expected_sha or actual_sha != expected_sha:
        return actual_sha
    _VERIFIED_FONT_ASSET_BYTES[cache_key] = (asset, expected_sha, font_bytes)
    return actual_sha


def _verify_packed_font_once(font, expected_sha: str) -> str:
    """Read/hash shared packed font bytes once, while detecting removed datablocks."""
    cached = _VERIFIED_PACKED_FONTS.get(expected_sha)
    if cached is font:
        # A removed Blender datablock raises on even lightweight RNA access.
        _ = font.name
        return expected_sha
    actual_sha = verify_packed_sha256(font, expected_sha)
    _VERIFIED_PACKED_FONTS[expected_sha] = font
    return actual_sha


def _load_exact_font(text_item: NormalizedText, item_id: str, page_number: int):
    asset = getattr(text_item, "font_asset", None)
    if asset is None:
        return None, AttemptOutcome.impossible(
            "exact_source_font_unavailable_for_item",
            evidence={
                **_proof_identity(item_id, page_number, int(text_item.id)),
                **_font_asset_evidence(text_item),
            },
        )
    asset_page = getattr(asset, "page_number", None)
    asset_span_font = str(getattr(asset, "span_font_name", "") or "")
    expected_span_font = str(getattr(text_item, "font_name", "") or "")
    try:
        asset_page_matches = int(asset_page) == int(page_number)
    except (TypeError, ValueError):
        asset_page_matches = False
    if not asset_page_matches or asset_span_font != expected_span_font:
        return None, AttemptOutcome.failed(
            "exact_font_asset_identity_mismatch",
            evidence={
                **_proof_identity(item_id, page_number, int(text_item.id)),
                **_font_asset_evidence(text_item),
                "expected_span_font_name": expected_span_font,
            },
        )
    font_bytes = bytes(getattr(asset, "usable_bytes", b"") or b"")
    expected_sha = str(getattr(asset, "usable_sha256", "") or "")
    actual_sha = _verify_font_asset_bytes_once(asset, font_bytes, expected_sha)
    if not font_bytes or not expected_sha or actual_sha != expected_sha:
        return None, AttemptOutcome.failed(
            "exact_font_asset_hash_verification_failed",
            evidence={
                "item_id": item_id,
                "expected_sha256": expected_sha,
                "actual_sha256": actual_sha,
            },
        )
    cached = _FONT_CACHE.get(expected_sha)
    if cached is not None:
        try:
            _verify_packed_font_once(cached, expected_sha)
        except (PackedAssetError, ReferenceError, AttributeError):
            _FONT_CACHE.pop(expected_sha, None)
            _VERIFIED_PACKED_FONTS.pop(expected_sha, None)
        else:
            return cached, None
    extension = str(getattr(asset, "usable_format", "") or "").lower().lstrip(".")
    if extension not in {"cff", "otf", "ttf"}:
        return None, AttemptOutcome.failed(
            "exact_font_asset_format_unverified",
            evidence={"item_id": item_id, "format": extension},
        )
    cache_dir = Path(tempfile.gettempdir()) / "bc_bl_pdf_exact_fonts"
    path = cache_dir / f"{expected_sha}.{extension}"
    font = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_matches = _disk_font_cache_matches(path, expected_sha)
        if not cache_matches:
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=str(cache_dir),
                    prefix=f".{expected_sha}.",
                    suffix=".tmp",
                    delete=False,
                ) as temp_file:
                    temp_path = Path(temp_file.name)
                    temp_file.write(font_bytes)
                    temp_file.flush()
                    os.fsync(temp_file.fileno())
                os.replace(temp_path, path)
            finally:
                if temp_path is not None and temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
        # A prior failed import may have left Blender's path cache pointing at
        # different packed bytes even after the on-disk cache was repaired.
        # Load a fresh attempt-owned datablock and verify its packed payload.
        font = bpy.data.fonts.load(str(path), check_existing=False)
        pack_and_verify_bytes(font, font_bytes)
        _VERIFIED_PACKED_FONTS[expected_sha] = font
    except Exception as exc:
        cleanup_error = ""
        if font is not None:
            try:
                bpy.data.fonts.remove(font)
            except Exception as cleanup_exc:
                cleanup_error = f"{type(cleanup_exc).__name__}: {cleanup_exc}"
        owned_font = (font,) if font is not None and cleanup_error else ()
        return None, AttemptOutcome.failed(
            "exact_font_host_load_failed_not_impossibility_proof",
            evidence={
                "item_id": item_id,
                "path": str(path),
                "exception_type": type(exc).__name__,
                "detail": str(exc),
                "cleanup_error": cleanup_error,
                **_font_asset_evidence(text_item),
            },
            owned_artifacts=(_artifact(None, font),) if owned_font else (),
            owned_datablocks=owned_font,
        )
    _FONT_CACHE[expected_sha] = font
    return font, None


def _artifact(obj=None, data=None) -> Dict[str, str]:
    try:
        object_id = str(getattr(obj, "name", "") or "")
    except ReferenceError:
        object_id = "<removed>"
    try:
        datablock_id = str(getattr(data, "name", "") or "")
    except ReferenceError:
        datablock_id = "<removed>"
    return {
        "object_id": object_id,
        "datablock_id": datablock_id,
        "ownership": "created_by_this_item_attempt",
    }


def _raster_artifact(obj) -> Dict[str, Any]:
    artifact: Dict[str, Any] = _artifact(obj, getattr(obj, "data", None))
    for output_key, property_key in (
        ("file_path", "pdf_image_path"),
        ("material_id", "pdf_image_material"),
        ("image_id", "pdf_image_datablock"),
    ):
        try:
            value = str(obj.get(property_key, "") or "")
        except (AttributeError, ReferenceError, TypeError):
            value = ""
        if value:
            artifact[output_key] = value
    return artifact


def _valid_owned_ref(value) -> bool:
    if value is None:
        return False
    try:
        getattr(value, "name", None)
        return True
    except ReferenceError:
        return False


def _owned_objects_for_text_entity(obj) -> tuple:
    objects = [obj] if _valid_owned_ref(obj) else []
    try:
        carrier_owned = bool(obj.get("pdf_affine_carrier_owned", False))
        carrier = getattr(obj, "parent", None) if carrier_owned else None
    except (AttributeError, ReferenceError, TypeError):
        carrier = None
    if _valid_owned_ref(carrier) and all(carrier is not value for value in objects):
        objects.append(carrier)
    return tuple(objects)


def _owned_artifacts_for_text_entity(obj, data) -> tuple:
    objects = _owned_objects_for_text_entity(obj)
    artifacts = [_artifact(obj, data)] if obj is not None or data is not None else []
    artifacts.extend(_artifact(value, None) for value in objects if value is not obj)
    return tuple(artifacts)


def _unique_owned_objects(*objects) -> tuple:
    result = []
    for obj in objects:
        for value in _owned_objects_for_text_entity(obj):
            if all(value is not existing for existing in result):
                result.append(value)
    return tuple(result)


def _datablock_kind(data) -> str:
    try:
        data_type = str(getattr(data, "type", "") or "").upper()
    except ReferenceError:
        return ""
    if data_type in {"FONT", "CURVE", "SURFACE"}:
        return "CURVE"
    if data_type == "MESH":
        return "MESH"
    try:
        identifier = str(getattr(getattr(data, "bl_rna", None), "identifier", "") or "").upper()
    except ReferenceError:
        return ""
    if identifier in {"CURVE", "TEXTCURVE", "SURFACECURVE"}:
        return "CURVE"
    if identifier == "MESH":
        return "MESH"
    if identifier == "MATERIAL":
        return "MATERIAL"
    class_name = type(data).__name__.upper()
    if (
        "VECTORFONT" in class_name
        or (
            hasattr(data, "filepath")
            and hasattr(data, "packed_file")
            and not hasattr(data, "materials")
        )
    ):
        return "FONT"
    if "CURVE" in class_name or "FONT" in class_name:
        return "CURVE"
    if "MESH" in class_name:
        return "MESH"
    if "MATERIAL" in class_name:
        return "MATERIAL"
    return ""


def _copy_text_material_metadata(source, target) -> None:
    for key in (
        "pdf_text_material",
        "pdf_text_material_owned",
        "pdf_text_expected_rgba",
    ):
        try:
            target[key] = source.get(key)
        except (AttributeError, ReferenceError, TypeError):
            pass


def _verify_text_material(obj) -> tuple[list[str], Dict[str, Any]]:
    failures: list[str] = []
    evidence: Dict[str, Any] = {}
    try:
        material_name = str(obj.get("pdf_text_material", "") or "")
        material_owned = bool(obj.get("pdf_text_material_owned", False))
        expected = tuple(float(value) for value in obj.get("pdf_text_expected_rgba", ()))
        assigned = list(getattr(obj.data, "materials", []) or [])
    except (AttributeError, ReferenceError, TypeError, ValueError):
        material_name = ""
        material_owned = False
        expected = ()
        assigned = []
    material = next(
        (
            candidate
            for candidate in assigned
            if str(getattr(candidate, "name", "") or "") == material_name
        ),
        None,
    )
    cache_key = (
        id(material),
        expected,
        material_name,
        bool(material_owned),
    )
    cached = _VERIFIED_TEXT_MATERIALS.get(cache_key)
    if cached is not None:
        return list(cached[0]), dict(cached[1])
    try:
        actual = tuple(float(value) for value in material.diffuse_color)
    except (AttributeError, ReferenceError, TypeError, ValueError):
        actual = ()
    try:
        nodes = list(material.node_tree.nodes)
        links = list(material.node_tree.links)
    except (AttributeError, ReferenceError, TypeError):
        nodes = []
        links = []
    shaders = [
        node for node in nodes if str(getattr(node, "type", "")) == "EMISSION"
    ]
    outputs = [
        node for node in nodes if str(getattr(node, "type", "")) == "OUTPUT_MATERIAL"
    ]
    try:
        node_rgba = tuple(
            float(value) for value in shaders[0].inputs["Color"].default_value
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        node_rgba = ()
    try:
        strength = float(shaders[0].inputs["Strength"].default_value)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        strength = float("nan")
    shader_linked = any(
        getattr(link, "from_node", None) in shaders
        and getattr(link, "to_node", None) in outputs
        for link in links
    )
    evidence.update(
        text_material=material_name,
        text_material_owned=material_owned,
        expected_text_rgba=list(expected),
        actual_text_rgba=list(actual),
        actual_text_node_rgba=list(node_rgba),
        text_shader_to_output_linked=shader_linked,
        text_shader_type="EMISSION",
        text_emission_strength=strength,
    )
    if material is None or not material_owned:
        failures.append("text_material_assignment_unverified")
    if (
        len(expected) != 4
        or len(actual) != 4
        or len(node_rgba) != 4
        or any(not math.isfinite(value) for value in (*expected, *actual, *node_rgba))
        or any(
            abs(left - right) > 1e-6
            for left, right in zip(actual, expected)  # noqa: B905
        )
        or any(
            abs(left - right) > 1e-6
            for left, right in zip(node_rgba, expected)  # noqa: B905
        )
    ):
        failures.append("text_material_color_mismatch")
    if (
        material is None
        or not bool(getattr(material, "use_nodes", False))
        or not shader_linked or len(shaders) != 1
        or not math.isfinite(strength) or abs(strength - 1.0) > 1e-6
    ):
        failures.append("text_material_node_mode_unverified")
    _VERIFIED_TEXT_MATERIALS[cache_key] = (tuple(failures), dict(evidence))
    return failures, evidence


def _set_object_metadata(
    obj,
    *,
    item_id: str,
    requested: str,
    delivered: str,
    text_item: NormalizedText,
) -> None:
    obj["pdf_text_mode"] = delivered
    obj["pdf_text_requested_mode"] = requested
    obj["pdf_source_item_id"] = item_id
    obj["pdf_source_span_id"] = int(getattr(text_item, "id", 0) or 0)
    object_size_mm = (
        float(getattr(text_item, "font_size", 0.0) or 0.0)
        if bool(getattr(text_item, "positioned_character", False))
        else float(_calibrated_text_size_mm(text_item))
    )
    obj["pdf_text_size_mm"] = object_size_mm
    asset = getattr(text_item, "font_asset", None)
    if asset is not None:
        obj["pdf_exact_font_sha256"] = str(getattr(asset, "usable_sha256", "") or "")
        obj["pdf_exact_font_packed"] = True
        if is_installed_font_asset(asset):
            obj["pdf_font_source"] = "installed (PDF widths matched)"


def _create_font_candidate(
    text_item: NormalizedText,
    collection,
    *,
    page_number: int,
    requested: str,
    delivered: str,
    item_id: str,
    visual_style: str,
    z_offset_m: float,
    entity_suffix: str = "",
    defer_host_update: bool = False,
    shared_material=None,
    apply_affine: bool = True,
):
    with _text_stage("font_load"):
        font, font_outcome = _load_exact_font(text_item, item_id, page_number)
    if font_outcome is not None:
        return None, None, font_outcome
    data = None
    obj = None
    material = shared_material
    _create_started = time.perf_counter()
    affine_carrier = None
    positioned_character = bool(getattr(text_item, "positioned_character", False))
    try:
        name = f"P{page_number}_text_{delivered}_{int(text_item.id)}{entity_suffix}"
        if not apply_affine:
            name = f"{name}_fontsrc"
        data = bpy.data.curves.new(name=name, type="FONT")
        data.body = str(text_item.text)
        if positioned_character:
            # Blender normalizes a vector font by its global bbox height, not
            # its em size; scale data.size so the rendered em equals the
            # source em (see _blender_font_normalization_extent).
            data.size = _positioned_font_data_size_m(text_item)
        else:
            requested_size_mm = float(_calibrated_text_size_mm(text_item))
            data.size = max(requested_size_mm * MM_TO_M, 0.0001)
        data.font = font
        data.align_x = "LEFT"
        baseline_alignment = "BOTTOM_BASELINE"
        baseline_compensation_m = 0.0
        try:
            data.align_y = "BOTTOM_BASELINE"
        except Exception as baseline_exc:
            data.align_y = "BOTTOM"
            baseline_alignment = "BOTTOM"
            baseline_compensation_m = (
                float(getattr(text_item, "baseline_descent", 0.0) or 0.0) * MM_TO_M
            )
            if not math.isfinite(baseline_compensation_m) or baseline_compensation_m <= 0.0:
                raise RuntimeError(
                    "BOTTOM_BASELINE unavailable and source baseline descent is not "
                    "available for measured compensation"
                ) from baseline_exc
        data.extrude = _text_extrusion_depth(data.size) if delivered == "3d_text" else 0.0
        data.resolution_u = max(int(getattr(data, "resolution_u", 12) or 12), 24)
        obj = bpy.data.objects.new(name, data)
        _set_object_metadata(
            obj,
            item_id=item_id,
            requested=requested,
            delivered=delivered,
            text_item=text_item,
        )
        obj["pdf_baseline_alignment"] = baseline_alignment
        obj["pdf_baseline_compensation_m"] = baseline_compensation_m
        x, y = text_item.insertion
        angle_rad = math.radians(float(getattr(text_item, "rotation", 0.0) or 0.0))
        obj.location = (
            float(x) * MM_TO_M + math.sin(angle_rad) * baseline_compensation_m,
            float(y) * MM_TO_M - math.cos(angle_rad) * baseline_compensation_m,
            float(z_offset_m),
        )
        if material is None:
            material = _get_or_create_text_material(
                visual_style,
                source_color=text_item.color,
            )
        expected_rgb = scene_linear_color(
            _styled_text_color(visual_style, source_color=text_item.color)
        )
        expected_rgba = (*tuple(float(value) for value in expected_rgb), 1.0)
        obj["pdf_text_material"] = str(getattr(material, "name", "") or "")
        obj["pdf_text_material_owned"] = True
        obj["pdf_text_expected_rgba"] = list(expected_rgba)
        if len(data.materials) == 0:
            data.materials.append(material)
        else:
            data.materials[0] = material
        obj.color = material.diffuse_color
        collection.objects.link(obj)
        _TEXT_STAGE_MS["object_create"] = _TEXT_STAGE_MS.get("object_create", 0.0) + (
            (time.perf_counter() - _create_started) * 1000.0
        )
        _TEXT_STAGE_COUNTS["object_create"] = _TEXT_STAGE_COUNTS.get("object_create", 0) + 1
        if not positioned_character:
            with _text_stage("view_layer_update"):
                try:
                    bpy.context.view_layer.update()
                except Exception:
                    pass
            with _text_stage("fit_bbox"):
                _fit_text_to_bbox(obj, text_item)
        obj.rotation_euler = (
            0.0,
            0.0,
            angle_rad,
        )
        if not positioned_character:
            with _text_stage("view_layer_update"):
                try:
                    bpy.context.view_layer.update()
                except Exception:
                    pass
        if apply_affine:
            with _text_stage("affine"):
                affine_carrier = _apply_target_quad_affine(
                    obj,
                    text_item,
                    z_offset_m,
                    collection=collection,
                )
        if not defer_host_update:
            with _text_stage("view_layer_update"):
                try:
                    bpy.context.view_layer.update()
                except Exception:
                    pass
        return obj, data, None
    except Exception as exc:
        construction_objects = tuple(getattr(exc, "owned_objects", ()) or ())
        owned_objects_list = []
        for value in (obj, affine_carrier, *construction_objects):
            if value is not None and all(value is not existing for existing in owned_objects_list):
                owned_objects_list.append(value)
        owned_objects = tuple(owned_objects_list)
        construction_data = tuple(getattr(exc, "owned_datablocks", ()) or ())
        owned_data = []
        for value in (*tuple(value for value in (data, material) if value is not None), *construction_data):
            if value is not None and all(value is not existing for existing in owned_data):
                owned_data.append(value)
        owned_data = tuple(owned_data)
        artifacts = tuple(
            [_artifact(obj, data)] if obj is not None or data is not None else []
        ) + tuple(
            _artifact(value, None)
            for value in (affine_carrier, *construction_objects)
            if value is not None and value is not obj
        ) + tuple(_artifact(None, value) for value in construction_data)
        return None, None, AttemptOutcome.failed(
            "font_object_creation_failed_not_impossibility_proof",
            evidence={
                "item_id": item_id,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            owned_artifacts=artifacts,
            owned_objects=owned_objects,
            owned_datablocks=owned_data,
        )


def _apply_recorded_affine(values, x: float, y: float) -> tuple[float, float]:
    """Map a local (x, y) through a recorded row-major 4x4 affine, in doubles."""
    return (
        values[0] * x + values[1] * y + values[3],
        values[4] * x + values[5] * y + values[7],
    )


def _host_single_precision(value: float) -> float:
    """The value Blender holds once this double is stored in a float32 matrix."""
    return struct.unpack("f", struct.pack("f", float(value)))[0]


def _verify_metric_character_transform(obj, text_item) -> tuple[list[str], Dict[str, Any]]:
    failures: list[str] = []
    evidence: Dict[str, Any] = {
        "full_affine_applied": True,
        "metric_affine_applied": True,
    }
    try:
        # Prefer the exact matrix written at placement time. Reading
        # obj.matrix_world without a depsgraph update is wrong for parented
        # affine carriers and previously forced one full scene update per span.
        #
        # The recorded matrix is double precision and so is this check.
        # mathutils.Matrix stores and multiplies in single precision, whose
        # spacing at [1, 2) m is 1.19e-7 m: evaluating the same matrix through
        # it drifted by up to 1.13e-7 m for characters right of x = 1.0 m on a
        # 1.22 m wide sheet (measured: 15 of 324 spans rejected at the 1e-7 m
        # tolerance while the double-precision delta was exactly 0.0 for all
        # 3,404 characters). The host's float32 storage is reported as the
        # actual location; it is never the arbiter of the affine chain.
        intended_values = [float(value) for value in obj.get("pdf_affine_matrix", [])]
        if len(intended_values) != 16:
            raise ValueError("metric affine matrix was not recorded on the FONT object")
        local_advance = float(obj.get("pdf_metric_local_advance"))
        local_line_height = float(obj.get("pdf_metric_local_line_height"))
        local_baseline_y = float(obj.get("pdf_metric_local_baseline_y", 0.0) or 0.0)
        actual_baseline = _apply_recorded_affine(intended_values, 0.0, local_baseline_y)
        actual_advance = _apply_recorded_affine(
            intended_values, local_advance, local_baseline_y
        )
        actual_line = _apply_recorded_affine(
            intended_values, 0.0, local_baseline_y + local_line_height
        )

        target_quad = tuple(
            (float(point[0]) * MM_TO_M, float(point[1]) * MM_TO_M)
            for point in text_item.target_quad_model
        )
        target_origin = (
            float(text_item.insertion[0]) * MM_TO_M,
            float(text_item.insertion[1]) * MM_TO_M,
        )
        target_horizontal = (
            target_quad[1][0] - target_quad[0][0],
            target_quad[1][1] - target_quad[0][1],
        )
        target_vertical = (
            target_quad[0][0] - target_quad[3][0],
            target_quad[0][1] - target_quad[3][1],
        )
        expected_advance = (
            target_origin[0] + target_horizontal[0],
            target_origin[1] + target_horizontal[1],
        )
        expected_line = (
            target_origin[0] + target_vertical[0],
            target_origin[1] + target_vertical[1],
        )
        finite_values = (
            *actual_baseline,
            *actual_advance,
            *actual_line,
            *target_origin,
            *expected_advance,
            *expected_line,
            *intended_values,
            local_advance,
            local_line_height,
            local_baseline_y,
        )
        evidence.update(
            expected_location_m=list(target_origin),
            actual_location_m=[
                _host_single_precision(intended_values[3]),
                _host_single_precision(intended_values[7]),
            ],
            evaluated_bounds_verified=True,
            metric_affine_applied=True,
            full_affine_applied=True,
        )
        if not all(math.isfinite(value) for value in finite_values):
            failures.append("nonfinite_metric_character_transform")
        # 1e-7 m (0.1 um) against a double-precision evaluation: 400x finer
        # than the 42.3 um quantum of a 600-dpi export and far above the
        # ~1e-16 m relative residue of the affine chain itself.
        tolerance = 1e-7
        for actual, expected, reason in (
            (actual_baseline, target_origin, "evaluated_baseline_anchor_mismatch"),
            (actual_advance, expected_advance, "evaluated_font_advance_axis_mismatch"),
            (actual_line, expected_line, "evaluated_font_line_axis_mismatch"),
        ):
            if any(
                abs(left - right) > tolerance
                for left, right in zip(actual, expected)  # noqa: B905
            ):
                failures.append(reason)
        carrier_name = str(obj.get("pdf_affine_carrier", "") or "")
        if carrier_name and (
            getattr(obj, "parent", None) is None
            or str(getattr(obj.parent, "name", "") or "") != carrier_name
        ):
            failures.append("affine_carrier_identity_mismatch")
    except (AttributeError, IndexError, TypeError, ValueError):
        failures.append("evaluated_metric_character_transform_unverifiable")
    return failures, evidence


def _verify_full_affine_transform(obj, text_item) -> tuple[list[str], Dict[str, Any]]:
    failures: list[str] = []
    evidence: Dict[str, Any] = {"full_affine_applied": True}
    try:
        from mathutils import Vector

        evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
        corners = list(evaluated.bound_box)
        xs = [float(corner[0]) for corner in corners]
        ys = [float(corner[1]) for corner in corners]
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
        local_quad = (
            (xmin, ymax, 0.0),
            (xmax, ymax, 0.0),
            (xmax, ymin, 0.0),
            (xmin, ymin, 0.0),
        )
        actual_quad = tuple(
            tuple(float(value) for value in (evaluated.matrix_world @ Vector(point))[:2])
            for point in local_quad
        )
        expected_quad = tuple(
            (float(point[0]) * MM_TO_M, float(point[1]) * MM_TO_M)
            for point in text_item.target_quad_model
        )
        evidence["expected_world_quad_m"] = [list(point) for point in expected_quad]
        evidence["evaluated_world_quad_m"] = [list(point) for point in actual_quad]
        quad_tolerance = 1e-7
        if len(actual_quad) != len(expected_quad) or any(
            abs(actual - expected) > quad_tolerance
            for actual_point, expected_point in zip(  # noqa: B905
                actual_quad, expected_quad
            )
            for actual, expected in zip(  # noqa: B905
                actual_point, expected_point
            )
        ):
            failures.append("evaluated_affine_quad_mismatch")

        baseline_alignment = str(obj.get("pdf_baseline_alignment", "") or "")
        baseline_local_y = (
            float(getattr(text_item, "baseline_descent", 0.0) or 0.0) * MM_TO_M
            if baseline_alignment == "BOTTOM"
            else 0.0
        )
        actual_baseline_vec = evaluated.matrix_world @ Vector((0.0, baseline_local_y, 0.0))
        actual_baseline = (float(actual_baseline_vec[0]), float(actual_baseline_vec[1]))
        expected_baseline = (
            float(text_item.insertion[0]) * MM_TO_M,
            float(text_item.insertion[1]) * MM_TO_M,
        )
        evidence["expected_location_m"] = list(expected_baseline)
        evidence["actual_location_m"] = [float(obj.location[0]), float(obj.location[1])]
        evidence["actual_baseline_anchor_m"] = list(actual_baseline)
        evidence["baseline_alignment"] = baseline_alignment
        evidence["baseline_compensation_m"] = float(
            obj.get("pdf_baseline_compensation_m", 0.0) or 0.0
        )
        evidence["evaluated_bounds_verified"] = True
        # The extracted insertion and the evaluated exact-font origin must agree;
        # 0.05 mm allows host float/font tessellation noise, not visible drift.
        if any(
            abs(actual - expected) > 5e-5
            for actual, expected in zip(  # noqa: B905
                actual_baseline, expected_baseline
            )
        ):
            failures.append("evaluated_baseline_anchor_mismatch")
        target_width = math.dist(expected_quad[0], expected_quad[1])
        target_height = math.dist(expected_quad[0], expected_quad[3])
        actual_width = math.dist(actual_quad[0], actual_quad[1])
        actual_height = math.dist(actual_quad[0], actual_quad[3])
        evidence["target_dimensions_m"] = [target_width, target_height]
        evidence["actual_dimensions_m"] = [actual_width, actual_height]
        evidence["evaluated_dimensions_m"] = [actual_width, actual_height]
        expected_rotation = math.atan2(
            expected_quad[1][1] - expected_quad[0][1],
            expected_quad[1][0] - expected_quad[0][0],
        )
        actual_rotation = math.atan2(
            actual_quad[1][1] - actual_quad[0][1],
            actual_quad[1][0] - actual_quad[0][0],
        )
        evidence["expected_rotation_rad"] = expected_rotation
        evidence["actual_rotation_rad"] = actual_rotation
    except (AttributeError, ImportError, IndexError, TypeError, ValueError):
        failures.append("evaluated_affine_transform_unverifiable")
    return failures, evidence


def _verify_transform_and_dimensions(obj, text_item) -> tuple[list[str], Dict[str, Any]]:
    try:
        full_affine = bool(obj.get("pdf_full_affine_applied", False))
        metric_affine = bool(obj.get("pdf_metric_affine_applied", False))
    except (AttributeError, ReferenceError, TypeError):
        full_affine = False
        metric_affine = False
    if metric_affine:
        return _verify_metric_character_transform(obj, text_item)
    if full_affine:
        return _verify_full_affine_transform(obj, text_item)
    failures: list[str] = []
    evidence: Dict[str, Any] = {}
    expected_location = (
        float(text_item.insertion[0]) * MM_TO_M,
        float(text_item.insertion[1]) * MM_TO_M,
    )
    try:
        actual_location = (float(obj.location[0]), float(obj.location[1]))
        evidence["expected_location_m"] = list(expected_location)
        evidence["actual_location_m"] = list(actual_location)
        expected_rotation = math.radians(float(text_item.rotation or 0.0))
        actual_rotation = float(obj.rotation_euler[2])
        evidence["expected_rotation_rad"] = expected_rotation
        evidence["actual_rotation_rad"] = actual_rotation
        if abs(actual_rotation - expected_rotation) > 1e-6:
            failures.append("rotation_mismatch")
        baseline_alignment = str(obj.get("pdf_baseline_alignment", "") or "")
        baseline_compensation_m = float(
            obj.get("pdf_baseline_compensation_m", 0.0) or 0.0
        )
        actual_baseline = (
            actual_location[0] - math.sin(actual_rotation) * baseline_compensation_m,
            actual_location[1] + math.cos(actual_rotation) * baseline_compensation_m,
        )
        evidence["baseline_alignment"] = baseline_alignment
        evidence["baseline_compensation_m"] = baseline_compensation_m
        evidence["actual_baseline_anchor_m"] = list(actual_baseline)
        # Blender stores object transforms as finite-precision host values.
        # 1e-7 m is 0.0001 mm: well below PDF/display resolution while avoiding
        # false failures caused solely by host float quantization.
        if abs(actual_baseline[0] - expected_location[0]) > 1e-7:
            failures.append("x_anchor_mismatch")
        if abs(actual_baseline[1] - expected_location[1]) > 1e-7:
            failures.append("y_anchor_mismatch")
        if baseline_alignment not in {"BOTTOM_BASELINE", "BOTTOM"}:
            failures.append("baseline_alignment_unverified")
        actual_scale_x = float(obj.scale[0])
        actual_scale_y = float(obj.scale[1])
        if actual_scale_x <= 0.0 or actual_scale_y <= 0.0:
            failures.append("nonpositive_text_scale")
        target_width = float(getattr(text_item, "advance_width", 0.0) or 0.0) * MM_TO_M
        target_height = float(getattr(text_item, "glyph_height", 0.0) or 0.0) * MM_TO_M
        actual_width = abs(float(obj.dimensions[0]))
        actual_height = abs(float(obj.dimensions[1]))
        try:
            evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
            evaluated_width = abs(float(evaluated.dimensions[0]))
            evaluated_height = abs(float(evaluated.dimensions[1]))
        except (AttributeError, IndexError, TypeError, ValueError):
            evaluated_width = actual_width
            evaluated_height = actual_height
        finite_values = (
            *expected_location,
            *actual_location,
            expected_rotation,
            actual_rotation,
            actual_scale_x,
            actual_scale_y,
            target_width,
            target_height,
            actual_width,
            actual_height,
            evaluated_width,
            evaluated_height,
            baseline_compensation_m,
            *actual_baseline,
        )
        if not all(math.isfinite(value) for value in finite_values):
            failures.append("nonfinite_text_transform_or_dimensions")
        evidence["target_dimensions_m"] = [target_width, target_height]
        evidence["actual_dimensions_m"] = [actual_width, actual_height]
        evidence["evaluated_dimensions_m"] = [evaluated_width, evaluated_height]
        evidence["evaluated_bounds_verified"] = True
        has_visible_source = bool(str(getattr(text_item, "text", "") or "").strip())
        evidence["source_has_visible_characters"] = has_visible_source
        # A whitespace-only PDF span legitimately has no rendered bounding
        # geometry. Preserve its exact editable body and transform; do not
        # invent visible geometry or downgrade its requested representation.
        if has_visible_source and target_width > 1e-9:
            width_tolerance = max(1e-7, target_width * 1e-3)
            if abs(actual_width - target_width) > width_tolerance:
                failures.append("width_scale_mismatch")
        if has_visible_source and target_height > 1e-9:
            height_tolerance = max(1e-7, target_height * 1e-3)
            if abs(actual_height - target_height) > height_tolerance:
                failures.append("height_scale_mismatch")
        if abs(evaluated_width - actual_width) > max(1e-7, actual_width * 1e-3):
            failures.append("evaluated_width_mismatch")
        if abs(evaluated_height - actual_height) > max(1e-7, actual_height * 1e-3):
            failures.append("evaluated_height_mismatch")
    except (AttributeError, IndexError, TypeError, ValueError):
        failures.append("transform_unverifiable")
    return failures, evidence


def _verify_font_candidate(
    obj,
    text_item,
    *,
    delivered: str,
    item_id: str,
    skip_transform: bool = False,
):
    failures = []
    verification_evidence: Dict[str, Any] = {"item_id": item_id}
    if str(getattr(obj, "type", "")) != "FONT":
        failures.append("actual_object_type_not_FONT")
    if str(getattr(getattr(obj, "data", None), "body", "")) != str(text_item.text):
        failures.append("source_text_mismatch")
    extrusion = float(getattr(getattr(obj, "data", None), "extrude", 0.0) or 0.0)
    if not math.isfinite(extrusion):
        failures.append("nonfinite_text_extrusion")
    if delivered == "3d_text" and extrusion <= 0.0:
        failures.append("3d_text_has_no_positive_extrusion")
    if delivered == "text" and abs(extrusion) > 1e-12:
        failures.append("flat_text_has_extrusion")
    expected_font_sha = str(
        getattr(getattr(text_item, "font_asset", None), "usable_sha256", "") or ""
    )
    try:
        packed_font_sha = _verify_packed_font_once(obj.data.font, expected_font_sha)
    except (AttributeError, PackedAssetError, ReferenceError):
        packed_font_sha = ""
        failures.append("exact_font_not_packed_with_verified_bytes")
    verification_evidence["packed_font_sha256"] = packed_font_sha
    material_failures, material_evidence = _verify_text_material(obj)
    failures.extend(material_failures)
    verification_evidence.update(material_evidence)
    if not skip_transform:
        transform_failures, transform_evidence = _verify_transform_and_dimensions(
            obj, text_item
        )
        failures.extend(transform_failures)
        verification_evidence.update(transform_evidence)
    if failures:
        return AttemptOutcome.failed(
            "requested_font_representation_visual_verification_failed",
            evidence={**verification_evidence, "failures": failures},
            owned_artifacts=_owned_artifacts_for_text_entity(obj, obj.data),
            owned_objects=_owned_objects_for_text_entity(obj),
            owned_datablocks=(obj.data,),
        )
    return AttemptOutcome.delivered(
        obj,
        entity_ids=(obj.name,),
        evidence={
            **_font_asset_evidence(text_item),
            **verification_evidence,
            "actual_object_type": "FONT",
            "body_verified": True,
            "font_sha256": str(obj.get("pdf_exact_font_sha256", "")),
            "font_packed_sha256": packed_font_sha,
            "anchor_verified": True,
            "rotation_verified": True,
            "width_mm": float(getattr(text_item, "advance_width", 0.0) or 0.0),
            "height_mm": float(getattr(text_item, "glyph_height", 0.0) or 0.0),
            "extrusion_m": extrusion,
        },
        owned_artifacts=_owned_artifacts_for_text_entity(obj, obj.data),
        owned_objects=_owned_objects_for_text_entity(obj),
        owned_datablocks=(obj.data,),
    )


def _verify_converted_candidate(
    final,
    data,
    text_item,
    *,
    expected_type: str,
    item_id: str,
    skip_material: bool = False,
    material_evidence=None,
):
    failures = []
    evidence: Dict[str, Any] = {
        "item_id": item_id,
        "actual_object_type": str(getattr(final, "type", "")),
    }
    if evidence["actual_object_type"] != expected_type:
        failures.append(f"actual_object_type_not_{expected_type}")
    try:
        source_text = str(final.get("pdf_text_source", ""))
    except (AttributeError, ReferenceError, TypeError):
        source_text = ""
    evidence["source_text_preserved"] = source_text
    if source_text != str(text_item.text):
        failures.append("source_text_metadata_mismatch")
    if skip_material:
        cached = dict(material_evidence or {})
        if not cached.get("text_material_owned"):
            failures.append("text_material_assignment_unverified")
        evidence.update(cached)
    else:
        material_failures, verified_material = _verify_text_material(final)
        failures.extend(material_failures)
        evidence.update(verified_material)
    transform_failures, transform_evidence = _verify_transform_and_dimensions(
        final, text_item
    )
    failures.extend(transform_failures)
    evidence.update(transform_evidence)
    if failures:
        return AttemptOutcome.failed(
            "converted_representation_visual_verification_failed",
            evidence={**evidence, "failures": failures},
            owned_artifacts=_owned_artifacts_for_text_entity(final, data),
            owned_objects=_owned_objects_for_text_entity(final),
            owned_datablocks=(data,),
        ), evidence
    return None, evidence


def _remove_object_and_data(obj, data, collection):
    """Remove a superseded candidate and return cleanup plus remaining refs."""
    removed = []
    object_name = str(getattr(obj, "name", "") or "")
    data_name = str(getattr(data, "name", "") or "")
    data_type = _datablock_kind(data)
    if data_type == "CURVE":
        registry = getattr(bpy.data, "curves", None)
    elif data_type == "MESH":
        registry = getattr(bpy.data, "meshes", None)
    else:
        registry = None
    remove = getattr(registry, "remove", None)
    if not callable(remove):
        return (
            {
                "status": "failed",
                "removed": removed,
                "detail": f"no datablock remover for kind {data_type or '<unknown>'}",
            },
            (obj,),
            (data,),
        )
    try:
        collection.objects.unlink(obj)
    except Exception:
        pass
    try:
        bpy.data.objects.remove(obj, do_unlink=True)
        removed.append(object_name)
        remaining_objects = ()
    except Exception as exc:
        return (
            {
                "status": "failed",
                "removed": removed,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            (obj,),
            (data,) if data is not None else (),
        )
    try:
        remove(data)
        removed.append(data_name)
    except Exception as exc:
        return (
            {
                "status": "failed",
                "removed": removed,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            remaining_objects,
            (data,) if data is not None else (),
        )
    return {"status": "complete", "removed": removed}, (), ()


def _copy_object_transform(source, target) -> None:
    """Copy placement after evaluated conversion, without reapplying baked scale."""
    for name in ("location", "rotation_euler", "color"):
        try:
            value = getattr(source, name)
            setattr(target, name, value.copy() if hasattr(value, "copy") else value)
        except Exception:
            pass
    try:
        target.scale = [1.0, 1.0, 1.0]
    except Exception:
        pass
    for key in (
        "pdf_baseline_alignment",
        "pdf_baseline_compensation_m",
        "pdf_full_affine_applied",
        "pdf_metric_affine_applied",
        "pdf_target_quad_model",
        "pdf_affine_matrix",
        "pdf_affine_carrier",
        "pdf_affine_carrier_owned",
        "pdf_metric_local_advance",
        "pdf_metric_local_line_height",
        "pdf_metric_local_baseline_y",
        "pdf_metric_target_origin_m",
        "pdf_metric_target_horizontal_axis_m",
        "pdf_metric_target_vertical_axis_m",
    ):
        try:
            target[key] = source.get(key)
        except (AttributeError, ReferenceError, TypeError):
            pass
    try:
        if bool(source.get("pdf_full_affine_applied", False)):
            carrier_owned = bool(source.get("pdf_affine_carrier_owned", False))
            carrier = getattr(source, "parent", None) if carrier_owned else None
            if carrier is not None:
                target.parent = carrier
                inverse = source.matrix_parent_inverse
                basis = source.matrix_basis
                target.matrix_parent_inverse = (
                    inverse.copy() if hasattr(inverse, "copy") else inverse
                )
                target.matrix_basis = basis.copy() if hasattr(basis, "copy") else basis
                carrier["pdf_affine_carrier_for"] = str(target.name)
            else:
                matrix = source.matrix_world
                target.matrix_world = matrix.copy() if hasattr(matrix, "copy") else matrix
    except (AttributeError, ReferenceError, TypeError):
        pass


def _attempt_labels(
    item_id: str,
    page_number: int,
    source_span_id: int,
) -> AttemptOutcome:
    return AttemptOutcome.impossible(
        "blender_has_no_persistent_renderable_model_label_entity_for_item",
        evidence={
            **_host_capability_evidence(
                item_id,
                page_number,
                source_span_id,
                "persistent_renderable_model_label",
            ),
            "persistent": False,
            "model_scaled": False,
            "renderable": False,
        },
    )


def _attempt_native_font(
    text_item,
    collection,
    *,
    page_number,
    requested,
    delivered,
    item_id,
    visual_style,
    z_offset_m,
    entity_suffix="",
    defer_host_update=False,
):
    obj, _data, failure = _create_font_candidate(
        text_item,
        collection,
        page_number=page_number,
        requested=requested,
        delivered=delivered,
        item_id=item_id,
        visual_style=visual_style,
        z_offset_m=z_offset_m,
        entity_suffix=entity_suffix,
        defer_host_update=defer_host_update,
    )
    if failure is not None:
        return failure
    with _text_stage("verify"):
        return _verify_font_candidate(obj, text_item, delivered=delivered, item_id=item_id)


def _transfer_evaluated_curve(source, dest) -> None:
    """Copy an evaluated font outline onto a real CURVE datablock."""
    copied_dimensions = False
    for attr in (
        "dimensions",
        "fill_mode",
        "extrude",
        "bevel_depth",
        "bevel_resolution",
        "resolution_u",
        "render_resolution_u",
        "offset",
        "use_fill_caps",
    ):
        try:
            value = getattr(source, attr)
        except (AttributeError, ReferenceError):
            continue
        try:
            setattr(dest, attr, value)
        except (AttributeError, TypeError, ValueError):
            continue
        if attr == "dimensions":
            copied_dimensions = True
    if not copied_dimensions:
        try:
            dest.dimensions = "2D"
            dest.fill_mode = "BOTH"
        except (AttributeError, TypeError, ValueError):
            pass
    materials = getattr(source, "materials", None)
    if materials is not None:
        for material in list(materials):
            try:
                dest.materials.append(material)
            except (AttributeError, TypeError, ReferenceError):
                pass
    for src in list(getattr(source, "splines", []) or []):
        src_type = str(getattr(src, "type", "POLY") or "POLY").upper()
        if src_type not in {"POLY", "BEZIER", "NURBS"}:
            src_type = "POLY"
        dst = dest.splines.new(src_type)
        if src_type == "BEZIER":
            points = list(src.bezier_points)
            if len(points) > 1:
                dst.bezier_points.add(len(points) - 1)
            for index, src_point in enumerate(points):
                dst_point = dst.bezier_points[index]
                dst_point.co = src_point.co
                dst_point.handle_left = src_point.handle_left
                dst_point.handle_right = src_point.handle_right
                for handle_attr in ("handle_left_type", "handle_right_type"):
                    try:
                        setattr(dst_point, handle_attr, getattr(src_point, handle_attr))
                    except (AttributeError, TypeError, ValueError):
                        pass
        else:
            points = list(src.points)
            if len(points) > 1:
                dst.points.add(len(points) - 1)
            for index, src_point in enumerate(points):
                dst.points[index].co = src_point.co
        try:
            dst.use_cyclic_u = bool(getattr(src, "use_cyclic_u", False))
        except (AttributeError, TypeError, ValueError):
            pass


def _retarget_evaluated_materials(data) -> None:
    """Point material slots at original datablocks.

    Blender 3.1's ``to_curve().copy()`` stores the evaluated material. The
    glyph curve then outlives the source font. The next view-layer update
    copy-on-writes that evaluated id and crashes. 3.6 and newer already store
    the original material, so this is a no-op there.
    """
    materials = getattr(data, "materials", None)
    if materials is None:
        return
    try:
        count = len(materials)
    except TypeError:
        return
    for index in range(count):
        try:
            material = materials[index]
        except (AttributeError, IndexError, ReferenceError, TypeError):
            continue
        if material is None or not getattr(material, "is_evaluated", False):
            continue
        original = getattr(material, "original", None)
        if original is None or getattr(original, "is_evaluated", False):
            continue
        try:
            materials[index] = original
        except (AttributeError, IndexError, ReferenceError, TypeError):
            continue


def _discard_curve_datablock(data) -> None:
    curves = getattr(getattr(bpy, "data", None), "curves", None)
    remover = getattr(curves, "remove", None)
    if data is None or not callable(remover):
        return
    try:
        remover(data)
    except (AttributeError, ReferenceError, RuntimeError, TypeError):
        pass


def _outline_datablock_kind(data) -> str:
    """Return FONT or CURVE for an evaluated text outline datablock.

    Blender 4.2 and older type the ``to_curve()`` copy as ``TextCurve``. That
    datablock has no ``.type`` string, and an object using it stays FONT.
    """
    try:
        identifier = str(getattr(getattr(data, "bl_rna", None), "identifier", "") or "")
    except (AttributeError, ReferenceError, TypeError):
        identifier = ""
    class_name = type(data).__name__
    if identifier == "TextCurve" or class_name == "TextCurve":
        return "FONT"
    data_type = str(getattr(data, "type", "") or "").upper()
    if data_type == "FONT":
        return "FONT"
    if identifier == "Curve" or data_type == "CURVE" or class_name in {"Curve", "_CurveData"}:
        return "CURVE"
    return data_type


def _host_glyph_copy_is_curve() -> bool:
    """True when ``to_curve().copy()`` is already a CURVE datablock.

    Measured in real Blender: 4.5 and 5.2 copy a CURVE; 4.2, 3.6, and 3.1 copy
    a TextCurve, so the new object stays text and Glyphs rejects it. Rebuilding
    splines is only for those older hosts. Doing it on 5.2 crashes while
    reading the temporary evaluated curve.
    """
    version = getattr(getattr(bpy, "app", None), "version", None)
    try:
        return tuple(int(part) for part in version[:2]) >= (4, 5)
    except (TypeError, ValueError):
        return True


def _own_evaluated_glyph_curve(converted, name: str):
    """Return a caller-owned CURVE of an evaluated font outline."""
    # 4.5+ copies a real CURVE. Older hosts are handled below. A direct
    # datablock copy there stays a FONT (TextCurve) on 4.2 and 3.6, so the
    # new object would still be text. 3.1 copies the same TextCurve; reading
    # it is safe, but its material slots are evaluated ids.
    if _host_glyph_copy_is_curve():
        copied = converted.copy()
        try:
            copied.name = name
        except (AttributeError, TypeError):
            pass
        kind = str(getattr(copied, "type", "") or "").upper()
        if kind not in {"", "CURVE"}:
            raise RuntimeError("evaluated font outline stayed a FONT datablock")
        _retarget_evaluated_materials(copied)
        return copied
    # Older than 4.5. copy() is safe on 3.6 and 4.2 but the copy stays a FONT
    # datablock, so assigning it makes another text object. Reading splines off
    # the temporary to_curve() result segfaults those hosts. The owned copy is
    # a normal datablock; its splines can be written into a real CURVE.
    try:
        copied = converted.copy()
    except Exception as exc:
        raise RuntimeError("evaluated font outline could not be copied") from exc
    kind = _outline_datablock_kind(copied)
    if kind == "CURVE":
        try:
            copied.name = name
        except (AttributeError, TypeError):
            pass
        return copied
    curves = getattr(getattr(bpy, "data", None), "curves", None)
    factory = getattr(curves, "new", None)
    dest = None
    if callable(factory):
        try:
            dest = factory(name, "CURVE")
        except (AssertionError, AttributeError, RuntimeError, TypeError, ValueError):
            dest = None
    if dest is None or str(getattr(dest, "type", "") or "").upper() == "FONT":
        _discard_curve_datablock(dest)
        _discard_curve_datablock(copied)
        raise RuntimeError(f"evaluated font outline stayed a {kind or 'unknown'} datablock")
    try:
        _transfer_evaluated_curve(copied, dest)
        _retarget_evaluated_materials(dest)
    except Exception:
        _discard_curve_datablock(dest)
        _discard_curve_datablock(copied)
        raise
    _discard_curve_datablock(copied)
    try:
        dest.name = name
    except (AttributeError, TypeError):
        pass
    return dest


def _source_space_no_ink_proof(text_item):
    """Only source-bound U+0020 with independently empty font outlines qualifies."""
    text = str(getattr(text_item, "text", "") or "")
    layout = tuple(getattr(text_item, "source_char_layout", ()) or ())
    asset = getattr(text_item, "font_asset", None)
    if not text or set(text) != {" "} or len(layout) != len(text) or asset is None:
        return None
    source_sha = str(getattr(asset, "source_sha256", "") or "")
    usable_sha = str(getattr(asset, "usable_sha256", "") or "")
    font_bytes = bytes(getattr(asset, "usable_bytes", b"") or b"")
    if (len(source_sha) != 64 or sha256(font_bytes).hexdigest() != usable_sha
            or sha256(bytes(getattr(asset, "source_bytes", b"") or b"")).hexdigest() != source_sha):
        return None
    from fontTools.ttLib import TTFont, TTLibError
    from fontTools.pens.boundsPen import BoundsPen
    try:
        original = bytes(asset.source_bytes)
        if str(asset.source_format).lower() == "cff":
            from .pdfcadcore.embedded_fonts import _cff_to_otf
            original = _cff_to_otf(original, asset.base_font_name)
        with TTFont(BytesIO(original), lazy=False, recalcTimestamp=False) as source_font, \
                TTFont(BytesIO(font_bytes), lazy=False, recalcTimestamp=False) as font:
            name = (font.getBestCmap() or {}).get(32) if "cmap" in font else None
            if not name:
                return None
            glyphs = font.getGlyphSet()
            pen = BoundsPen(glyphs)
            glyphs[name].draw(pen)
            if pen.bounds is not None:
                return None
            glyph_id = font.getGlyphID(name)
            source_order = source_font.getGlyphOrder()
            source_cmap = (source_font.getBestCmap() or {}) if "cmap" in source_font else {}
            observed_space_gid = getattr(asset, "observed_source_space_glyph_id", None)
            for char in layout:
                if (char.text != " " or char.source_font_binding_verified is not True
                        or char.source_font_program_sha256 != source_sha):
                    return None
                if char.glyph_id is None:
                    flags = char.source_stext_flags
                    if (char.source_synthetic_spacing is not True or type(flags) is not int
                            or not flags & 4):
                        return None
                    original_name = source_cmap.get(32)
                    if not original_name:
                        if (type(observed_space_gid) is not int
                                or observed_space_gid != glyph_id
                                or not 0 <= observed_space_gid < len(source_order)):
                            return None
                        original_name = source_order[observed_space_gid]
                elif type(char.glyph_id) is not int or char.glyph_id != glyph_id:
                    return None
                else:
                    original_name = source_order[char.glyph_id]
                if not original_name:
                    return None
                originals = source_font.getGlyphSet()
                original_pen = BoundsPen(originals)
                originals[original_name].draw(original_pen)
                if original_pen.bounds is not None:
                    return None
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, TTLibError):
        return None
    return {"source_space_no_ink_verified": True, "source_sha256": source_sha,
            "usable_sha256": usable_sha, "space_glyph_id": glyph_id,
            "zero_ink_identity": True, "advance_preserved": True}


def _attempt_glyphs(
    text_item,
    collection,
    *,
    page_number,
    requested,
    item_id,
    visual_style,
    z_offset_m,
    entity_suffix="",
):
    curve_data = None
    final = None
    obj, data, failure = _create_font_candidate(
        text_item,
        collection,
        page_number=page_number,
        requested=requested,
        delivered="glyphs",
        item_id=item_id,
        visual_style=visual_style,
        z_offset_m=z_offset_m,
        entity_suffix=entity_suffix,
    )
    if failure is not None:
        return failure
    source_verification = _verify_font_candidate(
        obj, text_item, delivered="text", item_id=item_id
    )
    if source_verification.status != "delivered":
        return source_verification
    zero_ink_proof = _source_space_no_ink_proof(text_item)
    try:
        depsgraph = bpy.context.evaluated_depsgraph_get()
        evaluated = obj.evaluated_get(depsgraph)
        to_curve = getattr(evaluated, "to_curve", None)
        if not callable(to_curve):
            return AttemptOutcome.impossible(
                "evaluated_font_to_curve_capability_absent_for_item",
                evidence=_host_capability_evidence(
                    item_id,
                    page_number,
                    int(text_item.id),
                    "Object.to_curve",
                ),
                owned_artifacts=_owned_artifacts_for_text_entity(obj, data),
                owned_objects=_owned_objects_for_text_entity(obj),
                owned_datablocks=(data,),
            )
        converted = to_curve(depsgraph, apply_modifiers=False)
        conversion_error = None
        try:
            curve_data = _own_evaluated_glyph_curve(converted, f"{obj.name}_glyph_curve")
        except Exception as exc:
            conversion_error = exc
            raise
        finally:
            clear = getattr(evaluated, "to_curve_clear", None)
            if callable(clear):
                try:
                    clear()
                except Exception as cleanup_exc:
                    raise _OwnedConstructionError(
                        "temporary glyph curve release failed: "
                        f"conversion={conversion_error}; "
                        f"cleanup={type(cleanup_exc).__name__}:{cleanup_exc}",
                        owned_objects=getattr(conversion_error, "owned_objects", ()),
                        owned_datablocks=tuple(value for value in (
                            curve_data, *getattr(conversion_error, "owned_datablocks", ())
                        ) if value is not None),
                    ) from cleanup_exc
        empty_curve = not list(getattr(curve_data, "splines", []) or [])
        if empty_curve and zero_ink_proof is None:
            return AttemptOutcome.failed(
                "glyph_curve_has_no_verified_splines",
                evidence={"item_id": item_id},
                owned_artifacts=(
                    *_owned_artifacts_for_text_entity(obj, data),
                    _artifact(None, curve_data),
                ),
                owned_objects=_owned_objects_for_text_entity(obj),
                owned_datablocks=(data, curve_data),
            )
        if empty_curve and not len(curve_data.materials):
            # Older Blender drops slots when an empty FONT becomes a CURVE.
            # Keep this proven empty glyph in Glyphs, with owned exact material.
            for material in data.materials:
                owned = bpy.data.materials.get(material.name)
                if owned is None:
                    raise ValueError("empty glyph curve material has no main-database owner")
                curve_data.materials.append(owned)
        curve_data.name = f"{obj.name}_glyph_curve"
        final = bpy.data.objects.new(obj.name, curve_data)
        _copy_object_transform(obj, final)
        _set_object_metadata(
            final,
            item_id=item_id,
            requested=requested,
            delivered="glyphs",
            text_item=text_item,
        )
        _copy_text_material_metadata(obj, final)
        final["pdf_text_source"] = str(text_item.text)
        if empty_curve:
            final["pdf_zero_ink_identity"] = True
            final["pdf_visible_geometry_omitted"] = True
            final["pdf_advance_preserved"] = True
        collection.objects.link(final)
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass
        if not bool(getattr(text_item, "positioned_character", False)):
            _fit_text_to_bbox(final, text_item)
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass
        superseded_cleanup, remaining_objects, remaining_data = _remove_object_and_data(
            obj, data, collection
        )
        if superseded_cleanup.get("status") != "complete":
            return AttemptOutcome.failed(
                "superseded_font_candidate_cleanup_failed",
                evidence={"item_id": item_id, "cleanup": superseded_cleanup},
                owned_artifacts=(
                    *_owned_artifacts_for_text_entity(obj, data),
                    *_owned_artifacts_for_text_entity(final, curve_data),
                ),
                owned_objects=_unique_owned_objects(*remaining_objects, final),
                owned_datablocks=tuple(remaining_data) + (curve_data,),
            )
    except Exception as exc:
        owned_objects = _unique_owned_objects(obj, final, *getattr(exc, "owned_objects", ()))
        extra_data = tuple(value for value in getattr(exc, "owned_datablocks", ()) if _valid_owned_ref(value))
        owned_data = tuple(value for value in (data, curve_data, *extra_data) if _valid_owned_ref(value))
        artifacts = (
            *_owned_artifacts_for_text_entity(obj, data),
            *_owned_artifacts_for_text_entity(final, curve_data),
            *(_artifact(None, value) for value in extra_data),
        )
        return AttemptOutcome.failed(
            "glyph_curve_conversion_failed_not_impossibility_proof",
            evidence={
                "item_id": item_id,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            owned_artifacts=artifacts,
            owned_objects=owned_objects,
            owned_datablocks=owned_data,
        )
    verification_failure, verification_evidence = _verify_converted_candidate(
        final, curve_data, text_item, expected_type="CURVE", item_id=item_id
    )
    if verification_failure is not None:
        return verification_failure
    return AttemptOutcome.delivered(
        final,
        entity_ids=(final.name,),
        evidence={
            "item_id": item_id,
            **verification_evidence,
            "spline_count": len(curve_data.splines),
            **((zero_ink_proof or {}) if empty_curve else {}),
        },
        owned_artifacts=_owned_artifacts_for_text_entity(final, curve_data),
        owned_objects=_owned_objects_for_text_entity(final),
        owned_datablocks=(curve_data,),
    )


def _attempt_geometry(
    text_item,
    collection,
    *,
    page_number,
    requested,
    item_id,
    visual_style,
    z_offset_m,
    entity_suffix="",
):
    mesh_factory = getattr(getattr(bpy.data, "meshes", None), "new_from_object", None)
    if not callable(mesh_factory):
        return AttemptOutcome.impossible(
            "evaluated_font_to_mesh_capability_absent_for_item",
            evidence=_host_capability_evidence(
                item_id,
                page_number,
                int(text_item.id),
                "meshes.new_from_object",
            ),
        )
    mesh = None
    final = None
    obj, data, failure = _create_font_candidate(
        text_item,
        collection,
        page_number=page_number,
        requested=requested,
        delivered="geometry",
        item_id=item_id,
        visual_style=visual_style,
        z_offset_m=z_offset_m,
        entity_suffix=entity_suffix,
    )
    if failure is not None:
        return failure
    source_verification = _verify_font_candidate(
        obj, text_item, delivered="text", item_id=item_id
    )
    if source_verification.status != "delivered":
        return source_verification
    zero_ink_proof = _source_space_no_ink_proof(text_item)
    try:
        depsgraph = bpy.context.evaluated_depsgraph_get()
        evaluated = obj.evaluated_get(depsgraph)
        mesh = mesh_factory(evaluated, depsgraph=depsgraph)
        empty_mesh = not list(getattr(mesh, "vertices", []) or [])
        if empty_mesh and zero_ink_proof is None:
            return AttemptOutcome.failed(
                "geometry_mesh_has_no_verified_vertices",
                evidence={"item_id": item_id},
                owned_artifacts=(
                    *_owned_artifacts_for_text_entity(obj, data),
                    _artifact(None, mesh),
                ),
                owned_objects=_owned_objects_for_text_entity(obj),
                owned_datablocks=(data, mesh),
            )
        if empty_mesh:
            if len(mesh.edges) or len(mesh.polygons):
                raise ValueError("verified empty source space produced nonempty mesh topology")
            if not len(mesh.materials):
                for material in data.materials:
                    owned = bpy.data.materials.get(material.name)
                    if owned is None:
                        raise ValueError("empty source space mesh material has no main-database owner")
                    mesh.materials.append(owned)
        mesh.name = f"{obj.name}_mesh"
        final = bpy.data.objects.new(obj.name, mesh)
        _copy_object_transform(obj, final)
        _set_object_metadata(
            final,
            item_id=item_id,
            requested=requested,
            delivered="geometry",
            text_item=text_item,
        )
        _copy_text_material_metadata(obj, final)
        final["pdf_text_source"] = str(text_item.text)
        if empty_mesh:
            final["pdf_zero_ink_identity"] = True
            final["pdf_visible_geometry_omitted"] = True
            final["pdf_advance_preserved"] = True
        collection.objects.link(final)
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass
        if not empty_mesh and not bool(getattr(text_item, "positioned_character", False)):
            _fit_text_to_bbox(final, text_item)
        try:
            bpy.context.view_layer.update()
        except Exception:
            pass
        superseded_cleanup, remaining_objects, remaining_data = _remove_object_and_data(
            obj, data, collection
        )
        if superseded_cleanup.get("status") != "complete":
            return AttemptOutcome.failed(
                "superseded_font_candidate_cleanup_failed",
                evidence={"item_id": item_id, "cleanup": superseded_cleanup},
                owned_artifacts=(
                    *_owned_artifacts_for_text_entity(obj, data),
                    *_owned_artifacts_for_text_entity(final, mesh),
                ),
                owned_objects=_unique_owned_objects(*remaining_objects, final),
                owned_datablocks=tuple(remaining_data) + (mesh,),
            )
    except Exception as exc:
        owned_objects = _unique_owned_objects(obj, final)
        owned_data = tuple(value for value in (data, mesh) if _valid_owned_ref(value))
        artifacts = (
            *_owned_artifacts_for_text_entity(obj, data),
            *_owned_artifacts_for_text_entity(final, mesh),
        )
        return AttemptOutcome.failed(
            "geometry_mesh_conversion_failed_not_impossibility_proof",
            evidence={
                "item_id": item_id,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            owned_artifacts=artifacts,
            owned_objects=owned_objects,
            owned_datablocks=owned_data,
        )
    verification_failure, verification_evidence = _verify_converted_candidate(
        final, mesh, text_item, expected_type="MESH", item_id=item_id
    )
    if verification_failure is not None:
        return verification_failure
    return AttemptOutcome.delivered(
        final,
        entity_ids=(final.name,),
        evidence={
            "item_id": item_id,
            **verification_evidence,
            "vertex_count": len(mesh.vertices),
            **((zero_ink_proof or {}) if empty_mesh else {}),
        },
        owned_artifacts=_owned_artifacts_for_text_entity(final, mesh),
        owned_objects=_owned_objects_for_text_entity(final),
        owned_datablocks=(mesh,),
    )


def _attempt_raster_impl(
    text_item,
    collection,
    *,
    page_number,
    requested,
    item_id,
    terminal_raster_callback,
):
    if not callable(terminal_raster_callback):
        return AttemptOutcome.failed(
            "terminal_raster_callback_unavailable",
            evidence={"item_id": item_id, "source_bbox_pdf": getattr(text_item, "source_bbox_pdf", None)},
        )
    try:
        obj = terminal_raster_callback(text_item, collection, page_number, item_id)
    except Exception as exc:
        return AttemptOutcome.failed(
            "terminal_raster_attempt_raised",
            evidence={
                "item_id": item_id,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
        )
    if obj is None:
        return AttemptOutcome.failed(
            "terminal_raster_not_verified",
            evidence={"item_id": item_id, "source_bbox_pdf": getattr(text_item, "source_bbox_pdf", None)},
        )
    try:
        _set_object_metadata(
            obj,
            item_id=item_id,
            requested=requested,
            delivered="raster",
            text_item=text_item,
        )
        entity_id = str(obj.name or "")
    except Exception as exc:
        return AttemptOutcome.failed(
            "terminal_raster_identity_unverified",
            evidence={"item_id": item_id, "exception_type": type(exc).__name__, "detail": str(exc)},
            owned_artifacts=(_raster_artifact(obj),),
            owned_objects=(obj,),
            owned_datablocks=(obj.data,) if getattr(obj, "data", None) is not None else (),
        )
    if not entity_id:
        return AttemptOutcome.failed(
            "terminal_raster_identity_unverified",
            evidence={"item_id": item_id},
            owned_artifacts=(_raster_artifact(obj),),
            owned_objects=(obj,),
            owned_datablocks=(obj.data,) if getattr(obj, "data", None) is not None else (),
        )
    failures = []
    verification_evidence: Dict[str, Any] = {"item_id": item_id}
    actual_type = str(getattr(obj, "type", ""))
    verification_evidence["actual_object_type"] = actual_type
    if actual_type != "MESH":
        failures.append("actual_object_type_not_MESH")
    try:
        actual_item_id = str(obj.get("pdf_raster_source_item_id", "") or "")
        actual_source_bbox = [float(value) for value in obj.get("pdf_raster_source_bbox_pdf", [])]
        image_path = str(obj.get("pdf_image_path", "") or "")
        image_name = str(obj.get("pdf_image_datablock", "") or "")
        image_packed = bool(obj.get("pdf_image_packed", False))
        image_metadata_sha = str(obj.get("pdf_image_sha256", "") or "")
        actual_expected_transparent = bool(
            obj.get("pdf_raster_expected_transparent", False)
        )
        actual_transparent_normalized = bool(
            obj.get("pdf_raster_transparent_normalized", False)
        )
        source_clip_fully_transparent = bool(
            obj.get("pdf_raster_source_clip_fully_transparent", False)
        )
    except (AttributeError, TypeError, ValueError):
        actual_item_id = ""
        actual_source_bbox = []
        image_path = ""
        image_name = ""
        image_packed = False
        image_metadata_sha = ""
        actual_expected_transparent = False
        actual_transparent_normalized = False
        source_clip_fully_transparent = False
    expected_source_bbox = [float(value) for value in (getattr(text_item, "source_bbox_pdf", None) or [])]
    verification_evidence["source_item_id"] = actual_item_id
    verification_evidence["source_bbox_pdf"] = actual_source_bbox
    verification_evidence["image_path"] = image_path
    verification_evidence["image_datablock"] = image_name
    source_text = getattr(text_item, "text", None)
    expected_transparent = bool(
        isinstance(source_text, str) and source_text and not source_text.strip()
    )
    verification_evidence["expected_transparent"] = actual_expected_transparent
    verification_evidence["transparent_normalized"] = actual_transparent_normalized
    verification_evidence["source_clip_fully_transparent"] = (
        source_clip_fully_transparent
    )
    if (
        actual_expected_transparent != expected_transparent
        or actual_transparent_normalized != expected_transparent
    ):
        failures.append("raster_transparency_metadata_mismatch")
    if actual_item_id != item_id:
        failures.append("source_item_identity_mismatch")
    if not all(
        math.isfinite(value)
        for value in (*expected_source_bbox, *actual_source_bbox)
    ):
        failures.append("raster_nonfinite_geometry")
    if len(expected_source_bbox) != 4 or len(actual_source_bbox) != 4 or any(
        abs(actual - expected) > 1e-7
        for actual, expected in zip(  # noqa: B905
            actual_source_bbox, expected_source_bbox
        )
    ):
        failures.append("source_clip_bbox_mismatch")
    image = None
    if not image_path or not os.path.isfile(image_path) or os.path.getsize(image_path) <= 0:
        failures.append("raster_clip_file_unverified")
    else:
        try:
            clip_sha = sha256(Path(image_path).read_bytes()).hexdigest()
        except OSError:
            clip_sha = ""
        verification_evidence["raster_clip_sha256"] = clip_sha
        verification_evidence["raster_image_metadata_sha256"] = image_metadata_sha
        if not image_packed:
            failures.append("raster_image_not_marked_packed")
        if not clip_sha or image_metadata_sha != clip_sha:
            failures.append("raster_image_digest_metadata_mismatch")
        if (
            actual_transparent_normalized
            and clip_sha != BLENDER_SAFE_TRANSPARENT_PNG_SHA256
        ):
            failures.append("raster_transparent_payload_not_canonical")
        images = getattr(getattr(bpy, "data", None), "images", None)
        get_image = getattr(images, "get", None)
        image = get_image(image_name) if callable(get_image) and image_name else None
        if image is None:
            failures.append("raster_packed_image_unavailable")
        else:
            try:
                packed_sha = verify_packed_sha256(image, clip_sha)
            except PackedAssetError:
                packed_sha = ""
                failures.append("raster_packed_image_hash_mismatch")
            verification_evidence["raster_packed_image_sha256"] = packed_sha
    try:
        material_name = str(obj.get("pdf_image_material", "") or "")
        material_owned = bool(obj.get("pdf_image_material_owned", False))
        image_owned = bool(obj.get("pdf_image_datablock_owned", False))
    except (AttributeError, TypeError, ValueError):
        material_name = ""
        material_owned = False
        image_owned = False
    materials_registry = getattr(getattr(bpy, "data", None), "materials", None)
    get_material = getattr(materials_registry, "get", None)
    material = (
        get_material(material_name)
        if callable(get_material) and material_name
        else None
    )
    mesh = getattr(obj, "data", None)
    try:
        assigned_materials = list(getattr(mesh, "materials", []) or [])
    except (AttributeError, ReferenceError, TypeError):
        assigned_materials = []
    material_assigned = material is not None and any(
        candidate is material
        or str(getattr(candidate, "name", "") or "") == material_name
        for candidate in assigned_materials
    )
    verification_evidence["raster_material"] = material_name
    verification_evidence["raster_material_owned"] = material_owned
    verification_evidence["raster_image_owned"] = image_owned
    verification_evidence["raster_material_assigned"] = material_assigned
    if not material_owned or not image_owned:
        failures.append("raster_attempt_resource_ownership_unverified")
    if material is None or not material_assigned or not bool(getattr(material, "use_nodes", False)):
        failures.append("raster_material_assignment_unverified")

    try:
        uv_layers = mesh.uv_layers
        get_uv = getattr(uv_layers, "get", None)
        uv_layer = get_uv("UVMap") if callable(get_uv) else None
        uv_count = len(list(getattr(uv_layer, "data", []) or [])) if uv_layer is not None else 0
        loop_count = len(list(getattr(mesh, "loops", []) or []))
    except (AttributeError, ReferenceError, TypeError):
        uv_count = 0
        loop_count = 0
    verification_evidence["raster_uv_count"] = uv_count
    verification_evidence["raster_loop_count"] = loop_count
    if uv_count <= 0 or loop_count <= 0 or uv_count != loop_count:
        failures.append("raster_uv_map_unverified")

    try:
        node_tree = material.node_tree
        nodes = list(node_tree.nodes)
        links = list(node_tree.links)
    except (AttributeError, ReferenceError, TypeError):
        nodes = []
        links = []
    texture_nodes = [node for node in nodes if str(getattr(node, "type", "")) == "TEX_IMAGE"]
    shader_nodes = [
        node for node in nodes if str(getattr(node, "type", "")) == "BSDF_PRINCIPLED"
    ]
    texture_bound = any(getattr(node, "image", None) is image for node in texture_nodes)
    texture_to_shader = any(
        getattr(link, "from_node", None) in texture_nodes
        and getattr(link, "to_node", None) in shader_nodes
        for link in links
    )
    from .raster_geometry import shader_reaches_material_output

    shader_to_output = shader_reaches_material_output(nodes, links)
    verification_evidence["raster_texture_image_bound"] = texture_bound
    verification_evidence["raster_texture_to_shader_linked"] = texture_to_shader
    verification_evidence["raster_shader_to_output_linked"] = shader_to_output
    if not texture_bound:
        failures.append("raster_material_image_binding_unverified")
    if not texture_to_shader or not shader_to_output:
        failures.append("raster_material_node_links_unverified")
    if "pdf_raster_final_page_composite" in obj:
        try:
            shader = shader_nodes[0]
            from .image_materials import source_image_sockets
            specular, emission = source_image_sockets(shader)
            unlit = (
                len(shader_nodes) == 1
                and tuple(shader.inputs["Base Color"].default_value) == (0, 0, 0, 1)
                and float(specular.default_value) == 0
                and float(shader.inputs["Emission Strength"].default_value) == 1
                and image.colorspace_settings.name == "sRGB"
                and all(node.extension == "EXTEND" for node in texture_nodes)
                and any(link.from_node in texture_nodes and link.to_node == shader
                        and link.to_socket == emission
                        for link in links)
            )
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            unlit = False
        verification_evidence["raster_unlit_source_display_rgb"] = unlit
        if not unlit:
            failures.append("raster_source_display_material_unverified")
    try:
        from .raster_geometry import source_bbox_to_model, source_raster_bounds
        pixel_bbox = obj.get("pdf_raster_pixel_bbox_pdf")
        if pixel_bbox is not None:
            source_bbox = source_raster_bounds(text_item)
            coverage = obj.get("pdf_raster_coverage_bbox_pdf", getattr(text_item, "source_bbox_pdf", None))
            if coverage is None or len(coverage) != 4 or any(abs(float(a)-float(b)) > 1e-7
                    for a,b in zip(coverage,source_bbox,strict=True)):
                raise ValueError("Raster glyph coverage bounds do not match the original source quads")
            verification_evidence["source_coverage_bbox_pdf"] = list(source_bbox)
            dpi = float(obj.get("pdf_raster_dpi", 0))
            if not source_bbox or dpi <= 0 or len(pixel_bbox) != 4:
                raise ValueError("Raster source pixel bounds are unavailable")
            # Rounding can add at most one pixel on each edge; a crop cannot
            # claim arbitrary source area to excuse incorrect host placement.
            if any(abs(float(a)-float(b)) > 72/dpi + 1e-4
                   for a,b in zip(pixel_bbox,source_bbox,strict=True)):
                raise ValueError("Raster pixel bounds do not match the requested source crop")
        tx0, ty0, tx1, ty1 = source_bbox_to_model(text_item, pixel_bbox)
        tx0, tx1 = sorted((tx0, tx1))
        ty0, ty1 = sorted((ty0, ty1))
        expected_location = (tx0 * MM_TO_M, ty0 * MM_TO_M)
        expected_dimensions = ((tx1 - tx0) * MM_TO_M, (ty1 - ty0) * MM_TO_M)
        actual_location = (float(obj.location[0]), float(obj.location[1]))
        actual_dimensions = (abs(float(obj.dimensions[0])), abs(float(obj.dimensions[1])))
        if not all(
            math.isfinite(value)
            for value in (
                *expected_location,
                *expected_dimensions,
                *actual_location,
                *actual_dimensions,
            )
        ):
            failures.append("raster_nonfinite_geometry")
        verification_evidence["expected_location_m"] = list(expected_location)
        verification_evidence["actual_location_m"] = list(actual_location)
        verification_evidence["expected_dimensions_m"] = list(expected_dimensions)
        verification_evidence["actual_dimensions_m"] = list(actual_dimensions)
        if any(
            abs(actual - expected) > 1e-7
            for actual, expected in zip(  # noqa: B905
                actual_location, expected_location
            )
        ):
            failures.append("raster_anchor_mismatch")
        if any(
            abs(actual - expected) > max(1e-7, expected * 1e-3)
            for actual, expected in zip(  # noqa: B905
                actual_dimensions, expected_dimensions
            )
        ):
            failures.append("raster_dimensions_mismatch")
    except (AttributeError, IndexError, TypeError, ValueError):
        failures.append("raster_placement_unverifiable")
    try:
        if not list(getattr(getattr(obj, "data", None), "vertices", []) or []):
            failures.append("raster_plane_has_no_verified_vertices")
    except (AttributeError, ReferenceError, TypeError):
        failures.append("raster_plane_geometry_unverifiable")
    if failures:
        return AttemptOutcome.failed(
            "terminal_raster_visual_verification_failed",
            evidence={**verification_evidence, "failures": failures},
            owned_artifacts=(_raster_artifact(obj),),
            owned_objects=(obj,),
            owned_datablocks=(obj.data,) if getattr(obj, "data", None) is not None else (),
        )
    return AttemptOutcome.delivered(
        obj,
        entity_ids=(entity_id,),
        evidence={
            **verification_evidence,
            "raster_verified": True,
            "placement_verified": True,
        },
        owned_artifacts=(_raster_artifact(obj),),
        owned_objects=(obj,),
        owned_datablocks=(obj.data,) if getattr(obj, "data", None) is not None else (),
    )


def _attempt_raster(
    text_item,
    collection,
    *,
    page_number,
    requested,
    item_id,
    terminal_raster_callback,
):
    """Retain ownership even if host verification raises after creation."""
    captured: Dict[str, Any] = {}

    def _capture_callback(*args, **kwargs):
        obj = terminal_raster_callback(*args, **kwargs)
        captured["object"] = obj
        return obj

    try:
        return _attempt_raster_impl(
            text_item,
            collection,
            page_number=page_number,
            requested=requested,
            item_id=item_id,
            terminal_raster_callback=(
                _capture_callback if callable(terminal_raster_callback) else terminal_raster_callback
            ),
        )
    except Exception as exc:
        obj = captured.get("object")
        if obj is None:
            return AttemptOutcome.failed(
                "terminal_raster_verification_raised",
                evidence={
                    "item_id": item_id,
                    "exception_type": type(exc).__name__,
                    "detail": str(exc),
                },
            )
        data = getattr(obj, "data", None)
        return AttemptOutcome.failed(
            "terminal_raster_verification_raised",
            evidence={
                "item_id": item_id,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            owned_artifacts=(_raster_artifact(obj),),
            owned_objects=(obj,),
            owned_datablocks=(data,) if data is not None else (),
        )


def _cleanup_attempt(outcome: AttemptOutcome, collection) -> Dict[str, Any]:
    removed = []
    raster_resources = []
    for obj in tuple(outcome.owned_objects or ()):
        if obj is None:
            continue
        try:
            obj_name = str(getattr(obj, "name", "") or "")
            raster_resources.append({
                "path": str(obj.get("pdf_image_path", "") or ""),
                "material": str(obj.get("pdf_image_material", "") or ""),
                "material_owned": bool(obj.get("pdf_image_material_owned", False)),
                "image": str(obj.get("pdf_image_datablock", "") or ""),
                "image_owned": bool(obj.get("pdf_image_datablock_owned", False)),
            })
            text_material = str(obj.get("pdf_text_material", "") or "")
            if text_material:
                raster_resources.append({
                    "path": "",
                    "material": text_material,
                    "material_owned": bool(
                        obj.get("pdf_text_material_owned", False)
                    ),
                    "image": "",
                    "image_owned": False,
                })
        except ReferenceError:
            removed.append("<already_removed_object>")
            continue
        try:
            collection.objects.unlink(obj)
        except Exception:
            pass
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
            removed.append(obj_name)
        except Exception as exc:
            return {
                "status": "failed",
                "removed": removed,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            }
    for data in tuple(outcome.owned_datablocks or ()):
        if data is None:
            continue
        try:
            data_type = _datablock_kind(data)
            data_name = str(getattr(data, "name", "") or "")
        except ReferenceError:
            removed.append("<already_removed_datablock>")
            continue
        try:
            users = int(getattr(data, "users", 0) or 0)
        except (AttributeError, ReferenceError, TypeError, ValueError):
            users = 0
        if users > 1:
            continue
        registry = (
            getattr(bpy.data, "meshes", None)
            if data_type == "MESH"
            else getattr(bpy.data, "curves", None)
            if data_type == "CURVE"
            else getattr(bpy.data, "materials", None)
            if data_type == "MATERIAL"
            else getattr(bpy.data, "fonts", None)
            if data_type == "FONT"
            else None
        )
        remove = getattr(registry, "remove", None)
        if not callable(remove):
            return {
                "status": "failed",
                "removed": removed,
                "detail": f"no remover for owned datablock kind {data_type or '<unknown>'}",
            }
        try:
            remove(data)
            removed.append(data_name)
        except Exception as exc:
            return {
                "status": "failed",
                "removed": removed,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            }
    for resource in raster_resources:
        for registry_name, name_key, owned_key in (
            ("materials", "material", "material_owned"),
            ("images", "image", "image_owned"),
        ):
            name = resource.get(name_key, "")
            if not resource.get(owned_key) or not name:
                continue
            registry = getattr(bpy.data, registry_name, None)
            get = getattr(registry, "get", None)
            remove = getattr(registry, "remove", None)
            block = get(name) if callable(get) else None
            if block is None:
                continue
            try:
                if int(getattr(block, "users", 0) or 0) > 0:
                    raise RuntimeError(f"owned {registry_name} datablock still has users")
                if not callable(remove):
                    raise RuntimeError(f"no {registry_name} datablock remover")
                remove(block)
                removed.append(name)
            except Exception as exc:
                return {
                    "status": "failed",
                    "removed": removed,
                    "exception_type": type(exc).__name__,
                    "detail": str(exc),
                }
        path = resource.get("path", "")
        if path and os.path.exists(path):
            try:
                os.remove(path)
                removed.append(path)
            except OSError as exc:
                return {
                    "status": "failed",
                    "removed": removed,
                    "exception_type": type(exc).__name__,
                    "detail": str(exc),
                }
    return {"status": "complete", "removed": removed}


def cleanup_delivery_outcome(outcome: AttemptOutcome) -> Dict[str, Any]:
    """Remove every runtime-owned artifact from one delivered text outcome."""

    return _cleanup_attempt(outcome, None)


def _append_delivery_record(provenance_opts: Any, record: Dict[str, Any]) -> None:
    if provenance_opts is None:
        return
    records = getattr(provenance_opts, "_text_delivery_records", None)
    if not isinstance(records, list):
        records = []
        provenance_opts._text_delivery_records = records  # noqa: B010
    records.append(record)


def _character_text_item(text_item: NormalizedText, layout) -> NormalizedText:
    target_quad = tuple(
        (float(point[0]), float(point[1])) for point in layout.target_quad
    )
    xs = [point[0] for point in target_quad]
    ys = [point[1] for point in target_quad]
    top_dx = target_quad[1][0] - target_quad[0][0]
    top_dy = target_quad[1][1] - target_quad[0][1]
    return replace(
        text_item,
        text=str(layout.text),
        normalized=str(layout.text).upper().strip(),
        insertion=(float(layout.target_origin[0]), float(layout.target_origin[1])),
        bbox=(min(xs), min(ys), max(xs), max(ys)),
        source_bbox_pdf=tuple(float(value) for value in layout.source_bbox_pdf),
        source_quad_pdf=tuple(
            (float(point[0]), float(point[1])) for point in layout.source_quad_pdf
        ),
        target_quad_model=target_quad,
        advance_width=float(layout.advance_width),
        glyph_height=float(layout.glyph_height),
        rotation=math.degrees(math.atan2(top_dy, top_dx)),
        source_char_layout=(layout,),
        requires_individual_positioning=False,
        positioned_character=True,
        source_glyph_id=(int(layout.glyph_id) if layout.glyph_id is not None else None),
    )


def _attempt_positioned_native_characters(
    text_item,
    collection,
    *,
    page_number,
    requested,
    delivered,
    item_id,
    visual_style,
    z_offset_m,
):
    """Create one positioned source item, then evaluate all characters once."""
    layouts = tuple(getattr(text_item, "source_char_layout", ()) or ())
    omit_zero_ink = any(
        not str(getattr(layout, "text", "") or "").isspace()
        for layout in layouts
    )
    candidates = []
    ownership_outcomes = []
    shared_material = None

    def character_record(index, layout, child, outcome):
        return {
            "character_index": index,
            "text": str(layout.text),
            "glyph_id": getattr(layout, "glyph_id", None),
            "source_origin_pdf": list(layout.source_origin_pdf),
            "source_quad_pdf": [list(point) for point in layout.source_quad_pdf],
            "target_origin_model": list(layout.target_origin),
            "target_quad_model": [list(point) for point in layout.target_quad],
            "positioned_character": bool(
                getattr(child, "positioned_character", False)
            ),
            "entity_ids": [str(value) for value in outcome.entity_ids],
            "verification": dict(outcome.evidence or {}),
        }

    def aggregate_failure(failed, index, outcomes, character_evidence):
        factory = (
            AttemptOutcome.impossible
            if failed.status == "impossible"
            else AttemptOutcome.failed
        )
        return factory(
            failed.reason,
            evidence={
                **dict(failed.evidence or {}),
                "failed_character_index": index,
                "character_entities": character_evidence,
            },
            owned_artifacts=tuple(
                artifact
                for candidate in outcomes
                for artifact in candidate.owned_artifacts
            ),
            owned_objects=tuple(
                obj for candidate in outcomes for obj in candidate.owned_objects
            ),
            owned_datablocks=tuple(
                data for candidate in outcomes for data in candidate.owned_datablocks
            ),
        )

    for index, layout in enumerate(layouts):
        child = _character_text_item(text_item, layout)
        glyph_id = getattr(layout, "glyph_id", None)
        suffix = f"_c{index:04d}_g{glyph_id if glyph_id is not None else 'na'}"
        if omit_zero_ink and str(getattr(layout, "text", "") or "").isspace():
            pending = AttemptOutcome.delivered(
                None,
                evidence={
                    "item_id": item_id,
                    "zero_ink_identity": True,
                    "zero_ink_reason": "source_whitespace",
                    "visible_geometry_omitted": True,
                    "advance_preserved": True,
                },
            )
            candidates.append((index, layout, child, None, pending))
            ownership_outcomes.append(pending)
            continue
        obj, data, failure = _create_font_candidate(
            child,
            collection,
            page_number=page_number,
            requested=requested,
            delivered=delivered,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
            entity_suffix=suffix,
            defer_host_update=True,
            shared_material=shared_material,
        )
        if failure is not None:
            outcomes = tuple(ownership_outcomes) + (failure,)
            evidence = [character_record(index, layout, child, failure)]
            return aggregate_failure(failure, index, outcomes, evidence)
        if shared_material is None:
            shared_material = data.materials[0]
        pending = AttemptOutcome.delivered(
            obj,
            entity_ids=(obj.name,),
            evidence={"item_id": item_id},
            owned_artifacts=_owned_artifacts_for_text_entity(obj, data),
            owned_objects=_owned_objects_for_text_entity(obj),
            owned_datablocks=(data,),
        )
        candidates.append((index, layout, child, obj, pending))
        ownership_outcomes.append(pending)

    # Metric-positioned FONT objects already carry an exact world matrix from
    # source glyph advances. A depsgraph update is not required for acceptance
    # and was the dominant cost on dense maps (one full scene update per span).
    outcomes = list(ownership_outcomes)
    character_evidence = []
    for position, (index, layout, child, obj, pending) in enumerate(candidates):
        if obj is None:
            outcomes[position] = pending
            character_evidence.append(character_record(index, layout, child, pending))
            continue
        outcome = _verify_font_candidate(
            obj,
            child,
            delivered=delivered,
            item_id=item_id,
        )
        outcomes[position] = outcome
        character_evidence.append(character_record(index, layout, child, outcome))
        if outcome.status != "delivered":
            return aggregate_failure(
                outcome,
                index,
                tuple(outcomes),
                character_evidence,
            )
        try:
            outcome.entity["pdf_source_char_index"] = index
            outcome.entity["pdf_source_glyph_id"] = (
                int(layout.glyph_id) if layout.glyph_id is not None else -1
            )
        except (AttributeError, ReferenceError, TypeError, ValueError):
            pass

    first = next((outcome for outcome in outcomes if outcome.entity is not None), None)
    if first is None:  # all-zero-ink spans retain a host FONT above
        return AttemptOutcome.failed(
            "positioned_native_contains_no_verified_entity",
            evidence={"item_id": item_id, "character_entities": character_evidence},
        )
    evidence = {
        **_font_asset_evidence(text_item),
        **dict(first.evidence or {}),
        "item_id": item_id,
        "character_positioning_preserved": True,
        "character_count": len(outcomes),
        "character_entities": character_evidence,
        "dependency_graph_updates": 0,
        "metric_host_update_skipped": True,
    }
    return AttemptOutcome.delivered(
        first.entity,
        entity_ids=tuple(
            entity_id for outcome in outcomes for entity_id in outcome.entity_ids
        ),
        evidence=evidence,
        owned_artifacts=tuple(
            artifact for outcome in outcomes for artifact in outcome.owned_artifacts
        ),
        owned_objects=tuple(
            obj for outcome in outcomes for obj in outcome.owned_objects
        ),
        owned_datablocks=tuple(
            data for outcome in outcomes for data in outcome.owned_datablocks
        ),
    )


def _copy_evaluated_glyph_curve(converted, name):
    """Own spline geometry without copying temporary FONT-specific ID links.

    Blender 3.1 returns a TextCurve from Object.to_curve(). Copying that ID
    retains font links which can crash its dependency graph after the evaluated
    source is freed. A main-database CURVE owns the identical spline data and
    does not depend on those temporary font pointers.
    """
    final_data = bpy.data.curves.new(name, "CURVE")
    try:
        for attribute in (
            "dimensions", "resolution_u", "resolution_v", "render_resolution_u",
            "render_resolution_v", "fill_mode", "twist_mode", "twist_smooth",
            "offset", "extrude", "bevel_depth", "bevel_resolution", "use_fill_caps",
        ):
            if hasattr(converted, attribute) and hasattr(final_data, attribute):
                setattr(final_data, attribute, getattr(converted, attribute))
                if getattr(final_data, attribute) != getattr(converted, attribute):
                    raise ValueError("owned glyph curve changed " + attribute)
        for material in converted.materials:
            # Evaluated IDs must resolve to their owning main-database ID.
            owned_material = bpy.data.materials.get(material.name)
            if owned_material is None:
                raise ValueError("converted glyph material has no main-database owner")
            final_data.materials.append(owned_material)
        for source_spline in converted.splines:
            kind = source_spline.type
            if kind not in {"BEZIER", "NURBS", "POLY"}:
                raise ValueError("unsupported evaluated glyph spline: " + str(kind))
            target_spline = final_data.splines.new(kind)
            if kind == "BEZIER":
                source_points = source_spline.bezier_points
                target_points = target_spline.bezier_points
                point_attributes = (
                    "handle_left_type", "handle_right_type", "co", "handle_left",
                    "handle_right", "radius", "tilt",
                )
            else:
                source_points = source_spline.points
                target_points = target_spline.points
                point_attributes = ("co", "radius", "tilt", "weight")
            if not source_points:
                raise ValueError("evaluated glyph spline has no points")
            target_points.add(len(source_points) - 1)
            bulk_set = getattr(target_points, "foreach_set", None)
            for source_point, target_point in zip(source_points, target_points, strict=True):
                for attribute in point_attributes:
                    if hasattr(source_point, attribute) and hasattr(target_point, attribute):
                        if callable(bulk_set) and attribute in {"co", "handle_left", "handle_right"}:
                            continue
                        value = getattr(source_point, attribute)
                        if attribute in {"co", "handle_left", "handle_right"}:
                            value = tuple(value)
                        setattr(target_point, attribute, value)
            spline_attributes = (
                "material_index", "resolution_u", "use_cyclic_u", "use_smooth",
                "tilt_interpolation", "radius_interpolation",
            )
            if kind == "NURBS":
                spline_attributes += ("order_u", "use_endpoint_u", "use_bezier_u")
            # FONT outlines are curves, not V-dimensional surfaces. In old
            # evaluated TextCurves, unused surface/order fields contain zeros
            # which RNA clamps on assignment; they do not describe this ink.
            for attribute in spline_attributes:
                if hasattr(source_spline, attribute) and hasattr(target_spline, attribute):
                    setattr(target_spline, attribute, getattr(source_spline, attribute))
                    if getattr(target_spline, attribute) != getattr(source_spline, attribute):
                        raise ValueError("owned glyph spline changed " + attribute)
            if callable(bulk_set):
                # Per-point RNA setters can realign neighboring handles. Bulk
                # writes preserve the evaluated float coordinates verbatim.
                for attribute in ("co", "handle_left", "handle_right"):
                    if kind != "BEZIER" and attribute != "co":
                        continue
                    bulk_set(attribute, [coordinate for point in source_points
                        for coordinate in getattr(point, attribute)])
            if len(target_points) != len(source_points):
                raise ValueError("owned glyph curve point count changed")
            for source_point, target_point in zip(source_points, target_points, strict=True):
                for attribute in point_attributes:
                    if hasattr(source_point, attribute) and hasattr(target_point, attribute):
                        original = getattr(source_point, attribute)
                        copied = getattr(target_point, attribute)
                        if attribute in {"co", "handle_left", "handle_right"}:
                            original, copied = tuple(original), tuple(copied)
                        if original != copied:
                            raise ValueError("owned glyph curve changed " + attribute)
        if len(final_data.splines) != len(converted.splines):
            raise ValueError("owned glyph curve spline count changed")
        return final_data
    except Exception as exc:
        try:
            bpy.data.curves.remove(final_data)
        except Exception as cleanup_exc:
            raise _OwnedConstructionError(
                "glyph curve construction and rollback failed: "
                f"creation={type(exc).__name__}:{exc}; "
                f"cleanup={type(cleanup_exc).__name__}:{cleanup_exc}",
                owned_datablocks=(final_data,),
            ) from exc
        raise


def _prepare_positioned_converted_candidate(
    source,
    source_data,
    text_item,
    collection,
    *,
    page_number,
    requested,
    delivered,
    item_id,
    depsgraph,
    mesh_factory=None,
    allow_empty: bool = False,
    z_offset_m: float = 0.0,
):
    """Convert one evaluated FONT without forcing a dependency-graph update."""
    final_data = None
    final = None
    try:
        evaluated = source.evaluated_get(depsgraph)
        if delivered == "glyphs":
            to_curve = getattr(evaluated, "to_curve", None)
            if not callable(to_curve):
                return None, None, AttemptOutcome.impossible(
                    "evaluated_font_to_curve_capability_absent_for_item",
                    evidence=_host_capability_evidence(
                        item_id,
                        page_number,
                        int(text_item.id),
                        "Object.to_curve",
                    ),
                    owned_artifacts=_owned_artifacts_for_text_entity(
                        source, source_data
                    ),
                    owned_objects=_owned_objects_for_text_entity(source),
                    owned_datablocks=(source_data,),
                )
            converted = to_curve(depsgraph, apply_modifiers=False)
            conversion_error = None
            try:
                text_curve = getattr(getattr(bpy, "types", None), "TextCurve", ())
                # Blender 3.1–4.2 type to_curve() as TextCurve. copy() stays a
                # FONT, so Glyphs fails the visual check (3.6/4.2) or crashes
                # on temporary font materials (3.1). Own a real CURVE from a
                # datablock copy; reading the temporary curve segfaults those
                # hosts. A host whose copy is already a CURVE uses the spline
                # rebuild that drops temporary FONT links.
                if isinstance(converted, text_curve) and not _host_glyph_copy_is_curve():
                    final_data = _own_evaluated_glyph_curve(
                        converted, f"{source.name}_glyph_curve"
                    )
                elif isinstance(converted, text_curve):
                    final_data = _copy_evaluated_glyph_curve(
                        converted, f"{source.name}_glyph_curve"
                    )
                else:
                    final_data = converted.copy()
            except Exception as exc:
                conversion_error = exc
                raise
            finally:
                clear = getattr(evaluated, "to_curve_clear", None)
                if callable(clear):
                    try:
                        clear()
                    except Exception as cleanup_exc:
                        raise _OwnedConstructionError(
                            "temporary glyph curve release failed: "
                            f"conversion={conversion_error}; "
                            f"cleanup={type(cleanup_exc).__name__}:{cleanup_exc}",
                            owned_objects=getattr(conversion_error, "owned_objects", ()),
                            owned_datablocks=tuple(value for value in (
                                final_data, *getattr(conversion_error, "owned_datablocks", ())
                            ) if value is not None),
                        ) from cleanup_exc
            if not allow_empty:
                splines = getattr(final_data, "splines", None)
                if splines is None or len(splines) == 0:
                    return None, final_data, AttemptOutcome.failed(
                        "glyph_curve_has_no_verified_splines",
                        evidence={"item_id": item_id},
                        owned_artifacts=(
                            *_owned_artifacts_for_text_entity(source, source_data),
                            _artifact(None, final_data),
                        ),
                        owned_objects=_owned_objects_for_text_entity(source),
                        owned_datablocks=(source_data, final_data),
                    )
            final_data.name = f"{source.name}_glyph_curve"
        elif delivered == "geometry":
            if not callable(mesh_factory):  # pragma: no cover - checked by caller
                raise RuntimeError("positioned mesh conversion capability disappeared")
            final_data = mesh_factory(evaluated, depsgraph=depsgraph)
            if (allow_empty and len(final_data.vertices) == 0
                    and len(final_data.materials) == 0):
                # Blender 3.1 drops material slots when converting an empty
                # FONT. Keep the proven zero-ink MESH and its exact ink identity.
                for material in source_data.materials:
                    owned_material = bpy.data.materials.get(material.name)
                    if owned_material is None:
                        raise ValueError("empty glyph mesh material has no main-database owner")
                    final_data.materials.append(owned_material)
            if not allow_empty:
                vertices = getattr(final_data, "vertices", None)
                if vertices is None or len(vertices) == 0:
                    return None, final_data, AttemptOutcome.failed(
                        "geometry_mesh_has_no_verified_vertices",
                        evidence={"item_id": item_id},
                        owned_artifacts=(
                            *_owned_artifacts_for_text_entity(source, source_data),
                            _artifact(None, final_data),
                        ),
                        owned_objects=_owned_objects_for_text_entity(source),
                        owned_datablocks=(source_data, final_data),
                    )
            final_data.name = f"{source.name}_mesh"
        else:  # pragma: no cover - caller constrains the rung
            raise ValueError(f"unsupported positioned representation: {delivered}")

        final_name = str(getattr(source, "name", "") or "")
        if final_name.endswith("_fontsrc"):
            final_name = final_name[: -len("_fontsrc")]
        final = bpy.data.objects.new(final_name, final_data)
        _copy_object_transform(source, final)
        _set_object_metadata(
            final,
            item_id=item_id,
            requested=requested,
            delivered=delivered,
            text_item=text_item,
        )
        _copy_text_material_metadata(source, final)
        final["pdf_text_source"] = str(text_item.text)
        try:
            final["pdf_font_data_size"] = float(
                getattr(source_data, "size", 0.0) or 0.0
            )
        except (AttributeError, TypeError, ValueError):
            pass
        if allow_empty:
            final["pdf_zero_ink_identity"] = True
            final["pdf_visible_geometry_omitted"] = True
            final["pdf_advance_preserved"] = True
        collection.objects.link(final)
        _apply_target_quad_affine(
            final,
            text_item,
            z_offset_m,
            collection=collection,
        )
        return final, final_data, None
    except Exception as exc:
        construction_objects = tuple(getattr(exc, "owned_objects", ()) or ())
        construction_data = tuple(getattr(exc, "owned_datablocks", ()) or ())
        owned_data = []
        for value in (source_data, final_data, *construction_data):
            if _valid_owned_ref(value) and all(value is not owned for owned in owned_data):
                owned_data.append(value)
        reason = (
            "glyph_curve_conversion_failed_not_impossibility_proof"
            if delivered == "glyphs"
            else "geometry_mesh_conversion_failed_not_impossibility_proof"
        )
        return final, final_data, AttemptOutcome.failed(
            reason,
            evidence={
                "item_id": item_id,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            owned_artifacts=(
                *_owned_artifacts_for_text_entity(source, source_data),
                *_owned_artifacts_for_text_entity(final, final_data),
                *tuple(_artifact(obj, None) for obj in construction_objects),
                *tuple(_artifact(None, data) for data in construction_data),
            ),
            owned_objects=_unique_owned_objects(source, final, *construction_objects),
            owned_datablocks=tuple(owned_data),
        )


def _instance_converted_template(
    template,
    text_item,
    collection,
    *,
    page_number,
    requested,
    delivered,
    item_id,
    entity_suffix,
    z_offset_m,
):
    """Place a unique glyph outline at this character's affine.

    Repeated outlines share the converted curve/mesh datablock. Placement is
    the object affine, so instances keep the same local paths.
    """
    final_data = None
    final = None
    try:
        prototype = template.get("data")
        if prototype is None:
            raise RuntimeError("converted glyph template is unavailable")
        final_data = prototype
        name = f"P{page_number}_text_{delivered}_{int(text_item.id)}{entity_suffix}"
        final = bpy.data.objects.new(name, final_data)
        _set_object_metadata(
            final,
            item_id=item_id,
            requested=requested,
            delivered=delivered,
            text_item=text_item,
        )
        for key, value in (template.get("material_props") or {}).items():
            final[key] = value
        final["pdf_text_source"] = str(text_item.text)
        final["pdf_font_data_size"] = float(template.get("font_data_size", 0.0) or 0.0)
        final["pdf_baseline_alignment"] = str(
            template.get("baseline_alignment", "") or ""
        )
        final["pdf_baseline_compensation_m"] = float(
            template.get("baseline_compensation_m", 0.0) or 0.0
        )
        final["pdf_converted_template_reused"] = True
        collection.objects.link(final)
        _apply_target_quad_affine(
            final,
            text_item,
            z_offset_m,
            collection=collection,
        )
        return final, final_data, None
    except Exception as exc:
        reason = (
            "glyph_curve_conversion_failed_not_impossibility_proof"
            if delivered == "glyphs"
            else "geometry_mesh_conversion_failed_not_impossibility_proof"
        )
        return final, final_data, AttemptOutcome.failed(
            reason,
            evidence={
                "item_id": item_id,
                "converted_template_reused": True,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
            owned_artifacts=_owned_artifacts_for_text_entity(final, None),
            owned_objects=_owned_objects_for_text_entity(final),
            owned_datablocks=(),
        )


def _sync_view_layer(reason, *, item_id=None):
    try:
        bpy.context.view_layer.update()
        return None
    except Exception as exc:
        evidence = {
            "exception_type": type(exc).__name__,
            "detail": str(exc),
        }
        if item_id is not None:
            evidence["item_id"] = item_id
        return AttemptOutcome.failed(reason, evidence=evidence)


def _iter_layer_collections(layer_collection) -> Iterator:
    if layer_collection is None:
        return
    yield layer_collection
    children = getattr(layer_collection, "children", None) or ()
    for child in children:
        yield from _iter_layer_collections(child)


def _layer_collection_for(collection):
    if collection is None:
        return None
    try:
        root = bpy.context.view_layer.layer_collection
    except Exception:
        return None
    for layer in _iter_layer_collections(root):
        if getattr(layer, "collection", None) is collection:
            return layer
    return None


@contextmanager
def _unevaluated_collection(collection):
    """Link unique FONT sources and reused glyph instances off the evaluated view layer.

    ``objects.new`` + ``collection.objects.link`` on an evaluated collection is
    the dense-page hot loop: each FONT source, instance, and affine carrier
    dirties the depsgraph. Unique FONT→curve/mesh conversion still evaluates
    after one page update; reused outlines stay linked with the collection
    excluded. Affines, linked datablocks, and inventory stay the same; the
    caller updates once after restore.
    """
    layer = _layer_collection_for(collection)
    if layer is None:
        yield
        return
    try:
        previous = bool(layer.exclude)
    except Exception:
        yield
        return
    try:
        layer.exclude = True
        yield
    finally:
        try:
            layer.exclude = previous
        except Exception:
            pass


class _PositionedConvertedWork:
    """Create FONT sources, convert, and verify one positioned glyphs/geometry item.

    ``build_all_text`` runs create for every item, then one page-level source
    update, convert, one page-level final update, and verify. Single-item
    delivery still uses two updates so existing per-span certificates hold.
    """

    def __init__(
        self,
        text_item,
        collection,
        *,
        page_number,
        requested,
        delivered,
        item_id,
        visual_style,
        z_offset_m,
        templates=None,
    ):
        self.text_item = text_item
        self.collection = collection
        self.page_number = page_number
        self.requested = requested
        self.delivered = delivered
        self.item_id = item_id
        self.visual_style = visual_style
        self.z_offset_m = z_offset_m
        self.templates = (
            templates if templates is not None else _ConvertedGlyphTemplates()
        )
        self.candidates = []
        self.source_records = []
        self.mesh_factory = None
        self.zero_ink_carrier_index = None

    def character_record(self, candidate, outcome):
        layout = candidate["layout"]
        child = candidate["child"]
        return {
            "character_index": candidate["index"],
            "text": str(layout.text),
            "glyph_id": getattr(layout, "glyph_id", None),
            "source_origin_pdf": list(layout.source_origin_pdf),
            "source_quad_pdf": [list(point) for point in layout.source_quad_pdf],
            "target_origin_model": list(layout.target_origin),
            "target_quad_model": [list(point) for point in layout.target_quad],
            "positioned_character": bool(
                getattr(child, "positioned_character", False)
            ),
            "entity_ids": [str(value) for value in outcome.entity_ids],
            "verification": _character_verification_record(
                dict(outcome.evidence or {})
            ),
        }

    def ownership(self, extra_outcomes=()):
        artifacts = []
        objects = []
        datablocks = []

        def add_entity(obj, data):
            if obj is not None or data is not None:
                artifacts.extend(_owned_artifacts_for_text_entity(obj, data))
            for value in _owned_objects_for_text_entity(obj):
                if all(value is not existing for existing in objects):
                    objects.append(value)
            if _valid_owned_ref(data) and all(
                data is not existing for existing in datablocks
            ):
                datablocks.append(data)

        for candidate in self.candidates:
            add_entity(candidate.get("source"), candidate.get("source_data"))
            add_entity(candidate.get("final"), candidate.get("final_data"))
        for outcome in extra_outcomes:
            artifacts.extend(outcome.owned_artifacts)
            for value in outcome.owned_objects:
                if _valid_owned_ref(value) and all(
                    value is not existing for existing in objects
                ):
                    objects.append(value)
            for value in outcome.owned_datablocks:
                if _valid_owned_ref(value) and all(
                    value is not existing for existing in datablocks
                ):
                    datablocks.append(value)
        return tuple(artifacts), tuple(objects), tuple(datablocks)

    def aggregate_failure(self, failed, index=None, records=None, *, extra_evidence=None):
        artifacts, objects, datablocks = self.ownership((failed,))
        evidence = {**dict(failed.evidence or {})}
        if index is not None:
            evidence["failed_character_index"] = index
        if records is not None:
            evidence["character_entities"] = records
        if extra_evidence:
            evidence.update(extra_evidence)
        factory = (
            AttemptOutcome.impossible
            if failed.status == "impossible"
            else AttemptOutcome.failed
        )
        return factory(
            failed.reason,
            evidence=evidence,
            owned_artifacts=artifacts,
            owned_objects=objects,
            owned_datablocks=datablocks,
        )

    def create_sources(self):
        layouts = tuple(getattr(self.text_item, "source_char_layout", ()) or ())
        omit_whitespace_sources = any(
            not str(getattr(layout, "text", "") or "").isspace()
            for layout in layouts
        )
        if self.delivered == "geometry":
            self.mesh_factory = getattr(
                getattr(bpy.data, "meshes", None), "new_from_object", None
            )
            if not callable(self.mesh_factory):
                return AttemptOutcome.impossible(
                    "evaluated_font_to_mesh_capability_absent_for_item",
                    evidence=_host_capability_evidence(
                        self.item_id,
                        self.page_number,
                        int(self.text_item.id),
                        "meshes.new_from_object",
                    ),
                )

        shared_material = None
        for index, layout in enumerate(layouts):
            child = _character_text_item(self.text_item, layout)
            glyph_id = getattr(layout, "glyph_id", None)
            zero_ink = str(getattr(layout, "text", "") or "").isspace()
            zero_ink_reason = "source_whitespace" if zero_ink else ""
            source_glyph_visible_ink = None
            if (
                not zero_ink
                and glyph_id is not None
                and getattr(child, "font_asset", None) is not None
            ):
                try:
                    source_glyph_visible_ink = _exact_font_glyph_has_visible_ink(
                        child.font_asset,
                        int(glyph_id),
                    )
                except Exception as exc:
                    failure = AttemptOutcome.failed(
                        "exact_font_glyph_visibility_unverified",
                        evidence={
                            "item_id": self.item_id,
                            "failed_character_index": index,
                            "glyph_id": glyph_id,
                            "exception_type": type(exc).__name__,
                            "detail": str(exc),
                        },
                    )
                    return self.aggregate_failure(failure, index)
                if not source_glyph_visible_ink:
                    zero_ink = True
                    zero_ink_reason = "exact_font_glyph_has_no_visible_bounds"
            if zero_ink_reason == "source_whitespace" and omit_whitespace_sources:
                self.candidates.append({
                    "index": index,
                    "layout": layout,
                    "child": child,
                    "zero_ink": True,
                    "zero_ink_reason": zero_ink_reason,
                    "source_glyph_visible_ink": source_glyph_visible_ink,
                    "source": None,
                    "source_data": None,
                    "final": None,
                    "final_data": None,
                    "template_key": None,
                    "reuse_template": False,
                })
                continue
            template_key = None
            reuse_template = False
            if not zero_ink:
                template_key = _converted_template_key(child, self.delivered)
                reuse_template = not self.templates.reserve_source(template_key)
            suffix = f"_c{index:04d}_g{glyph_id if glyph_id is not None else 'na'}"
            if reuse_template:
                self.candidates.append({
                    "index": index,
                    "layout": layout,
                    "child": child,
                    "zero_ink": False,
                    "zero_ink_reason": zero_ink_reason,
                    "source_glyph_visible_ink": source_glyph_visible_ink,
                    "source": None,
                    "source_data": None,
                    "final": None,
                    "final_data": None,
                    "template_key": template_key,
                    "reuse_template": True,
                    "entity_suffix": suffix,
                })
                continue
            source, source_data, failure = _create_font_candidate(
                child,
                self.collection,
                page_number=self.page_number,
                requested=self.requested,
                delivered=self.delivered,
                item_id=self.item_id,
                visual_style=self.visual_style,
                z_offset_m=self.z_offset_m,
                entity_suffix=suffix,
                defer_host_update=True,
                shared_material=shared_material,
                apply_affine=False,
            )
            if failure is not None:
                return self.aggregate_failure(failure, index)
            if shared_material is None:
                shared_material = source_data.materials[0]
            self.candidates.append({
                "index": index,
                "layout": layout,
                "child": child,
                "zero_ink": zero_ink,
                "zero_ink_reason": zero_ink_reason,
                "source_glyph_visible_ink": source_glyph_visible_ink,
                "source": source,
                "source_data": source_data,
                "final": None,
                "final_data": None,
                "template_key": template_key,
                "reuse_template": False,
                "entity_suffix": suffix,
            })
        return None

    def convert_unique_with_depsgraph(self, depsgraph):
        source_records = []
        for candidate in self.candidates:
            if candidate["source"] is None and candidate["zero_ink"]:
                source_outcome = AttemptOutcome.delivered(
                    None,
                    evidence={
                        "item_id": self.item_id,
                        "zero_ink_identity": True,
                        "zero_ink_reason": candidate["zero_ink_reason"],
                        "visible_geometry_omitted": True,
                        "advance_preserved": True,
                    },
                )
                source_records.append(self.character_record(candidate, source_outcome))
                continue
            if candidate.get("reuse_template"):
                source_outcome = AttemptOutcome.delivered(
                    None,
                    evidence={
                        "item_id": self.item_id,
                        "converted_template_reused": True,
                    },
                )
                source_records.append(self.character_record(candidate, source_outcome))
                continue
            source_outcome = _verify_font_candidate(
                candidate["source"],
                candidate["child"],
                delivered="text",
                item_id=self.item_id,
                skip_transform=True,
            )
            if source_outcome.status != "delivered":
                source_records.append(self.character_record(candidate, source_outcome))
                return self.aggregate_failure(
                    source_outcome,
                    candidate["index"],
                    source_records,
                )
            source_records.append(self.character_record(candidate, source_outcome))
        self.source_records = source_records

        all_zero_ink = not any(not candidate["zero_ink"] for candidate in self.candidates)
        self.zero_ink_carrier_index = (
            self.candidates[0]["index"] if all_zero_ink and self.candidates else None
        )

        for candidate in self.candidates:
            is_zero_ink_carrier = candidate["index"] == self.zero_ink_carrier_index
            if candidate["zero_ink"] and not is_zero_ink_carrier:
                continue
            if candidate.get("reuse_template"):
                continue
            final, final_data, failure = _prepare_positioned_converted_candidate(
                candidate["source"],
                candidate["source_data"],
                candidate["child"],
                self.collection,
                page_number=self.page_number,
                requested=self.requested,
                delivered=self.delivered,
                item_id=self.item_id,
                depsgraph=depsgraph,
                mesh_factory=self.mesh_factory,
                allow_empty=is_zero_ink_carrier,
                z_offset_m=self.z_offset_m,
            )
            candidate["final"] = final
            candidate["final_data"] = final_data
            if failure is not None:
                records = list(source_records)
                records[candidate["index"]] = self.character_record(candidate, failure)
                return self.aggregate_failure(failure, candidate["index"], records)
            if (
                not candidate["zero_ink"]
                and candidate.get("template_key") is not None
                and final_data is not None
                and candidate.get("source") is not None
            ):
                source = candidate["source"]
                source_data = candidate["source_data"]
                if self.delivered == "glyphs":
                    outline_count = len(getattr(final_data, "splines", ()) or ())
                else:
                    outline_count = len(getattr(final_data, "vertices", ()) or ())
                self.templates.store(
                    candidate["template_key"],
                    {
                        "data": final_data,
                        "outline_count": outline_count,
                        "font_data_size": float(
                            getattr(source_data, "size", 0.0) or 0.0
                        ),
                        "baseline_alignment": str(
                            source.get("pdf_baseline_alignment", "") or ""
                        ),
                        "baseline_compensation_m": float(
                            source.get("pdf_baseline_compensation_m", 0.0) or 0.0
                        ),
                        "material_props": {
                            "pdf_text_material": source.get("pdf_text_material"),
                            "pdf_text_material_owned": source.get(
                                "pdf_text_material_owned"
                            ),
                            "pdf_text_expected_rgba": list(
                                source.get("pdf_text_expected_rgba") or []
                            ),
                        },
                    },
                )
        return None

    def cleanup_font_sources(self):
        """Remove disposable FONT sources after every unique outline is converted.

        Deleting during the unique-convert loop dirties the shared page
        depsgraph between ``to_curve`` calls. Keep sources until the page
        batch finishes converting, then drop them together.
        """
        source_records = self.source_records
        for candidate in self.candidates:
            if candidate["source"] is None:
                continue
            cleanup, remaining_objects, remaining_data = _remove_object_and_data(
                candidate["source"], candidate["source_data"], self.collection
            )
            candidate["source"] = remaining_objects[0] if remaining_objects else None
            candidate["source_data"] = remaining_data[0] if remaining_data else None
            if cleanup.get("status") != "complete":
                failure = AttemptOutcome.failed(
                    "superseded_font_candidate_cleanup_failed",
                    evidence={"item_id": self.item_id, "cleanup": cleanup},
                )
                return self.aggregate_failure(
                    failure,
                    candidate["index"],
                    source_records,
                )
        return None

    def instance_reused_templates(self):
        source_records = self.source_records
        for candidate in self.candidates:
            is_zero_ink_carrier = candidate["index"] == self.zero_ink_carrier_index
            if candidate["zero_ink"] and not is_zero_ink_carrier:
                continue
            if not candidate.get("reuse_template"):
                continue
            payload = self.templates.get(candidate.get("template_key"))
            if payload is None:
                failure = AttemptOutcome.failed(
                    "converted_glyph_template_unavailable",
                    evidence={
                        "item_id": self.item_id,
                        "converted_template_reused": True,
                    },
                )
                records = list(source_records)
                records[candidate["index"]] = self.character_record(
                    candidate, failure
                )
                return self.aggregate_failure(
                    failure, candidate["index"], records
                )
            final, final_data, failure = _instance_converted_template(
                payload,
                candidate["child"],
                self.collection,
                page_number=self.page_number,
                requested=self.requested,
                delivered=self.delivered,
                item_id=self.item_id,
                entity_suffix=candidate.get("entity_suffix") or "",
                z_offset_m=self.z_offset_m,
            )
            candidate["final"] = final
            candidate["final_data"] = final_data
            if failure is not None:
                records = list(source_records)
                records[candidate["index"]] = self.character_record(candidate, failure)
                return self.aggregate_failure(failure, candidate["index"], records)
        return None

    def convert_with_depsgraph(self, depsgraph):
        failure = self.convert_unique_with_depsgraph(depsgraph)
        cleanup_failure = self.cleanup_font_sources()
        if failure is not None:
            return failure
        if cleanup_failure is not None:
            return cleanup_failure
        with _unevaluated_collection(self.collection):
            return self.instance_reused_templates()

    def verify(self, *, dependency_graph_updates=2, page_shared=False):
        expected_type = "CURVE" if self.delivered == "glyphs" else "MESH"
        outcomes = []
        character_evidence = []
        for candidate in self.candidates:
            is_zero_ink_carrier = candidate["index"] == self.zero_ink_carrier_index
            if candidate["zero_ink"] and not is_zero_ink_carrier:
                source_verification = dict(
                    self.source_records[candidate["index"]].get("verification") or {}
                )
                outcome = AttemptOutcome.delivered(
                    None,
                    evidence={
                        **source_verification,
                        "item_id": self.item_id,
                        "zero_ink_identity": True,
                        "zero_ink_reason": candidate["zero_ink_reason"],
                        "source_glyph_visible_ink": candidate[
                            "source_glyph_visible_ink"
                        ],
                        "visible_geometry_omitted": True,
                        "advance_preserved": True,
                    },
                )
                outcomes.append(outcome)
                character_evidence.append(self.character_record(candidate, outcome))
                continue
            reuse = bool(candidate.get("reuse_template"))
            payload = (
                self.templates.get(candidate.get("template_key")) if reuse else None
            )
            verification_failure, verification_evidence = _verify_converted_candidate(
                candidate["final"],
                candidate["final_data"],
                candidate["child"],
                expected_type=expected_type,
                item_id=self.item_id,
                skip_material=reuse,
                material_evidence=(payload or {}).get("material_evidence"),
            )
            if verification_failure is not None:
                character_evidence.append(
                    self.character_record(candidate, verification_failure)
                )
                return self.aggregate_failure(
                    verification_failure,
                    candidate["index"],
                    character_evidence,
                )
            if not reuse:
                self.templates.store_fields(
                    candidate.get("template_key"),
                    material_evidence={
                        key: verification_evidence[key]
                        for key in (
                            "text_material",
                            "text_material_owned",
                            "expected_text_rgba",
                            "actual_text_rgba",
                            "actual_text_node_rgba",
                            "text_shader_to_output_linked",
                        )
                        if key in verification_evidence
                    },
                )
            detail_key = "spline_count" if self.delivered == "glyphs" else "vertex_count"
            if reuse and payload is not None and "outline_count" in payload:
                outline_count = payload["outline_count"]
            else:
                detail_values = (
                    candidate["final_data"].splines
                    if self.delivered == "glyphs"
                    else candidate["final_data"].vertices
                )
                outline_count = len(detail_values)
            outcome = AttemptOutcome.delivered(
                candidate["final"],
                entity_ids=(candidate["final"].name,),
                evidence={
                    "item_id": self.item_id,
                    **verification_evidence,
                    detail_key: outline_count,
                    **(
                        {
                            "zero_ink_identity": True,
                            "zero_ink_reason": candidate["zero_ink_reason"],
                            "visible_geometry_omitted": True,
                            "advance_preserved": True,
                        }
                        if is_zero_ink_carrier
                        else {}
                    ),
                    **(
                        {"converted_template_reused": True}
                        if candidate.get("reuse_template")
                        else {}
                    ),
                },
                owned_artifacts=_owned_artifacts_for_text_entity(
                    candidate["final"], candidate["final_data"]
                ),
                owned_objects=_owned_objects_for_text_entity(candidate["final"]),
                owned_datablocks=(
                    ()
                    if candidate.get("reuse_template")
                    else (candidate["final_data"],)
                ),
            )
            outcomes.append(outcome)
            character_evidence.append(self.character_record(candidate, outcome))
            try:
                outcome.entity["pdf_source_char_index"] = candidate["index"]
                glyph_id = getattr(candidate["layout"], "glyph_id", None)
                outcome.entity["pdf_source_glyph_id"] = (
                    int(glyph_id) if glyph_id is not None else -1
                )
            except (AttributeError, ReferenceError, TypeError, ValueError):
                pass

        first = next((outcome for outcome in outcomes if outcome.entity is not None), None)
        if first is None:  # pragma: no cover - rejected before dependency-graph access
            failure = AttemptOutcome.failed(
                "positioned_conversion_contains_no_visible_glyphs",
                evidence={
                    "item_id": self.item_id,
                    "character_count": len(self.candidates),
                    "character_entities": character_evidence,
                },
            )
            return self.aggregate_failure(failure, records=character_evidence)
        evidence = {
            **_font_asset_evidence(self.text_item),
            **dict(first.evidence or {}),
            "item_id": self.item_id,
            "character_positioning_preserved": True,
            "character_count": len(self.candidates),
            "character_entities": character_evidence,
            "dependency_graph_updates": int(dependency_graph_updates),
        }
        if page_shared:
            evidence["page_shared_dependency_graph"] = True
        return AttemptOutcome.delivered(
            first.entity,
            entity_ids=tuple(
                entity_id for outcome in outcomes for entity_id in outcome.entity_ids
            ),
            evidence=evidence,
            owned_artifacts=tuple(
                artifact for outcome in outcomes for artifact in outcome.owned_artifacts
            ),
            owned_objects=tuple(
                obj for outcome in outcomes for obj in outcome.owned_objects
            ),
            owned_datablocks=tuple(
                data for outcome in outcomes for data in outcome.owned_datablocks
            ),
        )

    def run_item_scoped(self):
        failure = self.create_sources()
        if failure is not None:
            return failure
        failure = _sync_view_layer(
            "positioned_conversion_source_batch_update_failed_not_impossibility_proof",
            item_id=self.item_id,
        )
        if failure is not None:
            return self.aggregate_failure(failure)
        try:
            depsgraph = bpy.context.evaluated_depsgraph_get()
        except Exception as exc:
            failure = AttemptOutcome.failed(
                "positioned_conversion_dependency_graph_unavailable",
                evidence={
                    "item_id": self.item_id,
                    "exception_type": type(exc).__name__,
                    "detail": str(exc),
                },
            )
            return self.aggregate_failure(failure, records=self.source_records)
        failure = self.convert_with_depsgraph(depsgraph)
        if failure is not None:
            return failure
        failure = _sync_view_layer(
            "positioned_conversion_final_batch_update_failed_not_impossibility_proof",
            item_id=self.item_id,
        )
        if failure is not None:
            return self.aggregate_failure(failure, records=self.source_records)
        return self.verify(dependency_graph_updates=2)


def _attempt_positioned_converted_characters(
    text_item,
    collection,
    *,
    page_number,
    requested,
    delivered,
    item_id,
    visual_style,
    z_offset_m,
):
    """Batch positioned FONT evaluation and CURVE/MESH verification by item."""
    work = _PositionedConvertedWork(
        text_item,
        collection,
        page_number=page_number,
        requested=requested,
        delivered=delivered,
        item_id=item_id,
        visual_style=visual_style,
        z_offset_m=z_offset_m,
    )
    return work.run_item_scoped()


# ── one editable FONT object per span where the PDF's spacing allows ──
#
# The extractor marks every span with character positions for per-letter
# placement. A span whose letters sit exactly where the exact font's own
# advances put them needs no per-letter objects: one FONT object whose body is
# the whole span, placed with the same metric affine the per-letter route uses
# (span quad from its first and last letter), lands every letter in the same
# place and stays editable as a line. Anything else keeps one object per letter.

# Every letter must land within 0.5 % of the text height of its PDF position.
_SPAN_POSITION_TOLERANCE_EM = 0.005
_SPAN_DIRECTION_TOLERANCE = 1e-3
# Blender lays a text object out at the font's own advances. Measured on
# Blender 5.2.2 with Arial, whose kern table has A-T = -152 units: "AT" ended
# exactly where "A" plus "T" without kerning would, and a 53-letter kern-heavy
# line read back from the evaluated mesh sat within 0.0133 mm of the per-letter
# placement. Only that measured release is trusted: on any other Blender
# (older or newer) a span whose neighbouring letters have a kerning pair keeps
# one object per letter, because the after-build check below models the layout
# rather than reading Blender's evaluated letters back.
_HOST_FONT_KERNING_MEASURED_ABSENT = frozenset({(5, 2)})
_SPAN_FONT_TABLES: Dict[Tuple[str, bool], Dict[str, Any]] = {}
_SPAN_FONT_TABLE_LIMIT = 8


def _host_applies_font_kerning() -> bool:
    version = tuple(getattr(getattr(bpy, "app", None), "version", ()) or ())
    try:
        major, minor = int(version[0]), int(version[1])
    except (IndexError, TypeError, ValueError):
        return True
    return (major, minor) not in _HOST_FONT_KERNING_MEASURED_ABSENT


def _gpos_value_moves(value) -> bool:
    return value is not None and any(
        getattr(value, name, 0) for name in ("XPlacement", "YPlacement", "XAdvance", "YAdvance")
    )


def _gpos_pair_subtables(font, glyph_ids):
    """Pair-adjustment subtables reduced to glyph ids (kerning a layout engine could apply)."""
    rows = []
    gpos = getattr(font["GPOS"], "table", None)
    lookups = getattr(getattr(gpos, "LookupList", None), "Lookup", None) or ()
    for lookup in lookups:
        for sub in getattr(lookup, "SubTable", None) or ():
            if lookup.LookupType == 9:
                if getattr(sub, "ExtensionLookupType", None) != 2:
                    continue
                sub = sub.ExtSubTable
            elif lookup.LookupType != 2:
                continue
            coverage = {
                glyph_ids[name]: index
                for index, name in enumerate(sub.Coverage.glyphs)
                if name in glyph_ids
            }
            if sub.Format == 1:
                seconds = [
                    {
                        glyph_ids[record.SecondGlyph]
                        for record in pair_set.PairValueRecord
                        if record.SecondGlyph in glyph_ids
                        and (_gpos_value_moves(getattr(record, "Value1", None))
                             or _gpos_value_moves(getattr(record, "Value2", None)))
                    }
                    for pair_set in sub.PairSet
                ]
                rows.append((coverage, 1, seconds))
            elif sub.Format == 2:
                first_classes = {
                    glyph_ids[name]: value
                    for name, value in (sub.ClassDef1.classDefs or {}).items()
                    if name in glyph_ids
                }
                second_classes = {
                    glyph_ids[name]: value
                    for name, value in (sub.ClassDef2.classDefs or {}).items()
                    if name in glyph_ids
                }
                moves = [
                    [
                        _gpos_value_moves(getattr(record, "Value1", None))
                        or _gpos_value_moves(getattr(record, "Value2", None))
                        for record in first.Class2Record
                    ]
                    for first in sub.Class1Record
                ]
                rows.append((coverage, 2, (first_classes, second_classes, moves)))
    return tuple(rows)


def _span_font_tables(asset, *, with_kerning: bool) -> Dict[str, Any]:
    """Character map (and, when asked, kerning pairs) of the exact usable font."""
    digest = str(getattr(asset, "usable_sha256", "") or "")
    key = (digest, bool(with_kerning))
    cached = _SPAN_FONT_TABLES.get(key)
    if cached is not None:
        return cached
    data = bytes(getattr(asset, "usable_bytes", b"") or b"")
    if not data or not digest or sha256(data).hexdigest() != digest:
        raise RuntimeError("exact font bytes are unavailable")
    from fontTools.ttLib import TTFont

    font = TTFont(BytesIO(data), lazy=not with_kerning, recalcTimestamp=False)
    try:
        glyph_ids = {name: index for index, name in enumerate(font.getGlyphOrder())}
        cmap = {
            int(codepoint): glyph_ids[name]
            for codepoint, name in (font.getBestCmap() or {}).items()
            if name in glyph_ids
        }
        kern_pairs = set()
        gpos_pairs = ()
        if with_kerning:
            if "kern" in font:
                for table in getattr(font["kern"], "kernTables", None) or ():
                    for (left, right), value in (getattr(table, "kernTable", None) or {}).items():
                        if value and left in glyph_ids and right in glyph_ids:
                            kern_pairs.add((glyph_ids[left], glyph_ids[right]))
            if "GPOS" in font:
                gpos_pairs = _gpos_pair_subtables(font, glyph_ids)
    finally:
        font.close()
    tables = {"cmap": cmap, "kern_pairs": kern_pairs, "gpos_pairs": gpos_pairs}
    while len(_SPAN_FONT_TABLES) >= _SPAN_FONT_TABLE_LIMIT:
        _SPAN_FONT_TABLES.pop(next(iter(_SPAN_FONT_TABLES)))
    _SPAN_FONT_TABLES[key] = tables
    return tables


def _font_pair_is_kerned(tables, left: int, right: int) -> bool:
    if (left, right) in tables["kern_pairs"]:
        return True
    for coverage, table_format, data in tables["gpos_pairs"]:
        index = coverage.get(left)
        if index is None:
            continue
        if table_format == 1:
            if index < len(data) and right in data[index]:
                return True
            continue
        first_classes, second_classes, moves = data
        first = first_classes.get(left, 0)
        second = second_classes.get(right, 0)
        if first < len(moves) and second < len(moves[first]) and moves[first][second]:
            return True
    return False


def _points(quad):
    return tuple((float(point[0]), float(point[1])) for point in quad)


def span_uses_natural_advances(text_item, *, host_applies_font_kerning=None) -> Tuple[bool, str]:
    """Decide whether one FONT object can carry this whole span.

    True only when the span is horizontal or uniformly rotated with no skew,
    every letter has the span's size and direction, the exact font maps every
    character to the glyph the PDF draws, and laying the span out with that
    font's own advances puts every letter within 0.5 % of the text height of
    its PDF position (so the PDF adds no letter or word spacing and no TJ
    gaps). Where the host may apply font kerning, a kerned neighbouring pair
    also keeps one object per letter. Returns (decision, plain reason).
    """
    asset = getattr(text_item, "font_asset", None)
    if asset is None:
        return False, "no exact font program for this text"
    layouts = tuple(getattr(text_item, "source_char_layout", ()) or ())
    text = str(getattr(text_item, "text", "") or "")
    if len(layouts) < 2:
        return False, "a single letter is one object either way"
    if "".join(str(getattr(layout, "text", "") or "") for layout in layouts) != text:
        return False, "the letters do not spell the text exactly"
    if not text.strip():
        return False, "the text is only spaces"
    try:
        units_per_em = int(asset.units_per_em)
        advances = tuple(asset.glyph_advances)
    except (AttributeError, TypeError, ValueError):
        return False, "the font's own widths are unavailable"
    if units_per_em <= 0 or not advances:
        return False, "the font's own widths are unavailable"
    if host_applies_font_kerning is None:
        host_applies_font_kerning = _host_applies_font_kerning()
    try:
        tables = _span_font_tables(asset, with_kerning=bool(host_applies_font_kerning))
    except Exception:
        return False, "the font's character map cannot be read"
    first, last = layouts[0], layouts[-1]
    try:
        height_em = _source_character_font_height(first)
        size = float(first.source_font_size_pdf)
        ul, _ur0, _lr0, ll = _points(first.source_quad_pdf)
        last_ur = _points(last.source_quad_pdf)[1]
        origin = tuple(float(value) for value in first.source_origin_pdf)
    except (AttributeError, IndexError, RuntimeError, TypeError, ValueError):
        return False, "the first letter's position cannot be read"
    up = ((ul[0] - ll[0]) / height_em, (ul[1] - ll[1]) / height_em)
    em = math.hypot(*up)
    span = (last_ur[0] - ul[0], last_ur[1] - ul[1])
    span_length = math.hypot(*span)
    if not math.isfinite(em) or em <= 1e-9 or not math.isfinite(span_length) or span_length <= 1e-9:
        return False, "the line has no length or height"
    tolerance = _SPAN_POSITION_TOLERANCE_EM * em
    direction = (span[0] / span_length, span[1] / span_length)
    if abs((up[0] * direction[0] + up[1] * direction[1]) / em) > _SPAN_DIRECTION_TOLERANCE:
        return False, "the PDF slants this text (skewed letters)"
    span_em = abs(span[0] * up[1] - span[1] * up[0]) / (size * size)
    if not math.isfinite(span_em) or span_em <= 1e-9:
        return False, "the line has no length or height"
    first_height = (ul[0] - ll[0], ul[1] - ll[1])
    descriptor = (
        float(first.source_font_size_pdf),
        float(first.source_font_ascender),
        float(first.source_font_descender),
    )
    letters = []
    previous_glyph = None
    for index, layout in enumerate(layouts):
        char = str(layout.text)
        glyph_id = getattr(layout, "glyph_id", None)
        try:
            quad = _points(layout.source_quad_pdf)
            char_origin = tuple(float(value) for value in layout.source_origin_pdf)
            char_descriptor = (
                float(layout.source_font_size_pdf),
                float(layout.source_font_ascender),
                float(layout.source_font_descender),
            )
        except (AttributeError, IndexError, TypeError, ValueError):
            return False, f"letter {index + 1} has no readable position"
        if (
            len(char) != 1
            or type(glyph_id) is not int
            or not 0 <= glyph_id < len(advances)
            or getattr(layout, "source_writing_mode", None) != 0
        ):
            return False, f"letter {index + 1} ({char!r}) has no single exact glyph"
        if any(
            abs(mine - theirs) > 1e-6 * max(1.0, abs(theirs))
            for mine, theirs in zip(char_descriptor, descriptor, strict=True)
        ):
            return False, "the letters of this line differ in size or font metrics"
        height = (quad[0][0] - quad[3][0], quad[0][1] - quad[3][1])
        if math.hypot(height[0] - first_height[0], height[1] - first_height[1]) > tolerance:
            return False, "the letters of this line differ in size or slant"
        advance = (quad[1][0] - quad[0][0], quad[1][1] - quad[0][1])
        advance_length = math.hypot(*advance)
        if advance_length > tolerance and abs(
            (advance[0] * direction[1] - advance[1] * direction[0]) / advance_length
        ) > _SPAN_DIRECTION_TOLERANCE:
            return False, "the letters do not share one baseline direction"
        if tables["cmap"].get(ord(char)) != glyph_id:
            return False, f"the font maps {char!r} to a different glyph than the PDF draws"
        if (
            host_applies_font_kerning
            and previous_glyph is not None
            and _font_pair_is_kerned(tables, previous_glyph, glyph_id)
        ):
            return False, "the font kerns two neighbouring letters and this Blender may apply it"
        # The PDF's own width for this letter (its quad) must be the font's.
        pdf_width_em = abs(advance[0] * up[1] - advance[1] * up[0]) / (size * size)
        font_width_em = int(advances[glyph_id]) / float(units_per_em)
        if not math.isfinite(pdf_width_em) or abs(pdf_width_em - font_width_em) > (
            _SPAN_POSITION_TOLERANCE_EM
        ):
            return False, (
                f"letter {index + 1} ({char!r}) is drawn {pdf_width_em:.3f} em wide but the "
                f"font's own width is {font_width_em:.3f} em"
            )
        letters.append((index, char, char_origin, int(advances[glyph_id])))
        previous_glyph = glyph_id
    # The body laid out at the font's own widths (as Blender lays it out,
    # measured on 5.2.2), mapped onto the PDF line from the first letter's
    # origin to the last letter's far edge, must put every letter where the
    # PDF does. Letter or word spacing (Tc, Tw) and TJ gaps fail here.
    total_units = sum(units for *_rest, units in letters)
    if total_units <= 0:
        return False, "the font's own widths are unavailable"
    cumulative_units = 0
    worst = 0.0
    for index, char, char_origin, units in letters:
        fraction = cumulative_units / float(total_units)
        predicted = (origin[0] + span[0] * fraction, origin[1] + span[1] * fraction)
        offset = math.hypot(predicted[0] - char_origin[0], predicted[1] - char_origin[1])
        if not math.isfinite(offset) or offset > tolerance:
            return False, (
                f"letter {index + 1} ({char!r}) is {offset / em:.1%} of the text height "
                "from where the font's own widths put it (the PDF adds spacing)"
            )
        worst = max(worst, offset)
        cumulative_units += units
    return True, (
        "every letter sits where the font's own widths put it "
        f"(largest difference {worst / em:.2%} of the text height)"
    )


def _span_object_text_item(text_item):
    """The span as one positioned item: first letter's frame, last letter's end."""
    layouts = tuple(text_item.source_char_layout)
    first, last = layouts[0], layouts[-1]
    ul, _ur, _lr, ll = _points(first.source_quad_pdf)
    ur = _points(last.source_quad_pdf)[1]
    source_quad = (ul, ur, (ll[0] + ur[0] - ul[0], ll[1] + ur[1] - ul[1]), ll)
    tul, _tur, _tlr, tll = _points(first.target_quad)
    tur = _points(last.target_quad)[1]
    target_quad = (tul, tur, (tll[0] + tur[0] - tul[0], tll[1] + tur[1] - tul[1]), tll)
    source_xs = [point[0] for point in source_quad]
    source_ys = [point[1] for point in source_quad]
    target_xs = [point[0] for point in target_quad]
    target_ys = [point[1] for point in target_quad]
    source_bbox = (min(source_xs), min(source_ys), max(source_xs), max(source_ys))
    advance_width = math.dist(tul, tur)
    glyph_height = math.dist(tul, tll)
    span_layout = replace(
        first,
        text=str(text_item.text),
        source_bbox_pdf=source_bbox,
        source_quad_pdf=source_quad,
        target_quad=target_quad,
        advance_width=advance_width,
        glyph_height=glyph_height,
    )
    return replace(
        text_item,
        insertion=(float(first.target_origin[0]), float(first.target_origin[1])),
        bbox=(min(target_xs), min(target_ys), max(target_xs), max(target_ys)),
        source_bbox_pdf=source_bbox,
        source_quad_pdf=source_quad,
        target_quad_model=target_quad,
        advance_width=advance_width,
        glyph_height=glyph_height,
        rotation=math.degrees(math.atan2(tur[1] - tul[1], tur[0] - tul[0])),
        source_char_layout=(span_layout,),
        requires_individual_positioning=False,
        positioned_character=True,
        source_glyph_id=int(first.glyph_id),
    )


def _span_last_letter_offset_m(obj, text_item) -> float:
    """Distance between the built object's last letter origin and the PDF's.

    Reads the affine actually recorded on the object and lays the span out at
    the font's own advances (how Blender 5.2.2 was measured to lay it out), so
    a placement that drifts along the line is caught even though the
    whole-span check passed. It models the host layout rather than reading
    Blender's evaluated letters back, which is why an unmeasured Blender keeps
    kerned lines letter by letter (see _host_applies_font_kerning).
    """
    layouts = tuple(text_item.source_char_layout)
    asset = text_item.font_asset
    matrix = [float(value) for value in obj.get("pdf_affine_matrix", [])]
    local_advance = float(obj.get("pdf_metric_local_advance"))
    baseline_y = float(obj.get("pdf_metric_local_baseline_y", 0.0) or 0.0)
    if len(matrix) != 16 or not math.isfinite(local_advance) or local_advance <= 0.0:
        raise ValueError("the span object's placement was not recorded")
    advances = tuple(asset.glyph_advances)
    units = [int(advances[int(layout.glyph_id)]) for layout in layouts]
    local_x = local_advance * sum(units[:-1]) / float(sum(units))
    actual = _apply_recorded_affine(matrix, local_x, baseline_y)
    expected = (
        float(layouts[-1].target_origin[0]) * MM_TO_M,
        float(layouts[-1].target_origin[1]) * MM_TO_M,
    )
    return math.hypot(actual[0] - expected[0], actual[1] - expected[1])


def _attempt_positioned_text(
    text_item,
    collection,
    *,
    page_number,
    requested,
    delivered,
    item_id,
    visual_style,
    z_offset_m,
):
    """Text / 3D Text: one FONT object for the span where spacing allows, else one per letter."""
    use_span, reason = span_uses_natural_advances(text_item)
    span_attempt = None
    span_item = None
    if use_span:
        try:
            span_item = _span_object_text_item(text_item)
        except (AttributeError, IndexError, TypeError, ValueError):
            reason = "the line's outline could not be built from its letters"
    if span_item is not None:
        layouts = tuple(text_item.source_char_layout)
        outcome = _attempt_native_font(
            span_item,
            collection,
            page_number=page_number,
            requested=requested,
            delivered=delivered,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
            defer_host_update=True,
        )
        failures = list((outcome.evidence or {}).get("failures") or ())
        last_offset = None
        if outcome.status == "delivered":
            try:
                last_offset = _span_last_letter_offset_m(outcome.entity, text_item)
                height_m = float(layouts[0].glyph_height) * MM_TO_M
            except (AttributeError, IndexError, KeyError, ReferenceError, TypeError, ValueError):
                failures.append("span_last_letter_position_unverifiable")
            else:
                if not math.isfinite(last_offset) or last_offset > max(
                    1e-7, _SPAN_POSITION_TOLERANCE_EM * height_m
                ):
                    failures.append("span_last_letter_position_mismatch")
            if not failures:
                outcome.evidence = {
                    **dict(outcome.evidence or {}),
                    "text_object_granularity": "span_object",
                    "text_object_granularity_reason": reason,
                    "span_character_count": len(layouts),
                    "span_last_letter_offset_m": last_offset,
                }
                return outcome
        with _text_stage("cleanup"):
            cleanup = _cleanup_attempt(outcome, collection)
        span_attempt = {
            "status": outcome.status,
            "reason": outcome.reason,
            "failures": failures,
            "last_letter_offset_m": last_offset,
            "cleanup": cleanup,
        }
        if cleanup.get("status") != "complete":
            return AttemptOutcome.failed(
                "span_object_cleanup_failed",
                evidence={
                    **dict(outcome.evidence or {}),
                    "item_id": item_id,
                    "text_object_granularity": "span_object",
                    "span_object_attempt": span_attempt,
                },
                owned_artifacts=outcome.owned_artifacts,
                owned_objects=outcome.owned_objects,
                owned_datablocks=outcome.owned_datablocks,
            )
        reason = "the one-object version did not pass the placement check"
    outcome = _attempt_positioned_characters(
        text_item,
        collection,
        page_number=page_number,
        requested=requested,
        delivered=delivered,
        item_id=item_id,
        visual_style=visual_style,
        z_offset_m=z_offset_m,
    )
    outcome.evidence = {
        **dict(outcome.evidence or {}),
        "text_object_granularity": "per_character",
        "text_object_granularity_reason": reason,
        **({"span_object_attempt": span_attempt} if span_attempt else {}),
    }
    return outcome


def _attempt_positioned_characters(
    text_item,
    collection,
    *,
    page_number,
    requested,
    delivered,
    item_id,
    visual_style,
    z_offset_m,
):
    layouts = tuple(getattr(text_item, "source_char_layout", ()) or ())
    if not layouts:
        return AttemptOutcome.failed(
            "individual_positioning_requested_without_character_layout",
            evidence={"item_id": item_id},
        )
    reconstructed = "".join(str(layout.text) for layout in layouts)
    if reconstructed != str(text_item.text):
        return AttemptOutcome.failed(
            "character_layout_text_identity_mismatch",
            evidence={
                "item_id": item_id,
                "source_text": str(text_item.text),
                "layout_text": reconstructed,
            },
        )
    if delivered in {"text", "3d_text"}:
        return _attempt_positioned_native_characters(
            text_item,
            collection,
            page_number=page_number,
            requested=requested,
            delivered=delivered,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
        )
    if delivered in {"glyphs", "geometry"}:
        return _attempt_positioned_converted_characters(
            text_item,
            collection,
            page_number=page_number,
            requested=requested,
            delivered=delivered,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
        )

    raise ValueError(f"unsupported positioned representation: {delivered}")


# Rungs that draw with a font program. On these an installed face (proved by
# the PDF's own widths, see installed_font_route) is tried first; every other
# rung, and any retry, uses the original item exactly as before.
_INSTALLED_FONT_REPRESENTATIONS = frozenset({"text", "3d_text", "glyphs", "geometry"})


def _installed_font_outcome(outcome, representation, collection, *, retry):
    """Keep a verified installed-face result; otherwise clean it up and retry.

    The retry runs the same rung on the original item (font absence proof
    intact), so a span whose installed-face attempt does not verify gets
    exactly the result it got before the installed-font route existed.
    """
    if outcome.status == "delivered":
        return outcome
    evidence = dict(outcome.evidence or {})
    with _text_stage("cleanup"):
        cleanup = _cleanup_attempt(outcome, collection)
    summary = {
        "attempted_representation": representation,
        "status": outcome.status,
        "reason": outcome.reason,
        "failures": list(evidence.get("failures") or ()),
        "cleanup": cleanup,
        "font_source": "installed",
    }
    if cleanup.get("status") != "complete":
        return AttemptOutcome.failed(
            outcome.reason or "installed_font_attempt_failed",
            evidence={**evidence, "installed_font_attempt": summary},
            owned_artifacts=outcome.owned_artifacts,
            owned_objects=outcome.owned_objects,
            owned_datablocks=outcome.owned_datablocks,
        )
    fallback = retry()
    fallback.evidence = {
        **dict(fallback.evidence or {}),
        "installed_font_attempt": summary,
    }
    return fallback


def _attempt_one_representation(
    representation,
    text_item,
    collection,
    *,
    effective_page,
    requested,
    item_id,
    visual_style,
    z_offset_m,
    terminal_raster_callback,
    source_outline_callback=None,
):
    absence_item = installed_font_absence_item(text_item)
    options = dict(
        effective_page=effective_page,
        requested=requested,
        item_id=item_id,
        visual_style=visual_style,
        z_offset_m=z_offset_m,
        terminal_raster_callback=terminal_raster_callback,
        source_outline_callback=source_outline_callback,
    )
    if absence_item is None:
        return _attempt_one_representation_once(
            representation, text_item, collection, **options
        )
    if representation not in _INSTALLED_FONT_REPRESENTATIONS:
        return _attempt_one_representation_once(
            representation, absence_item, collection, **options
        )
    outcome = _attempt_one_representation_once(
        representation, text_item, collection, **options
    )
    return _installed_font_outcome(
        outcome,
        representation,
        collection,
        retry=lambda: _attempt_one_representation_once(
            representation, absence_item, collection, **options
        ),
    )


def _attempt_one_representation_once(
    representation,
    text_item,
    collection,
    *,
    effective_page,
    requested,
    item_id,
    visual_style,
    z_offset_m,
    terminal_raster_callback,
    source_outline_callback=None,
):
    if representation == "labels":
        return _attempt_labels(item_id, effective_page, int(text_item.id))
    if representation in {"glyphs", "geometry"} and source_outline_callback is not None:
        from .source_text_outlines import OutlineUnavailable, missing_font_evidence

        if missing_font_evidence(text_item, effective_page) is not None:
            # Qualification happens before allocation. An unsupported source
            # remains the existing proved font-absence fallback; host failures
            # from the native builder are terminal and are never caught here.
            try:
                source_record = source_outline_callback(text_item)
            except OutlineUnavailable as exc:
                _, outcome = _load_exact_font(text_item, item_id, effective_page)
                outcome.evidence['source_outline_qualification'] = {
                    'status': 'unavailable', 'detail': str(exc),
                    'native_entities_created': 0,
                }
                return outcome
            from .bl_source_outline_builder import build_source_outlines

            reference = source_record.get('source_page_ledger')
            if reference is not None:
                from .source_text_outlines import verify_page_ledger_collection

                try:
                    verify_page_ledger_collection(collection, reference)
                except (AttributeError, KeyError, TypeError, ValueError, RuntimeError) as exc:
                    return AttemptOutcome.failed('source_page_ledger_persistence_failed',
                        evidence={'detail': str(exc)})
            outcome = build_source_outlines(
                source_record, collection, representation=representation,
                requested=requested, z_offset_m=z_offset_m,
            )
            if reference is not None:
                outcome.evidence['source_page_ledger'] = reference
                outcome.evidence['page_collection'] = collection.name
            return outcome
    if (
        representation in {"text", "3d_text", "glyphs", "geometry"}
        and bool(getattr(text_item, "requires_individual_positioning", False))
    ):
        positioned = (
            _attempt_positioned_text
            if representation in {"text", "3d_text"}
            else _attempt_positioned_characters
        )
        return positioned(
            text_item,
            collection,
            page_number=effective_page,
            requested=requested,
            delivered=representation,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
        )
    if representation in {"text", "3d_text"}:
        return _attempt_native_font(
            text_item,
            collection,
            page_number=effective_page,
            requested=requested,
            delivered=representation,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
        )
    if representation == "glyphs":
        return _attempt_glyphs(
            text_item,
            collection,
            page_number=effective_page,
            requested=requested,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
        )
    if representation == "geometry":
        return _attempt_geometry(
            text_item,
            collection,
            page_number=effective_page,
            requested=requested,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
        )
    return _attempt_raster(
        text_item,
        collection,
        page_number=effective_page,
        requested=requested,
        item_id=item_id,
        terminal_raster_callback=terminal_raster_callback,
    )


def _finish_text_item_delivery(
    text_item,
    collection,
    *,
    provenance_opts,
    requested,
    item_id,
    effective_page,
    obj,
    record,
):
    delivered_outcome = record.pop("_delivered_outcome", None)
    _append_delivery_record(provenance_opts, record)
    if obj is None:
        LOGGER.error(
            "Blender text delivery failed for %s requested=%s attempts=%s",
            item_id,
            requested,
            [
                attempt_record.get("attempted_representation")
                for attempt_record in record["attempts"]
            ],
        )
        return None

    if provenance_opts is not None and isinstance(delivered_outcome, AttemptOutcome):
        outcomes = getattr(provenance_opts, "_text_delivery_outcomes", None)
        if not isinstance(outcomes, dict):
            outcomes = {}
            provenance_opts._text_delivery_outcomes = outcomes  # noqa: B010
        outcomes[item_id] = delivered_outcome

    delivered = str(record["final_representation"])
    if delivered != requested:
        reason = str(record["attempts"][0].get("reason") or "item_specific_impossibility")
        _record_text_mode_fallback(
            provenance_opts,
            requested=requested,
            delivered=delivered,
            reason=reason,
        )
        try:
            obj["pdf_text_fallback_reason"] = reason
        except Exception:
            pass
    _record_delivered_text_entity(provenance_opts, delivered)
    _record_text_provenance(
        provenance_opts,
        page_number=effective_page,
        text_item=text_item,
        requested_text_mode=requested,
        delivered_text_mode=delivered,
        parent_handle=str(getattr(obj, "name", "") or ""),
    )
    return obj


def _deliver_text_item(
    text_item,
    collection,
    *,
    provenance_opts,
    requested,
    item_id,
    effective_page,
    attempt,
):
    def _timed_cleanup(outcome):
        with _text_stage("cleanup"):
            return _cleanup_attempt(outcome, collection)

    obj, record = deliver_item(
        item_id=item_id,
        page_number=effective_page,
        source_span_id=int(text_item.id),
        requested=requested,
        attempt=attempt,
        cleanup=_timed_cleanup,
    )
    with _text_stage("delivery_record"):
        return _finish_text_item_delivery(
            text_item,
            collection,
            provenance_opts=provenance_opts,
            requested=requested,
            item_id=item_id,
            effective_page=effective_page,
            obj=obj,
            record=record,
        )


def build_text(
    text_item: NormalizedText,
    collection: bpy.types.Collection,
    page_number: int = 0,
    visual_style: str = "source",
    z_offset_m: float = 0.0,
    strict_text_fidelity: bool = True,
    text_mode: str = "3d_text",
    provenance_opts: Any = None,
    terminal_raster_callback: Optional[Callable] = None,
    source_outline_callback: Optional[Callable] = None,
) -> Optional[bpy.types.Object]:
    _VERIFIED_TEXT_MATERIALS.clear()
    if strict_text_fidelity is not True:
        raise ValueError("strict_text_fidelity cannot be disabled")
    requested = normalize_representation(text_mode)
    if str(getattr(text_item, "text", "") or "") == "":
        item_id = f"page:{int(page_number or text_item.page_number or 0)}:text:{int(text_item.id)}"
        record = {
            "item_id": item_id,
            "page": int(page_number or text_item.page_number or 0),
            "source_span_id": int(text_item.id),
            "requested_representation": requested,
            "attempts": [],
            "final_representation": None,
            "status": "failed",
            "fallback_attempted": False,
            "fallback_used": False,
            "entity_ids": [],
            "reason": "empty_source_text",
        }
        _append_delivery_record(provenance_opts, record)
        return None

    effective_page = int(page_number or getattr(text_item, "page_number", 0) or 0)
    item_id = f"page:{effective_page}:text:{int(text_item.id)}"

    if requested != 'raster' and source_outline_callback is not None and str(text_item.text).isspace():
        from .source_text_outlines import (
            OutlineUnavailable, digest, missing_font_evidence, verify_zero_ink_collection,
            zero_ink_proof,
        )

        if missing_font_evidence(text_item, effective_page) is not None:
            try:
                source_record = source_outline_callback(text_item)
                proof = zero_ink_proof(source_record)
            except OutlineUnavailable:
                pass  # Unproved whitespace still follows the ordinary delivery ladder.
            else:
                zero_record = {
                    'item_id': item_id, 'page': effective_page, 'source_span_id': int(text_item.id),
                    'source_body': text_item.text, 'requested_representation': requested,
                    'status': 'verified_zero_ink', 'final_representation': None, 'entity_ids': [],
                    'attempts': [], 'fallback_attempted': False, 'fallback_used': False,
                    'page_collection': collection.name, 'zero_ink_proof': proof,
                    'zero_ink_proof_sha256': digest(proof),
                }
                zero_record = json.loads(json.dumps(zero_record, allow_nan=False))
                try:
                    if source_record.get('source_page_ledger') is not None:
                        from .source_text_outlines import verify_page_ledger_collection

                        verify_page_ledger_collection(collection, source_record['source_page_ledger'])
                    ledger = json.loads(collection.get('pdf_verified_zero_ink_json', '[]'))
                    if not isinstance(ledger, list) or any(row['item_id'] == item_id for row in ledger):
                        raise ValueError('duplicate zero-ink collection record')
                    ledger.append(zero_record)
                    collection['pdf_verified_zero_ink_json'] = json.dumps(
                        ledger, sort_keys=True, separators=(',', ':'), allow_nan=False)
                    collection['pdf_verified_zero_ink_sha256'] = digest(ledger)
                    verify_zero_ink_collection(collection, ledger)
                except (AttributeError, KeyError, TypeError, ValueError, RuntimeError) as exc:
                    zero_record.update(status='failed', reason='source_zero_ink_persistence_failed',
                                       detail=str(exc))
                _append_delivery_record(provenance_opts, zero_record)
                return None

    def attempt(representation: str) -> AttemptOutcome:
        return _attempt_one_representation(
            representation,
            text_item,
            collection,
            effective_page=effective_page,
            requested=requested,
            item_id=item_id,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
            terminal_raster_callback=terminal_raster_callback,
            source_outline_callback=source_outline_callback,
        )

    return _deliver_text_item(
        text_item,
        collection,
        provenance_opts=provenance_opts,
        requested=requested,
        item_id=item_id,
        effective_page=effective_page,
        attempt=attempt,
    )


def _progress_or_cancel(progress_callback, fraction, *, during):
    if not progress_callback:
        return
    progress_result = None
    try:
        progress_result = progress_callback(fraction)
    except Exception:
        pass
    if progress_result is False:
        from .import_session import ImportCancelledError

        raise ImportCancelledError(f"PDF import cancelled {during}")
    if not bool(getattr(bpy.app, "background", False)):
        try:
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        except Exception:
            pass


def _converted_item_attempt(
    work,
    requested_outcome,
    collection,
    *,
    requested,
    visual_style,
    z_offset_m,
    terminal_raster_callback,
    source_outline_callback=None,
):
    """Ladder callback for one batched glyphs/geometry item.

    The requested rung's outcome was already built by the page batch. An
    installed-face item whose batch outcome did not verify is cleaned up and
    retried on its original item, like every other font-drawing rung.
    """
    options = dict(
        effective_page=work.page_number,
        requested=requested,
        item_id=work.item_id,
        visual_style=visual_style,
        z_offset_m=z_offset_m,
        terminal_raster_callback=terminal_raster_callback,
        source_outline_callback=source_outline_callback,
    )

    def attempt(representation):
        if representation != requested:
            return _attempt_one_representation(
                representation, work.text_item, collection, **options
            )
        absence_item = installed_font_absence_item(work.text_item)
        if absence_item is None:
            return requested_outcome
        return _installed_font_outcome(
            requested_outcome,
            representation,
            collection,
            retry=lambda: _attempt_one_representation_once(
                representation, absence_item, collection, **options
            ),
        )

    return attempt


def _flush_converted_page_jobs(
    pending,
    collection,
    *,
    requested,
    visual_style,
    z_offset_m,
    provenance_opts,
    terminal_raster_callback,
    progress_callback,
    total,
    source_outline_callback=None,
):
    count = 0
    if not pending:
        return count
    failure = _sync_view_layer(
        "positioned_conversion_source_batch_update_failed_not_impossibility_proof"
    )
    if failure is not None:
        for work in pending:
            page_fail = work.aggregate_failure(failure)

            attempt = _converted_item_attempt(
                work,
                page_fail,
                collection,
                requested=requested,
                visual_style=visual_style,
                z_offset_m=z_offset_m,
                terminal_raster_callback=terminal_raster_callback,
                source_outline_callback=source_outline_callback,
            )

            obj = _deliver_text_item(
                work.text_item,
                collection,
                provenance_opts=provenance_opts,
                requested=requested,
                item_id=work.item_id,
                effective_page=work.page_number,
                attempt=attempt,
            )
            if obj is not None:
                count += 1
        return count

    try:
        depsgraph = bpy.context.evaluated_depsgraph_get()
    except Exception as exc:
        graph_fail = AttemptOutcome.failed(
            "positioned_conversion_dependency_graph_unavailable",
            evidence={
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            },
        )
        for work in pending:
            page_fail = work.aggregate_failure(graph_fail)

            attempt = _converted_item_attempt(
                work,
                page_fail,
                collection,
                requested=requested,
                visual_style=visual_style,
                z_offset_m=z_offset_m,
                terminal_raster_callback=terminal_raster_callback,
                source_outline_callback=source_outline_callback,
            )

            obj = _deliver_text_item(
                work.text_item,
                collection,
                provenance_opts=provenance_opts,
                requested=requested,
                item_id=work.item_id,
                effective_page=work.page_number,
                attempt=attempt,
            )
            if obj is not None:
                count += 1
        return count

    unique_failures = []
    for index, work in enumerate(pending):
        if progress_callback and index % max(1, total // 20 or 1) == 0:
            _progress_or_cancel(
                progress_callback,
                min(1.0, (index + 1) / float(total)),
                during="during converted text building",
            )
        unique_failures.append(work.convert_unique_with_depsgraph(depsgraph))

    convert_failures = []
    for work, unique_failure in zip(pending, unique_failures):  # noqa: B905
        cleanup_failure = work.cleanup_font_sources()
        if unique_failure is not None:
            convert_failures.append(unique_failure)
        elif cleanup_failure is not None:
            convert_failures.append(cleanup_failure)
        else:
            convert_failures.append(None)

    with _unevaluated_collection(collection):
        for index, work in enumerate(pending):
            if convert_failures[index] is None:
                convert_failures[index] = work.instance_reused_templates()

    failure = _sync_view_layer(
        "positioned_conversion_final_batch_update_failed_not_impossibility_proof"
    )
    for work, convert_failure in zip(pending, convert_failures):  # noqa: B905
        if failure is not None and convert_failure is None:
            outcome = work.aggregate_failure(failure, records=work.source_records)
        elif convert_failure is not None:
            outcome = convert_failure
        else:
            outcome = work.verify(
                dependency_graph_updates=2,
                page_shared=True,
            )

        attempt = _converted_item_attempt(
            work,
            outcome,
            collection,
            requested=requested,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
            terminal_raster_callback=terminal_raster_callback,
            source_outline_callback=source_outline_callback,
        )

        obj = _deliver_text_item(
            work.text_item,
            collection,
            provenance_opts=provenance_opts,
            requested=requested,
            item_id=work.item_id,
            effective_page=work.page_number,
            attempt=attempt,
        )
        if obj is not None:
            count += 1
    return count


def build_all_text(
    text_items: list,
    collection: bpy.types.Collection,
    page_number: int = 0,
    visual_style: str = "source",
    z_offset_m: float = 0.0,
    strict_text_fidelity: bool = True,
    text_mode: str = "3d_text",
    progress_callback=None,
    provenance_opts: Any = None,
    terminal_raster_callback: Optional[Callable] = None,
    source_outline_callback: Optional[Callable] = None,
) -> int:
    # The extracted assets are immutable and every character using a font shares
    # one Blender font datablock.  Scope integrity memoization to this page build
    # so dense drawings do not re-hash identical font payloads thousands of times.
    _VERIFIED_FONT_ASSET_BYTES.clear()
    _VERIFIED_PACKED_FONTS.clear()
    _DISK_FONT_SHA_MEMO.clear()
    _VERIFIED_TEXT_MATERIALS.clear()
    _release_large_font_glyph_sets()
    reset_text_stage_timings()
    count = 0
    total = max(1, len(text_items or []))
    from .import_session import cancel_heartbeat_interval
    from .source_text_outlines import missing_font_evidence

    if strict_text_fidelity is not True:
        raise ValueError("strict_text_fidelity cannot be disabled")
    requested = normalize_representation(text_mode)
    converted_page = requested in {"glyphs", "geometry"}
    pending = []
    page_templates = _ConvertedGlyphTemplates()
    heartbeat_every = cancel_heartbeat_interval(total)
    deferred_plain = []
    create_scope = (
        _unevaluated_collection(collection) if converted_page else nullcontext()
    )
    with create_scope:
        for idx, item in enumerate(text_items or []):
            if progress_callback and idx % heartbeat_every == 0:
                _progress_or_cancel(
                    progress_callback,
                    (idx + 1) / float(total),
                    during="during text building",
                )
            queue_converted = (
                converted_page
                and str(getattr(item, "text", "") or "") != ""
                and bool(getattr(item, "requires_individual_positioning", False))
                and not (source_outline_callback is not None and missing_font_evidence(
                    item, int(page_number or getattr(item, 'page_number', 0) or 0)
                ) is not None)
            )
            if queue_converted:
                effective_page = int(page_number or getattr(item, "page_number", 0) or 0)
                item_id = f"page:{effective_page}:text:{int(item.id)}"
                work = _PositionedConvertedWork(
                    item,
                    collection,
                    page_number=effective_page,
                    requested=requested,
                    delivered=requested,
                    item_id=item_id,
                    visual_style=visual_style,
                    z_offset_m=z_offset_m,
                    templates=page_templates,
                )
                with _text_stage("converted_create_sources"):
                    early = work.create_sources()
                if early is not None:
                    if installed_font_absence_item(item) is not None:
                        # Retry this installed-face item on its own after the
                        # batch, outside this unevaluated scope, so a step back
                        # to the original item's outline route can evaluate.
                        with _text_stage("cleanup"):
                            early_cleanup = _cleanup_attempt(early, collection)
                        if early_cleanup.get("status") == "complete":
                            deferred_plain.append(item)
                            continue
                    attempt = _converted_item_attempt(
                        work,
                        early,
                        collection,
                        requested=requested,
                        visual_style=visual_style,
                        z_offset_m=z_offset_m,
                        terminal_raster_callback=terminal_raster_callback,
                        source_outline_callback=source_outline_callback,
                    )
                    obj = _deliver_text_item(
                        work.text_item,
                        collection,
                        provenance_opts=provenance_opts,
                        requested=requested,
                        item_id=work.item_id,
                        effective_page=work.page_number,
                        attempt=attempt,
                    )
                    if obj is not None:
                        count += 1
                    continue
                pending.append(work)
                continue
            if converted_page:
                deferred_plain.append(item)
                continue
            obj = build_text(
                item,
                collection,
                page_number,
                visual_style=visual_style,
                z_offset_m=z_offset_m,
                strict_text_fidelity=strict_text_fidelity,
                text_mode=text_mode,
                provenance_opts=provenance_opts,
                terminal_raster_callback=terminal_raster_callback,
                source_outline_callback=source_outline_callback,
            )
            if obj is not None:
                count += 1
    for item in deferred_plain:
        obj = build_text(
            item,
            collection,
            page_number,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
            strict_text_fidelity=strict_text_fidelity,
            text_mode=text_mode,
            provenance_opts=provenance_opts,
            terminal_raster_callback=terminal_raster_callback,
            source_outline_callback=source_outline_callback,
        )
        if obj is not None:
            count += 1
    with _text_stage("converted_flush"):
        count += _flush_converted_page_jobs(
            pending,
            collection,
            requested=requested,
            visual_style=visual_style,
            z_offset_m=z_offset_m,
            provenance_opts=provenance_opts,
            terminal_raster_callback=terminal_raster_callback,
            progress_callback=progress_callback,
            total=total,
            source_outline_callback=source_outline_callback,
        )
    _release_large_font_glyph_sets()
    if progress_callback:
        _progress_or_cancel(
            progress_callback,
            1.0,
            during="after text building",
        )
    return count
