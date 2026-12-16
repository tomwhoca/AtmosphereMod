"""Check the airport glow map's reader in the merge (tools/patch_dxil.py, emit_ground_glow) on every
ph_volumetric_clouds_merge variant, with the build's one patch of it: it assembles (the validator); its light at
made-up points against the same lookup in numpy on the map tools/test_glow_map.py's builder packed from a capture
(run that first); nothing with the bit off, another map's anchor, a stale anchor, no map; no read outside the map.

    python tools/test_ground_glow.py
"""
import math
import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
import glow_map_lab as G  # noqa: E402
from test_own_lights import Ev, mod_params, as_float  # noqa: E402

F = np.float32
LANES = 512
bad = 0


def check(name, ok, detail=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + name + (f": {detail}" if detail else ""))


def packed_map():
    files = sorted((ROOT / "build" / "glow").glob("map_*.f32"))
    if not files:
        raise SystemExit("no build/glow/map_*.f32: run tools/test_glow_map.py first")
    data = np.fromfile(files[-1], F)
    n = int(data[0])
    rest = data[1 + 13 * n:]
    cells_n = P.GLOW_SLICES * P.GLOW_N * P.GLOW_N * 3
    return rest[6 + cells_n:].copy().view(np.uint32)


def model(packed, points, anchor_now, lost, weights):
    """emit_ground_glow in float64."""
    n = P.GLOW_N
    strength = float(packed[2:3].view(F)[0])
    plane, build = packed[8:11].view(F).astype(float), packed[12:15].view(F).astype(float)
    quad = G.unpack_rgb(packed[16:]).reshape(P.GLOW_SLICES, n, n, 4, 3)
    top = P.GLOW_HEIGHT0 * (P.GLOW_HEIGHT_BASE ** (P.GLOW_SLICES - 1) - 1)
    total = 0
    for p, w in zip(points, weights):
        q = p + (build - anchor_now)
        fx, fz = q[:, 0] / P.GLOW_CELL_M + n / 2 - 0.5, q[:, 2] / P.GLOW_CELL_M + n / 2 - 0.5
        edge = np.clip(np.minimum(np.minimum(fx, n - 1 - fx), np.minimum(fz, n - 1 - fz)) / P.GLOW_EDGE_CELLS, 0, 1)
        cx, cz = np.clip(fx, 0, n - 1), np.clip(fz, 0, n - 1)
        ix, iz = cx.astype(int), cz.astype(int)
        fu, fv = (cx - ix)[:, None], (cz - iz)[:, None]
        hp = np.maximum(q[:, 1] - (plane[0] + plane[1] * q[:, 0] + plane[2] * q[:, 2]), 0)
        uc = np.minimum(np.log2(1 + hp / P.GLOW_HEIGHT0) / math.log2(P.GLOW_HEIGHT_BASE), P.GLOW_SLICES - 1)
        k = np.minimum(uc.astype(int), P.GLOW_SLICES - 2)
        fk = (uc - k)[:, None]
        over = (top / np.maximum(hp, top)) ** 2
        v = 0
        for s, ws in ((0, 1 - fk), (1, fk)):
            c = quad[k + s, ix, iz]
            v = v + ws * (c[:, 0] * (1 - fu) * (1 - fv) + c[:, 1] * fu * (1 - fv) + c[:, 2] * (1 - fu) * fv + c[:, 3] * fu * fv)
        total = total + v * (edge * over * w)[:, None]
    return total * (lost * strength / (4 * math.pi))[:, None]


