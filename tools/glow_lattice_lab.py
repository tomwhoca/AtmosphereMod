"""The airport glow's lattice in numpy (float64): what shaders/src/glow_lattice.hlsl writes and what the merge reads
of it (tools/patch_dxil.py GLOW_LAT_*). tools/test_glow_lattice.py holds the three together.
"""
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import patch_dxil as P  # noqa: E402

F = np.float32
NX, NY = P.FOG_PROFILE_N
K = P.GLOW_LAT_K
END = P.LAMP_S_END
Q1 = P.GLOW_LAT_K1 / math.log(1.0 + END / P.GLOW_LAT_S0)
KNOTS = np.array((0.0,) + P.FOG_PROFILE_D)


def slices_of(h):
    x = np.maximum(h, -P.GLOW_LAT_BELOW_M)
    return np.sign(x) * np.log1p(np.abs(x) / P.GLOW_HEIGHT0) / math.log(P.GLOW_HEIGHT_BASE)


def depth_q(s, eye_h, rise):
    """The depths' coordinate at distance s along views that climb rise a metre from eye_h above the plane."""
    return Q1 * np.log1p(s / P.GLOW_LAT_S0) + P.GLOW_LAT_BETA * np.abs(slices_of(eye_h + s * rise) - slices_of(eye_h))


def rays(rows, r170x, r171y, uv):
    """The merge's ray at screen places uv [n, 2] (rows: Global [134]-[136], xyz each)."""
    ax, ay = (uv[:, 0] * 2 - 1) / r170x, (uv[:, 1] * -2 + 1) / r171y
    du = rows[0][None] * ax[:, None] + rows[1][None] * ay[:, None] + rows[2][None]
    return du / np.linalg.norm(du, axis=1, keepdims=True)


def profile_taus(profile, frame):
    """Per node the optical depths at FOG_PROFILE_D: the profile's cells [NY, NX, 8 words] at their centres as
    emit_profile_taus reads them (smooth) for a view to the last depth."""
    w = profile.reshape(NY, NX, 8)
    r0 = w[..., :4].view(F).astype(float)
    stamp = w[..., 4]
    tsurf, sig_s, tau_s = (w[..., 5 + c].view(F).astype(float) for c in range(3))
    sig_s, tau_s = np.maximum(sig_s, 0), np.maximum(tau_s, 0)
    ok = ((stamp & 65536) != 0) & (((frame - (stamp & 65535)) & 65535) <= P.LAMP_FRESH_FRAMES)
    vals = np.zeros((NY, NX, 4))
    run = np.zeros((NY, NX))
    for k, dd in enumerate(P.FOG_PROFILE_D):
        run = np.maximum(np.maximum(r0[..., k], 0), run)
        carried = np.maximum(sig_s * (dd - tsurf) + tau_s, run)
        vals[..., k] = np.where(ok, np.where(dd <= tsurf, run, carried), 0)
    a, b = P.FOG_PROFILE_SEES
    sees = np.clip(tsurf / ((b - a) * P.FOG_PROFILE_D[-1]) - a / (b - a), 0, 1)
    wt = np.where(ok, sees * (1 - P.FOG_PROFILE_SHORT) + P.FOG_PROFILE_SHORT, 1.0)
    num, den = np.zeros((NY, NX, 4)), np.zeros((NY, NX))
    iy, ix = np.mgrid[0:NY, 0:NX]
    for oy in (-1, 0, 1):
        for ox in (-1, 0, 1):
            cy, cx = np.clip(iy + oy, 0, NY - 1), np.clip(ix + ox, 0, NX - 1)
            ww = (2 / 3 if ox == 0 else 1 / 6) * (2 / 3 if oy == 0 else 1 / 6) * wt[cy, cx]
            num += vals[cy, cx] * ww[..., None]
            den += ww
    return np.maximum.accumulate(num / np.maximum(den, 1e-6)[..., None], axis=-1)


def code16(x, low, span):
    """A value's 16 bit code: its logarithm over [2^low, 2^(low + span)] (glow_lattice.hlsl code16)."""
    return np.floor(np.clip((np.log2(np.maximum(x, 1e-30)) - low) / span, 0, 1) * 65535 + 0.5).astype(np.uint32)


def decode16(code, low, span):
    return 2.0 ** (code.astype(float) * (span / 65535) + low)


