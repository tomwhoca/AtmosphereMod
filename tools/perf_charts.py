"""The performance guide's figures and charts, from the performance reports (docs/performance.md).

    python tools/perf_charts.py build/perf/reports.csv           # the figures, and the charts
    python tools/perf_charts.py build/perf/reports.csv --figures # only the figures

The CSV is the report sheet's Reports tab as downloaded (File > Download > Comma-separated values): one report a
row under a header row, the columns as the sheet's (A received ... BS the rest of the frame without the mod), read
by position. Keep it out of the repository (build/ is ignored): it holds the reporters' answers. The comments (BC)
and contacts (BD) are never read.

Writes docs/performance/<chart>-light.svg and -dark.svg, the text as outlines (the same look on GitHub and in the
EFB app, with no fonts to load), and prints the figures the guide quotes. The diagrams are drawn here too, so all
the guide's pictures share one look.
"""
import argparse
import csv
import re
import statistics as st
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "performance"


# ---------------------------------------------------------------------------------------------------------------
# The reports


def col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def num(v):
    v = (v or "").strip().replace(",", ".")
    try:
        return float(v)
    except ValueError:
        return None


# (the columns read; comments BC and contacts BD are not among them)
COLUMNS = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N", "O", "P", "Q", "S", "U", "Y", "AA",
           "AC", "AD", "AF", "AG", "AJ", "AM", "AO", "AP", "BB", "BE", "BF", "BG", "BH", "BI", "BJ", "BK", "BL", "BM",
           "BN", "BO", "BP", "BQ", "BR", "BS"]
NUMERIC = ["C", "D", "E", "F", "G", "H", "I", "J", "Q", "U", "AO", "AP", "BF", "BG", "BH", "BI", "BJ", "BK", "BL",
           "BM", "BN", "BO", "BP", "BQ", "BR", "BS"]
PASSES = ["BH", "BI", "BJ", "BK", "BL", "BM", "BN", "BO", "BP", "BQ", "BR", "BS"]
# (a report sent before the sheet had the per-pass columns keeps them as JSON in Other fields, BE)
PASS_KEYS = ["gpuMsCloudsOn", "gpuMsCloudsOff", "gpuMsCloudGenOn", "gpuMsCloudGenOff", "gpuMsSkyOn", "gpuMsSkyOff",
             "gpuMsHazeOn", "gpuMsHazeOff", "gpuMsShadowsOn", "gpuMsShadowsOff", "gpuMsRestOn", "gpuMsRestOff"]


def settings(text: str) -> dict:
    """The mod's settings a report lists as changed from the defaults: 'C36 = 0.5 (0), ...'."""
    return {m.group(1): num(m.group(2)) for m in re.finditer(r"\b([TCR]\d+)\s*=\s*(-?[\d.,]+)", text or "")}


def family(gpu: str) -> str:
    m = re.search(r"RTX\s*(\d{2})\d{2}", gpu)
    if m:
        s = int(m.group(1))
        return f"GeForce RTX {s}" if s >= 30 else "GeForce, older"
    if re.search(r"GTX", gpu):
        return "GeForce, older"
    m = re.search(r"RX\s*(\d)\d{3}", gpu)
    if m:
        return f"Radeon RX {m.group(1)}000"
    return "Other"


def load(path: Path) -> list:
    rows = list(csv.reader(path.open(encoding="utf-8")))[1:]
    out, seen = [], set()
    for raw in rows:
        get = lambda c: raw[col(c)] if col(c) < len(raw) else ""
        r = {c: get(c) for c in COLUMNS}
        if not r["A"].strip():
            continue
        be = r["BE"]
        if not r["BH"] and be.startswith("{") and "gpuMsCloudsOn" in be:
            import json
            j = json.loads(be)
            for c, k in zip(PASSES, PASS_KEYS):
                r[c] = str(j.get(k, ""))
        # identical resubmissions (sent again seconds later): kept once
        sig = tuple(r[c] for c in COLUMNS if c not in ("A", "BE"))
        if sig in seen:
            continue
        seen.add(sig)
        for c in NUMERIC:
            r["_" + c] = num(r[c])
        r["t"] = datetime.strptime(r["A"].strip(), "%Y-%m-%d %H:%M:%S")
        r["set"] = settings(r["AM"])
        r["v08"] = r["B"].startswith("0.8")
        r["v07"] = r["B"].startswith("0.7")
        r["fam"] = family(r["P"])
        r["amd"] = r["BB"] == "AMD"
        r["vr"] = r["O"] == "yes"
        w, _, h = r["Y"].lower().partition("x")
        mp = int(w) * int(h) / 1e6 if w.isdigit() and h.isdigit() else None
        r["res"] = None if mp is None or r["vr"] else (
            "Up to 1080p" if mp <= 2.3 else "1440p and ultrawide" if mp <= 5.5 else "4K and above")
        r["cap"] = r["AC"] == "on" or r["AD"] not in ("off", "")
        r["fg"] = r["AA"] not in ("off", "") and not r["AA"].endswith("x0")
        r["sides"] = (r["set"].get("C36") or 0) > 0
        r["hitch"] = r["_F"] is not None and r["_G"] is not None and r["_F"] >= 90 and r["_G"] <= 50
        r["pc"] = (r["P"], r["S"], r["U"])

        def extra(a, b):
            return None if r["_" + a] is None or r["_" + b] is None else r["_" + a] - r["_" + b]
        r["x_total"] = extra("H", "I")
        r["x_clouds"] = extra("BH", "BI")
        r["x_gen"] = extra("BJ", "BK")
        r["x_sky"] = extra("BL", "BM")
        r["x_haze"] = extra("BN", "BO")
        r["x_shadows"] = extra("BP", "BQ")
        r["x_rest"] = extra("BR", "BS")
        out.append(r)
    return out


