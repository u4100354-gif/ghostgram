#!/usr/bin/env python3
"""Post-process built Ghostgram.ipa for sideloading (iApps Store / GBox / Feather / ESign).

- Sets permanent Bundle ID `com.ghostgram.app` (and updates BGTaskSchedulerPermittedIdentifiers / CFBundleURLTypes)
- Sets display name `Ghostgram` and incrementing CFBundleShortVersionString `<app_version>.<build>`
- Disables iOS Game Mode / Apple Games overlay
- Strips PlugIns/, _CodeSignature/, and fake embedded.mobileprovision
"""
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import zipfile


OLD_BUNDLE_ID = "ph.telegra.Telegraph"
NEW_BUNDLE_ID = "com.ghostgram.app"


def patch_info_plist(plist_path: str, app_version: str, build_number: str) -> None:
    with open(plist_path, "rb") as f:
        pl = plistlib.load(f)

    pl["CFBundleIdentifier"] = NEW_BUNDLE_ID
    pl["CFBundleName"] = "Ghostgram"
    pl["CFBundleDisplayName"] = "Ghostgram"
    pl["CFBundleShortVersionString"] = f"{app_version}.{build_number}"
    pl["CFBundleVersion"] = str(build_number)
    pl["LSSupportsGameMode"] = False
    pl["GCSupportsGameMode"] = False
    pl["LSApplicationCategoryType"] = "public.app-category.social-networking"

    bg_ids = pl.get("BGTaskSchedulerPermittedIdentifiers")
    if isinstance(bg_ids, list):
        pl["BGTaskSchedulerPermittedIdentifiers"] = [
            item.replace(OLD_BUNDLE_ID, NEW_BUNDLE_ID) if isinstance(item, str) else item
            for item in bg_ids
        ]

    url_types = pl.get("CFBundleURLTypes")
    if isinstance(url_types, list):
        for entry in url_types:
            if isinstance(entry, dict) and isinstance(entry.get("CFBundleURLName"), str):
                entry["CFBundleURLName"] = entry["CFBundleURLName"].replace(OLD_BUNDLE_ID, NEW_BUNDLE_ID)

    with open(plist_path, "wb") as f:
        plistlib.dump(pl, f, fmt=plistlib.FMT_BINARY)


def main() -> None:
    if len(sys.argv) != 4:
        print(f"Usage: {sys.argv[0]} <ipa_path> <app_version> <build_number>", file=sys.stderr)
        sys.exit(2)

    ipa_path = os.path.abspath(sys.argv[1])
    app_version = sys.argv[2]
    build_number = sys.argv[3]

    with tempfile.TemporaryDirectory(prefix="gg-repack-") as workdir:
        subprocess.run(["unzip", "-q", ipa_path, "-d", workdir], check=True)
        payload_dir = os.path.join(workdir, "Payload")
        app_dirs = [d for d in os.listdir(payload_dir) if d.endswith(".app")]
        if not app_dirs:
            raise RuntimeError("No .app bundle found inside Payload/")
        app_dir = os.path.join(payload_dir, app_dirs[0])
        plist_path = os.path.join(app_dir, "Info.plist")

        patch_info_plist(plist_path, app_version, build_number)

        for rel in ("PlugIns", "_CodeSignature", "embedded.mobileprovision"):
            target = os.path.join(app_dir, rel)
            if os.path.isdir(target):
                shutil.rmtree(target)
            elif os.path.exists(target):
                os.remove(target)

        tmp_ipa = ipa_path + ".tmp"
        if os.path.exists(tmp_ipa):
            os.remove(tmp_ipa)
        subprocess.run(["zip", "-r", "-y", "-q", tmp_ipa, "Payload"], cwd=workdir, check=True)
        os.replace(tmp_ipa, ipa_path)

    # Verify final IPA
    with zipfile.ZipFile(ipa_path, "r") as z:
        names = z.namelist()
        plist_entries = [n for n in names if n.endswith(".app/Info.plist") and n.count("/") == 2]
        assert len(plist_entries) == 1
        app_prefix = plist_entries[0][:-len("Info.plist")]
        assert not any(n.startswith(app_prefix + "PlugIns/") for n in names), "PlugIns/ still present!"
        assert not any(n.startswith(app_prefix + "_CodeSignature/") for n in names), "App _CodeSignature/ still present!"
        assert (app_prefix + "embedded.mobileprovision") not in names, "embedded.mobileprovision still present!"
        pl = plistlib.loads(z.read(plist_entries[0]))
        print("Verified post-processed IPA:")
        for k in (
            "CFBundleIdentifier",
            "CFBundleName",
            "CFBundleDisplayName",
            "CFBundleShortVersionString",
            "CFBundleVersion",
            "LSSupportsGameMode",
            "GCSupportsGameMode",
            "LSApplicationCategoryType",
            "BGTaskSchedulerPermittedIdentifiers",
        ):
            print(f"  {k}: {pl.get(k)}")


if __name__ == "__main__":
    main()
