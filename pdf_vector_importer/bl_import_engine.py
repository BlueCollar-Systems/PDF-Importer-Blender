# -*- coding: utf-8 -*-
# bl_import_engine.py — Main import orchestrator for Blender
# Copyright (c) 2024-2026 BlueCollar Systems — BUILT. NOT BOUGHT.
# License: MIT
"""
Top-level import pipeline that ties together pdfcadcore extraction,
optional recognition, and Blender geometry/text building.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import bpy

from .dependency_manager import check_pymupdf, ensure_lib_path
from .packed_assets import pack_and_verify_bytes
from .image_soft_mask import combine_image_soft_mask
from .pdfcadcore import (
    ImportConfig, extract_page, iter_pages, recognition, reset_ids,
    classify_page_content, drawings_need_text_counts, tag_hatch_primitives,
    cleanup_primitives,
)
from .bl_geometry_builder import build_page
from .bl_text_builder import build_all_text, cleanup_delivery_outcome, text_stage_timings
from .pdfcadcore.drawing_clips import (
    ClipAwareDrawings,
    clip_fill_issues,
    get_clip_aware_drawings,
    summarize_clip_fill_issues,
)
from .pdfcadcore.glyph_code_recovery import (
    glyph_code_delivery_block,
    glyph_code_issues as core_glyph_code_issues,
    merge_glyph_code_blocks,
    summarize_glyph_code_block,
)
from .pdfcadcore.primitive_extractor import (
    _page_rotation_transform,
    _transform_pdf_point,
)
from .text_delivery import normalize_representation
from .transparent_assets import (
    BLENDER_SAFE_TRANSPARENT_PNG as _BLENDER_SAFE_TRANSPARENT_PNG,
)

_MM_PER_PT = 25.4 / 72.0
_MM_TO_M = 0.001
_AUTO_RECOGNITION_PRIMITIVE_LIMIT = 20_000
_AUTO_RECOGNITION_TEXT_LIMIT = 3_000
_AUTO_RECOGNITION_PAGE_AREA_MM2_LIMIT = 12_000_000.0
_INLINE_IMAGE_COMPOSITE_THRESHOLD = 256
_IMAGES_ONLY_COMPOSITE_MAX_PIXELS = 16_000_000


class IncompleteImportError(RuntimeError):
    """The report was written, but one or more mandatory deliveries failed."""

    def __init__(self, failures, stats):
        self.failures = tuple(str(value) for value in failures if str(value))
        self.stats = stats
        self.report_path = str(stats.get("import_report_path") or "")
        report_hint = f" Report: {self.report_path}." if self.report_path else ""
        super().__init__(
            "PDF import is incomplete: "
            + "; ".join(self.failures)
            + "."
            + report_hint
        )


class EmbeddedImageDeliveryError(RuntimeError):
    """An embedded image cannot be decoded with its required transparency."""


class NothingToResumeError(ValueError):
    """Resume was asked for, but no import of this PDF with these settings was left unfinished.

    Nothing failed and nothing was changed, so the dialog shows this as a
    plain notice, not as "PDF import failed".
    """


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "off", "no"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _skip_semantic_recognition_for_speed(page_data) -> Optional[str]:
    """Return a reason when generic recognition should be skipped for a heavy page."""
    if _env_bool("BC_BL_FORCE_AUTO_RECOGNITION", False):
        return None

    primitive_limit = max(1, _env_int(
        "BC_BL_AUTO_RECOGNITION_MAX_PRIMITIVES",
        _AUTO_RECOGNITION_PRIMITIVE_LIMIT,
    ))
    text_limit = max(1, _env_int(
        "BC_BL_AUTO_RECOGNITION_MAX_TEXT",
        _AUTO_RECOGNITION_TEXT_LIMIT,
    ))
    area_limit = max(1.0, _env_float(
        "BC_BL_AUTO_RECOGNITION_MAX_AREA_MM2",
        _AUTO_RECOGNITION_PAGE_AREA_MM2_LIMIT,
    ))

    primitive_count = len(getattr(page_data, "primitives", []) or [])
    text_count = len(getattr(page_data, "text_items", []) or [])
    try:
        page_area = float(getattr(page_data, "width", 0.0) or 0.0) * float(getattr(page_data, "height", 0.0) or 0.0)
    except (TypeError, ValueError):
        page_area = 0.0

    if primitive_count > primitive_limit:
        return f"{primitive_count} primitives > {primitive_limit}"
    if text_count > text_limit:
        return f"{text_count} text spans > {text_limit}"
    if page_area > area_limit and (primitive_count + text_count) > (primitive_limit // 2):
        return f"{page_area:.0f} mm^2 page with {primitive_count + text_count} entities"
    return None


def _default_import_report_path(filepath: str) -> str:
    base = os.path.splitext(os.path.basename(filepath))[0]
    # Each run owns its report and sibling provenance/parts artifacts.
    # Other hosts and simultaneous imports may use the same PDF basename.
    run_dir = tempfile.mkdtemp(prefix="bcs-blender-import-")
    return os.path.join(run_dir, f"{base}_import_report.json")


def _addon_preferences():
    """This add-on's preferences, or None outside Blender or when not registered."""
    try:
        addon = bpy.context.preferences.addons.get("pdf_vector_importer")
        return getattr(addon, "preferences", None)
    except Exception:
        return None