def med(xs):
    xs = [x for x in xs if x is not None]
    return st.median(xs) if xs else None


def iqr(xs):
    xs = sorted(x for x in xs if x is not None)
    if len(xs) < 4:
        return None
    q = st.quantiles(xs, n=4, method="inclusive")
    return q[0], q[2]


def monday(t: datetime) -> datetime:
    d = t - timedelta(days=t.weekday())
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def figures(R: list) -> dict:
    """Everything the charts and the guide's text use, printed as it's worked out."""
    F = {}
    v08 = [r for r in R if r["v08"]]
    pp = [r for r in v08 if r["x_clouds"] is not None]
    F["reports"] = len(R)
    F["pcs"] = len({r["pc"] for r in R})
    F["first"], F["last"] = min(r["t"] for r in R), max(r["t"] for r in R)
    F["first08"] = min((r["t"] for r in R if r["v08"]), default=F["first"])
    F["v08"] = len(v08)
    F["per_pass"] = len(pp)
    print(f"{len(R)} reports (identical resubmissions dropped) from about {F['pcs']} PCs, "
          f"{F['first']:%d %b} - {F['last']:%d %b %Y}; 0.8.0: {len(v08)}, with per-pass times {len(pp)}")

    # how it runs, by version
    F["runs"] = {}
    for name, rows in (("0.7.1 - 0.7.3", [r for r in R if r["v07"]]), ("0.8.0", v08)):
        c = Counter(r["K"] for r in rows if r["K"])
        n = sum(c.values())
        F["runs"][name] = (n, {k: c[k] / n for k in ("no noticeable difference", "noticeable but fine",
                                                       "too slow to use")})
        print(f"how it runs, {name} (n={n}): " + ", ".join(f"{k} {v:.0%}" for k, v in F["runs"][name][1].items()))

    # the cost: GPU change (%) and extra ms, 0.8.0
    J = [r["_J"] for r in v08 if r["_J"] is not None]
    F["gpu_change_med"], F["gpu_change_iqr"] = med(J), iqr(J)
    F["extra_ms_med"], F["extra_ms_iqr"] = med([r["x_total"] for r in v08]), iqr([r["x_total"] for r in v08])
    F["fps_change_med"] = med([r["_E"] for r in v08])
    bins = [(-99, 0, "Under 0"), (0, 5, "0-5"), (5, 10, "5-10"), (10, 15, "10-15"), (15, 20, "15-20"),
            (20, 30, "20-30"), (30, 999, "30+")]
    F["spread"] = [(label, sum(1 for j in J if lo <= j < hi) / len(J)) for lo, hi, label in bins]
    print(f"0.8.0 GPU change: median {F['gpu_change_med']:.1f} % (IQR {F['gpu_change_iqr'][0]:.1f}.."
          f"{F['gpu_change_iqr'][1]:.1f}); extra {F['extra_ms_med']:.2f} ms (IQR {F['extra_ms_iqr'][0]:.2f}.."
          f"{F['extra_ms_iqr'][1]:.2f}); fps change median {F['fps_change_med']:.1f} %")
    print("  spread: " + ", ".join(f"{label} {v:.0%}" for label, v in F["spread"]))

    # where it goes (0.8.0, per pass)
    F["parts"] = []
    for key, label, stock in (("x_clouds", "Clouds", "BI"), ("x_haze", "Haze", "BO"), ("x_sky", "Sky", "BM"),
                              ("x_shadows", "Cloud shadows", "BQ"), ("x_gen", "Weather rebuild (per frame)", "BK"),
                              ("x_rest", "Everything else", "BS")):
        m = med([r[key] for r in pp])
        s = med([r["_" + stock] for r in pp])
        F["parts"].append((label, m, s))
        print(f"  {label}: +{m:.2f} ms (the sim's own {s:.2f} ms)")
    outside = [sum(r[k] for k in ("x_haze", "x_sky", "x_shadows", "x_gen", "x_rest")) for r in pp]
    F["outside_med"] = med(outside)
    print(f"  everything but the clouds: +{F['outside_med']:.2f} ms")
    ticks = []
    for r in pp:
        if r["_BJ"] is not None and r["_BK"] is not None and r["_C"]:
            ticks.append((r["_BJ"] - r["_BK"]) * r["_C"] / 1.2)
    F["tick_med"], F["tick_iqr"] = med(ticks), iqr(ticks)
    print(f"  the weather rebuild, per rebuild (1.2 a second): +{F['tick_med']:.2f} ms "
          f"(IQR {F['tick_iqr'][0]:.2f}..{F['tick_iqr'][1]:.2f})")
    ratio = [r["_BH"] / r["_BI"] for r in pp if r["_BI"] and r["_BI"] >= 0.1]
    F["cloud_ratio_med"] = med(ratio)
    F["cheaper_share"] = sum(1 for r in pp if r["x_clouds"] < 0) / len(pp)
    print(f"  clouds: the mod's over the sim's x{F['cloud_ratio_med']:.2f} (median); "
          f"cheaper than the sim's in {F['cheaper_share']:.0%}")

    # height above the ground (0.8.0)
    F["height"] = []
    for label, lo, hi in (("On the ground or low (under 1,000 ft)", -1e9, 1000),
                          ("1,000 to 10,000 ft", 1000, 10000), ("Above 10,000 ft", 10000, 1e9)):
        rows = [r for r in v08 if r["_AP"] is not None and lo <= r["_AP"] < hi and r["_J"] is not None]
        F["height"].append((label, len(rows), med([r["_J"] for r in rows]), med([r["x_clouds"] for r in rows])))
        print(f"height {label}: n={len(rows)} GPU {F['height'][-1][2]:.1f} %, clouds +"
              f"{F['height'][-1][3] if F['height'][-1][3] is not None else float('nan'):.2f} ms")

    # graphics cards, 0.7 against 0.8
    F["cards"] = []
    for fam in ("GeForce RTX 50", "GeForce RTX 40", "GeForce RTX 30", "Radeon RX 9000", "Radeon RX 7000",
                "Radeon RX 6000"):
        a = [r["_J"] for r in R if r["v07"] and r["fam"] == fam and r["_J"] is not None]
        b = [r["_J"] for r in v08 if r["fam"] == fam and r["_J"] is not None]
        F["cards"].append((fam, len(a), med(a), len(b), med(b)))
        print(f"cards {fam}: 0.7 n={len(a)} {med(a) if a else float('nan'):.1f} %, "
              f"0.8 n={len(b)} {med(b) if b else float('nan'):.1f} %")
    for vendor in (False, True):
        b = [r for r in pp if r["amd"] == vendor]
        print(f"  0.8.0 {'Radeon' if vendor else 'GeForce'} n={len(b)}: GPU {med([r['_J'] for r in b]):.1f} %, "
              f"clouds +{med([r['x_clouds'] for r in b]):.2f} ms, sky +{med([r['x_sky'] for r in b]):.2f}, "
              f"shadows +{med([r['x_shadows'] for r in b]):.2f}")

    # setups (0.8.0): picture size, VR
    F["setups"] = []
    for label in ("Up to 1080p", "1440p and ultrawide", "4K and above"):
        rows = [r for r in v08 if r["res"] == label and r["_J"] is not None]
        F["setups"].append((label, len(rows), med([r["_J"] for r in rows])))
    rows = [r for r in v08 if r["vr"] and r["_J"] is not None]
    F["setups"].append(("VR", len(rows), med([r["_J"] for r in rows])))
    print("setups: " + ", ".join(f"{s[0]} n={s[1]} {s[2]:.1f} %" for s in F["setups"]))
    vr_all = [r for r in R if r["vr"]]
    F["vr_slow"] = sum(1 for r in vr_all if r["K"] == "too slow to use") / max(1, sum(1 for r in vr_all if r["K"]))
    F["all_slow"] = sum(1 for r in R if r["K"] == "too slow to use") / sum(1 for r in R if r["K"])
    print(f"  'too slow to use': VR {F['vr_slow']:.0%}, everyone {F['all_slow']:.0%}")

    # the sim's cloud quality (0.8.0)
    for q in ("Ultra", "High", "Medium", "Low"):
        rows = [r for r in pp if r["AF"] == q]
        if rows:
            print(f"cloud quality {q}: n={len(rows)} clouds +{med([r['x_clouds'] for r in rows]):.2f} ms, "
                  f"the sim's {med([r['_BI'] for r in rows]):.2f} ms, GPU {med([r['_J'] for r in rows]):.1f} %")

    # Sun-facing cloud sides: by week, and the cost (0.8.0)
    weeks = defaultdict(list)
    for r in R:
        weeks[monday(r["t"])].append(r["sides"])
    F["sides_weeks"] = [(w, len(v), sum(v) / len(v)) for w, v in sorted(weeks.items())]
    print("sides by week: " + ", ".join(f"{w:%d %b} {s:.0%} (n={n})" for w, n, s in F["sides_weeks"]))
    F["sides_cost"] = []
    for on in (True, False):
        rows = [r for r in pp if r["sides"] == on]
        F["sides_cost"].append(("On" if on else "Off", len(rows), med([r["x_clouds"] for r in rows]),
                                med([r["_J"] for r in rows])))
        print(f"  sides {'on' if on else 'off'} n={len(rows)}: clouds +{F['sides_cost'][-1][2]:.2f} ms, "
              f"GPU {F['sides_cost'][-1][3]:.1f} %, the sim's own clouds {med([r['_BI'] for r in rows]):.2f} ms, "
              f"the mod's over the sim's x{med([r['_BH'] / r['_BI'] for r in rows if r['_BI'] >= 0.1]):.2f}, "
              f"Solid clouds >= 1.5 in {sum(1 for r in rows if (r['set'].get('C16') or 0.5) >= 1.5) / len(rows):.0%}")
    F["sides_v08"] = sum(1 for r in v08 if r["sides"]) / len(v08)
    print(f"  on in {F['sides_v08']:.0%} of 0.8.0's reports")

    # what the frame rate shows
    F["frame_rate"] = []
    for label, keep in (("A frame-rate cap\n(V-Sync or a limit)", lambda r: r["cap"]),
                        ("No cap,\nframe generation", lambda r: not r["cap"] and r["fg"]),
                        ("No cap, no frame\ngeneration", lambda r: not r["cap"] and not r["fg"])):
        rows = [r for r in R if keep(r) and r["_J"] is not None and r["_E"] is not None]
        F["frame_rate"].append((label, len(rows), med([r["_J"] for r in rows]), med([-r["_E"] for r in rows])))
        print(f"frame rate, {label.replace(chr(10), ' ')}: n={len(rows)} GPU +{F['frame_rate'][-1][2]:.1f} %, "
              f"frame rate -{F['frame_rate'][-1][3]:.1f} %")

    # the hitch once a second: 8 GB Radeon cards
    def eight_gb_radeon(r):
        return r["amd"] and r["_Q"] is not None and r["_Q"] <= 8.5
    groups = (("8 GB Radeon cards", [r for r in R if eight_gb_radeon(r)]),
              ("8 GB GeForce cards", [r for r in R if not r["amd"] and r["_Q"] is not None and r["_Q"] <= 8.5]),
              ("All other cards", [r for r in R if not (r["_Q"] is not None and r["_Q"] <= 8.5)]))
    F["hitch"] = []
    for label, rows in groups:
        F["hitch"].append((label, len(rows), len({r["pc"] for r in rows}), sum(r["hitch"] for r in rows),
                           med([r["_F"] for r in rows]), med([r["_G"] for r in rows])))
        h = F["hitch"][-1]
        print(f"hitch, {label}: n={h[1]} ({h[2]} PCs), hitch in {h[3]}; 99 % of frames under {h[4]:.0f} ms with "
              f"the mod, {h[5]:.0f} without")
    hitch_pp = [r for r in pp if r["hitch"]]
    if hitch_pp:
        print(f"  the hitches in 0.8.0 (n={len(hitch_pp)}): weather rebuild {med([r['_BJ'] for r in hitch_pp]):.2f} "
              f"ms a frame with the mod, {med([r['_BK'] for r in hitch_pp]):.2f} without")
    F["hitch_all"] = (sum(r["hitch"] for r in R), len({r["pc"] for r in R if r["hitch"]}))
    print(f"  all hitches: {F['hitch_all'][0]} reports from {F['hitch_all'][1]} PCs; with other ReShade add-ons: "
          f"{sum(1 for r in R if r['hitch'] and r['AJ'].strip() and r['AJ'].strip().lower() not in ('none', 'no'))}")
    return F


