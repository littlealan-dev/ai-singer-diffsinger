// The PDF import's fixed copy (UI spec §5.4, §6.4). The chat model writes everything that needs judgement.
import { ApiError, type PdfImport, type PdfQuestion } from "../../api";

const KIND_NOTES: Record<string, [title: string, note: string]> = {
  part: [
    "which voice is this?",
    "This line shows only some of the singers' staves, and the page doesn't say which voice they belong to. The AI will work out which voice each staff is, from the lines before and after.",
  ],
  "rest-or-longer": [
    "bar not filled",
    "The notes here don't fill the whole bar. Usually a rest is printed small or hidden, or a note is held longer. The AI will check which.",
  ],
  ink: [
    "something not read",
    "Something printed here (a stem, a dot or a small sign) isn't in the first reading. The AI will look again at what's printed.",
  ],
  other: [
    "rhythm doesn't add up",
    "As first read, the notes in this bar add up to more or less than a full bar. The AI will read the rhythm again, note by note.",
  ],
};
const UNKNOWN_KIND: [string, string] = [
  "to check",
  "The first reading wasn't sure about this spot. The AI will check it against the page.",
];

const CHECK_NOTES: Record<string, string> = {
  bars: "the bars here don't match the page: one is missing, extra, or the wrong length.",
  lyrics: "the words sung here don't match the page.",
  words: "some words on the page aren't in the score (a title, a credit or a direction).",
  signs: "a sign here (a clef, a key, an accidental, a rest or a mark) doesn't match the page.",
  notes: "the notes here aren't where the page prints them.",
  stems: "the stems or beams here don't match the page.",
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

/** What a circle's note says. The reader's and the check's own text never reaches the client. */
export function noteFor(q: PdfQuestion): { title: string; paragraphs: string[] } {
  if (q.kind === "agent") {
    return {
      title: `${place(q)}: ${q.need === "check" ? "not checked yet" : "still to fix"}`,
      paragraphs: [q.what, q.why].filter((line): line is string => Boolean(line)),
    };
  }
  if (q.kind === "check") {
    const found = CHECK_NOTES[q.category ?? ""] ?? "something here doesn't match the page.";
    return { title: `${place(q)}: still to fix`, paragraphs: [`A check against your PDF found that ${found}`] };
  }
  const [title, note] = KIND_NOTES[q.kind] ?? UNKNOWN_KIND;
  return { title: `${place(q)}: ${title}`, paragraphs: [note] };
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
