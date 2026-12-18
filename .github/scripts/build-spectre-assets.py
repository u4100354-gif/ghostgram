#!/usr/bin/env python3
"""Generate all Spectre app icons and branding assets from .github/assets/spectre/*.jpg."""
import os
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = ROOT / ".github" / "assets" / "spectre"

ALT_ICONS = [
    ("Ghost", "Ghostgram", "main.jpg"),
    ("SpectreAMOLED", "SpectreAMOLED", "amoled.jpg"),
    ("SpectreNeon", "SpectreNeon", "neon.jpg"),
    ("SpectreGlass", "SpectreGlass", "glass.jpg"),
    ("SpectreChrome", "SpectreChrome", "chrome.jpg"),
]

ALT_SIZES = [
    ("Icon@2x.png", 120),
    ("Icon@3x.png", 180),
    ("IconIpad.png", 76),
    ("IconIpad@2x.png", 152),
    ("IconLargeIpad@2x.png", 167),
    ("NotificationIcon.png", 20),
    ("NotificationIcon@2x.png", 40),
    ("NotificationIcon@3x.png", 60),
]


def load_square_rgb(name: str) -> Image.Image:
    im = Image.open(SRC_DIR / name).convert("RGB")
    w, h = im.size
    if w != h:
        side = min(w, h)
        left = (w - side) // 2
        top = (h - side) // 2
        im = im.crop((left, top, left + side, top + side))
    return im


def extract_white_glyph_rgba(name: str = "glyph.jpg") -> Image.Image:
    """Convert white-on-black glyph JPEG into a clean cropped pure-white RGBA silhouette."""
    gray = Image.open(SRC_DIR / name).convert("L")
    # Clean compression noise floor (< 18 -> 0, > 235 -> 255) with smooth ramp for AA edges
    lut = []
    for v in range(256):
        if v <= 18:
            lut.append(0)
        elif v >= 235:
            lut.append(255)
        else:
            lut.append(int(round((v - 18) * 255.0 / (235 - 18))))
    alpha = gray.point(lut)
    bbox = alpha.getbbox()
    if bbox:
        alpha = alpha.crop(bbox)
    rgba = Image.new("RGBA", alpha.size, (255, 255, 255, 0))
    rgba.putalpha(alpha)
    return rgba


def fit_rgba_centered(glyph: Image.Image, canvas_size: int, fill_ratio: float) -> Image.Image:
    target = int(round(canvas_size * fill_ratio))
    gw, gh = glyph.size
    scale = min(target / gw, target / gh)
    nw = max(1, int(round(gw * scale)))
    nh = max(1, int(round(gh * scale)))
    resized = glyph.resize((nw, nh), Image.Resampling.LANCZOS)
    out = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    ox = (canvas_size - nw) // 2
    oy = (canvas_size - nh) // 2
    out.paste(resized, (ox, oy), resized)
    return out