def _sha256_path(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _discard_page_collection(page_collection) -> None:
    """Remove only the incomplete current-page objects and collection."""
    for obj in list(getattr(page_collection, "all_objects", ()) or ()):
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
    try:
        bpy.data.collections.remove(page_collection)
    except TypeError:
        try:
            bpy.data.collections.remove(page_collection, do_unlink=True)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
    except (AttributeError, RuntimeError, ValueError):
        pass


def _clip_text_page_guarded(page_collection, provenance_opts, stats, *, page_number,
                            width_mm, height_mm):
    """Trim edge text to the sheet; never discard the sheet over it.

    A letter whose trim cannot be proven stays as delivered (untrimmed) and is
    listed in stats["text_page_edge_warnings"]; the sheet's lines and every
    other letter stay, and later sheets are still imported.
    """
    from .text_page_clip import clip_delivered_page_text

    records = getattr(provenance_opts, "_text_delivery_records", ()) or ()
    try:
        result = clip_delivered_page_text(
            page_collection, records,
            page_number=page_number, width_mm=width_mm, height_mm=height_mm)
        skipped = list(getattr(result, "skipped", ()) or ())
        reason = "letters left untrimmed at the sheet edge"
    except Exception as error:
        skipped = [
            dict(entry)
            for record in records
            if isinstance(record, dict) and record.get("page") == page_number
            for entry in record.get("page_viewport_clip_skipped") or ()
        ]
        reason = f"{type(error).__name__}: {error}"
        result = None
    if skipped or result is None:
        stats.setdefault("text_page_edge_warnings", []).append({
            "page": page_number, "reason": reason, "stage": "page_viewport",
            "skipped_items": skipped,
        })
    return True


def _importer_version() -> str:
    try:
        from . import bl_info

        version = bl_info.get("version", "")
        if isinstance(version, (tuple, list)):
            return ".".join(str(part) for part in version)
        return str(version or "")
    except (ImportError, AttributeError, TypeError):
        return ""


def _blender_host_version() -> str:
    try:
        version = getattr(getattr(bpy, "app", None), "version", "")
        if isinstance(version, (tuple, list)):
            return ".".join(str(part) for part in version)
        return str(version or "")
    except (AttributeError, TypeError):
        return ""


def _pymupdf_version() -> str:
    try:
        from .pdfcadcore.fitz_loader import import_fitz
        from .dependency_manager import get_lib_dir

        fitz = import_fitz(prefer_lib_dir=str(get_lib_dir()))
        return str(getattr(fitz, "__version__", "") or "")
    except (ImportError, RuntimeError, OSError):
        return ""


def estimate_import_complexity(**kwargs) -> Dict[str, Any]:
    """Public Blender wrapper for the representation-aware work estimate."""
    from .import_session import estimate_import_complexity as _estimate

    return _estimate(**kwargs)


def runtime_package_identity() -> Dict[str, Any]:
    """Return and verify the exact installed add-on identity."""
    from .build_identity import runtime_package_identity as _identity

    return _identity()


def safe_runtime_package_identity() -> Dict[str, Any]:
    """Identity for the report, degrading to a status instead of raising.

    A tree that no longer hashes to its release manifest is a fact worth
    recording, not a reason to destroy an import. Raising here escaped
    write_import_report, landed in `import_report_error`, and was terminal --
    so one stray file in the add-on directory made every later import fail,
    permanently and with no way for the user to connect cause to effect.

    The add-on can cause this to itself: installing PyMuPDF writes into its own
    package directory, and anything the packager stripped from the published
    ZIP but the runtime hasher still counts can never hash equal again.

    Verification is not weakened -- a mismatch is still reported, and callers
    that require a verified identity can check `status`.
    """
    from .build_identity import BuildIdentityError

    try:
        return dict(runtime_package_identity())
    except BuildIdentityError as exc:
        return {"status": "modified_install", "error": str(exc)}
    except (OSError, ValueError, TypeError) as exc:
        return {
            "status": "identity_unavailable",
            "error": f"{type(exc).__name__}: {exc}",
        }


def _merge_scale_into_stats(stats: Dict, page_data) -> None:
    """Accumulate resolved_scale telemetry for import_report cross-check."""

    rs = getattr(page_data, "resolved_scale", None)
    if not rs:
        return
    try:
        confidence = float(getattr(rs, "confidence", 0) or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    factor = getattr(rs, "factor", None)
    if confidence <= 0 and not factor:
        return

    payload = {
        "factor": factor,
        "notation": getattr(rs, "notation", None),
        "source": getattr(rs, "source", None),
        "confidence": confidence,
        "fallback_reason": getattr(rs, "fallback_reason", None),
    }
    current = stats.get("resolved_scale")
    if not current or confidence > float(current.get("confidence", 0) or 0):
        stats["resolved_scale"] = payload

    hints = stats.setdefault(
        "scale_hints",
        {
            "title_block_detected": False,
            "dimension_count": 0,
            "alternate_scale_factors": [],
        },
    )
    if factor and confidence > 0:
        try:
            alt = float(factor)
            alts = list(hints.get("alternate_scale_factors") or [])
            if alt not in alts:
                alts.append(alt)
                hints["alternate_scale_factors"] = sorted(alts)
        except (TypeError, ValueError):
            pass
    if str(getattr(rs, "source", "") or "") == "titleblock":
        hints["title_block_detected"] = True


def _text_fallback_from_provenance(provenance_opts: Any) -> Optional[Dict[str, Any]]:
    """Return an aggregate fallback while preserving item detail separately."""
    if provenance_opts is None:
        return None
    delivery = _text_delivery_from_provenance(provenance_opts)
    groups: Dict[tuple[str, str, str], int] = {}
    for record in delivery["items"]:
        if record.get("status") != "delivered" or not record.get("fallback_used"):
            continue
        requested = str(record.get("requested_representation") or "").strip().lower()
        delivered = str(record.get("final_representation") or "").strip().lower()
        if not requested or not delivered or requested == delivered:
            continue
        reason = "item_specific_impossibility"
        for attempt in list(record.get("attempts") or []):
            if not isinstance(attempt, dict):
                continue
            if attempt.get("status") == "impossible":
                reason = str(attempt.get("reason") or reason)
                break
        key = (requested, delivered, reason)
        groups[key] = int(groups.get(key, 0) or 0) + 1
    if groups:
        requested_values = sorted({key[0] for key in groups})
        delivered_values = sorted({key[1] for key in groups})
        reason_values = sorted({key[2] for key in groups})
        return {
            "requested": requested_values[0] if len(requested_values) == 1 else "mixed_requested",
            "delivered": delivered_values[0] if len(delivered_values) == 1 else "mixed_item_specific",
            "reason": (
                reason_values[0]
                if len(reason_values) == 1
                else "multiple_item_specific_reasons; see extra.text_delivery.items"
            ),
            "count": sum(groups.values()),
        }
    if delivery["items"]:
        return None
    try:
        records = list(getattr(provenance_opts, "_text_mode_fallbacks", []) or [])
    except (AttributeError, TypeError):
        return None
    for record in records:
        if not isinstance(record, dict):
            continue
        requested = str(record.get("requested") or "").strip().lower()
        delivered = str(record.get("delivered") or "").strip().lower()
        reason = str(record.get("reason") or "").strip()
        if not requested or not delivered or requested == delivered:
            continue
        try:
            count = max(0, int(record.get("count", 0) or 0))
        except (TypeError, ValueError):
            count = 0
        return {
            "requested": requested,
            "delivered": delivered,
            "reason": reason or "unspecified",
            "count": count,
        }
    return None


def _delivered_item_raster_count(provenance_opts: Any) -> int:
    """Count text items whose FINAL delivered representation is a raster patch.

    Item raster patches are image-textured planes (HASHED node material, no
    viewport display colour). They need the same material/texture viewport
    handoff as whole raster pages or the default Solid shading paints each
    patch as a flat grey box (1011 visual oracle, raster text mode).
    """
    try:
        records = list(getattr(provenance_opts, "_text_delivery_records", []) or [])
    except (AttributeError, TypeError):
        return 0
    count = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        status = str(record.get("status") or "").strip().lower()
        final = str(record.get("final_representation") or "").strip().lower()
        if status == "delivered" and final == "raster":
            count += 1
    return count


def _verify_source_page_ledger(record, cache, *, source_pdf_path=None):
    """Authenticate each page once per final/report pass, never cache native reads across passes."""
    from .source_text_outlines import digest, verify_page_ledger_collection

    if record.get('status') == 'verified_zero_ink':
        reference = record['zero_ink_proof']['source_record'].get('source_page_ledger')
        owner = record.get('page_collection')
    else:
        attempt = next((row for row in reversed(record.get('attempts', ()))
                        if row.get('status') == 'delivered'), {})
        evidence = attempt.get('evidence', {})
        reference = evidence.get('source_page_ledger')
        owner = evidence.get('page_collection')
        for entity in record.get('final_state_verification', {}).get('entities', ()):
            native_reference = entity.get('source_outline', {}).get('source_page_ledger')
            if native_reference != reference:
                raise ValueError('final native source page occurrence reference differs')
    if reference is None:
        return None
    if record.get('page') != reference.get('page_number'):
        raise ValueError('source page occurrence reference belongs to another page')
    key = (owner, digest(reference))
    if key not in cache:
        collection = bpy.data.collections.get(owner)
        if collection is None:
            raise ValueError('source page occurrence collection missing')
        proof = verify_page_ledger_collection(collection, reference, collections=bpy.data.collections)
        ledger = json.loads(collection['pdf_source_page_ledger_json'])['ledger']
        if source_pdf_path is not None and _sha256_path(source_pdf_path) != reference['pdf_sha256']:
            raise ValueError('source PDF changed after page occurrence qualification')
        cache[key] = proof, set(ledger['canonical_item_ids'])
    proof, item_ids = cache[key]
    if record.get('item_id') not in item_ids:
        raise ValueError('canonical item is absent from source page occurrence ledger')
    return proof


def _text_delivery_from_provenance(provenance_opts: Any, *, source_pdf_path=None) -> Dict[str, Any]:
    """Build the complete, item-scoped text delivery report payload."""
    try:
        raw_records = list(getattr(provenance_opts, "_text_delivery_records", []) or [])
    except (AttributeError, TypeError):
        raw_records = []
    records = [dict(record) for record in raw_records if isinstance(record, dict)]
    requested_counts: Dict[str, int] = {}
    final_counts: Dict[str, int] = {}
    delivered = 0
    verified_zero_ink = 0
    fallback = 0
    failed_ids = []
    page_ledger_cache = {}
    for record in records:
        if record.get('status') in ('delivered', 'verified_zero_ink'):
            try:
                _verify_source_page_ledger(record, page_ledger_cache, source_pdf_path=source_pdf_path)
            except (AttributeError, KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
                record.update(status='failed', reason='source_page_ledger_unverified', detail=str(exc))
        requested = str(record.get("requested_representation") or "").strip().lower()
        final = str(record.get("final_representation") or "").strip().lower()
        status = str(record.get("status") or "failed").strip().lower()
        if requested:
            requested_counts[requested] = int(requested_counts.get(requested, 0) or 0) + 1
        if final:
            final_counts[final] = int(final_counts.get(final, 0) or 0) + 1
        if status == "delivered" and final:
            delivered += 1
            if bool(record.get("fallback_used")) and final != requested:
                fallback += 1
        elif status == 'verified_zero_ink':
            try:
                from .source_text_outlines import verify_zero_ink_delivery, verify_zero_ink_collection

                verify_zero_ink_delivery(record)
                if sum(row.get('item_id') == record['item_id'] for row in records) != 1:
                    raise ValueError('duplicate canonical zero-ink identity')
                collection = bpy.data.collections.get(record['page_collection'])
                if collection is None:
                    raise ValueError('zero-ink page collection missing')
                peers = [row for row in records if row.get('page_collection') == collection.name]
                verify_zero_ink_collection(collection, peers)
                verified_zero_ink += 1
            except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
                failed_ids.append(str(record.get('item_id') or '<unknown>'))
        else:
            failed_ids.append(str(record.get("item_id") or "<unknown>"))
    return {
        "schema": "bcs.text_delivery/1.0",
        "summary": {
            "source_items": len(records),
            "delivered_items": delivered,
            "verified_zero_ink_items": verified_zero_ink,
            "fallback_items": fallback,
            "failed_items": len(failed_ids),
            "requested_counts": dict(sorted(requested_counts.items())),
            "final_counts": dict(sorted(final_counts.items())),
            "failed_item_ids": failed_ids,
        },
        "items": records,
    }


def _write_resume_checkpoint_guarded(
    checkpoint_path: str,
    state: Any,
    stats: Dict,
) -> bool:
    """Checkpoint after a page without letting the filesystem end the import.

    This runs inside the page loop, so an unguarded OSError here threw away
    every page already delivered -- to protect a file whose only purpose is
    making a *future* run resumable. Losing resume support is a real loss, so
    it is recorded on stats and surfaced, but it is not a delivery failure.

    The writer is resolved through module globals first so tests can substitute
    it; import_pdf imports the real one locally.
    """
    writer = globals().get("write_resume_checkpoint")
    if writer is None:  # pragma: no cover - exercised via import_pdf
        from .import_session import write_resume_checkpoint as writer
    try:
        writer(checkpoint_path, state)
        return True
    except OSError as exc:
        stats["resume_unavailable"] = f"{type(exc).__name__}: {exc}"
        return False


def _import_housekeeping_warnings(stats: Dict) -> List[str]:
    """Non-delivery problems worth surfacing that must NOT discard the import.

    Both of these are evaluated after every page has been delivered, raster
    floor included, so no rung of the ladder can rescue them and failing on
    them throws away work that already succeeded. The operator surfaces both
    to the user and still reports the import as finished.
    """
    warnings: List[str] = []
    report_error = str(stats.get("import_report_error") or "").strip()
    if report_error:
        warnings.append(f"mandatory import report failed ({report_error})")
    cleanup_error = str(stats.get("temp_cleanup_error") or "").strip()
    if cleanup_error:
        warnings.append(f"owned temporary cleanup failed ({cleanup_error})")
    return warnings


def _terminal_import_failures(config: Dict, stats: Dict, provenance_opts: Any) -> List[str]:
    """Return mandatory delivery failures that must make import_pdf fail closed.

    DELIVERY only -- text, raster, geometry. Housekeeping failures (writing the
    report, deleting our scratch directory) are deliberately excluded: they
    cannot un-deliver content that is already in the scene, and treating them
    as terminal destroyed completed imports over transient conditions such as
    an antivirus lock on the temp directory. The `finally` block already
    retries that same rmtree and ignores the error, so the cleanup reported as
    fatal here has usually succeeded moments later.

    See _import_housekeeping_warnings for where those now go.
    """
    if bool(stats.get("cancelled")):
        return []
    failures: List[str] = []

    summary = _text_delivery_from_provenance(provenance_opts)["summary"]
    text_mode = str(config.get("text_mode") or "3d_text").strip().lower()
    import_text = bool(config.get("import_text", True)) and text_mode != "none"
    required = int(stats.get("text_source_spans", 0) or 0) if import_text else 0
    recorded = int(summary["source_items"])
    delivered = int(summary["delivered_items"])
    failed = int(summary["failed_items"])
    zero_ink = int(summary['verified_zero_ink_items'])
    if required > 0 and (recorded != required or delivered + zero_ink != required or failed != 0):
        failures.append(
            "text delivery failed "
            f"(required={required}, recorded={recorded}, delivered={delivered}, zero_ink={zero_ink}, failed={failed})"
        )
    elif stats.get("text_final_state_failures"):
        # The sheet is kept now, so a removed item must still be reported here.
        failures.append(
            f"final text check failed ({len(stats['text_final_state_failures'])} item(s))"
        )

    raster_failures = list(stats.get("raster_delivery_failures") or [])
    if raster_failures:
        failures.append(f"raster delivery failed ({len(raster_failures)} attempt(s))")

    geometry_failures = [
        issue
        for issue in list(stats.get("geometry_delivery_issues") or [])
        if isinstance(issue, dict)
        and str(issue.get("status") or "").strip().lower()
        not in {"verified", "skipped"}
    ]
    if geometry_failures:
        failures.append(f"geometry delivery failed ({len(geometry_failures)} primitive(s))")
    if stats.get("text_page_viewport_failures"):
        failures.append("source page text verification failed")

    return failures


_CLIP_FILL_ISSUE_CAP = 200
_CLIP_FILL_COUNTERS = ("resolved_exactly", "dropped_invisible", "approximated", "dropped")


def _new_clip_fill_delivery() -> Dict[str, Any]:
    """Empty clip-fill tally. JSON-serializable, so it survives cancel/resume."""
    tally: Dict[str, Any] = {key: 0 for key in _CLIP_FILL_COUNTERS}
    tally.update(by_action={}, issues=[], issues_truncated=False, warning_pages=[])
    return tally


def _clip_fill_count(value: Any) -> int:
    """A tally counter as an int; a damaged restored checkpoint must not raise."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _record_clip_fill_issues(stats: Dict, page_num: int, core_issues, build_drops) -> None:
    """Tally one vector page's clipped fills into stats["clip_fill_delivery"].

    Never a terminal failure: a fill that could not be drawn is left out and
    reported, the document still imports. Info-level issues run to thousands per
    sheet, so they are only counted; warning-level records are kept (capped).
    A fill the resolver handled but the builder then dropped counts once, as
    the drop.
    """
    tally = stats.get("clip_fill_delivery")
    if not isinstance(tally, dict):
        tally = stats["clip_fill_delivery"] = {}
    for key, value in _new_clip_fill_delivery().items():
        # A tally restored from an older or damaged checkpoint must not raise here.
        if not isinstance(tally.get(key), type(value)):
            tally[key] = value
    build_drops = [issue for issue in list(build_drops or []) if isinstance(issue, dict)]
    host_dropped = {issue.get("seqno") for issue in build_drops} - {None}
    page_issues = [
        issue
        for issue in list(core_issues or [])
        if isinstance(issue, dict)
        and (issue.get("dropped") or issue.get("seqno") not in host_dropped)
    ] + build_drops
    for issue in page_issues:
        action = str(issue.get("action") or "unknown")
        tally["by_action"][action] = _clip_fill_count(tally["by_action"].get(action)) + 1
        if issue.get("severity") != "warning":
            tally["dropped_invisible" if issue.get("dropped") else "resolved_exactly"] += 1
            continue
        tally["dropped" if issue.get("dropped") else "approximated"] += 1
        if page_num not in tally["warning_pages"]:
            tally["warning_pages"].append(page_num)
        if len(tally["issues"]) < _CLIP_FILL_ISSUE_CAP:
            tally["issues"].append(dict(issue, page=page_num))
        else:
            tally["issues_truncated"] = True


_GLYPH_CODE_ISSUE_CAP = 200


def _record_glyph_code_issues(stats: Dict, page_num: int, issues) -> None:
    """Tally one page's glyph-code records into stats["text_glyph_codes"].

    The shared core records every span a font delivered as raw glyph codes:
    those whose characters it proved (with the route that proved them) and
    those it left exactly as the PDF delivered them. Never a failure - a sheet
    with unproven spans still imports and still draws identically.

    A page of nothing but raw glyph codes produces one record per span, and the
    whole tally is rewritten into the resume checkpoint after every page, so
    what is kept is a merged block capped like the clipped-fill tally beside
    it. The counts stay exact; only the listed records are bounded.
    """
    rows = [
        dict(issue, page=int(page_num))
        for issue in list(issues or [])
        if isinstance(issue, dict)
    ]
    page_block = glyph_code_delivery_block(rows, item_limit=_GLYPH_CODE_ISSUE_CAP)
    if not page_block["spans_examined"]:
        return
    kept = stats.get("text_glyph_codes")
    stats["text_glyph_codes"] = merge_glyph_code_blocks(
        ([kept] if isinstance(kept, dict) else []) + [page_block],
        item_limit=_GLYPH_CODE_ISSUE_CAP,
    )


def _glyph_code_delivery(stats: Dict) -> Dict[str, Any]:
    block = stats.get("text_glyph_codes")
    return block if isinstance(block, dict) else merge_glyph_code_blocks(())


def _clip_fill_warning_line(tally: Any) -> str:
    """One operator sentence per import; '' when no visible fill was affected."""
    if not isinstance(tally, dict):
        return ""
    issues = [issue for issue in list(tally.get("issues") or []) if isinstance(issue, dict)]
    summary = summarize_clip_fill_issues(issues)
    if not summary:
        return ""
    affected = _clip_fill_count(tally.get("dropped")) + _clip_fill_count(tally.get("approximated"))
    if affected > len(issues):
        summary += f"; {affected} fills were affected in all, the report lists the first {len(issues)}"
    pages = _clip_fill_warning_pages(tally, issues)
    if not pages:
        return summary
    named = ", ".join(str(page) for page in pages[:10])
    if len(pages) > 10:
        named += f" and {len(pages) - 10} more"
    return f"{summary} on page{'' if len(pages) == 1 else 's'} {named}"


def _clip_fill_warning_pages(tally: Dict, issues) -> List[int]:
    pages = set()
    for page in list(tally.get("warning_pages") or []) + [issue.get("page") for issue in issues]:
        try:
            if int(page) > 0:
                pages.add(int(page))
        except (TypeError, ValueError):
            continue
    return sorted(pages)


def _clip_fill_delivery_block(stats: Dict) -> Optional[Dict[str, Any]]:
    """extra.clip_fill_delivery for the report; None when the run kept no tally."""
    tally = stats.get("clip_fill_delivery")
    if not isinstance(tally, dict):
        return None
    issues = [dict(issue) for issue in list(tally.get("issues") or []) if isinstance(issue, dict)]
    block: Dict[str, Any] = {key: _clip_fill_count(tally.get(key)) for key in _CLIP_FILL_COUNTERS}
    by_action = tally.get("by_action")
    block["by_action"] = {
        str(action): _clip_fill_count(count)
        for action, count in (by_action if isinstance(by_action, dict) else {}).items()
    }
    block["issues"] = issues[:_CLIP_FILL_ISSUE_CAP]
    block["issues_truncated"] = bool(tally.get("issues_truncated")) or len(issues) > _CLIP_FILL_ISSUE_CAP
    block["warning_pages"] = _clip_fill_warning_pages(tally, issues)
    block["summary"] = _clip_fill_warning_line(tally)
    return block


class _ClipFillPoint:
    """x/y stand-in for a cut clip-path point the resolver returned as a bare tuple."""

    __slots__ = ("x", "y")

    def __init__(self, x, y):
        self.x = float(x)
        self.y = float(y)


def _readable_clip_fill_rows(rows) -> Optional[ClipAwareDrawings]:
    """Resolver rows with every compound clip-fill point readable by extract_page.

    A clip path made only of re/qu items leaves the resolver no point whose type
    it can copy, so it cuts that path into bare (x, y) tuples, and extract_page
    reads line ends by attribute only. None when no row had to change. The
    issues ride along: they are lost with the list object otherwise.
    """
    readable, changed = [], False
    for row in rows:
        items = list(row.get("items") or ()) if row.get("bcs_compound_clip_fill") else []
        if all(hasattr(point, "x") for item in items if item[0] in ("l", "c") for point in item[1:]):
            readable.append(row)
            continue
        changed = True
        readable.append(dict(row, items=[
            (item[0], *(point if hasattr(point, "x") else _ClipFillPoint(*point) for point in item[1:]))
            if item[0] in ("l", "c") else item
            for item in items
        ]))
    return ClipAwareDrawings(readable, clip_fill_issues(rows)) if changed else None


def _extract_page_with_readable_clip_fills(doc, page_num: int, extract_kwargs: Dict, error: Exception):
    """Second attempt at a page extract_page refused, on clip-fill rows it can read.

    One clipped fill must not cost the document. ``error`` is re-raised as it was
    when the page's clip fills were not what stopped the extraction.
    """
    from .import_session import ImportCancelledError

    rows = None
    if not isinstance(error, ImportCancelledError):
        try:
            page = doc.load_page(page_num - 1)
            rows = _readable_clip_fill_rows(get_clip_aware_drawings(page))
        except Exception:
            rows = None
    if rows is None:
        raise error
    return extract_page(page, page_num, drawings=rows, **extract_kwargs)


def write_import_report(
    filepath: str,
    config: Dict,
    stats: Dict,
    *,
    import_mode: str = "auto",
    raster_pages: int = 0,
    output_path: Optional[str] = None,
    provenance_opts: Any = None,
) -> str:
    """Emit bcs.import_report/1.1 JSON for one import run."""
    from .audit_mode import audit_enabled
    from .pdfcadcore.import_report import build_actual_text_entity_types, build_import_report

    path = (
        output_path
        or config.get("import_report_path")
        or _default_import_report_path(filepath)
    )
    elapsed = float(stats.get("elapsed", 0.0) or 0.0)
    text_delivery = _text_delivery_from_provenance(provenance_opts, source_pdf_path=filepath)
    text_delivery_summary = text_delivery["summary"]
    text_fallback = _text_fallback_from_provenance(provenance_opts)
    raster_delivery_failures = []
    for record in list(stats.get("raster_delivery_failures") or []):
        if not isinstance(record, dict):
            continue
        try:
            page = int(record.get("page", 0) or 0)
        except (TypeError, ValueError):
            page = 0
        stage = str(record.get("stage") or "").strip()
        reason = str(record.get("reason") or "").strip()
        if page > 0 and stage and reason:
            raster_delivery_failures.append({
                "page": page,
                "stage": stage,
                "reason": reason,
            })
    geometry_delivery_issues = [
        dict(record)
        for record in list(stats.get("geometry_delivery_issues") or [])
        if isinstance(record, dict)
    ]
    geometry_delivery_failures = [
        record
        for record in geometry_delivery_issues
        if str(record.get("status") or "").strip().lower()
        not in {"verified", "skipped"}
    ]
    if (
        raster_delivery_failures
        and isinstance(text_fallback, dict)
        and str(text_fallback.get("delivered") or "").strip().lower() == "raster"
    ):
        text_fallback = None
    raster_is_fallback = raster_pages > 0 and import_mode != "raster"
    geometry_approximations = [
        record
        for record in geometry_delivery_issues
        if str(record.get("status") or "").strip().lower() == "verified"
    ]
    text_fallback_attempted = any(
        bool(record.get("fallback_attempted"))
        or len(tuple(record.get("attempts") or ())) > 1
        for record in text_delivery["items"]
    )
    # Kept in a lesser form instead of failing the sheet: letters left
    # untrimmed at the sheet edge, items not re-checked after the sheet moved,
    # a sheet kept without the pictures that could not be placed.
    text_page_edge_warnings = [
        row for row in list(stats.get("text_page_edge_warnings") or []) if isinstance(row, dict)
    ]
    text_final_state_warnings = [
        row for row in list(stats.get("text_final_state_warnings") or []) if isinstance(row, dict)
    ]
    sheets_kept_without_pictures = any(
        record.get("stage") == "embedded_image" for record in raster_delivery_failures
    )
    sheet_step_downs = bool(
        text_page_edge_warnings or text_final_state_warnings or sheets_kept_without_pictures
    )
    fallback_used = (
        raster_is_fallback
        or bool(geometry_approximations)
        or int(text_delivery_summary["fallback_items"]) > 0
        or text_fallback is not None
        or sheet_step_downs
    )
    fallback_attempted = (
        fallback_used
        or text_fallback_attempted
        or bool(raster_delivery_failures and import_mode != "raster")
    )
    if raster_is_fallback:
        fallback_reason = f"raster_fallback_{raster_pages}_page{'s' if raster_pages != 1 else ''}"
    elif int(text_delivery_summary["fallback_items"]) > 0:
        count = int(text_delivery_summary["fallback_items"])
        fallback_reason = f"text_fallback_{count}_item{'s' if count != 1 else ''}"
    elif geometry_approximations:
        count = len(geometry_approximations)
        fallback_reason = f"geometry_approximation_{count}_primitive{'s' if count != 1 else ''}"
    elif text_page_edge_warnings:
        fallback_reason = "sheet_edge_text_left_untrimmed"
    elif text_final_state_warnings:
        fallback_reason = "text_kept_without_post_move_recheck"
    elif sheets_kept_without_pictures:
        fallback_reason = "sheet_kept_without_unplaceable_pictures"
    else:
        fallback_reason = None
    from .pdfcadcore.fitz_loader import sample_process_mb

    phases = dict(stats.get("performance_phases") or {})
    if elapsed > 0 and "total_ms" not in phases:
        phases["total_ms"] = elapsed * 1000.0
    helpers_ms = dict(stats.get("helper_timings_ms") or {})
    text_source_spans = int(stats.get("text_source_spans", stats.get("text_items", 0)) or 0)
    text_glyph_estimate = int(stats.get("text_glyph_estimate", 0) or 0)
    bootstrap_text_items = list(stats.get("parts_bootstrap_text_items") or [])
    try:
        delivered_text_counts = getattr(provenance_opts, "_text_delivered_entity_counts", None)
    except AttributeError:
        delivered_text_counts = None
    if not isinstance(delivered_text_counts, dict):
        delivered_text_counts = None
    font_rendered = None
    if delivered_text_counts:
        try:
            font_rendered = any(
                int(delivered_text_counts.get(bucket, 0) or 0) > 0
                for bucket in ("native_label", "native_text", "native_3d_text")
            )
        except (TypeError, ValueError):
            font_rendered = None

    text_mode = str(config.get("text_mode") or "3d_text")
    import_text_enabled = bool(config.get("import_text", True)) and text_mode != "none"
    delivery_source_items = int(text_delivery_summary["source_items"])
    delivery_delivered_items = int(text_delivery_summary["delivered_items"])
    delivery_zero_ink_items = int(text_delivery_summary['verified_zero_ink_items'])
    delivery_failed_items = int(text_delivery_summary["failed_items"])
    text_delivery_required = bool(import_text_enabled and text_source_spans > 0)
    text_delivery_verified = bool(
        not text_delivery_required
        or (
            delivery_source_items == text_source_spans
            and delivery_delivered_items + delivery_zero_ink_items == delivery_source_items
            and delivery_failed_items == 0
        )
    )
    terminal_failure = {}
    if not text_delivery_verified:
        terminal_failure["text_delivery"] = {
            "required_source_items": text_source_spans,
            "recorded_source_items": delivery_source_items,
            "delivered_items": delivery_delivered_items,
            'verified_zero_ink_items': delivery_zero_ink_items,
            "failed_items": delivery_failed_items,
            "failed_item_ids": list(text_delivery_summary["failed_item_ids"]),
        }
    if raster_delivery_failures:
        terminal_failure["raster_delivery"] = list(raster_delivery_failures)
    if geometry_delivery_failures:
        terminal_failure["geometry_delivery"] = list(geometry_delivery_failures)
    if stats.get("text_page_viewport_failures"):
        terminal_failure["text_page_viewport"] = list(stats["text_page_viewport_failures"])
    # Recorded, but NOT as a terminal failure: it would otherwise stamp the
    # report result_status "incomplete" for an import that delivered every page
    # and now finishes successfully. See _terminal_import_failures.
    package_identity = safe_runtime_package_identity()
    if isinstance(stats, dict):
        stats["package_identity"] = package_identity
    modified_install = (
        str(package_identity.get("status") or "").strip().lower() == "modified_install"
    )
    from .pdf_paint_proof import declined_svg_pages, declined_svg_warning

    # A skipped optional paint-order check is a warning, never a failure: the
    # page and everything on it were delivered (one warning per page).
    optional_svg_declines = [
        dict(row) for row in list(stats.get("optional_svg_checks_declined") or [])
        if isinstance(row, dict)
    ]
    optional_svg_note = declined_svg_warning(optional_svg_declines)
    from .masked_image_display import masked_image_display_warning

    # A masked image whose verified display plane could not be added stepped
    # down to its source image placement (one warning per image).
    image_display_warnings = [
        dict(row) for row in list(stats.get("verified_image_display_warnings") or [])
        if isinstance(row, dict)
    ]
    image_display_note = masked_image_display_warning(image_display_warnings)
    housekeeping_warnings = {}
    if stats.get("temp_cleanup_error"):
        housekeeping_warnings["temp_cleanup"] = str(stats.get("temp_cleanup_error"))
    if modified_install:
        housekeeping_warnings["package_identity"] = str(
            package_identity.get("error") or "mixed add-on files detected"
        )
    extra = {
        "curves": int(stats.get("curves", 0) or 0),
        "meshes": int(stats.get("meshes", 0) or 0),
        "images": int(stats.get("images", 0) or 0),
        "model_3d_intent": stats.get("model_3d_intent"),
        "model_3d": stats.get("model_3d"),
        "resolved_scale": stats.get("resolved_scale"),
        "final_transparent_annotations": stats.get("final_transparent_annotations", []),
        "source_capsule_footprints": stats.get("source_capsule_footprints", []),
        "source_round_stroke_footprints": stats.get("source_round_stroke_footprints", []),
        "opaque_image_paint_order": stats.get("opaque_image_paint_order", []),
        "verified_opaque_image_displays": stats.get("verified_opaque_image_displays", []),
        "verified_image_display_warnings": image_display_warnings,
        "sheet_scenes": stats.get("sheet_scenes", {}),
        "image_soft_mask_alignments": stats.get("image_soft_mask_alignments", []),
        "opaque_fill_depth_order": stats.get("opaque_fill_depth_order", []),
        "opaque_rectangle_paint_order": stats.get("opaque_rectangle_paint_order", []),
        "terminal_triangle_paint_order": stats.get("terminal_triangle_paint_order", []),
        "compound_fill_paint_order": stats.get("compound_fill_paint_order", []),
        "optional_svg_checks_declined": optional_svg_declines,
        "display_aids": stats.get("display_aids", []),
        "page_raster_decisions": stats.get("page_raster_decisions", []),
        "resume_stack_migration": stats.get("resume_stack_migration"),
        "text_page_viewport_failures": stats.get("text_page_viewport_failures", []),
        "text_page_edge_warnings": text_page_edge_warnings,
        "text_final_state_warnings": text_final_state_warnings,
        "pages_requested": int(stats.get("pages_requested", stats.get("pages", 0)) or 0),
        "audit_mode": bool(stats["audit_mode"]) if "audit_mode" in stats else audit_enabled(),
        "scale_hints": stats.get("scale_hints"),
        "fallback_attempted": bool(fallback_attempted),
        "result_status": (
            "cancelled"
            if bool(stats.get("cancelled"))
            else ("incomplete" if terminal_failure else "success")
        ),
        "package_identity": package_identity,
    }
    if stats.get("resume"):
        extra["resume"] = dict(stats.get("resume") or {})
    if stats.get("complexity"):
        extra["complexity"] = dict(stats.get("complexity") or {})
    if terminal_failure:
        extra["terminal_failure"] = terminal_failure
    if housekeeping_warnings:
        extra["housekeeping_warnings"] = housekeeping_warnings
    if int(text_delivery_summary["source_items"]) > 0:
        extra["text_delivery"] = text_delivery
    from .installed_font_route import installed_font_report

    installed_fonts = installed_font_report(stats, text_delivery.get("items"))
    if installed_fonts is not None:
        extra["installed_fonts"] = installed_fonts
    if text_source_spans > 0 or int(text_delivery_summary["source_items"]) > 0:
        extra["text_representation_delivery"] = {
            "required": text_delivery_required,
            "verified": text_delivery_verified,
            "source_items": delivery_source_items,
            "delivered_items": delivery_delivered_items,
            "verified_zero_ink_items": delivery_zero_ink_items,
            "failed_items": delivery_failed_items,
        }
    if raster_delivery_failures:
        extra["raster_delivery_failures"] = raster_delivery_failures
        extra["raster_delivery_failure_count"] = len(raster_delivery_failures)
    if geometry_delivery_issues:
        extra["geometry_delivery_issues"] = geometry_delivery_issues
        extra["geometry_delivery_issue_count"] = len(geometry_delivery_issues)
    # Clipped fills left out or approximated are warnings, never a terminal
    # failure: one fill must not cost the document (see _record_clip_fill_issues).
    clip_fill_delivery = _clip_fill_delivery_block(stats)
    clip_fill_warnings = 0
    if clip_fill_delivery is not None:
        extra["clip_fill_delivery"] = clip_fill_delivery
        clip_fill_warnings = clip_fill_delivery["dropped"] + clip_fill_delivery["approximated"]
    # Text a font delivered as raw glyph codes: recovered spans name the route
    # that proved them, unproven spans name the font, the page and the codes.
    glyph_code_delivery = _glyph_code_delivery(stats)
    glyph_code_warnings = 0
    if glyph_code_delivery["spans_examined"]:
        extra["text_glyph_codes"] = glyph_code_delivery
        glyph_code_warnings = int(glyph_code_delivery["unproven"])
    if stats.get("temp_cleanup_error"):
        extra["temp_cleanup_error"] = str(stats.get("temp_cleanup_error"))
    if int(stats.get("recognition_skipped_pages", 0) or 0) > 0:
        extra["recognition_skipped_pages"] = int(stats.get("recognition_skipped_pages", 0) or 0)
    # TEXTMODE-1 item 12: unknown text_mode strings are normalized to the
    # 3d_text default loudly — the report notes what the input actually was.
    try:
        normalized_from = getattr(
            provenance_opts, "_text_mode_normalization_warnings", None
        )
    except AttributeError:
        normalized_from = None
    if normalized_from:
        extra["text_mode_normalized_from"] = sorted(
            str(value) for value in normalized_from
        )
    if bool(config.get("import_text", True)) and text_mode != "none":
        extra["actual_text_entity_types"] = build_actual_text_entity_types(
            host_app="blender",
            text_mode=text_mode,
            count=int(stats.get("text_items", 0) or 0),
            font_rendered=font_rendered,
            delivered_counts=delivered_text_counts,
        )

    report = build_import_report(
        host_app="blender",
        host_version=_blender_host_version(),
        runtime_lang="python",
        runtime_version=(
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        ),
        importer_version=_importer_version(),
        pdf_path=filepath,
        mode=import_mode,
        pages=int(stats.get("pages_imported", stats.get("pages", 0)) or 0),
        primitive_count=int(stats.get("primitives", 0) or 0),
        text_count=int(stats.get("text_items", 0) or 0),
        image_count=int(stats.get("images", 0) or 0),
        layer_count=int(stats.get("collections", 0) or 0),
        elapsed_ms=elapsed * 1000.0,
        performance_phases=phases or None,
        helper_timings_ms=helpers_ms or None,
        peak_mb=sample_process_mb(),
        warnings=(
            max(
                int(text_delivery_summary["failed_items"]),
                1 if not text_delivery_verified else 0,
            )
            + len(raster_delivery_failures)
            + len(geometry_delivery_issues)
            + clip_fill_warnings
            + glyph_code_warnings
            + len(declined_svg_pages(optional_svg_declines))
            + len(image_display_warnings)
            + (1 if stats.get("temp_cleanup_error") else 0)
            + (1 if modified_install else 0)
            + sum(max(1, len(list(row.get("skipped_items") or ())))
                  for row in text_page_edge_warnings)
            + len(text_final_state_warnings)
        ),
        fallback_used=fallback_used,
        fallback_reason=fallback_reason,
        pdf_engine_version=_pymupdf_version(),
        import_text=bool(config.get("import_text", True)),
        text_mode=text_mode if import_text_enabled else None,
        text_source_spans=text_source_spans,
        text_glyph_estimate=text_glyph_estimate,
        text_fallback=text_fallback,
        extra=extra,
    )
    if sheet_step_downs:
        from .import_outcome import human_summary_note

        note = human_summary_note(stats)
        summary = str(report.extra.get("human_summary") or "").strip()
        if note and note not in summary:
            report.extra["human_summary"] = f"{summary} {note}".strip()
    if image_display_note:
        summary = str(report.extra.get("human_summary") or "").strip()
        if image_display_note not in summary:
            report.extra["human_summary"] = f"{summary} {image_display_note}".strip()
    if optional_svg_note:
        summary = str(report.extra.get("human_summary") or "").strip()
        if optional_svg_note not in summary:
            report.extra["human_summary"] = f"{summary} {optional_svg_note}".strip()
    if raster_delivery_failures:
        diagnostics = report.extra.get("diagnostics")
        if isinstance(diagnostics, dict):
            signals = list(diagnostics.get("signals") or [])
            if "raster_delivery_failed" not in signals:
                signals.append("raster_delivery_failed")
            diagnostics["signals"] = signals
            actions = list(diagnostics.get("recommended_actions") or [])
            action = (
                "The terminal raster image could not be created in Blender; inspect "
                "extra.raster_delivery_failures before trusting the import."
            )
            if action not in actions:
                actions.append(action)
            diagnostics["recommended_actions"] = actions
    diagnostics = report.extra.get("diagnostics")
    if isinstance(diagnostics, dict) and int(text_delivery_summary["source_items"]) > 0:
        signals = list(diagnostics.get("signals") or [])
        actions = list(diagnostics.get("recommended_actions") or [])
        if (text_delivery_verified and delivery_zero_ink_items == text_source_spans > 0
                and delivery_delivered_items == 0 and int(stats.get('text_items', 0) or 0) == 0):
            # The shared report cannot inspect Blender's persistent page ledger.
            # Exempt only this entire, revalidated source roster and current PDF.
            try:
                actual_pdf_hash = _sha256_path(filepath)
                all_bound = all(row['zero_ink_proof']['source_record']['pdf_sha256'] == actual_pdf_hash
                                for row in text_delivery['items'])
            except (OSError, KeyError, TypeError, ValueError):
                all_bound = False
            if all_bound:
                signals = [signal for signal in signals
                           if signal != 'source_text_seen_but_no_text_entities_created']
                actions = [action for action in actions if action != (
                    'Treat missing delivered text entities as a failed import; inspect the '
                    'item attempt history without changing the requested representation.')]
                signals.append('source_zero_ink_items_verified')
        if int(text_delivery_summary["fallback_items"]) > 0:
            if "text_representation_fallback_used" not in signals:
                signals.append("text_representation_fallback_used")
            action = (
                "Review extra.text_delivery.items for each requested representation, "
                "impossibility proof, cleanup result, and final entity identity."
            )
            if action not in actions:
                actions.append(action)
        if int(text_delivery_summary["failed_items"]) > 0:
            if "text_delivery_failed" not in signals:
                signals.append("text_delivery_failed")
            action = (
                "One or more text items were not delivered; inspect "
                "extra.text_delivery.summary.failed_item_ids before trusting the import."
            )
            if action not in actions:
                actions.append(action)
        diagnostics["signals"] = signals
        diagnostics["recommended_actions"] = actions

    provenance_objects = list(getattr(provenance_opts, "_source_provenance_objects", []) or [])
    if provenance_objects:
        from .pdfcadcore.source_provenance import (
            SCHEMA,
            ensure_import_session_id,
            write_source_provenance_sidecar,
        )

        session_id = ensure_import_session_id(provenance_opts)
        sidecar_path = str(Path(path).with_name("source_provenance.json"))
        build_stamp = str((report.report_meta or {}).get("build_stamp") or "")
        write_source_provenance_sidecar(
            output_path=sidecar_path,
            import_session_id=session_id,
            pdf_path=filepath,
            objects=provenance_objects,
            host_app="blender",
            importer_version=_importer_version(),
            build_stamp=build_stamp,
            page_count=int(stats.get("pages_imported", stats.get("pages", 0)) or 0) or None,
        )
        report.extra["source_provenance_path"] = Path(sidecar_path).name
        report.extra["source_provenance"] = {
            "schema": SCHEMA,
            "import_session_id": session_id,
            "object_count": len(provenance_objects),
        }

    from .pdfcadcore.parts_bootstrap import extract_bootstrap_rows, write_parts_bootstrap_sidecar

    bootstrap_path = str(Path(path).with_name("parts_bootstrap.json"))
    bootstrap_rows = extract_bootstrap_rows(bootstrap_text_items)
    build_stamp = str((report.report_meta or {}).get("build_stamp") or "")
    import_build_stamp = {
        "host": "blender",
        "semver": _importer_version(),
    }
    if build_stamp:
        import_build_stamp["build_stamp"] = build_stamp
    write_parts_bootstrap_sidecar(
        bootstrap_path,
        filepath,
        page_count=int(stats.get("pages_imported", stats.get("pages", 0)) or 0),
        rows=bootstrap_rows,
        import_build_stamp=import_build_stamp,
    )
    report.extra["parts_bootstrap"] = {
        "schema": "bcs.parts_bootstrap/1.0",
        "sidecar_path": Path(bootstrap_path).name,
        "row_count": len(bootstrap_rows),
        "note": "BOM row extraction from drawing text" if bootstrap_rows else "no BOM rows detected",
    }

    from .resume_snapshot import write_import_report_json

    write_import_report_json(report, path)
    try:
        import_build_stamp["report_sha256"] = _sha256_path(path)
        write_parts_bootstrap_sidecar(
            bootstrap_path,
            filepath,
            page_count=int(stats.get("pages_imported", stats.get("pages", 0)) or 0),
            rows=bootstrap_rows,
            import_build_stamp=import_build_stamp,
        )
    except OSError:
        pass
    return path


def _iter_collection_tree(root_collection: bpy.types.Collection):
    stack = [root_collection]
    seen = set()
    while stack:
        col = stack.pop()
        if col is None:
            continue
        key = id(col)
        if key in seen:
            continue
        seen.add(key)
        yield col
        try:
            stack.extend(list(col.children))
        except Exception:
            pass


def _find_layer_collection(layer_col, target_collection):
    if layer_col is None:
        return None
    try:
        if layer_col.collection == target_collection:
            return layer_col
    except Exception:
        pass
    for child in getattr(layer_col, "children", []):
        found = _find_layer_collection(child, target_collection)
        if found is not None:
            return found
    return None


def _unhide_collection_tree(root_collection: bpy.types.Collection) -> None:
    scene = bpy.context.scene
    for col in _iter_collection_tree(root_collection):
        try:
            col.hide_viewport = False
        except Exception:
            pass
        try:
            col.hide_render = False
        except Exception:
            pass

        for view_layer in scene.view_layers:
            try:
                layer_col = _find_layer_collection(view_layer.layer_collection, col)
                if layer_col is None:
                    continue
                layer_col.exclude = False
                layer_col.hide_viewport = False
                layer_col.holdout = False
                layer_col.indirect_only = False
            except Exception:
                continue


def _curve_spline_local_points(curve_data):
    """Yield stored POLY/NURBS/Bezier bounds without materializing all points."""
    for spline in getattr(curve_data, "splines", None) or ():
        for point in getattr(spline, "points", None) or ():
            try:
                co = point.co
                yield (float(co[0]), float(co[1]), float(co[2]))
            except (AttributeError, IndexError, TypeError, ValueError):
                continue
        for point in getattr(spline, "bezier_points", None) or ():
            for attr in ("co", "handle_left", "handle_right"):
                try:
                    co = getattr(point, attr)
                    yield (float(co[0]), float(co[1]), float(co[2]))
                except (AttributeError, IndexError, TypeError, ValueError):
                    continue


# World-space sheet rectangle ``[x0, y0, x1, y1]`` in metres, stamped on a
# page collection once the page has its final place in the stack. The opening
# view frames these rectangles (the paper), not the ink delivered on them.
_PAGE_RECT_PROP = "pdf_page_rect_m"


def _page_rect_m(width_mm, height_mm, stack_offset_m=0.0):
    """Sheet rectangle ``(x0, y0, x1, y1)`` in world metres, or ``None``.

    A page is delivered with its lower-left corner at the origin and is then
    moved down the stack by ``stack_offset_m``; pages stay left aligned at x=0.
    """
    try:
        width = float(width_mm) * _MM_TO_M
        height = float(height_mm) * _MM_TO_M
        offset = float(stack_offset_m)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in (width, height, offset)):
        return None
    if width <= 1.0e-9 or height <= 1.0e-9:
        return None
    return (0.0, offset, width, offset + height)


def _record_page_rect(page_collection, width_mm, height_mm, stack_offset_m=0.0):
    """Stamp the placed page's sheet rectangle on its collection."""
    rect = _page_rect_m(width_mm, height_mm, stack_offset_m)
    if rect is None:
        return None
    try:
        page_collection[_PAGE_RECT_PROP] = [float(value) for value in rect]
    except (AttributeError, TypeError):
        # No custom properties on this collection: the rectangle stays unknown
        # and the view falls back to the bounds of the delivered objects.
        return None
    return rect


def _stored_page_rect(collection):
    """Read back a stamped sheet rectangle; ``None`` when absent or unusable."""
    try:
        raw = collection.get(_PAGE_RECT_PROP)
    except (AttributeError, TypeError):
        return None
    if raw is None:
        return None
    try:
        values = [float(value) for value in raw]
    except (TypeError, ValueError):
        return None
    if len(values) != 4 or not all(math.isfinite(value) for value in values):
        return None
    x0, y0, x1, y1 = values
    if x1 - x0 <= 1.0e-9 or y1 - y0 <= 1.0e-9:
        return None
    return (x0, y0, x1, y1)


def _collection_has_objects(collection) -> bool:
    try:
        return any(obj is not None for obj in collection.all_objects)
    except (AttributeError, TypeError):
        return False


def _imported_page_rects(root_collection):
    """Sheet rectangles of the pages under an import root.

    Returns ``[]`` (unknown) unless every page collection that holds objects
    carries its rectangle: framing only some of the sheets would cut the
    others out of the opening view.
    """
    try:
        page_collections = list(root_collection.children)
    except (AttributeError, TypeError):
        return []
    rects = []
    for collection in page_collections:
        rect = _stored_page_rect(collection)
        if rect is not None:
            rects.append(rect)
        elif _collection_has_objects(collection):
            return []
    return rects


def _sheet_bounds_from_page_rects(page_rects, full_min=None, full_max=None):
    """Union of the sheet rectangles as view bounds, or ``(None, None)``.

    X and Y come from the paper alone. Z keeps the depth range of the
    delivered objects when it is known, so the view stays centred on them in
    depth; the top view does not project Z.
    """
    rects = list(page_rects or ())
    if not rects:
        return None, None
    try:
        from mathutils import Vector
    except Exception:
        return None, None

    def _depth(bound) -> float:
        try:
            value = float(bound.z)
        except (AttributeError, TypeError, ValueError):
            return 0.0
        return value if math.isfinite(value) else 0.0

    z_low, z_high = _depth(full_min), _depth(full_max)
    return (
        Vector((min(r[0] for r in rects), min(r[1] for r in rects), min(z_low, z_high))),
        Vector((max(r[2] for r in rects), max(r[3] for r in rects), max(z_low, z_high))),
    )


def _prefer_sheet_frame(full_min, full_max, sheet_min, sheet_max):
    """Return the sheet frame whenever a usable one is known, else the object bounds.

    The opening view shows the print. Ink that stops short of the sheet edge
    must not pull the view toward the drawing, and ink that runs past the
    edge must not shrink the sheet, so a known sheet always wins.
    """
    if sheet_min is None or sheet_max is None:
        return full_min, full_max
    try:
        sheet_x = abs(float(sheet_max.x) - float(sheet_min.x))
        sheet_y = abs(float(sheet_max.y) - float(sheet_min.y))
    except (AttributeError, TypeError, ValueError):
        return full_min, full_max
    if not (math.isfinite(sheet_x) and math.isfinite(sheet_y)):
        return full_min, full_max
    if sheet_x <= 1.0e-9 or sheet_y <= 1.0e-9:
        return full_min, full_max
    return sheet_min, sheet_max


def _import_view_bounds(root_collection, visible_objects):
    """Bounds the opening view frames: ``(min_v, max_v, rule)``.

    ``page_rectangles``: union of the imported sheet rectangles (every visual
    style). ``page_background``: no rectangle was recorded, but the white
    display backing marks the sheet. ``object_bounds``: the sheet is unknown,
    so the delivered objects are framed as before.
    """
    full_min, full_max = _world_bounds_for_objects(visible_objects)
    rule = "page_rectangles"
    sheet_min, sheet_max = _sheet_bounds_from_page_rects(
        _imported_page_rects(root_collection), full_min, full_max
    )
    if sheet_min is None or sheet_max is None:
        rule = "page_background"
        sheet_objects = [
            obj
            for obj in visible_objects
            if str(obj.get("pdf_display_aid", "") or "") == "display_only_page_background"
        ]
        sheet_min, sheet_max = (
            _world_bounds_for_objects(sheet_objects) if sheet_objects else (None, None)
        )
    min_v, max_v = _prefer_sheet_frame(full_min, full_max, sheet_min, sheet_max)
    if sheet_min is None or min_v is not sheet_min:
        rule = "object_bounds"
    return min_v, max_v, rule


def _sheet_view_radius(min_v, max_v) -> float:
    """Frame from sheet XY. A Z fence must not send the camera to infinity."""
    span_x = abs(float(max_v.x) - float(min_v.x))
    span_y = abs(float(max_v.y) - float(min_v.y))
    span_z = abs(float(max_v.z) - float(min_v.z))
    planar = max(span_x, span_y, 0.25)
    if span_z > planar * 2.0 and max(span_x, span_y) <= 0.25:
        return max(span_z, 0.25)
    return planar


def _frame_sheet_view(region_3d, min_v, max_v) -> bool:
    """Fit sheet XY to the actual orthographic projection of this viewport."""
    # Assign the final orientation directly: view_axis can start a smooth-view
    # animation whose later tick overwrites the distance set after import.
    region_3d.view_rotation = (1.0, 0.0, 0.0, 0.0)
    region_3d.view_perspective = "ORTHO"
    if min_v is None or max_v is None:
        return False
    region_3d.view_location = (min_v + max_v) * 0.5
    region_3d.view_distance = max(_sheet_view_radius(min_v, max_v), 0.4)
    region_3d.update()
    projection = region_3d.window_matrix
    projected_half_extent = max(
        abs(float(max_v.x) - float(min_v.x)) * abs(float(projection[0][0])) * 0.5,
        abs(float(max_v.y) - float(min_v.y)) * abs(float(projection[1][1])) * 0.5,
    )
    if not math.isfinite(projected_half_extent) or projected_half_extent <= 0.0:
        return False
    # Orthographic projection is inversely proportional to view_distance.
    # Using the native matrix incorporates both lens and viewport aspect ratio.
    region_3d.view_distance *= projected_half_extent * 1.10
    region_3d.update()
    return True


def _world_bounds_for_objects(objects):
    try:
        from mathutils import Vector
    except Exception:
        return None, None

    min_v = None
    max_v = None

    def _include(point) -> None:
        nonlocal min_v, max_v
        if min_v is None:
            min_v = Vector((point.x, point.y, point.z))
            max_v = Vector((point.x, point.y, point.z))
            return
        min_v.x = min(min_v.x, point.x)
        min_v.y = min(min_v.y, point.y)
        min_v.z = min(min_v.z, point.z)
        max_v.x = max(max_v.x, point.x)
        max_v.y = max(max_v.y, point.y)
        max_v.z = max(max_v.z, point.z)

    for obj in objects:
        if obj is None:
            continue
        if getattr(obj, "type", "") in {"CAMERA", "LIGHT"}:
            continue
        try:
            mw = obj.matrix_world
        except Exception:
            continue
        used_curve_data = False
        if getattr(obj, "type", "") == "CURVE":
            for x, y, z in _curve_spline_local_points(getattr(obj, "data", None)):
                try:
                    _include(mw @ Vector((x, y, z)))
                    used_curve_data = True
                except Exception:
                    continue
        if used_curve_data:
            continue
        try:
            corners = obj.bound_box
        except Exception:
            continue
        if not corners:
            continue
        try:
            world_pts = [mw @ Vector((c[0], c[1], c[2])) for c in corners]
        except Exception:
            continue
        for p in world_pts:
            _include(p)
    return min_v, max_v


def _close(a: float, b: float, tol: float = 1.0e-4) -> bool:
    return abs(float(a) - float(b)) <= tol


def _is_default_startup_cube(obj) -> bool:
    try:
        if obj is None or getattr(obj, "type", "") != "MESH":
            return False
        if getattr(obj, "name", "") != "Cube":
            return False
        if getattr(obj, "parent", None) is not None:
            return False
        loc = obj.location
        rot = obj.rotation_euler
        scl = obj.scale
        dims = obj.dimensions
        if not (_close(loc.x, 0.0) and _close(loc.y, 0.0) and _close(loc.z, 0.0)):
            return False
        if not (_close(rot.x, 0.0) and _close(rot.y, 0.0) and _close(rot.z, 0.0)):
            return False
        if not (_close(scl.x, 1.0) and _close(scl.y, 1.0) and _close(scl.z, 1.0)):
            return False
        if not (_close(dims.x, 2.0, 1.0e-3) and _close(dims.y, 2.0, 1.0e-3) and _close(dims.z, 2.0, 1.0e-3)):
            return False
        return True
    except Exception:
        return False


def _auto_hide_default_cube(scene) -> int:
    if scene is None:
        return 0
    hidden = 0
    try:
        for obj in scene.objects:
            if not _is_default_startup_cube(obj):
                continue
            try:
                obj.hide_set(True)
            except Exception:
                pass
            try:
                obj.hide_viewport = True
            except Exception:
                pass
            try:
                # Renders (F12) match the viewport: the cube does not cover the drawing.
                obj.hide_render = True
            except Exception:
                pass
            hidden += 1
    except Exception:
        return hidden
    return hidden


def _text_item_profile(text_items) -> Dict[str, int]:
    total = 0
    longish = 0
    alpha = 0
    for item in text_items or []:
        raw = getattr(item, "text", "")
        text = str(raw).strip() if raw is not None else ""
        if not text:
            continue
        total += 1
        if any(ch.isalpha() for ch in text):
            alpha += 1
        # Narrative/doc-style text runs are usually long and/or multi-word.
        if len(text) >= 18 or text.count(" ") >= 2:
            longish += 1
    return {"total": total, "longish": longish, "alpha": alpha}


def _should_rasterize_auto_page(classification: dict) -> bool:
    """Only a page without vector content needs automatic page rasterization.

    Dense fills include hatches and thin filled strokes in technical drawings.
    Complexity heuristics are not proof that their vector geometry is unusable.
    """
    return (
        classification.get("type") == "raster_candidate"
        and classification.get("drawing_count") == 0
    )


def _looks_like_text_cloud_page(primitives_count: int, text_items) -> bool:
    profile = _text_item_profile(text_items)
    total = profile["total"]
    longish = profile["longish"]
    alpha = profile["alpha"]
    if total < 180 or longish < 40:
        return False

    long_ratio = longish / float(max(total, 1))
    text_to_vector_ratio = total / float(max(primitives_count, 1))
    alpha_ratio = alpha / float(max(total, 1))

    # Rasterizing discards every vector the page carries, so it is only right
    # when the vectors are not the content: both rules below require the text
    # to outnumber the primitives 2.5 to 1. They differ in how narrative the
    # text itself has to look.

    # Typical CAD drawings have lots of short tokens (fractions, IDs).
    # Narrative map/plan pages tend to have many longer, multi-word runs.
    if long_ratio >= 0.28 and alpha_ratio >= 0.55 and text_to_vector_ratio >= 2.5:
        return True

    # Heavy text-dominated pages whose labels are less purely alphabetic than
    # rule A demands (numeric map annotation, schedules).
    #
    # This rule used to fire on primitive count and text count alone, on the
    # premise that "heavy pages can hang". That premise was measured false and
    # the rule was costing real drawings: a 48 x 36 in foundation sheet with a
    # concrete hatch (30,270 primitives, 324 labels, text-to-vector ratio
    # 0.0098 -- the vectors ARE the content) was replaced by a single
    # 14400 x 10800 raster plane, a 622 MB texture that made the viewport
    # unusable, while building the same page as vectors took 11.8 s end to end.
    # Heavy-page cost is bounded where it belongs: the geometry builder batches
    # open curves, and the complexity tier and cancel heartbeat already cover
    # long builds.
    if (
        primitives_count >= 12000
        and total >= 300
        and long_ratio >= 0.20
        and text_to_vector_ratio >= 2.5
    ):
        return True

    return False


def _primitive_bbox_area_ratio(prim, page_area_mm2: float) -> float:
    if page_area_mm2 <= 1e-9:
        return 0.0
    try:
        if getattr(prim, "bbox", None):
            x0, y0, x1, y1 = prim.bbox
            return max(0.0, (abs(float(x1) - float(x0)) * abs(float(y1) - float(y0))) / page_area_mm2)
    except Exception:
        pass
    try:
        pts = list(getattr(prim, "points", []) or [])
        if len(pts) >= 3:
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            return max(0.0, ((max(xs) - min(xs)) * (max(ys) - min(ys))) / page_area_mm2)
    except Exception:
        pass
    return 0.0


def _looks_like_page_frame_only(page_data) -> bool:
    prims = list(getattr(page_data, "primitives", []) or [])
    if not prims or len(prims) > 12:
        return False
    text_count = len(list(getattr(page_data, "text_items", []) or []))
    if text_count > 12:
        return False
    page_area = max(float(getattr(page_data, "width", 0.0) or 0.0) * float(getattr(page_data, "height", 0.0) or 0.0), 1.0)
    big_frames = 0
    for prim in prims:
        ratio = _primitive_bbox_area_ratio(prim, page_area)
        if ratio >= 0.88:
            big_frames += 1
    return big_frames >= 1


def _source_images_need_material_preview(objects) -> bool:
    """Keep alpha or unproven owned image shaders out of opaque Workbench."""
    for obj in objects:
        if not getattr(obj, "get", lambda *_args: None)("pdf_image_path"):
            continue
        try:
            nodes = list(obj.active_material.node_tree.nodes)
            if sorted(node.type for node in nodes) != [
                "BSDF_PRINCIPLED", "OUTPUT_MATERIAL", "TEX_IMAGE",
            ]:
                return True
            by_type = {node.type: node for node in nodes}
            tex, bsdf = by_type["TEX_IMAGE"], by_type["BSDF_PRINCIPLED"]
            image = tex.image
            if (not obj.get("pdf_image_workbench_opaque", False)
                    or obj.active_material.node_tree.nodes.active != tex
                    or image is None or image.name != obj.get("pdf_image_datablock")
                    or image.packed_file is None or image.packed_file.size <= 0
                    or float(bsdf.inputs["Alpha"].default_value) != 1.0):
                return True
            from .image_materials import source_image_sockets
            _, emission = source_image_sockets(bsdf)
            expected = {
                ("TEX_IMAGE", "Color", "BSDF_PRINCIPLED", emission.name),
                ("TEX_IMAGE", "Alpha", "BSDF_PRINCIPLED", "Alpha"),
                ("BSDF_PRINCIPLED", "BSDF", "OUTPUT_MATERIAL", "Surface"),
            }
            links = list(obj.active_material.node_tree.links)
            actual = {(link.from_node.type, link.from_socket.name,
                       link.to_node.type, link.to_socket.name) for link in links}
            if len(links) != 3 or actual != expected:
                return True
        except (AttributeError, KeyError, ReferenceError, TypeError, ValueError):
            return True
    return False


def _configure_sheet_view_shading(
    space, prefer_material_preview: bool, source_texture_view: bool = False,
) -> None:
    """Show source paint without adding Workbench mask silhouettes or lighting."""
    shading = space.shading
    if prefer_material_preview:
        # Images and transparent source paint need the real material shaders.
        shading.type = "MATERIAL"
        if hasattr(shading, "color_type"):
            shading.color_type = "TEXTURE"
        return
    shading.type = "SOLID"
    shading.light = "FLAT"
    if hasattr(shading, "color_type"):
        shading.color_type = "MATERIAL"
        if source_texture_view:
            # Workbench draws active image textures/UVs and falls back to each
            # material's display color on the source curves and white sheet.
            try:
                shading.color_type = "TEXTURE"
            except (AttributeError, TypeError, ValueError):
                pass  # Older APIs still get the existing flat material view.
    for name in ("show_shadows", "show_cavity", "show_object_outline",
                 "show_specular_highlight"):
        if hasattr(shading, name):
            setattr(shading, name, False)
    # These are viewport settings only. The scene's color-management transform
    # remains the user's choice, so this is not a calibrated PDF color preview.


@contextmanager
def _sheet_view_context(window, screen, area, region, view_layer):
    """Use modern scoped context, or the supported legacy operator dictionary."""
    context = bpy.context
    values = dict(window=window, screen=screen, area=area, region=region,
                  scene=context.scene, view_layer=view_layer)
    temporary = getattr(context, "temp_override", None)
    if callable(temporary):
        with temporary(**values):
            yield None
    else:
        override = context.copy()
        override.update(values)
        override["space_data"] = area.spaces.active
        override["region_data"] = area.spaces.active.region_3d
        yield override


def _sheet_view_operator(operator, override, **kwargs):
    """Only legacy operators receive a positional dictionary; RNA needs none."""
    if override is None:
        return operator(**kwargs)
    return operator(override, **kwargs)


def _focus_view_on_import(
    root_collection: bpy.types.Collection,
    keep_selected: bool = False,
    prefer_material_preview: bool = False,
    source_texture_view: bool = False,
) -> bool:
    """
    Select imported objects and frame them in all visible VIEW_3D areas.
    Returns True when at least one 3D view was focused.
    """
    if root_collection is None:
        return False

    _unhide_collection_tree(root_collection)

    objects = []
    try:
        objects = [obj for obj in root_collection.all_objects if obj is not None]
    except Exception:
        # Fallback traversal for older Blender collection APIs.
        stack = [root_collection]
        seen_cols = set()
        while stack:
            col = stack.pop()
            if col is None or id(col) in seen_cols:
                continue
            seen_cols.add(id(col))
            try:
                objects.extend([obj for obj in col.objects if obj is not None])
            except Exception:
                pass
            try:
                stack.extend(list(col.children))
            except Exception:
                pass

    if not objects:
        return False

    if source_texture_view and _source_images_need_material_preview(objects):
        prefer_material_preview = True

    # Transform carriers are support objects, not drawing content. Include
    # older imports by following their owned FONT-to-carrier references too.
    carrier_names = {
        str(obj.get("pdf_affine_carrier", "") or "")
        for obj in objects
        if bool(obj.get("pdf_affine_carrier_owned", False))
    }
    # Ensure drawing objects are visible before focusing, without exposing the
    # Empty axis gizmos or including their display size in view_selected.
    visible_objects = []
    for obj in objects:
        is_carrier = getattr(obj, "type", None) == "EMPTY" and (
            bool(obj.get("pdf_affine_carrier_helper", False))
            or str(obj.name) in carrier_names
        )
        is_replaced_stroke = bool(obj.get("pdf_display_replaced_by", ""))
        is_page_clip_helper = bool(obj.get("pdf_page_clip_helper", False))
        if is_page_clip_helper:
            # Geometry Nodes still evaluates this owned operand. Keep it out of
            # the drawing and framing without disabling dependency evaluation.
            try:
                obj.hide_set(True)
            except RuntimeError:
                bpy.context.view_layer.update()
                try:
                    obj.hide_set(True)
                except RuntimeError as error:
                    raise RuntimeError("Cannot hide source text page operand") from error
            obj.hide_render = True
            obj.hide_select = True
            continue
        if is_carrier or is_replaced_stroke:
            # Same guard as the carrier build: an object outside the view
            # layer cannot take hide_set, and the object-level toggle below
            # hides it either way.
            try:
                obj.hide_set(True)
            except Exception:
                pass
            try:
                obj.hide_viewport = True
            except Exception:
                pass
            obj.hide_select = True
            if is_replaced_stroke:
                obj.hide_render = True
            continue
        try:
            obj.hide_set(False)
        except Exception:
            pass
        try:
            obj.hide_viewport = False
        except Exception:
            pass
        try:
            obj.hide_render = False
        except Exception:
            pass
        visible_objects.append(obj)

    # Frame the paper (union of the imported sheets), not the ink on it.
    min_v, max_v, _frame_rule = _import_view_bounds(root_collection, visible_objects)

    view_layer = bpy.context.view_layer

    # Select all imported objects for framing.
    try:
        for obj in view_layer.objects:
            try:
                obj.select_set(False)
            except Exception:
                pass
    except Exception:
        pass

    selected = []
    for obj in visible_objects:
        try:
            obj.select_set(True)
            selected.append(obj)
        except Exception:
            continue

    if not selected:
        return False

    try:
        view_layer.objects.active = selected[0]
    except Exception:
        pass

    focused = False
    wm = bpy.context.window_manager
    for window in wm.windows:
        screen = window.screen
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((r for r in area.regions if r.type == "WINDOW"), None)
            if region is None:
                continue
            try:
                with _sheet_view_context(window, screen, area, region, view_layer) as override:
                    # If viewport is in Local View isolation, imported objects can
                    # exist in outliner but remain invisible. Exit isolation first.
                    try:
                        space = area.spaces.active
                        # Viewport-local collection isolation can hide imported
                        # collections even though they appear in the outliner.
                        if hasattr(space, "use_local_collections"):
                            space.use_local_collections = False
                        if getattr(space, "local_view", None) is not None:
                            _sheet_view_operator(bpy.ops.view3d.localview, override, frame_selected=False)
                        # Expand clip range so large drawings cannot disappear.
                        if min_v is not None and max_v is not None:
                            radius = _sheet_view_radius(min_v, max_v)
                            space.clip_start = max(1.0e-5, min(float(space.clip_start), radius / 10000.0))
                            space.clip_end = max(float(space.clip_end), radius * 200.0, 1000.0)
                    except Exception:
                        pass

                    frame_ready = False
                    try:
                        rv3d = area.spaces.active.region_3d
                        if rv3d is not None:
                            frame_ready = _frame_sheet_view(rv3d, min_v, max_v)
                        try:
                            _configure_sheet_view_shading(
                                space, prefer_material_preview, source_texture_view,
                            )
                        except Exception:
                            pass
                    except Exception:
                        pass
                    # bound_box is often collapsed on batched curves. Spline-aware
                    # view_location/distance already framed the sheet; view_selected
                    # would undo that using the stale box and zoom to infinity.
                    if min_v is None or max_v is None:
                        try:
                            _sheet_view_operator(bpy.ops.view3d.view_selected, override, use_all_regions=False)
                            frame_ready = True
                        except Exception:
                            pass
                focused = focused or frame_ready
            except Exception:
                continue

    # Fallback framing pass: try view_all in each 3D area when selected framing
    # didn't succeed (file-browser context can be finicky on some setups).
    if not focused:
        for window in wm.windows:
            screen = window.screen
            for area in screen.areas:
                if area.type != "VIEW_3D":
                    continue
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region is None:
                    continue
                try:
                    with _sheet_view_context(window, screen, area, region, view_layer) as override:
                        try:
                            space = area.spaces.active
                            if hasattr(space, "use_local_collections"):
                                space.use_local_collections = False
                            if getattr(space, "local_view", None) is not None:
                                _sheet_view_operator(bpy.ops.view3d.localview, override, frame_selected=False)
                        except Exception:
                            pass
                        frame_ready = False
                        try:
                            rv3d = area.spaces.active.region_3d
                            if rv3d is not None:
                                frame_ready = _frame_sheet_view(rv3d, min_v, max_v)
                            try:
                                _configure_sheet_view_shading(
                                    space, prefer_material_preview, source_texture_view,
                                )
                            except Exception:
                                pass
                        except Exception:
                            pass
                        if min_v is None or max_v is None:
                            try:
                                _sheet_view_operator(bpy.ops.view3d.view_all, override, center=False)
                                frame_ready = True
                            except Exception:
                                pass
                    focused = focused or frame_ready
                except Exception:
                    continue

    if not keep_selected:
        # Imported objects are selected only for framing; clear selection after.
        for obj in objects:
            try:
                obj.select_set(False)
            except Exception:
                pass
        try:
            view_layer.objects.active = None
        except Exception:
            pass

    return focused


def _image_paint_key(info, digest):
    """Bind renderer image instances by pixels and transform, never text numbering.

    MuPDF's image-info and structured-text devices count text blocks differently;
    an annotation image can consequently have different ``number`` values.
    """
    return (
        int(info.get("width", 0)), int(info.get("height", 0)),
        tuple(float(value) for value in info.get("transform", ())), bytes(digest),
    )


def _image_block_bytes(block, fitz):
    """Retain the original pixels and the separate PDF soft mask without resizing."""
    image_bytes = bytes(block.get("image") or b"")
    extension = re.sub(r"[^A-Za-z0-9]+", "", str(block.get("ext") or "png")).lower() or "png"
    mask = bytes(block.get("mask") or b"")
    if mask:
        pix = fitz.Pixmap(image_bytes)
        if pix.alpha:
            pix = fitz.Pixmap(pix, 0)
        pix = fitz.Pixmap(pix, fitz.Pixmap(mask))
        image_bytes = pix.tobytes("png")
        extension = "png"
    return image_bytes, extension


def _extract_image_placements(doc, page, page_num: int, import_cfg, image_dir: str) -> list[dict]:
    """Extract embedded image XObjects and map them into page coordinates (mm)."""
    placements: list[dict] = []
    if not image_dir:
        return placements

    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore

    page_rect = page.rect
    page_height = float(page_rect.height)
    page_x0 = float(getattr(page_rect, "x0", 0.0) or 0.0)
    page_y0 = float(getattr(page_rect, "y0", 0.0) or 0.0)
    page_rotation = _page_rotation_transform(
        page_rect,
        getattr(page, "rotation_matrix", fitz.Matrix(1, 0, 0, 1, 0, 0)),
    )
    seen_xrefs: set[int] = set()

    for img_info in page.get_images(full=True):
        xref = int(img_info[0])
        smask = int(img_info[1] or 0)
        soft_mask_alignment = None
        if xref in seen_xrefs:
            continue
        seen_xrefs.add(xref)

        try:
            pix = fitz.Pixmap(doc, xref)
            color_space_n = None
            try:
                color_space_n = int(getattr(getattr(pix, "colorspace", None), "n", 0))
            except (TypeError, ValueError):
                color_space_n = None

            needs_rgb = pix.alpha or pix.n != 3 or (color_space_n is not None and color_space_n != 3)
            if needs_rgb:
                pix = fitz.Pixmap(fitz.csRGB, pix)

            if smask:
                if pix.alpha:
                    pix = fitz.Pixmap(pix, 0)
                mask = fitz.Pixmap(doc, smask)
                source_size = [pix.width, pix.height]
                mask_size = [mask.width, mask.height]
                pix = combine_image_soft_mask(fitz, doc, xref, smask, pix, mask)
                if source_size != mask_size:
                    soft_mask_alignment = {
                        "method": "exact_common_sample_grid",
                        "source_size": source_size, "mask_size": mask_size,
                        "output_size": [pix.width, pix.height],
                        "source_samples_preserved": True,
                        "interpolate": False,
                    }
            image_path = os.path.join(image_dir, f"page_{page_num:03d}_xref_{xref}.png")
            pix.save(image_path)
        except Exception as error:
            if smask:
                raise EmbeddedImageDeliveryError(
                    f"page {page_num} image xref {xref} soft-mask {smask} "
                    f"could not be extracted faithfully: {error}"
                ) from error
            if isinstance(error, (RuntimeError, OSError, ValueError, TypeError)):
                continue
            raise

        try:
            image_rects = page.get_image_rects(xref, transform=True)
        except TypeError:
            image_rects = [
                (
                    rect,
                    fitz.Matrix(
                        float(rect.width),
                        0.0,
                        0.0,
                        float(rect.height),
                        float(rect.x0),
                        float(rect.y0),
                    ),
                )
                for rect in page.get_image_rects(xref)
            ]
        for _rect, image_transform in image_rects:
            quad_mm = []
            for unit_x, unit_y in ((0.0, 1.0), (1.0, 1.0), (1.0, 0.0), (0.0, 0.0)):
                point = fitz.Point(unit_x, unit_y) * image_transform
                display_x, display_y = _transform_pdf_point(
                    float(point.x),
                    float(point.y),
                    page_rotation,
                )
                x_pt = display_x - page_x0
                y_pt = display_y - page_y0
                if import_cfg.flip_y:
                    y_pt = page_height - y_pt
                quad_mm.append(
                    (
                        x_pt * _MM_PER_PT * import_cfg.user_scale,
                        y_pt * _MM_PER_PT * import_cfg.user_scale,
                    )
                )
            xs = [point[0] for point in quad_mm]
            ys = [point[1] for point in quad_mm]
            left = min(xs)
            right = max(xs)
            bottom = min(ys)
            top = max(ys)

            placements.append(
                {
                    "path": image_path,
                    "x_mm": left,
                    "y_mm": bottom,
                    "width_mm": right - left,
                    "height_mm": top - bottom,
                    "quad_mm": quad_mm,
                    "xref": xref,
                    "page_number": page_num,
                    "source_kind": "xobject",
                    "source_soft_mask_xref": smask,
                    **({"soft_mask_alignment": soft_mask_alignment} if soft_mask_alignment else {}),
                }
            )

    try:
        image_inventory = page.get_image_info(hashes=True, xrefs=True)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        image_inventory = []
    image_instances = {}
    for info in image_inventory:
        image_instances.setdefault(_image_paint_key(info, info.get("digest") or b""), []).append(info)
    inline_count = sum(int(info.get("xref", 0) or 0) == 0 for info in image_inventory)
    if inline_count:
        try:
            image_blocks = page.get_text("dict", flags=fitz.TEXT_PRESERVE_IMAGES).get(
                "blocks", []
            )
        except (AttributeError, RuntimeError, TypeError, ValueError):
            image_blocks = []
        image_blocks = [
            block
            for block in image_blocks
            if int(block.get("type", 0) or 0) == 1
        ]
        if inline_count > _INLINE_IMAGE_COMPOSITE_THRESHOLD:
            composite = _render_images_only_composite(
                page,
                page_num,
                import_cfg,
                image_dir,
                image_blocks,
                image_inventory,
                fitz,
            )
            if composite is not None:
                return [composite]
        for block in image_blocks:
            image_bytes = bytes(block.get("image") or b"")
            if not image_bytes:
                continue
            digest = fitz.Pixmap(image_bytes).digest
            matches = image_instances.get(_image_paint_key(block, digest), [])
            if not matches:
                continue
            info = matches.pop(0)
            if int(info.get("xref", 0) or 0) != 0:
                continue
            image_number = int(info.get("number", -1))
            image_bytes, extension = _image_block_bytes(block, fitz)
            content_sha256 = hashlib.sha256(image_bytes).hexdigest()
            image_path = os.path.join(
                image_dir,
                f"page_{page_num:03d}_inline_{content_sha256}.{extension}",
            )
            try:
                if not os.path.isfile(image_path):
                    Path(image_path).write_bytes(image_bytes)
            except OSError:
                continue

            image_transform = block.get("transform")
            if image_transform is None:
                continue
            quad_mm = []
            for unit_x, unit_y in (
                (0.0, 1.0),
                (1.0, 1.0),
                (1.0, 0.0),
                (0.0, 0.0),
            ):
                point = fitz.Point(unit_x, unit_y) * fitz.Matrix(*image_transform)
                display_x, display_y = _transform_pdf_point(
                    float(point.x),
                    float(point.y),
                    page_rotation,
                )
                x_pt = display_x - page_x0
                y_pt = display_y - page_y0
                if import_cfg.flip_y:
                    y_pt = page_height - y_pt
                quad_mm.append(
                    (
                        x_pt * _MM_PER_PT * import_cfg.user_scale,
                        y_pt * _MM_PER_PT * import_cfg.user_scale,
                    )
                )
            xs = [point[0] for point in quad_mm]
            ys = [point[1] for point in quad_mm]
            digest = info.get("digest") or b""
            placements.append(
                {
                    "path": image_path,
                    "x_mm": min(xs),
                    "y_mm": min(ys),
                    "width_mm": max(xs) - min(xs),
                    "height_mm": max(ys) - min(ys),
                    "quad_mm": quad_mm,
                    "xref": 0,
                    "page_number": page_num,
                    "source_kind": "inline",
                    "source_image_number": image_number,
                    "source_digest": (
                        bytes(digest).hex() if isinstance(digest, bytes) else str(digest)
                    ),
                    "source_content_sha256": content_sha256,
                }
            )

    return placements


def images_only_composite_dpi(page_width: float, page_height: float,
                              requested_dpi: int) -> int:
    """Keep an images-only composite inside the pixel budget.

    The composite is the page's images, not a substitute for vector geometry.
    A 42 by 30 inch sheet at 300 DPI would allocate a raster of the whole
    sheet; this lowers DPI until the image fits, and never below 36 DPI.
    """

    requested = max(36, int(requested_dpi or 300))
    width = float(page_width)
    height = float(page_height)
    if width <= 0.0 or height <= 0.0:
        return requested

    def pixels(dpi: int) -> int:
        return (
            max(1, int(math.ceil(width * dpi / 72.0)))
            * max(1, int(math.ceil(height * dpi / 72.0)))
        )

    if pixels(requested) <= _IMAGES_ONLY_COMPOSITE_MAX_PIXELS:
        return requested
    best = 36
    low = 36
    high = requested
    while low <= high:
        mid = (low + high) // 2
        if pixels(mid) <= _IMAGES_ONLY_COMPOSITE_MAX_PIXELS:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


def _render_images_only_composite(
    page,
    page_num: int,
    import_cfg,
    image_dir: str,
    image_blocks: list[dict],
    image_inventory: list[dict],
    fitz,
) -> Optional[dict]:
    """Render only page images into one transparent, provenance-locked PNG."""
    if not image_blocks:
        return None
    page_rect = page.rect
    page_width = float(page_rect.width)
    page_height = float(page_rect.height)
    page_x0 = float(getattr(page_rect, "x0", 0.0) or 0.0)
    page_y0 = float(getattr(page_rect, "y0", 0.0) or 0.0)
    page_rotation = _page_rotation_transform(
        page_rect,
        getattr(page, "rotation_matrix", fitz.Matrix(1, 0, 0, 1, 0, 0)),
    )
    inventory_by_number = {
        int(info.get("number", -1)): info for info in image_inventory
    }
    definitions: dict[str, tuple[str, str]] = {}
    uses: list[str] = []
    manifest = hashlib.sha256()
    inline_count = 0
    for block in image_blocks:
        image_bytes, extension = _image_block_bytes(block, fitz)
        transform = block.get("transform")
        if not image_bytes or transform is None:
            return None
        image_number = int(block.get("number", -1))
        info = inventory_by_number.get(image_number, {})
        if int(info.get("xref", 0) or 0) == 0:
            inline_count += 1
        content_sha256 = hashlib.sha256(image_bytes).hexdigest()
        mime = "image/jpeg" if extension in {"jpg", "jpeg"} else f"image/{extension}"
        definition_id = f"img_{content_sha256}"
        if definition_id not in definitions:
            definitions[definition_id] = (
                mime,
                base64.b64encode(image_bytes).decode("ascii"),
            )

        quad_pt = []
        matrix = fitz.Matrix(*transform)
        for unit_x, unit_y in (
            (0.0, 1.0),
            (1.0, 1.0),
            (1.0, 0.0),
            (0.0, 0.0),
        ):
            point = fitz.Point(unit_x, unit_y) * matrix
            display_x, display_y = _transform_pdf_point(
                float(point.x), float(point.y), page_rotation
            )
            quad_pt.append((display_x - page_x0, display_y - page_y0))
        q01, _q11, q10, q00 = quad_pt
        a = q10[0] - q00[0]
        b = q10[1] - q00[1]
        c = q01[0] - q00[0]
        d = q01[1] - q00[1]
        e, f = q00
        uses.append(
            f'<use href="#{definition_id}" '
            f'transform="matrix({a:.17g} {b:.17g} {c:.17g} {d:.17g} {e:.17g} {f:.17g})"/>'
        )
        manifest.update(
            (
                f"{image_number}|{content_sha256}|"
                f"{a:.17g},{b:.17g},{c:.17g},{d:.17g},{e:.17g},{f:.17g}\n"
            ).encode("ascii")
        )

    definitions_svg = "".join(
        f'<image id="{definition_id}" width="1" height="1" '
        f'preserveAspectRatio="none" href="data:{mime};base64,{encoded}"/>'
        for definition_id, (mime, encoded) in definitions.items()
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{page_width:.17g}" height="{page_height:.17g}" '
        f'viewBox="0 0 {page_width:.17g} {page_height:.17g}">'
        f"<defs>{definitions_svg}</defs>{''.join(uses)}</svg>"
    ).encode("utf-8")
    digest = manifest.hexdigest()
    output_path = os.path.join(
        image_dir,
        f"page_{page_num:03d}_images_only_{digest[:16]}.png",
    )
    dpi = images_only_composite_dpi(
        page_width,
        page_height,
        getattr(import_cfg, "raster_dpi", 300),
    )
    try:
        svg_document = fitz.open(stream=svg, filetype="svg")
        try:
            pix = svg_document[0].get_pixmap(
                matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0),
                alpha=True,
            )
            pix.save(output_path)
        finally:
            svg_document.close()
    except (RuntimeError, OSError, TypeError, ValueError):
        return None
    if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
        return None
    return {
        "path": output_path,
        "x_mm": 0.0,
        "y_mm": 0.0,
        "width_mm": page_width * _MM_PER_PT * import_cfg.user_scale,
        "height_mm": page_height * _MM_PER_PT * import_cfg.user_scale,
        "xref": -2,
        "page_number": page_num,
        "source_page_number": page_num,
        "source_kind": "inline_composite",
        "composition": "images_only_transparent_composite",
        "source_image_count": len(image_blocks),
        "source_inline_image_count": inline_count,
        "source_unique_content_count": len(definitions),
        "source_manifest_sha256": digest,
    }


# Only exact rendered white is unpainted paper. Near-white source marks are
# still ink and must not be discarded as a blank page.
_PAGE_RASTER_PAPER_TOLERANCE = 0
_PAGE_RASTER_PAPER_SAMPLES = bytes(range(255 - _PAGE_RASTER_PAPER_TOLERANCE, 256))
_PAGE_RASTER_INK_CHUNK = 4 * 1024 * 1024


def _pixmap_has_ink(pix) -> Optional[bool]:
    """Whether a page render shows anything but paper; None when unreadable."""
    try:
        if int(getattr(pix, "alpha", 0) or 0):
            # An alpha byte is not a color sample; this test is for opaque renders.
            return None
        samples = getattr(pix, "samples_mv", None)  # no copy of a large page
        if samples is None:
            samples = pix.samples
        view = memoryview(samples)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return None
    if not len(view):
        return None
    # translate() drops every paper-valued sample at C speed; ink is what is
    # left. Chunks bound the memory and stop a scan at its first ink.
    for start in range(0, len(view), _PAGE_RASTER_INK_CHUNK):
        chunk = bytes(view[start:start + _PAGE_RASTER_INK_CHUNK])
        if chunk.translate(None, _PAGE_RASTER_PAPER_SAMPLES):
            return True
    return False


def _source_text_bboxes(text_items) -> list:
    """Source boxes of every text item of a page, as the page raster excludes them."""
    result = []
    for item in tuple(text_items or ()):
        try:
            int(item.id)
        except (AttributeError, TypeError, ValueError):
            continue
        bbox = getattr(item, "source_bbox_pdf", None)
        if bbox is not None:
            result.append(tuple(float(value) for value in bbox))
    return result


def _plan_page_raster(page, page_num: int, import_cfg, image_dir: str, text_items) -> Dict[str, Any]:
    """Render the page raster a page would get if all of its text is delivered.

    The answer is needed before text and vectors are built: when the raster
    carries ink it stays, and what is delivered on top of it has to be
    readable on its opaque white paper, so that page is built in the source
    colors. ``text_items`` is empty when the import delivers no text.
    """
    try:
        exclusions = _source_text_bboxes(text_items)
    except (TypeError, ValueError):
        # A text box that is not numeric: no plan, the page is rendered once
        # its delivered text is known.
        return {"rendered": None, "excluded_text_bboxes": []}
    rendered = _render_page_raster(
        page, page_num, import_cfg, image_dir, excluded_text_bboxes=exclusions,
    )
    return {"rendered": rendered or None, "excluded_text_bboxes": exclusions}


def _page_raster_for_delivered_text(
    page,
    page_num: int,
    import_cfg,
    image_dir: str,
    *,
    excluded_text_bboxes,
    plan: Optional[Dict[str, Any]] = None,
) -> Optional[dict]:
    """The page raster without the text that was delivered as objects.

    The planned render is that raster whenever exactly the planned text was
    delivered; otherwise the page is rendered again for the text that was.
    """
    if (
        plan is not None
        and plan.get("rendered")
        and sorted(plan.get("excluded_text_bboxes") or ()) == sorted(excluded_text_bboxes or ())
    ):
        return plan["rendered"]
    return _render_page_raster(
        page, page_num, import_cfg, image_dir, excluded_text_bboxes=excluded_text_bboxes,
    )


def _page_raster_is_blank(rendered) -> bool:
    """True only for a render that was measured and showed no ink."""
    return isinstance(rendered, dict) and rendered.get("has_ink") is False


def _page_raster_decision(
    rendered,
    *,
    page_num: int,
    trigger: str,
    requested_style: str,
    page_style: str,
    paper_for_source_colors: bool,
    delivered_text_bboxes: int,
) -> Dict[str, Any]:
    """Keep or omit one rendered page raster, and say why (import report record)."""
    has_ink = rendered.get("has_ink") if isinstance(rendered, dict) else None
    if has_ink is False and not paper_for_source_colors:
        plane, reason = "omitted", "no_ink_left_after_delivered_text"
    elif has_ink is False:
        # Source colors and no white page aid: the blank raster is the paper.
        plane, reason = "kept", "paper_under_source_colors"
    elif has_ink is None:
        plane, reason = "kept", "ink_not_measured"
    else:
        plane, reason = "kept", "ink_not_delivered_as_objects"
    return {
        "page": int(page_num),
        "trigger": str(trigger),
        "has_ink": has_ink,
        "plane": plane,
        "reason": reason,
        "requested_visual_style": str(requested_style),
        "object_colors": str(page_style),
        "delivered_text_bboxes_removed": int(delivered_text_bboxes),
        # Light preview colors on the opaque white paper of a kept raster are
        # the defect this record exists for.
        "objects_readable_on_raster": bool(plane == "omitted" or page_style == "source"),
    }


def _record_page_raster_decision(stats: Dict[str, Any], decision: Dict[str, Any]) -> None:
    """One record per page; a page imported again (resume) replaces its record."""
    records = stats.setdefault("page_raster_decisions", [])
    records[:] = [
        record for record in records
        if not (isinstance(record, dict) and record.get("page") == decision.get("page"))
    ]
    records.append(decision)


def _render_page_raster(
    page,
    page_num: int,
    import_cfg,
    image_dir: str,
    *,
    excluded_text_bboxes=(),
) -> Optional[dict]:
    """Render a page background, removing text delivered as separate entities."""
    if not image_dir:
        return None

    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore

    dpi = int(max(36, getattr(import_cfg, "raster_dpi", 300) or 300))
    zoom = dpi / 72.0
    matrix = fitz.Matrix(zoom, zoom)

    render_doc = None
    render_page = page
    exclusions = tuple(excluded_text_bboxes or ())
    try:
        if exclusions:
            source_doc = getattr(page, "parent", None)
            source_page_number = int(getattr(page, "number", page_num - 1))
            if source_doc is None:
                raise RuntimeError("source document unavailable for text-free page composition")
            render_doc = fitz.open()
            render_doc.insert_pdf(
                source_doc,
                from_page=source_page_number,
                to_page=source_page_number,
            )
            render_page = render_doc[0]
            page_rect = render_page.rect
            for raw_bbox in exclusions:
                if raw_bbox is None or len(raw_bbox) != 4:
                    raise ValueError("delivered text has no finite four-value source bbox")
                values = tuple(float(value) for value in raw_bbox)
                if not all(math.isfinite(value) for value in values):
                    raise ValueError("delivered text source bbox is non-finite")
                rect = fitz.Rect(*values) & page_rect
                if rect.is_empty or rect.is_infinite:
                    raise ValueError("delivered text source bbox is outside the source page")
                render_page.add_redact_annot(rect, fill=None, cross_out=False)
            render_page.apply_redactions(images=0, graphics=0, text=0)

        pix = render_page.get_pixmap(matrix=matrix, alpha=False)
        has_ink = _pixmap_has_ink(pix)
        suffix = "_background" if exclusions else ""
        image_path = os.path.join(
            image_dir,
            f"page_{page_num:03d}_raster_{dpi}dpi{suffix}.png",
        )
        pix.save(image_path)
    except (AttributeError, RuntimeError, OSError, ValueError, TypeError):
        return None
    finally:
        if render_doc is not None:
            render_doc.close()

    width_mm = float(page.rect.width) * _MM_PER_PT * import_cfg.user_scale
    height_mm = float(page.rect.height) * _MM_PER_PT * import_cfg.user_scale
    return {
        "path": image_path,
        "x_mm": 0.0,
        "y_mm": 0.0,
        "width_mm": width_mm,
        "height_mm": height_mm,
        "xref": -1,
        "page_number": page_num,
        "excluded_text_bbox_count": len(exclusions),
        "has_ink": has_ink,
        "composition": (
            "page_background_without_delivered_text"
            if exclusions
            else "complete_page_raster"
        ),
    }


_INSTALLED_FONT_TEXT_MODES = frozenset({"labels", "text", "3d_text", "glyphs", "geometry"})


def _with_installed_fonts(doc, page, text_items, page_number, text_mode, stats):
    """Text items with width-proven installed faces attached (see installed_font_route).

    The route only adds a better first attempt; if its check cannot finish the
    page keeps today's items unchanged and the reason is recorded.
    """
    items = list(text_items or [])
    try:
        mode = normalize_representation(text_mode)
    except ValueError:
        return items
    if mode not in _INSTALLED_FONT_TEXT_MODES or not items:
        return items
    from .installed_font_route import attach_installed_fonts

    try:
        return attach_installed_fonts(doc, page, items, int(page_number), stats)
    except Exception as exc:
        checks = stats.setdefault("installed_font_checks", [])
        if isinstance(checks, list):
            checks.append({
                "page": int(page_number),
                "status": "not_used",
                "reason": f"the installed-font check could not finish ({type(exc).__name__})",
            })
        return items


def _delivered_text_bboxes(text_items, delivery_records, page_number: int):
    delivered_ids = {
        int(record.get("source_span_id"))
        for record in tuple(delivery_records or ())
        if int(record.get("page", 0) or 0) == int(page_number)
        and record.get("status") == "delivered"
        and record.get("final_representation")
        and record.get("entity_ids")
    }
    result = []
    for item in tuple(text_items or ()):
        try:
            item_id = int(item.id)
        except (AttributeError, TypeError, ValueError):
            continue
        bbox = getattr(item, "source_bbox_pdf", None)
        if item_id in delivered_ids and bbox is not None:
            result.append(tuple(float(value) for value in bbox))
    return result


def _remove_created_image_plane(obj, collection) -> Dict[str, Any]:
    """Remove every attempt-owned datablock from one failed raster plane."""
    removed: List[str] = []
    try:
        object_name = str(getattr(obj, "name", "") or "")
        mesh = getattr(obj, "data", None)
        mesh_name = str(getattr(mesh, "name", "") or "") if mesh is not None else ""
        mesh_owned = bool(obj.get("pdf_image_mesh_owned", True))
        material_name = str(obj.get("pdf_image_material", "") or "")
        material_owned = bool(obj.get("pdf_image_material_owned", False))
        image_name = str(obj.get("pdf_image_datablock", "") or "")
        image_owned = bool(obj.get("pdf_image_datablock_owned", False))
    except ReferenceError:
        return {"status": "complete", "removed": ["<already_removed_image_plane>"]}
    try:
        collection.objects.unlink(obj)
    except Exception:
        pass
    try:
        bpy.data.objects.remove(obj, do_unlink=True)
        removed.append(object_name)
    except Exception as exc:
        return {
            "status": "failed",
            "removed": removed,
            "exception_type": type(exc).__name__,
            "detail": str(exc),
        }
    if mesh is not None and mesh_owned:
        try:
            bpy.data.meshes.remove(mesh)
            removed.append(mesh_name)
        except Exception as exc:
            return {
                "status": "failed",
                "removed": removed,
                "exception_type": type(exc).__name__,
                "detail": str(exc),
            }
    for registry_name, name, owned in (
        ("materials", material_name, material_owned),
        ("images", image_name, image_owned),
    ):
        if not owned or not name:
            continue
        registry = getattr(bpy.data, registry_name, None)
        get = getattr(registry, "get", None)
        remove = getattr(registry, "remove", None)
        block = get(name) if callable(get) else None
        if block is None:
            continue
        try:
            if int(getattr(block, "users", 0) or 0) > 0:
                raise RuntimeError(
                    f"owned {registry_name} datablock still has users"
                )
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
    return {"status": "complete", "removed": removed}


def _remove_owned_raster_file(path: str) -> Dict[str, Any]:
    """Remove only the item clip written by the current raster attempt."""
    if not path or not os.path.exists(path):
        return {"status": "complete", "removed": []}
    try:
        os.remove(path)
    except OSError as exc:
        return {
            "status": "failed",
            "removed": [],
            "exception_type": type(exc).__name__,
            "detail": str(exc),
        }
    return {"status": "complete", "removed": [str(path)]}


def _raise_for_incomplete_raster_cleanup(*results: Dict[str, Any]) -> None:
    incomplete = [result for result in results if result.get("status") != "complete"]
    if incomplete:
        raise RuntimeError(f"terminal raster attempt cleanup failed: {incomplete!r}")


def _pixmap_is_fully_transparent(pix, samples: bytes) -> bool:
    """Prove that every rendered pixel has zero alpha without trusting RGB."""
    if not samples or not bool(getattr(pix, "alpha", False)):
        return False
    try:
        width = int(getattr(pix, "width", 0) or 0)
        height = int(getattr(pix, "height", 0) or 0)
        channels = int(getattr(pix, "n", 0) or 0)
        stride = int(getattr(pix, "stride", 0) or (width * channels))
    except (TypeError, ValueError):
        return False
    if width <= 0 or height <= 0 or channels <= 0 or stride < width * channels:
        return False
    if len(samples) < stride * height:
        return False
    alpha_offset = channels - 1
    for row in range(height):
        start = (row * stride) + alpha_offset
        stop = (row * stride) + (width * channels)
        if any(samples[start:stop:channels]):
            return False
    return True


class _PageDisplayListRenderer:
    """Render every item-scoped raster clip of one page from one display list.

    ``Page.get_pixmap`` builds a fresh display list (every path on the page)
    on each call and discards it.  On a 452k-path submittal sheet, 135 text
    items delivered as raster clips rebuilt that list 135 times: 77 s of a
    140 s import.  ``Page.get_pixmap`` itself is ``get_displaylist(annots=True)``
    followed by ``DisplayList.get_pixmap(matrix, csRGB, alpha, clip)``, so
    rendering the clips from one retained list is the same MuPDF path and the
    same pixels.  A page that cannot provide a display list (host-test doubles,
    a MuPDF failure) renders through ``page.get_pixmap`` exactly as before.
    """

    def __init__(self, page) -> None:
        self._page = page
        self._display_list = None
        self._unavailable = False

    def get_pixmap(self, *, matrix, clip, alpha):
        if not self._unavailable and self._display_list is None:
            builder = getattr(self._page, "get_displaylist", None)
            if callable(builder):
                try:
                    self._display_list = builder(annots=True)
                except (RuntimeError, TypeError, ValueError):
                    self._display_list = None
            if self._display_list is None:
                self._unavailable = True
        if self._unavailable:
            return self._page.get_pixmap(matrix=matrix, clip=clip, alpha=alpha)
        return self._display_list.get_pixmap(matrix=matrix, alpha=alpha, clip=clip)

    def release(self) -> None:
        self._display_list = None


def _render_text_item_raster(
    page,
    text_item,
    collection: bpy.types.Collection,
    *,
    page_num: int,
    item_id: str,
    import_cfg,
    image_dir: str,
    z_offset_m: float = 0.0,
    image_cache: Optional[_ImportImageCache] = None,
    style_identity: tuple[Any, ...] = ("source", "base-color-alpha", "hashed"),
    renderer: Optional[_PageDisplayListRenderer] = None,
) -> Optional[bpy.types.Object]:
    """Render and verify one text span as the terminal item-scoped fallback."""
    from .raster_geometry import source_bbox_to_model, source_raster_bounds
    source_bbox = source_raster_bounds(text_item)
    target_bbox = source_bbox_to_model(text_item, source_bbox)
    if not image_dir or not source_bbox or not target_bbox:
        return None
    try:
        sx0, sy0, sx1, sy1 = (float(value) for value in source_bbox[:4])
        tx0, ty0, tx1, ty1 = (float(value) for value in target_bbox[:4])
    except (IndexError, TypeError, ValueError):
        return None
    values = (sx0, sy0, sx1, sy1, tx0, ty0, tx1, ty1)
    if not all(math.isfinite(value) for value in values):
        return None
    sx0, sx1 = sorted((sx0, sx1))
    sy0, sy1 = sorted((sy0, sy1))
    tx0, tx1 = sorted((tx0, tx1))
    ty0, ty1 = sorted((ty0, ty1))
    if sx1 - sx0 <= 1.0e-9 or sy1 - sy0 <= 1.0e-9:
        return None
    if tx1 - tx0 <= 1.0e-9 or ty1 - ty0 <= 1.0e-9:
        return None

    try:
        import pymupdf as fitz  # type: ignore
    except ImportError:
        import fitz  # type: ignore

    dpi = int(max(36, getattr(import_cfg, "raster_dpi", 300) or 300))
    source_text = getattr(text_item, "text", None)
    source_expected_transparent = bool(
        isinstance(source_text, str) and source_text and not source_text.strip()
    )
    matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
    clip = fitz.Rect(sx0, sy0, sx1, sy1)
    try:
        page_rotation = int(getattr(page, "rotation", 0) or 0) % 360
    except (TypeError, ValueError):
        return None
    if page_rotation:
        rotation_matrix = getattr(page, "rotation_matrix", None)
        if rotation_matrix is None:
            return None
        try:
            clip = clip * rotation_matrix
        except (RuntimeError, TypeError, ValueError):
            return None
    render_clip = [float(clip.x0), float(clip.y0), float(clip.x1), float(clip.y1)]
    if not all(math.isfinite(value) for value in render_clip):
        return None
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(item_id)).strip("_")
    if not safe_id:
        return None
    image_path = os.path.join(image_dir, f"{safe_id}_{dpi}dpi.png")
    try:
        source = renderer if renderer is not None else page
        pix = source.get_pixmap(matrix=matrix, clip=clip, alpha=True)
        if int(getattr(pix, "width", 0) or 0) <= 0 or int(getattr(pix, "height", 0) or 0) <= 0:
            return None
        samples = bytes(getattr(pix, "samples", b"") or b"")
        fully_transparent = _pixmap_is_fully_transparent(pix, samples)
        if not samples or (fully_transparent and not source_expected_transparent):
            return None
        # A whitespace source item has no attributable glyph ink.  Always use
        # the visually-empty canonical texture so page geometry overlapping
        # its bbox is not copied into the text layer.
        if source_expected_transparent:
            Path(image_path).write_bytes(_BLENDER_SAFE_TRANSPARENT_PNG)
        else:
            # This crop already contains the final PDF paint stack. Preserve
            # its white page composite, so overlapping crops cannot apply the
            # same translucent PDF annotation more than once.
            pix = source.get_pixmap(matrix=matrix, clip=clip, alpha=False)
            pix.save(image_path)
        if not os.path.isfile(image_path) or os.path.getsize(image_path) <= 0:
            return None
    except (RuntimeError, OSError, ValueError, TypeError):
        cleanup = _remove_owned_raster_file(image_path)
        _raise_for_incomplete_raster_cleanup(cleanup)
        return None

    pixel_bbox = [sx0, sy0, sx1, sy1]
    if hasattr(pix, "x") and hasattr(pix, "y"):
        # MuPDF rounds the requested clip outwards to whole source pixels.
        # Place that actual pixel rectangle, never stretch it into a font box.
        pixel_rect = fitz.Rect(pix.x * 72 / dpi, pix.y * 72 / dpi,
                               (pix.x + pix.width) * 72 / dpi,
                               (pix.y + pix.height) * 72 / dpi)
        if page_rotation:
            pixel_rect = pixel_rect * page.derotation_matrix
        pixel_bbox = list(pixel_rect)
        tx0, ty0, tx1, ty1 = source_bbox_to_model(text_item, pixel_bbox)
    source_id = int(getattr(text_item, "id", 0) or 0)
    placement = {
        "path": image_path,
        "x_mm": tx0,
        "y_mm": ty0,
        "width_mm": tx1 - tx0,
        "height_mm": ty1 - ty0,
        "xref": -1_000_000 - source_id,
        "page_number": int(page_num),
        "source_bbox_pdf": list(text_item.source_bbox_pdf),
        "source_coverage_bbox_pdf": [sx0, sy0, sx1, sy1],
        "source_render_clip_pdf": render_clip,
        "source_pixel_bbox_pdf": pixel_bbox,
        "source_item_id": str(item_id),
        "source_expected_transparent": source_expected_transparent,
        "source_clip_fully_transparent": fully_transparent,
        "source_transparent_normalized": source_expected_transparent,
    }
    try:
        # A terminal fallback is an isolated delivery attempt. Its image,
        # material, and mesh must be owned by that attempt so verification can
        # accept them and rollback can remove them without touching shared
        # page-image cache resources.
        obj = _create_image_plane(placement, collection, z_offset_m=z_offset_m)
    except Exception:
        cleanup = _remove_owned_raster_file(image_path)
        _raise_for_incomplete_raster_cleanup(cleanup)
        return None
    if obj is None:
        cleanup = _remove_owned_raster_file(image_path)
        _raise_for_incomplete_raster_cleanup(cleanup)
        return None
    try:
        obj["pdf_raster_source_item_id"] = str(item_id)
        obj["pdf_raster_source_bbox_pdf"] = list(placement["source_bbox_pdf"])
        obj["pdf_raster_coverage_bbox_pdf"] = list(placement["source_coverage_bbox_pdf"])
        obj["pdf_raster_render_clip_pdf"] = list(
            placement["source_render_clip_pdf"]
        )
        obj["pdf_raster_pixel_bbox_pdf"] = list(pixel_bbox)
        obj["pdf_raster_final_page_composite"] = not source_expected_transparent
        obj["pdf_raster_dpi"] = dpi
        obj["pdf_raster_expected_transparent"] = source_expected_transparent
        obj["pdf_raster_source_clip_fully_transparent"] = bool(
            placement["source_clip_fully_transparent"]
        )
        obj["pdf_raster_transparent_normalized"] = bool(
            placement["source_transparent_normalized"]
        )
    except Exception:
        plane_cleanup = _remove_created_image_plane(obj, collection)
        file_cleanup = (
            _remove_owned_raster_file(image_path)
            if plane_cleanup.get("status") == "complete"
            else {"status": "not_attempted", "removed": []}
        )
        _raise_for_incomplete_raster_cleanup(plane_cleanup, file_cleanup)
        return None
    return obj


def _record_raster_delivery_failure(
    failures: List[Dict[str, Any]],
    *,
    page_num: int,
    stage: str,
    reason: str,
) -> None:
    """Keep terminal-raster delivery failures visible to the caller/report."""
    record = {
        "page": int(page_num),
        "stage": str(stage),
        "reason": str(reason),
    }
    if record not in failures:
        failures.append(record)


def _image_plane_geometry(placement: dict):
    """Return plane origin, local vertices, winding, and stable image UVs."""

    quad_mm = placement.get("quad_mm")
    if isinstance(quad_mm, (list, tuple)) and len(quad_mm) == 4:
        quad = [
            (float(point[0]) * _MM_TO_M, float(point[1]) * _MM_TO_M)
            for point in quad_mm
        ]
    else:
        x = float(placement.get("x_mm", 0.0)) * _MM_TO_M
        y = float(placement.get("y_mm", 0.0)) * _MM_TO_M
        width = max(float(placement.get("width_mm", 0.0)) * _MM_TO_M, 1e-9)
        height = max(float(placement.get("height_mm", 0.0)) * _MM_TO_M, 1e-9)
        quad = [(x, y), (x + width, y), (x + width, y + height), (x, y + height)]
        vertices = [
            (0.0, 0.0, 0.0),
            (width, 0.0, 0.0),
            (width, height, 0.0),
            (0.0, height, 0.0),
        ]
        face = (0, 1, 2, 3)
        uv_by_vertex = {
            0: (0.0, 0.0),
            1: (1.0, 0.0),
            2: (1.0, 1.0),
            3: (0.0, 1.0),
        }
        return (x, y), vertices, face, uv_by_vertex
    origin_x, origin_y = quad[0]
    vertices = [
        (point_x - origin_x, point_y - origin_y, 0.0)
        for point_x, point_y in quad
    ]
    signed_area_twice = sum(
        quad[index][0] * quad[(index + 1) % 4][1]
        - quad[index][1] * quad[(index + 1) % 4][0]
        for index in range(4)
    )
    face = (0, 1, 2, 3) if signed_area_twice >= 0.0 else (0, 3, 2, 1)
    uv_by_vertex = {
        0: (0.0, 0.0),
        1: (1.0, 0.0),
        2: (1.0, 1.0),
        3: (0.0, 1.0),
    }
    return (origin_x, origin_y), vertices, face, uv_by_vertex


class _ImportImageCache:
    """Import-local decoded content and Blender image/material/mesh identities."""

    def __init__(self):
        self._content: dict[str, tuple[bytes, str]] = {}
        self._images: dict[str, Any] = {}
        self._materials: dict[tuple[Any, ...], Any] = {}
        self._meshes: dict[tuple[Any, ...], Any] = {}
        self.released = False

    def content(self, path: str) -> tuple[bytes, str]:
        key = os.path.normcase(os.path.abspath(path))
        cached = self._content.get(key)
        if cached is None:
            image_bytes = Path(path).read_bytes()
            cached = (image_bytes, hashlib.sha256(image_bytes).hexdigest())
            self._content[key] = cached
        return cached

    def image(self, content_sha256: str, factory: Callable[[], Any]):
        image = self._images.get(content_sha256)
        if image is None:
            image = factory()
            self._images[content_sha256] = image
        return image

    def material(self, identity: tuple[Any, ...], factory: Callable[[], Any]):
        material = self._materials.get(identity)
        if material is None:
            material = factory()
            self._materials[identity] = material
        return material

    def mesh(self, identity: tuple[Any, ...], factory: Callable[[], Any]):
        mesh = self._meshes.get(identity)
        if mesh is None:
            mesh = factory()
            self._meshes[identity] = mesh
        return mesh

    def release(self) -> None:
        self._content.clear()
        self._images.clear()
        self._materials.clear()
        self._meshes.clear()
        self.released = True


def _png_has_alpha(image_bytes: bytes) -> bool:
    """True when a PNG IHDR says the file has an alpha channel.

    Gray+alpha is color type 4 and RGBA is color type 6. Opaque images stay on
    the three-node shader the paint-order check expects.
    """
    if (
        len(image_bytes) < 26
        or image_bytes[:8] != b"\x89PNG\r\n\x1a\n"
        or image_bytes[12:16] != b"IHDR"
    ):
        return False
    return image_bytes[25] in (4, 6)


def _png_proven_opaque(image_bytes: bytes) -> bool:
    """Prove non-alpha PNG source cheaply, including palette tRNS exclusion."""
    if (len(image_bytes) < 33 or image_bytes[:8] != b"\x89PNG\r\n\x1a\n"
            or image_bytes[8:16] != b"\x00\x00\x00\rIHDR"
            or image_bytes[25] not in (0, 2, 3)):
        return False
    offset = 8
    chunks = 0
    while offset + 12 <= len(image_bytes):
        chunks += 1
        if chunks > 4096:
            return False  # Only the viewport proof falls back; import is kept.
        length = int.from_bytes(image_bytes[offset:offset + 4], "big")
        kind = image_bytes[offset + 4:offset + 8]
        end = offset + length + 12
        if end > len(image_bytes) or kind == b"tRNS":
            return False
        if kind == b"IEND":
            return length == 0 and end == len(image_bytes)
        offset = end
    return False


def _assign_source_image_colorspace(image) -> None:
    """Tag PDF image bytes as sRGB so Blender linearizes them on sample.

    The bytes are display sRGB, same as PDF colors. Tagging them Non-Color
    stores those numbers as scene-linear. The Standard view transform then
    gamma-encodes them, so a mid-gray gradient paints washed out next to the
    PDF. ``sRGB`` is the colorspace name on Blender 3.1 through 5.2.
    """
    image.colorspace_settings.name = "sRGB"


def _connect_image_shader(nodes, links, tex, bsdf, out, *, has_alpha: bool) -> None:
    """Show image color, and let soft-mask alpha reveal the page behind it.

    The color is emission so the sheet does not depend on scene lights. Emission
    does not honor the Principled alpha input, so a transparent pixel would
    otherwise paint as a solid color. Opaque images keep the direct shader link.
    Images with an alpha channel mix with a transparent shader by that alpha.
    """
    links.new(tex.outputs["Alpha"], bsdf.inputs["Alpha"])
    if not has_alpha:
        links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
        return
    transparent = nodes.new(type="ShaderNodeBsdfTransparent")
    mix = nodes.new(type="ShaderNodeMixShader")
    fac = mix.inputs["Fac"] if "Fac" in mix.inputs else mix.inputs[0]
    first = mix.inputs[1]
    second = mix.inputs[2]
    links.new(tex.outputs["Alpha"], fac)
    links.new(transparent.outputs["BSDF"], first)
    links.new(bsdf.outputs["BSDF"], second)
    shader_out = mix.outputs["Shader"] if "Shader" in mix.outputs else mix.outputs[0]
    links.new(shader_out, out.inputs["Surface"])


def _set_image_plane_metadata(
    obj,
    placement: dict,
    *,
    path: str,
    xref: int,
    page_num: int,
    material,
    image,
    material_owned: bool,
    image_owned: bool,
    mesh_owned: bool,
    image_sha256: str,
) -> None:
    obj["pdf_image_path"] = path
    obj["pdf_xref"] = xref
    obj["pdf_image_material"] = str(getattr(material, "name", "") or "")
    obj["pdf_image_datablock"] = str(getattr(image, "name", "") or "")
    obj["pdf_image_material_owned"] = bool(material_owned)
    obj["pdf_image_datablock_owned"] = bool(image_owned)
    obj["pdf_image_mesh_owned"] = bool(mesh_owned)
    obj["pdf_image_packed"] = True
    obj["pdf_image_sha256"] = image_sha256
    obj["pdf_image_source_kind"] = str(placement.get("source_kind") or "")
    obj["pdf_image_source_page_number"] = int(
        placement.get("source_page_number", page_num) or page_num
    )
    obj["pdf_image_source_number"] = int(
        placement.get("source_image_number", -1) or 0
    )
    obj["pdf_image_source_digest"] = str(placement.get("source_digest") or "")
    if placement.get("soft_mask_alignment"):
        obj["pdf_image_soft_mask_alignment"] = json.dumps(placement["soft_mask_alignment"], sort_keys=True)
    obj["pdf_image_composition"] = str(placement.get("composition") or "")
    obj["pdf_image_source_content_sha256"] = str(
        placement.get("source_content_sha256") or ""
    )
    obj["pdf_image_source_manifest_sha256"] = str(
        placement.get("source_manifest_sha256") or ""
    )
    obj["pdf_image_source_count"] = int(
        placement.get("source_image_count", 1) or 1
    )
    obj["pdf_image_source_inline_count"] = int(
        placement.get(
            "source_inline_image_count",
            1 if placement.get("source_kind") == "inline" else 0,
        )
        or 0
    )
    obj["pdf_image_source_unique_content_count"] = int(
        placement.get("source_unique_content_count", 1) or 1
    )
    if placement.get("quad_mm") is not None:
        obj["pdf_image_source_quad_mm"] = [
            [float(value) for value in point]
            for point in placement["quad_mm"]
        ]


def _create_uncached_image_plane(
    placement: dict,
    collection,
    *,
    path: str,
    image_bytes: bytes,
    image_sha256: str,
    page_num: int,
    xref: int,
    z_offset_m: float,
):
    mesh = None
    obj = None
    material = None
    image = None
    material_created = False
    image_created = False
    try:
        (x, y), verts, face, uv_by_vert = _image_plane_geometry(placement)
        mesh = bpy.data.meshes.new(f"PDF_ImgMesh_{page_num}_{xref}")
        mesh.from_pydata(verts, [], [face])
        mesh.update()
        try:
            uv_layer = mesh.uv_layers.new(name="UVMap")
            if uv_layer is None:
                raise RuntimeError("UVMap creation returned no layer")
            for poly in mesh.polygons:
                for loop_idx in poly.loop_indices:
                    v_idx = mesh.loops[loop_idx].vertex_index
                    uv_layer.data[loop_idx].uv = uv_by_vert.get(v_idx, (0.0, 0.0))
        except Exception as exc:
            raise RuntimeError("raster UV construction failed") from exc
        obj = bpy.data.objects.new(f"PDF_Image_{page_num}_{xref}", mesh)
        obj.location = (x, y, z_offset_m)
        collection.objects.link(obj)
        material = bpy.data.materials.new(name=f"PDF_Image_Mat_{page_num}_{xref}")
        material_created = True
        material.use_nodes = True
        nodes = material.node_tree.nodes
        links = material.node_tree.links
        nodes.clear()
        tex = nodes.new(type="ShaderNodeTexImage")
        bsdf = nodes.new(type="ShaderNodeBsdfPrincipled")
        out = nodes.new(type="ShaderNodeOutputMaterial")
        image = bpy.data.images.load(path, check_existing=False)
        image_created = True
        if pack_and_verify_bytes(image, image_bytes) != image_sha256:
            raise RuntimeError("packed image digest changed after verification")
        tex.image = image
        tex.extension = "EXTEND"
        _assign_source_image_colorspace(image)
        bsdf.inputs["Base Color"].default_value = (0, 0, 0, 1)
        bsdf.inputs["Roughness"].default_value = 1
        from .image_materials import source_image_sockets
        specular, emission = source_image_sockets(bsdf)
        specular.default_value = 0
        bsdf.inputs["Emission Strength"].default_value = 1
        links.new(tex.outputs["Color"], emission)
        _connect_image_shader(
            nodes, links, tex, bsdf, out, has_alpha=_png_has_alpha(image_bytes)
        )
        nodes.active = tex
        material.blend_method = "HASHED"
        if mesh.materials:
            mesh.materials[0] = material
        else:
            mesh.materials.append(material)
        _set_image_plane_metadata(
            obj,
            placement,
            path=path,
            xref=xref,
            page_num=page_num,
            material=material,
            image=image,
            material_owned=material_created,
            image_owned=image_created,
            mesh_owned=True,
            image_sha256=image_sha256,
        )
        obj["pdf_image_workbench_opaque"] = _png_proven_opaque(image_bytes)
        return obj
    except Exception:
        if obj is not None:
            try:
                collection.objects.unlink(obj)
            except Exception:
                pass
            try:
                bpy.data.objects.remove(obj, do_unlink=True)
            except Exception:
                pass
        if mesh is not None:
            try:
                bpy.data.meshes.remove(mesh)
            except Exception:
                pass
        if material_created and material is not None:
            try:
                bpy.data.materials.remove(material)
            except Exception:
                pass
        if image_created and image is not None:
            try:
                bpy.data.images.remove(image)
            except Exception:
                pass
        return None


def _create_image_plane(
    placement: dict,
    collection: bpy.types.Collection,
    z_offset_m: float = 0.0,
    *,
    image_cache: Optional[_ImportImageCache] = None,
    style_identity: tuple[Any, ...] = ("source", "base-color-alpha", "hashed"),
) -> Optional[bpy.types.Object]:
    """Create a textured mesh plane for an extracted/rasterized PDF image."""
    path = placement.get("path")
    if not path or not os.path.isfile(path):
        return None

    try:
        if image_cache is None:
            image_bytes = Path(path).read_bytes()
            image_sha256 = hashlib.sha256(image_bytes).hexdigest()
        else:
            image_bytes, image_sha256 = image_cache.content(path)
    except OSError:
        return None
    if not image_bytes:
        return None

    page_num = int(placement.get("page_number", 0))
    xref = int(placement.get("xref", -1))
    if image_cache is None:
        return _create_uncached_image_plane(
            placement,
            collection,
            path=path,
            image_bytes=image_bytes,
            image_sha256=image_sha256,
            page_num=page_num,
            xref=xref,
            z_offset_m=z_offset_m,
        )

    mesh = None
    obj = None
    material = None
    image = None
    material_created = False
    image_created = False
    mesh_created = False
    try:
        (x, y), verts, face, uv_by_vert = _image_plane_geometry(placement)
        def _new_image():
            nonlocal image_created
            created = bpy.data.images.load(path, check_existing=False)
            image_created = True
            packed_image_sha256 = pack_and_verify_bytes(created, image_bytes)
            if packed_image_sha256 != image_sha256:
                raise RuntimeError("packed image digest changed after verification")
            return created

        image = (
            _new_image()
            if image_cache is None
            else image_cache.image(image_sha256, _new_image)
        )

        normalized_style = tuple(str(value) for value in style_identity)
        material_identity = (image_sha256, *normalized_style)

        def _new_material():
            nonlocal material_created
            created = bpy.data.materials.new(name=f"PDF_Image_Mat_{page_num}_{xref}")
            material_created = True
            created.use_nodes = True
            nodes = created.node_tree.nodes
            links = created.node_tree.links
            nodes.clear()
            tex = nodes.new(type="ShaderNodeTexImage")
            bsdf = nodes.new(type="ShaderNodeBsdfPrincipled")
            out = nodes.new(type="ShaderNodeOutputMaterial")
            tex.image = image
            tex.extension = "EXTEND"
            _assign_source_image_colorspace(image)
            bsdf.inputs["Base Color"].default_value = (0, 0, 0, 1)
            bsdf.inputs["Roughness"].default_value = 1
            from .image_materials import source_image_sockets
            specular, emission = source_image_sockets(bsdf)
            specular.default_value = 0
            bsdf.inputs["Emission Strength"].default_value = 1
            links.new(tex.outputs["Color"], emission)
            _connect_image_shader(
                nodes, links, tex, bsdf, out, has_alpha=_png_has_alpha(image_bytes)
            )
            nodes.active = tex
            created.blend_method = "HASHED"
            return created

        material = (
            _new_material()
            if image_cache is None
            else image_cache.material(material_identity, _new_material)
        )
        geometry_identity = (
            material_identity,
            tuple(tuple(float(value) for value in vertex) for vertex in verts),
            tuple(int(value) for value in face),
            tuple(
                (int(index), tuple(float(value) for value in uv_by_vert[index]))
                for index in sorted(uv_by_vert)
            ),
        )

        def _new_mesh():
            nonlocal mesh_created
            created = bpy.data.meshes.new(f"PDF_ImgMesh_{page_num}_{xref}")
            mesh_created = True
            created.from_pydata(verts, [], [face])
            created.update()
            try:
                uv_layer = created.uv_layers.new(name="UVMap")
                if uv_layer is None:
                    raise RuntimeError("UVMap creation returned no layer")
                for poly in created.polygons:
                    for loop_idx in poly.loop_indices:
                        v_idx = created.loops[loop_idx].vertex_index
                        uv_layer.data[loop_idx].uv = uv_by_vert.get(v_idx, (0.0, 0.0))
            except Exception as exc:
                raise RuntimeError("raster UV construction failed") from exc
            if created.materials:
                created.materials[0] = material
            else:
                created.materials.append(material)
            return created

        mesh = (
            _new_mesh()
            if image_cache is None
            else image_cache.mesh(geometry_identity, _new_mesh)
        )

        obj = bpy.data.objects.new(f"PDF_Image_{page_num}_{xref}", mesh)
        obj.location = (x, y, z_offset_m)
        collection.objects.link(obj)

        _set_image_plane_metadata(
            obj,
            placement,
            path=path,
            xref=xref,
            page_num=page_num,
            material=material,
            image=image,
            material_owned=False,
            image_owned=False,
            mesh_owned=False,
            image_sha256=image_sha256,
        )
        obj["pdf_image_workbench_opaque"] = _png_proven_opaque(image_bytes)
        return obj
    except Exception as exc:
        cleanup_errors = []
        if obj is not None:
            try:
                collection.objects.unlink(obj)
            except Exception:
                pass
            try:
                bpy.data.objects.remove(obj, do_unlink=True)
            except Exception as cleanup_exc:
                cleanup_errors.append(f"object:{type(cleanup_exc).__name__}:{cleanup_exc}")
        if mesh_created and image_cache is None and mesh is not None:
            try:
                bpy.data.meshes.remove(mesh)
            except Exception as cleanup_exc:
                cleanup_errors.append(f"mesh:{type(cleanup_exc).__name__}:{cleanup_exc}")
        if material_created and material is not None:
            try:
                bpy.data.materials.remove(material)
            except Exception as cleanup_exc:
                cleanup_errors.append(f"material:{type(cleanup_exc).__name__}:{cleanup_exc}")
        if image_created and image is not None:
            try:
                bpy.data.images.remove(image)
            except Exception as cleanup_exc:
                cleanup_errors.append(f"image:{type(cleanup_exc).__name__}:{cleanup_exc}")
        if cleanup_errors:
            raise RuntimeError(
                "image plane construction and owned-artifact cleanup failed: "
                f"creation={type(exc).__name__}:{exc}; cleanup={cleanup_errors!r}"
            ) from exc
        return None


# ── Mode mapping (BCS-ARCH-001) ───────────────────────────────────────

def _config_from_mode(mode_name: str) -> ImportConfig:
    """Map a BCS-ARCH-001 mode name to an ImportConfig instance.

    Valid modes: auto (default), vector, raster, hybrid.
    """
    key = (mode_name or "auto").strip().lower()
    if key == "auto":
        return ImportConfig.auto()
    if key == "vector":
        return ImportConfig.vector()
    if key == "raster":
        return ImportConfig.raster()
    if key == "hybrid":
        return ImportConfig.hybrid()
    raise ValueError(
        f"Unknown import mode: {mode_name!r}. "
        "Valid modes: auto, vector, raster, hybrid (BCS-ARCH-001)."
    )


def _apply_overrides(config: ImportConfig, ui_config: dict) -> ImportConfig:
    """Apply operator UI overrides onto an ImportConfig.

    BCS-ARCH-001 text rendering is orthogonal to mode. ``text_mode`` is
    one of ``labels | text | 3d_text | glyphs | geometry | raster``; the separate
    ``import_text`` toggle controls whether text is imported at all.
    """
    if "user_scale" in ui_config:
        scale = ui_config["user_scale"]
        if isinstance(scale, bool) or not isinstance(scale, (int, float)):
            raise ValueError("user_scale must be a finite positive number")
        try:
            scale = float(scale)
        except OverflowError as exc:
            raise ValueError("user_scale must be a finite positive number") from exc
        if not math.isfinite(scale) or scale <= 0:
            raise ValueError("user_scale must be a finite positive number")
        config.user_scale = scale
    if "import_text" in ui_config:
        config.import_text = bool(ui_config["import_text"])
    if "text_mode" in ui_config:
        text_mode = str(ui_config["text_mode"] or "3d_text").strip().lower()
        config.text_mode = text_mode
        config.strict_text_fidelity = True
    if "strict_text_fidelity" in ui_config:
        if not bool(ui_config["strict_text_fidelity"]):
            raise ValueError("strict_text_fidelity cannot be disabled")
        config.strict_text_fidelity = True
    if "ignore_images" in ui_config:
        config.ignore_images = bool(ui_config["ignore_images"])
    if "detect_arcs" in ui_config:
        config.detect_arcs = ui_config["detect_arcs"]
    if "make_faces" in ui_config:
        config.make_faces = ui_config["make_faces"]
    if "group_by_color" in ui_config:
        config.group_by_color = ui_config["group_by_color"]
    if "map_dashes" in ui_config:
        config.map_dashes = ui_config["map_dashes"]
    if "model3d_mode" in ui_config:
        mode = str(ui_config["model3d_mode"] or "off").strip().lower()
        config.model3d_mode = mode if mode in {"off", "auto", "extrude"} else "off"
    if "model3d_depth_mm" in ui_config:
        try:
            config.model3d_depth_mm = max(0.01, float(ui_config["model3d_depth_mm"]))
        except (TypeError, ValueError):
            config.model3d_depth_mm = 3.175
    return config


# ── Page range parsing ───────────────────────────────────────────────

def _parse_pages(page_str: str, total_pages: int) -> List[int]:
    """
    Parse a page range string into a list of 0-based page indices.

    Supports: 'all', '1', '1,3-5', '2-4'
    Input is 1-based (user-facing). Output is 0-based (internal).
    """
    page_str = (page_str or "all").strip().lower()

    if page_str in ("all", "", "*"):
        return list(range(total_pages))

    pages = set()
    for part in page_str.split(","):
        part = part.strip()
        m = re.match(r"^(\d+)\s*-\s*(\d+)$", part)
        if m:
            lo, hi = sorted((int(m.group(1)), int(m.group(2))))
            if lo < 1 or hi > total_pages:
                raise ValueError(
                    f"Page range out of range: {part}. This PDF has {total_pages} page(s)."
                )
            for p in range(lo, hi + 1):
                pages.add(p - 1)
        elif part.isdigit():
            idx = int(part) - 1
            if not 0 <= idx < total_pages:
                raise ValueError(
                    f"Page out of range: {part}. This PDF has {total_pages} page(s)."
                )
            pages.add(idx)
        else:
            raise ValueError(
                f"Invalid page entry: {part or '<empty>'}. Use all, 1, or 1,3-5."
            )

    return sorted(pages)


def _normalize_page_arrangement(raw: str | None) -> str:
    key = (raw or "spread").strip().lower()
    if key in {"spread", "compact", "touch", "overlay"}:
        return key
    return "spread"


# Compact must stack visibly tighter than Spread (fixed 20% gap) by default.
_COMPACT_GAP_DEFAULT = 0.05


def _normalize_page_gap_ratio(raw) -> float:
    try:
        ratio = float(raw)
    except (TypeError, ValueError):
        ratio = _COMPACT_GAP_DEFAULT
    if not math.isfinite(ratio):
        ratio = _COMPACT_GAP_DEFAULT
    return max(0.0, min(1.0, ratio))


def _offset_mm(config: Dict, key: str, default: float) -> float:
    """A Z offset in mm; 0.0 means flat. Only a missing or non-number value uses the default."""
    try:
        value = float(config.get(key))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) else float(default)