def resolve(profile, frame):
    """The profile's cells [NY, NX, 8 words] resolved for the merge (FOG_RES_*; glow_lattice.hlsl): [NY, NX, 4
    words], the depths at the first three FOG_PROFILE_D, then the fourth's and the surface's distance's codes."""
    w = profile.reshape(NY, NX, 8)
    r0 = w[..., :4].view(F).astype(float)
    stamp = w[..., 4]
    tsurf, sig_s, tau_s = (w[..., 5 + c].view(F).astype(float) for c in range(3))
    sig_s, tau_s = np.maximum(sig_s, 0), np.maximum(tau_s, 0)
    ok = ((stamp & 65536) != 0) & (((frame - (stamp & 65535)) & 65535) <= P.LAMP_FRESH_FRAMES)
    vals = np.zeros((NY, NX, 4))
    run = np.zeros((NY, NX))
    for k, dd in enumerate(P.FOG_PROFILE_D):
        run = np.maximum(np.maximum(r0[..., k], 0), run)
        vals[..., k] = np.where(ok, np.where(dd <= tsurf, run, np.maximum(sig_s * (dd - tsurf) + tau_s, run)), 0)
    out = np.zeros((NY, NX, 4), np.uint32)
    out[..., :3] = vals[..., :3].astype(F).view(np.uint32)
    out[..., 3] = code16(vals[..., 3], *P.FOG_RES_TAU) | (code16(np.where(ok, tsurf, 1e30), *P.FOG_RES_SURF) << 16)
    return out


def resolved_taus(res, u, v, s1):
    """The merge's fog at the pixels (u, v) with depths s1 from the resolved cells (emit_profile_resolved): a cubic
    B-spline over 4 x 4 cells, each weighted by how far it sees against the pixel's depth; monotone."""
    lo, hi = P.FOG_PROFILE_SEES
    vals = np.concatenate([res[..., :3].view(F).astype(float), decode16(res[..., 3:] & 65535, *P.FOG_RES_TAU)], -1)
    tsurf = decode16(res[..., 3] >> 16, *P.FOG_RES_SURF)
    out = []
    for uu, vv, ss in zip(u, v, s1):
        m = max(min(ss, P.FOG_PROFILE_D[-1]), 0.1)
        gx, gy = min(max(uu * NX - 0.5, 0.0), NX - 1.0), min(max(vv * NY - 0.5, 0.0), NY - 1.0)
        x0, y0 = int(np.floor(gx)), int(np.floor(gy))
        x1, y1 = min(x0 + 1, NX - 1), min(y0 + 1, NY - 1)

        def bs(f):
            return [(1 - f) ** 3 / 6, (3 * f ** 3 - 6 * f ** 2 + 4) / 6, (-3 * f ** 3 + 3 * f ** 2 + 3 * f + 1) / 6, f ** 3 / 6]
        xs, ys = [max(x0 - 1, 0), x0, x1, min(x1 + 1, NX - 1)], [max(y0 - 1, 0), y0, y1, min(y1 + 1, NY - 1)]
        wx, wy = bs(gx - x0), bs(gy - y0)
        num, den = np.zeros(4), 0.0
        for b in range(4):
            for a in range(4):
                sees = min(max((tsurf[ys[b], xs[a]] / m - lo) / (hi - lo), 0.0), 1.0)
                wt = wx[a] * wy[b] * (P.FOG_PROFILE_SHORT + (1 - P.FOG_PROFILE_SHORT) * sees)
                num += wt * vals[ys[b], xs[a]]
                den += wt
        out.append(np.maximum.accumulate(num / max(den, 1e-6)))
    return np.array(out)


def tau_at(taus, s):
    """[n, 4] taus, s [n]: linear between the depths, the last slope beyond."""
    tk = np.column_stack([np.zeros(len(taus)), taus])
    slopes = (tk[:, 1:] - tk[:, :-1]) / (KNOTS[1:] - KNOTS[:-1])
    i = np.clip(np.searchsorted(KNOTS, s, side="right") - 1, 0, 3)
    rows = np.arange(len(taus))
    return np.maximum(slopes[rows, i] * (s - KNOTS[i]) + tk[rows, i], 0)


