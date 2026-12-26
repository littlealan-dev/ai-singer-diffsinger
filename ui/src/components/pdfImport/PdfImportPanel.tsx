import { useEffect, useRef, useState, type CSSProperties, type MouseEvent } from "react";
import clsx from "clsx";
import { ArrowLeft, Check, ChevronLeft, ChevronRight, X } from "lucide-react";
import { pdfImportNoteOpened, pdfImportViewerOpened } from "../../analytics";
import { noteFor } from "./copy";
import { barsIn, type PageView } from "./pages";
import type { ScoreDrawing, SheetRect } from "./osmdPages";
import { FixButton } from "./PdfImportCard";
import type { PdfImportControls } from "./usePdfImport";
import "./pdfImport.css";

// The score panel while a PDF import is open (UI spec §5.3): the pages OSMD draws of the draft, or of the score so far.

// On a phone-sized page there is no room beside a circle either, so its note opens as the drawer.
const isTouch = () => window.matchMedia("(hover: none), (max-width: 640px)").matches;

export default function PdfImportPanel({ controls, onTopUp }: { controls: PdfImportControls; onTopUp: () => void }) {
  const { active, open, views, viewer, drawFailed, retryDrawing } = controls;
  const header = !open || !active
    ? "Opening your PDF…"
    : active.status === "repairing" ? "Converting your PDF…" : `Choose the pages · ${active.file.name}`;
  return (
    <div className="pdf-import-panel" data-testid="pdf-import-panel">
      <div className="pdf-panel-header"><span className="chat-subtitle">{header}</span></div>
      {open && drawFailed ? (
        <div className="pdf-panel-message" role="alert">
          <p>I couldn't draw the pages.</p>
          <button type="button" className="pdf-link" onClick={retryDrawing}>Try again</button>
        </div>
      ) : !open || !active || !views.length ? (
        <Reading />
      ) : active.status === "repairing" ? (
        <Working controls={controls} />
      ) : (
        <PagePicker controls={controls} />
      )}
      {active?.status === "choosing" && viewer !== null && views[viewer] ? (
        <PageViewer controls={controls} index={viewer} onTopUp={onTopUp} />
      ) : null}
    </div>
  );
}

/** Three skeletons: how many pages there are isn't known until OSMD has drawn them. */
function Reading() {
  return (
    <div className="pdf-picker" role="status" aria-label="Reading your PDF">
      <p>Reading your PDF…</p>
      <div className="pdf-grid">
        {[1, 2, 3].map((n) => <div key={n} className="pdf-thumb pdf-skeleton" />)}
      </div>
    </div>
  );
}

function PageArt({ view, drawing, alt }: { view: PageView; drawing: ScoreDrawing | null; alt: string }) {
  const sheet = drawing?.sheets[view.sheet];
  if (!sheet) return null;
  const label = alt ? { role: "img", "aria-label": alt } : { "aria-hidden": true };
  // OSMD's own SVG of the file the server sent; its text is escaped by OSMD's DOM calls.
  return <div className="pdf-svg" {...label} dangerouslySetInnerHTML={{ __html: sheet.svg }} />;
}

function Working({ controls }: { controls: PdfImportControls }) {
  const { views, ticked, drawing, active } = controls;
  const chosen = views.filter((_, i) => ticked[i]);
  // The line moves down the pages with the progress, so it needs no timer of its own.
  const at = (active?.repair?.fraction ?? 0) * chosen.length;
  return (
    <div className="pdf-working">
      <p className="pdf-small">Your pages as read so far, while the AI works. The finished score replaces them here.</p>
      {chosen.map((view, i) => (
        <div key={view.sheet} className="pdf-working-page">
          <PageArt view={view} drawing={drawing} alt={`Page ${view.sheet + 1}`} />
          <div className="pdf-scan" style={{ animationDelay: `${-((at + i) % 1) * 4}s` }} />
        </div>
      ))}
    </div>
  );
}

function PageTick({ controls, index, children, className }: {
  controls: PdfImportControls; index: number; children: React.ReactNode; className: string;
}) {
  const { ticked, setTicked, locked } = controls;
  const on = ticked[index] ?? false;
  return (
    <label className={clsx(className, { locked })} title={locked ? "This round carries on with the pages you chose" : undefined}>
      <input
        type="checkbox"
        aria-label={`Page ${index + 1}`}
        checked={on}
        disabled={locked}
        onChange={() => setTicked(ticked.map((t, k) => (k === index ? !t : t)))}
      />
      <span className={clsx("pdf-tick", { on })} aria-hidden="true">{on ? <Check size={14} strokeWidth={3} /> : null}</span>
      {children}
    </label>
  );
}