def load_badge_font(size: int) -> ImageFont.FreeTypeFont:
    candidates = [
        "/System/Library/Fonts/Supplemental/DIN Condensed Bold.ttf",
        "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
        "/System/Library/Fonts/SFCompact.ttf",
        "/System/Library/Fonts/HelveticaNeue.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def build_island_badge(glyph: Image.Image) -> Image.Image:
    """Build crisp 279x66 RGBA Dynamic Island pill with Spectre glyph + SPECTRE wordmark."""
    scale = 4
    W, H = 279 * scale, 66 * scale
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle([(0, 0), (W - 1, H - 1)], radius=H // 2, fill=(0, 0, 0, 255))

    # Glyph height ~58% of pill height
    gh_target = int(round(H * 0.56))
    gw0, gh0 = glyph.size
    gw_target = int(round(gw0 * (gh_target / gh0)))
    g_img = glyph.resize((gw_target, gh_target), Image.Resampling.LANCZOS)

    # Wordmark with subtle letter spacing
    word = "SPECTRE"
    font = load_badge_font(int(round(H * 0.62)))
    tracking = int(round(3.5 * scale))

    # Measure tracked wordmark
    char_boxes = []
    total_text_w = 0
    for idx, ch in enumerate(word):
        bb = draw.textbbox((0, 0), ch, font=font)
        cw = bb[2] - bb[0]
        char_boxes.append((ch, bb, cw))
        total_text_w += cw + (tracking if idx < len(word) - 1 else 0)
    full_bb = draw.textbbox((0, 0), word, font=font)
    text_h = full_bb[3] - full_bb[1]

    gap = int(round(14 * scale))
    content_w = gw_target + gap + total_text_w
    start_x = (W - content_w) // 2

    # Paste glyph vertically centered
    gy = (H - gh_target) // 2
    canvas.paste(g_img, (start_x, gy), g_img)

    # Draw wordmark vertically optically centered
    tx = start_x + gw_target + gap
    ty = (H - text_h) // 2 - full_bb[1] + int(round(1.0 * scale))
    for idx, (ch, bb, cw) in enumerate(char_boxes):
        draw.text((tx - bb[0], ty), ch, font=font, fill=(255, 255, 255, 255))
        tx += cw + tracking

    return canvas.resize((279, 66), Image.Resampling.LANCZOS)


def main() -> int:
    if not SRC_DIR.is_dir():
        print(f"ERROR: missing source assets dir: {SRC_DIR}", file=sys.stderr)
        return 1

    # 1. Primary App Icon (1024x1024 RGB) + repo.json icon (512x512 RGB)
    main_im = load_square_rgb("main.jpg")
    primary_out = ROOT / "Telegram" / "Telegram-iOS" / "GhostgramAppIcon.xcassets" / "AppIconLLC.appiconset" / "Ghostgram.png"
    primary_out.parent.mkdir(parents=True, exist_ok=True)
    main_im.resize((1024, 1024), Image.Resampling.LANCZOS).save(primary_out, "PNG", optimize=True)
    main_im.resize((512, 512), Image.Resampling.LANCZOS).save(SRC_DIR / "repo-icon.png", "PNG", optimize=True)

    # 2. All 5 Alternate App Icon bundles
    app_icons_root = ROOT / "Ghostgram" / "Features" / "Interface" / "Assets" / "AppIcons"
    for folder_name, prefix, src_name in ALT_ICONS:
        im = load_square_rgb(src_name)
        out_dir = app_icons_root / f"{folder_name}.alticon"
        out_dir.mkdir(parents=True, exist_ok=True)
        for suffix, px in ALT_SIZES:
            im.resize((px, px), Image.Resampling.LANCZOS).save(out_dir / f"{prefix}{suffix}", "PNG", optimize=True)

    # 3. SettingsTile (29 / 58 / 87 RGBA) — full-color Spectre main icon
    tile_dir = ROOT / "Ghostgram" / "GGSettingsUI" / "Assets" / "GGSettingsUI.xcassets" / "GGSettingsUI" / "SettingsTile.imageset"
    tile_dir.mkdir(parents=True, exist_ok=True)
    main_rgba = main_im.convert("RGBA")
    for fname, px in [("SettingsTile.png", 29), ("SettingsTile@2x.png", 58), ("SettingsTile@3x.png", 87)]:
        main_rgba.resize((px, px), Image.Resampling.LANCZOS).save(tile_dir / fname, "PNG", optimize=True)

    # 4. Monochrome transparent white glyphs (HeaderGhost & Ghost)
    glyph = extract_white_glyph_rgba("glyph.jpg")

    header_dir = ROOT / "Ghostgram" / "GGSettingsUI" / "Assets" / "GGSettingsUI.xcassets" / "GGSettingsUI" / "HeaderGhost.imageset"
    header_dir.mkdir(parents=True, exist_ok=True)
    for fname, px in [("HeaderGhost@2x.png", 128), ("HeaderGhost@3x.png", 192)]:
        fit_rgba_centered(glyph, px, 0.84).save(header_dir / fname, "PNG", optimize=True)

    ghost_dir = ROOT / "Ghostgram" / "GGSettingsUI" / "Assets" / "GGSettingsUI.xcassets" / "GGSettingsUI" / "Ghost.imageset"
    ghost_dir.mkdir(parents=True, exist_ok=True)
    for fname, px in [("Ghost@2x.png", 48), ("Ghost@3x.png", 72)]:
        fit_rgba_centered(glyph, px, 0.86).save(ghost_dir / fname, "PNG", optimize=True)

    # 5. Dynamic Island badge (279x66 RGBA)
    badge_out = ROOT / "Ghostgram" / "Features" / "Interface" / "Assets" / "GGInterface.xcassets" / "GGInterface" / "IslandBadgeGhostgram.imageset" / "IslandBadgeGhostgram@3x.png"
    badge_out.parent.mkdir(parents=True, exist_ok=True)
    build_island_badge(glyph).save(badge_out, "PNG", optimize=True)

    print("build-spectre-assets.py: generated all Spectre icons, 5 alticon sets, SettingsTile, HeaderGhost, Ghost, IslandBadge, and repo-icon.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
