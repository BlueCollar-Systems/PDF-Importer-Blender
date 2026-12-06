"""Build an editable Blender project in isolated sheet imports."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager


WORKER = Path(__file__).with_name("sheet_scene_worker.py")
MERGE_WIDTH = 8


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


@contextmanager
def exclusive_workspace(work):
    work.mkdir(exist_ok=True)
    with (work / ".lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if not handle.tell():
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(f"Another import is using {work}") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(f"Another import is using {work}") from exc
        yield


def blender_job(blender, directory, job):
    request = directory / "request.json"
    write_json(request, job)
    log = directory / "blender.log"
    command = [blender, "--background", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1",
               "--python", str(WORKER), "--", str(request)]
    with log.open("wb") as stream:
        process = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT)
    if process.returncode:
        with log.open("rb") as stream:
            stream.seek(max(0, log.stat().st_size - 4000))
            detail = stream.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Blender exited with status {process.returncode} during {job['phase']}.\n{detail}")
    return read_json(directory / "result.json")


def cached_sheet(work, page):
    marker = work / f"page-{page:04}.json"
    if not marker.is_file():
        return None
    row = read_json(marker)
    if row["page"] != page or row["scene"] != f"Sheet {page:03}":
        raise ValueError(f"Saved receipt {marker} refers to a different sheet.")
    if row["status"] != "success":
        return None
    for name in ("model", "report"):
        path = Path(row[name])
        if not path.is_file() or file_hash(path) != row[name + "_sha256"]:
            raise ValueError(f"Saved {name} for sheet {page} changed. Keep your edits and use a new output name.")
    return row


def merge_libraries(blender, root, groups):
    """Append scenes from each library together and limit each merge's input count."""
    while True:
        level = []
        for index in range(0, len(groups), MERGE_WIDTH):
            directory = Path(tempfile.mkdtemp(prefix="merge-", dir=root))
            batch = groups[index:index + MERGE_WIDTH]
            level.append(blender_job(blender, directory, {"phase": "assemble", "inputs": batch}))
        if len(level) == 1:
            return Path(level[0]["model"])
        groups = level


def assemble(blender, root, sheets):
    libraries = [{"model": row["model"], "scenes": [row["scene"]]} for row in sheets]
    return merge_libraries(blender, root, libraries)


def publish(result, output):
    # Both names are on the output volume. Never overwrite a competing result.
    if os.name == "nt":
        result.rename(output)
    else:
        os.link(result, output)


def saved_inputs(manifest_path, source_hash):
    manifest = read_json(manifest_path)
    if manifest.get("source_sha256") != source_hash:
        raise ValueError("The saved-sheet manifest belongs to a different PDF.")
    sources, seen = {}, set()
    for row in manifest["pages"]:
        page = row["page"]
        if type(page) is not int or page < 1 or page in seen:
            raise ValueError(f"Invalid or duplicate original page {page}.")
        if (row["source_collection"] != f"PDF_Page_{page}" or
                type(row["objects"]) is not int or row["objects"] < 0):
            raise ValueError(f"Invalid saved collection or object count for original page {page}.")
        seen.add(page)
        path = (manifest_path.parent / row["model"]).resolve(strict=True)
        digest = row["model_sha256"]
        if path.suffix.lower() != ".blend" or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(f"Choose a SHA-256-pinned .blend file for sheet {page}.")
        group = sources.setdefault(path, {"model": str(path), "digest": digest, "pages": []})
        if digest != group["digest"]:
            raise ValueError(f"Conflicting hashes for {path}.")
        item = {"page": page, "objects": row["objects"]}
        if "presentation" in row:
            # Taken from a trusted native readback of this model. The worker
            # verifies its paper rectangle against the selected collection.
            item["presentation"] = row["presentation"]
        group["pages"].append(item)
    if not sources:
        raise ValueError("The saved-sheet manifest must identify at least one sheet.")
    return list(sources.values())


