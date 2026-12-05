import React from 'react';

// Live sketch of a portrait page in mm: margins, letterhead band, print
// offset and title/body/number alignment. Mirrors the PDF engine's rules
// (30pt side margin × margin factor, offsets shift all content).
const PAPER_MM = { a4: [210, 297], letter: [215.9, 279.4] };
const MARGIN_FACTOR = { compact: 0.75, standard: 1, wide: 1.35 };
const PT_TO_MM = 25.4 / 72;
const ACCENTS = { black: '#111111', navy: '#1B3A4B', teal: '#0E6B6B', maroon: '#6E2430' };

const num = (v) => {
  const n = parseFloat(v);
  return Number.isFinite(n) ? n : 0;
};

// x for a bar of width w inside [left, left + width] given an alignment.
const alignX = (align, left, width, w) => {
  if (align === 'center') return left + (width - w) / 2;
  if (align === 'right') return left + width - w;
  return left;
};

const PdfLayoutDiagram = ({ layout, includeHeader = true, letterheadGapMm = 35, footerGapMm = 0 }) => {
  const [W, H] = PAPER_MM[layout?.paper] || PAPER_MM.a4;
  const side = 30 * PT_TO_MM * (MARGIN_FACTOR[layout?.margins] || 1);
  const dx = num(layout?.offset_x_mm);
  const dy = num(layout?.offset_y_mm);
  const accent = ACCENTS[layout?.accent] || ACCENTS.black;
  const band = includeHeader ? 32 : Math.max(num(letterheadGapMm), 10);
  const bottom = 20 * PT_TO_MM + Math.max(num(footerGapMm), 0);
  const cw = W - side * 2;
  const left = side + dx;
  const top = band + dy;
  const shifted = dx !== 0 || dy !== 0;
  const cont = num(layout?.continuation_top_mm);

  const bodyWidths = [cw * 0.62, cw * 0.48, cw * 0.55];
  const tableTop = top + 26;
  const rows = [0, 1, 2, 3];
  const numColW = cw * 0.28;
  const numColX = left + cw - numColW;
  const amountW = [16, 12, 20, 14];

  return (
    <figure className="space-y-2">
      <svg
        viewBox={`-6 -6 ${W + 12} ${H + 12}`}
        className="w-full max-w-[260px] h-auto rounded border border-border bg-muted/30"
        role="img"
        aria-label="Page layout sketch"
      >
        <rect x="0" y="0" width={W} height={H} fill="#fff" stroke="#9ca3af" strokeWidth="0.8" />
        {/* Unshifted content area, shown when an offset is set. */}
        {shifted ? (
          <rect
            x={side} y={band} width={cw} height={H - band - bottom}
            fill="none" stroke="#cbd5e1" strokeWidth="0.7" strokeDasharray="3 2"
          />
        ) : null}
        {/* Letterhead: printed (accent band) or pre-printed space (hatched). */}
        {includeHeader ? (
          <g>
            <rect x={left} y={dy + 6} width={cw} height={band - 12} fill={accent} opacity="0.12" />
            <rect x={alignX('center', left, cw, cw * 0.5)} y={dy + 11} width={cw * 0.5} height={6} fill={accent} opacity="0.7" />
            <rect x={alignX('center', left, cw, cw * 0.35)} y={dy + 20} width={cw * 0.35} height={3} fill={accent} opacity="0.4" />
          </g>
        ) : (
          <g>
            <rect x="0" y="0" width={W} height={band} fill="#f1f5f9" />
            <text x={W / 2} y={band / 2 + 3} textAnchor="middle" fontSize="8" fill="#64748b">Pre-printed letterhead</text>
          </g>
        )}
        {/* Content area (shifted by the offset). */}
        <rect
          x={left} y={top} width={cw} height={H - band - bottom}
          fill="none" stroke="#94a3b8" strokeWidth="0.7" strokeDasharray="4 2"
        />
        {/* Title */}
        <rect x={alignX(layout?.title_align, left, cw, cw * 0.4)} y={top + 5} width={cw * 0.4} height={5} fill={accent} />
        {/* Body lines */}
        {bodyWidths.map((w, i) => (
          <rect key={w} x={alignX(layout?.body_align, left, cw, w)} y={top + 14 + i * 4} width={w} height={2} fill="#6b7280" />
        ))}
        {/* Table with number column */}
        <rect x={left} y={tableTop} width={cw} height={6} fill={accent} opacity="0.15" />
        {rows.map((r) => (
          <g key={r}>
            <line x1={left} x2={left + cw} y1={tableTop + 6 + (r + 1) * 7} y2={tableTop + 6 + (r + 1) * 7} stroke="#e5e7eb" strokeWidth="0.6" />
            <rect x={left + 2} y={tableTop + 9 + r * 7} width={cw * 0.45} height={2} fill="#9ca3af" />
            <rect
              x={alignX(layout?.number_align, numColX + 2, numColW - 4, amountW[r])}
              y={tableTop + 9 + r * 7} width={amountW[r]} height={2.4} fill="#111827"
            />
          </g>
        ))}
        <line x1={numColX} x2={numColX} y1={tableTop} y2={tableTop + 34} stroke="#e5e7eb" strokeWidth="0.6" />
        {/* Offset arrow from the unshifted corner to the new one. */}
        {shifted ? (
          <g stroke="#dc2626" fill="#dc2626">
            <line x1={side} y1={band} x2={left} y2={top} strokeWidth="1.2" />
            <circle cx={left} cy={top} r="2" />
          </g>
        ) : null}
        {/* Margin marks */}
        <g stroke="#2563eb" strokeWidth="0.6">
          <line x1="0" x2={side} y1={H - 12} y2={H - 12} />
          <line x1={W - side} x2={W} y1={H - 12} y2={H - 12} />
        </g>
      </svg>
      <figcaption className="text-xs text-muted-foreground leading-5">
        Side margin {side.toFixed(1)} mm · Offset {dx >= 0 ? '→' : '←'} {Math.abs(dx).toFixed(1)} mm,{' '}
        {dy >= 0 ? '↓' : '↑'} {Math.abs(dy).toFixed(1)} mm · Page 2+ top {cont > 0 ? `${cont} mm` : 'auto'}
      </figcaption>
    </figure>
  );
};

export default PdfLayoutDiagram;
