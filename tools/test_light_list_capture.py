"""Check the light list's capture (patch_dxil.patch_light_list with capture, developers only): in every cs_ApplyLights
variant, on capture each thread with x < LIGHT_LIST_ROW copies register y * LIGHT_LIST_ROW + x of the light list
(while it's one of them) to LIGHT_LIST_REGION + 256 + 16 times it, and nothing without the capture's bits; the
add-on's region and size agree with patch_dxil's.

    python tools/test_light_list_capture.py
"""

import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import patch_dxil as P  # noqa: E402
from test_medium_patch import Evaluator  # noqa: E402

DISASM = ROOT / "extracted" / "disasm" / "cs_ApplyLights"


def mod_params(bits: int) -> np.ndarray:
    """ModParams (b0 space50): register 0 .x the DebugCapture flags (as float bits), .y the stamp."""
    m = np.zeros((4, 4), np.float32)
    m[0, 0] = np.array([bits], np.uint32).view(np.float32)[0]
    m[0, 1] = np.array([77], np.uint32).view(np.float32)[0]
    return m


def check_variant(name: str, text: str) -> list[str]:
    failures = []
    patched, _ = P.patch_light_list(text, capture=True)
    tid = {int(c): n for n, c in re.findall(r"^\s+(%[\w.]+) = call i32 @dx\.op\.threadId\.i32\(i32 93, i32 ([01])\)",
                                             text, re.M)}
    x = np.array([0, 1, 5, 1023, 1024, 1500, 0, 900, 960, 961, 0], np.int64)
    y = np.array([0, 0, 0, 0, 0, 0, 3, 3, 3, 3, 4], np.int64)
    k = y * P.LIGHT_LIST_ROW + x
    want_go = (x < P.LIGHT_LIST_ROW) & (k < P.LIGHT_LIST_REGS)
    for bits, armed in ((P.LIGHT_LIST_BITS, True), (1, False), (P.LIGHT_LIST_BITS | 16, True), (0, False)):
        ev = Evaluator(patched, {"b0 space50": mod_params(bits)}, {tid[0]: x, tid[1]: y})
        go = np.asarray(ev("%mod.ll.go"), bool)
        if not np.array_equal(go, want_go & armed):
            failures.append(f"{name} bits {bits}: copies at {np.flatnonzero(go)}, want {np.flatnonzero(want_go & armed)}")
        if armed:
            got_k = np.asarray(ev("%mod.ll.k"), np.int64)
            got_a = np.asarray(ev("%mod.ll.a"), np.int64)
            if not np.array_equal(got_k[want_go], k[want_go]):
                failures.append(f"{name}: registers {got_k[want_go]}, want {k[want_go]}")
            if not np.array_equal(got_a[want_go], P.LIGHT_LIST_REGION + 256 + 16 * k[want_go]):
                failures.append(f"{name}: addresses off")
    if not re.search(rf"cbufferLoadLegacy\.f32\(i32 59, %dx\.types\.Handle \S+, i32 {P.LIGHT_LIST_REGS - 1}\)", patched):
        failures.append(f"{name}: the header doesn't read the count's register")
    return failures


def check_addon() -> list[str]:
    cpp = (ROOT / "addon" / "src" / "atmosphere_mod.cpp").read_text(encoding="utf-8")
    m = re.search(r"kLightListRegion = (0x[0-9A-Fa-f]+), kLightListBytes = 256 \+ (\d+);", cpp)
    if not m:
        return ["the add-on's light list constants not found"]
    out = []
    if int(m[1], 16) != P.LIGHT_LIST_REGION:
        out.append(f"the add-on's region {m[1]}, patch_dxil's {P.LIGHT_LIST_REGION:#x}")
    if 256 + int(m[2]) != P.LIGHT_LIST_BYTES:
        out.append(f"the add-on's size {256 + int(m[2])}, patch_dxil's {P.LIGHT_LIST_BYTES}")
    return out


def main() -> int:
    files = sorted(DISASM.glob("0x*.asm"))
    if not files:
        print(f"no stock shaders in {DISASM}")
        return 1
    failures = check_addon()
    for f in files:
        failures += check_variant(f.name.split(".")[0], f.read_text(encoding="utf-8", errors="replace"))
    for line in failures[:20]:
        print("FAIL", line)
    print(f"{len(files)} cs_ApplyLights variants and the add-on: {'all pass' if not failures else f'{len(failures)} failures'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
