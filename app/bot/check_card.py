"""NoriX gift check card — xRocket-weight hybrid (1080×640).

Mint / dark-green NoriX brand. Composition (left → right):
  • crypto amount + symbol (left-of-center, heavy)
  • USD subline under the amount
  • asset T-badge + NoriX N-mark on the right (fills dead space)

Rendered at 2× then LANCZOS-downscaled; frame redrawn at 1× for a crisp edge.
"""

from __future__ import annotations

import io
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Output size
W, H = 1080, 640
# Supersample factor — crisp type after LANCZOS downsample
SS = 2
SW, SH = W * SS, H * SS

BG = (8, 12, 14)
GLOW = (28, 92, 68)
GLOW_SOFT = (52, 140, 102)
MINT = (124, 255, 178)
MINT_DIM = (90, 220, 150)
MINT_DEEP = (36, 150, 108)
WHITE = (255, 255, 255)
GREY = (180, 190, 198)
GREY_DIM = (120, 130, 140)

FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"


def _s(v: float | int) -> int:
    return int(round(v * SS))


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


@lru_cache(maxsize=16)
def _fonts(hero_size: int) -> dict[str, ImageFont.ImageFont]:
    """Fonts sized for supersample canvas (caller passes SS-scaled hero size)."""
    outfit_xb = FONTS_DIR / "Outfit-ExtraBold.ttf"
    outfit_sb = FONTS_DIR / "Outfit-SemiBold.ttf"
    outfit_md = FONTS_DIR / "Outfit-Medium.ttf"
    arial_b = Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf")
    arial = Path("/System/Library/Fonts/Supplemental/Arial.ttf")
    helvetica = Path("/System/Library/Fonts/HelveticaNeue.ttc")
    sf = Path("/System/Library/Fonts/SFNS.ttf")
    dejavu_b = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    dejavu = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")

    def pick(size: int, *, bold: bool = False) -> ImageFont.ImageFont:
        if bold:
            return (
                _try_font(outfit_xb, size)
                or _try_font(helvetica, size, 1)
                or _try_font(sf, size)
                or _try_font(arial_b, size)
                or _try_font(dejavu_b, size)
                or ImageFont.load_default()
            )
        return (
            _try_font(outfit_md, size)
            or _try_font(arial, size)
            or _try_font(helvetica, size, 0)
            or _try_font(dejavu, size)
            or ImageFont.load_default()
        )

    return {
        "big": pick(hero_size, bold=True),
        "sym": pick(_s(54), bold=True),
        "usd": pick(_s(34)),
        "badge": pick(_s(42), bold=True),
        "mark": pick(_s(56), bold=True),
        "tag": pick(_s(22)),
        "footer": pick(_s(18)),
        "ticket": pick(_s(20), bold=True),
    }


