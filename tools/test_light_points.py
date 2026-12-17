"""Check the light points' capture (developers; tools/patch_dxil.py patch_light_points, vh_billboard_lights and
vh_macro_lights):

- every variant in extracted/ is patched and assembled (the validator passes: a vertex shader that writes a buffer);
- the shader's own code is all still there, in its order, and its outputs' stores unchanged: the patch only adds;
- the added part: one atomic count, stores only inside the capture's block, behind the capture's bits and the
  light's first vertex, and the shader declares UAVs at every stage;
- the pixel and compute shaders' flags don't get that bit (finish);
- the add-on's region, record size, slots and bit are the patcher's, inside its buffer;
- the manifest's two targets are the developers' only.

    python tools/test_light_points.py
"""
import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402

failures = 0


COLOUR = re.compile(r"storeOutput\.f32\(i32 5, i32 1, i32 0, i8 [012], ")  # (the airport list's Color r g b)


def check(what: str, ok: bool) -> None:
    global failures
    failures += not ok
    print(("ok   " if ok else "FAIL ") + what)


def code_lines(text: str) -> list[str]:
    """A function's instructions, without comments and blank lines."""
    body = text[text.index("define void @"):]
    body = body[:body.index("\n}")]
    return [re.sub(r"\s*;.*$", "", l).rstrip() for l in body.split("\n")[1:]
            if l.strip() and not l.lstrip().startswith(";")]


