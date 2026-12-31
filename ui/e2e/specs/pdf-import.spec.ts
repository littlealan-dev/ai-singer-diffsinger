import { expect, test, type Page } from "@playwright/test";

import { signInAsE2EUser } from "../auth";
import { chooseReplace, expectUploadBlocked } from "../support";

// PDF import (docs/specs/sig-246-pdf-import-ui-spec.md §8) on a mocked backend that answers as §6 says. The
// PDF is a real one, drawn here and by PDF.js in the app: its bars are where the page map says.

type Json = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
const SONG = "song-1";
const IMPORT = "import-1";
const BARS = 180;
const PAGE_BARS = 60; // 10 lines of 6 bars: 3 pages of music, and one without any after them

/** A voice (one staff) and a piano (two staves), `bars` bars long; every part rests from bar `restsFrom` on. */
function scoreXml(bars: number, restsFrom = Infinity): string {
  const note = (step: string, octave: number, staff = 0) =>
    `<note><pitch><step>${step}</step><octave>${octave}</octave></pitch><duration>1</duration><type>quarter</type>${staff ? `<staff>${staff}</staff>` : ""}</note>`;
  const part = (id: string, staves: number) =>
    `<part id="${id}">${Array.from({ length: bars }, (_, i) => {
      const attributes = i ? "" : `<attributes><divisions>1</divisions><key><fifths>0</fifths></key><time><beats>4</beats><beat-type>4</beat-type></time>${
        staves === 2
          ? '<staves>2</staves><clef number="1"><sign>G</sign><line>2</line></clef><clef number="2"><sign>F</sign><line>4</line></clef>'
          : "<clef><sign>G</sign><line>2</line></clef>"}</attributes>`;
      if (i + 1 >= restsFrom) {
        const rests = Array.from({ length: staves }, (_v, s) =>
          `${s ? "<backup><duration>4</duration></backup>" : ""}<note><rest measure="yes"/><duration>4</duration><voice>${s + 1}</voice><staff>${s + 1}</staff></note>`);
        return `<measure number="${i + 1}">${rests.join("")}</measure>`;
      }
      const upper = ["C", "E", "G", "E"].map((s) => note(s, 5, staves === 2 ? 1 : 0)).join("");
      const lower = staves === 2 ? `<backup><duration>4</duration></backup>${["C", "G", "C", "G"].map((s) => note(s, 3, 2)).join("")}` : "";
      return `<measure number="${i + 1}">${attributes}${upper}${lower}</measure>`;
    }).join("")}</part>`;
  return `<?xml version="1.0" encoding="UTF-8"?><score-partwise version="3.1"><work><work-title>Test Hymn</work-title></work>
<part-list><score-part id="P1"><part-name>Voice</part-name></score-part><score-part id="P2"><part-name>Piano</part-name></score-part></part-list>
${part("P1", 1)}${part("P2", 2)}</score-partwise>`;
}

/** Where each bar is printed: a voice above a piano's two staves. `folded`: that many last bars share one long rest. */
function pageMap(folded = 1) {
  const pages = [0, 1, 2, 3].map((p) => ({ page: p + 1, width: 595, height: 842, bars: [] as Json[] }));
  for (let i = 0; i < BARS; i += 1) {
    const at = Math.min(i, BARS - folded); // the bar whose place it has
    const share = 85 / (at === BARS - folded ? folded : 1);
    const [line, column] = [Math.floor(at / 6), at % 6];
    const x = 42 + column * 85 + (i - at) * share;
    const y = 90 + (line % 10) * 72;
    pages[Math.floor(at / PAGE_BARS)].bars.push({
      bar: i + 1, label: String(i + 1), line, staves: [0, 20, 40].map((dy, s) => ({ staff: s + 1, x, y: y + dy, w: share, h: 12 })),
    });
  }
  return { pages };
}