# ---------------------------------------------------------------------------------------------------------------
# Drawing: one canvas in pixels (y down), the text as outlines


THEMES = {
    "light": dict(text="#191919", text2="#666666", grid="#e3e3e3", s1="#257de0", s2="#f47230", base="#b8b8b8",
                  ramp=["#84b9f3", "#257de0", "#0f4a96"], ink_on=["#191919", "#ffffff", "#ffffff"],
                  box="#f3f4f7", box_edge="#d5d9e0", accent_box="#dcebfc"),
    "dark": dict(text="#efefef", text2="#9c9c9c", grid="#383838", s1="#338ced", s2="#e76624", base="#5e5e5e",
                 ramp=["#1757ac", "#338ced", "#9dc8f7"], ink_on=["#ffffff", "#ffffff", "#191919"],
                 box="#212736", box_edge="#3a4256", accent_box="#1b3a66"),
}
PX = 72 / 100  # points per pixel at 100 dpi
# (the surfaces the pictures sit on: GitHub's pages, and the EFB app's cards are close)
SURFACES = {"light": "#ffffff", "dark": "#0d1117"}


class Canvas:
    def __init__(self, width: int, height: int, theme: str):
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import patches
        matplotlib.rcParams["svg.fonttype"] = "path"
        matplotlib.rcParams["svg.hashsalt"] = "atmospheremod"
        matplotlib.rcParams["font.family"] = "DejaVu Sans"
        self.plt, self.patches = plt, patches
        self.w, self.h, self.c = width, height, THEMES[theme]
        self.fig = plt.figure(figsize=(width / 100, height / 100), dpi=100)
        self.fig.patch.set_alpha(0)
        ax = self.fig.add_axes([0, 0, 1, 1])
        ax.set_xlim(0, width)
        ax.set_ylim(height, 0)
        ax.axis("off")
        ax.patch.set_alpha(0)
        self.ax = ax

    def text(self, x, y, s, size=13, color="text", weight="normal", ha="left", va="baseline", **kw):
        return self.ax.text(x, y, s, fontsize=size * PX, color=self.c.get(color, color), fontweight=weight, ha=ha,
                            va=va, zorder=3, **kw)

    def title(self, title, subtitle=None):
        self.text(0, 22, title, size=17, weight="bold")
        if subtitle:
            self.text(0, 44, subtitle, size=13, color="text2")

    def note(self, s):
        self.text(0, self.h - 6, s, size=11.5, color="text2")

    def dated(self, F, since_08=False):
        """The reports a chart shows, by date, at its foot (the charts are a snapshot, not live)."""
        first = F["first08"] if since_08 else F["first"]
        self.text(self.w - 2, self.h - 6, f"Reports received {first.day} {first:%b} to {F['last'].day} "
                  f"{F['last']:%b %Y}", size=11.5, color="text2", ha="right")

    def line(self, x0, y0, x1, y1, color="grid", width=1):
        self.ax.plot([x0, x1], [y0, y1], color=self.c.get(color, color), linewidth=width * PX, solid_capstyle="butt",
                     zorder=1)

    def rect(self, x, y, w, h, color):
        self.ax.add_patch(self.patches.Rectangle((x, y), w, h, facecolor=self.c.get(color, color), edgecolor="none",
                                                     zorder=2))

    def rounded(self, x, y, w, h, color, r=4, edge=None):
        """A box with r px corners (all of them)."""
        r = min(r, w / 2, h / 2)
        self.ax.add_patch(self.patches.FancyBboxPatch(
            (x + r, y + r), max(w - 2 * r, 0.01), max(h - 2 * r, 0.01), boxstyle=f"round,pad={r}",
            facecolor=self.c.get(color, color), edgecolor=self.c.get(edge, edge) if edge else "none",
            linewidth=1 * PX if edge else 0, zorder=2))

    def hbar(self, x0, y, length, thick, color):
        """A bar from the baseline x0 to the right: 4 px rounded at its end, square at the baseline."""
        if length <= 0.5:
            return
        if length <= 8:
            self.rect(x0, y, length, thick, color)
            return
        self.rounded(x0, y, length, thick, color)
        self.rect(x0, y, 4, thick, color)

    def vbar(self, x, base, length, thick, color):
        """A column from the baseline up: rounded at the top, square at the baseline."""
        if length <= 0.5:
            return
        if length <= 8:
            self.rect(x, base - length, thick, length, color)
            return
        self.rounded(x, base - length, thick, length, color)
        self.rect(x, base - 4, thick, 4, color)

    def swatch(self, x, y, color):
        self.rounded(x, y - 10, 12, 12, color, r=3, edge="box_edge" if color == "box" else None)

    def legend(self, x, y, items):
        for label, color in items:
            self.swatch(x, y, color)
            t = self.text(x + 18, y, label, size=12.5, color="text2")
            x += 18 + self.width(t) + 22

    def width(self, t) -> float:
        r = self.fig.canvas.get_renderer()
        bb = t.get_window_extent(renderer=r)
        return bb.width

    def arrow(self, x0, y0, x1, y1, color="text2"):
        self.ax.annotate("", xy=(x1, y1), xytext=(x0, y0),
                         arrowprops=dict(arrowstyle="-|>", color=self.c.get(color, color), linewidth=1.5 * PX,
                                         shrinkA=0, shrinkB=0, mutation_scale=12), zorder=2)

    def save(self, path: Path, preview: Path = None, surface: str = None):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fig.savefig(path, format="svg", transparent=True, metadata={"Date": None, "Creator": None})
        if preview:
            # (a PNG on the surface the picture will sit on, to look at)
            preview.parent.mkdir(parents=True, exist_ok=True)
            self.fig.patch.set_alpha(1)
            self.fig.patch.set_facecolor(surface)
            self.fig.savefig(preview, format="png", dpi=100, facecolor=surface)
        self.plt.close(self.fig)


