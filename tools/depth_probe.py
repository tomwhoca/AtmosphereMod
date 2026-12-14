"""Read the depth probe from a capture (developers; the probe was in the shaders 13-14 Dec 2026, captures 1454-1459): MSFS's depth into a cloud
along 32 x 18 view rays, and what it is in metres.

    python tools/depth_probe.py 1450 [1451 ...]

Reads build/logs/captures/<id>_fog_field.bin (the probe writes into the fog field's region). Per capture: how many
rays were recorded this frame; the depth where the camera is (the rays' first samples); the depth inside clouds; per
cloud crossing along a ray (a run of samples with the sim's extinction > 0) its length in metres and the most depth it
reaches; and the depth's rate along the rays (units a metre: the directional derivative, on average half the
gradient for random directions) near the clouds' surfaces, where the shell and the solid edges work.
"""

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
# (the probe's layout; it was in patch_dxil.py from 13 to 14 Dec 2026)
DEPTH_PROBE_N = (32, 18)
DEPTH_PROBE_BINS = 200
DEPTH_PROBE_RAY = DEPTH_PROBE_BINS * 16

CAPTURES = ROOT / "build" / "logs" / "captures"


def load(capture: str) -> list[dict]:
    """The recorded rays of a capture: each {u, v, t, depth, sigma} (the samples of this frame, by distance)."""
    raw = (CAPTURES / f"{capture}_fog_field.bin").read_bytes()
    nx, ny = DEPTH_PROBE_N
    bins = DEPTH_PROBE_BINS
    words = np.frombuffer(raw[:nx * ny * DEPTH_PROBE_RAY], dtype="<u4").reshape(nx * ny, bins, 4)
    floats = words.view("<f4")
    stamps = words[:, 0, 2]
    newest = np.bincount(stamps[(stamps & 0x10000) != 0] & 0xFFFF, minlength=65536).argmax() | 0x10000
    rays = []
    for r in range(nx * ny):
        if stamps[r] != newest:
            continue
        rec = floats[r, 1:]
        ok = words[r, 1:, 3] == newest
        t, depth, sigma = rec[ok, 0], rec[ok, 1], rec[ok, 2]
        order = np.argsort(t)
        rays.append({"u": float(floats[r, 0, 0]), "v": float(floats[r, 0, 1]), "t": t[order].astype(np.float64),
                     "depth": depth[order].astype(np.float64), "sigma": sigma[order].astype(np.float64)})
    return rays


def crossings(ray: dict) -> list[tuple]:
    """(entry t, exit t, most depth) of each run of samples in cloud (the sim's sigma > 0)."""
    inside = ray["sigma"] > 0
    out, start = [], None
    for k, f in enumerate(inside):
        if f and start is None:
            start = k
        if start is not None and (not f or k == len(inside) - 1):
            end = k if f else k - 1
            out.append((ray["t"][start], ray["t"][end], float(ray["depth"][start:end + 1].max())))
            start = None
    return out


def q(values, ps=(10, 25, 50, 75, 90)) -> str:
    values = np.asarray(values, np.float64)
    if values.size == 0:
        return "none"
    return " ".join(f"p{p} {np.percentile(values, p):.0f}" for p in ps) + f" (n {values.size})"


def report(capture: str) -> None:
    rays = load(capture)
    nx, ny = DEPTH_PROBE_N
    print(f"== capture {capture}: {len(rays)} of {nx * ny} rays recorded this frame")
    if not rays:
        return
    first = [(r["t"][0], r["depth"][0], r["sigma"][0]) for r in rays if r["t"].size and r["t"][0] < 10.0]
    if first:
        f = np.array(first)
        cloudy = f[:, 2] > 0
        print(f"camera (first samples within 10 m): {cloudy.sum()} of {len(f)} in cloud; depth there "
              f"{q(f[cloudy, 1]) if cloudy.any() else 'none'}")
    in_cloud = np.concatenate([r["depth"][r["sigma"] > 0] for r in rays])
    print(f"depth inside clouds (all samples): {q(in_cloud)}")
    cross = [c for r in rays for c in crossings(r)]
    if cross:
        c = np.array(cross)
        length = c[:, 1] - c[:, 0]
        print(f"crossings: {len(c)}; length m {q(length)}; most depth {q(c[:, 2])}")
        long = length > 200
        if long.any():
            print(f"... longer than 200 m: most depth {q(c[long, 2])}")
    rates = []
    for r in rays:
        t, d, s = r["t"], r["depth"], r["sigma"]
        for k in range(1, t.size):
            dt = t[k] - t[k - 1]
            if 0.5 < dt < 40 and s[k] > 0 and s[k - 1] > 0 and 0 <= min(d[k], d[k - 1]) and max(d[k], d[k - 1]) < 400:
                rates.append(abs(d[k] - d[k - 1]) / dt)
    if rates:
        print(f"depth rate along rays within 400 units of the surface (units/m): {q(rates)}; about twice that "
              f"across the surface (random directions)")


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    for capture in sys.argv[1:]:
        report(capture)


if __name__ == "__main__":
    main()