def _page_stack_step(page_height_m: float, arrangement: str, gap_ratio: float) -> float:
    h = max(0.001, float(page_height_m or 0.0))
    if arrangement == "overlay":
        return 0.0
    if arrangement == "touch":
        return h
    if arrangement == "compact":
        return h * (1.0 + gap_ratio)
    return h * 1.2


def _page_stack_offset(
    cursor_m: float,
    placed_page_height_m,
    page_height_m: float,
    arrangement: str,
) -> float:
    """World Y offset of the page about to be placed in the downward stack.

    A placed page covers ``[offset, offset + height]``.  ``cursor_m`` is the
    offset of the lowest placed page minus ``_page_stack_step`` of that page:
    the place where an equally tall page starts.  ``placed_page_height_m`` is
    the height of that lowest placed page (``None`` when no page is above, or
    when an older resume checkpoint did not record it).

    The gap belongs between facing edges: the top edge of this page must sit
    the arrangement gap below the bottom edge of the page above.  Moving the
    cursor by ``placed height - this height`` does exactly that, so a taller
    page starts lower instead of reaching up into the page above, and a
    shorter page no longer leaves a wider gap.

    Every page is placed below the one before it, so the last placed page is
    also the lowest extent of everything placed so far.

    For equal heights the correction is exactly ``0.0`` and ``x + 0.0`` is
    ``x`` bit for bit, so equal-size stacks keep their previous positions.
    """
    cursor = float(cursor_m)
    if arrangement == "overlay" or placed_page_height_m is None:
        return cursor
    placed = max(0.001, float(placed_page_height_m or 0.0))
    current = max(0.001, float(page_height_m or 0.0))
    return cursor + (placed - current)



