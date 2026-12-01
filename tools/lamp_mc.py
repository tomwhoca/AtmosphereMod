"""Monte Carlo reference for the aircraft lights in cloud (patch_dxil.py LAMP_GLOW_*: the glow is calibrated against
it): the radiance a camera sees from a spot lamp in a homogeneous cloud without absorption, split into light that
scattered once and light that scattered more than once (backward paths from the camera, next-event estimation toward
the lamp, the droplet phase LAMP_PHASE). Against the merge's float64 model (tools/test_own_lights.py): once, the
bounced light (ms) and the glow, per pixel of a capture's view, for its landing lights (range >= 300 m), no airframe.

    python tools/lamp_mc.py check              the estimator against diffusion theory (an isotropic source)
    python tools/lamp_mc.py <capture> [sigma ...] [--paths N]
"""
import math
import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import patch_dxil as P  # noqa: E402
import lamp_tracer_model as M  # noqa: E402
import test_own_lights as T  # noqa: E402

CAPTURES = Path(__file__).resolve().parent.parent / "build" / "logs" / "captures"
GRID = [(x, y) for y in (0.25, 0.75) for x in (0.125, 0.375, 0.625, 0.875)]


def hg(g, mu):
    d = 1 + g * g - 2 * g * mu
    return (1 - g * g) / (4 * math.pi * d * np.sqrt(d))


def sample_dir(dirs, comps, rng):
    """New directions around dirs, by the mixture of Henyey-Greenstein lobes comps ((g, weight), ...)."""
    n = len(dirs)
    u = rng.random(n)
    g = np.full(n, comps[0][0])
    acc = comps[0][1]
    for gg, ww in comps[1:]:
        g = np.where(u >= acc, gg, g)
        acc += ww
    xi = rng.random(n)
    gs = np.where(np.abs(g) < 1e-4, 1e-4, g)
    t = (1 - gs * gs) / (1 - gs + 2 * gs * xi)
    ct = np.clip((1 + gs * gs - t * t) / (2 * gs), -1, 1)
    st = np.sqrt(1 - ct * ct)
    ph = 2 * math.pi * rng.random(n)
    a = np.where(np.abs(dirs[:, 0:1]) < 0.9, np.array([[1.0, 0, 0]]), np.array([[0, 1.0, 0]]))
    t1 = np.cross(dirs, a)
    t1 /= np.linalg.norm(t1, axis=1, keepdims=True)
    t2 = np.cross(dirs, t1)
    return ct[:, None] * dirs + (st * np.cos(ph))[:, None] * t1 + (st * np.sin(ph))[:, None] * t2


def radiance(d, q, b, z, w, sigma, comps=P.LAMP_PHASE, n_paths=20000, r_max=400.0, albedo=0.99999, seed=1,
             max_bounce=4000):
    """(once, more): the radiance toward the camera at the origin from direction d, lamp at q shining along b with
    intensity sat(cos z + w)^3 (1 at its peak), extinction sigma; paths end beyond r_max of the lamp."""
    rng = np.random.default_rng(seed)
    x = np.zeros((n_paths, 3))
    dirs = np.repeat(np.asarray(d, float)[None], n_paths, 0)
    wt = np.ones(n_paths)
    once = more = 0.0
    alive = np.arange(n_paths)
    for k in range(max_bounce):
        if len(alive) == 0:
            break
        x[alive] += rng.exponential(1 / sigma, len(alive))[:, None] * dirs[alive]
        wt[alive] *= albedo
        v = x[alive] - q
        r = np.linalg.norm(v, axis=1)
        L = v / r[:, None]
        prof = np.clip((L @ b) * z + w, 0, 1) ** 3
        mu = -(L * dirs[alive]).sum(1)
        c = (wt[alive] * sum(wg * hg(g, mu) for g, wg in comps) * prof / (r * r) * np.exp(-sigma * r)).sum()
        if k == 0:
            once += c
        else:
            more += c
        dirs[alive] = sample_dir(dirs[alive], comps, rng)
        alive = alive[r < r_max]
    return once / n_paths, more / n_paths