function PagePicker({ controls }: { controls: PdfImportControls }) {
  const { views, drawing, ticked, setTicked, locked, setViewer } = controls;
  // A circle with no bar counts whichever pages are ticked: words outside the music are always checked.
  const circled = views.reduce((n, v, i) => n + v.noBar + (ticked[i] ? v.circled - v.noBar : 0), 0);
  const openPage = (index: number) => {
    pdfImportViewerOpened(index + 1);
    setViewer(index);
  };
  return (
    <div className="pdf-picker">
      <div className="pdf-pages-intro">
        <p>{locked ? "Your score so far." : "Tick the pages you want as a score."}</p>
        {locked ? null : (
          <div className="pdf-select-links">
            <button type="button" className="pdf-link" onClick={() => setTicked(views.map(() => true))}>Select all</button>
            <span aria-hidden="true">·</span>
            <button type="button" className="pdf-link" onClick={() => setTicked(views.map(() => false))}>Select none</button>
          </div>
        )}
      </div>
      {circled > 0 && ticked.some(Boolean) ? (
        <p className="pdf-review-line">
          {locked
            ? `${circled} ${circled === 1 ? "spot" : "spots"} left to check · click a page to see them`
            : `${circled} circled ${circled === 1 ? "bar" : "bars"} to check on the ticked pages · click a page to see them`}
        </p>
      ) : null}
      <div className="pdf-grid">
        {views.map((view, i) => (
          <div key={view.sheet} className={clsx("pdf-page-card", { off: !ticked[i] })} data-testid="pdf-page">
            <button type="button" className="pdf-thumb" onClick={() => openPage(i)} aria-label={`Open page ${i + 1}`}>
              <PageArt view={view} drawing={drawing} alt="" />
              {view.circled > 0 ? (
                <span className="pdf-chip">
                  <span className="pdf-chip-ring" aria-hidden="true" /> {view.circled}{" "}
                  {locked
                    ? view.circled === 1 ? "spot left" : "spots left"
                    : view.circled === 1 ? "bar to check" : "bars to check"}
                </span>
              ) : null}
            </button>
            <PageTick controls={controls} index={i} className="pdf-page-foot">
              <span className="pdf-page-text">
                <span className="pdf-page-name">Page {i + 1}</span>
                <span className="pdf-page-meta">{view.label}</span>
              </span>
            </PageTick>
          </div>
        ))}
      </div>
    </div>
  );
}

