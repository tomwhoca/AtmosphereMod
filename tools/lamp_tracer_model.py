"""A model of the aircraft lights' tracer (shaders/src/lamp_shadows.hlsl; tools/patch_dxil.py LAMP_*) in numpy:
what it writes for the clouds' merge from the candidates' copy and a scene. tools/test_lamp_tracer.py runs the real
shader on the GPU against it; tools/test_own_lights.py builds the merge's input with it."""
import math
from pathlib import Path

import numpy as np

import patch_dxil as P

F = np.float32
NONE = 0xFFFFFFFF


def spheres_surface(spheres):
    """first(origins, directions, t0, t1) for spheres [(centre, radius)]: the nearest surface's distance, t1: none."""
    def first(o, d, t0, t1):
        o, d = np.atleast_2d(o).astype(np.float64), np.atleast_2d(d).astype(np.float64)
        t = np.broadcast_to(np.asarray(t1, np.float64), (len(d),)).copy()
        for cen, rad in spheres:
            oc = o - np.asarray(cen)
            b = (d * oc).sum(1)
            disc = b * b - ((oc * oc).sum(1) - rad * rad)
            sq = np.sqrt(np.maximum(disc, 0))
            for root in (-b - sq, -b + sq):
                hit = (disc >= 0) & (root >= t0) & (root <= t1)
                t = np.where(hit & (root < t), root, t)
        return t
    return first


def triangles_surface(tris):
    """... for triangles [n, 3, 3] (Moeller-Trumbore, both faces)."""
    tris = np.asarray(tris, np.float64).reshape(-1, 3, 3)

    def first(o, d, t0, t1):
        o, d = np.atleast_2d(o).astype(np.float64), np.atleast_2d(d).astype(np.float64)
        o = np.broadcast_to(o, d.shape)
        t = np.broadcast_to(np.asarray(t1, np.float64), (len(d),)).copy()
        for a, b, c in tris:
            e1, e2 = b - a, c - a
            pv = np.cross(d, e2)
            det = pv @ e1
            ok = np.abs(det) > 1e-12
            inv = 1.0 / np.where(ok, det, 1.0)
            tv = o - a
            u = (tv * pv).sum(1) * inv
            qv = np.cross(tv, e1)
            v = (d * qv).sum(1) * inv
            tt = (qv @ e2) * inv
            hit = ok & (u >= 0) & (v >= 0) & (u + v <= 1) & (tt >= t0) & (tt <= t1)
            t = np.where(hit & (tt < t), tt, t)
        return t
    return first


def no_surface(o, d, t0, t1):
    return np.broadcast_to(np.asarray(t1, np.float64), (len(np.atleast_2d(d)),)).copy()


def parts_scene(parts, matrices) -> tuple:
    """A scene of parts, as a TLAS has them: parts [(triangles [n, 3, 3] in the part's own space, its instance id,
    its instance mask)], matrices [3 x 4 each]: object to world. Returns (first, part): first(origins, directions,
    t0, t1) over the parts the tracer's rays see (RAY_INSTANCE_MASK), and part(origin, direction, t1): the nearest of
    them along one ray from the origin on, (its distance, its matrix, its id), None: nothing nearer than t1."""
    seen = []
    for (tris, ident, mask), m in zip(parts, matrices):
        m = np.asarray(m, F).astype(np.float64).reshape(3, 4)
        world = np.asarray(tris, F).astype(np.float64).reshape(-1, 3) @ m[:, :3].T + m[:, 3]
        if mask & P.RAY_INSTANCE_MASK:
            seen.append((world.reshape(-1, 3, 3), m, ident))
    first = triangles_surface(np.concatenate([w for w, _, _ in seen])) if seen else no_surface
    firsts = [triangles_surface(w) for w, _, _ in seen]

    def part(o, d, t1):
        best = None
        for f, (_, m, ident) in zip(firsts, seen):
            tt = float(f(np.asarray(o, np.float64)[None, :], np.asarray(d, np.float64)[None, :], 0.0, t1)[0])
            if 0.0 < tt < t1 and (best is None or tt < best[0]):
                best = (tt, m, ident)
        return best
    return first, part


