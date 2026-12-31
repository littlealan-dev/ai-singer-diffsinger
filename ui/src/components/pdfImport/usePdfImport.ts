import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  cancelPdfImport,
  createPdfImport,
  fetchPdfImport,
  fetchPdfImportAvailability,
  fetchPdfImportFile,
  fetchPdfImportPages,
  requestPdfImportQuote,
  sendPdfImportFeedback,
  startPdfImportRepair,
  stopPdfImport,
  type PdfImport,
  type PdfImportAvailability,
  type PdfImportQuote,
} from "../../api";
import {
  pdfImportCancelled, pdfImportDoneSeen, pdfImportDownloaded, pdfImportDropped, pdfImportConvertClicked, pdfImportErrorShown,
  pdfImportPagesShown, pdfImportRoundSeen, pdfImportStopped,
} from "../../analytics";
import { progressPollDelayMs } from "../../progressPolling";
import { chime, noticeInBackground } from "../../tabNotice";
import { errorCode, errorCopy } from "./copy";
import { drawScore, type Drawing } from "./osmdPages";
import { closePdf, openPdf, pdfDrawing, type PdfDoc } from "./pdfPages";
import { mergeRanges, pageViews, startingTicks, type BarRange, type PageView } from "./pages";

// One PDF import: the record (the server's, polled while it is being fixed), the pages drawn for it, and the user's
// choice of pages with its quote. The studio reloads the Song whenever the import ends or starts a new round, so the
// score, the chat and the credits always come from the server (UI spec §5.1, §5.6).

const QUOTE_DEBOUNCE_MS = 300;
const OFF: PdfImportAvailability = { enabled: false, maxBytes: 20 * 1024 * 1024, maxPages: 40 };

export const isOpen = (record: PdfImport | null | undefined) =>
  record?.status === "choosing" || record?.status === "repairing";
export const isPdf = (file: File) => file.type === "application/pdf" || /\.pdf$/i.test(file.name);

type Options = {
  signedIn: boolean;
  // Changes when the user's credits change, so the quote's balance is read again after a top-up.
  billingKey: string;
  onSongChanged: (songId: string) => void;
};

export type PdfImportControls = ReturnType<typeof usePdfImport>;

