"""
LiveTour3D Worker Core (GitHub Actions Autoplay, Modal.com, & Google Colab).
Polls Convex Job Queue over HTTPS using WORKER_SECRET, runs sandboxed OpenSKP/Blender tools
using parameterized argv arrays (zero shell interpolation), and uploads outputs back to Convex Storage.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

CONVEX_SITE_URL = os.environ.get("CONVEX_SITE_URL", "").rstrip("/")
WORKER_SECRET = os.environ.get("WORKER_SECRET", "")
WORKER_ID = os.environ.get("WORKER_ID", "github-actions-worker-1")
QUEUE_NAME = os.environ.get("WORKER_QUEUE", "linux")
BLENDER_BIN = os.environ.get("BLENDER_BIN", "blender")


def post_json(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{CONVEX_SITE_URL}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Worker-Secret": WORKER_SECRET,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_input_blob(input_url: str, target_path: Path) -> None:
    if not input_url.startswith("https://"):
        raise ValueError("Input download URL must use HTTPS.")
    req = urllib.request.Request(input_url, method="GET")
    with urllib.request.urlopen(req, timeout=180) as resp:
        max_bytes = 200 * 1024 * 1024
        total = 0
        with open(target_path, "wb") as out_f:
            while True:
                chunk = resp.read(2 * 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Input file exceeds 200 MB worker safety cap.")
                out_f.write(chunk)


def upload_output_blob(upload_url: str, file_path: Path) -> str:
    data = file_path.read_bytes()
    req = urllib.request.Request(
        upload_url,
        data=data,
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        return json.loads(resp.read().decode("utf-8"))["storageId"]


def process_job(job: dict, upload_url: str) -> dict:
    job_type = job["jobType"]
    payload_raw = job.get("payloadJson", "{}")
    try:
        payload_obj = json.loads(payload_raw or "{}")
    except Exception:
        payload_obj = {}

    texture_mode = "original" if payload_obj.get("textureMode") == "original" else "downscale"
    max_dim = int(payload_obj.get("maxTextureDim", 1024) or 1024)
    max_dim = max(1024, min(2048, max_dim))

    with tempfile.TemporaryDirectory(prefix="lt3d_job_") as tmpdir:
        tmp = Path(tmpdir)
        payload_file = tmp / "payload.json"
        payload_file.write_text(payload_raw, encoding="utf-8")

        input_file_arg = ""
        safe_ext = ""
        input_url = job.get("inputUrl")
        if input_url and isinstance(input_url, str):
            raw_name = str(job.get("inputFilename") or "input.bin")
            safe_ext = Path(raw_name).suffix.lower()
            if safe_ext not in {".skp", ".blend", ".glb", ".gltf", ".obj", ".fbx", ".stl", ".dxf", ".pdf"}:
                safe_ext = ".bin"
            in_path = tmp / f"input{safe_ext}"
            download_input_blob(input_url, in_path)
            input_file_arg = str(in_path)

        out_blend = tmp / "output.blend"
        out_glb = tmp / "output.glb"
        skp_script = Path(__file__).parent / "skp_converter.py"
        blender_script = Path(__file__).parent / "blender_builder.py"

        if job_type == "convert_upload_to_glb" and safe_ext == ".skp" and input_file_arg:
            # Native clean-room SketchUp (.skp) conversion using OpenSKP + Pillow texture optimization
            cmd = [
                sys.executable,
                str(skp_script),
                "--input",
                input_file_arg,
                "--output",
                str(out_glb),
                "--texture-mode",
                texture_mode,
                "--max-dim",
                str(max_dim),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
            if res.returncode != 0:
                err_tail = (res.stderr or res.stdout or "").strip()[-200:]
                raise RuntimeError(f"SKP converter error: {err_tail}")
        else:
            # Strictly parameterized argv list (no OS shell execution -> zero command injection risk)
            cmd = [
                BLENDER_BIN,
                "--background",
                "--factory-startup",
                "--python-exit-code",
                "1",
                "--python",
                str(blender_script),
                "--",
                "--mode",
                job_type,
                "--payload",
                str(payload_file),
                "--out-blend",
                str(out_blend),
                "--out-glb",
                str(out_glb),
                "--texture-mode",
                texture_mode,
            ]
            if input_file_arg:
                cmd.extend(["--input-file", input_file_arg])

            res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if res.returncode != 0:
                err_tail = (res.stderr or res.stdout or "").strip()[-200:]
                raise RuntimeError(f"Blender worker error: {err_tail}")

            # Optional post-Blender texture optimization for uploaded 3D conversions
            if job_type == "convert_upload_to_glb" and out_glb.exists() and texture_mode == "downscale":
                opt_glb = tmp / "output_opt.glb"
                opt_res = subprocess.run(
                    [
                        sys.executable,
                        str(skp_script),
                        "--input",
                        str(out_glb),
                        "--output",
                        str(opt_glb),
                        "--texture-mode",
                        "downscale",
                        "--max-dim",
                        str(max_dim),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if opt_res.returncode == 0 and opt_glb.exists():
                    out_glb = opt_glb

        output_ids = {}
        if out_blend.exists() and job_type == "export_blend":
            output_ids["blend"] = upload_output_blob(upload_url, out_blend)
        elif out_glb.exists():
            output_ids["glb"] = upload_output_blob(upload_url, out_glb)
        else:
            raise RuntimeError("Worker selesai namun file output tidak terbentuk.")
        return output_ids


def run_once() -> bool:
    if not CONVEX_SITE_URL or len(WORKER_SECRET) < 16:
        raise RuntimeError("Set CONVEX_SITE_URL and WORKER_SECRET (>= 16 chars).")
    claimed = post_json("/api/studio/jobs/worker-claim", {"queue": QUEUE_NAME, "workerId": WORKER_ID})
    job = claimed.get("job")
    if not job:
        return False
    print(f"[worker] claimed job={job['jobId']} type={job['jobType']}", flush=True)
    try:
        out_ids = process_job(job, claimed["outputUploadUrl"])
        post_json(
            "/api/studio/jobs/worker-complete",
            {
                "jobId": job["jobId"],
                "status": "done",
                "progressPct": 100,
                "outputStorageIdsJson": json.dumps(out_ids),
            },
        )
        print(f"[worker] completed job={job['jobId']} outputs={list(out_ids.keys())}", flush=True)
    except Exception as exc:
        post_json(
            "/api/studio/jobs/worker-complete",
            {
                "jobId": job["jobId"],
                "status": "failed",
                "progressPct": 0,
                "errorMessage": str(exc)[:220],
            },
        )
        print(f"[worker] failed job={job['jobId']}: {str(exc)[:180]}", flush=True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--drain-once",
        action="store_true",
        help="Drain all currently queued jobs (plus a brief grace check) and exit cleanly.",
    )
    args = parser.parse_args()

    print(f"LiveTour3D Worker started ({WORKER_ID}, queue={QUEUE_NAME})", flush=True)

    if args.drain_once:
        processed = 0
        while processed < 25:
            worked = run_once()
            if worked:
                processed += 1
                time.sleep(0.5)
                continue
            time.sleep(3.0)
            if run_once():
                processed += 1
                continue
            break
        print(f"[worker] drain complete (processed={processed})", flush=True)
        return

    while True:
        try:
            worked = run_once()
            time.sleep(1.5 if worked else 5.0)
        except Exception as exc:
            print(f"[worker-loop] transient error: {exc}", flush=True)
            time.sleep(8.0)


if __name__ == "__main__":
    main()
