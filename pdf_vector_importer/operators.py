# -*- coding: utf-8 -*-
# operators.py — Main import operator
# Copyright (c) 2024-2026 BlueCollar Systems — BUILT. NOT BOUGHT.
# License: MIT
"""
Blender import operator for PDF vector drawings.
Uses ImportHelper mixin for the file browser integration.

BCS-ARCH-001 Rule 5 sweep: every quality-tier dial (detect_arcs,
make_faces, map_dashes, ignore_fill_only_shapes) has been removed from
the operator's user-facing properties. Internal defaults from
pdfcadcore.ImportConfig apply universally — modes differ by strategy
on input type, never by quality tier.
"""
from __future__ import annotations

import json
import os

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

# Shelved 2026-07-06: closed-region shape extrusion deferred; code retained.
SHAPE_EXTRUSION_UI_ENABLED = False
_IMPORT_ACTIVE = False
_IMPORT_CANCEL_REQUESTED = False
_ACTIVE_IMPORT_OPERATOR = None


def _begin_import_session():
    global _IMPORT_ACTIVE, _IMPORT_CANCEL_REQUESTED
    _IMPORT_ACTIVE = True
    _IMPORT_CANCEL_REQUESTED = False


def _request_cancel():
    global _IMPORT_CANCEL_REQUESTED
    if _IMPORT_ACTIVE:
        _IMPORT_CANCEL_REQUESTED = True


def _cancel_requested() -> bool:
    return bool(_IMPORT_ACTIVE and _IMPORT_CANCEL_REQUESTED)


def _end_import_session():
    global _IMPORT_ACTIVE, _IMPORT_CANCEL_REQUESTED, _ACTIVE_IMPORT_OPERATOR
    _IMPORT_ACTIVE = False
    _IMPORT_CANCEL_REQUESTED = False
    _ACTIVE_IMPORT_OPERATOR = None


def _interactive_modal_available(context):
    return (not bool(getattr(getattr(bpy, "app", None), "background", False))
            and getattr(context, "window", None) is not None)


# ── Mode enum items (BCS-ARCH-001) ───────────────────────────────────
_MODE_ITEMS = [
    ("auto",   "Auto",   "Analyze and pick Vector/Raster/Hybrid automatically"),
    ("vector", "Vector", "Extract all vector geometry faithfully"),
    ("raster", "Raster", "Place as high-DPI image (scanned PDFs)"),
    ("hybrid", "Hybrid", "Vectors where clean, raster where lossy"),
]

# Text rendering is orthogonal to mode. A separate ``import_text``
# boolean toggles whether text is imported at all.
_TEXT_MODE_ITEMS = [
    ("text",     "Text",     "Flat editable Blender FONT text using the exact PDF font program"),
    ("3d_text",  "3D Text",  "Extruded editable Blender FONT text using the exact PDF font program"),
    ("glyphs",   "Glyphs",   "Convert exact-font text to non-editable CURVE glyph outlines"),
    ("geometry", "Geometry", "Convert exact-font text to non-editable MESH geometry"),
    ("raster",   "Raster",   "Render each source text item as an aligned raster patch"),
    # Kept (last) so presets, scripts and the shared six-mode contract still
    # work; Blender has no label object, so it gives the same flat text as Text.
    (
        "labels",
        "Labels (Blender makes flat Text)",
        "Blender has no label object: labels come in as flat editable text, the same as Text",
    ),
]

_VISUAL_STYLE_ITEMS = [
    ("source", "Source Accurate", "Preserve source PDF colors"),
    ("blueprint", "Blueprint Preview", "Crisp cyan linework for readability"),
    ("high_contrast", "High Contrast", "Bright linework and dark knockouts for dark viewports"),
]

_PAGE_ARRANGEMENT_ITEMS = [
    ("spread", "Spread (20% gap)", "Stack pages with a 20% gap"),
    ("compact", "Compact gap", "Stack pages with a small gap you set (Compact gap below)"),
    ("touch", "Touching pages", "Stack pages edge-to-edge without a gap"),
    ("overlay", "Overlay pages", "Place all pages at the same origin"),
]

