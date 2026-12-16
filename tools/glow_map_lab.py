"""The airport glow map's lab (developers): one capture's light points -> the glow's field, exact and from a map.

    python tools/glow_map_lab.py <capture id> --project out.png     the lights drawn over the capture's screenshot
    python tools/glow_map_lab.py <capture id> --view out.png        the screenshot with the fog's glow added
See notes/ground-lighting.md.
"""
import argparse
import pathlib
import re
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import light_points_view as V  # noqa: E402

CAPTURES = pathlib.Path(__file__).parent.parent / "build" / "logs" / "captures"
KIND_OMNI = 0x1  # (the record's flags >> 28; 0x2 one way, 0xb one way with a cut-off plane)


def global_rows(capture):
    rows = {}
    for line in (CAPTURES / f"{capture}_global.txt").read_text().splitlines():
        m = re.match(r"Global\[\s*(\d+)\]\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)", line)
        if m:
            rows[int(m[1])] = [float(v) for v in m.groups()[1:]]
    return rows


def airport_lights(capture, reach=3000.0):
    """The airport list's lights within reach of the camera: place (camera-relative, y up, metres), colour (linear,
    0-1), intensity (the sim's), share of the time they are on, direction (see light_directions)."""
    key, rows = next((k, r) for k, (r, _) in V.groups(V.load(capture)).items() if k & 0xFF == 48 and not k >> 16 & 1)
    place = rows[:, V.PLACE0:].view(np.float32).astype(float)
    raw = rows[:, V.RAW0:V.RAW0 + 12]
    keep = np.hypot(place[:, 0], place[:, 2]) < reach
    turn = None
    if key & V.P.LIGHT_POINT_TURN_BIT:
        turn = rows[keep, V.TURN0:V.TURN0 + 9].view(np.float32).astype(float).reshape(-1, 3, 3)
    place, raw = place[keep], raw[keep]
    w = raw[:, 3]
    colour = (np.stack([w & 255, w >> 8 & 255, w >> 16 & 255], 1) / 255.0) ** 2.2
    flashing = raw[:, 5:8].view(np.float32).any(1)
    share = np.where(flashing, 0.5, 1.0)
    way = light_directions(place, raw, turn)
    share = share * np.where((w >> 28 != KIND_OMNI) & ~way.any(1), 0.25, 1.0)  # (no direction found: a one-way light's mean)
    return place, colour, raw[:, 4].view(np.float32).astype(float), share, way


def light_directions(place, raw, turn=None):
    """Each light's direction in the place's axes (0 0 0: it shines all around): the record's direction (three half
    floats at +32, in its object's frame: unit length for kind 2, 180 long and level for kind 0xb, both meant
    0.2 up) turned by the object's turn (captures from 16 Dec on hold it; before, see directions_by_neighbours)."""
    d = raw[:, 8:10].copy().view(np.float16).astype(float)[:, :3]
    level = np.hypot(d[:, 0], d[:, 2])
    one_way = (raw[:, 3] >> 28 != KIND_OMNI) & (level > 0.5)
    d = np.column_stack([d[:, 0] / np.maximum(level, 1e-6), np.full(len(d), 0.2), d[:, 2] / np.maximum(level, 1e-6)])
    if turn is None:
        return directions_by_neighbours(place, raw, d, one_way)
    out = np.einsum("nij,nj->ni", turn, d)
    return np.where(one_way[:, None], out / np.linalg.norm(out, axis=1, keepdims=True), 0.0)


def directions_by_neighbours(place, raw, d, one_way):
    """Without the object's turn: found from the light's neighbours (place differences are the turned position
    differences; objects are level: a turn about y). Finds most, not all."""
    from scipy.spatial import cKDTree
    pos = raw[:, 0:3].view(np.float32).astype(float)
    out = np.zeros((len(place), 3))
    _, near = cKDTree(place).query(place, k=12)
    for i in np.nonzero(one_way)[0]:
        dp, dq = pos[near[i, 1:]] - pos[i], place[near[i, 1:]] - place[i]
        lp, lq = np.hypot(dp[:, 0], dp[:, 2]), np.hypot(dq[:, 0], dq[:, 2])
        same = (np.abs(lp - lq) < 0.05) & (lq > 2)
        if not same.any():
            continue
        t = np.arctan2(dq[same, 2], dq[same, 0]) - np.arctan2(dp[same, 2], dp[same, 0])
        t = np.arctan2(np.median(np.sin(t)), np.median(np.cos(t)))
        c, s = np.cos(t), np.sin(t)
        v = np.array([c * d[i, 0] - s * d[i, 2], d[i, 1], s * d[i, 0] + c * d[i, 2]])
        out[i] = v / np.linalg.norm(v)
    return out


# ---- The field and the map
GLOW_SOFT_M = 6.0        # the kernel's softening: nearer than this a lamp's own halo carries its light
GLOW_LENGTH_M = 300.0    # light lost on its way through fog (to the ground, out of the layer's top)
GLOW_REACH_M = 900.0     # no light of a lamp beyond
GLOW_HEIGHT0, GLOW_HEIGHT_BASE = 2.0, 2.3
GLOW_HEIGHTS = tuple(GLOW_HEIGHT0 * (GLOW_HEIGHT_BASE ** k - 1) for k in range(7))   # the map's slices above the lights' plane


