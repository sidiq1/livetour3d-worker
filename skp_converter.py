"""
Clean-room SketchUp (.skp) -> Web-Ready GLB converter & glTF 2.0 texture optimizer.
Uses MIT-licensed `openskp` (supports SketchUp 4..2026 including modern VFF 2024+)
and Pillow for optional texture downscaling without requiring SketchUp or Trimble SDK.
"""
import argparse
import io
import json
import struct
from pathlib import Path
from PIL import Image


def pad4(data: bytes, fill: bytes = b"\x00") -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + fill * (4 - rem)


def optimize_glb_textures(
    input_glb: Path,
    output_glb: Path,
    texture_mode: str = "downscale",
    max_dim: int = 1024,
    jpeg_quality: int = 80,
) -> dict:
    """
    Rewrites embedded images inside a GLB binary.
    - texture_mode='original': preserves embedded textures untouched (copies directly).
    - texture_mode='downscale': resizes textures > max_dim and compresses opaque textures as JPEG.
    """
    raw = input_glb.read_bytes()
    if len(raw) < 20 or raw[:4] != b"glTF":
        raise ValueError("Input file is not a valid GLB binary.")

    if texture_mode == "original":
        if input_glb.resolve() != output_glb.resolve():
            output_glb.write_bytes(raw)
        return {"mode": "original", "inputBytes": len(raw), "outputBytes": len(raw), "resizedImages": 0}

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

    images = gltf.get("images") or []
    buffer_views = gltf.get("bufferViews") or []
    if not images or not buffer_views or not bin_data:
        if input_glb.resolve() != output_glb.resolve():
            output_glb.write_bytes(raw)
        return {"mode": "downscale", "inputBytes": len(raw), "outputBytes": len(raw), "resizedImages": 0}

    # Map bufferView index -> image index
    img_bv_map = {}
    for idx, img in enumerate(images):
        bv_idx = img.get("bufferView")
        if isinstance(bv_idx, int) and 0 <= bv_idx < len(buffer_views):
            img_bv_map[bv_idx] = idx

    new_bin_parts = []
    new_offset = 0
    resized_count = 0

    for bv_idx, bv in enumerate(buffer_views):
        orig_off = int(bv.get("byteOffset", 0))
        orig_len = int(bv.get("byteLength", 0))
        chunk = bin_data[orig_off : orig_off + orig_len]

        if bv_idx in img_bv_map:
            img_idx = img_bv_map[bv_idx]
            try:
                with Image.open(io.BytesIO(chunk)) as im:
                    w, h = im.size
                    has_alpha = im.mode in ("RGBA", "LA") or (
                        im.mode == "P" and "transparency" in im.info
                    )
                    needs_resize = max(w, h) > max_dim
                    if needs_resize:
                        scale = max_dim / float(max(w, h))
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
                        im_rgb.save(out_buf, format="JPEG", quality=jpeg_quality, optimize=True)
                        new_mime = "image/jpeg"

                    candidate = out_buf.getvalue()
                    if len(candidate) < len(chunk) or needs_resize:
                        chunk = candidate
                        images[img_idx]["mimeType"] = new_mime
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

    new_json_bytes = pad4(json.dumps(gltf, separators=(",", ":")).encode("utf-8"), b" ")
    total_len = 12 + 8 + len(new_json_bytes) + 8 + len(new_bin)

    out = bytearray()
    out.extend(struct.pack("<III", 0x46546C67, 2, total_len))
    out.extend(struct.pack("<II", len(new_json_bytes), 0x4E4F534A))
    out.extend(new_json_bytes)
    out.extend(struct.pack("<II", len(new_bin), 0x004E4942))
    out.extend(new_bin)

    output_glb.write_bytes(bytes(out))
    return {
        "mode": "downscale",
        "inputBytes": len(raw),
        "outputBytes": len(out),
        "resizedImages": resized_count,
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
            max_dim=max_dim,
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