function PageViewer({ controls, index, onTopUp }: { controls: PdfImportControls; index: number; onTopUp: () => void }) {
  const { views, drawing, setViewer, locked, active } = controls;
  const canContinue = active?.canContinue !== false;
  const view = views[index];
  const [hover, setHover] = useState<string | null>(null);
  const [pinned, setPinned] = useState<string | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  const touch = isTouch();
  const shown = view.marks.find((mark) => mark.q.id === (pinned ?? hover)) ?? null;
  useEffect(() => { setPinned(null); setHover(null); }, [index]);

  const closeNote = () => {
    setPinned(null);
    setHover(null);
    opener.current?.focus();
  };
  const onKeyRef = useRef<(event: KeyboardEvent) => void>(() => undefined);
  onKeyRef.current = (event) => {
    if (event.key === "Escape") {
      if (pinned) closeNote();
      else setViewer(null);
    } else if (event.key === "ArrowLeft" && index > 0) setViewer(index - 1);
    else if (event.key === "ArrowRight" && index < views.length - 1) setViewer(index + 1);
  };
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      // The arrows belong to the field being typed in.
      if ((event.target as HTMLElement | null)?.closest?.("input:not([type=checkbox]), textarea")) return;
      onKeyRef.current(event);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  const note = shown ? (
    <Note
      key={shown.q.id}
      box={shown.rects[0]}
      floating={!touch}
      focus={pinned !== null}
      onClose={closeNote}
      {...noteFor(shown.q)}
    />
  ) : null;
  return (
    <div className="pdf-viewer" role="dialog" aria-label={`Page ${index + 1}`}>
      <div className="pdf-viewer-head">
        <button type="button" className="pdf-icon-button" onClick={() => setViewer(null)} aria-label="Back to pages">
          <ArrowLeft size={18} />
        </button>
        <div className="pdf-viewer-title">
          <h2>Page {index + 1} of {views.length}</h2>
          <span className="pdf-small">
            {view.label}{view.circled ? ` · ${view.circled} ${locked ? "left" : "circled"}` : ` · ${barsIn([view.bars])} bars`}
          </span>
        </div>
        <PageTick controls={controls} index={index} className="pdf-include"><span>Use this page</span></PageTick>
      </div>
      <div className="pdf-viewer-body">
        <button type="button" className="pdf-nav" onClick={() => setViewer(index - 1)} disabled={index === 0} aria-label="Previous page">
          <ChevronLeft size={22} />
        </button>
        <div className="pdf-viewer-scroll" onClick={() => setPinned(null)}>
          <div className="pdf-page">
            <PageArt view={view} drawing={drawing} alt={`Page ${index + 1}`} />
            {view.marks.flatMap(({ q, rects }, n) => rects.map((r, k) => (
              <button
                type="button"
                key={`${q.id}-${k}`}
                className={clsx("pdf-circle", { on: shown?.q.id === q.id })}
                style={{
                  left: `${r.x}%`, top: `${r.y}%`, width: `${r.w}%`, height: `${r.h}%`,
                  transform: `rotate(${(n + k) % 2 ? 0.6 : -0.6}deg)`,
                  // The smaller circle goes on top, so one inside another can still be opened.
                  zIndex: Math.max(1, 10_000 - Math.round(r.w * r.h)),
                }}
                aria-label={noteFor(q).title}
                onMouseEnter={() => { if (!touch) setHover(q.id); }}
                onMouseLeave={() => { if (!touch) setHover(null); }}
                onClick={(event: MouseEvent<HTMLButtonElement>) => {
                  event.stopPropagation();
                  opener.current = event.currentTarget;
                  if (pinned !== q.id) pdfImportNoteOpened(q.kind);
                  setPinned(pinned === q.id ? null : q.id);
                }}
              />
            )))}
            {touch ? null : note}
          </div>
        </div>
        <button type="button" className="pdf-nav" onClick={() => setViewer(index + 1)} disabled={index === views.length - 1} aria-label="Next page">
          <ChevronRight size={22} />
        </button>
      </div>
      {touch ? note : null}
      <div className="pdf-viewer-bar">
        <span className="pdf-small">
          {view.marks.length
            ? `${touch ? "Tap" : "Point at"} a circle to see what ${
                canContinue ? "I'll check. You don't need to fix anything: the AI does." : "is left."}`
            : canContinue ? "Nothing on this page looked doubtful. The AI still checks every bar." : "Nothing is circled on this page."}
        </span>
        {/* The chat's card has Fix It beside the panel; on a stacked layout the chat is out of view. */}
        {canContinue ? (
          <span className="pdf-viewer-fix"><FixButton controls={controls} onTopUp={onTopUp} /></span>
        ) : null}
      </div>
    </div>
  );
}

function Note({ title, paragraphs, box, floating, focus, onClose }: {
  title: string; paragraphs: string[]; box: SheetRect; floating: boolean; focus: boolean; onClose: () => void;
}) {
  const close = useRef<HTMLButtonElement | null>(null);
  useEffect(() => { if (focus) close.current?.focus({ preventScroll: true }); }, [focus]);
  const below = box.y + box.h < 70;
  const style: CSSProperties | undefined = floating
    ? {
        left: `${Math.min(Math.max(box.x, 2), 52)}%`,
        ...(below ? { top: `calc(${box.y + box.h}% + 10px)` } : { bottom: `calc(${100 - box.y}% + 10px)` }),
      }
    : undefined;
  return (
    <div
      className={clsx("pdf-note", floating ? "floating" : "drawer")}
      style={style}
      role="dialog"
      aria-label={title}
      onClick={(event) => event.stopPropagation()}
    >
      <div className="pdf-note-head">
        <strong>{title}</strong>
        <button ref={close} type="button" className="pdf-icon-button small" onClick={onClose} aria-label="Close"><X size={14} /></button>
      </div>
      {paragraphs.map((text) => <p key={text}>{text}</p>)}
      <p className="pdf-note-foot">The AI will sort this out. Nothing for you to do.</p>
    </div>
  );
}
