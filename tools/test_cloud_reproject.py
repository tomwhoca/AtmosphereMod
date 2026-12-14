"""Check the clouds' fill-in patch (patch_dxil.patch_cloud_reproject): with graphics DebugCapture CLOUD_FILL_BIT the
far slab's release is held where the history is younger than a change (the change at the 4 taps against the
history where each lands, counted where the history there is an untouched copy, or the young mark in the history's
alpha; against a float64 reference), the marks written into output 0's alpha (its fp16's two lowest bits, the value
moved by at most 4 fp16 steps), the history's colour clamped premultiplied to the box of the taps MSFS leaves in,
and MSFS's rejection by the scene's depth skipped where the scene changed only behind the clouds; without it,
exactly stock. And the developers' view (their builds only): CLOUD_FILL_VIEW_BIT tints each pixel by the way MSFS
filled it (the change then the alpha's alone), and changes nothing without its bit; users' builds store the colour
as MSFS does.

    python tools/test_cloud_reproject.py

For every ph_volumetric_clouds_reproject variant in extracted/disasm, with random taps (premultiplied colour,
alpha, some left out of the box by MSFS's depth test, some nearly transparent), history and the clamped alpha: the
written colour against a float64 reference, and bit for bit against the stock IR without the bit. Also the point
of it: where thin bright and dense darker samples meet, MSFS's clamp can write a colour above every tap's, ours
never does.
"""

import re
import sys
import warnings
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
from test_medium_patch import Evaluator, F  # noqa: E402

DISASM = ROOT / "extracted" / "disasm" / "ph_volumetric_clouds_reproject"
N = 4096
NAN = np.float32(np.nan)
warnings.filterwarnings("ignore", "All-NaN slice")


def Ev(text, cbs, seeds, sampler=None, gather=None):
    """The evaluator with DXIL's min and max: MSFS leaves taps out of the box by NaN marks."""
    return Evaluator(text, cbs, seeds, dxil_minmax=True, sampler=sampler, gather=gather)


def mod_params(flags: int) -> np.ndarray:
    m = np.zeros((4, 4), F)
    m[0, 0] = np.array([flags], np.uint32).view(F)[0]
    return m


