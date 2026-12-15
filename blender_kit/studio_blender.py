"""JARVIS studio: everything that runs *inside* Blender (5.x), driven by a JSON job.

    blender -b [set.blend] --factory-startup -P blender_kit/studio_blender.py -- job.json

Job kinds:
  set     build the shared set (world, light, ground, props, characters) -> save .blend
  shot    open the set, animate one shot (actions + camera) -> preview PNG and/or MP4
  title   a title card MP4
  edit    concatenate MP4 shots into the final film

The agents never write bpy. They fill in small JSON specs; this file turns them into scenes using
building blocks designed with the open-source skill packs in skills/vendor (MIT): three-point and
motivated mood lighting, shot sizes / angles / lens choices, and one sealed camera move per shot.
"""
from __future__ import annotations

import json
import math
import random
import sys
import traceback

import bpy
from mathutils import Euler, Quaternion, Vector

FPS = 24
STAGE = 18.0  # props live within about +/- STAGE metres of the origin


# ============================================================================ helpers
def srgb_to_lin(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def rgba(hex_or_rgb, alpha: float = 1.0) -> tuple:
    if isinstance(hex_or_rgb, (list, tuple)):
        r, g, b = hex_or_rgb[:3]
        return (r, g, b, alpha)
    h = str(hex_or_rgb or "#cccccc").lstrip("#")
    if len(h) != 6:
        h = "cccccc"
    return tuple(srgb_to_lin(int(h[i:i + 2], 16) / 255) for i in (0, 2, 4)) + (alpha,)


def _nodes_on(idblock) -> None:
    try:
        idblock.use_nodes = True  # deprecated (always on) in newer versions
    except Exception:
        pass


_MATS: dict = {}


def mat(color, rough: float = 0.5, metal: float = 0.0, emit: float = 0.0, emit_color=None, name: str | None = None):
    key = (str(color), round(rough, 2), round(metal, 2), round(emit, 2), str(emit_color))
    if key in _MATS:
        return _MATS[key]
    m = bpy.data.materials.new(name or f"M_{len(_MATS)}")
    _nodes_on(m)
    bsdf = m.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs["Base Color"].default_value = rgba(color)
    bsdf.inputs["Roughness"].default_value = rough
    bsdf.inputs["Metallic"].default_value = metal
    if emit:
        bsdf.inputs["Emission Color"].default_value = rgba(emit_color or color)
        bsdf.inputs["Emission Strength"].default_value = emit
    m.diffuse_color = rgba(color)
    _MATS[key] = m
    return m


def noise_mat(c1, c2, scale: float = 0.6, rough: float = 0.85, bump: float = 0.15, name: str = "Ground"):
    m = bpy.data.materials.new(name)
    _nodes_on(m)
    nt = m.node_tree
    bsdf = nt.nodes.get("Principled BSDF")
    tex = nt.nodes.new("ShaderNodeTexNoise")
    tex.inputs["Scale"].default_value = scale
    tex.inputs["Detail"].default_value = 6.0
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].color = rgba(c1)
    ramp.color_ramp.elements[1].color = rgba(c2)
    nt.links.new(tex.outputs["Fac"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])
    bsdf.inputs["Roughness"].default_value = rough
    if bump:
        b = nt.nodes.new("ShaderNodeBump")
        b.inputs["Strength"].default_value = bump
        nt.links.new(tex.outputs["Fac"], b.inputs["Height"])
        nt.links.new(b.outputs["Normal"], bsdf.inputs["Normal"])
    m.diffuse_color = rgba(c1)
    return m


def link(ob, parent=None, coll=None):
    (coll or bpy.context.scene.collection).objects.link(ob)
    if parent is not None:
        ob.parent = parent
    return ob


def empty(name: str, loc=(0, 0, 0), parent=None, coll=None):
    e = bpy.data.objects.new(name, None)
    e.empty_display_size = 0.3
    e.location = loc
    return link(e, parent, coll)


def prim(kind: str, name: str, loc=(0, 0, 0), scale=(1, 1, 1), rot=(0, 0, 0), material=None, parent=None, smooth=True, **kw):
    ops = {
        "cube": bpy.ops.mesh.primitive_cube_add, "sphere": bpy.ops.mesh.primitive_uv_sphere_add,
        "ico": bpy.ops.mesh.primitive_ico_sphere_add, "cyl": bpy.ops.mesh.primitive_cylinder_add,
        "cone": bpy.ops.mesh.primitive_cone_add, "torus": bpy.ops.mesh.primitive_torus_add,
        "plane": bpy.ops.mesh.primitive_plane_add,
    }
    if kind == "sphere":
        kw.setdefault("segments", 32)
        kw.setdefault("ring_count", 16)
    if kind == "cyl":
        kw.setdefault("vertices", 24)
    ops[kind](location=(0, 0, 0), **kw)
    ob = bpy.context.active_object
    ob.name = name
    ob.scale = scale
    ob.rotation_euler = rot
    if parent is not None:
        ob.parent = parent
    ob.location = loc
    if material is not None:
        ob.data.materials.append(material)
    if smooth and kind in ("sphere", "cyl", "cone", "torus", "ico"):
        try:
            bpy.ops.object.shade_smooth()
        except Exception:
            pass
    return ob


def bevel(ob, width: float = 0.04, segments: int = 3):
    mod = ob.modifiers.new("Bevel", "BEVEL")
    mod.width, mod.segments = width, segments
    return ob


def clear_scene() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    _MATS.clear()


def yaw_towards(dx: float, dy: float) -> float:
    """Characters face +Y; rotation around Z that points them along (dx, dy)."""
    return math.atan2(-dx, dy)


