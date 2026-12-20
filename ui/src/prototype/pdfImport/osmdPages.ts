// SIG-246 prototype: draw each PDF page's bars of a MusicXML file with OSMD, laid out as the app's page view lays out
// a score (UI spec §5.5): A4 pages, at the zoom the share page fits to the score (fitPageZoom: the largest zoom at
// which a typical line holds 3 bars). So the bars per line and the lines per page are OSMD's, not the PDF's.
// OSMD reads the file once, then draws page after page at a fixed width. Each PDF page's bars may take more than one
// A4 page ("sheet"). Each sheet is kept as an SVG string, with every bar's box on every staff, so thumbnails and the
// viewer reuse the same drawing and the circles sit on it.
import { applyPageLayoutZoom, fitPageZoom, SHARE_MIN_ZOOM } from "../../player/score";

export const DRAW_WIDTH = 800; // px; thumbnails scale this down, the viewer scales it to the panel

export type Rect = { x: number; y: number; w: number; h: number };
export type SheetRect = Rect & { sheet: number }; // the A4 sheet it sits on, from 0

// width, height: the SVG's own coordinate space (its viewBox, which carries OSMD's zoom); pad: 8 px across and
// 6 px down, in those coordinates
export type Sheet = { svg: string; width: number; height: number; padX: number; padY: number };

export type PageDrawing = {
  sheets: Sheet[];
  zoom: number;
  cells: Record<string, SheetRect>; // `${bar}:${staff}`, bar in score order from 1, staff from 1, in sheet coordinates
  systemOf: Record<number, number>; // bar → the system it sits on, counted across sheets
  titleArea: SheetRect | null; // above the first system, when the title is drawn on this page
};

type DrawPage = { music: boolean; bars?: [number, number] };

export async function drawPages(
  xml: string,
  pages: DrawPage[],
  onPage: (index: number, drawing: PageDrawing | null) => void,
  isCancelled: () => boolean,
): Promise<void> {
  const { OpenSheetMusicDisplay } = await import("opensheetmusicdisplay");
  const host = document.createElement("div");
  host.style.cssText = `position:absolute;left:-20000px;top:0;width:${DRAW_WIDTH}px;visibility:hidden;`;
  document.body.appendChild(host);
  try {
    // The same options as the app's page view (MainApp, PageScoreRenderer).
    const osmd = new OpenSheetMusicDisplay(host, {
      autoResize: false,
      backend: "svg",
      drawTitle: true,
      pageFormat: "A4_P",
      renderSingleHorizontalStaffline: false,
    });
    await osmd.load(xml);
    // One zoom for the whole score, fitted as the share page fits it.
    const zoom = fitPageZoom(osmd, xml, DRAW_WIDTH);
    for (let i = 0; i < pages.length; i++) {
      if (isCancelled()) return;
      const p = pages[i];
      if (!p.music || !p.bars) {
        onPage(i, null);
        continue;
      }
      const head = p.bars[0] === 1; // the title, composer and lyricist only on the page with bar 1
      osmd.setOptions({
        drawFromMeasureNumber: p.bars[0], // both count bars in score order from 1
        drawUpToMeasureNumber: p.bars[1],
        drawTitle: head, drawSubtitle: head, drawComposer: head, drawLyricist: head, drawCredits: head,
      });
      osmd.updateGraphic();
      applyPageLayoutZoom(osmd, zoom, SHARE_MIN_ZOOM);
      osmd.render();
      onPage(i, snapshot(osmd, host, head, p.bars, zoom));
      await new Promise((r) => window.setTimeout(r, 0)); // let the page paint between drawings
    }
  } finally {
    host.remove();
  }
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function snapshot(osmd: any, host: HTMLElement, head: boolean, [first, last]: [number, number], zoom: number): PageDrawing {
  // OSMD sizes each sheet's SVG in screen px and draws inside a viewBox that carries the zoom, so the drawing's own
  // coordinates are 10 per OSMD unit. Keep that viewBox, and measure everything in it.
  const sheets = Array.from(host.querySelectorAll("svg")).map((svgEl) => {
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
    return { svg: svgEl.outerHTML, width, height, padX: 8 * perPx, padY: 6 * perPx };
  });
  const unit = 10; // per OSMD unit, in the viewBox's coordinates
  const musicPages: unknown[] = osmd.GraphicSheet.MusicPages;
  const cells: Record<string, SheetRect> = {};
  const systemOf: Record<number, number> = {};
  const systems: unknown[] = [];
  let top = Infinity;
  let left = Infinity;
  let right = 0;
  for (const row of osmd.GraphicSheet.MeasureList as unknown[][]) {
    row.forEach((gm: any, s: number) => { // eslint-disable-line @typescript-eslint/no-explicit-any
      if (!gm?.PositionAndShape || !gm.parentSourceMeasure) return;
      const bar = gm.parentSourceMeasure.measureListIndex + 1;
      if (bar < first || bar > last) return; // MeasureList keeps every bar; only these are drawn
      const pos = gm.PositionAndShape.AbsolutePosition; // within its own A4 sheet
      const size = gm.PositionAndShape.Size;
      const sheet = Math.max(0, musicPages.indexOf(gm.ParentMusicSystem?.Parent));
      // the box's height follows the bar's content; the staff itself is its staff line's height, from the top line
      const staffHeight = gm.ParentStaffLine?.StaffHeight ?? 4;
      const r = { sheet, x: pos.x * unit, y: pos.y * unit, w: size.width * unit, h: staffHeight * unit };
      cells[`${bar}:${s + 1}`] = r;
      let k = systems.indexOf(gm.ParentMusicSystem);
      if (k < 0) k = systems.push(gm.ParentMusicSystem) - 1;
      systemOf[bar] = k;
      if (sheet === 0) top = Math.min(top, r.y);
      left = Math.min(left, r.x);
      right = Math.max(right, r.x + r.w);
    });
  }
  const titleArea = head && Number.isFinite(top)
    ? { sheet: 0, x: left, y: 8, w: right - left, h: Math.max(20, top - 3 * unit - 8) }
    : null;
  return { sheets, zoom, cells, systemOf, titleArea };
}

// One rect per system the circle's bars sit on, padded 8 px left and right, 6 px above and below (UI spec §5.4),
// in % of its sheet. A circle with no bar goes round the title area.
export function circleRects(d: PageDrawing, bars: number[], staves: number[]): SheetRect[] {
  const px: SheetRect[] = [];
  if (!bars.length) {
    if (d.titleArea) px.push(d.titleArea);
  } else {
    const bySystem = new Map<number, SheetRect>();
    for (const b of bars) {
      for (const s of staves) {
        const c = d.cells[`${b}:${s}`];
        if (!c) continue;
        const k = d.systemOf[b];
        const r = bySystem.get(k);
        bySystem.set(k, r ? { ...union(r, c), sheet: c.sheet } : c);
      }
    }
    px.push(...bySystem.values());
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
