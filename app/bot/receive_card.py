"""Premium deposit QR card (address + branded NORI mint frame)."""

from __future__ import annotations

import io
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from qrcode.image.pil import PilImage

W, H = 1080, 1080
MINT = (0, 255, 136)
MINT_DIM = (16, 140, 95)
CREAM = (244, 247, 251)
MUTED = (160, 175, 168)
BG0 = (2, 4, 6)
BG1 = (12, 40, 32)

FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    paths = [
        Path(
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
            if bold
            else "/System/Library/Fonts/Supplemental/Arial.ttf"
        ),
        Path("/System/Library/Fonts/HelveticaNeue.ttc"),
        FONTS_DIR / ("Outfit-ExtraBold.ttf" if bold else "Outfit-SemiBold.ttf"),
        Path(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        ),
    ]
    for p in paths:
        if not p.exists():
            continue
        try:
            return ImageFont.truetype(str(p), size, index=1 if p.suffix == ".ttc" and bold else 0)
        except Exception:
            try:
                return ImageFont.truetype(str(p), size)
            except Exception:
                continue
    return ImageFont.load_default()


def render_receive_qr(
    *,
    address: str,
    symbol: str,
    network_name: str,
) -> bytes:
    """Dark mint hero with large QR — same NORI palette as wallet banner."""
    img = Image.new("RGB", (W, H), BG0)
    draw = ImageDraw.Draw(img)
    for i, r in enumerate(range(900, 80, -40)):
        t = i / 22
        c = (
            int(BG1[0] * (1 - t) + BG0[0] * t),
            int(BG1[1] * (1 - t) + BG0[1] * t),
            int(BG1[2] * (1 - t) + BG0[2] * t),
        )
        draw.ellipse([W // 2 - r, H // 2 - r - 40, W // 2 + r, H // 2 + r - 40], fill=c)
    # soft mint core
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([W // 2 - 280, 120, W // 2 + 280, 680], fill=(*MINT, 40))
    glow = glow.filter(ImageFilter.GaussianBlur(48))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    img = img.filter(ImageFilter.GaussianBlur(1))

    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)

    title_f = _font(48, bold=True)
    sub_f = _font(28, bold=False)
    micro_f = _font(22, bold=False)

    title = f"Получить {symbol.upper()}"
    tb = ld.textbbox((0, 0), title, font=title_f)
    ld.text(((W - (tb[2] - tb[0])) // 2, 72), title, font=title_f, fill=(*CREAM, 255))

    sub = network_name
    sb = ld.textbbox((0, 0), sub, font=sub_f)
    ld.text(((W - (sb[2] - sb[0])) // 2, 140), sub, font=sub_f, fill=(*MUTED, 240))

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=2,
    )
    qr.add_data(address)
    qr.make(fit=True)
    qr_img: PilImage = qr.make_image(fill_color="black", back_color="white")  # type: ignore[assignment]
    qr_rgba = qr_img.convert("RGBA")
    target = 520
    qr_rgba = qr_rgba.resize((target, target), Image.Resampling.NEAREST)

    pad = 28
    card = Image.new("RGBA", (target + pad * 2, target + pad * 2), (255, 255, 255, 255))
    cd = ImageDraw.Draw(card)
    cd.rounded_rectangle(
        [0, 0, card.size[0] - 1, card.size[1] - 1],
        radius=28,
        outline=(*MINT, 255),
        width=6,
    )
    card.paste(qr_rgba, (pad, pad))

    cx = (W - card.size[0]) // 2
    cy = 220
    layer.alpha_composite(card, (cx, cy))

    address_font = micro_f
    address_box = ld.textbbox((0, 0), address, font=address_font)
    for size in range(20, 10, -1):
        if address_box[2] - address_box[0] <= W - 80:
            break
        address_font = _font(size)
        address_box = ld.textbbox((0, 0), address, font=address_font)
    ld.text(
        ((W - (address_box[2] - address_box[0])) // 2, cy + card.size[1] + 36),
        address,
        font=address_font,
        fill=(*CREAM, 220),
    )

    brand = "NORI"
    bb = ld.textbbox((0, 0), brand, font=sub_f)
    ld.text(
        ((W - (bb[2] - bb[0])) // 2, H - 80),
        brand,
        font=sub_f,
        fill=(*MINT, 170),
    )

    out = Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
