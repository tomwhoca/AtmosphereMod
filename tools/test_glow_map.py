"""Check the airport glow map's builder (addon/src/glow_map.h) against the lab's field (tools/glow_map_lab.py) on a
capture's light points: the lights it reads from the records (place, direction, power), the plane, and the map's
cells against the exact sum over the lights.

    python tools/test_glow_map.py [capture id]     (default: the newest capture with the lights' turn)
"""
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import build_addon  # noqa: E402
import glow_map_lab as G  # noqa: E402

bad = 0


def check(name, ok, detail=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + name + (f": {detail}" if detail else ""))


def main():
    capture = int(sys.argv[1]) if len(sys.argv) > 1 else None
    if capture is None:
        for path in sorted(G.CAPTURES.glob("*_light_points.bin"), reverse=True):
            kinds = np.unique(np.fromfile(path, np.uint32).reshape(-1, G.V.WORDS)[:, 4])
            # (one with the airport list's lights: near a city the towns' lights alone fill a capture's slots)
            if ((kinds & G.V.P.LIGHT_POINT_TURN_BIT != 0) & (kinds & 0x100FF == 48)).any():
                capture = int(path.name.split("_")[0])
                break
    if capture is None:
        raise SystemExit("no capture with light points and their turn")
    cmake = str(build_addon.find_cmake())
    build = ROOT / "build" / "lab-build"
    subprocess.run([cmake, "-S", str(ROOT / "tools" / "lab"), "-B", str(build)], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([cmake, "--build", str(build), "--config", "Release", "--target", "glow_map_test"],
                   check=True, stdout=subprocess.DEVNULL)
    out = ROOT / "build" / "glow" / f"map_{capture}.f32"
    out.parent.mkdir(exist_ok=True)
    run = subprocess.run([str(ROOT / "build" / "lab" / "glow_map_test.exe"),
                          str(G.CAPTURES / f"{capture}_light_points.bin"), str(out)], capture_output=True, text=True)
    print(f"capture {capture}: {run.stdout.strip()}")
    check("the builder ran", run.returncode == 0, run.stderr[:200])
    data = np.fromfile(out, np.float32)
    n = int(data[0])
    keys = data[1:1 + 13 * n].reshape(n, 13)[:, 9:].copy().view(np.uint32)
    lights = data[1:1 + 13 * n].reshape(n, 13)[:, :9]
    rest = data[1 + 13 * n:]
    cells_n = len(G.GLOW_HEIGHTS) * 256 * 256 * 3
    plane, origin, cells = rest[:3], rest[3:5], rest[5:5 + cells_n].reshape(len(G.GLOW_HEIGHTS), 256, 256, 3)
    anchor, packed = int(rest[5 + cells_n]), rest[6 + cells_n:].copy().view(np.uint32)

    place, colour, inten, share, way = G.airport_lights(capture)
    power = colour * (inten * share)[:, None]
    ground = place  # (the plane: of the airport list's lights)
    lp, lc, li, ls, lw = G.lamp_lights(capture)
    print(f"  {len(place)} airport lights, {len(lp)} lamps (their power in sum {(lc * (li * ls)[:, None]).sum(0).round(0)} "
          f"against the airport lights' {power.sum(0).round(0)})")
    check("lamps without a key, the anchor an airport light",
          keys.any(1).sum() == len(place) and keys[anchor].any())
    soft = np.concatenate([np.full(len(place), G.GLOW_SOFT_M), np.full(len(lp), G.GLOW_LAMP_SOFT_M)])
    place, way, power = np.vstack([place, lp]), np.vstack([way, lw]), np.vstack([power, lc * (li * ls)[:, None]])
    check("as many lights as the lab reads", n == len(place), f"{n} against {len(place)}")
    if n == len(place):
        a = np.lexsort(np.round(lights, 3).T[::-1]); b = np.lexsort(np.round(np.column_stack([place, way, power]), 3).T[::-1])
        mine, lab = lights[a], np.column_stack([place, way, power])[b]
        # (equal places sort by direction and power, which round differently: compare what each place holds in sum)
        # (the order of lights a millimetre apart isn't the same in both: each light's nearest in the other set)
        from scipy.spatial import cKDTree
        check("their places", max(cKDTree(lab[:, :3]).query(mine[:, :3])[0].max(),
                                  cKDTree(mine[:, :3]).query(lab[:, :3])[0].max()) < 1e-3)
        check("their directions and powers, summed over the lights", np.allclose(mine[:, 3:].sum(0), lab[:, 3:].sum(0), rtol=1e-4),
              f"{mine[:, 3:].sum(0).round(2)} against {lab[:, 3:].sum(0).round(2)}")
    check("the plane", np.allclose(plane, G.plane_of(ground), atol=2e-3, rtol=1e-3), f"{plane} against {G.plane_of(ground)}")
    check("the origin", np.allclose(origin, -2000.0))
    rng = np.random.default_rng(1)
    k, x, z = rng.integers(0, len(G.GLOW_HEIGHTS), 3000), rng.integers(0, 256, 3000), rng.integers(0, 256, 3000)
    px, pz = origin[0] + (x + 0.5) * 15.625, origin[1] + (z + 0.5) * 15.625
    pts = np.column_stack([px, plane[0] + plane[1] * px + plane[2] * pz + np.array(G.GLOW_HEIGHTS)[k], pz])
    want = G.fluence(pts, place, power, way, soft)
    got = cells[k, x, z]
    err = np.abs(got - want).max(1) / (want.max(1) + 1e-4 * want.max())
    check("3000 cells against the exact sum over the lights", err.max() < 0.01, f"worst {err.max():.4f}, lit cells {(want.max(1) > 0).sum()}")
    check("no light where no lamp reaches, none negative, all finite", np.isfinite(cells).all() and (cells >= 0).all()
          and (got[want.max(1) == 0] == 0).all())
    # the anchor and the packed words
    check("an anchor light, its key no other light's, near the camera",
          0 <= anchor < n and (keys == keys[anchor]).all(1).sum() == 1
          and np.hypot(lights[anchor, 0], lights[anchor, 2]) < 300, f"light {anchor} at {lights[anchor, :3].round(1) if anchor >= 0 else None}")
    check("the packed map's size and header", len(packed) == 16 + len(G.GLOW_HEIGHTS) * 256 * 256 * 4 and packed[0] == 0x574F4C47
          and packed[1] == 7 and packed[2:3].view(np.float32)[0] == 0.5 and (packed[4:8] == keys[anchor]).all()
          and np.allclose(packed[8:11].view(np.float32), plane) and np.allclose(packed[12:15].view(np.float32), lights[anchor, :3]))
    if len(packed) > 16:
        quad = G.unpack_rgb(packed[16:]).reshape(len(G.GLOW_HEIGHTS), 256, 256, 4, 3)
        top = np.minimum(cells, 255.0)  # (the format's ceiling)
        e = np.abs(quad[..., 0, :] - top) - np.maximum(top.max(-1, keepdims=True) / 256, 2.0 ** -15)
        check("the packed values: within 1/256 of a cell's brightest colour or the format's floor; no NaN pattern",
              e.max() <= 0 and ((packed[16:] >> 23 & 255) != 255).all(), f"worst {e.max():.6f}; over the ceiling: {(cells > 255).sum()} values")
        xi, zi = np.minimum(np.arange(256) + 1, 255), np.minimum(np.arange(256) + 1, 255)
        check("a cell's other three words: its neighbours (the edge's: itself)",
              (quad[..., 1, :] == quad[:, xi][..., 0, :]).all() and (quad[..., 2, :] == quad[:, :, zi][..., 0, :]).all()
              and (quad[..., 3, :] == quad[:, xi][:, :, zi][..., 0, :]).all())
    print("All good." if not bad else f"{bad} FAILED")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