def part_axes(m):
    """A part's frame from its object-to-world matrix (float32, as the TLAS has it): its own x and y axes in the
    world, made orthonormal; "world": they are the world's own (LAMP_FRAME_WORLD: passed over); None: no two such
    axes."""
    m = np.asarray(m, F).astype(np.float64)
    x, y = m[:3, 0], m[:3, 1]
    xx, yy = float(x @ x), float(y @ y)
    if not (1e-12 < xx < 1e24 and 1e-12 < yy < 1e24):
        return None
    a = x / math.sqrt(xx)
    b = y - a * (a @ y)
    bb = float(b @ b)
    if not bb > 1e-6 * yy:
        return None
    c = b / math.sqrt(bb)
    if a[0] > 0 and c[1] > 0 and max(abs(a[1]), abs(a[2]), abs(c[0]), abs(c[2])) < P.LAMP_FRAME_WORLD:
        return "world"
    return a, c


def make_frame(c0=(1.0, 0.0, 0.0), c1=(0.0, 1.0, 0.0), t: float = -1.0, kind: int = 0, ident: int = 0,
               zoom: float = 1.0) -> dict:
    """A frame as the tracer stores it (c0, c1: float32) and uses it (c2 = c0 x c1); m: its axes as columns (a
    direction of the world's w in the frame: w @ m); t: the part's distance (a part's frame), zoom: the map's (a map's
    frame, LAMP_SHADOW_*: the part [-zoom, zoom]^2 of the octahedral square it covers)."""
    c0, c1 = (np.asarray(c, F).astype(np.float64) for c in (c0, c1))
    c2 = np.cross(c0, c1)
    return {"c0": c0, "c1": c1, "c2": c2, "m": np.stack([c0, c1, c2], 1), "t": float(F(t)),
            "mark": kind << 24 | ident & 0xFFFFFF, "zoom": float(F(zoom))}


def lamp_frame(q, axis, cone: bool, part) -> dict:
    """The frame a lamp's map is traced in (LAMP_FRAME_*): the part's it sits on. part(origin, direction, t1): the
    scene's parts (parts_scene), None: no scene, the world's axes."""
    q, axis = np.asarray(q, np.float64), np.asarray(axis, np.float64)
    if part is None or not (np.all(np.abs(q) < 1e30) and np.all(np.abs(axis) < 1e30)):
        return make_frame()

    passed = [0]

    def along(direction, t1):
        hit = part(q, direction, t1)
        axes = part_axes(hit[1]) if hit is not None else None
        if isinstance(axes, str):  # (a part with the world's own axes: passed over)
            passed[0] = 4
            return None
        return (hit[0], axes, hit[2]) if axes is not None else None
    aa = float(axis @ axis)
    if cone and 1e-12 < aa < 1e24:
        found = along(axis / math.sqrt(aa), P.LAMP_FRAME_MOUNT_M)  # (behind the lamp: its mount)
        if found:
            return make_frame(*found[1], found[0], 1, found[2])
    best, nearest = None, P.LAMP_FRAME_RAY_M
    for direction in P.LAMP_FRAME_DIRS:
        found = along(np.asarray(direction), nearest)
        if found:
            best, nearest = found, found[0]
    return make_frame(*best[1], best[0], 2 | passed[0], best[2]) if best else make_frame(kind=passed[0])


def map_zoom(z, w, disk: bool) -> float:
    """A lamp's map's zoom (float32, as the tracer): the part [-s, s]^2 of the octahedral square it covers, its beam on
    the middle; a cone's to LAMP_SHADOW_COVER times where it falls to 5 % of its most (at least LAMP_SHADOW_MIN_RAD),
    sin / (sin + cos) of that; a point light's, a disk's, a cone's to LAMP_SHADOW_FULL_RAD or more: 1, the sphere."""
    z, w = F(z), F(w)
    if not z > 1e-3 or disk:
        return 1.0
    c = np.clip((F(P.LAMP_SHADOW_CUT) - w) / z, F(-1), F(1))
    th = max(np.arccos(c) * F(P.LAMP_SHADOW_COVER), F(P.LAMP_SHADOW_MIN_RAD))
    return 1.0 if th >= F(P.LAMP_SHADOW_FULL_RAD) else float(np.sin(th) / (np.sin(th) + np.cos(th)))


def oct_decode(fx, fy):
    """The octahedral square [-1, 1]^2 to unit directions (the lower hemisphere folded out to the corners)."""
    fx, fy = np.asarray(fx, np.float64), np.asarray(fy, np.float64)
    z = 1.0 - np.abs(fx) - np.abs(fy)
    low = z < 0
    x = np.where(low, (1.0 - np.abs(fy)) * np.where(fx >= 0, 1.0, -1.0), fx)
    y = np.where(low, (1.0 - np.abs(fx)) * np.where(fy >= 0, 1.0, -1.0), fy)
    v = np.stack([x, y, z], -1)
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def oct_encode(w):
    """Directions [M, 3] (any length) to the octahedral square [-1, 1]^2 (as the merge)."""
    w = np.atleast_2d(np.asarray(w, np.float64))
    l1 = np.maximum(np.abs(w).sum(1), 1e-20)
    px, py = w[:, 0] / l1, w[:, 1] / l1
    sx, sy = np.where(px >= 0, 1.0, -1.0), np.where(py >= 0, 1.0, -1.0)
    low = w[:, 2] < 0
    return np.where(low, (1 - np.abs(py)) * sx, px), np.where(low, (1 - np.abs(px)) * sy, py)


