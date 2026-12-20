// SIG-246 option B prototype: upload a PDF → choose pages in the score panel → Fix It from a card in the chat.
// Fake timing, no backend. The pages are Fermata's real draft of Adam's "Minuit, chrétiens", drawn by OSMD as the
// app lays out a score's pages: OSMD's pages, however many, not the PDF's (Alan, 2026-12-20). The circles are
// Fermata's questions and the check's problems on that draft (backend D15). B.1 marks them with red circles, B.2
// with sticky notes.
import { useEffect, useMemo, useRef, useState } from "react";
import clsx from "clsx";
import {
  ArrowLeft, Check, ChevronLeft, ChevronRight, FilePlus, Flame, Music2, PanelLeftClose, Plus, Send,
  Square, StickyNote, Upload, X,
} from "lucide-react";
import { circleRects, drawScore, type ScoreDrawing, type SheetRect } from "./osmdPages";

const DATA_URL = "/prototype-data/pdf-import/";

// The PDF's pages. src: a page without music, shown from the PDF (pdf.js in the product).
type Page = { src?: string; music: boolean; bars?: [number, number]; parts?: string; label?: string; circledBars: number };
type Question = {
  id: number; page: number; kind: string; category?: string; bars: number[]; staves: number[]; title: string; text: string;
};
type Data = {
  file: string; title: string; composer: string; parts: string[]; pages: Page[]; questions: Question[]; draft: string;
};
type Variant = "b1" | "b2";
type Stage = "studio" | "reading" | "pages" | "working" | "done";
type Mark = { q: Question; rects: SheetRect[] }; // a circle's ellipses on one page
// A page of the picker: one of OSMD's pages of the draft, or a PDF page where the first reading found no music.
type View =
  | { kind: "sheet"; sheet: number; bars: [number, number]; circled: number; marks: Mark[] }
  | { kind: "pdf"; page: Page };

const CREDITS = 120;
// Backend §11, round 1: 25 credits, plus 1 for every 3 circled bars on the ticked pages.
const BASE_CREDITS = 25;
const CIRCLED_BARS_PER_CREDIT = 3;

// The picker's pages: OSMD's pages in order, each PDF page without music put back where it sits among the bars.
// A page's circled bars are the staff-bars inside its circles: a bar sits on one page, so they add up.
function viewsOf(data: Data, d: ScoreDrawing): View[] {
  const marksOn = d.sheets.map(() => [] as Mark[]);
  const cellsOn = d.sheets.map(() => new Set<string>());
  const extraOn = d.sheets.map(() => 0); // a circle with no bar counts 1
  for (const q of data.questions) {
    const rects = circleRects(d, q.bars, q.staves);
    for (let k = 0; k < d.sheets.length; k++) {
      const here = rects.filter((r) => r.sheet === k);
      if (here.length) marksOn[k].push({ q, rects: here });
    }
    if (!q.bars.length) {
      if (d.titleArea) extraOn[d.titleArea.sheet] += 1;
      continue;
    }
    for (const b of q.bars) for (const st of q.staves) {
      const c = d.cells[`${b}:${st}`];
      if (c) cellsOn[c.sheet].add(`${b}:${st}`);
    }
  }
  const noMusic = data.pages
    .map((page, i) => ({ page, after: Math.max(0, ...data.pages.slice(0, i).map((p) => p.bars?.[1] ?? 0)) }))
    .filter(({ page }) => !page.music);
  const views: View[] = [];
  d.sheets.forEach((sh, k) => {
    while (noMusic.length && noMusic[0].after < sh.firstBar) views.push({ kind: "pdf", page: noMusic.shift()!.page });
    const marks = marksOn[k].sort((a, b) => a.rects[0].y - b.rects[0].y || a.rects[0].x - b.rects[0].x);
    views.push({ kind: "sheet", sheet: k, bars: [sh.firstBar, sh.lastBar], circled: cellsOn[k].size + extraOn[k], marks });
  });
  for (const { page } of noMusic) views.push({ kind: "pdf", page });
  return views;
}
const defaultTicks = (views: View[]) => views.map((v) => v.kind === "sheet");

