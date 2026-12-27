import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

// Run the actual geometry and page picker with fixed OSMD boxes, without a browser.
function load(name, imports) {
  const src = readFileSync(new URL(`../src/components/pdfImport/${name}.ts`, import.meta.url), "utf8");
  const js = ts.transpileModule(src, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText;
  const exports = {};
  new Function("exports", "require", js)(exports, (key) => imports[key]);
  return exports;
}

const osmd = load("osmdPages", { "../../player/score": {} });
const { circleRects } = osmd;
const { pageViews } = load("pages", { "./osmdPages": osmd });

function drawing() {
  const sheet = { width: 100, height: 100, padX: 0, padY: 0, firstBar: 12, lastBar: 16 };
  const cells = {};
  const systemOf = {};
  for (let bar = 12; bar <= 16; bar++) {
    systemOf[bar] = 0;
    for (let staff = 1; staff <= 4; staff++) {
      cells[`${bar}:${staff}`] = { sheet: 0, x: 10 + (bar - 12) * 15, y: staff * 20, w: 15, h: 5 };
    }
  }
  return { sheets: [sheet], cells, systemOf, titleArea: { sheet: 0, x: 5, y: 2, w: 90, h: 10 } };
}

test("a lyric problem over two runs leaves bar 14 clear and counts four staff-bars", () => {
  const record = {
    draft: { parts: [{ partId: "P", staves: 4 }] },
    questions: [{ barIndexes: [16, 12, 15, 13, 13], staves: [{ partId: "P", staff: 4 }] }],
  };
  const [page] = pageViews(record, drawing());
  assert.equal(page.circled, 4);
  assert.deepEqual(page.marks[0].rects.map(({ x, w }) => [Math.round(x), Math.round(w)]), [[10, 30], [55, 30]]);
});

test("a whole system stays together, but missing staves, cells and system breaks split it", () => {
  const d = drawing();
  assert.equal(circleRects(d, [12, 13], [1, 2, 3]).length, 1);
  assert.equal(circleRects(d, [12, 13], [1, 3]).length, 2);
  delete d.cells["13:2"];
  assert.equal(circleRects(d, [12, 13, 14], [2]).length, 2);
  d.systemOf[14] = 1;
  assert.equal(circleRects(d, [13, 14], [1]).length, 2);
});

test("opening and later insertions use opposite bar edges, with title circles unchanged", () => {
  const d = drawing();
  const questions = [true, false].map((beforeBar) => ({ beforeBar, barIndexes: [12], staves: [] }));
  const [page] = pageViews({ questions }, d);
  assert.equal(page.circled, 2);
  assert.deepEqual(page.marks.map(({ rects: [r] }) => r.x + r.w / 2), [10, 25]);
  assert.deepEqual(circleRects(d, [], []), [d.titleArea]);
});