_MODEL3D_ITEMS = [
    ("off", "Off", "Keep the imported PDF flat"),
    (
        "auto",
        "Auto (if drawing has 3D evidence)",
        "Extrude filled closed regions only when text evidence makes a 3D result honest",
    ),
    (
        "extrude",
        "Extrude closed shapes",
        "Explicitly extrude eligible closed PDF regions while skipping page-background fills",
    ),
]


def _addon_prefs(context):
    addon = context.preferences.addons.get("pdf_vector_importer")
    if addon is None:
        return None
    return addon.preferences


def _supplied_pdf_path(operator) -> str:
    """The PDF handed to the operator before invoke (drag and drop or a script).

    Remembered values from the last run do not count: Blender restores them as
    "ghost" properties, which is_property_set() reports as not set, so File >
    Import still opens the file browser.
    """
    try:
        if not operator.properties.is_property_set("filepath"):
            return ""
    except Exception:
        return ""
    path = str(getattr(operator, "filepath", "") or "")
    if path.lower().endswith(".pdf") and os.path.isfile(path):
        return path
    return ""


def _invoke_options_popup(operator, context):
    """Show the import options for an already chosen PDF, then import on OK.

    ImportHelper.invoke_popup (Blender 4.2+) is not used because it reads a
    ``files`` property, which this single-file operator does not have.
    """
    wm = context.window_manager
    try:
        return wm.invoke_props_dialog(
            operator,
            title=os.path.basename(operator.filepath),
            confirm_text=operator.bl_label,
        )
    except TypeError:
        # Older Blender: no title / confirm_text keywords.
        return wm.invoke_props_dialog(operator)


def _poll_pdf_drop(context) -> bool:
    area = getattr(context, "area", None)
    return area is not None and area.type in {"VIEW_3D", "OUTLINER"}


_MODIFIED_INSTALL_WARNING = (
    "Mixed add-on files detected (often caused by a Windows DLL lock during upgrade). "
    "To fix cleanly: disable PDF Vector Importer in Preferences, close all Blender windows, "
    "reopen Blender, reinstall the release ZIP (Install from Disk), then re-enable the add-on."
)


def _package_identity_from_result(stats: dict) -> dict:
    if not isinstance(stats, dict):
        return {}
    identity = stats.get("package_identity")
    if isinstance(identity, dict):
        return identity
    report_path = str(stats.get("import_report_path") or "").strip()
    if report_path and os.path.isfile(report_path):
        try:
            with open(report_path, "r", encoding="utf-8") as fh:
                report = json.load(fh)
            extra = report.get("extra") if isinstance(report, dict) else None
            if isinstance(extra, dict) and isinstance(extra.get("package_identity"), dict):
                return extra["package_identity"]
        except (OSError, ValueError, TypeError):
            pass
    return {}


def _modified_install_warning(stats: dict) -> str:
    identity = _package_identity_from_result(stats)
    if str(identity.get("status") or "").strip().lower() == "modified_install":
        return _MODIFIED_INSTALL_WARNING
    return ""


class IMPORT_OT_pdf_vector_cancel(bpy.types.Operator):
    """Request cooperative cancellation at the next object heartbeat."""

    bl_idname = "import_scene.pdf_vector_cancel"
    bl_label = "Cancel Active PDF Import"
    bl_description = "Stop the active PDF import safely and keep completed pages resumable"

    @classmethod
    def poll(cls, _context):
        return bool(_IMPORT_ACTIVE)

    def execute(self, _context):
        _request_cancel()
        self.report({"WARNING"}, "PDF import cancellation requested")
        return {"FINISHED"}