def _legacy_resume_stack_height(doc, state, *, source_sha256, config_sha256, scale):
    """Recover missing stack height from an authenticated original PDF page only."""
    if state.get("source_sha256") != source_sha256 or state.get("config_sha256") != config_sha256:
        raise ValueError("legacy stack migration requires the authenticated PDF and import settings")
    requested = list(state.get("requested_pages") or ())
    completed = list(state.get("completed_pages") or ())
    if not completed:
        return None, None
    if (
        any(type(page) is not int or page < 1 or page > doc.page_count for page in requested + completed)
        or requested != sorted(set(requested))
        or completed != requested[:len(completed)]
        or list(state.get("remaining_pages") or ()) != requested[len(completed):]
    ):
        raise ValueError("legacy stack migration requires a completed page prefix")
    scale = float(scale)
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("legacy stack migration requires a finite positive source scale")
    page_number = completed[-1]
    page = doc.load_page(page_number - 1)
    # Match extract_page: rect is the visible CropBox, UserUnit and Rotate extent.
    rect = page.rect
    dimensions = [float(rect.width), float(rect.height)]
    if any(not math.isfinite(value) or value <= 0 for value in dimensions):
        raise ValueError("legacy stack migration has invalid source page dimensions")
    height = (dimensions[1] * _MM_PER_PT * scale) * _MM_TO_M
    if not math.isfinite(height) or height <= 0:
        raise ValueError("legacy stack migration has invalid model height")
    boxes = {name: [float(value) for value in getattr(page, name)]
             for name in ("rect", "cropbox", "mediabox")}
    if any(len(box) != 4 or any(not math.isfinite(value) for value in box) for box in boxes.values()):
        raise ValueError("legacy stack migration has invalid source box metadata")
    return height, {
        "method": "authenticated_completed_page_rect",
        "source_sha256": source_sha256,
        "config_sha256": config_sha256,
        "completed_page": page_number,
        "source_boxes_points": boxes,
        "source_rotation_degrees": int(page.rotation),
        "user_scale": scale,
        "stacked_page_height_m": height,
        "existing_objects_moved": False,
    }


