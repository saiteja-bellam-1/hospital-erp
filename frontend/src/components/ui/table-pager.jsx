import React, { useEffect, useState } from 'react';
import { ChevronLeft, ChevronRight, ChevronsLeft, ChevronsRight } from 'lucide-react';
import { Button } from './button';
import { Input } from './input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './select';

export const PAGE_SIZES = [25, 50, 100, 200];

/** Rows per page, remembered on this computer. */
export function usePageSize(storageKey, fallback = 50) {
  const [size, setSize] = useState(() => {
    try {
      const saved = Number(localStorage.getItem(storageKey));
      return PAGE_SIZES.includes(saved) ? saved : fallback;
    } catch {
      return fallback;
    }
  });
  const update = (next) => {
    setSize(next);
    try { localStorage.setItem(storageKey, String(next)); } catch { /* storage blocked */ }
  };
  return [size, update];
}

/** First, last, and the pages around the current one; null marks a gap. */
export function pageNumbers(page, pages) {
  if (pages <= 7) return Array.from({ length: pages }, (_, i) => i);
  const start = Math.max(1, Math.min(page - 1, pages - 5));
  const end = Math.min(pages - 2, Math.max(page + 1, 4));
  const out = [0];
  if (start > 1) out.push(null);
  for (let i = start; i <= end; i += 1) out.push(i);
  if (end < pages - 2) out.push(null);
  out.push(pages - 1);
  return out;
}

/** Pager for server-paged tables. `page` is zero-based. */
export function TablePager({ page, pageSize, total, onPage, onPageSize, loading = false, noun = 'rows' }) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const [jump, setJump] = useState('');
  useEffect(() => { setJump(''); }, [page, pages]);

  const go = (next) => {
    const target = Math.min(pages - 1, Math.max(0, next));
    if (target !== page) onPage(target);
  };
  const submitJump = (e) => {
    e.preventDefault();
    const n = parseInt(jump, 10);
    if (n) go(n - 1);
    setJump('');
  };
  const changeSize = (value) => {
    const next = Number(value);
    // Keep the first row on screen in view.
    onPageSize(next, Math.floor((page * pageSize) / next));
  };
  const step = (label, target, Icon, disabled) => (
    <Button type="button" size="sm" variant="outline" className="h-8 w-8 p-0"
      aria-label={label} title={label} disabled={disabled || loading} onClick={() => go(target)}>
      <Icon className="h-4 w-4" />
    </Button>
  );

  return (
    <nav aria-label="Table pages" className="flex flex-wrap items-center gap-x-5 gap-y-2 py-2 text-sm text-gray-600">
      <span className="tabular-nums">
        {(page * pageSize + 1).toLocaleString()}–{Math.min(total, (page + 1) * pageSize).toLocaleString()} of{' '}
        <span className="font-medium text-gray-900">{total.toLocaleString()}</span> {noun}
      </span>
      {pages > 1 && (
        <div className="flex flex-wrap items-center gap-1">
          {step('First page', 0, ChevronsLeft, page === 0)}
          {step('Previous page', page - 1, ChevronLeft, page === 0)}
          {pageNumbers(page, pages).map((n, i) => (n === null ? (
            // eslint-disable-next-line react/no-array-index-key
            <span key={`gap-${i}`} className="px-1 text-gray-400">…</span>
          ) : (
            <Button key={n} type="button" size="sm" variant={n === page ? 'default' : 'outline'}
              className="h-8 min-w-8 px-2 tabular-nums" aria-label={`Page ${n + 1}`}
              aria-current={n === page ? 'page' : undefined}
              disabled={loading && n !== page} onClick={() => go(n)}>
              {(n + 1).toLocaleString()}
            </Button>
          )))}
          {step('Next page', page + 1, ChevronRight, page >= pages - 1)}
          {step('Last page', pages - 1, ChevronsRight, page >= pages - 1)}
        </div>
      )}
      {pages > 7 && (
        <form onSubmit={submitJump} className="flex items-center gap-2">
          <span>Go to page</span>
          <Input className="h-8 w-16" inputMode="numeric" aria-label="Go to page" value={jump}
            onChange={(e) => setJump(e.target.value.replace(/\D/g, ''))} />
        </form>
      )}
      <div className="flex items-center gap-2">
        <span>Rows</span>
        <Select value={String(pageSize)} onValueChange={changeSize}>
          <SelectTrigger className="h-8 w-20" aria-label="Rows per page"><SelectValue /></SelectTrigger>
          <SelectContent>
            {PAGE_SIZES.map((n) => <SelectItem key={n} value={String(n)}>{n}</SelectItem>)}
          </SelectContent>
        </Select>
      </div>
    </nav>
  );
}
