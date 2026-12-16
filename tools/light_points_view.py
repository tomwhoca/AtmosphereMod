"""The sim's light points as captured (patch_dxil.py LIGHT_POINT_REGION, <id>_light_points.bin; a developer build's
vh_billboard_lights and vh_macro_lights, Ctrl+Shift+F11): every light point the sim drew in the captured frame.

    python tools/light_points_view.py 1480            # one capture: its groups of lights, field by field
    python tools/light_points_view.py 1480 1481       # two: which lights are in both (the same record in the sim's
                                                      # buffer), which only in one (is the list cut by the view?)
    python tools/light_points_view.py 1480 --rows 20  # the first records of every group, decoded
    python tools/light_points_view.py 1482 --map lights.png   # the airport's list (48-byte records) from above

A record (LIGHT_POINT_BYTES): the stamp, the slot's count, the light's index in the sim's buffer, the frame, the
shader's kind (the sim's record's size | outputs << 8 | 1 << 16 for vh_macro_lights), the sim's record (12 words),
the first vertex's outputs (12 words, in the order the shader stores them), the light's place after the shader's
first transform (3 floats; captures before 15 Dec: 15 outputs, no place, SV_VertexID for the frame). A capture is
armed for many frames: of each kind the frame with the most records is taken. The groups are by kind: what each word
means is this tool's question, so it prints every word's spread as an integer, as a float and as half floats.
"""

import argparse
import csv
import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402

CAPTURES = ROOT / "build" / "logs" / "captures"
WORDS = P.LIGHT_POINT_BYTES // 4
RAW0, OUT0, PLACE0 = 5, 5 + P.LIGHT_POINT_RAW_WORDS, WORDS - 3
TURN0 = OUT0 + P.LIGHT_POINT_OUT_WORDS  # (nine floats, row by row; captures whose word 4 has LIGHT_POINT_TURN_BIT)


def load(capture: int) -> np.ndarray:
    path = CAPTURES / f"{capture}_light_points.bin"
    if not path.exists():
        raise SystemExit(f"{path}: not there (a developer build's shaders, and a capture taken with them)")
    data = np.fromfile(path, dtype=np.uint32)
    return data.reshape(-1, WORDS)


def output_names(kind: int) -> tuple[str, list[str]]:
    """A shader of this kind (the first in extracted/ with its record size, output count and entry) and its outputs'
    names in the order it stores them."""
    stride, count, macro = kind & 0xFF, (kind >> 8) & 0xFF, bool(kind >> 16 & 1)
    entry = "vh_macro_lights" if macro else "vh_billboard_lights"
    asm = P.Assembler(P.find_dxc().parent)
    for row in csv.DictReader(open(ROOT / "extracted" / "index.csv")):
        if row["entry"] != entry:
            continue
        text = asm.disassemble((ROOT / "extracted" / row["path"]).read_bytes())
        if f"i32 524, i32 {stride} }}" not in text:
            continue
        outs = P.light_point_outputs(text)
        if len(outs) != count:
            continue
        # (the signature's elements by their ids, from the metadata: the comment's table is in the registers' order)
        table = text[text.index("; Output signature:"):]
        known = set(re.findall(r"^; (\w+) +\d+ +[xyzw ]{4} ", table[:table.index("; shader hash")], re.M))
        elements = {int(m[1]): (m[2], int(m[3]), int(m[4])) for m in re.finditer(
            r'^!\d+ = !\{i32 (\d+), !"(\w+)", i8 \d+, i8 \d+, !\d+, i8 \d+, i32 \d+, i8 (\d+), i32 -?\d+, i8 (-?\d+)',
            text, re.M) if m[2] in known}
        result = []
        for sig, _, col, _, _ in outs:
            name, cols, start = elements[sig]
            result.append(name if cols == 1 else f"{name}.{'xyzw'[max(start, 0) + col]}")
        return f"{entry} {Path(row['path']).name.split('.')[0]}", result
    return entry, [f"output {k}" for k in range(count)]


