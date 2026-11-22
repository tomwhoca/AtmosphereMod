"""Check moonlit clouds (patch_dxil.apply_cloud_moon in the cloud renderer, patch_dxil.patch_cloud_light_map in
MSFS's cloud light volume): at night the clouds' sunlight path takes the moon's direction, illuminance and extinction
map, its visibility S' scaled by the moon's share, the sim's flat moon term by the rest; exactly stock by day and
with Mod Clouds off.

    python tools/test_cloud_moon.py                 # every variant, the lean and the full set
    python tools/test_cloud_moon.py 0xbbe92631 ...  # some cloud renderer variants

For each sun height (day, just after the switch, during the fade, deep night) and Mod Clouds on or off, from the
patched IR with the float32 interpreter:
  - every read of the sun's direction (Light c0) and illuminance (c1): c0 and c1 by day or with Mod Clouds off, else
    c2 and c3, bit for bit;
  - the sun's extinction map: the sun's sample by day, the moon's (a copy at the same coordinates) at night;
  - S' as every use reads it: S' w, w = 1 by day, the moon's share at night (sat((-sin(sun) - s0) / (s1 - s0)));
    no use left of the unscaled S';
  - the sim's moon term X_c c3_c: times 1 by day, times 1 - share at night;
  - in the light volume (ch_cloudLightMap) the march's direction: c0 by day, c2 at night.
"""

import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
from test_medium_patch import Evaluator, F  # noqa: E402

DISASM = ROOT / "extracted" / "disasm"
N = 64
S0, S1 = (F(s) for s in P.MOON_SUN_SIN)
# (the sun's height sin: high, just above the switch, just below it, mid-fade, the fade's end, deep night)
SUN_Y = [0.5, 0.0, -0.1, -0.11, -0.14, -0.1737, -0.6]


def light_rows(sun_y, rng):
    """The Light cbuffer (176 bytes): c0 the sun's direction (height sun_y), c1 its illuminance, c2 the moon's
    direction, c3 its illuminance, the rest random."""
    rows = rng.uniform(-1.0, 1.0, (11, 4)).astype(np.float64)
    horiz = np.sqrt(max(1.0 - sun_y * sun_y, 0.0))
    rows[0, :3] = (0.6 * horiz, sun_y, -0.8 * horiz)
    rows[1, :3] = (144308.8, 128117.2, 122949.1)
    rows[2, :3] = (0.6199177, 0.4452192, 0.6461285)
    rows[3, :3] = (2.09295, 1.858119, 1.783166)
    return rows


def share_ref(sun_y):
    s = (F(0.0) - F(sun_y)) - S0
    return float(np.clip(F(s) * F(1.0 / (P.MOON_SUN_SIN[1] - P.MOON_SUN_SIN[0])), 0.0, 1.0))


def cbuffers(light, c0):
    c = [0.0] * 36
    c[0] = c0
    return {176: light, "b1 space50": P.cloud_cbuffer(c), "b0 space50": np.zeros((4, 4))}


def same(a, b):
    a, b = np.asarray(a, F), np.asarray(b, F)
    return a.shape == b.shape and np.array_equal(a.view(np.uint32), b.view(np.uint32))


def check_reads(what, patched, names, rng, failures, sun_e=None):
    """Every read of c0 (names: light_extracts' of the stock IR) and, with sun_e, of c1."""
    for y in SUN_Y:
        light = light_rows(y, rng)
        for c0 in (1.0, 0.0):
            night = y < -float(S0) and c0 > 0
            ev = Evaluator(patched, cbuffers(light, c0), {})
            for reg, group in ((0, names), (1, sun_e or {})):
                for k, vs in group.items():
                    want = F(light[reg + 2 if night else reg, k])
                    for v in vs:
                        got = ev(v)
                        if not same(got, want):
                            failures.append(f"{what}: {v} (c{reg}.{'xyz'[k]}) at sun {y}, C0 {c0}: {got} not {want}")


