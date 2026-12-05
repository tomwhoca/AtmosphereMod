"""Check how the installer runs the patcher and finds PowerShell (tools/install.py, tools/patch_dxil.py):

- PowerShell is found by its full path with nothing useful on PATH (issue #20), signature checks work
  with it (also with a ' in the path), and with no PowerShell at all they say "can't check" without an
  exception. The release's own compiler is used then; an earlier download isn't.
- run_jobs returns every result in order, at below normal priority, inherited by child processes
  (dxc). Workers that die as they start, or partway, give a quick switch to one at a time: no restarting
  of workers without end, no waiting for ever (issue #18).
- worker_count: sized to the PC (half its logical cores, at most 4, as its free memory holds), one at a time
  from a run that never finished on (the marker a frozen run leaves behind, then the note that keeps later runs on
  one core) or as asked (--one-core, --workers).
- --renodx: the register space, and only the mod's bindings move with it in the patched shaders (issue #22).

    python tools/test_install_patching.py
"""
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import install  # noqa: E402
import patch_dxil  # noqa: E402

STARTS = os.environ.get("TEST_WORKER_STARTS")
if __name__ == "__mp_main__" and STARTS:  # a worker process: it counts itself, and it may refuse to start
    with open(STARTS, "a") as f:
        f.write("x")
    if os.environ.get("TEST_WORKERS_DIE"):
        raise ImportError("this worker can't start")

failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f": {detail}" if detail and not ok else ""))
    failures += not ok


def add_one(n: int) -> int:
    return n + 1


def die_in_a_worker_at_5(n: int) -> int:
    import multiprocessing
    if n == 5 and multiprocessing.parent_process() is not None:
        os._exit(3)
    return n + 1


def priorities(_: int) -> tuple:
    child = subprocess.run([sys.executable, "-I", "-c", "import ctypes; k = ctypes.WinDLL('kernel32'); k.GetCurrentProcess.restype = ctypes.c_void_p; "
                            "k.GetPriorityClass.argtypes = [ctypes.c_void_p]; print(k.GetPriorityClass(k.GetCurrentProcess()))"], capture_output=True, text=True).stdout.strip()
    return patch_dxil._process_priority(), int(child)


def test_powershell(temp: Path) -> None:
    signed = patch_dxil.find_dxc().parent
    copy = temp / "O'Brien's dxc"
    copy.mkdir()
    for name in install.DXC_FILES:
        shutil.copy2(signed / name, copy / name)
    unsigned = temp / "unsigned"
    unsigned.mkdir()
    for name in install.DXC_FILES:
        (unsigned / name).write_bytes(b"not a program")
    saved = {k: os.environ.get(k) for k in ("PATH", "SystemRoot")}
    try:
        os.environ["PATH"] = str(temp)  # as on the PC of issue #20: PowerShell's folder isn't on PATH
        check("PowerShell found by its full path, PATH of no use", bool(install.powershell()) and Path(install.powershell()).is_absolute() and Path(install.powershell()).exists())
        check("signed compiler: valid", install.signed_by_microsoft(signed) is True)
        check("a ' in the path: valid", install.signed_by_microsoft(copy) is True)
        check("unsigned files: not valid", install.signed_by_microsoft(unsigned) is False)
        os.environ["SystemRoot"] = str(temp / "no such windows")
        check("no PowerShell at all: none found", install.powershell() is None)
        check("no PowerShell at all: 'can't check', no exception", install.signed_by_microsoft(signed) is None)
    finally:
        for k, v in saved.items():
            os.environ[k] = v