/** A PDF with the staves of the map's first `count` pages, each page numbered. */
function pdfFile(map: ReturnType<typeof pageMap>, count = map.pages.length): Buffer {
  const pages = map.pages.slice(0, count);
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    `<< /Type /Pages /Count ${pages.length} /Kids [${pages.map((_, i) => `${4 + i * 2} 0 R`).join(" ")}] >>`,
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ];
  pages.forEach((page, i) => {
    const boxes = page.bars.flatMap((bar) => bar.staves.map((s: Json) => `${s.x} ${842 - s.y - s.h} ${s.w} ${s.h} re S`));
    const stream = `BT /F1 20 Tf 280 800 Td (Page ${page.page}) Tj ET\n${boxes.join("\n")}`;
    objects.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents ${5 + i * 2} 0 R /Resources << /Font << /F1 3 0 R >> >> >>`);
    objects.push(`<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`);
  });
  let file = "%PDF-1.4\n";
  const offsets = objects.map((body, i) => {
    const offset = file.length;
    file += `${i + 1} 0 obj\n${body}\nendobj\n`;
    return `${String(offset).padStart(10, "0")} 00000 n \n`;
  });
  const table = file.length;
  file += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n${offsets.join("")}trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${table}\n%%EOF`;
  return Buffer.from(file, "latin1");
}

const VOICE = { partId: "P1", partName: "Voice", staff: 1, staffCount: 1 };
const RIGHT = { partId: "P2", partName: "Piano", staff: 1, staffCount: 2 };
const LEFT = { partId: "P2", partName: "Piano", staff: 2, staffCount: 2 };
const circle = (id: string, kind: string, barIndexes: number[], staves: Json[], more: Json = {}): Json => ({
  id, kind, bar: barIndexes.length ? String(barIndexes[0]) : null, bars: barIndexes.map(String), barIndexes, staves, ...more,
});
// Round 1: 2 bars × 3 staves + 1 + 1 + 1 on page 1's bars, and 1 in the last bar.
const QUESTIONS = [
  circle("0", "part", [2, 3], [VOICE, RIGHT, LEFT], { why: "a system that leaves staves out" }),
  circle("1", "rest-or-longer", [5], [VOICE], { why: "two voices that do not each fill the bar (a voice entering later, or an unseen rest)" }),
  circle("2", "ink", [6], [RIGHT], { why: "a stem no head hangs from" }),
  circle("3", "other", [7], [LEFT], { why: "a bar whose notes do not add up to the time" }),
  // Inside the first circle: it adds no circled bar, and its own note must still open. The reader gave no reason.
  circle("6", "other", [2], [RIGHT]),
  circle("4", "ink", [BARS], [VOICE], { why: "a stem no head hangs from" }),
];

function counted(questions: Json[], ranges: [number, number][]) {
  const cells = new Set<string>();
  for (const q of questions) {
    for (const bar of q.barIndexes) {
      if (ranges.some(([a, b]) => bar >= a && bar <= b)) q.staves.forEach((s: Json) => cells.add(`${bar}:${s.partId}:${s.staff}`));
    }
  }
  return cells.size;
}

async function mockBackend(page: Page, { existingScore = false, balance = 120 } = {}) {
  const backend = {
    importId: IMPORT,
    record: null as Json | null,
    history: [] as Json[],
    scored: existingScore,
    balance,
    unlocked: true, // a paid plan, or Credit Pack credits left
    quotes: [] as Json[],
    repairs: [] as Json[],
    creates: [] as string[],
    createAnswer: null as { status: number; body: Json } | null,
    repairAnswer: null as { status: number; body: Json } | null,
    price: 20,
    pages: pageMap(),
    liveReads: [] as string[],
    soFarReads: 0,
    ratings: [] as Json[],
    ratingAnswer: 0, // a status to refuse ratings with
    songs: [] as Json[],
    newSession: SONG,
    hold: null as Promise<void> | null,
    entry(action: string, round: number) {
      backend.history.push({
        id: `entry-${backend.history.length}`, role: "assistant", content: `pdf_import_${action}`,
        timestamp: "2026-12-23T10:00:00Z", pdfImportId: backend.importId, pdfImportRound: round,
      });
    },
    says(content: string) {
      backend.history.push({ id: `said-${backend.history.length}`, role: "assistant", content, timestamp: "2026-12-23T10:00:00Z" });
    },
    choosing(more: Json = {}): Json {
      return {
        id: backend.importId, sessionId: SONG, status: "choosing", createdAt: "2026-12-23T10:00:00Z", updatedAt: "2026-12-23T10:00:00Z",
        expiresAt: "2026-12-24T10:00:00Z", round: 1, file: { name: "hymn.pdf", bytes: 1000, pageCount: 4 }, chosenBars: null,
        questions: QUESTIONS, draft: { title: "Test Hymn", composer: "A. Composer", lyricist: null,
          parts: [{ partId: "P1", name: "Voice", staves: 1 }, { partId: "P2", name: "Piano", staves: 2 }] },
        repair: null, lastRound: null, scoreSoFar: null, result: null, error: null, followUp: null, ...more,
      };
    },
    workspace(): Json {
      const open = ["choosing", "repairing"].includes(backend.record?.status);
      return {
        session_id: SONG,
        song: { id: SONG, title: "Test Hymn", title_edited: false, created_at: "2026-01-01T00:00:00Z", ...(open ? { activePdfImportId: backend.importId } : {}) },
        score: {
          score_id: backend.scored ? (backend.record?.status === "done" ? "score-pdf" : "score-old") : null,
          current_score: { version: 1 },
          score_summary: backend.scored ? { duration_seconds: 30, available_verses: ["1"], performance_midi: null,
            parts: [{ part_id: "P1", part_index: 0, part_name: "Voice", has_lyrics: true }] } : null,
          solfege_settings: { system: "movable_do", mode: "major", revision: 1 },
        },
        messages: backend.history, jobs: [],
        player: { score_id: null, revision: 0, repeats: false, vocals: [], instruments: [], bus: { muted: false, solo: false, level_db: 0 } },
      };
    },
    /** The job ends the round: finished, out of budget, or crashed. */
    finish() {
      backend.record = { ...backend.record, status: "done", result: { scoreId: "score-pdf", bars: BARS, parts: ["Voice", "Piano"], rounds: backend.record!.round, charged: backend.record!.repair.credits } };
      backend.scored = true;
      backend.entry("done", backend.record!.round);
      backend.says("Your score is ready. Which part would you like me to sing first?");
    },
  };
  await page.route("**/soundfonts/FluidR3_GM.sf2", (route) => route.fulfill({ status: 404 }));
  await page.route("https://fonts.googleapis.com/**", (route) => route.fulfill({ contentType: "text/css", body: "" }));
  await page.route("http://127.0.0.1:8000/**", async (route) => {
    const request = route.request();
    const at = new URL(request.url()).pathname;
    const method = request.method();
    const json = (body: unknown, status = 200) => route.fulfill({ status, json: body });
    const xml = (body: string) => route.fulfill({ contentType: "application/xml", body });
    if (method === "OPTIONS") return route.fulfill({ status: 204 });
    if (at === "/credits") return json({ balance, reserved: 0, available: balance, is_expired: false, overdrafted: false });
    if (at === "/readyz") return json({ ready: true, status: "ready" });
    if (at === "/maintenance/status") return json({ enabled: false, allowed: true });
    if (at === "/api/voicebanks") return json({ voicebanks: [{ id: "voice-a", name: "Voice A" }] });
    if (at === "/songs") return json({ songs: backend.songs });
    if (at === `/songs/${SONG}` && method === "DELETE") return json({ deleted: true });
    if (at === "/sessions" && method === "POST") return json({ session_id: backend.newSession });
    if (at === "/sing-all/active") return json({ job: null });
    if (at === "/pdf-imports/availability") return json({ enabled: true, maxBytes: 20 * 1024 * 1024, maxPages: 40 });
    if (at.endsWith("/pdf-imports") && method === "POST") {
      backend.creates.push(request.postDataBuffer()?.toString("latin1") ?? "");
      if (backend.hold) await backend.hold;
      if (backend.createAnswer) return json(backend.createAnswer.body, backend.createAnswer.status);
      backend.record ??= backend.choosing();
      backend.entry("created", 1);
      return json(backend.record, 201);
    }
    if (at === `/pdf-imports/${backend.importId}/quote`) {
      const body = request.postDataJSON();
      backend.quotes.push(body);
      const later = backend.record!.round > 1;
      const ranges = later ? backend.record!.chosenBars : body.barRanges;
      const circledBars = later ? 4 : counted(backend.record!.questions, ranges);
      const baseCredits = later ? 15 : backend.price;
      const bars = 3 * ranges.reduce((n: number, [a, b]: number[]) => n + b - a + 1, 0); // on the voice's and the piano's staves
      const credits = baseCredits + (later ? Math.ceil(circledBars / 3) : Math.ceil(bars / 20) + circledBars);
      return json({
        quoteId: `quote-${backend.quotes.length}`, barRanges: ranges,
        bars, circledBars, ...(later ? { fixBars: 1, checkSpots: 3 } : {}),
        credits,
        rule: { baseCredits, ...(later ? {} : { barsPerCredit: 20 }), circledBarsPerCredit: later ? 3 : 1, rateVersion: "test" },
        balance: backend.balance, etaSeconds: 600,
        blocked: !backend.unlocked ? "free_plan" : credits > backend.balance ? "not_enough_credits" : null,
        expiresAt: "2026-12-23T10:30:00Z",
      });
    }
    if (at === `/pdf-imports/${backend.importId}/repair`) {
      const body = request.postDataJSON();
      backend.repairs.push(body);
      if (backend.repairAnswer) {
        const answer = backend.repairAnswer;
        backend.repairAnswer = null;
        return json(answer.body, answer.status);
      }
      const chosenBars = backend.record!.chosenBars ?? backend.quotes[backend.quotes.length - 1].barRanges;
      backend.record = { ...backend.record, status: "repairing", error: null, chosenBars, repair: {
        attempt: backend.record!.round, barRanges: chosenBars, title: body.title, credits: body.credits, stage: "working",
        fraction: 0.4, etaSeconds: 300, startedAt: "2026-12-23T10:05:00Z", stopRequested: false } };
      backend.entry("repair_started", backend.record!.round);
      return json(backend.record);
    }
    if (at === `/pdf-imports/${backend.importId}/stop`) {
      backend.record = backend.record!.round > 1
        ? { ...backend.record, status: "choosing" }
        : { ...backend.record, status: "stopped" };
      backend.entry("stopped", backend.record!.round);
      return json(backend.record);
    }
    const pdf = (body: Buffer) => route.fulfill({ contentType: "application/pdf", body });
    if (at === `/pdf-imports/${backend.importId}/source.pdf`) return pdf(pdfFile(backend.pages));
    if (at === `/pdf-imports/${backend.importId}/pages`) return json(backend.pages);
    if (at.startsWith(`/pdf-imports/${backend.importId}/live-score/`)) {
      const version = Number(at.match(/(\d+)\.pdf$/)![1]);
      backend.liveReads.push(String(version));
      return version === 2 ? json({ code: "nothing_to_download" }, 409) : pdf(pdfFile(backend.pages, version));
    }
    if (at === `/pdf-imports/${backend.importId}/score-so-far.musicxml`) { backend.soFarReads += 1; return xml(scoreXml(20)); }
    if (at === `/pdf-imports/${backend.importId}/feedback`) {
      const body = request.postDataJSON();
      backend.ratings.push(body);
      if (backend.ratingAnswer) return json({ code: backend.ratingAnswer === 409 ? "feedback_offer_expired" : "feedback_unavailable" }, backend.ratingAnswer);
      backend.record = { ...backend.record, feedback: { ...backend.record!.feedback, until: null, rating: body.rating } };
      return json(backend.record);
    }
    if (at === `/pdf-imports/${backend.importId}`) {
      if (method === "DELETE") {
        backend.record = { ...backend.record, status: "cancelled" };
        backend.entry("cancelled", backend.record!.round);
      }
      return backend.record ? json(backend.record) : json({ code: "import_not_found" }, 404);
    }
    if (at === `/songs/${SONG}/workspace`) return json(backend.workspace());
    if (at.endsWith("/chat")) return json({ type: "chat_text", message: "Hello!" });
    if (at.endsWith("/score")) return xml(scoreXml(4));
    if (at.endsWith("/synthesis-estimate")) return route.fulfill({ status: 503, json: {} });
    if (at.endsWith("/solfege-settings")) return json({ system: "movable_do", mode: "major", revision: 1 });
    return json({});
  });
  await page.addInitScript(() => {
    document.addEventListener("DOMContentLoaded", () => {
      const style = document.createElement("style");
      style.textContent = ".announcement-overlay { display: none !important; }";
      document.head.append(style);
    });
  });
  return backend;
}

async function start(page: Page, testId: string, options: Parameters<typeof mockBackend>[1] = {}) {
  const backend = await mockBackend(page, options);
  await signInAsE2EUser(page, `pdf-${testId}`);
  const decline = page.getByRole("button", { name: "Decline" });
  await decline.waitFor({ state: "visible", timeout: 5_000 }).catch(() => undefined);
  if (await decline.isVisible()) await decline.click();
  await expect(page.getByText("Drop a PDF or MusicXML file here to begin.")).toBeVisible();
  return backend;
}

const addPdf = (page: Page) => page.getByTestId("score-upload-input")
  .setInputFiles({ name: "hymn.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.7 test") });
