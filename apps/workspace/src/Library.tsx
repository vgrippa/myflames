import { useEffect, useRef, useState, type KeyboardEvent, type MouseEvent as ReactMouseEvent } from "react";
import {
  api, createPreview, download, getInvestigation, listInvestigations, safePreview,
  type Bundle, type Comparison, type InvestigationCursor, type InvestigationEvidence, type InvestigationEvidenceSummary, type InvestigationSummary,
} from "./api";
import { Icon } from "./components";
import { ImportDialog } from "./ImportPlanDialog";
import { copyFeedback, copyToClipboardResult, withFrameCopySanitizer } from "./clipboard";
import {
  ActionButton, ActionStatus, ConfirmSheet, ContextMenu, EmptyState, GroupedList, GroupedRow, Pill,
  SearchField, errorText, moveRowFocus, selectionInside, useAction, useSince, type TableContextAction,
} from "./kit";
import { relativeTime } from "./session";

/** Rows per `investigations/list` page. */
const PAGE = 25;
/** Typing pauses this long before the server searches every saved investigation. */
const SEARCH_DELAY_MS = 250;

/** The Server view each kind of evidence comes from. */
const EVIDENCE_KIND: Record<string, string> = { watch: "Capture when", sessions: "Sessions", innodb: "InnoDB", locks: "Locks" };

