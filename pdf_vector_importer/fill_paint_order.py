"""Preserve source order between overlapping opaque native fill faces.

This limited pass does not reorder fills against strokes, text or images. It
separates already-built opaque faces within a 0.05 mm display band; unknown
source order prevents movement, and nonopaque faces anchor their display plane.
"""
from __future__ import annotations

import json
import math


def same_native_object(first, second):
    """Blender may expose multiple RNA wrappers for one native ID."""
    if first is second:
        return True
    read_first, read_second = getattr(first, 'as_pointer', None), getattr(second, 'as_pointer', None)
    return bool(callable(read_first) and callable(read_second)
                and read_first() != 0 and read_first() == read_second())


class _NativeMemberIndex:
    """Phase-local candidates; the existing comparer still proves every hit."""

    def __init__(self, members):
        self._members = tuple(members)  # Keep wrappers alive for this one pass.
        self._by_pointer = {}
        pointers = []
        for member in self._members:
            try:
                read = getattr(member, 'as_pointer', None)
                pointer = read() if callable(read) else None
            except Exception:
                # Do not introduce an eager failure before the ordered scan
                # would reach this wrapper (or stop at an earlier identity).
                self._by_pointer = None
                return
            if type(pointer) is not int or pointer == 0:
                # Python doubles and unusual APIs keep the original semantics.
                self._by_pointer = None
                return
            self._by_pointer.setdefault(pointer, []).append(member)
            pointers.append(pointer)
        self._pointers = tuple(pointers)

    def contains(self, obj):
        if self._by_pointer is not None:
            try:
                read = getattr(obj, 'as_pointer', None)
                pointer = read() if callable(read) else None
            except Exception:
                pointer = None
            if type(pointer) is int and pointer != 0:
                for member in self._by_pointer.get(pointer, ()):
                    if same_native_object(obj, member):
                        return True
        # Rejected/stale candidates, changed pointers and non-native pointer
        # values must still use the authoritative original membership scan.
        return any(same_native_object(obj, member) for member in self._members)


    def verify_current(self):
        """Reject ID changes during validation before any display movement."""
        if self._by_pointer is None:
            return
        for member, expected in zip(self._members, self._pointers, strict=True):
            try:
                read = getattr(member, 'as_pointer', None)
                pointer = read() if callable(read) else None
            except Exception as error:
                raise ValueError("Opaque fill native ownership changed during validation") from error
            if type(pointer) is not int or pointer != expected:
                raise ValueError("Opaque fill native ownership changed during validation")