def check_variant(crc, stock, lean, rng):
    failures = []
    what = f"{crc} {'lean' if lean else 'full'}"
    patched, _ = P.patch_clouds(stock, lean=lean)
    ir, out = P.Ir(stock), P.Ir(patched)
    light = P.light_cbuffer(ir)
    site = P.find_cloud_moon(ir)
    check_reads(what, patched, P.light_extracts(ir, light, 0), rng, failures, P.light_extracts(ir, light, 1))
    sp = site["sprime"]
    left = [i for i in out.users(sp) if not out.lines[i].startswith("  %mod.mn.sw = ")]
    if left:
        failures.append(f"{what}: {len(left)} uses of the unscaled S' {sp}, e.g. {out.lines[left[0]].strip()[:90]}")
    m11 = P.SAMPLE.match(out.lines[out.defs[site["moon_sample"]]])
    mcopy = P.SAMPLE.match(out.lines[out.defs["%mod.mnt.v"]])
    if not (mcopy and mcopy[4] == m11[4]):
        failures.append(f"{what}: the moon map's copy isn't at the moon's coordinates")
    for h, hc in ((m11[2], mcopy[2]), (m11[3], mcopy[3])):
        a, b = (out.lines[out.defs[x]].split(" = ", 1)[1] for x in (h, hc))
        if a != b:
            failures.append(f"{what}: the copy's handle {hc} isn't the moon map's {h}")
    # the aircraft shadow's window (the sun's frame) only by day; at night the capsules along the moon
    if "%mod.shm.ok0" in out.defs:
        if out.lines[out.defs["%mod.shm.ok"]].strip() != "%mod.shm.ok = and i1 %mod.shm.ok0, %mod.mn.day":
            failures.append(f"{what}: the shadow window isn't switched off at night")
    elif "%mod.shm.ok" in out.defs:
        failures.append(f"{what}: the shadow window has no night switch")
    # ... and its gate's header (the sun's terrain shadow at the camera): 1 at night
    night_flag = re.match(r"\s+%mod\.mn\.day = xor i1 (\S+), true", out.lines[out.defs["%mod.mn.day"]])[1]
    if "%mod.shm.vc" in out.defs and out.lines[out.defs["%mod.shm.vc"]].strip() != (
            f"%mod.shm.vc = select i1 {night_flag}, float 1.000000e+00, float %mod.shm.vc0"):
        failures.append(f"{what}: the camera's terrain shadow isn't 1 at night")
    # the sun's terrain shadow in S (Global[92]'s map): no use left but the switch's
    lv = site["layer"]
    if lv:
        left = [i for i in out.users(lv) if not out.lines[i].startswith("  %mod.mn.layer = ")]
        if left:
            failures.append(f"{what}: {len(left)} uses of the terrain shadow {lv} without the night switch")
    for y in SUN_Y:
        for c0 in (1.0, 0.0):
            night = y < -float(S0) and c0 > 0
            seeds = {lv: rng.uniform(0.0, 1.0, N).astype(F)} if lv else {}
            ev = Evaluator(patched, cbuffers(light_rows(y, rng), c0), seeds)
            day = ev("%mod.mn.day")
            if bool(day) != (not night):
                failures.append(f"{what}: day {day} at sun {y}, C0 {c0}")
            if lv and not same(ev("%mod.mn.layer"), np.ones(N, F) if night else seeds[lv]):
                failures.append(f"{what}: the terrain shadow at sun {y}, C0 {c0}")
    moon_e = P.light_extracts(ir, light, 3)
    channel = {m: next(k for k, (e,) in moon_e.items() if e in ir.binops[m][1:]) for m in site["moon_products"]}
    for y in SUN_Y:
        rows = light_rows(y, rng)
        for c0 in (1.0, 0.0):
            night = y < -float(S0) and c0 > 0
            share = share_ref(y) if night else 1.0
            sp_v = rng.uniform(0.0, 1.9, N).astype(F)
            sun_v = rng.uniform(0.0, 1.0, (N, 4)).astype(F)
            moon_v = rng.uniform(0.0, 1.0, (N, 4)).astype(F)
            xs = {x: rng.uniform(0.0, 3.0, N).astype(F) for x in set(site["moon_products"].values())}
            seeds = {sp: sp_v, site["sun_sample"]: sun_v, "%mod.mnt.v": moon_v, **xs}
            ev = Evaluator(patched, cbuffers(rows, c0), seeds)
            tag = f"sun {y}, C0 {c0}"
            got = ev("%mod.mn.sw")
            want = sp_v * F(share)
            if not np.allclose(got, want, rtol=2e-6, atol=0):
                failures.append(f"{what}: S' w at {tag}: {got[:2]} not {want[:2]}")
            if not night and not same(got, sp_v):
                failures.append(f"{what}: S' changed by day ({tag})")
            for k, t in site["sun_maps"].items():
                want = (moon_v if night else sun_v)[:, k]
                if not same(ev(t), want):
                    failures.append(f"{what}: the sun's map {t} at {tag} isn't the {'moon' if night else 'sun'}'s")
            keep = F(1.0) - F(share_ref(y)) if night else F(1.0)
            for m, x in site["moon_products"].items():
                e3 = F(rows[3, channel[m]])
                want = (xs[x] * keep) * e3
                got = ev(m)
                if not np.allclose(got, want, rtol=2e-6, atol=0) or (not night and not same(got, xs[x] * e3)):
                    failures.append(f"{what}: the moon term {m} at {tag}: {got[:2]} not {want[:2]}")
    return failures


def check_light_map(rng):
    failures = []
    for f in sorted((DISASM / "ch_cloudLightMap").glob("0x*.asm")):
        stock = f.read_text(encoding="utf-8", errors="replace")
        patched, _ = P.patch_cloud_light_map(stock)
        ir = P.Ir(stock)
        names = P.light_extracts(ir, P.light_cbuffer(ir), 0)
        check_reads(f"ch_cloudLightMap {f.name.split('.')[0]}", patched, names, rng, failures)
    return failures


def main() -> int:
    rng = np.random.default_rng(22)
    wanted = sys.argv[1:]
    files = sorted((DISASM / "ch_volumetric_clouds_render").glob("0x*.asm"))
    if wanted:
        files = [f for f in files if f.name.split(".")[0] in wanted]
    if not files:
        print("no stock shaders")
        return 1
    failures = check_light_map(rng)
    for f in files:
        stock = f.read_text(encoding="utf-8", errors="replace")
        for lean in (True, False):
            failures += check_variant(f.name.split(".")[0], stock, lean, rng)
    for line in failures[:40]:
        print("FAIL", line)
    print(f"ch_cloudLightMap and {len(files)} cloud variants (lean and full), {len(SUN_Y)} sun heights, Mod Clouds on "
          f"and off: {'all pass' if not failures else f'{len(failures)} failures'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
