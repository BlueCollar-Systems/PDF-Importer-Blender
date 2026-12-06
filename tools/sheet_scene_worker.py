"""Background Blender stages used by import_sheet_scenes.py."""
import json
import math
import sys
from pathlib import Path

import addon_utils
import bpy


def enable_addon(directory):
    if directory:
        folder = Path(directory)
        if folder.name != "pdf_vector_importer" or not (folder / "__init__.py").is_file():
            raise ValueError("--addon-dir must identify an extracted pdf_vector_importer folder.")
        sys.path.insert(0, str(folder.parent))
    addon = addon_utils.enable("pdf_vector_importer", default_set=False, persistent=False)
    if not addon or (directory and Path(addon.__file__).resolve().parent != Path(directory)):
        raise RuntimeError("Enable the PDF Vector Importer in this Blender installation or supply --addon-dir.")


def plan(job):
    from pdf_vector_importer import bl_import_engine
    from pdf_vector_importer.build_identity import runtime_package_identity
    from pdf_vector_importer.dependency_manager import get_lib_dir
    from pdf_vector_importer.pdfcadcore.fitz_loader import safe_open

    with safe_open(job["source"], prefer_lib_dir=str(get_lib_dir())) as pdf:
        pages = [index + 1 for index in bl_import_engine._parse_pages(job["selection"], len(pdf))]
    if not pages:
        raise ValueError("Select at least one PDF page.")
    identity = runtime_package_identity()
    return {"pages": pages, "package_sha256": identity["package_sha256"],
            "blender_version": bpy.app.version_string, "blender_build": bpy.app.build_hash.decode()}


def paper_camera(scene, collection, page):
    x0, y0, x1, y1 = collection["pdf_page_rect_m"]
    width, height = x1 - x0, y1 - y0
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)) or min(width, height) <= 0:
        raise ValueError(f"Missing paper dimensions on sheet {page}.")
    camera = bpy.data.cameras.new(f"Page view {page}")
    obj = bpy.data.objects.new(camera.name, camera)
    scene.collection.objects.link(obj)
    scene.camera = obj
    camera.type = "ORTHO"
    camera.sensor_fit = "VERTICAL"
    camera.ortho_scale = height * 1.04
    obj.location = ((x0 + x1) / 2, (y0 + y1) / 2, max(2.0, height * 2))
    camera.clip_end = max(100.0, obj.location.z * 2)
    scene.render.resolution_x = max(4, round(2048 * width / max(width, height)))
    scene.render.resolution_y = max(4, round(2048 * height / max(width, height)))
    scene.render.resolution_percentage = 100


def save_project(path, scene_names):
    for screen in bpy.data.screens:
        for area in screen.areas:
            for space in area.spaces:
                if space.type == "VIEW_3D" and space.region_3d:
                    space.use_local_camera = False
                    space.region_3d.view_perspective = "CAMERA"
    # Keep the working document open so the saved copy can be inspected as a
    # library. Blender does not allow opening the current file as its own library.
    if bpy.ops.wm.save_as_mainfile(filepath=str(path), copy=True, compress=True) != {"FINISHED"}:
        raise RuntimeError(f"Could not save {path}")
    with bpy.data.libraries.load(str(path)) as (saved, _):
        if set(saved.scenes) != set(scene_names):
            raise RuntimeError(f"Saved scene list differs from the requested sheets in {path}.")


def import_sheet(job, directory):
    from pdf_vector_importer.bl_import_engine import IncompleteImportError, import_pdf

    page = job["page"]
    report_path = directory / "import-report.json"
    config = {"pages": str(page), "mode": "auto", "text_mode": job["text_mode"], "import_text": True,
              "visual_style": "source", "white_page_background": True, "import_report_path": str(report_path)}
    try:
        import_pdf(job["source"], config, context=bpy.context)
    except IncompleteImportError:
        # The native operator also retains delivered geometry after item failures.
        # Preserve the sheet and its original report so it can be reviewed.
        pass
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if (report["input"]["sha256"] != job["source_sha256"] or
            report["extra"]["package_identity"]["package_sha256"] != job["package_sha256"] or
            bpy.app.version_string != job["blender_version"] or bpy.app.build_hash.decode() != job["blender_build"]):
        raise RuntimeError("The PDF, Blender or importer changed during the run.")
    status = report["extra"]["result_status"]
    text_delivery = report["extra"]["text_delivery"]["summary"]
    if status == "success" and text_delivery.get("failed_items"):
        status = "incomplete"
    scene = bpy.context.scene
    scene.name = f"Sheet {page:03}"
    collection = bpy.data.collections.get(f"PDF_Page_{page}")
    if collection is None:
        raise RuntimeError(f"No native collection for sheet {page}. See {report_path}")
    scene["pdf_source_page"] = page
    scene["pdf_source_sha256"] = job["source_sha256"]
    scene["pdf_requested_text_mode"] = job["text_mode"]
    scene["pdf_import_result"] = status
    paper_camera(scene, collection, page)
    if bpy.ops.file.pack_all() != {"FINISHED"}:
        raise RuntimeError(f"Could not pack sheet {page}'s external resources.")
    model = directory / "sheet.blend"
    save_project(model, [scene.name])
    return {"page": page, "scene": scene.name, "model": str(model), "report": str(report_path),
            "status": status, "text_delivery": text_delivery}


PAPER_SETTINGS = {"unit_settings": ("system", "scale_length", "length_unit", "system_rotation"),
                  "display_settings": ("display_device",),
                  "view_settings": ("view_transform", "look", "exposure", "gamma")}