def load(cap):
    """A capture's view (axes, projection) and lamps (either layout)."""
    g = {}
    for m in re.finditer(r"^Global\[(\d+)\]\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)",
                         (CAPTURES / f"{cap}_global.txt").read_text(errors="replace"), re.M):
        g[int(m[1])] = np.array([float(m[i]) for i in range(2, 6)])
    _, lamps = M.load_lamps(CAPTURES / f"{cap}_lamps.f32")
    return dict(axes=np.array([g[134][:3], g[135][:3], g[136][:3]]), p00=g[170][0], p11=g[171][1], lamps=lamps)


def compare(cap, sigmas, n_paths):
    D = load(cap)
    lamps = [l for l in D["lamps"] if l["R"] >= 300]
    if not lamps:
        print(f"{cap}: no landing lights (range >= 300 m)")
        return
    errs = []
    for sigma in sigmas:
        taus = np.array([[sigma * k for k in P.FOG_PROFILE_D]])
        s1 = np.array([P.LAMP_S_END])
        for u, v in GRID:
            dv = np.array([(2 * u - 1) / D["p00"], (1 - 2 * v) / D["p11"], 1.0])
            d = D["axes"].T @ (dv / np.linalg.norm(dv))
            model = mc_once = mc_more = 0.0
            for l in lamps:
                I = l["col"].max()
                # (no airframe in the reference: the beam free, its glow whole; the lamp's own falloff and cone)
                l = dict(l, popen=1.0, plen=0.0, gpow=M.solid_angle(l["z"], l["w"]) * P.LAMP_GLOW / (P.LAMP_GLOW_SAMPLES * 16 * math.pi ** 2))
                beam = T.lamp_light(d[None], s1, taus, np.array([P.LAMP_SAMPLE_AT]), l)[0] * I  # (once + bounced)
                glow = T.lamp_glow(d[None], s1, taus, l, sigma)[0] * I
                a, b = radiance(d, l["q"], -l["axis"], l["z"], l["w"], sigma, n_paths=n_paths)
                mc_once += a * I
                mc_more += b * I
                model += beam + glow
            ref = mc_once + mc_more
            errs.append(math.log(max(model, 1e-9) / max(ref, 1e-9)))
            print(f"{cap} sigma {sigma:.3f} ({u:.3f}, {v:.3f}): model (beam + bounced + glow) {model:8.3g}   "
                  f"Monte Carlo {ref:8.3g} (once {mc_once:.3g}, more {mc_more:.3g})   x{model / max(ref, 1e-9):.2f}",
                  flush=True)
    e = np.array(errs)
    print(f"log ratio: mean {e.mean():+.2f} (x{math.exp(e.mean()):.2f}), spread {e.std():.2f}, worst {np.abs(e).max():.2f}")


def check():
    """An isotropic source (intensity 1) in isotropic scattering, extinction 1, the camera 10 m away: diffusion
    theory's radiance phi / 4 pi = P / (16 pi^2 D r) (1 - r / r_max), D = 1 / 3."""
    q = np.array([0, 0, 10.0])
    got = np.mean([sum(radiance(np.array(d), q, np.array([0, 0, 1.0]), 0.0, 1.0, 1.0, ((0.0, 1.0),), r_max=100.0,
                                max_bounce=20000))
                   for d in ([0, 0, 1.0], [0, 0, -1.0], [1.0, 0, 0])])
    want = 4 * math.pi / (16 * math.pi ** 2 / 3 * 10.0) * (1 - 10.0 / 100.0)
    print(f"Monte Carlo {got:.4g}, diffusion {want:.4g}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["check"]:
        check()
    else:
        paths = 20000
        if "--paths" in args:
            i = args.index("--paths")
            paths = int(args[i + 1])
            del args[i:i + 2]
        compare(args[0], [float(s) for s in args[1:]] or [0.035, 0.17], paths)
