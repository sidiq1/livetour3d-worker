"""
Clean-room SketchUp (.skp) -> Web-Ready GLB converter & glTF 2.0 texture/material optimizer.
Uses MIT-licensed `openskp` (supports SketchUp 4..2026 including modern VFF 2024+)
and Pillow for crisp 1024px-2048px texture downscaling while preserving 1:1 component
hierarchy, original node/layer names, glass transparency, and doubleSided faces.
"""
import argparse
import io
import json
import re
import struct
from pathlib import Path
from PIL import Image

GLASS_OR_WATER_RE = re.compile(
    r"(glass|kaca|verre|vitre|water|air|kolam|pool|acrylic|akrilik|transpar|translucent|clear)",
    re.IGNORECASE,
)


def pad4(data: bytes, fill: bytes = b"\x00") -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + fill * (4 - rem)


def ensure_glb_material_fidelity(gltf: dict) -> int:
    """
    Preserves architectural visual fidelity without merging meshes or altering hierarchy:
    - Marks materials doubleSided=True so SketchUp single-plane / back-face geometry never vanishes.
    - Preserves glass/water alphaMode='BLEND' whenever alpha < 0.99 or glass/water material detected.
    """
    updated = 0
    for mat in gltf.get("materials") or []:
        if not isinstance(mat, dict):
            continue
        if mat.get("doubleSided") is not True:
            mat["doubleSided"] = True
            updated += 1

        pbr = mat.get("pbrMetallicRoughness") or {}
        bcf = pbr.get("baseColorFactor")
        alpha = float(bcf[3]) if isinstance(bcf, list) and len(bcf) == 4 else 1.0
        name = str(mat.get("name") or "")

        if alpha < 0.99 and mat.get("alphaMode") not in ("BLEND", "MASK"):
            mat["alphaMode"] = "BLEND"
            updated += 1
        elif GLASS_OR_WATER_RE.search(name) and mat.get("alphaMode") is None and alpha >= 0.99:
            # Keep glass/water transparent if source exported opaque white/blue factor without alphaMode
            if "pbrMetallicRoughness" not in mat:
                mat["pbrMetallicRoughness"] = {}
            if not isinstance(bcf, list) or len(bcf) != 4:
                mat["pbrMetallicRoughness"]["baseColorFactor"] = [0.78, 0.88, 0.94, 0.38]
                mat["alphaMode"] = "BLEND"
                updated += 1
    return updated


