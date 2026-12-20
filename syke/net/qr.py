"""Zero-bloat QR code rendering for terminal pairing (`syke peers pair`) and local Mac Web UI."""

from __future__ import annotations

import base64
import io

import segno


def make_qr(payload: str) -> segno.QRCode:
    """Encode ``payload`` into a standard QR code (Error Correction L for compact size)."""
    return segno.make(payload, error="l", micro=False)


def render_terminal_qr(payload: str, *, ansi: bool = True, border: int = 4) -> str:
    """Render a compact, high-contrast Unicode half-block QR code for terminal display.

    Uses explicit black foreground on white background (ANSI 30;47) when ``ansi=True``
    so iPhone cameras and in-app QR scanners read it instantly on dark or light terminals.
    """
    qr = make_qr(payload)
    rows = [list(row) for row in qr.matrix_iter(border=border)]
    if len(rows) % 2 == 1:
        rows.append([0] * len(rows[0]))

    # Half-block mapping: upper pixel + lower pixel (1 = dark module, 0 = light module)
    # Drawn with dark fg (black) on light bg (white):
    #   (1, 1) -> full dark block '█'
    #   (1, 0) -> upper dark half '▀'
    #   (0, 1) -> lower dark half '▄'
    #   (0, 0) -> light space ' '
    glyphs = {
        (1, 1): "█",
        (1, 0): "▀",
        (0, 1): "▄",
        (0, 0): " ",
    }
    lines: list[str] = []
    for y in range(0, len(rows), 2):
        top = rows[y]
        bot = rows[y + 1]
        body = "".join(glyphs[(1 if top[x] else 0, 1 if bot[x] else 0)] for x in range(len(top)))
        if ansi:
            lines.append(f"  \x1b[30;47m{body}\x1b[0m")
        else:
            lines.append(f"  {body}")
    return "\n".join(lines)


def render_svg_qr(payload: str, *, scale: int = 6, border: int = 3) -> str:
    """Render a crisp inline SVG QR code with a clean white quiet zone."""
    qr = make_qr(payload)
    buf = io.BytesIO()
    qr.save(
        buf, kind="svg", scale=scale, border=border, dark="#050A14", light="#FFFFFF", xmldecl=False
    )
    return buf.getvalue().decode("utf-8")


def render_qr_svg_data_uri(payload: str, *, scale: int = 6, border: int = 3) -> str:
    """Return a data:image/svg+xml;base64,... URI safe for <img src=...> under strict CSP."""
    svg = render_svg_qr(payload, scale=scale, border=border).encode("utf-8")
    return "data:image/svg+xml;base64," + base64.b64encode(svg).decode("ascii")
