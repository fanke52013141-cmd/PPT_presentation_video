"""Persistent JSON-lines inference worker for LatentSync 1.6.

Loads the 5 GB UNet, sliced VAE, Whisper audio encoder, and face processor ONCE
into VRAM, then serves multiple slide clips over stdin/stdout JSONL without
re-importing PyTorch or reloading weights between pages.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
from pathlib import Path
import sys
import traceback


def _emit(stream, payload: dict) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    stream.flush()


def _load_pipeline(unet_config_path: str, inference_ckpt_path: str, enable_deepcache: bool):
    sys.path.insert(0, str(Path.cwd()))
    import torch
    from diffusers import AutoencoderKL, DDIMScheduler
    from omegaconf import OmegaConf
    from latentsync.models.unet import UNet3DConditionModel
    from latentsync.pipelines.lipsync_pipeline import LipsyncPipeline
    from latentsync.whisper.audio2feature import Audio2Feature

    config = OmegaConf.load(unet_config_path)
    is_fp16 = torch.cuda.is_available() and torch.cuda.get_device_capability()[0] > 7
    dtype = torch.float16 if is_fp16 else torch.float32
    device = "cuda" if torch.cuda.is_available() else "cpu"

    scheduler = DDIMScheduler.from_pretrained("configs")
    whisper_model_path = (
        "checkpoints/whisper/small.pt"
        if config.model.cross_attention_dim == 768
        else "checkpoints/whisper/tiny.pt"
    )
    audio_encoder = Audio2Feature(
        model_path=whisper_model_path,
        device=device,
        num_frames=config.data.num_frames,
        audio_feat_length=config.data.audio_feat_length,
    )
    vae = AutoencoderKL.from_pretrained("stabilityai/sd-vae-ft-mse", torch_dtype=dtype)
    vae.config.scaling_factor = 0.18215
    vae.config.shift_factor = 0
    vae.enable_slicing()

    unet, _ = UNet3DConditionModel.from_pretrained(
        OmegaConf.to_container(config.model),
        inference_ckpt_path,
        device="cpu",
    )
    unet = unet.to(dtype=dtype)

    pipeline = LipsyncPipeline(
        vae=vae,
        audio_encoder=audio_encoder,
        unet=unet,
        scheduler=scheduler,
    ).to(device)

    if enable_deepcache:
        from DeepCache import DeepCacheSDHelper

        helper = DeepCacheSDHelper(pipe=pipeline)
        helper.set_params(cache_interval=3, cache_branch_id=0)
        helper.enable()

    return pipeline, config, dtype, torch


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--unet_config_path", required=True)
    parser.add_argument("--inference_ckpt_path", required=True)
    parser.add_argument("--enable_deepcache", action="store_true")
    args = parser.parse_args()

    # Reserve original stdout strictly for JSONL protocol responses.
    protocol_out = sys.stdout
    sys.stdout = sys.stderr

    try:
        pipeline, config, dtype, torch = _load_pipeline(
            args.unet_config_path,
            args.inference_ckpt_path,
            args.enable_deepcache,
        )
    except Exception as exc:
        _emit(protocol_out, {
            "event": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-1200:],
        })
        sys.exit(1)

    sig_params = set(inspect.signature(pipeline.__call__).parameters)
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
            seed = int(req.get("seed", 1247))
            torch.manual_seed(seed)
            if torch.cuda.is_available():
                torch.cuda.manual_seed_all(seed)

            call_kwargs = {
                "video_path": str(req["video_path"]),
                "audio_path": str(req["audio_path"]),
                "video_out_path": str(req["video_out_path"]),
                "num_frames": config.data.num_frames,
                "num_inference_steps": int(req.get("inference_steps", 12)),
                "guidance_scale": float(req.get("guidance_scale", 1.5)),
                "weight_dtype": dtype,
                "width": config.data.resolution,
                "height": config.data.resolution,
            }
            if "mask_image_path" in sig_params and hasattr(config.data, "mask_image_path"):
                call_kwargs["mask_image_path"] = config.data.mask_image_path
            if "temp_dir" in sig_params and req.get("temp_dir"):
                call_kwargs["temp_dir"] = str(req["temp_dir"])

            pipeline(**call_kwargs)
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
