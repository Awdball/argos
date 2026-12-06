"""Build Chromium, Firefox, and Safari MV3 packages for the Argos WebExtension."""

import json
from pathlib import Path
import shutil
import struct
import zipfile
import zlib

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"


def make_png(size: int, bg_rgb=(154, 74, 12), fg_rgb=(255, 255, 255)) -> bytes:
    """Create a crisp deterministic solid-badge PNG icon with a centered emblem."""
    rows = []
    pad = max(2, size // 5)
    for y in range(size):
        row = bytearray([0])  # filter type 0
        for x in range(size):
            in_box = pad <= x < (size - pad) and pad <= y < (size - pad)
            border = (
                in_box
                and (x < pad + max(1, size // 12) or x >= size - pad - max(1, size // 12)
                     or y < pad + max(1, size // 12) or y >= size - pad - max(1, size // 12))
            )
            r, g, b = fg_rgb if border else bg_rgb
            row.extend((r, g, b, 255))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def base_manifest() -> dict:
    return {
        "manifest_version": 3,
        "name": "Argos Watch & Wishlist",
        "version": "2.0.0",
        "description": "Save product pages and items to your Argos watchlist and wishlists in one click.",
        "icons": {
            "16": "icons/icon-16.png",
            "48": "icons/icon-48.png",
            "128": "icons/icon-128.png",
        },
        "action": {
            "default_title": "Add to Argos",
            "default_popup": "popup.html",
            "default_icon": {
                "16": "icons/icon-16.png",
                "48": "icons/icon-48.png",
            },
        },
        "permissions": ["activeTab", "tabs", "scripting", "storage", "contextMenus"],
        "host_permissions": [
            "https://argos.awdball.com/*",
            "http://localhost:8080/*",
        ],
    }


def write_target(target_name: str, manifest: dict) -> None:
    out = DIST / target_name
    if out.exists():
        shutil.rmtree(out)
    (out / "icons").mkdir(parents=True, exist_ok=True)
    for size in (16, 48, 128):
        (out / "icons" / f"icon-{size}.png").write_bytes(make_png(size))
    for fname in ("background.js", "popup.html", "popup.js"):
        shutil.copy2(ROOT / fname, out / fname)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    zip_path = DIST / f"argos-extension-{target_name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(out.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(out))


def build_all() -> None:
    DIST.mkdir(parents=True, exist_ok=True)

    chrome_m = base_manifest()
    chrome_m["background"] = {"service_worker": "background.js", "type": "module"}
    write_target("chrome", chrome_m)

    firefox_m = base_manifest()
    firefox_m["background"] = {"scripts": ["background.js"], "type": "module"}
    firefox_m["browser_specific_settings"] = {
        "gecko": {
            "id": "argos@awdball.com",
            "strict_min_version": "121.0",
        }
    }
    write_target("firefox", firefox_m)

    safari_m = base_manifest()
    safari_m["background"] = {"service_worker": "background.js", "persistent": False}
    write_target("safari", safari_m)


if __name__ == "__main__":
    build_all()
    print("Built Chrome, Firefox, and Safari WebExtension bundles in extension/dist/")
