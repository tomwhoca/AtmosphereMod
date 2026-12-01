"""Check the clouds' sky light scale (patch_dxil.apply_cloud_ambient, C43): the cloud renderer's ambient, its
(4/3) G factor, times k = 1 - sat(C0) (1 - C43), read from CloudParams float AMBIENT_FLOAT (where the add-on writes
1 - C43); exactly stock with Mod Clouds off, with C43 = 1, and with an add-on that doesn't write it (0 there).

    python tools/test_cloud_ambient.py                 # every variant, the lean and the full set
    python tools/test_cloud_ambient.py 0xbbe92631 ...  # some cloud renderer variants

For each variant, from the patched IR with the float32 interpreter: the multiply's value for random inputs at
several (C0, C43), against the stock product times k (bit for bit where k = 1); and that nothing else reads the
unscaled product.
"""

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
from test_medium_patch import Evaluator, F  # noqa: E402

DISASM = ROOT / "extracted" / "disasm"
N = 64
# (C0, C43 or None for an add-on that doesn't write it)
CASES = [(1.0, 1.0), (0.0, 0.05), (1.0, None), (0.0, None), (1.0, 0.05), (1.0, 0.0), (0.5, 0.2), (1.0, 2.0)]


def same(a, b):
    a, b = np.asarray(a, F), np.asarray(b, F)
    return a.shape == b.shape and np.array_equal(a.view(np.uint32), b.view(np.uint32))


def check_variant(crc, stock, lean, rng):
    failures = []
    what = f"{crc} {'lean' if lean else 'full'}"
    patched, _ = P.patch_clouds(stock, lean=lean)
    name = P.find_cloud_ambient(P.Ir(stock))
    out = P.Ir(patched)
    m = P.AMBIENT_MUL.match(out.lines[out.defs["%mod.amb.s"]])
    if not m:
        return [f"{what}: no %mod.amb.s, the stock multiply by 4/3"]
    g = m[2]
    users = [out.lines[i].strip() for i in out.users("%mod.amb.s")]
    if users != [f"{name} = fmul fast float %mod.amb.s, %mod.amb.k"]:
        failures.append(f"{what}: the unscaled ambient is read elsewhere: {users[:2]}")
    for c0, c43 in CASES:
        c = [0.0] * 36
        c[0] = c0
        gv = rng.uniform(0.0, 3.0, N).astype(F)
        ev = Evaluator(patched, {"b1 space50": P.cloud_cbuffer(c, c43), "b0 space50": np.zeros((4, 4))}, {g: gv})
        got = ev(name)
        stock_v = gv * F(4.0 / 3.0)
        k = 1.0 - min(max(c0, 0.0), 1.0) * (1.0 - (1.0 if c43 is None else c43))
        tag = f"C0 {c0}, C43 {c43}"
        if k == 1.0:
            if not same(got, stock_v):
                failures.append(f"{what}: not stock at {tag}: {got[:2]} not {stock_v[:2]}")
        elif not np.allclose(got, stock_v * F(k), rtol=2e-6, atol=0):
            failures.append(f"{what}: {tag}: {got[:2]} not {(stock_v * F(k))[:2]} (k {k})")
    return failures


def main():
    wanted = set(sys.argv[1:])
    files = sorted((DISASM / "ch_volumetric_clouds_render").glob("0x*.asm"))
    files = [f for f in files if not wanted or f.name.split(".")[0] in wanted]
    rng = np.random.default_rng(7)
    failures, n = [], 0
    for f in files:
        stock = f.read_text(encoding="utf-8", errors="replace")
        for lean in (True, False):
            failures += check_variant(f.name.split(".")[0], stock, lean, rng)
            n += 1
    for line in failures[:40]:
        print("FAIL:", line)
    print(f"{n} patched variants (lean and full), {len(CASES)} settings each: "
          + ("all checks passed" if not failures else f"{len(failures)} failure(s)"))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
