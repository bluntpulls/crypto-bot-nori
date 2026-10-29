#!/usr/bin/env python3
"""Generate cohesive NoriX mint custom-emoji WEBP set (100×100)."""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "app" / "bot" / "assets" / "emoji"
SIZE = 100

MINT = (124, 255, 178, 255)
MINT_DIM = (48, 180, 120, 255)
TEAL = (72, 210, 190, 255)
CREAM = (244, 247, 251, 255)
CORAL = (255, 120, 120, 255)
GOLD = (255, 214, 120, 255)


def blank() -> Image.Image:
    return Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))


def soft_disc(color: tuple[int, int, int, int], r: int = 44) -> Image.Image:
    img = blank()
    d = ImageDraw.Draw(img)
    c = SIZE // 2
    d.ellipse([c - r, c - r, c + r, c + r], fill=color)
    return img


def save(name: str, img: Image.Image) -> None:
    path = OUT / f"{name}.webp"
    img.save(path, "WEBP", lossless=True, quality=100)


def icon_arrow_down() -> Image.Image:
    base = soft_disc(MINT_DIM)
    d = ImageDraw.Draw(base)
    c = 50
    d.rounded_rectangle([c - 5, 28, c + 5, 58], radius=4, fill=CREAM)
    d.polygon([(c, 72), (c - 18, 52), (c + 18, 52)], fill=CREAM)
    return base


def icon_arrow_up() -> Image.Image:
    base = soft_disc(MINT_DIM)
    d = ImageDraw.Draw(base)
    c = 50
    d.rounded_rectangle([c - 5, 42, c + 5, 72], radius=4, fill=CREAM)
    d.polygon([(c, 28), (c - 18, 48), (c + 18, 48)], fill=CREAM)
    return base


def icon_wallet() -> Image.Image:
    base = soft_disc((28, 48, 42, 255))
    d = ImageDraw.Draw(base)
    d.rounded_rectangle([24, 34, 76, 70], radius=10, fill=MINT)
    d.rounded_rectangle([24, 34, 76, 48], radius=8, fill=TEAL)
    d.ellipse([44, 48, 56, 60], fill=(20, 40, 35, 255))
    d.ellipse([47, 51, 53, 57], fill=MINT)
    return base


def icon_checks() -> Image.Image:
    base = soft_disc((32, 42, 55, 255))
    d = ImageDraw.Draw(base)
    d.rounded_rectangle([28, 30, 72, 72], radius=8, fill=MINT)
    d.line([(28, 50), (72, 50)], fill=MINT_DIM, width=3)
    d.ellipse([24, 44, 36, 56], fill=(32, 42, 55, 255))
    d.ellipse([64, 44, 76, 56], fill=(32, 42, 55, 255))
    d.rounded_rectangle([38, 36, 62, 40], radius=2, fill=MINT_DIM)
    d.rounded_rectangle([38, 58, 58, 62], radius=2, fill=MINT_DIM)
    return base


def icon_create_check() -> Image.Image:
    base = soft_disc(MINT_DIM)
    d = ImageDraw.Draw(base)
    d.rounded_rectangle([45, 28, 55, 72], radius=4, fill=CREAM)
    d.rounded_rectangle([28, 45, 72, 55], radius=4, fill=CREAM)
    return base


def icon_ok() -> Image.Image:
    base = soft_disc(MINT_DIM)
    d = ImageDraw.Draw(base)
    d.line([(30, 52), (44, 66), (72, 34)], fill=CREAM, width=8)
    return base


def icon_fail() -> Image.Image:
    base = soft_disc((180, 70, 80, 255))
    d = ImageDraw.Draw(base)
    d.line([(34, 34), (66, 66)], fill=CREAM, width=8)
    d.line([(66, 34), (34, 66)], fill=CREAM, width=8)
    return base


def icon_history() -> Image.Image:
    base = soft_disc((36, 48, 62, 255))
    d = ImageDraw.Draw(base)
    d.rounded_rectangle([30, 52, 40, 70], radius=3, fill=MINT)
    d.rounded_rectangle([45, 38, 55, 70], radius=3, fill=TEAL)
    d.rounded_rectangle([60, 28, 70, 70], radius=3, fill=MINT)
    return base


def icon_settings() -> Image.Image:
    base = soft_disc((40, 48, 58, 255))
    d = ImageDraw.Draw(base)
    c = 50
    d.ellipse([c - 12, c - 12, c + 12, c + 12], outline=MINT, width=6)
    d.ellipse([c - 5, c - 5, c + 5, c + 5], fill=MINT)
    for a in range(0, 360, 45):
        rad = math.radians(a)
        d.line(
            [
                (c + math.cos(rad) * 18, c + math.sin(rad) * 18),
                (c + math.cos(rad) * 28, c + math.sin(rad) * 28),
            ],
            fill=MINT,
            width=6,
        )
    return base