def texel_index(x, y, fold: bool):
    """Texels' indices (arrays), up to a map's width outside read across its edges: as the octahedron folds (the
    sphere's map), or the nearest at the edge (a cone's)."""
    n = P.LAMP_SHADOW_N
    x, y = np.asarray(x, np.int64).copy(), np.asarray(y, np.int64).copy()
    if not fold:
        return np.clip(y, 0, n - 1) * n + np.clip(x, 0, n - 1)
    lo, hi = x < 0, x >= n
    x = np.where(lo, -1 - x, np.where(hi, 2 * n - 1 - x, x))
    y = np.where(lo | hi, n - 1 - y, y)
    lo, hi = y < 0, y >= n
    y = np.where(lo, -1 - y, np.where(hi, 2 * n - 1 - y, y))
    x = np.where(lo | hi, n - 1 - x, x)
    return y * n + x


def beam_of(axis) -> np.ndarray:
    axis = np.asarray(axis, np.float64)
    return -axis / np.linalg.norm(axis) if axis @ axis > 1e-12 else np.array([0, 0, 1.0])


def same_map(a, b) -> bool:
    """Whether lamps a and b (records, 16 floats) at one place would have the same map: both point lights, or both
    cones or disks with the same zoom and beam."""
    ca, cb = a[7] > 1e-3, b[7] > 1e-3
    if not (ca and cb):
        return not ca and not cb
    return (map_zoom(a[7], a[11], a[15] > 0.5) == map_zoom(b[7], b[11], b[15] > 0.5)
            and float(beam_of(a[4:7]) @ beam_of(b[4:7])) >= P.LAMP_SHADOW_SAME_BEAM)


def map_frame(part: dict, axis, cone: bool, zoom: float) -> dict:
    """A map's frame from its lamp's part's (lamp_frame's) and its zoom: a cone's or disk's on its beam, turned about
    it by the part's frame; a point light's the part's own."""
    if not cone:
        return make_frame(part["c0"], part["c1"], part["t"], part["mark"] >> 24, part["mark"], zoom)
    beam = beam_of(axis)
    pick = part["c0"] if abs(beam @ part["c0"]) < 0.9 else part["c1"]
    u = pick - beam * (beam @ pick)
    u /= np.linalg.norm(u)
    return make_frame(u, np.cross(beam, u), part["t"], part["mark"] >> 24, part["mark"], zoom)


def map_directions(zoom: float) -> np.ndarray:
    """The texels' directions in their map's frame [N * N, 3] (the octahedral square's points at their centres times
    the zoom)."""
    n = P.LAMP_SHADOW_N
    c = ((np.arange(n, dtype=F) + F(0.5)) * F(2.0 / n) - F(1)) * F(zoom)
    px, py = np.meshgrid(c, c)
    return oct_decode(px.ravel(), py.ravel())


def distance_codes(d) -> np.ndarray:
    """Distances' codes (LAMP_SHADOW_CODES of log distance from LAMP_SHADOW_START_M to LAMP_SHADOW_RAY_M)."""
    d = np.maximum(np.asarray(d, F), F(P.LAMP_SHADOW_START_M))
    return np.clip(np.floor(np.log2(d * F(1 / P.LAMP_SHADOW_START_M)) * F(P.LAMP_SHADOW_PER_OCT) + F(0.5)), 0,
                   P.LAMP_SHADOW_CODES).astype(np.int64)


def map_codes(q, first, frame: dict) -> np.ndarray:
    """The map's rays: each texel's nearest surface's code [N, N] (LAMP_SHADOW_NONE: none)."""
    n = P.LAMP_SHADOW_N
    dirs = map_directions(frame["zoom"]) @ frame["m"].T  # (c0 n.x + c1 n.y + c2 n.z)
    t = first(np.asarray(q, np.float64)[None, :], dirs, P.LAMP_SHADOW_START_M, P.LAMP_SHADOW_RAY_M)
    return np.where(t < P.LAMP_SHADOW_RAY_M, distance_codes(t), P.LAMP_SHADOW_NONE).reshape(n, n)