def smooth01(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


# ============================================================================ render / world / light
def setup_render(width: int = 1280, height: int = 720, samples: int = 32) -> None:
    sc = bpy.context.scene
    sc.render.engine = "BLENDER_EEVEE"
    sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = width, height, 100
    sc.render.fps = FPS
    try:
        sc.eevee.taa_render_samples = samples
    except Exception:
        pass
    for attr, val in (("use_raytracing", True), ("use_shadows", True), ("volumetric_tile_size", "4"), ("use_volumetric_shadows", True)):
        try:
            setattr(sc.eevee, attr, val)
        except Exception:
            pass
    try:
        sc.view_settings.view_transform = "AgX"
        sc.view_settings.look = "AgX - Medium High Contrast"
    except Exception:
        try:
            sc.view_settings.look = "Medium High Contrast"
        except Exception:
            pass
    sc.render.film_transparent = False


WORLDS = {
    # zenith, horizon, strength, stars
    "day": ("#4f8fd6", "#cfe4f5", 1.0, False),
    "golden_hour": ("#5d6fa3", "#ffb36b", 0.9, False),
    "sunset": ("#3b2f6b", "#ff7a45", 0.8, False),
    "night": ("#03060f", "#1a2440", 0.35, True),
    "overcast": ("#8a929c", "#c4c9cf", 0.9, False),
    "studio": ("#1b1d22", "#3a3d45", 0.6, False),
    "space": ("#000000", "#05030c", 0.2, True),
    "neon": ("#0b0420", "#3b0f5c", 0.45, True),
    "underwater": ("#012a3a", "#0a6a7a", 0.6, False),
    "dawn": ("#46557e", "#f5b9a0", 0.8, False),
}


def setup_world(mood: str, fog: float = 0.0) -> None:
    zen, hor, strength, stars = WORLDS.get(mood, WORLDS["day"])
    w = bpy.data.worlds.new("World")
    bpy.context.scene.world = w
    _nodes_on(w)
    nt = w.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputWorld")
    bg = nt.nodes.new("ShaderNodeBackground")
    coord = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].position = 0.0
    ramp.color_ramp.elements[0].color = rgba(hor)
    ramp.color_ramp.elements[1].position = 0.45
    ramp.color_ramp.elements[1].color = rgba(zen)
    nt.links.new(coord.outputs["Generated"], sep.inputs["Vector"])
    nt.links.new(sep.outputs["Z"], ramp.inputs["Fac"])
    color_out = ramp.outputs["Color"]
    if stars:
        vor = nt.nodes.new("ShaderNodeTexVoronoi")
        vor.inputs["Scale"].default_value = 420.0
        mr = nt.nodes.new("ShaderNodeMapRange")
        mr.inputs["From Min"].default_value = 0.0
        mr.inputs["From Max"].default_value = 0.035
        mr.inputs["To Min"].default_value = 3.0
        mr.inputs["To Max"].default_value = 0.0
        nt.links.new(coord.outputs["Generated"], vor.inputs["Vector"])
        nt.links.new(vor.outputs["Distance"], mr.inputs["Value"])
        add = nt.nodes.new("ShaderNodeMix")
        add.data_type = "RGBA"
        add.blend_type = "ADD"
        add.inputs["Factor"].default_value = 1.0
        nt.links.new(ramp.outputs["Color"], add.inputs[6])
        nt.links.new(mr.outputs["Result"], add.inputs[7])
        color_out = add.outputs[2]
    nt.links.new(color_out, bg.inputs["Color"])
    bg.inputs["Strength"].default_value = strength
    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])
    if fog > 0:
        vol = nt.nodes.new("ShaderNodeVolumePrincipled")
        vol.inputs["Density"].default_value = 0.004 + 0.03 * min(1.0, fog)
        vol.inputs["Color"].default_value = rgba(hor)
        nt.links.new(vol.outputs["Volume"], out.inputs["Volume"])


LIGHTS = {
    # sun (color, strength, elevation deg, azimuth deg), key/rim color, fill color, key energy, rim energy
    "day": (("#fff4e0", 4.0, 55, 35), "#fff1dc", "#bcd6ff", 300, 400),
    "golden_hour": (("#ffb066", 3.2, 12, 60), "#ffc48a", "#7d8fcc", 350, 700),
    "sunset": (("#ff8a50", 2.4, 6, 70), "#ffa060", "#6a5aa8", 300, 800),
    "night": (("#7d98ff", 0.25, 40, -30), "#ffcf8a", "#3a5bd9", 450, 900),
    "overcast": (("#e8eef5", 2.0, 70, 10), "#ffffff", "#dfe8f2", 200, 150),
    "studio": (("#ffffff", 0.0, 50, 0), "#fff6ea", "#d6e4ff", 650, 900),
    "space": (("#ffffff", 3.5, 20, 80), "#fff6ea", "#203070", 200, 1200),
    "neon": (("#b04dff", 0.2, 30, 0), "#ff3fb0", "#28e0ff", 600, 1200),
    "underwater": (("#9ff2ff", 2.0, 75, 0), "#a6f0ff", "#0a5f80", 250, 400),
    "dawn": (("#ffc1a8", 2.2, 10, -60), "#ffd0b8", "#8a9ad6", 300, 600),
}


def setup_lights(mood: str, focus=(0, 0, 1.2), coll=None) -> None:
    """Motivated sun/moon + a three-point rig around the focus (key 45 deg up / 30 deg side, fill opposite, rim behind)."""
    (sun_col, sun_e, elev, azim), key_col, fill_col, key_e, rim_e = LIGHTS.get(mood, LIGHTS["day"])
    if sun_e > 0:
        sd = bpy.data.lights.new("LGT_Sun", "SUN")
        sd.color, sd.energy = rgba(sun_col)[:3], sun_e
        sd.angle = math.radians(2.5)
        sun = link(bpy.data.objects.new("LGT_Sun", sd), coll=coll)
        sun.rotation_euler = Euler((math.radians(90 - elev), 0, math.radians(azim)))
    fx, fy, fz = focus

    def area(name, color, energy, az, el, dist, size):
        ld = bpy.data.lights.new(name, "AREA")
        ld.color, ld.energy, ld.size = rgba(color)[:3], energy, size
        a, e = math.radians(az), math.radians(el)
        ob = link(bpy.data.objects.new(name, ld), coll=coll)
        ob.location = (fx + dist * math.cos(e) * math.sin(a), fy - dist * math.cos(e) * math.cos(a), fz + dist * math.sin(e))
        d = Vector(focus) - ob.location
        ob.rotation_euler = d.to_track_quat("-Z", "Y").to_euler()
        return ob

    area("LGT_Key_Main", key_col, key_e, 30, 45, 6, 3)
    area("LGT_Fill_Soft", fill_col, key_e * 0.3, -50, 20, 7, 5)
    area("LGT_Rim_Back", key_col if mood not in ("neon", "night") else fill_col, rim_e, 170, 35, 6, 2)


GROUNDS = {
    "grass": ("#3f6b2a", "#6c9a3b", 0.35, 0.9, 0.2),
    "sand": ("#c8a46a", "#e3c995", 0.5, 0.95, 0.25),
    "desert": ("#b9783e", "#e0a463", 0.15, 0.95, 0.3),
    "asphalt": ("#1c1d20", "#34353a", 2.0, 0.55, 0.1),
    "concrete": ("#6c6c6a", "#8e8d89", 1.0, 0.8, 0.08),
    "snow": ("#d9e3ee", "#ffffff", 0.4, 0.6, 0.15),
    "water": ("#063a52", "#0d6a8a", 0.8, 0.05, 0.05),
    "moon": ("#5a5a5e", "#8c8c90", 0.25, 0.95, 0.4),
    "mars": ("#7a3018", "#b5542a", 0.25, 0.95, 0.35),
    "studio": ("#2a2c31", "#33363c", 0.2, 0.45, 0.0),
    "wood": ("#5b3a22", "#8a5a34", 3.0, 0.6, 0.05),
    "forest": ("#2c3a1c", "#4a5a2a", 0.5, 0.95, 0.3),
    "neon_city": ("#0c0c14", "#1c1830", 1.5, 0.25, 0.05),
    "seabed": ("#9c8a5e", "#c4b080", 0.4, 0.9, 0.3),
}


def setup_ground(kind: str, coll=None):
    c1, c2, scale, rough, bump = GROUNDS.get(kind, GROUNDS["grass"])
    g = prim("plane", "Ground", scale=(160, 160, 1), material=noise_mat(c1, c2, scale, rough, bump), smooth=False)
    if coll:
        for c in g.users_collection:
            c.objects.unlink(g)
        coll.objects.link(g)
    if kind in ("asphalt", "neon_city", "water"):  # wet look
        g.active_material.node_tree.nodes.get("Principled BSDF").inputs["Roughness"].default_value = 0.15
    return g


