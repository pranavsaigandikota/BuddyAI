"""Run inside Blender: blender -b --factory-startup -P scripts/blender_probe.py -- <out_dir>"""
import sys
import time

import bpy

out = sys.argv[sys.argv.index("--") + 1]
print("VERSION", bpy.app.version_string)
sc = bpy.context.scene
print("ENGINES", [e.identifier for e in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items])
sc.render.engine = "BLENDER_EEVEE"
print("VIEW_TRANSFORMS", [v.identifier for v in bpy.types.ColorManagedViewSettings.bl_rna.properties["view_transform"].enum_items][:8])
img = sc.render.image_settings
print("IMG_PROPS", [p.identifier for p in img.bl_rna.properties][:30])
sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 640, 360, 100
sc.eevee.taa_render_samples = 16
sc.render.filepath = out + "/probe.png"
t = time.time()
bpy.ops.render.render(write_still=True)
print("STILL_S", round(time.time() - t, 2))
try:
    img.media_type = "VIDEO"
except Exception as e:
    print("NO_MEDIA_TYPE", e)
img.file_format = "FFMPEG"
sc.render.ffmpeg.format = "MPEG4"
sc.render.ffmpeg.codec = "H264"
sc.frame_start, sc.frame_end = 1, 12
ob = bpy.data.objects["Cube"]
ob.rotation_euler.z = 0
ob.keyframe_insert("rotation_euler", frame=1)
ob.rotation_euler.z = 1.5
ob.keyframe_insert("rotation_euler", frame=12)
sc.render.filepath = out + "/probe.mp4"
t = time.time()
bpy.ops.render.render(animation=True)
print("ANIM_S", round(time.time() - t, 2))