def map_words(codes: np.ndarray, fold: bool = False) -> np.ndarray:
    """The map's words from its rays' codes (as the tracer: eroded, the penumbra across then down in float32; fold:
    the sphere's map, its edges read across the octahedron's folds, else clamped)."""
    n, e, k = P.LAMP_SHADOW_N, P.LAMP_SHADOW_ERODE, P.LAMP_SHADOW_TAPS
    none = P.LAMP_SHADOW_NONE
    ys, xs = np.mgrid[0:n, 0:n]
    flat = codes.ravel()
    ero = np.full((n, n), none, np.int64)
    for b in range(-e, e + 1):
        for a in range(-e, e + 1):
            ero = np.minimum(ero, flat[texel_index(xs + a, ys + b, fold)])
    wts = [F(x) for x in P.LAMP_SHADOW_WEIGHTS]
    across = np.zeros((n, n), F)
    lo1 = np.full((n, n), none, np.int64)
    hi1 = np.zeros((n, n), np.int64)
    ef = ero.ravel()
    for i in range(-k, k + 1):
        c = ef[texel_index(xs + i, ys, fold)]
        on = c != none
        across = np.where(on, across + wts[abs(i)], across).astype(F)
        lo1 = np.where(on, np.minimum(lo1, c), lo1)
        hi1 = np.where(on, np.maximum(hi1, c), hi1)
    down = np.zeros((n, n), F)
    lo = np.full((n, n), none, np.int64)
    hi = np.zeros((n, n), np.int64)
    af, lf, hf = across.ravel(), lo1.ravel(), hi1.ravel()
    for j in range(-k, k + 1):
        rows = texel_index(xs, ys + j, fold)
        down = (down + wts[abs(j)] * af[rows]).astype(F)
        lo = np.minimum(lo, lf[rows])
        hi = np.maximum(hi, hf[rows])
    empty = lo == none
    lo = np.where(empty, P.LAMP_SHADOW_CODES, lo)
    hi = np.where(empty, P.LAMP_SHADOW_CODES, hi)
    b8 = np.floor(np.clip(down, F(0), F(1)) * F(255) + F(0.5)).astype(np.int64)
    return (b8 | lo << 8 | hi << 20).astype(np.uint32).ravel()


def shadow_map(q, first, frame: dict = None) -> np.ndarray:
    """The tracer's map for a lamp at q in its map's frame (map_frame's; None: the sphere in the world's axes):
    uint32 words, N * N."""
    frame = frame if frame is not None else make_frame()
    return map_words(map_codes(q, first, frame), frame["zoom"] >= 1.0)


def map_reach(words: np.ndarray, w, r, zoom: float) -> np.ndarray:
    """float64: how far a lamp reaches points at w from it (in its map's frame, [M, 3], of length r): octahedral into
    the map (its zoom), the 4 texels about each (the pair nearest the edge at its edges), their b, lo and hi bilinear,
    then 1 - b sat((code(r) - lo) / (hi - lo + soft)) (as the merge)."""
    n = P.LAMP_SHADOW_N
    w = np.atleast_2d(np.asarray(w, np.float64))
    r = np.asarray(r, np.float64)
    oct_ = oct_encode(w)
    k = (n / 2.0) / max(zoom, 1e-3)
    tex = []
    for c in (0, 1):
        tc = np.clip(oct_[c] * k + (n / 2.0 - 0.5), 0, n - 1)
        fl = np.minimum(np.floor(tc), n - 2)
        tex.append((fl.astype(np.int64), tc - fl))
    (x0, fx), (y0, fy) = tex
    lr = np.log2(np.maximum(r, P.LAMP_SHADOW_START_M) / P.LAMP_SHADOW_START_M) * P.LAMP_SHADOW_PER_OCT
    words = np.asarray(words, np.uint32).astype(np.int64).reshape(n, n)

    def fields(x, y):
        wd = words[y, x]
        return np.stack([wd & 255, (wd >> 8) & 4095, wd >> 20]).astype(np.float64)
    top = fields(x0, y0) + (fields(x0 + 1, y0) - fields(x0, y0)) * fx
    bot = fields(x0, y0 + 1) + (fields(x0 + 1, y0 + 1) - fields(x0, y0 + 1)) * fx
    b, lo, hi = top + (bot - top) * fy
    return 1 - b / 255.0 * np.clip((lr - lo) / (hi - lo + P.LAMP_SHADOW_SOFT_CODES), 0, 1)