export function usePdfImport({ signedIn, billingKey, onSongChanged }: Options) {
  const [limits, setLimits] = useState<PdfImportAvailability>(OFF);
  const [records, setRecords] = useState<Record<string, PdfImport>>({});
  const [activeId, setActiveId] = useState<string | null>(null);
  // The PDF being read: its POST is in flight. `error` is set when that POST failed, so there is no record.
  const [reading, setReading] = useState<{ fileName: string; error: string | null } | null>(null);
  const [drawn, setDrawn] = useState<{ key: string; drawing: Drawing } | null>(null);
  // The agent's last checked version, drawn while it works.
  const [live, setLive] = useState<{ id: string; at: string; pdf: PdfDoc } | null>(null);
  const [drawFailed, setDrawFailed] = useState(false);
  const [drawAttempt, setDrawAttempt] = useState(0);
  const [ticked, setTicked] = useState<boolean[]>([]);
  const [viewer, setViewer] = useState<number | null>(null);
  const [title, setTitle] = useState("");
  const [quote, setQuote] = useState<PdfImportQuote | null>(null);
  const [quoteAttempt, setQuoteAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  const onSongChangedRef = useRef(onSongChanged);
  onSongChangedRef.current = onSongChanged;
  const recordsRef = useRef(records);
  recordsRef.current = records;
  const activeIdRef = useRef(activeId);
  activeIdRef.current = activeId;
  const requested = useRef(new Set<string>());
  // The latest round of each import that its Song's chat has been read with.
  const roundsRead = useRef<Record<string, number>>({});

  const active = activeId ? records[activeId] ?? null : null;
  const open = isOpen(active);

  useEffect(() => {
    if (!signedIn) {
      setLimits(OFF);
      setRecords({});
      return;
    }
    let cancelled = false;
    // Without an answer, PDFs simply aren't offered.
    fetchPdfImportAvailability().then((answer) => !cancelled && setLimits(answer), () => undefined);
    return () => { cancelled = true; };
  }, [signedIn]);

  /** Keep a record. When it ends, or comes back to choosing, the Song has changed on the server. */
  const accept = useCallback((record: PdfImport) => {
    const before = recordsRef.current[record.id];
    // An ended import never opens again: this answer was read before it ended, and only arrives now.
    if (before && !isOpen(before) && isOpen(record)) return;
    recordsRef.current = { ...recordsRef.current, [record.id]: record };
    setRecords(recordsRef.current);
    // A repair this tab saw running chimes once when it ends, unless its Song is in sight.
    if (before?.status === "repairing" && record.status !== "repairing"
      && !noticeInBackground() && activeIdRef.current !== record.id) chime();
    if (activeIdRef.current !== record.id) return;
    // The Song on screen is out of date once its import has ended or is at a later round than its chat. The first
    // answer can already say so: the import may have moved on while the Song was loading.
    const laterRound = record.round > (roundsRead.current[record.id] ?? record.round);
    roundsRead.current[record.id] = record.round;
    const nextRound = record.status === "choosing" && (before?.status === "repairing" || laterRound);
    if (!nextRound && isOpen(record)) return;
    if (record.status === "done" && record.result) pdfImportDoneSeen(record.result.charged);
    if (record.error && before?.status === "repairing") pdfImportErrorShown("convert", record.error.code);
    if (nextRound && record.lastRound && !record.error) pdfImportRoundSeen(record.lastRound);
    if (!isOpen(record)) {
      activeIdRef.current = null; // so another answer about it doesn't reload the Song again
      setActiveId(null);
    }
    onSongChangedRef.current(record.sessionId);
  }, []);

  /** A record a card in the history needs. An open one the Song no longer follows was replaced: read it again. */
  const load = useCallback((id: string) => {
    const known = recordsRef.current[id];
    if ((known && (!isOpen(known) || activeIdRef.current === id)) || requested.current.has(id)) return;
    requested.current.add(id);
    fetchPdfImport(id).then(accept, () => undefined).finally(() => requested.current.delete(id));
  }, [accept]);

  const rate = useCallback(async (id: string, rating: number, comment: string, claim: boolean) => {
    const record = await sendPdfImportFeedback(id, rating, comment, claim);
    accept(record);
    return record;
  }, [accept]);

  /** The Song was deleted: its imports are no longer followed. */
  const forget = useCallback((songId: string) => {
    recordsRef.current = Object.fromEntries(
      Object.entries(recordsRef.current).filter(([, record]) => record.sessionId !== songId));
    setRecords(recordsRef.current);
  }, []);

  const refresh = useCallback(async (id: string) => {
    try {
      accept(await fetchPdfImport(id));
    } catch (error) {
      if (error instanceof ApiError && error.status === 404 && activeIdRef.current === id) setActiveId(null);
    }
  }, [accept]);

  /** The Song on screen changed: follow its open import, if it has one. `round` is the latest its chat shows. */
  const follow = useCallback((id: string | null, round = 1) => {
    if (id) roundsRead.current[id] = Math.max(round, roundsRead.current[id] ?? 1);
    activeIdRef.current = id;
    setActiveId(id);
    setReading(null);
    setViewer(null);
    setProblem(null);
    setQuote(null);
    if (id) void refresh(id);
  }, [refresh]);

  const read = useCallback(async (sessionId: string, file: File, replace: boolean): Promise<PdfImport | null> => {
    setReading({ fileName: file.name, error: null });
    if (file.size > limits.maxBytes) {
      pdfImportErrorShown("upload", "pdf_too_large");
      setReading({ fileName: file.name, error: errorCopy("pdf_too_large", limits) });
      return null;
    }
    try {
      const record = await createPdfImport(sessionId, file, replace);
      pdfImportDropped(record.file.bytes, record.file.pageCount);
      if (record.status === "refused") pdfImportErrorShown("upload", record.error?.code);
      accept(record);
      return record;
    } catch (error) {
      pdfImportErrorShown("upload", errorCode(error));
      setReading({ fileName: file.name, error: errorCopy(errorCode(error), limits) });
      throw error;
    }
  }, [accept, limits]);
  const clearReading = useCallback(() => setReading(null), []);

  // ---- the pages
  const drawKey = active && open ? `${active.id}:${active.scoreSoFar?.round ?? "draft"}` : null;
  const drawId = active?.id;
  const drawSoFar = Boolean(active?.scoreSoFar);
  useEffect(() => {
    if (!drawKey || !drawId) return;
    let cancelled = false;
    let pdf: PdfDoc | null = null;
    setDrawFailed(false);
    void (async () => {
      try {
        let drawing: Drawing;
        if (drawSoFar) {
          drawing = await drawScore(await (await fetchPdfImportFile(drawId, "score-so-far.musicxml")).text());
        } else {
          const [file, map] = await Promise.all([fetchPdfImportFile(drawId, "source.pdf"), fetchPdfImportPages(drawId)]);
          pdf = await openPdf(await file.arrayBuffer());
          drawing = pdfDrawing(pdf, map);
        }
        if (cancelled) closePdf(pdf);
        else setDrawn({ key: drawKey, drawing });
      } catch {
        if (!cancelled) setDrawFailed(true);
      }
    })();
    return () => {
      cancelled = true;
      closePdf(pdf);
    };
  }, [drawKey, drawId, drawSoFar, drawAttempt]);
  const drawing = drawn && drawn.key === drawKey ? drawn.drawing : null;
  const views: PageView[] = useMemo(
    () => (active && drawing ? pageViews(active, drawing) : []),
    [active, drawing],
  );

  // Each round starts from its own ticks and the title kept so far.
  const roundKey = active && open && views.length ? `${active.id}:${active.round}:${drawKey}` : null;
  const shownRound = useRef<string | null>(null);
  useEffect(() => {
    if (!roundKey || !active || shownRound.current === roundKey) return;
    shownRound.current = roundKey;
    setTicked(startingTicks(active, views));
    if (active.status === "choosing") pdfImportPagesShown(views, active);
  }, [roundKey, active, views]);
  const startTitle = active?.repair?.title ?? active?.draft?.title ?? active?.file.name.replace(/\.pdf$/i, "") ?? "";
  useEffect(() => { setTitle(startTitle.slice(0, 120)); }, [activeId, startTitle]);

  // ---- the quote: the server's price for exactly the ticked pages' bars
  const choosing = active?.status === "choosing";
  const locked = (active?.round ?? 1) > 1;
  const barRanges: BarRange[] = useMemo(
    () => mergeRanges(views.flatMap((v, i) => (ticked[i] && v.bars ? [[...v.bars] as BarRange] : []))),
    [views, ticked],
  );
  const canContinue = active?.canContinue !== false;
  const quoteKey = !choosing || !canContinue || !views.length || (!locked && !barRanges.length)
    ? null
    : `${activeId}:${active?.round}:${locked ? "" : JSON.stringify(barRanges)}`;
  useEffect(() => {
    setQuote(null);
    if (!quoteKey || !activeId) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      requestPdfImportQuote(activeId, locked ? null : barRanges).then(
        (answer) => !cancelled && setQuote(answer),
        (error) => {
          if (cancelled) return;
          // Another tab moved the import on, or it has expired: show its state.
          if (error instanceof ApiError && [404, 409, 410].includes(error.status)) void refresh(activeId);
          else {
            pdfImportErrorShown("quote", errorCode(error));
            setProblem("I couldn't get the price just now. Try again in a minute.");
          }
        },
      );
    }, QUOTE_DEBOUNCE_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
    // barRanges and locked are in quoteKey
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [quoteKey, quoteAttempt, billingKey, refresh]);

  // ---- while it is being fixed
  const repairingId = active?.status === "repairing" ? active.id : null;
  // Still followed after the user opens another Song, for its mark and the chime. A user has one repair at a time.
  const followedId = !signedIn ? null
    : repairingId ?? Object.values(records).find((record) => record.status === "repairing")?.id ?? null;
  useEffect(() => {
    if (!followedId) return;
    let cancelled = false;
    let timer = 0;
    let polls = 0;
    let failures = 0;
    const poll = async () => {
      try {
        const record = await fetchPdfImport(followedId);
        if (cancelled) return;
        polls += 1;
        failures = 0;
        accept(record);
        if (record.status !== "repairing") return;
      } catch (error) {
        if (cancelled) return;
        if (error instanceof ApiError && error.status === 404) {
          if (activeIdRef.current === followedId) setActiveId(null);
          return;
        }
        polls = 0;
        failures += 1;
      }
      timer = window.setTimeout(() => void poll(), progressPollDelayMs(polls, failures));
    };
    timer = window.setTimeout(() => void poll(), progressPollDelayMs(0, 0));
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [followedId, accept]);

  // Each version the agent has checked replaces the one before. One that can't be loaded leaves that one up.
  const liveAt = repairingId ? active?.repair?.liveScore?.at : undefined;
  const liveVersion = active?.repair?.liveScore?.version;
  useEffect(() => {
    if (!repairingId || !liveAt || !liveVersion) return;
    let cancelled = false;
    void (async () => {
      try {
        const file = await fetchPdfImportFile(repairingId, `live-score/${liveVersion}.pdf`);
        const pdf = await openPdf(await file.arrayBuffer());
        if (cancelled) closePdf(pdf);
        else setLive({ id: repairingId, at: liveAt, pdf });
      } catch (error) {
        if (!cancelled) console.warn("live score not shown", error);
      }
    })();
    return () => { cancelled = true; };
  }, [repairingId, liveAt, liveVersion]);
  useEffect(() => () => closePdf(live?.pdf), [live]);
  useEffect(() => { if (!repairingId) setLive(null); }, [repairingId]);

  // While choosing there is no polling: a Convert in another tab shows when this one is looked at again.
  useEffect(() => {
    if (!choosing || !activeId) return;
    const onFocus = () => void refresh(activeId);
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [choosing, activeId, refresh]);

  // ---- actions
  const run = async (action: (record: PdfImport) => Promise<void>) => {
    if (!active || busy) return;
    setBusy(true);
    setProblem(null);
    try {
      await action(active);
    } catch (error) {
      const code = errorCode(error);
      pdfImportErrorShown("action", code);
      if (["quote_expired", "quote_changed", "insufficient_credits", "free_plan"].includes(code ?? "")) {
        setQuoteAttempt((n) => n + 1);
      } else if (["title_invalid", "repair_active", "song_busy", "whole_score_only"].includes(code ?? "")) {
        setProblem(errorCopy(code, limits));
      } else if (error instanceof ApiError && [404, 409, 410].includes(error.status)) {
        await refresh(active.id);
      } else {
        setProblem("That didn't work. Try again in a minute.");
      }
    } finally {
      setBusy(false);
    }
  };

  const fix = () => run(async (record) => {
    if (!quote) return;
    if (!title.trim()) {
      setProblem(errorCopy("title_invalid", limits));
      return;
    }
    pdfImportConvertClicked({
      round: record.round,
      pages: ticked.filter(Boolean).length,
      circledBars: quote.circledBars,
      credits: quote.credits,
      titleEdited: title.trim() !== startTitle.trim(),
    });
    const started = await startPdfImportRepair(record.id, {
      quoteId: quote.quoteId, credits: quote.credits, title: title.trim(),
    });
    setViewer(null);
    // A repair that couldn't start is already back in choosing: it went through repairing on the server.
    if (started.status === "choosing" && isOpen(recordsRef.current[record.id])) {
      recordsRef.current = { ...recordsRef.current, [record.id]: { ...record, status: "repairing" } };
    }
    accept(started);
  });
  const stop = () => run(async (record) => {
    pdfImportStopped(record.repair?.fraction ?? 0);
    accept(await stopPdfImport(record.id));
  });
  const downloaded = useRef(false);
  const cancel = () => run(async (record) => {
    pdfImportCancelled(record.round, downloaded.current);
    accept(await cancelPdfImport(record.id));
  });
  const download = () => run(async (record) => {
    const url = URL.createObjectURL(await fetchPdfImportFile(record.id, "score-so-far.musicxml"));
    const link = document.createElement("a");
    link.href = url;
    link.download = `${(title.trim() || startTitle).replace(/[/\\:*?"<>|]/g, "-")} (not finished).musicxml`;
    link.click();
    URL.revokeObjectURL(url);
    downloaded.current = true;
    pdfImportDownloaded(record.round);
  });

  return {
    limits, records, active, open, reading, load, forget, follow, read, clearReading,
    live: live?.id === repairingId ? live : null,
    drawing, drawFailed, retryDrawing: () => setDrawAttempt((n) => n + 1),
    views, ticked, setTicked, locked, viewer, setViewer,
    title, setTitle, quote, busy, problem, fix, stop, cancel, download, rate,
  };
}
