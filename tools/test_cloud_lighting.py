"""Check the cloud lighting patches (C0-C19, C28-C31).

    python tools/test_cloud_lighting.py                 # every ch_volumetric_clouds_render variant
    python tools/test_cloud_lighting.py 0xda73240c ...  # some variants

Evaluates the patched IR (patch_clouds, as built) with the float32
interpreter and compares, for several settings:
  - forward lobe (apply_cloud_phase), every sun and moon phase blend, over
    all scattering angles:
    our lobe HG(C1) takes weight w = C0 C2 (0 to 0.5) from the stock forward lobe;
  - multiple scattering (apply_cloud_ms) and the build-up of bounced light
    (apply_cloud_shape), the sun phase per channel:
    ((P' + rain - P_ms) s^2 (1 - C0 C3) + P_ms) (1 - C0 C6 v exp(-depth / C7))
    + glory_c s^2 (1 - C0 C3), all times the aircraft's shadow factor,
    P_ms = HG(C0 C4), v = ((1 - cos) / 2)^2,
    glory_c = 0.1 C0 C9 (1 + D (1 - e^(-m z^2)) sin(2z + phase)) / (pi z / 2 + e^(-k z)),
    D = exp(-2 (spread z)^2), z = 2 pi r / lambda_c * sqrt(2 (1 + cos)), r = C10, spread = C11;
  - the aircraft's shadow factor (C12-C15) on a grid of view directions
    around the antisolar point, against a numpy model of the silhouette;
  - the soft transmittance at every site, with C5 setting its floor (stock
    when off);
  - every boundary ramp r, sharpened about one half: sat((r - 0.5) (1 + C0 C8) + 0.5), the view
    march's no steeper than max(160, step) / step;
  - the view march's cloud extinction (apply_cloud_optical), ramp * sigma' with
    sigma' = lerp(S T K (sigma / 0.01)^C17, C19 sigma, sat((h - C18 + 3 km) / 3 km)) (S: C16's slot, the
    density setting, at least 1: below, the outer shell of RIM_SHELL_MAX (1 - S) depth units at the sim's sigma, then
    up to sigma' over C45 (solid edges); T: the temperature factor in C33's slot; K: P.CLOUD_DENSITY_K), at most OPTICAL_STEP_TAU
    per step; one density at every distance, ramp (sigma + i l m (sigma' - sigma)), i = sat((t - 3) / 3) (the
    cockpit the sim's own), l the floor's (above the reported cloud base only, at every distance), m the
    structure (C34), t the sample's distance; the view ramp softened near the camera only with the density off;
  - the surface detail (apply_cloud_detail): every march's 1 km octave
    scaled by a = 1 - C28 (1 - smoothstep(D / C29)), D the height above the
    cloud base; and in the view march a finer octave + C30 a (n3 - 0.75), n3
    at a C31 m period.
Every setting that is off must be bit-identical to the stock IR.
"""

import csv
import math
import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
from test_medium_patch import Evaluator as _Evaluator, F  # noqa: E402

# The Light cbuffer (176 bytes) by day, the sun overhead: what the night switch of moonlit clouds (apply_cloud_moon)
# reads, so that every check here runs by day, where the sun's path is stock; the checks seed the Light values they
# use. Moonlit clouds themselves: test_cloud_moon.py.
DAY_LIGHT = np.zeros((11, 4))
DAY_LIGHT[0, 1] = 1.0


# The march's turn (the fog field's probes, apply_fog_field: the loop's first turns, counted below 0 in the near
# steps' carried extinction): every check here runs a real turn unless it seeds that value itself.
REAL_TURN = F(0.0)


class Evaluator(_Evaluator):
    def __init__(self, text, cbuffers, seeds, **kw):
        super().__init__(text, {176: DAY_LIGHT, **cbuffers}, {"%mod.ns.sp": REAL_TURN, **seeds}, **kw)

# C0..C15: all off, each part alone, the user's settings plus steps 2-5, clamps, negatives
SETS = [
    (0.0, 1.0, 0.5, 0.4, 0.4, 0.1, 0.5, 150, 1.0, 2.0, 6.0, 0.08, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.3, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 1.0, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.4, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.4, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.5, 150, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 1.0, 0.5, 0.4, 0.4, 0.06, 0.6, 200, 2.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (0.5, 0.8, 0.2, 0.3, 0.6, 0.05, 0.3, 80, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 1.5, 0.8, 2.0, 1.5, 5.0, 3.0, 0.5, 20.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, -0.2, -1.0, -0.5, -0.5, -1.0, -1.0, -10.0, -1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 1.0, 0.5, 0.4, 0.4, 0.06, 0.5, 150, 1.0, 2.0, 6.0, 0.08, 0.0, 0.0, 0.0, 0.0),
    (0.5, 0.9, 0.0, 0.3, 0.0, 0.0, 0.0, 0.0, 0.0, 1.5, 15.0, 0.3, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0, 100.0, 2.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, -1.0, -5.0, -1.0, 0.0, 0.0, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.8, 0.5, 0.2, 35.0),
    (1.0, 1.0, 0.5, 0.4, 0.4, 0.06, 0.5, 150, 1.0, 1.5, 0.0, 0.0, 1.0, -2.0, -0.4, 11.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.8, 0.5, 0.2, 0.0),
    (0.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.8, 0.5, 0.2, 35.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0, 7.0, 3.5, 60.0),
    # C16-C19: the density (the setting, profile exponent, ice altitude, ice factor; the temperature factor in C33's
    # slot, 1 here)
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0, 0.33, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 8000.0, 2.5),
    (1.0, 1.0, 0.5, 0.4, 0.4, 0.06, 0.5, 150, 1.0, 1.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 0.5, 3000.0, 0.5),
    (0.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 3.0, 0.33, 0.0, 0.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 50.0, 0.05, -5.0, -1.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.5, 3.0, 12000.0, 30.0),
    (1.0, 0.9, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, -1.0, 0.33, 0.0, 2.0),
    # C28-C31: surface detail (base smoothing, its depth, finer octave, its period); C20-C27 are the anchor's
    (1.0, 0.9) + (0.0,) * 26 + (1.0, 0.0, 0.0, 0.0),
    (1.0, 0.9) + (0.0,) * 26 + (0.5, 500.0, 0.02, 200.0),
    (1.0, 0.9) + (0.0,) * 26 + (0.0, 0.0, 0.03, 0.0),
    (0.0, 0.9) + (0.0,) * 26 + (1.0, 0.0, 0.03, 0.0),
    (1.0, 0.9) + (0.0,) * 26 + (2.0, -5.0, 0.5, 5000.0),
    (0.6, 1.0, 0.5, 0.4, 0.4, 0.06, 0.5, 150, 1.0, 1.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 0.5, 0.0, 2.0)
    + (0.0,) * 8 + (1.0, 300.0, 0.02, 350.0),
]


# C45: solid edges (SOLID_EDGE_FLOAT), over the first sets with optical thickness: a width longer than most steps,
# one shorter (the step's then), and off (0, below 0)
SOLID_EDGES = (150.0, 40.0, 0.0, -10.0)


def near_set(c0=1.0, c16=1.0, c17=0.33, c18=0.0, c19=0.0, c33=0.0, c34=0.0):
    c = [0.0] * 35
    c[0], c[1], c[16], c[17], c[18], c[19], c[33], c[34] = c0, 0.9, c16, c17, c18, c19, c33, c34
    return tuple(c)


# the density near the camera (C16's slot the setting, C33's the temperature factor): real clouds, denser, thinner
# on a cold day with ice, C0 = 0.5 on a warm day, the factor's clamps, the setting's, off, C0 = 0;
# C34: its structure, alone, denser and warmer, MSFS's profile with the clamp, below 0, the density off, C0 = 0
NEAR_SETS = [near_set(), near_set(c16=2.0), near_set(c16=0.5, c18=3000.0, c19=1.5, c33=0.7),
             near_set(c0=0.5, c33=1.3), near_set(c33=0.1), near_set(c33=5.0), near_set(c16=-1.0),
             near_set(c0=0.0, c16=2.0),
             near_set(c34=0.5), near_set(c16=2.0, c33=1.2, c34=1.0), near_set(c17=0.0, c34=3.0),
             near_set(c34=-1.0), near_set(c16=0.0, c34=1.0), near_set(c0=0.0, c34=1.0), near_set(c16=5.0)]
# ... with the reported cloud base (FOG_FLOOR) too: the plain density, and denser with structure
FLOOR_SETS = (0, 9)
FLOOR_M = 2000.0
LAYER_FLOOR_M = 3000.0  # (the generator's, with layer weather)
FLOOR_FADE_M = 150.0    # (the add-on's fade)
GROUND_FLOOR_M = 3400.0  # (the ground's floor, above the layers')


def type_set(c0=1.0, c8=2.0, c16=2.0, c17=0.33, c18=0.0, strength=1.0, thick=(0.6, 0.5, 0.4, 0.3)):
    c = [0.0] * 32
    c[0], c[1], c[8], c[16], c[17], c[18], c[19] = c0, 0.9, c8, c16, c17, c18, 1.5
    c[23], c[24:28] = strength, list(thick)
    return tuple(c)


# C23: cloud types (strength), with the grid; C24-C27 (until 12 Dec the types' thicknesses) are left unread
TYPE_SETS = [type_set(), type_set(strength=0.5), type_set(c8=0.0), type_set(c16=0.0), type_set(c0=0.5),
             type_set(thick=(1.5, -1.0, 0.0, 1.0)), type_set(c17=0.0, c8=8.0), type_set(c18=3000.0, strength=2.0)]
TYPE_OFFSET = 64.0 / 512  # the header's 64 / N


def fine_sampler(u, v, w=None):
    """A smooth mock of the detail noise for the finer octave's lookup."""
    u, v = np.asarray(u, np.float64), np.asarray(v, np.float64)
    w = np.zeros_like(u) if w is None else np.asarray(w, np.float64)
    n = 0.5 + 0.45 * np.sin(7.3 * u + 3.1 * v + 5.7 * w)
    return np.stack([n, np.zeros_like(n), np.zeros_like(n), np.zeros_like(n)], -1).astype(F)
N = 20001


def hg(g, c):
    return (1 - g * g) / (4 * math.pi * (1 + g * g - 2 * g * c) ** 1.5)


def clamp(x, lo, hi):
    return min(max(x, lo), hi)


def density_k(c):
    """The liquid density at a cumulus core's sigma (1/m): C16's slot (the setting, at least 1: below it sets the
    shell) times the temperature factor (C33's slot, 1 if <= 0) times P.CLOUD_DENSITY_K."""
    temp = clamp(c[33], *P.DENSITY_TEMP_RANGE) if len(c) > 33 and c[33] > 0 else 1.0
    return max(clamp(c[16], 0.0, P.DENSITY_MAX), 1.0) * temp * P.CLOUD_DENSITY_K


def shell_of(c):
    """The outer shell at the sim's density (depth units): RIM_SHELL_MAX (1 - S), S the setting (C16's slot), 0 from 1."""
    return P.RIM_SHELL_MAX * max(1.0 - clamp(c[16], 0.0, P.DENSITY_MAX), 0.0)


def edge_weight(c, edge, depth, step):
    """float64, the solid edges' weight: smoothstep of (depth - the shell) / max(C45, step), where C45 > 0 or there's
    a shell; else 1."""
    shell = shell_of(c)
    width = edge if edge is not None and edge > 0 else 0.0
    if width <= 0 and shell <= 0:
        return np.ones(len(depth))
    x = np.clip((np.asarray(depth, np.float64) - shell) / np.maximum(width, np.asarray(step, np.float64)), 0, 1)
    return x * x * (3 - 2 * x)


def density_mix(ramp, s64, base, t, fl=1.0, m=1.0):
    """float64, the view march's extinction (one density at every distance), and its scale (for the error's
    floor: the terms' float32 rounding): ramp (sigma + i fl m (base - sigma)), base the density as used (capped,
    its edges), i = sat((t - 3) / 3) (the cockpit keeps the sim's own), fl the floor's, m the structure's."""
    ramp = np.asarray(ramp, np.float64)
    t = np.asarray(t, np.float64)
    inner = np.clip((t - P.NEAR_FOG_INNER_M) / P.NEAR_FOG_INNER_M, 0, 1)
    extra = inner * fl * m * (base - s64)
    return ramp * (s64 + extra), np.abs(ramp) * (np.abs(s64) + np.abs(extra))


def near_edge_weight(c, dist):
    """The view ramp's softening weight near the camera (P.NEAR_EDGE_M): C0 times 1 - smoothstep of the distance,
    with the clouds' density off only (C16's slot <= 0; with it on a cloud's edges are the same near and far)."""
    c0 = clamp(c[0], 0.0, 1.0)
    a, b = P.NEAR_EDGE_M
    x = np.clip((np.asarray(dist, np.float64) - a) / (b - a), 0, 1)
    return c0 * (1 - x * x * (3 - 2 * x)) * (0.0 if c[16] > 0 else 1.0)


def near_edge_ramp(x, q, sharp, w):
    """float64, the view march's ramp with the near weight w: MSFS's ramp of x / (1 + (NEAR_EDGE_SOFT - 1) w),
    sharpened by min(1 + sharp, q) faded to 1 by w."""
    slope = np.minimum(1 + np.asarray(sharp, np.float64), q)
    r2 = np.clip(1.5 - np.exp2(x / (1 + (P.NEAR_EDGE_SOFT - 1) * w) * P.literal_value(P.EDGE_SLOPE)), 0, 1)
    k2 = slope + (1 - slope) * w
    return np.clip((r2 - 0.5) * k2 + 0.5, 0, 1)


def compare(got, ref, tol99, tolmax, what, failures):
    err = np.nan_to_num(np.abs(got - ref) / np.maximum(np.abs(ref), 1e-12), nan=np.inf)
    e99, emax = float(np.percentile(err, 99.9)), float(err.max())
    if e99 > tol99 or emax > tolmax:
        failures.append(f"{what}: rel. error p99.9 {e99:.1e}, max {emax:.1e}")
    return e99


def light_reg(ir, v):
    """True if v is a component of Light c0 (the sun direction)."""
    if v in ir.extracts and ir.extracts[v][0] in ir.loads:
        handle, reg = ir.loads[ir.extracts[v][0]]
        return ir.cbs.get(handle, ("", 0))[1] == 176 and reg == 0
    return False


def shadow_off(c):
    return clamp(c[0], 0, 1) * clamp(c[12], 0, 1) <= 0 or c[15] <= 0