function useVariant(): [Variant, (v: Variant) => void] {
  const initial = new URLSearchParams(window.location.search).get("v") === "b2" ? "b2" : "b1";
  const [v, setV] = useState<Variant>(initial);
  const set = (next: Variant) => {
    setV(next);
    const url = new URL(window.location.href);
    url.searchParams.set("v", next);
    window.history.replaceState(null, "", url);
  };
  return [v, set];
}

const isTouch = () => window.matchMedia("(hover: none)").matches;

// [2, 3, 4, 7] → "2–4, 7"
const pageRanges = (ns: number[]) => {
  const out: string[] = [];
  for (let k = 0; k < ns.length; k++) {
    let j = k;
    while (j + 1 < ns.length && ns[j + 1] === ns[j] + 1) j++;
    out.push(j > k ? `${ns[k]}–${ns[j]}` : `${ns[k]}`);
    k = j;
  }
  return out.join(", ");
};

// Everything the chat card and the score panel both need about the current choice of pages.
type Choice = { pages: number[]; bars: number; circled: number; questions: number; price: number; noMusic: number[] };

export default function PdfImportPrototype() {
  const [variant, setVariant] = useVariant();
  const [data, setData] = useState<Data | null>(null);
  const [stage, setStage] = useState<Stage>("studio");
  const [fileName, setFileName] = useState<string>("");
  const [ticked, setTicked] = useState<boolean[]>([]);
  const [menuOpen, setMenuOpen] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [title, setTitle] = useState("");
  const [progress, setProgress] = useState(0);
  const [viewer, setViewer] = useState<number | null>(null);
  const [drawing, setDrawing] = useState<ScoreDrawing | null>(null);
  const fileInput = useRef<HTMLInputElement | null>(null);
  const chatStream = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const d: Data = await (await fetch(DATA_URL + "data.json")).json();
      if (cancelled) return;
      setData(d);
      setTitle(d.title);
      // The draft is drawn once and kept: every view below reuses its pages.
      const xml = await (await fetch(DATA_URL + d.draft)).text();
      const drawn = await drawScore(xml);
      if (!cancelled) setDrawing(drawn);
    })();
    return () => { cancelled = true; };
  }, []);

  const views = useMemo(() => (data && drawing ? viewsOf(data, drawing) : []), [data, drawing]);
  useEffect(() => { setTicked(defaultTicks(views)); }, [views]);

  const startImport = (name?: string) => {
    if (!data) return;
    setMenuOpen(false);
    setFileName(name || data.file);
    setTicked(defaultTicks(views));
    setTitle(data.title);
    setViewer(null);
    setStage("reading");
  };

  useEffect(() => {
    if (stage !== "working") return;
    setProgress(0);
    const t = window.setInterval(() => {
      setProgress((p) => {
        if (p >= 100) {
          window.clearInterval(t);
          setStage("done");
          return 100;
        }
        return p + 4;
      });
    }, 260);
    return () => window.clearInterval(t);
  }, [stage]);

  // Like the studio chat: a new message scrolls into view.
  useEffect(() => {
    const el = chatStream.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }, [stage]);

  useEffect(() => {
    if (viewer === null) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setViewer(null); };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [viewer]);

  const restart = () => {
    setStage("studio");
    setProgress(0);
    setViewer(null);
    setTicked(defaultTicks(views));
  };
  const fixIt = () => {
    setViewer(null);
    setStage("working");
  };

  const choice: Choice | null = data
    ? (() => {
        const on = views.map((v, i) => ({ v, i })).filter(({ i }) => ticked[i]);
        const sheets = on.flatMap(({ v }) => (v.kind === "sheet" ? [v] : []));
        const circled = sheets.reduce((n, v) => n + v.circled, 0);
        return {
          pages: on.map(({ i }) => i),
          bars: sheets.reduce((n, v) => n + v.bars[1] - v.bars[0] + 1, 0),
          circled,
          questions: new Set(sheets.flatMap((v) => v.marks.map((m) => m.q.id))).size,
          price: on.length ? BASE_CREDITS + Math.ceil(circled / CIRCLED_BARS_PER_CREDIT) : 0,
          noMusic: on.filter(({ v }) => v.kind === "pdf").map(({ i }) => i),
        };
      })()
    : null;
  const spent = stage === "working" || stage === "done";

  return (
    <div className="app-shell pi-shell">
      <PrototypeBar variant={variant} setVariant={setVariant} onRestart={restart} />
      <header className="app-header">
        <div className="brand">
          <span className="brand-banner-crop" aria-label="SightSinger">
            <img className="brand-banner" src="/content/images/logo-hackaton-white.png" alt="" />
          </span>
        </div>
        {spent ? <div className="pi-song-title">{title}</div> : null}
        <div className="pi-header-right">
          <div className="credits-pill" title="Fake balance">
            <Flame size={14} className="icon" />
            <span className="pi-credits">{spent && choice ? CREDITS - choice.price : CREDITS} cr</span>
          </div>
        </div>
      </header>

      <main className="split-grid">
        <section
          className={clsx("chat-panel", dragging && "drag-active")}
          onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => { e.preventDefault(); setDragging(false); startImport(e.dataTransfer.files?.[0]?.name); }}
        >
          <div className="chat-header">
            <h2>Studio Chat</h2>
            <span className="chat-subtitle">Natural language takes, no DAW edits</span>
            <button type="button" className="panel-collapse-toggle chat-collapse-toggle" aria-label="Collapse Studio Chat">
              <PanelLeftClose size={17} aria-hidden="true" />
            </button>
          </div>
          <div className="chat-stream" ref={chatStream}>
            {stage === "studio" || !data || !choice ? (
              <div className="empty-state pi-empty">
                <p>Drop a score here to begin.</p>
                <p className="pi-empty-sub">A PDF of sheet music, or a MusicXML file.</p>
                <button type="button" className="pi-primary" onClick={() => fileInput.current?.click()}>
                  <Upload size={16} /> Choose a file
                </button>
                <button type="button" className="pi-link" onClick={() => startImport()}>
                  or try it with a sample PDF
                </button>
              </div>
            ) : (
              <ChatFlow
                stage={stage}
                data={data}
                fileName={fileName}
                title={title}
                setTitle={setTitle}
                choice={choice}
                progress={progress}
                onFix={fixIt}
                onCancel={restart}
              />
            )}
            {dragging ? <div className="drop-overlay">Drop your PDF or MusicXML</div> : null}
          </div>
          <div className="composer">
            <div className="input-row composer-row">
              <textarea placeholder={stage === "done" ? "Ask me to sing a specific part or verse..." : "Add a score first, then ask me to sing it"} rows={2} disabled={stage !== "done"} />
              <button className="send-button" disabled aria-label="Send message">
                <Send size={18} />
              </button>
              {stage === "working" ? (
                <button type="button" className="stop-work-button" aria-label="Stop" onClick={restart} title="Stop">
                  <Square size={17} fill="currentColor" aria-hidden="true" />
                </button>
              ) : null}
            </div>
            <div className="composer-menu-bar composer-toolbar" role="toolbar">
              <div className="score-picker">
                {menuOpen ? (
                  <div className="voice-picker-menu score-picker-menu" role="menu">
                    <button type="button" role="menuitem" className="voice-picker-option" onClick={() => fileInput.current?.click()}>
                      <span className="voice-picker-option-avatar recommended" aria-hidden="true"><Upload size={14} /></span>
                      <span className="voice-picker-option-copy">
                        <span className="voice-picker-option-name">Add a score…</span>
                        <span className="voice-picker-option-meta">PDF sheet music, or MusicXML</span>
                      </span>
                    </button>
                    <button type="button" role="menuitem" className="voice-picker-option" onClick={() => startImport()}>
                      <span className="voice-picker-option-avatar recommended" aria-hidden="true"><FilePlus size={14} /></span>
                      <span className="voice-picker-option-copy">
                        <span className="voice-picker-option-name">Sample PDF</span>
                        <span className="voice-picker-option-meta">Minuit, chrétiens · 7 pages</span>
                      </span>
                    </button>
                    <div className="score-picker-heading">Demo songs</div>
                    <button type="button" role="menuitem" className="voice-picker-option" disabled>
                      <span className="voice-picker-option-avatar recommended" aria-hidden="true"><Music2 size={14} /></span>
                      <span className="voice-picker-option-copy">
                        <span className="voice-picker-option-name">Amazing Grace</span>
                        <span className="voice-picker-option-meta">Not part of this prototype</span>
                      </span>
                    </button>
                  </div>
                ) : null}
                <button type="button" className={clsx("composer-tool", { open: menuOpen })} aria-label="Add a score" data-tooltip="Add a score (PDF or MusicXML)" onClick={() => setMenuOpen((o) => !o)}>
                  <Plus size={16} aria-hidden="true" />
                </button>
                <input
                  ref={fileInput}
                  type="file"
                  hidden
                  accept=".pdf,.musicxml,.xml,.mxl,application/pdf"
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    e.target.value = "";
                    if (f) startImport(f.name);
                  }}
                />
              </div>
            </div>
          </div>
        </section>
        <div className="split-handle" aria-hidden="true" />
        <div className="score-column">
          <section className="score-panel pi-score-panel" aria-label="Score preview">
            <div className="score-header">
              <div className="score-controls">
                <div className="score-subtitles">
                  <span className="chat-subtitle">
                    {{ studio: "No score yet", reading: "Opening your PDF…", pages: `Choose the pages · ${fileName}`, working: "Converting your PDF…", done: "Converted from PDF" }[stage]}
                  </span>
                </div>
              </div>
            </div>
            {data && choice ? (
              <ScoreArea
                stage={stage}
                variant={variant}
                data={data}
                views={views}
                drawing={drawing}
                ticked={ticked}
                setTicked={setTicked}
                choice={choice}
                progress={progress}
                openPage={setViewer}
                onRead={() => setStage((s) => (s === "reading" ? "pages" : s))}
              />
            ) : null}
            {data && choice && stage === "pages" && viewer !== null && views[viewer] ? (
              <PageViewer
                variant={variant}
                views={views}
                drawing={drawing}
                index={viewer}
                ticked={ticked}
                choice={choice}
                onFix={fixIt}
                onToggle={(i) => setTicked(ticked.map((t, k) => (k === i ? !t : t)))}
                onMove={(d) => setViewer((v) => (v === null ? v : Math.min(views.length - 1, Math.max(0, v + d))))}
                onClose={() => setViewer(null)}
              />
            ) : null}
          </section>
        </div>
      </main>
    </div>
  );
}

