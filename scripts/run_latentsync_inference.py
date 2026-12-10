"""Run the upstream inference entrypoint with memory-bounded VAE batches."""

import argparse
from pathlib import Path
import sys


def main() -> None:
    parser = argparse.ArgumentParser()
    for option in ("unet_config_path", "inference_ckpt_path", "video_path", "audio_path",
                   "video_out_path", "temp_dir"):
        parser.add_argument(f"--{option}", required=True)
    parser.add_argument("--inference_steps", type=int, required=True)
    parser.add_argument("--guidance_scale", type=float, required=True)
    parser.add_argument("--seed", type=int, default=1247)
    parser.add_argument("--enable_deepcache", action="store_true")
    args = parser.parse_args()

    # This script runs with the model checkout as cwd and uses its environment.
    sys.path.insert(0, str(Path.cwd()))
    from omegaconf import OmegaConf
    from scripts import inference

    class SlicedAutoencoder(inference.AutoencoderKL):
        @classmethod
        def from_pretrained(cls, *args, **kwargs):
            vae = super().from_pretrained(*args, **kwargs)
            vae.enable_slicing()
            return vae

    inference.AutoencoderKL = SlicedAutoencoder
    inference.main(OmegaConf.load(args.unet_config_path), args)


if __name__ == "__main__":
    main()