def shadow_ref(view, sun, dist, c, s=None):
    """Independent numpy model of the aircraft's shadow factor (C12-C15);
    s: the sample's saturated sun visibility (1 if None)."""
    if shadow_off(c):
        return np.ones(len(dist))
    strength = clamp(c[0], 0, 1) * clamp(c[12], 0, 1)
    span = max(c[15], 0.0)
    up = np.array([0.0, 1.0, 0.0])
    sh = np.array([sun[0], 0.0, sun[2]]) / math.hypot(sun[0], sun[2])
    fwd = sh * math.cos(c[13]) + np.cross(sh, up) * math.sin(c[13])  # clockwise from above
    right = np.cross(fwd, up) * math.cos(c[14]) - up * math.sin(c[14])
    e1 = fwd - fwd.dot(sun) * sun
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(sun, e1)
    cosv = view @ sun
    off = view - cosv[:, None] * sun
    q = dist[:, None] * np.stack([off @ e1, off @ e2], axis=1)
    behind = -dist * cosv
    smear = (P.CLOUD_STEP_MIN_M + P.CLOUD_STEP_PER_M * dist) * np.sqrt(np.maximum(1 - cosv * cosv, 0))
    pw = np.maximum(np.maximum(behind * P.SUN_DIAMETER_TAN, smear), 0.05)
    occ = np.zeros(len(dist))
    for (a0, b0), (a1, b1), r in P.shadow_capsules(span):
        A = np.array([(a0 * fwd + b0 * right) @ e1, (a0 * fwd + b0 * right) @ e2])
        B = np.array([(a1 * fwd + b1 * right) @ e1, (a1 * fwd + b1 * right) @ e2])
        D = B - A
        h = np.clip(((q - A) @ D) / max(D @ D, 1e-6), 0, 1)
        d = np.linalg.norm(q - A - h[:, None] * D, axis=1)
        occ = np.maximum(occ, np.clip((r - d) / pw + 0.5, 0, 1) * np.clip(2.5 * r / pw, 0, 1))
    occ = np.where(behind > 0, occ, 0.0)
    if s is not None:
        occ = occ * np.asarray(s, dtype=np.float64) ** 2
    return 1 - strength * occ


