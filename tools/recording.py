"""Studies a recording of the frame recorder (addon/src/recorder.h; the developers' hotkey "record"): the
presents of a few seconds as PNGs in build/logs/recordings/<id>, with frames.tsv (each present's number, the sim's
rendered frames so far, its time) and info.txt (what the mod ran with).

    python tools/recording.py                   the latest recording: its summary and its flicker map
    python tools/recording.py 1370              that one (or a folder)
    python tools/recording.py 1370 --region 1200,500,160,90
                                                a part of the screen: its frames side by side, enlarged, as an
                                                animated GIF slowed down, and its brightness frame by frame
    python tools/recording.py 1370 --frames 20:80 --rendered

What it writes, into the recording's folder:
  flicker.png      the first frame, darkened, with where the brightness goes up and down again (not where it
                   changes once, as with an edge moving past): yellow most. The hotspots are numbered.
  flicker.tsv      the hotspots: 64 x 64 squares by how often their pixels reverse, and how far.
  region_X_Y.png   the region's frames side by side (each labelled with its index), enlarged without smoothing.
  region_X_Y.gif   the same as an animation, slowed (--slow, 4 x by default).
  region_X_Y_curve.png  the region's mean brightness and its brightest-reversing pixel's, frame by frame.

The flicker map assumes a camera that holds still (a paused sim, the drone camera, or a steady cockpit view):
in motion everything moving shows. With frame generation (~3 presents a rendered frame) the generated frames
are in the recording too; --rendered keeps only the presents where the sim's rendered frames went up, but which
present shows a rendered image is not certain: for clean recordings switch frame generation off.
"""

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
RECORDINGS = ROOT / "build" / "logs" / "recordings"
REVERSE_LEVEL = 6.0   # a change of brightness (0-255) that counts, both ways, for a reversal
BLOCK = 64            # the hotspots' squares


def find(arg):
    if arg is None:
        found = [p for p in RECORDINGS.iterdir() if p.is_dir() and p.name.isdigit()] if RECORDINGS.exists() else []
        if not found:
            sys.exit(f"no recordings in {RECORDINGS}")
        return max(found, key=lambda p: int(p.name))
    p = Path(arg)
    if p.is_dir():
        return p
    p = RECORDINGS / arg
    if p.is_dir():
        return p
    sys.exit(f"no recording {arg} ({RECORDINGS})")


def read_index(folder):
    rows = []
    lines = (folder / "frames.tsv").read_text().splitlines()
    for line in lines[1:]:
        f = line.split("\t")
        if len(f) >= 4:
            rows.append({"index": int(f[0]), "present": int(f[1]), "rendered": int(f[2]), "ms": float(f[3])})
    info = {}
    path = folder / "info.txt"
    if path.exists():
        for line in path.read_text().splitlines():
            if " = " in line:
                k, v = line.split(" = ", 1)
                info[k.strip()] = v.strip()
    return rows, info


def frame_path(folder, index):
    return folder / f"frame_{index:04d}.png"


def luminance(rgb):
    rgb = rgb.astype(np.float32)
    return 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]


def load(folder, index, box=None):
    image = Image.open(frame_path(folder, index)).convert("RGB")
    if box is not None:
        x, y, w, h = box
        image = image.crop((x, y, x + w, y + h))
    return np.asarray(image)


def select(rows, folder, frames, rendered):
    rows = [r for r in rows if frame_path(folder, r["index"]).exists()]
    if rendered:
        kept, last = [], None
        for r in rows:
            if last is None or r["rendered"] != last:
                kept.append(r)
            last = r["rendered"]
        rows = kept
    if frames:
        a, _, b = frames.partition(":")
        lo = int(a) if a else 0
        hi = int(b) if b else 1 << 30
        rows = [r for r in rows if lo <= r["index"] < hi]
    return rows


def summary(folder, rows, info):
    print(f"recording {folder.name}: {info.get('width', '?')} x {info.get('height', '?')}, "
          f"ended: {info.get('ended', '?')}")
    for k in ("mod", "C46", "key"):
        if k in info:
            print(f"  {k} = {info[k]}")
    if not rows:
        return
    span = rows[-1]["ms"] - rows[0]["ms"]
    rendered = rows[-1]["rendered"] - rows[0]["rendered"]
    presents = len(rows)
    rate = (presents - 1) / span * 1000.0 if span > 0 else 0.0
    written = sum(1 for r in rows if frame_path(folder, r["index"]).exists())
    print(f"  {presents} presents in {span / 1000.0:.2f} s ({rate:.0f} a second), {written} written; "
          f"{rendered} rendered frames")
    if rendered > 0 and presents > 1:
        per = (presents - 1) / rendered
        if per > 1.5:
            print(f"  {per:.1f} presents a rendered frame: frame generation is on (its generated frames are in "
                  f"the recording; --rendered keeps roughly one a rendered frame)")
    gaps = np.diff([r["ms"] for r in rows])
    if len(gaps):
        print(f"  between presents: {np.median(gaps):.1f} ms typical, {gaps.max():.1f} ms longest")
    skipped = int(info.get("skipped", "0") or 0)
    if skipped:
        print(f"  {skipped} presents skipped while recording (the GPU or the reading behind)")