def solid_angle(z, w):
    """The cone sat(cos z + w)^3's solid angle (a point light's: 4 pi sat(w)^3)."""
    if not z > 1e-3:
        return 4 * math.pi * min(max(w, 0.0), 1.0) ** 3
    lo, hi = np.clip(-w / z, -1, 1), np.clip((1 - w) / z, -1, 1)
    slo, shi = np.clip(lo * z + w, 0, 1), np.clip(hi * z + w, 0, 1)
    return 2 * math.pi * ((shi ** 4 - slo ** 4) / (4 * z) + 1 - hi)


def importance(rec) -> float:
    """A candidate's (its record, 16 floats): how bright the fog about it is from the camera."""
    q, col = np.asarray(rec[0:3], np.float64), np.asarray(rec[8:11], np.float64)
    if not (np.all(np.abs(q) < 1e30) and np.all(np.abs(col) < 1e30)):
        return 0.0  # (not numbers: last)
    imp = float(np.max(col) / (q @ q + P.LAMP_IMPORTANCE_M ** 2))
    return imp if 0.0 <= imp < 1e30 else 0.0


def glow_power(rec) -> float:
    """A candidate's glow's power: its cone's solid angle times its brightest channel (0: not numbers)."""
    col = np.asarray(rec[8:11], np.float64)
    if not np.all(np.abs(col) < 1e30):
        return 0.0
    with np.errstate(all="ignore"):
        p = float(solid_angle(float(rec[7]), float(rec[11])) * np.max(col))
    return p if 0.0 <= p < 1e30 else 0.0


def ranks(imp) -> list:
    return [sum(1 for j, o in enumerate(imp) if o > m or (o == m and j < i)) for i, m in enumerate(imp)]


def _basis(along, frame: dict = None):
    e0, e1 = (frame["c0"], frame["c1"]) if frame is not None else (np.array([1.0, 0, 0]), np.array([0, 1.0, 0]))
    side = np.cross(along, e0) if abs(along @ e0) < 0.9 else np.cross(along, e1)
    side /= np.linalg.norm(side)
    return side, np.cross(along, side)


def axis_probes(q, axis, first, frame: dict = None) -> tuple:
    """A spot's or disk's axis: (the part of the probes that run free, the others' mean length); the probes about
    the axis by the map's frame (None: the world's axes)."""
    axis = np.asarray(axis, np.float64)
    along = -axis / np.linalg.norm(axis) if axis @ axis > 1e-12 else np.array([0, 0, 1.0])  # (no axis: any)
    side, up = _basis(along, frame)
    dirs = [along]
    for k in range(1, P.LAMP_AXIS_PROBES):
        d = along + P.LAMP_AXIS_PROBE_TAN * (side if k & 1 else up) * (-1.0 if k > 2 else 1.0)
        dirs.append(d / np.linalg.norm(d))
    t = first(np.asarray(q, np.float64)[None, :], np.array(dirs), P.LAMP_SHADOW_START_M, P.LAMP_SHADOW_RAY_M)
    blocked = t < P.LAMP_SHADOW_RAY_M
    nb = int(blocked.sum())
    return 1.0 - nb / P.LAMP_AXIS_PROBES, float(t[blocked].mean()) if nb else 0.0


def escape_probes(q, first, frame: dict) -> tuple:
    """A point light: (the part of LAMP_FRAME_DIRS rays in its map's frame that run free, the others' mean length)."""
    dirs = np.array(P.LAMP_FRAME_DIRS) @ frame["m"].T
    t = first(np.asarray(q, np.float64)[None, :], dirs, P.LAMP_SHADOW_START_M, P.LAMP_SHADOW_RAY_M)
    blocked = t < P.LAMP_SHADOW_RAY_M
    nb = int(blocked.sum())
    return 1.0 - nb / len(P.LAMP_FRAME_DIRS), float(t[blocked].mean()) if nb else 0.0


# ---- the texture
def tex_hash(c, seed):
    c = np.asarray(c).astype(np.uint32)
    with np.errstate(over="ignore"):
        h = ((c[..., 0] * np.uint32(0x8da6b343)) ^ (c[..., 1] * np.uint32(0xd8163841)) ^ (c[..., 2] * np.uint32(0xcb1ab31f))
             ^ (np.uint32(seed) * np.uint32(0x9e3779b9)))
        h ^= h >> np.uint32(15)
        h = h * np.uint32(0x2c1b3c6d)
        h ^= h >> np.uint32(12)
        h = h * np.uint32(0x297a2d39)
        h ^= h >> np.uint32(15)
    return h