def check_shadow(patched, dir_names, light_names, t_name, s_name, failures):
    """The shadow factor on a grid of view directions within 4 deg of the
    antisolar point, at several distances, against shadow_ref."""
    n = 161
    sun = np.array([math.cos(math.radians(32)) * math.sin(math.radians(-70)), math.sin(math.radians(32)),
                    math.cos(math.radians(32)) * math.cos(math.radians(-70))])
    a1 = np.cross(sun, [0.0, 1.0, 0.0])
    a1 /= np.linalg.norm(a1)
    a2 = np.cross(sun, a1)
    u, v = np.meshgrid(np.linspace(-0.07, 0.07, n), np.linspace(-0.07, 0.07, n))
    view = -sun + u.ravel()[:, None] * a1 + v.ravel()[:, None] * a2
    view /= np.linalg.norm(view, axis=1, keepdims=True)
    worst = 0.0
    for c in [(1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1.0, 0.7, 0.25, 35.0),
              (1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.6, -2.5, -0.5, 11.0)]:
        cloud = P.cloud_cbuffer(c)
        for dist in (150.0, 700.0, 2500.0):
            sv = np.linspace(0.3, 1.0, len(view)).astype(F)  # the direct-sunlight weight, and 1
            sv[: len(view) // 2] = 1.0
            seeds = {t_name: np.full(len(view), dist, dtype=F), s_name: sv}
            for k3 in range(3):
                seeds[dir_names[k3]] = view[:, k3].astype(F)
                seeds[light_names[k3]] = np.full(len(view), sun[k3], dtype=F)
            seeds[LV] = np.ones(len(view), F)
            got = Evaluator(patched, {"b1 space50": cloud, "b0 space50": np.zeros((4, 4))}, seeds)
            value = got("%mod.sh.f").astype(np.float64)
            ref = shadow_ref(view, sun, np.full(len(view), dist), c, sv.astype(np.float64))
            err = float(np.nan_to_num(np.abs(value - ref), nan=np.inf).max())
            worst = max(worst, err)
            shaded = float((ref < 0.99).mean())
            if err > 2e-3 or shaded <= 0:
                failures.append(f"shadow C12-C15={c[12:]} at {dist:.0f} m: abs. error max {err:.1e}, "
                                f"{shaded:.1%} of the grid shaded")
    return worst


MAP_FRAME = 0x2A51
LV = "%mod.lv.sat"  # the cloud light volume's sun visibility at the camera (light_volume_at_camera)


def window_buffer(sun, c0, flag_frame, vcam=1.0, header_frame=None):
    """A synthetic live window (P.SIL_REGION) for a sun direction: rows
    world -> level-0 cells around the camera (the window's centre), and a
    pyramid of a cross-shaped silhouette (fuselage and wings, rasterised 4 x 4
    per level-0 cell, box-filtered up, each level's outer ring 0) as the
    debug buffer's float32 words. Also returns the levels and rows."""
    e1 = np.cross(sun, [0.0, 1.0, 0.0])
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(sun, e1)
    n0 = P.SIL_N0
    sub = (np.arange(n0 * 4) + 0.5) / 4 - n0 / 2          # level-0 sub-cell centres, cells from the camera
    mu, mv = np.meshgrid(sub * c0, sub * c0)                # metres in the light plane (x = e1, y = e2)
    fuselage = (np.abs(mv - 3.0) < 2.0) & (mu > -30) & (mu < 4)
    wing = (np.abs(mu + 12) < 2.5) & (np.abs(mv - 3.0) < 16)
    fine = (fuselage | wing).astype(np.float64)
    raw = [fine.reshape(n0, 4, n0, 4).mean(axis=(1, 3))]
    for L in range(1, P.SIL_LEVELS):
        n = n0 >> L
        raw.append(raw[-1].reshape(n, 2, n, 2).mean(axis=(1, 3)))
    out = []
    for lv in raw:
        lv = lv.copy()
        lv[0, :] = lv[-1, :] = lv[:, 0] = lv[:, -1] = 0
        out.append(lv)
    words = np.zeros((P.SIL_REGION + P.SIL_OFFSETS[-1]) // 4 + 16, np.float32)
    base = P.SIL_REGION // 4
    words[base] = np.array([(flag_frame & 0xFFFF) | 0x10000], np.int32).view(np.float32)[0]
    words[base + 1:base + 4] = (c0, 1 / 2429.0, 0.79)
    words[base + 4:base + 8] = (*(e1 / c0), n0 / 2)
    words[base + 8:base + 12] = (*(e2 / c0), n0 / 2)
    hf = flag_frame if header_frame is None else header_frame
    words[base + 20] = vcam                                   # the sunlight at the camera
    words[base + 21] = np.array([(hf & 0xFFFF) | 0x10000], np.int32).view(np.float32)[0]
    for L in range(P.SIL_LEVELS):
        o = (P.SIL_REGION + P.SIL_OFFSETS[L]) // 4
        words[o:o + out[L].size] = out[L].ravel()
    return words, out, e1, e2


def map_ref(view, sun, dist, c, s, levels, e1, e2, c0):
    """numpy model of the window lookup (shadow_map_sample_lines)."""
    strength = clamp(c[0], 0, 1) * clamp(c[12], 0, 1)
    if strength <= 0:
        return np.ones(len(dist))
    n0 = P.SIL_N0
    p = dist[:, None] * view
    x = p @ (e1 / c0) + n0 / 2
    y = p @ (e2 / c0) + n0 / 2
    cosv = view @ sun
    behind = -dist * cosv
    smear = (P.CLOUD_STEP_MIN_M + P.CLOUD_STEP_PER_M * dist) * np.sqrt(np.maximum(1 - cosv * cosv, 0))
    pw = np.maximum(np.maximum(behind * P.SUN_DIAMETER_TAN, smear), 0.05)
    pwc = pw / c0
    lmax = P.SIL_LOOKUP_LEVELS
    lf = np.clip(np.log2(np.maximum(pwc, 1e-3)), 0, lmax)
    l0 = np.floor(lf)
    wl = lf - l0
    l1 = np.minimum(l0 + 1, lmax)

    def bilinear(lv):
        out = np.zeros(len(dist))
        for L in range(lmax + 1):
            sel = lv == L
            if not sel.any():
                continue
            n = n0 >> L
            xl, yl = x[sel] / 2 ** L - 0.5, y[sel] / 2 ** L - 0.5
            fx, fy = np.floor(xl), np.floor(yl)
            ax, ay = xl - fx, yl - fy

            def at(cx, cy):
                return levels[L][np.clip(cy, 0, n - 1).astype(int), np.clip(cx, 0, n - 1).astype(int)]
            top = at(fx, fy) + (at(fx + 1, fy) - at(fx, fy)) * ax
            bottom = at(fx, fy + 1) + (at(fx + 1, fy + 1) - at(fx, fy + 1)) * ax
            out[sel] = top + (bottom - top) * ay
        return out
    c0v, c1v = bilinear(l0), bilinear(l1)
    cov = c0v + (c1v - c0v) * wl
    big = np.maximum(pwc / 2 ** lmax, 1)
    occ = np.where(behind > 0, cov / big ** 2, 0.0) * s ** 2
    return 1 - strength * occ


def check_shadow_map(patched, dir_names, light_names, t_name, s_name, failures):
    """The live window (Raytraced Shadows off): the shadow factor with
    DebugCapture bit 4 and a current flag against map_ref, over a grid around
    the antisolar point, at several distances; with a stale flag the capsules
    (cockpit) or nothing (external view, C15 < 0)."""
    n = 121
    sun = np.array([math.cos(math.radians(32)) * math.sin(math.radians(-70)), math.sin(math.radians(32)),
                    math.cos(math.radians(32)) * math.cos(math.radians(-70))])
    a1 = np.cross(sun, [0.0, 1.0, 0.0])
    a1 /= np.linalg.norm(a1)
    a2 = np.cross(sun, a1)
    worst = 0.0
    c0 = 0.33
    glory_cloud = P.cloud_cbuffer((1, 0, 0, 0, 0, 0, 0, 0, 0, 1.0, 8.0, 0.2, 0.8, 0.7, 0.25, 35.0))
    gview = -sun + np.linspace(-0.1, 0.1, 64)[:, None] * a1
    gview /= np.linalg.norm(gview, axis=1, keepdims=True)
    glory_seeds = {t_name: np.full(len(gview), 400.0, dtype=F), s_name: np.ones(len(gview), F)}
    for k3 in range(3):
        glory_seeds[dir_names[k3]] = gview[:, k3].astype(F)
        glory_seeds[light_names[k3]] = np.full(len(gview), sun[k3], dtype=F)
    cases = ((MAP_FRAME, True, 1.0, MAP_FRAME, MAP_FRAME), (MAP_FRAME + 1, True, 1.0, MAP_FRAME, MAP_FRAME),
             (MAP_FRAME + 3, False, 1.0, MAP_FRAME, MAP_FRAME),
             # under a cloud: the sunlight at the camera scales the shadow (window or capsules)
             (MAP_FRAME, True, 0.4, MAP_FRAME, MAP_FRAME), (MAP_FRAME, False, 0.25, MAP_FRAME, MAP_FRAME - 9),
             # a stale header: its sunlight is ignored
             (MAP_FRAME, True, 0.4, MAP_FRAME - 9, MAP_FRAME))
    cases += ((MAP_FRAME, True, 1.0, MAP_FRAME, MAP_FRAME, 0.3), (MAP_FRAME, False, 0.5, MAP_FRAME, MAP_FRAME - 9, 0.5))
    for frame, current, vcam, hframe, fframe, *lv in cases:
        lv = lv[0] if lv else 1.0
        words, levels, e1, e2 = window_buffer(sun, c0, fframe, vcam, hframe)
        gate = (vcam if ((frame - hframe) & 0xFFFF) <= P.SIL_FRESH_FRAMES else 1.0) * lv
        mod = np.zeros((4, 4))
        mod[0, 0] = np.array([(frame & 0xFFFF) << 16 | 16 | 12], np.uint32).view(np.float32)[0]
        for c15 in (35.0, -35.0):
            c = (1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.8, 0.7, 0.25, c15)
            cloud = P.cloud_cbuffer(c)
            for dist, extent in ((60.0, 0.6), (400.0, 0.12), (2500.0, 0.03)):
                u, v = np.meshgrid(np.linspace(-extent, extent, n), np.linspace(-extent, extent, n))
                view = -sun + u.ravel()[:, None] * a1 + v.ravel()[:, None] * a2
                view /= np.linalg.norm(view, axis=1, keepdims=True)
                sv = np.linspace(0.3, 1.0, len(view)).astype(F)
                sv[: len(view) // 2] = 1.0
                seeds = {t_name: np.full(len(view), dist, dtype=F), s_name: sv}
                for k3 in range(3):
                    seeds[dir_names[k3]] = view[:, k3].astype(F)
                    seeds[light_names[k3]] = np.full(len(view), sun[k3], dtype=F)
                seeds[LV] = np.full(len(view), lv, F)
                got = Evaluator(patched, {"b1 space50": cloud, "b0 space50": mod}, seeds, buffer=words)
                value = got("%mod.sh.f").astype(np.float64)
                d = np.full(len(view), dist)
                s64 = sv.astype(np.float64)
                if current:
                    ref = map_ref(view, sun, d, c, s64, levels, e1, e2, c0)
                    what = "window"
                else:
                    ref = shadow_ref(view, sun, d, c, s64)  # capsules, or 1 with C15 < 0
                    what = "stale window -> capsules" if c15 > 0 else "stale window, external view -> off"
                ref = 1 - (1 - ref) * gate
                what += f" (sunlight at the camera {gate:g})"
                err = np.nan_to_num(np.abs(value - ref), nan=np.inf)
                worst = max(worst, float(np.percentile(err, 99.9)))
                shaded = float((ref < 0.99).mean())
                if np.percentile(err, 99.9) > 2e-3 or err.max() > 0.05 or (current and gate > 0.3 and shaded <= 0.01):
                    failures.append(f"{what}, C15 {c15:+.0f}, frame +{frame - MAP_FRAME}, {dist:.0f} m: abs. error "
                                    f"p99.9 {np.percentile(err, 99.9):.1e}, max {err.max():.1e}; "
                                    f"{shaded:.1%} shaded")
            # the glory scales with the sunlight at the camera too
            glory = sorted(set(re.findall(r"^\s+(%mod\.gl\.p\d) = ", patched, re.M)))
            base_ev = Evaluator(patched, {"b1 space50": glory_cloud, "b0 space50": np.zeros((4, 4))},
                                {**glory_seeds, LV: np.ones(len(gview), F)})
            gated_ev = Evaluator(patched, {"b1 space50": glory_cloud, "b0 space50": mod},
                                 {**glory_seeds, LV: np.full(len(gview), lv, F)}, buffer=words)
            for g in glory:
                b, w = base_ev(g).astype(np.float64), gated_ev(g).astype(np.float64)
                if np.abs(w - b * gate).max() > 1e-6 * max(1.0, np.abs(b).max()):
                    failures.append(f"glory {g}: not scaled by the sunlight at the camera {gate:g}")
    return worst


def check_shadow_reach(patched, dir_names, light_names, t_name, s_name, failures):
    """The shadow's gate (%mod.shg.on, guard_cloud_shadow): wherever it skips the shadow, the
    shadow's own value (%mod.sh.f.g, computed anyway here) is 1. View directions all round and
    near the antisolar point, distances 1 m - 30 km; the capsules (three aircraft) and the live
    window. Also: the gate skips most of them, and the shadow isn't 1 everywhere it runs."""
    rng = np.random.default_rng(16)
    sun = np.array([math.cos(math.radians(32)) * math.sin(math.radians(-70)), math.sin(math.radians(32)),
                    math.cos(math.radians(32)) * math.cos(math.radians(-70))])
    a1 = np.cross(sun, [0.0, 1.0, 0.0])
    a1 /= np.linalg.norm(a1)
    a2 = np.cross(sun, a1)
    anywhere = rng.normal(size=(3000, 3))
    near = -sun + rng.uniform(-0.25, 0.25, (3000, 1)) * a1 + rng.uniform(-0.25, 0.25, (3000, 1)) * a2
    view = np.concatenate([anywhere, near])
    view /= np.linalg.norm(view, axis=1, keepdims=True)
    dists = (1.0, 5.0, 20.0, 60.0, 200.0, 700.0, 2500.0, 10000.0, 30000.0)
    view = np.repeat(view, len(dists), axis=0)
    dist = np.tile(np.array(dists), len(view) // len(dists))
    words, _, _, _ = window_buffer(sun, 0.33, MAP_FRAME)
    window_mod = np.zeros((4, 4))
    window_mod[0, 0] = np.array([(MAP_FRAME & 0xFFFF) << 16 | 16 | 12], np.uint32).view(np.float32)[0]
    cases = [("capsules, span 35 m", (0.8, 0.7, 0.25, 35.0), np.zeros((4, 4)), None),
             ("capsules, span 11 m, banked", (0.6, -2.5, -0.5, 11.0), np.zeros((4, 4)), None),
             ("capsules, span 80 m", (1.0, 2.0, 0.1, 80.0), np.zeros((4, 4)), None),
             ("live window", (0.8, 0.7, 0.25, 35.0), window_mod, words)]
    for what, c12, mod, buffer in cases:
        cloud = P.cloud_cbuffer((1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, *c12))
        seeds = {t_name: dist.astype(F), s_name: np.ones(len(dist), F), LV: np.ones(len(dist), F)}
        for k3 in range(3):
            seeds[dir_names[k3]] = view[:, k3].astype(F)
            seeds[light_names[k3]] = np.full(len(dist), sun[k3], dtype=F)
        ev = Evaluator(patched, {"b1 space50": cloud, "b0 space50": mod}, seeds, buffer=buffer)
        on = np.asarray(ev("%mod.shg.on"), bool)
        value = np.asarray(ev("%mod.sh.f.g"), np.float64)
        dropped = np.abs(value - 1)[~on]
        if dropped.size and dropped.max() > 1e-5:
            k = np.flatnonzero(~on)[int(np.argmax(dropped))]
            failures.append(f"shadow gate, {what}: skips a shadow of {dropped.max():.1e} "
                            f"(cos {view[k] @ sun:.4f}, {dist[k]:.0f} m)")
        far = (np.arange(len(dist)) < len(anywhere) * len(dists)) & (dist >= 200)  # all round, 200 m on
        if on[far].mean() > 0.02 or not (np.abs(value - 1)[on] > 1e-3).any():
            failures.append(f"shadow gate, {what}: runs at {on[far].mean():.1%} of the samples all round from "
                            f"200 m, shadow seen at {(np.abs(value - 1)[on] > 1e-3).mean():.1%} where it runs")


def check_light_volume(stock, patched, failures):
    """light_volume_at_camera's copy of the cloud light volume lookup against
    the stock chain evaluated with the march at the camera (distance 0,
    position = the march's base), with random constants and a mock 3D map."""
    ir = P.Ir(stock)
    ms = P.find_cloud_ms(ir)
    _, vis_name, subst = P.light_volume_at_camera(ir, ms, ir.defs[ms["cos"]])
    vis = vis_name.replace("%mod.lv.", "%")
    rng = np.random.default_rng(11)
    cbs = {}
    for _, (_, size) in ir.cbs.items():
        cbs[size] = rng.normal(0, 0.3, size=(size // 16, 4))
    cbs["b0 space50"] = np.zeros((4, 4))
    cbs["b1 space50"] = P.cloud_cbuffer([])

    def sampler(u, v, w=None):
        u, v = np.asarray(u, np.float64), np.asarray(v, np.float64)
        w = np.zeros_like(u) if w is None else np.asarray(w, np.float64)
        x = 0.5 + 0.4 * np.sin(3 * u + 2 * v - w)
        return np.stack(np.broadcast_arrays(x, 1 - x, x * x, 0.5), -1)
    outer = {k: np.full(4, 750.0, F) for k, v in subst.items() if v == k}
    # the pixel (blue-noise jitter of the lookup): thread ids, and a mock noise texture
    for name in re.findall(r"^\s+(%\d+) = call i32 @dx\.op\.threadId\.i32", stock, re.M):
        outer[name] = np.array([0, 5, 17, 300], np.int64)

    def texture(x, y, z):
        x, y, z = np.broadcast_arrays(np.asarray(x), np.asarray(y), np.asarray(z))
        return np.stack(np.broadcast_arrays((x * 7 + y * 3 + z) % 64 / 64.0, 0.25, 0.75, 0.5), -1).astype(F)
    base_ev = Evaluator(stock, cbs, dict(outer), sampler=sampler, texture=texture)
    seeds = dict(outer)
    for phi, value in subst.items():
        if value == phi:
            continue
        seeds[phi] = np.full(4, 0.0, F) if value == "0.000000e+00" else np.asarray(base_ev(value), F) * np.ones(4, F)
    want = Evaluator(stock, cbs, seeds, sampler=sampler, texture=texture)(vis).astype(np.float64)
    got = Evaluator(patched, cbs, dict(outer), sampler=sampler, texture=texture)(vis_name).astype(np.float64)
    err = float(np.abs(got - want).max())
    if not np.isfinite(err) or err > 1e-5:
        failures.append(f"light volume at the camera: {got[0]:.6f} vs MSFS's own {want[0]:.6f}")
    return err


def types_buffer(rng, magic=P.TYPES_MAGIC, noise_types=True, storms=True):
    """The debug buffer (float32 words) with the generator's header and a
    random grid of type weights (sum <= 1; some cells all cumulus), and the
    grid as bytes [slice, y, x, type], the anvils' (level, cover) and the
    towers' (mark, base) per cell. noise_types=False: no cell has any of the
    types with a noise of their own (P.TYPES_NOISE); storms=False: as the
    generator writes it without thunderstorms, every anvil's cover and
    tower's mark 0."""
    n, k = P.TYPES_N, P.TYPES_SLICES
    raw = rng.dirichlet(np.ones(5), size=(k, n, n))[..., :4]
    raw[rng.uniform(size=(k, n, n)) < 0.2] = 0.0
    if not noise_types:
        for c, _, _ in P.TYPES_NOISE:
            raw[..., c] = 0.0
    grid = np.floor(raw * 255).astype(np.uint8)
    words = np.zeros(P.TOWER_REGION // 4 + 2 * n * n, np.uint32)
    words[P.TYPES_REGION // 4:P.TYPES_REGION // 4 + 4] = (magic, 7, 512, np.float32(TYPE_OFFSET).view(np.uint32))
    words[(P.TYPES_REGION + 16) // 4:P.ANVIL_REGION // 4] = grid.reshape(-1, 4).copy().view(np.uint32).ravel()
    # the storm cells' anvils: (level, cover) per cell, some cells without
    anvil = np.stack([rng.uniform(8000, 13000, (n, n)), rng.uniform(0, 1, (n, n))], -1).astype(np.float32)
    anvil[..., 1][rng.uniform(size=(n, n)) < 0.4] = 0.0
    if not storms:
        anvil[..., 1] = 0.0
    words[P.ANVIL_REGION // 4:P.TOWER_REGION // 4] = anvil.reshape(-1).view(np.uint32)
    # the storm towers' marks: (mark, base) per cell, most cells without
    tower = np.stack([rng.uniform(0, 1, (n, n)), rng.uniform(300, 2500, (n, n))], -1).astype(np.float32)
    tower[..., 0][rng.uniform(size=(n, n)) < 0.4] = 0.0
    if not storms:
        tower[..., 0] = 0.0
    words[P.TOWER_REGION // 4:] = tower.reshape(-1).view(np.uint32)
    return words.view(np.float32), (grid, anvil, tower)


def types_ref(c, grids, u, v, w):
    """Per lane, float64: the density factor T (against cumulus's), the base mix m, the view
    ramp's sharpening, the puff factor (cloud types), the anvils' cover and
    cover-weighted level, the towers' mark and mark-weighted base, and the
    types' weights (lanes x 4, 0 with the types off)."""
    grid, anvil, tower = grids
    n = P.TYPES_N
    cell = []
    for coord in (u, v):
        f = np.clip(coord.astype(F) * F(n) + F(-TYPE_OFFSET), 0, n - 1).astype(np.float64)
        f0 = np.minimum(np.floor(f), n - 2)
        cell.append((f0.astype(int), f - f0))
    (x0, ax), (y0, ay) = cell
    k = np.minimum(w.astype(F) * F(P.TYPES_SLICES), P.TYPES_SLICES - 1).astype(int)
    g = grid.astype(np.float64) / 255

    def at(dx, dy):
        return g[k, y0 + dy, x0 + dx]
    wts = ((1 - ax) * (1 - ay))[:, None] * at(0, 0) + (ax * (1 - ay))[:, None] * at(1, 0) \
        + ((1 - ax) * ay)[:, None] * at(0, 1) + (ax * ay)[:, None] * at(1, 1)
    c0 = clamp(c[0], 0.0, 1.0)
    s = c0 * clamp(c[23], 0.0, 1.0)
    T = 1 + s * (wts * (np.array(P.TYPES_DENSITY) - 1)).sum(1)
    m = s * (wts * np.array(P.TYPES_BASE_MIX)).sum(1)
    cu = np.maximum(1 - wts.sum(1), 0)
    ce = c0 * clamp(c[8], 0.0, 8.0)
    sharp = ce * (1 - s) + s * cu * max(ce, c0 * P.TYPES_CU_EDGE_MIN)
    puff = [1 - s + s * (cu + (wts * np.array(f)).sum(1)) if s > 0 else np.ones(len(cu))
            for f in (P.TYPES_PUFF, P.TYPES_PUFF_FINE)]  # (the 8 km and the 1 km octave's)
    an = anvil.astype(np.float64)
    corners = [((1 - ax) * (1 - ay), an[y0, x0]), (ax * (1 - ay), an[y0, x0 + 1]),
               ((1 - ax) * ay, an[y0 + 1, x0]), (ax * ay, an[y0 + 1, x0 + 1])]
    cov = sum(b * a[:, 1] for b, a in corners)
    lev = sum(b * a[:, 1] * a[:, 0] for b, a in corners) / np.maximum(cov, 1e-6)
    tw = tower.astype(np.float64)
    corners = [((1 - ax) * (1 - ay), tw[y0, x0]), (ax * (1 - ay), tw[y0, x0 + 1]),
               ((1 - ax) * ay, tw[y0 + 1, x0]), (ax * ay, tw[y0 + 1, x0 + 1])]
    mark = sum(b * a[:, 0] for b, a in corners)
    mbase = sum(b * a[:, 0] * a[:, 1] for b, a in corners) / np.maximum(mark, 1e-6)
    if s <= 0:
        cov, mark = np.zeros(len(cov)), np.zeros(len(mark))
    return T, m, sharp, puff, cov, lev, mark, mbase, wts * s


def soft_output(ir, quarter):
    """The soft transmittance's result: the end of the single-use chain that
    starts at the quarter value."""
    v = quarter
    for _ in range(6):
        users = [ir.def_name(i) for i in ir.users(v) if P.DEFINE.match(ir.lines[i])]
        if len(users) != 1:
            return None
        v = users[0]
    return v


def check_untile(stock: str, patched: str, failures: list) -> float:
    """The erosion noise's untiling (patch_dxil.apply_cloud_untile): each lookup's x and z
    coordinates are (position - Global[51] + offset) * scale, the offset from the Earth-fixed
    position (Global[110..112]) by UNTILE_WAVES, against float64; exactly stock with C0 = 0.
    Returns the worst error in metres."""
    groups = P.find_noise_lookups(P.Ir(stock))
    rng = np.random.default_rng(7)
    G = np.zeros((300, 4))
    G[51] = (-3712.5, 52113.0, 1287.25, 307200.0)
    # a planet frame from a capture near EKCH (world -> unit sphere, the camera in .w)
    G[110] = (1.308447e-07, 8.637934e-08, -5.639204e-12, 0.5522037)
    G[111] = (-1.279492e-08, 1.937121e-08, -1.550573e-07, 0.1238358)
    G[112] = (-8.600219e-08, 1.302749e-07, 2.337183e-08, 0.8272431)
    seeds = {}
    pos = {}
    for g in groups:
        xyz = np.stack([rng.uniform(-200e3, 200e3, N), rng.uniform(-10e3, 5e3, N), rng.uniform(-200e3, 200e3, N)], -1)
        for i in range(3):
            seeds[g["pos"][i]] = xyz[:, i].astype(F)
        pos[g["w"]] = xyz.astype(F).astype(np.float64)
    worst = 0.0
    for c0 in (0.0, 1.0):
        cloud = P.cloud_cbuffer([c0])
        cbs = {4800: G.astype(F), "b1 space50": cloud, "b0 space50": np.zeros((4, 4))}
        got, want = Evaluator(patched, cbs, seeds), Evaluator(stock, cbs, seeds)
        for g in groups:
            p = pos[g["w"]]
            planet = np.stack([p @ G[110 + r][:3] + G[110 + r][3] for r in range(3)], -1)
            off = {0: 0.0, 2: 0.0}
            for axis, amp, wave, direc, phase in P.UNTILE_WAVES:
                k = np.array(direc) / np.linalg.norm(direc) * P.EARTH_RADIUS_M / wave
                off[axis] = off[axis] + amp * np.sin(2 * np.pi * ((planet @ k + phase) % 1.0))
            for c in g["coords"]:
                scale = float(P.literal_value(c[3]))
                for axis in (0, 1, 2):
                    value = got(c[axis]).astype(np.float64)
                    if c0 <= 0 or axis == 1:
                        if not np.array_equal(value.astype(F), want(c[axis])):
                            failures.append(f"untile {c[axis]}: {'C0 = 0' if c0 <= 0 else 'y'} but not stock")
                        continue
                    ref = (p[:, axis] - G[51][axis] + off[axis]) * scale
                    err = float(np.abs(value - ref).max()) / scale
                    worst = max(worst, err)
                    if err > 0.5:
                        failures.append(f"untile {c[axis]}: off by {err:.2f} m")
    return worst


def check_tilt_view(stock: str, patched: str, failures: list) -> None:
    """The view of the depth field's slope toward the sun (T17, DEBUG_CLOUD_TILT): the slope from the march's
    samples, and each channel's colour, the step's radiance untouched with the bit off."""
    ir = P.Ir(stock)
    march = P.find_sun_march(ir, P.find_cloud_ms(ir))
    if march is None:
        if "%mod.tv." in patched:
            failures.append("tilt view: patched without a march")
        return
    n = 4000
    rng = np.random.default_rng(11)
    next_of = lambda name: re.search(rf"{name} = phi float \[ \S+, \S+ \], \[ (\S+), ", patched)[1]
    index = rng.integers(1, 13, n)
    dep, q = rng.uniform(-300, 800, n).astype(F), rng.uniform(-1000, 800, n).astype(F)
    f = rng.uniform(0, 1, n).astype(F)
    seeds = {march["index"]: index.astype(np.int64), march["index_f"]: index.astype(F), march["scale"]: f,
             march["depth"]: dep, march["depth_q"]: q, "%mod.tv.mu0": np.zeros(n, F), "%mod.tv.raw0": np.zeros(n, F)}
    cbs = {"b1 space50": P.cloud_cbuffer([]), "b0 space50": np.zeros((4, 4))}
    # (the march's sums run only with the tilt view's bit or the plane light on: guard_run)
    tilt = np.zeros((4, 4))
    tilt[0, 0] = np.uint32(P.DEBUG_CLOUD_TILT).view(np.float32)
    got = Evaluator(patched, {**cbs, "b0 space50": tilt}, seeds)
    step = march["step"]
    along = np.maximum(step * index * (index - 1) / 2 + step * index * f.astype(np.float64), 1.0)
    used = (index >= march["first"]) & (index <= march["last"])
    share = 1.0 / (march["last"] - march["first"] + 1)
    d64, q64 = dep.astype(np.float64), q.astype(np.float64)
    slope = np.clip((np.maximum(d64, -along) - np.maximum(q64, -along)) / along, -1.0, 1.0)
    for name, want in ((next_of("%mod.tv.mu0"), np.where(used, slope * share, 0.0)),
                       (next_of("%mod.tv.raw0"), np.where(used, (d64 - q64) / along * share, 0.0))):
        err = float(np.max(np.abs(got(name).astype(np.float64) - want)))
        if err > 1e-3:
            failures.append(f"tilt view {name}: off by {err:.1e}")
    # the optical depth since leaving the sample's own cloud
    latch_of = re.search(rf"%mod\.tv\.t0 = phi float \[ \S+, (\S+) \], \[ \S+, (\S+) \]", patched)
    prev = re.search(rf"(%\d+) = phi float \[ 0\.000000e\+00, {re.escape(latch_of[1])} \], \[ {re.escape(march['optical'])}, {re.escape(latch_of[2])} \]", patched)[1]
    l0, t0 = rng.uniform(0, 1, n).astype(F), rng.uniform(0, 3, n).astype(F)
    before_sum = rng.uniform(0, 5, n).astype(F)
    grown = before_sum + rng.uniform(0, 2, n).astype(F)
    got_s = Evaluator(patched, {**cbs, "b0 space50": tilt},
                      {**seeds, "%mod.tv.l0": l0, "%mod.tv.t0": t0, prev: before_sum, march["optical"]: grown})
    far = np.clip((along - P.PLANE_OWN_M[0]) / (P.PLANE_OWN_M[1] - P.PLANE_OWN_M[0]), 0.0, 1.0)
    left = np.maximum(np.maximum(l0.astype(np.float64), np.clip(-q.astype(np.float64) / P.PLANE_LEFT_M, 0.0, 1.0)), far)
    want_t = t0.astype(np.float64) + left * (grown.astype(np.float64) - before_sum.astype(np.float64))
    for name, want in ((next_of("%mod.tv.l0"), left), (next_of("%mod.tv.t0"), want_t)):
        err = float(np.max(np.abs(got_s(name).astype(np.float64) - want)))
        if err > 1e-3:
            failures.append(f"plane light's shadow {name}: off by {err:.1e}")
    # with both off, the sums aren't computed: each stays as it was (2026-11-13: skipped, not blended away)
    sums = ("%mod.tv.mu0", "%mod.tv.raw0", "%mod.tv.f0", "%mod.tv.l0", "%mod.tv.t0")
    kept = {name: rng.uniform(-1, 1, n).astype(F) for name in sums}
    off = Evaluator(patched, cbs, {**seeds, **kept, prev: before_sum, march["optical"]: grown})
    for name in sums:
        if not np.array_equal(off(next_of(name)), kept[name]):
            failures.append(f"tilt view and plane light off: {name} changed")
    # the colours
    channels = len(P.find_inside_site(P.Ir(stock))["radiance"])
    mu = rng.uniform(-1, 1, n).astype(F)
    raw = rng.uniform(-6, 6, n).astype(F)
    ran = (rng.uniform(0, 1, n) > 0.2).astype(F)
    sun = rng.uniform(0.1, 20, n).astype(F)
    seeds = {"%mod.tv.mu": mu, "%mod.tv.raw": raw, "%mod.tv.ran": ran, **{name: sun for name in march["sun"]}}
    plain = rng.uniform(0, 5, n).astype(F)
    for c in range(channels):
        seeds[f"%mod.in.a{c}"] = plain
    mod = np.zeros((4, 4))
    mod[0, 0] = np.uint32(P.DEBUG_CLOUD_TILT).view(np.float32)
    on, off = Evaluator(patched, {**cbs, "b0 space50": mod}, seeds), Evaluator(patched, cbs, seeds)
    grey = np.clip(0.5 * mu.astype(np.float64) + 0.5, 0, 1)
    none = ran < 0.5
    for c in range(channels):
        shade = grey
        if channels == 3:
            for limit, colour in P.TILT_BANDS:
                shade = np.where(raw > limit if limit > 0 else raw < limit, colour[c], shade)
        shade = np.where(none, P.TILT_NO_MARCH[c if channels == 3 else 1], shade)
        want = shade * sun.astype(np.float64) * P.TILT_BRIGHTNESS
        err = float(np.max(np.abs(on(f"%mod.tv.a{c}").astype(np.float64) - want)))
        if err > 1e-3:
            failures.append(f"tilt view channel {c}: off by {err:.1e}")
        if not np.array_equal(off(f"%mod.tv.a{c}"), plain):
            failures.append(f"tilt view channel {c}: not the step's radiance with the bit off")


def check_plane_light(stock: str, patched: str, failures: list) -> None:
    """Front-lit cloud from plane-cloud theory (C36, in C35's slot): each channel's sun term, exactly
    the sim's while off; with it on, a blend toward the formula by f, the march's optical depth, the layer's
    visibility and the march's weight, with the glory and the aircraft's shadow kept."""
    ir = P.Ir(stock)
    march = P.find_sun_march(ir, P.find_cloud_ms(ir))
    if march is None:
        return
    n = 4000
    rng = np.random.default_rng(13)
    u = lambda a, b: rng.uniform(a, b, n).astype(F)
    f, d, layer, weight, shadow = u(-1, 1), u(0, 10), u(0, 1), u(0, 1), u(0, 1)
    other = u(0, 1)
    seeds = {"%mod.tv.f": f, "%mod.tv.d": d, "%mod.tv.o": other, march["weight"]: weight, "%mod.sh.f": shadow}
    if march["layer"]:
        seeds[march["layer"]] = layer
    else:
        layer = np.ones(n, F)
    phases = [u(0.05, 2) for _ in range(3)]
    for name, value in zip(march["phase"], phases):
        seeds[name] = value
    mean = sum(v.astype(np.float64) for v in phases) / 3.0
    glory = [u(0, 0.1) for _ in range(march["phases"])]
    for k, g in enumerate(glory):
        seeds[f"%mod.gl.t{k}"] = g
    parts = []
    visibility = u(0, 2)  # (the channels share S')
    for c, (eps, ep, sprime) in enumerate(march["terms"]):
        parts.append((u(0, 2), visibility, u(0.5, 20)))
        seeds[ep], seeds[sprime], seeds[march["sun"][c]] = parts[-1]
    for strength, glory_on in ((0.0, False), (0.0, True), (0.6, False), (0.6, True), (1.0, True)):
        cc = [0.0] * (P.CLOUD_TUNABLES_SIZE // 4)
        cc[0] = 1.0
        cc[9] = 0.5 if glory_on else 0.0
        cc[35] = strength  # C35's slot
        cloud = P.cloud_cbuffer(cc)
        got = Evaluator(patched, {"b1 space50": cloud, "b0 space50": np.zeros((4, 4))}, seeds)
        fm = np.maximum(f.astype(np.float64), P.PLANE_F_MIN)
        mu = P.PLANE_MU
        reflect = fm * (P.PLANE_A + P.PLANE_B * (mu + fm) + P.PLANE_C * mu * fm + P.PLANE_P) / (4 * (mu + fm))
        lit = (np.clip(f.astype(np.float64) / 0.1, 0, 1) * np.exp(-0.136 * P.PLANE_KAPPA * d.astype(np.float64))
               * np.exp(-P.PLANE_KAPPA * other.astype(np.float64))
               * layer.astype(np.float64) * weight.astype(np.float64) * strength)
        for c, (eps, ep, sprime) in enumerate(march["terms"]):
            e_p, s_p, sun = (x.astype(np.float64) for x in parts[c])
            stock_term = e_p * s_p
            g = glory[c if march["phases"] == 3 else 0].astype(np.float64) * s_p if glory_on else 0.0
            fade = np.clip((s_p - P.PLANE_FADE[0]) / (P.PLANE_FADE[1] - P.PLANE_FADE[0]), 0.0, 1.0)
            tint = phases[c].astype(np.float64) / mean
            want = stock_term + ((reflect / math.pi * tint + g) * shadow.astype(np.float64) * sun - stock_term) * lit * fade
            value = got(eps).astype(np.float64)
            if strength == 0.0:
                if not np.array_equal(got(eps), (parts[c][0] * parts[c][1]).astype(F)):
                    failures.append(f"plane light off, channel {c}: not the sim's sun term")
            else:
                err = float(np.max(np.abs(value - want) / np.maximum(np.abs(want), 1e-3)))
                if err > 1e-3:
                    failures.append(f"plane light {strength} glory {glory_on}, channel {c}: rel. error {err:.1e}")


def check_lean_set(stock: str, patched: str, failures: list) -> None:
    """The lean set (patch_dxil.LEAN_LEAVE_OUT: what the add-on runs while C36 and the tilt view are off) has no
    tilt patch, and gives each channel's sun term and step radiance bit for bit as the full set does with both off."""
    lean, _ = P.patch_clouds(stock, lean=True)
    if "%mod.tv." in lean or "%mod.pl." in lean:
        failures.append("lean set: the tilt patch is in it")
    if "%mod.fp." in lean:
        failures.append("lean set: the aircraft lights' fog profile is in it")
    ir = P.Ir(stock)
    march = P.find_sun_march(ir, P.find_cloud_ms(ir))
    if march is None:
        return
    n = 1000
    rng = np.random.default_rng(17)
    u = lambda a, b: rng.uniform(a, b, n).astype(F)
    # (what the full set's tilt view and plane light read, for its branches the evaluator also follows)
    seeds = {"%mod.tv.f": u(-1, 1), "%mod.tv.d": u(0, 10), "%mod.tv.o": u(0, 1), "%mod.sh.f": u(0, 1),
             "%mod.tv.mu": u(-1, 1), "%mod.tv.raw": u(-6, 6), "%mod.tv.ran": u(0, 1), march["weight"]: u(0, 1)}
    if march["layer"]:
        seeds[march["layer"]] = u(0, 1)
    seeds.update({name: u(0.05, 2) for name in march["phase"]})
    seeds.update({f"%mod.gl.t{k}": u(0, 0.1) for k in range(march["phases"])})
    seeds.update({name: u(0.5, 20) for name in march["sun"]})
    lean_rhs = {m[1]: m[2] for m in re.finditer(r"^\s+(%[\w.]+) = (.*?)(?:\s+;.*)?$", lean, re.M)}
    names = [eps for eps, _, _ in march["terms"]] + [x for x, _ in P.find_inside_site(ir)["radiance"]]
    for name in names:
        for op in re.findall(r"%[\w.]+", lean_rhs[name]):  # (its operands in the lean set, as random values)
            if not op.startswith("%dx.") and op not in seeds:
                seeds[op] = u(0, 2)
    cbs = {"b1 space50": P.cloud_cbuffer([1.0]), "b0 space50": np.zeros((4, 4))}  # (C36 0, no tilt view)
    full_ev, lean_ev = Evaluator(patched, cbs, seeds), Evaluator(lean, cbs, seeds)
    for name in names:
        if not np.array_equal(full_ev(name), lean_ev(name)):
            failures.append(f"lean set: {name} isn't the full set's with C36 and the tilt view off")


def check(crc: str, stock: str) -> list[str]:
    ir = P.Ir(stock)
    blends = P.find_phase_blends(ir)
    ms = P.find_cloud_ms(ir)
    edges = P.find_cloud_edges(ir)
    patched, summary = P.patch_clouds(stock)
    theta = np.linspace(0.0, math.pi, N)
    cos = np.cos(theta).astype(F)
    c64 = cos.astype(np.float64)
    rng = np.random.default_rng(3)
    s = rng.uniform(0, 1, N).astype(F)
    s[:200] = 1.0
    s[200:400] = 0.0
    sums = [n for n in (ir.def_name(i) for i in ir.users(ms["base"]) if P.DEFINE.match(ir.lines[i]))
            if ir.binops.get(n, ("",))[0] == "fadd"]
    rain = {[op for op in ir.binops[n][1:] if op != ms["base"]][0]: rng.uniform(-0.02, 0.05, N).astype(F) for n in sums}
    d = np.concatenate([np.linspace(0, 2, N // 2), np.linspace(2, 60, N - N // 2)]).astype(F)
    depth = rng.uniform(-100, 800, N).astype(F)  # m into the cloud
    # view and sun directions with dot(view, sun) = cos (seeded as such), sample distances
    sun = np.array([math.cos(math.radians(25)) * math.sin(math.radians(40)), math.sin(math.radians(25)),
                    math.cos(math.radians(25)) * math.cos(math.radians(40))])
    side = np.cross(sun, [0.3, 0.2, 0.9])
    side /= np.linalg.norm(side)
    view = np.cos(theta)[:, None] * sun + np.sin(theta)[:, None] * side
    dist = rng.uniform(100, 4000, N)
    cos_ops = ir.dot3[ms["cos"]]
    if all(light_reg(ir, v) for v in cos_ops[:3]):
        dir_names, light_names = cos_ops[3:], cos_ops[:3]
    else:
        dir_names, light_names = cos_ops[:3], cos_ops[3:]
    t_name = P.find_ap_depth(ir)
    # the in-cloud structure's inputs (C34): the noise frame, the 8 km lookup's lod and the sun
    # direction, as the shader has them (copied into its guarded block where the stock march
    # computes them only in clouds); every evaluation needs them, the structure's branch feeds the
    # extinction
    inside = P.find_inside_site(P.Ir(stock))
    irng = np.random.default_rng(7)

    def as_used(name):
        copy = f"%mod.in.w{name[1:]}"
        return copy if re.search(rf"{re.escape(copy)} = ", patched) else name
    frame = irng.uniform(-300, 300, (N, 3)).astype(F)
    inside_seeds = {as_used(inside["lod"]): np.zeros(N, F)}
    inside_seeds.update({name: np.zeros(N, F) for name in ("%mod.tv.mu", "%mod.tv.raw", "%mod.tv.ran")})  # (the march's results)
    tilt_march = P.find_sun_march(P.Ir(stock), P.find_cloud_ms(P.Ir(stock)))
    if tilt_march:
        inside_seeds.update({name: np.ones(N, F) for name in tilt_march["sun"]})
    for k3 in range(3):
        inside_seeds[as_used(inside["w"][k3])] = frame[:, k3]
        inside_seeds[as_used(inside["light"][k3])] = np.full(N, sun[k3], dtype=F)
    radiance = {a: irng.uniform(0, 2, N).astype(F) for _, a in inside["radiance"]}
    ext_seed = irng.uniform(1e-4, 0.1, N).astype(F)
    ramp_x = np.linspace(-1.0, 2.0, N).astype(F)
    # the view march's step (m): its ramp is sharpened no steeper than max(160, step) / step,
    # and its extinction is at most OPTICAL_STEP_TAU per step
    _, step_name = P.view_march_step(ir, edges["ramps"][0][0])
    step = np.concatenate([[20.0, 160.0, 400.0], rng.uniform(15, 450, N - 3)]).astype(F)
    den = P.Ir(stock).lines[P.Ir(stock).defs[P.view_march_step(ir, edges["ramps"][0][0])[0]]]
    floor = float(P.literal_value(re.search(r"float ([0-9.e+-]+|0x[0-9A-F]+)[,)]", den)[1]))
    q = np.maximum(floor, step.astype(np.float64)) / step.astype(np.float64)
    ramp_floor = floor
    cap = P.OPTICAL_STEP_TAU / step.astype(np.float64)
    softs = []
    for x, quarter in ms["softs"]:
        out = soft_output(ir, quarter)
        if out is None:
            return [f"soft transmittance of {x}: output not found"]
        softs.append((x, out))

    opt = P.find_view_extinction(ir)
    detail = P.find_detail_sites(ir)
    dseeds = {}
    for site in detail:
        dseeds[site["A"]] = rng.uniform(-0.75, 0.25, N).astype(F)
        rows = np.zeros((N, 4), F)
        rows[:, 1] = rng.uniform(0.5, 0.9, N)
        rows[:16, 1] = 0.5  # B = 0: at the base
        dseeds[site["vol"]] = rows
        dseeds[site["h"]] = rng.uniform(0, 6000, N).astype(F)
    if detail:
        vsite = detail[0]
        s1 = [o for o in P.Ir(stock).binops[vsite["s2"]][1:] if o != vsite["x"]][0]
        dseeds[s1] = rng.uniform(-0.05, 0.05, N).astype(F)
        for c in vsite["coords"]:
            dseeds[c] = rng.uniform(-30, 30, N).astype(F)
        dseeds[vsite["lod"]] = np.zeros(N, F)
    sigma = np.concatenate([[0.0, 1.5e-6, 1e-4, 0.01, 0.02], rng.uniform(0, 0.015, N - 5) ** 1.5 * 8]).astype(F)
    height = rng.uniform(-200, 15000, N).astype(F)
    for site in detail:  # the view march's altitude is the optical patch's too
        if site["h"] == opt["height"]:
            dseeds[site["h"]] = height
    # the view march's volume lookup, where the cloud types are read
    _, vu, vv, vw = P.find_volume_sample(ir, opt["height"], ir.defs[opt["prod"]])
    tu, tv = rng.uniform(-0.05, 1.05, N).astype(F), rng.uniform(-0.05, 1.05, N).astype(F)
    tw = np.concatenate([[0.0, 0.5, 31.5 / 32, 1.0, 1.2], rng.uniform(0, 1, N - 5)]).astype(F)
    dseeds.update({vu: tu, vv: tv, vw: tw})
    dseeds["%mod.tyg.on"] = np.ones(N, bool)  # (the types' gate: its own check is with the types)
    # the view's transmittance in front of the sample (the march's loop value; until 13 Dec the density's reach read it)
    front = P.find_cloud_step(P.Ir(stock))["T"]
    front_v = np.exp(-np.random.default_rng(13).uniform(0, 7, N))
    front_v[:40] = 1.0
    dseeds[front] = front_v.astype(F)
    failures, worst = [], 0.0
    # the finer octave behind C30 on (guard_cloud_detail): off, its lookup is skipped; on or off, the
    # settings below check its value
    if detail and "  br i1 %mod.fo.on, label %mod.fo.go, " not in patched:
        failures.append("detail: the finer octave's lookup isn't behind C30")
    solid_sets = [c for c in SETS if len(c) > 17 and c[16] > 0 and c[0] > 0][:2]
    for c, edge in [(c, None) for c in SETS] + [(c, e) for c in solid_sets for e in SOLID_EDGES]:
        c = tuple(c) + (0.0,) * (P.CLOUD_TUNABLES_SIZE // 4 - len(c))
        cloud = P.cloud_cbuffer(c, solid_edge=edge)
        cbs = {"b1 space50": cloud, "b0 space50": np.zeros((4, 4))}
        seeds = {ms["s"]: s, **rain, opt["sigma"]: sigma, opt["height"]: height, **dseeds, step_name: step,
                 **inside_seeds}
        for _, cosname, *_ in blends:
            seeds[cosname] = cos
        for x, _ in softs:
            seeds[x] = d
        seeds[edges["depth"]] = depth
        for k3 in range(3):
            seeds[dir_names[k3]] = view[:, k3].astype(F)
            seeds[light_names[k3]] = np.full(N, sun[k3], dtype=F)
        seeds[t_name] = dist.astype(F)
        for x, _ in edges["ramps"]:
            seeds[x] = ramp_x
        got = Evaluator(patched, cbs, {**seeds, LV: np.ones(N, F)}, sampler=fine_sampler)
        want = Evaluator(stock, cbs, seeds)
        c0 = clamp(c[0], 0.0, 1.0)
        w = c0 * clamp(c[2], 0.0, 0.5)
        k = c0 * clamp(c[3], 0.0, 1.0)
        g_ms = c0 * clamp(c[4], 0.0, 0.9)
        floor_on = c[5] > 0 and c0 > 0
        powder = c0 * clamp(c[6], 0.0, 1.0)
        build_up = max(c[7], 1.0) if c[7] > 0 else 100.0
        sharp = c0 * clamp(c[8], 0.0, 8.0)
        glory = c0 * max(c[9], 0.0)
        radius = clamp(c[10], 1.0, 50.0) if c[10] > 0 else 10.0
        spread = clamp(c[11], 0.01, 0.5) if c[11] > 0 else 0.15
        gamma = np.sqrt(2 * np.maximum(1 + c64, 0))
        channels = [0, 1, 2] if len(ms["adds"]) == 3 else [1]
        tag = f"C={c}" + (f" C45={edge}" if edge is not None else "")

        # forward lobe
        for name, cosname, forward, g_fwd, g_back in blends:
            value = got(name).astype(np.float64)
            if w <= 0:
                if not np.array_equal(value.astype(F), want(name)):
                    failures.append(f"{tag} {name}: forward lobe off but not stock")
                continue
            g = clamp(c[1], 0.0, 0.99)
            ref = 0.5 * hg(g_back, c64) + (0.5 - w) * hg(g_fwd, c64) + w * hg(g, c64)
            worst = max(worst, compare(value, ref, 2e-3 if g > 0.95 else 1e-4, 1e-2 if g > 0.95 else 1e-3,
                                       f"{tag} {name}", failures))

        # sun phase with multiple scattering, per channel
        blend = got(ms["blend"]).astype(np.float64)
        p_ms = hg(g_ms, c64) if g_ms > 0 else np.full(N, float(P.literal_value(P.INV_4PI)))
        s64 = s.astype(np.float64)
        for (y, ry), add, ch in zip(rain.items(), ms["adds"], channels):
            value = got(add).astype(np.float64)
            if w <= 0 and k <= 0 and g_ms <= 0 and powder <= 0 and glory <= 0 and shadow_off(c):
                if not np.array_equal(value.astype(F), want(add)):
                    failures.append(f"{tag} {add}: multiple scattering and powder off but not stock")
                continue
            v = ((1 - c64) / 2) ** 2
            f = 1 - powder * v * np.exp(-np.maximum(depth.astype(np.float64), 0) / build_up)
            z = 2 * math.pi * radius / P.GLORY_WAVELENGTHS[ch] * gamma
            rings = (1 + np.exp(-2 * (spread * z) ** 2) * (1 - np.exp(-P.GLORY_FIT_M * z * z))
                     * np.sin(2 * z + P.GLORY_FIT_PHASE)) / (math.pi * z / 2 + np.exp(-P.GLORY_FIT_K * z))
            ref = ((blend + ry - p_ms) * s64 * s64 * (1 - k) + p_ms) * f + 0.1 * glory * rings * s64 * s64 * (1 - k)
            ref = ref * shadow_ref(view, sun, dist, c, s64)
            # inputs of either sign: compare against the phase's scale, not 0
            err = np.nan_to_num(np.abs(value - ref) / np.maximum(np.abs(ref), 0.01), nan=np.inf)
            e99 = float(np.percentile(err, 99.9))
            worst = max(worst, e99)
            if e99 > 2e-3 or err.max() > 1e-2:
                failures.append(f"{tag} {add}: rel. error p99.9 {e99:.1e}, max {err.max():.1e}")

        # soft transmittance
        a = 0.6 - math.log(clamp(c[5], 0.001, 0.9)) if floor_on else 4.0
        d64 = d.astype(np.float64)
        ref = np.maximum(0.0, np.exp(0.6 - d64 / (1 + d64 / a)))
        for x, out in softs:
            value = got(out).astype(np.float64)
            if not floor_on:
                if not np.array_equal(value.astype(F), want(out)):
                    failures.append(f"{tag} {out}: floor off but not stock")
                continue
            worst = max(worst, compare(value, ref, 1e-5, 1e-4, f"{tag} {out}", failures))

        # boundary ramps
        x64 = ramp_x.astype(np.float64)
        stock_ramp = np.clip(1.5 - np.exp2(x64 * P.literal_value(P.EDGE_SLOPE)), 0, 1)
        near_w = near_edge_weight(c, dist)
        for r, (x, ramp) in enumerate(edges["ramps"]):
            value = got(ramp).astype(np.float64)
            # (the view march's ramp softer near the camera, P.NEAR_EDGE_*: exactly as before where its weight is 0)
            plain = near_w <= 0 if r == 0 else np.ones(N, bool)
            if sharp <= 0:
                if not np.array_equal(value.astype(F)[plain], want(ramp)[plain]):
                    failures.append(f"{tag} {ramp}: edges off but not stock")
                if r == 0 and (~plain).any():
                    err = float(np.abs(value - near_edge_ramp(x64, q, 0.0, near_w))[~plain].max())
                    if err > 2e-5:
                        failures.append(f"{tag} {ramp}: near the camera (edges off) abs. error max {err:.1e}")
                continue
            slope = np.minimum(1 + sharp, q) if r == 0 else 1 + sharp
            ref = np.clip((stock_ramp - 0.5) * slope + 0.5, 0, 1)
            if r == 0:
                ref = np.where(plain, ref, near_edge_ramp(x64, q, sharp, near_w))
            err = float(np.nan_to_num(np.abs(value - ref), nan=np.inf).max())
            if err > 1e-5:
                failures.append(f"{tag} {ramp}: abs. error max {err:.1e}")

        # optical thickness: the view march's ramp * sigma'
        prod = got(opt["prod"]).astype(np.float64)
        ramp_v = got(edges["ramps"][0][1])
        if c[16] <= 0 or c0 <= 0:
            # off: exactly the (possibly C8-sharpened) ramp times MSFS's extinction
            if not np.array_equal(prod.astype(F), (ramp_v * sigma).astype(F)):
                failures.append(f"{tag} {opt['prod']}: optical thickness off but not stock")
            # (... where the view ramp isn't softened near the camera: P.NEAR_EDGE_*, with C0 on)
            far_lanes = near_w <= 0
            if c[8] <= 0 and not np.array_equal(prod.astype(F)[far_lanes], want(opt["prod"])[far_lanes]):
                failures.append(f"{tag} {opt['prod']}: optical thickness and edges off but not stock")
        else:
            s64, h64 = sigma.astype(np.float64), height.astype(np.float64)
            gam = clamp(c[17], 0.2, 1.0) if c[17] > 0 else 1.0
            liquid = density_k(c) * (s64 / P.OPTICAL_REF) ** gam
            ice = (clamp(c[19], 0.0, 20.0) if c[19] > 0 else 1.0) * s64
            h_ice = c[18] if c[18] > 0 else P.OPTICAL_ICE_DEFAULT_M
            wi = np.clip((h64 - h_ice + P.OPTICAL_ICE_BLEND_M) / P.OPTICAL_ICE_BLEND_M, 0, 1)
            dens = liquid + wi * (ice - liquid)
            solid = np.minimum(dens, cap)
            # (solid edges: from the sim's sigma through the shell to sigma' at max(C45, step) further in)
            solid = s64 + edge_weight(c, edge, depth, step) * (solid - s64)
            # (one density at every distance; the cockpit keeps the sim's own)
            ref, scale = density_mix(ramp_v, s64, solid, dist)
            # relative to 1e-5/m at least (products near a cloud's edge are ~0), and to the liquid
            # term's float32 resolution: the ice blend is a lerp, so near the ice side its error
            # is that of the (much larger) liquid value; near the camera the terms' sum
            floor = np.maximum(1e-5, 1e-3 * np.maximum(np.abs(ramp_v.astype(np.float64) * liquid), scale))
            err = np.abs(prod - ref) / np.maximum(np.abs(ref), floor)
            e = float(np.nan_to_num(err, nan=np.inf).max())
            worst = max(worst, float(np.percentile(err, 99.9)))
            if e > 1e-4:
                failures.append(f"{tag} {opt['prod']}: optical thickness rel. error max {e:.1e}")

        # surface detail: every march's 1 km octave, and the view march's finer one
        k28 = c0 * clamp(c[28], 0.0, 1.0)
        k30 = c0 * clamp(c[30], 0.0, 0.1)
        depth1 = max(c[29], 10.0) if c[29] > 0 else P.DETAIL_BASE_DEPTH_M
        period = clamp(c[31], 50.0, 1000.0) if c[31] > 0 else P.DETAIL_FINE_PERIOD_M
        for i, site in enumerate(detail):
            x_val = got(site["x"]).astype(np.float64)
            a = np.ones(N)
            if k28 <= 0:
                if not np.array_equal(x_val.astype(F), want(site["x"])):
                    failures.append(f"{tag} {site['x']}: base smoothing off but not stock")
            else:
                B = (2 * dseeds[site["vol"]][:, 1].astype(np.float64) - 1) ** 2
                r = np.minimum(0.5 * B * np.exp(dseeds[site["h"]].astype(np.float64) / P.PROFILE_SCALE_M), 0.99)
                D = P.PROFILE_GROWTH_M * np.sqrt(np.maximum(-np.log(1 - r), 0))
                t = np.clip(D / depth1, 0, 1)
                a = 1 + k28 * (t * t * (3 - 2 * t) - 1)
                ref = dseeds[site["A"]].astype(np.float64) * 0.05 * a
                err = float(np.abs(x_val - ref).max())
                if err > 2e-5:
                    failures.append(f"{tag} {site['x']}: base smoothing abs. error max {err:.1e}")
            if i == 0:
                s2_val = got(site["s2"]).astype(np.float64)
                if k30 <= 0:
                    if k28 <= 0 and not np.array_equal(s2_val.astype(F), want(site["s2"])):
                        failures.append(f"{tag} {site['s2']}: detail off but not stock")
                    continue
                f = 1000.0 / period
                cs = [dseeds[cn].astype(np.float64) * f for cn in site["coords"]]
                n3 = 0.5 + 0.45 * np.sin(7.3 * cs[0] + 3.1 * cs[1] + 5.7 * cs[2])
                ref = got("%mod.fo.s2").astype(np.float64) + k30 * a * (n3 - 0.75)
                err = float(np.abs(s2_val - ref).max())
                if err > 2e-5:
                    failures.append(f"{tag} {site['s2']}: finer octave abs. error max {err:.1e}")
    # the density near the camera: sample distances from the camera to past its reach
    near_t = np.concatenate([[0.0, 1.5, 2.25, 3.0, 50.0, 100.0, 200.0, 300.0, 400.0, 600.0, 1000.0, 1500.0, 2000.0],
                             rng.uniform(0, 400, (N - 13) // 2), rng.uniform(400, 2000, N - 13 - (N - 13) // 2)]).astype(F)
    for ci, c in enumerate(NEAR_SETS):
        cloud = P.cloud_cbuffer(c)
        seeds = {ms["s"]: s, **rain, opt["sigma"]: sigma, opt["height"]: height, **dseeds, LV: np.ones(N, F),
                 edges["depth"]: depth, t_name: near_t, step_name: step, **radiance, inside["ext"]: ext_seed}
        for _, cosname, *_ in blends:
            seeds[cosname] = cos
        for x, _ in softs:
            seeds[x] = d
        for k3 in range(3):
            seeds[dir_names[k3]] = view[:, k3].astype(F)
            seeds[light_names[k3]] = np.full(N, sun[k3], dtype=F)
        for x, _ in edges["ramps"]:
            seeds[x] = ramp_x
        seeds.update(inside_seeds)
        got = Evaluator(patched, {"b1 space50": cloud, "b0 space50": np.zeros((4, 4))}, seeds, sampler=fine_sampler)
        tag = f"near C={c}"
        c0 = clamp(c[0], 0.0, 1.0)
        prod = got(opt["prod"]).astype(np.float64)
        ramp_v = got(edges["ramps"][0][1]).astype(np.float64)
        s64, h64, t64 = sigma.astype(np.float64), height.astype(np.float64), near_t.astype(np.float64)
        h_ice = c[18] if c[18] > 0 else P.OPTICAL_ICE_DEFAULT_M
        wi = np.clip((h64 - h_ice + P.OPTICAL_ICE_BLEND_M) / P.OPTICAL_ICE_BLEND_M, 0, 1)
        if c[16] <= 0 or c0 <= 0:
            base = dens = s64
        else:
            gam = clamp(c[17], 0.2, 1.0) if c[17] > 0 else 1.0
            liquid = density_k(c) * (s64 / P.OPTICAL_REF) ** gam
            ice = (clamp(c[19], 0.0, 20.0) if c[19] > 0 else 1.0) * s64
            dens = liquid + wi * (ice - liquid)
            base = np.minimum(dens, cap)
            # (no C45 here: the shell's edges alone, below 1)
            base = s64 + edge_weight(c, None, depth, step) * (base - s64)
        # every step's radiance times the structure's light factor (1 without it)
        fe_got = got("%mod.in.fe").astype(np.float64)
        for xr, ar in inside["radiance"]:
            want_x = radiance[ar].astype(np.float64) * fe_got * ext_seed.astype(np.float64)
            err = float(np.max(np.abs(got(xr).astype(np.float64) - want_x) / np.maximum(np.abs(want_x), 1e-9)))
            if err > 1e-5:
                failures.append(f"{tag} {xr}: step radiance not scaled by the light factor (rel. error {err:.1e})")
        if c[16] <= 0 or c0 <= 0:
            if not np.array_equal(prod.astype(F), (ramp_v * s64).astype(F)):
                failures.append(f"{tag} {opt['prod']}: the density off but not stock")
            if not np.array_equal(fe_got, np.ones(N)):
                failures.append(f"{tag}: the density off but the light factor isn't 1")
            continue
        # the structure: n1 - n2 for the density, n1 - (n1 toward the sun) for the light, within the fog's range
        m, f = np.ones(N), np.ones(N)
        if c[34] > 0:
            p1, p2 = (np.float32(1.0 / p) for p in P.INSIDE_PERIODS_M)
            u1, u2 = frame * p1, frame * p2
            us = (np.float32(P.INSIDE_SUN_M) * p1 * sun.astype(F)[None, :] + u1).astype(F)
            n1, n2, ns = (fine_sampler(*u.T)[:, 0].astype(np.float64) for u in (u1, u2, us))
            strength = clamp(c[34], 0.0, 2.0)
            inrange = t64 < P.NEAR_FOG_OUT_M
            xf = np.clip((t64 - P.INSIDE_FADE_M) / (P.NEAR_FOG_OUT_M - P.INSIDE_FADE_M), 0, 1)
            keep = 1 - xf * xf * (3 - 2 * xf)  # (faded out before its lookups stop)
            m = np.where(inrange, 1 + keep * (np.clip(1 + strength * P.INSIDE_DENSITY_GAIN * (n1 - n2),
                                                      P.INSIDE_DENSITY_MIN, P.INSIDE_DENSITY_MAX) - 1), 1.0)
            f = np.where(inrange, 1 + keep * (np.clip(1 + strength * P.INSIDE_LIGHT_GAIN * (n1 - ns),
                                                      *P.INSIDE_LIGHT_RANGE) - 1), 1.0)
        inner = np.clip((t64 - P.NEAR_FOG_INNER_M) / P.NEAR_FOG_INNER_M, 0, 1)
        w = inner * (1 - wi)  # (the structure's light: liquid clouds, out of the cockpit)
        err = float(np.abs(fe_got - (1 + w * (f - 1))).max())
        if err > 1e-4:
            failures.append(f"{tag} %mod.in.fe: structure light factor abs. error max {err:.1e}")

        def fog_ref(fl):
            return density_mix(ramp_v, s64, base, t64, fl=fl, m=m)
        ref, scale = fog_ref(1.0)
        # (and the ice blend's lerp: its error the liquid value's, as above)
        floor = np.maximum(1e-5, 1e-3 * np.maximum(scale, np.abs(ramp_v * liquid)))
        err = np.abs(prod - ref) / np.maximum(np.abs(ref), floor)
        e = float(np.nan_to_num(err, nan=np.inf).max())
        worst = max(worst, float(np.percentile(err, 99.9)))
        if e > 1e-4:
            failures.append(f"{tag} {opt['prod']}: density near the camera rel. error max {e:.1e}")
        # bit 11 (the earlier fog's until 13 Dec; the add-on still sets it with C40 > 0) changes nothing
        old_cb = np.zeros((4, 4))
        old_cb[0, 0] = np.uint32(1 << 11).view(np.float32)
        got_o = Evaluator(patched, {"b1 space50": cloud, "b0 space50": old_cb}, seeds, sampler=fine_sampler)
        if not np.array_equal(got_o(opt["prod"]).astype(F), prod.astype(F)):
            failures.append(f"{tag} {opt['prod']}: bit 11 (the earlier fog's) changes the density")
        # the cockpit (t <= NEAR_FOG_INNER_M) keeps the sim's own extinction; and past it, where the structure is 1,
        # the density is the one farther away (capped, its edges): nothing changes with the distance
        sim = ramp_v * s64
        # (the lerp's float32 rounding: of the far density's term, up to thousands of times the sim's)
        tol = 1e-5 * np.maximum(np.abs(sim), 1e-6) + 3e-7 * np.abs(ramp_v * base)
        lanes = t64 <= P.NEAR_FOG_INNER_M
        if np.any((np.abs(prod - sim) > tol)[lanes]):
            failures.append(f"{tag} {opt['prod']}: not the sim's own extinction within {P.NEAR_FOG_INNER_M} m")
        same = (t64 >= 2 * P.NEAR_FOG_INNER_M) & (m == 1.0)
        want_same = ramp_v * base
        # (relative to the floor above: the ice blend's lerp has the liquid value's rounding)
        if np.any((np.abs(prod - want_same) > 1e-4 * np.maximum(np.abs(want_same), floor))[same]):
            failures.append(f"{tag} {opt['prod']}: near the camera not the density farther away")
        if ci not in FLOOR_SETS:
            continue
        # the floor: with the buffer bound (bit 6) and the add-on's magic, the density (and the structure's light
        # factor) fades in over NEAR_FOG_FLOOR_FADE_M above it, at every distance; without the magic, or the bit,
        # as without a floor
        words = np.zeros(P.FOG_FLOOR // 4 + 4, F)
        words[P.FOG_FLOOR // 4] = FLOOR_M
        words[P.FOG_FLOOR // 4 + 1] = np.uint32(P.FOG_FLOOR_MAGIC).view(F)
        bound = np.zeros((4, 4))
        bound[0, 0] = np.uint32(64).view(np.float32)
        fl = np.clip((h64 - FLOOR_M) / P.NEAR_FOG_FLOOR_FADE_M, 0, 1)
        got_f = Evaluator(patched, {"b1 space50": cloud, "b0 space50": bound}, seeds, sampler=fine_sampler, buffer=words)
        prod_f = got_f(opt["prod"]).astype(np.float64)
        ref_f, _ = fog_ref(fl)
        e = float(np.nan_to_num(np.abs(prod_f - ref_f) / np.maximum(np.abs(ref_f), floor), nan=np.inf).max())
        if e > 1e-4:
            failures.append(f"{tag} {opt['prod']}: density near the camera with a floor, rel. error max {e:.1e}")
        below = h64 <= FLOOR_M  # (below it, at every distance: the sim's own)
        if np.any((np.abs(prod_f - sim) > tol)[below]):
            failures.append(f"{tag} {opt['prod']}: below the floor not the sim's own extinction")
        if not np.any(below & (t64 >= P.NEAR_FOG_OUT_M)):
            failures.append(f"{tag}: no sample below the floor beyond {P.NEAR_FOG_OUT_M:g} m to check")
        err = float(np.abs(got_f("%mod.in.fe").astype(np.float64) - (1 + w * fl * (f - 1))).max())
        if err > 1e-4:
            failures.append(f"{tag} %mod.in.fe: structure light factor with a floor, abs. error max {err:.1e}")
        # ... over the add-on's own fade where it gives one (fog reported at the aircraft's station: from the ground)
        faded = words.copy()
        faded[P.FOG_FLOOR // 4 + 2] = FLOOR_FADE_M
        got_d = Evaluator(patched, {"b1 space50": cloud, "b0 space50": bound}, seeds, sampler=fine_sampler, buffer=faded)
        ref_d, _ = fog_ref(np.clip((h64 - FLOOR_M) / FLOOR_FADE_M, 0, 1))
        e = float(np.nan_to_num(np.abs(got_d(opt["prod"]).astype(np.float64) - ref_d) / np.maximum(np.abs(ref_d), floor),
                                nan=np.inf).max())
        if e > 1e-4:
            failures.append(f"{tag} {opt['prod']}: density with a floor fading over {FLOOR_FADE_M:g} m, rel. error {e:.1e}")
        # the buffer bound but no floor written (the ground under the aircraft not known yet): the sim's clouds;
        # no buffer: as without a floor
        unmarked = words.copy()
        unmarked[P.FOG_FLOOR // 4 + 1] = 0.0
        off = Evaluator(patched, {"b1 space50": cloud, "b0 space50": bound}, seeds, sampler=fine_sampler, buffer=unmarked)
        if np.any(np.abs(off(opt["prod"]).astype(np.float64) - sim) > tol):
            failures.append(f"{tag} {opt['prod']}: the buffer bound, no floor written, but not the sim's own extinction")
        off = Evaluator(patched, {"b1 space50": cloud, "b0 space50": np.zeros((4, 4))}, seeds, sampler=fine_sampler,
                        buffer=words)
        if not np.array_equal(off(opt["prod"]).astype(F), prod.astype(F)):
            failures.append(f"{tag} {opt['prod']}: no buffer (no bit 6) but not as without a floor")
        # with layer weather the generator's own floor (LAYER_FLOOR) while it's fresh, else the METAR's
        layered = np.zeros(P.LAYER_FLOOR // 4 + 4, F)
        layered[:len(words)] = words
        layered[P.LAYER_FLOOR // 4] = LAYER_FLOOR_M
        layered[P.LAYER_FLOOR // 4 + 1] = np.uint32(P.LAYER_FLOOR_MAGIC).view(F)
        # ... but no lower than the ground's floor (the add-on's fourth word), and with the standard fade
        for what, now, written, use, ground in (
                ("fresh", 1000, 975, LAYER_FLOOR_M, 0.0),
                ("stale", 1000, 1000 - P.LAYER_FLOOR_FRESH_FRAMES - 1, FLOOR_M, 0.0),
                ("fresh across the frame counter's wrap", 10, 65530, LAYER_FLOOR_M, 0.0),
                ("fresh, below the ground's floor", 1000, 975, GROUND_FLOOR_M, GROUND_FLOOR_M)):
            layered[P.LAYER_FLOOR // 4 + 2] = np.uint32(written).view(F)
            layered[P.FOG_FLOOR // 4 + 3] = ground
            layered[P.FOG_FLOOR // 4 + 2] = FLOOR_FADE_M if ground else 0.0  # (the add-on's fade: not the layers')
            cb = np.zeros((4, 4))
            cb[0, 0] = np.uint32(64 | (now << 16)).view(np.float32)
            got_l = Evaluator(patched, {"b1 space50": cloud, "b0 space50": cb}, seeds, sampler=fine_sampler,
                              buffer=layered)
            fl2 = np.clip((h64 - use) / P.NEAR_FOG_FLOOR_FADE_M, 0, 1)
            ref_l, _ = fog_ref(fl2)
            got_p = got_l(opt["prod"]).astype(np.float64)
            e = float(np.nan_to_num(np.abs(got_p - ref_l) / np.maximum(np.abs(ref_l), floor), nan=np.inf).max())
            if e > 1e-4:
                failures.append(f"{tag} {opt['prod']}: layer floor ({what}): not the {use:g} m floor, rel. error {e:.1e}")
    # the near steps (apply_near_steps): with the density on, the step min(...) is at most
    # (NEAR_STEP_TAU[0] + NEAR_STEP_TAU[1] t) / the step before's extinction, the first's a dense cloud's; else MSFS's
    site0 = P.find_cloud_step(P.Ir(stock))
    msel = re.match(rf"\s+{re.escape(site0['dt'])} = select i1 \S+, float (\S+), float (\S+)$",
                    P.Ir(stock).lines[P.Ir(stock).defs[site0["dt"]]])
    mname = [o for o in msel.groups() if re.search(rf"^\s+{re.escape(o)} = call float @dx\.op\.binary\.f32\(i32 36, ",
                                                    stock, re.M)][0]
    m0 = rng.uniform(5, 200, N).astype(F)
    sp = np.concatenate([[0.0, 1e-7, 0.075], 10 ** rng.uniform(-4, -1, N - 3)]).astype(F)
    tt = rng.uniform(0, 600, N).astype(F)
    for c, flags, on in ((NEAR_SETS[0], 0, True), (NEAR_SETS[2], 0, True), (near_set(c16=0.0), 0, False),
                         (NEAR_SETS[0], 1 << 11, True)):  # (bit 11: the earlier fog's until 13 Dec, now nothing)
        cb = np.zeros((4, 4))
        cb[0, 0] = np.uint32(flags).view(np.float32)
        ev = Evaluator(patched, {"b1 space50": P.cloud_cbuffer(c), "b0 space50": cb},
                       {"%mod.ns.m0": m0, "%mod.ns.sp": sp, site0["t"]: tt})
        got_m = np.asarray(ev(mname), np.float64)
        lim = np.maximum((P.NEAR_STEP_TAU[0] + P.NEAR_STEP_TAU[1] * tt.astype(np.float64))
                         / np.maximum(sp.astype(np.float64), 1e-6), P.NEAR_STEP_MIN_M)
        want_m = np.minimum(m0, lim) if on else m0.astype(np.float64)
        if not np.allclose(got_m, want_m, rtol=1e-5):
            failures.append(f"near steps (C16 {c[16]}, flags {flags:#x}): not the {'limited' if on else 'stock'} step")
        got_i = float(np.asarray(ev("%mod.ns.i"), np.float64).ravel()[0])
        want_i = density_k(c) * P.NEAR_FIRST_DENSITY if on else 0.0
        if abs(got_i - want_i) > 1e-6 * max(1.0, want_i):
            failures.append(f"near steps (C16 {c[16]}, flags {flags:#x}): first step's extinction {got_i} vs {want_i}")
    # (through the march: a phi beside the distance's, the extinction at the latch; since 13 Dec no fog field's
    # probe turns in between)
    ext_name = re.escape(P.find_view_extinction(P.Ir(stock))['prod'])
    if not re.search(rf"^\s+%mod\.ns\.sp = phi float \[ %mod\.ns\.i, \S+ \], \[ {ext_name}, \S+ \]$", patched, re.M):
        failures.append("near steps: the step before's extinction isn't carried through the march")
    # cloud types: the view ramp and the optical thickness by the grid's weights
    puff_products = [(e, P.Ir(patched).def_name(i)) for i, l in enumerate(patched.splitlines())
                     for e, pf in (("%mod.ty.e8", "%mod.ty.pf"), ("%mod.ty.e1", "%mod.ty.pf1"))
                     if l.endswith(f"= fmul fast float {e}, {pf}")]
    if not any(e == "%mod.ty.e8" for e, _ in puff_products):
        failures.append("types: the view march's 8 km erosion octave isn't scaled by the puff factor")
    cirrus = {}
    for i, l in enumerate(patched.splitlines()):
        if l.endswith("= select i1 %mod.ci.on, float %mod.ci.alt, float %mod.ci.a0"):
            cirrus["alt"] = P.Ir(patched).def_name(i)
        if l.endswith("= call float @dx.op.binary.f32(i32 35, float %mod.ci.c0, float %mod.ci.cov)"):
            cirrus["cov"] = P.Ir(patched).def_name(i)
    band = "no cirrus band" not in summary  # (20 variants have no cirrus band)
    # the 8 km octave's noise by type: the original lookup's .x (n1) and coordinates
    lines = patched.splitlines()
    tn = next((re.match(r"  %mod\.tn\.n = select i1 %mod\.ty\.on, float \S+, float (\S+)$", l) for l in lines
               if l.startswith("  %mod.tn.n = ")), None)
    octave = None
    if tn is None:
        failures.append("types: the 8 km octave has no noise by type")
    else:
        pir = P.Ir(patched)
        res = re.match(r"\s+\S+ = extractvalue %dx\.types\.ResRet\.f32 (\S+), 0$", pir.lines[pir.defs[tn[1]]])[1]
        look = re.search(r"float (\S+), float (\S+), float (\S+), float undef, i32 0, i32 0, i32 0, float (\S+)\)",
                         pir.lines[pir.defs[res]])
        octave = {"n1": tn[1], "coords": look.group(1, 2, 3), "lod": look[4]}
        # each type's lookup: its lod is the octave's plus log2 of the matrix's largest stretch
        stretches = sorted(P.literal_value(re.match(rf"  \S+ = fadd fast float {re.escape(look[4])}, (\S+)$", l)[1])
                           for l in lines if re.match(rf"  %mod\.tn\.\d+ = fadd fast float {re.escape(look[4])}, ", l))
        want_st = sorted(st for _, _, st in P.TYPES_NOISE)
        if len(stretches) != len(want_st) or any(abs(a - b) > 1e-6 for a, b in zip(stretches, want_st)):
            failures.append(f"types: the noise-by-type lookups' lod offsets {stretches} != {want_st}")
    if band and sorted(cirrus) != ["alt", "cov"]:
        failures.append(f"types: the cirrus band isn't linked to the anvils ({sorted(cirrus)})")
    # the storm towers' sky light: the light volume's sums of the ambient's visibilities (stock names)
    lv_sums = P.find_light_volume_sums(ir)
    if not lv_sums or "%mod.sa.lf = " not in patched:
        failures.append("types: the towers' sky light isn't on the light volume")
    words, grid = types_buffer(rng)
    bad_magic, _ = types_buffer(np.random.default_rng(3), magic=P.TYPES_MAGIC ^ 1)
    # the lookups by type behind their gate (guard_cloud_types_noise): the types on and some of those types in the
    # cell; a grid without them (below) skips the lookups
    no_noise_types, _ = types_buffer(np.random.default_rng(5), noise_types=False)
    if octave and "  br i1 %mod.tng.on, label %mod.tn.go, " not in patched:
        failures.append("types: the 8 km octave's lookups by type aren't behind their gate")
    # the storm cells' anvils and towers behind the thunderstorms on (guard_cloud_storms): without storms the
    # generator writes their cover and marks as 0 (stormless, below), and skipping them changes nothing
    stormless, _ = types_buffer(np.random.default_rng(6), storms=False)
    if "  br i1 %mod.st.on, label %mod.an.go, " not in patched:
        failures.append("types: the anvils' reads aren't behind the thunderstorms on")
    if lv_sums and "  br i1 %mod.st.on, label %mod.tyt.go, " not in patched:
        failures.append("types: the towers' marks aren't behind the thunderstorms on")
    ramp0 = edges["ramps"][0][1]
    # the weights behind their gate (guard_cloud_types): S > -max(-lo, c step) or near the cirrus band. Off it the
    # view ramp is 0 for any step, and the types reach the density only through the ramp's product (prod)
    gate = re.search(r"%mod\.tyg\.s = fmul fast float (\S+), (\S+)\n  %mod\.tyg\.t = call float "
                     r"@dx\.op\.binary\.f32\(i32 35, float %mod\.tyg\.s, float (\S+)\)\n.*\n"
                     r"  %mod\.tyg\.near = fcmp fast ogt float (\S+), %mod\.tyg\.nt", patched)
    band_h = re.search(r"%mod\.tyg\.ab = fcmp fast ogt float (\S+), ", patched)
    if gate is None or "  br i1 %mod.tyg.on, label %mod.tyw.go, " not in patched:
        failures.append("types: the weights aren't behind their gate")
    else:
        gc, neglo = P.literal_value(gate[2]), P.literal_value(gate[3])
        if gate[1] != step_name:
            failures.append(f"types: the gate scales {gate[1]}, not the march's step {step_name}")
        steps = np.geomspace(1.0, 1e5, 500)
        xb = -np.maximum(gc * steps, neglo) * 8000.0 / np.maximum(ramp_floor, steps)
        if np.any(1.5 - np.exp2(xb * P.literal_value(P.EDGE_SLOPE)) > 0):
            failures.append("types: off the gate, the view ramp isn't 0 at every step")
        if band != (band_h is not None):
            failures.append("types: the gate and the cirrus band disagree")
        pir = P.Ir(patched)
        uses = {}
        for i, l in enumerate(pir.lines):
            m = re.match(r"\s+%[\w.]+ = (.*)", l)
            for tok in set(re.findall(r"%[\w.]+", m[1] if m else l)):
                uses.setdefault(tok, []).append(i)
        todo = ["%mod.ty.T", "%mod.ty.m", "%mod.ty.cek", "%mod.ty.ceoff"]
        seen, leaks = set(todo), []
        while todo:
            v = todo.pop()
            if v == opt["prod"]:
                continue
            for i in uses.get(v, []):
                m = re.match(r"\s+(%[\w.]+) = (\w+)", pir.lines[i])
                if not m or m[2] == "phi":
                    leaks.append(pir.lines[i].strip()[:70])
                elif m[1] not in seen:
                    seen.add(m[1])
                    todo.append(m[1])
        if leaks or opt["prod"] not in seen:
            failures.append(f"types: the thickness and edges reach more than {opt['prod']}: {leaks[:3]}")
    x64 = ramp_x.astype(np.float64)
    stock_ramp = np.clip(1.5 - np.exp2(x64 * P.literal_value(P.EDGE_SLOPE)), 0, 1)
    for c in TYPE_SETS:
        cloud = P.cloud_cbuffer(c)
        mod = np.zeros((4, 4))
        mod[0, 0] = np.uint32(P.DEBUG_BUFFER_TYPES).view(np.float32)
        untyped = list(c)
        untyped[23] = 0.0
        plain = P.cloud_cbuffer(untyped)
        seeds = {ms["s"]: s, **rain, opt["sigma"]: sigma, opt["height"]: height, **dseeds, LV: np.ones(N, F),
                 edges["depth"]: depth, t_name: dist.astype(F), step_name: step, **inside_seeds}
        for _, cosname, *_ in blends:
            seeds[cosname] = cos
        for x, _ in softs:
            seeds[x] = d
        for k3 in range(3):
            seeds[dir_names[k3]] = view[:, k3].astype(F)
            seeds[light_names[k3]] = np.full(N, sun[k3], dtype=F)
        for x, _ in edges["ramps"]:
            seeds[x] = ramp_x
        tag = f"types C={c}"
        for e_name, _ in puff_products:  # (the octaves themselves need the march's position)
            seeds[e_name] = rng.uniform(-0.2, 0.1, N).astype(F)
        seeds["%mod.ci.a0"] = np.full(N, 12000.0, F)  # (MSFS's band and cover: the stock cbuffer and t8)
        seeds["%mod.ci.c0"] = rng.uniform(0, 1, N).astype(F)
        for name in (lv_sums or ())[:2]:
            seeds[name] = rng.uniform(0, 2 * lv_sums[2], N).astype(F)  # (n taps, each up to ~1.82)
        if octave:
            for name in octave["coords"]:  # (the octave's coordinates need the march's position)
                seeds[name] = rng.uniform(-3, 3, N).astype(F)
        base = Evaluator(patched, {"b1 space50": plain, "b0 space50": mod}, seeds, sampler=fine_sampler, buffer=words)
        want_prod, want_ramp = base(opt["prod"]), base(ramp0)
        # off: without bit 7, with a wrong magic, with C23 = 0: exactly as without types
        for what, flags, buf in (("no bit 7", 0, words), ("wrong magic", P.DEBUG_BUFFER_TYPES, bad_magic)):
            m2 = np.zeros((4, 4))
            m2[0, 0] = np.uint32(flags).view(np.float32)
            off = Evaluator(patched, {"b1 space50": cloud, "b0 space50": m2}, seeds, sampler=fine_sampler, buffer=buf)
            if not (np.array_equal(off(opt["prod"]), want_prod) and np.array_equal(off(ramp0), want_ramp)):
                failures.append(f"{tag}: types off ({what}) but not as without them")
        got = Evaluator(patched, {"b1 space50": cloud, "b0 space50": mod}, seeds, sampler=fine_sampler, buffer=words)
        T, m, sharp, puff, cov, lev, mark, mbase, wts = types_ref(c, grid, tu, tv, tw)
        # the 8 km octave's noise by type: n1 + sum S w_x (n(M_x c) - n1), fine_sampler as the noise
        if octave:
            cs = np.stack([seeds[k].astype(np.float64) for k in octave["coords"]])
            n1 = fine_sampler(*cs)[:, 0].astype(np.float64)
            ref = n1.copy()
            for ci, mat, _ in P.TYPES_NOISE:
                mc = np.array(mat, np.float64) @ cs
                ref += wts[:, ci] * (fine_sampler(*mc)[:, 0].astype(np.float64) - n1)
            err = float(np.abs(got("%mod.tn.n").astype(np.float64) - ref).max())
            if err > 2e-5:
                failures.append(f"{tag} %mod.tn.n: 8 km octave noise by type abs. error max {err:.1e}")
            # no stratocumulus or altocumulus anywhere: the lookups skipped, the octave's own noise bit for bit
            bare = Evaluator(patched, {"b1 space50": cloud, "b0 space50": mod}, seeds, sampler=fine_sampler,
                             buffer=no_noise_types)
            if np.asarray(bare("%mod.tng.on")).astype(bool).any():
                failures.append(f"{tag}: without the types with a noise, their lookups still run")
            if not np.array_equal(bare("%mod.tn.n"), bare(octave["n1"])):
                failures.append(f"{tag}: without the types with a noise, the 8 km octave isn't its own noise")
        # thunderstorms off (bit 8): the anvils' and towers' reads skipped, all as with the stormless grid read
        m8 = mod.copy()
        m8[0, 0] = np.uint32(P.DEBUG_BUFFER_TYPES | P.DEBUG_STORMS_OFF).view(np.float32)
        read = Evaluator(patched, {"b1 space50": cloud, "b0 space50": mod}, seeds, sampler=fine_sampler,
                         buffer=stormless)
        skip = Evaluator(patched, {"b1 space50": cloud, "b0 space50": m8}, seeds, sampler=fine_sampler,
                         buffer=stormless)
        if np.asarray(skip("%mod.st.on")).astype(bool).any() or not np.asarray(read("%mod.st.on")).astype(bool).all():
            failures.append(f"{tag}: the storm cells' gate doesn't follow the thunderstorms bit")
        outs = [opt["prod"], ramp0, "%mod.ci.cov"] + (["%mod.sa.lf"] if lv_sums else [])
        diff = [o for o in outs if not np.array_equal(read(o), skip(o))]
        if diff:
            failures.append(f"{tag}: thunderstorms off, skipping the storm cells changes {diff}")
        # the towers' sky light: the floor n CB_SIDE_AMBIENT mark sat((h - base) / ramp), and the
        # light volume's sums raised to it exactly
        if lv_sums:
            lf = lv_sums[2] * P.CB_SIDE_AMBIENT * mark * np.clip((height.astype(np.float64) - mbase)
                                                                  / P.CB_SIDE_RAMP_M, 0, 1)
            err = float(np.abs(got("%mod.sa.lf").astype(np.float64) - lf).max())
            if err > 1e-4:
                failures.append(f"{tag} %mod.sa.lf: towers' sky light abs. error max {err:.1e}")
            for i, name in enumerate(lv_sums[:2]):
                if not np.array_equal(got(f"%mod.sa.v{i}"), np.maximum(got(name), got("%mod.sa.lf"))):
                    failures.append(f"{tag} %mod.sa.v{i}: the light volume's {name} isn't raised to the floor")
        # the anvils' cover and level, and MSFS's cirrus band centred on it / covered as much
        got_cov = got("%mod.ci.cov").astype(np.float64)
        err = float(np.abs(got_cov - cov).max())
        if err > 2e-5:
            failures.append(f"{tag} %mod.ci.cov: anvil cover abs. error max {err:.1e}")
        on = cov > 0.02
        err = float((np.abs(got("%mod.ci.alt").astype(np.float64) - lev) / lev)[on].max()) if on.any() else 0.0
        if err > 1e-5:
            failures.append(f"{tag} %mod.ci.alt: anvil level rel. error max {err:.1e}")
        ci_on = got_cov > P.CI_MIN_COV
        if band and sorted(cirrus) == ["alt", "cov"]:
            if not np.array_equal(got(cirrus["alt"]), np.where(ci_on, got("%mod.ci.alt"), got("%mod.ci.a0"))):
                failures.append(f"{tag} {cirrus['alt']}: the cirrus band isn't centred on the anvils")
            if not np.array_equal(got(cirrus["cov"]), np.maximum(got("%mod.ci.c0"), got("%mod.ci.cov"))):
                failures.append(f"{tag} {cirrus['cov']}: the cirrus cover isn't raised to the anvils'")
        # the puffs: the factor, and the view march's two erosion octaves scaled by it exactly
        for pf, ref in zip(("%mod.ty.pf", "%mod.ty.pf1"), puff):
            err = float(np.abs(got(pf).astype(np.float64) - ref).max())
            if err > 2e-5:
                failures.append(f"{tag} {pf}: puff factor abs. error max {err:.1e}")
        for e_name, out_name in puff_products:
            pf = "%mod.ty.pf" if e_name == "%mod.ty.e8" else "%mod.ty.pf1"
            if not np.array_equal(got(out_name), (got(e_name) * got(pf)).astype(F)):
                failures.append(f"{tag} {out_name}: the erosion octave isn't scaled by the puff factor")
        ref_ramp = np.where(sharp <= 0, stock_ramp,
                            np.clip((stock_ramp - 0.5) * np.minimum(1 + sharp, q) + 0.5, 0, 1))
        near_w = near_edge_weight(c, dist)
        ref_ramp = np.where(near_w > 0, near_edge_ramp(x64, q, sharp, near_w), ref_ramp)
        err = float(np.nan_to_num(np.abs(got(ramp0).astype(np.float64) - ref_ramp), nan=np.inf).max())
        if err > 2e-5:
            failures.append(f"{tag} {ramp0}: typed view ramp abs. error max {err:.1e}")
        c0 = clamp(c[0], 0.0, 1.0)
        s64, h64 = sigma.astype(np.float64), height.astype(np.float64)
        if c[16] <= 0 or c0 <= 0:
            liquid = s64
            ice_w = np.zeros(N)
            ice = s64
        else:
            gam = clamp(c[17], 0.2, 1.0) if c[17] > 0 else 1.0
            k16 = density_k(c)
            plain_l = k16 * (s64 / P.OPTICAL_REF) ** gam
            typed = k16 * T * (s64 / P.OPTICAL_REF) ** (gam + m * (1 - gam))
            liquid = np.maximum(typed, np.minimum(plain_l, s64))
            ice = (clamp(c[19], 0.0, 20.0) if c[19] > 0 else 1.0) * s64
            h_ice = c[18] if c[18] > 0 else P.OPTICAL_ICE_DEFAULT_M
            ice_w = np.clip((h64 - h_ice + P.OPTICAL_ICE_BLEND_M) / P.OPTICAL_ICE_BLEND_M, 0, 1)
        # (against the shader's ramp, checked above: sharpening by up to 9 amplifies its rounding)
        ramp_got = got(ramp0).astype(np.float64)
        blend = liquid + ice_w * (ice - liquid)
        if c[16] <= 0 or c0 <= 0:
            ref, scale = ramp_got * blend, 0.0
        else:  # (one density at every distance)
            ref, scale = density_mix(ramp_got, s64, np.minimum(blend, cap), dist)
        floor = np.maximum(1e-5, 1e-3 * np.maximum(np.abs(ramp_got * liquid), scale))
        err = np.abs(got(opt["prod"]).astype(np.float64) - ref) / np.maximum(np.abs(ref), floor)
        e = float(np.nan_to_num(err, nan=np.inf).max())
        worst = max(worst, float(np.percentile(err, 99.9)))
        if e > 1e-4:
            failures.append(f"{tag} {opt['prod']}: typed optical thickness rel. error max {e:.1e}")
        if gate is None:
            continue
        # off the gate: as without types (thickness 1, base 0, MSFS's sharpening, no puffs) ...
        cbs_t = {"b1 space50": cloud, "b0 space50": mod}
        shut_seeds = {**seeds, "%mod.tyg.on": np.zeros(N, bool)}
        shut = Evaluator(patched, cbs_t, shut_seeds, sampler=fine_sampler, buffer=words)
        for name, want in (("%mod.ty.T", 1.0), ("%mod.ty.m", 0.0), ("%mod.ty.pf", 1.0), ("%mod.ty.pf1", 1.0)):
            if f"  {name} = phi " in patched and not np.all(shut(name) == want):
                failures.append(f"{tag} {name}: off the gate not {want:g}")
        if not np.all(shut("%mod.ty.ce") == shut("%mod.ce")):  # (%mod.ce: one value, the cbuffer's)
            failures.append(f"{tag} %mod.ty.ce: off the gate not MSFS's sharpening")
        # ... and where the view ramp is 0 (all of off the gate) the density is the same either way
        # (near the camera the softened ramp is 0 only (1 + (NEAR_EDGE_SOFT - 1) w) times farther out)
        xz = (rng.uniform(-3.0, -0.51, N) * (1 + (P.NEAR_EDGE_SOFT - 1) * near_w)).astype(F)
        zero = {edges["ramps"][0][0]: xz, edges["depth"]: (xz * q * step).astype(F)}
        on_z = Evaluator(patched, cbs_t, {**seeds, **zero}, sampler=fine_sampler, buffer=words)
        off_z = Evaluator(patched, cbs_t, {**shut_seeds, **zero}, sampler=fine_sampler, buffer=words)
        if not np.array_equal(on_z(opt["prod"]), off_z(opt["prod"])):
            failures.append(f"{tag} {opt['prod']}: where the ramp is 0, the density differs off the gate")
        # the gate: the coarse value S above -max(-lo, c step), or near the cirrus band, with the types on
        gseeds = {k: x for k, x in seeds.items() if k != "%mod.tyg.on"}
        S = rng.uniform(-0.2, 0.1, N).astype(F)
        gseeds.update({gate[4]: S, "%mod.tyg.a0": np.full(N, 12000.0, F)})
        if band_h:
            gseeds[band_h[1]] = height
        ge = Evaluator(patched, cbs_t, gseeds, sampler=fine_sampler, buffer=words)
        t32 = np.maximum((step * F(gc)).astype(F), F(neglo))
        want = S > -t32
        if band_h:
            al = np.where(ge("%mod.ci.on"), ge("%mod.ci.alt"), F(12000.0))
            want |= (height > al - 600) & (height < al + 450)
        want &= np.asarray(ge("%mod.ty.on"), bool)
        clear = np.abs(S + t32) > 1e-6
        if not np.array_equal(np.asarray(ge("%mod.tyg.on"), bool)[clear], want[clear]):
            failures.append(f"{tag} %mod.tyg.on: the gate isn't S > -max(-lo, c step) or the band")
    worst_shadow = check_shadow(patched, dir_names, light_names, t_name, ms["s"], failures)
    worst_shadow = max(worst_shadow, check_shadow_map(patched, dir_names, light_names, t_name, ms["s"], failures))
    check_shadow_reach(patched, dir_names, light_names, t_name, ms["s"], failures)
    check_light_volume(stock, patched, failures)
    worst_untile = check_untile(stock, patched, failures)
    print(f"{'FAIL' if failures else 'PASS'} {crc}: {len(blends)} phase blend(s), sun phase {ms['blend']}, "
          f"{len(softs)} soft transmittance(s), {len(edges['ramps'])} edge ramp(s); "
          f"worst p99.9 rel. error {worst:.1e}; shadow max abs. error {worst_shadow:.1e}; "
          f"untiling max error {worst_untile:.2f} m")
    check_tilt_view(stock, patched, failures)
    check_plane_light(stock, patched, failures)
    check_lean_set(stock, patched, failures)
    return failures


def check_near_edge_constants() -> list:
    """The softer near-camera edges (P.NEAR_EDGE_*, with the clouds' density off) against what they are for: full
    over all the lamps light (P.LAMP_S_END), gone within a kilometre, 3 to 6 times MSFS's width (softer than C8 = 2
    sharpens it; wider, small cloud near the aircraft would thin out)."""
    a, b = P.NEAR_EDGE_M
    problems = []
    if not P.LAMP_S_END <= a < b <= 1000.0:
        problems.append(f"NEAR_EDGE_M {P.NEAR_EDGE_M}: not full over the lamps' {P.LAMP_S_END:g} m and gone within "
                        f"a kilometre")
    if not 3.0 <= P.NEAR_EDGE_SOFT <= 6.0:
        problems.append(f"NEAR_EDGE_SOFT {P.NEAR_EDGE_SOFT:g}: not 3-6 times MSFS's width")
    return problems


def main():
    dxc = P.find_dxc()
    rows = [r for r in csv.DictReader(open(ROOT / "extracted" / "index.csv"))
            if r["entry"] == "ch_volumetric_clouds_render"]
    wanted = set(sys.argv[1:])
    failed = 0
    for p in check_near_edge_constants():
        print("FAIL", p)
        failed += 1
    for row in rows:
        crc = Path(row["path"]).name.split(".")[0]
        if wanted and crc not in wanted:
            continue
        try:
            problems = check(crc, P.disassemble(ROOT / "extracted" / row["path"], dxc))
        except P.PatchError as e:
            print(f"FAIL {crc}: not patched: {e}")
            problems = [str(e)]
        for p in problems[:8]:
            print("   ", p)
        failed += bool(problems)
        sys.stdout.flush()
    if failed:
        raise SystemExit(f"{failed} shader(s) failed")


if __name__ == "__main__":
    main()
