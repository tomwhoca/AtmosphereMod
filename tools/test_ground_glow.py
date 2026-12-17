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
import glow_lattice_lab as LAT  # noqa: E402
from test_own_lights import Ev, mod_params, as_float  # noqa: E402

F = np.float32
LANES = 512
bad = 0


def check(name, ok, detail=""):
    global bad
    bad += not ok
    print(("ok   " if ok else "FAIL ") + name + (f": {detail}" if detail else ""))


def packed_map(capture=None):
    """The newest capture's map, or the given capture's where it is there (a test with limits set on one scene)."""
    files = sorted((ROOT / "build" / "glow").glob("map_*.f32"))
    if not files:
        raise SystemExit("no build/glow/map_*.f32: run tools/test_glow_map.py first")
    named = ROOT / "build" / "glow" / f"map_{capture}.f32"
    data = np.fromfile(named if capture is not None and named.exists() else files[-1], F)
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
    """A view's cuts in u (patch_dxil GLOW_VIEW_PIECES) in float64: the shares' boundaries and the slices' cuts, and
    the fog's inverse (u -> the distance along the view)."""
    knots = np.array((0.0,) + P.FOG_PROFILE_D)
    # (a short view's shares: one for each begun GLOW_SHARE_M)
    n = np.clip(np.floor(s1.astype(F) * F(1.0 / P.GLOW_SHARE_M)).astype(float) + 1, 1, P.GLOW_VIEW_SAMPLES)
    tk = np.column_stack([np.zeros(len(s1)), tau])
    slopes = (tk[:, 1:] - tk[:, :-1]) / (knots[1:] - knots[:-1])
    rows = np.arange(len(s1))

    def forward(s):
        i = np.clip(np.searchsorted(knots, s, side="right") - 1, 0, 3)
        return np.maximum(slopes[rows, i] * (s - knots[i]) + tk[rows, i], 0)

    def place(u):
        t = -np.log(np.maximum(1 - lost * u, 1e-30))
        i = np.clip((t[:, None] >= tk[:, 1:4]).sum(1), 0, 3)
        return np.clip((t - tk[rows, i]) / np.maximum(slopes[rows, i], 1e-6) + knots[i], 0, s1)
    rise = np.where(rise * rise < 1e-12, 1e-6, rise)
    cuts = [np.minimum(i / n, 1.0) for i in range(P.GLOW_VIEW_SAMPLES + 1)]
    for k in range(1, P.GLOW_SLICES):
        sk = np.clip((P.GLOW_HEIGHT0 * (P.GLOW_HEIGHT_BASE ** k - 1) - eye_h) / rise, 0, s1)
        cuts.append(np.clip((1 - np.exp(-forward(sk))) / np.maximum(lost, 1e-30), 0, 1))
    return np.stack(cuts, 1), place, n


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
    seeds = {"%mod.lmn.lost": lost}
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
    cut_u, cut_place, cut_n = cut_model(tau.astype(float), c_s1.astype(float), c_eye.astype(float), c_rise.astype(float),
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

        def run(flags, buf, names, more=None):
            e = Ev(patched, {"b0 space50": mod_params(flags)}, {**seeds, **(more or {})}, buffer=buf, dxil_minmax=True)
            return [np.broadcast_to(np.asarray(e(nm)), (LANES,)) for nm in names]

        def light(flags, buf, addrs=None):
            """The loop's sum over the points (a pass each, as the loop's phis hand them on), then the end's scale."""
            acc = [np.zeros(LANES, F)] * 3
            for i in range(len(pts)):
                state = {f"%mod.lmn.vp{c}": pts[i][:, c] for c in range(3)}
                state.update({f"%mod.lmn.va{c}": acc[c] for c in range(3)})
                state["%mod.lmn.vw"] = wts[:, i]
                out = run(flags, buf, [f"%mod.lmn.vq{c}" for c in range(3)] + (addrs[0] if addrs else []), state)
                acc = [np.asarray(x, F) for x in out[:3]]
                if addrs:
                    addrs[1].append(np.concatenate([np.ravel(x) for x in out[3:]]).astype(np.int64))
            return np.stack(run(flags, buf, [f"%mod.lmn.vx{c}" for c in range(3)],
                                {f"%mod.lmn.vq{c}": acc[c] for c in range(3)}), 1).astype(float)
        # the loop itself: from its start, pass by pass as its phis hand the state on
        zero = np.zeros(LANES, F)
        st = {"%mod.lmn.vb": zero, "%mod.lmn.vfi": np.ones(LANES, F), "%mod.lmn.vn": np.zeros(LANES, np.uint32)}
        st.update({f"%mod.lmn.va{c}": zero for c in range(3)})
        going = np.ones(LANES, bool)
        ends, widths, passes, place_ok = [], [], np.zeros(LANES, int), True
        for _ in range(P.GLOW_VIEW_PIECES + 2):
            e = Ev(patched, {"b0 space50": mod_params(on)}, {**cut_seeds, **st}, buffer=buffer(), dxil_minmax=True)
            nx, fi1, n1, w, sd, more = (np.broadcast_to(np.asarray(e(f"%mod.lmn.{x}")), (LANES,))
                                        for x in ("vnx", "vfi1", "vn1", "vw", "vs", "vmore"))
            b = st["%mod.lmn.vb"].astype(float)
            want_s = cut_place(0.5 * (b + nx.astype(float)))
            place_ok = place_ok and bool((np.abs(sd - want_s)[going] <= 2e-3 * (1 + want_s[going])).all()) \
                and bool((sd[going] >= 0).all() and (sd[going] <= c_s1[going] * (1 + 1e-6)).all())
            ends.append(np.where(going, nx, 1.0))
            widths.append(np.where(going, w, np.nan))
            passes += going
            going = going & np.asarray(more, bool)
            st = {"%mod.lmn.vb": np.asarray(nx, F), "%mod.lmn.vfi": np.asarray(fi1, F), "%mod.lmn.vn": np.asarray(n1, np.uint32),
                  **{f"%mod.lmn.va{c}": zero for c in range(3)}}
            if not going.any():
                break
        ends, widths = np.stack(ends, 1).astype(float), np.stack(widths, 1).astype(float)
        # (every cut of the model's is an end of a pass, and every end a cut: within rounding)
        there = np.abs(cut_u[:, :, None] - np.concatenate([np.zeros((LANES, 1)), ends], 1)[:, None, :]).min(2).max()
        known = np.abs(ends[:, :, None] - cut_u[:, None, :]).min(2).max()
        check(f"{name}: the loop: a view's pieces end at its shares' boundaries and its slices' cuts, each longer than "
              f"0, their shares sum to 1, at most {P.GLOW_VIEW_PIECES} passes; their points as the fog's inverse",
              not going.any() and passes.max() <= P.GLOW_VIEW_PIECES and (passes >= cut_n).all()
              and (passes <= cut_n + P.GLOW_SLICES - 1).all() and cut_n.min() <= 3 and cut_n.max() == P.GLOW_VIEW_SAMPLES
              and passes.max() > P.GLOW_VIEW_SAMPLES + 2 and np.nanmin(widths) > 0
              and np.abs(np.nansum(widths, 1) - 1).max() < 1e-5 and there < 2e-5 and known < 2e-5 and place_ok,
              f"passes {passes.min()}-{passes.max()}, sum off by {np.abs(np.nansum(widths, 1) - 1).max():.2g}, shortest "
              f"{np.nanmin(widths):.2g}, cuts off by {max(there, known):.2g}")
        check(f"{name}: the loop's phis and its way out",
              all(f"  %mod.lmn.{a} = phi {t} [ %mod.lmn.{b_}, %mod.gg.loop ], [ " in patched for a, b_, t in (
                  ("vb", "vnx", "float"), ("vfi", "vfi1", "float"), ("vn", "vn1", "i32"), ("va0", "vq0", "float"),
                  ("va1", "vq1", "float"), ("va2", "vq2", "float")))
              and "  br i1 %mod.lmn.vmore, label %mod.gg.loop, label %mod.gg.end" in patched
              and all(f"  %mod.lmn.gg{c} = phi float [ %mod.lmn.vx{c}, %mod.gg.end ], [ %mod.lmn.vk{c}, %mod.lm.pt ]" in patched
                      for c in range(3)))
        # the lattice (GLOW_LAT_*): its light instead of the walk while it is fresh
        check(f"{name}: the lattice's branch: its light when it is fresh (alone without lamps), else the view walked",
              "  br i1 %mod.lmn.glat, label %mod.vl.go, label %mod.lm.pf" in patched
              and "  br i1 %mod.lmn.has, label %mod.lm.pf, label %mod.lm.done" in patched
              and "  br i1 %mod.lmn.gwalk, label %mod.gg.go, label %mod.lm.pfj" in patched
              and "  %mod.lmn.gwalk = and i1 %mod.lmn.gmap, %mod.lmn.gnl" in patched
              and "  %mod.lmn.gnl = xor i1 %mod.lmn.glat, true" in patched
              and all(f"  %mod.lmn.vk{c} = phi float [ %mod.lmn.vl{c}, %mod.vl.go ], [ 0.000000e+00, %mod.lm.pv ]" in patched
                      and f"[ %mod.lmn.gg{c}, %mod.lm.pfj ], [ %mod.lmn.vl{c}, %mod.vl.go ], [ 0.000000e+00, %mod.lm.px ]" in patched
                      for c in range(3)))
        nx_, ny_, kn = P.FOG_PROFILE_N[0], P.FOG_PROFILE_N[1], P.GLOW_LAT_K
        lrng = np.random.default_rng(49)
        nodes = np.cumsum(lrng.uniform(0, 1, (ny_, nx_, kn, 4)) * lrng.choice([0.0, 1.0], (ny_, nx_, kn, 1), p=[0.2, 0.8]), 2)
        nodes[:, :, 0] = 0.0
        nodes[..., 3] = 1 - np.exp(-nodes[..., 3] * 0.2)
        nodes = nodes.astype(F)
        l_eye = lrng.choice([-40.0, 1.5, 25.0, 180.0, 900.0], LANES) * lrng.uniform(0.5, 1, LANES)
        l_plane = lrng.uniform(-0.02, 0.02, (LANES, 2))
        l_uv = lrng.uniform(-0.02, 1.02, (LANES, 2))
        l_uv[:8] = [(0.0, 0.0), (1.0, 1.0), (0.5 / nx_, 0.5 / ny_), (1 - 0.5 / nx_, 1 - 0.5 / ny_)] * 2
        # (a view: three rows at right angles, the view's row the longest; the projection's scales)
        l_rot = np.linalg.qr(lrng.normal(size=(3, 3)))[0].astype(F)
        l_170, l_171 = F(1.21), F(2.15)
        l_s = lrng.choice([0.3, 4.0, 40.0, P.LAMP_S_END], LANES) * lrng.uniform(0.2, 1, LANES)
        l_s[:4] = P.LAMP_S_END
        l_al = lrng.uniform(0, 1, LANES)
        l_al[::7] = 1.0
        l_seeds = {"%mod.lmn.lu": l_uv[:, 0].astype(F), "%mod.lmn.lv": l_uv[:, 1].astype(F), "%mod.lmn.ls": l_s.astype(F),
                   "%mod.lmn.lal": l_al.astype(F), "%mod.lmn.lh0": l_eye.astype(F), "%mod.lmn.lh1": l_plane[:, 0].astype(F),
                   "%mod.lmn.lh2": l_plane[:, 1].astype(F), "%mod.lmn.l170": np.full(LANES, l_170, F),
                   "%mod.lmn.l171": np.full(LANES, l_171, F),
                   **{f"%mod.lmn.lr{r}{c}": np.full(LANES, l_rot[r, c], F) for r in range(3) for c in range(3)}}

        def lat_buffer(word0=P.GLOW_LAT_MAGIC16 << 16 | frame, mark=None):
            w = np.zeros((P.GLOW_LAT_REGION + P.GLOW_LAT_HEADER) // 4 + nodes.size, np.uint32)
            w[:P.GLOW_REGION // 4 + len(packed)] = buffer(mark).view(np.uint32)
            w[P.GLOW_LAT_REGION // 4] = word0
            w[(P.GLOW_LAT_REGION + P.GLOW_LAT_HEADER) // 4:] = nodes.ravel().view(np.uint32)
            return w.view(F)
        vblock = patched[patched.index("mod.vl.go:"):patched.index("mod.lm.pf:")]
        laddrs = re.findall(r"rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle \S+, i32 (%mod\.vl\.\d+), i32 undef, i8 15", vblock)
        lbuf = lat_buffer()
        lout = run(on, lbuf, [f"%mod.lmn.vl{c}" for c in range(3)] + laddrs, l_seeds)
        lgot = np.stack(lout[:3], 1).astype(float)
        f32 = lambda a: a.astype(F).astype(float)  # noqa: E731
        lwant = np.stack([LAT.read(nodes.astype(float), f32(l_eye[i:i + 1])[0], f32(l_plane[i]), f32(l_uv[i:i + 1]),
                                   f32(l_s[i:i + 1]), f32(l_al[i:i + 1]), l_rot.astype(float), float(l_170),
                                   float(l_171))[0][0] for i in range(LANES)])
        lerr = np.abs(lgot - lwant) / (np.abs(lwant) + 1e-3 * lwant.max())
        check(f"{name}: the lattice's light at {LANES} pixels, as the model's", np.isfinite(lgot).all() and lerr.max() < 2e-3,
              f"worst {lerr.max():.5f}")
        lvals = np.concatenate([np.ravel(x) for x in lout[3:]]).astype(np.int64)
        l_lo = P.GLOW_LAT_REGION + P.GLOW_LAT_HEADER
        l_hi = l_lo + nx_ * ny_ * kn * 16 - 16
        check(f"{name}: {len(laddrs)} lattice loads, every one inside its nodes; no store",
              len(laddrs) == 8 and lvals.min() >= l_lo and lvals.max() <= l_hi and (lvals % 16 == 0).all()
              and "Store" not in vblock and "rawBufferLoad" in vblock
              and not re.search(r"rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle \S+, i32 \d+,", vblock),
              f"{lvals.min():#x}..{lvals.max():#x} in {l_lo:#x}..{l_hi:#x}")
        nan_seeds = dict(l_seeds)
        nan_seeds["%mod.lmn.ls"] = np.where(np.arange(LANES) % 3 == 0, np.nan, l_s).astype(F)
        nan_seeds["%mod.lmn.lu"] = np.where(np.arange(LANES) % 5 == 0, np.nan, l_uv[:, 0]).astype(F)
        nvals = np.concatenate([np.ravel(x) for x in run(on, lbuf, laddrs, nan_seeds)]).astype(np.int64)
        check(f"{name}: the lattice's loads stay inside for NaN depths and places", nvals.min() >= l_lo and nvals.max() <= l_hi)
        for what, flags, buf, want_on in (
                ("fresh", on, lbuf, True),
                (f"{P.GLOW_LAT_FRESH_FRAMES} frames old", on, lat_buffer(P.GLOW_LAT_MAGIC16 << 16 | (frame - P.GLOW_LAT_FRESH_FRAMES)), True),
                ("older", on, lat_buffer(P.GLOW_LAT_MAGIC16 << 16 | (frame - P.GLOW_LAT_FRESH_FRAMES - 1)), False),
                ("never written", on, lat_buffer(0), False), ("another mark", on, lat_buffer(0x4C57 << 16 | frame), False),
                ("the map's anchor stale", on, lat_buffer(mark=serial << 16 | (frame - P.GLOW_FRESH_FRAMES - 1)), False),
                ("the bit off", on & ~P.GROUND_GLOW_BIT, lbuf, False)):
            gl, gw, gm = run(flags, buf, ["%mod.lmn.glat", "%mod.lmn.gwalk", "%mod.lmn.gmap"])
            gl, gw, gm = (np.asarray(x, bool) for x in (gl, gw, gm))
            check(f"{name}: the lattice {what}: {'read' if want_on else 'not read'}", gl.all() == want_on and gl.any() == want_on
                  and (gw == (gm & ~gl)).all())
        block = patched[patched.index("mod.gg.go:"):patched.index("mod.lm.pfj:")]
        addrs = re.findall(r"rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle \S+, i32 (%mod\.gv\.\d+), i32 undef, i8 15", block)
        seen = []
        got = light(on, buffer(), (addrs, seen))
        err = np.abs(got - want) / (np.abs(want).max(1, keepdims=True) + 1e-9 * want.max())
        lit = want.max(1) > 0
        check(f"{name}: the map's light at {LANES} views' points, as the model's", np.isfinite(got).all() and err.max() < 2e-3,
              f"worst {err.max():.5f}; {int(lit.sum())} lit, brightest {want.max():.4g}")
        # the map took a nearer anchor: until that one writes, the anchor before's mark and place count
        was = (serial + 5, (build + np.array([40.0, 1.5, -900.0])).astype(F))
        got2 = light(on, buffer(mark=was[0] << 16 | frame, before=was))
        err2 = np.abs(got2 - want) / (np.abs(want).max(1, keepdims=True) + 1e-9 * want.max())
        g3, = run(on, buffer(mark=(serial + 9) << 16 | frame, before=was), ["%mod.lmn.gmap"])
        g4, = run(on, buffer(before=was), ["%mod.lmn.gmap"])
        got4 = light(on, buffer(before=was))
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
        check(f"{name}: the map's header, the anchor and the lattice's header read only with the bit set",
              sorted(int(a) for _, a in sel) == [P.LIGHT_ANCHOR, P.GLOW_REGION, P.GLOW_LAT_REGION, P.FOG_RES_REGION]
              and len({c for c, a in sel if int(a) != P.FOG_RES_REGION}) == 1 and len({c for c, _ in sel}) == 2
              and f"i32 {P.GLOW_REGION}, i32 undef" not in patched and f"i32 {P.LIGHT_ANCHOR}, i32 undef" not in patched
              and f"i32 {P.GLOW_LAT_REGION}, i32 undef" not in patched)
        g, = run(on, buffer(mark=serial << 16 | (frame - P.GLOW_FRESH_FRAMES)), ["%mod.lmn.gmap"])
        check(f"{name}: an anchor {P.GLOW_FRESH_FRAMES} frames old still counts", np.asarray(g, bool).all())
        # every load of the map: inside its cells
        lo, hi = P.GLOW_REGION + P.GLOW_HEADER, P.GLOW_REGION + P.GLOW_HEADER + P.GLOW_SLICES * P.GLOW_N ** 2 * 16 - 16
        fixed = re.findall(r"rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle \S+, i32 (\d+), i32 undef, i8 15", block)
        vals = np.concatenate(seen)
        check(f"{name}: {len(addrs)} map loads, every one inside the map's cells; the header's two",
              len(addrs) == 2 and len(vals) == 2 * LANES * P.GLOW_VIEW_PIECES and vals.min() >= lo and vals.max() <= hi and (vals % 16 == 0).all()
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
          and const(cpp, "kDebugBufferSize") == "52 * 1024 * 1024"
          and P.GLOW_REGION + P.GLOW_HEADER + P.GLOW_SLICES * P.GLOW_N ** 2 * 16 <= P.GLOW_LAT_REGION
          and const(cpp, "kGlowLatticeRegion") == f"{P.GLOW_LAT_REGION:#x}"
          and P.GLOW_LAT_REGION + P.GLOW_LAT_HEADER + P.FOG_PROFILE_N[0] * P.FOG_PROFILE_N[1] * P.GLOW_LAT_K * 16 <= 52 << 20)
    check("the builder's constants", const(hdr, "kN") == str(P.GLOW_N) and const(hdr, "kCellM") == f"{P.GLOW_CELL_M}f"
          and const(hdr, "kSlices") == str(P.GLOW_SLICES) and const(hdr, "kHeight0") == f"{P.GLOW_HEIGHT0}f"
          and const(hdr, "kHeightBase") == f"{P.GLOW_HEIGHT_BASE}f" and const(hdr, "kMagic") == f"{P.GLOW_MAGIC:#x}".replace("0x", "0x").upper().replace("0X", "0x")
          and const(hdr, "kHeaderBytes") == str(P.GLOW_HEADER) and const(hdr, "kPackBias") == str(P.GLOW_PACK_BIAS)
          and const(hdr, "kKindAirport") == str(P.LIGHT_AIRPORT_STRIDE)
          and const(hdr, "kWordTurn") == str(5 + P.LIGHT_POINT_RAW_WORDS + P.LIGHT_POINT_OUT_WORDS)
          and const(hdr, "kRecordWords") == str(P.LIGHT_POINT_BYTES // 4) and G.GLOW_HEIGHT0 == P.GLOW_HEIGHT0
          and G.GLOW_HEIGHT_BASE == P.GLOW_HEIGHT_BASE and G.PACK_BIAS == P.GLOW_PACK_BIAS,
          str([const(hdr, n) for n in ("kN", "kCellM", "kSlices", "kHeight0", "kHeightBase", "kMagic", "kHeaderBytes", "kPackBias", "kKindAirport", "kWordTurn", "kRecordWords")]))
    check("the add-on's switch: the strength (C49), in every build", "const bool can = strength > 0.0f" in cpp
          and "load_tunable('C', 49, 2.5f)" in cpp)
    print("All good." if not bad else f"{bad} FAILED")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