def check(crc: str, stock: str, rng) -> list:
    failures = []
    patched, _ = P.patch_cloud_reproject(stock)
    clamps = P.find_reproject_clamps(P.Ir(stock))
    taps = len(clamps[0]["taps"])
    # per tap: alpha (some nearly transparent), in the box or left out, a luminance per unit alpha (thin edges
    # brighter); the premultiplied colour x = L a
    alpha = np.where(rng.random((taps, N)) < 0.1, rng.random((taps, N)) * 2e-5, rng.random((taps, N))).astype(F)
    keep = rng.random((taps, N)) < 0.8
    keep[0, rng.random(N) < 0.02] = False  # (now and then none left in: MSFS passes the history through)
    lum = (rng.uniform(0.5, 3.0, (taps, N)) * (1.5 - alpha)).astype(F)
    h_alpha = rng.random(N).astype(F)
    h_alpha[rng.random(N) < 0.05] = 0.0
    seeds = {}
    ref_lo, ref_hi, hist = [], [], []
    for k, c in enumerate(clamps):
        tint = F(1.0 - 0.1 * k)
        x = (lum * alpha * tint).astype(F)
        for i, (phi, value) in enumerate(zip(c["taps"], c["values"])):
            seeds[value] = x[i]
            unpre = np.where(alpha[i] > F(1e-5), x[i] / np.maximum(alpha[i], F(1e-30)), x[i]).astype(F)
            seeds[phi] = np.where(keep[i], unpre, NAN).astype(F)
        xh = (rng.uniform(0.3, 4.0, N) * h_alpha * tint).astype(F)
        seeds[c["history"]] = xh
        seeds[ir_phi(stock, c)] = np.where(h_alpha > 0, xh / np.maximum(h_alpha, F(1e-30)), xh).astype(F)
        xs = np.where(keep, x.astype(np.float64), np.nan)
        with np.errstate(all="ignore"):
            ref_lo.append(np.nanmin(xs, axis=0))
            ref_hi.append(np.nanmax(xs, axis=0))
        hist.append(xh.astype(np.float64))
    # the clamped alpha (MSFS's, unchanged by the patch): seeded
    a_box = np.where(keep, np.where(alpha > F(1e-5), alpha, 0.0), np.nan)
    with np.errstate(all="ignore"):
        a_lo, a_hi = np.nanmin(a_box, axis=0), np.nanmax(a_box, axis=0)
    a_cl = np.where(np.isnan(a_lo), h_alpha, np.minimum(np.maximum(h_alpha, a_lo), a_hi)).astype(F)
    seeds[clamps[0]["alpha"]] = a_cl
    off = {"b0 space50": mod_params(0)}
    on = {"b0 space50": mod_params(P.CLOUD_FILL_BIT | 64)}
    worst, over_stock, over_ours = 0.0, 0, 0
    for k, c in enumerate(clamps):
        want_stock = Ev(stock, off, dict(seeds))(c["out"])
        got_off = Ev(patched, off, dict(seeds))(c["out"])
        if not np.array_equal(got_off.view(np.uint32), want_stock.view(np.uint32)):
            failures.append(f"{crc} channel {k}: {np.sum(got_off != want_stock)} of {N} differ from stock without the bit")
        got = Ev(patched, on, dict(seeds))(c["out"]).astype(np.float64)
        lo, hi = ref_lo[k], ref_hi[k]
        ref = np.where(np.isnan(lo), hist[k], np.minimum(np.maximum(hist[k], lo), hi))
        err = np.abs(got - ref)
        worst = max(worst, float(err.max()))
        if err.max() > 1e-6 * max(1.0, float(np.abs(ref).max())):
            i = int(err.argmax())
            failures.append(f"{crc} channel {k}: off by {err.max():.3g} (got {got[i]:.6g}, want {ref[i]:.6g})")
        # the point of it: above every tap left in (where some are)
        has = ~np.isnan(hi)
        over_stock += int(np.sum(has & (want_stock.astype(np.float64) > hi * (1 + 1e-5) + 1e-7)))
        over_ours += int(np.sum(has & (got > hi * (1 + 1e-5) + 1e-7)))
    if over_ours:
        failures.append(f"{crc}: {over_ours} colours above every tap with the bit")
    if not over_stock:
        failures.append(f"{crc}: MSFS's clamp never wrote a colour above every tap (the case isn't exercised)")
    print(f"{crc}: worst error {worst:.2g}; above every tap: stock {over_stock}, ours {over_ours} of {3 * N}")
    failures += check_aids(crc, P.patch_cloud_reproject(stock, view=True)[0], rng)
    ours, theirs = stores_of(patched), stores_of(stock)
    if "%mod.rv." in patched or "%mod.rp.way" in patched or ours[:3] != theirs[:3] or \
            ours[3] != theirs[3] and not ours[3].startswith("%mod.ry."):
        failures.append(f"{crc}: the users' build has the view")
    if "%mod.rp.w0" in patched:
        for view in (False, True):
            failures += check_hold(crc, stock, P.patch_cloud_reproject(stock, view=view)[0] if view else patched,
                                   rng, view)
        failures += check_marks(crc, stock, patched, rng)
    elif ours[3] != theirs[3] or "legacyF32ToF16" in patched:
        failures.append(f"{crc}: no release, yet the marks")
    failures += check_sky(crc, stock, patched, rng)
    return failures


HIST_SIZE = (1712, 960)


def history_texture(u, v, *rest):
    """A smooth mock history (premultiplied r, g, b, alpha): the fresh taps of an unchanged cloud, empty (all 0) in
    bands (the far slab where the march stopped: an empty texel counts, touched or not)."""
    u, v = np.asarray(u, np.float64), np.asarray(v, np.float64)
    a = 0.5 + 0.45 * np.sin(9 * u + 5 * v)
    a = np.where(np.sin(23 * u - 31 * v) > 0.5, 0.0, a)
    return np.stack([a * (1.0 + 0.3 * np.sin(4 * u - 3 * v + k)) for k in range(3)] + [a], -1)


