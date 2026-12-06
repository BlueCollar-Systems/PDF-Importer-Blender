"""Keep large editable PDF imports out of a single evaluated dependency graph."""
from __future__ import annotations

import math


AUTO_SHEET_THRESHOLD = 16


def use_sheet_scenes(config, page_count):
    layout = config.get("page_workspace", "auto")
    if page_count < 2 or layout == "together":
        return False
    if layout == "sheets":
        return True
    # Overlay asks to compare coincident sheets in the same view.
    return page_count >= AUTO_SHEET_THRESHOLD and config.get("page_arrangement") != "overlay"


def paper_camera(scene, collection, page):
    import bpy

    x0, y0, x1, y1 = collection["pdf_page_rect_m"]
    width, height = x1 - x0, y1 - y0
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)) or min(width, height) <= 0:
        raise ValueError(f"Missing paper dimensions on sheet {page}.")
    camera = bpy.data.cameras.new(f"PDF Page View {page:03}")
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


class SheetWorkspace:
    """Build each page in the original view layer, then park its native data in its own scene."""

    def __init__(self, bpy, root, source_sha256):
        self.bpy = bpy
        self.root = root
        self.source_sha256 = source_sha256
        current = bpy.context.scene
        self.origin = current if current.collection.children.get(root.name) == root else next(
            scene for scene in bpy.data.scenes if scene.collection.children.get(root.name) == root
        )
        self.first = root.get("pdf_first_sheet_scene")
        self.first_page = root.get("pdf_first_sheet_collection")
        if self.first_page and root.children.get(self.first_page.name) == self.first_page:
            root.children.unlink(self.first_page)
        window = bpy.context.window
        if window and window.scene != self.origin:
            window.scene = self.origin

    def complete_page(self, collection, page_number):
        scene = self.bpy.data.scenes.new(f"Sheet {page_number:03}")
        try:
            scene.world = self.origin.world
            scene.render.engine = self.origin.render.engine
            for group, fields in (
                ("unit_settings", ("system", "scale_length", "length_unit", "system_rotation")),
                ("display_settings", ("display_device",)),
                ("view_settings", ("view_transform", "look", "exposure", "gamma")),
            ):
                source, target = getattr(self.origin, group), getattr(scene, group)
                for field in fields:
                    setattr(target, field, getattr(source, field))
            scene["pdf_source_page"] = page_number
            scene["pdf_source_sha256"] = self.source_sha256
            scene["pdf_import_root"] = self.root
            scene.collection.children.link(collection)
            paper_camera(scene, collection, page_number)
            self.root.children.unlink(collection)
        except Exception:
            if self.root.children.get(collection.name) != collection:
                self.root.children.link(collection)
            camera = scene.camera
            self.bpy.data.scenes.remove(scene)
            if camera and not camera.users:
                data = camera.data
                self.bpy.data.objects.remove(camera)
                if not data.users:
                    self.bpy.data.cameras.remove(data)
            raise
        if self.first is None:
            self.first, self.first_page = scene, collection
            self.root["pdf_first_sheet_scene"] = scene
            self.root["pdf_first_sheet_collection"] = collection
        self.bpy.context.view_layer.update()
        return scene.name

    def expose_first_page(self):
        if self.first_page is None:
            return self.root
        # Keep the original scene, its existing objects and its own camera intact.
        if self.root.children.get(self.first_page.name) != self.first_page:
            self.root.children.link(self.first_page)
        return self.first_page

    def open_first_scene(self):
        window = self.bpy.context.window
        if not window or self.first is None:
            return
        window.scene = self.first
        for area in window.screen.areas:
            space = area.spaces.active
            if area.type == "VIEW_3D" and space.region_3d:
                space.use_local_camera = False
                space.region_3d.view_perspective = "CAMERA"