def test_find_dxc_without_powershell(temp: Path) -> None:
    own, data = temp / "release", temp / "data"
    for folder in (own / "dxc" / "bin" / "x64", data / "dxc" / "bin" / "x64"):
        folder.mkdir(parents=True)
        for name in install.DXC_FILES:
            (folder / name).write_bytes(b"x")
    real = install.HERE, install.signed_by_microsoft, install.dxc_version, install.download_dxc, os.environ.get("ProgramFiles(x86)")
    os.environ["ProgramFiles(x86)"] = str(temp / "no kits")
    install.signed_by_microsoft = lambda folder: None
    install.dxc_version = lambda dxc: install.DXC_VERSION
    install.download_dxc = lambda d: "downloaded"
    try:
        install.HERE = own
        found = install.find_dxc(data, None, True)
        check("can't check: the release's own compiler is used", found == own / "dxc" / "bin" / "x64" / "dxc.exe", str(found))
        install.HERE = temp / "no release copy"
        found = install.find_dxc(data, None, True)
        check("can't check: an earlier download isn't, it's fetched again (checksum)", found == "downloaded", str(found))
    finally:
        install.HERE, install.signed_by_microsoft, install.dxc_version, install.download_dxc, program_files = real
        os.environ["ProgramFiles(x86)"] = program_files


def test_run_jobs(temp: Path) -> None:
    jobs = list(range(patch_dxil.PARALLEL_MIN_JOBS + 40))
    expected = [n + 1 for n in jobs]
    starts = temp / "starts.txt"
    os.environ["TEST_WORKER_STARTS"] = str(starts)

    def count() -> int:
        return starts.stat().st_size if starts.exists() else 0

    t0 = time.time()
    check("workers: every result, in order", list(patch_dxil.run_jobs(add_one, jobs, 3)) == expected)
    check("workers: no more processes than asked for", count() <= 3, str(count()))
    check("workers and what they start run below normal", set(patch_dxil.run_jobs(priorities, jobs, 2)) == {(patch_dxil.BELOW_NORMAL_PRIORITY_CLASS, patch_dxil.BELOW_NORMAL_PRIORITY_CLASS)})
    before = patch_dxil._process_priority()
    check("one at a time: every result, in order", list(patch_dxil.run_jobs(add_one, jobs, 1)) == expected)
    check("one at a time: below normal while running", set(patch_dxil.run_jobs(lambda n: patch_dxil._process_priority(), jobs, 1)) == {patch_dxil.BELOW_NORMAL_PRIORITY_CLASS})
    check("one at a time: priority back afterwards", patch_dxil._process_priority() == before)

    starts.unlink(missing_ok=True)
    check("a worker dies partway: every result still, in order", list(patch_dxil.run_jobs(die_in_a_worker_at_5, jobs, 2)) == expected)
    check("a worker dies partway: no restarting", count() <= 2, str(count()))

    starts.unlink(missing_ok=True)
    os.environ["TEST_WORKERS_DIE"] = "1"
    t0 = time.time()
    results = list(patch_dxil.run_jobs(add_one, jobs, 4))
    took = time.time() - t0
    del os.environ["TEST_WORKERS_DIE"]
    check("workers can't start: every result, one at a time", results == expected)
    check("workers can't start: noticed quickly", took < 20, f"{took:.1f} s")
    check("workers can't start: no restarting", count() <= 4, f"{count()} started")
    del os.environ["TEST_WORKER_STARTS"]


