"""Check the aircraft lights in cloud, the mod's own (patch_dxil.py LAMP_*, FOG_PROFILE_*), against float64 references:

- cs_ApplyLights (all variants), the candidates' copy: one pass of its loop per light of a made-up list with every
  kind of light the sim's shaders tell apart (taken: exterior spots, disks, point lights near the camera, those in
  the fade with part of their colour; not: ortho lights, lights without falloff, scaled, cockpit, far ones), what it
  stores where, the count it reads, its switches (the add-on's bit, the 20 MB buffer, the first thread only) and the
  header (the stamp last);
- ch_volumetric_clouds_render (a sample of the lean and full variants), the fog profile: the thread that records a
  cell (near its centre, the switch and the buffer), the cell's address, its clearing before the march (with the
  surface's distance), in a lit step the optical depth it stores at the distance the step holds, and in every lit
  step its extinction and the optical depth at the surface;
- ph_volumetric_clouds_merge (all variants, with the fog scale's patch, the build's one patch of it), the light: its
  switch, the lamps' table as the tracer's model writes it (tools/lamp_tracer_model.py: the ranking, the probes, the
  shadow maps of spheres near the lamps), the fog read from the profile, and per lamp its reach, which of its two
  stretches are sampled, each stretch's light and the glow against the same estimator in float64 for random pixels,
  depths, fog and lamps (spots, disks, point lights, either falloff, blocked beams, hidden point lights, a shared
  map), the cloud's wisps (the texture's volume, its offset and strength); the merge's colour takes it;
- the sim's own beam shaders (all 48 variants): each light's share of its own beam, the way out, the outputs;
- the octahedral map's seams; the fog near the camera where the profile has none (FOG_NEAR_FILL_M);
- the estimator itself: averaged over its jitter, the integral it estimates (a numerical one); the glow's rule; the
  add-on's constants against patch_dxil's.
The tracer itself runs on the GPU in tools/test_lamp_tracer.py.

    python tools/test_own_lights.py
"""

import json
import math
import re
import struct
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
import lamp_tracer_model as M  # noqa: E402
from test_medium_patch import Evaluator  # noqa: E402

DISASM = ROOT / "extracted" / "disasm"
F = np.float32
LANES = 64
FAILURES = []
COUNTS = {}


def check(what: str, ok: bool, detail: str = "") -> None:
    if not ok:
        FAILURES.append(f"{what}{': ' + detail if detail else ''}")


class Ev(Evaluator):
    """The shared evaluator plus Tan and Atan."""

    def __call__(self, name):
        if name in self.env:
            return self.env[name]
        rhs = self.rhs.get(name, "")
        if m := re.match(r"call float @dx\.op\.unary\.f32\(i32 (14|17), float (\S+)\)", rhs):
            a = np.asarray(self.val(m[2]), np.float64)
            out = (np.tan(a) if m[1] == "14" else np.arctan(a)).astype(F)
            self.env[name] = out
            return out
        # (the fog's depths: from the resolved cells where the header says so, FOG_RES_*, else from the cells)
        if m := re.match(r"%mod\.lmn\.tp(\d)$", name):
            out = self(f"%mod.lmn.t{'r' if np.asarray(self('%mod.lmn.pres'), bool).all() else 'o'}{m[1]}")
            self.env[name] = out
            return out
        return super().__call__(name)


def as_float(i: int) -> float:
    return float(np.array([i], np.uint32).view(F)[0])


def mod_params(flags: int) -> np.ndarray:
    m = np.zeros((4, 4), F)
    m[0, 0] = as_float(flags)
    return m


def phi_next(text: str, name: str, loop: str) -> str:
    m = re.search(rf"^\s+{re.escape(name)} = phi \w+ \[ \S+, %[\w.]+ \], \[ (%[\w.]+), {re.escape(loop)} \]$", text, re.M)
    if not m:
        raise AssertionError(f"no loop phi {name}")
    return m[1]


# ---------------------------------------------------------------- cs_ApplyLights: the copy

def light_list(lights: list, count: int) -> np.ndarray:
    reg = np.zeros((P.LIGHT_LIST_REGS, 4), F)
    for i, l in enumerate(lights):
        b = P.LIGHT_REGS * i
        reg[b, :3] = l["pos"]
        reg[b, 3] = as_float(l["flags"])
        reg[b + 1, :3] = l["axis"]
        reg[b + 2, :3] = l["colour"]
        reg[b + 2, 3] = l["scale"]
        reg[b + 3] = (l["radius"], l["range"], l["z"], l["w"])
        reg[b + 6, 0] = l["apex"]
    reg[P.LIGHT_COUNT_REG, 0] = as_float(count)
    return reg


EXTERIOR, COCKPIT = 1 << 24, 2 << 24
# every kind of light the sim's shaders tell apart (ph_deferred_omni_volumetric_*: flag 64 point, then 4 disk, then 2
# spot, then 8 ortho; 0x4000 no falloff; 0x100000 the falloff 1 / (t^2 + 1); the channels in bits 24-27):
# name: (flags, whether the mod takes it near the camera)
LIGHT_KINDS = {
    "spot with a cookie": (2 | 16 | 0xF00000 | EXTERIOR, True),
    "spot": (2 | 0xF00000 | EXTERIOR, True),
    "spot, the radius' falloff": (2 | 0x600000 | EXTERIOR, True),
    "omni (no kind)": (1 | 0xF00000 | EXTERIOR, True),
    "point over spot": (64 | 2 | 0xF00000 | EXTERIOR, True),
    "disk": (4 | 0x680000 | EXTERIOR, True),
    "disk over spot": (4 | 2 | 0xF00000 | EXTERIOR, True),
    "ortho": (8 | 0xF00000 | EXTERIOR, False),
    "spot over ortho": (8 | 2 | 0xF00000 | EXTERIOR, True),
    "without falloff": (2 | 0x4000 | 0xF00000 | EXTERIOR, False),
    "cockpit": (2 | 0xF00000 | COCKPIT, False),
    "exterior and cockpit": (2 | 0xF00000 | EXTERIOR | COCKPIT, True),
}


# where: (whether the mod takes a light there, of a kind it takes); a fill (P.LAMP_FILL_LUX): still brighter than
# that at its range, like the Fenix's nacelle fills (125,000 cd cut at 5 m), and just over and just under the limit
WHERE_TAKEN = {"near": True, "fading": True, "under": True, "scaled": False, "far": False, "fill": False, "over": False}


# (three just over the limit: each brightest in another channel, so the rule's max over the three is checked)
FILL_PLAN = [("spot", "fill"), ("disk", "over"), ("spot", "over"), ("omni (no kind)", "over"), ("spot", "under")]


def made_up_lights(rng, cam):
    """Every kind near the camera, twice; a scaled one (not taken), far ones (not taken), ones in the fade; spots
    up to more than the old limit of 32; last (FILL_PLAN) fills (not taken), one just over the limit (not taken), one
    just under (taken). Every other light at most 0.8 of the fills' limit at its range. (The fills are drawn from a
    generator of their own: rng's stream stays as before 1 Dec, and with it the later checks' made-up scenes, whose
    coverage counts depend on it.)"""
    lights = []
    plan = [(k, "near") for k in LIGHT_KINDS] * 2 + [("spot", "scaled"), ("spot", "far"), ("disk", "far"),
                                                      ("spot", "fading"), ("omni (no kind)", "fading")]
    plan += [("spot", "near")] * 30
    plan += FILL_PLAN
    own = np.random.default_rng(1201)
    overs = 0
    for kind, where in plan:
        if (kind, where) in FILL_PLAN:
            rng = own
        off = rng.normal(0, 30, 3)
        if where == "far":
            off = off / np.linalg.norm(off) * rng.uniform(301, 900)
        elif where == "fading":
            off = off / np.linalg.norm(off) * rng.uniform(255, 295)
        elif np.linalg.norm(off) > 240:
            off *= 0.5
        # (the draws in their order before 1 Dec)
        axis, colour = rng.normal(0, 1, 3), rng.uniform(1, 1e5, 3)
        radius, rng_m = float(rng.choice([0.0, 0.005, 0.1, 2.0])), rng.uniform(5, 1500)
        z, w, apex = rng.uniform(1, 40), -rng.uniform(0, 30), rng.uniform(0, 5)
        if where in ("fill", "over", "under"):
            rng_m = 5.1 if where == "fill" else rng.uniform(3, 30)
            lux = {"fill": 4800.0, "over": 1.05 * P.LAMP_FILL_LUX, "under": 0.95 * P.LAMP_FILL_LUX}[where]
            colour = np.array([0.4, 0.7, 0.2])[rng.permutation(3)] / 0.7 * lux * rng_m ** 2
            if where == "over":  # (brightest in channel 0, 1, 2 in turn)
                colour = np.roll([1.0, 0.57, 0.29], overs) * lux * rng_m ** 2
                overs += 1
        else:
            rng_m = max(rng_m, math.sqrt(colour.max() / (0.8 * P.LAMP_FILL_LUX)))
        lights.append({"kind": kind, "where": where, "pos": cam + off, "flags": LIGHT_KINDS[kind][0],
                       "axis": axis, "colour": colour, "scale": 1.3 if where == "scaled" else 1.0, "radius": radius,
                       "range": rng_m, "z": z, "w": w, "apex": apex})
    return lights


# Real lights from the captured lists (notes/aircraft-lights.md "Fills"): (cd, range m, a fill). Lamps: the brightest at
# its range of all 158 lists (6,500 cd at 8 m), the Fenix's beacon (Volumetric 0.6), its landing light; fills: the
# Fenix's dimmest at its range (the lower beacon's C1, 8,768 cd at 6 m), a nacelle fill, the landing light's C6.
REAL_LIGHTS = [(6500.0, 8.0, False), (31316.0, 20.0, False), (281843.0, 400.0, False),
               (8768.0, 6.0, True), (125264.0, 5.1, True), (3132.0, 2.1, True)]


def check_fill_limit() -> None:
    check(f"the fills' limit ({P.LAMP_FILL_LUX:g} lux) between the lamps and the fills seen",
          all((c / r ** 2 > P.LAMP_FILL_LUX) == fill for c, r, fill in REAL_LIGHTS))


def is_fill(l: dict) -> bool:
    """A fill, not a lamp (P.LAMP_FILL_LUX): still brighter than the limit at its range."""
    return float(np.max(l["colour"])) > P.LAMP_FILL_LUX * l["range"] ** 2


def lamp_candidate(l: dict, cam, beam_n: float) -> tuple:
    """float64: whether the copy takes a light, and the record it writes (16 floats; patch_dxil.py LAMP_RAW_*)."""
    f = l["flags"]
    rel = l["pos"] - cam
    d2 = rel @ rel
    point, disk_f, spot_f, ortho_f = bool(f & 64), bool(f & 4), bool(f & 2), bool(f & 8)
    cone = not point and (disk_f or spot_f)
    disk = not point and disk_f
    ortho = not point and not (disk_f or spot_f) and ortho_f
    modelled = not ortho and not f & 0x4000 and abs(l["scale"] - 1) <= P.LAMP_SCALE_TOL and not is_fill(l)
    take = bool(f & P.LAMP_EXTERIOR) and modelled and d2 < P.LAMP_FADE_M[1] ** 2
    t = min(max((math.sqrt(d2) - P.LAMP_FADE_M[0]) / (P.LAMP_FADE_M[1] - P.LAMP_FADE_M[0]), 0), 1)
    own = 1 - t * t * (3 - 2 * t)
    z, w = (l["z"], l["w"]) if cone else (0.0, 1.0)
    off = min(l["apex"] * l["radius"], P.LAMP_DISK_OFFSET_MAX) if disk else 0.0
    c = 1.0 if f & 0x100000 else max(0.5 * max(l["radius"], 0.01) ** 2, P.LAMP_FALL_MIN)
    rec = np.concatenate([rel, [l["range"]], l["axis"], [z * beam_n], np.asarray(l["colour"]) * own,
                          [w + (1 - beam_n) * z], [off, c, l["radius"], 1.0 if disk else 0.0]])
    return take, rec


