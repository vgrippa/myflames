// Shared clipboard copy path and control-character sanitizer. Kept in a leaf
// module with no top-level side effects so the entry chunk stays within its
// bundle-split budget while every caller shares one sanitizer.
import { clientCommandNote, withoutClientCommandNote } from "./sqlPasteSafety";
import { currentParameterHideEpoch, registerCopyNoticeCleanup } from "./uiPreferences";

const CLIPBOARD_CONTROLS = /[\0-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/g;

export type CopyResult = { ok: boolean; text: string; removed: number; note: string };

/** Replace terminal, separator and bidi control characters with spaces before
 * text reaches the clipboard. Keeps TAB and LF; turns only CRLF into LF;
 * replaces lone CR, other C0 controls, DEL, C1 (U+0080-U+009F), Unicode
 * line/paragraph separators (U+2028-U+2029) and bidi controls/marks
 * (U+061C, U+200E, U+200F, U+202A-U+202E, U+2066-U+2069) with one ASCII space
 * each so adjacent tokens cannot merge and line comments, TSV rows and JSON
 * strings keep their boundaries. Immediately after --, non-ASCII controls
 * become _ instead: a space would create a SQL line comment where the UTF-8
 * client did not see one. Counts every replaced character in removed. */
export function sanitizeClipboardText(text: string): { text: string; removed: number } {
  const normalized = String(text ?? "").replace(/\r\n/g, "\n");
  let removed = 0;
  const clean = normalized.replace(CLIPBOARD_CONTROLS, (ch: string, offset: number) => {
    removed += 1;
    // Replacements cannot end in a hyphen, so the two preceding input
    // characters are also the output suffix whenever it ends in --.
    return ch.charCodeAt(0) >= 0x80 && normalized[offset - 1] === "-" && normalized[offset - 2] === "-" ? "_" : " ";
  });
  return { text: clean, removed };
}

/** Count replacements and optionally append the already-computed note once.
 * Legacy caller notes are replaced by the central clipboard status, ensuring
 * callers that have not opted into warnings also receive the same notice. */
export function copyFeedback(base: string, removed: number, note = ""): string {
  const plain = withoutClientCommandNote(base);
  const s = plain.trim();
  let feedback = removed > 0
    ? `${s ? (/[.!?]$/.test(s) ? s : `${s}.`) : "Copied."} Removed ${removed} control character${removed === 1 ? "" : "s"}.`
    : plain;
  if (note) {
    feedback = feedback.trim();
    feedback = `${feedback ? (/[.!?]$/.test(feedback) ? feedback : `${feedback}.`) : "Copied."}${note}`;
  }
  return feedback;
}

/** The selection-copy listener for sandboxed srcdoc frames (plan fallback,
 * Library comparisons, lessons). A frame has an opaque origin and CSP
 * script-src 'unsafe-inline', so it cannot import this module; the components
 * inline this one string instead. Its sanitize mirrors sanitizeClipboardText
 * exactly, including the offset-aware underscore rule after --. */
export const FRAME_COPY_SANITIZER_SCRIPT = `<script>(function(){
  var CONTROLS=/[\\0-\\x08\\x0b-\\x1f\\x7f-\\x9f\\u061c\\u200e\\u200f\\u2028-\\u202e\\u2066-\\u2069]/g;
  function sanitize(text){
    var s=String(text==null?"":text).replace(/\\r\\n/g,"\\n");
    return s.replace(CONTROLS,function(ch,offset){
      return ch.charCodeAt(0)>=0x80&&s.charAt(offset-1)==="-"&&s.charAt(offset-2)==="-"?"_":" ";
    });
  }
  function isPasswordInput(node){
    return typeof HTMLInputElement!=="undefined"&&node instanceof HTMLInputElement&&node.type==="password";
  }
  function isTextField(node){
    return (typeof HTMLTextAreaElement!=="undefined"&&node instanceof HTMLTextAreaElement)||
      (typeof HTMLInputElement!=="undefined"&&node instanceof HTMLInputElement);
  }
  function readFieldSelection(field){
    if(isPasswordInput(field)) return null;
    var start=null,end=null;
    try{start=field.selectionStart;end=field.selectionEnd;}catch(_){return null;}
    return typeof start==="number"&&typeof end==="number"&&end>start?field.value.slice(start,end):null;
  }
  function selectedText(event){
    var target=event.target||null;
    if(isPasswordInput(target)) return null;
    if(isTextField(target)){
      var fieldText=readFieldSelection(target);
      if(fieldText!==null) return fieldText;
    }
    var sel=typeof window!=="undefined"&&window.getSelection?window.getSelection():null;
    if(sel&&!sel.isCollapsed) return sel.toString();
    var active=typeof document!=="undefined"?document.activeElement:null;
    if(isPasswordInput(active)) return null;
    if(isTextField(active)) return readFieldSelection(active);
    return null;
  }
  document.addEventListener("copy",function(event){
    if(!event||event.defaultPrevented||!event.clipboardData) return;
    var raw=selectedText(event);
    if(!raw) return;
    var clean=sanitize(raw);
    if(clean===raw) return;
    event.clipboardData.setData("text/plain",clean);
    event.preventDefault();
  });
})();</script>`;

/** Inject the frame copy sanitizer into a srcdoc document, before </head> or
 * </body> when present so the listener is registered as early as possible. */
export function withFrameCopySanitizer(html: string): string {
  if (/<\/head\s*>/i.test(html)) return html.replace(/<\/head\s*>/i, (end) => FRAME_COPY_SANITIZER_SCRIPT + end);
  if (/<\/body\s*>/i.test(html)) return html.replace(/<\/body\s*>/i, (end) => FRAME_COPY_SANITIZER_SCRIPT + end);
  return html + FRAME_COPY_SANITIZER_SCRIPT;
}

let copyNotice: HTMLDivElement | null = null;
let noticeTimer: ReturnType<typeof setTimeout> | undefined;

export function clearCopyNotice(): void {
  if (noticeTimer !== undefined) clearTimeout(noticeTimer);
  noticeTimer = undefined;
  copyNotice?.remove();
  copyNotice = null;
}

/** The topmost open dialog when one is open (the last in document order owns
 * the top layer), else the document body. A modal sheet would hide and silence
 * a notice appended to document.body. */
function noticeHost(): HTMLElement {
  const dialogs = typeof document.querySelectorAll === "function"
    ? document.querySelectorAll<HTMLElement>("dialog[open]")
    : [];
  return (dialogs.length ? dialogs[dialogs.length - 1] : document.body) as HTMLElement;
}

/** One shared status reaches every copy caller, including the boolean helper.
 * Text content is used because copied text and command names are untrusted.
 * While a modal dialog is open (showModal makes the rest of the page inert),
 * the notice mounts inside the topmost open dialog so it stays visible and
 * stays in the accessibility tree; otherwise it mounts in the page. */
function showCopyNotice(message: string): void {
  if (typeof document === "undefined" || !document.body) return;
  try {
    registerCopyNoticeCleanup(clearCopyNotice);
    clearCopyNotice();
    const notice = document.createElement("div");
    notice.id = "myflames-copy-notice";
    notice.className = "table-copy-toast";
    notice.setAttribute("role", "status");
    notice.setAttribute("aria-live", "polite");
    notice.setAttribute("aria-atomic", "true");
    // Reuse the workspace toast's theme; allow time to read a longer note
    // and keep it above the caller's short confirmation at the window foot.
    notice.style.cssText = "bottom:64px;width:max-content;max-width:min(70ch,calc(100vw - 32px));white-space:normal;animation:none;z-index:2147483647";
    noticeHost().appendChild(notice);
    notice.textContent = message;
    copyNotice = notice;
    noticeTimer = setTimeout(() => {
      notice.remove();
      if (copyNotice === notice) copyNotice = null;
      noticeTimer = undefined;
    }, 12000);
  } catch {
    // A status failure must not turn an already successful copy into failure.
  }
}

let copySanitizerInstalled = false;
let fallbackCopyInProgress = false;

function isInsideCodeMirror(node: unknown): boolean {
  if (!node || typeof Element === "undefined") return false;
  const el = node instanceof Element ? node : (node as Node).parentElement;
  return !!el?.closest?.(".cm-editor, .cm-content");
}

function isPasswordInput(node: unknown): boolean {
  return typeof HTMLInputElement !== "undefined" && node instanceof HTMLInputElement && node.type === "password";
}

function isTextField(node: unknown): node is HTMLInputElement | HTMLTextAreaElement {
  return (
    (typeof HTMLTextAreaElement !== "undefined" && node instanceof HTMLTextAreaElement) ||
    (typeof HTMLInputElement !== "undefined" && node instanceof HTMLInputElement)
  );
}

function readFieldSelection(field: HTMLInputElement | HTMLTextAreaElement): string | null {
  if (isPasswordInput(field)) return null;
  let start: number | null = null;
  let end: number | null = null;
  try {
    start = field.selectionStart;
    end = field.selectionEnd;
  } catch {
    return null;
  }
  return typeof start === "number" && typeof end === "number" && end > start
    ? field.value.slice(start, end)
    : null;
}

function selectedCopyText(event: ClipboardEvent): string | null {
  const target = event.target ?? null;
  if (isPasswordInput(target)) return null;
  if (isTextField(target)) {
    const fieldText = readFieldSelection(target);
    if (fieldText !== null) return fieldText;
  }
  const sel = typeof window !== "undefined" ? window.getSelection?.() : null;
  if (sel && !sel.isCollapsed) {
    // A page selection can end inside the editor without belonging to it.
    // Leave an editor-owned selection alone; sanitize cross-boundary ranges.
    if (isInsideCodeMirror(sel.anchorNode) && isInsideCodeMirror(sel.focusNode)) return null;
    return sel.toString();
  }
  if (isInsideCodeMirror(target)) return null;
  const active = typeof document !== "undefined" ? document.activeElement : null;
  if (isInsideCodeMirror(active) || isPasswordInput(active)) return null;
  if (isTextField(active)) return readFieldSelection(active);
  return null;
}

const SECRET_COPY_ATTR = "data-secret-copy";
const SECRET_COPY_SELECTOR = `[${SECRET_COPY_ATTR}]`;
const TRANSIENT_COPY_SELECTOR = ".context-menu, .popover, [popover]";

function closestSecret(node: Node | null): Element | null {
  if (!node || typeof Element === "undefined") return null;
  const el = node instanceof Element ? node : node.parentElement;
  return el?.closest?.(SECRET_COPY_SELECTOR) || null;
}

function isSingleSecretRange(range: Range, secretEl: Element): boolean {
  if (secretEl.contains(range.commonAncestorContainer)) return true;
  // Selecting the exact single cell or field holding only this revealed secret stays allowed.
  const cell = secretEl.closest("td, dd");
  if (!cell || !cell.contains(range.commonAncestorContainer)) return false;
  const trimmed = (range.cloneContents().textContent || "").trim();
  const secretText = (secretEl.textContent || "").trim();
  return !!trimmed && trimmed === secretText;
}

function fragmentText(frag: DocumentFragment, inTable: boolean): string {
  if (typeof document === "undefined" || !document.body) return frag.textContent || "";
  const host = document.createElement("div");
  host.style.cssText = "position:fixed;left:-99999px;top:0;opacity:0;white-space:pre-wrap;pointer-events:none";
  if (inTable) {
    const tag = frag.firstElementChild?.tagName;
    if (tag === "TD" || tag === "TH") {
      const table = document.createElement("table");
      const tr = document.createElement("tr");
      tr.appendChild(frag);
      table.appendChild(tr);
      host.appendChild(table);
    } else if (tag === "TR") {
      const table = document.createElement("table");
      const tbody = document.createElement("tbody");
      tbody.appendChild(frag);
      table.appendChild(tbody);
      host.appendChild(table);
    } else if (tag === "TBODY" || tag === "THEAD" || tag === "TFOOT") {
      const table = document.createElement("table");
      table.appendChild(frag);
      host.appendChild(table);
    } else {
      host.appendChild(frag);
    }
  } else {
    host.appendChild(frag);
  }
  document.body.appendChild(host);
  try {
    return host.innerText;
  } finally {
    host.remove();
  }
}

/** Redact revealed secret cells during any multi-cell, row, table or select-all copy,
 * while keeping explicit single-value selections intact while shown on screen. */
function bulkRedactedSelection(sel: Selection): string | null {
  if (typeof document === "undefined" || sel.isCollapsed || sel.rangeCount === 0) return null;
  const allSecrets = [...document.querySelectorAll(SECRET_COPY_SELECTOR)];
  const transient = [...document.querySelectorAll(TRANSIENT_COPY_SELECTOR)];
  const ranges: Range[] = [];
  let hasSecret = false;
  let hasTransient = false;
  for (let i = 0; i < sel.rangeCount; i++) {
    const r = sel.getRangeAt(i);
    ranges.push(r);
    if (allSecrets.some((el) => r.intersectsNode(el))) hasSecret = true;
    if (transient.some((el) => r.intersectsNode(el))) hasTransient = true;
  }
  if (!hasSecret) return null;
  if (hasSecret && !hasTransient && ranges.length === 1) {
    const r = ranges[0];
    const hit = allSecrets.filter((el) => r.intersectsNode(el));
    if (hit.length === 1 && isSingleSecretRange(r, hit[0])) return null;
  }
  const parts: string[] = [];
  for (const orig of ranges) {
    const r = orig.cloneRange();
    const startEl = r.startContainer instanceof Element ? r.startContainer : r.startContainer.parentElement;
    const endEl = r.endContainer instanceof Element ? r.endContainer : r.endContainer.parentElement;
    const startSecret = startEl?.closest(TRANSIENT_COPY_SELECTOR) || closestSecret(r.startContainer);
    if (startSecret) r.setStartBefore(startSecret);
    const endSecret = endEl?.closest(TRANSIENT_COPY_SELECTOR) || closestSecret(r.endContainer);
    if (endSecret) r.setEndAfter(endSecret);
    const frag = r.cloneContents();
    for (const el of [...frag.querySelectorAll(TRANSIENT_COPY_SELECTOR)]) el.remove();
    for (const el of [...frag.querySelectorAll(SECRET_COPY_SELECTOR)]) {
      el.replaceWith(document.createTextNode(el.getAttribute(SECRET_COPY_ATTR) || "[redacted]"));
    }
    const anc = r.commonAncestorContainer;
    const ancEl = anc instanceof Element ? anc : anc.parentElement;
    parts.push(fragmentText(frag, !!ancEl?.closest?.("table")));
  }
  return parts.join("\n");
}

/** Sanitize manual selection copies (Cmd+C / Ctrl+C / Edit > Copy) outside CodeMirror. */
export function handleSelectionCopy(event: ClipboardEvent): boolean {
  // The fallback textarea already contains sanitized text, and this helper
  // reports its result only after execCommand confirms that copying succeeded.
  if (fallbackCopyInProgress || event.defaultPrevented || !event.clipboardData) return false;
  const target = event.target ?? null;
  const fromField = !isPasswordInput(target) && isTextField(target) && readFieldSelection(target) !== null;
  const sel = typeof window !== "undefined" ? window.getSelection?.() : null;
  const inEditor = isInsideCodeMirror(target) || (!!sel && !sel.isCollapsed && isInsideCodeMirror(sel.anchorNode) && isInsideCodeMirror(sel.focusNode));
  const bulkRedacted = !fromField && !inEditor && sel ? bulkRedactedSelection(sel) : null;
  const raw = bulkRedacted !== null ? bulkRedacted : selectedCopyText(event);
  if (!raw && bulkRedacted === null) return false;
  const { text: clean, removed } = sanitizeClipboardText(raw ?? "");
  const note = clientCommandNote(clean);
  clearCopyNotice();
  if (bulkRedacted === null && clean === raw) {
    if (note) showCopyNotice(copyFeedback("Copied.", 0, note));
    return false;
  }
  event.clipboardData.setData("text/plain", clean);
  event.preventDefault();
  if (removed > 0 || note) showCopyNotice(copyFeedback("Copied.", removed, note));
  return true;
}

/** Register one document-level copy listener for selection copies outside CodeMirror. */
export function installCopySanitizer(): () => void {
  if (typeof document === "undefined") return () => {};
  if (!copySanitizerInstalled) {
    document.addEventListener("copy", handleSelectionCopy);
    copySanitizerInstalled = true;
  }
  return () => {
    if (!copySanitizerInstalled) return;
    copySanitizerInstalled = false;
    document.removeEventListener("copy", handleSelectionCopy);
  };
}

export async function copyToClipboardResult(text: string): Promise<CopyResult> {
  const hideEpoch = currentParameterHideEpoch();
  const cancelled = (): CopyResult => ({ ok: false, text: "", removed: 0, note: "" });
  const { text: clean, removed } = sanitizeClipboardText(text);
  // Compute against the actual clipboard bytes once, before either transport.
  const note = clientCommandNote(clean);
  const result = (ok: boolean): CopyResult => {
    // An already dispatched browser write cannot be recalled. Never publish
    // its text or feedback after hiding, or start the fallback transport.
    if (hideEpoch !== currentParameterHideEpoch()) return cancelled();
    clearCopyNotice();
    if (ok && note) showCopyNotice(copyFeedback("Copied.", removed, note));
    return { ok, text: clean, removed, note };
  };
  try {
    await navigator.clipboard.writeText(clean);
    return result(true);
  } catch {
    if (hideEpoch !== currentParameterHideEpoch()) return cancelled();
    let area: HTMLTextAreaElement | undefined;
    const prev = typeof document !== "undefined" && document.activeElement instanceof HTMLElement ? document.activeElement : null;
    try {
      area = document.createElement("textarea");
      area.value = clean;
      area.readOnly = true;
      area.style.cssText = "position:fixed;opacity:0";
      document.body.appendChild(area);
      area.select();
      fallbackCopyInProgress = true;
      return result(document.execCommand("copy"));
    } catch {
      return result(false);
    } finally {
      fallbackCopyInProgress = false;
      area?.remove();
      if (prev?.isConnected) prev.focus({ preventScroll: true });
    }
  }
}

export async function copyToClipboard(text: string): Promise<boolean> {
  return (await copyToClipboardResult(text)).ok;
}