def test_workers(temp: Path) -> None:
    for cores, expected in ((24, 4), (16, 4), (8, 4), (6, 3), (4, 2), (2, 1), (1, 1)):
        check(f"{cores} logical cores: {expected} worker(s)",
              install.worker_count(None, cpus=cores, free_mb=32000) == expected)
    for free, expected in ((3600, 4), (2600, 2), (2300, 1), (1000, 1)):
        check(f"{free} MB free: {expected} worker(s)", install.worker_count(None, cpus=24, free_mb=free) == expected)
    check("this PC: 1 to 4 workers", 1 <= install.worker_count(None) <= 4, str(install.worker_count(None)))
    check("this PC's free memory is known", (install.free_memory_mb() or 0) > 0, str(install.free_memory_mb()))
    check("since an unfinished run: 1 worker", install.worker_count(None, True, cpus=24, free_mb=32000) == 1)
    check("--workers wins, also after an unfinished run", install.worker_count(6, True) == 6)
    check("--workers 0 counts as 1", install.worker_count(0) == 1)
    source = (ROOT / "tools" / "install.py").read_text(encoding="utf-8")
    check("--one-core: one worker", "given = 1 if args.one_core else args.workers" in source)
    check("the run after an unfinished one leaves the note, and runs go by it",
          "if last_run_unfinished and given is None:\n        note.write_text(" in source.replace("\r\n", "\n")
          and "workers = worker_count(given, note.exists())" in source)
    marker = temp / install.UNFINISHED_MARKER
    with install.unfinished_marker(marker):
        check("marker there while patching", marker.exists())
    check("marker gone after a normal finish", not marker.exists())
    try:
        with install.unfinished_marker(marker):
            raise install.InstallError("reported as usual")
    except install.InstallError:
        pass
    check("marker gone after an error", not marker.exists())
    # a freeze or a power cut: the process just stops
    code = (f"import os, sys; sys.path.insert(0, {str(ROOT / 'tools')!r}); import install; from pathlib import Path\n"
            f"with install.unfinished_marker(Path({str(marker)!r})):\n    os._exit(9)\n")
    subprocess.run([sys.executable, "-c", code], check=False)
    check("a run that stops dead leaves the marker", marker.exists())
    marker.unlink(missing_ok=True)


def test_register_space(temp: Path) -> None:
    ini = "[ADDON]\nRegisterSpace=7\n\n[ATMOSPHEREMOD]\nDataPath=x\nRegisterSpace=51\n\n[OTHER]\nRegisterSpace=9\n"
    check("the space: 50 by default", install.register_space(None, "[ADDON]\nX=1\n") == 50)
    check("the space: --renodx", install.register_space(True, "") == install.RENODX_SPACE == 51)
    check("the space: kept from the last install", install.register_space(None, ini) == 51)
    check("the space: --no-renodx goes back", install.register_space(False, ini) == 50)
    check("the space: only from the mod's section", install.register_space(None, "[ADDON]\nRegisterSpace=7\n") == 50)
    check("the space: nonsense counts as none", install.register_space(None, "[ATMOSPHEREMOD]\nRegisterSpace=x\n") == 50)
    text = install.set_key(ini, "RegisterSpace", "50")
    check("the space: written in the mod's section alone", install.register_space(None, text) == 50 and "[ADDON]\nRegisterSpace=7" in text
          and "[OTHER]\nRegisterSpace=9" in text)

    # the patcher, one variant of each kind of patch: the two differ only in the mod's bindings
    extracted = ROOT / "extracted"
    if not (extracted / "index.csv").exists():
        print("     (no extracted shaders: the patcher isn't checked)")
        return
    dxc = patch_dxil.find_dxc()
    manifest = json.loads((ROOT / "shaders" / "manifest.json").read_text())
    rows = list(csv.DictReader(open(extracted / "index.csv")))
    kinds = {}
    for target in manifest["patches"]:
        kinds.setdefault(target.get("kind", "medium"), target)
    psotest = ROOT / "build" / "lab" / "psotest.exe"
    for kind, target in kinds.items():
        blobs = sorted({extracted / r["path"] for r in rows if r["entry"] == target["entry"]})
        crcs = target.get("crcs", "all")
        for blob in (b for b in blobs if crcs == "all" or b.name.split(".")[0] in crcs):
            job = (blob, kind, target.get("args", {}), True, dxc)
            base, moved = patch_dxil._patch_job((*job, 50))[0], patch_dxil._patch_job((*job, 51))[0]
            if base[1] == "skip":
                continue
            check(f"{kind}: patched in both spaces", base[1] == moved[1] == "ok", f"{base[1]} {moved[1]}: {base[2][:200]}")
            a, b = base[4].splitlines(), moved[4].splitlines()
            diff = [(x, y) for x, y in zip(a, b) if x != y]
            check(f"{kind}: only the mod's bindings move", len(a) == len(b) and diff and
                  all(x.replace("i32 50,", "i32 51,") == y for x, y in diff), f"{len(diff)} lines, e.g. {diff[:1]}")
            if kind == "cloud_gen_capture" and psotest.exists():
                cso = temp / "moved.cso"
                cso.write_bytes(moved[3])
                ok = subprocess.run([str(psotest), "--cs", str(cso), "--space", "51"], capture_output=True).returncode
                bad = subprocess.run([str(psotest), "--cs", str(cso)], capture_output=True).returncode
                check("the moved generator creates on D3D12 in space 51, not in 50", ok == 0 and bad != 0, f"{ok} {bad}")
            break
    patch_dxil.MOD_SPACE = 50


