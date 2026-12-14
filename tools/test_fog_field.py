"""Checks the in-cloud fog's field (patch_dxil.py apply_fog_field, FOG_FIELD_*): the lattice of soft cloud shares
around the camera that the cloud renderer's march fills with probe turns of its own loop and reads for the fog's
fade.

Since 13 Dec the field is out of the cloud renderer (one density at every distance: the near-camera edges it gave
thinned clouds as the camera came near): per variant this checks that the patched shader has no probe turns and no
reader; the model and the add-on's side (its bit also marks the 24 MB buffer for the lamps' cache) as before. The
checks of the field itself (check_loop, check_reader, check_probe, check_fill_and_read) stay for when it returns.

    python tools/test_fog_field.py                 # every ch_volumetric_clouds_render variant, then the model
    python tools/test_fog_field.py 0xda73240c ...  # some variants
    python tools/test_fog_field.py model           # the scheme alone, in numpy
    python tools/test_fog_field.py addon           # the add-on's side alone

Per variant, in the patched IR (test_medium_patch.Evaluator):
  - the reader: the fade from made-up records, against a float64 read of them: the record of the lattice point
    below the sample has its cube's 8 points' m, a byte each, trilinear between them (a record of another window
    counts as none); only in real turns where the fog has a weight and the sim's cloud any extinction; the reach
    around the camera;
  - a probe turn: its lattice point (inside the window, half of them near the camera), the record's address and
    tag, the ball point for the record's count, the sample's position and distance in place of the ray's; what it
    stores for every state of a record (empty, another window's, part of a round, the round's last point: the
    first round's mean whole, later ones blended), and its cube's 8 bytes (the 7 other points' as the fog takes
    them: none in their first samples or of another window; an edge of the cube a turn, by the round's count);
  - the loop: a probe turn takes the unlit way, holds every way out and every value the loop carries, and stores
    nothing but its record (the patch itself refuses to build otherwise: here its text); nothing of the probe but
    its sample is held from the loop's top to the store (each such value a vector register through the march);
  - probes into the field, then the reader: a made-up cloud deck's fade, smooth and as the scheme's model has it;
  - off (no FOG_FIELD_BIT, the fog off, the earlier fog): no probe turns, the fade and reach as before.
The model: the ball points fill the ball evenly; a half-space, a slab and a sphere of cloud give the share and the
fade the geometry says, the fade never steeper than the radius allows."""
import csv
import math
import re
import sys
import warnings
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
warnings.simplefilter("ignore")
import patch_dxil as P  # noqa: E402
from test_medium_patch import Evaluator, F  # noqa: E402

V = P.V
N = 4096
NX, NY, NZ = P.FOG_FIELD_N
H = P.FOG_FIELD_CELL_M
NP = P.FOG_FIELD_POINTS
CS, TS = P.FOG_FIELD_COUNT_SHIFT, P.FOG_FIELD_TAG_SHIFT
WORDS = (P.FOG_FIELD_REGION + NX * NY * NZ * P.FOG_FIELD_BYTES) // 4 + 8
G51 = np.array([-1234.5, 2222.25, 3051.75, 307200.0], np.float32)
ORIGIN = np.array([0.0, 2040.5, 0.0], np.float32)


def u32(x):
    return np.asarray(x, np.int64) & 0xFFFFFFFF


def smooth(x):
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def ball_points():
    return np.array([P.fog_field_point(c) for c in range(NP)])


def address(w):
    """The record's address of lattice points w [..., 3] (int64)."""
    idx = (w[..., 0] & (NX - 1)) | ((w[..., 1] & (NY - 1)) << 6) | ((w[..., 2] & (NZ - 1)) << 11)
    return P.FOG_FIELD_REGION + idx * P.FOG_FIELD_BYTES


def tag_of(w):
    return (((u32(w[..., 0]) >> 6) & 3) | (((u32(w[..., 1]) >> 5) & 3) << 2) | (((u32(w[..., 2]) >> 6) & 3) << 4)) + 1


def cell_of(p32):
    """The lattice coordinates below camera-frame positions [..., 3] (float32, as the IR computes them)."""
    c = (p32.astype(F) - G51[:3]) * F(1.0 / H)
    return np.floor(c), c


def m_taken(words, w):
    """A lattice point's m as the fog takes it: at least 0, and 0 for a record of another window."""
    a = address(w) // 4
    own = (words[a + 1].view(np.uint32).astype(np.int64) >> TS) == tag_of(w)
    return np.where(own, value_of(words[a].astype(np.float64)), 0.0)


def value_of(m):
    """A record's m as the fog takes it: at least 0 (-1: its first samples); below -1.5 a first mean, -(2 + it)."""
    return np.where(m < -1.5, -2.0 - m, np.maximum(m, 0.0))


def byte_of(value):
    """A point's m (0-1) as its byte in a cube's record."""
    return np.floor(np.clip(value, 0.0, 1.0) * 255.0 + 0.5).astype(np.int64)