const card = (page: Page) => page.getByTestId("pdf-import-card");
const panel = (page: Page) => page.getByTestId("pdf-import-panel");
const pages = (page: Page) => page.getByTestId("pdf-page");
const chat = (page: Page) => page.getByTestId("chat-stream");
const convertIt = (page: Page) => card(page).getByRole("button", { name: /^Convert · \d+ cr$/ });
const cell = (page: Page, name: string) => card(page).getByRole("row", { name: new RegExp(`^${name} `) }).getByRole("cell").last();

/** The bars of each page with music, as its thumbnail says. */
async function pageBars(page: Page): Promise<[number, number][]> {
  const labels = await pages(page).locator(".pdf-page-meta").allTextContents();
  return labels.filter((label) => label !== "No music").map((label) => {
    const [a, b] = label.match(/\d+/g)!.map(Number);
    return [a, b ?? a];
  });
}

test("a hyphen spanning empty vocal measures survives a system break in the score so far", async ({ page }) => {
  // Load the actual drawing module without booting the app or contacting a backend.
  await page.route("**/src/main.tsx*", (route) => route.fulfill({ contentType: "text/javascript", body: "" }));
  await page.route("https://**/*", (route) => route.abort());
  await page.goto("/app");
  const bars = 16;
  const result = await page.evaluate(async (xml) => {
    const { drawScore } = await import("/src/components/pdfImport/osmdPages.ts");
    const doc = new DOMParser().parseFromString(xml, "application/xml");
    const voice = doc.querySelectorAll('part[id="P1"] measure');
    // The piano keeps playing. Every intermediate voice measure has time but no staff entry.
    voice.forEach((measure, i) => {
      if (i === 0 || i === voice.length - 1) {
        const lyric = doc.createElement("lyric");
        lyric.setAttribute("number", "1");
        lyric.innerHTML = i === 0
          ? "<syllabic>begin</syllabic><text>Sun</text>"
          : "<syllabic>end</syllabic><text>rise</text>";
        measure.querySelector("note")!.appendChild(lyric);
      } else {
        measure.innerHTML = "<forward><duration>4</duration></forward>";
      }
    });
    const drawing = await drawScore(new XMLSerializer().serializeToString(doc));
    const pages = drawing.sheets.map(({ svg }) => new DOMParser().parseFromString(svg, "image/svg+xml"));
    const labels = pages.flatMap((svg) => Array.from(svg.querySelectorAll("text"), (el) => el.textContent));
    return {
      systems: new Set(Object.values(drawing.systemOf)).size,
      cells: Object.keys(drawing.cells).length,
      labels,
      visibleHeads: pages.flatMap((svg) => Array.from(svg.querySelectorAll(".vf-notehead path")))
        .filter((path) => path.getAttribute("fill") !== "#00000000").length,
    };
  }, scoreXml(bars));
  expect(result.systems).toBeGreaterThan(1);
  expect(result.cells).toBe(bars * 3);
  expect(result.labels).toEqual(expect.arrayContaining(["Sun", "-", "rise"]));
  // Eight piano notes per bar, four vocal notes at each end, no visible added rests.
  expect(result.visibleHeads).toBe(bars * 8 + 8);
});

test("a PDF opens as its own pages, all ticked, and the price follows the ticks", async ({ page }) => {
  const backend = await start(page, "ticks");
  let release = () => undefined as void;
  backend.hold = new Promise<void>((resolve) => { release = resolve; });
  await addPdf(page);
  await expect(chat(page)).toContainText("Added hymn.pdf");
  await expect(chat(page)).toContainText("Opening your PDF in the score panel…");
  await expect(panel(page).locator(".pdf-skeleton")).toHaveCount(3);
  release();
  await expect(convertIt(page)).toBeEnabled();
  await expect(page).toHaveURL(new RegExp(`/app/song/${SONG}$`));
  await expect(chat(page)).toContainText("I've opened your PDF in the score panel. Tick the pages you want as a score; they're all ticked to start.");
  await expect(panel(page)).toContainText("Choose the pages · hymn.pdf");

  const bars = await pageBars(page);
  expect(bars).toEqual([[1, 60], [61, 120], [121, 180]]);
  await expect(pages(page)).toHaveCount(4);
  // The page without music is shown, and can't be ticked.
  await expect(pages(page).last()).toContainText("No music");
  await expect(pages(page).last().getByRole("checkbox")).not.toBeChecked();
  await expect(pages(page).last().getByRole("checkbox")).toBeDisabled();
  await expect(pages(page).first().locator("canvas")).toBeVisible();
  await expect(cell(page, "Pages")).toHaveText("1–3");
  expect(backend.quotes).toEqual([{ barRanges: [[1, BARS]] }]);
  await expect(cell(page, "Bars on all staves")).toHaveText(String(3 * BARS));
  await expect(cell(page, "Bars in doubt")).toHaveText("10");
  await expect(cell(page, "Total")).toHaveText("57 cr");
  await expect(card(page)).toContainText("20 credits, plus 1 for every 20 bars and 1 for each bar in doubt. A bar counts once on each staff.");
  await expect(card(page)).toContainText("You have 120 cr · 63 left after");
  await expect(pages(page).first()).toContainText("9 bars in doubt");
  await expect(pages(page).nth(2)).toContainText("1 bar in doubt");
  await expect(page.locator(".score-header")).toBeHidden();
  await expect(page.getByTestId("sing-all-button")).toBeDisabled();

  // Page 2 unticked: two ranges. Then only the last page.
  await panel(page).getByRole("checkbox", { name: "Page 2", exact: true }).uncheck({ force: true });
  await expect.poll(() => backend.quotes.length).toBe(2);
  expect(backend.quotes[1]).toEqual({ barRanges: [bars[0], [bars[2][0], BARS]] });
  await expect(cell(page, "Pages")).toHaveText("1, 3");
  await panel(page).getByRole("checkbox", { name: "Page 1", exact: true }).uncheck({ force: true });
  await expect(cell(page, "Bars in doubt")).toHaveText("1");
  await expect(panel(page)).toContainText("1 bar in doubt on the ticked pages for AI to fix · click a page to see it");
  const left = 3 * (BARS - bars[1][1]);
  await expect(cell(page, "Bars on all staves")).toHaveText(String(left));
  await expect(convertIt(page)).toHaveText(`Convert · ${20 + Math.ceil(left / 20) + 1} cr`);
  await panel(page).getByRole("button", { name: "Select none" }).click();
  await expect(card(page).getByRole("button", { name: "Convert" })).toBeDisabled();
  await expect(cell(page, "Pages")).toHaveText("none");
  const quoted = backend.quotes.length;
  await panel(page).getByRole("button", { name: "Select all" }).click();
  await expect(convertIt(page)).toHaveText("Convert · 57 cr");
  expect(backend.quotes.length).toBe(quoted + 1);
});