def tau_inverse(taus, target):
    tk = np.column_stack([np.zeros(len(taus)), taus])
    slopes = (tk[:, 1:] - tk[:, :-1]) / (KNOTS[1:] - KNOTS[:-1])
    i = np.clip((target[:, None] >= tk[:, 1:4]).sum(1), 0, 3)
    rows = np.arange(len(taus))
    return (target - tk[rows, i]) / np.maximum(slopes[rows, i], 1e-6) + KNOTS[i]


def node_depths(eye_h, rise):
    """[n, K]: where each view's coordinate reaches 0 .. K - 1 (the views' end where it doesn't)."""
    n = len(rise)
    out = np.zeros((n, K))
    q_end = depth_q(np.full(n, END), eye_h, rise)
    for k in range(1, K):
        lo, hi = out[:, k - 1].copy(), np.full(n, END)
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            under = depth_q(mid, eye_h, rise) < k
            lo, hi = np.where(under, mid, lo), np.where(under, hi, mid)
        out[:, k] = np.where(q_end > k, 0.5 * (lo + hi), END)
    return out


def lattice(field, taus, d, eye_h, plane_bc, strength_over_4pi=1.0):
    """The nodes [n, K, 4] of views d [n, 3] with fog taus [n, 4]: field(points [m, 3]) -> the map's light [m, 3]
    (camera-relative points; without the strength); eye_h: the camera above the plane; plane_bc: its slopes."""
    rise = d[:, 1] - (plane_bc[0] * d[:, 0] + plane_bc[1] * d[:, 2])
    sk = node_depths(eye_h, rise)
    out = np.zeros((len(d), K, 4))
    u_a = np.zeros(len(d))
    for k in range(1, K):
        u_b = np.maximum(1 - np.exp(-tau_at(taus, sk[:, k])), u_a)
        du = u_b - u_a
        light = 0
        for i in range(P.GLOW_LAT_SUB):
            u = u_a + du * (i + 0.5) / P.GLOW_LAT_SUB
            s = np.clip(tau_inverse(taus, -np.log(np.maximum(1 - u, 1e-30))), sk[:, k - 1], sk[:, k])
            light = light + field(d * s[:, None])
        out[:, k, :3] = out[:, k - 1, :3] + np.where((du > 1e-7)[:, None], light * (du / P.GLOW_LAT_SUB)[:, None], 0) * strength_over_4pi
        out[:, k, 3] = u_b
        u_a = u_b
    return out


def read(nodes, eye_h, plane_bc, uv, s1, alpha, rows, r170x, r171y):
    """The merge's light at screen places uv, depths s1 (along the pixels' rays) and the clouds' alpha there: nodes
    [NY, NX, K, 4]. Each of the four nodes about a pixel is read at the pixel's distance along the node's own view
    (rows, r170x, r171y: rays' arguments): the depths' coordinate of a distance differs from view to view by the
    heights passed, and one coordinate for the four read the neighbours short of their ends by the horizon (17 Dec,
    captures 1612-1616: dark and bright lines along it)."""
    gx, gy = np.clip(uv[:, 0] * NX - 0.5, 0, NX - 1), np.clip(uv[:, 1] * NY - 0.5, 0, NY - 1)
    i0, j0 = gx.astype(int), gy.astype(int)
    i1, j1 = np.minimum(i0 + 1, NX - 1), np.minimum(j0 + 1, NY - 1)
    fx, fy = (gx - i0)[:, None], (gy - j0)[:, None]

    def at(j, i):
        d = rays(rows, r170x, r171y, np.stack([(i + 0.5) / NX, (j + 0.5) / NY], 1))
        rise = d[:, 1] - (plane_bc[0] * d[:, 0] + plane_bc[1] * d[:, 2])
        q = np.clip(depth_q(s1, eye_h, rise), 0, K - 1)
        k0 = np.minimum(q.astype(int), K - 2)
        fk = (q - k0)[:, None]
        return nodes[j, i, k0] * (1 - fk) + nodes[j, i, k0 + 1] * fk
    v = (at(j0, i0) * (1 - fx) + at(j0, i1) * fx) * (1 - fy) + (at(j1, i0) * (1 - fx) + at(j1, i1) * fx) * fy
    return v[:, :3] * np.minimum(1.0, alpha / np.maximum(v[:, 3], 1e-6))[:, None], v[:, 3]
