"""Check the cloud frustum volume's patch (patch_dxil.patch_cloud_frustum): the frustum pass's density taps with the
clouds' density (C16's slot, C17-C19, the temperature factor in C33's slot), as the view march's (apply_cloud_optical), and exactly stock while it's off;
its erosion noise untiled as the view march's (apply_cloud_untile, test_cloud_lighting.check_untile).

    python tools/test_cloud_frustum.py

For every ch_volumetric_clouds_frustrum_pass1 variant in extracted/disasm, with random taps (cloud term, boundary
ramp, altitude, rain) and the slices' spacing: the slice's transmittance from the patched IR against an independent
float64 version of the mapping, for several settings; with the density off (C16's slot <= 0, Mod Clouds off) it
must equal the stock IR's bit for bit.
"""

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
from test_medium_patch import Evaluator, F  # noqa: E402
from test_cloud_lighting import check_untile  # noqa: E402

DISASM = ROOT / "extracted" / "disasm" / "ch_volumetric_clouds_frustrum_pass1"
N = 4096


def tunables(c0=1.0, c16=0.0, c17=0.0, c18=0.0, c19=0.0, c33=0.0):
    c = [0.0] * 36
    c[0], c[16], c[17], c[18], c[19], c[33] = c0, c16, c17, c18, c19, c33
    return c


# (on: real clouds; thinner; denser on a cold day and the ice blend low; clamped, a warm day's clamped; off: C16 0,
# below 0, Mod Clouds off)
ON = [tunables(c16=1.0, c17=0.33, c19=1.5), tunables(c16=0.5, c17=0.33),
      tunables(c16=2.0, c17=0.2, c18=3000.0, c19=3.0, c33=0.7),
      tunables(c0=0.5, c16=30.0, c17=5.0, c19=40.0, c33=9.0)]
OFF = [tunables(), tunables(c16=-1.0, c17=0.33), tunables(c0=0.0, c16=2.0, c17=0.33)]


def reference_sigma(sigma, h, c):
    """sigma' (1/m) for the stock extinction sigma at altitude h (m): notes in apply_cloud_optical."""
    temp = min(max(c[33], P.DENSITY_TEMP_RANGE[0]), P.DENSITY_TEMP_RANGE[1]) if c[33] > 0 else 1.0
    k = max(min(max(c[16], 0.0), P.DENSITY_MAX), 1.0) * temp * P.CLOUD_DENSITY_K  # (below 1: the view's shell)
    g = 1.0 if c[17] <= 0 else min(max(c[17], 0.2), 1.0)
    ice_h = P.OPTICAL_ICE_DEFAULT_M if c[18] <= 0 else c[18]
    ice_k = 1.0 if c[19] <= 0 else min(max(c[19], 0.0), 20.0)
    liquid = k * (sigma / P.OPTICAL_REF) ** g
    w = np.clip((h - ice_h + P.OPTICAL_ICE_BLEND_M) / P.OPTICAL_ICE_BLEND_M, 0.0, 1.0)
    return liquid + (sigma * ice_k - liquid) * w  # (no cap per step: patch_cloud_frustum)


def slice_exp(ir: P.Ir, taps: list) -> tuple:
    """The slice's transmittance exp2(n k' sum) and the sum's other terms (the rain), from the stock IR."""
    prods = {t["prod"] for t in taps}
    for name, (op, arg) in ir.unary.items():
        if op != P.OP_EXP or arg not in ir.binops:
            continue
        kind, a, b = ir.binops[arg]
        for s in (a, b):
            leaves, todo = [], [s]
            while todo:
                v = todo.pop()
                if v in ir.binops and ir.binops[v][0] == "fadd":
                    todo += ir.binops[v][1:]
                else:
                    leaves.append(v)
            if prods <= set(leaves):
                return name, [v for v in leaves if v not in prods]
    raise AssertionError("no slice transmittance over the taps")


