"""The aircraft lights' tracer (shaders/src/lamp_shadows.hlsl) run on this PC's GPU (build/lab/lamplab.exe, built
from tools/lab) against its model (tools/lamp_tracer_model.py): the ranking of more candidates than lamps, their
records, the probes, the shadow maps in a scene of triangles in parts (each with its own matrix, as a TLAS's
instances), the maps' frames (the part a lamp sits on) and the whole scene turned (the maps as they were), the header
(the fog at the camera, the texture's offset over several frames, a repeated frame, a camera cut), the texture's
volume, a stale copy, the switch off.
Skips (exit 0, a line saying so) without the lab's program, dxc or a GPU with inline ray tracing.

    python tools/test_lamp_tracer.py
"""
import math
import re
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import lamp_tracer_model as M  # noqa: E402
import patch_dxil as P  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LAB = ROOT / "build" / "lab"
F = np.float32
FAILURES = []
BITS = P.LAMPS_ON_BIT | P.DEBUG_BUFFER_TYPES | P.LAMP_SHADOW_TLAS_BIT


def check(what: str, ok: bool, detail: str = "") -> None:
    if not ok:
        FAILURES.append(what)
        print(f"FAIL {what}" + (f": {detail}" if detail else ""))


def quad(a, b, c, d):
    return [[a, b, c], [a, c, d]]


def rotation(rng) -> np.ndarray:
    q, _ = np.linalg.qr(rng.normal(0, 1, (3, 3)))
    return q * np.sign(np.linalg.det(q))


def turn(bank: float, heading: float, pitch: float) -> np.ndarray:
    """A turn of the whole scene about the camera (degrees)."""
    b, h, pt = (math.radians(x) for x in (bank, heading, pitch))
    rz = np.array([[math.cos(b), -math.sin(b), 0], [math.sin(b), math.cos(b), 0], [0, 0, 1]])
    ry = np.array([[math.cos(h), 0, math.sin(h)], [0, 1, 0], [-math.sin(h), 0, math.cos(h)]])
    rx = np.array([[1, 0, 0], [0, math.cos(pt), -math.sin(pt)], [0, math.sin(pt), math.cos(pt)]])
    return ry @ rx @ rz


def scene_parts(rng) -> tuple:
    """The scene in parts (the airframe's stand-ins), each in its own space with its matrix to the world, as a TLAS's
    instances: a wall, a wing over part of the lamps, a small plate (its matrix scaled unevenly, sheared and
    mirrored), a sheet through the middle of everything that the tracer's rays don't see (its mask without
    RAY_INSTANCE_MASK), and last a small plate whose matrix has the world's own axes (5 cm above one lamp: its
    frame's search passes it over). Returns (parts [(triangles, id, mask)], matrices [3 x 4])."""
    world = [
        (quad((6.0, -60, -60), (6.0, 60, -60), (6.0, 60, 60), (6.0, -60, 60)), 11, 0xFF, np.eye(3)),       # a wall at x = 6
        (quad((-30.0, 1.5, -8), (2.0, 1.5, -8), (2.0, 1.5, 8), (-30.0, 1.5, 8)), 22, 0x01, np.eye(3)),     # a wing at y = 1.5
        (quad((-12.0, -6, 3.0), (-9.0, -6, 3.0), (-9.0, -3, 3.0), (-12.0, -3, 3.0)), 33, 0xFF,             # a plate at z = 3
         np.array([[1.5, 0.3, 0.0], [0.0, -0.7, 0.0], [0.0, 0.0, 2.0]])),
        (quad((-40.0, -2.0, -40), (40.0, -2.0, -40), (40.0, -2.0, 40), (-40.0, -2.0, 40)), 44, 0xFE, np.eye(3)),  # unseen
        (quad((-15.055, 1.45, -3.05), (-14.935, 1.45, -3.05), (-14.935, 1.45, -2.93), (-15.055, 1.45, -2.93)), 55, 0xFF,
         None),                                                                                            # the world's axes
    ]
    parts, matrices = [], []
    for tris, ident, mask, shape in world:
        a = rotation(rng) @ shape if shape is not None else np.eye(3)
        shift = rng.uniform(-20, 20, 3)
        own = (np.array(tris, np.float64).reshape(-1, 3) - shift) @ np.linalg.inv(a).T
        parts.append((own.reshape(-1, 3, 3).astype(F), ident, mask))
        matrices.append(np.concatenate([a, shift[:, None]], 1).astype(F))
    return parts, matrices


def plate_away(matrices: list) -> list:
    """The scene's matrices with the last part (the plate with the world's axes) out of every ray's reach."""
    far = matrices[-1].copy()
    far[1, 3] += 1000.0
    return matrices[:-1] + [far]


def turned(matrices: list, recs: np.ndarray, r: np.ndarray) -> tuple:
    """The scene's matrices and the candidates after the turn r about the camera (the aircraft and its lamps)."""
    ms = [np.concatenate([r @ m[:, :3].astype(np.float64), (r @ m[:, 3].astype(np.float64))[:, None]], 1).astype(F)
          for m in matrices]
    out = recs.copy()
    out[:, 0:3], out[:, 4:7] = recs[:, 0:3] @ r.T, recs[:, 4:7] @ r.T
    return ms, out.astype(F).astype(np.float64)


def same_place_maps(prep: dict, indices, shared: bool) -> bool:
    """Whether the candidates at one place (all of them lamps) have one map and frame (shared) or each their own."""
    lamps = [l for l in prep["lamps"] if l and l["index"] in indices]
    if len(lamps) != len(indices):
        return False
    maps = {l["map"] for l in lamps}
    frames = {tuple(np.round(l["frame"]["m"].ravel(), 6)) for l in lamps}
    return (len(maps) == 1 and len(frames) == 1) if shared else (len(maps) == len(lamps) == len(frames))