function PrototypeBar({ variant, setVariant, onRestart }: { variant: Variant; setVariant: (v: Variant) => void; onRestart: () => void }) {
  return (
    <div className="pi-proto-bar" role="toolbar" aria-label="Prototype controls">
      <span className="pi-proto-label">Prototype · option B</span>
      <div className="pi-seg">
        <button type="button" className={clsx({ on: variant === "b1" })} onClick={() => setVariant("b1")}>B.1 Circles</button>
        <button type="button" className={clsx({ on: variant === "b2" })} onClick={() => setVariant("b2")}>B.2 Sticky notes</button>
      </div>
      <button type="button" className="pi-proto-restart" onClick={onRestart}>Restart</button>
    </div>
  );
}

// ------------------------------------------------------------------ the chat: what's happening, the song, the price, Fix It
function ChatFlow({ stage, data, fileName, title, setTitle, choice, progress, onFix, onCancel }: {
  stage: Stage; data: Data; fileName: string; title: string; setTitle: (t: string) => void; choice: Choice;
  progress: number; onFix: () => void; onCancel: () => void;
}) {
  return (
    <>
      <div className="chat-message-group">
        <div className="chat-bubble user reveal">
          <p>Added <strong>{fileName}</strong>.</p>
        </div>
      </div>
      <div className="chat-message-group">
        <div className="chat-bubble assistant reveal">
          <p>
            {stage === "reading"
              ? "Opening your PDF in the score panel…"
              : "I've opened your PDF in the score panel. Tick the pages you want as a score; I've already ticked the pages with music."}
          </p>
        </div>
      </div>
      {stage !== "reading" ? (
        <div className="chat-message-group">
          <div className="chat-bubble assistant sing-all-inline-bubble reveal">
            <FixCard stage={stage} data={data} title={title} setTitle={setTitle} choice={choice} progress={progress} onFix={onFix} onCancel={onCancel} />
          </div>
        </div>
      ) : null}
      {stage === "done" ? (
        <div className="chat-message-group">
          <div className="chat-bubble assistant reveal">
            <p>Your score is ready: <strong>{choice.bars} bars</strong>, voice and piano. I checked every bar against your PDF.</p>
            <p>Which part would you like me to sing first?</p>
          </div>
        </div>
      ) : null}
    </>
  );
}