# ============================================================================ props
def _root(name: str, at, scale: float, yaw: float = 0.0, coll=None):
    r = empty(name, (at[0], at[1], at[2] if len(at) > 2 else 0.0), coll=coll)
    r.scale = (scale, scale, scale)
    r.rotation_euler.z = yaw
    r["jarvis_kind"] = "prop"
    return r


def prop_tree(r, color, rnd):
    h = 2.2 + rnd.random() * 1.6
    prim("cyl", "trunk", (0, 0, h / 2), (0.16, 0.16, h / 2), material=mat("#5a3b22", 0.9), parent=r)
    leaf = mat(color or "#3f7a2c", 0.8)
    for i in range(3):
        s = 1.25 - i * 0.28
        prim("ico", "leaves", (rnd.uniform(-0.2, 0.2), rnd.uniform(-0.2, 0.2), h + i * 0.7), (s, s, s * 0.9), material=leaf, parent=r, subdivisions=2)


def prop_pine(r, color, rnd):
    h = 1.0
    prim("cyl", "trunk", (0, 0, h / 2), (0.14, 0.14, h / 2), material=mat("#4a301b", 0.9), parent=r)
    leaf = mat(color or "#24502f", 0.8)
    for i in range(3):
        prim("cone", "needles", (0, 0, h + 0.7 + i * 0.9), (1.3 - i * 0.33, 1.3 - i * 0.33, 1.1), material=leaf, parent=r)


def prop_rock(r, color, rnd):
    ob = prim("ico", "rock", (0, 0, 0.35), (rnd.uniform(0.6, 1.1), rnd.uniform(0.6, 1.0), rnd.uniform(0.4, 0.7)),
              material=mat(color or "#7a756c", 0.9), parent=r, subdivisions=2, smooth=False)
    d = ob.modifiers.new("Displace", "DISPLACE")
    t = bpy.data.textures.new("rocknoise", "CLOUDS")
    t.noise_scale = 0.6
    d.texture, d.strength = t, 0.35


def prop_house(r, color, rnd):
    wall = mat(color or "#d9c7a7", 0.8)
    bevel(prim("cube", "walls", (0, 0, 1.4), (2.2, 2.0, 1.4), material=wall, parent=r, smooth=False))
    roof = prim("cyl", "roof", (0, 0, 3.4), (1.75, 1.75, 2.4), (math.radians(90), 0, 0), material=mat("#8a3b2a", 0.7), parent=r, vertices=3, smooth=False)
    roof.scale = (2.0, 1.2, 2.3)
    prim("cube", "door", (0, -2.01, 0.85), (0.45, 0.02, 0.85), material=mat("#4a2e1c", 0.6), parent=r, smooth=False)
    win = mat("#ffd98a", 0.3, emit=2.0)
    for x in (-1.3, 1.3):
        prim("cube", "window", (x, -2.01, 1.7), (0.4, 0.02, 0.35), material=win, parent=r, smooth=False)


def prop_building(r, color, rnd):
    h = rnd.uniform(8, 22)
    w = rnd.uniform(3, 5)
    bevel(prim("cube", "tower", (0, 0, h / 2), (w / 2, w / 2, h / 2), material=mat(color or "#4a5566", 0.5, 0.3), parent=r, smooth=False), 0.08)
    win = mat("#ffe2a0", 0.2, emit=3.0)
    for z in range(2, int(h) - 1, 2):
        for side in (-1, 1):
            if rnd.random() < 0.55:
                prim("cube", "win", (side * 0.6, -w / 2 - 0.02, z), (0.35, 0.02, 0.45), material=win, parent=r, smooth=False)


def prop_lamp(r, color, rnd):
    prim("cyl", "pole", (0, 0, 2), (0.06, 0.06, 2), material=mat("#2b2d31", 0.4, 0.8), parent=r)
    prim("sphere", "bulb", (0, 0, 4.1), (0.22, 0.22, 0.22), material=mat("#ffe6b0", 0.2, emit=12.0), parent=r)
    ld = bpy.data.lights.new("lamp", "POINT")
    ld.color, ld.energy, ld.shadow_soft_size = rgba(color or "#ffcf8a")[:3], 250, 0.3
    link(bpy.data.objects.new("lamp_light", ld), r).location = (0, 0, 3.9)


def prop_crystal(r, color, rnd):
    m = mat(color or "#7fe6ff", 0.1, emit=1.5)
    for i in range(rnd.randint(3, 5)):
        h = rnd.uniform(0.8, 2.2)
        prim("cone", "shard", (rnd.uniform(-0.5, 0.5), rnd.uniform(-0.5, 0.5), h / 2), (0.25, 0.25, h / 2),
             (rnd.uniform(-0.3, 0.3), rnd.uniform(-0.3, 0.3), 0), material=m, parent=r, vertices=6, smooth=False)


def prop_mountain(r, color, rnd):
    prim("cone", "peak", (0, 0, 7), (9, 9, 7), material=noise_mat(color or "#6b6a70", "#9a9aa0", 0.3, 0.95, 0.5, "Mountain"),
         parent=r, vertices=7, smooth=False)
    prim("cone", "snowcap", (0, 0, 11.6), (3.4, 3.4, 2.5), material=mat("#f2f6fa", 0.6), parent=r, vertices=7, smooth=False)


def prop_cloud(r, color, rnd):
    m = mat(color or "#ffffff", 0.9)
    for i in range(5):
        s = rnd.uniform(0.9, 1.6)
        prim("sphere", "puff", (i * 0.9 - 1.8, rnd.uniform(-0.3, 0.3), rnd.uniform(-0.2, 0.3)), (s, s, s * 0.7), material=m, parent=r)
    r.location.z = 12 + rnd.uniform(0, 4)


def prop_planet(r, color, rnd):
    prim("sphere", "planet", (0, 0, 0), (6, 6, 6), material=noise_mat(color or "#c76b3a", "#f0b27a", 1.2, 0.8, 0.2, "Planet"), parent=r)
    prim("torus", "ring", (0, 0, 0), (1, 1, 0.05), (0.4, 0.2, 0), material=mat("#d8c8a0", 0.6), parent=r,
         major_radius=9, minor_radius=1.2)
    r.location.z = 14


def prop_table(r, color, rnd):
    wood = mat(color or "#8a5a34", 0.6)
    bevel(prim("cube", "top", (0, 0, 0.75), (0.8, 0.5, 0.04), material=wood, parent=r, smooth=False), 0.02)
    for x in (-0.7, 0.7):
        for y in (-0.4, 0.4):
            prim("cyl", "leg", (x, y, 0.37), (0.04, 0.04, 0.37), material=wood, parent=r)


def prop_bench(r, color, rnd):
    wood = mat(color or "#7a4e2c", 0.7)
    bevel(prim("cube", "seat", (0, 0, 0.45), (1.0, 0.25, 0.04), material=wood, parent=r, smooth=False), 0.02)
    bevel(prim("cube", "back", (0, 0.24, 0.8), (1.0, 0.03, 0.2), material=wood, parent=r, smooth=False), 0.02)
    for x in (-0.9, 0.9):
        prim("cube", "leg", (x, 0, 0.22), (0.04, 0.22, 0.22), material=mat("#2b2d31", 0.4, 0.8), parent=r, smooth=False)