def icon_open_app() -> Image.Image:
    base = soft_disc(MINT_DIM)
    d = ImageDraw.Draw(base)
    c = 50
    d.polygon([(c, 22), (c + 8, 42), (c, 48), (c - 8, 42)], fill=CREAM)
    d.polygon([(c, 78), (c + 8, 58), (c, 52), (c - 8, 58)], fill=CREAM)
    d.polygon([(22, c), (42, c + 8), (48, c), (42, c - 8)], fill=CREAM)
    d.polygon([(78, c), (58, c + 8), (52, c), (58, c - 8)], fill=CREAM)
    d.ellipse([c - 6, c - 6, c + 6, c + 6], fill=CREAM)
    return base


def icon_refresh() -> Image.Image:
    base = soft_disc((36, 52, 48, 255))
    d = ImageDraw.Draw(base)
    d.arc([28, 28, 72, 72], start=40, end=300, fill=MINT, width=7)
    d.polygon([(68, 28), (78, 42), (62, 44)], fill=MINT)
    return base


def icon_privacy() -> Image.Image:
    base = soft_disc((40, 48, 58, 255))
    d = ImageDraw.Draw(base)
    d.ellipse([28, 38, 72, 62], outline=MINT, width=5)
    d.ellipse([42, 42, 58, 58], fill=MINT)
    d.ellipse([46, 46, 54, 54], fill=(40, 48, 58, 255))
    return base


def icon_magic() -> Image.Image:
    base = soft_disc((40, 55, 70, 255))
    d = ImageDraw.Draw(base)
    d.polygon([(58, 24), (40, 50), (50, 50), (42, 76), (66, 44), (54, 44)], fill=GOLD)
    return base


def icon_assets() -> Image.Image:
    base = soft_disc((36, 48, 42, 255))
    d = ImageDraw.Draw(base)
    d.ellipse([30, 30, 70, 70], outline=MINT, width=6)
    d.rounded_rectangle([47, 36, 53, 64], radius=2, fill=MINT)
    d.rounded_rectangle([40, 40, 60, 46], radius=2, fill=MINT)
    return base


def icon_address() -> Image.Image:
    base = soft_disc((40, 48, 58, 255))
    d = ImageDraw.Draw(base)
    d.ellipse([34, 26, 66, 58], outline=MINT, width=6)
    d.polygon([(50, 74), (36, 52), (64, 52)], fill=MINT)
    d.ellipse([44, 36, 56, 48], fill=MINT)
    return base


def icon_copy() -> Image.Image:
    base = soft_disc((36, 48, 58, 255))
    d = ImageDraw.Draw(base)
    d.rounded_rectangle([34, 34, 62, 66], radius=6, outline=MINT, width=5)
    d.rounded_rectangle([42, 28, 70, 58], radius=6, fill=(36, 48, 58, 255), outline=MINT, width=5)
    return base


def icon_qr() -> Image.Image:
    base = soft_disc((36, 48, 58, 255))
    d = ImageDraw.Draw(base)
    for x, y in ((30, 30), (54, 30), (30, 54)):
        d.rounded_rectangle([x, y, x + 16, y + 16], radius=3, outline=MINT, width=4)
        d.rectangle([x + 5, y + 5, x + 11, y + 11], fill=MINT)
    d.rectangle([54, 54, 58, 58], fill=MINT)
    d.rectangle([62, 54, 70, 58], fill=MINT)
    d.rectangle([54, 62, 58, 70], fill=MINT)
    d.rectangle([62, 62, 70, 70], fill=MINT)
    return base


def icon_exchange() -> Image.Image:
    base = soft_disc((36, 48, 58, 255))
    d = ImageDraw.Draw(base)
    d.arc([28, 32, 72, 60], start=200, end=20, fill=MINT, width=6)
    d.polygon([(68, 28), (78, 40), (64, 42)], fill=MINT)
    d.arc([28, 40, 72, 68], start=20, end=200, fill=TEAL, width=6)
    d.polygon([(32, 72), (22, 60), (36, 58)], fill=TEAL)
    return base


def icon_warn() -> Image.Image:
    base = soft_disc((70, 55, 20, 255))
    d = ImageDraw.Draw(base)
    d.polygon([(50, 24), (74, 72), (26, 72)], fill=GOLD)
    d.rounded_rectangle([47, 40, 53, 56], radius=2, fill=(40, 30, 10, 255))
    d.ellipse([46, 60, 54, 68], fill=(40, 30, 10, 255))
    return base