function FixCard({ stage, data, title, setTitle, choice, progress, onFix, onCancel }: {
  stage: Stage; data: Data; title: string; setTitle: (t: string) => void; choice: Choice;
  progress: number; onFix: () => void; onCancel: () => void;
}) {
  const quoting = stage === "pages";
  const nPages = choice.pages.length;
  return (
    <div className="sing-all-card sing-all-inline pi-fix-card">
      <div className="sing-all-title">
        <span className="sing-all-step">PDF to score</span>
      </div>
      {quoting ? (
        <label className="pi-field">
          <span className="pi-field-label">Song title</span>
          <input value={title} onChange={(e) => setTitle(e.target.value)} />
        </label>
      ) : (
        <h3 className="sing-all-step-title">{title}</h3>
      )}
      <span className="sing-all-muted">by {data.composer}</span>

      <table className="sing-all-table pi-fix-table">
        <tbody>
          <tr><td>Pages</td><td className="sing-all-num">{nPages ? pageRanges(choice.pages.map((i) => i + 1)) : "none"}</td></tr>
          <tr><td>Bars</td><td className="sing-all-num">{choice.bars}</td></tr>
          <tr><td>Circled bars</td><td className="sing-all-num">{choice.circled}</td></tr>
          <tr><td>Time</td><td className="sing-all-num">about 10 min</td></tr>
          <tr className="sing-all-total"><td>Fix</td><td className="sing-all-num">{choice.price} cr</td></tr>
        </tbody>
      </table>
      {quoting ? (
        <span className="sing-all-muted pi-small">
          {BASE_CREDITS} credits, plus 1 for every {CIRCLED_BARS_PER_CREDIT} circled bars.
        </span>
      ) : null}
      {quoting && choice.noMusic.length ? (
        <p className="pi-note">
          I found no music on {choice.noMusic.length === 1 ? "page" : "pages"} {pageRanges(choice.noMusic.map((i) => i + 1))}. If you keep {choice.noMusic.length === 1 ? "it" : "them"}, the AI looks again, for a little extra.
        </p>
      ) : null}

      {quoting ? (
        <>
          <div className="sing-all-total-line">
            <span className="sing-all-muted">You have {CREDITS} cr · {CREDITS - choice.price} left after</span>
            <FixButton choice={choice} onFix={onFix} />
          </div>
          <div className="pi-card-actions">
            <span className="sing-all-muted pi-small">I'll email you when it's done. If you stop it, unused credits come back.</span>
            <button type="button" className="sing-all-link" onClick={onCancel}>Cancel</button>
          </div>
        </>
      ) : stage === "working" ? (
        <div>
          <div className="pi-progress"><div style={{ width: `${progress}%` }} /></div>
          <p className="sing-all-muted pi-small">
            Fixing your score: checking all {choice.bars} bars, starting with the {choice.questions} circled spots. About {Math.max(1, Math.round((100 - progress) / 10))} min left. You can close SightSinger; I'll email you when it's ready.
          </p>
        </div>
      ) : (
        <p className="pi-done-line"><Check size={15} aria-hidden="true" /> Fixed · {choice.price} cr</p>
      )}
    </div>
  );
}