def nice_max(v: float, step: float) -> float:
    import math
    return max(step, math.ceil(v * 1.06 / step) * step)  # (room for the value at the longest bar's tip)


def hbars(cv: Canvas, top: int, rows: list, vmax: float, step: float, unit: str, label_w: int = 230,
          series: list = None, band: int = 44, fmt="{:.1f}", n_note=True):
    """Horizontal bars: rows = [(label, [value per series], n)], series = [(name, colour)]; one bar per series
    in each band, the value at its tip. A grid at every step."""
    series = series or [(None, "s1")]
    x0, x1 = label_w, cv.w - 70
    scale = (x1 - x0) / vmax
    bottom = top + band * len(rows)
    v = 0.0
    while v <= vmax + 1e-9:
        x = x0 + v * scale
        cv.line(x, top - 4, x, bottom)
        cv.text(x, bottom + 18, (f"{v:g}" + unit) if v == 0 or True else "", size=11.5, color="text2", ha="center")
        v += step
    thick = 14 if len(series) == 1 else 12
    for i, (label, values, n) in enumerate(rows):
        y = top + i * band
        k = len(series)
        inner = k * thick + (k - 1) * 2
        y0 = y + (band - inner) / 2 - 4
        lines = label.split("\n")
        ly = y + band / 2 - 4 - (len(lines) - 1) * 8 + 4
        for j, part in enumerate(lines):
            cv.text(0, ly + j * 16, part, size=13)
        if n is not None and n_note:
            cv.text(0, ly + len(lines) * 16, n if isinstance(n, str) else f"{n} reports", size=11, color="text2")
        for s, ((name, color), value) in enumerate(zip(series, values)):
            if value is None:
                continue
            yy = y0 + s * (thick + 2)
            length = max(value, 0) * scale
            cv.hbar(x0, yy, length, thick, color)
            cv.text(x0 + length + 6, yy + thick / 2 + 4.5, fmt.format(value) + unit, size=12, color="text")
    return bottom


