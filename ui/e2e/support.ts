import { expect, type APIRequestContext, type Page } from "@playwright/test";
import { firebaseIdToken } from "./auth";

const API_BASE = "http://127.0.0.1:8000";
const CONTROL_TOKEN = "local-ui-regression-control";

export type E2EState = {
  score_version?: number;
  history_length?: number;
  files?: Record<string, unknown>;
  current_score?: Record<string, unknown>;
  score_summary?: {
    parts?: Array<{ note_count?: number; part_name?: string }>;
    repeat_expansion_available?: boolean;
    performance_midi?: {
      has_instrumental_parts?: boolean;
      original_midi_available?: boolean;
      expanded_midi_available?: boolean;
    } | null;
  } | null;
  synthesis?: {
    score_sha256?: string;
    source_musicxml_path?: string;
    part_id?: string;
    part_index?: number;
    lyric_selection?: { id?: string; number?: string; name?: string };
    output_path?: string;
    duration_seconds?: number;
  } | null;
  job?: {
    id?: string;
    status?: string;
    error?: string;
  } | null;
};

async function e2eRequest(
  page: Page,
  request: APIRequestContext,
  path: string,
  method: "GET" | "POST" = "GET",
) {
  const token = await firebaseIdToken(page);
  return request.fetch(`${API_BASE}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      "X-E2E-Control-Token": CONTROL_TOKEN,
    },
  });
}

/** The Song an upload answers with: the backend makes every upload's session a Song. */
export function uploadedSong(sessionId: string, title: string) {
  return { id: sessionId, title, title_edited: false, created_at: "2026-01-01T00:00:00Z" };
}

/** A score added to a Song that already has one asks "New song or replace?". */
export async function chooseReplace(page: Page) {
  await page
    .getByRole("dialog", { name: "New song or replace?" })
    .getByRole("button", { name: /^Replace/ })
    .click();
}

export async function getE2EState(page: Page, request: APIRequestContext, sessionId: string) {
  const response = await e2eRequest(page, request, `/_e2e/sessions/${sessionId}/state`);
  if (!response.ok()) throw new Error(`Unable to read E2E state: ${response.status()}`);
  return response.json() as Promise<E2EState>;
}

export async function clearLocalArtifacts(page: Page, request: APIRequestContext, sessionId: string) {
  const response = await e2eRequest(
    page,
    request,
    `/_e2e/sessions/${sessionId}/clear-local-artifacts`,
    "POST",
  );
  if (!response.ok()) throw new Error(`Unable to clear local artifacts: ${response.status()}`);
}

export const UPLOAD_BLOCKED = "Stop the current task or wait for it to finish before uploading a new score.";

/** Drags a file over a panel and drops it. Says whether the overlay offered it, and that the browser didn't open it. */
export async function dropFile(page: Page, panel: string, name: string, type = "application/xml") {
  const drag = (event: string) => page.locator(panel).evaluate((element, [event, name, type]) => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(["dropped"], name, { type }));
    // dispatchEvent answers false when the page took the event over.
    return !element.dispatchEvent(new DragEvent(event, { bubbles: true, cancelable: true, dataTransfer }));
  }, [event, name, type]);
  const over = await drag("dragover");
  await page.evaluate(() => new Promise(requestAnimationFrame));
  const offered = await page.locator(".drop-overlay").count() > 0;
  return { offered, handled: over && await drag("drop") };
}

/** Every way of adding a score to the open Song is off, and says why. */
export async function expectUploadBlocked(page: Page) {
  await expect(page.getByTestId("score-upload-input")).toBeDisabled();
  const add = page.getByRole("button", { name: "Add a score" });
  await expect(add).toBeDisabled();
  await expect(add).toHaveAttribute("title", UPLOAD_BLOCKED);
  for (const panel of [".chat-panel", ".score-panel"]) {
    for (const [name, type] of [["dropped.xml", "application/xml"], ["dropped.pdf", "application/pdf"]]) {
      expect(await dropFile(page, panel, name, type)).toEqual({ offered: false, handled: true });
    }
  }
  await expect(page.getByRole("dialog", { name: "New song or replace?" })).toHaveCount(0);
}