def _plain(amount: Decimal) -> str:
    text = format(amount.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _usd_line(amount: Decimal) -> str:
    """`$ 1.0` / `$ 1000.0` — xRocket-style USD under the hero."""
    q = Decimal(amount)
    if q == q.to_integral_value():
        return f"$ {int(q)}.0"
    plain = format(q.quantize(Decimal("0.01")), "f")
    if plain.endswith("0") and not plain.endswith(".00"):
        plain = plain.rstrip("0")
    return f"$ {plain}"


def _hero_size(hero: str) -> int:
    """Logical (1×) hero font size for crypto amount digits."""
    n = len(hero)
    if n <= 1:
        return 200
    if n <= 2:
        return 176
    if n <= 4:
        return 148
    if n <= 6:
        return 122
    if n <= 8:
        return 102
    return 86


def _ink(font: ImageFont.ImageFont, text: str) -> tuple[int, int, int, int]:
    l, t, r, b = font.getbbox(text)
    return l, t, r - l, b - t


def _radial_glow() -> Image.Image:
    """Deep mint radial bloom — brighter center, near-black edges."""
    img = Image.new("RGB", (SW, SH), BG)
    spots = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    sd = ImageDraw.Draw(spots)
    cx, cy = SW // 2 - _s(40), SH // 2
    sd.ellipse(
        [cx - _s(560), cy - _s(340), cx + _s(560), cy + _s(340)],
        fill=(*GLOW, 210),
    )
    sd.ellipse(
        [cx - _s(340), cy - _s(220), cx + _s(340), cy + _s(220)],
        fill=(*GLOW_SOFT, 140),
    )
    sd.ellipse(
        [cx - _s(180), cy - _s(120), cx + _s(180), cy + _s(120)],
        fill=(72, 175, 130, 70),
    )
    spots = spots.filter(ImageFilter.GaussianBlur(_s(88)))
    return Image.alpha_composite(img.convert("RGBA"), spots).convert("RGB")


def _diamond_mesh(base: Image.Image) -> Image.Image:
    """Soft hollow diamond watermark — denser at edges like xRocket gems."""
    layer = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    step = _s(48)
    s = _s(6)
    cx0, cy0 = SW // 2, SH // 2
    for row, y in enumerate(range(-_s(12), SH + _s(24), step)):
        ox = (step // 2) if row % 2 else 0
        for x in range(-_s(12), SW + _s(24), step):
            cx = x + ox
            nx = abs(cx - cx0) / (SW * 0.48)
            ny = abs(y - cy0) / (SH * 0.48)
            dist = min(1.0, (nx * nx + ny * ny) ** 0.5)
            alpha = int(10 + dist * 18)
            d.polygon(
                [(cx, y - s), (cx + s, y), (cx, y + s), (cx - s, y)],
                outline=(190, 255, 220, alpha),
            )
    layer = layer.filter(ImageFilter.GaussianBlur(0.4 * SS))
    return Image.alpha_composite(base.convert("RGBA"), layer)


def _draw_usdt_badge(ui: Image.Image, cx: int, cy: int, r: int) -> None:
    """White disc + mint NoriX-green Tether-style T (not blue)."""
    d = ImageDraw.Draw(ui)
    # soft halo
    glow = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse(
        [cx - r - _s(10), cy - r - _s(10), cx + r + _s(10), cy + r + _s(10)],
        fill=(*MINT, 45),
    )
    ui.alpha_composite(glow.filter(ImageFilter.GaussianBlur(_s(8))), (0, 0))

    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(*WHITE, 255))
    inner = int(r * 0.78)
    # Pure mint-green disc — matches NoriX, not teal/blue USDT default
    d.ellipse(
        [cx - inner, cy - inner, cx + inner, cy + inner],
        fill=(26, 160, 110, 255),
    )
    # T bar + stem
    tw = max(_s(8), r // 5)
    bar_w = int(r * 0.72)
    bar_h = tw
    stem_h = int(r * 0.78)
    d.rounded_rectangle(
        [cx - bar_w // 2, cy - int(r * 0.42), cx + bar_w // 2, cy - int(r * 0.42) + bar_h],
        radius=_s(3),
        fill=(*WHITE, 255),
    )
    d.rounded_rectangle(
        [cx - tw // 2, cy - int(r * 0.42), cx + tw // 2, cy - int(r * 0.42) + stem_h],
        radius=_s(3),
        fill=(*WHITE, 255),
    )


def _draw_n_mark(ui: Image.Image, cx: int, cy: int, r: int, font: ImageFont.ImageFont) -> None:
    """Mint-rimmed NoriX N disc."""
    d = ImageDraw.Draw(ui)
    glow = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse(
        [cx - r - _s(8), cy - r - _s(8), cx + r + _s(8), cy + r + _s(8)],
        fill=(*MINT, 70),
    )
    ui.alpha_composite(glow.filter(ImageFilter.GaussianBlur(_s(10))), (0, 0))

    d.ellipse(
        [cx - r, cy - r, cx + r, cy + r],
        fill=(10, 22, 18, 245),
        outline=(*MINT, 240),
        width=_s(5),
    )
    d.ellipse(
        [cx - int(r * 0.82), cy - int(r * 0.82), cx + int(r * 0.82), cy + int(r * 0.82)],
        outline=(*MINT_DIM, 160),
        width=_s(2),
    )
    d.text((cx, cy - _s(2)), "N", font=font, fill=(*WHITE, 255), anchor="mm")


def _draw_ticket_icon(ud: ImageDraw.ImageDraw, x: int, y: int) -> None:
    """Tiny gift-check / ticket glyph (top-left accent, not heavy branding)."""
    w, h = _s(28), _s(22)
    ud.rounded_rectangle(
        [x, y, x + w, y + h],
        radius=_s(5),
        outline=(*MINT, 200),
        width=_s(2),
    )
    ud.line([(x + _s(8), y), (x + _s(8), y + h)], fill=(*MINT, 160), width=_s(2))
    ud.ellipse(
        [x + w - _s(10), y + h // 2 - _s(3), x + w - _s(4), y + h // 2 + _s(3)],
        fill=(*MINT, 220),
    )


def render_check_card(
    *,
    amount: Decimal,
    symbol: str,
    brand: str = "NoriX",
    usd_amount: Decimal | None = None,
) -> bytes:
    sym = (symbol or "USDT").upper()
    brand_u = (brand or "NoriX").upper()
    crypto = _plain(amount)
    usd_src = usd_amount if usd_amount is not None else amount
    usd = _usd_line(usd_src)
    hero_px = _s(_hero_size(crypto))
    fonts = _fonts(hero_px)

    base = _diamond_mesh(_radial_glow()).convert("RGBA")
    ui = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    ud = ImageDraw.Draw(ui)

    # ── Top mint accent line (xRocket-style premium edge) ──────────────
    ud.rounded_rectangle(
        [_s(22), _s(18), SW - _s(22), _s(22)],
        radius=_s(2),
        fill=(*MINT, 230),
    )

    # Tiny ticket + GIFT CHECK (light, not floating NORIX block)
    _draw_ticket_icon(ud, _s(52), _s(42))
    ud.text(
        (_s(92), _s(44)),
        "GIFT CHECK",
        font=fonts["tag"],
        fill=(*GREY, 220),
    )

    # ── Measure left stack so we can vertically center as one unit ─────
    _, _, aw, ah = _ink(fonts["big"], crypto)
    _, _, usw, ush = _ink(fonts["usd"], usd)
    gap_sym = _s(16)
    usd_gap = _s(18)
    rule_gap = _s(12)
    stack_h = ah + usd_gap + ush + rule_gap + _s(2)
    stack_top = (SH - stack_h) // 2 + _s(4)
    amount_cy = stack_top + ah // 2
    # Left-of-center (~36%): closer to icons so center isn't a void
    left_anchor = _s(120)

    # Soft drop shadow under amount
    shadow = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.text(
        (left_anchor + _s(3), amount_cy + _s(5)),
        crypto,
        font=fonts["big"],
        fill=(0, 0, 0, 110),
        anchor="lm",
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(_s(6)))
    base = Image.alpha_composite(base, shadow)

    ud.text(
        (left_anchor, amount_cy),
        crypto,
        font=fonts["big"],
        fill=(*WHITE, 255),
        anchor="lm",
    )
    # Symbol sits on the amount baseline (xRocket: 1000 USDT)
    sym_x = left_anchor + aw + gap_sym
    ud.text(
        (sym_x, amount_cy + _s(22)),
        sym,
        font=fonts["sym"],
        fill=(*WHITE, 245),
        anchor="lm",
    )

    # USD under amount
    usd_y = stack_top + ah + usd_gap
    ud.text(
        (left_anchor, usd_y),
        usd,
        font=fonts["usd"],
        fill=(*GREY, 235),
        anchor="lt",
    )
    rule_y = usd_y + ush + rule_gap
    # Underline spans amount + symbol ink for a clean left stack edge
    rule_w = max(usw, aw + gap_sym + _ink(fonts["sym"], sym)[2])
    ud.line(
        [(left_anchor, rule_y), (left_anchor + rule_w, rule_y)],
        fill=(*MINT, 170),
        width=_s(2),
    )

    # Soft bridge glow between amount and right icons (kills dead center)
    bridge = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    ImageDraw.Draw(bridge).ellipse(
        [SW // 2 - _s(200), amount_cy - _s(100), SW // 2 + _s(240), amount_cy + _s(120)],
        fill=(48, 140, 100, 70),
    )
    base = Image.alpha_composite(base, bridge.filter(ImageFilter.GaussianBlur(_s(44))))

    # ── RIGHT visuals: large USDT badge + NoriX N (shared vertical axis) ─
    # Pull inward (~78% width) so amount↔icons read as one composition
    right_cx = SW - _s(250)
    badge_r = _s(96)
    mark_r = _s(52)
    # Badge shares amount midline; N nests lower-right overlapping badge
    badge_cy = amount_cy
    mark_cy = badge_cy + badge_r - _s(8)

    _draw_usdt_badge(ui, right_cx, badge_cy, badge_r)
    _draw_n_mark(ui, right_cx + _s(52), mark_cy + _s(28), mark_r, fonts["mark"])

    ud.text(
        (right_cx + _s(52), mark_cy + mark_r + _s(42)),
        brand_u,
        font=fonts["footer"],
        fill=(*GREY_DIM, 200),
        anchor="mt",
    )

    out = Image.alpha_composite(base, ui)
    out = out.resize((W, H), Image.Resampling.LANCZOS).convert("RGBA")

    # ── 1× crisp outer frame ───────────────────────────────────────────
    fd = ImageDraw.Draw(out)
    pad, radius, bw = 16, 22, 2
    inset = bw // 2
    fd.rounded_rectangle(
        [pad + inset, pad + inset, W - pad - 1 - inset, H - pad - 1 - inset],
        radius=radius,
        outline=(*MINT, 250),
        width=bw,
    )
    # Inner hairline for depth
    fd.rounded_rectangle(
        [pad + 5, pad + 5, W - pad - 6, H - pad - 6],
        radius=radius - 4,
        outline=(*MINT_DIM, 70),
        width=1,
    )

    buf = io.BytesIO()
    out.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
