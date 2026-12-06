from types import SimpleNamespace

import pytest

from pdf_vector_importer import sheet_workspace


@pytest.mark.parametrize(
    ("selection", "count", "result"),
    [({}, 1, False), ({}, 15, False), ({}, 16, True), ({"page_arrangement": "overlay"}, 87, False),
     ({"page_workspace": "together"}, 87, False), ({"page_workspace": "sheets"}, 2, True),
     ({"page_workspace": "sheets"}, 1, False)],
)
def test_workspace_choice_respects_selection_and_overlay(selection, count, result):
    assert sheet_workspace.use_sheet_scenes(selection, count) is result


class Links(dict):
    def link(self, item):
        assert item.name not in self
        self[item.name] = item

    def unlink(self, item):
        del self[item.name]


class Collection(dict):
    def __init__(self, name):
        super().__init__()
        self.name = name
        self.children = Links()

    def __bool__(self):
        # RNA datablocks are true regardless of their custom property count.
        return True


class Scene(Collection):
    def __init__(self, name):
        super().__init__(name)
        self.collection = Collection(name)
        self.world = object()
        self.camera = object()
        self.render = SimpleNamespace(engine="CYCLES")
        self.unit_settings = SimpleNamespace(system="METRIC", scale_length=1.0,
                                             length_unit="METERS", system_rotation="DEGREES")
        self.display_settings = SimpleNamespace(display_device="sRGB")
        self.view_settings = SimpleNamespace(view_transform="AgX", look="None", exposure=0.0, gamma=1.0)


class Scenes(list):
    def new(self, name):
        scene = Scene(name)
        self.append(scene)
        return scene


def test_completed_collections_leave_the_active_graph_and_survive_resume(monkeypatch):
    origin, root = Scene("Existing project"), Collection("Imported PDF")
    camera, world = origin.camera, origin.world
    unrelated = Collection("Existing work")
    origin.collection.children.link(unrelated)
    origin.collection.children.link(root)
    scenes = Scenes([origin])
    window = SimpleNamespace(scene=origin, screen=SimpleNamespace(areas=[]))
    updates = []
    bpy = SimpleNamespace(data=SimpleNamespace(scenes=scenes),
                          context=SimpleNamespace(scene=origin, window=window,
                                                  view_layer=SimpleNamespace(update=lambda: updates.append(True))))
    monkeypatch.setattr(sheet_workspace, "paper_camera", lambda *_: None)
    work = sheet_workspace.SheetWorkspace(bpy, root, "synthetic-source")
    completed = []
    for n in (2, 5):
        page = Collection(f"PDF_Page_{n}")
        root.children.link(page)
        title = work.complete_page(page, n)
        assert scenes[-1].name == title
        assert scenes[-1].collection.children[page.name] is page
        assert not root.children
        completed.append(page)
    assert work.expose_first_page() is completed[0]
    assert list(root.children.values()) == [completed[0]]
    work.open_first_scene()
    assert window.scene is scenes[1]
    bpy.context.scene = window.scene
    resumed = sheet_workspace.SheetWorkspace(bpy, root, "synthetic-source")
    assert window.scene is origin
    assert not root.children
    assert resumed.expose_first_page() is completed[0]
    assert scenes[2].collection.children[completed[1].name] is completed[1]
    assert origin.collection.children[unrelated.name] is unrelated
    assert origin.camera is camera and origin.world is world
    assert len(updates) == 2
