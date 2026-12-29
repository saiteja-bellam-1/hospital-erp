"""Minimal canvas that records drawing calls as SVG.

Labels and thermal receipts are drawn once, by code that takes "a canvas".
Handing that code a ReportLab canvas gives the PDF (preview, download,
WhatsApp); handing it an SvgCanvas gives the same drawing as vector markup for
the browser print page. One drawing routine means the preview and the printed
paper cannot drift apart.

Coordinates follow ReportLab: points, origin bottom-left, y grows upwards.
"""
from __future__ import annotations

import base64
import html
import mimetypes
from typing import Iterable, List, Optional

from reportlab.graphics import renderPDF, renderSVG
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth as _string_width


def _n(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".") or "0"


class SvgCanvas:
    """The subset of reportlab.pdfgen.canvas.Canvas that our drawings use."""

    def __init__(self, width: float, height: float):
        self.width = float(width)
        self.height = float(height)
        self._ops: List[str] = []
        self._font = ("Helvetica", 10.0)
        self._line_width = 1.0
        self._dash = ""

    # -- text ---------------------------------------------------------------
    def stringWidth(self, text: str, font: str, size: float) -> float:
        return _string_width(text, font, size)

    def setFont(self, font: str, size: float) -> None:
        self._font = (font, float(size))

    def _text(self, x: float, y: float, text: str, anchor: str) -> None:
        shown = str(text or "")
        if not shown.strip():
            return
        font, size = self._font
        attrs = [
            f'x="{_n(x)}"', f'y="{_n(self.height - y)}"', f'font-size="{_n(size)}"',
        ]
        if "Bold" in font:
            attrs.append('font-weight="700"')
        if anchor != "start":
            attrs.append(f'text-anchor="{anchor}"')
        # Pin the advance width to the PDF metrics, so a substitute font on the
        # printing PC cannot run text off the paper. Other scripts are left
        # alone: the PDF font has no metrics for them.
        if all(ord(ch) < 256 for ch in shown):
            width = self.stringWidth(shown, font, size)
            attrs.append(f'textLength="{_n(width)}" lengthAdjust="spacingAndGlyphs"')
        self._ops.append(f'<text {" ".join(attrs)}>{html.escape(shown, quote=False)}</text>')

    def drawString(self, x: float, y: float, text: str) -> None:
        self._text(x, y, text, "start")

    def drawCentredString(self, x: float, y: float, text: str) -> None:
        self._text(x, y, text, "middle")

    def drawRightString(self, x: float, y: float, text: str) -> None:
        self._text(x, y, text, "end")

    # -- shapes -------------------------------------------------------------
    def setLineWidth(self, width: float) -> None:
        self._line_width = float(width)

    def setDash(self, *pattern) -> None:
        flat: list = []
        for part in pattern:
            flat.extend(part if isinstance(part, (list, tuple)) else [part])
        self._dash = " ".join(_n(float(v)) for v in flat)

    def setStrokeColorRGB(self, *_rgb) -> None:
        """Thermal heads print black only."""

    def line(self, x1: float, y1: float, x2: float, y2: float) -> None:
        dash = f' stroke-dasharray="{self._dash}"' if self._dash else ""
        self._ops.append(
            f'<line x1="{_n(x1)}" y1="{_n(self.height - y1)}" x2="{_n(x2)}" '
            f'y2="{_n(self.height - y2)}" stroke="#000" stroke-width="{_n(self._line_width)}"{dash}/>'
        )

    def drawImage(self, path: str, x: float, y: float, width: float, height: float, **_kw) -> None:
        mime = mimetypes.guess_type(path)[0] or "image/png"
        with open(path, "rb") as fh:
            data = base64.b64encode(fh.read()).decode("ascii")
        self._ops.append(
            f'<image x="{_n(x)}" y="{_n(self.height - y - height)}" width="{_n(width)}" '
            f'height="{_n(height)}" preserveAspectRatio="xMidYMid meet" href="data:{mime};base64,{data}"/>'
        )

    def draw_drawing(self, drawing, x: float, y: float) -> None:
        """Place a reportlab.graphics Drawing (a barcode) at bottom-left (x, y)."""
        svg = renderSVG.drawToString(drawing)
        start, end = svg.find("<svg"), svg.rfind("</svg>")
        body = svg[svg.index(">", start) + 1:end]
        w, h = float(drawing.width), float(drawing.height)
        self._ops.append(
            f'<svg x="{_n(x)}" y="{_n(self.height - y - h)}" width="{_n(w)}" height="{_n(h)}" '
            f'viewBox="0 0 {_n(w)} {_n(h)}" shape-rendering="crispEdges">{body}</svg>'
        )

    # -- grouping -----------------------------------------------------------
    def clip_group(self, x: float, y: float, w: float, h: float) -> None:
        """Start a region that hides anything drawn outside it."""
        top = self.height - y - h
        self._ops.append(
            f'<svg x="{_n(x)}" y="{_n(top)}" width="{_n(w)}" height="{_n(h)}" '
            f'viewBox="{_n(x)} {_n(top)} {_n(w)} {_n(h)}" overflow="hidden">'
        )

    def end_group(self) -> None:
        self._ops.append("</svg>")

    def markup(self) -> str:
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{_n(self.width / mm)}mm" '
            f'height="{_n(self.height / mm)}mm" viewBox="0 0 {_n(self.width)} {_n(self.height)}">'
            + "".join(self._ops) + "</svg>"
        )


def paint_drawing(c, drawing, x: float, y: float) -> None:
    """Draw a reportlab.graphics Drawing on either canvas type."""
    if isinstance(c, SvgCanvas):
        c.draw_drawing(drawing, x, y)
    else:
        renderPDF.draw(drawing, c, x, y)


# Drivers round a custom paper size to their own units. A page box a hair
# shorter than the paper keeps that rounding from spilling onto a blank
# extra label or feeding a blank length of receipt.
PAGE_SAFETY_MM = 0.4


def print_page_html(pages: Iterable[str], width_mm: float, height_mm: float, title: Optional[str] = None) -> str:
    """Browser print document: one fixed-size page per SVG, exact @page size."""
    sheets = "\n".join(f'<div class="page">{svg}</div>' for svg in pages)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>{html.escape(title or "Print")}</title>
<style>
  @page {{ size: {width_mm:.3f}mm {height_mm:.3f}mm; margin: 0; }}
  html, body {{ margin: 0; padding: 0; background: #fff; color: #000; }}
  .page {{
    position: relative;
    width: {width_mm:.3f}mm;
    height: {max(1.0, height_mm - PAGE_SAFETY_MM):.3f}mm;
    overflow: hidden;
    break-inside: avoid;
    break-after: page;
    page-break-after: always;
  }}
  .page:last-child {{ break-after: auto; page-break-after: auto; }}
  .page > svg {{ position: absolute; top: 0; left: 0; display: block; }}
  svg text {{ font-family: Helvetica, Arial, "Liberation Sans", sans-serif; fill: #000; white-space: pre; }}
</style>
</head>
<body>
{sheets}
</body>
</html>
"""
