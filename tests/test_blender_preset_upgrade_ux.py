"""Regression tests for Operator Preset/scripted mode, modified_install UI warning, UX polish, and release notes.

Uses fictional drawing D042 only. Runs without Blender via minimal bpy stubs.
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path
import sys
import types

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def operators_env(monkeypatch: pytest.MonkeyPatch):
    fake_bpy = types.ModuleType("bpy")
    fake_bpy.app = types.SimpleNamespace(version=(5, 2, 0), background=True)
    fake_bpy.ops = types.SimpleNamespace(wm=types.SimpleNamespace(redraw_timer=lambda **_k: None))
    fake_bpy.types = types.SimpleNamespace(
        Collection=object,
        Material=object,
        Object=object,
        VectorFont=object,
        Operator=type("Operator", (), {}),
    )
    fake_bpy.data = types.SimpleNamespace()
    fake_bpy.context = types.SimpleNamespace()
    props = types.ModuleType("bpy.props")
    for name in ("BoolProperty", "EnumProperty", "FloatProperty", "StringProperty"):
        setattr(props, name, lambda **kwargs: kwargs)
    io_utils = types.ModuleType("bpy_extras.io_utils")
    io_utils.ImportHelper = type("ImportHelper", (), {})
    bpy_extras = types.ModuleType("bpy_extras")
    bpy_extras.io_utils = io_utils
    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)
    monkeypatch.setitem(sys.modules, "bmesh", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "bpy.props", props)
    monkeypatch.setitem(sys.modules, "bpy_extras", bpy_extras)
    monkeypatch.setitem(sys.modules, "bpy_extras.io_utils", io_utils)
    engine = importlib.import_module("pdf_vector_importer.bl_import_engine")
    previous = sys.modules.pop("pdf_vector_importer.operators", None)
    try:
        yield importlib.import_module("pdf_vector_importer.operators"), engine
    finally:
        sys.modules.pop("pdf_vector_importer.operators", None)
        if previous is not None:
            sys.modules["pdf_vector_importer.operators"] = previous


def _make_operator(operators, tmp_path: Path, *, mode: str = "auto", show_advanced: bool = False):
    op = operators.IMPORT_OT_pdf_vector()
    op.mode = mode
    op.show_advanced = show_advanced
    op.pages = "all"
    op.resume_interrupted = False
    op.import_text = True
    op.text_mode = "3d_text"
    op.group_by_color = True
    op.visual_style = "source"
    op.white_page_background = True
    op.line_z_offset_mm = 0.10
    op.text_z_offset_mm = 0.35
    op.image_z_offset_mm = -0.20
    op.auto_focus_view = True
    op.keep_selection_after_focus = False
    op.auto_hide_default_cube = True
    op.page_arrangement = "spread"
    op.page_gap_ratio = 0.05
    op.model3d_mode = "off"
    op.model3d_depth_mm = 3.175
    op.filepath = str(tmp_path / "D042.pdf")
    reports = []
    op.report = lambda level, message: reports.append((level, message))
    return op, reports


def _context():
    return types.SimpleNamespace(
        preferences=types.SimpleNamespace(addons={}),
        workspace=None,
    )


@pytest.mark.parametrize(
    ("mode", "show_advanced", "expected_mode"),
    [
        ("raster", False, "raster"),
        ("vector", False, "vector"),
        ("hybrid", False, "hybrid"),
        ("auto", False, "auto"),
        ("", False, "auto"),
        ("raster", True, "raster"),
        ("auto", True, "auto"),
    ],
)
def test_operator_respects_explicit_mode_without_show_advanced(
    monkeypatch: pytest.MonkeyPatch,
    operators_env,
    tmp_path: Path,
    mode: str,
    show_advanced: bool,
    expected_mode: str,
) -> None:
    """Saved Operator Presets and scripted bpy.ops calls keep mode even when show_advanced is False."""
    operators, engine = operators_env
    captured = {}

    def fake_import_pdf(filepath, *, config, **_kwargs):
        captured["filepath"] = filepath
        captured["config"] = dict(config)
        return {
            "primitives": 4,
            "text_items": 1,
            "images": 0,
            "pages_imported": 1,
            "import_report_path": str(tmp_path / "D042_import_report.json"),
        }

    monkeypatch.setattr(engine, "import_pdf", fake_import_pdf)
    op, _reports = _make_operator(operators, tmp_path, mode=mode, show_advanced=show_advanced)

    assert op.execute(_context()) == {"FINISHED"}
    assert captured["config"]["mode"] == expected_mode


class _RecordingLayout:
    def __init__(self, events: list, where: str = "top") -> None:
        self.events = events
        self.where = where
        self.enabled = True

    def label(self, *, text: str = "", icon: str = "") -> None:
        self.events.append(("label", self.where, text, icon))

    def prop(self, _owner, name: str, **_kwargs) -> None:
        self.events.append(("prop", self.where, name, ""))

    def separator(self) -> None:
        self.events.append(("separator", self.where, "", ""))

    def box(self) -> "_RecordingLayout":
        box_id = f"box{sum(1 for kind, *_ in self.events if kind == 'box') + 1}"
        self.events.append(("box", box_id, "", ""))
        return _RecordingLayout(self.events, box_id)

    def row(self, **_kwargs) -> "_RecordingLayout":
        return _RecordingLayout(self.events, self.where)

    def column(self, **_kwargs) -> "_RecordingLayout":
        return _RecordingLayout(self.events, self.where)


def test_draw_wraps_intro_tagline_and_exposes_non_auto_preset_mode(operators_env, tmp_path: Path) -> None:
    operators, _engine = operators_env

    # Default (auto, show_advanced=False): mode is hidden inside Advanced, tagline is split concisely.
    op_default, _ = _make_operator(operators, tmp_path, mode="auto", show_advanced=False)
    events_default: list = []
    op_default.layout = _RecordingLayout(events_default)
    op_default.draw(None)

    top_labels = [text for kind, where, text, _icon in events_default if kind == "label" and where == "top"]
    assert len(top_labels) == 2
    assert all(len(line) <= 60 for line in top_labels), f"tagline still too wide: {top_labels!r}"
    assert "Professional import" in top_labels[0]
    assert "mode" not in [name for kind, _w, name, _i in events_default if kind == "prop"]

    # Loaded preset (mode="raster", show_advanced=False): mode is surfaced inside the Advanced box.
    op_preset, _ = _make_operator(operators, tmp_path, mode="raster", show_advanced=False)
    events_preset: list = []
    op_preset.layout = _RecordingLayout(events_preset)
    op_preset.draw(None)

    adv_box = next(where for kind, where, name, _i in events_preset if kind == "prop" and name == "show_advanced")
    assert ("prop", adv_box, "mode", "") in events_preset


def test_clean_import_info_includes_report_path(monkeypatch: pytest.MonkeyPatch, operators_env, tmp_path: Path) -> None:
    operators, engine = operators_env
    report_path = str(tmp_path / "bcs-blender-import-demo" / "D042_import_report.json")
    monkeypatch.setattr(
        engine,
        "import_pdf",
        lambda *_a, **_k: {
            "primitives": 12,
            "text_items": 3,
            "images": 1,
            "pages_imported": 2,
            "skipped_fill_only": 0,
            "hidden_startup_cube": 1,
            "import_report_path": report_path,
        },
    )
    op, reports = _make_operator(operators, tmp_path)
    assert op.execute(_context()) == {"FINISHED"}

    infos = [msg for level, msg in reports if level == {"INFO"}]
    assert len(infos) == 1
    assert f"report: {report_path}" in infos[0]
    assert not [msg for level, msg in reports if level in ({"WARNING"}, {"ERROR"})]


def test_clean_import_info_omits_report_suffix_when_unavailable(
    monkeypatch: pytest.MonkeyPatch, operators_env, tmp_path: Path
) -> None:
    operators, engine = operators_env
    monkeypatch.setattr(
        engine,
        "import_pdf",
        lambda *_a, **_k: {
            "primitives": 5,
            "text_items": 0,
            "images": 0,
            "pages_imported": 1,
        },
    )
    op, reports = _make_operator(operators, tmp_path)
    assert op.execute(_context()) == {"FINISHED"}

    infos = [msg for level, msg in reports if level == {"INFO"}]
    assert len(infos) == 1
    assert "report:" not in infos[0]


def test_modified_install_in_stats_surfaces_cold_reinstall_warning(
    monkeypatch: pytest.MonkeyPatch, operators_env, tmp_path: Path
) -> None:
    operators, engine = operators_env
    monkeypatch.setattr(
        engine,
        "import_pdf",
        lambda *_a, **_k: {
            "primitives": 8,
            "text_items": 2,
            "images": 0,
            "pages_imported": 1,
            "import_report_path": str(tmp_path / "D042_import_report.json"),
            "package_identity": {
                "status": "modified_install",
                "error": "installed package content hash does not match release identity",
            },
        },
    )
    op, reports = _make_operator(operators, tmp_path)
    assert op.execute(_context()) == {"FINISHED"}

    warnings = [msg for level, msg in reports if level == {"WARNING"}]
    assert len(warnings) == 1
    warning_lower = warnings[0].lower()
    assert "mixed add-on files" in warning_lower
    assert "dll lock" in warning_lower
    assert "disable" in warning_lower
    assert "close all blender windows" in warning_lower
    assert "reopen blender" in warning_lower
    assert "reinstall" in warning_lower
    assert "re-enable" in warning_lower


def test_modified_install_fallback_reads_import_report_json(
    monkeypatch: pytest.MonkeyPatch, operators_env, tmp_path: Path
) -> None:
    operators, engine = operators_env
    report_path = tmp_path / "D042_import_report.json"
    report_path.write_text(
        json.dumps({"extra": {"package_identity": {"status": "modified_install", "error": "mismatch"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        engine,
        "import_pdf",
        lambda *_a, **_k: {
            "primitives": 3,
            "pages_imported": 1,
            "import_report_path": str(report_path),
        },
    )
    op, reports = _make_operator(operators, tmp_path)
    assert op.execute(_context()) == {"FINISHED"}

    warnings = [msg for level, msg in reports if level == {"WARNING"}]
    assert len(warnings) == 1
    assert "Mixed add-on files" in warnings[0]


def test_modified_install_also_warns_on_incomplete_import(
    monkeypatch: pytest.MonkeyPatch, operators_env, tmp_path: Path
) -> None:
    operators, engine = operators_env
    stats = {
        "pages_requested": 1,
        "pages_imported": 1,
        "text_delivery_failed_item_ids": ["page:1:text:0"],
        "import_report_path": str(tmp_path / "run" / "D042_import_report.json"),
        "package_identity": {"status": "modified_install", "error": "hash mismatch"},
    }

    def incomplete(*_a, **_k):
        raise engine.IncompleteImportError(["text delivery failed"], stats)

    monkeypatch.setattr(engine, "import_pdf", incomplete)
    op, reports = _make_operator(operators, tmp_path)
    assert op.execute(_context()) == {"FINISHED"}

    warnings = [msg for level, msg in reports if level == {"WARNING"}]
    assert any("Mixed add-on files" in msg for msg in warnings)


@pytest.mark.parametrize("status", ["verified", "computed_unmanifested_tree", "identity_unavailable"])
def test_non_modified_install_emits_no_mixed_files_warning(
    monkeypatch: pytest.MonkeyPatch, operators_env, tmp_path: Path, status: str
) -> None:
    operators, engine = operators_env
    monkeypatch.setattr(
        engine,
        "import_pdf",
        lambda *_a, **_k: {
            "primitives": 4,
            "pages_imported": 1,
            "import_report_path": str(tmp_path / "D042_import_report.json"),
            "package_identity": {"status": status},
        },
    )
    op, reports = _make_operator(operators, tmp_path)
    assert op.execute(_context()) == {"FINISHED"}
    assert not [msg for level, msg in reports if level == {"WARNING"}]


def test_write_import_report_propagates_modified_install_into_stats_and_report(
    monkeypatch: pytest.MonkeyPatch, operators_env, tmp_path: Path
) -> None:
    _operators, engine = operators_env
    from pdf_vector_importer import build_identity

    source = tmp_path / "D042.pdf"
    source.write_bytes(b"%PDF-1.4\n% synthetic fixture\n%%EOF\n")
    report_path = tmp_path / "D042_import_report.json"

    def _boom():
        raise build_identity.BuildIdentityError("installed package content hash does not match release identity")

    monkeypatch.setattr(engine, "runtime_package_identity", _boom)
    monkeypatch.setattr(engine, "_pymupdf_version", lambda: "")
    report_module = importlib.import_module("pdf_vector_importer.pdfcadcore.import_report")
    monkeypatch.setattr(report_module, "_pdf_audit_extras", lambda _path: {})

    stats = {
        "pages_imported": 1,
        "primitives": 2,
        "text_items": 0,
        "collections": 1,
        "elapsed": 0.01,
    }
    engine.write_import_report(
        str(source),
        {"import_text": False},
        stats,
        import_mode="vector",
        output_path=str(report_path),
    )

    assert stats["package_identity"]["status"] == "modified_install"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["extra"]["package_identity"]["status"] == "modified_install"
    assert "package_identity" in report["extra"]["housekeeping_warnings"]
    assert report["result"]["warnings"] >= 1


def test_auto_release_uses_release_notes_file_with_fallback() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "auto-release.yml").read_text(encoding="utf-8")
    publisher = workflow.split("  publish:\n", 1)[1]
    assert 'NOTES_FILE="docs/release-notes/v${VERSION}.md"' in publisher
    assert 'NOTES_ARGS=(--notes-file "$NOTES_FILE")' in publisher
    assert "NOTES_ARGS=(--generate-notes)" in publisher
    assert (
        'gh release create "$TAG" --verify-tag --target "$RELEASE_TARGET" '
        '--title "$TITLE" "${NOTES_ARGS[@]}" --draft'
    ) in publisher
