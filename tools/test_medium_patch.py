"""Check patch_dxil.patch_medium on the shaders it patches.

    python tools/test_medium_patch.py                    # every "medium" target in the manifest
    python tools/test_medium_patch.py ch_sky 0xbc54738a  # one entry, optionally some variants

For each march site the patcher found, evaluates the patched IR's medium
values (Mie density, the scattering and extinction products, the HG phases)
with a small float32 interpreter, from random march segments, and compares:
  - with model mix T0 = 0: bit-identical to the stock IR's values;
  - otherwise: with an independent float64 version of our medium model,
    computed from the same segment;
  - in the passes with the haze field: with the field's DebugCapture bits and
    a station table (FIELD_STATIONS), with the same model at each sample's
    haze, weighted from the stations in float64; with the bits and no station
    counting, as without the field;
  - the march and LUT changes (check_lut_sampling): the quadratic segments,
    the multiple-scattering LUT's quadratic rows and their lookups, against
    their formulas, and stock with T0 = 0.
The segment (origin, direction, t0, t1) and the ozone tent are the
interpreter's inputs; everything between them and the checked values is the
shader's own code, so a wrong match (another value, another segment) fails.
"""

import csv
import json
import re
import struct
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402

F = np.float32
SAMPLES = 4096
# SkyAtmosphere constants as captured in flight.
ATMO = np.array([
    [0.00229099998, 0.00154056761, 0, 0],
    [0.00656580459, 0.0122912563, 0.0294129997, 0.8],
    [0.008, 0.008, 0.008, 6360],
    [0.008444, 0.008444, 0.008444, 6460],
    [0.000444, 0.000444, 0.000444, -0.5],
    [0.045186203, 0.187820762, 0.456411064, -0.125],
    [25, -0.666666687, 0.0666666701, 1],
    [2.66666675, -0.0666666701, 4, 14],
    [100, 40449600, 41731600, 1132.25439],
    [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]], dtype=np.float64)

# T0..T11, then the ozone scale (ModParams header word 3; 0 = 1); T0 = 0 is the stock check.
TUNABLE_SETS = [
    [0, 1.5, 0.15, 4, 0.6, 2.5, 0.05, 0.1, 1, 0.66, 1.3, 1, 1.4],
    [1, 1.5, 0.15, 4, 0.6, 2.5, 0.05, 0.1, 1, 0.66, 1.3, 1, 0.0],
    [1, 5.4, 0.3, 12, 1.2, 3.0, 0.4, 0.3, 0, 0.0, 0.3, 1, 1.0],
    [0.4, 0.8, 0.05, 2, 0.1, 1.5, 0.0, 0.0, 0.5, 0.75, 2.0, 0, 0.8],
    [1, 1.5, 0.15, 4, 0.6, 2.5, 0.05, 0.1, 1, 0.66, 1.3, 1, 1.45],
]


# The haze field's test: MSFS's planet rows from a capture near EKCH (world -> unit sphere, the
# camera's direction in .w) and stations at world offsets (km east-ish, km north-ish) with their
# weight and haze rows (T1, T3, T4, T5, T6, T10, counts); one with weight 0 and one with counts 0
# (no visibility in its METAR) must not count.
PLANET_ROWS = np.array([(1.308447e-07, 8.637934e-08, -5.639204e-12, 0.5522037),
                        (-1.279492e-08, 1.937121e-08, -1.550573e-07, 0.1238358),
                        (-8.600219e-08, 1.302749e-07, 2.337183e-08, 0.8272431)])
FIELD_STATIONS = [((0.0, 0.0), 1.0, (1.2, 6.0, 0.6, 2.5, 0.05, 1.3, 1.0)),
                  ((40.0, 10.0), 1.0, (2.4, 14.0, 1.2, 4.0, 0.35, 0.3, 1.0)),
                  ((-30.0, 55.0), 0.4, (0.7, 2.0, 0.3, 2.0, 0.0, 2.0, 1.0)),
                  ((65.0, -70.0), 1.0, (1.8, 30.0, 1.5, 3.0, 0.5, 0.2, 1.0)),
                  ((5.0, 5.0), 0.0, (9.0, 99.0, 9.0, 9.0, 9.0, 9.0, 1.0)),
                  ((-10.0, -8.0), 1.0, (9.0, 99.0, 9.0, 9.0, 9.0, 9.0, 0.0))]
FIELD_FLAGS = P.DEBUG_BUFFER_16MB | P.DEBUG_HAZE_FIELD


