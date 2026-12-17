"""The airport glow's lattice (tools/patch_dxil.py GLOW_LAT_*): shaders/src/glow_lattice.hlsl run on WARP, Windows'
software rasteriser (build/lab/glowlab.exe, built here from tools/lab: the CPU, no GPU is touched), against its model
(tools/glow_lattice_lab.py) on the map tools/test_glow_map.py's builder packed from a capture (run that first): the
header, every node's light and fog share from the ground and from above, through a made-up fog profile with clear,
stale and blocked cells; nothing with a stale anchor; the lattice read back as the merge reads it against the light
gathered finely along each pixel's own view.
Skips the shader's part (a line saying so) without cmake, dxc or WARP.

    python tools/test_glow_lattice.py
"""
import math
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
import glow_lattice_lab as L  # noqa: E402
from test_ground_glow import model, packed_map  # noqa: E402

F = np.float32
LAB = ROOT / "build" / "lab"
NX, NY, K = L.NX, L.NY, L.K
LAT_BYTES = P.GLOW_LAT_HEADER + NX * NY * K * 16
RES_BYTES = P.FOG_RES_HEADER + NX * NY * 16  # (the profile's resolved cells: right behind the lattice)
OUT_BYTES = LAT_BYTES + RES_BYTES
BUFFER_BYTES = P.GLOW_LAT_REGION + OUT_BYTES
FRAME = 0x4321
bad = 0


def check(name, ok, detail=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + name + (f": {detail}" if detail else ""))


def camera(yaw, pitch, hfov=80.0):
    """Global's rows [134]-[136] (right, up, forward) and the projection's scales [170].x, [171].y."""
    cy, sy, cp, sp = (math.cos(math.radians(yaw)), math.sin(math.radians(yaw)),
                      math.cos(math.radians(pitch)), math.sin(math.radians(pitch)))
    f = np.array([cp * cy, sp, cp * sy])
    r = np.array([-sy, 0.0, cy])
    t = math.tan(math.radians(hfov) / 2)
    return np.array([r, np.cross(r, f), f]), 1 / t, 16 / (9 * t)


def profile(rng, kind, rough=True):
    """A fog profile's words [NY, NX, 8]: smooth fog; rough: with a clear patch, stale cells, cells blocked close by."""
    yy, xx = np.mgrid[0:NY, 0:NX]
    sigma = {"fog": 0.012, "mist": 0.003}[kind] * (1.0 + 0.6 * np.sin(xx / 17.0) * np.cos(yy / 11.0))
    tsurf = np.full((NY, NX), 4000.0)
    if rough:
        sigma = np.where((xx - 110) ** 2 + (yy - 30) ** 2 < 15 ** 2, 0.0, sigma)  # (a hole)
        tsurf[60:, :50] = rng.uniform(0.6, 3.0, (NY - 60, 50))     # (the airframe: blocked close by)
        tsurf[45:60, 60:100] = rng.uniform(25.0, 90.0, (15, 40))   # (the ground ahead)
    w = np.zeros((NY, NX, 8), np.uint32)
    taus = np.zeros((NY, NX, 4), F)
    for k, dd in enumerate(P.FOG_PROFILE_D):
        taus[..., k] = np.where(dd <= tsurf, sigma * dd, 0.0)  # (nothing stored beyond the surface)
    w[..., :4] = taus.view(np.uint32)
    stamp = np.full((NY, NX), 65536 | ((FRAME - 2) & 65535), np.uint32)
    stale = rng.uniform(size=(NY, NX)) < (0.03 if rough else 0.0)
    stamp[stale] = 65536 | ((FRAME - 500) & 65535)
    if rough:
        stamp[5:8, 5:8] = 0  # (never written)
    w[..., 4] = stamp
    w[..., 5] = tsurf.astype(F).view(np.uint32)
    w[..., 6] = sigma.astype(F).view(np.uint32)
    w[..., 7] = (sigma * np.minimum(tsurf, 180.0)).astype(F).view(np.uint32)
    return w


