"""Run the installed import operator with its factory defaults in a real host."""
import json
import os
import tempfile
from pathlib import Path

import addon_utils
import bpy


def main():
    pdf = Path(os.environ["TEST_PDF"]).resolve(strict=True)
    addon = addon_utils.enable("pdf_vector_importer", default_set=True)
    installed = Path(os.environ["BLENDER_USER_SCRIPTS"]) / "addons" / "pdf_vector_importer"
    assert addon and Path(addon.__file__).resolve().parent == installed.resolve()
    # The normal operator writes its report under the process temp directory.
    # Retain that report alongside this leg's other outputs.
    tempfile.tempdir = tempfile.mkdtemp(prefix="default-operator-", dir=os.environ["CI_OUT"])
    result = bpy.ops.import_scene.pdf_vector("EXEC_DEFAULT", filepath=str(pdf))
    assert result == {"FINISHED"}, result
    for page in (1, 2):
        collection = bpy.data.collections.get(f"PDF_Page_{page}")
        assert collection and len(collection.all_objects), f"Empty or absent sheet {page}"
    assert any(obj.type == "FONT" and obj.data.body for obj in bpy.data.objects)
    reports = list(Path(tempfile.tempdir).rglob(f"{pdf.stem}_import_report.json"))
    assert len(reports) == 1, reports
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    assert report.get("audit_mode", report.get("extra", {}).get("audit_mode")) is False
    print(f"Default operator imported two sheets from the installed add-on. Report {reports[0]}")


if __name__ == "__main__":
    main()