# ---------------------------------------------------------------------------------------------------------------
# The charts


def chart_runs(F, theme):
    cv = Canvas(760, 232, theme)
    cv.title("How the mod runs, in the reporters' own words",
             "The answer to \"How does the mod run for you?\" in each report")
    names = ("no noticeable difference", "noticeable but fine", "too slow to use")
    labels = ("No noticeable difference", "Noticeable but fine", "Too slow to use")
    x0, x1 = 120, cv.w - 10
    for i, (version, (n, shares)) in enumerate(F["runs"].items()):
        y = 78 + i * 50
        cv.text(0, y + 14 + 5, version, size=13)
        cv.text(0, y + 14 + 21, f"{n} reports", size=11, color="text2")
        x = x0
        for k, name in enumerate(names):
            w = shares[name] * (x1 - x0)
            if w > 2:
                cv.rounded(x, y, w - 2, 28, cv.c["ramp"][k])
                if w > 34:
                    cv.text(x + 8, y + 19, f"{shares[name] * 100:.0f} %", size=12.5, color=cv.c["ink_on"][k],
                            weight="bold")
            x += w
    cv.legend(x0, 196, list(zip(labels, cv.c["ramp"])))
    cv.dated(F)
    return cv


def chart_spread(F, theme):
    cv = Canvas(760, 352, theme)
    cv.title("What the mod adds to the GPU's time per frame",
             f"Share of 0.8.0's reports by the mod's extra GPU time; the median is +{F['gpu_change_med']:.1f} %")
    x0, base, top = 50, 270, 70
    vmax = nice_max(max(v for _, v in F["spread"]) * 100, 10)
    scale = (base - top) / vmax
    for g in range(0, int(vmax) + 1, 10):
        y = base - g * scale
        cv.line(x0 - 6, y, cv.w, y)
        cv.text(x0 - 12, y + 4, f"{g} %", size=11.5, color="text2", ha="right")
    slot = (cv.w - x0) / len(F["spread"])
    for i, (label, v) in enumerate(F["spread"]):
        x = x0 + i * slot + slot / 2
        h = v * 100 * scale
        cv.vbar(x - 12, base, h, 24, "s1")
        cv.text(x, base - h - 7, f"{v * 100:.0f} %", size=12, ha="center")
        cv.text(x, base + 20, label + (" %" if label != "Under 0" else ""), size=12, color="text2", ha="center")
    cv.text(x0 + (cv.w - x0) / 2, base + 42, "The mod's extra GPU time per frame, % of the sim's own", size=11.5,
            color="text2", ha="center")
    cv.dated(F, since_08=True)
    return cv


