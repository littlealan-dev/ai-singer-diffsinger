// SIG-246: draw a MusicXML file with OSMD as the app lays out a score's pages (UI spec §5.5), and keep
// each page. A4 pages, at the size of printed music (PRINT_ZOOM). The bars per line, the lines per page and the
// number of pages are OSMD's. The page picker shows these pages only for the score so far, which isn't in the PDF:
// before that it shows the PDF's own pages (pdfPages.ts).
// Each page ("sheet") is kept as an SVG string, with every bar's box on every staff, so thumbnails and the viewer
// reuse the same drawing and the circles sit on it.
import type { PDFDocumentProxy } from "pdfjs-dist";
import { applyPageLayoutZoom, fitPageZoom, SHARE_MIN_ZOOM } from "../../player/score";

export const DRAW_WIDTH = 800; // px; thumbnails scale this down, the viewer scales it to the panel
// A staff 6 mm tall on the A4 page, as in printed music: a score takes about as many pages as its PDF.
const PRINT_ZOOM = 0.6;

export type Rect = { x: number; y: number; w: number; h: number };
export type SheetRect = Rect & { sheet: number }; // the A4 page it sits on, from 0

// width, height: the SVG's own coordinate space (its viewBox, which carries OSMD's zoom); pad: 8 px across and
// 6 px down, in those coordinates. firstBar, lastBar: the bars on this page, in score order from 1; 0
// on a page without music.
export type DrawnPage = {
  width: number; height: number; padX: number; padY: number; firstBar: number; lastBar: number;
  firstLabel: string; lastLabel: string; // the same bars' printed numbers
};
export type Sheet = DrawnPage & { svg: string };

/** Pages with every bar's box on them, so that circles can be placed: OSMD's (ScoreDrawing) or a PDF's (`pdf`). */
export type Drawing = {
  sheets: DrawnPage[];
  pdf?: PDFDocumentProxy;
  cells: Record<string, SheetRect>; // `${bar}:${staff}`, bar in score order from 1, staff from 1, in sheet coordinates
  systemOf: Record<number, number>; // bar → the system it sits on, counted through the score
  titleArea: SheetRect | null; // above the first system on the first page of music
};
export type ScoreDrawing = Drawing & { sheets: Sheet[]; zoom: number };