def tex_octave(t, cell, seed):
    """float32, as the shader: one octave at texels t [..., 3] (non-negative integers)."""
    period = P.LAMP_TEX_N // cell
    c0 = t // cell
    f = (t - c0 * cell).astype(F) / F(cell)
    f = f * f * (F(3) - F(2) * f)
    v = [(tex_hash((c0 + np.array([k & 1, (k >> 1) & 1, k >> 2])) % period, seed) >> np.uint32(8)).astype(F)
         * F(1 / 16777216.0) for k in range(8)]

    def lerp(a, b, s):
        return a + s * (b - a)
    x00, x10 = lerp(v[0], v[1], f[..., 0]), lerp(v[2], v[3], f[..., 0])
    x01, x11 = lerp(v[4], v[5], f[..., 0]), lerp(v[6], v[7], f[..., 0])
    return lerp(lerp(x00, x10, f[..., 1]), lerp(x01, x11, f[..., 1]), f[..., 2])


def tex_volume() -> np.ndarray:
    """The texture, uint8 [z, y, x]."""
    n = P.LAMP_TEX_N
    z, y, x = np.meshgrid(np.arange(n), np.arange(n), np.arange(n), indexing="ij")
    t = np.stack([x, y, z], -1)
    v = None
    for cell, weight, seed in P.LAMP_TEX_OCTAVES:
        o = F(weight) * tex_octave(t, cell, seed)
        v = o if v is None else v + o
    s = np.clip((v - F(0.5)) * F(P.LAMP_TEX_GAIN) + F(0.5), F(0), F(1))
    return np.floor(s * F(255) + F(0.5)).astype(np.uint8)


def tex_words(vol: np.ndarray) -> np.ndarray:
    """The volume's records: per texel (index x + N (y + N z)) two words, its trilinear cell's 8 corners."""
    n = P.LAMP_TEX_N
    out = np.zeros((n, n, n, 2), np.uint32)
    for k in range(8):
        corner = np.roll(vol, (-(k >> 2), -((k >> 1) & 1), -(k & 1)), (0, 1, 2)).astype(np.uint32)
        out[..., k >> 2] |= corner << np.uint32(8 * (k & 3))
    return out.reshape(-1, 2)


def tex_at(vol: np.ndarray, u) -> np.ndarray:
    """float64: the texture (0-1) at lattice coordinates u [..., 3] (texels), trilinear, periodic."""
    n = P.LAMP_TEX_N
    u = np.asarray(u, np.float64)
    i = np.floor(u)
    f = u - i
    i = i.astype(np.int64) & (n - 1)
    total = 0.0
    for k in range(8):
        dx, dy, dz = k & 1, (k >> 1) & 1, k >> 2
        wgt = (f[..., 0] if dx else 1 - f[..., 0]) * (f[..., 1] if dy else 1 - f[..., 1]) * (f[..., 2] if dz else 1 - f[..., 2])
        total = total + wgt * vol[(i[..., 2] + dz) & (n - 1), (i[..., 1] + dy) & (n - 1), (i[..., 0] + dx) & (n - 1)]
    return total / 255.0


def tex_streak(streak, move):
    """The texture's streaks (g, the lattice's axes) after the camera moved by move in a frame (m, the world's
    axes): eased toward sqrt(1 - 1 / k) along the way, k the texels a frame over LAMP_TEX_STREAK, at least 1; as it
    was while nothing moves."""
    turned = np.array(P.LAMP_TEX_ROT, np.float64) @ np.asarray(move, np.float64)
    travel = float(np.linalg.norm(turned))
    streak = np.asarray(streak, np.float64)
    if not travel > P.LAMP_TEX_STILL_M:
        return streak
    k = max(travel / (P.LAMP_TEX_TEXEL_M * P.LAMP_TEX_STREAK), 1.0)
    return streak + (turned * (math.sqrt(1.0 - 1.0 / k) / travel) - streak) * P.LAMP_TEX_STREAK_BLEND


def tex_offset(offset, move, streak=(0.0, 0.0, 0.0)):
    """The texture's offset after the camera moved by move (m, the world's axes) with the streaks g (after that
    move): by the move less its part along g."""
    turned = np.array(P.LAMP_TEX_ROT, np.float64) @ np.asarray(move, np.float64)
    g = np.asarray(streak, np.float64)
    x = (np.asarray(offset, np.float64) + (turned - g * (g @ turned)) / P.LAMP_TEX_TEXEL_M) / P.LAMP_TEX_N
    return (x - np.floor(x)) * P.LAMP_TEX_N


