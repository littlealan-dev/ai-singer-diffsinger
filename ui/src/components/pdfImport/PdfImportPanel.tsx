import { useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type MouseEvent } from "react";
import clsx from "clsx";
import { ArrowLeft, Check, ChevronLeft, ChevronRight, Minus, Plus, X } from "lucide-react";
import { pdfImportNoteOpened, pdfImportViewerOpened } from "../../analytics";
import { noteFor } from "./copy";
import { barsIn, type PageView } from "./pages";
import type { Drawing, Sheet, SheetRect } from "./osmdPages";
import PdfPage from "./PdfPage";
import { FixButton, type PaywallActions } from "./PdfImportCard";
import type { PdfImportControls } from "./usePdfImport";
import "./pdfImport.css";

// The score panel while a PDF import is open (UI spec §5.3): the PDF's own pages, or once a round has fixed something,
// the pages OSMD draws of the score so far.

// On a phone-sized page there is no room beside a circle either, so its note opens as the drawer.
const isTouch = () => window.matchMedia("(hover: none), (max-width: 640px)").matches;

export default function PdfImportPanel({ controls, onTopUp, onUpgrade }: { controls: PdfImportControls } & PaywallActions) {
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
        <PageViewer controls={controls} index={viewer} onTopUp={onTopUp} onUpgrade={onUpgrade} />
      ) : null}
    </div>
  );
}

/** Three skeletons: how many pages there are isn't known yet. */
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

function PageArt({ view, drawing, alt }: { view: PageView; drawing: Drawing | null; alt: string }) {
  const sheet = drawing?.sheets[view.sheet];
  if (!sheet) return null;
  if (drawing.pdf) return <PdfPage doc={drawing.pdf} page={view.sheet + 1} size={sheet} alt={alt} />;
  const label = alt ? { role: "img", "aria-label": alt } : { "aria-hidden": true };
  // OSMD's own SVG of the file the server sent; its text is escaped by OSMD's DOM calls.
  return <div className="pdf-svg" {...label} dangerouslySetInnerHTML={{ __html: (sheet as Sheet).svg }} />;
}

const ago = (at: string) => {
  const minutes = Math.floor((Date.now() - Date.parse(at)) / 60_000);
  return minutes < 1 ? "just now" : `${minutes} min ago`;
};

/** The agent's last checked version, or before there is one, the chosen pages it works from. */
function Working({ controls }: { controls: PdfImportControls }) {
  const { views, ticked, drawing, active, live } = controls;
  // The line moves down the pages with the progress, so it needs no timer of its own.
  const scan = (page: number, pages: number) => {
    const at = (active?.repair?.fraction ?? 0) * pages;
    return <div className="pdf-scan" style={{ animationDelay: `${-((at + page) % 1) * 4}s` }} />;
  };
  if (live) {
    return (
      <div className="pdf-working" data-testid="pdf-live-score">
        <p><strong>Your score so far</strong> <span className="pdf-small">Work in progress · updated {ago(live.at)}</span></p>
        {live.pdf.pages.map((size, i) => (
          <div key={i} className="pdf-working-page">
            <PdfPage doc={live.pdf.doc} page={i + 1} size={size} alt={`Your score so far, page ${i + 1}`} />
            {scan(i, live.pdf.pages.length)}
          </div>
        ))}
      </div>
    );
  }
  const chosen = views.filter((_, i) => ticked[i]);
  return (
    <div className="pdf-working">
      <p className="pdf-small">Your pages, while the AI works. Your score so far will show here once the first changes are in.</p>
      {chosen.map((view, i) => (
        <div key={view.sheet} className="pdf-working-page">
          <PageArt view={view} drawing={drawing} alt={`Page ${view.sheet + 1}`} />
          {scan(i, chosen.length)}
        </div>
      ))}
    </div>
  );
}

