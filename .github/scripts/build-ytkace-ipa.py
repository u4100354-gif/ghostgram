#!/usr/bin/env python3
"""Build latest YTKACE from source and repack into a GBox-ready YouTube IPA.

- Compiles YTKACE.dylib directly with Xcode iOS SDK (arm64, iOS 15.0+, zero Theos needed)
- Compiles Safari extension OpenInYTKACE.appex
- Strips dead Google stock PlugIns (which require Google App Groups) & AppMigrationExtension
- Keeps ONLY PlugIns/OpenInYTKACE.appex synced to the parent app's Bundle ID & version
- Disables iOS Game Mode (LSSupportsGameMode=false, GCSupportsGameMode=false, video category)
- Strips ALL _CodeSignature directories, embedded.mobileprovision, SC_Info, and Mach-O
  signatures so GBox / iApps Store cleanly signs every binary under one Team ID.
"""
import argparse
import concurrent.futures
import pathlib
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile


FRAMEWORKS = [
    "Foundation", "UIKit", "CoreFoundation", "CoreGraphics", "CoreText",
    "CoreVideo", "ImageIO", "JavaScriptCore", "AVFoundation", "AVKit",
    "AudioToolbox", "Photos", "QuartzCore", "MediaPlayer", "Security",
    "SystemConfiguration", "UniformTypeIdentifiers", "VideoToolbox", "CoreMedia",
]


