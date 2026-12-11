"""Import a dimensioned, vector-only enclosure template through the installed operator."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

import addon_utils
import bpy

output = Path(os.environ["CI_OUT"])
source = output / "side-panel-template.pdf"
addon = addon_utils.enable("pdf_vector_importer", default_set=True)
installed = Path(os.environ["BLENDER_USER_SCRIPTS"]) / "addons" / "pdf_vector_importer"
assert addon and Path(addon.__file__).resolve().parent == installed.resolve()
result = bpy.ops.import_scene.pdf_vector("EXEC_DEFAULT", filepath=str(source), text_mode="text")
assert result == {"FINISHED"}, result
report = next(Path(tempfile.gettempdir()).glob("bcs-blender-import-*/side-panel-template_import_report.json"))
report = json.loads(report.read_text(encoding="utf-8"))
assert report["input"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
assert report["input"]["pages"] == 1
stats = report["result"]
print("Drilling template delivery", stats)
assert stats["warnings"] == 0 and stats["images"] == 0, stats

def inventory():
    objects = list(bpy.data.collections["PDF_Page_1"].all_objects)
    labels = [o.data.body for o in objects if o.type == "FONT"]
    combined = "".join("".join(labels).split())
    for label in ("18.5mm", "60mm", "J8dia10", "J20dia10", "J19dia10"):
        assert label in combined, (label, combined)
    geometry = [obj.name for obj in objects if obj.type in {"MESH","CURVE"}]
    assert len(geometry) >= 20, len(geometry)
    return sorted(geometry), sorted(labels)

first = inventory()
model = str(output / "side-panel-template.blend")
bpy.ops.wm.save_as_mainfile(filepath=model)
bpy.ops.wm.open_mainfile(filepath=model)
assert inventory() == first
print(f"Drawing reopened with {len(first[0])} native geometry objects, {len(first[1])} text objects, and zero warnings.")