def check(crc: str, stock: str, rng) -> list:
    failures = []
    patched, _ = P.patch_cloud_frustum(stock)
    ir = P.Ir(stock)
    taps = P.frustum_taps(ir)
    out, rain = slice_exp(ir, taps)
    step = taps[0]["step"]
    _, a, b = ir.binops[step]
    n, k = (a, b) if a.startswith("%") else (b, a)
    seeds = {n: (2 * rng.integers(0, 64, N) + 1).astype(F)}
    spacing = seeds[n].astype(np.float64) * float(P.literal_value(k))  # (the taps' spacing, a third of the slice)
    terms = []
    for t in taps:
        # the cloud term 0..1 (thin edges to cores, some empty), the ramp, altitudes from the ground to the cirrus
        c = np.where(rng.random(N) < 0.1, 0.0, rng.random(N) ** 3).astype(F)
        ramp = np.clip(rng.random(N) * 1.4, 0, 1).astype(F)
        h = rng.uniform(-200.0, 12000.0, N).astype(F)
        seeds.update({t["c"]: c, t["prod"] + ".ramp": ramp, t["height"]: h})
        terms.append((c, ramp, h))
    for r in rain:
        seeds[r] = (rng.random(N) ** 4 * 0.3).astype(F)
    # (the ramps by name: the product's other operand)
    for t in taps:
        _, a, b = ir.binops[t["prod"]]
        ramp = b if a == t["c"] else a
        seeds[ramp] = seeds.pop(t["prod"] + ".ramp")
    cbs = lambda c: {"b1 space50": P.cloud_cbuffer(c), "b0 space50": np.zeros((4, 4))}  # noqa: E731
    stock_t = Evaluator(stock, {}, dict(seeds))(out)
    for c in OFF:
        got = Evaluator(patched, cbs(c), dict(seeds))(out)
        if not np.array_equal(got.view(np.uint32), stock_t.view(np.uint32)):
            failures.append(f"{crc} off {c[0], c[16], c[17]}: {np.sum(got != stock_t)} of {N} differ from stock")
    rain_sum = sum(seeds[r].astype(np.float64) for r in rain)
    for c in ON:
        got = Evaluator(patched, cbs(c), dict(seeds))(out).astype(np.float64)
        total = rain_sum + sum(reference_sigma(F(P.FRUSTUM_SIGMA_SCALE) * cc.astype(np.float64), hh, c)
                               / P.FRUSTUM_SIGMA_SCALE * rr for cc, rr, hh in terms)
        ref = np.exp(-P.FRUSTUM_SIGMA_SCALE * spacing * total)
        err = np.abs(got - ref)
        if err.max() > 2e-5 + 1e-4 * ref.max():
            i = int(err.argmax())
            failures.append(f"{crc} {c[0], c[16], c[17], c[18], c[19]}: transmittance off by {err.max():.3g} "
                            f"(got {got[i]:.6g}, want {ref[i]:.6g})")
    # (the point of it, #28: with solid clouds the volume lets less through than stock, as the view march does;
    # with real densities, stock extinction up to about 0.01/m at a cumulus core, no rain, liquid clouds)
    real = dict(seeds)
    for t in taps:
        real[t["c"]] = (0.1 * rng.random(N) ** 2).astype(F)
        real[t["height"]] = rng.uniform(300.0, 2500.0, N).astype(F)
    for r in rain:
        real[r] = np.zeros(N, F)
    thin = Evaluator(stock, {}, dict(real))(out).astype(np.float64)
    dense = Evaluator(patched, cbs(ON[0]), dict(real))(out).astype(np.float64)
    if not dense.mean() < 0.5 * thin.mean():
        failures.append(f"{crc}: solid clouds let through {dense.mean():.3f} on average, stock {thin.mean():.3f}")
    # the erosion noise untiled as in the view march (the clouds the volume holds are the ones on screen)
    untile = []
    worst = check_untile(stock, patched, untile)
    failures += [f"{crc} {u}" for u in untile]
    if len(P.find_noise_lookups(P.Ir(stock))) != 3:
        failures.append(f"{crc}: {len(P.find_noise_lookups(P.Ir(stock)))} noise lookups (3 expected, one per tap)")
    print(f"{crc}: untiling max error {worst:.2f} m")
    return failures


def main() -> int:
    rng = np.random.default_rng(28)
    files = sorted(DISASM.glob("0x*.asm"))
    if not files:
        print(f"no stock shaders in {DISASM}")
        return 1
    failures = []
    for f in files:
        failures += check(f.name.split(".")[0], f.read_text(encoding="utf-8", errors="replace"), rng)
    for line in failures:
        print("FAIL", line)
    print(f"{len(files)} variants, {len(ON)} settings on and {len(OFF)} off: "
          f"{'all pass' if not failures else f'{len(failures)} failures'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