def fill_depth_plan(records, budget_m=0.00005):
    """Rank only overlapping source paints; disjoint faces may share a depth."""
    if not math.isfinite(budget_m) or not 0 < budget_m <= 0.00005:
        raise ValueError("Invalid opaque fill display budget")
    if len({row["id"] for row in records}) != len(records):
        raise ValueError("Duplicate native fill identity")
    for row in records:
        box = row["bounds"]
        if (len(box) != 4 or not all(math.isfinite(v) for v in box)
                or box[0] >= box[2] or box[1] >= box[3]):
            raise ValueError("Invalid native fill footprint")
    overlaps = lambda a, b: min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])
    adjacent = {i: set() for i in range(len(records))}
    # Sweep in X. This remains conservative for nonrectangular faces: false
    # overlaps add only a source-ordered depth; no source contour is altered.
    active = []
    for i in sorted(adjacent, key=lambda index: records[index]["bounds"][0]):
        box = records[i]["bounds"]
        active = [j for j in active if records[j]["bounds"][2] > box[0]]
        for j in active:
            if overlaps(box, records[j]["bounds"]):
                adjacent[i].add(j)
                adjacent[j].add(i)
        active.append(i)
    remaining = set(adjacent)
    output = []
    while remaining:
        component, todo = set(), [min(remaining)]
        while todo:
            index = todo.pop()
            if index in component:
                continue
            component.add(index)
            todo.extend(adjacent[index] - component)
        remaining -= component
        if len(component) == 1:
            continue
        known = all(type(records[i].get("seqno")) is int and records[i]["seqno"] >= 0 for i in component)
        pinned = {i for i in component if records[i].get("opaque") is not True}
        opaque = component - pinned
        if not known or pinned:
            output.append({"status": "unqualified", "reason": "unknown_or_nonopaque_overlapping_fill",
                           "ids": [records[i]["id"] for i in sorted(component if not known else pinned)]})
            if not known or not any(adjacent[i] & opaque for i in opaque):
                continue
        order = sorted(component, key=lambda i: records[i]["seqno"])
        earlier = {i: [j for j in adjacent[i] if records[j]["seqno"] < records[i]["seqno"]] for i in order}
        later = {i: [j for j in adjacent[i] if records[j]["seqno"] > records[i]["seqno"]] for i in order}
        rank = {}
        if pinned:
            # Leave translucent paint on its original plane. Only separate
            # opaque paints where doing so preserves order against every pin.
            before_pin, after_pin = set(pinned), set(pinned)
            for i in reversed(order):
                if any(j in before_pin for j in later[i]):
                    before_pin.add(i)
            for i in order:
                if any(j in after_pin for j in earlier[i]):
                    after_pin.add(i)
            rank = dict.fromkeys(component, 0)
            for i in reversed(order):
                if i in before_pin and i not in after_pin:
                    rank[i] = min(rank[j] for j in later[i]) - 1
            for i in order:
                if i not in before_pin:
                    rank[i] = max((max(0, rank[j]) + 1 for j in earlier[i]), default=0)
        else:
            for i in order:
                rank[i] = max((rank[j] + 1 for j in earlier[i]), default=0)
        highest = max(rank.values()) - min(rank.values())
        if highest == 0:
            continue
        output.append({"status": "qualified", "budget_m": budget_m,
                       "rows": [{"id": records[i]["id"], "seqno": records[i]["seqno"],
                                 "rank": rank[i], "offset_m": budget_m * rank[i] / highest}
                                for i in sorted(component)]})
    return output


def validate_source_fill(spec, native_members, graph):
    """Verify actual vertices, opaque emission and importer-owned source data."""
    from .image_paint_order import _close, _world_corners
    from .visual_style import preview_color, scene_linear_color

    obj = spec["object"]
    present = (native_members.contains(obj) if isinstance(native_members, _NativeMemberIndex)
               else any(same_native_object(obj, member) for member in native_members))
    if not present or obj.type != "MESH":
        raise ValueError("Opaque fill native ownership changed")
    face_sizes = spec.get("pattern_face_sizes") or [len(obj.data.vertices)]
    if len(obj.data.polygons) != len(face_sizes):
        raise ValueError("Opaque fill native ownership changed")
    if obj.parent is not None or obj.modifiers or obj.constraints or obj.hide_render:
        raise ValueError("Opaque fill has an unsupported native transform or visibility")
    points = [tuple(vertex.co) for vertex in obj.data.vertices]
    if len(points) < 3:
        raise ValueError("Opaque fill polygon has fewer than three source vertices")
    expected = [(x * 0.001, y * 0.001) for x, y in spec["points_mm"]]
    if not spec.get("pattern_face_sizes") and len(expected) > 1 and expected[0] == expected[-1]:
        expected.pop()
    world = [obj.matrix_world @ vertex.co for vertex in obj.data.vertices]
    if (len(world) != len(expected) or
            not all(_close((p.x, p.y), q) for p, q in zip(world, expected, strict=True)) or
            len({p[2] for p in points}) != 1 or
            not _close([p.z for p in world], [world[0].z] * len(world))):
        raise ValueError("Opaque fill source footprint changed")
    start = 0
    for polygon, size in zip(obj.data.polygons, face_sizes, strict=True):
        loop = tuple(polygon.vertices)
        expected_loop = tuple(range(start, start + size))
        start += size
        if loop and expected_loop[0] in loop:
            first = loop.index(expected_loop[0])
            loop = loop[first:] + loop[:first]
        if (size < 3 or loop not in (expected_loop, expected_loop[:1] + expected_loop[:0:-1])):
            raise ValueError("Opaque fill polygon no longer owns the complete source loop")
        area = math.fsum(world[a].x * world[b].y - world[b].x * world[a].y
                         for a, b in zip(loop, loop[1:] + loop[:1], strict=True)) * .5
        if not math.isfinite(area) or area == 0.0:
            raise ValueError("Opaque fill polygon has no finite projected area")
    if start != len(points):
        raise ValueError("Opaque fill contains unowned vertices")
    if len(obj.data.materials) != 1 or any(p.material_index != 0 for p in obj.data.polygons):
        raise ValueError("Opaque fill material ownership changed")
    expected_rgb = scene_linear_color(preview_color(tuple(spec["fill_rgb"]), spec["visual_style"]))
    material = obj.data.materials[0]
    if not _close(tuple(material.diffuse_color), (*expected_rgb, 1.0)):
        raise ValueError("Opaque fill material differs from its source style")
    if not material.use_nodes:
        raise ValueError("Opaque fill source emission material is unavailable")
    tree = material.node_tree
    nodes = {node.type: node for node in tree.nodes}
    if len(tree.nodes) != 2 or set(nodes) != {'EMISSION', 'OUTPUT_MATERIAL'}:
        raise ValueError("Opaque fill material graph changed")
    emission, output = nodes['EMISSION'], nodes['OUTPUT_MATERIAL']
    if (not _close(tuple(emission.inputs['Color'].default_value), (*expected_rgb, 1.0))
            or emission.inputs['Strength'].default_value != 1
            or len(tree.links) != 1
            or tree.links[0].from_socket != emission.outputs['Emission']
            or tree.links[0].to_socket != output.inputs['Surface']):
        raise ValueError("Opaque fill actual emission differs from source style")
    corners = _world_corners(obj, graph)
    if not corners:
        raise ValueError("Opaque fill has no evaluated native geometry")
    return world, points, corners


