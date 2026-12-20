"""Signature images for result sheets: darker, clearer, trimmed, and never destructive.

The uploaded file is left exactly as stored. For display only, a copy is prepared in memory:
  * faint or semi-transparent ink is strengthened (a curve on opacity: no thickening, no blur, no shape change);
  * pale ink is darkened to a strong, near-black tone while keeping its hue;
  * a scan/photo on a white or off-white background becomes transparent ink (shape taken from the pixel darkness);
  * empty margins are trimmed so the writing sits directly on the signature line;
  * large images are only ever scaled DOWN (aspect ratio kept); small ones are never enlarged.
Every failure returns None so the caller falls back to the original image: a signature problem never breaks a result sheet.
"""
import base64
import hashlib
import io
from collections import OrderedDict

MAX_WIDTH = 900            # px: ample for a ~35 mm signature at 600 dpi, keeps the sheet light
PAD = 2                    # px of transparent margin left around the writing
TARGET_INK_LUMINANCE = 45  # darkest "ink" tone we aim for (0 = black, 255 = white); darker inks are left alone
ALPHA_FLOOR = 12           # opacity below this is treated as empty when trimming
_CACHE = OrderedDict()
_CACHE_MAX = 64


def _percentile(hist, total, fraction):
    target, running = total * fraction, 0
    for value, count in enumerate(hist):
        running += count
        if running >= target:
            return value
    return 255


def _darken_to(rgb_means, target):
    """Per-channel multiplier that brings the mean ink luminance down to ``target`` while keeping hue."""
    r, g, b = rgb_means
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    if lum <= target or lum <= 0:
        return 1.0
    return max(target / lum, 0.0)


def optimise(data):
    """PNG bytes (RGBA) prepared for display, or None if the image cannot be improved safely."""
    from PIL import Image, ImageOps, ImageStat
    with Image.open(io.BytesIO(data)) as src:
        src.seek(0)
        im = ImageOps.exif_transpose(src.convert("RGBA"))
    alpha = im.getchannel("A")
    rgb = im.convert("RGB")
    has_alpha = alpha.getextrema()[0] < 250                       # real transparency: the file already separates ink from paper
    if has_alpha:
        # strengthen faint strokes: lift the strongest stroke to near-solid, then a gentle curve; opaque ink stays 255
        top = alpha.getextrema()[1]
        lift = min(3.5, 235.0 / top) if 0 < top < 235 else 1.0
        lut = [min(255, int(round(255 * ((min(a * lift, 255) / 255.0) ** 0.6) * 1.2))) if a else 0 for a in range(256)]
        new_alpha = alpha.point(lut)
        mask = new_alpha.point(lambda a: 255 if a > 80 else 0)
        ink_source = rgb
    else:
        lum = rgb.convert("L")
        hist = lum.histogram()
        total = sum(hist)
        background = _percentile(hist, total, 0.98)               # paper tone (the brightest pixels)
        darkest = _percentile(hist, total, 0.0005)                # strongest ink
        span = background - darkest
        if span < 20:
            return None                                            # no usable contrast: leave the image as uploaded
        lut = []
        for v in range(256):
            x = max(0.0, min(1.0, (background - v) / float(span)))
            x = max(0.0, (x - 0.08) / 0.92)                        # ignore paper texture / JPEG noise
            lut.append(min(255, int(round(255 * min(1.0, x * 1.25)))))
        new_alpha = lum.point(lut)
        mask = lum.point(lambda v: 255 if v <= darkest + 0.3 * span else 0)
        ink_source = rgb
    if new_alpha.getbbox() is None:
        return None
    stat = ImageStat.Stat(ink_source, mask=mask) if mask.getbbox() else ImageStat.Stat(ink_source)
    means = stat.mean[:3]
    factor = _darken_to(means, TARGET_INK_LUMINANCE)
    if has_alpha:
        out_rgb = ink_source.point([min(255, int(v * factor)) for v in range(256)] * 3)
    else:
        solid = tuple(min(255, int(m * factor)) for m in means)    # one clean ink colour; the shape lives in the alpha channel
        out_rgb = Image.new("RGB", im.size, solid)
    out = out_rgb.convert("RGBA")
    out.putalpha(new_alpha)
    box = new_alpha.point(lambda a: 255 if a > ALPHA_FLOOR else 0).getbbox()
    if box is None:
        return None
    left, top, right, bottom = box
    out = out.crop((max(left - PAD, 0), max(top - PAD, 0), min(right + PAD, out.width), min(bottom + PAD, out.height)))
    if out.width > MAX_WIDTH:                                      # only ever scale down, aspect ratio kept
        out = out.resize((MAX_WIDTH, max(1, round(out.height * MAX_WIDTH / out.width))), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def optimised_png(data):
    """Cached ``optimise``; None on any problem."""
    if not data:
        return None
    key = hashlib.sha256(data).hexdigest()
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]
    try:
        result = optimise(data)
    except Exception:
        result = None
    _CACHE[key] = result
    if len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return result


def data_uri(data, fallback_mime="image/png"):
    """data: URI of the prepared image, else of the original bytes (None if there are none)."""
    if not data:
        return None
    prepared = optimised_png(data)
    if prepared is not None:
        return "data:image/png;base64," + base64.b64encode(prepared).decode()
    return f"data:{fallback_mime};base64," + base64.b64encode(data).decode()