def touched(x, y):
    """The mock history's FILL_MARK_COPY bit per texel: set in about 3 of 10."""
    return (np.asarray(x, np.int64) * 7 + np.asarray(y, np.int64) * 13) % 10 < 3


def history_texel(x, y):
    """The mock history's texel (x, y): history_texture at its centre, as fp16, the alpha's FILL_MARK_COPY bit
    touched()'s."""
    rgba = history_texture((np.asarray(x) + 0.5) / HIST_SIZE[0], (np.asarray(y) + 0.5) / HIST_SIZE[1])
    rgba = rgba.astype(np.float16)
    a = rgba[..., 3].view(np.uint16)
    rgba[..., 3] = np.where(touched(x, y), a | P.FILL_MARK_COPY, a & ~np.uint16(P.FILL_MARK_COPY)).astype(
        np.uint16).view(np.float16)
    return rgba.astype(F)


def history_gather(u, v, third, channel):
    """textureGather of the mock history: one channel of the 4 texels around (u, v), in D3D's order (x0, y1),
    (x1, y1), (x1, y0), (x0, y0), clamped to the edge."""
    x0 = np.floor(np.asarray(u, np.float64) * HIST_SIZE[0] - 0.5).astype(np.int64)
    y0 = np.floor(np.asarray(v, np.float64) * HIST_SIZE[1] - 0.5).astype(np.int64)
    xs = [np.clip(x, 0, HIST_SIZE[0] - 1) for x in (x0, x0 + 1, x0 + 1, x0)]
    ys = [np.clip(y, 0, HIST_SIZE[1] - 1) for y in (y0 + 1, y0 + 1, y0, y0)]
    return np.stack([history_texel(x, y)[..., channel] for x, y in zip(xs, ys)], -1)