def near_sigma(points, frame: int) -> float:
    """The fog at the camera: points [(extinction, the first sample's distance, stamp word)]."""
    total, count = 0.0, 0
    for ext, first_m, stamp in points:
        ok = bool(stamp & 0x10000) and ((frame - stamp) & 0xFFFF) <= P.FOG_FRESH_FRAMES and first_m >= P.FOG_COCKPIT_M
        if ok:
            total += max(ext, 0.0) if ext == ext else 0.0
            count += 1
    return total / max(count, 1)


def prepare(records, first, raw_fresh: bool = True, part=None) -> dict:
    """The lamps the tracer writes from the candidates' records ([n, 16] floats; first: the scene; part: its parts,
    parts_scene's, None: no parts, the world's axes): per slot a dict (index: the candidate, rows: 5 x 4 floats
    with the map's address as an integer, map: the slot whose map it uses, frame: that map's (map_frame's), words: its
    own map's words or None) or None (a record that isn't numbers: empty); count."""
    recs = [np.asarray(r, np.float64) for r in records] if raw_fresh else []
    imp = [importance(r) for r in recs]
    rk = ranks(imp)
    slots = {r: i for i, r in enumerate(rk) if r < P.LAMP_MAX}
    cut = next((imp[i] for i, r in enumerate(rk) if r == P.LAMP_MAX), 0.0)
    powers = [glow_power(r) for r in recs]
    strongest = max((powers[i] for i, r in enumerate(rk) if r < P.LAMP_MAX), default=0.0)
    out = []
    for slot in range(min(len(recs), P.LAMP_MAX)):
        i = slots[slot]
        rec = recs[i]
        if not np.all(np.abs(rec) < 1e30):
            out.append(None)
            continue
        q, axis, z, w = rec[0:3], rec[4:7], rec[7], rec[11]
        mp = slot

        def at_place(a, b):
            with np.errstate(invalid="ignore"):
                return bool(np.all(np.abs(a[0:3] - b[0:3]) <= P.LAMP_SHADOW_SAME_M))
        # (an earlier lamp at its place with the same map, the first that traces its own)
        for j in range(slot):
            o = recs[slots[j]]
            if not (at_place(o, rec) and same_map(rec, o)):
                continue
            if not any(at_place(recs[slots[k]], o) and same_map(o, recs[slots[k]]) for k in range(j)):
                mp = j
                break
        share = min(max((imp[i] / cut - 1.0) / P.LAMP_RANK_FADE, 0.0), 1.0) if cut > 0 else 1.0
        cone = z > 1e-3
        # (the map's frame: its lamp's, this one or the earlier one at its place; a cone's on its beam; its zoom)
        owner = recs[slots[mp]]
        frame = map_frame(lamp_frame(owner[0:3], owner[4:7], bool(owner[7] > 1e-3), part), owner[4:7],
                          bool(owner[7] > 1e-3), map_zoom(rec[7], rec[11], rec[15] > 0.5))
        if cone:
            opened, length = axis_probes(q, axis, first, frame)
        else:
            opened, length = escape_probes(q, first, frame)
        # (a glow under LAMP_GLOW_CUT of the strongest lamp's power: none)
        glows = powers[i] > 0 and powers[i] >= P.LAMP_GLOW_CUT * strongest
        power = solid_angle(z, w) * P.LAMP_GLOW / (P.LAMP_GLOW_SAMPLES * 16 * math.pi ** 2) if glows else 0.0
        rows = np.zeros((5, 4))
        rows[0], rows[1], rows[3] = rec[0:4], rec[4:8], rec[12:16]
        rows[2] = (*(np.maximum(rec[8:11], 0) * share), w)
        rows[4] = (length, power, 0.0, opened)
        out.append({"index": i, "rows": rows, "map": mp, "address": P.LAMP_SHADOW_MAPS + P.LAMP_SHADOW_MAP_BYTES * mp,
                    "frame": frame, "words": shadow_map(q, first, frame) if mp == slot else None})
    return {"lamps": out, "count": min(len(recs), P.LAMP_MAX)}


