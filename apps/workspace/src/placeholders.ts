// Turn a Performance Schema digest row into SQL the Query editor can capture.
//
// Pure functions, no DOM: test/placeholders.mjs runs them in Node. The
// Python side (myflames/discover.py: parameterize, digest_query) follows the
// same rules, and both run the shared cases in
// test/fixtures/digest-placeholders.json.
//
// Normalized digest text replaces every literal with `?` and collapses value
// lists: `(...)` (MariaDB and MySQL, e.g. `IN (...)`) and `?, ...` (MySQL
// sql/gen_lex_token.cc:351-369, MariaDB sql/gen_lex_token.cc:190-212).

/** Quoted text and comments, copied unchanged. */
const SKIP =
  /(\/\*[\s\S]*?(?:\*\/|$)|--(?=\s|$)[^\r\n]*|#[^\r\n]*|'(?:''|\\[\s\S]|[^'\\])*'?|"(?:""|\\[\s\S]|[^"\\])*"?|`(?:``|[^`])*`?)/
    .source;
/** Skipped spans, then collapsed lists, then a lone `?`. */
const TOKEN = new RegExp(
  `${SKIP}|(\\(\\s*\\.\\.\\.\\s*\\)|\\?\\s*,\\s*\\.\\.\\.)|(\\?)`,
  "g",
);
/**
 * Names the lexer reads as a function only when "(" follows with no space
 * (SYM_FN in MySQL sql/lex.h:847-882; sql_functions[] in MariaDB
 * sql/lex.h). Digest text prints "COUNT ( * )", which is a syntax error.
 */
const FUNCTION_ONLY = [
  "ADDDATE", "BIT_AND", "BIT_OR", "BIT_XOR", "CAST", "COUNT", "CUME_DIST",
  "CURDATE", "CURTIME", "DATE_ADD", "DATE_SUB", "DENSE_RANK", "EXTRACT",
  "FIRST_VALUE", "GROUP_CONCAT", "JSON_ARRAYAGG", "JSON_DUALITY_OBJECT",
  "JSON_OBJECTAGG", "LAG", "LEAD", "MAX", "MEDIAN", "MID", "MIN", "NOW",
  "NTH_VALUE", "NTILE", "PERCENT_RANK", "PERCENTILE_CONT", "PERCENTILE_DISC",
  "POSITION", "RANK", "SESSION_USER", "STD", "STDDEV", "STDDEV_POP",
  "STDDEV_SAMP", "ST_COLLECT", "SUBDATE", "SUBSTR", "SUBSTRING", "SUM",
  "SYSDATE", "SYSTEM_USER", "TRIM", "TRIM_ORACLE", "VARIANCE", "VAR_POP",
  "VAR_SAMP",
];
const FUNCTION_SPACE = new RegExp(
  `${SKIP}|(?<![\\w.$@\`])(${FUNCTION_ONLY.join("|")})\\s+\\(`,
  "gi",
);

/**
 * Drop the space digest text puts between a built-in function name and its
 * "(" (`COUNT ( * )` becomes `COUNT( * )`), outside quotes and comments.
 */
export function joinFunctionCalls(sql: string) {
  return (sql || "").replace(
    FUNCTION_SPACE,
    (whole, skip?: string, name?: string) =>
      skip !== undefined ? whole : `${name}(`,
  );
}

export type Parameterized = {
  /** The SQL with `:p1`, `:p2`, … in place of each placeholder. */
  sql: string;
  /** Parameter names in order of appearance. */
  names: string[];
  /** The names that stand for a collapsed list of values. */
  lists: string[];
};

/** Replace each `?` outside quotes, backticks and comments with `:pN`. */
export function parameterize(text: string): Parameterized {
  const names: string[] = [];
  const lists: string[] = [];
  const sql = (text || "").replace(
    TOKEN,
    (whole, skip?: string, list?: string) => {
      if (skip !== undefined) return whole;
      const name = `p${names.length + 1}`;
      names.push(name);
      if (list === undefined) return `:${name}`;
      lists.push(name);
      return list.startsWith("(") ? `(:${name})` : `:${name}`;
    },
  );
  return { sql, names, lists };
}

const NAMED = new RegExp(`${SKIP}|:(p\\d+)\\b`, "g");

/** The `:pN` names outside quotes, backticks and comments, in order. */
function namedParameters(sql: string) {
  const names: string[] = [];
  sql.replace(NAMED, (whole, skip?: string, name?: string) => {
    if (skip === undefined && name && !names.includes(name)) names.push(name);
    return whole;
  });
  return names;
}

/** `{"p1": null, …}`: the parameters JSON a new tab starts with. */
export function skeleton(names: string[]) {
  if (!names.length) return "{}";
  return `{\n${names.map((n) => `  ${JSON.stringify(n)}: null`).join(",\n")}\n}`;
}

/** The fields of a `top-1.0` statement that decide what runs. */
export type DigestRow = {
  analysis_sql?: string | null;
  digest: string | null;
  digest_text: string | null;
  schema: string | null;
  sample_text: string | null;
  sample_truncated: boolean;
  /** True when the server replaced a credential in the sample with [redacted]. */
  sample_redacted?: boolean;
};

/** Said when text that holds [redacted] opens in the Query editor. */
export const REDACTED_SQL_NOTICE = "Credentials in it were replaced by [redacted].";

/**
 * Whether SQL text holds a redaction. The server's flag wins when given; the
 * browser never compares redacted text with raw text, it only looks for the
 * marker the server wrote.
 */
export function isRedactedSql(text: string | null | undefined, flag?: boolean | null) {
  if (typeof flag === "boolean") return flag;
  return /\[redacted\]/.test(text || "");
}

/**
 * Why a statement needs values before it can run, or null when it runs as
 * recorded. `normalized`: the server keeps no sample statement (MariaDB);
 * `truncated`: the MySQL sample was cut off; `placeholders`: the sample has
 * `?` markers (a prepared statement); `redacted`: the sample held a hidden
 * value, so the normalized text is used; `missing`: no text at all.
 */
export type FillReason = "normalized" | "truncated" | "placeholders" | "redacted" | "missing";

export type DigestQuery = Parameterized & {
  /** The recorded text the SQL was built from. */
  text: string;
  fromSample: boolean;
  reason: FillReason | null;
};

/**
 * The sample text unless missing or cut off; otherwise the digest text with
 * built-in function calls rejoined.
 */
export function digestQuery(row: DigestRow): DigestQuery {
  const recorded = row.sample_text || "";
  const redacted = isRedactedSql(recorded, row.sample_redacted);
  const sample = recorded && !row.sample_truncated && !redacted ? recorded : "";
  const text = sample || row.digest_text || "";
  const p = parameterize(row.analysis_sql || text);
  // A projection the server built from normalized text already names its
  // parameters (:p2): they still need values.
  if (redacted && row.analysis_sql && !p.names.length) p.names.push(...namedParameters(row.analysis_sql));
  if (!sample) p.sql = joinFunctionCalls(p.sql);
  let reason: FillReason | null = null;
  if (!text.trim()) reason = "missing";
  else if (p.names.length)
    reason = sample ? "placeholders" : redacted && recorded ? "redacted" : recorded ? "truncated" : "normalized";
  return { ...p, sql: p.sql.trim(), text, fromSample: !!sample, reason };
}

/**
 * What opening a statement row does for one action. `load_redacted`: the
 * SQL holds [redacted] (a hidden value, or a statement the server omitted),
 * so it loads with REDACTED_SQL_NOTICE and nothing runs, Explain included;
 * `refused`: capture refuses it, so it loads as recorded; `warning`: Run
 * analysis asks first; `fill`: it waits for parameter values; `open`,
 * `explain` and `run` do what the action names.
 */
export type DigestOpenMode = "load_redacted" | "refused" | "warning" | "fill" | "open" | "explain" | "run";

export type DigestOpenPlan = {
  mode: DigestOpenMode;
  q: DigestQuery;
  /** The SQL the new tab holds. */
  sql: string;
  /** Why capture refuses the statement, for actions other than Explain. */
  refused: string;
  redactedSql: boolean;
};

export function planDigestOpen(
  row: DigestRow & { capture_problem?: string | null; analysis_warning?: string | null },
  action: string,
): DigestOpenPlan {
  const refused = action === "explain" ? "" : row.capture_problem || "";
  const q = digestQuery(row);
  const sql = refused ? q.text.trim() : q.sql;
  // Only the marker the server wrote decides: SQL that holds it never runs.
  const redactedSql = isRedactedSql(sql);
  const mode: DigestOpenMode = redactedSql ? "load_redacted"
    : refused ? "refused"
    : row.analysis_warning && action !== "explain" ? "warning"
    : q.names.length ? "fill"
    : action === "open" ? "open" : action === "explain" ? "explain" : "run";
  return { mode, q, sql, refused, redactedSql };
}

/** The first 12 hex characters of a digest. */
export function shortDigest(digest: string | null | undefined) {
  return (digest || "").slice(0, 12);
}

const IDENT = "(`(?:``|[^`])+`|[A-Za-z0-9_$]+)";
const FROM = new RegExp(`\\bFROM\\s+${IDENT}(?:\\s*\\.\\s*${IDENT})?`, "i");

/** The first table after FROM, without quotes, or "". */
export function firstTable(text: string) {
  const masked = (text || "").replace(TOKEN, (whole, skip?: string) =>
    skip !== undefined && !skip.startsWith("`") ? " " : whole,
  );
  const match = FROM.exec(masked);
  if (!match) return "";
  const name = match[2] || match[1];
  return name.startsWith("`") ? name.slice(1, -1).replace(/``/g, "`") : name;
}

/** Tab and plan name for a ranked digest row: "Top #3 · orders". */
export function digestName(rank: number, row: DigestRow) {
  const table = firstTable(row.sample_text || row.digest_text || "");
  const what = table || row.schema || "";
  return what ? `Top #${rank} · ${what}` : `Top #${rank}`;
}

/** One sentence that tells the user which values to fill in. */
export function fillNotice(q: Pick<DigestQuery, "names" | "lists" | "reason">) {
  if (!q.names.length) return "";
  const why =
    q.reason === "redacted"
      ? "The recorded statement held a hidden value ([redacted]), so myflames uses the normalized text."
      : q.reason === "truncated"
      ? "The sample statement was cut off, so this is the normalized text."
      : q.reason === "placeholders"
        ? "The sample statement has ? markers."
        : "This server keeps only the normalized text.";
  const range =
    q.names.length === 1
      ? q.names[0]
      : q.names.length === 2
        ? `${q.names[0]} and ${q.names[1]}`
        : `${q.names[0]} to ${q.names[q.names.length - 1]}`;
  const lists = q.lists.length
    ? ` ${q.lists.join(", ")} ${q.lists.length === 1 ? "replaces" : "replace"} a collapsed list of values (such as IN (...)); give it a JSON list, such as [1, 2].`
    : "";
  return `${why} Fill in ${range} under Parameters with real values, then run Explain.${lists}`;
}