def check_hold(crc: str, stock: str, patched: str, rng, view: bool = False) -> list:
    """The far release with CLOUD_FILL_BIT (notes above patch_dxil.FILL_CHANGE): MSFS's weight times 1 - max(the
    change at the 4 taps (against the range of the history's 4 texels where each lands), counted where each of those
    is an untouched copy or empty, the young mark of the history's
    alpha), the change only where MSFS releases at all; the marks the clamp's way passes on. Without the bit (or with
    the view's alone) MSFS's weight, bit for bit. view: the developers' build, the change with the view's bit the
    alpha's alone."""
    failures = []
    ir = P.Ir(patched)
    soft = re.compile(r"\s+(%[\w.]+) = select i1 %mod\.rh\.\d+, float %mod\.rp\.ws, float %mod\.rp\.w0$")
    w = next((m[1] for line in ir.lines if (m := soft.match(line))), None)
    if not w:
        return [f"{crc}: no soft release after MSFS's"]
    sir = P.Ir(stock)
    taps = P.find_reproject_taps(sir, P.find_reproject_clamps(sir))
    hist = P.find_history_reads(sir)
    seeds = {}
    w0 = np.where(rng.random(N) < 0.2, 0.0, np.where(rng.random(N) < 0.3, 1.0, rng.random(N))).astype(F)
    seeds["%mod.rp.w0"] = w0
    pos = [rng.uniform(10.0, 400.0, N).astype(F) for _ in range(2)]
    size = [np.full(N, float(s), F) for s in HIST_SIZE]
    uv = [rng.uniform(0.05, 0.95, N).astype(F) for _ in range(2)]
    edge = rng.random(N) < 0.05  # (now and then the pixel at the history's edge: some taps land off it)
    uv[0] = np.where(edge, np.where(rng.random(N) < 0.5, 0.0005, 0.9995), uv[0]).astype(F)
    for names, vals in ((taps["pos"], pos), (hist["size"], size), (hist["uv"], uv)):
        for n, x in zip(names, vals):
            seeds[n] = x
    if hist["third"] != "undef":
        seeds[hist["third"]] = np.zeros(N, F)
    # the history's alpha at the pixel, as fp16 (MSFS's point read): its two lowest bits the marks
    young = rng.random(N) < 0.3
    copy_bit = rng.random(N) < 0.4
    bits = rng.random(N).astype(np.float16).view(np.uint16) & 0xFFFC
    bits = (bits | np.where(young, P.FILL_MARK_YOUNG, 0) | np.where(copy_bit, P.FILL_MARK_COPY, 0)).astype(np.uint16)
    seeds[hist["alpha"]] = bits.view(np.float16).astype(F)
    # fresh taps: the history where each lands, unchanged, a little noisy, changed, or exactly one of the 4 texels
    # around it (detail of a pixel, the place between texels: no change)
    kind = rng.integers(0, 4, N)
    frac = [p.astype(np.float64) - np.floor(p) for p in pos]
    per = []
    counted_empty = [0]  # (taps counted only through empty, touched texels: the case is exercised)
    for t in taps["taps"]:
        if t["values"][3] is None:
            return [f"{crc}: tap {t['offset']}'s alpha isn't extracted"]
        comp = [sir.resret[v][1] for v in t["values"][:3]] + [3]  # (each value's channel: the clamps' IR order)
        tuv = [uv[a].astype(np.float64) + 4.0 * (t["offset"][a] - frac[a]) / size[a] for a in range(2)]
        # (as the shader computes it, in float32)
        tuv32 = [(F(4.0) * (F(t["offset"][a]) - (pos[a] - np.floor(pos[a])).astype(F))) * (F(1.0) / size[a]) + uv[a]
                 for a in range(2)]
        h = history_texture(*tuv)
        noise = np.where(kind == 1, 0.02, 0.0)[:, None] * rng.uniform(-1, 1, (N, 4))
        new = rng.random((N, 4)) * np.array([1.5, 1.5, 1.5, 1.0])
        f = np.where((kind == 2)[:, None], new, np.clip(h + noise, 0, None)).astype(F)
        pick = rng.integers(0, 4, N)
        texel = np.stack([history_gather(*tuv32, None, ch)[np.arange(N), pick] for ch in range(4)], -1)
        f = np.where((kind == 3)[:, None], texel, f).astype(F)
        for k in range(4):
            seeds[t["values"][k]] = f[:, comp[k]]
        f = f.astype(np.float64)
        on_hist = np.all([(u >= 0) & (u < 1) for u in tuv32], axis=0)
        ga, gg = (history_gather(*tuv32, None, ch).astype(np.float64) for ch in (3, 1))
        gbits = ga.astype(np.float16).view(np.uint16)
        empty = (gbits & 0xFFFC) < np.float16(P.FILL_EMPTY_ALPHA).view(np.uint16)
        counted = on_hist & np.all(((gbits & P.FILL_MARK_COPY) == 0) | empty, axis=1)
        counted_empty[0] += int(np.sum(on_hist & np.all(empty, axis=1) & np.any(gbits & P.FILL_MARK_COPY, axis=1)))
        ex = [np.maximum(np.maximum(x - g.max(1), g.min(1) - x), 0.0) for x, g in ((f[:, 3], ga), (f[:, 1], gg))]
        per.append((ex, np.maximum(f[:, 1], gg.max(1)), counted))
    bright = np.maximum(np.max([p[1] for p in per], axis=0), 1e-6)
    if any(np.any((kind == 3) & (np.maximum(ea, eg) > 0)) for (ea, eg), _, _ in per):
        failures.append(f"{crc}: a texel's own value lies outside its texels' range (the reference)")
    c = {}
    for alpha_only in (False, True):
        total, count = np.zeros(N), np.zeros(N)
        for (ea, eg), _, counted in per:
            dt = ea if alpha_only else np.maximum(ea, np.minimum(eg / bright, 1.0))
            total += np.where(counted, dt, 0.0)
            count += counted
        c[alpha_only] = np.clip((total / np.maximum(count, 1) - P.FILL_CHANGE[0]) / P.FILL_CHANGE[1], 0, 1)
    for bits_on in (0, P.CLOUD_FILL_VIEW_BIT, P.CLOUD_FILL_BIT, P.CLOUD_FILL_BIT | P.CLOUD_FILL_VIEW_BIT):
        cbs = {"b0 space50": mod_params(bits_on | 64)}
        ev = Ev(patched, cbs, dict(seeds), gather=history_gather)
        got = ev(w)
        if not bits_on & P.CLOUD_FILL_BIT:
            if not np.array_equal(got.view(np.uint32), w0.view(np.uint32)):
                failures.append(f"{crc} release, flags {bits_on:#x}: {np.sum(got != w0)} of {N} not MSFS's")
            continue
        cc = np.where(w0 > 0, c[view and bool(bits_on & P.CLOUD_FILL_VIEW_BIT)], 0.0)
        want = w0 * (1 - np.maximum(cc, young))
        err = np.abs(got - want)
        if err.max() > 1e-4:
            i = int(err.argmax())
            failures.append(f"{crc} release{' (view)' if view else ''}, flags {bits_on:#x}: off by {err.max():.3g} "
                            f"(got {got[i]:.5g}, want {want[i]:.5g}; w0 {w0[i]:.4g}, change {cc[i]:.4g}, "
                            f"young {young[i]})")
        mark = ev("%mod.rp.mark").astype(np.int64)
        y_want = (cc >= P.FILL_STALE_SET) | young
        c_want = (got < 1.0) | copy_bit
        clear = np.abs(cc - P.FILL_STALE_SET) > 1e-3
        bad = np.sum(clear & (mark != np.where(y_want, P.FILL_MARK_YOUNG, 0) + np.where(c_want, P.FILL_MARK_COPY, 0)))
        if bad:
            failures.append(f"{crc} marks passed on{' (view)' if view else ''}, flags {bits_on:#x}: {bad} of {N} wrong")
    held = np.mean((w0 > 0) & (c[False] > 0) & ~young)
    if not counted_empty[0]:
        failures.append(f"{crc}: no tap counted through empty, touched texels (the case isn't exercised)")
    print(f"{crc}: the soft release{' (view build)' if view else ''} (changed taps hold it in {held:.0%} of the "
          f"lanes; {counted_empty[0]} taps on empty, touched texels): {'ok' if not failures else 'FAIL'}")
    return failures