def cube_of(words, w, own=None):
    """The two words of the cube whose low corner is w: its 8 points' m as bytes (corner x + 2 y + 4 z), from the
    points' records; own: the low corner's value instead of its record's."""
    out = [np.zeros(len(w), np.int64), np.zeros(len(w), np.int64)]
    for c in range(8):
        dx, dy, dz = c & 1, (c >> 1) & 1, c >> 2
        v = own if c == 0 and own is not None else m_taken(words, w + np.array([dx, dy, dz]))
        out[c // 4] |= byte_of(v) << (8 * (c % 4))
    return out


def read_field(words, pos):
    """The reader's fade at positions [n, 3] from the buffer's records, in float64: (the fade, whether the cube's
    record is the sample's window's)."""
    fl, c = cell_of(pos)
    lo = fl.astype(np.int64)
    frac = (c - fl).astype(np.float64)
    a = address(lo) // 4
    own = (words[a + 1].view(np.uint32).astype(np.int64) >> TS) == tag_of(lo)
    cube = [words[a + 2].view(np.uint32).astype(np.int64), words[a + 3].view(np.uint32).astype(np.int64)]
    out = 0.0
    for k in range(8):
        dx, dy, dz = k & 1, (k >> 1) & 1, k >> 2
        m = ((cube[k // 4] >> (8 * (k % 4))) & 255) / 255.0
        out = out + m * ((frac[:, 0] if dx else 1 - frac[:, 0]) * (frac[:, 1] if dy else 1 - frac[:, 1])
                         * (frac[:, 2] if dz else 1 - frac[:, 2]))
    return np.where(own, smooth(2.0 * out - 1.0), 0.0), own


def window_points():
    """Every lattice point of the window around the camera, [n, 3] int64."""
    cam = cell_of(ORIGIN[None])[0][0].astype(np.int64)
    ax = [np.arange(cam[c] - n // 2, cam[c] + n // 2) for c, n in enumerate(P.FOG_FIELD_N)]
    return np.stack(np.meshgrid(*ax, indexing="ij"), -1).reshape(-1, 3)


def made_up_field(rng, smooth_field: bool = True):
    """A buffer with every point of the window written: m a soft blob field (or noise), a tenth in their first
    samples (-1), each record's cube with its 8 points' bytes."""
    words = np.zeros(WORDS, F)
    w = window_points()
    if smooth_field:
        p = w * H
        m = np.clip(0.5 + 0.9 * np.sin(p[:, 0] / 170.0 + 1.0) * np.cos(p[:, 2] / 230.0) + (p[:, 1] - p[:, 1].mean()) / 300.0,
                    0.0, 1.0)
    else:
        m = rng.uniform(0, 1, len(w))
    kind = rng.random(len(w))
    m = np.where(kind < 0.1, -1.0, np.where(kind < 0.15, -2.0 - m, m))  # (first samples; a first mean)
    a = address(w) // 4
    words[a] = m
    words[a + 1] = (tag_of(w) << TS).astype(np.uint32).view(F)
    cube = cube_of(words, w)
    words[a + 2], words[a + 3] = (c.astype(np.uint32).view(F) for c in cube)
    return words, w


def reach_ref(pos):
    d = pos.astype(np.float64) - ORIGIN.astype(np.float64)
    (a, b), (c, e) = P.FOG_FIELD_REACH_M
    return (1 - smooth((np.hypot(d[:, 0], d[:, 2]) - a) / (b - a))) * (1 - smooth((np.abs(d[:, 1]) - c) / (e - c)))


def probe_ref(tx, ty, frame, k):
    """A probe turn's lattice point (int64 [n, 3]) and whether it is one of the near ones (k: the bits of the
    turn's count as it rides, a float)."""
    h = u32(tx * 73856093) ^ u32(ty * 19349663) ^ u32(frame * 83492791) ^ u32(k * 2654435761)
    h ^= h >> 15
    h = u32(h * 741103597)
    h ^= h >> 12
    h = u32(h * 695872825)
    h ^= h >> 15
    near = (h >> 30) == 3
    cam = cell_of(ORIGIN[None])[0][0].astype(np.int64)
    w, bit = [], 0
    for c, n in enumerate(P.FOG_FIELD_N):
        r = (h >> bit) & (n - 1)
        bit += n.bit_length() - 1
        span = min(P.FOG_FIELD_NEAR, n)
        w.append(cam[c] + np.where(near, (r & (span - 1)) - span // 2, r - n // 2))
    return np.stack(w, -1), near


def store_ref(depth, carry, state):
    """What a probe turn stores (m, the packed word) for the sample's depth and its record's state."""
    ind = smooth(depth.astype(np.float64) * (0.5 / P.FOG_FIELD_EDGE) + 0.5)
    ii = np.floor(ind * P.FOG_FIELD_ONE + 0.5).astype(np.int64)
    cnt = ((state >> CS) & ((1 << (TS - CS)) - 1)) + 1
    sm = (state & ((1 << CS) - 1)) + ii
    done = cnt >= NP
    mean = sm / (NP * P.FOG_FIELD_ONE)
    c64 = carry.astype(np.float64)
    # (a point's first round: -1, then from FOG_FIELD_EARLY samples on -(2 + their mean so far))
    m = np.where(done, np.where(c64 < 0, mean, c64 + (mean - c64) * P.FOG_FIELD_BLEND),
                 np.where(c64 < 0, np.where(cnt >= P.FOG_FIELD_EARLY, -2.0 - sm / (cnt * P.FOG_FIELD_ONE), -1.0), c64))
    word = (state & (0xFFFFFFFF & -(1 << TS))) | np.where(done, 0, (cnt << CS) | sm)
    return m, word, ind


def names_of(patched: str) -> dict:
    """The patched IR's values the checks seed and read."""
    def one(pattern, what):
        m = re.search(pattern, patched, re.M)
        if not m:
            raise P.PatchError(f"fog field: no {what}")
        return m
    pos = [one(rf"^\s+({V}) = select i1 %mod\.fg\.probe, float %mod\.fgp\.{n}, float %mod\.fg\.r{k}$", f"sample {n}")[1]
           for k, n in enumerate(("px", "py", "pz", "pd"))]
    origin = [one(rf"^\s+%mod\.fb\.{k} = fsub fast float {re.escape(pos[k])}, ({V})$", f"camera position {k}")[1]
              for k in range(3)]
    reach = one(rf"^\s+%mod\.nf\.cq = select i1 %mod\.fg\.on, float ({V}), float %mod\.nf\.cp$", "reach")[1]
    one(r"^\s+%mod\.fg\.probe = fcmp olt float %mod\.ns\.sp, -5\.000000e-01$", "probe turn")
    # (the count handed on: by the unlit way the count or the extinction, from a lit step the extinction; at the
    # latch a real turn's at least 0)
    ext = one(rf"^\s+%mod\.fg\.su = select i1 %mod\.fg\.probe, float %mod\.fg\.spn, float ({V})$", "count handed on")[1]
    one(rf"^\s+%mod\.fg\.sp0 = phi float \[ %mod\.fg\.su, {V} \], \[ {re.escape(ext)}, {V} \]$", "count at the latch")
    one(r"^\s+%mod\.fg\.sx = call float @dx\.op\.binary\.f32\(i32 35, float %mod\.fg\.sp0, float 0\.000000e\+00\)$",
        "a real turn's count at least 0")
    one(r"^\s+%mod\.fg\.sn = select i1 %mod\.fg\.pl, float %mod\.fg\.sp0, float %mod\.fg\.sx$", "count from the latch")
    one(rf"^\s+%mod\.fg\.pl = phi i1 \[ %mod\.fg\.probe, {V} \], \[ false, {V} \]$", "the probe turn's flag at the latch")
    one(r"^\s+%mod\.fg\.pr = xor i1 %mod\.fg\.pl, true$", "a real turn's flag at the latch")
    tid = [one(rf"^\s+(%\d+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 {c}\)", f"thread id {c}")[1] for c in (0, 1)]
    store = one(rf"^\s+call void @dx\.op\.rawBufferStore\.f32\(i32 140, %dx\.types\.Handle %mod\.fgv\.u, i32 "
                rf"%mod\.fgt\.ad, i32 undef, float ({V}), float ({V}), float ({V}), float ({V}), i8 15, i32 4\)$",
                "probe store")
    ir = P.Ir(patched)
    return {"pos": pos[:3], "dist": pos[3], "origin": origin, "reach": reach, "ext": ext, "tid": tid,
            "store": (store[1], store[2], store[3], store[4]), "scales": [s for _, s in P.find_screen_uv(ir)],
            "pitch": P.screen_pitch(ir), "sigma": one(r"^\s+%mod\.op\.r = fmul fast float (\S+), ", "sim's extinction")[1]}


def flags_cb(flags: int, frame: int = 0) -> np.ndarray:
    cb = np.zeros((4, 4))
    cb[0, 0] = np.uint32(flags | (frame << 16)).view(np.float32)
    return cb


def cloud_cb(c16: float = 1.0, c0: float = 1.0) -> np.ndarray:
    cc = [0.0] * (P.CLOUD_TUNABLES_SIZE // 4)
    cc[0], cc[16] = c0, c16  # (C16's slot: the clouds' density, 1 = real)
    return P.cloud_cbuffer(cc)


def glob_cb() -> np.ndarray:
    g = np.zeros((300, 4), np.float32)
    g[51] = G51
    g[132, 0], g[132, 2], g[117, 1] = ORIGIN[0], ORIGIN[2], ORIGIN[1]  # (the camera: Global[132], its height [117].y)
    return g


REAL = F(0.02)   # (the near steps' carried extinction in a real turn; a probe turn's is its count, -n .. -1)


ON = 64 | P.FOG_FIELD_BIT


def evaluator(patched, nm, seeds, flags=ON, frame=0, buffer=None, cloud=None):
    base = {nm["scales"][0]: np.full(N, 1.0 / 2560, F), nm["scales"][1]: np.full(N, 1.0 / 1440, F)}
    return Evaluator(patched, {"b1 space50": cloud_cb() if cloud is None else cloud, "b0 space50": flags_cb(flags, frame),
                               4800: glob_cb(), 176: np.zeros((11, 4))}, {**base, **seeds}, buffer=buffer)


def check_reader(patched, nm, rng, failures):
    words, wpts = made_up_field(rng)
    # (some records as no probe would leave them: the cube's bytes made up, or another window's tag)
    odd = rng.choice(len(wpts), len(wpts) // 12, replace=False)
    a = address(wpts[odd]) // 4
    words[a[:len(a) // 2] + 2] = rng.integers(0, 1 << 32, len(a) // 2).astype(np.uint32).view(F)
    words[a[:len(a) // 2] + 3] = rng.integers(0, 1 << 32, len(a) // 2).astype(np.uint32).view(F)
    stale = a[len(a) // 2:]
    words[stale + 1] = (((tag_of(wpts[odd][len(a) // 2:]) % 64) + 1) << TS).astype(np.uint32).view(F)
    pos = (ORIGIN + np.concatenate([rng.uniform(-950, 950, (N - 64, 3)) * [1, 0.5, 1],
                                    rng.uniform(-40, 40, (64, 3))])).astype(F)
    w = np.where(rng.random(N) < 0.3, 0.0, rng.uniform(0.01, 1, N)).astype(F)
    v = np.where(rng.random(N) < 0.2, 0.0, rng.uniform(1e-4, 0.3, N)).astype(F)
    seeds = {**{nm["pos"][k]: pos[:, k] for k in range(3)}, "%mod.nf.w": w, nm["sigma"]: v,
             "%mod.ns.sp": np.full(N, REAL, F), "%mod.nf.gs": np.full(N, 0.25, F),
             "%mod.nf.cp": np.full(N, 0.75, F)}
    ev = evaluator(patched, nm, seeds, buffer=words)
    want, own = read_field(words, pos)
    use = np.asarray(ev("%mod.ff.c"), bool)
    if not np.array_equal(use, (w > 0) & (v > 0)):
        failures.append("reader: not exactly where the fog has a weight and the sim's cloud any extinction")
    got = np.asarray(ev("%mod.ff.F"), np.float64)
    err = float(np.abs(got - np.where(use, want, 0.0)).max())
    if err > 2e-5:
        failures.append(f"reader: the fade from the field, abs. error {err:.1e}")
    inside = np.all(np.abs(pos.astype(np.float64) - ORIGIN) < [900, 420, 900], axis=1)
    if not (want > 0.02).sum() > N // 20 or not (want < 0.98).sum() > N // 20 or not (~own & inside).sum() > 20 \
            or not (want > 0.999).sum() > 20 or not ((want > 0.05) & (want < 0.95)).sum() > N // 20:
        failures.append("reader: the test's records don't cover every case (no fog, all of it, between, stale)")
    # (with records as probes leave them, the fade is the 8 points' own, to the bytes' rounding)
    clean, _ = made_up_field(rng)
    fl, c = cell_of(pos)
    full = 0.0
    for dz in (0, 1):
        for dy in (0, 1):
            for dx in (0, 1):
                fr = (c - fl).astype(np.float64)
                full = full + m_taken(clean, fl.astype(np.int64) + np.array([dx, dy, dz])) * (
                    (fr[:, 0] if dx else 1 - fr[:, 0]) * (fr[:, 1] if dy else 1 - fr[:, 1]) * (fr[:, 2] if dz else 1 - fr[:, 2]))
    err = float(np.abs(read_field(clean, pos)[0] - smooth(2.0 * full - 1.0)).max())
    if err > 0.008:  # (half a byte of m, through the fade's steepest: 1.5 * 2 * 0.5 / 255)
        failures.append(f"model: the fade from the cubes' bytes against the 8 points' own m, off by {err:.1e}")
    got_c = np.asarray(evaluator(patched, nm, seeds, buffer=clean)("%mod.ff.F"), np.float64)
    err = float(np.abs(got_c - np.where(use, smooth(2.0 * full - 1.0), 0.0)).max())
    if err > 0.008:
        failures.append(f"reader: the fade of a field as probes leave it against the 8 points' own m, off by {err:.1e}")
    reach = np.asarray(ev(nm["reach"]), np.float64)
    want_r = reach_ref(pos)
    err = float(np.abs(reach - want_r).max())
    if err > 2e-5 or not ((want_r > 0) & (want_r < 1)).sum() > 50 or not (want_r == 0).any() or not (want_r == 1).any():
        failures.append(f"reach: abs. error {err:.1e}")
    # (outside the reach no point beyond the window is read: the lattice's half minus the reader's own cell)
    d = np.abs(pos.astype(np.float64) - ORIGIN)
    far = (np.hypot(d[:, 0], d[:, 2]) > (NX // 2 - 2) * H) | (d[:, 1] > (NY // 2 - 2) * H)
    if np.any(want_r[far] != 0):
        failures.append("reach: a weight where the reader's points leave the window")
    if not np.array_equal(np.asarray(ev("%mod.nf.gf"), F), np.asarray(ev("%mod.ff.F"), F)) \
            or not np.array_equal(np.asarray(ev("%mod.nf.cq"), F), np.asarray(ev(nm["reach"]), F)):
        failures.append("the fog's fade or reach isn't the field's with the field on")
    # a probe turn reads nothing; and off: the fade and the reach as before, no probe turns
    probe = evaluator(patched, nm, {**seeds, "%mod.ns.sp": np.full(N, -1.0, F)}, buffer=words)
    if np.asarray(probe("%mod.ff.c"), bool).any() or not np.asarray(probe("%mod.fg.probe"), bool).all():
        failures.append("reader: runs in a probe turn")
    for what, flags, cloud in (("no bit", 64, None), ("buffer not bound", P.FOG_FIELD_BIT, None),
                               ("the density off", ON, cloud_cb(c16=0.0)), ("C0 = 0", ON, cloud_cb(c0=0.0)),
                               ("the earlier fog", ON | (1 << 11), None)):
        start = np.asarray(evaluator(patched, nm, seeds, flags=flags, buffer=words, cloud=cloud)("%mod.fg.si"), F)
        off = evaluator(patched, nm, {**seeds, "%mod.ns.sp": start}, flags=flags, buffer=words, cloud=cloud)
        if np.asarray(off("%mod.fg.on"), bool).any() or np.asarray(off("%mod.fg.probe"), bool).any() \
                or np.any(start < 0) or not np.array_equal(start, np.asarray(off("%mod.ns.i"), F) + np.zeros(N, F)):
            failures.append(f"off ({what}): probe turns (the march doesn't start with its first step's own value)")
        if not np.array_equal(np.asarray(off("%mod.nf.gf"), F), np.full(N, 0.25, F)) \
                or not np.array_equal(np.asarray(off("%mod.nf.cq"), F), np.full(N, 0.75, F)):
            failures.append(f"off ({what}): the fog's fade or reach isn't the earlier one")


def check_probe(patched, nm, rng, failures):
    tx, ty = rng.integers(0, 640, N), rng.integers(0, 360, N)
    k = rng.integers(0, P.FOG_FIELD_PROBES + 3, N)
    frame = 777
    # (a render whose threads make several probe turns each: 320 x 180 pixels a thread's pitch apart)
    wide, high = 320 * nm["pitch"], 180 * nm["pitch"]
    scale = F(1.0 / wide), F(1.0 / high)
    want_pn = min(max(math.ceil(P.FOG_FIELD_TARGET / (320 * 180)), 1), P.FOG_FIELD_PROBES)
    # the turn's count rides in the near steps' carried extinction: -n before the march, -n + k in the k-th turn
    sp = np.where(k < want_pn, k - want_pn, REAL).astype(F)
    # (extinctions that can't be: below 0, endless. One that isn't a number the evaluator can't show: DXIL's FMax
    # gives the other operand, 0, numpy's maximum the NaN; and a NaN is no probe turn's count either way, below)
    ext = np.concatenate([[-0.75, -5.0, -np.inf, 0.0], rng.uniform(0, 0.3, N - 4)]).astype(F)
    seeds = {nm["tid"][0]: tx, nm["tid"][1]: ty, "%mod.ns.sp": sp, nm["scales"][0]: np.full(N, scale[0], F),
             nm["scales"][1]: np.full(N, scale[1], F), nm["ext"]: ext}
    ev = evaluator(patched, nm, seeds, frame=frame)
    first = float(np.ravel(np.asarray(ev("%mod.ns.i"), np.float64))[0])
    start = np.asarray(ev("%mod.fg.si"), np.float64)
    if np.any(start != -want_pn) or not 2 <= want_pn < P.FOG_FIELD_PROBES or not first > 0:
        failures.append(f"probe turns per thread {np.unique(-start)} for 320 x 180 threads, want {want_pn}")
    for (sx, sy), want in (((1 / 640, 1 / 360), P.FOG_FIELD_PROBES), ((1 / 15360, 1 / 8640), 1)):
        e2 = evaluator(patched, nm, {**seeds, nm["scales"][0]: np.full(N, sx, F), nm["scales"][1]: np.full(N, sy, F)})
        want2 = min(max(math.ceil(P.FOG_FIELD_TARGET * nm["pitch"] ** 2 * sx * sy), 1), P.FOG_FIELD_PROBES)
        if np.any(np.asarray(e2("%mod.fg.si")) != -want2) or not 1 <= want2 <= P.FOG_FIELD_PROBES:
            failures.append(f"probe turns per thread for a {1 / sx:g} wide render: {np.unique(-np.asarray(e2('%mod.fg.si')))}")
    probe = k < want_pn
    # (the latch's phi takes the unlit way's value here; a lit step's is the extinction, which a real turn's is too)
    by_unlit = np.asarray(ev("%mod.fg.su"), F)
    if not np.array_equal(by_unlit[~probe], ext[~probe], equal_nan=True):
        failures.append("the turn's count: a real turn's unlit way doesn't hand on its extinction")
    ev = evaluator(patched, nm, {**seeds, "%mod.fg.sp0": by_unlit, "%mod.fg.pl": np.asarray(ev("%mod.fg.probe"), bool)},
                   frame=frame)
    nxt = np.asarray(ev("%mod.fg.sn"), np.float64)
    # (a real turn hands on its extinction, at least 0 whatever it is: only the counts are below 0)
    want_nxt = np.where(probe, np.where(k == want_pn - 1, first, sp.astype(np.float64) + 1),
                        np.nan_to_num(np.maximum(ext.astype(np.float64), 0.0), nan=0.0))
    if not np.array_equal(np.asarray(ev("%mod.fg.probe"), bool), probe) \
            or not np.array_equal(np.asarray(ev("%mod.fg.real"), bool), ~probe) \
            or not np.allclose(nxt, want_nxt, rtol=0, atol=1e-7):
        failures.append("the turn's count: probe turns aren't the first ones, or the count isn't handed on (up by one, "
                        "the last probe turn the first step's own value, a real turn its extinction, at least 0)")
    if np.any(nxt[~probe] < 0) or np.any(np.isnan(nxt)):
        failures.append("a real turn hands on a value below 0 (a count: the next turn would be a probe turn)")
    # (from its start the count reaches the first real step's value in exactly that many turns, and stays real)
    val, turns = np.full(N, float(-want_pn), F), 0
    while turns < 40:
        e3 = evaluator(patched, nm, {**seeds, "%mod.ns.sp": val})
        if not np.asarray(e3("%mod.fg.probe"), bool).any():
            break
        e3 = evaluator(patched, nm, {**seeds, "%mod.ns.sp": val, "%mod.fg.sp0": np.asarray(e3("%mod.fg.su"), F),
                                     "%mod.fg.pl": np.asarray(e3("%mod.fg.probe"), bool)})
        val, turns = np.asarray(e3("%mod.fg.sn"), F), turns + 1
    if turns != want_pn or not np.allclose(val, first):
        failures.append(f"the probe turns end after {turns} turns at {np.unique(val)}, want {want_pn} at {first}")
    # (a real turn whose extinction isn't a number is a real turn: the loop's own rules then end it)
    odd = evaluator(patched, nm, {**seeds, "%mod.ns.sp": np.array([np.nan, np.inf, -0.0, 0.0] * (N // 4), F)})
    if np.asarray(odd("%mod.fg.probe"), bool).any() or not np.asarray(odd("%mod.fg.real"), bool).all():
        failures.append("a carried extinction that isn't a number is taken for a probe turn")
    w, near = probe_ref(tx, ty, frame, sp.view(np.uint32).astype(np.int64))
    cam = cell_of(ORIGIN[None])[0][0].astype(np.int64)
    rel = w - cam
    half = np.array(P.FOG_FIELD_N) // 2
    if np.any(rel < -half) or np.any(rel >= half) or np.any(np.abs(rel[near]) > P.FOG_FIELD_NEAR // 2):
        failures.append("the model's lattice points leave the window")
    if not 0.2 < near.mean() < 0.3 or len(np.unique(address(w))) < 0.8 * N:
        failures.append(f"probes: {near.mean():.2f} near the camera, {len(np.unique(address(w)))} points of {N}")
    addr = np.asarray(ev("%mod.fgt.ad"))
    if not np.array_equal(addr[probe], address(w)[probe]):
        failures.append("probe: the record's address")
    # records in every state at those addresses, in a window of written points
    words, _ = made_up_field(rng, smooth_field=False)
    tags = tag_of(w)
    kind = rng.integers(0, 5, N)  # 0 empty, 1 another window's, 2 a round under way, 3 its last point, 4 a first round
    cnt = np.where(kind == 3, NP - 1, rng.integers(0, NP - 1, N))
    sm = (rng.uniform(0, 1, N) * cnt * P.FOG_FIELD_ONE).astype(np.int64)
    m_old = np.where((kind == 4) | ((kind == 3) & (rng.random(N) < 0.5)),
                     np.where(rng.random(N) < 0.5, -1.0, -2.0 - rng.uniform(0, 1, N)), rng.uniform(0, 1, N)).astype(F)
    tag_w = np.where(kind == 1, (tags % 64) + 1, tags)
    pk = np.where(kind == 0, 0, (tag_w << TS) | (cnt << CS) | sm)
    order = np.argsort(address(w), kind="stable")  # (two probes of one point: the last one's record stands)
    words[address(w)[order] // 4] = np.where(kind == 0, 0.0, m_old)[order]
    words[address(w)[order] // 4 + 1] = pk.astype(np.uint32).view(F)[order]
    pk_at = words[address(w) // 4 + 1].view(np.uint32).astype(np.int64)
    m_at = words[address(w) // 4].astype(np.float64)
    fresh = (pk_at >> TS) == tags
    cnt_at = np.where(fresh, (pk_at >> CS) & ((1 << (TS - CS)) - 1), 0)
    sm_at = np.where(fresh, pk_at & ((1 << CS) - 1), 0)
    carry = np.where(fresh, m_at, -1.0)
    state = (tags << TS) | (cnt_at << CS) | sm_at
    depth = np.concatenate([[-1e4, -P.FOG_FIELD_EDGE, 0.0, P.FOG_FIELD_EDGE, 1e4],
                            rng.uniform(-2 * P.FOG_FIELD_EDGE, 2 * P.FOG_FIELD_EDGE, N - 5)]).astype(F)
    ray = rng.uniform(-500, 500, (N, 4)).astype(F)
    name_depth = re.search(rf"^\s+%mod\.fgw\.0 = call float @dx\.op\.tertiary\.f32\(i32 46, float ({V}), ", patched, re.M)
    if not name_depth:
        failures.append("probe: no depth into the cloud at its store")
        return
    ev = evaluator(patched, nm, {**seeds, name_depth[1]: depth, **{f"%mod.fg.r{j}": ray[:, j] for j in range(4)}},
                   frame=frame, buffer=words)
    if not np.array_equal(np.asarray(ev("%mod.fgt.ad"))[probe], address(w)[probe]):
        failures.append("probe: the record's address where it stores isn't its point's from the loop's top")
    st = np.asarray(ev("%mod.fgt.st"))
    if not np.array_equal(u32(st[probe]), u32(state[probe])):
        failures.append("probe: the record's state (tag, count, sum; a round restarted for another window's)")
    mc = np.asarray(ev("%mod.fgt.mc"), np.float64)
    if not np.allclose(mc[probe], carry[probe], atol=1e-6):
        failures.append("probe: the record's m carried (-1 for a point not its own)")
    if not ((kind == 1) & probe).any() or not ((kind == 3) & probe & fresh).sum() > 20 or not ((kind == 4) & probe).any():
        failures.append("probe: the test's records don't cover every state")
    pts = ball_points()[cnt_at] * P.FOG_FIELD_RADIUS_M + w * H + G51[:3].astype(np.float64)  # (the count's sample)
    got_p = np.stack([np.asarray(ev(nm["pos"][j]), np.float64) for j in range(3)], -1)
    err = float(np.abs(got_p - np.where(probe[:, None], pts, ray[:, :3]))[...].max())
    if err > 2e-2:  # (float32 at 8 km of the noise's frame: millimetres)
        failures.append(f"the sample's position: a probe turn's ball point, a real turn's own; abs. error {err:.1e} m")
    off = np.linalg.norm(pts - (w * H + G51[:3]), axis=1)
    if off.max() > P.FOG_FIELD_RADIUS_M * (1 + 1e-9):
        failures.append("the model's ball points leave the ball")
    dist = np.maximum(np.linalg.norm(pts - ORIGIN, axis=1), 1.0)
    got_d = np.asarray(ev(nm["dist"]), np.float64)
    err = float(np.abs(got_d - np.where(probe, dist, ray[:, 3])).max())
    if err > 2e-2:
        failures.append(f"the sample's distance: abs. error {err:.1e} m")
    m_new, word, ind = store_ref(depth, carry, state)
    # the cube the point is the low corner of: its 8 points' m as bytes; a turn refreshes one edge along x (two
    # bytes: y, z = the round's count's two low bits), the rest stays as the record has it (none for a record of
    # another window); the point's own byte is the new m's every turn
    fresh_cube = cube_of(words, w, own=value_of(m_new))
    a_ = address(w) // 4
    cube = [np.where(fresh, words[a_ + 2 + j].view(np.uint32).astype(np.int64), 0) for j in (0, 1)]
    ybit, zbit = cnt_at & 1, (cnt_at >> 1) & 1
    mask = np.int64(0xFFFF) << (16 * ybit)
    for j in (0, 1):
        cube[j] = np.where(zbit == j, (cube[j] & ~mask) | (fresh_cube[j] & mask), cube[j])
    cube[0] = (cube[0] & ~np.int64(255)) | (fresh_cube[0] & 255)
    if min(((cnt_at & 3) == q)[probe].sum() for q in range(4)) < 30:
        failures.append("probe: the test has no turns for every edge of the cube")
    got_cube = [np.asarray(ev(nm["store"][j]), F).view(np.uint32).astype(np.int64) for j in (2, 3)]
    worst = max(int(np.abs(((got_cube[c // 4] >> (8 * (c % 4))) & 255) - ((cube[c // 4] >> (8 * (c % 4))) & 255))[probe].max())
                for c in range(8))
    spread = [((cube[c // 4] >> (8 * (c % 4))) & 255)[probe] for c in range(8)]
    if worst > 1 or not all((s > 200).any() and (s == 0).any() for s in spread):  # (a byte's rounding: one step)
        failures.append(f"probe: the cube's 8 bytes (its points' m as the fog takes them), off by {worst}")
    got_m = np.asarray(ev(nm["store"][0]), np.float64)
    got_w = np.asarray(ev(nm["store"][1]), F).view(np.uint32).astype(np.int64)
    done = (cnt_at + 1 >= NP)
    # (the indicator's sum in fixed point: a float32 rounding of the indicator can move it by one)
    close = np.abs((got_w & ((1 << CS) - 1)) - (word & ((1 << CS) - 1))) <= 1
    same_hi = (got_w >> CS) == (word >> CS)
    if not np.all((close & same_hi)[probe]):
        failures.append("probe: the stored word (the tag kept, the count on by one or a new round, the sum)")
    err = float(np.abs(got_m - m_new)[probe].max())
    if err > 2e-5:
        failures.append(f"probe: the stored m (kept within a round, the first round's mean, later ones blended), "
                        f"abs. error {err:.1e}")
    early = ~done & (carry < 0) & (cnt_at + 1 >= P.FOG_FIELD_EARLY)
    if not (done & probe & (carry < 0)).any() or not (done & probe & (carry >= 0)).any() \
            or not (early & probe).sum() > 5 or not (~done & (carry < 0) & ~early & probe).sum() > 5:
        failures.append("probe: the test has no first and later rounds ending, or no first samples before and after "
                        "the early mean")
    if not (ind[:5] == [0, 0, 0.5, 1, 1]).all():
        failures.append("the model's indicator isn't 0, 1/2, 1 at the edge's ends and middle")


def check_loop(patched, failures):
    """The loop's text (apply_fog_field refuses to build what it can't hold: here that it did hold it)."""
    text = patched
    turn = re.findall(rf"^\s+%mod\.ns\.sp = phi float \[ %mod\.fg\.si, ({V}) \], \[ %mod\.fg\.sn, ({V}) \]$", text, re.M)
    if len(turn) != 1 or "%mod.fg.k" in text:
        failures.append("loop: the turns aren't counted in the near steps' carried extinction")
        return
    unlit = re.findall(rf"^\s+(%mod\.fg\.u\d+) = (and i1 {V}, %mod\.fg\.real|or i1 {V}, %mod\.fg\.probe)$", text, re.M)
    go = re.findall(rf"^\s+(%mod\.fg\.go) = (and i1 {V}, %mod\.fg\.pr|or i1 {V}, %mod\.fg\.pl)$", text, re.M)
    if len(unlit) != 1 or len(go) != 1:
        failures.append("loop: the unlit way or the latch isn't held for a probe turn")
        return
    for name in (unlit[0][0], go[0][0]):
        if len(re.findall(rf"^\s+br i1 {re.escape(name)}, ", text, re.M)) != 1:
            failures.append(f"loop: {name} doesn't decide a branch")
    # the latch goes back to the header in a probe turn, the unlit branch to the latch
    m = re.search(rf"^\s+br i1 %mod\.fg\.go, label ({V}), label ({V})", text, re.M)
    latch = turn[0][1]
    blocks, _ = P.cfg_blocks(P.Ir(text))
    k_line = next(i for i, l in enumerate(text.splitlines()) if l.startswith("  %mod.ns.sp = phi "))
    head = next(name for name, a, b in blocks if a <= k_line <= b)
    back = m[1] if go[0][1].startswith("or ") else m[2]
    if back != head:
        failures.append(f"loop: a probe turn's latch goes to {back}, not the header {head}")
    mu = re.search(rf"^\s+br i1 {re.escape(unlit[0][0])}, label ({V}), label ({V})", text, re.M)
    to = mu[1] if unlit[0][1].startswith("or ") else mu[2]
    if to != latch:
        failures.append(f"loop: a probe turn's unlit branch goes to {to}, not the latch {latch}")
    # the step's start and the position's three: held where the turn works them out, at the loop's top (their
    # phis take the held values; nothing else uses the unheld ones)
    held = re.findall(rf"^\s+(%mod\.fg\.h\d+) = select i1 %mod\.fg\.probe, (\S+) ({V}), \S+ ({V})$", text, re.M)
    if len(held) < 4:
        failures.append(f"loop: {len(held)} carried values held (the step's start and position at least)")
    lines = text.splitlines()
    for new, ty, phi, raw_next in held:
        if not re.search(rf"^\s+{re.escape(phi)} = phi {re.escape(ty)} \[ [^\]]+ \], \[ {re.escape(new)}, ", text, re.M) \
                and not re.search(rf"^\s+{re.escape(phi)} = phi {re.escape(ty)} \[ {re.escape(new)}, ", text, re.M):
            failures.append(f"loop: {phi} doesn't take its held value {new}")
        uses = [l for l in lines if re.search(rf"{re.escape(raw_next)}(?![\w.])", l)]
        if len(uses) != 2:  # (its own line and the select)
            failures.append(f"loop: {raw_next} is used beside its held value {new} ({len(uses) - 2} more lines)")
    # (what a probe turn holds from the loop's top to its store: its sample's position and distance, nothing else)
    held_probe = re.findall(r"^\s+(%mod\.fgp\.\w+) = phi ", text, re.M)
    if sorted(held_probe) != ["%mod.fgp.pd", "%mod.fgp.px", "%mod.fgp.py", "%mod.fgp.pz"]:
        failures.append(f"loop: the probe's point's block hands on {held_probe}")
    stores = len(re.findall(r"@dx\.op\.rawBufferStore\.f32\(i32 140, %dx\.types\.Handle %mod\.fgv\.u,", text))
    if stores != 1 or not re.search(r"^\s+br i1 %mod\.fg\.probe, label %mod\.fgt\.go, label %mod\.fgt\.join$", text, re.M):
        failures.append("loop: the record's store isn't one, behind the probe turn's branch")


def deck_depth(p):
    """A made-up cloud deck in MSFS's depth: its top a wave 40 m below the camera, 12 of the sim's 'metres' a metre."""
    top = ORIGIN[1] - 40.0 + 25.0 * np.sin(p[..., 0] / 90.0) * np.cos(p[..., 2] / 130.0)
    return (top - p[..., 1]) * 12.0


def model_field(depth_fn, lattice):
    """The scheme's model: m at lattice points [..., 3] (camera-frame positions) for a depth function."""
    pts = lattice[..., None, :] + ball_points() * P.FOG_FIELD_RADIUS_M
    return smooth(depth_fn(pts) * (0.5 / P.FOG_FIELD_EDGE) + 0.5).mean(-1)


def check_fill_and_read(patched, nm, rng, failures):
    """Probes into the field (each point's round one sample short, the probe turn adds the last), probes twice more
    (each point's cube with its 8 points' m: an edge a turn), then the reader."""
    cam = cell_of(ORIGIN[None])[0][0].astype(np.int64)
    span = P.FOG_FIELD_NEAR // 2 + 1
    ax = [np.arange(cam[c] - span, cam[c] + span + 1) for c in range(3)]
    w = np.stack(np.meshgrid(*ax, indexing="ij"), -1).reshape(-1, 3)
    lattice = w * H + G51[:3].astype(np.float64)
    pts = lattice[:, None, :] + ball_points() * P.FOG_FIELD_RADIUS_M
    ind = smooth(deck_depth(pts) * (0.5 / P.FOG_FIELD_EDGE) + 0.5)
    sums = np.floor(ind[:, :NP - 1] * P.FOG_FIELD_ONE + 0.5).astype(np.int64).sum(1)
    words = np.zeros(WORDS, F)
    words[address(w) // 4] = -1.0
    words[address(w) // 4 + 1] = ((tag_of(w) << TS) | ((NP - 1) << CS) | sums).astype(np.uint32).view(F)
    name_depth = re.search(rf"^\s+%mod\.fgw\.0 = call float @dx\.op\.tertiary\.f32\(i32 46, float ({V}), ", patched, re.M)[1]
    index = {int(a): i for i, a in enumerate(address(w))}
    inner = np.all(np.abs(w - cam) < P.FOG_FIELD_NEAR // 2, axis=1)
    frame, want_m = 0, model_field(deck_depth, lattice)
    for sweep in (0, 1, 2, 3, 4):
        left = np.ones(len(w), bool)
        for _ in range(200):
            frame += 1
            tx, ty = rng.integers(0, 640, N), rng.integers(0, 360, N)
            seeds = {nm["tid"][0]: tx, nm["tid"][1]: ty, "%mod.ns.sp": np.full(N, -1.0, F),  # (a thread's last probe turn)
                     **{s: np.full(N, 1.0 / 640, F) for s in nm["scales"]},
                     **{f"%mod.fg.r{j}": np.zeros(N, F) for j in range(4)}}  # (the ray's own sample: not a probe's)
            ev = evaluator(patched, nm, seeds, frame=frame, buffer=words)
            p = np.stack([np.asarray(ev(nm["pos"][j]), np.float64) for j in range(3)], -1)
            ev = evaluator(patched, nm, {**seeds, name_depth: deck_depth(p).astype(F)}, frame=frame, buffer=words)
            addr = np.asarray(ev("%mod.fgt.ad"))
            stored = [np.asarray(ev(nm["store"][j]), F) for j in range(4)]
            for n_, a in enumerate(addr):  # (the stores of the points not yet probed in this sweep; the cube's
                i = index.get(int(a))      # numbers are from the frame's start, as on the GPU's threads at once)
                if i is not None and left[i]:
                    words[a // 4:a // 4 + 4] = [s[n_] for s in stored]
                    left[i] = False
            if not left[inner].any():
                break
        if left[inner].any():
            failures.append(f"fill: {int(left[inner].sum())} of the points near the camera never probed in 200 frames")
            return
        done = ~left
        got_m = words[address(w) // 4].astype(np.float64)
        err = float(np.abs(got_m - want_m)[done].max())
        if err > 2e-4:
            failures.append(f"fill, sweep {sweep}: the points' m against the model, abs. error {err:.1e}")
        if sweep == 0:
            if np.any(words[address(w)[done] // 4 + 1].view(np.uint32) != (tag_of(w)[done] << TS)):
                failures.append("fill: a finished round's record isn't its tag with no count and sum")
            words[address(w) // 4] = np.where(done, got_m, want_m)  # (the rest as the model, their tag theirs)
            words[address(w) // 4 + 1] = np.where(done, words[address(w) // 4 + 1].view(np.uint32),
                                                  tag_of(w) << TS).astype(np.uint32).view(F)
    # (the sweeps after the first left each point's cube with its 8 points' bytes: the round's counts 0 to 3)
    deep = np.all(np.abs(w - cam) < P.FOG_FIELD_NEAR // 2 - 1, axis=1)
    cube = cube_of(words, w)
    a = address(w) // 4
    got_cube = [words[a + 2].view(np.uint32).astype(np.int64), words[a + 3].view(np.uint32).astype(np.int64)]
    late = max(int(np.abs(((got_cube[c // 4] >> (8 * (c % 4))) & 255) - ((cube[c // 4] >> (8 * (c % 4))) & 255))[deep].max())
               for c in range(8))
    if late > 1:
        failures.append(f"fill: a cube's bytes aren't its 8 points' m, off by {late}")
    pos = (ORIGIN + rng.uniform(-1, 1, (N, 3)) * (P.FOG_FIELD_NEAR // 2 - 2) * H).astype(F)
    ev = evaluator(patched, nm, {**{nm["pos"][k]: pos[:, k] for k in range(3)}, "%mod.nf.w": np.ones(N, F),
                                 nm["sigma"]: np.ones(N, F), "%mod.ns.sp": np.full(N, REAL, F)}, buffer=words)
    got = np.asarray(ev("%mod.ff.F"), np.float64)
    want, _ = read_field(words, pos)
    err = float(np.abs(got - want).max())
    if err > 2e-5:
        failures.append(f"read: the fade from the filled field, abs. error {err:.1e}")
    # the deck's fade: none above its top, full a radius below, smooth between
    below = -deck_depth(pos.astype(np.float64)) / 12.0  # (m above the top: negative inside)
    if np.any(got[below > P.FOG_FIELD_RADIUS_M] > 0.02) or np.any(got[below < -1.3 * P.FOG_FIELD_RADIUS_M] < 0.97):
        failures.append("read: the deck's fade isn't none above its top and full a radius below")
    mid = (below < 0) & (below > -P.FOG_FIELD_RADIUS_M)
    if not 0.2 < got[mid].mean() < 0.8:
        failures.append(f"read: the deck's fade within a radius of its top, mean {got[mid].mean():.2f}")


# the field's own names in the patched shader (the reader, its probes, the reach's box)
FIELD_NAMES = ("%mod.ff.", "%mod.ffr.", "%mod.fg.on", "%mod.fg.probe", "%mod.fg.real", "%mod.fgi.", "%mod.fgs.",
               "%mod.fgw.", "%mod.fb.", "%mod.fbo.")


def check(crc: str, stock: str, full: bool) -> list[str]:
    """Since 13 Dec: the field out of the cloud renderer, nothing of it in the patched shader."""
    patched, summary = P.patch_clouds(stock)
    failures = []
    if "fog field: " in summary:
        failures.append("a fog field in the patch's summary")
    failures += [f"{name} in the patched shader" for name in FIELD_NAMES if name in patched]
    return failures


def check_field(crc: str, stock: str, full: bool) -> list[str]:
    """The field itself, in a shader patched with it (not since 13 Dec)."""
    patched, summary = P.patch_clouds(stock)
    failures = []
    if "fog field: " not in summary:
        return ["no fog field in the patch's summary"]
    rng = np.random.default_rng(int(crc, 16) & 0xFFFF)
    nm = names_of(patched)
    check_loop(patched, failures)
    check_reader(patched, nm, rng, failures)
    check_probe(patched, nm, rng, failures)
    if full:
        check_fill_and_read(patched, nm, rng, failures)
    return failures


def check_model() -> list[str]:
    """The scheme alone: the ball points, and the fade of plain shapes."""
    failures = []
    pts = ball_points()
    r = np.linalg.norm(pts, axis=1)
    if r.max() > 1 or abs((r ** 3).mean() - 0.5) > 0.02 or np.abs(pts.mean(0)).max() > 0.08:
        failures.append(f"ball points: not even in the ball (r^3 mean {(r ** 3).mean():.3f}, centre {pts.mean(0)})")
    if len({tuple(np.round(p, 6)) for p in pts}) != NP:
        failures.append("ball points: not all different")
    first = pts[:P.FOG_FIELD_EARLY]  # (a point's first mean is of these: they must not all lie to one side)
    if np.abs(first.mean(0)).max() > 0.3 or not all((first[:, c] > 0.2).any() and (first[:, c] < -0.2).any() for c in range(3)):
        failures.append(f"ball points: the first {P.FOG_FIELD_EARLY} samples lie to one side (centre {first.mean(0)})")
    for name, slope in (("as captured", 10.0),):  # (a half-space's share from the first samples alone: roughly right)
        zs8 = np.linspace(-1.5, 1.5, 61) * P.FOG_FIELD_RADIUS_M
        lat8 = np.stack([np.zeros_like(zs8), -zs8, np.zeros_like(zs8)], -1)
        some = smooth((-(lat8[:, None, :] + first * P.FOG_FIELD_RADIUS_M)[..., 1] * slope) * (0.5 / P.FOG_FIELD_EDGE) + 0.5).mean(-1)
        x8 = np.clip(zs8 / P.FOG_FIELD_RADIUS_M, -1, 1)
        err = float(np.abs(some - (0.5 + 0.75 * x8 - 0.25 * x8 ** 3)).max())
        if err > 0.2:
            failures.append(f"model: a half-space's share from the first {P.FOG_FIELD_EARLY} samples off by {err:.2f}")
    R, E = P.FOG_FIELD_RADIUS_M, P.FOG_FIELD_EDGE
    zs = np.linspace(-2 * R, 2 * R, 1601)  # (m into a half-space of cloud)
    for name, slope in (("steep", 30.0), ("as captured", 10.0), ("gentle", 1.2)):  # (the sim's 'depth' a metre)
        for phase in (0.0, 0.3, 0.7):  # (the lattice's rows against the surface)
            rows = (np.arange(-8, 9) + phase) * H
            lat = np.stack([np.zeros_like(rows), -rows, np.zeros_like(rows)], -1)
            m_rows = model_field(lambda p: -p[..., 1] * slope, lat)
            m = np.interp(zs, rows, m_rows)  # (the reader: linear between the lattice's rows)
            fade = smooth(np.clip(2 * m - 1, 0, 1))
            x = np.clip(rows / R, -1, 1)
            exact = 0.5 + 0.75 * x - 0.25 * x ** 3  # (the share of a ball beyond a plane)
            err = float(np.abs(m_rows - exact).max())
            tol = 0.07 + 0.5 * E / slope / R
            what = f"model, {name} half-space, lattice at {phase:g}"
            if err > tol:
                failures.append(f"{what}: the share against the ball's, abs. error {err:.3f} > {tol:.3f}")
            if fade[zs <= -0.3 * R].max() > 0.02 or fade[zs >= 1.25 * R].min() < 0.98:
                failures.append(f"{what}: the fade isn't none outside and full a radius inside")
            steep = float(np.abs(np.diff(fade)).max() / (zs[1] - zs[0]))
            if steep > 3.2 / R:
                failures.append(f"{what}: the fade's steepest {steep * R:.2f} per radius (at most 3.2)")
            span = zs[np.argmax(fade > 0.9)] - zs[np.argmax(fade > 0.1)]
            if not 0.35 * R < span < 1.0 * R:
                failures.append(f"{what}: 10-90 % over {span:.0f} m")
    # a slab: thin ones thin out the fog, thick ones are full inside
    for thick, lo, hi in ((60.0, 0.0, 0.25), (100.0, 0.3, 0.9), (160.0, 0.9, 1.0), (300.0, 0.99, 1.0)):
        m = model_field(lambda p: (thick / 2 - np.abs(p[..., 1])) * 10.0, np.zeros((1, 3)))
        fade = float(smooth(np.clip(2 * m - 1, 0, 1))[0])
        if not lo <= fade <= hi:
            failures.append(f"model, a {thick:g} m slab: the fade at its middle {fade:.2f}, want {lo}-{hi}")
    # a sphere of cloud, 300 m across: full at its centre, none 40 m outside
    for d, lo, hi in ((0.0, 0.98, 1.0), (150.0, 0.0, 0.02), (190.0, 0.0, 0.0)):
        m = model_field(lambda p: (150.0 - np.linalg.norm(p, axis=-1)) * 10.0, np.array([[d, 0.0, 0.0]]))
        fade = float(smooth(np.clip(2 * m - 1, 0, 1))[0])
        if not lo <= fade <= hi:
            failures.append(f"model, a 300 m sphere: the fade {d:g} m from its centre {fade:.2f}, want {lo}-{hi}")
    return failures


def check_addon() -> list[str]:
    """The add-on's side: its buffer holds the field, its bit says so (unless developers switch the field off)."""
    cpp = (ROOT / "addon" / "src" / "atmosphere_mod.cpp").read_text(encoding="utf-8")
    failures = []
    m = re.search(r"kFogFieldRegion = (0x[0-9A-Fa-f]+), kFogFieldBytes = (\d+) \* (\d+) \* (\d+) \* (\d+);", cpp)
    if not (m and int(m[1], 16) == P.FOG_FIELD_REGION and (int(m[2]), int(m[3]), int(m[4])) == P.FOG_FIELD_N
            and int(m[5]) == P.FOG_FIELD_BYTES):
        failures.append("the add-on's fog field region")
    size = re.search(r"kDebugBufferSize = (\d+) \* 1024 \* 1024;", cpp)
    if not (size and int(size[1]) * 1024 * 1024 >= P.FOG_FIELD_REGION + NX * NY * NZ * P.FOG_FIELD_BYTES):
        failures.append("the add-on's buffer doesn't hold the fog field")
    bit = re.search(r"kFogFieldBit = 1u << (\d+);", cpp)
    if not (bit and 1 << int(bit[1]) == P.FOG_FIELD_BIT):
        failures.append("the add-on's fog field bit")
    if "(g_fog_field_off.load(std::memory_order_relaxed) ? 0 : kFogFieldBit)" not in cpp             or cpp.count("g_fog_field_off.store(load_tunable('C', 40, 0.0f) < 0.0f") != 2:
        failures.append("the add-on doesn't set the bit with its buffer bound, or not by C40")
    if "static_assert(0x1300000 + 32 * 32 * 64 * 16 <= kFogFieldRegion && kFogFieldRegion + kFogFieldBytes <= kDebugBufferSize);"             not in cpp or P.CAMVOL_TINT_REGION + 32 * 32 * 64 * 16 > P.FOG_FIELD_REGION:
        failures.append("the fog field isn't after the camera volume's tints, inside the buffer")
    return failures


def main():
    wanted = set(sys.argv[1:])
    failed = 0
    if not wanted or "addon" in wanted:
        problems = check_addon()
        print(("FAIL " if problems else "PASS ") + "the add-on's side")
        for p in problems:
            print("   ", p)
        failed += bool(problems)
    if not wanted <= {"model", "addon"} or not wanted:
        dxc = P.find_dxc()
        rows = [r for r in csv.DictReader(open(ROOT / "extracted" / "index.csv"))
                if r["entry"] == "ch_volumetric_clouds_render"]
        done = 0
        for row in rows:
            crc = Path(row["path"]).name.split(".")[0]
            if wanted - {"model", "addon"} and crc not in wanted:
                continue
            try:
                problems = check(crc, P.disassemble(ROOT / "extracted" / row["path"], dxc), done % 20 == 0 or bool(wanted))
            except P.PatchError as e:
                problems = [f"not patched: {e}"]
            done += 1
            print(("FAIL " if problems else "PASS ") + crc)
            for p in problems[:8]:
                print("   ", p)
            failed += bool(problems)
            sys.stdout.flush()
        print(f"{done} variant(s)")
    if not wanted or "model" in wanted:
        problems = check_model()
        print(("FAIL " if problems else "PASS ") + "the scheme's model")
        for p in problems:
            print("   ", p)
        failed += bool(problems)
    if failed:
        raise SystemExit(f"{failed} failed")
    print("All good.")


if __name__ == "__main__":
    main()
