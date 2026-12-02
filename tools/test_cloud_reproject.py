"""Check the clouds' fill-in patch (patch_dxil.patch_cloud_reproject): with graphics DebugCapture CLOUD_FILL_BIT the
far slab's release is held off and the history's colour clamped premultiplied to the box of the taps MSFS leaves in;
without it, exactly stock. And the developers' view (their builds only): CLOUD_FILL_VIEW_BIT tints each pixel by the
way MSFS filled it, and changes nothing without its bit; users' builds store the colour as MSFS does.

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


def Ev(text, cbs, seeds):
    """The evaluator with DXIL's min and max: MSFS leaves taps out of the box by NaN marks."""
    return Evaluator(text, cbs, seeds, dxil_minmax=True)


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
    if "%mod.rv." in patched or "%mod.rp.way" in patched or stores_of(patched) != stores_of(stock):
        failures.append(f"{crc}: the users' build has the view")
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
        held = re.compile(r"\s+(%[\w.]+) = select i1 %mod\.rh\.\d+, float 0\.000000e\+00, float %mod\.rp\.w0$")
        w = next((m for line in ir.lines if (m := held.match(line))), None)
        if not w or not ir.defs["%mod.rp.w0"] < ir.defs[w[1]] < ir.defs["%mod.rp.w0"] + 8:
            return failures + [f"{crc}: the held release isn't right after MSFS's"]
        w0 = rng.random(N).astype(F)
        for bits in (0, P.CLOUD_FILL_VIEW_BIT, P.CLOUD_FILL_BIT, P.CLOUD_FILL_BIT | P.CLOUD_FILL_VIEW_BIT):
            got = Ev(patched, {"b0 space50": mod_params(bits | 64)}, {"%mod.rp.w0": w0})(w[1])
            want = np.zeros(N, F) if bits & P.CLOUD_FILL_BIT else w0
            if not np.array_equal(got.view(np.uint32), want.view(np.uint32)):
                failures.append(f"{crc} release, flags {bits:#x}: {np.sum(got != want)} of {N} wrong")
        print(f"{crc}: the view's 6 ways and the release held: {'ok' if not failures else 'FAIL'}")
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