def made_up_candidates(rng, n: int) -> np.ndarray:
    """n candidates' records [n, 16]: spots, disks and point lights about the camera, some at one place, one whose
    colour isn't a number (among the brightest)."""
    recs = np.zeros((n, 16))
    for i in range(n):
        q = np.array([rng.uniform(-25, 4), rng.uniform(-8, 1.0), rng.uniform(-6, 2.5)])
        if i in (7, 19, 23):
            q = recs[3, 0:3].copy()  # (one place: one map)
        axis = rng.normal(0, 1, 3)
        axis /= np.linalg.norm(axis)
        kind = i % 4  # 0, 1: spot, 2: point, 3: disk
        z, w = (rng.uniform(1.2, 40), -rng.uniform(0.1, 30)) if kind != 2 else (0.0, 1.0)
        col = rng.uniform(50, 3e5, 3) * (1.0 if i % 3 else 0.02)
        recs[i] = (*q, rng.uniform(6, 600), *axis, z, *col, w,
                   rng.uniform(0.05, 2.0) if kind == 3 else 0.0, 1.0 if i % 5 else 0.02, rng.uniform(0, 0.3),
                   1.0 if kind == 3 else 0.0)
    # (a spot 0.1 m under the wing, shining down: its mount is nearer than the map's rays start, LAMP_SHADOW_START_M)
    recs[13, 0:3], recs[13, 4:8], recs[13, 11] = (-5.0, 1.4, 0.5), (0.0, 1.0, 0.0, 6.0), -4.0
    # (another, with a small plate in the world's own axes 5 cm above it, before the wing: passed over; and a bright
    # spot with no part within LAMP_FRAME_RAY_M: its map in the world's axes)
    recs[17, 0:3], recs[17, 4:8], recs[17, 11] = (-15.0, 1.4, -3.0), (0.0, 1.0, 0.0, 6.0), -4.0
    recs[29, 0:3], recs[29, 8:11] = (-25.0, -30.0, 30.0), 3e5
    # (spots on their mounts: under the wing, before the wall, before the plate whose matrix is skewed and mirrored)
    for i, q, axis in ((21, (-20.0, 0.9, 4.0), (0.3, 0.9, 0.1)), (25, (4.5, -5.0, -2.0), (1.0, 0.2, -0.1)),
                       (33, (-10.5, -4.5, 1.0), (0.1, -0.05, 1.0)), (37, (-2.0, 1.2, -6.0), (0.0, 1.0, 0.2))):
        recs[i, 0:3], recs[i, 4:7] = q, np.array(axis) / np.linalg.norm(axis)
    # (four at one place, disks all: 3 and 7 the same beam and cone, so one map, the first's (its mount the wall 4.5 m
    # off); 19 another beam (its mount the wing 0.5 m above), 23 another again (nothing behind it): maps of their own;
    # and two point lights at one place, 5 and 9 (one map, the sphere's))
    for i, axis in ((3, (1.0, 0.0, 0.0)), (7, (1.0, 0.0, 0.0)), (19, (0.0, 1.0, 0.0)), (23, (-0.98, 0.0, 0.2))):
        recs[i, 0:3], recs[i, 4:7] = (1.5, 1.0, 0.0), np.array(axis) / np.linalg.norm(axis)
    recs[7, 7], recs[7, 11] = recs[3, 7], recs[3, 11]
    recs[9, 0:3], recs[9, 4:8], recs[9, 11] = recs[5, 0:3], recs[5, 4:8], recs[5, 11]
    # (a point light with the wall along its axis, 3 m off: no mount is looked for, the nearest part it is)
    recs[26, 0:3], recs[26, 4:7] = (3.0, -5.0, 1.0), (1.0, 0.0, 0.0)
    recs[11, 8] = np.nan
    recs[11, 9:11] = 9e5
    return recs.astype(F).astype(np.float64)


def raw_bytes(recs: np.ndarray, stamp: int, glow: float, tex: float, narrow: float = 16.0) -> bytes:
    head = struct.pack("<2I3f3I", stamp, len(recs), narrow, glow, tex, 0, 0, 0)
    return head + recs.astype(F).tobytes()


def fog_bytes(points) -> bytes:
    out = b""
    for ext, first_m, stamp in points:
        out += struct.pack("<4f", ext, 0, 0, 0) + struct.pack("<If2I", stamp, first_m, 0, 0)
    return out


def step_bytes(flags: int, g132, g133, patches, matrices, view=None) -> bytes:
    """A step: ModParams, Global (the camera now and a frame ago; view: (forward, up), the view's axes in Global[134-136]
    and scales of 1 in [170].x, [171].y: 90 deg), the patches, the parts' matrices."""
    params = np.zeros(16, np.uint32)
    params[0] = flags
    glob = np.zeros((300, 4), F)
    glob[132, :3], glob[133, :3] = g132, g133
    if view is not None:
        fwd, up = (np.asarray(v, np.float64) / np.linalg.norm(v) for v in view)
        glob[134, :3], glob[135, :3], glob[136, :3] = np.cross(up, fwd), up, fwd
        glob[170, 0], glob[171, 1] = 1.0, 1.0
    out = b"".join(np.asarray(m, F).tobytes() for m in matrices)  # (the parts' matrices: the TLAS of this step)
    out += params.tobytes() + glob.tobytes() + struct.pack("<I", len(patches))
    for offset, data in patches:
        out += struct.pack("<2I", offset, len(data)) + data + b"\0" * (-len(data) % 4)
    return out


def run(steps: list, parts: list, outs: list, cso: Path) -> list:
    ntri = sum(len(tris) for tris, _, _ in parts)
    scene = struct.pack("<8I", 0x42414C4C, 2, 24 << 20, P.LAMP_MAX, ntri, len(outs), len(steps), len(parts))
    scene += b"".join(np.asarray(tris, F).tobytes() for tris, _, _ in parts)
    at = 0
    for tris, ident, mask in parts:
        scene += struct.pack("<4I", at, len(tris), ident, mask)
        at += len(tris)
    for o in outs:
        scene += struct.pack("<2I", *o)
    scene += b"".join(steps)
    (LAB / "lamplab_scene.bin").write_bytes(scene)
    res = subprocess.run([str(LAB / "lamplab.exe"), str(LAB / "lamplab_scene.bin"), str(cso), str(LAB / "lamplab_out.bin")],
                         capture_output=True, text=True)
    if res.returncode == 3:
        return None
    if res.returncode:
        raise SystemExit(f"lamplab failed: {res.stderr}")
    raw = (LAB / "lamplab_out.bin").read_bytes()
    per = sum(b for _, b in outs)
    result = []
    for s in range(len(steps)):
        at, regions = s * per, []
        for _, b in outs:
            regions.append(raw[at:at + b])
            at += b
        result.append(regions)
    return result


