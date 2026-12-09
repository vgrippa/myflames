// Unit tests for Remote management phases 2-3 Cluster host actions:
// 1. Member inspector and Galera overview gating, profile resolution, and disabled reasons.
// 2. Request shapes for /api/remote/action/{plan,run,cancel,acknowledge} from Cluster host actions.
// 3. RemoteActionSheet polish: warnings before typed guard, single guard instruction,
//    and partial / unknown rolling restart node summaries (including HTTP 500 progress lookup).
// Run from apps/workspace:
//   node test/cluster-remote-actions-unit.mjs
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import vm from "node:vm";
import ts from "typescript";
import { transformWithEsbuild } from "vite";

const remoteApiSrc = await fs.readFile(new URL("../src/remoteApi.ts", import.meta.url), "utf8");
const clusterApiSrc = await fs.readFile(new URL("../src/clusterApi.ts", import.meta.url), "utf8");
const sheetSrc = await fs.readFile(new URL("../src/RemoteActionSheet.tsx", import.meta.url), "utf8");
const clusterPlaceSrc = await fs.readFile(new URL("../src/ClusterPlace.tsx", import.meta.url), "utf8");

class ApiError extends Error {
  constructor(message, status, data = {}) {
    super(message);
    this.status = status;
    this.code = typeof data.code === "string" ? data.code : "";
    this.data = data;
  }
}

function compileModule(source, filename, mocks) {
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2020,
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.React,
    },
    fileName: filename,
  });
  const mod = { exports: {} };
  const fn = new Function(
    "exports",
    "require",
    "module",
    "window",
    "document",
    outputText,
  );
  const customRequire = (id) => {
    if (id in mocks) return mocks[id];
    throw new Error(`Unexpected require(${id}) in ${filename}`);
  };
  fn(mod.exports, customRequire, mod, mocks.__window || {}, mocks.__document || {});
  return mod.exports;
}

const apiCalls = [];
const mockApi = {
  ApiError,
  api: async (path, body) => {
    apiCalls.push({ path, body });
    return { ok: true };
  },
  revokeReview: () => {},
  sameConnection: (a, b) => Boolean(a && b && a.host === b.host && a.port === b.port),
  connectionText: () => "",
  hostPort: (h, p) => `${h}:${p || 3306}`,
  isPrimaryConnection: () => false,
  profileHostPort: () => "",
};

const remoteApiMod = compileModule(remoteApiSrc, "remoteApi.ts", {
  "./api": mockApi,
});

const clusterApiMod = compileModule(clusterApiSrc, "clusterApi.ts", {
  "./api": mockApi,
  "./binding": {},
  "./ActionReview": {},
  "./CatalogActions": {},
  "./readysetApi": {},
  "./remoteApi": remoteApiMod,
});

const clusterPlaceMod = compileModule(clusterPlaceSrc, "ClusterPlace.tsx", {
  react: {
    useEffect: () => {},
    useId: () => "id-1",
    useMemo: (fn) => fn(),
    useRef: (v) => ({ current: v }),
    useState: (v) => [typeof v === "function" ? v() : v, () => {}],
  },
  "./CatalogActions": { ActionGroup: "ActionGroup" },
  "./api": mockApi,
  "./binding": {
    connectionKey: () => "k",
    connectionLabel: (c) => c?.name || "",
    useConnectionReads: () => ({}),
  },
  "./Connections": { useWritePolicy: () => null },
  "./ConnectionGroupBar": { ConnectionGroupBar: "ConnectionGroupBar" },
  "./ActionReview": { ActionResult: "ActionResult", useReviewedActions: () => ({}) },
  "./kit": {
    DataTable: "DataTable",
    EmptyState: "EmptyState",
    Fields: "Fields",
    InspectorContext: "InspectorContext",
    InspectorSection: "InspectorSection",
    MetricTile: "MetricTile",
    PrerequisiteGate: "PrerequisiteGate",
    Segmented: "Segmented",
    StatusPill: "StatusPill",
    SummaryLine: "SummaryLine",
    TileGrid: "TileGrid",
    ToolbarButton: "ToolbarButton",
    ViewLayout: "ViewLayout",
    ViewStatus: "ViewStatus",
    useWindowStatus: () => {},
  },
  "./lazy": { lazyComponent: () => "RemoteActionSheet" },
  "./viewOnScreen": { useOpenRead: () => {}, useViewOnScreen: () => true },
  "./OpsShared": { Commands: "Commands", engineName: () => "", plural: (n, w) => `${n} ${w}` },
  "./remoteApi": remoteApiMod,
  "./clusterApi": clusterApiMod,
  "./ClusterTopology": {
    ClusterMark: "ClusterMark",
    ClusterTopology: "ClusterTopology",
    GLOSSARY: {},
    instanceProfile: () => null,
    matchingProfile: () => null,
    namedGroupProfile: () => null,
    memberAddress: (m) => `${m.host}:${m.port}`,
    memberEngine: () => "",
    memberEngineFull: () => "",
    memberFlow: () => null,
    memberKey: (m) => m.key,
    peerEngine: () => "",
    peerEngineFull: () => "",
    peerFlow: () => null,
    peerTone: () => "ok",
    routerKey: (r) => r.name,
  },
  "./ClusterSetMap": { ClusterSetMap: "ClusterSetMap" },
  "./ClusterSetActionForm": { ClusterSetActionForm: "ClusterSetActionForm" },
  "./ClusterRecovery": { ClusterRecovery: "ClusterRecovery" },
  "./platform": { shortcut: () => "" },
  "./cluster.css": {},
});

