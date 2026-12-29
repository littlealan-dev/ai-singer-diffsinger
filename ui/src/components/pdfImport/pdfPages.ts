// SIG-246: the PDF's own pages, drawn by PDF.js, with every bar's box on every staff they show (UI spec §5.5). The
// boxes are the server's, from the PDF reader.
import type { PDFDocumentProxy } from "pdfjs-dist";
import type { PdfImportPages } from "../../api";
import type { Drawing, DrawnPage, Rect, SheetRect } from "./osmdPages";

export type PdfDoc = { doc: PDFDocumentProxy; pages: { width: number; height: number }[] };

export async function openPdf(data: ArrayBuffer): Promise<PdfDoc> {
  // The legacy build also runs on older tablets and phones.
  const [pdfjs, worker] = await Promise.all([
    import("pdfjs-dist/legacy/build/pdf.mjs"),
    import("pdfjs-dist/legacy/build/pdf.worker.min.mjs?url"),
  ]);
  pdfjs.GlobalWorkerOptions.workerSrc = worker.default;
  const files = `${import.meta.env.BASE_URL}pdfjs/`; // for fonts a PDF names but doesn't hold (vite.config.ts)
  const doc = await pdfjs.getDocument({
    data, cMapUrl: `${files}cmaps/`, cMapPacked: true, standardFontDataUrl: `${files}standard_fonts/`,
  }).promise;
  const pages = await Promise.all(Array.from({ length: doc.numPages }, async (_, i) => {
    const { width, height } = (await doc.getPage(i + 1)).getViewport({ scale: 1 });
    return { width, height };
  }));
  return { doc, pages };
}

export const closePdf = (pdf: PdfDoc | null | undefined) => void pdf?.doc.loadingTask.destroy();

/** The PDF's pages with the draft's bars on them, in the shape the circles are placed in. */
export function pdfDrawing(pdf: PdfDoc, map: PdfImportPages): Drawing {
  const cells: Record<string, SheetRect> = {};
  const systemOf: Record<number, number> = {};
  const sheets = pdf.pages.map((size, sheet): DrawnPage => {
    const read = map.pages.find((p) => p.page === sheet + 1);
    const bars = read?.bars ?? [];
    const [sx, sy] = read ? [size.width / read.width, size.height / read.height] : [1, 1];
    for (const { bar, line, staves } of bars) {
      systemOf[bar] = line;
      for (const s of staves) cells[`${bar}:${s.staff}`] = { sheet, x: s.x * sx, y: s.y * sy, w: s.w * sx, h: s.h * sy };
    }
    const [first, last] = [bars[0], bars[bars.length - 1]];
    return {
      ...size, padX: size.width * 0.01, padY: size.height * 0.005,
      firstBar: first?.bar ?? 0, lastBar: last?.bar ?? 0, firstLabel: first?.label ?? "", lastLabel: last?.label ?? "",
    };
  });
  return { sheets, cells, systemOf, titleArea: titleArea(sheets, cells), pdf: pdf.doc };
}

/** Above the first line of music, on the first page that has any. */
function titleArea(sheets: DrawnPage[], cells: Record<string, SheetRect>): SheetRect | null {
  const sheet = sheets.findIndex((s) => s.firstBar > 0);
  const boxes: Rect[] = Object.values(cells).filter((c) => c.sheet === sheet);
  if (!boxes.length) return null;
  const x = Math.min(...boxes.map((b) => b.x));
  const top = Math.min(...boxes.map((b) => b.y));
  const y = sheets[sheet].height * 0.015;
  return { sheet, x, y, w: Math.max(...boxes.map((b) => b.x + b.w)) - x, h: Math.max(15, top - 20 - y) };
}
