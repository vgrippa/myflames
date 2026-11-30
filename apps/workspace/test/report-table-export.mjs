import assert from 'node:assert/strict';
import { build } from 'esbuild';
const bundle = async (entryPoints) => {
  const built = await build({ entryPoints, bundle: true, write: false, format: 'esm', platform: 'node', loader: { '.css': 'empty' } });
  return import('data:text/javascript;base64,' + Buffer.from(built.outputFiles[0].text).toString('base64'));
};
const { csvCell, csvReport, htmlReport } = await bundle(['src/reportTableExport.ts']);
// Formula guard: everything a spreadsheet would evaluate is prefixed with an
// apostrophe. Plain numbers (-5, -1.5e3) stay unchanged. A leading + reads as
// a formula entry, so +7 follows +1 and keeps the guard.
for (const formula of ['=CMD()', '=1+1', ' =1+1', '+1', '+7', '@SUM(A1)', '-cmd', '\t=1', '\r=1', '  =1', '\n=1', '=1', ' -cmd'])
  assert.ok(csvCell(formula).startsWith('"\''), formula);
for (const plain of ['-5', '-1.5e3', '-1', ' -5', '-0.5', '-1.']) assert.equal(csvCell(plain), `"${plain}"`, plain);
assert.equal(csvCell('a,"b"\nc'), '"a,""b""\nc"');
const columns = [{ label: 'Table', value: r => r.name }, { label: 'Rows', value: r => r.n }];
const rows = Array.from({ length: 251 }, (_, n) => ({ name: n === 250 ? '<script>evil()</script>数据库' : `t${n}`, n }));
const csv = csvReport(columns, rows);
assert.ok(csv.startsWith('\uFEFF"Table","Rows"\r\n'));
assert.ok(csv.includes('数据库","250"'));
const html = htmlReport('<img src=x onerror=evil()>', 'Database <test>', columns, rows);
assert.equal((html.match(/<tr>/g) || []).length, 252);
assert.ok(html.includes('&lt;script&gt;evil()&lt;/script&gt;数据库'));
assert.ok(!html.includes('<script>'));
assert.ok(!html.includes('<img'));
assert.ok(html.includes('table-header-group'));
assert.ok(html.includes("default-src 'none'"));
// The Error log CSV export shares the rule (escapeCsv quotes only when needed).
const { escapeCsv } = await bundle(['src/ErrorLog.tsx']);
for (const formula of ['=1+1', ' =1+1', '@SUM(1)', '+1', '+7', '-cmd', '\t=1', '\rcell', '\ncell'])
  assert.ok(escapeCsv(formula).includes("'" + formula), formula);
for (const plain of ['-5', '-1.5e3', '-1']) assert.equal(escapeCsv(plain), plain, plain);
assert.equal(escapeCsv('a,"b"\nc'), '"a,""b""\nc"');
assert.equal(escapeCsv('plain'), 'plain');
// The Query editor's TSV copies (row, column, table, Table data) guard too.
const { tsv } = await bundle(['src/ResultsPane.tsx']);
assert.equal(tsv([['=1+1', '-5']]), "'=1+1\t-5");
assert.equal(tsv([['-1.5e3']]), '-1.5e3');
assert.equal(tsv([['@SUM(1)']]), "'@SUM(1)");
assert.equal(tsv([['\t=1']]), '"\'\t=1"');
assert.equal(tsv([[null, 'a']]), '\ta');
// The editor's "Protect spreadsheet formulas" checkbox starts on and the TSV
// export (copy for Excel) follows it, the same as CSV.
import { readFileSync } from 'node:fs';
const pane = readFileSync('src/ResultsPane.tsx', 'utf8');
assert.ok(pane.includes('const [guard, setGuard] = useState(true);'), 'guard starts on');
assert.ok(pane.includes('format === "csv" || format === "tsv" ? { header: true, formula_guard: guard }'), 'TSV follows the checkbox');
console.log('Report export: formula guards (plain numbers unchanged), Error log CSV, editor TSV, quoting, HTML escaping, Unicode and all 251 rows passed.');