def build_dylib(ytkace_root: pathlib.Path, build_dir: pathlib.Path) -> tuple[pathlib.Path, str]:
    obj_dir = build_dir / "obj"
    obj_dir.mkdir(parents=True, exist_ok=True)

    makefile = (ytkace_root / "Makefile").read_text(encoding="utf-8")
    m = re.search(r"YTKACE_FILES\s*=\s*(.*?)(?:\n\n|\nYTKACE_)", makefile, re.S)
    if not m:
        raise RuntimeError("Could not parse YTKACE_FILES from Makefile")
    files = [tok.strip() for tok in m.group(1).replace("\\\n", " ").split() if tok.strip()]

    sdk = subprocess.check_output(["xcrun", "--sdk", "iphoneos", "--show-sdk-path"], text=True).strip()
    base_ver = re.search(r"^Version:\s*(\S+)", (ytkace_root / "control").read_text(encoding="utf-8"), re.M).group(1)
    try:
        ahead = subprocess.check_output(
            ["git", "-C", str(ytkace_root), "rev-list", "--count", f"v{base_ver}..HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError:
        ahead = "0"
    ytkace_ver = f"{base_ver}.{ahead}" if ahead and ahead != "0" else base_ver

    common_flags = [
        "-target", "arm64-apple-ios15.0",
        "-isysroot", sdk,
        "-fobjc-arc",
        "-O2",
        "-fPIC",
        "-Wall", "-Wextra", "-Werror=return-type",
        "-DYTKACE_COMBINED_SABR=1",
        f'-DYTKACE_VERSION_STRING="{ytkace_ver}"',
        "-Wno-module-import-in-extern-c",
        f"-I{ytkace_root / 'Vendor/FFmpeg/include'}",
        f"-I{ytkace_root / 'Vendor/DuoKit'}",
    ]

    def compile_one(rel: str) -> pathlib.Path:
        src = ytkace_root / rel
        obj = obj_dir / (rel.replace("/", "_") + ".o")
        is_mm = rel.endswith(".mm")
        cmd = ["xcrun", "--sdk", "iphoneos", "clang++" if is_mm else "clang"]
        cmd += common_flags
        cmd += ["-std=c++17", "-ObjC++"] if is_mm else ["-ObjC"]
        cmd += ["-c", str(src), "-o", str(obj)]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Failed compiling {rel}:\n{res.stderr}")
        return obj

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        objs = sorted(ex.map(compile_one, files))

    dylib_path = build_dir / "YTKACE.dylib"
    link_cmd = [
        "xcrun", "--sdk", "iphoneos", "clang++",
        "-target", "arm64-apple-ios15.0",
        "-isysroot", sdk,
        "-dynamiclib",
        "-Wl,-install_name,@rpath/YTKACE.dylib",
        "-Wl,-dead_strip",
        "-fobjc-arc",
        *[str(o) for o in objs],
        str(ytkace_root / "Vendor/FFmpeg/lib/libavformat.a"),
        str(ytkace_root / "Vendor/FFmpeg/lib/libavcodec.a"),
        str(ytkace_root / "Vendor/FFmpeg/lib/libavutil.a"),
        str(ytkace_root / "Vendor/FFmpeg/lib/libswscale.a"),
        "-lz", "-licucore",
    ]
    for fw in FRAMEWORKS:
        link_cmd += ["-framework", fw]
    link_cmd += ["-o", str(dylib_path)]
    subprocess.run(link_cmd, check=True)
    subprocess.run(["xcrun", "strip", "-x", str(dylib_path)], check=True)
    return dylib_path, ytkace_ver


def remove_sig(path: pathlib.Path) -> None:
    if not path.is_file():
        return
    res = subprocess.run(
        ["codesign", "--remove-signature", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode != 0 and "not signed at all" not in res.stderr:
        raise RuntimeError(f"codesign --remove-signature failed on {path}: {res.stderr}")


def repack_ipa(
    ytkace_root: pathlib.Path,
    base_ipa: pathlib.Path,
    dylib: pathlib.Path,
    safari_appex: pathlib.Path,
    output_ipa: pathlib.Path,
) -> None:
    with tempfile.TemporaryDirectory(prefix="ytkace-repack-") as tmp:
        work = pathlib.Path(tmp).resolve()
        subprocess.run(["unzip", "-q", str(base_ipa), "-d", str(work)], check=True)
        app = next((work / "Payload").glob("*.app")).resolve()
        plist_path = app / "Info.plist"

        shutil.rmtree(app / "YTKACE.bundle", ignore_errors=True)
        shutil.rmtree(app / "Extensions/AppMigrationExtension.appex", ignore_errors=True)
        ext_dir = app / "Extensions"
        if ext_dir.is_dir() and not any(ext_dir.iterdir()):
            ext_dir.rmdir()
        for pat in ("YTK@*", "YTK-*"):
            for stale in app.glob(pat):
                stale.unlink(missing_ok=True)

        plugins_dir = app / "PlugIns"
        shutil.rmtree(plugins_dir, ignore_errors=True)
        plugins_dir.mkdir(parents=True, exist_ok=True)
        dst_appex = plugins_dir / "OpenInYTKACE.appex"
        shutil.copytree(safari_appex, dst_appex)

        subprocess.run(["python3", str(ytkace_root / "Tools/sanitize_plist.py"), str(plist_path)], check=True)
        with plist_path.open("rb") as f:
            pl = plistlib.load(f)
        pl["LSSupportsGameMode"] = False
        pl["GCSupportsGameMode"] = False
        pl["LSApplicationCategoryType"] = "public.app-category.video"
        with plist_path.open("wb") as f:
            plistlib.dump(pl, f, fmt=plistlib.FMT_BINARY, sort_keys=False)

        ext_plist_path = dst_appex / "Info.plist"
        with ext_plist_path.open("rb") as f:
            ext_pl = plistlib.load(f)
        ext_pl["CFBundleIdentifier"] = pl["CFBundleIdentifier"] + ".OpenInYTKACE"
        ext_pl["CFBundleShortVersionString"] = pl["CFBundleShortVersionString"]
        ext_pl["CFBundleVersion"] = pl["CFBundleVersion"]
        with ext_plist_path.open("wb") as f:
            plistlib.dump(ext_pl, f, fmt=plistlib.FMT_BINARY, sort_keys=False)

        fw_dir = app / "Frameworks"
        fw_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dylib, fw_dir / "YTKACE.dylib")
        shutil.copytree(ytkace_root / "Resources/YTKACE.bundle", app / "YTKACE.bundle")

        for sig_dir in list(app.rglob("_CodeSignature")):
            if sig_dir.is_dir():
                shutil.rmtree(sig_dir)
        for prov in list(app.rglob("embedded.mobileprovision")):
            prov.unlink(missing_ok=True)
        shutil.rmtree(app / "SC_Info", ignore_errors=True)

        main_bin = app / pl["CFBundleExecutable"]
        machos = subprocess.check_output(
            ["python3", str(ytkace_root / "Tools/list_macho.py"), str(app)], text=True
        ).splitlines()
        for m in machos:
            remove_sig(pathlib.Path(m).resolve())

        subprocess.run(
            ["python3", str(ytkace_root / "Tools/macho_inject.py"), str(main_bin), "--add-load", "@rpath/YTKACE.dylib"],
            check=True,
        )

        output_ipa.parent.mkdir(parents=True, exist_ok=True)
        tmp_ipa = output_ipa.with_suffix(".ipa.tmp")
        tmp_ipa.unlink(missing_ok=True)
        subprocess.run(["zip", "-qry", str(tmp_ipa), "Payload"], cwd=str(work), check=True)
        tmp_ipa.replace(output_ipa)

    subprocess.run(["bash", str(ytkace_root / "Tools/verify-artifacts.sh"), str(dylib), str(output_ipa)], check=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ytkace-repo", required=True, type=pathlib.Path)
    parser.add_argument("--base-ipa", required=True, type=pathlib.Path)
    parser.add_argument("--output-dir", required=True, type=pathlib.Path)
    args = parser.parse_args()

    ytkace_root = args.ytkace_repo.resolve()
    base_ipa = args.base_ipa.resolve()
    with zipfile.ZipFile(base_ipa) as z:
        info = next(n for n in z.namelist() if n.startswith("Payload/") and n.endswith(".app/Info.plist") and n.count("/") == 2)
        yt_ver = plistlib.loads(z.read(info))["CFBundleShortVersionString"]

    with tempfile.TemporaryDirectory(prefix="ytkace-build-") as td:
        build_dir = pathlib.Path(td).resolve()
        dylib, ytkace_ver = build_dylib(ytkace_root, build_dir)
        ext_out = build_dir / "safari-extension"
        subprocess.run(
            ["bash", str(ytkace_root / "Scripts/build-safari-extension.sh"), str(ext_out), "iphoneos"],
            check=True,
        )
        out_ipa = args.output_dir.resolve() / f"YTKACE_{ytkace_ver}_YouTube_{yt_ver}.ipa"
        repack_ipa(ytkace_root, base_ipa, dylib, ext_out / "OpenInYTKACE.appex", out_ipa)
        print(f"Built {out_ipa} ({out_ipa.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
