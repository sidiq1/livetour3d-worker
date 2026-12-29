"""Headless Blender parametric builder & 1:1 fidelity converter executed by worker_core.py."""
import argparse
import json
import sys
from pathlib import Path
import bpy


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    p = argparse.ArgumentParser()
    p.add_argument("--mode", required=True)
    p.add_argument("--payload", required=True)
    p.add_argument("--out-blend", required=True)
    p.add_argument("--out-glb", required=True)
    p.add_argument("--input-file", default="")
    p.add_argument("--texture-mode", choices=["downscale", "original"], default="downscale")
    return p.parse_args(argv)


def prepare_materials_for_web_fidelity():
    """
    Ensure every material exports as doubleSided (use_backface_culling=False)
    and preserves glass/alpha transparency without merging any objects or altering names.
    """
    for mat in bpy.data.materials:
        try:
            mat.use_backface_culling = False
        except Exception:
            pass


def export_glb_safe(out_glb: str):
    prepare_materials_for_web_fidelity()
    # Disable Draco so output GLB loads natively in 100% of browsers & mobile Safari without external WASM decoders.
    # Preserve full scene hierarchy, object names, materials, and UVs (zero destructive merging).
    bpy.ops.export_scene.gltf(
        filepath=out_glb,
        export_format="GLB",
        export_draco_mesh_compression_enable=False,
        export_materials="EXPORT",
        export_extras=True,
        export_yup=True,
    )


def convert_existing_file(input_path: Path, out_glb: str):
    ext = input_path.suffix.lower()
    if ext == ".blend":
        bpy.ops.wm.open_mainfile(filepath=str(input_path))
    else:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        if ext in {".glb", ".gltf"}:
            bpy.ops.import_scene.gltf(filepath=str(input_path))
        elif ext == ".obj":
            bpy.ops.wm.obj_import(filepath=str(input_path))
        elif ext == ".fbx":
            bpy.ops.import_scene.fbx(filepath=str(input_path))
        elif ext == ".stl":
            bpy.ops.wm.stl_import(filepath=str(input_path))
        else:
            raise RuntimeError(f"Format {ext} belum didukung oleh Blender worker.")

    export_glb_safe(out_glb)


def build_from_floorplan(payload_path: str, out_blend: str, out_glb: str, mode: str):
    with open(payload_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    spec = data.get("spec", {})
    meta = spec.get("projectMeta", {})
    lot_w = float(meta.get("lotWidthM", 10.0))
    lot_d = float(meta.get("lotDepthM", 15.0))

    bpy.ops.wm.read_factory_settings(use_empty=True)

    # Lot slab
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.0, -0.1))
    slab = bpy.context.active_object
    slab.name = "Ground_Lot_Slab"
    slab.scale = (lot_w, lot_d, 0.2)

    for floor in spec.get("floors", []):
        z0 = float(floor.get("elevationM", 0.0))
        h = float(floor.get("ceilingHeightM", 3.2))
        for rm in floor.get("rooms", []):
            w = float(rm.get("w", 3.0))
            d = float(rm.get("d", 3.0))
            x = float(rm.get("x", 0.0)) + w / 2.0 - lot_w / 2.0
            y = float(rm.get("y", 0.0)) + d / 2.0 - lot_d / 2.0
            bpy.ops.mesh.primitive_cube_add(size=1.0, location=(x, y, z0 + h / 2.0))
            box = bpy.context.active_object
            box.name = f"Wall_{rm.get('id', 'Room')}"
            box.scale = (w, d, h)

    bpy.ops.wm.save_as_mainfile(filepath=out_blend)
    if mode != "export_blend":
        export_glb_safe(out_glb)


def main():
    args = parse_args()
    if args.mode == "convert_upload_to_glb" and args.input_file:
        convert_existing_file(Path(args.input_file), args.out_glb)
    else:
        build_from_floorplan(args.payload, args.out_blend, args.out_glb, args.mode)


if __name__ == "__main__":
    main()