def apply_fill_depths(collection, owned):
    """Move only validated importer-owned fill objects; local geometry stays exact."""
    if not owned:
        return []
    import bpy
    from .image_paint_order import _close, _move_display_z, _world_corners

    bpy.context.view_layer.update()
    graph = bpy.context.evaluated_depsgraph_get()
    records, objects = [], {}
    native_members = _NativeMemberIndex(collection.all_objects)
    for spec in owned:
        obj = spec["object"]
        try:
            world, points, corners = validate_source_fill(spec, native_members, graph)
        except ValueError as error:
            # Zero-area / collinear PDF fills are legal paint with nothing to
            # depth-sort. Leave them out of ordering; do not abort the page.
            if str(error) != "Opaque fill polygon has no finite projected area":
                raise
            continue
        bounds = (min(p.x for p in world), min(p.y for p in world),
                  max(p.x for p in world), max(p.y for p in world))
        record = {"id": spec["primitive_id"], "seqno": spec["source_draw_order"],
                  "opaque": spec["fill_opacity"] == 1.0, "bounds": bounds}
        records.append(record)
        objects[record["id"]] = (obj, points, float(obj.location.z), min(p.z for p in corners))
    native_members.verify_current()
    result = fill_depth_plan(records)
    for component in result:
        if component["status"] != "qualified":
            continue
        entries = component["rows"]
        bottoms = [objects[row["id"]][3] for row in entries]
        if not _close(bottoms, [bottoms[0]] * len(bottoms)):
            component.update(status="unqualified", reason="fill_faces_do_not_share_original_plane")
            continue
        for row in entries:
            obj, original_points, old_location, _ = objects[row["id"]]
            _move_display_z(obj, old_location + row["offset_m"])
            if [tuple(v.co) for v in obj.data.vertices] != original_points:
                raise ValueError("Opaque fill display move changed local source geometry")
            obj["pdf_fill_order_primitive_id"] = row["id"]
            obj["pdf_fill_order_source_seqno"] = row["seqno"]
            obj["pdf_fill_order_display_offset_m"] = row["offset_m"]
            row["object"] = obj.name
        bpy.context.view_layer.update()
        actual = {row["id"]: min(p.z for p in _world_corners(objects[row["id"]][0], graph)) for row in entries}
        for first in entries:
            for second in entries:
                if first["rank"] < second["rank"] and not actual[first["id"]] < actual[second["id"]]:
                    raise ValueError("Native precision did not preserve source fill order")
        for row in entries:
            obj = objects[row["id"]][0]
            obj["pdf_fill_order_component"] = json.dumps(component, sort_keys=True)
    return result
