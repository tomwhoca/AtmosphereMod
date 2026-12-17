"""Check the lights' aureoles in fog (tools/patch_dxil.py, LIGHT_AUREOLE): the airport list's pixel shader
(ph_billboard_lights 0x5317b8af) with the aureole assembles (the validator), its aureole at made-up lights and pixels
is the model's in numpy (the angle to the light from the pixel's place on the screen, by the projection the capture
1484 confirmed), nothing with strength 0 or without the 32 MB buffer, the stock sprite kept inside the flare
texture only; the airport list's two vertex shaders with the widened quad assemble, and the radius is the sim's
without fog, without the buffer and with reach 0, and the model's with fog.

    python tools/test_light_aureole.py
"""
import math
import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
from test_own_lights import Ev, mod_params, as_float  # noqa: E402

F = np.float32
LANES = 400
bad = 0
W, H, P00, P11, G86 = 1706.0, 960.0, 0.8829481, 1.569685, 0.37


def check(name, ok, detail=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + name + (f": {detail}" if detail else ""))


def buffer(strength=1.5, w0=math.radians(1.5), reach=0.07, f=0.5, sigma=None, frame=0, levels=(0.0, 0.0, 0.0)):
    w = np.zeros(P.LIGHT_POINT_REGION // 4 + 32, np.uint32)
    w[P.LIGHT_AUREOLE // 4:P.LIGHT_AUREOLE // 4 + 4] = np.array([strength, w0, reach, f], F).view(np.uint32)
    w[P.LIGHT_LEVEL // 4:P.LIGHT_LEVEL // 4 + 3] = np.array(levels, F).view(np.uint32)
    for p, s in enumerate(sigma or ()):
        a = (P.FOG_REGION + p * P.FOG_POINT_BYTES) // 4
        w[a] = np.array([s], F).view(np.uint32)[0]
        w[a + 4] = np.array([as_float(65536 | (frame & 65535))], F).view(np.uint32)[0]
    return w.view(F)  # (the evaluator reads floats)


def pixel_shader(asm):
    src = (ROOT / "extracted" / "disasm" / "ph_billboard_lights" / "0x5317b8af.ps_6_7.asm").read_text()
    plain = P.patch_forward_fog(src, world_only=False, distance="light")[0]
    patched, note = P.patch_forward_fog(src, world_only=False, distance="light", aureole=True)
    try:
        asm.assemble(patched)
        check("the pixel shader with the aureole assembles", True, note)
    except Exception as e:  # noqa: BLE001
        check("the pixel shader with the aureole assembles", False, str(e)[:300])
        return
    check("without the aureole the patch is as before", "mod.au" not in plain and "LightPos" in plain)
    rng = np.random.default_rng(5)
    # lights ahead, and pixels around their places on the screen
    dist = rng.uniform(20, 900, LANES)
    light = np.column_stack([rng.uniform(-0.4, 0.4, LANES) * dist, rng.uniform(-0.25, 0.1, LANES) * dist, dist])
    off = np.radians(rng.uniform(0, 6, LANES)) * np.where(rng.uniform(size=LANES) < 0.1, 0.0, 1.0)
    turn = rng.uniform(0, 2 * math.pi, LANES)
    unit = light / np.linalg.norm(light, axis=1, keepdims=True)
    side = np.cross(unit, [0.0, 1.0, 0.0])
    side /= np.linalg.norm(side, axis=1, keepdims=True)
    up = np.cross(side, unit)
    ray = unit * np.cos(off)[:, None] + (side * np.cos(turn)[:, None] + up * np.sin(turn)[:, None]) * np.sin(off)[:, None]
    px = (0.5 + 0.5 * P00 * ray[:, 0] / ray[:, 2]) * W
    py = (0.5 - 0.5 * P11 * ray[:, 1] / ray[:, 2]) * H
    radius = np.where(rng.uniform(size=LANES) < 0.5, 6.0, rng.uniform(6, 60, LANES))
    colour = rng.uniform(0, 1, (LANES, 3))
    energy = rng.uniform(0.2, 30, LANES)
    slope = rng.uniform(0.2, 2.0, LANES)           # FlareUV per pixel
    uv = rng.uniform(-60, 60, (LANES, 2))
    tau, f_, k_, w0 = rng.uniform(0, 6, LANES), 0.5, 1.5, math.radians(1.5)
    tau[:20] = 0.0
    trans = np.exp(-tau)
    seeds = {"%mod.au0.tau": tau.astype(F), "%mod.au0.t": trans.astype(F)}
    ins = {(0, 0): px, (0, 1): py, (1, 0): light[:, 0], (1, 1): light[:, 1], (1, 2): light[:, 2], (1, 3): radius ** 2,
           (2, 0): colour[:, 0], (2, 1): colour[:, 1], (2, 2): colour[:, 2], (3, 0): uv[:, 0], (3, 1): uv[:, 1],
           (4, 0): energy}
    for name, e, c in re.findall(r"^\s+(%[\w.]+) = call float @dx\.op\.loadInput\.f32\(i32 4, i32 (\d+), i32 0, i8 (\d), "
                                 r"i32 undef\)", patched, re.M):
        if (int(e), int(c)) in ins:
            seeds[name] = ins[int(e), int(c)].astype(F)
    glob = {105: (W, H, 1 / W, 1 / H), 170: (P00, 0, 0, 0), 171: (0, P11, 0, 0), 86: (G86, 0, 0, 0)}
    loads = dict(re.findall(r"^\s+(%mod\.ff0\.b\.\d+) = call %dx\.types\.CBufRet\.f32 @dx\.op\.cbufferLoadLegacy\.f32\(i32 59, "
                            r"%dx\.types\.Handle %5, i32 (\d+)\)", patched, re.M))
    check("the Global registers it reads", sorted(int(r) for r in loads.values()) == [86, 105, 170, 171], str(loads))
    for name, row, comp in re.findall(r"^\s+(%mod\.ff0\.b\.\d+) = extractvalue %dx\.types\.CBufRet\.f32 (%mod\.ff0\.b\.\d+), (\d)",
                                      patched, re.M):
        if row in loads:
            seeds[name] = np.full(LANES, glob[int(loads[row])][int(comp)], F)
    deriv = re.findall(r"^\s+(%mod\.ff0\.b\.\d+) = call float @dx\.op\.unary\.f32\(i32 83, float (%[\w.]+)\)", patched, re.M)
    check("one screen derivative, of FlareUV.x", len(deriv) == 1)
    seeds[deriv[0][0]] = (slope * np.where(rng.uniform(size=LANES) < 0.5, 1, -1)).astype(F)

    # the model
    a_uv = (2 / W / P00) / slope
    flux = math.pi / 4 * a_uv ** 2
    w2 = w0 ** 2 * (1 + tau)
    shape = (1 + np.sin(off) ** 2 / w2) ** -1.5 / (2 * math.pi * w2)
    ratio = np.maximum(np.exp(-tau * (1 - f_)) - trans, 0)
    zq = np.maximum(light[:, 2] - radius, 0.01)
    rho = np.hypot(ray[:, 0] / ray[:, 2] - light[:, 0] / light[:, 2], ray[:, 1] / ray[:, 2] - light[:, 1] / light[:, 2]) * zq
    wv = np.clip((radius - rho) / (radius * P.AUREOLE_EDGE), 0, 1)
    win = wv * wv * (3 - 2 * wv)
    want = colour * (energy * G86 * k_ * flux * ratio * shape * win)[:, None]
    flags = 64 | 128 | 2 << P.FOG_MODE_SHIFT

    def run(flag_bits, buf):
        e = Ev(patched, {"b0 space50": mod_params(flag_bits)}, dict(seeds), buffer=buf, dxil_minmax=True)
        return np.stack([np.broadcast_to(np.asarray(e(f"%mod.au0.c{c}")), (LANES,)) for c in range(3)], 1).astype(float)
    got = run(flags, buffer(k_, w0))
    scale = np.abs(want).max(1) + 1e-6 * np.abs(want).max()
    err = np.abs(got - want).max(1) / scale
    lit = want.max(1) > 0
    check(f"the aureole at {LANES} lights and pixels, as the model's", np.isfinite(got).all() and err.max() < 5e-3,
          f"worst {err.max():.5f}; {int(lit.sum())} lit, {int((win == 0).sum())} outside their quad, "
          f"{int((tau == 0).sum())} without fog")
    check("none without fog, none outside the quad", not got[tau == 0].any() and not got[win == 0].any()
          and (win == 0).sum() > 10)
    check("none with strength 0", not run(flags, buffer(0.0, w0)).any())
    check("none without the 32 MB buffer (bit 7)", not run(flags & ~128, buffer(k_, w0)).any())
    e = Ev(patched, {"b0 space50": mod_params(flags)}, dict(seeds), buffer=buffer(k_, w0), dxil_minmax=True)
    inside = np.broadcast_to(np.asarray(e("%mod.au0.in")), (LANES,))
    d = np.linalg.norm(light, axis=1)
    tex = np.abs(uv).max(1) * (1 + 1 / (0.04 * d + 0.2)) * 0.01
    check("the stock sprite only inside the flare texture", ((inside > 0) == (tex <= 0.5)).all()
          and 20 < (inside > 0).sum() < LANES - 20)
    check("no level in the pixel shader (the vertex shader's)", ".lv" not in patched and str(P.LIGHT_LEVEL) not in patched)


def vertex_shaders(asm):
    for crc in ("0xc4f62a43", "0x3c3e6091"):
        src = (ROOT / "extracted" / "disasm" / "vh_billboard_lights" / f"{crc}.vs_6_7.asm").read_text()
        patched, note = P.patch_light_points(src)
        try:
            asm.assemble(patched)
            check(f"{crc}: the vertex shader with the widened quad assembles", True)
        except Exception as e:  # noqa: BLE001
            check(f"{crc}: the vertex shader with the widened quad assembles", False, str(e)[:300])
            continue
        name = re.search(r"^  (%\d+) = phi float \[ %mod\.au\.wide, %mod\.au\.go \], \[ %mod\.au\.r0, %(\d+) \]$", patched, re.M)
        check(f"{crc}: the radius joins the widened and the sim's", bool(name)
              and f", %{name[2]} ]" not in re.sub(r"\n  %mod\.au\.lv = phi [^\n]*", "", patched[patched.index("mod.au.join:"):].replace(name[0], ""))
              and "the quads widened" in note)
        d2 = re.search(r"^  %mod\.au\.d = call float @dx\.op\.unary\.f32\(i32 24, float (%\d+)\)$", patched, re.M)[1]
        cols = re.search(r"^  %mod\.au\.l0 = call float @dx\.op\.binary\.f32\(i32 35, float (%\d+), float (%\d+)\)$", patched, re.M)
        col0 = re.search(r"^  %mod\.au\.lum0 = call float @dx\.op\.binary\.f32\(i32 35, float (%\d+), ", patched, re.M)[1]
        rng = np.random.default_rng(9)
        dist = rng.uniform(5, 2500, LANES)
        r0 = np.where(dist < 1200, 6.2, 0.15)
        colour = rng.uniform(0, 1, (LANES, 3)) * rng.choice([1.0, 30.0, 2000.0], LANES)[:, None]
        g86, k_, w0, reach, f_ = 0.37, 1.0, math.radians(1.0), math.tan(math.radians(12.0)), 0.5
        # the records' classes: strong ones (runway), strong with a cut-off plane (PAPI), the others (taxiway)
        inten = rng.choice([5.0, 12.0, 16.0, 99.0, 100.0, 312.0, 469.0], LANES).astype(F)
        kind = rng.choice([1, 2, 11], LANES).astype(np.uint32)
        rgb = rng.choice([[250, 250, 220], [255, 255, 153], [200, 200, 128], [199, 255, 255], [255, 199, 255],
                          [255, 255, 127], [21, 232, 121], [0, 0, 255], [235, 110, 20], [255, 38, 38]], LANES).astype(np.uint32)
        white = (rgb[:, 0] >= P.LIGHT_WHITE_RG) & (rgb[:, 1] >= P.LIGHT_WHITE_RG) & (rgb[:, 2] >= P.LIGHT_WHITE_B)
        cls = np.where(inten >= P.LIGHT_STRONG, np.where(kind == P.LIGHT_KIND_CUT, P.LIGHT_CLASS_PAPI, P.LIGHT_CLASS_RUNWAY),
                       np.where(white, P.LIGHT_CLASS_RUNWAY, P.LIGHT_CLASS_TAXIWAY))
        seeds = {d2: (dist ** 2).astype(F), "%mod.au.r0": r0.astype(F), "%mod.au.g86": np.full(LANES, g86, F),
                 col0: colour[:, 0].astype(F), cols[1]: colour[:, 1].astype(F), cols[2]: colour[:, 2].astype(F),
                 "%mod.au.rflags": (kind << 28 | rgb[:, 0] | rgb[:, 1] << 8 | rgb[:, 2] << 16).astype(np.uint32),
                 "%mod.au.rpower": inten.view(np.uint32)}
        frame = 0x1234
        sig = (0.0, 0.004, 0.012, 0.002)

        def run(flag_bits, buf):
            e = Ev(patched, {"b0 space50": mod_params(flag_bits | frame << 16)}, dict(seeds), buffer=buf, dxil_minmax=True)
            return np.broadcast_to(np.asarray(e("%mod.au.wide")), (LANES,)).astype(float)
        got = run(192, buffer(k_, w0, reach, f_, sigma=sig, frame=frame - 3))
        tau_v = max(sig) * dist
        ratio = np.maximum(np.exp(-tau_v * (1 - f_)) - np.exp(-tau_v), 0)
        w2 = w0 ** 2 * (1 + tau_v)
        peak = colour.max(1) * g86 * k_ * ratio * P.AUREOLE_CORE * P.AUREOLE_CORE_M ** 2 / 8 / (np.maximum(dist ** 2, 1) * w2)
        theta = np.sqrt(np.maximum((np.maximum(peak / P.AUREOLE_FLOOR, 1e-20)) ** (2 / 3) - 1, 0) * w2)
        near = np.clip((P.AUREOLE_FAR_M - dist) / P.AUREOLE_FAR_FADE_M, 0, 1)
        want = np.maximum(r0, np.minimum(dist * theta / (1 - P.AUREOLE_EDGE), dist * reach * near))
        check(f"{crc}: the radius in fog, as the model's", np.abs(got - want).max() < 2e-3 * want.max(),
              f"worst {np.abs(got - want).max():.4f} m; widest {got.max():.1f} m; {int((got > r0 + 1e-3).sum())} of {LANES} "
              f"widened, {int((got >= dist * reach * near - 1e-3).sum())} to the reach")
        # the pixel shader's aureole at that radius' inner edge (0.7 r) is the floor, with the core's true size
        mid = (got > r0 + 1e-3) & (got < dist * reach * near - 1e-3)
        ang = got[mid] * (1 - P.AUREOLE_EDGE) / dist[mid]
        flux = math.pi / 4 * (P.AUREOLE_CORE_M / dist[mid]) ** 2 * P.AUREOLE_CORE
        at = colour.max(1)[mid] * g86 * k_ * flux * ratio[mid] * (1 + ang ** 2 / w2[mid]) ** -1.5 / (2 * math.pi * w2[mid])
        check(f"{crc}: there the aureole is at AUREOLE_FLOOR", mid.sum() > 20 and np.abs(at / P.AUREOLE_FLOOR - 1).max() < 0.02,
              f"{int(mid.sum())} lights, worst {np.abs(at / P.AUREOLE_FLOOR - 1).max():.4f}")
        check(f"{crc}: the sim's radius without fog, with a stale fog record, with reach 0, with strength 0",
              all(np.abs(run(192, b) - r0).max() < 1e-6 for b in (
                  buffer(k_, w0, reach, f_), buffer(k_, w0, reach, f_, sigma=sig, frame=frame - 200),
                  buffer(k_, w0, 0.0, f_, sigma=sig, frame=frame), buffer(0.0, w0, reach, f_, sigma=sig, frame=frame))))
        # the levels: each class its own, the radius as the model's with the colour times it, 1 where not set
        lv3 = np.array([3.0, 0.25, 0.0], F)

        def level(flag_bits, buf):
            e = Ev(patched, {"b0 space50": mod_params(flag_bits | frame << 16)}, dict(seeds), buffer=buf, dxil_minmax=True)
            return np.broadcast_to(np.asarray(e("%mod.au.lvs")), (LANES,)).astype(float)
        want_lv = np.where(lv3[cls] > 0, lv3[cls], 1.0)
        b3 = buffer(k_, w0, reach, f_, sigma=sig, frame=frame - 3, levels=tuple(lv3))
        check(f"{crc}: each class its level, 1 where not set", (level(192, b3) == want_lv).all()
              and (level(192, buffer(k_, w0, reach, f_, sigma=sig, frame=frame - 3)) == 1.0).all()
              and min((cls == c).sum() for c in range(3)) > 20, str([int((cls == c).sum()) for c in range(3)]))
        # the release's: the levels alone (no aureole, no fog, no capture; the sim's radius), with bit 6
        rel, rel_note = P.patch_light_points(src, capture=False)
        try:
            asm.assemble(rel)
            check(f"{crc}: the release's vertex shader (the levels alone) assembles", True)
        except Exception as e:  # noqa: BLE001
            check(f"{crc}: the release's vertex shader (the levels alone) assembles", False, str(e)[:300])
            rel = None
        if rel:
            def rel_level(flag_bits, buf):
                e = Ev(rel, {"b0 space50": mod_params(flag_bits | frame << 16)},
                       {"%mod.au.rflags": seeds["%mod.au.rflags"], "%mod.au.rpower": seeds["%mod.au.rpower"]},
                       buffer=buf, dxil_minmax=True)
                return np.broadcast_to(np.asarray(e("%mod.au.lvs")), (LANES,)).astype(float)
            check(f"{crc}: the release's: each class its level, 1 where not set",
                  (rel_level(192, b3) == want_lv).all() and (rel_level(192, buffer(k_, w0)) == 1.0).all())
            rphi = re.search(r"^  %\d+ = phi float \[ %mod\.au\.r0, %mod\.au\.go \], \[ %mod\.au\.r0, %\d+ \]$", rel, re.M)
            rstores = re.findall(r"^  %mod\.au\.oc[012] = fmul fast float %\d+, %mod\.au\.lv$", rel, re.M)
            check(f"{crc}: the release's: behind bits 6 and 7, the sim's radius, the colour's three outputs times the "
                  "level, no aureole, fog record or capture",
                  bool(rphi) and len(rstores) == 3 and "  %mod.au.b = and i32 %mod.au.flags, 192\n" in rel
                  and "  %mod.au.ok = icmp eq i32 %mod.au.b, 192\n" in rel
                  and bool(re.search(r"^  %mod\.au\.lv = phi float \[ %mod\.au\.lvs, %mod\.au\.go \], \[ 1\.000000e\+00, %\d+ \]$", rel, re.M))
                  and not any(x in rel for x in ("%mod.au.wide", "%mod.au.pr ", "%mod.au.tau", "%mod.au.v0", "mod.pt.",
                                                 "rawBufferStore", "atomicBinOp"))
                  and rel.count("@dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.au.u,") == 1
                  and "levels" in rel_note, rel_note)
        peak3 = peak * want_lv
        theta3 = np.sqrt(np.maximum((np.maximum(peak3 / P.AUREOLE_FLOOR, 1e-20)) ** (2 / 3) - 1, 0) * w2)
        want3 = np.maximum(r0, np.minimum(dist * theta3 / (1 - P.AUREOLE_EDGE), dist * reach * near))
        got3 = run(192, b3)
        check(f"{crc}: the radius with the levels, as the model's", np.abs(got3 - want3).max() < 2e-3 * want3.max()
              and np.abs(got3 - got).max() > 1.0, f"worst {np.abs(got3 - want3).max():.4f} m")
        phi = re.search(r"^  %mod\.au\.lv = phi float \[ %mod\.au\.lvs, %mod\.au\.go \], \[ 1\.000000e\+00, %\d+ \]$", patched, re.M)
        stores = re.findall(r"^  (%mod\.au\.oc[012]) = fmul fast float %\d+, %mod\.au\.lv\n\s+call void @dx\.op\.storeOutput\.f32\("
                            r"i32 5, i32 1, i32 0, i8 [012], float (%mod\.au\.oc[012])\)", patched, re.M)
        check(f"{crc}: the colour's three outputs times the level (1 without the buffer), nothing else", bool(phi)
              and len(stores) == 3 and all(a == b for a, b in stores) and patched.count("%mod.au.lv\n") == 3
              and patched.count("%mod.au.lv,") == 0, f"{len(stores)} stores")
        go = patched[patched.index("mod.au.go:"):patched.index("mod.au.join:")]
        check(f"{crc}: the buffer read only behind bits 6 and 7, and no write",
              "  br i1 %mod.au.ok, label %mod.au.go, label %mod.au.join" in patched
              and "  %mod.au.ok = icmp eq i32 %mod.au.b, 192" in patched and "Store" not in go
              and patched.count("%mod.au.u,") == go.count("%mod.au.u,"))


def main():
    asm = P.Assembler(P.find_dxc().parent)
    pixel_shader(asm)
    vertex_shaders(asm)
    print("All good." if not bad else f"{bad} FAILED")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
