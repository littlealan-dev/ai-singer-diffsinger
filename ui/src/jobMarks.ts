import { useCallback, useEffect, useState } from "react";
import type { PdfImport, SingAllProgress } from "./api";

// What My songs and the page's header say about a PDF conversion or a Sing All: in progress, done or
// failed. The browser remembers each job it saw running until its Song is opened after the job ended,
// so the mark outlives a reload.

export type JobMark = {
  id: string;
  kind: "pdf" | "sing_all";
  songId: string;
  title: string;
  state: "running" | "done" | "failed";
};
type Kept = Pick<JobMark, "id" | "kind">;

const MAX_KEPT = 20;
const LABELS = { running: "In progress", done: "Done", failed: "Failed" };
export const jobMarkLabel = ({ kind, state }: JobMark) =>
  `${kind === "pdf" ? "PDF to score" : "Sing All"} · ${LABELS[state]}`;

/** Null when there is nothing to say: never started, or stopped by the user. */
function pdfMark(record: PdfImport): JobMark | null {
  const { id, sessionId: songId, status } = record;
  // Back to choosing after a repair: it ran out of budget or crashed.
  const state = status === "repairing" ? "running" : status === "done" ? "done"
    : status === "failed" || (status === "choosing" && (record.lastRound || record.error)) ? "failed" : null;
  return state && { id, kind: "pdf", songId, title: record.repair?.title ?? record.file.name, state };
}

function singAllMark(job: SingAllProgress): JobMark | null {
  const { jobId: id, songId, title, status } = job;
  if (status === "cancelled") return null;
  const state = status === "running" || status === "needs_decision" ? "running" : status === "failed" ? "failed" : "done";
  return { id, kind: "sing_all", songId, title, state };
}

function read(key: string): Kept[] {
  try {
    const kept = JSON.parse(localStorage.getItem(key) ?? "[]");
    return Array.isArray(kept) ? kept : [];
  } catch {
    return [];
  }
}

export function useJobMarks({ uid, shownSongId, imports, singAlls, loadImport, loadSingAll }: {
  uid: string | null;
  shownSongId: string | null;
  imports: Record<string, PdfImport>;
  singAlls: Record<string, SingAllProgress>;
  loadImport: (id: string) => void;
  loadSingAll: (id: string) => void;
}) {
  const key = uid && `sightsinger.job-marks.${uid}`;
  const [kept, setKept] = useState<Kept[]>([]);
  const save = useCallback((next: Kept[]) => {
    setKept(next);
    try {
      if (key) localStorage.setItem(key, JSON.stringify(next));
    } catch {
      // Storage is off or full: the marks last until the page closes.
    }
  }, [key]);

  useEffect(() => {
    const saved = key ? read(key) : [];
    setKept(saved);
    saved.forEach(({ id, kind }) => (kind === "pdf" ? loadImport : loadSingAll)(id));
  }, [key, loadImport, loadSingAll]);

  const markOf = ({ id, kind }: Kept) => {
    if (kind === "pdf") return imports[id] && pdfMark(imports[id]);
    return singAlls[id] && singAllMark(singAlls[id]);
  };

  useEffect(() => {
    if (!key) return;
    // One whose job isn't loaded yet stays.
    const still = kept.filter((job) => {
      const mark = markOf(job);
      return mark === undefined || (mark !== null && (mark.state === "running" || mark.songId !== shownSongId));
    });
    const started = [...Object.values(imports).map(pdfMark), ...Object.values(singAlls).map(singAllMark)]
      .filter((mark): mark is JobMark => mark?.state === "running" && !kept.some(({ id }) => id === mark.id))
      .map(({ id, kind }) => ({ id, kind }));
    if (started.length || still.length !== kept.length) save([...still, ...started].slice(-MAX_KEPT));
  });

  const marks = kept.map(markOf).filter((mark): mark is JobMark => Boolean(mark));
  /** The Song was deleted. */
  const forget = (songId: string) => {
    const gone = new Set(marks.filter((mark) => mark.songId === songId).map(({ id }) => id));
    save(kept.filter(({ id }) => !gone.has(id)));
  };
  return { marks, forget };
}
