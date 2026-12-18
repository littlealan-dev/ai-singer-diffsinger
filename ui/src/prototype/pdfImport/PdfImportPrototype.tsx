// SIG-246 option B prototype: upload a PDF → choose pages → check and quote → start.
// Fake data and fake timing only. B.1 marks Fermata's questions with red circles, B.2 with sticky notes.
import { useEffect, useMemo, useRef, useState } from "react";
import clsx from "clsx";
import {
  ArrowLeft, Check, ChevronLeft, ChevronRight, FilePlus, Flame, Music2, PanelLeftClose, Plus, Send,
  Square, StickyNote, Upload, X,
} from "lucide-react";

const DATA_URL = "/prototype-data/pdf-import/";

type Page = { src: string; music: boolean; bars?: [number, number]; parts?: string; label?: string };
type Question = { id: number; page: number; box: [number, number, number, number]; title: string; text: string; kind: string };
type Data = { file: string; title: string; composer: string; parts: string[]; pages: Page[]; questions: Question[] };
type Variant = "b1" | "b2";
type Stage = "studio" | "reading" | "pages" | "check" | "working" | "done";

const CREDITS = 120;
const priceOf = (pages: Page[], ticked: boolean[], questions: Question[]) => {
  // Fake pricing, shaped like the benchmark's fit: a base, a cost per page, and a cost per doubtful spot.
  let cr = 0;
  let any = false;
  pages.forEach((p, i) => {
    if (!ticked[i]) return;
    any = true;
    cr += p.music ? 5 : 2;
    cr += questions.filter((q) => q.page === i).length * 0.5;
  });
  return any ? Math.round(6 + cr) : 0;
};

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
  const fileInput = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    fetch(DATA_URL + "data.json").then((r) => r.json()).then((d: Data) => {
      setData(d);
      setTicked(d.pages.map((p) => p.music));
      setTitle(d.title);
    });
  }, []);

  const startImport = (name?: string) => {
    if (!data) return;
    setMenuOpen(false);
    setFileName(name || data.file);
    setTicked(data.pages.map((p) => p.music));
    setStage("reading");
  };

  useEffect(() => {
    if (stage !== "reading") return;
    const t = window.setTimeout(() => setStage("pages"), 1800);
    return () => window.clearTimeout(t);
  }, [stage]);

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

  const restart = () => {
    setStage("studio");
    setProgress(0);
    if (data) setTicked(data.pages.map((p) => p.music));
  };

  const songOpen = stage === "working" || stage === "done";
  const selectedPages = data ? data.pages.map((p, i) => ({ p, i })).filter(({ i }) => ticked[i]) : [];
  const bars = selectedPages.reduce((n, { p }) => n + (p.bars ? p.bars[1] - p.bars[0] + 1 : 0), 0);
  const totalBars = data ? data.pages.reduce((n, p) => n + (p.bars ? p.bars[1] - p.bars[0] + 1 : 0), 0) : 0;

  return (
    <div className="app-shell pi-shell">
      <PrototypeBar variant={variant} setVariant={setVariant} onRestart={restart} />
      <header className="app-header">
        <div className="brand">
          <span className="brand-banner-crop" aria-label="SightSinger">
            <img className="brand-banner" src="/content/images/logo-hackaton-white.png" alt="" />
          </span>
        </div>
        {songOpen ? <div className="pi-song-title">{title}</div> : null}
        <div className="pi-header-right">
          <div className="credits-pill" title="Fake balance">
            <Flame size={14} className="icon" />
            <span className="pi-credits">{stage === "working" || stage === "done" ? CREDITS - priceOf(data!.pages, ticked, data!.questions) : CREDITS} cr</span>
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
          <div className="chat-stream">
            {!songOpen ? (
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
              <ChatAfterStart stage={stage} progress={progress} fileName={fileName} pages={selectedPages.map(({ i }) => i + 1)} bars={bars} questions={data?.questions.filter((q) => ticked[q.page]).length ?? 0} />
            )}
            {dragging ? <div className="drop-overlay">Drop your PDF or MusicXML</div> : null}
          </div>
          <div className="composer">
            <div className="input-row composer-row">
              <textarea placeholder={songOpen ? "Ask me to sing a specific part or verse..." : "Add a score first, then ask me to sing it"} rows={2} disabled={!songOpen} />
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
                  <span className="chat-subtitle">{stage === "done" ? "Converted from PDF" : songOpen ? "Converting your PDF…" : "No score yet"}</span>
                </div>
              </div>
            </div>
            <ScoreArea stage={stage} data={data} ticked={ticked} progress={progress} />
          </section>
        </div>
      </main>

      {data && (stage === "reading" || stage === "pages" || stage === "check") ? (
        <ImportSheet
          variant={variant}
          data={data}
          stage={stage}
          fileName={fileName}
          ticked={ticked}
          setTicked={setTicked}
          title={title}
          setTitle={setTitle}
          bars={bars}
          totalBars={totalBars}
          onClose={restart}
          onNext={() => setStage("check")}
          onBack={() => setStage("pages")}
          onStart={() => setStage("working")}
        />
      ) : null}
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

function ChatAfterStart({ stage, progress, fileName, pages, bars, questions }: { stage: Stage; progress: number; fileName: string; pages: number[]; bars: number; questions: number }) {
  const range = pages.length ? `${pages.length === 1 ? "page" : "pages"} ${pageRanges(pages)}` : "";
  return (
    <>
      <div className="chat-message-group">
        <div className="chat-bubble user reveal">
          <p>Added <strong>{fileName}</strong> ({range}).</p>
        </div>
      </div>
      <div className="chat-message-group">
        <div className={clsx("chat-bubble assistant reveal", stage === "working" && "progress-bubble")}>
          {stage === "working" ? (
            <>
              <p>I'm turning your PDF into a score. I'm checking all {bars} bars, starting with the {questions} spots the first reading wasn't sure about.</p>
              <div className="pi-progress"><div style={{ width: `${progress}%` }} /></div>
              <p className="pi-small">About {Math.max(1, Math.round((100 - progress) / 10))} min left. You can close SightSinger; I'll email you when it's ready.</p>
            </>
          ) : (
            <>
              <p>Your score is ready: <strong>{bars} bars</strong>, voice and piano. I checked every bar against your PDF.</p>
              <p>Which part would you like me to sing first?</p>
            </>
          )}
        </div>
      </div>
    </>
  );
}

function ScoreArea({ stage, data, ticked, progress }: { stage: Stage; data: Data | null; ticked: boolean[]; progress: number }) {
  const [view, setView] = useState<"score" | "original">("score");
  if (!data || stage === "studio" || stage === "reading" || stage === "pages" || stage === "check") {
    return (
      <div className="pi-score-empty">
        <Music2 size={28} aria-hidden="true" />
        <p>Your score will appear here.</p>
      </div>
    );
  }
  const originals = data.pages.map((p, i) => ({ p, i })).filter(({ i }) => ticked[i]);
  if (stage === "working") {
    return (
      <div className="pi-score-originals">
        <p className="pi-small">Your PDF, while the AI works. The finished score replaces it here.</p>
        {originals.map(({ p, i }) => (
          <div key={i} className="pi-original-page">
            <img src={DATA_URL + p.src} alt={`Page ${i + 1}`} />
            <div className="pi-scan" style={{ top: `${(progress * originals.length) % 100}%` }} />
          </div>
        ))}
      </div>
    );
  }
  return (
    <div className="pi-score-done">
      <div className="pi-seg pi-view-toggle">
        <button type="button" className={clsx({ on: view === "score" })} onClick={() => setView("score")}>Score</button>
        <button type="button" className={clsx({ on: view === "original" })} onClick={() => setView("original")}>Original PDF</button>
      </div>
      {view === "score" ? <OsmdScore url={DATA_URL + "result.musicxml"} /> : (
        <div className="pi-score-originals">
          {originals.map(({ p, i }) => (
            <div key={i} className="pi-original-page"><img src={DATA_URL + p.src} alt={`Page ${i + 1}`} /></div>
          ))}
        </div>
      )}
    </div>
  );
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

// ------------------------------------------------------------------ the import sheet
type SheetProps = {
  variant: Variant; data: Data; stage: Stage; fileName: string; ticked: boolean[]; setTicked: (t: boolean[]) => void;
  title: string; setTitle: (t: string) => void; bars: number; totalBars: number;
  onClose: () => void; onNext: () => void; onBack: () => void; onStart: () => void;
};

function ImportSheet(props: SheetProps) {
  const { variant, data, stage, fileName, ticked, setTicked, onClose } = props;
  const [viewer, setViewer] = useState<number | null>(null);
  const price = priceOf(data.pages, ticked, data.questions);
  const nTicked = ticked.filter(Boolean).length;
  const nQuestions = data.questions.filter((q) => ticked[q.page]).length;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (viewer !== null) setViewer(null);
      else onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [viewer, onClose]);

  const toggle = (i: number) => setTicked(ticked.map((t, k) => (k === i ? !t : t)));

  return (
    <>
    <div className="pi-overlay" role="dialog" aria-modal="true" aria-label="Add a score">
      <div className="pi-sheet">
        <div className="pi-sheet-head">
          {stage === "check" ? (
            <button type="button" className="pi-icon-btn" onClick={props.onBack} aria-label="Back"><ArrowLeft size={18} /></button>
          ) : <span className="pi-icon-spacer" />}
          <div className="pi-sheet-title">
            <h2>{stage === "check" ? "Check and start" : "Choose the pages"}</h2>
            <span className="pi-small">{fileName}{stage !== "reading" ? ` · step ${stage === "check" ? 2 : 1} of 2` : ""}</span>
          </div>
          <button type="button" className="pi-icon-btn" onClick={onClose} aria-label="Close"><X size={18} /></button>
        </div>

        <div className="pi-sheet-body">
          {stage === "reading" ? <Reading pages={data.pages} /> : null}
          {stage === "pages" ? (
            <>
              <div className="pi-pages-intro">
                <p>Tick the pages you want as a score. I've already ticked the pages with music.</p>
                <div className="pi-select-links">
                  <button type="button" className="pi-link" onClick={() => setTicked(data.pages.map(() => true))}>Select all</button>
                  <span aria-hidden="true">·</span>
                  <button type="button" className="pi-link" onClick={() => setTicked(data.pages.map(() => false))}>Select none</button>
                </div>
              </div>
              <div className="pi-grid">
                {data.pages.map((p, i) => {
                  const qn = data.questions.filter((q) => q.page === i).length;
                  return (
                    <div key={i} className={clsx("pi-card", { off: !ticked[i] })}>
                      <button type="button" className="pi-thumb" onClick={() => setViewer(i)} aria-label={`Open page ${i + 1}`}>
                        <img src={DATA_URL + p.src} alt="" />
                        {qn > 0 ? <MarkerChip variant={variant} n={qn} /> : null}
                      </button>
                      <label className="pi-card-foot">
                        <input type="checkbox" checked={ticked[i]} onChange={() => toggle(i)} />
                        <span className={clsx("pi-tick", { on: ticked[i] })} aria-hidden="true">{ticked[i] ? <Check size={14} strokeWidth={3} /> : null}</span>
                        <span className="pi-card-text">
                          <span className="pi-card-name">Page {i + 1}</span>
                          <span className="pi-card-meta">{p.music && p.bars ? `Bars ${p.bars[0]}–${p.bars[1]}` : p.label}</span>
                        </span>
                      </label>
                    </div>
                  );
                })}
              </div>
            </>
          ) : null}
          {stage === "check" ? <CheckStep {...props} price={price} nQuestions={nQuestions} openPage={(i) => setViewer(i)} /> : null}
        </div>

        {stage !== "reading" ? (
          <div className="pi-bottom-bar">
            <div className="pi-bottom-info">
              <strong>{nTicked} {nTicked === 1 ? "page" : "pages"} · {props.bars} bars</strong>
              <span className="pi-small">AI fix · {price} cr · about 10 min</span>
            </div>
            {stage === "pages" ? (
              <button type="button" className="pi-primary" disabled={nTicked === 0} onClick={props.onNext}>Continue</button>
            ) : (
              <button type="button" className="pi-primary" disabled={nTicked === 0 || price > CREDITS} onClick={props.onStart}>Start · {price} cr</button>
            )}
          </div>
        ) : null}
      </div>
    </div>

      {/* outside the overlay: its backdrop-filter would make it the viewer's containing block */}
      {viewer !== null ? (
        <PageViewer
          variant={variant}
          data={data}
          index={viewer}
          ticked={ticked}
          onToggle={toggle}
          onMove={(d) => setViewer((v) => (v === null ? v : Math.min(data.pages.length - 1, Math.max(0, v + d))))}
          onClose={() => setViewer(null)}
        />
      ) : null}
    </>
  );
}

function Reading({ pages }: { pages: Page[] }) {
  const [shown, setShown] = useState(0);
  useEffect(() => {
    const t = window.setInterval(() => setShown((n) => Math.min(pages.length, n + 1)), 230);
    return () => window.clearInterval(t);
  }, [pages.length]);
  return (
    <div className="pi-reading">
      <p>Reading your PDF… {shown} of {pages.length} pages</p>
      <div className="pi-grid">
        {pages.map((p, i) => (
          <div key={i} className="pi-card">
            <div className={clsx("pi-thumb pi-skeleton", { loaded: i < shown })}>
              {i < shown ? <img src={DATA_URL + p.src} alt="" /> : null}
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
    <span className="pi-chip pi-chip-circle" title={`${n} spots the AI will check`}>
      <span className="pi-chip-ring" aria-hidden="true" /> {n} to check
    </span>
  ) : (
    <span className="pi-chip pi-chip-note" title={`${n} notes from the first reading`}>
      <StickyNote size={13} aria-hidden="true" /> {n}
    </span>
  );
}

function CheckStep(props: SheetProps & { price: number; nQuestions: number; openPage: (i: number) => void }) {
  const { data, ticked, title, setTitle, price, nQuestions, variant } = props;
  const [listOpen, setListOpen] = useState(false);
  const chosen = data.pages.map((p, i) => ({ p, i })).filter(({ i }) => ticked[i]);
  const noMusicChosen = chosen.filter(({ p }) => !p.music).length;
  return (
    <div className="pi-check">
      <label className="pi-field">
        <span className="pi-field-label">Song title</span>
        <input value={title} onChange={(e) => setTitle(e.target.value)} />
      </label>
      <div className="pi-facts">
        <div><span className="pi-field-label">By</span><span>{data.composer}</span></div>
        <div><span className="pi-field-label">Parts found</span><span className="pi-parts">{data.parts.map((p) => <span key={p} className="pi-part">{p}</span>)}</span></div>
        <div><span className="pi-field-label">Pages</span><span>{pageRanges(chosen.map(({ i }) => i + 1))} · {props.bars} bars</span></div>
      </div>
      {noMusicChosen ? <p className="pi-note">You ticked {noMusicChosen === 1 ? "a page" : "pages"} where I found no music. The AI will look again, for a little extra.</p> : null}
      <div className="pi-doubts">
        <button type="button" className="pi-doubts-head" onClick={() => setListOpen((o) => !o)} aria-expanded={listOpen}>
          {variant === "b1" ? <span className="pi-chip-ring" aria-hidden="true" /> : <StickyNote size={15} aria-hidden="true" />}
          <span>The first reading wasn't sure about <strong>{nQuestions} spots</strong>. The AI checks these, and every other bar too.</span>
          <ChevronRight size={16} className={clsx("pi-caret", { open: listOpen })} aria-hidden="true" />
        </button>
        {listOpen ? (
          <ul className="pi-doubt-list">
            {data.questions.filter((q) => ticked[q.page]).map((q) => (
              <li key={q.id}><button type="button" className="pi-link" onClick={() => props.openPage(q.page)}>Page {q.page + 1}</button> {q.title}</li>
            ))}
          </ul>
        ) : null}
      </div>
      <div className="pi-price">
        <div className="pi-price-row"><span>AI fix</span><strong>{price} cr</strong></div>
        <div className="pi-price-row pi-small"><span>Takes about 10 minutes</span><span>You have {CREDITS} cr · {CREDITS - price} left after</span></div>
        <p className="pi-small">You can close SightSinger while it works. I'll email you when your score is ready. If you stop it, unused credits come back.</p>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ one page, large, with the markers
function PageViewer({ variant, data, index, ticked, onToggle, onMove, onClose }: {
  variant: Variant; data: Data; index: number; ticked: boolean[]; onToggle: (i: number) => void; onMove: (d: number) => void; onClose: () => void;
}) {
  const page = data.pages[index];
  // in reading order, so the notes are numbered top to bottom, left to right
  const qs = useMemo(
    () => data.questions.filter((q) => q.page === index).sort((a, b) => a.box[1] - b.box[1] || a.box[0] - b.box[0]),
    [data, index]
  );
  const [hover, setHover] = useState<number | null>(null);
  const [pinned, setPinned] = useState<number | null>(null);
  const active = pinned ?? hover;
  const activeQ = qs.find((q) => q.id === active) ?? null;
  useEffect(() => { setPinned(null); setHover(null); }, [index]);

  return (
    <div className="pi-viewer" role="dialog" aria-label={`Page ${index + 1}`}>
      <div className="pi-viewer-head">
        <button type="button" className="pi-icon-btn" onClick={onClose} aria-label="Back to pages"><ArrowLeft size={18} /></button>
        <div className="pi-sheet-title">
          <h2>Page {index + 1} of {data.pages.length}</h2>
          <span className="pi-small">{page.music && page.bars ? `Bars ${page.bars[0]}–${page.bars[1]}` : page.label}{qs.length ? ` · ${qs.length} ${variant === "b1" ? "circled" : (qs.length === 1 ? "note" : "notes")}` : ""}</span>
        </div>
        <label className="pi-include">
          <input type="checkbox" checked={ticked[index]} onChange={() => onToggle(index)} />
          <span className={clsx("pi-tick", { on: ticked[index] })} aria-hidden="true">{ticked[index] ? <Check size={14} strokeWidth={3} /> : null}</span>
          <span>Use this page</span>
        </label>
      </div>
      <div className="pi-viewer-body">
        <button type="button" className="pi-nav prev" onClick={() => onMove(-1)} disabled={index === 0} aria-label="Previous page"><ChevronLeft size={22} /></button>
        <div className="pi-viewer-scroll" onClick={() => setPinned(null)}>
          <div className="pi-page">
            <img src={DATA_URL + page.src} alt={`Page ${index + 1}`} />
            {qs.map((q, n) => {
              const [x, y, w, h] = q.box;
              const on = active === q.id;
              const handlers = {
                onMouseEnter: () => { if (!isTouch()) setHover(q.id); },
                onMouseLeave: () => { if (!isTouch()) setHover(null); },
                onClick: (e: React.MouseEvent) => { e.stopPropagation(); setPinned(pinned === q.id ? null : q.id); },
              };
              return variant === "b1" ? (
                <button
                  type="button"
                  key={q.id}
                  className={clsx("pi-circle", { on })}
                  style={{ left: `${x - 1.2}%`, top: `${y - 0.9}%`, width: `${w + 2.4}%`, height: `${h + 1.8}%`, transform: `rotate(${n % 2 ? 0.7 : -0.6}deg)` }}
                  aria-label={q.title}
                  {...handlers}
                />
              ) : (
                <div key={q.id}>
                  <div className={clsx("pi-note-area", { on })} style={{ left: `${x}%`, top: `${y}%`, width: `${w}%`, height: `${h}%` }} />
                  <button
                    type="button"
                    className={clsx("pi-sticky", { on })}
                    style={{ left: `calc(${Math.min(x + w, 97)}% - 12px)`, top: `calc(${y}% - 14px)` }}
                    aria-label={q.title}
                    {...handlers}
                  >
                    <StickyNote size={14} aria-hidden="true" />
                    <span>{n + 1}</span>
                  </button>
                </div>
              );
            })}
            {activeQ ? <Explain q={activeQ} variant={variant} floating={!isTouch()} onClose={() => { setPinned(null); setHover(null); }} /> : null}
          </div>
        </div>
        <button type="button" className="pi-nav next" onClick={() => onMove(1)} disabled={index === data.pages.length - 1} aria-label="Next page"><ChevronRight size={22} /></button>
      </div>
      {activeQ && isTouch() ? <Explain q={activeQ} variant={variant} floating={false} onClose={() => setPinned(null)} /> : null}
      {qs.length === 0 ? (
        <div className="pi-viewer-foot pi-small">{page.music ? "Nothing on this page looked doubtful. The AI still checks every bar." : "I found no music on this page, so it's left out unless you tick it."}</div>
      ) : (
        <div className="pi-viewer-foot pi-small">{isTouch() ? "Tap" : "Point at"} a {variant === "b1" ? "circle" : "note"} to see what the first reading wasn't sure about. You don't need to fix anything: the AI does.</div>
      )}
    </div>
  );
}

function Explain({ q, variant, floating, onClose }: { q: Question; variant: Variant; floating: boolean; onClose: () => void }) {
  const [x, y, , h] = q.box;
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
