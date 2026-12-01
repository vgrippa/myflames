import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import puppeteer from "puppeteer";

const workspace = fileURLToPath(new URL("../", import.meta.url));
const mermaidDist = path.join(workspace, "node_modules", "mermaid", "dist");
// The shipped build (npm run build): its Mermaid chunk carries the app's own
// aliases (the layout stub in vite.config.ts), so the cases run against what
// the Database diagram loads, not the upstream package (B27).
const builtAssets = path.join(workspace, "..", "..", "myflames", "ui_assets", "assets");
assert.ok(fs.existsSync(builtAssets), "Run npm run build first: the suite tests the built Mermaid chunk.");
const diagramChunk = fs.readdirSync(builtAssets).find(name => /^SchemaDiagram-[\w-]+\.js$/.test(name));
assert.ok(diagramChunk, "The built SchemaDiagram chunk is missing.");
const builtImport = fs.readFileSync(path.join(builtAssets, diagramChunk), "utf8")
  .match(/import\("\.\/(mermaid\.core-[\w-]+\.js)"\)\.then\(\w+=>\w+\.(\w+)\)/);
assert.ok(builtImport, "Could not find how the built Database diagram imports Mermaid.");
const [, builtChunk, builtExport] = builtImport;
const mermaidVersion = JSON.parse(fs.readFileSync(path.join(workspace, "node_modules", "mermaid", "package.json"), "utf8")).version;
// The app's Mermaid configuration (src/SchemaDiagram.tsx imports the same file).
const mermaidConfig = JSON.parse(fs.readFileSync(path.join(workspace, "src", "mermaid-config.json"), "utf8"));
assert.equal(mermaidConfig.securityLevel, "strict");
assert.equal(mermaidConfig.layout, "dagre");
assert.equal(mermaidConfig.look, "classic");
for (const key of ["layout", "look", "er", "elk", "grid", "layered", "theme", "themeVariables", "themeCSS", "fontFamily", "htmlLabels"])
  assert.ok(mermaidConfig.secure.includes(key), `secure must list ${key}`);
const root = fileURLToPath(new URL("../../../", import.meta.url));
const generated = spawnSync(process.env.PYTHON || "python3", [path.join(workspace, "test", "mermaid_export_cases.py")], {
  cwd: root, encoding: "utf8", maxBuffer: 16 * 1024 * 1024,
});
assert.equal(generated.status, 0, generated.stderr || "Could not generate Mermaid export cases");
const cases = JSON.parse(generated.stdout);
// Mermaid 12's own default secure keys must stay in the shared list.
const defaults = fs.readdirSync(path.join(mermaidDist, "chunks", "mermaid.core"))
  .filter(name => name.endsWith(".mjs"))
  .map(name => fs.readFileSync(path.join(mermaidDist, "chunks", "mermaid.core", name), "utf8").match(/"secure": \[([^\]]*)\]/))
  .find(Boolean);
assert.ok(defaults, "Could not find Mermaid's default secure keys");
for (const key of JSON.parse(`[${defaults[1]}]`)) assert.ok(mermaidConfig.secure.includes(key), `secure must keep Mermaid's default ${key}`);
const dollarLabels = spawnSync(process.env.PYTHON || "python3", ["-c", `
import json
from myflames import schema_diagram as d
model = d.import_sql('''CREATE TABLE \\u0060$$x$$\\u0060 (\\u0060$$column$$\\u0060 INT PRIMARY KEY);
  CREATE TABLE child(parent_id INT, CONSTRAINT \\u0060$$relationship$$\\u0060
  FOREIGN KEY(parent_id) REFERENCES \\u0060$$x$$\\u0060(\\u0060$$column$$\\u0060));''')
print(json.dumps(d.export_mermaid(model)))
`], { cwd: root, encoding: "utf8", maxBuffer: 16 * 1024 * 1024 });
assert.equal(dollarLabels.status, 0, dollarLabels.stderr || "Could not generate dollar-label export");
cases.push({ name: "dollar labels remain text", ...JSON.parse(dollarLabels.stdout),
  expectedText: ["$$x$$", "name: $$column$$", "$$relationship$$"] });

// Diagram text that asks for another layout or look must not get it.
const base = cases.find(item => item.name === "types and nullability").text;
const pinCases = [
  ["init directive", `%%{init: {"layout": "elk", "look": "neo"}}%%\n${base}`],
  ["init directive, er section", `%%{init: {"er": {"layout": "elk", "look": "neo"}, "theme": "dark", "themeCSS": "svg{display:none}"}}%%\n${base}`],
  ["front matter", `---\nconfig:\n  layout: elk\n  look: neo\n  htmlLabels: false\n  er:\n    layout: elk\n    look: neo\n---\n${base}`],
  ["front matter, grid", `---\nconfig:\n  layout: grid\n  look: handDrawn\n---\n${base}`],
];

