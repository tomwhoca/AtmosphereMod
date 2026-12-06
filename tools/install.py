"""AtmosphereMod installer: patches your own copy of MSFS 2024's shaders and installs the mod.

Run "Install AtmosphereMod.cmd" from the release folder (it starts this with
the bundled or the system Python), or:

    python install.py [--sim DIR] [--community DIR] [--data DIR] [--dxc DIR] [--one-core] [--yes]
    python install.py --uninstall

What it does, with the sim closed:
1. finds MSFS 2024 (MS Store / Xbox app or Steam), ReShade next to it (its own
   dxgi.dll, or ReShade64.dll loaded by another program such as OptiShade),
   and the Community folder; it asks for the sim's or the
   Community folder if it can't find them;
2. finds Microsoft's DirectX Shader Compiler (the release's own copy in its
   dxc folder, else the Windows SDK's, else a copy it downloads once from Microsoft's
   GitHub release, after asking);
3. extracts the sim's shaders from its own shader pack into a work folder and
   patches them there (patch_dxil.py), on up to 4 cores (one from a run that
   never finished on, or with --one-core); targets the patcher doesn't recognise
   (after a sim update) are skipped and stay stock;
4. puts the patched shaders and tunables.ini into the data
   folder (%LOCALAPPDATA%\\AtmosphereMod by default; an existing tunables.ini is
   kept, settings new in this version are added to it);
5. installs the add-on next to ReShade, the EFB app into the Community folder
   and the [ATMOSPHEREMOD] settings into ReShade.ini (backed up first);
6. deletes the work folder.

The game's own files are never changed: the add-on swaps shaders in memory.
Run it again after every sim update. The release contains none of the game's
files; the patched shaders are made here, from this PC's installation.
"""

import argparse
import contextlib
import csv
import ctypes
import hashlib
import json
import locale
import os
import platform
import re
import shutil
import stat
import string
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

VERSION_FILE = HERE / "VERSION"
EXE = "FlightSimulator2024.exe"
MS_STORE_LIBRARY = "XboxGames"  # the Xbox app's default game folder on each drive
MS_STORE_FOLDER = Path("Microsoft Flight Simulator 2024") / "Content"  # in it
STEAM_FOLDER = Path("steamapps") / "common" / "Microsoft Flight Simulator 2024"
ADDON = "AtmosphereMod.addon64"
EFB = "atmospheremod-weather"
SECTION = "ATMOSPHEREMOD"
ISSUES = "https://github.com/tomwhoca/AtmosphereMod/issues"
BACKUP = "ReShade.ini.atmospheremod.bak"
# The register space of the mod's root parameters, in the add-on and the patched shaders alike. The RenoDX HDR mod for
# MSFS 2024 adds its own to the same root signature in space 50, and with the mod's already there its replacements fail
# (GitHub issue 22), so --renodx moves the mod's. Nothing else needs it.
DEFAULT_SPACE, RENODX_SPACE = 50, 51
RESHADE_LIBRARY = "ReShade64.dll"  # ReShade loaded by another program (OptiShade)
# What the standard ReShade build logs when it skips an add-on: in that build's DLL, not in the build with
# full add-on support (checked on 6.8.0), so it tells them apart before the sim has run.
LIMITED_RESHADE = b"only limited add-on functionality"
# Microsoft's DirectX Shader Compiler release the patcher was written against
# (the Windows SDK 10.0.26100's dxc is the same version). The disassembly's
# text format can change between versions, so this one is pinned.
DXC_VERSION = "1.8.2502"
DXC_URL = ("https://github.com/microsoft/DirectXShaderCompiler/releases/download/"
           "v1.8.2502/dxc_2025_02_20.zip")
DXC_SIZE = 26346851
# GitHub publishes no checksum: this one is from a download whose dxc.exe,
# dxcompiler.dll and dxil.dll carried valid Microsoft Corporation signatures
# (2026-10-23, build 1.8.2502.8). The installer checks both.
DXC_SHA256 = "70b1913a1bfce4a3e1a5311d16246f4ecdf3a3e613abec8aa529e57668426f85"
DXC_FILES = ("dxc.exe", "dxcompiler.dll", "dxil.dll")
MAX_PATCH_WORKERS = 4
WORKER_MEMORY_MB = 250  # (a patching process's peak, with room: about 184 MB measured, 5 Dec 2026)
UNFINISHED_MARKER = "patching.unfinished"
ONE_CORE_NOTE = "patch on one core.txt"  # (left by a run after one that never finished: later runs use one core too)


DISCLAIMER = """\
AtmosphereMod is unofficial and experimental, provided as is, without any
warranty. It has been tested on a single PC: on other hardware or drivers it
may not work, may show graphical errors, may crash the sim or may cost
performance. You install and use it at your own risk (README.md, "Disclaimer").
It changes none of the game's files; Ctrl+Shift+F9 switches back to stock at
once, and "Uninstall AtmosphereMod.cmd" removes it."""


class InstallError(Exception):
    pass


def say(text: str = "") -> None:
    print(text, flush=True)


def ask(question: str, yes: bool, default: bool = True) -> bool:
    if yes:
        return True
    try:
        answer = input(f"{question} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes", "j", "ja") or (default and answer == "")


def version() -> str:
    return VERSION_FILE.read_text().strip() if VERSION_FILE.exists() else "dev"


def sim_running() -> bool:
    # (tasklist answers in the system's language and console code page: compare bytes, the exe name is ASCII)
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {EXE}", "/NH"], capture_output=True).stdout
    except OSError:  # (no tasklist: not Windows, issue #36)
        return False
    return EXE.lower().encode() in out.lower()