def chart_parts(F, theme):
    rows = [(label, [m], None) for label, m, _ in F["parts"]]
    cv = Canvas(760, 70 + 40 * len(rows) + 72, theme)
    cv.title("Where the extra time goes",
             "The mod's extra GPU time per frame in each part of the frame, 0.8.0 (medians)")
    vmax = nice_max(max(m for _, m, _ in F["parts"]), 0.1)
    hbars(cv, 70, rows, vmax, 0.1, " ms", label_w=230, band=40, fmt="+{:.2f}", n_note=False)
    cv.dated(F, since_08=True)
    return cv


def chart_height(F, theme):
    rows = [(label.replace(" (", "\n("), [j], n) for label, n, j, _ in F["height"]]
    cv = Canvas(760, 70 + 56 * len(rows) + 64, theme)
    cv.title("The mod costs most at cruise height",
             "The mod's extra GPU time per frame by height above the ground, 0.8.0 (medians)")
    vmax = nice_max(max(j for _, n, j, _ in F["height"]), 2)
    hbars(cv, 74, rows, vmax, 2, " %", label_w=260, band=56, fmt="+{:.1f}")
    cv.dated(F, since_08=True)
    return cv


def chart_cards(F, theme):
    rows = [(fam, [a if na >= 5 else None, b if nb >= 5 else None], f"{na} + {nb} reports")
            for fam, na, a, nb, b in F["cards"]]
    cv = Canvas(760, 100 + 50 * len(rows) + 64, theme)
    cv.title("Graphics cards: 0.7 against 0.8",
             "The mod's extra GPU time per frame by card family (medians)")
    cv.legend(0, 76, [("0.7.1 - 0.7.3", "base"), ("0.8.0", "s1")])
    vmax = nice_max(max(v for _, vs, _ in rows for v in vs if v is not None), 5)
    hbars(cv, 96, rows, vmax, 5, " %", label_w=170, band=50, series=[("0.7", "base"), ("0.8", "s1")],
          fmt="+{:.1f}")
    cv.dated(F)
    return cv


def chart_setups(F, theme):
    rows = [(label, [j], n) for label, n, j in F["setups"]]
    cv = Canvas(760, 70 + 50 * len(rows) + 64, theme)
    cv.title("Picture size and VR",
             "The mod's extra GPU time per frame by the sim's picture size, and in VR, 0.8.0 (medians)")
    vmax = nice_max(max(j for _, n, j in F["setups"]), 2)
    hbars(cv, 72, rows, vmax, 2, " %", label_w=210, band=50, fmt="+{:.1f}")
    cv.dated(F, since_08=True)
    return cv


