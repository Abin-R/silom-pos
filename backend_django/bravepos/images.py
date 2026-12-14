"""Product image hygiene.

A product image is not a file upload — there is no upload endpoint anywhere in
this project.  It is a base64 ``data:`` URI stored as a very long string in
``Product.image_url`` or ``Product.image_base64`` (both ``TextField``, both
unbounded).  Every client resizes before sending, so in principle they are
small; in practice nothing *enforced* that, and an unresized phone photo
(1917x998 PNG, 262 KB of base64) reached production.

That mattered because the customer self-order menu inlines every product image
into the HTML.  Three oversized rows made that page 648 KB and 8-13 s to load,
with a fast TTFB — the server was never slow, the document was just enormous.

Two independent defences, because either alone still has a hole:

  * ``normalize`` caps an image at *write* time, on both the DRF API and the
    backoffice form.  Client-side resizing is an optimisation, not a guarantee
    — the backoffice downscaler silently fell back to the full-size original on
    a decode error, and ``image_url`` is a free-text field anyone can paste a
    data URI into.  This is the backstop that actually holds.
  * ``selforder.menu_for`` stops inlining data URIs at all, emitting a URL to
    ``public_views.product_image`` instead.  Even at the cap, twenty images
    inlined into one document is a page nobody wants on 4G; as separate URLs
    the browser fetches them in parallel, lazily, and caches them across
    visits.

Hosted ``https://`` image URLs are left alone throughout — they are already
tens of bytes and already cacheable.  Most products use them; this module
exists for the ones that don't.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import re

from PIL import Image, ImageOps

# Longest edge, in pixels.  The image is only ever shown as a menu card or a
# POS grid thumbnail, so 512 is generous; the backoffice uploader already
# targets exactly this.
MAX_DIM = 512

JPEG_QUALITY = 82

# Hard ceiling on the stored string.  A 512px JPEG lands well under this, so
# hitting it means the image resisted the first re-encode (very noisy photo)
# and we drop quality until it fits.
MAX_CHARS = 96 * 1024

# Quality ladder for that second pass.  Stops at 50 — below it the artefacts
# are worse than a missing image.
_QUALITY_STEPS = (JPEG_QUALITY, 70, 60, 50)

_DATA_URI_RE = re.compile(r'^data:(image/[a-zA-Z0-9.+-]+)?;base64,', re.IGNORECASE)


def is_data_uri(value: str) -> bool:
    """True for an inline base64 image, False for '' or a hosted URL."""
    return bool(value) and bool(_DATA_URI_RE.match(value))


def decode(value: str) -> tuple[bytes, str] | None:
    """Raw bytes + MIME type for a data URI, or None if it isn't one / is junk.

    Used by the public image endpoint, which serves these bytes directly rather
    than making the browser parse a 200 KB string out of the HTML.
    """
    m = _DATA_URI_RE.match(value or '')
    if not m:
        return None
    try:
        raw = base64.b64decode(value[m.end():], validate=False)
    except (binascii.Error, ValueError):
        return None
    if not raw:
        return None
    return raw, (m.group(1) or 'image/jpeg')


def digest(value: str) -> str:
    """Short content hash, used to cache-bust the image URL.

    The URL carries this, so a re-uploaded image is a *different* URL and the
    old one can be cached hard (immutable, one year) without ever going stale.
    """
    return hashlib.sha256((value or '').encode('utf-8')).hexdigest()[:12]


def _to_jpeg(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=quality, optimize=True)
    return buf.getvalue()


def _flatten_rgb(img: Image.Image) -> Image.Image:
    """JPEG has no alpha. Flattening onto white keeps transparent PNG logos
    looking right — converting straight to RGB makes them black."""
    if img.mode in ('RGBA', 'LA', 'P'):
        img = img.convert('RGBA')
        flat = Image.new('RGB', img.size, (255, 255, 255))
        flat.paste(img, mask=img.split()[-1])
        return flat
    if img.mode != 'RGB':
        return img.convert('RGB')
    return img


def normalize(value: str) -> str:
    """Return an image field value that is safe to store.

    - '' and hosted URLs pass through untouched.
    - An already-small data URI passes through untouched, so re-saving a
      product doesn't recompress the same JPEG over and over — generation loss
      is cumulative and irreversible.
    - Anything larger is downscaled to ``MAX_DIM`` and re-encoded as JPEG.
    - Anything undecodable becomes '', because a corrupt image renders as a
      broken icon on the customer's phone and there is nothing to recover.
    """
    value = (value or '').strip()
    if not is_data_uri(value):
        return value

    decoded = decode(value)
    if decoded is None:
        return ''
    raw, _mime = decoded

    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception:
        # Pillow raises a wide spread here (UnidentifiedImageError, OSError,
        # DecompressionBombError on a deliberately huge image). None of them
        # are recoverable, and none should 500 a product save.
        return ''

    if max(img.size) <= MAX_DIM and len(value) <= MAX_CHARS:
        return value

    try:
        # Phone photos carry rotation in EXIF; without this a portrait shot is
        # stored on its side, because the re-encode drops the EXIF that was
        # telling the browser to rotate it.
        img = ImageOps.exif_transpose(img)

        img = _flatten_rgb(img)
        img.thumbnail((MAX_DIM, MAX_DIM), Image.LANCZOS)

        for quality in _QUALITY_STEPS:
            out = f'data:image/jpeg;base64,{base64.b64encode(_to_jpeg(img, quality)).decode("ascii")}'
            if len(out) <= MAX_CHARS:
                return out
        return out
    except Exception:
        return ''


# ─── Till thumbnails ─────────────────────────────────────────────────────────
# The till's product list (``GET /api/products``) carries every photo inline,
# and the Sale screen waits for all of it: 1.6 MB at Test Branch (IND), about
# 30 s on a shop connection (2026-12-09).  The grid tile is ~270 px on the
# tablets, so the till gets a small copy; the stored photo stays full size for
# the self-order menu and the marketplace uploads, which need it.

THUMB_DIM = 256
THUMB_QUALITY = 72

# Made once per photo per worker, keyed by the photo's content hash, so a
# re-uploaded photo is a new key and never served stale.  A shop has a few
# hundred distinct photos (copies across branches share a hash); the cap only
# stops a runaway.
_THUMBS: dict[str, str] = {}
_THUMBS_MAX = 5000


def thumbnail(value: str) -> str:
    """A small copy of a ``data:`` image for the till's product grid.

    Hosted URLs, '' and photos already that small come back unchanged, and so
    does anything that cannot be decoded: the till shows what it always did.
    """
    if not is_data_uri(value):
        return value
    key = digest(value)
    hit = _THUMBS.get(key)
    if hit is not None:
        return hit
    out = value
    decoded = decode(value)
    if decoded is not None:
        try:
            img = Image.open(io.BytesIO(decoded[0]))
            img.load()
            if max(img.size) > THUMB_DIM:
                img = _flatten_rgb(ImageOps.exif_transpose(img))
                img.thumbnail((THUMB_DIM, THUMB_DIM), Image.LANCZOS)
                small = f'data:image/jpeg;base64,{base64.b64encode(_to_jpeg(img, THUMB_QUALITY)).decode("ascii")}'
                if len(small) < len(value):
                    out = small
        except Exception:
            out = value
    if len(_THUMBS) >= _THUMBS_MAX:
        _THUMBS.clear()
    _THUMBS[key] = out
    return out


# ─── Stock document photos ──────────────────────────────────────────────────
# Unlike a product thumbnail these are evidence — a damaged box, a signed
# delivery note — so they keep enough resolution to read handwriting.  The
# backoffice form already shrinks them in the browser (to get under nginx's
# 10 MB request cap); this re-encode is the backstop that holds whatever the
# browser sent.

ATTACHMENT_MAX_DIM = 1600
ATTACHMENT_QUALITY = 78
ATTACHMENT_MAX_COUNT = 10  # per document, on both the backoffice form and the till


class InvalidImage(ValueError):
    """The upload is not an image Pillow can read."""


def compress_attachment(fileobj) -> tuple[bytes, int, int]:
    """Downscale an uploaded photo and re-encode it as JPEG.

    Returns ``(jpeg_bytes, width, height)``.  Raises ``InvalidImage`` for
    anything that is not a readable image — the extension and the browser's
    content type are not trusted.  Re-encoding also drops EXIF, so a phone's
    GPS position never reaches the database.
    """
    try:
        img = Image.open(fileobj)
        img.load()
    except Exception as exc:  # UnidentifiedImageError, OSError, DecompressionBombError
        raise InvalidImage(str(exc)) from exc
    try:
        img = ImageOps.exif_transpose(img)
        img = _flatten_rgb(img)
        img.thumbnail((ATTACHMENT_MAX_DIM, ATTACHMENT_MAX_DIM), Image.LANCZOS)
        return _to_jpeg(img, ATTACHMENT_QUALITY), img.width, img.height
    except Exception as exc:
        raise InvalidImage(str(exc)) from exc


def compress_data_uri_attachments(values) -> list[tuple[bytes, int, int]]:
    """``compress_attachment`` for the till, which sends photos as base64
    ``data:`` URIs inside its JSON body.  Raises ``InvalidImage`` with a
    message fit to show staff: too many photos, or the Nth one is unreadable.
    """
    if not values:
        return []
    if not isinstance(values, list):
        raise InvalidImage('Images must be a list.')
    if len(values) > ATTACHMENT_MAX_COUNT:
        raise InvalidImage(f'Attach at most {ATTACHMENT_MAX_COUNT} images.')
    out = []
    for n, value in enumerate(values, start=1):
        decoded = decode(value) if isinstance(value, str) else None
        if decoded is None:
            raise InvalidImage(f'Image {n} is not an image.')
        try:
            out.append(compress_attachment(io.BytesIO(decoded[0])))
        except InvalidImage:
            raise InvalidImage(f'Image {n} is not an image.') from None
    return out