def prop_fence(r, color, rnd):
    wood = mat(color or "#b08a5a", 0.8)
    for i in range(6):
        prim("cube", "post", (i * 0.8 - 2, 0, 0.5), (0.05, 0.05, 0.5), material=wood, parent=r, smooth=False)
    for z in (0.35, 0.75):
        prim("cube", "rail", (0, 0, z), (2.1, 0.03, 0.05), material=wood, parent=r, smooth=False)


def prop_pillar(r, color, rnd):
    stone = mat(color or "#d8d2c4", 0.7)
    prim("cyl", "column", (0, 0, 2.5), (0.4, 0.4, 2.5), material=stone, parent=r)
    prim("cube", "base", (0, 0, 0.1), (0.55, 0.55, 0.1), material=stone, parent=r, smooth=False)
    prim("cube", "cap", (0, 0, 5.05), (0.55, 0.55, 0.1), material=stone, parent=r, smooth=False)


def prop_tower(r, color, rnd):
    m = mat(color or "#9aa3ad", 0.4, 0.6)
    prim("cyl", "shaft", (0, 0, 6), (1.0, 1.0, 6), material=m, parent=r)
    prim("cone", "spire", (0, 0, 13.5), (1.2, 1.2, 1.5), material=m, parent=r)
    prim("sphere", "beacon", (0, 0, 15.2), (0.3, 0.3, 0.3), material=mat("#ff4040", 0.2, emit=15), parent=r)


def prop_box(r, color, rnd):
    bevel(prim("cube", "box", (0, 0, 0.5), (0.5, 0.5, 0.5), material=mat(color or "#b8864b", 0.7), parent=r, smooth=False), 0.03)


def prop_sphere(r, color, rnd):
    prim("sphere", "ball", (0, 0, 0.6), (0.6, 0.6, 0.6), material=mat(color or "#e04a3a", 0.35), parent=r)


def prop_cylinder(r, color, rnd):
    prim("cyl", "drum", (0, 0, 0.6), (0.45, 0.45, 0.6), material=mat(color or "#4a7ab8", 0.4, 0.5), parent=r)


def prop_flower(r, color, rnd):
    prim("cyl", "stem", (0, 0, 0.25), (0.02, 0.02, 0.25), material=mat("#3f7a2c", 0.8), parent=r)
    prim("sphere", "bloom", (0, 0, 0.52), (0.09, 0.09, 0.06), material=mat(color or "#ff5fa0", 0.5), parent=r)


def prop_mushroom(r, color, rnd):
    prim("cyl", "stalk", (0, 0, 0.3), (0.1, 0.1, 0.3), material=mat("#efe6d2", 0.8), parent=r)
    prim("sphere", "cap", (0, 0, 0.62), (0.38, 0.38, 0.2), material=mat(color or "#d8352a", 0.5), parent=r)


def prop_portal(r, color, rnd):
    prim("torus", "ring", (0, 0, 2), (1, 1, 1), (math.radians(90), 0, 0), material=mat(color or "#8a5cff", 0.2, emit=6), parent=r,
         major_radius=1.8, minor_radius=0.15)
    prim("cyl", "veil", (0, 0, 2), (1.7, 1.7, 0.01), (math.radians(90), 0, 0), material=mat(color or "#8a5cff", 0.1, emit=2.5), parent=r, vertices=48)


def prop_campfire(r, color, rnd):
    for i in range(5):
        a = i / 5 * math.tau
        prim("cyl", "log", (0.25 * math.cos(a), 0.25 * math.sin(a), 0.12), (0.07, 0.07, 0.4), (math.radians(70), 0, a), material=mat("#4a2e1c", 0.9), parent=r)
    prim("cone", "flame", (0, 0, 0.45), (0.25, 0.25, 0.45), material=mat("#ff8a2a", 0.3, emit=20), parent=r)
    ld = bpy.data.lights.new("fire", "POINT")
    ld.color, ld.energy = rgba("#ff9a40")[:3], 400
    link(bpy.data.objects.new("fire_light", ld), r).location = (0, 0, 0.8)


def prop_stars(r, color, rnd):
    m = mat("#ffffff", 0.2, emit=20)
    for i in range(60):
        a, e = rnd.uniform(0, math.tau), rnd.uniform(0.15, 1.2)
        d = 70
        prim("ico", "star", (d * math.cos(e) * math.cos(a), d * math.cos(e) * math.sin(a), d * math.sin(e)), (0.12, 0.12, 0.12),
             material=m, parent=r, subdivisions=1, smooth=False)


PROPS = {
    "tree": prop_tree, "pine": prop_pine, "rock": prop_rock, "house": prop_house, "building": prop_building, "lamp": prop_lamp,
    "crystal": prop_crystal, "mountain": prop_mountain, "cloud": prop_cloud, "planet": prop_planet, "table": prop_table,
    "bench": prop_bench, "fence": prop_fence, "pillar": prop_pillar, "tower": prop_tower, "box": prop_box, "sphere": prop_sphere,
    "cylinder": prop_cylinder, "flower": prop_flower, "mushroom": prop_mushroom, "portal": prop_portal, "campfire": prop_campfire,
    "stars": prop_stars,
}


# ============================================================================ characters
def _limb(name, parent, pivot, length, radius, material):
    """A pivot empty (shoulder/hip) with a rounded limb hanging down from it."""
    p = empty(name, pivot, parent)
    prim("cyl", name + "_mesh", (0, 0, -length / 2), (radius, radius, length / 2), material=material, parent=p)
    prim("sphere", name + "_end", (0, 0, -length), (radius * 1.15,) * 3, material=material, parent=p)
    return p


def _eyes(parent, z, y, spread, size, color="#111318", glow=0.0):
    m = mat(color, 0.2, emit=glow) if glow else mat(color, 0.15)
    white = mat("#ffffff", 0.3)
    for x in (-spread, spread):
        if not glow:
            prim("sphere", "eye_white", (x, y, z), (size * 1.35,) * 3, material=white, parent=parent)
        prim("sphere", "pupil", (x, y + size * 0.55, z), (size,) * 3, material=m, parent=parent)