const {
  resolveMemberProfile,
  remoteLinkDisabledReason,
  memberHostActions,
  galeraOverviewHostActions,
  isKnownGaleraTopology,
} = clusterPlaceMod;

const sheetHelpers = compileModule(sheetSrc, "RemoteActionSheet.tsx", {
  react: {
    useEffect: () => {},
    useId: () => "id-1",
    useRef: (v) => ({ current: v }),
    useState: (v) => [typeof v === "function" ? v() : v, () => {}],
  },
  "react-dom": { createPortal: (n) => n },
  "./api": mockApi,
  "./remoteApi": remoteApiMod,
  "./Commands": { Commands: "Commands" },
  "./Connections": {
    ConnectionTypeBand: "ConnectionTypeBand",
    TYPE_LABEL: { production: "Production", development: "Development" },
  },
  "./kit": {
    Checkbox: "Checkbox",
    Disclosure: "Disclosure",
    Fields: "Fields",
    StatusPill: "StatusPill",
    useFocusScope: () => {},
  },
  "./service.css": {},
});

// ---- 1. Member inspector gating and profile resolution --------------------

const galeraProfiles = [
  {
    id: "g-1",
    name: "galera-1",
    host: "10.0.0.1",
    port: 3306,
    user: "ops",
    type: "production",
    group: "galera-prod",
    read_only: false,
    topology_identity: { cluster_kind: "galera", wsrep_cluster_uuid: "clust-1", wsrep_node_uuid: "uuid-g1" },
  },
  {
    id: "g-2",
    name: "galera-2",
    host: "10.0.0.2",
    port: 3306,
    user: "ops",
    type: "production",
    group: "galera-prod",
    read_only: false,
    topology_identity: { cluster_kind: "galera", wsrep_cluster_uuid: "clust-1", wsrep_node_uuid: "uuid-g2" },
  },
  {
    id: "g-3",
    name: "galera-3",
    host: "10.0.0.3",
    port: 3306,
    user: "ops",
    type: "production",
    group: "galera-prod",
    read_only: true,
    topology_identity: { cluster_kind: "galera", wsrep_cluster_uuid: "clust-1", wsrep_node_uuid: "uuid-g3" },
  },
];

const galeraReport = {
  available: true,
  kind: "galera",
  cluster: { component: "Primary" },
  members: [
    { key: "g1", name: "galera-1", host: "10.0.0.1", port: 3306, uuid: "uuid-g1", local: true, state: "Synced", actions: [] },
    { key: "g2", name: "galera-2", host: "10.0.0.2", port: 3306, uuid: "uuid-g2", local: false, state: "Synced", actions: [] },
    { key: "g3", name: "galera-3", host: "10.0.0.3", port: 3306, uuid: "uuid-g3", local: false, state: "Synced", actions: [] },
  ],
};

const groupConn = {
  profile_id: "g-1",
  name: "galera-1",
  group_name: "galera-prod",
  read_only: false,
};

const fullLinksState = {
  status: "ready",
  links: [
    { profile_id: "g-1", ssh_connection_id: "ssh-1", ssh_name: "ssh-1", host_key_fingerprint: "SHA256:g1", unit: "mariadb.service", proved_at: "2026-12-08T10:00:00Z", state: "ok" },
    { profile_id: "g-2", ssh_connection_id: "ssh-2", ssh_name: "ssh-2", host_key_fingerprint: "SHA256:g2", unit: "mariadb.service", proved_at: "2026-12-08T10:00:00Z", state: "ok" },
    { profile_id: "g-3", ssh_connection_id: "ssh-3", ssh_name: "ssh-3", host_key_fingerprint: "SHA256:g3", unit: "mariadb.service", proved_at: "2026-12-08T10:00:00Z", state: "ok" },
  ],
};

