"""Patch our medium model into stock shaders that evaluate the atmosphere inline.

    python tools/patch_dxil.py            # every target in shaders/manifest.json "patches"
    python tools/patch_dxil.py --keep-ir  # also keep the patched IR text in build/patched/ir

Every pass we change is the user's own stock shader, edited in place: the sky
passes (the transmittance, multiple-scattering and sky-view LUTs, the camera
volume, the far cloud layer's map) and the passes that run their own copy of
the atmosphere march (ps_deferredRendering's per-pixel aerial perspective on
terrain, ch_sky's cubemap):
  1. disassemble the stock DXIL to LLVM IR text (dxc -dumpbin);
  2. find the inline medium by its data flow (the SkyAtmosphere cbuffer loads
     feeding exp(), the HG phase from MiePhaseG) and splice in the same maths
     as our medium model: Mie density and colour (Angstrom),
     fitted Rayleigh/ozone, brown-haze absorption, HG g and backscatter lobe.
     The cloud renderer instead gets per-colour haze (T11), a forward lobe in
     its sun/moon phase, tunable multiple scattering, the build-up of bounced
     light, crisper edges, a glory, the aircraft's shadow, optical thickness,
     the in-cloud fog around the camera and its structure, and surface detail
     (CloudParams C0-C34);
  3. add our ModParams cbuffer (b0 space50, the injected root constants) to the
     resource metadata and load the tunables at the entry point; for the
     clouds also CloudParams (b1 space50, the injected root CBV, compute only);
  4. assemble with dxil_assemble.py (dxcompiler.dll in this process; validated
     and signed by dxil.dll).
Every match is asserted, so a sim update that changes the code fails loudly
instead of producing a wrong shader.

With T0 = 0 the patched shader computes exactly the stock values (selects and
zero-weighted lerps). Game targets go to build/shaders/<crc>.cso, lab-only
targets (compute shaders we also replicate in HLSL, used to test this patcher
in atmolab) to build/patched/<crc>.cso.
"""

import argparse
import concurrent.futures
import copy
import csv
import ctypes
import json
import math
import multiprocessing
import os
import re
import struct
import subprocess
import sys
import traceback
from concurrent.futures.process import BrokenProcessPool
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from disasm import find_dxc  # noqa: E402
from dxil_assemble import AssemblyError, Assembler  # noqa: E402

# Our medium model's constants (the developer's HLSL replicas use the same).
# Sky colours (T8): Rayleigh scattering at sea level and ozone absorption at the
# layer's peak (1/km), per colour channel. Fitted so that MSFS's 3-channel sky
# model (Hillaire's, with its multiple-scattering LUT) matches the same model
# at 95 wavelengths: Bodhaine's Rayleigh optical depth, 300 DU of ozone
# (Serdyuchenko), continental haze, the ASTM G-173 sun, CIE 1931 to sRGB.
# MSFS's own values are ARPC's per-channel averages of the same spectra
# (6.566 / 12.291 / 29.413, ozone 2.291 / 1.541 / 0). The ozone is scaled to
# the add-on's column (T14 or the climatology) / 300 DU in prologue_lines.
REFERENCE_RAYLEIGH = (5.944e-3, 12.374e-3, 29.451e-3)
REFERENCE_OZONE = (2.830e-3, 1.623e-3, 0.033e-3)
BROWN_HAZE_TINT = (0.15, 0.3, 0.6)
BACKSCATTER_G = -0.4
AEROSOL_SPECTRAL_LOG2 = (-0.30610, 0.0, 0.32193)
MOD_SPACE = 50  # the register space of the mod's bindings; the installer's --renodx: another, through patch_all
MOD_PARAMS_SIZE = 64
# C0..C35 at b1 space50, compute only (C32 also reaches the shaders as a ModParams bit; C35 too, to the
# forward pass: FOG_TINT_BIT). A root CBV: a slot of the add-on's ring (kCloudSettingsSlotBytes), so it can grow
# with the add-on's slot without touching the root signature. After C0..C35 (CLOUD_TUNABLES_SIZE) the cloud
# constants the add-on computes from them (cloud_constant_lines, CLOUD_CONSTANTS); CLOUD_PARAMS_SIZE, the whole,
# is set at the end of this file, from them.
CLOUD_TUNABLES_SIZE = 144
CLOUD_SETTINGS_SLOT_BYTES = 1024

LOG2E = "0x3FF7154760000000"
NEG_LOG2E = "0xBFF7154760000000"

V = r"%[\w.]+"
ANNOTATE_CB = re.compile(rf"^\s+({V}) = call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, "
                         rf"%dx\.types\.Handle ({V}), %dx\.types\.ResourceProperties \{{ i32 13, i32 (\d+) \}}\)")
RESRET = re.compile(rf"^\s+({V}) = extractvalue %dx\.types\.ResRet\.f32 ({V}), (\d)")
PHI = re.compile(rf"^\s+({V}) = phi float ")
LOAD = re.compile(rf"^\s+({V}) = call %dx\.types\.CBufRet\.f32 @dx\.op\.cbufferLoadLegacy\.f32\(i32 59, "
                  rf"%dx\.types\.Handle ({V}), i32 (\d+)\)")
EXTRACT = re.compile(rf"^\s+({V}) = extractvalue %dx\.types\.CBufRet\.f32 ({V}), (\d)")
BINOP = re.compile(rf"^\s+({V}) = (fmul|fadd|fsub|fdiv) fast float (\S+), (\S+?)(\s+;.*)?$")
UNARY = re.compile(rf"^\s+({V}) = call float @dx\.op\.unary\.f32\(i32 (\d+), float ({V})\)")
TERTIARY = re.compile(rf"^\s+({V}) = call float @dx\.op\.tertiary\.f32\(i32 46, float (\S+), float (\S+), float (\S+)\)")
DOT3 = re.compile(rf"^\s+({V}) = call float @dx\.op\.dot3\.f32\(i32 55, float (\S+), float (\S+), float (\S+), float (\S+), float (\S+), float (\S+)\)")
DEFINE = re.compile(rf"^\s+({V}) = ")

OP_EXP, OP_SATURATE, OP_SQRT, OP_LOG2 = "21", "7", "24", "23"


def literal_value(tok: str) -> float:
    """An IR float literal (decimal or 0x double bits)."""
    if tok.startswith("0x"):
        return struct.unpack("<d", struct.pack("<Q", int(tok, 16)))[0]
    return float(tok)


def f32(x: float) -> str:
    """An LLVM float literal: the double hex of the nearest float."""
    return "0x%016X" % struct.unpack("<Q", struct.pack("<d", struct.unpack("<f", struct.pack("<f", x))[0]))[0]


class PatchError(Exception):
    pass


def need(cond, what: str):
    if not cond:
        raise PatchError(what)


class Ir:
    def __init__(self, text: str):
        self.lines = text.splitlines()
        self.reindex()

    def reindex(self):
        self.defs = {}
        self.binops = {}
        self.unary = {}
        self.fmad = {}   # FMad(a, b, c) = a * b + c
        self.dot3 = {}
        self.extracts = {}
        self.loads = {}
        self.atmo_handles = set()
        self.cbs = {}     # annotated cbuffer handle -> (binding handle, size in bytes)
        self.resret = {}  # value -> (resource load/sample, component)
        # (every pattern below starts as DEFINE does, so the lines it doesn't match are skipped; and each is tried only
        # where a word it needs is in the line: the install's patching runs this some 60 times a cloud variant)
        define = DEFINE.match
        for i, line in enumerate(self.lines):
            if not line[:1].isspace() or not (m := define(line)):
                continue
            self.defs[m[1]] = i
            if "annotateHandle" in line and (m := ANNOTATE_CB.match(line)):
                self.cbs[m[1]] = (m[2], int(m[3]))
                if int(m[3]) == 208:
                    self.atmo_handles.add(m[1])
            elif "ResRet" in line and (m := RESRET.match(line)):
                self.resret[m[1]] = (m[2], int(m[3]))
            elif "cbufferLoadLegacy" in line and (m := LOAD.match(line)):
                self.loads[m[1]] = (m[2], int(m[3]))
            elif "CBufRet" in line and (m := EXTRACT.match(line)):
                self.extracts[m[1]] = (m[2], int(m[3]))
            elif " fast float " in line and (m := BINOP.match(line)):
                self.binops[m[1]] = (m[2], m[3], m[4])
            elif "unary" in line and (m := UNARY.match(line)):
                self.unary[m[1]] = (m[2], m[3])
            elif "tertiary" in line and (m := TERTIARY.match(line)):
                self.fmad[m[1]] = (m[2], m[3], m[4])
            elif "dot3" in line and (m := DOT3.match(line)):
                self.dot3[m[1]] = tuple(m[i] for i in range(2, 8))

    def atmo(self, value: str):
        """(register, component) if value is a SkyAtmosphere constant."""
        if value in self.extracts:
            load, comp = self.extracts[value]
            if load in self.loads and self.loads[load][0] in self.atmo_handles:
                return self.loads[load][1], comp
        return None

    def users(self, value: str):
        pat = re.compile(re.escape(value) + r"\b")
        return [i for i, line in enumerate(self.lines)
                if pat.search(line) and self.defs.get(value) != i and not line.lstrip().startswith(";")]

    def def_name(self, line_index: int) -> str:
        return DEFINE.match(self.lines[line_index])[1]


def find_operand(ir: Ir, value: str, pred, depth: int = 0, limit: int = 8):
    """Depth-first search of the defining binops/unaries of value for pred."""
    if depth > limit:
        return None
    if pred(value):
        return value
    operands = []
    if value in ir.binops:
        operands = ir.binops[value][1:]
    elif value in ir.unary:
        operands = [ir.unary[value][1]]
    for op in operands:
        if op.startswith("%") and (found := find_operand(ir, op, pred, depth + 1, limit)):
            return found
    return None


def prologue_lines() -> list[str]:
    """Load the tunables (ModParams, b0 space50) and derive the model's constants."""
    t = "%dx.types.CBufRet.f32"
    prologue = [
        f"  %mod.h = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 2 }}, i32 0, i1 false)",
        f"  %mod.ah = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.h, "
        f"%dx.types.ResourceProperties {{ i32 13, i32 {MOD_PARAMS_SIZE} }})",
    ]
    for r in range(3):
        prologue.append(f"  %mod.r{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 {r + 1})")
    for n in range(12):
        prologue.append(f"  %mod.T{n} = extractvalue {t} %mod.r{n // 4}, {n % 4}")
    # The ozone scale (header word 3, the add-on's column / 300 DU; 1 when 0):
    # the fitted ozone (T8) times it.
    prologue += [
        f"  %mod.oz.r = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)",
        f"  %mod.oz.s0 = extractvalue {t} %mod.oz.r, 3",
        "  %mod.oz.on = fcmp fast ogt float %mod.oz.s0, 0.000000e+00",
        "  %mod.oz.s = select i1 %mod.oz.on, float %mod.oz.s0, float 1.000000e+00",
    ]
    prologue += [f"  %mod.ozr{c} = fmul fast float %mod.oz.s, {f32(REFERENCE_OZONE[c])}" for c in range(3)]
    milli = f32(0.001)
    prologue += [
        "  %mod.mix = call float @dx.op.unary.f32(i32 7, float %mod.T0)",
        "  %mod.off = fcmp fast ole float %mod.mix, 0.000000e+00",
        f"  %mod.edge = call float @dx.op.binary.f32(i32 35, float %mod.T2, float {milli})",
        f"  %mod.blk = fdiv fast float {LOG2E}, %mod.edge",
        f"  %mod.fts = call float @dx.op.binary.f32(i32 35, float %mod.T5, float {milli})",
        f"  %mod.ftk = fdiv fast float {NEG_LOG2E}, %mod.fts",
        "  %mod.ref0 = call float @dx.op.unary.f32(i32 7, float %mod.T8)",
        "  %mod.ref = fmul fast float %mod.mix, %mod.ref0",
        "  %mod.w0 = call float @dx.op.unary.f32(i32 7, float %mod.T7)",
        "  %mod.w = fmul fast float %mod.mix, %mod.w0",
        "  %mod.brown = fmul fast float %mod.mix, %mod.T6",
        "  %mod.ied = fdiv fast float 1.000000e+00, %mod.edge",
        "  %mod.gt0 = call float @dx.op.binary.f32(i32 35, float %mod.T9, float 0.000000e+00)",
        f"  %mod.gt = call float @dx.op.binary.f32(i32 36, float %mod.gt0, float {f32(0.95)})",
        "  %mod.gon = fcmp fast ogt float %mod.gt, 0.000000e+00",
        "  %mod.ae0 = call float @dx.op.binary.f32(i32 35, float %mod.T10, float 0.000000e+00)",
        "  %mod.ae = call float @dx.op.binary.f32(i32 36, float %mod.ae0, float 3.000000e+00)",
    ]
    for c in range(3):
        prologue += [
            f"  %mod.spx{c} = fmul fast float %mod.ae, {f32(AEROSOL_SPECTRAL_LOG2[c])}",
            f"  %mod.spe{c} = call float @dx.op.unary.f32(i32 21, float %mod.spx{c})",
            f"  %mod.spd{c} = fsub fast float %mod.spe{c}, 1.000000e+00",
            f"  %mod.spec{c} = call float @dx.op.tertiary.f32(i32 46, float %mod.spd{c}, float %mod.mix, "
            f"float 1.000000e+00)",
        ]
    return prologue


def cloud_prologue_lines() -> list[str]:
    """Load the cloud tunables (CloudParams, b1 space50: the add-on's root CBV, compute only): C0..C35, and the
    cloud constants the add-on computed from them (cloud_constant_lines' float values, CLOUD_CONSTANTS); then the
    rest of those lines (the switches: i1 values) from them, and the tilt view's bit (ModParams)."""
    t = "%dx.types.CBufRet.f32"
    lines = [
        f"  %mod.ch = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 1, i32 1, i32 {MOD_SPACE}, i8 2 }}, i32 1, i1 false)",
        f"  %mod.cah = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.ch, "
        f"%dx.types.ResourceProperties {{ i32 13, i32 {CLOUD_PARAMS_SIZE} }})",
    ]
    for r in range(CLOUD_PARAMS_SIZE // 16):
        lines.append(f"  %mod.cr{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.cah, i32 {r})")
    for n in range(CLOUD_TUNABLES_SIZE // 4):
        lines.append(f"  %mod.C{n} = extractvalue {t} %mod.cr{n // 4}, {n % 4}")
    base = CLOUD_TUNABLES_SIZE // 4
    for k, name in enumerate(CLOUD_CONSTANTS):
        lines.append(f"  {name} = extractvalue {t} %mod.cr{(base + k) // 4}, {(base + k) % 4}")
    lines += [l for l in cloud_constant_lines() if constant_name(l) not in CLOUD_CONSTANTS]
    lines += [
        f"  %mod.tvf = extractvalue {t} %mod.oz.r, 0",
        "  %mod.tvb = bitcast float %mod.tvf to i32",
        f"  %mod.tvt = and i32 %mod.tvb, {DEBUG_CLOUD_TILT}",
        "  %mod.tilton = icmp ne i32 %mod.tvt, 0",
        "  %mod.tvon = or i1 %mod.cplon, %mod.tilton",
    ]
    return lines


# ---- The cloud constants: what the cloud shaders derive from C0..C35 alone, computed by the add-on on the CPU
# (addon/src/cloud_constants.h, generated from these lines by tools/gen_cloud_constants.py) and read from the cloud
# cbuffer after C0..C35, instead of computed in every thread. On RDNA 3, which has no scalar float maths, every such
# value the view march uses held a vector register through the whole march (2026-11-19, RGA: 37 of them; 162 -> 140
# registers simulated, 4 -> 5 waves per SIMD). The float values are the constants (CLOUD_CONSTANTS, in this order);
# the shaders compute the rest (the switches) from them. Only C0..C35, literals and earlier lines in here.
def cloud_constant_lines() -> list[str]:
    """The forward lobe's constants (weight = C0 * C2 in 0..0.5, g = C1 in 0..0.99), the multiple-scattering ones
    (C3-C5, apply_cloud_ms), the shape, glory and aircraft-shadow ones (C6-C15, apply_cloud_shape; the shadow's
    capsule radii, shadow_pixel_lines), the clouds' density and its structure near the camera (C16-C19, C33, C34), the surface
    detail (C28-C31) and the cloud types' (C23, apply_cloud_types)."""
    lines = [
        "  %mod.cmix = call float @dx.op.unary.f32(i32 7, float %mod.C0)",
        "  %mod.cw0 = call float @dx.op.binary.f32(i32 35, float %mod.C2, float 0.000000e+00)",
        "  %mod.cw1 = call float @dx.op.binary.f32(i32 36, float %mod.cw0, float 5.000000e-01)",
        "  %mod.cw = fmul fast float %mod.cmix, %mod.cw1",
        "  %mod.coff = fcmp fast ole float %mod.cw, 0.000000e+00",
        "  %mod.cg0 = call float @dx.op.binary.f32(i32 35, float %mod.C1, float 0.000000e+00)",
        f"  %mod.cg = call float @dx.op.binary.f32(i32 36, float %mod.cg0, float {f32(0.99)})",
        "  %mod.cg2 = fmul fast float %mod.cg, %mod.cg",
        "  %mod.cgn0 = fsub fast float 1.000000e+00, %mod.cg2",
        f"  %mod.cgn = fmul fast float %mod.cgn0, {f32(1.0 / (4.0 * 3.14159265358979))}",
        "  %mod.cgd = fadd fast float %mod.cg2, 1.000000e+00",
        "  %mod.cgk = fmul fast float %mod.cg, -2.000000e+00",
        # multiple scattering (apply_cloud_ms): edge share C0 * C3, lobe g C0 * C4 (0..0.9)
        "  %mod.cms0 = call float @dx.op.unary.f32(i32 7, float %mod.C3)",
        "  %mod.cms = fmul fast float %mod.cmix, %mod.cms0",
        "  %mod.cmsoff = fcmp fast ole float %mod.cms, 0.000000e+00",
        "  %mod.cmsk = fsub fast float 1.000000e+00, %mod.cms",
        "  %mod.cmg0 = call float @dx.op.binary.f32(i32 35, float %mod.C4, float 0.000000e+00)",
        f"  %mod.cmg1 = call float @dx.op.binary.f32(i32 36, float %mod.cmg0, float {f32(0.9)})",
        "  %mod.cmg = fmul fast float %mod.cmix, %mod.cmg1",
        "  %mod.cmgoff = fcmp fast ole float %mod.cmg, 0.000000e+00",
        "  %mod.cmg2 = fmul fast float %mod.cmg, %mod.cmg",
        "  %mod.cmgn0 = fsub fast float 1.000000e+00, %mod.cmg2",
        f"  %mod.cmgn = fmul fast float %mod.cmgn0, {f32(1.0 / (4.0 * 3.14159265358979))}",
        "  %mod.cmgd = fadd fast float %mod.cmg2, 1.000000e+00",
        "  %mod.cmgk = fmul fast float %mod.cmg, -2.000000e+00",
        # deep-interior sunlight C5 (0.001..0.9): T = exp(0.6 - d / (1 + d / A)), exp(0.6 - A) = C5
        f"  %mod.cf0 = call float @dx.op.binary.f32(i32 35, float %mod.C5, float {f32(0.001)})",
        f"  %mod.cf1 = call float @dx.op.binary.f32(i32 36, float %mod.cf0, float {f32(0.9)})",
        "  %mod.cfl = call float @dx.op.unary.f32(i32 23, float %mod.cf1)",
        f"  %mod.cfa = call float @dx.op.tertiary.f32(i32 46, float %mod.cfl, float {f32(-0.6931471805599453)}, "
        f"float {f32(0.6)})",
        "  %mod.cfr = fdiv fast float 1.000000e+00, %mod.cfa",
        "  %mod.cfon0 = fcmp fast ogt float %mod.C5, 0.000000e+00",
        "  %mod.cfon1 = fcmp fast ogt float %mod.cmix, 0.000000e+00",
        "  %mod.cfon = and i1 %mod.cfon0, %mod.cfon1",
        "  %mod.cfk = select i1 %mod.cfon, float %mod.cfr, float 2.500000e-01",
        # plane-cloud light (experiment, apply_cloud_tilt_view): C0 * sat(C36), which arrives as C35's slot
        "  %mod.cpl0 = call float @dx.op.unary.f32(i32 7, float %mod.C35)",
        "  %mod.cpl = fmul fast float %mod.cmix, %mod.cpl0",
        "  %mod.cploff = fcmp fast ole float %mod.cpl, 0.000000e+00",
        # ... its code runs only while it's on (guard_run): cplon; its march sums also with the tilt view's bit
        # (cloud_prologue_lines: tvon)
        "  %mod.cplon = xor i1 %mod.cploff, true",
        # build-up of bounced light (apply_cloud_shape): strength C0 * C6, depth C7 (m, 100 if <= 0)
        "  %mod.cpw0 = call float @dx.op.unary.f32(i32 7, float %mod.C6)",
        "  %mod.cpw = fmul fast float %mod.cmix, %mod.cpw0",
        "  %mod.cpwoff = fcmp fast ole float %mod.cpw, 0.000000e+00",
        "  %mod.cpd0 = call float @dx.op.binary.f32(i32 35, float %mod.C7, float 1.000000e+00)",
        "  %mod.cpdz = fcmp fast ole float %mod.C7, 0.000000e+00",
        "  %mod.cpd = select i1 %mod.cpdz, float 1.000000e+02, float %mod.cpd0",
        f"  %mod.cpk = fdiv fast float {NEG_LOG2E}, %mod.cpd",
        # crisper edges: ramp slope 1 + C0 * C8 (C8 in 0..8)
        "  %mod.ce0 = call float @dx.op.binary.f32(i32 35, float %mod.C8, float 0.000000e+00)",
        "  %mod.ce1 = call float @dx.op.binary.f32(i32 36, float %mod.ce0, float 8.000000e+00)",
        "  %mod.ce = fmul fast float %mod.cmix, %mod.ce1",
        "  %mod.ceoff = fcmp fast ole float %mod.ce, 0.000000e+00",
        "  %mod.cek = fadd fast float %mod.ce, 1.000000e+00",
        # glory: strength 0.1 * C0 * C9, droplet radius C10 (um, 1..50, 10 if <= 0),
        # size spread C11 (0.01..0.5, 0.15 if <= 0)
        "  %mod.cgl0 = call float @dx.op.binary.f32(i32 35, float %mod.C9, float 0.000000e+00)",
        "  %mod.cgl1 = fmul fast float %mod.cmix, %mod.cgl0",
        "  %mod.cgloff = fcmp fast ole float %mod.cgl1, 0.000000e+00",
        f"  %mod.cgl = fmul fast float %mod.cgl1, {f32(0.1)}",
        "  %mod.cgr0 = call float @dx.op.binary.f32(i32 35, float %mod.C10, float 1.000000e+00)",
        "  %mod.cgr1 = call float @dx.op.binary.f32(i32 36, float %mod.cgr0, float 5.000000e+01)",
        "  %mod.cgrz = fcmp fast ole float %mod.C10, 0.000000e+00",
        "  %mod.cgr = select i1 %mod.cgrz, float 1.000000e+01, float %mod.cgr1",
        *[f"  %mod.cgx{c} = fmul fast float %mod.cgr, {f32(2 * math.pi / GLORY_WAVELENGTHS[c])}" for c in range(3)],
        f"  %mod.cgs0 = call float @dx.op.binary.f32(i32 35, float %mod.C11, float {f32(0.01)})",
        "  %mod.cgs1 = call float @dx.op.binary.f32(i32 36, float %mod.cgs0, float 5.000000e-01)",
        "  %mod.cgsz = fcmp fast ole float %mod.C11, 0.000000e+00",
        f"  %mod.cgs = select i1 %mod.cgsz, float {f32(0.15)}, float %mod.cgs1",
        # aircraft shadow: darkness C0 * C12, relative heading C13 (heading - sun azimuth, rad),
        # bank C14 (rad, right wing down positive), span C15 (m; 0 = no aircraft data -> off);
        # C13-C15 come from the add-on (SimConnect), not tunables.ini
        "  %mod.cshs0 = call float @dx.op.unary.f32(i32 7, float %mod.C12)",
        "  %mod.cshs = fmul fast float %mod.cmix, %mod.cshs0",
        "  %mod.cshspan = call float @dx.op.binary.f32(i32 35, float %mod.C15, float 0.000000e+00)",
        f"  %mod.cshlf = fmul fast float %mod.cshspan, {f32(SHADOW_LENGTH_PER_SPAN)}",
        "  %mod.cshoff0 = fcmp fast ole float %mod.cshs, 0.000000e+00",
        "  %mod.cshoff1 = fcmp fast ole float %mod.cshspan, 0.000000e+00",
        "  %mod.cshoff = or i1 %mod.cshoff0, %mod.cshoff1",
        "  %mod.cshcd = call float @dx.op.unary.f32(i32 12, float %mod.C13)",
        "  %mod.cshsd = call float @dx.op.unary.f32(i32 13, float %mod.C13)",
        "  %mod.cshcb = call float @dx.op.unary.f32(i32 12, float %mod.C14)",
        "  %mod.cshsb = call float @dx.op.unary.f32(i32 13, float %mod.C14)",
        # the clouds' density (apply_cloud_optical): C16's slot the setting S (C47: 0..DENSITY_MAX; off if <= 0,
        # which the add-on sends only for its hotkey: the setting's 0 comes as 1e-4, the thickest shell):
        # below 1 the thickness of each cloud's outer shell at the sim's density (RIM_SHELL_MAX (1 - S) depth units,
        # %mod.csh), the cloud real inside it; above 1 the inside denser than real (S); times the temperature factor
        # in C33's slot (the add-on's; DENSITY_TEMP_RANGE, 1 if <= 0), times a cumulus's K (CLOUD_DENSITY_K);
        # profile exponent C17 (0.2..1, 1 if <= 0), ice altitude C18 (m, 6000 if <= 0), ice factor C19 (0..20, 1 if
        # <= 0)
        "  %mod.cok0 = call float @dx.op.binary.f32(i32 35, float %mod.C16, float 0.000000e+00)",
        f"  %mod.cok1 = call float @dx.op.binary.f32(i32 36, float %mod.cok0, float {f32(DENSITY_MAX)})",
        f"  %mod.cot0 = call float @dx.op.binary.f32(i32 35, float %mod.C33, float {f32(DENSITY_TEMP_RANGE[0])})",
        f"  %mod.cot1 = call float @dx.op.binary.f32(i32 36, float %mod.cot0, float {f32(DENSITY_TEMP_RANGE[1])})",
        "  %mod.cotz = fcmp fast ole float %mod.C33, 0.000000e+00",
        "  %mod.cot = select i1 %mod.cotz, float 1.000000e+00, float %mod.cot1",
        "  %mod.cocs = call float @dx.op.binary.f32(i32 35, float %mod.cok1, float 1.000000e+00)",
        "  %mod.cok2 = fmul fast float %mod.cocs, %mod.cot",
        f"  %mod.cok = fmul fast float %mod.cok2, {f32(CLOUD_DENSITY_K)}",
        f"  %mod.csh0 = call float @dx.op.tertiary.f32(i32 46, float %mod.cok1, float {f32(-RIM_SHELL_MAX)}, "
        f"float {f32(RIM_SHELL_MAX)})",
        "  %mod.csh = call float @dx.op.binary.f32(i32 35, float %mod.csh0, float 0.000000e+00)",
        "  %mod.cooff0 = fcmp fast ole float %mod.C16, 0.000000e+00",
        "  %mod.cooff1 = fcmp fast ole float %mod.cmix, 0.000000e+00",
        "  %mod.cooff = or i1 %mod.cooff0, %mod.cooff1",
        f"  %mod.cog0 = call float @dx.op.binary.f32(i32 35, float %mod.C17, float {f32(0.2)})",
        "  %mod.cog1 = call float @dx.op.binary.f32(i32 36, float %mod.cog0, float 1.000000e+00)",
        "  %mod.cogz = fcmp fast ole float %mod.C17, 0.000000e+00",
        "  %mod.cog = select i1 %mod.cogz, float 1.000000e+00, float %mod.cog1",
        "  %mod.cohz = fcmp fast ole float %mod.C18, 0.000000e+00",
        f"  %mod.coh = select i1 %mod.cohz, float {f32(OPTICAL_ICE_DEFAULT_M)}, float %mod.C18",
        "  %mod.coki0 = call float @dx.op.binary.f32(i32 35, float %mod.C19, float 0.000000e+00)",
        "  %mod.coki1 = call float @dx.op.binary.f32(i32 36, float %mod.coki0, float 2.000000e+01)",
        "  %mod.cokiz = fcmp fast ole float %mod.C19, 0.000000e+00",
        "  %mod.coki = select i1 %mod.cokiz, float 1.000000e+00, float %mod.coki1",
        # the density near the camera (apply_cloud_optical, apply_near_steps): with the density on; the first
        # near step's extinction a dense cloud's
        f"  %mod.cnk = fmul fast float %mod.cok, {f32(NEAR_FIRST_DENSITY)}",
        "  %mod.cnoff0 = fcmp fast ole float %mod.C16, 0.000000e+00",
        "  %mod.cnoff = or i1 %mod.cnoff0, %mod.cooff1",
        # structure inside clouds (apply_cloud_inside): strength C34 (0..2, off if <= 0 or without the density)
        "  %mod.cis0 = call float @dx.op.binary.f32(i32 35, float %mod.C34, float 0.000000e+00)",
        "  %mod.cis = call float @dx.op.binary.f32(i32 36, float %mod.cis0, float 2.000000e+00)",
        f"  %mod.cikd = fmul fast float %mod.cis, {f32(INSIDE_DENSITY_GAIN)}",
        f"  %mod.cikl = fmul fast float %mod.cis, {f32(INSIDE_LIGHT_GAIN)}",
        "  %mod.cisoff0 = fcmp fast ole float %mod.C34, 0.000000e+00",
        "  %mod.cisoff = or i1 %mod.cisoff0, %mod.cnoff",
        # surface detail (apply_cloud_detail): base smoothing C0 * C28 (0..1) over C29 m (300 if <= 0),
        # a finer octave C0 * C30 (0..0.1) at a C31 m period (50..1000, 350 if <= 0)
        "  %mod.cbs0 = call float @dx.op.unary.f32(i32 7, float %mod.C28)",
        "  %mod.cbs = fmul fast float %mod.cmix, %mod.cbs0",
        "  %mod.cbsoff = fcmp fast ole float %mod.cbs, 0.000000e+00",
        "  %mod.cbd0 = call float @dx.op.binary.f32(i32 35, float %mod.C29, float 1.000000e+01)",
        "  %mod.cbdz = fcmp fast ole float %mod.C29, 0.000000e+00",
        f"  %mod.cbd = select i1 %mod.cbdz, float {f32(DETAIL_BASE_DEPTH_M)}, float %mod.cbd0",
        "  %mod.cbdi = fdiv fast float 1.000000e+00, %mod.cbd",
        "  %mod.cfo0 = call float @dx.op.binary.f32(i32 35, float %mod.C30, float 0.000000e+00)",
        f"  %mod.cfo1 = call float @dx.op.binary.f32(i32 36, float %mod.cfo0, float {f32(0.1)})",
        "  %mod.cfo = fmul fast float %mod.cmix, %mod.cfo1",
        "  %mod.cfooff = fcmp fast ole float %mod.cfo, 0.000000e+00",
        "  %mod.cfp0 = call float @dx.op.binary.f32(i32 35, float %mod.C31, float 5.000000e+01)",
        "  %mod.cfp1 = call float @dx.op.binary.f32(i32 36, float %mod.cfp0, float 1.000000e+03)",
        "  %mod.cfpz = fcmp fast ole float %mod.C31, 0.000000e+00",
        f"  %mod.cfp = select i1 %mod.cfpz, float {f32(DETAIL_FINE_PERIOD_M)}, float %mod.cfp1",
        "  %mod.cff = fdiv fast float 1.000000e+03, %mod.cfp",
        "  %mod.cfol = call float @dx.op.unary.f32(i32 23, float %mod.cff)",
    ]
    # the aircraft shadow's capsule radii (shadow_pixel_lines): the body's in lengths, the rest in spans
    for i, (_, _, r, unit, *_) in enumerate(SHADOW_CAPSULES):
        lines.append(f"  %mod.cshr{i} = fmul fast float {'%mod.cshlf' if unit == 'L' else '%mod.cshspan'}, {f32(r)}")
    # the cloud types (apply_cloud_types): their strength S = C0 C23, the view ramp's sharpening without them
    # (ce0) and with them for cumulus (ce1), the optical profile's exponent to blend toward (gk), and per type
    # (stratocumulus, stratus, altocumulus, altostratus) the density against cumulus's (k{c}na: TYPES_DENSITY, from
    # their water; C24-C27 until 12 Dec) and the base (k{c}b)
    lines += [
        "  %mod.ty.s0 = call float @dx.op.unary.f32(i32 7, float %mod.C23)",
        "  %mod.ty.S = fmul fast float %mod.cmix, %mod.ty.s0",
        "  %mod.ty.son = fcmp fast ogt float %mod.ty.S, 0.000000e+00",
        "  %mod.ty.nS = fsub fast float 1.000000e+00, %mod.ty.S",
        "  %mod.ty.ce0 = fmul fast float %mod.ce, %mod.ty.nS",
        f"  %mod.ty.cm0 = fmul fast float %mod.cmix, {f32(TYPES_CU_EDGE_MIN)}",
        "  %mod.ty.cm = call float @dx.op.binary.f32(i32 35, float %mod.ce, float %mod.ty.cm0)",
        "  %mod.ty.ce1 = fmul fast float %mod.ty.S, %mod.ty.cm",
        "  %mod.ty.gk = fsub fast float 1.000000e+00, %mod.cog",
    ]
    for c in range(4):
        p = f"%mod.ty.k{c}"
        lines += [
            f"  {p}na = fmul fast float %mod.ty.S, {f32((TYPES_DENSITY[c] - 1.0) * TYPES_SCALE[c])}",  # density
            f"  {p}b = fmul fast float %mod.ty.S, {f32(TYPES_BASE_MIX[c] * TYPES_SCALE[c])}",  # base
        ]
    return lines


CONSTANT_DEF = re.compile(r"^\s*(%[\w.]+) = (.*)$")


def constant_name(line: str) -> str:
    return CONSTANT_DEF.match(line)[1]


def cloud_constant_names() -> list[str]:
    """The float values of cloud_constant_lines (the constants the add-on computes), in order; checks that the lines
    use only C0..C35, literals and earlier lines, and only the operations gen_cloud_constants.py knows."""
    names, defined = [], set()
    for line in cloud_constant_lines():
        m = CONSTANT_DEF.match(line)
        need(m and m[1] not in defined, f"cloud constants: {line.strip()}")
        rhs = re.sub(r"@dx\.op\.\w+\.f32\(i32 \d+, ", "(", m[2])
        for v in re.findall(r"%[\w.]+", rhs):
            need(re.fullmatch(r"%mod\.C\d+", v) and int(v[6:]) < CLOUD_TUNABLES_SIZE // 4 or v in defined,
                 f"cloud constants: {m[1]} uses {v}")
        need(re.match(r"(call float @dx\.op\.(unary|binary|tertiary)\.f32\(i32 (7|12|13|21|23|24|35|36|46), |"
                      r"f(mul|add|sub|div) fast float |select i1 \S+, float |fcmp fast (ole|olt|ogt|oge) float |"
                      r"(and|or|xor) i1 )", m[2]), f"cloud constants: {m[1]}: an operation the generator can't do")
        defined.add(m[1])
        if re.match(r"(call float|f(mul|add|sub|div) fast float|select i1 \S+, float)", m[2]):
            names.append(m[1])
    return names


def eval_cloud_constants(c) -> dict:
    """cloud_constant_lines evaluated in float32 for the tunables c (C0..C35; missing ones 0): every value by name
    (the tests' reference, and gen_cloud_constants.py's check of the add-on's C++)."""
    import numpy as np
    f = np.float32
    env = {f"%mod.C{n}": f(c[n] if n < len(c) else 0.0) for n in range(CLOUD_TUNABLES_SIZE // 4)}

    def val(tok):
        tok = tok.strip()
        return env[tok] if tok.startswith("%") else f(literal_value(tok))
    unary = {7: lambda a: f(min(max(a, 0.0), 1.0)), 12: lambda a: f(np.cos(a)), 13: lambda a: f(np.sin(a)),
             21: lambda a: f(np.exp2(a)), 23: lambda a: f(np.log2(a)) if a > 0 else f(-np.inf),
             24: lambda a: f(np.sqrt(a))}
    with np.errstate(all="ignore"):
        for line in cloud_constant_lines():
            name, rhs = CONSTANT_DEF.match(line).groups()
            if m := re.match(r"call float @dx\.op\.(unary|binary|tertiary)\.f32\(i32 (\d+), (.*)\)$", rhs):
                op, a = int(m[2]), [val(x) for x in re.findall(r"float ([^,)]+)", m[3])]
                env[name] = (unary[op](a[0]) if m[1] == "unary" else
                             f(max(a[0], a[1])) if op == 35 else f(min(a[0], a[1])) if op == 36 else
                             f(f(a[0] * a[1]) + a[2]))
            elif m := re.match(r"f(mul|add|sub|div) fast float (\S+), (\S+)$", rhs):
                a, b = val(m[2].rstrip(",")), val(m[3])
                env[name] = f({"mul": a * b, "add": a + b, "sub": a - b, "div": a / b}[m[1]])
            elif m := re.match(r"select i1 (\S+), float (\S+), float (\S+)$", rhs):
                env[name] = val(m[2].rstrip(",")) if env[m[1].rstrip(",")] else val(m[3])
            elif m := re.match(r"fcmp fast (\w+) float (\S+), (\S+)$", rhs):
                a, b = val(m[2].rstrip(",")), val(m[3])
                env[name] = {"ole": a <= b, "olt": a < b, "ogt": a > b, "oge": a >= b}[m[1]]
            elif m := re.match(r"(and|or|xor) i1 (\S+), (\S+)$", rhs):
                a = bool(env[m[2].rstrip(",")])
                b = True if m[3] == "true" else False if m[3] == "false" else bool(env[m[3]])
                env[name] = {"and": a and b, "or": a or b, "xor": a != b}[m[1]]
            else:
                raise PatchError(f"cloud constants: can't evaluate {line.strip()}")
    return env


def cloud_cbuffer(c, ambient=None, solid_edge=None):
    """The cloud cbuffer (b1 space50) as the add-on writes it for the tunables c: C0..C35, then the constants
    (CLOUD_CONSTANTS), as rows of 4 (a numpy array, for the tests' evaluator); with ambient (C43), 1 - C43 at
    AMBIENT_FLOAT, with solid_edge (C45) that at SOLID_EDGE_FLOAT (else 0, as an add-on that doesn't write them)."""
    import numpy as np
    out = np.zeros((CLOUD_PARAMS_SIZE // 16, 4))
    flat = out.reshape(-1)
    flat[:min(len(c), CLOUD_TUNABLES_SIZE // 4)] = list(c)[:CLOUD_TUNABLES_SIZE // 4]
    env = eval_cloud_constants(c)
    for k, name in enumerate(CLOUD_CONSTANTS):
        flat[CLOUD_TUNABLES_SIZE // 4 + k] = env[name]
    if ambient is not None:
        flat[AMBIENT_FLOAT] = 1.0 - ambient
    if solid_edge is not None:
        flat[SOLID_EDGE_FLOAT] = solid_edge
    return out


UNIFORM_CALL = re.compile(r"call \S+ @dx\.op\.(?:unary|binary|tertiary|dot[234]|cbufferLoadLegacy|createHandleFromBinding"
                          r"|createHandle|annotateHandle|waveReadLaneFirst)\.?")
TYPE_TOKEN = re.compile(r"%(?:dx\.types|struct|CBuffer|\"class)")


def check_uniform_reads(text: str) -> None:
    """Every WaveReadLaneFirst (Emitter.uniform) must read a value that is the same in every thread: computed only
    from cbuffers and literals. Elsewhere it would give every thread its wave's first one."""
    defs = {m[1]: m[2] for m in re.finditer(r"^\s+(%[\w.$-]+) = (.*?)(?:\s+;.*)?$", text, re.M)}
    memo = {}

    def uniform(v):
        todo = [v]
        while todo:  # (iterative: chains run deep)
            n = todo.pop()
            if n in memo:
                continue
            rhs = defs.get(n)
            if rhs is None or rhs.startswith("phi ") or rhs.startswith("call ") and not UNIFORM_CALL.match(rhs):
                memo[n] = False
                continue
            uses = [u for u in re.findall(r"%[\w.$-]+", rhs) if not TYPE_TOKEN.match(u)]
            if rhs.startswith("call float @dx.op.waveReadLaneFirst"):
                uses = []
            pending = [u for u in uses if u not in memo]
            if pending:
                todo += [n] + pending
                continue
            memo[n] = all(memo[u] for u in uses)
        return memo[v]
    for m in re.finditer(r"@dx\.op\.waveReadLaneFirst\.f32\(i32 118, float (%[\w.$-]+)\)", text):
        need(uniform(m[1]), f"WaveReadLaneFirst of {m[1]}, which isn't the same in every thread")


def finish(ir: Ir, cloud: bool = False, debug_uav: bool = False) -> str:
    """Insert the tunables prologue, the declarations we use and our cbuffer
    metadata; with cloud, also the cloud tunables (b1 space50); with
    debug_uav, the debug buffer (RWByteAddressBuffer u0 space50)."""
    entry = next(i for i, l in enumerate(ir.lines) if l.startswith("define void @"))
    ir.lines[entry + 1:entry + 1] = prologue_lines() + (cloud_prologue_lines() if cloud else [])

    # ---- declarations we use
    text = "\n".join(ir.lines)
    attrs = {}
    for m in re.finditer(r"^declare \S+ @(dx\.op\.[\w.]+)\(.*\) (#\d+)$", text, re.M):
        attrs[m[1]] = m[2]
    extra = []
    # (simple shaders, a light's glow: without cbuffers or maths, the prologue still needs these)
    groups = dict((m[2], m[1]) for m in re.finditer(r"^attributes (#\d+) = \{ (.*) \}$", text, re.M))
    for op, decl, kind in (
            ("cbufferLoadLegacy.f32", "%dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32, %dx.types.Handle, i32)",
             "nounwind readonly"),
            ("unary.f32", "float @dx.op.unary.f32(i32, float)", "nounwind readnone")):
        if f"dx.op.{op}" in attrs:
            continue
        if kind not in groups:
            groups[kind] = f"#{max((int(g[1:]) for g in groups.values()), default=-1) + 1}"
            text += f"\nattributes {groups[kind]} = {{ {kind} }}\n"
        attrs[f"dx.op.{op}"] = groups[kind]
        extra.append(f"declare {decl} {groups[kind]}")
    need("dx.op.unary.f32" in attrs and "dx.op.cbufferLoadLegacy.f32" in attrs
         and "dx.op.createHandleFromBinding" in attrs and "dx.op.annotateHandle" in attrs,
         "missing a dx.op declaration we rely on")
    if "dx.op.binary.f32" not in attrs:
        extra.append(f"declare float @dx.op.binary.f32(i32, float, float) {attrs['dx.op.unary.f32']}")
    if "dx.op.tertiary.f32" not in attrs:
        extra.append(f"declare float @dx.op.tertiary.f32(i32, float, float, float) {attrs['dx.op.unary.f32']}")
    if debug_uav:
        store_attr = next((a for op, a in attrs.items() if "store" in op.lower()), None)
        for kind, ty in (("i32", "i32"), ("f32", "float")):
            # (the validator rejects unused declarations)
            if f"dx.op.rawBufferStore.{kind}" not in attrs and f"@dx.op.rawBufferStore.{kind}(" in text:
                need(store_attr, "no store declaration to borrow attributes from")
                extra.append(f"declare void @dx.op.rawBufferStore.{kind}(i32, %dx.types.Handle, i32, i32, {ty}, {ty}, "
                             f"{ty}, {ty}, i8, i32) {store_attr}")
        if "dx.op.atomicBinOp.i32" not in attrs and "@dx.op.atomicBinOp.i32(" in text:
            need(store_attr, "no store declaration to borrow attributes from")
            extra.append("declare i32 @dx.op.atomicBinOp.i32(i32, %dx.types.Handle, i32, i32, i32, i32, i32) "
                         f"{store_attr}")
    ray_query = "@dx.op.rayQuery_TraceRayInline(" in text
    if ray_query:
        nounwind = next((a for op, a in attrs.items() if "Store" in op), None)
        need(nounwind, "no store declaration to borrow attributes from")
        readonly = attrs["dx.op.cbufferLoadLegacy.f32"]
        for op, decl, attr in (
                ("allocateRayQuery", "declare i32 @dx.op.allocateRayQuery(i32, i32)", nounwind),
                ("rayQuery_TraceRayInline", "declare void @dx.op.rayQuery_TraceRayInline(i32, i32, %dx.types.Handle, "
                 "i32, i32, float, float, float, float, float, float, float, float)", nounwind),
                ("rayQuery_Proceed.i1", "declare i1 @dx.op.rayQuery_Proceed.i1(i32, i32)", nounwind),
                ("rayQuery_StateScalar.i32", "declare i32 @dx.op.rayQuery_StateScalar.i32(i32, i32)", readonly)):
            if f"dx.op.{op}" not in attrs:
                extra.append(f"{decl} {attr}")
    readonly = attrs["dx.op.cbufferLoadLegacy.f32"]
    if "@dx.op.cbufferLoadLegacy.i32(" in text and "dx.op.cbufferLoadLegacy.i32" not in attrs:
        extra.append("declare %dx.types.CBufRet.i32 @dx.op.cbufferLoadLegacy.i32(i32, %dx.types.Handle, i32) "
                     f"{readonly}")
    if "@dx.op.textureLoad.f32(" in text and "dx.op.textureLoad.f32" not in attrs:
        extra.append("declare %dx.types.ResRet.f32 @dx.op.textureLoad.f32(i32, %dx.types.Handle, i32, i32, i32, i32, "
                     f"i32, i32, i32) {readonly}")
    if "@dx.op.textureGather.f32(" in text and "dx.op.textureGather.f32" not in attrs:
        extra.append("declare %dx.types.ResRet.f32 @dx.op.textureGather.f32(i32, %dx.types.Handle, %dx.types.Handle, "
                     f"float, float, float, float, i32, i32, i32) {readonly}")
    wave_ops = "@dx.op.waveReadLaneFirst.f32(" in text and "dx.op.waveReadLaneFirst.f32" not in attrs
    if wave_ops:  # (Emitter.uniform)
        check_uniform_reads(text)
        if "nounwind" not in groups:
            groups["nounwind"] = f"#{max(int(g[1:]) for g in groups.values()) + 1}"
            text += f"\nattributes {groups['nounwind']} = {{ nounwind }}\n"
        extra.append(f"declare float @dx.op.waveReadLaneFirst.f32(i32, float) {groups['nounwind']}")
    for op, decl in (("legacyF32ToF16", "i32 @dx.op.legacyF32ToF16(i32, float)"),
                     ("legacyF16ToF32", "float @dx.op.legacyF16ToF32(i32, i32)")):
        if f"@dx.op.{op}(" in text and f"dx.op.{op}" not in attrs:
            extra.append(f"declare {decl} {attrs['dx.op.unary.f32']}")
    if "@dx.op.getDimensions(" in text and "dx.op.getDimensions" not in attrs:
        extra.append(f"declare %dx.types.Dimensions @dx.op.getDimensions(i32, %dx.types.Handle, i32) {readonly}")
    if "@dx.op.rawBufferLoad.f32(" in text and "dx.op.rawBufferLoad.f32" not in attrs:
        need("%dx.types.ResRet.f32 = type" in text, "no ResRet.f32 type for rawBufferLoad")
        extra.append("declare %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32, %dx.types.Handle, i32, i32, i8, i32) "
                     f"{attrs['dx.op.cbufferLoadLegacy.f32']}")
    if extra:
        last_decl = max(m.end() for m in re.finditer(r"^declare .*$", text, re.M))
        text = text[:last_decl] + "\n" + "\n".join(extra) + text[last_decl:]

    # ---- our cbuffers in the resource metadata
    ours = [("%CBufferAtmosphereMod", 0, MOD_PARAMS_SIZE)]
    types = ("\n%struct.AtmosphereModParams = type { i32, i32, <2 x i32>, [3 x <4 x float>] }"
             "\n%CBufferAtmosphereMod = type { %struct.AtmosphereModParams }")
    if cloud:
        ours.append(("%CBufferAtmosphereModCloud", 1, CLOUD_PARAMS_SIZE))
        types += ("\n%struct.AtmosphereModCloud = type { [8 x <4 x float>] }"
                  "\n%CBufferAtmosphereModCloud = type { %struct.AtmosphereModCloud }")
    if debug_uav and "%struct.RWByteAddressBuffer = type" not in text:
        types += "\n%struct.RWByteAddressBuffer = type { i32 }"
    if "@dx.op.getDimensions(" in text and "%dx.types.Dimensions = type" not in text:
        types += "\n%dx.types.Dimensions = type { i32, i32, i32, i32 }"
    if "@dx.op.cbufferLoadLegacy.i32(" in text and "%dx.types.CBufRet.i32 = type" not in text:
        types += "\n%dx.types.CBufRet.i32 = type { i32, i32, i32, i32 }"
    if "%dx.types.CBufRet.f32 = type" not in text:
        types += "\n%dx.types.CBufRet.f32 = type { float, float, float, float }"
    last_type = max(m.end() for m in re.finditer(r"^%[^\n]+ = type [^\n]+$", text, re.M))
    text = text[:last_type] + types + text[last_type:]
    res = re.search(r"^!dx\.resources = !\{!(\d+)\}$", text, re.M)
    need(res, "no !dx.resources")
    lists = re.search(rf"^!{res[1]} = !\{{(.*)\}}$", text, re.M)
    srv, uav, cbv, smp = [x.strip() for x in lists[1].split(",")]
    next_md = max(int(n) for n in re.findall(r"^!(\d+) = ", text, re.M)) + 1
    if cbv == "null":
        cb_ids, cbv_line = [], None
    else:
        cbv_line = re.search(rf"^{re.escape(cbv)} = !\{{(.*)\}}$", text, re.M)
        cb_ids = [int(re.search(rf"^{re.escape(e.strip())} = !\{{i32 (\d+),", text, re.M)[1])
                  for e in cbv_line[1].split(",")]
    first_id = max(cb_ids, default=-1) + 1
    entries = [f"!{next_md + k} = !{{i32 {first_id + k}, {name}* undef, !\"\", "
               f"i32 {MOD_SPACE}, i32 {register}, i32 1, i32 {size}, null}}"
               for k, (name, register, size) in enumerate(ours)]
    refs = ", ".join(f"!{next_md + k}" for k in range(len(ours)))
    if cbv_line is None:
        new_list = f"!{next_md + len(ours)} = !{{{refs}}}"
        text = text.replace(lists[0], f"!{res[1]} = !{{{srv}, {uav}, !{next_md + len(ours)}, {smp}}}")
        text += "\n" + "\n".join(entries) + "\n" + new_list + "\n"
    else:
        text = text.replace(cbv_line[0], f"{cbv} = !{{{cbv_line[1]}, {refs}}}")
        text += "\n" + "\n".join(entries) + "\n"

    if debug_uav:
        res = re.search(r"^!dx\.resources = !\{!(\d+)\}$", text, re.M)
        lists = re.search(rf"^!{res[1]} = !\{{(.*)\}}$", text, re.M)
        srv, uav, cbv, smp = [x.strip() for x in lists[1].split(",")]
        md = max(int(n) for n in re.findall(r"^!(\d+) = ", text, re.M)) + 1
        if uav == "null":
            uav_ids, uav_line = [], None
        else:
            uav_line = re.search(rf"^{re.escape(uav)} = !\{{(.*)\}}$", text, re.M)
            uav_ids = [int(re.search(rf"^{re.escape(e.strip())} = !\{{i32 (\d+),", text, re.M)[1])
                       for e in uav_line[1].split(",")]
        entry = (f"!{md} = !{{i32 {max(uav_ids, default=-1) + 1}, %struct.RWByteAddressBuffer* undef, !\"\", "
                 f"i32 {MOD_SPACE}, i32 0, i32 1, i32 11, i1 false, i1 false, i1 false, null}}")
        if uav_line is None:
            text = text.replace(lists[0], f"!{res[1]} = !{{{srv}, !{md + 1}, {cbv}, {smp}}}")
            text += entry + "\n" + f"!{md + 1} = !{{!{md}}}\n"
        else:
            text = text.replace(uav_line[0], f"{uav} = !{{{uav_line[1]}, !{md}}}")
            text += entry + "\n"
        # the entry point's shader flags (tag 0) must declare raw buffer use
        flags = list(re.finditer(r"!\{i32 0, i64 (\d+)", text))
        need(len(flags) == 1, f"{len(flags)} shader-flag entries")
        f = flags[0]
        # ... and, outside the pixel and compute stages, UAVs at every stage (the light points' capture)
        every = 0 if re.search(r'^!\d+ = !\{!"(ps|cs)", i32 6, i32 \d+\}$', text, re.M) else 0x10000
        text = text[:f.start(1)] + str(int(f[1]) | 0x10 | every) + text[f.end(1):]

    if ray_query:
        # MSFS's TLAS as t0 space50 (RaytracingAccelerationStructure, resource kind 16)
        if "%struct.RaytracingAccelerationStructure = type" not in text:
            last_type = max(m.end() for m in re.finditer(r"^%[^\n]+ = type [^\n]+$", text, re.M))
            text = text[:last_type] + "\n%struct.RaytracingAccelerationStructure = type { i32 }" + text[last_type:]
        res = re.search(r"^!dx\.resources = !\{!(\d+)\}$", text, re.M)
        lists = re.search(rf"^!{res[1]} = !\{{(.*)\}}$", text, re.M)
        srv, uav, cbv, smp = [x.strip() for x in lists[1].split(",")]
        md = max(int(n) for n in re.findall(r"^!(\d+) = ", text, re.M)) + 1
        if srv == "null":
            srv_ids, srv_line = [], None
        else:
            srv_line = re.search(rf"^{re.escape(srv)} = !\{{(.*)\}}$", text, re.M)
            srv_ids = [int(re.search(rf"^{re.escape(e.strip())} = !\{{i32 (\d+),", text, re.M)[1])
                       for e in srv_line[1].split(",")]
        entry = (f"!{md} = !{{i32 {max(srv_ids, default=-1) + 1}, %struct.RaytracingAccelerationStructure* undef, "
                 f"!\"\", i32 {MOD_SPACE}, i32 0, i32 1, i32 16, i32 0, !{md + 1}}}\n!{md + 1} = !{{i32 0, i32 4}}\n")
        if srv_line is None:
            text = text.replace(lists[0], f"!{res[1]} = !{{!{md + 2}, {uav}, {cbv}, {smp}}}")
            text += entry + f"!{md + 2} = !{{!{md}}}\n"
        else:
            text = text.replace(srv_line[0], f"{srv} = !{{{srv_line[1]}, !{md}}}")
            text += entry
        # ... and the shader flags declare inline ray tracing (RaytracingTier1_1)
        flags = list(re.finditer(r"!\{i32 0, i64 (\d+)", text))
        need(len(flags) == 1, f"{len(flags)} shader-flag entries")
        f = flags[0]
        text = text[:f.start(1)] + str(int(f[1]) | 0x2000000) + text[f.end(1):]

    if wave_ops:
        # ... and wave intrinsics (WaveOps)
        flags = list(re.finditer(r"!\{i32 0, i64 (\d+)", text))
        need(len(flags) == 1, f"{len(flags)} shader-flag entries")
        f = flags[0]
        text = text[:f.start(1)] + str(int(f[1]) | 0x80000) + text[f.end(1):]

    return text


def trace_segment(ir: Ir, height: str):
    """From a march sample's height above the planet, recover the segment's
    ends (t0, t1), the ray's origin and direction and the planet radius R by
    data flow. The sample sits at the segment's midpoint."""
    kind, length, radius = ir.binops.get(height, (None, None, None))
    need(kind == "fsub" and length in ir.unary and ir.unary[length][0] == OP_SQRT,
         f"{height}: height is not |p| - R")
    square_sum = ir.unary[length][1]
    if square_sum in ir.dot3:
        a = ir.dot3[square_sum]
        need(a[:3] == a[3:], f"{square_sum}: not dot(p, p)")
        comps = list(a[:3])
    else:
        def leaves(v):
            if v in ir.binops and ir.binops[v][0] == "fadd":
                return leaves(ir.binops[v][1]) + leaves(ir.binops[v][2])
            if v in ir.fmad and ir.fmad[v][0] == ir.fmad[v][1]:  # FMad(x, x, rest)
                return [("sq", ir.fmad[v][0])] + leaves(ir.fmad[v][2])
            return [("leaf", v)]
        comps = []
        for k, v in leaves(square_sum):
            if k == "sq":
                comps.append(v)
            else:
                need(v in ir.binops and ir.binops[v][0] == "fmul" and ir.binops[v][1] == ir.binops[v][2],
                     f"{v}: not a squared component")
                comps.append(ir.binops[v][1])
    # (2 components where the march starts on an axis with a zero direction
    # component there, as the LUT passes do: the zero one is folded away)
    need(len(comps) in (2, 3), f"{square_sum}: {len(comps)} components")

    # Each component is o + tmid * d, in either compiled form, or just tmid * d
    # (a zero origin component).
    terms = []
    for c in comps:
        if c in ir.fmad:
            x, y, o = ir.fmad[c]
            terms.append(({x, y}, o))
        elif c in ir.binops and ir.binops[c][0] == "fmul":
            terms.append(({ir.binops[c][1], ir.binops[c][2]}, 0.0))
        else:
            need(c in ir.binops and ir.binops[c][0] == "fadd", f"{c}: component is not o + t * d")
            _, a, b = ir.binops[c]
            prod, o = (a, b) if a in ir.binops and ir.binops[a][0] == "fmul" else (b, a)
            need(prod in ir.binops and ir.binops[prod][0] == "fmul", f"{c}: no t * d")
            terms.append(({ir.binops[prod][1], ir.binops[prod][2]}, o))
    common = set.intersection(*(f for f, _ in terms))
    need(len(common) == 1, "no common ray parameter in the sample position")
    tmid = common.pop()
    direction = [(f - {tmid}).pop() for f, _ in terms] + [0.0] * (3 - len(terms))
    origin = [o for _, o in terms] + [0.0] * (3 - len(terms))

    if tmid in ir.fmad:
        x, y, t0 = ir.fmad[tmid]
        dt = x if y == "5.000000e-01" else y
    else:
        need(tmid in ir.binops and ir.binops[tmid][0] == "fadd", f"{tmid}: not t0 + dt / 2")
        _, a, b = ir.binops[tmid]
        half, t0 = (a, b) if a in ir.binops and "5.000000e-01" in ir.binops[a][1:] else (b, a)
        need(half in ir.binops and "5.000000e-01" in ir.binops[half][1:], f"{tmid}: no dt * 0.5")
        dt = [op for op in ir.binops[half][1:] if op != "5.000000e-01"][0]
    need(dt in ir.binops and ir.binops[dt][0] == "fsub" and ir.binops[dt][2] == t0, f"{dt}: not t1 - t0")
    return t0, ir.binops[dt][1], origin, direction, radius


def emit_boundary_layer_average(em: "Emitter", segment, midpoint_bl: str, top: str = "%mod.T1",
                                amount: str = "%mod.T3") -> str:
    """Boundary-layer density averaged over the march segment, as
    in our medium model: (F(h1) - F(h0)) / (h1 - h0)
    for F the layer's antiderivative over height; the midpoint value when the
    segment is nearly level. top, amount: T1 and T3 (the haze field's, there)."""
    t0, t1, origin, direction, radius = segment

    def height(t):
        q = [em.mad(t, direction[c], origin[c]) for c in range(3)]
        return em.sub(em.sqrt(em.mad(q[2], q[2], em.mad(q[1], q[1], em.mul(q[0], q[0])))), radius)

    h0, h1 = height(t0), height(t1)
    return emit_boundary_layer_between(em, h0, emit_boundary_layer_terms(em, h0, top),
                                       h1, emit_boundary_layer_terms(em, h1, top), midpoint_bl, amount)


def emit_boundary_layer_terms(em: "Emitter", h: str, top: str = "%mod.T1") -> tuple[str, str]:
    """The parts of F(h) = T3 * (min(h, T1) - edge * tail) at one height:
    (min(h, T1), tail) with tail = ln(1 + e^-|x|) = SoftplusTail(x), x = (h - T1) / edge."""
    x = em.mul(em.sub(h, top), "%mod.ied")
    log2_tail = em.unary(23, em.add(em.exp2(em.mul(em.unary(6, x), -LOG2E_F)), 1.0))  # log2(1 + e^-|x|)
    return em.min(h, top), em.mul(log2_tail, 0.6931471805599453)


def emit_boundary_layer_between(em: "Emitter", h0: str, terms0, h1: str, terms1, midpoint_bl: str,
                                amount: str = "%mod.T3") -> str:
    """(F(h1) - F(h0)) / (h1 - h0), or the midpoint value when the segment is
    nearly level; the difference grouped as BoundaryLayerIntegralBetween in
    the model, so that nothing cancels."""
    dh = em.sub(h1, h0)
    sloped = em.cmp("ogt", em.unary(6, dh), 0.01)
    below = em.sub(terms1[0], terms0[0])
    difference = em.mul(amount, em.sub(below, em.mul("%mod.edge", em.sub(terms1[1], terms0[1]))))
    average = em.div(difference, em.select(sloped, dh, 1.0))
    return em.select(sloped, average, midpoint_bl)


# The medium's per-flight values from the prologue that the haze field replaces at a march sample.
HAZE_GLOBALS = {"T1": "%mod.T1", "T3": "%mod.T3", "T4": "%mod.T4", "ftk": "%mod.ftk", "brown": "%mod.brown",
                "spec0": "%mod.spec0", "spec1": "%mod.spec1", "spec2": "%mod.spec2"}


def emit_haze_field(em: "Emitter", segment, glob_binding: str) -> dict:
    """The haze field (HAZE_ROWS) at the march segment's midpoint: HAZE_GLOBALS' values from the
    stations' rows by inverse distance, the prologue's where no station counts. The sample's
    planet direction: MSFS's planet rows (Global[110..112]) take a world offset from the camera
    (m) to the unit sphere, the camera's direction in .w; the offset is t * direction (km; the
    march starts at the camera below the atmosphere's top). Only in the guarded block of
    guard_block: the table's loads need the buffer bound."""
    t0, t1, _, direction, _ = segment
    glob = em.handle(glob_binding, 4800)
    rows = [em.load(glob, 110 + r) for r in range(3)]
    tm = em.mul(em.add(t0, t1), 500.0)  # the midpoint, m
    p = []
    for r in range(3):
        c = [em.ext(rows[r], k) for k in range(4)]
        along = em.mad(direction[2], c[2], em.mad(direction[1], c[1], em.mul(direction[0], c[0])))
        p.append(em.mad(along, tm, c[3]))
    inv = em.unary(25, em.mad(p[2], p[2], em.mad(p[1], p[1], em.mul(p[0], p[0]))))  # rsqrt
    p = [em.mul(x, inv) for x in p]
    bind = em.new(f"call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                  f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
    uav = em.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {bind}, "
                 "%dx.types.ResourceProperties { i32 4107, i32 0 })")
    rr = "%dx.types.ResRet.f32"

    def raw(offset):
        r = em.new(f"call {rr} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, i32 {offset}, "
                   "i32 undef, i8 15, i32 4)")
        return [em.new(f"extractvalue {rr} {r}, {k}") for k in range(4)]

    soft = (HAZE_IDW_KM * 1000.0 / EARTH_RADIUS_M) ** 2  # (d / R)^2 on the unit sphere
    sums, total = [None] * 6, None
    for i in range(ANCHOR_STATIONS):
        s = raw(ANCHOR_TABLE + 16 + 16 * i)
        second = raw(HAZE_ROWS + HAZE_ROW_BYTES * i + 16)
        values = raw(HAZE_ROWS + HAZE_ROW_BYTES * i) + second[:2]
        d = [em.sub(p[k], s[k]) for k in range(3)]
        b = em.div(em.mul(s[3], second[2]), em.add(em.mad(d[2], d[2], em.mad(d[1], d[1], em.mul(d[0], d[0]))), soft))
        sums = [em.mul(b, v) if acc is None else em.mad(b, v, acc) for acc, v in zip(sums, values)]
        total = b if total is None else em.add(total, b)
    counts = em.cmp("ogt", total, 0.0)
    inv_total = em.div(1.0, em.select(counts, total, 1.0))
    t1_, t3, t4, t5, t6, t10 = (em.mul(x, inv_total) for x in sums)
    ae = em.min(em.max(t10, 0.0), 3.0)
    field = {"T1": t1_, "T3": t3, "T4": t4, "ftk": em.div(NEG_LOG2E, em.max(t5, 0.001)),
             "brown": em.mul("%mod.mix", t6)}
    for c in range(3):
        field[f"spec{c}"] = em.mad(em.sub(em.exp2(em.mul(ae, AEROSOL_SPECTRAL_LOG2[c])), 1.0), "%mod.mix", 1.0)
    return {k: em.select(counts, v, HAZE_GLOBALS[k]) for k, v in field.items()}


def guard_block(ir: Ir, at: int, cond: str, body: list[str], outputs: dict, tag: str,
                entry: bool = False) -> tuple[list, dict, list]:
    """Splits the block holding line `at` just before it, so that `body` runs only where cond
    holds: outputs {name: (value from body, value otherwise)} come out of a join block's phis.
    Returns the lines to put before line `at`, the joined names, and the edits of the phis in
    the block's successors (its tail, with the terminator, is now the join block). entry: the
    block may be the entry block (unnamed: %0, before the first value %1)."""
    j = at
    label_re = re.compile(r"; <label>:(\d+)|([\w.]+):\s*$")  # dxc's numbered blocks, or our named ones
    while not label_re.match(ir.lines[j]) and not ir.lines[j].startswith("define "):
        j -= 1
        need(j > 0, f"line {at}: no block")
    if ir.lines[j].startswith("define "):
        need(entry and "()" in ir.lines[j] and "%0" not in ir.defs, f"line {at}: in the entry block")
        head = "%0"
    else:
        m = label_re.match(ir.lines[j])
        head = "%" + (m[1] or m[2])
    k = at
    while not re.match(r"\s+(br|ret|switch) ", ir.lines[k]):
        k += 1
    go, join = f"%mod.{tag}.go", f"%mod.{tag}.join"
    lines = [f"  br i1 {cond}, label {go}, label {join}", "", f"{go[1:]}:", *body, f"  br label {join}", "",
             f"{join[1:]}:"]
    names = {}
    for n, (a, b) in outputs.items():
        names[n] = f"%mod.{tag}.{n}"
        lines.append(f"  {names[n]} = phi float [ {a}, {go} ], [ {b}, {head} ]")
    edits = []
    phi_line, from_head = re.compile(rf"\s+{V} = phi "), re.compile(rf"\[ ([^\[\]]+?), {re.escape(head)} \]")
    for label in sorted(set(re.findall(r"label (%[\w.]+)", ir.lines[k]))):
        numbered, named = re.compile(rf"; <label>:{re.escape(label[1:])}\b"), f"{label[1:]}:"
        top = [i for i, l in enumerate(ir.lines) if numbered.match(l) or l.rstrip() == named]
        need(len(top) == 1, f"no block {label}")
        i = top[0] + 1
        while phi_line.match(ir.lines[i]):
            new = from_head.sub(rf"[ \1, {join} ]", ir.lines[i])
            if new != ir.lines[i]:
                edits.append((i, [new]))
            i += 1
    return lines, names, edits


def guard_run(ir: Ir, start: int, end: int, cond: str, tag: str, otherwise: dict | None = None,
              keep: bool = False) -> dict:
    """Moves the lines [start, end) of one block behind a branch on cond (guard_block): the values they define
    that are used elsewhere come out of the join block's phis, as `otherwise` gives them (name -> value; 0 by
    default) where cond doesn't hold, and their uses elsewhere are renamed to the phis. For code whose result is
    blended away while its setting is off: off, it's skipped instead of computed. Returns {name: phi}. keep: the
    phis take the values' own names instead (inside, they're renamed name.g), so nothing outside changes."""
    body = ir.lines[start:end]
    need(body and all(re.match(rf"\s+{V} = ", l) and " = phi " not in l for l in body),
         f"{tag}: lines {start}-{end} aren't one run of values")
    defined = [re.match(rf"\s+({V}) = ", l)[1] for l in body]
    rest = set(re.findall(rf"{V}", "\n".join(ir.lines[:start] + ir.lines[end:])))  # (the names used outside)
    used = [n for n in defined if n in rest]
    otherwise = otherwise or {}
    need(set(otherwise) <= set(used), f"{tag}: {sorted(set(otherwise) - set(used))} not used outside")
    inner = {n: f"{n}.g" if keep else n for n in used}
    if keep and used:
        pat = re.compile("|".join(rf"{re.escape(n)}(?![\w.])" for n in sorted(used, key=len, reverse=True)))
        body = [pat.sub(lambda m: inner[m[0]], l) for l in body]
    outputs = {f"o{k}": (inner[n], otherwise.get(n, "0.000000e+00")) for k, n in enumerate(used)}
    lines, names, edits = guard_block(ir, start, cond, body, outputs, tag)
    for i, new in edits:  # (its successors' phis, line for line: before the splice)
        ir.lines[i:i + 1] = new
    if keep:  # (the join's phis take the values' own names)
        phi_of = {f"  {names[f'o{k}']} = phi ": f"  {n} = phi " for k, n in enumerate(used)}
        lines = [next((l.replace(a, b, 1) for a, b in phi_of.items() if l.startswith(a)), l) for l in lines]
        ir.lines[start:end] = lines
        ir.reindex()
        return {n: n for n in used}
    ir.lines[start:end] = lines
    joined = {n: names[f"o{k}"] for k, n in enumerate(used)}
    if joined:
        pat = re.compile("|".join(rf"{re.escape(n)}(?![\w.])" for n in sorted(joined, key=len, reverse=True)))
        for i, line in enumerate(ir.lines):
            if not start <= i < start + len(lines) and "%" in line:
                ir.lines[i] = pat.sub(lambda m: joined[m[0]], line)
    ir.reindex()
    return joined


def haze_field_lines(ir: Ir, at: int, site: dict, tag: str) -> tuple[list, dict, list]:
    """The haze field at a march site (emit_haze_field), guarded by DebugCapture bits 6 and 9 and
    the model on, before line `at` (guard_block): (lines, HAZE_GLOBALS' names there, edits)."""
    glob = {b for b, size in ir.cbs.values() if size == 4800}
    need(len(glob) == 1, f"{len(glob)} Global (4800 B) cbuffer bindings")
    em = Emitter(f"{tag}.")
    flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    want = DEBUG_BUFFER_16MB | DEBUG_HAZE_FIELD
    bits = em.new(f"icmp eq i32 {em.new(f'and i32 {flags}, {want}')}, {want}")
    cond = em.new(f"and i1 {bits}, {em.new('xor i1 %mod.off, true')}")
    pre = em.lines
    body = Emitter(f"{tag}.f")
    field = emit_haze_field(body, site["segment"], glob.pop())
    lines, names, edits = guard_block(ir, at, cond, body.lines,
                                      {k: (field[k], HAZE_GLOBALS[k]) for k in HAZE_GLOBALS}, tag)
    return pre + lines, names, edits


def find_medium(ir: Ir, no_phase: bool = False):
    """Locate the inline medium by data flow: the march sites (densities,
    coefficient products, ozone, extinction sums, the march segment) and the
    HG phases. Returns (sites, phases). A pass that only computes extinction
    (the transmittance LUT) has no Mie scattering products; with no_phase
    (the transmittance and multiple-scattering LUTs) it needs no HG phase."""
    need(ir.atmo_handles, "no SkyAtmosphere cbuffer (208 bytes)")

    # ---- the inline medium: the Mie and Rayleigh density exponentials
    def density_exp(reg):
        found = []
        for name, (op, arg) in ir.unary.items():
            if op != OP_EXP or arg not in ir.binops:
                continue
            kind, a, b = ir.binops[arg]
            if kind != "fmul":
                continue
            for scale, other in ((a, b), (b, a)):
                if ir.atmo(scale) == (reg, 3):
                    found.append((name, other))
        return found

    mie = density_exp(4)
    ray = density_exp(5)
    need(mie, "no Mie density")
    sites = []
    for mie_exp, h2 in mie:
        kind, a, b = ir.binops.get(h2, (None, None, None))
        need(kind == "fmul" and LOG2E in (a, b), f"{mie_exp}: Mie density argument is not h * log2e")
        height = b if a == LOG2E else a
        ray_exp = [r for r, arg in ray if arg == h2]
        need(len(ray_exp) == 1, f"{mie_exp}: no matching Rayleigh density")
        sites.append({"mie": mie_exp, "h": height, "ray": ray_exp[0], "segment": trace_segment(ir, height)})

    def products(coeff_reg, factor, optional=False):
        """fmul(c<coeff_reg>.c, factor) for c = 0..2 -> {c: (product, coefficient)};
        with optional, {} where there are none."""
        out = {}
        for name, (kind, a, b) in ir.binops.items():
            if kind != "fmul":
                continue
            for coeff, other in ((a, b), (b, a)):
                rc = ir.atmo(coeff)
                if other == factor and rc is not None and rc[0] == coeff_reg and rc[1] < 3:
                    need(rc[1] not in out, f"two products of c{coeff_reg}.{rc[1]} and {factor}")
                    out[rc[1]] = (name, coeff)
        if optional and not out:
            return out
        need(sorted(out) == [0, 1, 2], f"products of c{coeff_reg} and {factor}: found {sorted(out)}")
        return out

    for site in sites:
        site["ray_p"] = products(1, site["ray"])
        site["mie_scat_p"] = products(2, site["mie"], optional=True)  # (none in an extinction-only pass)
        site["mie_ext_p"] = products(3, site["mie"])
        # Ozone: the products with c0.xyz after the Mie density.
        candidates = set()
        for k, a, b in ir.binops.values():
            if k == "fmul":
                for coeff, other in ((a, b), (b, a)):
                    if (ir.atmo(coeff) or (-1,))[0] == 0:
                        candidates.add(other)
        ozone = [c for c in candidates if c in ir.unary and ir.unary[c][0] == OP_SATURATE
                 and ir.defs[c] > ir.defs[site["mie"]]]
        need(ozone, f"{site['mie']}: no ozone density")
        site["ozo"] = min(ozone, key=lambda c: ir.defs[c])
        site["ozo_p"] = products(0, site["ozo"])

        # Extinction: the fadd tree holding the ozone, Rayleigh and Mie-extinction products.
        site["ext"] = {}
        for c in range(3):
            want = {site["ozo_p"][c][0], site["ray_p"][c][0], site["mie_ext_p"][c][0]}

            def leaves(v):
                if v in ir.binops and ir.binops[v][0] == "fadd":
                    return leaves(ir.binops[v][1]) | leaves(ir.binops[v][2])
                return {v}

            node = site["ozo_p"][c][0]
            while not want <= leaves(node):
                ups = [ir.def_name(i) for i in ir.users(node)
                       if DEFINE.match(ir.lines[i]) and ir.def_name(i) in ir.binops
                       and ir.binops[ir.def_name(i)][0] == "fadd"]
                need(len(ups) == 1, f"extinction sum for channel {c}: {len(ups)} fadd users of {node}")
                node = ups[0]
            need(leaves(node) == want, f"extinction sum for channel {c} has extra terms")
            site["ext"][c] = node
        site["c2g"] = site["mie_scat_p"][1][1] if site["mie_scat_p"] else None  # (else loaded by the patch)

    # ---- HG phase: (1 - g^2) / (sqrt(d) * 4pi * d), g = MiePhaseG (c1.w)
    g_values = {v for v in ir.extracts if ir.atmo(v) == (1, 3)}
    g2 = {n for n, (k, a, b) in ir.binops.items() if k == "fmul" and a == b and a in g_values}
    numer = {n for n, (k, a, b) in ir.binops.items()
             if k == "fsub" and b in g2 and not a.startswith("%") and float(a) == 1.0}
    phases = []
    for name, (kind, a, b) in ir.binops.items():
        if kind == "fdiv" and a in numer:
            # find cos(theta) in the denominator (its factors come in either order)
            two = find_operand(ir, b, lambda v: v in ir.binops and ir.binops[v][0] == "fmul"
                               and "2.000000e+00" in ir.binops[v][1:])
            need(two, f"{name}: HG phase without cos * 2")
            x = [op for op in ir.binops[two][1:] if op != "2.000000e+00"][0]
            if x in ir.binops and ir.binops[x][0] == "fmul" and set(ir.binops[x][1:]) & g_values:
                x = [op for op in ir.binops[x][1:] if op not in g_values][0]
            g_value = ir.binops[ir.binops[a][2]][1]  # 1 - g*g -> g*g -> g
            phases.append((name, x, g_value))
    need(phases or no_phase, "no HG phase")
    return sites, phases


def quadratic_march_edits(ir: Ir, segment) -> tuple[list, tuple]:
    """A march with N evenly spaced segments, t0 = tMax / N * s and t1 = min(tMax / N * (s + 1),
    tMax), respaced quadratically: t = tMax (s / N)^2, so its first segments resolve the haze
    near the start instead of spanning ~50 km of it (the multiple-scattering LUT's 20 segments
    reach the top of the atmosphere). Stock with the model off. Returns the edits and the
    segment with the new ends (%mod.q.t0, %mod.q.t1)."""
    t0, t1, origin, direction, radius = segment
    k0 = ir.binops.get(t0)
    need(k0 and k0[0] == "fmul", f"{t0}: t0 is not a product")
    step = next((a for a in k0[1:] if a in ir.binops and ir.binops[a][0] == "fmul"
                 and any(not x.startswith("%") for x in ir.binops[a][1:])), None)
    need(step, f"{t0}: no tMax / N factor")
    s0 = [a for a in k0[1:] if a != step][0]
    inv_n = next(x for x in ir.binops[step][1:] if not x.startswith("%"))
    t_max = next(x for x in ir.binops[step][1:] if x.startswith("%"))
    need(t1 in ir.defs and re.search(rf"@dx\.op\.binary\.f32\(i32 36, float (%[\w.]+), float {re.escape(t_max)}\)",
                                     ir.lines[ir.defs[t1]]), f"{t1}: not min(..., tMax)")
    end = re.search(r"@dx\.op\.binary\.f32\(i32 36, float (%[\w.]+),", ir.lines[ir.defs[t1]])[1]
    k1 = ir.binops.get(end)
    need(k1 and k1[0] == "fmul" and step in k1[1:], f"{end}: t1 is not tMax / N * (s + 1)")
    s1 = [a for a in k1[1:] if a != step][0]
    lines = [
        f"  %mod.q.u0 = fmul fast float {s0}, {inv_n}",
        f"  %mod.q.u1 = fmul fast float {s1}, {inv_n}",
        f"  %mod.q.a0 = fmul fast float {t0}, %mod.q.u0",
        f"  %mod.q.b1 = fmul fast float {end}, %mod.q.u1",
        f"  %mod.q.a1 = call float @dx.op.binary.f32(i32 36, float %mod.q.b1, float {t_max})",
        f"  %mod.q.t0 = select i1 %mod.off, float {t0}, float %mod.q.a0",
        f"  %mod.q.t1 = select i1 %mod.off, float {t1}, float %mod.q.a1",
    ]
    at = ir.defs[t1]
    need(ir.defs[t0] < at, "t0 after t1")
    edits = [(at, [ir.lines[at]] + lines)]
    for name, new in ((t0, "%mod.q.t0"), (t1, "%mod.q.t1")):
        for i in ir.users(name):
            need(i > at, f"{name} used before t1 is defined")
            if i not in [e[0] for e in edits]:
                edits.append((i, [re.sub(re.escape(name) + r"(?![\w.])", new, ir.lines[i])]))
            else:  # (a line using both)
                j = [e[0] for e in edits].index(i)
                edits[j] = (i, [re.sub(re.escape(name) + r"(?![\w.])", new, edits[j][1][0])])
    return edits, ("%mod.q.t0", "%mod.q.t1", origin, direction, radius)


# The multiple-scattering LUT's height rows. MSFS's (Hillaire's) 32 rows are linear in height,
# 3.2 km apart, row 0 at 1 km (kPlanetRadiusOffset added in uv): a boundary layer of 1-2 km lies
# between row 0 and row 1 (4.2 km, above it), so the light inside a dense haze was a blend
# with the bluish light above it, and dust and smoke looked grey (notes/weather-feed.md, haze
# colour). Ours: row k at H (k / 31)^2 + MS_ROWS_FLOOR_KM (0, 0.1, 0.4, 0.9, 1.7, 2.6 km ...),
# read back at v = sqrt(h / H). Only the five passes that read the LUT (all 8,350 stock shaders
# scanned) and the one that writes it change, all with the model mix.
MS_LUT_SUBUV = "0x3FEF07C200000000"  # 32 / 33: FromUnitToSubUvs for the 32-texel LUT (used to find it)
MS_ROWS_FLOOR_KM = 0.01


def ms_rows_read_edits(ir: Ir) -> list:
    """The LUT's lookups, v = (sat((|p| - R) / H) + 1/64) * 32/33 with H = AtmosphereHeight (c8.x):
    the height fraction f becomes sqrt(f) (MS_LUT_SUBUV, above), with the model on."""
    edits = []
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or MS_LUT_SUBUV not in (a, b):
            continue
        add = a if b == MS_LUT_SUBUV else b
        k = ir.binops.get(add)
        if not k or k[0] != "fadd" or "1.562500e-02" not in k[1:]:
            continue
        f = [x for x in k[1:] if x != "1.562500e-02"][0]
        if f not in ir.unary or ir.unary[f][0] != OP_SATURATE:
            continue
        q = ir.binops.get(ir.unary[f][1])
        if not q or q[0] != "fdiv" or ir.atmo(q[2]) != (8, 0):
            continue  # (the sun-zenith coordinate)
        n = len(edits)
        i = ir.defs[add]
        edits.append((i, [f"  %mod.mr{n}.s = call float @dx.op.unary.f32(i32 24, float {f})",
                          f"  %mod.mr{n}.f = select i1 %mod.off, float {f}, float %mod.mr{n}.s",
                          re.sub(re.escape(f) + r"(?![\w.])", f"%mod.mr{n}.f", ir.lines[i], count=1)]))
    need(edits, "no multiple-scattering LUT lookup")
    return edits


def ms_rows_write_edit(ir: Ir, segment) -> tuple:
    """ch_multi_scatt: the texel's height, R + sat(y / 31 + 0.01) (H - 0.01) (the march's origin),
    becomes R + H (y / 31)^2 + MS_ROWS_FLOOR_KM, with the model on."""
    origin = [o for o in segment[2] if isinstance(o, str)]
    need(len(origin) == 1, "the LUT's origin is not on one axis")
    vh = origin[0]
    kind, a, b = ir.binops.get(vh, (None, None, None))
    need(kind == "fadd", f"{vh}: the height is not R + ...")
    prod, radius = (a, b) if a in ir.binops else (b, a)
    need(ir.atmo(radius) == (2, 3), f"{vh}: no BottomRadius")
    k = ir.binops.get(prod)
    need(k and k[0] == "fmul", f"{prod}: not (H - offset) * sat(...)")
    sat = [x for x in k[1:] if x in ir.unary and ir.unary[x][0] == OP_SATURATE]
    span = [x for x in k[1:] if x not in sat]
    need(len(sat) == 1 and span, f"{prod}: no saturated coordinate")
    ks = ir.binops.get(span[0])
    need(ks and ks[0] == "fadd" and any(ir.atmo(x) == (8, 0) for x in ks[1:]), f"{span[0]}: not H - offset")
    height = [x for x in ks[1:] if ir.atmo(x) == (8, 0)][0]
    coord = ir.unary[sat[0]][1]
    off = [x for x in ir.binops.get(coord, ("", "", ""))[1:] if not x.startswith("%")]
    need(len(off) == 1 and abs(literal_value(off[0]) - (0.01 - 0.5 / 31)) < 1e-5,
         f"{coord}: not y / 31 + 0.5 / 31 - 0.5 / 31 + 0.01")
    i = ir.defs[vh]
    old, stock = vh, ir.lines[i].replace(f"{vh} = ", "%mod.mw.stock = ", 1)
    return (i, [stock,
                f"  %mod.mw.u0 = fadd fast float {coord}, {f32(-0.01)}",
                "  %mod.mw.u = call float @dx.op.unary.f32(i32 7, float %mod.mw.u0)",
                "  %mod.mw.u2 = fmul fast float %mod.mw.u, %mod.mw.u",
                f"  %mod.mw.h = call float @dx.op.tertiary.f32(i32 46, float %mod.mw.u2, float {height}, "
                f"float {f32(MS_ROWS_FLOOR_KM)})",
                f"  %mod.mw.r = fadd fast float %mod.mw.h, {radius}",
                f"  {old} = select i1 %mod.off, float %mod.mw.stock, float %mod.mw.r"])


def patch_medium(text: str, no_phase: bool = False, white_balance: bool = False, far_slice: bool = False,
                 dump: str | None = None, field: bool = False, quadratic: bool = False,
                 ms_rows: str | None = None, tint: bool = False) -> tuple[str, str]:
    """Our medium (MediumSample in the model) in a pass's inline atmosphere
    march, and its HG phases (T9, the backscatter lobe). Options for the sky
    passes we patch instead of replacing:
      no_phase       the pass has no HG phase (the transmittance LUT, and the
                     multiple-scattering LUT with its isotropic phase);
      white_balance  the daylight white balance on the stored colour (C22,
                     the transmittance LUT; see SUN_WHITE_BALANCE);
      far_slice      the camera volume's far-slice stretch (T12, apply_far_slice);
      dump           a capture dump on thread 0: "sky_atmosphere" (region A)
                     or "camera" (region B), as the add-on reads them;
      field          the haze field (HAZE_ROWS) at every march sample: the
                     passes that march from the camera;
      quadratic      the march's evenly spaced segments respaced quadratically
                     (quadratic_march_edits; the multiple-scattering LUT);
      ms_rows        the multiple-scattering LUT's rows quadratic in height
                     (MS_LUT_SUBUV): "write" (the LUT) or "read" (its readers);
      tint           the camera volume's per-colour optical depth into the debug
                     buffer every frame, for the view march's haze colour
                     (append_tint_store, CLOUD_AP_FROM_VOLUME)."""
    ir = Ir(text)
    sites, phases = find_medium(ir, no_phase)
    if field:  # (guard_block splits each site's block as the stock IR has it)
        heads = [max(j for j in range(ir.defs[site["mie"]]) if ir.lines[j].startswith("; <label>:"))
                 for site in sites]
        need(len(set(heads)) == len(heads), "two march sites in one block")

    # ---- rewrite. Work from the bottom up so line indices stay valid.
    edits = []  # (line index, replacement lines)
    if ms_rows == "write":
        need(len(sites) == 1, f"ms_rows: {len(sites)} march sites")
        edits.append(ms_rows_write_edit(ir, sites[0]["segment"]))
    elif ms_rows == "read":
        edits += ms_rows_read_edits(ir)
    else:
        need(ms_rows is None, f"ms_rows: {ms_rows}?")
    if quadratic:
        need(len(sites) == 1, f"quadratic: {len(sites)} march sites")
        q_edits, sites[0]["segment"] = quadratic_march_edits(ir, sites[0]["segment"])
        edits += q_edits

    def rename_def(line_index, new_name):
        line = ir.lines[line_index]
        old = ir.def_name(line_index)
        return old, line.replace(old + " = ", new_name + " = ", 1)

    for s, site in enumerate(sites):
        p = f"%mod.s{s}."
        # Mie density
        i = ir.defs[site["mie"]]
        old, stock_line = rename_def(i, p + "dms")
        h = site["h"]
        # the haze field's values at this sample, else the prologue's
        hz, pre = HAZE_GLOBALS, []
        if field:
            pre, hz, phi_edits = haze_field_lines(ir, i, site, f"hz{s}")
            edits += phi_edits
        site["hz"] = hz
        em = Emitter(f"s{s}a")
        site["bla"] = emit_boundary_layer_average(em, site["segment"], f"{p}bl", hz["T1"], hz["T3"])
        edits.append((i, pre + [
            stock_line,
            f"  {p}blx0 = fsub fast float {h}, {hz['T1']}",
            f"  {p}blx = fmul fast float {p}blx0, %mod.blk",
            f"  {p}ble = call float @dx.op.unary.f32(i32 21, float {p}blx)",
            f"  {p}bld = fadd fast float {p}ble, 1.000000e+00",
            f"  {p}bl = fdiv fast float {hz['T3']}, {p}bld",
            *em.lines,
            f"  {p}ftx = fmul fast float {h}, {hz['ftk']}",
            f"  {p}fte = call float @dx.op.unary.f32(i32 21, float {p}ftx)",
            f"  {p}ft = fmul fast float {hz['T4']}, {p}fte",
            f"  {p}dmm0 = fadd fast float {site['bla']}, {p}ft",
            f"  {p}dmm1 = fsub fast float {p}dmm0, {p}dms",
            f"  {p}dmm = call float @dx.op.tertiary.f32(i32 46, float {p}dmm1, float %mod.mix, float {p}dms)",
            f"  {old} = select i1 %mod.off, float {p}dms, float {p}dmm",
        ]))
        # Rayleigh and ozone coefficients, lerped toward the fit by mix * T8
        # (the ozone's scaled to the column, %mod.ozr)
        for key, ref, tag in (("ray_p", [f32(v) for v in REFERENCE_RAYLEIGH], "ray"),
                              ("ozo_p", [f"%mod.ozr{c}" for c in range(3)], "ozo")):
            for c, (prod, coeff) in site[key].items():
                i = ir.defs[prod]
                new = f"{p}{tag}{c}"
                lhs, rhs = ir.lines[i].split(" = ", 1)
                edits.append((i, [
                    f"  {new}d = fsub fast float {ref[c]}, {coeff}",
                    f"  {new} = call float @dx.op.tertiary.f32(i32 46, float {new}d, float %mod.ref, float {coeff})",
                    lhs + " = " + re.sub(re.escape(coeff) + r"\b", new, rhs),
                ]))
        # Aerosol colour: Mie scattering and extinction coefficients times the
        # Angstrom spectral factor (exactly 1 at mix 0)
        for key, tag in (("mie_scat_p", "mies"), ("mie_ext_p", "miee")):
            for c, (prod, coeff) in site[key].items():
                i = ir.defs[prod]
                new = f"{p}{tag}{c}"
                lhs, rhs = ir.lines[i].split(" = ", 1)
                edits.append((i, [
                    f"  {new} = fmul fast float {coeff}, {hz[f'spec{c}']}",
                    lhs + " = " + re.sub(re.escape(coeff) + r"\b", new, rhs),
                ]))
        # Brown-haze absorption added to the extinction, scaled by MieScattering.g
        # (loaded here in a pass that doesn't load it)
        first = min(ir.defs[site["ext"][c]] for c in range(3))
        c2g, load = site["c2g"], []
        if c2g is None:
            c2g = f"{p}c2g"
            load = [f"  {p}c2r = call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, "
                    f"%dx.types.Handle {next(iter(ir.atmo_handles))}, i32 2)",
                    f"  {c2g} = extractvalue %dx.types.CBufRet.f32 {p}c2r, 1"]
        else:
            need(ir.defs[c2g] < first, "MieScattering.g is defined after the extinction sum")
        for c in range(3):
            i = ir.defs[site["ext"][c]]
            old, sum_line = rename_def(i, f"{p}ext{c}")
            pre = load + [f"  {p}bw0 = fmul fast float {hz['brown']}, {site['bla']}",
                          f"  {p}bw1 = fmul fast float {p}bw0, {c2g}"] if i == first else []
            edits.append((i, pre + [
                sum_line,
                f"  {p}bw{c}c = fmul fast float {p}bw1, {f32(BROWN_HAZE_TINT[c])}",
                f"  {old} = fadd fast float {p}ext{c}, {p}bw{c}c",
            ]))

    # HG phase: our g (T9 lerped in by mix, if set), plus the backscatter lobe;
    # the stock value is kept untouched for mix 0.
    g = BACKSCATTER_G
    four_pi = f32(4.0 * 3.14159265358979)
    for k, (name, cos, g_stock) in enumerate(phases):
        i = ir.defs[name]
        p = f"%mod.hg{k}."
        old, fwd_line = rename_def(i, p + "stock")
        edits.append((i, [
            fwd_line,
            f"  {p}gd = fsub fast float %mod.gt, {g_stock}",
            f"  {p}gm = call float @dx.op.tertiary.f32(i32 46, float {p}gd, float %mod.mix, float {g_stock})",
            f"  {p}g = select i1 %mod.gon, float {p}gm, float {g_stock}",
            f"  {p}g2 = fmul fast float {p}g, {p}g",
            f"  {p}fn = fsub fast float 1.000000e+00, {p}g2",
            f"  {p}fk = fmul fast float {p}g, -2.000000e+00",
            f"  {p}fd0 = fadd fast float {p}g2, 1.000000e+00",
            f"  {p}fd = call float @dx.op.tertiary.f32(i32 46, float {cos}, float {p}fk, float {p}fd0)",
            f"  {p}fs = call float @dx.op.unary.f32(i32 24, float {p}fd)",
            f"  {p}fsd = fmul fast float {p}fs, {p}fd",
            f"  {p}fq = fmul fast float {p}fsd, {four_pi}",
            f"  {p}fwd = fdiv fast float {p}fn, {p}fq",
            f"  {p}d = call float @dx.op.tertiary.f32(i32 46, float {cos}, float {f32(-2.0 * g)}, float {f32(1.0 + g * g)})",
            f"  {p}s = call float @dx.op.unary.f32(i32 24, float {p}d)",
            f"  {p}sd = fmul fast float {p}s, {p}d",
            f"  {p}q = fmul fast float {p}sd, {four_pi}",
            f"  {p}back = fdiv fast float {f32(1.0 - g * g)}, {p}q",
            f"  {p}diff = fsub fast float {p}back, {p}fwd",
            f"  {p}mixed = call float @dx.op.tertiary.f32(i32 46, float {p}diff, float %mod.w, float {p}fwd)",
            f"  {old} = select i1 %mod.off, float {p}stock, float {p}mixed",
        ]))

    extras = []
    if white_balance:
        edits.append(white_balance_edit(ir))
        extras.append("white balance")
    if far_slice:
        edits += far_slice_edits(ir)
        extras.append("far-slice stretch")
    if field:
        extras.append("haze field")
    if quadratic:
        extras.append("quadratic march")
    if ms_rows:
        n = sum(1 for _, lines in edits for l in lines if "%mod.mr" in l and "= select" in l)
        extras.append(f"multiple-scattering rows ({ms_rows}{f', {n} lookups' if ms_rows == 'read' else ''})")
    need(len({i for i, _ in edits}) == len(edits), "two edits of one line")
    for i, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = new_lines
    if tint and CLOUD_AP_FROM_VOLUME:
        extras.append(append_tint_store(ir))
    if dump:
        append_sky_dump(ir, dump)
        extras.append(f"{dump} dump")

    text = finish(ir, cloud=white_balance, debug_uav=bool(dump) or field or (tint and CLOUD_AP_FROM_VOLUME))

    summary = (f"{len(sites)} medium site(s), {len(phases)} HG phase(s); "
               f"height {', '.join(s['h'] for s in sites)}" + (f"; {', '.join(extras)}" if extras else ""))
    return text, summary


# The daylight white balance (C22), as SunWhiteBalance in the model: MSFS's sun
# (the light block's c1 = (141102.8, 125271, 120217.7)) made white above the
# atmosphere, each channel <= 1; strength max(C22, 0) * T0.
SUN_WHITE_BALANCE = (120217.7 / 141102.8, 120217.7 / 125271.0, 1.0)
DEBUG_MAGIC = 0x4F4D5441  # 'ATMO', the debug buffer's header


def white_balance_edit(ir: Ir) -> tuple:
    """The transmittance LUT's store, with its colour times the white balance."""
    stores = [i for i, l in enumerate(ir.lines) if "@dx.op.textureStore.f32(i32 67," in l]
    need(len(stores) == 1, f"{len(stores)} texture stores")
    i = stores[0]
    m = re.match(r"(\s+call void @dx\.op\.textureStore\.f32\(i32 67, %dx\.types\.Handle \S+, i32 \S+, i32 \S+, "
                 r"i32 \S+, )float (\S+), float (\S+), float (\S+), float (\S+)(, i8 \d+\).*)$", ir.lines[i])
    need(m, "unexpected texture store")
    rgb = [m[2], m[3], m[4]]
    lines = ["  %mod.wb.s0 = call float @dx.op.binary.f32(i32 35, float %mod.C22, float 0.000000e+00)",
             "  %mod.wb.s = fmul fast float %mod.wb.s0, %mod.mix"]
    out = []
    for c in range(3):
        lines += [f"  %mod.wb.k{c} = fmul fast float %mod.wb.s, {f32(1.0 - SUN_WHITE_BALANCE[c])}",
                  f"  %mod.wb.w{c}0 = fsub fast float 1.000000e+00, %mod.wb.k{c}",
                  f"  %mod.wb.w{c} = call float @dx.op.unary.f32(i32 7, float %mod.wb.w{c}0)",
                  f"  %mod.wb.c{c} = fmul fast float {rgb[c]}, %mod.wb.w{c}"]
        out.append(f"%mod.wb.c{c}")
    alpha = out[rgb.index(m[5])] if m[5] in rgb else m[5]  # (stock writes red into alpha)
    lines.append(f"{m[1]}float {out[0]}, float {out[1]}, float {out[2]}, float {alpha}{m[6]}")
    return i, lines


FAR_CLOUD_DECK_KM = 2.0  # as kFarCloudDeck in the model


def far_slice_edits(ir: Ir) -> list:
    """The camera volume's slice depth t = slice^2 * 0.001 * range: for the
    last slice, with T12, stretched toward the farthest visible low cloud, the
    camera's horizon plus a cloud deck's horizon (as the model):
    t' = t + (max(t, far) - t) * sat(T12) * T0."""
    glob = {h for h, (_, size) in ir.cbs.items() if size == 4800}
    ranges = {v for v, (load, comp) in ir.extracts.items()
              if comp == 1 and load in ir.loads and ir.loads[load][0] in glob and ir.loads[load][1] == 10}
    cands = []
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or not ({a, b} & ranges):
            continue
        x = b if a in ranges else a
        if x in ir.binops and ir.binops[x][0] == "fmul" and "0x3F50624DE0000000" in ir.binops[x][1:]:
            sq = [o for o in ir.binops[x][1:] if o != "0x3F50624DE0000000"][0]
            if sq in ir.binops and ir.binops[sq][0] == "fmul" and ir.binops[sq][1] == ir.binops[sq][2]:
                cands.append((name, ir.binops[sq][1]))
    need(len(cands) == 1, f"{len(cands)} slice depths")
    t, slice_ = cands[0]
    need(slice_ in ir.binops and ir.binops[slice_][0] == "fmul", f"{slice_}: slice is not a product")
    inv = [o for o in ir.binops[slice_][1:] if o in ir.extracts and ir.extracts[o][1] == 2]
    need(len(inv) == 1, f"{slice_}: no 1 / slices")
    # the camera position: t * dir_c + cam_c for the voxel's three components
    cam = []
    for i in ir.users(t):
        if not DEFINE.match(ir.lines[i]):
            continue
        prod = ir.def_name(i)
        if ir.binops.get(prod, ("",))[0] != "fmul":
            continue
        adds = [ir.def_name(j) for j in ir.users(prod) if DEFINE.match(ir.lines[j])
                and ir.binops.get(ir.def_name(j), ("",))[0] == "fadd"]
        if len(adds) == 1:
            cam.append([o for o in ir.binops[adds[0]][1:] if o != prod][0])
    need(len(cam) == 3, f"{t}: {len(cam)} camera position components")
    atmo = next(iter(ir.atmo_handles))
    i = ir.defs[t]
    q = "%mod.fs."
    em = Emitter("fs.e")
    radius = em.new(f"extractvalue %dx.types.CBufRet.f32 "
                    f"{em.new(f'call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {atmo}, i32 2)')}, 3")
    length = em.sqrt(em.mad(cam[2], cam[2], em.mad(cam[1], cam[1], em.mul(cam[0], cam[0]))))
    h = em.sub(length, radius)
    two_r = em.mul(radius, 2.0)
    far = em.add(em.sqrt(em.max(em.mul(h, em.add(two_r, h)), 0.0)),
                 em.sqrt(em.mul(em.add(two_r, FAR_CLOUD_DECK_KM), FAR_CLOUD_DECK_KM)))
    r0 = em.new("call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)")
    k = em.mul(em.sat(em.new(f"extractvalue %dx.types.CBufRet.f32 {r0}, 2")), "%mod.mix")  # T12 * T0
    last = em.cmp("ogt", em.add(slice_, inv[0]), 1.0)  # (z + 1.5) / slices > 1
    on = em.new(f"and i1 {last}, {em.cmp('ogt', k, 0.0)}")
    stretched = em.mad(em.sub(em.max(f"{q}t0", far), f"{q}t0"), k, f"{q}t0")
    old, line = ir.lines[i].split(" = ", 1)[0].strip(), ir.lines[i]
    return [(i, [line.replace(f"{old} = ", f"{q}t0 = ", 1), *em.lines,
                 f"  {old} = select i1 {on}, float {stretched}, float {q}t0"])]


# The registers the camera-volume dump holds (region B), as the add-on labels
# them: Global[10, 51, 52, 56, 92, 94, 117, 132, 134-136, 174-177], User[1].
CAMERA_DUMP_GLOBAL = (10, 51, 52, 56, 92, 94, 117, 132, 134, 135, 136, 174, 175, 176, 177)
DEBUG_REGION_SKY_ATMOSPHERE = 16
DEBUG_REGION_CAMERA = 256


def append_tint_store(ir: Ir) -> str:
    """ch_camera_volume: each cell's optical depth per colour, -ln T (its
    alpha is 1 - dot(T, 1/3)), to CAMVOL_TINT_REGION with the frame, at the
    cell its texture store writes; with the 20 MB debug buffer bound
    (DEBUG_BUFFER_TYPES) and the cell within CAMVOL_N. The view march's haze
    colour reads it (emit_cloud_haze_colour_volume)."""
    store_re = re.compile(r"\s+call void @dx\.op\.textureStore\.f32\(i32 67, %dx\.types\.Handle \S+, "
                          r"i32 (\S+), i32 (\S+), i32 (\S+), float \S+, float \S+, float \S+, float (%[\w.]+), i8 15\)")
    dot_re = re.compile(r"call float @dx\.op\.dot3\.f32\(i32 55, float (\S+), float (\S+), float (\S+), "
                        r"float (\S+), float (\S+), float (\S+)\)")
    # (the lines as they are now, without reindexing ir: the sky dump that follows
    # takes its cbuffer handles as the stock IR has them)
    cur = Ir("\n".join(ir.lines))
    found = []
    for i, line in enumerate(cur.lines):
        if not (m := store_re.match(line)) or m[4] not in cur.binops:
            continue
        op, a, b = cur.binops[m[4]]
        if op != "fsub" or a != "1.000000e+00" or b not in cur.defs:
            continue
        d = dot_re.search(cur.lines[cur.defs[b]])
        if d and all(not d[k].startswith("%") and abs(literal_value(d[k]) - 1.0 / 3.0) < 1e-6 for k in (4, 5, 6)):
            found.append((i, (m[1], m[2], m[3]), (d[1], d[2], d[3])))
    need(len(found) == 1, f"{len(found)} texture stores of 1 - mean(T)")
    at, (x, y, z), trans = found[0]
    nx, ny, nz = CAMVOL_N
    pre = Emitter("vt.c")
    flags = pre.new(f"bitcast float {pre.ext(pre.load('%mod.ah', 0), 0)} to i32")
    go = pre.new(f"icmp ne i32 {pre.new(f'and i32 {flags}, {DEBUG_BUFFER_TYPES}')}, 0")
    for c, n in ((x, nx), (y, ny), (z, nz)):
        go = pre.new(f"and i1 {go}, {pre.new(f'icmp ult i32 {c}, {n}')}")
    em = Emitter("vt.b")
    uh = em.new(f"call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
    uav = em.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {uh}, "
                 "%dx.types.ResourceProperties { i32 4107, i32 0 })")
    row = em.new(f"add i32 {em.new(f'mul i32 {z}, {ny}')}, {y}")
    index = em.new(f"add i32 {em.new(f'mul i32 {row}, {nx}')}, {x}")
    addr = em.new(f"add i32 {em.new(f'mul i32 {index}, 16')}, {CAMVOL_TINT_REGION}")
    # -ln T = -log2(T) ln 2 (T at least 1e-30: finite)
    tau = [em.max(em.mul(em.unary(23, em.max(t, 1e-30)), -0.6931471805599453), 0.0) for t in trans]
    frame = em.new(f"and i32 {em.new(f'lshr i32 {flags}, 16')}, 65535")
    stamp = em.new(f"bitcast i32 {em.new(f'or i32 {frame}, 65536')} to float")
    em.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle {uav}, i32 {addr}, i32 undef, "
                    f"float {tau[0]}, float {tau[1]}, float {tau[2]}, float {stamp}, i8 15, i32 4)")
    lines, _, phi_edits = guard_block(ir, at, go, em.lines, {}, "vt", entry=True)
    for i, new_lines, n in sorted([(at, pre.lines + lines, 0)] + [(i, new, 1) for i, new in phi_edits],
                                  key=lambda e: -e[0]):
        ir.lines[i:i + n] = new_lines
    return f"per-colour optical depth to {CAMVOL_TINT_REGION:#x} (T {', '.join(trans)})"


def append_sky_dump(ir: Ir, kind: str) -> None:
    """On capture (DebugCapture bit 0), thread 0 writes the debug buffer's
    header and its region: "sky_atmosphere" the 13 SkyAtmosphere registers
    (region A), "camera" the camera volume's Global and User registers (region
    B: 16 counted, 21 written, the last 5 zero)."""
    text = "\n".join(ir.lines)
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    need(len(rets) == 1, f"{len(rets)} returns")
    tids = [n for n, c in re.findall(r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([012])\)",
                                      text, re.M)]
    need(tids, "no thread id")
    lines = capture_flag_lines("sd", 1)
    zero = "%mod.sd.on"
    for k, t in enumerate(tids):
        lines.append(f"  %mod.sd.z{k} = icmp eq i32 {t}, 0")
        lines.append(f"  %mod.sd.a{k} = and i1 {zero}, %mod.sd.z{k}")
        zero = f"%mod.sd.a{k}"
    lines += [
        f"  br i1 {zero}, label %mod.sdb.w, label %mod.sdb.end",
        "",
        "mod.sdb.w:",
        "  %mod.sd.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        "  %mod.sd.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.sd.uh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
    ]
    store_words("%mod.sd.u", "0", [str(DEBUG_MAGIC), "%mod.sd.stamp", "0", "0"], lines, "sd.h")
    t = "%dx.types.CBufRet.f32"
    if kind == "sky_atmosphere":
        store_words("%mod.sd.u", str(DEBUG_REGION_SKY_ATMOSPHERE), ["%mod.sd.stamp", "13", "0", "0"], lines, "sd.ra")
        store_cbuffer("%mod.sd.u", next(iter(ir.atmo_handles)), 13, DEBUG_REGION_SKY_ATMOSPHERE + 16, lines, "sd.reg")
    elif kind == "camera":
        glob = [h for h, (_, size) in ir.cbs.items() if size == 4800]
        user = [h for h, (_, size) in ir.cbs.items() if size == 10528]
        need(len(glob) == 1 and len(user) == 1, "no Global / User cbuffer")
        store_words("%mod.sd.u", str(DEBUG_REGION_CAMERA), ["%mod.sd.stamp", "16", "0", "0"], lines, "sd.rb")
        regs = [(glob[0], r) for r in CAMERA_DUMP_GLOBAL] + [(user[0], 1)]
        for n, (handle, r) in enumerate(regs):
            lines.append(f"  %mod.sd.c{n} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {handle}, i32 {r})")
            comps = []
            for c in range(4):
                lines.append(f"  %mod.sd.c{n}.{c} = extractvalue {t} %mod.sd.c{n}, {c}")
                comps.append(f"float %mod.sd.c{n}.{c}")
            lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sd.u, "
                         f"i32 {DEBUG_REGION_CAMERA + 16 + 16 * n}, i32 undef, {', '.join(comps)}, i8 15, i32 4)")
        for n in range(len(regs), 21):
            lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sd.u, "
                         f"i32 {DEBUG_REGION_CAMERA + 16 + 16 * n}, i32 undef, float 0.000000e+00, "
                         "float 0.000000e+00, float 0.000000e+00, float 0.000000e+00, i8 15, i32 4)")
    else:
        need(False, f"unknown dump {kind}")
    lines += ["  br label %mod.sdb.end", "", "mod.sdb.end:", "  ret void"]
    ir.lines[rets[0]:rets[0] + 1] = lines


class Emitter:
    """Straight-line IR with fresh %mod.<prefix><n> names. Operands are value
    names or Python floats (written as exact float literals)."""

    def __init__(self, prefix: str):
        self.prefix, self.count, self.lines = prefix, 0, []

    def new(self, rhs: str) -> str:
        name = f"%mod.{self.prefix}{self.count}"
        self.count += 1
        self.lines.append(f"  {name} = {rhs}")
        return name

    @staticmethod
    def lit(x) -> str:
        return x if isinstance(x, str) else f32(x)

    def binop(self, op, a, b):
        return self.new(f"{op} fast float {self.lit(a)}, {self.lit(b)}")

    def mul(self, a, b):
        return self.binop("fmul", a, b)

    def add(self, a, b):
        return self.binop("fadd", a, b)

    def sub(self, a, b):
        return self.binop("fsub", a, b)

    def div(self, a, b):
        return self.binop("fdiv", a, b)

    def mad(self, a, b, c):
        return self.new(f"call float @dx.op.tertiary.f32(i32 46, float {self.lit(a)}, float {self.lit(b)}, "
                        f"float {self.lit(c)})")

    def unary(self, op, a):
        return self.new(f"call float @dx.op.unary.f32(i32 {op}, float {self.lit(a)})")

    def exp2(self, a):
        return self.unary(21, a)

    def sqrt(self, a):
        return self.unary(24, a)

    def sat(self, a):
        return self.unary(7, a)

    def max(self, a, b):
        return self.new(f"call float @dx.op.binary.f32(i32 35, float {self.lit(a)}, float {self.lit(b)})")

    def min(self, a, b):
        return self.new(f"call float @dx.op.binary.f32(i32 36, float {self.lit(a)}, float {self.lit(b)})")

    def cmp(self, pred, a, b):
        return self.new(f"fcmp fast {pred} float {self.lit(a)}, {self.lit(b)}")

    def select(self, cond, a, b):
        return self.new(f"select i1 {cond}, float {self.lit(a)}, float {self.lit(b)}")

    def uniform(self, a):
        """a, a value that is the same in every thread (from cbuffers and literals only), through WaveReadLaneFirst:
        AMD's compiler then holds it in a scalar register (v_readfirstlane) instead of one vector register per value,
        through a loop that uses it (RDNA has no scalar float maths, so whatever the shader computes from cbuffer
        values lands in vector registers otherwise). Exact for a uniform a, wrong for any other."""
        return self.new(f"call float @dx.op.waveReadLaneFirst.f32(i32 118, float {self.lit(a)})")

    def handle(self, binding, size):
        return self.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {binding}, "
                        f"%dx.types.ResourceProperties {{ i32 13, i32 {size} }})")

    def load(self, handle, reg):
        return self.new(f"call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, "
                        f"%dx.types.Handle {handle}, i32 {reg})")

    def ext(self, row, comp):
        return self.new(f"extractvalue %dx.types.CBufRet.f32 {row}, {comp}")


CLOUD_AP_SAMPLES = 10
CLOUD_AP_NEWTON_STEPS = 3
# The view march's haze colour fades out as the grey transmittance nears 1 (a sample
# with almost no haze in front: its colour differs from grey by under 0.5%) and isn't
# computed at all above the second value: in and around a cloud most lit steps are
# that near, and the haze colour was half of what the mod adds to each one.
CLOUD_AP_FADE = (0.97, 0.99)
# The haze colour's spectral shape from the camera volume (True), which marches our
# medium per colour for each of its cells once a frame (2 (z + 1) samples), instead of
# a CLOUD_AP_SAMPLES march at every lit step of the view march (False: as before
# 3 Nov 2026). The volume's patch (patch_medium tint) stores each cell's optical depth
# per colour at CAMVOL_TINT_REGION as float4(-ln T r, g, b, stamp), cell
# (z * 32 + y) * 32 + x, stamp (frame & 0xFFFF) | 0x10000; the view march reads the
# 8 cells around its volume lookup, and grey where they're older than
# CAMVOL_TINT_FRESH_FRAMES frames.
CLOUD_AP_FROM_VOLUME = True
CAMVOL_TINT_REGION = 0x1300000
CAMVOL_N = (32, 32, 64)
CAMVOL_TINT_FRESH_FRAMES = 4
LOG2E_F = 1.4426950408889634


def emit_cloud_haze_colour(em: Emitter, u, v, depth_m, tgrey, global_binding, atmo_binding,
                           samples: int = CLOUD_AP_SAMPLES, weight: str | None = None) -> list[str]:
    """Per-channel version of MSFS's grey aerial-perspective transmittance for a
    cloud at depth_m (metres) along the view ray through screen uv (u, v).

    Marches the optical depth of our medium from the
    camera to the cloud for its spectral shape, and scales that shape so the
    mean transmittance equals the volume's grey one: the volume's own
    (filtered) brightness is kept exactly and only the colour changes.
    Blended in by weight (mix * T11 if None); exactly tgrey when that is 0."""
    gh = em.handle(global_binding, 4800)
    ah = em.handle(atmo_binding, 208)
    g = {r: em.load(gh, r) for r in (117, 132, 134, 135, 136, 174, 175, 176, 177)}
    a = {r: em.load(ah, r) for r in range(8)}

    # View ray through (u, v), matching the camera volume's rays.
    cx = em.mad(u, 2.0, -1.0)
    cy = em.mad(v, -2.0, 1.0)
    hv = [em.mad(em.ext(g[r], 0), cx, em.mad(em.ext(g[r], 1), cy, em.ext(g[r], 3))) for r in (174, 175, 176, 177)]
    vr = [em.div(hv[k], hv[3]) for k in range(3)]
    d = []
    for j in range(3):
        acc = em.mul(vr[0], em.ext(g[134], j))
        acc = em.mad(vr[1], em.ext(g[135], j), acc)
        d.append(em.mad(vr[2], em.ext(g[136], j), acc))
    inv_len = em.div(1.0, em.sqrt(em.mad(d[2], d[2], em.mad(d[1], d[1], em.mul(d[0], d[0])))))
    d = [em.mul(x, inv_len) for x in d]
    radius = em.ext(a[2], 3)
    cam = [em.mul(em.ext(g[132], 0), 0.001),
           em.add(radius, em.max(em.mul(em.add(em.ext(g[132], 1), em.ext(g[117], 1)), 0.001), 0.0)),
           em.mul(em.ext(g[132], 2), 0.001)]

    # Medium coefficients, with the model's per-flight constants from the prologue.
    c0 = [em.ext(a[0], k) for k in range(3)]
    c1 = [em.ext(a[1], k) for k in range(3)]
    c3 = [em.ext(a[3], k) for k in range(3)]
    c2g = em.ext(a[2], 1)
    k4 = em.mul(em.ext(a[4], 3), LOG2E_F)
    k5 = em.mul(em.ext(a[5], 3), LOG2E_F)
    c6x, c6y, c6z = (em.ext(a[6], k) for k in range(3))
    c7x, c7y = (em.ext(a[7], k) for k in range(2))
    ray = [em.mad(em.sub(REFERENCE_RAYLEIGH[k], c1[k]), "%mod.ref", c1[k]) for k in range(3)]
    ozo = [em.mad(em.sub(f"%mod.ozr{k}", c0[k]), "%mod.ref", c0[k]) for k in range(3)]
    mie = [em.mul(c3[k], f"%mod.spec{k}") for k in range(3)]
    brown = em.mul("%mod.brown", c2g)
    brk = [em.mul(brown, BROWN_HAZE_TINT[k]) for k in range(3)]

    dt = em.mul(em.mul(depth_m, 0.001), 1.0 / samples)

    def height_at(t):
        q = [em.mad(d[j], t, cam[j]) for j in range(3)]
        return em.sub(em.sqrt(em.mad(q[2], q[2], em.mad(q[1], q[1], em.mul(q[0], q[0])))), radius)

    # Segment ends, for the boundary layer averaged over each segment.
    edge_h = [height_at(em.mul(dt, float(i))) for i in range(samples + 1)]
    edge_f = [emit_boundary_layer_terms(em, hb) for hb in edge_h]
    tau = [None, None, None]
    for i in range(samples):
        s = em.mul(dt, i + 0.5)
        pos = [em.mad(d[j], s, cam[j]) for j in range(3)]
        r = em.sqrt(em.mad(pos[2], pos[2], em.mad(pos[1], pos[1], em.mul(pos[0], pos[0]))))
        h = em.sub(r, radius)
        dms = em.exp2(em.mul(h, k4))
        dr = em.exp2(em.mul(h, k5))
        bl_mid = em.div("%mod.T3", em.add(em.exp2(em.mul(em.sub(h, "%mod.T1"), "%mod.blk")), 1.0))
        bl = emit_boundary_layer_between(em, edge_h[i], edge_f[i], edge_h[i + 1], edge_f[i + 1], bl_mid)
        ft = em.mul("%mod.T4", em.exp2(em.mul(h, "%mod.ftk")))
        dm = em.select("%mod.off", dms, em.mad(em.sub(em.add(bl, ft), dms), "%mod.mix", dms))
        o = em.sat(em.select(em.cmp("olt", h, c6x), em.mad(c6z, h, c6y), em.mad(c7y, h, c7x)))
        for k in range(3):
            e = em.mul(dm, mie[k])
            e = em.mad(dr, ray[k], e)
            e = em.mad(o, ozo[k], e)
            e = em.mad(bl, brk[k], e)
            tau[k] = e if tau[k] is None else em.add(tau[k], e)

    tau = [em.mul(tau[k], dt) for k in range(3)]
    if weight is None:
        weight = em.mul("%mod.mix", em.sat("%mod.T11"))
    return emit_haze_tint(em, tau, tgrey, weight)


def emit_haze_tint(em: Emitter, tau: list, tgrey, weight) -> list[str]:
    """Per-channel transmittances with the spectral shape of the optical depths tau
    (per colour) and the mean of the volume's grey transmittance tgrey, blended in by
    weight (exactly tgrey at 0)."""
    # Spectral shape: tau_c = k_c * tau with mean(k) = 1. The
    # amount comes from the volume: solve mean(exp(-k_c * t)) = T_grey for t
    # (Newton from t = -ln T_grey; the function is convex and decreasing and
    # the start is left of the root by Jensen, so it converges monotonically).
    # The volume's grey value is a blend of neighbouring froxels, which near
    # the horizon mixes rays that skim the clouds with rays that clear them;
    # tying the tint to it keeps the colour consistent with the dimming
    # instead of putting the exact ray's colour on a blended brightness.
    tau_mean = em.mul(em.add(em.add(tau[0], tau[1]), tau[2]), 1.0 / 3.0)
    flat = em.cmp("olt", tau_mean, 1e-6)
    inv_mean = em.div(1.0, em.max(tau_mean, 1e-6))
    shape = [em.select(flat, 1.0, em.mul(tau[k], inv_mean)) for k in range(3)]
    target = em.max(tgrey, 1e-4)
    t = em.mul(em.unary(23, target), -0.6931471805599453)  # -ln(target), via log2
    for _ in range(CLOUD_AP_NEWTON_STEPS):
        e = [em.exp2(em.mul(em.mul(shape[k], t), -LOG2E_F)) for k in range(3)]
        f = em.sub(em.mul(em.add(em.add(e[0], e[1]), e[2]), 1.0 / 3.0), target)
        slope = em.mul(em.mad(shape[2], e[2], em.mad(shape[1], e[1], em.mul(shape[0], e[0]))), 1.0 / 3.0)
        t = em.max(em.add(t, em.div(f, em.max(slope, 1e-6))), 0.0)
    trans = [em.exp2(em.mul(em.mul(shape[k], t), -LOG2E_F)) for k in range(3)]

    on = em.cmp("ogt", weight, 0.0)
    return [em.select(on, em.mad(em.sub(trans[k], tgrey), weight, tgrey), tgrey) for k in range(3)]


def emit_cloud_haze_colour_volume(em: Emitter, u, v, w, tgrey, weight) -> list[str]:
    """MSFS's grey aerial-perspective transmittance per channel for a cloud sample
    at the camera volume's coordinate (u, v, w) (the stock lookup's: screen uv less
    the volume's jitter, and sqrt(depth / range)): the spectral shape of the volume's
    own per-colour optical depth (CAMVOL_TINT_REGION, patch_medium tint), trilinear
    between the 8 cells around it, the amount from tgrey (emit_haze_tint). Grey where
    those cells weren't written in the last CAMVOL_TINT_FRESH_FRAMES frames. Only
    with the debug buffer's 20 MB bound (DEBUG_BUFFER_TYPES: the caller's guard)."""
    flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    frame = em.new(f"and i32 {em.new(f'lshr i32 {flags}, 16')}, 65535")
    uh = em.new(f"call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
    uav = em.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {uh}, "
                 "%dx.types.ResourceProperties { i32 4107, i32 0 })")
    nx, ny, nz = CAMVOL_N
    f = [em.mad(c, float(n), -0.5) for c, n in ((u, nx), (v, ny), (w, nz))]
    cell = [em.min(em.max(em.unary(27, f[k]), 0.0), float(n - 2)) for k, n in enumerate(CAMVOL_N)]
    frac = [em.sat(em.sub(f[k], cell[k])) for k in range(3)]
    ix, iy, iz = (em.new(f"fptoui float {c} to i32") for c in cell)
    row = em.new(f"add i32 {em.new(f'mul i32 {iz}, {ny}')}, {iy}")
    base = em.new(f"add i32 {em.new(f'mul i32 {row}, {nx}')}, {ix}")
    tau, fresh = [None, None, None], None
    for dz in (0, 1):
        for dy in (0, 1):
            for dx in (0, 1):
                index = em.new(f"add i32 {base}, {(dz * ny + dy) * nx + dx}")
                addr = em.new(f"add i32 {em.new(f'mul i32 {index}, 16')}, {CAMVOL_TINT_REGION}")
                cv = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, "
                            f"i32 {addr}, i32 undef, i8 15, i32 4)")
                wgt = em.mul(em.mul(frac[0] if dx else em.sub(1.0, frac[0]), frac[1] if dy else em.sub(1.0, frac[1])),
                             frac[2] if dz else em.sub(1.0, frac[2]))
                for c in range(3):
                    tc = em.mul(wgt, em.new(f"extractvalue %dx.types.ResRet.f32 {cv}, {c}"))
                    tau[c] = tc if tau[c] is None else em.add(tau[c], tc)
                if fresh is None:  # (the first cell: the volume writes all of them in one pass)
                    stamp = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {cv}, 3')} to i32")
                    written = em.new(f"icmp ne i32 {em.new(f'and i32 {stamp}, 65536')}, 0")
                    written_at = em.new(f"and i32 {stamp}, 65535")
                    age = em.new(f"and i32 {em.new(f'sub i32 {frame}, {written_at}')}, 65535")
                    fresh = em.new(f"and i1 {written}, {em.new(f'icmp ule i32 {age}, {CAMVOL_TINT_FRESH_FRAMES}')}")
    # (finite and non-negative, whatever the cells hold)
    tau = [em.min(em.max(t, 0.0), 1e4) for t in tau]
    return emit_haze_tint(em, tau, tgrey, em.select(fresh, weight, 0.0))


def apply_cloud_ap(ir: Ir) -> str:
    """ch_volumetric_clouds_render: per-channel aerial-perspective transmittance.

    Stock applies the camera volume with one grey transmittance for all
    channels. We find that step by data flow and give each channel its own
    transmittance."""
    sized = lambda size: {h for h, (_, s) in ir.cbs.items() if s == size}
    glob, atmo = sized(4800), sized(208)
    need(glob and atmo, "no Global (4800 B) or SkyAtmosphere (208 B) cbuffer")
    global_binding = {ir.cbs[h][0] for h in glob}
    atmo_binding = {ir.cbs[h][0] for h in atmo}
    need(len(global_binding) == 1 and len(atmo_binding) == 1, "cbuffers bound more than once")

    # Depth: the distance divided by the AP range (Global[10].y), giving the slice coordinate w.
    ranges = {v for v, (load, comp) in ir.extracts.items()
              if comp == 1 and load in ir.loads and ir.loads[load][0] in glob and ir.loads[load][1] == 10}
    divs = [(n, a) for n, (k, a, b) in ir.binops.items() if k == "fdiv" and b in ranges]
    need(len(divs) == 1, f"{len(divs)} divisions by the AP range")
    div, depth = divs[0]
    roots = [n for n, (op, arg) in ir.unary.items() if op == OP_SQRT and arg == div]
    need(len(roots) == 1, "no AP slice coordinate")
    w = roots[0]

    # Screen uv: the two coordinates scaled just before the slice coordinate.
    w64 = [n for n, (k, a, b) in ir.binops.items() if k == "fmul" and w in (a, b) and "6.400000e+01" in (a, b)]
    need(len(w64) == 1, "no scaled slice coordinate")
    at = ir.defs[w64[0]]
    near = sorted((ir.defs[n], n) for n, (k, a, b) in ir.binops.items()
                  if k == "fmul" and "3.200000e+01" in (a, b) and 0 < at - ir.defs[n] <= 4)
    need(len(near) == 2, "no screen uv next to the slice coordinate")
    u, v = ([op for op in ir.binops[n][1:] if op != "3.200000e+01"][0] for _, n in near)

    # The near-camera fade and the four values it scales (rgb and alpha).
    fades = [n for n, (op, arg) in ir.unary.items()
             if op == OP_SATURATE and ir.defs[n] > ir.defs[w] and arg in ir.binops
             and find_operand(ir, arg, lambda x: x == w, limit=3)]
    need(len(fades) == 1, f"{len(fades)} near-camera fades")
    fade = fades[0]
    faded = [n for n, (k, a, b) in ir.binops.items() if k == "fmul" and fade in (a, b)]
    need(len(faded) == 4, f"{len(faded)} values scaled by the fade, expected rgb + alpha")
    greys = [n for n, (k, a, b) in ir.binops.items() if k == "fsub" and a == "1.000000e+00" and b in faded]
    need(len(greys) == 1, "no 1 - alpha")
    tgrey = greys[0]
    alpha = ir.binops[tgrey][2]
    inscatter = {}
    for n in faded:
        if n == alpha:
            continue
        avg = [op for op in ir.binops[n][1:] if op != fade][0]
        leaf = find_operand(ir, avg, lambda x: x in ir.resret, limit=16)
        need(leaf, f"{n}: in-scatter channel not traced to a volume sample")
        inscatter[ir.resret[leaf][1]] = n
    need(sorted(inscatter) == [0, 1, 2], f"in-scatter channels {sorted(inscatter)}")

    def phi_of(value):
        hits = [i for i in ir.users(value) if PHI.match(ir.lines[i])]
        need(len(hits) == 1, f"{value}: {len(hits)} phi uses")
        return hits[0]

    tphi_line = phi_of(tgrey)
    tphi = ir.def_name(tphi_line)
    sphi = {c: ir.def_name(phi_of(inscatter[c])) for c in range(3)}
    incoming = re.findall(r"\[ ([^,\]]+), (%[\w.]+) \]", ir.lines[tphi_line])
    need(len(incoming) == 2 and sum(val == tgrey for val, _ in incoming) == 1, "unexpected transmittance phi")

    # Users of the transmittance: cloud colour * T, then + in-scatter of that channel.
    uses = {}
    for i in ir.users(tphi):
        prod = ir.def_name(i) if DEFINE.match(ir.lines[i]) else None
        need(prod in ir.binops and ir.binops[prod][0] == "fmul", f"transmittance used outside a product: {prod}")
        channels = {c for j in ir.users(prod) if DEFINE.match(ir.lines[j])
                    for c, ph in sphi.items()
                    if ir.binops.get(ir.def_name(j), ("",))[0] == "fadd" and ph in ir.binops[ir.def_name(j)][1:]}
        need(len(channels) == 1, f"{prod}: channel not identified")
        uses[channels.pop()] = i
    need(sorted(uses) == [0, 1, 2], f"transmittance applied to channels {sorted(uses)}")

    # Only where it shows (CLOUD_AP_FADE) and is on (T11): every other lit step of the
    # march skips it (guard_block), grey as stock.
    pre = Emitter("ca.c")
    lo, hi = CLOUD_AP_FADE
    fade = pre.sat(pre.mad(tgrey, -1.0 / (hi - lo), hi / (hi - lo)))
    weight = pre.mul(pre.mul("%mod.mix", pre.sat("%mod.T11")), fade)
    go = pre.cmp("ogt", weight, 0.0)
    em = Emitter("ca")
    if CLOUD_AP_FROM_VOLUME:
        # (the volume's cells only with the 20 MB debug buffer bound: a root UAV has no bounds)
        flags = pre.new(f"bitcast float {pre.ext(pre.load('%mod.ah', 0), 0)} to i32")
        bound = pre.new(f"icmp ne i32 {pre.new(f'and i32 {flags}, {DEBUG_BUFFER_TYPES}')}, 0")
        go = pre.new(f"and i1 {go}, {bound}")
        out = emit_cloud_haze_colour_volume(em, u, v, w, tgrey, weight)
    else:
        out = emit_cloud_haze_colour(em, u, v, depth, tgrey, global_binding.pop(), atmo_binding.pop(), weight=weight)
    joined = [f"%mod.cah.t{c}" for c in range(3)]  # (guard_block's names for its outputs, below)
    last_phi = tphi_line
    while PHI.match(ir.lines[last_phi + 1]):
        last_phi += 1
    phis = []
    for c in range(3):
        pairs = ", ".join(f"[ {joined[c] if val == tgrey else val}, {label} ]" for val, label in incoming)
        phis.append(f"  %mod.ca.t{c} = phi float {pairs}")

    edits = [(i, [re.sub(re.escape(tphi) + r"\b", f"%mod.ca.t{c}", ir.lines[i])]) for c, i in uses.items()]
    edits.append((last_phi, [ir.lines[last_phi]] + phis))
    for i, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = new_lines
    ir.reindex()
    # (after the phis above are in: the guard moves those that come from tgrey's block to its join)
    at = ir.defs[tgrey] + 1
    lines, names, phi_edits = guard_block(ir, at, go, em.lines, {f"t{c}": (out[c], tgrey) for c in range(3)}, "cah")
    need(list(names.values()) == joined, f"guard outputs {names}")
    for i, new_lines, n in sorted([(at, pre.lines + lines, 0)] + [(i, new, 1) for i, new in phi_edits],
                                  key=lambda e: -e[0]):
        ir.lines[i:i + n] = new_lines
    how = (f"the camera volume's colours at {CAMVOL_TINT_REGION:#x} (w {w})" if CLOUD_AP_FROM_VOLUME
           else f"{CLOUD_AP_SAMPLES} samples")
    return f"cloud AP colour: depth {depth}, uv {u} {v}, T {tgrey}; {how}, where T < {hi}"


def patch_cloud_ap(text: str) -> tuple[str, str]:
    ir = Ir(text)
    summary = apply_cloud_ap(ir)
    return finish(ir), summary


def linear_in(ir: Ir, value: str):
    """value = c + k * x for a literal c and k: (c, k, x), else None."""
    def scaled(v):
        if v in ir.binops and ir.binops[v][0] == "fmul":
            a, b = ir.binops[v][1:]
            for x, k in ((a, b), (b, a)):
                if x.startswith("%") and not k.startswith("%"):
                    return float(literal_value(k)), x
        return 1.0, v

    if value in ir.fmad:
        x, k, c = ir.fmad[value]
        if not k.startswith("%") and not c.startswith("%"):
            return float(literal_value(c)), float(literal_value(k)), x
        return None
    if value not in ir.binops or ir.binops[value][0] not in ("fadd", "fsub"):
        return None
    kind, a, b = ir.binops[value]
    if kind == "fadd":
        c, rest = (a, b) if not a.startswith("%") else (b, a)
        if c.startswith("%"):
            return None
        k, x = scaled(rest)
        return float(literal_value(c)), k, x
    if a.startswith("%") or not b.startswith("%"):
        return None
    k, x = scaled(b)
    return float(literal_value(a)), -k, x


def hg_lobes(ir: Ir) -> dict:
    """Henyey-Greenstein lobes written as (1 - g^2) / 4pi / exp2(1.5 * log2(1 + g^2 - 2 g cos)):
    value -> (g, cos)."""
    lobes = {}
    for name, (kind, num, den) in ir.binops.items():
        if kind != "fdiv" or num.startswith("%") or den not in ir.unary or ir.unary[den][0] != OP_EXP:
            continue
        power = ir.unary[den][1]
        if power not in ir.binops or ir.binops[power][0] != "fmul" or "1.500000e+00" not in ir.binops[power][1:]:
            continue
        lg = [op for op in ir.binops[power][1:] if op != "1.500000e+00"][0]
        if lg not in ir.unary or ir.unary[lg][0] != OP_LOG2 or not (base := linear_in(ir, ir.unary[lg][1])):
            continue
        c, k, cos = base
        g = -k / 2.0
        if abs(c - (1 + g * g)) < 1e-4 and abs(float(literal_value(num)) - (1 - g * g) / (4 * math.pi)) < 1e-5:
            lobes[name] = (g, cos)
    return lobes


def find_phase_blends(ir: Ir) -> list:
    """The clouds' equal-weight blends of a backward and a forward HG lobe on
    the same cos: [(blend, cos, forward lobe, g_fwd, g_back)]."""
    lobes = hg_lobes(ir)
    blends = []
    for name, (kind, a, b) in ir.binops.items():
        # 0.5 * (A - B) + B
        if kind != "fadd":
            continue
        for half, base in ((a, b), (b, a)):
            if base not in lobes or half not in ir.binops or ir.binops[half][0] != "fmul":
                continue
            if "5.000000e-01" not in ir.binops[half][1:]:
                continue
            diff = [op for op in ir.binops[half][1:] if op != "5.000000e-01"][0]
            if diff not in ir.binops or ir.binops[diff][0] != "fsub" or ir.binops[diff][2] != base:
                continue
            other = ir.binops[diff][1]
            if other not in lobes or lobes[other][1] != lobes[base][1]:
                continue
            (g_a, cos), (g_b, _) = lobes[other], lobes[base]
            need(g_a < 0 < g_b or g_b < 0 < g_a, f"{name}: blend of two lobes on the same side")
            forward = base if g_b > g_a else other
            blends.append((name, cos, forward, max(g_a, g_b), min(g_a, g_b)))
    need(blends, "no 50/50 HG blend in the cloud phase")
    return blends


def apply_cloud_phase(ir: Ir) -> str:
    """ch_volumetric_clouds_render: a forward lobe in the clouds' sun and moon phase.

    Stock mixes a backward and a forward HG lobe in equal parts, then blends
    the result toward isotropic as the sample's sun visibility drops. We move
    part of the forward lobe's weight to HG(C1):
    P' = P + w * (HG(C1, cos) - HG(g, cos)), w = C0 * C2 in [0, 0.5], so the
    phase stays normalised and the backward lobe is unchanged. Exactly stock
    when w = 0."""
    blends = find_phase_blends(ir)
    edits = []
    for k, (name, cos, forward, g_fwd, g_back) in enumerate(blends):
        i = ir.defs[name]
        p = f"%mod.cp{k}."
        old, stock_line = ir.def_name(i), ir.lines[i].replace(ir.def_name(i) + " = ", p + "stock = ", 1)
        edits.append((i, [
            stock_line,
            f"  {p}d = call float @dx.op.tertiary.f32(i32 46, float {cos}, float %mod.cgk, float %mod.cgd)",
            f"  {p}s = call float @dx.op.unary.f32(i32 24, float {p}d)",
            f"  {p}q = fmul fast float {p}d, {p}s",
            f"  {p}hg = fdiv fast float %mod.cgn, {p}q",
            f"  {p}diff = fsub fast float {p}hg, {forward}",
            f"  {p}new = call float @dx.op.tertiary.f32(i32 46, float {p}diff, float %mod.cw, float {p}stock)",
            f"  {old} = select i1 %mod.coff, float {p}stock, float {p}new",
        ]))
    for i, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = new_lines
    lobes_text = ", ".join(f"{g_back:+.2f}/{g_fwd:+.2f}" for _, _, _, g_fwd, g_back in blends)
    return f"cloud phase: {len(blends)} blend(s) (back/forward g {lobes_text})"


# The clouds' sky light, scaled (C43, the add-on's tunable: 1 MSFS's, 0 none; 26 Nov, notes/cloud-reference.md
# "Scores with the ambient"). MSFS lights every cloud sample with an ambient
#   (1/4pi) (4/3) ao G (b E_down + max(E_up, c00) + S' lerp(E_away, E_sun, sat S'))
# from the SH of ch_sky's environment map at the camera (captures 1142-1149: about as strong as real skylight, and
# blue). An experiment, to weigh the sky light against the sun's in the clouds' look. apply_cloud_ambient scales the
# (4/3) G factor, the only multiply by 4/3 in every variant (%1276 in
# 0xda73240c): the sky light only, not the city light below cloud bases, by k = 1 - sat(C0) (1 - C43). The add-on
# writes 1 - C43 into CloudParams float AMBIENT_FLOAT, a row after the cloud constants, so 0 (an add-on without it)
# reads as stock, and so does Mod Clouds off.
AMBIENT_FLOAT = 160
# Solid edges (2 Dec; the user, captures 1253-1254 at Solid clouds the sim's and 2: grainy cloud edges at 2, "make
# clouds solid except for their edges"). The solid extinction (C16, C17: (sigma / 0.01)^(1/3) lifts thin cloud the
# most) turns the whole of MSFS's soft edge ramp opaque, so the erosion noise along the rim becomes hard detail that
# the jittered march samples into grain, where the sim's thin edge blends it. apply_cloud_optical fades the solid
# extinction in from the surface over C45 depth units (MSFS's depth into the cloud, about metres: the clouds of
# capture 1254 reach 220 at the median, 470 at the 90th percentile), at least a march step as MSFS's own ramp. The
# add-on writes C45 into CloudParams float SOLID_EDGE_FLOAT; 0 (off, or an add-on without it): solid to the edge.
SOLID_EDGE_FLOAT = 162
# The shell (13 Dec, the user, recordings 1440-1443): at Cloud density 20 % (until then a factor on the whole cloud)
# clouds looked most natural from outside, but inside one the wing didn't fade (at 100 % it did); a cloud has one
# density, the same seen from outside and flown through (memory one-cloud-density). Real clouds are diluted near
# their rim by the dry air they mix with and dense deep inside; and the user's test, 100 % with C45 300, looked fine
# from outside with some fog inside (500: barely any). So below 1 the setting S is the thickness of each cloud's
# outer shell at the sim's density, RIM_SHELL_MAX (1 - S) depth units; inside it the density rises to real over C45
# (smoothstep). A small or thin cloud is all shell: see-through from outside and inside; a big one soft from outside,
# real deep inside. MSFS's depth is a field value times 8 km, not a distance (measured 14 Dec with a probe: about 1 unit a metre along a ray).
RIM_SHELL_MAX = 200.0
FOUR_THIRDS = "0x3FF5555560000000"
AMBIENT_MUL = re.compile(rf"^\s+({V}) = fmul fast float ({V}), {FOUR_THIRDS}(\s+;.*)?$")


def find_cloud_ambient(ir: Ir) -> str:
    """The ambient's (4/3) G multiply in the stock IR."""
    sites = [m[1] for m in (AMBIENT_MUL.match(line) for line in ir.lines) if m]
    need(len(sites) == 1, f"cloud ambient: {len(sites)} multiplies by 4/3, expected 1")
    return sites[0]


def apply_cloud_ambient(ir: Ir, name: str) -> str:
    """ch_volumetric_clouds_render: the ambient's sky light times k = 1 - sat(C0) (1 - C43) (AMBIENT_FLOAT). Exactly
    stock when k = 1 (Mod Clouds off, C43 = 1, an add-on that doesn't write it)."""
    i = ir.defs[name]
    m = AMBIENT_MUL.match(ir.lines[i])
    need(m is not None, f"cloud ambient: {name} is no longer the multiply by 4/3")
    t = "%dx.types.CBufRet.f32"
    ir.lines[i:i + 1] = [
        f"  %mod.amb.f = extractvalue {t} %mod.cr{AMBIENT_FLOAT // 4}, {AMBIENT_FLOAT % 4}",
        "  %mod.amb.d = fmul fast float %mod.cmix, %mod.amb.f",
        "  %mod.amb.k = fsub fast float 1.000000e+00, %mod.amb.d",
        f"  %mod.amb.s = fmul fast float {m[2]}, {FOUR_THIRDS}",
        f"  {name} = fmul fast float %mod.amb.s, %mod.amb.k",
    ]
    return "ambient: its sky light times 1 - sat(C0) (1 - C43)"


INV_4PI = "0x3FB45F3060000000"      # 1 / 4pi as a float literal
NEG_INV_4PI = "0xBFB45F3060000000"
SOFT_EDGE = "0x3FE3333340000000"    # the soft transmittance's offset (used to find it)


def find_cloud_ms(ir: Ir) -> dict:
    """The clouds' multiple-scattering stand-ins:

    - the sun phase's blend toward isotropic as the sample's sun visibility s
      drops, per colour channel (3 where rain has rainbows, else 1);
    - every use of the soft transmittance (the shadow volume, the short march
      toward the sun).

    Returns {"blend", "cos", "base", "s", "s2", "adds": [1 or 3], "softs": [(x, quarter)]}."""
    sun = []
    for name, cos, *_ in find_phase_blends(ir):
        for i in ir.users(name):
            if not DEFINE.match(ir.lines[i]):
                continue
            user = ir.def_name(i)
            if ir.binops.get(user, ("",))[0] == "fadd" and NEG_INV_4PI in ir.binops[user][1:]:
                sun.append((name, cos, user))
    need(len(sun) == 1, f"{len(sun)} sun phases blended toward 1/4pi")
    blend, cos, base = sun[0]

    # each channel's product with s^2, and the 1/4pi added back
    def users_of(value, kind):
        return [ir.def_name(i) for i in ir.users(value) if DEFINE.match(ir.lines[i])
                and ir.binops.get(ir.def_name(i), ("",))[0] == kind]
    sums = users_of(base, "fadd") or [base]
    products = [p for s in sums for p in users_of(s, "fmul")]
    # three colour channels where rain carries rainbows, else one grey phase
    need(len(products) in (1, 3), f"{len(products)} products of the sun phase, expected 1 or 3 channels")
    s2s = {[op for op in ir.binops[p][1:] if op not in sums][0] for p in products}
    need(len(s2s) == 1, "the channels are not scaled by one s^2")
    s2 = s2s.pop()
    need(s2 in ir.binops and ir.binops[s2][0] == "fmul" and ir.binops[s2][1] == ir.binops[s2][2],
         f"{s2}: not s * s")
    s = ir.binops[s2][1]
    need(s in ir.unary and ir.unary[s][0] == OP_SATURATE, f"{s}: s is not saturated")
    # (apply_cloud_shape's glory also takes s^2, and with it the (1 - C3) below)
    need(all(DEFINE.match(ir.lines[i]) and (ir.def_name(i) in products or ir.def_name(i).startswith("%mod.gl."))
             for i in ir.users(s2)), f"{s2}: used outside the sun phase")
    adds = [a for p in products for a in users_of(p, "fadd") if INV_4PI in ir.binops[a][1:]]
    need(len(adds) == len(products), f"{len(adds)} of {len(products)} channels add 1/4pi back")

    # the soft transmittance (see SOFT_EDGE)
    softs = []
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fsub" or a != SOFT_EDGE or b not in ir.binops or ir.binops[b][0] != "fdiv":
            continue
        x, den = ir.binops[b][1:]
        if den not in ir.binops or ir.binops[den][0] != "fadd" or "1.000000e+00" not in ir.binops[den][1:]:
            continue
        quarter = [op for op in ir.binops[den][1:] if op != "1.000000e+00"][0]
        if quarter in ir.binops and ir.binops[quarter][0] == "fmul" and \
                set(ir.binops[quarter][1:]) == {x, "2.500000e-01"}:
            softs.append((x, quarter))
    need(softs, "no soft transmittance")
    return {"blend": blend, "cos": cos, "base": base, "s": s, "s2": s2, "adds": adds, "softs": softs}


def apply_cloud_ms(ir: Ir) -> str:
    """ch_volumetric_clouds_render: tunable multiple scattering (C3-C5).

    MSFS blends the sun phase toward isotropic as the sample's sun visibility
    s drops, and approximates multiple scattering with a soft transmittance
    that keeps some light deep inside. Generalised, each exactly stock at 0:
      C3: share of multiply scattered light already at sunlit edges,
          P = (P_mix - P_ms) s^2 (1 - C3) + P_ms;
      C4: g of the multiply scattered light, P_ms = HG(C4) (isotropic in stock);
      C5: deep-interior sunlight, the floor of that transmittance: its depth
          constant is set so that the floor equals C5.
    Must run before apply_cloud_phase, which redefines the blend."""
    found = find_cloud_ms(ir)
    edits = []
    # P_ms from the sun's cos, before the blend's first use
    i = ir.defs[found["base"]]
    p = "%mod.ms."
    cos = found["cos"]
    edits.append((i, [
        f"  {p}d = call float @dx.op.tertiary.f32(i32 46, float {cos}, float %mod.cmgk, float %mod.cmgd)",
        f"  {p}sq = call float @dx.op.unary.f32(i32 24, float {p}d)",
        f"  {p}q = fmul fast float {p}d, {p}sq",
        f"  {p}hg = fdiv fast float %mod.cmgn, {p}q",
        f"  {p}pms = select i1 %mod.cmgoff, float {INV_4PI}, float {p}hg",
        ir.lines[i].replace(f"fadd fast float {found['blend']}, {NEG_INV_4PI}",
                            f"fsub fast float {found['blend']}, {p}pms"),
    ]))
    need(edits[-1][1][-1] != ir.lines[i], f"{found['base']}: unexpected form {ir.lines[i].strip()}")
    for a in found["adds"]:
        j = ir.defs[a]
        new = ir.lines[j].replace(INV_4PI, f"{p}pms")
        need(new != ir.lines[j], f"{a}: unexpected form")
        edits.append((j, [new]))
    # s^2 (1 - C3)
    j = ir.defs[found["s2"]]
    s2 = found["s2"]
    edits.append((j, [
        ir.lines[j].replace(f"{s2} = ", f"{p}s2 = ", 1),
        f"  {p}s2k = fmul fast float {p}s2, %mod.cmsk",
        f"  {s2} = select i1 %mod.cmsoff, float {p}s2, float {p}s2k",
    ]))
    # the soft transmittance's floor
    for k, (x, quarter) in enumerate(found["softs"]):
        j = ir.defs[quarter]
        edits.append((j, [ir.lines[j].replace("2.500000e-01", "%mod.cfk")]))
    for j, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[j:j + 1] = new_lines
    return f"cloud multiple scattering: sun phase {found['blend']}, {len(found['softs'])} soft transmittance(s)"


EDGE_SLOPE = "0xBFF2B28400000000"  # the boundary ramp's slope (used to find it)
# Softer cloud surfaces near the camera (2 Dec; the user, at night in cloud with the landing lights after the profile's
# fix, captures 1228-1242: "MUCH better", some rough steps left: a thin jagged crease across the lit fog where the
# view meets a cloud top, sharper at C8 = 2). MSFS ramps a cloud's density in over max(floor, step) of its depth units
# (3-36 m near the camera, where the steps are short; C8 = 2: a third of that), crisp for clouds seen from afar, a cut
# seen from inside the fringe. The view march's ramp: its input over 1 + (NEAR_EDGE_SOFT - 1) w and C8's sharpening
# faded out by w, w = C0 (1 - smoothstep from NEAR_EDGE_M[0] to [1] of the sample's distance): a surface stays where
# it is, it fades in over up to NEAR_EDGE_SOFT times the depth near the aircraft; farther clouds, the sun's march and
# the shadows as before. Only with the clouds' density off (%mod.cooff, the sim's clouds): with it on, a cloud's edges
# are the same near and far (13 Dec; the user: clouds changed as the camera moved).
NEAR_EDGE_SOFT = 4.0
NEAR_EDGE_M = (300.0, 800.0)


def find_cloud_edges(ir: Ir) -> dict:
    """The clouds' density ramp across each boundary, one per march: the view
    march first, then the sun march and the line-segment light's (User[11] to
    User[12]; lightning?) where present. Also the view
    march's depth into the cloud in metres (the numerator of the ramp's
    input). Returns {"ramps": [(x, sat)], "depth"}."""
    ramps = []
    for name, (op, arg) in ir.unary.items():
        if op != OP_SATURATE or arg not in ir.binops:
            continue
        kind, a, b = ir.binops[arg]
        if kind != "fsub" or a != "1.500000e+00" or b not in ir.unary or ir.unary[b][0] != OP_EXP:
            continue
        m = ir.unary[b][1]
        if m in ir.binops and ir.binops[m][0] == "fmul" and EDGE_SLOPE in ir.binops[m][1:]:
            ramps.append((ir.defs[name], [o for o in ir.binops[m][1:] if o != EDGE_SLOPE][0], name))
    need(ramps, "no cloud boundary ramp")
    ramps.sort()
    x = ramps[0][1]
    kind, depth, _ = ir.binops.get(x, ("", "", ""))
    need(kind == "fdiv" and depth in ir.binops and ir.binops[depth][0] == "fmul"
         and "8.000000e+03" in ir.binops[depth][1:], f"{x}: no view-march depth")
    return {"ramps": [(x, name) for _, x, name in ramps], "depth": depth}


def view_march_step(ir: Ir, x: str) -> tuple:
    """The view ramp's input x = depth * 8000 / max(floor, step), the floor 160 m
    (80 m in the variants with the thin 2D layer, which also step finer):
    returns (that max, the march step in metres). MSFS widens every edge to at
    least one step so the march can resolve it."""
    need(x in ir.binops and ir.binops[x][0] == "fdiv", f"{x}: the ramp input is not a division")
    den = ir.binops[x][2]
    m = re.match(rf"\s+{re.escape(den)} = call float @dx\.op\.binary\.f32\(i32 35, float (\S+), float (\S+)\)",
                 ir.lines[ir.defs[den]])
    need(m and sum(not o.startswith("%") for o in (m[1], m[2])) == 1, f"{den}: not max(floor, step)")
    floor, step = (m[1], m[2]) if not m[1].startswith("%") else (m[2], m[1])
    need(float(literal_value(floor)) > 0, f"{den}: floor {floor}")
    return den, step


VOLUME_HEIGHT_SCALE = "0x3F10624DE0000000"  # the weather volume's altitude scale (used to find the sample altitude)
OPTICAL_REF = 0.01        # 1/m: the cloud extinction left unchanged by the profile exponent (B = 0.1, a cumulus core)
OPTICAL_ICE_DEFAULT_M = 6000.0
OPTICAL_ICE_BLEND_M = 3000.0  # the ice blend: from C18 - 3 km (liquid) to C18 (MSFS's profile)
# At most this optical depth per view-march step (sigma' <= tau / step). Far
# away the steps are 100-300 m: unlimited, the thicker clouds turned opaque
# within one step, so each pixel's jittered step decided where the surface
# was, a noise the temporal reprojection can't hide where a second cloud
# layer shows behind (notes/cloud-shapes.md 4k). Near, short steps: no effect.
OPTICAL_STEP_TAU = 2.0
# The clouds' density (12 Dec 2026, notes/cloud-density.md; the user: the in-cloud fog showed the visibility set,
# whatever the cloud, and thin clouds turned solid as the camera came near). One density for a liquid cloud, near and
# far, from its water: a real cloud's extinction is beta = 1.5 L / (rho_w r_e), r_e from the water L and the droplets'
# number N (r_v^3 = k r_e^3), so beta = A L^(2/3), A = 1.5 (4 pi N k / 3)^(1/3) / rho_w^(2/3); and L grows with the
# height D above the base, f Gamma D (Gamma the adiabatic rate, f the share mixing leaves: cumulus about half,
# stratiform decks most). MSFS's live profile is sigma = 0.1 c(h) q(D) (q = 1 - exp(-(D / 3 km)^2), about (D / 3 km)^2
# low in a cloud; c(h) = 2 exp(-h / 1622.2 m), notes/cloud-density-decode.md 4), so the real extinction is
# K (sigma / 0.01)^(1/3), K = A (f Gamma 3 km)^(2/3) / (10 c(h))^(1/3): c's fall with altitude, through the cube
# root, follows Gamma's with the standard atmosphere's cooling (K within 0.18-0.20 from 0.5 to 6 km, D 300 m; up to
# 0.24 at D 2 km). K for cumulus at the reference below; a warmer or colder day than the standard atmosphere scales
# it by (Gamma(T) / Gamma(T_std))^(2/3) (the add-on, from the METAR: C33's slot, 0.7 at -15 C).
CLOUD_DROPLETS = 150e6          # N, 1/m^3 (maritime 50-100 per cm^3, continental 200-500)
CLOUD_DROPLET_K = 0.8           # r_v^3 / r_e^3
CLOUD_GAMMA = 1.80e-6           # the adiabatic water's rate (kg/m^3 per m) at the reference (ISA, 1.5 km base: 5 C)
CLOUD_REF_H_M = 1650.0          # the reference altitude: a base at 1.5 km, D 300 m
CLOUD_ADIABATIC = {"Cu": 0.5, "Sc": 0.75, "St": 0.8, "Ac": 0.6, "As": 0.4}  # f: the share of the adiabatic water
CLOUD_A = 1.5 * (4 * math.pi * CLOUD_DROPLETS * CLOUD_DROPLET_K / 3) ** (1 / 3) / 1000.0 ** (2 / 3)
CLOUD_DENSITY_K = (CLOUD_A * (CLOUD_ADIABATIC["Cu"] * CLOUD_GAMMA * 3000.0) ** (2 / 3)
                   / (10 * 2 * math.exp(-CLOUD_REF_H_M / 1622.2)) ** (1 / 3))  # 1/m, about 0.12: 25 m in a core
# the setting (C47, in C16's slot): 1 = real clouds; and the temperature factor's range
DENSITY_MAX = 3.0
DENSITY_TEMP_RANGE = (0.5, 1.6)
# The view march's first step near the camera (apply_near_steps) as if in a dense stratiform core
NEAR_FIRST_DENSITY = 1.4
# Near the camera the same density as farther away (apply_cloud_optical), only the steps are finer (apply_near_steps).
# The cockpit keeps the sim's own: from NEAR_FOG_INNER_M from the camera, over as much again; and at every distance
# only above the reported cloud base (the floor below).
# (30 Nov, the user in the PMDG 737: fog in the cockpit, its far side 2-3 m from the eye; 1.5 m until then)
NEAR_FOG_INNER_M = 3.0
# Structure inside clouds (apply_cloud_inside) reaches this far from the camera
NEAR_FOG_OUT_M = 300.0
# (Until 13 Dec the density near the camera had edges of its own: faded in from a cloud's surface over the fog
# field's metres (FOG_FIELD_*) or 0-150 m of MSFS's depth, uncapped, blended in by the view's optical depth in front
# (3-5) and the field's reach or 0.6-1.5 km. The user, captures 1420-1425: nearing clouds their outer shape
# disappeared, only the core remained (the field's 80 m ball: 53-70 % of the cloud near the camera had no fade, the
# sim's own), and they changed as the camera moved. Until 12 Dec it was the in-cloud fog, C33: a density of its own.
# The earlier fog of 24 Nov, for comparison, went with it: NEAR_FOG_OLD_BIT, C40 > 0.)
# The march's steps near the camera (25 Nov; the user, just above a cloud: the fog began at a radius around the
# camera in steps): MSFS steps 10 m + 0.6 % near the camera, sampling at each step's end without jitter (blended in
# over the first kilometre); its own thin cloud averages many steps along a view, but in the in-cloud fog (up to 0.75
# optical depth a step) a view sees one or two, and where the light changes with depth (a sunlit top, the lamps) the
# fixed samples jumped from one band of it to the next: rings about the camera. Jittering them (tried 25 Nov) turned
# the rings into noise the renderer's frame blending can't smooth near the camera (the blue noise's 64-pixel tile,
# moving: the user saw it by day and more at night). Instead, with the fog on (not the earlier one), each step's
# optical depth is at most NEAR_STEP_TAU[0] + NEAR_STEP_TAU[1] t (t its start, m) by the step before's extinction
# (carried through the march), the first by a dense cloud's (NEAR_FIRST_DENSITY K): more, finer steps only in dense
# cloud near the camera. (With the clouds' density on.)
NEAR_STEP_TAU = (0.25, 0.25 / 50.0)
# ... but no shorter than NEAR_STEP_MIN_M: the fog record for see-through surfaces takes a first sample nearer than
# FOG_COCKPIT_M for the cockpit (left out); at 40 m visibility the first step is 3.3 m, at 30 it would be 2.5 m
NEAR_STEP_MIN_M = 4.0
# The density only above the reported cloud base (FOG_FLOOR, below), at every distance: from it over this far up
# (m, linear)
NEAR_FOG_FLOOR_FADE_M = 30.0
# (Out of the cloud renderer since 13 Dec, apply_fog_field not in patch_clouds: one density at every distance. The add-on
# still sets FOG_FIELD_BIT, which also marks the 24 MB buffer for the lamps' cache.)
# The fog field (28 Nov; the user: at a cloud's edge the in-cloud fog made harsh, coarse, fast-moving edges with
# steps, and tube-like gradient steps around the camera, by day and at night). The fade above runs over MSFS's "depth
# into the cloud", its shape value times 8000, which isn't metres: the weather volume's shape rises 3-35 of them per
# metre and the erosion noise adds as much (captures 1168, 1174: 5-15 per metre at the surface), so the fog went from
# none to full within 5-30 m, a wall that the march's fixed 4-10 m shells cut into terraces; and the GPU interpolates
# the volume with 8-bit texel weights, 1/256 of a 370 m slice or a 600 m column, each step 5-50 % of the fog's
# density there: stairs 1.5 m high, rings about the camera on every shell (1174: the profile's depths in plateaus).
# Now the fog fades in by a field of its own, soft in metres whatever the cloud's shape does: on a lattice of
# FOG_FIELD_CELL_M around the camera (FOG_FIELD_N points; fixed in the erosion noise's frame, position - Global[51],
# whose 8 km jumps are whole windows, the indices wrap), each point holds m, the share of the cloud (a soft indicator
# of MSFS's final depth, FOG_FIELD_EDGE) at FOG_FIELD_POINTS fixed points in a ball of FOG_FIELD_RADIUS_M around
# it. The view march reads the 8 points around a sample (in float: no stairs) and the fog's fade is smoothstep of
# sat(2 m - 1): none at a cloud's surface, full FOG_FIELD_RADIUS_M inside it (a model on 1174: 10-90 % over 33-59 m,
# 5-29 m before; at most 4 % a metre, 23 % before). The field is filled by the march itself: each thread runs up to
# FOG_FIELD_PROBES extra turns of its loop first (FOG_FIELD_TARGET a frame over all threads), each with the sample
# moved to one of a lattice point's ball points, so MSFS's own density code (and every patch of ours in it) gives
# the depth there; such a turn lights nothing, leaves the march's state as it was and never ends the loop. A quarter
# of them go to the FOG_FIELD_NEAR points around the camera. A point's record (FOG_FIELD_BYTES): float m (-1: its first
# samples, read as none; from FOG_FIELD_EARLY samples on -(2 + their mean so far), read as that mean, to its first
# round's end: the ball's points are taken in an order, FOG_FIELD_ORDER, whose first few already cover it), then
# (its window's tag + 1) <<
# FOG_FIELD_TAG_SHIFT | the round's count << FOG_FIELD_COUNT_SHIFT | the indicator's sum (fixed point,
# FOG_FIELD_ONE; an empty buffer's 0 is no point's tag, so its points start anew, as do those of a window the
# camera has left: read as none until then); a round's mean goes into m by FOG_FIELD_BLEND; then, a byte each
# (0-255 for 0-1), the m of the 8 points of the cube it is the low corner of (corner x + 2 y + 4 z, four to a
# word), written by its probe turns, two bytes a turn (the cube's edge along x at y, z = the round's count's two
# low bits; the point's own byte every turn): the reader takes the cube in that one load and interpolates between
# the bytes
# (reading the 8 points at once held 29 more vector registers there than anywhere else in the shader on AMD's
# RDNA 4: a wave less per SIMD), and reads nothing where the sim's own extinction is 0 (no cloud, no fog). The fog's reach is the lattice's:
# FOG_FIELD_REACH_M (horizontal radius, height: smoothstep out), instead of NEAR_FOG_CAP_M. With FOG_FIELD_BIT from
# the add-on (its buffer holds the field); without it, or with the earlier fog, as before.
FOG_FIELD_REGION = 0x1400000
FOG_FIELD_N = (64, 32, 64)
FOG_FIELD_CELL_M = 31.25
FOG_FIELD_BYTES = 16
FOG_FIELD_RADIUS_M = 80.0
FOG_FIELD_POINTS = 32
FOG_FIELD_EDGE = 30.0
FOG_FIELD_BLEND = 0.5
FOG_FIELD_EARLY = 8
FOG_FIELD_ORDER = 13
FOG_FIELD_BIT = 1 << 12
FOG_FIELD_PROBES = 8
FOG_FIELD_TARGET = 300000.0
FOG_FIELD_NEAR = 16
FOG_FIELD_REACH_M = ((600.0, 850.0), (300.0, 430.0))
FOG_FIELD_GOLDEN = 2.399963229728653
FOG_FIELD_ONE = 32767.0
FOG_FIELD_COUNT_SHIFT, FOG_FIELD_TAG_SHIFT = 20, 25
assert all(n & (n - 1) == 0 for n in (*FOG_FIELD_N, FOG_FIELD_NEAR, FOG_FIELD_POINTS)) and FOG_FIELD_POINTS <= 32
assert 8000.0 / FOG_FIELD_CELL_M == 256 and all(256 % n == 0 for n in FOG_FIELD_N)
assert FOG_FIELD_POINTS * FOG_FIELD_ONE < 1 << FOG_FIELD_COUNT_SHIFT
assert FOG_FIELD_ORDER % 2 == 1 and 7 % 2 == 1  # (odd: each a permutation of the ball's points)
assert FOG_FIELD_POINTS <= 1 << (FOG_FIELD_TAG_SHIFT - FOG_FIELD_COUNT_SHIFT) and 64 + 1 <= 1 << (32 - FOG_FIELD_TAG_SHIFT)
# (the reader's points lie inside the window: a sample that far from the camera, a cell more, the camera's own cell)
assert FOG_FIELD_REACH_M[0][1] + 2 * FOG_FIELD_CELL_M <= FOG_FIELD_N[0] // 2 * FOG_FIELD_CELL_M
assert FOG_FIELD_REACH_M[1][1] + 2 * FOG_FIELD_CELL_M <= FOG_FIELD_N[1] // 2 * FOG_FIELD_CELL_M
# Structure inside clouds (C34, apply_cloud_inside): the view march's erosion
# noise looked up again at these periods (m; each divides 8 km, so the noise
# frame's 8 km jumps stay whole tiles). The two octaves' difference times
# C34 * INSIDE_DENSITY_GAIN varies the in-cloud fog's density (at least
# INSIDE_DENSITY_MIN to INSIDE_DENSITY_MAX of it); the first octave's change over INSIDE_SUN_M toward
# the sun times C34 * INSIDE_LIGHT_GAIN its light (within INSIDE_LIGHT_RANGE).
INSIDE_PERIODS_M = (200.0, 80.0)
INSIDE_SUN_M = 20.0
INSIDE_DENSITY_GAIN, INSIDE_LIGHT_GAIN = 4.0, 4.0
INSIDE_DENSITY_MIN, INSIDE_DENSITY_MAX = 0.05, 2.0
INSIDE_LIGHT_RANGE = (0.3, 2.0)
# ... faded out (smoothstep) from INSIDE_FADE_M to NEAR_FOG_OUT_M, where its lookups stop: the fog reaches farther
# since 24 Nov (NEAR_FOG_TAU), and a cut there was a shell in thin cloud
INSIDE_FADE_M = 200.0
NOISE_8KM = "0x3F20624DE0000000"  # the 8 km erosion octave's coordinate scale (1 / 8000 m)


def find_view_extinction(ir: Ir) -> dict:
    """The view march's cloud extinction: the product of its boundary ramp
    (the first from find_cloud_edges) and the cloud's extinction. Also the
    sample's altitude h, from the weather-volume lookup just before it."""
    edges = find_cloud_edges(ir)
    ramp = edges["ramps"][0][1]
    users = [n for n, (kind, a, b) in ir.binops.items() if kind == "fmul" and ramp in (a, b)]
    need(len(users) == 1, f"{ramp}: {len(users)} products with the view ramp")
    prod = users[0]
    _, a, b = ir.binops[prod]
    sigma = b if a == ramp else a
    need(sigma.startswith("%") and ir.defs[sigma] < ir.defs[prod], f"{prod}: no cloud extinction operand")
    heights = []
    for n, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or VOLUME_HEIGHT_SCALE not in (a, b):
            continue
        m = a if b == VOLUME_HEIGHT_SCALE else b
        line = ir.lines[ir.defs[m]] if m in ir.defs else ""
        mm = re.match(rf"\s+{re.escape(m)} = call float @dx\.op\.binary\.f32\(i32 35, float (\S+), float (\S+)\)", line)
        if mm and "0.000000e+00" in (mm[1], mm[2]):
            h = mm[2] if mm[1] == "0.000000e+00" else mm[1]
            if h.startswith("%") and ir.defs[h] < ir.defs[prod]:
                heights.append((ir.defs[n], h))
    need(heights, "no weather-volume altitude lookup before the view extinction")
    # the view march's: the last lookup before the product
    h = max(heights)[1]
    return {"prod": prod, "sigma": sigma, "height": h}


def cfg_blocks(ir: Ir) -> tuple:
    """The function's blocks: ([(label, first line, its terminator's line)], {label: its successors, in the
    terminator's order})."""
    start = next(i for i, l in enumerate(ir.lines) if l.startswith("define ")) + 1
    end = next(i for i in range(start, len(ir.lines)) if ir.lines[i].startswith("}"))
    blocks, succ, label, first = [], {}, "%0", start
    for i in range(start, end):
        m = re.match(r"; <label>:(\d+)", ir.lines[i]) or re.match(r"([\w.]+):\s*$", ir.lines[i])
        if m:
            label, first = f"%{m[1]}", i
        elif re.match(r"\s+(br|ret|switch) ", ir.lines[i]):
            need(label not in succ, f"{label}: two terminators")
            blocks.append((label, first, i))
            succ[label] = re.findall(r"label (%[\w.]+)", ir.lines[i])
    return blocks, succ


def find_march_frame(ir: Ir, site: dict) -> dict:
    """The view march's frame, in the stock IR (the fog field): the sample's position (pos: the position the
    erosion noise's frame coordinates come from, find_noise_lookups' first group, with its Global cbuffer), the
    camera's (origin: the position's loop phis start at origin + t0 dir), the sample's distance (dist, also the
    noise's level of detail) and MSFS's depth into the cloud there (depth)."""
    groups = find_noise_lookups(ir)
    need(groups, "no erosion-noise lookups (position - Global[51]) * scale")
    g = groups[0]
    header, pre = site["header"], site["pre"]
    origin = []
    for p in g["pos"]:
        need(block_of(ir, ir.defs[p]) == header, f"{p}: the first noise lookups' position isn't the view march's")
        b = ir.binops.get(p)
        need(b and b[0] == "fadd", f"{p}: the sample's position isn't a sum")
        phis = [o for o in b[1:] if o in ir.defs and PHI.match(ir.lines[ir.defs[o]])
                and block_of(ir, ir.defs[o]) == header]
        need(len(phis) == 1, f"{p}: {len(phis)} loop phis in the sample's position")
        m = re.match(rf"\s+{re.escape(phis[0])} = phi float \[ ({V}), ({V}) \], \[ ({V}), ({V}) \]$",
                     ir.lines[ir.defs[phis[0]]])
        need(m and pre in (m[2], m[4]), f"{phis[0]}: not a two-way phi from {pre}")
        init = m[1] if m[2] == pre else m[3]
        bi = ir.binops.get(init)
        need(bi and bi[0] == "fadd", f"{init}: the march's first position isn't origin + t0 dir")
        mul = [o for o in bi[1:] if ir.binops.get(o, ("",))[0] == "fmul"]
        need(len(mul) == 1, f"{init}: {len(mul)} products in the march's first position")
        o = bi[2] if bi[1] == mul[0] else bi[1]
        need(o.startswith("%") and ir.defs[o] < block_label_at(ir, header), f"{init}: no camera position")
        origin.append(o)
    dist = find_ap_depth(ir)
    need(block_of(ir, ir.defs[dist]) == header, f"{dist}: the sample's distance isn't the view march's")
    # (the noise's level of detail is Global[52].w + log2 of that distance, in every lookup of the march)
    for c0, _, _, _ in g["coords"]:
        users = [i for i in ir.users(c0) if "@dx.op.sampleLevel.f32" in ir.lines[i]]
        need(len(users) == 1, f"{c0}: {len(users)} noise lookups")
        lod = re.sub(r"\s+;.*$", "", ir.lines[users[0]]).rstrip(")").rsplit("float ", 1)[1]
        logs = []
        todo = [lod]
        while todo:
            v = todo.pop()
            if v in ir.unary and ir.unary[v][0] == "23":
                logs.append(ir.unary[v][1])
            elif ir.binops.get(v, ("",))[0] == "fadd":
                todo += [o for o in ir.binops[v][1:] if o.startswith("%")]
        need(logs == [dist], f"{c0}: the noise's level of detail from the logarithms of {logs}, not of {dist}")
    depth = find_cloud_edges(ir)["depth"]
    return {"pos": g["pos"], "global": g["global"], "origin": tuple(origin), "dist": dist, "depth": depth}


def emit_fog_field_box(em: Emitter, pos, origin) -> str:
    """The fog field's reach around the camera (FOG_FIELD_REACH_M): 1 inside, smoothstep out to 0, by the sample's
    horizontal distance and its height from the camera's."""
    d = [em.sub(pos[k], origin[k]) for k in range(3)]

    def fade(x, a, b):
        y = em.sat(em.mad(x, 1.0 / (b - a), -a / (b - a)))
        return em.sub(1.0, em.mul(em.mul(y, y), em.mad(y, -2.0, 3.0)))
    (a, b), (c, e) = FOG_FIELD_REACH_M
    return em.mul(fade(em.sqrt(em.mad(d[0], d[0], em.mul(d[2], d[2]))), a, b), fade(em.unary(6, d[1]), c, e))


def emit_fog_field_cell(em: Emitter, x: str, y: str, z: str) -> str:
    """A lattice point's record's address (i32 lattice coordinates, wrapped into the window)."""
    nx, ny, _ = FOG_FIELD_N
    parts = [em.new(f"and i32 {v}, {n - 1}") for v, n in zip((x, y, z), FOG_FIELD_N)]
    sy = em.new(f"shl i32 {parts[1]}, {nx.bit_length() - 1}")
    sz = em.new(f"shl i32 {parts[2]}, {(nx * ny).bit_length() - 1}")
    a = em.new(f"or i32 {em.new(f'or i32 {parts[0]}, {sy}')}, {sz}")
    return em.new(f"add i32 {em.new(f'shl i32 {a}, {FOG_FIELD_BYTES.bit_length() - 1}')}, {FOG_FIELD_REGION}")


def emit_fog_field_tag(em: Emitter, w) -> str:
    """The tag of the window a lattice point is in (w: its i32 coordinates), plus 1: 1..64."""
    tag = None
    for c, n in enumerate(FOG_FIELD_N):
        part = em.new(f"and i32 {em.new(f'lshr i32 {w[c]}, {n.bit_length() - 1}')}, 3")
        tag = part if tag is None else em.new(f"or i32 {tag}, {em.new(f'shl i32 {part}, {2 * c}')}")
    return em.new(f"add i32 {tag}, 1")


def emit_fog_field_lattice(em: Emitter, pos, glob: str) -> tuple:
    """The lattice point below a sample (i32 coordinates) and the sample's place in its cube (3 floats, 0-1)."""
    g51 = em.load(glob, 51)
    frac, lo = [], []
    for k in range(3):
        c = em.mul(em.sub(pos[k], em.ext(g51, k)), 1.0 / FOG_FIELD_CELL_M)
        fl = em.unary(27, c)  # Round_ni
        frac.append(em.sub(c, fl))
        lo.append(em.new(f"fptosi float {fl} to i32"))
    return lo, frac


def emit_fog_field_m(em: Emitter, uav: str, w) -> str:
    """A lattice point's m as the fog takes it: its record's, at least 0 (-1: its first samples), and 0 for a
    record of another window (the camera moved on and no probe has been here since)."""
    r = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, "
               f"i32 {emit_fog_field_cell(em, *w)}, i32 undef, i8 3, i32 4)")
    m = em.new(f"extractvalue %dx.types.ResRet.f32 {r}, 0")
    state = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {r}, 1')} to i32")
    own = em.new(f"icmp eq i32 {em.new(f'lshr i32 {state}, {FOG_FIELD_TAG_SHIFT}')}, {emit_fog_field_tag(em, w)}")
    return em.select(own, emit_fog_field_value(em, m), 0.0)


def emit_fog_field_value(em: Emitter, m: str) -> str:
    """A record's m as the fog takes it: at least 0 (-1: its first samples); below -1.5 a first mean, -(2 + it)."""
    return em.select(em.cmp("olt", m, -1.5), em.sub(-2.0, m), em.max(m, 0.0))


def emit_fog_field_byte(em: Emitter, value: str) -> str:
    """A point's m (0-1) as its byte in a cube's record (i32, 0-255)."""
    return em.new(f"fptoui float {em.mad(em.sat(value), 255.0, 0.5)} to i32")


def emit_fog_field_read(em: Emitter, pos, glob: str, uav: str) -> str:
    """The fog's fade at a sample from the field: the record of the lattice point below it holds its cube's 8
    points' m, a byte each; m trilinear between them, none for a record of another window; smoothstep of
    sat(2 m - 1)."""
    lo, frac = emit_fog_field_lattice(em, pos, glob)
    addr = em.new(f"add i32 {emit_fog_field_cell(em, *lo)}, 4")
    r = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, i32 {addr}, "
               "i32 undef, i8 7, i32 4)")
    state = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {r}, 0')} to i32")
    own = em.new(f"icmp eq i32 {em.new(f'lshr i32 {state}, {FOG_FIELD_TAG_SHIFT}')}, {emit_fog_field_tag(em, lo)}")
    words = [em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {r}, {k}')} to i32") for k in (1, 2)]

    def corner(c):
        part = words[c // 4] if c % 4 == 0 else em.new(f"lshr i32 {words[c // 4]}, {8 * (c % 4)}")
        if c % 4 != 3:
            part = em.new(f"and i32 {part}, 255")
        return em.new(f"uitofp i32 {part} to float")

    def lerp(a, b, f):
        return em.mad(em.sub(b, a), f, a)
    xs = [lerp(corner(2 * k), corner(2 * k + 1), frac[0]) for k in range(4)]  # (corner x + 2 y + 4 z)
    ys = [lerp(xs[0], xs[1], frac[1]), lerp(xs[2], xs[3], frac[1])]
    m = em.select(own, em.mul(lerp(ys[0], ys[1], frac[2]), 1.0 / 255.0), 0.0)
    u = em.sat(em.mad(m, 2.0, -1.0))
    return em.mul(em.mul(u, u), em.mad(u, -2.0, 3.0))


def fog_field_point(c) -> tuple:
    """The c-th sample of a lattice point's ball, in units of the ball's radius (x, y up, z): the points are a
    spiral over the sphere, the radii in an order of their own so that every part of the ball has its share; the
    samples take them in the order c FOG_FIELD_ORDER mod their number, so the first few already cover the ball (the
    probes' IR computes the same)."""
    n = FOG_FIELD_POINTS
    c = c * FOG_FIELD_ORDER % n
    z = 1.0 - (2.0 * c + 1.0) / n
    rho = math.sqrt(max(1.0 - z * z, 0.0))
    r = ((c * 7 % n + 0.5) / n) ** (1.0 / 3.0)
    return (r * rho * math.cos(c * FOG_FIELD_GOLDEN), r * z, r * rho * math.sin(c * FOG_FIELD_GOLDEN))


def apply_fog_field(ir: Ir, site: dict, frame: dict, prod: str) -> str:
    """(Not in patch_clouds since 13 Dec: one density at every distance has no use for it. It needs the near form's
    names (%mod.nf.g0, %mod.nf.w as they were) and %mod.fg.on: kept until the new look is confirmed.)
    ch_volumetric_clouds_render, the fog field (FOG_FIELD_*; last in patch_clouds): its reader at the in-cloud
    fog (apply_cloud_optical's %mod.ff.F, in real turns of the march where the fog has any weight), and its probes:
    the march's loop runs some turns first (none with the field off) whose sample is a lattice point's ball
    point (the position and its distance from the camera, the values MSFS's density code starts from); at the
    view extinction each stores its point's record. A probe turn takes the unlit way to the loop's latch, leaves
    every value the loop carries as it was, and neither it nor the latch after it leaves the loop.
    The turns are counted in the near steps' carried extinction (%mod.ns.sp, apply_near_steps: read only at the
    loop's top): -n before the march, up by one a probe turn, the last one handing on the first real step's own
    value; below -1/2 is a probe turn. Nothing of a probe turn is held through the march (a vector register each
    on AMD, for every thread, in every turn): what it needs is worked out where it is used."""
    t, dt, header = site["t"], site["dt"], site["header"]
    pos, origin, dist, depth, glob = frame["pos"], frame["origin"], frame["dist"], frame["depth"], frame["global"]
    for v in (*pos, *origin, dist, depth, prod, t, dt):
        need(v in ir.defs, f"{v}: gone after the steps before")
    # (the block before the loop as it is now: the steps before may have split the stock one)
    m = re.match(rf"\s+{re.escape(t)} = phi float \[ (\S+), ({V}) \], \[ (\S+), ({V}) \]$", ir.lines[ir.defs[t]])
    need(m, f"{t}: not a two-way phi")
    back = [k for k in (1, 3) if ir.binops.get(m[k], ("",))[0] == "fadd" and set(ir.binops[m[k]][1:]) == {dt, t}]
    need(len(back) == 1, f"{t}: no latch value t + dt")
    latch, pre = (m[2], m[4]) if back[0] == 1 else (m[4], m[2])
    tid = []
    for c in (0, 1):
        mt = re.search(rf"^\s+(%\d+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 {c}\)", "\n".join(ir.lines), re.M)
        need(mt, f"no thread id {c}")
        tid.append(mt[1])
    n_pts, (nx, ny, nz) = FOG_FIELD_POINTS, FOG_FIELD_N
    rr = "%dx.types.ResRet.f32"
    need("%mod.ns.sp" in ir.defs and "%mod.ns.i" in ir.defs, "no near steps (their carried extinction counts the turns)")

    def camera(em: Emitter, tag: str) -> list:
        """The camera's position worked out here again (cbuffer reads and a sum)."""
        memo, lines = {}, []
        out = [clone_chain(ir, o, {}, tag, lines, memo) for o in origin]
        need(len(lines) <= 24, f"the camera's position takes {len(lines)} instructions")
        em.lines += lines
        return out
    # ---- the reader, where the fog has any weight (real turns only)
    at = ir.defs["%mod.nf.g0"]
    need(ir.defs["%mod.nf.w"] in dominating_lines(ir, at) and all(ir.defs[p] in dominating_lines(ir, at) for p in pos),
         "the fog's weight or the sample's position doesn't reach its fade")
    sigma = re.match(r"  %mod\.op\.r = fmul fast float (\S+), ", ir.lines[ir.defs["%mod.op.r"]])[1]  # (the sim's)
    need(ir.defs[sigma] in dominating_lines(ir, at), "the sim's extinction doesn't reach the fog's fade")
    rd = Emitter("ffr.")
    rd.lines += capture_uav_lines("ffu")
    fval = emit_fog_field_read(rd, pos, glob, "%mod.ffu.u")
    before = ["  %mod.ff.c0 = and i1 %mod.fg.on, %mod.fg.real",
              "  %mod.ff.c1 = fcmp fast ogt float %mod.nf.w, 0.000000e+00",
              f"  %mod.ff.c2 = fcmp fast ogt float {sigma}, 0.000000e+00",  # (no cloud of the sim's: no fog)
              "  %mod.ff.c3 = and i1 %mod.ff.c0, %mod.ff.c1",
              "  %mod.ff.c = and i1 %mod.ff.c3, %mod.ff.c2"]
    lines, names, edits = guard_block(ir, at, "%mod.ff.c", rd.lines, {"F": (fval, "0.000000e+00")}, "ff")
    need(names["F"] == "%mod.ff.F", "the reader's name")
    for j, new in edits:
        ir.lines[j:j + 1] = new
    ir.lines[at:at] = before + lines
    ir.reindex()
    # ---- before the march: the probes a thread makes, the camera's lattice point
    k = block_label_at(ir, pre)
    while not re.match(r"\s+(br|ret|switch) ", ir.lines[k]):
        k += 1
    need(ir.lines[k].strip() == f"br label {header}", f"{pre} doesn't enter the march")
    uv = find_screen_uv(ir)
    ok = dominating_lines(ir, k)
    need(all(ir.defs[s] in ok for _, s in uv), "the screen's scale doesn't reach the march")
    pitch = screen_pitch(ir)
    pe = Emitter("fgi.")
    per = pe.mul(pe.mul(uv[0][1], uv[1][1]), FOG_FIELD_TARGET * pitch * pitch)  # (the target over the threads)
    # (the same in every thread: through WaveReadLaneFirst, a scalar register on AMD instead of a vector one)
    want = pe.uniform(pe.min(pe.max(pe.unary(28, per), 1.0), float(FOG_FIELD_PROBES)))  # Round_pi
    # (the turns' count: -n in the near steps' carried extinction, the first real step's own value with none)
    pe.lines.append(f"  %mod.fg.si = select i1 %mod.fg.on, float {pe.sub(0.0, want)}, float %mod.ns.i")
    frm = pe.new("lshr i32 %mod.nfc.flags, 16")
    cs, ts = FOG_FIELD_COUNT_SHIFT, FOG_FIELD_TAG_SHIFT

    def record(ps: Emitter, uav: str, whole: bool = False) -> dict:
        """A probe turn's lattice point (by the thread's, the frame's and the turn's hash: a quarter of them near the
        camera) and its record as it is now: the round's count and sum and m, or a fresh start for a record of
        another window. Worked out where it is needed (the loop's top for the point, the store for the record): a
        value held between them is a vector register through the whole march on AMD."""
        g51 = ps.load(glob, 51)
        eye = camera(ps, ps.prefix + "o")
        cam = []
        for c in range(3):
            fl = ps.unary(27, ps.mul(ps.sub(eye[c], ps.ext(g51, c)), 1.0 / FOG_FIELD_CELL_M))
            cam.append(ps.new(f"fptosi float {fl} to i32"))
        h = ps.new(f"mul i32 {tid[0]}, 73856093")
        h = ps.new(f"xor i32 {h}, {ps.new(f'mul i32 {tid[1]}, 19349663')}")
        h = ps.new(f"xor i32 {h}, {ps.new(f'mul i32 {frm}, 83492791')}")
        turn = ps.new("bitcast float %mod.ns.sp to i32")  # (the turn's count, as it rides: -n .. -1)
        h = ps.new(f"xor i32 {h}, {ps.new(f'mul i32 {turn}, -1640531535')}")
        for shift, mult in ((15, 741103597), (12, 695872825), (15, None)):
            h = ps.new(f"xor i32 {h}, {ps.new(f'lshr i32 {h}, {shift}')}")
            if mult:
                h = ps.new(f"mul i32 {h}, {mult}")
        near = ps.new(f"icmp ugt i32 {h}, {-(1 << 30) - 1}")  # (the hash's top two bits set: a quarter)
        w, bit = [], 0
        for c, n in enumerate(FOG_FIELD_N):
            r = ps.new(f"and i32 {ps.new(f'lshr i32 {h}, {bit}')}, {n - 1}")
            bit += n.bit_length() - 1
            span = min(FOG_FIELD_NEAR, n)
            rn = ps.new(f"add i32 {ps.new(f'and i32 {r}, {span - 1}')}, {-(span // 2)}")
            rf = ps.new(f"add i32 {r}, {-(n // 2)}")
            w.append(ps.new(f"add i32 {cam[c]}, {ps.new(f'select i1 {near}, i32 {rn}, i32 {rf}')}"))
        tag = emit_fog_field_tag(ps, w)  # (1..64: never an empty record's 0)
        addr = emit_fog_field_cell(ps, *w)
        rec = ps.new(f"call {rr} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, i32 {addr}, i32 undef, "
                     f"i8 {15 if whole else 3}, i32 4)")
        m_old = ps.new(f"extractvalue {rr} {rec}, 0")
        pk = ps.new(f"bitcast float {ps.new(f'extractvalue {rr} {rec}, 1')} to i32")
        fresh = ps.new(f"icmp eq i32 {ps.new(f'lshr i32 {pk}, {ts}')}, {tag}")
        cnt_old = ps.new(f"and i32 {ps.new(f'lshr i32 {pk}, {cs}')}, {(1 << (ts - cs)) - 1}")
        cnt = ps.new(f"select i1 {fresh}, i32 {cnt_old}, i32 0")
        sm_old = ps.new(f"and i32 {pk}, {(1 << cs) - 1}")
        sm = ps.new(f"select i1 {fresh}, i32 {sm_old}, i32 0")
        carry = ps.select(fresh, m_old, -1.0)
        hi_bits = ps.new(f"or i32 {ps.new(f'shl i32 {tag}, {ts}')}, {ps.new(f'shl i32 {cnt}, {cs}')}")
        state = ps.new(f"or i32 {hi_bits}, {sm}")
        out = {"w": w, "addr": addr, "cnt": cnt, "carry": carry, "state": state, "g51": g51, "eye": eye}
        if whole:  # (the cube's two words as they are: none for a record of another window)
            out["cube"] = []
            for k in (2, 3):
                part = ps.new(f"extractvalue {rr} {rec}, {k}")
                bits = ps.new(f"bitcast float {part} to i32")
                out["cube"].append(ps.new(f"select i1 {fresh}, i32 {bits}, i32 0"))
        return out
    ir.lines[k:k] = pe.lines
    ir.reindex()
    # ---- the loop's header: the turn's count, a probe turn's point and its record
    top = block_label_at(ir, header) + 1
    while re.match(rf"\s+{V} = phi ", ir.lines[top]):
        top += 1
    j = ir.defs["%mod.ns.sp"]
    msp = re.match(rf"(\s+%mod\.ns\.sp = phi float )\[ %mod\.ns\.i, ({V}) \], \[ ({V}), ({V}) \]$", ir.lines[j])
    need(msp and msp[2] == pre and msp[4] == latch and msp[3] == prod and block_of(ir, j) == header,
         "the near steps' carried extinction isn't the march's (from its first step's value, then the extinction)")
    ir.lines[j] = f"{msp[1]}[ %mod.fg.si, {pre} ], [ %mod.fg.sn, {latch} ]"
    head = []
    # (an ordered compare, not fast: a real turn's extinction that isn't a number is a real turn)
    after = ["  %mod.fg.probe = fcmp olt float %mod.ns.sp, -5.000000e-01",
             "  %mod.fg.real = xor i1 %mod.fg.probe, true",
             "  %mod.fg.sl = fcmp ogt float %mod.ns.sp, -1.500000e+00",  # (the last probe turn)
             "  %mod.fg.sq = fadd float %mod.ns.sp, 1.000000e+00",
             "  %mod.fg.spn = select i1 %mod.fg.sl, float %mod.ns.i, float %mod.fg.sq"]
    ps = Emitter("fgs.")
    ps.lines += capture_uav_lines("fgu")
    at_top = record(ps, "%mod.fgu.u")
    w, cnt, g51, eye = at_top["w"], at_top["cnt"], at_top["g51"], at_top["eye"]
    which = ps.new(f"and i32 {ps.new(f'mul i32 {cnt}, {FOG_FIELD_ORDER}')}, {n_pts - 1}")  # (the sample's point)
    cf = ps.new(f"uitofp i32 {which} to float")
    z = ps.mad(cf, -2.0 / n_pts, 1.0 - 1.0 / n_pts)
    rho = ps.sqrt(ps.max(ps.sub(1.0, ps.mul(z, z)), 0.0))
    ang = ps.mul(cf, FOG_FIELD_GOLDEN)
    perm = ps.new(f"and i32 {ps.new(f'mul i32 {which}, 7')}, {n_pts - 1}")
    turn = ps.new(f"uitofp i32 {perm} to float")
    rad = ps.mul(ps.exp2(ps.mul(ps.unary(23, ps.mad(turn, 1.0 / n_pts, 0.5 / n_pts)), 1.0 / 3.0)), FOG_FIELD_RADIUS_M)
    rxz = ps.mul(rad, rho)
    off = (ps.mul(rxz, ps.unary(12, ang)), ps.mul(rad, z), ps.mul(rxz, ps.unary(13, ang)))
    pt = []
    for c in range(3):
        wf = ps.new(f"sitofp i32 {w[c]} to float")
        pt.append(ps.add(ps.mad(wf, FOG_FIELD_CELL_M, off[c]), ps.ext(g51, c)))
    d = [ps.sub(pt[c], eye[c]) for c in range(3)]
    far = ps.max(ps.sqrt(ps.mad(d[0], d[0], ps.mad(d[1], d[1], ps.mul(d[2], d[2])))), 1.0)
    outs = {"px": (pt[0], "0.000000e+00"), "py": (pt[1], "0.000000e+00"), "pz": (pt[2], "0.000000e+00"),
            "pd": (far, "1.000000e+00")}
    ir.lines[top:top] = head + after
    ir.reindex()
    at = top + len(head) + len(after)
    lines, names, edits = guard_block(ir, at, "%mod.fg.probe", ps.lines, outs, "fgp")
    for j, new in edits:
        ir.lines[j:j + 1] = new
    ir.lines[at:at] = lines
    ir.reindex()
    # ---- the sample of a probe turn: its position and distance in place of the ray's
    for n, (v, name) in enumerate(zip((*pos, dist), ("px", "py", "pz", "pd"))):
        j = ir.defs[v]
        need(j > ir.defs[names["pd"]] and block_of(ir, j) == "%mod.fgp.join", f"{v}: not after the probe's point")
        rhs = ir.lines[j].split(" = ", 1)[1]
        ir.lines[j:j + 1] = [f"  %mod.fg.r{n} = {rhs}",
                             f"  {v} = select i1 %mod.fg.probe, float {names[name]}, float %mod.fg.r{n}"]
        ir.reindex()
    # ---- at the view extinction: a probe turn stores its point's record
    st = Emitter("fgw.")
    x = st.sat(st.mad(depth, 0.5 / FOG_FIELD_EDGE, 0.5))
    ind = st.mul(st.mul(x, x), st.mad(x, -2.0, 3.0))
    ii = st.new(f"fptoui float {st.mad(ind, FOG_FIELD_ONE, 0.5)} to i32")
    # (the point and its record again: the same hash as at the loop's top, the record as it is now)
    st.lines += capture_uav_lines("fgv")
    now = record(st, "%mod.fgv.u", whole=True)
    st.lines += [f"  %mod.fgt.ad = add i32 {now['addr']}, 0",
                 f"  %mod.fgt.st = or i32 {now['state']}, 0",
                 f"  %mod.fgt.mc = call float @dx.op.binary.f32(i32 35, float {now['carry']}, float {now['carry']})"]
    cnt1 = st.new(f"and i32 {st.new(f'lshr i32 %mod.fgt.st, {cs}')}, {(1 << (ts - cs)) - 1}")
    cnt2 = st.new(f"add i32 {cnt1}, 1")
    sm1 = st.new(f"and i32 %mod.fgt.st, {(1 << cs) - 1}")
    sm2 = st.new(f"add i32 {sm1}, {ii}")
    done = st.new(f"icmp uge i32 {cnt2}, {n_pts}")
    mean = st.mul(st.new(f"uitofp i32 {sm2} to float"), 1.0 / (n_pts * FOG_FIELD_ONE))
    mc = "%mod.fgt.mc"
    first = st.cmp("olt", mc, 0.0)
    commit = st.select(first, mean, st.mad(st.sub(mean, mc), FOG_FIELD_BLEND, mc))
    # (a point's first round: -1, then from FOG_FIELD_EARLY samples on -(2 + their mean so far), a first mean)
    enough = st.new(f"icmp uge i32 {cnt2}, {FOG_FIELD_EARLY}")
    so_far = st.div(st.new(f"uitofp i32 {sm2} to float"), st.mul(st.new(f"uitofp i32 {cnt2} to float"), FOG_FIELD_ONE))
    m_new = st.select(done, commit, st.select(first, st.select(enough, st.sub(-2.0, so_far), -1.0), mc))
    going = st.new(f"or i32 {st.new(f'shl i32 {cnt2}, {cs}')}, {sm2}")
    low = st.new(f"select i1 {done}, i32 0, i32 {going}")
    tag_bits = st.new(f"and i32 %mod.fgt.st, {-(1 << ts)}")
    word = st.new(f"bitcast i32 {st.new(f'or i32 {tag_bits}, {low}')} to float")
    # the cube this point is the low corner of, a quarter of it a turn: its edge along x at y, z = the round's
    # count's two low bits, the two points' m as bytes into their word (z) at their place (y); the rest as it is;
    # the point's own byte (the first word's first) every turn. (More loads side by side here raise AMD's register
    # count over the shader's most elsewhere: 7 by 15, 4 by 12.)
    ybit = st.new(f"and i32 {cnt1}, 1")
    zbit = st.new(f"and i32 {st.new(f'lshr i32 {cnt1}, 1')}, 1")
    wy = st.new(f"add i32 {now['w'][1]}, {ybit}")
    wz = st.new(f"add i32 {now['w'][2]}, {zbit}")
    wx1 = st.new(f"add i32 {now['w'][0]}, 1")
    edge = emit_fog_field_byte(st, emit_fog_field_m(st, "%mod.fgv.u", [now["w"][0], wy, wz]))
    far_byte = emit_fog_field_byte(st, emit_fog_field_m(st, "%mod.fgv.u", [wx1, wy, wz]))
    edge = st.new(f"or i32 {edge}, {st.new(f'shl i32 {far_byte}, 8')}")
    shift = st.new(f"shl i32 {ybit}, 4")  # (0 or 16: the edge's place in its word)
    placed = st.new(f"shl i32 {edge}, {shift}")
    keep = st.new(f"xor i32 {st.new(f'shl i32 65535, {shift}')}, -1")
    is_upper = st.new(f"icmp ne i32 {zbit}, 0")
    old_word = st.new(f"select i1 {is_upper}, i32 {now['cube'][1]}, i32 {now['cube'][0]}")
    new_word = st.new(f"or i32 {st.new(f'and i32 {old_word}, {keep}')}, {placed}")
    own_byte = emit_fog_field_byte(st, emit_fog_field_value(st, m_new))
    lower = st.new(f"select i1 {is_upper}, i32 {now['cube'][0]}, i32 {new_word}")
    lower = st.new(f"or i32 {st.new(f'and i32 {lower}, -256')}, {own_byte}")
    cube0 = st.new(f"bitcast i32 {lower} to float")
    upper_word = st.new(f"select i1 {is_upper}, i32 {new_word}, i32 {now['cube'][1]}")
    cube1 = st.new(f"bitcast i32 {upper_word} to float")
    st.lines.append("  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.fgv.u, i32 %mod.fgt.ad, "
                    f"i32 undef, float {m_new}, float {word}, float {cube0}, float {cube1}, i8 15, i32 4)")
    at = ir.defs[prod]
    need(ir.defs[depth] in dominating_lines(ir, at), f"{depth}: the depth into the cloud doesn't reach the extinction")
    lines, _, edits = guard_block(ir, at, "%mod.fg.probe", st.lines, {}, "fgt")
    for j, new in edits:
        ir.lines[j:j + 1] = new
    ir.lines[at:at] = lines
    ir.reindex()
    # (the near steps' carried extinction: a real turn's own, a probe turn's count on by one; by the unlit way
    # here, a lit step's is the extinction itself at the latch, below)
    j = ir.defs[prod]
    ir.lines[j + 1:j + 1] = [f"  %mod.fg.su = select i1 %mod.fg.probe, float %mod.fg.spn, float {prod}"]
    ir.reindex()
    # ---- a probe turn's way through the loop
    blocks, succ = cfg_blocks(ir)
    span = {name: (a, b) for name, a, b in blocks}
    preds = {name: [p for p, s in succ.items() if name in s] for name in span}
    loop, todo = {header, latch}, [latch]
    while todo:
        for p in preds[todo.pop()]:
            if p not in loop:
                loop.add(p)
                todo.append(p)
    need(pre not in loop and "%0" not in loop, "the march's loop reaches back to its entry")
    need(set(preds[header]) == {pre, latch}, f"{header}: entered from {sorted(preds[header])}")
    edits_, unlit, n_exit = [], [], 0

    def force(block: str, stay: str, tag: str, probe: str = "%mod.fg.probe", real: str = "%mod.fg.real") -> None:
        """block's two-way branch takes `stay` in a probe turn."""
        j = span[block][1]
        mb = re.match(rf"(\s+br i1 )({V})(, label ({V}), label ({V}).*)$", ir.lines[j])
        need(mb and stay in (mb[4], mb[5]) and mb[4] != mb[5], f"{block}: no two-way branch with {stay}")
        new = f"%mod.fg.{tag}"
        how = f"or i1 {mb[2]}, {probe}" if mb[4] == stay else f"and i1 {mb[2]}, {real}"
        edits_.append((j, [f"  {new} = {how}", f"{mb[1]}{new}{mb[3]}"]))
    for b in sorted(loop - {latch}):
        j = span[b][1]
        need(re.match(r"\s+br ", ir.lines[j]), f"{b}: the loop's block doesn't end in a branch")
        outside = [s for s in succ[b] if s not in loop]
        need(len(outside) <= 1, f"{b}: leaves the loop twice")
        if latch in succ[b] and len(succ[b]) == 2:
            need(not outside, f"{b}: to the latch or out of the loop")
            unlit.append(b)
            force(b, latch, f"u{len(unlit)}")
        elif outside:
            need(len(succ[b]) == 2, f"{b}: leaves the loop without a condition")
            force(b, next(s for s in succ[b] if s in loop), f"x{n_exit}")
            n_exit += 1
    need(len(unlit) == 1, f"{len(unlit)} two-way branches to the march's latch")
    # the turns' count at the latch: a phi (no value of its own through the lit steps' work: the extinction is held
    # there anyway). A real turn's at least 0, whatever the extinction is: only the counts are below 0, so the
    # probe turns end: at most FOG_FIELD_PROBES of them, then every turn is the march's own
    lit_way = [b for b in preds[latch] if b != unlit[0]]
    need(len(preds[latch]) == 2 and len(lit_way) == 1 and block_of(ir, ir.defs["%mod.fg.su"]) == unlit[0],
         f"{latch}: entered from {sorted(preds[latch])} (the unlit way and the lit steps' end)")
    need(ir.defs[prod] in dominating_lines(ir, span[lit_way[0]][1]), f"{prod}: doesn't reach the lit steps' end")
    la = span[latch][0] + 1
    while re.match(rf"\s+{V} = phi ", ir.lines[la]):
        la += 1
    need(la < span[latch][1], f"{latch}: nothing between its phis and its branch")
    # (... and whether the turn was a probe turn: the flag from the unlit way, false from a lit step: as a value
    # held from the loop's top it would be alive through the lit steps' work)
    edits_.append((la, [f"  %mod.fg.sp0 = phi float [ %mod.fg.su, {unlit[0]} ], [ {prod}, {lit_way[0]} ]",
                        f"  %mod.fg.pl = phi i1 [ %mod.fg.probe, {unlit[0]} ], [ false, {lit_way[0]} ]",
                        "  %mod.fg.pr = xor i1 %mod.fg.pl, true",
                        "  %mod.fg.sx = call float @dx.op.binary.f32(i32 35, float %mod.fg.sp0, float 0.000000e+00)",
                        "  %mod.fg.sn = select i1 %mod.fg.pl, float %mod.fg.sp0, float %mod.fg.sx",
                        ir.lines[la]]))
    need(set(succ[latch]) - loop and header in succ[latch] and len(succ[latch]) == 2,
         f"{latch}: the latch doesn't branch to the header or out")
    force(latch, header, "go", "%mod.fg.pl", "%mod.fg.pr")
    # ... and the values the loop carries: unchanged by a probe turn. The latch's phis give them so by the unlit
    # way; any other is held by a select with its phi: right where the turn works it out if that is at the loop's
    # top (the step's start, the position: every later use takes the held value, so nothing waits for the latch),
    # else at the latch
    top_blocks = {header, "%mod.fgp.go", "%mod.fgp.join"}
    a, b = span[latch]
    latch_phis = {}
    for i in range(a, b + 1):
        if mp := re.match(rf"\s+({V}) = phi \S+ (.*)$", ir.lines[i]):
            latch_phis[mp[1]] = dict((lab, val) for val, lab in re.findall(rf"\[ (\S+), ({V}) \]", mp[2]))
    sel, early, carried = [], [], 0
    a, b = span[header]
    for i in range(a, b + 1):
        mp = re.match(rf"\s+({V}) = phi (\S+) \[ (\S+), ({V}) \], \[ (\S+), ({V}) \]$", ir.lines[i])
        if not mp:
            need(" = phi " not in ir.lines[i], f"{header}: a phi that isn't two-way")
            continue
        name, ty = mp[1], mp[2]
        need({mp[4], mp[6]} == {pre, latch}, f"{name}: not from {pre} and {latch}")
        back = mp[3] if mp[4] == latch else mp[5]
        carried += 1
        if name == "%mod.ns.sp" or latch_phis.get(back, {}).get(unlit[0]) == name:
            continue
        new = f"%mod.fg.h{len(sel) + len(early)}"
        hold = f"  {new} = select i1 %mod.fg.probe, {ty} {name}, {ty} {back}"
        if back in ir.defs and block_of(ir, ir.defs[back]) == "%mod.fgp.join":
            early.append((back, new, hold))
            continue
        sel.append(hold)
        line, old = ir.lines[i], f"[ {back}, {latch} ]"
        cut = line.rindex(old)
        edits_.append((i, [line[:cut] + f"[ {new}, {latch} ]" + line[cut + len(old):]]))
    j = span[latch][1]
    for e in edits_:
        if e[0] == j:
            e[1][0:0] = sel
    for j, new in sorted(edits_, key=lambda e: -e[0]):
        ir.lines[j:j + 1] = new
    ir.reindex()
    for back, new, hold in early:  # (held where it is worked out: every use after it, the phis' too, takes it)
        j = ir.defs[back]
        pat = re.compile(rf"{re.escape(back)}(?![\w.])")
        for i in range(len(ir.lines)):
            if i != j and pat.search(ir.lines[i]):
                need(i > j or " = phi " in ir.lines[i], f"{back}: used before it is worked out, line {i}")
                ir.lines[i] = pat.sub(new, ir.lines[i])
        ir.lines[j + 1:j + 1] = [hold]
        ir.reindex()
    held = len(sel) + len(early)
    # ... and nothing else it stores: every other store in the blocks a probe turn can run is behind a branch that
    # a probe turn doesn't take (the unlit way and ours)
    blocks, succ = cfg_blocks(ir)
    span = {name: (a, b) for name, a, b in blocks}
    reach, todo = {header}, [header]
    while todo:
        blk = todo.pop()
        nxt = succ[blk]
        mb = re.match(rf"\s+br i1 ({V}), label ({V}), label ({V})", ir.lines[span[blk][1]])
        if mb and mb[1] in ir.defs:
            rhs = ir.lines[ir.defs[mb[1]]].split(" = ", 1)[1]
            if mb[1] == "%mod.fg.probe" or re.fullmatch(rf"or i1 {V}, %mod\.fg\.(probe|pl)", rhs):
                nxt = [mb[2]]
            elif mb[1] == "%mod.ff.c" or re.fullmatch(rf"and i1 {V}, %mod\.fg\.(real|pr)", rhs):
                nxt = [mb[3]]
        for s in nxt:
            if s not in reach and s != header:
                reach.add(s)
                todo.append(s)
    stores = [blk for blk in sorted(reach) for i in range(span[blk][0], span[blk][1] + 1)
              if re.search(r"@dx\.op\.(rawBufferStore|textureStore|bufferStore)", ir.lines[i])]
    need(stores == ["%mod.fgt.go"], f"a probe turn stores in {stores}")
    need(not reach - loop, f"a probe turn leaves the loop: {sorted(reach - loop)}")
    # ... and what it stores comes from its own point alone: the depth's instructions, followed back to the probe's
    # position and distance (taken as they are), use none of the values the loop carries nor the ray's own sample
    carried_names = {re.match(rf"\s+({V}) = phi ", ir.lines[i])[1] for i in range(*span[header])
                     if re.match(rf"\s+{V} = phi ", ir.lines[i])}
    ray = carried_names | {f"%mod.fg.r{n}" for n in range(4)} | {dt} | {new for _, new, _ in early}
    seen, todo = set(), [depth]
    while todo:
        v = todo.pop()
        if v in seen or v in (*pos, dist) or v not in ir.defs:
            continue
        seen.add(v)
        need(v not in ray, f"{depth}: the depth into the cloud comes from the ray's {v}, not only from the sample's position")
        todo += re.findall(V, re.sub(r"\s+;.*$", "", ir.lines[ir.defs[v]].split(" = ", 1)[1]))
    need(len(seen) > 10, f"{depth}: its instructions weren't followed")
    return (f"fog field: {nx} x {ny} x {nz} points of {FOG_FIELD_CELL_M:g} m, up to {FOG_FIELD_PROBES} probe turns "
            f"(the unlit branch in {unlit[0]}, {n_exit} other way(s) out held, {held} of {carried} carried "
            f"values held by a select, {len(early)} of them at the loop's top)")


def apply_cloud_optical(ir: Ir) -> str:
    """ch_volumetric_clouds_render: the clouds' density (C47 in C16's slot,
    C17-C19), exactly stock while C16's slot <= 0.

    MSFS's cloud extinction is about 0.005-0.013/m in cumulus cores and much
    lower near bases, where real water clouds have 0.02-0.1/m, so bases and
    edges are see-through and an overcast lets the sun glow through. For liquid clouds the view march uses instead
        sigma' = S T K (sigma / 0.01)^C17
    (S: the setting, at least 1 (below, the shell: Solid edges); T: the temperature factor, C33's slot;
    K: a cumulus's, CLOUD_DENSITY_K, from the cloud's water; C17: the
    profile exponent, 1 if <= 0 = stock profile, 1/3 = real: extinction
    growing as (height above base)^(2/3)). Toward the ice altitude C18 (m,
    6000 if <= 0), blended over the 3 km below it, clouds return to MSFS's
    profile scaled by C19 (1 if <= 0): cirrus stays thin, and thin mid-level
    sheets keep their translucent, soft edges instead of turning into opaque
    sheets with cut-out holes. Only the view march: the
    lighting (MSFS's light volume and short sun march) is unchanged, so the
    visible surface gets more solid without darkening the cloud. At most
    OPTICAL_STEP_TAU per march step (sigma' <= tau / step).

    Solid edges (SOLID_EDGE_FLOAT, C45 > 0, or the shell): sigma' only inside, from the sim's sigma through the
    outer shell, a = RIM_SHELL_MAX (1 - S) depth units (the setting below 1, since 13 Dec; 0 from 1), to it at C45
    depth units further in (the depth: MSFS's, which its own edge ramp uses), or a march step where that's
    longer: sigma + smoothstep(0, max(C45, step), depth - a) (sigma' - sigma).

    One density at every distance: near the camera only the steps are finer (apply_near_steps). The extinction is
        r (sigma + i l m (sigma' - sigma))
    r the view ramp, i = sat((t - NEAR_FOG_INNER_M) / NEAR_FOG_INNER_M) (the cockpit keeps the sim's own), l the
    floor: only above the reported cloud base, sat((h - floor) / NEAR_FOG_FLOOR_FADE_M), at every distance, the
    floor from the debug buffer: the generator's from its layers while fresh (LAYER_FLOOR: presets, injected
    weather), else the nearest METAR's (FOG_FLOOR: live weather), else none (the weather volume's slices are 80-110 m
    thick near the ground, so a low deck can start well below its reported base: OVC004 at EDDF ~30 m above the
    field), and m the structure (C34, apply_cloud_inside: 1 beyond its reach). The sample is at the end of its step
    near the camera (MSFS jitters it only beyond 40 m), so a pixel on the wing integrates exactly the cloud in front
    of it. (Until 13 Dec near the camera the density had edges of its own, faded in from a cloud's surface over the
    fog field's metres and blended in by distance: a cloud's thinner parts went see-through as the camera came near;
    until 12 Dec it was the in-cloud fog, C33, a density of its own.)"""
    v = find_view_extinction(ir)
    prod, sigma, h = v["prod"], v["sigma"], v["height"]
    edges = find_cloud_edges(ir)
    _, step = view_march_step(ir, edges["ramps"][0][0])
    need(ir.defs[step] < ir.defs[prod], f"{step}: the march step comes after the extinction")
    depth = edges["depth"]  # (MSFS's depth into the cloud)
    need(ir.defs[depth] < ir.defs[prod], f"{depth}: the depth into the cloud comes after the extinction")
    t = find_ap_depth(ir)  # the sample's distance along the view ray (m)
    need(ir.defs[t] < ir.defs[prod], f"{t}: the sample's distance comes after the extinction")
    i = ir.defs[prod]
    _, a, b = ir.binops[prod]
    ramp = a if b == sigma else b
    lines = [
        f"  %mod.op.r = fmul fast float {sigma}, {f32(1.0 / OPTICAL_REF)}",
        "  %mod.op.l = call float @dx.op.unary.f32(i32 23, float %mod.op.r)",
        "  %mod.op.e = fmul fast float %mod.op.l, %mod.cog",
        "  %mod.op.p = call float @dx.op.unary.f32(i32 21, float %mod.op.e)",
        "  %mod.op.w = fmul fast float %mod.op.p, %mod.cok",
        f"  %mod.op.ih0 = fsub fast float {h}, %mod.coh",
        f"  %mod.op.ih = fadd fast float %mod.op.ih0, {f32(OPTICAL_ICE_BLEND_M)}",
        f"  %mod.op.iy = fmul fast float %mod.op.ih, {f32(1.0 / OPTICAL_ICE_BLEND_M)}",
        "  %mod.op.iw = call float @dx.op.unary.f32(i32 7, float %mod.op.iy)",
        f"  %mod.op.iv = fmul fast float {sigma}, %mod.coki",
        "  %mod.op.d = fsub fast float %mod.op.iv, %mod.op.w",
        "  %mod.op.m = call float @dx.op.tertiary.f32(i32 46, float %mod.op.d, float %mod.op.iw, float %mod.op.w)",
        f"  %mod.op.cap = fdiv fast float {f32(OPTICAL_STEP_TAU)}, {step}",
        "  %mod.op.mc = call float @dx.op.binary.f32(i32 36, float %mod.op.m, float %mod.op.cap)",
        # solid edges (SOLID_EDGE_FLOAT, C45): from the sim's extinction through the shell (%mod.csh: RIM_SHELL_MAX
        # (1 - S) depth units) to the solid one at the width further in, at least a march step; without either the
        # whole cloud solid
        f"  %mod.se.f = extractvalue %dx.types.CBufRet.f32 %mod.cr{SOLID_EDGE_FLOAT // 4}, {SOLID_EDGE_FLOAT % 4}",
        f"  %mod.se.wd = call float @dx.op.binary.f32(i32 35, float %mod.se.f, float {step})",
        f"  %mod.se.xs = fsub fast float {depth}, %mod.csh",
        "  %mod.se.x0 = fdiv fast float %mod.se.xs, %mod.se.wd",
        "  %mod.se.x = call float @dx.op.unary.f32(i32 7, float %mod.se.x0)",
        "  %mod.se.x3 = call float @dx.op.tertiary.f32(i32 46, float %mod.se.x, float -2.000000e+00, "
        "float 3.000000e+00)",
        "  %mod.se.xx = fmul fast float %mod.se.x, %mod.se.x",
        "  %mod.se.ss = fmul fast float %mod.se.xx, %mod.se.x3",
        "  %mod.se.on0 = fcmp fast ogt float %mod.se.f, 0.000000e+00",
        "  %mod.se.on1 = fcmp fast ogt float %mod.csh, 0.000000e+00",
        "  %mod.se.on = or i1 %mod.se.on0, %mod.se.on1",
        "  %mod.se.w = select i1 %mod.se.on, float %mod.se.ss, float 1.000000e+00",
        f"  %mod.se.d = fsub fast float %mod.op.mc, {sigma}",
        f"  %mod.se.b = call float @dx.op.tertiary.f32(i32 46, float %mod.se.d, float %mod.se.w, float {sigma})",
        f"  %mod.op.s = select i1 %mod.cooff, float {sigma}, float %mod.se.b",
        # the cockpit keeps the sim's own (i); and only above the reported cloud base (l, FOG_FLOOR; -1e30 without
        # one), at every distance
        f"  %mod.nf.i0 = fadd fast float {t}, {f32(-NEAR_FOG_INNER_M)}",
        f"  %mod.nf.i1 = fmul fast float %mod.nf.i0, {f32(1.0 / NEAR_FOG_INNER_M)}",
        "  %mod.nf.wi = call float @dx.op.unary.f32(i32 7, float %mod.nf.i1)",
        "  %mod.nf.lq0 = fsub fast float 1.000000e+00, %mod.op.iw",
        f"  %mod.nf.fl0 = fsub fast float {h}, %mod.nfc.h",
        "  %mod.nf.fl1 = fmul fast float %mod.nf.fl0, %mod.nfc.fi",
        "  %mod.nf.fl = call float @dx.op.unary.f32(i32 7, float %mod.nf.fl1)",
        "  %mod.nf.lq = fmul fast float %mod.nf.lq0, %mod.nf.fl",
        "  %mod.nf.w = fmul fast float %mod.nf.wi, %mod.nf.lq",  # (the structure's light: liquid clouds)
        "  %mod.nf.il = fmul fast float %mod.nf.wi, %mod.nf.fl",
        # the density's part beyond the sim's own (apply_cloud_inside multiplies it by the structure)
        f"  %mod.nf.a = fsub fast float %mod.op.s, {sigma}",
        "  %mod.nf.v = fmul fast float %mod.nf.a, %mod.nf.il",
        f"  %mod.nf.xr = fmul fast float {ramp}, %mod.nf.v",
        "  %mod.nf.xe = select i1 %mod.cnoff, float 0.000000e+00, float %mod.nf.xr",
    ]
    base = ir.lines[i].replace(f"{prod} = ", "%mod.nf.pb = ", 1)  # (the sim's own: ramp sigma)
    ir.lines[i:i + 1] = lines + [base, f"  {prod} = fadd fast float %mod.nf.pb, %mod.nf.xe"]
    # the density's floor, read once at the entry (finish puts the prologue, with %mod.ah, before it): from
    # the debug buffer while it's bound (DebugCapture bit 6) and the add-on has written one (FOG_FLOOR), with its fade
    rr = "%dx.types.ResRet.f32"
    entry = next(k for k, l in enumerate(ir.lines) if l.startswith("define void @"))
    ir.lines[entry + 1:entry + 1] = [
        "  %mod.nfc.r = call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)",
        "  %mod.nfc.f = extractvalue %dx.types.CBufRet.f32 %mod.nfc.r, 0",
        "  %mod.nfc.flags = bitcast float %mod.nfc.f to i32",
        "  %mod.nfc.b = and i32 %mod.nfc.flags, 64",
        "  %mod.nfc.bound = icmp ne i32 %mod.nfc.b, 0",
        f"  %mod.nfc.at = select i1 %mod.nfc.bound, i32 {FOG_FLOOR}, i32 0",
        "  %mod.nfc.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        "  %mod.nfc.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.nfc.uh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
        f"  %mod.nfc.v = call {rr} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.nfc.u, i32 %mod.nfc.at, "
        "i32 undef, i8 15, i32 4)",
        f"  %mod.nfc.h0 = extractvalue {rr} %mod.nfc.v, 0",
        f"  %mod.nfc.m0 = extractvalue {rr} %mod.nfc.v, 1",
        f"  %mod.nfc.fd0 = extractvalue {rr} %mod.nfc.v, 2",
        f"  %mod.nfc.gx0 = extractvalue {rr} %mod.nfc.v, 3",
        "  %mod.nfc.m = bitcast float %mod.nfc.m0 to i32",
        f"  %mod.nfc.ok0 = icmp eq i32 %mod.nfc.m, {FOG_FLOOR_MAGIC}",
        "  %mod.nfc.ok = and i1 %mod.nfc.ok0, %mod.nfc.bound",
        # (the buffer bound but no floor yet, the ground under the aircraft not known: the sim's clouds, FOG_FLOOR_NONE_M;
        # no buffer: no floor)
        f"  %mod.nfc.no = select i1 %mod.nfc.bound, float {f32(FOG_FLOOR_NONE_M)}, float {f32(-1e30)}",
        "  %mod.nfc.hm = select i1 %mod.nfc.ok, float %mod.nfc.h0, float %mod.nfc.no",
        # its fade (m; NEAR_FOG_FLOOR_FADE_M where the add-on gives none) and the ground's floor
        "  %mod.nfc.fdp = fcmp fast ogt float %mod.nfc.fd0, 0.000000e+00",
        "  %mod.nfc.fdo = and i1 %mod.nfc.ok, %mod.nfc.fdp",
        f"  %mod.nfc.fdm = select i1 %mod.nfc.fdo, float %mod.nfc.fd0, float {f32(NEAR_FOG_FLOOR_FADE_M)}",
        f"  %mod.nfc.gx = select i1 %mod.nfc.ok, float %mod.nfc.gx0, float {f32(-1e30)}",
        # ... unless the generator's layer family wrote its own lately (LAYER_FLOOR: presets, injected weather)
        f"  %mod.nfc.lat = select i1 %mod.nfc.bound, i32 {LAYER_FLOOR}, i32 0",
        f"  %mod.nfc.lv = call {rr} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.nfc.u, i32 %mod.nfc.lat, "
        "i32 undef, i8 7, i32 4)",
        f"  %mod.nfc.lh = extractvalue {rr} %mod.nfc.lv, 0",
        f"  %mod.nfc.lm0 = extractvalue {rr} %mod.nfc.lv, 1",
        f"  %mod.nfc.lf0 = extractvalue {rr} %mod.nfc.lv, 2",
        "  %mod.nfc.lm = bitcast float %mod.nfc.lm0 to i32",
        "  %mod.nfc.lf = bitcast float %mod.nfc.lf0 to i32",
        "  %mod.nfc.now = lshr i32 %mod.nfc.flags, 16",
        "  %mod.nfc.age0 = sub i32 %mod.nfc.now, %mod.nfc.lf",
        "  %mod.nfc.age = and i32 %mod.nfc.age0, 65535",
        f"  %mod.nfc.fresh = icmp ule i32 %mod.nfc.age, {LAYER_FLOOR_FRESH_FRAMES}",
        f"  %mod.nfc.lok0 = icmp eq i32 %mod.nfc.lm, {LAYER_FLOOR_MAGIC}",
        "  %mod.nfc.lok1 = and i1 %mod.nfc.lok0, %mod.nfc.fresh",
        "  %mod.nfc.lok = and i1 %mod.nfc.lok1, %mod.nfc.bound",
        # (the layers' floor no lower than the ground's: a layer from the ground, Active Sky's mist, issue 73)
        "  %mod.nfc.lx = call float @dx.op.binary.f32(i32 35, float %mod.nfc.lh, float %mod.nfc.gx)",
        f"  %mod.nfc.fd = select i1 %mod.nfc.lok, float {f32(NEAR_FOG_FLOOR_FADE_M)}, float %mod.nfc.fdm",
        "  %mod.nfc.fi = fdiv fast float 1.000000e+00, %mod.nfc.fd",
        "  %mod.nfc.h = select i1 %mod.nfc.lok, float %mod.nfc.lx, float %mod.nfc.hm",
    ]
    return (f"cloud optical thickness: {prod} = ramp * {sigma}, altitude {h}; the cockpit at distance {t}, "
            f"floor at {FOG_FLOOR:#x}")


def apply_near_steps(ir: Ir, site: dict, prod: str) -> str:
    """ch_volumetric_clouds_render, with the clouds' density on (not off, %mod.cnoff): the view march's step min(10 m + 0.006 t, ...) is at most (NEAR_STEP_TAU[0] + NEAR_STEP_TAU[1] t)
    / sigma_prev (but at least NEAR_STEP_MIN_M), sigma_prev the extinction of the step before (prod, carried through
    the march in a phi), at the first step a dense cloud's (%mod.cnk: NEAR_FIRST_DENSITY K); exactly stock otherwise. site: find_cloud_step's (the stock names)."""
    t, dt = site["t"], site["dt"]
    sel = re.match(rf"\s+{re.escape(dt)} = select i1 (\S+), float (\S+), float (\S+)$", ir.lines[ir.defs[dt]])
    need(sel, f"{dt}: the step isn't a select")
    mins = [o for o in sel.groups()[1:] if o in ir.defs
            and re.match(rf"\s+{re.escape(o)} = call float @dx\.op\.binary\.f32\(i32 36, ", ir.lines[ir.defs[o]])]
    need(len(mins) == 1, f"{dt}: {len(mins)} min() operands (the step before the march's end)")
    m = mins[0]
    # the loop: t's phi gives the preheader and the latch
    ph = re.match(rf"\s+{re.escape(t)} = phi float \[ \S+, (\S+) \], \[ \S+, (\S+) \]$", ir.lines[ir.defs[t]])
    need(ph, f"{t}: not a two-way phi")
    pre, latch = ph.groups()
    need(prod in ir.defs, f"{prod}: no extinction")
    latch_end = block_label_at(ir, latch)
    while not re.match(r"\s+(br|ret|switch) ", ir.lines[latch_end]):
        latch_end += 1
    need(ir.defs[prod] in dominating_lines(ir, latch_end), f"{prod}: doesn't reach the march's latch {latch}")
    # the extinction carried: a phi beside t's
    ir.lines[ir.defs[t]:ir.defs[t] + 1] = [
        ir.lines[ir.defs[t]],
        f"  %mod.ns.sp = phi float [ %mod.ns.i, {pre} ], [ {prod}, {latch} ]",
    ]
    ir.reindex()
    i = ir.defs[m]
    a, b = NEAR_STEP_TAU
    ir.lines[i:i + 1] = [
        ir.lines[i].replace(f"{m} = ", "%mod.ns.m0 = ", 1),
        f"  %mod.ns.a = call float @dx.op.tertiary.f32(i32 46, float {t}, float {f32(b)}, float {f32(a)})",
        f"  %mod.ns.s = call float @dx.op.binary.f32(i32 35, float %mod.ns.sp, float {f32(1e-6)})",
        "  %mod.ns.l0 = fdiv fast float %mod.ns.a, %mod.ns.s",
        f"  %mod.ns.l = call float @dx.op.binary.f32(i32 35, float %mod.ns.l0, float {f32(NEAR_STEP_MIN_M)})",
        "  %mod.ns.m1 = call float @dx.op.binary.f32(i32 36, float %mod.ns.m0, float %mod.ns.l)",
        f"  {m} = select i1 %mod.cnoff, float %mod.ns.m0, float %mod.ns.m1",
    ]
    # ... the first step's: a dense cloud's extinction (read once at the entry, after the prologue)
    after = next(k for k, l in enumerate(ir.lines) if l.startswith("  %mod.nfc.h = select "))  # (the density's entry lines)
    ir.lines[after + 1:after + 1] = [
        "  %mod.ns.i = select i1 %mod.cnoff, float 0.000000e+00, float %mod.cnk",
    ]
    ir.reindex()
    return f"near steps at most {a:g} + {b:g} t optical depth (the step before's extinction {prod})"


def dominating_lines(ir: Ir, at: int) -> set:
    """The line numbers whose values are available at line `at` of the
    function: those of the blocks that dominate at's block, and the lines
    before `at` in its own."""
    start = next(i for i, l in enumerate(ir.lines) if l.startswith("define ")) + 1
    end = next(i for i in range(start, len(ir.lines)) if ir.lines[i].startswith("}"))
    blocks, label = [], "%0"  # (label, first line, last line); the entry block is %0
    first = start
    numbered, named = re.compile(r"; <label>:(\d+)"), re.compile(r"([\w.]+):\s*$")
    for i in range(start, end):
        m = numbered.match(ir.lines[i]) or named.match(ir.lines[i])
        if m:
            if i > first:
                blocks.append((label, first, i - 1))
            label, first = f"%{m[1]}", i
    blocks.append((label, first, end - 1))
    succ, branch, label_of = {}, re.compile(r"\s+(br|switch) "), re.compile(r"label (%[\w.]+)")
    for name, a, b in blocks:
        succ[name] = set()
        for i in range(a, b + 1):
            if branch.match(ir.lines[i]):
                succ[name] |= set(label_of.findall(ir.lines[i]))
    preds = {name: {p for p, s in succ.items() if name in s} for name, _, _ in blocks}
    names = [name for name, _, _ in blocks]
    dom = {n: set(names) for n in names}
    dom[names[0]] = {names[0]}
    changed = True
    while changed:
        changed = False
        for n in names[1:]:
            new = {n} | (set.intersection(*(dom[p] for p in preds[n])) if preds[n] else set())
            if new != dom[n]:
                dom[n], changed = new, True
    home = next(name for name, a, b in blocks if a <= at <= b)
    return {i for name, a, b in blocks if name in dom[home] for i in range(a, b + 1) if name != home or i < at}


def chain_at(ir: Ir, value: str, at: int, prefix: str, lines: list, memo: dict) -> str:
    """value, usable at line `at`: its instructions that aren't available there
    (dominating_lines) re-emitted into `lines` (clone_chain), the rest reused."""
    ok = dominating_lines(ir, at)
    subst, seen, todo = {}, set(), [value]
    while todo:
        v = todo.pop()
        if v in seen or not re.fullmatch(r"%\d+", v) or v not in ir.defs:
            continue
        seen.add(v)
        if ir.defs[v] in ok:
            subst[v] = v
            continue
        todo += re.findall(r"%\d+\b", re.sub(r"\s+;.*$", "", ir.lines[ir.defs[v]].split(" = ", 1)[1]))
    return clone_chain(ir, value, subst, prefix, lines, memo)


def reaches(ir: Ir, value: str, target: str) -> bool:
    """True if target is among value's operands, followed back without crossing phis."""
    seen, todo = set(), [value]
    while todo:
        v = todo.pop()
        if v == target:
            return True
        if v in seen or not re.fullmatch(r"%\d+", v) or v not in ir.defs:
            continue
        seen.add(v)
        rhs = re.sub(r"\s+;.*$", "", ir.lines[ir.defs[v]].split(" = ", 1)[1])
        if not rhs.startswith("phi "):
            todo += re.findall(r"%\d+\b", rhs)
    return False


def find_inside_site(ir: Ir) -> dict:
    """What apply_cloud_inside needs, from the stock IR: the view march's noise
    frame w = position - Global[51] (find_noise_lookups' first group, whose
    axes follow the view direction's, as the sun direction's), its 8 km
    lookup's texture, sampler and lod, the sun direction (Light c0), and each
    step's in-scattered radiance A per channel, where the march integrates
    X = A * ext into (X - X T) / ext with T = exp(-ext dt)."""
    groups = find_noise_lookups(ir)
    need(groups, "no erosion-noise lookups (position - Global[51]) * scale")
    g = groups[0]
    ms = find_cloud_ms(ir)
    ops = ir.dot3[ms["cos"]]
    def light_comp(v):
        if v in ir.extracts and ir.extracts[v][0] in ir.loads:
            handle, reg = ir.loads[ir.extracts[v][0]]
            if ir.cbs.get(handle, ("", 0))[1] == 176 and reg == 0:
                return ir.extracts[v][1]
        return None
    if [light_comp(v) for v in ops[3:]] == [0, 1, 2]:
        dirs, light = list(ops[:3]), list(ops[3:])
    else:
        need([light_comp(v) for v in ops[:3]] == [0, 1, 2], "no sun direction (Light c0) in the sun-view cos")
        dirs, light = list(ops[3:]), list(ops[:3])
    for k in range(3):
        need(reaches(ir, g["w"][k], dirs[k]), f"{g['w'][k]}: the noise frame's axis {k} isn't the view's")
    lookup = None
    for line in ir.lines:
        m = re.match(rf"\s+{V} = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle "
                     rf"({V}), %dx\.types\.Handle ({V}), float ({V}), float ({V}), float ({V}), float undef, i32 0, "
                     rf"i32 0, i32 0, float ({V})\)", line)
        if m and (m[3], m[4], m[5], NOISE_8KM) in g["coords"]:
            lookup = {"tex": m[1], "smp": m[2], "lod": m[6]}
    need(lookup, "no 8 km erosion lookup in the view march")
    # the step's transmittance T = exp2(dt * -log2(e) * ext), ext from the view extinction
    prod = find_view_extinction(ir)["prod"]
    found = []
    for name, (op, arg) in ir.unary.items():
        if op != OP_EXP or arg not in ir.binops or ir.binops[arg][0] != "fmul":
            continue
        a, b = ir.binops[arg][1:]
        for scaled, ext in ((a, b), (b, a)):
            if scaled in ir.binops and NEG_LOG2E in ir.binops[scaled][1:] and reaches(ir, ext, prod):
                found.append((name, ext))
    need(len(found) == 1, f"{len(found)} view-march step transmittances")
    T, ext = found[0]
    radiance = []
    for y, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or T not in (a, b):
            continue
        x = b if a == T else a
        xb = ir.binops.get(x)
        if not xb or xb[0] != "fmul" or ext not in xb[1:]:
            continue
        subs = [z for z, (k2, p, q) in ir.binops.items() if k2 == "fsub" and p == x and q == y]
        if not subs or not any(k3 == "fdiv" and p == subs[0] and q == ext for k3, p, q in ir.binops.values()):
            continue
        radiance.append((x, xb[2] if xb[1] == ext else xb[1]))
    need(len(radiance) in (1, 3), f"{len(radiance)} channels of step radiance")
    return {"w": g["w"], "light": light, **lookup, "ext": ext, "radiance": sorted(radiance, key=lambda r: ir.defs[r[0]])}


def apply_cloud_inside(ir: Ir, site: dict) -> str:
    """ch_volumetric_clouds_render: structure inside clouds (C34, with the
    clouds' density near the camera), exactly as without it while C34 <= 0.

    The sim's clouds are almost uniform inside, so a cloud flown through is a
    featureless veil. Within NEAR_FOG_OUT_M of the camera (in a guarded block,
    so farther samples cost nothing; faded out from INSIDE_FADE_M, so nothing
    jumps where it stops), the view march's erosion noise is looked up at the
    INSIDE_PERIODS_M, Earth-fixed through the noise frame:
      - density: the clouds' density beyond the sim's own times
        m = clamp(1 + C34 * INSIDE_DENSITY_GAIN * (n1 - n2), INSIDE_DENSITY_MIN,
                  INSIDE_DENSITY_MAX),
        patches and gaps that pass by as you fly;
      - light: each step's radiance times 1 + w (f - 1), w the liquid share (above the cloud base, out of the
        cockpit) and
        f = clamp(1 + C34 * INSIDE_LIGHT_GAIN * (n1 - n1'), INSIDE_LIGHT_RANGE),
        n1' the first octave INSIDE_SUN_M toward the sun: denser toward the
        sun is shaded, thinner brighter, which is what makes the patches show."""
    at = next((i for i, l in enumerate(ir.lines) if l.startswith("  %mod.nf.v = ")), None)
    need(at is not None, "no clouds' density (apply_cloud_optical) to structure")
    t = re.match(r"  %mod\.nf\.i0 = fadd fast float (\S+), ", next(l for l in ir.lines if l.startswith("  %mod.nf.i0 = ")))[1]
    pre = Emitter("in.c.")
    tt = chain_at(ir, t, at, "in.t", pre.lines, {})
    near = pre.cmp("olt", tt, NEAR_FOG_OUT_M)
    cond = pre.new(f"and i1 {near}, {pre.new('xor i1 %mod.cisoff, true')}")
    body = Emitter("in.b.")
    # the noise frame and the 8 km lookup's lod, where the stock march computes
    # them only in clouds: their missing steps again inside the guarded block
    memo = {}
    w = [chain_at(ir, site["w"][k], at, "in.w", body.lines, memo) for k in range(3)]
    lod = chain_at(ir, site["lod"], at, "in.w", body.lines, memo)
    light = [chain_at(ir, site["light"][k], at, "in.w", body.lines, memo) for k in range(3)]
    tex, smp = (chain_at(ir, site[h], at, "in.w", body.lines, memo) for h in ("tex", "smp"))

    def noise(coords, lod):
        s = body.new(f"call %dx.types.ResRet.f32 @dx.op.sampleLevel.f32(i32 62, %dx.types.Handle {tex}, "
                     f"%dx.types.Handle {smp}, float {coords[0]}, float {coords[1]}, float {coords[2]}, "
                     f"float undef, i32 0, i32 0, i32 0, float {lod})")
        return body.new(f"extractvalue %dx.types.ResRet.f32 {s}, 0")
    p1, p2 = INSIDE_PERIODS_M
    c1 = [body.mul(w[k], 1.0 / p1) for k in range(3)]
    c2 = [body.mul(w[k], 1.0 / p2) for k in range(3)]
    cs = [body.mad(light[k], INSIDE_SUN_M / p1, c1[k]) for k in range(3)]
    lod1 = body.add(lod, math.log2(8000.0 / p1))
    lod2 = body.add(lod, math.log2(8000.0 / p2))
    n1, n2, ns = noise(c1, lod1), noise(c2, lod2), noise(cs, lod1)
    m = body.min(body.max(body.mad(body.sub(n1, n2), "%mod.cikd", 1.0), INSIDE_DENSITY_MIN), INSIDE_DENSITY_MAX)
    f = body.min(body.max(body.mad(body.sub(n1, ns), "%mod.cikl", 1.0), INSIDE_LIGHT_RANGE[0]), INSIDE_LIGHT_RANGE[1])
    # (faded out toward NEAR_FOG_OUT_M)
    xf = body.sat(body.mad(tt, 1.0 / (NEAR_FOG_OUT_M - INSIDE_FADE_M), -INSIDE_FADE_M / (NEAR_FOG_OUT_M - INSIDE_FADE_M)))
    keep = body.sub(1.0, body.mul(body.mul(xf, xf), body.mad(xf, -2.0, 3.0)))
    m = body.mad(body.sub(m, 1.0), keep, 1.0)
    f = body.mad(body.sub(f, 1.0), keep, 1.0)
    lines, names, edits = guard_block(ir, at, cond, body.lines, {"m": (m, "1.000000e+00"), "f": (f, "1.000000e+00")},
                                      "in")
    # the light factor 1 + w (f - 1) after the block's join (f's phi), with the
    # liquid weight w from before it (the density times m: there too)
    k = next(i for i, l in enumerate(ir.lines) if l == "  %mod.nf.w = fmul fast float %mod.nf.wi, %mod.nf.lq")
    need(k < at, "the liquid weight comes after the clouds' density")
    for c, (x, a) in enumerate(site["radiance"]):
        j = ir.defs[x]
        need(j > at, f"{x}: the step radiance comes before the clouds' density")
        new = re.sub(rf"{re.escape(a)}(?![\w.])", f"%mod.in.a{c}", ir.lines[j].split(" = ", 1)[1], count=1)
        edits.append((j, [f"  %mod.in.a{c} = fmul fast float {a}, %mod.in.fe", f"  {x} = {new}"]))
    edits.append((at, [*pre.lines, *lines, ir.lines[at].replace("%mod.nf.v = ", "%mod.nf.v0 = ", 1),
                       f"  %mod.nf.v = fmul fast float %mod.nf.v0, {names['m']}",
                       f"  %mod.in.f1 = fadd fast float {names['f']}, -1.000000e+00",
                       "  %mod.in.fe = call float @dx.op.tertiary.f32(i32 46, float %mod.in.f1, float %mod.nf.w, "
                       "float 1.000000e+00)"]))
    need(len({j for j, _ in edits}) == len(edits), "two edits of one line")
    for j, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[j:j + 1] = new_lines
    return (f"inside clouds: noise frame {', '.join(site['w'])}, lod {site['lod']}, {len(site['radiance'])} radiance "
            f"channel(s) ({', '.join(x for x, _ in site['radiance'])})")


# The fog around the camera for see-through surfaces (patch_forward_fog): the
# cloud renderer records, every frame, the extinction and the radiance of the
# first march step (sample within FOG_RECORD_T_M) at FOG_POINTS on the screen,
# in the debug buffer at FOG_REGION: per point float4(extinction 1/m, radiance
# rgb as the renderer stores its colour: times Global[86].x), then uint
# (frame & 0xFFFF) | 0x10000 (DebugCapture >> 16 is the frame), then the
# sample's distance (m), 32 bytes per point. Written only with DebugCapture
# bit 4 (the debug buffer bound). After them, at FOG_SCALE, the merge's
# factor from the clouds' colour to the scene's (patch_fog_scale): float,
# then the same stamp. At FOG_GRID, the merge's fog colour on a coarse grid
# over the screen (patch_fog_scale): per cell float4(colour in the scene's
# units, the clouds' alpha), the cell's centre pixel, rows of FOG_GRID_N[0].
FOG_REGION = 0x3E3000
FOG_POINTS = ((0.3, 0.3), (0.7, 0.3), (0.3, 0.7), (0.7, 0.7))
FOG_POINT_BYTES = 32
FOG_SCALE = FOG_REGION + len(FOG_POINTS) * FOG_POINT_BYTES
FOG_GRID = FOG_REGION + 0x100
FOG_GRID_N = (32, 18)
# A cell's colour counts from this alpha of the clouds over it (less cloud: its
# colour/alpha is noise), fully from FOG_GRID_ALPHA[1].
FOG_GRID_ALPHA = (0.05, 0.3)
FOG_COLOUR_MAX = 1e6       # the grid's colours are kept within 0 .. this (a NaN or infinity becomes finite)
FOG_RAY_MAX = 3.0          # a ray's length per unit view depth, at most (the screen's corners: ~1.5 at 90 deg)
FOG_POINT_PIXELS = 2.0     # a thread records a point within this many pixels (interleaved variants step 4)
FOG_RECORD_T_M = 25.0      # the first step's sample (the second ends at 40 m or more)
FOG_FRESH_FRAMES = 12     # (presents, not synchronised with the record: this frame's or the last; frame generation
#                           presents 2 to 4 frames a rendered one: 3 on the user's RTX 5080, 5 Dec, where 4 flickered)
FOG_COCKPIT_M = 3.0       # a point whose first sample is nearer sees the cockpit (left out of the extinction)
# The forward shader's blending and target, from the add-on (ModParams.DebugCapture
# bits 10-12, forward_fog_mode): what fogging its output means. Refraction:
# the refraction buffer (offsets, blur, coverage), which the fog fades.
FOG_MODE_SHIFT = 10
FOG_DUAL, FOG_ALPHA, FOG_PREMULTIPLIED, FOG_ADDITIVE, FOG_REFRACTION = 1, 2, 3, 4, 5
# Developers (C35 > 0, the add-on sets this bit): what the forward fog covers
# drawn magenta (the distance along the ray) or cyan (the view depth or the
# light's distance alone).
FOG_TINT_BIT = 1 << 13


def find_screen_uv(ir: Ir) -> list:
    """The cloud renderer's screen position per axis: uv = (pixel + 0.5) *
    scale, pixel from the thread id (full resolution, or interleaved 4 x 4 with
    a per-frame offset). Returns [(uv, scale)] for x and y."""
    out = []
    for c in (0, 1):
        tid = re.search(rf"^\s+(%\d+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 {c}\)", "\n".join(ir.lines), re.M)
        need(tid, f"no thread id {c}")
        found = []
        for i, line in enumerate(ir.lines):
            m = re.match(r"\s+(%\d+) = uitofp i32 (%\d+) to float", line)
            if not m or not (m[2] == tid[1] or reaches_int(ir, m[2], tid[1])):
                continue
            for h, (k, a, b) in ir.binops.items():
                if k == "fadd" and m[1] in (a, b) and "5.000000e-01" in (a, b):
                    for uv, (k2, p, q) in ir.binops.items():
                        if k2 == "fmul" and h in (p, q):
                            s = q if p == h else p
                            if s in ir.extracts:
                                found.append((ir.defs[uv], uv, s))
        need(found, f"no screen position for axis {c}")
        _, uv, s = min(found)
        out.append((uv, s))
    return out


def reaches_int(ir: Ir, value: str, target: str, depth: int = 4) -> bool:
    """True if the integer value is target shifted and offset (shl/add/or, a few steps)."""
    if value == target:
        return True
    if depth == 0 or value not in ir.defs:
        return False
    m = re.match(r"\s+%\d+ = (?:shl|add|or|mul) i32 (\S+), (\S+)", ir.lines[ir.defs[value]])
    return bool(m) and any(reaches_int(ir, o, target, depth - 1) for o in (m[1], m[2]) if o.startswith("%"))


def apply_cloud_fog_record(ir: Ir, site: dict) -> str:
    """ch_volumetric_clouds_render: the fog around the camera for see-through
    surfaces (FOG_REGION), after apply_cloud_inside: at FOG_POINTS, the first
    march step's extinction (site["ext"], with the in-cloud fog) and radiance
    (with the structure's light) as the renderer stores its colour, times
    Global[86].x (the merge's factor, FOG_SCALE, takes it on to the scene's
    units; this pass's User[0] is its resolution). A thread that doesn't
    light its first step (no cloud) writes nothing; its point goes stale and
    reads as clear."""
    xs = [l for l in ir.lines if re.match(r"  %mod\.in\.a\d = fmul fast float ", l)]
    need(xs, "no structured step radiance (apply_cloud_inside) to record")
    last = max(i for i, l in enumerate(ir.lines) for x, _ in site["radiance"] if l.startswith(f"  {x} = "))
    at = last + 1
    t = re.match(r"  %mod\.nf\.i0 = fadd fast float (\S+), ", next(l for l in ir.lines if l.startswith("  %mod.nf.i0 = ")))[1]
    uv = find_screen_uv(ir)
    # (the first annotation, at the entry: it dominates the lighting block)
    glob = sorted((h for h, (_, size) in ir.cbs.items() if size == 4800), key=lambda h: ir.defs[h])
    need(glob, "no Global cbuffer")

    def record(at: int, tag: str, store) -> None:
        """At line `at`, a guarded block where a thread at one of FOG_POINTS
        has its first step: store(body, uav, point address, stamp)."""
        pre = Emitter(f"{tag}.c.")
        flags = pre.new(f"bitcast float {pre.ext(pre.load('%mod.ah', 0), 0)} to i32")
        bound = pre.new(f"icmp ne i32 {pre.new(f'and i32 {flags}, 16')}, 0")
        first = pre.cmp("ole", t, FOG_RECORD_T_M)
        slot = None
        hit = None
        for n, (px, py) in enumerate(FOG_POINTS):
            near = [pre.cmp("olt", pre.unary(6, pre.sub(u, p)), pre.mul(s, FOG_POINT_PIXELS))
                    for (u, s), p in zip(uv, (px, py))]
            here = pre.new(f"and i1 {near[0]}, {near[1]}")
            slot = pre.new(f"select i1 {here}, i32 {n}, i32 {slot if slot else 0}")
            hit = here if hit is None else pre.new(f"or i1 {hit}, {here}")
        cond = pre.new(f"and i1 {pre.new(f'and i1 {bound}, {first}')}, {hit}")
        body = Emitter(f"{tag}.b.")
        uh = body.new(f"call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                      f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
        u = body.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {uh}, "
                     "%dx.types.ResourceProperties { i32 4107, i32 0 })")
        addr = body.new(f"add i32 {body.new(f'mul i32 {slot}, {FOG_POINT_BYTES}')}, {FOG_REGION}")
        frame = body.new(f"and i32 {body.new(f'lshr i32 {flags}, 16')}, 65535")
        stamp = body.new(f"bitcast i32 {body.new(f'or i32 {frame}, 65536')} to float")
        store(body, u, addr, stamp)
        lines, _, edits = guard_block(ir, at, cond, body.lines, {}, tag)
        edits.append((at, [*pre.lines, *lines, ir.lines[at]]))
        for j, new_lines in sorted(edits, key=lambda e: -e[0]):
            ir.lines[j:j + 1] = new_lines
        ir.reindex()

    def lit(body, u, addr, stamp):
        k = body.ext(body.load(glob[0], 86), 0)  # (as the march's colour, after its loop)
        rad = [f"%mod.in.a{c}" for c in range(len(site["radiance"]))]
        rgb = [body.mul(rad[c if len(rad) == 3 else 0], k) for c in range(3)]
        body.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle {u}, i32 {addr}, "
                          f"i32 undef, float {site['ext']}, float {rgb[0]}, float {rgb[1]}, float {rgb[2]}, i8 15, i32 4)")
        addr16 = body.new(f"add i32 {addr}, 16")
        body.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle {u}, i32 {addr16}, "
                          f"i32 undef, float {stamp}, float {t}, float undef, float undef, i8 3, i32 4)")

    record(at, "fr", lit)
    return f"fog record: {len(FOG_POINTS)} points at {uv[0][0]}, {uv[1][0]}"



class SkipPatch(Exception):
    """A target variant the patch doesn't apply to (not a failure)."""


STORE = re.compile(rf"\s+call void @dx\.op\.storeOutput\.f32\(i32 5, i32 (\d+), i32 0, i8 (\d), float ({V}|\S+)\)")


def reads_cloud_frustum(ir: Ir) -> bool:
    """True if the shader looks up MSFS's cloud frustum volume
    (ch_volumetric_clouds_frustrum_pass1/2: a 3D sample whose slice
    coordinate is sqrt(d / 50 km) - 1/128). MSFS fades every element in the
    world by it; screen-space glare, flares and masks don't read it."""
    for line in ir.lines:
        m = re.search(r"@dx\.op\.sample(?:Level)?\.f32\(i32 6[02], %dx\.types\.Handle \S+, %dx\.types\.Handle \S+, "
                      r"float \S+, float \S+, float (%[\w.]+),", line)
        if m and m[1] in ir.binops and ir.binops[m[1]][0] == "fadd" and "-7.812500e-03" in ir.binops[m[1]][1:]:
            return True
    return False


def light_distance(ir: Ir) -> str:
    """A light shader's distance to its light: the length of one input's xyz
    (LightPos, relative to the camera), sqrt(x x + y y + z z)."""
    def terms(v):
        if v in ir.binops and ir.binops[v][0] == "fadd":
            return terms(ir.binops[v][1]) + terms(ir.binops[v][2])
        return [v]
    found = []
    for name, (op, arg) in ir.unary.items():
        if op != OP_SQRT:
            continue
        comps = []
        for t in terms(arg):
            b = ir.binops.get(t)
            x = b[1] if b and b[0] == "fmul" and b[1] == b[2] else None
            m = re.match(r"\s+\S+ = call float @dx\.op\.loadInput\.f32\(i32 4, i32 (\d+), i32 0, i8 (\d), i32 undef\)",
                         ir.lines[ir.defs[x]]) if x in ir.defs else None
            comps.append((m[1], m[2]) if m else None)
        if len(comps) == 3 and None not in comps and len({e for e, _ in comps}) == 1 \
                and sorted(c for _, c in comps) == ["0", "1", "2"]:
            found.append(name)
    if not found:  # (variants drawn before the clouds, whose fog covers them, or without a light position)
        raise SkipPatch("no light distance")
    need(len(found) == 1, f"{len(found)} light distances")
    return found[0]


def patch_forward_fog(text: str, world_only: bool = True, distance: str = "view",
                      aureole: bool = False) -> tuple[str, str]:
    """ph_base, ph_particle, ph_billboard_lights, ph_macro_lights (drawn after
    the clouds: glass, fan and propeller discs, light glows, particles, light
    points): the fog around the camera on their output, by the fragment's
    distance d: T = exp(-sigma clamp(d - NEAR_FOG_INNER_M, 0, NEAR_FOG_OUT_M)),
    sigma the cloud renderer's record (apply_cloud_fog_record) averaged over
    its fresh points (stale ones count as clear; those that see the cockpit,
    their sample within FOG_COCKPIT_M, are left out); where the screen place
    is known and the fog profile fresh around it (emit_profile_taus), instead
    T = exp(-(tau(min(d, NEAR_FOG_OUT_M)) - tau(NEAR_FOG_INNER_M))), tau the profile's optical depth
    along the fragment's own view (the cloud renderer's, as the airframe's
    around it). The fog colour L: the
    merge's grid (FOG_GRID, patch_fog_scale), bilinear at the fragment's place
    on the screen over the cells with cloud enough (FOG_GRID_ALPHA), so it is
    the colour of the fog around it; else the record's radiance, bilinear
    between its points (held beyond them; their average weighted by their
    extinction without the place), times the merge's factor (FOG_SCALE). MSFS
    draws these after the clouds, so the cloud renderer's fog never covers
    them, and its own cloud fade (the cloud frustum volume) knows nothing of
    our fog. By the target and blending (DebugCapture bits 10-12, set by the
    add-on's forward_fog_mode; exactly stock otherwise):
      - dual source (src0 + src1 dst): src0' = T src0 + L (1 - T) (1 - src1),
        so the scene behind, fogged already, isn't fogged twice;
      - alpha (src sa + dst (1 - sa)): rgb' = T rgb + L (1 - T);
      - premultiplied (src + dst (1 - sa)): rgb' = T rgb + L (1 - T) a;
      - additive (src + dst): rgb' = T rgb;
      - refraction (the refraction buffer: offsets, blur and coverage, not
        colour): all four times T, as MSFS fades them by its cloud.
    world_only: only variants that look up MSFS's cloud frustum volume
    (reads_cloud_frustum), the elements in the world; screen-space glare,
    flares and masks are skipped. distance: "view", the fragment's view depth
    SV_Position.w times its ray's length per unit depth, sqrt(1 + ((2u - 1) /
    P00)^2 + ((2v - 1) / P11)^2) (u, v its place on the screen, SV_Position.xy
    Global[105].zw; P00, P11 the projection's scale, Global[170].x and
    Global[171].y), the view depth alone in the variants without the Global
    cbuffer (the aerial perspective's distance, which most variants compute,
    measures from somewhere else in the cockpit: near glass was fogged as if
    far); "light", the light's own distance (light_distance: light points,
    whose quads are pulled toward the camera). All but the distance runs only
    beyond NEAR_FOG_INNER_M (guard_block), so near glass costs nothing. With
    FOG_TINT_BIT, fogged output is magenta (along the ray) or cyan (the depth
    or light distance alone) instead."""
    if "@dx.op.createHandleFromBinding(" not in text or "%dx.types.ResRet.f32 = type" not in text:
        raise SkipPatch("no resources (min/max passes, never fogged)")
    ir = Ir(text)
    if world_only and not reads_cloud_frustum(ir):
        raise SkipPatch("not in the world: no cloud fade (screen glare, flares, masks)")
    glob = {h for h, (_, size) in ir.cbs.items() if size == 4800}
    light_d = light_distance(ir) if distance == "light" else None
    # (aureole: the lights' aureoles in fog, LIGHT_AUREOLE's comment; the sprite's inputs it reads)
    au_in = ({name: input_usage(ir, name, mask) for name, mask in
              (("SV_Position", 3), ("LightPos", 15), ("Color", 7), ("FlareUV", 3), ("EnergyConservation", 1))}
             if aureole and light_d is not None else None)
    need(not aureole or (light_d is not None and glob), "aureole: a light shader with the Global cbuffer")
    position = position_w(ir) if light_d is None else None
    # the Global cbuffer: the fragment's place on the screen (the ray's length, the fog's colour)
    g = min(glob, key=lambda h: ir.defs[h]) if glob and light_d is None else None
    # the output sites: the stores before each return
    sites = []
    for i, line in enumerate(ir.lines):
        if line.strip() != "ret void":
            continue
        j, stores = i - 1, {}
        while j > 0 and not re.match(r"; <label>:|[\w.]+:\s*$", ir.lines[j]):
            if m := STORE.match(ir.lines[j]):
                stores.setdefault((int(m[1]), int(m[2])), (j, m[3]))
            j -= 1
        rgb = [stores.get((0, c)) for c in range(3)]
        if not all(rgb):  # (a constant colour too)
            continue
        # before the first colour store; every value the fog uses (the colour, the alpha, the
        # second output) must be defined by then
        first = min(j for j, _ in rgb)
        used = [v for key in ((0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1), (1, 2))
                if key in stores and (v := stores[key][1]).startswith("%")]
        if any(ir.defs.get(v, -1) >= first for v in used):
            continue
        dist_lines = []
        if light_d is not None:
            try:
                dist = chain_at(ir, light_d, first, f"ff{len(sites)}.l", dist_lines, {})
            except PatchError:
                continue
        else:
            dist = None
        sites.append((first, rgb, stores, dist, dist_lines))
    if not sites:
        raise SkipPatch("no colour output")
    edits = []
    for n, (first, rgb, stores, light_dist, dist_lines) in enumerate(sites):
        em = Emitter(f"ff{n}.")
        em.lines += dist_lines
        # the fragment's distance (and its place on the screen)
        dist, uv = f"%mod.ff{n}.d", None
        if light_dist is not None:
            em.lines.append(f"  {dist} = fadd fast float {light_dist}, 0.000000e+00")
        else:
            depth = f"%mod.ff{n}.w"
            em.lines.append(f"  {depth} = call float @dx.op.loadInput.f32(i32 4, i32 {position}, i32 0, i8 3, "
                            "i32 undef)")
            if g is not None:
                px, py = f"%mod.ff{n}.px", f"%mod.ff{n}.py"
                em.lines += [f"  {v} = call float @dx.op.loadInput.f32(i32 4, i32 {position}, i32 0, i8 {c}, "
                             "i32 undef)" for v, c in ((px, 0), (py, 1))]
                r105 = em.load(g, 105)
                uv = [em.mul(xy, em.ext(r105, 2 + k)) for k, xy in enumerate((px, py))]
                scale_xy = [em.ext(em.load(g, 170), 0), em.ext(em.load(g, 171), 1)]
                tan = [em.div(em.mad(uv[k], 2.0, -1.0), scale_xy[k]) for k in (0, 1)]
                # (at most FOG_RAY_MAX: a missing projection would make near glass far; a NaN reads as it)
                ray = em.min(em.sqrt(em.mad(tan[0], tan[0], em.mad(tan[1], tan[1], 1.0))), FOG_RAY_MAX)
                em.lines.append(f"  {dist} = fmul fast float {depth}, {ray}")
            else:
                em.lines.append(f"  {dist} = fadd fast float {depth}, 0.000000e+00")
        flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
        mode = em.new(f"and i32 {em.new(f'lshr i32 {flags}, {FOG_MODE_SHIFT}')}, 7")
        bound = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, 64')}, 0")
        on = em.new(f"and i1 {bound}, {em.new(f'icmp ne i32 {mode}, 0')}")
        # the rest only beyond NEAR_FOG_INNER_M (nearer, T = 1: exactly stock), so the cockpit's and
        # the cabin's glass, all of the screen through a window, skip it (guard_block)
        go = em.new(f"and i1 {on}, {em.cmp('ogt', dist, NEAR_FOG_INNER_M)}")
        before, em = em, Emitter(f"ff{n}.b.")
        frame = em.new(f"and i32 {em.new(f'lshr i32 {flags}, 16')}, 65535")
        uh = em.new(f"call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                    f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
        u = em.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {uh}, "
                   "%dx.types.ResourceProperties { i32 4107, i32 0 })")
        total, lsum, points = None, [None, None, None], []
        clear_total, cockpit = None, None  # (the extinction without the points that see the cockpit)
        for p in range(len(FOG_POINTS)):
            def load(off):
                return em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, "
                              f"i32 {FOG_REGION + p * FOG_POINT_BYTES + off}, i32 undef, i8 15, i32 4)")
            v, w = load(0), load(16)
            stamp = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {w}, 0')} to i32")
            written = em.new(f"icmp ne i32 {em.new(f'and i32 {stamp}, 65536')}, 0")
            written_at = em.new(f"and i32 {stamp}, 65535")
            age = em.new(f"and i32 {em.new(f'sub i32 {frame}, {written_at}')}, 65535")
            fresh = em.new(f"and i1 {written}, {em.new(f'icmp ule i32 {age}, {FOG_FRESH_FRAMES}')}")
            s = em.select(fresh, em.max(em.new(f"extractvalue %dx.types.ResRet.f32 {v}, 0"), 0.0), 0.0)
            total = s if total is None else em.add(total, s)
            t_p = em.new(f"extractvalue %dx.types.ResRet.f32 {w}, 1")
            seen = em.new(f"and i1 {fresh}, {em.cmp('olt', t_p, FOG_COCKPIT_M)}")
            k = em.select(seen, 1.0, 0.0)
            cockpit = k if cockpit is None else em.add(cockpit, k)
            s_out = em.select(seen, 0.0, s)
            clear_total = s_out if clear_total is None else em.add(clear_total, s_out)
            rgb_p = [em.new(f"extractvalue %dx.types.ResRet.f32 {v}, {c + 1}") for c in range(3)]
            for c in range(3):
                lc = em.mul(s, rgb_p[c])
                lsum[c] = lc if lsum[c] is None else em.add(lsum[c], lc)
            points.append((em.select(fresh, 1.0, 0.0), rgb_p))
        sigma = em.div(clear_total, em.max(em.sub(float(len(FOG_POINTS)), cockpit), 1.0))
        # the merge's factor to the scene's units (0 until it has run)
        sv = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, "
                    f"i32 {FOG_SCALE}, i32 undef, i8 3, i32 4)")
        scale_stamp = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {sv}, 1')} to i32")
        scale_ok = em.new(f"icmp ne i32 {em.new(f'and i32 {scale_stamp}, 65536')}, 0")
        scale = em.select(scale_ok, em.new(f"extractvalue %dx.types.ResRet.f32 {sv}, 0"), 0.0)
        inv = em.div(scale, em.max(total, 1e-12))
        light = [em.mul(lsum[c], inv) for c in range(3)]
        if uv is not None:
            # the record's radiance, bilinear between its points by the fragment's place, held beyond them
            lo = [min(q[k] for q in FOG_POINTS) for k in (0, 1)]
            hi = [max(q[k] for q in FOG_POINTS) for k in (0, 1)]
            st = [em.sat(em.mad(uv[k], 1.0 / (hi[k] - lo[k]), -lo[k] / (hi[k] - lo[k]))) for k in (0, 1)]
            weight, wsum = None, [None, None, None]
            for (qx, qy), (fresh_p, rgb_p) in zip(FOG_POINTS, points):
                wx = st[0] if qx == hi[0] else em.sub(1.0, st[0])
                wy = st[1] if qy == hi[1] else em.sub(1.0, st[1])
                w_p = em.mul(em.mul(wx, wy), fresh_p)
                weight = w_p if weight is None else em.add(weight, w_p)
                for c in range(3):
                    lc = em.mul(w_p, rgb_p[c])
                    wsum[c] = lc if wsum[c] is None else em.add(wsum[c], lc)
            near = em.cmp("ogt", weight, 1e-4)
            winv = em.div(scale, em.max(weight, 1e-4))
            light = [em.select(near, em.mul(wsum[c], winv), light[c]) for c in range(3)]
            # ... or, where the merge's grid has cloud enough around it, the fog's own colour
            nx, ny = FOG_GRID_N
            gxy = [em.mad(uv[0], float(nx), -0.5), em.mad(uv[1], float(ny), -0.5)]
            cell0 = [em.min(em.max(em.unary(27, gxy[k]), 0.0), float(size - 2)) for k, size in ((0, nx), (1, ny))]
            frac = [em.sat(em.sub(gxy[k], cell0[k])) for k in (0, 1)]
            ix, iy = (em.new(f"fptoui float {c0} to i32") for c0 in cell0)
            first_cell = em.new(f"add i32 {em.new(f'mul i32 {iy}, {nx}')}, {ix}")
            gweight, gsum = None, [None, None, None]
            span = FOG_GRID_ALPHA[1] - FOG_GRID_ALPHA[0]
            for dy in (0, 1):
                for dx in (0, 1):
                    index = em.new(f"add i32 {first_cell}, {dy * nx + dx}")
                    addr = em.new(f"add i32 {em.new(f'mul i32 {index}, 16')}, {FOG_GRID}")
                    cv = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, "
                                f"i32 {addr}, i32 undef, i8 15, i32 4)")
                    cloud = em.sat(em.new(f"extractvalue %dx.types.ResRet.f32 {cv}, 3"))
                    enough = em.sat(em.mad(cloud, 1.0 / span, -FOG_GRID_ALPHA[0] / span))
                    wx = frac[0] if dx else em.sub(1.0, frac[0])
                    wy = frac[1] if dy else em.sub(1.0, frac[1])
                    w_c = em.mul(em.mul(wx, wy), enough)
                    gweight = w_c if gweight is None else em.add(gweight, w_c)
                    for c in range(3):  # (finite and non-negative: a NaN becomes 0)
                        cell = em.min(em.max(em.new(f"extractvalue %dx.types.ResRet.f32 {cv}, {c}"), 0.0),
                                      FOG_COLOUR_MAX)
                        lc = em.mul(w_c, cell)
                        gsum[c] = lc if gsum[c] is None else em.add(gsum[c], lc)
            from_grid = em.new(f"and i1 {scale_ok}, {em.cmp('ogt', gweight, 1e-3)}")
            ginv = em.div(1.0, em.max(gweight, 1e-3))
            light = [em.select(from_grid, em.mul(gsum[c], ginv), light[c]) for c in range(3)]
        dd = em.min(em.max(em.add(dist, -NEAR_FOG_INNER_M), 0.0), NEAR_FOG_OUT_M)
        T = em.exp2(em.mul(em.mul(sigma, dd), -1.4426950408889634))
        if uv is not None:
            # ... or, where the fog profile is fresh around the fragment, the cloud renderer's own optical depth along
            # its view to its distance (25 Nov, the user: the spinning fan fogged later than the airframe around it,
            # and sometimes only partly: the record's four points see only the first step near the camera)
            ptaus, pfresh = emit_profile_taus(em, u, tuple(uv), dist, frame)
            # (from NEAR_FOG_INNER_M, as the record's: nearer the guard leaves it stock)
            ptau = em.sub(emit_profile_tau_at(em, ptaus, em.min(dist, NEAR_FOG_OUT_M)),
                          emit_profile_tau_at(em, ptaus, f32(NEAR_FOG_INNER_M)))
            T = em.select(pfresh, em.exp2(em.mul(ptau, -1.4426950408889634)), T)
        haze = em.sub(1.0, T)
        foggy = em.cmp("ogt", haze, 0.0)  # (no fog: exactly T src, whatever L)
        aur, inside = None, None
        if au_in is not None:
            def inp(name, c):
                return em.new(f"call float @dx.op.loadInput.f32(i32 4, i32 {au_in[name]}, i32 0, i8 {c}, i32 undef)")
            gh = min(glob, key=lambda h: ir.defs[h])
            lx, ly, lz, rq2 = (inp("LightPos", c) for c in range(4))
            r105 = em.load(gh, 105)
            iw, ih = em.ext(r105, 2), em.ext(r105, 3)
            p00, p11 = em.ext(em.load(gh, 170), 0), em.ext(em.load(gh, 171), 1)
            # the pixel's view ray (x right, y up, z ahead: the light's position is in the same frame)
            tx = em.div(em.mad(em.mul(inp("SV_Position", 0), iw), 2.0, -1.0), p00)
            ty = em.div(em.sub(1.0, em.mul(em.mul(inp("SV_Position", 1), ih), 2.0)), p11)
            # the angle to the light, squared (by the cross product: 1 - cos loses a tenth of a degree)
            cx, cy, cz = em.sub(em.mul(ty, lz), ly), em.sub(lx, em.mul(tx, lz)), em.sub(em.mul(tx, ly), em.mul(ty, lx))
            c2 = em.mad(cx, cx, em.mad(cy, cy, em.mul(cz, cz)))
            s2 = em.div(c2, em.max(em.mul(em.mad(tx, tx, em.mad(ty, ty, 1.0)), em.mul(dist, dist)), 1e-12))
            # the settings (with the add-on's 32 MB buffer, DebugCapture bit 7; else the fog record's start, unused)
            big = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, 128')}, 0")
            ar = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, i32 "
                        f"{em.new(f'select i1 {big}, i32 {LIGHT_AUREOLE}, i32 {FOG_REGION}')}, i32 undef, i8 15, i32 4)")
            k_, w0, f_ = (em.new(f"extractvalue %dx.types.ResRet.f32 {ar}, {c}") for c in (0, 1, 3))
            k_ = em.select(big, em.max(k_, 0.0), 0.0)
            # (named: tools/test_light_aureole.py seeds the fog's part and reads the result)
            # (the fog's extinction over the light's whole distance: the sprite's own fog stops at NEAR_FOG_OUT_M, where
            # the sim's takes over; an aureole of a light a kilometre off in fog would stay)
            em.lines.append(f"  %mod.au{n}.tau = fmul fast float {sigma}, {em.max(em.add(dist, -NEAR_FOG_INNER_M), 0.0)}")
            em.lines.append(f"  %mod.au{n}.t = fadd fast float {em.exp2(em.mul(f'%mod.au{n}.tau', -1.4426950408889634))}, 0.000000e+00")
            tau, t_au = f"%mod.au{n}.tau", f"%mod.au{n}.t"
            w2 = em.mul(em.mul(em.max(w0, 1e-4), em.max(w0, 1e-4)), em.add(tau, 1.0))
            q = em.add(em.div(s2, w2), 1.0)
            shape = em.div(1.0 / (2.0 * math.pi), em.mul(w2, em.mul(q, em.sqrt(q))))
            ratio = em.max(em.sub(em.exp2(em.mul(em.mul(tau, em.sub(1.0, em.sat(f_))), -1.4426950408889634)), t_au), 0.0)
            # the sprite's flux: its colour x pi / 4 x its core's angular radius squared (FlareUV 1: by its slope)
            uvx, uvy = inp("FlareUV", 0), inp("FlareUV", 1)
            a_uv = em.div(em.div(em.mul(iw, 2.0), p00), em.max(em.unary(6, em.unary(83, uvx)), 1e-6))
            flux = em.mul(em.mul(a_uv, a_uv), math.pi / 4.0)
            # inside the quad: square, of the radius LightPos.w's root, at that much before the light
            rq = em.sqrt(em.max(rq2, 0.0))
            zq = em.max(em.sub(lz, rq), 0.01)
            ilz = em.div(1.0, em.max(lz, 1e-3))
            ox, oy = em.mul(em.sub(tx, em.mul(lx, ilz)), zq), em.mul(em.sub(ty, em.mul(ly, ilz)), zq)
            rho = em.sqrt(em.mad(ox, ox, em.mul(oy, oy)))
            wv = em.sat(em.div(em.sub(rq, rho), em.max(em.mul(rq, AUREOLE_EDGE), 1e-4)))
            win = em.mul(em.mul(wv, wv), em.mad(wv, -2.0, 3.0))
            amount = em.mul(em.mul(em.mul(k_, flux), em.mul(ratio, shape)), win)
            g86 = em.ext(em.load(gh, 86), 0)
            base = em.mul(em.mul(inp("EnergyConservation", 0), g86), amount)
            aur = []
            for c in range(3):
                em.lines.append(f"  %mod.au{n}.c{c} = fmul fast float {inp('Color', c)}, {base}")
                aur.append(f"%mod.au{n}.c{c}")
            # (the sim's flare texture spans the stock quad: no copies of it on the widened one)
            tex = em.mul(em.max(em.unary(6, uvx), em.unary(6, uvy)),
                         em.mul(em.add(em.div(1.0, em.mad(dist, 0.04, 0.2)), 1.0), 0.01))
            em.lines.append(f"  %mod.au{n}.in = select i1 {em.cmp('ole', tex, 0.5)}, float 1.000000e+00, float 0.000000e+00")
            inside = f"%mod.au{n}.in"
        alpha = stores.get((0, 3), (0, "1.000000e+00"))[1]
        is_ = {k: em.new(f"icmp eq i32 {mode}, {k}") for k in (FOG_DUAL, FOG_ALPHA, FOG_PREMULTIPLIED, FOG_REFRACTION)}
        marked = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {FOG_TINT_BIT}')}, 0")
        mark = (1.0, 0.0, 1.0) if g is not None else (0.0, 1.0, 1.0)
        outs = []
        for c in range(3):
            src = rgb[c][1]
            tint = stores.get((1, c), (0, "0.000000e+00"))[1]
            fog = em.select(foggy, em.mul(light[c], haze), 0.0)
            kept = em.mul(T, src)  # (additive, and the refraction buffer)
            if inside is not None:
                kept = em.mul(kept, inside)
            dual = em.mad(fog, em.sub(1.0, tint), kept)
            plain = em.add(kept, fog)
            pre = em.mad(fog, alpha, kept)
            v = em.select(is_[FOG_DUAL], dual, em.select(is_[FOG_ALPHA], plain,
                                                          em.select(is_[FOG_PREMULTIPLIED], pre, kept)))
            if aur is not None:
                v = em.add(v, aur[c])
            outs.append(em.select(marked, mark[c], v))
        if (0, 3) in stores:  # the refraction buffer's coverage fades too
            outs.append(em.select(is_[FOG_REFRACTION], em.mul(T, alpha), alpha))
        lines, joined, phi_edits = guard_block(
            ir, first, go, em.lines, {f"o{c}": (out, stores[(0, c)][1]) for c, out in enumerate(outs)},
            f"ff{n}", entry=True)
        for c in range(len(outs)):  # (in place: the line numbers stay valid for the insertions below)
            j, val = stores[(0, c)]
            new = ir.lines[j].replace(f"float {val})", f"float {joined[f'o{c}']})", 1)
            need(new != ir.lines[j], f"line {j}: couldn't substitute the output")
            ir.lines[j] = new
        edits += [(first, before.lines + lines)] + [(i, new, 1) for i, new in phi_edits]
    for j, new_lines, *replaced in sorted(edits, key=lambda e: -e[0]):
        ir.lines[j:j + (replaced[0] if replaced else 0)] = new_lines
    how = ("the light's distance, with its aureole" if au_in is not None else
           "the light's distance" if light_d is not None else
           "view depth along the ray, colour by screen position" if g is not None else "view depth, one colour")
    return finish(ir, debug_uav=True), f"forward fog: {how}, {len(sites)} output site(s)"


def merge_colour(ir: Ir) -> tuple[list, str]:
    """ph_volumetric_clouds_merge's output: per channel its colour in the
    scene's units before the dither (the operand of RT0's final add that is
    multiplied by Global[86].x), and the clouds' alpha (RT0.a, or its
    saturated factor where it is that times User[0].z^2)."""
    glob = {h for h, (_, size) in ir.cbs.items() if size == 4800}
    stores = {(int(m[1]), int(m[2])): m[3] for line in ir.lines if (m := STORE.match(line))}
    def g86x(v):
        if v not in ir.extracts or ir.extracts[v][1] != 0:
            return False
        load = ir.extracts[v][0]
        return load in ir.loads and ir.loads[load][0] in glob and ir.loads[load][1] == 86
    rgb = []
    for c in range(3):
        v = stores.get((0, c))
        need(v in ir.binops and ir.binops[v][0] == "fadd", f"RT0.{c}: not the dither's add")
        picks = [x for x in ir.binops[v][1:] if x in ir.binops and ir.binops[x][0] == "fmul"
                 and any(g86x(y) for y in ir.binops[x][1:])]
        need(len(picks) == 1, f"RT0.{c}: {len(picks)} colours times Global[86].x")
        rgb.append(picks[0])
    a = stores.get((0, 3))
    need(a and a.startswith("%"), "no alpha")
    if a in ir.binops and ir.binops[a][0] == "fmul":
        sat = [x for x in ir.binops[a][1:] if x in ir.unary and ir.unary[x][0] == OP_SATURATE]
        if len(sat) == 1:
            a = sat[0]
    return rgb, a


def patch_fog_scale(text: str, lamps: bool = False) -> tuple[str, str]:
    """ph_volumetric_clouds_merge, for the forward pass's fog
    (patch_forward_fog); output unchanged (lamps: then the aircraft's lights in
    the fog, apply_lamp_merge, which changes it while their switch is on):
      - its factor from the clouds' colour to the scene's, Global[86].x
        Global[86].y User[0].z^2 (this pass's User; the larger variants, which
        also read User[0].x, take User[0].x User[0].z), to FOG_SCALE with the
        frame, from the pixel at (0, 0);
      - the fog's colour on a grid (FOG_GRID, FOG_GRID_N cells, each from the
        pixel at its centre): the merged clouds' colour over their alpha in the
        scene's units (merge_colour), and the alpha. That is the colour of the
        fog in front of whatever the pixel shows, so see-through elements
        drawn later can take on the fog around them."""
    ir = Ir(text)
    glob = sorted((h for h, (_, size) in ir.cbs.items() if size == 4800), key=lambda h: ir.defs[h])
    user = sorted((h for h, (_, size) in ir.cbs.items() if size == 10528), key=lambda h: ir.defs[h])
    need(glob and user, f"{len(glob)} Global and {len(user)} User cbuffers")
    reg0 = {n for n, (h, reg) in ir.loads.items() if h in user and reg == 0}
    comps = {c for _, (load, c) in ir.extracts.items() if load in reg0}
    need(2 in comps and comps <= {0, 1, 2}, f"User[0] components {sorted(comps)}")
    position = position_w(ir, w=False)
    colour, alpha = merge_colour(ir)

    def ret_line():
        rets = [i for i, line in enumerate(ir.lines) if line.strip() == "ret void"]
        need(len(rets) == 1, f"{len(rets)} returns")
        return rets[0]

    def guarded(tag, condition, body_lines):
        at = ret_line()
        lines, _, edits = guard_block(ir, at, condition, body_lines, {}, tag)
        edits.append((at, [*pre.lines, *lines, ir.lines[at]]))
        for j, new_lines in sorted(edits, key=lambda e: -e[0]):
            ir.lines[j:j + 1] = new_lines
        ir.reindex()

    def uav(em):
        uh = em.new(f"call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                    f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
        return em.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {uh}, "
                      "%dx.types.ResourceProperties { i32 4107, i32 0 })")

    # the grid: each cell from the pixel at its centre
    pre = Emitter("fg.c.")
    flags = pre.new(f"bitcast float {pre.ext(pre.load('%mod.ah', 0), 0)} to i32")
    bound = pre.new(f"icmp ne i32 {pre.new(f'and i32 {flags}, 64')}, 0")
    xy = [pre.new(f"call float @dx.op.loadInput.f32(i32 4, i32 {position}, i32 0, i8 {c}, i32 undef)") for c in (0, 1)]
    r105 = pre.load(glob[0], 105)
    cells, hits = [], []
    for k, n in enumerate(FOG_GRID_N):
        cell = pre.min(pre.unary(27, pre.mul(pre.mul(xy[k], float(n)), pre.ext(r105, 2 + k))), float(n - 1))
        centre = pre.add(pre.unary(27, pre.mul(pre.add(cell, 0.5), pre.mul(pre.ext(r105, k), 1.0 / n))), 0.5)
        hits.append(pre.cmp("olt", pre.unary(6, pre.sub(xy[k], centre)), 0.5))
        cells.append(pre.new(f"fptoui float {cell} to i32"))
    on_cell = pre.new(f"and i1 {bound}, {pre.new(f'and i1 {hits[0]}, {hits[1]}')}")
    body = Emitter("fg.b.")
    u = uav(body)
    index = body.new(f"add i32 {body.new(f'mul i32 {cells[1]}, {FOG_GRID_N[0]}')}, {cells[0]}")
    addr = body.new(f"add i32 {body.new(f'mul i32 {index}, 16')}, {FOG_GRID}")
    inv = body.div(1.0, body.max(alpha, 1e-3))
    fog = [body.min(body.max(body.mul(colour[c], inv), 0.0), FOG_COLOUR_MAX) for c in range(3)]
    body.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle {u}, i32 {addr}, i32 undef, "
                      f"float {fog[0]}, float {fog[1]}, float {fog[2]}, float {alpha}, i8 15, i32 4)")
    guarded("fg", on_cell, body.lines)

    # the factor, from the pixel at (0, 0)
    pre = Emitter("fs.c.")
    flags = pre.new(f"bitcast float {pre.ext(pre.load('%mod.ah', 0), 0)} to i32")
    bound = pre.new(f"icmp ne i32 {pre.new(f'and i32 {flags}, 64')}, 0")
    xy = [pre.new(f"call float @dx.op.loadInput.f32(i32 4, i32 {position}, i32 0, i8 {c}, i32 undef)") for c in (0, 1)]
    corner = pre.new(f"and i1 {pre.cmp('olt', xy[0], 1.0)}, {pre.cmp('olt', xy[1], 1.0)}")
    cond = pre.new(f"and i1 {bound}, {corner}")
    body = Emitter("fs.b.")
    g86 = body.load(glob[0], 86)
    r0 = body.load(user[0], 0)
    u0 = body.mul(body.ext(r0, 2), body.ext(r0, 0 if 0 in comps else 2))
    body.lines.append(f"  %mod.fs.f = fmul fast float {body.mul(body.ext(g86, 0), body.ext(g86, 1))}, {u0}")
    u = uav(body)
    frame = body.new(f"and i32 {body.new(f'lshr i32 {flags}, 16')}, 65535")
    stamp = body.new(f"bitcast i32 {body.new(f'or i32 {frame}, 65536')} to float")
    body.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle {u}, i32 {FOG_SCALE}, "
                      f"i32 undef, float %mod.fs.f, float {stamp}, float undef, float undef, i8 3, i32 4)")
    guarded("fs", cond, body.lines)
    what = (f"fog scale at {FOG_SCALE:#x}: G[86].x G[86].y U[0].z U[0].{'x' if 0 in comps else 'z'}; fog colour grid "
            f"{FOG_GRID_N[0]} x {FOG_GRID_N[1]} at {FOG_GRID:#x}")
    if lamps:
        what += "; " + apply_lamp_merge(ir)
    return finish(ir, debug_uav=True), what


def input_usage(ir: Ir, semantic: str, mask: int) -> int:
    """A shader's input `semantic`: its signature element id, with `mask` (components, bit 0 = x) added to the
    element's usage mask. SkipPatch without it."""
    elem = None
    for i, line in enumerate(ir.lines):
        m = re.match(rf'(!\d+) = !\{{i32 (\d+), !"{semantic}", i8 \d+, i8 \d+, !\d+, i8 \d+, i32 \d+, i8 (\d+), '
                     r"i32 \d+, i8 \d+, (!\d+|null)\}$", line)
        if m and elem is None:  # (the inputs come first)
            elem = (i, int(m[2]), m[4])
    if elem is None:
        raise SkipPatch(f"no input {semantic}")
    i, ident, props = elem
    pairs = []
    if props != "null":
        node = next(l for l in ir.lines if l.startswith(f"{props} = !{{"))
        nums = [int(x) for x in re.findall(r"i32 (-?\d+)", node)]
        pairs = list(zip(nums[0::2], nums[1::2]))
    have = dict(pairs).get(3, 0)
    if have & mask == mask:
        return ident
    pairs = [(tag, val) for tag, val in pairs if tag != 3] + [(3, have | mask)]
    top = max(int(m[1]) for line in ir.lines if (m := re.match(r"!(\d+) = ", line)))
    new = f"!{top + 1}"
    ir.lines.append(f"{new} = !{{{', '.join(f'i32 {tag}, i32 {val}' for tag, val in pairs)}}}")
    ir.lines[i] = ir.lines[i][:ir.lines[i].rindex(props)] + new + "}"
    return ident


def position_w(ir: Ir, w: bool = True) -> int:
    """A pixel shader's SV_Position input: its signature element id, with w
    added to the element's usage mask if w (D3D's SV_Position.w is the clip w,
    the view depth). SkipPatch without a 4-component SV_Position."""
    elem = None
    for i, line in enumerate(ir.lines):
        m = re.match(r'(!\d+) = !\{i32 (\d+), !"SV_Position", i8 \d+, i8 3, !\d+, i8 \d+, i32 \d+, i8 (\d+), '
                     r"i32 \d+, i8 \d+, (!\d+|null)\}$", line)
        if m:
            elem = (i, int(m[2]), int(m[3]), m[4])
    if elem is None or elem[2] != 4:
        raise SkipPatch("no aerial-perspective depth and no SV_Position.w")
    i, ident, _, props = elem
    if not w:
        return ident
    pairs = []
    if props != "null":
        node = next(l for l in ir.lines if l.startswith(f"{props} = !{{"))
        nums = [int(x) for x in re.findall(r"i32 (-?\d+)", node)]
        pairs = list(zip(nums[0::2], nums[1::2]))
    mask = dict(pairs).get(3, 0)
    if mask & 8:
        return ident
    pairs = [(tag, val) for tag, val in pairs if tag != 3] + [(3, mask | 8)]
    top = max(int(m[1]) for line in ir.lines if (m := re.match(r"!(\d+) = ", line)))
    new = f"!{top + 1}"
    ir.lines.append(f"{new} = !{{{', '.join(f'i32 {tag}, i32 {val}' for tag, val in pairs)}}}")
    ir.lines[i] = ir.lines[i][:ir.lines[i].rindex(props)] + new + "}"
    return ident


# Untiling the erosion noise. MSFS erodes every cloud surface with one 3D noise
# sampled at (position - Global[51].xyz) / 8000 m (and / 1000 m, / 250 m in some
# variants), which wraps every 8 km: the same puff shapes come back on an 8 km
# grid along the world axes (capture 184: repeats at (8.1, 0) and (8.4, 8.3) km).
# Global[51] itself wraps modulo 8 km as the camera moves, so the offset comes
# from the Earth-fixed position (the planet rows Global[110..112], unit sphere):
# per noise axis (x, z), two plane waves sin(2 pi (k . P + phase)) of amplitude
# a in fixed directions, with wavelengths of 46-73 km (the argument reduced with
# frac before the sine). Neighbouring tiles then sample the noise ~1 km apart,
# farther ones unrelated; the local stretch stays below ~0.3. The same metres
# in every octave and march (shadows match), at each lookup (inside MSFS's
# near-surface branch). Exactly stock with C0 = 0 (notes/cloud-shapes.md 4l).
UNTILE_WAVES = (  # (noise axis 0 = x, 2 = z; amplitude m; wavelength m; direction in the planet frame; phase)
    (0, 1300.0, 58300.0, (0.62, -0.31, 0.72), 0.11),
    (0, 1300.0, 45700.0, (-0.21, 0.88, 0.43), 0.34),
    (2, 1300.0, 73100.0, (-0.47, 0.55, 0.69), 0.64),
    (2, 1300.0, 52900.0, (0.83, 0.19, -0.52), 0.85),
)


def find_noise_lookups(ir: Ir) -> list:
    """The erosion noise's lookups: 3D samples whose coordinates are each
    (position_i - Global[51].i) * one constant scale. Grouped by their frame
    coordinates w (one group per march position), in IR order: [{"w": (w0, w1,
    w2), "pos": (p0, p1, p2), "global": handle, "coords": [(c0, c1, c2, scale), ...]}]."""
    groups = {}
    for i, line in enumerate(ir.lines):
        m = re.match(rf"\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle "
                     rf"{V}, %dx\.types\.Handle {V}, float ({V}), float ({V}), float ({V}), float undef,", line)
        if not m:
            continue
        cs = [m[2], m[3], m[4]]
        prods = [ir.binops.get(c) for c in cs]
        if not all(p and p[0] == "fmul" for p in prods):
            continue
        scale = {p[2] if not p[2].startswith("%") else p[1] for p in prods}
        ws = [p[1] if p[1].startswith("%") else p[2] for p in prods]
        if len(scale) != 1 or any(s.startswith("%") for s in scale):
            continue
        frame, handle = [], None
        for w, comp in zip(ws, range(3)):
            b = ir.binops.get(w)
            if not b or b[0] != "fsub" or b[2] not in ir.extracts:
                break
            load, c = ir.extracts[b[2]]
            if c != comp or load not in ir.loads or ir.loads[load][1] != 51 or ir.cbs.get(ir.loads[load][0], ("", 0))[1] != 4800:
                break
            handle = ir.loads[load][0]
            frame.append(b[1])
        if len(frame) != 3:
            continue
        g = groups.setdefault(tuple(ws), {"w": tuple(ws), "pos": tuple(frame), "global": handle, "coords": [], "at": i})
        g["coords"].append((cs[0], cs[1], cs[2], next(iter(scale))))
    return sorted(groups.values(), key=lambda g: g["at"])


def apply_cloud_untile(ir: Ir) -> str:
    """ch_volumetric_clouds_render: the erosion noise's coordinates offset by
    UNTILE_WAVES (above) in every march, exactly stock while C0 <= 0."""
    groups = find_noise_lookups(ir)
    need(groups, "no erosion-noise lookups (position - Global[51]) * scale")
    edits = []
    for n, g in enumerate(groups):
        em = Emitter(f"ut{n}.")
        rows = [em.load(g["global"], 110 + r) for r in range(3)]
        p = []
        for r in range(3):
            c = [em.ext(rows[r], q) for q in range(4)]
            p.append(em.mad(g["pos"][2], c[2], em.mad(g["pos"][1], c[1], em.mad(g["pos"][0], c[0], c[3]))))
        off = {0: None, 2: None}
        for axis, amp, wave, direc, phase in UNTILE_WAVES:
            norm = math.sqrt(sum(x * x for x in direc))
            k = [x / norm * EARTH_RADIUS_M / wave for x in direc]  # cycles per unit of the planet frame
            cyc = em.mad(p[2], k[2], em.mad(p[1], k[1], em.mad(p[0], k[0], phase)))
            s = em.unary(13, em.mul(em.unary(22, cyc), 2.0 * math.pi))
            off[axis] = em.mul(s, amp) if off[axis] is None else em.mad(s, amp, off[axis])
        on = em.cmp("ogt", "%mod.cmix", 0.0)
        wu = {}
        for axis in (0, 2):
            wu[axis] = em.select(on, em.add(g["w"][axis], off[axis]), g["w"][axis])
        last = max(ir.defs[w] for w in g["w"])
        edits.append((last, [ir.lines[last], *em.lines]))
        for c0, c1, c2, scale in g["coords"]:
            for axis, c in ((0, c0), (2, c2)):
                j = ir.defs[c]
                need(j > last, f"{c}: the noise coordinate comes before its frame")
                lhs, rhs = ir.lines[j].split(" = ", 1)
                new = re.sub(rf"{re.escape(g['w'][axis])}(?![\w.])", wu[axis], rhs, count=1)
                need(new != rhs, f"{c}: couldn't offset its noise coordinate")
                edits.append((j, [f"{lhs} = {new}"]))
    for j, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[j:j + 1] = new_lines
    return (f"untiled erosion noise: {len(groups)} march(es), "
            f"{sum(len(g['coords']) for g in groups)} lookups (scales "
            f"{', '.join(sorted({c[3] for g in groups for c in g['coords']}))})")


DETAIL_AMP = "0x3FA99999A0000000"      # the 1 km detail octave's amplitude (used to find it)
DETAIL_SCALE = "0x3F50624DE0000000"    # the octave's coordinate scale (used to find it)
DETAIL_BASE_DEPTH_M = 300.0
DETAIL_FINE_PERIOD_M = 350.0
PROFILE_SCALE_M = 1622.2               # altitude scale of the weather volume's density profile
PROFILE_GROWTH_M = 3000.0              # growth depth of that profile above a cloud base (both inverted
                                       # for the height above a base)


def find_detail_sites(ir: Ir) -> list:
    """The clouds' 1 km detail octave, one per march, where it is added to the
    shape. For each: the octave's product, its noise sample, coordinates and
    lod, and the march's weather-volume sample and altitude h."""
    volumes = []
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or VOLUME_HEIGHT_SCALE not in (a, b):
            continue
        m = a if b == VOLUME_HEIGHT_SCALE else b
        mm = re.match(rf"\s+{re.escape(m)} = call float @dx\.op\.binary\.f32\(i32 35, float (\S+), float (\S+)\)",
                      ir.lines[ir.defs[m]] if m in ir.defs else "")
        if not mm or "0.000000e+00" not in (mm[1], mm[2]):
            continue
        h = mm[2] if mm[1] == "0.000000e+00" else mm[1]
        roots = [n for n, (op, arg) in ir.unary.items() if op == OP_SQRT and arg == name]
        for r in roots:
            for i in ir.users(r):
                sm = re.match(rf"\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, "
                              rf"%dx\.types\.Handle \S+, %dx\.types\.Handle \S+, float \S+, float \S+, float "
                              rf"{re.escape(r)},", ir.lines[i])
                if sm:
                    volumes.append((i, sm[1], h))
    sites = []
    for x, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or DETAIL_AMP not in (a, b):
            continue
        A = a if b == DETAIL_AMP else b
        if A not in ir.binops or ir.binops[A][0] != "fadd" or "-7.500000e-01" not in ir.binops[A][1:]:
            continue
        n = [o for o in ir.binops[A][1:] if o != "-7.500000e-01"][0]
        if n not in ir.resret or ir.resret[n][1] != 0:
            continue
        sample = ir.resret[n][0]
        sm = re.match(rf"\s+{re.escape(sample)} = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, "
                      rf"%dx\.types\.Handle ({V}), %dx\.types\.Handle ({V}), float ({V}), float ({V}), float ({V}), "
                      rf"float undef, i32 0, i32 0, i32 0, float ({V})\)", ir.lines[ir.defs[sample]])
        if not sm or not all(c in ir.binops and DETAIL_SCALE in ir.binops[c][1:] for c in (sm[3], sm[4], sm[5])):
            continue
        adds = [u for u, (k2, p, q) in ir.binops.items() if k2 == "fadd" and x in (p, q)]
        if len(adds) != 1:
            continue
        before = [v for v in volumes if v[0] < ir.defs[x]]
        if not before:
            continue
        _, vol, h = max(before)
        sites.append({"x": x, "A": A, "s2": adds[0], "tex": sm[1], "smp": sm[2], "coords": (sm[3], sm[4], sm[5]),
                      "lod": sm[6], "vol": vol, "h": h})
    sites.sort(key=lambda s: ir.defs[s["x"]])
    return sites


def apply_cloud_detail(ir: Ir) -> str:
    """ch_volumetric_clouds_render: the clouds' surface detail (C28-C31),
    exactly stock while C28 and C30 are 0.

    MSFS erodes every cloud surface with one noise at two scales; its 1 km
    octave makes round 100-250 m puffs everywhere, which show as "popcorn"
    on cloud bases once the clouds are solid (C16, C17). Real bases are flat
    and smooth, tops billow at many scales.
      - C28 (0..1): the 1 km octave fades out toward cloud bases, over the
        lowest C29 m (300 if 0) above each base. The height above the base
        comes from inverting the weather volume's density profile
        (PROFILE_SCALE_M, PROFILE_GROWTH_M). In every march, so
        self-shadowing matches.
      - C30 (0..0.1): a finer octave of the same noise at a C31 m period
        (350 if 0), billows on the billows, in the view march only, faded at
        bases like the 1 km octave."""
    sites = find_detail_sites(ir)
    if not sites:  # variants without the 1 km octave: no puffs to smooth
        return "cloud detail: none (no 1 km octave)"
    edits = []
    for i, site in enumerate(sites):
        p = f"%mod.bd{i}."
        x = site["x"]
        j = ir.defs[x]
        lines = [
            f"  {p}y = extractvalue %dx.types.ResRet.f32 {site['vol']}, 1",
            f"  {p}b0 = call float @dx.op.tertiary.f32(i32 46, float {p}y, float 2.000000e+00, float -1.000000e+00)",
            f"  {p}B = fmul fast float {p}b0, {p}b0",
            f"  {p}e = fmul fast float {site['h']}, {f32(1.4426950408889634 / PROFILE_SCALE_M)}",
            f"  {p}ex = call float @dx.op.unary.f32(i32 21, float {p}e)",
            f"  {p}r0 = fmul fast float {p}B, {p}ex",
            f"  {p}r1 = fmul fast float {p}r0, 5.000000e-01",
            f"  {p}r = call float @dx.op.binary.f32(i32 36, float {p}r1, float {f32(0.99)})",
            f"  {p}q = fsub fast float 1.000000e+00, {p}r",
            f"  {p}l = call float @dx.op.unary.f32(i32 23, float {p}q)",
            f"  {p}nl = fmul fast float {p}l, {f32(-0.6931471805599453)}",
            f"  {p}nl1 = call float @dx.op.binary.f32(i32 35, float {p}nl, float 0.000000e+00)",
            f"  {p}sq = call float @dx.op.unary.f32(i32 24, float {p}nl1)",
            f"  {p}D = fmul fast float {p}sq, {f32(PROFILE_GROWTH_M)}",
            f"  {p}t0 = fmul fast float {p}D, %mod.cbdi",
            f"  {p}t = call float @dx.op.unary.f32(i32 7, float {p}t0)",
            f"  {p}t2 = fmul fast float {p}t, {p}t",
            f"  {p}t3 = call float @dx.op.tertiary.f32(i32 46, float {p}t, float -2.000000e+00, float 3.000000e+00)",
            f"  {p}sm = fmul fast float {p}t2, {p}t3",
            f"  {p}sm1 = fadd fast float {p}sm, -1.000000e+00",
            f"  {p}a0 = call float @dx.op.tertiary.f32(i32 46, float %mod.cbs, float {p}sm1, float 1.000000e+00)",
            f"  {p}a = select i1 %mod.cbsoff, float 1.000000e+00, float {p}a0",
            f"  {p}amp = fmul fast float {p}a, {DETAIL_AMP}",
            ir.lines[j].replace(f"{x} = ", f"{p}xs = ", 1),
            f"  {p}xm = fmul fast float {site['A']}, {p}amp",
            f"  {x} = select i1 %mod.cbsoff, float {p}xs, float {p}xm",
        ]
        edits.append((j, lines))
        if i == 0:
            # the finer octave, view march only
            s2 = site["s2"]
            k = ir.defs[s2]
            c0, c1, c2 = site["coords"]
            q = "%mod.fo."
            edits.append((k, [
                ir.lines[k].replace(f"{s2} = ", f"{q}s2 = ", 1),
                f"  {q}u = fmul fast float {c0}, %mod.cff",
                f"  {q}v = fmul fast float {c1}, %mod.cff",
                f"  {q}w = fmul fast float {c2}, %mod.cff",
                f"  {q}lod = fadd fast float {site['lod']}, %mod.cfol",
                f"  {q}n = call %dx.types.ResRet.f32 @dx.op.sampleLevel.f32(i32 62, %dx.types.Handle {site['tex']}, "
                f"%dx.types.Handle {site['smp']}, float {q}u, float {q}v, float {q}w, float undef, i32 0, i32 0, "
                f"i32 0, float {q}lod)",
                f"  {q}nx = extractvalue %dx.types.ResRet.f32 {q}n, 0",
                f"  {q}d = fadd fast float {q}nx, -7.500000e-01",
                f"  {q}k = fmul fast float %mod.cfo, {p}a",
                f"  {q}s3 = call float @dx.op.tertiary.f32(i32 46, float {q}d, float {q}k, float {q}s2)",
                f"  {s2} = select i1 %mod.cfooff, float {q}s2, float {q}s3",
            ]))
    for j, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[j:j + 1] = new_lines
    return f"cloud detail: {len(sites)} octave site(s), finer octave at {sites[0]['s2']}"


def apply_cloud_shape(ir: Ir) -> str:
    """ch_volumetric_clouds_render: build-up of bounced light (C6, C7) and
    crisper boundaries (C8), each exactly stock at 0.

    Powder: droplets scatter forward, so light heading back toward the sun
    has to bounce several times and builds up over the first metres inside a
    cloud. Seen with the sun behind, edges and thin parts are therefore darker
    than dense cores, which outlines each turret; MSFS instead brightens all
    edges alike. The sun phase is scaled by 1 - C6 v exp(-depth / C7), with
    depth the view sample's depth into the cloud (m), C7 the build-up depth
    (m, 100 if 0) and v = ((1 - cos) / 2)^2 from the sun-view angle, so it
    acts down-sun and fades out toward the sun (silver linings untouched).

    Edges: MSFS ramps density across every boundary. C8 steepens the ramp
    about its midpoint (the boundary stays put):
    sat((ramp - 0.5) * (1 + C8) + 0.5), in every march so shadows match. In
    the view march the slope is at most max(160 m, step) / step: MSFS widens
    an edge to at least one step, and an edge thinner than a step is only
    hit or missed by each pixel's jittered step (stripes and dither far away).

    Glory (C9-C11): coloured rings around the antisolar point from droplets
    of radius r (C10, 10 um if 0). Per channel, 0.1 C9 * J0(z)^2 averaged over
    a size spread (C11, 0.15 if 0), as (1 + exp(-2 (spread z)^2) sin 2z) /
    (pi z + exp(-3 z)) (within 2% of the averaged Bessel pattern), with
    z = 2 pi r / lambda * gamma, gamma the angle from the antisolar point and
    lambda 680/550/440 nm. Added to the sun phase weighted by its
    single-scattering share s^2 (1 - C3), so it shows on sunlit cloud tops.
    Must run before apply_cloud_ms, which rewrites the phase's 1/4pi."""
    ms = find_cloud_ms(ir)
    edges = find_cloud_edges(ir)
    depth = edges["depth"]
    need(ir.defs[depth] < min(ir.defs[a] for a in ms["adds"]), f"{depth}: defined after the sun phase")
    channels = [0, 1, 2] if len(ms["adds"]) == 3 else [1]  # R, G, B; green alone for a grey phase
    # the sun-view cos = dot(view direction, sun direction from the Light cbuffer)
    need(ms["cos"] in ir.dot3, f"{ms['cos']}: the sun-view cos is not a dot3")
    ops = ir.dot3[ms["cos"]]
    def light_comp(v):
        if v in ir.extracts and ir.extracts[v][0] in ir.loads:
            handle, reg = ir.loads[ir.extracts[v][0]]
            if ir.cbs.get(handle, ("", 0))[1] == 176 and reg == 0:
                return ir.extracts[v][1]
        return None
    if [light_comp(v) for v in ops[3:]] == [0, 1, 2]:
        dirs, light = list(ops[:3]), list(ops[3:])
    else:
        need([light_comp(v) for v in ops[:3]] == [0, 1, 2], "no sun direction (Light c0) in the sun-view cos")
        dirs, light = list(ops[3:]), list(ops[:3])
    t = find_ap_depth(ir)  # the sample's distance along the view ray (m)
    need(ir.defs[t] < min(ir.defs[a] for a in ms["adds"]), f"{t}: defined after the sun phase")
    pix_em = Emitter("shp")
    pix = shadow_pixel_lines(pix_em, dirs, light)
    reach = shadow_reach_pixel_lines(pix_em, pix, ms["cos"], dirs, light)
    map_em = Emitter("shm")
    mp = shadow_map_pixel_lines(map_em, dirs)
    # the sun on the aircraft also through MSFS's cloud light volume (an overcast
    # above isn't in the cloud-layer map): the glory and the shadow need it
    lv_lines, lv, _ = light_volume_at_camera(ir, ms, ir.defs[ms["cos"]])
    lv_lines += [f"  %mod.lv.sat = call float @dx.op.unary.f32(i32 7, float {lv})",
                 f"  %mod.lv.vcam = fmul fast float {mp['vcam']}, %mod.lv.sat"]
    mp["vcam"] = "%mod.lv.vcam"
    edits = []
    # view factor, glory and shadow geometry, once, right after the sun-view cos
    i = ir.defs[ms["cos"]]
    edits.append((i, [
        ir.lines[i],
        f"  %mod.pw.v0 = call float @dx.op.tertiary.f32(i32 46, float {ms['cos']}, float -5.000000e-01, "
        f"float 5.000000e-01)",
        "  %mod.pw.v = fmul fast float %mod.pw.v0, %mod.pw.v0",
        "  %mod.pw.pv = fmul fast float %mod.pw.v, %mod.cpw",
        *map_em.lines,
        *lv_lines,
        f"  %mod.gl.k = fmul fast float %mod.cgl, {mp['vcam']}",
        *glory_lines(ms["cos"], channels, "%mod.gl.k"),
        *pix_em.lines,
    ]))
    sample_em = Emitter("shs")
    shadow = shadow_sample_lines(sample_em, pix, ms["cos"], dirs, light, t, ms["s"], mp)
    gate_em = Emitter("shg")  # (guard_cloud_shadow moves the shadow's lines behind it)
    shadow_reach_sample_lines(gate_em, reach, mp, ms["cos"], t)
    # per sample: f = 1 - p v exp(-max(depth, 0) / k)
    i = ir.defs[depth]
    edits.append((i, [
        ir.lines[i],
        f"  %mod.pw.d = call float @dx.op.binary.f32(i32 35, float {depth}, float 0.000000e+00)",
        "  %mod.pw.x = fmul fast float %mod.pw.d, %mod.cpk",
        "  %mod.pw.e = call float @dx.op.unary.f32(i32 21, float %mod.pw.x)",
        "  %mod.pw.npv = fsub fast float -0.000000e+00, %mod.pw.pv",
        "  %mod.pw.f = call float @dx.op.tertiary.f32(i32 46, float %mod.pw.npv, float %mod.pw.e, "
        "float 1.000000e+00)",
    ]))
    first = min(ir.defs[a] for a in ms["adds"])
    for k, (a, ch) in enumerate(zip(ms["adds"], channels)):
        j = ir.defs[a]
        edits.append((j, [
            # the shadow factor once per sample, before the first channel
            *(gate_em.lines + sample_em.lines
              + [f"  %mod.sh.f = select i1 {mp['off']}, float 1.000000e+00, float {shadow}"] if j == first else []),
            ir.lines[j].replace(f"{a} = ", f"%mod.pw.a{k} = ", 1),
            f"  %mod.pw.b{k} = fmul fast float %mod.pw.a{k}, %mod.pw.f",
            f"  %mod.pw.c{k} = select i1 %mod.cpwoff, float %mod.pw.a{k}, float %mod.pw.b{k}",
            f"  %mod.gl.t{k} = fmul fast float %mod.gl.p{ch}, {ms['s2']}",
            f"  %mod.gl.u{k} = fadd fast float %mod.pw.c{k}, %mod.gl.t{k}",
            f"  %mod.gl.v{k} = select i1 %mod.cgloff, float %mod.pw.c{k}, float %mod.gl.u{k}",
            f"  %mod.sh.m{k} = fmul fast float %mod.gl.v{k}, %mod.sh.f",
            f"  {a} = select i1 {mp['off']}, float %mod.gl.v{k}, float %mod.sh.m{k}",
        ]))
    for k, (x, ramp) in enumerate(edges["ramps"]):
        j = ir.defs[ramp]
        p = f"%mod.es{k}."
        if k == 0:  # the view march: no steeper than its step resolves
            den, step = view_march_step(ir, x)
            slope = [f"  {p}q = fdiv fast float {den}, {step}",
                     f"  {p}kq = call float @dx.op.binary.f32(i32 36, float %mod.cek, float {p}q)"]
        else:  # (the cloud constant itself: a copy here held a register through the march on AMD)
            slope = []
        kq = f"{p}kq" if k == 0 else "%mod.cek"
        if k == 0:
            # ... and softer near the camera (NEAR_EDGE_*): the ramp's input over 1 + (NEAR_EDGE_SOFT - 1) w and the
            # sharpening faded out by w, w = C0 (1 - smoothstep over the sample's distance, NEAR_EDGE_M), with the
            # density off only; exactly as before where w is 0 (the lines the cloud types rewrite stay as they
            # were: kq and the ceoff select)
            need(ir.defs[t] < j, f"{t}: the sample's distance comes after the view ramp")
            ne = Emitter("ne.")
            nx = ne.sat(ne.mul(ne.sub(t, NEAR_EDGE_M[0]), 1.0 / (NEAR_EDGE_M[1] - NEAR_EDGE_M[0])))
            far = ne.mul(ne.mul(nx, nx), ne.mad(nx, -2.0, 3.0))
            w = ne.select("%mod.cooff", ne.mul("%mod.cmix", ne.sub(1.0, far)), 0.0)
            inv = ne.div(1.0, ne.mad(w, NEAR_EDGE_SOFT - 1.0, 1.0))
            r2 = ne.sat(ne.sub(1.5, ne.exp2(ne.mul(ne.mul(x, inv), EDGE_SLOPE))))
            k2 = ne.mad(ne.sub(1.0, kq), w, kq)
            s2 = ne.sat(ne.mad(ne.sub(r2, 0.5), k2, 0.5))
            soft_off = ne.cmp("ole", w, 0.0)
            edits.append((j, [
                ir.lines[j].replace(f"{ramp} = ", f"{p}r = ", 1),
                f"  {p}c = fsub fast float {p}r, 5.000000e-01",
                *slope,
                *ne.lines,
                f"  {p}o = select i1 %mod.ceoff, float {p}r, float {s2}",
                f"  {ramp} = select i1 {soft_off}, float {p}o, float {s2}",
            ]))
            continue
        edits.append((j, [
            ir.lines[j].replace(f"{ramp} = ", f"{p}r = ", 1),
            f"  {p}c = fsub fast float {p}r, 5.000000e-01",
            *slope,
            f"  {p}k = call float @dx.op.tertiary.f32(i32 46, float {p}c, float {kq}, float 5.000000e-01)",
            f"  {p}s = call float @dx.op.unary.f32(i32 7, float {p}k)",
            f"  {ramp} = select i1 %mod.ceoff, float {p}r, float {p}s",
        ]))
    for j, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[j:j + 1] = new_lines
    return (f"cloud shape: powder, glory and aircraft shadow on {len(ms['adds'])} channel(s) (depth {depth}, "
            f"distance {t}), {len(edges['ramps'])} edge ramp(s)")


# Cloud types: per type (stratocumulus, stratus, altocumulus, altostratus) how
# far its base goes back toward MSFS's profile (0 = solid as C17, 1 = MSFS's);
# cumulus (the rest) keeps C17 and gets crisp edges, at least this C8.
# Stratus and stratocumulus keep a solid base: in a deck 300-500 m deep almost
# all of it is base, and 0.7 / 0.5 there left it nearly transparent (captures
# 132, 134: optical depth 9.3 -> 1.9 and 1.9 -> 0.14; real decks 5-20).
TYPES_BASE_MIX = (0.0, 0.0, 0.5, 1.0)
# ... and each one's density against cumulus's, from their water (CLOUD_ADIABATIC: (f / f_cu)^(2/3)): mixing with
# drier air leaves a cumulus about half its adiabatic water, a stratiform deck most of it. Its thinness comes from
# MSFS's profile instead (a shallow deck's D is small). (Until 12 Dec C24-C27, a share of C16: 60, 50, 40, 30 %.)
TYPES_DENSITY = tuple((CLOUD_ADIABATIC[k] / CLOUD_ADIABATIC["Cu"]) ** (2 / 3) for k in ("Sc", "St", "Ac", "As"))
# (the grid's weights as the view march reads them, per channel: bytes 0..3 of a word, the last one shifted
# down; a weight's scale to 0..1)
TYPES_SCALE = (1.0 / 255.0, 1.0 / (255.0 * 256.0), 1.0 / (255.0 * 65536.0), 1.0 / 255.0)
TYPES_CU_EDGE_MIN = 1.0
# ... and how much of MSFS's erosion puffs (its 8 km and 1 km noise octaves, in the view march)
# each keeps: altostratus and stratus are featureless sheets, stratocumulus has rolls,
# altocumulus its cloudlets (the 8 km octave, TYPES_NOISE) but only some of the 1 km octave's
# fine puffs on them (smooth like the altostratus, which looked more real than full puffs);
# cumulus keeps all (so do towers; anvils are altostratus)
TYPES_PUFF = (0.6, 0.15, 1.0, 0.1)          # the 8 km octave
TYPES_PUFF_FINE = (0.6, 0.15, 0.4, 0.1)     # the 1 km octave
# ... and the shape of their 8 km octave: per type (its index in the grid), the octave's own noise
# looked up again at an integer matrix times its coordinates, and blended in by S w_x. MSFS's
# noise frame jumps by whole 8 km tiles as the camera moves (Global[51]); integer matrices turn
# those jumps into whole tiles of the noise, so they stay invisible. With the lookups' lod
# raised by log2 of the matrix's largest stretch:
# - altocumulus: 3x finer, so a thin deck breaks into cloudlets of a few hundred metres with
#   gaps between them, instead of cumulus-sized patches;
# - stratocumulus: 2:1 stretched along the world's (1, 0, 1) and ~2x finer across it, lumps in
#   rows (a fixed direction: following the wind would slide the pattern as the wind turns).
TYPES_NOISE = (
    (2, ((3, 0, 0), (0, 3, 0), (0, 0, 3)), math.log2(3.0)),
    (0, ((1, 0, 1), (0, 1, 0), (-2, 0, 2)), math.log2(2.0 * math.sqrt(2.0))),
)


def find_volume_sample(ir: Ir, h: str, before: int) -> tuple:
    """The weather-volume lookup at altitude h, the last one before line
    `before`: (its line, u, v, w)."""
    found = []
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or VOLUME_HEIGHT_SCALE not in (a, b):
            continue
        m = a if b == VOLUME_HEIGHT_SCALE else b
        mm = re.match(rf"\s+{re.escape(m)} = call float @dx\.op\.binary\.f32\(i32 35, float (\S+), float (\S+)\)",
                      ir.lines[ir.defs[m]] if m in ir.defs else "")
        if not mm or sorted((mm[1], mm[2])) != sorted((h, "0.000000e+00")):
            continue
        for r in (n for n, (op, arg) in ir.unary.items() if op == OP_SQRT and arg == name):
            for i in ir.users(r):
                sm = re.match(rf"\s+{V} = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, "
                              rf"%dx\.types\.Handle \S+, %dx\.types\.Handle \S+, float ({V}), float ({V}), "
                              rf"float {re.escape(r)},", ir.lines[i])
                if sm and i < before:
                    found.append((i, sm[1], sm[2], r))
    need(found, f"no weather-volume lookup at {h}")
    return max(found)


CIRRUS_MAP_SCALE = "0x3ECBF64760000000"  # MSFS's cirrus cover map: 1 / 300 km (world metres)


def find_cirrus(ir: Ir, at: int) -> tuple | None:
    """The view march's cirrus band (MSFS's thin ice layer), after line `at`:
    (its altitude, User[9].x as extracted; its cover, the saturated .x of the
    first 2D lookup after the band test at CIRRUS_MAP_SCALE), or None in
    variants without a band. Found by data flow: the texture registers differ
    between variants."""
    user = {h for h, (_, size) in ir.cbs.items() if size == 10528}
    r9 = next((ir.def_name(n) for n in range(at + 1, len(ir.lines))
               if re.match(rf"\s+{V} = call %dx\.types\.CBufRet\.f32 @dx\.op\.cbufferLoadLegacy\.f32\(i32 59, "
                           rf"%dx\.types\.Handle ({V}), i32 9\)", ir.lines[n])
               and re.search(r"%dx\.types\.Handle (\S+), i32 9\)", ir.lines[n])[1] in user), None)
    alt0 = [n for n, (load, comp) in ir.extracts.items() if load == r9 and comp == 0] if r9 else []
    band = [n for n, (kind, a, b) in ir.binops.items() if kind == "fadd" and alt0 and alt0[0] in (a, b)
            and {"-5.000000e+02", "3.500000e+02"} & {a, b}]
    if len(alt0) != 1 or len(band) != 2:
        return None  # (no cirrus band in this variant)
    start = max(ir.defs[b] for b in band)
    sample = None
    for n in range(start, len(ir.lines)):
        m = re.match(rf"\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle "
                     rf"{V}, %dx\.types\.Handle {V}, float ({V}), float ({V}), float undef,", ir.lines[n])
        if m and m[2] in ir.binops and ir.binops[m[2]][0] == "fmul" and CIRRUS_MAP_SCALE in ir.binops[m[2]][1:]:
            sample = m[1]
            break
    need(sample, "a cirrus band but no cover lookup at 1 / 300 km")
    x = [n for n, (res, comp) in ir.resret.items() if res == sample and comp == 0]
    sat = [n for n, (op, arg) in ir.unary.items() if op == OP_SATURATE and x and arg == x[0]]
    need(len(sat) == 1, "no saturated cirrus cover")
    return alt0[0], sat[0]


def apply_cloud_types(ir: Ir) -> str:
    """ch_volumetric_clouds_render: the cloud types (C23), in the view
    march; exactly as without them while C23 <= 0, without DebugCapture bit 7
    or without the generator's grid (TYPES_REGION).

    Per view sample, the weights w of stratocumulus, stratus, altocumulus and
    altostratus come bilinearly from the grid cell around the volume lookup
    (cumulus is the rest, w_cu). With S = C0 * C23 (0..1) and the types'
    densities T_x against cumulus's (TYPES_DENSITY, from their water):
      - density: the cumulus's times 1 + S sum w_x (T_x - 1);
      - base: the profile exponent moves toward 1 (MSFS's) by S sum w_x b_x
        (TYPES_BASE_MIX);
    never thinner than MSFS's own extinction (or the untyped value, if lower);
      - edges: the view ramp's C0 * C8 becomes
        C0 C8 (1 - S) + S w_cu max(C0 C8, C0 TYPES_CU_EDGE_MIN): soft (MSFS's)
        for the stratiform types, crisp for cumulus;
      - puffs: the view march's 8 km and 1 km erosion octaves are scaled by
        1 - S + S (w_cu + sum w_x p_x) (TYPES_PUFF, TYPES_PUFF_FINE): smooth stratiform sheets
        (and anvils, which the generator types altostratus), billowing cumulus;
      - noise shape: the 8 km octave's noise is blended toward its own lookups
        at integer multiples of its coordinates by S w_x (TYPES_NOISE):
        altocumulus cloudlets, stratocumulus rows;
      - cirrus: the storm cells' anvils (ANVIL_REGION, cover-weighted level):
        where they cover more than CI_MIN_COV, MSFS's cirrus band (User[9].x)
        is centred on their level and its cover is at least theirs;
      - sky light: on the storm towers' sides (TOWER_REGION), the light
        volume's ambient visibilities above and below are at least
        CB_SIDE_AMBIENT (find_light_volume_sums).
    Runs after apply_cloud_optical, apply_cloud_detail and apply_cloud_shape,
    whose view-march lines it rewrites."""
    j = next((i for i, l in enumerate(ir.lines) if l.startswith("  %mod.op.ih0 = fsub fast float ")), None)
    need(j is not None, "no optical-thickness patch")
    h = re.match(r"  %mod\.op\.ih0 = fsub fast float (\S+), %mod\.coh$", ir.lines[j])[1]
    sigma = next(re.match(r"  %mod\.op\.r = fmul fast float (\S+), ", l)[1] for l in ir.lines
                 if l.startswith("  %mod.op.r = fmul fast float "))
    at, u, v, w = find_volume_sample(ir, h, j)
    t = "%dx.types.Handle"
    rr = "%dx.types.ResRet.f32"
    scale = TYPES_SCALE
    # ---- once per thread, at the entry: the grid's header and the coefficients
    entry = [
        "  %mod.ty.r0 = call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, "
        "i32 0)",
        "  %mod.ty.f0 = extractvalue %dx.types.CBufRet.f32 %mod.ty.r0, 0",
        "  %mod.ty.flags = bitcast float %mod.ty.f0 to i32",
        f"  %mod.ty.fb = and i32 %mod.ty.flags, {DEBUG_BUFFER_TYPES}",
        "  %mod.ty.fon = icmp ne i32 %mod.ty.fb, 0",
        f"  %mod.ty.uh = call {t} @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        f"  %mod.ty.u = call {t} @dx.op.annotateHandle(i32 216, {t} %mod.ty.uh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
        f"  %mod.ty.hb = select i1 %mod.ty.fon, i32 {TYPES_REGION}, i32 0",
        f"  %mod.ty.hdr = call {rr} @dx.op.rawBufferLoad.f32(i32 139, {t} %mod.ty.u, i32 %mod.ty.hb, i32 undef, "
        "i8 15, i32 4)",
        f"  %mod.ty.h0 = extractvalue {rr} %mod.ty.hdr, 0",
        f"  %mod.ty.h3 = extractvalue {rr} %mod.ty.hdr, 3",
        "  %mod.ty.hm = bitcast float %mod.ty.h0 to i32",
        f"  %mod.ty.ok = icmp eq i32 %mod.ty.hm, {TYPES_MAGIC}",
        "  %mod.ty.nc = fsub fast float -0.000000e+00, %mod.ty.h3",
        # (the types' constants from the settings, %mod.ty.S, ce0, ce1, gk, k{c}..., are cloud constants:
        # cloud_constant_lines)
        "  %mod.ty.on0 = and i1 %mod.ty.fon, %mod.ty.ok",
        "  %mod.ty.on = and i1 %mod.ty.on0, %mod.ty.son",
    ]
    # ---- per view sample, after the volume lookup: the grid cell around it, bilinearly (every step: the
    # anvils' cirrus band below needs it)
    em = Emitter("tys")
    corner = []
    for coord in (u, v):
        f = em.min(em.max(em.mad(coord, float(TYPES_N), "%mod.ty.nc"), 0.0), float(TYPES_N - 1))
        f0 = em.min(em.unary(27, f), float(TYPES_N - 2))
        corner.append((em.new(f"fptosi float {f0} to i32"), em.sub(f, f0)))
    (xi, ax), (yi, ay) = corner
    bx, by = em.sub(1.0, ax), em.sub(1.0, ay)
    bil = [em.mul(bx, by), em.mul(ax, by), em.mul(bx, ay), em.mul(ax, ay)]
    acell = em.new(f"add i32 {em.new(f'mul i32 {yi}, {TYPES_N}')}, {xi}")
    # ---- the storm cells' anvils (ANVIL_REGION): cover bilinearly, level weighted by cover
    aaddr = em.new(f"add i32 {em.new(f'shl i32 {acell}, 3')}, {ANVIL_REGION}")
    corners = []
    for dy in (0, 8 * TYPES_N):
        addr = em.new(f"select i1 %mod.ty.on, i32 {em.new(f'add i32 {aaddr}, {dy}')}, i32 0")
        ld = em.new(f"call {rr} @dx.op.rawBufferLoad.f32(i32 139, {t} %mod.ty.u, i32 {addr}, i32 undef, i8 15, i32 4)")
        q = [em.new(f"extractvalue {rr} {ld}, {c}") for c in range(4)]
        corners += [(q[0], q[1]), (q[2], q[3])]  # (x, y), (x + 1, y)
    cov, wsum = None, None
    for b, (lev, c) in zip(bil, corners):
        wc = em.mul(b, c)
        cov = wc if cov is None else em.add(cov, wc)
        wsum = em.mul(wc, lev) if wsum is None else em.mad(wc, lev, wsum)
    floor = em.max(cov, 1e-6)
    em.lines += [
        f"  %mod.ci.cov = select i1 %mod.ty.on, float {cov}, float 0.000000e+00",
        f"  %mod.ci.alt = fdiv fast float {wsum}, {floor}",
        f"  %mod.ci.on = fcmp fast ogt float %mod.ci.cov, {f32(CI_MIN_COV)}",
    ]
    # ---- the types' weights and all they set (tyw), at the end of the lookup's block, where
    # guard_cloud_types puts them behind cloud_types_gate: in empty air they're skipped
    wt = Emitter("tyw")
    k = wt.new(f"fptosi float {wt.min(wt.mul(w, float(TYPES_SLICES)), float(TYPES_SLICES - 1))} to i32")
    row = wt.new(f"add i32 {wt.new(f'mul i32 {k}, {TYPES_N}')}, {yi}")
    cell = wt.new(f"add i32 {wt.new(f'mul i32 {row}, {TYPES_N}')}, {xi}")
    a0 = wt.new(f"add i32 {wt.new(f'shl i32 {cell}, 2')}, {TYPES_REGION + 16}")
    words = []
    for dy in (0, 4 * TYPES_N):
        addr = wt.new(f"select i1 %mod.ty.on, i32 {wt.new(f'add i32 {a0}, {dy}')}, i32 0")
        ld = wt.new(f"call {rr} @dx.op.rawBufferLoad.f32(i32 139, {t} %mod.ty.u, i32 {addr}, i32 undef, i8 3, i32 4)")
        words += [wt.new(f"bitcast float {wt.new(f'extractvalue {rr} {ld}, {q}')} to i32") for q in (0, 1)]
    thick, base, total = 1.0, None, None
    vals = []
    for c in range(4):
        raw = [wt.new(f"uitofp i32 {wt.new(f'and i32 {x}, {255 << 8 * c}') if c < 3 else wt.new(f'lshr i32 {x}, 24')}"
                      " to float") for x in words]
        val = wt.mul(bil[0], raw[0])
        for q in (1, 2, 3):
            val = wt.mad(bil[q], raw[q], val)
        vals.append(val)
        thick = wt.mad(f"%mod.ty.k{c}na", val, thick)
        base = wt.mul(f"%mod.ty.k{c}b", val) if base is None else wt.mad(f"%mod.ty.k{c}b", val, base)
        total = wt.mad(val, -scale[c], 1.0 if total is None else total)
    cu = wt.max(total, 0.0)
    # the 8 km octave's own noise by type (TYPES_NOISE): their weights S w_x
    noise_w = {c: wt.mul(wt.mul(vals[c], scale[c]), "%mod.ty.S") for c, _, _ in TYPES_NOISE}
    # ... and how much of them there is, sum |S w_x| (%mod.ty.nw): 0 where the cell has none of those types (or
    # off the gate), and guard_cloud_types_noise skips their lookups
    nw = None
    for c, _, _ in TYPES_NOISE:
        a = wt.new(f"call float @dx.op.unary.f32(i32 6, float {noise_w[c]})")
        nw = a if nw is None else wt.add(nw, a)
    wt.lines.append(f"  %mod.ty.nw = fadd fast float {nw}, 0.000000e+00")
    # the puffs (MSFS's 8 km and 1 km erosion octaves) by type: 1 - S + S (cu + sum w_x p_x)
    for octave, (pf, factors) in enumerate((("%mod.ty.pf", TYPES_PUFF), ("%mod.ty.pf1", TYPES_PUFF_FINE))):
        puff = cu
        for c in range(4):
            puff = wt.mad(vals[c], scale[c] * factors[c], puff)
        less = wt.sub(puff, 1.0)
        wt.lines += [
            f"  {pf}m = call float @dx.op.tertiary.f32(i32 46, float %mod.ty.S, float {less}, float 1.000000e+00)",
            f"  {pf} = select i1 %mod.ty.on, float {pf}m, float 1.000000e+00",
        ]
    wt.lines += [
        f"  %mod.ty.T = fadd fast float {thick}, 0.000000e+00",
        f"  %mod.ty.m = fadd fast float {base}, 0.000000e+00",
        f"  %mod.ty.ct = call float @dx.op.tertiary.f32(i32 46, float {cu}, float %mod.ty.ce1, float %mod.ty.ce0)",
        "  %mod.ty.ce = select i1 %mod.ty.on, float %mod.ty.ct, float %mod.ce",
    ]
    after = ["  %mod.ty.cek = fadd fast float %mod.ty.ce, 1.000000e+00",
             "  %mod.ty.ceoff = fcmp fast ole float %mod.ty.ce, 0.000000e+00"]
    # ---- the storm towers' marks (TOWER_REGION; tyt): the mark bilinearly, the base weighted by it; the
    # floor of the light volume's above and below visibilities (sums of its n taps):
    # n CB_SIDE_AMBIENT mark sat((h - base) / CB_SIDE_RAMP_M). Only in cloud: next to the light volume's sums
    sums = find_light_volume_sums(ir)
    tower = Emitter("tyt")
    if sums:
        taddr = tower.new(f"add i32 {tower.new(f'shl i32 {acell}, 3')}, {TOWER_REGION}")
        corners = []
        for dy in (0, 8 * TYPES_N):
            addr = tower.new(f"select i1 %mod.ty.on, i32 {tower.new(f'add i32 {taddr}, {dy}')}, i32 0")
            ld = tower.new(f"call {rr} @dx.op.rawBufferLoad.f32(i32 139, {t} %mod.ty.u, i32 {addr}, i32 undef, "
                           "i8 15, i32 4)")
            q = [tower.new(f"extractvalue {rr} {ld}, {c}") for c in range(4)]
            corners += [(q[0], q[1]), (q[2], q[3])]
        mark, bsum = None, None
        for b, (mk, mb) in zip(bil, corners):
            wm = tower.mul(b, mk)
            mark = wm if mark is None else tower.add(mark, wm)
            bsum = tower.mul(wm, mb) if bsum is None else tower.mad(wm, mb, bsum)
        ramp = tower.sat(tower.mul(tower.sub(h, tower.div(bsum, tower.max(mark, 1e-6))), 1.0 / CB_SIDE_RAMP_M))
        tower.lines += [f"  %mod.sa.lf = select i1 %mod.ty.on, float "
                        f"{tower.mul(tower.mul(mark, ramp), sums[2] * CB_SIDE_AMBIENT)}, float 0.000000e+00"]
    edits = [(at, [ir.lines[at], *em.lines])]
    first = min(ir.defs[top] for top in sums[:2]) if sums else None
    for c, top in enumerate(sums[:2] if sums else ()):
        n = ir.defs[top]
        edits.append((n, [ir.lines[n], *(tower.lines if n == first else []),
                          f"  %mod.sa.v{c} = call float @dx.op.binary.f32(i32 35, float {top}, float %mod.sa.lf)"]))
        for i in ir.users(top):
            edits.append((i, [re.sub(rf"{re.escape(top)}\b", f"%mod.sa.v{c}", ir.lines[i])]))
    # ---- the optical thickness: thinner and with a softer base by type
    i = next(i for i, l in enumerate(ir.lines) if l == "  %mod.op.w = fmul fast float %mod.op.p, %mod.cok")
    edits.append((i, [
        "  %mod.op.w0 = fmul fast float %mod.op.p, %mod.cok",
        "  %mod.op.tg = call float @dx.op.tertiary.f32(i32 46, float %mod.ty.m, float %mod.ty.gk, float %mod.cog)",
        "  %mod.op.te = fmul fast float %mod.op.l, %mod.op.tg",
        "  %mod.op.tp = call float @dx.op.unary.f32(i32 21, float %mod.op.te)",
        "  %mod.op.tk = fmul fast float %mod.cok, %mod.ty.T",
        "  %mod.op.tw = fmul fast float %mod.op.tp, %mod.op.tk",
        f"  %mod.op.tf = call float @dx.op.binary.f32(i32 36, float %mod.op.w0, float {sigma})",
        "  %mod.op.tm = call float @dx.op.binary.f32(i32 35, float %mod.op.tw, float %mod.op.tf)",
        "  %mod.op.w = select i1 %mod.ty.on, float %mod.op.tm, float %mod.op.w0",
    ]))
    # ---- the view ramp's sharpening by type
    for prefix, old, new in (("  %mod.es0.kq = ", "%mod.cek", "%mod.ty.cek"),
                             (None, "select i1 %mod.ceoff, float %mod.es0.r,",
                              "select i1 %mod.ty.ceoff, float %mod.es0.r,")):
        q = [n for n, l in enumerate(ir.lines) if (l.startswith(prefix) if prefix else old in l)]
        need(len(q) == 1 and old in ir.lines[q[0]], f"the view ramp's sharpening: {len(q)} lines for {old}")
        edits.append((q[0], [ir.lines[q[0]].replace(old, new)]))
    # ---- the puffs: the view march's 8 km erosion octave (0.25 (n - 0.75), the first after the
    # lookup) and its 1 km octave (apply_cloud_detail's site 0), times the puff factor
    eight = None
    for n in range(at + 1, len(ir.lines)):
        m = re.match(r"  (%\d+) = fmul fast float (%\d+), 2\.500000e-01$", ir.lines[n])
        if m and m[2] in ir.binops and ir.binops[m[2]][0] == "fadd" and "-7.500000e-01" in ir.binops[m[2]][1:]:
            eight = (n, m[1], m[2])
            break
    need(eight is not None, "no 8 km erosion octave after the view march's volume lookup")
    n, name, arg = eight
    edits.append((n, [f"  %mod.ty.e8 = fmul fast float {arg}, 2.500000e-01",
                      f"  {name} = fmul fast float %mod.ty.e8, %mod.ty.pf"]))
    # ---- the 8 km octave's noise by type: n' = n + sum S w_x (n_x - n), n_x the same lookup at
    # M_x times its coordinates (TYPES_NOISE); n' feeds the octave and its density factor
    n1 = [o for o in ir.binops[arg][1:] if o != "-7.500000e-01"][0]
    m = re.match(rf"\s+{re.escape(n1)} = extractvalue %dx\.types\.ResRet\.f32 (%\d+), 0$", ir.lines[ir.defs[n1]])
    need(m, f"{n1}: the 8 km octave's noise is not a lookup's .x")
    look = re.match(rf"\s+{re.escape(m[1])} = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, "
                    r"%dx\.types\.Handle (\S+), %dx\.types\.Handle (\S+), float (\S+), float (\S+), float (\S+), "
                    r"float undef, i32 0, i32 0, i32 0, float (\S+)\)", ir.lines[ir.defs[m[1]]])
    need(look, f"{m[1]}: the 8 km octave's lookup isn't a 3D sampleLevel")
    handle, sampler, coords, lod = look[1], look[2], look.group(3, 4, 5), look[6]
    tn = Emitter("tn.")
    acc = None
    for c, mat, stretch in TYPES_NOISE:
        uvw = []
        for row in mat:
            v = None
            for k, coef in zip(coords, row):
                if coef and v is None:
                    v = k if coef == 1 else tn.mul(k, float(coef))
                elif coef:
                    v = tn.add(v, k) if coef == 1 else tn.mad(k, float(coef), v)
            uvw.append(v)
        res = tn.new(f"call %dx.types.ResRet.f32 @dx.op.sampleLevel.f32(i32 62, %dx.types.Handle {handle}, "
                     f"%dx.types.Handle {sampler}, float {uvw[0]}, float {uvw[1]}, float {uvw[2]}, float undef, "
                     f"i32 0, i32 0, i32 0, float {tn.add(lod, stretch)})")
        d = tn.sub(tn.new(f"extractvalue %dx.types.ResRet.f32 {res}, 0"), n1)
        acc = tn.mul(noise_w[c], d) if acc is None else tn.mad(noise_w[c], d, acc)
    tn.lines.append(f"  %mod.tn.n = select i1 %mod.ty.on, float {tn.add(n1, acc)}, float {n1}")
    edits.append((ir.defs[n1], [ir.lines[ir.defs[n1]], *tn.lines]))
    for i in ir.users(n1):
        edits.append((i, [re.sub(rf"{re.escape(n1)}(?![\w.])", "%mod.tn.n", ir.lines[i])]))
    one = [n for n, l in enumerate(ir.lines) if re.match(r"  %\d+ = select i1 %mod\.cbsoff, float %mod\.bd0\.xs, ", l)]
    need(len(one) <= 1, f"{len(one)} view-march 1 km octaves")
    if one:
        name = ir.def_name(one[0])
        need(one[0] > eight[0], "the 1 km octave comes before the 8 km one")
        edits.append((one[0], [ir.lines[one[0]].replace(f"{name} = ", "%mod.ty.e1 = ", 1),
                               f"  {name} = fmul fast float %mod.ty.e1, %mod.ty.pf1"]))
    # ---- the view march's cirrus band (MSFS's thin ice layer at User[9].x, +350 / -500 m, its
    # cover sat(t8.x) at the sample): over the storm cells' anvils, centred on their level and
    # covered as much as they are
    cirrus = find_cirrus(ir, at)
    if cirrus:
        for name, old, new in ((cirrus[0], "%mod.ci.a0", "select i1 %mod.ci.on, float %mod.ci.alt, float %mod.ci.a0"),
                               (cirrus[1], "%mod.ci.c0", "call float @dx.op.binary.f32(i32 35, float %mod.ci.c0, "
                                                         "float %mod.ci.cov)")):
            n = ir.defs[name]
            edits.append((n, [ir.lines[n].replace(f"{name} = ", f"{old} = ", 1), f"  {name} = {new}"]))
    # ---- the weights and what they set, before the branch to the erosion octaves (the lookup's block's, or
    # after the thin 2D layer's block, its own), with the test for where they can matter (guard_cloud_types
    # moves them behind it once the other patches are done)
    yes = block_of(ir, eight[0])
    terms = [n for n in range(at, eight[0]) if re.match(rf"\s+br i1 \S+, label {re.escape(yes)}, label ", ir.lines[n])]
    need(len(terms) == 1, f"{len(terms)} branches to the 8 km erosion octave's block {yes}")
    term = terms[0]
    edits.append((term, [*cloud_types_gate(ir, term, eight[0], cirrus), *wt.lines, *after, ir.lines[term]]))
    need(all(n > at for n, _ in edits[1:]), "the view-march lines come before the volume lookup")
    need(len({n for n, _ in edits}) == len(edits), "two edits of one line")
    for n, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[n:n + 1] = new_lines
    define = next(n for n, l in enumerate(ir.lines) if l.startswith("define void @"))
    ir.lines[define + 1:define + 1] = entry
    return (f"cloud types: grid at {TYPES_REGION:#x}, read at the volume lookup ({u}, {v}, {w}); "
            + (f"anvils' cirrus at {cirrus[0]}, {cirrus[1]}" if cirrus else "no cirrus band")
            + (f"; towers' sky light on {sums[0]}, {sums[1]}" if sums else "; no light volume"))


def block_of(ir: Ir, line: int) -> str:
    """The label of the block holding line (%0: the entry block)."""
    for j in range(line, -1, -1):
        if m := re.match(r"; <label>:(\d+)|([\w.]+):\s*$", ir.lines[j]):
            return "%" + (m[1] or m[2])
        if ir.lines[j].startswith("define "):
            return "%0"
    raise PatchError(f"line {line}: no block")


def cloud_types_gate(ir: Ir, term: int, octave: int, cirrus: tuple | None) -> list[str]:
    """Where a view-march step can feel the cloud types (%mod.tyg.on), for the end of the block that branches at
    line term to the erosion octaves (MSFS's test; their block holds line octave). The types act
    on those octaves, which run only where the coarse value S is above the test's lower bound lo, and on the edge
    ramp and the optical thickness, which reach the density only through the ramp's product (the test of
    apply_cloud_types checks this): the ramp sat(1.5 - 2^(EDGE_SLOPE x)) is 0 where its input
    x = 8000 D / max(floor, step) is at most log2(1.5) / EDGE_SLOPE, with D = S where the octaves don't run and
    the step is outside the cirrus band (in it max(S, the cirrus's)). So the gate:
    S > -max(-lo, c step), c that bound per metre of step with a quarter more, or the step within 100 m of the
    cirrus band, and the types on. Off it, D <= -c max(floor, step) (c floor <= -lo: checked), the ramp is 0."""
    m = re.match(r"\s+br i1 (%[\w.]+), label (%[\w.]+), label (%[\w.]+)$", ir.lines[term])
    need(m, f"line {term}: not a two-way branch")
    cond, yes, no = m[1], m[2], m[3]
    need(block_of(ir, octave) == yes, f"line {term}: not the branch to the 8 km erosion octave")
    a = re.match(rf"\s+{re.escape(cond)} = and i1 (\S+), (\S+)$", ir.lines[ir.defs[cond]])
    parts = [a[1], a[2]] if a else [cond]
    lows = [r for r in (re.match(rf"\s+{re.escape(q)} = fcmp fast ogt float (%[\w.]+), ([^%\s]+)$",
                                 ir.lines[ir.defs[q]]) for q in parts if q in ir.defs) if r]
    need(len(lows) == 1, f"{cond}: not (S > lo) and ...")
    s, lo = lows[0][1], literal_value(lows[0][2])
    need(lo < 0, f"{cond}: the erosion octaves' lower bound {lo} isn't below 0")
    head = block_of(ir, term)
    top = [i for i, l in enumerate(ir.lines) if re.match(rf"; <label>:{re.escape(no[1:])}\b", l)
           or l.rstrip() == f"{no[1:]}:"]
    need(len(top) == 1, f"no block {no}")
    passed, i = [], top[0] + 1
    while re.match(rf"\s+{V} = phi ", ir.lines[i]):
        if f"[ {s}, {head} ]" in ir.lines[i]:
            passed.append(ir.def_name(i))
        i += 1
    need(len(passed) == 1, f"{no}: {len(passed)} phis pass {s} on from {head}")
    edges = find_cloud_edges(ir)
    x, depth = edges["ramps"][0][0], edges["depth"]
    dist = [o for o in ir.binops[depth][1:] if o != "8.000000e+03"][0]
    den, step = view_march_step(ir, x)
    floor = max(literal_value(o) for o in re.findall(r"float ([-\d][^\s,)]*)", ir.lines[ir.defs[den]]))
    if dist != passed[0]:  # (the cirrus band's max with the octaves' result, or that result)
        ph = re.match(rf"\s+{re.escape(dist)} = phi float \[ (\S+), %[\w.]+ \], \[ (\S+), %[\w.]+ \]$",
                      ir.lines[ir.defs[dist]])
        need(ph and passed[0] in (ph[1], ph[2]), f"{dist}: the ramp's depth isn't {passed[0]} or a phi with it")
        other = ph[1] if ph[2] == passed[0] else ph[2]
        mx = re.match(rf"\s+{re.escape(other)} = call float @dx\.op\.binary\.f32\(i32 35, float (\S+), "
                      r"float (\S+)\)", ir.lines[ir.defs[other]])
        need(mx and passed[0] in (mx[1], mx[2]) and cirrus, f"{other}: not the cirrus band's max with {passed[0]}")
    c = 1.25 * math.log2(1.5) / -literal_value(EDGE_SLOPE) / 8000.0
    need(c * floor <= -lo, f"the ramp's floor {floor:g} m reaches below the erosion octaves' bound {lo:g}")
    need(ir.defs[s] < term and ir.defs[step] < term, f"{s} or {step} is defined after the lookup's block")
    lines = [
        f"  %mod.tyg.s = fmul fast float {step}, {f32(c)}",
        f"  %mod.tyg.t = call float @dx.op.binary.f32(i32 35, float %mod.tyg.s, float {f32(-lo)})",
        "  %mod.tyg.nt = fsub fast float -0.000000e+00, %mod.tyg.t",
        f"  %mod.tyg.near = fcmp fast ogt float {s}, %mod.tyg.nt",
    ]
    near = "%mod.tyg.near"
    if cirrus:
        alt0 = cirrus[0]
        r9 = ir.extracts[alt0][0]
        band = {b: n for n, (kind, a1, b1) in ir.binops.items() if kind == "fadd" and alt0 in (a1, b1)
                for b in (a1, b1) if b in ("-5.000000e+02", "3.500000e+02")}
        need(len(band) == 2, f"{alt0}: the cirrus band's bounds")
        hs = {re.match(rf"\s+{V} = fcmp fast \w+ float ({V}), {re.escape(band[k])}$", ir.lines[i])[1]
              for k in band for i in ir.users(band[k])
              if re.match(rf"\s+{V} = fcmp fast \w+ float ({V}), {re.escape(band[k])}$", ir.lines[i])}
        need(len(hs) == 1, f"the cirrus band's tests: heights {sorted(hs)}")
        hb = hs.pop()
        need(ir.defs[hb] < term, f"{hb}: the cirrus band's height is defined after the lookup's block")
        if ir.defs[r9] > term:  # (User[9] read after the block: read it here too)
            lines.append(re.sub(rf"^\s+{re.escape(r9)} = ", "  %mod.tyg.r9 = ", ir.lines[ir.defs[r9]]).split(";")[0]
                         .rstrip())
            r9 = "%mod.tyg.r9"
        lines += [
            f"  %mod.tyg.a0 = extractvalue %dx.types.CBufRet.f32 {r9}, 0",
            "  %mod.tyg.al = select i1 %mod.ci.on, float %mod.ci.alt, float %mod.tyg.a0",
            "  %mod.tyg.lo = fadd fast float %mod.tyg.al, -6.000000e+02",
            "  %mod.tyg.hi = fadd fast float %mod.tyg.al, 4.500000e+02",
            f"  %mod.tyg.ab = fcmp fast ogt float {hb}, %mod.tyg.lo",
            f"  %mod.tyg.be = fcmp fast olt float {hb}, %mod.tyg.hi",
            "  %mod.tyg.band = and i1 %mod.tyg.ab, %mod.tyg.be",
            "  %mod.tyg.any = or i1 %mod.tyg.near, %mod.tyg.band",
        ]
        near = "%mod.tyg.any"
    return lines + [f"  %mod.tyg.on = and i1 %mod.ty.on, {near}"]


def guard_cloud_types(ir: Ir) -> str:
    """The cloud types' weights (apply_cloud_types' run before the view march's branch to the erosion octaves)
    behind their gate %mod.tyg.on (cloud_types_gate): skipped in empty air, where the march takes most of its
    steps, the values as without types there (2026-11-13). Last of the cloud patches: it splits the block, which
    the others' finders don't expect."""
    ir.reindex()
    run = [i for i, l in enumerate(ir.lines)
           if re.match(r"\s+%mod\.(?:tyw\d+|ty\.(?:pfm|pf|pf1m|pf1|T|m|ct|ce|nw)) = ", l)]
    need(run and run[-1] - run[0] + 1 == len(run), "the cloud types' weights aren't one run")
    rest = "\n".join(ir.lines[:run[0]] + ir.lines[run[-1] + 1:])
    plain = {"%mod.ty.T": "1.000000e+00", "%mod.ty.m": "0.000000e+00", "%mod.ty.ce": "%mod.ce",
             "%mod.ty.pf": "1.000000e+00", "%mod.ty.pf1": "1.000000e+00"}
    plain = {n: x for n, x in plain.items() if re.search(rf"{re.escape(n)}(?![\w.])", rest)}
    guard_run(ir, run[0], run[-1] + 1, "%mod.tyg.on", "tyw", plain, keep=True)
    return "cloud types skipped in empty air"


def guard_cloud_storms(ir: Ir) -> str:
    """The storm cells' data in the view march behind the thunderstorms on (DebugCapture bit 8 clear, C32 > 0;
    off in the shipped defaults) and the types on (%mod.st.on), as the generator writes their anvils' cover and
    towers' marks as 0 without storms (apply_cb_towers: %mod.cb.ccov, %mod.cb.mark) (2026-11-19):
      - the anvils (apply_cloud_types: two buffer reads at every step, in empty air too): %mod.ci.cov and
        %mod.ci.alt come out 0 (%mod.ci.on, outside, is then false);
      - the towers' marks (tyt: two buffer reads per step in cloud): %mod.sa.lf comes out 0.
    Before guard_cloud_types; the anvils' run ends before %mod.ci.on (an i1, which the join can't give)."""
    ir.reindex()
    adds = [i for i, l in enumerate(ir.lines) if re.match(rf"\s+%mod\.tys\d+ = add i32 %mod\.tys\d+, {ANVIL_REGION}$", l)]
    need(len(adds) == 1, f"{len(adds)} anvil addresses in the view march")
    start = adds[0] - 1
    need(re.match(r"\s+%mod\.tys\d+ = shl i32 \S+, 3$", ir.lines[start]), "the anvils' address doesn't start the run")
    alt = [i for i, l in enumerate(ir.lines) if l.startswith("  %mod.ci.alt = ")]
    need(len(alt) == 1 and alt[0] > start and ir.lines[alt[0] + 1].startswith("  %mod.ci.on = "),
         "the anvils' run doesn't end in %mod.ci.alt, %mod.ci.on")
    cond = [f"  %mod.st.b = and i32 %mod.ty.flags, {DEBUG_STORMS_OFF}",
            "  %mod.st.off = icmp ne i32 %mod.st.b, 0",
            "  %mod.st.on0 = xor i1 %mod.st.off, true",
            "  %mod.st.on = and i1 %mod.ty.on, %mod.st.on0"]
    ir.lines[start:start] = cond
    guard_run(ir, start + len(cond), alt[0] + len(cond) + 1, "%mod.st.on", "an", keep=True)
    ir.reindex()
    run = [i for i, l in enumerate(ir.lines) if re.match(r"\s+%mod\.(?:tyt\d+|sa\.lf) = ", l)]
    if not run:  # (variants without the light volume's sums: no towers' sky light)
        return "the storm cells' anvils read only with thunderstorms on"
    need(run[-1] - run[0] + 1 == len(run) and ir.lines[run[-1]].startswith("  %mod.sa.lf = "),
         "the towers' marks aren't one run ending in %mod.sa.lf")
    guard_run(ir, run[0], run[-1] + 1, "%mod.st.on", "tyt", keep=True)
    return "the storm cells' anvils and towers read only with thunderstorms on"


def guard_cloud_types_noise(ir: Ir) -> str:
    """The 8 km octave's lookups by type (apply_cloud_types' %mod.tn. run: TYPES_NOISE, two texture reads per step
    of the view march's erosion octaves) behind the types on and some of those types in the cell (%mod.ty.nw > 0):
    elsewhere their weights are 0 and %mod.tn.n is the octave's own noise, as it was there anyway (2026-11-17).
    Before guard_cloud_types: using %mod.ty.nw here has its join give it (0 off its gate)."""
    ir.reindex()
    sel = [i for i, l in enumerate(ir.lines) if l.startswith("  %mod.tn.n = select i1 %mod.ty.on, float ")]
    need(len(sel) == 1, f"{len(sel)} lines give %mod.tn.n")
    m = re.match(r"  %mod\.tn\.n = select i1 %mod\.ty\.on, float (\S+), float (\S+)$", ir.lines[sel[0]])
    typed, n1 = m[1], m[2]
    run = [i for i, l in enumerate(ir.lines) if re.match(r"\s+%mod\.tn\.\d+ = ", l)]
    need(run and run[-1] - run[0] + 1 == len(run) and run[-1] + 1 == sel[0],
         "the lookups by type aren't one run before %mod.tn.n")
    ir.lines[run[0]:run[0]] = ["  %mod.tng.any = fcmp fast ogt float %mod.ty.nw, 0.000000e+00",
                               "  %mod.tng.on = and i1 %mod.ty.on, %mod.tng.any"]
    guard_run(ir, run[0] + 2, run[-1] + 3, "%mod.tng.on", "tn", {typed: n1}, keep=True)
    return "the 8 km octave's lookups by type only where those types are"


def guard_cloud_detail(ir: Ir) -> str:
    """The finer octave (apply_cloud_detail's %mod.fo. lookup and blend: one texture read per view-march step of
    the erosion octaves) behind C30 on: off, the default, it's skipped instead of blended away (2026-11-17)."""
    ir.reindex()
    run = [i for i, l in enumerate(ir.lines) if re.match(r"\s+%mod\.fo\.(?:u|v|w|lod|n|nx|d|k|s3) = ", l)]
    if not run:  # (variants without the 1 km octave)
        return "no finer octave"
    need(run[-1] - run[0] + 1 == len(run), "the finer octave isn't one run")
    ir.lines[run[0]:run[0]] = ["  %mod.fo.on = xor i1 %mod.cfooff, true"]
    guard_run(ir, run[0] + 1, run[-1] + 2, "%mod.fo.on", "fo", {"%mod.fo.s3": "%mod.fo.s2"}, keep=True)
    return "the finer octave skipped while off"


def find_light_volume_sums(ir: Ir) -> tuple[str, str, int] | None:
    """The view march's light-volume lookup (ch_cloudLightMap's volume: 8 taps
    summed per channel, or one in 20 cheaper variants): the sums of its .y
    (the ambient's visibility above) and .z (below) and the number of taps,
    found from the sun visibility's d = (1 - V) / V with V the .x (0.125
    times the sum of the same taps'). None if there is none."""
    ext_re = re.compile(r"\s+(%\d+) = extractvalue %dx\.types\.ResRet\.f32 (%\d+), (\d)$")
    ext = {}
    for line in ir.lines:
        if m := ext_re.match(line):
            ext[m[1]] = (m[2], int(m[3]))

    def leaves(v, out):
        if v in ext:
            out.append(ext[v])
        elif v in ir.binops and ir.binops[v][0] == "fadd":
            for op in ir.binops[v][1:]:
                if not leaves(op, out):
                    return False
        else:
            return False
        return True
    found = []
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fdiv" or ir.binops.get(a) != ("fsub", "1.000000e+00", b):
            continue
        if ext.get(b, (None, -1))[1] == 0:  # (one tap)
            tops = [[v for v, rc in ext.items() if rc == (ext[b][0], c)] for c in (1, 2)]
            need(all(len(t) == 1 for t in tops), f"{name}: the light volume's .y and .z: {tops}")
            found.append((tops[0][0], tops[1][0], 1))
            continue
        if b not in ir.binops or ir.binops[b][0] != "fmul" or "1.250000e-01" not in ir.binops[b][1:]:
            continue
        taps = []
        if not leaves([op for op in ir.binops[b][1:] if op != "1.250000e-01"][0], taps) or len(taps) != 8 or \
                any(c != 0 for _, c in taps):
            continue
        res = sorted(r for r, _ in taps)
        tops = []
        for c in (1, 2):
            tops += [v for v, (k, *_) in ir.binops.items() if k == "fadd" and (got := []) is not None
                     and leaves(v, got) and sorted(got) == sorted((r, c) for r in res)]
        need(len(tops) == 2, f"{name}: {len(tops)} sums of the light volume's .y and .z")
        found.append((*tops, 8))
    need(len(found) <= 1, f"{len(found)} light-volume lookups")
    return found[0] if found else None


def find_ap_depth(ir: Ir) -> str:
    """The sample's distance (m) the cloud renderer looks the camera volume up
    at: the numerator of depth / Global[10].y (the AP range)."""
    glob = {h for h, (_, size) in ir.cbs.items() if size == 4800}
    ranges = {v for v, (load, comp) in ir.extracts.items()
              if comp == 1 and load in ir.loads and ir.loads[load][0] in glob and ir.loads[load][1] == 10}
    divs = [a for n, (k, a, b) in ir.binops.items() if k == "fdiv" and b in ranges]
    need(len(divs) == 1, f"{len(divs)} divisions by the AP range")
    return divs[0]


GLORY_WAVELENGTHS = (0.68, 0.55, 0.44)  # um, as AEROSOL_SPECTRAL_LOG2
# J0^2 + J2^2 (the glory of unpolarised light), averaged over droplet sizes:
# (1 + D (1 - exp(-m z^2)) sin(2z + phase)) / (pi z / 2 + exp(-k z)),
# D = exp(-2 (spread z)^2). Fitted jointly for spreads 0-0.25: within 0.045
# of the size-averaged Bessel pattern (centre 1, first ring 0.31-0.36 at z ~3.4).
GLORY_FIT_K, GLORY_FIT_M, GLORY_FIT_PHASE = 1.7613, 0.1597, 0.6384


def glory_lines(cos: str, channels, strength: str = "%mod.cgl") -> list[str]:
    """Per pixel: the glory's phase per channel, %mod.gl.p<c> (apply_cloud_shape),
    scaled by `strength` (0.1 C0 C9, times the sunlight at the camera)."""
    lines = [
        f"  %mod.gl.h0 = fadd fast float {cos}, 1.000000e+00",
        "  %mod.gl.h1 = call float @dx.op.binary.f32(i32 35, float %mod.gl.h0, float 0.000000e+00)",
        "  %mod.gl.h2 = fmul fast float %mod.gl.h1, 2.000000e+00",
        "  %mod.gl.g = call float @dx.op.unary.f32(i32 24, float %mod.gl.h2)",  # angle from the antisolar point
    ]
    for c in channels:
        q = f"%mod.gl.{c}"
        lines += [
            f"  {q}z = fmul fast float %mod.gl.g, %mod.cgx{c}",
            f"  {q}zz = call float @dx.op.tertiary.f32(i32 46, float {q}z, float 2.000000e+00, "
            f"float {f32(GLORY_FIT_PHASE)})",
            f"  {q}sn = call float @dx.op.unary.f32(i32 13, float {q}zz)",
            f"  {q}z2 = fmul fast float {q}z, {q}z",
            f"  {q}hx = fmul fast float {q}z2, {f32(-GLORY_FIT_M * LOG2E_F)}",
            f"  {q}he = call float @dx.op.unary.f32(i32 21, float {q}hx)",
            f"  {q}h = fsub fast float 1.000000e+00, {q}he",
            f"  {q}sz = fmul fast float {q}z, %mod.cgs",
            f"  {q}sq = fmul fast float {q}sz, {q}sz",
            f"  {q}dx = fmul fast float {q}sq, {f32(-2.0 * LOG2E_F)}",
            f"  {q}dd = call float @dx.op.unary.f32(i32 21, float {q}dx)",
            f"  {q}dh = fmul fast float {q}dd, {q}h",
            f"  {q}n = call float @dx.op.tertiary.f32(i32 46, float {q}dh, float {q}sn, float 1.000000e+00)",
            f"  {q}ex = fmul fast float {q}z, {f32(-GLORY_FIT_K * LOG2E_F)}",
            f"  {q}e3 = call float @dx.op.unary.f32(i32 21, float {q}ex)",
            f"  {q}den = call float @dx.op.tertiary.f32(i32 46, float {q}z, float {f32(math.pi / 2)}, float {q}e3)",
            f"  {q}G = fdiv fast float {q}n, {q}den",
            f"  %mod.gl.p{c} = fmul fast float {q}G, {strength}",
        ]
    return lines


# The aircraft's shadow (C12-C15). Silhouette in body axes (forward a, right b),
# as multiples of the length Lf = 0.95 * span (a) or the span s (b), with the
# eye (camera) 0.35 Lf ahead of the centre: (a0, b0, a1, b1, radius, radius unit).
SHADOW_LENGTH_PER_SPAN = 0.95
SHADOW_EYE_AHEAD = 0.35
SHADOW_CAPSULES = (
    ((0.5, 0.0), (-0.5, 0.0), 0.05, "L"),                       # fuselage
    ((0.05, 0.0), (0.05, -0.5), 0.045, "S", -0.125),            # left wing, tip swept back 0.125 s
    ((0.05, 0.0), (0.05, 0.5), 0.045, "S", -0.125),             # right wing
    ((-0.42, 0.0), (-0.42, -0.18), 0.03, "S", -0.06),           # left tailplane
    ((-0.42, 0.0), (-0.42, 0.18), 0.03, "S", -0.06),            # right tailplane
)
SUN_DIAMETER_TAN = 0.00925  # tan(0.53 deg): penumbra width per metre behind the aircraft
# Approximate cloud march step at distance t (m), for the shadow's smear within one step.
CLOUD_STEP_MIN_M, CLOUD_STEP_PER_M = 20.0, 0.008


def shadow_capsules(span: float):
    """The silhouette's capsules in body axes (m, eye at the origin):
    [((a0, b0), (a1, b1), radius)]. For the numpy reference in the tests."""
    lf = SHADOW_LENGTH_PER_SPAN * span
    out = []
    for cap in SHADOW_CAPSULES:
        (a0, b0), (a1, b1), r, unit = cap[:4]
        sweep = cap[4] if len(cap) > 4 else 0.0
        out.append((((a0 - SHADOW_EYE_AHEAD) * lf, b0 * span),
                    ((a1 - SHADOW_EYE_AHEAD) * lf + sweep * span, b1 * span),
                    r * (lf if unit == "L" else span)))
    return out


def shadow_pixel_lines(em: Emitter, dirs, light) -> dict:
    """Per pixel: the shadow plane (perpendicular to the sun), the silhouette's
    capsules projected into it and the view ray's offset per metre. The
    aircraft's forward axis is the sun's horizontal direction turned clockwise
    (seen from above) by C13 = heading - sun azimuth; the world is right-handed
    with y up, so from a horizontal v, v x up is 90 deg clockwise. Bank C14 (right wing down positive) tilts the right axis."""
    l0, l1, l2 = light
    hl = em.sqrt(em.max(em.mad(l2, l2, em.mul(l0, l0)), 1e-8))
    s0, s2 = em.div(l0, hl), em.div(l2, hl)                        # sun's horizontal direction
    f0 = em.sub(em.mul(s0, "%mod.cshcd"), em.mul(s2, "%mod.cshsd"))  # S cosD + (S x up) sinD
    f2 = em.mad(s0, "%mod.cshsd", em.mul(s2, "%mod.cshcd"))
    r0 = em.mul(em.sub(0.0, f2), "%mod.cshcb")                      # (F x up) cosB - up sinB
    r1 = em.sub(0.0, "%mod.cshsb")
    r2 = em.mul(f0, "%mod.cshcb")
    fl = em.mad(f2, l2, em.mul(f0, l0))
    p = [em.sub(f0, em.mul(fl, l0)), em.sub(0.0, em.mul(fl, l1)), em.sub(f2, em.mul(fl, l2))]
    pn = em.div(1.0, em.sqrt(em.max(em.mad(p[2], p[2], em.mad(p[1], p[1], em.mul(p[0], p[0]))), 1e-8)))
    e1 = [em.mul(x, pn) for x in p]
    e2 = [em.sub(em.mul(l1, e1[2]), em.mul(l2, e1[1])),
          em.sub(em.mul(l2, e1[0]), em.mul(l0, e1[2])),
          em.sub(em.mul(l0, e1[1]), em.mul(l1, e1[0]))]

    def dot(a, b):
        return em.mad(a[2], b[2], em.mad(a[1], b[1], em.mul(a[0], b[0])))
    right = [r0, r1, r2]
    F2 = (em.mad(f2, e1[2], em.mul(f0, e1[0])), em.mad(f2, e2[2], em.mul(f0, e2[0])))
    R2 = (dot(right, e1), dot(right, e2))
    caps = []
    for i, ((a0, b0), (a1, b1), r, unit, *sweep) in enumerate(SHADOW_CAPSULES):
        def point(a, b, sw=0.0):
            # (a - eye) Lf + sw span along, b span across, in body axes -> plane
            along = em.mul("%mod.cshlf", a - SHADOW_EYE_AHEAD)
            if sw:
                along = em.mad("%mod.cshspan", sw, along)
            side = em.mul("%mod.cshspan", b)
            return (em.mad(along, F2[0], em.mul(side, R2[0])), em.mad(along, F2[1], em.mul(side, R2[1])))
        A = point(a0, b0)
        B = point(a1, b1, sweep[0] if sweep else 0.0)
        D = (em.sub(B[0], A[0]), em.sub(B[1], A[1]))
        inv = em.div(1.0, em.max(em.mad(D[1], D[1], em.mul(D[0], D[0])), 1e-6))
        # (from the sun's direction and the cloud constants only: the same in every thread. The march uses them at
        # every step, so as scalars on AMD; 2026-11-19 RGA, RDNA 3: 6-17 vector registers fewer)
        A, D, inv = tuple(map(em.uniform, A)), tuple(map(em.uniform, D)), em.uniform(inv)
        caps.append((A, D, inv, f"%mod.cshr{i}"))  # (r in lengths or spans: a cloud constant)
    return {"e1": e1, "e2": e2, "caps": caps}


SIL_LOOKUP_LEVELS = 5  # the cloud lookup's coarsest level (level 6 is mostly its zero ring)
SIL_FRESH_FRAMES = 2   # the window counts as current up to this many frames old


def light_volume_at_camera(ir: Ir, ms: dict, before: int) -> tuple[list[str], str]:
    """The sun's visibility V at the camera from MSFS's cloud light volume,
    for the glory and the aircraft's shadow. V's chain is copied with the
    march distance set to 0 and the position at the march's start (the
    camera); it is found from the soft transmittance that feeds the sun
    visibility s. Returns (lines, V, substitutions); every value reused from
    the shader must be defined before line `before` (the per-pixel block)."""
    # the soft transmittance that feeds s (through the phi after its branch)
    reach, todo = set(), [ms["s"]]
    while todo:
        v = todo.pop()
        if v in reach or not re.fullmatch(r"%\d+", v) or v not in ir.defs:
            continue
        reach.add(v)
        rhs = re.sub(r"\s+;.*$", "", ir.lines[ir.defs[v]].split(" = ", 1)[1])
        todo += re.findall(r"%\d+\b", rhs)
    xs = [x for x, _ in ms["softs"] if x in reach]
    need(len(xs) == 1, f"{len(xs)} soft transmittances feed the sun visibility")
    x = xs[0]
    need(x in ir.binops and ir.binops[x][0] == "fdiv", f"{x}: d is not (1 - V) / V")
    num, vis = ir.binops[x][1:]
    need(num in ir.binops and ir.binops[num][:2] == ("fsub", "1.000000e+00") and ir.binops[num][2] == vis,
         f"{x}: d is not (1 - V) / V")

    # the march's loop phis in V's chain: the three position components and the distance
    phi_re = re.compile(r"\s+(%\d+) = phi float (.*)$")
    loop, outer, seen, todo = {}, set(), set(), [vis]
    while todo:
        v = todo.pop()
        if v in seen or not re.fullmatch(r"%\d+", v) or v not in ir.defs:
            continue
        seen.add(v)
        line = re.sub(r"\s+;.*$", "", ir.lines[ir.defs[v]])
        if m := phi_re.match(line):
            incoming = re.findall(r"\[ (\S+), (%\d+) \]", m[2])
            inits = [val for val, _ in incoming if re.fullmatch(r"%\d+", val) and ir.defs[val] < ir.defs[v]]
            later = [val for val, _ in incoming if re.fullmatch(r"%\d+", val) and ir.defs[val] > ir.defs[v]]
            if later:
                need(len(inits) == 1, f"{v}: a loop phi without one initial value")
                loop[v] = inits[0]
            else:
                outer.add(v)
            continue
        todo += re.findall(r"%\d+\b", line.split(" = ", 1)[1])
    subst, starts = {}, {}
    for phi, init in loop.items():
        if init in ir.binops and ir.binops[init][0] == "fadd":
            for a, b in (ir.binops[init][1:], ir.binops[init][2:0:-1]):
                if a in ir.binops and ir.binops[a][0] == "fmul":
                    subst[phi] = b               # position component: its base, the camera
                    starts[phi] = ir.binops[a][1:]
                    break
    t0s = {op for ops in starts.values() for op in ops}
    for phi, init in loop.items():
        if phi not in subst:
            need(init in t0s, f"{phi}: a march phi that is neither the position nor the distance")
            subst[phi] = "0.000000e+00"         # the distance along the ray
    need(sum(1 for p in loop if subst[p] != "0.000000e+00") == 3, "no 3-component march position")
    for phi in outer:
        subst[phi] = phi
    for keep in [v for v in subst.values() if re.fullmatch(r"%\d+", v)]:
        need(ir.defs[keep] < before, f"{keep}: defined after the per-pixel block")
    lines, memo = [], {}
    value = clone_chain(ir, vis, subst, "lv.", lines, memo)
    return lines, value, subst


def shadow_map_pixel_lines(em: Emitter, dirs) -> dict:
    """Per pixel: the live window's header (SIL_REGION), read through the
    debug buffer (u0 space50) with DebugCapture bit 4 set; ok when its flag
    was written within the last SIL_FRESH_FRAMES frames (the aircraft is in
    the sun's shadow map: Raytraced Shadows off), else the capsules stand in.
    The view ray's step through the window per metre (du, dv; level-0 cells)."""
    uh = em.new("call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
    u = em.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {uh}, "
               "%dx.types.ResourceProperties { i32 4107, i32 0 })")
    r0 = em.new("call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)")
    f0 = em.new(f"extractvalue %dx.types.CBufRet.f32 {r0}, 0")
    flags = em.new(f"bitcast float {f0} to i32")
    on = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, 16')}, 0")
    frame = em.new(f"lshr i32 {flags}, 16")
    base = em.new(f"select i1 {on}, i32 {SIL_REGION}, i32 0")

    def load(off):
        addr = em.new(f"add i32 {base}, {off}")
        return em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, "
                      f"i32 {addr}, i32 undef, i8 15, i32 4)")
    h0, h1, h2, h5 = load(0), load(16), load(32), load(80)

    def comp(h, k):
        return em.new(f"extractvalue %dx.types.ResRet.f32 {h}, {k}")
    flag = em.new(f"bitcast float {comp(h0, 0)} to i32")
    c0 = comp(h0, 1)
    fbit = em.new(f"and i32 {flag}, 65536")
    fset = em.new(f"icmp ne i32 {fbit}, 0")
    written = em.new(f"and i32 {flag}, 65535")
    age = em.new(f"and i32 {em.new(f'sub i32 {frame}, {written}')}, 65535")
    fresh = em.new(f"icmp ule i32 {age}, {SIL_FRESH_FRAMES}")
    usable = em.new(f"and i1 {fresh}, {em.cmp('ogt', c0, 0.0)}")
    # (named: at night the window, in the sun's frame, gives way to the capsules along the moon, apply_cloud_moon)
    ok = "%mod.shm.ok"
    em.lines.append(f"  {ok} = and i1 {em.new(f'and i1 {on}, {fset}')}, {usable}")
    U = [comp(h1, k) for k in range(4)]
    V = [comp(h2, k) for k in range(4)]
    du = em.mad(U[2], dirs[2], em.mad(U[1], dirs[1], em.mul(U[0], dirs[0])))
    dv = em.mad(V[2], dirs[2], em.mad(V[1], dirs[1], em.mul(V[0], dirs[0])))
    ic0 = em.div(1.0, em.max(c0, 1e-6))
    # the direct sunlight at the camera (MSFS's cloud-layer shadow), from a
    # header written within the last frames, else 1: the glory and the
    # aircraft's shadow both need the sun on the aircraft
    hframe = em.new(f"bitcast float {comp(h5, 1)} to i32")
    hset = em.new(f"icmp ne i32 {em.new(f'and i32 {hframe}, 65536')}, 0")
    hwritten = em.new(f"and i32 {hframe}, 65535")
    hage = em.new(f"and i32 {em.new(f'sub i32 {frame}, {hwritten}')}, 65535")
    hfresh = em.new(f"and i1 {em.new(f'and i1 {on}, {hset}')}, {em.new(f'icmp ule i32 {hage}, {SIL_FRESH_FRAMES}')}")
    # (named: at night that header, the sun's terrain shadow at the camera, counts as 1, apply_cloud_moon)
    vcam = "%mod.shm.vc"
    em.lines.append(f"  {vcam} = select i1 {hfresh}, float {em.sat(comp(h5, 0))}, float 1.000000e+00")
    # the shadow is on with C12 > 0 and either the capsules (cockpit, span) or the window
    stale = em.new(f"xor i1 {ok}, true")
    off = em.new(f"or i1 %mod.cshoff0, {em.new(f'and i1 %mod.cshoff1, {stale}')}")
    return {"u": u, "base": base, "ok": ok, "du": du, "dv": dv, "x0": U[3], "y0": V[3], "ic0": ic0, "off": off,
            "vcam": vcam}


def shadow_map_sample_lines(em: Emitter, mp: dict, t: str, ipw: str) -> str:
    """Per sample at distance t: the window's coverage at the sample's spot,
    box-filtered to the penumbra width 1 / ipw: trilinear between the two
    pyramid levels around it (each bilinear, clamped into the window, whose
    outer ring is 0), dimmed by (cell / pw)^2 beyond the coarsest level."""
    x = em.mad(t, mp["du"], mp["x0"])
    y = em.mad(t, mp["dv"], mp["y0"])
    pwc = em.div(mp["ic0"], ipw)                      # penumbra width in level-0 cells
    lmax = float(SIL_LOOKUP_LEVELS)
    lf = em.min(em.max(em.unary(23, em.max(pwc, 1e-3)), 0.0), lmax)
    l0 = em.unary(27, lf)
    wl = em.sub(lf, l0)
    l1 = em.min(em.add(l0, 1.0), lmax)

    def bilinear(lv):
        sc = em.unary(21, em.sub(0.0, lv))
        nm1 = em.sub(em.mul(sc, float(SIL_N0)), 1.0)
        n = em.add(nm1, 1.0)
        xl, yl = em.mad(x, sc, -0.5), em.mad(y, sc, -0.5)
        fx, fy = em.unary(27, xl), em.unary(27, yl)
        ax, ay = em.sub(xl, fx), em.sub(yl, fy)
        off = float(SIL_OFFSETS[0])
        for L in range(1, SIL_LOOKUP_LEVELS + 1):
            off = em.select(em.cmp("oeq", lv, float(L)), float(SIL_OFFSETS[L]), off)
        vals = []
        for dy in (0.0, 1.0):
            for dx in (0.0, 1.0):
                cx = em.min(em.max(em.add(fx, dx), 0.0), nm1)
                cy = em.min(em.max(em.add(fy, dy), 0.0), nm1)
                byte = em.mad(em.mad(cy, n, cx), 4.0, off)
                addr = em.new(f"add i32 {mp['base']}, {em.new(f'fptosi float {byte} to i32')}")
                ld = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {mp['u']}, "
                            f"i32 {addr}, i32 undef, i8 1, i32 4)")
                vals.append(em.new(f"extractvalue %dx.types.ResRet.f32 {ld}, 0"))
        top = em.mad(em.sub(vals[1], vals[0]), ax, vals[0])
        bottom = em.mad(em.sub(vals[3], vals[2]), ax, vals[2])
        return em.mad(em.sub(bottom, top), ay, top)
    c0v, c1v = bilinear(l0), bilinear(l1)
    cov = em.mad(em.sub(c1v, c0v), wl, c0v)
    big = em.max(em.mul(pwc, 1.0 / 2 ** SIL_LOOKUP_LEVELS), 1.0)
    return em.div(cov, em.mul(big, big))


def shadow_sample_lines(em: Emitter, pix: dict, cos: str, dirs, light, t: str, s: str, mp: dict = None) -> str:
    """Per sample at distance t (m) along the view ray: the sun term's factor
    1 - C12 * occlusion * s^2. The sample is t * dir from the camera (the
    aircraft); its offset from the shadow axis is t * (dir - cos L), its
    distance behind the aircraft along the sunlight -t cos. Occlusion per
    capsule sat((r - d) / pw + 0.5) * sat(2.5 r / pw), the max over the
    capsules, with pw the larger of
      - the penumbra, 0.00925 * behind (the sun's 0.53 deg), and
      - how far the footprint moves within one march step, about
        (CLOUD_STEP_MIN_M + CLOUD_STEP_PER_M t) * sin(angle from the antisolar
        point): sub-metre on
        the glory, but near the camera inside a cloud it merges the steps'
        separate silhouettes into one soft shadow tunnel.
    s^2 weights the shadow by direct sunlight (s = the sample's saturated sun
    visibility): 1 at a sunlit cloud surface, where the beam the aircraft blocks is what
    lights the cloud, and small inside one, where scattered light fills the
    shadow in."""
    w = [em.sub(dirs[k], em.mul(cos, light[k])) for k in range(3)]
    e1, e2 = pix["e1"], pix["e2"]
    w1 = em.mad(w[2], e1[2], em.mad(w[1], e1[1], em.mul(w[0], e1[0])))
    w2 = em.mad(w[2], e2[2], em.mad(w[1], e2[1], em.mul(w[0], e2[0])))
    q1, q2 = em.mul(t, w1), em.mul(t, w2)
    behind = em.mul(em.sub(0.0, t), cos)
    sin_off = em.sqrt(em.max(em.sub(1.0, em.mul(cos, cos)), 0.0))
    smear = em.mul(em.mad(t, CLOUD_STEP_PER_M, CLOUD_STEP_MIN_M), sin_off)
    ipw = em.div(1.0, em.max(em.max(em.mul(behind, SUN_DIAMETER_TAN), smear), 0.05))
    occ = None
    for A, D, inv, radius in pix["caps"]:
        dx, dy = em.sub(q1, A[0]), em.sub(q2, A[1])
        h = em.sat(em.mul(em.mad(dy, D[1], em.mul(dx, D[0])), inv))
        ex, ey = em.sub(dx, em.mul(h, D[0])), em.sub(dy, em.mul(h, D[1]))
        d = em.sqrt(em.mad(ey, ey, em.mul(ex, ex)))
        o = em.mul(em.sat(em.mad(em.sub(radius, d), ipw, 0.5)), em.sat(em.mul(em.mul(radius, ipw), 2.5)))
        occ = o if occ is None else em.max(occ, o)
    if mp is not None:
        # the aircraft's real outline from the sun's shadow map, when this frame's window holds it
        occ = em.select(mp["ok"], shadow_map_sample_lines(em, mp, t, ipw), occ)
    occ = em.mul(em.select(em.cmp("ogt", behind, 0.0), occ, 0.0), em.mul(s, s))
    if mp is not None:
        occ = em.mul(occ, mp["vcam"])
    return em.new(f"call float @dx.op.tertiary.f32(i32 46, float {em.sub(0.0, occ)}, float %mod.cshs, "
                  f"float 1.000000e+00)")


SHADOW_REACH_PAD = (1.01, 0.1)  # the capsules' reach R, padded: R * 1.01 + 0.1 m (rounding in d, far away)


def shadow_reach_pixel_lines(em: Emitter, pix: dict, cos: str, dirs, light) -> dict:
    """Per pixel, for the shadow's gate (shadow_reach_sample_lines): the view ray's offset from the
    shadow axis per metre, |w| in the shadow plane (w = dir - cos L, as shadow_sample_lines' q = t w);
    the capsules' reach R, the farthest end of any capsule from the axis plus its radius (padded,
    SHADOW_REACH_PAD); and half the penumbra width per metre, sun (behind) and smear (as ipw's)."""
    w = [em.sub(dirs[k], em.mul(cos, light[k])) for k in range(3)]
    e1, e2 = pix["e1"], pix["e2"]
    w1 = em.mad(w[2], e1[2], em.mad(w[1], e1[1], em.mul(w[0], e1[0])))
    w2 = em.mad(w[2], e2[2], em.mad(w[1], e2[1], em.mul(w[0], e2[0])))
    wn = em.sqrt(em.mad(w2, w2, em.mul(w1, w1)))
    sin_off = em.sqrt(em.max(em.sub(1.0, em.mul(cos, cos)), 0.0))
    reach = None
    for A, D, _, radius in pix["caps"]:
        B = (em.add(A[0], D[0]), em.add(A[1], D[1]))
        far = em.sqrt(em.max(em.mad(A[1], A[1], em.mul(A[0], A[0])), em.mad(B[1], B[1], em.mul(B[0], B[0]))))
        r = em.add(far, radius)
        reach = r if reach is None else em.max(reach, r)
    return {"wn": wn, "R": em.uniform(em.mad(reach, SHADOW_REACH_PAD[0], SHADOW_REACH_PAD[1])),  # (as the capsules')
            "pen": em.mul(cos, -0.5 * SUN_DIAMETER_TAN),
            "sa": em.mul(sin_off, 0.5 * CLOUD_STEP_PER_M), "sb": em.mul(sin_off, 0.5 * CLOUD_STEP_MIN_M)}


def shadow_reach_sample_lines(em: Emitter, rc: dict, mp: dict, cos: str, t: str) -> str:
    """Per sample at distance t: %mod.shg.on, whether the aircraft's shadow can fall on it (the
    shadow on, the sample behind the aircraft, down-sun, and near its shadow); guard_cloud_shadow
    skips the shadow's lines elsewhere, where %mod.sh.f is 1 anyway. Near:
    - the live window: the spot (x, y) in level-0 cells inside it, 0 < x, y < SIL_N0: every
      level's outer ring is 0, and its bilinear taps reach in from x >= 2^(L-1) only;
    - the capsules: t |w| - pw / 2 < R. Each capsule's d >= t |w| - (its farther end), so beyond
      that sat((r - d) / pw + 0.5) is 0 for all of them."""
    qn = em.mul(t, rc["wn"])
    half_pw = em.max(em.max(em.mul(t, rc["pen"]), em.mad(t, rc["sa"], rc["sb"])), 0.025)
    caps = em.cmp("olt", em.sub(qn, half_pw), rc["R"])
    x = em.mad(t, mp["du"], mp["x0"])
    y = em.mad(t, mp["dv"], mp["y0"])
    n0 = float(SIL_N0)

    def both(a, b):
        return em.new(f"and i1 {a}, {b}")
    inside = both(both(em.cmp("ogt", x, 0.0), em.cmp("olt", x, n0)), both(em.cmp("ogt", y, 0.0), em.cmp("olt", y, n0)))
    ok, off = mp["ok"], mp["off"]
    near = em.new(f"or i1 {both(ok, inside)}, {both(em.new(f'xor i1 {ok}, true'), caps)}")
    behind = em.cmp("olt", em.mul(t, cos), 0.0)
    em.lines.append(f"  %mod.shg.on = and i1 {both(near, behind)}, {em.new(f'xor i1 {off}, true')}")
    return "%mod.shg.on"


def guard_cloud_shadow(ir: Ir) -> str:
    """The aircraft's shadow on the clouds (shadow_sample_lines' run and %mod.sh.f) behind
    %mod.shg.on (shadow_reach_sample_lines): computed only where the shadow can fall, 1 elsewhere
    (2026-11-16). After apply_cloud_shape's finders, as guard_cloud_types: it splits the block."""
    ir.reindex()
    run = [i for i, l in enumerate(ir.lines) if re.match(r"\s+%mod\.(?:shs\d+|sh\.f) = ", l)]
    need(run and run[-1] - run[0] + 1 == len(run), "the aircraft shadow's lines aren't one run")
    need(ir.defs["%mod.shg.on"] < run[0], "%mod.shg.on: not before the shadow's lines")
    out = guard_run(ir, run[0], run[-1] + 1, "%mod.shg.on", "shgd", {"%mod.sh.f": "1.000000e+00"}, keep=True)
    need(list(out) == ["%mod.sh.f"], f"the shadow's lines are used outside: {sorted(out)}")
    return "aircraft shadow skipped where it can't fall"


# Developers, experiment/cloud-detail (tunables.ini T17 > 0, the add-on sets this bit): each view sample
# shows the slope of the clouds' depth field toward the sun, mu0 = (depth here - depth toward the sun) /
# distance, from the short march's own samples. If field * 8000 is a true distance in metres, mu0 is the cosine
# of the surface's tilt to the sun: half-Lambert grey, 0.5 + 0.5 mu0. Steeper than a distance can be, in bands:
# over +1 yellow, +2 red, +4 magenta; under -1 cyan, -2 blue. Green: the march didn't run there.
DEBUG_CLOUD_TILT = 1 << 14
TILT_RANGE_M = (100.0, 400.0)  # the short march's samples averaged (notes/xplane/phys: "avg", so that one lump doesn't decide)
TILT_BRIGHTNESS = 0.05         # of the sun's irradiance. (At 0.16 the tone curve clipped: the grey was the same whatever the sun.)
TILT_BANDS = ((1.0, (1.0, 1.0, 0.0)), (2.0, (1.0, 0.0, 0.0)), (4.0, (1.0, 0.0, 1.0)),  # (in order: a later band wins)
              (-1.0, (0.0, 1.0, 1.0)), (-2.0, (0.0, 0.0, 1.0)))
TILT_NO_MARCH = (0.0, 0.5, 0.0)

# Experiment: front-lit cloud as plane-cloud theory has it (tunables.ini C36, 0 = off, the add-on pushes it as the
# slot of C35, which no cloud shader reads). A sunlit surface of thick cloud reflects, per unit of sun irradiance,
#   R / pi, R = f (A + B (mu + f) + C mu f + P) / (4 (mu + f))
# (van de Hulst, King, Kokhanovsky; notes/xplane/phys/cheap.py, checked against Monte Carlo), f the cosine of the
# sun on the surface, mu of the view. It takes the place of the sim's sun term by
#   lit = C36 * sat(f / 0.1) * exp(-kappa 0.136 d) * layer visibility * the short march's weight,
# d the march's optical depth toward the sun, kappa how much thicker real cloud is than the sim's. Nothing was
# fitted to brightness. f comes from the depth field's slope toward the sun, which the sim made steeper than a
# distance: 98 % of its cloud area within 2 (measured in flight, 5 Nov 2026), hence PLANE_SLOPE_DIV.
# mu is fixed: in the model any way of getting it gives the same match to physics (renders/mu_test.txt).
PLANE_A, PLANE_B, PLANE_C = 1.247, 1.186, 5.157
PLANE_P = 0.5           # the droplets' backscatter, 4 pi p(180 - ish), as the model's "avg" set
PLANE_MU = 0.7
PLANE_KAPPA = 8.0
PLANE_SLOPE_DIV = 2.0
# Another cloud's shadow: the march's optical depth counted from where it has left the sample's own cloud (the depth
# at a lookup below 0, fully PLANE_LEFT_M below) blocks the formula by exp(-kappa * that), the direct beam at the
# formula's own density. Without it shaded cloud lit up: `blocked` is weak on purpose, so that a cloud's own depth doesn't
# dim it, and can't tell its own cloud from another (user, 6 Nov; deep shade x1.27 in the median, x4.6 at p90).
# ... and where MSFS's own shadow term S' already dims the spot the formula fades out, from nothing at PLANE_FADE[1] to
# full at PLANE_FADE[0]: it blends away from the sim's shaded term and would otherwise override that shade (user, 6 Nov:
# warm patches, half lit and bluish without the formula, in almost full sun with it). S' is 1 up to an optical depth of
# about .7, .82 at 1, .48 at 2, .25 at 4, so open sun-facing sides keep the formula.
PLANE_FADE = (0.4, 0.9)
PLANE_LEFT_M = 100.0
# ... and from this far along the march whether it has left or not (from the first value, fully at the second): a
# flank under an overhang of its own cloud has no gap on the way to the sun, and still lit up (user, 6 Nov). A surface
# really facing the sun has nothing that far along it, and the view doesn't see deeper than this into a cloud.
PLANE_OWN_M = (300.0, 500.0)
PLANE_F_MIN = 0.05      # (the surface barely lit: the formula's limit)


def find_sun_march(ir: Ir, ms: dict) -> dict | None:
    """The short march toward the sun, from the stock IR. Variants differ (8 steps of 37.5 i m, 12 of
    25 i m, the sum reaching 1350 or 1950 m). Each lookup is at the sum of the earlier steps plus this step times f,
    f = |1 - exp(-0.81 x)| from the view sample's own depth. None without a march."""
    edges = find_cloud_edges(ir)
    if len(edges["ramps"]) < 2:
        return None
    x = edges["ramps"][1][0]
    depth_q = ir.binops[x][1] if ir.binops.get(x, ("",))[0] == "fdiv" else None
    if depth_q not in ir.binops or "8.000000e+03" not in ir.binops[depth_q][1:]:
        return None
    at = ir.defs[x]
    found = next((m for i in range(at, max(at - 200, 0), -1)
                  if (m := re.match(rf"\s+({V}) = uitofp i32 ({V}) to float", ir.lines[i]))), None)
    if not found:
        return None
    index_f, index = found[1], found[2]
    if not re.match(rf"\s+{re.escape(index)} = phi i32 \[ 1, ", ir.lines[ir.defs[index]]):
        return None
    steps = [float(literal_value(b if a == index_f else a)) for k, a, b in ir.binops.values()
             if k == "fmul" and index_f in (a, b) and not (b if a == index_f else a).startswith("%")]
    need(steps, f"{index_f}: no step length")
    step = max(steps)
    # (light * step) * index, then that times f for the lookup
    scales = set()
    for name, (k, a, b) in ir.binops.items():
        if k == "fmul" and index_f in (a, b) and (b if a == index_f else a).startswith("%"):
            scales |= {(q if p == name else p) for k2, p, q in ir.binops.values() if k2 == "fmul" and name in (p, q)}
    need(len(scales) == 1, f"{index_f}: {len(scales)} scales of the march's step")
    along = [step * i * (i + 1) / 2 for i in range(1, 33)]
    picked = [i + 1 for i, a in enumerate(along) if TILT_RANGE_M[0] <= a <= TILT_RANGE_M[1]]
    need(picked, f"none of the march's samples in {TILT_RANGE_M}")
    # the sun's irradiance (Light c1) per channel, where it scales the sun phase
    sun = {}
    for name, (load, comp) in ir.extracts.items():
        if load not in ir.loads or comp > 2 or comp in sun:
            continue
        handle, reg = ir.loads[load]
        if ir.cbs.get(handle, ("", 0))[1] != 176 or reg != 1:
            continue
        others = [(b if a == name else a) for k, a, b in ir.binops.values() if k == "fmul" and name in (a, b)]
        if any(o.startswith("%") and any(reaches(ir, o, add) for add in ms["adds"]) for o in others):
            sun[comp] = name
    need(len(sun) == 3, f"{len(sun)} channels of the sun's irradiance")
    # the march's optical depth, once summed (soft transmittance's input)
    end = next(i for i, l in enumerate(ir.lines) if re.match(rf"\s+{V} = add nuw nsw i32 {re.escape(index)}, 1$", l))
    sums = [x for x, _ in ms["softs"] if ir.defs[index] < ir.defs.get(x, -1) < end]
    need(len(sums) == 1, f"{len(sums)} optical depths in the march")
    # S = layer visibility * the soft transmittance (a phi: 0 where the volume wasn't read)
    visible = ir.unary[ms["s"]][1]
    layer = None  # (variants without the layer map: S is the transmittance alone)
    if ir.binops.get(visible, ("",))[0] == "fmul":
        factors = ir.binops[visible][1:]
        is_phi = [bool(PHI.match(ir.lines[ir.defs[o]])) if o in ir.defs else False for o in factors]
        need(sum(is_phi) == 1, f"{visible}: {sum(is_phi)} of its factors are the transmittance")
        layer = factors[0] if is_phi[1] else factors[1]
    # the march's weight: it runs if (S > 0 and w > 0)
    k = ir.defs[index]
    while not re.match(r"\s+br label ", ir.lines[k]):
        k -= 1
    k2 = k
    while not re.match(r"\s+br i1 ", ir.lines[k2]):
        k2 -= 1
    m = re.match(r"\s+br i1 (\S+), ", ir.lines[k2])
    m2 = re.match(rf"\s+{re.escape(m[1])} = and i1 ({V}), ({V})", ir.lines[ir.defs[m[1]]])
    need(m2, f"{m[1]}: the march's condition isn't an and")
    weights = []
    for c in (m2[1], m2[2]):
        m3 = re.match(rf"\s+{re.escape(c)} = fcmp fast ogt float ({V}), 0\.000000e\+00", ir.lines[ir.defs[c]])
        need(m3, f"{c}: not a test of a value above 0")
        if m3[1] != visible:
            weights.append(m3[1])
    need(len(weights) == 1, f"{len(weights)} weights of the march")
    # each channel's E * P * S'
    terms, phase_of = [], []
    for c in range(3):
        found = []
        for ep, (k3, a, b) in ir.binops.items():
            if k3 != "fmul" or sun[c] not in (a, b):
                continue
            phase = b if a == sun[c] else a
            if not (phase.startswith("%") and any(reaches(ir, phase, add) for add in ms["adds"])):
                continue
            for eps, (k4, p, q) in ir.binops.items():
                if k4 == "fmul" and ep in (p, q):
                    found.append((eps, ep, q if p == ep else p))
                    phase_of.append(phase)
        need(len(found) == 1, f"channel {c}: {len(found)} products of the sun term")
        terms.append(found[0])
    return {"index": index, "index_f": index_f, "step": step, "scale": scales.pop(), "depth": edges["depth"],
            "depth_q": depth_q, "first": picked[0], "last": picked[-1], "sun": [sun[0], sun[1], sun[2]],
            "optical": sums[0], "layer": layer, "weight": weights[0], "terms": terms, "phases": len(ms["adds"]),
            "phase": phase_of}


def apply_cloud_tilt_view(ir: Ir, march: dict | None, site: dict) -> str:
    """ch_volumetric_clouds_render: the view of the depth field's slope toward the sun (DEBUG_CLOUD_TILT),
    each step's radiance as without it while that bit is off."""
    if march is None:
        return "tilt view: no short march"
    index, index_f = march["index"], march["index_f"]
    head = ir.defs[index]
    m = re.match(rf"\s+{re.escape(index)} = phi i32 \[ \S+, ({V}) \], \[ \S+, ({V}) \]", ir.lines[head])
    need(m, f"{index}: unexpected form {ir.lines[head].strip()}")
    before, latch = m[1], m[2]
    n = next((i for i, l in enumerate(ir.lines) if re.match(rf"\s+{V} = add nuw nsw i32 {re.escape(index)}, 1$", l)), None)
    need(n is not None, f"{index}: no increment")
    need(march["depth_q"] in ir.defs and ir.defs[march["depth_q"]] < n, f"{march['depth_q']}: gone from the march")
    k = n
    while not re.match(r"\s+br ", ir.lines[k]):
        k += 1
    m = re.match(r"\s+br i1 \S+, label (\S+), label (\S+)", ir.lines[k])
    need(m, f"{index}: the march doesn't end in a conditional branch")
    i = head
    while not (ir.lines[i].startswith("; <label>:") or re.match(r"[\w.]+:$", ir.lines[i])):
        i -= 1
    top = "%" + (ir.lines[i].split(":")[1].split()[0] if ir.lines[i].startswith(";") else ir.lines[i].rstrip(":"))
    leave = [l for l in (m[1], m[2]) if l != top]
    need(len(leave) == 1, f"{index}: the march's exit from {top}")

    def block(label):
        tops = [j for j, l in enumerate(ir.lines)
                if re.match(rf"; <label>:{re.escape(label[1:])}\b", l) or l.rstrip() == f"{label[1:]}:"]
        need(len(tops) == 1, f"no block {label}")
        return tops[0]
    k = block(leave[0])
    while not re.match(r"\s+(br|ret|switch) ", ir.lines[k]):
        k += 1
    m = re.match(r"\s+br label (\S+)", ir.lines[k])
    need(m, f"{leave[0]}: doesn't go on to one block")
    merge = block(m[1])
    labels = re.findall(r"\[ [^\[\]]+?, (%[\w.]+) \]", ir.lines[merge + 1])
    need(leave[0] in labels and " = phi " in ir.lines[merge + 1], f"{m[1]}: no phi from {leave[0]}")

    em = Emitter("tv.m")
    full = em.mul(em.mul(index_f, em.add(index_f, -1.0)), march["step"] / 2.0)
    along = em.max(em.mad(em.mul(index_f, march["step"]), march["scale"], full), 1.0)
    outside = em.sub(0.0, along)
    slope = em.div(em.sub(em.max(march["depth"], outside), em.max(march["depth_q"], outside)), along)
    clamped = em.max(em.min(slope, 1.0), -1.0)
    raw = em.div(em.sub(march["depth"], march["depth_q"]), along)
    from_first = em.new(f"icmp uge i32 {index}, {march['first']}")
    to_last = em.new(f"icmp ule i32 {index}, {march['last']}")
    used = em.new(f"and i1 {from_first}, {to_last}")
    share = 1.0 / (march["last"] - march["first"] + 1)
    mu_next = em.add("%mod.tv.mu0", em.select(used, em.mul(clamped, share), 0.0))
    raw_next = em.add("%mod.tv.raw0", em.select(used, em.mul(raw, share), 0.0))
    scaled = em.max(em.min(em.div(slope, PLANE_SLOPE_DIV), 1.0), -1.0)
    f_next = em.add("%mod.tv.f0", em.select(used, em.mul(scaled, share), 0.0))
    # the optical depth since leaving the sample's own cloud
    stock_sum = re.search(rf"^\s+({V}) = phi float \[ 0\.000000e\+00, {re.escape(before)} \], \[ {re.escape(march['optical'])}, {re.escape(latch)} \]$",
                          "\n".join(ir.lines), re.M)
    need(stock_sum, f"{march['optical']}: no phi for the march's sum")
    own0, own1 = PLANE_OWN_M
    far = em.sat(em.mul(em.sub(along, own0), 1.0 / (own1 - own0)))
    left = em.max("%mod.tv.l0", em.max(em.sat(em.mul(march["depth_q"], -1.0 / PLANE_LEFT_M)), far))
    other = em.add("%mod.tv.t0", em.mul(left, em.sub(march["optical"], stock_sum[1])))
    zero = "0.000000e+00"
    edits = [(n, [*em.lines, ir.lines[n]]),
             (head, [ir.lines[head],
                     f"  %mod.tv.mu0 = phi float [ {zero}, {before} ], [ {mu_next}, {latch} ]",
                     f"  %mod.tv.raw0 = phi float [ {zero}, {before} ], [ {raw_next}, {latch} ]",
                     f"  %mod.tv.f0 = phi float [ {zero}, {before} ], [ {f_next}, {latch} ]",
                     f"  %mod.tv.l0 = phi float [ {zero}, {before} ], [ {left}, {latch} ]",
                     f"  %mod.tv.t0 = phi float [ {zero}, {before} ], [ {other}, {latch} ]"])]
    def phi(name, value):
        pairs = ", ".join(f"[ {value if l == leave[0] else zero}, {l} ]" for l in labels)
        return f"  {name} = phi float {pairs}"
    edits.append((merge, [ir.lines[merge], phi("%mod.tv.mu", mu_next), phi("%mod.tv.raw", raw_next),
                          phi("%mod.tv.ran", "1.000000e+00"), phi("%mod.tv.f", f_next),
                          phi("%mod.tv.d", march["optical"]), phi("%mod.tv.o", other)]))

    # the formula, in place of each channel's E * P * S'
    pl = Emitter("pl.")
    f = pl.max("%mod.tv.f", PLANE_F_MIN)
    num0 = PLANE_A + PLANE_B * PLANE_MU + PLANE_P
    num1 = PLANE_B + PLANE_C * PLANE_MU
    reflect = pl.div(pl.mul(f, pl.mad(num1, f, num0)), pl.mul(pl.add(f, PLANE_MU), 4.0))
    over_pi = pl.mul(reflect, 1.0 / math.pi)
    # the hue of the sim's sun term: its phase differs by channel, the formula's doesn't, and without that lit spots came
    # out cooler than the cloud around them at a low sun (user, 6 Nov). The channels' mean stays 1, so no brighter.
    p_mean = pl.max(pl.mul(pl.add(pl.add(march["phase"][0], march["phase"][1]), march["phase"][2]), 1.0 / 3.0), 1e-4)
    tints = [pl.div(march["phase"][c], p_mean) for c in range(3)]
    # (DXIL's Exp is base 2)
    blocked = pl.exp2(pl.mul("%mod.tv.d", -0.136 * PLANE_KAPPA / math.log(2.0)))
    shadowed = pl.exp2(pl.mul("%mod.tv.o", -PLANE_KAPPA / math.log(2.0)))
    facing = pl.sat(pl.div("%mod.tv.f", 0.1))
    lit = pl.mul(pl.mul(facing, blocked), shadowed)
    if march["layer"]:
        lit = pl.mul(lit, march["layer"])
    lit = pl.mul(pl.mul(lit, march["weight"]), "%mod.cpl")
    first_term = min(ir.defs[eps] for eps, _, _ in march["terms"])
    need(first_term > merge, "the sun term comes before the march's end")
    edits.append((first_term, [*pl.lines, ir.lines[first_term]]))  # (its channel's edit takes that last line's place)
    terms_x = []
    for c, (eps, ep, sprime) in enumerate(march["terms"]):
        j = ir.defs[eps]
        k = c if march["phases"] == 3 else 0
        sun = march["sun"][c]
        terms_x.append((j, [
            ir.lines[j].replace(f"{eps} = ", f"%mod.pl.o{c} = ", 1),
            f"  %mod.pl.gs{c} = fmul fast float %mod.gl.t{k}, {sprime}",
            f"  %mod.pl.g{c} = select i1 %mod.cgloff, float 0.000000e+00, float %mod.pl.gs{c}",
            f"  %mod.pl.h{c} = fmul fast float {over_pi}, {tints[c]}",
            f"  %mod.pl.r{c} = fadd fast float %mod.pl.h{c}, %mod.pl.g{c}",
            f"  %mod.pl.a{c} = fmul fast float %mod.pl.r{c}, %mod.sh.f",
            f"  %mod.pl.e{c} = fmul fast float %mod.pl.a{c}, {sun}",
            f"  %mod.pl.d{c} = fsub fast float %mod.pl.e{c}, %mod.pl.o{c}",
            f"  %mod.pl.q{c} = fsub fast float {sprime}, {f32(PLANE_FADE[0])}",
            f"  %mod.pl.w{c} = fmul fast float %mod.pl.q{c}, {f32(1.0 / (PLANE_FADE[1] - PLANE_FADE[0]))}",
            f"  %mod.pl.v{c} = call float @dx.op.unary.f32(i32 7, float %mod.pl.w{c})",
            f"  %mod.pl.l{c} = fmul fast float {lit}, %mod.pl.v{c}",
            f"  %mod.pl.m{c} = call float @dx.op.tertiary.f32(i32 46, float %mod.pl.d{c}, float %mod.pl.l{c}, float %mod.pl.o{c})",
            f"  {eps} = select i1 %mod.cploff, float %mod.pl.o{c}, float %mod.pl.m{c}",
        ]))
    edits += terms_x

    first = min(ir.defs[x] for x, _ in site["radiance"])
    need(first > merge, "the step radiance comes before the march's end")
    col = Emitter("tv.c")
    flags = col.new(f"bitcast float {col.ext(col.load('%mod.ah', 0), 0)} to i32")
    on = col.new(f"icmp ne i32 {col.new(f'and i32 {flags}, {DEBUG_CLOUD_TILT}')}, 0")
    grey = col.sat(col.mad("%mod.tv.mu", 0.5, 0.5))
    bands = [(col.cmp("ogt" if limit > 0 else "olt", "%mod.tv.raw", limit), colour) for limit, colour in TILT_BANDS]
    ran = col.cmp("ogt", "%mod.tv.ran", 0.5)
    channels = site["radiance"]
    edits_x = []
    for c, (x, a) in enumerate(channels):
        shade = grey
        if len(channels) == 3:  # (a one-channel variant shows the grey alone)
            for hit, colour in bands:
                shade = col.select(hit, colour[c], shade)
        shade = col.select(ran, shade, TILT_NO_MARCH[c if len(channels) == 3 else 1])
        sun = march["sun"][min(c, len(march["sun"]) - 1)]
        colour = col.mul(col.mul(shade, sun), TILT_BRIGHTNESS)
        j = ir.defs[x]
        current = f"%mod.in.a{c}" if f"%mod.in.a{c}" in ir.lines[j] else a
        new = re.sub(rf"{re.escape(current)}(?![\w.])", f"%mod.tv.a{c}", ir.lines[j].split(" = ", 1)[1], count=1)
        need(new != ir.lines[j].split(" = ", 1)[1], f"{x}: unexpected form {ir.lines[j].strip()}")
        edits_x.append((j, [f"  %mod.tv.a{c} = select i1 {on}, float {colour}, float {current}", f"  {x} = {new}"]))
    edits.append((first, [*col.lines, ir.lines[first]]))
    # (the first channel's line takes both: the colours, then its own edit)
    merged = {}
    for j, new_lines in edits + edits_x:
        if j in merged:
            merged[j] = merged[j][:-1] + new_lines
        else:
            merged[j] = new_lines
    for j, new_lines in sorted(merged.items(), key=lambda e: -e[0]):
        ir.lines[j:j + 1] = new_lines

    # Off, none of it runs (guard_run): it was computed and blended away, about a fifth of the mod's work per
    # in-cloud step and its march's every step, while 94 % of the performance reports have it off (2026-11-13).
    # The march's sums only for the formula or the tilt view; the formula and each channel's blend only with C36;
    # the tilt view's colours only with its bit.
    ir.reindex()
    run = lambda pattern: [i for i, l in enumerate(ir.lines) if re.match(pattern, l)]
    sums = run(r"\s+%mod\.tv\.m\d+ = ")
    guard_run(ir, sums[0], sums[-1] + 1, "%mod.tvon", "tvg",
              {mu_next: "%mod.tv.mu0", raw_next: "%mod.tv.raw0", f_next: "%mod.tv.f0", left: "%mod.tv.l0",
               other: "%mod.tv.t0"})
    formula = run(r"\s+%mod\.pl\.\d+ = ")
    guard_run(ir, formula[0], formula[-1] + 1, "%mod.cplon", "plg")
    for c in range(len(march["terms"])):
        blend = run(rf"\s+%mod\.pl\.(?:gs|g|h|r|a|e|d|q|w|v|l|m){c} = ")
        guard_run(ir, blend[0], blend[-1] + 1, "%mod.cplon", f"plg{c}", {f"%mod.pl.m{c}": f"%mod.pl.o{c}"})
    view = run(r"\s+%mod\.tv\.c\d+ = ")
    k = view.index(ir.defs[on]) + 1  # (the bit's test stays: the channels' selects read it)
    guard_run(ir, view[k], view[-1] + 1, on, "tvc")
    return (f"tilt view: march of {march['step']:g} i m, samples {march['first']}-{march['last']}, "
            f"{len(channels)} channel(s); skipped while off")


# Developers, the cost profile (tools/build_ab.py --leave-out): cloud renderer features left out of patch_clouds, so
# that the A/B mode measures what each one costs. Empty in every build.
PROFILE_LEAVE_OUT: set[str] = set()
CLOUD_FEATURES = ("haze", "optical", "untile", "detail", "shape", "types", "ms", "phase", "ambient", "inside", "fogrec",
                  "tilt", "moon", "lights", "dump")


# The cloud renderer's sets (2026-11-19 two, 2026-12-04 four): features few use slow the cloud pass by their mere
# presence, even while off, so each is left out of the sets for while it's off, and the add-on runs the set with just
# the ones that are on (atmosphere_mod.cpp, kCloudSetDirs, wanted_cloud_set). CLOUD_SETS: the set's folder in
# build/shaders ("": the plain set, build/shaders/<crc>.cso itself) -> the features left out of it.
# - tilt: the app's Sun-facing cloud sides (C36) and the developers' tilt view (T17): their sums in the sun march made
#   the cloud pass about 2.7 % slower with both off, when they never run (their branch at every step, five values
#   carried through the march; RTX 5080, the add-on's switch checked against both sets with C36 0 and on, 19 Nov).
# - lights: the fog profile (apply_cloud_fog_profile), the aircraft lights in cloud's (C39, while MSFS builds its
#   ray-tracing scene). Recording it made the cloud pass 2.5-3.0 % slower with the lights off (A/B 1311-1313, RTX
#   5080, 4 Dec) and costs RDNA 4 a wave a SIMD (RGA: 125 -> 129 VGPRs). The forward pass's fog reads it too where
#   it's fresh (fans and propeller discs fog with the airframe, 25 Nov); without it, from the fog record, as in 0.8.0.
CLOUD_SETS = {"": ("tilt", "lights"), "sides": ("lights",), "lights": ("tilt",), "full": ()}
LEAN_LEAVE_OUT = CLOUD_SETS[""]


def patch_clouds(text: str, lean: bool = False, leave_out: tuple | list = ()) -> tuple[str, str]:
    """ch_volumetric_clouds_render: the haze colour (T11), the build-up of
    bounced light, crisper edges and the glory (C6-C11), multiple scattering
    (C3-C5) and the forward lobe (C0-C2). The order matters: each step finds the stock
    patterns the next one rewrites. lean: the plain set, without LEAN_LEAVE_OUT; leave_out: features left out
    (CLOUD_FEATURES; the manifest's sets, CLOUD_SETS)."""
    return patch_cloud_sets(text, {"": (LEAN_LEAVE_OUT if lean else ()) + tuple(leave_out)})[""]


class _CloudBranch:
    """patch_cloud_sets: one IR on its way, the sites the steps use (found in the stock IR), the summary's parts, and
    the features its sets leave out (they agree on every step taken so far)."""

    INDEXES = ("defs", "binops", "unary", "fmad", "dot3", "extracts", "loads", "atmo_handles", "cbs", "resret")

    def __init__(self, ir: Ir, sites: dict, leave_out: set):
        self.ir, self.sites, self.leave_out, self.parts = ir, sites, leave_out, {}

    def fork(self, leave_out: set) -> "_CloudBranch":
        ir = Ir.__new__(Ir)
        for k, v in self.ir.__dict__.items():  # (the indexes hold strings and tuples: a flat copy is a copy)
            setattr(ir, k, list(v) if k == "lines" else copy.copy(v) if k in self.INDEXES else copy.deepcopy(v))
        twin = _CloudBranch(ir, copy.deepcopy(self.sites), leave_out)
        twin.parts = dict(self.parts)
        return twin

    def step(self, feature: str, apply, *args) -> str:
        if feature in self.leave_out:
            return f"{feature} left out (cost profile)"
        out = apply(self.ir, *args)
        self.ir.reindex()
        return out

    def put(self, part: str, text: str) -> None:
        self.parts[part] = text

    def add(self, part: str, text: str) -> None:
        self.parts[part] += "; " + text


def _cloud_guards(b: _CloudBranch) -> None:
    ir, lo = b.ir, b.leave_out
    if "types" not in lo:
        b.add("types", guard_cloud_storms(ir))
        b.add("types", guard_cloud_types_noise(ir))
        b.add("types", guard_cloud_types(ir))
    if "shape" not in lo:
        b.add("shape", guard_cloud_shadow(ir))
    if "detail" not in lo:
        b.add("detail", guard_cloud_detail(ir))
    if "shape" in lo:
        # (the plane light reads the glory's and the shadow's terms: as without them, 0 and 1)
        body = "\n".join(ir.lines)
        entry = next(i for i, l in enumerate(ir.lines) if l.startswith("define void @")) + 1
        ir.lines[entry:entry] = [f"  {n} = fadd fast float {f32(v)}, 0.000000e+00"
                                 for n, v in [(f"%mod.gl.t{k}", 0.0) for k in range(3)] + [("%mod.sh.f", 1.0)]
                                 if re.search(rf"{re.escape(n)}(?![\w.])", body) and n not in ir.defs]
        ir.reindex()


def _cloud_near(b: _CloudBranch) -> None:
    if "optical" not in b.leave_out:
        s = b.sites
        # (late: the copies the steps before make of the march's chains, light_volume_at_camera's, keep MSFS's step)
        b.add("optical", apply_near_steps(b.ir, s["light"], s["view_ext"]))


# patch_cloud_sets' steps in order: (the feature that decides it, or None, the step). The order matters: each step finds
# the stock patterns the next one rewrites.
_CLOUD_STEPS = (
    ("haze", lambda b: b.put("colour", b.step("haze", apply_cloud_ap))),
    # (before apply_cloud_shape renames the edge ramps)
    ("optical", lambda b: b.put("optical", b.step("optical", apply_cloud_optical))),
    # (its offset coordinates keep their names; the finer octave inherits them)
    ("untile", lambda b: b.add("optical", b.step("untile", apply_cloud_untile))),
    ("detail", lambda b: b.put("detail", b.step("detail", apply_cloud_detail))),
    ("shape", lambda b: b.put("shape", b.step("shape", apply_cloud_shape))),
    ("types", lambda b: b.put("types", b.step("types", apply_cloud_types))),
    ("ms", lambda b: b.put("ms", b.step("ms", apply_cloud_ms))),
    ("phase", lambda b: b.put("phase", b.step("phase", apply_cloud_phase))),
    ("ambient", lambda b: b.add("phase", b.step("ambient", apply_cloud_ambient, b.sites["ambient"]))),
    ("inside", lambda b: b.put("inside", b.step("inside", apply_cloud_inside, b.sites["inside"]))),
    ("fogrec", lambda b: b.add("inside", b.step("fogrec", apply_cloud_fog_record, b.sites["inside"]))),
    ("tilt", lambda b: b.add("inside", b.step("tilt", apply_cloud_tilt_view, b.sites["march"], b.sites["inside"]))),
    (None, _cloud_guards),  # (on the features decided above: the branch's sets agree on them)
    # (last: it swaps the Light values the steps before find by their loads)
    ("moon", lambda b: b.put("moon", b.step("moon", apply_cloud_moon, b.sites["moon"]))),
    # (after it: its own sun reads stay the sun's)
    ("lights", lambda b: b.add("moon", b.step("lights", apply_cloud_fog_profile, b.sites["light"]))),
    (None, _cloud_near),
    ("dump", lambda b: b.put("user", b.step("dump", append_user_dump))),
)
assert {f for f, _ in _CLOUD_STEPS if f} == set(CLOUD_FEATURES)


def patch_cloud_sets(text: str, sets: dict) -> dict:
    """patch_clouds for several sets of one variant at once (name -> features left out, as CLOUD_SETS): the steps all
    of them take run once, and each group of sets that differs in a step goes on with a copy of the IR from there (the
    four sets of each of the 140 variants, in the installer too: 4 Dec). Returns name -> (IR text, summary), each the
    same as patch_clouds gives for that set alone."""
    leave = {}
    for name, out in sets.items():
        lo = set(PROFILE_LEAVE_OUT) | set(out)
        need(lo <= set(CLOUD_FEATURES), f"unknown cloud features: {sorted(lo - set(CLOUD_FEATURES))}")
        leave[name] = lo
    ir = Ir(text)
    sites = {"inside": find_inside_site(ir)}  # (in the stock IR; applied last)
    sites["march"] = find_sun_march(ir, find_cloud_ms(ir))  # (likewise)
    sites["moon"] = find_cloud_moon(ir)  # (likewise)
    sites["light"] = find_cloud_step(ir)  # (likewise)
    sites["frame"] = find_march_frame(ir, sites["light"])  # (likewise)
    sites["ambient"] = find_cloud_ambient(ir)  # (likewise)
    sites["view_ext"] = find_view_extinction(ir)["prod"]  # (likewise: the name stays when apply_cloud_optical rewrites it)
    results = {}

    def run(b: _CloudBranch, names: list, k: int) -> None:
        while k < len(_CLOUD_STEPS):
            feature, apply = _CLOUD_STEPS[k]
            if feature is not None:
                without = [n for n in names if feature in leave[n]]
                if without and len(without) < len(names):
                    run(b.fork(leave[without[0]]), without, k)
                    names = [n for n in names if feature not in leave[n]]
                    b.leave_out = leave[names[0]]
            apply(b)
            k += 1
        p = b.parts
        out = finish(b.ir, cloud=True, debug_uav=True), (f"{p['colour']}; {p['optical']}; {p['detail']}; {p['shape']}; "
                                                         f"{p['types']}; {p['ms']}; {p['phase']}; {p['inside']}; "
                                                         f"{p['moon']}; {p['user']}")
        for n in names:
            results[n] = out

    names = list(sets)
    run(_CloudBranch(ir, sites, leave[names[0]]), names, 0)
    return results


DEBUG_REGION_SHADOW = 2048       # ch_deferred_shadows: its 720-byte shadow cbuffer, 43 registers
DEBUG_REGION_SHADOW_GRID = 4096  # ... and 4 cascades x 16 x 16 shadow-map depths around the camera
SHADOW_GRID = 16
SHADOW_GRID_STEP_M = 6.0
SHADOW_CELL_TAPS = 8  # each grid cell: the max depth of 8 x 8 loads across it
# With DebugCapture bit 3 (the add-on's 2 MB debug buffer): every cascade whole
# as a 192 x 192 image (per pixel the max and the smallest non-empty depth of
# 8 x 8 loads across it: every texel of a 1536^2 map), and this pass's output,
# the screen's sun visibility, at every 8th pixel in x and y.
DEBUG_REGION_SHADOW_IMAGE = 0x10000
SHADOW_IMAGE = 192
DEBUG_REGION_SHADOW_MASK = 0x140000
SHADOW_MASK_STEP = 8
SHADOW_MASK_STRIDE = 512  # up to 4096 x 2560 pixels
SHADOW_MASK_ROWS = 320
DEBUG_MAGIC = 0x4F4D5441         # 'ATMO', as kDebugMagic in mod_common.hlsli


# The aircraft's live shadow: every frame, with
# DebugCapture bit 4 (the add-on's 4 MB buffer), ch_deferred_shadows copies a
# window of the sun's shadow map around the camera into the debug buffer, and
# ch_volumetric_clouds_render projects its samples into it. Layout (bytes from
# SIL_REGION):
#   0   i32 flag: (frame & 0xFFFF) | 0x10000, written by any level-0 cell with
#       a caster this frame (frame = DebugCapture >> 16)
#   4   f32 c0 (level-0 cell, m), dpm (depth per m), the camera's depth
#   16  float4 U, V: camera-relative world position -> level-0 cell (x, y)
#   48  float4 D: -> shadow-map depth (larger = toward the sun)
#   64  i32 cascade, f32 window W (m), f32 A (m), i32 frame
#   80  f32 direct sunlight at the camera through clouds (MSFS's cloud-layer
#       shadow, cloud_shadow_at_camera; 1 without it), i32 the header's frame
#       ((frame & 0xFFFF) | 0x10000, written every frame by thread 0)
#   96  coverage pyramid: level L is (256 >> L)^2 floats, L = 0..6, the
#       fraction of a cell's texels holding a caster within A + 20 m (along
#       the light) of the camera; each level's outer ring is 0, so lookups
#       clamped into the window read 0 outside it.
# The window is W = 2.4 x span (24-200 m) in the cockpit view (C15 = span),
# else 160 m (C15 <= 0: span unknown or an external view), in the finest
# cascade that holds A (W / 2, else 60 m) around the camera.
SIL_REGION = 0x380000
# On capture with bit 4: the whole Global cbuffer (300 registers) from ch_deferred_shadows.
DEBUG_REGION_GLOBAL = 0x3E0000
GLOBAL_REGS = 300
SIL_HEADER = 96
SIL_LEVELS = 7
SIL_N0 = 256
SIL_OFFSETS = [SIL_HEADER + 4 * sum((SIL_N0 >> l) ** 2 for l in range(L)) for L in range(SIL_LEVELS + 1)]
SIL_SPAN_FACTOR, SIL_MIN_M, SIL_MAX_M = 2.4, 24.0, 200.0
SIL_EXTERNAL_M, SIL_EXTERNAL_A_M, SIL_BAND_MARGIN_M = 160.0, 60.0, 20.0
SIL_TAPS0, SIL_TAPS = 4, 8  # per cell and axis: level 0, levels 1-6
SIL_RAYS0, SIL_RAYS = 2, 4  # ... rays with the TLAS bound (DebugCapture bit 5)
# FORCE_OPAQUE | ACCEPT_FIRST_HIT_AND_END_SEARCH | SKIP_PROCEDURAL_PRIMITIVES: one
# Proceed settles the query
RAY_QUERY_FLAGS = 517
# instance mask 1: the shadow casters only, so reflection-only instances stay out
# of the cloud shadow
RAY_INSTANCE_MASK = 1


def clone_chain(ir: Ir, root: str, subst: dict, prefix: str, lines: list, memo: dict) -> str:
    """Re-emit the instructions that compute `root` (dxc's numbered values,
    followed through their operands) with the values in `subst` replaced,
    named %mod.<prefix><n>, appending them to `lines` in dependency order.
    Binding handles are reused; phis are refused (the chain must be
    straight-line). Returns the name standing for root."""
    if root in subst:
        return subst[root]
    if not re.fullmatch(r"%\d+", root):
        return root
    if root in memo:
        return memo[root]
    rhs = re.sub(r"\s+;.*$", "", ir.lines[ir.defs[root]].split(" = ", 1)[1])
    need(not rhs.startswith("phi "), f"{root}: a phi in the chain")
    if re.search(r"@dx\.op\.(createHandleFromBinding|threadId|groupId|threadIdInGroup|flattenedThreadIdInGroup)\b",
                 rhs):
        memo[root] = root  # binding handles and system values (defined at entry): reused
        return root
    new_rhs = re.sub(r"%\d+\b", lambda m: clone_chain(ir, m[0], subst, prefix, lines, memo), rhs)
    name = f"%mod.{prefix}{root[1:]}"
    lines.append(f"  {name} = {new_rhs}")
    memo[root] = name
    return name


def cloud_shadow_at_camera(ir: Ir, visibility: str, glob: str) -> tuple[list[str], str]:
    """ch_deferred_shadows' cloud-layer shadow, evaluated at the camera. The
    stock shader applies it to the stored visibility on one side of a branch;
    we copy that factor and the branch condition with the view-space position
    set to 0. Returns (lines, value): the direct sunlight reaching the
    aircraft through clouds, 0..1; ([], 1.0) in variants without the lookup."""
    m = re.match(r"\s+%\S+ = phi float \[ (%\d+), (%\d+) \], \[ (%\d+), (%\d+) \]", ir.lines[ir.defs[visibility]])
    if not m:
        return [], "1.000000e+00"
    a, blk_a, b, blk_b = m[1], m[2], m[3], m[4]
    if a in ir.binops and ir.binops[a][0] == "fmul" and b in ir.binops[a][1:]:
        factor, block = [x for x in ir.binops[a][1:] if x != b][0], blk_a
    elif b in ir.binops and ir.binops[b][0] == "fmul" and a in ir.binops[b][1:]:
        factor, block = [x for x in ir.binops[b][1:] if x != a][0], blk_b
    else:
        return [], "1.000000e+00"
    br = [re.match(r"\s+br i1 (%\d+), label (%\d+), label (%\d+)", l) for l in ir.lines]
    conds = [x for x in br if x and block in (x[2], x[3])]
    need(len(conds) == 1, f"{len(conds)} branches into the cloud shadow's block {block}")
    cond, taken = conds[0][1], conds[0][2] == block

    # the three view-space position components (offset from the camera by Global[134..136].w)
    position = set()
    seen = set()

    def walk(v):
        if v in seen or not re.fullmatch(r"%\d+", v):
            return
        seen.add(v)
        if v in ir.binops:
            kind, x, y = ir.binops[v]
            if kind == "fsub" and y in ir.extracts and ir.extracts[y][1] == 3:
                load = ir.extracts[y][0]
                ld = re.search(r"cbufferLoadLegacy\.f32\(i32 59, %dx\.types\.Handle (%\d+), i32 (\S+)\)",
                               ir.lines[ir.defs[load]]) if load in ir.defs else None
                if ld and ld[1] == glob:
                    position.add(x)
                    return
        rhs = ir.lines[ir.defs[v]].split(" = ", 1)[1] if v in ir.defs else ""
        for op in re.findall(r"%\d+\b", re.sub(r"\s+;.*$", "", rhs)):
            walk(op)
    walk(factor)
    walk(cond)
    need(len(position) == 3, f"{len(position)} view-position components in the cloud shadow")
    lines, memo = [], {}
    subst = {p: "0.000000e+00" for p in position}
    c = clone_chain(ir, factor, subst, "vc.", lines, memo)
    k = clone_chain(ir, cond, subst, "vc.", lines, memo)
    on, off = (c, "1.000000e+00") if taken else ("1.000000e+00", c)
    lines.append(f"  %mod.vc.v = select i1 {k}, float {on}, float {off}")
    return lines, "%mod.vc.v"


def silhouette_lines(cb: str, glob: str, map_handle: str, map_props: str, tid: dict, end: str,
                     camera_sun: tuple = ([], "1.000000e+00")) -> list[str]:
    """ch_deferred_shadows' blocks mod.sl.* (see SIL_REGION), entered at
    mod.sl.0 and leaving to `end`. Threads (x < 256, y < 256) build level 0,
    threads (x in 256..507) the coarser levels: level L at x from
    512 - 2 (256 >> L), y < 256 >> L. Needs %mod.sc.flags, %mod.sc.u,
    %mod.sc.xy0 and the cloud prologue (%mod.C15)."""
    t = "%dx.types.CBufRet.f32"
    x, y = tid[0], tid[1]
    out = [
        "mod.sl.0:",
        "  %mod.sl.bit16 = and i32 %mod.sc.flags, 16",
        "  %mod.sl.on = icmp ne i32 %mod.sl.bit16, 0",
        "  %mod.sl.f16 = lshr i32 %mod.sc.flags, 16",
        "  %mod.sl.fv = or i32 %mod.sl.f16, 65536",
        f"  %mod.sl.x0 = icmp ult i32 {x}, {SIL_N0}",
        f"  %mod.sl.y0 = icmp ult i32 {y}, {SIL_N0}",
        "  %mod.sl.is0 = and i1 %mod.sl.x0, %mod.sl.y0",
        f"  %mod.sl.xn0 = icmp uge i32 {x}, {SIL_N0}",
        f"  %mod.sl.xn1 = icmp ult i32 {x}, {2 * SIL_N0 - (SIL_N0 >> (SIL_LEVELS - 1))}",
        "  %mod.sl.xn = and i1 %mod.sl.xn0, %mod.sl.xn1",
    ]
    # level L for x >= 256: 1 + [x >= 384] + [x >= 448] + ...
    level = "1"
    for L in range(2, SIL_LEVELS):
        start = 2 * SIL_N0 - 2 * (SIL_N0 >> L)
        out += [f"  %mod.sl.ge{L} = icmp uge i32 {x}, {start}",
                f"  %mod.sl.gz{L} = zext i1 %mod.sl.ge{L} to i32",
                f"  %mod.sl.lv{L} = add i32 {level}, %mod.sl.gz{L}"]
        level = f"%mod.sl.lv{L}"
    out += [
        f"  %mod.sl.L = add i32 {level}, 0",
        f"  %mod.sl.NL = lshr i32 {SIL_N0}, %mod.sl.L",
        "  %mod.sl.NL2 = shl i32 %mod.sl.NL, 1",
        f"  %mod.sl.st = sub i32 {2 * SIL_N0}, %mod.sl.NL2",
        f"  %mod.sl.i = sub i32 {x}, %mod.sl.st",
        f"  %mod.sl.yn = icmp ult i32 {y}, %mod.sl.NL",
        "  %mod.sl.isn = and i1 %mod.sl.xn, %mod.sl.yn",
        "  %mod.sl.role = or i1 %mod.sl.is0, %mod.sl.isn",
        "  %mod.sl.go = and i1 %mod.sl.on, %mod.sl.role",
        "  br i1 %mod.sl.go, label %mod.sl.setup, label " + end,
        "",
        "mod.sl.setup:",
    ]
    em = Emitter("sl.e")
    span = em.unary(6, "%mod.C15")
    cockpit = em.cmp("ogt", "%mod.C15", 0.0)
    w = em.select(cockpit, em.min(em.max(em.mul(span, SIL_SPAN_FACTOR), SIL_MIN_M), SIL_MAX_M), SIL_EXTERNAL_M)
    a = em.select(cockpit, em.mul(w, 0.5), SIL_EXTERNAL_A_M)
    out += em.lines
    em.lines = []
    rows = {}
    for r in list(range(20)) + [40, 42]:
        out.append(f"  %mod.sl.c{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {cb}, i32 {r})")
        for c in range(4):
            out.append(f"  %mod.sl.c{r}.{c} = extractvalue {t} %mod.sl.c{r}, {c}")
        rows[r] = [f"%mod.sl.c{r}.{c}" for c in range(4)]
    out += ["  %mod.sl.cnt = bitcast float %mod.sl.c42.0 to i32"]
    fits = []
    for k in range(4):
        u, v = rows[5 * k], rows[5 * k + 1]
        upm = em.sqrt(em.mad(u[2], u[2], em.mad(u[1], u[1], em.mul(u[0], u[0]))))
        vpm = em.sqrt(em.mad(v[2], v[2], em.mad(v[1], v[1], em.mul(v[0], v[0]))))
        au, av = em.mul(a, upm), em.mul(a, vpm)
        conds = [em.cmp("oge", em.sub(u[3], au), 0.0), em.cmp("ole", em.add(u[3], au), 1.0),
                 em.cmp("oge", em.sub(v[3], av), 0.0), em.cmp("ole", em.add(v[3], av), 1.0),
                 em.cmp("ogt", upm, 0.0)]
        out += em.lines
        em.lines = []
        out.append(f"  %mod.sl.kc{k} = icmp sgt i32 %mod.sl.cnt, {k}")
        f = f"%mod.sl.kc{k}"
        for n, c in enumerate(conds):
            out.append(f"  %mod.sl.fit{k}_{n} = and i1 {f}, {c}")
            f = f"%mod.sl.fit{k}_{n}"
        fits.append(f)
    # the finest cascade that fits (else the last)
    out.append("  %mod.sl.k3 = add i32 3, 0")
    kk = "%mod.sl.k3"
    for k in (2, 1, 0):
        out.append(f"  %mod.sl.k{k} = select i1 {fits[k]}, i32 {k}, i32 {kk}")
        kk = f"%mod.sl.k{k}"
    sel = {}
    for r in range(3):
        for c in range(4):
            v = rows[15 + r][c]
            for k in (2, 1, 0):
                out.append(f"  %mod.sl.m{r}{c}_{k} = select i1 {fits[k]}, float {rows[5 * k + r][c]}, float {v}")
                v = f"%mod.sl.m{r}{c}_{k}"
            sel[r, c] = v
    # (the select chain picks the finest fitting k because later k's are overwritten by earlier ones)
    u = [sel[0, c] for c in range(4)]
    v = [sel[1, c] for c in range(4)]
    d = [sel[2, c] for c in range(4)]
    size = rows[40][0]
    upm = em.sqrt(em.mad(u[2], u[2], em.mad(u[1], u[1], em.mul(u[0], u[0]))))
    vpm = em.sqrt(em.mad(v[2], v[2], em.mad(v[1], v[1], em.mul(v[0], v[0]))))
    dpm = em.sqrt(em.mad(d[2], d[2], em.mad(d[1], d[1], em.mul(d[0], d[0]))))
    c0 = em.mul(w, 1.0 / SIL_N0)
    half = em.mul(w, 0.5)
    cu = em.mul(em.sub(u[3], em.mul(half, upm)), size)   # the window's corner, texels
    cv = em.mul(em.sub(v[3], em.mul(half, vpm)), size)
    tu = em.mul(em.mul(c0, upm), size)                    # texels per level-0 cell
    tv = em.mul(em.mul(c0, vpm), size)
    band = em.mul(em.add(a, SIL_BAND_MARGIN_M), dpm)
    hi = em.sub(size, 1.0)
    out += em.lines
    em.lines = []
    # With DebugCapture bit 5 the add-on has bound MSFS's ray-tracing scene (its
    # TLAS, t0 space50): Raytraced Shadows leave the aircraft out of the
    # cascades, so the cells also trace short rays along the light through the
    # band (camera-relative world: the view rows times Global[134..136]).
    out += ["  %mod.sl.bit32 = and i32 %mod.sc.flags, 32",
            "  %mod.sl.rt = icmp ne i32 %mod.sl.bit32, 0"]
    for r in range(3):
        out.append(f"  %mod.sl.r{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {glob}, i32 {134 + r})")
        out += [f"  %mod.sl.r{r}.{c} = extractvalue {t} %mod.sl.r{r}, {c}" for c in range(3)]

    def to_world(row, scale):
        return [em.mul(em.mad(row[2], f"%mod.sl.r2.{c}", em.mad(row[1], f"%mod.sl.r1.{c}",
                                                                em.mul(row[0], f"%mod.sl.r0.{c}"))), scale)
                for c in range(3)]
    e_u = to_world(u, em.div(1.0, upm))   # unit axes of the light plane, world
    e_v = to_world(v, em.div(1.0, vpm))
    lsun = to_world(d, em.div(1.0, dpm))  # toward the sun
    band_m = em.add(a, SIL_BAND_MARGIN_M)
    ray_len = em.mul(band_m, 2.0)
    out += em.lines
    em.lines = []

    def with_rays(lines: list, cov: str, tag: str, block: str, ci: str, cj: str, scale: str, taps: int):
        """Adds to a coverage block (label `block`, coverage `cov`): with the
        TLAS bound, taps x taps rays per cell along the light through the band;
        the cell's coverage is the larger of the map's and the rays'."""
        lines = lines + [f"  br i1 %mod.sl.rt, label %mod.sl.{tag}r, label %mod.sl.{tag}m", "", f"mod.sl.{tag}r:",
                         "  %mod.sl.{0}h = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, "
                         "%dx.types.ResBind {{ i32 0, i32 0, i32 {1}, i8 0 }}, i32 0, i1 false)".format(tag, MOD_SPACE),
                         f"  %mod.sl.{tag}a = call %dx.types.Handle @dx.op.annotateHandle(i32 216, "
                         f"%dx.types.Handle %mod.sl.{tag}h, %dx.types.ResourceProperties {{ i32 16, i32 0 }})",
                         f"  %mod.sl.{tag}q = call i32 @dx.op.allocateRayQuery(i32 178, i32 {RAY_QUERY_FLAGS})"]
        e = Emitter(f"sl.{tag}y")
        fi, fj = e.new(f"uitofp i32 {ci} to float"), e.new(f"uitofp i32 {cj} to float")
        lines += e.lines
        total = "0.000000e+00"
        for p in range(taps):
            for q in range(taps):
                e2 = Emitter(f"sl.{tag}y{p}_{q}.")
                xa = e2.mul(e2.sub(e2.mul(e2.add(fi, (p + 0.5) / taps), scale), SIL_N0 / 2), c0)
                yb = e2.mul(e2.sub(e2.mul(e2.add(fj, (q + 0.5) / taps), scale), SIL_N0 / 2), c0)
                o = [e2.mad(xa, e_u[k], e2.mad(yb, e_v[k], e2.mul(band_m, lsun[k]))) for k in range(3)]
                dr = [e2.sub(0.0, lsun[k]) for k in range(3)]
                n = f"%mod.sl.{tag}y{p}_{q}."
                lines += e2.lines + [
                    f"  call void @dx.op.rayQuery_TraceRayInline(i32 179, i32 %mod.sl.{tag}q, %dx.types.Handle "
                    f"%mod.sl.{tag}a, i32 0, i32 {RAY_INSTANCE_MASK}, float {o[0]}, float {o[1]}, float {o[2]}, float 0.000000e+00, "
                    f"float {dr[0]}, float {dr[1]}, float {dr[2]}, float {ray_len})",
                    f"  {n}p = call i1 @dx.op.rayQuery_Proceed.i1(i32 180, i32 %mod.sl.{tag}q)",
                    f"  {n}st = call i32 @dx.op.rayQuery_StateScalar.i32(i32 184, i32 %mod.sl.{tag}q)",
                    f"  {n}hit = icmp eq i32 {n}st, 1",
                    f"  {n}v = select i1 {n}hit, float 1.000000e+00, float 0.000000e+00",
                    f"  {n}s = fadd fast float {total}, {n}v",
                ]
                total = f"{n}s"
        lines += [
            f"  %mod.sl.{tag}rv = fmul fast float {total}, {f32(1.0 / (taps * taps))}",
            f"  br label %mod.sl.{tag}m",
            "",
            f"mod.sl.{tag}m:",
            f"  %mod.sl.{tag}rc = phi float [ %mod.sl.{tag}rv, %mod.sl.{tag}r ], [ 0.000000e+00, {block} ]",
            f"  %mod.sl.{tag}cov = call float @dx.op.binary.f32(i32 35, float {cov}, float %mod.sl.{tag}rc)",
        ]
        return lines, f"%mod.sl.{tag}cov"
    out += [
        f"  %mod.sl.map = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {map_handle}, "
        f"%dx.types.ResourceProperties {{ i32 7, i32 {map_props} }})",
        "  br i1 %mod.sl.is0, label %mod.sl.l0, label %mod.sl.ln",
        "",
    ]

    def coverage(prefix: str, ci: str, cj: str, scale: str, taps: int) -> tuple[list[str], str]:
        """Fraction of taps x taps texels across cell (ci, cj) (level-0 cell
        units times `scale`) holding a caster within the band."""
        lines = []
        e = Emitter(prefix)
        fi, fj = e.new(f"uitofp i32 {ci} to float"), e.new(f"uitofp i32 {cj} to float")
        x0 = e.mad(e.mul(fi, scale), tu, cu)
        y0 = e.mad(e.mul(fj, scale), tv, cv)
        su, sv = e.mul(e.mul(scale, tu), 1.0 / taps), e.mul(e.mul(scale, tv), 1.0 / taps)
        lines += e.lines
        total = "0.000000e+00"
        for p in range(taps):
            for q in range(taps):
                e2 = Emitter(f"{prefix}t{p}_{q}.")
                tx = e2.mad(su, p + 0.5, x0)
                ty = e2.mad(sv, q + 0.5, y0)
                inside = [e2.cmp("oge", tx, 0.0), e2.cmp("olt", tx, size), e2.cmp("oge", ty, 0.0), e2.cmp("olt", ty, size)]
                cx, cy = e2.max(e2.min(tx, hi), 0.0), e2.max(e2.min(ty, hi), 0.0)
                n = f"%mod.{prefix}t{p}_{q}."
                lines += e2.lines + [
                    f"  {n}ix = fptosi float {cx} to i32",
                    f"  {n}iy = fptosi float {cy} to i32",
                    f"  {n}ld = call %dx.types.ResRet.f32 @dx.op.textureLoad.f32(i32 66, %dx.types.Handle %mod.sl.map, "
                    f"i32 0, i32 {n}ix, i32 {n}iy, i32 {kk}, i32 undef, i32 undef, i32 undef)",
                    f"  {n}d = extractvalue %dx.types.ResRet.f32 {n}ld, 0",
                ]
                e3 = Emitter(f"{prefix}t{p}_{q}.b")
                near = e3.cmp("olt", e3.unary(6, e3.sub(f"{n}d", d[3])), band)
                some = e3.cmp("ogt", f"{n}d", 0.0)
                lines += e3.lines + [
                    f"  {n}in0 = and i1 {inside[0]}, {inside[1]}",
                    f"  {n}in1 = and i1 {inside[2]}, {inside[3]}",
                    f"  {n}in2 = and i1 {n}in0, {n}in1",
                    f"  {n}in3 = and i1 {n}in2, {near}",
                    f"  {n}in = and i1 {n}in3, {some}",
                    f"  {n}v = select i1 {n}in, float 1.000000e+00, float 0.000000e+00",
                    f"  {n}s = fadd fast float {total}, {n}v",
                ]
                total = f"{n}s"
        lines.append(f"  %mod.{prefix}cov = fmul fast float {total}, {f32(1.0 / (taps * taps))}")
        return lines, f"%mod.{prefix}cov"

    # level 0
    lines0, cov0 = coverage("sl.ca", x, y, "1.000000e+00", SIL_TAPS0)
    lines0, cov0 = with_rays(lines0, cov0, "l0", "%mod.sl.l0", x, y, "1.000000e+00", SIL_RAYS0)
    out += ["mod.sl.l0:"] + lines0 + [
        f"  %mod.sl.ar0 = icmp eq i32 {x}, 0",
        f"  %mod.sl.ar1 = icmp eq i32 {y}, 0",
        f"  %mod.sl.ar2 = icmp eq i32 {x}, {SIL_N0 - 1}",
        f"  %mod.sl.ar3 = icmp eq i32 {y}, {SIL_N0 - 1}",
        "  %mod.sl.ar4 = or i1 %mod.sl.ar0, %mod.sl.ar1",
        "  %mod.sl.ar5 = or i1 %mod.sl.ar2, %mod.sl.ar3",
        "  %mod.sl.ar = or i1 %mod.sl.ar4, %mod.sl.ar5",
        f"  %mod.sl.av = select i1 %mod.sl.ar, float 0.000000e+00, float {cov0}",
        f"  %mod.sl.a.n0 = mul i32 {y}, {SIL_N0}",
        f"  %mod.sl.a.n = add i32 %mod.sl.a.n0, {x}",
        "  %mod.sl.a.o0 = shl i32 %mod.sl.a.n, 2",
        f"  %mod.sl.a.o = add i32 %mod.sl.a.o0, {SIL_REGION + SIL_OFFSETS[0]}",
        "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u, i32 %mod.sl.a.o, i32 undef, "
        "float %mod.sl.av, float undef, float undef, float undef, i8 1, i32 4)",
        f"  %mod.sl.a.any = fcmp fast ogt float {cov0}, 0.000000e+00",
        "  br i1 %mod.sl.a.any, label %mod.sl.flag, label %mod.sl.hq",
        "",
        "mod.sl.flag:",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.sc.u, i32 {SIL_REGION}, i32 undef, "
        "i32 %mod.sl.fv, i32 undef, i32 undef, i32 undef, i8 1, i32 4)",
        "  br label %mod.sl.hq",
        "",
        "mod.sl.hq:",
        "  br i1 %mod.sc.xy0, label %mod.sl.hdr, label " + end,
        "",
        "mod.sl.hdr:",
    ]
    # header: rows from camera-relative world space (R: Global[134..136], world -> view)
    hl = []
    for r in range(3):
        hl.append(f"  %mod.sl.g{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {glob}, i32 {134 + r})")
        hl += [f"  %mod.sl.g{r}.{c} = extractvalue {t} %mod.sl.g{r}, {c}" for c in range(3)]
    out += hl
    eh = Emitter("sl.hd")

    def world(row):
        return [eh.mad(row[2], f"%mod.sl.g2.{c}", eh.mad(row[1], f"%mod.sl.g1.{c}", eh.mul(row[0], f"%mod.sl.g0.{c}")))
                for c in range(3)]
    iu = eh.div(1.0, eh.mul(c0, upm))
    iv = eh.div(1.0, eh.mul(c0, vpm))
    U = [eh.mul(x_, iu) for x_ in world(u)]
    V = [eh.mul(x_, iv) for x_ in world(v)]
    D = world(d)
    out += eh.lines
    mid = f32(SIL_N0 / 2)
    st = "@dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u"
    out += [
        f"  call void {st}, i32 {SIL_REGION + 4}, i32 undef, float {c0}, float {dpm}, float {d[3]}, float undef, "
        "i8 7, i32 4)",
        f"  call void {st}, i32 {SIL_REGION + 16}, i32 undef, float {U[0]}, float {U[1]}, float {U[2]}, float {mid}, "
        "i8 15, i32 4)",
        f"  call void {st}, i32 {SIL_REGION + 32}, i32 undef, float {V[0]}, float {V[1]}, float {V[2]}, float {mid}, "
        "i8 15, i32 4)",
        f"  call void {st}, i32 {SIL_REGION + 48}, i32 undef, float {D[0]}, float {D[1]}, float {D[2]}, float {d[3]}, "
        "i8 15, i32 4)",
        f"  %mod.sl.hk = bitcast i32 {kk} to float",
        "  %mod.sl.hf = bitcast i32 %mod.sl.f16 to float",
        f"  call void {st}, i32 {SIL_REGION + 64}, i32 undef, float %mod.sl.hk, float {w}, float {a}, "
        "float %mod.sl.hf, i8 15, i32 4)",
        *camera_sun[0],
        "  %mod.sl.hv = bitcast i32 %mod.sl.fv to float",
        f"  call void {st}, i32 {SIL_REGION + 80}, i32 undef, float {camera_sun[1]}, float %mod.sl.hv, float undef, "
        "float undef, i8 3, i32 4)",
        "  br label " + end,
        "",
    ]
    # levels 1-6
    linesn, covn = coverage("sl.cb", "%mod.sl.i", y, "%mod.sl.sc", SIL_TAPS)
    linesn, covn = with_rays(linesn, covn, "ln", "%mod.sl.ln", "%mod.sl.i", y, "%mod.sl.sc", SIL_RAYS)
    out += [
        "mod.sl.ln:",
        "  %mod.sl.p2 = shl i32 1, %mod.sl.L",
        "  %mod.sl.sc = uitofp i32 %mod.sl.p2 to float",
    ] + linesn
    off = f"{SIL_REGION + SIL_OFFSETS[1]}"
    for L in range(2, SIL_LEVELS):
        out += [f"  %mod.sl.lo{L}c = icmp eq i32 %mod.sl.L, {L}",
                f"  %mod.sl.lo{L} = select i1 %mod.sl.lo{L}c, i32 {SIL_REGION + SIL_OFFSETS[L]}, i32 {off}"]
        off = f"%mod.sl.lo{L}"
    out += [
        "  %mod.sl.NLm = sub i32 %mod.sl.NL, 1",
        f"  %mod.sl.br0 = icmp eq i32 %mod.sl.i, 0",
        f"  %mod.sl.br1 = icmp eq i32 {y}, 0",
        f"  %mod.sl.br2 = icmp eq i32 %mod.sl.i, %mod.sl.NLm",
        f"  %mod.sl.br3 = icmp eq i32 {y}, %mod.sl.NLm",
        "  %mod.sl.br4 = or i1 %mod.sl.br0, %mod.sl.br1",
        "  %mod.sl.br5 = or i1 %mod.sl.br2, %mod.sl.br3",
        "  %mod.sl.br = or i1 %mod.sl.br4, %mod.sl.br5",
        f"  %mod.sl.bv = select i1 %mod.sl.br, float 0.000000e+00, float {covn}",
        f"  %mod.sl.b.n0 = mul i32 {y}, %mod.sl.NL",
        "  %mod.sl.b.n = add i32 %mod.sl.b.n0, %mod.sl.i",
        "  %mod.sl.b.o0 = shl i32 %mod.sl.b.n, 2",
        f"  %mod.sl.b.o = add i32 %mod.sl.b.o0, {off}",
        "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u, i32 %mod.sl.b.o, i32 undef, "
        "float %mod.sl.bv, float undef, float undef, float undef, i8 1, i32 4)",
        "  br label " + end,
        "",
    ]
    assert SIL_REGION + SIL_OFFSETS[-1] <= 4 << 20
    return out


def shadow_image_lines(cb: str, map_handle: str, map_props: str, tid: dict, visibility: str) -> list[str]:
    """patch_shadow_capture's blocks mod.sc.img0 .. mod.sc.mask (ending in a
    branch to mod.sc.end), on capture with DebugCapture bits 0 and 3:
    threads (x < 4 * 192, y < 192) each write one pixel of a cascade's image,
    float2(max, smallest non-empty depth; 0 = empty) over 8 x 8 loads, and the
    threads at every 8th pixel write the pass's output (sun visibility)."""
    t = "%dx.types.CBufRet.f32"
    n = SHADOW_IMAGE
    out = [
        "mod.sc.img0:",
        "  %mod.sc.b9 = and i32 %mod.sc.flags, 9",
        "  %mod.sc.on9 = icmp eq i32 %mod.sc.b9, 9",
        f"  %mod.sc.ix = icmp ult i32 {tid[0]}, {4 * n}",
        f"  %mod.sc.iy = icmp ult i32 {tid[1]}, {n}",
        "  %mod.sc.ixy = and i1 %mod.sc.ix, %mod.sc.iy",
        "  %mod.sc.im = and i1 %mod.sc.on9, %mod.sc.ixy",
        "  br i1 %mod.sc.im, label %mod.sc.img, label %mod.sc.mask0",
        "",
        "mod.sc.img:",
        "  br i1 %mod.sc.xy0, label %mod.sc.imghdr, label %mod.sc.imgbody",
        "",
        "mod.sc.imghdr:",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.sc.u, i32 {DEBUG_REGION_SHADOW_IMAGE}, "
        f"i32 undef, i32 %mod.sc.stamp, i32 {n}, i32 0, i32 0, i8 15, i32 4)",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.sc.u, i32 {DEBUG_REGION_SHADOW_MASK}, "
        f"i32 undef, i32 %mod.sc.stamp, i32 {SHADOW_MASK_STRIDE}, i32 {SHADOW_MASK_ROWS}, i32 {SHADOW_MASK_STEP}, "
        "i8 15, i32 4)",
        "  br label %mod.sc.imgbody",
        "",
        "mod.sc.imgbody:",
        f"  %mod.sc.ik = udiv i32 {tid[0]}, {n}",
        f"  %mod.sc.ik0 = mul i32 %mod.sc.ik, {n}",
        f"  %mod.sc.ii = sub i32 {tid[0]}, %mod.sc.ik0",
        f"  %mod.sc.isz = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {cb}, i32 40)",
        f"  %mod.sc.isize = extractvalue {t} %mod.sc.isz, 0",
        f"  %mod.sc.imap = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {map_handle}, "
        f"%dx.types.ResourceProperties {{ i32 7, i32 {map_props} }})",
    ]
    em = Emitter("sc.ie")
    fi = em.new("uitofp i32 %mod.sc.ii to float")
    fj = em.new(f"uitofp i32 {tid[1]} to float")
    block = em.mul("%mod.sc.isize", 1.0 / n)  # texels per image pixel (8 for a 1536^2 map)
    x0, y0 = em.mul(fi, block), em.mul(fj, block)
    sub = em.mul(block, 1.0 / SHADOW_CELL_TAPS)
    hi = em.sub("%mod.sc.isize", 1.0)
    out += em.lines
    best, least = "0.000000e+00", "2.000000e+00"
    for a in range(SHADOW_CELL_TAPS):
        for b in range(SHADOW_CELL_TAPS):
            e2 = Emitter(f"sc.it{a}_{b}.")
            tx = e2.max(e2.min(e2.mad(sub, a + 0.5, x0), hi), 0.0)
            ty = e2.max(e2.min(e2.mad(sub, b + 0.5, y0), hi), 0.0)
            q = f"%mod.sc.it{a}_{b}."
            out += e2.lines + [
                f"  {q}ix = fptosi float {tx} to i32",
                f"  {q}iy = fptosi float {ty} to i32",
                f"  {q}ld = call %dx.types.ResRet.f32 @dx.op.textureLoad.f32(i32 66, %dx.types.Handle %mod.sc.imap, "
                f"i32 0, i32 {q}ix, i32 {q}iy, i32 %mod.sc.ik, i32 undef, i32 undef, i32 undef)",
                f"  {q}v = extractvalue %dx.types.ResRet.f32 {q}ld, 0",
                f"  {q}m = call float @dx.op.binary.f32(i32 35, float {best}, float {q}v)",
                f"  {q}nz = fcmp fast ogt float {q}v, 0.000000e+00",
                f"  {q}w = select i1 {q}nz, float {q}v, float 2.000000e+00",
                f"  {q}l = call float @dx.op.binary.f32(i32 36, float {least}, float {q}w)",
            ]
            best, least = f"{q}m", f"{q}l"
    out += [
        f"  %mod.sc.ilo = fcmp fast olt float {least}, 1.500000e+00",
        f"  %mod.sc.ilv = select i1 %mod.sc.ilo, float {least}, float 0.000000e+00",
        f"  %mod.sc.in0 = mul i32 %mod.sc.ik, {n}",
        f"  %mod.sc.in1 = add i32 %mod.sc.in0, {tid[1]}",
        f"  %mod.sc.in2 = mul i32 %mod.sc.in1, {n}",
        "  %mod.sc.in = add i32 %mod.sc.in2, %mod.sc.ii",
        "  %mod.sc.io0 = shl i32 %mod.sc.in, 3",
        f"  %mod.sc.io = add i32 %mod.sc.io0, {DEBUG_REGION_SHADOW_IMAGE + 16}",
        "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u, i32 %mod.sc.io, i32 undef, "
        f"float {best}, float %mod.sc.ilv, float undef, float undef, i8 3, i32 4)",
        "  br label %mod.sc.mask0",
        "",
        "mod.sc.mask0:",
        f"  %mod.sc.mx7 = and i32 {tid[0]}, {SHADOW_MASK_STEP - 1}",
        f"  %mod.sc.my7 = and i32 {tid[1]}, {SHADOW_MASK_STEP - 1}",
        "  %mod.sc.mxy7 = or i32 %mod.sc.mx7, %mod.sc.my7",
        "  %mod.sc.mon = icmp eq i32 %mod.sc.mxy7, 0",
        f"  %mod.sc.mx = udiv i32 {tid[0]}, {SHADOW_MASK_STEP}",
        f"  %mod.sc.my = udiv i32 {tid[1]}, {SHADOW_MASK_STEP}",
        f"  %mod.sc.mxi = icmp ult i32 %mod.sc.mx, {SHADOW_MASK_STRIDE}",
        f"  %mod.sc.myi = icmp ult i32 %mod.sc.my, {SHADOW_MASK_ROWS}",
        "  %mod.sc.mi = and i1 %mod.sc.mxi, %mod.sc.myi",
        "  %mod.sc.mg = and i1 %mod.sc.mon, %mod.sc.mi",
        "  %mod.sc.mq = and i1 %mod.sc.on9, %mod.sc.mg",
        "  br i1 %mod.sc.mq, label %mod.sc.mask, label %mod.sc.end",
        "",
        "mod.sc.mask:",
        f"  %mod.sc.mn0 = mul i32 %mod.sc.my, {SHADOW_MASK_STRIDE}",
        "  %mod.sc.mn = add i32 %mod.sc.mn0, %mod.sc.mx",
        "  %mod.sc.mo0 = shl i32 %mod.sc.mn, 2",
        f"  %mod.sc.mo = add i32 %mod.sc.mo0, {DEBUG_REGION_SHADOW_MASK + 16}",
        "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u, i32 %mod.sc.mo, i32 undef, "
        f"float {visibility}, float undef, float undef, float undef, i8 1, i32 4)",
        "  br label %mod.sc.end",
        "",
    ]
    assert DEBUG_REGION_SHADOW_IMAGE + 16 + 4 * n * n * 8 <= DEBUG_REGION_SHADOW_MASK
    return out


def patch_shadow_capture(text: str) -> tuple[str, str]:
    """ch_deferred_shadows: on capture (DebugCapture bit 0), dump the sun
    shadow constants and the shadow-map depths around the camera into the
    debug buffer (u0 space50), for analysing the aircraft's shadow. Appended
    after the shader's own output, so its result is unchanged.

    The shadow cbuffer is found by its size (720 bytes). Per cascade we use a
    block of five registers whose rows 0-2 map view space to shadow-map u, v
    and depth; c40.x is the map size and c42.x the cascade count. The grid: per cascade, 16 x 16 cells around
    the camera's own shadow-map position (the view-space origin), 6 m wide
    (at most 1/16 of the map, so the small cascades are covered whole); each
    holds the maximum depth of 8 x 8 loads across it, so no occluder in the
    window slips between samples (an empty map reads 0). With bit 3 too (the
    2 MB buffer), every cascade whole as an image and the pass's output on
    screen (shadow_image_lines)."""
    ir = Ir(text)
    shadow_cb = [h for h, (_, size) in ir.cbs.items() if size == 720]
    need(len(shadow_cb) == 1, f"{len(shadow_cb)} 720-byte shadow cbuffers")
    cb = shadow_cb[0]
    glob = [h for h, (_, size) in ir.cbs.items() if size == 4800]
    need(len(glob) == 1, f"{len(glob)} Global cbuffers")
    cmp = re.search(r"@dx\.op\.sampleCmpLevelZero\.f32\(i32 65, %dx\.types\.Handle (%[\w.]+),", text)
    need(cmp, "no shadow-map comparison sample")
    annot = re.search(rf"^\s+{re.escape(cmp[1])} = call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, "
                      rf"%dx\.types\.Handle (%[\w.]+), %dx\.types\.ResourceProperties \{{ i32 7, i32 (\d+) \}}\)",
                      text, re.M)
    need(annot, "the shadow map is not a Texture2DArray")
    map_handle, map_props = annot[1], annot[2]
    tids = re.findall(r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([01])\)", text, re.M)
    tid = {int(c): n for n, c in tids}
    need(sorted(tid) == [0, 1], "no 2D thread id")
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    need(len(rets) == 1, f"{len(rets)} returns")
    # the pass's output, stored at the thread's own pixel just before the return
    store = re.match(r"\s+call void @dx\.op\.textureStore\.f32\(i32 67, %dx\.types\.Handle [%\w.]+, "
                     r"i32 ([%\w.]+), i32 ([%\w.]+), i32 undef, float ([%\w.]+),", ir.lines[rets[0] - 1])
    need(store and store[1] == tid[0] and store[2] == tid[1], "the output isn't stored at the thread's pixel "
         "right before the return")
    visibility = store[3]

    t = "%dx.types.CBufRet.f32"
    out = [
        "  %mod.sc.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        "  %mod.sc.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.sc.uh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
        f"  %mod.sc.r0 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)",
        f"  %mod.sc.f0 = extractvalue {t} %mod.sc.r0, 0",
        f"  %mod.sc.f1 = extractvalue {t} %mod.sc.r0, 1",
        "  %mod.sc.flags = bitcast float %mod.sc.f0 to i32",
        "  %mod.sc.stamp = bitcast float %mod.sc.f1 to i32",
        # bit 0: capture armed; bit 2: the add-on's debug buffer is 16 KB (older add-ons: 4 KB)
        "  %mod.sc.b0 = and i32 %mod.sc.flags, 5",
        "  %mod.sc.on = icmp eq i32 %mod.sc.b0, 5",
        f"  %mod.sc.x0 = icmp eq i32 {tid[0]}, 0",
        f"  %mod.sc.y0 = icmp eq i32 {tid[1]}, 0",
        "  %mod.sc.xy0 = and i1 %mod.sc.x0, %mod.sc.y0",
        "  %mod.sc.one = and i1 %mod.sc.on, %mod.sc.xy0",
        "  br i1 %mod.sc.one, label %mod.sc.regs, label %mod.sc.grid0",
        "",
        "mod.sc.regs:",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.sc.u, i32 0, i32 undef, "
        f"i32 {DEBUG_MAGIC}, i32 %mod.sc.stamp, i32 0, i32 0, i8 15, i32 4)",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.sc.u, i32 {DEBUG_REGION_SHADOW}, "
        "i32 undef, i32 %mod.sc.stamp, i32 43, i32 0, i32 0, i8 15, i32 4)",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.sc.u, i32 {DEBUG_REGION_SHADOW_GRID}, "
        f"i32 undef, i32 %mod.sc.stamp, i32 {4 * SHADOW_GRID * SHADOW_GRID}, i32 0, i32 0, i8 15, i32 4)",
    ]
    for r in range(43):
        out.append(f"  %mod.sc.c{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {cb}, i32 {r})")
        comps = []
        for k in range(4):
            out.append(f"  %mod.sc.c{r}.{k} = extractvalue {t} %mod.sc.c{r}, {k}")
            comps.append(f"float %mod.sc.c{r}.{k}")
        out.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u, "
                   f"i32 {DEBUG_REGION_SHADOW + 16 + 16 * r}, i32 undef, {', '.join(comps)}, i8 15, i32 4)")
    # with the 4 MB buffer (bit 4): the whole Global cbuffer, for debugging
    out += [
        "  %mod.sc.b16 = and i32 %mod.sc.flags, 16",
        "  %mod.sc.on16 = icmp ne i32 %mod.sc.b16, 0",
        "  br i1 %mod.sc.on16, label %mod.sc.glob, label %mod.sc.grid0",
        "",
        "mod.sc.glob:",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.sc.u, i32 {DEBUG_REGION_GLOBAL}, "
        f"i32 undef, i32 %mod.sc.stamp, i32 {GLOBAL_REGS}, i32 0, i32 0, i8 15, i32 4)",
    ]
    for r in range(GLOBAL_REGS):
        out.append(f"  %mod.sc.g{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {glob[0]}, i32 {r})")
        comps = []
        for k in range(4):
            out.append(f"  %mod.sc.g{r}.{k} = extractvalue {t} %mod.sc.g{r}, {k}")
            comps.append(f"float %mod.sc.g{r}.{k}")
        out.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u, "
                   f"i32 {DEBUG_REGION_GLOBAL + 16 + 16 * r}, i32 undef, {', '.join(comps)}, i8 15, i32 4)")
    out += [
        "  br label %mod.sc.grid0",
        "",
        "mod.sc.grid0:",
        f"  %mod.sc.gx = icmp ult i32 {tid[0]}, {4 * SHADOW_GRID}",
        f"  %mod.sc.gy = icmp ult i32 {tid[1]}, {SHADOW_GRID}",
        "  %mod.sc.gxy = and i1 %mod.sc.gx, %mod.sc.gy",
        "  %mod.sc.g = and i1 %mod.sc.on, %mod.sc.gxy",
        "  br i1 %mod.sc.g, label %mod.sc.grid, label %mod.sc.img0",
        "",
        "mod.sc.grid:",
        f"  %mod.sc.k = lshr i32 {tid[0]}, 4",
        f"  %mod.sc.i = and i32 {tid[0]}, 15",
        "  %mod.sc.row = mul i32 %mod.sc.k, 5",
        "  %mod.sc.row1 = add i32 %mod.sc.row, 1",
        f"  %mod.sc.m0 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {cb}, i32 %mod.sc.row)",
        f"  %mod.sc.m1 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {cb}, i32 %mod.sc.row1)",
        f"  %mod.sc.sz = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {cb}, i32 40)",
        f"  %mod.sc.size = extractvalue {t} %mod.sc.sz, 0",
    ]
    for a in range(2):
        out += [f"  %mod.sc.m{a}{k} = extractvalue {t} %mod.sc.m{a}, {k}" for k in range(4)]
    em = Emitter("sc.e")
    # texels per metre along the map's u axis, and the grid step: 6 m, but at
    # most size / 16 so the small cascades are covered whole
    tpm = em.mul(em.sqrt(em.mad("%mod.sc.m02", "%mod.sc.m02", em.mad("%mod.sc.m01", "%mod.sc.m01",
                                                                     em.mul("%mod.sc.m00", "%mod.sc.m00")))),
                 "%mod.sc.size")
    step = em.max(em.min(em.mul(tpm, SHADOW_GRID_STEP_M), em.mul("%mod.sc.size", 1.0 / SHADOW_GRID)), 1.0)
    fi = em.new("uitofp i32 %mod.sc.i to float")
    fj = em.new(f"uitofp i32 {tid[1]} to float")
    half = SHADOW_GRID / 2.0  # cell corners: the camera sits at the corner of the middle four cells
    x0 = em.mad(em.sub(fi, half), step, em.mul("%mod.sc.m03", "%mod.sc.size"))
    y0 = em.mad(em.sub(fj, half), step, em.mul("%mod.sc.m13", "%mod.sc.size"))
    sub = em.mul(step, 1.0 / SHADOW_CELL_TAPS)
    hi = em.sub("%mod.sc.size", 1.0)
    out += em.lines
    out.append(f"  %mod.sc.map = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {map_handle}, "
               f"%dx.types.ResourceProperties {{ i32 7, i32 {map_props} }})")
    # the cell's maximum depth over SHADOW_CELL_TAPS^2 loads covering it (empty = 0)
    best = "0.000000e+00"
    for a in range(SHADOW_CELL_TAPS):
        for b in range(SHADOW_CELL_TAPS):
            e2 = Emitter(f"sc.t{a}_{b}.")
            tx = e2.max(e2.min(e2.mad(sub, a + 0.5, x0), hi), 0.0)
            ty = e2.max(e2.min(e2.mad(sub, b + 0.5, y0), hi), 0.0)
            q = f"%mod.sc.t{a}_{b}."
            out += e2.lines + [
                f"  {q}ix = fptosi float {tx} to i32",
                f"  {q}iy = fptosi float {ty} to i32",
                f"  {q}ld = call %dx.types.ResRet.f32 @dx.op.textureLoad.f32(i32 66, %dx.types.Handle %mod.sc.map, "
                f"i32 0, i32 {q}ix, i32 {q}iy, i32 %mod.sc.k, i32 undef, i32 undef, i32 undef)",
                f"  {q}v = extractvalue %dx.types.ResRet.f32 {q}ld, 0",
                f"  {q}m = call float @dx.op.binary.f32(i32 35, float {best}, float {q}v)",
            ]
            best = f"{q}m"
    out += [
        f"  %mod.sc.dv = fadd fast float {best}, 0.000000e+00",
        f"  %mod.sc.n0 = mul i32 %mod.sc.k, {SHADOW_GRID * SHADOW_GRID}",
        f"  %mod.sc.n1 = mul i32 {tid[1]}, {SHADOW_GRID}",
        "  %mod.sc.n2 = add i32 %mod.sc.n0, %mod.sc.n1",
        "  %mod.sc.n = add i32 %mod.sc.n2, %mod.sc.i",
        "  %mod.sc.o0 = shl i32 %mod.sc.n, 2",
        f"  %mod.sc.o = add i32 %mod.sc.o0, {DEBUG_REGION_SHADOW_GRID + 16}",
        "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.sc.u, i32 %mod.sc.o, i32 undef, "
        "float %mod.sc.dv, float undef, float undef, float undef, i8 1, i32 4)",
        "  br label %mod.sc.img0",
        "",
        *shadow_image_lines(cb, map_handle, map_props, tid, visibility),
    ]
    # the capture blocks continue into the live window (silhouette_lines), then return
    out = [l.replace("label %mod.sc.end", "label %mod.sl.0") for l in out]
    camera_sun = cloud_shadow_at_camera(ir, visibility, glob[0])
    out += [*silhouette_lines(cb, glob[0], map_handle, map_props, tid, "%mod.sc.end", camera_sun),
            "mod.sc.end:",
            "  ret void"]
    ir.lines[rets[0]:rets[0] + 1] = out
    text = finish(ir, cloud=True, debug_uav=True)
    return text, (f"shadow capture and live window: cbuffer {cb}, Global {glob[0]}, shadow map {map_handle}, "
                  f"sunlight at the camera {'from the cloud-layer shadow' if camera_sun[0] else '1 (no cloud shadow)'}")


OUTPUT_REGS = 16  # cbuffer registers dumped by patch_output_capture
OUTPUT_MASK_OFFSET = 512


def patch_output_capture(text: str, region: int) -> tuple[str, str]:
    """A compute pass that stores one value at its thread's pixel just before
    returning (e.g. ch_raymarched_shadows): on capture with DebugCapture bits 0
    and 4 (the add-on's 4 MB debug buffer), dump that value at every 8th pixel
    into the debug buffer at `region` + 512 (rows of 512), and the first 16
    registers of its smallest cbuffer (its pass parameters) at `region` + 16.
    Appended after the pass's own store, so its output is unchanged."""
    ir = Ir(text)
    tids = re.findall(r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([01])\)", text, re.M)
    tid = {int(c): n for n, c in tids}
    need(sorted(tid) == [0, 1], "no 2D thread id")
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    need(len(rets) == 1, f"{len(rets)} returns")
    store = re.match(r"\s+call void @dx\.op\.textureStore\.f32\(i32 67, %dx\.types\.Handle [%\w.]+, "
                     r"i32 ([%\w.]+), i32 ([%\w.]+), i32 [%\w.]+, float ([%\w.]+),", ir.lines[rets[0] - 1])
    need(store and store[1] == tid[0] and store[2] == tid[1], "the output isn't stored at the thread's pixel "
         "right before the return")
    need(region % 16 == 0 and region + OUTPUT_MASK_OFFSET + 4 * SHADOW_MASK_STRIDE * SHADOW_MASK_ROWS <= 4 << 20,
         f"region {region:#x} doesn't fit the 4 MB debug buffer")
    small = sorted((size, h) for h, (_, size) in ir.cbs.items() if size <= 16 * OUTPUT_REGS)
    t = "%dx.types.CBufRet.f32"
    out = [
        "  %mod.oc.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        "  %mod.oc.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.oc.uh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
        f"  %mod.oc.r0 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)",
        f"  %mod.oc.f0 = extractvalue {t} %mod.oc.r0, 0",
        f"  %mod.oc.f1 = extractvalue {t} %mod.oc.r0, 1",
        "  %mod.oc.flags = bitcast float %mod.oc.f0 to i32",
        "  %mod.oc.stamp = bitcast float %mod.oc.f1 to i32",
        # bit 0: capture armed; bit 4: the add-on's debug buffer is 4 MB
        "  %mod.oc.b = and i32 %mod.oc.flags, 17",
        "  %mod.oc.on = icmp eq i32 %mod.oc.b, 17",
        f"  %mod.oc.x0 = icmp eq i32 {tid[0]}, 0",
        f"  %mod.oc.y0 = icmp eq i32 {tid[1]}, 0",
        "  %mod.oc.xy0 = and i1 %mod.oc.x0, %mod.oc.y0",
        "  %mod.oc.one = and i1 %mod.oc.on, %mod.oc.xy0",
        "  br i1 %mod.oc.one, label %mod.oc.hdr, label %mod.oc.mask0",
        "",
        "mod.oc.hdr:",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle %mod.oc.u, i32 {region}, i32 undef, "
        f"i32 %mod.oc.stamp, i32 {SHADOW_MASK_STRIDE}, i32 {SHADOW_MASK_ROWS}, i32 {small[0][0] if small else 0}, "
        "i8 15, i32 4)",
    ]
    if small:
        size, cb = small[0]
        for r in range(min(OUTPUT_REGS, size // 16)):
            out.append(f"  %mod.oc.c{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {cb}, i32 {r})")
            comps = []
            for k in range(4):
                out.append(f"  %mod.oc.c{r}.{k} = extractvalue {t} %mod.oc.c{r}, {k}")
                comps.append(f"float %mod.oc.c{r}.{k}")
            out.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.oc.u, "
                       f"i32 {region + 16 + 16 * r}, i32 undef, {', '.join(comps)}, i8 15, i32 4)")
    out += [
        "  br label %mod.oc.mask0",
        "",
        "mod.oc.mask0:",
        f"  %mod.oc.mx7 = and i32 {tid[0]}, {SHADOW_MASK_STEP - 1}",
        f"  %mod.oc.my7 = and i32 {tid[1]}, {SHADOW_MASK_STEP - 1}",
        "  %mod.oc.mxy7 = or i32 %mod.oc.mx7, %mod.oc.my7",
        "  %mod.oc.mon = icmp eq i32 %mod.oc.mxy7, 0",
        f"  %mod.oc.mx = udiv i32 {tid[0]}, {SHADOW_MASK_STEP}",
        f"  %mod.oc.my = udiv i32 {tid[1]}, {SHADOW_MASK_STEP}",
        f"  %mod.oc.mxi = icmp ult i32 %mod.oc.mx, {SHADOW_MASK_STRIDE}",
        f"  %mod.oc.myi = icmp ult i32 %mod.oc.my, {SHADOW_MASK_ROWS}",
        "  %mod.oc.mi = and i1 %mod.oc.mxi, %mod.oc.myi",
        "  %mod.oc.mg = and i1 %mod.oc.mon, %mod.oc.mi",
        "  %mod.oc.mq = and i1 %mod.oc.on, %mod.oc.mg",
        "  br i1 %mod.oc.mq, label %mod.oc.mask, label %mod.oc.end",
        "",
        "mod.oc.mask:",
        f"  %mod.oc.mn0 = mul i32 %mod.oc.my, {SHADOW_MASK_STRIDE}",
        "  %mod.oc.mn = add i32 %mod.oc.mn0, %mod.oc.mx",
        "  %mod.oc.mo0 = shl i32 %mod.oc.mn, 2",
        f"  %mod.oc.mo = add i32 %mod.oc.mo0, {region + OUTPUT_MASK_OFFSET}",
        "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.oc.u, i32 %mod.oc.mo, i32 undef, "
        f"float {store[3]}, float undef, float undef, float undef, i8 1, i32 4)",
        "  br label %mod.oc.end",
        "",
        "mod.oc.end:",
        "  ret void",
    ]
    ir.lines[rets[0]:rets[0] + 1] = out
    return finish(ir, debug_uav=True), f"output capture at {region:#x}" + (
        f", cbuffer {small[0][1]} ({small[0][0]} bytes)" if small else "")


# ---- Cloud-generator capture: the weather volume and its inputs
# With DebugCapture bits 0 and 6 (capture armed, the add-on's 16 MB debug
# buffer), every ch_cloudDensity variant dumps from CLOUD_GEN_REGION (bytes):
#   0         i32 stamp, version, flags (1: the textures were dumped), N (threads per axis)
#   16        i32 x 4 per texture: getDimensions (w, h, d, levels) of t4, t5, t6, t7, t2, t3
#   128       User (cb0) registers 0..63;  1152: PostProcess (cb2) registers 0..51
#   2048      t7 texels 0..255 (.x, f32): the coverage curve
#   0x1000    t5 (the weather map, keyframe 0) texels (0..255, 0..255, 0..31) as u8, 32 B per column
#   0x201000  t6 (keyframe 1), the same
#   0x401000  t4 (the shape noise) texels (0..127, 0..127, 0..31) as RGBA8, 128 B per column
#   0x601000  the output at the 128 x 128 columns around the centre, RGBA8 per slice, 128 B per column
#   0x801000  ... and at every 4th column (128 x 128)
#   0xA01000  t2, t3 (precipitation keyframes) texels (0..255, 0..255) .x as f32, 256 KB each
#   0xA81000  per column of the centre window: float4 (local terrain t1.x, global terrain H, the METAR
#             anchor's weight, its distance to the station in m; 0, 0 without anchoring)
#   3072      the cloud constants C0..C35 as the shader sees them (9 registers)
# That is the live-weather family (flag 1: the weather map). The layer family
# (flag 2: weather presets and injected weather such as Active Sky) has its noise in
# t2 and its coverage curve in t3, dumped at the same places (getDimensions in
# the t4 and t7 slots); where it also binds a 2D map t4 (flag 4), that map's
# texels (0..255, 0..255) go to 0x1000 as RGBA f32 (16 B each), its size in
# the t2 slot.
CLOUD_GEN_REGION = 0x400000
CG_DIMS, CG_USER, CG_POST, CG_LUT = 16, 128, 1152, 2048
CG_MAP = (0x1000, 0x201000)
CG_NOISE, CG_VOL, CG_VOLSUB, CG_PRECIP, CG_COLUMNS = 0x401000, 0x601000, 0x801000, 0xA01000, 0xA81000
# the METAR anchoring's station table (apply_metar_anchor): written by the add-on,
# not by the capture, but inside the captured range so captures carry it
CG_ANCHOR, CG_END = 0xAC1000, 0xAC3000
CG_CLOUD = 3072
CG_USER_REGS, CG_POST_REGS = 64, 52
CG_MAP_N, CG_NOISE_N, CG_VOL_N, CG_LUT_N = 256, 128, 128, 256
CG_SLICES = 32
CG_VERSION = 1
CG_DIM_TEXTURES = (4, 5, 6, 7, 2, 3)  # the getDimensions slots, named after the live layout
# Generator families: t register -> shape (2 Texture2D, 4 Texture3D), and which register holds what.
CG_LAYOUTS = {
    "weather map": {"flag": 1, "shapes": {2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 2}, "noise": 4, "lut": 7,
                    "maps": (5, 6), "precip": (2, 3), "dims": (4, 5, 6, 7, 2, 3)},
    "layers": {"flag": 2, "shapes": {2: 4, 3: 2}, "noise": 2, "lut": 3, "maps": (), "precip": (),
               "dims": (2, None, None, 3, 4, None)},
}
CG_MAP2D_FLAG = 4
DEBUG_BUFFER_16MB = 64  # DebugCapture bit 6
DEBUG_STORMS_OFF = 256  # DebugCapture bit 8: no thunderstorm cells (tunables.ini C32 <= 0)
# The renderer's own User cbuffer (ch_volumetric_clouds_render): 64 registers
# at CLOUD_USER_REGION + 16, stamp at + 0, on capture with bit 4.
CLOUD_USER_REGION = 0x3E2000
CLOUD_USER_REGS = 64
# ... then its sky light: elements 0 and 1 of the stride-144 SH
# StructuredBuffer (R, G, B, A, 9 coefficients each), raw.
CLOUD_SH_REGION = CLOUD_USER_REGION + 16 + 16 * CLOUD_USER_REGS
CLOUD_SH_ELEMENTS, CLOUD_SH_STRIDE = 2, 144
assert CLOUD_SH_REGION + CLOUD_SH_ELEMENTS * CLOUD_SH_STRIDE <= CLOUD_GEN_REGION
assert CLOUD_GEN_REGION + CG_END <= 16 << 20

# ---- Cloud types (live-weather family). With DebugCapture bit 7 (the 20 MB
# buffer) the generator classifies the slices of one column per cell of a
# TYPES_N x TYPES_N grid over the volume (the first thread of each cell) and
# writes their type weights from TYPES_REGION (bytes):
#   +0    uint4 (TYPES_MAGIC, frame, N (threads per axis), f32 64 / N), from the
#         centre thread; the layer family writes 0 over the magic
#   +16   per slice k, row y, column x (x innermost: 4 (TYPES_N (TYPES_N k + y)
#         + x)) RGBA8: the weights of stratocumulus, stratus, altocumulus and
#         altostratus. The rest is cumulus (with towering cumulus, CB, and
#         cirrus, which stays as it is).
# The classification is by layer: a run of slices with a weather-map value
# above TYPES_IN_LAYER_C, its base (above the column's terrain), depth and
# cover (the run's largest value), each test a smoothstep (the TYPES_ pairs):
#   low = 1 - S(base, LOW_BASE), mid = (1 - low) (1 - S(base MSL, C18 - ICE_BLEND, C18)),
#   broken = S(cover, BROKEN), deep = S(depth, DEEP);
#   St = low (1 - S(base, ST_BASE)) (1 - S(depth, ST_DEPTH)) at any cover
#        (broken: a stratus deck; FEW/SCT: stratus fractus, the ragged scraps
#        of a low deck, not cumulus),
#   Sc = broken (low (1 - S(depth, SC_DEPTH)) - St),
#   As = mid (1 - deep) broken S(depth, AS_DEPTH), Ac = mid (1 - deep) - As.
# Other scattered low cloud is cumulus. A slice just outside a layer takes its
# neighbour's weights (below first), as the renderer's filtering reaches it.
# The renderer reads the grid in its view march (apply_cloud_types).
TYPES_REGION = 0x1000000
TYPES_N, TYPES_SLICES = 128, 32
TYPES_MAGIC = 0x45505954  # 'TYPE'
DEBUG_BUFFER_TYPES = 128  # DebugCapture bit 7: the debug buffer is 20 MB
TYPES_IN_LAYER_C = 0.1    # ~1 okta (notes/cloud-shapes.md 4d)
TYPES_BROKEN = (0.40, 0.52)
TYPES_LOW_BASE = (2000.0, 3000.0)
TYPES_ST_BASE = (450.0, 750.0)
TYPES_ST_DEPTH = (500.0, 800.0)
TYPES_SC_DEPTH = (900.0, 1400.0)
TYPES_AS_DEPTH = (400.0, 800.0)
TYPES_DEEP = (2500.0, 3500.0)
TYPES_ICE_BLEND_M = 1500.0
assert TYPES_REGION >= CLOUD_GEN_REGION + CG_END
assert TYPES_REGION + 16 + 4 * TYPES_N * TYPES_N * TYPES_SLICES <= 20 << 20
# ... followed by the storm cells' anvils on the same grid, for the renderer's cirrus: per cell
# float2 (the anvil level (m), its cover 0..1), from the same thread (apply_cb_towers). Where the
# cover exceeds CI_MIN_COV the renderer centres MSFS's cirrus band on that level and raises the
# cirrus cover to it, so the anvil's top and frayed edge are MSFS's own ice cloud: its streak
# textures, relief and wind drift.
ANVIL_REGION = TYPES_REGION + 16 + 4 * TYPES_N * TYPES_N * TYPES_SLICES
CI_MIN_COV = 0.01
assert ANVIL_REGION % 16 == 0 and ANVIL_REGION + 8 * TYPES_N * TYPES_N <= 20 << 20
# ... and the storm towers' marks for the renderer's sky light: per cell float2 (the mark 0..1, the
# column's storm base (m)), same thread (apply_cb_towers; CB_SIDE_AMBIENT).
TOWER_REGION = ANVIL_REGION + 8 * TYPES_N * TYPES_N
assert TOWER_REGION + 8 * TYPES_N * TYPES_N <= 20 << 20
assert TOWER_REGION + 8 * TYPES_N * TYPES_N <= CAMVOL_TINT_REGION
assert CAMVOL_TINT_REGION + 16 * CAMVOL_N[0] * CAMVOL_N[1] * CAMVOL_N[2] <= 20 << 20

RES_CLASS = {"t": 0, "u": 1, "cb": 2, "s": 3}


def binding_handle(text: str, cls: str, reg: int) -> str | None:
    """The createHandleFromBinding value of register `reg` of class cls (space 0)."""
    c = RES_CLASS[cls]
    for m in re.finditer(rf"^\s+({V}) = call %dx\.types\.Handle @dx\.op\.createHandleFromBinding\(i32 217, "
                         r"%dx\.types\.ResBind (zeroinitializer|\{ i32 (\d+), i32 \d+, i32 (\d+), i8 (\d+) \})",
                         text, re.M):
        if m[2] == "zeroinitializer":
            lo, space, k = 0, 0, 0
        else:
            lo, space, k = int(m[3]), int(m[4]), int(m[5])
        if (k, lo, space) == (c, reg, 0):
            return m[1]
    return None


def annotated(text: str, cls: str, reg: int, name: str, lines: list) -> str | None:
    """Append our own annotateHandle for that register (with the stock
    properties of its first annotation) and return its name."""
    raw = binding_handle(text, cls, reg)
    if raw is None:
        return None
    m = re.search(rf"@dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle {re.escape(raw)}, "
                  r"(%dx\.types\.ResourceProperties \{ i32 -?\d+, i32 -?\d+ \})\)", text)
    if m is None:
        return None
    lines.append(f"  {name} = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {raw}, {m[1]})")
    return name


def srv_shapes(text: str) -> dict:
    """t register (space 0) -> resource shape (2 Texture2D, 4 Texture3D, 5 TextureCube)."""
    res = re.search(r"^!dx\.resources = !\{!(\d+)\}$", text, re.M)
    lists = re.search(rf"^!{res[1]} = !\{{(.*)\}}$", text, re.M)
    srv = lists[1].split(",")[0].strip()
    if srv == "null":
        return {}
    shapes = {}
    for e in re.search(rf"^{re.escape(srv)} = !\{{(.*)\}}$", text, re.M)[1].split(","):
        m = re.search(rf"^{re.escape(e.strip())} = !\{{i32 \d+, .*?, !\"[^\"]*\", i32 (\d+), i32 (\d+), "
                      r"i32 \d+, i32 (\d+),", text, re.M)
        if m and m[1] == "0":
            shapes[int(m[2])] = int(m[3])
    return shapes


def pack_unorm8(vals, tag: str, lines: list) -> str:
    """Four floats (IR values or literals) packed as RGBA8 UNORM, as the
    hardware stores them (round(sat(v) * 255)); returns the i32."""
    const, parts = 0, []
    for c, v in enumerate(vals):
        if not v.startswith("%"):
            const |= int(round(min(max(literal_value(v), 0.0), 1.0) * 255)) << (8 * c)
            continue
        n = f"%mod.{tag}{c}"
        lines += [f"  {n}s = call float @dx.op.unary.f32(i32 7, float {v})",
                  f"  {n}m = fmul fast float {n}s, 2.550000e+02",
                  f"  {n}a = fadd fast float {n}m, 5.000000e-01",
                  f"  {n}i = fptoui float {n}a to i32"]
        if c:
            lines.append(f"  {n}h = shl i32 {n}i, {8 * c}")
        parts.append(f"{n}h" if c else f"{n}i")
    acc = str(const)
    for k, p in enumerate(parts):
        lines.append(f"  %mod.{tag}o{k} = or i32 {acc}, {p}")
        acc = f"%mod.{tag}o{k}"
    return acc


def store_words(uav: str, offset: str, words, lines: list, tag: str):
    """Store i32 words at a byte offset (an i32 value or literal), 4 per store."""
    for g in range(0, len(words), 4):
        chunk = list(words[g:g + 4]) + ["undef"] * (4 - len(words[g:g + 4]))
        mask = (1 << min(4, len(words) - g)) - 1
        if offset.startswith("%"):
            o = f"%mod.{tag}w{g}"
            lines.append(f"  {o} = add i32 {offset}, {4 * g}")
        else:
            o = str(int(offset) + 4 * g)
        lines.append(f"  call void @dx.op.rawBufferStore.i32(i32 140, %dx.types.Handle {uav}, i32 {o}, i32 undef, "
                     + ", ".join(f"i32 {w}" for w in chunk) + f", i8 {mask}, i32 4)")


def store_cbuffer(uav: str, handle: str, regs: int, offset: int, lines: list, tag: str):
    t = "%dx.types.CBufRet.f32"
    for r in range(regs):
        lines.append(f"  %mod.{tag}{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {handle}, i32 {r})")
        comps = []
        for k in range(4):
            lines.append(f"  %mod.{tag}{r}.{k} = extractvalue {t} %mod.{tag}{r}, {k}")
            comps.append(f"float %mod.{tag}{r}.{k}")
        lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle {uav}, i32 {offset + 16 * r}, "
                     f"i32 undef, {', '.join(comps)}, i8 15, i32 4)")


def capture_flag_lines(tag: str, bits: int) -> list[str]:
    """%mod.<tag>.on: the capture is armed with `bits` set; %mod.<tag>.stamp."""
    t = "%dx.types.CBufRet.f32"
    return [f"  %mod.{tag}.r0 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)",
            f"  %mod.{tag}.f0 = extractvalue {t} %mod.{tag}.r0, 0",
            f"  %mod.{tag}.f1 = extractvalue {t} %mod.{tag}.r0, 1",
            f"  %mod.{tag}.flags = bitcast float %mod.{tag}.f0 to i32",
            f"  %mod.{tag}.stamp = bitcast float %mod.{tag}.f1 to i32",
            f"  %mod.{tag}.b = and i32 %mod.{tag}.flags, {bits}",
            f"  %mod.{tag}.on = icmp eq i32 %mod.{tag}.b, {bits}"]


# ---- METAR anchoring: near METAR stations, MSFS's
# live weather map is blended toward the layers they report. The add-on's
# weather feed keeps up to ANCHOR_STATIONS stations (the nearest one, the ones
# passed, the ones ahead: addon/src/cloud_stations.h) and writes them, already
# resolved per slice, into the debug buffer at ANCHOR_TABLE; the generator
# reads it while DebugCapture bit 6 (the 16 MB buffer) is set:
#   +0    uint4 (ANCHOR_MAGIC, stations in use, ANCHOR_STATIONS, 0)
#   +16   per station float4 (x, y, z, weight): its direction in the planet
#         frame (x = 0 N 0 E, y = 0 N 90 E, z = north) and its weight 0..1,
#         which fades it in and out
#   +16 + 16 ANCHOR_STATIONS, per station 32 rows (one per slice) float4
#         (C, a, deck, smooth): the slice's weather-map value; how much the
#         station describes it (1 below what its METAR can see, 0 above,
#         where MSFS's own map stays); how flat-topped (stratiform kinds) and
#         how far toward the smooth noise channel (stratus, altostratus).
#         Crossfades between METARs happen in the add-on, in these rows.
# Cloud constants: C20 strength (0..1, ini), C21 radius (km; 20 if <= 0): a
# station has full weight within it, a Gaussian fade of the same width beyond.
# Per column and slice, with g_i = C20 weight_i fade(d_i) and the stations'
# rows: the anchored share W = 1 - prod(1 - g_i a_i), and the values blended
# toward sum(b_i v_i) / sum(b_i) with b_i = g_i a_i / (d_i^2 + ANCHOR_IDW_KM^2)
# (inverse-distance weighting: between stations a smooth transition, at a
# station its own METAR).
ANCHOR_STATIONS = 8
ANCHOR_ROWS = 32
ANCHOR_MAGIC = 0x52484341  # 'ACHR'
ANCHOR_TABLE = CLOUD_GEN_REGION + CG_ANCHOR
ANCHOR_IDW_KM = 5.0
assert 16 + 16 * ANCHOR_STATIONS * (1 + ANCHOR_ROWS) <= CG_END - CG_ANCHOR
# The haze field (addon/src/cloud_stations.h): after the stations' rows, per station two float4,
# (T1 boundary-layer top km MSL, T3, T4, T5 km) and (T6, T10, counts, 0): the station's haze
# (haze_mapping.h, at its elevation), blended into tunables.ini's by T13 and crossfaded between
# METARs; counts 0 leaves it out (its METAR has no visibility). While the GPU's table has them
# the add-on sets DebugCapture bit 9 (DEBUG_HAZE_FIELD,
# with bit 6: the buffer bound). The patched atmosphere passes (manifest "field") then take T1,
# T3-T6 and T10 at each march sample from the stations by inverse distance,
# b_i = weight_i counts_i / (d_i^2 + HAZE_IDW_KM^2), d_i on the sphere from the sample's planet direction
# (emit_haze_field); elsewhere, and in the LUT passes, the ModParams values: the add-on's same
# weighting at the aircraft.
HAZE_ROWS = ANCHOR_TABLE + 16 + 16 * ANCHOR_STATIONS * (1 + ANCHOR_ROWS)
HAZE_ROW_BYTES = 32
HAZE_MAGIC = 0x455A4148  # 'HAZE': header word 3 while the add-on writes the rows (cloud_stations.h)
HAZE_IDW_KM = 10.0  # (cloud_stations.h kHazeIdwKm: 15 diluted a station's own report ~18 % at the station)
DEBUG_HAZE_FIELD = 512
assert HAZE_ROWS + HAZE_ROW_BYTES * ANCHOR_STATIONS <= CLOUD_GEN_REGION + CG_END
# The in-cloud fog's floor (cloud_stations.h kFogFloorOffset), after the haze rows: float (m MSL), uint
# FOG_FLOOR_MAGIC while the add-on has one: the nearest METAR station's lowest reported cloud base (or vertical
# visibility; 5,000 ft with none reported) above its elevation. ch_volumetric_clouds_render's density near the camera
# fades in over NEAR_FOG_FLOOR_FADE_M above it. The weather volume's slices are 80-110 m thick near the ground, so
# a low deck can start a slice below its reported base, and its edge ramp fades it in below that: OVC004 at EDDF
# (111 m) starts some 30 m above the field (slice 3, from 141 m MSL), and the fog took a camera there for the
# inside of the cloud (2,900 m of mist under the deck became ~20 m; capture 637 at EDDW: OVC003 from 62 m MSL).
FOG_FLOOR = HAZE_ROWS + HAZE_ROW_BYTES * ANCHOR_STATIONS
FOG_FLOOR_MAGIC = 0x524F4C46  # 'FLOR'
# Since 14 Dec never on the ground (issue 73, and reports with live weather: a mist layer on the ground with a cloud's
# density wherever the floor was missing or below the ground). The add-on always writes a floor once it knows the
# ground under the aircraft (cloud_stations.h density_floor_at): that ground + a clearance (150 m), or the reported
# base where that is higher; from the ground up only with fog or an obscured sky reported at the aircraft's own
# station, from a low BKN/OVC base with that. After the magic: float fade (m, the density fades in over it above the
# floor; NEAR_FOG_FLOOR_FADE_M if 0), float the ground's floor (ground + clearance), which the layers' floor
# (LAYER_FLOOR) never goes below. With the buffer bound and no floor written yet, the sim's clouds (FOG_FLOOR_NONE_M).
FOG_FLOOR_NONE_M = 1e30
assert FOG_FLOOR + 16 <= CLOUD_GEN_REGION + CG_END
# ... but the METARs describe the live weather only. With layer weather (presets, injected weather: Active Sky) the
# generator's layer family writes its own from the layers it's given, the lowest covered layer's base (m MSL; above
# the terrain at the camera's column where the layers are given so, User 6.w > 0; LAYER_FLOOR_NONE_M with none
# covered), from the centre thread with DebugCapture bit 7, right after the add-on's table (which doesn't reach it):
# float floor, uint LAYER_FLOOR_MAGIC, uint frame (DebugCapture >> 16), 0. The renderer takes it while it's at most
# LAYER_FLOOR_FRESH_FRAMES old (the generator runs every ~25 frames), else the METAR floor. The live-weather family's
# centre thread wipes its magic every run: the frame stamp's 16 bits wrap every 65,536 frames (~18 min), and a record
# left from the world map's preset weather read as fresh again then (capture 639: 28,727 frames old at EDDW).
LAYER_FLOOR = FOG_FLOOR + 16
LAYER_FLOOR_MAGIC = 0x5259414C  # 'LAYR'
LAYER_FLOOR_FRESH_FRAMES = 300
LAYER_FLOOR_NONE_M = 1e30
assert LAYER_FLOOR + 16 <= CLOUD_GEN_REGION + CG_END
ANCHOR_RADIUS_DEFAULT_M = 20000.0
# decks: the share of MSFS's dome taper removed (1 = a geometrically flat top) and
# how far toward the smooth noise channel smooth decks go (1 = the smooth channel only)
DECK_FLATTEN = 0.7
DECK_SMOOTH = 0.6
# TYPE_DECKS: MSFS's own layers (where no METAR describes the slice) flatten the same way where
# the cloud types call them stratiform: stratocumulus, stratus, altocumulus and altostratus get
# the flat top, stratus and altostratus the smooth channel, by the cloud types' strength C23.
# Without it MSFS's own decks above what the METARs see kept cumulus domes: altocumulus looked
# like small cumulus, altostratus like dunes (captures 223, 224).
# DECK_SLOPE: a flattened deck's shape is uniform up to its top slice, barely inside the surface
# (s ~ +0.01), and the slice above, outside the layer, is far outside (s ~ -0.3: beyond the
# renderer's erosion band, s > -0.075). So the erosion cut every cell off at the top slice's
# centre: flat tops at one altitude above vertical walls (capture 228). apply_deck_tops lets s
# drop by at most DECK_SLOPE per slice going up from a flattened slice; the erosion then shapes
# the tops over the next slice (relief up to ~0.8 slice: ~200 m at 1 km, ~400 m at 4 km).
DECK_SLOPE = 0.04
# ... and a deck's top slice (if it has more than one) at most C 0.91 and from MSFS's
# cellular channel (about 75 % covered over an overcast), so the top has lumps and
# dimples one slice high instead of being a plane at a slice boundary. Applied by the add-on (cloud_anchor.h kDeckTopC) in
# the rows; here for the tests.
DECK_TOP_C = 0.91
ANCHOR_MIN_RADIUS_M = 1000.0
EARTH_RADIUS_M = 6371000.0
WEATHER_SLICES = 31


def find_weather_values(ir: Ir) -> dict:
    """Slice k -> its weather-map value C_k: the blend of the two weather-map
    keyframes by PostProcess[6].x. The slice comes from the lookup's third
    coordinate, (k + 0.5) / 32. The blend factor is checked because other
    blends match the same pattern."""
    post = {h for h, (_, size) in ir.cbs.items() if size == 832}

    def keyframe_lerp(v):
        return v in ir.extracts and ir.extracts[v][1] == 0 and ir.extracts[v][0] in ir.loads and             ir.loads[ir.extracts[v][0]] == (next(iter(post), None), 6)

    found = {}
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fadd":
            continue
        for m, e0 in ((a, b), (b, a)):
            if m not in ir.binops or ir.binops[m][0] != "fmul" or e0 not in ir.resret or ir.resret[e0][1] != 0:
                continue
            if not any(keyframe_lerp(o) for o in ir.binops[m][1:]):
                continue
            diffs = [o for o in ir.binops[m][1:] if o in ir.binops and ir.binops[o][0] == "fsub"]
            if not diffs or ir.binops[diffs[0]][2] != e0 or ir.binops[diffs[0]][1] not in ir.resret:
                continue
            sample = ir.lines[ir.defs[ir.resret[e0][0]]]
            mm = re.search(r"@dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle \S+, %dx\.types\.Handle \S+, "
                           r"float \S+, float \S+, float ([0-9.e+-]+),", sample)
            if not mm:
                continue
            k = round(float(mm[1]) * 32 - 0.5)
            if 0 <= k < WEATHER_SLICES and abs(float(mm[1]) - (k + 0.5) / 32) < 1e-6:
                need(k not in found or found[k] == name, f"slice {k}: two weather values ({found.get(k)}, {name})")
                found[k] = name
    return found


def find_planet_direction(ir: Ir):
    """The column's direction from the Earth's centre, (x, y, z): the
    coordinates of the terrain-elevation cube lookup, which come in the order
    (y, z, x)."""
    cubes = set()
    for line in ir.lines:
        m = re.match(rf"\s+({V}) = call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle \S+, "
                     r"%dx\.types\.ResourceProperties \{ i32 5, ", line)
        if m:
            cubes.add(m[1])
    for i, line in enumerate(ir.lines):
        m = re.match(rf"\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle "
                     rf"({V}), %dx\.types\.Handle \S+, float ({V}), float ({V}), float ({V}),", line)
        if m and m[2] in cubes:
            return m[5], m[3], m[4]
    return None


def coverage_sites(ir: Ir, values: dict) -> dict:
    """Per slice k: the coverage threshold L_k = 1.3 sat(LUT(C_k)) (from the
    coverage-curve lookup of C_k), the shape term s_k = N_k + 0.25 - L_k and,
    every slice but the first, the dome taper T_k computed from (1.25 - L_k).
    Each is found by the constants checked below."""
    def users_of(v, pred):
        return [n for n, (kind, a, b) in ir.binops.items() if v in (a, b) and pred(kind, a, b)]

    sites = {}
    for k, c in values.items():
        u = users_of(c, lambda kind, a, b: kind == "fmul" and "0x3FEFAEE420000000" in (a, b))
        need(len(u) == 1, f"slice {k}: no coverage-curve coordinate from {c}")
        u2 = users_of(u[0], lambda kind, a, b: kind == "fadd")
        need(len(u2) == 1, f"slice {k}: coverage-curve coordinate")
        sample = next((ir.def_name(i) for i in ir.users(u2[0]) if "sampleLevel" in ir.lines[i]), None)
        need(sample, f"slice {k}: no coverage-curve lookup")
        ext = next((n for n, (res, comp) in ir.resret.items() if res == sample and comp == 0), None)
        sat = next((n for n, (op, arg) in ir.unary.items() if op == OP_SATURATE and arg == ext), None)
        L = users_of(sat, lambda kind, a, b: kind == "fmul" and "0x3FF4CCCCC0000000" in (a, b)) if sat else []
        need(len(L) == 1, f"slice {k}: no coverage threshold")
        L = L[0]
        site = {"L": L}
        taper_x = users_of(L, lambda kind, a, b: kind == "fsub" and a == "1.250000e+00")
        if taper_x:
            T = users_of(taper_x[0], lambda kind, a, b: kind == "fmul")
            need(len(T) == 1, f"slice {k}: dome taper")
            site["taper"] = T[0]
        shape = users_of(L, lambda kind, a, b: kind == "fsub" and b == L and a != "1.250000e+00")
        need(len(shape) == 1, f"slice {k}: no shape term")
        site["shape"] = shape[0]
        sites[k] = site
    need(sum("taper" in s for s in sites.values()) >= WEATHER_SLICES - 1, "dome tapers missing")
    return sites


def find_deck_sites(ir: Ir, values: dict) -> dict:
    """Per slice k, the sites the deck weights change: the coverage sites
    (coverage_sites: L_k, s_k, the dome taper T_k) and the parameter t_k that
    selects the noise channel, found from s_k."""
    sites = coverage_sites(ir, values)
    for k, site in sites.items():
        found = []

        def walk(v, depth):
            if depth > 12:
                return
            if v in ir.unary:
                walk(ir.unary[v][1], depth + 1)
                return
            if v not in ir.binops:
                return
            kind, a, b = ir.binops[v]
            if kind == "fmul" and "-3.000000e+00" in (a, b):
                found.append(a if b == "-3.000000e+00" else b)
                return
            for o in (a, b):
                if o.startswith("%"):
                    walk(o, depth + 1)
        walk(ir.binops[site["shape"]][1], 0)
        need(len(set(found)) == 1, f"slice {k}: noise-channel parameter {set(found)}")
        site["t"] = found[0]
    return sites


# Specks. Where a slice's weather value C is below about one okta, MSFS's
# noise still grazes the coverage threshold here and there (s_k just above 0
# at the noise's peaks), even under a clear METAR: single-texel traces with the
# bare height profile's density, ~1e-4/m near the ground, invisible in stock.
# The optical thickness (C16, C17: (sigma / 0.01)^(1/3)) turns each into a
# solid white puff. So while it is on, s_k is lowered by SPECK_LIFT below
# SPECK_C (smoothstep in C): X_k <= -0.15, beyond the renderer's erosion band
# (s > -0.075), so no noise brings it back (notes/cloud-shapes.md 4i).
SPECK_C = (0.08, 0.15)  # C: 1 okta is ~0.17 (notes 4d)
SPECK_LIFT = 0.3


def apply_speck_suppression(ir: Ir, values: dict) -> str:
    """ch_cloudDensity, live-weather family: lower the shape term s_k of
    slices whose (anchored) weather value is below SPECK_C, while the optical
    thickness is on (C16 > 0, C0 > 0: %mod.cooff false); exactly stock
    otherwise. Lowering s (not raising L) leaves the dome taper (1.25 - L)
    alone, so it can only take cloud away."""
    sites = coverage_sites(ir, values)
    edits = []
    for k, site in sites.items():
        s = site["shape"]
        j = ir.defs[s]
        em = Emitter(f"sp{k}.")
        s0 = f"%mod.sp{k}.s0"
        w = em.sub(1.0, smoothstep(em, values[k], *SPECK_C))
        s1 = em.sub(s0, em.mul(w, SPECK_LIFT))
        edits.append((j, [ir.lines[j].replace(f"{s} = ", f"{s0} = ", 1), *em.lines,
                          f"  {s} = select i1 %mod.cooff, float {s0}, float {s1}"]))
    for i, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = new_lines
    return f"specks: {len(sites)} shape terms lowered below C {SPECK_C[1]} (with C16)"


# Cumulonimbus towers (live-weather family, while the optical thickness is on).
# MSFS's live weather has no convective towers: its cloud stops at ~9.4-11.8 km
# and its heaviest rain (50-100 mm/h) sits under the same flat top as the drier
# cloud around it (capture 181, notes/cloud-shapes.md 4j). Its rain map is
# coarse (3.9 km texels, plateaus tens of km wide), so the towers get their own
# footprint: a jittered grid fixed to latitude and longitude, one candidate per
# CB_CELL_KM cell, present with a chance and a strength set by the rain at its
# centre (CB_RAIN, mm/h). Each is a mature cell (2026-10-27; until then a
# plain domed column): an updraft tower from CB_BASE_AGL_M above the terrain
# (with a wall cloud) to a share of the tropopause (by latitude), leaning
# downwind with height, an overshooting dome over it, a flanking line of lower
# turrets and an anvil at the equilibrium level streaming downwind. A signed
# distance in x (metres / 8000, the renderer's edge scale, so its erosion noise
# roughens the surface) and a cumulus-core density in y (the anvil's thinner),
# max() with MSFS's. z and w (rain) stay MSFS's. A column sees the 3 x 3 cells
# around it: a cell reaches at most CB_REACH_M from its centre, and a centre
# lies at least CB_JITTER[0] of a cell inside its own.
CB_CELL_KM = 28.0
CB_RAIN = (8.0, 35.0)
CB_CHANCE = 0.75
CB_RADIUS_M = (2500.0, 7000.0)
CB_BASE_AGL_M = 1000.0
# Evidence: cells only where something shows a storm (the user: no supercells everywhere).
# - The METAR stations' (the add-on's table, the row the anchoring doesn't read: cloud_anchor.h
#   kStormRow): thunder 1, VCTS 0.8, CB 0.7, TCU 0.35, times the station's weight; full within
#   CB_EVIDENCE_KM[0] of the cell's centre, gone by [1]. Read whenever the table is there (bit 6),
#   with or without the anchoring (C20).
# - Very heavy rain, which stratiform cloud doesn't give: S(rate, CB_RAIN_EVIDENCE) times
#   CB_RAIN_EVIDENCE_MAX.
# A cell exists where its chance hash is below CB_CHANCE E, fading in over CB_EXIST_SOFT of it,
# so it grows in as the evidence builds and decays out as it goes. A station's report also gives
# at least CB_EVIDENCE_W of its evidence as strength, where MSFS's rain is weaker than the METAR.
CB_EVIDENCE_KM = (30.0, 60.0)
CB_RAIN_EVIDENCE = (40.0, 80.0)
CB_RAIN_EVIDENCE_MAX = 0.6
CB_EVIDENCE_W = 0.4
CB_EXIST_SOFT = 0.15
# Life cycle in time (Global[0].y, seconds since the sim started): each grid cell has one storm
# after another. Generation n of a cell starts every CB_PERIOD_S (at the cell's own offset), lives
# CB_LIFE_S (random), and gets its own position, size and shape (the hash takes n). It rises from
# its base over the first CB_BIRTH of its life and is gone by its end, thinning from CB_DEATH.
CB_PERIOD_S = 6000.0
CB_LIFE_S = (2700.0, 4800.0)
CB_BIRTH = 0.05
CB_DEATH = 0.9
CB_ANVIL_GROW = 0.15           # the anvil grows in over this share of the life after CB_ANVIL_STAGE
CB_HASH_GEN = 1103515245       # (the generation into the cell's hash)
CB_SALT_TIME = 696921401       # (the cell's own time offset, the same for all its generations)
# Sizes: most cells small, the biggest the rarest: the size hash raised to CB_SIZE_POW. Without a
# station's report the vigour (anvil level, overshoot) is CB_VIGOUR_RAIN of what it would be:
# the biggest, highest cells need a report.
CB_SIZE_POW = 3.0             # (applied as a cube)
CB_VIGOUR_RAIN = 0.5
# A thunder report (TS 1, VCTS 0.8: station evidence above CB 0.7) lifts the vigour to at least
# CB_THUNDER_VIGOUR (S(evidence, CB_THUNDER)): thunder means a tower well above the freezing level,
# whatever MSFS's rain shows (light rain under tropical CB left their anvils at 60-70 % of 16 km).
CB_THUNDER = (0.72, 0.8)
CB_THUNDER_VIGOUR = 0.7
# Types (the user: thunderstorms come in many shapes): each cell is one of CB_TYPES, its shape
# parameters scaling the common ones (CB_TYPE_PARAMS, per type):
# - single: upright cauliflower tower (bulges x1.4), small anvil, little overshoot;
# - sheared: leaning hard (x1.6), the anvil a long plume downwind (stretch x2) and nothing upwind;
# - multicell: big flanking turrets reaching higher, a wider anvil;
# - supercell: wide (x1.35), smooth (bulges x0.3) and banded (CB_BAND: plates every 1.8 km in the
#   middle of the tower), a deep wall cloud, a big overshoot, a thick anvil spreading upwind too;
# - embedded: rising out of a thick low shelf that wraps its middle, small anvil.
# Picked by hash 12 with weights (CB_TYPE_W): single 0.3 + 1.2 (1 - s), sheared 0.1 + 1.2 s,
# multicell 0.2 + 0.8 S(evidence, CB_TYPE_HEAVY), supercell 3 x thunder x S(s, CB_TYPE_SHEAR) x
# S(size, CB_TYPE_BIG) (rare: all three), embedded 0.25. The pick's edges are soft (CB_TYPE_SOFT,
# in weight): as the wind or the evidence shifts the weights, a cell changes type smoothly.
# (The flanking turrets keep the cell's radius, not the type's: the supercell's are no wider.)
CB_TYPES = ("single", "sheared", "multicell", "supercell", "embedded")
CB_TYPE_PARAMS = {
    "tilt": (0.4, 1.6, 1.0, 0.8, 0.6),
    "radius": (1.0, 0.9, 1.0, 1.35, 0.8),
    "bulge": (1.4, 1.0, 1.1, 0.3, 0.8),
    "bands": (0.0, 0.0, 0.0, 1.0, 0.0),
    "wall": (0.5, 0.8, 0.8, 1.8, 0.0),
    "overshoot": (0.4, 0.8, 0.8, 1.6, 0.5),
    "flank": (0.6, 0.8, 1.5, 0.9, 0.5),      # the turrets' distance and (half of it) radius
    "flank_top": (0.8, 0.9, 1.2, 1.0, 0.7),
    "anvil": (0.55, 0.9, 1.15, 1.4, 0.6),    # its half-width
    "down": (0.5, 2.0, 1.0, 0.8, 0.8),       # x CB_ANVIL_DOWN: the downwind stretch
    "back": (0.5, 2.2, 1.0, -0.5, 1.0),      # x CB_ANVIL_BACK: the upwind shrink (< 0: spreading upwind)
    "thick": (0.6, 0.6, 1.0, 1.3, 0.7),
    "shelf": (0.4, 0.5, 1.0, 0.7, 2.5),      # the mid-level shelf's thickness
    "shelf_base": (0.4, 0.4, 0.4, 0.4, 0.2),  # its centre's share of the height to the anvil level
}
assert all(len(v) == len(CB_TYPES) for v in CB_TYPE_PARAMS.values())
CB_TYPE_W = {"single": (0.3, 1.2), "sheared": (0.1, 1.2), "multicell": (0.2, 0.8), "supercell": 3.0,
             "embedded": 0.25}
CB_TYPE_HEAVY = (0.5, 0.9)
CB_TYPE_SHEAR = (0.5, 0.9)
CB_TYPE_BIG = (0.3, 0.7)
CB_TYPE_SOFT = 0.05
# The supercell's bands: the radius times 1 + A 4 f (1 - f) cos(2 pi h / lambda) (f the share of
# the height to the anvil level), plates in the middle of the tower; lambda >= 4 slices' spacing
# up there, so the slices resolve them.
CB_BAND = (0.18, 2400.0)
assert all(0.7 * d >= -0.4 * b for d, b in zip(CB_TYPE_PARAMS["down"], CB_TYPE_PARAMS["back"]))  # (see CB_BUDGET_M)
# The towers' sky light. MSFS's light volume darkens the ambient light by the cloud above each
# point, over footprints 1-10 km wide (ch_cloudLightMap: its LOD 0-3 mips up to 17 slices up),
# fine for cumulus and decks, but a storm tower's own top and anvil then darken its sides at any
# sun angle, where real ones see the sky beside them. So the generator marks the towers
# (TOWER_REGION: per cell max over the cells of 1 within CB_SIDE_REACH times the radius of the
# axis, fading to 0 over CB_SIDE_FADE_M beyond; and the base) and the renderer keeps the
# ambient's above and below visibilities at least CB_SIDE_AMBIENT there (MSFS's free value is
# e^0.6 = 1.82), rising over CB_SIDE_RAMP_M above the base (the base itself stays dark).
CB_SIDE_REACH = 1.3
CB_SIDE_FADE_M = 2500.0
CB_SIDE_AMBIENT = 1.0
CB_SIDE_RAMP_M = 2500.0
# The towers' shapes only in the columns with a cell around them (and the storms on): the rest
# skip them, with the same outputs (False: every column computes them, as before 3 Nov 2026).
CB_TOWERS_SKIP = True
# The anvil level (the equilibrium level) as a share of the tropopause, by the cell's vigour v:
# wide, rain-heavy updrafts entrain less and rise higher (and overshoot more) than small ones,
# v = w (CB_VIGOUR[0] + CB_VIGOUR[1] h) with h the size hash (the radius's), plus +-CB_TOP_JITTER.
CB_TOP_SHARE = (0.6, 1.0)
CB_VIGOUR = (0.5, 0.5)
CB_TOP_JITTER = 0.04
CB_OVERSHOOT_M = 1500.0
CB_DOME_M = 2500.0             # the dome: the top falls by up to this at the tower's edge
CB_TOP_MAX_M = 15000.0         # (slice 30's top; slice 31 is always empty)
CB_DENSITY_B = 0.045           # B in the tower (MSFS's low cumulus cores: 0.05-0.13)
CB_JITTER = (0.15, 0.7)        # centre at (0.15 + 0.7 h) of its cell, h in [0, 1)
CB_EDGE_M = 8000.0             # x = sat(0.5 + 0.5 d / 8000): the renderer's s * 8000 is metres
# The wind: PostProcess[5].xy, world X/Z (m/s); +P[5] is downwind, as in Asobo's storm-cell variant
# (core 2.5 km downwind, leaning 6 km further with height). The lean and the anvil's stretch grow
# with the wind, full from CB_WIND_FULL; with no wind the cell is upright and round.
CB_WIND_FULL = 10.0
CB_TILT_M = 5000.0             # the updraft tower leans this far downwind at the anvil level
CB_WIDEN = 0.15                # and widens by this share up to it (Asobo's: 4 to 6.5 km)
CB_WALL_M = 400.0              # the wall cloud: the base drops by this under the updraft
# The flanking line: turrets stepping out and down from the tower, CB_FLANK_TURN degrees off
# upwind to a random side; distance, radius and top as (first, step) shares of the tower's radius
# and of its height to the anvil level, each jittered by +-CB_FLANK_JITTER.
CB_FLANK_N = 3
CB_FLANK_TURN = (20.0, 30.0)
CB_FLANK_FROM = (0.8, 0.55)
CB_FLANK_RADIUS = (0.6, -0.1)
CB_FLANK_TOP = (0.75, -0.17)
CB_FLANK_JITTER = 0.1
# The anvil: a shelf under the equilibrium level (the top without the overshoot) around the
# tower's leaning top. Across the wind its half-width is the tower's radius times (1.5 + 1.5 w);
# downwind it stretches by (1 + 0.7 s), upwind it shrinks by (1 - 0.4 s), s = sat(wind / full).
# Thick at the core, thin and drooping at the edge; ice, so thinner than the tower.
CB_ANVIL_SCALE = (2.0, 2.0)
CB_ANVIL_DOWN = 0.7
CB_ANVIL_BACK = 0.4
CB_ANVIL_H_M = (1200.0, 1800.0)  # thickness at the core: 1.2 km + 1.8 km w
CB_ANVIL_THIN = 0.75           # the thickness falls by this share at the edge
CB_ANVIL_DROOP_M = 250.0       # the top falls by this at the edge
CB_ANVIL_B = 0.008              # (ice: an optical depth of ~1-2.5, so the tower under it keeps its light)
CB_CIRRUS_EDGE_M = 3000.0      # the anvil's cirrus cover rises over this distance inside its fringe
# Outlines: the anvil's (and the mid-level shelf's) normalised radius is divided by
# 1 + a sum_n A_n cos(n theta - phi_n), random phases and a in [0.5, 1] per cell, so no two are
# alike and neighbours merge into a ragged shield.
CB_LOBES = ((2, 0.10), (3, 0.06), (5, 0.04))
CB_LOBE_MAX = 1.0 + sum(a for _, a in CB_LOBES)
CB_SHELF_PHASE = (2.1, 1.3, 0.7)  # the shelf's phases: the anvil's plus these (radians)
# The anvil cirrus: a faint sheet under the anvil's top, out to CB_FRINGE times its outline (as
# thick as the slices are apart up there, ~850 m: thinner sheets fall between slice centres).
CB_FRINGE = 1.25
CB_FRINGE_H_M = 1000.0
CB_FRINGE_B = 0.003
# The mid-level shelf (altostratus: the debris and stratiform region around a mature cell), a
# lens centred at the type's shelf_base of the height to the anvil level plus half its thickness,
# (0.6 + 1.2 w) km times the type's shelf thick at its centre and (1 - CB_SHELF_THIN) of that at
# its edge, only in cells with w above ~0.3; across the wind R (1.8 + 1.2 w), downwind
# x(1 + 0.4 s), its centre half the lean downwind.
CB_SHELF_H_M = (600.0, 1200.0)
CB_SHELF_THIN = 0.6
CB_SHELF_W = (0.3, 0.7)
CB_SHELF_SCALE = (1.8, 1.2)
CB_SHELF_DOWN = 0.4
CB_SHELF_SHIFT = 0.5
CB_SHELF_B = 0.012
CB_SHELF_LOBE1 = 0.3          # ... and a one-sided harmonic (n = 1), so it hangs off one side
# Variety. A life-cycle stage g per cell (hash): growing (towering cumulus) up to CB_STAGE[0],
# mature, dissipating from CB_STAGE[1]; grow = S(g, 0, CB_STAGE[0]), decay = S(g, CB_STAGE[1], 1).
# - A growing tower reaches CB_YOUNG_TOP of the mature height, rising to all of it; no anvil before
#   CB_ANVIL_STAGE (by then it nearly reaches the anvil level), no overshoot until mature.
# - A dissipating one sinks by CB_OLD_SINK of its height and thins by CB_OLD_THIN of its radius,
#   under an anvil spread by CB_OLD_SPREAD (the orphan anvil), with CB_OLD_DEBRIS more mid-level
#   shelf.
CB_STAGE = (0.2, 0.75)
CB_YOUNG_TOP = 0.45
CB_ANVIL_STAGE = 0.18
CB_OLD_SINK = 0.35
CB_OLD_THIN = 0.35
CB_OLD_SPREAD = 0.25
CB_OLD_DEBRIS = 0.6
CB_ANVIL_THICK_JITTER = 0.25   # anvil thickness x (1 +- this)
# Bulges: the tower's radius times 1 + sum_j A_j sin(2 pi h / lambda_j + Phi_j) cos(n_j theta - psi_j)
# (theta around the leaning axis; random phases): necks and bulges at several heights and sides.
CB_BULGES = ((1, 3000.0, 0.12), (2, 2000.0, 0.08), (0, 4500.0, 0.10))  # (n, lambda m, A)
# MSFS's own shape noise roughens the bodies, as it does its cumulus: d += CB_NOISE_M (N_k - 0.5),
# N_k = s_k + L_k - 0.25 (the slice's shape term before the specks and its coverage threshold).
CB_NOISE_M = 1500.0
# The base: MSFS's own lowest cloud in the column (its shape term s_k > 0) if that is less than
# CB_BASE_RANGE_M above the terrain, else CB_BASE_AGL_M; at least CB_BASE_MIN_M above it (real
# CB bases: the condensation level, ~0.5-1.5 km). So the cells stand on the cumulus base around
# them, ragged where theirs is. The wall cloud reaches down to CB_WALL_MIN_M at most, and the
# noise fades out over CB_NOISE_BASE_M above the base (it moved bases down by up to 750 m).
CB_BASE_RANGE_M = 3500.0
CB_BASE_MIN_M = 600.0
CB_WALL_MIN_M = 400.0
CB_NOISE_BASE_M = 1000.0
# The anvil (with its fringe) and the shelf reach at most CB_BUDGET_M from the cell's centre: their
# half-widths are capped per column by the lean, the stretch, the lobes and the fringe, so calm
# cells get broad anvils and windy ones long narrow ones.
CB_BUDGET_M = 31000.0
EARTH_KM_PER_DEG = 111.195
_cbt = {k: max(v) for k, v in CB_TYPE_PARAMS.items()}  # (bounds over the types and their blends)
CB_REACH_M = max(CB_BUDGET_M,
                 _cbt["tilt"] * CB_TILT_M + CB_RADIUS_M[1] * _cbt["radius"] * (1.0 + CB_WIDEN)
                 * (1.0 + _cbt["bulge"] * sum(a for _, _, a in CB_BULGES) + _cbt["bands"] * CB_BAND[0])
                 + 0.5 * CB_NOISE_M,
                 CB_RADIUS_M[1] * (1.0 + CB_FLANK_JITTER) * (_cbt["flank"] * (CB_FLANK_FROM[0] + CB_FLANK_FROM[1]
                                                                             * (CB_FLANK_N - 1))
                                                            + (0.5 + 0.5 * _cbt["flank"]) * CB_FLANK_RADIUS[0]))
assert CB_REACH_M < (1.0 + CB_JITTER[0]) * CB_CELL_KM * 1000.0  # (the 3 x 3 cells around a column)
CB_HASH = (-1640531535, -2048144777, 739982445, 695872825, 1540483477)  # 0x9E3779B1, 0x85EBCA77, ...
CB_SALTS = (0, 1540483477, 668265263, 374761393, 625341585, 1821285621, 1640531527, 2146121005, 1013904242,
            1442695041, 1597334677)  # (eleven rounds: twenty-two numbers per cell)
CB_GOLDEN = 0.6180339887


def tropopause_m(lat_deg: float) -> float:
    """The tropopause height (m) by latitude, a fit to zonal means: ~16.5 km in
    the tropics, 11.3 km at 45 degrees, 8.7 km at the poles (no season)."""
    a = abs(lat_deg)
    t = min(max((a - 45.0) / 35.0, 0.0), 1.0)
    return 11200.0 + 5300.0 / (1.0 + math.exp((a - 30.0) / 4.0)) - 2500.0 * t * t * (3 - 2 * t)


def affine_row(ir: Ir, value: str) -> dict:
    """value = c_x X + c_y Y + c_z Z + w, as the generator computes its map and
    planet coordinates: fadd(FMad(Z, c_z, FMad(Y, c_y, fmul(c_x, X))), w), the
    coefficients being cbuffer extracts. Returns the names X, Y, Z, cx, cy, cz, w."""
    need(value in ir.binops and ir.binops[value][0] == "fadd", f"{value}: not an affine row")
    _, a, w = ir.binops[value]
    if a not in ir.fmad:
        a, w = w, a
    need(a in ir.fmad and w in ir.extracts, f"{value}: no FMad term and cbuffer constant")
    out = {"w": w}
    for axis in ("Z", "Y"):
        p, q, rest = ir.fmad[a]
        out[axis], out["c" + axis.lower()] = (q, p) if p in ir.extracts else (p, q)
        a = rest
        if axis == "Z":
            need(a in ir.fmad, f"{value}: no second FMad")
    need(a in ir.binops and ir.binops[a][0] == "fmul", f"{value}: no x term")
    _, p, q = ir.binops[a]
    out["X"], out["cx"] = (q, p) if p in ir.extracts else (p, q)
    need(all(out[c] in ir.extracts for c in ("cx", "cy", "cz")), f"{value}: coefficients aren't cbuffer constants")
    return out


def find_rain_lookup(ir: Ir, text: str) -> dict:
    """The column's rain-map lookup: the two keyframes t2 and t3 sampled at the
    map coordinates (u, v) and blended by PostProcess[6].y (the stations' pull
    comes after). Returns the sample's handles and sampler, u, v (as affine
    rows) and the blend factor."""
    t2, t3 = binding_handle(text, "t", 2), binding_handle(text, "t", 3)
    need(t2 and t3, "no t2/t3 (the precipitation keyframes)")
    found = {}
    for i, line in enumerate(ir.lines):
        m = re.match(rf"\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle "
                     rf"({V}), %dx\.types\.Handle ({V}), float ({V}), float ({V}), float undef,", line)
        if not m:
            continue
        ann = ir.lines[ir.defs[m[2]]] if m[2] in ir.defs else ""
        for key, raw in (("t2", t2), ("t3", t3)):
            if re.search(rf"@dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle {re.escape(raw)},", ann):
                need(key not in found, f"two {key} lookups")
                found[key] = {"res": m[1], "handle": m[2], "sampler": m[3], "u": m[4], "v": m[5]}
    need(set(found) == {"t2", "t3"} and (found["t2"]["u"], found["t2"]["v"]) == (found["t3"]["u"], found["t3"]["v"]),
         "the rain keyframes aren't sampled once each at the same coordinates")
    e2 = next(n for n, (res, comp) in ir.resret.items() if res == found["t2"]["res"] and comp == 0)
    e3 = next(n for n, (res, comp) in ir.resret.items() if res == found["t3"]["res"] and comp == 0)
    diff = [n for n, (kind, a, b) in ir.binops.items() if kind == "fsub" and (a, b) == (e3, e2)]
    need(len(diff) == 1, "no rain keyframe difference")
    prod = [(n, a if b == diff[0] else b) for n, (kind, a, b) in ir.binops.items() if kind == "fmul" and diff[0] in (a, b)]
    need(len(prod) == 1, "no rain keyframe blend")
    return {"t2": found["t2"]["handle"], "t3": found["t3"]["handle"], "sampler": found["t2"]["sampler"],
            "u_name": found["t2"]["u"], "v_name": found["t2"]["v"],
            "u": affine_row(ir, found["t2"]["u"]), "v": affine_row(ir, found["t2"]["v"]), "lerp": prod[0][1]}


def apply_cb_towers(ir: Ir, text: str, values: dict) -> str:
    """ch_cloudDensity, live-weather family: the cumulonimbus towers (CB_*,
    above) into the 31 slice stores' x and y, before the first store. Exactly
    stock while the optical thickness is off (%mod.cooff) or with DebugCapture
    bit 8 (DEBUG_STORMS_OFF: the add-on's thunderstorms setting, C32, off)."""
    planet = find_planet_direction(ir)
    need(planet, "no planet direction")
    rows = [affine_row(ir, p) for p in planet]  # G110..G112 dotted with (X, -alt, Z, 1)
    rain = find_rain_lookup(ir, text)
    X, Z = rows[0]["X"], rows[0]["Z"]
    need(all(r["X"] == X and r["Z"] == Z for r in rows + [rain["u"], rain["v"]]),
         "the planet and map coordinates don't share the column's X and Z")
    _, terrain = column_terrain(ir, text)
    need(terrain != "0.000000e+00", "no global terrain H")
    stores = []
    for i, line in enumerate(ir.lines):
        m = re.match(r"(\s+call void @dx\.op\.textureStore\.f32\(i32 67, %dx\.types\.Handle \S+, i32 \S+, i32 \S+, "
                     r"i32 (\d+), )float ([^,]+), float ([^,]+), (float [^,]+, float [^,]+, i8 15\).*)$", line)
        if m:
            stores.append((i, int(m[2]), m))
    need(sorted(k for _, k, _ in stores) == list(range(CG_SLICES)), "not 32 slice stores")
    first = min(i for i, _, _ in stores)
    # MSFS's own shape per slice: s_k before the specks (N_k + 0.25 - L_k), its threshold L_k, and
    # s_k after them (the speck suppression's select)
    sites = coverage_sites(ir, values)
    shape = {}
    for k in range(WEATHER_SLICES):
        s0, L = sites[k]["shape"], sites[k]["L"]
        sel = [ir.def_name(i) for i in ir.users(s0)
               if re.match(rf"\s+{V} = select i1 %mod\.cooff, float {re.escape(s0)},", ir.lines[i])]
        need(len(sel) == 1, f"slice {k}: no speck-suppressed shape term")
        need(max(ir.defs[s0], ir.defs[L], ir.defs[sel[0]]) < first, f"slice {k}: shape terms after the stores")
        shape[k] = (s0, L, sel[0])

    em = Emitter("cb.")
    # off with the optical thickness off, or with DebugCapture bit 8 (the add-on: thunderstorms off, C32)
    flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    storms_off = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {DEBUG_STORMS_OFF}')}, 0")
    gate = em.new(f"or i1 %mod.cooff, {storms_off}")
    R = EARTH_RADIUS_M
    deg = 180.0 / math.pi
    px, py, pz = planet
    # the column's latitude and longitude (degrees) and its unit planet vector
    n2 = em.mad(pz, pz, em.mad(py, py, em.mul(px, px)))
    rn = em.unary(25, n2)
    ux, uy, uz = em.mul(px, rn), em.mul(py, rn), em.mul(pz, rn)
    lat = em.mul(em.unary(16, em.min(em.max(uz, -1.0), 1.0)), deg)
    q = em.unary(17, em.div(py, px))  # atan(y / x) (the ratio of the raw ones: |p| isn't 1 off the camera), quadrant
    west = em.cmp("olt", px, 0.0)
    north = em.cmp("oge", py, 0.0)
    lon = em.mul(em.select(west, em.add(q, em.select(north, math.pi, -math.pi)), q), deg)
    # the tropopause by latitude (tropopause_m)
    alat = em.unary(6, lat)
    e = em.unary(21, em.mul(em.sub(alat, 30.0), 0.25 * math.log2(math.e)))
    trop = em.sub(em.add(11200.0, em.div(5300.0, em.add(1.0, e))), em.mul(2500.0, smoothstep(em, alat, 45.0, 80.0)))
    # the base: MSFS's lowest cloud in the column (s_k > 0) within CB_BASE_RANGE_M of the terrain
    base = em.add(terrain, CB_BASE_AGL_M)
    for k in reversed(range(WEATHER_SLICES)):
        low = em.cmp("olt", em.sub(slice_bottom(k), terrain), CB_BASE_RANGE_M)
        ok = em.new(f"and i1 {em.cmp('ogt', shape[k][2], 0.0)}, {low}")
        base = em.select(ok, slice_bottom(k), base)
    base = em.max(base, em.add(terrain, CB_BASE_MIN_M))
    # the map coordinates per world metre (the rain map is sampled at each candidate's centre)
    du = (rain["u"]["cx"], rain["u"]["cz"])
    dv = (rain["v"]["cx"], rain["v"]["cz"])
    # the wind (PostProcess[5].xy, world X/Z): downwind unit vector, strength s and the tower's lean
    post = [h for h, (_, size) in ir.cbs.items() if size == 832]
    need(len(post) == 1, "no PostProcess cbuffer (832 B) for the wind")
    p5 = em.load(post[0], 5)
    vx, vz = em.ext(p5, 0), em.ext(p5, 1)
    v2 = em.mad(vz, vz, em.mul(vx, vx))
    calm = em.cmp("olt", v2, 1e-4)
    vr = em.unary(25, em.max(v2, 1e-4))
    wdx = em.select(calm, 1.0, em.mul(vx, vr))
    wdz = em.select(calm, 0.0, em.mul(vz, vr))
    ws = em.sat(em.mul(em.unary(24, v2), 1.0 / CB_WIND_FULL))
    tilt = em.mul(ws, CB_TILT_M)
    # the types' weights that depend on the wind (the shear) only
    w_single = em.mad(ws, -CB_TYPE_W["single"][1], CB_TYPE_W["single"][0] + CB_TYPE_W["single"][1])
    w_sheared = em.mad(ws, CB_TYPE_W["sheared"][1], CB_TYPE_W["sheared"][0])
    shear = smoothstep(em, ws, *CB_TYPE_SHEAR)
    shelf_den = em.mul(em.mad(ws, CB_SHELF_DOWN, 1.0), CB_LOBE_MAX + CB_SHELF_LOBE1)
    # the time (Global[0].y: s since the sim started), for the cells' life cycles
    glob = [h for h, (_, size) in ir.cbs.items() if size == 4800]
    need(len(glob) == 1, "no Global cbuffer (4800 B) for the time")
    now = em.ext(em.load(glob[0], 0), 1)
    # the METAR stations' storm evidence (the anchoring's table; DebugCapture bit 6 and its magic):
    # per station its unit planet vector and weight, and its evidence (row kStormRow)
    uav = em.new(f"call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                 f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)")
    uav = em.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {uav}, "
                 "%dx.types.ResourceProperties { i32 4107, i32 0 })")
    fon = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {DEBUG_BUFFER_16MB}')}, 0")

    def table_load(offset):
        addr = em.new(f"select i1 {fon}, i32 {ANCHOR_TABLE + offset}, i32 0")
        ld = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, "
                    f"i32 {addr}, i32 undef, i8 15, i32 4)")
        return [em.new(f"extractvalue %dx.types.ResRet.f32 {ld}, {c}") for c in range(4)]
    hdr = table_load(0)
    magic = em.new(f"icmp eq i32 {em.new(f'bitcast float {hdr[0]} to i32')}, {ANCHOR_MAGIC}")
    table_on = em.new(f"and i1 {fon}, {magic}")
    stations = []
    for i in range(ANCHOR_STATIONS):
        sx, sy, sz, sw = table_load(16 + 16 * i)
        ev = table_load(16 + 16 * ANCHOR_STATIONS + 16 * (ANCHOR_ROWS * i + ANCHOR_ROWS - 1))[0]
        stations.append((sx, sy, sz, em.select(table_on, em.mul(sw, ev), 0.0)))
    # the 3 x 3 cells around the column: rows by latitude, then per row columns by longitude (cells ~square)
    dlat = CB_CELL_KM / EARTH_KM_PER_DEG
    i0 = em.unary(27, em.mul(lat, 1.0 / dlat))
    candidates = []
    for di in (-1.0, 0.0, 1.0):
        row = em.add(i0, di) if di else i0
        clat = em.mul(em.add(row, 0.5), dlat)
        dlon = em.div(dlat, em.max(em.unary(12, em.mul(clat, 1.0 / deg)), 0.1))
        j0 = em.unary(27, em.div(lon, dlon))
        candidates += [(row, em.add(j0, dj) if dj else j0, dlon) for dj in (-1.0, 0.0, 1.0)]
    cells = []
    for ci, cj, dlon in candidates:
        # the cell: its own offset in time, then its current generation's hash (22 numbers in [0, 1))
        ii = em.new(f"fptosi float {ci} to i32")
        jj = em.new(f"fptosi float {cj} to i32")
        a = em.new(f"add i32 {em.new(f'mul i32 {ii}, {CB_HASH[0]}')}, {em.new(f'mul i32 {jj}, {CB_HASH[1]}')}")

        def mix(b):
            b = em.new(f"xor i32 {b}, {em.new(f'lshr i32 {b}, 15')}")
            b = em.new(f"mul i32 {b}, {CB_HASH[2]}")
            b = em.new(f"xor i32 {b}, {em.new(f'lshr i32 {b}, 12')}")
            b = em.new(f"mul i32 {b}, {CB_HASH[3]}")
            return em.new(f"xor i32 {b}, {em.new(f'lshr i32 {b}, 15')}")

        def unit16(b, high):
            bits = em.new(f"lshr i32 {b}, 16") if high else em.new(f"and i32 {b}, 65535")
            return em.mul(em.new(f"uitofp i32 {bits} to float"), 1.0 / 65536)
        offset = unit16(mix(em.new(f"xor i32 {a}, {CB_SALT_TIME}")), False)
        tc = em.mad(offset, CB_PERIOD_S, now)
        gen = em.unary(27, em.mul(tc, 1.0 / CB_PERIOD_S))
        phase = em.mad(gen, -CB_PERIOD_S, tc)  # s since this generation began
        gen_i = em.new(f"fptosi float {gen} to i32")
        a = em.new(f"add i32 {a}, {em.new(f'mul i32 {gen_i}, {CB_HASH_GEN}')}")
        hs = []
        for salt in CB_SALTS:
            b = mix(em.new(f"xor i32 {a}, {salt}") if salt else a)
            hs += [unit16(b, False), unit16(b, True)]
        # its centre (degrees, then the unit planet vector) and its distance from the column
        clat = em.mul(em.add(ci, em.mad(hs[0], CB_JITTER[1], CB_JITTER[0])), dlat)
        clon = em.mul(em.add(cj, em.mad(hs[1], CB_JITTER[1], CB_JITTER[0])), dlon)
        la, lo = em.mul(clat, 1.0 / deg), em.mul(clon, 1.0 / deg)
        cl = em.unary(12, la)
        cx_, cy_, cz_ = em.mul(cl, em.unary(12, lo)), em.mul(cl, em.unary(13, lo)), em.unary(13, la)
        dx, dy, dz = em.sub(cx_, ux), em.sub(cy_, uy), em.sub(cz_, uz)
        # the centre's world offset (the planet rows are a rotation / R: their inverse is R^2 times the
        # transpose) and its rain
        wx = em.mul(em.mad(rows[2]["cx"], dz, em.mad(rows[1]["cx"], dy, em.mul(rows[0]["cx"], dx))), R * R)
        wz = em.mul(em.mad(rows[2]["cz"], dz, em.mad(rows[1]["cz"], dy, em.mul(rows[0]["cz"], dx))), R * R)
        uc = em.mad(du[1], wz, em.mad(du[0], wx, rain["u_name"]))
        vc = em.mad(dv[1], wz, em.mad(dv[0], wx, rain["v_name"]))
        keys = []
        for handle in (rain["t2"], rain["t3"]):
            s = em.new(f"call %dx.types.ResRet.f32 @dx.op.sampleLevel.f32(i32 62, %dx.types.Handle {handle}, "
                       f"%dx.types.Handle {rain['sampler']}, float {uc}, float {vc}, float undef, float undef, "
                       "i32 0, i32 0, i32 undef, float 0.000000e+00)")
            keys.append(em.new(f"extractvalue %dx.types.ResRet.f32 {s}, 0"))
        rate = em.mad(rain["lerp"], em.sub(keys[1], keys[0]), keys[0])
        # the evidence: the stations' reports near its centre, else very heavy rain
        est = None
        for sx, sy, sz, se in stations:
            ex_, ey_, ez_ = em.sub(cx_, sx), em.sub(cy_, sy), em.sub(cz_, sz)
            dkm = em.mul(em.unary(24, em.mad(ez_, ez_, em.mad(ey_, ey_, em.mul(ex_, ex_)))), R / 1000.0)
            e = em.mul(se, em.sub(1.0, smoothstep(em, dkm, *CB_EVIDENCE_KM)))
            est = e if est is None else em.max(est, e)
        evidence = em.max(est, em.mul(smoothstep(em, rate, *CB_RAIN_EVIDENCE), CB_RAIN_EVIDENCE_MAX))
        # the cell exists (softly) by the evidence and lives its generation's life
        exist = em.sat(em.mul(em.sub(em.mul(evidence, CB_CHANCE), hs[2]), 1.0 / CB_EXIST_SOFT))
        stage = em.div(phase, em.mad(hs[21], CB_LIFE_S[1] - CB_LIFE_S[0], CB_LIFE_S[0]))
        present = em.new(f"and i1 {em.cmp('ogt', exist, 0.0)}, {em.cmp('olt', stage, 1.0)}")
        cells.append((hs, wx, wz, rate, est, evidence, exist, stage, present))
    # The rest only where a cell is present around the column and the storms are on (guard_block):
    # most of the map has none, and the rest is 70% of what this patch adds to the generator (31,000
    # instructions per column, notes/performance.md). Without a cell every part's top is -1e9, so
    # the outputs are fixed: x 0, y 0.5, the shares, the anvil's cover and the mark 0.
    any_cell = cells[0][-1]
    for cell in cells[1:]:
        any_cell = em.new(f"or i1 {any_cell}, {cell[-1]}")
    go = em.new(f"and i1 {any_cell}, {em.new(f'xor i1 {gate}, true')}") if CB_TOWERS_SKIP else "true"
    pre, em = em, Emitter("cb.b.")
    towers, anvils, marks = [], [], []
    for hs, wx, wz, rate, est, evidence, exist, stage, present in cells:
        # its strength w from the rain (or a station's report), its size (skewed small); radius, vigour,
        # anvil level
        w = em.max(smoothstep(em, rate, *CB_RAIN), em.mul(est, CB_EVIDENCE_W))
        size = em.mul(em.mul(hs[3], hs[3]), hs[3])  # (CB_SIZE_POW)
        radius = em.mul(em.mad(size, CB_RADIUS_M[1] - CB_RADIUS_M[0], CB_RADIUS_M[0]), em.mad(w, 0.3, 0.7))
        reported = em.mad(em.sat(em.mul(est, 1.25)), 1.0 - CB_VIGOUR_RAIN, CB_VIGOUR_RAIN)
        vigour = em.mul(em.mul(w, em.mad(size, CB_VIGOUR[1], CB_VIGOUR[0])), reported)
        thunder = smoothstep(em, est, *CB_THUNDER)
        vigour = em.max(vigour, em.mul(thunder, CB_THUNDER_VIGOUR))
        # its type (CB_TYPES): the weights' running sums are the pick's edges; past edge j the
        # parameters step from type j - 1's to type j's, softly
        w_multi = em.mad(smoothstep(em, evidence, *CB_TYPE_HEAVY), CB_TYPE_W["multicell"][1],
                         CB_TYPE_W["multicell"][0])
        w_super = em.mul(em.mul(thunder, shear), em.mul(smoothstep(em, size, *CB_TYPE_BIG), CB_TYPE_W["supercell"]))
        edges = [w_single]
        for wt in (w_sheared, w_multi, w_super):
            edges.append(em.add(edges[-1], wt))
        pick = em.mul(hs[12], em.add(edges[-1], CB_TYPE_W["embedded"]))
        steps = [em.sat(em.mad(em.sub(pick, c), 1.0 / CB_TYPE_SOFT, 0.5)) for c in edges]
        ty = {}
        for name, vals in CB_TYPE_PARAMS.items():
            ty[name] = vals[0]
            for g, a, b in zip(steps, vals, vals[1:]):
                if b != a:
                    ty[name] = em.mad(g, b - a, ty[name])
        # its lean, and the anvil's and the shelf's largest half-widths within the reach budget
        tilt_c = em.mul(tilt, ty["tilt"])
        tx, tz = em.mul(tilt_c, wdx), em.mul(tilt_c, wdz)
        down = em.mul(ty["down"], CB_ANVIL_DOWN)
        anvil_cap = em.div(em.sub(CB_BUDGET_M, tilt_c), em.mul(em.mad(ws, down, 1.0), CB_LOBE_MAX * CB_FRINGE))
        shelf_cap = em.div(em.mad(tilt_c, -CB_SHELF_SHIFT, CB_BUDGET_M), shelf_den)
        share = em.add(em.mad(vigour, CB_TOP_SHARE[1] - CB_TOP_SHARE[0], CB_TOP_SHARE[0]),
                       em.mad(hs[20], 2.0 * CB_TOP_JITTER, -CB_TOP_JITTER))
        level = em.min(em.mul(trop, share), CB_TOP_MAX_M)
        span = em.max(em.sub(level, base), 1.0)
        # its life: rising from its base (birth), growing, dissipating, gone (death); weaker evidence
        # keeps it younger and older at once, so it grows in and decays out with the evidence
        birth = em.mul(smoothstep(em, stage, 0.0, CB_BIRTH), em.sat(em.mul(exist, 3.0)))
        grow = em.mul(smoothstep(em, stage, 0.0, CB_STAGE[0]), exist)
        decay = em.max(smoothstep(em, stage, CB_STAGE[1], 1.0), em.sub(1.0, exist))
        death = em.sub(1.0, smoothstep(em, stage, CB_DEATH, 1.0))
        mature = em.mul(grow, em.sub(1.0, decay))
        full = em.min(em.mad(em.mul(vigour, mature), em.mul(ty["overshoot"], CB_OVERSHOOT_M), em.mul(trop, share)),
                      CB_TOP_MAX_M)
        height = em.mul(em.mul(em.mad(grow, 1.0 - CB_YOUNG_TOP, em.mul(birth, CB_YOUNG_TOP)),
                               em.mad(decay, -CB_OLD_SINK, 1.0)), death)
        top = em.mad(em.sub(full, base), height, base)
        dome = em.min(em.mul(em.sub(top, base), 0.3), CB_DOME_M)
        rt0 = em.max(em.mul(em.mul(em.mul(radius, ty["radius"]), em.mad(decay, -CB_OLD_THIN, 1.0)), death), 50.0)
        # the column from the centre (world metres)
        qx, qz = em.sub(0.0, wx), em.sub(0.0, wz)
        r0sq = em.mad(qz, qz, em.mul(qx, qx))
        # the updraft tower, evaluated per slice around its leaning axis; the wall cloud lowers its
        # base by CB_WALL_M (1 - (r / (R / 2))^2) under the updraft; its bulges' phases (A cos Phi,
        # A sin Phi; cos psi, sin psi)
        inv_r2 = em.div(1.0, em.mul(rt0, rt0))
        wall = em.mul(em.sat(em.mad(em.mul(r0sq, inv_r2), -4.0, 1.0)), em.mul(ty["wall"], CB_WALL_M))
        bulges = []
        for j, (n_ang, _, amp) in enumerate(CB_BULGES):
            ph = em.mul(hs[13 + j], 2.0 * math.pi)
            ps = em.mul(hs[18 + j], 2.0 * math.pi) if n_ang else None
            a_j = em.mul(ty["bulge"], amp)
            bulges.append((em.mul(em.unary(12, ph), a_j), em.mul(em.unary(13, ph), a_j),
                           (em.unary(12, ps), em.unary(13, ps)) if n_ang else None))
        tower = {"qx": qx, "qz": qz, "tx": tx, "tz": tz, "radius": rt0, "widen": em.mul(rt0, CB_WIDEN),
                 "bulges": bulges, "band": em.mul(ty["bands"], 4.0 * CB_BAND[0]),
                 "inv_span": em.div(1.0, span), "top": em.select(present, top, -1.0e9),
                 "dome": em.mul(dome, inv_r2),
                 "base": em.max(em.sub(base, wall), em.add(terrain, CB_WALL_MIN_M))}
        # the tower's mark for the renderer's sky light: 1 near its axis (at half its height), fading out
        mx, mz = em.mad(tx, -0.5, qx), em.mad(tz, -0.5, qz)
        near = em.sub(em.mul(rt0, CB_SIDE_REACH / CB_SIDE_FADE_M),
                      em.mul(em.unary(24, em.mad(mz, mz, em.mul(mx, mx))), 1.0 / CB_SIDE_FADE_M))
        marks.append(em.select(present, em.mul(em.sat(em.add(near, 1.0)), birth), 0.0))
        # the flanking line: from upwind (a random direction as the wind falls calm), turned to a side
        ang = em.mul(hs[7], 2.0 * math.pi)
        bx = em.mad(em.sub(1.0, ws), em.unary(12, ang), em.mul(ws, em.sub(0.0, wdx)))
        bz = em.mad(em.sub(1.0, ws), em.unary(13, ang), em.mul(ws, em.sub(0.0, wdz)))
        bn = em.unary(25, em.max(em.mad(bz, bz, em.mul(bx, bx)), 1e-6))
        bx, bz = em.mul(bx, bn), em.mul(bz, bn)
        turn = em.mul(em.mad(em.unary(22, em.mul(hs[4], 2.0)), CB_FLANK_TURN[1], CB_FLANK_TURN[0]), math.pi / 180.0)
        turn = em.select(em.cmp("olt", hs[4], 0.5), turn, em.sub(0.0, turn))
        ct, st = em.unary(12, turn), em.unary(13, turn)
        fx, fz = em.sub(em.mul(bx, ct), em.mul(bz, st)), em.mad(bx, st, em.mul(bz, ct))
        turrets = []
        f_rho = em.mul(radius, ty["flank"])
        f_rt = em.mul(radius, em.mad(ty["flank"], 0.5, 0.5))
        f_th = em.mul(em.mul(span, height), ty["flank_top"])
        for i in range(CB_FLANK_N):
            f = em.unary(22, em.add(hs[5], CB_GOLDEN * i))
            g = em.unary(22, em.add(hs[6], CB_GOLDEN * i))
            jf = em.mad(f, 2.0 * CB_FLANK_JITTER, 1.0 - CB_FLANK_JITTER)
            jg = em.mad(g, 2.0 * CB_FLANK_JITTER, 1.0 - CB_FLANK_JITTER)
            rho = em.mul(f_rho, em.mul(jg, CB_FLANK_FROM[0] + CB_FLANK_FROM[1] * i))
            rt = em.mul(f_rt, em.mul(jf, CB_FLANK_RADIUS[0] + CB_FLANK_RADIUS[1] * i))
            th = em.mul(f_th, em.mul(jf, CB_FLANK_TOP[0] + CB_FLANK_TOP[1] * i))
            ex, ez = em.sub(qx, em.mul(fx, rho)), em.sub(qz, em.mul(fz, rho))
            rti = em.div(em.unary(24, em.mad(ez, ez, em.mul(ex, ex))), rt)
            tt = em.sub(em.add(base, th), em.mul(em.min(em.mul(th, 0.3), CB_DOME_M), em.mul(rti, rti)))
            turrets.append({"side": em.mul(rt, em.sub(1.0, rti)), "top": em.select(present, tt, -1.0e9)})
        # the outlines' lobes: per harmonic n, cos phi_n and sin phi_n, and the amplitude scale
        lobe_amp = em.mad(hs[11], 0.5, 0.5)
        phases = []
        for i in range(len(CB_LOBES)):
            ph = em.mul(hs[8 + i], 2.0 * math.pi)
            phases.append((em.unary(12, ph), em.unary(13, ph)))

        def ellipse(cx, cz, half, down, back):
            """An ellipse around (cx, cz): half-width `half` across the wind, stretched by
            (1 + down s) downwind and (1 + back s) upwind. Its normalised radius, and the
            cos and sin of n times its angle for the lobes."""
            ax, az = em.sub(qx, cx), em.sub(qz, cz)
            along = em.mad(az, wdz, em.mul(ax, wdx))
            cross = em.sub(em.mul(az, wdx), em.mul(ax, wdz))
            stretch = em.select(em.cmp("ogt", along, 0.0), em.mad(ws, down, 1.0), em.mad(ws, back, 1.0))
            ea, ec = em.div(along, em.mul(half, stretch)), em.div(cross, half)
            e = em.unary(24, em.mad(ec, ec, em.mul(ea, ea)))
            # cos and sin of the angle in the normalised ellipse, then its harmonics
            inv = em.div(1.0, em.max(e, 1e-6))
            c, s_ = em.mul(ea, inv), em.mul(ec, inv)
            c2, s2 = em.sub(em.mul(c, c), em.mul(s_, s_)), em.mul(em.mul(c, s_), 2.0)
            c3, s3 = em.sub(em.mul(c2, c), em.mul(s2, s_)), em.mad(c2, s_, em.mul(s2, c))
            c5, s5 = em.sub(em.mul(c3, c2), em.mul(s3, s2)), em.mad(c3, s2, em.mul(s3, c2))
            return e, {1: (c, s_), 2: (c2, s2), 3: (c3, s3), 5: (c5, s5)}

        def lobed(e, harm, offsets, one=None):
            m = None
            for (n, amp), (cp, sp), off in zip(CB_LOBES, phases, offsets):
                if off:  # phi + off: cos phi cos off - sin phi sin off, sin phi cos off + cos phi sin off
                    cp, sp = (em.sub(em.mul(cp, math.cos(off)), em.mul(sp, math.sin(off))),
                              em.mad(cp, math.sin(off), em.mul(sp, math.cos(off))))
                term = em.mul(em.mad(harm[n][0], cp, em.mul(harm[n][1], sp)), amp)
                m = term if m is None else em.add(m, term)
            m = em.mul(m, lobe_amp)
            if one:  # (amplitude, cos psi, sin psi): a one-sided term, not scaled by lobe_amp
                m = em.mad(em.mad(harm[1][0], one[1], em.mul(harm[1][1], one[2])), one[0], m)
            return em.div(e, em.add(m, 1.0))

        # the anvil around the leaning top, and its cirrus fringe: en = the normalised radius; none
        # while the tower is still growing, spread wider as it dissipates
        # the anvil from CB_ANVIL_STAGE, growing in (its size, thickness and cirrus) over CB_ANVIL_GROW of the
        # life and thinning out at its end; spread wider as the cell dissipates
        anvil_on = em.new(f"and i1 {present}, {em.cmp('oge', stage, CB_ANVIL_STAGE)}")
        anvil_grow = em.mul(em.mul(smoothstep(em, stage, CB_ANVIL_STAGE, CB_ANVIL_STAGE + CB_ANVIL_GROW),
                                   em.sat(em.mul(exist, 2.0))), death)
        ac = em.min(em.mul(em.mul(em.mul(radius, ty["anvil"]), em.mad(w, CB_ANVIL_SCALE[1], CB_ANVIL_SCALE[0])),
                           em.mad(decay, CB_OLD_SPREAD, 1.0)), anvil_cap)
        ac = em.max(em.mul(ac, em.mad(anvil_grow, 0.7, 0.3)), 500.0)
        e, harm = ellipse(tx, tz, ac, down, em.mul(ty["back"], -CB_ANVIL_BACK))
        en = lobed(e, harm, (0.0, 0.0, 0.0))
        # its cirrus cover here (inside the fringe's outline) and level, for the renderer's cirrus
        cover = em.sat(em.mul(em.mul(ac, em.sub(CB_FRINGE, en)), 1.0 / CB_CIRRUS_EDGE_M))
        anvils.append((em.select(anvil_on, em.mul(cover, anvil_grow), 0.0), level))
        e2 = em.mul(en, en)
        thick = em.mul(em.mul(em.mul(em.mad(w, CB_ANVIL_H_M[1], CB_ANVIL_H_M[0]), ty["thick"]),
                              em.mad(hs[17], 2.0 * CB_ANVIL_THICK_JITTER, 1.0 - CB_ANVIL_THICK_JITTER)), anvil_grow)
        atop = em.select(anvil_on, em.sub(level, em.mul(e2, CB_ANVIL_DROOP_M)), -1.0e9)
        strat = [({"side": em.mul(ac, em.sub(1.0, en)), "top": atop,
                   "bottom": em.sub(level, em.mul(thick, em.mad(e2, -CB_ANVIL_THIN, 1.0)))}, CB_ANVIL_B),
                 ({"side": em.mul(ac, em.sub(CB_FRINGE, en)), "top": atop,
                   "bottom": em.sub(atop, em.mul(anvil_grow, CB_FRINGE_H_M))}, CB_FRINGE_B)]
        # the mid-level shelf, around the tower half its lean downwind, with its own lobes
        sh = em.min(em.mul(radius, em.mad(w, CB_SHELF_SCALE[1], CB_SHELF_SCALE[0])), shelf_cap)
        e, harm = ellipse(em.mul(tx, CB_SHELF_SHIFT), em.mul(tz, CB_SHELF_SHIFT), sh, CB_SHELF_DOWN, 0.0)
        side_ang = em.mul(hs[16], 2.0 * math.pi)
        en = lobed(e, harm, CB_SHELF_PHASE, (CB_SHELF_LOBE1, em.unary(12, side_ang), em.unary(13, side_ang)))
        sthick = em.mul(em.mul(em.mul(em.mad(w, CB_SHELF_H_M[1], CB_SHELF_H_M[0]), ty["shelf"]),
                               smoothstep(em, w, *CB_SHELF_W)),
                        em.mul(em.mul(grow, em.mad(decay, CB_OLD_DEBRIS, 1.0)), death))
        smid = em.mad(sthick, 0.5, em.mad(span, ty["shelf_base"], base))
        shalf = em.mul(em.mul(sthick, 0.5), em.mad(em.mul(en, en), -CB_SHELF_THIN, 1.0))
        strat.append(({"side": em.mul(sh, em.sub(1.0, en)),
                       "top": em.select(present, em.add(smid, shalf), -1.0e9), "bottom": em.sub(smid, shalf)},
                      CB_SHELF_B))
        towers.append((tower, turrets, strat))
    # per slice (at its centre): the signed distance into the nearest surface of the towers' bodies
    # and of each stratiform part (anvil, cirrus fringe, mid-level shelf); x from all, y from each
    # with its density; and the stratiform share for the cloud types (altostratus: smooth, not
    # cumulus) where those parts are cloud and the bodies aren't
    out, shares, raw, frees = {}, {}, [], []
    for k in range(WEATHER_SLICES):
        h = 15.625 * (k + 0.5) ** 2
        above = em.sub(h, base)
        body, flat = None, [None] * len(towers[0][2])
        for tower, turrets, strat in towers:
            # the updraft tower: its axis leans f = sat((h - base) / span) of the way, its radius widens
            f = em.sat(em.mul(above, tower["inv_span"]))
            px, pz = em.mad(f, em.sub(0.0, tower["tx"]), tower["qx"]), em.mad(f, em.sub(0.0, tower["tz"]), tower["qz"])
            rk2 = em.mad(pz, pz, em.mul(px, px))
            # its bulges: sin(2 pi h / lambda + Phi) from the slice's (literal) angle, cos(n theta - psi)
            inv = em.unary(25, em.max(rk2, 1.0))
            c, s_ = em.mul(px, inv), em.mul(pz, inv)
            bulge = None
            for (n_ang, lam, _), (acp, asp, psi) in zip(CB_BULGES, tower["bulges"]):
                a = 2.0 * math.pi * h / lam
                term = em.mad(acp, math.sin(a), em.mul(asp, math.cos(a)))  # A sin(a + Phi)
                if n_ang == 1:
                    term = em.mul(term, em.mad(c, psi[0], em.mul(s_, psi[1])))
                elif n_ang == 2:
                    c2, s2 = em.sub(em.mul(c, c), em.mul(s_, s_)), em.mul(em.mul(c, s_), 2.0)
                    term = em.mul(term, em.mad(c2, psi[0], em.mul(s2, psi[1])))
                bulge = term if bulge is None else em.add(bulge, term)
            # the supercell's bands: A 4 f (1 - f) cos(2 pi h / lambda)
            band = em.mul(em.mul(em.sub(1.0, f), f), tower["band"])
            bulge = em.mad(band, math.cos(2.0 * math.pi * h / CB_BAND[1]), bulge)
            rk = em.mul(em.mad(f, tower["widen"], tower["radius"]), em.add(bulge, 1.0))
            side = em.sub(rk, em.unary(24, rk2))
            ztop = em.sub(tower["top"], em.mul(tower["dome"], rk2))
            parts = [em.min(side, em.min(em.sub(ztop, h), em.sub(h, tower["base"])))]
            parts += [em.min(t["side"], em.min(em.sub(t["top"], h), above)) for t in turrets]
            for dc in parts:
                body = dc if body is None else em.max(body, dc)
            for i, (p, _) in enumerate(strat):
                da = em.min(p["side"], em.min(em.sub(p["top"], h), em.sub(h, p["bottom"])))
                flat[i] = da if flat[i] is None else em.max(flat[i], da)
        # MSFS's own shape noise on the bodies: N_k = s_k + L_k - 0.25
        # (fading out toward the base, which stays flat)
        noise = em.sub(em.add(shape[k][0], shape[k][1]), 0.25)
        fade = em.sat(em.mul(above, 1.0 / CB_NOISE_BASE_M))
        body = em.mad(em.mul(em.sub(noise, 0.5), fade), CB_NOISE_M, body)
        norm = lambda d: em.min(em.max(em.mul(d, 1.0 / CB_EDGE_M), -1.0), 1.0)  # noqa: E731
        xb = norm(body)
        xs = [norm(d) for d in flat]
        xmax = xb
        for x in xs:
            xmax = em.max(xmax, x)
        xcb = em.sat(em.mad(xmax, 0.5, 0.5))
        inside = lambda x: em.sat(em.mad(x, 25.0, 1.0))  # noqa: E731
        b = em.mul(inside(xb), CB_DENSITY_B)
        for x, (_, density) in zip(xs, towers[0][2]):
            b = em.max(b, em.mul(inside(x), density))
        ycb = em.sat(em.mad(em.unary(24, b), 0.5, 0.5))
        out[k] = (xcb, ycb)
        xflat = xs[0]
        for x in xs[1:]:
            xflat = em.max(xflat, x)
        free = em.sub(1.0, inside(xb))
        raw.append(em.mul(inside(xflat), free))
        frees.append(free)
    # the shares, spread one slice up and down outside the bodies: a sheet's top and bottom
    # surfaces lie between its slice and the next, which the renderer's types reach too
    zero, half = Emitter.lit(0.0), Emitter.lit(0.5)
    outputs = {}  # (out of the guard: its value, and the fixed one without a cell)
    for k in range(WEATHER_SLICES):
        near = [raw[j] for j in (k - 1, k + 1) if 0 <= j < WEATHER_SLICES]
        nb = near[0] if len(near) == 1 else em.max(near[0], near[1])
        outputs[f"s{k}"] = (em.max(raw[k], em.mul(nb, frees[k])), zero)
    # the anvils for the renderer's cirrus: the most-covering cell's cover and level (unused at cover 0)
    cov, alt = anvils[0]
    for c, lev in anvils[1:]:
        alt = em.select(em.cmp("ogt", c, cov), lev, alt)
        cov = em.max(cov, c)
    outputs["cov"], outputs["alt"] = (cov, zero), (alt, zero)
    # the towers' mark, for the renderer's sky light
    mark = marks[0]
    for m_ in marks[1:]:
        mark = em.max(mark, m_)
    outputs["mark"] = (mark, zero)
    for k, (xcb, ycb) in out.items():
        outputs[f"x{k}"], outputs[f"y{k}"] = (xcb, zero), (ycb, half)
    # after the guard's join (its outputs %mod.cbg.<name>)
    after = []
    for k in range(WEATHER_SLICES):
        shares[k] = f"%mod.cb.ty{k}"
        after.append(f"  {shares[k]} = select i1 {gate}, float 0.000000e+00, float %mod.cbg.s{k}")
    ir.cb_type_shares = shares
    after += [f"  %mod.cb.ccov = select i1 {gate}, float 0.000000e+00, float %mod.cbg.cov",
              "  %mod.cb.calt = fadd fast float %mod.cbg.alt, 0.000000e+00",
              f"  %mod.cb.mark = select i1 {gate}, float 0.000000e+00, float %mod.cbg.mark",
              f"  %mod.cb.mbase = fadd fast float {base}, 0.000000e+00"]
    ir.cb_anvil = ("%mod.cb.calt", "%mod.cb.ccov")
    ir.cb_tower = ("%mod.cb.mark", "%mod.cb.mbase")
    edits = []
    for i, k, m in stores:
        if k not in out:
            continue
        xcb, ycb = f"%mod.cbg.x{k}", f"%mod.cbg.y{k}"
        xo, yo = f"%mod.cb.x{k}", f"%mod.cb.y{k}"
        edits.append((i, [
            f"  {xo}m = call float @dx.op.binary.f32(i32 35, float {m[3]}, float {xcb})",
            f"  {xo} = select i1 {gate}, float {m[3]}, float {xo}m",
            f"  {yo}m = call float @dx.op.binary.f32(i32 35, float {m[4]}, float {ycb})",
            f"  {yo} = select i1 {gate}, float {m[4]}, float {yo}m",
            f"{m[1]}float {xo}, float {yo}, {m[5]}",
        ]))
    for i, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = new_lines
    lines, names, phi_edits = guard_block(ir, first, go, em.lines, outputs, "cbg", entry=True)
    need(all(v == f"%mod.cbg.{n}" for n, v in names.items()), "guard outputs")
    for i, new_lines in sorted(phi_edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = new_lines
    ir.lines[first:first] = pre.lines + lines + after
    return (f"cumulonimbus towers: 9 candidates per column on a {CB_CELL_KM:.0f} km grid (leaning tower, "
            f"{CB_FLANK_N} flanking turrets, anvil; wind P[5]), rain {rain['t2']}/{rain['t3']}, "
            f"x and y of {len(out)} slices")


def apply_metar_anchor(ir: Ir, text: str) -> str:
    """ch_cloudDensity, live-weather family: blend the weather-map value C of
    every slice toward the METAR stations' rows (ANCHOR_TABLE, above) by
    distance, with their decks' flat tops and smooth channel. MSFS's own share
    of each slice (1 - the anchored share) flattens too where the cloud types
    (type_weights, from the blended values) call it stratiform, by sat(C23)
    (TYPE_DECKS). Exactly stock while C20 <= 0 (or without DebugCapture bit 6
    or the table) and C23 <= 0."""
    values = find_weather_values(ir)
    need(sorted(values) == list(range(WEATHER_SLICES)), f"weather-map values for slices {sorted(values)}")
    direction = find_planet_direction(ir)
    need(direction, "no terrain-elevation cube lookup (the column's planet direction)")
    first = min(ir.defs[v] for v in values.values())
    last = max(ir.defs[v] for v in values.values())
    need(all(ir.defs[d] < first for d in direction), "the planet direction comes after the weather values")
    need(not any(l.startswith("; <label>") or re.match(r"^[\w.]+:", l) for l in ir.lines[first:last]),
         "the weather values span blocks")
    x, y, z = direction
    rr = "%dx.types.ResRet.f32"
    n = ANCHOR_STATIONS

    def load(name, offset):
        return [f"  {name}.ad = add i32 %mod.ma.base, {offset}",
                f"  {name} = call {rr} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.ma.u, "
                f"i32 {name}.ad, i32 undef, i8 15, i32 4)"]
    col = [
        # the table: only with the 16 MB debug buffer bound (bit 6), and only once the add-on wrote it
        "  %mod.ma.r0 = call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, "
        "i32 0)",
        "  %mod.ma.f0 = extractvalue %dx.types.CBufRet.f32 %mod.ma.r0, 0",
        "  %mod.ma.flags = bitcast float %mod.ma.f0 to i32",
        f"  %mod.ma.fb = and i32 %mod.ma.flags, {DEBUG_BUFFER_16MB}",
        "  %mod.ma.fon = icmp ne i32 %mod.ma.fb, 0",
        f"  %mod.ma.base = select i1 %mod.ma.fon, i32 {ANCHOR_TABLE}, i32 0",
        "  %mod.ma.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        "  %mod.ma.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.ma.uh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
        *load("%mod.ma.hdr", 0),
        f"  %mod.ma.h0 = extractvalue {rr} %mod.ma.hdr, 0",
        "  %mod.ma.hm = bitcast float %mod.ma.h0 to i32",
        f"  %mod.ma.ok0 = icmp eq i32 %mod.ma.hm, {ANCHOR_MAGIC}",
        "  %mod.ma.ok = and i1 %mod.ma.ok0, %mod.ma.fon",
        "  %mod.ma.s = call float @dx.op.unary.f32(i32 7, float %mod.C20)",
        "  %mod.ma.son = fcmp fast ogt float %mod.ma.s, 0.000000e+00",
        "  %mod.ma.on = and i1 %mod.ma.ok, %mod.ma.son",
        # the column's direction
        f"  %mod.ma.xx = fmul fast float {x}, {x}",
        f"  %mod.ma.xy = call float @dx.op.tertiary.f32(i32 46, float {y}, float {y}, float %mod.ma.xx)",
        f"  %mod.ma.xz = call float @dx.op.tertiary.f32(i32 46, float {z}, float {z}, float %mod.ma.xy)",
        "  %mod.ma.rint = call float @dx.op.unary.f32(i32 25, float %mod.ma.xz)",
        f"  %mod.ma.ux = fmul fast float {x}, %mod.ma.rint",
        f"  %mod.ma.uy = fmul fast float {y}, %mod.ma.rint",
        f"  %mod.ma.uz = fmul fast float {z}, %mod.ma.rint",
        # the radius: full weight within it, then exp(-((d - r) / r)^2)
        "  %mod.ma.rk = fmul fast float %mod.C21, 1.000000e+03",
        f"  %mod.ma.rm = call float @dx.op.binary.f32(i32 35, float %mod.ma.rk, float {f32(ANCHOR_MIN_RADIUS_M)})",
        "  %mod.ma.rz = fcmp fast ole float %mod.C21, 0.000000e+00",
        f"  %mod.ma.r = select i1 %mod.ma.rz, float {f32(ANCHOR_RADIUS_DEFAULT_M)}, float %mod.ma.rm",
    ]
    # per station: its weight g at this column, its inverse-distance weight b; for the capture's
    # column record the column's total weight 1 - prod(1 - g) and the nearest station in use
    q_all, dmin = "1.000000e+00", "1.000000e+09"
    for i in range(n):
        p = f"%mod.ma.s{i}"
        col += load(p, 16 + 16 * i)
        col += [f"  {p}.{c} = extractvalue {rr} {p}, {k}" for k, c in enumerate("xyzw")]
        col += [
            f"  {p}dx = fsub fast float %mod.ma.ux, {p}.x",
            f"  {p}dy = fsub fast float %mod.ma.uy, {p}.y",
            f"  {p}dz = fsub fast float %mod.ma.uz, {p}.z",
            f"  {p}d2 = fmul fast float {p}dx, {p}dx",
            f"  {p}d3 = call float @dx.op.tertiary.f32(i32 46, float {p}dy, float {p}dy, float {p}d2)",
            f"  {p}d4 = call float @dx.op.tertiary.f32(i32 46, float {p}dz, float {p}dz, float {p}d3)",
            f"  {p}d5 = call float @dx.op.unary.f32(i32 24, float {p}d4)",
            f"  {p}dist = fmul fast float {p}d5, {f32(EARTH_RADIUS_M)}",
            f"  {p}e0 = fsub fast float {p}dist, %mod.ma.r",
            f"  {p}e1 = call float @dx.op.binary.f32(i32 35, float {p}e0, float 0.000000e+00)",
            f"  {p}e2 = fdiv fast float {p}e1, %mod.ma.r",
            f"  {p}e3 = fmul fast float {p}e2, {p}e2",
            f"  {p}e4 = fmul fast float {p}e3, {NEG_LOG2E}",
            f"  {p}fd = call float @dx.op.unary.f32(i32 21, float {p}e4)",
            f"  {p}ws = call float @dx.op.unary.f32(i32 7, float {p}.w)",
            f"  {p}g0 = fmul fast float {p}fd, {p}ws",
            f"  {p}g1 = fmul fast float {p}g0, %mod.ma.s",
            f"  {p}g = select i1 %mod.ma.on, float {p}g1, float 0.000000e+00",
            f"  {p}dk = fmul fast float {p}dist, {f32(1e-3)}",
            f"  {p}dk2 = call float @dx.op.tertiary.f32(i32 46, float {p}dk, float {p}dk, "
            f"float {f32(ANCHOR_IDW_KM ** 2)})",
            f"  {p}b = fdiv fast float {p}g, {p}dk2",
            f"  {p}ng = fsub fast float 1.000000e+00, {p}g",
            f"  {p}q = fmul fast float {q_all}, {p}ng",
            f"  {p}use0 = fcmp fast ogt float {p}ws, 0.000000e+00",
            f"  {p}use = and i1 {p}use0, %mod.ma.on",
            f"  {p}dd = select i1 {p}use, float {p}dist, float 1.000000e+09",
            f"  {p}dm = call float @dx.op.binary.f32(i32 36, float {dmin}, float {p}dd)",
        ]
        q_all, dmin = f"{p}q", f"{p}dm"
    col += [f"  %mod.ma.w = fsub fast float 1.000000e+00, {q_all}",
            f"  %mod.ma.dist = fadd fast float {dmin}, 0.000000e+00"]
    edits = []
    rows = 16 + 16 * n
    terrain = column_terrain(ir, text)[1]
    need(ir.defs.get(terrain, 0) < first, "the terrain comes after the weather values")
    for k, value in values.items():
        i0 = ir.defs[value]
        q = f"%mod.ma.k{k}."
        lines = (col if i0 == first else []) + [ir.lines[i0].replace(f"{value} = ", f"{q}c = ", 1)]
        p_acc, sw, sc, sst, ssm = "1.000000e+00", "0.000000e+00", "0.000000e+00", "0.000000e+00", "0.000000e+00"
        for i in range(n):
            r, st = f"{q}{i}", f"%mod.ma.s{i}"
            lines += load(f"{r}row", rows + 16 * (ANCHOR_ROWS * i + k))
            lines += [f"  {r}{c} = extractvalue {rr} {r}row, {j}" for j, c in enumerate(("v", "a", "st", "sm"))]
            lines += [
                f"  {r}e = fmul fast float {st}g, {r}a",
                f"  {r}ne = fsub fast float 1.000000e+00, {r}e",
                f"  {r}p = fmul fast float {p_acc}, {r}ne",
                f"  {r}wb = fmul fast float {st}b, {r}a",
                f"  {r}sw = fadd fast float {sw}, {r}wb",
                f"  {r}sc = call float @dx.op.tertiary.f32(i32 46, float {r}wb, float {r}v, float {sc})",
                f"  {r}sst = call float @dx.op.tertiary.f32(i32 46, float {r}wb, float {r}st, float {sst})",
                f"  {r}ssm = call float @dx.op.tertiary.f32(i32 46, float {r}wb, float {r}sm, float {ssm})",
            ]
            p_acc, sw, sc, sst, ssm = f"{r}p", f"{r}sw", f"{r}sc", f"{r}sst", f"{r}ssm"
        lines += [
            f"  {q}W = fsub fast float 1.000000e+00, {p_acc}",
            f"  {q}swm = call float @dx.op.binary.f32(i32 35, float {sw}, float {f32(1e-30)})",
            f"  {q}inv = fdiv fast float 1.000000e+00, {q}swm",
            f"  {q}T = fmul fast float {sc}, {q}inv",
            f"  {q}d = fsub fast float {q}T, {q}c",
            f"  {q}bl = call float @dx.op.tertiary.f32(i32 46, float {q}d, float {q}W, float {q}c)",
            f"  {value} = select i1 %mod.ma.on, float {q}bl, float {q}c",
            # the deck weights: flatter tops (stratiform kinds), the smooth channel (smooth decks); part of
            # MSFS's taper and cellular channels stays, so deck tops undulate instead of being a flat plane
            f"  {q}ST = fmul fast float {sst}, {q}inv",
            f"  {q}st0 = fmul fast float {q}ST, {q}W",
            f"  {q}st1 = fmul fast float {q}st0, {f32(DECK_FLATTEN)}",
            f"  {q}strat = select i1 %mod.ma.on, float {q}st1, float 0.000000e+00",
            f"  {q}SM = fmul fast float {ssm}, {q}inv",
            f"  {q}sm0 = fmul fast float {q}SM, {q}W",
            f"  {q}sm1 = fmul fast float {q}sm0, {f32(DECK_SMOOTH)}",
            f"  {q}smooth = select i1 %mod.ma.on, float {q}sm1, float 0.000000e+00",
        ]
        edits.append((i0, lines))
    # MSFS's own stratiform layers (TYPE_DECKS), after the last value: per slice the flat top
    # fl = strat + (1 - W) sat(C23) DECK_FLATTEN (Sc + St + Ac + As) and the smooth channel
    # sm = smooth + (1 - W) sat(C23) DECK_SMOOTH (St + As)
    tw = Emitter("tw.")
    _, weights = type_weights(tw, values, terrain)
    s23 = tw.sat("%mod.C23")
    for k in values:
        q = f"%mod.ma.k{k}."
        sc, st, ac, as_ = weights[k]
        free = tw.mul(tw.sub(1.0, f"{q}W"), s23)
        flat = tw.add(tw.add(sc, st), tw.add(ac, as_))
        tw.lines += [f"  {q}fl = call float @dx.op.tertiary.f32(i32 46, float {tw.mul(free, flat)}, "
                     f"float {f32(DECK_FLATTEN)}, float {q}strat)",
                     f"  {q}sm = call float @dx.op.tertiary.f32(i32 46, float {tw.mul(free, tw.add(st, as_))}, "
                     f"float {f32(DECK_SMOOTH)}, float {q}smooth)"]
    i_last = max(ir.defs[v] for v in values.values())
    edits = [(i, lines + tw.lines if i == i_last else lines) for i, lines in edits]
    # flat tops and smooth decks: per slice, scale the dome taper and move the
    # noise-channel parameter toward the smooth channel
    decks = find_deck_sites(ir, values)
    for k, site in decks.items():
        q = f"%mod.ma.k{k}."
        if "taper" in site:
            T = site["taper"]
            j = ir.defs[T]
            edits.append((j, [
                ir.lines[j].replace(f"{T} = ", f"{q}T0 = ", 1),
                f"  {q}ns = fsub fast float 1.000000e+00, {q}fl",
                f"  {q}T1 = fmul fast float {q}T0, {q}ns",
                f"  {q}son = fcmp fast ogt float {q}fl, 0.000000e+00",
                f"  {T} = select i1 {q}son, float {q}T1, float {q}T0",
            ]))
        t = site["t"]
        j = ir.defs[t]
        edits.append((j, [
            ir.lines[j].replace(f"{t} = ", f"{q}t0 = ", 1),
            f"  {q}tr = fsub fast float 1.000000e+00, {q}t0",
            f"  {q}t1 = call float @dx.op.tertiary.f32(i32 46, float {q}tr, float {q}sm, float {q}t0)",
            f"  {q}mon = fcmp fast ogt float {q}sm, 0.000000e+00",
            f"  {t} = select i1 {q}mon, float {q}t1, float {q}t0",
        ]))
    for i, new_lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = new_lines
    return (f"METAR anchoring: {len(values)} weather values from {n} stations at {ANCHOR_TABLE:#x}, planet direction "
            f"{x} {y} {z}; decks: {sum('taper' in s for s in decks.values())} tapers, {len(decks)} channel parameters")


def column_terrain(ir: Ir, text: str) -> tuple:
    """The column's local and global terrain heights (from t1 and t0) as the
    generator reads them, or 0 where not found."""
    out = []
    for reg, scale in ((1, None), (0, "6.553500e+04")):
        raw = binding_handle(text, "t", reg)
        found = "0.000000e+00"
        if raw:
            ann = {m[1] for m in re.finditer(rf"^\s+({V}) = call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, "
                                             rf"%dx\.types\.Handle {re.escape(raw)},", text, re.M)}
            for name, (res, comp) in ir.resret.items():
                line = ir.lines[ir.defs[res]] if res in ir.defs else ""
                m = re.search(rf"@dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle ({V}),", line)
                if comp == 0 and m and m[1] in ann:
                    if scale is None:
                        found = name
                    else:
                        users = [n for n, (k, a, b) in ir.binops.items() if k == "fmul" and name in (a, b)
                                 and scale in (a, b)]
                        found = users[0] if users else found
                    break
        out.append(found)
    return tuple(out)


def smoothstep(em: Emitter, x, lo: float, hi: float) -> str:
    t = em.sat(em.mad(x, 1.0 / (hi - lo), -lo / (hi - lo)))
    return em.mul(em.mul(t, t), em.mad(t, -2.0, 3.0))


def slice_bottom(k: int) -> float:
    return 15.625 * k * k


def type_weights(em: "Emitter", values: dict, terrain: str) -> tuple[list, list]:
    """The cloud types of each of the 31 slices from the column's weather
    values (layout and rules above): per slice whether it is in a layer, and
    its weights [Sc, St, Ac, As] (0 outside layers; cumulus is the rest)."""
    n = WEATHER_SLICES
    inside = [em.cmp("ogt", values[k], TYPES_IN_LAYER_C) for k in range(n)]
    # each slice's layer: base and cover up from below, top and cover down from above
    base, cover_up = [], []
    for k in range(n):
        if k == 0:
            base.append(0.0)
            cover_up.append(values[0])
            continue
        base.append(em.select(inside[k - 1], base[k - 1], slice_bottom(k)))
        cover_up.append(em.max(values[k], em.select(inside[k - 1], cover_up[k - 1], 0.0)))
    top, cover = [None] * n, [None] * n
    for k in reversed(range(n)):
        if k == n - 1:
            top[k], cover[k] = slice_bottom(k + 1), cover_up[k]
            continue
        top[k] = em.select(inside[k + 1], top[k + 1], slice_bottom(k + 1))
        cover[k] = em.max(cover_up[k], em.select(inside[k + 1], cover[k + 1], 0.0))
    weights = []
    for k in range(n):
        depth = em.sub(top[k], base[k])
        above = em.sub(base[k], terrain)
        broken = smoothstep(em, cover[k], *TYPES_BROKEN)
        low = em.sub(1.0, smoothstep(em, above, *TYPES_LOW_BASE))
        ice = em.sat(em.mad(em.sub(base[k], "%mod.coh"), 1.0 / TYPES_ICE_BLEND_M, 1.0))
        high = em.mul(em.mul(ice, ice), em.mad(ice, -2.0, 3.0))
        mid = em.mul(em.sub(1.0, low), em.sub(1.0, high))
        deep = smoothstep(em, depth, *TYPES_DEEP)
        st_base = em.sub(1.0, smoothstep(em, above, *TYPES_ST_BASE))
        st_thin = em.sub(1.0, smoothstep(em, depth, *TYPES_ST_DEPTH))
        sc_thin = em.sub(1.0, smoothstep(em, depth, *TYPES_SC_DEPTH))
        st = em.mul(em.mul(low, st_base), st_thin)  # (any cover: FEW/SCT are fractus)
        sc = em.mul(broken, em.sub(em.mul(low, sc_thin), st))
        mid_nd = em.mul(mid, em.sub(1.0, deep))
        as_ = em.mul(em.mul(mid_nd, broken), smoothstep(em, depth, *TYPES_AS_DEPTH))
        ac = em.sub(mid_nd, as_)
        weights.append([em.select(inside[k], w, 0.0) for w in (sc, st, ac, as_)])
    return inside, weights


def cloud_types_lines(values: dict | None, tx: str, ty: str, terrain: str, shares: dict | None = None,
                      anvil: tuple | None = None, tower: tuple | None = None) -> list[str]:
    """ch_cloudDensity, after the column's stores (in the block they end in;
    ends in a new block): the cloud types (layout above). Without values (the
    layer family), the centre thread only writes 0 over the magic, and the
    in-cloud fog's floor from its layers (LAYER_FLOOR); with them (the live
    family), it writes 0 over that floor's magic. shares:
    slice -> the storm cells' stratiform share there (apply_cb_towers), which
    goes to altostratus, the other weights making room; anvil: their (level,
    cover) for the renderer's cirrus, written at ANVIL_REGION; tower: the
    towers' (mark, base) for the renderer's sky light, at TOWER_REGION."""
    t = "%dx.types.Handle"
    lines = [
        f"  %mod.ty.fb = and i32 %mod.cv.flags, {DEBUG_BUFFER_TYPES}",
        "  %mod.ty.fon = icmp ne i32 %mod.ty.fb, 0",
        f"  %mod.ty.cx = icmp eq i32 {tx}, %mod.cv.half",
        f"  %mod.ty.cy = icmp eq i32 {ty}, %mod.cv.half",
        "  %mod.ty.c0 = and i1 %mod.ty.cx, %mod.ty.cy",
        "  %mod.ty.c = and i1 %mod.ty.c0, %mod.ty.fon",
    ]
    handle = [f"  %mod.ty.uh = call {t} @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
              f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
              f"  %mod.ty.u = call {t} @dx.op.annotateHandle(i32 216, {t} %mod.ty.uh, "
              "%dx.types.ResourceProperties { i32 4107, i32 0 })"]
    if values is None:
        # ... and the in-cloud fog's floor from the layers (LAYER_FLOOR): the lowest covered base, MSL
        rr = "%dx.types.CBufRet.f32"
        floor = [f"  %mod.lf.b = call {rr} @dx.op.cbufferLoadLegacy.f32(i32 59, {t} %mod.cv.user, i32 6)",
                 f"  %mod.lf.c = call {rr} @dx.op.cbufferLoadLegacy.f32(i32 59, {t} %mod.cv.user, i32 8)"]
        for j in range(3):
            floor += [f"  %mod.lf.b{j} = extractvalue {rr} %mod.lf.b, {j}",
                      f"  %mod.lf.c{j} = extractvalue {rr} %mod.lf.c, {j}",
                      f"  %mod.lf.k{j} = fcmp fast ogt float %mod.lf.c{j}, 0.000000e+00",
                      f"  %mod.lf.s{j} = select i1 %mod.lf.k{j}, float %mod.lf.b{j}, float {f32(LAYER_FLOOR_NONE_M)}"]
        floor += [
            "  %mod.lf.m0 = call float @dx.op.binary.f32(i32 36, float %mod.lf.s0, float %mod.lf.s1)",
            "  %mod.lf.m = call float @dx.op.binary.f32(i32 36, float %mod.lf.m0, float %mod.lf.s2)",
            f"  %mod.lf.w = extractvalue {rr} %mod.lf.b, 3",
            "  %mod.lf.agl = fcmp fast ogt float %mod.lf.w, 0.000000e+00",
            f"  %mod.lf.t = select i1 %mod.lf.agl, float {terrain}, float 0.000000e+00",
            "  %mod.lf.h = fadd fast float %mod.lf.m, %mod.lf.t",
            "  %mod.lf.hi = bitcast float %mod.lf.h to i32",
            "  %mod.lf.fr = lshr i32 %mod.cv.flags, 16",
            f"  call void @dx.op.rawBufferStore.i32(i32 140, {t} %mod.ty.u, i32 {LAYER_FLOOR}, i32 undef, "
            f"i32 %mod.lf.hi, i32 {LAYER_FLOOR_MAGIC}, i32 %mod.lf.fr, i32 0, i8 15, i32 4)",
        ]
        return lines + [
            "  br i1 %mod.ty.c, label %mod.cgb.tyz, label %mod.cgb.tyend",
            "",
            "mod.cgb.tyz:",
            *handle,
            f"  call void @dx.op.rawBufferStore.i32(i32 140, {t} %mod.ty.u, i32 {TYPES_REGION}, i32 undef, i32 0, "
            "i32 undef, i32 undef, i32 undef, i8 1, i32 4)",
            *floor,
            "  br label %mod.cgb.tyend",
            "",
            "mod.cgb.tyend:",
        ]
    # the first thread of each cell (and of the grid's column: tx * TYPES_N / N)
    lines += [
        f"  %mod.ty.x7 = mul i32 {tx}, {TYPES_N}",
        f"  %mod.ty.y7 = mul i32 {ty}, {TYPES_N}",
        "  %mod.ty.xr = urem i32 %mod.ty.x7, %mod.cv.n",
        "  %mod.ty.yr = urem i32 %mod.ty.y7, %mod.cv.n",
        f"  %mod.ty.xf = icmp ult i32 %mod.ty.xr, {TYPES_N}",
        f"  %mod.ty.yf = icmp ult i32 %mod.ty.yr, {TYPES_N}",
        f"  %mod.ty.xi = icmp ult i32 {tx}, %mod.cv.n",
        f"  %mod.ty.yi = icmp ult i32 {ty}, %mod.cv.n",
        "  %mod.ty.g0 = and i1 %mod.ty.xf, %mod.ty.yf",
        "  %mod.ty.g1 = and i1 %mod.ty.xi, %mod.ty.yi",
        "  %mod.ty.g2 = and i1 %mod.ty.g0, %mod.ty.g1",
        "  %mod.ty.go = and i1 %mod.ty.g2, %mod.ty.fon",
        "  br i1 %mod.ty.go, label %mod.cgb.ty, label %mod.cgb.tyend",
        "",
        "mod.cgb.ty:",
        *handle,
        "  br i1 %mod.ty.c, label %mod.cgb.tyh, label %mod.cgb.tyw",
        "",
        "mod.cgb.tyh:",
        "  %mod.ty.nf = uitofp i32 %mod.cv.n to float",
        "  %mod.ty.of = fdiv fast float 6.400000e+01, %mod.ty.nf",
        "  %mod.ty.oi = bitcast float %mod.ty.of to i32",
        "  %mod.ty.fr = lshr i32 %mod.cv.flags, 16",
        f"  call void @dx.op.rawBufferStore.i32(i32 140, {t} %mod.ty.u, i32 {TYPES_REGION}, i32 undef, "
        f"i32 {TYPES_MAGIC}, i32 %mod.ty.fr, i32 %mod.cv.n, i32 %mod.ty.oi, i8 15, i32 4)",
        # (live weather: no layer floor, LAYER_FLOOR's magic wiped every run)
        f"  call void @dx.op.rawBufferStore.i32(i32 140, {t} %mod.ty.u, i32 {LAYER_FLOOR + 4}, i32 undef, i32 0, "
        "i32 undef, i32 undef, i32 undef, i8 1, i32 4)",
        "  br label %mod.cgb.tyw",
        "",
        "mod.cgb.tyw:",
        "  %mod.ty.gx = udiv i32 %mod.ty.x7, %mod.cv.n",
        "  %mod.ty.gy = udiv i32 %mod.ty.y7, %mod.cv.n",
        f"  %mod.ty.gc0 = mul i32 %mod.ty.gy, {TYPES_N}",
        "  %mod.ty.gc = add i32 %mod.ty.gc0, %mod.ty.gx",
        "  %mod.ty.go0 = shl i32 %mod.ty.gc, 2",
        f"  %mod.ty.go1 = add i32 %mod.ty.go0, {TYPES_REGION + 16}",
    ]
    em = Emitter("ty.")
    n = WEATHER_SLICES
    inside, weights = type_weights(em, values, terrain)
    # outside a layer: the layer's below, else the one above (weights are 0 outside layers)
    words = []
    for k in range(TYPES_SLICES):
        out = []
        for c in range(4):
            above = weights[k + 1][c] if k + 1 < n else 0.0
            near = em.select(inside[k - 1], weights[k - 1][c], above) if 1 <= k <= n else above
            out.append(em.lit(em.select(inside[k], weights[k][c], near) if k < n else near))
        if shares and k in shares:
            keep = em.sub(1.0, shares[k])
            out = [em.mul(o, keep) for o in out[:3]] + [em.mad(out[3], keep, shares[k])]
        words.append(out)
    lines += em.lines
    for k, out in enumerate(words):
        w = pack_unorm8(out, f"ty.p{k}.", lines)
        lines += [f"  %mod.ty.a{k} = add i32 %mod.ty.go1, {4 * TYPES_N * TYPES_N * k}",
                  f"  call void @dx.op.rawBufferStore.i32(i32 140, {t} %mod.ty.u, i32 %mod.ty.a{k}, i32 undef, "
                  f"i32 {w}, i32 undef, i32 undef, i32 undef, i8 1, i32 4)"]
    if anvil:
        lines += ["  %mod.ty.an0 = shl i32 %mod.ty.gc, 3",
                  f"  %mod.ty.an = add i32 %mod.ty.an0, {ANVIL_REGION}",
                  f"  call void @dx.op.rawBufferStore.f32(i32 140, {t} %mod.ty.u, i32 %mod.ty.an, i32 undef, "
                  f"float {anvil[0]}, float {anvil[1]}, float undef, float undef, i8 3, i32 4)"]
    if tower:
        lines += [f"  %mod.ty.tw = add i32 %mod.ty.an0, {TOWER_REGION}",
                  f"  call void @dx.op.rawBufferStore.f32(i32 140, {t} %mod.ty.u, i32 %mod.ty.tw, i32 undef, "
                  f"float {tower[0]}, float {tower[1]}, float undef, float undef, i8 3, i32 4)"]
    return lines + ["  br label %mod.cgb.tyend", "", "mod.cgb.tyend:"]


# Experiment, the sliced-cake layer (notes/xplane/gaps). MSFS's weather map gives a whole region one layer, and in the
# captured volumes the shape stays near 0 through it and then drops by about .3 within one slice, more than the
# erosion's reach (+.0625), so the erosion can't move the top: at Paros 67 % of the columns end in one slice. All in
# the generator, so every march and the shadows see the same shape, and nothing runs per frame.
# DebugCapture bit 15, gentle tops: going up, the shape falls by at most TOP_SLOPE_PER_KM, whatever the kind of cloud,
# and only outside the surface (TOP_CAP_X, one 8-bit step below 0), so that the erosion decides where a top ends.
# Bases stay flat: it only acts going up.
# ... and C30's slot < 0, rising air, strength -C30 (the render shaders read max(C30, 0)): air doesn't rise the same everywhere, so each place gets a lift
# (0..1, a coarse level of MSFS's own shape noise: a cloud's middle lifts most, neighbours differ, and it drifts with the
# clouds). The more lift, the slower the shape falls going up, so the erosion carries the cloud up to TOP_RISE_KM[1]
# above where it would have ended, and the extinction carries on up with it (thinning over TOP_RISE_CARRY_KM), or the
# tall parts would be thin. Zero lift is gentle tops. Spread of the visible tops (p10-p90) about 1.9 x. Stopping weak
# columns low inside the layer was tried: it lost 19 % of the cloud seen from above and added no spread.
# TOP_RISE_COMP holds that cover. Offline with stand-in erosion noise it isn't reliable, so it's set from the screen,
# straight down in the sim. Flattened decks keep the gentle slope and get no rising air, nor do the slices above them in
# that column (stratiform tops are capped; the deck's own slices alone weren't enough: towers grew out of an overcast,
# user's test at LJLJ, 6 Nov). The inside of a cloud (towers) isn't touched, and it stops at TOP_RISE_SLICES (6 km).
DEBUG_CLOUD_TOPS = 1 << 15
TOP_SLOPE_PER_KM = 0.128  # (about .04 per slice at 1.5 km, the DECK_SLOPE that decks already have)
TOP_CAP_X = 127.0 / 255.0
TOP_ERODE_REACH = 0.0625  # the erosion's most, in shape units
TOP_RISE_KM = (TOP_ERODE_REACH / TOP_SLOPE_PER_KM, 2.5)  # how far the shape takes to fall out of the erosion's reach, at lift 0 and 1
TOP_RISE_POWER = 2  # many low, few tall
TOP_RISE_COMP = 0.0  # (measured on screen, straight down; offline's -.006 lost 31 % of the cloud in the sim)
# Far down only the erosion's rare peaks still make cloud, and they float detached above the tops. So the shape falls
# faster the further down it is, 1 + TOP_RISE_CURVE_X (depth / TOP_ERODE_REACH)^2 times. A soft curve: a sharp bend made
# the walls again (edges at the surface where the shape falls past the erosion's reach within a column: 7-8 %, here 2-3 %,
# off and gentle tops 3-4 %; the rare peaks' share falls by about a fifth).
TOP_RISE_CURVE_X = 2.0
TOP_RISE_CARRY_KM = 3.0
TOP_RISE_SLICES = 20
TOP_RISE_W = 0.3  # the noise's depth: about 1.3 km up, where its pattern matches the low slices'
TOP_RISE_LOD = 1.0  # above the level the shape's lookup uses (.6 km columns): about 1.2 km
TOP_RISE_MIX = (0.2, 0.2, 0.35, 0.25)  # x and y vary over many km, z and w from cloud to cloud
TOP_RISE_NOISE = (0.746, 0.894)  # p5 and p95 of the mix at that level (t4's texels, capture 505)
TOP_RISE_INSIDE_X = (0.55, 0.60)  # stored shape: untouched from the second value up
TOP_RISE_RAISED_X = 0.01  # the stored shape raised by this much: the extinction carries on fully


def top_limit(k: int) -> float:
    """The most the stored shape falls from slice k - 1 to slice k (the slices are 15.625 (k + .5)^2 m up)."""
    return TOP_SLOPE_PER_KM * (31.25 * k / 1000.0) / 2.0


def find_shape_noise_lookup(ir: Ir, text: str) -> dict:
    """ch_cloudDensity: the first lookup of the shape noise t4 (handles, u, v, level) and its line."""
    raw = binding_handle(text, "t", 4)
    need(raw, "no t4")
    handles = set(re.findall(rf"(%\d+) = call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle {re.escape(raw)},", text))
    for i, line in enumerate(ir.lines):
        m = re.match(rf"\s+{V} = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, %dx\.types\.Handle ({V}), "
                     rf"%dx\.types\.Handle ({V}), float ({V}), float ({V}), float [^,]+, float undef, i32 0, i32 0, i32 0, "
                     rf"float ({V})\)", line)
        if m and m[1] in handles:
            return {"at": i, "tex": m[1], "sampler": m[2], "u": m[3], "v": m[4], "lod": m[5]}
    need(False, "no lookup of the shape noise")


def apply_deck_tops(ir: Ir, text: str, values: dict) -> str:
    """ch_cloudDensity, live-weather family, after the towers: going up from a
    flattened slice k (its flat top fl_k, apply_metar_anchor), the stored shape
    x_k+1 rises toward x'_k - DECK_SLOPE / 2 by sat(fl_k / DECK_FLATTEN), x'_k
    being slice k's stored shape after this. Exactly stock where fl_k = 0.
    With DebugCapture bit 15 also the gentle tops and rising air above."""
    stores = {}
    for i, line in enumerate(ir.lines):
        m = re.match(r"(\s+call void @dx\.op\.textureStore\.f32\(i32 67, %dx\.types\.Handle \S+, i32 \S+, i32 \S+, "
                     r"i32 (\d+), )float ([^,]+), float ([^,]+), (float [^,]+, float [^,]+, i8 15\).*)$", line)
        if m:
            stores[int(m[2])] = (i, m)
    need(sorted(stores) == list(range(CG_SLICES)), "not 32 slice stores")
    need(all(stores[k][0] < stores[k + 1][0] for k in range(CG_SLICES - 1)), "the slice stores aren't in order")
    first = stores[1][0]
    look = find_shape_noise_lookup(ir, text)
    need(look["at"] in dominating_lines(ir, first), "the shape noise's lookup doesn't reach the stores")
    em = Emitter("gt.")
    own = em.sat(em.sub(0.0, "%mod.C30"))
    mx, my, mz, mw = TOP_RISE_MIX
    noise = em.mad("%mod.gt.nx", mx, em.mad("%mod.gt.ny", my, em.mad("%mod.gt.nz", mz, em.mul("%mod.gt.nw", mw))))
    lo, hi = TOP_RISE_NOISE
    lift = em.sat(em.mul(em.sub(noise, lo), 1.0 / (hi - lo)))
    em.lines.append(f"  %mod.gt.lift = fadd fast float {lift}, 0.000000e+00")
    d0, d1 = TOP_RISE_KM
    lifted = lift
    for _ in range(TOP_RISE_POWER - 1):
        lifted = em.mul(lifted, lift)
    climb = em.mad(lifted, d1 - d0, d0)
    slope = em.mad(own, em.sub(em.div(TOP_ERODE_REACH, climb), TOP_SLOPE_PER_KM), TOP_SLOPE_PER_KM)
    comp = em.mul(own, TOP_RISE_COMP / 2.0)
    head = [f"  %mod.gt.b = and i32 %mod.ma.flags, {DEBUG_CLOUD_TOPS}", "  %mod.gt.on = icmp ne i32 %mod.gt.b, 0"] + em.lines
    x_prev, y_prev = stores[0][1][3], stores[0][1][4]
    deck_below = 0.0
    edits = []
    x0, x1 = TOP_RISE_INSIDE_X
    for k in range(1, WEATHER_SLICES):
        i, m = stores[k]
        fl = f"%mod.ma.k{k - 1}.fl"
        here = f"%mod.ma.k{k}.fl"
        need(fl in ir.defs and here in ir.defs, f"slice {k - 1}: no flat top")
        em = Emitter(f"dt{k}.")
        a = em.sat(em.mul(fl, 1.0 / DECK_FLATTEN))
        flat = em.cmp("ogt", fl, 0.0)
        rise = em.max(em.sub(em.sub(x_prev, DECK_SLOPE / 2), m[3]), 0.0)
        off = em.select(flat, em.mad(a, rise, m[3]), m[3])
        # the experiment
        near = em.sat(em.mul(em.sub(x1, m[3]), 1.0 / (x1 - x0)))
        open_top = em.sub(1.0, em.sat(em.mul(here, 1.0 / DECK_FLATTEN)))
        shaped = em.sat(em.add(m[3], em.mul(em.mul(comp, near), open_top)))
        rise_on = em.max(em.sub(em.sub(x_prev, DECK_SLOPE / 2), shaped), 0.0)
        on = em.select(flat, em.mad(a, rise_on, shaped), shaped)
        if k < TOP_RISE_SLICES:
            deck_below = em.max(a, deck_below)
            risen = em.mul(em.sub(1.0, deck_below), own)
            local = em.mad(deck_below, em.sub(TOP_SLOPE_PER_KM, slope), slope)  # (a flattened deck below: the gentle slope)
            depth = em.sat(em.mul(em.sub(0.5, x_prev), 2.0 / TOP_ERODE_REACH))
            curve = em.mul(risen, em.mul(em.mul(depth, depth), TOP_RISE_CURVE_X))
            limit = em.mul(em.mul(local, top_limit(k) / TOP_SLOPE_PER_KM), em.add(curve, 1.0))
        else:
            limit = top_limit(k)
        gentle = em.max(on, em.min(em.sub(x_prev, limit), TOP_CAP_X))
        x = em.select("%mod.gt.on", gentle, off)
        if k < TOP_RISE_SLICES:
            raised = em.sat(em.mul(em.sub(gentle, m[3]), 1.0 / TOP_RISE_RAISED_X))
            thin = math.exp(-(31.25 * k / 1000.0) / TOP_RISE_CARRY_KM / 2.0)
            carry = em.add(em.mul(em.sub(y_prev, 0.5), thin), 0.5)
            more = em.mul(em.mul(raised, risen), em.max(em.sub(carry, m[4]), 0.0))
            y = em.select("%mod.gt.on", em.add(m[4], more), m[4])
        else:
            y = m[4]
        edits.append((i, em.lines + [f"{m[1]}float {x}, float {y}, {m[5]}"]))
        x_prev, y_prev = x, y
    for i, lines in sorted(edits, key=lambda e: -e[0]):
        ir.lines[i:i + 1] = lines
    ir.lines[first:first] = head
    rr = "%dx.types.ResRet.f32"
    ir.lines[look["at"] + 1:look["at"] + 1] = [
        f"  %mod.gt.l = fadd fast float {look['lod']}, {f32(TOP_RISE_LOD)}",
        f"  %mod.gt.t = call {rr} @dx.op.sampleLevel.f32(i32 62, %dx.types.Handle {look['tex']}, %dx.types.Handle {look['sampler']}, "
        f"float {look['u']}, float {look['v']}, float {f32(TOP_RISE_W)}, float undef, i32 0, i32 0, i32 0, float %mod.gt.l)",
        f"  %mod.gt.nx = extractvalue {rr} %mod.gt.t, 0",
        f"  %mod.gt.ny = extractvalue {rr} %mod.gt.t, 1",
        f"  %mod.gt.nz = extractvalue {rr} %mod.gt.t, 2",
        f"  %mod.gt.nw = extractvalue {rr} %mod.gt.t, 3",
    ]
    return (f"deck tops: the shape drops at most {DECK_SLOPE} per slice above flattened slices; gentle tops at "
            f"{TOP_SLOPE_PER_KM} per km and rising air with DebugCapture bit 15 ({len(edits)} stores)")


def patch_cloud_gen_capture(text: str) -> tuple[str, str]:
    """ch_cloudDensity, every variant: on capture (DebugCapture bits 0 and 6)
    dump its constants, its input textures and its output (layout above) into
    the debug buffer, appended after the stores and before the return. In the
    live-weather family also the METAR anchoring (apply_metar_anchor, C20-C31),
    stock while C20 <= 0."""
    ir = Ir(text)
    anchor = "no METAR anchoring (not the live-weather family)"
    values = None
    if all(srv_shapes(text).get(reg) == sh for reg, sh in CG_LAYOUTS["weather map"]["shapes"].items()):
        values = find_weather_values(ir)  # (the anchoring keeps their names)
        anchor = apply_metar_anchor(ir, text)
        ir.reindex()
        anchor += "; " + apply_speck_suppression(ir, values)  # (from the anchored values)
        ir.reindex()
        anchor += "; " + apply_cb_towers(ir, text, values)
        ir.reindex()
        anchor += "; " + apply_deck_tops(ir, text, values)
        ir.reindex()
    tids = re.findall(r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([01])\)", text, re.M)
    tid = {int(c): n for n, c in tids}
    need(sorted(tid) == [0, 1], "no 2D thread id")
    tx, ty = tid[0], tid[1]
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    need(len(rets) == 1, f"{len(rets)} returns")
    stores = []
    for i, l in enumerate(ir.lines):
        m = re.match(r"\s+call void @dx\.op\.textureStore\.f32\(i32 67, %dx\.types\.Handle [%\w.]+, "
                     rf"i32 {re.escape(tx)}, i32 {re.escape(ty)}, i32 (\d+), float ([^,]+), float ([^,]+), "
                     r"float ([^,]+), float ([^,]+), i8 15\)", l)
        if m:
            stores.append((i, int(m[1]), [m[2], m[3], m[4], m[5]]))
    need(sorted(k for _, k, _ in stores) == list(range(CG_SLICES)), "not 32 slice stores at the thread's column")
    first, last = min(i for i, _, _ in stores), max(i for i, _, _ in stores)
    need(not any(l.startswith("; <label>") or re.match(r"^[\w.]+:", l) for l in ir.lines[first:last]),
         "the slice stores span blocks")
    br = next(i for i in range(last + 1, len(ir.lines)) if ir.lines[i].strip().startswith(("br ", "ret ")))
    need(re.match(r"\s+br label %[\w.]+$", ir.lines[br]), "the slice stores don't end in an unconditional branch")
    shapes = srv_shapes(text)
    layout = next((name for name, lay in CG_LAYOUTS.items()
                   if all(shapes.get(reg) == sh for reg, sh in lay["shapes"].items())), None)
    lay = CG_LAYOUTS.get(layout, {})
    map2d = layout == "layers" and shapes.get(4) == 2
    flags = lay.get("flag", 0) | (CG_MAP2D_FLAG if map2d else 0)
    base = CLOUD_GEN_REGION
    uav_lines = ["  %mod.cg.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
                 f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
                 "  %mod.cg.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.cg.uh, "
                 "%dx.types.ResourceProperties { i32 4107, i32 0 })"]

    # ---- the output, right after its stores: centre window and every 4th column
    vals = {k: v for _, k, v in stores}
    out = capture_flag_lines("cv", 1 | DEBUG_BUFFER_16MB)
    t = "%dx.types.CBufRet.f32"
    user0 = []
    user = annotated(text, "cb", 0, "%mod.cv.user", user0)
    need(user, "no User cbuffer (cb0)")
    out += user0 + [
        f"  %mod.cv.u1 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.cv.user, i32 1)",
        f"  %mod.cv.inv = extractvalue {t} %mod.cv.u1, 0",
        "  %mod.cv.nf = fdiv fast float 1.000000e+00, %mod.cv.inv",
        "  %mod.cv.nr = fadd fast float %mod.cv.nf, 5.000000e-01",
        "  %mod.cv.n = fptoui float %mod.cv.nr to i32",
        "  %mod.cv.half = lshr i32 %mod.cv.n, 1",
        f"  %mod.cv.lo = sub i32 %mod.cv.half, {CG_VOL_N // 2}",
        f"  %mod.cv.dx = sub i32 {tx}, %mod.cv.lo",
        f"  %mod.cv.dy = sub i32 {ty}, %mod.cv.lo",
        f"  %mod.cv.icx = icmp ult i32 %mod.cv.dx, {CG_VOL_N}",
        f"  %mod.cv.icy = icmp ult i32 %mod.cv.dy, {CG_VOL_N}",
        "  %mod.cv.ic = and i1 %mod.cv.icx, %mod.cv.icy",
        f"  %mod.cv.mx = and i32 {tx}, 3",
        f"  %mod.cv.my = and i32 {ty}, 3",
        "  %mod.cv.mxy = or i32 %mod.cv.mx, %mod.cv.my",
        "  %mod.cv.m0 = icmp eq i32 %mod.cv.mxy, 0",
        f"  %mod.cv.sx = lshr i32 {tx}, 2",
        f"  %mod.cv.sy = lshr i32 {ty}, 2",
        f"  %mod.cv.isx = icmp ult i32 %mod.cv.sx, {CG_VOL_N}",
        f"  %mod.cv.isy = icmp ult i32 %mod.cv.sy, {CG_VOL_N}",
        "  %mod.cv.is0 = and i1 %mod.cv.isx, %mod.cv.isy",
        "  %mod.cv.is = and i1 %mod.cv.is0, %mod.cv.m0",
        "  %mod.cv.any = or i1 %mod.cv.ic, %mod.cv.is",
        "  %mod.cv.go = and i1 %mod.cv.on, %mod.cv.any",
        "  br i1 %mod.cv.go, label %mod.cgb.vol, label %mod.cgb.vend",
        "",
        "mod.cgb.vol:",
    ]
    words = [pack_unorm8(vals[k], f"cv.p{k}.", out) for k in range(CG_SLICES)]
    out += [
        "  br i1 %mod.cv.ic, label %mod.cgb.vc, label %mod.cgb.vs0",
        "",
        "mod.cgb.vc:",
        f"  %mod.cv.ci0 = mul i32 %mod.cv.dy, {CG_VOL_N}",
        "  %mod.cv.ci = add i32 %mod.cv.ci0, %mod.cv.dx",
        f"  %mod.cv.co0 = mul i32 %mod.cv.ci, {4 * CG_SLICES}",
        f"  %mod.cv.co = add i32 %mod.cv.co0, {base + CG_VOL}",
    ]
    out += ["  %mod.cv.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
            f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
            "  %mod.cv.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.cv.uh, "
            "%dx.types.ResourceProperties { i32 4107, i32 0 })"]
    store_words("%mod.cv.u", "%mod.cv.co", words, out, "cv.c")
    terrain = column_terrain(ir, text)
    weight = ("%mod.ma.w", "%mod.ma.dist") if "%mod.ma.w = " in "\n".join(ir.lines) else ("0.000000e+00",) * 2
    out += [f"  %mod.cv.tofs0 = shl i32 %mod.cv.ci, 4",
            f"  %mod.cv.tofs = add i32 %mod.cv.tofs0, {base + CG_COLUMNS}",
            "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.cv.u, i32 %mod.cv.tofs, i32 undef, "
            + ", ".join(f"float {v}" for v in (*terrain, *weight)) + ", i8 15, i32 4)"]
    out += [
        "  br label %mod.cgb.vs0",
        "",
        "mod.cgb.vs0:",
        "  br i1 %mod.cv.is, label %mod.cgb.vs, label %mod.cgb.vend",
        "",
        "mod.cgb.vs:",
        f"  %mod.cv.si0 = mul i32 %mod.cv.sy, {CG_VOL_N}",
        "  %mod.cv.si = add i32 %mod.cv.si0, %mod.cv.sx",
        f"  %mod.cv.so0 = mul i32 %mod.cv.si, {4 * CG_SLICES}",
        f"  %mod.cv.so = add i32 %mod.cv.so0, {base + CG_VOLSUB}",
        "  %mod.cv.vh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        "  %mod.cv.v = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.cv.vh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
    ]
    store_words("%mod.cv.v", "%mod.cv.so", words, out, "cv.s")
    out += [
        "  br label %mod.cgb.vend",
        "",
        "mod.cgb.vend:",
        *cloud_types_lines(values, tx, ty, terrain[1], getattr(ir, "cb_type_shares", None),
                           getattr(ir, "cb_anvil", None), getattr(ir, "cb_tower", None)),
        ir.lines[br],
    ]
    ir.lines[br:br + 1] = out

    # ---- header, cbuffers and textures, before the return (every thread)
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    r = capture_flag_lines("cg", 1 | DEBUG_BUFFER_16MB) + [
        "  br i1 %mod.cg.on, label %mod.cgb.t, label %mod.cgb.end",
        "",
        "mod.cgb.t:",
    ] + uav_lines
    handles = {}
    if layout:
        for reg in sorted({lay["noise"], lay["lut"], *lay["maps"], *lay["precip"]} | ({4} if map2d else set())):
            handles[reg] = annotated(text, "t", reg, f"%mod.cg.t{reg}", r)
            need(handles[reg], f"no annotation for t{reg}")
    hdr = []
    need(annotated(text, "cb", 0, "%mod.cg.user", hdr), "no User cbuffer (cb0)")
    post = annotated(text, "cb", 2, "%mod.cg.post", hdr)
    hdr += [
        f"  %mod.cg.u1 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.cg.user, i32 1)",
        f"  %mod.cg.inv = extractvalue {t} %mod.cg.u1, 0",
        "  %mod.cg.nf = fdiv fast float 1.000000e+00, %mod.cg.inv",
        "  %mod.cg.nr = fadd fast float %mod.cg.nf, 5.000000e-01",
        "  %mod.cg.n = fptoui float %mod.cg.nr to i32",
    ]
    store_words("%mod.cg.u", str(base), ["%mod.cg.stamp", str(CG_VERSION), str(flags), "%mod.cg.n"], hdr, "cg.h")
    if layout:
        for j, reg in enumerate(lay["dims"]):
            if reg not in handles:
                store_words("%mod.cg.u", str(base + CG_DIMS + 16 * j), ["0"] * 4, hdr, f"cg.dz{j}")
                continue
            hdr.append(f"  %mod.cg.d{reg} = call %dx.types.Dimensions @dx.op.getDimensions(i32 72, "
                       f"%dx.types.Handle {handles[reg]}, i32 0)")
            dims = []
            for k in range(4):
                if k == 2 and shapes[reg] == 2:  # (the validator rejects reading a 2D texture's depth)
                    dims.append("0")
                    continue
                hdr.append(f"  %mod.cg.d{reg}.{k} = extractvalue %dx.types.Dimensions %mod.cg.d{reg}, {k}")
                dims.append(f"%mod.cg.d{reg}.{k}")
            store_words("%mod.cg.u", str(base + CG_DIMS + 16 * j), dims, hdr, f"cg.dd{reg}")
    store_cbuffer("%mod.cg.u", "%mod.cg.user", CG_USER_REGS, base + CG_USER, hdr, "cg.ur")
    store_cbuffer("%mod.cg.u", "%mod.cah", CLOUD_TUNABLES_SIZE // 16, base + CG_CLOUD, hdr, "cg.cr")
    if post:
        store_cbuffer("%mod.cg.u", "%mod.cg.post", CG_POST_REGS, base + CG_POST, hdr, "cg.pr")
    r += [
        f"  %mod.cg.x0 = icmp eq i32 {tx}, 0",
        f"  %mod.cg.y0 = icmp eq i32 {ty}, 0",
        "  %mod.cg.xy0 = and i1 %mod.cg.x0, %mod.cg.y0",
        "  br i1 %mod.cg.xy0, label %mod.cgb.hdr, label %mod.cgb.tex",
        "",
        "mod.cgb.hdr:",
    ] + hdr + [
        "  br label %mod.cgb.tex",
        "",
        "mod.cgb.tex:",
    ]
    if layout:
        rr = "%dx.types.ResRet.f32"
        r += [
            f"  %mod.cg.lx = icmp ult i32 {tx}, {CG_LUT_N}",
            "  %mod.cg.lut = and i1 %mod.cg.lx, %mod.cg.y0",
            "  br i1 %mod.cg.lut, label %mod.cgb.lut, label %mod.cgb.map0",
            "",
            "mod.cgb.lut:",
            f"  %mod.cg.lr = call {rr} @dx.op.textureLoad.f32(i32 66, %dx.types.Handle {handles[lay['lut']]}, i32 0, "
            f"i32 {tx}, i32 0, i32 undef, i32 undef, i32 undef, i32 undef)",
            f"  %mod.cg.lv = extractvalue {rr} %mod.cg.lr, 0",
            f"  %mod.cg.lo0 = shl i32 {tx}, 2",
            f"  %mod.cg.lo = add i32 %mod.cg.lo0, {base + CG_LUT}",
            "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.cg.u, i32 %mod.cg.lo, i32 undef, "
            "float %mod.cg.lv, float undef, float undef, float undef, i8 1, i32 4)",
            "  br label %mod.cgb.map0",
            "",
            "mod.cgb.map0:",
            f"  %mod.cg.mxi = icmp ult i32 {tx}, {CG_MAP_N}",
            f"  %mod.cg.myi = icmp ult i32 {ty}, {CG_MAP_N}",
            "  %mod.cg.mi = and i1 %mod.cg.mxi, %mod.cg.myi",
            "  br i1 %mod.cg.mi, label %mod.cgb.map, label %mod.cgb.noise0",
            "",
            "mod.cgb.map:",
            f"  %mod.cg.mc0 = mul i32 {ty}, {CG_MAP_N}",
            f"  %mod.cg.mc = add i32 %mod.cg.mc0, {tx}",
        ]
        for j, reg in enumerate(lay["maps"]):
            slices = []
            for k in range(CG_SLICES):
                r += [f"  %mod.cg.m{reg}r{k} = call {rr} @dx.op.textureLoad.f32(i32 66, %dx.types.Handle "
                      f"{handles[reg]}, i32 0, i32 {tx}, i32 {ty}, i32 {k}, i32 undef, i32 undef, i32 undef)",
                      f"  %mod.cg.m{reg}v{k} = extractvalue {rr} %mod.cg.m{reg}r{k}, 0"]
                slices.append(f"%mod.cg.m{reg}v{k}")
            words = [pack_unorm8(slices[q:q + 4], f"cg.m{reg}p{q}.", r) for q in range(0, CG_SLICES, 4)]
            r += [f"  %mod.cg.m{reg}o0 = mul i32 %mod.cg.mc, {CG_SLICES}",
                  f"  %mod.cg.m{reg}o = add i32 %mod.cg.m{reg}o0, {base + CG_MAP[j]}"]
            store_words("%mod.cg.u", f"%mod.cg.m{reg}o", words, r, f"cg.m{reg}s")
        if map2d:
            r += [f"  %mod.cg.g4r = call {rr} @dx.op.textureLoad.f32(i32 66, %dx.types.Handle {handles[4]}, "
                  f"i32 0, i32 {tx}, i32 {ty}, i32 undef, i32 undef, i32 undef, i32 undef)"]
            r += [f"  %mod.cg.g4r.{c} = extractvalue {rr} %mod.cg.g4r, {c}" for c in range(4)]
            r += ["  %mod.cg.g4o0 = shl i32 %mod.cg.mc, 4",
                  f"  %mod.cg.g4o = add i32 %mod.cg.g4o0, {base + CG_MAP[0]}",
                  "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.cg.u, i32 %mod.cg.g4o, "
                  "i32 undef, " + ", ".join(f"float %mod.cg.g4r.{c}" for c in range(4)) + ", i8 15, i32 4)"]
        for j, reg in enumerate(lay["precip"]):
            r += [f"  %mod.cg.q{reg}r = call {rr} @dx.op.textureLoad.f32(i32 66, %dx.types.Handle {handles[reg]}, "
                  f"i32 0, i32 {tx}, i32 {ty}, i32 undef, i32 undef, i32 undef, i32 undef)",
                  f"  %mod.cg.q{reg}v = extractvalue {rr} %mod.cg.q{reg}r, 0",
                  f"  %mod.cg.q{reg}o0 = shl i32 %mod.cg.mc, 2",
                  f"  %mod.cg.q{reg}o = add i32 %mod.cg.q{reg}o0, {base + CG_PRECIP + 4 * CG_MAP_N * CG_MAP_N * j}",
                  "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.cg.u, "
                  f"i32 %mod.cg.q{reg}o, i32 undef, float %mod.cg.q{reg}v, float undef, float undef, float undef, "
                  "i8 1, i32 4)"]
        r += [
            "  br label %mod.cgb.noise0",
            "",
            "mod.cgb.noise0:",
            f"  %mod.cg.nxi = icmp ult i32 {tx}, {CG_NOISE_N}",
            f"  %mod.cg.nyi = icmp ult i32 {ty}, {CG_NOISE_N}",
            "  %mod.cg.ni = and i1 %mod.cg.nxi, %mod.cg.nyi",
            "  br i1 %mod.cg.ni, label %mod.cgb.noise, label %mod.cgb.end",
            "",
            "mod.cgb.noise:",
        ]
        words = []
        for k in range(CG_SLICES):
            r.append(f"  %mod.cg.n4r{k} = call {rr} @dx.op.textureLoad.f32(i32 66, "
                     f"%dx.types.Handle {handles[lay['noise']]}, "
                     f"i32 0, i32 {tx}, i32 {ty}, i32 {k}, i32 undef, i32 undef, i32 undef)")
            comps = []
            for c in range(4):
                r.append(f"  %mod.cg.n4r{k}.{c} = extractvalue {rr} %mod.cg.n4r{k}, {c}")
                comps.append(f"%mod.cg.n4r{k}.{c}")
            words.append(pack_unorm8(comps, f"cg.n4p{k}.", r))
        r += [f"  %mod.cg.nc0 = mul i32 {ty}, {CG_NOISE_N}",
              f"  %mod.cg.nc = add i32 %mod.cg.nc0, {tx}",
              f"  %mod.cg.no0 = mul i32 %mod.cg.nc, {4 * CG_SLICES}",
              f"  %mod.cg.no = add i32 %mod.cg.no0, {base + CG_NOISE}"]
        store_words("%mod.cg.u", "%mod.cg.no", words, r, "cg.ns")
        r.append("  br label %mod.cgb.end")
    else:
        r.append("  br label %mod.cgb.end")
    r += ["", "mod.cgb.end:", "  ret void"]
    ir.lines[rets[0]:rets[0] + 1] = r
    types = f"cloud types at {TYPES_REGION:#x}" if values else "no cloud types (zeroes their magic)"
    return finish(ir, cloud=True, debug_uav=True), (f"{anchor}; {types}; capture at {CLOUD_GEN_REGION:#x}: "
                                                    "constants, output"
                                        + (f"; {layout} family: noise t{lay['noise']}, coverage curve t{lay['lut']}"
                                           + (", weather maps, precipitation" if lay["maps"] else "")
                                           + (", 2D map t4" if map2d else "") if layout else
                                           " (unknown texture layout: no textures)"))


def append_user_dump(ir: Ir) -> str:
    """ch_volumetric_clouds_render: on capture (bits 0 and 4) thread (0, 0)
    dumps its User cbuffer at CLOUD_USER_REGION, and its sky light (SH elements 0 and 1) at
    CLOUD_SH_REGION. Only where the shader has a single return."""
    text = "\n".join(ir.lines)
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    tids = dict((int(c), n) for n, c in re.findall(
        r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([01])\)", text, re.M))
    if len(rets) != 1 or sorted(tids) != [0, 1]:
        return "no User dump"
    lines = capture_flag_lines("ud", 17)
    lines += [
        f"  %mod.ud.x0 = icmp eq i32 {tids[0]}, 0",
        f"  %mod.ud.y0 = icmp eq i32 {tids[1]}, 0",
        "  %mod.ud.xy0 = and i1 %mod.ud.x0, %mod.ud.y0",
        "  %mod.ud.go = and i1 %mod.ud.on, %mod.ud.xy0",
        "  br i1 %mod.ud.go, label %mod.udb.w, label %mod.udb.end",
        "",
        "mod.udb.w:",
        "  %mod.ud.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
        f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
        "  %mod.ud.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.ud.uh, "
        "%dx.types.ResourceProperties { i32 4107, i32 0 })",
    ]
    if not annotated(text, "cb", 0, "%mod.ud.user", lines):
        return "no User dump (no cb0)"
    store_words("%mod.ud.u", str(CLOUD_USER_REGION), ["%mod.ud.stamp"], lines, "ud.h")
    store_cbuffer("%mod.ud.u", "%mod.ud.user", CLOUD_USER_REGS, CLOUD_USER_REGION + 16, lines, "ud.reg")
    sh = re.search(rf"@dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle ({V}), %dx\.types\.ResourceProperties "
                   rf"\{{ i32 524, i32 {CLOUD_SH_STRIDE} \}}\)", text)
    if sh and sh[1] in {m[1] for m in re.finditer(rf"^\s+({V}) = call %dx\.types\.Handle "
                                                   r"@dx\.op\.createHandleFromBinding\(", text, re.M)}:
        lines.append(f"  %mod.ud.sh = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {sh[1]}, "
                     f"%dx.types.ResourceProperties {{ i32 524, i32 {CLOUD_SH_STRIDE} }})")
        rr = "%dx.types.ResRet.f32"
        for e in range(CLOUD_SH_ELEMENTS):
            for q in range(CLOUD_SH_STRIDE // 16):
                n = f"%mod.ud.sh{e}.{q}"
                lines.append(f"  {n} = call {rr} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.ud.sh, "
                             f"i32 {e}, i32 {16 * q}, i8 15, i32 4)")
                lines += [f"  {n}.{k} = extractvalue {rr} {n}, {k}" for k in range(4)]
                lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.ud.u, "
                             f"i32 {CLOUD_SH_REGION + CLOUD_SH_STRIDE * e + 16 * q}, i32 undef, "
                             + ", ".join(f"float {n}.{k}" for k in range(4)) + ", i8 15, i32 4)")
    lines += ["  br label %mod.udb.end", "", "mod.udb.end:", "  ret void"]
    ir.lines[rets[0]:rets[0] + 1] = lines
    return "User dump" + (", sky light SH" if sh else "")


FRUSTUM_SIGMA_SCALE = 0.1  # the frustum pass's extinction (1/m) per unit of its cloud term, as the view march's: 0.1 c


def frustum_taps(ir: Ir) -> list[dict]:
    """ch_volumetric_clouds_frustrum_pass1's density taps, in order: per tap the product of its boundary ramp and
    its cloud term c = |2g - 1|^2 ("prod", "c"), the taps' spacing in metres ("step", the ramp's own: len / 3 of
    the slice) and the tap's altitude ("height", before the weather volume's max(0, h) / 16000)."""
    edges = find_cloud_edges(ir)
    heights = []
    for n, (kind, a, b) in ir.binops.items():
        if kind != "fmul" or VOLUME_HEIGHT_SCALE not in (a, b):
            continue
        m = a if b == VOLUME_HEIGHT_SCALE else b
        mm = re.match(rf"\s+{re.escape(m)} = call float @dx\.op\.binary\.f32\(i32 35, float (\S+), float (\S+)\)",
                      ir.lines[ir.defs[m]] if m in ir.defs else "")
        if mm and "0.000000e+00" in (mm[1], mm[2]):
            h = mm[2] if mm[1] == "0.000000e+00" else mm[1]
            if h.startswith("%"):
                heights.append((ir.defs[n], h))
    taps = []
    for x, ramp in edges["ramps"]:
        users = [n for n, (kind, a, b) in ir.binops.items() if kind == "fmul" and ramp in (a, b)]
        need(len(users) == 1, f"{ramp}: {len(users)} products with the ramp")
        prod = users[0]
        _, a, b = ir.binops[prod]
        c = b if a == ramp else a
        need(c in ir.binops and ir.binops[c][0] == "fmul" and ir.binops[c][1] == ir.binops[c][2],
             f"{prod}: the cloud term {c} isn't a square")
        _, step = view_march_step(ir, x)
        before = [(i, h) for i, h in heights if i < ir.defs[prod]]
        need(before, f"{prod}: no weather-volume altitude before it")
        taps.append({"prod": prod, "c": c, "step": step, "height": max(before)[1]})
    return taps


def patch_cloud_frustum(text: str) -> tuple[str, str]:
    """ch_volumetric_clouds_frustrum_pass1: the cloud frustum volume with the clouds' density (C16's slot, C17-C19,
    apply_cloud_optical's), exactly stock while that's off (%mod.cooff: C16 <= 0 or Mod Clouds off), and the
    view march's untiled erosion noise (apply_cloud_untile), exactly stock while C0 <= 0.

    MSFS fades what it draws after the clouds by this volume: city lights and the other light points, glows, glass,
    particles (notes/fog-and-transparents.md). With the stock extinction they shone through the mod's denser
    clouds (#28). Per slice the pass takes 3 density taps; at each, its cloud term c (the extinction 0.1 c times
    the boundary ramp, rain added unchanged) becomes 10 sigma'(0.1 c, h), sigma' the view march's mapping with
    the tap's altitude h, without its cap per step (OPTICAL_STEP_TAU: the view march's against its jittered surface,
    which would let a dense far slice through e^-6 where stock lets through nothing).

    The untiling (2 Dec): MSFS's erosion noise carves the weather volume's clouds by up to 0.19 of its shape (about
    1.5 km), so it decides where scattered cumulus are; the view march samples it up to 2.6 km away from MSFS's
    coordinates (UNTILE_WAVES), and with the stock coordinates here the volume held other clouds than the ones on
    screen: city lights shone through some clouds and were hidden in clear air, changing with the view (captures
    1266-1268). Both passes take the position from the camera (Global[2] here, Global[132] there, both 0), so the
    same offsets land on the same places. Not in it, the view march's alone: the cloud types (C23, their
    smoother stratiform sheets), its 1 km octave and surface detail (C28-C31), crisper edges (C8), solid edges
    (C45), the density's edges near the camera and its structure (C34)."""
    ir = Ir(text)
    untile = apply_cloud_untile(ir)
    ir.reindex()
    taps = frustum_taps(ir)
    need(len(taps) == 3, f"{len(taps)} density taps (3 expected)")
    steps = {t["step"] for t in taps}
    need(len(steps) == 1, f"the taps' spacings differ: {sorted(steps)}")
    # the slice's optical depth: exp2(-0.1 spacing log2(e) sum), spacing = k (2n + 1): its literal from k
    step = steps.pop()
    kind, a, b = ir.binops.get(step, ("", "", ""))
    need(kind == "fmul" and (a.startswith("%")) != (b.startswith("%")), f"{step}: the spacing isn't n times a literal")
    n, k = (a, b) if a.startswith("%") else (b, a)
    scale = [float(literal_value(o)) for kind2, a2, b2 in ir.binops.values() if kind2 == "fmul" and n in (a2, b2)
             for o in (a2, b2) if o != n and not o.startswith("%") and o != k]
    want = -FRUSTUM_SIGMA_SCALE * float(literal_value(k)) * LOG2E_F
    need(any(abs(s / want - 1) < 1e-5 for s in scale), f"no extinction scale {want:.6g} beside the spacing ({scale})")
    for i, tap in reversed(list(enumerate(taps))):
        em = Emitter(f"fr{i}.")
        s = em.mul(tap["c"], FRUSTUM_SIGMA_SCALE)
        p = em.exp2(em.mul(em.unary(23, em.mul(s, 1.0 / OPTICAL_REF)), "%mod.cog"))
        w = em.mul(p, "%mod.cok")
        iw = em.sat(em.mul(em.add(em.sub(tap["height"], "%mod.coh"), OPTICAL_ICE_BLEND_M), 1.0 / OPTICAL_ICE_BLEND_M))
        m = em.mad(em.sub(em.mul(s, "%mod.coki"), w), iw, w)
        cn = em.select("%mod.cooff", tap["c"], em.mul(m, 1.0 / FRUSTUM_SIGMA_SCALE))
        at = ir.defs[tap["prod"]]
        lhs, rhs = ir.lines[at].split(" = ", 1)
        new = re.sub(rf"{re.escape(tap['c'])}(?![\w.])", cn, rhs, count=1)
        need(new != rhs, f"{tap['prod']}: couldn't substitute the cloud term")
        ir.lines[at:at + 1] = em.lines + [f"{lhs} = {new}"]
        ir.reindex()
    return finish(ir, cloud=True), f"cloud frustum: optical thickness at {len(taps)} density taps; {untile}"


# ---- The clouds' fill-in (2 Dec). ch_volumetric_clouds_render marches one pixel of each 4 x 4 block a frame (the
# interleaved variant); ph_volumetric_clouds_reproject (one draw per slab, near and far of 3 km) writes that pixel's
# raw sample and fills the other 15 with last frame's image moved with the camera, clamped to the 4 nearest fresh
# samples. But in the far slab, beyond ~1-10 km while the view moves under ~10-100 px a frame, MSFS releases the
# clamp: it blends back to the raw history, so a far pixel changes only on the frame it is its block's fresh sample.
# A cloud that comes into view there (from behind a nearer one, or as the aircraft leaves a cloud) builds up one
# pixel per block a frame: a lattice every 4 render pixels (6 screen pixels at 1712 x 960 to 2560 x 1440) for 16
# frames and more, held longer by frame generation (captures 1270-1272; the developers' view below showed the
# lattice only where released). With CLOUD_FILL_BIT the release is held off, far clouds clamped like near ones (the
# user, 2 Dec: the lattice gone). The same bit clamps premultiplied: MSFS clamps colour and opacity apart (each
# tap's colour / alpha and its alpha, the history's likewise, then alpha times colour), and where thin bright edges
# meet dense darker parts that lands on (brightest colour, highest alpha), brighter than any sample; premultiplied,
# the history stays within the samples' own range (no visible change on its own).
# The release held off everywhere (2-8 Dec) made far clouds flicker (the user, 8 Dec: "with it on the clouds' pixels
# flicker and change constantly; off, they stay exactly the same as they move by"): 4 fresh taps a block can't hold
# detail smaller than a block, so each frame's taps (at a new offset) clamp it differently; what the release keeps is
# that detail. Colour alone can't tell such detail from stale history (both lie outside the box). What tells them
# apart is the history's age against the cloud's: since 8 Dec the bit keeps MSFS's release and holds it off only
# where the history is younger than a change, by two signals:
# - the change: at each of the 4 taps, its fresh sample against the history's 4 texels around that tap's own
#   reprojected place (the pixel's motion, the tap's offset; a gather of alpha and of green, FILL_GATHER), counted
#   only where all 4 are untouched copies (mark bit 0 clear) or empty (since 13 Dec, below) and on the history. An untouched copy is the sample it
#   came from, detail or not, so a fresh sample of an unchanged cloud lies within the range of the texels around its
#   place, wherever between them motion puts it; where a cloud has come into view, gone, or changed, it lies outside.
#   D, the mean over the taps counted (0 if none) of max(how far the alpha lies outside the texels' range, the same
#   for green relative to the brightest green of the 4 taps' fresh samples and texels), scales the release by
#   1 - sat((D - FILL_CHANGE[0]) / FILL_CHANGE[1]);
# - the age: where that hold reaches FILL_STALE_SET the pixel is marked young (bit 1), which holds the release off
#   until the pixel's own fresh sample clears it (16 frames at most).
# The marks are the two lowest bits of output 0's fp16 alpha (read back exactly by MSFS's own point read of the
# history at the reprojected pixel; the value moved by at most 4 fp16 steps, kept within 0..1): bit 0 "not an
# untouched copy", clear only for the fresh sample and for MSFS's raw history fully released (weight 1) from a pixel
# whose bit 0 is clear; bit 1 young. The other ways (the upsample, the fallback, the raw history's) set bit 0 alone.
# Why bit 0 (8 Dec evening, captures 1340-1345): the first version compared the taps with any history, and its own
# clamp changes a held pixel by the sub-block detail, so that pixel looked changed when it next was a tap and held
# its neighbours: the hold kept itself going (at rest the deck's shaded, detailed parts still changed frame to frame).
# Why the range (8 Dec night, the user: "the bright speckles in the mid-distance clouds still oscillating"; captures
# 1366-1367 in the view: far clouds blue, green 4 x 4 cells on the mid-distance clouds' edges and small bright bits):
# the first version compared each fresh sample with the history read bilinear at its place, and in motion that place
# falls between texels, so detail of a pixel or two (an edge, a bright bit) read blurred and looked changed: those
# cells were held, clamped to the 4 sparse taps, and their detail blinked as the taps' offset turned.
# Why an empty texel counts too (13 Dec, recordings 1433, 1435, 1438: the lattice back in the far band just after
# leaving a cloud, fading over ~2 s): the slabs are separate images with separate histories (the march splits its
# samples at 3 km, each slab with its own transmittance from 1: ch_volumetric_clouds_render's U0/U1 far, U2/U3
# near), and the march stops once the total transmittance falls below 0.01. Inside a cloud, or behind a near cloud
# gone opaque, the far slab gets no samples: its history there turns empty (alpha 0), by MSFS's clamp, so not an
# untouched copy. Out of the cloud the far taps show clouds again, no texel counted, no hold, and the release kept
# the empty history until each pixel's own fresh sample. An empty texel holds no detail for the motion to blur or
# the clamp to change (what the copy mark guards against), so a texel counts where it is an untouched copy or empty
# (its alpha below FILL_EMPTY_ALPHA): a cloud where the history had none is a change.
# The 4 x 2 gathers only run where MSFS releases at all (its weight above 0: far, slow).
# The developers' view tints the colour it writes, which is next frame's history: under the view D is the alpha's.
FILL_CHANGE = (0.08, 0.12)
FILL_STALE_SET = 0.5
FILL_MARK_COPY, FILL_MARK_YOUNG = 1, 2  # the alpha's bits: not an untouched copy; young
FILL_EMPTY_ALPHA = 2.0 ** -10  # a history texel this transparent counts as empty (fp16 0x1400; the marks below it)
# The horizon's line (the user, 8 Dec, "for a long time"; MSFS's own, there with C46 at 0; capture 1344's view: one
# red row): MSFS rejects the history where its scene depths (a gather where the history lands) are nearer than the
# pixel's, with no tolerance where the pixel sees sky (depth 0). The sky row just above the horizon has ground in that
# gather, so its history is rejected every frame and the row filled from the sparse taps: a line through moving
# clouds. With CLOUD_FILL_BIT that rejection is skipped where all those scene depths lie beyond the farthest of the 4
# fresh taps' clouds (the scene changed only behind the clouds; hold_sky_reject).
CLOUD_FILL_BIT = 1 << 8  # graphics DebugCapture: the far release held where the history is young, the clamp premultiplied, the horizon's rejection skipped (the add-on's C46)
# Developers: which of MSFS's 5 ways filled each pixel, at the colour's last phi: the fresh sample (0); the 4 taps'
# depth-aware upsample where the history is rejected (1: off screen, behind the camera, its depth unlike the
# scene's); the history clamped to the taps' box (2), in the far slab released toward the raw history (3: half or
# more, after CLOUD_FILL_BIT's hold); a fallback where neither holds (4: the sky's colour, a discard); where the
# upsample has no tap at the scene's depth, the raw history (5; near: the upsample of the farthest taps).
CLOUD_FILL_VIEW_BIT = 1 << 15   # graphics DebugCapture: each pixel tinted by the way it was filled (C46 & 4)
FILL_VIEW_TINTS = {0: (1.0, 1.0, 1.0), 1: (1.0, 0.3, 0.3), 2: (0.3, 1.0, 0.3), 3: (0.3, 0.3, 1.0),
                   4: (1.0, 0.3, 1.0), 5: (1.0, 1.0, 0.3)}  # white, red, green, blue, magenta, yellow
NAN_F32 = "0x7FFFFFFFE0000000"  # MSFS's mark for a tap left out of the box (FMin and FMax pass over NaN)


def dx_binary(ir: Ir, n: str):
    """(op, a, b) of n = call float @dx.op.binary.f32(i32 op, float a, float b), else None."""
    if n not in ir.defs:
        return None
    m = re.match(r"\s+\S+ = call float @dx\.op\.binary\.f32\(i32 (\d+), float (\S+), float (\S+)\)",
                 ir.lines[ir.defs[n]])
    return (int(m[1]), m[2], m[3]) if m else None


def phi_incoming(ir: Ir, n: str) -> list:
    """[(value, block)] of n = phi float ..., else []."""
    if n not in ir.defs:
        return []
    m = re.match(r"\s+\S+ = phi float (.*)$", ir.lines[ir.defs[n]])
    return re.findall(r"\[ (\S+), (%[\w.]+) \]", m[1]) if m else []


def binary_leaves(ir: Ir, n: str, op: int) -> list:
    """The leaves of a tree of dx.op.binary op (35 FMax, 36 FMin) rooted at n."""
    b = dx_binary(ir, n)
    return binary_leaves(ir, b[1], op) + binary_leaves(ir, b[2], op) if b and b[0] == op else [n]


def clamp_parts(ir: Ir, n: str) -> list:
    """n = FMin(FMax(h, lo), hi): [(h, lo, hi)] (either operand order)."""
    b = dx_binary(ir, n)
    out = []
    if b and b[0] == 36:
        for inner, hi in ((b[1], b[2]), (b[2], b[1])):
            c = dx_binary(ir, inner)
            if c and c[0] == 35:
                out += [(h, lo, hi) for h, lo in ((c[1], c[2]), (c[2], c[1]))]
    return out


def unpremultiplied(ir: Ir, n: str):
    """n = phi [x / a], [x] (and [NaN] for a tap left out): (x, whether a NaN comes in), else None."""
    vals = [v for v, _ in phi_incoming(ir, n)]
    divs = [v for v in vals if v in ir.binops and ir.binops[v][0] == "fdiv"]
    if len(divs) != 1:
        return None
    x = ir.binops[divs[0]][1]
    rest = [v for v in vals if v != divs[0]]
    if not rest or any(v not in (x, NAN_F32) for v in rest):
        return None
    return x, NAN_F32 in rest


def find_reproject_clamps(ir: Ir) -> list:
    """ph_volumetric_clouds_reproject's history clamp, per colour channel in IR order: {"out": alpha times the
    clamped colour, "clamped", "alpha" (the clamped alpha), "history" (the history's premultiplied colour),
    "taps" (the box's unpremultiplied phis, NaN when left out), "values" (their premultiplied colours)}."""
    found = []
    for name, (kind, a, b) in ir.binops.items():
        if kind != "fmul":
            continue
        for c, alpha in ((a, b), (b, a)):
            for h, lo, hi in clamp_parts(ir, c):
                u = unpremultiplied(ir, h)
                if not u or u[1]:
                    continue
                taps = binary_leaves(ir, lo, 36)
                if sorted(taps) != sorted(binary_leaves(ir, hi, 35)):
                    continue
                tu = [unpremultiplied(ir, t) for t in taps]
                if not all(t and t[1] for t in tu):
                    continue
                found.append({"out": name, "clamped": c, "alpha": alpha, "history": u[0], "taps": taps,
                              "values": [t[0] for t in tu]})
    found.sort(key=lambda f: ir.defs[f["out"]])
    need(len(found) == 3, f"{len(found)} clamped history colours (3 expected)")
    need(len({f["alpha"] for f in found}) == 1, "the colours' alphas differ")
    need(clamp_parts(ir, found[0]["alpha"]), "the alpha isn't clamped")
    need(len({len(f["taps"]) for f in found}) == 1 and len(found[0]["taps"]) == 4, "not 4 taps per channel")
    return found


def depends_on(ir: Ir, value: str, target: str, depth: int = 10) -> bool:
    """Whether value is computed from target (binops, FMad, unaries, FMin/FMax, phis; up to depth steps)."""
    if value == target:
        return True
    if depth == 0 or value not in ir.defs:
        return False
    if value in ir.binops:
        ops = ir.binops[value][1:]
    elif value in ir.fmad:
        ops = ir.fmad[value]
    elif value in ir.unary:
        ops = [ir.unary[value][1]]
    elif b := dx_binary(ir, value):
        ops = b[1:]
    else:
        ops = [v for v, _ in phi_incoming(ir, value)]
    return any(o.startswith("%") and depends_on(ir, o, target, depth - 1) for o in ops)


def release_weight(ir: Ir, v: str):
    """w if v = fadd(fmul(w, fsub(raw, x)), x) (the far slab's release toward the raw history), else None."""
    if v not in ir.binops or ir.binops[v][0] != "fadd":
        return None
    a, b = ir.binops[v][1:]
    for m, x in ((a, b), (b, a)):
        if m in ir.binops and ir.binops[m][0] == "fmul":
            c, d = ir.binops[m][1:]
            for w, s in ((c, d), (d, c)):
                if s in ir.binops and ir.binops[s][0] == "fsub" and ir.binops[s][2] == x:
                    return w
    return None


def fill_ways(ir: Ir, clamps: list):
    """The colour's last phis (r, g, b, a: the values output 0 stores), the lines storing r, g, b, and per incoming
    block its way (above CLOUD_FILL_VIEW_BIT; 2 for the clamp's, which the caller makes 2 or 3)."""
    stores = {}
    for i, line in enumerate(ir.lines):
        if m := re.search(r"storeOutput\.f32\(i32 5, i32 0, i32 0, i8 (\d), float (%[\w.]+)\)", line):
            stores.setdefault(int(m[1]), []).append((i, m[2]))
    need(sorted(stores) == [0, 1, 2, 3] and all(len(s) == 1 for s in stores.values()),
         "output 0 isn't stored once per component")
    phis = [stores[k][0][1] for k in range(4)]
    if phis[3].startswith("%mod.ry."):  # (mark_history's alpha: select on, coded, MSFS's)
        m = re.match(rf"\s+{V} = select i1 {V}, float {V}, float ({V})$", ir.lines[ir.defs[phis[3]]])
        need(m, f"{phis[3]}: not mark_history's select")
        phis[3] = m[1]
    incoming = [phi_incoming(ir, q) for q in phis]
    need(all(len(x) == 5 for x in incoming), "the colour's last phis don't have 5 ways")
    blocks = [b for _, b in incoming[0]]
    need(all([b for _, b in x] == blocks for x in incoming), "the colour's last phis differ in their blocks")
    ways, upsample = {}, False
    for value, b in incoming[0]:
        if depends_on(ir, value, clamps[0]["out"]):
            ways[b] = 2
        elif value in ir.resret:  # (a sample's component)
            ways[b] = 0
        elif value == clamps[0]["history"]:
            ways[b] = 5
        elif phi_incoming(ir, value):
            ways[b], upsample = (5, True) if upsample else (1, True)
        else:
            ways[b] = 4
    counts = [list(ways.values()).count(k) for k in range(6)]
    need(counts[:5] == [1, 1, 1, 0, 1] and counts[5] == 1, f"the 5 ways aren't told apart: {ways}")
    clamp_block = next(b for b, k in ways.items() if k == 2)
    values = [dict((b, v) for v, b in x)[clamp_block] for x in incoming[:3]]
    need(all(depends_on(ir, v, c["out"]) for v, c in zip(values, clamps)), "the clamp's way isn't each channel's")
    return phis, [stores[k][0][0] for k in range(3)], ways, clamp_block, values


SAMPLE_LEVEL = re.compile(rf"^\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, "
                          rf"%dx\.types\.Handle ({V}), %dx\.types\.Handle ({V}), float (\S+), float (\S+), float (\S+), "
                          r"float undef, i32 (\S+), i32 (\S+), i32 (\S+), float (\S+)\)")
TEXTURE_LOAD = re.compile(rf"^\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.textureLoad\.f32\(i32 66, "
                          rf"%dx\.types\.Handle ({V}), i32 0, i32 ({V}), i32 ({V}), i32 (\S+), ")


def resret_of(ir: Ir, load: str, comp: int):
    """The extractvalue of component comp of a ResRet, if the IR has one."""
    return next((v for v, (src, c) in ir.resret.items() if src == load and c == comp), None)


def find_reproject_taps(ir: Ir, clamps: list) -> dict:
    """The 4 fresh taps, from the clamp's premultiplied tap colours: per tap its sample's (r, g, b, a) values (the
    alpha None where the IR never extracts it) and its offset (i, j) in low-res texels; the pixel's low-res position
    (x, y; before the floor) and that floor (fx, fy), and the full-res pixels per low-res texel."""
    taps = []
    for t in range(4):
        loads = {ir.resret[c["values"][t]] for c in clamps if c["values"][t] in ir.resret}
        need(len(loads) == 3 and sorted(k for _, k in loads) == [0, 1, 2], f"tap {t}'s colour isn't one sample's")
        sample = next(iter(loads))[0]
        need(len({s for s, _ in loads}) == 1, f"tap {t}'s channels come from different samples")
        m = SAMPLE_LEVEL.match(ir.lines[ir.defs[sample]])
        need(m and m[6] == "undef" and m[9] == "undef", f"tap {t} isn't a 2D sample with an offset")
        taps.append({"values": [c["values"][t] for c in clamps] + [resret_of(ir, sample, 3)],
                     "sample": sample, "offset": (int(m[7]), int(m[8])), "uv": (m[4], m[5])})
    need(sorted(t["offset"] for t in taps) == [(0, 0), (0, 1), (1, 0), (1, 1)], "the taps' offsets")
    need(len({t["uv"] for t in taps}) == 1, "the taps don't share one position")
    pos, floors = [], []
    for u in taps[0]["uv"]:  # u = texel * (floor(x) + 0.5)
        b = ir.binops.get(u)
        need(b and b[0] == "fmul", f"{u}: the taps' position isn't a product")
        half = next((o for o in b[1:] if o in ir.binops and ir.binops[o][0] == "fadd"
                     and ir.binops[o][2] == "5.000000e-01"), None)
        need(half, f"{u}: no floor + 0.5")
        fl = ir.binops[half][1]
        need(fl in ir.unary and ir.unary[fl][0] == "27", f"{fl}: not a floor (Round_ni)")
        x = ir.unary[fl][1]
        bx = ir.binops.get(x)
        need(bx and bx[0] == "fmul" and "2.500000e-01" in bx[1:], f"{x}: the low-res position isn't 0.25 x pixels")
        pos.append(x)
        floors.append(fl)
    return {"taps": taps, "pos": pos, "floor": floors, "scale": 4.0}


def find_history_reads(ir: Ir) -> dict:
    """MSFS's history reads: its point read (textureLoad of the 4 x f32 history at the reprojected pixel, (x, y) =
    the history's uv times its size) with its slice operand, the alpha that read gives, the uv and the size, and a
    sampleLevel of the same history for its sampler and its third coordinate (a Texture2DArray's slice)."""
    found = []
    for i, line in enumerate(ir.lines):
        if (m := TEXTURE_LOAD.match(line)) and re.search(r"ResourceProperties \{ i32 [27], i32 1033 \}",
                                                         ir.lines[ir.defs[m[2]]]):
            found.append(m)
    need(len(found) == 1, f"{len(found)} point reads of a 4 x f32 history")
    m = found[0]
    uv, size = [], []
    for c in (m[3], m[4]):
        cm = re.match(rf"\s+{V} = fptoui float ({V}) to i32", ir.lines[ir.defs[c]])
        need(cm, f"{c}: not fptoui")
        b = ir.binops.get(cm[1])
        need(b and b[0] == "fmul", f"{cm[1]}: not uv x size")
        s = [o for o in b[1:] if o in ir.extracts]
        need(len(s) == 1, f"{cm[1]}: no size from a cbuffer")
        size.append(s[0])
        uv.append(b[2] if b[1] == s[0] else b[1])
    samples = [sm for line in ir.lines if (sm := SAMPLE_LEVEL.match(line)) and sm[2] == m[2]]
    need(samples, "no sample of the history")
    return {"load": m[1], "handle": m[2], "slice": m[5], "alpha": resret_of(ir, m[1], 3), "uv": uv, "size": size,
            "sampler": samples[0][3], "third": samples[0][6]}


FILL_GATHER = (3, 1)  # the history's channels gathered at each tap: alpha (with the marks), green (the colour's)


def fill_change_lines(em: Emitter, ir: Ir, taps: dict, hist: dict, view: str | None = None) -> str:
    """The change D at the 4 fresh taps (notes above FILL_CHANGE): each tap's fresh sample against the range of the
    history's 4 texels around where that tap lands in it (a gather; the pixel's own motion carried to the tap), how
    far outside that range it lies; counted where that place is on the history and each of the 4 texels is an
    untouched copy (its alpha's FILL_MARK_COPY bit clear) or empty (its alpha below FILL_EMPTY_ALPHA); the colour's (green's) excess relative to the brightest green of the
    4 taps' fresh samples and history texels. Returns sat((D - FILL_CHANGE[0]) / FILL_CHANGE[1]), D the mean over the
    taps counted, 0 if none. view: the developers' view's flag (i1), under which D is the alpha's alone (the view's
    tint is in the history's colour)."""
    rr = "%dx.types.ResRet.f32"
    texel = [em.div(1.0, s) for s in hist["size"]]
    frac = [em.sub(p, f) for p, f in zip(taps["pos"], taps["floor"])]  # (the pixel's place in its low-res texel)

    def spread(g):  # (the 4 texels' lowest and highest)
        return em.min(em.min(g[0], g[1]), em.min(g[2], g[3])), em.max(em.max(g[0], g[1]), em.max(g[2], g[3]))

    def outside(x, lo, hi):  # (how far x lies outside [lo, hi])
        return em.max(em.max(em.sub(x, hi), em.sub(lo, x)), 0.0)

    per = []
    for n, t in enumerate(taps["taps"]):
        uv = []
        for axis in range(2):
            # the tap's full-res pixel minus the pixel's: scale (i - frac); in the history, times its texel
            d = em.mul(em.sub(float(t["offset"][axis]), frac[axis]), taps["scale"])
            uv.append(em.mad(d, texel[axis], hist["uv"][axis]))
        gathered = {}
        for ch in FILL_GATHER:  # (a Texture2DArray's slice the third coordinate, as MSFS's own sample of it)
            g = em.new(f"call {rr} @dx.op.textureGather.f32(i32 73, %dx.types.Handle {hist['handle']}, "
                       f"%dx.types.Handle {hist['sampler']}, float {uv[0]}, float {uv[1]}, float {hist['third']}, "
                       f"float undef, i32 0, i32 0, i32 {ch})")
            gathered[ch] = [em.new(f"extractvalue {rr} {g}, {k}") for k in range(4)]
        on_hist = None
        for u in uv:
            inside = em.new(f"and i1 {em.cmp('oge', u, 0.0)}, {em.cmp('olt', u, 1.0)}")
            on_hist = inside if on_hist is None else em.new(f"and i1 {on_hist}, {inside}")
        bits = [em.new(f"call i32 @dx.op.legacyF32ToF16(i32 130, float {a})") for a in gathered[3]]
        # (each texel an untouched copy, or empty: its fp16 below FILL_EMPTY_ALPHA's with the marks masked off; a
        # negative or NaN alpha isn't)
        empty_bits = struct.unpack("<H", struct.pack("<e", FILL_EMPTY_ALPHA))[0]
        copy = None
        for b in bits:
            untouched = em.new(f"icmp eq i32 {em.new(f'and i32 {b}, {FILL_MARK_COPY}')}, 0")
            empty = em.new(f"icmp ult i32 {em.new(f'and i32 {b}, 65532')}, {empty_bits}")
            ok = em.new(f"or i1 {untouched}, {empty}")
            copy = ok if copy is None else em.new(f"and i1 {copy}, {ok}")
        counted = em.select(em.new(f"and i1 {on_hist}, {copy}"), 1.0, 0.0)
        alpha = t["values"][3] or em.new(f"extractvalue {rr} {t['sample']}, 3")
        green = next(v for v in t["values"][:3] if ir.resret[v][1] == 1)  # (the clamps come in the IR's order)
        per.append(((green, alpha), spread(gathered[3]), spread(gathered[1]), counted))
    bright = None
    for f, _, (glo, ghi), _ in per:
        b = em.max(f[0], ghi)
        bright = b if bright is None else em.max(bright, b)
    bright = em.max(bright, 1e-6)
    total, count = None, None
    for f, (alo, ahi), (glo, ghi), counted in per:
        da = outside(f[1], alo, ahi)
        dt = em.max(da, em.min(em.div(outside(f[0], glo, ghi), bright), 1.0))
        if view:
            dt = em.select(view, da, dt)
        dt = em.mul(dt, counted)
        total = dt if total is None else em.add(total, dt)
        count = counted if count is None else em.add(count, counted)
    d = em.div(total, em.max(count, 1.0))
    return em.sat(em.mul(em.sub(d, FILL_CHANGE[0]), 1.0 / FILL_CHANGE[1]))


def find_sky_reject(ir: Ir) -> dict | None:
    """MSFS's rejection of the history by the scene's depth: the 4 depths of a gather where the history lands, each
    minus the pixel's (p) above a tolerance that is 0 where the pixel's scene depth d is 0 (sky), or'd together and
    widened to i32. Returns {"any": that or, "zext": its line, "gather": the 4 depths, "d": d, "cz", "cw": the linear
    depth's cw / (d - cz), "cloud": the 4 fresh taps' farthest cloud depth (FMin'd with that linear depth)}; None if
    the shader has no such test."""
    sels = []
    for line in ir.lines:
        m = re.match(rf"\s+({V}) = select i1 ({V}), float 0\.000000e\+00, float ({V})$", line)
        if m and m[2] in ir.defs:
            c = re.match(rf"\s+{V} = fcmp fast oeq float ({V}), 0\.000000e\+00$", ir.lines[ir.defs[m[2]]])
            if c:
                sels.append((m[1], c[1]))
    if not sels:
        return None
    need(len(sels) == 1, f"{len(sels)} sky tolerances")
    tol, d = sels[0]
    tests = [m for i in ir.users(tol)
             if (m := re.match(rf"\s+({V}) = fcmp fast ogt float ({V}), {re.escape(tol)}$", ir.lines[i]))]
    need(len(tests) == 4, f"{len(tests)} depth tests against the sky tolerance")
    gather = []
    for m in tests:
        b = ir.binops.get(m[2])
        need(b and b[0] == "fsub" and b[1] in ir.resret, f"{m[2]}: not a gathered depth minus the pixel's")
        gather.append(b[1])
    need(len({ir.resret[g][0] for g in gather}) == 1 and sorted(ir.resret[g][1] for g in gather) == [0, 1, 2, 3],
         "the depth tests aren't one gather's 4 values")
    frontier, changed = {m[1] for m in tests}, True
    while changed:
        changed = False
        for line in ir.lines:
            m = re.match(rf"\s+({V}) = or i1 ({V}), ({V})$", line)
            if m and m[2] in frontier and m[3] in frontier and m[1] not in frontier:
                frontier -= {m[2], m[3]}
                frontier.add(m[1])
                changed = True
    need(len(frontier) == 1, f"the depth tests aren't or'd into one: {frontier}")
    any_ = frontier.pop()
    users = ir.users(any_)
    need(len(users) == 1 and re.match(rf"\s+{V} = zext i1 {re.escape(any_)} to i32$", ir.lines[users[0]]),
         f"{any_}: not widened once")
    subs = [n for n, b in ir.binops.items() if b[0] == "fsub" and b[1] == d]
    divs = [(n, b) for n, b in ir.binops.items() if b[0] == "fdiv" and b[2] in subs]
    need(len(divs) == 1, f"{len(divs)} linear depths of {d}")
    lin, (_, cw, sub) = divs[0]
    cz = ir.binops[sub][2]
    clouds = []
    for n in ir.defs:
        b = dx_binary(ir, n)
        if b and b[0] == 36 and lin in b[1:]:
            k = b[2] if b[1] == lin else b[1]
            leaves = binary_leaves(ir, k, 35)
            if len(leaves) == 4 and all(x in ir.resret for x in leaves) and \
                    len({ir.resret[x][0] for x in leaves}) == 1:
                clouds.append(k)
    need(len(set(clouds)) == 1, f"the taps' farthest cloud depth: {clouds}")
    return {"any": any_, "zext": users[0], "gather": gather, "d": d, "cz": cz, "cw": cw, "cloud": clouds[0]}


def hold_sky_reject(ir: Ir) -> str:
    """With CLOUD_FILL_BIT, MSFS's rejection by the scene's depth (find_sky_reject) skipped where the history's scene
    depths all lie beyond the 4 fresh taps' farthest cloud (notes above CLOUD_FILL_BIT: the horizon's line); exactly
    stock without the bit. Returns its summary ('' if the shader has no such test)."""
    s = find_sky_reject(ir)
    if not s:
        return ""
    at = ir.defs[s["any"]]
    for v in (s["cz"], s["cw"], s["cloud"], *s["gather"]):
        need(not v.startswith("%") or ir.defs[v] < at, f"{v} comes after the rejection")
    em = Emitter("sk.")
    flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    on = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {CLOUD_FILL_BIT}')}, 0")
    g = s["gather"]
    near = em.max(em.max(g[0], g[1]), em.max(g[2], g[3]))  # (the nearest: depth falls with distance)
    lin = em.div(s["cw"], em.max(em.sub(near, s["cz"]), 1e-30))
    behind = em.new(f"and i1 {on}, {em.cmp('ogt', lin, s['cloud'])}")
    kept = em.new(f"and i1 {s['any']}, {em.new(f'xor i1 {behind}, true')}")
    z = s["zext"]
    ir.lines[z] = ir.lines[z].replace(f"zext i1 {s['any']} to", f"zext i1 {kept} to")
    ir.lines[at + 1:at + 1] = em.lines
    ir.reindex()
    return "the history kept where its scene changed only behind the clouds (the horizon's line)"


def patch_cloud_reproject(text: str, view: bool = False) -> tuple[str, str]:
    """ph_volumetric_clouds_reproject: with graphics DebugCapture CLOUD_FILL_BIT, the far slab's release to the raw
    history held where the history is younger than a change (its weight times 1 - the hold: the change at the 4 taps,
    or the young mark in the history's alpha; mark_history writes the marks), and the history's colour clamped
    premultiplied, to the premultiplied colours of the box's taps (those MSFS leaves in: its NaN marks kept), the
    alpha clamped as MSFS does; and MSFS's rejection by the scene's depth skipped where the scene changed only behind
    the clouds (hold_sky_reject); exactly stock without the bit. The fresh pixel's raw sample and the reprojection are
    MSFS's (notes above FILL_CHANGE and CLOUD_FILL_BIT). Developers' builds (view, the manifest's
    developer_args): with CLOUD_FILL_VIEW_BIT each pixel's colour tinted by the way MSFS filled it (FILL_VIEW_TINTS)."""
    ir = Ir(text)
    sky = hold_sky_reject(ir)
    clamps = find_reproject_clamps(ir)
    em = Emitter("rp.")
    flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    on = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {CLOUD_FILL_BIT}')}, 0")
    picks = []
    for k, c in enumerate(clamps):
        p = []
        for phi, x in zip(c["taps"], c["values"]):
            # (a NaN mark stays one: the tap stays out of the box; not fast, so that the test survives)
            out = em.new(f"fcmp uno float {phi}, 0.000000e+00")
            p.append(em.select(out, phi, x))
        lo, hi = p[0], p[0]
        for q in p[1:]:
            lo, hi = em.min(lo, q), em.max(hi, q)
        picks.append(em.min(em.max(c["history"], lo), hi))
    at = max(ir.defs[c["out"]] for c in clamps)
    for c in clamps:
        need(all(u > at for u in ir.users(c["out"])), f"{c['out']} is used before the clamp's last channel")
    for k, c in enumerate(clamps):
        j = ir.defs[c["out"]]
        ir.lines[j] = ir.lines[j].replace(f"  {c['out']} = ", f"  %mod.rp.stock{k} = ", 1)
    ir.lines[at + 1:at + 1] = em.lines + [
        f"  {c['out']} = select i1 {on}, float {picks[k]}, float %mod.rp.stock{k}" for k, c in enumerate(clamps)]
    ir.reindex()

    # the far slab's release, with CLOUD_FILL_BIT held where the history is younger than a change (notes above
    # FILL_CHANGE); the clamp's way 2, or 3 where released half or more
    _, _, _, clamp_block, values = fill_ways(ir, clamps)
    weights = {release_weight(ir, v) for v in values}
    need(len(weights) == 1, f"the colours' releases differ: {weights}")
    w = weights.pop()
    way = "2"
    if w:
        j = ir.defs[w]
        need(block_of(ir, j) == clamp_block, "the release isn't in the clamp's last block")
        taps = find_reproject_taps(ir, clamps)
        hist = find_history_reads(ir)
        need(hist["alpha"] and ir.defs[hist["alpha"]] < j, "MSFS's point read's alpha")
        ir.lines[j] = ir.lines[j].replace(f"  {w} = ", "  %mod.rp.w0 = ", 1)
        eh = Emitter("rh.")
        hflags = eh.new(f"bitcast float {eh.ext(eh.load('%mod.ah', 0), 0)} to i32")
        on = eh.new(f"icmp ne i32 {eh.new(f'and i32 {hflags}, {CLOUD_FILL_BIT}')}, 0")
        go = eh.new(f"and i1 {on}, {eh.cmp('ogt', '%mod.rp.w0', 0.0)}")  # (only where MSFS releases at all)
        vf = eh.new(f"icmp ne i32 {eh.new(f'and i32 {hflags}, {CLOUD_FILL_VIEW_BIT}')}, 0") if view else None
        ec = Emitter("rd.")
        change = fill_change_lines(ec, ir, taps, hist, vf)
        guard, joined, edits = guard_block(ir, j + 1, go, ec.lines, {"c": (change, "0.000000e+00")}, "rdg")
        et = Emitter("rt.")
        bits = et.new(f"call i32 @dx.op.legacyF32ToF16(i32 130, float {hist['alpha']})")
        touched = et.new(f"icmp ne i32 {et.new(f'and i32 {bits}, {FILL_MARK_COPY}')}, 0")
        young = et.new(f"icmp ne i32 {et.new(f'and i32 {bits}, {FILL_MARK_YOUNG}')}, 0")
        hold = et.max(joined["c"], et.select(young, 1.0, 0.0))
        tail = et.lines + [
            f"  %mod.rp.ws = fmul fast float %mod.rp.w0, {et.sub(1.0, hold)}",
            f"  {w} = select i1 {on}, float %mod.rp.ws, float %mod.rp.w0",
            # the marks the clamp's way passes on: young where the hold reached FILL_STALE_SET or the history was;
            # not an untouched copy unless fully released from an untouched copy
            f"  %mod.rp.set = fcmp fast oge float {joined['c']}, {f32(FILL_STALE_SET)}",
            f"  %mod.rp.y1 = or i1 %mod.rp.set, {young}",
            f"  %mod.rp.part = fcmp fast olt float {w}, 1.000000e+00",
            f"  %mod.rp.c1 = or i1 %mod.rp.part, {touched}",
            "  %mod.rp.cm = zext i1 %mod.rp.c1 to i32",
            "  %mod.rp.ym = select i1 %mod.rp.y1, i32 " + str(FILL_MARK_YOUNG) + ", i32 0",
            "  %mod.rp.mark = or i32 %mod.rp.cm, %mod.rp.ym"]
        if view:
            tail += [f"  %mod.rp.half = fcmp fast ogt float {w}, 5.000000e-01",
                     "  %mod.rp.way = select i1 %mod.rp.half, i32 3, i32 2"]
            way = "%mod.rp.way"
        for i, new in edits:  # (the successors' phis, line for line: before the splice)
            ir.lines[i:i + 1] = new
        ir.lines[j + 1:j + 1] = eh.lines + guard + tail
        ir.reindex()
    summary = "clouds' fill-in (CLOUD_FILL_BIT): " + (
        "the far slab's release held where the history is younger than a change, " if w else "") + \
        "the history's colour clamped premultiplied" + (f"; {sky}" if sky else "")
    if w:
        mark_history(ir, clamps)
    if view:
        summary += "; " + fill_view(ir, clamps, way)
    return finish(ir), summary


def mark_history(ir: Ir, clamps: list) -> None:
    """With CLOUD_FILL_BIT, output 0's alpha carries the history's marks (notes above FILL_CHANGE) in its fp16's two
    lowest bits: the clamp's way %mod.rp.mark, the fresh sample 0, the other ways FILL_MARK_COPY; the value moved by
    at most 4 fp16 steps and kept within 0..1. Exactly stock without it."""
    phis, _, ways, _, _ = fill_ways(ir, clamps)
    young = {0: "0", 2: "%mod.rp.mark"}
    top = min(ir.defs[q] for q in phis)
    last = top
    while " = phi " in ir.lines[last + 1]:
        last += 1
    ir.lines[last + 1:last + 1] = [
        "  %mod.ry.y = phi i32 " + ", ".join(f"[ {young.get(v, str(FILL_MARK_COPY))}, {b} ]" for b, v in ways.items())]
    ir.reindex()
    stores = [i for i, line in enumerate(ir.lines)
              if re.search(r"storeOutput\.f32\(i32 5, i32 0, i32 0, i8 3, float ", line)]
    need(len(stores) == 1, "output 0's alpha isn't stored once")
    i = stores[0]
    alpha = re.search(rf"i8 3, float ({V})\)", ir.lines[i])[1]
    need(alpha == phis[3] and block_of(ir, i) == block_of(ir, top), "output 0's alpha isn't its last phi")
    em = Emitter("ry.")
    flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    on = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {CLOUD_FILL_BIT}')}, 0")
    raw = em.new(f"call i32 @dx.op.legacyF32ToF16(i32 130, float {em.max(alpha, 0.0)})")  # (NaN, < 0: 0)
    h = em.new(f"and i32 {raw}, 65535")
    hc = em.new(f"select i1 {em.new(f'icmp ugt i32 {h}, 15360')}, i32 15360, i32 {h}")  # (at most 1.0)
    base = em.new(f"and i32 {hc}, 65532")
    top = em.new(f"and i1 {em.new(f'icmp eq i32 {base}, 15360')}, {em.new('icmp ne i32 %mod.ry.y, 0')}")
    under = em.new(f"select i1 {top}, i32 15356, i32 {base}")  # (1.0 with a mark: just under it)
    marked = em.new(f"or i32 {under}, %mod.ry.y")
    coded = em.new(f"call float @dx.op.legacyF16ToF32(i32 131, i32 {marked})")
    out = em.select(on, coded, alpha)
    ir.lines[i] = ir.lines[i].replace(f"i8 3, float {alpha})", f"i8 3, float {out})")
    ir.lines[i:i] = em.lines
    ir.reindex()


def fill_view(ir: Ir, clamps: list, way: str) -> str:
    """Developers' builds: with CLOUD_FILL_VIEW_BIT each pixel's colour tinted by the way MSFS filled it
    (FILL_VIEW_TINTS; way: the clamp's, 2 or %mod.rp.way)."""
    # the view: each pixel's colour tinted by its way (output 0's r, g, b; alpha and depth as they are)
    phis, store_lines, ways, _, _ = fill_ways(ir, clamps)
    last_phi = max(ir.defs[q] for q in phis)
    while " = phi " in ir.lines[last_phi + 1]:  # (mark_history's)
        last_phi += 1
    code = "%mod.rv.way"
    phi_line = f"  {code} = phi i32 " + ", ".join(f"[ {way if v == 2 else v}, {b} ]" for b, v in ways.items())
    ev = Emitter("rv.")
    vflags = ev.new(f"bitcast float {ev.ext(ev.load('%mod.ah', 0), 0)} to i32")
    view = ev.new(f"icmp ne i32 {ev.new(f'and i32 {vflags}, {CLOUD_FILL_VIEW_BIT}')}, 0")
    is_way = {k: ev.new(f"icmp eq i32 {code}, {k}") for k in FILL_VIEW_TINTS}
    tinted = []
    for ch in range(3):
        full = [k for k, t in FILL_VIEW_TINTS.items() if t[ch] == 1.0]
        dim = {t[ch] for t in FILL_VIEW_TINTS.values() if t[ch] != 1.0}
        need(len(dim) == 1, "the view's tints aren't one dim value per channel")
        any_full = is_way[full[0]]
        for k in full[1:]:
            any_full = ev.new(f"or i1 {any_full}, {is_way[k]}")
        t = ev.select(any_full, 1.0, dim.pop())
        tinted.append(ev.mul(phis[ch], ev.select(view, t, 1.0)))
    for ch, i in enumerate(store_lines):
        ir.lines[i] = ir.lines[i].replace(f"float {phis[ch]})", f"float {tinted[ch]})")
    first = min(store_lines)
    need(first > last_phi and block_of(ir, first) == block_of(ir, last_phi), "the colour's stores aren't in its block")
    ir.lines[first:first] = ev.lines
    ir.lines[last_phi + 1:last_phi + 1] = [phi_line]
    ir.reindex()
    return "a view of the ways (CLOUD_FILL_VIEW_BIT)"


# ---- Moonlit clouds (2026-11-22). MSFS lights its clouds by the moon (Light c2 its direction, c3 its illuminance,
# the moon's extinction map) through the sky visibility above each sample alone: the light volume's .g, which scales
# the ambient too. Nothing is computed toward the moon. ch_cloudLightMap marches along c0 only, and at night that
# march goes below the ground at once and stores 0 (.r, the visibility toward the light). So the moon adds no lit
# side, no shaded side and no bright edges: it brightens clouds in the ambient's own pattern, and auto exposure takes
# that out (the user, 22 Nov: clouds don't reflect moonlight at all). All 140 variants alike.
# Once the sun is well below the horizon, the clouds' whole sunlight path points at the moon instead:
# ch_cloudLightMap marches toward c2 (patch_cloud_light_map), and the cloud renderer reads c2, c3 and the moon's
# extinction map in place of c0, c1 and the sun's (apply_cloud_moon), with every mod feature on that path. The
# sunlight has left the clouds by then (a cloud at 15 km sees the sun to about 4 deg below the horizon). The moon
# fades in on that path from MOON_SUN_SIN[0] to MOON_SUN_SIN[1] below the horizon (its visibility S' scaled), while
# the sim's flat moon term fades out. Only with Mod Clouds on (C0 > 0); exactly stock otherwise and by day.
# Other readers of the light volume's .r at night: the sun's in-scatter in the aerial perspective (ps_deferredRendering)
# and the screen's cloud shadow for the sun's direct light (ph_volumetric_clouds_shadow's .x), both times the sun's
# light, 0 at night; the ground's direct moonlight takes that shadow's .y (the sky visibility), unchanged.
MOON_SUN_SIN = (math.sin(math.radians(6.0)), math.sin(math.radians(10.0)))


def light_cbuffer(ir: Ir) -> str:
    """The annotated handle of the Light cbuffer (176 bytes: c0 the sun's direction, c1 its illuminance, c2 the
    moon's direction, c3 its illuminance)."""
    found = [h for h, (_, size) in ir.cbs.items() if size == 176]
    need(len(found) == 1, f"{len(found)} Light cbuffers")
    return found[0]


def light_extracts(ir: Ir, light: str, reg: int) -> dict:
    """The components 0-2 of the Light cbuffer's register reg, but the night switch's: {component: [names]}."""
    out = {}
    for name, (load, comp) in ir.extracts.items():
        if comp < 3 and not name.startswith("%mod.mn") and ir.loads.get(load) == (light, reg):
            out.setdefault(comp, []).append(name)
    return out


def moon_night_lines(em: Emitter, light: str) -> dict:
    """The night switch from the Light cbuffer (its annotated handle light): night once the sun is MOON_SUN_SIN[0]
    below the horizon with Mod Clouds on; the moon's share, 0 to 1 from MOON_SUN_SIN[0] to MOON_SUN_SIN[1] below
    (its weight w on the light's path, select(night, share, 1); the flat moon term's, keep = 1 - share at night);
    the moon's direction (c2) and illuminance (c3). Uniform values (Emitter.uniform)."""
    sy = em.uniform(em.ext(em.load(light, 0), 1))
    below = em.cmp("olt", sy, -MOON_SUN_SIN[0])
    night = em.new(f"and i1 {below}, {em.cmp('ogt', '%mod.cmix', 0.0)}")
    em.lines.append(f"  %mod.mn.day = xor i1 {night}, true")
    share = em.sat(em.mul(em.sub(em.sub(0.0, sy), MOON_SUN_SIN[0]), 1.0 / (MOON_SUN_SIN[1] - MOON_SUN_SIN[0])))
    moon_dir, moon_e = em.load(light, 2), em.load(light, 3)
    return {"night": night, "w": em.uniform(em.select(night, share, 1.0)),
            "keep": em.uniform(em.select(night, em.sub(1.0, share), 1.0)),
            "dir": [em.uniform(em.ext(moon_dir, k)) for k in range(3)],
            "e": [em.uniform(em.ext(moon_e, k)) for k in range(3)]}


def swap_light_lines(ir: Ir, names: dict, night: str, alt: list, tag: str) -> list:
    """Edits (line index, lines): each stock component k of a Light register (names, light_extracts') becomes
    select(night, alt[k], its own value) under its own name, so that every use, the sim's and ours, reads it."""
    edits = []
    for k, group in names.items():
        for i, name in enumerate(group):
            at = ir.defs[name]
            em = Emitter(f"{tag}{k}.{i}.")
            own = em.new(ir.lines[at].split(" = ", 1)[1])
            pick = em.select(night, alt[k], own)
            edits.append((at, em.lines + [f"  {name} = call float @dx.op.waveReadLaneFirst.f32(i32 118, float {pick})"]))
    return edits


def operand_sub(line: str, old: str, new: str) -> str:
    """line with the operand old replaced by new on its right-hand side."""
    lhs, rhs = line.split(" = ", 1) if " = " in line else ("", line)
    rhs = re.sub(rf"{re.escape(old)}(?![\w.])", new, rhs)
    return f"{lhs} = {rhs}" if lhs else rhs


def apply_edits(ir: Ir, edits: list) -> None:
    """Replaces each line index by its lines, from the bottom up; then reindexes."""
    for at, lines in sorted(edits, key=lambda e: e[0], reverse=True):
        ir.lines[at:at + 1] = lines
    ir.reindex()


SAMPLE = re.compile(rf"^\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.sampleLevel\.f32\(i32 62, "
                    rf"%dx\.types\.Handle ({V}), %dx\.types\.Handle ({V}), (.*?)\)(\s+;.*)?$")


def find_cloud_moon(ir: Ir) -> dict:
    """ch_volumetric_clouds_render's light terms, in the stock IR: per channel the sun's E_c P_c S' t_c (Light c1,
    its phase, the visibility S', the sun's extinction map; P_c and S' in either order) and the sim's moon term (X_c c3_c) t'_c, X_c the moon's
    phase (in some variants times a tint) times the sky visibility above (moon_products: {M_c: X_c}); the two maps'
    samples (at the same coordinates)."""
    light = light_cbuffer(ir)
    sun_e, moon_e = light_extracts(ir, light, 1), light_extracts(ir, light, 3)
    need(sorted(sun_e) == [0, 1, 2], "the sun's illuminance (c1)")
    need(sorted(moon_e) == [0, 1, 2] and all(len(v) == 1 for v in moon_e.values()), "the moon's illuminance (c3)")

    def fmul_users(v):
        return [(n, b if a == v else a) for n, (op, a, b) in ir.binops.items() if op == "fmul" and v in (a, b)]
    # the moon term: (X_c c3_c) t'_c (X_c the same for every channel, or the phase times a tint per channel)
    xs, moon_samples = {}, set()
    for k, (e,) in moon_e.items():
        users = fmul_users(e)
        need(len(users) == 1, f"{e}: {len(users)} products with the moon's illuminance")
        m, x = users[0]
        xs[m] = x
        outer = fmul_users(m)
        need(len(outer) == 1 and outer[0][1] in ir.resret and ir.resret[outer[0][1]][1] == k,
             f"{m}: not times the moon's extinction map")
        moon_samples.add(ir.resret[outer[0][1]][0])
    need(len(moon_samples) == 1, "the moon's map in several samples")
    moon_sample = moon_samples.pop()
    # the sun term: ((E_c f) f') t_c, {f, f'} the phase P_c (it reaches the phase's blend toward 1/4 pi,
    # find_cloud_ms) and S' (it doesn't), in either order
    adds = find_cloud_ms(ir)["adds"]
    sprime, sun_maps = set(), {}
    for k, group in sun_e.items():
        for e in group:
            for ep, f1 in fmul_users(e):
                for eps, f2 in fmul_users(ep):
                    for _, t in fmul_users(eps):
                        if not (t in ir.resret and ir.resret[t][1] == k):
                            continue
                        phase = [f for f in (f1, f2) if any(reaches(ir, f, add) for add in adds)]
                        need(len(phase) == 1, f"channel {k}: {len(phase)} of {f1}, {f2} are the sun's phase")
                        sprime.add(f2 if phase[0] == f1 else f1)
                        need(sun_maps.get(k, t) == t, f"channel {k}: two of the sun's maps")
                        sun_maps[k] = t
    need(len(sprime) == 1, f"{len(sprime)} candidates for the sun's visibility S' ({sorted(sprime)[:4]})")
    need(sorted(sun_maps) == [0, 1, 2], f"the sun's map in channels {sorted(sun_maps)}")
    sun_samples = {ir.resret[t][0] for t in sun_maps.values()}
    need(len(sun_samples) == 1, "the sun's map in several samples")
    sun_sample = sun_samples.pop()
    m11, m12 = (SAMPLE.match(ir.lines[ir.defs[s]]) for s in (sun_sample, moon_sample))
    need(m11 and m12 and m11[4] == m12[4], "the sun's and the moon's maps at different coordinates")
    # the terrain map's ramp in S = ramp * T (find_sun_march's "layer"; Global[92]'s map, the sun's shadow of the
    # terrain: 0 low down at night, 1 by day under an overcast), in 60 of the 140 variants
    visible = ir.unary[find_cloud_ms(ir)["s"]][1]
    layer = None
    if ir.binops.get(visible, ("",))[0] == "fmul":
        factors = ir.binops[visible][1:]
        is_phi = [bool(PHI.match(ir.lines[ir.defs[o]])) if o in ir.defs else False for o in factors]
        if sum(is_phi) == 1:
            layer = factors[0] if is_phi[1] else factors[1]
    return {"layer": layer, "moon_products": xs, "moon_sample": moon_sample, "sun_sample": sun_sample,
            "sun_maps": sun_maps, "sprime": sprime.pop()}


def apply_cloud_moon(ir: Ir, site: dict) -> str:
    """ch_volumetric_clouds_render, moonlit clouds (MOON_SUN_SIN): at night the sun's direction, illuminance and
    extinction map become the moon's (Light c0 -> c2, c1 -> c3, the sun's map -> the moon's), the light's
    visibility S' is scaled by the moon's share w and the sim's flat moon term by keep = 1 - w. The light volume
    then holds the visibility toward the moon (patch_cloud_light_map). Every use of these, the sim's and the mod's,
    follows: the phase and its forward lobe, the ambient's side toward the light, the short march, multiple
    scattering, C5, powder, C34 and C36. site: find_cloud_moon's, from the stock IR; runs last, as the steps
    before find the stock values by their loads."""
    for v in (site["moon_sample"], site["sun_sample"], site["sprime"], *site["moon_products"], *site["moon_products"].values(),
              *site["sun_maps"].values(), *([site["layer"]] if site["layer"] else [])):
        need(v in ir.defs, f"{v}: gone after the steps before")
    light = light_cbuffer(ir)
    sun_dir, sun_e = light_extracts(ir, light, 0), light_extracts(ir, light, 1)
    need(sorted(sun_dir) == [0, 1, 2] and sorted(sun_e) == [0, 1, 2], "the sun's direction and illuminance")
    em = Emitter("mn.")
    mn = moon_night_lines(em, light)
    edits = [(ir.defs[light], [ir.lines[ir.defs[light]], *em.lines])]
    edits += swap_light_lines(ir, sun_dir, mn["night"], mn["dir"], "mnd")
    edits += swap_light_lines(ir, sun_e, mn["night"], mn["e"], "mne")
    # the sun's extinction map -> the moon's: a copy of the moon's sample (the same coordinates) beside the sun's
    sun_at = ir.defs[site["sun_sample"]]
    m12 = SAMPLE.match(ir.lines[ir.defs[site["moon_sample"]]])
    copies = []
    for tag, h in (("h", m12[2]), ("s", m12[3])):
        line = ir.lines[ir.defs[h]]
        binding = re.search(rf"%dx\.types\.Handle ({V}),", line.split(" = ", 1)[1])[1]
        need(ir.defs.get(binding, -1) < sun_at, f"{binding}: defined after the sun's map")
        copies.append(f"  %mod.mnt.{tag} = {line.split(' = ', 1)[1]}")
    copies.append(f"  %mod.mnt.v = call %dx.types.ResRet.f32 @dx.op.sampleLevel.f32(i32 62, "
                  f"%dx.types.Handle %mod.mnt.h, %dx.types.Handle %mod.mnt.s, {m12[4]})")
    edits.append((sun_at, [ir.lines[sun_at], *copies]))
    for k, v in site["sun_maps"].items():
        at = ir.defs[v]
        edits.append((at, [ir.lines[at].replace(f"{v} = ", f"%mod.mnt.u{k} = ", 1),
                           f"  %mod.mnt.m{k} = extractvalue %dx.types.ResRet.f32 %mod.mnt.v, {k}",
                           f"  {v} = select i1 {mn['night']}, float %mod.mnt.m{k}, float %mod.mnt.u{k}"]))
    # S' times w, in every use
    sp = site["sprime"]
    users = ir.users(sp)
    need(users, f"{sp}: no uses")
    for i in users:
        ir.lines[i] = operand_sub(ir.lines[i], sp, "%mod.mn.sw")
    at = ir.defs[sp]
    while PHI.match(ir.lines[at + 1]):
        at += 1
    edits.append((at, [ir.lines[at], f"  %mod.mn.sw = fmul fast float {sp}, {mn['w']}"]))
    # the sun's terrain shadow (Global[92]'s map) is no shadow of the moon's: 1 at night, in every use
    if site["layer"]:
        lv = site["layer"]
        for i in ir.users(lv):
            ir.lines[i] = operand_sub(ir.lines[i], lv, "%mod.mn.layer")
        at = ir.defs[lv]
        while PHI.match(ir.lines[at + 1]):
            at += 1
        edits.append((at, [ir.lines[at], f"  %mod.mn.layer = select i1 {mn['night']}, float 1.000000e+00, float {lv}"]))
    # ... nor is its value at the camera (ch_deferred_shadows' header), the glory's and the aircraft shadow's gate
    if "%mod.shm.vc" in ir.defs:
        k = ir.defs["%mod.shm.vc"]
        need(k > ir.defs[light], "the camera's terrain shadow comes before the Light cbuffer")
        edits.append((k, [ir.lines[k].replace("%mod.shm.vc = ", "%mod.shm.vc0 = ", 1),
                          f"  %mod.shm.vc = select i1 {mn['night']}, float 1.000000e+00, float %mod.shm.vc0"]))
    # the aircraft's shadow: its window holds the sun's shadow map (the sun's frame); at night the capsules along
    # the moon instead (the glory and the capsules follow the swapped direction)
    if "%mod.shm.ok" in ir.defs:
        k = ir.defs["%mod.shm.ok"]
        need(k > ir.defs[light], "the shadow window's switch comes before the Light cbuffer")
        edits.append((k, [ir.lines[k].replace("%mod.shm.ok = ", "%mod.shm.ok0 = ", 1),
                          "  %mod.shm.ok = and i1 %mod.shm.ok0, %mod.mn.day"]))
    # the sim's moon term times keep: each channel's factor X_c, once per value
    kept = {}
    for m, x in site["moon_products"].items():
        kept.setdefault(x, []).append(m)
    for j, (x, ms) in enumerate(kept.items()):
        for m in ms:
            ir.lines[ir.defs[m]] = operand_sub(ir.lines[ir.defs[m]], x, f"%mod.mn.x{j}")
        first = min(ir.defs[m] for m in ms)
        edits.append((first, [f"  %mod.mn.x{j} = fmul fast float {x}, {mn['keep']}", ir.lines[first]]))
    apply_edits(ir, edits)
    n_dir = sum(len(g) for g in sun_dir.values())
    return f"moonlit clouds: {n_dir} sun-direction reads, S' {sp}, the moon's map beside {site['sun_sample']}"


def patch_cloud_light_map(text: str) -> tuple[str, str]:
    """ch_cloudLightMap, MSFS's cloud light volume (.r the visibility toward the light, .g the sky's above, .b the
    ground's below, .a the city light): at night (moon_night_lines) its march goes toward the moon (Light c2) in
    place of the sun (c0), for the clouds' moonlight (apply_cloud_moon). Exactly stock otherwise."""
    ir = Ir(text)
    light = light_cbuffer(ir)
    sun_dir = light_extracts(ir, light, 0)
    need(sorted(sun_dir) == [0, 1, 2], "the sun's direction (c0)")
    em = Emitter("mn.")
    mn = moon_night_lines(em, light)
    edits = [(ir.defs[light], [ir.lines[ir.defs[light]], *em.lines])]
    edits += swap_light_lines(ir, sun_dir, mn["night"], mn["dir"], "mnd")
    apply_edits(ir, edits)
    return finish(ir, cloud=True), f"cloud light volume: toward the moon at night ({sum(map(len, sun_dir.values()))} reads)"


# ---- The light list's capture (22 Nov 2026; developers only): the sim's local lights as
# cs_ApplyLights reads them, CBufferLightList_Z (64528 bytes: 192 ShaderOmni_Z of 20 registers each, then 192
# bounding spheres from register 3840, the count in register 4032 .x). On capture with the 20 MB debug buffer
# (DebugCapture bits 0 and 7); the add-on writes <id>_lights.f32 (tools/light_list_view.py):
#   LIGHT_LIST_REGION  uint4 (stamp, the count, the registers, 0), then from +256 every register as stored
# (Aircraft lights in cloud, built on it 22-23 Nov, were removed on 24 Nov: notes/aircraft-lights.md.)
LIGHT_LIST_REGION = 0x1250000
LIGHT_LIST_REGS = 64528 // 16
LIGHT_LIST_BYTES = 256 + 16 * LIGHT_LIST_REGS
LIGHT_LIST_BITS = 1 | 128  # capture armed, the 20 MB buffer
LIGHT_LIST_ROW = 1024  # the threads that copy: x < LIGHT_LIST_ROW, register y * LIGHT_LIST_ROW + x
assert 4 * LIGHT_LIST_ROW >= LIGHT_LIST_REGS
# (between the storm towers' marks and the camera volume's tint, which it writes every frame)
assert TOWER_REGION + 8 * TYPES_N ** 2 <= LIGHT_LIST_REGION
assert LIGHT_LIST_REGION + LIGHT_LIST_BYTES <= CAMVOL_TINT_REGION


def capture_uav_lines(tag: str) -> list[str]:
    """%mod.<tag>.u: the debug buffer (u0 space50)."""
    return [f"  %mod.{tag}.uh = call %dx.types.Handle @dx.op.createHandleFromBinding(i32 217, %dx.types.ResBind "
            f"{{ i32 0, i32 0, i32 {MOD_SPACE}, i8 1 }}, i32 0, i1 false)",
            f"  %mod.{tag}.u = call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle %mod.{tag}.uh, "
            "%dx.types.ResourceProperties { i32 4107, i32 0 })"]


def light_list_capture_lines(tid: dict, lists: list) -> list[str]:
    """On capture (developers only): the light list (CBufferLightList_Z) at LIGHT_LIST_REGION, one register per
    thread (x < LIGHT_LIST_ROW: register y * LIGHT_LIST_ROW + x); ends in its block mod.ll.end."""
    t = "%dx.types.CBufRet.f32"
    lines = capture_flag_lines("ll", LIGHT_LIST_BITS) + [
        f"  %mod.ll.xi = icmp ult i32 {tid[0]}, {LIGHT_LIST_ROW}",
        f"  %mod.ll.k0 = mul i32 {tid[1]}, {LIGHT_LIST_ROW}",
        f"  %mod.ll.k = add i32 %mod.ll.k0, {tid[0]}",
        f"  %mod.ll.ki = icmp ult i32 %mod.ll.k, {LIGHT_LIST_REGS}",
        "  %mod.ll.in = and i1 %mod.ll.xi, %mod.ll.ki",
        "  %mod.ll.go = and i1 %mod.ll.on, %mod.ll.in",
        "  br i1 %mod.ll.go, label %mod.ll.dump, label %mod.ll.end",
        "",
        "mod.ll.dump:",
        f"  %mod.ll.r = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {lists[0]}, i32 %mod.ll.k)",
        *[f"  %mod.ll.v{c} = extractvalue {t} %mod.ll.r, {c}" for c in range(4)],
        *capture_uav_lines("ll"),
        "  %mod.ll.a0 = shl i32 %mod.ll.k, 4",
        f"  %mod.ll.a = add i32 %mod.ll.a0, {LIGHT_LIST_REGION + 256}",
        "  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.ll.u, i32 %mod.ll.a, i32 undef, "
        "float %mod.ll.v0, float %mod.ll.v1, float %mod.ll.v2, float %mod.ll.v3, i8 15, i32 4)",
        "  %mod.ll.first = icmp eq i32 %mod.ll.k, 0",
        "  br i1 %mod.ll.first, label %mod.ll.hdr, label %mod.ll.end",
        "",
        "mod.ll.hdr:",
        f"  %mod.ll.c = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {lists[0]}, "
        f"i32 {LIGHT_LIST_REGS - 1})",
        f"  %mod.ll.cf = extractvalue {t} %mod.ll.c, 0",
        "  %mod.ll.cn = bitcast float %mod.ll.cf to i32",
    ]
    store_words("%mod.ll.u", str(LIGHT_LIST_REGION), ["%mod.ll.stamp", "%mod.ll.cn", str(LIGHT_LIST_REGS), "0"],
                lines, "ll.hw")
    return lines + ["  br label %mod.ll.end", "", "mod.ll.end:"]


# ---- The sim's light points, on capture (developers only; from 14 Dec 2026, for the ground lighting: notes/
# ground-lighting.md). vh_billboard_lights and vh_macro_lights draw every light point as a quad, 4 vertices a light:
# the light's record comes from a StructuredBuffer (float3 position first) at base + SV_VertexID / 4. While a capture
# is armed (graphics DebugCapture LIGHT_POINT_BITS: armed, the buffer bound, the add-on's 32 MB buffer) a light's first
# vertex takes the next slot (an atomic count at LIGHT_POINT_REGION + 4, kept across captures: the records carry the
# capture's stamp) and writes LIGHT_POINT_BYTES there:
#   words 0-4    the stamp, the slot's count, the light's index in the sim's buffer, the frame (DebugCapture's
#                bits 16-31: a capture is armed for many frames), stride | outputs << 8 | (1 << 16 for vh_macro_lights)
#   words 5-16   the sim's record as it is (up to 48 bytes)
#   words 17-28  the vertex's outputs in the order the shader stores them (light_point_outputs), their bits
#   words 29-31  the light's place as the shader first transforms it (light_point_place: the draw's matrix times
#                the record's position; the records' positions are in frames of their own, a runway's or a tile's)
# The shader's own output unchanged. The add-on swaps these vertex shaders in only from a developers' build
# (shaders/manifest.json "developer"); tools/light_points_view.py reads <id>_light_points.bin.
LIGHT_POINT_REGION = 0x1800000
LIGHT_POINT_BYTES = 128
LIGHT_POINT_SLOTS = 65535  # (+ the header's record: 8 MB)
LIGHT_POINT_BITS = 1 | 64 | 128
LIGHT_POINT_RAW_WORDS = 12
LIGHT_POINT_OUT_WORDS = 3
LIGHT_POINT_TURN_WORDS = 9   # (the first transform's 3 x 3: the object's turn, for the record's direction)
LIGHT_POINT_TURN_BIT = 1 << 17
# The airport glow map (ground lighting, 16 Dec; developers; notes/ground-lighting.md, addon/src/glow_map.h). The
# add-on reads the airport list's lights (records of LIGHT_AIRPORT_STRIDE bytes) without a capture: graphics
# DebugCapture LIGHT_READ_BIT for a frame makes their vertex shaders write the records as on capture. From them it
# builds the map (the light the lamps put into fog, on a lattice around the camera at that read) and uploads it to
# GLOW_REGION: a header, (GLOW_MAGIC, serial, strength, 0), the anchor's key (4 words: a light's position bits and
# 0: the turn's bits change as the camera moves), the lights' plane (y = a + b x + c z), the anchor's place at the
# read; the serial word's high half and the three spare words: the serial and the place at the read of the anchor
# before, when the map changed its anchor for a nearer one (accepted until the new one writes); then GLOW_SLICES
# x GLOW_N x GLOW_N cells of 4 words (a cell's value and its three neighbours': a bilinear lookup in one load; a
# value: 9 bits of red, green, blue times 2^(bits 27-31 - GLOW_PACK_BIAS)), cells of GLOW_CELL_M, slice k
# GLOW_HEIGHT0 (GLOW_HEIGHT_BASE^k - 1) m above the plane. The map stays on the ground by its anchor: while
# GROUND_GLOW_BIT is set, the light whose position and turn are the key writes its place (camera-relative, as the
# record's) and serial << 16 | frame to LIGHT_ANCHOR every frame; a point p by the camera is at p - that place + the
# anchor's place at the read in the map's frame. The merge (apply_ground_glow) reads it.
LIGHT_AIRPORT_STRIDE = 48
# The lamps (17 Dec): vh_macro_lights' records of LIGHT_LAMP_STRIDE bytes are the sim's other ground lights (the
# aprons' floodlights, street lamps, obstruction lights, signs): float3 position, halves: direction x y | z, turning
# speed | two more words of the turning | colour bytes r g b | intensity / 64, the cone's cosine (-1: all around) |
# flashing rate, . | flags. Their vertex shaders write on the add-on's read too (never an anchor: the airport's).
LIGHT_LAMP_STRIDE = 44
LIGHT_READ_BIT = 1 << 3
GROUND_GLOW_BIT = 1 << 4
LIGHT_ANCHOR = LIGHT_POINT_REGION + 32
# The lights' aureoles in fog (developers; patch_forward_fog's aureole, patch_light_points' airport variants). The fog
# scatters most of a light's beam forward, within a few degrees: around the light a disc that widens and takes over
# from the point as the fog between thickens. Per light, in its sprite (ph_billboard_lights, the airport list's
# variant): radiance = the sprite's flux x (T^(1 - f) - T) x p(angle), p = (1 + a^2 / w^2)^-1.5 / (2 pi w^2), the
# small-angle shape of a forward peak, w^2 = w0^2 (1 + tau). The flux: the sprite's colour x pi / 4 x its core's
# angular radius squared (the far shape's (1 - r^2)^3 over the disc FlareUV < 1). The sprite's quad (the sim's: 6 m
# around the light, within 1200 m) is too small for it at a distance, so the vertex shader widens it in fog to
# reach x distance (the quad's radius squared goes to the pixel shader as LightPos.w, the sim's own).
# The add-on's settings at LIGHT_AUREOLE (the light region's header): float strength (0: off), w0 (radians),
# reach (the tangent of the widened quad's angle), f.
# The lights' levels (17 Dec; in the release from 18 Dec, the app's Airport light brightness: the vertex shader's
# levels without the aureoles, patch_light_points capture = False): the airport list's lights brighter or dimmer than the sim's one brightness
# (real ones are set in steps by the tower, by visibility and day or night: FAA JO 7110.65 3-4). Three floats at
# LIGHT_LEVEL, a class each (0 or less: not set, 1): LIGHT_CLASS_RUNWAY, the strong lights (the record's intensity
# from LIGHT_STRONG: runway edge, threshold and end lights 312) and the white ones of any strength (the record's
# colour bytes r, g from LIGHT_WHITE_RG, b from LIGHT_WHITE_B: a smaller runway's edge lights are 250 250 220 at
# 16; 17 Dec, captures 1650 / 1651: by strength alone the runway the aircraft stood on was in the taxiways' class),
# LIGHT_CLASS_TAXIWAY, the others (taxiway centre line green 12, edge lights blue 5, amber 12, red 9-16),
# LIGHT_CLASS_PAPI, the strong ones with a cut-off plane (kind 0xb, 469: the PAPIs' red and white halves). The
# vertex shader (widen_light_quads) scales the
# sprite's colour by its class's: the sprite, its aureole (the pixel shader takes the flux from that colour) and the
# quad's size follow. The add-on scales the glow map's airport lights alike (glow_map.h light_class).
LIGHT_AUREOLE = LIGHT_POINT_REGION + 64
LIGHT_LEVEL = LIGHT_AUREOLE + 16
LIGHT_CLASS_RUNWAY, LIGHT_CLASS_TAXIWAY, LIGHT_CLASS_PAPI = 0, 1, 2
LIGHT_STRONG = 100.0
LIGHT_WHITE_RG, LIGHT_WHITE_B = 200, 128
LIGHT_KIND_CUT = 0xB
AUREOLE_FAR_M = 1500.0     # no widened quads beyond (fading over AUREOLE_FAR_FADE_M before)
AUREOLE_FAR_FADE_M = 300.0
AUREOLE_FLOOR = 0.0005     # the aureole's radiance (the scene's units, exposed) under which its quad ends
AUREOLE_CORE = 14.15       # the sim's EnergyConservation at full (vh_billboard_lights), x the core's area
AUREOLE_CORE_M = 0.15      # the core's radius
AUREOLE_EDGE = 0.3         # the aureole fades to 0 over this share of the quad's radius
GLOW_REGION = 0x2000000
GLOW_MAGIC = 0x574F4C47
GLOW_HEADER = 64
GLOW_N = 256
GLOW_SLICES = 7
GLOW_CELL_M = 15.625
GLOW_HEIGHT0, GLOW_HEIGHT_BASE = 2.0, 2.3
GLOW_PACK_BIAS = 15     # (exponents 0-14: no word is a NaN's pattern)
GLOW_FRESH_FRAMES = 64    # the anchor's place older than this many presents: no glow (a rendered frame is ~3 with
                          # frame generation, more in a stutter: 8 let the glow drop out)
GLOW_VIEW_SAMPLES = 12    # the map's points along a view (the lamps' glow's 4 showed as level bands: rows of
                          # lights near the ground pass between few points as the view tilts; 6-7 % steps, 12: under 1 %)
GLOW_VIEW_PIECES = GLOW_VIEW_SAMPLES + GLOW_SLICES - 1   # the view cut at its shares and where it crosses a slice's
                          # height: a piece lies between two slices, where the map is linear in k. (Points at the
                          # shares' middles alone stand at fixed distances from the camera: seen from above each
                          # crossed the bright layer over the lights on a ring around the camera, capture 1566; the
                          # lab on that map: 5-22 % off the fine sum from 150-400 m up, cut 1-5 %.) The most a
                          # view has: a loop runs once a piece, 12-14 times for a view from the ground.
GLOW_SHARE_M = 0.5        # a view shorter than GLOW_VIEW_SAMPLES of these has a share for each begun one only (the
                          # cockpit's walls a metre off: 2-3 passes for 12. The lab on capture 1583's map, views of
                          # 0.5-18 m: within 0.9 % of the fine sum, 12 shares 0.5 %; a share per 3 m was up to 6 % off)
GLOW_EDGE_CELLS = 8.0     # the map fades out over its outer cells
# The glow along the views, on a lattice (16 Dec; shaders/src/glow_lattice.hlsl, the add-on dispatches it right after
# the cloud renderer). The merge walked each pixel's view through the map, 2-18 passes at full resolution, most of
# its time. A node is a fog profile cell's centre on the screen and a depth along its view; it holds the light the
# fog scatters toward the camera from there to the camera, rgb (strength / 4 pi in it), and the fog's share lost up to
# there, U: 16 bytes, a node's depths in a row. The merge reads the four nodes about its pixel at the two depths
# about its own (8 loads), and the light ends with the cloud the camera sees there: times min(1, the clouds' alpha
# / U).
# The depths' coordinate q along a view (a node at each whole number, GLOW_LAT_K of them, 0 the camera):
#   q(s) = GLOW_LAT_K1 ln(1 + s / GLOW_LAT_S0) / ln(1 + LAMP_S_END / GLOW_LAT_S0)
#          + GLOW_LAT_BETA |k(h(s)) - k(h(0))|,   k(h) = sign(h) log(1 + |h| / GLOW_HEIGHT0) / log(GLOW_HEIGHT_BASE)
# h the height above the lights' plane, below it no farther than GLOW_LAT_BELOW_M: by the distance, and by the map's
# slices the view passes, so that the thin bright layer over the lights has nodes wherever a view crosses it (the
# rings' cause, GLOW_VIEW_PIECES) and a surface's depth falls between nodes with nearly the same light. The lab
# (scratchpad lattice_lab.py, capture 1583's map, views to 250 m against 3000 points a view): by distance only, up
# to 60 % off from above (a node past the ground gathers the plane's light under it); with the slices' term and the
# mirror below the plane, 99 % of the pixels within 0.2-0.9 % of the image's brightest, as the 12 shares before.
# q's largest: 20 + 3 (k(250) + k(30)) = 47.4 (a view from 250 m straight down), under GLOW_LAT_K - 1.
GLOW_LAT_REGION = 0x2800000
GLOW_LAT_HEADER = 64      # word 0: GLOW_LAT_MAGIC16 << 16 | the frame it was written in; 1: the camera's height above
                          # the plane; 2, 3: the plane's slopes (GLOW_REGION's words 9, 10): the merge needs no more
GLOW_LAT_MAGIC16 = 0x4C56
GLOW_LAT_K = 49
GLOW_LAT_K1 = 20.0
GLOW_LAT_S0 = 2.0
GLOW_LAT_BETA = 3.0
GLOW_LAT_BELOW_M = 30.0
GLOW_LAT_SUB = 2          # the map's points a step, at the middles of equal shares of the step's scattered light
GLOW_LAT_FRESH_FRAMES = 12  # (presents, as LAMP_FRESH_FRAMES; older: the merge walks the view itself)


def light_point_outputs(text: str) -> list[tuple]:
    """A light vertex shader's outputs in the order it stores them, before its only return:
    (signature element, row, column, "f32" or "i32", value)."""
    lines = text.split("\n")
    rets = [i for i, l in enumerate(lines) if l.strip() == "ret void"]
    need(len(rets) == 1, f"{len(rets)} returns")
    outs = []
    i = rets[0] - 1
    while i >= 0 and not re.match(r"\s*(; <label>|[\w.]+:)", lines[i]):
        m = re.match(r"\s+call void @dx\.op\.storeOutput\.(f32|i32)\(i32 5, i32 (\d+), i32 (\d+), i8 (\d+), "
                     r"(?:float|i32) ([^)]+)\)", lines[i])
        if m:
            outs.append((int(m[2]), int(m[3]), int(m[4]), m[1], m[5].strip()))
        i -= 1
    need(outs, "no outputs stored before the return")
    return outs[::-1]


def light_point_place(text: str, position: str) -> tuple[list[str], list[str], list[str]]:
    """The three values a light vertex shader first makes of a record's position (the float3 load `position`):
    row . p + row.w, i.e. m0 * x, FMad(y, m1, .), FMad(z, m2, .), + m3; and the nine m0, m1, m2 (row by row)."""
    p = []
    for c in range(3):
        m = re.search(rf"^\s+({V}) = extractvalue %dx\.types\.ResRet\.f32 {re.escape(position)}, {c}$", text, re.M)
        need(m, f"{position}: no component {c}")
        p.append(m[1])
    rows, turns = [], []
    for m in re.finditer(rf"^\s+({V}) = fmul fast float ({V}), ({V})$", text, re.M):
        if p[0] not in (m[2], m[3]):
            continue
        value = m[1]
        turn = [m[3] if m[2] == p[0] else m[2]]
        for comp in p[1:]:
            n = re.search(rf"^\s+({V}) = call float @dx\.op\.tertiary\.f32\(i32 46, float ({V}), float ({V}), "
                          rf"float {re.escape(value)}\)", text, re.M)
            value = n[1] if n and comp in (n[2], n[3]) else None
            if value is None:
                break
            turn.append(n[3] if n[2] == comp else n[2])
        if value is None:
            continue
        d = re.search(rf"^\s+({V}) = fadd fast float (?:{re.escape(value)}, {V}|{V}, {re.escape(value)})$", text, re.M)
        if d:
            rows.append(d[1])
            turns += turn
    need(len(rows) >= 3, f"{len(rows)} rows of the position's first transform")
    return rows[:3], turns[:9], p


def widen_light_quads(text: str, aureole: bool = True) -> str:
    """The airport list's vertex shader: the sprite's quad wide enough for the light's aureole in fog
    (LIGHT_AUREOLE's comment). The sim's radius (6 m and a little by the light's power within 1200 m, 0.15 m beyond)
    becomes max(it, min(what the aureole needs, distance x reach x the far fade)): the aureole's own formula solved
    for where it falls under AUREOLE_FLOOR (16 Dec: every light widened to the reach cost 7 ms a frame at 12 degrees),
    tau the fog record's strongest fresh extinction x the distance. With DebugCapture bits 6 and 7 (the add-on's 32 MB buffer);
    exactly stock without, and with reach 0. And the sprite's colour times its class's level (LIGHT_LEVEL).
    aureole = False (the release's): the levels alone, with the same bits (LIGHT_LEVEL lies past 24 MB: bit 7 says
    the buffer reaches it); the quad the sim's."""
    lines = text.split("\n")
    phi = [i for i, l in enumerate(lines)
           if re.fullmatch(r"  %\d+ = phi float \[ %\d+, %\d+ \], \[ 0x3FC3333340000000, %\d+ \]", l)]
    need(len(phi) == 1, f"{len(phi)} radius phis")
    i = phi[0]
    name = lines[i].split(" = ")[0].strip()
    label = next(m[1] for j in range(i, 0, -1) if (m := re.match(r"; <label>:(\d+)", lines[j])))
    d2 = re.findall(r"^  %\d+ = fcmp fast olt float (%\d+), 1\.440000e\+06$", text, re.M)
    need(len(d2) == 1, f"{len(d2)} distance tests")
    # the light's colour (x its intensity): what the sim weighs for its own radius; the Global cbuffer
    colour = re.findall(r"^  %\d+ = call float @dx\.op\.dot3\.f32\(i32 55, float (%\d+), float (%\d+), float (%\d+), "
                        r"float 0x3FCB367A00000000, ", "\n".join(lines[:i]), re.M)
    need(colour, "no luminance sum before the radius")  # (the last: the radius' own, of the colour x the intensity)
    colour = colour[-1]
    glob = re.findall(r"^  (%\d+) = call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, %dx\.types\.Handle %\d+, "
                      r"%dx\.types\.ResourceProperties \{ i32 13, i32 4800 \}\)", text, re.M)
    need(len(glob) == 1, f"{len(glob)} Global cbuffers")
    glob = glob[0]
    t_, r_ = "%dx.types.CBufRet.f32", "%dx.types.ResRet.f32"
    # the light's record (its position's load: the buffer and the index), for its class
    rec = [(j, m) for j, l in enumerate(lines[:i]) if (m := re.match(
        rf"\s+{V} = call %dx\.types\.ResRet\.f32 @dx\.op\.rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle ({V}), "
        rf"i32 ({V}), i32 0, i8 7, i32 4\)", l))]
    need(len(rec) == 1, f"{len(rec)} record loads before the radius")
    rec_h, rec_i = rec[0][1][1], rec[0][1][2]
    need("@dx.op.rawBufferLoad.i32(" in text, "no rawBufferLoad.i32 declaration")
    new = [lines[i].replace(f"  {name} = ", "  %mod.au.r0 = ", 1),
           f"  %mod.au.c0 = call {t_} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)",
           f"  %mod.au.f0 = extractvalue {t_} %mod.au.c0, 0",
           "  %mod.au.flags = bitcast float %mod.au.f0 to i32",
           "  %mod.au.b = and i32 %mod.au.flags, 192",
           "  %mod.au.ok = icmp eq i32 %mod.au.b, 192",
           "  br i1 %mod.au.ok, label %mod.au.go, label %mod.au.join", "",
           "mod.au.go:", *capture_uav_lines("au"),
           f"  %mod.au.pr = call {r_} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.au.u, i32 "
           f"{LIGHT_AUREOLE}, i32 undef, i8 15, i32 4)",
           f"  %mod.au.reach = extractvalue {r_} %mod.au.pr, 2",
           "  %mod.au.frame = lshr i32 %mod.au.flags, 16",
           # the light's class and its level (LIGHT_LEVEL's comment)
           f"  %mod.au.rw = call %dx.types.ResRet.i32 @dx.op.rawBufferLoad.i32(i32 139, %dx.types.Handle {rec_h}, "
           f"i32 {rec_i}, i32 12, i8 3, i32 4)",
           "  %mod.au.rflags = extractvalue %dx.types.ResRet.i32 %mod.au.rw, 0",
           "  %mod.au.rpower = extractvalue %dx.types.ResRet.i32 %mod.au.rw, 1",
           "  %mod.au.in = bitcast i32 %mod.au.rpower to float",
           f"  %mod.au.strong = fcmp fast oge float %mod.au.in, {f32(LIGHT_STRONG)}",
           "  %mod.au.kind = lshr i32 %mod.au.rflags, 28",
           f"  %mod.au.cut = icmp eq i32 %mod.au.kind, {LIGHT_KIND_CUT}",
           "  %mod.au.papi = and i1 %mod.au.strong, %mod.au.cut",
           f"  %mod.au.lr = call {r_} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.au.u, i32 "
           f"{LIGHT_LEVEL}, i32 undef, i8 7, i32 4)",
           *[f"  %mod.au.lc{c} = extractvalue {r_} %mod.au.lr, {c}" for c in range(3)],
           "  %mod.au.cr = and i32 %mod.au.rflags, 255",
           "  %mod.au.cg0 = lshr i32 %mod.au.rflags, 8",
           "  %mod.au.cg = and i32 %mod.au.cg0, 255",
           "  %mod.au.cb0 = lshr i32 %mod.au.rflags, 16",
           "  %mod.au.cb = and i32 %mod.au.cb0, 255",
           f"  %mod.au.wr = icmp uge i32 %mod.au.cr, {LIGHT_WHITE_RG}",
           f"  %mod.au.wg = icmp uge i32 %mod.au.cg, {LIGHT_WHITE_RG}",
           f"  %mod.au.wbl = icmp uge i32 %mod.au.cb, {LIGHT_WHITE_B}",
           "  %mod.au.wrg = and i1 %mod.au.wr, %mod.au.wg",
           "  %mod.au.white = and i1 %mod.au.wrg, %mod.au.wbl",
           "  %mod.au.rwy = or i1 %mod.au.strong, %mod.au.white",
           f"  %mod.au.ls = select i1 %mod.au.rwy, float %mod.au.lc{LIGHT_CLASS_RUNWAY}, float %mod.au.lc{LIGHT_CLASS_TAXIWAY}",
           f"  %mod.au.lp = select i1 %mod.au.papi, float %mod.au.lc{LIGHT_CLASS_PAPI}, float %mod.au.ls",
           "  %mod.au.lset = fcmp fast ogt float %mod.au.lp, 0.000000e+00",
           "  %mod.au.lvs = select i1 %mod.au.lset, float %mod.au.lp, float 1.000000e+00"]
    levels_end = len(new)
    smax = "0.000000e+00"
    for p_ in range(len(FOG_POINTS)):
        a = FOG_REGION + p_ * FOG_POINT_BYTES
        new += [f"  %mod.au.v{p_} = call {r_} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.au.u, i32 {a}, "
                "i32 undef, i8 1, i32 4)",
                f"  %mod.au.w{p_} = call {r_} @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle %mod.au.u, i32 {a + 16}, "
                "i32 undef, i8 1, i32 4)",
                f"  %mod.au.s{p_} = extractvalue {r_} %mod.au.v{p_}, 0",
                f"  %mod.au.wf{p_} = extractvalue {r_} %mod.au.w{p_}, 0",
                f"  %mod.au.st{p_} = bitcast float %mod.au.wf{p_} to i32",
                f"  %mod.au.wb{p_} = and i32 %mod.au.st{p_}, 65536",
                f"  %mod.au.wr{p_} = icmp ne i32 %mod.au.wb{p_}, 0",
                f"  %mod.au.at{p_} = and i32 %mod.au.st{p_}, 65535",
                f"  %mod.au.ag{p_} = sub i32 %mod.au.frame, %mod.au.at{p_}",
                f"  %mod.au.am{p_} = and i32 %mod.au.ag{p_}, 65535",
                f"  %mod.au.fr{p_} = icmp ule i32 %mod.au.am{p_}, {FOG_FRESH_FRAMES}",
                f"  %mod.au.fs{p_} = and i1 %mod.au.wr{p_}, %mod.au.fr{p_}",
                f"  %mod.au.sv{p_} = select i1 %mod.au.fs{p_}, float %mod.au.s{p_}, float 0.000000e+00",
                f"  %mod.au.sm{p_} = call float @dx.op.binary.f32(i32 35, float {smax}, float %mod.au.sv{p_})"]
        smax = f"%mod.au.sm{p_}"
    # the radius the aureole needs: where it falls under AUREOLE_FLOOR, by the pixel shader's own formula with the
    # light's strongest colour and the core's true size (0.15 m: the sim's EnergyConservation, AUREOLE_CORE x its
    # area, makes up for the least pixel size), the window's fade before it
    d = "%mod.au.d"
    new += [f"  {d} = call float @dx.op.unary.f32(i32 24, float {d2[0]})",
            f"  %mod.au.tau = fmul fast float {smax}, {d}",
            f"  %mod.au.k0 = extractvalue {r_} %mod.au.pr, 0",
            "  %mod.au.k = call float @dx.op.binary.f32(i32 35, float %mod.au.k0, float 0.000000e+00)",
            f"  %mod.au.wa = extractvalue {r_} %mod.au.pr, 1",
            f"  %mod.au.wb = call float @dx.op.binary.f32(i32 35, float %mod.au.wa, float {f32(1e-4)})",
            f"  %mod.au.fa = extractvalue {r_} %mod.au.pr, 3",
            "  %mod.au.f = call float @dx.op.unary.f32(i32 7, float %mod.au.fa)",
            "  %mod.au.nf1 = fsub fast float 1.000000e+00, %mod.au.f",
            "  %mod.au.e1a = fmul fast float %mod.au.tau, %mod.au.nf1",
            f"  %mod.au.e1b = fmul fast float %mod.au.e1a, {f32(-1.4426950408889634)}",  # (DXIL's Exp is 2^x)
            "  %mod.au.e1 = call float @dx.op.unary.f32(i32 21, float %mod.au.e1b)",
            f"  %mod.au.e0b = fmul fast float %mod.au.tau, {f32(-1.4426950408889634)}",
            "  %mod.au.e0 = call float @dx.op.unary.f32(i32 21, float %mod.au.e0b)",
            "  %mod.au.ra = fsub fast float %mod.au.e1, %mod.au.e0",
            "  %mod.au.ratio = call float @dx.op.binary.f32(i32 35, float %mod.au.ra, float 0.000000e+00)",
            f"  %mod.au.l0 = call float @dx.op.binary.f32(i32 35, float {colour[1]}, float {colour[2]})",
            f"  %mod.au.lum0 = call float @dx.op.binary.f32(i32 35, float {colour[0]}, float %mod.au.l0)",
            "  %mod.au.lum = fmul fast float %mod.au.lum0, %mod.au.lvs",
            f"  %mod.au.g = call {t_} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {glob}, i32 86)",
            f"  %mod.au.g86 = extractvalue {t_} %mod.au.g, 0",
            "  %mod.au.t1 = fadd fast float %mod.au.tau, 1.000000e+00",
            "  %mod.au.ww = fmul fast float %mod.au.wb, %mod.au.wb",
            "  %mod.au.wq = fmul fast float %mod.au.ww, %mod.au.t1",
            "  %mod.au.p0 = fmul fast float %mod.au.lum, %mod.au.g86",
            "  %mod.au.p1 = fmul fast float %mod.au.k, %mod.au.ratio",
            "  %mod.au.p2 = fmul fast float %mod.au.p0, %mod.au.p1",
            f"  %mod.au.p3 = fmul fast float %mod.au.p2, {f32(AUREOLE_CORE * AUREOLE_CORE_M ** 2 / 8.0 / AUREOLE_FLOOR)}",
            f"  %mod.au.dm = call float @dx.op.binary.f32(i32 35, float {d2[0]}, float 1.000000e+00)",
            "  %mod.au.dw = fmul fast float %mod.au.dm, %mod.au.wq",
            "  %mod.au.x = fdiv fast float %mod.au.p3, %mod.au.dw",
            f"  %mod.au.xm = call float @dx.op.binary.f32(i32 35, float %mod.au.x, float {f32(1e-20)})",
            "  %mod.au.xl = call float @dx.op.unary.f32(i32 23, float %mod.au.xm)",
            f"  %mod.au.xs = fmul fast float %mod.au.xl, {f32(2.0 / 3.0)}",
            "  %mod.au.y = call float @dx.op.unary.f32(i32 21, float %mod.au.xs)",
            "  %mod.au.y1 = fadd fast float %mod.au.y, -1.000000e+00",
            "  %mod.au.y0 = call float @dx.op.binary.f32(i32 35, float %mod.au.y1, float 0.000000e+00)",
            "  %mod.au.th2 = fmul fast float %mod.au.y0, %mod.au.wq",
            "  %mod.au.th = call float @dx.op.unary.f32(i32 24, float %mod.au.th2)",
            "  %mod.au.rn0 = fmul fast float %mod.au.d, %mod.au.th",
            f"  %mod.au.rn = fmul fast float %mod.au.rn0, {f32(1.0 / (1.0 - AUREOLE_EDGE))}",
            f"  %mod.au.nd = fsub fast float {f32(AUREOLE_FAR_M)}, {d}",
            f"  %mod.au.nf = fmul fast float %mod.au.nd, {f32(1.0 / AUREOLE_FAR_FADE_M)}",
            "  %mod.au.near = call float @dx.op.unary.f32(i32 7, float %mod.au.nf)",
            "  %mod.au.rc = call float @dx.op.binary.f32(i32 35, float %mod.au.reach, float 0.000000e+00)",
            "  %mod.au.q1 = fmul fast float %mod.au.d, %mod.au.rc",
            "  %mod.au.q2 = fmul fast float %mod.au.q1, %mod.au.near",
            "  %mod.au.q3 = call float @dx.op.binary.f32(i32 36, float %mod.au.rn, float %mod.au.q2)",
            "  %mod.au.wide = call float @dx.op.binary.f32(i32 35, float %mod.au.r0, float %mod.au.q3)",
            "  br label %mod.au.join", "",
            "mod.au.join:",
            f"  {name} = phi float [ %mod.au.wide, %mod.au.go ], [ %mod.au.r0, %{label} ]",
            f"  %mod.au.lv = phi float [ %mod.au.lvs, %mod.au.go ], [ 1.000000e+00, %{label} ]"]
    if not aureole:  # the levels alone: no aureole's settings, no fog, the sim's radius
        own = ("  %mod.au.pr = ", "  %mod.au.reach = ", "  %mod.au.frame = ")
        need(sum(l.startswith(own) for l in new[:levels_end]) == 3, "the levels' lines aren't as expected")
        new = [l for l in new[:levels_end] if not l.startswith(own)] + [
            "  br label %mod.au.join", "",
            "mod.au.join:",
            f"  {name} = phi float [ %mod.au.r0, %mod.au.go ], [ %mod.au.r0, %{label} ]",
            f"  %mod.au.lv = phi float [ %mod.au.lvs, %mod.au.go ], [ 1.000000e+00, %{label} ]"]
    rest = [re.sub(rf", %{label} \]", ", %mod.au.join ]", l) if " = phi " in l else l for l in lines[i + 1:]]
    # the sprite's colour (the output Color's r g b) times the level
    sig = re.search(r"; Output signature:.*?\n;\s*\n(.*?)\n;\s*\n", text, re.S)
    need(sig, "no output signature")
    col = [int(m[1]) for l in sig[1].split("\n") if (m := re.match(r"; Color\s+0\s+xyzw\s+(\d+)\s+NONE\s+float", l))]
    need(len(col) == 1, f"{len(col)} Color outputs")
    done = 0
    for j, l in enumerate(rest):
        m = re.match(rf"(\s+call void @dx\.op\.storeOutput\.f32\(i32 5, i32 {col[0]}, i32 0, i8 ([012]), float )([^)]+)(\).*)", l)
        if m:
            rest[j] = f"  %mod.au.oc{m[2]} = fmul fast float {m[3]}, %mod.au.lv\n{m[1]}%mod.au.oc{m[2]}{m[4]}"
            done += 1
    need(done == 3, f"{done} stores of the colour")
    return "\n".join(lines[:i] + new + rest)


def patch_light_points(text: str, capture: bool = True) -> tuple[str, str]:
    """vh_billboard_lights, vh_macro_lights (developers): on capture every light's record and outputs to the debug
    buffer (LIGHT_POINT_REGION), from its first vertex; nothing else changes.
    capture = False (the release's, the airport list's variants only): the lights' levels alone (widen_light_quads
    without the aureole), for the app's Airport light brightness."""
    need(re.search(r'^!\d+ = !\{!"vs", i32 6, i32 \d+\}$', text, re.M), "not a vertex shader")
    if not capture:
        need(f"i32 524, i32 {LIGHT_AIRPORT_STRIDE} }}" in text and not re.search(r"^; SV_InstanceID ", text, re.M),
             "not the airport list's vertex shader")
        return finish(Ir(widen_light_quads(text, aureole=False)), debug_uav=True), \
            f"the airport lights' levels by class (at {LIGHT_LEVEL:#x})"
    widened = False
    if f"i32 524, i32 {LIGHT_AIRPORT_STRIDE} }}" in text and not re.search(r"^; SV_InstanceID ", text, re.M):
        text, widened = widen_light_quads(text), True
    ir = Ir(text)
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    need(len(rets) == 1, f"{len(rets)} returns")
    pos = re.findall(rf"^\s+({V}) = call %dx\.types\.ResRet\.f32 @dx\.op\.rawBufferLoad\.f32\(i32 139, %dx\.types\.Handle "
                     rf"({V}), i32 ({V}), i32 0, i8 7, i32 4\)", text, re.M)
    need(len(pos) == 1, f"{len(pos)} float3 loads at a record's start")
    position, handle, index = pos[0]
    place, turn, comps = light_point_place(text, position)
    stride = re.search(rf"^\s+{re.escape(handle)} = call %dx\.types\.Handle @dx\.op\.annotateHandle\(i32 216, "
                       rf"%dx\.types\.Handle {V}, %dx\.types\.ResourceProperties \{{ i32 524, i32 (\d+) \}}\)", text, re.M)
    need(stride, f"{handle}: not a StructuredBuffer")
    stride = int(stride[1])
    need(stride % 4 == 0 and stride // 4 <= LIGHT_POINT_RAW_WORDS, f"a record of {stride} bytes")
    add = re.search(rf"^\s+{re.escape(index)} = add i32 ({V}), ({V})$", text, re.M)
    need(add, f"{index}: not base + vertex / 4")
    vid = None
    for quad in add.groups():
        m = re.search(rf"^\s+{re.escape(quad)} = lshr i32 ({V}), 2$", text, re.M)
        if m and re.search(rf"^\s+{re.escape(m[1])} = call i32 @dx\.op\.loadInput\.i32\(i32 4, i32 0, i32 0, i8 0, "
                           r"i32 undef\)", text, re.M):
            vid = m[1]
    need(vid, f"{index}: no SV_VertexID / 4")
    need("@dx.op.rawBufferLoad.i32(" in text, "no rawBufferLoad.i32 declaration")
    outs = light_point_outputs(text)
    macro = bool(re.search(r"^; SV_InstanceID ", text, re.M))
    airport = stride == LIGHT_AIRPORT_STRIDE and not macro
    lamp = stride == LIGHT_LAMP_STRIDE and macro
    lines = capture_flag_lines("pt", LIGHT_POINT_BITS) + [
        f"  %mod.pt.v3 = and i32 {vid}, 3",
        "  %mod.pt.v0 = icmp eq i32 %mod.pt.v3, 0"]
    if airport or lamp:  # (also on the add-on's read)
        lines += [f"  %mod.pt.rb = and i32 %mod.pt.flags, {64 | LIGHT_READ_BIT}",
                  f"  %mod.pt.rd = icmp eq i32 %mod.pt.rb, {64 | LIGHT_READ_BIT}",
                  "  %mod.pt.any = or i1 %mod.pt.on, %mod.pt.rd",
                  "  %mod.pt.go = and i1 %mod.pt.any, %mod.pt.v0"]
    else:
        lines.append("  %mod.pt.go = and i1 %mod.pt.on, %mod.pt.v0")
    after = "%mod.pt.j" if airport else "%mod.pt.end"
    lines += [
        f"  br i1 %mod.pt.go, label %mod.pt.dump, label {after}",
        "",
        "mod.pt.dump:",
        *capture_uav_lines("pt"),
        f"  %mod.pt.slot = call i32 @dx.op.atomicBinOp.i32(i32 78, %dx.types.Handle %mod.pt.u, i32 0, "
        f"i32 {LIGHT_POINT_REGION + 4}, i32 undef, i32 undef, i32 1)",
        f"  %mod.pt.s = urem i32 %mod.pt.slot, {LIGHT_POINT_SLOTS}",
        "  %mod.pt.s1 = add i32 %mod.pt.s, 1",
        f"  %mod.pt.a0 = mul i32 %mod.pt.s1, {LIGHT_POINT_BYTES}",
        f"  %mod.pt.a = add i32 %mod.pt.a0, {LIGHT_POINT_REGION}",
    ]
    lines.append("  %mod.pt.frame = lshr i32 %mod.pt.flags, 16")
    words = ["%mod.pt.stamp", "%mod.pt.slot", index, "%mod.pt.frame",
             str(stride | len(outs) << 8 | (1 << 16 if macro else 0) | LIGHT_POINT_TURN_BIT)]
    for k in range(0, stride, 16):
        n = min(4, (stride - k) // 4)
        lines.append(f"  %mod.pt.raw{k} = call %dx.types.ResRet.i32 @dx.op.rawBufferLoad.i32(i32 139, %dx.types.Handle "
                     f"{handle}, i32 {index}, i32 {k}, i8 {(1 << n) - 1}, i32 4)")
        for c in range(n):
            lines.append(f"  %mod.pt.raw{k}.{c} = extractvalue %dx.types.ResRet.i32 %mod.pt.raw{k}, {c}")
            words.append(f"%mod.pt.raw{k}.{c}")
    words += ["0"] * (5 + LIGHT_POINT_RAW_WORDS - len(words))
    for k, (_, _, _, ty, value) in enumerate(outs[:LIGHT_POINT_OUT_WORDS]):
        if ty == "f32":
            lines.append(f"  %mod.pt.o{k} = bitcast float {value} to i32")
            words.append(f"%mod.pt.o{k}")
        else:
            words.append(value)
    for k, value in enumerate(turn):
        lines.append(f"  %mod.pt.t{k} = bitcast float {value} to i32")
        words.append(f"%mod.pt.t{k}")
    words += ["0"] * (LIGHT_POINT_BYTES // 4 - 3 - len(words))
    for k, value in enumerate(place):
        lines.append(f"  %mod.pt.p{k} = bitcast float {value} to i32")
        words.append(f"%mod.pt.p{k}")
    store_words("%mod.pt.u", "%mod.pt.a", words, lines, "pt.")
    lines += [f"  br label {after}", ""]
    if airport:  # the glow map's anchor: its place, every frame
        lines += ["mod.pt.j:",
                  f"  %mod.pt.gb = and i32 %mod.pt.flags, {64 | GROUND_GLOW_BIT}",
                  f"  %mod.pt.gq = icmp eq i32 %mod.pt.gb, {64 | GROUND_GLOW_BIT}",
                  "  %mod.pt.ag = and i1 %mod.pt.gq, %mod.pt.v0",
                  "  br i1 %mod.pt.ag, label %mod.pt.an, label %mod.pt.end", "",
                  "mod.pt.an:", *capture_uav_lines("pa"),
                  f"  %mod.pa.key = call %dx.types.ResRet.i32 @dx.op.rawBufferLoad.i32(i32 139, %dx.types.Handle "
                  f"%mod.pa.u, i32 {GLOW_REGION + 16}, i32 undef, i8 15, i32 4)"]
        # (the key: the record's position, and a fourth word 0. Not the turn: its last bits change as the camera
        # moves, the sim's frame turns with the place on the globe, and the anchor was lost for seconds)
        mine = [f"%mod.pa.c{c}" for c in range(3)] + ["0"]
        lines += [f"  %mod.pa.c{c} = bitcast float {comps[c]} to i32" for c in range(3)]
        for c in range(4):
            lines += [f"  %mod.pa.k{c} = extractvalue %dx.types.ResRet.i32 %mod.pa.key, {c}",
                      f"  %mod.pa.e{c} = icmp eq i32 %mod.pa.k{c}, {mine[c]}"]
        lines += ["  %mod.pa.e01 = and i1 %mod.pa.e0, %mod.pa.e1", "  %mod.pa.e23 = and i1 %mod.pa.e2, %mod.pa.e3",
                  "  %mod.pa.is = and i1 %mod.pa.e01, %mod.pa.e23",
                  "  br i1 %mod.pa.is, label %mod.pt.as, label %mod.pt.end", "",
                  "mod.pt.as:",
                  f"  %mod.pa.hd = call %dx.types.ResRet.i32 @dx.op.rawBufferLoad.i32(i32 139, %dx.types.Handle "
                  f"%mod.pa.u, i32 {GLOW_REGION}, i32 undef, i8 3, i32 4)",
                  "  %mod.pa.serial = extractvalue %dx.types.ResRet.i32 %mod.pa.hd, 1",
                  "  %mod.pa.s16 = shl i32 %mod.pa.serial, 16",
                  "  %mod.pa.f16 = lshr i32 %mod.pt.flags, 16",
                  "  %mod.pa.mark = or i32 %mod.pa.s16, %mod.pa.f16"]
        lines += [f"  %mod.pa.p{c} = bitcast float {place[c]} to i32" for c in range(3)]
        store_words("%mod.pa.u", str(LIGHT_ANCHOR), [f"%mod.pa.p{c}" for c in range(3)] + ["%mod.pa.mark"], lines, "pa.")
        lines += ["  br label %mod.pt.end", ""]
    ir.lines[rets[0]:rets[0] + 1] = lines + ["mod.pt.end:", "  ret void"]
    ir.reindex()
    return finish(ir, debug_uav=True), (f"on capture the light points at {LIGHT_POINT_REGION:#x} (records of {stride} "
                                        f"bytes, {len(outs)} outputs{', macro lights' if macro else ''}"
                                        f"{', also on the read' if lamp else ''})"
                                        f"{'; the quads widened in fog (aureoles)' if widened else ''}")


# ---- Aircraft lights in cloud, the mod's own (started over on 24 Nov 2026: notes/aircraft-lights.md, "Start over"
# and "Step 3"). One switch, C39 (the add-on sets the bits below while it's on, and skips the sim's own beams):
#   1. the lamps' copy: every frame the first thread of cs_ApplyLights copies the sim's exterior lights (bit 24 of a
#      light's flags) within LAMP_SELECT_M of the camera, up to LAMP_MAX in the list's order, to LAMP_REGION (compute
#      DebugCapture LAMPS_ON_BIT, with the 20 MB buffer):
#        +0   uint4 (stamp (frame & 0xFFFF) | 0x10000, the count, the beams' narrowing N (float, LAMP_BEAM_FLOAT; for
#             the captures), the glow's strength (float, LAMP_GLOW_FLOAT))
#        +16  per lamp 3 float4: (its position from the camera (m), its range R (m)), (its axis: from where it shines
#             toward the lamp, the cone's z), (its colour times intensity, the cone's w); a spot's cone is
#             sat(dot(axis, toward the lamp) z + w)^3, a point light's z = 0, w = 1. One record more after LAMP_MAX:
#             where the lights not taken are written (no branch in the copy).
#      cs_ApplyLights runs after the clouds' merge in the frame, so the merge reads the last frame's copy.
#   2. the fog profile (apply_cloud_fog_profile): the cloud renderer's optical depth along the view at FOG_PROFILE_D
#      from the camera, on a grid over the screen;
#   3. the light (patch_lamp_merge): in the clouds' merge, per pixel, each lamp's light scattered by that fog up to
#      the scene's depth, at the render's full resolution (graphics DebugCapture OWN_LIGHTS_BIT).
LIGHT_REGS = 20  # a light in the list (ShaderOmni_Z): 20 registers
LIGHT_MAX = 192
LIGHT_COUNT_REG = 4032  # the count, .x
# ... (28 Nov, for every light of every aircraft: the sim's own beam shader, ph_deferred_omni_volumetric_spot and
# _disk (one code), read again; notes/aircraft-lights.md "Every light") the copy is now of every light the mod can
# stand in for, the candidates: exterior, within LAMP_FADE_M[1] of the camera, not an ortho light (flag 8 without 64,
# 4 or 2: a parallel beam in a proxy volume the list doesn't describe), not one without falloff (flag 0x4000), its
# distance scale r2.w 1, not a fill (LAMP_FILL_LUX, 1 Dec) (emit_lamp_taken: the sim's beam shaders use the same
# rule, patch_beam_own, so each light has one beam, the sim's or ours); up to LIGHT_MAX, all of the list, at
# LAMP_RAW_REGION:
#   +0   uint (stamp (frame & 0xFFFF) | 0x10000, written last), uint count, float N (the beams' narrowing,
#        LAMP_BEAM_FLOAT), float the glow's strength (LAMP_GLOW_FLOAT), float the texture's strength
#        (LAMP_TEX_FLOAT), 3 spare
#   +32  per candidate 4 float4: (its position from the camera (m), its range R (m)), (its axis: from where it shines
#        toward the lamp, the cone's z), (its colour times intensity times its share, the cone's w), (a disk's apex
#        offset (m), the falloff's constant c, the source's radius r (m), 1 for a disk: the half space in front of
#        it). The cone sat(dot(axis, toward the apex) z + w)^3, the apex the lamp's place, a disk's that many
#        metres behind it along the axis (the sim: min(r6.x r3.x, LAMP_DISK_OFFSET_MAX)); a point light's z = 0,
#        w = 1 (flag 64, or none of 4 and 2). The falloff 1 / (t^2 + c), t = max(d - r, 0): c 1 with flag 0x100000,
#        else max(r, 0.01)^2 / 2 (at least LAMP_FALL_MIN: the view through a lamp is 1 / h bright). The share: 1
#        within LAMP_FADE_M[0], smoothly to 0 at LAMP_FADE_M[1], where the sim's own beam takes over (its shader
#        draws the rest: no light's beam vanishes or doubles at a distance).
#        One record more after LIGHT_MAX: where the lights not taken are written (no branch in the copy).
# The tracer (shaders/src/lamp_shadows.hlsl, LAMP_SHADOW_*) picks the LAMP_MAX most important of them every frame
# (LAMP_IMPORTANCE_M: max colour / (d^2 + LAMP_IMPORTANCE_M^2), how bright the fog about the lamp is from the
# camera; each times sat((importance / the first one left out's - 1) / LAMP_RANK_FADE): a lamp fades in and out
# of the selection) and writes the lamps the merge reads, LAMP_REGION:
#   +0   uint stamp ((frame & 0xFFFF) | LAMP_STAMP_BIT), uint count, float the glow's strength, float the texture's
#        strength now (LAMP_TEX_*)
#   +16  float3 the texture's offset (texels, LAMP_TEX_*), float the fog's extinction at the camera (FOG_REGION's
#        record, FOG_NEAR_FILL_M)
#   +32  uint the texture's volume written (LAMP_TEX_MAGIC); +36 uint the tracer's cache half (LAMP_CACHE_HALF_MAGIC);
#        6 spare
#   +64  per lamp 5 float4: the candidate's 4, then (a spot's or disk's free length along its axis (m; 1e9: free)
#        or how much of a point light the camera sees (0-1), the glow's power factor (its cone's solid angle times
#        LAMP_GLOW / (LAMP_GLOW_SAMPLES 16 pi^2); 0 under LAMP_GLOW_CUT of the strongest lamp's power), its shadow
#        map's byte address (uint), 0). In the order of their importance, the brightest first (LAMP_CULL).
LAMP_RAW_REGION = 0x1241000
LAMP_RAW_HEADER = 32
LAMP_RAW_RECORD = 64
LAMP_RAW_BYTES = LAMP_RAW_HEADER + (LIGHT_MAX + 1) * LAMP_RAW_RECORD
LAMP_REGION = 0x1260000
LAMP_MAX = 32
LAMP_RECORD = 80
LAMP_HEADER = 64
LAMP_BYTES = LAMP_HEADER + LAMP_MAX * LAMP_RECORD
LAMP_FADE_M = (250.0, 300.0)
LAMP_SELECT_M = LAMP_FADE_M[1]
LAMP_EXTERIOR = 1 << 24
LAMP_FALL_MIN = 0.01
LAMP_DISK_OFFSET_MAX = 4.0
LAMP_SCALE_TOL = 1e-3
# A light still brighter than this at its range (max colour / R^2 > LAMP_FILL_LUX, lux) is a fill, not a lamp: the
# mod doesn't stand in for it (emit_lamp_taken), the sim draws it as stock. (1 Dec: the Fenix's landing and wing
# lights come with fills that light the nacelles and the wing, spots of 63,000-188,000 cd cut at 4-8 m with a 1 deg
# edge, Volumetric=0 in their effect files: the sim draws no beam for them, the mod drew hard, bright cones aimed at
# the engines. The light list doesn't carry the volumetric factor, and the sim draws beams for a few lights only, so
# it can't tell. In 158 captured lists (737, Fenix and others) every other exterior light ends at 102 lux or less,
# the Fenix's beacon at 78, its fills at 243-5,400.)
LAMP_FILL_LUX = 150.0
LAMP_IMPORTANCE_M = 10.0
LAMP_RANK_FADE = 0.5
# The lamps' table's stamp carries this bit, not the candidates' 0x10000 (28 Nov: its layout changed; a merge and a
# tracer of different builds, as after a reload of the compute shaders alone in a running sim, each read the
# other's table as not written: no light, not a misread one). (30 Nov: 0x40000, the maps in their lamps' frames,
# LAMP_FRAME_*; 0x20000 from 28 Nov until then: the same records, the maps in the world's axes.) (1 Dec: 0x80000, the
# maps on the beams' axes and soft, LAMP_SHADOW_*; their texels and the frames' radius differ.)
LAMP_STAMP_BIT = 0x80000
LAMP_STAMP_30NOV = 0x40000
LAMP_STAMP_28NOV = 0x20000
assert TOWER_REGION + 8 * TYPES_N * TYPES_N <= LAMP_RAW_REGION and LAMP_RAW_REGION + LAMP_RAW_BYTES <= LIGHT_LIST_REGION
LAMPS_ON_BIT = 1 << 10  # compute DebugCapture: the switch (the copy, the fog profile)
# The beams narrowed in the fog (25 Nov, the user's photo of an airliner's landing lights in fog: narrow shafts, the fog
# between them dark; the sim's cones are for lighting the ground: the Fenix's landing light is full to 10 deg, half at
# 33, ends at 75): the copy divides each spot's angles by C41 (the add-on's tunable, 1 = the aircraft's own cone; the
# add-on writes its square N into CloudParams float LAMP_BEAM_FLOAT, a spare one after the cloud constants, 0 read as
# 1). In the cone's cos domain 1 - cos scales by N: cone(1 - N (1 - cos)) = sat(cos N z + w + (1 - N) z)^3, so the
# record's z and w become N z and w + (1 - N) z; the beam, its bounced light and its glow (the cone's solid angle)
# follow: the narrowed cone is the lamp, in its power too (26 Nov: the glow from the aircraft's own cone, 16 times the
# narrowed one's power at C41 = 4, lit the whole cloud at 10 m visibility; a real landing light's spill is faint).
# Point lights unchanged.
LAMP_BEAM_FLOAT = 159
# The glow's strength: C42 times LAMP_GLOW (1: as Monte Carlo has it, LAMP_GLOW_*), to tune by eye; the add-on writes
# it into CloudParams float LAMP_GLOW_FLOAT, the copy into the lamps' header word 3 for the merge. It scales with the
# cloud's density (thin fog: a faint glow, dense cloud: bright). (25 Nov, 8, for the cockpit's soft glow at 40 m
# visibility; at 10 m the whole cloud lit up, ten times Monte Carlo's light, 26 Nov.)
LAMP_GLOW_FLOAT = 158
# The texture's strength (LAMP_TEX_*: the cloud's wisps in the beams, 28 Nov): C44, the add-on writes it into CloudParams
# float LAMP_TEX_FLOAT (0: none, an add-on without it), the copy passes it on.
LAMP_TEX_FLOAT = 161
OWN_LIGHTS_BIT = 1 << 14  # graphics DebugCapture: the same (the merge's light)
LAMP_FRESH_FRAMES = 12  # (presents, as FOG_FRESH_FRAMES: frame generation)


def emit_lamp_taken(em: Emitter, flags: str, r2w: str, d2: str, colour: list, rng: str) -> dict:
    """Whether the mod stands in for a light of the sim's list (its flags, i32; its distance scale r2.w; its squared
    distance from the camera; its colour times intensity r2.xyz; its range r3.y): exterior, within LAMP_FADE_M[1], a
    kind the merge models (not ortho, not without falloff, scale 1), not a fill (at its range at most LAMP_FILL_LUX).
    Returns the i1s take, cone (a spot's or a disk's cone), disk, fall1 (flag 0x100000) and the floats sim (the sim's
    own beam's share, 0 within LAMP_FADE_M[0], smoothly 1 at LAMP_FADE_M[1]; meaningful where exterior and modelled)
    and own (1 - sim)."""
    def bit(mask):
        return em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {mask}')}, 0")
    ext, fpoint, fdisk, fspot, fortho = bit(LAMP_EXTERIOR), bit(64), bit(4), bit(2), bit(8)
    nofall, fall1 = bit(0x4000), bit(0x100000)
    npoint = em.new(f"xor i1 {fpoint}, true")
    ds = em.new(f"or i1 {fdisk}, {fspot}")
    cone = em.new(f"and i1 {npoint}, {ds}")
    disk = em.new(f"and i1 {npoint}, {fdisk}")
    nds = em.new(f"xor i1 {ds}, true")
    ortho = em.new(f"and i1 {em.new(f'and i1 {npoint}, {nds}')}, {fortho}")
    unmodelled = em.new(f"or i1 {ortho}, {nofall}")
    scale_ok = em.cmp("ole", em.unary(6, em.sub(r2w, 1.0)), LAMP_SCALE_TOL)  # FAbs
    fill = em.cmp("ogt", em.max(em.max(colour[0], colour[1]), colour[2]), em.mul(em.mul(rng, rng), LAMP_FILL_LUX))
    lamp = em.new(f"and i1 {scale_ok}, {em.new(f'xor i1 {fill}, true')}")
    modelled = em.new(f"and i1 {em.new(f'xor i1 {unmodelled}, true')}, {lamp}")
    ours = em.new(f"and i1 {ext}, {modelled}")
    near = em.cmp("olt", d2, LAMP_FADE_M[1] ** 2)
    take = em.new(f"and i1 {ours}, {near}")
    t = em.sat(em.mul(em.sub(em.sqrt(d2), LAMP_FADE_M[0]), 1.0 / (LAMP_FADE_M[1] - LAMP_FADE_M[0])))
    sim = em.mul(em.mul(t, t), em.mad(t, -2.0, 3.0))
    return {"take": take, "ours": ours, "cone": cone, "disk": disk, "fall1": fall1, "sim": sim, "own": em.sub(1.0, sim)}


def light_list_lamp_lines(tid: dict, lists: list, glob: str) -> list[str]:
    """The candidates' copy (LAMP_RAW_REGION) by the dispatch's first thread, a loop over the light list; ends in
    its block mod.lp.end. The header last: the stamp (the frame | 0x10000), the count, the settings."""
    t = "%dx.types.CBufRet.f32"
    lst = lists[0]
    lines = [
        f"  %mod.lp.r0 = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle %mod.ah, i32 0)",
        f"  %mod.lp.f0 = extractvalue {t} %mod.lp.r0, 0",
        "  %mod.lp.flags = bitcast float %mod.lp.f0 to i32",
        f"  %mod.lp.bb = and i32 %mod.lp.flags, {DEBUG_BUFFER_TYPES}",
        "  %mod.lp.bound = icmp ne i32 %mod.lp.bb, 0",
        f"  %mod.lp.sb = and i32 %mod.lp.flags, {LAMPS_ON_BIT}",
        "  %mod.lp.sw = icmp ne i32 %mod.lp.sb, 0",
        "  %mod.lp.frame = lshr i32 %mod.lp.flags, 16",
        f"  %mod.lp.tx = icmp eq i32 {tid[0]}, 0",
        f"  %mod.lp.ty = icmp eq i32 {tid[1]}, 0",
        "  %mod.lp.t0 = and i1 %mod.lp.tx, %mod.lp.ty",
        "  %mod.lp.go = and i1 %mod.lp.bound, %mod.lp.t0",
        "  br i1 %mod.lp.go, label %mod.lp.pre, label %mod.lp.end",
        "",
        "mod.lp.pre:",
        *capture_uav_lines("lp"),
        f"  %mod.lp.cr = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {lst}, i32 {LIGHT_COUNT_REG})",
        f"  %mod.lp.cf = extractvalue {t} %mod.lp.cr, 0",
        "  %mod.lp.cn0 = bitcast float %mod.lp.cf to i32",
        f"  %mod.lp.cbig = icmp ugt i32 %mod.lp.cn0, {LIGHT_MAX}",
        f"  %mod.lp.cn1 = select i1 %mod.lp.cbig, i32 {LIGHT_MAX}, i32 %mod.lp.cn0",
        "  %mod.lp.cn = select i1 %mod.lp.sw, i32 %mod.lp.cn1, i32 0",
        f"  %mod.lp.cam = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {glob}, i32 132)",
        f"  %mod.lp.bf = extractvalue {t} %mod.cr{LAMP_BEAM_FLOAT // 4}, {LAMP_BEAM_FLOAT % 4}",
        f"  %mod.lp.gf = extractvalue {t} %mod.cr{LAMP_GLOW_FLOAT // 4}, {LAMP_GLOW_FLOAT % 4}",
        f"  %mod.lp.tf = extractvalue {t} %mod.cr{LAMP_TEX_FLOAT // 4}, {LAMP_TEX_FLOAT % 4}",
        "  %mod.lp.gk = call float @dx.op.binary.f32(i32 35, float %mod.lp.gf, float 0.000000e+00)",
        "  %mod.lp.bn = call float @dx.op.binary.f32(i32 35, float %mod.lp.bf, float 1.000000e+00)",
        "  %mod.lp.tk1 = call float @dx.op.binary.f32(i32 35, float %mod.lp.tf, float 0.000000e+00)",
        f"  %mod.lp.tk0 = call float @dx.op.binary.f32(i32 36, float %mod.lp.tk1, float {f32(LAMP_TEX_MAX)})",
        *[f"  %mod.lp.c{k} = extractvalue {t} %mod.lp.cam, {k}" for k in range(3)],
        "  %mod.lp.any = icmp ne i32 %mod.lp.cn, 0",
        "  br i1 %mod.lp.any, label %mod.lp.loop, label %mod.lp.done",
        "",
        "mod.lp.loop:",
        "  %mod.lp.i = phi i32 [ 0, %mod.lp.pre ], [ %mod.lp.i1, %mod.lp.loop ]",
        "  %mod.lp.n = phi i32 [ 0, %mod.lp.pre ], [ %mod.lp.n1, %mod.lp.loop ]",
        f"  %mod.lp.b0 = mul i32 %mod.lp.i, {LIGHT_REGS}",
    ]
    for r in (0, 1, 2, 3, 6):
        reg = f"%mod.lp.b{r}"
        if r:
            lines.append(f"  {reg} = add i32 %mod.lp.b0, {r}")
        lines.append(f"  %mod.lp.q{r} = call {t} @dx.op.cbufferLoadLegacy.f32(i32 59, %dx.types.Handle {lst}, i32 {reg})")
        lines += [f"  %mod.lp.q{r}.{k} = extractvalue {t} %mod.lp.q{r}, {k}" for k in range(4)]
    lines += [
        "  %mod.lp.lf = bitcast float %mod.lp.q0.3 to i32",
        *[f"  %mod.lp.x{k} = fsub fast float %mod.lp.q0.{k}, %mod.lp.c{k}" for k in range(3)],
        "  %mod.lp.d2 = call float @dx.op.dot3.f32(i32 55, float %mod.lp.x0, float %mod.lp.x1, float %mod.lp.x2, "
        "float %mod.lp.x0, float %mod.lp.x1, float %mod.lp.x2)",
    ]
    em = Emitter("lp.k.")
    k = emit_lamp_taken(em, "%mod.lp.lf", "%mod.lp.q2.3", "%mod.lp.d2", [f"%mod.lp.q2.{c}" for c in range(3)],
                        "%mod.lp.q3.1")
    # (a spot's or disk's cone, narrowed, LAMP_BEAM_FLOAT: z N, w + (1 - N) z; a point light's z = 0, w = 1)
    z = em.select(k["cone"], "%mod.lp.q3.2", 0.0)
    w = em.select(k["cone"], "%mod.lp.q3.3", 1.0)
    zn = em.mul(z, "%mod.lp.bn")
    wn = em.mad(em.sub(1.0, "%mod.lp.bn"), z, w)
    off = em.select(k["disk"], em.min(em.mul("%mod.lp.q6.0", "%mod.lp.q3.0"), LAMP_DISK_OFFSET_MAX), 0.0)
    rm = em.max("%mod.lp.q3.0", 0.01)
    c = em.select(k["fall1"], 1.0, em.max(em.mul(em.mul(rm, rm), 0.5), LAMP_FALL_MIN))
    hs = em.select(k["disk"], 1.0, 0.0)
    col = [em.mul(f"%mod.lp.q2.{i}", k["own"]) for i in range(3)]
    lines += em.lines + [
        f"  %mod.lp.take = and i1 {k['take']}, {k['take']}",
        f"  %mod.lp.zn = fadd fast float {zn}, 0.000000e+00",
        f"  %mod.lp.wn = fadd fast float {wn}, 0.000000e+00",
        f"  %mod.lp.slot = select i1 %mod.lp.take, i32 %mod.lp.n, i32 {LIGHT_MAX}",
        f"  %mod.lp.a0 = mul i32 %mod.lp.slot, {LAMP_RAW_RECORD}",
        f"  %mod.lp.a = add i32 %mod.lp.a0, {LAMP_RAW_REGION + LAMP_RAW_HEADER}",
        "  %mod.lp.a1 = add i32 %mod.lp.a, 16",
        "  %mod.lp.a2 = add i32 %mod.lp.a, 32",
        "  %mod.lp.a3 = add i32 %mod.lp.a, 48",
    ]
    for addr, comps in (("%mod.lp.a", ["%mod.lp.x0", "%mod.lp.x1", "%mod.lp.x2", "%mod.lp.q3.1"]),
                        ("%mod.lp.a1", ["%mod.lp.q1.0", "%mod.lp.q1.1", "%mod.lp.q1.2", "%mod.lp.zn"]),
                        ("%mod.lp.a2", [col[0], col[1], col[2], "%mod.lp.wn"]),
                        ("%mod.lp.a3", [off, c, "%mod.lp.q3.0", hs])):
        lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.lp.u, i32 {addr}, "
                     "i32 undef, " + ", ".join(f"float {x}" for x in comps) + ", i8 15, i32 4)")
    lines += [
        "  %mod.lp.tk = zext i1 %mod.lp.take to i32",
        "  %mod.lp.n1 = add i32 %mod.lp.n, %mod.lp.tk",
        "  %mod.lp.i1 = add i32 %mod.lp.i, 1",
        "  %mod.lp.more = icmp ult i32 %mod.lp.i1, %mod.lp.cn",
        "  br i1 %mod.lp.more, label %mod.lp.loop, label %mod.lp.done",
        "",
        "mod.lp.done:",
        "  %mod.lp.nf = phi i32 [ 0, %mod.lp.pre ], [ %mod.lp.n1, %mod.lp.loop ]",
        "  %mod.lp.st0 = and i32 %mod.lp.frame, 65535",
        "  %mod.lp.stamp = or i32 %mod.lp.st0, 65536",
    ]
    lines.append("  %mod.lp.bni = bitcast float %mod.lp.bn to i32")
    lines.append("  %mod.lp.gki = bitcast float %mod.lp.gk to i32")
    lines.append("  %mod.lp.tki = bitcast float %mod.lp.tk0 to i32")
    # (the settings first, the stamp and the count last: a reader that finds the stamp changed read a copy in the making)
    store_words("%mod.lp.u", str(LAMP_RAW_REGION + 16), ["%mod.lp.tki", "0", "0", "0"], lines, "lp.hx")
    store_words("%mod.lp.u", str(LAMP_RAW_REGION), ["%mod.lp.stamp", "%mod.lp.nf", "%mod.lp.bni", "%mod.lp.gki"], lines,
                "lp.hw")
    return lines + ["  br label %mod.lp.end", "", "mod.lp.end:"]


def patch_light_list(text: str, capture: bool = False) -> tuple[str, str]:
    """cs_ApplyLights, after the pass's own work (its output unchanged): every frame the lamps' copy
    (light_list_lamp_lines, LAMP_RAW_REGION); with capture (developers: patch_all's developer_args), on capture also
    the whole light list (light_list_capture_lines, LIGHT_LIST_REGION)."""
    ir = Ir(text)
    rets = [i for i, l in enumerate(ir.lines) if l.strip() == "ret void"]
    need(len(rets) == 1, f"{len(rets)} returns")
    tid = {int(c): n for n, c in re.findall(r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([01])\)",
                                             text, re.M)}
    need(sorted(tid) == [0, 1], "no 2D thread id")
    lists = [h for h, (_, size) in ir.cbs.items() if size == 16 * LIGHT_LIST_REGS]
    need(len(lists) == 1, f"{len(lists)} light lists")
    glob = [h for h, (_, size) in ir.cbs.items() if size == 4800]
    need(len(glob) == 1, f"{len(glob)} Global cbuffers")
    lines = light_list_lamp_lines(tid, lists, glob[0])
    if capture:
        lines += light_list_capture_lines(tid, lists)
    ir.lines[rets[0]:rets[0] + 1] = lines + ["  ret void"]
    ir.reindex()
    what = f"the lamps every frame at {LAMP_RAW_REGION:#x}"
    if capture:
        what += f", the light list on capture at {LIGHT_LIST_REGION:#x}"
    return finish(ir, cloud=True, debug_uav=True), what


def loop_block(ir: Ir, at: int, cond: str, carried: dict, body: list[str], more: str, outputs: dict,
               tag: str) -> tuple[list, list]:
    """Splits the block holding line `at` just before it into a loop that runs while cond holds at its start and
    `more` after each pass (guard_block's split, with a back edge): carried {name: (type, initial value, the next
    pass's value from body)} are the loop's phis; outputs {name: (type, the value after the last pass, the value
    if it never ran)} come out of the exit block's phis. Returns the lines to put before line `at` and the edits of
    the phis in the block's successors (its tail, with the terminator, is now the exit block)."""
    head = block_of(ir, at)
    need(head != "%0", f"line {at}: in the entry block")
    k = at
    while not re.match(r"\s+(br|ret|switch) ", ir.lines[k]):
        k += 1
    loop, done = f"%mod.{tag}.loop", f"%mod.{tag}.done"
    lines = [f"  br i1 {cond}, label {loop}, label {done}", "", f"{loop[1:]}:"]
    lines += [f"  {n} = phi {ty} [ {init}, {head} ], [ {nxt}, {loop} ]" for n, (ty, init, nxt) in carried.items()]
    lines += body + [f"  br i1 {more}, label {loop}, label {done}", "", f"{done[1:]}:"]
    lines += [f"  {n} = phi {ty} [ {last}, {loop} ], [ {skip}, {head} ]" for n, (ty, last, skip) in outputs.items()]
    edits = []
    for label in sorted(set(re.findall(r"label (%[\w.]+)", ir.lines[k]))):
        top = [i for i, l in enumerate(ir.lines)
               if re.match(rf"; <label>:{re.escape(label[1:])}\b", l) or l.rstrip() == f"{label[1:]}:"]
        need(len(top) == 1, f"no block {label}")
        i = top[0] + 1
        while re.match(rf"\s+{V} = phi ", ir.lines[i]):
            new = re.sub(rf"\[ ([^\[\]]+?), {re.escape(head)} \]", rf"[ \1, {done} ]", ir.lines[i])
            if new != ir.lines[i]:
                edits.append((i, [new]))
            i += 1
    return lines, edits


def find_cloud_step(ir: Ir) -> dict:
    """ch_volumetric_clouds_render's view march, in the stock IR (the aircraft lights' fog profile): per channel the sum of a sample's
    direct light (sun and moon) and its ambient (sums); the sample's extinction sigma and exp(-sigma dt) (e), its
    step dt and the step's start t (the march's loop phi); the view's transmittance before it as the march applies
    it to near samples (t < 3 km); the view direction (dirs); the march's loop header and the block before it
    (pre); the stock phase's lobes (g_fwd, g_back)."""
    def users(v, op):
        return [n for n, (o, a, b) in ir.binops.items() if o == op and v in (a, b)]

    def other(n, v):
        _, a, b = ir.binops[n]
        return b if a == v else a
    # the step's integration per channel: D = (X - e X) / sigma, X = Y sigma, Y = T_ap S + I_ap, e = exp(...)
    chains = []
    for dv, (o, num, sigma) in ir.binops.items():
        if o != "fdiv" or num not in ir.binops or ir.binops[num][0] != "fsub":
            continue
        x, p_ = ir.binops[num][1:]
        if ir.binops.get(p_, ("",))[0] != "fmul" or x not in ir.binops[p_][1:]:
            continue
        e = other(p_, x)
        if not (e in ir.unary and ir.unary[e][0] == OP_EXP):
            continue
        if ir.binops.get(x, ("",))[0] != "fmul" or sigma not in ir.binops[x][1:]:
            continue
        y = other(x, sigma)
        if ir.binops.get(y, ("",))[0] != "fadd":
            continue
        for v1 in ir.binops[y][1:]:
            if ir.binops.get(v1, ("",))[0] != "fmul":
                continue
            tap = [f for f in ir.binops[v1][1:] if f in ir.defs and PHI.match(ir.lines[ir.defs[f]])]
            if len(tap) == 1:
                chains.append({"int": dv, "sigma": sigma, "e": e, "v1": v1, "tap": tap[0], "S": other(v1, tap[0])})
    need(len(chains) == 3, f"{len(chains)} integrated channels")
    sigmas, es = {c["sigma"] for c in chains}, {c["e"] for c in chains}
    need(len(sigmas) == 1 and len(es) == 1, f"the step's sigma {sorted(sigmas)}, exp {sorted(es)}")
    chains.sort(key=lambda c: ir.defs[c["v1"]])
    # (R, G, B: each channel's light from the sun's illuminance in that channel, Light c1, followed through phis)
    sun_e = light_extracts(ir, light_cbuffer(ir), 1)
    for k, c in enumerate(chains):
        seen, todo, hit = set(), [c["S"]], set()
        while todo and len(seen) < 6000:
            v = todo.pop()
            if v in seen or v not in ir.defs:
                continue
            seen.add(v)
            hit |= {j for j, names in sun_e.items() if v in names}
            todo += re.findall(rf"{V}", re.sub(r"\s+;.*$", "", ir.lines[ir.defs[v]].split(" = ", 1)[1]))
        need(hit == {k}, f"{c['S']}: channel {k}'s light from the sun's channels {sorted(hit)}")
    sigma, e = sigmas.pop(), es.pop()
    leaves, stack = [], [ir.unary[e][1]]
    while stack:
        v = stack.pop()
        if v != sigma and ir.binops.get(v, ("",))[0] == "fmul" and len(leaves) < 4:
            stack += list(ir.binops[v][1:])
        else:
            leaves.append(v)
    rest = [v for v in leaves if v not in (sigma, NEG_LOG2E)]
    need(sorted(leaves) == sorted([sigma, NEG_LOG2E] + rest) and len(rest) == 1 and len(leaves) == 3,
         f"{e}: not exp2(dt sigma -log2 e) ({leaves})")
    dt = rest[0]
    starts = [other(n, dt) for n in users(dt, "fadd") if other(n, dt) in ir.defs
              and PHI.match(ir.lines[ir.defs[other(n, dt)]])]
    need(len(starts) == 1, f"{dt}: {len(starts)} sums with a loop phi (the step's start)")
    t = starts[0]
    m = re.match(rf"\s+{re.escape(t)} = phi float \[ ({V}), ({V}) \], \[ ({V}), ({V}) \]$", ir.lines[ir.defs[t]])
    need(m, f"{t}: not a two-way phi")
    latch = [k for k in (1, 3) if ir.binops.get(m[k], ("",))[0] == "fadd" and set(ir.binops[m[k]][1:]) == {dt, t}]
    need(len(latch) == 1, f"{t}: no latch value t + dt")
    pre = m[4] if latch[0] == 1 else m[2]
    header = block_of(ir, ir.defs[t])
    # the transmittance the march applies to near samples: the phi times the step's result in the branch taken
    # for t < 3 km
    near_blocks = set()
    for line in ir.lines:
        if mm := re.match(rf"\s+br i1 ({V}), label ({V}), label ({V})", line):
            c = mm[1]
            cm = re.match(rf"\s+{re.escape(c)} = fcmp fast olt float {V}, 3\.000000e\+03", ir.lines[ir.defs[c]]) \
                if c in ir.defs else None
            if cm:
                near_blocks.add(mm[2])
    need(near_blocks, "no near/far branch at 3 km")
    ints = [c["int"] for c in chains]
    need(ints, "no integrated step (L (1 - e))")
    fronts = set()
    for i in ints:
        for n in users(i, "fmul"):
            o = other(n, i)
            if o in ir.defs and PHI.match(ir.lines[ir.defs[o]]) and block_of(ir, ir.defs[n]) in near_blocks:
                fronts.add(o)
    need(len(fronts) == 1, f"{len(fronts)} near transmittances")
    ms = find_cloud_ms(ir)
    need(ms["cos"] in ir.dot3, f"{ms['cos']}: the sun-view cos is not a dot3")
    ops = ir.dot3[ms["cos"]]
    light = light_cbuffer(ir)
    sun_dir = {n for g in light_extracts(ir, light, 0).values() for n in g}
    dirs = list(ops[:3]) if set(ops[3:]) <= sun_dir else list(ops[3:])
    need(not set(dirs) & sun_dir, "no view direction in the sun-view cos")
    blends = find_phase_blends(ir)
    return {"chains": chains, "sigma": sigma, "e": e, "dt": dt, "t": t, "T": fronts.pop(), "pre": pre,
            "header": header, "dirs": dirs, "g_fwd": blends[0][3], "g_back": blends[0][4]}


# The fog profile (apply_cloud_fog_profile): on a FOG_PROFILE_N grid over the screen, each cell's line of sight's
# optical depth at FOG_PROFILE_D from the camera, recorded by the one thread whose pixel this frame is nearest the
# cell's centre (within half the threads' spacing: 4 pixels in the interleaved variants, 1 in the others) while the
# switch is on. Per cell FOG_PROFILE_CELL bytes: float4 the optical depths, then uint stamp (frame & 0xFFFF) | 0x10000, the
# distance to the scene's surface along the cell's ray (the march ends there), and the last lit step's extinction
# and the optical depth it reaches at the surface (the fog just before a surface, carried on behind it). The thread
# clears its cell before the march and stores a depth in the step that passes it; steps without cloud aren't lit
# and store nothing, so a depth after clear air reads 0: the reader takes the running maximum (the depth only
# grows), which also covers a march that ended before the depth (out of the cloud layer, or opaque). Depths beyond
# the cell's surface are unknown (the airframe in front, 24 Nov: cells whose ray hit the engine read as clear air,
# the light missing around it in cell-sized blocks): the reader takes them from the neighbouring cells that see past
# it, else carries the fog before the surface on (patch_lamp_merge).
# 160 x 90 (24 Nov; 64 x 36 before, 40 pixels a cell at 1440p: the lit fog ended in cell-sized steps where the cloud
# was patchy, entering and leaving it, captures 1052-1059): the cells need a thread each, so the cloud renderer's
# threads (a quarter of the render resolution each way) at least 160 x 90, a render of 640 x 360 or more.
FOG_PROFILE_REGION = 0xF00000
FOG_PROFILE_N = (160, 90)
FOG_PROFILE_D = (6.0, 20.0, 60.0, 180.0)
FOG_PROFILE_CELL = 32
# The reader's weight of a cell by how far it sees against the pixel's own depth m = min(depth, FOG_PROFILE_D[-1]):
# 1 where the cell's surface is FOG_PROFILE_SEES[1] of m away or more, FOG_PROFILE_SHORT where FOG_PROFILE_SEES[0] or
# less (a ramp between); stale cells (clear) 1. A cell whose ray ends at the airframe knows nothing of the fog behind
# it, and carrying its fog on overstates it where the cloud ends a little beyond (24 Nov, capture 1059: around the
# nose a rectangle of lit fog in the sky next to it, cell by cell); for a pixel on the airframe its own cells count
# fully (all see as far as the pixel: plain bilinear, smooth over the airframe; per depth weights, 24 Nov, made steps
# along the engine's outline, capture 1046). The switch comes where the pixel's depth jumps, at the airframe's edge.
FOG_PROFILE_SEES = (0.5, 0.9)
FOG_PROFILE_SHORT = 0.02
# A cell whose surface is nearer than the march's first lit step (it ends 8-9 m out, captures 1097-1100) knows no fog
# at all: its march had no lit step, so no depth and no extinction before the surface (25 Nov, capture 1100, a cabin
# view of the wing: the lamps' light gone on everything within ~8.5 m, the wing, the ground below the window, in
# cell blocks; in a cockpit view the taxi light's fog before the nose would go too). For the aircraft lights (not the
# forward pass: the sim's own fog has the same gap there, and a fan fogged where its nacelle isn't would show) such a
# cell, surface within FOG_NEAR_FILL_M and no extinction stored, takes the fog at the camera: the fog record's
# (FOG_REGION) mean extinction over its fresh points that see beyond FOG_COCKPIT_M, constant along the view; and the
# merge's cap (the clouds' own opacity at the pixel, which has the same gap) at least that fog to min(s1, FOG_NEAR_FILL_M).
# 30 Nov: none (0). The march's near steps end at the surface since 25 Nov, so a cell with fog before its surface
# has a lit step; one without has no fog to speak of there, or is inside the clear 3 m. And the record's extinction
# is the mean of its lit points only: at a cloud's edge, of the one point that sees cloud, so the airframe within
# 12 m glowed white in the lamps where nothing around it did (the user, the Fenix, screenshot v3k0aRm9Rm).
FOG_NEAR_FILL_M = 0.0
# The aircraft lights read the profile smoothly (25 Nov, captures 1102-1105, the user: in cloud "very coarse"): across
# the screen a cubic B-spline over 4 x 4 cells instead of bilinear over 2 x 2 (a denser part of the cloud was lit in
# cell-sized steps, its edge the cells' staircase), and along the view a monotone cubic through the depths (Fritsch-
# Carlson: each knot's slope the weighted harmonic mean of its segments', 0 where one is flat; the last segment's slope
# beyond), so the extinction is continuous: piecewise linear, it jumped at each knot, and a cloud ending between 20 and
# 60 m ended at 60 m sharply, every sample crossing it a ring about the lamps (1105). Its inverse (where the glow's
# points go) stays piecewise linear. The forward pass keeps the bilinear, linear profile (its fog matches the sim's).
FOG_PROFILE_SMOOTH = True
# Every lit step also writes the optical depth at its end into each depth beyond it (2 Dec, captures 1216-1224, the
# user: at a cloud's edge the lit fog ripped into hard cuts that danced about the aircraft). Until then a depth was
# written only by a lit step that held it: one passed in clear air stayed 0, and the reader carried the depth before
# it on, so a cloud the view entered and left between two depths was lost. Every ray grazing a cloud body's rim
# left it before the next depth, so the lamps lit a body only where the view turned opaque before a depth (the
# march ends at 1 % transmittance: 4.6) or was still inside at it: from clear to fully lit between neighbouring
# cells (1216: optical depth 0.04 next to 4.78, 0.65 deg apart), on lines that moved with the camera's 60 and 180 m
# shells. The cells read as clear beside a body had marched through cloud of its extinction (0.03/m; truly clear
# sky, as above a top in 1217, has no lit step at all).
FOG_PROFILE_AHEAD = True
# The cells resolved for the merge (17 Dec; shaders/src/glow_lattice.hlsl RES_*, the add-on's compute pass after the
# cloud renderer): the reader's work on a cell (stale? the running maximum, the fog carried on behind its surface) is
# the same for every pixel around it, 16 cells a pixel with 2 loads each at full resolution: the largest part of the
# merge's time with the aircraft's lights on and the airport glow on its lattice (captures 1612-1618: 0.42 ms against
# 0.06 without lamps). Done once a cell there, 16 bytes each after a header of FOG_RES_HEADER (word 0: FOG_RES_MAGIC16
# << 16 | the frame it was written in): the depths at the first three FOG_PROFILE_D as floats, then the fourth's and
# the surface's distance's codes, 16 bits each (the logarithm over FOG_RES_TAU / FOG_RES_SURF: 2^low, octaves; steps
# of 0.03 %; a stale cell: clear, its surface the range's end, so it counts fully). What depends on the pixel stays
# with it: the cells' weights by its own depth and the blend. Read only with graphics DebugCapture FOG_RES_BIT (the
# add-on's buffer holds the region) and a header written within LAMP_FRESH_FRAMES; else the cells as before.
FOG_RES_REGION = 0x32C4440
FOG_RES_HEADER = 16
FOG_RES_MAGIC16 = 0x5052
FOG_RES_BIT = 1 << 5
FOG_RES_TAU = (-24.0, 30.0)
FOG_RES_SURF = (-7.0, 24.0)
assert FOG_NEAR_FILL_M == 0.0  # (the resolved cells have no fill)
assert CLOUD_GEN_REGION + CG_END <= FOG_PROFILE_REGION
assert FOG_PROFILE_REGION + FOG_PROFILE_N[0] * FOG_PROFILE_N[1] * FOG_PROFILE_CELL <= TYPES_REGION
# (a step never passes two of them: the march's near steps are 10 m + 0.6 %, under the smallest gap)
assert all(b - a > 10.0 + 0.006 * b for a, b in zip(FOG_PROFILE_D, FOG_PROFILE_D[1:]))


def block_label_at(ir: Ir, label: str) -> int:
    """The line of block label's label (not the entry block)."""
    top = [i for i, l in enumerate(ir.lines)
           if re.match(rf"; <label>:{re.escape(label[1:])}\b", l) or l.rstrip() == f"{label[1:]}:"]
    need(len(top) == 1, f"no block {label}")
    return top[0]


def screen_pitch(ir: Ir) -> int:
    """The cloud renderer's pixels from one thread's to the next's: 4 in the interleaved variants (a 4 x 4 pattern
    with a per-frame offset: the thread id shifted left by 2), else 1."""
    text = "\n".join(ir.lines)
    tid = re.search(r"^\s+(%\d+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 0\)", text, re.M)
    need(tid, "no thread id")
    return 4 if re.search(rf"^\s+%[\w.]+ = shl i32 {tid[1]}, 2$", text, re.M) else 1


def apply_cloud_fog_profile(ir: Ir, site: dict) -> str:
    """ch_volumetric_clouds_render, the fog profile (FOG_PROFILE_REGION; with the 20 MB buffer bound, DebugCapture
    DEBUG_BUFFER_TYPES: the aircraft lights read it, and the forward pass's fog, 25 Nov): the thread at a cell's centre clears its cell before the march (and stamps
    it) and, in a lit step [t, t + dt) that holds one of FOG_PROFILE_D, stores the view's optical depth there:
    -ln T + sigma (D - t), T the view's transmittance before the step (find_cloud_step's site); every lit step also
    stores the optical depth at its end, -ln T + sigma dt, into each depth D >= t + dt (FOG_PROFILE_AHEAD)."""
    v1s = [c["v1"] for c in site["chains"]]
    for v in (*v1s, site["sigma"], site["dt"], site["t"], site["T"]):
        need(v in ir.defs, f"{v}: gone after the steps before")
    uv = find_screen_uv(ir)
    t = site["t"]
    m = re.match(rf"\s+{re.escape(t)} = phi float \[ ({V}|\S+), ({V}) \], \[ ({V}|\S+), ({V}) \]$",
                 ir.lines[ir.defs[t]])
    need(m, f"{t}: not a two-way phi")
    need(site["pre"] in (m[2], m[4]), f"{t}: no value from {site['pre']}")
    # the scene's surface along the ray: the march's end is min(the cloud layer's exit, it), the step
    # dt = min(..., end - t); it's the square root of the position's squared length, before the march
    sel = re.match(rf"\s+{re.escape(site['dt'])} = select i1 \S+, float (\S+), float (\S+)", ir.lines[ir.defs[site['dt']]])
    need(sel, f"{site['dt']}: not a select")
    ends = [ir.binops[o][1] for o in sel.groups() if ir.binops.get(o, ("",))[0] == "fsub" and ir.binops[o][2] == t]
    need(len(ends) == 1, f"{site['dt']}: {len(ends)} differences end - t")
    me = re.match(rf"\s+{re.escape(ends[0])} = call float @dx\.op\.binary\.f32\(i32 36, float (\S+), float (\S+)\)",
                  ir.lines[ir.defs[ends[0]]])
    need(me, f"{ends[0]}: the march's end isn't a min")
    surf = [o for o in me.groups() if o in ir.unary and ir.unary[o][0] == OP_SQRT]
    need(len(surf) == 1 and ir.defs[surf[0]] < block_label_at(ir, site["header"]),
         f"{ends[0]}: no surface distance (a square root before the march)")
    surf = surf[0]
    # ---- before the march (the block before its loop): the recording thread, its cell
    pre = Emitter("fp.")
    flags = pre.new(f"bitcast float {pre.ext(pre.load('%mod.ah', 0), 0)} to i32")
    bound = pre.new(f"icmp ne i32 {pre.new(f'and i32 {flags}, {DEBUG_BUFFER_TYPES}')}, 0")
    cell, near = [], []
    pitch = screen_pitch(ir)
    for (u, sc), n in zip(uv, FOG_PROFILE_N):
        f = pre.max(pre.min(pre.mul(u, float(n)), n - 0.5), 0.0)
        i0 = pre.new(f"fptoui float {f} to i32")
        centre = pre.mul(pre.add(pre.new(f"uitofp i32 {i0} to float"), 0.5), 1.0 / n)
        off = pre.sub(u, centre)
        half = pre.mul(sc, 0.5 * pitch)
        near.append(pre.new(f"and i1 {pre.cmp('oge', off, pre.sub(0.0, half))}, {pre.cmp('olt', off, half)}"))
        cell.append(i0)
    rec = pre.new(f"and i1 {bound}, {pre.new(f'and i1 {near[0]}, {near[1]}')}")
    # (one thread a cell: its pixel this frame within [-1/2, 1/2) of the threads' spacing from the cell's centre)
    index = pre.new(f"add i32 {pre.new(f'mul i32 {cell[1]}, {FOG_PROFILE_N[0]}')}, {cell[0]}")
    addr = pre.new(f"add i32 {pre.new(f'mul i32 {index}, {FOG_PROFILE_CELL}')}, {FOG_PROFILE_REGION}")
    body = Emitter("fp.c.")
    body.lines += capture_uav_lines("fpc")
    frame = body.new(f"and i32 {body.new(f'lshr i32 {flags}, 16')}, 65535")
    stamp = body.new(f"bitcast i32 {body.new(f'or i32 {frame}, 65536')} to float")
    body.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.fpc.u, i32 {addr}, "
                      "i32 undef, float 0.000000e+00, float 0.000000e+00, float 0.000000e+00, float 0.000000e+00, "
                      "i8 15, i32 4)")
    a16 = body.new(f"add i32 {addr}, 16")
    body.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.fpc.u, i32 {a16}, "
                      f"i32 undef, float {stamp}, float {surf}, float 0.000000e+00, float 0.000000e+00, i8 15, i32 4)")
    k = block_label_at(ir, site["pre"])
    while not re.match(r"\s+(br|ret|switch) ", ir.lines[k]):
        k += 1
    need(ir.lines[k].strip() == f"br label {site['header']}", f"{site['pre']} doesn't enter the march")
    lines, _, edits = guard_block(ir, k, rec, body.lines, {}, "fpi")
    for j, new in edits:
        ir.lines[j:j + 1] = new
    ir.lines[k:k] = pre.lines + lines
    ir.reindex()
    # ---- per lit step, before its light sums: the depth it passes
    at = min(ir.defs[v] for v in v1s)
    for v in (site["sigma"], site["dt"], site["T"]):
        need(ir.defs[v] < at, f"{v}: defined after the step's light sums")
    st = Emitter("fp.s.")
    b = st.add(t, site["dt"])
    hit, which, dist = None, "0", f32(FOG_PROFILE_D[0])
    for n, dd in enumerate(FOG_PROFILE_D):
        here = st.new(f"and i1 {st.cmp('ole', t, dd)}, {st.cmp('ogt', b, dd)}")
        hit = here if hit is None else st.new(f"or i1 {hit}, {here}")
        if n:
            which = st.new(f"select i1 {here}, i32 {n}, i32 {which}")
            dist = st.select(here, dd, dist)
    tau0 = st.mul(st.unary(23, st.max(site["T"], 1e-30)), -math.log(2.0))
    tau = st.mad(site["sigma"], st.sub(dist, t), tau0)
    tau_s = st.mad(site["sigma"], st.sub(surf, t), tau0)
    cond = st.new(f"and i1 {rec}, {hit}")
    sb = Emitter("fp.d.")
    sb.lines += capture_uav_lines("fpd")
    a = sb.new(f"add i32 {addr}, {sb.new(f'shl i32 {which}, 2')}")
    sb.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.fpd.u, i32 {a}, i32 undef, "
                    f"float {tau}, float undef, float undef, float undef, i8 1, i32 4)")
    lines, _, edits = guard_block(ir, at, cond, sb.lines, {}, "fps")
    for j, new in edits:
        ir.lines[j:j + 1] = new
    ir.lines[at:at] = st.lines + lines
    ir.reindex()
    # ... and every lit step the optical depth at its end into every depth beyond it (FOG_PROFILE_AHEAD, 2 Dec): the last
    # lit step before a depth leaves the view's optical depth there when the step that passes it is in clear air (the
    # transmittance only changes in lit steps), and the steps after it don't touch it
    for n, dd in enumerate(FOG_PROFILE_D if FOG_PROFILE_AHEAD else ()):
        at = min(ir.defs[v] for v in v1s)
        pv = Emitter(f"fp.p{n}.")
        end = pv.add(t, site["dt"])
        tau_b = pv.mad(site["sigma"], site["dt"], pv.mul(pv.unary(23, pv.max(site["T"], 1e-30)), -math.log(2.0)))
        ahead = pv.new(f"and i1 {rec}, {pv.cmp('ole', end, dd)}")
        sq = Emitter(f"fp.q{n}.")
        sq.lines += capture_uav_lines(f"fpq{n}")
        aq = sq.new(f"add i32 {addr}, {4 * n}")
        sq.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.fpq{n}.u, i32 {aq}, "
                        f"i32 undef, float {tau_b}, float undef, float undef, float undef, i8 1, i32 4)")
        lines, _, edits = guard_block(ir, at, ahead, sq.lines, {}, f"fpq{n}")
        for j, new in edits:
            ir.lines[j:j + 1] = new
        ir.lines[at:at] = pv.lines + lines
        ir.reindex()
    # ... and every lit step before the last depth its extinction and the optical depth it reaches at the surface (the
    # last one before the surface stays; a surface beyond the last depth: every depth known, it isn't used)
    at = min(ir.defs[v] for v in v1s)
    ce = Emitter("fp.f.")
    early = ce.new(f"and i1 {rec}, {ce.cmp('olt', t, FOG_PROFILE_D[-1])}")
    se = Emitter("fp.e.")
    se.lines += capture_uav_lines("fpe")
    a24 = se.new(f"add i32 {addr}, 24")
    se.lines.append(f"  call void @dx.op.rawBufferStore.f32(i32 140, %dx.types.Handle %mod.fpe.u, i32 {a24}, i32 undef, "
                    f"float {site['sigma']}, float {tau_s}, float undef, float undef, i8 3, i32 4)")
    lines, _, edits = guard_block(ir, at, early, se.lines, {}, "fpe")
    for j, new in edits:
        ir.lines[j:j + 1] = new
    ir.lines[at:at] = ce.lines + lines
    ir.reindex()
    return (f"aircraft lights' fog profile: {FOG_PROFILE_N[0]} x {FOG_PROFILE_N[1]} cells, the march's step "
            f"{site['dt']} at {t}")


# The light (patch_lamp_merge): per pixel, per lamp, the in-scattering of the fog along the view from the camera to
# min(the scene's depth, LAMP_S_END), sampled in the angle seen from the lamp (equiangular) at LAMP_SAMPLES points
# with a per-pixel jitter (TAA averages it), the fog from the profile. Phase: LAMP_PHASE's lobes (g, weight) for the
# light that scattered once; the light that scattered more: weight LAMP_MS_WEIGHT (1 - e^-tau) e^(-LAMP_MS_DECAY tau),
# tau the light's path's optical depth, in HG(LAMP_MS_G) through a cone that widens with the path's transport depth
# (LAMP_MS_TRANSPORT tau: 1 - cos divided by 1 + LAMP_MS_SPREAD of it). No light where the profile has no fog up to
# LAMP_S_END (LAMP_TAU_MIN), nor from lamps whose range the ray doesn't pass.
LAMP_SAMPLES = 4
LAMP_S_END = 250.0
LAMP_TAU_MIN = 1e-3
# The light that scattered once: cloud droplets' phase (25 Nov, the user: the glow in front of the airframe looked
# unrealistic; captures 1107-1110, the camera beside the beam: the fog in front of the fuselage and engines, 4-14 m
# out, veiled them as bright as the fog beyond). Droplets of ~10 um scatter mostly forward (Mie: at 90 deg 0.15-0.2
# of isotropic, a back lobe for the bow and glory); the earlier 0.5 HG(0.8) + 0.5 isotropic gave 0.047/sr at 90 deg,
# three to four times that. Now 0.023 at 90 deg, 0.055 at 180, 4.9 straight ahead (1.8 before): looking along a
# beam toward its lamp it's as bright or brighter, from its side about half.
LAMP_PHASE = ((0.85, 0.75), (-0.3, 0.25))
LAMP_MS_G = 0.3
LAMP_MS_WEIGHT, LAMP_MS_DECAY = 0.75, 0.35
LAMP_MS_TRANSPORT, LAMP_MS_SPREAD = 0.15, 3.0
# The samples where the light is (24 Nov, the user: the glow grainy; per frame the beam's 4 samples over the whole ray
# varied by 40-80 %, most of them outside its cone): the light that scattered once is sampled where the ray is in
# the lamp's cone, the light that scattered more where it's in the widened cone (the widening at most
# LAMP_MS_WIDEN_MAX, at a light path's optical depth of 4: beyond, its weight is under 5 %), each LAMP_SAMPLES points;
# cones wider than LAMP_CONE_WIDE (cos half-angle) and point lights over the whole ray.
LAMP_MS_WIDEN_MAX = 1.0 + LAMP_MS_SPREAD * LAMP_MS_TRANSPORT * 4.0
LAMP_CONE_WIDE = 0.2
# Each sample in the middle of its share of the angle, the same in every pixel and frame (25 Nov, the Fenix: its
# landing lights are broad and bright, full to 10 deg, half at 33, the edge at 75; the per-pixel jitter, interleaved
# gradient noise, showed as a diagonal hatch the upscaler didn't smooth). Within the cone's and the range's stretch the
# light varies smoothly, so the fixed points are a quadrature without noise (as the glow's).
LAMP_SAMPLE_AT = 0.5
# A stretch of the view in a lamp's cone shorter than this (m) isn't sampled (28 Nov, the cost: most lamps in reach of
# a pixel miss its view with their cone; they cost the glow and the stretch's ends only).
LAMP_STRETCH_MIN = 1e-3
# ... nor one that can't matter (28 Nov, captures 1129 and 1132, the Fenix: a 219-unit light 9 m from the camera
# sampled on 91 % of the screen beside the 281,843-unit landing light; the landing light's own bounced light sampled
# on all of it, on 83 % under 2 % of its glow there): the tracer hands the lamps over brightest first
# (LAMP_IMPORTANCE_M), and a stretch's light is left out when its upper bound is under LAMP_CULL of the light the
# lamps before it and its own glow already gave the pixel. The bounds, both times the lamp's brightest channel, the
# profile's largest extinction (LAMP_SIGMA_BOUND times its steepest segment: the monotone cubic's slope is at most
# that, measured on 4000 random profiles and by its form) and the texture's 1 + its strength:
# per sample (their places are needed anyway; the fog's read, the shadow map's and the texture's wait for the bound)
# e^-tau at the last knot before the sample, the window, the falloff, and
#   - the cone's stretch: the cone and the phase there (the light's own path dims it no further: at most 1);
#   - the widened cone's: the cone widened by the largest the light's path can have there (its optical depth at
#     most the largest extinction times its length), the phase there, the bounced part at most LAMP_MS_WEIGHT
#     min(that depth, LAMP_MS_EMS_MAX).
LAMP_CULL = 0.01
# ... or under LAMP_FLOOR on the screen's linear scale (the light times the scene's pre-exposure, Global[86].x: a
# tenth of an 8-bit step at black; the brightest lamp has no lamps before it, and with the glow off, C42 = 0,
# nothing else to stand against).
LAMP_FLOOR = 5e-5
LAMP_SIGMA_BOUND = 1.5
# A lamp whose cone the view's whole stretch lies behind gives it no light, and neither of its stretches is looked
# for (17 Dec; capture 1624, a cockpit view: every lamp's bounds were worked out on the panel and the frame, half the
# screen less than a metre away, ~3900 instructions a pixel there, and none passed). For a cone (a spot or a disk; a
# point light shines everywhere) the cosine to its axis from its apex, cc = n / len, is at most cc_b along the
# stretch's part within the lamp's range (the stretches' points are all inside it): n, linear along the view, at
# most its larger end; len at least the apex's distance from that part where n > 0, at most its larger end's where
# not. The bounced light's cone is widened by at most min(1 + sig_max dist LAMP_MS_SPREAD LAMP_MS_TRANSPORT,
# LAMP_MS_WIDEN_MAX), dist at most the lamp's range: it's lit only where cc > 1 - widen (1 - c0), the cone's own
# light where cc > c0, which is no less. So with cc_b + LAMP_BEHIND_MARGIN under that, both are exactly 0, as the
# bounds would find. (First over the whole stretch and with dist to its far end: a tail light shining backward,
# range 20 m, passed on every open view, widened by the fog of 250 m; 1624's lamp 4, ~900 instructions for nothing.)
LAMP_BEHIND_MARGIN = 1e-4
LAMP_MS_EMS_MAX = max((1 - math.exp(-0.001 * i)) * math.exp(-LAMP_MS_DECAY * 0.001 * i) for i in range(1, 20001))
# A lamp's glow only if its power is LAMP_GLOW_CUT of the strongest lamp's or more (the tracer zeroes the others'
# power factor; the nav lights' and the wing lights' beside the landing lights': four glows a pixel saved).
LAMP_GLOW_CUT = 0.005
# The airframe in the lamps' light (25 Nov, the Fenix: its broad landing lights lit the fog through the wing, the
# engines and the fuselage, and the air in its cabin). Tried in screen space first: each sample of the light that
# scattered once tested against the depth buffer toward its lamp (the airframe's outline stamped across the fog in
# steps, 11:19), then per lamp how much of it the camera sees, with the light from 4 m on in cockpit views (captures
# 1095-1100: the beam still through the engines and wings, aimed spots in front of the engine; a distance limit
# in the cabin): the depth buffer can't know what's behind a surface. The user (25 Nov): one solution for every
# aircraft, nothing per model; ray tracing is fine, a guard, and without it the sim's own cones.
# Now the airframe from MSFS's ray-tracing scene (its TLAS, only with Raytraced Shadows; the add-on keeps the sim's
# own beams without it): right after ch_deferred_shadows (the TLAS is fresh there and bound, compute DebugCapture
# LAMP_SHADOW_TLAS_BIT; cs_ApplyLights runs on the async queue while the next frame's TLAS is built), the add-on
# dispatches shaders/src/lamp_shadows.hlsl, one group per lamp of the copy (the previous frame's, as the merge reads
# it): the distance from the lamp to the first surface in each of LAMP_SHADOW_N x LAMP_SHADOW_N directions, an
# octahedral map of the sphere in the world's axes (until 30 Nov; now in the frame of the part the lamp sits on,
# LAMP_FRAME_* below) (rays from LAMP_SHADOW_START_M out, past its own fitting, at most
# LAMP_SHADOW_RAY_M; RAY_INSTANCE_MASK, the aircraft's shadow's); lamps at one place (within LAMP_SHADOW_SAME_M)
# share the first one's map. At LAMP_SHADOW_REGION: uint4 (stamp, the copy's stamp it traced, the copy's count, 0),
# per lamp the map it uses (uint), then from LAMP_SHADOW_MAPS per map (LAMP_SHADOW_N + 1)^2 texels' 2 x 2 bilinear
# footprints: footprint (x, y) the distances at map texels (x - 1, y - 1), (x, y - 1), (x - 1, y), (x, y) (outside
# the map mirrored across its edge, as the octahedron folds), unorm16 of LAMP_SHADOW_RAY_M (65535: no surface), two
# per uint. The merge lights a sample (the beam's, the bounced light's) by how far its lamp reaches toward it: per
# footprint texel 1 up to the distance there, 0 LAMP_SHADOW_SOFT_M beyond, bilinear; the glow by how far the lamp
# reaches toward the camera (whether the camera sees it). The engines and wings between a lamp and the fog, the
# hull around a cabin camera, any aircraft; parts a lamp's own fitting (within LAMP_SHADOW_START_M) don't count.
LAMP_SHADOW_REGION = 0x1261000
LAMP_SHADOW_MAPS = LAMP_SHADOW_REGION + 256
LAMP_SHADOW_N = 48
LAMP_SHADOW_MAP_BYTES = LAMP_SHADOW_N ** 2 * 4  # (1 Dec: a word a texel, LAMP_SHADOW_CODES below; footprints before)
LAMP_SHADOW_BYTES = LAMP_SHADOW_MAPS - LAMP_SHADOW_REGION + LAMP_MAX * LAMP_SHADOW_MAP_BYTES
LAMP_SHADOW_START_M = 0.35
LAMP_SHADOW_RAY_M = 80.0
LAMP_SHADOW_SAME_M = 0.01
# Each texel the nearest distance of the texels within LAMP_SHADOW_ERODE of it (closing openings up to two texels
# wide: 25 Nov, capture 1112, a slit 1-2 texels wide just above the landing light, past the wing's skin at 0.35-0.5 m
# to 2.4-5 m, lit a thin sheet of fog above the wing; a lamp has a size, and the TLAS's meshes may have cracks). Real
# openings lose a rim of a texel (3.75 deg).
LAMP_SHADOW_ERODE = 1
LAMP_SHADOW_TLAS_BIT = 32  # compute DebugCapture bit 5: MSFS's TLAS bound (t0 space50)
# The maps on the beams' axes, soft (1 Dec, the user, the A320neo at night in cloud, cockpit shots 20:24:43-54: the
# beams "triangly, like big pixels"; they must be soft and round like the sim's own). Contrast-stretched, the lit fog
# ahead showed blocks 3.75 deg across, square to the screen, and "tents" of diagonal edges: the octahedral map's
# texels near its pole, each yes or no, bilinear between them (a corner blocked: a diagonal edge). Now:
#   - a cone's map covers the cone only: the octahedral square zoomed onto its beam, [-s, s]^2 of it, out to
#     LAMP_SHADOW_COVER times where the cone falls to LAMP_SHADOW_CUT^3 (5 %) of its most (at least
#     LAMP_SHADOW_MIN_RAD), s = sin / (sin + cos) of that angle. A 14 deg landing light 0.48 deg a texel at the middle
#     (3.75 before), the Fenix's broad ones (5 % at 58 deg) 1.8. To LAMP_SHADOW_FULL_RAD or more, a point light, a disk:
#     the whole sphere (s = 1, as before; its edges read across the folds). Lookups past the square take its edge (the
#     cone's light is under 5 % of its most there; the bounced light is soft anyway). The map's frame: a cone's or
#     disk's on its beam, about it the lamp's part's frame (LAMP_FRAME_*: no turn about the beam in a turn either); a
#     point light's the part's own. The same rays a map as before (48 x 48). (Lambert's azimuthal projection first:
#     its whole-sphere map squeezed the rim, 4 texels 74 deg radially near the antipode.)
#   - each texel pre-filtered: the blocked texels (eroded a texel, as before) weighted LAMP_SHADOW_WEIGHTS over
#     LAMP_SHADOW_TAPS each way (a Gaussian of LAMP_SHADOW_BLUR texels: a penumbra of about 1.5 deg on a landing
#     light, as from a lamp 0.2 m across 5 m from the nose), b in 8 bits; and the nearest and farthest of their
#     distances, lo and hi, LAMP_SHADOW_CODES codes of log distance from LAMP_SHADOW_START_M to LAMP_SHADOW_RAY_M (12
#     bits each; none: all ones). Word: b | lo << 8 | hi << 20. A point r from the lamp: 1 - b sat((code(r) - lo) /
#     (hi - lo + LAMP_SHADOW_SOFT_CODES)): lit before every blocking surface about its direction, shadowed by the
#     blocked part beyond them all, between them in proportion to the log distance (the wing at 2 m over half of a
#     direction's neighbourhood and the runway at 60 m over the rest: the fog at 30 m 80 % shadowed, 50 % in truth;
#     two numbers can't tell where between the mass is). The 4 texels about the direction: their b, lo and hi
#     bilinear first, then the one ramp (a division a lookup, not 4).
#   - lamps share a map only at one place with the same map: cones or disks with the same zoom and beam
#     (LAMP_SHADOW_SAME_BEAM), or point lights; and only the first of such (a lamp whose map is another's never traces
#     its own: a chain of sharing read a map nobody wrote).
# Preview (scratchpad beam_preview.py, two landing lights beside a fuselage seen from the cockpit, the merge's model):
# the deployed maps put a hard dark block of 2 x 3 texels between the beams; these, smooth.
LAMP_SHADOW_CUT = 0.05 ** (1.0 / 3.0)
LAMP_SHADOW_COVER = 1.25
LAMP_SHADOW_MIN_RAD = math.radians(4.0)
LAMP_SHADOW_FULL_RAD = math.radians(90.0)
LAMP_SHADOW_BLUR = 1.6
LAMP_SHADOW_TAPS = 4
# (rounded to float32, as the tracer has them: struct's "f")
LAMP_SHADOW_WEIGHTS = tuple(struct.unpack("<f", struct.pack("<f", math.exp(-0.5 * (i / LAMP_SHADOW_BLUR) ** 2) / sum(
    math.exp(-0.5 * (k / LAMP_SHADOW_BLUR) ** 2) for k in range(-LAMP_SHADOW_TAPS, LAMP_SHADOW_TAPS + 1))))[0]
    for i in range(LAMP_SHADOW_TAPS + 1))
LAMP_SHADOW_CODES = 4095
LAMP_SHADOW_PER_OCT = LAMP_SHADOW_CODES / math.log2(LAMP_SHADOW_RAY_M / LAMP_SHADOW_START_M)
LAMP_SHADOW_SOFT_CODES = LAMP_SHADOW_PER_OCT * math.log2(1.02)
LAMP_SHADOW_SAME_BEAM = 0.999999
LAMP_SHADOW_NONE = 0xFFFF
# The lamps MSFS's list leaves out for the view (1 Dec, the user: "light appearing and disappearing when moving the
# camera around"). The list holds only the lights whose bounding sphere is in the view: in 149 captures, of about
# 10,000 lights none lay outside it, 15 % of the cabin's right at its edge. A lamp whose cone leaves the view drops out,
# and with it its glow and bounced light all about the aircraft. The sphere, from the captures (every one to 1e-6): a
# spot's half its range R along its beam, R sqrt(1.25 - cos) across (its cone's own edge, before the narrowing C41,
# at most 89.5 deg, LAMP_CACHE_COS_MIN); a point light's R about it. So the tracer keeps the frame's lamps
# (LAMP_CACHE_REGION, two by turns, LAMP_CACHE_BYTES each: the rows; the lamp in its mount's own space,
# from the TLAS's matrix (its place, its axis, the mount's point its ray met) and that instance's id; the stamp, a mount
# or not; when first listed, since when kept; the ray to the mount; its move a frame) and the next frame continues each
# with the copy's candidate of its kind (range, cone, axis) within LAMP_CACHE_MATCH_M + LAMP_CACHE_MATCH_PART of its
# distance of where it is foreseen (its place, its move, the camera's), or, gone from the copy, keeps it: if it was
# listed LAMP_CACHE_STEADY frames (not a strobe's flash), kept less than LAMP_CACHE_KEEP, its mount found again where
# foreseen (the same instance; the lamp in it as left), and its sphere past a side of the view by more than its radius
# less LAMP_CACHE_EDGE of it (one gone while in view was switched off). The kept lamps rank with the copy's. Only with
# the 24 MB buffer (FOG_FIELD_BIT; C40 below 0 leaves it off too).
LAMP_CACHE_REGION = 0x1600000
LAMP_CACHE_BYTES = 144
# The halves by the tracer's runs, not the frame's parity (5 Dec: frame generation presents 2 to 4 frames a run; with an
# even number a run would write the half it reads): LAMP_REGION + 36 holds the magic | the half the last run wrote << 16
# | its frame; a run continues the entries of the last run within LAMP_FRESH_FRAMES (no longer exactly the frame before).
LAMP_CACHE_HALF_MAGIC = 0x43000000
LAMP_CACHE_STEADY = 30
LAMP_CACHE_KEEP = 1800
LAMP_CACHE_MATCH_M = 1.0
LAMP_CACHE_MATCH_PART = 0.02
LAMP_CACHE_EDGE = 0.02
LAMP_CACHE_COS_MIN = math.cos(math.radians(89.5))
# The maps in the airframe's frame (30 Nov, the user in the PMDG 737: in a turn blocks of the landing lights' beams
# danced, in straight flight they stood; seven shots, 10:35:55-10:36:04: the nose's shadow between the two beams, its
# shape changing in a rhythm of about 1.5 s). The maps were in the world's axes: flying straight, the airframe stands
# still in them; in a turn it turns through their texels (3.75 deg, and the erosion's rim of one more): at 30 deg of
# bank and 250 kt 2.5 deg/s, a shadow's edge hops a texel every 1.5 s. Now each map is traced in the frame of the
# part of the scene its lamp sits on. MSFS's TLAS instances carry their objects' matrices
# (cs_RayTracingBuildInstanceBuffer copies each object's 3 x 4 into its D3D12_RAYTRACING_INSTANCE_DESC), and an
# inline ray query hands back the hit one's (CommittedObjectToWorld3x4). The part: a spot's or disk's, the first one
# behind the lamp along its axis within LAMP_FRAME_MOUNT_M (its mount: the axis turns with the lamp, so it's the same
# point of the same part every frame; never what the beam falls on: near the ground that is the terrain and the
# scenery, another part every few metres); a point light's, or with no mount found, the nearest within
# LAMP_FRAME_RAY_M in LAMP_FRAME_DIRS directions (the world's: the cube's faces and corners); rays from the lamp
# itself (t from 0) against the shadow casters (RAY_INSTANCE_MASK). A part whose axes are the world's own (within
# LAMP_FRAME_WORLD) is passed over: nothing that turns with an aircraft, and what geometry kept in the world's space
# would look like (should the sim keep a flexing wing so, the lamp takes the fuselage's frame). The frame: the
# matrix's first two columns (the part's own x and y axes in the world) made orthonormal, c0 and c1, and
# c2 = c0 x c1; nothing found, or a matrix without two such axes: the world's axes (the maps as before). A texel's
# ray is c0 n.x + c1 n.y + c2 n.z (n its octahedral direction); the axis' probes sit about the axis by the same
# frame. At LAMP_FRAME_REGION, per lamp (LAMP_FRAME_BYTES): float3 c0, float the part's distance (-1: none), float3
# c1, uint (how it was found: 1 its mount, 2 the nearest, 0 not; + 4: a part with the world's axes was passed over)
# << 24 | its instance id (24 bits) (the last two for the captures:
# <id>_lamp_frames.f32). A lamp that uses an earlier one's map carries that lamp's frame (worked out again from its
# record: the same rays). The merge turns the view's direction and the lamp's place into the frame once a stretch,
# d' and q'; a sample's direction from the lamp is then s d' - q' (emit_lamp_frame). A tracer and a merge of
# different builds: LAMP_STAMP_BIT.
LAMP_FRAME_REGION = LAMP_REGION + LAMP_BYTES
LAMP_FRAME_BYTES = 32
LAMP_FRAME_MOUNT_M = 5.0
LAMP_FRAME_RAY_M = 20.0
LAMP_FRAME_WORLD = 1e-6
LAMP_FRAME_DIAG = 0.5773502691896258
LAMP_FRAME_DIRS = ((1.0, 0.0, 0.0), (-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, 1.0),
                   (0.0, 0.0, -1.0)) + tuple(
    tuple(LAMP_FRAME_DIAG * (-1.0 if k >> b & 1 else 1.0) for b in range(3)) for k in range(8))
assert LAMP_FRAME_REGION + LAMP_MAX * LAMP_FRAME_BYTES <= LAMP_SHADOW_REGION and LAMP_FRAME_BYTES == 1 << 5
# The glow without map lookups, and the airframe in it (28 Nov): the tracer probes each lamp itself. A spot's or disk's
# axis, LAMP_AXIS_PROBES rays (the axis and four 3.75 deg about it, LAMP_AXIS_PROBE_TAN): the part that runs free
# (to LAMP_SHADOW_RAY_M) and the others' mean length; the glow's power is the part of the beam that scatters before
# the airframe, open + (1 - open)(1 - e^(-sigma length)), its source no farther than half that length when none runs
# free. A point light (1 Dec): the same over LAMP_FRAME_DIRS rays in its map's frame (the part's: they turn with the
# aircraft), how much of its light gets out past the airframe. Until then the part of 9 rays toward the camera that
# reached it: the glow, the light the cloud all around scatters, went out and came back as the camera moved behind
# the fuselage or a wing (the user, 1 Dec: light appearing and disappearing when moving the camera).
LAMP_AXIS_PROBES = 5
LAMP_AXIS_PROBE_TAN = 0.0655
# The cloud's wisps in the beams (28 Nov, the user: texture in the beams, a sense of speed as clouds pass by; the fog
# profile is smooth, and real cloud is patchy at every scale, which a beam shows as it sweeps through). A volume of
# LAMP_TEX_N^3 texels of LAMP_TEX_TEXEL_M, periodic, fixed in the air: value noise in LAMP_TEX_OCTAVES (cell size in
# texels, weight, seed; a hash of the cell's corner, smooth between), stretched about its mean by LAMP_TEX_GAIN to
# 0-255; the tracer writes it once into LAMP_TEX_REGION (8 bytes a texel: its trilinear cell's 8 corners, one
# rawBufferLoad a lookup), then (a frame later, LAMP_TEX_PENDING) LAMP_TEX_MAGIC in the lamps' header. Its axes are the world's turned by LAMP_TEX_ROT
# (no heading flies along the lattice: the pattern doesn't repeat for kilometres), its offset (texels, in the
# lamps' header) moves with the camera: the tracer adds LAMP_TEX_ROT (the camera's move this frame, Global[132] -
# Global[133]: where it was a frame ago) / LAMP_TEX_TEXEL_M once a frame (a move over LAMP_TEX_CUT_M is a camera
# cut: nothing; paused: nothing moves). The merge scales each stretch's scattering by 1 + a (2 n - 1), at least 0, n
# the texture at two points of the stretch, a the strength C44 (LAMP_TEX_FLOAT, 0 to LAMP_TEX_MAX) times
# sqrt(LAMP_TEX_FEATURE_M / the stretch's length) at most 1 (a long stretch averages its wisps). The glow isn't
# textured (it's the sum over the whole view).
# Streaks (29 Nov; the user: the wisps could be stronger, the setting up to 2): until then the strength fell with the
# camera's speed, 1 / sqrt(1 + (texels a frame / 4)^2), since a texture that passes more than a wisp a frame only
# flickers: at the user's 7 m a frame it left 0.19 of 0.7. Now, faster than LAMP_TEX_STREAK texels a frame, the
# texture stretches along the camera's way by k = texels a frame / LAMP_TEX_STREAK, so it passes at that pace
# whatever the speed, as streaks: the lattice coordinates lose their part along g, c - (c . g) g, with g =
# sqrt(1 - 1 / k) times the way's direction (the lattice's axes), eased toward that by LAMP_TEX_STREAK_BLEND a frame
# (the lamps' header's row 3; it stays while nothing moves: paused). The offset advances by the stretched move, so
# the air's wisps stay where they are while g holds.
LAMP_TEX_REGION = 0xF80000
LAMP_TEX_N = 32
LAMP_TEX_BYTES = 8 * LAMP_TEX_N ** 3
LAMP_TEX_TEXEL_M = 0.5
LAMP_TEX_MAGIC = 0x31584554
# (the dispatch that writes the volume marks it LAMP_TEX_PENDING | its frame; a later frame's makes that the magic:
# a group that starts after group 0's store, in the writing dispatch, still finds no magic and writes its texels)
LAMP_TEX_PENDING = 0x50000000
LAMP_TEX_MAX = 2.0
LAMP_TEX_STREAK = 2.0
LAMP_TEX_STREAK_BLEND = 0.1
LAMP_TEX_STILL_M = 1e-4
LAMP_TEX_CUT_M = 150.0
LAMP_TEX_GAIN = 2.4
# (28 Nov, a preview from the merge's model, a beam across the view in fog of 40 m: texels of 1.5 m and cells of
# 12 and 6 m gave faint blobs, +-11 %; 0.5 m and cells of 4 and 2 m read as wisps, +-28 % at strength 0.7)
LAMP_TEX_OCTAVES = ((8, 0.55, 1), (4, 0.45, 2))
LAMP_TEX_ROT = ((0.703061, -0.678074, 0.214289), (0.527295, 0.294895, -0.796867), (0.477142, 0.673240, 0.564875))
LAMP_TEX_FEATURE_M = 6.0
assert FOG_PROFILE_REGION + FOG_PROFILE_N[0] * FOG_PROFILE_N[1] * FOG_PROFILE_CELL <= LAMP_TEX_REGION
assert LAMP_TEX_REGION + LAMP_TEX_BYTES <= TYPES_REGION and LAMP_TEX_N & (LAMP_TEX_N - 1) == 0
LAMP_SHADOW_THREADS = 576  # the tracer's group: 4 rays a thread
assert 16 + 4 * LAMP_MAX <= LAMP_SHADOW_MAPS - LAMP_SHADOW_REGION
assert LAMP_REGION + LAMP_BYTES <= LAMP_SHADOW_REGION and LAMP_SHADOW_REGION + LAMP_SHADOW_BYTES <= CAMVOL_TINT_REGION
assert LAMP_SHADOW_N * LAMP_SHADOW_N % LAMP_SHADOW_THREADS == 0
# The diffuse glow (24 Nov, the user: from outside, a few visibility distances away, the beams vanish; real cloud
# glows around the aircraft from light that scattered many times): cloud droplets hardly absorb, so each lamp's power
# P = I Omega (its intensity times its cone's solid angle) diffuses through the cloud, fluence
# P e^(-r / LAMP_GLOW_LENGTH) / (4 pi D r') with D = 1 / (3 sigma (1 - LAMP_GLOW_G)) the diffusion length,
# r' = sqrt(r^2 + D^2) (diffusion holds a few transport lengths out; nearer, the beam), its source a transport length
# ahead of a spot along its beam (at most LAMP_GLOW_SHIFT_MAX) past where the cloud starts, sigma the cloud's mean
# extinction over LAMP_GLOW_SIGMA_M from there; the escape through the cloud's sides and edges as LAMP_GLOW_LENGTH. The camera sees fluence / 4 pi
# (isotropic) scattered by the fog in front of it: LAMP_GLOW_SAMPLES points along the view placed by its
# transmittance (fixed, at the middles of equal shares), (1 - e^-tau) times their mean. Times LAMP_GLOW.
LAMP_GLOW = 1.0
# ... (25 Nov, the user's cockpit video in cloud with the landing lights on: the windshield one soft even glow; from the
# Fenix's cockpit ahead was dark, the glow 0: it was gated by the camera seeing the lamp, and the landing lights are
# under the wings) a spot's glow is gated by its beam reaching the glow's source (its shadow map, toward the source),
# a point light's by it reaching the camera; and its power is the aircraft's own cone's (LAMP_BEAM_*: the narrowed
# core makes the shafts, the rest, a lamp's spill, only diffuses: from the cockpit 1.4 against 0.09, capture 1125)
# ... only from lamps in reach, each glow point times the lamp's own window by its distance to the lamp, sat(1 -
# (d^2 / R^2)^2)^2 as its direct light (25 Nov, the Fenix: spots of 4-6.5 m range and 125 000-165 000 intensity stacked
# at its landing lights glowed over 100 m, centred along their beams where no light is)
# ... (26 Nov, the user at 10 m visibility, the Fenix at night: "flying through a big illuminated cloud", the airframe
# washed out; captures 1129-1133: the glow ~12 on every pixel of fog, the beams' own light at most 2) calibrated against
# Monte Carlo (backward paths from the camera, next-event estimation toward the lamp, the droplet phase LAMP_PHASE, no
# absorption; checked against diffusion theory, 0.0216 against 0.0215; notes/aircraft-lights.md): the landing lights
# of captures 1129 (the cabin), 1127 (the cockpit) and 1133 (outside), 8 directions each, at extinction 0.035 and
# 0.17 /m (40 and 10 m visibility in the sim). The light that scattered more than once, against the bounced light plus
# the glow: before, x 9.7 too bright on average, up to 42 (the aircraft's own cone's power times C42 = 8; even over
# the screen where Monte Carlo has 3-4 x more on the beams' side); now x 1.0, typically within x 1.5, at most x 3. The
# power the drawn (narrowed) cone's; the transport the phase's own (LAMP_GLOW_G its mean cosine: the backscatter lobe
# turns light within a few metres; with 0.85 the transport length was 39 m at 10 m visibility); the source half a
# mean free path along the beam (LAMP_GLOW_SOURCE_MFP, at most LAMP_GLOW_SHIFT_MAX), r' = sqrt(r^2 + (LAMP_GLOW_NEAR
# D)^2) (the source's size, a quarter of the diffusion length); the extinction at least the fog record's around the
# aircraft (FOG_NEAR_FILL_M's: the clouds' own opacity at a pixel stops at ~97 %, so over LAMP_GLOW_SIGMA_M the cloud
# read half its density, and per pixel it carried the clouds' noise into the glow).
LAMP_GLOW_SAMPLES = 4
LAMP_GLOW_G = sum(w * g for g, w in LAMP_PHASE)  # 0.5625
LAMP_GLOW_LENGTH = 120.0
LAMP_GLOW_SOURCE_MFP = 0.5
LAMP_GLOW_SHIFT_MAX = 30.0
LAMP_GLOW_NEAR = 0.25
LAMP_GLOW_SIGMA_M = 40.0
# ... measured from where the cloud starts along the view (its optical depth LAMP_GLOW_ENTRY), and a spot's source a
# transport length inside it (24 Nov, the user: beams into a cloud bank ahead lit only its surface: from clear air the
# glow had taken the clear air's extinction, nearly none, and its source sat at the lamp)
LAMP_GLOW_ENTRY = 0.05


def emit_profile_taus(em: Emitter, u: str, uv: tuple, s1: str, frame: str, near_sigma: str | None = None,
                      smooth: bool = False) -> tuple:
    """The fog profile (FOG_PROFILE_REGION) at screen place uv for a view to distance s1 (the aircraft lights' and the
    forward pass's fog): the optical
    depths at FOG_PROFILE_D, bilinear between the cells (a depth beyond a cell's surface the fog before it carried
    on; each cell weighted by how far it sees against s1, FOG_PROFILE_SEES and FOG_PROFILE_SHORT; cells older than
    LAMP_FRESH_FRAMES clear), monotone. u: the debug buffer's UAV handle; frame: DebugCapture's frame (i32);
    near_sigma: the fog's extinction at the camera, for cells without fog before a surface within FOG_NEAR_FILL_M
    (the aircraft lights only); smooth: a cubic B-spline over 4 x 4 cells (FOG_PROFILE_SMOOTH) instead of bilinear.
    Returns (the 4 depths, i1 whether any of its cells is fresh)."""
    # how far a cell must see to count fully for this pixel (FOG_PROFILE_SEES)
    i_reach = em.div(1.0 / (FOG_PROFILE_SEES[1] - FOG_PROFILE_SEES[0]), em.max(em.min(s1, FOG_PROFILE_D[-1]), 0.1))
    sees0 = -FOG_PROFILE_SEES[0] / (FOG_PROFILE_SEES[1] - FOG_PROFILE_SEES[0])
    # the fog: the profile's cells around the pixel, bilinear
    taus = []
    corners = []
    fr = []
    for c, (uv, n) in enumerate(zip(uv, FOG_PROFILE_N)):
        gc = em.max(em.min(em.mad(uv, float(n), -0.5), n - 1.0), 0.0)
        fl = em.unary(27, gc)  # Round_ni
        i0 = em.new(f"fptoui float {fl} to i32")
        i1 = em.new(f"select i1 {em.new(f'icmp ult i32 {i0}, {n - 1}')}, i32 {em.new(f'add i32 {i0}, 1')}, i32 {i0}")
        if smooth:  # (the cells before and after too, held at the screen's edges)
            im = em.new(f"select i1 {em.new(f'icmp ugt i32 {i0}, 0')}, i32 {em.new(f'add i32 {i0}, -1')}, i32 {i0}")
            i2 = em.new(f"select i1 {em.new(f'icmp ult i32 {i1}, {n - 1}')}, i32 {em.new(f'add i32 {i1}, 1')}, i32 {i1}")
            corners.append((im, i0, i1, i2))
        else:
            corners.append((i0, i1))
        fr.append(em.sub(gc, fl))
    cells = []
    weights = []
    any_fresh = None
    for cy in corners[1]:
        for cx in corners[0]:
            idx = em.new(f"add i32 {em.new(f'mul i32 {cy}, {FOG_PROFILE_N[0]}')}, {cx}")
            a = em.new(f"add i32 {em.new(f'mul i32 {idx}, {FOG_PROFILE_CELL}')}, {FOG_PROFILE_REGION}")
            r0 = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, "
                        f"i32 {a}, i32 undef, i8 15, i32 4)")
            r1 = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, "
                        f"i32 {em.new(f'add i32 {a}, 16')}, i32 undef, i8 15, i32 4)")
            cst = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {r1}, 0')} to i32")
            cwritten = em.new(f"and i32 {cst}, 65535")
            cage = em.new(f"and i32 {em.new(f'sub i32 {frame}, {cwritten}')}, 65535")
            cset = em.new(f"icmp ne i32 {em.new(f'and i32 {cst}, 65536')}, 0")
            cok = em.new(f"and i1 {cset}, {em.new(f'icmp ule i32 {cage}, {LAMP_FRESH_FRAMES}')}")
            any_fresh = cok if any_fresh is None else em.new(f"or i1 {any_fresh}, {cok}")
            tsurf = em.new(f"extractvalue %dx.types.ResRet.f32 {r1}, 1")
            sig_s = em.max(em.new(f"extractvalue %dx.types.ResRet.f32 {r1}, 2"), 0.0)
            tau_s = em.max(em.new(f"extractvalue %dx.types.ResRet.f32 {r1}, 3"), 0.0)
            run, vals = None, []
            if near_sigma is not None:
                # (no lit step before a near surface: the fog at the camera, FOG_NEAR_FILL_M)
                blind = em.new(f"and i1 {em.cmp('ole', sig_s, 0.0)}, {em.cmp('olt', tsurf, FOG_NEAR_FILL_M)}")
            for kk in range(4):
                x = em.max(em.new(f"extractvalue %dx.types.ResRet.f32 {r0}, {kk}"), 0.0)
                run = x if run is None else em.max(x, run)
                known = em.cmp("ole", FOG_PROFILE_D[kk], tsurf)
                carried = em.max(em.mad(sig_s, em.sub(FOG_PROFILE_D[kk], tsurf), tau_s), run)
                val = em.select(known, run, carried)
                if near_sigma is not None:
                    val = em.select(blind, em.mul(near_sigma, FOG_PROFILE_D[kk]), val)
                # (a cell not recorded lately: its ray found no cloud to march, it's clear, as much as any other;
                # left out instead, the light ended along the cells' edges at a cloud's edge, 24 Nov, 1050)
                vals.append(em.select(cok, val, 0.0))
            sees = em.sat(em.mad(tsurf, i_reach, sees0))
            wt = em.select(cok, em.mad(sees, 1.0 - FOG_PROFILE_SHORT, FOG_PROFILE_SHORT), 1.0)
            cells.append(vals)
            weights.append([wt] * 4)
    if smooth:
        # (the cubic B-spline's weights per axis: (1-f)^3, 3f^3 - 6f^2 + 4, -3f^3 + 3f^2 + 3f + 1, f^3, over 6)
        ax_w = []
        for f in fr:
            f2 = em.mul(f, f)
            f3 = em.mul(f2, f)
            g = em.sub(1.0, f)
            ax_w.append([em.mul(em.mul(em.mul(g, g), g), 1.0 / 6.0),
                         em.mad(f3, 0.5, em.mad(f2, -1.0, 2.0 / 3.0)),
                         em.mad(f3, -0.5, em.mad(f2, 0.5, em.mad(f, 0.5, 1.0 / 6.0))),
                         em.mul(f3, 1.0 / 6.0)])
        bil = [em.mul(ax_w[0][cx], ax_w[1][cy]) for cy in range(4) for cx in range(4)]
    else:
        bil = [em.mul(em.sub(1.0, fr[0]), em.sub(1.0, fr[1])), em.mul(fr[0], em.sub(1.0, fr[1])),
               em.mul(em.sub(1.0, fr[0]), fr[1]), em.mul(fr[0], fr[1])]
    for kk in range(4):
        num, den = None, None
        for c in range(len(cells)):
            w = em.mul(bil[c], weights[c][kk])
            num = em.mul(w, cells[c][kk]) if num is None else em.mad(w, cells[c][kk], num)
            den = w if den is None else em.add(den, w)
        blended = em.div(num, em.max(den, 1e-6))
        # (the depth only grows along the ray: keep the blend monotone)
        taus.append(blended if not taus else em.max(blended, taus[-1]))
    return taus, any_fresh


def emit_profile_resolved(em: Emitter, u: str, uv: tuple, s1: str) -> list:
    """emit_profile_taus's depths (smooth, no fill) from the resolved cells (FOG_RES_REGION): a load a cell."""
    i_reach = em.div(1.0 / (FOG_PROFILE_SEES[1] - FOG_PROFILE_SEES[0]), em.max(em.min(s1, FOG_PROFILE_D[-1]), 0.1))
    sees0 = -FOG_PROFILE_SEES[0] / (FOG_PROFILE_SEES[1] - FOG_PROFILE_SEES[0])
    corners, fr = [], []
    for uv_, n in zip(uv, FOG_PROFILE_N):
        gc = em.max(em.min(em.mad(uv_, float(n), -0.5), n - 1.0), 0.0)
        fl = em.unary(27, gc)  # Round_ni
        i0 = em.new(f"fptoui float {fl} to i32")
        i1 = em.new(f"select i1 {em.new(f'icmp ult i32 {i0}, {n - 1}')}, i32 {em.new(f'add i32 {i0}, 1')}, i32 {i0}")
        im = em.new(f"select i1 {em.new(f'icmp ugt i32 {i0}, 0')}, i32 {em.new(f'add i32 {i0}, -1')}, i32 {i0}")
        i2 = em.new(f"select i1 {em.new(f'icmp ult i32 {i1}, {n - 1}')}, i32 {em.new(f'add i32 {i1}, 1')}, i32 {i1}")
        corners.append((im, i0, i1, i2))
        fr.append(em.sub(gc, fl))
    cells, weights = [], []
    for cy in corners[1]:
        for cx in corners[0]:
            idx = em.new(f"add i32 {em.new(f'mul i32 {cy}, {FOG_PROFILE_N[0]}')}, {cx}")
            a = em.new(f"add i32 {em.new(f'shl i32 {idx}, 4')}, {FOG_RES_REGION + FOG_RES_HEADER}")
            r = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, "
                       f"i32 {a}, i32 undef, i8 15, i32 4)")
            w3 = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {r}, 3')} to i32")
            c_tau = em.new(f"uitofp i32 {em.new(f'and i32 {w3}, 65535')} to float")
            c_surf = em.new(f"uitofp i32 {em.new(f'lshr i32 {w3}, 16')} to float")
            tau3 = em.exp2(em.mad(c_tau, FOG_RES_TAU[1] / 65535.0, FOG_RES_TAU[0]))
            tsurf = em.exp2(em.mad(c_surf, FOG_RES_SURF[1] / 65535.0, FOG_RES_SURF[0]))
            cells.append([em.new(f"extractvalue %dx.types.ResRet.f32 {r}, {kk}") for kk in range(3)] + [tau3])
            weights.append(em.mad(em.sat(em.mad(tsurf, i_reach, sees0)), 1.0 - FOG_PROFILE_SHORT, FOG_PROFILE_SHORT))
    ax_w = []
    for f in fr:
        f2 = em.mul(f, f)
        f3 = em.mul(f2, f)
        g = em.sub(1.0, f)
        ax_w.append([em.mul(em.mul(em.mul(g, g), g), 1.0 / 6.0),
                     em.mad(f3, 0.5, em.mad(f2, -1.0, 2.0 / 3.0)),
                     em.mad(f3, -0.5, em.mad(f2, 0.5, em.mad(f, 0.5, 1.0 / 6.0))),
                     em.mul(f3, 1.0 / 6.0)])
    ws = [em.mul(em.mul(ax_w[0][cx], ax_w[1][cy]), weights[cy * 4 + cx]) for cy in range(4) for cx in range(4)]
    den = ws[0]
    for w in ws[1:]:
        den = em.add(den, w)
    i_den = em.div(1.0, em.max(den, 1e-6))
    taus = []
    for kk in range(4):
        num = em.mul(ws[0], cells[0][kk])
        for c in range(1, 16):
            num = em.mad(ws[c], cells[c][kk], num)
        blended = em.mul(num, i_den)
        taus.append(blended if not taus else em.max(blended, taus[-1]))
    return taus


def emit_profile_tau_at(em: Emitter, taus: list, s: str) -> str:
    """The profile's optical depth at distance s: piecewise linear between FOG_PROFILE_D (from 0 at 0), the last
    slope beyond."""
    knots = (0.0,) + FOG_PROFILE_D
    tk = [0.0] + list(taus)
    sig, tb, kb = em.mul(tk[1], 1.0 / knots[1]), 0.0, 0.0
    for kk in range(1, 4):
        past = em.cmp("oge", s, knots[kk])
        slope = em.mul(em.sub(tk[kk + 1], tk[kk]), 1.0 / (knots[kk + 1] - knots[kk]))
        sig, tb, kb = em.select(past, slope, sig), em.select(past, tk[kk], tb), em.select(past, knots[kk], kb)
    return em.max(em.mad(sig, em.sub(s, kb), tb), 0.0)


def hg_lines(em: Emitter, g: float, mu: str) -> str:
    """HG(g, mu) for a literal g."""
    d = em.mad(mu, -2.0 * g, 1.0 + g * g)
    return em.div((1.0 - g * g) / (4.0 * math.pi), em.mul(d, em.sqrt(d)))


def emit_lamp_texture(em: Emitter, u: str, coords: list) -> str:
    """The cloud's wisps (LAMP_TEX_*) at lattice coordinates coords (3 floats, texels; within +-2^30): 0-1, trilinear
    between the volume's texels, periodic. One load: the texel's record holds its cell's 8 corners."""
    n = LAMP_TEX_N
    shift = n.bit_length() - 1
    idx, fr = [], []
    for x in coords:
        fl = em.unary(27, x)  # Round_ni
        fr.append(em.sub(x, fl))
        whole = em.new(f"fptosi float {fl} to i32")
        idx.append(em.new(f"and i32 {whole}, {n - 1}"))
    zy = em.new(f"add i32 {em.new(f'shl i32 {idx[2]}, {shift}')}, {idx[1]}")
    zyx = em.new(f"add i32 {em.new(f'shl i32 {zy}, {shift}')}, {idx[0]}")
    a = em.new(f"add i32 {em.new(f'shl i32 {zyx}, 3')}, {LAMP_TEX_REGION}")
    ld = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, i32 {a}, "
                "i32 undef, i8 3, i32 4)")
    c = []
    for comp in (0, 1):
        wd = em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {ld}, {comp}')} to i32")
        for sh in (0, 8, 16, 24):
            part = wd if sh == 0 else em.new(f"lshr i32 {wd}, {sh}")
            if sh != 24:
                part = em.new(f"and i32 {part}, 255")
            c.append(em.new(f"uitofp i32 {part} to float"))

    def lerp(lo, hi, f):
        return em.mad(em.sub(hi, lo), f, lo)
    x00, x10 = lerp(c[0], c[1], fr[0]), lerp(c[2], c[3], fr[0])
    x01, x11 = lerp(c[4], c[5], fr[0]), lerp(c[6], c[7], fr[0])
    return em.mul(lerp(lerp(x00, x10, fr[1]), lerp(x01, x11, fr[1]), fr[2]), 1.0 / 255.0)


def emit_lamp_reach(em: Emitter, u: str, mbase: str, w: list, r: str, kr: str) -> str:
    """How far a lamp's light reaches the point at w from it (3 floats in its map's frame, of length r)
    (LAMP_SHADOW_*): its map (mbase, the map's byte address, i32), octahedral, kr = LAMP_SHADOW_N / (2 s) its scale (s
    its zoom); the 4 texels about w (the pair nearest the edge at the map's edge), their b, lo and hi bilinear, then
    1 - b sat((code(r) - lo) / (hi - lo + soft)) (a texel without blocked texels about it has b 0 and codes of 4095:
    beside one with, b is at most the outermost weight, 1 %)."""
    n = LAMP_SHADOW_N
    aw = [em.unary(6, x) for x in w]  # FAbs
    il1 = em.div(1.0, em.max(em.add(em.add(aw[0], aw[1]), aw[2]), 1e-20))
    px, py = em.mul(w[0], il1), em.mul(w[1], il1)
    low = em.cmp("olt", w[2], 0.0)
    sx = em.select(em.cmp("oge", px, 0.0), 1.0, -1.0)
    sy = em.select(em.cmp("oge", py, 0.0), 1.0, -1.0)
    oct_ = [em.select(low, em.mul(em.sub(1.0, em.unary(6, py)), sx), px),
            em.select(low, em.mul(em.sub(1.0, em.unary(6, px)), sy), py)]
    idx, frac = [], []
    for c in (0, 1):
        tc = em.min(em.max(em.mad(oct_[c], kr, n / 2.0 - 0.5), 0.0), n - 1.0)  # (texel space: centres at whole numbers)
        fl = em.min(em.unary(27, tc), n - 2.0)  # Round_ni; the pair fl, fl + 1
        frac.append(em.sub(tc, fl))
        idx.append(em.new(f"fptoui float {fl} to i32"))
    k0 = em.new(f"add i32 {em.new(f'mul i32 {idx[1]}, {n}')}, {idx[0]}")
    a0 = em.new(f"add i32 {mbase}, {em.new(f'shl i32 {k0}, 2')}")
    a1 = em.new(f"add i32 {a0}, {4 * n}")
    words = []
    for a_ in (a0, a1):
        ld = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, i32 {a_}, "
                    "i32 undef, i8 3, i32 4)")
        words += [em.new(f"bitcast float {em.new(f'extractvalue %dx.types.ResRet.f32 {ld}, {c}')} to i32") for c in (0, 1)]
    # (the point's distance as a code: Log2)
    lr = em.mul(em.unary(23, em.mul(em.max(r, LAMP_SHADOW_START_M), 1.0 / LAMP_SHADOW_START_M)), LAMP_SHADOW_PER_OCT)
    fields = []
    for wd in words:
        sh = em.new(f"lshr i32 {wd}, 8")
        fields.append([em.new(f"uitofp i32 {em.new(f'and i32 {wd}, 255')} to float"),
                       em.new(f"uitofp i32 {em.new(f'and i32 {sh}, 4095')} to float"),
                       em.new(f"uitofp i32 {em.new(f'lshr i32 {wd}, 20')} to float")])
    b_, lo, hi = [], [], []
    for out, k in ((b_, 0), (lo, 1), (hi, 2)):
        top = em.mad(em.sub(fields[1][k], fields[0][k]), frac[0], fields[0][k])
        bot = em.mad(em.sub(fields[3][k], fields[2][k]), frac[0], fields[2][k])
        out.append(em.mad(em.sub(bot, top), frac[1], top))
    ramp = em.sat(em.div(em.sub(lr, lo[0]), em.add(em.sub(hi[0], lo[0]), LAMP_SHADOW_SOFT_CODES)))
    return em.sub(1.0, em.mul(em.mul(b_[0], 1.0 / 255.0), ramp))


def emit_lamp_frame(em: Emitter, u: str, index: str, vectors: list) -> tuple:
    """A lamp's map's frame (LAMP_FRAME_*; index: the lamp, an i32 value): each of vectors (3 floats, the world's
    axes) in it, (v . c0, v . c1, v . c2) with c2 = c0 x c1; and the map's zoom s (LAMP_SHADOW_*)."""
    a = em.new(f"add i32 {em.new(f'shl i32 {index}, 5')}, {LAMP_FRAME_REGION}")
    rows = []
    for at, mask in ((a, 15), (em.new(f"add i32 {a}, 16"), 7)):
        ld = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, i32 {at}, "
                    f"i32 undef, i8 {mask}, i32 4)")
        rows.append([em.new(f"extractvalue %dx.types.ResRet.f32 {ld}, {c}") for c in range(4 if mask == 15 else 3)])
    c0, c1 = rows[0][:3], rows[1]
    c2 = [em.sub(em.mul(c0[(c + 1) % 3], c1[(c + 2) % 3]), em.mul(c0[(c + 2) % 3], c1[(c + 1) % 3])) for c in range(3)]
    return ([[em.mad(ck[2], v[2], em.mad(ck[1], v[1], em.mul(ck[0], v[0]))) for ck in (c0, c1, c2)] for v in vectors],
            rows[0][3])


def lamp_record_lines(em: Emitter, u: str, index: str, rec: int) -> list:
    """The 4 floats of lamp record row rec (0-4) of lamp index (an i32 value)."""
    a0 = em.new(f"mul i32 {index}, {LAMP_RECORD}")
    a = em.new(f"add i32 {a0}, {LAMP_REGION + LAMP_HEADER + 16 * rec}")
    r = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {u}, i32 {a}, "
               "i32 undef, i8 15, i32 4)")
    return [em.new(f"extractvalue %dx.types.ResRet.f32 {r}, {k}") for k in range(4)]


def find_merge_colour(ir: Ir) -> dict:
    """ph_volumetric_clouds_merge, in the stock IR: per channel the colour it writes to RT0 before its dither (bases:
    a product with Global[86].x, the scene's pre-exposure), the pixel's position (SV_Position x, y), the scene's
    depth's binding (t0) and the Global cbuffer."""
    stores = {}
    for line in ir.lines:
        if m := STORE.match(line):
            stores[(int(m[1]), int(m[2]))] = m[3]
    glob = sorted((h for h, (_, size) in ir.cbs.items() if size == 4800), key=lambda h: ir.defs[h])
    need(glob, "no Global cbuffer")
    bases = []
    for c in range(3):
        x = stores.get((0, c))
        need(x in ir.binops and ir.binops[x][0] == "fadd", f"RT0.{c}: not a sum (the dither)")
        found = [o for o in ir.binops[x][1:] if ir.binops.get(o, ("",))[0] == "fmul" and any(
            q in ir.extracts and ir.loads.get(ir.extracts[q][0], ("", -1))[1] == 86 and ir.extracts[q][1] == 0
            and ir.loads[ir.extracts[q][0]][0] in glob for q in ir.binops[o][1:])]
        need(len(found) == 1, f"RT0.{c}: {len(found)} products with Global[86].x")
        bases.append(found[0])
    text = "\n".join(ir.lines)
    pos = {int(c): n for n, c in re.findall(r"^\s+(%\d+) = call float @dx\.op\.loadInput\.f32\(i32 4, i32 0, i32 0, "
                                            r"i8 ([01]), i32 undef\)", text, re.M)}
    need(sorted(pos) == [0, 1], "no SV_Position x, y")
    t0 = re.findall(r"^\s+(%\d+) = call %dx\.types\.Handle @dx\.op\.createHandleFromBinding\(i32 217, "
                    r"%dx\.types\.ResBind zeroinitializer, i32 0, i1 false\)", text, re.M)
    need(len(t0) == 1, f"{len(t0)} bindings of t0 (the scene's depth)")
    return {"bases": bases, "pos": (pos[0], pos[1]), "t0": t0[0], "glob": glob[0]}


def glow_frame(gg: Emitter, uav: str, anchor: list, before: tuple | None = None) -> tuple[list, list]:
    """The glow map's plane (a, b, c: y = a + b x + c z in the map's frame) and the offset from a camera-relative
    place to the map's frame (the anchor's place at the read less its place now; before: emit_ground_glow's)."""
    def row(offset):
        return gg.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, "
                      f"i32 {offset}, i32 undef, i8 15, i32 4)")
    pr, ar = row(GLOW_REGION + 32), row(GLOW_REGION + 48)
    plane = [gg.new(f"extractvalue %dx.types.ResRet.f32 {pr}, {c}") for c in range(3)]
    read = [gg.new(f"extractvalue %dx.types.ResRet.f32 {ar}, {c}") for c in range(3)]
    if before is not None:
        old = [before[1], gg.new(f"extractvalue %dx.types.ResRet.f32 {pr}, 3"), gg.new(f"extractvalue %dx.types.ResRet.f32 {ar}, 3")]
        read = [gg.new(f"select i1 {before[0]}, float {read[c]}, float {old[c]}") for c in range(3)]
    return plane, [gg.sub(read[c], anchor[c]) for c in range(3)]


def glow_point(gg: Emitter, uav: str, p: list, frame: tuple, weight: str) -> list[str]:
    """The airport glow map's light at p (camera-relative; frame: glow_frame's) times weight (GLOW_*, LIGHT_POINT's
    comment): the map's value, bilinear in its cell and between its two slices (in k = log(1 + h / GLOW_HEIGHT0) /
    log(GLOW_HEIGHT_BASE); above the top slice falling as 1 / h^2; below the plane as on it), 0 beyond the map
    (fading over its outer GLOW_EDGE_CELLS). Every index is clamped into the map: no read outside GLOW_REGION's
    cells. The fog's light along a view: the sum over the view's pieces (each weighted by its share of what the fog
    scatters toward the eye) times lost (1 - the view's transmittance) times strength / 4 pi."""
    plane, off = frame
    n, top = GLOW_N, GLOW_HEIGHT0 * (GLOW_HEIGHT_BASE ** (GLOW_SLICES - 1) - 1.0)
    total = [None] * 3
    q = [gg.add(p[c], off[c]) for c in range(3)]
    f = [gg.mad(q[c], 1.0 / GLOW_CELL_M, n / 2 - 0.5) for c in (0, 2)]
    edge = gg.sat(gg.mul(gg.min(gg.min(f[0], gg.sub(n - 1.0, f[0])), gg.min(f[1], gg.sub(n - 1.0, f[1]))),
                         1.0 / GLOW_EDGE_CELLS))
    cl = [gg.min(gg.max(x, 0.0), n - 1.0) for x in f]
    ic = [gg.new(f"fptoui float {x} to i32") for x in cl]
    fr = [gg.sub(cl[c], gg.new(f"uitofp i32 {ic[c]} to float")) for c in range(2)]
    hp = gg.max(gg.sub(q[1], gg.mad(plane[2], q[2], gg.mad(plane[1], q[0], plane[0]))), 0.0)
    uc = gg.min(gg.mul(gg.unary(23, gg.mad(hp, 1.0 / GLOW_HEIGHT0, 1.0)), 1.0 / math.log2(GLOW_HEIGHT_BASE)),
                GLOW_SLICES - 1.0)
    k0 = gg.new(f"fptoui float {uc} to i32")
    k = gg.new(f"select i1 {gg.new(f'icmp ugt i32 {k0}, {GLOW_SLICES - 2}')}, i32 {GLOW_SLICES - 2}, i32 {k0}")
    fk = gg.sub(uc, gg.new(f"uitofp i32 {k} to float"))
    over = gg.div(top, gg.max(hp, top))
    wp = gg.mul(gg.mul(edge, gg.mul(over, over)), weight)
    row = gg.new(f"add i32 {gg.new(f'mul i32 {k}, {n}')}, {ic[0]}")
    cell = gg.new(f"add i32 {gg.new(f'mul i32 {row}, {n}')}, {ic[1]}")
    addr = gg.new(f"add i32 {gg.new(f'shl i32 {cell}, 4')}, {GLOW_REGION + GLOW_HEADER}")
    gu, gv = gg.sub(1.0, fr[0]), gg.sub(1.0, fr[1])
    bil = [gg.mul(gu, gv), gg.mul(fr[0], gv), gg.mul(gu, fr[1]), gg.mul(fr[0], fr[1])]
    for s, ws in ((0, gg.mul(gg.sub(1.0, fk), wp)), (1, gg.mul(fk, wp))):
        a = addr if s == 0 else gg.new(f"add i32 {addr}, {16 * n * n}")
        quad = gg.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, "
                      f"i32 {a}, i32 undef, i8 15, i32 4)")
        for c in range(4):
            w = gg.new(f"bitcast float {gg.new(f'extractvalue %dx.types.ResRet.f32 {quad}, {c}')} to i32")
            ex = gg.new(f"lshr i32 {w}, 27")
            e = gg.new(f"shl i32 {gg.new(f'add i32 {ex}, {127 - GLOW_PACK_BIAS}')}, 23")
            wt = gg.mul(gg.mul(bil[c], ws), gg.new(f"bitcast i32 {e} to float"))
            for ch in range(3):
                sh = w if ch == 0 else gg.new(f"lshr i32 {w}, {9 * ch}")
                v = gg.new(f"uitofp i32 {gg.new(f'and i32 {sh}, 511')} to float")
                total[ch] = gg.mul(v, wt) if total[ch] is None else gg.mad(v, wt, total[ch])
    return total


def glow_lattice_read(em: Emitter, uav: str, head: list, uv: tuple, view: tuple, s1: str, alpha: str) -> list[str]:
    """The airport glow at a pixel from the lattice (GLOW_LAT_*; shaders/src/glow_lattice.hlsl wrote it this frame):
    the four nodes about screen place uv, each at the two depths about the pixel's distance s1 along the node's own
    view, times min(1, alpha / the fog's share there) (alpha: the clouds' at the pixel). head: the lattice's header's
    words 1-3 (the camera above the plane, the plane's slopes); view: Global's rows [134]-[136] (three values each)
    and [170].x, [171].y, the merge's ray's. Every index is clamped into the lattice.
    (Until 17 Dec one depths' coordinate for the four, the pixel's own: the coordinate counts the map's slices a view
    passes, so by the horizon, where the views' ends differ by many, the neighbours were read short of their ends:
    dark and bright lines along the horizon, captures 1612-1616.)"""
    eye_h, pb, pc = head
    rows, r170x, r171y = view
    nx, ny, kn = FOG_PROFILE_N[0], FOG_PROFILE_N[1], GLOW_LAT_K

    def slices(h):
        x = em.max(h, -GLOW_LAT_BELOW_M)
        mag = em.mul(em.unary(23, em.mad(em.unary(6, x), 1.0 / GLOW_HEIGHT0, 1.0)), 1.0 / math.log2(GLOW_HEIGHT_BASE))
        return em.select(em.cmp("olt", x, 0.0), em.sub(0.0, mag), mag)
    by_distance = em.mul(em.unary(23, em.mad(s1, 1.0 / GLOW_LAT_S0, 1.0)),
                         GLOW_LAT_K1 * math.log(2.0) / math.log(1.0 + LAMP_S_END / GLOW_LAT_S0))
    eye_k = slices(eye_h)
    cells, fr, part_ray = [], [], []
    for axis, (x, n) in enumerate(zip(uv, (nx, ny))):
        gc = em.max(em.min(em.mad(x, float(n), -0.5), n - 1.0), 0.0)
        i0 = em.new(f"fptoui float {gc} to i32")
        i1 = em.new(f"select i1 {em.new(f'icmp ult i32 {i0}, {n - 1}')}, i32 {em.new(f'add i32 {i0}, 1')}, i32 {i0}")
        cells.append((i0, i1))
        fr.append(em.sub(gc, em.new(f"uitofp i32 {i0} to float")))
        # the nodes' views' parts: the row's share of the unnormalised ray (the merge's own: rows[0] ax + rows[1] ay
        # + rows[2]) at the node's centre
        both = []
        for i in (i0, i1):
            centre = em.new(f"uitofp i32 {i} to float")
            if axis == 0:
                a_ = em.div(em.mad(centre, 2.0 / n, 1.0 / n - 1.0), r170x)
                both.append([em.mul(rows[0][c], a_) for c in range(3)])
            else:
                a_ = em.div(em.mad(centre, -2.0 / n, 1.0 - 1.0 / n), r171y)
                both.append([em.mad(rows[1][c], a_, rows[2][c]) for c in range(3)])
        part_ray.append(both)
    gu, gv = em.sub(1.0, fr[0]), em.sub(1.0, fr[1])
    bil = [em.mul(gu, gv), em.mul(fr[0], gv), em.mul(gu, fr[1]), em.mul(fr[0], fr[1])]
    total = [None] * 4
    for n_, (jy, ix) in enumerate(((0, 0), (0, 1), (1, 0), (1, 1))):
        # the node's view's climb per metre above the plane, the depths' coordinate of the pixel's distance along it
        du = [em.add(part_ray[0][ix][c], part_ray[1][jy][c]) for c in range(3)]
        il = em.unary(25, em.max(em.mad(du[2], du[2], em.mad(du[1], du[1], em.mul(du[0], du[0]))), 1e-30))
        rise = em.mul(em.sub(du[1], em.mad(pc, du[2], em.mul(pb, du[0]))), il)
        q = em.mad(em.unary(6, em.sub(slices(em.mad(s1, rise, eye_h)), eye_k)), GLOW_LAT_BETA, by_distance)
        qc = em.min(em.max(q, 0.0), kn - 1.0)
        k0 = em.new(f"fptoui float {em.min(qc, kn - 2.0)} to i32")
        fk = em.sub(qc, em.new(f"uitofp i32 {k0} to float"))
        w_near = em.sub(1.0, fk)
        koff = em.new(f"add i32 {em.new(f'shl i32 {k0}, 4')}, {GLOW_LAT_REGION + GLOW_LAT_HEADER}")
        node = em.new(f"add i32 {em.new(f'mul i32 {cells[1][jy]}, {nx}')}, {cells[0][ix]}")
        a = em.new(f"add i32 {em.new(f'mul i32 {node}, {kn * 16}')}, {koff}")
        for step, wk in ((0, em.mul(bil[n_], w_near)), (16, em.mul(bil[n_], fk))):
            at = a if step == 0 else em.new(f"add i32 {a}, {step}")
            r = em.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {uav}, "
                       f"i32 {at}, i32 undef, i8 15, i32 4)")
            for c in range(4):
                v = em.new(f"extractvalue %dx.types.ResRet.f32 {r}, {c}")
                total[c] = em.mul(v, wk) if total[c] is None else em.mad(v, wk, total[c])
    part = em.min(em.div(em.max(em.min(alpha, 1.0 - 1e-6), 0.0), em.max(total[3], 1e-6)), 1.0)
    return [em.mul(total[c], part) for c in range(3)]


def patch_lamp_merge(text: str) -> tuple[str, str]:
    """ph_volumetric_clouds_merge with the aircraft's lights alone (apply_lamp_merge; the build applies them
    through patch_fog_scale's lamps, the one patch of the merge)."""
    ir = Ir(text)
    what = apply_lamp_merge(ir)
    return finish(ir, debug_uav=True), what


def apply_lamp_merge(ir: Ir) -> str:
    """ph_volumetric_clouds_merge (full resolution, after the cloud renderer and the scene's lighting), the
    aircraft's lights in the fog: with graphics DebugCapture OWN_LIGHTS_BIT and the debug buffer bound (64), and a
    fresh lamps' table with lamps in it (LAMP_REGION, the tracer's of this frame: else nothing more is read), per
    pixel the light the lamps scatter toward the camera in the fog between the camera and the scene's depth (t0) is
    added to the merge's colour before its dither (in the scene's units: times Global[86].x, as the sim's own
    beams); the merge's alpha (how much of the scene the clouds hide) is unchanged, so the light isn't dimmed by fog
    behind it. The fog: the profile (FOG_PROFILE_REGION) at the pixel (emit_profile_taus: smooth over 4 x 4 cells,
    cells weighted by how far they see, near surfaces filled with the fog at the camera from the lamps' header),
    monotone and at most the clouds' own optical depth at the pixel (-ln(1 - their alpha)); a monotone cubic along
    the view. No fog (the profile's last depth under LAMP_TAU_MIN): no lamp is read.
    Per lamp (q its place from the camera, R its range, the ray d, s0 = d.q; its record's rows): in reach when the
    view's stretch [0, s1] comes within R of it. Then
      - its glow (LAMP_GLOW_*): its power the part of its beam that scatters before the airframe (the tracer's
        probes), its source along a spot's beam, windowed by its range;
      - if the view crosses its widened cone within its range: the light that scattered more than once there,
        LAMP_SAMPLES points at equal angles from the lamp (h^2 = |q|^2 - s0^2 + c, c its falloff's constant);
      - if it crosses the cone itself: the light that scattered once, the same way.
    Each sample: sigma(s) e^-tau(s) win (the sim's window sat(1 - (d^2 / R^2)^2)^2), the cone sat(dot(axis, toward
    its apex) z + w)^3 (a disk's apex behind it, and only the half space in front of it), the falloff
    (d^2 + c) / (max(d - r, 0)^2 + c) over the sampling's own 1 / (d^2 + c), e^-tau_l p0 (once: LAMP_PHASE; tau_l
    = tau(s) / s times the distance to the lamp) or the bounced light's terms (LAMP_MS_*), times how far the lamp
    reaches toward it (its shadow map, LAMP_SHADOW_*), times the cloud's wisps there (LAMP_TEX_*: each half of the
    stretch its own point). Exactly stock otherwise (branches around it all).
    Every use of the merge's colour takes the light, patch_fog_scale's grid too: see-through surfaces drawn later
    (the engines' spinning fans, 24 Nov: black over the lit fog) are fogged with the lit fog's colour. (Its colour over
    the clouds' alpha can't overstate it: a surface in front of the scene takes it times its own fog, at most that
    alpha.)"""
    assert LAMP_SAMPLES == 4
    f_lshr = lambda w: f"lshr i32 {w}, 16"  # noqa: E731
    site = find_merge_colour(ir)
    g, bases = site["glob"], site["bases"]
    at = max(ir.defs[b] for b in bases) + 1
    _, cloud_alpha = merge_colour(ir)
    need(ir.defs[cloud_alpha] < at, f"{cloud_alpha}: the clouds' alpha after their colour")
    for b in bases:
        need(all(i >= at for i in ir.users(b)), f"{b}: used before the last channel's colour")
    head = block_of(ir, at)
    k = at
    while not re.match(r"\s+(br|ret|switch) ", ir.lines[k]):
        k += 1
    zero = "0.000000e+00"
    U = "%mod.lm.u"
    # ---- the switch
    em = Emitter("lm.")
    flags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    on = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, {OWN_LIGHTS_BIT}')}, 0")
    bound = em.new(f"icmp ne i32 {em.new(f'and i32 {flags}, 64')}, 0")
    go = em.new(f"and i1 {on}, {bound}")
    # ---- the lamps' header: fresh, with lamps?
    hd = Emitter("lm.h.")
    hd.lines += capture_uav_lines("lm")
    frame = hd.new(f"and i32 {hd.new(f'lshr i32 {flags}, 16')}, 65535")

    def header(e, row, mask=15):
        return e.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {U}, "
                     f"i32 {LAMP_REGION + 16 * row}, i32 undef, i8 {mask}, i32 4)")
    h0 = header(hd, 0)
    stamp = hd.new(f"bitcast float {hd.new(f'extractvalue %dx.types.ResRet.f32 {h0}, 0')} to i32")
    count = hd.new(f"bitcast float {hd.new(f'extractvalue %dx.types.ResRet.f32 {h0}, 1')} to i32")
    glow_k = hd.max(hd.new(f"extractvalue %dx.types.ResRet.f32 {h0}, 2"), 0.0)  # (the glow's strength, C42)
    # (the texture's, C44)
    tex_k = hd.min(hd.max(hd.new(f"extractvalue %dx.types.ResRet.f32 {h0}, 3"), 0.0), LAMP_TEX_MAX)
    sset = hd.new(f"icmp ne i32 {hd.new(f'and i32 {stamp}, {LAMP_STAMP_BIT}')}, 0")
    written = hd.new(f"and i32 {stamp}, 65535")
    age = hd.new(f"and i32 {hd.new(f'sub i32 {frame}, {written}')}, 65535")
    fresh = hd.new(f"and i1 {sset}, {hd.new(f'icmp ule i32 {age}, {LAMP_FRESH_FRAMES}')}")
    big = hd.new(f"icmp ugt i32 {count}, {LAMP_MAX}")
    n = hd.new(f"select i1 {big}, i32 {LAMP_MAX}, i32 {count}")
    some = hd.new(f"icmp ne i32 {n}, 0")
    hd.lines.append(f"  %mod.lmn.has = and i1 {fresh}, {some}")
    # the airport glow map: on, uploaded, its anchor's place fresh and of this map
    # (read only with the bit set: an add-on without the map has a smaller buffer; else the lamps' header again)
    g_bit = hd.new(f"icmp ne i32 {hd.new(f'and i32 {flags}, {GROUND_GLOW_BIT}')}, 0")
    gh = hd.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {U}, "
                f"i32 {hd.new(f'select i1 {g_bit}, i32 {GLOW_REGION}, i32 {LAMP_REGION}')}, i32 undef, i8 15, i32 4)")
    ga = hd.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {U}, "
                f"i32 {hd.new(f'select i1 {g_bit}, i32 {LIGHT_ANCHOR}, i32 {LAMP_REGION}')}, i32 undef, i8 15, i32 4)")
    g_magic = hd.new(f"bitcast float {hd.new(f'extractvalue %dx.types.ResRet.f32 {gh}, 0')} to i32")
    g_serial = hd.new(f"bitcast float {hd.new(f'extractvalue %dx.types.ResRet.f32 {gh}, 1')} to i32")
    g_strength = hd.max(hd.new(f"extractvalue %dx.types.ResRet.f32 {gh}, 2"), 0.0)
    g_anchor = [hd.new(f"extractvalue %dx.types.ResRet.f32 {ga}, {c}") for c in range(3)]
    g_mark = hd.new(f"bitcast float {hd.new(f'extractvalue %dx.types.ResRet.f32 {ga}, 3')} to i32")
    g_age = hd.new(f"and i32 {hd.new(f'sub i32 {frame}, {g_mark}')}, 65535")
    # (the anchor's mark: this map's serial, or the one before's while the new anchor hasn't written: the header's
    # serial word holds both, the map before's in its high half, 0 for none)
    g_m16 = hd.new(f"lshr i32 {g_mark}, 16")
    g_was = hd.new(f"lshr i32 {g_serial}, 16")
    hd.lines.append(f"  %mod.lmn.gnew = icmp eq i32 {g_m16}, {hd.new(f'and i32 {g_serial}, 65535')}")
    g_old = hd.new(f"and i1 {hd.new(f'icmp eq i32 {g_m16}, {g_was}')}, {hd.new(f'icmp ne i32 {g_was}, 0')}")
    hd.lines.append(f"  %mod.lmn.gser = or i1 %mod.lmn.gnew, {g_old}")
    g_h3 = hd.new(f"extractvalue %dx.types.ResRet.f32 {gh}, 3")
    g_ok = [g_bit,
            hd.new(f"icmp eq i32 {g_magic}, {GLOW_MAGIC}"),
            "%mod.lmn.gser",
            hd.new(f"icmp ule i32 {g_age}, {GLOW_FRESH_FRAMES}"), hd.cmp("ogt", g_strength, 0.0)]
    g_all = g_ok[0]
    for x in g_ok[1:-1]:
        g_all = hd.new(f"and i1 {g_all}, {x}")
    hd.lines.append(f"  %mod.lmn.gmap = and i1 {g_all}, {g_ok[-1]}")
    hd.lines.append("  %mod.lmn.any = or i1 %mod.lmn.has, %mod.lmn.gmap")
    # the glow's lattice: written lately (GLOW_LAT_*; without it the view is walked through the map, as before it)
    lh = hd.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {U}, "
                f"i32 {hd.new(f'select i1 {g_bit}, i32 {GLOW_LAT_REGION}, i32 {LAMP_REGION}')}, i32 undef, i8 15, i32 4)")
    l_w0 = hd.new(f"bitcast float {hd.new(f'extractvalue %dx.types.ResRet.f32 {lh}, 0')} to i32")
    l_head = [hd.new(f"extractvalue %dx.types.ResRet.f32 {lh}, {c}") for c in range(1, 4)]
    l_age = hd.new(f"and i32 {hd.new(f'sub i32 {frame}, {l_w0}')}, 65535")
    l_ok = hd.new(f"and i1 {hd.new(f'icmp eq i32 {hd.new(f_lshr(l_w0))}, {GLOW_LAT_MAGIC16}')}, "
                  f"{hd.new(f'icmp ule i32 {l_age}, {GLOW_LAT_FRESH_FRAMES}')}")
    hd.lines.append(f"  %mod.lmn.glat = and i1 %mod.lmn.gmap, {l_ok}")
    hd.lines.append("  %mod.lmn.gnl = xor i1 %mod.lmn.glat, true")
    hd.lines.append("  %mod.lmn.gwalk = and i1 %mod.lmn.gmap, %mod.lmn.gnl")
    # the profile's cells resolved by the add-on's pass (FOG_RES_*): there and written lately
    r_bit = hd.new(f"icmp ne i32 {hd.new(f'and i32 {flags}, {FOG_RES_BIT}')}, 0")
    rh = hd.new(f"call %dx.types.ResRet.f32 @dx.op.rawBufferLoad.f32(i32 139, %dx.types.Handle {U}, "
                f"i32 {hd.new(f'select i1 {r_bit}, i32 {FOG_RES_REGION}, i32 {LAMP_REGION}')}, i32 undef, i8 1, i32 4)")
    r_w0 = hd.new(f"bitcast float {hd.new(f'extractvalue %dx.types.ResRet.f32 {rh}, 0')} to i32")
    r_age = hd.new(f"and i32 {hd.new(f'sub i32 {frame}, {r_w0}')}, 65535")
    r_ok = hd.new(f"and i1 {hd.new(f'icmp eq i32 {hd.new(f_lshr(r_w0))}, {FOG_RES_MAGIC16}')}, "
                  f"{hd.new(f'icmp ule i32 {r_age}, {LAMP_FRESH_FRAMES}')}")
    hd.lines.append(f"  %mod.lmn.pres = and i1 {r_bit}, {r_ok}")
    # ---- per pixel: the ray, the scene's depth, the fog
    pg = Emitter("lm.p.")
    h1 = header(pg, 1)
    tex_o = [pg.new(f"extractvalue %dx.types.ResRet.f32 {h1}, {c}") for c in range(3)]
    near_sigma = pg.max(pg.new(f"extractvalue %dx.types.ResRet.f32 {h1}, 3"), 0.0)  # (FOG_NEAR_FILL_M)
    h2 = header(pg, 2, 1)
    mark_f = pg.new(f"extractvalue %dx.types.ResRet.f32 {h2}, 0")
    mark_i = pg.new(f"bitcast float {mark_f} to i32")
    marked = pg.new(f"icmp eq i32 {mark_i}, {LAMP_TEX_MAGIC}")
    tex_a = pg.select(marked, tex_k, 0.0)  # (no volume yet: no texture)
    px, py = site["pos"]
    r105 = pg.load(g, 105)
    u = pg.mul(px, pg.ext(r105, 2))
    v = pg.mul(py, pg.ext(r105, 3))
    nx = pg.mad(u, 2.0, -1.0)
    ny = pg.mad(v, -2.0, 1.0)
    ax_ = pg.div(nx, pg.ext(pg.load(g, 170), 0))
    ay_ = pg.div(ny, pg.ext(pg.load(g, 171), 1))
    rows = [pg.load(g, 134 + r) for r in range(3)]
    du = [pg.mad(pg.ext(rows[1], c), ay_, pg.mad(pg.ext(rows[0], c), ax_, pg.ext(rows[2], c))) for c in range(3)]
    ln = pg.sqrt(pg.mad(du[2], du[2], pg.mad(du[1], du[1], pg.mul(du[0], du[0]))))
    il = pg.div(1.0, ln)
    d = [pg.mul(du[c], il) for c in range(3)]
    dh = pg.new(f"call %dx.types.Handle @dx.op.annotateHandle(i32 216, %dx.types.Handle {site['t0']}, "
                "%dx.types.ResourceProperties { i32 2, i32 1033 })")
    dims = pg.new(f"call %dx.types.Dimensions @dx.op.getDimensions(i32 72, %dx.types.Handle {dh}, i32 0)")
    txy, dimf = [], []
    for c, uv in enumerate((u, v)):
        dim = pg.new(f"uitofp i32 {pg.new(f'extractvalue %dx.types.Dimensions {dims}, {c}')} to float")
        dimf.append(dim)
        txy.append(pg.new(f"fptoui float {pg.min(pg.mul(uv, dim), pg.sub(dim, 0.5))} to i32"))
    zt = pg.new(f"call %dx.types.ResRet.f32 @dx.op.textureLoad.f32(i32 66, %dx.types.Handle {dh}, i32 0, "
                f"i32 {txy[0]}, i32 {txy[1]}, i32 undef, i32 undef, i32 undef, i32 undef)")
    z = pg.new(f"extractvalue %dx.types.ResRet.f32 {zt}, 0")
    r168 = pg.load(g, 168)
    zv = pg.div(pg.ext(r168, 3), pg.max(pg.sub(z, pg.ext(r168, 2)), 1e-12))
    s1 = pg.min(pg.mul(zv, ln), LAMP_S_END)
    # (no cloud at the pixel and no fog at the camera: nothing to light; out before the profile's 32 reads)
    tau_px = pg.mul(pg.unary(23, pg.max(pg.sub(1.0, cloud_alpha), 1e-6)), -math.log(2.0))  # Log (base 2)
    tau_px = pg.max(tau_px, pg.mul(near_sigma, pg.min(s1, FOG_NEAR_FILL_M)))
    pg.lines.append(f"  %mod.lmn.mist = fcmp fast ogt float {tau_px}, {f32(LAMP_TAU_MIN)}")
    px_end = len(pg.lines)
    vl = Emitter("vl.")
    # (named: the test seeds them)
    for nm, x in (("lu", u), ("lv", v), ("ls", s1), ("lal", cloud_alpha),
                  *[(f"lr{r}{c}", vl.ext(rows[r], c)) for r in range(3) for c in range(3)],
                  ("l170", vl.ext(vl.load(g, 170), 0)), ("l171", vl.ext(vl.load(g, 171), 1)),
                  *[(f"lh{c}", l_head[c]) for c in range(3)]):
        vl.lines.append(f"  %mod.lmn.{nm} = fadd fast float {x}, 0.000000e+00")
    for c, x in enumerate(glow_lattice_read(
            vl, U, [f"%mod.lmn.lh{c}" for c in range(3)], ("%mod.lmn.lu", "%mod.lmn.lv"),
            ([[f"%mod.lmn.lr{r}{c}" for c in range(3)] for r in range(3)], "%mod.lmn.l170", "%mod.lmn.l171"),
            "%mod.lmn.ls", "%mod.lmn.lal")):
        vl.lines.append(f"  %mod.lmn.vl{c} = fadd fast float {x}, 0.000000e+00")
    assert FOG_PROFILE_SMOOTH
    p_old, p_res = Emitter("lm.po."), Emitter("lm.pr.")
    for k_, x in enumerate(emit_profile_taus(p_old, U, (u, v), s1, frame, near_sigma, FOG_PROFILE_SMOOTH)[0]):
        p_old.lines.append(f"  %mod.lmn.to{k_} = fadd fast float {x}, 0.000000e+00")
    for k_, x in enumerate(emit_profile_resolved(p_res, U, (u, v), s1)):
        p_res.lines.append(f"  %mod.lmn.tr{k_} = fadd fast float {x}, 0.000000e+00")
    taus = [f"%mod.lmn.tp{k_}" for k_ in range(4)]
    # ... at most the clouds' own optical depth at this pixel, -ln(1 - alpha) (the merge's: the cloud renderer's at
    # its full resolution, in front of the scene's surface): where a cloud bank or a wisp ends between the profile's
    # cells, the light ends with the cloud the camera sees (24 Nov, captures 1052-1059: cell-sized steps there); at
    # least the fog at the camera to min(s1, FOG_NEAR_FILL_M) (the clouds' opacity has the profile's gap there)
    taus = [pg.min(x, tau_px) for x in taus]
    for k_, x in enumerate(taus):  # (named: the test reads them)
        pg.lines.append(f"  %mod.lmn.tau{k_} = fadd fast float {x}, 0.000000e+00")
    taus = [f"%mod.lmn.tau{k_}" for k_ in range(4)]
    knots = (0.0,) + FOG_PROFILE_D
    tk = [0.0] + taus
    slopes = [pg.mul(pg.sub(tk[i + 1], tk[i]), 1.0 / (knots[i + 1] - knots[i])) for i in range(4)]
    pg.lines.append(f"  %mod.lmn.fog = fcmp fast ogt float {taus[3]}, {f32(LAMP_TAU_MIN)}")
    # (the profile's largest extinction, for the stretches' bounds, LAMP_CULL)
    sig_max = pg.mul(pg.max(pg.max(slopes[0], slopes[1]), pg.max(slopes[2], slopes[3])), LAMP_SIGMA_BOUND)
    floor_ = pg.div(LAMP_FLOOR, pg.max(pg.ext(pg.load(g, 86), 0), 1e-9))  # (in the scene's units)
    glowing = pg.cmp("ogt", glow_k, 0.0)
    tex_max = pg.add(tex_a, 1.0)
    # the samples' place in their shares of the angle: the middles (LAMP_SAMPLE_AT; no jitter)
    pg.lines.append(f"  %mod.lmn.xi = fadd fast float {f32(LAMP_SAMPLE_AT)}, 0.000000e+00")
    # the texture's coordinates along the view: s times this, plus its offset (LAMP_TEX_ROT, texels)
    tex_r = [pg.mul(pg.mad(d[2], row[2], pg.mad(d[1], row[1], pg.mul(d[0], row[0]))), 1.0 / LAMP_TEX_TEXEL_M)
             for row in LAMP_TEX_ROT]
    # (the streaks: the lattice's direction along the view less its part along g)
    h3 = header(pg, 3, 7)
    tex_g = [pg.new(f"extractvalue %dx.types.ResRet.f32 {h3}, {c}") for c in range(3)]
    along = pg.mad(tex_r[2], tex_g[2], pg.mad(tex_r[1], tex_g[1], pg.mul(tex_r[0], tex_g[0])))
    tex_d = [pg.sub(tex_r[c], pg.mul(along, tex_g[c])) for c in range(3)]

    # (the monotone cubic's slopes at the knots, FOG_PROFILE_SMOOTH: the weighted harmonic mean of the segments'
    # slopes, 0 where one is flat; at 0 the first segment's, at the last knot the last segment's)
    hk = [knots[i + 1] - knots[i] for i in range(4)]
    tang = [slopes[0]]
    for k_ in range(1, 4):
        w1, w2 = 2 * hk[k_] + hk[k_ - 1], hk[k_] + 2 * hk[k_ - 1]
        both = pg.new(f"and i1 {pg.cmp('ogt', slopes[k_ - 1], 0.0)}, {pg.cmp('ogt', slopes[k_], 0.0)}")
        hm = pg.div(w1 + w2, pg.add(pg.div(w1, pg.max(slopes[k_ - 1], 1e-12)), pg.div(w2, pg.max(slopes[k_], 1e-12))))
        tang.append(pg.select(both, hm, 0.0))
    tang.append(slopes[3])

    def fog_at(em, s):
        """The profile's extinction and optical depth at s (FOG_PROFILE_SMOOTH: the monotone cubic, beyond the last
        knot its last slope; else piecewise linear)."""
        if not FOG_PROFILE_SMOOTH:
            sig, tb, kb = slopes[0], 0.0, 0.0
            for kk in range(1, 4):
                past = em.cmp("oge", s, knots[kk])
                sig, tb, kb = em.select(past, slopes[kk], sig), em.select(past, tk[kk], tb), em.select(past, knots[kk], kb)
            return sig, em.max(em.mad(sig, em.sub(s, kb), tb), 0.0)
        y0, y1, m0, m1, x0, ih, hh = tk[0], tk[1], tang[0], tang[1], 0.0, 1.0 / hk[0], hk[0]
        for kk in range(1, 4):
            past = em.cmp("oge", s, knots[kk])
            y0, y1 = em.select(past, tk[kk], y0), em.select(past, tk[kk + 1], y1)
            m0, m1 = em.select(past, tang[kk], m0), em.select(past, tang[kk + 1], m1)
            x0, ih, hh = em.select(past, knots[kk], x0), em.select(past, 1.0 / hk[kk], ih), em.select(past, hk[kk], hh)
        t = em.sat(em.mul(em.sub(s, x0), ih))
        t2 = em.mul(t, t)
        t3 = em.mul(t2, t)
        dy = em.sub(y1, y0)
        # tau = y0 + dy (3t^2 - 2t^3) + h (m0 (t^3 - 2t^2 + t) + m1 (t^3 - t^2)); sigma its derivative
        tau = em.add(em.mad(dy, em.mad(t3, -2.0, em.mul(t2, 3.0)), y0),
                     em.mul(hh, em.mad(m0, em.add(em.mad(t2, -2.0, t3), t), em.mul(m1, em.sub(t3, t2)))))
        sig = em.add(em.mul(em.mul(dy, em.mad(t2, -6.0, em.mul(t, 6.0))), ih),
                     em.mad(m0, em.mad(t2, 3.0, em.mad(t, -4.0, 1.0)), em.mul(m1, em.mad(t2, 3.0, em.mul(t, -2.0)))))
        beyond = em.cmp("ogt", s, knots[4])
        tau = em.select(beyond, em.mad(slopes[3], em.sub(s, knots[4]), tk[4]), tau)
        sig = em.select(beyond, slopes[3], sig)
        return em.max(sig, 0.0), em.max(tau, 0.0)

    def fog_inverse(em, target):
        """Where the profile's optical depth reaches target (its inverse)."""
        sig, tb, kb = slopes[0], 0.0, 0.0
        for kk in range(1, 4):
            past = em.cmp("oge", target, tk[kk])
            sig, tb, kb = em.select(past, slopes[kk], sig), em.select(past, tk[kk], tb), em.select(past, knots[kk], kb)
        return em.mad(em.sub(target, tb), em.div(1.0, em.max(sig, 1e-6)), kb)

    def fog_linear(em, s):
        """The optical depth at s that fog_inverse inverts: linear between the knots."""
        sig, tb, kb = slopes[0], 0.0, 0.0
        for kk in range(1, 4):
            past = em.cmp("oge", s, knots[kk])
            sig, tb, kb = em.select(past, slopes[kk], sig), em.select(past, tk[kk], tb), em.select(past, knots[kk], kb)
        return em.max(em.mad(sig, em.sub(s, kb), tb), 0.0)
    # the glow's per-pixel part: the cloud's extinction near the camera, the diffusion length, the points
    # (the cloud's start along the view, where its optical depth reaches LAMP_GLOW_ENTRY, and its extinction over
    # the LAMP_GLOW_SIGMA_M past it: in cloud, at the camera; a cloud bank ahead, there; at least the fog record's
    # around the aircraft, near_sigma)
    s_e = pg.min(pg.max(fog_inverse(pg, LAMP_GLOW_ENTRY), 0.0), s1)
    sig_g = pg.max(pg.mul(pg.sub(fog_at(pg, pg.add(s_e, LAMP_GLOW_SIGMA_M))[1], fog_at(pg, s_e)[1]),
                          1.0 / LAMP_GLOW_SIGMA_M), 1e-3)
    sig_g = pg.max(sig_g, near_sigma)
    isig = pg.div(1.0, sig_g)
    dd = pg.mul(isig, 1.0 / (3.0 * (1.0 - LAMP_GLOW_G)))  # the diffusion length
    dd2 = pg.mul(pg.mul(dd, dd), LAMP_GLOW_NEAR * LAMP_GLOW_NEAR)
    reach_s = pg.min(pg.mul(isig, LAMP_GLOW_SOURCE_MFP), LAMP_GLOW_SHIFT_MAX)  # (the source's place along a free beam)
    e_tot = pg.exp2(pg.mul(fog_at(pg, s1)[1], NEG_LOG2E))
    lost = pg.sub(1.0, e_tot)
    # (the lamp's power factor carries LAMP_GLOW / (LAMP_GLOW_SAMPLES 16 pi^2): the tracer's)
    wg = pg.mul(pg.div(lost, dd), glow_k)
    nsig_l2 = pg.mul(sig_g, NEG_LOG2E)
    gpts = []
    for i in range(LAMP_GLOW_SAMPLES):
        ui = (i + 0.5) / LAMP_GLOW_SAMPLES  # (fixed: the glow is smooth; jittered, it was grain)
        ti = pg.mul(pg.unary(23, pg.max(pg.sub(1.0, pg.mul(lost, ui)), 1e-30)), -math.log(2.0))
        si = pg.min(pg.max(fog_inverse(pg, ti), 0.0), s1)
        gpts.append([pg.mul(si, d[c]) for c in range(3)])
    # ---- per lamp: in reach when the view's stretch comes within its range
    lp = Emitter("lm.l.")
    j, acc = "%mod.lmn.j", [f"%mod.lmn.a{c}" for c in range(3)]
    q = lamp_record_lines(lp, U, j, 0)
    s0 = lp.mad(q[2], d[2], lp.mad(q[1], d[1], lp.mul(q[0], d[0])))
    qq = lp.mad(q[2], q[2], lp.mad(q[1], q[1], lp.mul(q[0], q[0])))
    rr = lp.mul(q[3], q[3])
    sc = lp.min(lp.max(s0, 0.0), s1)
    near2 = lp.mad(sc, lp.mad(s0, -2.0, sc), qq)  # (|q - sc d|^2)
    lp.lines.append(f"  %mod.lmn.reach = fcmp fast olt float {near2}, {rr}")
    # ---- a lamp in reach
    lm = Emitter("lm.m.")
    ax = lamp_record_lines(lm, U, j, 1)
    col = lamp_record_lines(lm, U, j, 2)
    fo = lamp_record_lines(lm, U, j, 3)   # (a disk's apex offset, the falloff's constant, the source's radius, disk)
    pr = lamp_record_lines(lm, U, j, 4)   # (the probes' length, the glow's power factor, its map, the probes' open part)
    # (the ray's distance from the lamp, squared: from the foot of the perpendicular, not |q|^2 - s0^2, whose
    # float32 difference is percents of a small falloff constant for a view just past the lamp)
    foot = [lm.sub(q[c], lm.mul(s0, d[c])) for c in range(3)]
    hq = lm.mad(foot[2], foot[2], lm.mad(foot[1], foot[1], lm.mul(foot[0], foot[0])))
    irr = lm.div(1.0, lm.max(rr, 1e-6))
    mbase = lm.new(f"bitcast float {pr[2]} to i32")
    zc, wc = ax[3], col[3]
    spot = lm.cmp("ogt", zc, 1e-3)
    iz = lm.div(1.0, lm.max(zc, 1e-3))
    off, cfall, rsrc = lm.max(fo[0], 0.0), lm.max(fo[1], 1e-4), lm.max(fo[2], 0.0)
    disk = lm.cmp("ogt", fo[3], 0.5)
    # (a glow that counts, LAMP_GLOW_CUT, while the glow is on at all)
    lm.lines.append(f"  %mod.lmn.gon = and i1 {lm.cmp('ogt', pr[1], 0.0)}, {glowing}")
    # the glow: the part of the beam that scatters before the airframe (the probes: the open part all of it, the
    # rest over its length), its source along a spot's beam (no farther than half a blocked beam's length), within
    # the lamp's range as its direct light; a point light: the part of it the camera sees
    gl = Emitter("lm.g.")
    open_ = gl.sat(pr[3])
    plen = gl.max(pr[0], 0.0)
    part = gl.mad(gl.sub(1.0, open_), gl.sub(1.0, gl.exp2(gl.mul(plen, nsig_l2))), open_)
    cap = gl.select(gl.cmp("ogt", open_, 0.0), 1e9, gl.mul(plen, 0.5))
    sh = gl.select(spot, gl.add(s_e, gl.min(reach_s, cap)), 0.0)
    src = [gl.sub(q[c], gl.mul(ax[c], sh)) for c in range(3)]
    ksum = None
    for pt in gpts:
        v_ = [gl.sub(pt[c], src[c]) for c in range(3)]
        r2 = gl.mad(v_[2], v_[2], gl.mad(v_[1], v_[1], gl.mul(v_[0], v_[0])))
        r = gl.sqrt(r2)
        kk_ = gl.mul(gl.exp2(gl.mul(r, -1.0 / LAMP_GLOW_LENGTH * math.log2(math.e))),
                     gl.unary(25, gl.add(r2, dd2)))  # Rsqrt
        vq = [gl.sub(pt[c], q[c]) for c in range(3)]
        wq = gl.mul(gl.mad(vq[2], vq[2], gl.mad(vq[1], vq[1], gl.mul(vq[0], vq[0]))), irr)
        wqs = gl.sat(gl.sub(1.0, gl.mul(wq, wq)))
        kk_ = gl.mul(kk_, gl.mul(wqs, wqs))
        ksum = kk_ if ksum is None else gl.add(ksum, kk_)
    gl.lines.append(f"  %mod.lmn.gv = fmul fast float {gl.mul(gl.mul(ksum, pr[1]), wg)}, {part}")
    # ---- (after the glow) the stretches
    lm_glow_end = len(lm.lines)  # (the lamp's block ends here; what follows is the middle block's)
    # the light already at the pixel: the lamps before this one (brighter), its own glow; the lamp's brightest channel
    acc_max = lm.max(lm.max(acc[0], acc[1]), acc[2])
    col_max = lm.max(lm.max(col[0], col[1]), col[2])
    there = lm.max(lm.mul(lm.mad(col_max, "%mod.lmn.ga", acc_max), LAMP_CULL), floor_)
    # the sampling: equal angles about the lamp, h^2 = (the ray's distance from it)^2 + the falloff's constant
    h = lm.sqrt(lm.add(hq, cfall))
    ih = lm.div(1.0, h)
    # the cone's apex: the lamp, a disk's behind it along its axis (aa = |axis|^2)
    aa = lm.mad(ax[2], ax[2], lm.mad(ax[1], ax[1], lm.mul(ax[0], ax[0])))
    off_aa = lm.mul(off, aa)
    off2_aa = lm.mul(off, off_aa)
    da0 = lm.mad(q[2], ax[2], lm.mad(q[1], ax[1], lm.mul(q[0], ax[0])))  # (q.axis)
    dax = lm.mad(d[2], ax[2], lm.mad(d[1], ax[1], lm.mul(d[0], ax[0])))  # (d.axis)
    # the ray's stretch in the cone (beam direction a = -axis, cos half-angle c, from the apex p = q + off axis):
    # (s a.d - p.a)^2 >= c^2 |s d - p|^2 ahead of the apex; the light that scattered once there (c0 = -w / z, the
    # cone's edge), the light that scattered more in the widened cone (LAMP_MS_WIDEN_MAX); wide cones
    # (LAMP_CONE_WIDE) and point lights: all of it
    al = lm.sub(0.0, dax)
    be = lm.sub(0.0, lm.add(da0, off_aa))
    s0p = lm.mad(off, dax, s0)                               # (d.p)
    qqp = lm.add(lm.mad(lm.mul(off, 2.0), da0, qq), off2_aa)  # (|p|^2)
    c0 = lm.select(spot, lm.mul(lm.sub(0.0, wc), iz), -1.0)
    c_ms = lm.sub(1.0, lm.mul(lm.sub(1.0, c0), LAMP_MS_WIDEN_MAX))
    half_r = lm.sqrt(lm.max(lm.sub(rr, hq), 0.0))  # (half the ray's chord through the lamp's range)
    # (the whole stretch behind the cone, LAMP_BEHIND_MARGIN: n(s) = (p - s d).axis = s al - be)
    # (... over the part of the stretch within the lamp's range, [sa, sb]: the stretches' points are all there)
    sa = lm.min(lm.max(lm.sub(s0, half_r), 0.0), s1)
    sb = lm.min(lm.max(lm.add(s0, half_r), 0.0), s1)
    nbe = lm.sub(0.0, be)
    n_max = lm.max(lm.mad(sa, al, nbe), lm.mad(sb, al, nbe))
    sp = lm.min(lm.max(s0p, sa), sb)
    p_min2 = lm.max(lm.mad(sp, lm.mad(s0p, -2.0, sp), qqp), 1e-6)
    p_max2 = lm.max(lm.max(lm.mad(sa, lm.mad(s0p, -2.0, sa), qqp), lm.mad(sb, lm.mad(s0p, -2.0, sb), qqp)), 1e-6)
    cc_b = lm.mul(n_max, lm.unary(25, lm.select(lm.cmp("ogt", n_max, 0.0), p_min2, p_max2)))  # Rsqrt
    widen_b = lm.min(lm.mad(lm.mul(sig_max, q[3]), LAMP_MS_SPREAD * LAMP_MS_TRANSPORT, 1.0), LAMP_MS_WIDEN_MAX)
    lit_from = lm.sub(1.0, lm.mul(lm.sub(1.0, c0), widen_b))
    lm.lines.append(f"  %mod.lmn.hb = or i1 {lm.new(f'xor i1 {spot}, true')}, "
                    f"{lm.cmp('oge', lm.add(cc_b, LAMP_BEHIND_MARGIN), lit_from)}")
    lm_pre_end = len(lm.lines)  # (the middle block ends here; the stretch's interval is the next block's)

    def interval(cosc):
        """[lo, hi] within [0, s1] where the ray is in the cone of cos half-angle cosc (lo = hi: nowhere)."""
        c2 = lm.mul(cosc, cosc)
        A = lm.sub(lm.mul(al, al), c2)
        B = lm.mul(lm.sub(lm.mul(c2, s0p), lm.mul(al, be)), 2.0)
        C = lm.sub(lm.mul(be, be), lm.mul(c2, qqp))
        disc = lm.sub(lm.mul(B, B), lm.mul(lm.mul(A, C), 4.0))
        sq = lm.sqrt(lm.max(disc, 0.0))
        neg = lm.cmp("olt", A, 0.0)
        i2a = lm.div(0.5, lm.select(neg, lm.min(A, -1e-6), lm.max(A, 1e-6)))
        ra = lm.mul(lm.sub(lm.sub(0.0, B), sq), i2a)
        rb = lm.mul(lm.sub(sq, B), i2a)
        r1, r2 = lm.min(ra, rb), lm.max(ra, rb)
        real = lm.cmp("oge", disc, 0.0)
        fwd = lm.cmp("ogt", al, 0.0)
        # A > 0 (the ray's direction within the double cone's angle): from r2 on (along the beam), or up to r1
        # (against it); no roots: the whole line in the double cone, the forward half (s al >= be)
        hs = lm.div(be, lm.select(lm.cmp("olt", lm.unary(6, al), 1e-6), 1e-6, al))
        lo_open = lm.select(fwd, lm.select(real, r2, hs), -1e9)
        hi_open = lm.select(fwd, 1e9, lm.select(real, r1, hs))
        # A < 0: the chord [r1, r2] if it's ahead of the apex (its middle: s al - be >= 0), else nowhere
        ahead = lm.cmp("oge", lm.sub(lm.mul(lm.mul(lm.add(r1, r2), 0.5), al), be), 0.0)
        chord = lm.new(f"and i1 {real}, {ahead}")
        lo = lm.select(neg, lm.select(chord, r1, 1e9), lo_open)
        hi = lm.select(neg, lm.select(chord, r2, -1e9), hi_open)
        wide = lm.cmp("olt", cosc, LAMP_CONE_WIDE)
        lo = lm.select(wide, 0.0, lm.min(lm.max(lo, 0.0), s1))
        hi = lm.select(wide, s1, lm.max(lm.min(hi, s1), lo))
        # ... and within the lamp's range (the sphere of radius R about it: s0 -+ sqrt(R^2 - h^2)); beyond, its window
        # is 0 (the Fenix's spots of 4-6 m range at its landing lights: samples over their whole cone, nearly all
        # outside, gave the diagonal hatch back, 25 Nov)
        lo = lm.min(lm.max(lo, lm.sub(s0, half_r)), s1)
        hi = lm.max(lm.min(hi, lm.add(s0, half_r)), lo)
        return lo, hi
    lo_m, hi_m = interval(c_ms)
    # (a stretch under LAMP_STRETCH_MIN: nothing to see, its samples saved; most lamps in reach miss the view)
    lm.lines.append(f"  %mod.lmn.hm = fcmp fast ogt float {lm.sub(hi_m, lo_m)}, {f32(LAMP_STRETCH_MIN)}")

    def places(e: Emitter, lo, hi) -> tuple:
        """LAMP_SAMPLES points at equal angles (the middles of their shares) in [lo, hi]: per point its distance
        along the view, the vector to the lamp and its length, the cosine to the cone's axis from its apex, the
        window (a disk's half space in it), the falloff over the sampling's own, the cosine of the scattering angle;
        and the angle the stretch spans."""
        tha = e.unary(17, e.mul(e.sub(lo, s0), ih))  # Atan
        thb = e.unary(17, e.mul(e.sub(hi, s0), ih))
        dth = e.sub(thb, tha)
        pts = []
        for i in range(LAMP_SAMPLES):
            frac = e.mul(e.add("%mod.lmn.xi", float(i)), 1.0 / LAMP_SAMPLES)
            th = e.mad(dth, frac, tha)
            s = e.min(e.max(e.mad(h, e.unary(14, th), s0), lo), hi)  # Tan
            vv_ = [e.sub(q[c], e.mul(s, d[c])) for c in range(3)]
            vv = e.max(e.mad(vv_[2], vv_[2], e.mad(vv_[1], vv_[1], e.mul(vv_[0], vv_[0]))), 1e-6)
            ivd = e.unary(25, vv)  # Rsqrt
            dist = e.mul(vv, ivd)
            # the cone: toward its apex, p - x = (q - x) + off axis
            da = e.mad(ax[2], vv_[2], e.mad(ax[1], vv_[1], e.mul(ax[0], vv_[0])))
            cc = e.mul(e.add(da, off_aa), e.unary(25, e.max(e.add(e.mad(e.mul(off, 2.0), da, vv), off2_aa), 1e-6)))
            front = e.select(e.new(f"and i1 {disk}, {e.cmp('ole', da, 0.0)}"), 0.0, 1.0)  # (a disk: in front of it)
            wr = e.mul(vv, irr)
            win = e.sat(e.sub(1.0, e.mul(wr, wr)))
            win = e.mul(e.mul(win, win), front)
            # the falloff over the sampling's own: (d^2 + c) / (max(d - r, 0)^2 + c)
            tr = e.max(e.sub(dist, rsrc), 0.0)
            fall = e.div(e.add(vv, cfall), e.mad(tr, tr, cfall))
            # (the scattering angle's cosine: d . (q - x) / |q - x|)
            mu = e.mul(e.mad(d[2], vv_[2], e.mad(d[1], vv_[1], e.mul(d[0], vv_[0]))), ivd)
            pts.append({"s": s, "vv_": vv_, "dist": dist, "cc": cc, "win": win, "fall": fall, "mu": mu})
        return dth, pts

    def knot_before(e: Emitter, s) -> str:
        """The profile's optical depth at the last knot before s: e^-tau(s) is at most e^ minus this."""
        tb = 0.0
        for kk in range(1, 5):
            tb = e.select(e.cmp("oge", s, knots[kk]), tk[kk], tb)
        return tb

    def light(e: Emitter, lo, hi, dth, pts, phases, once: bool) -> str:
        """The stretch's light from its points and their phases: once (in the cone) or more (the bounced light, in
        the widened cone), each point as far as the lamp reaches toward it (its shadow map) and times the cloud's
        wisps (each half of the stretch at its own point), times the step's weight."""
        def cube(x):
            return e.mul(e.mul(x, x), x)
        # (the airframe, below: in the lamp's map's frame, LAMP_FRAME_*, the view's direction and the lamp's place;
        # the map's scale from its zoom)
        (fd, fq), zoom = emit_lamp_frame(e, U, j, [d, q[:3]])
        kr = e.div(LAMP_SHADOW_N / 2.0, e.max(zoom, 1e-3))
        fs = []
        for i, pt in enumerate(pts):
            sig, tau = fog_at(e, pt["s"])
            tl = e.mul(e.mul(tau, e.div(1.0, e.max(pt["s"], 0.5))), pt["dist"])
            ev = e.exp2(e.mul(tau, NEG_LOG2E))
            e1 = e.exp2(e.mul(tl, NEG_LOG2E))
            if once:
                lit = e.mul(e.mul(cube(e.sat(e.mad(pt["cc"], zc, wc))), phases[i]), e1)
            else:
                ems = e.mul(e.mul(e.sub(1.0, e1), LAMP_MS_WEIGHT),
                            e.exp2(e.mul(tl, -LAMP_MS_DECAY * math.log2(math.e))))
                widen = e.min(e.mad(tl, LAMP_MS_SPREAD * LAMP_MS_TRANSPORT, 1.0), LAMP_MS_WIDEN_MAX)
                ccw = e.sub(1.0, e.div(e.sub(1.0, pt["cc"]), widen))
                lit = e.mul(e.mul(cube(e.sat(e.mad(ccw, zc, wc))), phases[i]), ems)
            f = e.mul(e.mul(e.mul(e.mul(sig, ev), lit), pt["win"]), pt["fall"])
            # (the airframe: as far as the lamp reaches toward the point, from the lamp: s d - q, in the map's frame)
            fs.append(e.mul(f, emit_lamp_reach(e, U, mbase, [e.sub(e.mul(pt["s"], fd[c]), fq[c]) for c in range(3)],
                                               pt["dist"], kr)))
        # the cloud's wisps (LAMP_TEX_*): the stretch's two halves, each at the middle of its two samples; less the
        # longer the stretch (it averages them)
        amp = e.mul(tex_a, e.sqrt(e.div(LAMP_TEX_FEATURE_M, e.max(e.sub(hi, lo), LAMP_TEX_FEATURE_M))))
        total = None
        for half in (0, 1):
            sm = e.mul(e.add(pts[2 * half]["s"], pts[2 * half + 1]["s"]), 0.5)
            n_ = emit_lamp_texture(e, U, [e.mad(sm, tex_d[c], tex_o[c]) for c in range(3)])
            part_ = e.mul(e.add(fs[2 * half], fs[2 * half + 1]),
                          e.max(e.mad(e.mad(n_, 2.0, -1.0), amp, 1.0), 0.0))
            total = part_ if total is None else e.add(total, part_)
        return e.mul(total, e.mul(e.mul(dth, ih), 1.0 / LAMP_SAMPLES))
    # the widened cone's stretch: its points and the most they can give (LAMP_CULL)
    mm = Emitter("lm.b.")
    dth_m, pts_m = places(mm, lo_m, hi_m)
    phases_m, most = [], None
    for pt in pts_m:
        tb = knot_before(mm, pt["s"])
        tl_max = mm.mul(sig_max, pt["dist"])  # (the light's path: at most the largest extinction along its length)
        widen_max = mm.min(mm.mad(tl_max, LAMP_MS_SPREAD * LAMP_MS_TRANSPORT, 1.0), LAMP_MS_WIDEN_MAX)
        cone_max = mm.sat(mm.mad(mm.sub(1.0, mm.div(mm.sub(1.0, pt["cc"]), widen_max)), zc, wc))
        cone_max = mm.mul(mm.mul(cone_max, cone_max), cone_max)
        phases_m.append(hg_lines(mm, LAMP_MS_G, pt["mu"]))
        x = mm.mul(mm.mul(mm.exp2(mm.mul(tb, NEG_LOG2E)), cone_max),
                   mm.mul(mm.mul(phases_m[-1], mm.min(tl_max, LAMP_MS_EMS_MAX)), mm.mul(pt["win"], pt["fall"])))
        most = x if most is None else mm.add(most, x)
    most = mm.mul(mm.mul(most, mm.mul(sig_max, LAMP_MS_WEIGHT / LAMP_SAMPLES)), mm.mul(mm.mul(dth_m, ih), mm.mul(tex_max, col_max)))
    mm.lines.append(f"  %mod.lmn.bm = fmul fast float {most}, 1.000000e+00")
    mm.lines.append(f"  %mod.lmn.hf = fcmp fast oge float %mod.lmn.bm, {there}")
    mf = Emitter("lm.w.")
    mf.lines.append(f"  %mod.lmn.msv = fadd fast float {light(mf, lo_m, hi_m, dth_m, pts_m, phases_m, False)}, 0.000000e+00")
    # ... the cone's own stretch (within the widened one's)
    mj = Emitter("lm.j.")
    lm_mid_end = len(lm.lines)
    lo_o, hi_o = interval(c0)
    mj.lines += lm.lines[lm_mid_end:]
    del lm.lines[lm_mid_end:]
    mj.lines.append(f"  %mod.lmn.ho = fcmp fast ogt float {mj.sub(hi_o, lo_o)}, {f32(LAMP_STRETCH_MIN)}")
    mo = Emitter("lm.o.")
    dth_o, pts_o = places(mo, lo_o, hi_o)
    phases_o, most = [], None
    for pt in pts_o:
        p0 = None
        for gg, wt in LAMP_PHASE:
            term = mo.mul(hg_lines(mo, gg, pt["mu"]), wt)
            p0 = term if p0 is None else mo.add(p0, term)
        phases_o.append(p0)
        cone = mo.sat(mo.mad(pt["cc"], zc, wc))
        x = mo.mul(mo.mul(mo.exp2(mo.mul(knot_before(mo, pt["s"]), NEG_LOG2E)), mo.mul(mo.mul(cone, cone), cone)),
                   mo.mul(p0, mo.mul(pt["win"], pt["fall"])))
        most = x if most is None else mo.add(most, x)
    most = mo.mul(mo.mul(most, mo.mul(sig_max, 1.0 / LAMP_SAMPLES)), mo.mul(mo.mul(dth_o, ih), mo.mul(tex_max, col_max)))
    mo.lines.append(f"  %mod.lmn.bo = fmul fast float {most}, 1.000000e+00")
    mo.lines.append(f"  %mod.lmn.hg = fcmp fast oge float %mod.lmn.bo, {there}")
    mq = Emitter("lm.q.")
    mq.lines.append(f"  %mod.lmn.ov = fadd fast float {light(mq, lo_o, hi_o, dth_o, pts_o, phases_o, True)}, 0.000000e+00")
    fin = Emitter("lm.f.")
    amount = fin.add(fin.add("%mod.lmn.msb", "%mod.lmn.oa"), "%mod.lmn.ga")
    contrib = [fin.mul(col[c], amount) for c in range(3)]
    lamp_lines, mid_lines, midb_lines = lm.lines[:lm_glow_end], lm.lines[lm_glow_end:lm_pre_end], lm.lines[lm_pre_end:]
    # (the airport glow's points and the fog's share, named: its test seeds them)
    pg.lines.append(f"  %mod.lmn.lost = fadd fast float {lost}, {zero}")
    px_lines, pf_lines = pg.lines[:px_end], pg.lines[px_end:]
    gg = Emitter("gg.")
    # (its own pieces of the view. In u, the share of what the fog scatters toward the eye that lies before a place
    # (0 at the camera, 1 at the view's end), the view is cut at i / its shares' number and where it crosses a
    # slice's height above the lights' plane. A loop, once a piece: from b (0 at first) to the nearest cut after
    # it, the next share's boundary or a slice's; the piece's point at its middle in u, its weight its length in
    # u. Each pass takes a share's boundary or a slice's cut beyond b: at most GLOW_VIEW_PIECES passes (the count
    # ends it too). The names: the test seeds and reads them.)
    g_frame = glow_frame(gg, U, g_anchor, before=("%mod.lmn.gnew", g_h3))
    g_plane, g_off = g_frame
    gg.lines.append(f"  %mod.lmn.gend = fadd fast float {s1}, 0.000000e+00")
    eye_h = gg.sub(g_off[1], gg.mad(g_plane[2], g_off[2], gg.mad(g_plane[1], g_off[0], g_plane[0])))
    gg.lines.append(f"  %mod.lmn.ghe = fadd fast float {eye_h}, 0.000000e+00")
    rise = gg.sub(d[1], gg.mad(g_plane[2], d[2], gg.mul(g_plane[1], d[0])))
    gg.lines.append(f"  %mod.lmn.grise = fadd fast float {rise}, 0.000000e+00")
    rise = gg.select(gg.cmp("olt", gg.mul("%mod.lmn.grise", "%mod.lmn.grise"), 1e-12), 1e-6, "%mod.lmn.grise")
    irise = gg.div(1.0, rise)
    ilost = gg.div(1.0, gg.max("%mod.lmn.lost", 1e-30))
    cuts = []
    for k_ in range(1, GLOW_SLICES):
        sk = gg.min(gg.max(gg.mul(gg.sub(GLOW_HEIGHT0 * (GLOW_HEIGHT_BASE ** k_ - 1.0), "%mod.lmn.ghe"), irise), 0.0),
                    "%mod.lmn.gend")
        gg.lines.append(f"  %mod.lmn.vu{k_} = call float @dx.op.unary.f32(i32 7, float "
                        f"{gg.mul(gg.sub(1.0, gg.exp2(gg.mul(fog_linear(gg, sk), NEG_LOG2E))), ilost)})")
        cuts.append(f"%mod.lmn.vu{k_}")
    # (the view's shares: GLOW_VIEW_SAMPLES, fewer for a short view, GLOW_SHARE_M)
    shares = gg.min(gg.max(gg.add(gg.unary(27, gg.mul("%mod.lmn.gend", 1.0 / GLOW_SHARE_M)), 1.0), 1.0),
                    float(GLOW_VIEW_SAMPLES))
    gg.lines.append(f"  %mod.lmn.vfn = fadd fast float {shares}, 0.000000e+00")
    gg.lines.append(f"  %mod.lmn.vifn = fdiv fast float {f32(1.0)}, %mod.lmn.vfn")
    gv = Emitter("gv.")
    ns = gv.select(gv.cmp("oge", "%mod.lmn.vfi", "%mod.lmn.vfn"), 1.0, gv.mul("%mod.lmn.vfi", "%mod.lmn.vifn"))
    nx = ns
    for u_ in cuts:
        nx = gv.min(nx, gv.select(gv.cmp("ogt", u_, "%mod.lmn.vb"), u_, 1.0))
    gv.lines.append(f"  %mod.lmn.vnx = fadd fast float {nx}, 0.000000e+00")
    gv.lines.append(f"  %mod.lmn.vfi1 = select i1 {gv.cmp('oge', '%mod.lmn.vnx', ns)}, float "
                    f"{gv.add('%mod.lmn.vfi', 1.0)}, float %mod.lmn.vfi")
    gv.lines.append("  %mod.lmn.vw = fsub fast float %mod.lmn.vnx, %mod.lmn.vb")
    um = gv.mul(gv.add("%mod.lmn.vnx", "%mod.lmn.vb"), 0.5)
    ti = gv.mul(gv.unary(23, gv.max(gv.sub(1.0, gv.mul("%mod.lmn.lost", um)), 1e-30)), -math.log(2.0))
    gv.lines.append(f"  %mod.lmn.vs = call float @dx.op.binary.f32(i32 36, float "
                    f"{gv.max(fog_inverse(gv, ti), 0.0)}, float %mod.lmn.gend)")
    for c in range(3):
        gv.lines.append(f"  %mod.lmn.vp{c} = fmul fast float %mod.lmn.vs, {d[c]}")
    g_light = glow_point(gv, U, [f"%mod.lmn.vp{c}" for c in range(3)], g_frame, "%mod.lmn.vw")
    for c in range(3):
        gv.lines.append(f"  %mod.lmn.vq{c} = fadd fast float %mod.lmn.va{c}, {g_light[c]}")
    gv.lines.append("  %mod.lmn.vn1 = add i32 %mod.lmn.vn, 1")
    gv.lines.append(f"  %mod.lmn.vmore = and i1 {gv.cmp('olt', '%mod.lmn.vnx', 1.0)}, "
                    f"{gv.new(f'icmp ult i32 %mod.lmn.vn1, {GLOW_VIEW_PIECES}')}")
    gx = Emitter("gx.")
    g_scale = gx.mul(gx.mul(g_strength, "%mod.lmn.lost"), 1.0 / (4.0 * math.pi))
    for c in range(3):
        gx.lines.append(f"  %mod.lmn.vx{c} = fmul fast float %mod.lmn.vq{c}, {g_scale}")
    GG, GL, GX, PFJ = "%mod.gg.go", "%mod.gg.loop", "%mod.gg.end", "%mod.lm.pfj"
    PV, VL = "%mod.lm.pv", "%mod.vl.go"
    PR, PO, PT = "%mod.lm.pr", "%mod.lm.po", "%mod.lm.pt"
    MIDB = "%mod.lm.midb"
    # ---- the blocks: head -> go (the header) -> px (the pixel: cloud or fog there?) -> pv (the glow's lattice
    # there?) -> vl.go (its light; no lamps: done) -> pf -> pr (the profile's resolved cells) or po (its cells as the
    # cloud renderer left them) -> pt -> gg.go (no lattice: the view walked) ->
    # lamp -> lmg.go (the glow) -> mid (behind the cone: lend) -> midb -> lmm.go (the widened stretch's points and bound) -> lmf.go (its light) ->
    # mjoin -> lmo.go (the cone's stretch's points and bound) -> lmp.go (its light) -> lend -> next -> done -> join
    # (the rest of head)
    G, PX, PF, LOOP, LAMP, GLOW, MID, MS, MSF, MJOIN, ONCE, ONCEF, LEND, NEXT, DONE, JOIN = (
        "%mod.lm.go", "%mod.lm.px", "%mod.lm.pf", "%mod.lm.loop", "%mod.lm.lamp", "%mod.lmg.go", "%mod.lm.mid",
        "%mod.lmm.go", "%mod.lmf.go", "%mod.lm.mjoin", "%mod.lmo.go", "%mod.lmp.go", "%mod.lm.lend", "%mod.lm.next",
        "%mod.lm.done", "%mod.lm.join")
    out = em.lines + [f"  br i1 {go}, label {G}, label {JOIN}", "", f"{G[1:]}:"] + hd.lines + [
        f"  br i1 %mod.lmn.any, label {PX}, label {DONE}", "", f"{PX[1:]}:"] + px_lines + [
        f"  br i1 %mod.lmn.mist, label {PV}, label {DONE}", "", f"{PV[1:]}:",
        f"  br i1 %mod.lmn.glat, label {VL}, label {PF}", "", f"{VL[1:]}:"] + vl.lines + [
        f"  br i1 %mod.lmn.has, label {PF}, label {DONE}", "", f"{PF[1:]}:",
        *[f"  %mod.lmn.vk{c} = phi float [ %mod.lmn.vl{c}, {VL} ], [ {zero}, {PV} ]" for c in range(3)],
        f"  br i1 %mod.lmn.pres, label {PR}, label {PO}", "", f"{PR[1:]}:"] + p_res.lines + [
        f"  br label {PT}", "", f"{PO[1:]}:"] + p_old.lines + [
        f"  br label {PT}", "", f"{PT[1:]}:",
        *[f"  %mod.lmn.tp{k_} = phi float [ %mod.lmn.tr{k_}, {PR} ], [ %mod.lmn.to{k_}, {PO} ]" for k_ in range(4)],
    ] + pf_lines + [
        f"  br i1 %mod.lmn.gwalk, label {GG}, label {PFJ}", "", f"{GG[1:]}:"] + gg.lines + [
        f"  br label {GL}", "", f"{GL[1:]}:",
        f"  %mod.lmn.vb = phi float [ %mod.lmn.vnx, {GL} ], [ {zero}, {GG} ]",
        f"  %mod.lmn.vfi = phi float [ %mod.lmn.vfi1, {GL} ], [ {f32(1.0)}, {GG} ]",
        f"  %mod.lmn.vn = phi i32 [ %mod.lmn.vn1, {GL} ], [ 0, {GG} ]",
        *[f"  %mod.lmn.va{c} = phi float [ %mod.lmn.vq{c}, {GL} ], [ {zero}, {GG} ]" for c in range(3)],
    ] + gv.lines + [
        f"  br i1 %mod.lmn.vmore, label {GL}, label {GX}", "", f"{GX[1:]}:"] + gx.lines + [
        f"  br label {PFJ}", "", f"{PFJ[1:]}:",
        *[f"  %mod.lmn.gg{c} = phi float [ %mod.lmn.vx{c}, {GX} ], [ %mod.lmn.vk{c}, {PT} ]" for c in range(3)],
        "  %mod.lmn.lgo = and i1 %mod.lmn.fog, %mod.lmn.has",
        f"  br i1 %mod.lmn.lgo, label {LOOP}, label {DONE}", "", f"{LOOP[1:]}:",
        f"  {j} = phi i32 [ 0, {PFJ} ], [ %mod.lmn.j1, {NEXT} ]",
        *[f"  {acc[c]} = phi float [ {zero}, {PFJ} ], [ %mod.lmn.b{c}, {NEXT} ]" for c in range(3)],
    ] + lp.lines + [f"  br i1 %mod.lmn.reach, label {LAMP}, label {NEXT}", "", f"{LAMP[1:]}:"] + lamp_lines + [
        f"  br i1 %mod.lmn.gon, label {GLOW}, label {MID}", "", f"{GLOW[1:]}:"] + gl.lines + [
        f"  br label {MID}", "", f"{MID[1:]}:",
        f"  %mod.lmn.ga = phi float [ %mod.lmn.gv, {GLOW} ], [ {zero}, {LAMP} ]"] + mid_lines + [
        f"  br i1 %mod.lmn.hb, label {MIDB}, label {LEND}", "", f"{MIDB[1:]}:"] + midb_lines + [
        f"  br i1 %mod.lmn.hm, label {MS}, label {LEND}", "", f"{MS[1:]}:"] + mm.lines + [
        f"  br i1 %mod.lmn.hf, label {MSF}, label {MJOIN}", "", f"{MSF[1:]}:"] + mf.lines + [
        f"  br label {MJOIN}", "", f"{MJOIN[1:]}:",
        f"  %mod.lmn.msa = phi float [ %mod.lmn.msv, {MSF} ], [ {zero}, {MS} ]"] + mj.lines + [
        f"  br i1 %mod.lmn.ho, label {ONCE}, label {LEND}", "", f"{ONCE[1:]}:"] + mo.lines + [
        f"  br i1 %mod.lmn.hg, label {ONCEF}, label {LEND}", "", f"{ONCEF[1:]}:"] + mq.lines + [
        f"  br label {LEND}", "", f"{LEND[1:]}:",
        f"  %mod.lmn.msb = phi float [ %mod.lmn.msa, {ONCEF} ], [ %mod.lmn.msa, {ONCE} ], [ %mod.lmn.msa, {MJOIN} ], "
        f"[ {zero}, {MID} ], [ {zero}, {MIDB} ]",
        f"  %mod.lmn.oa = phi float [ %mod.lmn.ov, {ONCEF} ], [ {zero}, {ONCE} ], [ {zero}, {MJOIN} ], [ {zero}, {MID} ], "
        f"[ {zero}, {MIDB} ]",
    ] + fin.lines + [
        f"  br label {NEXT}", "", f"{NEXT[1:]}:",
        *[f"  %mod.lmn.c{c} = phi float [ {contrib[c]}, {LEND} ], [ {zero}, {LOOP} ]" for c in range(3)],
        *[f"  %mod.lmn.b{c} = fadd fast float {acc[c]}, %mod.lmn.c{c}" for c in range(3)],
        f"  %mod.lmn.j1 = add i32 {j}, 1",
        f"  %mod.lmn.more = icmp ult i32 %mod.lmn.j1, {n}",
        f"  br i1 %mod.lmn.more, label {LOOP}, label {DONE}", "", f"{DONE[1:]}:",
        *[f"  %mod.lmn.la{c} = phi float [ %mod.lmn.b{c}, {NEXT} ], [ {zero}, {PFJ} ], [ {zero}, {VL} ], [ {zero}, {PX} ], "
          f"[ {zero}, {G} ]" for c in range(3)],
        *[f"  %mod.lmn.gd{c} = phi float [ %mod.lmn.gg{c}, {NEXT} ], [ %mod.lmn.gg{c}, {PFJ} ], [ %mod.lmn.vl{c}, {VL} ], "
          f"[ {zero}, {PX} ], [ {zero}, {G} ]" for c in range(3)],
        *[f"  %mod.lmn.l{c} = fadd fast float %mod.lmn.la{c}, %mod.lmn.gd{c}" for c in range(3)],
        f"  br label {JOIN}", "", f"{JOIN[1:]}:",
        *[f"  %mod.lmn.f{c} = phi float [ %mod.lmn.l{c}, {DONE} ], [ {zero}, {head} ]" for c in range(3)],
    ]
    pre_exp = "%mod.lmn.pe"
    out += [f"  %mod.lmn.r86 = call %dx.types.CBufRet.f32 @dx.op.cbufferLoadLegacy.f32(i32 59, "
            f"%dx.types.Handle {g}, i32 86)",
            f"  {pre_exp} = extractvalue %dx.types.CBufRet.f32 %mod.lmn.r86, 0"]
    out += [f"  %mod.lmn.o{c} = call float @dx.op.tertiary.f32(i32 46, float %mod.lmn.f{c}, float {pre_exp}, "
            f"float {bases[c]})" for c in range(3)]
    # the head's successors now come from the join
    edits = []
    for label in sorted(set(re.findall(r"label (%[\w.]+)", ir.lines[k]))):
        i = block_label_at(ir, label) + 1
        while re.match(rf"\s+{V} = phi ", ir.lines[i]):
            new = re.sub(rf"\[ ([^\[\]]+?), {re.escape(head)} \]", rf"[ \1, {JOIN} ]", ir.lines[i])
            if new != ir.lines[i]:
                edits.append((i, new))
            i += 1
    for i, new in edits:
        ir.lines[i] = new
    for c, b in enumerate(bases):
        for i in ir.users(b):
            ir.lines[i] = operand_sub(ir.lines[i], b, f"%mod.lmn.o{c}")
    ir.lines[at:at] = out
    ir.reindex()
    return (f"the aircraft's lights in the fog: {LAMP_SAMPLES} samples per lamp and stretch, the profile's "
            f"{FOG_PROFILE_N[0]} x {FOG_PROFILE_N[1]} cells")


BEAM_ENTRIES = ("ph_deferred_omni_volumetric_spot", "ph_deferred_omni_volumetric_disk",
                "ph_deferred_omni_volumetric_point")


def patch_beam_own(text: str) -> tuple[str, str]:
    """The sim's own light beams (BEAM_ENTRIES: one light a draw, register 0 of its OmniConstant cbuffer; the ortho
    beams aren't touched), a beam per light: while the mod's own lights run (graphics DebugCapture OWN_LIGHTS_BIT) a
    light the mod stands in for (emit_lamp_taken: the candidates' rule, on the light's own flags and place) draws
    only the sim's share of it, 0 within LAMP_FADE_M[0] of the camera (out at once: (0, 0, 0, the shader's own
    alpha), as where its view misses the cone), smoothly all of it at LAMP_FADE_M[1]; every other light, and all
    of them without the mod's lights: exactly stock (times 1). (Until 28 Nov the add-on skipped every draw of the
    spot shader: beams beyond the candidates' distance vanished, and a disk's or point light's beam stayed on top
    of the mod's light.)"""
    ir = Ir(text)
    omni = [h for h, (_, size) in ir.cbs.items() if size == 2560]
    glob = [h for h, (_, size) in ir.cbs.items() if size == 4800]
    need(len(omni) == 1 and len(glob) == 1, f"{len(omni)} OmniConstant and {len(glob)} Global cbuffers")
    at = max(ir.defs[omni[0]], ir.defs[glob[0]]) + 1
    need(block_of(ir, at) == "%0", "the cbuffers' handles aren't in the entry block")
    stores = [(i, m) for i, line in enumerate(ir.lines) if (m := STORE.match(line))]
    need(stores and all(int(m[1]) == 0 and i > at for i, m in stores), "outputs other than SV_Target0, or before the handles")
    alpha = {m[3] for _, m in stores if int(m[2]) == 3}
    need(len(alpha) == 1 and not next(iter(alpha)).startswith("%"), f"the alpha written: {sorted(alpha)}")
    need({int(m[2]) for _, m in stores} == {0, 1, 2, 3}, "not four channels")
    em = Emitter("bk.")
    r0 = em.load(omni[0], 0)
    flags = em.new(f"bitcast float {em.ext(r0, 3)} to i32")
    cam = em.load(glob[0], 132)
    x = [em.sub(em.ext(r0, c), em.ext(cam, c)) for c in range(3)]
    d2 = em.mad(x[2], x[2], em.mad(x[1], x[1], em.mul(x[0], x[0])))
    r2 = em.load(omni[0], 2)
    k = emit_lamp_taken(em, flags, em.ext(r2, 3), d2, [em.ext(r2, c) for c in range(3)], em.ext(em.load(omni[0], 3), 1))
    mflags = em.new(f"bitcast float {em.ext(em.load('%mod.ah', 0), 0)} to i32")
    on = em.new(f"icmp ne i32 {em.new(f'and i32 {mflags}, {OWN_LIGHTS_BIT}')}, 0")
    mine = em.new(f"and i1 {on}, {k['ours']}")
    lines = em.lines + [
        f"  %mod.bkn.keep = select i1 {mine}, float {k['sim']}, float 1.000000e+00",
        "  %mod.bkn.dead = fcmp fast ole float %mod.bkn.keep, 0.000000e+00",
        "  br i1 %mod.bkn.dead, label %mod.bk.zero, label %mod.bk.cont", "", "mod.bk.zero:",
        *[f"  call void @dx.op.storeOutput.f32(i32 5, i32 0, i32 0, i8 {c}, float 0.000000e+00)" for c in range(3)],
        f"  call void @dx.op.storeOutput.f32(i32 5, i32 0, i32 0, i8 3, float {next(iter(alpha))})",
        "  ret void", "", "mod.bk.cont:"]
    edits = []
    for n, (i, m) in enumerate(stores):
        if int(m[2]) < 3:
            edits.append((i, [f"  %mod.bkn.o{n} = fmul fast float {m[3]}, %mod.bkn.keep",
                              f"  call void @dx.op.storeOutput.f32(i32 5, i32 0, i32 0, i8 {m[2]}, float %mod.bkn.o{n})"]))
    # (the entry block's successors now come from its second half)
    for i, line in enumerate(ir.lines):
        if re.match(rf"\s+{V} = phi ", line) and ", %0 ]" in line:
            edits.append((i, [line.replace(", %0 ]", ", %mod.bk.cont ]")]))
    apply_edits(ir, edits)
    ir.lines[at:at] = lines
    ir.reindex()
    return finish(ir), (f"the sim's beam only for lights the mod doesn't stand in for (beyond {LAMP_FADE_M[1]:g} m, "
                        f"fading from {LAMP_FADE_M[0]:g} m), {sum(1 for e in edits if len(e[1]) == 2)} output site(s)")


PATCHES = {"medium": patch_medium, "cloud_ap": patch_cloud_ap, "clouds": patch_clouds,
           "shadow_capture": patch_shadow_capture, "output_capture": patch_output_capture,
           "cloud_gen_capture": patch_cloud_gen_capture, "forward_fog": patch_forward_fog,
           "fog_scale": patch_fog_scale, "cloud_frustum": patch_cloud_frustum,
           "cloud_reproject": patch_cloud_reproject,
           "cloud_light_map": patch_cloud_light_map, "light_list": patch_light_list,
           "beam_own": patch_beam_own, "light_points": patch_light_points}
PARALLEL_MIN_JOBS = 64  # fewer variants are patched in this process
BELOW_NORMAL_PRIORITY_CLASS = 0x4000


def disassemble(blob: Path, dxc: Path) -> str:
    out = subprocess.run([str(dxc), "-dumpbin", str(blob)], capture_output=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        raise PatchError(f"dxc -dumpbin failed: {out.stderr.strip()}")
    return out.stdout


def _process_priority(new: int | None = None) -> int:
    """This process's priority class, set to new if given. Child processes (dxc) inherit a below-normal class."""
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    kernel32.GetPriorityClass.restype = wintypes.DWORD
    kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    process = kernel32.GetCurrentProcess()
    old = kernel32.GetPriorityClass(process)
    if new is not None:
        kernel32.SetPriorityClass(process, new)
    return old


def _lower_priority() -> None:
    _process_priority(BELOW_NORMAL_PRIORITY_CLASS)


def run_jobs(function, jobs: list, workers: int):
    """function(job) for every job, results in order, below normal priority so
    the PC stays usable. In worker processes if workers > 1; if those stop (a
    crash, or they can't even start) the rest run here, one at a time.
    (Not multiprocessing.Pool: it restarts workers that die, without end and
    without an error, and its results never arrive.)"""
    done = 0
    if workers > 1 and len(jobs) >= PARALLEL_MIN_JOBS:
        pool = concurrent.futures.ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"),
                                                      initializer=_lower_priority)
        try:
            for result in pool.map(function, jobs, chunksize=8):
                yield result
                done += 1
        except BrokenProcessPool:
            print(f"The worker processes stopped after {done} of {len(jobs)} shaders: "
                  "patching the rest one at a time, which takes longer ...", file=sys.stderr, flush=True)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    if done == len(jobs):
        return
    before = _process_priority(BELOW_NORMAL_PRIORITY_CLASS)
    try:
        for job in jobs[done:]:
            yield function(job)
    finally:
        _process_priority(before)


def patch_all(keep_ir: bool = False, root: Path | None = None, dxc: Path | None = None,
              strict: bool = True, workers: int | None = None, mod_space: int | None = None,
              developer: bool = True) -> int:
    """Patch every manifest target; returns the number of failures. root holds
    shaders/manifest.json and extracted/ and receives build/ (the project by
    default; the installer passes its work folder and its dxc).
    strict = False: a target the patterns don't recognise (a sim update) is
    reported and skipped, whatever the error.
    workers: processes to use (default: up to 8, one core spare).
    mod_space: the register space of the mod's bindings (default MOD_SPACE); the
    add-on must use the same one (ReShade.ini [ATMOSPHEREMOD] RegisterSpace).
    developer = False: the targets marked "developer" (captures for measuring, nothing users see) are left out, and
    a target's "developer_args" (the light list's capture in cs_ApplyLights): the installer's."""
    root = root or ROOT
    dxc = dxc or find_dxc()
    manifest = json.loads((root / "shaders" / "manifest.json").read_text())
    index = list(csv.DictReader(open(root / "extracted" / "index.csv")))
    jobs = []  # (target, job)
    for target in manifest.get("patches", []):
        if target.get("developer") and not developer:
            continue
        entry = target["entry"]
        blobs = sorted({root / "extracted" / row["path"] for row in index if row["entry"] == entry})
        crcs = target.get("crcs", "all")
        left = target.get("except_crcs", ())  # (variants another entry of this shader patches)
        args = {**target.get("args", {}), **(target.get("developer_args", {}) if developer else {})}
        jobs += [(target, (blob, target.get("kind", "medium"), args, keep_ir, dxc,
                           MOD_SPACE if mod_space is None else mod_space))
                 for blob in blobs if (crcs == "all" or blob.name.split(".")[0] in crcs)
                 and blob.name.split(".")[0] not in left]
    # one patch per output file: two would each write it, and the later one's would win unseen (24 Nov: the
    # aircraft lights' merge, written over by the fog scale's); the cloud renderer's full set goes to its own folder
    seen = {}
    for target, job in jobs:
        out = (("patched" if target.get("lab_only") else "shaders"), target.get("out", ""), Path(job[0]).name)
        need(out not in seen, f"{'/'.join(x for x in out if x)}: patched by two manifest entries "
                              f"({seen.get(out)}, {target.get('kind', 'medium')})")
        seen[out] = target.get("kind", "medium")
    # the cloud renderer's sets of a variant in one job (patch_cloud_sets: one disassembly, the steps they share once)
    merged, cloud_jobs = [], {}  # ([targets], job); blob -> its index in merged
    for target, job in jobs:
        args = job[2]
        if target.get("kind") == "clouds" and not target.get("lab_only") and set(args) <= {"lean", "leave_out"}:
            if job[0] not in cloud_jobs:
                cloud_jobs[job[0]] = len(merged)
                merged.append(([], (job[0], "clouds", {"sets": {}}, *job[3:])))
            targets, cloud_job = merged[cloud_jobs[job[0]]]
            targets.append(target)
            cloud_job[2]["sets"][target.get("out", "")] = \
                tuple(LEAN_LEAVE_OUT if args.get("lean") else ()) + tuple(args.get("leave_out", ()))
        else:
            merged.append(([target], job))
    # (thousands of forward-pass variants: patched and assembled in worker processes)
    if workers is None:
        workers = min(8, max(1, (os.cpu_count() or 2) - 1))
    results = run_jobs(_patch_job, [job for _, job in merged], workers)
    failures, skipped = 0, {}
    try:
        for target, (crc, status, message, code, ir_text) in (
                (t, r) for (targets, _), job_results in zip(merged, results) for t, r in zip(targets, job_results)):
            entry = target["entry"]
            if status == "skip":
                key = entry + (f" ({target['out']})" if target.get("out") else "")
                skipped[key] = skipped.get(key, 0) + 1
                continue
            if status == "error" and strict:
                raise RuntimeError(f"{entry} {crc}:\n{message}")
            if status != "ok":
                print(f"{entry} {crc}: {message.strip()}")
                failures += 1
                continue
            out_dir = root / "build" / ("patched" if target.get("lab_only") else "shaders") / target.get("out", "")
            out_dir.mkdir(parents=True, exist_ok=True)
            if keep_ir:
                ir_dir = root / "build" / "patched" / "ir"
                ir_dir.mkdir(parents=True, exist_ok=True)
                (ir_dir / f"{crc}.ll").write_text(ir_text)
            out = out_dir / f"{crc}.cso"
            out.write_bytes(code)
            print(f"patched {out.relative_to(root)}  <- {entry}: {message}")
    finally:
        results.close()
    for entry, n in skipped.items():
        print(f"{entry}: {n} variant(s) left as they are (the patch doesn't apply to them)")
    return failures


_WORKER_ASSEMBLER = None


def _patch_job(job: tuple) -> list:
    """One target variant (patch_all; also in a worker process), or the cloud renderer's sets of one variant (args
    {"sets": {out: features left out}}, patch_cloud_sets): a list of (crc, status, message, DXIL, IR), one a target,
    status ok, skip, fail or error (an unexpected exception, its traceback in message)."""
    global _WORKER_ASSEMBLER, MOD_SPACE
    blob, kind, args, keep_ir, dxc, MOD_SPACE = job  # (in the job: spawned workers don't see the parent's)
    crc = blob.name.split(".")[0]
    n = len(args["sets"]) if "sets" in args else 1
    if _WORKER_ASSEMBLER is None:
        _WORKER_ASSEMBLER = Assembler(dxc.parent)
    try:
        try:  # (in this process: the same text as dxc -dumpbin, without a process a shader)
            text = _WORKER_ASSEMBLER.disassemble(blob.read_bytes())
        except AssemblyError:
            text = disassemble(blob, dxc)
        if "sets" in args:
            by_set = patch_cloud_sets(text, args["sets"])  # (filled as its branches finish: in args' order here)
            patched = [by_set[name] for name in args["sets"]]
        else:
            patched = [PATCHES[kind](text, **args)]
    except SkipPatch as e:
        return [(crc, "skip", str(e), None, None)] * n
    except PatchError as e:
        return [(crc, "fail", f"NOT PATCHED: {e}", None, None)] * n
    except Exception:
        return [(crc, "error", f"NOT PATCHED: {traceback.format_exc()}", None, None)] * n
    results = []
    for ir_text, summary in patched:
        try:
            code = _WORKER_ASSEMBLER.assemble(ir_text)
        except AssemblyError as e:
            results.append((crc, "fail", str(e), None, None))
            continue
        results.append((crc, "ok", summary, code, ir_text if keep_ir else None))
    return results


# The cloud cbuffer's layout (cloud_prologue_lines): C0..C35, then the cloud constants the add-on computes from them
# (addon/src/cloud_constants.h, generated by tools/gen_cloud_constants.py from cloud_constant_lines).
CLOUD_CONSTANTS = cloud_constant_names()
# (a row more than the constants need, from 26 Nov: the cloud ambient's scale, AMBIENT_FLOAT, after the lamps' floats)
CLOUD_PARAMS_SIZE = max(CLOUD_TUNABLES_SIZE + 16 * -(-len(CLOUD_CONSTANTS) // 4), 16 * (AMBIENT_FLOAT // 4 + 1))
assert CLOUD_TUNABLES_SIZE // 4 + len(CLOUD_CONSTANTS) <= min(LAMP_BEAM_FLOAT, LAMP_GLOW_FLOAT)  # (spare floats)
assert max(LAMP_BEAM_FLOAT, LAMP_GLOW_FLOAT) < CLOUD_PARAMS_SIZE // 4 and LAMP_BEAM_FLOAT != LAMP_GLOW_FLOAT
assert CLOUD_TUNABLES_SIZE // 4 + len(CLOUD_CONSTANTS) <= AMBIENT_FLOAT < CLOUD_PARAMS_SIZE // 4
assert AMBIENT_FLOAT not in (LAMP_BEAM_FLOAT, LAMP_GLOW_FLOAT)
assert SOLID_EDGE_FLOAT not in (LAMP_BEAM_FLOAT, LAMP_GLOW_FLOAT, LAMP_TEX_FLOAT, AMBIENT_FLOAT)
assert CLOUD_TUNABLES_SIZE // 4 + len(CLOUD_CONSTANTS) <= SOLID_EDGE_FLOAT < CLOUD_PARAMS_SIZE // 4
assert LAMP_TEX_FLOAT not in (LAMP_BEAM_FLOAT, LAMP_GLOW_FLOAT, AMBIENT_FLOAT) and LAMP_TEX_FLOAT < CLOUD_PARAMS_SIZE // 4
assert CLOUD_TUNABLES_SIZE // 4 + len(CLOUD_CONSTANTS) <= LAMP_TEX_FLOAT
assert CLOUD_PARAMS_SIZE % 16 == 0 and CLOUD_PARAMS_SIZE <= CLOUD_SETTINGS_SLOT_BYTES


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keep-ir", action="store_true")
    args = ap.parse_args()
    if failures := patch_all(args.keep_ir):
        raise SystemExit(f"{failures} target(s) failed")


if __name__ == "__main__":
    main()