def char_humanoid(r, color, skin="#f0c29a", robot=False):
    body = mat(color or "#3a6fd8", 0.5, 0.6 if robot else 0.0)
    skin_m = mat("#c9ced6", 0.35, 0.8) if robot else mat(skin, 0.55)
    torso = empty("torso", (0, 0, 0.95), r)
    if robot:
        bevel(prim("cube", "chest", (0, 0, 0.3), (0.3, 0.2, 0.33), material=body, parent=torso, smooth=False), 0.06)
        bevel(prim("cube", "head", (0, 0, 0.88), (0.22, 0.2, 0.2), material=skin_m, parent=torso, smooth=False), 0.05)
        prim("cube", "visor", (0, 0.2, 0.9), (0.17, 0.02, 0.05), material=mat("#5ff0ff", 0.2, emit=8), parent=torso, smooth=False)
    else:
        prim("sphere", "chest", (0, 0, 0.3), (0.28, 0.2, 0.38), material=body, parent=torso)
        prim("sphere", "head", (0, 0, 0.88), (0.21, 0.21, 0.23), material=skin_m, parent=torso)
        prim("sphere", "hair", (0, -0.03, 0.98), (0.22, 0.22, 0.17), material=mat("#2b1d14", 0.7), parent=torso)
        _eyes(torso, 0.9, 0.17, 0.075, 0.03)
    limbs = mat("#2b2f3a", 0.6, 0.5) if robot else body
    _limb("arm_L", torso, (-0.36, 0, 0.55), 0.55, 0.07, skin_m if not robot else limbs)
    _limb("arm_R", torso, (0.36, 0, 0.55), 0.55, 0.07, skin_m if not robot else limbs)
    _limb("leg_L", r, (-0.13, 0, 0.88), 0.8, 0.09, mat("#2a2d36", 0.7) if not robot else limbs)
    _limb("leg_R", r, (0.13, 0, 0.88), 0.8, 0.09, mat("#2a2d36", 0.7) if not robot else limbs)
    return 1.85


def char_robot(r, color, **_):
    return char_humanoid(r, color or "#d0d6e0", robot=True)


def char_blob(r, color, **_):
    body = empty("torso", (0, 0, 0), r)
    prim("sphere", "body", (0, 0, 0.55), (0.6, 0.6, 0.55), material=mat(color or "#58d68d", 0.3), parent=body)
    _eyes(body, 0.75, 0.45, 0.17, 0.06)
    return 1.1


def char_bird(r, color, **_):
    torso = empty("torso", (0, 0, 0.5), r)
    m = mat(color or "#3a8ee0", 0.5)
    prim("sphere", "body", (0, 0, 0), (0.22, 0.38, 0.22), material=m, parent=torso)
    prim("sphere", "head", (0, 0.36, 0.16), (0.15, 0.15, 0.15), material=m, parent=torso)
    prim("cone", "beak", (0, 0.53, 0.15), (0.05, 0.05, 0.1), (math.radians(-90), 0, 0), material=mat("#f5a623", 0.4), parent=torso)
    _eyes(torso, 0.22, 0.47, 0.07, 0.025)
    for side, name in ((-1, "arm_L"), (1, "arm_R")):
        p = empty(name, (side * 0.18, 0, 0.05), torso)
        prim("cube", "wing", (side * 0.4, 0, 0), (0.4, 0.2, 0.02), material=m, parent=p, smooth=False)
    return 0.8


def char_drone(r, color, **_):
    torso = empty("torso", (0, 0, 1.2), r)
    m = mat(color or "#2b2f3a", 0.4, 0.7)
    bevel(prim("cube", "core", (0, 0, 0), (0.25, 0.25, 0.08), material=m, parent=torso, smooth=False), 0.03)
    led = mat("#40f0ff", 0.2, emit=10)
    prim("cube", "led", (0, 0.26, 0), (0.12, 0.01, 0.02), material=led, parent=torso, smooth=False)
    for i, (x, y) in enumerate(((-1, -1), (1, -1), (-1, 1), (1, 1))):
        prim("cube", "arm", (x * 0.25, y * 0.25, 0), (0.25, 0.03, 0.03), (0, 0, math.radians(45 * x * y)), material=m, parent=torso, smooth=False)
        rotor = empty(f"rotor_{i}", (x * 0.45, y * 0.45, 0.06), torso)
        prim("cube", "blade", (0, 0, 0), (0.2, 0.02, 0.005), material=mat("#111111", 0.5), parent=rotor, smooth=False)
    return 0.4


def char_spaceship(r, color, **_):
    torso = empty("torso", (0, 0, 2.0), r)
    m = mat(color or "#c8ced8", 0.3, 0.8)
    prim("cone", "hull", (0, 0.4, 0), (0.7, 0.7, 2.2), (math.radians(-90), 0, 0), material=m, parent=torso, vertices=16)
    prim("sphere", "cockpit", (0, 0.9, 0.35), (0.3, 0.6, 0.25), material=mat("#5fd0ff", 0.05, 0.2, emit=1.0), parent=torso)
    for side in (-1, 1):
        prim("cube", "wing", (side * 1.3, -0.6, 0), (1.0, 0.6, 0.05), (0, 0, side * -0.3), material=m, parent=torso, smooth=False)
    prim("cyl", "engine", (0, -1.9, 0), (0.35, 0.35, 0.15), (math.radians(90), 0, 0), material=mat("#5fd0ff", 0.2, emit=25), parent=torso)
    return 1.2


def char_car(r, color, **_):
    torso = empty("torso", (0, 0, 0), r)
    m = mat(color or "#d83a3a", 0.25, 0.6)
    bevel(prim("cube", "body", (0, 0, 0.55), (0.85, 1.9, 0.3), material=m, parent=torso, smooth=False), 0.12)
    bevel(prim("cube", "cabin", (0, -0.2, 1.0), (0.75, 1.0, 0.25), material=mat("#1a2230", 0.1, 0.3), parent=torso, smooth=False), 0.12)
    for x in (-0.85, 0.85):
        for y in (-1.25, 1.25):
            w = empty(f"wheel_{x}_{y}", (x, y, 0.35), torso)
            prim("cyl", "tire", (0, 0, 0), (0.35, 0.35, 0.12), (0, math.radians(90), 0), material=mat("#151515", 0.8), parent=w)
    for x in (-0.55, 0.55):
        prim("cube", "headlight", (x, 1.9, 0.6), (0.18, 0.02, 0.07), material=mat("#fff4d0", 0.2, emit=15), parent=torso, smooth=False)
    return 1.3


def char_ball(r, color, **_):
    torso = empty("torso", (0, 0, 0), r)
    prim("sphere", "ball", (0, 0, 0.5), (0.5, 0.5, 0.5), material=mat(color or "#ff7a2a", 0.35), parent=torso)
    return 1.0


def char_fish(r, color, **_):
    torso = empty("torso", (0, 0, 1.2), r)
    m = mat(color or "#ff9a2a", 0.3)
    prim("sphere", "body", (0, 0, 0), (0.18, 0.45, 0.28), material=m, parent=torso)
    tail = empty("arm_L", (0, -0.42, 0), torso)
    prim("cone", "tail", (0, -0.15, 0), (0.22, 0.22, 0.18), (math.radians(90), 0, 0), material=m, parent=tail, vertices=3, smooth=False)
    _eyes(torso, 0.08, 0.3, 0.12, 0.035)
    return 0.6


def char_quadruped(r, color, **_):
    m = mat(color or "#c8894a", 0.7)
    torso = empty("torso", (0, 0, 0.55), r)
    prim("sphere", "body", (0, 0, 0), (0.25, 0.5, 0.25), material=m, parent=torso)
    prim("sphere", "head", (0, 0.55, 0.22), (0.2, 0.22, 0.19), material=m, parent=torso)
    for x in (-0.1, 0.1):
        prim("cone", "ear", (x, 0.55, 0.42), (0.07, 0.07, 0.1), material=m, parent=torso)
    _eyes(torso, 0.27, 0.74, 0.08, 0.03)
    tail = empty("tail", (0, -0.48, 0.1), torso)
    prim("cyl", "tailm", (0, -0.15, 0.1), (0.04, 0.04, 0.18), (math.radians(-60), 0, 0), material=m, parent=tail)
    for name, (x, y) in (("leg_L", (-0.14, 0.3)), ("leg_R", (0.14, 0.3)), ("arm_L", (-0.14, -0.3)), ("arm_R", (0.14, -0.3))):
        _limb(name, r, (x, y, 0.45), 0.4, 0.06, m)
    return 0.95