def check_marks(crc: str, stock: str, patched: str, rng) -> list:
    """mark_history: output 0's alpha with CLOUD_FILL_BIT an fp16 value whose two lowest bits are the way's marks,
    within 0..1 and 4 fp16 steps of MSFS's; and per way the right marks (fresh 0, clamped %mod.rp.mark, others
    FILL_MARK_COPY). Without the bit MSFS's alpha, bit for bit."""
    failures = []
    ir = P.Ir(patched)
    out = stores_of(patched)[3]
    sir = P.Ir(stock)
    phis, _, stock_ways, clamp_block, _ = P.fill_ways(sir, P.find_reproject_clamps(sir))
    ways = {"%mod.rdg.join" if blk == clamp_block else blk: k for blk, k in stock_ways.items()}  # (the guard's join)
    alpha = phis[3]
    m = re.match(r"\s+%mod\.ry\.y = phi i32 (.*)$", ir.lines[ir.defs["%mod.ry.y"]])
    marks = dict((b, v) for v, b in re.findall(r"\[ (\S+), (%[\w.]+) \]", m[1])) if m else {}
    want_marks = {b: {0: "0", 2: "%mod.rp.mark"}.get(k, str(P.FILL_MARK_COPY)) for b, k in ways.items()}
    if marks != want_marks:
        failures.append(f"{crc}: the marks per way {marks}, want {want_marks}")
    a = rng.random(N).astype(F)
    special = np.array([0.0, 1.0, 1.0001, 2.0, -0.01, -0.0, np.nan, 1e-8, 0.99999, 65504.0, np.inf, 0.9985], F)
    a[:len(special)] = special
    a[len(special):2 * len(special)] = special
    y = rng.integers(0, 4, N).astype(np.int64)
    seeds = {alpha: a, "%mod.ry.y": y}
    for bits_on in (0, P.CLOUD_FILL_VIEW_BIT, P.CLOUD_FILL_BIT):
        got = Ev(patched, {"b0 space50": mod_params(bits_on | 64)}, dict(seeds))(out)
        if not bits_on & P.CLOUD_FILL_BIT:
            if not np.array_equal(got.view(np.uint32), a.view(np.uint32)):
                failures.append(f"{crc} alpha, flags {bits_on:#x}: not MSFS's")
            continue
        h = got.astype(np.float16)
        ref = np.clip(np.nan_to_num(a.astype(np.float64), nan=0.0), 0.0, 1.0)
        step = np.spacing(np.float16(ref).astype(np.float16)).astype(np.float64)
        bad = (h.astype(F) != got) | ((h.view(np.uint16) & 3) != y) | (got < 0) | (got > 1) | \
            (np.abs(got - ref) > 4 * np.maximum(step, 2.0 ** -24))
        if bad.any():
            i = int(np.argmax(bad))
            failures.append(f"{crc} alpha with the bit: {bad.sum()} of {N} wrong (alpha {a[i]}, marks {y[i]}, "
                            f"got {got[i]!r})")
    print(f"{crc}: the marks in the alpha: {'ok' if not failures else 'FAIL'}")
    return failures