# Sun-facing cloud sides measured on my PC (RTX 5080, 1440p, 19 Nov): the clouds' time in one view, the two cases
# alternated frame by frame; with it on (0.4) about 6 % more than with it off (the Plain set). The reports can't show
# it: the PCs with it on mostly use a preset with denser Solid clouds, in scenes whose clouds cost the sim less.
SIDES_MEASURED = (("Off", 100.0), ("On", 106.2))


def chart_sides(F, theme):
    cv = Canvas(760, 352, theme)
    cv.title("Sun-facing cloud sides: popular, and cheap",
             "Reports with the setting on, by week (left), and its cost measured in one view on my PC (right)")
    # left: share by week
    x0, base, top, right = 56, 262, 86, 400
    cv.text(0, top - 18, "Reports with it on, by the week they came in", size=12.5, color="text2")
    scale = (base - top) / 100
    for g in (0, 25, 50, 75, 100):
        y = base - g * scale
        cv.line(x0 - 6, y, right, y)
        cv.text(x0 - 12, y + 4, f"{g} %", size=11.5, color="text2", ha="right")
    weeks = F["sides_weeks"]
    slot = (right - x0) / len(weeks)
    for i, (w, n, s) in enumerate(weeks):
        x = x0 + i * slot + slot / 2
        h = s * 100 * scale
        cv.vbar(x - 12, base, h, 24, "s1")
        cv.text(x, base - h - 7, f"{s * 100:.0f} %", size=12, ha="center")
        cv.text(x, base + 20, f"{w.day} {w:%b}", size=12, color="text2", ha="center")
        cv.text(x, base + 36, f"{n} reports", size=11, color="text2", ha="center")
    # right: measured on my PC, the clouds' time with it off = 100 %
    x0b, right_b = 470, cv.w - 10
    cv.text(x0b, top - 18, "The clouds' time, the same view", size=12.5, color="text2")
    scale_b = (base - top) / 125
    for g in (0, 25, 50, 75, 100, 125):
        y = base - g * scale_b
        cv.line(x0b + 44, y, right_b, y)
        cv.text(x0b + 38, y + 4, f"{g} %", size=11.5, color="text2", ha="right")
    slot = (right_b - x0b - 44) / 2
    for i, (label, v) in enumerate(SIDES_MEASURED):
        x = x0b + 44 + i * slot + slot / 2
        h = v * scale_b
        cv.vbar(x - 12, base, h, 24, "s1")
        cv.text(x, base - h - 7, f"{v:.0f} %" if i == 0 else f"+{v - 100:.0f} %", size=12, ha="center")
        cv.text(x, base + 20, label, size=12, color="text2", ha="center")
    cv.text(x0b + 44 + slot, base + 40, "Frames alternating between the two, 19 Nov 2026", size=11, color="text2",
            ha="center")
    cv.dated(F)
    return cv


def chart_frame_rate(F, theme):
    rows = [(label, [g, f], n) for label, n, g, f in F["frame_rate"]]
    cv = Canvas(760, 110 + 62 * len(rows) + 64, theme)
    cv.title("A frame-rate cap hides the cost",
             "The mod's extra GPU time against the frame rate it costs, all reports (medians)")
    cv.legend(0, 76, [("More GPU time per frame", "s1"), ("Fewer frames per second", "s2")])
    vmax = nice_max(max(max(g, f) for _, n, g, f in F["frame_rate"]), 2)
    hbars(cv, 98, rows, vmax, 2, " %", label_w=200, band=62, series=[("gpu", "s1"), ("fps", "s2")], fmt="{:.1f}")
    cv.dated(F)
    return cv


def chart_hitch(F, theme):
    rows = [(label, [w, wo], f"{n} reports from {pcs} PCs") for label, n, pcs, k, w, wo in F["hitch"]]
    cv = Canvas(760, 110 + 56 * len(rows) + 64, theme)
    cv.title("The once-a-second hitch on 8 GB Radeon cards",
             "The slowest frames: 99 % of frames take less than this (medians)")
    cv.legend(0, 76, [("With the mod", "s1"), ("The sim alone", "base")])
    vmax = nice_max(max(max(w, wo) for _, n, p, k, w, wo in F["hitch"]), 20)
    hbars(cv, 98, rows, vmax, 20, " ms", label_w=190, band=56, series=[("with", "s1"), ("without", "base")],
          fmt="{:.0f}")
    cv.dated(F)
    return cv


# ---------------------------------------------------------------------------------------------------------------
# The diagrams


def box(cv, x, y, w, h, head, body=(), accent=False):
    cv.rounded(x, y, w, h, "accent_box" if accent else "box", r=10, edge="box_edge")
    cv.text(x + 14, y + 26, head, size=14, weight="bold")
    for i, line in enumerate(body):
        cv.text(x + 14, y + 48 + i * 18, line, size=12.5, color="text2")