function formatEvidenceTimestamp(value: string) {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return value;
  // Local time, like the capture's name; the <time> element keeps the ISO instant.
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())} ` +
    `${pad(parsed.getHours())}:${pad(parsed.getMinutes())}:${pad(parsed.getSeconds())}`;
}

/** A saved collection stays in the list while its details and actions share one pane. */
export function Library({
  onOpen,
  openPlanCount = 0,
  onSaveInvestigation,
  savedRevision = 0,
  initialSelectedId = "",
}: {
  onOpen: (bundle: Bundle) => Promise<void>;
  openPlanCount?: number;
  onSaveInvestigation?: () => void;
  savedRevision?: number;
  initialSelectedId?: string;
}) {
  // Summaries only; Open, Compare and Export read the complete bundle.
  const [items, setItems] = useState<InvestigationSummary[]>([]);
  const [selectedId, setSelectedId] = useState(initialSelectedId);
  const [targetId, setTargetId] = useState("");
  const [evidenceId, setEvidenceId] = useState("");
  const [loadedBundle, setLoadedBundle] = useState<Bundle | null>(null);
  const [loadingEvidence, setLoadingEvidence] = useState(false);
  /** What Copy, Download or opening an item did, beside the evidence. */
  const [evidenceNote, setEvidenceNote] = useState<{ error: boolean; text: string } | null>(null);
  const [search, setSearch] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [nextCursor, setNextCursor] = useState<InvestigationCursor | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  /** Whether anything is saved at all (null until the unfiltered list says), so an empty search reads as no match. */
  const [anySaved, setAnySaved] = useState<boolean | null>(null);
  const listRead = useRef<AbortController | null>(null);
  const evidenceRead = useRef<AbortController | null>(null);
  const moreRead = useRef(false);
  const firstRead = useRef(true);
  const latest = useRef({ items: [] as InvestigationSummary[], nextCursor: null as InvestigationCursor | null, search: "" });
  // Open all, Export and Delete: one at a time, each saying what it does and
  // what happened (the line at the top of the details).
  const act = useAction();
  const [actKind, setActKind] = useState<"" | "open" | "export" | "delete">("");
  // What Open all or Export acted on: Try again repeats it on that one, even
  // after another investigation was selected.
  const [actItem, setActItem] = useState<InvestigationSummary | Bundle | null>(null);
  const busy = act.pending;
  const [deleting, setDeleting] = useState<InvestigationSummary | null>(null);
  // The Delete sheet was closed while the deletion had no reply yet.
  const [deleteLeft, setDeleteLeft] = useState(false);
  const [importing, setImporting] = useState(false);
  const [comparison, setComparison] = useState<(Comparison & { previewUrl: string }) | null>(null);
  const [comparing, setComparing] = useState(false);
  const comparingSince = useSince(comparing);
  const actionLock = useRef(false);
  const importingRef = useRef(false);
  importingRef.current = importing;
  const comparisonRead = useRef<AbortController | null>(null);
  const deleteButton = useRef<HTMLButtonElement>(null);
  const deleteOpener = useRef<HTMLElement | null>(null);
  const rows = useRef<HTMLDivElement>(null);
  const [invMenu, setInvMenu] = useState<{ item: InvestigationSummary; x: number; y: number; opener: HTMLElement } | null>(null);
  const [evidenceMenu, setEvidenceMenu] = useState<{ item: InvestigationEvidenceSummary; x: number; y: number; opener: HTMLElement } | null>(null);
  useEffect(() => {
    if (initialSelectedId) setSelectedId(initialSelectedId);
  }, [initialSelectedId]);
  const filtered = items.filter((b) =>
    `${b.name} ${b.tags.join(" ")} ${b.notes}`.toLowerCase().includes(search.trim().toLowerCase()),
  );
  // Filtering and deleting always leave a visible selection, never a hidden detail.
  const selected = filtered.find((b) => b.id === selectedId) || filtered[0];
  const baseline = selected?.plans.find((p) => p.id === selected.baseline_id);
  const candidates = selected?.plans.filter((p) => p.id !== baseline?.id) || [];
  const target = candidates.find((p) => p.id === targetId) || candidates[0];
  const evidenceList = selected?.evidence || [];
  const activeEvidence: InvestigationEvidence | undefined =
    loadedBundle?.id === selected?.id
      ? loadedBundle?.evidence?.find((ev) => ev.id === evidenceId)
      : undefined;
  latest.current = { items, nextCursor, search };

  // The server searches every saved investigation; the rows already loaded
  // are filtered above as well, so typing narrows the list at once.
  useEffect(() => {
    listRead.current?.abort();
    const controller = new AbortController();
    listRead.current = controller;
    setNextCursor(null);
    setLoading(true);
    const text = search.trim();
    const timer = window.setTimeout(() => {
      listInvestigations(PAGE, null, text, controller.signal)
        .then((r) => {
          if (controller.signal.aborted) return;
          setItems(r.items);
          setNextCursor(r.next_cursor);
          if (!text) setAnySaved(r.items.length > 0);
          else if (r.items.length) setAnySaved(true);
        })
        .catch((e) => { if (!controller.signal.aborted) setError((e as Error).message); })
        .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    }, firstRead.current || !text ? 0 : SEARCH_DELAY_MS);
    firstRead.current = false;
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [search, savedRevision]);
  function loadMore() {
    const controller = listRead.current;
    if (!controller || !nextCursor || loading || moreRead.current) return;
    moreRead.current = true;
    setLoadingMore(true);
    listInvestigations(PAGE, nextCursor, search.trim(), controller.signal)
      .then((r) => {
        if (controller.signal.aborted) return;
        setItems((rows) => {
          const ids = new Set(rows.map((b) => b.id));
          return rows.concat(r.items.filter((b) => !ids.has(b.id)));
        });
        setNextCursor(r.next_cursor);
      })
      .catch((e) => { if (!controller.signal.aborted) setError((e as Error).message); })
      .finally(() => { moreRead.current = false; setLoadingMore(false); });
  }
  useEffect(() => {
    setComparison(null);
    setComparing(false);
    comparisonRead.current?.abort();
    return () => comparisonRead.current?.abort();
  }, [selected?.id, target?.id]);
  useEffect(() => {
    setEvidenceId("");
    setLoadedBundle(null);
    setLoadingEvidence(false);
    setEvidenceNote(null);
    setEvidenceMenu(null);
    evidenceRead.current?.abort();
    return () => evidenceRead.current?.abort();
  }, [selected?.id]);
  useEffect(() => {
    if (invMenu && (busy || !filtered.some((b) => b.id === invMenu.item.id))) setInvMenu(null);
  }, [invMenu, busy, filtered]);

  function openEvidenceItem(id: string) {
    if (!selected) return;
    setEvidenceId(id);
    setEvidenceNote(null);
    if (loadedBundle?.id === selected.id) return;
    evidenceRead.current?.abort();
    const controller = new AbortController();
    evidenceRead.current = controller;
    setLoadingEvidence(true);
    getInvestigation(selected, controller.signal)
      .then((b) => {
        if (!controller.signal.aborted) setLoadedBundle(b);
      })
      .catch((e) => {
        if (!controller.signal.aborted) setEvidenceNote({ error: true, text: `Could not open the evidence: ${errorText(e)}` });
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingEvidence(false);
      });
  }
  async function resolveEvidence(ev: InvestigationEvidenceSummary): Promise<InvestigationEvidence | null> {
    if (!selected) return null;
    if (loadedBundle?.id === selected.id) {
      const found = loadedBundle.evidence?.find((item) => item.id === ev.id) ?? null;
      if (!found) setEvidenceNote({ error: true, text: "This evidence item is no longer in the investigation." });
      return found;
    }
    evidenceRead.current?.abort();
    const controller = new AbortController();
    evidenceRead.current = controller;
    setLoadingEvidence(true);
    setEvidenceNote(null);
    try {
      const b = await getInvestigation(selected, controller.signal);
      if (controller.signal.aborted) return null;
      setLoadedBundle(b);
      const found = b.evidence?.find((item) => item.id === ev.id) ?? null;
      if (!found) setEvidenceNote({ error: true, text: "This evidence item is no longer in the investigation." });
      return found;
    } catch (e) {
      if (!controller.signal.aborted) setEvidenceNote({ error: true, text: `Could not open the evidence: ${errorText(e)}` });
      return null;
    } finally {
      if (!controller.signal.aborted) setLoadingEvidence(false);
    }
  }
  async function copyEvidenceText(ev: InvestigationEvidence) {
    const res = await copyToClipboardResult(ev.text);
    if (res.ok) {
      setEvidenceNote({ error: false, text: copyFeedback(`Copied “${ev.title}”.`, res.removed) });
    } else {
      setEvidenceNote({ error: true, text: "Could not copy to the clipboard." });
    }
  }
  function downloadEvidenceText(ev: InvestigationEvidence) {
    const safeTitle = (ev.title || ev.kind || "evidence").replace(/[^a-z0-9_-]/gi, "-").toLowerCase();
    const file = `${safeTitle}-${ev.id}.txt`;
    download(ev.text, file, "text/plain;charset=utf-8");
    setEvidenceNote({ error: false, text: `Downloaded ${file}.` });
  }
  async function copyEvidenceFromRow(ev: InvestigationEvidenceSummary) {
    const full = await resolveEvidence(ev);
    if (full) await copyEvidenceText(full);
  }
  async function downloadEvidenceFromRow(ev: InvestigationEvidenceSummary) {
    const full = await resolveEvidence(ev);
    if (full) downloadEvidenceText(full);
  }

  function changeSearch(value: string) {
    setSearch(value);
    setSelectedId("");
    setTargetId("");
    setError("");
  }
  async function open(bundle: InvestigationSummary | Bundle) {
    if (actionLock.current) return;
    actionLock.current = true;
    setActKind("open");
    setActItem(bundle);
    setError("");
    // An imported file can be anything: read its fields defensively, and the
    // lock is released however the open ends.
    const count = Array.isArray(bundle?.plans) ? bundle.plans.length : 0;
    const name = typeof bundle?.name === "string" && bundle.name ? bundle.name : "the investigation";
    let r: Awaited<ReturnType<typeof act.run>>;
    try {
      r = await act.run(async () => { await onOpen(await getInvestigation(bundle)); }, {
        pending: count ? `Opening ${count} ${count === 1 ? "plan" : "plans"} of “${name}”…` : `Opening “${name}”…`,
        done: "",
        failed: (e) => `Could not open “${name}”: ${errorText(e)}`,
      });
    } finally {
      actionLock.current = false;
    }
    // An import shows its error inside the Import dialog.
    if (!r.ok && r.reason === "failed" && importingRef.current) {
      setError(errorText(r.error));
      act.reset();
    }
  }
  async function importPlan(raw: string, name: string) {
    try {
      // Not JSON is still a plan: MariaDB leaves quotes in string members
      // unescaped, and the backend's parser repairs that, as in Plans' Import.
      let parsed;
      try { parsed = JSON.parse(raw); } catch { parsed = null; }
      const id = "imported-plan";
      await open(parsed?.schema_version === "investigation-1.0" ? parsed : {
        schema_version: "investigation-1.0", name: "Untitled investigation", notes: "", tags: [],
        baseline_id: id, plans: [{ id, name: name || "Imported plan", raw }],
      });
    } catch (e) { setError((e as Error).message); }
  }
  async function importFile(file?: File) {
    if (!file) return;
    if (file.size > 10 * 1024 * 1024) { setError("Choose a file smaller than 10 MiB."); return; }
    try { await importPlan(await file.text(), file.name); }
    catch (e) { setError((e as Error).message); }
  }
  async function compare(item: InvestigationSummary | undefined = selected, base = baseline, cand = target) {
    if (!item || !base || !cand || comparing) return;
    comparisonRead.current?.abort();
    const controller = new AbortController();
    comparisonRead.current = controller;
    setComparing(true);
    setComparison(null);
    setError("");
    try {
      const bundle = await getInvestigation(item, controller.signal);
      const before = bundle.plans.find((p) => p.id === base.id);
      const after = bundle.plans.find((p) => p.id === cand.id);
      if (!before || !after) throw new Error("This investigation changed after the list was loaded. Open Investigations again to see it.");
      if (controller.signal.aborted) return;
      const result = await api<Comparison>("compare", { before: before.raw, after: after.raw }, controller.signal);
      if (controller.signal.aborted) return;
      const previewUrl = await createPreview(safePreview(withFrameCopySanitizer(result.html)), "comparison", controller.signal);
      if (!controller.signal.aborted) setComparison({ ...result, previewUrl });
    } catch (e) { if (!controller.signal.aborted) setError((e as Error).message); }
    finally { if (!controller.signal.aborted) setComparing(false); }
  }
  async function exportBundle(item: InvestigationSummary) {
    if (actionLock.current) return;
    actionLock.current = true;
    setActKind("export");
    setActItem(item);
    setError("");
    try {
      await act.run(async () => {
        const bundle = await getInvestigation(item);
        const file = `${bundle.name.replace(/[^a-z0-9_-]/gi, "-") || "investigation"}.json`;
        download(JSON.stringify(bundle, null, 2), file, "application/json");
        return file;
      }, {
        pending: `Preparing the export of “${item.name}”…`,
        done: (file) => `Exported “${item.name}” as ${file}.`,
        failed: (e) => `Could not export “${item.name}”: ${errorText(e)}`,
      });
    } finally {
      actionLock.current = false;
    }
  }
  function cancelDelete() {
    setDeleting(null);
    const back = deleteOpener.current;
    deleteOpener.current = null;
    window.requestAnimationFrame(() => (back?.isConnected ? back : deleteButton.current)?.focus());
  }
  const isMenuKey = (event: KeyboardEvent<HTMLElement>) =>
    event.key === "ContextMenu" || (event.shiftKey && event.key === "F10");
  function openInvMenu(
    event: ReactMouseEvent<HTMLButtonElement> | KeyboardEvent<HTMLButtonElement>,
    item: InvestigationSummary,
  ) {
    event.preventDefault();
    event.stopPropagation();
    if (busy) return;
    setSelectedId(item.id!);
    setTargetId("");
    setError("");
    const rect = event.currentTarget.getBoundingClientRect();
    const pointer = "clientX" in event && (event.clientX || event.clientY);
    setEvidenceMenu(null);
    setInvMenu({
      item,
      x: pointer ? (event as ReactMouseEvent).clientX : rect.left + 24,
      y: pointer ? (event as ReactMouseEvent).clientY : rect.bottom + 4,
      opener: event.currentTarget,
    });
  }
  function evidenceAt(targetEl: EventTarget | null) {
    const row = (targetEl instanceof Element ? targetEl : null)?.closest<HTMLElement>("[data-evidence-id]");
    const id = row?.dataset.evidenceId;
    const ev = id ? evidenceList.find((x) => x.id === id) : undefined;
    const opener = row?.querySelector<HTMLElement>("button.grouped-row") || row || null;
    return ev && row && opener ? { ev, row, opener } : null;
  }
  function openEvidenceMenu(
    event: ReactMouseEvent<HTMLElement> | KeyboardEvent<HTMLElement>,
    item: InvestigationEvidenceSummary,
    opener: HTMLElement,
  ) {
    event.preventDefault();
    event.stopPropagation();
    const rect = opener.getBoundingClientRect();
    const pointer = "clientX" in event && (event.clientX || event.clientY);
    setInvMenu(null);
    setEvidenceMenu({
      item,
      x: pointer ? (event as ReactMouseEvent).clientX : rect.left + 24,
      y: pointer ? (event as ReactMouseEvent).clientY : rect.bottom + 4,
      opener,
    });
  }
  function invMenuActions(item: InvestigationSummary, opener: HTMLElement): TableContextAction[] {
    const hasPlansSection = item.plans.length > 0 || !(item.evidence?.length);
    const itemBaseline = item.plans.find((p) => p.id === item.baseline_id);
    const itemCandidates = item.plans.filter((p) => p.id !== itemBaseline?.id);
    const itemTarget = (item.id === selected?.id ? itemCandidates.find((p) => p.id === targetId) : undefined) || itemCandidates[0];
    const openDisabled = busy || actionLock.current || item.plans.length === 0;
    const openHint = item.plans.length === 0
      ? "This investigation has no plans to open."
      : busy ? "Another action is in progress." : undefined;
    const compareDisabled = comparing || busy || !itemBaseline || !itemTarget;
    const compareHint = !itemBaseline
      ? "This investigation has no baseline."
      : !itemTarget
        ? "Add a second plan to compare."
        : comparing
          ? "Comparison in progress."
          : busy ? "Another action is in progress." : undefined;
    const blockedBusy = busy || actionLock.current;
    return [
      ...(hasPlansSection ? [
        { label: "Open all", icon: "plan", disabled: openDisabled, hint: openHint, onClick: () => void open(item) },
        {
          label: "Compare to baseline",
          icon: "compare",
          disabled: compareDisabled,
          hint: compareHint,
          onClick: () => void compare(item, itemBaseline, itemTarget),
        },
        { divider: true as const },
      ] : []),
      {
        label: "Export",
        icon: "export",
        disabled: blockedBusy,
        hint: blockedBusy ? "Another action is in progress." : undefined,
        onClick: () => void exportBundle(item),
      },
      { divider: true },
      {
        label: "Delete…",
        icon: "trash",
        danger: true,
        disabled: blockedBusy,
        hint: blockedBusy ? "Another action is in progress." : undefined,
        onClick: () => {
          if (busy || actionLock.current) return;
          deleteOpener.current = opener;
          setError("");
          setDeleting(item);
        },
      },
    ];
  }
  function invMenuHeader(item: InvestigationSummary) {
    const countLabel = item.plans.length || !item.evidence?.length
      ? `${item.plans.length} ${item.plans.length === 1 ? "plan" : "plans"}`
      : `${item.evidence.length} evidence ${item.evidence.length === 1 ? "item" : "items"}`;
    const tags = item.tags.join(", ");
    return (
      <>
        <strong><bdi>{item.name}</bdi></strong>
        <span>{countLabel}</span>
        {item.updated_at && <span>Updated {relativeTime(item.updated_at)}</span>}
        {tags && <span><bdi>{tags}</bdi></span>}
      </>
    );
  }
  async function remove() {
    if (!deleting || actionLock.current) return;
    const id = deleting.id;
    const name = deleting.name;
    actionLock.current = true;
    setActKind("delete");
    setDeleteLeft(false);
    setError("");
    let r: Awaited<ReturnType<typeof act.run>>;
    try {
      r = await act.run(async () => {
        await api("investigations/delete", { id });
        // A page loaded while the delete was pending stays: filter the current rows.
        setItems((current) => current.filter((b) => b.id !== id));
        const now = latest.current;
        if (!now.search.trim() && !now.nextCursor && now.items.every((b) => b.id === id)) setAnySaved(false);
        setDeleting(null);
        // The removed row's detail vanishes; return focus to the surviving list.
        window.requestAnimationFrame(() => {
          const next = rows.current?.querySelector<HTMLButtonElement>("button") ||
            rows.current?.closest(".library")?.querySelector<HTMLInputElement>('input[type="search"]');
          next?.focus();
        });
      }, {
        pending: `Deleting “${name}”…`,
        done: `Deleted “${name}” from this computer.`,
        failed: (e) => `Could not delete “${name}”: ${errorText(e)}`,
      });
    } finally {
      actionLock.current = false;
    }
    if (!r.ok && r.reason === "failed") {
      // The sheet is still open: the error shows in it, where Delete can be
      // tried again. A closed sheet stays closed: the line above says why.
      if (deletingRef.current) {
        setError(errorText(r.error));
        act.reset();
      } else setDeleting(null);
    }
    setDeleteLeft(false);
  }
  const deletingRef = useRef<InvestigationSummary | null>(null);
  deletingRef.current = deleteLeft ? null : deleting;
  const retry = actKind === "export" && actItem ? () => void exportBundle(actItem as InvestigationSummary)
    : actKind === "open" && actItem ? () => void open(actItem) : undefined;
  const emptyLibrary = !loading && anySaved === false && !search.trim() && !error;
  return (
    <section className="library" aria-labelledby="investigations-title">
      <h1 id="investigations-title" className="visually-hidden">Investigations</h1>
      {error && !importing && !deleting && <p role="alert" className="error">{error}</p>}
      <div className={`library-split${emptyLibrary ? " is-empty" : ""}`}>
        {!emptyLibrary && (
          <aside className="library-master" aria-label="Saved investigations">
            <div className="library-tools">
              <SearchField label="Search investigations" placeholder="Name, notes, or tags" value={search} onChange={changeSearch} />
            </div>
            <div className="library-list" data-rows ref={rows}>
              {filtered.map((b) => (
                <button
                  key={b.id} className={`library-item${selected?.id === b.id ? " is-selected" : ""}`}
                  data-row-key={b.id} aria-current={selected?.id === b.id ? "true" : undefined}
                  aria-controls="investigation-detail" aria-haspopup="menu" tabIndex={selected?.id === b.id ? 0 : -1} disabled={busy}
                  onClick={() => { setSelectedId(b.id!); setTargetId(""); setError(""); }}
                  onContextMenu={(e) => {
                    if (selectionInside(e.currentTarget)) return;
                    openInvMenu(e, b);
                  }}
                  onKeyDown={(e) => {
                    if (isMenuKey(e)) { openInvMenu(e, b); return; }
                    const next = moveRowFocus(e);
                    if (next?.dataset.rowKey) { setSelectedId(next.dataset.rowKey); setTargetId(""); setError(""); }
                  }}
                >
                  <Icon name="investigation" />
                  <span className="library-item-text">
                    <strong title={b.name}>{b.name}</strong>
                    <small title={`${b.tags.join(", ")}${b.updated_at ? ` · Updated ${new Date(b.updated_at).toLocaleString()}` : ""}`}>
                      {b.plans.length || !b.evidence?.length
                        ? `${b.plans.length} ${b.plans.length === 1 ? "plan" : "plans"}`
                        : `${b.evidence.length} evidence ${b.evidence.length === 1 ? "item" : "items"}`}
                      {b.updated_at && <> · <time dateTime={b.updated_at}>{relativeTime(b.updated_at)}</time></>}
                      {b.tags.length > 0 && ` · ${b.tags.join(", ")}`}
                    </small>
                  </span>
                </button>
              ))}
              {loading && !filtered.length && <p className="empty-small" role="status">Loading investigations…</p>}
              {nextCursor && !loading && <button className="text-button" disabled={busy || loadingMore}
                onClick={loadMore}>{loadingMore ? "Loading investigations…" : "Load more investigations"}</button>}
              {!loading && anySaved !== false && !!search.trim() && !filtered.length && <EmptyState icon="search" title="No matching investigations"
                action={<button className="button" onClick={() => changeSearch("")}>Clear search</button>}>
                Try a different name, note, or tag.
              </EmptyState>}
            </div>
          </aside>
        )}
        <section className="library-detail" id="investigation-detail" aria-label="Investigation details" aria-busy={busy}>
          {/* With nothing left to select (the last one was deleted), the outcome shows here. */}
          {!selected && act.phase !== "idle" && <ActionStatus className="library-status library-status-empty" state={act} onDismiss={act.reset} />}
          {selected ? <>
            <header className="library-detail-head">
              <h2>{selected.name}</h2>
              {selected.updated_at && <p className="library-updated">Updated {relativeTime(selected.updated_at)}</p>}
              <div className="library-actions" role="group" aria-label="Investigation actions">
                {/* Only the clicked action shows that it works; the others wait. */}
                {/* Plan actions; an investigation of evidence only (a capture) has no plans to open. */}
                {(selected.plans.length > 0 || evidenceList.length === 0) && <>
                  <ActionButton primary busy={busy && actKind === "open"} busyLabel="Opening…" disabled={(busy && actKind !== "open") || selected.plans.length === 0}
                    onClick={() => void open(selected)}>Open all</ActionButton>
                  <ActionButton busy={comparing} busyLabel="Comparing…" disabled={!comparing && (busy || !baseline || !target)}
                    title={!baseline ? "This investigation has no baseline." : !target ? "Add a second plan to compare." : `Compare ${target.name} to ${baseline.name}`}
                    onClick={() => void compare()}>Compare to baseline</ActionButton>
                </>}
                <ActionButton busy={busy && actKind === "export"} busyLabel="Exporting…" disabled={busy && actKind !== "export"}
                  onClick={() => void exportBundle(selected)}>Export</ActionButton>
                <button className="text-button" ref={deleteButton} disabled={busy} onClick={() => { deleteOpener.current = deleteButton.current; setError(""); setDeleting(selected); }}>Delete</button>
              </div>
              {/* Under the buttons, so its line never moves them: what Open all,
                  Export or Delete is doing and what it did. */}
              <ActionStatus className="library-status" state={act} onRetry={retry} onDismiss={act.reset} />
            </header>
            <section className="library-notes" aria-labelledby="investigation-notes-title">
              <h3 className="section-label" id="investigation-notes-title">Notes</h3>
              <p>{selected.notes || "No notes yet."}</p>
            </section>
            <section className="library-tags" aria-labelledby="investigation-tags-title">
              <h3 className="section-label" id="investigation-tags-title">Tags</h3>
              <div>{selected.tags.length ? selected.tags.map((t) => <Pill key={t}>{t}</Pill>) : <span className="muted">No tags</span>}</div>
            </section>
            {/* An investigation of evidence only (a capture) has no empty Plans box. */}
            {(selected.plans.length > 0 || evidenceList.length === 0) && <div className="library-plans" data-rows>
              <GroupedList id="investigation-plans-title" title="Plans" count={selected.plans.length}
                footer={baseline && target ? "Select a plan to compare to the baseline." : undefined}>
                {selected.plans.map((p) => <GroupedRow key={p.id} rowKey={p.id} label={p.name} attrs={{ title: p.name }}
                  detail={p.capture?.mode === "explain" ? "Estimated" : p.capture ? "Captured" : "Imported"}
                  value={selected.plans.length > 1 && baseline?.id === p.id ? <Pill>Baseline</Pill> : undefined}
                  selection={baseline?.id !== p.id && baseline && selected.plans.length > 1 ? { key: target?.id || "", select: setTargetId } : undefined} />)}
              </GroupedList>
            </div>}
            {evidenceList.length > 0 && (
              <section
                className="library-evidence"
                aria-labelledby="investigation-evidence-title"
                data-rows
                onContextMenu={(e) => {
                  const hit = evidenceAt(e.target);
                  if (!hit || selectionInside(hit.row)) return;
                  openEvidenceMenu(e, hit.ev, hit.opener);
                }}
                onKeyDown={(e) => {
                  if (!isMenuKey(e)) return;
                  const hit = evidenceAt(e.target);
                  if (hit) openEvidenceMenu(e, hit.ev, hit.opener);
                }}
              >
                <GroupedList id="investigation-evidence-title" title="Evidence" count={evidenceList.length}
                  footer={activeEvidence ? undefined : "Select an evidence item to view its captured text."}>
                  {evidenceList.map((ev) => (
                    <GroupedRow
                      key={ev.id}
                      rowKey={ev.id}
                      label={ev.title}
                      detail={formatEvidenceTimestamp(ev.captured_at)}
                      value={<Pill>{EVIDENCE_KIND[ev.kind] || ev.kind}</Pill>}
                      selection={{ key: evidenceId, select: openEvidenceItem }}
                      attrs={{ "data-evidence-id": ev.id, "data-evidence-kind": ev.kind }}
                    />
                  ))}
                </GroupedList>
                {loadingEvidence && <p className="empty-small" role="status">Loading evidence…</p>}
                {evidenceNote && !activeEvidence && (
                  <p className={evidenceNote.error ? "error" : "muted"} role={evidenceNote.error ? "alert" : "status"}>
                    {evidenceNote.text}
                  </p>
                )}
                {activeEvidence && (
                  <div className="library-evidence-view" role="region" aria-label={`Evidence: ${activeEvidence.title}`}>
                    <div className="library-evidence-head">
                      <div>
                        <strong>{activeEvidence.title}</strong>
                        <span className="muted"> · <time dateTime={activeEvidence.captured_at}>{formatEvidenceTimestamp(activeEvidence.captured_at)}</time></span>
                      </div>
                      <div className="library-evidence-actions">
                        <button type="button" className="button" onClick={() => void copyEvidenceText(activeEvidence)}>
                          Copy
                        </button>
                        <button type="button" className="button" onClick={() => downloadEvidenceText(activeEvidence)}>
                          Download
                        </button>
                      </div>
                    </div>
                    {evidenceNote && (evidenceNote.error
                      ? <p className="error" role="alert">{evidenceNote.text}</p>
                      : <p className="muted" role="status">{evidenceNote.text}</p>)}
                    {activeEvidence.note && <p className="muted">{activeEvidence.note}</p>}
                    <pre className="library-evidence-text" tabIndex={0} aria-label={`${activeEvidence.title} text`}>{activeEvidence.text}</pre>
                  </div>
                )}
              </section>
            )}
            <ActionStatus className="library-compare-status" state={{ phase: comparing ? "pending" : "idle",
              message: `Comparing ${target?.name || "the plan"} to the baseline…`, startedAt: comparingSince }}
              onStop={() => { comparisonRead.current?.abort(); setComparing(false); }} stopLabel="Stop" />
            {comparison && <section className="library-comparison" aria-label="Baseline comparison">
              <div className="library-comparison-head"><h3>{baseline?.name} compared to {target?.name}</h3>
                <button className="text-button" onClick={() => setComparison(null)}>Close comparison</button></div>
              <iframe title="Baseline comparison" sandbox="allow-scripts" src={comparison.previewUrl} />
            </section>}
          </> : !loading && anySaved === false && !error ? <EmptyState icon="investigation" title="No investigations yet"
            action={openPlanCount > 0 && onSaveInvestigation ? (
              <button className="button primary" onClick={onSaveInvestigation}>
                Save {openPlanCount === 1 ? "1 open plan" : `${openPlanCount} open plans`} as an investigation…
              </button>
            ) : (
              <button className="button primary" onClick={() => { setError(""); setImporting(true); }}>Import plan</button>
            )}>
            {openPlanCount > 0 && onSaveInvestigation
              ? "Save your open plans with notes and tags on this computer."
              : "Import or capture a plan, then save it as an investigation."}
          </EmptyState> : !loading && anySaved !== false ? <EmptyState icon="investigation" title="Select an investigation" /> : null}
        </section>
      </div>
      {deleting && !deleteLeft && <ConfirmSheet title={`Delete “${deleting.name}”?`} description="This removes the saved collection from this computer."
        confirmLabel="Delete permanently" busy={busy && actKind === "delete"} busyLabel="Deleting…"
        progress="Removing it from this computer" onLeave={() => setDeleteLeft(true)}
        leaveText="Still deleting. Close does not stop it; the outcome shows in Investigations."
        onCancel={cancelDelete} onConfirm={() => void remove()}>
        {error && <p role="alert" className="error">{error}</p>}
      </ConfirmSheet>}
      {importing && <ImportDialog busy={busy} error={error} onClose={() => { setImporting(false); setError(""); }}
        onFile={(file) => void importFile(file)} onPaste={(raw, name) => void importPlan(raw, name)} />}
      {invMenu && (
        <ContextMenu
          portal
          x={invMenu.x}
          y={invMenu.y}
          label={`Investigation ${invMenu.item.name} actions`}
          className="has-facts"
          header={invMenuHeader(invMenu.item)}
          opener={invMenu.opener}
          actions={invMenuActions(invMenu.item, invMenu.opener)}
          onClose={() => setInvMenu(null)}
        />
      )}
      {evidenceMenu && (
        <ContextMenu
          portal
          x={evidenceMenu.x}
          y={evidenceMenu.y}
          label={`Evidence ${evidenceMenu.item.title} actions`}
          className="has-facts"
          header={
            <>
              <strong><bdi>{evidenceMenu.item.title}</bdi></strong>
              <span>{EVIDENCE_KIND[evidenceMenu.item.kind] || evidenceMenu.item.kind}</span>
              <span>{formatEvidenceTimestamp(evidenceMenu.item.captured_at)}</span>
            </>
          }
          opener={evidenceMenu.opener}
          actions={[
            { label: "Open", icon: "view", onClick: () => openEvidenceItem(evidenceMenu.item.id) },
            { divider: true },
            {
              label: "Copy text",
              icon: "copy",
              disabled: loadingEvidence,
              hint: loadingEvidence ? "Loading evidence…" : undefined,
              onClick: () => void copyEvidenceFromRow(evidenceMenu.item),
            },
            {
              label: "Download .txt",
              icon: "export",
              disabled: loadingEvidence,
              hint: loadingEvidence ? "Loading evidence…" : undefined,
              onClick: () => void downloadEvidenceFromRow(evidenceMenu.item),
            },
          ]}
          onClose={() => setEvidenceMenu(null)}
        />
      )}
    </section>
  );
}
