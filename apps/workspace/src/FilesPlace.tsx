// The File transfer place: saved SSH connections on the left
// (SshConnections.tsx) and, for the one open, the two-pane browser with its
// transfer queue (FileBrowser.tsx). It does not use the workspace's database
// connection: SSH connections are their own saved objects (filesApi.ts). The
// open connection is remembered per viewer in localStorage; the list reads
// on the first visit, when the place becomes visible again, and updates after
// a save or delete. A row's menu
// actions (Edit…, Duplicate, Test connection, Copy address, Delete…) live
// here, so they never select or connect by accident.
import { useCallback, useEffect, useRef, useState } from "react";
import type { Profile } from "./api";
import { FileBrowser } from "./FileBrowser";
import { HostKeySheet, SshConnectionList, SshConnectionSheet, targetLabel } from "./SshConnections";
import { copyFeedback, copyToClipboardResult } from "./clipboard";
import {
  ConfirmSheet,
  EmptyState,
  errorText,
  Notice,
  ToolbarButton,
  useAction,
  ViewStatus,
} from "./kit";
import {
  sshConnectionDelete,
  sshConnections,
  sshConnectionTest,
  sshErrorCode,
  type SshConnection,
  type SshConnectionDraft,
} from "./filesApi";
import "./files-place.css";

const SELECTED_KEY = "myflames.files.selected";

function storedSelection(): string {
  try {
    return localStorage.getItem(SELECTED_KEY) || "";
  } catch {
    return "";
  }
}