def select_saved(job, directory):
    """Append only selected data when the verified manifest includes its presentation."""
    rows = job["pages"]
    selective = all("presentation" in row for row in rows)
    if selective:
        names = [f"PDF_Page_{row['page']}" for row in rows]
        worlds = sorted({row["presentation"]["world_name"] for row in rows
                         if row["presentation"]["world_name"]})
        with bpy.data.libraries.load(job["model"], link=False) as (source, target):
            if not set(names) <= set(source.collections) or not set(worlds) <= set(source.worlds):
                raise ValueError(f"Source collections or worlds differ from the manifest for {job['model']}.")
            # Blender replaces entries in these lists with the appended IDs.
            # Preserve the source names used to bind each original world.
            target.collections = list(names)
            target.worlds = list(worlds)
        native_worlds = dict(zip(worlds, target.worlds, strict=True))
        if any(world is None for world in native_worlds.values()):
            raise ValueError(f"Could not load a source world from {job['model']}.")
        collections = target.collections
    else:
        if bpy.ops.wm.open_mainfile(filepath=job["model"], use_scripts=False) != {"FINISHED"}:
            raise RuntimeError(f"Could not open {job['model']}.")
        collections = [bpy.data.collections.get(f"PDF_Page_{row['page']}") for row in rows]
    originals = list(bpy.data.scenes)
    selected = []
    for row, collection in zip(rows, collections, strict=True):
        page = row["page"]
        if collection is None or len(collection.all_objects) != row["objects"]:
            raise ValueError(f"Missing saved sheet {page} or changed object count.")
        if collection.library or any(obj.library or (obj.data and obj.data.library) for obj in collection.all_objects):
            raise ValueError(f"Sheet {page} contains externally linked objects.")
        scene = bpy.data.scenes.new(f"Selected PDF page {page}")
        if selective:
            ref = row["presentation"]
            saved_rect = collection["pdf_page_rect_m"]
            if len(ref["collection_rect"]) != 4 or not all(
                    math.isclose(a, b, rel_tol=0, abs_tol=1e-8)
                    for a, b in zip(ref["collection_rect"], saved_rect, strict=True)):
                raise ValueError(f"Paper rectangle differs from the verified source on sheet {page}.")
            scene.world = native_worlds[ref["world_name"]] if ref["world_name"] else None
            settings = ref["settings"]
        else:
            owners = [item for item in originals if collection in list(item.collection.children_recursive)]
            if len(owners) != 1 or owners[0].get("pdf_source_sha256", job["source_sha256"]) != job["source_sha256"]:
                raise ValueError(f"Missing, ambiguous or mismatched source scene for sheet {page}.")
            owner = owners[0]
            scene.world = owner.world
            settings = {sec: {key: getattr(getattr(owner, sec), key) for key in fields}
                        for sec, fields in PAPER_SETTINGS.items()}
            for key in ("pdf_requested_text_mode", "pdf_import_result"):
                if key in owner:
                    scene[key] = owner[key]
        for section, fields in PAPER_SETTINGS.items():
            for field in fields:
                setattr(getattr(scene, section), field, settings[section][field])
        scene.collection.children.link(collection)
        scene["pdf_source_page"] = page
        scene["pdf_source_sha256"] = job["source_sha256"]
        scene["pdf_source_model_sha256"] = job["digest"]
        paper_camera(scene, collection, page)
        selected.append((page, scene))
    bpy.context.window.scene = selected[0][1]
    for original in originals:
        bpy.data.scenes.remove(original)
    names = []
    for page, scene in selected:
        scene.name = f"Sheet {page:03}"
        names.append(scene.name)
    bpy.data.orphans_purge(do_recursive=True)
    if bpy.data.libraries:
        # An append may leave its source Library registered even when every
        # retained data-block is local. Keep actual linked dependencies visible.
        linked = [block for block in bpy.data.user_map() if block.library]
        if linked:
            raise ValueError(f"External Blender libraries still supply {linked[0].name} for the selected sheets.")
        bpy.data.batch_remove(tuple(bpy.data.libraries))
    if bpy.ops.file.pack_all() != {"FINISHED"}:
        raise RuntimeError("Could not pack the selected sheets' resources.")
    model = directory / "selected.blend"
    save_project(model, names)
    return {"model": str(model), "scenes": names}


def assemble(job, directory):
    first, *remaining = job["inputs"]
    # Retain the first sheet's workspace, source-colour viewport and active
    # camera. Appending Scene datablocks alone does not copy Screen settings.
    if bpy.ops.wm.open_mainfile(filepath=first["model"]) != {"FINISHED"}:
        raise RuntimeError(f"Could not open {first['model']}.")
    names = list(first["scenes"])
    if {s.name for s in bpy.data.scenes} != set(names):
        raise RuntimeError(f"Unexpected scenes in {first['model']}.")
    for item in remaining:
        with bpy.data.libraries.load(item["model"], link=False) as (source, target):
            if set(item["scenes"]) != set(source.scenes):
                raise RuntimeError(f"Unexpected scenes in {item['model']}.")
            target.scenes = list(item["scenes"])
        for name, scene in zip(item["scenes"], target.scenes, strict=True):
            if scene is None or scene.library or scene.name != name:
                raise RuntimeError(f"Could not append an editable local scene for {name}.")
            names.append(name)
    model = directory / "sheets.blend"
    save_project(model, names)
    return {"model": str(model), "scenes": names}


def main():
    request = Path(sys.argv[sys.argv.index("--") + 1])
    job = json.loads(request.read_text(encoding="utf-8"))
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if job["phase"] == "select":
        result = select_saved(job, request.parent)
    elif job["phase"] == "assemble":
        result = assemble(job, request.parent)
    else:
        enable_addon(job["addon_dir"])
        result = plan(job) if job["phase"] == "plan" else import_sheet(job, request.parent)
    (request.parent / "result.json").write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    main()
