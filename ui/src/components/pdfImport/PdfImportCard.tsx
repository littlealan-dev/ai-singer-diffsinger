import { useLayoutEffect, useRef, useState } from "react";
import { Check, ChevronDown } from "lucide-react";
import type { PdfImport } from "../../api";
import { pdfImportTopupOpened, pdfImportUpgradeOpened } from "../../analytics";
import { endLine } from "./copy";
import { barsIn, circledIn, circlesWithoutBar, pageRanges } from "./pages";
import type { PdfImportControls } from "./usePdfImport";
import "../SingAllCard.css";
import "./pdfImport.css";

// The chat's card for one round of a PDF import (UI spec §5.2), in the Sing All card's look.

const minutes = (seconds: number) => Math.max(1, Math.ceil(seconds / 60));
const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export type PaywallActions = { onTopUp: () => void; onUpgrade: () => void };

export function FixButton({ controls, onTopUp, onUpgrade }: { controls: PdfImportControls } & PaywallActions) {
  const { quote, busy, locked, ticked, fix } = controls;
  if (quote?.blocked === "free_plan") {
    return (
      <button
        type="button"
        className="selection-send pdf-fix-button"
        onClick={() => {
          pdfImportUpgradeOpened(quote.credits - quote.balance);
          onUpgrade();
        }}
      >
        Upgrade to convert
      </button>
    );
  }
  if (quote?.blocked === "not_enough_credits") {
    return (
      <button
        type="button"
        className="selection-send pdf-fix-button"
        onClick={() => {
          pdfImportTopupOpened(quote.credits - quote.balance);
          onTopUp();
        }}
      >
        Top up
      </button>
    );
  }
  const nothingTicked = !locked && !ticked.some(Boolean);
  return (
    <button type="button" className="selection-send pdf-fix-button" disabled={!quote || busy} onClick={() => void fix()}>
      {quote ? `Convert · ${quote.credits} cr` : nothingTicked ? "Convert" : "Convert · …"}
    </button>
  );
}

type CardProps = {
  record: PdfImport | undefined;
  round: number; // the round this card stands for
  controls: PdfImportControls;
  onAddScore: () => void;
};

export default function PdfImportCard({ record, round, controls, onTopUp, onUpgrade, onAddScore }: CardProps & PaywallActions) {
  if (!record) return null;
  if (round < record.round) {
    const summary = record.lastRound?.round === round ? record.lastRound : null;
    return (
      <p className="pdf-round-line">
        Round {round}
        {summary ? (summary.fixed ? ` · partly converted · ${summary.charged} cr` : " · no progress · not charged") : ""}
      </p>
    );
  }
  if (record.status === "refused") {
    return (
      <>
        <p>{endLine(record, controls.limits)}</p>
        <button type="button" className="sing-all-link" onClick={onAddScore}>Upload a MusicXML file instead</button>
      </>
    );
  }
  if (record.status === "done" && record.result) {
    const { charged, rounds } = record.result;
    return (
      <p className="pdf-done-line">
        <Check size={15} aria-hidden="true" /> {rounds > 1 ? `Converted in ${rounds} rounds` : "Converted"} · {charged} cr
      </p>
    );
  }
  if (record.status === "repairing") return <Working record={record} controls={controls} />;
  if (record.status === "choosing") return <Choosing record={record} controls={controls} onTopUp={onTopUp} onUpgrade={onUpgrade} />;
  return <p>{endLine(record, controls.limits)}</p>;
}