def cut_model(tau, s1, eye_h, rise, lost):
    """The view's pieces (patch_dxil GLOW_VIEW_PIECES) in float64: their weights and their points' distances."""
    n, knots = P.GLOW_VIEW_SAMPLES, np.array((0.0,) + P.FOG_PROFILE_D)
    tk = np.column_stack([np.zeros(len(s1)), tau])
    slopes = (tk[:, 1:] - tk[:, :-1]) / (knots[1:] - knots[:-1])
    rows = np.arange(len(s1))

    def forward(s):
        i = np.clip(np.searchsorted(knots, s, side="right") - 1, 0, 3)
        return np.maximum(slopes[rows, i] * (s - knots[i]) + tk[rows, i], 0)

    def inverse(t):
        i = np.clip((t[:, None] >= tk[:, 1:4]).sum(1), 0, 3)
        return (t - tk[rows, i]) / np.maximum(slopes[rows, i], 1e-6) + knots[i]
    rise = np.where(rise * rise < 1e-12, 1e-6, rise)
    cuts = []
    for k in range(1, P.GLOW_SLICES):
        sk = np.clip((P.GLOW_HEIGHT0 * (P.GLOW_HEIGHT_BASE ** k - 1) - eye_h) / rise, 0, s1)
        cuts.append(np.clip((1 - np.exp(-forward(sk))) / np.maximum(lost, 1e-30), 0, 1))
    pieces = []
    for i in range(n):
        nx = np.full(len(s1), (i + 1) / n)
        for u in cuts:
            nx = np.minimum(nx, np.where(u >= i / n, u, 1.0))
        pieces.append((np.full(len(s1), i / n), nx))
    for a, u in enumerate(cuts):
        nx = np.ones(len(s1))
        for i in range(1, n):
            nx = np.minimum(nx, np.where(u < i / n, i / n, 1.0))
        for c, w in enumerate(cuts):
            if c != a:
                nx = np.minimum(nx, np.where((w > u) if c < a else (w >= u), w, 1.0))
        pieces.append((u, nx))
    ws = np.stack([nx - b for b, nx in pieces], 1)
    ss = np.stack([np.clip(inverse(-np.log(np.maximum(1 - lost * 0.5 * (b + nx), 1e-30))), 0, s1) for b, nx in pieces], 1)
    return ws, ss, np.stack(cuts, 1)