def compare_lamps(tag: str, got: bytes, prep: dict, want_head: dict) -> None:
    gw = np.frombuffer(got, F)
    gi = np.frombuffer(got, np.uint32)
    check(f"{tag}: the stamp and the count", int(gi[0]) == want_head["stamp"] and int(gi[1]) == prep["count"],
          f"{gi[0]:#x} {gi[1]} vs {want_head['stamp']:#x} {prep['count']}")
    check(f"{tag}: the glow's strength", abs(float(gw[2]) - want_head["glow"]) < 1e-6, f"{gw[2]}")
    check(f"{tag}: the texture's strength", abs(float(gw[3]) - want_head["strength"]) < 1e-5,
          f"{gw[3]} vs {want_head['strength']}")
    d = np.abs(((gw[4:7].astype(np.float64) - want_head["offset"]) + P.LAMP_TEX_N / 2) % P.LAMP_TEX_N - P.LAMP_TEX_N / 2)
    check(f"{tag}: the texture's offset", d.max() < 2e-3, f"{gw[4:7]} vs {want_head['offset']}")
    check(f"{tag}: the fog at the camera", abs(float(gw[7]) - want_head["sigma"]) < 1e-7 + 1e-5 * want_head["sigma"],
          f"{gw[7]} vs {want_head['sigma']}")
    check(f"{tag}: the texture's mark", int(gi[8]) == want_head.get("mark", P.LAMP_TEX_MAGIC), f"{gi[8]:#x}")
    check(f"{tag}: the texture's streaks", np.abs(gw[12:15].astype(np.float64) - want_head["streak"]).max() < 2e-6
          and float(gw[15]) == 0.0, f"{gw[12:16]} vs {want_head['streak']}")
    probes_off = 0
    for slot, lamp in enumerate(prep["lamps"]):
        a = (P.LAMP_HEADER + P.LAMP_RECORD * slot) // 4
        rows = gw[a:a + 20].astype(np.float64).reshape(5, 4)
        if lamp is None:
            check(f"{tag}: slot {slot} empty (not numbers)", not gi[a:a + 20].any())
            continue
        w = lamp["rows"]
        ok = np.allclose(rows[[0, 1, 3]], w[[0, 1, 3]], rtol=1e-6, atol=1e-7)
        check(f"{tag}: slot {slot} (candidate {lamp['index']}): its place, axis, cone and falloff", ok,
              f"{rows[[0, 1, 3]]} vs {w[[0, 1, 3]]}")
        check(f"{tag}: slot {slot}: its colour times its share", np.allclose(rows[2], w[2], rtol=2e-5, atol=1e-6),
              f"{rows[2]} vs {w[2]}")
        check(f"{tag}: slot {slot}: the glow's power", abs(rows[4, 1] - w[4, 1]) <= 2e-5 * abs(w[4, 1]) + 1e-12,
              f"{rows[4, 1]} vs {w[4, 1]}")
        check(f"{tag}: slot {slot}: its map", int(gi[a + 18]) == lamp["address"], f"{gi[a + 18]:#x} vs {lamp['address']:#x}")
        if abs(rows[4, 3] - w[4, 3]) > 1e-6 or abs(rows[4, 0] - w[4, 0]) > 2e-3 * max(w[4, 0], 1.0):
            probes_off += 1
            step = 1.0 / (P.LAMP_AXIS_PROBES if w[1, 3] > 1e-3 else len(P.LAMP_FRAME_DIRS))
            check(f"{tag}: slot {slot}: its probes within one ray", abs(rows[4, 3] - w[4, 3]) <= step + 1e-6,
                  f"open {rows[4, 3]} vs {w[4, 3]}, length {rows[4, 0]} vs {w[4, 0]}")
    check(f"{tag}: the probes ({probes_off} lamps off by a ray at an edge)", probes_off <= 2)


def frames_of(got: bytes) -> list:
    """The maps' frames the tracer wrote (LAMP_FRAME_REGION): per lamp (c0, c1, the map's zoom, the part's mark)."""
    gw, gi = np.frombuffer(got, F), np.frombuffer(got, np.uint32)
    per = P.LAMP_FRAME_BYTES // 4
    return [(gw[a:a + 3].astype(np.float64), gw[a + 4:a + 7].astype(np.float64), float(gw[a + 3]), int(gi[a + 7]))
            for a in range(0, P.LAMP_MAX * per, per)]


def compare_frames(tag: str, got: bytes, prep: dict) -> None:
    kinds = {}
    for slot, (lamp, (c0, c1, zoom, mark)) in enumerate(zip(prep["lamps"], frames_of(got))):
        if lamp is None:
            continue
        fr = lamp["frame"]
        cone = lamp["rows"][1, 3] > 1e-3
        kinds[fr["mark"] >> 24] = kinds.get(fr["mark"] >> 24, 0) + 1
        if not fr["mark"] >> 24 & 3 and not cone:
            check(f"{tag}: slot {slot}'s frame: none found, a point light's in the world's axes", (mark >> 24) & 3 == 0
                  and zoom == 1.0 and np.array_equal(c0, [1.0, 0, 0]) and np.array_equal(c1, [0, 1.0, 0]),
                  f"{mark:#x} {c0} {c1} {zoom}")
        check(f"{tag}: slot {slot}'s frame: the part (how it was found, its id)", mark == fr["mark"],
              f"{mark:#x} vs {fr['mark']:#x}")
        check(f"{tag}: slot {slot}'s map's zoom", abs(zoom - fr["zoom"]) <= 1e-5 * fr["zoom"], f"{zoom} vs {fr['zoom']}")
        if mark != fr["mark"]:
            continue
        check(f"{tag}: slot {slot}'s frame: its axes", np.abs(c0 - fr["c0"]).max() < 2e-5 and np.abs(c1 - fr["c1"]).max() < 2e-5,
              f"{c0} {c1} vs {fr['c0']} {fr['c1']}")
        check(f"{tag}: slot {slot}'s frame: orthonormal", abs(c0 @ c0 - 1) < 1e-5 and abs(c1 @ c1 - 1) < 1e-5 and abs(c0 @ c1) < 1e-5)
        if cone:  # (a cone's or disk's: on its beam)
            beam = M.beam_of(lamp["rows"][1, :3])
            check(f"{tag}: slot {slot}'s frame on its beam", np.abs(np.cross(c0, c1) - beam).max() < 3e-5)
    print(f"{tag}: the frames' parts: the lamp's mount, the nearest, the nearest past a part with the world's axes, "
          f"none: {[kinds.get(k, 0) for k in (1, 2, 6, 0)]}")


def map_words_of(got: bytes, slot: int) -> np.ndarray:
    """A map the tracer wrote: its texels' words."""
    gi = np.frombuffer(got, np.uint32)
    head = (P.LAMP_SHADOW_MAPS - P.LAMP_SHADOW_REGION) // 4
    per = P.LAMP_SHADOW_MAP_BYTES // 4
    return gi[head + slot * per: head + (slot + 1) * per]


def texels(words: np.ndarray) -> tuple:
    """A map's texels: the blocked weight (0-255), the nearest and farthest codes."""
    w = np.asarray(words, np.uint32).astype(np.int64)
    return w & 255, (w >> 8) & 4095, w >> 20


# (one ray that differs, at an edge, moves a texel's weight by at most the middle weight squared: 16 of 255)
ONE_RAY = int(255 * P.LAMP_SHADOW_WEIGHTS[0] ** 2) + 1


def map_change(a: np.ndarray, b: np.ndarray) -> float:
    """The part of a map's texels whose blocked weight differs by more than one ray's, or whose codes differ by more
    than 2 where they are blocked."""
    ba, la, ha = texels(a)
    bb, lb, hb = texels(b)
    codes = ((ba > 0) | (bb > 0)) & ((np.abs(la - lb) > 2) | (np.abs(ha - hb) > 2))
    return float(((np.abs(ba - bb) > ONE_RAY) | codes).mean())


def compare_maps(tag: str, got: bytes, prep: dict) -> None:
    gi = np.frombuffer(got, np.uint32)
    worst = 0.0
    for slot, lamp in enumerate(prep["lamps"]):
        if lamp is None:
            continue
        check(f"{tag}: slot {slot}'s map in the table", int(gi[4 + slot]) == lamp["map"], f"{gi[4 + slot]} vs {lamp['map']}")
        if lamp["words"] is None:
            continue
        g = map_words_of(got, slot)
        off = map_change(g, lamp["words"])
        worst = max(worst, off)
        bg, _, _ = texels(g)
        bw, _, _ = texels(lamp["words"])
        if off > 0.02 or float(np.abs(bg - bw).mean()) > 0.5:
            check(f"{tag}: slot {slot}'s map", False, f"{100 * off:.2f} % of its texels differ; the weights by "
                  f"{float(np.abs(bg - bw).mean()):.3f} of 255 on average")
    print(f"{tag}: the maps' texels off by more than one ray at an edge: at most {100 * worst:.3f} % of a map")