def optimize_glb_textures(
    input_glb: Path,
    output_glb: Path,
    texture_mode: str = "downscale",
    max_dim: int = 1024,
    jpeg_quality: int = 84,
) -> dict:
    """
    Rewrites embedded images & material fidelity flags inside a GLB binary while strictly
    preserving all nodes, meshes, component hierarchy, UVs, and names (zero destructive merging).
    - texture_mode='original': preserves embedded texture bytes untouched; ensures doubleSided & alpha fidelity.
    - texture_mode='downscale': resizes textures > max_dim (clamped 1024..2048px, never blurry 384px)
      and compresses opaque textures as crisp JPEG while keeping alpha textures as PNG.
    """
    raw = input_glb.read_bytes()
    if len(raw) < 20 or raw[:4] != b"glTF":
        raise ValueError("Input file is not a valid GLB binary.")

    # Enforce crisp architectural texture floor (1024..2048px)
    safe_max_dim = max(1024, min(2048, int(max_dim or 1024)))

    # Parse GLB chunks: header (12 bytes), JSON chunk, optional BIN chunk
    json_len, json_type = struct.unpack_from("<II", raw, 12)
    if json_type != 0x4E4F534A:  # 'JSON'
        raise ValueError("Missing GLB JSON chunk.")
    json_start = 20
    json_end = json_start + json_len
    gltf = json.loads(raw[json_start:json_end].decode("utf-8"))

    bin_data = b""
    if json_end + 8 <= len(raw):
        bin_len, bin_type = struct.unpack_from("<II", raw, json_end)
        if bin_type == 0x004E4942:  # 'BIN\0'
            bin_data = raw[json_end + 8 : json_end + 8 + bin_len]

    materials_fixed = ensure_glb_material_fidelity(gltf)

    images = gltf.get("images") or []
    buffer_views = gltf.get("bufferViews") or []

    resized_count = 0
    new_bin = bin_data

    if texture_mode == "downscale" and images and buffer_views and bin_data:
        # Map bufferView index -> list of image indices (supports shared bufferViews)
        img_bv_map: dict[int, list[int]] = {}
        for idx, img in enumerate(images):
            bv_idx = img.get("bufferView")
            if isinstance(bv_idx, int) and 0 <= bv_idx < len(buffer_views):
                img_bv_map.setdefault(bv_idx, []).append(idx)

        new_bin_parts = []
        new_offset = 0

        for bv_idx, bv in enumerate(buffer_views):
            orig_off = int(bv.get("byteOffset", 0))
            orig_len = int(bv.get("byteLength", 0))
            chunk = bin_data[orig_off : orig_off + orig_len]

            if bv_idx in img_bv_map:
                img_indices = img_bv_map[bv_idx]
                try:
                    with Image.open(io.BytesIO(chunk)) as im:
                        w, h = im.size
                        has_alpha = im.mode in ("RGBA", "LA") or (
                            im.mode == "P" and "transparency" in im.info
                        )
                        if has_alpha and im.mode in ("RGBA", "LA"):
                            alpha_extrema = im.getchannel("A").getextrema()
                            if alpha_extrema and alpha_extrema[0] >= 250:
                                has_alpha = False

                        needs_resize = max(w, h) > safe_max_dim
                        if needs_resize:
                            scale = safe_max_dim / float(max(w, h))
                            nw = max(1, int(round(w * scale)))
                            nh = max(1, int(round(h * scale)))
                            im = im.resize((nw, nh), Image.Resampling.LANCZOS)

                        out_buf = io.BytesIO()
                        if has_alpha:
                            im_rgba = im.convert("RGBA")
                            im_rgba.save(out_buf, format="PNG", optimize=True)
                            new_mime = "image/png"
                        else:
                            im_rgb = im.convert("RGB")
                            im_rgb.save(
                                out_buf,
                                format="JPEG",
                                quality=jpeg_quality,
                                optimize=True,
                            )
                            new_mime = "image/jpeg"

                        candidate = out_buf.getvalue()
                        if len(candidate) < len(chunk) or needs_resize:
                            chunk = candidate
                            for i_idx in img_indices:
                                images[i_idx]["mimeType"] = new_mime
                            resized_count += 1
                except Exception:
                    # Keep original image bytes untouched if Pillow cannot decode an exotic format
                    pass

            bv["byteOffset"] = new_offset
            bv["byteLength"] = len(chunk)
            padded = pad4(chunk, b"\x00")
            new_bin_parts.append(padded)
            new_offset += len(padded)

        new_bin = b"".join(new_bin_parts)
        if gltf.get("buffers"):
            gltf["buffers"][0]["byteLength"] = len(new_bin)
    elif materials_fixed == 0:
        if input_glb.resolve() != output_glb.resolve():
            output_glb.write_bytes(raw)
        return {
            "mode": texture_mode,
            "inputBytes": len(raw),
            "outputBytes": len(raw),
            "resizedImages": 0,
            "materialsFixed": 0,
        }

    new_json_bytes = pad4(json.dumps(gltf, separators=(",", ":")).encode("utf-8"), b" ")
    new_bin_padded = pad4(new_bin, b"\x00")
    total_len = 12 + 8 + len(new_json_bytes) + (8 + len(new_bin_padded) if new_bin_padded else 0)

    out = bytearray()
    out.extend(struct.pack("<III", 0x46546C67, 2, total_len))
    out.extend(struct.pack("<II", len(new_json_bytes), 0x4E4F534A))
    out.extend(new_json_bytes)
    if new_bin_padded:
        out.extend(struct.pack("<II", len(new_bin_padded), 0x004E4942))
        out.extend(new_bin_padded)

    output_glb.write_bytes(bytes(out))
    return {
        "mode": texture_mode,
        "inputBytes": len(raw),
        "outputBytes": len(out),
        "resizedImages": resized_count,
        "materialsFixed": materials_fixed,
    }


def convert_skp_to_glb(
    input_skp: Path,
    output_glb: Path,
    texture_mode: str = "downscale",
    max_dim: int = 1024,
) -> dict:
    import openskp
    import openskp.export.instanced_glb as iglb

    skp = openskp.SkpFile.open(str(input_skp))
    skp.parse()
    raw_glb = output_glb.with_name(f"{output_glb.stem}_raw.glb")
    try:
        iglb.export(
            skp,
            str(raw_glb),
            coordinate_system="y-up",
            units="m",
            textures=True,
        )
        stats = optimize_glb_textures(
            raw_glb,
            output_glb,
            texture_mode=texture_mode,
            max_dim=max(1024, min(2048, int(max_dim or 1024))),
        )
        return stats
    finally:
        if raw_glb.exists():
            try:
                raw_glb.unlink()
            except Exception:
                pass


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--texture-mode", choices=["downscale", "original"], default="downscale")
    p.add_argument("--max-dim", type=int, default=1024)
    args = p.parse_args()

    in_path = Path(args.input)
    out_path = Path(args.output)
    if in_path.suffix.lower() == ".skp":
        stats = convert_skp_to_glb(in_path, out_path, args.texture_mode, args.max_dim)
    else:
        stats = optimize_glb_textures(in_path, out_path, args.texture_mode, args.max_dim)
    print(json.dumps(stats), flush=True)


if __name__ == "__main__":
    main()