// 1a. Galera member actions with topology vs standalone connection.
{
  const actions = memberHostActions({
    report: galeraReport,
    member: galeraReport.members[1],
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.deepEqual(
    actions.map((a) => [a.label, a.remoteAction, a.enabled, a.profileId]),
    [
      ["Restart service…", "service_restart", true, "g-2"],
      ["Stop service…", "service_stop", true, "g-2"],
      ["Start / Rejoin…", "galera_rejoin", true, "g-2"],
    ],
  );

  // Standalone connection on local node: Start / Rejoin stays Galera rejoin,
  // disabled with the reason (Service Start refuses a Galera member).
  const standaloneConn = { profile_id: "g-1", name: "galera-1", group_name: "", read_only: false };
  const localStandalone = memberHostActions({
    report: galeraReport,
    member: galeraReport.members[0],
    connection: standaloneConn,
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.equal(localStandalone[2].remoteAction, "galera_rejoin");
  assert.equal(localStandalone[2].enabled, false);
  assert.match(localStandalone[2].why_not, /not opened as a topology/);
  assert.match(localStandalone[2].fix, /Open the node through its saved topology/);
  assert.equal(localStandalone[0].enabled, true, "Restart service stays enabled on a standalone connection");

  // Non-local member on standalone connection stays visible, disabled with switchProfile.
  const remoteStandalone = memberHostActions({
    report: galeraReport,
    member: galeraReport.members[1],
    connection: standaloneConn,
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.equal(remoteStandalone.length, 3);
  for (const act of remoteStandalone) {
    assert.equal(act.enabled, false);
    assert.match(act.why_not, /not galera-2/);
    assert.equal(act.switchProfile?.id, "g-2");
    assert.match(act.fix, /Use galera-2/);
  }
}

// 1b. PXC also gets the 3 Galera host actions; InnoDB Cluster gets Restart member….
{
  const pxcActions = memberHostActions({
    report: { ...galeraReport, kind: "pxc" },
    member: galeraReport.members[0],
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.deepEqual(pxcActions.map((a) => a.label), ["Restart service…", "Stop service…", "Start / Rejoin…"]);

  const icProfiles = [
    {
      id: "ic-1",
      name: "ic-1",
      host: "10.0.1.1",
      port: 3306,
      user: "ops",
      type: "production",
      group: "ic-prod",
      read_only: false,
      topology_identity: { cluster_kind: "innodb_cluster", server_uuid: "uuid-ic1" },
    },
    {
      id: "ic-2",
      name: "ic-2",
      host: "10.0.1.2",
      port: 3306,
      user: "ops",
      type: "production",
      group: "ic-prod",
      read_only: false,
      topology_identity: { cluster_kind: "innodb_cluster", server_uuid: "uuid-ic2" },
    },
  ];
  const icReport = {
    available: true,
    kind: "innodb_cluster",
    members: [
      { key: "ic1", name: "ic-1", host: "10.0.1.1", port: 3306, uuid: "uuid-ic1", local: true, state: "online", role: "PRIMARY", actions: [] },
      { key: "ic2", name: "ic-2", host: "10.0.1.2", port: 3306, uuid: "uuid-ic2", local: false, state: "online", role: "SECONDARY", actions: [] },
      { key: "rr1", name: "rr-1", host: "10.0.1.3", port: 3306, uuid: "uuid-rr1", local: false, state: "read_replica", role: "READ_REPLICA", actions: [] },
    ],
  };
  const icConn = { profile_id: "ic-1", name: "ic-1", group_name: "ic-prod", read_only: false };
  const icLinks = {
    status: "ready",
    links: [{ profile_id: "ic-2", ssh_connection_id: "ssh-ic2", ssh_name: "ssh-ic2", host_key_fingerprint: "SHA256:ic2", unit: "mysql.service", proved_at: "2026-12-08T10:00:00Z", state: "ok" }],
  };
  const icActions = memberHostActions({
    report: icReport,
    member: icReport.members[1],
    connection: icConn,
    profiles: icProfiles,
    linksState: icLinks,
  });
  assert.equal(icActions.length, 1);
  assert.equal(icActions[0].label, "Restart member…");
  assert.equal(icActions[0].remoteAction, "ic_restart_member");
  assert.equal(icActions[0].enabled, true);
  assert.equal(icActions[0].profileId, "ic-2");

  // Read replica is disabled with a clear message.
  const rrActions = memberHostActions({
    report: icReport,
    member: icReport.members[2],
    connection: icConn,
    profiles: icProfiles,
    linksState: icLinks,
  });
  assert.equal(rrActions.length, 1);
  assert.equal(rrActions[0].enabled, false);
  assert.match(rrActions[0].why_not, /read replica/i);

  // Group Replication without IC or unavailable report returns [].
  assert.deepEqual(
    memberHostActions({
      report: { available: true, kind: "group_replication", members: icReport.members },
      member: icReport.members[0],
      connection: icConn,
      profiles: icProfiles,
      linksState: icLinks,
    }),
    [],
  );
  assert.deepEqual(
    memberHostActions({
      report: { ...icReport, available: false },
      member: icReport.members[0],
      connection: icConn,
      profiles: icProfiles,
      linksState: icLinks,
    }),
    [],
  );
}

// 1c. Unlinked, stale, missing SSH, loading, error, unsaved, read-only, ambiguous, no_profile.
{
  const m2 = galeraReport.members[1];
  const m3 = galeraReport.members[2];

  const noLink = memberHostActions({
    report: galeraReport,
    member: m2,
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: { status: "ready", links: [fullLinksState.links[0]] },
  });
  assert.equal(noLink[0].enabled, false);
  assert.match(noLink[0].why_not, /No SSH connection is linked to galera-2/);
  assert.match(noLink[0].fix, /Open Connections, select galera-2, and link an SSH connection under Remote management/);

  const staleLink = memberHostActions({
    report: galeraReport,
    member: m2,
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: { status: "ready", links: [{ ...fullLinksState.links[1], state: "stale" }] },
  });
  assert.equal(staleLink[0].enabled, false);
  assert.match(staleLink[0].why_not, /changed after its SSH link was saved/);

  const missingSsh = memberHostActions({
    report: galeraReport,
    member: m2,
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: { status: "ready", links: [{ ...fullLinksState.links[1], state: "missing" }] },
  });
  assert.equal(missingSsh[0].enabled, false);
  assert.match(missingSsh[0].why_not, /no longer exists/);

  assert.match(remoteLinkDisabledReason("g-1", "galera-1", { status: "loading", links: [] }).why_not, /Reading Remote management/);
  assert.match(remoteLinkDisabledReason("g-1", "galera-1", { status: "error", links: [], error: "disk read failed" }).why_not, /disk read failed/);

  const readOnlyMember = memberHostActions({
    report: galeraReport,
    member: m3,
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.equal(readOnlyMember[0].enabled, false);
  assert.match(readOnlyMember[0].why_not, /read-only/i);

  const unsavedLocal = memberHostActions({
    report: galeraReport,
    member: galeraReport.members[0],
    connection: { profile_id: "", name: "ad-hoc", group_name: "", read_only: false },
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.equal(unsavedLocal[0].enabled, false);
  assert.match(unsavedLocal[0].why_not, /Save this database connection/);

  // peerProfileId resolves even when actionTarget is absent or uuid differs.
  assert.deepEqual(
    resolveMemberProfile({
      report: galeraReport,
      member: m2,
      connection: groupConn,
      profiles: galeraProfiles,
      peerProfileId: "g-2",
    }),
    { kind: "resolved", profileId: "g-2", profileName: "galera-2", readOnly: false },
  );

  // Duplicate profiles for host:port trigger ambiguous with suggestEditGroup.
  const dupProfiles = [
    ...galeraProfiles,
    { ...galeraProfiles[1], id: "g-2-dup", name: "galera-2-dup", topology_identity: undefined },
  ];
  const ambRes = memberHostActions({
    report: galeraReport,
    member: { ...m2, uuid: "" },
    connection: groupConn,
    profiles: dupProfiles,
    linksState: fullLinksState,
  });
  assert.equal(ambRes[0].enabled, false);
  assert.equal(ambRes[0].suggestEditGroup, true);
  assert.match(ambRes[0].why_not, /galera-2 and galera-2-dup both match/);

  // Missing member profile triggers no_profile with suggestEditGroup.
  const missingMember = memberHostActions({
    report: galeraReport,
    member: { key: "g4", name: "galera-4", host: "10.0.0.4", port: 3306, uuid: "uuid-g4", local: false, state: "Synced" },
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.equal(missingMember[0].enabled, false);
  assert.equal(missingMember[0].suggestEditGroup, true);
  assert.match(missingMember[0].why_not, /No saved connection in topology galera-prod matches galera-4/);
}

// ---- 2. Galera overview gating --------------------------------------------

{
  // Primary + one read_only peer (galeraProfiles[2]) refuses Rolling restart….
  const withReadOnly = galeraOverviewHostActions({
    report: galeraReport,
    connection: groupConn,
    profiles: galeraProfiles,
    linksState: fullLinksState,
  });
  assert.equal(withReadOnly[0].label, "Rolling restart…");
  assert.equal(withReadOnly[0].enabled, false);
  assert.match(withReadOnly[0].why_not, /galera-3 is read-only/);
  assert.equal(withReadOnly[1].label, "Bootstrap Primary…");
  assert.equal(withReadOnly[1].enabled, false);
  assert.match(withReadOnly[1].why_not, /already has a Primary component/);

  // Writable peers + all linked enables Rolling restart… on Primary.
  const rwProfiles = galeraProfiles.map((p) => ({ ...p, read_only: false }));
  const readyOverview = galeraOverviewHostActions({
    report: galeraReport,
    connection: groupConn,
    profiles: rwProfiles,
    linksState: fullLinksState,
  });
  assert.equal(readyOverview[0].enabled, true);
  assert.equal(readyOverview[0].remoteAction, "galera_rolling_restart");
  assert.equal(readyOverview[0].profileId, "g-1");
  assert.equal(readyOverview[0].profileName, "galera-prod");
  assert.equal(readyOverview[1].enabled, false);

  // Missing SSH link on galera-3 disables Rolling restart… and names galera-3.
  const partialLinks = {
    status: "ready",
    links: fullLinksState.links.slice(0, 2),
  };
  const missingOverview = galeraOverviewHostActions({
    report: galeraReport,
    connection: groupConn,
    profiles: rwProfiles,
    linksState: partialLinks,
  });
  assert.equal(missingOverview[0].enabled, false);
  assert.equal(missingOverview[0].suggestEditGroup, true);
  assert.match(missingOverview[0].why_not, /missing on galera-3/);

  // Non-Primary enables Bootstrap Primary… -> Recovery advisor, disables Rolling restart….
  const nonPrimaryOverview = galeraOverviewHostActions({
    report: { ...galeraReport, cluster: { component: "Non-Primary" } },
    connection: groupConn,
    profiles: rwProfiles,
    linksState: fullLinksState,
  });
  assert.equal(nonPrimaryOverview[0].enabled, false);
  assert.equal(nonPrimaryOverview[0].suggestRecovery, true);
  assert.match(nonPrimaryOverview[0].why_not, /Non-Primary/);
  assert.equal(nonPrimaryOverview[1].enabled, true);
  assert.equal(nonPrimaryOverview[1].remoteAction, "open_recovery");
  assert.equal(nonPrimaryOverview[1].suggestRecovery, true);

  // Known Galera topology helper for stopped-cluster fallback button.
  assert.equal(isKnownGaleraTopology("galera-prod", rwProfiles), true);
  assert.equal(isKnownGaleraTopology("other", rwProfiles), false);
}

// ---- 3. Request shapes and RemoteActionSheet polish -----------------------

const rollingPlan = {
  schema: "remote-action-plan-1.0",
  action: "galera_rolling_restart",
  label: "Rolling restart Galera cluster",
  profile_id: "g-1",
  profile_name: "galera-1",
  ssh_connection_id: "ssh-1",
  ssh_target: "ops@10.0.0.1:22",
  host_key_fingerprint: "SHA256:g1",
  unit: "mariadb.service",
  sudo: { ok: true, matched_command: "sudo -n -- systemctl restart mariadb.service", line: "ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart mariadb.service" },
  proof: { mode: "live", status: "proved", detail: "Matched live node identity." },
  commands: [
    { profile_id: "g-1", profile_name: "galera-1", unit: "mariadb.service", argv: ["sudo", "-n", "--", "systemctl", "restart", "mariadb.service"], command: "sudo -n -- systemctl restart mariadb.service" },
    { profile_id: "g-2", profile_name: "galera-2", unit: "mariadb.service", argv: ["sudo", "-n", "--", "systemctl", "restart", "mariadb.service"], command: "sudo -n -- systemctl restart mariadb.service" },
    { profile_id: "g-3", profile_name: "galera-3", unit: "mariadb.service", argv: ["sudo", "-n", "--", "systemctl", "restart", "mariadb.service"], command: "sudo -n -- systemctl restart mariadb.service" },
  ],
  cluster_impact: {
    kind: "galera",
    action: "galera_rolling_restart",
    quorum_before: true,
    quorum_after: true,
    nodes: [
      { profile_id: "g-1", profile_name: "galera-1", unit: "mariadb.service", ssh_target: "ops@10.0.0.1:22", host_key_fingerprint: "SHA256:g1" },
      { profile_id: "g-2", profile_name: "galera-2", unit: "mariadb.service", ssh_target: "ops@10.0.0.2:22", host_key_fingerprint: "SHA256:g2" },
      { profile_id: "g-3", profile_name: "galera-3", unit: "mariadb.service", ssh_target: "ops@10.0.0.3:22", host_key_fingerprint: "SHA256:g3" },
    ],
  },
  typed_guard: "galera-prod",
  review_token: "tok-rolling-1",
  progress_id: "c".repeat(32),
  warnings: ["Wait for each node to return to Synced before moving on."],
  policy: { kind: "production", requires_typed_confirmation: true, text: "Type the connection name to confirm." },
};

// 3a. Helper checks: duplicate guard detection and rolling summary.
assert.equal(sheetHelpers.isDuplicateTypedGuardPolicyText("Type the connection name to confirm.", "galera-prod"), true);
assert.equal(sheetHelpers.isDuplicateTypedGuardPolicyText("Type galera-prod to confirm.", "galera-prod"), true);
assert.equal(sheetHelpers.isDuplicateTypedGuardPolicyText("Production change. Confirm every step.", "galera-prod"), false);
assert.equal(sheetHelpers.isDuplicateTypedGuardPolicyText("Type the connection name to confirm.", null), false);

assert.equal(sheetHelpers.canConfirmRemoteAction({ plan: rollingPlan, typed: "galera-1", ackChecked: false, running: false }), false);
assert.equal(sheetHelpers.canConfirmRemoteAction({ plan: rollingPlan, typed: "galera-prod", ackChecked: false, running: false }), true);
assert.equal(sheetHelpers.canConfirmRemoteAction({ plan: { ...rollingPlan, typed_guard: null }, typed: "", ackChecked: false, running: false }), true);

{
  const partialResult = {
    schema: "remote-action-result-1.0",
    action: "galera_rolling_restart",
    status: "partial",
    outcome: "partial",
    message: "galera-2 failed to rejoin Primary; stopped before galera-3.",
    audit_id: 77,
    progress_id: "c".repeat(32),
    steps: [
      { profile_id: "g-1", unit: "mariadb.service", command: "sudo -n -- systemctl restart mariadb.service", exit_code: 0, outcome: "ok", output: "", truncated: false, reason: null, verification: { state: "verified", detail: "Primary Synced", cluster_status: "Primary", local_state: 4 } },
      { profile_id: "g-2", unit: "mariadb.service", command: "sudo -n -- systemctl restart mariadb.service", exit_code: 1, outcome: "error", output: "", truncated: false, reason: "systemctl exited 1", verification: null },
      { profile_id: "g-3", unit: "mariadb.service", command: "sudo -n -- systemctl restart mariadb.service", exit_code: null, outcome: "not_sent", output: "", truncated: false, reason: "Stopped after galera-2 failed.", verification: null },
    ],
    after_report: null,
  };
  const summary = sheetHelpers.summarizeRollingResult(rollingPlan, partialResult);
  assert.deepEqual(summary.ranNodes.map((n) => n.profile_name), ["galera-1", "galera-2"]);
  assert.deepEqual(summary.unknownNodes.map((n) => n.profile_name), []);
  assert.deepEqual(summary.notSentNodes.map((n) => n.profile_name), ["galera-3"]);
  assert.match(summary.ranNodes[1].statusLabel, /failed \(exit 1\)/);
  assert.match(summary.notSentNodes[0].reason, /Stopped after galera-2 failed/);
}

// 3b. Request shapes across all cluster host action verbs + bootstrap options.
{
  apiCalls.length = 0;
  for (const [profileId, action] of [
    ["g-2", "galera_rejoin"],
    ["g-1", "galera_rolling_restart"],
    ["g-1", "galera_bootstrap"],
    ["ic-2", "ic_restart_member"],
    ["g-1", "service_restart"],
    ["g-1", "service_stop"],
  ]) {
    await remoteApiMod.remoteActionPlan({ connection: groupConn, profile_id: profileId, action, options: {} });
    assert.equal(apiCalls.at(-1).path, "remote/action/plan");
    assert.equal(apiCalls.at(-1).body.profile_id, profileId);
    assert.equal(apiCalls.at(-1).body.action, action);
    assert.deepEqual(apiCalls.at(-1).body.options, {});
  }
  await remoteApiMod.remoteActionRun({
    connection: groupConn,
    plan: { ...rollingPlan, action: "galera_bootstrap" },
    review_token: "tok-boot-1",
    typed: "galera-prod",
    progress_id: "d".repeat(32),
    options: { ack: "no_separate_bootstrap" },
  });
  assert.equal(apiCalls.at(-1).path, "remote/action/run");
  assert.deepEqual(apiCalls.at(-1).body.options, { ack: "no_separate_bootstrap" });
}

// 3c. Mount RemoteActionSheet to verify:
//     - warnings appear before typed guard and duplicate policy.text is suppressed,
//     - non-duplicate policy.text still renders before typed guard,
//     - HTTP 500 RunOutcomeUnknown on rolling restart fetches live/action/progress and summarizes nodes.
async function mountSheet({ plan, conn = { profile_id: "g-1", name: "galera-1", host: "10.0.0.1", port: 3306, user: "ops", type: "production", group_name: "galera-prod", read_only: false }, runImpl, progressImpl }) {
  const posted = [];
  const doneResults = [];
  const jsxSource = (
    await transformWithEsbuild(sheetSrc, "RemoteActionSheet.tsx", {
      loader: "tsx",
      format: "cjs",
      target: "es2020",
      jsx: "transform",
      jsxFactory: "jsx",
      jsxFragment: "Fragment",
      tsconfigRaw: { compilerOptions: { jsx: "react" } },
    })
  ).code;

  const slots = [];
  const effects = [];
  let cursor = 0;
  const ctx = {
    module: { exports: {} },
    exports: {},
    window: {
      setInterval: () => 1,
      clearInterval: () => {},
      setTimeout: () => 1,
      dispatchEvent: () => {},
      CustomEvent: function CustomEvent(type, init) {
        this.type = type;
        this.detail = init?.detail;
      },
    },
    document: { body: "body" },
    Date,
    jsx: (type, props, ...children) => ({ type, props: { ...props, children } }),
    Fragment: "fragment",
    require(id) {
      if (id === "react") {
        return {
          useState(initial) {
            const i = cursor++;
            if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial;
            return [slots[i], (val) => { slots[i] = typeof val === "function" ? val(slots[i]) : val; }];
          },
          useRef(initial) {
            const i = cursor++;
            if (!(i in slots)) slots[i] = { current: initial };
            return slots[i];
          },
          useId() {
            const i = cursor++;
            if (!(i in slots)) slots[i] = `uid-${i}`;
            return slots[i];
          },
          useEffect(effect, deps) {
            const i = cursor++;
            const prev = slots[i];
            const changed = !prev || !deps || deps.some((v, idx) => v !== prev.deps[idx]);
            if (changed) {
              slots[i] = { deps: deps || [], cleanup: prev?.cleanup };
              effects.push(() => {
                prev?.cleanup?.();
                slots[i].cleanup = effect();
              });
            }
          },
        };
      }
      if (id === "react-dom") return { createPortal: (n) => n };
      if (id === "./api") {
        return {
          ApiError,
          api: async (path, body) => {
            posted.push({ path, body });
            if (path === "remote/action/run") return runImpl(body);
            if (path === "live/action/progress") return progressImpl ? progressImpl(body) : { found: false };
            return {};
          },
          revokeReview: () => {},
        };
      }
      if (id === "./remoteApi") {
        return compileModule(remoteApiSrc, "remoteApi.ts", {
          "./api": {
            ApiError,
            api: async (path, body) => {
              posted.push({ path, body });
              if (path === "remote/action/run") return runImpl(body);
              if (path === "live/action/progress") return progressImpl ? progressImpl(body) : { found: false };
              return {};
            },
          },
        });
      }
      if (id === "./Commands") return { Commands: "Commands" };
      if (id === "./Connections") {
        return {
          ConnectionTypeBand: "ConnectionTypeBand",
          TYPE_LABEL: { production: "Production", development: "Development" },
        };
      }
      if (id === "./kit") {
        return { Checkbox: "Checkbox", Disclosure: "Disclosure", Fields: "Fields", StatusPill: "StatusPill", useFocusScope: () => {} };
      }
      if (id === "./service.css") return {};
      throw new Error(`Unexpected require(${id})`);
    },
  };
  vm.runInNewContext(jsxSource, ctx);
  const Component = ctx.module.exports.RemoteActionSheet;
  function render(overridePlan = plan, blocked = "") {
    cursor = 0;
    const tree = Component({
      plan: overridePlan,
      connection: conn,
      blocked,
      onDone: (r) => doneResults.push(r),
      onClose: () => {},
    });
    while (effects.length) effects.shift()();
    return tree;
  }
  function unmount() {
    for (const slot of slots) {
      if (slot && typeof slot.cleanup === "function") slot.cleanup();
    }
  }
  function findAll(node, pred, out = []) {
    if (!node || typeof node !== "object") return out;
    if (Array.isArray(node)) {
      for (const item of node) findAll(item, pred, out);
      return out;
    }
    if (pred(node)) out.push(node);
    if (node.props?.children) findAll(node.props.children, pred, out);
    return out;
  }
  function textOf(node) {
    if (node === null || node === undefined || typeof node === "boolean") return "";
    if (typeof node === "string" || typeof node === "number") return String(node);
    if (Array.isArray(node)) return node.map(textOf).join(" ");
    if (typeof node === "object" && node.props) {
      const parts = [];
      if (node.props.label) parts.push(String(node.props.label));
      if (Array.isArray(node.props.rows)) {
        for (const r of node.props.rows) {
          if (Array.isArray(r)) parts.push(r.map(textOf).join(" "));
        }
      }
      if (node.props.children) parts.push(textOf(node.props.children));
      return parts.join(" ");
    }
    return "";
  }
  return { render, unmount, findAll, textOf, posted, doneResults };
}

{
  const h = await mountSheet({
    plan: rollingPlan,
    runImpl: async () => {
      throw new ApiError("Connection closed while restarting galera-2", 500, {
        status: "unknown",
        outcome: "unknown",
        audit_id: 88,
        progress_id: "c".repeat(32),
      });
    },
    progressImpl: async () => ({
      found: true,
      phase: "finished",
      states: ["done", "unknown", "not_sent"],
      outcome: "unknown",
    }),
  });
  let tree = h.render(rollingPlan, "Blocked check stays above typed guard.");
  const norm = (s) => s.replace(/\s+/g, " ").trim();
  const txt = norm(h.textOf(tree));
  assert.equal(txt.includes("Type the connection name to confirm."), false, "duplicate policy.text is suppressed");
  assert.match(txt, /Type galera-prod to confirm/);
  const warnPos = txt.indexOf("Wait for each node to return to Synced");
  const blockedPos = txt.indexOf("Blocked check stays above typed guard.");
  const guardPos = txt.indexOf("Type galera-prod to confirm");
  assert.ok(blockedPos >= 0 && warnPos > blockedPos && guardPos > warnPos, "blocked -> warnings -> typed guard ordering");

  // Non-duplicate policy.text is kept before typed guard.
  const customPolicyPlan = {
    ...rollingPlan,
    policy: { kind: "production", requires_typed_confirmation: true, text: "Cluster maintenance window required." },
  };
  const txtCustom = norm(h.textOf(h.render(customPolicyPlan)));
  assert.ok(
    txtCustom.indexOf("Wait for each node to return to Synced") < txtCustom.indexOf("Cluster maintenance window required.") &&
      txtCustom.indexOf("Cluster maintenance window required.") < txtCustom.indexOf("Type galera-prod to confirm"),
    "warnings -> non-duplicate policy -> typed guard",
  );

  // Confirm with topology name "galera-prod" and handle HTTP 500 RunOutcomeUnknown + progress states.
  tree = h.render(rollingPlan);
  h.findAll(tree, (n) => n.type === "input")[0].props.onChange({ target: { value: "galera-prod" } });
  tree = h.render(rollingPlan);
  const confirmBtn = h.findAll(tree, (n) => n.type === "button" && h.textOf(n).includes("Rolling restart"))[0];
  assert.equal(confirmBtn.props.disabled, false);
  confirmBtn.props.onClick();
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  tree = h.render(rollingPlan);

  assert.equal(h.posted.some((p) => p.path === "live/action/progress"), true, "HTTP 500 queries progress for partial rolling steps");
  assert.equal(h.doneResults.length, 1);
  assert.deepEqual(
    h.doneResults[0].steps.map((s) => s.outcome),
    ["ok", "unknown", "not_sent"],
  );
  const resultText = h.textOf(tree);
  assert.match(resultText, /Rolling restart summary/);
  assert.match(resultText, /Ran galera-1 \(Ran:/);
  assert.match(resultText, /Outcome unknown galera-2/);
  assert.match(resultText, /Did not run galera-3 \(Stopped before this node/);
  h.unmount();
}

// OPUS N3. The persistent host outcome mark in Cluster checks a failed verification
// first: ic_restart_member returns status done with outcome failed, and Phase 2
// returns status failed; both show Failed.
{
  const step = (state) => ({
    profile_id: "n2",
    unit: "mysqld.service",
    command: "sudo -n -- systemctl restart mysqld.service",
    exit_code: 0,
    outcome: "ok",
    output: "",
    truncated: false,
    reason: null,
    verification: state ? { state, detail: `verification ${state}` } : null,
  });
  const result = (action, status, outcome, states) => ({
    schema: "remote-action-result-1.0",
    action,
    status,
    outcome,
    message: "m",
    audit_id: 51,
    progress_id: "b".repeat(32),
    steps: states.map(step),
    after_report: null,
  });
  assert.equal(typeof clusterPlaceMod.hostOutcomeMark, "function", "ClusterPlace exports hostOutcomeMark");
  for (const [label, r, tone, text] of [
    ["ic_restart_member failed verification", result("ic_restart_member", "done", "failed", ["failed"]), "problem", "Failed"],
    ["Phase 2 failed verification", result("service_restart", "failed", "failed", ["failed"]), "problem", "Failed"],
    ["failed beats joining", result("galera_rolling_restart", "done", "ok", ["joining", "failed"]), "problem", "Failed"],
    ["joining", result("galera_rejoin", "done", "ok", ["joining"]), "watch", "Done (still syncing)"],
    ["timeout", result("ic_restart_member", "done", "timeout", ["timeout"]), "watch", "Done (not fully verified)"],
    ["verified", result("ic_restart_member", "done", "ok", ["verified"]), "ok", "Done"],
    ["partial", result("galera_rolling_restart", "partial", "timeout", ["verified", "timeout"]), "problem", "Partial"],
    ["partial with a failed node keeps Partial, as the sheet does", result("galera_rolling_restart", "partial", "failed", ["verified", "failed"]), "problem", "Partial"],
    ["unknown", result("ic_restart_member", "unknown", "unknown", [null]), "watch", "Outcome unknown"],
  ]) {
    const mark = clusterPlaceMod.hostOutcomeMark(r);
    assert.equal(mark.tone, tone, `${label}: tone`);
    assert.equal(mark.label, text, `${label}: label`);
  }
}

// Assert no em dashes were introduced in remote/cluster host-action modules or this test.
const thisSrc = await fs.readFile(new URL(import.meta.url), "utf8");
for (const [name, text] of [
  ["remoteApi.ts", remoteApiSrc],
  ["clusterApi.ts", clusterApiSrc],
  ["RemoteActionSheet.tsx", sheetSrc],
  ["cluster-remote-actions-unit.mjs", thisSrc],
]) {
  assert.equal(text.includes("\u2014"), false, `${name} contains an em dash`);
}

console.log("cluster-remote-actions-unit: ok");
