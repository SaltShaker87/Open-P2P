#!/usr/bin/env python3
"""Build the 1-click macOS app bundle (Advisor Prep.app) with its custom icon.

Run with:
    uv run python launcher/macos/build_app.py
"""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SVG_PATH = ROOT / "advisor_prep" / "web" / "static" / "icon.svg"
SWIFT_SRC = Path(__file__).resolve().parent / "AdvisorPrepLauncher.swift"
APP_NAME = "Advisor Prep"
APP_BUNDLE = ROOT / f"{APP_NAME}.app"


def render_svg_to_png(svg_path: Path, out_png: Path, size: int = 1024) -> None:
    """Render the SVG icon cleanly at 1024x1024 transparent PNG using Playwright Chromium."""
    from playwright.sync_api import sync_playwright

    svg_markup = svg_path.read_text(encoding="utf-8")
    html = f"""<!doctype html>
<html>
<head>
<style>
  html, body {{
    margin: 0; padding: 0; width: {size}px; height: {size}px;
    background: transparent; overflow: hidden;
    display: flex; align-items: center; justify-content: center;
  }}
  svg {{ width: {size}px; height: {size}px; display: block; }}
</style>
</head>
<body>{svg_markup}</body>
</html>"""
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": size, "height": size}, device_scale_factor=1)
        page.set_content(html)
        page.screenshot(path=str(out_png), omit_background=True)
        browser.close()


def build_icns(base_png: Path, out_icns: Path) -> None:
    """Create a multi-resolution macOS .icns file from a 1024x1024 PNG."""
    with tempfile.TemporaryDirectory() as td:
        iconset = Path(td) / "AppIcon.iconset"
        iconset.mkdir()
        sizes = [
            ("icon_16x16.png", 16),
            ("icon_16x16@2x.png", 32),
            ("icon_32x32.png", 32),
            ("icon_32x32@2x.png", 64),
            ("icon_128x128.png", 128),
            ("icon_128x128@2x.png", 256),
            ("icon_256x256.png", 256),
            ("icon_256x256@2x.png", 512),
            ("icon_512x512.png", 512),
            ("icon_512x512@2x.png", 1024),
        ]
        for filename, px in sizes:
            subprocess.run(
                ["sips", "-z", str(px), str(px), str(base_png), "--out", str(iconset / filename)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out_icns)], check=True)


def build_app() -> Path:
    if APP_BUNDLE.exists():
        shutil.rmtree(APP_BUNDLE)

    contents = APP_BUNDLE / "Contents"
    macos_dir = contents / "MacOS"
    res_dir = contents / "Resources"
    macos_dir.mkdir(parents=True)
    res_dir.mkdir(parents=True)

    # 1. Compile native Swift launcher binary
    binary = macos_dir / "AdvisorPrepLauncher"
    subprocess.run(
        ["swiftc", "-O", "-framework", "AppKit", str(SWIFT_SRC), "-o", str(binary)],
        check=True,
    )

    # 2. Generate crisp multi-resolution AppIcon.icns from icon.svg
    with tempfile.TemporaryDirectory() as td:
        master_png = Path(td) / "icon_1024.png"
        render_svg_to_png(SVG_PATH, master_png, size=1024)
        build_icns(master_png, res_dir / "AppIcon.icns")
        # Also save a 512px PNG preview inside Resources if ever needed
        shutil.copy2(SVG_PATH, res_dir / "icon.svg")

    # 3. Write Info.plist
    plist = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": APP_NAME,
        "CFBundleExecutable": "AdvisorPrepLauncher",
        "CFBundleIconFile": "AppIcon",
        "CFBundleIdentifier": "com.advisorprep.launcher",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "0.2.0",
        "CFBundleVersion": "2",
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
        "AdvisorPrepProjectRoot": str(ROOT),
    }
    with (contents / "Info.plist").open("wb") as f:
        plistlib.dump(plist, f)

    # 4. Ad-hoc sign so macOS launches it smoothly without signature errors
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(APP_BUNDLE)], check=True)

    print(f"Built {APP_BUNDLE}")
    return APP_BUNDLE


if __name__ == "__main__":
    build_app()
