"""Persistent JSON-lines in-process inference worker for MuseTalk 1.5.

Preloads MuseTalk 1.5 models and invokes the Avatar pipeline in-process over
stdin/stdout JSONL (no double VRAM allocation, no per-slide cold start). If
upstream's in-process Avatar API is unavailable, exits cleanly on startup so
digital_human_musetalk.py automatically falls back to scripts.realtime_inference.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
from pathlib import Path
import shutil
import sys
import traceback
import uuid


def _emit(stream, payload: dict) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--unet_config", required=True)
    parser.add_argument("--unet_model_path", required=True)
    parser.add_argument("--ffmpeg_dir", required=True)
    args = parser.parse_args()

    protocol_out = sys.stdout
    sys.stdout = sys.stderr

    os.environ["PATH"] = args.ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
    os.environ["PYTHONUTF8"] = "1"
    os.environ["TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD"] = "1"
    sys.path.insert(0, str(Path.cwd()))

    try:
        import torch
        from scripts import realtime_inference as rt  # type: ignore

        avatar_cls = getattr(rt, "Avatar", None)
        if avatar_cls is None:
            raise ImportError("scripts.realtime_inference.Avatar is unavailable")
        init_params = set(inspect.signature(avatar_cls.__init__).parameters)
        infer_params = set(inspect.signature(avatar_cls.inference).parameters)
        # Ensure module-level models are loaded once in this resident process.
        if hasattr(rt, "load_all_model") and not getattr(rt, "vae", None):
            device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
            vae, unet, pe = rt.load_all_model(
                unet_model_path=args.unet_model_path,
                unet_config=args.unet_config,
                device=device,
            )
            rt.vae = vae
            rt.unet = unet
            rt.pe = pe
    except Exception as exc:
        _emit(protocol_out, {
            "event": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-1200:],
        })
        sys.exit(1)

    avatar_cache: dict[str, object] = {}
    root = Path.cwd()
    _emit(protocol_out, {"event": "ready", "pid": os.getpid()})

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit(protocol_out, {"ok": False, "error": f"invalid json: {exc}"})
            continue
        cmd = req.get("cmd")
        if cmd == "shutdown":
            _emit(protocol_out, {"ok": True, "event": "shutdown"})
            break
        if cmd == "ping":
            _emit(protocol_out, {"ok": True, "pid": os.getpid()})
            continue
        if cmd != "infer":
            _emit(protocol_out, {"ok": False, "error": f"unknown command: {cmd}"})
            continue

        try:
            video_path = Path(req["video_path"]).resolve()
            audio_path = Path(req["audio_path"]).resolve()
            output_path = Path(req["video_out_path"]).resolve()
            avatar_id = str(req.get("avatar_cache_id") or f"ppt_{uuid.uuid4().hex[:12]}")
            batch_size = int(req.get("batch_size", 4))

            avatar_root = root / "results/v15/avatars" / avatar_id
            complete_marker = avatar_root / "ppt_preparation.json"
            avatar = avatar_cache.get(avatar_id)
            if avatar is None:
                preparation = not complete_marker.is_file()
                if preparation and avatar_root.exists():
                    shutil.rmtree(avatar_root, ignore_errors=True)
                init_kwargs = {
                    "avatar_id": avatar_id,
                    "video_path": str(video_path),
                    "bbox_shift": 0,
                    "batch_size": batch_size,
                    "preparation": preparation,
                }
                filtered_init = {k: v for k, v in init_kwargs.items() if k in init_params}
                avatar = avatar_cls(**filtered_init)
                if len(avatar_cache) >= 8:
                    avatar_cache.clear()
                avatar_cache[avatar_id] = avatar
                if preparation:
                    avatar_root.mkdir(parents=True, exist_ok=True)
                    complete_marker.write_text(json.dumps({"avatar_id": avatar_id}), encoding="utf-8")

            req_id = uuid.uuid4().hex[:12]
            infer_kwargs = {
                "audio_path": str(audio_path),
                "out_vid_name": req_id,
                "fps": 25,
                "skip_save_images": False,
            }
            filtered_infer = {k: v for k, v in infer_kwargs.items() if k in infer_params}
            avatar.inference(**filtered_infer)

            generated = avatar_root / "vid_output" / f"{req_id}.mp4"
            if not generated.is_file() or not generated.stat().st_size:
                raise RuntimeError("MuseTalk 1.5 未生成有效视频")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(generated, output_path)
            generated.unlink(missing_ok=True)
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            _emit(protocol_out, {"ok": True, "pid": os.getpid()})
        except Exception as exc:
            if torch.cuda.is_available():
                try:
                    torch.cuda.empty_cache()
                except Exception:
                    pass
            _emit(protocol_out, {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc()[-1200:],
            })


if __name__ == "__main__":
    main()