def check_sky(crc: str, stock: str, patched: str, rng) -> list:
    """hold_sky_reject: MSFS's rejection by the scene's depth (any of the 4 gathered depths minus the pixel's above
    the tolerance) with CLOUD_FILL_BIT skipped where the nearest gathered depth, made linear (cw / (g - cz)), lies
    beyond the taps' farthest cloud; without the bit MSFS's, bit for bit."""
    failures = []
    s = P.find_sky_reject(P.Ir(stock))
    if not s:
        return [f"{crc}: no rejection by the scene's depth"]
    ir = P.Ir(patched)
    z = next(line for line in ir.lines if re.match(r"\s+%\d+ = zext i1 %mod\.sk\.\d+ to i32$", line))
    kept = re.search(r"zext i1 (\S+) to", z)[1]
    near_m, far = 0.059, 357000.0  # (capture 1342's projection: cw / (g - cz), near 5.9 cm, sky beyond ~357 km)
    cw, cz = F(near_m), F(-near_m / far)
    lin = rng.choice([30.0, 2e3, 5e4, 2e5, 1e6], (4, N)) * rng.uniform(0.8, 1.2, (4, N))
    g = (cw / lin + cz).astype(F)
    g[:, rng.random(N) < 0.3] = F(0.0)  # (sky in the gather)
    p = np.where(rng.random(N) < 0.5, F(0.0), g[0] * F(0.5)).astype(F)
    tol = np.where(p == 0, F(0.0), np.clip(p, 0, 1) * F(0.99998) + F(1e-4)).astype(F)
    cloud = rng.choice([3e3, 2e4, 6e4, 3e5], N).astype(F)
    sub = {ir.binops[b][1]: b for b in ir.binops if ir.binops[b][0] == "fsub" and ir.binops[b][1] in s["gather"]}
    seeds = {s["cz"]: np.full(N, cz, F), s["cw"]: np.full(N, cw, F), s["cloud"]: cloud}
    tol_name = re.search(r"fcmp fast ogt float \S+, (%\d+)$", ir.lines[ir.users(sub[s["gather"][0]])[0]])[1]
    seeds[tol_name] = tol
    for k, n in enumerate(s["gather"]):
        seeds[n] = g[k]
        seeds[sub[n]] = (g[k] - p).astype(F)
    rejected = np.any(g - p > tol, axis=0)
    with np.errstate(divide="ignore"):
        behind = cw / np.maximum(g.max(0) - cz, F(1e-30)) > cloud
    for bits_on in (0, P.CLOUD_FILL_BIT):
        got = Ev(patched, {"b0 space50": mod_params(bits_on | 64)}, dict(seeds))(kept).astype(bool)
        want = rejected & ~behind if bits_on else rejected
        if np.any(got != want):
            failures.append(f"{crc} the scene's depth test, flags {bits_on:#x}: {np.sum(got != want)} of {N} wrong")
    print(f"{crc}: the horizon's rejection (kept in {np.mean(rejected & behind):.0%} of the lanes): "
          f"{'ok' if not failures else 'FAIL'}")
    return failures


