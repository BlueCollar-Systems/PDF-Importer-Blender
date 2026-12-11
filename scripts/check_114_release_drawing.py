"""Release check for the published Raspberry Pi Pico pinout."""
import os
import tempfile
import json
from collections import Counter
from pathlib import Path

import addon_utils
import bpy


out = Path(os.environ["CI_OUT"])
installed = Path(os.environ["BLENDER_USER_SCRIPTS"]) / "addons" / "pdf_vector_importer"
addon = addon_utils.enable("pdf_vector_importer", default_set=True)
assert addon and Path(addon.__file__).resolve().parent == installed.resolve()
result = bpy.ops.import_scene.pdf_vector("EXEC_DEFAULT", filepath=str(out / "pinout.pdf"), text_mode="text")
assert result == {"FINISHED"}, result
report_path = next(Path(tempfile.gettempdir()).glob("bcs-blender-import-*/pinout_import_report.json"))
report = json.loads(report_path.read_text(encoding="utf-8"))
issues = report["extra"].get("geometry_delivery_issues", [])
print("Delivery details", len(issues), issues[:2], Counter(str(row.get("reason")) for row in issues))

def inventory():
    sheet = bpy.data.collections["PDF_Page_1"]
    objects = list(sheet.all_objects)
    text = [obj.data.body for obj in objects if obj.type == "FONT"]
    geometry = [obj for obj in objects if obj.type in {"MESH", "CURVE"}]
    assert "Pico" in "".join(text).replace(" ", ""), text[:30]
    assert len(geometry) > 10, len(geometry)
    return len(geometry), sorted(text)

first = inventory()
model = str(out / "pinout.blend")
bpy.ops.wm.save_as_mainfile(filepath=model)
bpy.ops.wm.open_mainfile(filepath=model)
assert inventory() == first
print(f"Real-file import and reopen passed with {first[0]} geometry objects and {len(first[1])} text objects.")

# The manufacturer's mounting-hole view is an embedded image on this PDF page.
result = bpy.ops.import_scene.pdf_vector("EXEC_DEFAULT", filepath=str(out / "uno.pdf"), pages="11", text_mode="text")
assert result == {"FINISHED"}, result
report_path = next(Path(tempfile.gettempdir()).glob("bcs-blender-import-*/uno_import_report.json"))
report = json.loads(report_path.read_text(encoding="utf-8"))
print("Mounting-hole sheet totals", report["result"])
assert report["result"]["pages"] == 1 if "pages" in report["result"] else report["input"]["pages"] == 1
assert report["result"]["images"] > 0
assert report["result"]["warnings"] == 0, report["extra"].get("geometry_delivery_issues")
def mounting_sheet():
    objects = list(bpy.data.collections["PDF_Page_11"].all_objects)
    labels = "".join(obj.data.body for obj in objects if obj.type == "FONT")
    assert "MountingHoles" in "".join(labels.split()), labels
    assert any(image.size[0] == 791 and image.size[1] == 537 for image in bpy.data.images)
    return sorted(obj.name for obj in objects)

initial = mounting_sheet()
model = str(out / "mounting-holes.blend")
bpy.ops.wm.save_as_mainfile(filepath=model)
bpy.ops.wm.open_mainfile(filepath=model)
assert mounting_sheet() == initial
print("Mounting-hole drawing and labels saved and reopened with zero import warnings.")