def icon_star() -> Image.Image:
    base = soft_disc((55, 48, 20, 255))
    d = ImageDraw.Draw(base)
    pts = []
    for i in range(5):
        a = math.radians(-90 + i * 72)
        pts.append((50 + math.cos(a) * 28, 50 + math.sin(a) * 28))
        a2 = math.radians(-90 + i * 72 + 36)
        pts.append((50 + math.cos(a2) * 12, 50 + math.sin(a2) * 12))
    d.polygon(pts, fill=GOLD)
    return base


def icon_fire() -> Image.Image:
    base = soft_disc((60, 35, 30, 255))
    d = ImageDraw.Draw(base)
    d.ellipse([32, 36, 68, 74], fill=CORAL)
    d.polygon([(50, 22), (62, 48), (50, 42), (38, 48)], fill=GOLD)
    d.ellipse([42, 50, 58, 68], fill=GOLD)
    return base


def icon_wait() -> Image.Image:
    base = soft_disc((40, 48, 58, 255))
    d = ImageDraw.Draw(base)
    d.ellipse([28, 28, 72, 72], outline=MINT, width=6)
    d.line([(50, 50), (50, 36)], fill=MINT, width=5)
    d.line([(50, 50), (62, 56)], fill=TEAL, width=5)
    d.ellipse([46, 46, 54, 54], fill=CREAM)
    return base


def icon_invite() -> Image.Image:
    base = soft_disc(MINT_DIM)
    d = ImageDraw.Draw(base)
    d.polygon([(26, 38), (50, 54), (74, 38), (74, 68), (26, 68)], fill=CREAM)
    d.polygon([(26, 38), (50, 54), (74, 38)], fill=MINT)
    return base


def icon_back() -> Image.Image:
    base = soft_disc((40, 48, 58, 255))
    d = ImageDraw.Draw(base)
    d.polygon([(58, 28), (34, 50), (58, 72)], fill=MINT)
    d.rounded_rectangle([48, 44, 72, 56], radius=4, fill=MINT)
    return base


def icon_letter(ch: str, bg: tuple[int, int, int, int], fg=CREAM) -> Image.Image:
    base = soft_disc(bg)
    d = ImageDraw.Draw(base)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 42)
    except Exception:
        font = ImageFont.load_default()
    bb = d.textbbox((0, 0), ch, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    d.text(((SIZE - tw) // 2 - bb[0], (SIZE - th) // 2 - bb[1] - 2), ch, font=font, fill=fg)
    return base


ICONS: dict[str, callable] = {
    "wallet": icon_wallet,
    "deposit": icon_arrow_down,
    "withdraw": icon_arrow_up,
    "checks": icon_checks,
    "create_check": icon_create_check,
    "my_checks": icon_checks,
    "ok": icon_ok,
    "fail": icon_fail,
    "check": icon_ok,
    "usdt": lambda: icon_letter("₮", MINT_DIM),
    "usdc": lambda: icon_letter("$", (50, 100, 180, 255)),
    "sol": lambda: icon_letter("S", (120, 80, 200, 255)),
    "eth": lambda: icon_letter("Ξ", (90, 110, 180, 255)),
    "bnb": lambda: icon_letter("B", (180, 140, 40, 255)),
    "matic": lambda: icon_letter("M", (140, 80, 200, 255)),
    "star": icon_star,
    "fire": icon_fire,
    "copy": icon_copy,
    "qr": icon_qr,
    "settings": icon_settings,
    "history": icon_history,
    "assets": icon_assets,
    "open_app": icon_open_app,
    "warn": icon_warn,
    "magic": icon_magic,
    "refresh": icon_refresh,
    "address": icon_address,
    "exchange": icon_exchange,
    "wait": icon_wait,
    "privacy": icon_privacy,
    "invite": icon_invite,
    "back": icon_back,
    "net_ethereum": lambda: icon_letter("E", (90, 110, 180, 255)),
    "net_bsc": lambda: icon_letter("B", (180, 140, 40, 255)),
    "net_polygon": lambda: icon_letter("P", (140, 80, 200, 255)),
    "net_arbitrum": lambda: icon_letter("A", (60, 120, 220, 255)),
    "net_base": lambda: icon_letter("◌", (80, 120, 200, 255)),
    "net_solana": lambda: icon_letter("S", (120, 80, 200, 255)),
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, fn in ICONS.items():
        save(name, fn())
        print(name)
    print(f"wrote {len(ICONS)} icons → {OUT}")


if __name__ == "__main__":
    main()