def main():
    packed = packed_map()
    check("a packed map with light in it", len(packed) == (P.GLOW_HEADER + P.GLOW_SLICES * P.GLOW_N ** 2 * 16) // 4
          and packed[0] == P.GLOW_MAGIC and (packed[16:] != 0).mean() > 0.05)
    serial, frame = int(packed[1]), 0x4321
    build = packed[12:15].view(F).astype(float)
    rng = np.random.default_rng(16)
    # the points: around the camera, which has moved since the read; some high, some below the plane, some far out
    moved = np.array([310.0, 4.0, -220.0])
    anchor_now = (build - moved).astype(F)
    pts = [np.column_stack([rng.uniform(-1500, 1500, LANES), rng.uniform(-30, 80, LANES), rng.uniform(-1500, 1500, LANES)])
           for _ in range(P.GLOW_VIEW_PIECES)]
    for p in pts:
        p[:40, 1] = rng.uniform(250, 900, 40)        # above the top slice
        p[40:80, [0, 2]] *= 3.0                      # beyond the map
        p[80:90] = (1e9, -1e9, 1e9)
        p[90:100, 1] = np.nan
    pts = [p.astype(F) for p in pts]
    lost = rng.uniform(0, 1, LANES).astype(F)
    wts = rng.uniform(0, 1, (LANES, len(pts)))
    wts[:, ::5] = 0.0
    wts = (wts / wts.sum(1, keepdims=True)).astype(F)
    want = model(packed, [np.nan_to_num(p.astype(float), nan=-1e9) for p in pts], anchor_now.astype(float), lost.astype(float),
                 wts.T.astype(float))
    seeds = {f"%mod.lmn.gp{i}{c}": pts[i][:, c] for i in range(len(pts)) for c in range(3)}
    seeds.update({f"%mod.lmn.gw{i}": wts[:, i] for i in range(len(pts))})
    seeds["%mod.lmn.lost"] = lost
    # the cuts' own check: views from above and below the slices, level ones, in fog of every kind
    tau = np.cumsum(rng.uniform(0, 1, (LANES, 4)) * rng.choice([0.0, 0.02, 0.3, 2.0], (LANES, 1)), 1).astype(F)
    tau[:20] = 0.0
    c_s1 = rng.choice([3.0, 40.0, 400.0, 3000.0], LANES).astype(F) * rng.uniform(0.3, 1, LANES).astype(F)
    c_eye = rng.choice([-5.0, 1.5, 30.0, 200.0, 900.0], LANES).astype(F) * rng.uniform(0.5, 1, LANES).astype(F)
    c_rise = rng.uniform(-1, 1, LANES).astype(F)
    c_rise[20:40] = 0.0
    c_rise[40:60] *= 0.01
    c_lost = (1 - np.exp(-tau[:, 3].astype(float) * rng.uniform(0.2, 1, LANES))).astype(F)
    cut_seeds = {f"%mod.lmn.tau{i}": tau[:, i] for i in range(4)}
    cut_seeds.update({"%mod.lmn.gend": c_s1, "%mod.lmn.ghe": c_eye, "%mod.lmn.grise": c_rise, "%mod.lmn.lost": c_lost})
    cut_w, cut_s, cut_u = cut_model(tau.astype(float), c_s1.astype(float), c_eye.astype(float), c_rise.astype(float),
                                    c_lost.astype(float))

    def buffer(mark=None, magic=True, strength=None, before=None):
        w = np.zeros(P.GLOW_REGION // 4 + len(packed), np.uint32)
        w[P.GLOW_REGION // 4:] = packed
        if not magic:
            w[P.GLOW_REGION // 4] = 0
        if strength is not None:
            w[P.GLOW_REGION // 4 + 2:P.GLOW_REGION // 4 + 3] = np.array([strength], F).view(np.uint32)
        w[P.LIGHT_ANCHOR // 4:P.LIGHT_ANCHOR // 4 + 3] = anchor_now.view(np.uint32)
        w[P.LIGHT_ANCHOR // 4 + 3] = (serial << 16 | frame) if mark is None else mark
        if before is not None:  # (the anchor before: its serial, its place at the read; what it wrote last)
            g = P.GLOW_REGION // 4
            w[g + 1] = serial | before[0] << 16
            w[[g + 3, g + 11, g + 15]] = before[1].view(np.uint32)
            w[P.LIGHT_ANCHOR // 4:P.LIGHT_ANCHOR // 4 + 3] = (before[1] - moved.astype(F)).view(np.uint32)
        return w.view(F)

    asm = P.Assembler(P.find_dxc().parent)
    files = sorted((ROOT / "extracted" / "disasm" / "ph_volumetric_clouds_merge").glob("0x*.asm"))
    check(f"{len(files)} merge variants", len(files) >= 1)
    for f in files:
        name = f.stem
        patched, _ = P.patch_fog_scale(f.read_text(), lamps=True)
        try:
            asm.assemble(patched)
            check(f"{name}: assembles", True)
        except Exception as e:  # noqa: BLE001
            check(f"{name}: assembles", False, str(e)[:300])
            continue
        on = 64 | P.OWN_LIGHTS_BIT | P.GROUND_GLOW_BIT | frame << 16

        def run(flags, buf, names):
            e = Ev(patched, {"b0 space50": mod_params(flags)}, dict(seeds), buffer=buf, dxil_minmax=True)
            return [np.broadcast_to(np.asarray(e(nm)), (LANES,)) for nm in names]
        e = Ev(patched, {"b0 space50": mod_params(on)}, dict(cut_seeds), buffer=buffer(), dxil_minmax=True)
        gw = np.stack([np.broadcast_to(np.asarray(e(f"%mod.lmn.gw{i}")), (LANES,)) for i in range(P.GLOW_VIEW_PIECES)], 1).astype(float)
        gs = np.stack([np.broadcast_to(np.asarray(e(f"%mod.lmn.gs{i}")), (LANES,)) for i in range(P.GLOW_VIEW_PIECES)], 1).astype(float)
        # (a cut within rounding of another or of a share's boundary may fall on its other side: the same pieces
        # in another order; those views count for the sum only)
        near = np.abs(cut_u[:, :, None] - np.concatenate([cut_u, np.tile(np.arange(P.GLOW_VIEW_SAMPLES + 1) / P.GLOW_VIEW_SAMPLES,
                                                                           (LANES, 1))], 1)[:, None, :])
        for a in range(cut_u.shape[1]):
            near[:, a, a] = 1.0
        near[near == 0] = 1.0   # (equal cuts, as at a view's ends: their order is set)
        clear = near.min((1, 2)) > 1e-4
        same = (np.abs(gw - cut_w)[clear].max() < 2e-5
                and (np.abs(gs - cut_s) / (1 + cut_s) * (cut_w > 1e-3))[clear].max() < 2e-3)
        check(f"{name}: a view's {P.GLOW_VIEW_PIECES} pieces: none negative, their shares sum to 1; as the model's in "
              f"{int(clear.sum())} views", gw.min() >= 0 and np.abs(gw.sum(1) - 1).max() < 1e-5 and bool(same)
              and clear.sum() > LANES // 3 and (gw[clear] > 1e-3).sum(1).max() > P.GLOW_VIEW_SAMPLES + 2
              and gs.min() >= 0 and (gs <= c_s1[:, None] * (1 + 1e-6)).all(),
              f"sum off by {np.abs(gw.sum(1) - 1).max():.2g}, least {gw.min():.2g}, weights off by "
              f"{np.abs(gw - cut_w)[clear].max():.2g}, most pieces in a view {(gw > 1e-3).sum(1).max()}")
        got = np.stack(run(on, buffer(), [f"%mod.lmn.gg{c}" for c in range(3)]), 1).astype(float)
        err = np.abs(got - want) / (np.abs(want).max(1, keepdims=True) + 1e-9 * want.max())
        lit = want.max(1) > 0
        check(f"{name}: the map's light at {LANES} views' points, as the model's", np.isfinite(got).all() and err.max() < 2e-3,
              f"worst {err.max():.5f}; {int(lit.sum())} lit, brightest {want.max():.4g}")
        # the map took a nearer anchor: until that one writes, the anchor before's mark and place count
        was = (serial + 5, (build + np.array([40.0, 1.5, -900.0])).astype(F))
        got2 = np.stack(run(on, buffer(mark=was[0] << 16 | frame, before=was), [f"%mod.lmn.gg{c}" for c in range(3)]), 1).astype(float)
        err2 = np.abs(got2 - want) / (np.abs(want).max(1, keepdims=True) + 1e-9 * want.max())
        g3, = run(on, buffer(mark=(serial + 9) << 16 | frame, before=was), ["%mod.lmn.gmap"])
        g4, = run(on, buffer(before=was), ["%mod.lmn.gmap"])
        got4 = np.stack(run(on, buffer(before=was), [f"%mod.lmn.gg{c}" for c in range(3)]), 1).astype(float)
        check(f"{name}: with the anchor before's mark the same light by its place; a third serial: off; the new "
              "anchor's mark: its own place again", err2.max() < 2e-3 and not np.asarray(g3, bool).any()
              and np.asarray(g4, bool).all() and np.abs(got4 - got2).max() > 1e-3 * want.max(), f"worst {err2.max():.5f}")
        check(f"{name}: none beyond the map ({int((~lit).sum())} views), finite for NaN points",
              not got[~lit].any() and not got[80:90].any() and (~lit).sum() >= 10 and np.isfinite(got[90:100]).all())
        for what, flags, buf in (
                ("the bit off", on & ~P.GROUND_GLOW_BIT, buffer()),
                ("the buffer not bound", on & ~64, buffer()),
                ("another map's anchor", on, buffer(mark=(serial + 1) << 16 | frame)),
                ("an anchor not written for a while", on, buffer(mark=serial << 16 | (frame - P.GLOW_FRESH_FRAMES - 1))),
                ("no map", on, buffer(magic=False)), ("strength 0", on, buffer(strength=0.0))):
            if what == "the buffer not bound":  # (the switch before the header: the light's own)
                ok = "icmp ne i32" in patched and re.search(r"br i1 (%mod\.lm\.\d+), label %mod\.lm\.go, label %mod\.lm\.join", patched)
                check(f"{name}: {what}: the whole of it skipped", bool(ok))
                continue
            g, = run(flags, buf, ["%mod.lmn.gmap"])
            check(f"{name}: {what}: off", not np.asarray(g, bool).any())
        # (with the bit off the header's two loads read the lamps' header: an add-on without the map has a smaller buffer)
        sel = re.findall(rf"= select i1 (%mod\.lm\.h\.\d+), i32 (\d+), i32 {P.LAMP_REGION}$", patched, re.M)
        check(f"{name}: the map's header and the anchor read only with the bit set",
              sorted(int(a) for _, a in sel) == [P.LIGHT_ANCHOR, P.GLOW_REGION] and len({c for c, _ in sel}) == 1
              and f"i32 {P.GLOW_REGION}, i32 undef" not in patched and f"i32 {P.LIGHT_ANCHOR}, i32 undef" not in patched)
        g, = run(on, buffer(mark=serial << 16 | (frame - P.GLOW_FRESH_FRAMES)), ["%mod.lmn.gmap"])
        check(f"{name}: an anchor {P.GLOW_FRESH_FRAMES} frames old still counts", np.asarray(g, bool).all())
        # every load of the map: inside its cells
        lo, hi = P.GLOW_REGION + P.GLOW_HEADER, P.GLOW_REGION + P.GLOW_HEADER + P.GLOW_SLICES * P.GLOW_N ** 2 * 16 - 16
        block = patched[patched.index("mod.gg.go:"):patched.index("mod.lm.pfj:")]
        addrs = re.findall(r"rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle \S+, i32 (%mod\.gg\.\d+), i32 undef, i8 15", block)
        fixed = re.findall(r"rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle \S+, i32 (\d+), i32 undef, i8 15", block)
        vals = np.concatenate([np.ravel(v) for v in run(on, buffer(), addrs)]).astype(np.int64)
        check(f"{name}: {len(addrs)} map loads, every one inside the map's cells; the header's two",
              len(addrs) == 2 * P.GLOW_VIEW_PIECES and vals.min() >= lo and vals.max() <= hi and (vals % 16 == 0).all()
              and sorted(map(int, fixed)) == [P.GLOW_REGION + 32, P.GLOW_REGION + 48]
              and "Store" not in block, f"{vals.min():#x}..{vals.max():#x} in {lo:#x}..{hi:#x}")
    # the add-on's and the builder's constants
    cpp = (ROOT / "addon" / "src" / "atmosphere_mod.cpp").read_text(encoding="utf-8")
    hdr = (ROOT / "addon" / "src" / "glow_map.h").read_text(encoding="utf-8")

    def const(text, name, kind=r"[\w:]+"):
        m = re.search(rf"\b{name} = ([^,;]+)[,;]", text)
        return m[1].strip() if m else None
    check("the add-on's region, anchor and bits", const(cpp, "kGlowRegion") == f"{P.GLOW_REGION:#x}"
          and const(cpp, "kLightAnchor") == f"kLightPointRegion + {P.LIGHT_ANCHOR - P.LIGHT_POINT_REGION}"
          and const(cpp, "kLightReadBit") == f"1u << {P.LIGHT_READ_BIT.bit_length() - 1}"
          and const(cpp, "kGroundGlowBit") == f"1u << {P.GROUND_GLOW_BIT.bit_length() - 1}"
          and P.GLOW_REGION == P.LIGHT_POINT_REGION + (P.LIGHT_POINT_SLOTS + 1) * P.LIGHT_POINT_BYTES
          and const(cpp, "kDebugBufferSize") == "40 * 1024 * 1024"
          and P.GLOW_REGION + P.GLOW_HEADER + P.GLOW_SLICES * P.GLOW_N ** 2 * 16 <= 40 << 20)
    check("the builder's constants", const(hdr, "kN") == str(P.GLOW_N) and const(hdr, "kCellM") == f"{P.GLOW_CELL_M}f"
          and const(hdr, "kSlices") == str(P.GLOW_SLICES) and const(hdr, "kHeight0") == f"{P.GLOW_HEIGHT0}f"
          and const(hdr, "kHeightBase") == f"{P.GLOW_HEIGHT_BASE}f" and const(hdr, "kMagic") == f"{P.GLOW_MAGIC:#x}".replace("0x", "0x").upper().replace("0X", "0x")
          and const(hdr, "kHeaderBytes") == str(P.GLOW_HEADER) and const(hdr, "kPackBias") == str(P.GLOW_PACK_BIAS)
          and const(hdr, "kKindAirport") == str(P.LIGHT_AIRPORT_STRIDE)
          and const(hdr, "kWordTurn") == str(5 + P.LIGHT_POINT_RAW_WORDS + P.LIGHT_POINT_OUT_WORDS)
          and const(hdr, "kRecordWords") == str(P.LIGHT_POINT_BYTES // 4) and G.GLOW_HEIGHT0 == P.GLOW_HEIGHT0
          and G.GLOW_HEIGHT_BASE == P.GLOW_HEIGHT_BASE and G.PACK_BIAS == P.GLOW_PACK_BIAS,
          str([const(hdr, n) for n in ("kN", "kCellM", "kSlices", "kHeight0", "kHeightBase", "kMagic", "kHeaderBytes", "kPackBias", "kKindAirport", "kWordTurn", "kRecordWords")]))
    check("developers only: the add-on's switch", "const bool can = g_developer && strength > 0.0f" in cpp
          and "load_tunable('C', 49, 0.0f)" in cpp)
    print("All good." if not bad else f"{bad} FAILED")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