def frame_region_words(prep: dict) -> np.ndarray:
    """The maps' frames as the tracer writes them (LAMP_FRAME_REGION: c0, the zoom, c1, the part's mark): float32
    words (the marks' bits)."""
    words = np.zeros(P.LAMP_MAX * P.LAMP_FRAME_BYTES // 4, F)
    iw = words.view(np.uint32)
    for slot, lamp in enumerate(prep["lamps"]):
        if lamp is None:
            continue
        a, fr = slot * P.LAMP_FRAME_BYTES // 4, lamp["frame"]
        words[a:a + 3], words[a + 3], words[a + 4:a + 7] = fr["c0"], fr["zoom"], fr["c1"]
        iw[a + 7] = fr["mark"]
    return words


def load_frames(path, count: int) -> list:
    """A capture's <id>_lamp_frames.f32: the first count lamps' maps' frames (make_frame's: its word 3 the map's zoom
    from 1 Dec 2026, the part's distance on 30 Nov, which reads as t); without the file (a capture before 30 Nov: the
    maps in the world's axes) the world's axes."""
    path = Path(path)
    if not path.exists():
        return [make_frame() for _ in range(count)]
    iw = np.frombuffer(path.read_bytes(), np.uint32)
    fw = iw.view(F)
    out = []
    for i in range(count):
        a = i * P.LAMP_FRAME_BYTES // 4
        out.append(make_frame(fw[a:a + 3], fw[a + 4:a + 7], float(fw[a + 3]), int(iw[a + 7]) >> 24,
                              int(iw[a + 7]) & 0xFFFFFF, float(fw[a + 3])))
    return out


def lamp_region_words(prep: dict, frame: int, glow: float, strength: float, offset, sigma: float,
                      magic: int = None, streak=(0.0, 0.0, 0.0)) -> np.ndarray:
    """The lamps' region as the tracer writes it (LAMP_REGION): float32 words (the integers' bits)."""
    words = np.zeros(P.LAMP_BYTES // 4, F)
    iw = words.view(np.uint32)
    iw[0], iw[1] = (frame & 0xFFFF) | P.LAMP_STAMP_BIT, prep["count"]
    words[2], words[3] = glow, strength
    words[4:7], words[7] = offset, sigma
    iw[8] = P.LAMP_TEX_MAGIC if magic is None else magic
    words[12:15] = streak
    for slot, lamp in enumerate(prep["lamps"]):
        if lamp is None:
            continue
        a = (P.LAMP_HEADER + P.LAMP_RECORD * slot) // 4
        words[a:a + 20] = lamp["rows"].ravel()
        iw[a + 18] = lamp["address"]
    return words


def load_lamps(path) -> tuple:
    """A capture's <id>_lamps.f32: (header, lamps as the merge reads them). The lamps' table of 28 Nov 2026 on (64
    bytes, then records of 80: the candidates' 4 rows and the tracer's) or the copy before it (16 bytes: stamp,
    count, the narrowing, the glow's strength; records of 48, no probes: beams free, the falloff 1 / (d^2 + 1))."""
    raw = Path(path).read_bytes()
    iw = np.frombuffer(raw[:len(raw) // 4 * 4], np.uint32)
    fw = iw.view(F).astype(np.float64)
    if len(raw) == 16 + 33 * 48:
        n = min(int(iw[1]), 32)
        head = {"stamp": int(iw[0]), "count": n, "narrow": float(fw[2]), "glow": float(fw[3]), "old": True}
        lamps = []
        for i in range(n):
            r = fw[4 + 12 * i:16 + 12 * i]
            lamps.append({"q": r[0:3], "R": r[3], "axis": r[4:7], "z": r[7], "col": r[8:11], "w": r[11], "off": 0.0,
                          "c": 1.0, "r": 0.0, "hs": 0.0, "plen": 0.0, "popen": 1.0, "map": None,
                          "gpow": solid_angle(r[7], r[11]) * P.LAMP_GLOW / (P.LAMP_GLOW_SAMPLES * 16 * math.pi ** 2)})
        return head, lamps
    stamps = P.LAMP_STAMP_BIT | P.LAMP_STAMP_30NOV | P.LAMP_STAMP_28NOV  # (the same records)
    n = min(int(iw[1]), P.LAMP_MAX) if iw[0] & stamps else 0
    head = {"stamp": int(iw[0]), "count": n, "glow": float(fw[2]), "strength": float(fw[3]), "offset": fw[4:7].copy(), "streak": fw[12:15].copy(),
            "sigma": float(fw[7]), "textured": int(iw[8]) == P.LAMP_TEX_MAGIC, "old": False}
    lamps = []
    for i in range(n):
        a = (P.LAMP_HEADER + P.LAMP_RECORD * i) // 4
        r = fw[a:a + 20].reshape(5, 4)
        lamps.append({"q": r[0, :3], "R": r[0, 3], "axis": r[1, :3], "z": r[1, 3], "col": r[2, :3], "w": r[2, 3],
                      "off": r[3, 0], "c": r[3, 1], "r": r[3, 2], "hs": r[3, 3], "plen": r[4, 0], "gpow": r[4, 1],
                      "popen": r[4, 3], "map": (int(iw[a + 18]) - P.LAMP_SHADOW_MAPS) // P.LAMP_SHADOW_MAP_BYTES})
    return head, lamps