CHARS = {
    "humanoid": char_humanoid, "robot": char_robot, "blob": char_blob, "bird": char_bird, "drone": char_drone,
    "spaceship": char_spaceship, "car": char_car, "ball": char_ball, "fish": char_fish, "animal": char_quadruped,
}
FLYERS = {"bird", "drone", "spaceship", "fish"}


# ============================================================================ job: set
def build_set(job: dict) -> None:
    clear_scene()
    setup_render()
    s = job["set"]
    rnd = random.Random(job.get("seed", 7))
    mood = s.get("mood", "day")
    setup_world(s.get("world") or mood, float(s.get("fog", 0)))
    setup_lights(mood, (0, 0, 1.2))
    setup_ground(s.get("ground", "grass"))
    for i, p in enumerate(s.get("props", [])):
        fn = PROPS.get(p.get("kind"))
        if not fn:
            continue
        r = _root(f"prop_{i}_{p.get('name') or p['kind']}", p["at"], float(p.get("scale", 1.0)), math.radians(p.get("yaw", rnd.uniform(0, 360))))
        r["jarvis_name"] = p.get("name") or p["kind"]
        fn(r, p.get("color"), rnd)
    for c in s.get("characters", []):
        kind = c.get("kind", "humanoid")
        r = empty(f"char_{c['name']}", tuple(c.get("at", (0, 0))) + (0.0,))
        r["jarvis_kind"] = kind
        r["jarvis_name"] = c["name"]
        sc = float(c.get("scale", 1.0))
        r.scale = (sc, sc, sc)
        r.rotation_euler.z = math.radians(c.get("facing", 0))
        h = CHARS.get(kind, char_humanoid)(r, c.get("color"), skin=c.get("skin", "#f0c29a"))
        r["jarvis_height"] = h * sc
    cam_d = bpy.data.cameras.new("Camera")
    cam = link(bpy.data.objects.new("Camera", cam_d))
    bpy.context.scene.camera = cam
    bpy.ops.wm.save_as_mainfile(filepath=job["out"])
    print("JARVIS_OK", json.dumps({"saved": job["out"]}))


# ============================================================================ job: shot
def find_char(name: str):
    return bpy.data.objects.get(f"char_{name}")


def find_any(name: str):
    ob = find_char(name)
    if ob:
        return ob
    for o in bpy.data.objects:
        if o.get("jarvis_name") == name and o.parent is None:
            return o
    return None


def key(ob, path: str, frame: int) -> None:
    ob.keyframe_insert(path, frame=frame)


def kid(root, name):
    for o in root.children_recursive:
        if o.name.split(".")[0] == name:
            return o
    return None


def animate_action(a: dict, f0: int, f1: int) -> None:
    r = find_char(a["who"])
    if not r:
        return
    kind = r.get("jarvis_kind", "humanoid")
    do = a.get("do", "idle")
    p0, p1 = Vector(a.get("from", r.location[:])), Vector(a.get("to", a.get("from", r.location[:])))
    yaw0 = math.radians(a.get("yaw0", math.degrees(r.rotation_euler.z)))
    yaw1 = math.radians(a.get("yaw1", math.degrees(yaw0)))
    torso = kid(r, "torso")
    legs = [kid(r, "leg_L"), kid(r, "leg_R")]
    arms = [kid(r, "arm_L"), kid(r, "arm_R")]
    n = max(1, f1 - f0)
    flying = kind in FLYERS
    base_z = p0.z if p0.z else (1.5 if kind in ("bird",) and do in ("fly", "hover") else 0.0)
    cadence = {"run": 0.33, "walk": 0.55, "drive": 0.0}.get(do, 0.55)
    step = 2 if do in ("walk", "run", "dance", "wave", "celebrate", "fly", "hover", "swim") else 4
    t_turn = 0.25 if do in ("walk", "run", "fly", "drive", "swim") else 1.0
    for f in list(range(f0, f1 + 1, step)) + [f1]:
        t = (f - f0) / n
        sec = (f - f0) / FPS
        e = smooth01(t)
        pos = p0.lerp(p1, e if do not in ("walk", "run", "drive", "swim") else min(1.0, t))
        z = base_z
        yaw = yaw0 + (yaw1 - yaw0) * smooth01(t / t_turn)
        if do in ("walk", "run") and kind not in FLYERS:
            sw = math.sin(sec / cadence * math.pi)
            amp = 0.55 if do == "run" else 0.38
            for lg, s in zip(legs, (1, -1)):
                if lg:
                    lg.rotation_euler.x = s * sw * amp
                    key(lg, "rotation_euler", f)
            for ar, s in zip(arms, (-1, 1)):
                if ar:
                    ar.rotation_euler.x = s * sw * amp * 0.9
                    key(ar, "rotation_euler", f)
            if torso:
                torso.location.z = torso.location.z if f != f0 else torso.location.z
            z += abs(sw) * (0.06 if do == "run" else 0.03)
            if kind in ("blob", "ball"):
                z += abs(math.sin(sec * 5)) * 0.4
        elif do == "jump":
            z += 4 * 1.2 * t * (1 - t)
            if torso and kind in ("blob",):
                torso.scale = (1 + 0.15 * math.cos(t * math.tau), 1 + 0.15 * math.cos(t * math.tau), 1 - 0.15 * math.cos(t * math.tau))
                key(torso, "scale", f)
            for ar in arms:
                if ar:
                    ar.rotation_euler.y = (2.6 if ar.name.startswith("arm_L") else -2.6) * math.sin(t * math.pi)
                    key(ar, "rotation_euler", f)
        elif do in ("fly", "hover", "swim"):
            z = max(base_z, 1.2) + (p1.z - p0.z) * e + 0.15 * math.sin(sec * 3)
            for ar, s in zip(arms, (1, -1)):
                if ar and kind == "bird":
                    ar.rotation_euler.y = s * 0.7 * math.sin(sec * 18)
                    key(ar, "rotation_euler", f)
                elif ar and kind == "fish":
                    ar.rotation_euler.z = 0.5 * math.sin(sec * 10)
                    key(ar, "rotation_euler", f)
            if kind == "drone":
                for i in range(4):
                    rt = kid(r, f"rotor_{i}")
                    if rt:
                        rt.rotation_euler.z = sec * 60 * (1 if i % 2 else -1)
                        key(rt, "rotation_euler", f)
        elif do == "drive":
            for w in [o for o in r.children_recursive if o.name.startswith("wheel_")]:
                w.rotation_euler.x = -((pos - p0).length / 0.35)
                key(w, "rotation_euler", f)
        elif do == "wave":
            ar = arms[1]
            if ar:
                ar.rotation_euler = (0, -2.5 if kind not in FLYERS else -0.8, 0.35 * math.sin(sec * 9))
                key(ar, "rotation_euler", f)
        elif do == "celebrate":
            z += abs(math.sin(sec * 6)) * 0.35
            for ar, s in zip(arms, (1, -1)):
                if ar:
                    ar.rotation_euler = (0, s * 2.7, 0.2 * math.sin(sec * 10))
                    key(ar, "rotation_euler", f)
        elif do == "dance":
            yaw += 0.6 * math.sin(sec * 4)
            z += abs(math.sin(sec * 8)) * 0.12
            for ar, s in zip(arms, (1, -1)):
                if ar:
                    ar.rotation_euler = (0.5 * math.sin(sec * 8), s * (1.4 + 0.6 * math.sin(sec * 8 + s)), 0)
                    key(ar, "rotation_euler", f)
        elif do == "spin":
            yaw = yaw0 + math.tau * e
        elif do == "fall":
            r.rotation_euler.x = -1.45 * smooth01(t * 1.6)
            key(r, "rotation_euler", f)
        elif do in ("appear", "vanish"):
            s0 = float(r.get("base_scale", r.scale.x))
            k = e if do == "appear" else 1 - e
            r.scale = (max(0.001, s0 * k),) * 3
            key(r, "scale", f)
        elif do == "look":
            pass
        else:  # idle: breathing
            if torso:
                torso.scale.z = 1 + 0.015 * math.sin(sec * 2.5)
                key(torso, "scale", f)
            if flying:
                z = max(base_z, 1.2) + 0.12 * math.sin(sec * 2.5)
        r.location = (pos.x, pos.y, z)
        r.rotation_euler.z = yaw
        key(r, "location", f)
        if do != "fall":
            key(r, "rotation_euler", f)


