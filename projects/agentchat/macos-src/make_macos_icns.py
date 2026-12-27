# -*- coding: utf-8 -*-
"""Convert assets/agentchat.ico into a native macOS .icns icon using Pillow (+ iconutil when available)."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from PIL import Image


def build_icns(ico_path, out_icns):
    src = Path(ico_path).resolve()
    dst = Path(out_icns).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    img = Image.open(src).convert("RGBA")
    # Pick largest square frame if ICO has multiple sizes
    if getattr(img, "ico", None) and hasattr(img.ico, "sizes"):
        best = max(img.ico.sizes(), key=lambda s: s[0] * s[1])
        img = img.ico.getimage(best).convert("RGBA")

    iconutil = shutil.which("iconutil")
    if sys.platform == "darwin" and iconutil:
        with tempfile.TemporaryDirectory(prefix="ac-icon-") as td:
            iconset = Path(td) / "agentchat.iconset"
            iconset.mkdir()
            specs = [
                ("icon_16x16.png", 16),
                ("icon_16x16@2x.png", 32),
                ("icon_32x32.png", 32),
                ("icon_32x32@2x.png", 64),
                ("icon_128x128.png", 128),
                ("icon_128x128@2x.png", 256),
                ("icon_256x256.png", 256),
                ("icon_256x256@2x.png", 512),
                ("icon_512x512.png", 512),
                ("icon_512x512@2x.png", 1024),
            ]
            for name, sz in specs:
                resized = img.resize((sz, sz), Image.Resampling.LANCZOS)
                resized.save(iconset / name, format="PNG")
            subprocess.run([iconutil, "-c", "icns", str(iconset), "-o", str(dst)], check=True)
            print(f"Generated macOS icns via iconutil: {dst} ({dst.stat().st_size} bytes)")
            return

    img.resize((512, 512), Image.Resampling.LANCZOS).save(dst, format="ICNS")
    print(f"Generated macOS icns via Pillow: {dst} ({dst.stat().st_size} bytes)")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: python make_macos_icns.py <input.ico> <output.icns>")
    build_icns(sys.argv[1], sys.argv[2])