function Choosing({ record, controls, onTopUp, onUpgrade }: {
  record: PdfImport; controls: PdfImportControls;
} & PaywallActions) {
  const { quote, ticked, views, locked, title, setTitle, problem, busy, cancel, download } = controls;
  const [confirming, setConfirming] = useState(false);
  const pages = views.map((_, i) => i + 1).filter((n) => ticked[n - 1]);
  const rule = quote?.rule;
  const canContinue = record.canContinue !== false;
  return (
    <>
      {!locked && !record.error ? (
        <p>I've opened your PDF in the score panel. Tick the pages you want as a score; they're all ticked to start.</p>
      ) : null}
      <div className="sing-all-card sing-all-inline pdf-import-card" data-testid="pdf-import-card">
        <Reason record={record} onDownload={() => void download()} />
        <div className="sing-all-title"><span className="sing-all-step">PDF to score</span></div>
        {canContinue ? (
          <>
            <label className="pdf-field">
              <span className="pdf-field-label">Song title</span>
              <input value={title} maxLength={120} required onChange={(event) => setTitle(event.target.value)} />
            </label>
            {record.draft?.composer ? <span className="sing-all-muted">by {record.draft.composer}</span> : null}
            <table className="sing-all-table pdf-fix-table">
              <tbody>
                <Row name="Pages" value={pages.length ? pageRanges(pages) : views.length ? "none" : "…"} />
                <Row name="Bars on all staves" value={quote?.bars ?? "…"} />
                {locked ? (
                  <>
                    <Row name="Bars to fix" value={quote?.fixBars ?? "…"} />
                    <Row name="Spots to check" value={quote?.checkSpots ?? "…"} />
                  </>
                ) : (
                  <Row name="Bars in doubt" value={quote?.circledBars ?? "…"} />
                )}
                <Row name="Time" value={quote ? `~${minutes(quote.etaSeconds)} min` : "…"} />
                <tr className="sing-all-total"><td>Total</td><td className="sing-all-num">{quote ? `${quote.credits} cr` : "…"}</td></tr>
              </tbody>
            </table>
            {rule ? (
              <span className="sing-all-muted pdf-small">
                {rule.baseCredits} credits, plus{" "}
                {rule.barsPerCredit ? `1 for every ${rule.barsPerCredit} bars and ` : null}
                {locked
                  ? `1 for every ${rule.circledBarsPerCredit} bars to fix or spots to check.`
                  : `1 for ${rule.circledBarsPerCredit === 1 ? "each bar in doubt" : `every ${rule.circledBarsPerCredit} bars in doubt`}. A bar counts once on each staff.`}
              </span>
            ) : null}
            {problem ? <p className="pdf-problem" role="alert">{problem}</p> : null}
            <div className="sing-all-total-line">
              <span className="sing-all-muted">
                {!quote
                  ? null
                  : quote.credits > quote.balance
                    ? `You have ${quote.balance} cr · ${quote.credits} needed`
                    : `You have ${quote.balance} cr · ${quote.balance - quote.credits} left after`}
              </span>
              <FixButton controls={controls} onTopUp={onTopUp} onUpgrade={onUpgrade} />
            </div>
          </>
        ) : null}
        <div className="pdf-card-actions">
          <span className="sing-all-muted pdf-small">
            {canContinue ? "If you stop it, unused credits come back." : null}
          </span>
          <button
            type="button"
            className="sing-all-link"
            disabled={busy}
            onClick={() => (locked ? setConfirming(true) : void cancel())}
          >
            Cancel
          </button>
        </div>
        {confirming ? (
          <div className="sing-all-confirm" role="alertdialog" aria-label="Cancel this PDF import?">
            <p>
              Cancel this PDF import?
              {record.scoreSoFar ? " The score so far isn't in your Song. Download it first if you want to keep it." : ""}
            </p>
            <div className="sing-all-actions">
              {record.scoreSoFar ? (
                <button type="button" className="sing-all-link" onClick={() => void download()}>Download</button>
              ) : null}
              <button type="button" className="sing-all-link" disabled={busy} onClick={() => void cancel()}>Cancel import</button>
              <button type="button" className="selection-send" autoFocus onClick={() => setConfirming(false)}>Keep it</button>
            </div>
          </div>
        ) : null}
      </div>
    </>
  );
}

const Row = ({ name, value }: { name: string; value: string | number }) => (
  <tr><td>{name}</td><td className="sing-all-num">{value}</td></tr>
);

const ranOut = (reason: string | undefined) =>
  reason === "time" ? "I ran out of time before I finished."
    : reason === "gave_up" ? "I stopped before the score was finished."
      : "I ran out of budget before I finished.";

/** Why the card is back: a round ran out of budget, or crashed. */
function Reason({ record, onDownload }: { record: PdfImport; onDownload: () => void }) {
  const last = record.lastRound;
  if (!record.error && !last) return null;
  const left = record.questions.length;
  return (
    <div className="pdf-reason">
      <strong>Not finished yet</strong>
      {record.error ? (
        <p>Something went wrong while converting your PDF. Nothing was charged for this round.</p>
      ) : last ? (
        <>
          <p>{ranOut(last.reason)}</p>
          <p>
            {last.fixed
              ? `Round ${last.round} converted part of the score · ${last.charged} cr charged`
              : `Round ${last.round} made no progress, so nothing was charged.`}
          </p>
          {left ? (
            <p>{plural(left, "spot is", "spots are")} left. I've circled {left === 1 ? "it" : "them"} on the pages.</p>
          ) : null}
        </>
      ) : null}
      {record.scoreSoFar ? (
        <button type="button" className="sing-all-link" onClick={onDownload}>Download the score so far</button>
      ) : null}
    </div>
  );
}