function FixButton({ choice, onFix }: { choice: Choice; onFix: () => void }) {
  return (
    <button type="button" className="selection-send pi-fix-btn" disabled={choice.pages.length === 0 || choice.price > CREDITS} onClick={onFix}>
      Fix It · {choice.price} cr
    </button>
  );
}

// ------------------------------------------------------------------ the score panel
function ScoreArea({ stage, variant, data, views, drawing, ticked, setTicked, choice, progress, openPage, onRead }: {
  stage: Stage; variant: Variant; data: Data; views: View[]; drawing: ScoreDrawing | null; ticked: boolean[];
  setTicked: (t: boolean[]) => void; choice: Choice; progress: number; openPage: (i: number) => void; onRead: () => void;
}) {
  if (stage === "studio") {
    return (
      <div className="pi-score-empty">
        <Music2 size={28} aria-hidden="true" />
        <p>Your score will appear here.</p>
      </div>
    );
  }
  if (stage === "reading") return <Reading pdfPages={data.pages.length} views={views} drawing={drawing} onDone={onRead} />;
  if (stage === "pages") return <PagePicker variant={variant} views={views} drawing={drawing} ticked={ticked} setTicked={setTicked} choice={choice} openPage={openPage} />;
  if (stage === "working") {
    const chosen = views.map((v, i) => ({ v, i })).filter(({ i }) => ticked[i]);
    return (
      <div className="pi-score-originals">
        <p className="pi-small">Your pages as first read, while the AI works. The finished score replaces them here.</p>
        {chosen.map(({ v, i }) => (
          <div key={i} className="pi-original-page">
            <ViewArt view={v} drawing={drawing} alt={`Page ${i + 1}`} />
            <div className="pi-scan" style={{ top: `${(progress * chosen.length) % 100}%` }} />
          </div>
        ))}
      </div>
    );
  }
  return <OsmdScore url={DATA_URL + "result.musicxml"} />;
}

