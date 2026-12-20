// SIG-246 prototype: draw each PDF page's bars of a MusicXML file with OSMD, in OSMD's own layout (UI spec §5.5).
// OSMD reads the file once, then draws page after page at a fixed width. Each page is kept as an SVG string with
// every bar's box on every staff, so thumbnails and the viewer reuse the same drawing and the circles sit on it.

export const DRAW_WIDTH = 800; // px; thumbnails scale this down, the viewer scales it to the panel

export type Rect = { x: number; y: number; w: number; h: number }; // in % of the drawing's width and height

export type PageDrawing = {
  svg: string;
  width: number; // px of the drawing
  height: number;
  cells: Record<string, Rect>; // `${bar}:${staff}`, bar in score order from 1, staff from 1, in px
  systemOf: Record<number, number>; // bar → the system it sits on, 0 at the top
  titleArea: Rect | null; // above the first system, when the title is drawn on this page; in px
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
    const osmd = new OpenSheetMusicDisplay(host, {
      autoResize: false,
      backend: "svg",
      pageFormat: "Endless",
      newSystemFromXML: false, // OSMD's own line breaks: bars per line needn't match the PDF (Alan, 2026-12-20)
      newPageFromXML: false,
    });
    await osmd.load(xml);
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
      osmd.render();
      onPage(i, snapshot(osmd, host, head, p.bars));
      await new Promise((r) => window.setTimeout(r, 0)); // let the page paint between drawings
    }
  } finally {
    host.remove();
  }
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function snapshot(osmd: any, host: HTMLElement, head: boolean, [first, last]: [number, number]): PageDrawing {
  const svgEl = host.querySelector("svg") as SVGSVGElement;
  const width = parseFloat(svgEl.getAttribute("width") || `${DRAW_WIDTH}`);
  const height = parseFloat(svgEl.getAttribute("height") || "1000");
  const unit = 10 * (osmd.Zoom ?? 1); // OSMD's layout unit is 10 px at zoom 1
  const cells: Record<string, Rect> = {};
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
      const pos = gm.PositionAndShape.AbsolutePosition;
      const size = gm.PositionAndShape.Size;
      // the box's height follows the bar's content; the staff itself is its staff line's height, from the top line
      const staffHeight = gm.ParentStaffLine?.StaffHeight ?? 4;
      const r = { x: pos.x * unit, y: pos.y * unit, w: size.width * unit, h: staffHeight * unit };
      cells[`${bar}:${s + 1}`] = r;
      let k = systems.indexOf(gm.ParentMusicSystem);
      if (k < 0) k = systems.push(gm.ParentMusicSystem) - 1;
      systemOf[bar] = k;
      top = Math.min(top, r.y);
      left = Math.min(left, r.x);
      right = Math.max(right, r.x + r.w);
    });
  }
  svgEl.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svgEl.setAttribute("preserveAspectRatio", "xMidYMin meet");
  svgEl.removeAttribute("width");
  svgEl.removeAttribute("height");
  svgEl.removeAttribute("style");
  const titleArea = head && Number.isFinite(top) ? { x: left, y: 8, w: right - left, h: Math.max(20, top - 3 * unit - 8) } : null;
  return { svg: svgEl.outerHTML, width, height, cells, systemOf, titleArea };
}

// One rect per system the circle's bars sit on, padded 8 px left and right, 6 px above and below (UI spec §5.4),
// in % of the drawing. A circle with no bar goes round the title area.
export function circleRects(d: PageDrawing, bars: number[], staves: number[]): Rect[] {
  const px: Rect[] = [];
  if (!bars.length) {
    if (d.titleArea) px.push(d.titleArea);
  } else {
    const bySystem = new Map<number, Rect>();
    for (const b of bars) {
      for (const s of staves) {
        const c = d.cells[`${b}:${s}`];
        if (!c) continue;
        const k = d.systemOf[b];
        const r = bySystem.get(k);
        bySystem.set(k, r ? union(r, c) : c);
      }
    }
    px.push(...bySystem.values());
  }
  return px.map((r) => ({
    x: ((r.x - 8) / d.width) * 100,
    y: ((r.y - 6) / d.height) * 100,
    w: ((r.w + 16) / d.width) * 100,
    h: ((r.h + 12) / d.height) * 100,
  }));
}

function union(a: Rect, b: Rect): Rect {
  const x = Math.min(a.x, b.x);
  const y = Math.min(a.y, b.y);
  return { x, y, w: Math.max(a.x + a.w, b.x + b.w) - x, h: Math.max(a.y + a.h, b.y + b.h) - y };
}