def test_developer_targets(temp: Path) -> None:
    """The installer's patching (patch_all developer=False) leaves the manifest's developer targets out, and a
    target's developer_args (the light list's capture in cs_ApplyLights)."""
    root = temp / "dev"
    (root / "shaders").mkdir(parents=True)
    (root / "extracted").mkdir()
    (root / "shaders" / "manifest.json").write_text(json.dumps({"patches": [
        {"entry": "for_users", "kind": "medium"},
        {"entry": "for_us", "kind": "output_capture", "developer": True},
        {"entry": "both", "kind": "light_list", "args": {"a": 1}, "developer_args": {"capture": True}}]}))
    (root / "extracted" / "index.csv").write_text("entry,path\nfor_users,blobs/0x1.bin\nfor_us,blobs/0x2.bin\n"
                                                  "both,blobs/0x3.bin\n")

    class Results(list):
        def close(self):
            pass

    asked, args = [], []

    def fake_jobs(fn, jobs, workers):
        asked.append([Path(job[0]).name for job in jobs])
        args.append({Path(job[0]).name: job[2] for job in jobs})
        return Results([[("0x0", "skip", "", None, None)]] * len(jobs))  # (_patch_job: a list a job)

    real = patch_dxil.run_jobs
    patch_dxil.run_jobs = fake_jobs
    try:
        patch_dxil.patch_all(root=root, dxc=Path("dxc.exe"), strict=False, developer=False)
        patch_dxil.patch_all(root=root, dxc=Path("dxc.exe"), strict=False)
    finally:
        patch_dxil.run_jobs = real
    check("the installer leaves the developers' targets out", asked[0] == ["0x1.bin", "0x3.bin"], str(asked[0]))
    check("the developers' build keeps them", asked[1] == ["0x1.bin", "0x2.bin", "0x3.bin"], str(asked[1]))
    check("the installer leaves the developers' args out", args[0]["0x3.bin"] == {"a": 1}, str(args[0]))
    check("the developers' build adds them", args[1]["0x3.bin"] == {"a": 1, "capture": True}, str(args[1]))
    manifest = json.loads((ROOT / "shaders" / "manifest.json").read_text(encoding="utf-8"))
    lights = [t for t in manifest["patches"] if t["entry"] == "cs_ApplyLights"]
    check("cs_ApplyLights' capture is the developers' only",
          len(lights) == 1 and not lights[0].get("developer") and lights[0].get("developer_args") == {"capture": True}
          and "capture" not in lights[0].get("args", {}), str(lights))
    check("the installer patches with developer=False",
          "developer=False" in (ROOT / "tools" / "install.py").read_text(encoding="utf-8"))


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder)
        for test, name in ((test_powershell, "ps"), (test_find_dxc_without_powershell, "dxc"), (test_run_jobs, "jobs"), (test_workers, "workers"), (test_register_space, "space"),
                           (test_developer_targets, "developer")):
            (temp / name).mkdir()
            test(temp / name)
    print("All good." if not failures else f"{failures} FAILED")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