def diagram_how(theme):
    cv = Canvas(762, 362, theme)
    cv.title("How the mod works", "Patched once when you install, then at work every frame while you fly")
    w, h = 220, 104
    box(cv, 1, 70, w, h, "The sim's shaders", ("About 3,000, from your", "own copy of the sim"))
    box(cv, 271, 70, w, h, "The installer", ("Patches them on your PC:", "at install, after sim updates"))
    box(cv, 541, 70, w, h, "Patched shaders", ("On your PC only,", "never uploaded"))
    cv.arrow(w + 7, 70 + h / 2, 265, 70 + h / 2)
    cv.arrow(271 + w + 6, 70 + h / 2, 535, 70 + h / 2)
    box(cv, 1, 230, w, h, "The EFB app", ("Your settings and the", "METARs, to the add-on"))
    box(cv, 271, 230, w, h, "The add-on", ("Hands the shaders your", "settings every frame"))
    box(cv, 541, 230, w, h, "The sim's own passes", ("Sky, haze, clouds: every frame", "Weather: about once a second"),
        accent=True)
    cv.arrow(w + 7, 230 + h / 2, 265, 230 + h / 2)
    cv.arrow(271 + w + 6, 230 + h / 2, 535, 230 + h / 2)
    cv.arrow(651, 70 + h + 6, 651, 224)
    cv.text(643, 70 + h + 34, "the add-on swaps them in", size=11.5, color="text2", ha="right")
    return cv


def diagram_sixteen(theme):
    cv = Canvas(760, 250, theme)
    cv.title("The clouds, one pixel in 16 a frame",
             "Each frame the sim marches one pixel of every 4 x 4 block and fills the rest from earlier frames")
    order = [(0, 0), (2, 2), (2, 0), (0, 2), (1, 1), (3, 3), (3, 1), (1, 3)]
    cell, gap = 22, 2
    for f in range(4):
        x0 = 20 + f * 190
        y0 = 74
        for gy in range(4):
            for gx in range(4):
                k = order.index((gx, gy)) if (gx, gy) in order else 99
                color = "s1" if k == f else ("ramp_old" if k < f else "box")
                c = cv.c["ramp"][0] if color == "ramp_old" else color
                cv.rounded(x0 + gx * (cell + gap), y0 + gy * (cell + gap), cell, cell,
                           c if c != "box" else "box", r=3, edge="box_edge" if c == "box" else None)
        cv.text(x0 + 2 * (cell + gap) - gap / 2, y0 + 4 * (cell + gap) + 18, f"Frame {f + 1}", size=12.5,
                color="text2", ha="center")
    cv.legend(20, 232, [("Marched this frame", "s1"), ("Kept from an earlier frame", cv.c["ramp"][0]),
                        ("Waiting for its turn", "box")])
    return cv


def diagram_sets(theme):
    cv = Canvas(760, 300, theme)
    cv.title("The four cloud shader sets",
             "The installer patches the cloud renderer four times; the add-on runs the one your settings need")
    x0, y0, w, h = 250, 104, 240, 76
    cv.text(x0 + w / 2, y0 - 14, "Aircraft lights in cloud off", size=12.5, color="text2", ha="center")
    cv.text(x0 + w + 16 + w / 2, y0 - 14, "Aircraft lights in cloud on", size=12.5, color="text2", ha="center")
    cv.text(0, y0 + h / 2 + 5, "Sun-facing cloud sides off", size=12.5, color="text2")
    cv.text(0, y0 + h + 16 + h / 2 + 5, "Sun-facing cloud sides on", size=12.5, color="text2")
    sets = [((0, 0), "Plain", "The leanest: most flights", True), ((1, 0), "Lights", "Adds the lights' fog record", False),
            ((0, 1), "Sides", "Adds the sun-facing light", False), ((1, 1), "Full", "Both", False)]
    for (cx, cy), name, body, accent in sets:
        box(cv, x0 + cx * (w + 16), y0 + cy * (h + 16), w, h, name, (body,), accent=accent)
    return cv


CHARTS = {
    "how-it-works": lambda F, t: diagram_how(t),
    "one-in-sixteen": lambda F, t: diagram_sixteen(t),
    "shader-sets": lambda F, t: diagram_sets(t),
    "runs": chart_runs,
    "spread": chart_spread,
    "parts": chart_parts,
    "height": chart_height,
    "cards": chart_cards,
    "setups": chart_setups,
    "sides": chart_sides,
    "frame-rate": chart_frame_rate,
    "hitch": chart_hitch,
}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("csv", type=Path, help="the Reports tab as CSV")
    ap.add_argument("--figures", action="store_true", help="print the figures only, no charts")
    ap.add_argument("--only", nargs="*", help="these charts only")
    ap.add_argument("--preview", action="store_true", help="PNGs to look at, in build/perf/preview")
    a = ap.parse_args()
    F = figures(load(a.csv))
    if a.figures:
        return
    for name, draw in CHARTS.items():
        if a.only and name not in a.only:
            continue
        for theme in THEMES:
            preview = ROOT / "build" / "perf" / "preview" / f"{name}-{theme}.png" if a.preview else None
            draw(F, theme).save(OUT / f"{name}-{theme}.svg", preview, SURFACES[theme])
    print(f"charts: {OUT}")


if __name__ == "__main__":
    main()