SIZES = {"extreme_wide": 9.0, "wide": 3.6, "full": 1.35, "medium": 0.62, "close": 0.32, "extreme_close": 0.14}
AIM = {"extreme_wide": 0.45, "wide": 0.5, "full": 0.55, "medium": 0.72, "close": 0.86, "extreme_close": 0.9}
ELEV = {"eye": 2, "low": -14, "high": 28, "overhead": 72, "dutch": 4, "worm": -30}
SIDES = {"front": 0, "front_left": 35, "left": 90, "back_left": 145, "back": 180, "back_right": -145, "right": -90, "front_right": -35}


def subject_point(r, frac: float) -> Vector:
    bpy.context.view_layer.update()
    h = float(r.get("jarvis_height", 1.8)) if r.get("jarvis_height") else 1.8
    kind = r.get("jarvis_kind", "")
    if kind in FLYERS or kind == "prop":
        return r.matrix_world.translation + Vector((0, 0, (h * 0.5 if kind != "prop" else 1.2)))
    return r.matrix_world.translation + Vector((0, 0, h * frac))


def setup_camera(shot: dict, f0: int, f1: int) -> None:
    sc = bpy.context.scene
    cam = sc.camera or link(bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera")))
    sc.camera = cam
    cam.constraints.clear()
    cd = cam.data
    cd.sensor_width = 36
    lens = float(shot.get("lens", 35))
    cd.lens = lens
    cd.clip_end = 1000
    subj = find_any(shot.get("subject", "")) or next((o for o in bpy.data.objects if o.name.startswith("char_")), None)
    size = shot.get("size", "medium")
    vis = SIZES.get(size, 0.62)
    h = float(subj.get("jarvis_height", 1.8)) if subj is not None and subj.get("jarvis_height") else 2.0
    vfov = 2 * math.atan((36 * 9 / 16) / 2 / lens)
    dist = (vis * h) / 2 / math.tan(vfov / 2) + 0.3
    elev = math.radians(ELEV.get(shot.get("angle", "eye"), 2))
    move, amt = shot.get("move", "static"), max(0.15, min(1.0, float(shot.get("amount", 0.5))))
    aim_e = empty("CAM_aim", (0, 0, 0))
    if subj is not None:
        sc.frame_set(f0)
        facing = subj.matrix_world.to_euler().z
    else:
        facing = 0.0
    az0 = facing + math.radians(SIDES.get(shot.get("side", "front_left"), 35))
    az1 = az0 + {"orbit_left": 1, "orbit_right": -1}.get(move, 0) * math.radians(70 * amt)
    rng = random.Random(f0)
    n = max(1, f1 - f0)
    start_pt = subject_point(subj, AIM.get(size, 0.6)) if subj is not None else Vector((0, 0, 1))
    prev = None
    for f in list(range(f0, f1 + 1, 2)) + [f1]:
        t = smooth01((f - f0) / n)
        sc.frame_set(f)
        pt = subject_point(subj, AIM.get(size, 0.6)) if subj is not None else Vector((0, 0, 1))
        anchor = pt if move in ("follow", "orbit_left", "orbit_right", "push_in", "pull_out", "dolly_zoom", "handheld", "static", "crane_up", "crane_down") else start_pt
        d = dist
        lens_f = lens
        if move == "push_in":
            d = dist * (1 - 0.45 * amt * t)
        elif move == "pull_out":
            d = dist * (1 + 1.4 * amt * t)
        elif move == "dolly_zoom":
            d = dist * (1 + 1.0 * amt * t)
            lens_f = lens * d / dist
        az = az0 + (az1 - az0) * t
        el = elev
        if move == "crane_up":
            el = elev + math.radians(35 * amt) * t
        elif move == "crane_down":
            el = elev + math.radians(35 * amt) * (1 - t)
        off = Vector((-math.sin(az) * math.cos(el), math.cos(az) * math.cos(el), math.sin(el))) * d
        cam_pos = anchor + off
        aim = Vector(pt)
        side_v = Vector((math.cos(az), math.sin(az), 0))
        if move in ("truck_left", "truck_right"):
            s = (1 if move == "truck_right" else -1) * dist * 0.7 * amt * (t - 0.5)
            cam_pos = start_pt + off + side_v * s
            aim = start_pt + side_v * s * 0.6 + (pt - start_pt) * 0.5
        elif move in ("pan_left", "pan_right"):
            cam_pos = start_pt + off
            ang = (1 if move == "pan_left" else -1) * math.radians(28 * amt) * (t - 0.3)
            v = start_pt - cam_pos
            v.rotate(Euler((0, 0, ang)))
            aim = cam_pos + v
        elif move in ("tilt_up", "tilt_down"):
            cam_pos = start_pt + off
            aim = start_pt + Vector((0, 0, (1 if move == "tilt_up" else -1) * h * 0.8 * amt * (t - 0.5)))
        if move == "handheld" or shot.get("handheld"):
            j = 0.03 + 0.05 * amt
            cam_pos += Vector((rng.uniform(-j, j), rng.uniform(-j, j), rng.uniform(-j, j)))
            aim += Vector((rng.uniform(-j, j), rng.uniform(-j, j), rng.uniform(-j, j)) ) * 0.5
        cam_pos.z = max(cam_pos.z, 0.25)
        q = (aim - cam_pos).to_track_quat("-Z", "Y")
        if shot.get("angle") == "dutch":
            q = q @ Quaternion((0, 0, 1), math.radians(12))
        eul = q.to_euler("XYZ", prev) if prev else q.to_euler("XYZ")
        prev = eul
        cam.location, cam.rotation_euler = cam_pos, eul
        aim_e.location = aim
        cd.lens = lens_f
        key(cam, "location", f)
        key(cam, "rotation_euler", f)
        key(aim_e, "location", f)
        cd.keyframe_insert("lens", frame=f)
    if size in ("medium", "close", "extreme_close") and subj is not None:
        cd.dof.use_dof = True
        cd.dof.focus_object = aim_e
        cd.dof.aperture_fstop = 2.0 if size != "medium" else 2.8


def boost_light(factor: float) -> None:
    for ob in bpy.data.objects:
        if ob.type == "LIGHT" and ob.name.startswith("LGT_"):
            ob.data.energy *= factor
    w = bpy.context.scene.world
    if w and w.node_tree:
        bg = w.node_tree.nodes.get("Background")
        if bg:
            bg.inputs["Strength"].default_value *= max(1.0, factor * 0.8)


def build_shot(job: dict) -> None:
    sc = bpy.context.scene
    shot = job["shot"]
    frames = max(24, int(round(float(shot.get("seconds", 4)) * FPS)))
    f0, f1 = 1, frames
    sc.frame_start, sc.frame_end = f0, f1
    for ob in bpy.data.objects:  # characters' starting state for this shot (continuity from the planner)
        if ob.name.startswith("char_"):
            ob["base_scale"] = ob.scale.x
    for st in shot.get("start", []):
        r = find_char(st["who"])
        if r:
            r.location = (st["at"][0], st["at"][1], st["at"][2] if len(st["at"]) > 2 else 0.0)
            r.rotation_euler.z = math.radians(st.get("yaw", 0))
            if st.get("hidden"):
                r.scale = (0.001,) * 3
    animated = set()
    for a in shot.get("actions", []):
        a0 = f0 + int(n_frac(a.get("start", 0)) * (f1 - f0))
        a1 = f0 + int(n_frac(a.get("end", 1)) * (f1 - f0))
        animate_action(a, a0, max(a0 + 6, a1))
        animated.add(a["who"])
    for ob in bpy.data.objects:
        if ob.name.startswith("char_") and ob["jarvis_name"] not in animated:
            animate_action({"who": ob["jarvis_name"], "do": "idle", "from": ob.location[:], "to": ob.location[:],
                            "yaw0": math.degrees(ob.rotation_euler.z)}, f0, f1)
    if shot.get("light_boost"):
        boost_light(float(shot["light_boost"]))
    setup_camera(shot, f0, f1)
    if job.get("preview"):
        setup_render(640, 360, 12)
        out = {}
        for tag, frac in (("mid", 0.5), ("end", 0.95)):
            sc.frame_set(f0 + int(frac * (f1 - f0)))
            sc.render.filepath = f"{job['out']}_{tag}.png"
            sc.render.image_settings.file_format = "PNG"
            bpy.ops.render.render(write_still=True)
            out[tag] = sc.render.filepath
        print("JARVIS_OK", json.dumps(out))
        return
    setup_render(job.get("width", 1280), job.get("height", 720), job.get("samples", 32))
    render_video(job["out"] + ".mp4")
    if job.get("save_blend"):
        bpy.ops.wm.save_as_mainfile(filepath=job["out"] + ".blend", copy=True)
    print("JARVIS_OK", json.dumps({"video": job["out"] + ".mp4"}))


def n_frac(v) -> float:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def render_video(path: str) -> None:
    sc = bpy.context.scene
    img = sc.render.image_settings
    try:
        img.media_type = "VIDEO"
    except Exception:
        pass
    img.file_format = "FFMPEG"
    sc.render.ffmpeg.format = "MPEG4"
    sc.render.ffmpeg.codec = "H264"
    try:
        sc.render.ffmpeg.constant_rate_factor = "HIGH"
    except Exception:
        pass
    sc.render.filepath = path
    bpy.ops.render.render(animation=True)


# ============================================================================ job: title
def build_title(job: dict) -> None:
    clear_scene()
    setup_render(job.get("width", 1280), job.get("height", 720), 24)
    setup_world("studio")
    sc = bpy.context.scene
    frames = int(float(job.get("seconds", 3)) * FPS)
    sc.frame_start, sc.frame_end = 1, frames
    w = sc.world.node_tree.nodes.get("Background")
    w.inputs["Color"].default_value = (0.005, 0.006, 0.01, 1)
    curve = bpy.data.curves.new("title", "FONT")
    curve.body = job.get("text", "")[:60]
    curve.align_x, curve.align_y = "CENTER", "CENTER"
    curve.size, curve.extrude, curve.bevel_depth = 0.9, 0.06, 0.01
    t = link(bpy.data.objects.new("Title", curve))
    t.rotation_euler.x = math.radians(90)
    t.data.materials.append(mat(job.get("color", "#e8f4ff"), 0.3, 0.6, emit=0.6))
    if job.get("subtitle"):
        c2 = bpy.data.curves.new("sub", "FONT")
        c2.body, c2.align_x, c2.size = job["subtitle"][:90], "CENTER", 0.28
        s = link(bpy.data.objects.new("Subtitle", c2))
        s.rotation_euler.x = math.radians(90)
        s.location = (0, 0, -1.0)
        s.data.materials.append(mat("#9fb3c8", 0.5, emit=0.3))
    dims = t.dimensions.x or 6
    if dims > 9:
        t.scale = (9 / dims,) * 3
    setup_lights("studio", (0, 0, 0))
    cam = link(bpy.data.objects.new("Camera", bpy.data.cameras.new("Camera")))
    sc.camera = cam
    cam.data.lens = 50
    cam.rotation_euler = (math.radians(90), 0, 0)
    for f, y in ((1, -12.5), (frames, -11.2)):
        cam.location = (0, y, 0)
        key(cam, "location", f)
    t.data.materials[0].node_tree.nodes.get("Principled BSDF").inputs["Alpha"].default_value = 1.0
    render_video(job["out"])
    print("JARVIS_OK", json.dumps({"video": job["out"]}))


# ============================================================================ job: edit
def build_edit(job: dict) -> None:
    clear_scene()
    sc = bpy.context.scene
    setup_render(job.get("width", 1280), job.get("height", 720), 1)
    se = sc.sequence_editor_create()
    strips = getattr(se, "strips", None) or se.sequences
    frame = 1
    for i, path in enumerate(job["clips"]):
        s = strips.new_movie(name=f"clip{i}", filepath=path, channel=1, frame_start=frame)
        frame = s.frame_final_end
    sc.frame_start, sc.frame_end = 1, frame - 1
    try:
        sc.render.use_sequencer = True
    except Exception:
        pass
    render_video(job["out"])
    print("JARVIS_OK", json.dumps({"video": job["out"], "frames": frame - 1}))


def main() -> None:
    job = json.loads(open(sys.argv[sys.argv.index("--") + 1], encoding="utf-8").read())
    try:
        {"set": build_set, "shot": build_shot, "title": build_title, "edit": build_edit}[job["kind"]](job)
    except Exception:
        traceback.print_exc()
        print("JARVIS_FAIL", traceback.format_exc().splitlines()[-1])
        sys.exit(1)


main()