def read_config(path: Path) -> str:
    """A text file the sim, Steam or ReShade wrote: UTF-8, else the system's code page."""
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("mbcs", errors="replace")


# ---------------------------------------------------------------- finding things

def steam_libraries() -> list[Path]:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam = Path(winreg.QueryValueEx(key, "SteamPath")[0])
    except OSError:
        return []
    libs = [steam]
    vdf = steam / "steamapps" / "libraryfolders.vdf"
    if vdf.exists():
        for m in re.finditer(r'"path"\s+"([^"]+)"', read_config(vdf)):
            libs.append(Path(m[1].replace("\\\\", "\\")))
    return libs


def local_drive_letters() -> list[str]:
    """Fixed/removable/CD/RAM volumes only. os.path.exists on a disconnected
    mapped network drive (DRIVE_REMOTE) can block for tens of seconds per
    letter while Windows tries the share — that looked like a frozen installer."""
    try:
        import ctypes
        get_type = ctypes.windll.kernel32.GetDriveTypeW
    except (AttributeError, OSError):
        return list(string.ascii_uppercase)
    # DRIVE_REMOVABLE=2, FIXED=3, CDROM=5, RAMDISK=6; skip UNKNOWN/NO_ROOT/REMOTE
    return [d for d in string.ascii_uppercase if get_type(f"{d}:\\") in (2, 3, 5, 6)]


def xbox_libraries() -> list[Path]:
    """The MS Store / Xbox app's game folders: <drive>:\\XboxGames, or the
    folder chosen in the Xbox app, which each drive's .GamingRoot names (an
    "RGBX" header, a count, then null-terminated UTF-16 paths relative to the
    drive)."""
    libs = []
    for d in local_drive_letters():
        root = Path(f"{d}:\\")
        if not os.path.exists(root):
            continue
        libs.append(root / MS_STORE_LIBRARY)
        try:
            raw = (root / ".GamingRoot").read_bytes()
        except OSError:
            continue
        if raw[:4] == b"RGBX":
            for name in raw[8:].decode("utf-16-le", errors="ignore").split("\0"):
                if name.strip(" \\"):
                    libs.append(root / name.strip(" \\"))
    return list(dict.fromkeys(libs))


def find_sims() -> list[Path]:
    """Folders holding FlightSimulator2024.exe: in the MS Store / Xbox app's
    game folders (...\\Microsoft Flight Simulator 2024\\Content) and Steam's
    libraries (steamapps\\common\\Microsoft Flight Simulator 2024), also under
    another game folder name."""
    found = []
    for lib in xbox_libraries():
        found += [p for p in (lib / MS_STORE_FOLDER, *lib.glob("*/Content")) if (p / EXE).exists()]
    for lib in steam_libraries():
        found += [p for p in (lib / STEAM_FOLDER, *(lib / "steamapps" / "common").glob("*")) if (p / EXE).exists()]
    return list(dict.fromkeys(found))


def sim_folder(path: Path) -> Path | None:
    """The folder with FlightSimulator2024.exe for a path a user gives: that
    folder, the exe itself, or the game folder above Content."""
    if path.name.lower() == EXE.lower() and path.is_file():
        return path.parent
    for p in (path, path / "Content"):
        if (p / EXE).is_file():
            return p
    return None


def ask_sim_folder(yes: bool) -> Path | None:
    """Ask for the sim's folder until it holds FlightSimulator2024.exe; None
    when cancelled (empty answer) or not interactive."""
    if yes:
        return None
    say("MSFS 2024 wasn't found automatically. Enter the folder with FlightSimulator2024.exe")
    say("(where you installed ReShade), for example:")
    say(r"  D:\XboxGames\Microsoft Flight Simulator 2024\Content           (MS Store / Xbox app)")
    say(r"  C:\Program Files (x86)\Steam\steamapps\common\Microsoft Flight Simulator 2024   (Steam)")
    say("You can also drag FlightSimulator2024.exe into this window. Press Enter alone to cancel.")
    while True:
        try:
            answer = input("Folder: ").strip().strip('"').strip()
        except EOFError:
            return None
        if not answer:
            return None
        path = Path(os.path.expandvars(answer))
        found = sim_folder(path)
        if found:
            say()
            return found
        say(f"No {EXE} in {path}. Try again, or press Enter to cancel.")


def find_pak(where: Path) -> Path:
    """The shader pack: a file, or the newest SHADERSPAK in a folder or its Shaders folder."""
    if where.is_file():
        return where
    paks = sorted([*where.glob("SHADERSPAK.*.SM6.PC.PAK"), *(where / "Shaders").glob("SHADERSPAK.*.SM6.PC.PAK")],
                  key=lambda f: f.stat().st_mtime)
    if not paks:
        raise InstallError(f"no shader pack (Shaders\\SHADERSPAK.*.SM6.PC.PAK) in {where}")
    return paks[-1]


