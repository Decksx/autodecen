"""Write Er0mangaSeg bar suggestions for chosen pages of one CBZ (manual review).

Run by manual_review.py in a subprocess so no model loads in the web process.
Reads the archive only. For each page writes <out>/<index>.png, a 0/255 mask
the size of the EXIF-oriented page. A page that fails is skipped, so the
review page simply shows no suggestion for it.
"""
import argparse
import io
import json
import os
import sys
import zipfile

import numpy as np
from PIL import Image, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_WEIGHTS = os.path.join(HERE, ".third_party", "er0manga", "models", "er0mangaseg_convnext_1024.safetensors")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--archive", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--pages", required=True, help='JSON {"index": "member name"}')
    args = parser.parse_args()
    weights = os.environ.get("CAMELIA_ER0SEG_WEIGHTS", DEFAULT_WEIGHTS)
    if not os.path.isfile(weights):
        print(f"No Er0mangaSeg weights at {weights}; no suggestions", flush=True)
        return 0
    import torch
    import er0manga_seg
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = er0manga_seg.load(weights, device)
    pages = json.loads(args.pages)
    os.makedirs(args.out, exist_ok=True)
    with zipfile.ZipFile(args.archive) as archive:
        for index, name in pages.items():
            try:
                image = ImageOps.exif_transpose(Image.open(io.BytesIO(archive.read(name)))).convert("RGB")
                mask, _ = er0manga_seg.predict(model, np.asarray(image), device)
                temporary = os.path.join(args.out, f"{int(index)}.png.partial")
                Image.fromarray((mask * 255).astype(np.uint8)).save(temporary, "PNG")
                os.replace(temporary, os.path.join(args.out, f"{int(index)}.png"))
                print(f"suggested page {index}", flush=True)
            except Exception as exc:  # one bad page must not stop the rest
                print(f"page {index} failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
