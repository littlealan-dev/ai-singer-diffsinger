// The PDF import's fixed copy (UI spec §5.4, §6.4). The chat model writes everything that needs judgement.
import { ApiError, type PdfImport, type PdfQuestion } from "../../api";

const NO_EXPLANATION = "The first reading wasn't sure about this spot. The AI will check it against the page.";

const CHECK_NOTES: Record<string, string> = {
  bars: "A bar may be missing or extra here.",
  lyrics: "The lyrics here may not match your PDF.",
  words: "Some words in your PDF may be missing from the score, such as lyrics, a title or a tempo marking.",
  signs: "Something here may not match your PDF: a note, rest, accidental, clef or other marking.",
  notes: "The notes here may be in a different order from your PDF.",
  stems: "The stems or beams here may not match your PDF.",
};

function place(q: PdfQuestion): string {
  if (!q.barIndexes.length) return "The whole score";
  const bars = q.bars.length > 1 ? `Bars ${q.bars[0]}–${q.bars[q.bars.length - 1]}` : `Bar ${q.bar ?? q.bars[0]}`;
  if (q.staves.length !== 1) return bars;
  const { partName, staff, staffCount } = q.staves[0];
  if (staffCount === 1) return `${bars}, ${partName}`;
  if (staffCount === 2) return `${bars}, ${partName}, ${staff === 1 ? "upper" : "lower"} staff`;
  return `${bars}, ${partName}, staff ${staff}`;
}

/** What a circle's note says. The PDF reader's explanation is shown word for word; the check's own text never reaches the client. */
export function noteFor(q: PdfQuestion): { title: string; paragraphs: string[] } {
  if (q.kind === "agent") {
    return {
      title: `${place(q)}: ${q.need === "check" ? "not checked yet" : "still to fix"}`,
      paragraphs: [q.what, q.why].filter((line): line is string => Boolean(line)),
    };
  }
  if (q.kind === "check") {
    // "May": this check has false alarms.
    return { title: place(q), paragraphs: [CHECK_NOTES[q.category ?? ""] ?? "Something here may not match your PDF."] };
  }
  return { title: place(q), paragraphs: [q.why || NO_EXPLANATION] };
}

export type ImportLimits = { maxBytes: number; maxPages: number };

export function errorCopy(code: string | undefined, limits: ImportLimits): string {
  switch (code) {
    case "not_pdf":
      return "That file isn't a PDF. Add a PDF, or a .musicxml, .xml or .mxl file.";
    case "pdf_too_large":
      return `This PDF is over ${Math.round(limits.maxBytes / (1024 * 1024))} MB. Try the pages you need as a smaller PDF.`;
    case "song_busy":
      return "Something is still running in this song. Stop it first, or wait for it to finish.";
    case "pdf_scanned":
      return "This PDF is a scan or a photo. I can read PDFs made by notation software (MuseScore, Sibelius, Finale, Dorico…). If you have the MusicXML, add that instead.";
    case "pdf_unreadable":
      return "I couldn't read the music in this PDF. If you have the MusicXML, add that instead.";
    case "pdf_encrypted":
      return "This PDF is password-protected. Remove the password and add it again.";
    case "pdf_too_many_pages":
      return `This PDF has more than ${limits.maxPages} pages. Try a PDF of just the piece you want.`;
    case "title_invalid":
      return "Give the score a title.";
    case "whole_score_only":
      return "I can only fix the whole score of this PDF. Tick every page.";
    case "repair_active":
      return "You already have a score being fixed. You can fix this one when it's done.";
    case "import_expired":
      return "This PDF import has expired. Add the PDF again to continue.";
    default:
      return "I couldn't open PDFs just now. Try again in a minute.";
  }
}

export const errorCode = (error: unknown) => (error instanceof ApiError ? error.code : undefined);

/** One line for an import that ended without a new score. */
export function endLine(record: PdfImport, limits: ImportLimits): string {
  switch (record.status) {
    case "refused":
      return errorCopy(record.error?.code ?? "pdf_unreadable", limits);
    case "stopped":
      return "Stopped. Nothing was charged.";
    case "cancelled":
      return "Cancelled.";
    case "expired":
      return errorCopy("import_expired", limits);
    default:
      return "Something went wrong while fixing your score. Nothing was charged.";
  }
}