def spread(column: np.ndarray) -> str:
    """One word over a group's lights: how many values, and its range read as an integer, a float, two half floats."""
    distinct = np.unique(column)
    text = f"{len(distinct):6d} values"
    if len(distinct) == 1:
        v = int(distinct[0])
        return text + f"  = {v:#010x} (float {np.uint32(v).view(np.float32):.6g})"
    f = column.view(np.float32)
    ok = np.isfinite(f) & ((np.abs(f) > 1e-12) | (column == 0)) & (np.abs(f) < 1e12)
    text += f"  hex {int(column.min()):#010x}..{int(column.max()):#010x}"
    if ok.all():
        text += f"  float {f.min():.6g} .. {f.max():.6g}"
    lo = (column & 0xFFFF).astype(np.uint16).view(np.float16).astype(np.float32)
    hi = (column >> 16).astype(np.uint16).view(np.float16).astype(np.float32)
    if np.isfinite(lo).all() and np.isfinite(hi).all() and not ok.all():
        text += f"  halves {lo.min():.4g}..{lo.max():.4g}, {hi.min():.4g}..{hi.max():.4g}"
    return text


def groups(records: np.ndarray) -> dict:
    """The records by kind, each light once (a vertex may run more than once), of the kind's fullest frame."""
    result = {}
    for kind in np.unique(records[:, 4]):
        rows = records[records[:, 4] == kind]
        if (rows[:, 3] < 0x10000).all() and len(np.unique(rows[:, 3])) < 64:  # (the frame, not SV_VertexID)
            frames, counts = np.unique(rows[:, 3], return_counts=True)
            rows = rows[rows[:, 3] == frames[np.argmax(counts)]]
        _, first = np.unique(rows[:, RAW0:], axis=0, return_index=True)
        result[int(kind)] = (rows[np.sort(first)], len(rows))
    return result