class IMPORT_OT_pdf_vector(bpy.types.Operator, ImportHelper):
    """Import PDF vector drawings as native Blender geometry."""

    bl_idname = "import_scene.pdf_vector"
    bl_label = "Import PDF Vector"
    bl_description = "Import PDF vector drawings as Blender curves and meshes"
    bl_options = {"REGISTER", "UNDO", "PRESET"}

    filename_ext = ".pdf"
    filter_glob: StringProperty(default="*.pdf", options={"HIDDEN"})  # type: ignore[assignment]

    @classmethod
    def poll(cls, _context):
        return not _IMPORT_ACTIVE

    # ── Properties ───────────────────────────────────────────────────
    show_advanced: BoolProperty(  # type: ignore[assignment]
        name="Advanced Options",
        description="Show the import strategy override (Vector / Raster / Hybrid) and the height offsets",
        default=False,
        options={"SKIP_SAVE"},
    )

    mode: EnumProperty(  # type: ignore[assignment]
        name="Import Strategy",
        description=(
            "Override Auto with a fixed strategy for all pages (Presets, scripts, or Advanced). "
            "Every strategy targets maximum fidelity (BCS-ARCH-001)."
        ),
        items=_MODE_ITEMS,
        default="auto",
    )

    pages: StringProperty(  # type: ignore[assignment]
        name="Pages",
        description="Pages to import: 'all', '1', '1,3-5', or '2-4'",
        default="all",
    )

    resume_interrupted: BoolProperty(  # type: ignore[assignment]
        name="Resume Interrupted Import",
        description=(
            "Reuse the source-bound checkpoint and existing root collection, "
            "then build only unfinished pages"
        ),
        default=False,
        options={"SKIP_SAVE"},
    )

    import_text: BoolProperty(  # type: ignore[assignment]
        name="Import Text",
        description="Import text from the PDF (orthogonal to Mode)",
        default=True,
    )

    text_mode: EnumProperty(  # type: ignore[assignment]
        name="Text Mode",
        description="How imported text is represented in the scene",
        items=_TEXT_MODE_ITEMS,
        default="3d_text",
    )

    group_by_color: BoolProperty(  # type: ignore[assignment]
        name="Group by Color",
        description="Organize geometry into sub-collections by stroke color",
        default=True,
    )

    visual_style: EnumProperty(  # type: ignore[assignment]
        name="Visual Style",
        description="Display style for imported vectors/text",
        items=_VISUAL_STYLE_ITEMS,
        default="source",
    )

    white_page_background: BoolProperty(  # type: ignore[assignment]
        name="White page background",
        description="Source Accurate only: add a separately hideable white display background behind the drawing",
        default=True,
    )

    line_z_offset_mm: FloatProperty(  # type: ignore[assignment]
        name="Line Z Offset (mm)",
        description="Small Z offset applied to vector curves to reduce z-fighting",
        default=0.10,
        min=-5.0,
        max=5.0,
    )

    text_z_offset_mm: FloatProperty(  # type: ignore[assignment]
        name="Text Z Offset (mm)",
        description="Raise text slightly above linework for readability",
        default=0.35,
        min=-5.0,
        max=5.0,
    )

    image_z_offset_mm: FloatProperty(  # type: ignore[assignment]
        name="Image Z Offset (mm)",
        description="Lower raster images slightly below vectors and text",
        default=-0.2,
        min=-5.0,
        max=5.0,
    )

    auto_focus_view: BoolProperty(  # type: ignore[assignment]
        name="Auto Focus Imported Drawing",
        description="Frame and focus the viewport on imported geometry",
        default=True,
        options={"SKIP_SAVE"},
    )

    keep_selection_after_focus: BoolProperty(  # type: ignore[assignment]
        name="Keep Selection After Focus",
        description="Keep imported objects selected after viewport framing",
        default=False,
        options={"SKIP_SAVE"},
    )

    auto_hide_default_cube: BoolProperty(  # type: ignore[assignment]
        name="Auto Hide Default Cube",
        description="Hide Blender's default startup cube if present so imported drawings are not occluded",
        default=True,
    )

    page_arrangement: EnumProperty(  # type: ignore[assignment]
        name="Page Layout",
        description="How multi-page imports are arranged in the scene",
        items=_PAGE_ARRANGEMENT_ITEMS,
        default="spread",
    )

    page_gap_ratio: FloatProperty(  # type: ignore[assignment]
        name="Compact gap (share of sheet height)",
        description="Gap between sheets for the Compact gap layout (0.05 = 5% of the sheet height)",
        default=0.05,
        min=0.0,
        max=1.0,
    )

    model3d_mode: EnumProperty(  # type: ignore[assignment]
        name="3D Model",
        description="Optional 3D model generation from closed PDF geometry",
        items=_MODEL3D_ITEMS,
        default="off",
    )

    model3d_depth_mm: FloatProperty(  # type: ignore[assignment]
        name="3D Depth (mm)",
        description="Extrusion depth for generated 3D solids",
        default=3.175,
        min=0.01,
        max=100000.0,
    )

    def invoke(self, context, event):
        dropped_pdf = _supplied_pdf_path(self)
        prefs = _addon_prefs(context)
        if prefs is not None:
            try:
                self.visual_style = prefs.default_visual_style
            except Exception:
                pass
            # Keep focus on by default each import run unless user turns it off now.
            self.auto_focus_view = True
            self.keep_selection_after_focus = False

            remember = bool(getattr(prefs, "remember_last_directory", True))
            last_dir = str(getattr(prefs, "last_import_dir", "") or "")
            if not dropped_pdf and remember and last_dir and os.path.isdir(last_dir):
                # ImportHelper uses filepath as initial browser path.
                self.filepath = os.path.join(last_dir, "")

        if dropped_pdf:
            # A PDF dropped on the window (Blender 4.1+) or passed in by a script:
            # skip the file browser and show the options for that file.
            return _invoke_options_popup(self, context)

        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        global _ACTIVE_IMPORT_OPERATOR
        from . import bl_import_engine

        if _IMPORT_ACTIVE:
            self.report({"WARNING"}, "A PDF import is already active; cancel it before starting another.")
            return {"CANCELLED"}

        # Build config dict from operator properties.
        # BCS-ARCH-001 Rule 5: detect_arcs / make_faces / map_dashes /
        # ignore_fill_only_shapes are no longer user-adjustable. Their
        # consolidated defaults come from pdfcadcore.ImportConfig.
        # Respect explicit mode overrides from saved Operator Presets and
        # scripted bpy.ops calls even when show_advanced (SKIP_SAVE) is False.
        effective_mode = str(self.mode or "").strip() or "auto"
        config = {
            "mode": effective_mode,
            "pages": self.pages,
            "resume": self.resume_interrupted,
            "import_text": self.import_text,
            "text_mode": self.text_mode,
            "group_by_color": self.group_by_color,
            "visual_style": self.visual_style,
            "white_page_background": self.white_page_background,
            "line_z_offset_mm": self.line_z_offset_mm,
            "text_z_offset_mm": self.text_z_offset_mm,
            "image_z_offset_mm": self.image_z_offset_mm,
            "auto_focus_view": self.auto_focus_view,
            "keep_selection_after_focus": self.keep_selection_after_focus,
            "auto_hide_default_cube": self.auto_hide_default_cube,
            "page_arrangement": self.page_arrangement,
            "page_gap_ratio": self.page_gap_ratio,
            "model3d_mode": self.model3d_mode if SHAPE_EXTRUSION_UI_ENABLED else "off",
            "model3d_depth_mm": self.model3d_depth_mm if SHAPE_EXTRUSION_UI_ENABLED else 3.175,
        }

        def _set_status(text: str | None):
            try:
                ws = getattr(context, "workspace", None)
                if ws is not None and hasattr(ws, "status_text_set"):
                    ws.status_text_set(text)
            except Exception:
                pass

        def _on_progress(pct: float, message: str):
            try:
                pct_i = int(max(0, min(100, round(float(pct) * 100.0))))
            except Exception:
                pct_i = 0
            tip = " - Esc to cancel" if getattr(self, "_modal_import", False) else ""
            _set_status(f"PDF Import {pct_i}% - {message}{tip}")
            if not getattr(self, "_modal_import", False):
                try:
                    bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
                except Exception:
                    pass
            return not _cancel_requested()

        self._modal_import = _interactive_modal_available(context)
        self._steps = None
        self._timer = None
        self._set_status = _set_status
        _begin_import_session()
        _ACTIVE_IMPORT_OPERATOR = self
        try:
            _set_status("PDF Import 0% - Starting import... Press Esc to cancel.")
            if self._modal_import:
                self._steps = bl_import_engine.iter_import_pdf(
                    self.filepath, config=config, progress_callback=_on_progress,
                    context=context, cancel_callback=_cancel_requested,
                )
                self._timer = context.window_manager.event_timer_add(0.02, window=context.window)
                context.window_manager.modal_handler_add(self)
                return {"RUNNING_MODAL"}
            stats = bl_import_engine.import_pdf(
                self.filepath,
                config=config,
                progress_callback=_on_progress,
                context=context,
                cancel_callback=_cancel_requested,
            )
        except Exception as exc:
            return self._import_raised(context, exc)

        self._release_import(context)
        return self._report_result(context, stats)

    def modal(self, context, event):
        if event.type == "ESC":
            _request_cancel()
            self._set_status("PDF cancellation requested; finishing the active safe boundary...")
            return {"RUNNING_MODAL"}
        if event.type != "TIMER" or getattr(event, "timer", self._timer) != self._timer:
            return {"PASS_THROUGH"}
        try:
            next(self._steps)
        except StopIteration as completed:
            self._release_import(context)
            return self._report_result(context, completed.value)
        except Exception as exc:
            return self._import_raised(context, exc)
        return {"RUNNING_MODAL"}

    def cancel(self, context):
        """Host-forced modal cancellation must still drain verified rollback."""
        _request_cancel()
        try:
            if self._steps is not None:
                while True:
                    try:
                        next(self._steps)
                    except StopIteration:
                        break
        except Exception as exc:
            self.report({"ERROR"}, f"PDF cancellation cleanup failed: {exc}")
        finally:
            self._release_import(context)

    def _release_import(self, context):
        try:
            if self._timer is not None:
                try:
                    context.window_manager.event_timer_remove(self._timer)
                except (AttributeError, ReferenceError, RuntimeError, TypeError):
                    pass  # A closing host window may have released its timer.
                self._timer = None
            if self._steps is not None:
                self._steps.close()
        finally:
            self._steps = None
            self._set_status(None)
            _end_import_session()

    def _import_raised(self, context, exc):
        """One answer for an import that ended by raising, in the dialog or a script.

        The modal (Esc-cancellable) run and the blocking run must say the same
        thing, so both send what the import raised through here.
        """
        from . import bl_import_engine

        if isinstance(exc, bl_import_engine.IncompleteImportError):
            # Every sheet was built; some items need a look. The delivered
            # sheets stay in the scene as one undo step.
            from .import_outcome import plain_outcome_lines

            self._release_import(context)
            self._report_pdf_repair(exc.stats)
            for line in plain_outcome_lines(exc.stats):
                self.report({"WARNING"}, line)
            modified_install_warning = _modified_install_warning(exc.stats)
            if modified_install_warning:
                self.report({"WARNING"}, modified_install_warning)
            self._remember_last_directory(context)
            return {"FINISHED"}
        if isinstance(exc, bl_import_engine.NothingToResumeError):
            # Resume after a finished import: nothing failed and nothing changed,
            # so say so as a notice, not as "PDF import failed".
            self._release_import(context)
            self.report({"WARNING"}, str(exc))
            return {"CANCELLED"}
        return self._import_failed(context, exc)

    def _import_failed(self, context, exc):
        from .pdfcadcore.fitz_loader import PdfOpenError

        self._release_import(context)
        if isinstance(exc, PdfOpenError):
            self.report({"ERROR"}, str(exc))
        else:
            self.report({"ERROR"}, f"PDF import failed: {exc}")
        return {"CANCELLED"}

    def _report_pdf_repair(self, stats):
        """A damaged PDF MuPDF had to repair: imported, but parts may be missing."""
        warning = str((stats or {}).get("pdf_repair_warning") or "").strip()
        if warning:
            self.report({"WARNING"}, warning)

    def _report_result(self, context, stats):

        if bool(stats.get("cancelled")):
            resume = dict(stats.get("resume") or {})
            self.report(
                {"WARNING"},
                "PDF import cancelled safely. Completed pages remain in the scene; "
                f"enable Resume Interrupted Import to continue pages "
                f"{resume.get('resume_pages') or '<none>'}. Checkpoint: "
                f"{stats.get('resume_checkpoint_path') or '<unavailable>'}",
            )
            return {"CANCELLED"}

        report_error = str(stats.get("import_report_error") or "").strip()
        if report_error:
            self.report(
                {"ERROR"},
                "PDF objects were created, but the mandatory import report failed: "
                f"{report_error}. Do not trust this import until reporting succeeds.",
            )
        temp_cleanup_error = str(stats.get("temp_cleanup_error") or "").strip()
        if temp_cleanup_error:
            self.report(
                {"ERROR"},
                "PDF delivery completed, but owned temporary files could not be "
                f"cleaned: {temp_cleanup_error}. Review the import report.",
            )

        prims = stats.get("primitives", 0)
        texts = stats.get("text_items", 0)
        images = stats.get("images", 0)
        pages = stats.get("pages_imported", 0)
        skipped_fill = stats.get("skipped_fill_only", 0)
        hidden_cube = stats.get("hidden_startup_cube", 0)
        report_path = str(stats.get("import_report_path") or "").strip()
        summary_msg = (
            f"Imported {prims} primitives, {texts} text items, {images} images from {pages} page(s); "
            f"skipped {skipped_fill} fill-only shapes; hid {hidden_cube} default cube(s)"
        )
        if report_path:
            summary_msg += f"; report: {report_path}"
        self.report({"INFO"}, summary_msg)
        self._report_pdf_repair(stats)
        modified_install_warning = _modified_install_warning(stats)
        if modified_install_warning:
            self.report({"WARNING"}, modified_install_warning)
        failed_text = int(stats.get("text_delivery_failed_items", 0) or 0)
        fallback_text = int(stats.get("text_delivery_fallback_items", 0) or 0)
        round_stroke_warning = str(stats.get("round_stroke_warning") or "").strip()
        if round_stroke_warning:
            self.report({"WARNING"}, round_stroke_warning)
        if failed_text > 0:
            self.report(
                {"ERROR"},
                f"{failed_text} text item(s) were not delivered. "
                f"Do not trust this import until extra.text_delivery is reviewed in {report_path or 'the import report'}.",
            )
        elif fallback_text > 0:
            self.report(
                {"WARNING"},
                f"{fallback_text} text item(s) used a proven item-specific fallback; "
                f"requested/final types and evidence are in {report_path or 'the import report'}.",
            )
        raster_failures = list(stats.get("raster_delivery_failures") or [])
        if raster_failures:
            self.report(
                {"ERROR"},
                f"{len(raster_failures)} raster delivery attempt(s) failed. "
                f"The import is incomplete; review extra.raster_delivery_failures in "
                f"{report_path or 'the import report'}.",
            )
        geometry_issues = list(stats.get("geometry_delivery_issues") or [])
        if geometry_issues:
            geometry_failures = sum(
                1
                for issue in geometry_issues
                if str(issue.get("status") or "").strip().lower()
                not in {"verified", "skipped"}
            )
            severity = {"ERROR"} if geometry_failures else {"WARNING"}
            self.report(
                severity,
                f"{len(geometry_issues)} geometry primitive(s) required a reported "
                f"source-point approximation; {geometry_failures} were not delivered. "
                f"Review extra.geometry_delivery_issues in {report_path or 'the import report'}.",
            )
        # One line per import, and only for fills the sheet visibly lost or had
        # approximated; exactly resolved clip fills are counted in the report only.
        clip_fill_warning = str(stats.get("clip_fill_warning") or "").strip()
        if clip_fill_warning:
            self.report(
                {"WARNING"},
                f"{clip_fill_warning}. Everything else was imported; review "
                f"extra.clip_fill_delivery in {report_path or 'the import report'}.",
            )
        # Text a font delivered as raw glyph codes. A recovered character was
        # matched against an installed reference face rather than read from the
        # file, and an unproven span is still on the sheet as raw codes; the
        # operator is the one who has to know either way.
        glyph_code_warning = str(stats.get("text_glyph_code_warning") or "").strip()
        if glyph_code_warning:
            self.report(
                {"WARNING"},
                f"{glyph_code_warning} Review extra.text_glyph_codes in "
                f"{report_path or 'the import report'}.",
            )
        # Items kept in a lesser form (a letter left untrimmed at the sheet
        # edge, a text item not re-checked after its sheet moved): the sheet is
        # complete, but the user should know which ones to look at.
        from .import_outcome import details_line, step_down_lines

        step_downs = step_down_lines(stats)
        if step_downs:
            details = details_line(stats)
            for line in step_downs + ([details] if details else []):
                self.report({"WARNING"}, line)

        self._remember_last_directory(context)
        return {"FINISHED"}

    def _remember_last_directory(self, context):
        prefs = _addon_prefs(context)
        if prefs is not None and bool(getattr(prefs, "remember_last_directory", True)):
            try:
                last_dir = os.path.dirname(self.filepath)
                if last_dir and os.path.isdir(last_dir):
                    prefs.last_import_dir = last_dir
            except Exception:
                pass

    def draw(self, context):
        layout = self.layout

        intro = layout.column(align=True)
        intro.label(text="Professional import — maximum fidelity.", icon="INFO")
        intro.label(text="Auto picks vector, raster, or hybrid per page.")
        layout.separator()

        # Page selection
        layout.prop(self, "pages")
        layout.prop(self, "resume_interrupted", icon="FILE_REFRESH")
        layout.separator()

        adv = layout.box()
        adv.prop(self, "show_advanced", icon="MODIFIER")
        if self.show_advanced:
            adv.prop(self, "mode")
            col = adv.column(align=True)
            col.prop(self, "line_z_offset_mm")
            col.prop(self, "text_z_offset_mm")
            col.prop(self, "image_z_offset_mm")
        elif str(getattr(self, "mode", "auto") or "auto").strip() != "auto":
            adv.prop(self, "mode")

        # Individual options (BCS-ARCH-001 Rule 5 — Text + Import Text;
        # strategy override is Advanced-only. Other quality dials are baked in.)
        box = layout.box()
        box.label(text="Options", icon="PREFERENCES")
        box.prop(self, "import_text")
        sub = box.row()
        sub.enabled = self.import_text
        sub.prop(self, "text_mode")
        box.prop(self, "group_by_color")

        box = layout.box()
        box.label(text="View & Readability", icon="SHADING_RENDERED")
        box.prop(self, "visual_style")
        paper = box.row()
        paper.enabled = self.visual_style == "source"
        paper.prop(self, "white_page_background")
        box.prop(self, "auto_focus_view")
        box.prop(self, "keep_selection_after_focus")
        box.prop(self, "auto_hide_default_cube")
        box.prop(self, "page_arrangement")
        if self.page_arrangement == "compact":
            box.prop(self, "page_gap_ratio")

        if SHAPE_EXTRUSION_UI_ENABLED:
            box = layout.box()
            box.label(text="3D Model", icon="MESH_CUBE")
            box.prop(self, "model3d_mode")
            row = box.row()
            row.enabled = self.model3d_mode != "off"
            row.prop(self, "model3d_depth_mm")


if hasattr(bpy.types, "FileHandler"):

    class PDFVEC_FH_import(bpy.types.FileHandler):
        """Drag a PDF onto the 3D Viewport or Outliner to import it (Blender 4.1+)."""

        bl_idname = "PDFVEC_FH_import"
        bl_label = "PDF Vector"
        bl_import_operator = "import_scene.pdf_vector"
        bl_file_extensions = ".pdf"

        @classmethod
        def poll_drop(cls, context):
            return _poll_pdf_drop(context)

else:
    # Blender 3.1-4.0 have no drag-and-drop file handlers; File > Import still works.
    PDFVEC_FH_import = None


def menu_func_import(self, context):
    """Append to File > Import menu."""
    self.layout.operator(
        IMPORT_OT_pdf_vector.bl_idname, text="PDF Vector (.pdf)"
    )
    if IMPORT_OT_pdf_vector_cancel.poll(context):
        self.layout.operator(
            IMPORT_OT_pdf_vector_cancel.bl_idname,
            text="Cancel Active PDF Import",
            icon="CANCEL",
        )