function OsmdScore({ url }: { url: string }) {
  const host = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    let cancelled = false;
    (async () => {
      const { OpenSheetMusicDisplay } = await import("opensheetmusicdisplay");
      if (cancelled || !host.current) return;
      host.current.innerHTML = "";
      const osmd = new OpenSheetMusicDisplay(host.current, { autoResize: true, backend: "svg", drawTitle: true });
      const xml = await (await fetch(url)).text();
      await osmd.load(xml);
      if (!cancelled) osmd.render();
    })();
    return () => { cancelled = true; };
  }, [url]);
  return <div className="pi-osmd" ref={host} />;
}

// A page as the picker shows it: one of OSMD's pages of the draft, or the PDF's page where there is no music.
function ViewArt({ view, drawing, alt }: { view: View; drawing: ScoreDrawing | null; alt: string }) {
  if (view.kind === "pdf") return view.page.src ? <img src={DATA_URL + view.page.src} alt={alt} /> : null;
  const sheet = drawing?.sheets[view.sheet];
  if (!sheet) return null;
  return <div className="pi-svg" role="img" aria-label={alt} dangerouslySetInnerHTML={{ __html: sheet.svg }} />;
}

const viewMeta = (v: View) =>
  v.kind === "sheet" ? (v.bars[0] === v.bars[1] ? `Bar ${v.bars[0]}` : `Bars ${v.bars[0]}–${v.bars[1]}`) : v.page.label ?? "No music found";

function PagePicker({ variant, views, drawing, ticked, setTicked, choice, openPage }: {
  variant: Variant; views: View[]; drawing: ScoreDrawing | null; ticked: boolean[]; setTicked: (t: boolean[]) => void;
  choice: Choice; openPage: (i: number) => void;
}) {
  const toggle = (i: number) => setTicked(ticked.map((t, k) => (k === i ? !t : t)));
  return (
    <div className="pi-picker">
      <div className="pi-pages-intro">
        <p>Tick the pages you want as a score.</p>
        <div className="pi-select-links">
          <button type="button" className="pi-link" onClick={() => setTicked(views.map(() => true))}>Select all</button>
          <span aria-hidden="true">·</span>
          <button type="button" className="pi-link" onClick={() => setTicked(views.map(() => false))}>Select none</button>
        </div>
      </div>
      {choice.questions > 0 ? (
        <p className="pi-review-line">
          {variant === "b1"
            ? `${choice.circled} circled bars to check on the ticked pages · click a page to see them`
            : `${choice.questions} notes left on the pages. Open a page to see why.`}
        </p>
      ) : null}
      <div className="pi-grid">
        {views.map((v, i) => {
          const qn = v.kind === "sheet" ? v.marks.length : 0;
          return (
            <div key={i} className={clsx("pi-card", { off: !ticked[i] })}>
              <button type="button" className="pi-thumb" onClick={() => openPage(i)} aria-label={`Open page ${i + 1}`}>
                <ViewArt view={v} drawing={drawing} alt="" />
                {v.kind === "sheet" && qn > 0 ? <MarkerChip variant={variant} n={variant === "b1" ? v.circled : qn} /> : null}
              </button>
              <label className="pi-card-foot">
                <input type="checkbox" checked={ticked[i] ?? false} onChange={() => toggle(i)} />
                <span className={clsx("pi-tick", { on: ticked[i] })} aria-hidden="true">{ticked[i] ? <Check size={14} strokeWidth={3} /> : null}</span>
                <span className="pi-card-text">
                  <span className="pi-card-name">Page {i + 1}</span>
                  <span className="pi-card-meta">{viewMeta(v)}</span>
                </span>
              </label>
            </div>
          );
        })}
      </div>
    </div>
  );
}