def box(x0, x1, y0, y1, z0, z1) -> list:
    """A box's 12 triangles."""
    c = [(x, y, z) for z in (z0, z1) for y in (y0, y1) for x in (x0, x1)]
    faces = ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3))
    return [tri for a, b, c_, d in faces for tri in quad(c[a], c[b], c[c_], c[d])]


def keep_scenario(dxc: Path, src: Path, step: int = 1) -> None:
    """The lamps MSFS's list leaves out for the view, kept (CACHE_*), on the GPU, the tracer built with CACHE_STEADY 3
    and CACHE_KEEP 6 runs. step: the frames (presents) from one run to the next: 1, or frame generation's 2 or 3 (the
    cache's halves by the runs, not the frame's parity; the copy a run old). Frames below as runs (step 1).
    An aircraft of two parts (a fuselage, a pylon at x = 7.6), the camera at its nose:
      A a spot on the pylon shining out to +x (its sphere: from x = 8 to about 29), B a point light by the camera (its
      sphere holds the camera: always listed), C a spot shining out to -x from x = -8, S a spot by A (a flash).
    Frames 200-203 the view looks to +x (A, B, C listed: C as steady); 204 to -x: A left out (kept); 205, 206 the
    aircraft moves 0.3 m and turns 0.5 deg a frame (A re-found on the pylon); 206 C gone in view (switched off: gone);
    207 to +x, A listed again (once); 208-209 S listed (a flash), 210 to -x (A kept, S not: 2 frames); A kept until
    CACHE_KEEP frames out of the list (gone at 216). All of it at an attitude (20 deg of heading, 3 of bank, 2 of
    pitch: a part with the world's own axes is passed over as no mount)."""
    cso = LAB / f"lamp_shadows_keep{step}.cso"
    res = subprocess.run([str(dxc), "-nologo", "-T", "cs_6_5", "-E", "main", "-O3", "-D", f"CACHE_STEADY={3 * step}",
                          "-D", f"CACHE_KEEP={6 * step}", "-Fo", str(cso), str(src)], capture_output=True, text=True)
    if res.returncode:
        check("the tracer with a short keep compiles", False, res.stderr)
        return
    parts = [(np.array(box(-2.0, 2.0, -3.5, -0.5, -20.0, 5.0), F), 61, 0xFF),
             (np.array(quad((7.6, -3.0, -11.0), (7.6, -1.0, -11.0), (7.6, -1.0, -9.0), (7.6, -3.0, -9.0)), F), 62, 0xFF)]
    z30 = 1.0 / (math.cos(math.radians(10)) - math.cos(math.radians(30)))
    w30 = -z30 * math.cos(math.radians(30))

    def spot(q, beam, colour):
        beam = np.asarray(beam, np.float64) / np.linalg.norm(beam)
        return np.array([*q, 20.0, *(-beam), z30, *colour, w30, 0.0, 1.0, 0.0, 0.0])
    lamps = {"A": spot((8.0, -2.0, -10.0), (1, 0, 0), (900.0, 10.0, 10.0)),
             "B": np.array([1.0, 1.0, 2.0, 30.0, 0, 0, 0, 0.0, 10.0, 900.0, 10.0, 1.0, 0.0, 1.0, 0.0, 0.0]),
             "C": spot((-8.0, -2.0, -10.0), (-1, 0, 0), (10.0, 10.0, 900.0)),
             "S": spot((8.0, -2.0, -12.0), (1, 0, 0), (500.0, 500.0, 500.0))}
    turn_ = turn(0.0, 0.5, 0.0)
    shift = np.array([0.0, 0.0, 0.3])
    base = turn(3.0, 20.0, 2.0)

    def moved(times):
        """The parts' matrices and a lamp's record after times frames of the move."""
        r, tr = base, np.zeros(3)
        for _ in range(times):
            r, tr = turn_ @ r, turn_ @ tr + shift
        mats = [np.concatenate([r, tr[:, None]], 1).astype(F) for _ in parts]

        def lamp(name):
            rec = lamps[name].copy()
            rec[0:3], rec[4:7] = r @ rec[0:3] + tr, r @ rec[4:7]
            return rec.astype(F).astype(np.float64)
        return mats, lamp
    right, left = (base @ [1.0, 0, 0], base @ [0, 1.0, 0]), (base @ [-1.0, 0, 0], base @ [0, 1.0, 0])
    flags = BITS | P.FOG_FIELD_BIT
    plan = []  # (frame, the moves so far, the view, the names listed)
    for f in range(200, 204):
        plan.append((f, 0, right, "ABC"))
    plan += [(204, 0, left, "BC"), (205, 1, left, "BC"), (206, 2, left, "B"), (207, 2, right, "AB"),
             (208, 2, right, "ABS"), (209, 2, right, "ABS")]
    for f in range(210, 217):
        plan.append((f, 2, left, "B"))
    steps = []
    for f, n, view, names in plan:
        mats, lamp = moved(n)
        recs = np.array([lamp(c) for c in names])
        at = 200 + step * (f - 200)  # (the run's frame)
        steps.append(step_bytes(flags | at << 16, (0, 0, 0), (0, 0, 0),
                                [(P.LAMP_RAW_REGION, raw_bytes(recs, 0x10000 | (at - step), 1.0, 0.0, 1.0))], mats, view))
    got = run(steps, parts, [(P.LAMP_REGION, P.LAMP_BYTES)], cso)
    if got is None:
        return

    def table(k):
        """Step k's lamps: name (by colour) -> (place, axis), and how many of each."""
        w = np.frombuffer(got[k][0], F).astype(np.float64)
        n = int(np.frombuffer(got[k][0], np.uint32)[1])
        found, counts = {}, {}
        for s in range(n):
            a = (P.LAMP_HEADER + P.LAMP_RECORD * s) // 4
            rows = w[a:a + 20].reshape(5, 4)
            name = next((c for c, rec in lamps.items() if np.allclose(rows[2, :3] / max(rows[2, :3].max(), 1e-9),
                                                                         rec[8:11] / rec[8:11].max(), atol=1e-3)), "?")
            counts[name] = counts.get(name, 0) + 1
            found[name] = (rows[0, :3].copy(), rows[1, :3].copy())
        return found, counts
    for k, (f, n, view, names) in enumerate(plan):
        found, counts = table(k)
        _, lamp = moved(n)
        want = set(names)
        if f in range(204, 207) or f in range(210, 216):
            want |= {"A"}  # (left out for the view: kept)
        if f == 204 or f == 205:
            want |= set()
        tag = f"frame {f}" if step == 1 else f"{step} frames a run, run {f - 200}"
        check(f"{tag}: the lamps {''.join(sorted(want))}, each once", set(counts) == want and all(v == 1 for v in counts.values()),
              f"{counts}")
        if "A" in found:
            q, ax = found["A"]
            rec = lamp("A")
            check(f"{tag}: A where it is ({'kept, re-found on its mount' if 'A' not in names else 'listed'})",
                  np.abs(q - rec[0:3]).max() < 2e-3 and np.abs(ax - rec[4:7]).max() < 2e-4,
                  f"{q} {ax} vs {rec[0:3]} {rec[4:7]}")


