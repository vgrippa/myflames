// Shell choices live in workspace.sqlite3 because the desktop renderer uses
// a fresh in-memory partition on each launch. No editor or lazy view imports.
import { useEffect, useState } from "react";
import { api } from "./api";
import type { ThemeId } from "./themes";

export const SIDEBAR_MIN = 208;
export const SIDEBAR_MAX = 320;
export const SIDEBAR_DEFAULT = 208;
export const clampSidebarWidth = (value: number) => Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, Math.round(value)));
export const INSPECTOR_MIN = 280;
export const INSPECTOR_MAX = 560;
export const INSPECTOR_DEFAULT = 340;
export type ExplainFormat = "table" | "tree" | "json";
export type UiPreferences = {
  theme: ThemeId;
  inspector_width: number;
  explain_format: ExplainFormat;
  files_show_hidden: boolean;
  hide_secret_parameter_values: boolean;
  files_transfers_open: boolean;
  sidebar_width: number;
  server_nav_collapsed: boolean;
  health_auto_production: number;
  health_auto_development: number;
  diagram_zoom_speed: number;
  /** Font ids from the fonts.ts registry (the store validates the same
   * allowlist); "system" is the stylesheet's own stack. */
  ui_font: string;
  ui_text_size: number;
  code_font: string;
  code_text_size: number;
  /** How the Cluster place offers Galera host commands: shown for the user to
   * run (default) or run over SSH after a typed review. */
  galera_host_commands: "show" | "ssh_after_review";
};
const defaults: UiPreferences = { theme: "system", inspector_width: INSPECTOR_DEFAULT, explain_format: "table", files_show_hidden: false, hide_secret_parameter_values: true, files_transfers_open: true, sidebar_width: SIDEBAR_DEFAULT, server_nav_collapsed: true, health_auto_production: -1, health_auto_development: -1, diagram_zoom_speed: 100, ui_font: "system", ui_text_size: 13, code_font: "system", code_text_size: 13, galera_host_commands: "show" };
// Read legacy browser development values once. The server's complete answer
// always wins, including its defaults. Never copy browser values to the store.
function legacyPreferences(): UiPreferences {
  const value = { ...defaults };
  if (typeof document === "undefined" || !document.documentElement) return value;
  value.theme = (document.documentElement.dataset.theme || "system") as ThemeId;
  try {
    value.server_nav_collapsed = localStorage.getItem("myflames.serverNavCollapsed") !== "false";
    const width = Number(localStorage.getItem("myflames.sidebarWidth"));
    if (Number.isInteger(width) && width >= SIDEBAR_MIN && width <= SIDEBAR_MAX) value.sidebar_width = width;
    const inspector = Number(localStorage.getItem("myflames.inspector.width"));
    if (Number.isInteger(inspector) && inspector >= INSPECTOR_MIN && inspector <= INSPECTOR_MAX) value.inspector_width = inspector;
    const format = localStorage.getItem("myflames.editor.explainFormat");
    if (format === "tree" || format === "json") value.explain_format = format;
    for (const [key, legacy] of [["files_show_hidden", "showHidden"], ["files_transfers_open", "transfersOpen"]] as const) {
      const flag = localStorage.getItem(`myflames.files.${legacy}`);
      if (flag !== null) value[key] = flag === "1";
    }
    for (const type of ["production", "development"] as const) {
      const auto = localStorage.getItem(`myflames.health.auto.${type}`);
      if (auto !== null && auto.trim() && [-1, 0, 10, 30, 60].includes(Number(auto))) value[`health_auto_${type}`] = Number(auto);
    }
  } catch { /* The injected theme and defaults work without browser storage. */ }
  return value;
}
let preferences = legacyPreferences();
// A pending hide survives reloads and is shared by windows on this origin.
const pendingHideKey = "myflames.parameterPrivacyPendingHide";
function storedPendingHide() {
  try { return localStorage.getItem(pendingHideKey) === "1"; } catch { return false; }
}
let hideIntent = storedPendingHide();
// Another window's acknowledgement cannot settle this window's own write.
let localHidePending = false;
let hideFailed = false;
export const PARAMETER_HIDE_PENDING_MESSAGE = "Hiding is not saved yet; try again when it is.";
let privacyWrites = 0;
let retryTimer: ReturnType<typeof setTimeout> | undefined;
let retryCount = 0;
function storePendingHide(value: boolean) {
  hideIntent = value;
  localHidePending = value;
  try {
    if (value) localStorage.setItem(pendingHideKey, "1");
    else localStorage.removeItem(pendingHideKey);
  } catch { /* The in-memory intent still protects this window. */ }
}
if (hideIntent) preferences.hide_secret_parameter_values = true;
let loading: Promise<UiPreferences> | null = null;
let writes = 0;
let queue: Promise<unknown> = Promise.resolve();
const listeners = new Set<(value: UiPreferences) => void>();
export function applySidebarWidth(width: number) {
  document.documentElement.style.setProperty("--sidebar-w", `${clampSidebarWidth(width)}px`);
}
function normalizePreferences(raw?: Partial<UiPreferences> | null): UiPreferences {
  const next = { ...defaults, ...(raw || {}) };
  // Fail closed: only an explicit boolean false from the server reveals secrets.
  next.hide_secret_parameter_values = raw?.hide_secret_parameter_values === false ? false : true;
  return next;
}
// A hide remains observable even if a later acknowledgement reveals again.
let parameterHideEpoch = 0;
export const currentParameterHideEpoch = () => parameterHideEpoch;
let clearCopyNotice: (() => void) | undefined;
/** A visible lazy clipboard notice registers its synchronous cleanup. */
export function registerCopyNoticeCleanup(cleanup: () => void) { clearCopyNotice = cleanup; }
function publish(next: UiPreferences) {
  if (hideIntent || storedPendingHide()) next = { ...next, hide_secret_parameter_values: true };
  if (next.hide_secret_parameter_values && !preferences.hide_secret_parameter_values) {
    ++parameterHideEpoch;
    clearCopyNotice?.();
  }
  preferences = next;
  applySidebarWidth(next.sidebar_width);
  listeners.forEach(listener => listener(next));
}
export const currentUiPreferences = () => preferences;
export const pendingParameterHide = () => hideIntent || storedPendingHide();
export function usePendingParameterHide() {
  const [pending, setPending] = useState(pendingParameterHide);
  useEffect(() => {
    const stop = subscribeUiPreferences(() => setPending(pendingParameterHide()));
    setPending(pendingParameterHide());
    return stop;
  }, []);
  return pending;
}
export function useFailedParameterHide() {
  const [failed, setFailed] = useState(hideFailed);
  useEffect(() => {
    const stop = subscribeUiPreferences(() => setFailed(hideFailed));
    setFailed(hideFailed);
    return stop;
  }, []);
  return failed;
}
function clearHideRetry() {
  hideFailed = false;
  retryCount = 0;
  if (retryTimer !== undefined) clearTimeout(retryTimer);
  retryTimer = undefined;
}
function scheduleHideRetry() {
  if (!hideIntent || retryTimer !== undefined) return;
  const delay = [1000, 5000, 30000][Math.min(retryCount++, 2)];
  retryTimer = setTimeout(() => { retryTimer = undefined; void retryParameterHide().catch(() => {}); }, delay);
}
export function retryParameterHide(): Promise<void> {
  if (!hideIntent && !storedPendingHide()) return Promise.resolve();
  return setUiPreference("hide_secret_parameter_values", true);
}
/** Open the shell's existing Settings page from a parameter view. */
export function openParameterPrivacySettings() {
  window.dispatchEvent(new CustomEvent("myflames-open-parameter-privacy"));
}
export function loadUiPreferences(): Promise<UiPreferences> {
  // Snapshot before a retry increments the counters: a concurrent read can
  // have captured the old server value even if its reply arrives after hiding.
  const before = writes;
  const privacyBefore = privacyWrites;
  if (pendingParameterHide()) {
    hideIntent = true;
    publish({ ...preferences, hide_secret_parameter_values: true });
    void retryParameterHide().catch(() => {});
  }
  if (!loading) {
    loading = api<{ preferences: UiPreferences }>("settings/ui", {}).then(reply => {
      if (writes === before) {
        const next = normalizePreferences(reply.preferences);
        if (privacyWrites !== privacyBefore) next.hide_secret_parameter_values = preferences.hide_secret_parameter_values;
        publish(next);
      }
      if (hideIntent && reply.preferences?.hide_secret_parameter_values === false) scheduleHideRetry();
      return preferences;
    }, error => {
      loading = null;
      publish({ ...preferences, hide_secret_parameter_values: true });
      throw error;
    });
  }
  return loading;
}
/** Let startup render while a slow read continues to publish through the listeners. */
export async function loadUiPreferencesWithin(timeoutMs = 1500): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try { await Promise.race([loadUiPreferences(), new Promise<void>(resolve => { timer = setTimeout(resolve, timeoutMs); })]); }
  finally { clearTimeout(timer); }
}
/** Serialize writes and publish privacy changes only for their own acknowledgement. */
export function setUiPreference<K extends keyof UiPreferences>(key: K, value: UiPreferences[K]): Promise<void> {
  const privacy = key === "hide_secret_parameter_values";
  const hide = privacy && value === true;
  // Read the current intent here, not a component's potentially stale state.
  // Refusal must not invalidate an in-flight hide or put false on the queue.
  if (privacy && !hide && pendingParameterHide()) {
    hideIntent = true;
    publish({ ...preferences, hide_secret_parameter_values: true });
    scheduleHideRetry();
    return Promise.reject(new Error(PARAMETER_HIDE_PENDING_MESSAGE));
  }
  const mine = ++writes;
  const privacyMine = privacy ? ++privacyWrites : privacyWrites;
  if (hide) {
    storePendingHide(true);
    publish({ ...preferences, hide_secret_parameter_values: true });
  } else if (!privacy) {
    publish({ ...preferences, [key]: value });
  }
  const sent = queue.then(() => api<{ preferences: UiPreferences }>("settings/ui", { set: { [key]: value } }));
  queue = sent.catch(() => undefined);
  // A piggybacked retry must follow the preference it accompanies so its
  // complete server reply contains that preference's new value.
  if (!privacy && pendingParameterHide()) void retryParameterHide().catch(() => {});
  return sent.then(reply => {
    const acknowledged = reply.preferences?.hide_secret_parameter_values;
    if (privacy && !hide && privacyMine !== privacyWrites && acknowledged === false
      && preferences.hide_secret_parameter_values && !pendingParameterHide()) {
      // A late reveal may have overwritten another window's acknowledged hide.
      // Keep hiding locally and repair the backend through the existing queue.
      storePendingHide(true);
      void retryParameterHide().catch(() => {});
    }
    if (privacy && privacyMine === privacyWrites) {
      if (hide && acknowledged === true) {
        storePendingHide(false);
        clearHideRetry();
      } else if (!hide && acknowledged === false && !hideIntent && !storedPendingHide()) {
        publish({ ...preferences, hide_secret_parameter_values: false });
      } else {
        if (hide || pendingParameterHide()) {
          hideIntent = true;
          hideFailed = true;
          scheduleHideRetry();
        }
        publish({ ...preferences, hide_secret_parameter_values: true });
        throw new Error("Parameter privacy was not acknowledged");
      }
    }
    if (hideIntent && acknowledged === false) scheduleHideRetry();
    if (mine === writes) {
      const next = normalizePreferences(reply.preferences);
      if (!privacy || privacyMine !== privacyWrites) next.hide_secret_parameter_values = preferences.hide_secret_parameter_values;
      publish(next);
      loading = Promise.resolve(preferences);
    } else if (privacy) publish({ ...preferences });
  }, error => {
    if (hide && privacyMine === privacyWrites && pendingParameterHide()) {
      hideFailed = true;
      scheduleHideRetry();
    }
    if (privacy) publish({ ...preferences, hide_secret_parameter_values: true });
    else if (mine === writes) {
      loading = null;
      void loadUiPreferences().catch(() => {});
    }
    throw error;
  });
}
export function subscribeUiPreferences(listener: (value: UiPreferences) => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export function useUiPreferences() {
  const [value, setValue] = useState(preferences);
  useEffect(() => {
    const stop = subscribeUiPreferences(setValue);
    setValue(preferences);
    void loadUiPreferences().catch(() => {});
    return stop;
  }, []);
  return value;
}

/** Drain writes queued before or during shutdown, without hanging on an offline backend. */
export async function flushUiPreferences(timeoutMs = 1500): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const drain = async () => {
    if (pendingParameterHide()) void retryParameterHide().catch(() => {});
    let pending;
    do { pending = queue; await pending; } while (pending !== queue);
  };
  try { await Promise.race([drain(), new Promise<void>(resolve => { timer = setTimeout(resolve, timeoutMs); })]); }
  finally { clearTimeout(timer); }
}
if (typeof window !== "undefined" && typeof window.addEventListener === "function") window.addEventListener("storage", event => {
  if (event.key !== pendingHideKey && event.key !== null) return;
  if (event.key === null) {
    // clear() is not an acknowledgement, even when storage has lost the key.
    if (hideIntent) {
      storePendingHide(true);
      scheduleHideRetry();
    }
    return;
  }
  if (event.newValue === "1") {
    ++privacyWrites;
    // The event may arrive after another window already acknowledged hiding.
    // Scrub the screen either way, but never recreate that cleared intent.
    if (storedPendingHide()) {
      hideIntent = true;
      scheduleHideRetry();
    }
    publish({ ...preferences, hide_secret_parameter_values: true });
  } else if (event.newValue === null && !storedPendingHide()) {
    if (localHidePending) {
      storePendingHide(true);
      scheduleHideRetry();
    } else {
      hideIntent = false;
      clearHideRetry();
    }
    publish({ ...preferences });
  }
});
// The desktop invokes this in the renderer before stopping its owned backend.
if (typeof window !== "undefined") Object.assign(window, { __myflamesFlushUiPreferences: flushUiPreferences });
