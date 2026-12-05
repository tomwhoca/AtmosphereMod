"""Compile replacement shaders listed in shaders/manifest.json.

Each target is written to build/shaders/<crc32>.cso, named after the stock
shader it replaces; the add-on loads replacements by that name. The private
shaders/replicas.json (the developer's HLSL replicas of patched passes, for
atmolab) goes to build/replicas instead. Also writes
build/shader_names.tsv (crc32 -> entry) so the add-on can name what it logs,
and copies shaders/tunables.ini to build/ for the add-on to read (made from
shaders/tunables.defaults.ini, the shipping defaults, if missing), and the
defaults to build/presets/Default.ini (the EFB app's Default preset). Then runs
tools/patch_dxil.py for the stock shaders we patch instead of replace, and
deletes the shaders in build/shaders this build didn't make (remove_stale).

    python tools/build_shaders.py            # build all
    python tools/build_shaders.py --compare  # also diff the hook-free variant
                                             # against the stock DXIL
"""

import argparse
import csv
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from disasm import find_dxc

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "shaders" / "src"
OUT = ROOT / "build" / "shaders"
COMPARE_OUT = ROOT / "build" / "compare"
REPLICAS = ROOT / "build" / "replicas"


def compile_target(dxc: Path, shader: dict, target: dict, out: Path, extra_defines=()) -> Path:
    cmd = [str(dxc), "-nologo", "-T", shader["profile"], "-E", shader["entry"],
           "-O3", "-Qstrip_debug", "-Qstrip_reflect", *shader.get("options", []), "-I", str(SRC),
           "-Fo", str(out), str(SRC / shader["source"])]
    for d in [*target.get("defines", []), *extra_defines]:
        cmd += ["-D", d]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode:
        sys.exit(f"{shader['source']} -> {out.name} failed:\n{res.stderr}")
    if res.stderr.strip():
        print(res.stderr.strip())
    return out


def write_names() -> None:
    rows = csv.DictReader(open(ROOT / "extracted" / "index.csv"))
    lines = sorted({f"{r['crc32']}\t{r['entry']}" for r in rows})
    (ROOT / "build" / "shader_names.tsv").write_text("\n".join(lines) + "\n")


def remove_stale(since: float) -> list[Path]:
    """Delete the shaders in build/shaders (and the cloud renderer's set folders in it: sides/, lights/, full/) that
    this build didn't write (older than since): variants the patches now leave alone, removed targets, sources missing
    from this copy. The add-on loads whatever is there as a replacement, so an old file would keep an old patch
    running (as 211 ph_base variants from 2 Nov did until 24 Nov). The installer starts from an empty folder anyway.
    Only after a build without failures."""
    sets = [OUT / d for d in ("sides", "lights", "full")]
    stale = [p for d in (OUT, *sets) if d.exists() for p in d.glob("*.cso") if p.stat().st_mtime < since]
    for p in stale:
        p.unlink()
    return stale


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--compare", action="store_true",
                    help="diff each hook-free variant against the stock shader's DXIL")
    args = ap.parse_args()

    start = time.time() - 2  # (every output this build makes is written after this; slack for the clock's rounding)
    OUT.mkdir(parents=True, exist_ok=True)
    write_names()
    tunables = ROOT / "shaders" / "tunables.ini"  # (your own; private)
    if not tunables.exists():
        shutil.copy2(ROOT / "shaders" / "tunables.defaults.ini", tunables)
    shutil.copy2(tunables, ROOT / "build" / "tunables.ini")
    # the EFB app's Default preset, as the installer writes it (install.py)
    (ROOT / "build" / "presets").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "shaders" / "tunables.defaults.ini", ROOT / "build" / "presets" / "Default.ini")
    dxc = find_dxc()
    manifest = json.loads((ROOT / "shaders" / "manifest.json").read_text())
    jobs = [(shader, OUT) for shader in manifest["shaders"]]
    # the developer's HLSL replicas of patched passes, for atmolab (ATMOLAB_OURS=build/replicas)
    replicas = ROOT / "shaders" / "replicas.json"
    if replicas.exists():
        REPLICAS.mkdir(parents=True, exist_ok=True)
        jobs += [(shader, REPLICAS) for shader in json.loads(replicas.read_text())["shaders"]]
    for shader, out_dir in jobs:
        if not (SRC / shader["source"]).exists():  # (private sources aren't in public copies)
            print(f"skipped {shader['source']}: not in this copy, the stock shader stays")
            continue
        for target in shader["targets"]:
            out = compile_target(dxc, shader, target, out_dir / f"{target['crc32']}.cso")
            print(f"built {out.relative_to(ROOT)}  <- {shader['source']}")
            if args.compare:
                from compare_dxil import compare
                COMPARE_OUT.mkdir(parents=True, exist_ok=True)
                plain = compile_target(dxc, shader, target, COMPARE_OUT / f"{target['crc32']}.cso",
                                       ["MOD_HOOKS=0"])
                compare(dxc, plain, target["crc32"], shader["entry"])

    # Stock shaders we patch rather than replace (manifest "patches").
    from patch_dxil import patch_all
    if failures := patch_all():
        sys.exit(f"{failures} patch target(s) failed")
    stale = remove_stale(start)
    print(f"removed {len(stale)} stale shader(s) this build didn't make" if stale else "no stale shaders")


if __name__ == "__main__":
    main()