// Skeletons, one per PDF page, until OSMD has drawn the draft; then its pages fill in, in order.
function Reading({ pdfPages, views, drawing, onDone }: { pdfPages: number; views: View[]; drawing: ScoreDrawing | null; onDone: () => void }) {
  const [tick, setTick] = useState(0);
  const ready = views.length > 0;
  useEffect(() => {
    if (!ready) return;
    const t = window.setInterval(() => setTick((n) => n + 1), 160);
    return () => window.clearInterval(t);
  }, [ready]);
  const count = ready ? views.length : pdfPages;
  const shown = ready ? Math.min(views.length, tick) : 0;
  const done = ready && shown === views.length;
  const onDoneRef = useRef(onDone);
  onDoneRef.current = onDone;
  useEffect(() => {
    if (!done) return;
    const t = window.setTimeout(() => onDoneRef.current(), 400);
    return () => window.clearTimeout(t);
  }, [done]);
  return (
    <div className="pi-picker pi-reading">
      <p>{ready ? `Drawing your score… ${shown} of ${count} pages` : "Reading your PDF…"}</p>
      <div className="pi-grid">
        {Array.from({ length: count }, (_, i) => (
          <div key={i} className="pi-card">
            <div className={clsx("pi-thumb pi-skeleton", { loaded: i < shown })}>
              {i < shown ? <ViewArt view={views[i]} drawing={drawing} alt="" /> : null}
            </div>
            <div className="pi-card-foot"><span className="pi-card-name">Page {i + 1}</span></div>
          </div>
        ))}
      </div>
    </div>
  );
}

function MarkerChip({ variant, n }: { variant: Variant; n: number }) {
  return variant === "b1" ? (
    <span className="pi-chip pi-chip-circle" title={`${n} circled bars the AI will check`}>
      <span className="pi-chip-ring" aria-hidden="true" /> {n} {n === 1 ? "bar" : "bars"} to check
    </span>
  ) : (
    <span className="pi-chip pi-chip-note" title={`${n} notes from the first reading`}>
      <StickyNote size={13} aria-hidden="true" /> {n}
    </span>
  );
}