/** Time into the repair, as m:ss. */
function into(startedAt: string, at: string) {
  const seconds = Math.max(0, Math.floor((Date.parse(at) - Date.parse(startedAt)) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

/** What the agent is doing, in its own words: the latest note, and the earlier ones in order when it is opened. */
function Notes({ notes, startedAt }: { notes: { at: string; text: string }[]; startedAt: string }) {
  const [open, setOpen] = useState(false);
  const log = useRef<HTMLOListElement>(null);
  const atEnd = useRef(true);
  const earlier = notes.slice(0, -1);
  // Follow the newest note, unless the user has scrolled up to read an earlier one.
  useLayoutEffect(() => {
    if (log.current && atEnd.current) log.current.scrollTop = log.current.scrollHeight;
  }, [open, notes.length]);
  useLayoutEffect(() => {
    if (open) log.current?.scrollIntoView({ block: "nearest" });
  }, [open]);
  if (!notes.length) return null;
  return (
    <div className="pdf-notes" data-testid="pdf-notes">
      <div className="pdf-now">
        <p aria-live="polite">{notes[notes.length - 1].text}</p>
        {earlier.length ? (
          <button
            type="button"
            aria-expanded={open}
            aria-label="Earlier progress notes"
            onClick={() => {
              atEnd.current = true;
              setOpen(!open);
            }}
          >
            <ChevronDown size={18} aria-hidden="true" />
          </button>
        ) : null}
      </div>
      {open ? (
        <ol
          ref={log}
          className="pdf-log"
          aria-label="Earlier notes"
          tabIndex={0}
          onScroll={({ currentTarget: box }) => {
            atEnd.current = box.scrollHeight - box.scrollTop - box.clientHeight < 8;
          }}
        >
          {earlier.map((note, i) => (
            <li key={i}><time dateTime={note.at}>{into(startedAt, note.at)}</time><span>{note.text}</span></li>
          ))}
        </ol>
      ) : null}
    </div>
  );
}

function Working({ record, controls }: { record: PdfImport; controls: PdfImportControls }) {
  const [confirming, setConfirming] = useState(false);
  const repair = record.repair;
  if (!repair) return null;
  const circled =
    circledIn(record.questions, record.scoreSoFar ? [[1, Infinity]] : repair.barRanges) + circlesWithoutBar(record.questions);
  const eta = repair.etaSeconds === null ? "" : ` About ${minutes(repair.etaSeconds)} min left.`;
  const stopping = repair.stopRequested || controls.busy;
  return (
    <div className="sing-all-card sing-all-inline pdf-import-card" data-testid="pdf-import-card">
      <div className="sing-all-title"><span className="sing-all-step">PDF to score</span></div>
      <h3 className="sing-all-step-title">{repair.title}</h3>
      <div
        className="pdf-progress"
        role="progressbar"
        aria-label="Converting your PDF"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(repair.fraction * 100)}
      >
        <div style={{ width: `${repair.fraction * 100}%` }} />
      </div>
      <p className="sing-all-muted pdf-small" aria-live="polite">
        Converting your PDF: checking all {barsIn(repair.barRanges)} bars
        {circled ? `, starting with the ${record.round > 1 ? plural(circled, "spot left", "spots left") : plural(circled, "bar in doubt", "bars in doubt")}` : ""}.{eta} You can
        close this page. Your score will be here when you come back.
      </p>
      <Notes notes={repair.notes ?? []} startedAt={repair.startedAt} />
      {controls.problem ? <p className="pdf-problem" role="alert">{controls.problem}</p> : null}
      {confirming && !stopping ? (
        <div className="sing-all-confirm" role="alertdialog" aria-label="Stop converting?">
          <p>
            {record.round > 1
              ? "Stop this round? Nothing will be charged for it, and you'll be back where it started."
              : "Stop converting? Nothing will be charged."}
          </p>
          <div className="sing-all-actions">
            <button type="button" className="sing-all-link" onClick={() => setConfirming(false)}>Keep going</button>
            <button type="button" className="selection-send" onClick={() => void controls.stop()}>Stop</button>
          </div>
        </div>
      ) : (
        <button type="button" className="sing-all-link" disabled={stopping} onClick={() => setConfirming(true)}>
          {stopping ? "Stopping…" : "Stop"}
        </button>
      )}
    </div>
  );
}