def _stack_page_objects(objects, stack_offset_m: float) -> int:
    """Move each page hierarchy once, leaving child-local transforms intact."""
    page_objects = []
    seen = set()
    for obj in tuple(objects or ()):
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        page_objects.append(obj)
    page_object_ids = {id(obj) for obj in page_objects}
    moved = 0
    for obj in page_objects:
        try:
            parent = obj.parent
        except (AttributeError, ReferenceError):
            parent = None
        if parent is not None and id(parent) in page_object_ids:
            continue
        try:
            location = obj.location
            try:
                location.y += float(stack_offset_m)
            except AttributeError:
                location[1] = float(location[1]) + float(stack_offset_m)
            moved += 1
        except (AttributeError, IndexError, ReferenceError, RuntimeError, TypeError, ValueError):
            continue
    return moved


def _object_world_location(obj):
    """Return evaluated world translation, falling back for host-test doubles."""
    try:
        translation = obj.matrix_world.translation
        return [float(translation[index]) for index in range(3)]
    except (AttributeError, IndexError, ReferenceError, RuntimeError, TypeError, ValueError):
        return [float(obj.location[index]) for index in range(3)]


def _delivery_expected_locations(attempt_evidence, entity_ids):
    expected = {}
    for placement in tuple(attempt_evidence.get('placements') or ()):
        location = placement.get('actual_location_m')
        if isinstance(location, (list, tuple)) and len(location) >= 2:
            expected[str(placement.get('entity_id'))] = (float(location[0]), float(location[1]))
    for character in tuple(attempt_evidence.get("character_entities") or ()):
        verification = dict(character.get("verification") or {})
        location = verification.get("actual_location_m")
        if not isinstance(location, (list, tuple)) or len(location) < 2:
            continue
        for entity_id in tuple(character.get("entity_ids") or ()):
            expected[str(entity_id)] = (float(location[0]), float(location[1]))
    top_location = attempt_evidence.get("actual_location_m")
    if isinstance(top_location, (list, tuple)) and len(top_location) >= 2 and entity_ids:
        expected.setdefault(
            str(entity_ids[0]),
            (float(top_location[0]), float(top_location[1])),
        )
    return expected


