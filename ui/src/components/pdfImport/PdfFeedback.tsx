import { useEffect, useId, useState, type CSSProperties } from "react";
import { Check, X } from "lucide-react";
import type { PdfImport } from "../../api";
import { pdfImportErrorShown, pdfImportFeedbackClosed, pdfImportFeedbackSent, pdfImportFeedbackShown } from "../../analytics";
import { errorCode } from "./copy";
import type { PdfImportControls } from "./usePdfImport";
import "./pdfImport.css";

// The rating of a converted score, under the chat model's message (docs/specs/sig-246-feedback-spec.md §3). It has the
// look of the form for sung takes.

const MAX_COMMENT = 1000;
const closedKey = (id: string) => `pdf-feedback-closed:${id}`;

function wasClosed(id: string): boolean {
  try {
    return localStorage.getItem(closedKey(id)) !== null;
  } catch {
    return false;
  }
}

function rememberClosed(id: string, closed: boolean) {
  try {
    if (closed) localStorage.setItem(closedKey(id), "1");
    else localStorage.removeItem(closedKey(id));
  } catch {
    // Private browsing: the form opens again next time.
  }
}

const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });

export default function PdfFeedback({ record, rate }: { record: PdfImport; rate: PdfImportControls["rate"] }) {
  const given = record.feedback?.rating ?? null;
  const offered = record.feedback?.credits ?? 0;
  const until = record.feedback?.until ?? null;
  const [closed, setClosed] = useState(() => wasClosed(record.id));
  const [rating, setRating] = useState<number | null>(null);
  const [comment, setComment] = useState("");
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [ended, setEnded] = useState(false); // by the server's clock, not this device's
  const titleId = useId();
  const credits = ended ? 0 : offered;
  const showing = Boolean(record.feedback) && given === null && !closed;

  useEffect(() => {
    if (showing) pdfImportFeedbackShown(credits);
    // Once each time the form opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showing]);

  if (!record.feedback) return null;
  if (given !== null) {
    return (
      <div className="chat-bubble assistant feedback-minimized-bubble pdf-rated reveal">
        <span className="pdf-done-line" role="status">
          <Check size={15} aria-hidden="true" /> {offered > 0 ? `Thanks! ${offered} cr added` : "Thanks for your feedback"}
        </span>
        <span>You rated {given} / 100</span>
      </div>
    );
  }

  const close = (next: boolean) => {
    if (next) pdfImportFeedbackClosed(rating !== null);
    rememberClosed(record.id, next);
    setClosed(next);
  };
  if (closed) {
    return (
      <div className="chat-bubble assistant feedback-minimized-bubble reveal">
        <span>Feedback form minimized</span>
        <button type="button" className="feedback-reopen-button" onClick={() => close(false)}>
          {credits > 0 ? `Rate to claim ${credits} cr` : "Rate this score"}
        </button>
      </div>
    );
  }

  const send = async () => {
    if (rating === null || sending) return;
    setProblem(null);
    setSending(true);
    try {
      const sent = await rate(record.id, rating, comment, credits > 0);
      pdfImportFeedbackSent(rating, comment.trim() !== "", sent.feedback?.credits ?? 0);
    } catch (error) {
      const code = errorCode(error);
      pdfImportErrorShown("feedback", code);
      if (code === "feedback_offer_expired") setEnded(true); // nothing was saved: the button promised credits
      setProblem(
        code === "feedback_offer_expired"
          ? "The time to claim credits is over. You can still send your rating."
          : "Couldn't send your feedback. Please try again.",
      );
    } finally {
      setSending(false);
    }
  };
  return (
    <div className="chat-bubble assistant feedback-prototype-bubble reveal" data-testid="pdf-feedback">
      <form
        className="feedback-prototype-form"
        aria-labelledby={titleId}
        onSubmit={(event) => {
          event.preventDefault();
          void send();
        }}
      >
        <button type="button" className="feedback-prototype-close" aria-label="Close feedback" onClick={() => close(true)}>
          <X size={18} aria-hidden="true" />
        </button>
        <header className="feedback-prototype-header">
          <h3 id={titleId}>How accurate is your score?</h3>
          <p>
            Compare it with your PDF and tell us.{" "}
            {credits > 0
              ? `Any rating gives you ${credits} ${credits === 1 ? "credit" : "credits"} back${until ? `, until ${day(until)}` : ""}.`
              : "Your rating helps us improve."}
          </p>
        </header>

        <div className={rating === null ? "pdf-rating unset" : "pdf-rating"} style={{ "--rating": rating ?? 50 } as CSSProperties}>
          <div className="pdf-rating-value" aria-hidden="true">
            {rating === null ? <span>Drag to rate</span> : <><strong>{rating}</strong> / 100</>}
          </div>
          <input
            type="range"
            min={0}
            max={100}
            step={1}
            value={rating ?? 50}
            aria-label="Accuracy"
            aria-valuetext={rating === null ? "Not rated yet" : `${rating} out of 100`}
            onChange={(event) => setRating(Number(event.target.value))}
            // A click on the middle, where the knob waits, changes nothing by itself.
            onPointerUp={(event) => setRating(Number(event.currentTarget.value))}
          />
          <div className="pdf-rating-ticks" aria-hidden="true">
            {Array.from({ length: 101 }, (_, n) => <i key={n} className={n % 10 ? undefined : "ten"} />)}
          </div>
          <div className="pdf-rating-numbers" aria-hidden="true">
            {[0, 25, 50, 75, 100].map((n) => <span key={n} style={{ left: `${n}%` }}>{n}</span>)}
          </div>
          <div className="pdf-rating-ends"><span>Unusable</span><span>100% accurate</span></div>
        </div>

        <label className="feedback-text-field">
          <span>Any feedback or suggestions? <em>Optional</em></span>
          <textarea
            value={comment}
            onChange={(event) => setComment(event.target.value)}
            rows={4}
            maxLength={MAX_COMMENT}
            placeholder="What did we get wrong, or what would help?"
          />
          <small>{comment.length} / {MAX_COMMENT.toLocaleString()}</small>
        </label>

        {problem ? <p className="pdf-feedback-problem" role="alert">{problem}</p> : null}
        <div className="feedback-prototype-actions">
          <button type="button" className="feedback-secondary-action" onClick={() => close(true)}>Close</button>
          <button type="submit" className="feedback-primary-action" disabled={rating === null || sending}>
            {credits > 0 ? `Submit to claim ${credits} cr` : "Submit"}
          </button>
        </div>
      </form>
    </div>
  );
}