GLOW_LAMP_SOFT_M = 25.0  # the lamps' softening (addon/src/glow_map.h kLampSoftM)


def kernel(r2, soft=GLOW_SOFT_M):
    r = np.sqrt(r2)
    edge = np.clip((GLOW_REACH_M - r) / (0.25 * GLOW_REACH_M), 0.0, 1.0)
    return np.exp(-r / GLOW_LENGTH_M) / (r2 + soft ** 2) * edge


def plane_of(place):
    """The lights' plane: y = a + b x + c z (least squares)."""
    m = np.column_stack([np.ones(len(place)), place[:, 0], place[:, 2]])
    return np.linalg.lstsq(m, place[:, 1], rcond=None)[0]


GLOW_BACK = 0.1          # a one-way light's share behind it (the fog's light scattered back)
GLOW_LAMP_SCALE = 0.03   # a lamp's intensity in the airport list's measure (addon/src/glow_map.h kLampScale)
LAMP_CONE_MIN = 0.05     # a cone narrower than this cosine: a one-way light


def lamp_lights(capture, reach=3000.0, lamps=1.0):
    """The lamps (vh_macro_lights' records of P.LIGHT_LAMP_STRIDE bytes) within reach, each once: place, colour
    (linear, 0-1), intensity (in the airport list's measure), share of the time on, direction (0: all around). Of the
    frame with the most airport and lamp records, as the builder (glow_map.h lights_from_records)."""
    records = V.load(capture)
    kind = records[:, 4]
    turn_bit = (kind & V.P.LIGHT_POINT_TURN_BIT) != 0
    lamp = (kind & 0xFF == V.P.LIGHT_LAMP_STRIDE) & (kind >> 16 & 1 == 1) & turn_bit
    both = lamp | ((kind & 0xFF == 48) & (kind >> 16 & 1 == 0) & turn_bit)
    if not lamp.any():
        return np.zeros((0, 3)), np.zeros((0, 3)), np.zeros(0), np.zeros(0), np.zeros((0, 3))
    frames, counts = np.unique(records[both, 3], return_counts=True)
    rows = records[lamp & (records[:, 3] == frames[np.argmax(counts)])]
    place = rows[:, V.PLACE0:].view(np.float32)
    rows = rows[np.isfinite(place).all(1) & (np.hypot(place[:, 0], place[:, 2]) < reach)]
    place = rows[:, V.PLACE0:].view(np.float32)
    key = np.column_stack([rows[:, V.RAW0:V.RAW0 + 11], np.floor(place * np.float32(8) + np.float32(0.5)).astype(np.int64)])
    rows = rows[np.unique(key, axis=0, return_index=True)[1]]
    raw = rows[:, V.RAW0:V.RAW0 + 11]

    def half(w):
        return (w & 0xFFFF).astype(np.uint16).view(np.float16).astype(float)
    inten, cone = half(raw[:, 8]) * 64.0, half(raw[:, 8] >> 16)
    keep = np.isfinite(inten) & (inten > 0)
    rows, raw, inten, cone = rows[keep], raw[keep], inten[keep], cone[keep]
    place = rows[:, V.PLACE0:].view(np.float32).astype(float)
    turn = rows[:, V.TURN0:V.TURN0 + 9].view(np.float32).astype(float).reshape(-1, 3, 3)
    colour = np.stack([raw[:, 7] & 255, raw[:, 7] >> 8 & 255, raw[:, 7] >> 16 & 255], 1) / 255.0
    flashing, turning, one_way = half(raw[:, 9]) > 0, half(raw[:, 4] >> 16) > 0, cone > LAMP_CONE_MIN
    share = lamps * np.where(flashing, 0.5, 1.0) * np.where(turning & one_way, 0.25, 1.0)
    d = np.einsum("lij,lj->li", turn, np.stack([half(raw[:, 3]), half(raw[:, 3] >> 16), half(raw[:, 4])], 1))
    length = np.linalg.norm(d, axis=1, keepdims=True)
    way = np.where((one_way & ~turning)[:, None] & (length > 0), d / np.maximum(length, 1e-30), 0.0)
    return place, colour, inten * GLOW_LAMP_SCALE, share, way


def fluence(points, place, power, way=None, soft=None):
    """The lights' unshadowed light at points (n, 3): sum of power (n lights, 3 colours) times the kernel, a one-way
    light's (way: its direction) times GLOW_BACK + (1 - GLOW_BACK) max(0, cos of the angle off its direction)."""
    out = np.zeros((len(points), 3), np.float32)
    lp, pw = place.astype(np.float32), power.astype(np.float32)
    wy = None if way is None else way.astype(np.float32)
    for i in range(0, len(points), 2048):
        d = points[i:i + 2048, None, :].astype(np.float32) - lp[None]
        r2 = (d * d).sum(-1)
        k = kernel(r2) if soft is None else kernel(r2, np.asarray(soft, np.float32)[None])
        if wy is not None:
            cos = np.einsum("plc,lc->pl", d, wy) / np.sqrt(r2 + 1e-6)
            k = k * np.where(wy.any(1)[None], GLOW_BACK + (1 - GLOW_BACK) * np.maximum(cos, 0), 1.0)
        out[i:i + 2048] = k @ pw
    return out