def _world_xy_close(actual, expected):
    """Compare world XY after page stacking.

    Blender stores object world translation in float32. Absolute 1e-7 m is
    tighter than one ULP once |coord| exceeds ~1 m (later stacked pages).
    Scale the floor with magnitude so page-local proofs stay tight while
    stacked-page rasters are not deleted for quantization noise.
    """
    if actual is None or expected is None:
        return False
    if len(actual) < 2 or len(expected) < 2:
        return False
    for actual_value, expected_value in zip(actual[:2], expected[:2]):  # noqa: B905
        actual_f = float(actual_value)
        expected_f = float(expected_value)
        if not (math.isfinite(actual_f) and math.isfinite(expected_f)):
            return False
        scale = max(1.0, abs(expected_f), abs(actual_f))
        if abs(actual_f - expected_f) > max(1e-7, scale * 2e-7):
            return False
    return True


class _ObjectNameLookup:
    """Answer ``bpy.data.objects.get(name)`` from one pass over the registry.

    ``bpy.data.objects.get`` walks the whole ID list per call: binding the
    4,182 delivered text entities of the 1011 page on its 8,837-object scene
    cost 1.3 s of an 8 s import.  Object names are unique, so a snapshot taken
    before the loop gives the same answer as ``get`` for every name, and the
    snapshot is dropped whenever a cleanup removes objects.  A registry that
    cannot be iterated (host-test doubles) keeps answering through ``get``.
    """

    _UNAVAILABLE = object()

    def __init__(self, registry) -> None:
        self._registry = registry
        self._get = getattr(registry, "get", None)
        self._snapshot: Any = None

    def _build(self) -> None:
        snapshot: dict[str, Any] = {}
        try:
            for obj in self._registry:
                snapshot.setdefault(str(obj.name), obj)
        except (AttributeError, ReferenceError, RuntimeError, TypeError):
            self._snapshot = self._UNAVAILABLE
            return
        self._snapshot = snapshot

    def get(self, name: str):
        if self._snapshot is None:
            self._build()
        if self._snapshot is self._UNAVAILABLE:
            return self._get(name) if callable(self._get) else None
        return self._snapshot.get(name)

    def invalidate(self) -> None:
        self._snapshot = None


_PAGE_CLIP_RECHECK_FAILURE = "final_entity_page_clip_unverified:"
_OUTLINE_RECHECK_FAILURE = "final_source_outline_unverified:"
_OUTLINE_MODIFIER_DEPENDENT = ":unverified native modifier"


def _post_stack_failures_are_warning_only(record_failures, entity_ids) -> bool:
    """True when only the after-move sheet-edge trim re-check failed.

    The outline re-proof refuses any modifier it cannot see verified, so an
    outline letter whose trim re-check failed also reports "unverified native
    modifier"; that one is a consequence, not a separate problem.
    """
    clipped = set()
    dependent = set()
    for failure in record_failures:
        text = str(failure)
        clip_entity = next((entity_id for entity_id in entity_ids if text.startswith(
            f"{_PAGE_CLIP_RECHECK_FAILURE}{entity_id}:")), None)
        if clip_entity is not None:
            clipped.add(clip_entity)
            continue
        outline_entity = next((entity_id for entity_id in entity_ids
                               if text == f"{_OUTLINE_RECHECK_FAILURE}{entity_id}{_OUTLINE_MODIFIER_DEPENDENT}"),
                              None)
        if outline_entity is None:
            return False
        dependent.add(outline_entity)
    return bool(clipped) and dependent <= clipped


