"""Draws certificate_catalog bodies. Called by PDFService.generate_certificate_pdf."""
from __future__ import annotations

import re
from datetime import date, datetime, time

from reportlab.lib import colors
from reportlab.platypus import CondPageBreak, Flowable, KeepTogether

from app.services.certificate_catalog import BY_KEY
from app.utils import pdf_service as P
from app.utils.time import format_bill_date

_TOKEN = re.compile(r"\{(\w+)(?::(\d+))?\}")
_DEFAULT_DOTS = 40
_PRONOUNS = {
    "Male": {"he_she": "he", "his_her": "his", "him_her": "him"},
    "Female": {"he_she": "she", "his_her": "her", "him_her": "her"},
}
_ANY_PRONOUN = {"he_she": "he / she", "his_her": "his / her", "him_her": "him / her"}


def _dots(n: int) -> str:
    # A space every few dots lets a long blank wrap instead of jumping to its own line.
    return " ".join("." * min(10, n - i) for i in range(0, n, 10))


class _RuledLines(Flowable):
    """Lines to write on; splits across pages."""

    def __init__(self, count: int, gap: float = 19):
        super().__init__()
        self.count, self.gap = count, gap

    def wrap(self, avail_width, avail_height):
        self.width = avail_width
        return avail_width, self.count * self.gap

    def split(self, avail_width, avail_height):
        fit = int(avail_height // self.gap)
        if fit < 1:
            return []
        if fit >= self.count:
            return [self]
        return [_RuledLines(fit, self.gap), _RuledLines(self.count - fit, self.gap)]

    def draw(self):
        self.canv.setLineWidth(0.4)
        self.canv.setStrokeColor(colors.HexColor("#777777"))
        for i in range(self.count):
            y = (self.count - 1 - i) * self.gap + 1
            self.canv.line(0, y, self.width, y)


class _TickBoxes(Flowable):
    """A row of labelled boxes, ticked when chosen. Wraps when too wide."""
    BOX = 8.5
    GAP = 16

    def __init__(self, options, chosen, size: float = 10):
        super().__init__()
        self.options, self.chosen = list(options), set(chosen or ())
        layout = P.active_pdf_layout()
        self.size = size * (layout.font_scale if layout is not None else 1)
        self.row_h = self.size + 6

    def _place(self, width):
        from reportlab.pdfbase.pdfmetrics import stringWidth
        placed, x, row = [], 0.0, 0
        for option in self.options:
            font = P._canvas_font("Helvetica-Bold" if option in self.chosen else "Helvetica")
            w = self.BOX + 4 + stringWidth(option, font, self.size)
            if x and x + w > width:
                x, row = 0.0, row + 1
            placed.append((x, row, option, font))
            x += w + self.GAP
        return placed, row + 1

    def natural_width(self):
        placed, _ = self._place(10_000)
        from reportlab.pdfbase.pdfmetrics import stringWidth
        x, _row, option, font = placed[-1]
        return x + self.BOX + 4 + stringWidth(option, font, self.size) + 1

    def wrap(self, avail_width, avail_height):
        self.placed, self.rows = self._place(avail_width)
        self.width, self.height = avail_width, self.rows * self.row_h
        return self.width, self.height

    def draw(self):
        c = self.canv
        for x, row, option, font in self.placed:
            y = self.height - (row + 1) * self.row_h + 4
            c.setLineWidth(0.8)
            c.setStrokeColor(colors.black)
            c.rect(x, y - 0.8, self.BOX, self.BOX, stroke=1, fill=0)
            if option in self.chosen:
                c.setLineWidth(1.5)
                c.line(x + 1.8, y + 3.2, x + 3.6, y + 1.0)
                c.line(x + 3.6, y + 1.0, x + self.BOX - 1.2, y + 6.2)
            c.setFillColor(colors.black)
            c.setFont(font, self.size)
            c.drawString(x + self.BOX + 4, y, option)


class _Body:
    def __init__(self, service, data: dict, width: float):
        self.cert = BY_KEY[data["type"]]
        self.data, self.width = data, width
        self.fields = {f["key"]: f for f in self.cert["fields"]}
        self.values = data.get("values") or {}
        size = self.cert.get("size", 10.5)
        normal = service.styles["Normal"]
        lead = 1.3 if size < 10 else 1.5

        def style(name, **kw):
            base = dict(parent=normal, fontName="Helvetica", fontSize=size, leading=size * lead,
                        textColor=colors.black, spaceAfter=size * 0.5)
            return P._paragraph_style(name, **{**base, **kw})

        self.size = size
        self.p = style("CertBody", alignment=4)
        self.left = style("CertLeft", spaceAfter=0)
        self.styles = {
            "": self.p,
            "bold": style("CertBold", fontName="Helvetica-Bold"),
            "note": style("CertNote", fontName="Helvetica-BoldOblique", alignment=4),
        }
        self.h = style("CertHeading", fontName="Helvetica-Bold", fontSize=size + 1, spaceBefore=4, spaceAfter=4,
                       keepWithNext=1)
        self.cell = style("CertCell", fontSize=9.5, leading=12, spaceAfter=0)
        self.cell_c = style("CertCellCentre", fontSize=9.5, leading=12, spaceAfter=0, alignment=1)

    # ── values ──────────────────────────────────────────────────────────
    def _person(self, key: str):
        """Tokens that are not form fields; None when `key` is not one."""
        d = self.data
        patient, doctor = d.get("patient") or {}, d.get("doctor") or {}
        v = self.values
        if key == "patient":
            return patient.get("name", "")
        if key == "doctor":
            return doctor.get("name", "")
        if key == "address":
            return patient.get("address", "")
        if key == "declarant":
            return v.get("guardian_signatory") or patient.get("name", "")
        if key == "attendant_or_patient":
            return v.get("attendant_name") or patient.get("name", "")
        if key == "witness":
            return ", ".join(x for x in (v.get("witness_name"), v.get("witness_mobile")) if x)
        if key == "certificate_date":
            return format_bill_date(d.get("date"))
        return None

    def raw(self, key: str) -> str:
        """Plain text for a key, formatted for print; '' when empty."""
        person = self._person(key)
        if person is not None:
            return person
        value = self.values.get(key)
        if value in (None, "", []):
            return ""
        kind = (self.fields.get(key) or {}).get("type")
        if isinstance(value, list):
            return ", ".join(value)
        try:
            if kind == "date":
                return date.fromisoformat(value).strftime("%d/%m/%Y")
            if kind == "datetime":
                return datetime.fromisoformat(value).strftime("%d/%m/%Y %I:%M %p")
            if kind == "time":
                return time.fromisoformat(value).strftime("%I:%M %p")
        except ValueError:
            pass
        return str(value)

    def _token(self, match) -> str:
        key, dots = match.group(1), match.group(2)
        n = int(dots) if dots is not None else _DEFAULT_DOTS
        if key.lower() in _ANY_PRONOUN:
            gender = (self.data.get("patient") or {}).get("gender", "")
            text = _PRONOUNS.get(gender, _ANY_PRONOUN)[key.lower()]
            return text[0].upper() + text[1:] if key[0].isupper() else text
        if key == "relation":
            name = P._esc(self.data.get("guardian_name"))
            rel = self.data.get("guardian_relation") or "S/o, D/o, W/o"
            return f"{rel} <b>{name}</b>" if name else f"{rel} {_dots(30)}"
        text = P._esc(self.raw(key))
        if text:
            return f"<b>{text}</b>" if n else text
        if key == "doctor":
            return f"Dr. {_dots(n)}"
        options = (self.fields.get(key) or {}).get("options")
        if options:
            return " / ".join(P._esc(o) for o in options)
        return _dots(n)

    def text(self, template: str) -> str:
        # "…viral fever." typed into a sentence that ends with its own full stop
        return _TOKEN.sub(self._token, template).replace(".</b>.", ".</b>")

    # ── blocks ──────────────────────────────────────────────────────────
    def build(self) -> list:
        out = []
        for block in self.cert["body"]:
            out.extend(getattr(self, f"_b_{block[0]}")(*block[1:]))
        return out

    def _para(self, text, style):
        return P.Paragraph(text, style)

    def _b_p(self, text, style=""):
        return [self._para(self.text(text), self.styles[style])]

    def _b_p_when(self, key, texts, default):
        return self._b_p(texts.get(self.values.get(key)) or texts[default])

    def _b_h(self, text):
        return [self._para(text, self.h)]

    def _b_rule(self):
        return [P._spacer(1, 6), P._hr_flowable(width="100%", thickness=0.5, color=colors.black), P._spacer(1, 4)]

    def _b_list(self, items, numbered=False):
        style = P._paragraph_style("CertList", parent=self.p, fontSize=self.size, leading=self.size * 1.35,
                                   leftIndent=18, bulletIndent=2, spaceAfter=self.size * 0.35,
                                   alignment=4, textColor=colors.black)
        return [
            P.Paragraph(self.text(item), style, bulletText=f"{i}." if numbered else "\u2022")
            for i, item in enumerate(items, 1)
        ]

    def _b_free(self, key, lines):
        typed = self.raw(key)
        if not typed:
            return [_RuledLines(lines, 24), P._spacer(1, 10)]
        return [self._para(P._esc(part, empty="&nbsp;"), self.p) for part in typed.split("\n")]

    def _b_text(self, label, key, lines, ruled):
        typed = P._esc(self.raw(key))
        if typed:
            return [self._para(f"<b>{label}:</b> {typed}", self.left), P._spacer(1, 7)]
        if ruled and lines == 1:
            from reportlab.pdfbase.pdfmetrics import stringWidth
            label_w = stringWidth(f"{label}: ", "Helvetica-Bold", self.left.fontSize) + 8
            if label_w < self.width * 0.45:  # write beside the label
                return [self._plain_table(
                    [[self._para(f"<b>{label}:</b>", self.left), ""]], [label_w, self.width - label_w],
                    (("LINEBELOW", (1, 0), (1, 0), 0.4, colors.HexColor("#777777")),
                     ("TOPPADDING", (0, 0), (-1, -1), 5)),
                ), P._spacer(1, 4)]
        blank = _RuledLines(lines) if ruled else P._RLSpacer(1, lines * 14)
        head = self._para(f"<b>{label}:</b>", self.left)
        if ruled and lines > 3:  # long enough to run over a page
            return [CondPageBreak(70), head, blank, P._spacer(1, 7)]
        return [KeepTogether([head, blank, P._spacer(1, 7)])]

    def _plain_table(self, rows, widths, extra=()):
        table = P.Table(rows, colWidths=widths)
        table.setStyle(P._table_style([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            *extra,
        ]))
        return table

    def _b_pairs(self, pairs):
        cells = [
            self._para(f"<b>{label}:</b> {P._esc(self.raw(key)) or _dots(30)}", self.left) for label, key in pairs
        ]
        return [self._plain_table([cells], [self.width / len(cells)] * len(cells)), P._spacer(1, 3)]

    def _b_checks(self, label, key):
        boxes = _TickBoxes(self.fields[key]["options"], self.values.get(key), self.size - 0.5)
        head = self._para(f"<b>{label}:</b>", self.left)
        side = self.width * 0.27
        if boxes.natural_width() <= self.width - side - 8:
            return [self._plain_table([[head, boxes]], [side, self.width - side]), P._spacer(1, 3)]
        return [KeepTogether([head, boxes, P._spacer(1, 6)])]

    def _b_yesno(self, text, key):
        chosen = {self.values[key].upper()} if self.values.get(key) else ()
        boxes = _TickBoxes(("YES", "NO"), chosen, self.size - 0.5)
        side = max(boxes.natural_width() + 10, 90)
        return [self._plain_table([[self._para(text, self.left), boxes]], [self.width - side, side])]

    def _boxed(self, rows, widths, head=False):
        table = P.Table(rows, colWidths=widths, repeatRows=1 if head else 0)
        table.setStyle(P._table_style([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            *([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F2F2F2"))] if head else []),
        ]))
        return [table, P._spacer(1, 8)]

    def _cell(self, text, style=None):
        """A value, or an empty cell tall enough to write in."""
        return self._para(text, style or self.cell) if text else P._RLSpacer(1, 14)

    def _b_grid(self, columns):
        rows = [
            [self._para(f"<b>{head}</b>", self.cell_c) for head, _ in columns],
            [self._cell(P._esc(self.raw(key)), self.cell_c) for _, key in columns],
        ]
        return self._boxed(rows, [self.width / len(columns)] * len(columns), head=True)

    def _b_form(self, rows, widths):
        cells = [[self._cell(self.text(c)) for c in row] for row in rows]
        return self._boxed(cells, [self.width * w for w in widths])

    def _b_rows(self, key, min_rows):
        columns = self.fields[key]["columns"]
        typed = self.values.get(key) or []
        number_w = 30
        rows = [[self._para("<b>No.</b>", self.cell)] + [
            self._para(f"<b>{P._esc(c['label'])}</b>", self.cell) for c in columns]]
        for i in range(max(min_rows, len(typed))):
            row = typed[i] if i < len(typed) else {}
            rows.append([self._para(str(i + 1), self.cell)]
                        + [self._cell(P._esc(row.get(c["key"]))) for c in columns])
        return self._boxed(rows, [number_w] + [(self.width - number_w) / len(columns)] * len(columns), head=True)

    def _stamp(self) -> str:
        when = self.data.get("date_time")
        if isinstance(when, datetime):
            return when.strftime("%d/%m/%Y %I:%M %p")
        return format_bill_date(when)

    def _doctor_lines(self) -> str:
        doctor = self.data.get("doctor") or {}
        extra = [P._esc(doctor.get("qualification"))]
        if doctor.get("registration"):
            extra.append(f"Reg. No. {P._esc(doctor['registration'])}")
        return "".join(f"<br/>{line}" for line in extra if line)

    def _b_sign(self, signers, dated):
        n = len(signers)
        small = P._paragraph_style("CertSign", parent=self.left, fontName="Helvetica", fontSize=9, leading=11.5,
                                   textColor=colors.black, alignment=0)
        cells = []
        for label, key in signers:
            name = P._esc(self.raw(key)) or _dots(20)
            if key == "doctor":
                name += self._doctor_lines()
            elif key == "attendant_name" and self.raw("attendant_relation"):
                name += f"<br/>Relation: {P._esc(self.raw('attendant_relation'))}"
            cells.append(self._para(f"<b>{label}</b><br/>Name: {name}", small))
        gap = 16
        if n == 1:  # a lone signature sits on the right, where the stamp goes
            row, widths = ["", *cells], [self.width * 0.55, self.width * 0.45]
        else:
            row, widths = [], []
            for cell in cells:
                row += [cell, ""]
                widths += [(self.width - gap * (n - 1)) / n, gap]
            row, widths = row[:-1], widths[:-1]
        table = P.Table([row], colWidths=widths)
        table.setStyle(P._table_style([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            *[("LINEABOVE", (c, 0), (c, 0), 0.6, colors.black) for c, cell in enumerate(row) if cell != ""],
        ]))
        block = [P._RLSpacer(1, 44), table]
        if dated:
            block += [P._spacer(1, 6), self._para(f"<b>Date & Time:</b> {self._stamp()}", small)]
        return [KeepTogether(block)]

    def _b_signline(self, label, key):
        name = P._esc(self.raw(key)) or _dots(30)
        cell = self._para(f"<b>{label}</b><br/>{name}", self.cell)
        row = [cell, "", self._para(self._stamp(), self.cell)]
        table = self._plain_table([row], [self.width * 0.45, self.width * 0.32, self.width * 0.23], (
            ("LINEBELOW", (1, 0), (1, 0), 0.5, colors.black),
            ("TOPPADDING", (0, 0), (-1, -1), 12), ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ("LEFTPADDING", (2, 0), (2, 0), 8),
        ))
        return [table, P._spacer(1, 4)]


def certificate_title(data: dict) -> str:
    cert = BY_KEY[data["type"]]
    typed = (data.get("values") or {}).get(cert.get("title_field") or "")
    return typed or cert["title"]


def info_rows(data: dict) -> list[list[tuple[str, str]]]:
    """Patient box: same details, same order as the hospital's own forms."""
    patient = data.get("patient") or {}
    age_gender = " / ".join(x for x in (patient.get("age"), patient.get("gender"), patient.get("marital_status")) if x)
    guardian = " ".join(x for x in (data.get("guardian_relation"), data.get("guardian_name")) if x) \
        if data.get("guardian_name") else ""
    left = [("MRN", patient.get("mrn")), ("Name", patient.get("name")), ("Father / Husband", guardian),
            ("Age / Gender", age_gender)]
    number_label = "Certificate No" if BY_KEY[data["type"]]["group"] == "certificate" else "Form No"
    right = [(number_label, data.get("number") or "Not issued"), ("Date", format_bill_date(data.get("date"))),
             ("Mobile No.", patient.get("phone")), ("Address", patient.get("address"))]
    return [[a, b] for a, b in zip(left, right)]


def body_flowables(service, data: dict, width: float) -> list:
    return _Body(service, data, width).build()
