"""CryptoBot-style hero banners for NoriX (Pillow)."""

from __future__ import annotations

import io
import math
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Telegram-friendly square-ish hero
W, H = 1080, 1080

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"

# Telegram wallet banner size
WALLET_W, WALLET_H = 1080, 640


def _try_font(path: Path, size: int, index: int = 0) -> ImageFont.FreeTypeFont | None:
    if not path.exists():
        return None
    try:
        return ImageFont.truetype(str(path), size, index=index)
    except Exception:
        try:
            return ImageFont.truetype(str(path), size)
        except Exception:
            return None


@lru_cache(maxsize=8)
def _fonts_sized(title_size: int, brand_size: int = 36) -> dict[str, ImageFont.ImageFont]:
    candidates_title = [
        (Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"), 0, title_size),
        (Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"), 0, title_size),
        (Path("/Library/Fonts/Arial Bold.ttf"), 0, title_size),
        (Path("/System/Library/Fonts/HelveticaNeue.ttc"), 1, title_size),
        (Path("/System/Library/Fonts/SFNS.ttf"), 0, title_size),
        (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"), 0, title_size),
        (FONTS_DIR / "Outfit-ExtraBold.ttf", 0, title_size),
    ]
    candidates_brand = [
        (Path("/System/Library/Fonts/Supplemental/Arial.ttf"), 0, brand_size),
        (Path("/System/Library/Fonts/HelveticaNeue.ttc"), 0, brand_size),
        (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), 0, brand_size),
        (FONTS_DIR / "Outfit-SemiBold.ttf", 0, brand_size),
    ]
    title = ImageFont.load_default()
    for path, idx, size in candidates_title:
        f = _try_font(path, size, idx)
        if f is not None:
            title = f
            break
    brand = title
    for path, idx, size in candidates_brand:
        f = _try_font(path, size, idx)
        if f is not None:
            brand = f
            break
    return {"title": title, "brand": brand}


def _fonts() -> dict[str, ImageFont.ImageFont]:
    return _fonts_sized(74, 36)


def _center_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    *,
    font: ImageFont.ImageFont,
    cx: int,
    cy: int,
    fill,
) -> tuple[int, int, int, int]:
    """Draw text truly centered at (cx, cy). Returns bbox (x0,y0,x1,y1)."""
    try:
        draw.text((cx, cy), text, font=font, fill=fill, anchor="mm")
        bb = draw.textbbox((cx, cy), text, font=font, anchor="mm")
        return bb
    except TypeError:
        # older Pillow without anchor
        bb = draw.textbbox((0, 0), text, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        x = cx - tw // 2 - bb[0]
        y = cy - th // 2 - bb[1]
        draw.text((x, y), text, font=font, fill=fill)
        return (x + bb[0], y + bb[1], x + bb[2], y + bb[3])


# Bust Redis/Telegram file_id caches when wallet art/render changes.
WALLET_BANNER_CACHE_VER = "v5"


@lru_cache(maxsize=64)
def render_wallet_banner(*, balance: str, subtitle: str = "доступно") -> bytes:
    """NoriX wallet hero — calm mint card with a single live balance.

    Procedural only: never composites onto a PNG with baked-in ``$1.00``
    (that caused the double $0/$1 ghost). Bytes are LRU-cached per balance.
    """
    return _render_wallet_banner_procedural(balance=balance, subtitle=subtitle)


def _wallet_font(size: int, *, bold: bool = False, cyrillic: bool = False) -> ImageFont.ImageFont:
    """Prefer Outfit (gift-check parity); Cyrillic falls back to system Unicode."""
    if cyrillic:
        # Outfit has no Cyrillic — use Unicode-capable faces for «ДОСТУПНО».
        return (
            _try_font(Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"), size)
            or _try_font(Path("/System/Library/Fonts/Supplemental/Arial.ttf"), size)
            or _try_font(Path("/Library/Fonts/Arial Unicode.ttf"), size)
            or _try_font(Path("/System/Library/Fonts/HelveticaNeue.ttc"), size, 0)
            or _try_font(Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), size)
            or ImageFont.load_default()
        )
    if bold:
        return (
            _try_font(FONTS_DIR / "Outfit-ExtraBold.ttf", size)
            or _try_font(Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"), size)
            or _try_font(Path("/System/Library/Fonts/HelveticaNeue.ttc"), size, 1)
            or _try_font(Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"), size)
            or ImageFont.load_default()
        )
    return (
        _try_font(FONTS_DIR / "Outfit-Medium.ttf", size)
        or _try_font(FONTS_DIR / "Outfit-SemiBold.ttf", size)
        or _try_font(Path("/System/Library/Fonts/Supplemental/Arial.ttf"), size)
        or _try_font(Path("/System/Library/Fonts/HelveticaNeue.ttc"), size, 0)
        or _try_font(Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), size)
        or ImageFont.load_default()
    )


def _render_wallet_banner_procedural(*, balance: str, subtitle: str = "доступно") -> bytes:
    """Premium calm wallet card — gift-check language, no coins / crown / particles."""
    # Match gift-check card: supersample then LANCZOS; frame redrawn at 1×.
    ss = 2
    ww, hh = WALLET_W * ss, WALLET_H * ss

    def s(v: float | int) -> int:
        return int(round(v * ss))

    bg = (8, 12, 14)
    glow_c = (28, 92, 68)
    glow_soft = (52, 140, 102)
    mint = (124, 255, 178)
    mint_dim = (90, 220, 150)
    white = (255, 255, 255)
    grey = (180, 190, 198)
    grey_dim = (120, 130, 140)

    # Soft radial atmosphere (not neon bloom)
    base = Image.new("RGB", (ww, hh), bg).convert("RGBA")
    spots = Image.new("RGBA", (ww, hh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(spots)
    cx, cy = ww // 2, hh // 2 + s(4)
    sd.ellipse(
        [cx - s(560), cy - s(320), cx + s(560), cy + s(320)],
        fill=(*glow_c, 220),
    )
    sd.ellipse(
        [cx - s(340), cy - s(210), cx + s(340), cy + s(210)],
        fill=(*glow_soft, 145),
    )
    sd.ellipse(
        [cx - s(170), cy - s(110), cx + s(170), cy + s(110)],
        fill=(72, 175, 130, 65),
    )
    base = Image.alpha_composite(base, spots.filter(ImageFilter.GaussianBlur(s(88))))

    # Subtle diamond mesh — denser toward edges (gift-check texture)
    mesh = Image.new("RGBA", (ww, hh), (0, 0, 0, 0))
    md = ImageDraw.Draw(mesh)
    step, diamond = s(48), s(6)
    for row, y in enumerate(range(-s(12), hh + s(24), step)):
        ox = (step // 2) if row % 2 else 0
        for x in range(-s(12), ww + s(24), step):
            px = x + ox
            nx = abs(px - cx) / (ww * 0.48)
            ny = abs(y - cy) / (hh * 0.48)
            dist = min(1.0, (nx * nx + ny * ny) ** 0.5)
            alpha = int(16 + dist * 28)
            md.polygon(
                [(px, y - diamond), (px + diamond, y), (px, y + diamond), (px - diamond, y)],
                outline=(190, 255, 220, alpha),
            )
    base = Image.alpha_composite(base, mesh.filter(ImageFilter.GaussianBlur(0.35 * ss)))

    ui = Image.new("RGBA", (ww, hh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ui)

    brand_font = _wallet_font(s(30), bold=True)
    sub_font = _wallet_font(s(18))
    pill_font = _wallet_font(s(20), cyrillic=True)
    foot_font = _wallet_font(s(16))

    # Top-left: NORIX / WALLET (gift-check hierarchy)
    brand_x, brand_y = s(52), s(46)
    draw.text((brand_x, brand_y), "NORIX", font=brand_font, fill=(*mint, 255))
    try:
        bb = draw.textbbox((brand_x, brand_y), "NORIX", font=brand_font)
        brand_w = bb[2] - bb[0]
        brand_bot = bb[3]
    except Exception:
        brand_w, brand_bot = s(120), brand_y + s(28)
    rule_y = brand_bot + s(7)
    draw.line(
        [(brand_x, rule_y), (brand_x + max(brand_w, s(92)), rule_y)],
        fill=(*mint, 190),
        width=max(1, s(1.5)),
    )
    draw.text(
        (brand_x, rule_y + s(10)),
        "WALLET",
        font=sub_font,
        fill=(*grey, 225),
    )

    bal = balance.strip() or "$0.00"
    bal_size = 168 if len(bal) <= 6 else 132 if len(bal) <= 9 else 108 if len(bal) <= 12 else 86
    bal_font = _wallet_font(s(bal_size), bold=True)
    bal_cy = hh // 2 - s(10)

    # Soft shadow under amount (no neon halo)
    shadow = Image.new("RGBA", (ww, hh), (0, 0, 0, 0))
    sg = ImageDraw.Draw(shadow)
    _center_text(sg, bal, font=bal_font, cx=cx + s(2), cy=bal_cy + s(5), fill=(0, 0, 0, 130))
    base = Image.alpha_composite(base, shadow.filter(ImageFilter.GaussianBlur(s(7))))
    _center_text(draw, bal, font=bal_font, cx=cx, cy=bal_cy, fill=(*white, 255))

    label = (subtitle or "доступно").upper()
    sb = draw.textbbox((0, 0), label, font=pill_font)
    sw, sh = sb[2] - sb[0], sb[3] - sb[1]
    pad_x, pad_y = s(30), s(11)
    pill_w, pill_h = sw + pad_x * 2, sh + pad_y * 2
    pill_cy = bal_cy + s(bal_size) // 2 + s(48)
    pill_x0 = cx - pill_w // 2
    pill_y0 = pill_cy - pill_h // 2
    draw.rounded_rectangle(
        [pill_x0, pill_y0, pill_x0 + pill_w, pill_y0 + pill_h],
        radius=pill_h // 2,
        fill=(6, 14, 12, 230),
        outline=(*mint, 210),
        width=max(1, s(1.5)),
    )
    _center_text(draw, label, font=pill_font, cx=cx, cy=pill_cy, fill=(*white, 250))

    # Faint bottom watermark
    _center_text(
        draw,
        "NORIX",
        font=foot_font,
        cx=cx,
        cy=hh - s(42),
        fill=(*grey_dim, 150),
    )

    out = Image.alpha_composite(base, ui)
    out = out.resize((WALLET_W, WALLET_H), Image.Resampling.LANCZOS).convert("RGBA")

    # Crisp 1× mint frame (outer + hairline)
    fd = ImageDraw.Draw(out)
    pad, radius, bw = 16, 22, 2
    inset = bw // 2
    fd.rounded_rectangle(
        [pad + inset, pad + inset, WALLET_W - pad - 1 - inset, WALLET_H - pad - 1 - inset],
        radius=radius,
        outline=(*mint, 250),
        width=bw,
    )
    fd.rounded_rectangle(
        [pad + 5, pad + 5, WALLET_W - pad - 6, WALLET_H - pad - 6],
        radius=radius - 4,
        outline=(*mint_dim, 80),
        width=1,
    )

    buf = io.BytesIO()
    out.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


def _radial_bg(
    size: tuple[int, int],
    center: tuple[int, int, int],
    edge: tuple[int, int, int],
) -> Image.Image:
    """Fast radial fill via layered ellipses + blur."""
    w, h = size
    img = Image.new("RGB", size, edge)
    draw = ImageDraw.Draw(img)
    cx, cy = w // 2, int(h * 0.42)
    steps = 48
    max_r = int(math.hypot(w, h) * 0.75)
    for i in range(steps, 0, -1):
        t = i / steps
        c = _lerp(center, edge, t)
        r = int(max_r * t)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=c)
    return img.filter(ImageFilter.GaussianBlur(28))


def _sunburst(base: Image.Image, color: tuple[int, int, int, int], rays: int = 28) -> Image.Image:
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    cx, cy = base.size[0] / 2, base.size[1] * 0.42
    r = max(base.size) * 0.95
    for i in range(rays):
        a0 = (i / rays) * math.tau
        a1 = a0 + (math.tau / rays) * 0.35
        pts = [
            (cx, cy),
            (cx + math.cos(a0) * r, cy + math.sin(a0) * r),
            (cx + math.cos(a1) * r, cy + math.sin(a1) * r),
        ]
        draw.polygon(pts, fill=color)
    soft = overlay.filter(ImageFilter.GaussianBlur(18))
    out = base.convert("RGBA")
    out = Image.alpha_composite(out, soft)
    return out


def _ring(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, width: int, fill) -> None:
    bbox = [cx - r, cy - r, cx + r, cy + r]
    draw.arc(bbox, start=-40, end=220, fill=fill, width=width)


def _n_mark(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int) -> None:
    """NoriX mark: mint disc + centered N letter (not stroke polyline)."""
    mint_dim = (48, 160, 110)
    cream = (255, 255, 255, 255)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255, 255))
    inner = int(r * 0.88)
    draw.ellipse(
        [cx - inner, cy - inner, cx + inner, cy + inner],
        fill=(*mint_dim, 255),
    )
    n_size = max(28, int(r * 0.95))
    n_font = _fonts_sized(n_size, n_size)["title"]
    _center_text(draw, "N", font=n_font, cx=cx, cy=cy - max(2, r // 30), fill=cream)


def _check_pill(draw: ImageDraw.ImageDraw, cx: int, cy: int) -> None:
    w, h = 92, 48
    x0, y0 = cx - w // 2, cy - h // 2
    draw.rounded_rectangle([x0, y0, x0 + w, y0 + h], radius=24, fill=(255, 255, 255, 255))
    pts = [
        (cx - 16, cy + 2),
        (cx - 4, cy + 12),
        (cx + 18, cy - 12),
    ]
    draw.line(pts, fill=(48, 160, 110, 255), width=7)


def render_banner(*, title: str, kind: str = "setup") -> bytes:
    """NoriX hero banners — dark mint field (not CB blue)."""
    mint = (124, 255, 178)
    # deep nori greens / charcoal
    if kind == "checks":
        center, edge = (28, 72, 58), (6, 12, 14)
    else:
        center, edge = (36, 90, 72), (5, 10, 12)

    bg = _radial_bg((W, H), center, edge)
    img = _sunburst(bg, (*mint, 18), rays=30)

    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    cx, cy = W // 2, int(H * 0.40)
    for i, alpha in ((210, 35), (195, 60), (180, 95)):
        _ring(draw, cx, cy, i, 6, (*mint, alpha))

    _n_mark(draw, cx, cy, 118)
    _check_pill(draw, cx, cy + 118)

    fonts = _fonts()
    title = title.strip()
    ty = int(H * 0.62)
    _center_text(draw, title, font=fonts["title"], cx=cx, cy=ty + 3, fill=(0, 0, 0, 100))
    _center_text(draw, title, font=fonts["title"], cx=cx, cy=ty, fill=(244, 247, 251, 255))

    _center_text(
        draw,
        "NoriX",
        font=fonts["brand"],
        cx=cx,
        cy=int(H * 0.88),
        fill=(*mint, 180),
    )

    out = Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_onboard_slide(step: int) -> bytes:
    """Distinct CryptoBot-style onboarding heroes (1080×1080)."""
    mint = (124, 255, 178)
    cream = (244, 247, 251)
    if step == 2:
        # Receive / send — dual arrows
        center, edge = (28, 70, 58), (5, 10, 12)
        title = "Получай · Отправляй"
    elif step == 3:
        center, edge = (32, 64, 52), (6, 12, 14)
        title = "Чеки за секунду"
    else:
        center, edge = (36, 90, 72), (5, 10, 12)
        title = "Твой кошелёк"

    bg = _radial_bg((W, H), center, edge)
    img = _sunburst(bg, (*mint, 18), rays=28)
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx, cy = W // 2, int(H * 0.38)

    for i, alpha in ((210, 35), (195, 60), (180, 95)):
        _ring(draw, cx, cy, i, 6, (*mint, alpha))

    if step == 2:
        # dual action discs
        for dx, glyph_up in ((-90, False), (90, True)):
            x = cx + dx
            draw.ellipse([x - 70, cy - 70, x + 70, cy + 70], fill=(255, 255, 255, 255))
            draw.ellipse([x - 58, cy - 58, x + 58, cy + 58], fill=(42, 150, 108, 255))
            if glyph_up:
                draw.rounded_rectangle([x - 6, cy - 8, x + 6, cy + 28], radius=4, fill=(*cream, 255))
                draw.polygon([(x, cy - 32), (x - 22, cy - 4), (x + 22, cy - 4)], fill=(*cream, 255))
            else:
                draw.rounded_rectangle([x - 6, cy - 28, x + 6, cy + 8], radius=4, fill=(*cream, 255))
                draw.polygon([(x, cy + 32), (x - 22, cy + 4), (x + 22, cy + 4)], fill=(*cream, 255))
    elif step == 3:
        # ticket + plus
        draw.rounded_rectangle([cx - 90, cy - 70, cx + 90, cy + 70], radius=22, fill=(255, 255, 255, 255))
        draw.rounded_rectangle([cx - 78, cy - 58, cx + 78, cy + 58], radius=18, fill=(42, 150, 108, 255))
        draw.line([(cx - 78, cy), (cx + 78, cy)], fill=(255, 255, 255, 200), width=4)
        draw.ellipse([cx - 14, cy - 14, cx - 2, cy - 2], fill=(255, 255, 255, 255))
        draw.rounded_rectangle([cx + 40, cy - 100, cx + 100, cy - 40], radius=30, fill=(*mint, 255))
        draw.rounded_rectangle([cx + 66, cy - 88, cx + 74, cy - 52], radius=3, fill=(10, 30, 24, 255))
        draw.rounded_rectangle([cx + 52, cy - 74, cx + 88, cy - 66], radius=3, fill=(10, 30, 24, 255))
    else:
        _n_mark(draw, cx, cy, 118)
        _check_pill(draw, cx, cy + 118)

    fonts = _fonts()
    ty = int(H * 0.62)
    _center_text(draw, title, font=fonts["title"], cx=cx, cy=ty + 3, fill=(0, 0, 0, 100))
    _center_text(draw, title, font=fonts["title"], cx=cx, cy=ty, fill=(*cream, 255))
    _center_text(
        draw, "NoriX", font=fonts["brand"], cx=cx, cy=int(H * 0.88), fill=(*mint, 180)
    )

    out = Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_send_confirm(*, amount: str, symbol: str, dest: str) -> bytes:
    """Compact send-confirm hero (1080×640) — matches wallet neon language."""
    ww, hh = 1080, 640
    neon = (0, 255, 136)
    cream = (255, 255, 255)

    img = Image.new("RGB", (ww, hh), (2, 4, 6))
    gd = ImageDraw.Draw(img)
    for y in range(hh):
        t = y / (hh - 1)
        gd.line(
            [(0, y), (ww, y)],
            fill=(int(2 + 8 * t * t), int(4 + 20 * t * t), int(6 + 16 * t * t)),
        )
    base = img.convert("RGBA")
    glow = Image.new("RGBA", (ww, hh), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([ww // 2 - 280, 40, ww // 2 + 280, 420], fill=(*neon, 70))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(55)))

    ui = Image.new("RGBA", (ww, hh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ui)
    draw.rounded_rectangle(
        [140, 50, ww - 140, hh - 60],
        radius=36,
        fill=(10, 24, 20, 95),
        outline=(*neon, 80),
        width=2,
    )
    cx = ww // 2
    title_f = _fonts_sized(36, 28)["brand"]
    bal_f = _fonts_sized(96 if len(amount) <= 8 else 72, 28)["title"]
    sub_f = _fonts_sized(24, 24)["brand"]
    _center_text(draw, "Отправить", font=title_f, cx=cx, cy=140, fill=(*cream, 220))
    line = f"{amount} {symbol}".strip()
    _center_text(draw, line, font=bal_f, cx=cx, cy=280, fill=(*cream, 255))
    dest_short = dest if len(dest) <= 28 else dest[:12] + "…" + dest[-10:]
    _center_text(draw, dest_short, font=sub_f, cx=cx, cy=400, fill=(*neon, 200))
    _center_text(draw, "NoriX", font=title_f, cx=cx, cy=520, fill=(*cream, 200))

    out = Image.alpha_composite(base, ui).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
