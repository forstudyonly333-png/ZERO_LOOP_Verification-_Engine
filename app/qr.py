"""QR code generation using segno. QR contains ONLY the random qr_id token."""

import io
import segno


def make_qr_svg(qr_token: str) -> str:
    """Return an inline SVG string for the live pass page."""
    qr = segno.make(qr_token, error="M")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=7, border=2, dark="#111111", light="#FFFFFF", xmldecl=False)
    return buf.getvalue().decode("utf-8")


def make_qr_png_bytes(qr_token: str, scale: int = 10) -> bytes:
    """Return PNG bytes for the Download Pass button."""
    qr = segno.make(qr_token, error="M")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=scale, border=3, dark="#111111", light="#FFFFFF")
    return buf.getvalue()
