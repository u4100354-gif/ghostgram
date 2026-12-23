#!/usr/bin/env python3
"""Post-process built Spectre.ipa for seamless in-place sideload updates (iApps Store / GBox / Feather / ESign).

- Sets permanent Bundle ID `com.ghostgram.app` (app + Share.appex + all nested Frameworks/*.framework/Info.plist)
- Updates BGTaskSchedulerPermittedIdentifiers and CFBundleURLTypes to `com.ghostgram.app`
- Registers CFBundleDocumentTypes (public.item / public.data / public.content) for unlimited-size Share / Open-In
- Sets display name `Spectre`, incrementing CFBundleShortVersionString `<app_version>.<build>`, UIRequiresPersistentWiFi = False
- Disables iOS Game Mode / Apple Games overlay
- Keeps ONLY PlugIns/Share.appex (stripped of signatures and patched to com.ghostgram.app.Share) and removes all other
  useless extensions (Notification*, Widget*, Intents, BroadcastUpload)
- Strips ALL _CodeSignature/ directories, fake embedded.mobileprovision, and Mach-O LC_CODE_SIGNATURE
  so signers cleanly re-sign every binary under one Team ID for in-place updates.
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


def patch_info_plist(plist_path: str, app_version: str, build_number: str) -> str:
    with open(plist_path, "rb") as f:
        pl = plistlib.load(f)

    pl["CFBundleIdentifier"] = NEW_BUNDLE_ID
    pl["CFBundleName"] = "Spectre"
    pl["CFBundleDisplayName"] = "Spectre"
    pl["CFBundleShortVersionString"] = f"{app_version}.{build_number}"
    pl["CFBundleVersion"] = str(build_number)
    pl["LSSupportsGameMode"] = False
    pl["GCSupportsGameMode"] = False
    pl["UIRequiresPersistentWiFi"] = False
    pl["LSSupportsOpeningDocumentsInPlace"] = False
    pl["LSApplicationCategoryType"] = "public.app-category.social-networking"

    doc_types = pl.get("CFBundleDocumentTypes")
    if not isinstance(doc_types, list):
        doc_types = []
    spectre_doc_type = {
        "CFBundleTypeName": "Spectre Shared File",
        "CFBundleTypeRole": "Viewer",
        "LSHandlerRank": "Alternate",
        "LSItemContentTypes": [
            "public.item",
            "public.data",
            "public.content",
        ],
    }
    doc_types = [
        d for d in doc_types
        if not (isinstance(d, dict) and d.get("CFBundleTypeName") == "Spectre Shared File")
    ]
    doc_types.append(spectre_doc_type)
    pl["CFBundleDocumentTypes"] = doc_types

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

    return str(pl.get("CFBundleExecutable", "Ghostgram"))


def remove_macho_signature(binary_path: str) -> None:
    if not os.path.isfile(binary_path):
        return
    if shutil.which("codesign") is None:
        return
    res = subprocess.run(
        ["codesign", "--remove-signature", binary_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="ignore").strip()
        if "not signed at all" not in err:
            print(f"Warning: codesign --remove-signature {os.path.basename(binary_path)}: {err}")


def _replace_bundle_id_recursive(obj):
    if isinstance(obj, str):
        return obj.replace(OLD_BUNDLE_ID, NEW_BUNDLE_ID)
    if isinstance(obj, list):
        return [_replace_bundle_id_recursive(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _replace_bundle_id_recursive(v) for k, v in obj.items()}
    return obj


KEEP_PLUGINS = ("ShareExtension.appex", "Share.appex")


def sanitize_plugins(app_dir: str, app_version: str, build_number: str) -> list:
    """Keep ONLY ShareExtension.appex / Share.appex (sideload handoff Share Sheet) and strip all other extensions."""
    plugins_dir = os.path.join(app_dir, "PlugIns")
    kept = []
    if not os.path.isdir(plugins_dir):
        return kept

    for entry in sorted(os.listdir(plugins_dir)):
        full_path = os.path.join(plugins_dir, entry)
        if entry not in KEEP_PLUGINS:
            if os.path.isdir(full_path):
                shutil.rmtree(full_path)
            elif os.path.exists(full_path):
                os.remove(full_path)
            continue

        for rel in ("_CodeSignature", "embedded.mobileprovision"):
            target = os.path.join(full_path, rel)
            if os.path.isdir(target):
                shutil.rmtree(target)
            elif os.path.exists(target):
                os.remove(target)

        ext_plist = os.path.join(full_path, "Info.plist")
        exec_name = entry[:-len(".appex")]
        if os.path.isfile(ext_plist):
            with open(ext_plist, "rb") as f:
                pl = plistlib.load(f)
            pl = _replace_bundle_id_recursive(pl)
            pl["CFBundleIdentifier"] = f"{NEW_BUNDLE_ID}.Share"
            pl["CFBundleName"] = "Spectre"
            pl["CFBundleDisplayName"] = "Spectre"
            pl["CFBundleShortVersionString"] = f"{app_version}.{build_number}"
            pl["CFBundleVersion"] = str(build_number)
            pl["LSSupportsGameMode"] = False
            pl["GCSupportsGameMode"] = False
            if isinstance(pl.get("CFBundleExecutable"), str):
                exec_name = pl["CFBundleExecutable"]
            with open(ext_plist, "wb") as f:
                plistlib.dump(pl, f, fmt=plistlib.FMT_BINARY)

        remove_macho_signature(os.path.join(full_path, exec_name))
        kept.append(entry)

    if not kept and os.path.isdir(plugins_dir):
        shutil.rmtree(plugins_dir)
    return kept


def patch_nested_frameworks(app_dir: str, build_number: str) -> None:
    frameworks_dir = os.path.join(app_dir, "Frameworks")
    if not os.path.isdir(frameworks_dir):
        return

    for entry in sorted(os.listdir(frameworks_dir)):
        full_path = os.path.join(frameworks_dir, entry)
        if entry.endswith(".dylib") and os.path.isfile(full_path):
            remove_macho_signature(full_path)
            continue
        if not entry.endswith(".framework") or not os.path.isdir(full_path):
            continue

        sig_dir = os.path.join(full_path, "_CodeSignature")
        if os.path.isdir(sig_dir):
            shutil.rmtree(sig_dir)

        fw_plist = os.path.join(full_path, "Info.plist")
        exec_name = entry[:-len(".framework")]
        if os.path.isfile(fw_plist):
            with open(fw_plist, "rb") as f:
                pl = plistlib.load(f)
            changed = False
            bid = pl.get("CFBundleIdentifier")
            if isinstance(bid, str) and OLD_BUNDLE_ID in bid:
                pl["CFBundleIdentifier"] = bid.replace(OLD_BUNDLE_ID, NEW_BUNDLE_ID)
                changed = True
            if "CFBundleVersion" in pl and isinstance(pl["CFBundleVersion"], str):
                pl["CFBundleVersion"] = str(build_number)
                changed = True
            if isinstance(pl.get("CFBundleExecutable"), str):
                exec_name = pl["CFBundleExecutable"]
            if changed:
                with open(fw_plist, "wb") as f:
                    plistlib.dump(pl, f, fmt=plistlib.FMT_BINARY)

        remove_macho_signature(os.path.join(full_path, exec_name))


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

        exec_name = patch_info_plist(plist_path, app_version, build_number)
        kept_plugins = sanitize_plugins(app_dir, app_version, build_number)

        for rel in ("_CodeSignature", "embedded.mobileprovision"):
            target = os.path.join(app_dir, rel)
            if os.path.isdir(target):
                shutil.rmtree(target)
            elif os.path.exists(target):
                os.remove(target)

        remove_macho_signature(os.path.join(app_dir, exec_name))
        patch_nested_frameworks(app_dir, build_number)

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
        plugin_dirs = sorted({
            n[len(app_prefix + "PlugIns/"):].split("/", 1)[0]
            for n in names
            if n.startswith(app_prefix + "PlugIns/") and len(n) > len(app_prefix + "PlugIns/")
        })
        assert set(plugin_dirs).issubset(set(KEEP_PLUGINS)) and len(plugin_dirs) == 1, f"Unexpected PlugIns/ entries: {plugin_dirs}"
        assert not any("/_CodeSignature/" in n for n in names), "_CodeSignature/ still present in IPA!"
        assert not any(n.endswith("/embedded.mobileprovision") for n in names), "embedded.mobileprovision still present!"

        for ext_name in plugin_dirs:
            share_plist_entry = app_prefix + f"PlugIns/{ext_name}/Info.plist"
            spl = plistlib.loads(z.read(share_plist_entry))
            assert spl.get("CFBundleIdentifier") == f"{NEW_BUNDLE_ID}.Share", f"Bad {ext_name} bundle ID: {spl.get('CFBundleIdentifier')}"
            assert OLD_BUNDLE_ID not in str(spl), f"Old bundle ID left in {ext_name} Info.plist!"

        fw_plists = [
            n for n in names
            if n.startswith(app_prefix + "Frameworks/")
            and n.endswith(".framework/Info.plist")
            and n.count("/") == 4
        ]
        for fwp in fw_plists:
            fpl = plistlib.loads(z.read(fwp))
            fbid = fpl.get("CFBundleIdentifier", "")
            assert OLD_BUNDLE_ID not in str(fbid), f"Old bundle ID left in {fwp}: {fbid}"

        pl = plistlib.loads(z.read(plist_entries[0]))
        assert pl.get("UIRequiresPersistentWiFi") is False, "UIRequiresPersistentWiFi must be False!"
        assert isinstance(pl.get("CFBundleDocumentTypes"), list) and len(pl["CFBundleDocumentTypes"]) > 0, "CFBundleDocumentTypes missing!"
        print("Verified post-processed IPA:")
        for k in (
            "CFBundleIdentifier",
            "CFBundleName",
            "CFBundleDisplayName",
            "CFBundleShortVersionString",
            "CFBundleVersion",
            "LSSupportsGameMode",
            "GCSupportsGameMode",
            "UIRequiresPersistentWiFi",
            "LSApplicationCategoryType",
            "BGTaskSchedulerPermittedIdentifiers",
        ):
            print(f"  {k}: {pl.get(k)}")
        print(f"  CFBundleDocumentTypes: {len(pl.get('CFBundleDocumentTypes', []))} entries")
        print(f"  PlugIns kept: {plugin_dirs} (expected: {kept_plugins})")
        print(f"  Frameworks sanitized: {len(fw_plists)} (0 _CodeSignature dirs, 0 {OLD_BUNDLE_ID} IDs)")


if __name__ == "__main__":
    main()