def test_variants() -> None:
    asm = P.Assembler(P.find_dxc().parent)
    rows = [r for r in csv.DictReader(open(ROOT / "extracted" / "index.csv"))
            if r["entry"] in ("vh_billboard_lights", "vh_macro_lights")]
    check(f"{len(rows)} variants in extracted/ (10 expected)", len(rows) == 10)
    for row in rows:
        name = f"{row['entry']} {Path(row['path']).name.split('.')[0]}"
        text = asm.disassemble((ROOT / "extracted" / row["path"]).read_bytes())
        try:
            ir, note = P.patch_light_points(text)
            code = asm.assemble(ir)
        except Exception as e:  # noqa: BLE001
            check(f"{name}: patched and assembled ({str(e)[:200]})", False)
            continue
        back = asm.disassemble(code)
        stock, new = code_lines(text), code_lines(ir)
        widened_colour = "the quads widened" in note
        if "the quads widened" in note:
            # (the airport list's: the radius goes through the aureole's block, tools/test_light_aureole.py's; its phi
            # is renamed, the join takes its name and the block's place in the later phis)
            r = re.search(r"^  (%\d+) = phi float \[ %mod\.au\.wide, %mod\.au\.go \], \[ %mod\.au\.r0, (%\d+) \]$", ir, re.M)
            check(f"{name}: the widened quad's join", bool(r))
            if r:
                new = [l.replace("  %mod.au.r0 = phi", f"  {r[1]} = phi") if l.startswith("  %mod.au.r0 = phi") else
                       l.replace(", %mod.au.join ]", f", {r[2]} ]") if " = phi " in l and "%mod.au." not in l.split(" = ")[0]
                       else l for l in new if l != r[0]]
                # (and the colour's three outputs go through the lights' level, LIGHT_LEVEL: the sim's values there)
                was = dict(m.groups() for l in new for m in [re.fullmatch(
                    r"  (%mod\.au\.oc[012]) = fmul fast float (%\d+), %mod\.au\.lv", l)] if m)
                check(f"{name}: the colour's three outputs through the level", len(was) == 3)
                new = [re.sub(r"float (%mod\.au\.oc[012])\)", lambda m: f"float {was[m[1]]})", l) for l in new
                       if not l.startswith("  %mod.au.oc")]
        k = 0
        for line in new:
            if k < len(stock) and line == stock[k]:
                k += 1
        # (the return moves to the capture's end block: everything else in its order)
        check(f"{name}: the shader's own {len(stock)} lines are all there, in order", k == len(stock))
        added = [l for l in new if "%mod.pt." in l or l.startswith("mod.pt.")]
        airport = "mod.pt.j:" in new  # (the airport list's variants: the add-on's read, the glow map's anchor)
        check(f"{name}: the airport list's shaders, and only they, have the anchor",
              airport == (f"{P.LIGHT_AIRPORT_STRIDE} bytes" in note and "macro" not in note))
        lamp = f"{P.LIGHT_LAMP_STRIDE} bytes" in note and "macro" in note  # (the lamps: the read, no anchor)
        check(f"{name}: the lamps' shaders say they write on the read", lamp == ("also on the read" in note))
        after = "mod.pt.j" if airport else "mod.pt.end"
        dump = new[new.index("mod.pt.dump:"):new.index(after + ":")]
        stores = [l for l in new if "rawBufferStore" in l or "atomicBinOp" in l or "textureStore" in l]
        check(f"{name}: one count, {P.LIGHT_POINT_BYTES // 16} stores, all in the capture's block{' but the anchor' if airport else ''}",
              sum("atomicBinOp" in l for l in dump) == 1 and sum("rawBufferStore" in l for l in dump) == 8
              and sum(l in dump for l in stores) == 9 and len(stores) == 9 + airport)
        guard = [l for l in added if l.lstrip().startswith(f"br i1 %mod.pt.go, label %mod.pt.dump, label %{after}")]
        go = ("  %mod.pt.go = and i1 %mod.pt.any, %mod.pt.v0" in new and "  %mod.pt.any = or i1 %mod.pt.on, %mod.pt.rd" in new
              and f"  %mod.pt.rb = and i32 %mod.pt.flags, {64 | P.LIGHT_READ_BIT}" in new
              and f"  %mod.pt.rd = icmp eq i32 %mod.pt.rb, {64 | P.LIGHT_READ_BIT}" in new) if airport or lamp else (
                  "  %mod.pt.go = and i1 %mod.pt.on, %mod.pt.v0" in new)
        check(f"{name}: behind bits {P.LIGHT_POINT_BITS}{' or the read bit' if airport or lamp else ''} and the light's first vertex",
              len(guard) == 1 and f"  %mod.pt.b = and i32 %mod.pt.flags, {P.LIGHT_POINT_BITS}" in new
              and f"  %mod.pt.on = icmp eq i32 %mod.pt.b, {P.LIGHT_POINT_BITS}" in new
              and "  %mod.pt.v0 = icmp eq i32 %mod.pt.v3, 0" in new and go
              and any(re.fullmatch(rf"  %mod\.pt\.v3 = and i32 {P.V}, 3", l) for l in new))
        if airport:
            an = new[new.index("mod.pt.an:"):new.index("mod.pt.as:")]
            st = new[new.index("mod.pt.as:"):new.index("mod.pt.end:")]
            bits = 64 | P.GROUND_GLOW_BIT
            check(f"{name}: the anchor: behind the glow's bit and the first vertex; the key's four words against the "
                  "record's position and 0; one store of four words at LIGHT_ANCHOR, its place and serial << 16 | frame",
                  f"  %mod.pt.gb = and i32 %mod.pt.flags, {bits}" in new and f"  %mod.pt.gq = icmp eq i32 %mod.pt.gb, {bits}" in new
                  and "  %mod.pt.ag = and i1 %mod.pt.gq, %mod.pt.v0" in new
                  and "  br i1 %mod.pt.ag, label %mod.pt.an, label %mod.pt.end" in new
                  and sum(f"i32 {P.GLOW_REGION + 16}, i32 undef, i8 15, i32 4)" in l for l in an) == 1
                  and sum(bool(re.fullmatch(r"  %mod\.pa\.e\d = icmp eq i32 %mod\.pa\.k\d, (%mod\.pa\.c\d|0)", l)) for l in an) == 4 and "%mod.pa.t0" not in new
                  and "  br i1 %mod.pa.is, label %mod.pt.as, label %mod.pt.end" in an
                  and not any("Store" in l for l in an)
                  and sum("rawBufferStore" in l for l in st) == 1
                  and any(f"%mod.pa.u, i32 {P.LIGHT_ANCHOR}, i32 undef, i32 %mod.pa.p0, i32 %mod.pa.p1, i32 %mod.pa.p2, "
                          "i32 %mod.pa.mark, i8 15, i32 4)" in l for l in st)
                  and "  %mod.pa.mark = or i32 %mod.pa.s16, %mod.pa.f16" in st and "  %mod.pa.s16 = shl i32 %mod.pa.serial, 16" in st
                  and "  %mod.pa.f16 = lshr i32 %mod.pt.flags, 16" in st
                  and P.LIGHT_ANCHOR + 16 <= P.LIGHT_POINT_REGION + P.LIGHT_POINT_BYTES and P.LIGHT_ANCHOR >= P.LIGHT_POINT_REGION + 8)
        check(f"{name}: within the region ({P.LIGHT_POINT_SLOTS} slots after the header's)",
              f"  %mod.pt.s = urem i32 %mod.pt.slot, {P.LIGHT_POINT_SLOTS}" in new and "  %mod.pt.s1 = add i32 %mod.pt.s, 1" in new
              and f"  %mod.pt.a0 = mul i32 %mod.pt.s1, {P.LIGHT_POINT_BYTES}" in new
              and f"  %mod.pt.a = add i32 %mod.pt.a0, {P.LIGHT_POINT_REGION}" in new
              and all(re.search(r"Handle %mod\.pt\.u, i32 %mod\.pt\.w\d+, ", l) for l in dump if "rawBufferStore" in l))
        place = [re.fullmatch(rf"  %mod\.pt\.p{k} = bitcast float ({P.V}) to i32", l) for k in range(3) for l in dump
                 if l.startswith(f"  %mod.pt.p{k} = ")]
        check(f"{name}: the light's place, three of the shader's sums (the validator: they dominate), in the record's last words",
              len(place) == 3 and all(place) and len({m[1] for m in place}) == 3
              and all(any(l.startswith(f"  {m[1]} = fadd fast float ") for l in stock) for m in place)
              and re.search(r"i32 %mod\.pt\.t8, i32 %mod\.pt\.p0, i32 %mod\.pt\.p1, i32 %mod\.pt\.p2, i8 15", dump[-2]) is not None)
        turn = [m[1] for k in range(9) for l in dump
                for m in [re.fullmatch(rf"  %mod\.pt\.t{k} = bitcast float ({P.V}) to i32", l)] if m]
        check(f"{name}: the object's turn, nine different values the shader multiplies the position by",
              len(turn) == 9 and len(set(turn)) == 9
              and all(any(re.search(rf"(fmul fast float|tertiary\.f32\(i32 46,).*{re.escape(v)}\b", l) for l in stock)
                      for v in turn))
        check(f"{name}: declares UAVs at every stage, outputs as the sim's",
              "UAVs at every shader stage" in back
              and [l for l in code_lines(back) if "storeOutput" in l and not (widened_colour and COLOUR.search(l))]
              == [l for l in stock if "storeOutput" in l and not (widened_colour and COLOUR.search(l))]
              and (not widened_colour or sum(bool(COLOUR.search(l)) for l in code_lines(back)) == 3))