def field_buffer(stations):
    """The debug buffer (float32 words) with the station table's rows the field reads."""
    words = np.zeros((P.HAZE_ROWS + P.HAZE_ROW_BYTES * P.ANCHOR_STATIONS) // 4, F)
    for i, ((x, z), w, haze) in enumerate(stations):
        s = PLANET_ROWS[:, :3] @ np.array([x * 1000.0, 0.0, z * 1000.0]) + PLANET_ROWS[:, 3]
        o = (P.ANCHOR_TABLE + 16 + 16 * i) // 4
        words[o:o + 4] = (*(s / np.linalg.norm(s)), w)
        o = (P.HAZE_ROWS + P.HAZE_ROW_BYTES * i) // 4
        words[o:o + 7] = haze
    return words


def field_reference(d, tmid, words):
    """The stations' haze at each sample, float64: (T1, T3, T4, T5, T6, T10) arrays, and whether
    any station counts there."""
    p = (d * (tmid * 1000.0)[:, None]) @ PLANET_ROWS[:, :3].T + PLANET_ROWS[:, 3]
    p /= np.linalg.norm(p, axis=1, keepdims=True)
    soft = (P.HAZE_IDW_KM * 1000.0 / P.EARTH_RADIUS_M) ** 2
    acc, total = np.zeros((len(p), 6)), np.zeros(len(p))
    for i in range(P.ANCHOR_STATIONS):
        o = (P.ANCHOR_TABLE + 16 + 16 * i) // 4
        s, w = words[o:o + 3].astype(np.float64), float(words[o + 3])
        o = (P.HAZE_ROWS + P.HAZE_ROW_BYTES * i) // 4
        b = w * float(words[o + 6]) / (np.sum((p - s) ** 2, axis=1) + soft)
        acc += b[:, None] * words[o:o + 6].astype(np.float64)
        total += b
    return acc / np.where(total > 0, total, 1.0)[:, None], total > 0


# Error floors: the boundary layer's integral above its top cancels to ~1e-7
# (float32 near T3 * T1); absolute errors that small don't matter.
FLOOR = {"mie": 1e-5, "mies": 1e-7, "ray": 1e-7, "ozo": 1e-7, "ext": 1e-7, "phase": 1e-6}


class Leaf(Exception):
    pass


def literal(tok: str):
    if tok.startswith("0x"):
        return F(struct.unpack("<d", struct.pack("<Q", int(tok, 16)))[0])
    return F(float(tok))


class Evaluator:
    """Evaluates values of an IR text on demand (memoised), float32 arrays."""

    def __init__(self, text: str, cbuffers: dict, seeds: dict, texture=None, buffer=None, sampler=None,
                 dxil_minmax: bool = False, gather=None):
        # dxil_minmax: FMin and FMax as DXIL has them, a NaN operand loses (else NaN wins, as numpy's)
        self.minmax = (np.fmax, np.fmin) if dxil_minmax else (np.maximum, np.minimum)
        self.rhs = {}
        for line in text.splitlines():
            if m := re.match(r"^\s+(%[\w.]+) = (.*?)(\s+;.*)?$", line):
                self.rhs[m[1]] = m[2]
        # our guarded blocks (patch_dxil.guard_block): their join phis take the branch's condition
        self.branches = dict((m[2], m[1]) for m in re.finditer(r"br i1 (%[\w.]+), label (%mod\.[\w.]+\.go), ", text))
        self.cbuffers = cbuffers  # "b<n> space<s>" or size in bytes -> array [regs, 4]
        self.env = dict(seeds)
        # optional mocks: texture(x, y, slice) -> float4 rows (textureLoad), and
        # the debug buffer as float32 words (rawBufferLoad; 0 outside)
        self.texture = texture
        self.buffer = buffer
        self.sampler = sampler  # sampler(u, v) -> float4 rows (sampleLevel of 2D textures)
        self.gather = gather  # gather(u, v, third or None, channel) -> the 4 texels' rows (textureGather)

    def pick(self, cond_tok, a_tok, b_tok, value):
        """select(cond, a, b). Where the condition is the same in every lane and the side not taken holds a value
        the test doesn't seed (a probe turn's point in a real turn of the cloud march), the side taken alone."""
        cond = np.asarray(self(cond_tok) if cond_tok.startswith("%") else cond_tok == "true")
        if not cond.any() or cond.all():
            try:
                value(b_tok if cond.all() else a_tok)
            except Leaf:
                return value(a_tok if cond.all() else b_tok)
        return np.where(cond, value(a_tok), value(b_tok))

    def ival(self, tok):
        if tok.startswith("%"):
            return self(tok)
        if tok == "undef":  # (a 2D texture's unused coordinate)
            return np.int64(0)
        return np.int64(int(tok))

    def integer(self, rhs):
        """i32 arithmetic, casts, texture and raw-buffer loads; None if not one."""
        iv = self.ival
        if m := re.match(r"(add|sub|mul|and|or|xor|shl|lshr|udiv|urem)(?: nuw)?(?: nsw)? i32 (\S+), (\S+)", rhs):
            a, b = np.asarray(iv(m[2]), np.int64), np.asarray(iv(m[3]), np.int64)
            out = {"add": lambda: a + b, "sub": lambda: a - b, "mul": lambda: a * b, "and": lambda: a & b,
                   "or": lambda: a | b, "xor": lambda: a ^ b, "shl": lambda: a << b,
                   "lshr": lambda: (a & 0xFFFFFFFF) >> b, "udiv": lambda: a // b, "urem": lambda: a % b}[m[1]]()
            out = out & 0xFFFFFFFF
            return np.where(out >= 2 ** 31, out - 2 ** 32, out).astype(np.int64)
        if m := re.match(r"icmp (\w+) i32 (\S+), (\S+)", rhs):
            a, b = np.asarray(iv(m[2]), np.int64), np.asarray(iv(m[3]), np.int64)
            ua, ub = a & 0xFFFFFFFF, b & 0xFFFFFFFF
            return {"eq": a == b, "ne": a != b, "ult": ua < ub, "ule": ua <= ub, "ugt": ua > ub, "uge": ua >= ub,
                    "slt": a < b, "sle": a <= b, "sgt": a > b, "sge": a >= b}[m[1]]
        if (m := re.match(r"phi i32 \[ (\S+), (%mod\.[\w.]+\.go) \], \[ (\S+), %[\w.]+ \]$", rhs))                 and m[2] in self.branches:  # (a guarded block's integer out of its join)
            return np.asarray(self.pick(self.branches[m[2]], m[1], m[3], iv)).astype(np.int64)
        if m := re.match(r"zext i1 (\S+) to i32", rhs):
            return np.asarray(self(m[1])).astype(np.int64)
        if m := re.match(r"select i1 (\S+), i32 (\S+), i32 (\S+)", rhs):
            return np.asarray(self.pick(m[1], m[2], m[3], iv)).astype(np.int64)
        if m := re.match(r"xor i1 (\S+), true", rhs):
            return np.logical_not(self(m[1]))
        if m := re.match(r"bitcast float (\S+) to i32", rhs):
            return np.asarray(self.val(m[1]), np.float32).view(np.int32).astype(np.int64)
        if m := re.match(r"bitcast i32 (\S+) to float", rhs):
            return np.asarray(iv(m[1]), np.int64).astype(np.int32).view(np.float32)
        if m := re.match(r"fptosi float (\S+) to i32", rhs):
            with np.errstate(all="ignore"):
                return np.nan_to_num(np.trunc(self.val(m[1])), nan=0, posinf=2 ** 31 - 1,
                                     neginf=-2 ** 31).astype(np.int64)
        if m := re.match(r"fptoui float (\S+) to i32", rhs):
            with np.errstate(all="ignore"):
                return np.clip(np.nan_to_num(np.trunc(self.val(m[1])), nan=0, posinf=2 ** 32 - 1, neginf=0),
                               0, 2 ** 32 - 1).astype(np.int64)
        if m := re.match(r"(?:uitofp|sitofp) i32 (\S+) to float", rhs):
            return np.asarray(iv(m[1])).astype(F)
        if m := re.match(r"call i32 @dx\.op\.legacyF32ToF16\(i32 130, float (\S+)\)", rhs):
            with np.errstate(all="ignore"):
                return np.asarray(self.val(m[1]), F).astype(np.float16).view(np.uint16).astype(np.int64)
        if m := re.match(r"call float @dx\.op\.legacyF16ToF32\(i32 131, i32 (\S+)\)", rhs):
            return (np.asarray(iv(m[1]), np.int64) & 0xFFFF).astype(np.uint16).view(np.float16).astype(F)
        if re.match(r"call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle \S+, "
                    r"%dx\.types\.ResourceProperties \{ i32 (7|4107),", rhs):
            return "resource"
        if m := re.match(r"call %dx\.types\.ResRet\.f32 @dx\.op\.textureLoad\.f32\(i32 66, %dx\.types\.Handle \S+, "
                         r"i32 0, i32 (\S+), i32 (\S+), i32 (\S+),", rhs):
            return self.texture(iv(m[1]), iv(m[2]), iv(m[3]))
        if m := re.match(r"call %dx\.types\.ResRet\.f32 @dx\.op\.rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle \S+, "
                         r"i32 (\S+), i32 undef, i8 \d+, i32 4\)", rhs):
            addr = np.asarray(iv(m[1]), np.int64)
            words = np.asarray(self.buffer if self.buffer is not None else np.zeros(1, F), F)
            idx = addr[..., None] // 4 + np.arange(4)
            ok = (idx >= 0) & (idx < len(words))
            return np.where(ok, words[np.clip(idx, 0, len(words) - 1)], 0).astype(F)
        if m := re.match(r"call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle \S+, "
                         r"%dx\.types\.Handle \S+, float (\S+), float (\S+), float undef,", rhs):
            return np.asarray(self.sampler(self.val(m[1]), self.val(m[2])), F)
        if m := re.match(r"call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle \S+, "
                         r"%dx\.types\.Handle \S+, float (\S+), float (\S+), float (\S+), float undef,", rhs):
            return np.asarray(self.sampler(self.val(m[1]), self.val(m[2]), self.val(m[3])), F)
        if self.gather is not None and (m := re.match(
                r"call %dx\.types\.ResRet\.f32 @dx\.op\.textureGather\.f32\(i32 73, %dx\.types\.Handle \S+, "
                r"%dx\.types\.Handle \S+, float (\S+), float (\S+), float (\S+), float undef, i32 \S+, i32 \S+, "
                r"i32 (\d+)\)", rhs)):
            third = None if m[3] == "undef" else self.val(m[3])
            return np.asarray(self.gather(self.val(m[1]), self.val(m[2]), third, int(m[4])), F)
        if m := re.match(r"call float @dx\.op\.dot2\.f32\(i32 54, float (\S+), float (\S+), float (\S+), float (\S+)\)", rhs):
            return (self.val(m[1]) * self.val(m[3]) + self.val(m[2]) * self.val(m[4])).astype(F)
        if m := re.match(r"extractvalue %dx\.types\.ResRet\.f32 (\S+), (\d)", rhs):
            return self(m[1])[..., int(m[2])]
        return None

    def val(self, tok):
        return self(tok) if tok.startswith("%") else literal(tok)

    def __call__(self, name):
        if name in self.env:
            return self.env[name]
        rhs = self.rhs[name]
        v = self.val
        if m := re.match(r"call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle (\S+), "
                         r"%dx\.types\.ResourceProperties \{ i32 13, i32 (\d+) \}\)", rhs):
            # a cbuffer: by binding ("b1 space50") if given one, else by size in bytes
            bind = re.match(r"call %dx\.types\.Handle @dx\.op\.createHandleFromBinding\(i32 217, "
                            r"%dx\.types\.ResBind \{ i32 (\d+), i32 \d+, i32 (\d+), i8 2 \}", self.rhs.get(m[1], ""))
            key = f"b{bind[1]} space{bind[2]}" if bind else None
            out = key if key in self.cbuffers else int(m[2])
        elif m := re.match(r"call %dx\.types\.CBufRet\.f32 @dx\.op\.cbufferLoadLegacy\.f32\(i32 59, "
                           r"%dx\.types\.Handle (\S+), i32 (\S+)\)", rhs):
            size = self(m[1])
            if size not in self.cbuffers:
                raise Leaf(f"{name}: cbuffer of {size} bytes")
            reg = np.asarray(self.ival(m[2]))  # constant, or computed (one value for all lanes)
            if reg.ndim and np.unique(reg).size != 1:
                raise Leaf(f"{name}: cbuffer register varies across lanes")
            # (an index computed from random test constants wraps: stock and patched read alike)
            out = self.cbuffers[size][int(reg.ravel()[0]) % len(self.cbuffers[size])].astype(F)
        elif m := re.match(r"extractvalue %dx\.types\.CBufRet\.f32 (\S+), (\d)", rhs):
            out = self(m[1])[..., int(m[2])]
        elif m := re.match(r"(fmul|fadd|fsub|fdiv)(?: fast)? float (\S+), (\S+)", rhs):
            a, b = v(m[2]), v(m[3])
            with np.errstate(all="ignore"):
                out = {"fmul": a * b, "fadd": a + b, "fsub": a - b, "fdiv": a / b}[m[1]]
        elif m := re.match(r"call float @dx\.op\.unary\.f32\(i32 (\d+), float (\S+)\)", rhs):
            a = v(m[2])
            with np.errstate(all="ignore"):
                out = {"6": np.abs, "7": lambda x: np.clip(x, 0, 1), "12": np.cos, "13": np.sin, "21": np.exp2, "23": np.log2,
                       "24": np.sqrt, "25": lambda x: 1 / np.sqrt(x), "27": np.floor, "22": lambda x: x - np.floor(x),
                       "26": np.rint, "28": np.ceil, "29": np.trunc}[m[1]](a)
        elif m := re.match(r"call float @dx\.op\.waveReadLaneFirst\.f32\(i32 118, float (\S+)\)", rhs):
            # (patch_dxil's Emitter.uniform: only for values the same in every thread, which the GPU's first lane
            # then gives every thread; here every lane must agree)
            out = np.asarray(v(m[1]))
            if out.ndim and np.unique(out[~np.isnan(out)]).size > 1:
                raise ValueError(f"{name}: WaveReadLaneFirst of a value that varies across lanes")
        elif m := re.match(r"call float @dx\.op\.binary\.f32\(i32 (35|36), float (\S+), float (\S+)\)", rhs):
            out = (self.minmax[0] if m[1] == "35" else self.minmax[1])(v(m[2]), v(m[3]))
        elif m := re.match(r"call float @dx\.op\.tertiary\.f32\(i32 46, float (\S+), float (\S+), float (\S+)\)", rhs):
            out = v(m[1]) * v(m[2]) + v(m[3])
        elif m := re.match(r"call float @dx\.op\.dot3\.f32\(i32 55, " + ", ".join([r"float (\S+)"] * 6) + r"\)", rhs):
            out = v(m[1]) * v(m[4]) + v(m[2]) * v(m[5]) + v(m[3]) * v(m[6])
        elif m := re.match(r"fcmp(?: fast)? (\w+) float (\S+), (\S+)", rhs):
            a, b = v(m[2]), v(m[3])
            out = {"olt": a < b, "ole": a <= b, "ogt": a > b, "oge": a >= b, "oeq": a == b,
                   "une": a != b, "ult": ~(a >= b), "ugt": ~(a <= b),
                   "uno": np.isnan(a) | np.isnan(b), "ord": ~(np.isnan(a) | np.isnan(b))}[m[1]]
        elif m := re.match(r"select i1 (\S+), float (\S+), float (\S+)", rhs):
            out = self.pick(m[1], m[2], m[3], v)
        elif (m := re.match(r"phi float \[ (\S+), (%mod\.[\w.]+\.go) \], \[ (\S+), %[\w.]+ \]$", rhs))                 and m[2] in self.branches:
            out = self.pick(self.branches[m[2]], m[1], m[3], v)
        elif m := re.match(r"(and|or) i1 (\S+), (\S+)", rhs):
            out = np.logical_and(v(m[2]), v(m[3])) if m[1] == "and" else np.logical_or(v(m[2]), v(m[3]))
        elif (out := self.integer(rhs)) is not None:
            self.env[name] = out
            return out
        else:
            raise Leaf(f"{name} = {rhs[:100]}")
        if not isinstance(out, (int, str, np.ndarray)):
            out = np.asarray(out)
        if isinstance(out, np.ndarray) and out.dtype != bool:
            out = out.astype(F)
        self.env[name] = out
        return out


# ---------------------------------------------------------------- reference (float64, our medium model)

def reference(t, h0, h1, h, cos_theta, atmo):
    mix = np.clip(t[0], 0, 1)
    top, edge, haze = t[1], max(t[2], 0.001), t[3]
    ft, fts, brown = t[4], np.maximum(t[5], 0.001), t[6]
    w, refsky = np.clip(t[7], 0, 1), np.clip(t[8], 0, 1)
    g_ours, ang = np.clip(t[9], 0, 0.95), np.clip(t[10], 0, 3)
    c = atmo

    def bl_density(x):
        return haze / (1 + np.exp((x - top) / edge))

    def bl_integral(x):
        y = (x - top) / edge
        return haze * (x - edge * (np.maximum(y, 0) + np.log1p(np.exp(-np.abs(y)))))

    dh = h1 - h0
    with np.errstate(all="ignore"):
        bl = np.where(np.abs(dh) > 0.01, (bl_integral(h1) - bl_integral(h0)) / np.where(dh == 0, 1, dh),
                      bl_density(h))
    stock_mie = np.exp(c[4, 3] * h)
    dens_mie = stock_mie if mix <= 0 else stock_mie + (bl + ft * np.exp(-h / fts) - stock_mie) * mix
    dens_ray = np.exp(h * c[5, 3])
    reference_mix = mix * refsky
    ozone_scale = t[12] if t[12] > 0 else 1.0
    spectral = [(np.exp2(ang * P.AEROSOL_SPECTRAL_LOG2[k]) - 1) * mix + 1 for k in range(3)]
    out = {"mie": dens_mie}
    for k in range(3):
        rayleigh = c[1, k] + (P.REFERENCE_RAYLEIGH[k] - c[1, k]) * reference_mix
        ozone = c[0, k] + (P.REFERENCE_OZONE[k] * ozone_scale - c[0, k]) * reference_mix
        tent = np.where(h < c[6, 0], c[6, 2] * h + c[6, 1], c[7, 1] * h + c[7, 0])
        out[f"ray{k}"] = dens_ray * rayleigh
        out[f"mies{k}"] = dens_mie * c[2, k] * spectral[k]
        out[f"ozo{k}"] = np.clip(tent, 0, 1) * ozone
        out[f"ext{k}"] = (dens_mie * c[3, k] * spectral[k] + out[f"ray{k}"] + out[f"ozo{k}"]
                          + mix * brown * bl * c[2, 1] * P.BROWN_HAZE_TINT[k])

    def hg(g, x):
        d = 1 + g * g - 2 * g * x
        return (1 - g * g) / (4 * np.pi * d * np.sqrt(d))

    g_stock = c[1, 3]
    if mix <= 0:
        out["phase"] = hg(g_stock, cos_theta)
    else:
        g = (g_ours - g_stock) * mix + g_stock if g_ours > 0 else g_stock
        fwd = hg(g, cos_theta)
        out["phase"] = (hg(P.BACKSCATTER_G, cos_theta) - fwd) * (mix * w) + fwd
    return out


def segments(rng, n, radius, o_free=(0, 1, 2), d_free=(0, 1, 2)):
    """Random march segments around the planet: origin, direction, t0, t1, heights.
    o_free, d_free: the components the shader's origin and direction have (the
    LUT passes march from a point on an axis, in a plane: the others are 0)."""
    up = rng.normal(size=(n, 3))
    up[:, [k for k in range(3) if k not in o_free]] = 0.0
    up /= np.linalg.norm(up, axis=1, keepdims=True)
    side = rng.normal(size=(n, 3))
    side[:, [k for k in range(3) if k not in d_free]] = 0.0
    side -= np.sum(side * up, axis=1, keepdims=True) * up
    side /= np.linalg.norm(side, axis=1, keepdims=True)
    cam = rng.uniform(0.0, 12.0, n)
    elev = np.radians(rng.uniform(-30, 30, n))
    level = rng.random(n) < 0.1  # nearly level, short segments: the midpoint fallback
    elev[level] = np.radians(rng.uniform(-0.01, 0.01, level.sum()))
    origin = up * (radius + cam)[:, None]
    direction = np.cos(elev)[:, None] * side + np.sin(elev)[:, None] * up
    t0 = rng.uniform(0, 60, n)
    t1 = t0 + np.where(level, rng.uniform(0.001, 0.5, n), rng.uniform(0.01, 40, n))
    t0[level] = 0.0
    t1[level] = rng.uniform(0.001, 0.5, level.sum())
    return origin.astype(F), direction.astype(F), t0.astype(F), t1.astype(F)


def check(entry: str, crc: str, stock: str, rng, args: dict) -> list[str]:
    ir = P.Ir(stock)
    sites, phases = P.find_medium(ir, args.get("no_phase", False))
    patched, summary = P.patch_medium(stock, **args)
    failures = []
    worst = 0.0
    radius = F(ATMO[2, 3])
    glob = np.zeros((300, 4))
    glob[110:113] = PLANET_ROWS
    # the haze field: off (no DebugCapture bits), on with stations, on with none counting
    scenarios = [None] + (["field", "empty"] if args.get("field") else [])
    empty = [(xz, 0.0, haze) for xz, _, haze in FIELD_STATIONS]
    for tun, scenario in ((tun, sc) for tun in TUNABLE_SETS for sc in scenarios):
        mod = np.zeros((4, 4))
        mod[1:4] = np.array(tun[:12], dtype=np.float64).reshape(3, 4)
        mod[0, 3] = tun[12]
        words = None
        if scenario:
            mod[0, 0] = struct.unpack("<f", struct.pack("<I", FIELD_FLAGS))[0]
            words = field_buffer(FIELD_STATIONS if scenario == "field" else empty)
        cbs = {208: ATMO, 64: mod, 4800: glob}
        for s, site in enumerate(sites):
            t0n, t1n, origin, direction, _ = site["segment"]
            # (components the shader folded away, or that are literally 0, stay 0)
            o_free = [k for k in range(3) if isinstance(origin[k], str)]
            d_free = [k for k in range(3) if isinstance(direction[k], str)]
            o, d, t0, t1 = segments(rng, SAMPLES, radius, o_free, d_free)
            seeds = {t0n: t0, t1n: t1}
            if "%mod.q.t0 = " in patched:  # (quadratic: the segment the medium sees, checked in check_lut_sampling)
                seeds.update({"%mod.q.t0": t0, "%mod.q.t1": t1})
            for k in range(3):
                if isinstance(origin[k], str):
                    seeds[origin[k]] = o[:, k]
                if isinstance(direction[k], str):
                    seeds[direction[k]] = d[:, k]
            o64, d64 = o.astype(np.float64), d.astype(np.float64)

            def height(t):
                return np.linalg.norm(o64 + t.astype(np.float64)[:, None] * d64, axis=1) - ATMO[2, 3]
            exact = {"h": height((t0.astype(np.float64) + t1) * 0.5), "h0": height(t0), "h1": height(t1)}
            # The shader's heights (|p| - R in float32, ~1e-3 km off near R = 6360
            # km) feed the reference, so that only the maths after them is compared;
            # they're checked against the exact heights separately.
            bl_heights = re.findall(rf"^\s+%mod\.s{s}a\d+ = fsub fast float (%[\w.]+), %mod\.(?:hz{s}\.)?T1$",
                                    patched, re.M)
            need_names = {"h": site["h"], "h0": bl_heights[0], "h1": bl_heights[1]}
            # The ozone tent's branches join in a phi: seed it from the shader's height.
            ozo_in = ir.unary[site["ozo"]][1]
            if P.PHI.match(ir.lines[ir.defs[ozo_in]]):
                h = Evaluator(stock, cbs, seeds)(site["h"]).astype(np.float64)
                seeds[ozo_in] = np.where(h < ATMO[6, 0], ATMO[6, 2] * h + ATMO[6, 1],
                                         ATMO[7, 1] * h + ATMO[7, 0]).astype(F)
            cos_theta = rng.uniform(-1, 1, SAMPLES).astype(F)
            for name, cos, _ in phases:
                seeds[cos] = cos_theta
            names = {"mie": site["mie"]}
            for k in range(3):
                names[f"ray{k}"] = site["ray_p"][k][0]
                if site["mie_scat_p"]:  # (none in an extinction-only pass)
                    names[f"mies{k}"] = site["mie_scat_p"][k][0]
                names[f"ozo{k}"] = site["ozo_p"][k][0]
                names[f"ext{k}"] = site["ext"][k]
            try:
                got = Evaluator(patched, cbs, seeds, buffer=words)
                values = {key: got(n) for key, n in names.items()}
                values.update({f"phase{p}": got(n) for p, (n, _, _) in enumerate(phases)})
                if tun[0] <= 0:
                    want = Evaluator(stock, cbs, seeds)
                    for key, n in names.items():
                        if not np.array_equal(values[key], want(n), equal_nan=True):
                            failures.append(f"site {s} {key}: T0 = 0 differs from stock")
                    for p, (n, _, _) in enumerate(phases):
                        if not np.array_equal(values[f"phase{p}"], want(n)):
                            failures.append(f"phase {p}: T0 = 0 differs from stock")
                heights = {key: got(n).astype(np.float64) for key, n in need_names.items()}
                at = list(tun)  # the tunables at each sample: the stations' haze where the field counts
                if scenario == "field" and tun[0] > 0:
                    haze, counts = field_reference(d64, (t0.astype(np.float64) + t1) * 0.5, words)
                    if not counts.all():
                        failures.append(f"site {s}: the test's stations don't count at every sample")
                    for k, index in enumerate((1, 3, 4, 5, 6, 10)):
                        at[index] = haze[:, k]
                for key, value in heights.items():
                    off = float(np.abs(value - exact[key]).max())
                    if off > 2e-3:
                        failures.append(f"site {s} {key}: {off:.1e} km from the segment's exact height")
                ref = reference(at, heights["h0"], heights["h1"], heights["h"], cos_theta.astype(np.float64), ATMO)
                for key, value in values.items():
                    r = ref["phase" if key.startswith("phase") else key]
                    err = np.abs(value - r) / (np.abs(r) + FLOOR[key.rstrip("0123456789")])
                    e = float(np.percentile(err, 99.9))
                    worst = max(worst, e)
                    # float32: log(1 + e^-|x|) keeps ~1e-7 absolute, which is up to
                    # ~3e-4 of the density in thin segments above the layer's top.
                    # A wrong match is off by O(1).
                    if e > 5e-4 or float(err.max()) > 2e-3:
                        i = int(np.argmax(err))
                        failures.append(f"site {s} {key} T={tun[:4]} {scenario or 'no field'}: rel. error p99.9 "
                                        f"{e:.2e}, max {err.max():.2e} "
                                        f"(h0 {heights['h0'][i]:.4f} h1 {heights['h1'][i]:.4f}: "
                                        f"{float(value[i]):.6e} vs {float(r[i]):.6e})")
            except Leaf as e:
                failures.append(f"site {s}: interpreter reached an input it doesn't know: {e}")
    failures += check_lut_sampling(patched, args, rng)
    status = "FAIL" if failures else "PASS"
    print(f"{status} {entry} {crc}: {summary}; worst p99.9 rel. error {worst:.1e}")
    return failures


def check_lut_sampling(patched: str, args: dict, rng) -> list[str]:
    """patch_medium's quadratic and ms_rows edits, from their own inputs, with T0 = 1 (the
    formulas) and T0 = 0 (stock)."""
    failures = []
    n = 2048
    for t0_on in (1.0, 0.0):
        mod = np.zeros((4, 4))
        mod[1, 0] = t0_on
        cbs = {208: ATMO, 64: mod, 4800: np.zeros((300, 4))}
        H, R = float(ATMO[8, 0]), float(ATMO[2, 3])
        if args.get("quadratic"):
            u0 = re.search(r"%mod\.q\.u0 = fmul fast float (%[\w.]+), (\S+)$", patched, re.M)
            tmax = re.search(r"%mod\.q\.a1 = call float @dx\.op\.binary\.f32\(i32 36, float %mod\.q\.b1, float (%[\w.]+)\)",
                             patched)[1]
            k = float(P.literal_value(u0[2]))
            steps = round(1 / k)
            s_ = rng.integers(0, steps, n).astype(F)
            tm = rng.uniform(1.0, 1200.0, n).astype(F)
            ev = Evaluator(patched, cbs, {u0[1]: s_, tmax: tm})
            got0, got1 = ev("%mod.q.t0").astype(np.float64), ev("%mod.q.t1").astype(np.float64)
            s64, t64 = s_.astype(np.float64), tm.astype(np.float64)
            p = 2 if t0_on else 1
            want0 = t64 * (s64 / steps) ** p
            want1 = np.minimum(t64 * ((s64 + 1) / steps) ** p, t64)
            err = max(np.abs(got0 - want0).max(), np.abs(got1 - want1).max()) / 1200.0
            if err > 1e-6:
                failures.append(f"quadratic march (T0 = {t0_on:g}): segment ends off by {err:.1e} of tMax")
        if args.get("ms_rows") == "write":
            u = re.search(r"%mod\.mw\.u0 = fadd fast float (%[\w.]+),", patched)[1]
            y = rng.integers(0, 32, n).astype(F)
            coord = (y / 31 + 0.01).astype(F)
            ev = Evaluator(patched, cbs, {u: coord})
            name = re.search(r"^\s+(%[\w.]+) = select i1 %mod\.off, float %mod\.mw\.stock", patched, re.M)[1]
            got = ev(name).astype(np.float64) - R
            y64 = y.astype(np.float64)
            want = H * (y64 / 31) ** 2 + P.MS_ROWS_FLOOR_KM if t0_on else np.clip(y64 / 31 + 0.01, 0, 1) * (H - 0.01)
            if np.abs(got - want).max() > 2e-3:  # (float32 next to R = 6360 km)
                failures.append(f"multiple-scattering rows (T0 = {t0_on:g}): heights off by {np.abs(got - want).max():.1e} km")
        if args.get("ms_rows") == "read":
            sites = re.findall(r"^\s+%mod\.mr(\d+)\.s = call float @dx\.op\.unary\.f32\(i32 24, float (%[\w.]+)\)$",
                               patched, re.M)
            if not sites:
                failures.append("multiple-scattering rows: no lookups")
            for m, sat in sites:
                frac = rng.uniform(-0.05, 1.05, n).astype(F)
                ev = Evaluator(patched, cbs, {sat: np.clip(frac, 0, 1).astype(F)})
                add = re.search(rf"^\s+(%[\w.]+) = fadd fast float %mod\.mr{m}\.f, 1\.562500e-02$", patched, re.M)
                if not add:
                    failures.append(f"lookup {m}: its sub-uv sum not found")
                    continue
                got = ev(add[1]).astype(np.float64) - 0.015625
                c = np.clip(frac.astype(np.float64), 0, 1)
                want = np.sqrt(c) if t0_on else c
                if np.abs(got - want).max() > 1e-6:
                    failures.append(f"lookup {m} (T0 = {t0_on:g}): height coordinate off by {np.abs(got - want).max():.1e}")
    return failures


def main():
    dxc = P.find_dxc()
    manifest = json.loads((ROOT / "shaders" / "manifest.json").read_text())
    index = list(csv.DictReader(open(ROOT / "extracted" / "index.csv")))
    if len(sys.argv) > 1:
        targets = [(sys.argv[1], sys.argv[2:] or "all",
                    next((t.get("args", {}) for t in manifest["patches"] if t["entry"] == sys.argv[1]), {}))]
    else:
        targets = [(t["entry"], t.get("crcs", "all"), t.get("args", {})) for t in manifest["patches"]
                   if t.get("kind", "medium") == "medium" and not t.get("lab_only")]
    rng = np.random.default_rng(7)
    failed = 0
    for entry, crcs, args in targets:
        for row in index:
            crc = Path(row["path"]).name.split(".")[0]
            if row["entry"] != entry or (crcs != "all" and crc not in crcs):
                continue
            problems = check(entry, crc, P.disassemble(ROOT / "extracted" / row["path"], dxc), rng, args)
            for p in problems[:12]:
                print("   ", p)
            failed += bool(problems)
    if failed:
        raise SystemExit(f"{failed} shader(s) failed")


if __name__ == "__main__":
    main()
