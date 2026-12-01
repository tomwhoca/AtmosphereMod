"""The sim's light list as captured (patch_dxil.py LIGHT_LIST_REGION, <id>_lights.f32; a developer build's
cs_ApplyLights, Ctrl+Shift+F11): its local lights decoded, nearest to the camera first.

    python tools/light_list_view.py 984             # one capture
    python tools/light_list_view.py 984 985 986     # several: the lights matched by place, their colour in each

Per light (CBufferLightList_Z: 192 ShaderOmni_Z of 20 registers, the layout from the IR, see notes/aircraft-lights.md):
its kind from the flags (spot, disk, ortho, point), the distance and place from the camera (Global[132]), the axis
(spots), the colour times intensity, the source radius and range, the cone's half-angles (spots: sat(cos z + w)^3,
outer cos -w/z, inner (1 - w)/z) and the flags.
"""

import argparse
import math
import re
import struct
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402

CAPTURES = ROOT / "build" / "logs" / "captures"
MAX_LIGHTS, REGS_PER_LIGHT, BOUNDS_REG = 192, 20, 3840
KINDS = [(2, "spot"), (4, "disk"), (8, "ortho"), (64, "point")]
FLAGS = {16: "cookie", 32: "spot shadow", 256: "screen shadow", 512: "sun/moon dir", 4096: "channel test inverted",
         8192: "8192", 16384: "no falloff", 0x80000: "0x80000", 0x100000: "1/(d2+1)", 0x800000: "range from intensity"}


def camera(capture: str) -> np.ndarray:
    """Global[132] (the lights' frame's camera position) from <id>_global.txt; 0 if not there."""
    g = CAPTURES / f"{capture}_global.txt"
    if g.exists():
        m = re.search(r"^Global\[132\]\s+(\S+)\s+(\S+)\s+(\S+)", g.read_text(encoding="utf-8", errors="replace"), re.M)
        if m:
            return np.array([float(m[i]) for i in (1, 2, 3)])
    return np.zeros(3)


def load(capture: str) -> dict:
    raw = (CAPTURES / f"{capture}_lights.f32").read_bytes()
    _, count, regs, _ = struct.unpack_from("<4I", raw, 0)
    r = np.frombuffer(raw, np.float32, 4 * P.LIGHT_LIST_REGS, 256).reshape(-1, 4)
    ri = r.view(np.uint32)
    cam = camera(capture)
    lights = []
    for i in range(min(count, MAX_LIGHTS)):
        b = REGS_PER_LIGHT * i
        flags = int(ri[b, 3])
        pos = r[b, :3].astype(np.float64) - cam
        z, w = float(r[b + 3, 2]), float(r[b + 3, 3])
        cone = None
        if flags & 2 and z != 0:
            outer = -w / z
            inner = (1.0 - w) / z
            cone = tuple(math.degrees(math.acos(max(-1.0, min(1.0, c)))) for c in (outer, inner))
        lights.append({"i": i, "flags": flags, "pos": pos, "dist": float(np.linalg.norm(pos)),
                       "axis": r[b + 1, :3].astype(np.float64), "colour": r[b + 2, :3].astype(np.float64),
                       "radius": float(r[b + 3, 0]), "range": float(r[b + 3, 1]), "cone": cone,
                       "apex": float(r[b + 6, 0]), "bounds": r[BOUNDS_REG + i].astype(np.float64)})
    return {"count": count, "regs": regs, "lights": lights}


def kind(flags: int) -> str:
    return "+".join(n for bit, n in KINDS if flags & bit) or "?"


def flag_text(flags: int) -> str:
    names = [n for bit, n in FLAGS.items() if flags & bit]
    channels = (flags >> 24) & 15
    return ", ".join(names + ([f"channels {channels:04b}"] if channels else []))


def describe(l: dict) -> str:
    x, y, z = l["pos"]
    c = l["colour"]
    text = (f"#{l['i']:3d} {kind(l['flags']):6s} {l['dist']:8.1f} m at ({x:8.1f} {y:8.1f} {z:8.1f})  "
            f"colour {c[0]:9.4g} {c[1]:9.4g} {c[2]:9.4g}  radius {l['radius']:.3g} m, range {l['range']:.4g} m")
    if l["cone"]:
        a = l["axis"]
        text += f"\n       cone {l['cone'][0]:.1f} / {l['cone'][1]:.1f} deg, axis ({a[0]:.3f} {a[1]:.3f} {a[2]:.3f})"
    extra = flag_text(l["flags"])
    if extra:
        text += f"\n       flags {extra}"
    return text


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("captures", nargs="+")
    ap.add_argument("--near", type=float, default=200.0, help="list lights within this distance (m); default 200")
    args = ap.parse_args()
    sets = []
    for cap in args.captures:
        f = CAPTURES / f"{cap}_lights.f32"
        if not f.exists():
            print(f"{cap}: no {f.name} (a developer build's cs_ApplyLights, run while armed)")
            continue
        d = load(cap)
        sets.append((cap, d))
        near = sorted((l for l in d["lights"] if l["dist"] <= args.near), key=lambda l: l["dist"])
        far = len(d["lights"]) - len(near)
        print(f"== capture {cap}: {d['count']} lights ({d['regs']} registers); {len(near)} within {args.near:g} m, "
              f"{far} farther")
        for l in near:
            print(describe(l))
    if len(sets) > 1:
        # the first capture's near lights, matched in the others by place (within 1 m): their colour in each
        print("\n== the same lights across captures (colour: what flashes)")
        first = [l for l in sets[0][1]["lights"] if l["dist"] <= args.near]
        for l in sorted(first, key=lambda l: l["dist"]):
            row = [f"#{l['i']:3d} {kind(l['flags']):6s} {l['dist']:7.1f} m"]
            for cap, d in sets:
                match = min(d["lights"], key=lambda m: np.linalg.norm(m["pos"] - l["pos"]), default=None)
                if match is None or np.linalg.norm(match["pos"] - l["pos"]) > 1.0:
                    row.append(f"{cap}: -")
                else:
                    row.append(f"{cap}: {max(match['colour']):.4g}")
            print("  ".join(row))


if __name__ == "__main__":
    main()
