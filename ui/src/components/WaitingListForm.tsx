import { useCallback, useEffect, useMemo, useState } from "react";
import { useAuth } from "../hooks/useAuth.tsx";
import { requestMarketingOptIn, subscribeToWaitlist, verifyTurnstileToken } from "../api";
import { marketingUrl } from "../constants";
import { TurnstileChallenge } from "./TurnstileChallenge";
import "./WaitingListForm.css";

export type WaitlistSource =
  | "landing"
  | "hero_footer"
  | "menu"
  | "demo_menu"
  | "studio_menu"
  | "credits_exhausted"
  | "trial_expired";

const CONSENT_TEXT =
  "I agree to receive product updates, marketing emails, and announcements about SightSinger. I can unsubscribe at any time.";
const TURNSTILE_SITE_KEY = import.meta.env.VITE_TURNSTILE_SITE_KEY?.trim() || "";

interface WaitingListFormProps {
  source: WaitlistSource;
}

export function WaitingListForm({ source }: WaitingListFormProps) {
  const { user } = useAuth();
  const initialEmail = useMemo(() => user?.email ?? "", [user?.email]);
  const initialFirstName = useMemo(() => {
    const displayName = user?.displayName?.trim();
    return displayName ? displayName.split(/\s+/)[0] : "";
  }, [user?.displayName]);
  const isEmailLocked = Boolean(user?.email);
  const isNameLocked = Boolean(user?.displayName);
  const [email, setEmail] = useState(initialEmail);
  const [firstName, setFirstName] = useState(initialFirstName);
  const [feedback, setFeedback] = useState("");
  const [consent, setConsent] = useState(false);
  const [status, setStatus] = useState<"idle" | "loading" | "success" | "error">("idle");
  const [message, setMessage] = useState<string | null>(null);
  const [turnstileToken, setTurnstileToken] = useState<string | null>(null);
  const [turnstileKey, setTurnstileKey] = useState(0);
  const requiresHumanVerification = Boolean(TURNSTILE_SITE_KEY) && !user;
  const hasHumanVerification = !requiresHumanVerification || Boolean(turnstileToken);

  const resetTurnstile = useCallback(() => {
    setTurnstileToken(null);
    setTurnstileKey((current) => current + 1);
  }, []);

  const requireHumanVerification = async () => {
    if (!requiresHumanVerification) return;
    if (!turnstileToken) {
      throw new Error("Please verify you are human first.");
    }
    await verifyTurnstileToken(turnstileToken);
  };

  useEffect(() => {
    if (user?.email) {
      setEmail(user.email);
    }
    if (user?.displayName) {
      setFirstName(initialFirstName);
    }
  }, [initialFirstName, user?.displayName, user?.email]);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!consent) {
      setMessage("Please agree to receive updates to continue.");
      setStatus("error");
      return;
    }
    setStatus("loading");
    setMessage(null);
    try {
      await requireHumanVerification();
      const result = user
        ? await requestMarketingOptIn({
            source: `${source}_authenticated`,
            consent_text: CONSENT_TEXT,
          })
        : await subscribeToWaitlist({
            email: email.trim(),
            first_name: firstName.trim() || undefined,
            feedback: feedback.trim() || undefined,
            gdpr_consent: consent,
            consent_text: CONSENT_TEXT,
            source,
          });
      setStatus("success");
      setMessage(result.message);
    } catch (error) {
      setStatus("error");
      resetTurnstile();
      setMessage(error instanceof Error ? error.message : "Something went wrong. Please try again later.");
    }
  };

  if (status === "success") {
    return (
      <div className="waitlist-success">
        <h3>Check Your Email</h3>
        <p>We've sent a confirmation email to:</p>
        <strong>{email}</strong>
        <p>Click the link in the email to confirm your subscription.</p>
      </div>
    );
  }

  return (
    <form className="waitlist-form" onSubmit={handleSubmit}>
      <label className="waitlist-field">
        Email
        <input
          type="email"
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          placeholder="you@example.com"
          required
          readOnly={isEmailLocked}
        />
      </label>
      <label className="waitlist-field">
        First name (optional)
        <input
          type="text"
          value={firstName}
          onChange={(event) => setFirstName(event.target.value)}
          placeholder="First name"
          readOnly={isNameLocked}
        />
      </label>
      <label className="waitlist-field">
        Feedback (optional)
        <textarea
          value={feedback}
          onChange={(event) => setFeedback(event.target.value)}
          placeholder="What would make SightSinger.app more useful for you?"
          maxLength={4000}
          rows={4}
        />
        <span className="waitlist-hint">{feedback.length}/4000</span>
      </label>
      <label className="waitlist-consent">
        <input
          type="checkbox"
          checked={consent}
          onChange={(event) => setConsent(event.target.checked)}
        />
        <span>{CONSENT_TEXT}</span>
      </label>
      {requiresHumanVerification && (
        <div className="waitlist-protection">
          <TurnstileChallenge
            key={turnstileKey}
            siteKey={TURNSTILE_SITE_KEY}
            onTokenChange={setTurnstileToken}
          />
        </div>
      )}
      <p className="waitlist-legal">
        By joining, you agree to our{" "}
        <a href={marketingUrl("/privacy")} target="_blank" rel="noreferrer">
          Privacy Policy
        </a>
        .
      </p>
      {message && <div className={`waitlist-message ${status}`}>{message}</div>}
      <button type="submit" disabled={status === "loading" || !hasHumanVerification}>
        {status === "loading" ? "Submitting..." : "Get Updates"}
      </button>
    </form>
  );
}