def product_name(dll: Path) -> str | None:
    """The product name in a DLL's version resource, or None."""
    try:
        import ctypes
        from ctypes import wintypes
        ver = ctypes.WinDLL("version")
        ver.GetFileVersionInfoSizeW.argtypes = (wintypes.LPCWSTR, wintypes.LPDWORD)
        ver.GetFileVersionInfoW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID)
        ver.VerQueryValueW.argtypes = (wintypes.LPCVOID, wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID),
                                       ctypes.POINTER(wintypes.UINT))
        size = ver.GetFileVersionInfoSizeW(str(dll), None)
        info = ctypes.create_string_buffer(size)
        if not size or not ver.GetFileVersionInfoW(str(dll), 0, size, info):
            return None
        value, length = wintypes.LPVOID(), wintypes.UINT()
        if not ver.VerQueryValueW(info, r"\VarFileInfo\Translation", ctypes.byref(value), ctypes.byref(length)) \
                or length.value < 4:
            return None
        lang, codepage = ctypes.cast(value, ctypes.POINTER(wintypes.WORD * 2)).contents
        if not ver.VerQueryValueW(info, rf"\StringFileInfo\{lang:04x}{codepage:04x}\ProductName",
                                  ctypes.byref(value), ctypes.byref(length)) or not length.value:
            return None
        return ctypes.wstring_at(value, length.value).rstrip("\0") or None
    except (OSError, AttributeError, ValueError):
        return None


def find_reshade(sim: Path) -> tuple[str, str | None]:
    """How ReShade is loaded in the sim's folder, and a note to show, if any.
    ReShade's own installer puts it in dxgi.dll. Another program can load it
    as ReShade64.dll instead: OptiShade does, from its own dxgi.dll or
    winmm.dll (through OptiScaler). Tested here with OptiShade 0.21.6 and 1.0
    (November 2026); users reported it working from 0.21.2 on."""
    library = sim / RESHADE_LIBRARY
    reshade_dxgi = (sim / "dxgi.dll").exists() and (not library.exists()
                                                     or product_name(sim / "dxgi.dll") == "ReShade")
    if not reshade_dxgi and not library.exists():
        raise InstallError(f"ReShade isn't installed in {sim}: install ReShade 6.8 or newer *with full add-on "
                           f"support* for {EXE} first (https://reshade.me)")
    if not library.exists():
        return "dxgi.dll", None
    if reshade_dxgi:
        return "dxgi.dll", (f"Warning: there's also a {RESHADE_LIBRARY}, which another program such as OptiShade "
                            f"loads, so ReShade may load twice. Keep only one: OptiShade's or ReShade's own.")
    return (f"{RESHADE_LIBRARY}, loaded by another program such as OptiShade",
            f"ReShade loaded by another program, such as OptiShade (tested with OptiShade 0.21.6 and 1.0). "
            f"If the mod doesn't work with it for you, please report it: {ISSUES}")


def reshade_version(sim: Path) -> str | None:
    """ReShade's version from its log (written on every start), if it has run."""
    log = sim / "ReShade.log"
    if log.exists():
        m = re.search(r"ReShade version '([\d.]+)'", read_config(log))
        if m:
            return m[1]
    return None


def reshade_limited(sim: Path) -> bool:
    """Whether ReShade here is the standard build, which skips add-ons like this one (issue #15)."""
    return any(LIMITED_RESHADE in (sim / dll).read_bytes() for dll in ("dxgi.dll", RESHADE_LIBRARY)
               if (sim / dll).exists())


def addon_folder(sim: Path) -> Path:
    """Where ReShade looks for add-ons: only [ADDON] AddonPath in ReShade.ini if it's set (relative to
    ReShade's folder; another mod's setup may point it elsewhere, issue #15), else the sim's folder."""
    ini = sim / "ReShade.ini"
    section = re.search(r"^\[ADDON\][^\[]*", read_config(ini), re.M) if ini.exists() else None
    value = re.search(r"^AddonPath[ \t]*=(.*)$", section[0], re.M) if section else None
    path = value[1].strip().strip('"') if value else ""
    return sim / path if path else sim


def community_folder(sim: Path | None = None) -> Path | None:
    """<InstalledPackagesPath>\\Community, from MSFS 2024's UserCfg.opt: the
    Steam version's first for a sim in a Steam library, else the MS Store
    version's (a PC can have both, or one left over from an old install)."""
    store = Path(os.environ.get("LOCALAPPDATA", "")) / "Packages/Microsoft.Limitless_8wekyb3d8bbwe/LocalCache/UserCfg.opt"
    steam = Path(os.environ.get("APPDATA", "")) / "Microsoft Flight Simulator 2024/UserCfg.opt"
    on_steam = sim is not None and "steamapps" in (part.lower() for part in sim.parts)
    for cfg in (steam, store) if on_steam else (store, steam):
        if cfg.exists():
            m = re.search(r'^InstalledPackagesPath\s+"([^"]+)"', read_config(cfg), re.M)
            if m and Path(m[1]).is_dir():
                return Path(m[1]) / "Community"
    return None


def community_from(path: Path) -> Path | None:
    """The Community folder for a path a user gives: that folder, or the
    packages folder holding it."""
    for p in (path, path / "Community"):
        if p.is_dir() and p.name.lower() == "community":
            return p
    return None