def test_flags() -> None:
    def flags(text: str) -> int:
        return int(re.search(r"!\{i32 0, i64 (\d+)", text)[1])
    asm = P.Assembler(P.find_dxc().parent)
    row = next(r for r in csv.DictReader(open(ROOT / "extracted" / "index.csv")) if r["entry"] == "cs_ApplyLights")
    text = asm.disassemble((ROOT / "extracted" / row["path"]).read_bytes())
    ir, _ = P.patch_light_list(text)
    check("a compute shader's flags: no UAVs-at-every-stage bit from the patcher",
          flags(ir) & 0x10000 == flags(text) & 0x10000)


def test_addon() -> None:
    cpp = (ROOT / "addon" / "src" / "atmosphere_mod.cpp").read_text(encoding="utf-8")
    m = re.search(r"kLightPointRegion = (0x[0-9A-Fa-f]+), kLightPointBytes = (\d+), kLightPointSlots = (\d+);", cpp)
    check("the add-on's region, record and slots",
          bool(m) and (int(m[1], 16), int(m[2]), int(m[3])) == (P.LIGHT_POINT_REGION, P.LIGHT_POINT_BYTES, P.LIGHT_POINT_SLOTS))
    size = re.search(r"kDebugBufferSize = (\d+) \* 1024 \* 1024;", cpp)
    check("inside the add-on's buffer, after the lamps' cache's megabytes",
          bool(size) and P.LIGHT_POINT_REGION + (P.LIGHT_POINT_SLOTS + 1) * P.LIGHT_POINT_BYTES <= int(size[1]) << 20
          and P.LIGHT_POINT_REGION >= 24 << 20 > P.LAMP_CACHE_REGION)
    bit = re.search(r"kLightPointsBit = 1u << (\d+);", cpp)
    check("the add-on's bit, set with the buffer bound",
          bool(bit) and P.LIGHT_POINT_BITS == 1 | 64 | 1 << int(bit[1])
          and "p.debug_capture |= 64 | kLightPointsBit |" in cpp)
    check("the record's words", 5 + P.LIGHT_POINT_RAW_WORDS + P.LIGHT_POINT_OUT_WORDS + P.LIGHT_POINT_TURN_WORDS + 3
          == P.LIGHT_POINT_BYTES // 4)


def test_manifest() -> None:
    manifest = json.loads((ROOT / "shaders" / "manifest.json").read_text(encoding="utf-8"))
    targets = [t for t in manifest["patches"] if t.get("kind") == "light_points"]
    airport = ["0xc4f62a43", "0x3c3e6091"]
    own = [t for t in targets if not t.get("developer")]
    dev = [t for t in targets if t.get("developer")]
    check("the manifest's targets: the airport list's two variants and vh_macro_lights (the lamps) in the release, "
          "whole; vh_billboard_lights' other variants the developers' only",
          sorted((t["entry"], str(t.get("crcs"))) for t in own)
          == [("vh_billboard_lights", str(airport)), ("vh_macro_lights", "all")]
          and not any("args" in t or "developer_args" in t for t in own)
          and len(dev) == 1 and dev[0]["entry"] == "vh_billboard_lights" and dev[0].get("crcs") == "all"
          and dev[0].get("except_crcs") == airport)


def main() -> None:
    test_variants()
    test_flags()
    test_addon()
    test_manifest()
    print("All good." if not failures else f"{failures} FAILED")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