def flicker(folder, rows):
    """Per pixel: reversals (up then down, or down then up, by REVERSE_LEVEL or more each way) and the mean
    second difference |L(t+1) - 2 L(t) + L(t-1)|, streamed (three frames in memory)."""
    if len(rows) < 3:
        print("  (fewer than 3 frames: no flicker map)")
        return
    first = load(folder, rows[0]["index"])
    prev = luminance(first)
    cur = luminance(load(folder, rows[1]["index"]))
    d_prev = cur - prev
    reversals = np.zeros(prev.shape, np.float32)
    second = np.zeros(prev.shape, np.float32)
    identical = 0
    for r in rows[2:]:
        nxt = luminance(load(folder, r["index"]))
        d = nxt - cur
        if not d.any():
            identical += 1
        reversals += ((d_prev >= REVERSE_LEVEL) & (d <= -REVERSE_LEVEL)) | \
                     ((d_prev <= -REVERSE_LEVEL) & (d >= REVERSE_LEVEL))
        second += np.abs(d - d_prev)
        d_prev, cur = d, nxt
    steps = len(rows) - 2
    reversals /= steps
    second /= steps
    if identical:
        print(f"  {identical} presents identical to the one before")

    # hotspots: 64 x 64 squares by their pixels' reversals (the mean, so a few pixels or many both count)
    h, w = reversals.shape
    bh, bw = h // BLOCK, w // BLOCK
    blocks = reversals[:bh * BLOCK, :bw * BLOCK].reshape(bh, BLOCK, bw, BLOCK).mean(axis=(1, 3))
    blocks_second = second[:bh * BLOCK, :bw * BLOCK].reshape(bh, BLOCK, bw, BLOCK).mean(axis=(1, 3))
    lum0 = luminance(first)
    blocks_lum = lum0[:bh * BLOCK, :bw * BLOCK].reshape(bh, BLOCK, bw, BLOCK).mean(axis=(1, 3))
    order = np.argsort(blocks.ravel())[::-1]
    spots = []
    for k in order:
        if len(spots) == 10 or blocks.ravel()[k] <= 0:
            break
        by, bx = divmod(int(k), bw)
        if any(abs(by - sy) <= 1 and abs(bx - sx) <= 1 for sy, sx in [(s[0], s[1]) for s in spots]):
            continue
        spots.append((by, bx))
    with open(folder / "flicker.tsv", "w", newline="\r\n") as f:
        f.write("spot\tx\ty\twidth\theight\treversing pixels per frame (%)\tmean |second difference|\t"
                "brightness\n")
        for n, (by, bx) in enumerate(spots, 1):
            f.write(f"{n}\t{bx * BLOCK}\t{by * BLOCK}\t{BLOCK}\t{BLOCK}\t{100 * blocks[by, bx]:.3f}\t"
                    f"{blocks_second[by, bx]:.2f}\t{blocks_lum[by, bx]:.0f}\n")
    print(f"  reversing pixels per frame: {100 * reversals.mean():.3f}% of the screen "
          f"(level {REVERSE_LEVEL:g} of 255 each way)")
    for n, (by, bx) in enumerate(spots, 1):
        print(f"    {n:2d}  x {bx * BLOCK:5d}  y {by * BLOCK:5d}  {100 * blocks[by, bx]:6.2f}% of its pixels "
              f"a frame, |2nd diff| {blocks_second[by, bx]:5.1f}, brightness {blocks_lum[by, bx]:3.0f}")

    # the map: reversals (blurred a little so single pixels show) over the first frame darkened
    from matplotlib import colormaps
    score = reversals
    top = np.percentile(score[score > 0], 99.5) if (score > 0).any() else 1.0
    norm = np.clip(score / max(top, 1e-6), 0.0, 1.0)
    small = Image.fromarray((norm * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(3))
    norm = np.asarray(small, np.float32) / 255.0
    colours = colormaps["inferno"](norm)[..., :3]
    alpha = np.clip(norm * 1.5, 0.0, 1.0)[..., None]
    base = first.astype(np.float32) / 255.0 * 0.35
    out = (base * (1 - alpha) + colours * alpha) * 255.0
    image = Image.fromarray(out.clip(0, 255).astype(np.uint8))
    draw = ImageDraw.Draw(image)
    for n, (by, bx) in enumerate(spots, 1):
        x, y = bx * BLOCK, by * BLOCK
        draw.rectangle((x, y, x + BLOCK - 1, y + BLOCK - 1), outline=(80, 200, 255), width=2)
        draw.text((x + 4, y + 4), str(n), fill=(80, 200, 255))
    image.save(folder / "flicker.png")
    print(f"  -> {folder / 'flicker.png'}, {folder / 'flicker.tsv'}")


def region(folder, rows, box, zoom, slow):
    x, y, w, h = box
    crops = [load(folder, r["index"], box) for r in rows]
    if not crops:
        return
    tag = f"region_{x}_{y}"
    # side by side, labelled
    cols = max(1, min(len(crops), 1600 // (w * zoom) or 1))
    rows_n = (len(crops) + cols - 1) // cols
    label = 14
    sheet = Image.new("RGB", (cols * (w * zoom + 4), rows_n * (h * zoom + label + 4)), (24, 24, 24))
    draw = ImageDraw.Draw(sheet)
    big = []
    for i, (c, r) in enumerate(zip(crops, rows)):
        im = Image.fromarray(c).resize((w * zoom, h * zoom), Image.NEAREST)
        big.append(im)
        cx, cy = (i % cols) * (w * zoom + 4), (i // cols) * (h * zoom + label + 4)
        sheet.paste(im, (cx, cy + label))
        draw.text((cx + 2, cy), f"{r['index']} ({r['rendered'] - rows[0]['rendered']})", fill=(220, 220, 220))
    sheet.save(folder / f"{tag}.png")
    # animated, slowed
    gaps = np.diff([r["ms"] for r in rows]).tolist() + [0.0]
    durations = [max(20, int(round(g * slow))) for g in gaps]
    durations[-1] = 600
    big[0].save(folder / f"{tag}.gif", save_all=True, append_images=big[1:], duration=durations, loop=0)
    # brightness frame by frame
    lums = np.stack([luminance(c) for c in crops])
    d = np.diff(lums, axis=0)
    rev = (((d[:-1] >= REVERSE_LEVEL) & (d[1:] <= -REVERSE_LEVEL)) |
           ((d[:-1] <= -REVERSE_LEVEL) & (d[1:] >= REVERSE_LEVEL))).sum(axis=0) if len(d) > 1 else np.zeros((h, w))
    py, px = np.unravel_index(int(np.argmax(rev)), rev.shape)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(10, 3.6), dpi=110)
    t = [r["index"] for r in rows]
    ax.plot(t, lums.reshape(len(crops), -1).mean(axis=1), color="#4c78a8", label="the region's mean")
    ax.plot(t, lums[:, py, px], color="#e45756", linewidth=1,
            label=f"pixel {x + px}, {y + py} ({int(rev[py, px])} reversals)")
    ax.set_xlabel("frame (index)")
    ax.set_ylabel("brightness (0-255)")
    ax.set_title(f"recording {folder.name}: region {x}, {y}, {w} x {h}")
    ax.grid(alpha=0.25)
    ax.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(folder / f"{tag}_curve.png")
    plt.close(fig)
    print(f"  region {x}, {y}, {w} x {h}: {len(crops)} frames -> {folder / (tag + '.png')}, .gif, _curve.png")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("recording", nargs="?", help="its number, or a folder (default: the latest)")
    ap.add_argument("--frames", help="a:b, the frames' indices (b not included)")
    ap.add_argument("--rendered", action="store_true",
                    help="only presents where the sim's rendered frames went up (frame generation)")
    ap.add_argument("--region", help="x,y,w,h in the screen's pixels")
    ap.add_argument("--zoom", type=int, default=0, help="the region's enlargement (default: to about 320 wide)")
    ap.add_argument("--slow", type=float, default=4.0, help="the GIF's slowing (default 4 x)")
    ap.add_argument("--no-map", action="store_true", help="no flicker map")
    a = ap.parse_args()

    folder = find(a.recording)
    rows, info = read_index(folder)
    summary(folder, rows, info)
    rows = select(rows, folder, a.frames, a.rendered)
    if a.frames or a.rendered:
        print(f"  {len(rows)} frames selected")
    if not a.no_map:
        flicker(folder, rows)
    if a.region:
        box = [int(v) for v in a.region.split(",")]
        if len(box) != 4 or box[2] <= 0 or box[3] <= 0:
            sys.exit("--region x,y,w,h")
        zoom = a.zoom or max(1, 320 // box[2])
        region(folder, rows, box, zoom, a.slow)


if __name__ == "__main__":
    main()