def assemble_saved(options, source, output):
    source_hash = file_hash(source)
    sources = saved_inputs(options.saved_sheets.resolve(strict=True), source_hash)
    with tempfile.TemporaryDirectory(prefix="assembly-", dir=output.parent) as temp:
        stage = Path(temp)
        libraries = []
        for group in sources:
            path = Path(group["model"])
            if file_hash(path) != group["digest"]:
                raise ValueError(f"Source model changed: {path}")
            directory = Path(tempfile.mkdtemp(prefix="selected-", dir=stage))
            libraries.append(blender_job(options.blender, directory, {
                **group, "source_sha256": source_hash, "phase": "select",
            }))
            if file_hash(path) != group["digest"]:
                raise ValueError(f"Source model changed while reading: {path}")
        if file_hash(source) != source_hash:
            raise ValueError("The source PDF changed during assembly.")
        result = merge_libraries(options.blender, stage, libraries)
        publish(result, output)
        print(f"Saved {sum(len(item['scenes']) for item in libraries)} editable sheet scenes to {output}.")


def run(options):
    source = options.pdf.resolve(strict=True)
    output = options.output.resolve()
    if output.suffix.lower() != ".blend" or source == output:
        raise ValueError("Choose a separate output filename ending in .blend.")
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if options.saved_sheets:
        if options.pages != "all" or options.text_mode or options.addon_dir:
            raise ValueError("Saved-sheet assembly uses the pages and representations already in the native models.")
        return assemble_saved(options, source, output)
    work = output.with_suffix(".sheets")
    base = {"source": str(source), "source_sha256": file_hash(source), "selection": options.pages,
            "text_mode": options.text_mode or "3d_text", "addon_dir": str(options.addon_dir.resolve()) if options.addon_dir else ""}
    with exclusive_workspace(work), tempfile.TemporaryDirectory(prefix="assembly-", dir=output.parent) as temp:
        stage = Path(temp)
        plan = blender_job(options.blender, stage, dict(base, phase="plan"))
        identity = {**base, **plan}
        manifest = work / "project.json"
        if manifest.exists():
            if read_json(manifest) != identity:
                raise ValueError(f"{work} belongs to a different source, selection or runtime. Use a new output name.")
        elif any(p.name != ".lock" for p in work.iterdir()):
            raise ValueError(f"Choose a new output name to avoid unrelated files in {work}.")
        else:
            write_json(manifest, identity)
        rows, unfinished = [], []
        for page in plan["pages"]:
            row = cached_sheet(work, page)
            if row is None:
                directory = Path(tempfile.mkdtemp(prefix=f"sheet-{page:04}-", dir=work))
                print(f"Importing sheet {page} into {directory}", flush=True)
                try:
                    row = blender_job(options.blender, directory, dict(identity, phase="sheet", page=page))
                    row.update(model_sha256=file_hash(Path(row["model"])), report_sha256=file_hash(Path(row["report"])))
                    write_json(work / f"page-{page:04}.json", row)
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"Sheet {page}: {exc}", file=sys.stderr)
                    unfinished.append(page)
                    continue
            if row["status"] != "success":
                print(f"Sheet {page} needs review. See {row['report']}", file=sys.stderr)
                unfinished.append(page)
            fallback = row.get("text_delivery", {}).get("fallback_items", 0)
            if fallback:
                print(f"Sheet {page}: {fallback} text items used fallback. See {row['report']}", file=sys.stderr)
            rows.append(row)
        if file_hash(source) != base["source_sha256"]:
            raise RuntimeError("The input PDF changed during import. Use a new output name with the intended PDF.")
        if unfinished:
            if rows:
                partial = Path(tempfile.mkdtemp(prefix="partial-", dir=work)) / f"{output.stem}.partial.blend"
                assemble(options.blender, stage, rows).rename(partial)
                print(f"Saved the available sheet scenes to {partial}.", file=sys.stderr)
            raise RuntimeError(f"Unfinished sheets {unfinished}. Retained native sheets and reports in {work}.")
        result = assemble(options.blender, stage, rows)
        publish(result, output)
        print(f"Saved {len(rows)} editable sheet scenes to {output}. Reports and individual files: {work}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--blender", default="blender", help="Blender executable (default: blender on PATH)")
    parser.add_argument("--addon-dir", type=Path, help="Use this extracted pdf_vector_importer folder instead of the installed add-on")
    parser.add_argument("--pages", default="all", help="For example: all, 2, or 1,3-5")
    parser.add_argument("--text-mode", choices=("text", "3d_text", "labels", "glyphs", "geometry", "raster"),
                        help="Requested representation for new imports (default: 3d_text)")
    parser.add_argument("--saved-sheets", type=Path, metavar="MANIFEST",
                        help="Assemble verified PDF_Page_N collections from existing native models")
    try:
        run(parser.parse_args())
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