export function FilesPlace({ profiles, visible = true }: { profiles: Profile[]; visible?: boolean }) {
  const [connections, setConnections] = useState<SshConnection[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selectedId, setSelectedId] = useState(storedSelection);
  // Set by an explicit delete or when a stored/open connection disappeared elsewhere:
  // nothing else opens until a row is clicked.
  const [cleared, setCleared] = useState(false);
  // Non-null when a stored or open connection disappeared from the list; name is "" if unknown.
  const [deletedNotice, setDeletedNotice] = useState<null | { name: string }>(null);
  // The sheet: null closed, "new", a copy draft, or the connection being edited.
  const [sheet, setSheet] = useState<null | "new" | { draft: SshConnectionDraft } | SshConnection>(null);
  const [hostKey, setHostKey] = useState<null | { id: string; retry: () => void }>(null);
  const [deleting, setDeleting] = useState<SshConnection | null>(null);
  const [deleteError, setDeleteError] = useState("");
  const request = useRef<AbortController | null>(null);
  const requestSeq = useRef(0);
  const selectionSeq = useRef(0);
  const connectionsRef = useRef(connections);
  connectionsRef.current = connections;
  const errorRef = useRef(error);
  errorRef.current = error;
  const selectedIdRef = useRef(selectedId);
  selectedIdRef.current = selectedId;
  const clearedRef = useRef(cleared);
  clearedRef.current = cleared;
  const openIdRef = useRef("");
  const rowAction = useAction();
  const [rowActionId, setRowActionId] = useState("");
  const del = useAction();

  const invalidatePendingLoad = useCallback(() => {
    requestSeq.current += 1;
    request.current?.abort();
    request.current = null;
    setLoading(false);
  }, []);

  const select = useCallback((id: string) => {
    setSelectedId(id);
    try {
      localStorage.setItem(SELECTED_KEY, id);
    } catch {
      /* The selection is a convenience; the place works without storage. */
    }
  }, []);

  const load = useCallback(async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    const seq = ++requestSeq.current;
    const selSeq = selectionSeq.current;
    const initial = connectionsRef.current.length === 0;
    // Keep the list and open browser mounted during background refreshes.
    if (initial || errorRef.current) setLoading(true);
    setError("");
    try {
      const answer = await sshConnections(controller.signal);
      if (controller.signal.aborted || requestSeq.current !== seq) return;
      const prevConnections = connectionsRef.current;
      const clearMissing = (missingId: string) => {
        // A stored or open connection was deleted elsewhere (on re-read or first load):
        // clear selection so nothing else mounts and opens an SSH session without a click.
        const prev = prevConnections.find((c) => c.id === missingId);
        setCleared(true);
        select("");
        setDeletedNotice(answer.connections.length > 0 ? { name: prev?.name || "" } : null);
      };
      setConnections(answer.connections);
      if (selectionSeq.current === selSeq) {
        const stored = storedSelection();
        const targetId = stored || openIdRef.current || selectedIdRef.current;
        if (stored && answer.connections.some((c) => c.id === stored)) {
          setCleared(false);
          setDeletedNotice(null);
          setSelectedId(stored);
        } else if (targetId && !answer.connections.some((c) => c.id === targetId)) {
          clearMissing(targetId);
        } else {
          if (answer.connections.length === 0) setDeletedNotice(null);
          if (!initial && !clearedRef.current) {
            const currentOpen = openIdRef.current;
            if (currentOpen && answer.connections.some((c) => c.id === currentOpen) && selectedIdRef.current !== currentOpen) {
              // Keep a fallback-opened connection open when new connections sort ahead of it.
              setSelectedId(currentOpen);
            }
          }
        }
      } else {
        const activeId = selectedIdRef.current;
        if (activeId && !answer.connections.some((c) => c.id === activeId)) clearMissing(activeId);
        else if (answer.connections.length === 0) setDeletedNotice(null);
      }
    } catch (e) {
      if (!controller.signal.aborted && requestSeq.current === seq) setError(errorText(e));
    } finally {
      if (request.current === controller && requestSeq.current === seq) {
        request.current = null;
        setLoading(false);
      }
    }
  }, [select]);
  useEffect(() => {
    if (!visible) {
      requestSeq.current += 1;
      request.current?.abort();
      request.current = null;
      return;
    }
    void load();
    return () => {
      requestSeq.current += 1;
      request.current?.abort();
      request.current = null;
    };
  }, [visible, load]);

  // Opening is the only selection: a click, Enter, or the row menu's Open.
  const openConnection = (id: string) => {
    selectionSeq.current += 1;
    setCleared(false);
    setDeletedNotice(null);
    select(id);
  };
  // An unremembered first visit falls back to the first connection;
  // an explicit delete or missing remembered/open id never opens another server by itself.
  const selected = connections.find((c) => c.id === selectedId) || (loading || cleared || selectedId ? undefined : connections[0]);
  openIdRef.current = selected?.id || "";

  const removeConnection = (id: string) => {
    invalidatePendingLoad();
    selectionSeq.current += 1;
    const remainingEmpty = connections.filter((c) => c.id !== id).length === 0;
    setConnections((list) => list.filter((c) => c.id !== id));
    // The open one may have come from the fallback, not from selectedId.
    if (id === selectedId || id === selected?.id) {
      setCleared(true);
      setDeletedNotice(null);
      select("");
    } else if (remainingEmpty) {
      setDeletedNotice(null);
    }
  };

  const testConnection = useCallback(
    async (c: SshConnection) => {
      setRowActionId(c.id);
      const result = await rowAction.run((signal) => sshConnectionTest({ id: c.id }, signal), {
        pending: `Testing ${c.name}…`,
        done: (v) => `Connected in ${(v.elapsed_ms / 1000).toFixed(1)} s.`,
        failed: (e) => errorText(e),
      });
      if (!result.ok && result.error && sshErrorCode(result.error) === "host_key_unknown") {
        // The trust prompt takes over: no stale error stays on the row.
        rowAction.reset();
        setHostKey({ id: c.id, retry: () => void testConnection(c) });
      }
    },
    [rowAction],
  );

  const copyAddress = (c: SshConnection) => {
    const text = targetLabel(c);
    if (!text) return;
    setRowActionId(c.id);
    void copyToClipboardResult(text).then((res) =>
      rowAction.show(res.ok ? "done" : "failed", res.ok ? copyFeedback(`Copied ${res.text}.`, res.removed) : "Could not copy to the clipboard."),
    );
  };

  const duplicate = (c: SshConnection) => {
    const names = new Set(connections.map((x) => x.name.toLowerCase()));
    let copy = `${c.name} copy`;
    for (let n = 2; names.has(copy.toLowerCase()); n += 1) copy = `${c.name} copy ${n}`;
    // A copy never carries the id or the saved secret of its source.
    setSheet({
      draft: {
        name: copy,
        host: c.host,
        port: c.port,
        user: c.user,
        auth: c.auth,
        key_path: c.key_path,
        remote_dir: c.remote_dir,
        local_dir: c.local_dir,
      },
    });
  };

  const askDelete = (c: SshConnection) => {
    setDeleteError("");
    setDeleting(c);
  };
  async function confirmDelete() {
    if (!deleting) return;
    const target = deleting;
    const index = connections.findIndex((c) => c.id === target.id);
    const result = await del.run(() => sshConnectionDelete(target.id), { pending: "Deleting…", write: true, done: "" });
    if (result.ok) {
      setDeleting(null);
      removeConnection(target.id);
      // The row is gone: focus moves to the nearest surviving one, or to New.
      window.requestAnimationFrame(() => {
        const rows = [...document.querySelectorAll<HTMLElement>(".files-place .ssh-connection-main")];
        const next = rows[Math.min(Math.max(index, 0), rows.length - 1)];
        (next || document.querySelector<HTMLElement>(".files-place .ssh-connections-head .button"))?.focus();
      });
    } else {
      setDeleteError(
        result.reason === "unknown"
          ? "No reply arrived. The connection may have been deleted; close this sheet and reload the list."
          : errorText(result.error),
      );
    }
  }

  return (
    <div className="files-place">
      <SshConnectionList
        connections={connections}
        loading={loading}
        error={error}
        selectedId={selected?.id || ""}
        rowStatus={{ id: rowActionId, state: rowAction }}
        onSelect={openConnection}
        onNew={() => setSheet("new")}
        onEdit={(connection) => setSheet(connection)}
        onDuplicate={duplicate}
        onTest={(connection) => void testConnection(connection)}
        onCopyAddress={copyAddress}
        onDelete={askDelete}
        onRetry={() => void load()}
      />
      <section className="files-place-main" aria-label={selected ? `File transfer: ${selected.name}` : "File transfer"}>
        {loading && connections.length === 0 ? (
          <ViewStatus loading="Loading SSH connections…" />
        ) : error && connections.length === 0 ? (
          <ViewStatus error={error} onRetry={() => void load()} />
        ) : connections.length === 0 ? (
          <EmptyState
            icon="files"
            title="No SSH connections"
            action={
              <ToolbarButton primary icon="plus" onClick={() => setSheet("new")}>
                New SSH connection
              </ToolbarButton>
            }
          >
            Save an SSH connection to move files between this computer and a server.
          </EmptyState>
        ) : selected ? (
          <FileBrowser
            key={selected.id}
            connection={selected}
            onEditConnection={() => setSheet(selected)}
            onHostKeyUnknown={(retry) => setHostKey({ id: selected.id, retry })}
          />
        ) : (
          <EmptyState icon="files" title="Choose an SSH connection">
            {deletedNotice ? (
              deletedNotice.name ? (
                <>
                  <bdi>{deletedNotice.name}</bdi> was deleted. Choose a connection.
                </>
              ) : (
                "The SSH connection that was open was deleted. Choose a connection."
              )
            ) : (
              "Open a saved SSH connection from the list to move files between this computer and the server."
            )}
          </EmptyState>
        )}
      </section>
      {sheet && (
        <SshConnectionSheet
          initial={typeof sheet === "object" && "id" in sheet ? sheet : undefined}
          draft={typeof sheet === "object" && "draft" in sheet ? sheet.draft : undefined}
          profiles={profiles}
          existingNames={connections.map((c) => c.name)}
          onClose={() => setSheet(null)}
          onSaved={(saved) => {
            invalidatePendingLoad();
            setSheet(null);
            setConnections((list) =>
              [...list.filter((c) => c.id !== saved.id), saved].sort((a, b) => a.name.localeCompare(b.name)),
            );
            openConnection(saved.id);
          }}
          onDeleted={(id) => {
            setSheet(null);
            removeConnection(id);
          }}
        />
      )}
      {deleting && (
        <ConfirmSheet
          title={`Delete ${deleting.name}?`}
          description="Its saved password or passphrase is removed from this computer."
          busy={del.pending}
          busyLabel="Deleting…"
          confirmLabel="Delete"
          onCancel={() => setDeleting(null)}
          onConfirm={() => void confirmDelete()}
        >
          {deleteError && <Notice variant="error">{deleteError}</Notice>}
        </ConfirmSheet>
      )}
      {hostKey && (
        <HostKeySheet
          target={{ id: hostKey.id }}
          onCancel={() => setHostKey(null)}
          onTrusted={() => {
            const { retry } = hostKey;
            setHostKey(null);
            retry();
          }}
        />
      )}
    </div>
  );
}
