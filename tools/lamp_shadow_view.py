"""The aircraft lights' shadow maps as captured (patch_dxil.py LAMP_SHADOW_*, <id>_lamp_shadows.bin; the add-on's
lamp_shadows.hlsl traces them against MSFS's TLAS after ch_deferred_shadows): per lamp of the copy (<id>_lamps.f32)
the map it uses, and for each map traced, its octahedral square of distances to the first surface as an image.

    python tools/lamp_shadow_view.py 1101              # a summary, and build/logs/captures/1101_lamp_shadows.png
    python tools/lamp_shadow_view.py 1101 --scale 6    # bigger squares

The square: the directions folded onto it (the octahedral map, a cone's zoomed onto its beam: LAMP_SHADOW_*), each
pixel the blocked texels' weight about it (white: all blocked) shaded by their nearest distance (near: bright, log
scale). Marked: the direction to the camera (cyan) and a spot's beam (yellow). Captures before 1 Dec 2026 had maps of
another layout: not shown.
The directions are in each map's own frame (LAMP_FRAME_*, <id>_lamp_frames.f32: the frame of the scene's part the lamp
sits on, so the airframe stands still in its map while the aircraft turns); captures before 30 Nov 2026: the world's.
"""

import argparse
import math
import struct
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
import lamp_tracer_model as M  # noqa: E402

CAPTURES = ROOT / "build" / "logs" / "captures"


def lamps(capture: str) -> tuple:
    """The capture's lamps (either layout, tools/lamp_tracer_model.py load_lamps) and their stamp."""
    head, found = M.load_lamps(CAPTURES / f"{capture}_lamps.f32")
    return found, head["stamp"]


def maps(capture: str):
    raw = np.frombuffer((CAPTURES / f"{capture}_lamp_shadows.bin").read_bytes(), np.uint32)
    header = raw[:4]
    index = raw[4:4 + P.LAMP_MAX]
    n = P.LAMP_SHADOW_N
    base = (P.LAMP_SHADOW_MAPS - P.LAMP_SHADOW_REGION) // 4
    per = P.LAMP_SHADOW_MAP_BYTES // 4

    def square(m: int) -> tuple:
        """Map m's texels: the blocked weight (0-1) and the nearest blocked distance (m, inf where none)."""
        w = raw[base + m * per: base + (m + 1) * per].reshape(n, n).astype(np.int64)
        b, lo = (w & 255) / 255.0, (w >> 8) & 4095
        d = P.LAMP_SHADOW_START_M * 2.0 ** (lo / P.LAMP_SHADOW_PER_OCT)
        return b, np.where(b > 0, d, np.inf)
    return header, index, square


def oct_pixel(w, frame: dict, n: int, scale: int) -> tuple:
    """A direction (the world's axes) on a map's square (its frame and zoom), in the image's pixels."""
    fx, fy = M.oct_encode(np.asarray(w, np.float64) @ frame["m"])
    z = max(frame["zoom"], 1e-3)
    return (int(np.clip((fx[0] / z * 0.5 + 0.5) * n * scale, 0, n * scale - 1)),
            int(np.clip((fy[0] / z * 0.5 + 0.5) * n * scale, 0, n * scale - 1)))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("capture")
    ap.add_argument("--scale", type=int, default=4)
    args = ap.parse_args()
    ls, copy_stamp = lamps(args.capture)
    header, index, square = maps(args.capture)
    frames = M.load_frames(CAPTURES / f"{args.capture}_lamp_frames.f32", len(ls))
    how = {0: "none found: the world's axes", 1: "its mount behind it", 2: "the nearest about it"}
    traced = bool(header[0] & 0x10000)
    if traced and not copy_stamp & P.LAMP_STAMP_BIT:
        print("(maps of an older layout, before 1 Dec 2026: not shown)")
        traced = False
    print(f"== capture {args.capture}: {len(ls)} lamps (copy frame {copy_stamp & 0xFFFF}); shadow maps "
          + (f"of frame {header[0] & 0xFFFF} from the copy of frame {header[1] & 0xFFFF}, {header[2]} lamps"
             + ("" if header[1] == copy_stamp else " (NOT this copy)") if traced else "not traced (no TLAS, or C39 off)"))
    if not traced:
        return
    n, sc = P.LAMP_SHADOW_N, args.scale
    tiles, own = [], []
    for i, l in enumerate(ls):
        m = int(index[i])
        d = np.linalg.norm(l["q"])
        cone = f", cone {math.degrees(math.acos(max(-1, min(1, -l['w'] / l['z'])))):.0f} deg" if l["z"] > 1e-3 else ""
        line = f"#{i:2d} {d:6.1f} m, range {l['R']:6.1f}, intensity {l['col'].max():9.4g}{cone}: map {m}"
        if m == i:
            b, near = square(m)
            hit = np.isfinite(near)
            fr = frames[i]
            edge = math.degrees(math.atan2(fr["zoom"], 1 - fr["zoom"])) if fr["zoom"] < 1 else 180.0
            line += (f" (traced to {edge:.0f} deg: {100 * b.mean():.0f} % of it blocked, nearest "
                     f"{np.min(near[hit]) if hit.any() else float('nan'):.2f} m)")
            own.append(i)
            kind = fr["mark"] >> 24
            line += f"; its frame: part {fr['mark'] & 0xFFFFFF}, {how.get(kind & 3, '?')}" if kind & 3 else f"; its frame: {how[0]}"
            line += " (a part with the world's own axes passed over)" if kind & 4 else ""
        print(line)
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("(no PIL: no image)")
        return
    for i in own:
        b, near = square(i)
        shade = np.where(np.isfinite(near), 1 - 0.6 * np.log(np.maximum(near, 0.35) / 0.35) / np.log(P.LAMP_SHADOW_RAY_M / 0.35), 0.0)
        img = (np.clip(b * shade, 0, 1) * 255).astype(np.uint8)
        im = Image.fromarray(img, "L").resize((n * sc, n * sc), Image.BILINEAR).convert("RGB")
        dr = ImageDraw.Draw(im)
        l = ls[i]
        cx, cy = oct_pixel(-l["q"], frames[i], n, sc)
        dr.ellipse([cx - 3, cy - 3, cx + 3, cy + 3], outline=(0, 255, 255))
        if l["z"] > 1e-3:
            bx, by = oct_pixel(-l["axis"], frames[i], n, sc)
            dr.ellipse([bx - 3, by - 3, bx + 3, by + 3], outline=(255, 220, 0))
        dr.text((3, 2), f"#{i}", fill=(255, 80, 80))
        tiles.append(im)
    cols = min(len(tiles), 6)
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (n * sc + 4), rows * (n * sc + 4)), (40, 40, 40))
    for k, im in enumerate(tiles):
        sheet.paste(im, ((k % cols) * (n * sc + 4), (k // cols) * (n * sc + 4)))
    out = CAPTURES / f"{args.capture}_lamp_shadows.png"
    sheet.save(out)
    print(f"-> {out}")


if __name__ == "__main__":
    main()