def is_link(path: Path) -> bool:
    """A symbolic link or a junction, as add-on linkers put packages into
    Community; also one whose folder is gone."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    junction = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == junction


def remove_tree(folder: Path) -> None:
    """shutil.rmtree, also through read-only files and folders (their mark
    cleared), and again a few times for a moment's lock (an antivirus scan, the
    search indexer). If Windows still refuses, an InstallError names the folder
    to delete by hand (issue #42: "Access is denied" on the EFB app's Assets
    folder stopped the uninstaller, and the installer left the old app)."""
    def writable(func, path, _exc):
        os.chmod(path, stat.S_IWRITE)
        func(path)

    error = None
    for attempt in range(4):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(folder, onexc=writable)
            else:
                shutil.rmtree(folder, onerror=writable)
            return
        except OSError as e:
            error = e
            if not folder.exists():
                return
            time.sleep(0.5 * (attempt + 1))
    raise InstallError(f"Windows didn't allow deleting {folder} ({getattr(error, 'strerror', None) or error}). "
                       "Close the sim and any window showing that folder, or delete the folder yourself, "
                       "then run this again.")


def remove_package(target: Path) -> str | None:
    """Remove a package from Community. A link (is_link) goes as the link only:
    the folder it points to stays as it is (shutil.rmtree refuses links, the
    error of issues #8 and #10). Returns where the link pointed, None for a
    folder."""
    if not is_link(target):
        remove_tree(target)
        return None
    try:
        points_to = os.readlink(target).removeprefix("\\\\?\\")
    except OSError:
        points_to = "?"
    try:
        os.rmdir(target)  # (a link to a folder, or a junction: the link itself)
    except OSError:
        os.unlink(target)  # (a link to a file)
    return points_to


def install_efb(payload: Path, community: Path) -> None:
    """The EFB app into Community, as a real folder. If the old one was a link
    (an add-on linker's), the user is told: the folder it pointed to still
    holds the old version, and a linker's library needs the new one."""
    target = community / EFB
    linked = remove_package(target) if target.exists() or is_link(target) else None
    shutil.copytree(payload / "efb" / EFB, target)
    say(f"EFB app: {target}")
    if linked:
        say(f"  Note: this was a link to {linked}, as add-on linkers make.")
        say("  The new EFB app is now a real folder in Community; the folder the link pointed")
        say("  to wasn't changed and still holds the old version. If you keep your add-ons")
        say("  outside Community with a linker: move the new folder from Community into your")
        say("  add-on library, in place of the old one, and link it again.")


def ask_community_folder(yes: bool, skip: str) -> Path | None:
    """Ask for the Community folder until it is one; None when skipped (empty
    answer) or not interactive. skip: what skipping means."""
    if yes:
        return None
    say("Your Community folder wasn't found automatically. Enter it: the folder named Community")
    say("where your add-ons are, usually")
    say(r"  %LOCALAPPDATA%\Packages\Microsoft.Limitless_8wekyb3d8bbwe\LocalCache\Packages\Community   (MS Store)")
    say(r"  %APPDATA%\Microsoft Flight Simulator 2024\Packages\Community                            (Steam)")
    say("unless you chose another place for your packages.")
    say(f"Press Enter alone to skip: {skip}.")
    while True:
        try:
            answer = input("Community folder: ").strip().strip('"').strip()
        except EOFError:
            return None
        if not answer:
            say()
            return None
        path = Path(os.path.expandvars(answer))
        found = community_from(path)
        if found:
            say()
            return found
        say(f"No Community folder at {path}. Try again, or press Enter to skip.")


def dxc_version(dxc: Path) -> str:
    out = subprocess.run([str(dxc), "--version"], capture_output=True, encoding="utf-8", errors="replace").stdout
    m = re.search(r"dxcompiler\.dll: [\d.]+ - (\d+\.\d+\.\d+)", out)
    return m[1] if m else "?"


def powershell() -> str | None:
    """Windows PowerShell, by its full path: its folder isn't always on PATH."""
    usual = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(usual) if usual.exists() else shutil.which("powershell") or shutil.which("pwsh")


def under_wine() -> bool:
    """Running in Wine or Proton (Linux): its ntdll has wine_get_version."""
    try:
        import ctypes
        return hasattr(ctypes.windll.ntdll, "wine_get_version")
    except (AttributeError, OSError):
        return False


def signed_by_microsoft(folder: Path) -> bool | None:
    """dxc.exe, dxcompiler.dll and dxil.dll carry valid Microsoft Corporation
    Authenticode signatures (checked before running anything downloaded).
    None: it can't be checked here: there's no PowerShell to run, or it's
    Wine's, which can't check signatures (issue #36; a download's checksum is
    still checked)."""
    shell = powershell()
    if shell is None or under_wine():
        return None
    # (in a PowerShell string, a ' is written twice: a user name can have one)
    files = ", ".join("'" + str(folder / n).replace("'", "''") + "'" for n in DXC_FILES)
    script = ("$ok = $true; foreach ($f in @(" + files + ")) { "
              "$s = Get-AuthenticodeSignature -LiteralPath $f; "
              "if ($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') "
              "{ $ok = $false } }; if ($ok) { 'valid' }")
    try:
        out = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, encoding="utf-8", errors="replace").stdout
    except OSError:
        return None
    return out.strip() == "valid"


def find_dxc(data: Path, given: Path | None, yes: bool) -> Path:
    """dxc.exe with dxcompiler.dll and dxil.dll beside it, of DXC_VERSION."""
    candidates = []
    if given:
        candidates.append(given / "dxc.exe" if given.is_dir() else given)
    own = HERE / "dxc" / "bin" / "x64"             # the release's own copy
    for folder in (own, data / "dxc" / "bin" / "x64"):  # an earlier download
        if (folder / "dxc.exe").exists():
            signed = signed_by_microsoft(folder)
            # (unable to check: the release's copy is as trusted as this installer beside it; a download is fetched again)
            if signed or (signed is None and folder == own):
                candidates.append(folder / "dxc.exe")
    kits = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "bin"
    candidates += sorted(kits.glob("10.*/x64/dxc.exe"), reverse=True)
    others = []
    for c in candidates:
        if c.exists() and (c.parent / "dxcompiler.dll").exists() and (c.parent / "dxil.dll").exists():
            v = dxc_version(c)
            if v == DXC_VERSION:
                return c
            others.append((c, v))
    say(f"The patcher needs Microsoft's DirectX Shader Compiler {DXC_VERSION}"
        + (f" (found other versions: {', '.join(v for _, v in others)})" if others else "") + ".")
    if ask(f"Download it from Microsoft's GitHub release ({DXC_SIZE / 1e6:.0f} MB, once, into {data / 'dxc'})?",
           yes):
        return download_dxc(data)
    if others:
        say(f"Using {others[0][0]} ({others[0][1]}): some shaders may not patch with it.")
        return others[0][0]
    raise InstallError("no DirectX Shader Compiler: install the Windows SDK, or allow the download")


def download_dxc(data: Path) -> Path:
    target = data / "dxc"
    zip_path = data / "dxc.zip"
    data.mkdir(parents=True, exist_ok=True)
    say(f"Downloading {DXC_URL} ...")
    with urllib.request.urlopen(DXC_URL, timeout=60) as r, open(zip_path, "wb") as f:
        shutil.copyfileobj(r, f)
    size = zip_path.stat().st_size
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    if size != DXC_SIZE or digest != DXC_SHA256:
        zip_path.unlink()
        raise InstallError(f"the download doesn't match the release ({size} bytes, sha256 {digest})")
    if target.exists():
        shutil.rmtree(target)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(target)
    zip_path.unlink()
    dxc = target / "bin" / "x64" / "dxc.exe"
    signed = signed_by_microsoft(dxc.parent) if dxc.exists() else False
    if signed is False:
        shutil.rmtree(target, ignore_errors=True)
        raise InstallError("the downloaded compiler isn't signed by Microsoft: removed it")
    if dxc_version(dxc) != DXC_VERSION:
        raise InstallError(f"the downloaded compiler isn't version {DXC_VERSION}")
    verified = "checksum and Microsoft signatures verified" if signed else "checksum verified; no PowerShell to check the signatures"
    say(f"DirectX Shader Compiler {DXC_VERSION} in {target} ({verified})")
    return dxc


# ---------------------------------------------------------------- ReShade.ini

def read_ini(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig") if path.exists() else ""


def set_key(text: str, key: str, value: str) -> str:
    line = f"{key}={value}"
    section = re.search(rf"^\[{SECTION}\][^\[]*", text, re.M)
    if section is None:
        return text.rstrip("\n") + f"\n\n[{SECTION}]\n{line}\n"
    body = section.group(0)
    if re.search(rf"^{key}=.*$", body, re.M):
        body = re.sub(rf"^{key}=.*$", line.replace("\\", "\\\\"), body, flags=re.M)
    else:
        body = body.rstrip("\n") + f"\n{line}\n\n"
    return text[:section.start()] + body + text[section.end():]


def register_space(renodx: bool | None, ini_text: str) -> int:
    """--renodx or --no-renodx; without either, what the last install left in ReShade.ini, so that updating keeps it."""
    if renodx is not None:
        return RENODX_SPACE if renodx else DEFAULT_SPACE
    section = re.search(rf"^\[{SECTION}\][^\[]*", ini_text, re.M)
    key = re.search(r"^RegisterSpace=(\d+)\s*$", section.group(0), re.M) if section else None
    return int(key.group(1)) if key else DEFAULT_SPACE


def remove_section(text: str) -> str:
    return re.sub(rf"^\[{SECTION}\][^\[]*", "", text, flags=re.M)


# ---------------------------------------------------------------- tunables.ini

KEY = re.compile(r"^\s*([TRC]\d+)\s*=", re.M)


def merge_tunables(new: str, old: str) -> tuple[str, list[str]]:
    """The user's file, plus every setting of the new defaults it lacks (with
    the comment lines above it)."""
    have = set(KEY.findall(old))
    added, block, out = [], [], []
    for line in new.splitlines():
        m = KEY.match(line)
        if m is None:
            block = block + [line] if line.strip().startswith(";") else []
            continue
        if m[1] not in have:
            added.append(m[1])
            out += block + [line]
        block = []
    if not added:
        return old, []
    return (old.rstrip("\n") + f"\n\n; ---- added by the AtmosphereMod installer {version()} "
            f"({datetime.now():%Y-%m-%d}): settings new in this version\n" + "\n".join(out) + "\n"), added


# ---------------------------------------------------------------- the steps

def free_memory_mb() -> int | None:
    """The physical memory free now, in MB (None if Windows doesn't say)."""
    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + \
                   [(n, ctypes.c_uint64) for n in ("total", "free", "total_page", "free_page", "total_virtual",
                                                   "free_virtual", "free_extended")]
    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    try:
        return status.free // 2 ** 20 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None
    except (AttributeError, OSError):
        return None


def worker_count(given: int | None, one_core: bool = False, cpus: int | None = None,
                 free_mb: int | None = None) -> int:
    """Processes for patching: what the user asked for (--workers, --one-core); one at a time since a run that
    never finished (one_core: it may have frozen the PC, issue 18, an overclocked PC under the load of 8); else
    sized to the PC: half its logical cores (about one a physical core), at most 4, and no more than its free
    memory holds with 2 GB to spare. cpus, free_mb: this PC's when not given."""
    if given is not None:
        return max(1, given)
    if one_core:
        return 1
    n = min(MAX_PATCH_WORKERS, (cpus or os.cpu_count() or 2) // 2)
    free_mb = free_memory_mb() if free_mb is None else free_mb
    if free_mb is not None:
        n = min(n, (free_mb - 2048) // WORKER_MEMORY_MB)
    return max(1, n)


@contextlib.contextmanager
def unfinished_marker(path: Path):
    """A file that exists only while patching. A freeze or a power cut leaves it behind, which is how the next run
    knows to take the lightest load; an error is reported as usual."""
    path.write_text(f"patching started {datetime.now():%Y-%m-%d %H:%M}\n")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def patch(pak: Path, dxc: Path, work: Path, shaders: Path, log, workers: int, space: int) -> tuple[int, int, list[str]]:
    """Extract the pack into work/, patch, move the results into shaders/.
    Returns (patched, failed, crcs in the pack)."""
    if work.exists():
        shutil.rmtree(work)
    (work / "shaders").mkdir(parents=True)
    shutil.copy2(HERE / "manifest.json", work / "shaders" / "manifest.json")
    say(f"Extracting the sim's shaders from {pak.name} ...")
    # (-X utf8: the bundled Python is isolated, it ignores PYTHONIOENCODING)
    # (--manifest: only the shaders the manifest patches are written out; the index lists them all)
    res = subprocess.run([sys.executable, "-X", "utf8", str(HERE / "extract_pak.py"), "--pak", str(pak), "--out",
                          str(work / "extracted"), "--manifest", str(work / "shaders" / "manifest.json")],
                         capture_output=True, encoding="utf-8", errors="replace")
    log.write(res.stdout + res.stderr)
    if res.returncode != 0:
        raise InstallError(f"extracting the shaders failed:\n{res.stderr.strip()}")
    say("Patching them on one core (several minutes) ..." if workers == 1 else
        f"Patching them on {workers} cores (a few minutes at most) ...")
    import patch_dxil
    with contextlib.redirect_stdout(log):
        failed = patch_dxil.patch_all(root=work, dxc=dxc, strict=False, workers=workers, mod_space=space,
                                      developer=False)
    made = sorted((work / "build" / "shaders").glob("*.cso"))
    for f in made:
        shutil.move(str(f), shaders / f.name)
    # the cloud renderer's other sets (patch_dxil.CLOUD_SETS): the add-on runs the one with the rare features that are
    # on (the caller emptied the folder: an earlier version's full/ had other shaders)
    for name in ("sides", "lights", "full"):
        made_set = sorted((work / "build" / "shaders" / name).glob("*.cso"))
        if made_set:
            (shaders / name).mkdir(exist_ok=True)
            for f in made_set:
                shutil.move(str(f), shaders / name / f.name)
        made += made_set
    rows = list(csv.DictReader(open(work / "extracted" / "index.csv")))
    names = sorted({f"{r['crc32']}\t{r['entry']}" for r in rows})
    (shaders.parent / "shader_names.tsv").write_text("\n".join(names) + "\n")
    return len(made), failed, [r["crc32"] for r in rows]


def install_addon(payload: Path, sim: Path) -> Path:
    """The add-on in the sim's folder, and in ReShade's add-on folder if that's another; returns that folder."""
    shutil.copy2(payload / ADDON, sim / ADDON)
    folder = addon_folder(sim)
    if folder.resolve() != sim.resolve():
        try:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copy2(payload / ADDON, folder / ADDON)
            say(f"ReShade loads add-ons from {folder} (AddonPath in ReShade.ini): the add-on is there too.")
        except OSError as e:
            say(f"Warning: ReShade loads add-ons from {folder} (AddonPath in ReShade.ini), and the add-on couldn't "
                f"be copied there ({e}). The mod won't load until you copy {sim / ADDON} there, or remove that line.")
    return folder


def install(args) -> None:
    payload = args.payload or HERE.parent / "payload"
    if not (payload / ADDON).exists():
        raise InstallError(f"no {ADDON} in {payload}: run this from the release folder")
    if sim_running():
        raise InstallError("Microsoft Flight Simulator 2024 is running: close it first")

    if args.sim:
        sims = [sim_folder(args.sim)]
        if sims[0] is None:
            raise InstallError(f"no {EXE} in {args.sim}")
    else:
        sims = find_sims()
        if not sims:
            manual = ask_sim_folder(args.yes)
            sims = [manual] if manual else []
    if not sims:
        raise InstallError("MSFS 2024 not found; pass its folder (with FlightSimulator2024.exe) with --sim")
    if len(sims) > 1:
        say("Found several installations: " + ", ".join(map(str, sims)) + f"; using {sims[0]} (or pass --sim)")
    sim = sims[0]
    pak = find_pak(args.pak or sim)
    reshade, reshade_note = find_reshade(sim)
    rv = reshade_version(sim)
    community = args.community or community_folder(sim)
    if community is None:
        community = ask_community_folder(args.yes, "the EFB app, and with it the METAR features, is left out")
    data = args.data
    say(f"AtmosphereMod {version()}")
    say(f"  sim:        {sim}")
    say(f"  ReShade:    {rv or 'version unknown (start the sim once with ReShade first)'} ({reshade})")
    say(f"  shaders:    {pak}")
    say(f"  Community:  {community or 'not found: the EFB app (METAR features) is skipped'}")
    say(f"  data:       {data}")
    space = register_space(args.renodx, read_ini(sim / "ReShade.ini"))
    if space != DEFAULT_SPACE:
        say(f"  RenoDX:     compatible, register space {space} (--no-renodx goes back)")
    if rv and tuple(int(x) for x in rv.split(".")[:2]) < (6, 8):
        say(f"  ReShade {rv} is too old: install 6.8 or newer with full add-on support.")
        raise InstallError("ReShade too old")
    if reshade_note:
        say()
        say(reshade_note)
    if reshade_limited(sim):
        say()
        say("This ReShade is the standard build, which skips add-ons like AtmosphereMod: the mod wouldn't load.")
        say(f'Install ReShade "with full add-on support" from https://reshade.me over it, for {EXE}, then run')
        say("this installer again. (A ReShade update or another mod's installer may have replaced yours.)")
        if not ask("Install anyway?", args.yes, default=False):
            raise InstallError("ReShade with full add-on support is needed")
    say()
    say(DISCLAIMER)
    say()
    if not ask("Install at your own risk?", args.yes, default=False):
        raise InstallError("cancelled")

    data.mkdir(parents=True, exist_ok=True)
    (data / "logs").mkdir(exist_ok=True)
    dxc = find_dxc(data, args.dxc, args.yes)
    say(f"DirectX Shader Compiler: {dxc} ({dxc_version(dxc)})")

    shaders = data / "shaders"
    if shaders.exists():
        shutil.rmtree(shaders)  # (stale patches from an older sim version)
    shaders.mkdir()
    work = data / "work"
    marker, note = data / UNFINISHED_MARKER, data / ONE_CORE_NOTE
    last_run_unfinished = marker.exists()
    given = 1 if args.one_core else args.workers
    if last_run_unfinished and given is None:
        note.write_text(f"An install stopped while patching shaders ({datetime.now():%Y-%m-%d}): if the PC froze or "
                        f"restarted, the load may be why.\nSo the installer patches on one core, the lightest load, "
                        f"as long as this file is here. Delete it to let it use several cores again.\n")
        say("The last install stopped while patching shaders: if your PC froze or restarted, that may be why.")
        say("From now on they're patched on one core, the lightest load. To use several cores again, delete")
        say(f"{note}.")
    elif note.exists() and given is None:
        say(f"Patching on one core since an install stopped while patching ({note}: delete it to use more).")
    workers = worker_count(given, note.exists())
    why = (" (the last run did not finish)" if last_run_unfinished and given is None else
           f" ({ONE_CORE_NOTE})" if note.exists() and given is None else "")
    with open(data / "logs" / "install.log", "w", encoding="utf-8") as log:
        log.write(f"AtmosphereMod {version()} installer, {datetime.now():%Y-%m-%d %H:%M}\nsim {sim}\npak {pak}\n"
                  f"reshade {rv or 'unknown'} ({reshade})\ndxc {dxc}\nworkers {workers}{why}\nregister space {space}\n\n")
        log.flush()
        with unfinished_marker(marker):
            patched, failed, pack = patch(pak, dxc, work, shaders, log, workers, space)
    shutil.rmtree(work, ignore_errors=True)  # (the extracted game shaders aren't kept)

    # (a release may also carry replacement shaders of its own, for the variants this sim has, named by the stock
    # shader's crc, and shaders of its own that replace nothing, by name: the aircraft lights' shadow maps)
    ours = sorted((payload / "shaders").glob("*.cso"))
    pack_set = set(pack)
    for f in ours:
        shutil.copy2(f, shaders / f.name)
    ours = [f for f in ours if f.stem.startswith("0x")]
    stale = [f.stem for f in ours if f.stem not in pack_set]
    say(f"Shaders: {patched} patched"
        + (f", {len(ours) - len(stale)} replaced" if ours else "")
        + (f"; {failed} not patched" if failed else "")
        + (f"; {len(stale)} replacements don't match this sim version" if stale else "")
        + (" (those parts stay stock; see logs\\install.log)" if failed or stale else ""))

    # settings: keep the user's
    defaults = (payload / "tunables.ini").read_text(encoding="utf-8")
    tunables = data / "tunables.ini"
    shutil.copy2(payload / "tunables.ini", data / "tunables.default.ini")
    if tunables.exists():
        merged, added = merge_tunables(defaults, tunables.read_text(encoding="utf-8"))
        tunables.write_text(merged, encoding="utf-8")
        say(f"Settings: kept your tunables.ini" + (f", added {', '.join(added)}" if added else ""))
    else:
        tunables.write_text(defaults, encoding="utf-8")
        say("Settings: tunables.ini installed")
    # the EFB app's presets: Default, this version's defaults (every install); the user's own get the
    # settings new in this version, as tunables.ini does (then settings that were a preset's still are)
    presets = data / "presets"
    presets.mkdir(exist_ok=True)
    shutil.copy2(payload / "tunables.ini", presets / "Default.ini")
    for preset in presets.glob("*.ini"):
        if preset.name.lower() == "default.ini":
            continue
        try:
            merged, added = merge_tunables(defaults, preset.read_text(encoding="utf-8"))
            if added:
                preset.write_text(merged, encoding="utf-8")
        except (OSError, UnicodeError) as e:
            say(f"Settings: couldn't add the new settings to the preset {preset.stem} ({e})")

    # the add-on and ReShade.ini
    addons = install_addon(payload, sim)
    ini = sim / "ReShade.ini"
    if ini.exists() and not (sim / BACKUP).exists():
        shutil.copy2(ini, sim / BACKUP)
    text = read_ini(ini)
    for key, value in (("DataPath", str(data)), ("TunablesPath", str(tunables)),
                       ("InjectRootSignature", "1"), ("InjectGraphicsRootSignature", "1"),
                       ("RegisterSpace", str(space))):
        text = set_key(text, key, value)
    ini.write_text(text, encoding="utf-8")
    say(f"Add-on: {sim / ADDON}; ReShade.ini [{SECTION}] set" + (f" (backup {BACKUP})" if (sim / BACKUP).exists()
                                                                    else ""))

    if community:
        install_efb(payload, community)

    record = {"version": version(), "date": f"{datetime.now():%Y-%m-%d %H:%M}", "sim": str(sim), "reshade": reshade,
              "addons": str(addons), "community": str(community) if community else None, "data": str(data),
              "pak": pak.name, "patched": patched, "failed": failed, "register_space": space}
    (data / "install.json").write_text(json.dumps(record, indent=2))
    say()
    say("Done. Start the sim; Ctrl+Shift+F9 switches between the mod and stock, Ctrl+Shift+F10 reloads")
    say(f"the settings in {tunables}. Run this installer again after every sim update.")


def uninstall(args) -> None:
    data = args.data
    record = json.loads((data / "install.json").read_text()) if (data / "install.json").exists() else {}
    if sim_running():
        raise InstallError("Microsoft Flight Simulator 2024 is running: close it first")
    sim = (sim_folder(args.sim) or args.sim) if args.sim else (Path(record["sim"]) if record.get("sim") else None)
    sims = [sim] if sim else find_sims()
    if not sims:
        manual = ask_sim_folder(args.yes)
        sims = [manual] if manual else []
    community = args.community or (Path(record["community"]) if record.get("community")
                                   else community_folder(sims[0] if sims else None))
    if community is None and not record:
        community = ask_community_folder(args.yes, "the EFB app, if installed, stays")
    if not ask("Uninstall AtmosphereMod?", args.yes):
        raise InstallError("cancelled")
    for s in sims:
        # (also from ReShade's add-on folder, as it is now and as it was at the install)
        for folder in dict.fromkeys([s, addon_folder(s)] + ([Path(record["addons"])] if record.get("addons") else [])):
            if (folder / ADDON).exists():
                (folder / ADDON).unlink()
                say(f"removed {folder / ADDON}")
        ini = s / "ReShade.ini"
        if ini.exists() and f"[{SECTION}]" in read_ini(ini):
            ini.write_text(remove_section(read_ini(ini)), encoding="utf-8")
            say(f"removed [{SECTION}] from {ini}")
    if community and ((community / EFB).exists() or is_link(community / EFB)):
        linked = remove_package(community / EFB)
        say(f"removed {community / EFB}" + (f" (a link: the folder it pointed to, {linked}, wasn't touched;"
                                            " delete it there if you no longer need it)" if linked else ""))
    if data.exists() and ask(f"Also delete {data} (patched shaders, logs, your tunables.ini, presets and hotkeys)?", args.yes):
        remove_tree(data)
        say(f"removed {data}")
    say("Uninstalled.")


def error_report(args) -> Path | None:
    """Write an unexpected error's details, for an issue report, into the
    data folder's logs (else the release folder, else the temp folder);
    the file, or None if none could be written."""
    text = (f"AtmosphereMod {version()} {'uninstaller' if args.uninstall else 'installer'}, "
            f"{datetime.now():%Y-%m-%d %H:%M}\n"
            f"Python {sys.version.split()[0]}, {platform.platform()}, encoding {locale.getpreferredencoding(False)}, "
            f"console {sys.stdout.encoding}\n"
            f"arguments: {' '.join(sys.argv[1:]) or '(none)'}\n\n{traceback.format_exc()}")
    for folder in (args.data / "logs", HERE.parent, Path(tempfile.gettempdir())):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "installer-error.txt"
            path.write_text(text, encoding="utf-8")
            return path
        except OSError:
            continue
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sim", type=Path, help="the folder with FlightSimulator2024.exe (found automatically)")
    ap.add_argument("--pak", type=Path, help="the shader pack (default: the sim's Shaders folder)")
    ap.add_argument("--community", type=Path, help="the Community folder (default: from UserCfg.opt)")
    ap.add_argument("--data", type=Path, default=Path(os.environ.get("LOCALAPPDATA", ".")) / "AtmosphereMod",
                    help="where the patched shaders, settings and logs go")
    ap.add_argument("--dxc", type=Path, help="a folder with dxc.exe, dxcompiler.dll and dxil.dll")
    cores = ap.add_mutually_exclusive_group()
    cores.add_argument("--workers", type=int, help="processes for patching the shaders (default: sized to the PC, "
                       "at most 4; one from a run that never finished on)")
    cores.add_argument("--one-core", action="store_true", help="patch the shaders on one core, the lightest load "
                       "(as --workers 1): slower, for PCs that freeze under full load, such as overclocked ones")
    ap.add_argument("--renodx", action=argparse.BooleanOptionalAction, default=None,
                    help="work next to the RenoDX HDR mod (a different register space for the mod). Installing again "
                         "keeps it; --no-renodx goes back")
    ap.add_argument("--payload", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--yes", action="store_true", help="don't ask")
    ap.add_argument("--uninstall", action="store_true")
    args = ap.parse_args()
    if sys.version_info < (3, 10):
        say("Python 3.10 or newer is needed.")
        return 1
    try:
        (uninstall if args.uninstall else install)(args)
    except InstallError as e:
        say(f"\nNot installed: {e}" if not args.uninstall else f"\nStopped: {e}")
        return 1
    except KeyboardInterrupt:
        say("\nStopped.")
        return 1
    except Exception as e:  # anything we didn't foresee: a short message and a file to report
        path = error_report(args)
        say(f"\nStopped by an unexpected error: {type(e).__name__}: {e}")
        if path is None:
            say(traceback.format_exc())
        say(f"Please report it at {ISSUES}" + (f" and attach {path}" if path else "") + ".")
        if path:
            say("(It shows your folder paths, with your Windows user name.)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