test("the viewer puts each circle on its bars, with the reader's own explanation", async ({ page }) => {
  await start(page, "viewer");
  await addPdf(page);
  await panel(page).getByRole("button", { name: "Open page 1" }).click();
  const viewer = page.getByRole("dialog", { name: "Page 1", exact: true });
  await expect(viewer.getByRole("heading")).toContainText("Page 1 of ");
  const notes: [string, string][] = [
    ["Bars 2–3", "a system that leaves staves out"],
    ["Bar 2, Piano, upper staff", "The first reading wasn't sure about this spot."],
    ["Bar 5, Voice", "two voices that do not each fill the bar (a voice entering later, or an unseen rest)"],
    ["Bar 6, Piano, upper staff", "a stem no head hangs from"],
    ["Bar 7, Piano, lower staff", "a bar whose notes do not add up to the time"],
  ];
  for (const [title, text] of notes) {
    const spot = viewer.getByRole("button", { name: title }).first();
    await spot.scrollIntoViewIfNeeded();
    // The top edge: a smaller circle may sit on the middle of a bigger one.
    await spot.click({ position: { x: (await spot.boundingBox())!.width / 2, y: 4 } });
    const note = viewer.getByRole("dialog", { name: title });
    await expect(note).toContainText(text);
    await expect(note.getByRole("button", { name: "Close" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(spot).toBeFocused();
    await page.mouse.move(0, 0);
    await expect(note).toHaveCount(0);
  }
  // The voice's staff is above the piano's, and bar 5's circle sits left of bar 7's when they share a line.
  const at = async (name: string) => (await viewer.getByRole("button", { name }).first().boundingBox())!;
  const upper = await at("Bar 6, Piano, upper staff");
  const lower = await at("Bar 7, Piano, lower staff");
  expect(lower.y).toBeGreaterThan(upper.y);
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("dialog", { name: "Page 2", exact: true })).toContainText("Nothing on this page looked doubtful.");
  await page.keyboard.press("Escape");
  await expect(page.locator(".pdf-viewer")).toHaveCount(0);
});

test("zooming the viewer changes the page's size, not what is on it", async ({ page }) => {
  await start(page, "zoom");
  await addPdf(page);
  await panel(page).getByRole("button", { name: "Open page 1" }).click();
  const viewer = page.locator(".pdf-viewer");
  const [zoomIn, zoomOut] = ["Zoom in", "Zoom out"].map((name) => viewer.getByRole("button", { name }));
  const heading = await viewer.getByRole("heading").textContent();
  const bars = await pageBars(page);
  /** The page's width in px, and every circle's box as a share of the page. */
  const layout = () => viewer.locator(".pdf-page").evaluate((el) => {
    const { width, height } = el.getBoundingClientRect();
    return { width, circles: Array.from(el.querySelectorAll<HTMLElement>(".pdf-circle"), (c) =>
      [c.offsetLeft / width, c.offsetTop / height, c.offsetWidth / width, c.offsetHeight / height]) };
  });
  const fitted = await layout();
  expect(fitted.circles.length).toBeGreaterThan(4);
  const sameAsFitted = async (scale: number) => {
    const now = await layout();
    expect(now.width / fitted.width).toBeCloseTo(scale, 2);
    now.circles.flat().forEach((at, i) => expect(at).toBeCloseTo(fitted.circles.flat()[i], 2));
    // It is drawn again at its new size, so it stays sharp.
    await expect.poll(() => viewer.locator(".pdf-page canvas").evaluate((el: HTMLCanvasElement) =>
      Math.abs(el.width / el.clientWidth / window.devicePixelRatio - 1) < 0.02)).toBe(true);
    expect(await pageBars(page)).toEqual(bars);
    await expect(viewer.getByRole("heading")).toHaveText(heading!);
  };

  for (let i = 0; i < 5; i += 1) await zoomIn.click();
  await expect(viewer.locator(".zoom-value")).toHaveText("300%");
  await expect(zoomIn).toBeDisabled();
  await sameAsFitted(3);
  // The whole page can be reached, from its left edge to its right one.
  const edges = await viewer.locator(".pdf-viewer-scroll").evaluate((el) => {
    const [view, sheet] = [el.getBoundingClientRect(), el.querySelector(".pdf-page")!];
    el.scrollLeft = 0;
    const left = sheet.getBoundingClientRect().left - view.left;
    el.scrollLeft = el.scrollWidth;
    return { left, right: view.right - sheet.getBoundingClientRect().right };
  });
  expect(edges.left).toBeGreaterThanOrEqual(0);
  expect(edges.right).toBeGreaterThanOrEqual(0);
  // A circle's note opens inside the view, wherever the circle is on the page.
  const view = (await viewer.locator(".pdf-viewer-scroll").boundingBox())!;
  await viewer.getByRole("button", { name: "Bar 7, Piano, lower staff" }).first().click();
  const note = (await viewer.getByRole("dialog").boundingBox())!;
  expect(note.x).toBeGreaterThanOrEqual(view.x);
  expect(note.x + note.width).toBeLessThanOrEqual(view.x + view.width);
  await page.keyboard.press("Escape");

  // The size stays while moving between pages.
  await page.keyboard.press("ArrowRight");
  await expect(viewer.locator(".zoom-value")).toHaveText("300%");
  await page.keyboard.press("ArrowLeft");
  for (let i = 0; i < 7; i += 1) await zoomOut.click();
  await expect(viewer.locator(".zoom-value")).toHaveText("50%");
  await expect(zoomOut).toBeDisabled();
  await sameAsFitted(0.5);
});

test("the bars of a long rest all count, and each has its own circle on it", async ({ page }) => {
  const backend = await start(page, "folded");
  backend.pages = pageMap(3); // the last 3 bars are one sign with a 3 over it
  backend.record = backend.choosing({ questions: [
    circle("first", "ink", [BARS - 2], [VOICE], { why: "the first of them" }),
    circle("last", "ink", [BARS], [VOICE], { why: "the last of them" }),
  ] });
  await addPdf(page);
  await expect(convertIt(page)).toBeEnabled();
  const bars = await pageBars(page);
  expect(bars[bars.length - 1][1]).toBe(BARS);
  expect(backend.quotes).toEqual([{ barRanges: [[1, BARS]] }]);
  await expect(pages(page).nth(2)).toContainText("2 bars in doubt");

  await panel(page).getByRole("button", { name: `Open page ${bars.length}` }).click();
  const viewer = page.getByRole("dialog", { name: `Page ${bars.length}`, exact: true });
  const at = async (bar: number) => (await viewer.getByRole("button", { name: `Bar ${bar}, Voice` }).boundingBox())!;
  await expect(viewer.getByRole("button", { name: `Bar ${BARS}, Voice` })).toBeVisible();
  const [first, last] = [await at(BARS - 2), await at(BARS)];
  expect(last.y).toBeCloseTo(first.y, 0);
  expect(last.x).toBeGreaterThan(first.x + first.width / 2);
  for (const [bar, text] of [[BARS - 2, "the first of them"], [BARS, "the last of them"]] as const) {
    await viewer.getByRole("button", { name: `Bar ${bar}, Voice` }).click();
    await expect(viewer.getByRole("dialog", { name: `Bar ${bar}, Voice` })).toContainText(text);
    await page.keyboard.press("Escape");
  }
});

for (const width of [980, 640, 375]) {
  test(`at ${width} px the viewer has its own Convert`, async ({ page }) => {
    const backend = await start(page, `fix-${width}`);
    await page.setViewportSize({ width, height: 800 });
    await addPdf(page);
    await panel(page).getByRole("button", { name: "Open page 1" }).click();
    const viewer = page.locator(".pdf-viewer");
    await viewer.getByRole("button", { name: "Bar 5, Voice" }).first().click();
    const note = viewer.getByRole("dialog");
    await expect(note).toHaveClass(width <= 640 ? /drawer/ : /floating/);
    await expect.poll(async () => {
      const box = (await note.boundingBox())!;
      const across = box.x >= 0 && box.x + box.width <= width;
      // The drawer sits on the window; the floating note scrolls with its page.
      return across && (width > 640 || (box.y >= 0 && Math.floor(box.y + box.height) <= 800));
    }).toBe(true);
    await note.getByRole("button", { name: "Close" }).click();
    await expect(note).toHaveCount(0);
    await viewer.getByRole("button", { name: "Convert · 57 cr" }).click();
    await expect.poll(() => backend.repairs).toEqual([{ quoteId: "quote-1", credits: 57, title: "Test Hymn" }]);
    await expect(panel(page)).toContainText("Converting your PDF…");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  });
}

test("Convert to done: progress, a reload, then the score and the chat model's message once", async ({ page }) => {
  const backend = await start(page, "done");
  await addPdf(page);
  await card(page).getByLabel("Song title").fill("My Hymn");
  await convertIt(page).click();
  await expect(card(page)).toContainText("My Hymn");
  await expect(card(page)).toContainText(`checking all ${BARS} bars, starting with the 10 bars in doubt. About 5 min left.`);
  await expect(card(page).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "40");
  expect(backend.repairs[0].title).toBe("My Hymn");
  await page.reload();
  await expect(card(page)).toContainText("Converting your PDF");
  await expect(panel(page)).toContainText("Converting your PDF…");
  backend.finish();
  await expect(chat(page)).toContainText("Converted · 57 cr");
  await expect(chat(page).getByText("Your score is ready.")).toHaveCount(1);
  await expect(chat(page).getByText("Added hymn.pdf")).toHaveCount(1);
  await expect(panel(page)).toHaveCount(0);
  await expect(page.getByTestId("score-preview")).toContainText("Converted from PDF");
  await expect(page.getByTestId("sing-all-button")).toBeEnabled();
});

async function converted(page: Page, testId: string, feedback: Json | null) {
  const backend = await start(page, testId);
  await addPdf(page);
  await convertIt(page).click();
  await expect(card(page).getByRole("progressbar")).toBeVisible();
  backend.finish();
  backend.record = { ...backend.record, feedback, followUp: backend.history[backend.history.length - 1] };
  await expect(chat(page).getByText("Your score is ready.")).toBeVisible();
  return backend;
}

const later = (days: number) => new Date(Date.now() + days * 86_400_000).toISOString();

test("a converted score can be rated: the form after the message, the claim, and what is sent", async ({ page }) => {
  const backend = await converted(page, "rate", { credits: 15, until: later(30), rating: null });
  const form = page.getByTestId("pdf-feedback");
  await expect(form.getByRole("heading")).toHaveText("How do you rate the conversion?");
  await expect(form).toContainText(/Tell us your score and feedback\. Any rating gives you 15 credits back, until .+\./);
  const [message, box] = [await chat(page).getByText("Your score is ready.").boundingBox(), await form.boundingBox()];
  expect(box!.y).toBeGreaterThan(message!.y);
  const submit = form.getByRole("button", { name: "Submit to claim 15 cr" });
  const slider = form.getByRole("slider", { name: "Accuracy" });
  await expect(submit).toBeDisabled();
  await expect(slider).toHaveAttribute("aria-valuetext", "Not rated yet");
  await slider.focus();
  await page.keyboard.press("End");
  await expect(slider).toHaveAttribute("aria-valuetext", "100 out of 100");
  for (let n = 0; n < 8; n += 1) await page.keyboard.press("ArrowLeft");
  await expect(form.locator(".pdf-rating-value")).toHaveText("92 / 100");
  const text = '<img src=x onerror="window.hacked=1"> two slurs missing';
  await form.getByRole("textbox").fill(text);
  await expect(form).toContainText(`${text.length} / 1,000`);
  // Closed, it stays closed after a reload. Opened again, it keeps the offer.
  await form.getByRole("button", { name: "Close", exact: true }).click();
  await page.getByRole("button", { name: "Rate to claim 15 cr" }).click();
  await expect(form.getByRole("textbox")).toHaveValue(text);
  await expect(slider).toHaveValue("92");
  await form.getByRole("button", { name: "Close feedback" }).click();
  await page.reload();
  await page.getByRole("button", { name: "Rate to claim 15 cr" }).click();
  // Without an answer, nothing typed is lost.
  await slider.fill("0");
  await form.getByRole("textbox").fill(text);
  backend.ratingAnswer = 503;
  await submit.click();
  await expect(form.getByRole("alert")).toHaveText("Couldn't send your feedback. Please try again.");
  backend.ratingAnswer = 0;
  await submit.click();
  await expect(form).toHaveCount(0);
  await expect(chat(page)).toContainText("Thanks! 15 cr added");
  await expect(chat(page)).toContainText("You rated 0 / 100");
  expect(backend.ratings).toHaveLength(2);
  expect(backend.ratings[1]).toEqual({ rating: 0, comment: text, claim: true, appVersion: expect.any(String) });
  await page.reload();
  await expect(chat(page)).toContainText("You rated 0 / 100");
  expect(await page.evaluate(() => (window as unknown as Json).hacked)).toBeUndefined();
});

test("a click on the middle rates 50, and the text stops at 1,000 characters", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await converted(page, "rate-phone", { credits: 15, until: later(30), rating: null });
  const form = page.getByTestId("pdf-feedback");
  await form.getByRole("slider").click();
  await expect(form.locator(".pdf-rating-value")).toHaveText("50 / 100");
  await form.getByRole("textbox").pressSequentially("a");
  await form.getByRole("textbox").evaluate((box: HTMLTextAreaElement) => box.setSelectionRange(1, 1));
  await page.evaluate(() => document.execCommand("insertText", false, "b".repeat(1200)));
  await expect(form).toContainText("1000 / 1,000");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

test("a claim that reaches the server too late says so, and is sent without credits only after a second Submit", async ({ page }) => {
  const backend = await converted(page, "rate-ends", { credits: 15, until: later(1), rating: null });
  const form = page.getByTestId("pdf-feedback");
  await form.getByRole("slider").fill("70");
  await form.getByRole("textbox").fill("Two slurs missing");
  await expect(form.getByRole("button", { name: "Submit to claim 15 cr" })).toBeEnabled();
  backend.ratingAnswer = 409; // the claim reaches the server after the deadline, whatever this device's clock says
  await form.getByRole("button", { name: "Submit to claim 15 cr" }).click();
  await expect(form.getByRole("alert")).toHaveText("The time to claim credits is over. You can still send your rating.");
  await expect(form.getByRole("slider")).toHaveValue("70");
  await expect(form.getByRole("textbox")).toHaveValue("Two slurs missing");
  await expect(form).toContainText("Tell us your score and feedback. It helps us improve.");
  backend.ratingAnswer = 0;
  backend.record = { ...backend.record, feedback: { credits: 0, until: null, rating: null } };
  await form.getByRole("button", { name: "Submit", exact: true }).click();
  await expect(chat(page)).toContainText("Thanks for your feedback");
  expect(backend.ratings.map(({ rating, comment, claim }) => [rating, comment, claim])).toEqual([
    [70, "Two slurs missing", true], [70, "Two slurs missing", false],
  ]);
});

test("no form when the server offers none", async ({ page }) => {
  await converted(page, "rate-none", null);
  await expect(chat(page)).toContainText("Converted · 57 cr");
  await expect(page.getByTestId("pdf-feedback")).toHaveCount(0);
});

for (const known of [false, true]) {
  test(`a repair that ends while its Song is loading shows the score, ${known ? "seen ending from another Song" : "on a fresh page"}`, async ({ page }) => {
    const backend = await start(page, `ends-loading-${known}`);
    await addPdf(page);
    await convertIt(page).click();
    await expect(card(page)).toContainText("Converting your PDF");
    if (known) {
      backend.newSession = "song-other";
      await page.getByTestId("new-song").click();
      await expect(page.getByTestId("pdf-pill")).toHaveText("PDF to score · In progress");
    }
    // The Song is read while the repair still runs, and answers after it has ended.
    let ended = false;
    await page.route(`**/songs/${SONG}/workspace`, async (route) => {
      if (ended) return route.fallback();
      ended = true;
      const running = JSON.parse(JSON.stringify(backend.workspace()));
      const seen = known ? page.waitForResponse((r) => new URL(r.url()).pathname === `/pdf-imports/${IMPORT}`) : null;
      backend.finish();
      await seen;
      return route.fulfill({ json: running });
    });
    if (known) await page.getByTestId("pdf-pill").click();
    else await page.reload();
    await expect(page.getByTestId("score-preview")).toContainText("Converted from PDF");
    await expect(chat(page).getByText("Your score is ready.")).toHaveCount(1);
    await expect(page.getByTestId("sing-all-button")).toBeEnabled();
  });
}

test("a round that ends while its Song is loading shows what happened", async ({ page }) => {
  const backend = await start(page, "round-ends-loading");
  await addPdf(page);
  await convertIt(page).click();
  await expect(card(page)).toContainText("Converting your PDF");
  let reads = 0;
  await page.route(`**/songs/${SONG}/workspace`, async (route) => {
    reads += 1;
    if (reads > 1) return route.fallback();
    const running = JSON.parse(JSON.stringify(backend.workspace()));
    backend.record = backend.choosing({ round: 2, chosenBars: backend.record!.chosenBars, repair: backend.record!.repair,
      canContinue: false, lastRound: { round: 1, fixed: false, reason: "budget", charged: 0, chargedSoFar: 0, itemsLeft: 3 } });
    backend.says("I ran out of budget before I could fix anything.");
    backend.entry("round_ended", 2);
    return route.fulfill({ json: running });
  });
  await page.reload();
  await expect(chat(page).getByText("I ran out of budget before I could fix anything.")).toHaveCount(1);
  await expect(card(page)).toBeVisible();
  await page.waitForTimeout(1000);
  expect(reads).toBe(2); // read again once, not over and over
});

test("an import cancelled while its Song is loading stays cancelled when an older answer arrives late", async ({ page }) => {
  const backend = await start(page, "cancelled-loading");
  await addPdf(page);
  await expect(convertIt(page)).toBeVisible();
  // The first read of the import still says "choosing". Another tab then cancels it, and that answer comes back first.
  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  let reads = 0;
  await page.route(`**/pdf-imports/${IMPORT}`, async (route) => {
    reads += 1;
    if (reads > 1) return route.fallback();
    const older = JSON.parse(JSON.stringify(backend.record));
    backend.record = { ...backend.record, status: "cancelled" };
    backend.entry("cancelled", 1);
    await held;
    return route.fulfill({ json: older });
  });
  let songReads = 0;
  page.on("request", (r) => { if (new URL(r.url()).pathname === `/songs/${SONG}/workspace`) songReads += 1; });
  await page.reload();
  await expect(chat(page)).toContainText("Cancelled.");
  await expect(card(page)).toHaveCount(0);
  const before = songReads;
  const late = page.waitForResponse(async (r) =>
    new URL(r.url()).pathname === `/pdf-imports/${IMPORT}` && (await r.json()).status === "choosing");
  release();
  await late;
  await page.waitForTimeout(1000); // whatever the late answer would change has changed by now
  await expect(chat(page)).toContainText("Cancelled.");
  await expect(chat(page)).not.toContainText("Tick the pages you want");
  await expect(card(page)).toHaveCount(0);
  await expect(panel(page)).toHaveCount(0);
  expect(songReads).toBe(before);
});

test("while it works, the agent's notes are in the card and its last checked score is in the panel", async ({ page }) => {
  const backend = await start(page, "live");
  await addPdf(page);
  await panel(page).getByRole("checkbox", { name: "Page 2", exact: true }).uncheck({ force: true });
  await convertIt(page).click();
  // Nothing yet: the chosen pages of the PDF, and no notes.
  await expect(panel(page)).toContainText("Your score so far will show here once the first changes are in.");
  await expect(panel(page).locator(".pdf-working-page")).toHaveCount(2);
  await expect(panel(page).locator(".pdf-scan")).toHaveCount(2);
  const notes = card(page).getByTestId("pdf-notes");
  await expect(notes).toHaveCount(0);

  const at = (seconds: number) => new Date(Date.parse(backend.record!.repair!.startedAt) + seconds * 1000).toISOString();
  const works = (said: number, version: number | null) => {
    backend.record = { ...backend.record, repair: { ...backend.record!.repair,
      notes: Array.from({ length: said }, (_, i) => ({ at: at(i * 10), text: `Note ${i + 1}.` })),
      liveScore: version && { version, at: new Date(Date.now() - 125_000 + version).toISOString() } } };
  };
  works(1, null);
  await expect(notes).toHaveText("Note 1.");
  await expect(notes.getByRole("button")).toHaveCount(0);
  works(12, 1);
  await expect(notes).toHaveText("Note 12.");
  // Opened: every earlier note in order, four lines of them in sight, the newest at the bottom.
  const more = notes.getByRole("button", { name: "Earlier progress notes" });
  await more.click();
  const log = notes.getByRole("list", { name: "Earlier notes" });
  await expect(log.getByRole("listitem")).toHaveCount(11);
  await expect(log).toBeInViewport({ ratio: 1 });
  await expect(log.getByRole("listitem").nth(6)).toHaveText("1:00Note 7.");
  const seen = () => log.evaluate((box) => {
    const { top, bottom } = box.getBoundingClientRect();
    return [...box.children].filter((li) => li.getBoundingClientRect().top >= top - 1 && li.getBoundingClientRect().bottom <= bottom + 1)
      .map((li) => li.querySelector("span")!.textContent);
  });
  expect(await seen()).toEqual(["Note 8.", "Note 9.", "Note 10.", "Note 11."]);
  const live = panel(page).getByTestId("pdf-live-score");
  await expect(live).toContainText("Your score so far Work in progress · updated 2 min ago");
  await expect(live.locator("canvas")).toHaveCount(1);
  // One that can't be loaded leaves the last one up; the next one replaces it.
  works(13, 2);
  await expect.poll(seen).toEqual(["Note 9.", "Note 10.", "Note 11.", "Note 12."]);
  // Scrolled up, it stays where the user is reading.
  await log.evaluate((box) => { box.scrollTop = 0; });
  await expect.poll(() => backend.liveReads).toEqual(["1", "2"]);
  await expect(live.locator(".pdf-working-page")).toHaveCount(1);
  await expect(live.locator(".pdf-working-page .pdf-scan")).toHaveCount(1); // the scan line goes on over it
  works(14, 3);
  await expect(live.locator(".pdf-working-page")).toHaveCount(3);
  await expect(notes.locator("p")).toHaveText("Note 14.");
  expect(await seen()).toEqual(["Note 1.", "Note 2.", "Note 3.", "Note 4."]);
  await more.click();
  await expect(log).toHaveCount(0);
  await page.reload();
  await expect(live.locator(".pdf-working-page")).toHaveCount(3);
  await expect(notes).toHaveText("Note 14.");

  await card(page).getByRole("button", { name: "Stop" }).click();
  await card(page).getByRole("alertdialog").getByRole("button", { name: "Stop" }).click();
  await expect(chat(page)).toContainText("Stopped. Nothing was charged.");
  await expect(panel(page)).toHaveCount(0);
  await expect(notes).toHaveCount(0);
});

/** Count the chime's first note (an audio library starts others). */
async function countChimes(page: Page) {
  await page.addInitScript(() => {
    const counter = window as unknown as { chimes: number };
    counter.chimes = 0;
    const play = OscillatorNode.prototype.start;
    OscillatorNode.prototype.start = function (...when) {
      if (this.frequency.value === 880) counter.chimes += 1;
      return play.apply(this, when);
    };
  });
  return () => page.evaluate(() => (window as unknown as { chimes: number }).chimes);
}

const jobRow = { id: SONG, title: "Test Hymn", last_active_at: "2026-01-01T00:00:00Z", created_at: "2026-01-01T00:00:00Z",
  track_count: 0, status: "idle", shared: false };

test("from another Song, a repair's state is at the top and in My songs, and it chimes when it ends", async ({ page }) => {
  const chimes = await countChimes(page);
  const backend = await start(page, "marks");
  backend.songs = [jobRow];
  const pill = page.getByTestId("pdf-pill");
  const job = page.getByTestId("song-job");
  const mySongs = async (text: string | null) => {
    await page.getByTestId("my-songs").click();
    await expect(page.getByTestId("song-row")).toHaveCount(1);
    if (text === null) await expect(job).toHaveCount(0);
    else await expect(job).toHaveText(text);
  };
  const close = () => page.getByRole("button", { name: "Close My songs" }).click();
  await addPdf(page);
  await convertIt(page).click();
  await expect(card(page)).toContainText("Converting your PDF");
  await expect(pill).toHaveCount(0); // its own Song shows the card

  backend.newSession = "song-other";
  await page.getByTestId("new-song").click();
  await expect(pill).toHaveText("PDF to score · In progress");
  await page.reload();
  await expect(pill).toHaveText("PDF to score · In progress");
  await mySongs("PDF to score · In progress");
  const remove = page.getByTestId("song-row").getByRole("button", { name: "Delete" });
  await expect(remove).toBeDisabled();
  await page.mouse.click(10, 400); // the page has been used, so it may play sound
  await page.getByTestId("my-songs").click();
  backend.finish();
  await expect(job).toHaveText("PDF to score · Done"); // while the list is open
  await expect(remove).toBeEnabled();
  await expect.poll(chimes).toBe(1);
  await close();
  await expect(pill).toHaveText("PDF to score · Done");
  await page.reload();
  await pill.click();
  await expect(chat(page)).toContainText("Your score is ready.");
  await expect(pill).toHaveCount(0);
  await mySongs(null);
});

test("a repair that ran out says Failed from another Song, until its Song is deleted", async ({ page }) => {
  const backend = await start(page, "marks-failed");
  backend.songs = [jobRow];
  await addPdf(page);
  await convertIt(page).click();
  await expect(card(page)).toContainText("Converting your PDF");
  backend.newSession = "song-other";
  await page.getByTestId("new-song").click();
  const pill = page.getByTestId("pdf-pill");
  await expect(pill).toHaveText("PDF to score · In progress");
  backend.record = backend.choosing({ round: 2, repair: backend.record!.repair,
    lastRound: { round: 1, fixed: false, reason: "budget", charged: 0, chargedSoFar: 0, itemsLeft: 3 } });
  await expect(pill).toHaveText("PDF to score · Failed");
  await page.getByTestId("my-songs").click();
  await expect(page.getByTestId("song-job")).toHaveText("PDF to score · Failed");
  await page.getByTestId("song-row").getByRole("button", { name: "Delete" }).click();
  await page.getByTestId("song-row").getByRole("button", { name: "Delete" }).click();
  await expect(pill).toHaveCount(0);
  await page.reload();
  await expect(page.getByTestId("my-songs")).toBeVisible();
  await page.waitForTimeout(500);
  await expect(pill).toHaveCount(0);
});

test("a repair that ends while the tab is in the background chimes once, also from another Song", async ({ page }) => {
  const chimes = await countChimes(page);
  // The page is marked hidden by hand.
  const setHidden = (hidden: boolean) => page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
  const backend = await start(page, "chime");
  const startRepair = async () => {
    await addPdf(page);
    await convertIt(page).click();
    await expect(card(page)).toContainText("You can close this page. Your score will be here when you come back.");
  };

  // Its Song on screen.
  await startRepair();
  let title = await page.title();
  await setHidden(true);
  backend.finish();
  await expect(chat(page)).toContainText("Converted · 57 cr");
  await expect.poll(() => page.title()).toBe(`● ${title}`);
  await expect.poll(chimes).toBe(1);
  await setHidden(false);
  await expect.poll(() => page.title()).toBe(title);

  // Another Song on screen: it chimes, and the Song on screen stays as it is.
  await page.getByTestId("new-song").click();
  await expect(page.getByText("Drop a PDF or MusicXML file here to begin.")).toBeVisible();
  backend.importId = `${IMPORT}-2`; // each PDF is an import of its own
  backend.record = null;
  backend.history.length = 0;
  backend.scored = false;
  await startRepair();
  await page.getByTestId("new-song").click();
  await expect(page.getByText("Drop a PDF or MusicXML file here to begin.")).toBeVisible();
  title = await page.title();
  await setHidden(true);
  backend.finish();
  await expect.poll(() => page.title()).toBe(`● ${title}`);
  await expect.poll(chimes).toBe(2);
  await setHidden(false);
  await expect(page.getByText("Drop a PDF or MusicXML file here to begin.")).toBeVisible();

  // In sight, there is no chime.
  backend.importId = `${IMPORT}-3`;
  backend.record = null;
  backend.history.length = 0;
  backend.scored = false;
  await startRepair();
  backend.finish();
  await expect(chat(page)).toContainText("Converted · 57 cr");
  await page.waitForTimeout(500);
  expect(await chimes()).toBe(2);
  expect(await page.title()).not.toContain("●");
});

test("Stop asks first; nothing is charged and the studio is empty again", async ({ page }) => {
  await start(page, "stop");
  await addPdf(page);
  await convertIt(page).click();
  await card(page).getByRole("button", { name: "Stop" }).click();
  await expect(card(page)).toContainText("Stop converting? Nothing will be charged.");
  await card(page).getByRole("alertdialog").getByRole("button", { name: "Stop" }).click();
  await expect(chat(page)).toContainText("Stopped. Nothing was charged.");
  await expect(panel(page)).toHaveCount(0);
});

test("out of budget: round 2 shows the score so far, the spots left and the lower price", async ({ page }) => {
  const backend = await start(page, "round2");
  await addPdf(page);
  await convertIt(page).click();
  await expect(panel(page)).toContainText("Converting your PDF…");
  const lastRound = { round: 1, fixed: true, charged: 60, chargedSoFar: 60, itemsLeft: 3 };
  backend.says("I ran out of budget before I could finish your score.");
  backend.record = backend.choosing({
    round: 2, chosenBars: [[1, 20]], scoreSoFar: { round: 1 }, lastRound,
    questions: [
      circle("a", "agent", [], [], { need: "check", what: "The final check of every bar.", why: "The budget ran out." }),
      circle("b", "agent", [3, 4], [RIGHT], { need: "check", what: "The piano's slurs.", why: "Not reached." }),
      circle("c", "agent", [2], [LEFT], { need: "fix", what: "The left hand's last chord.", why: "Not reached." }),
    ],
  });
  backend.entry("round_ended", 2);
  await expect(card(page)).toContainText("Not finished yet");
  await expect(card(page)).toContainText("Round 1 converted part of the score · 60 cr charged");
  await expect(card(page)).toContainText("3 spots are left. I've circled them on the pages.");
  await expect(chat(page)).toContainText("Round 1 · partly converted · 60 cr");
  await expect(cell(page, "Bars to fix")).toHaveText("1");
  await expect(cell(page, "Spots to check")).toHaveText("3");
  await expect(convertIt(page)).toHaveText("Convert · 17 cr");
  await expect(card(page)).toContainText("15 credits, plus 1 for every 3 bars to fix or spots to check.");
  expect(backend.quotes[backend.quotes.length - 1]).toEqual({});
  expect(backend.soFarReads).toBe(1);
  await expect(panel(page).getByRole("checkbox").first()).toBeDisabled();
  await expect(panel(page).getByRole("button", { name: "Select all" })).toHaveCount(0);
  await expect(pages(page).first()).toContainText("3 spots left");

  await panel(page).getByRole("button", { name: "Open page 1" }).click();
  await page.getByRole("button", { name: "Bars 3–4, Piano, upper staff: not checked yet" }).first().click();
  const note = page.getByRole("dialog", { name: "Bars 3–4, Piano, upper staff: not checked yet" });
  await expect(note).toContainText("The piano's slurs.");
  await expect(note).toContainText("Not reached.");
  await page.keyboard.press("Escape");
  await page.keyboard.press("Escape");

  const downloading = page.waitForEvent("download");
  await card(page).getByRole("button", { name: "Download the score so far" }).click();
  expect((await downloading).suggestedFilename()).toBe("Test Hymn (not finished).musicxml");

  await convertIt(page).click();
  await card(page).getByRole("button", { name: "Stop" }).click();
  await expect(card(page)).toContainText("Stop this round? Nothing will be charged for it");
  await card(page).getByRole("alertdialog").getByRole("button", { name: "Stop" }).click();
  await expect(convertIt(page)).toHaveText("Convert · 17 cr");

  await card(page).getByRole("button", { name: "Cancel", exact: true }).click();
  const dialog = page.getByRole("alertdialog", { name: "Cancel this PDF import?" });
  await expect(dialog).toContainText("Download it first if you want to keep it.");
  await dialog.getByRole("button", { name: "Keep it" }).click();
  await expect(dialog).toHaveCount(0);
  await card(page).getByRole("button", { name: "Cancel", exact: true }).click();
  await dialog.getByRole("button", { name: "Cancel import" }).click();
  await expect(chat(page)).toContainText("Cancelled.");
});

test("round 2 after nothing was fixed: the PDF again, with the chosen pages locked", async ({ page }) => {
  const backend = await start(page, "nothing-fixed");
  await addPdf(page);
  await expect(convertIt(page)).toBeEnabled();
  const [first] = await pageBars(page);
  await panel(page).getByRole("button", { name: "Select none" }).click();
  await panel(page).getByRole("checkbox", { name: "Page 1", exact: true }).check({ force: true });
  await convertIt(page).click();
  await expect(panel(page)).toContainText("Converting your PDF…");
  backend.record = backend.choosing({
    round: 2, chosenBars: [first], lastRound: { round: 1, fixed: false, charged: 0, chargedSoFar: 0, itemsLeft: 6 },
  });
  backend.entry("round_ended", 2);
  await expect(card(page)).toContainText("Round 1 made no progress, so nothing was charged.");
  await expect(chat(page)).toContainText("Round 1 · no progress · not charged");
  await expect(card(page).getByRole("button", { name: "Download the score so far" })).toHaveCount(0);
  await expect(cell(page, "Pages")).toHaveText("1");
  expect(backend.soFarReads).toBe(0);
});

test("a round nothing can carry on from: the reason and the download, without a price or Convert", async ({ page }) => {
  const backend = await start(page, "no-resume");
  await addPdf(page);
  await convertIt(page).click();
  await expect(panel(page)).toContainText("Converting your PDF…");
  const quotes = backend.quotes.length;
  backend.says("I ran out of time before I could finish your score.");
  backend.record = backend.choosing({
    round: 2, chosenBars: [[1, 20]], scoreSoFar: { round: 1 }, canContinue: false,
    lastRound: { round: 1, fixed: true, reason: "time", charged: 60, chargedSoFar: 60, itemsLeft: 1 },
    questions: [circle("c", "agent", [2], [LEFT], { need: "fix", what: "The left hand's last chord.", why: "Not reached." })],
  });
  backend.entry("round_ended", 2);
  await expect(card(page)).toContainText("I ran out of time before I finished.");
  await expect(card(page)).toContainText("1 spot is left. I've circled it on the pages.");
  await expect(pages(page).first()).toContainText("1 spot left");
  await expect(convertIt(page)).toHaveCount(0);
  await expect(card(page)).not.toContainText("Total");
  await panel(page).getByRole("button", { name: "Open page 1" }).click();
  await expect(page.getByRole("button", { name: /^Convert/ })).toHaveCount(0);
  await page.keyboard.press("Escape");
  const downloading = page.waitForEvent("download");
  await card(page).getByRole("button", { name: "Download the score so far" }).click();
  expect((await downloading).suggestedFilename()).toBe("Test Hymn (not finished).musicxml");
  expect(backend.quotes).toHaveLength(quotes);
  await card(page).getByRole("button", { name: "Cancel", exact: true }).click();
  const dialog = page.getByRole("alertdialog", { name: "Cancel this PDF import?" });
  await dialog.getByRole("button", { name: "Cancel import" }).click();
  await expect(chat(page)).toContainText("Cancelled.");
});

test("a crash in round 1: the chat model explains, and the card under it tries again", async ({ page }) => {
  const backend = await start(page, "crash");
  await addPdf(page);
  await convertIt(page).click();
  await expect(panel(page)).toContainText("Converting your PDF…");
  backend.says("The conversion stopped unexpectedly, and you weren't charged. Press Convert to try again.");
  backend.record = backend.choosing({ error: { code: "job_failed" }, chosenBars: null });
  backend.entry("failed", 1);
  await expect(card(page)).toContainText("Something went wrong while converting your PDF. Nothing was charged for this round.");
  await expect(card(page)).toHaveCount(1);
  const said = await chat(page).getByText("The conversion stopped unexpectedly").boundingBox();
  expect((await card(page).boundingBox())!.y).toBeGreaterThan(said!.y);
  await convertIt(page).click();
  await expect(card(page)).toContainText("Converting your PDF");
  expect(backend.repairs).toHaveLength(2);
});

test("Replace: the old score is out of play while the import is open, and back after Cancel", async ({ page }) => {
  const backend = await start(page, "replace", { existingScore: true });
  await page.goto(`/app/song/${SONG}`);
  await expect(page.getByTestId("sing-all-button")).toBeEnabled();
  await addPdf(page);
  await chooseReplace(page);
  await expect(convertIt(page)).toBeEnabled();
  expect(backend.creates[0]).toContain('name="replace"');
  await expect(page.locator(".score-header")).toBeHidden();
  await expect(page.getByTestId("sing-all-button")).toBeDisabled();
  await card(page).getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(chat(page)).toContainText("Cancelled.");
  await expect(page.locator(".score-header")).toBeVisible();
  await expect(page.getByTestId("score-preview").locator("svg").first()).toBeVisible();
  await expect(page.getByTestId("sing-all-button")).toBeEnabled();
});

test("no score can be added while a PDF is converted, but one can while its pages are chosen", async ({ page }) => {
  const backend = await start(page, "busy", { existingScore: true });
  await page.goto(`/app/song/${SONG}`);
  await expect(page.getByTestId("sing-all-button")).toBeEnabled();
  await addPdf(page);
  await chooseReplace(page);
  await expect(convertIt(page)).toBeEnabled();
  await expect(page.getByTestId("score-upload-input")).toBeEnabled();
  await convertIt(page).click();
  await expect(card(page)).toContainText("Converting your PDF");
  await expectUploadBlocked(page);
  expect(backend.creates).toHaveLength(1);
});

test("New song from an open Song reads the PDF into a Song of its own", async ({ page }) => {
  const backend = await start(page, "new-song", { existingScore: true });
  await page.goto(`/app/song/${SONG}`);
  await expect(page.getByTestId("sing-all-button")).toBeEnabled();
  await addPdf(page);
  await page.getByRole("dialog", { name: "New song or replace?" }).getByRole("button", { name: /^New song/ }).click();
  await expect(convertIt(page)).toBeEnabled();
  expect(backend.creates).toHaveLength(1);
  expect(backend.creates[0]).not.toContain('name="replace"');
});

test("too few credits: Top up opens the paywall", async ({ page }) => {
  await start(page, "topup", { balance: 10 });
  await addPdf(page);
  await expect(card(page)).toContainText("You have 10 cr · 57 needed");
  await card(page).getByRole("button", { name: "Top up" }).click();
  const paywall = page.locator(".billing-modal-overlay");
  await expect(paywall).toBeVisible();
  await expect(paywall.getByRole("heading", { name: "You need more credits" })).toBeVisible();
  // The Free plan can buy a Credit Pack.
  await expect(paywall.getByText("You can buy up to 5 more active packs")).toBeVisible();
  await expect(paywall.getByText("Includes Sing All while you have pack credits")).toBeVisible();
  await expect(paywall.getByRole("button", { name: "Buy Credit Pack" })).toBeVisible();
});

test("no paid plan and no pack credits: Upgrade to convert opens the plans, on the card and on a page", async ({ page }) => {
  const backend = await start(page, "upgrade", { balance: 8 });
  backend.unlocked = false;
  await addPdf(page);
  await expect(card(page)).toContainText("You have 8 cr · 57 needed");
  await expect(card(page).getByRole("button", { name: "Top up" })).toHaveCount(0);
  await card(page).getByRole("button", { name: "Upgrade to convert" }).click();
  const paywall = page.locator(".billing-modal-overlay");
  await expect(paywall.getByRole("heading", { name: "Upgrade your studio" })).toBeVisible();
  await expect(paywall.getByRole("button", { name: "Buy Credit Pack" })).toBeVisible();
  await paywall.getByRole("button", { name: /close/i }).first().click();
  await expect(paywall).toHaveCount(0);

  // On a narrow screen an open page has its own button.
  await page.setViewportSize({ width: 800, height: 800 });
  await page.getByRole("button", { name: "Open page 1" }).click();
  await expect(page.locator(".pdf-viewer").getByRole("button", { name: "Upgrade to convert" })).toBeVisible();
  expect(backend.repairs).toHaveLength(0);
});

test("a changed quote is read again, and never charged silently", async ({ page }) => {
  const backend = await start(page, "requote");
  await addPdf(page);
  await expect(convertIt(page)).toHaveText("Convert · 57 cr");
  backend.price = 25;
  backend.repairAnswer = { status: 409, body: { code: "quote_changed" } };
  await convertIt(page).click();
  await expect(convertIt(page)).toHaveText("Convert · 62 cr");
  await expect(card(page)).toHaveCount(1);
  expect(backend.repairs).toHaveLength(1);
});

const REFUSED: Record<string, string> = {
  pdf_scanned: "I couldn't find sheet music in this PDF. I can't read scans or photos. Try another PDF, or upload a MusicXML file instead.",
  pdf_unreadable: "I couldn't read the music in this PDF.",
  pdf_encrypted: "This PDF is password-protected.",
  pdf_too_many_pages: "This PDF has more than 40 pages.",
};
test("a refused PDF says why, and offers MusicXML", async ({ page }) => {
  const backend = await start(page, "refused");
  for (const [code, text] of Object.entries(REFUSED)) {
    backend.history = [];
    backend.record = backend.choosing({ status: "refused", draft: null, questions: [], error: { code } });
    await page.goto("/app");
    await addPdf(page);
    await expect(chat(page)).toContainText(text);
    await expect(chat(page).getByRole("button", { name: "Upload a MusicXML file instead" })).toBeVisible();
    await expect(panel(page)).toHaveCount(0);
  }
});

const REJECTED: [number, string, string][] = [
  [400, "not_pdf", "That file isn't a PDF."],
  [413, "pdf_too_large", "This PDF is over 20 MB."],
  [409, "song_busy", "Something is still running in this song."],
  [503, "reader_unavailable", "I couldn't open PDFs just now."],
];
test("a PDF that can't be read says why under it", async ({ page }) => {
  const backend = await start(page, "rejected");
  for (const [status, code, text] of REJECTED) {
    backend.createAnswer = { status, body: { code } };
    await addPdf(page);
    await expect(chat(page)).toContainText(text);
    await expect(panel(page)).toHaveCount(0);
  }
  // A chat message moves on from it.
  await page.getByTestId("chat-input").fill("hello");
  await page.getByTestId("send-message").click();
  await expect(chat(page)).toContainText("Hello!");
  await expect(chat(page)).not.toContainText("I couldn't open PDFs just now.");
});

test("an expired import says so when the tab is looked at again", async ({ page }) => {
  const backend = await start(page, "expired");
  await addPdf(page);
  await expect(convertIt(page)).toBeEnabled();
  backend.record = { ...backend.record, status: "expired" };
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(chat(page)).toContainText("This PDF import has expired. Add the PDF again to continue.");
  await expect(panel(page)).toHaveCount(0);
});

test("a Convert the server refuses keeps the card, and says what to do", async ({ page }) => {
  const backend = await start(page, "fix-refused");
  await addPdf(page);
  await card(page).getByLabel("Song title").fill(" ");
  await convertIt(page).click();
  await expect(card(page)).toContainText("Give the score a title.");
  expect(backend.repairs).toHaveLength(0);
  await card(page).getByLabel("Song title").fill("My Hymn");

  backend.repairAnswer = { status: 409, body: { code: "repair_active" } };
  await convertIt(page).click();
  await expect(card(page)).toContainText("You already have a PDF being converted. You can convert this one when it's done.");

  // An old quote is asked for again; a balance that fell turns the button into Top up.
  let quoted = backend.quotes.length;
  backend.repairAnswer = { status: 409, body: { code: "quote_expired" } };
  await convertIt(page).click();
  await expect.poll(() => backend.quotes.length).toBe(quoted + 1);
  await expect(convertIt(page)).toBeEnabled();
  quoted = backend.quotes.length;
  backend.balance = 5;
  backend.repairAnswer = { status: 402, body: { code: "insufficient_credits" } };
  await convertIt(page).click();
  await expect(card(page).getByRole("button", { name: "Top up" })).toBeVisible();
  expect(backend.quotes.length).toBe(quoted + 1);

  // So does a plan or a pack that ended: the button becomes Upgrade to convert.
  backend.balance = 120;
  await page.reload();
  await expect(convertIt(page)).toBeEnabled();
  backend.unlocked = false;
  backend.repairAnswer = { status: 402, body: { code: "free_plan" } };
  await convertIt(page).click();
  await expect(card(page).getByRole("button", { name: "Upgrade to convert" })).toBeVisible();
  backend.unlocked = true;

  // The PDF is gone: the import's own state says so.
  backend.balance = 120;
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  backend.record = { ...backend.record, status: "expired" };
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(chat(page)).toContainText("This PDF import has expired. Add the PDF again to continue.");
});