def check_copy(name: str, text: str, rng) -> None:
    patched, _ = P.patch_light_list(text)
    tid = {int(c): n for n, c in re.findall(r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([01])\)",
                                             text, re.M)}
    cam = np.array([1000.0, 50.0, -300.0])
    lights = made_up_lights(rng, cam)
    glob = np.zeros((300, 4), F)
    glob[132, :3] = cam
    frame = 0x1234
    flags = P.DEBUG_BUFFER_TYPES | P.LAMPS_ON_BIT | (frame << 16)
    # (CloudParams: the beams' narrowing, LAMP_BEAM_FLOAT, C41 = 4 squared; the glow's and the texture's strengths)
    cloud = np.zeros((P.CLOUD_PARAMS_SIZE // 16, 4), F)
    beam_n, glow_k, tex_k = 16.0, 8.0, 0.7
    cloud.reshape(-1)[P.LAMP_BEAM_FLOAT] = beam_n
    cloud.reshape(-1)[P.LAMP_GLOW_FLOAT] = glow_k
    cloud.reshape(-1)[P.LAMP_TEX_FLOAT] = tex_k
    cbs = {"b0 space50": mod_params(flags), 16 * P.LIGHT_LIST_REGS: light_list(lights, len(lights)), 4800: glob,
           "b1 space50": cloud}
    zero = {tid[0]: np.zeros(1, np.int64), tid[1]: np.zeros(1, np.int64)}
    ev = Ev(patched, cbs, zero)
    # the narrowing read, at least 1 (an older add-on's 0: the aircraft's cone)
    check(f"{name}: the beams' narrowing", float(np.ravel(ev("%mod.lp.bn"))[0]) == beam_n)
    check(f"{name}: the glow's strength", float(np.ravel(ev("%mod.lp.gk"))[0]) == glow_k)
    check(f"{name}: the texture's strength", float(np.ravel(ev("%mod.lp.tk0"))[0]) == F(tex_k))
    cloud0 = np.zeros_like(cloud)
    e0 = Ev(patched, {**cbs, "b1 space50": cloud0}, zero)
    check(f"{name}: nothing written (an older add-on): no narrowing, no texture",
          float(np.ravel(e0("%mod.lp.bn"))[0]) == 1.0 and float(np.ravel(e0("%mod.lp.tk0"))[0]) == 0.0)
    cloud2 = cloud.copy()
    cloud2.reshape(-1)[P.LAMP_TEX_FLOAT] = 3.0
    check(f"{name}: the texture's strength at most {P.LAMP_TEX_MAX:g}",
          float(np.ravel(Ev(patched, {**cbs, "b1 space50": cloud2}, zero)("%mod.lp.tk0"))[0]) == P.LAMP_TEX_MAX)
    cloud3 = cloud.copy()
    cloud3.reshape(-1)[P.LAMP_TEX_FLOAT] = -0.5
    check(f"{name}: the texture's strength at least 0",
          float(np.ravel(Ev(patched, {**cbs, "b1 space50": cloud3}, zero)("%mod.lp.tk0"))[0]) == 0.0)
    check(f"{name}: the first thread copies", bool(np.all(ev("%mod.lp.go"))))
    check(f"{name}: the count", int(np.ravel(ev("%mod.lp.cn"))[0]) == len(lights))
    check(f"{name}: the stamp", int(np.ravel(ev("%mod.lp.stamp"))[0]) == (frame | 0x10000))
    for f2, tids, want_go, want_n in ((flags & ~P.LAMPS_ON_BIT, zero, True, 0),
                                      (flags & ~P.DEBUG_BUFFER_TYPES, zero, False, None),
                                      (flags, {tid[0]: np.ones(1, np.int64), tid[1]: np.zeros(1, np.int64)}, False, None)):
        e2 = Ev(patched, {**cbs, "b0 space50": mod_params(f2)}, tids)
        check(f"{name}: go with flags {f2:#x}", bool(np.all(e2("%mod.lp.go"))) == want_go)
        if want_n is not None:
            check(f"{name}: switched off, no lights", int(np.ravel(e2("%mod.lp.cn"))[0]) == want_n)
    stores = re.findall(r"rawBufferStore\.f32\(i32 140, %dx\.types\.Handle %mod\.lp\.u, i32 (%mod\.lp\.a\d?), i32 undef, "
                        r"float (\S+), float (\S+), float (\S+), float (\S+), i8 15,", patched)
    check(f"{name}: the record's four stores", [s[0] for s in stores] == ["%mod.lp.a", "%mod.lp.a1", "%mod.lp.a2",
                                                                         "%mod.lp.a3"])
    operands = [x for s in stores for x in s[1:]]
    n = 0
    taken_kinds, fading = set(), 0
    for i, l in enumerate(lights):
        e = Ev(patched, cbs, {**zero, "%mod.lp.i": np.array([i], np.int64), "%mod.lp.n": np.array([n], np.int64)})
        take, want = lamp_candidate(l, cam, beam_n)
        check(f"{name}: light {i} ({l['kind']}, {l['where']}): the model takes it {take}",
              take == (LIGHT_KINDS[l["kind"]][1] and WHERE_TAKEN[l["where"]]))
        got_take = bool(np.ravel(e("%mod.lp.take"))[0])
        if got_take != take:
            check(f"{name}: light {i} ({l['kind']}, {l['where']}) taken {got_take}, want {take}", False)
            break
        slot = n if take else P.LIGHT_MAX
        a = int(np.ravel(e("%mod.lp.a"))[0])
        check(f"{name}: light {i}'s address", a == P.LAMP_RAW_REGION + P.LAMP_RAW_HEADER + P.LAMP_RAW_RECORD * slot
              and [int(np.ravel(e(f"%mod.lp.a{k}"))[0]) - a for k in (1, 2, 3)] == [16, 32, 48])
        if take:
            got = np.array([float(np.ravel(e(v))[0]) if v.startswith("%") else float.fromhex(v) for v in operands])
            if not np.allclose(got, want, rtol=2e-5, atol=1e-3):
                check(f"{name}: light {i}'s record ({l['kind']}, {l['where']})", False, f"{got} vs {want}")
            taken_kinds.add(l["kind"])
            fading += int(l["where"] == "fading" and 0.01 < want[8] / l["colour"][0] < 0.99)
        n_next = int(np.ravel(e("%mod.lp.n1"))[0])
        check(f"{name}: light {i}'s count", n_next == n + int(take))
        n = n_next
    check(f"{name}: every kind the mod models taken ({n} lamps, past the old limit of 32)",
          taken_kinds == {k for k, (_, t) in LIGHT_KINDS.items() if t} and n > 40)
    check(f"{name}: lights in the fade take part of their colour", fading == 2)
    hs = [m.start() for m in re.finditer(
        rf"rawBufferStore\.i32\(i32 140, %dx\.types\.Handle %mod\.lp\.u, i32 {P.LAMP_RAW_REGION + 16}, i32 undef, "
        r"i32 %mod\.lp\.tki, i32 0, i32 0, i32 0,", patched)]
    hw = [m.start() for m in re.finditer(
        rf"rawBufferStore\.i32\(i32 140, %dx\.types\.Handle %mod\.lp\.u, i32 {P.LAMP_RAW_REGION}, i32 undef, "
        r"i32 %mod\.lp\.stamp, i32 %mod\.lp\.nf, i32 %mod\.lp\.bni, i32 %mod\.lp\.gki,", patched)]
    check(f"{name}: the header's stores, the stamp last", len(hs) == 1 and len(hw) == 1 and hs[0] < hw[0])
    check(f"{name}: the loop's phis", phi_next(patched, "%mod.lp.i", "%mod.lp.loop") == "%mod.lp.i1"
          and phi_next(patched, "%mod.lp.n", "%mod.lp.loop") == "%mod.lp.n1")
    check(f"{name}: no light list capture without its args", "%mod.ll." not in patched)
    check(f"{name}: the developers' capture with them", "%mod.ll.go" in P.patch_light_list(text, capture=True)[0])


# ---------------------------------------------------------------- the cloud renderer: the fog profile

def guard_cond(text: str, tag: str) -> str:
    m = re.search(rf"br i1 (%[\w.]+), label %mod\.{tag}\.go, label %mod\.{tag}\.join", text)
    if not m:
        raise AssertionError(f"no guard {tag}")
    return m[1]


def block_stores(text: str, tag: str) -> list:
    """The raw stores in block mod.<tag>.go: (address, values)."""
    body = text.split(f"\nmod.{tag}.go:", 1)[1].split(f"\nmod.{tag}.join:", 1)[0]
    return re.findall(r"rawBufferStore\.f32\(i32 140, %dx\.types\.Handle \S+, i32 (\S+), i32 undef, float (\S+), "
                      r"float (\S+), float (\S+), float (\S+), i8 (\d+)", body)


def profile_scheme_record(steps, ahead: bool) -> np.ndarray:
    """float64, the fog profile's stores along one march (steps: (t, dt, extinction; 0 = an unlit step)) as the reader
    takes them (the running maximum): with ahead, every lit step also writes the optical depth at its end into the
    depths beyond it (P.FOG_PROFILE_AHEAD)."""
    D = np.array(P.FOG_PROFILE_D)
    rec = np.zeros(len(D))
    tau = 0.0
    for t, dt, sigma in steps:
        if sigma <= 0:
            continue
        for k, d in enumerate(D):
            if t <= d < t + dt:
                rec[k] = tau + sigma * (d - t)
            elif ahead and t + dt <= d:
                rec[k] = tau + sigma * dt
        tau += sigma * dt
    return np.maximum.accumulate(rec)


def check_profile_scheme(rng) -> None:
    """The fog profile's scheme on made-up marches: lumps of cloud between, across and beyond the depths, clear
    stretches between them. The record must be the view's optical depth at every depth; the scheme before 2 Dec
    (without the stores ahead) loses a lump that lies between two depths."""
    D = np.array(P.FOG_PROFILE_D)
    worst, lost = 0.0, 0
    for _ in range(400):
        lumps = [(a, a + rng.uniform(2, 80), 10 ** rng.uniform(-3, -0.5)) for a in rng.uniform(0, 300, rng.integers(0, 5))]
        steps, t = [], 0.0
        while t < 400:
            dt = rng.uniform(3, 12)
            mid = t + dt  # (MSFS samples at the step's end near the camera)
            sigma = sum(s for a, b, s in lumps if a <= mid < b)
            steps.append((t, dt, sigma))
            t += dt
        true = np.array([sum(s * dt_ for t_, dt_, s in steps if t_ + dt_ <= d) +
                         sum(s * (d - t_) for t_, dt_, s in steps if t_ <= d < t_ + dt_) for d in D])
        got = profile_scheme_record(steps, True)
        worst = max(worst, float(np.max(np.abs(got - true) / np.maximum(true, 1e-9))))
        lost += int(np.any(profile_scheme_record(steps, False) < true - 1e-6))
    check(f"the fog profile's record: the view's optical depth at every depth, also past clouds between depths "
          f"(400 made-up marches, worst relative error {worst:.1e})", worst < 1e-9)
    check(f"... where the scheme before 2 Dec lost a cloud between depths in {lost} of them", lost >= 40)


def check_profile(name: str, text: str, lights_set: bool, rng) -> None:
    """The fog profile in the cloud renderer's lights set (lights_set) or its full set: the two with the lights
    (patch_dxil.CLOUD_SETS)."""
    ir = P.Ir(text)
    site = P.find_cloud_step(ir)
    uv = P.find_screen_uv(ir)
    patched, _ = P.patch_clouds(text, leave_out=P.CLOUD_SETS["lights"] if lights_set else ())
    tag = f"{name}{' lights set' if lights_set else ''}"
    nx, ny = P.FOG_PROFILE_N
    # the recording thread: threads at random places, some at cells' centres
    cu = (rng.integers(0, nx, LANES) + 0.5) / nx
    cv = (rng.integers(0, ny, LANES) + 0.5) / ny
    pitch = P.screen_pitch(ir)
    check(f"{tag}: the threads' spacing (interleaved: 4)", pitch in (1, 4))
    scale = (1.0 / 1712, 1.0 / 960) if pitch == 4 else (1.0 / 428, 1.0 / 240)
    off = rng.uniform(-4, 4, (LANES, 2)) * np.array(scale)
    off[: LANES // 2] *= 0.3 * pitch / 4  # (half of them within the centre's window)
    off[LANES // 2: LANES // 2 + 4] = np.array([[-0.5, -0.5], [0.5, 0.5], [-0.5, 0.4999], [0.4999, -0.5]]) * pitch \
        * np.array(scale)  # (its edges: [-1/2, 1/2) of the spacing)
    u, v = cu + off[:, 0], cv + off[:, 1]
    seeds = {uv[0][0]: u.astype(F), uv[1][0]: v.astype(F), uv[0][1]: np.full(LANES, scale[0], F),
             uv[1][1]: np.full(LANES, scale[1], F)}
    frame = 0x2345
    flags = P.DEBUG_BUFFER_TYPES | P.LAMPS_ON_BIT | (frame << 16)
    init = guard_cond(patched, "fpi")
    stores = block_stores(patched, "fpi")
    check(f"{tag}: the cell's clearing (two stores)", len(stores) == 2, str(stores))
    # (as the shader, in float32: the centre of the cell the pixel is in, the window [-1/2, 1/2) of the spacing)
    want_rec = np.ones(LANES, bool)
    for w_, n_, sc_ in ((u, nx, scale[0]), (v, ny, scale[1])):
        w32 = w_.astype(F)
        i0 = np.floor(np.clip(w32 * F(n_), F(0), F(n_ - 0.5)))
        off_ = w32 - (i0 + F(0.5)) * F(1.0 / n_)
        half = F(sc_) * F(0.5 * pitch)
        want_rec &= (off_ >= -half) & (off_ < half)
    want_addr = P.FOG_PROFILE_REGION + ((np.floor(v * ny) * nx + np.floor(u * nx)) * P.FOG_PROFILE_CELL).astype(np.int64)
    for f2, on in ((flags, True), (flags & ~P.LAMPS_ON_BIT, True), (flags & ~P.DEBUG_BUFFER_TYPES, False)):
        e = Ev(patched, {"b0 space50": mod_params(f2)}, seeds)
        got = np.asarray(e(init), bool)
        check(f"{tag}: who clears (flags {f2:#x})", np.array_equal(got, want_rec & on),
              f"{np.flatnonzero(got)} vs {np.flatnonzero(want_rec & on)}")
        if on and len(stores) == 2:
            a = np.asarray(e(stores[0][0]), np.int64)
            check(f"{tag}: the cell's address", np.array_equal(a[want_rec], want_addr[want_rec]))
            check(f"{tag}: cleared to 0", all(x == "0.000000e+00" for x in stores[0][1:5]) and stores[0][5] == "15")
            st = np.atleast_1d(np.asarray(e(stores[1][1]), F)).view(np.uint32)  # (the same in every lane)
            check(f"{tag}: the stamp", bool(np.all(st == (frame | 0x10000))))
            surf = stores[1][2]
            check(f"{tag}: the surface's distance stored (a square root before the march)",
                  bool(re.search(rf"^\s+{re.escape(surf)} = call float @dx\.op\.unary\.f32\(i32 24, ", patched, re.M))
                  and stores[1][3:5] == ("0.000000e+00", "0.000000e+00"))
    # a lit step: the distance it holds, the optical depth there
    step = guard_cond(patched, "fps")
    st_ = block_stores(patched, "fps")
    check(f"{tag}: a step's store", len(st_) == 1 and st_[0][5] == "1", str(st_))
    t = rng.uniform(0, 200, LANES)
    t[:16] = np.array(P.FOG_PROFILE_D)[rng.integers(0, 4, 16)] - rng.uniform(0, 9, 16)
    dt = rng.uniform(5, 11, LANES)
    # (steps that end exactly at a depth, in float32 too: the store ahead is theirs, the next step holds the depth)
    ends = np.array(P.FOG_PROFILE_D)[np.arange(16, 24) % 4]
    dt[16:24], t[16:24] = 4.0, ends - 4.0
    sigma = 10 ** rng.uniform(-3, -0.5, LANES)
    T = np.exp(-rng.uniform(0, 5, LANES))
    s2 = {**seeds, site["t"]: t.astype(F), site["dt"]: dt.astype(F), site["sigma"]: sigma.astype(F),
          site["T"]: T.astype(F)}
    e = Ev(patched, {"b0 space50": mod_params(flags)}, s2)
    got = np.asarray(e(step), bool)
    D = np.array(P.FOG_PROFILE_D)
    holds = (t[:, None] <= D[None, :]) & (D[None, :] < (t + dt)[:, None])
    want = want_rec & holds.any(1)
    check(f"{tag}: which steps store", np.array_equal(got, want), f"{np.flatnonzero(got)} vs {np.flatnonzero(want)}")
    check(f"{tag}: some steps store", int(want.sum()) >= 3, str(int(want.sum())))
    # every lit step: its extinction and the optical depth at the surface
    ec = guard_cond(patched, "fpe")
    se = block_stores(patched, "fpe")
    check(f"{tag}: a lit step's store at the surface", len(se) == 1 and se[0][5] == "3", str(se))
    init_stores = block_stores(patched, "fpi")
    if len(se) == 1 and len(init_stores) == 2:
        surf_d = rng.uniform(2, 300, LANES)
        e5 = Ev(patched, {"b0 space50": mod_params(flags)}, {**s2, init_stores[1][2]: surf_d.astype(F)})
        early = want_rec & (t < D[-1])
        got_e = np.asarray(e5(ec), bool)
        check(f"{tag}: which steps store at the surface (before the last depth)", np.array_equal(got_e, early),
              f"{np.flatnonzero(got_e)} vs {np.flatnonzero(early)}")
        a = np.asarray(e5(se[0][0]), np.int64)
        sg = np.asarray(e5(se[0][1]), np.float64)
        ts = np.asarray(e5(se[0][2]), np.float64)
        want_ts = -np.log(T) + sigma * (surf_d - t)
        check(f"{tag}: its address", np.array_equal(a[want_rec], (want_addr + 24)[want_rec]))
        check(f"{tag}: its extinction", np.allclose(sg, sigma, rtol=1e-6))
        check(f"{tag}: the optical depth at the surface", np.allclose(ts[want_rec], want_ts[want_rec], rtol=3e-4,
                                                                     atol=1e-4))
    # every lit step: the optical depth at its end into each depth beyond it (P.FOG_PROFILE_AHEAD): a depth passed in
    # clear air keeps the cloud before it
    for n, dd in enumerate(D):
        cq = guard_cond(patched, f"fpq{n}")
        sq = block_stores(patched, f"fpq{n}")
        got_q = np.asarray(e(cq), bool)
        want_q = want_rec & (t + dt <= dd)
        check(f"{tag}: which steps store ahead into the depth {dd:g} m", np.array_equal(got_q, want_q),
              f"{np.flatnonzero(got_q)} vs {np.flatnonzero(want_q)}")
        if len(sq) == 1 and sq[0][5] == "1" and want_q.any():
            aq = np.asarray(e(sq[0][0]), np.int64)
            vq = np.asarray(e(sq[0][1]), np.float64)
            want_v = -np.log(T) + sigma * dt
            check(f"{tag}: the store ahead into {dd:g} m: its address and the optical depth at the step's end",
                  np.array_equal(aq[want_q], (want_addr + 4 * n)[want_q])
                  and np.allclose(vq[want_q], want_v[want_q], rtol=3e-4, atol=1e-5), f"{vq[want_q][:3]} vs {want_v[want_q][:3]}")
        else:
            check(f"{tag}: the store ahead into {dd:g} m (one float)", len(sq) == 1 and sq[0][5] == "1", str(sq))
    if len(st_) == 1 and want.any():
        k = holds.argmax(1)
        a = np.asarray(e(st_[0][0]), np.int64)
        tau = np.asarray(e(st_[0][1]), np.float64)
        want_tau = -np.log(T) + sigma * (D[k] - t)
        check(f"{tag}: the stored depth's address", np.array_equal(a[want], (want_addr + 4 * k)[want]))
        check(f"{tag}: the stored optical depth", np.allclose(tau[want], want_tau[want], rtol=2e-4, atol=1e-5),
              f"{tau[want][:4]} vs {want_tau[want][:4]}")


# ---------------------------------------------------------------- the merge: the light

def hg(g, mu):
    d = 1 + g * g - 2 * g * mu
    return (1 - g * g) / (4 * math.pi * d * np.sqrt(d))


def profile_taus(cells: np.ndarray, stamps: np.ndarray, frame: int, u, v, surf=None, s1=None, alpha=None,
                 near_sigma=None, smooth=False):
    """The merge's fog at (u, v): bilinear over the cells (running maximum; beyond a cell's surface the fog before it
    carried on), each cell weighted by how far it sees against the pixel's depth s1 (FOG_PROFILE_SEES,
    FOG_PROFILE_SHORT), stale cells clear; monotone, at most -ln(1 - alpha) (the clouds' own at the pixel). surf: per
    cell (its surface's distance, the last lit step's extinction, the optical depth there); near_sigma: the fog at the
    camera, for cells without fog before a surface within FOG_NEAR_FILL_M (and the cap at least that far); smooth: a
    cubic B-spline over 4 x 4 cells (FOG_PROFILE_SMOOTH)."""
    nx, ny = P.FOG_PROFILE_N
    out = []
    lo, hi = P.FOG_PROFILE_SEES
    for i, (uu, vv) in enumerate(zip(u, v)):
        m = max(min(s1[i], P.FOG_PROFILE_D[-1]), 0.1) if s1 is not None else P.FOG_PROFILE_D[-1]
        gx = min(max(uu * nx - 0.5, 0.0), nx - 1.0)
        gy = min(max(vv * ny - 0.5, 0.0), ny - 1.0)
        x0, y0 = int(math.floor(gx)), int(math.floor(gy))
        x1, y1 = min(x0 + 1, nx - 1), min(y0 + 1, ny - 1)
        fx, fy = gx - x0, gy - y0
        if smooth:
            def bs(f):
                return [(1 - f) ** 3 / 6, (3 * f ** 3 - 6 * f ** 2 + 4) / 6, (-3 * f ** 3 + 3 * f ** 2 + 3 * f + 1) / 6,
                        f ** 3 / 6]
            xs = [max(x0 - 1, 0), x0, x1, min(x1 + 1, nx - 1)]
            ys = [max(y0 - 1, 0), y0, y1, min(y1 + 1, ny - 1)]
            wx, wy = bs(fx), bs(fy)
            taps = [(xs[a], ys[b], wx[a] * wy[b]) for b in range(4) for a in range(4)]
        else:
            taps = ((x0, y0, (1 - fx) * (1 - fy)), (x1, y0, fx * (1 - fy)), (x0, y1, (1 - fx) * fy), (x1, y1, fx * fy))

        D = np.array(P.FOG_PROFILE_D)
        num, den = np.zeros(4), np.zeros(4)
        for x, y, w in taps:
            s = int(stamps[y, x])
            ok = (s & 0x10000) and ((frame - (s & 0xFFFF)) & 0xFFFF) <= P.LAMP_FRESH_FRAMES
            run = np.maximum.accumulate(np.maximum(cells[y, x], 0))
            ts, sg, tau_s = surf[y, x] if surf is not None else (1e9, 0.0, 0.0)
            known = D <= ts
            vals = np.where(known, run, np.maximum(max(tau_s, 0) + max(sg, 0) * (D - ts), run)) if ok else np.zeros(4)
            if ok and near_sigma is not None and max(sg, 0) <= 0 and ts < P.FOG_NEAR_FILL_M:
                vals = near_sigma * D
            sees = min(max((ts / m - lo) / (hi - lo), 0.0), 1.0)
            wt = (P.FOG_PROFILE_SHORT + (1 - P.FOG_PROFILE_SHORT) * sees if ok else 1.0) * w
            num += wt * vals
            den += wt
        t_ = np.maximum.accumulate(num / np.maximum(den, 1e-6))
        if alpha is not None:
            cap = -np.log(max(1.0 - alpha[i], 1e-6))
            if near_sigma is not None:
                cap = max(cap, near_sigma * min(s1[i], P.FOG_NEAR_FILL_M))
            t_ = np.minimum(t_, cap)
        out.append(t_)
    return np.array(out)


def fog_fns(taus, smooth=None):
    """The profile's extinction and optical depth at s (smooth, FOG_PROFILE_SMOOTH by default: the monotone cubic
    through the knots, the last slope beyond; else piecewise linear), and its inverse (piecewise linear), per lane
    (float64)."""
    smooth = P.FOG_PROFILE_SMOOTH if smooth is None else smooth
    knots = np.array((0.0,) + P.FOG_PROFILE_D)
    tk = np.concatenate([np.zeros((len(taus), 1)), taus], 1)
    hk = knots[1:] - knots[:-1]
    slopes = (tk[:, 1:] - tk[:, :-1]) / hk
    rows = np.arange(len(taus))
    tang = np.zeros_like(tk)
    tang[:, 0] = slopes[:, 0]
    for k in range(1, 4):
        w1, w2 = 2 * hk[k] + hk[k - 1], hk[k] + 2 * hk[k - 1]
        both = (slopes[:, k - 1] > 0) & (slopes[:, k] > 0)
        tang[:, k] = np.where(both, (w1 + w2) / (w1 / np.maximum(slopes[:, k - 1], 1e-12)
                                                + w2 / np.maximum(slopes[:, k], 1e-12)), 0)
    tang[:, 4] = slopes[:, 3]

    def at(s):
        seg = np.searchsorted(knots[1:4], s, side="right")
        if not smooth:
            sig = slopes[rows, seg]
            return sig, np.maximum(tk[rows, seg] + sig * (s - knots[seg]), 0)
        h = hk[seg]
        t = np.clip((s - knots[seg]) / h, 0, 1)
        y0, y1, m0, m1 = tk[rows, seg], tk[rows, seg + 1], tang[rows, seg], tang[rows, seg + 1]
        tau = y0 + (y1 - y0) * (3 * t ** 2 - 2 * t ** 3) + h * (m0 * (t ** 3 - 2 * t ** 2 + t) + m1 * (t ** 3 - t ** 2))
        sig = (y1 - y0) * (6 * t - 6 * t ** 2) / h + m0 * (3 * t ** 2 - 4 * t + 1) + m1 * (3 * t ** 2 - 2 * t)
        beyond = s > knots[4]
        tau = np.where(beyond, tk[rows, 4] + slopes[rows, 3] * (s - knots[4]), tau)
        sig = np.where(beyond, slopes[rows, 3], sig)
        return np.maximum(sig, 0), np.maximum(tau, 0)

    def inverse(t):
        seg = (t[:, None] >= tk[:, 1:4]).sum(1)
        return knots[seg] + (t - tk[rows, seg]) / np.maximum(slopes[rows, seg], 1e-6)
    return at, inverse


def cone_interval(d, p, axis, cosc, s1, q, R):
    """float64, per lane: [lo, hi] within [0, s1] where the ray s d is in the cone of cos half-angle cosc around
    the beam direction -axis from its apex p (apply_lamp_merge's interval: the same cases), and within the range R
    of the lamp q."""
    a = -axis
    al, be, s0, qq = d @ a, p @ a, d @ p, p @ p
    c2 = cosc * cosc
    A = al * al - c2
    B = 2 * (c2 * s0 - al * be)
    C = be * be - c2 * qq
    disc = B * B - 4 * A * C
    sq = np.sqrt(np.maximum(disc, 0))
    aa = np.where(A < 0, np.minimum(A, -1e-6), np.maximum(A, 1e-6))
    ra, rb = (-B - sq) / (2 * aa), (sq - B) / (2 * aa)
    r1, r2 = np.minimum(ra, rb), np.maximum(ra, rb)
    real, fwd = disc >= 0, al > 0
    hs = be / np.where(np.abs(al) < 1e-6, 1e-6, al)
    lo_open = np.where(fwd, np.where(real, r2, hs), -1e9)
    hi_open = np.where(fwd, 1e9, np.where(real, r1, hs))
    chord = real & ((r1 + r2) * 0.5 * al - be >= 0)
    lo = np.where(A < 0, np.where(chord, r1, 1e9), lo_open)
    hi = np.where(A < 0, np.where(chord, r2, -1e9), hi_open)
    lo = np.minimum(np.maximum(lo, 0), s1)
    hi = np.maximum(np.minimum(hi, s1), lo)
    if cosc < P.LAMP_CONE_WIDE:
        lo, hi = np.zeros(len(d)), np.asarray(s1, np.float64) * np.ones(len(d))
    sq_ = d @ q
    half = np.sqrt(np.maximum(R * R - np.maximum(q @ q - sq_ * sq_, 0), 0))
    lo = np.minimum(np.maximum(lo, sq_ - half), s1)
    hi = np.maximum(np.minimum(hi, sq_ + half), lo)
    return lo, hi


def shadow_map(q, spheres, frame: dict = None) -> np.ndarray:
    """The tracer's map for a lamp at q among spheres [(centre, radius)] in a map's frame (None: the sphere in the
    world's axes; tools/lamp_tracer_model.py): uint32 words."""
    return M.shadow_map(q, M.spheres_surface(spheres), frame)


def lamp_reach(mp: np.ndarray, w, r, frame: dict = None) -> np.ndarray:
    """float64: how far a lamp reaches the points at w from it (M, 3; the world's axes), r away (M,): its map mp (in
    frame: map_frame's, None: the sphere in the world's axes), as the merge (tools/lamp_tracer_model.py map_reach)."""
    frame = frame if frame is not None else M.make_frame()
    w = np.atleast_2d(np.asarray(w, np.float64))
    r = np.asarray(r, np.float64)
    w = w / np.linalg.norm(w, axis=1, keepdims=True) * r.reshape(-1, 1)  # (the point itself: r along w)
    return M.map_reach(mp, w @ frame["m"], r, frame["zoom"])


def lamp_in_reach(d, s1, l):
    """Whether the view's stretch [0, s1] comes within the lamp's range (per lane)."""
    q = l["q"]
    s0 = d @ q
    sc = np.clip(s0, 0, s1)
    return q @ q + sc * (sc - 2 * s0) < l["R"] ** 2


def lamp_parts(d, s1, taus, xi, l, mp=None, tex=None):
    """float64: one lamp's light at each lane (apply_lamp_merge's docstring), before its colour, in its two parts
    (the light that scattered more than once, in the widened cone; the light that scattered once, in the cone), each
    LAMP_SAMPLES points at equal angles in its stretch, and the stretches' lengths. l: q, R, axis, z, w and off (a
    disk's apex offset), c (the falloff's constant), r (the source's radius), hs (a disk), frame (its map's frame,
    3 x 3, its axes as columns); mp: its shadow map's
    words (each sample as far as the lamp reaches toward it), None: nothing in the way; tex: the cloud's wisps
    (vol: the volume, amp: its strength, offset, streak: the streaks' g), None: none; the map's frame and zoom:
    l["frame"] (3 x 3, its axes as columns) and l["zoom"], else the sphere in the world's axes. Returns (more, once, the
    widened stretch, the cone's)."""
    at, _ = fog_fns(taus)
    q, R, axis, z, w = l["q"], l["R"], l["axis"], l["z"], l["w"]
    off, cf, rs = max(l.get("off", 0.0), 0.0), max(l.get("c", 1.0), 1e-4), max(l.get("r", 0.0), 0.0)
    disk = l.get("hs", 0.0) > 0.5
    s0 = d @ q
    hq = np.maximum(q @ q - s0 * s0, 0)
    h = np.sqrt(hq + cf)
    aa = axis @ axis
    c0 = -w / max(z, 1e-3) if z > 1e-3 else -1.0
    c_ms = 1 - (1 - c0) * P.LAMP_MS_WIDEN_MAX
    tex_d = d @ np.array(P.LAMP_TEX_ROT).T / P.LAMP_TEX_TEXEL_M
    if tex:  # (the streaks: the lattice's direction less its part along g)
        g = np.asarray(tex.get("streak", (0.0, 0.0, 0.0)), np.float64)
        tex_d = tex_d - (tex_d @ g)[:, None] * g[None, :]
    out = []
    for once, cosc in ((False, c_ms), (True, c0)):
        lo, hi = cone_interval(d, q + off * axis, axis, cosc, s1, q, R)
        tha, thb = np.arctan((lo - s0) / h), np.arctan((hi - s0) / h)
        fs, ss = [], []
        for i in range(P.LAMP_SAMPLES):
            th = tha + (thb - tha) * (xi + i) / P.LAMP_SAMPLES
            s = np.clip(s0 + h * np.tan(th), lo, hi)
            v = q[None, :] - s[:, None] * d
            vv = np.maximum((v * v).sum(1), 1e-6)
            dist = np.sqrt(vv)
            L = v / dist[:, None]
            da = v @ axis
            cc = (da + off * aa) / np.sqrt(np.maximum(vv + 2 * off * da + off * off * aa, 1e-6))
            front = np.where(disk & (da <= 0), 0.0, 1.0)
            win = np.clip(1 - (vv / max(R * R, 1e-6)) ** 2, 0, 1) ** 2 * front
            tr = np.maximum(dist - rs, 0)
            fall = (vv + cf) / (tr * tr + cf)
            mu = (d * L).sum(1)
            sig, tau = at(s)
            tl = tau / np.maximum(s, 0.5) * dist
            e1 = np.exp(-tl)
            if once:
                p0 = sum(wt * hg(g, mu) for g, wt in P.LAMP_PHASE)
                light = np.clip(cc * z + w, 0, 1) ** 3 * p0 * e1
            else:
                ems = P.LAMP_MS_WEIGHT * (1 - e1) * np.exp(-P.LAMP_MS_DECAY * tl)
                widen = np.minimum(1 + P.LAMP_MS_SPREAD * P.LAMP_MS_TRANSPORT * tl, P.LAMP_MS_WIDEN_MAX)
                ccw = 1 - (1 - cc) / widen
                light = np.clip(ccw * z + w, 0, 1) ** 3 * hg(P.LAMP_MS_G, mu) * ems
            term = sig * np.exp(-tau) * light * win * fall
            if mp is not None:  # (in the map's frame and radius, LAMP_FRAME_*, LAMP_SHADOW_*)
                term = term * M.map_reach(mp, -v @ l.get("frame", np.eye(3)), dist, l.get("zoom", 1.0))
            fs.append(term)
            ss.append(s)
        amp = (tex["amp"] if tex else 0.0) * np.sqrt(P.LAMP_TEX_FEATURE_M / np.maximum(hi - lo, P.LAMP_TEX_FEATURE_M))
        total = np.zeros(len(d))
        for half in (0, 1):
            sm = (ss[2 * half] + ss[2 * half + 1]) * 0.5
            n = M.tex_at(tex["vol"], sm[:, None] * tex_d + np.asarray(tex["offset"])[None, :]) if tex else 0.5
            total += (fs[2 * half] + fs[2 * half + 1]) * np.maximum(1 + amp * (2 * n - 1), 0.0)
        out.append((total * (thb - tha) / h / P.LAMP_SAMPLES, hi - lo))
    return out[0][0], out[1][0], out[0][1], out[1][1]


def stretch_bounds(d, s1, taus, xi, l, tex_amp: float):
    """float64, per lane: the most light each of a lamp's stretches can give, times its brightest channel
    (apply_lamp_merge's bounds, LAMP_CULL): (the widened cone's, per sample; the cone's, from its ends)."""
    q, R, axis, z, w = l["q"], l["R"], l["axis"], l["z"], l["w"]
    off, cf, rs = max(l.get("off", 0.0), 0.0), max(l.get("c", 1.0), 1e-4), max(l.get("r", 0.0), 0.0)
    disk = l.get("hs", 0.0) > 0.5
    s0 = d @ q
    hq = np.maximum(q @ q - s0 * s0, 0)
    h = np.sqrt(hq + cf)
    aa = axis @ axis
    c0 = -w / max(z, 1e-3) if z > 1e-3 else -1.0
    c_ms = 1 - (1 - c0) * P.LAMP_MS_WIDEN_MAX
    knots = np.array((0.0,) + P.FOG_PROFILE_D)
    tk = np.concatenate([np.zeros((len(taus), 1)), taus], 1)
    sig_max = P.LAMP_SIGMA_BOUND * ((tk[:, 1:] - tk[:, :-1]) / (knots[1:] - knots[:-1])).max(1)
    rest = (1 + tex_amp) * l["col"].max()

    def before(s):  # (the optical depth at the last knot before s)
        tb = np.zeros(len(d))
        for kk in range(1, 5):
            tb = np.where(s >= knots[kk], tk[:, kk], tb)
        return tb
    out = []
    for once, cosc in ((False, c_ms), (True, c0)):
        lo, hi = cone_interval(d, q + off * axis, axis, cosc, s1, q, R)
        tha, thb = np.arctan((lo - s0) / h), np.arctan((hi - s0) / h)
        most = np.zeros(len(d))
        for i in range(P.LAMP_SAMPLES):
            th = tha + (thb - tha) * (xi + i) / P.LAMP_SAMPLES
            s = np.clip(s0 + h * np.tan(th), lo, hi)
            v = q[None, :] - s[:, None] * d
            vv = np.maximum((v * v).sum(1), 1e-6)
            dist = np.sqrt(vv)
            da = v @ axis
            cc = (da + off * aa) / np.sqrt(np.maximum(vv + 2 * off * da + off * off * aa, 1e-6))
            win = np.clip(1 - (vv / max(R * R, 1e-6)) ** 2, 0, 1) ** 2 * np.where(disk & (da <= 0), 0.0, 1.0)
            tr = np.maximum(dist - rs, 0)
            fall = (vv + cf) / (tr * tr + cf)
            mu = (d * v).sum(1) / dist
            if once:
                x = np.clip(cc * z + w, 0, 1) ** 3 * sum(wt * hg(g, mu) for g, wt in P.LAMP_PHASE)
            else:
                tl_max = sig_max * dist
                widen = np.minimum(1 + P.LAMP_MS_SPREAD * P.LAMP_MS_TRANSPORT * tl_max, P.LAMP_MS_WIDEN_MAX)
                x = (np.clip((1 - (1 - cc) / widen) * z + w, 0, 1) ** 3 * hg(P.LAMP_MS_G, mu)
                     * P.LAMP_MS_WEIGHT * np.minimum(tl_max, P.LAMP_MS_EMS_MAX))
            most += np.exp(-before(s)) * x * win * fall
        out.append(most * sig_max / P.LAMP_SAMPLES * (thb - tha) / h * rest)
    return out[0], out[1]


def lamp_light(d, s1, taus, xi, l, mp=None, tex=None):
    """float64: one lamp's light at each lane, both parts, as the merge's branches take them."""
    more, once, len_m, len_o = lamp_parts(d, s1, taus, xi, l, mp, tex)
    hm, ho = len_m > P.LAMP_STRETCH_MIN, len_o > P.LAMP_STRETCH_MIN
    return np.where(lamp_in_reach(d, s1, l), np.where(hm, more, 0.0) + np.where(hm & ho, once, 0.0), 0.0)


def solid_angle(z, w):
    """The cone sat(cos z + w)^3's solid angle (a point light's: 4 pi sat(w)^3)."""
    return M.solid_angle(z, w)


def glow_shape(taus, s1, near_sigma=0.0):
    """float64, per lane: the glow's extinction, diffusion length, its near size, where the cloud starts along the
    view and how far along a free beam its source sits (LAMP_GLOW_*)."""
    at, inverse = fog_fns(taus)
    s_e = np.minimum(np.maximum(inverse(np.full(len(taus), P.LAMP_GLOW_ENTRY)), 0), s1)
    sig_g = np.maximum((at(s_e + P.LAMP_GLOW_SIGMA_M)[1] - at(s_e)[1]) / P.LAMP_GLOW_SIGMA_M, 1e-3)
    sig_g = np.maximum(sig_g, near_sigma)
    dd = 1 / (3 * sig_g * (1 - P.LAMP_GLOW_G))
    return sig_g, dd, P.LAMP_GLOW_NEAR * dd, s_e, np.minimum(P.LAMP_GLOW_SOURCE_MFP / sig_g, P.LAMP_GLOW_SHIFT_MAX)


def lamp_glow(d, s1, taus, l, near_sigma=0.0):
    """float64: one lamp's diffuse glow at each lane (LAMP_GLOW_*), before its colour and the glow's strength: its
    power factor (gpow: its cone's solid angle times LAMP_GLOW / (LAMP_GLOW_SAMPLES 16 pi^2), the tracer's) times
    the part of its beam that scatters before the airframe (popen: the part of its probes that run free, plen: the
    others' mean length; a point light's popen the part of it the camera sees), its source along a spot's beam (no
    farther than half a blocked beam's length); near_sigma: the fog at the camera."""
    at, inverse = fog_fns(taus)
    sig_g, dd, near, s_e, along = glow_shape(taus, s1, near_sigma)
    spot = l["z"] > 1e-3
    popen, plen = min(max(l.get("popen", 1.0), 0.0), 1.0), max(l.get("plen", 0.0), 0.0)
    part = popen + (1 - popen) * (1 - np.exp(-plen * sig_g))
    cap = 1e9 if popen > 0 else 0.5 * plen
    shift = s_e + np.minimum(along, cap) if spot else np.zeros(len(d))
    lost = 1 - np.exp(-at(s1)[1])
    src = l["q"][None, :] - shift[:, None] * l["axis"][None, :]
    ksum = np.zeros(len(d))
    for i in range(P.LAMP_GLOW_SAMPLES):
        u = np.full(len(d), (i + 0.5) / P.LAMP_GLOW_SAMPLES)
        ti = -np.log(np.maximum(1 - u * lost, 1e-30))
        si = np.clip(inverse(ti), 0, s1)
        r2 = ((si[:, None] * d - src) ** 2).sum(1)
        # (within the lamp's range, as its direct light)
        wq = np.clip(1 - (((si[:, None] * d - l["q"][None, :]) ** 2).sum(1) / max(l["R"] ** 2, 1e-6)) ** 2, 0, 1) ** 2
        ksum += np.exp(-np.sqrt(r2) / P.LAMP_GLOW_LENGTH) / np.sqrt(r2 + near * near) * wq
    gpow = l["gpow"] if "gpow" in l else solid_angle(l["z"], l["w"]) * P.LAMP_GLOW / (P.LAMP_GLOW_SAMPLES * 16 * math.pi ** 2)
    return np.where(lamp_in_reach(d, s1, l), ksum * gpow * lost / dd * part, 0.0)


def lamp_of(rows) -> dict:
    """A lamp as the merge reads it: its record's 5 rows (float32)."""
    r = np.asarray(rows, F).astype(np.float64).reshape(5, 4)
    return {"q": r[0, :3], "R": r[0, 3], "axis": r[1, :3], "z": r[1, 3], "col": r[2, :3], "w": r[2, 3],
            "off": r[3, 0], "c": r[3, 1], "r": r[3, 2], "hs": r[3, 3], "plen": r[4, 0], "gpow": r[4, 1], "popen": r[4, 3]}


def check_merge(name: str, text: str, rng) -> None:
    site = P.find_merge_colour(P.Ir(text))
    patched, _ = P.patch_fog_scale(text, lamps=True)  # (the build's one patch of the merge)
    check(f"{name}: the fog scale's grid still there", "%mod.fg." in patched and "%mod.fs.f" in patched)
    # (each map lookup's texel pair stays in its row: the floor at most N - 2, both coordinates, every sample of both
    # stretches; the scenes rarely look up a blocked texel at a map's right edge, where a pair past it would show)
    floors = set(re.findall(r"^\s+(%[\w.]+) = call float @dx\.op\.unary\.f32\(i32 27, float %[\w.]+\)", patched, re.M))
    edge = f"0x{struct.unpack('<Q', struct.pack('<d', P.LAMP_SHADOW_N - 2.0))[0]:016X}"
    pairs = [x for x in re.findall(rf"= call float @dx\.op\.binary\.f32\(i32 36, float (%[\w.]+), float {edge}\)", patched)
             if x in floors]
    check(f"{name}: every map lookup's texel pair within its row ({len(pairs)})", len(pairs) == 2 * 2 * P.LAMP_SAMPLES)
    W, H = 1706.0, 960.0
    px = rng.uniform(0, W, LANES).astype(F)
    py = rng.uniform(0, H, LANES).astype(F)
    glob = np.zeros((300, 4), F)
    glob[105] = (W, H, 1 / W, 1 / H)
    glob[170, 0], glob[171, 1] = 1.172994, 2.085323
    # the view's axes (rows: right, up, forward), a random rotation
    qr, _ = np.linalg.qr(rng.normal(0, 1, (3, 3)))
    glob[134:137, :3] = qr
    glob[168] = (0, 0, -1.65405e-07, 0.05900002)
    glob[86, 0] = 0.0625
    frame = 0x0321
    flags = 64 | P.OWN_LIGHTS_BIT | (frame << 16)
    # the depth: from 2 m to the sky
    zv = np.exp(rng.uniform(np.log(2), np.log(2000), LANES))
    zv[:6] = 1e9
    zdev = (glob[168, 3] / zv + glob[168, 2]).astype(F)
    tl = re.search(r"^\s+(%[\w.]+) = call %dx\.types\.ResRet\.f32 @dx\.op\.textureLoad\.f32\(i32 66, %dx\.types\.Handle "
                   r"(%mod\.lm\.p\.\d+), i32 0", patched, re.M)
    check(f"{name}: the depth's load", bool(tl))
    z = re.search(rf"^\s+(%[\w.]+) = extractvalue %dx\.types\.ResRet\.f32 {re.escape(tl[1])}, 0$", patched, re.M)[1]
    # the profile: random fog, some cells stale
    nx, ny = P.FOG_PROFILE_N
    cells = np.cumsum(rng.uniform(0, 3, (ny, nx, 4)) * (rng.random((ny, nx, 1)) < 0.8), 2)
    cells[rng.random((ny, nx)) < 0.2, 1] = 0  # (a depth after clear air: not stored)
    stamps = np.full((ny, nx), (frame - 1) & 0xFFFF | 0x10000, np.int64)
    stamps[rng.random((ny, nx)) < 0.1] = (frame - P.LAMP_FRESH_FRAMES - 5) & 0xFFFF | 0x10000  # (stale)
    # the cells' surfaces: most far, some within the profile (the airframe in front)
    surf = np.stack([np.where(rng.random((ny, nx)) < 0.4, rng.uniform(2, 150, (ny, nx)), 1e5),
                     rng.uniform(0, 0.3, (ny, nx)), rng.uniform(0, 6, (ny, nx))], 2)
    # (cells whose surface is nearer than the march's first lit step: no fog stored, FOG_NEAR_FILL_M)
    blind = rng.random((ny, nx)) < 0.25
    surf[blind, 0] = rng.uniform(0.5, 14, int(blind.sum()))
    surf[blind, 1:] = 0
    cells[blind] = 0
    # the candidates: spots, point lights, disks; falloffs with and without the radius; one out of reach of most
    # rays; two at one place (one map); spheres about them (the airframe's stand-ins), some between lamp and camera
    recs, spheres = [], []
    for i in range(9):
        axis = rng.normal(0, 1, 3)
        axis /= np.linalg.norm(axis)
        q = rng.normal(0, 15, 3)
        if i == 7:
            q = recs[2][0:3].copy()
        kind = ("spot", "spot", "point", "disk", "spot", "disk", "point", "spot", "spot")[i]
        zc, wc = (rng.uniform(1, 80), -rng.uniform(0, 70) if rng.random() < 0.7 else 1.0) if kind != "point" else (0.0, 1.0)
        rad = float(rng.choice([0.0, 0.05, 0.6]))
        recs.append(np.array([*q, rng.uniform(8, 2500), *axis, zc, *rng.uniform(100, 1.3e5, 3), wc,
                              rng.uniform(0.1, 2.5) if kind == "disk" else 0.0,
                              1.0 if i % 3 else max(0.5 * max(rad, 0.01) ** 2, P.LAMP_FALL_MIN), rad,
                              1.0 if kind == "disk" else 0.0]))
        for _ in range(3):  # (around the lamp, 1.5-12 m off)
            dv = rng.normal(0, 1, 3)
            spheres.append((q + dv / np.linalg.norm(dv) * rng.uniform(1.5, 12), rng.uniform(0.5, 4)))
        if i % 2:  # (between the lamp and the camera)
            spheres.append((q * rng.uniform(0.3, 0.7), rng.uniform(0.5, 2)))
    recs[4][3] = 1.0  # (out of reach of most rays)
    recs[5][8:11] *= 1e-4  # (its glow doesn't count beside the others': LAMP_GLOW_CUT)
    # (a lamp behind the camera, its range short of it; one ahead, beyond many lanes' surfaces: in reach only where
    # the view's own stretch comes near, not its line behind the camera or past the surface)
    recs[6][0:4] = (*(-12.0 * qr[2] + np.array([0.5, 0.3, -0.2])), 9.0)
    recs[8][0:4] = (*(60.0 * qr[2] + np.array([1.0, -0.5, 0.7])), 15.0)
    # (a spot's beam into a sphere 3 m ahead: blocked; one half into a sphere's rim; a point light behind one)
    spheres.append((recs[0][0:3] - recs[0][4:7] * 3.0, 1.0))
    side = np.cross(recs[1][4:7], [0.0, 0.0, 1.0])
    spheres.append((recs[1][0:3] - recs[1][4:7] * 6.0 + side / np.linalg.norm(side) * 1.5, 1.5))
    spheres.append((recs[2][0:3] * 0.5, 1.5))
    # (lamp 7 at lamp 2's place, a point light too: one map, the sphere's)
    recs[7][4:8], recs[7][11:16] = recs[2][4:8], recs[2][11:16]
    recs = np.array(recs).astype(F).astype(np.float64)
    # (each map in the frame of the part its lamp sits on, LAMP_FRAME_*: made-up parts, one about every place, each
    # with a matrix of its own: turned, scaled unevenly, some mirrored; none about one lamp: the world's axes)
    part_rng = np.random.default_rng(20261130)
    part_of = {}

    def part(o, dirn, t1):
        key = tuple(np.round(np.asarray(o, np.float64), 3))
        if key not in part_of:
            m = np.linalg.qr(part_rng.normal(0, 1, (3, 3)))[0] @ np.diag(part_rng.uniform(0.5, 2.0, 3)) @ \
                np.array([[1.0, 0.4, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
            part_of[key] = (float(part_rng.uniform(0.01, 3.0)), m, len(part_of) + 5)
        hit = part_of[key]
        return hit if hit[0] < t1 and np.abs(key - recs[4][0:3]).max() > 0.01 else None
    prep = M.prepare(recs, M.spheres_surface(spheres), part=part)
    count = prep["count"]
    glow_k, tex_k, near_sigma = 3.0, 1.6, 3.25e-3  # (the texture past 1: its dark wisps take all the light)
    offset = rng.uniform(0, P.LAMP_TEX_N, 3)
    streak = np.array([0.55, -0.3, 0.6])  # (g: as at 4 texels a frame, k = 2)
    vol = M.tex_volume()
    words = np.zeros((P.LAMP_SHADOW_REGION + P.LAMP_SHADOW_BYTES) // 4, F)

    def put_lamps(w_, **head):
        h = {"frame": frame, "glow": glow_k, "strength": tex_k, "offset": offset, "sigma": near_sigma,
             "streak": streak, **head}
        lw = M.lamp_region_words(prep, h["frame"], h["glow"], h["strength"], h["offset"], h["sigma"], h.get("magic"),
                                 h["streak"])
        if "count" in h:
            lw.view(np.uint32)[1] = h["count"]
        w_[P.LAMP_REGION // 4:P.LAMP_REGION // 4 + len(lw)] = lw
    put_lamps(words)
    fw = M.frame_region_words(prep)
    words[P.LAMP_FRAME_REGION // 4:P.LAMP_FRAME_REGION // 4 + len(fw)] = fw
    for lamp in prep["lamps"]:
        if lamp["words"] is not None:
            words[lamp["address"] // 4:lamp["address"] // 4 + len(lamp["words"])] = lamp["words"].view(F)
    tw = M.tex_words(vol).ravel()
    words[P.LAMP_TEX_REGION // 4:P.LAMP_TEX_REGION // 4 + len(tw)] = tw.view(F)
    pb = P.FOG_PROFILE_REGION // 4
    for y in range(ny):
        for x in range(nx):
            c = pb + (y * nx + x) * P.FOG_PROFILE_CELL // 4
            words[c:c + 4] = cells[y, x]
            words[c + 4] = as_float(int(stamps[y, x]))
            words[c + 5:c + 8] = surf[y, x]
    lamps = [lamp_of(words[(P.LAMP_REGION + P.LAMP_HEADER + P.LAMP_RECORD * j) // 4:][:20]) for j in range(count)]
    maps = [prep["lamps"][prep["lamps"][j]["map"]]["words"] for j in range(count)]
    for j, l in enumerate(lamps):
        l["frame"], l["zoom"] = prep["lamps"][j]["frame"]["m"], prep["lamps"][j]["frame"]["zoom"]
    sphere = [l["zoom"] >= 1.0 for l in lamps]
    on_beam = [l["z"] <= 1e-3 or np.abs(l["frame"][:, 2] - M.beam_of(l["axis"])).max() < 1e-5 for l in lamps]
    check(f"{name}: the made-up lamps' maps: cones' and disks' on their beams, cones' zoomed, point lights' and disks' "
          "the sphere, each in a frame of its own, a shared map's frame and zoom shared",
          3 <= sum(sphere) <= count - 1 and all(on_beam)
          and all(abs(np.linalg.det(l["frame"]) - 1) < 1e-5 for l in lamps)
          and all(np.array_equal(lamps[j]["frame"], lamps[prep["lamps"][j]["map"]]["frame"])
                  and lamps[j]["zoom"] == lamps[prep["lamps"][j]["map"]]["zoom"] for j in range(count))
          and all(np.abs(l["frame"] - np.eye(3)).max() > 0.05 for l in lamps if not np.allclose(l["q"], recs[4][0:3])),
          f"{sphere} {on_beam}")
    check(f"{name}: the made-up lamps: every kind, a shared map, blocked and half-blocked beams, hidden point lights",
          count == 9 and any(prep["lamps"][j]["map"] != j for j in range(count))
          and any(l["hs"] > 0.5 and l["off"] > 0 for l in lamps) and any(l["c"] != 1.0 and l["r"] > 0 for l in lamps)
          and any(l["z"] > 1e-3 and l["popen"] == 0 for l in lamps) and any(l["z"] <= 1e-3 and l["popen"] < 1 for l in lamps)
          and any(l["z"] > 1e-3 and l["popen"] == 1 for l in lamps)
          and any(l["gpow"] == 0 for l in lamps) and sum(l["gpow"] > 0 for l in lamps) >= 4,
          str([(round(l["popen"], 2), round(l["plen"], 1)) for l in lamps]))
    cbs = {"b0 space50": mod_params(flags), 4800: glob}

    def far(x, y, z):  # (the scene's depth: the mock returns each lane's own, seeded below)
        x = np.asarray(x)
        return np.stack(np.broadcast_arrays(np.full(x.shape, glob[168, 2], F), 0.0, 0.0, 0.0), -1).astype(F)
    # the clouds' own alpha at the pixel: some opaque, some clear, most between
    alpha = rng.uniform(0, 1, LANES)
    alpha[rng.random(LANES) < 0.3] = 1.0
    alpha[:3] = 0.0
    alpha_name = P.merge_colour(P.Ir(text))[1]
    pos = {site["pos"][0]: px, site["pos"][1]: py, z: zdev, alpha_name: alpha.astype(F)}
    for dn, comp in re.findall(r"^\s+(%[\w.]+) = extractvalue %dx\.types\.Dimensions \S+, ([01])$", patched, re.M):
        pos[dn] = np.full(LANES, int(W if comp == "0" else H), np.int64)
    xi = rng.random(LANES).astype(F)
    e = Ev(patched, cbs, {**pos, "%mod.lmn.xi": xi}, buffer=words, texture=far)
    got_xi = np.asarray(Ev(patched, cbs, pos, buffer=words, texture=far)("%mod.lmn.xi"), np.float64)
    check(f"{name}: the samples at the middles of their shares (no jitter)", bool(np.all(got_xi == P.LAMP_SAMPLE_AT)))
    # the header: fresh, with lamps; else nothing more is read
    check(f"{name}: lamps in a fresh table", bool(np.all(np.asarray(e("%mod.lmn.has"), bool))))
    for what, head in (("a stale table", {"frame": frame - P.LAMP_FRESH_FRAMES - 5}), ("an empty table", {"count": 0}),
                       ("a table never written", None), ("a table of the first layout (its stamp's bit)", 0x10000),
                       ("a table of 28 Nov's tracer (its maps in the world's axes; its stamp's bit)", P.LAMP_STAMP_28NOV)):
        w2 = words.copy()
        if head is None:
            w2[P.LAMP_REGION // 4:P.LAMP_REGION // 4 + 4] = 0
        elif isinstance(head, int):
            w2[P.LAMP_REGION // 4] = as_float((frame & 0xFFFF) | head)
        else:
            put_lamps(w2, **head)
        check(f"{name}: no lamps from {what}", not np.any(np.asarray(
            Ev(patched, cbs, {**pos}, buffer=w2, texture=far)("%mod.lmn.has"), bool)))
    u, v = px.astype(np.float64) / W, py.astype(np.float64) / H
    du = qr[2][None, :] + qr[0][None, :] * ((2 * u - 1) / glob[170, 0])[:, None] + \
        qr[1][None, :] * ((1 - 2 * v) / glob[171, 1])[:, None]
    ln = np.linalg.norm(du, axis=1)
    d = du / ln[:, None]
    s1 = np.minimum(zv * ln, P.LAMP_S_END)
    al64 = alpha.astype(F).astype(np.float64)
    taus = profile_taus(cells, stamps, frame, u, v, surf, s1, al64, near_sigma, P.FOG_PROFILE_SMOOTH)
    taus_unfilled = profile_taus(cells, stamps, frame, u, v, surf, s1, al64, None, P.FOG_PROFILE_SMOOTH)
    filled = np.abs(taus - taus_unfilled).max(1) > 1e-6
    # (30 Nov: no fill, FOG_NEAR_FILL_M = 0: then none of the lanes)
    check(f"{name}: the fog at the camera filled in ({int(filled.sum())} lanes)",
          filled.sum() >= 3 if P.FOG_NEAR_FILL_M > 0 else not filled.any())
    # the fog the merge read (the profile, the fill, the cap) against the model; the lamps' light below from the
    # merge's own (float32 rounding of a bilinear weight near a cell's edge is a few 1e-4 of a depth, and where the
    # fog beyond a knot is a small difference of two depths, as the fill's flat profile beyond 6 m, that's percents of
    # the light there: the light's check is of the light)
    got_taus = np.stack([np.asarray(e(f"%mod.lmn.tau{k}"), np.float64) for k in range(4)], 1)
    terr = np.abs(got_taus - taus) / (1e-3 * np.maximum(taus, 1e-3))
    check(f"{name}: the fog read from the profile", bool(np.all(terr <= 1)), f"worst {terr.max():.2f} of the tolerance")
    # the same from the cells the add-on's pass resolved (FOG_RES_*): the model's, and the cells' own read's
    import glow_lattice_lab as LAT
    prof8 = np.zeros((ny, nx, 8), np.uint32)
    prof8[..., :4] = cells.astype(F).view(np.uint32)
    prof8[..., 4] = stamps.astype(np.uint32)
    prof8[..., 5:] = surf.astype(F).view(np.uint32)
    res = LAT.resolve(prof8, frame)
    rb = P.FOG_RES_REGION // 4
    wr = np.zeros(rb + (P.FOG_RES_HEADER + nx * ny * 16) // 4, F)
    wr[:len(words)] = words
    wr.view(np.uint32)[rb + P.FOG_RES_HEADER // 4:] = res.ravel()
    cap = -np.log(np.maximum(1.0 - al64, 1e-6))
    want_r = np.minimum(LAT.resolved_taus(res, u, v, s1), cap[:, None])

    def resolved(stamp, bit=P.FOG_RES_BIT):
        wr.view(np.uint32)[rb] = stamp
        return Ev(patched, {"b0 space50": mod_params(flags | bit), 4800: glob}, {**pos, "%mod.lmn.xi": xi}, buffer=wr,
                  texture=far)
    er = resolved(P.FOG_RES_MAGIC16 << 16 | ((frame - 1) & 0xFFFF))
    got_r = np.stack([np.asarray(er(f"%mod.lmn.tau{k}"), np.float64) for k in range(4)], 1)
    rerr = np.abs(got_r - want_r) / (1e-3 * np.maximum(want_r, 1e-3))
    oerr = np.abs(got_r - got_taus) / np.maximum(got_taus, 1e-3)
    check(f"{name}: the fog read from the resolved cells: the model's, and the cells' own read's within the codes' steps",
          bool(np.all(np.asarray(er("%mod.lmn.pres"), bool))) and bool(np.all(rerr <= 1)) and oerr.max() < 2e-3,
          f"worst {rerr.max():.2f} of the tolerance, {oerr.max() * 100:.3f} % off the cells' own read")
    check(f"{name}: the resolved cells only with the bit, the header's mark and a frame within {P.LAMP_FRESH_FRAMES}",
          not np.asarray(e("%mod.lmn.pres"), bool).any()
          and not np.asarray(resolved(P.FOG_RES_MAGIC16 << 16 | ((frame - 1) & 0xFFFF), 0)("%mod.lmn.pres"), bool).any()
          and not np.asarray(resolved((frame - 1) & 0xFFFF)("%mod.lmn.pres"), bool).any()
          and not np.asarray(resolved(P.FOG_RES_MAGIC16 << 16 | ((frame - P.LAMP_FRESH_FRAMES - 1) & 0xFFFF))(
              "%mod.lmn.pres"), bool).any()
          and np.asarray(resolved(P.FOG_RES_MAGIC16 << 16 | ((frame - P.LAMP_FRESH_FRAMES) & 0xFFFF))(
              "%mod.lmn.pres"), bool).all())
    blk = {b: patched[patched.index(f"\nmod.lm.{b}:"):] for b in ("pr", "po")}
    loads = {b: blk[b][:blk[b].index("\n  br label %mod.lm.pt")].count("rawBufferLoad") for b in blk}
    check(f"{name}: 16 loads a pixel from the resolved cells, 32 from the cells", loads == {"pr": 16, "po": 32}, str(loads))
    taus = got_taus
    fog = taus[:, 3] > P.LAMP_TAU_MIN
    check(f"{name}: fog per pixel", np.array_equal(np.asarray(e("%mod.lmn.fog"), bool), fog))
    mist = np.maximum(-np.log(np.maximum(1 - al64, 1e-6)), near_sigma * np.minimum(s1, P.FOG_NEAR_FILL_M)) > P.LAMP_TAU_MIN
    check(f"{name}: cloud or fog at the pixel", np.array_equal(np.asarray(e("%mod.lmn.mist"), bool), mist)
          and (mist.all() if P.FOG_NEAR_FILL_M > 0 else mist.any() and not mist.all()))
    # (no fog at the camera and no cloud at the pixel: none, the lamps aren't read)
    w6 = words.copy()
    put_lamps(w6, sigma=0.0)
    e6 = Ev(patched, cbs, {**pos, "%mod.lmn.xi": xi}, buffer=w6, texture=far)
    fog6 = np.asarray(e6("%mod.lmn.fog"), bool)
    check(f"{name}: no fog where the clouds have none ({int((~fog6).sum())} lanes)", not fog6[:3].any() and fog6.any()
          and np.array_equal(fog6, np.asarray(e6("%mod.lmn.tau3"), np.float64) > P.LAMP_TAU_MIN))
    mist6 = np.asarray(e6("%mod.lmn.mist"), bool)
    check(f"{name}: ... and those pixels leave before the profile", not mist6[:3].any()
          and np.array_equal(mist6, -np.log(np.maximum(1 - al64, 1e-6)) > P.LAMP_TAU_MIN))
    got_n = np.asarray(e(re.search(r"%mod\.lmn\.more = icmp ult i32 %mod\.lmn\.j1, (\S+)", patched)[1]), np.int64)
    check(f"{name}: the loop's count", bool(np.all(got_n == count)))
    # the blocks: what runs when
    def br(label_a, label_b):
        m = re.search(rf"br i1 (%[\w.]+), label {re.escape(label_a)}, label {re.escape(label_b)}", patched)
        return m[1] if m else None
    check(f"{name}: the branches", br("%mod.lm.go", "%mod.lm.join") is not None
          # (lamps or the airport glow map, tools/test_ground_glow.py; the lamps' loop only with lamps)
          and br("%mod.lm.px", "%mod.lm.done") == "%mod.lmn.any" and br("%mod.lm.pv", "%mod.lm.done") == "%mod.lmn.mist"
          and "  %mod.lmn.any = or i1 %mod.lmn.has, %mod.lmn.gmap" in patched
          # (the glow from its lattice, else the view walked through the map: tools/test_ground_glow.py)
          and br("%mod.vl.go", "%mod.lm.pf") == "%mod.lmn.glat" and br("%mod.lm.pf", "%mod.lm.done") == "%mod.lmn.has"
          and br("%mod.gg.go", "%mod.lm.pfj") == "%mod.lmn.gwalk"
          and br("%mod.lm.loop", "%mod.lm.done") == "%mod.lmn.lgo"
          and "  %mod.lmn.lgo = and i1 %mod.lmn.fog, %mod.lmn.has" in patched
          and br("%mod.lm.lamp", "%mod.lm.next") == "%mod.lmn.reach" and br("%mod.lmg.go", "%mod.lm.mid") == "%mod.lmn.gon"
          and br("%mod.lmm.go", "%mod.lm.lend") == "%mod.lmn.hm" and br("%mod.lmf.go", "%mod.lm.mjoin") == "%mod.lmn.hf"
          and br("%mod.lmo.go", "%mod.lm.lend") == "%mod.lmn.ho" and br("%mod.lmp.go", "%mod.lm.lend") == "%mod.lmn.hg")
    zf = r"0\.000000e\+00"
    check(f"{name}: the parts' joins", re.search(
        rf"%mod\.lmn\.msa = phi float \[ %mod\.lmn\.msv, %mod\.lmf\.go \], \[ {zf}, %mod\.lmm\.go \]", patched) is not None
        and re.search(
        rf"%mod\.lmn\.msb = phi float \[ %mod\.lmn\.msa, %mod\.lmp\.go \], \[ %mod\.lmn\.msa, %mod\.lmo\.go \], "
        rf"\[ %mod\.lmn\.msa, %mod\.lm\.mjoin \], \[ {zf}, %mod\.lm\.mid \], \[ {zf}, %mod\.lm\.midb \]", patched)
        is not None and re.search(
        rf"%mod\.lmn\.oa = phi float \[ %mod\.lmn\.ov, %mod\.lmp\.go \], \[ {zf}, %mod\.lmo\.go \], "
        rf"\[ {zf}, %mod\.lm\.mjoin \], \[ {zf}, %mod\.lm\.mid \], \[ {zf}, %mod\.lm\.midb \]", patched) is not None
        and "  br i1 %mod.lmn.hb, label %mod.lm.midb, label %mod.lm.lend" in patched and re.search(
        rf"%mod\.lmn\.ga = phi float \[ %mod\.lmn\.gv, %mod\.lmg\.go \], \[ {zf}, %mod\.lm\.lamp \]", patched) is not None)
    contrib = [re.search(rf"%mod\.lmn\.c{c} = phi float \[ (%[\w.]+), %mod\.lm\.lend \], \[ {zf}, %mod\.lm\.loop \]",
                         patched) for c in range(3)]
    check(f"{name}: lamps out of reach add nothing", all(contrib))
    contrib = [m[1] for m in contrib]
    check(f"{name}: no lamps, no cloud, no fog: no light", all(re.search(
        rf"%mod\.lmn\.la{c} = phi float \[ %mod\.lmn\.b{c}, %mod\.lm\.next \], \[ {zf}, %mod\.lm\.pfj \], "
        rf"\[ {zf}, %mod\.vl\.go \], \[ {zf}, %mod\.lm\.px \], \[ {zf}, %mod\.lm\.go \]", patched)
        and f"  %mod.lmn.l{c} = fadd fast float %mod.lmn.la{c}, %mod.lmn.gd{c}" in patched for c in range(3)))
    check(f"{name}: the loop's sums", all(
        phi_next(patched, f"%mod.lmn.a{c}", "%mod.lm.next") == f"%mod.lmn.b{c}"
        and re.search(rf"%mod\.lmn\.b{c} = fadd fast float %mod\.lmn\.a{c}, %mod\.lmn\.c{c}$", patched, re.M)
        for c in range(3)) and phi_next(patched, "%mod.lmn.j", "%mod.lm.next") == "%mod.lmn.j1")
    acc = {f"%mod.lmn.a{c}": np.zeros(LANES, F) for c in range(3)}
    xi64 = xi.astype(np.float64)
    tex = {"vol": vol, "amp": tex_k, "offset": offset, "streak": streak}
    counts = {"reach": 0, "more": 0, "once": 0, "shaded": 0, "textured": 0, "behind": 0, "floored": 0}

    def lamp_check(what, j, w_, l, mp, tex_, glow_=glow_k, sigma_=near_sigma, acc_=None, pe_=None):
        accs = acc if acc_ is None else acc_
        seeds_ = {**pos, "%mod.lmn.xi": xi, "%mod.lmn.j": np.full(LANES, j, np.int64), **accs}
        cbs_ = cbs
        if pe_ is not None:  # (another pre-exposure: the floor's place)
            glob_ = glob.copy()
            glob_[86, 0] = pe_
            cbs_ = {**cbs, 4800: glob_}
        ej = Ev(patched, cbs_, seeds_, buffer=w_, texture=far)
        reach = np.asarray(ej("%mod.lmn.reach"), bool)
        check(f"{name}: lamp {j}'s reach {what}", np.array_equal(reach, lamp_in_reach(d, s1, l)))
        lit = reach & fog
        more, once, len_m, len_o = lamp_parts(d, s1, taus, xi64, l, mp, tex_)
        # the glow: only a lamp's whose power counts
        glow = glow_ * lamp_glow(d, s1, taus, l, sigma_)
        ga = np.asarray(ej("%mod.lmn.ga"), np.float64)
        check(f"{name}: lamp {j}'s glow counts or not {what}",
              bool(np.all(np.asarray(ej("%mod.lmn.gon"), bool) == (l["gpow"] > 0 and glow_ > 0))))
        ok = True
        if lit.any():
            gerr = (np.abs(ga - glow) / np.maximum(np.abs(glow), 1e-3 * np.abs(glow[lit]).max() + 1e-30))[lit]
            if not np.all(np.isfinite(ga[lit])) or gerr.max() > 3e-3:
                check(f"{name}: lamp {j}'s glow {what}", False, f"max relative error {gerr.max():.2e}")
                ok = False
        # the stretches: sampled when long enough and able to add LAMP_CULL of the light already there
        col_max = l["col"].max()
        acc_max = np.max(np.stack([np.asarray(accs[f"%mod.lmn.a{c}"], np.float64) for c in range(3)]), 0)
        bm_w, bo_w = stretch_bounds(d, s1, taus, xi64, l, tex_["amp"] if tex_ else 0.0)
        bm, bo = np.asarray(ej("%mod.lmn.bm"), np.float64), np.asarray(ej("%mod.lmn.bo"), np.float64)
        long_m, long_o = len_m > P.LAMP_STRETCH_MIN, len_o > P.LAMP_STRETCH_MIN
        for part, got, want, on in (("the widened cone's", bm, bm_w, lit & long_m),
                                    ("the cone's", bo, bo_w, lit & long_m & long_o)):
            berr = (np.abs(got - want) / np.maximum(np.abs(want), 1e-3 * np.abs(want[on]).max() + 1e-30))[on] if on.any() else np.zeros(1)
            if berr.max() > 3e-3:
                check(f"{name}: lamp {j}: {part} stretch's bound {what}", False, f"max relative error {berr.max():.2e}")
                ok = False
        on = lit & long_m
        check(f"{name}: lamp {j}: the bounds are bounds {what}", bool(np.all((bm * 1.001 + 1e-30 >= col_max * np.abs(more))[on]))
              and bool(np.all((bo * 1.001 + 1e-30 >= col_max * np.abs(once))[on & long_o])),
              f"{(col_max * np.abs(more) / np.maximum(bm, 1e-30))[on].max() if on.any() else 0:.3f}, "
              f"{(col_max * np.abs(once) / np.maximum(bo, 1e-30))[on].max() if on.any() else 0:.3f} of them")
        there = np.maximum(P.LAMP_CULL * (acc_max + col_max * glow),
                           P.LAMP_FLOOR / float(F(glob[86, 0] if pe_ is None else pe_)))
        hm, hf, hl, hg_ = (np.asarray(ej(x), bool) for x in ("%mod.lmn.hm", "%mod.lmn.hf", "%mod.lmn.ho", "%mod.lmn.hg"))
        # (the whole stretch behind the lamp's cone, LAMP_BEHIND_MARGIN: left out only where neither light is any)
        hb = np.broadcast_to(np.asarray(ej("%mod.lmn.hb"), bool), hm.shape)
        check(f"{name}: lamp {j} left out behind its cone only where it gives no light {what}",
              bool(np.all(more[lit & ~hb] == 0)) and bool(np.all(once[lit & ~hb] == 0))
              and (hb.all() if l["z"] <= 1e-3 else True),
              f"{np.abs(more[lit & ~hb]).max() if (lit & ~hb).any() else 0:.2e}, {np.abs(once[lit & ~hb]).max() if (lit & ~hb).any() else 0:.2e}")
        # (a stretch within 1e-4 of the threshold, a bound within 1 % of the light to beat: either side in float32)
        sure_l = np.abs(len_m - P.LAMP_STRETCH_MIN) > 1e-4
        sure_lo = np.abs(len_o - P.LAMP_STRETCH_MIN) > 1e-4
        sure_m = np.abs(bm_w - there) > 0.01 * np.maximum(there, 1e-30)
        sure_o = np.abs(bo_w - there) > 0.01 * np.maximum(there, 1e-30)
        check(f"{name}: lamp {j}'s stretches sampled or not {what}",
              np.array_equal(hm[lit & sure_l], long_m[lit & sure_l])
              and np.array_equal(hf[lit & hm & sure_m], (bm_w >= there)[lit & hm & sure_m])
              and np.array_equal(hl[lit & hm & sure_lo], long_o[lit & hm & sure_lo])
              and np.array_equal(hg_[lit & hm & hl & sure_o], (bo_w >= there)[lit & hm & hl & sure_o]))
        hm = hm & hb
        ho = hl & hg_
        msv, ov = np.asarray(ej("%mod.lmn.msv"), np.float64), np.asarray(ej("%mod.lmn.ov"), np.float64)
        for part, got, want, on in (("more", msv, more, lit & hm & hf), ("once", ov, once, lit & hm & ho)):
            if not on.any():
                continue
            scale = np.maximum(np.abs(want), 1e-3 * np.abs(want[on]).max() + 1e-12)
            err = (np.abs(got - want) / scale)[on]
            if not np.all(np.isfinite(got[on])) or err.max() > 3e-3:
                check(f"{name}: lamp {j}'s light that scattered {part} {what}", False, f"max relative error {err.max():.2e}")
                ok = False
        # the lamp's whole light: the parts by their branches, the glow, its colour
        seeds = {"%mod.lmn.msb": np.where(hm & hf, msv, 0).astype(F), "%mod.lmn.oa": np.where(hm & ho, ov, 0).astype(F)}
        ej2 = Ev(patched, cbs_, {**seeds_, **seeds}, buffer=w_, texture=far)
        got = np.stack([np.asarray(ej2(c), np.float64) for c in contrib], 1)
        want = (np.where(hm & hf, more, 0) + np.where(hm & ho, once, 0) + glow)[:, None] * l["col"][None, :]
        if lit.any():
            scale = np.maximum(np.abs(want), 1e-3 * np.abs(want[lit]).max() + 1e-12)
            err = (np.abs(got - want) / scale)[lit]
            if not np.all(np.isfinite(got[lit])) or err.max() > 3e-3:
                check(f"{name}: lamp {j}'s light {what}", False, f"max relative error {err.max():.2e}")
                ok = False
        return {"reach": lit, "hm": hm & hf, "ho": ho, "more": more, "once": once, "glow": glow, "ok": ok,
                "behind_cone": int((lit & ~hb).sum()), "dark": int((lit & (more == 0) & (once == 0)).sum()),
                "floored": int((lit & hm & ~hf & (P.LAMP_CULL * (acc_max + col_max * glow) < bm_w)).sum()),
                "culled": int((lit & hm & ~hf).sum()) + int((lit & hm & hl & ~hg_).sum())}

    for j, l in enumerate(lamps):
        r = lamp_check("", j, words, l, maps[j], tex)
        counts["reach"] += int(r["reach"].sum())
        counts["behind_cone"] = counts.get("behind_cone", 0) + r["behind_cone"]
        counts["dark"] = counts.get("dark", 0) + r["dark"]
        counts["floored"] += r["floored"]  # (left out by the floor alone)
        # (lanes whose line passes within the lamp's range, but behind the camera or past the scene's surface)
        counts["behind"] += int((~lamp_in_reach(d, s1, l) & (np.maximum(l["q"] @ l["q"] - (d @ l["q"]) ** 2, 0) < l["R"] ** 2)).sum())
        counts["more"] += int((r["reach"] & r["hm"]).sum())
        counts["once"] += int((r["reach"] & r["hm"] & r["ho"]).sum())
        clear = lamp_parts(d, s1, taus, xi64, l, None, tex)
        counts["shaded"] += int((r["reach"] & r["hm"] & (r["more"] < 0.9 * clear[0])).sum())
        plain = lamp_parts(d, s1, taus, xi64, l, maps[j], None)
        counts["textured"] += int((r["reach"] & r["hm"] & (np.abs(r["more"] - plain[0]) > 0.01 * np.abs(plain[0]))).sum())
    COUNTS[name] = counts
    check(f"{name}: lamps tested {counts}", counts["behind_cone"] >= 20 and counts["reach"] >= 150 and counts["more"] >= 60 and counts["once"] >= 15
          and counts["shaded"] >= 10 and counts["textured"] >= 10 and counts["reach"] - counts["more"] >= 40 and counts["behind"] >= 10)
    # light already at the pixel (the lamps before): the stretches that can't add to it are left out
    acc_there = {f"%mod.lmn.a{c}": (10.0 ** rng.uniform(-3, 5, LANES)).astype(F) for c in range(3)}
    culled = sum(lamp_check("with light already there", j, words, lamps[j], maps[j], tex, acc_=acc_there)["culled"]
                 for j in range(count))
    check(f"{name}: stretches left out for the light already there ({culled})", culled >= 40)
    # ... and under the floor (a pre-exposure of a millionth: the floor at 50 of the scene's units)
    floored = sum(lamp_check("with a high floor", j, words, lamps[j], maps[j], tex, pe_=1e-6)["floored"] for j in range(count))
    check(f"{name}: stretches left out under the floor ({floored})", floored >= 30)
    # ... and for the lamp's own glow (made strong: the strength's setting)
    w0 = words.copy()
    put_lamps(w0, glow=3e5)
    glowing = [j for j in range(count) if lamps[j]["gpow"] > 0][:4]
    culled = sum(lamp_check("beside its own strong glow", j, w0, lamps[j], maps[j], tex, 3e5)["culled"] for j in glowing)
    check(f"{name}: stretches left out for the lamp's own glow ({culled})", culled >= 10)
    # the texture off (its strength 0; its volume not written), the glow's strength 0, another fog at the camera
    w0 = words.copy()
    put_lamps(w0, strength=0.0)
    lamp_check("without the texture", 0, w0, lamps[0], maps[0], None)
    w0 = words.copy()
    put_lamps(w0, magic=0)
    lamp_check("before the texture's volume is written", 1, w0, lamps[1], maps[1], None)
    w0 = words.copy()
    put_lamps(w0, glow=0.0, sigma=0.05)
    taus_keep = taus
    e5 = Ev(patched, cbs, {**pos, "%mod.lmn.xi": xi}, buffer=w0, texture=far)
    taus = np.stack([np.asarray(e5(f"%mod.lmn.tau{k}"), np.float64) for k in range(4)], 1)
    fog_keep, fog = fog, taus[:, 3] > P.LAMP_TAU_MIN
    lamp_check("without the glow, in denser fog at the camera", 3, w0, lamps[3], maps[3], tex, 0.0, 0.05)
    taus, fog = taus_keep, fog_keep
    # the switch: the bits
    for f2, want_any in ((flags, True), (flags & ~P.OWN_LIGHTS_BIT, False), (flags & ~64, False)):
        e2 = Ev(patched, {**cbs, "b0 space50": mod_params(f2)}, {**pos}, buffer=words, texture=far)
        check(f"{name}: on with flags {f2:#x}", bool(np.all(np.asarray(e2(br("%mod.lm.go", "%mod.lm.join")), bool))) == want_any)
    # the merge's colour takes the light, in the scene's units
    for c, b in enumerate(site["bases"]):
        check(f"{name}: channel {c} lit", re.search(
            rf"^\s+%mod\.lmn\.o{c} = call float @dx\.op\.tertiary\.f32\(i32 46, float %mod\.lmn\.f{c}, float "
            rf"%mod\.lmn\.pe, float {re.escape(b)}\)$", patched, re.M) is not None)
        users = [l_ for l_ in patched.splitlines() if re.search(rf"{re.escape(b)}(?![\w.])", l_.split(" = ", 1)[-1])
                 and not l_.strip().startswith(f"%mod.lmn.o{c} ")]
        check(f"{name}: channel {c}'s colour used lit only (the fog grid too)", not users, str(users[:2]))
        check(f"{name}: the fog grid takes the lit colour {c}", re.search(
            rf"^\s+%mod\.fg\.[\w.]+ = .*%mod\.lmn\.o{c}(?![\w.])", patched, re.M) is not None)


# ---------------------------------------------------------------- the sim's own beams

def check_beams(rng, limit=None) -> int:
    """patch_beam_own on every variant of BEAM_ENTRIES: each light's share of its own beam (every kind, near, in the
    fade, far; the mod's lights on and off), the early way out, every colour output times the share, exactly the
    stock outputs otherwise."""
    n = 0
    for entry in P.BEAM_ENTRIES:
        for f in sorted((DISASM / entry).glob("0x*.asm"))[:limit]:
            n += 1
            name = f"{entry[len('ph_deferred_omni_'):]} {f.name.split('.')[0]}"
            text = f.read_text(encoding="utf-8", errors="replace")
            patched, _ = P.patch_beam_own(text)
            cam = rng.normal(0, 500, 3)
            glob = np.zeros((300, 4), F)
            glob[132, :3] = cam
            made = made_up_lights(rng, cam)
            lights = made[:29] + made[-len(FILL_PLAN):]
            for on in (True, False):
                flags = 64 | (P.OWN_LIGHTS_BIT if on else 0) | (0x55 << 16)
                kept = set()
                for i, l in enumerate(lights):
                    omni = light_list([l], 1)[:160]
                    ev = Ev(patched, {"b0 space50": mod_params(flags), 2560: omni, 4800: glob}, {})
                    keep = float(np.ravel(ev("%mod.bkn.keep"))[0])
                    dead = bool(np.ravel(ev("%mod.bkn.dead"))[0])
                    f_ = l["flags"]
                    point, ds = bool(f_ & 64), bool(f_ & 6)
                    ortho = not point and not ds and bool(f_ & 8)
                    ours = (bool(f_ & P.LAMP_EXTERIOR) and not ortho and not f_ & 0x4000
                            and abs(l["scale"] - 1) <= P.LAMP_SCALE_TOL and not is_fill(l))
                    dist = float(np.linalg.norm(np.asarray(l["pos"], F).astype(np.float64) - cam.astype(F).astype(np.float64)))
                    tt = min(max((dist - P.LAMP_FADE_M[0]) / (P.LAMP_FADE_M[1] - P.LAMP_FADE_M[0]), 0), 1)
                    want = tt * tt * (3 - 2 * tt) if on and ours else 1.0
                    if abs(keep - want) > 2e-3 or dead != (keep <= 0):
                        check(f"{name}: light {i} ({l['kind']}, {l['where']}, the mod's lights {'on' if on else 'off'}): "
                              f"its beam's share", False, f"{keep} vs {want}, out {dead}")
                    kept.add((l["kind"], l["where"], min(max(round(keep, 1), 0.1), 0.9) if 0 < keep < 1 else keep))
                if on:
                    check(f"{name}: near lights the mod takes have no beam of the sim's, the others all of it; in the fade "
                          "a part", ("spot", "near", 0.0) in kept and ("disk", "near", 0.0) in kept
                          and ("ortho", "near", 1.0) in kept and ("without falloff", "near", 1.0) in kept
                          and ("cockpit", "near", 1.0) in kept and ("spot", "far", 1.0) in kept
                          and ("spot", "scaled", 1.0) in kept and any(k[1] == "fading" and 0 < k[2] < 1 for k in kept),
                          str(sorted(kept, key=str)))
                    check(f"{name}: fills (still bright at their range) keep the sim's beam whole, a lamp just under "
                          "the limit has none", ("spot", "fill", 1.0) in kept and ("disk", "over", 1.0) in kept
                          and ("spot", "over", 1.0) in kept and ("omni (no kind)", "over", 1.0) in kept
                          and ("spot", "under", 0.0) in kept, str(sorted(kept, key=str)))
                else:
                    check(f"{name}: without the mod's lights every beam whole", all(k[2] == 1.0 for k in kept))
            # the way out and the outputs
            zero = patched.split("\nmod.bk.zero:\n", 1)[1].split("\n\n", 1)[0].splitlines()
            alpha = re.findall(r"storeOutput\.f32\(i32 5, i32 0, i32 0, i8 3, float (\S+)\)", text)
            check(f"{name}: the way out", "br i1 %mod.bkn.dead, label %mod.bk.zero, label %mod.bk.cont" in patched
                  and [l_.strip() for l_ in zero] == [f"call void @dx.op.storeOutput.f32(i32 5, i32 0, i32 0, i8 {c}, "
                                                      f"float 0.000000e+00)" for c in range(3)] + [
                      f"call void @dx.op.storeOutput.f32(i32 5, i32 0, i32 0, i8 3, float {alpha[0]})", "ret void"]
                  and len(set(alpha)) == 1)
            stock = re.findall(r"storeOutput\.f32\(i32 5, i32 (\d+), i32 0, i8 (\d), float (\S+)\)", text)
            rest = patched.split("\nmod.bk.cont:\n", 1)[1]
            got = re.findall(r"storeOutput\.f32\(i32 5, i32 (\d+), i32 0, i8 (\d), float (\S+)\)", rest)
            ok = len(got) == len(stock)
            for (r_, c_, v_), (r2, c2, v2) in zip(stock, got):
                if c_ == "3":
                    ok = ok and (r_, c_, v_) == (r2, c2, v2)
                else:
                    ok = ok and (r_, c_) == (r2, c2) and re.search(
                        rf"^\s+{re.escape(v2)} = fmul fast float {re.escape(v_)}, %mod\.bkn\.keep$", rest, re.M) is not None
            check(f"{name}: every colour output times the share, the alpha as it was", ok and len(stock) >= 4)
            check(f"{name}: no block comes from the entry's first half but the two",
                  not re.search(r"phi [^\n]*, %0 \]", patched) and patched.count(", %mod.bk.cont ]") >= 1)
            # (the rest of the shader untouched: the stock lines all still there, in order)
            pl = patched.splitlines()
            it = iter(pl)
            body = [l_ for l_ in text.splitlines() if l_.startswith("  %") and " = phi " not in l_ and "storeOutput" not in l_]
            check(f"{name}: the stock instructions all there, in order", all(any(l_ == x for x in it) for l_ in body))
    return n


# ---------------------------------------------------------------- the maths, the add-on

def check_estimator() -> None:
    """The equiangular estimator, averaged over its jitter, against the integral it estimates (numerical): fog
    from a random profile, a random lamp (spots, disks with their apex and half space, either falloff)."""
    rng = np.random.default_rng(9)
    for trial in range(48):
        d = rng.normal(0, 1, 3)
        d /= np.linalg.norm(d)
        axis = rng.normal(0, 1, 3)
        l = {"q": rng.normal(0, 15, 3), "R": rng.uniform(20, 2500), "axis": axis / np.linalg.norm(axis),
             "z": rng.uniform(1, 20), "w": -rng.uniform(0, 15) if rng.random() < 0.6 else 1.0}
        if trial % 3 == 1:
            l.update(off=rng.uniform(0.2, 3), hs=1.0)
        if trial % 4 == 2:
            l.update(r=rng.uniform(0.05, 2.0))
            l["c"] = max(0.5 * l["r"] ** 2, P.LAMP_FALL_MIN) if trial % 8 == 2 else 1.0
        off, cf, rs, disk = l.get("off", 0.0), l.get("c", 1.0), l.get("r", 0.0), l.get("hs", 0.0) > 0.5
        taus = np.cumsum(rng.uniform(0, 2, 4))[None, :]
        s1 = rng.uniform(5, P.LAMP_S_END)
        xs = (np.arange(4000) + 0.5) / 4000
        est = lamp_light(np.repeat(d[None, :], len(xs), 0), np.full(len(xs), s1), np.repeat(taus, len(xs), 0), xs,
                         l).mean()
        # the same integrand, sampled finely in s
        ss = np.linspace(0, s1, 400001)
        sig, tau = fog_fns(np.repeat(taus, len(ss), 0))[0](ss)  # (the profile as the merge reads it)
        v = l["q"][None, :] - ss[:, None] * d
        vv = np.maximum((v * v).sum(1), 1e-6)
        dist = np.sqrt(vv)
        L = v / dist[:, None]
        da = v @ l["axis"]
        cc = (da + off) / np.sqrt(np.maximum(vv + 2 * off * da + off * off, 1e-6))
        front = np.where(disk & (da <= 0), 0.0, 1.0)
        cone = np.clip(cc * l["z"] + l["w"], 0, 1) ** 3
        win = np.clip(1 - (vv / l["R"] ** 2) ** 2, 0, 1) ** 2 * front
        mu = L @ d
        p0 = sum(wt * hg(g, mu) for g, wt in P.LAMP_PHASE)
        tl = tau / np.maximum(ss, 0.5) * dist
        e1 = np.exp(-tl)
        ems = P.LAMP_MS_WEIGHT * (1 - e1) * np.exp(-P.LAMP_MS_DECAY * tl)
        ccw = 1 - (1 - cc) / np.minimum(1 + P.LAMP_MS_SPREAD * P.LAMP_MS_TRANSPORT * tl, P.LAMP_MS_WIDEN_MAX)
        cone_ms = np.clip(ccw * l["z"] + l["w"], 0, 1) ** 3
        tr = np.maximum(dist - rs, 0)
        f = sig * np.exp(-tau) * (cone * p0 * e1 + cone_ms * hg(P.LAMP_MS_G, mu) * ems) * win / (tr * tr + cf)
        num = (getattr(np, "trapezoid", None) or np.trapz)(f, ss)
        if abs(est - num) > 3e-3 * abs(num) + 1e-9:
            check(f"the estimator, trial {trial}", False, f"{est} vs {num}")
            return


def check_glow_estimator() -> None:
    """The glow's 4-point rule (fixed points) against the integral it stands for: the fog in front scattering
    fluence / 4 pi, fluence P e^(-r / L) / (4 pi D sqrt(r^2 + (LAMP_GLOW_NEAR D)^2)) from the source along the
    lamp's beam (numerical); and the part of a blocked beam that scatters before the airframe. The rule is a
    quadrature, not an estimate that averages out: over many lamps and views it has no bias, most within a few
    percent, a source right beside the view the worst (measured, 1500 trials: mean +-1 %, 95 % within 8 %, worst
    49 %)."""
    rng = np.random.default_rng(11)
    errs = []
    for trial in range(120):
        d = rng.normal(0, 1, 3)
        d /= np.linalg.norm(d)
        axis = rng.normal(0, 1, 3)
        z = rng.uniform(1, 80)
        l = {"q": rng.normal(0, 30, 3), "axis": axis / np.linalg.norm(axis), "z": z, "w": -rng.uniform(0, 0.98) * z}
        if rng.random() < 0.3:
            l["z"], l["w"] = 0.0, 1.0
        l["R"] = 1e5  # (the rule itself: the range's window checked with the merge)
        if trial % 3 == 0:
            l.update(popen=float(rng.choice([0.0, 0.4, 0.8])), plen=rng.uniform(1, 40))
        taus = np.cumsum(rng.uniform(0, 2, 4))[None, :]
        s1 = rng.uniform(5, P.LAMP_S_END)
        est = lamp_glow(d[None, :], np.array([s1]), taus, l)[0]
        at, inverse = fog_fns(taus)
        sig_g, dd, near, s_e, along = (x[0] for x in glow_shape(taus, np.array([s1])))
        popen, plen = l.get("popen", 1.0), l.get("plen", 0.0)
        spot = l["z"] > 1e-3
        shift = s_e + min(along, 1e9 if popen > 0 else 0.5 * plen) if spot else 0.0
        part = popen + (1 - popen) * (1 - math.exp(-plen * sig_g))
        src = l["q"] - shift * l["axis"]
        ss = np.linspace(0, s1, 100001)
        at_n, _ = fog_fns(np.repeat(taus, len(ss), 0))
        sig, tau = at_n(ss)
        r2 = ((ss[:, None] * d - src) ** 2).sum(1)
        flu = part * solid_angle(l["z"], l["w"]) * np.exp(-np.sqrt(r2) / P.LAMP_GLOW_LENGTH) / (4 * math.pi * dd * np.sqrt(r2 + near * near))
        f = sig * np.exp(-tau) * flu / (4 * math.pi) * P.LAMP_GLOW
        num = (getattr(np, "trapezoid", None) or np.trapz)(f, ss)
        if num > 0:
            errs.append(est / num - 1)
    errs = np.array(errs)
    check("the glow's 4-point rule: no bias, most within a few percent",
          len(errs) >= 100 and abs(errs.mean()) < 0.02 and np.percentile(np.abs(errs), 90) < 0.08 and np.abs(errs).max() < 0.6,
          f"mean {errs.mean():+.3f}, 90 % within {np.percentile(np.abs(errs), 90):.3f}, worst {np.abs(errs).max():.3f}")


def check_addon() -> None:
    cpp = (ROOT / "addon" / "src" / "atmosphere_mod.cpp").read_text(encoding="utf-8")
    m = re.search(r"kLampRegion = (0x[0-9A-Fa-f]+), kLampBytes = (\d+) \+ (\d+) \* (\d+);", cpp)
    check("the add-on's lamps' region", bool(m) and int(m[1], 16) == P.LAMP_REGION and int(m[2]) == P.LAMP_HEADER
          and int(m[3]) == P.LAMP_MAX and int(m[4]) == P.LAMP_RECORD
          and int(m[2]) + int(m[3]) * int(m[4]) == P.LAMP_BYTES)
    m = re.search(r"kLampRawRegion = (0x[0-9A-Fa-f]+), kLampRawBytes = (\d+) \+ (\d+) \* (\d+);", cpp)
    check("the add-on's candidates' region", bool(m) and int(m[1], 16) == P.LAMP_RAW_REGION
          and int(m[2]) == P.LAMP_RAW_HEADER and int(m[3]) == P.LIGHT_MAX + 1 and int(m[4]) == P.LAMP_RAW_RECORD
          and int(m[2]) + int(m[3]) * int(m[4]) == P.LAMP_RAW_BYTES)
    m = re.search(r"kLampTexRegion = (0x[0-9A-Fa-f]+), kLampTexBytes = 8 \* (\d+) \* (\d+) \* (\d+);", cpp)
    check("the add-on's texture region", bool(m) and int(m[1], 16) == P.LAMP_TEX_REGION
          and int(m[2]) == int(m[3]) == int(m[4]) == P.LAMP_TEX_N)
    m = re.search(r"kFogProfileRegion = (0x[0-9A-Fa-f]+), kFogProfileBytes = (\d+) \* (\d+) \* (\d+);", cpp)
    check("the add-on's fog profile", bool(m) and int(m[1], 16) == P.FOG_PROFILE_REGION
          and (int(m[2]), int(m[3])) == P.FOG_PROFILE_N and int(m[4]) == P.FOG_PROFILE_CELL)
    m = re.search(r"kLampsOnBit = 1u << (\d+);", cpp)
    check("the add-on's compute bit", bool(m) and 1 << int(m[1]) == P.LAMPS_ON_BIT)
    m = re.search(r"kOwnLightsBit = 1u << (\d+);", cpp)
    check("the add-on's graphics bit", bool(m) and 1 << int(m[1]) == P.OWN_LIGHTS_BIT)
    m = re.search(r"kLampShadowRegion = (0x[0-9A-Fa-f]+), kLampShadowBytes = (\d+) \+ (\d+) \* (\d+) \* "
                  r"(\d+) \* 4;", cpp)
    check("the add-on's shadow maps' region", bool(m) and int(m[1], 16) == P.LAMP_SHADOW_REGION
          and int(m[2]) == P.LAMP_SHADOW_MAPS - P.LAMP_SHADOW_REGION and int(m[3]) == P.LAMP_MAX
          and int(m[4]) == int(m[5]) == P.LAMP_SHADOW_N)
    check("the add-on's tracer groups", f"kLampShadowGroups = {P.LAMP_MAX};" in cpp)
    m = re.search(r"kLampFrameRegion = kLampRegion \+ kLampBytes, kLampFrameBytes = (\d+) \* (\d+);", cpp)
    check("the add-on's maps' frames (the captures)", bool(m) and int(m[1]) == P.LAMP_MAX and int(m[2]) == P.LAMP_FRAME_BYTES
          and P.LAMP_FRAME_REGION == P.LAMP_REGION + P.LAMP_BYTES and '(id + "_lamp_frames.f32")' in cpp
          and "kLampFrameRegion + kLampFrameBytes <= kLampShadowRegion" in cpp)
    m = re.search(r"kLampStampBit = (0x[0-9A-Fa-f]+);", cpp)
    check("the add-on's stamp bit of the lamps' table", bool(m) and int(m[1], 16) == P.LAMP_STAMP_BIT
          and "(h[0] & kLampStampBit) ? h[1] : 0" in cpp)
    check("no camera-inside rule left", "kCameraInsideBit" not in cpp and "g_camera_inside" not in cpp)
    # the settings: each read at start and on reload, written into its CloudParams float, a change rewrites the slot
    for what, const, want, letter, value in (("beam narrowing", "kLampBeamFloat", P.LAMP_BEAM_FLOAT, 41, "beam_n"),
                                             ("glow strength", "kLampGlowFloat", P.LAMP_GLOW_FLOAT, 42, "glow"),
                                             ("texture strength", "kLampTexFloat", P.LAMP_TEX_FLOAT, 44, "tex")):
        m = re.search(rf"{const} = (\d+);", cpp)
        check(f"the add-on's {what} float", bool(m) and int(m[1]) == want
              and f"std::memcpy(slot.data() + 4 * {const}, &{value}, sizeof({value}));" in cpp
              and cpp.count(f"load_tunable('C', {letter},") == 2, f"{m[1] if m else None} vs {want}")
    check("the add-on squares the narrowing", "const float beam_n = beam * beam;" in cpp)
    check("a changed setting rewrites the cloud settings", "beam == g_cloud_settings_beam && glow == g_cloud_settings_glow && "
          "tex == g_cloud_settings_tex" in cpp and "g_cloud_settings_tex = tex;" in cpp)
    check("the add-on's switch, C39 (on by default), with Mod Clouds",
          cpp.count("g_own_lights.store(own_lights_bits(load_tunable('C', kOwnLightsKey, 1.0f), load_tunable('C', 0, "
                    "1.0f))") == 2 and "kOwnLightsKey = 39;" in cpp)
    # the sim's beams: the patched shaders', every draw skipped only for a beam pipeline without one
    m = re.search(r"kBeamEntries\[\] = \{([^}]+)\};", cpp)
    check("the add-on's beam shaders", bool(m) and tuple(re.findall(r'"(\w+)"', m[1])) == P.BEAM_ENTRIES)
    check("a beam without its patched shader is skipped, one with it draws",
          "state->beam = beam && replacement.handle == 0;" in cpp and "kBeamEntry " not in cpp)
    check("the captures: the candidates and the lamps", "_lamps_raw.f32" in cpp and "kLampRawBytes);" in cpp
          and '(id + "_lamps.f32")' in cpp)
    manifest = json.loads((ROOT / "shaders" / "manifest.json").read_text(encoding="utf-8"))
    kinds = {(x["entry"], x.get("kind")) for x in manifest["patches"]}
    check("the manifest: the beams' patches", all((e, "beam_own") in kinds for e in P.BEAM_ENTRIES))


def check_shadow_maps(rng) -> None:
    """The tracer (shaders/src/lamp_shadows.hlsl) against patch_dxil's constants, and the maps' model: the radius of
    a cone's map, a lookup continuous everywhere (past the rim too), the right distances in a turned frame, a soft
    penumbra (no texel steps), mixed distances about a direction, a point light's escape probes."""
    hlsl = (ROOT / "shaders" / "src" / "lamp_shadows.hlsl").read_text(encoding="utf-8")
    # (the tracer's constants against patch_dxil's, and the tracer itself on the GPU: tools/test_lamp_tracer.py)
    defs = dict(re.findall(r"^#define (\w+) (\S+)", hlsl, re.M))
    check("the tracer's ray mask", float(defs.get("RAY_INSTANCE_MASK", -1)) == P.RAY_INSTANCE_MASK)
    check("the tracer's maps' offset", f"#define SHADOW_MAPS (SHADOW_REGION + {P.LAMP_SHADOW_MAPS - P.LAMP_SHADOW_REGION})"
          in hlsl)
    check("the tracer's map size", "#define SHADOW_MAP_BYTES (SHADOW_N * SHADOW_N * 4)" in hlsl
          and P.LAMP_SHADOW_MAP_BYTES == P.LAMP_SHADOW_N ** 2 * 4 and P.LAMP_SHADOW_CODES < 1 << 12)
    check("the tracer's group size", "[numthreads(SHADOW_THREADS, 1, 1)]" in hlsl
          and P.LAMP_TEX_N ** 3 <= P.LAMP_MAX * P.LAMP_SHADOW_THREADS * 2)
    # the zoom: a 14 deg landing light's map to its edge (under 0.5 deg a texel at the middle), a broad one's to 1.25
    # times its 5 % point, a point light's, a disk's and a cone's to 90 deg or more the sphere
    z14 = 1.0 / (math.cos(math.radians(4)) - math.cos(math.radians(14)))
    w14 = -z14 * math.cos(math.radians(14))
    deg = lambda s_: math.degrees(math.atan2(s_, 1.0 - s_)) if s_ < 1.0 else 180.0  # noqa: E731  (its edge's angle)
    r14 = M.map_zoom(z14, w14, False)
    zb = 0.794 / (math.cos(math.radians(33)) - math.cos(math.radians(75)))
    rb = M.map_zoom(zb, -zb * math.cos(math.radians(75)), False)
    check(f"the maps' zoom (a 14 deg cone to {deg(r14):.1f} deg, {math.degrees(2 * r14 / P.LAMP_SHADOW_N):.2f} deg a "
          f"texel; the Fenix's broad one to {deg(rb):.0f} deg)",
          13.0 < deg(r14) < 15.0 and math.degrees(2 * r14 / P.LAMP_SHADOW_N) < 0.5 and 65 < deg(rb) < 80
          and M.map_zoom(0.0, 1.0, False) == 1.0 and M.map_zoom(z14, w14, True) == 1.0
          and M.map_zoom(1.0, 0.15, False) == 1.0 and M.map_zoom(1.0, 0.0, False) < 1.0
          and deg(M.map_zoom(200.0, -199.9, False)) >= math.degrees(P.LAMP_SHADOW_MIN_RAD) - 1e-3)
    q = np.zeros(3)
    # continuity: the lamp inside a big sphere, off centre (its far side 26-34 m out), looked up in the middle of the
    # soft edge at directions 2e-4 apart all over the map and past its rim (a cone's map and the sphere's)
    cen, rad = np.array([3.0, -2.0, 1.0]), 30.0
    for zoom in (r14, 1.0):
        fr = M.map_frame(M.make_frame(), np.array([0.3, -0.2, -1.0]), True, zoom)
        mp = shadow_map(q, [(cen, rad)], fr)
        dirs = rng.normal(0, 1, (600, 3))
        dirs /= np.linalg.norm(dirs, axis=1, keepdims=True)
        step = np.cross(dirs, rng.normal(0, 1, (600, 3)))
        step = 2e-4 * step / np.linalg.norm(step, axis=1, keepdims=True)
        oc = q - cen
        bb = dirs @ oc
        t_far = -bb + np.sqrt(bb * bb - (oc @ oc - rad * rad))
        v0 = lamp_reach(mp, dirs - step, t_far * 1.01, fr)
        v1 = lamp_reach(mp, dirs + step, t_far * 1.01, fr)
        check(f"the maps' lookup continuous everywhere ({'the sphere, across its folds' if zoom >= 1 else 'a cone, past its edge too'})",
              float(np.abs(v1 - v0).max()) < 0.02, f"a jump of {float(np.abs(v1 - v0).max()):.3f}")
    # a ball 5 m out on the beam (9.6 deg across), the map in a turned frame: lit before, dark past, lit beside it (the
    # penumbra reaches about 3 deg past the edge)
    for _ in range(6):
        axis = rng.normal(0, 1, 3)
        axis /= np.linalg.norm(axis)
        part = M.make_frame(*np.linalg.qr(rng.normal(0, 1, (3, 3)))[0][:, :2].T)
        fr = M.map_frame(part, -axis, True, r14)
        mp = M.shadow_map(q, M.spheres_surface([(axis * 6.0, 1.0)]), fr)
        lit, dark = lamp_reach(mp, axis[None, :], [4.0], fr)[0], lamp_reach(mp, axis[None, :], [6.0], fr)[0]
        side = np.cross(axis, rng.normal(0, 1, 3))
        side /= np.linalg.norm(side)
        beside = axis * math.cos(math.radians(14)) + side * math.sin(math.radians(14))
        clear = lamp_reach(mp, beside[None, :], [6.0], fr)[0]
        check("a ball 5 m out, the map on the beam in a turned frame: lit before, dark past, lit beside it",
              abs(np.linalg.det(fr["m"]) - 1) < 1e-6 and np.abs(fr["c2"] - axis).max() < 1e-6 and lit > 0.99
              and dark < 0.01 and clear > 0.98, f"{lit:.3f}, {dark:.3f}, {clear:.3f}")
    # a wall 5 m out along each axis, the sphere's map: lit before, dark past
    for axis in np.eye(3).tolist() + (-np.eye(3)).tolist():
        axis = np.asarray(axis)
        mp = shadow_map(q, [(axis * 1005.0, 1000.0)])
        look = axis + 0.02 * np.roll(axis, 1)  # (a little off the axis: straight behind the map's own lands on its middle)
        lit = lamp_reach(mp, look[None, :], [4.0])[0]
        dark = lamp_reach(mp, look[None, :], [6.0])[0]
        check(f"a wall 5 m out along {axis.astype(int).tolist()}: lit before, dark past", lit > 0.99 and dark < 0.01,
              f"{lit:.3f}, {dark:.3f}")
    # the penumbra: a wall 3 m out covering half the beam (its edge through the axis), looked up across the edge at
    # 20 m: from lit to dark over a few texels, smoothly (no steps: the old maps' edge took one texel, bilinear
    # between yes and no)
    def quad(x0, x1, y0, y1, z):
        return [[(x0, y0, z), (x1, y0, z), (x1, y1, z)], [(x0, y0, z), (x1, y1, z), (x0, y1, z)]]
    fr = M.map_frame(M.make_frame(), np.array([0.0, 0.0, -1.0]), True, r14)
    mp = M.shadow_map(q, M.triangles_surface(quad(0.0, 100.0, -100.0, 100.0, 3.0)), fr)  # (x > 0 blocked, at z = 3 m)
    texel = 2 * r14 / P.LAMP_SHADOW_N  # (at the middle)
    ang = np.linspace(-7, 7, 1401) * texel
    dirs = np.stack([np.sin(ang), np.zeros_like(ang), np.cos(ang)], 1)
    v = lamp_reach(mp, dirs, np.full(len(ang), 20.0), fr)
    i10, i90 = np.argmax(v < 0.9), np.argmax(v < 0.1)
    width = (ang[i90] - ang[i10]) / texel
    slope = np.abs(np.diff(v)).max() / (ang[1] - ang[0]) * texel
    check(f"the penumbra: lit to dark over {width:.2f} texels ({math.degrees(width * texel):.2f} deg), monotone, at "
          f"most {slope:.2f} a texel", 1.5 < width < 5.0 and bool(np.all(np.diff(v) <= 1e-9)) and slope < 0.8
          and v[0] > 0.999 and v[-1] < 0.001)
    # mixed distances about a direction: a wall at 2 m over half of it, the rest blocked at 60 m: at 1 m lit, at 30 m
    # shadowed in proportion to the log distance between them (80 %; 50 % in truth), past 60 m dark
    mp = M.shadow_map(q, M.triangles_surface(quad(0.0, 100.0, -100.0, 100.0, 2.0) + quad(-1e3, 1e3, -1e3, 1e3, 60.0)), fr)
    near, mid, far = (float(lamp_reach(mp, np.array([[0.0, 0.0, 1.0]]), [r_], fr)[0]) for r_ in (1.0, 30.0, 70.0))
    want = 1 - math.log(15.0) / math.log(30.0)
    check(f"mixed distances about a direction: lit {near:.2f} at 1 m, {mid:.2f} at 30 m ({want:.2f} wanted), {far:.2f} at "
          "70 m", near > 0.99 and abs(mid - want) < 0.05 and far < 0.01)
    # a point light's escape probes: free, enclosed, beside a wall
    fr = M.make_frame()
    free = M.escape_probes(q, M.spheres_surface([]), fr)
    shut = M.escape_probes(q, M.spheres_surface([(np.zeros(3), 2.0)]), fr)
    half = M.escape_probes(q, M.spheres_surface([(np.array([0.0, -1000.5, 0.0]), 1000.0)]), fr)
    check(f"a point light's escape probes: free {free}, enclosed {shut}, beside a wall {half}", free == (1.0, 0.0)
          and shut[0] == 0.0 and abs(shut[1] - 2.0) < 1e-6 and abs(half[0] - 9 / 14) < 1e-9 and 0.5 < half[1] < 1.0)


def check_sets(variants: list) -> None:
    """The cloud renderer's sets (patch_dxil.CLOUD_SETS) as the manifest builds them, and the lights' code only in the
    two with the lights: the fog profile (apply_cloud_fog_profile, %mod.fp.) cost the cloud pass 2.5-3 % with the
    lights off (4 Dec), so the plain and sides sets must not have it, nor the tilt patch (%mod.tv., %mod.pl.)."""
    manifest = json.loads((ROOT / "shaders" / "manifest.json").read_text())
    entries = [t for t in manifest["patches"] if t["entry"] == "ch_volumetric_clouds_render"]
    sets = {}
    for t in entries:
        args = t.get("args", {})
        sets[t.get("out", "")] = tuple(sorted(set(P.LEAN_LEAVE_OUT if args.get("lean") else ())
                                              | set(args.get("leave_out", ()))))
    want = {k: tuple(sorted(v)) for k, v in P.CLOUD_SETS.items()}
    check(f"the manifest's cloud sets are patch_dxil.CLOUD_SETS ({len(entries)} entries)", sets == want,
          f"{sets} against {want}")
    def features(patched: str) -> tuple[bool, bool]:
        return "%mod.fp." in patched, "%mod.tv." in patched or "%mod.pl." in patched

    for f in variants:
        text = f.read_text(encoding="utf-8", errors="replace")
        # (what the variant takes at all: the full set's; some have no short march for the tilt patch)
        can_profile, can_tilt = features(P.patch_clouds(text, leave_out=P.CLOUD_SETS["full"])[0])
        check(f"{f.name.split('.')[0]} full set: the fog profile in it", can_profile)
        for name, leave_out in P.CLOUD_SETS.items():
            profile, tilt = features(P.patch_clouds(text, leave_out=leave_out)[0])
            check(f"{f.name.split('.')[0]} set {name or 'plain'}: the fog profile {'in' if profile else 'out'}, "
                  f"the tilt patch {'in' if tilt else 'out'}",
                  profile == (can_profile and "lights" not in leave_out) and tilt == (can_tilt and "tilt" not in leave_out))


def main() -> int:
    rng = np.random.default_rng(24)
    check_fill_limit()
    check_profile_scheme(np.random.default_rng(1202))  # (its own generator: rng's stream stays as it was)
    copies = sorted((DISASM / "cs_ApplyLights").glob("0x*.asm"))
    for f in copies:
        check_copy(f.name.split(".")[0], f.read_text(encoding="utf-8", errors="replace"), rng)
    clouds = sorted((DISASM / "ch_volumetric_clouds_render").glob("0x*.asm"))
    sample = clouds[::14]
    for k, f in enumerate(sample):
        check_profile(f.name.split(".")[0], f.read_text(encoding="utf-8", errors="replace"), k % 2 == 0, rng)
    check_sets(sample[:2])
    merges = sorted((DISASM / "ph_volumetric_clouds_merge").glob("0x*.asm"))
    for f in merges:
        check_merge(f.name.split(".")[0], f.read_text(encoding="utf-8", errors="replace"), rng)
    beams = check_beams(rng)
    check("the sim's beam shaders: 48 variants", beams == 48, str(beams))
    check_estimator()
    check_glow_estimator()
    check_shadow_maps(rng)
    check_addon()
    for line in FAILURES[:30]:
        print("FAIL", line)
    print(f"{len(copies)} light passes, {len(sample)} of {len(clouds)} cloud variants, {len(merges)} merges, "
          f"{beams} beam shaders: "
          f"{'all pass' if not FAILURES else f'{len(FAILURES)} failures'}")
    return 1 if FAILURES or not (copies and clouds and merges) else 0


if __name__ == "__main__":
    sys.exit(main())