def _reverify_text_delivery_after_stack(
    delivery_records,
    *,
    page_number: int,
    stack_offset_m: float,
    provenance_opts=None,
    warnings=None,
):
    """Bind proof to final host state after every page-placement mutation.

    A record whose only failures are the float32 sheet-edge trim re-check
    (the item already passed the exact check before the sheet moved) is kept
    as delivered and appended to ``warnings`` instead of being removed.
    Glyph outlines get the full exact re-proof only in audit mode.
    """
    from .audit_mode import audit_enabled

    audit = audit_enabled()
    failures = []
    expected_types = {
        "labels": "FONT",
        "text": "FONT",
        "3d_text": "FONT",
        "glyphs": "CURVE",
        "geometry": "MESH",
        "raster": "MESH",
    }
    try:
        bpy.context.view_layer.update()
    except (AttributeError, ReferenceError, RuntimeError):
        pass
    registry = getattr(getattr(bpy, "data", None), "objects", None)
    lookup = _ObjectNameLookup(registry)
    getter = lookup.get
    page_ledger_cache = {}
    for record in tuple(delivery_records or ()):
        if (
            int(record.get("page", 0) or 0) != int(page_number)
            or record.get("status") != "delivered"
        ):
            continue
        entity_ids = [str(value) for value in tuple(record.get("entity_ids") or ())]
        attempts = tuple(record.get("attempts") or ())
        delivered_attempt = next(
            (attempt for attempt in reversed(attempts) if attempt.get("status") == "delivered"),
            {},
        )
        prior_evidence = dict(delivered_attempt.get("evidence") or {})
        expected_locations = _delivery_expected_locations(prior_evidence, entity_ids)
        representation = str(record.get("final_representation") or "")
        expected_type = expected_types.get(representation)
        entity_proofs = []
        record_failures = []
        try:
            _verify_source_page_ledger(record, page_ledger_cache)
        except (AttributeError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            record_failures.append(f'final_source_page_ledger_unverified:{exc}')
        for entity_id in entity_ids:
            obj = getter(entity_id) if callable(getter) else None
            if obj is None:
                record_failures.append(f"missing_final_entity:{entity_id}")
                continue
            try:
                actual_type = str(getattr(obj, "type", "") or "")
                location = _object_world_location(obj)
            except (AttributeError, IndexError, ReferenceError, TypeError, ValueError):
                record_failures.append(f"unreadable_final_entity:{entity_id}")
                continue
            proof = {
                "entity_id": entity_id,
                "actual_object_type": actual_type,
                "actual_location_m": location,
            }
            if expected_type and actual_type != expected_type:
                record_failures.append(f"final_entity_type_mismatch:{entity_id}")
            if not all(math.isfinite(value) for value in location):
                record_failures.append(f"nonfinite_final_entity_location:{entity_id}")
            clip_record = next((clip for clip in record.get("page_viewport_clips", ())
                                if clip.get("entity_id") == entity_id), None)
            custom_get = getattr(obj, "get", None)
            clip_guide_id = str(custom_get("pdf_page_clip_helper_id", "") or "") if callable(custom_get) else ""
            if clip_record is not None and clip_guide_id != clip_record.get("guide_entity_id"):
                record_failures.append(f"source_page_clip_crosslink_missing:{entity_id}")
            if clip_guide_id:
                try:
                    from .text_page_clip import verify_clipped_ink

                    guide = getter(clip_guide_id)
                    if guide is None or not guide.get("pdf_page_clip_helper", False):
                        raise ValueError("source text viewport operand is missing")
                    from mathutils import Vector

                    corners = [guide.matrix_world @ Vector(corner) for corner in guide.bound_box]
                    bounds = (min(p.x for p in corners), min(p.y for p in corners),
                              max(p.x for p in corners), max(p.y for p in corners))
                    proof["source_page_viewport"] = verify_clipped_ink(
                        obj, bpy, bounds, float(obj["pdf_page_clip_expected_area_m2"]),
                        tuple(obj["pdf_page_clip_source_z_m"]),
                    )
                except (AttributeError, KeyError, ReferenceError, RuntimeError, TypeError, ValueError) as error:
                    record_failures.append(f"final_entity_page_clip_unverified:{entity_id}:{error}")
            if prior_evidence.get('outline_source') == 'source_renderer_svg':
                try:
                    from .bl_source_outline_builder import verify_source_outline_entity

                    bindings = [row for row in prior_evidence.get('placements', ())
                                if row.get('entity_id') == entity_id]
                    if len(bindings) != 1:
                        raise ValueError('source outline creation transform is unbound')
                    expected_matrix = [list(row) for row in bindings[0]['creation_world_matrix']]
                    expected_matrix[1][3] += float(stack_offset_m)
                    proof['source_outline'] = verify_source_outline_entity(
                        obj, expected_world_matrix=expected_matrix,
                        page_clip_verified=bool(proof.get('source_page_viewport')),
                        light=not audit,
                    )
                    for key in ('source_outline_sha256', 'source_placement_index'):
                        if proof['source_outline'].get(key) != bindings[0].get(key) or key not in bindings[0]:
                            raise ValueError(f'original outline occurrence binding changed: {key}')
                    if proof['source_outline'].get('source_page_ledger') != prior_evidence.get('source_page_ledger'):
                        raise ValueError('original source page occurrence ledger binding changed')
                except (AttributeError, KeyError, IndexError, ReferenceError, RuntimeError, TypeError, ValueError) as error:
                    record_failures.append(f'final_source_outline_unverified:{entity_id}:{error}')
            prior_location = expected_locations.get(entity_id)
            if prior_location is not None:
                expected_location = [
                    prior_location[0],
                    prior_location[1] + float(stack_offset_m),
                ]
                proof["expected_location_m"] = expected_location
                if not _world_xy_close(location, expected_location):
                    record_failures.append(f"final_entity_location_mismatch:{entity_id}")
            entity_proofs.append(proof)
        if not entity_ids:
            record_failures.append("final_entity_identity_missing")
        final_proof = {
            "status": "failed" if record_failures else "verified",
            "page_number": int(page_number),
            "stack_offset_m": float(stack_offset_m),
            "representation": representation,
            "entities": entity_proofs,
            "failures": record_failures,
        }
        record["final_state_verification"] = final_proof
        if delivered_attempt:
            delivered_attempt["final_state_verification"] = final_proof
        if record_failures and _post_stack_failures_are_warning_only(record_failures, entity_ids):
            final_proof["status"] = "warning"
            record["post_stack_recheck"] = {"status": "warning", "failures": list(record_failures)}
            if warnings is not None:
                warnings.append({
                    "item_id": str(record.get("item_id") or ""),
                    "page": int(page_number),
                    "failures": list(record_failures),
                })
            continue
        if record_failures:
            item_id = str(record.get("item_id") or "")
            outcomes = getattr(provenance_opts, "_text_delivery_outcomes", None)
            outcome = outcomes.get(item_id) if isinstance(outcomes, dict) else None
            if outcome is None:
                cleanup = {
                    "status": "failed",
                    "removed": [],
                    "detail": "runtime delivery ownership record missing",
                }
            else:
                try:
                    cleanup = cleanup_delivery_outcome(outcome)
                except Exception as exc:
                    cleanup = {
                        "status": "failed",
                        "removed": [],
                        "exception_type": type(exc).__name__,
                        "detail": str(exc),
                    }
                if cleanup.get("status") == "complete" and isinstance(outcomes, dict):
                    outcomes.pop(item_id, None)
                # Objects may have been removed; later names must not resolve to them.
                lookup.invalidate()
            final_proof["cleanup"] = cleanup
            failure = {
                "item_id": item_id,
                "page": int(page_number),
                "failures": list(record_failures),
                "cleanup": cleanup,
            }
            failures.append(failure)
            record["status"] = "failed"
            record["reason"] = "post_stack_final_state_verification_failed"
            record["final_representation"] = None
            record["fallback_used"] = False
            if cleanup.get("status") == "complete":
                record["entity_ids"] = []
            if provenance_opts is not None:
                counts = getattr(
                    provenance_opts,
                    "_text_delivered_entity_counts",
                    None,
                )
                bucket = {
                    "labels": "native_label",
                    "text": "native_text",
                    "3d_text": "native_3d_text",
                    "glyphs": "glyph_curve",
                    "geometry": "geometry_mesh",
                    "raster": "raster_patch",
                }.get(representation)
                if isinstance(counts, dict) and bucket:
                    counts[bucket] = max(0, int(counts.get(bucket, 0) or 0) - 1)
                provenance = getattr(
                    provenance_opts,
                    "_source_provenance_objects",
                    None,
                )
                if isinstance(provenance, list):
                    source_span_id = int(record.get("source_span_id", 0) or 0)
                    provenance[:] = [
                        value
                        for value in provenance
                        if not (
                            int(getattr(value, "page", 0) or 0) == int(page_number)
                            and int(getattr(value, "span_id", -1) or -1)
                            == source_span_id
                        )
                    ]
    return failures


# ── Main import entry point ──────────────────────────────────────────

def import_pdf(
    filepath: str,
    config: Optional[dict] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    context=None,
    cancel_callback: Optional[Callable[[], bool]] = None,
) -> Dict[str, int]:
    """Blocking entry point retained for scripts and headless imports."""
    steps = iter_import_pdf(filepath, config, progress_callback, context, cancel_callback)
    try:
        while True:
            try:
                next(steps)
            except StopIteration as completed:
                return completed.value
    finally:
        steps.close()


def iter_import_pdf(
    filepath: str,
    config: Optional[dict] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    context=None,
    cancel_callback: Optional[Callable[[], bool]] = None,
):
    """
    Import a PDF on the calling thread, yielding between delivery phases.

    A modal operator advances this generator on main-thread timer events so
    Blender can process Escape and the Cancel command between phases. Headless
    callers use import_pdf, which consumes the same pipeline without waiting.
    The terminal StopIteration value is the stats dict. Cancellation must be
    requested through the callback and then drained so existing page rollback
    and checkpoint verification run; closing a paused generator is not a stop.

    Args:
        filepath: Absolute path to the PDF file.
        config: Dict with keys like 'mode', 'pages', 'text_mode',
                'import_text', 'detect_arcs', 'make_faces',
                'group_by_color', 'map_dashes', 'user_scale'.
                'user_scale' is a finite positive number multiplying the
                PDF-to-model dimensions; it defaults to 1.0 and applies to
                extraction, page placement, and resume checkpoints.
        progress_callback: Optional callable(progress_float, message_str).
        context: Optional bpy.context for Blender window-manager progress bar.
                 Pass None for CLI/headless mode.

    Returns:
        Stats dict with keys: pages, primitives, text_items, collections,
        elapsed, curves, meshes, circles, arcs, pages_imported.

    Raises:
        RuntimeError: If PyMuPDF is not available.
        FileNotFoundError: If the PDF file does not exist.
    """
    if config is None:
        config = {}
    if "strict_text_fidelity" in config and not bool(config["strict_text_fidelity"]):
        raise ValueError("strict_text_fidelity cannot be disabled")

    visual_style = str(config.get("visual_style", "source") or "source").strip().lower()
    if visual_style not in {"source", "blueprint", "high_contrast"}:
        visual_style = "source"
    line_z_offset_m = _offset_mm(config, "line_z_offset_mm", 0.10) * _MM_TO_M
    text_z_offset_m = _offset_mm(config, "text_z_offset_mm", 0.35) * _MM_TO_M
    image_z_offset_m = _offset_mm(config, "image_z_offset_mm", 0.0) * _MM_TO_M
    auto_focus_view = bool(config.get("auto_focus_view", True))
    keep_selection_after_focus = bool(config.get("keep_selection_after_focus", False))
    auto_hide_default_cube = bool(config.get("auto_hide_default_cube", True))

    # Blender window-manager progress bar (safe when context is None)
    wm = None
    if context is not None:
        try:
            wm = context.window_manager
            wm.progress_begin(0, 100)
        except Exception:
            wm = None

    def _wm_progress(pct: float):
        """Update Blender's progress bar (0.0-1.0 -> 0-100)."""
        if wm is not None:
            try:
                wm.progress_update(int(pct * 100))
            except Exception:
                pass

    def _progress(pct: float, msg: str):
        keep_going = None
        if progress_callback:
            keep_going = progress_callback(pct, msg)
        _wm_progress(pct)
        if keep_going is False:
            return False
        if cancel_callback is not None:
            try:
                if cancel_callback() is True:
                    return False
            except Exception:
                pass
        return True

    t_start = time.perf_counter()
    phase_timings_ms: Dict[str, float] = {}
    helper_timings_ms: Dict[str, float] = {}
    doc = None
    image_dir = ""
    image_dir_owned = False
    image_cache = _ImportImageCache()
    sheet_workspace = None
    from . import audit_mode

    # Heavy self-proofs run only in audit mode (config, BC_PDF_AUDIT, or the
    # "Audit import (slow self-checks)" preference); default off.
    audit = audit_mode.resolve_audit_mode(config, _addon_preferences())
    audit_token = audit_mode.activate(audit)

    try:
        # 1. Verify PyMuPDF is available
        t_phase = time.perf_counter()
        _progress(0.0, "Checking dependencies...")
        if not check_pymupdf():
            from .dependency_manager import ensure_pymupdf_runtime

            if not ensure_pymupdf_runtime(auto_install=False):
                from .dependency_manager import runtime_unavailable_message

                # Platform-accurate: on macOS/Linux the bundled wheel is
                # Windows-only, so "reinstall the ZIP" is advice to repeat the one
                # action that cannot work.
                raise RuntimeError(runtime_unavailable_message())

        ensure_lib_path()
        from .pdfcadcore.fitz_loader import import_fitz
        from .dependency_manager import get_lib_dir

        fitz = import_fitz(prefer_lib_dir=str(get_lib_dir()))
        phase_timings_ms["dependencies_ms"] = (time.perf_counter() - t_phase) * 1000.0

        # 2. Verify file exists
        t_phase = time.perf_counter()
        if not os.path.isfile(filepath):
            raise FileNotFoundError(f"PDF file not found: {filepath}")

        hidden_startup_cube = 0
        if auto_hide_default_cube:
            hidden_startup_cube = _auto_hide_default_cube(bpy.context.scene)

        # 3. Build ImportConfig from mode + overrides (BCS-ARCH-001)
        import_cfg = _config_from_mode(config.get("mode", "auto"))
        import_cfg = _apply_overrides(import_cfg, config)
        if import_cfg.import_text and str(import_cfg.text_mode or "3d_text") != "none":
            import_cfg.text_mode = normalize_representation(import_cfg.text_mode)
            try:
                from .pdfcadcore.source_provenance import ensure_import_session_id

                ensure_import_session_id(import_cfg)
            except ImportError:
                pass

        # 4. Reset pdfcadcore ID counter
        reset_ids()
        phase_timings_ms["setup_ms"] = (time.perf_counter() - t_phase) * 1000.0

        # 5. Open PDF
        t_phase = time.perf_counter()
        _progress(0.05, "Opening PDF...")
        from .pdfcadcore.fitz_loader import damaged_pdf_warning, safe_open

        doc = safe_open(filepath)
        # A damaged PDF MuPDF repaired while opening is imported, but part of
        # the drawing may be missing: the operator says so when the import ends.
        pdf_repair_warning = damaged_pdf_warning(doc)
        total_pages = doc.page_count

        # 6. Determine pages to import
        page_indices = _parse_pages(config.get("pages", "all"), total_pages)
        requested_page_indices = list(page_indices)
        phase_timings_ms["open_pdf_ms"] = (time.perf_counter() - t_phase) * 1000.0
        if not page_indices:
            doc.close()
            elapsed = time.perf_counter() - t_start
            phase_timings_ms["total_ms"] = elapsed * 1000.0
            return {
                "pages_imported": 0, "pages": 0, "primitives": 0,
                "text_items": 0, "collections": 0, "elapsed": elapsed,
                "curves": 0, "meshes": 0, "circles": 0, "arcs": 0, "images": 0,
                "performance_phases": phase_timings_ms,
            }

        yield {"phase": "opened", "pages": len(page_indices)}

        # write_resume_checkpoint is intentionally absent: both call sites now go
        # through _write_resume_checkpoint_guarded, which resolves the writer
        # itself. A function-local import would not be visible to it anyway,
        # since it looks in module globals before falling back to its own import.
        from .import_session import (
            ImportCancelledError,
            build_resume_state,
            load_resume_checkpoint,
            resume_config_sha256,
            resume_content_sha256,
        )
        from .resume_snapshot import ResumeSnapshot

        source_sha256 = _sha256_path(filepath)
        config_sha256 = resume_config_sha256(config)
        importer_content_sha256 = resume_content_sha256()
        checkpoint_path = str(config.get("resume_checkpoint_path") or "").strip()
        if not checkpoint_path:
            checkpoint_path = os.path.join(
                tempfile.gettempdir(),
                f"bc_bl_resume_{source_sha256[:12]}_{config_sha256[:12]}.json",
            )
        requested_page_numbers = [index + 1 for index in requested_page_indices]
        resume_state = None
        if bool(config.get("resume")):
            if not os.path.isfile(checkpoint_path):
                # Every sheet of the last run was built (or none was started).
                raise NothingToResumeError(
                    "Nothing to resume: no import of this PDF with these settings was "
                    "left unfinished. Turn off Resume Interrupted Import to import it again."
                )
            resume_state = load_resume_checkpoint(
                checkpoint_path,
                source_sha256=source_sha256,
                config_sha256=config_sha256,
                importer_content_sha256=importer_content_sha256,
            )
            if list(resume_state.get("requested_pages") or []) != requested_page_numbers:
                raise ValueError("resume checkpoint page selection does not match this import")
            remaining = set(int(page) for page in resume_state.get("remaining_pages") or [])
            page_indices = [index for index in requested_page_indices if index + 1 in remaining]
            if not page_indices:
                raise ValueError("resume checkpoint has no unfinished pages")

        # 7. Create or recover the root collection
        basename = os.path.splitext(os.path.basename(filepath))[0]
        if resume_state is not None:
            root_name = str(resume_state.get("root_collection") or "")
            try:
                root_col = bpy.data.collections.get(root_name)
            except (AttributeError, TypeError):
                root_col = None
            if root_col is None:
                raise ValueError(
                    "resume checkpoint root collection is missing from this Blender scene"
                )
            if root_col.get("pdf_import_resume_blocked"):
                raise ValueError(str(root_col["pdf_import_resume_blocked"]))
            collections_created = int(
                (resume_state.get("aggregate_stats") or {}).get("collections", 1) or 1
            )
        else:
            root_col = bpy.data.collections.new(f"PDF Import - {basename}")
            bpy.context.scene.collection.children.link(root_col)
            collections_created = 1  # root collection
        from .sheet_workspace import SheetWorkspace, use_sheet_scenes

        sheet_workspace = (SheetWorkspace(bpy, root_col, source_sha256)
                           if use_sheet_scenes(config, len(requested_page_indices)) else None)
        text_delivery_enabled = (
            bool(import_cfg.import_text)
            and str(import_cfg.text_mode or "3d_text").strip().lower() != "none"
        )
        image_dir = (
            tempfile.mkdtemp(prefix="bc_bl_pdf_images_")
            if (not import_cfg.ignore_images or text_delivery_enabled)
            else ""
        )
        image_dir_owned = bool(
            image_dir
            and Path(image_dir).name.startswith("bc_bl_pdf_images_")
        )

        # 8. Build config dict for geometry builder
        builder_config = {
            "make_faces": import_cfg.make_faces,
            "ignore_fill_only_shapes": bool(config.get("ignore_fill_only_shapes", True)),
            "group_by_color": import_cfg.group_by_color,
            "map_dashes": import_cfg.map_dashes,
            # pdfcadcore keeps dash arrays in PDF points; the builder converts
            # them with the same pt->mm factor the extractor used for geometry.
            "pt_to_model_mm": _MM_PER_PT * import_cfg.user_scale,
            "visual_style": visual_style,
            "line_z_offset_m": line_z_offset_m,
            "model3d_mode": getattr(import_cfg, "model3d_mode", "off"),
            "model3d_depth_m": float(getattr(import_cfg, "model3d_depth_mm", 3.175) or 3.175) * _MM_TO_M,
        }

        # 9. Process each page
        total_stats = {
            "pages_imported": 0, "primitives": 0, "text_items": 0,
            "curves": 0, "meshes": 0, "circles": 0, "arcs": 0, "images": 0,
            "image_source_instances": 0,
            "inline_image_source_instances": 0,
            "image_composites": 0,
            "raster_pages_imported": 0,
            "skipped_fill_only": 0,
            "recognition_skipped_pages": 0,
            "hidden_startup_cube": hidden_startup_cube,
            "text_source_spans": 0,
            "text_glyph_estimate": 0,
            "parts_bootstrap_text_items": [],
            "model3d_solids": 0,
            "raster_delivery_failures": [],
            "geometry_delivery_issues": [],
            "clip_fill_delivery": _new_clip_fill_delivery(),
            "text_final_state_failures": [],
            "cancelled": False,
        }
        if resume_state is not None:
            aggregate = dict(resume_state.get("aggregate_stats") or {})
            for key, value in aggregate.items():
                if key != "cancelled":
                    total_stats[key] = value
            total_stats["cancelled"] = False
            prior_delivery = [
                dict(item)
                for item in list(resume_state.get("text_delivery_items") or [])
                if isinstance(item, dict)
            ]
            if prior_delivery:
                import_cfg._text_delivery_records = prior_delivery
        total_stats["audit_mode"] = bool(audit)
        total_stats["pdf_repair_warning"] = pdf_repair_warning
        raster_pages_imported = int(
            total_stats.get("raster_pages_imported", 0) or 0
        )
        total_page_count = max(1, len(requested_page_indices))

        def _page_progress(page_offset: int, stage: float) -> float:
            stage_clamped = max(0.0, min(1.0, float(stage)))
            base = 0.10 + 0.75 * (page_offset / total_page_count)
            span = 0.75 / total_page_count
            return min(0.95, base + span * stage_clamped)

        def _add_phase_ms(name: str, started: float) -> None:
            phase_timings_ms[name] = float(phase_timings_ms.get(name, 0.0) or 0.0) + (
                (time.perf_counter() - started) * 1000.0
            )

        # Multi-page stacking: shift each page downward by accumulated heights.
        # ``_page_stack_cursor_m`` is where a page as tall as the last placed
        # one would start; ``_page_stack_offset`` corrects it for the height of
        # the page actually being placed so page rectangles never intersect.
        _page_stack_cursor_m = float(
            (resume_state or {}).get("next_stack_offset_m", 0.0) or 0.0
        )
        _stacked_page_height_m = (resume_state or {}).get("stacked_page_height_m")
        if _stacked_page_height_m is not None:
            _stacked_page_height_m = float(_stacked_page_height_m)
        _page_arrangement = _normalize_page_arrangement(config.get("page_arrangement"))
        _page_gap_ratio = _normalize_page_gap_ratio(config.get("page_gap_ratio"))
        if resume_state is not None and _stacked_page_height_m is None and _page_arrangement != "overlay":
            _stacked_page_height_m, migration = _legacy_resume_stack_height(
                doc, resume_state, source_sha256=source_sha256,
                config_sha256=config_sha256, scale=import_cfg.user_scale,
            )
            if migration is not None:
                total_stats["resume_stack_migration"] = migration

        use_streaming = len(page_indices) > 1 or resume_state is not None
        page_numbers = [idx + 1 for idx in page_indices]
        stream_cancelled = False
        cancelled_page = None
        completed_pages: List[int] = list(
            (resume_state or {}).get("completed_pages", []) or []
        )
        t_pages_phase = time.perf_counter()

        def _current_resume_state() -> Dict[str, Any]:
            delivery_items = [
                dict(item)
                for item in list(getattr(import_cfg, "_text_delivery_records", ()) or ())
                if int(item.get("page", 0) or 0) in completed_pages
            ]
            aggregate_stats = {}
            for key, value in total_stats.items():
                try:
                    json.dumps(value, allow_nan=False)
                except (TypeError, ValueError):
                    continue
                aggregate_stats[key] = value
            aggregate_stats["collections"] = collections_created
            return build_resume_state(
                source_sha256=source_sha256,
                config_sha256=config_sha256,
                requested_pages=requested_page_numbers,
                completed_pages=completed_pages,
                root_collection=str(getattr(root_col, "name", "") or ""),
                next_stack_offset_m=_page_stack_cursor_m,
                stacked_page_height_m=_stacked_page_height_m,
                importer_content_sha256=importer_content_sha256,
                aggregate_stats=aggregate_stats,
                text_delivery_items=delivery_items,
            )

        def _iter_pages_for_import():
            """Yield (loop_index, page_idx, page_num, page, page_data) per page."""
            extract_kwargs = dict(
                scale=import_cfg.user_scale,
                flip_y=import_cfg.flip_y,
                detect_arcs=import_cfg.detect_arcs,
                arc_fit_tol_mm=import_cfg.arc_fit_tol_mm,
                min_arc_angle_deg=import_cfg.min_arc_angle_deg,
                arc_min_pts=getattr(import_cfg, "arc_sampling_pts", 5),
            )
            # arc_min_pts is consumed by extract_page / iter_pages via pdfcadcore;
            # arc_sampling_pts in ImportConfig maps to that gate parameter.
            if use_streaming:
                stream_base = 0

                def _on_stream_progress(prog):
                    nonlocal stream_cancelled
                    page_offset = stream_base + prog.page_index - 1
                    keep_going = _progress(
                        _page_progress(page_offset, 0.35),
                        f"Extracted page {prog.page_number}/{len(page_numbers)}: "
                        f"{prog.primitive_count} primitives ({prog.elapsed_s:.1f}s)",
                    )
                    if keep_going is False:
                        stream_cancelled = True
                        return False
                    if prog.over_budget:
                        keep_going = _progress(
                            _page_progress(page_offset, 0.38),
                            f"Page {prog.page_number} exceeded soft budget ({prog.elapsed_s:.1f}s)",
                        )
                        if keep_going is False:
                            stream_cancelled = True
                            return False
                    return False if stream_cancelled else None

                def _stream_pages():
                    # iter_pages ends with a page it cannot extract, so after that
                    # page's second attempt the stream reopens on the pages left.
                    nonlocal stream_base
                    pending = list(page_numbers)
                    stream = None
                    while stream is not None or pending:  # iter_pages reads "no pages" as "all"
                        if stream is None:
                            stream_base = len(page_numbers) - len(pending)
                            stream = iter_pages(
                                doc,
                                pages=pending,
                                progress=_on_stream_progress,
                                **extract_kwargs,
                            )
                        try:
                            page_num, page_data = next(stream)
                        except StopIteration:
                            return
                        except Exception as error:
                            if not pending:
                                raise
                            stream = None
                            page_num = pending[0]
                            page_data = _extract_page_with_readable_clip_fills(
                                doc, page_num, extract_kwargs, error
                            )
                        if page_num in pending:
                            del pending[: pending.index(page_num) + 1]
                        yield page_num, page_data

                for loop_i, (page_num, page_data) in enumerate(_stream_pages()):
                    page_idx = page_num - 1
                    page = doc.load_page(page_idx)
                    yield loop_i, page_idx, page_num, page, page_data
            else:
                page_idx = page_indices[0]
                page_num = page_idx + 1
                page = doc.load_page(page_idx)
                t_extract = time.perf_counter()
                try:
                    page_data = extract_page(page, page_num, **extract_kwargs)
                except Exception as error:
                    page_data = _extract_page_with_readable_clip_fills(
                        doc, page_num, extract_kwargs, error
                    )
                _add_phase_ms('source_extraction_ms', t_extract)
                yield 0, page_idx, page_num, page, page_data

        last_completed_resume = ResumeSnapshot(_current_resume_state()).packed
        for i, _page_idx, page_num, page, page_data in _iter_pages_for_import():
            if _progress(
                _page_progress(i, 0.05),
                f"Processing page {page_num}/{len(page_indices)}...",
            ) is False:
                cancelled_page = page_num
                break

            import_mode = (import_cfg.import_mode or "auto").strip().lower()
            # The issues ride on the resolver's list object; read them before
            # anything can rebuild that list.
            page_clip_fill_issues = clip_fill_issues(
                getattr(page_data, "_source_drawings", None)
            )
            # Read beside the clip-fill records, from the same extracted page.
            page_glyph_code_issues = core_glyph_code_issues(page)

            tile_layers = []
            tile_meshes = 0
            if import_mode != "raster":
                from .bl_tiling_patterns import pattern_layers
                try:
                    tile_layers, cell_orders, tile_issues = pattern_layers(page)
                except (ArithmeticError, AttributeError, RuntimeError, TypeError, ValueError) as exc:
                    cell_orders = set()
                    tile_issues = [dict(stage="tiling_pattern", status="failed", reason=str(exc))]
                if cell_orders:
                    # get_drawings exposes one unplaced copy of the tile artwork.
                    page_data.primitives = [p for p in page_data.primitives if p.source_draw_order not in cell_orders]
                    page_clip_fill_issues = [row for row in page_clip_fill_issues if row.get("seqno") not in cell_orders]
                total_stats["geometry_delivery_issues"].extend(dict(page=page_num, **item) for item in tile_issues)

            # 9a. Auto-mode classification (before extraction)
            if import_mode == "auto":
                t_phase = time.perf_counter()
                raw_drawings = getattr(page_data, "_source_drawings", None)
                if raw_drawings is None:
                    raw_drawings = page.get_drawings()
                if drawings_need_text_counts(raw_drawings):
                    text_blocks = page.get_text("blocks") or []
                    text_words = page.get_text("words") or []
                else:
                    text_blocks = []
                    text_words = []
                mbox = page.mediabox
                page_area = float(mbox.width) * float(mbox.height)
                classification = classify_page_content(
                    raw_drawings,
                    text_blocks_count=len(text_blocks),
                    text_words_count=len(text_words),
                    page_area=page_area,
                )
                if not tile_layers and _should_rasterize_auto_page(classification):
                    _progress(
                        _page_progress(i, 0.15),
                        f"Auto-mode: {classification['reason']} — favoring raster import for page {page_num}",
                    )
                    import_mode = "raster"
                _add_phase_ms("classify_ms", t_phase)

            _progress(_page_progress(i, 0.35), f"Parsed page {page_num}: {len(page_data.primitives)} primitives")
            _merge_scale_into_stats(total_stats, page_data)
            total_stats["text_source_spans"] += len(page_data.text_items or [])
            total_stats["text_glyph_estimate"] += sum(
                len(str(getattr(item, "text", "") or ""))
                for item in (page_data.text_items or [])
            )
            # The BOM and 3D intent reports use only the source text and sheet.
            # Keeping the extracted spans here would retain every completed
            # page's font programs, paint evidence and individual glyph layouts.
            total_stats["parts_bootstrap_text_items"].extend(
                {"text": item.text, "page": page_num}
                for item in (page_data.text_items or ())
            )
            complexity = estimate_import_complexity(
                page_count=len(requested_page_indices),
                primitive_count=int(total_stats.get("primitives", 0) or 0)
                + len(page_data.primitives or []),
                text_item_count=int(total_stats.get("text_source_spans", 0) or 0),
                glyph_count=int(total_stats.get("text_glyph_estimate", 0) or 0),
                text_mode=(
                    str(import_cfg.text_mode or "none")
                    if import_cfg.import_text
                    else "none"
                ),
            )
            total_stats["complexity"] = complexity
            _progress(_page_progress(i, 0.40), complexity["message"])

            if import_mode != "raster" and import_cfg.make_faces and import_cfg.model3d_mode == "off":
                from .bl_visible_strokes import apply_visible_paint
                apply_visible_paint(page, page_data, import_cfg.user_scale, import_cfg.flip_y, import_cfg.map_dashes)

            # Bind exact visible source marks before optional micro-line cleanup.
            # Their tiny centerline length does not describe their painted area.
            from .bl_source_capsules import (
                prepare_capsules, cleanup_preserving_capsules,
            )

            prepared_capsules = []
            prepared_round_strokes = []
            if import_mode != "raster":
                t_capsule_plan = time.perf_counter()
                prepared_capsules, unresolved_capsules = prepare_capsules(
                    page, page_data, source_sha256=source_sha256, page_number=page_num,
                    user_scale=import_cfg.user_scale, flip_y=import_cfg.flip_y,
                    used_pixels=int(total_stats.get('nontext_composite_pixels', 0)),
                )
                total_stats.setdefault('source_capsule_footprints', []).extend(unresolved_capsules)
                _add_phase_ms('source_capsule_plan_ms', t_capsule_plan)
                from .bl_round_strokes import prepare_round_strokes

                prepared_round_strokes, unresolved_round_strokes = prepare_round_strokes(
                    page, page_data, source_sha256=source_sha256, page_number=page_num,
                    user_scale=import_cfg.user_scale, flip_y=import_cfg.flip_y,
                )
                total_stats.setdefault('source_round_stroke_footprints', []).extend(unresolved_round_strokes)

            # 9c. Geometry cleanup (remove micro-segments)
            if import_cfg.cleanup_level != "conservative" or import_cfg.min_seg_len > 0:
                t_phase = time.perf_counter()
                cleanup_stats = cleanup_preserving_capsules(
                    page_data.primitives, prepared_capsules + prepared_round_strokes, cleanup_primitives,
                    cleanup_level=import_cfg.cleanup_level,
                )
                _add_phase_ms("cleanup_ms", t_phase)
                if import_cfg.verbose and cleanup_stats.get("removed_micro", 0) > 0:
                    _progress(_page_progress(i, 0.45), f"Cleanup: removed "
                              f"{cleanup_stats['removed_micro']} micro-segments "
                              f"on page {page_num}")

            if (
                import_mode == "auto"
                and import_cfg.raster_fallback
                and not tile_layers
                and _looks_like_text_cloud_page(len(page_data.primitives), page_data.text_items)
            ):
                profile = _text_item_profile(page_data.text_items)
                _progress(
                    _page_progress(i, 0.50),
                    f"Auto-mode: text-heavy page ({profile['total']} text / {len(page_data.primitives)} vectors) — raster for page {page_num}",
                )
                import_mode = "raster"

            # 9d. Hatch detection (post-extraction, on primitives)
            if import_cfg.hatch_mode != "import":
                hatch_ids = tag_hatch_primitives(page_data.primitives)
                if hatch_ids:
                    if import_cfg.hatch_mode == "skip":
                        page_data.primitives = [
                            p for p in page_data.primitives
                            if p.id not in hatch_ids
                        ]
                    elif import_cfg.hatch_mode == "group":
                        for p in page_data.primitives:
                            if p.id in hatch_ids:
                                p.generic_tags.append("hatch_line")

            # 9e. Optional recognition pass
            recognition_skip_reason = _skip_semantic_recognition_for_speed(page_data)
            if recognition_skip_reason:
                total_stats["recognition_skipped_pages"] += 1
                _progress(
                    _page_progress(i, 0.55),
                    f"Skipping semantic recognition on page {page_num}: {recognition_skip_reason}",
                )
            else:
                _progress(_page_progress(i, 0.55), f"Recognition pass on page {page_num}...")
                t_phase = time.perf_counter()
                try:
                    recognition.run(page_data, mode="auto")
                except Exception:
                    # Recognition failure is non-fatal
                    pass
                _add_phase_ms("recognition_ms", t_phase)

            # 9e2. Page raster plan. A page raster is opaque white paper, so the
            # text and vectors of a page whose raster carries ink are built in
            # the source colors; that has to be known before either is built.
            page_visual_style = visual_style
            page_raster_trigger = ""
            page_raster_plan = None
            early_image_placements = None
            early_image_error = None
            if not import_cfg.ignore_images:
                t_phase = time.perf_counter()
                if import_mode == "raster":
                    page_raster_trigger = "raster_page"
                elif import_cfg.raster_fallback and not tile_layers and (
                    not page_data.primitives or _looks_like_page_frame_only(page_data)
                ):
                    # The sparse-page fallback applies to a page without
                    # embedded images: read them here, once, for step 9i.
                    try:
                        early_image_placements = _extract_image_placements(
                            doc, page, page_num, import_cfg, image_dir)
                    except EmbeddedImageDeliveryError as error:
                        early_image_error = error
                    if early_image_error is None and not early_image_placements:
                        page_raster_trigger = "sparse_vector_shell"
                if page_raster_trigger:
                    page_text_to_build = (
                        list(page_data.text_items or ())
                        if import_cfg.import_text and import_cfg.text_mode != "none"
                        else []
                    )
                    page_raster_plan = _plan_page_raster(
                        page, page_num, import_cfg, image_dir, page_text_to_build)
                    if (
                        page_raster_plan["rendered"]
                        and not _page_raster_is_blank(page_raster_plan["rendered"])
                    ):
                        page_visual_style = "source"
                        # A scan delivers nothing on top of its raster: say nothing.
                        if visual_style != "source" and (
                            page_text_to_build
                            or (import_mode != "raster" and page_data.primitives)
                        ):
                            _progress(
                                _page_progress(i, 0.56),
                                f"Auto-mode: page {page_num} keeps a page raster — "
                                "text and vectors use source colors on its white paper",
                            )
                _add_phase_ms("images_ms", t_phase)

            # 9f. Create page collection
            page_col = bpy.data.collections.new(f"PDF_Page_{page_num}")
            root_col.children.link(page_col)
            collections_created += 1

            # 9g. Build geometry
            page_stats = {"curves": 0, "meshes": 0, "circles": 0, "arcs": 0}
            image_order_plans = []
            rectangle_order_plans = []
            triangle_order_plans = []
            compound_order_plans = []
            # Optional SVG paint-order checks this page could not run (its SVG
            # export is not valid XML). The page still imports; they are reported.
            page_svg_declines = []
            if import_mode != "raster":
                page_builder_config = dict(builder_config)
                page_builder_config["visual_style"] = page_visual_style
                from .bl_compound_fills import bind_nonzero_windings
                from .pdf_paint_proof import optional_page_svg

                if any(row.get("type") == "f" and row.get("even_odd") is False
                       for row in getattr(page_data, "_source_drawings", ())):
                    try:
                        page_builder_config["_source_nonzero_windings"] = bind_nonzero_windings(
                            page_data, optional_page_svg(page, text_as_path=False),
                            progress_callback=lambda _i=i, _pn=page_num: _progress(_page_progress(_i, 0.72),
                                                               f"Verifying source fill winding for page {_pn}..."))
                    except ImportCancelledError:
                        cancelled_page = page_num
                        _discard_page_collection(page_col)
                        break
                from .opaque_rectangle_proof import plan_opaque_rectangles
                from .opaque_rectangle_order import bind_rectangle_plans

                t_rectangle_plan = time.perf_counter()
                rectangle_order_plans, unqualified_masks = bind_rectangle_plans(
                    plan_opaque_rectangles(page, source_sha256, declined=page_svg_declines),
                    page_data, page.rect,
                    user_scale=import_cfg.user_scale, flip_y=import_cfg.flip_y,
                )
                total_stats.setdefault('opaque_rectangle_paint_order', []).extend(unqualified_masks)
                _add_phase_ms('source_rectangle_plan_ms', t_rectangle_plan)
                from .triangle_paint_order import plan_terminal_triangles

                t_triangle_plan = time.perf_counter()
                triangle_order_plans, unqualified_triangles = plan_terminal_triangles(
                    page, page_data, source_sha256,
                    user_scale=import_cfg.user_scale, flip_y=import_cfg.flip_y,
                    declined=page_svg_declines,
                )
                total_stats.setdefault('terminal_triangle_paint_order', []).extend(unqualified_triangles)
                _add_phase_ms('source_triangle_plan_ms', t_triangle_plan)
                from .compound_paint_order import plan_compound_fills

                t_compound_plan = time.perf_counter()
                compound_order_plans, unqualified_compounds = plan_compound_fills(
                    page, page_data, source_sha256,
                    user_scale=import_cfg.user_scale, flip_y=import_cfg.flip_y,
                    later_rectangle_plans=rectangle_order_plans,
                    declined=page_svg_declines,
                )
                total_stats.setdefault('compound_fill_paint_order', []).extend(unqualified_compounds)
                _add_phase_ms('source_compound_plan_ms', t_compound_plan)
                if not import_cfg.ignore_images:
                    from .image_paint_order import plan_opaque_images

                    t_image_plan = time.perf_counter()
                    image_order_plans = plan_opaque_images(
                        page, page_data, user_scale=import_cfg.user_scale, flip_y=import_cfg.flip_y,
                        raster_dpi=import_cfg.raster_dpi, declined=page_svg_declines,
                    )
                    for image_plan in image_order_plans:
                        image_plan['source_pdf_sha256'] = source_sha256
                    _add_phase_ms('source_image_plan_ms', t_image_plan)
                    page_builder_config['_image_order_isolated_stroke_ids'] = {
                        primitive_id for plan in image_order_plans for primitive_id in plan['later_strokes'].values()
                    }
                page_builder_config.setdefault('_image_order_isolated_stroke_ids', set()).update(
                    spec['primitive_id'] for spec in prepared_capsules
                )
                page_builder_config['_image_order_isolated_stroke_ids'].update(
                    spec['primitive_id'] for spec in prepared_round_strokes
                )
                page_builder_config['_image_order_isolated_stroke_ids'].update(
                    plan['primitive_id'] for plan in rectangle_order_plans if plan['has_border']
                )
                page_builder_config['_image_order_isolated_stroke_ids'].update(
                    plan['primitive_id'] for plan in triangle_order_plans if plan.get('outline')
                )
                page_builder_config['_image_order_isolated_stroke_ids'].update(
                    stroke['primitive_id'] for plan in triangle_order_plans for stroke in plan['later_strokes']
                )
                page_builder_config['_image_order_isolated_stroke_ids'].update(
                    stroke['primitive_id'] for plan in compound_order_plans for stroke in plan['later_strokes']
                )
                try:
                    from .pdfcadcore.model3d_intent import analyze_model3d_intent

                    page_intent = analyze_model3d_intent(page_data.text_items or [], host_supports_3d=True)
                    page_builder_config["model3d_intent_feasible"] = bool(page_intent.feasible)
                except (ImportError, RuntimeError, TypeError, ValueError, AttributeError):
                    page_builder_config["model3d_intent_feasible"] = False
                _progress(_page_progress(i, 0.72), f"Building geometry for page {page_num}...")
                yield {"phase": "geometry", "page": page_num}
                t_phase = time.perf_counter()
                def _geom_progress(frac, _i=i, _pn=page_num):
                    frac = max(0.0, min(1.0, float(frac)))
                    return _progress(
                        _page_progress(_i, 0.72 + (0.10 * frac)),
                        f"Building geometry for page {_pn}... ({int(frac * 100)}%)",
                    )
                try:
                    page_stats = build_page(
                        page_data,
                        page_col,
                        page_builder_config,
                        progress_callback=_geom_progress,
                    )
                except ImportCancelledError:
                    cancelled_page = page_num
                    _discard_page_collection(page_col)
                    break
                if tile_layers:
                    from .bl_tiling_patterns import build_patterns
                    tile_meshes, issues = build_patterns(
                        page, page_data, tile_layers, page_col, page_builder_config,
                        import_cfg.user_scale, import_cfg.flip_y,
                    )
                    page_stats["meshes"] += tile_meshes
                    page_stats["geometry_delivery_issues"].extend(issues)
                if prepared_round_strokes and not page_stats.get('model3d_solids'):
                    from .bl_round_strokes import apply_round_strokes

                    def _round_progress(frac, phase, _i=i, _pn=page_num):
                        frac = max(0.0, min(1.0, float(frac)))
                        # Geometry has reached this page fraction already;
                        # the label carries round-stage progress until text.
                        return _progress(_page_progress(_i, 0.82),
                                         f"{phase} for page {_pn}... ({int(frac * 100)}%)")
                    try:
                        records = apply_round_strokes(
                            prepared_round_strokes, page_col, page_builder_config, source_path=filepath,
                            progress_callback=_round_progress,
                        )
                    except ImportCancelledError:
                        cancelled_page = page_num
                        _discard_page_collection(page_col)
                        break
                    total_stats.setdefault('source_round_stroke_footprints', []).extend(records)
                    page_stats['curves'] = int(page_stats.get('curves', 0)) + len(records)
                if not page_stats.get('model3d_solids'):
                    from .fill_paint_order import apply_fill_depths

                    fill_orders = apply_fill_depths(
                        page_col, page_builder_config.get('_source_fill_objects', ()),
                    )
                    total_stats.setdefault('opaque_fill_depth_order', []).extend(fill_orders)
                    from .compound_paint_order import apply_compound_fills

                    total_stats.setdefault('compound_fill_paint_order', []).extend(
                        apply_compound_fills(compound_order_plans, page_col, page_builder_config))
                    from .triangle_paint_order import apply_terminal_triangles

                    total_stats.setdefault('terminal_triangle_paint_order', []).extend(
                        apply_terminal_triangles(triangle_order_plans, page_col, page_builder_config))
                else:
                    total_stats.setdefault('opaque_fill_depth_order', []).append({
                        'page': page_num, 'status': 'unqualified',
                        'reason': 'model_geometry_is_extruded',
                    })
                    total_stats.setdefault('terminal_triangle_paint_order', []).extend(
                        {'page': page_num, 'primitive_id': plan['primitive_id'],
                         'source_draw_order': plan['source_draw_order'],
                         'status': 'unqualified', 'reason': 'model_geometry_is_extruded'}
                          for plan in triangle_order_plans)
                    total_stats.setdefault('compound_fill_paint_order', []).extend(
                        {'page': page_num, 'source_draw_order': plan['source_draw_order'],
                         'status': 'unqualified', 'reason': 'model_geometry_is_extruded'}
                        for plan in compound_order_plans)
                    total_stats.setdefault('opaque_rectangle_paint_order', []).extend(
                        {'page': page_num, 'primitive_id': plan['primitive_id'],
                         'source_draw_order': plan['source_proof']['source_draw_order'],
                         'status': 'unqualified', 'reason': 'model_geometry_is_extruded'}
                        for plan in rectangle_order_plans
                    )
                    rectangle_order_plans = []
                _add_phase_ms("geometry_ms", t_phase)

            # 9h. Build text objects
            text_count = 0
            if import_cfg.import_text and import_cfg.text_mode != "none":
                _progress(_page_progress(i, 0.82), f"Building text for page {page_num}...")
                yield {"phase": "text", "page": page_num}
                t_phase = time.perf_counter()
                def _text_progress(frac, _i=i, _pn=page_num):
                    frac = max(0.0, min(1.0, float(frac)))
                    return _progress(
                        _page_progress(_i, 0.82 + (0.09 * frac)),
                        f"Building text for page {_pn}... ({int(frac * 100)}%)",
                    )
                try:
                    page_raster_renderer = _PageDisplayListRenderer(page)
                    from .source_text_outlines import page_record_provider

                    source_outline_provider = page_record_provider(
                        page, page_data.text_items, page_number=page_num,
                        width_mm=page_data.width, height_mm=page_data.height,
                        flip_y=import_cfg.flip_y, pdf_sha256=source_sha256, collection=page_col,
                    )
                    # The outline provider keeps the original items; only the
                    # builder sees installed-face copies (each keeps its original).
                    build_text_items = _with_installed_fonts(
                        doc, page, page_data.text_items, page_num,
                        import_cfg.text_mode, total_stats,
                    )
                    text_count = build_all_text(
                        build_text_items,
                        page_col,
                        page_num,
                        visual_style=page_visual_style,
                        z_offset_m=text_z_offset_m,
                        strict_text_fidelity=import_cfg.strict_text_fidelity,
                        text_mode=import_cfg.text_mode,
                        progress_callback=_text_progress,
                        provenance_opts=import_cfg,
                        source_outline_callback=source_outline_provider,
                        terminal_raster_callback=(
                        lambda text_item, collection, callback_page_number, item_id,
                        _page=page, _cfg=import_cfg, _dir=image_dir, _z=text_z_offset_m,
                        _renderer=page_raster_renderer:
                        _render_text_item_raster(
                            _page,
                            text_item,
                            collection,
                            page_num=callback_page_number,
                            item_id=item_id,
                            import_cfg=_cfg,
                            image_dir=_dir,
                            z_offset_m=_z,
                            image_cache=image_cache,
                            renderer=_renderer,
                            style_identity=(
                                visual_style,
                                "base-color-alpha",
                                "hashed",
                            ),
                        )
                        ),
                    )
                except ImportCancelledError:
                    cancelled_page = page_num
                    _discard_page_collection(page_col)
                    break
                _add_phase_ms("text_ms", t_phase)
                _clip_text_page_guarded(
                    page_col, import_cfg, total_stats, page_number=page_num,
                    width_mm=page_data.width, height_mm=page_data.height,
                )
                # Sub-stages of text_ms, accumulated across pages, reported under
                # performance.helpers_ms so nothing sums them as phases.
                for helper_name, helper_ms in text_stage_timings().items():
                    helper_timings_ms[helper_name] = float(
                        helper_timings_ms.get(helper_name, 0.0) or 0.0
                    ) + float(helper_ms)

            # 9i. Build image/raster planes
            image_count = 0
            native_image_placements = []
            raster_page_delivered = False
            delivery_records = getattr(import_cfg, "_text_delivery_records", ())
            excluded_text_bboxes = _delivered_text_bboxes(
                page_data.text_items,
                delivery_records,
                page_num,
            )
            if not import_cfg.ignore_images:
                _progress(_page_progress(i, 0.92), f"Building images for page {page_num}...")
                yield {"phase": "images", "page": page_num}
                if not _progress(_page_progress(i, 0.92), f"Building images for page {page_num}..."):
                    cancelled_page = page_num
                    _discard_page_collection(page_col)
                    break
                t_phase = time.perf_counter()
                placements = []
                embedded_image_failed = False
                page_raster_decision = None
                page_raster_decision_inputs = dict(
                    page_num=page_num,
                    requested_style=visual_style,
                    page_style=page_visual_style,
                    # Source colors without the white page aid: a blank page
                    # raster is the only paper under them, so it stays.
                    paper_for_source_colors=(
                        visual_style == "source"
                        and not bool(config.get("white_page_background", True))
                    ),
                    delivered_text_bboxes=len(excluded_text_bboxes),
                )
                if import_mode == "raster":
                    rendered = _page_raster_for_delivered_text(
                        page,
                        page_num,
                        import_cfg,
                        image_dir,
                        excluded_text_bboxes=excluded_text_bboxes,
                        plan=page_raster_plan,
                    )
                    if rendered:
                        page_raster_decision = _page_raster_decision(
                            rendered, trigger="raster_page", **page_raster_decision_inputs)
                    else:
                        _record_raster_delivery_failure(
                            total_stats["raster_delivery_failures"],
                            page_num=page_num,
                            stage="render",
                            reason="raster_render_failed",
                        )
                        _progress(
                            _page_progress(i, 0.94),
                            f"Raster delivery failed on page {page_num}; see import report.",
                        )
                else:
                    try:
                        if early_image_error is not None:
                            raise early_image_error
                        placements = (
                            early_image_placements
                            if early_image_placements is not None
                            else _extract_image_placements(doc, page, page_num, import_cfg, image_dir)
                        )
                    except EmbeddedImageDeliveryError as error:
                        # The pictures are left out and listed; the sheet's lines
                        # and text stay and later sheets are still imported.
                        _record_raster_delivery_failure(
                            total_stats["raster_delivery_failures"], page_num=page_num,
                            stage="embedded_image", reason=str(error),
                        )
                        placements = []
                        embedded_image_failed = True
                    if (
                        not embedded_image_failed
                        # A successful pattern mesh is real vector content even
                        # after its template has been removed from primitives.
                        and not tile_meshes
                        and import_cfg.raster_fallback
                        and not placements
                        and (not page_data.primitives or _looks_like_page_frame_only(page_data))
                    ):
                        rendered = _page_raster_for_delivered_text(
                            page,
                            page_num,
                            import_cfg,
                            image_dir,
                            excluded_text_bboxes=excluded_text_bboxes,
                            plan=page_raster_plan,
                        )
                        if rendered:
                            page_raster_decision = _page_raster_decision(
                                rendered, trigger="sparse_vector_shell",
                                **page_raster_decision_inputs)
                        if page_raster_decision is None or page_raster_decision["plane"] == "kept":
                            _progress(
                                _page_progress(i, 0.93),
                                f"Auto-mode: sparse vector shell on page {page_num} — raster fallback",
                            )
                        if not rendered:
                            _record_raster_delivery_failure(
                                total_stats["raster_delivery_failures"],
                                page_num=page_num,
                                stage="render",
                                reason="raster_render_failed",
                            )
                            _progress(
                                _page_progress(i, 0.94),
                                f"Raster delivery failed on page {page_num}; see import report.",
                            )

                if page_raster_decision is not None:
                    _record_page_raster_decision(total_stats, page_raster_decision)
                    if page_raster_decision["plane"] == "kept":
                        placements.append(rendered)
                        if not page_raster_decision["objects_readable_on_raster"]:
                            # Ink that the plan could not foresee (a text item
                            # failed after the page was styled). Not hidden:
                            # the report carries the same record.
                            _progress(
                                _page_progress(i, 0.93),
                                f"Page {page_num} keeps a page raster under preview-colored "
                                "text; see page_raster_decisions in the import report.",
                            )
                    else:
                        # Everything visible was delivered as text or vectors.
                        _progress(
                            _page_progress(i, 0.93),
                            f"Auto-mode: page {page_num} has no ink left under its "
                            "delivered text — no page raster",
                        )

                for placement in placements:
                    image_obj = _create_image_plane(
                        placement,
                        page_col,
                        z_offset_m=image_z_offset_m,
                        image_cache=image_cache,
                        style_identity=(
                            visual_style,
                            "base-color-alpha",
                            "hashed",
                        ),
                    )
                    if image_obj is not None:
                        native_image_placements.append((image_obj, placement))
                        image_count += 1
                        source_image_count = int(
                            placement.get("source_image_count", 1) or 1
                        )
                        source_inline_count = int(
                            placement.get(
                                "source_inline_image_count",
                                1 if placement.get("source_kind") == "inline" else 0,
                            )
                            or 0
                        )
                        total_stats["image_source_instances"] += source_image_count
                        if placement.get("soft_mask_alignment"):
                            total_stats.setdefault("image_soft_mask_alignments", []).append({
                                "page": page_num, "xref": placement.get("xref"),
                                **placement["soft_mask_alignment"],
                            })
                        total_stats["inline_image_source_instances"] += source_inline_count
                        if (
                            placement.get("composition")
                            == "images_only_transparent_composite"
                        ):
                            total_stats["image_composites"] += 1
                        if isinstance(placement, dict) and placement.get("xref") == -1:
                            raster_page_delivered = True
                    elif isinstance(placement, dict) and int(placement.get("xref", 0) or 0) == -1:
                        _record_raster_delivery_failure(
                            total_stats["raster_delivery_failures"],
                            page_num=page_num,
                            stage="plane",
                            reason="raster_plane_creation_failed",
                        )
                        _progress(
                            _page_progress(i, 0.94),
                            f"Raster delivery failed on page {page_num}; see import report.",
                        )
                _add_phase_ms("images_ms", t_phase)
            if raster_page_delivered:
                raster_pages_imported += 1
                total_stats["raster_pages_imported"] = raster_pages_imported

            from .late_paint import position_final_page_crops

            if rectangle_order_plans:
                from .opaque_rectangle_order import apply_rectangle_order

                t_rectangle_order = time.perf_counter()
                mask_orders = apply_rectangle_order(
                    rectangle_order_plans, page_col, page_builder_config,
                    getattr(import_cfg, '_text_delivery_records', ()),
                )
                from .compound_paint_order import verify_required_later_masks

                verify_required_later_masks(page_builder_config, mask_orders)
                total_stats.setdefault('opaque_rectangle_paint_order', []).extend(mask_orders)
                _add_phase_ms('native_rectangle_order_ms', t_rectangle_order)
            if image_order_plans:
                from .image_paint_order import apply_opaque_image_order

                t_image_order = time.perf_counter()
                image_orders = apply_opaque_image_order(
                    image_order_plans, page_col, native_image_placements, page_builder_config,
                )
                total_stats.setdefault('opaque_image_paint_order', []).extend(image_orders)
                _add_phase_ms('native_image_order_ms', t_image_order)
            t_final_crops = time.perf_counter()
            position_final_page_crops(page_col)
            _add_phase_ms('final_crop_position_ms', t_final_crops)
            if import_mode != "raster":
                from .late_paint import apply_final_rectangles

                t_final_rectangles = time.perf_counter()
                late_paints = apply_final_rectangles(page, page_data, page_col, page_builder_config)
                total_stats.setdefault("final_transparent_annotations", []).extend(late_paints)
                _add_phase_ms('final_transparent_rectangle_ms', t_final_rectangles)

            if prepared_capsules:
                from .bl_source_capsules import apply_capsules
                from .nontext_composite import pixel_count

                if not image_dir:
                    image_dir = tempfile.mkdtemp(prefix='bc_bl_pdf_images_')
                    image_dir_owned = True
                t_capsule_display = time.perf_counter()
                capsule_records = apply_capsules(
                    page, prepared_capsules, page_col, page_builder_config,
                    source_path=filepath, image_dir=image_dir,
                    create_image_plane=_create_image_plane, image_cache=image_cache, fitz=fitz,
                )
                total_stats.setdefault('source_capsule_footprints', []).extend(capsule_records)
                page_stats['curves'] = int(page_stats.get('curves', 0)) + len(capsule_records)
                image_count += len(capsule_records)
                total_stats['nontext_composite_pixels'] = int(total_stats.get('nontext_composite_pixels', 0)) + sum(
                    pixel_count(spec['recipe']) for spec in prepared_capsules
                )
                _add_phase_ms('capsule_geometry_and_pixels_ms', t_capsule_display)

            if page_visual_style == "source" and native_image_placements:
                from .masked_image_display import add_masked_image_displays

                display_warnings = []
                records = add_masked_image_displays(
                    page, native_image_placements, page_col, image_dir, fitz,
                    _create_image_plane, image_cache, source_sha256,
                    warnings=display_warnings,
                )
                total_stats.setdefault("verified_opaque_image_displays", []).extend(records)
                if display_warnings:
                    total_stats.setdefault("verified_image_display_warnings", []).extend(
                        display_warnings
                    )

            from .page_background import add_page_background

            t_background = time.perf_counter()
            page_background = add_page_background(
                page_col, page_data.width, page_data.height,
                enabled=bool(config.get('white_page_background', True)), style=visual_style,
            )
            if page_background is not None:
                total_stats.setdefault('display_aids', []).append(page_background)
            _add_phase_ms('page_background_ms', t_background)

            # 9j. Multi-page stacking: shift this page's collection downward
            page_height_m = page_data.height * _MM_TO_M
            _page_stack_offset_m = _page_stack_offset(
                _page_stack_cursor_m,
                _stacked_page_height_m,
                page_height_m,
                _page_arrangement,
            )
            _page_moved_m = 0.0
            if len(requested_page_indices) > 1 and _page_stack_offset_m != 0.0:
                _stack_page_objects(page_col.all_objects, _page_stack_offset_m)
                _page_moved_m = _page_stack_offset_m
            # The sheet the opening view frames: this page where it now lies.
            _record_page_rect(page_col, page_data.width, page_data.height, _page_moved_m)
            final_text_warnings = []
            final_text_failures = _reverify_text_delivery_after_stack(
                getattr(import_cfg, "_text_delivery_records", ()),
                page_number=page_num,
                stack_offset_m=_page_stack_offset_m,
                provenance_opts=import_cfg,
                warnings=final_text_warnings,
            )
            total_stats["text_final_state_failures"].extend(final_text_failures)
            if final_text_warnings:
                total_stats.setdefault("text_final_state_warnings", []).extend(final_text_warnings)
            # Only the failed items were removed; the sheet and its other items stay.
            text_count = max(0, int(text_count) - len(final_text_failures))
            # Advance the cursor past this page (page_data.height is in mm)
            _page_stack_cursor_m = _page_stack_offset_m - _page_stack_step(
                page_height_m,
                _page_arrangement,
                _page_gap_ratio,
            )
            _stacked_page_height_m = page_height_m

            # 9k. Accumulate stats
            total_stats["pages_imported"] += 1
            total_stats["primitives"] += len(page_data.primitives) + tile_meshes
            total_stats["text_items"] += text_count
            total_stats["curves"] += page_stats.get("curves", 0)
            total_stats["meshes"] += page_stats.get("meshes", 0)
            total_stats["circles"] += page_stats.get("circles", 0)
            total_stats["arcs"] += page_stats.get("arcs", 0)
            total_stats["images"] += image_count
            total_stats["skipped_fill_only"] += page_stats.get("skipped_fill_only", 0)
            total_stats["model3d_solids"] += page_stats.get("model3d_solids", 0)
            total_stats["geometry_delivery_issues"].extend(
                list(page_stats.get("geometry_delivery_issues") or [])
            )
            # A raster-delivered page built no vector fills, so it has none to report.
            if import_mode != "raster":
                _record_clip_fill_issues(
                    total_stats,
                    page_num,
                    page_clip_fill_issues,
                    page_stats.get("clip_fill_build_drops"),
                )
            _record_glyph_code_issues(total_stats, page_num, page_glyph_code_issues)
            if page_svg_declines:
                total_stats.setdefault("optional_svg_checks_declined", []).extend(
                    {"page": page_num, **row} for row in page_svg_declines
                )
            if sheet_workspace is not None:
                scene_name = sheet_workspace.complete_page(page_col, page_num)
                total_stats.setdefault("sheet_scenes", {})[str(page_num)] = scene_name
            completed_pages.append(page_num)
            checkpoint = ResumeSnapshot(_current_resume_state())
            last_completed_resume = checkpoint.packed
            _write_resume_checkpoint_guarded(checkpoint_path, checkpoint, total_stats)
            del checkpoint
            _progress(
                _page_progress(i, 1.0),
                f"Finished page {page_num}/{len(page_indices)} "
                f"({total_stats['primitives']} primitives, {total_stats['text_items']} text)",
            )
            yield {"phase": "page_complete", "page": page_num}
            # Check before the page iterator extracts another potentially large
            # page. Completed-page checkpoints are already durable at this point.
            if not _progress(_page_progress(i, 1.0), f"Finished page {page_num}"):
                unfinished = [number for number in requested_page_numbers if number not in completed_pages]
                if unfinished:
                    cancelled_page = unfinished[0]
                    break

        if stream_cancelled and cancelled_page is None:
            unfinished = [page for page in requested_page_numbers if page not in completed_pages]
            cancelled_page = unfinished[0] if unfinished else -1

        if cancelled_page is not None:
            total_stats["cancelled"] = True
            # The active page was discarded, but its source counts and paint
            # telemetry may already be in total_stats. Resume only verified
            # completed-page evidence; otherwise its text spans are counted a
            # second time and an exact resumed delivery falsely fails its gate.
            resume_state = ResumeSnapshot.restore(last_completed_resume)
            resume_state["aggregate_stats"]["cancelled"] = True
            total_stats["resume"] = resume_state
            total_stats["resume_checkpoint_path"] = checkpoint_path
            _write_resume_checkpoint_guarded(checkpoint_path, resume_state, total_stats)

        phase_timings_ms["pages_import_ms"] = (time.perf_counter() - t_pages_phase) * 1000.0
        t_phase = time.perf_counter()
        doc.close()

        elapsed = time.perf_counter() - t_start
        unfinished_pages = [page for page in requested_page_numbers if page not in completed_pages]
        if total_stats["cancelled"]:
            _progress(
                min(0.99, 0.10 + 0.75 * (len(completed_pages) / total_page_count)),
                "Import cancelled safely; completed pages kept and resume checkpoint written.",
            )
        elif unfinished_pages:
            _progress(
                min(0.99, 0.10 + 0.75 * (len(completed_pages) / total_page_count)),
                "Import stopped early; completed sheets kept.",
            )
        else:
            _progress(1.0, "Import complete.")
            try:
                Path(checkpoint_path).unlink(missing_ok=True)
            except OSError:
                pass
        try:
            from .pdfcadcore.model3d_intent import analyze_model3d_intent

            model3d_intent = analyze_model3d_intent(
                (row["text"] for row in total_stats["parts_bootstrap_text_items"]),
                host_supports_3d=True,
            ).to_dict()
        except (ImportError, RuntimeError, TypeError, ValueError, AttributeError):
            model3d_intent = {
                "feasible": False,
                "plates": [],
                "members": [],
                "skipped_reason": "3D intent analysis unavailable",
            }
        model3d_mode = str(getattr(import_cfg, "model3d_mode", "off") or "off").strip().lower()
        model3d_enabled = model3d_mode != "off"
        model3d_solids = int(total_stats.get("model3d_solids", 0) or 0)
        model3d_payload = {
            "supported": True,
            "enabled": model3d_enabled,
            "mode": model3d_mode if model3d_mode in {"off", "auto", "extrude"} else "off",
            "depth_mm": round(float(getattr(import_cfg, "model3d_depth_mm", 3.175) or 3.175), 4),
            "solids_created": model3d_solids,
        }
        if not model3d_enabled:
            model3d_payload["skipped_reason"] = "option_off"
        elif model3d_mode == "auto" and not bool(model3d_intent.get("feasible")):
            model3d_payload["skipped_reason"] = model3d_intent.get("skipped_reason") or "no_3d_intent_evidence"
        elif model3d_solids == 0:
            model3d_payload["skipped_reason"] = "no_extrudable_closed_regions"
        total_stats["model_3d_intent"] = model3d_intent
        total_stats["model_3d"] = model3d_payload

        try:
            bpy.context.view_layer.update()
        except Exception:
            pass

        focus_collection = sheet_workspace.expose_first_page() if sheet_workspace is not None else root_col

        # Merge extended stats into return dict
        total_stats["pages"] = len(requested_page_indices)
        total_stats["pages_requested"] = len(requested_page_numbers)
        total_stats["collections"] = collections_created
        # Source Accurate uses lightweight flat textures for ordinary images
        # and opaque raster planes. Alpha/composite shaders keep their existing
        # material route; optional preview palettes retain their prior handoff.
        item_raster_patches = _delivered_item_raster_count(import_cfg)
        total_stats["text_raster_patches_delivered"] = int(item_raster_patches)
        try:
            total_stats["focused"] = (
                1
                if (
                    auto_focus_view
                    and not bool(getattr(getattr(bpy, "app", None), "background", False))
                    and _focus_view_on_import(
                        focus_collection,
                        keep_selected=keep_selection_after_focus,
                        prefer_material_preview=(
                            (visual_style != "source" and (
                                raster_pages_imported > 0 or item_raster_patches > 0
                            ))
                            or bool(total_stats.get("final_transparent_annotations"))
                            or bool(total_stats.get("nontext_composite_pixels"))
                        ),
                        source_texture_view=visual_style == "source",
                    )
                )
                else 0
            )
        except Exception:
            total_stats["focused"] = 0
        if sheet_workspace is not None and auto_focus_view:
            sheet_workspace.open_first_scene()
        phase_timings_ms["finalize_ms"] = (time.perf_counter() - t_phase) * 1000.0
        phase_timings_ms["total_ms"] = elapsed * 1000.0
        total_stats["elapsed"] = elapsed
        total_stats["performance_phases"] = phase_timings_ms
        if helper_timings_ms:
            total_stats["helper_timings_ms"] = dict(helper_timings_ms)
        if image_dir_owned and image_dir and os.path.isdir(image_dir):
            try:
                shutil.rmtree(image_dir)
                image_dir_owned = False
            except OSError as exc:
                total_stats["temp_cleanup_error"] = (
                    f"{type(exc).__name__}: {exc}"
                )
        delivery_summary = _text_delivery_from_provenance(import_cfg)["summary"]
        total_stats["text_delivery_source_items"] = int(delivery_summary["source_items"])
        total_stats["text_delivery_delivered_items"] = int(delivery_summary["delivered_items"])
        total_stats["text_delivery_fallback_items"] = int(delivery_summary["fallback_items"])
        total_stats["text_delivery_failed_items"] = int(delivery_summary["failed_items"])
        total_stats["text_delivery_failed_item_ids"] = list(delivery_summary["failed_item_ids"])
        from .installed_font_route import installed_font_report

        installed_fonts = installed_font_report(
            total_stats, getattr(import_cfg, "_text_delivery_records", ())
        )
        total_stats["installed_font_delivered_items"] = int(
            (installed_fonts or {}).get("items_delivered_with_installed_font", 0)
        )
        total_stats["clip_fill_warning"] = _clip_fill_warning_line(
            total_stats.get("clip_fill_delivery")
        )
        from .bl_round_strokes import round_stroke_warning

        total_stats["round_stroke_warning"] = round_stroke_warning(
            total_stats.get("source_round_stroke_footprints", ())
        )
        total_stats["text_glyph_code_warning"] = summarize_glyph_code_block(_glyph_code_delivery(total_stats))
        from .pdf_paint_proof import declined_svg_warning

        total_stats["optional_svg_warning"] = declined_svg_warning(
            total_stats.get("optional_svg_checks_declined", ())
        )
        from .masked_image_display import masked_image_display_warning

        total_stats["masked_image_display_warning"] = masked_image_display_warning(
            total_stats.get("verified_image_display_warnings", ())
        )
        try:
            report_path = write_import_report(
                filepath,
                config,
                total_stats,
                import_mode=(import_cfg.import_mode or "auto").strip().lower(),
                raster_pages=raster_pages_imported,
                provenance_opts=import_cfg,
            )
            total_stats["import_report_path"] = report_path
        except (OSError, RuntimeError, TypeError, ValueError, ImportError) as exc:
            total_stats["import_report_error"] = str(exc)
            total_stats.setdefault("package_identity", safe_runtime_package_identity())
        terminal_failures = _terminal_import_failures(config, total_stats, import_cfg)
        if terminal_failures:
            raise IncompleteImportError(terminal_failures, total_stats)
        return total_stats

    finally:
        if sheet_workspace is not None:
            sheet_workspace.expose_first_page()
        audit_mode.deactivate(audit_token)
        image_cache.release()
        if doc is not None and not bool(getattr(doc, "is_closed", False)):
            try:
                doc.close()
            except Exception:
                pass
        if image_dir_owned and image_dir and os.path.isdir(image_dir):
            try:
                shutil.rmtree(image_dir)
            except OSError:
                pass
        if wm is not None:
            try:
                wm.progress_end()
            except Exception:
                pass