// Serve the built app's assets from a fake origin so each chunk Mermaid loads
// is a request this test sees; a request to any other host is refused.
const origin = "http://mermaid.test";
const requested = [];
const refused = [];
const browser = await puppeteer.launch({ headless: "shell", args: ["--no-sandbox", "--disable-gpu"] });
let results = [];
let pinResults = [];
let controlChunks = [];
let controlDiffers = false;
try {
  const page = await browser.newPage();
  await page.setViewport({ width: 1200, height: 800 });
  await page.setRequestInterception(true);
  page.on("request", request => {
    const url = request.url();
    if (url === `${origin}/`) {
      return void request.respond({ status: 200, contentType: "text/html",
        // #root: the built Mermaid chunk shares the app entry chunk, which mounts there.
        body: '<!doctype html><html><body><div id="root" hidden></div><div id="preview"></div></body></html>' });
    }
    if (url.startsWith(`${origin}/assets/`)) {
      const file = path.join(builtAssets, decodeURIComponent(new URL(url).pathname).slice("/assets/".length));
      if (file.startsWith(builtAssets + path.sep) && fs.existsSync(file)) {
        requested.push(path.basename(file));
        return void request.respond({ status: 200, contentType: "text/javascript", body: fs.readFileSync(file) });
      }
    }
    if (url.startsWith(`${origin}/`)) {
      const file = path.join(mermaidDist, decodeURIComponent(new URL(url).pathname));
      if (file.startsWith(mermaidDist + path.sep) && fs.existsSync(file)) {
        requested.push(path.basename(file));
        return void request.respond({ status: 200, contentType: "text/javascript", body: fs.readFileSync(file) });
      }
    }
    // The app entry's own requests to this test origin (its API, fonts) are
    // answered empty; only a request to any other host is a refusal.
    if (url.startsWith(`${origin}/`))
      return void request.respond({ status: 404, contentType: "application/json", body: "{}" });
    refused.push(url);
    request.abort();
  });
  await page.goto(`${origin}/`);
  await page.evaluate(async (config, chunk, exportName) => {
    // Exactly as the built SchemaDiagram chunk loads it.
    // The chunk's export is the module namespace; the app reads .default.
    const namespace = (await import(`/assets/${chunk}`))[exportName];
    window.mermaid = namespace.default || namespace;
    window.mermaidConfig = config;
    window.mermaid.initialize({ ...config, theme: "default" });
  }, mermaidConfig, builtChunk, builtExport);
  for (const [index, item] of cases.entries()) {
    const result = await page.evaluate(async ({ text, index, expectedText, hostile }) => {
      const outcome = { parse: true, render: true, parseError: "", renderError: "" };
      try { await mermaid.parse(text); }
      catch (error) { outcome.parse = false; outcome.parseError = String(error?.message || error); }
      try {
        const rendered = await mermaid.render(`mermaid_export_${index}`, text);
        const preview = document.getElementById("preview");
        preview.innerHTML = rendered.svg;
        if (!preview.querySelector("svg")) throw new Error("Mermaid returned no SVG");
        if (expectedText) {
          for (const label of expectedText) {
            if (!preview.textContent.includes(label)) throw new Error(`Missing literal label: ${JSON.stringify(label)}`);
          }
          if (preview.querySelector(".katex, math")) throw new Error("Dollar labels rendered as KaTeX math");
        }
        if (hostile) {
          if (preview.querySelector("script, math, .katex, iframe, object, embed")) throw new Error("Hostile name produced active or math markup");
          for (const element of preview.querySelectorAll("*")) {
            for (const attribute of element.attributes) {
              if (/^on/i.test(attribute.name)) throw new Error(`Event handler attribute ${attribute.name}`);
              if (/^xmlns(:|$)/.test(attribute.name)) continue;
              if (/(?:https?:|javascript:|data:|\/\/example)/i.test(attribute.value))
                throw new Error(`External or script URL in ${element.localName}@${attribute.name}`);
            }
          }
          for (const style of preview.querySelectorAll("style"))
            if (/url\s*\(|@import/i.test(style.textContent)) throw new Error("Style loads a URL");
        }
        preview.textContent = "";
      } catch (error) { outcome.render = false; outcome.renderError = String(error?.message || error); }
      return outcome;
    }, { text: item.text, index, expectedText: item.expectedText, hostile: !!item.hostile });
    results.push({ name: item.name, ...result });
  }
  // The same diagram renders the same with and without text that asks for
  // ELK, grid, the neo or hand-drawn look, a theme or htmlLabels. Path data is
  // left out: the classic look's rough.js strokes are randomized per render;
  // the node positions, viewBox, classes and styles are compared.
  pinResults = await page.evaluate(async ({ base, pinCases }) => {
    const draw = async text => (await mermaid.render("mermaid_pin", text)).svg.replace(/ d="[^"]*"/g, "");
    const expected = await draw(base);
    if (expected !== await draw(base)) return [{ name: "repeatable baseline", same: false, error: "baseline differs between renders" }];
    const out = [];
    for (const [name, text] of pinCases) {
      try { out.push({ name, same: (await draw(text)) === expected, error: "" }); }
      catch (error) { out.push({ name, same: false, error: String(error?.message || error) }); }
    }
    return out;
  }, { base, pinCases });
  // Control: without the shared `secure` list the same directive does reach
  // the ELK layout, so the checks above can see a pin that stops working.
  const before = requested.length;
  controlDiffers = await page.evaluate(async ({ base, texts }) => {
    const { secure, ...unpinned } = window.mermaidConfig;
    mermaid.initialize({ ...unpinned, secure: secure.filter(key => !["layout", "look", "er"].includes(key)), theme: "default" });
    const draw = async source => (await mermaid.render("mermaid_control", source)).svg.replace(/ d="[^"]*"/g, "");
    // The built app stubs ELK (layout falls back to dagre), so any pinned
    // case that changes without the pin (a look, for example) proves the
    // checks above can see a pin that stops working.
    let plain;
    try { plain = await draw(base); } catch { return false; }
    for (const text of texts) {
      try { if ((await draw(text)) !== plain) return true; } catch { /* try the next case */ }
    }
    return false;
  }, { base, texts: pinCases.map(([, text]) => text) });
  controlChunks = requested.slice(before);
} finally {
  await browser.close();
}

const width = Math.max(...results.map(result => result.name.length), 4);
console.log(`${"Case".padEnd(width)}  Parse  Render`);
console.log(`${"-".repeat(width)}  -----  ------`);
for (const result of results) {
  console.log(`${result.name.padEnd(width)}  ${result.parse ? "ok" : "FAIL"}     ${result.render ? "ok" : "FAIL"}`);
  if (!result.parse) console.log(`  parse: ${result.parseError}`);
  if (!result.render) console.log(`  render: ${result.renderError}`);
}
for (const result of pinResults) console.log(`pinned layout and look, ${result.name}: ${result.same ? "ok" : `FAIL ${result.error}`}`);
const failed = results.filter(result => !result.parse || !result.render);
assert.deepEqual(failed, [], `${failed.length} Mermaid export cases failed`);
assert.deepEqual(pinResults.filter(result => !result.same), [], "Diagram text changed the pinned layout or look");

// Only the erDiagram and dagre code paths load: no ELK, grid, layered or C4
// chunk, and no KaTeX for $$ labels. No external URL was ever requested.
const chunk = name => requested.some(file => file.startsWith(`${name}-`));
const pinnedChunks = requested.slice(0, requested.length - controlChunks.length);
console.log(`chunks loaded: ${[...new Set(pinnedChunks.filter(file => !file.startsWith("chunk-")))].join(", ")}`);
assert.ok(chunk("erDiagram") && chunk("dagre"), "erDiagram and dagre chunks should load");
for (const name of ["elk", "grid", "render", "c4Diagram", "katex", "flowDiagram", "cose-bilkent", "swimlanes"])
  assert.ok(!pinnedChunks.some(file => file.startsWith(`${name}-`)), `Mermaid loaded the ${name} chunk`);
assert.deepEqual(refused, [], "Mermaid requested an external URL");
// The built app replaces ELK with its layout stub (vite.config.ts), so the
// unpinned control reaches the stub there rather than the ELK chunk.
console.log(`control chunks: ${controlChunks.join(", ")}`);
assert.ok(controlChunks.some(file => file.startsWith("elk-") || file.startsWith("mermaidLayoutStub-")),
          "Control: an unpinned directive should request the ELK layout (the stub in the built app)");
assert.ok(controlDiffers, "Control: an unpinned directive should change the rendered diagram");
console.log(`mermaid export: ${results.length} cases parse and render with Mermaid ${mermaidVersion}; ${pinResults.length} pinned-config cases keep dagre and classic`);
