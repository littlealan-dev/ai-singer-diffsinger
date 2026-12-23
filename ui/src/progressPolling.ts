const PROGRESS_POLL_INTERVAL_MS = 1200;
const PROGRESS_POLL_MAX_INTERVAL_MS = 5_000;
const PROGRESS_POLL_MAX_BACKOFF_MS = 10_000;

// Polls of a running job back off: 1.2 s, 2.4 s, 4.8 s, then every 5 s. A
// failed poll restarts that and retries on its own schedule, so every client
// polling a lost instance does not keep hitting a service that is short of
// capacity: 1.2 s, 2.4 s, 4.8 s, 9.6 s, then 10 s.
export function progressPollDelayMs(successfulPolls: number, consecutiveFailures: number): number {
  if (consecutiveFailures === 0) {
    return Math.min(
      PROGRESS_POLL_INTERVAL_MS * 2 ** Math.max(0, successfulPolls - 1),
      PROGRESS_POLL_MAX_INTERVAL_MS
    );
  }
  return Math.min(
    PROGRESS_POLL_INTERVAL_MS * 2 ** (consecutiveFailures - 1),
    PROGRESS_POLL_MAX_BACKOFF_MS
  );
}
