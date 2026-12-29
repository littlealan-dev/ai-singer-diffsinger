// The page picker's model (UI spec §5.2–5.4): which bars each page holds, how many of them are circled,
// and where the circles go. Prices are the server's; nothing here computes one.
import type { PdfImport, PdfQuestion } from "../../api";
import { circleRects, type Drawing, type SheetRect } from "./osmdPages";

export type BarRange = [number, number];
export type Mark = { q: PdfQuestion; rects: SheetRect[] }; // a circle's ellipses on one page
// noBar: how many of the page's circled count have no bar (words outside the music); they always count.
// bars: null on a page without music, which can't be ticked.
export type PageView = { sheet: number; bars: BarRange | null; label: string; circled: number; noBar: number; marks: Mark[] };

/** [2, 3, 4, 7] → "2–4, 7" */
export function pageRanges(pages: number[]): string {
  return mergeRanges(pages.map((n) => [n, n])).map(([a, b]) => (a === b ? `${a}` : `${a}–${b}`)).join(", ");
}

/** Ascending ranges, with those that touch joined: [[8,14],[15,18],[26,30]] → [[8,18],[26,30]] */
export function mergeRanges(ranges: BarRange[]): BarRange[] {
  const out: BarRange[] = [];
  for (const [a, b] of ranges) {
    const last = out[out.length - 1];
    if (last && a <= last[1] + 1) last[1] = Math.max(last[1], b);
    else out.push([a, b]);
  }
  return out;
}

export const barsIn = (ranges: BarRange[]) => ranges.reduce((n, [a, b]) => n + b - a + 1, 0);
const inside = (ranges: BarRange[], bar: number) => ranges.some(([a, b]) => bar >= a && bar <= b);

/** How much is circled inside `ranges`, counted as the quote counts it (backend §11), without the circles that have
 * no bar: a staff-bar once however many circles it is in, and 1 for a spot to check or a missing bar. */
export function circledIn(questions: PdfQuestion[], ranges: BarRange[]): number {
  const cells = new Set<string>();
  let spots = 0;
  for (const q of questions) {
    if (!q.barIndexes.length) continue;
    if (q.need === "check" || !q.staves.length) {
      if (inside(ranges, q.barIndexes[0])) spots += 1;
      continue;
    }
    for (const bar of q.barIndexes) {
      if (!inside(ranges, bar)) continue;
      for (const s of q.staves) cells.add(`${bar}:${s.partId}:${s.staff}`);
    }
  }
  return cells.size + spots;
}

export const circlesWithoutBar = (questions: PdfQuestion[]) => questions.filter((q) => !q.barIndexes.length).length;

export function pageViews(record: PdfImport, drawing: Drawing): PageView[] {
  // A drawing numbers staves through the whole score; a question names a part and its staff.
  const firstStaff = new Map<string, number>();
  let staff = 1;
  for (const part of record.draft?.parts ?? []) {
    firstStaff.set(part.partId, staff);
    staff += part.staves;
  }
  const views: PageView[] = drawing.sheets.map((sheet, k) => {
    if (!sheet.lastBar) return { sheet: k, bars: null, label: "No music", circled: 0, noBar: 0, marks: [] };
    const bars: BarRange = [sheet.firstBar, sheet.lastBar];
    const noBar = k === (drawing.titleArea?.sheet ?? 0) ? circlesWithoutBar(record.questions) : 0;
    const label = sheet.firstBar === sheet.lastBar
      ? `Bar ${sheet.firstLabel}`
      : `Bars ${sheet.firstLabel}–${sheet.lastLabel}`;
    return { sheet: k, bars, label, circled: circledIn(record.questions, [bars]) + noBar, noBar, marks: [] };
  });
  for (const q of record.questions) {
    const staves = q.staves.map((s) => (firstStaff.get(s.partId) ?? 1) + s.staff - 1);
    const rects = circleRects(drawing, q.barIndexes, staves, q.beforeBar);
    for (const view of views) {
      const here = rects.filter((r) => r.sheet === view.sheet);
      if (here.length) view.marks.push({ q, rects: here });
    }
  }
  for (const view of views) {
    view.marks.sort((a, b) => a.rects[0].y - b.rects[0].y || a.rects[0].x - b.rects[0].x);
  }
  return views;
}

/** The ticks to start from: every page with music, or once the bars are chosen, the pages that hold them. The score so far holds
 * only the chosen bars, so all of its pages. */
export function startingTicks(record: PdfImport, views: PageView[]): boolean[] {
  const chosen = record.scoreSoFar ? null : record.chosenBars;
  return views.map(({ bars }) => !!bars && (!chosen || chosen.some(([a, b]) => a <= bars[1] && b >= bars[0])));
}