class Map:
    """The glow map: cells of cell metres around a centre (camera-relative x, z), slices at GLOW_HEIGHTS above the
    lights' plane; the reader interpolates between 8 values."""

    def __init__(self, place, power, centre, cell, n, way=None):
        self.cell, self.n, self.plane = cell, n, plane_of(place)
        self.origin = np.asarray(centre, float) - 0.5 * n * cell
        gx = self.origin[0] + (np.arange(n) + 0.5) * cell
        gz = self.origin[1] + (np.arange(n) + 0.5) * cell
        x, z = np.meshgrid(gx, gz, indexing="ij")
        ground = self.plane[0] + self.plane[1] * x + self.plane[2] * z
        self.data = np.stack([fluence(np.column_stack([x.ravel(), (ground + h).ravel(), z.ravel()]), place, power, way)
                              .reshape(n, n, 3) for h in GLOW_HEIGHTS])

    def sample(self, points):
        h = points[:, 1] - (self.plane[0] + self.plane[1] * points[:, 0] + self.plane[2] * points[:, 2])
        hs = np.array(GLOW_HEIGHTS)
        uu = np.clip(np.log1p(np.maximum(h, 0) / GLOW_HEIGHT0) / np.log(GLOW_HEIGHT_BASE), 0, len(hs) - 1)  # (as the shader)
        k = np.minimum(uu.astype(int), len(hs) - 2)
        fk = uu - k
        over = np.where(h > hs[-1], (hs[-1] / np.maximum(h, 1)) ** 2, 1.0)
        u = (points[:, 0] - self.origin[0]) / self.cell - 0.5
        v = (points[:, 2] - self.origin[1]) / self.cell - 0.5
        inside = (u >= 0) & (u <= self.n - 1) & (v >= 0) & (v <= self.n - 1)
        u, v = np.clip(u, 0, self.n - 1.001), np.clip(v, 0, self.n - 1.001)
        i, j = u.astype(int), v.astype(int)
        fu, fv = (u - i)[:, None], (v - j)[:, None]
        out = 0
        for dk, wk in ((0, 1 - fk), (1, fk)):
            s, q = self.data, k + dk
            out = out + wk[:, None] * ((s[q, i, j] * (1 - fu) + s[q, i + 1, j] * fu) * (1 - fv)
                                       + (s[q, i, j + 1] * (1 - fu) + s[q, i + 1, j + 1] * fu) * fv)
        return out * (inside * over)[:, None]


def glow(dirs, eye, sigma, field, plane, samples=4, far=3000.0):
    """The glow a camera at eye sees along dirs (n, 3): the fog's scattering of the field, sigma (1 - e^-tau) / tau
    weighted: samples points a ray, each standing for an equal share of what the fog scatters toward the eye."""
    height = eye[1] - (plane[0] + plane[1] * eye[0] + plane[2] * eye[2])
    slope = dirs[:, 1] - plane[1] * dirs[:, 0] - plane[2] * dirs[:, 2]
    end = np.where(slope < -1e-4, np.minimum(far, -height / np.minimum(slope, -1e-4)), far)
    seen = 1 - np.exp(-sigma * end)
    out = np.zeros((len(dirs), 3))
    for j in range(samples):
        s = -np.log(1 - (j + 0.5) / samples * seen) / sigma
        out += field(eye[None] + dirs * s[:, None])
    return out / samples * seen[:, None] / (4 * np.pi)



PACK_BIAS = 15


def unpack_rgb(words):
    """The packed map's values (addon/src/glow_map.h, pack_rgb)."""
    w = np.asarray(words, np.uint32)
    scale = np.ldexp(1.0, (w >> 27).astype(int) - PACK_BIAS)
    return np.stack([(w >> s & 511) * scale for s in (0, 9, 18)], -1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("capture", type=int)
    ap.add_argument("--project")
    a = ap.parse_args()
    from PIL import Image, ImageDraw
    shot = Image.open(CAPTURES / f"{a.capture}_screen.jpg").convert("RGB")
    cam = Camera(a.capture)
    place, colour, inten, share, way = airport_lights(a.capture)
    if a.project:
        for sign in (1, -1):
            x, y, z = cam.project(place, shot.size)
            ok = (z * sign > 1) & (x > 0) & (x < shot.size[0]) & (y > 0) & (y < shot.size[1])
            print("view z", "+" if sign > 0 else "-", "in the picture:", ok.sum())
            im = shot.copy(); d = ImageDraw.Draw(im)
            for px, py in zip(x[ok], y[ok]):
                d.ellipse([px - 5, py - 5, px + 5, py + 5], outline=(255, 0, 255))
            im.crop((500, 400, 2560, 900)).resize((1030, 250)).save(a.project.replace(".png", f"_{'p' if sign > 0 else 'm'}.png"))


if __name__ == "__main__":
    main()