// ------------------------------------------------------------------ one page, large, with the markers, inside the score panel
function PageViewer({ variant, views, drawing, index, ticked, choice, onFix, onToggle, onMove, onClose }: {
  variant: Variant; views: View[]; drawing: ScoreDrawing | null; index: number; ticked: boolean[];
  choice: Choice; onFix: () => void; onToggle: (i: number) => void; onMove: (d: number) => void; onClose: () => void;
}) {
  const view = views[index];
  // Each circle placed on OSMD's drawing from its bars and staves: one ellipse per system it spans (UI spec §5.4),
  // in reading order, so the notes are numbered top to bottom, left to right.
  const marks = view.kind === "sheet" ? view.marks : [];
  const [hover, setHover] = useState<number | null>(null);
  const [pinned, setPinned] = useState<number | null>(null);
  const active = pinned ?? hover;
  const activeMark = marks.find((m) => m.q.id === active) ?? null;
  useEffect(() => { setPinned(null); setHover(null); }, [index]);

  return (
    <div className="pi-viewer" role="dialog" aria-label={`Page ${index + 1}`}>
      <div className="pi-viewer-head">
        <button type="button" className="pi-icon-btn" onClick={onClose} aria-label="Back to pages"><ArrowLeft size={18} /></button>
        <div className="pi-sheet-title">
          <h2>Page {index + 1} of {views.length}</h2>
          <span className="pi-small">{viewMeta(view)}{marks.length && view.kind === "sheet" ? ` · ${variant === "b1" ? `${view.circled} circled bars` : `${marks.length} ${marks.length === 1 ? "note" : "notes"}`}` : ""}</span>
        </div>
        <label className="pi-include">
          <input type="checkbox" checked={ticked[index] ?? false} onChange={() => onToggle(index)} />
          <span className={clsx("pi-tick", { on: ticked[index] })} aria-hidden="true">{ticked[index] ? <Check size={14} strokeWidth={3} /> : null}</span>
          <span>Use this page</span>
        </label>
      </div>
      <div className="pi-viewer-body">
        <button type="button" className="pi-nav prev" onClick={() => onMove(-1)} disabled={index === 0} aria-label="Previous page"><ChevronLeft size={22} /></button>
        <div className="pi-viewer-scroll" onClick={() => setPinned(null)}>
          <div className={clsx("pi-page", { "pi-page-drawn": view.kind === "sheet" })}>
            <ViewArt view={view} drawing={drawing} alt={`Page ${index + 1}`} />
            {marks.map(({ q, rects }, n) => {
              const on = active === q.id;
              const handlers = {
                onMouseEnter: () => { if (!isTouch()) setHover(q.id); },
                onMouseLeave: () => { if (!isTouch()) setHover(null); },
                onClick: (e: React.MouseEvent) => { e.stopPropagation(); setPinned(pinned === q.id ? null : q.id); },
              };
              return variant === "b1" ? (
                rects.map((r, k) => (
                  <button
                    type="button"
                    key={`${q.id}-${k}`}
                    className={clsx("pi-circle", { on })}
                    style={{ left: `${r.x}%`, top: `${r.y}%`, width: `${r.w}%`, height: `${r.h}%`, transform: `rotate(${(n + k) % 2 ? 0.6 : -0.6}deg)` }}
                    aria-label={q.title}
                    {...handlers}
                  />
                ))
              ) : (
                <div key={q.id}>
                  {rects.map((r, k) => (
                    <div key={k} className={clsx("pi-note-area", { on })} style={{ left: `${r.x}%`, top: `${r.y}%`, width: `${r.w}%`, height: `${r.h}%` }} />
                  ))}
                  <button
                    type="button"
                    className={clsx("pi-sticky", { on })}
                    style={{ left: `calc(${Math.min(rects[0].x + rects[0].w, 97)}% - 12px)`, top: `calc(${rects[0].y}% - 14px)` }}
                    aria-label={q.title}
                    {...handlers}
                  >
                    <StickyNote size={14} aria-hidden="true" />
                    <span>{n + 1}</span>
                  </button>
                </div>
              );
            })}
            {activeMark ? <Explain q={activeMark.q} box={activeMark.rects[0]} variant={variant} floating={!isTouch()} onClose={() => { setPinned(null); setHover(null); }} /> : null}
          </div>
        </div>
        <button type="button" className="pi-nav next" onClick={() => onMove(1)} disabled={index === views.length - 1} aria-label="Next page"><ChevronRight size={22} /></button>
      </div>
      {activeMark && isTouch() ? <Explain q={activeMark.q} box={activeMark.rects[0]} variant={variant} floating={false} onClose={() => setPinned(null)} /> : null}
      <div className="pi-viewer-bar">
        <span className="pi-small pi-viewer-hint">
          {marks.length === 0
            ? view.kind === "sheet" ? "Nothing on this page looked doubtful. The AI still checks every bar." : "I found no music on this page, so it's left out unless you tick it."
            : `${isTouch() ? "Tap" : "Point at"} a ${variant === "b1" ? "circle" : "note"} to see what I'll check. You don't need to fix anything: the AI does.`}
        </span>
        {/* The chat's card has Fix It beside the panel; on a stacked (phone or tablet) layout the chat is out of view, so repeat it here. */}
        <span className="pi-viewer-fix"><FixButton choice={choice} onFix={onFix} /></span>
      </div>
    </div>
  );
}

function Explain({ q, box, variant, floating, onClose }: {
  q: Question; box: SheetRect; variant: Variant; floating: boolean; onClose: () => void;
}) {
  const { x, y, h } = box;
  const below = y + h < 70;
  const style = floating
    ? { left: `${Math.min(Math.max(x, 2), 52)}%`, top: below ? `calc(${y + h}% + 10px)` : undefined, bottom: below ? undefined : `calc(${100 - y}% + 10px)` }
    : undefined;
  return (
    <div
      className={clsx("pi-explain", floating ? "floating" : "drawer", variant === "b2" && "paper")}
      style={style}
      role="note"
      onClick={(e) => e.stopPropagation()}
    >
      <div className="pi-explain-head">
        <strong>{q.title}</strong>
        <button type="button" className="pi-icon-btn small" onClick={onClose} aria-label="Close"><X size={14} /></button>
      </div>
      <p>{q.text}</p>
      <p className="pi-explain-foot">The AI will sort this out. Nothing for you to do.</p>
    </div>
  );
}