export async function drawScore(xml: string): Promise<ScoreDrawing> {
  const { OpenSheetMusicDisplay, FillEmptyMeasuresWithWholeRests } = await import("opensheetmusicdisplay");
  const host = document.createElement("div");
  host.style.cssText = `position:absolute;left:-20000px;top:0;width:${DRAW_WIDTH}px;visibility:hidden;`;
  const load = async (fillEmptyMeasuresWithWholeRest: number) => {
    const osmd = new OpenSheetMusicDisplay(host, {
      autoResize: false,
      backend: "svg",
      drawTitle: true,
      pageFormat: "A4_P",
      renderSingleHorizontalStaffline: false,
      fillEmptyMeasuresWithWholeRest,
    });
    await osmd.load(xml);
    return osmd;
  };
  const render = (osmd: InstanceType<typeof OpenSheetMusicDisplay>) => {
    // Smaller only when a line couldn't hold 3 bars at that size.
    const zoom = Math.min(PRINT_ZOOM, fitPageZoom(osmd, xml, DRAW_WIDTH));
    applyPageLayoutZoom(osmd, zoom, SHARE_MIN_ZOOM);
    osmd.render();
    return zoom;
  };

  document.body.appendChild(host);
  try {
    let osmd = await load(FillEmptyMeasuresWithWholeRests.No);
    let zoom: number;
    try {
      zoom = render(osmd);
    } catch (error) {
      // A lyric dash spanning systems needs the next line's first staff entry.
      // Forward-only measures lack that anchor. Invisible rests can change page
      // breaks, so retry layout just once, on a fresh drawing of the same XML.
      if (!(error instanceof TypeError) ||
          !osmd.GraphicSheet.MeasureList.some((row) => row.some((m) => m?.staffEntries.length === 0))) {
        throw error;
      }
      host.replaceChildren();
      osmd = await load(FillEmptyMeasuresWithWholeRests.YesInvisible);
      zoom = render(osmd);
    }
    return snapshot(osmd, host, zoom);
  } finally {
    host.remove();
  }
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function snapshot(osmd: any, host: HTMLElement, zoom: number): ScoreDrawing {
  // OSMD sizes each page's SVG in screen px and draws inside a viewBox that carries the zoom, so the drawing's own
  // coordinates are 10 per OSMD unit. Keep that viewBox, and measure everything in it.
  const unit = 10;
  const musicPages: unknown[] = osmd.GraphicSheet.MusicPages;
  const cells: Record<string, SheetRect> = {};
  const systemOf: Record<number, number> = {};
  const systems: unknown[] = [];
  const barRange = musicPages.map(() => [Infinity, 0]);
  const labels: Record<number, string> = {};
  let top = Infinity;
  let left = Infinity;
  let right = 0;
  for (const row of osmd.GraphicSheet.MeasureList as unknown[][]) {
    row.forEach((gm: any, s: number) => { // eslint-disable-line @typescript-eslint/no-explicit-any
      if (!gm?.PositionAndShape || !gm.parentSourceMeasure) return;
      const bar = gm.parentSourceMeasure.measureListIndex + 1;
      // Bars where every part rests are drawn as one sign with their number over it, and only the first of them has
      // a measure here. Each counts, and each gets its share of the sign, so a circle lands on its own bar.
      const count = (gm.parentSourceMeasure.isReducedToMultiRest && gm.parentSourceMeasure.multipleRestMeasures) || 1;
      const pos = gm.PositionAndShape.AbsolutePosition; // within its own page
      const size = gm.PositionAndShape.Size;
      const sheet = Math.max(0, musicPages.indexOf(gm.ParentMusicSystem?.Parent));
      // the box's height follows the bar's content; the staff itself is its staff line's height, from the top line
      const staffHeight = gm.ParentStaffLine?.StaffHeight ?? 4;
      const r = { sheet, x: pos.x * unit, y: pos.y * unit, w: size.width * unit, h: staffHeight * unit };
      const before = count > 1 ? (gm.beginInstructionsWidth ?? 0) * unit : 0; // a clef or key before the sign
      const after = count > 1 ? (gm.endInstructionsWidth ?? 0) * unit : 0;
      const w = (r.w - before - after) / count;
      let k = systems.indexOf(gm.ParentMusicSystem);
      if (k < 0) k = systems.push(gm.ParentMusicSystem) - 1;
      for (let i = 0; i < count; i++) {
        cells[`${bar + i}:${s + 1}`] = { ...r, x: r.x + before + i * w, w };
        labels[bar + i] = String(osmd.Sheet.SourceMeasures[bar - 1 + i]?.getPrintedMeasureNumber?.() ?? bar + i);
        systemOf[bar + i] = k;
      }
      barRange[sheet] = [Math.min(barRange[sheet][0], bar), Math.max(barRange[sheet][1], bar + count - 1)];
      if (sheet === 0) top = Math.min(top, r.y);
      left = Math.min(left, r.x);
      right = Math.max(right, r.x + r.w);
    });
  }
  const sheets = Array.from(host.querySelectorAll("svg")).map((svgEl, k) => {
    const pxWidth = parseFloat(svgEl.getAttribute("width") || `${DRAW_WIDTH}`);
    const pxHeight = parseFloat(svgEl.getAttribute("height") || `${DRAW_WIDTH * 1.414}`);
    const vb = (svgEl.getAttribute("viewBox") || "").split(/[\s,]+/).map(Number);
    const width = vb.length === 4 && vb[2] > 0 ? vb[2] : pxWidth / zoom;
    const height = vb.length === 4 && vb[3] > 0 ? vb[3] : pxHeight / zoom;
    svgEl.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svgEl.setAttribute("preserveAspectRatio", "xMidYMin meet");
    svgEl.removeAttribute("width");
    svgEl.removeAttribute("height");
    svgEl.removeAttribute("style");
    const perPx = width / pxWidth;
    const [firstBar, lastBar] = barRange[k] ?? [0, 0];
    return {
      svg: svgEl.outerHTML, width, height, padX: 8 * perPx, padY: 6 * perPx, firstBar, lastBar,
      firstLabel: labels[firstBar] ?? "", lastLabel: labels[lastBar] ?? "",
    };
  });
  const titleArea = Number.isFinite(top)
    ? { sheet: 0, x: left, y: 8, w: right - left, h: Math.max(20, top - 3 * unit - 8) }
    : null;
  return { sheets, zoom, cells, systemOf, titleArea };
}

// Only adjacent staff-bars may share an ellipse. A missing opening bar
// sits at the left edge of its anchor, other insertions at the right.
export function circleRects(d: Drawing, bars: number[], staves: number[], beforeBar = false): SheetRect[] {
  const px: SheetRect[] = [];
  if (!bars.length) {
    if (d.titleArea) px.push(d.titleArea);
  } else if (!staves.length) {
    const all = Object.keys(d.cells).filter((key) => key.startsWith(`${bars[0]}:`)).map((key) => d.cells[key]);
    if (all.length) {
      const box = all.reduce<Rect>(union, all[0]);
      const w = Math.min(20, box.w);
      const edge = beforeBar ? box.x : box.x + box.w;
      px.push({ ...box, sheet: all[0].sheet, x: edge - w / 2, w });
    }
  } else {
    const ordered = [...new Set(bars)].sort((a, b) => a - b);
    const previous = new Map<string, { staff: number; index: number }>();
    for (const staff of [...new Set(staves)].sort((a, b) => a - b)) {
      // A hidden cell, a skipped bar or a system break ends the run.
      for (let i = 0; i < ordered.length;) {
        const first = ordered[i++];
        const cell = d.cells[`${first}:${staff}`];
        if (!cell) continue;
        let box: Rect = cell;
        let last = first;
        while (i < ordered.length && ordered[i] === last + 1 && d.systemOf[ordered[i]] === d.systemOf[first]) {
          const next = d.cells[`${ordered[i]}:${staff}`];
          if (!next || next.sheet !== cell.sheet) break;
          box = union(box, next);
          last = ordered[i++];
        }
        // A whole-system question still gets one ellipse when every row
        // covers the same bars. Never span an intervening unmarked staff.
        const key = `${cell.sheet}:${first}:${last}`;
        const above = previous.get(key);
        const index = above && above.staff === staff - 1 ? above.index : px.length;
        px[index] = { ...(px[index] ? union(px[index], box) : box), sheet: cell.sheet };
        previous.set(key, { staff, index });
      }
    }
  }
  return px.map((r) => {
    const { width, height, padX, padY } = d.sheets[r.sheet] ?? d.sheets[0];
    return {
      sheet: r.sheet,
      x: ((r.x - padX) / width) * 100,
      y: ((r.y - padY) / height) * 100,
      w: ((r.w + 2 * padX) / width) * 100,
      h: ((r.h + 2 * padY) / height) * 100,
    };
  });
}

function union(a: Rect, b: Rect): Rect {
  const x = Math.min(a.x, b.x);
  const y = Math.min(a.y, b.y);
  return { x, y, w: Math.max(a.x + a.w, b.x + b.w) - x, h: Math.max(a.y + a.h, b.y + b.h) - y };
}
