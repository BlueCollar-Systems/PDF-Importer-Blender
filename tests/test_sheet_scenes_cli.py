"""Exercise resumable sheet selection, truthful failures and staged publication."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


SPEC = importlib.util.spec_from_file_location(
    "sheet_scenes_cli", Path(__file__).resolve().parents[1] / "tools/import_sheet_scenes.py"
)
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)


@pytest.fixture
def project(tmp_path, monkeypatch):
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(b"synthetic source")
    options = SimpleNamespace(pdf=pdf, output=tmp_path / "drawing.blend", pages="1,3", text_mode="text",
                              addon_dir=None, saved_sheets=None, blender="blender")
    calls, incomplete = [], set()

    def worker(_blender, directory, job):
        calls.append(job)
        if job["phase"] == "plan":
            return {"pages": [1, 3], "package_sha256": "pinned", "blender_version": "test", "blender_build": "test"}
        if job["phase"] == "sheet":
            page = job["page"]
            assert job["text_mode"] == "text" and job["source"] == str(pdf)
            model, report = directory / "sheet.blend", directory / "import-report.json"
            model.write_bytes(str(page).encode())
            report.write_text("{}")
            return {"page": page, "model": str(model), "report": str(report), "scene": f"Sheet {page:03}",
                    "status": "incomplete" if page in incomplete else "success"}
        model = directory / "sheets.blend"
        scenes = [name for entry in job["inputs"] for name in entry["scenes"]]
        model.write_bytes(" ".join(scenes).encode())
        return {"model": str(model), "scenes": scenes}

    monkeypatch.setattr(cli, "blender_job", worker)
    return options, calls, incomplete


def test_partial_sheet_survives_retry_and_only_the_incomplete_sheet_runs_again(project):
    options, calls, incomplete = project
    incomplete.add(1)
    with pytest.raises(RuntimeError, match="Unfinished sheets"):
        cli.run(options)
    assert not options.output.exists()
    work = options.output.with_suffix(".sheets")
    partial = cli.read_json(work / "page-0001.json")
    assert Path(partial["model"]).exists() and Path(partial["report"]).exists()
    combined_partial, = work.glob("partial-*/drawing.partial.blend")
    assert combined_partial.read_bytes() == b"Sheet 001 Sheet 003"
    incomplete.clear()
    cli.run(options)
    assert [j["page"] for j in calls if j["phase"] == "sheet"] == [1, 3, 1]
    assert options.output.read_bytes() == b"Sheet 001 Sheet 003"
    assert Path(partial["model"]).is_file()
    assert combined_partial.is_file()
    with pytest.raises(FileExistsError):
        cli.run(options)


def test_changed_source_or_edited_completed_sheet_is_left_intact(project):
    options, _, incomplete = project
    incomplete.add(1)
    with pytest.raises(RuntimeError):
        cli.run(options)
    options.pdf.write_bytes(b"modified")
    with pytest.raises(ValueError, match="different source"):
        cli.run(options)
    options.pdf.write_bytes(b"synthetic source")
    marker = cli.read_json(options.output.with_suffix(".sheets") / "page-0003.json")
    edited = Path(marker["model"])
    edited.write_bytes(b"my edit")
    with pytest.raises(ValueError, match="changed"):
        cli.run(options)
    assert edited.read_bytes() == b"my edit"


def test_crashed_sheet_still_delivers_other_scenes_and_leaves_final_name_available(project, monkeypatch):
    options, _, _ = project
    original_job = cli.blender_job

    def crash_one(blender, directory, job):
        if job.get("page") == 1:
            raise RuntimeError("native process exited")
        return original_job(blender, directory, job)

    monkeypatch.setattr(cli, "blender_job", crash_one)
    with pytest.raises(RuntimeError, match=r"Unfinished sheets \[1\]"):
        cli.run(options)
    work = options.output.with_suffix(".sheets")
    partial, = work.glob("partial-*/drawing.partial.blend")
    assert partial.read_bytes() == b"Sheet 003"
    assert not options.output.exists()
    assert not (work / "page-0001.json").exists()


def test_large_assembly_limits_input_count_and_carries_all_scene_names(project, tmp_path):
    _, calls, _ = project
    rows = [{"model": str(tmp_path / f"p{n}.blend"), "scene": f"Sheet {n:03}"} for n in range(1, 74)]
    result = cli.assemble("blender", tmp_path, rows)
    assert all(len(call["inputs"]) <= cli.MERGE_WIDTH for call in calls)
    assert result.read_text() == " ".join(row["scene"] for row in rows)


def test_swapped_sheet_receipt_cannot_substitute_another_original_page(project):
    options, _, incomplete = project
    incomplete.add(1)
    with pytest.raises(RuntimeError):
        cli.run(options)
    work = options.output.with_suffix(".sheets")
    (work / "page-0001.json").write_bytes((work / "page-0003.json").read_bytes())
    with pytest.raises(ValueError, match="different sheet"):
        cli.run(options)


def test_saved_manifest_groups_known_models_and_rejects_changed_bytes(project, monkeypatch):
    options, _, _ = project
    root = options.pdf.parent
    model = root / "source.blend"
    model.write_bytes(b"native input")
    digest = cli.file_hash(model)
    options.saved_sheets = root / "sources.json"
    options.pages, options.text_mode = "all", None
    entries = [{"page": n, "model": model.name, "model_sha256": digest, "objects": 12,
                "source_collection": f"PDF_Page_{n}"} for n in (3, 1)]
    entries[0]["presentation"] = {"collection_rect": [0, 0, 2, 3], "world_name": None, "settings": {}}
    manifest = {"source_sha256": cli.file_hash(options.pdf), "pages": entries}
    cli.write_json(options.saved_sheets, manifest)
    calls = []

    def worker(_, directory, job):
        calls.append(job)
        scenes = ([f"Sheet {row['page']:03}" for row in job["pages"]] if job["phase"] == "select"
                  else job["inputs"][0]["scenes"])
        saved = directory / "result.blend"
        saved.write_text(",".join(scenes))
        return {"model": str(saved), "scenes": scenes}

    monkeypatch.setattr(cli, "blender_job", worker)
    model.write_bytes(b"changed input")
    with pytest.raises(ValueError, match="Source model changed"):
        cli.run(options)
    model.write_bytes(b"native input")
    options.text_mode = "raster"
    with pytest.raises(ValueError, match="representations"):
        cli.run(options)
    options.text_mode = None
    cli.run(options)
    assert [job["phase"] for job in calls] == ["select", "assemble"]
    assert calls[0]["pages"][0]["presentation"] == entries[0]["presentation"]
    assert options.output.read_text() == "Sheet 003,Sheet 001"
    assert model.read_bytes() == b"native input"


def test_saved_manifest_rejects_wrong_pdf_page_or_collection(project):
    options, _, _ = project
    manifest = options.pdf.with_suffix(".json")
    model = options.pdf.with_suffix(".blend")
    model.write_bytes(b"native")
    digest = cli.file_hash(options.pdf)
    row = {"page": 2, "model": str(model), "model_sha256": cli.file_hash(model),
           "objects": 9, "source_collection": "PDF_Page_2"}
    cli.write_json(manifest, {"source_sha256": digest, "pages": [row, row]})
    with pytest.raises(ValueError, match="different PDF"):
        cli.saved_inputs(manifest, "0" * 64)
    with pytest.raises(ValueError, match="duplicate"):
        cli.saved_inputs(manifest, digest)
    cli.write_json(manifest, {"source_sha256": digest, "pages": [dict(row, source_collection="PDF_Page_1")]})
    with pytest.raises(ValueError, match="collection"):
        cli.saved_inputs(manifest, digest)


def test_appended_world_is_still_bound_after_blender_converts_name_lists_to_ids(tmp_path, monkeypatch):
    bpy = MagicMock()
    monkeypatch.setitem(sys.modules, "bpy", bpy)
    monkeypatch.setitem(sys.modules, "addon_utils", MagicMock())
    spec = importlib.util.spec_from_file_location("sheet_scene_worker", cli.WORKER)
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)

    world, page = object(), MagicMock()
    page.library, page.all_objects = None, []
    page.__getitem__.return_value = [0, 0, 2, 3]
    remote = SimpleNamespace(collections=["PDF_Page_2"], worlds=["World"])
    target = SimpleNamespace()
    library = bpy.data.libraries.load.return_value
    library.__enter__.return_value = remote, target

    def replace_requested_names(*_args):
        # Blender mutates the same lists the caller assigned to the library.
        target.collections[:] = [page]
        target.worlds[:] = [world]

    library.__exit__.side_effect = replace_requested_names
    bpy.data.libraries.__bool__.return_value = False
    bpy.ops.file.pack_all.return_value = {"FINISHED"}
    monkeypatch.setattr(worker, "paper_camera", lambda *_args: None)
    monkeypatch.setattr(worker, "save_project", lambda *_args: None)
    settings = {section: dict.fromkeys(fields) for section, fields in worker.PAPER_SETTINGS.items()}
    job = {"model": "saved.blend", "digest": "model", "source_sha256": "pdf", "pages": [
        {"page": 2, "objects": 0, "presentation": {
            "collection_rect": [0, 0, 2, 3], "world_name": "World", "settings": settings,
        }},
    ]}
    assert worker.select_saved(job, tmp_path)["scenes"] == ["Sheet 002"]
    assert bpy.data.scenes.new.return_value.world is world
