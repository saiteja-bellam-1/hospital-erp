"""Which paper a document is printed on: its standard sheet, or a receipt roll.

The paper for one print is, in order: `?paper=` on the request (the person
picked it in the print dialog), then the hospital setting for that document,
then the hospital default. Routes do not deal with any of this: PDFService
asks `resolve_paper`, and PrintPaperMiddleware tells the browser what it got.

`?format=html` asks for the browser print page (exact @page size) instead of a
PDF. Roll printers need it: Chrome rescales a PDF to the driver's paper.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs

STANDARD_PAPER = "standard"
THERMAL_WIDTHS_MM = {"80mm": 80.0, "58mm": 58.0}
PAPERS = (STANDARD_PAPER, *THERMAL_WIDTHS_MM)


def normalize_paper(value: object, default: Optional[str] = STANDARD_PAPER) -> Optional[str]:
    text = str(value or "").strip().lower()
    if text in ("a4", "a5"):
        return STANDARD_PAPER
    return text if text in PAPERS else default


@dataclass
class PrintRequest:
    paper: Optional[str] = None
    html: bool = False
    # Filled in while the document is generated.
    used_paper: Optional[str] = None
    document: str = ""
    served_html: bool = False


_request: ContextVar[Optional[PrintRequest]] = ContextVar("print_request", default=None)


def current_print_request() -> Optional[PrintRequest]:
    return _request.get()


def resolve_paper(setting: Optional[str], document: str = "") -> str:
    """Paper for a document that can print on a roll; records the choice."""
    req = _request.get()
    paper = (req.paper if req else None) or normalize_paper(setting)
    if req:
        req.used_paper = paper
        req.document = document
    return paper


class PrintPaperMiddleware:
    """Reads ?paper= / ?format=html and labels the response.

    Plain ASGI on purpose: the context variable has to reach the route, and the
    response headers are only known after the document has been generated.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            await self.app(scope, receive, send)
            return
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        req = PrintRequest(
            paper=normalize_paper((query.get("paper") or [""])[0], None),
            html=(query.get("format") or [""])[0] == "html",
        )

        async def send_labelled(message):
            if message["type"] == "http.response.start" and req.used_paper and message["status"] < 400:
                headers = [
                    (k, v) for k, v in message.get("headers", [])
                    if not (req.served_html and k.lower() == b"content-type")
                ]
                if req.served_html:
                    headers.append((b"content-type", b"text/html; charset=utf-8"))
                headers.append((b"x-print-paper", req.used_paper.encode()))
                headers.append((b"x-print-document", req.document.encode()))
                headers.append((b"x-print-papers", ",".join(PAPERS).encode()))
                message = {**message, "headers": headers}
            await send(message)

        token = _request.set(req)
        try:
            await self.app(scope, receive, send_labelled)
        finally:
            _request.reset(token)