function PageTick({ controls, index, children, className }: {
  controls: PdfImportControls; index: number; children: React.ReactNode; className: string;
}) {
  const { ticked, setTicked, views } = controls;
  const on = ticked[index] ?? false;
  const empty = !views[index]?.bars;
  const locked = controls.locked || empty;
  const why = empty ? "There is no music on this page" : locked ? "This round carries on with the pages you chose" : undefined;
  return (
    <label className={clsx(className, { locked })} title={why}>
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

/** A PDF's page keeps its own shape. */
const thumbShape = (drawing: Drawing | null, view: PageView): CSSProperties | undefined => {
  const page = drawing?.sheets[view.sheet];
  return page && { aspectRatio: `${page.width} / ${page.height}` };
};

function PagePicker({ controls }: { controls: PdfImportControls }) {
  const { views, drawing, ticked, setTicked, locked, setViewer } = controls;
  // A circle with no bar is about the whole score: it counts whichever pages are ticked.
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
            <button type="button" className="pdf-link" onClick={() => setTicked(views.map((v) => v.bars !== null))}>Select all</button>
            <span aria-hidden="true">·</span>
            <button type="button" className="pdf-link" onClick={() => setTicked(views.map(() => false))}>Select none</button>
          </div>
        )}
      </div>
      {circled > 0 && ticked.some(Boolean) ? (
        <p className="pdf-review-line">
          {locked
            ? `${circled} ${circled === 1 ? "spot" : "spots"} left for AI to fix · click a page to see ${circled === 1 ? "it" : "them"}`
            : `${circled} ${circled === 1 ? "bar" : "bars"} in doubt on the ticked pages for AI to fix · click a page to see ${circled === 1 ? "it" : "them"}`}
        </p>
      ) : null}
      <div className="pdf-grid">
        {views.map((view, i) => (
          <div key={view.sheet} className={clsx("pdf-page-card", { off: !ticked[i] })} data-testid="pdf-page">
            <button type="button" className="pdf-thumb" style={thumbShape(drawing, view)} onClick={() => openPage(i)} aria-label={`Open page ${i + 1}`}>
              <PageArt view={view} drawing={drawing} alt="" />
              {view.circled > 0 ? (
                <span className="pdf-chip">
                  <span className="pdf-chip-ring" aria-hidden="true" /> {view.circled}{" "}
                  {locked
                    ? view.circled === 1 ? "spot left" : "spots left"
                    : view.circled === 1 ? "bar in doubt" : "bars in doubt"}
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

// The viewer's page sizes: 1 fits the panel.
const ZOOMS = [0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3];

function PageViewer({ controls, index, onTopUp, onUpgrade }: { controls: PdfImportControls; index: number } & PaywallActions) {
  const { views, drawing, setViewer, locked, active } = controls;
  const canContinue = active?.canContinue !== false;
  const view = views[index];
  const [hover, setHover] = useState<string | null>(null);
  const [pinned, setPinned] = useState<string | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  const touch = isTouch();
  const shown = view.marks.find((mark) => mark.q.id === (pinned ?? hover)) ?? null;
  useEffect(() => { setPinned(null); setHover(null); }, [index]);

  // Zooming makes the drawn page bigger or smaller. OSMD doesn't lay it out again, so every bar and circle stays put.
  const [zoom, setZoom] = useState(1);
  const scroller = useRef<HTMLDivElement | null>(null);
  const centre = useRef<[number, number] | null>(null);
  const zoomBy = (step: 1 | -1) => {
    const el = scroller.current;
    if (el) {
      centre.current = [
        (el.scrollLeft + el.clientWidth / 2) / el.scrollWidth, (el.scrollTop + el.clientHeight / 2) / el.scrollHeight,
      ];
    }
    setZoom(ZOOMS[ZOOMS.indexOf(zoom) + step]);
  };
  // What was in the middle of the view stays there.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el || !centre.current) return;
    el.scrollLeft = centre.current[0] * el.scrollWidth - el.clientWidth / 2;
    el.scrollTop = centre.current[1] * el.scrollHeight - el.clientHeight / 2;
  }, [zoom]);
  // On a zoomed page a circle can start outside the view: its note moves to where it can be read.
  const shownId = shown?.q.id;
  useLayoutEffect(() => {
    const el = scroller.current?.querySelector<HTMLElement>(".pdf-note.floating");
    if (!el) return;
    el.style.translate = "none";
    const [seen, box] = [scroller.current!.getBoundingClientRect(), el.getBoundingClientRect()];
    const move = (from: number, to: number, low: number, high: number) =>
      from < low + 8 ? low + 8 - from : to > high - 8 ? Math.max(low + 8 - from, high - 8 - to) : 0;
    el.style.translate = `${move(box.left, box.right, seen.left, seen.right)}px ${move(box.top, box.bottom, seen.top, seen.bottom)}px`;
  }, [shownId, zoom]);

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
            {view.label}
            {view.circled ? ` · ${view.circled} ${locked ? "left" : "in doubt"}` : view.bars ? ` · ${barsIn([view.bars])} bars` : ""}
          </span>
        </div>
        <div className="zoom-controls">
          <button type="button" className="zoom-button" onClick={() => zoomBy(-1)} disabled={zoom === ZOOMS[0]} aria-label="Zoom out">
            <Minus size={16} />
          </button>
          <span className="zoom-value">{Math.round(zoom * 100)}%</span>
          <button type="button" className="zoom-button" onClick={() => zoomBy(1)} disabled={zoom === ZOOMS[ZOOMS.length - 1]} aria-label="Zoom in">
            <Plus size={16} />
          </button>
        </div>
        <PageTick controls={controls} index={index} className="pdf-include"><span>Use this page</span></PageTick>
      </div>
      <div className="pdf-viewer-body">
        <button type="button" className="pdf-nav" onClick={() => setViewer(index - 1)} disabled={index === 0} aria-label="Previous page">
          <ChevronLeft size={22} />
        </button>
        <div ref={scroller} className="pdf-viewer-scroll" onClick={() => setPinned(null)}>
          <div className="pdf-page" style={{ width: `calc(min(760px, 100%) * ${zoom})` }}>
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
            : !view.bars ? "There is no music on this page." : canContinue ? "Nothing on this page looked doubtful. The AI still checks every bar." : "Nothing is in doubt on this page."}
        </span>
        {/* The chat's card has Convert beside the panel; on a stacked layout the chat is out of view. */}
        {canContinue ? (
          <span className="pdf-viewer-fix"><FixButton controls={controls} onTopUp={onTopUp} onUpgrade={onUpgrade} /></span>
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
        left: `clamp(2%, ${box.x}%, 98% - min(340px, 90%))`, // the note's own width, in pdfImport.css
        ...(below ? { top: `calc(${box.y + box.h}% + 10px)` } : { bottom: `calc(${100 - box.y}% + 10px)` }),
      }
    : undefined;
  return (
    <div
      className={clsx("pdf-note", floating ? "floating" : "drawer", { pinned: focus })}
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
    </div>
  );
}