def show(capture: int, rows_shown: int) -> None:
    records = load(capture)
    print(f"capture {capture}: {len(records)} records, counts {records[:, 1].min()}..{records[:, 1].max()}")
    for kind, (rows, written) in groups(records).items():
        stride, count = kind & 0xFF, (kind >> 8) & 0xFF
        shader, names = output_names(kind)
        print(f"\n{shader}: records of {stride} bytes, {count} outputs; {len(rows)} lights ({written} written), "
              f"indices {rows[:, 2].min()}..{rows[:, 2].max()}, vertices {rows[:, 3].min()}..{rows[:, 3].max()}")
        position = rows[:, RAW0:RAW0 + 3].view(np.float32)
        print(f"  position x {position[:, 0].min():.1f}..{position[:, 0].max():.1f}, y {position[:, 1].min():.1f}.."
              f"{position[:, 1].max():.1f}, z {position[:, 2].min():.1f}..{position[:, 2].max():.1f}")
        for w in range(3, stride // 4):
            print(f"  record +{4 * w:<3d} {spread(rows[:, RAW0 + w])}")
            if 1 < len(np.unique(rows[:, RAW0 + w])) <= 24:
                values, counts = np.unique(rows[:, RAW0 + w], return_counts=True)
                print("              " + ", ".join(f"{int(v):#x} x{c}" for v, c in zip(values, counts)))
        for k, name in enumerate(names[:P.LIGHT_POINT_OUT_WORDS]):
            print(f"  out {name:<22s} {spread(rows[:, OUT0 + k])}")
        place = rows[:, PLACE0:].view(np.float32)
        print(f"  place x {place[:, 0].min():.1f}..{place[:, 0].max():.1f}, y {place[:, 1].min():.1f}.."
              f"{place[:, 1].max():.1f}, z {place[:, 2].min():.1f}..{place[:, 2].max():.1f}")
        for row in rows[:rows_shown]:
            raw = " ".join(f"{int(v):08x}" for v in row[RAW0 + 3:RAW0 + stride // 4])
            p = row[RAW0:RAW0 + 3].view(np.float32)
            outs = " ".join(f"{v:.4g}" for v in row[OUT0:OUT0 + min(count, P.LIGHT_POINT_OUT_WORDS)].view(np.float32))
            print(f"    #{int(row[2])}: ({p[0]:.2f}, {p[1]:.2f}, {p[2]:.2f}) {raw} | {outs}")


def compare(a: int, b: int) -> None:
    ga, gb = groups(load(a)), groups(load(b))
    print(f"captures {a} and {b}: lights with the same record in the sim's buffer")
    for kind in sorted(set(ga) | set(gb)):
        stride = kind & 0xFF
        sets = []
        for g in (ga, gb):
            rows = g[kind][0] if kind in g else np.zeros((0, WORDS), np.uint32)
            sets.append({row[RAW0:RAW0 + stride // 4].tobytes() for row in rows})
        both = len(sets[0] & sets[1])
        print(f"  {output_names(kind)[0]}: {len(sets[0])} in {a}, {len(sets[1])} in {b}, {both} in both, "
              f"{len(sets[0]) - both} only in {a}, {len(sets[1]) - both} only in {b}")


def airport(capture: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The airport's lights (the 48-byte records): their places in a frame of the ground they lie on (east-like,
    north-like and up, metres, the centre at 0; which way is north the data doesn't say), colours (0..1),
    intensities and the records."""
    rows = next(r for kind, (r, _) in groups(load(capture)).items() if kind & 0xFF == 48 and not kind >> 16 & 1)
    place = rows[:, PLACE0:].view(np.float32).astype(np.float64)
    centre = place.mean(0)
    _, _, axes = np.linalg.svd(place - centre, full_matrices=False)  # (the ground's plane: the two widest axes)
    local = (place - centre) @ axes.T
    word = rows[:, RAW0 + 3]
    colour = np.stack([word & 255, word >> 8 & 255, word >> 16 & 255], 1) / 255.0
    return local, colour, rows[:, RAW0 + 4].view(np.float32), rows


def draw_map(capture: int, path: Path, flip: bool, turn: float) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    local, colour, intensity, _ = airport(capture)
    a = np.radians(turn)
    x = local[:, 0] * np.cos(a) - local[:, 1] * np.sin(a)
    y = local[:, 0] * np.sin(a) + local[:, 1] * np.cos(a)
    if flip:
        x = -x
    fig, ax = plt.subplots(figsize=(11, 14), facecolor="#0b0d12")
    ax.set_facecolor("#0b0d12")
    ax.scatter(x, y, s=1.0 + 2.0 * np.log10(intensity / 1.5625 + 1), c=np.clip(colour * 0.85 + 0.15, 0, 1), linewidths=0)
    ax.set_aspect("equal")
    ax.tick_params(colors="#8a93a3", labelsize=8)
    for s in ax.spines.values():
        s.set_color("#333a47")
    ax.set_title(f"Capture {capture}: the airport's {len(x):,} light points as the sim places them (metres)",
                 color="#d8dde6", fontsize=11, loc="left")
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    print(f"{path}: {len(x)} lights, {np.ptp(x):.0f} x {np.ptp(y):.0f} m, off their plane by up to "
          f"{np.abs(local[:, 2]).max():.1f} m")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("captures", type=int, nargs="+")
    ap.add_argument("--rows", type=int, default=0, help="records to print of every group")
    ap.add_argument("--map", type=Path, help="draw the airport's lights from above into this file")
    ap.add_argument("--flip", action="store_true", help="--map: mirrored")
    ap.add_argument("--turn", type=float, default=0.0, help="--map: turned by this many degrees")
    args = ap.parse_args()
    if args.map:
        draw_map(args.captures[0], args.map, args.flip, args.turn)
        return
    if len(args.captures) == 2 and not args.rows:
        compare(*args.captures)
        return
    for capture in args.captures:
        show(capture, args.rows)


if __name__ == "__main__":
    main()