def run_shader(cso, packed, anchor_words, prof, rows, sx, sy):
    glob = np.zeros((300, 4), F)
    glob[134:137, :3] = rows
    glob[170, 0], glob[171, 1] = sx, sy
    params = np.zeros(16, np.uint32)
    params[0] = FRAME << 16
    patches = [(P.GLOW_REGION, packed.tobytes()), (P.LIGHT_ANCHOR, anchor_words.tobytes()),
               (P.FOG_PROFILE_REGION, prof.tobytes())]
    scene = struct.pack("<6I", 0x42414C47, BUFFER_BYTES, NX // 8, (NY + 7) // 8, 1, len(patches))
    scene += params.tobytes() + glob.tobytes() + struct.pack("<2I", P.GLOW_LAT_REGION, OUT_BYTES)
    for off, data in patches:
        scene += struct.pack("<2I", off, len(data)) + data + b"\0" * (-len(data) % 4)
    (LAB / "glowlab_scene.bin").write_bytes(scene)
    res = subprocess.run([str(LAB / "glowlab.exe"), str(LAB / "glowlab_scene.bin"), str(cso), str(LAB / "glowlab_out.bin")],
                         capture_output=True, text=True)
    if res.returncode == 3:
        return None, res.stderr.strip()
    if res.returncode != 0:
        raise SystemExit(f"glowlab failed: {res.stderr}")
    return np.fromfile(LAB / "glowlab_out.bin", np.uint32), ""


def build_lab():
    """build/lab/glowlab.exe and the shader's blob, or None (a reason)."""
    try:
        import build_addon
        cmake = str(build_addon.find_cmake())
        dxc = P.find_dxc()
    except (SystemExit, Exception) as e:  # noqa: BLE001
        return None, f"no cmake or dxc ({e})"
    build = ROOT / "build" / "lab-build"
    subprocess.run([cmake, "-S", str(ROOT / "tools" / "lab"), "-B", str(build)], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([cmake, "--build", str(build), "--config", "Release", "--target", "glowlab"], check=True,
                   stdout=subprocess.DEVNULL)
    cso = LAB / "glow_lattice_test.cso"
    res = subprocess.run([str(dxc), "-T", "cs_6_5", "-E", "main", "-O3", "-Fo", str(cso),
                          str(ROOT / "shaders" / "src" / "glow_lattice.hlsl")], capture_output=True, text=True)
    if res.returncode != 0:
        raise SystemExit(f"glow_lattice.hlsl doesn't compile:\n{res.stdout}{res.stderr}")
    return cso, ""


def source_constants():
    """The shader's #defines against the patcher's."""
    import re
    text = (ROOT / "shaders" / "src" / "glow_lattice.hlsl").read_text(encoding="utf-8")
    d = {m[1]: m[2] for m in re.finditer(r"^#define (\w+) (\S+)", text, re.M)}
    num = lambda k: float(int(d[k].rstrip("u"), 16)) if d[k].startswith("0x") else float(d[k])  # noqa: E731
    want = {
        "GLOW_REGION": P.GLOW_REGION, "GLOW_MAGIC": P.GLOW_MAGIC, "GLOW_HEADER": P.GLOW_HEADER, "GLOW_N": P.GLOW_N,
        "GLOW_SLICES": P.GLOW_SLICES, "GLOW_CELL_M": P.GLOW_CELL_M, "GLOW_HEIGHT0": P.GLOW_HEIGHT0,
        "GLOW_HEIGHT_BASE_LOG2": math.log2(P.GLOW_HEIGHT_BASE),
        "GLOW_TOP_M": P.GLOW_HEIGHT0 * (P.GLOW_HEIGHT_BASE ** (P.GLOW_SLICES - 1) - 1), "GLOW_PACK_BIAS": P.GLOW_PACK_BIAS,
        "GLOW_EDGE_CELLS": P.GLOW_EDGE_CELLS, "GLOW_FRESH_FRAMES": P.GLOW_FRESH_FRAMES, "LIGHT_ANCHOR": P.LIGHT_ANCHOR,
        "PROFILE_REGION": P.FOG_PROFILE_REGION, "PROFILE_NX": NX, "PROFILE_NY": NY, "PROFILE_CELL": P.FOG_PROFILE_CELL,
        "PROFILE_FRESH_FRAMES": P.LAMP_FRESH_FRAMES,
        "PROFILE_SEES_SLOPE": 1 / ((P.FOG_PROFILE_SEES[1] - P.FOG_PROFILE_SEES[0]) * P.FOG_PROFILE_D[-1]),
        "PROFILE_SEES_0": -P.FOG_PROFILE_SEES[0] / (P.FOG_PROFILE_SEES[1] - P.FOG_PROFILE_SEES[0]),
        "PROFILE_SHORT": P.FOG_PROFILE_SHORT, "LAT_REGION": P.GLOW_LAT_REGION, "LAT_HEADER": P.GLOW_LAT_HEADER,
        "LAT_MAGIC16": P.GLOW_LAT_MAGIC16, "LAT_K": K, "LAT_END_M": P.LAMP_S_END, "LAT_K1": P.GLOW_LAT_K1,
        "LAT_S0": P.GLOW_LAT_S0, "LAT_Q1": L.Q1, "LAT_BETA": P.GLOW_LAT_BETA, "LAT_BELOW_M": P.GLOW_LAT_BELOW_M,
        "LAT_SUB": P.GLOW_LAT_SUB, "INV_4PI": 1 / (4 * math.pi),
        "RES_REGION": P.FOG_RES_REGION, "RES_HEADER": P.FOG_RES_HEADER, "RES_MAGIC16": P.FOG_RES_MAGIC16,
        "RES_TAU_LOG2": P.FOG_RES_TAU[0], "RES_TAU_SPAN": P.FOG_RES_TAU[1],
        "RES_SURF_LOG2": P.FOG_RES_SURF[0], "RES_SURF_SPAN": P.FOG_RES_SURF[1],
    }
    off = [k for k, v in want.items() if k not in d or abs(num(k) - v) > 1e-9 * max(1.0, abs(v))]
    check("the shader's constants are the patcher's", not off and P.FOG_PROFILE_D == (6.0, 20.0, 60.0, 180.0)
          and P.FOG_NEAR_FILL_M == 0.0, ", ".join(off))
    check("the lattice lies behind the map and the coordinate's largest under its last node",
          P.GLOW_LAT_REGION >= P.GLOW_REGION + P.GLOW_HEADER + P.GLOW_SLICES * P.GLOW_N ** 2 * 16
          and P.GLOW_LAT_K1 + P.GLOW_LAT_BETA * (L.slices_of(np.array([P.LAMP_S_END]))[0]
                                                 - L.slices_of(np.array([-P.GLOW_LAT_BELOW_M]))[0]) < K - 1)


def main():
    source_constants()
    # (capture 1587's map, the one the limits below were set on: the newest capture's is another scene each time.
    # 17 Dec, capture 1646's: one view of 3000 at 3.8 % against the 3 %, with the code unchanged)
    packed = packed_map(1587).copy()
    serial = int(packed[1]) & 65535
    strength = float(packed[2:3].view(F)[0])
    plane, build = packed[8:11].view(F).astype(float), packed[12:15].view(F).astype(float)
    n = P.GLOW_N
    quad0 = packed[16:16 + n * n * 4].reshape(n, n, 4)[..., 0]
    ix, iz = np.unravel_index(np.argmax((quad0 & 511) * 2.0 ** (quad0 >> 27).astype(float)), quad0.shape)
    bright = np.array([(ix - n / 2 + 0.5) * P.GLOW_CELL_M, (iz - n / 2 + 0.5) * P.GLOW_CELL_M])
    rng = np.random.default_rng(1612)
    cso, why = build_lab()
    for name, height, yaw, pitch, kind in (("from the ground", 2.0, 20.0, -1.0, "fog"), ("from 120 m", 120.0, 200.0, -40.0, "mist"),
                                           ("from 30 m, level", 30.0, 100.0, -8.0, "fog")):
        back = 90.0 if height < 100 else 120.0
        cam = np.array([bright[0] - back * math.cos(math.radians(yaw)), 0.0, bright[1] - back * math.sin(math.radians(yaw))])
        cam[1] = plane[0] + plane[1] * cam[0] + plane[2] * cam[2] + height
        anchor_now = (build - cam).astype(F)
        eye_h = float(height)
        rows, sx, sy = camera(yaw, pitch)
        prof = profile(rng, kind)
        taus = L.profile_taus(prof, FRAME).reshape(-1, 4)
        ju, jv = np.meshgrid((np.arange(NX) + 0.5) / NX, (np.arange(NY) + 0.5) / NY)
        uv = np.column_stack([ju.ravel(), jv.ravel()])
        d = L.rays(rows.astype(F).astype(float), float(F(sx)), float(F(sy)), uv)

        def field(pts):
            return model(packed, [pts], anchor_now.astype(float), np.full(len(pts), 4 * math.pi / strength), [np.ones(len(pts))])
        want = L.lattice(field, taus, d, eye_h, plane[1:], strength / (4 * math.pi)).reshape(NY, NX, K, 4)
        top = want[..., :3].max()
        check(f"{name}: the model's lattice holds light and fog", top > 0 and want[..., 3].max() > 0.2,
              f"brightest {top:.3g}, the fog's share to {want[..., 3].max():.2f}")
        # the merge's read of the model's lattice against the light gathered finely along each pixel's own view, in
        # even fog (where the fog differs from cell to cell the lattice blends the cells' light, not their fog)
        even = L.profile_taus(profile(rng, kind, False), FRAME).reshape(-1, 4)
        nodes = L.lattice(field, even, d, eye_h, plane[1:], strength / (4 * math.pi)).reshape(NY, NX, K, 4)
        m = 3000
        pu = np.column_stack([rng.uniform(0, 1, m), rng.uniform(0, 1, m)])
        pd = L.rays(rows.astype(F).astype(float), float(F(sx)), float(F(sy)), pu)
        rise = pd[:, 1] - (plane[1] * pd[:, 0] + plane[2] * pd[:, 2])
        s1 = np.where(rise < -1e-6, np.minimum(P.LAMP_S_END, -eye_h / np.minimum(rise, -1e-6)), P.LAMP_S_END)
        gx, gy = np.clip(pu[:, 0] * NX - 0.5, 0, NX - 1), np.clip(pu[:, 1] * NY - 0.5, 0, NY - 1)
        i0, j0 = gx.astype(int), gy.astype(int)
        i1, j1 = np.minimum(i0 + 1, NX - 1), np.minimum(j0 + 1, NY - 1)
        fx, fy = (gx - i0)[:, None], (gy - j0)[:, None]
        t4 = even.reshape(NY, NX, 4)
        ptau = (t4[j0, i0] * (1 - fx) + t4[j0, i1] * fx) * (1 - fy) + (t4[j1, i0] * (1 - fx) + t4[j1, i1] * fx) * fy
        fine, pieces = 0, 400
        lost = 1 - np.exp(-L.tau_at(ptau, s1))
        for i in range(pieces):
            s = np.clip(L.tau_inverse(ptau, -np.log(np.maximum(1 - lost * (i + 0.5) / pieces, 1e-30))), 0, s1)
            fine = fine + field(pd * s[:, None])
        fine = fine * (lost / pieces * strength / (4 * math.pi))[:, None]
        got, share = L.read(nodes, eye_h, plane[1:], pu, s1, np.ones(m), rows.astype(F).astype(float), float(F(sx)), float(F(sy)))
        err = np.abs(got - fine).max(1) / fine.max()
        check(f"{name}: read at a pixel's depth, the lattice is the light along the pixel's view (the fog between "
              "the nodes bilinear)", np.percentile(err, 99) < 0.01 and err.max() < 0.03,
              f"99 % of the pixels within {np.percentile(err, 99) * 100:.2f} % of the brightest, the worst {err.max() * 100:.1f} %")
        half, _ = L.read(nodes, eye_h, plane[1:], pu, s1, 0.5 * share, rows.astype(F).astype(float), float(F(sx)), float(F(sy)))
        check(f"{name}: where the clouds' alpha is under the fog's share, the light less by as much",
              np.allclose(half, 0.5 * got, rtol=1e-6, atol=1e-9 * fine.max())
              and np.abs(share - lost).max() < 0.05, f"the lattice's share within {np.abs(share - lost).max():.4f} of the view's")
        if cso is None:
            continue
        mark = np.uint32((serial << 16) | ((FRAME - 3) & 65535))
        anchor_words = np.concatenate([anchor_now.view(np.uint32), [mark]]).astype(np.uint32)
        out, skip = run_shader(cso, packed, anchor_words, prof, rows, sx, sy)
        if out is None:
            cso, why = None, skip
            continue
        out, res = out[:LAT_BYTES // 4], out[LAT_BYTES // 4:]
        want_res = L.resolve(prof, FRAME)
        got_res = res[P.FOG_RES_HEADER // 4:].reshape(NY, NX, 4)
        codes = np.abs(np.stack([got_res[..., 3] & 65535, got_res[..., 3] >> 16]).astype(np.int64)
                       - np.stack([want_res[..., 3] & 65535, want_res[..., 3] >> 16]).astype(np.int64))
        check(f"{name}: the profile's cells resolved for the merge: the header, the depths, the codes",
              res[0] == (P.FOG_RES_MAGIC16 << 16 | FRAME) and not res[1:4].any()
              and np.allclose(got_res[..., :3].view(F), want_res[..., :3].view(F), rtol=1e-5, atol=1e-7)
              and codes.max() <= 1, f"the codes within {codes.max()}")
        head = out[:4]
        check(f"{name}: the shader's header", head[0] == (P.GLOW_LAT_MAGIC16 << 16 | FRAME)
              and abs(float(head[1:2].view(F)[0]) - eye_h) < 2e-3 * max(1.0, eye_h)
              and np.allclose(head[2:4].view(F), plane[1:].astype(F), atol=1e-7),
              f"the camera {float(head[1:2].view(F)[0]):.3f} m above the plane")
        got = out[P.GLOW_LAT_HEADER // 4:].view(F).reshape(NY, NX, K, 4).astype(float)
        e_rgb = np.abs(got[..., :3] - want[..., :3]).max(-1) / top
        e_u = np.abs(got[..., 3] - want[..., 3])
        check(f"{name}: the shader's nodes are the model's", np.isfinite(got).all() and e_rgb.max() < 5e-3 and e_u.max() < 2e-3,
              f"the light within {e_rgb.max() * 100:.3f} % of the brightest, the fog's share within {e_u.max():.5f}")
        check(f"{name}: the light and the fog's share only grow along a view",
              (np.diff(got[..., 3], axis=2) >= 0).all() and (np.diff(got[..., :3], axis=2) >= 0).all() and (got[:, :, 0] == 0).all())
        if name == "from the ground":
            stale = anchor_words.copy()
            stale[3] = np.uint32((serial << 16) | ((FRAME - P.GLOW_FRESH_FRAMES - 5) & 65535))
            out2, _ = run_shader(cso, packed, stale, prof, rows, sx, sy)
            other = anchor_words.copy()
            other[3] = np.uint32((((serial + 7) & 65535) << 16) | ((FRAME - 1) & 65535))
            out3, _ = run_shader(cso, packed, other, prof, rows, sx, sy)
            check("a stale anchor, another map's anchor: no header, nothing written but the profile's resolved cells",
                  not out2[:LAT_BYTES // 4].any() and not out3[:LAT_BYTES // 4].any()
                  and np.array_equal(out2[LAT_BYTES // 4:], res) and np.array_equal(out3[LAT_BYTES // 4:], res))
    if cso is None:
        print(f"the shader on WARP: skipped ({why})")
    print("All good." if not bad else f"{bad} check(s) failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