def main() -> int:
    exe = LAB / "lamplab.exe"
    dxc = sorted(Path(r"C:\Program Files (x86)\Windows Kits\10\bin").glob("10.*/x64/dxc.exe"))
    if not exe.exists() or not dxc:
        print("the tracer on the GPU: skipped (build/lab/lamplab.exe or dxc missing)")
        return 0
    src = ROOT / "shaders" / "src" / "lamp_shadows.hlsl"
    cso = LAB / "lamp_shadows_test.cso"
    res = subprocess.run([str(dxc[-1]), "-nologo", "-T", "cs_6_5", "-E", "main", "-O3", "-Fo", str(cso), str(src)],
                         capture_output=True, text=True)
    if res.returncode:
        check("the tracer compiles", False, res.stderr)
        return 1
    # the shader's constants are the patcher's
    hl = src.read_text(encoding="utf-8")
    want = {"RAW_REGION": hex(P.LAMP_RAW_REGION), "RAW_HEADER": P.LAMP_RAW_HEADER, "RAW_RECORD": P.LAMP_RAW_RECORD,
            "RAW_MAX": P.LIGHT_MAX, "LAMP_REGION": hex(P.LAMP_REGION), "LAMP_HEADER": P.LAMP_HEADER,
            "LAMP_RECORD": P.LAMP_RECORD, "LAMP_MAX": P.LAMP_MAX, "LAMP_FRESH_FRAMES": P.LAMP_FRESH_FRAMES,
            "LAMP_STAMP_BIT": hex(P.LAMP_STAMP_BIT) + "u",
            "IMPORTANCE_M": P.LAMP_IMPORTANCE_M, "RANK_FADE": P.LAMP_RANK_FADE,
            "GLOW_FACTOR": P.LAMP_GLOW / (P.LAMP_GLOW_SAMPLES * 16 * math.pi ** 2), "GLOW_CUT": P.LAMP_GLOW_CUT,
            "SHADOW_REGION": hex(P.LAMP_SHADOW_REGION), "SHADOW_N": P.LAMP_SHADOW_N,
            "SHADOW_START_M": P.LAMP_SHADOW_START_M, "SHADOW_RAY_M": P.LAMP_SHADOW_RAY_M,
            "SHADOW_SAME_M": P.LAMP_SHADOW_SAME_M, "SHADOW_ERODE": P.LAMP_SHADOW_ERODE,
            "SHADOW_SAME_BEAM": P.LAMP_SHADOW_SAME_BEAM, "SHADOW_CUT": P.LAMP_SHADOW_CUT,
            "SHADOW_COVER": P.LAMP_SHADOW_COVER, "SHADOW_MIN_RAD": P.LAMP_SHADOW_MIN_RAD, "SHADOW_ERODE": P.LAMP_SHADOW_ERODE,
            "SHADOW_FULL_RAD": P.LAMP_SHADOW_FULL_RAD, "SHADOW_TAPS": P.LAMP_SHADOW_TAPS,
            "SHADOW_PER_OCT": P.LAMP_SHADOW_PER_OCT, "SHADOW_NONE": hex(P.LAMP_SHADOW_NONE) + "u",
            "CACHE_REGION": hex(P.LAMP_CACHE_REGION), "CACHE_BYTES": P.LAMP_CACHE_BYTES,
            "CACHE_HALF_MAGIC": hex(P.LAMP_CACHE_HALF_MAGIC) + "u",
            "CACHE_STEADY": P.LAMP_CACHE_STEADY, "CACHE_KEEP": P.LAMP_CACHE_KEEP, "CACHE_MATCH_M": P.LAMP_CACHE_MATCH_M,
            "CACHE_MATCH_PART": P.LAMP_CACHE_MATCH_PART, "CACHE_EDGE": P.LAMP_CACHE_EDGE,
            "CACHE_COS_MIN": P.LAMP_CACHE_COS_MIN, "FIELD_BIT": f"{P.FOG_FIELD_BIT}u",
            "SHADOW_THREADS": P.LAMP_SHADOW_THREADS, "AXIS_PROBES": P.LAMP_AXIS_PROBES,
            "AXIS_PROBE_TAN": P.LAMP_AXIS_PROBE_TAN, "FOG_REGION": hex(P.FOG_REGION), "FOG_POINTS": len(P.FOG_POINTS),
            "FOG_POINT_BYTES": P.FOG_POINT_BYTES, "FOG_FRESH_FRAMES": P.FOG_FRESH_FRAMES,
            "FOG_COCKPIT_M": P.FOG_COCKPIT_M, "TEX_REGION": hex(P.LAMP_TEX_REGION), "TEX_N": P.LAMP_TEX_N,
            "TEX_TEXEL_M": P.LAMP_TEX_TEXEL_M, "TEX_MAGIC": hex(P.LAMP_TEX_MAGIC) + "u",
            "TEX_PENDING": hex(P.LAMP_TEX_PENDING) + "u", "TEX_MAX": P.LAMP_TEX_MAX,
            "TEX_STREAK": P.LAMP_TEX_STREAK, "TEX_STREAK_BLEND": P.LAMP_TEX_STREAK_BLEND,
            "TEX_STILL_M": P.LAMP_TEX_STILL_M,
            "TEX_CUT_M": P.LAMP_TEX_CUT_M, "TEX_GAIN": P.LAMP_TEX_GAIN,
            "LAMPS_ON_BIT": f"{P.LAMPS_ON_BIT}u", "BUFFER_BIT": f"{P.DEBUG_BUFFER_TYPES}u",
            "TLAS_BIT": f"{P.LAMP_SHADOW_TLAS_BIT}u", "FRAME_BYTES": P.LAMP_FRAME_BYTES,
            "FRAME_RAY_M": P.LAMP_FRAME_RAY_M, "FRAME_DIRS": len(P.LAMP_FRAME_DIRS), "FRAME_DIAG": P.LAMP_FRAME_DIAG,
            "FRAME_MOUNT_M": P.LAMP_FRAME_MOUNT_M, "FRAME_WORLD": P.LAMP_FRAME_WORLD}
    for name, value in want.items():
        m = re.search(rf"^#define {name} (\S+)", hl, re.M)
        same = bool(m) and (m[1].lower() == str(value).lower() if isinstance(value, str) else abs(float(m[1]) - value) < 1e-9 * max(1, abs(value)))
        check(f"the tracer's {name}", same, f"{m[1] if m else None} vs {value}")
    check("the tracer's frames' region", "#define FRAME_REGION (LAMP_REGION + LAMP_HEADER + LAMP_MAX * LAMP_RECORD)" in hl
          and P.LAMP_FRAME_REGION == P.LAMP_REGION + P.LAMP_HEADER + P.LAMP_MAX * P.LAMP_RECORD)
    dirs = re.search(r"FRAME_DIR\[FRAME_DIRS\] = \{(.*?)\};", hl, re.S)
    dirs = [tuple(float(x.strip().replace("FRAME_DIAG", str(P.LAMP_FRAME_DIAG)).replace("-" + str(P.LAMP_FRAME_DIAG),
                                                                                         str(-P.LAMP_FRAME_DIAG)))
                  for x in v.split(",")) for v in re.findall(r"float3\(([^)]+)\)", dirs[1])] if dirs else []
    check("the tracer's frames' directions", dirs == [tuple(v) for v in P.LAMP_FRAME_DIRS]
          and all(abs(np.linalg.norm(v) - 1) < 1e-12 for v in P.LAMP_FRAME_DIRS), str(dirs))
    wts = re.search(r"SHADOW_W\[SHADOW_TAPS \+ 1\] = \{([^}]+)\}", hl)
    check("the tracer's penumbra weights", bool(wts) and tuple(float(x) for x in wts[1].split(",")) == P.LAMP_SHADOW_WEIGHTS
          and abs(P.LAMP_SHADOW_WEIGHTS[0] + 2 * sum(P.LAMP_SHADOW_WEIGHTS[1:]) - 1) < 1e-6)
    check("the tracer's map size and codes", "#define SHADOW_MAP_BYTES (SHADOW_N * SHADOW_N * 4)" in hl
          and P.LAMP_SHADOW_MAP_BYTES == P.LAMP_SHADOW_N ** 2 * 4 and P.LAMP_SHADOW_CODES == 4095
          and "clamp(floor(log2(max(d, SHADOW_START_M) * (1.0 / SHADOW_START_M)) * SHADOW_PER_OCT + 0.5), 0.0, 4095.0)" in hl)
    rot = re.findall(r"TEX_ROT\d = float3\(([^)]+)\)", hl)
    check("the tracer's texture axes", [tuple(float(x) for x in r.split(",")) for r in rot] == [tuple(r) for r in P.LAMP_TEX_ROT])
    check("the texture's octaves in the tracer", all(f"{w} * tex_octave(t, {c}, {s})" in hl for c, w, s in P.LAMP_TEX_OCTAVES))
    rotm = np.array(P.LAMP_TEX_ROT)
    check("the texture's axes are a rotation", np.abs(rotm @ rotm.T - np.eye(3)).max() < 2e-6)

    rng = np.random.default_rng(20261128)
    recs = made_up_candidates(rng, 40)
    parts, mats = scene_parts(np.random.default_rng(20261130))
    first, part = M.parts_scene(parts, mats)
    glow, tex = 1.25, 0.7
    fog = [(0.031, 25.0, 0x10000 | 99), (0.045, 25.0, 0x10000 | 98), (0.9, 1.0, 0x10000 | 99), (0.5, 30.0, 0x10000 | 80)]
    patches0 = [(P.LAMP_RAW_REGION, raw_bytes(recs, 0x10000 | 99, glow, tex)), (P.FOG_REGION, fog_bytes(fog))]
    moves = [np.array([3.1, -0.4, 6.2]), np.array([-1.7, 0.2, 8.4])]
    slow = np.array([0.2, 0.1, -0.3])  # (under LAMP_TEX_STREAK texels a frame: no streaks wanted)
    outs = [(P.LAMP_REGION, P.LAMP_BYTES), (P.LAMP_SHADOW_REGION, P.LAMP_SHADOW_BYTES), (P.LAMP_TEX_REGION, P.LAMP_TEX_BYTES),
            (P.LAMP_FRAME_REGION, P.LAMP_MAX * P.LAMP_FRAME_BYTES)]
    # the whole scene turned about the camera, the lamps with it (an aircraft in a turn: 30 deg of bank, on another
    # heading, the nose up), then on by half a map texel
    # (the plate with the world's axes out of reach for these: it doesn't turn with the rest)
    turns = [turn(30.0, 40.0, 5.0), turn(0.0, 1.9, 0.0) @ turn(30.0, 40.0, 5.0)]
    mats_away = plate_away(mats)
    turned_scenes = [turned(mats_away, recs, r) for r in turns]
    few = recs[[2, 5, 11, 9]]  # (11: its colour isn't a number)
    steps = [
        step_bytes(BITS | 100 << 16, (0, 0, 0), -moves[0], patches0, mats),                # 0: frame 100
        step_bytes(BITS | 101 << 16, (1.0, 2.0, 3.0), np.array([1.0, 2.0, 3.0]) - moves[1], [], mats),  # 1: frame 101, moved on
        step_bytes(BITS | 101 << 16, (0, 0, 0), -moves[1], [], mats),                      # 2: frame 101 again
        step_bytes(BITS | 102 << 16, (0, 0, 0), (0.0, 400.0, 0.0), [], mats),              # 3: a camera cut
        step_bytes(BITS | 103 << 16, (0, 0, 0), (0, 0, 0),                                 # 4: four candidates, paused
                   [(P.LAMP_RAW_REGION, raw_bytes(few, 0x10000 | 102, glow, 2.6))], mats),  # (a setting past its most)
        step_bytes(BITS | 104 << 16, (0, 0, 0), -slow, [], mats),                          # 5: on, slowly
        step_bytes(BITS | 120 << 16, (0, 0, 0), (0, 0, 0), [], mats),                      # 6: the copy stale
        step_bytes((BITS & ~P.LAMP_SHADOW_TLAS_BIT) | 121 << 16, (0, 0, 0), (0, 0, 0), [], mats),  # 7: no TLAS: nothing
        step_bytes(BITS | 130 << 16, (0, 0, 0), (0, 0, 0),                                 # 8: the 40 again, paused
                   [(P.LAMP_RAW_REGION, raw_bytes(recs, 0x10000 | 129, glow, tex))], mats),
        step_bytes(BITS | 131 << 16, (0, 0, 0), (0, 0, 0), [], mats_away),                 # 9: the world's-axes plate away
        step_bytes(BITS | 132 << 16, (0, 0, 0), (0, 0, 0),                                 # 10: the scene turned
                   [(P.LAMP_RAW_REGION, raw_bytes(turned_scenes[0][1], 0x10000 | 131, glow, tex))], turned_scenes[0][0]),
        step_bytes(BITS | 133 << 16, (0, 0, 0), (0, 0, 0),                                 # 11: ... and half a texel on
                   [(P.LAMP_RAW_REGION, raw_bytes(turned_scenes[1][1], 0x10000 | 132, glow, tex))], turned_scenes[1][0]),
    ]
    got = run(steps, parts, outs, cso)
    if got is None:
        print("the tracer on the GPU: skipped (no GPU with inline ray tracing)")
        return 0
    prep = M.prepare(recs, first, part=part)
    marks = [l["frame"]["mark"] >> 24 for l in prep["lamps"] if l]
    ids = {l["frame"]["mark"] & 0xFFFFFF for l in prep["lamps"] if l and l["frame"]["mark"] >> 24 & 3}
    mounts_ids = {l["frame"]["mark"] & 0xFFFFFF for l in prep["lamps"] if l and l["frame"]["mark"] >> 24 == 1}
    check("the made-up scene's frames: lamps' mounts, the nearest part about spots without one and about point lights, "
          "a part with the world's axes passed over, a lamp with no part in reach; all three parts with their own "
          "matrices", marks.count(1) >= 5 and marks.count(2) >= 8 and marks.count(6) == 1 and marks.count(0) == 1
          and mounts_ids >= {11, 22, 33}
          and any(l and l["frame"]["mark"] >> 24 == 2 and l["rows"][1, 3] > 1e-3 for l in prep["lamps"])
          and any(l and l["frame"]["mark"] >> 24 == 2 and l["rows"][1, 3] <= 1e-3 for l in prep["lamps"])
          and ids >= {11, 22, 33} and not ids & {44, 55}
          and len({M.lamp_frame(recs[i, 0:3], recs[i, 4:7], True, part)["mark"] for i in (3, 19, 23)}) == 3
          and same_place_maps(prep, (3, 7), True) and same_place_maps(prep, (5, 9), True)
          and same_place_maps(prep, (3, 19, 23), False)
          and any(l and l["index"] == 26 and l["rows"][1, 3] <= 1e-3 and l["frame"]["mark"] == (2 << 24 | 11)
                  for l in prep["lamps"])
          and M.lamp_frame(recs[26, 0:3], recs[26, 4:7], True, part)["mark"] == (1 << 24 | 11)
          and all(np.abs(l["frame"]["m"] - np.eye(3)).max() > 0.05 for l in prep["lamps"] if l and l["frame"]["mark"] >> 24 & 3)
          and any(l["frame"]["mark"] == (1 << 24 | 22) and abs(l["frame"]["t"] - 0.1) < 1e-3 for l in prep["lamps"] if l),
          f"{[marks.count(k) for k in (1, 2, 6, 0)]} {sorted(ids)} {sorted(mounts_ids)}")
    check("the made-up scene: more candidates than lamps, a shared map, every kind",
          prep["count"] == P.LAMP_MAX and all(prep["lamps"]) and any(l and l["map"] != s for s, l in enumerate(prep["lamps"]))
          and len({(l["rows"][1, 3] > 1e-3, l["rows"][3, 3] > 0.5) for l in prep["lamps"] if l}) == 3
          and any(l and 0 < l["rows"][4, 3] < 1 for l in prep["lamps"])
          and any(l and l["rows"][2, 0] < 0.99 * recs[l["index"], 8] for l in prep["lamps"])
          and 3 <= sum(1 for l in prep["lamps"] if l["rows"][4, 1] == 0) <= 28)  # (glows that don't count)
    sigma = M.near_sigma(fog, 100)
    # (the streaks: eased toward the way's direction, the offset by the move less its part along them)
    st0 = M.tex_streak(np.zeros(3), moves[0])
    off = M.tex_offset(np.zeros(3), moves[0], st0)
    check("the made-up moves: faster than the texture passes, streaks along the way",
          np.linalg.norm(moves[0]) > 4 * P.LAMP_TEX_TEXEL_M * P.LAMP_TEX_STREAK and 0.05 < np.linalg.norm(st0) < 0.2
          and np.linalg.norm(slow) < P.LAMP_TEX_TEXEL_M * P.LAMP_TEX_STREAK)
    head = {"stamp": P.LAMP_STAMP_BIT | 100, "glow": glow, "strength": tex, "offset": off, "sigma": sigma, "streak": st0,
            "mark": P.LAMP_TEX_PENDING | 100}  # (the volume written in this dispatch: marked a frame later)
    compare_lamps("frame 100", got[0][0], prep, head)
    compare_maps("frame 100", got[0][1], prep)
    compare_frames("frame 100", got[0][3], prep)
    # the texture's volume
    vol = M.tex_volume()
    words = M.tex_words(vol)
    gt = np.frombuffer(got[0][2], np.uint32).reshape(-1, 2)
    gb = np.frombuffer(got[0][2], np.uint8).astype(np.int64)
    wb = words.view(np.uint8).astype(np.int64).ravel()
    check("the texture's volume", np.abs(gb - wb).max() <= 1 and (gb != wb).mean() < 0.01,
          f"max difference {np.abs(gb - wb).max()}, {100 * (gb != wb).mean():.3f} % of the bytes differ")
    check("the texture: its mean and spread", abs(vol.mean() - 127.5) < 2 and 50 < vol.std() < 75, f"{vol.mean()} {vol.std()}")
    steps_ = [np.abs(np.diff(np.concatenate([vol, np.take(vol, [0], ax)], ax).astype(int), axis=ax)).max() for ax in range(3)]
    check("the texture is periodic and smooth (a texel to the next, across the volume's edges too)", max(steps_) < 140,
          f"{steps_}")
    # frame 101: moved on
    st1 = M.tex_streak(st0, moves[1])
    off1 = M.tex_offset(off, moves[1], st1)
    head1 = {"stamp": P.LAMP_STAMP_BIT | 101, "glow": glow, "strength": tex, "offset": off1, "streak": st1,
             "sigma": M.near_sigma(fog, 101)}
    compare_lamps("frame 101", got[1][0], prep, head1)
    check("frame 101: the texture's volume as it was", got[1][2] == got[0][2])
    # the same frame again: nothing moves
    compare_lamps("frame 101 again", got[2][0], prep, head1)
    # a cut: the offset and the streaks stay
    head3 = {"stamp": P.LAMP_STAMP_BIT | 102, "glow": glow, "strength": tex, "offset": off1, "streak": st1,
             "sigma": M.near_sigma(fog, 102)}
    compare_lamps("a camera cut", got[3][0], prep, head3)
    # four candidates, paused; the fog record stale by then (frames 98, 99 at 103: one point still within 4)
    prep4 = M.prepare(few, first, part=part)
    head4 = {"stamp": P.LAMP_STAMP_BIT | 103, "glow": glow, "strength": P.LAMP_TEX_MAX, "offset": off1, "streak": st1,
             "sigma": M.near_sigma(fog, 103)}  # (paused: the streaks stay; the strength at its most)
    compare_lamps("four candidates", got[4][0], prep4, head4)
    compare_maps("four candidates", got[4][1], prep4)
    compare_frames("four candidates", got[4][3], prep4)
    check("four candidates: all of them, their whole share, the one that isn't numbers empty", prep4["count"] == 4
          and prep4["lamps"][3] is None and all(np.allclose(l["rows"][2, :3], np.maximum(few[l["index"], 8:11], 0))
                                                for l in prep4["lamps"][:3]))
    # on, slowly: the streaks ease out, the offset moves by nearly the whole move
    st5 = M.tex_streak(st1, slow)
    head5 = {"stamp": P.LAMP_STAMP_BIT | 104, "glow": glow, "strength": P.LAMP_TEX_MAX, "streak": st5,
             "offset": M.tex_offset(off1, slow, st5), "sigma": M.near_sigma(fog, 104)}
    check("slowly: the streaks ease out", np.allclose(st5, st1 * (1 - P.LAMP_TEX_STREAK_BLEND)))
    compare_lamps("slowly", got[5][0], prep4, head5)
    # the copy stale: no lamps, no texture
    g6 = np.frombuffer(got[6][0], np.uint32)
    check("a stale copy: no lamps", int(g6[0]) == (P.LAMP_STAMP_BIT | 120) and int(g6[1]) == 0 and
          float(np.frombuffer(got[6][0], F)[3]) == 0.0)
    # the switch off: nothing written
    check("without the TLAS: nothing written", got[7][0] == got[6][0] and got[7][1] == got[6][1] and got[7][3] == got[6][3])
    # the 40 again, as in frame 100: the same maps and frames
    off5 = M.tex_offset(off1, slow, st5)
    head8 = {"stamp": P.LAMP_STAMP_BIT | 130, "glow": glow, "strength": tex, "offset": off5, "streak": st5,
             "sigma": M.near_sigma(fog, 130)}
    compare_lamps("frame 130", got[8][0], prep, head8)
    # (what the merge reads: the lamps' table of maps, each map a lamp uses, each lamp's frame; a lamp that uses
    # another's map never writes its own map's place, which keeps what an earlier step's lamps left there)
    per = P.LAMP_FRAME_BYTES
    check("frame 130: the maps and the frames of frame 100", got[8][1][16:16 + 4 * P.LAMP_MAX] == got[0][1][16:16 + 4 * P.LAMP_MAX]
          and all(np.array_equal(map_words_of(got[8][1], l["map"]), map_words_of(got[0][1], l["map"]))
                  and got[8][3][per * s:per * (s + 1)] == got[0][3][per * s:per * (s + 1)]
                  for s, l in enumerate(prep["lamps"]) if l))
    # the plate with the world's axes away: the lamp under it finds its mount, the wing
    first_a, part_a = M.parts_scene(parts, mats_away)
    prep_a = M.prepare(recs, first_a, part=part_a)
    head9 = {**head8, "stamp": P.LAMP_STAMP_BIT | 131, "sigma": M.near_sigma(fog, 131)}
    compare_lamps("the plate away", got[9][0], prep_a, head9)
    compare_maps("the plate away", got[9][1], prep_a)
    compare_frames("the plate away", got[9][3], prep_a)
    changed = [s for s, (x, y) in enumerate(zip(prep["lamps"], prep_a["lamps"])) if x and x["frame"]["mark"] != y["frame"]["mark"]]
    check("the plate away: only the lamp under it finds another part, its mount", len(changed) == 1
          and prep["lamps"][changed[0]]["index"] == 17 and prep["lamps"][changed[0]]["frame"]["mark"] >> 24 == 6
          and prep_a["lamps"][changed[0]]["frame"]["mark"] == (1 << 24 | 22), str(changed))
    # the scene turned about the camera, the lamps with it: against the model, and every lamp's map as it was before
    # the turn (its frame turned with its part), where in the world's axes it would not have been
    f9 = frames_of(got[9][3])
    last = None
    for k, (r, (mats_r, recs_r)) in enumerate(zip(turns, turned_scenes)):
        tag = ("turned", "turned half a texel on")[k]
        first_r, part_r = M.parts_scene(parts, mats_r)
        prep_r = M.prepare(recs_r, first_r, part=part_r)
        head_r = {**head8, "stamp": P.LAMP_STAMP_BIT | (132 + k), "sigma": M.near_sigma(fog, 132 + k)}
        compare_lamps(tag, got[10 + k][0], prep_r, head_r)
        compare_maps(tag, got[10 + k][1], prep_r)
        compare_frames(tag, got[10 + k][3], prep_r)
        check(f"{tag}: the same lamps in the same order", all(
            (x is None) == (y is None) and (x is None or (x["index"], x["map"]) == (y["index"], y["map"]))
            for x, y in zip(prep_a["lamps"], prep_r["lamps"])))
        fr = frames_of(got[10 + k][3])
        before = (first_a, prep_a) if k == 0 else last  # (the scene before this turn: the second is 1.9 deg on)
        last = (first_r, prep_r)
        gw9, gwr = np.frombuffer(got[9][0], F), np.frombuffer(got[10 + k][0], F)
        same, moved, worst, probes_off, world, mounts, free = 0, 0, 0.0, 0, [], 0, 0
        for slot, lamp in enumerate(prep_a["lamps"]):
            if lamp is None:
                continue
            cone = lamp["rows"][1, 3] > 1e-3
            kind = f9[slot][3] >> 24 & 3
            if f9[slot][3] != fr[slot][3]:
                # (another part: only where the nearest was looked for, in the world's directions; a mount stays)
                moved += 1
                check(f"{tag}: slot {slot}: a lamp keeps its mount", kind != 1 and fr[slot][3] >> 24 & 3 != 1)
                continue
            if kind == 0:  # (no part in reach, before and after: the world's axes (a cone's beam), its map not the same)
                free += 1
                beam = M.beam_of(prep_r["lamps"][slot]["rows"][1, :3])
                e_ = np.array([1.0, 0, 0]) if abs(beam[0]) < 0.9 else np.array([0, 1.0, 0])
                u_ = e_ - beam * (beam @ e_)
                check(f"{tag}: slot {slot}: without a part the world's axes (a cone's: on its beam, about it by them)",
                      np.array_equal(fr[slot][0], [1.0, 0, 0]) and np.array_equal(fr[slot][1], [0, 1.0, 0])
                      if not cone else np.abs(fr[slot][0] - u_ / np.linalg.norm(u_)).max() < 3e-5)
                continue
            same += 1
            mounts += int(kind == 1)
            check(f"{tag}: slot {slot}'s frame turned with its part",
                  np.abs(r @ f9[slot][0] - fr[slot][0]).max() < 3e-5 and np.abs(r @ f9[slot][1] - fr[slot][1]).max() < 3e-5)
            a_ = (P.LAMP_HEADER + P.LAMP_RECORD * slot) // 4
            if (abs(float(gw9[a_ + 19]) - float(gwr[a_ + 19])) > 1e-6 or
                    abs(float(gw9[a_ + 16]) - float(gwr[a_ + 16])) > 2e-3 * max(float(gw9[a_ + 16]), 1.0)):
                probes_off += 1  # (the probes, a spot's on its axis, a point light's all about: the same rays)
            if lamp["words"] is None:
                continue
            off = map_change(map_words_of(got[9][1], slot), map_words_of(got[10 + k][1], slot))
            worst = max(worst, off)
            check(f"{tag}: slot {slot}'s map as it was before the turn", off <= 0.005, f"{100 * off:.2f} % of it changed")
            if len(world) < 8:  # (the same lamp's map, the sphere in the world's axes, before and after this turn)
                q0, q1 = before[1]["lamps"][slot]["rows"][0, :3], prep_r["lamps"][slot]["rows"][0, :3]
                world.append(map_change(M.shadow_map(q0, before[0]), M.shadow_map(q1, first_r)))
        check(f"{tag}: lamps tested ({same} with the same part, {mounts} of them on their mounts; {moved} with another "
              f"part nearest; {free} without a part)", same >= 20 and mounts >= 6 and moved <= 8 and free == 1)
        check(f"{tag}: the probes as they were ({probes_off} lamps off by a ray at an edge)", probes_off <= 1)
        check(f"{tag}: in the world's axes the maps would have changed", float(np.mean(world)) > (0.05, 0.01)[k],
              f"{world}")
        print(f"{tag}: the maps' texels changed since the frame before the turns: at most {100 * worst:.3f} % of a "
              f"map (rays at an edge); in the world's axes this turn{('', ' of 1.9 deg')[k]} alone would have changed "
              f"{100 * float(np.mean(world)):.1f} % on average, up to {100 * max(world):.1f} %")
    for step in (1, 2, 3):
        keep_scenario(dxc[-1], src, step)
    print("the tracer on the GPU: " + ("all pass" if not FAILURES else f"{len(FAILURES)} FAILED"))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