def stores_of(text: str) -> list:
    """What output 0 stores, per component."""
    return re.findall(r"storeOutput\.f32\(i32 5, i32 0, i32 0, i8 \d, float (%[\w.]+)\)", text)


def check_aids(crc: str, patched: str, rng) -> list:
    """The far slab's release held off (CLOUD_FILL_BIT) and the view of the ways (CLOUD_FILL_VIEW_BIT): each
    without its bit exactly what comes in, with it 0 and the colour times its way's tint."""
    failures = []
    ir = P.Ir(patched)
    stores = {}
    for line in ir.lines:
        if m := re.search(r"storeOutput\.f32\(i32 5, i32 0, i32 0, i8 (\d), float (%[\w.]+)\)", line):
            stores[int(m[1])] = m[2]
    # (each stored channel: the colour's phi times the view's factor)
    sources = [re.match(r"\s+\S+ = fmul fast float (%[\w.]+), ", ir.lines[ir.defs[stores[k]]])[1] for k in range(3)]
    way = rng.integers(0, 6, N).astype(np.int32)
    seeds = {"%mod.rv.way": way}
    colour = [rng.random(N).astype(F) for _ in range(3)]
    for s, c in zip(sources, colour):
        seeds[s] = c
    tint = np.array([P.FILL_VIEW_TINTS[k] for k in range(6)], F)
    for bits in (0, P.CLOUD_FILL_BIT, P.CLOUD_FILL_VIEW_BIT, P.CLOUD_FILL_VIEW_BIT | P.CLOUD_FILL_BIT):
        cbs = {"b0 space50": mod_params(bits | 64)}
        for ch in range(3):
            got = Ev(patched, cbs, dict(seeds))(stores[ch])
            want = colour[ch] * tint[way, ch] if bits & P.CLOUD_FILL_VIEW_BIT else colour[ch]
            exact = not bits & P.CLOUD_FILL_VIEW_BIT
            bad = np.sum(got.view(np.uint32) != want.astype(F).view(np.uint32)) if exact else \
                np.sum(np.abs(got - want) > 1e-6)
            if bad:
                failures.append(f"{crc} view, flags {bits:#x}, channel {ch}: {bad} of {N} wrong")
    if "%mod.rp.w0" in ir.defs:
        # (the way's code: 3 where the release, after the hold, is above half)
        if not re.search(r"%mod\.rp\.half = fcmp fast ogt float %\d+, 5\.000000e-01", patched):
            failures.append(f"{crc}: the view's way isn't from the held release")
        print(f"{crc}: the view's 6 ways: {'ok' if not failures else 'FAIL'}")
    else:
        print(f"{crc}: the view's 6 ways (no release: near): {'ok' if not failures else 'FAIL'}")
    return failures


def ir_phi(stock: str, c: dict) -> str:
    """The history's unpremultiplied phi: the clamp's h (FMin(FMax(h, lo), hi))."""
    ir = P.Ir(stock)
    for h, lo, hi in P.clamp_parts(ir, c["clamped"]):
        if P.unpremultiplied(ir, h):
            return h
    raise AssertionError(f"{c['clamped']}: no history phi")


def main() -> int:
    rng = np.random.default_rng(16)
    files = sorted(DISASM.glob("0x*.asm"))
    if not files:
        print(f"no stock shaders in {DISASM}")
        return 1
    failures = []
    for f in files:
        failures += check(f.name.split(".")[0], f.read_text(encoding="utf-8", errors="replace"), rng)
    for line in failures:
        print("FAIL", line)
    print(f"{len(files)} variants: {'all pass' if not failures else f'{len(failures)} failures'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
