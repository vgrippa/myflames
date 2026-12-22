// Remote management phase 1 (read-only): Server > Setup > Service view and the
// saved connection form's Remote management section (<details data-section="remote">).
// Uses the real Python workspace server on a throwaway store for session and
// shell state, while mocking /api/remote/*, /api/ssh/connections/list,
// /api/profiles/list and /api/connect against contract revision 2 with exact
// request-key validation (a client key drift fails the suite).
// Covers: all ten backend-generated remote-service-1.0 fixture states
// (ready+proved MySQL performance_schema, ready+proved MariaDB pid_file,
// ready+warning, ready+failed pid differs, sudo denied, sudo missing, no_link,
// invalid_link, ssh_error host_key_unknown, not_systemd), read on open once per
// connection and on Refresh with busy feedback, no restart/start/stop buttons,
// facts and on-demand proof checks disclosure, copyable sudoers line,
// navigation from empty/error states to Remote management and File transfer,
// unsaved connection message, suggestion pre-selection (same_host and
// tunnel_host) without auto-save, Check busy state and unit datalist, Save link
// and Remove link with expect_revision and 409 revision_changed reload,
// Topology GroupServerPicker member routing, keyboard reachability, and light/
// dark layout at 1440 px and 720 px with zero horizontal overflow.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { layoutMatrix, openConnectionPicker } from "./chrome-helpers.mjs";
import { connectionAction } from "./connection-helpers.mjs";
import { load, open, pause } from "./perf-harness.mjs";

const RMUI_SHOTS_DIR = fileURLToPath(new URL("../../../local/rel371/shots-rmui", import.meta.url));

const FIXTURES = {
  readyProved: await load("remote-service-ready-proved.json"),
  readyProvedMariadb: await load("remote-service-ready-proved-mariadb.json"),
  readyWarning: await load("remote-service-ready-warning.json"),
  readyWarningHostname: await load("remote-service-ready-warning-hostname.json"),
  readyFailed: await load("remote-service-ready-failed.json"),
  sudoDenied: await load("remote-service-sudo-denied.json"),
  sudoMissing: await load("remote-service-sudo-missing.json"),
  noLink: await load("remote-service-no-link.json"),
  invalidLink: await load("remote-service-invalid-link.json"),
  sshErrorHostKeyUnknown: await load("remote-service-ssh-error-host-key-unknown.json"),
  notSystemd: await load("remote-service-not-systemd.json"),
};

const SSH_DB1_ID = FIXTURES.readyProved.ssh.id;
const SSH_BASTION_ID = "22222222222222222222222222222222";

const baseProfile = {
  port: 3306,
  user: "reader",
  database: "",
  ssl_mode: "PREFERRED",
  ssl_ca: "",
  read_only: false,
  remember_password: true,
  has_saved_password: true,
  secret_backend: "vault",
  secret_backend_label: "myflames encrypted vault",
};
const profiles = [
  { ...baseProfile, id: "p-db1", name: "db1-prod", host: "db1.example", type: "production", group: "prod-topo" },
  { ...baseProfile, id: "p-db2", name: "db2-prod", host: "db2.example", type: "production", group: "prod-topo" },
  { ...baseProfile, id: "p-tunnel", name: "tunnel-db", host: "127.0.0.1", ssh_host: "bastion.example", type: "development", group: "" },
];

const sshConnectionsList = [
  {
    id: SSH_DB1_ID,
    name: "db1-host",
    host: "db1.example",
    port: 22,
    user: "operator",
    auth: "agent",
    key_path: "",
    has_secret: false,
    remote_dir: "",
    local_dir: "",
    updated: "2026-12-06T12:00:00Z",
  },
  {
    id: SSH_BASTION_ID,
    name: "bastion-host",
    host: "bastion.example",
    port: 22,
    user: "ops",
    auth: "agent",
    key_path: "",
    has_secret: false,
    remote_dir: "",
    local_dir: "",
    updated: "2026-12-06T12:00:00Z",
  },
];

// Exact key allowlists matching contract revisions 2-3 and remote-action-1.0.
const CONTRACT_KEYS = {
  "/api/remote/access/get": ["profile_id"],
  "/api/remote/access/save": ["expect_revision", "profile_id", "ssh_connection_id", "unit"],
  "/api/remote/access/delete": ["expect_revision", "profile_id"],
  "/api/remote/service": ["connection"],
  "/api/remote/check": ["profile_id"],
  "/api/remote/action/plan": ["action", "connection", "options", "profile_id"],
  "/api/remote/action/run": ["action", "connection", "options", "profile_id", "progress_id", "review_token", "typed"],
  "/api/remote/action/cancel": ["connection", "profile_id", "progress_id"],
  "/api/remote/action/acknowledge": ["connection", "profile_id"],
  "/api/review/revoke": ["review_token"],
};

function assertExactKeys(pathname, body) {
  const expected = CONTRACT_KEYS[pathname];
  const actual = Object.keys(body || {}).sort();
  assert.deepEqual(actual, expected, `${pathname}: expected exact keys ${expected.join(", ")}, got ${actual.join(", ")}`);
}

// Mutable remote access store by profile_id for form tests.
const remoteStore = new Map();
const suggestionsByProfile = {
  "p-db1": [{ ssh_connection_id: SSH_DB1_ID, name: "db1-host", reason: "same_host" }],
  "p-tunnel": [{ ssh_connection_id: SSH_BASTION_ID, name: "bastion-host", reason: "tunnel_host" }],
};

const calls = {
  accessGet: [],
  accessSave: [],
  accessDelete: [],
  check: [],
  service: [],
  actionPlan: [],
  actionRun: [],
  actionCancel: [],
  actionAck: [],
  reviewRevoke: [],
};

let nextCheckReply = FIXTURES.readyProved;
let checkDelay = 150;
let saveDelay = 80;
let forceSaveConflict = false;
let forceDeleteConflict = false;
let nextActionPlanReply = null;
let nextActionRunHandler = null;
let nextProgressReply = {
  schema_version: "1.0",
  phase: "sending",
  states: ["sent"],
  status: null,
  elapsed_s: 1,
  waiting_s: 1,
  timeout_s: 180,
};

function makeService11Report(base, {
  restartEnabled = true,
  stopEnabled = false,
  startEnabled = false,
  stopSudoers = null,
  mainPid = base.service?.main_pid ?? 104,
} = {}) {
  const unit = base.unit || "mysql.service";
  const sudoLine =
    stopSudoers ||
    `operator ALL=(root) NOPASSWD: /usr/bin/systemctl restart ${unit}, /usr/bin/systemctl start ${unit}, /usr/bin/systemctl stop ${unit}, /usr/bin/systemctl start --no-block ${unit}`;
  return {
    ...base,
    schema: "remote-service-1.1",
    service: base.service ? { ...base.service, main_pid: mainPid } : null,
    sudo: {
      ...base.sudo,
      verbs: {
        restart: { status: restartEnabled ? "ok" : "denied", detail: "restart check", sudoers_line: sudoLine },
        start: { status: "ok", detail: "start check", sudoers_line: sudoLine },
        stop: { status: stopEnabled ? "ok" : "denied", detail: stopEnabled ? "stop check" : `operator cannot run systemctl stop ${unit} through sudo without a password on this host.`, sudoers_line: sudoLine },
      },
    },
    last_proved: {
      proved_at: "2026-12-08T19:00:00+00:00",
      unit,
      ssh_connection_id: SSH_DB1_ID,
      host_key_fingerprint: "SHA256:FakeHostKeyFingerprintForTests",
      hostname: "db1",
      valid: true,
    },
    actions: [
      {
        id: "service_restart",
        label: "Restart…",
        scope: "service",
        danger: true,
        description: "Restart this systemd database service via passwordless sudo.",
        enabled: restartEnabled,
        why_not: restartEnabled ? null : "Cannot restart right now.",
        fix: restartEnabled ? null : "Resolve blockers first.",
        sudoers_line: restartEnabled ? null : sudoLine,
      },
      {
        id: "service_stop",
        label: "Stop…",
        scope: "service",
        danger: true,
        description: "Stop this systemd database service via passwordless sudo.",
        enabled: stopEnabled,
        why_not: stopEnabled ? null : `operator cannot run systemctl stop ${unit} through sudo without a password on this host.`,
        fix: stopEnabled ? null : `Grant passwordless sudo for systemctl stop ${unit} on this host.`,
        sudoers_line: stopEnabled ? null : sudoLine,
      },
      {
        id: "service_start",
        label: "Start…",
        scope: "service",
        danger: true,
        description: "Start this stopped systemd database service via passwordless sudo.",
        enabled: startEnabled,
        why_not: startEnabled ? null : "The database service is already running.",
        fix: startEnabled ? null : "Use Restart or Stop instead.",
        sudoers_line: null,
      },
    ],
  };
}

function makePlanResponse({
  action = "service_restart",
  token = "tok-rmui-1",
  progressId = "a".repeat(32),
  typedGuard = "db1-prod",
  mainPid = 104,
} = {}) {
  return {
    schema: "remote-action-plan-1.0",
    action,
    label: action === "service_stop" ? "Stop service" : action === "service_start" ? "Start service" : "Restart service",
    danger: true,
    profile_id: "p-db1",
    profile_name: "db1-prod",
    unit: "mysql.service",
    ssh_target: "operator@db1.example:22",
    host_key_fingerprint: "SHA256:FakeHostKeyFingerprintForTests",
    runs_as: "root via sudo -n",
    commands: [
      {
        profile_id: "p-db1",
        profile_name: "db1-prod",
        unit: "mysql.service",
        argv: ["sudo", "-n", "--", "systemctl", "restart", "mysql.service"],
        command: "sudo -n -- systemctl restart mysql.service",
      },
    ],
    proof: {
      mode: "live",
      status: "proved",
      detail: "The process ID and service start time identify the SQL server on this host.",
      main_pid: mainPid,
      started_at: "2026-12-06T19:59:23+00:00",
      fragment_path: "/usr/lib/systemd/system/mysql.service",
      timeout_stop_s: 90,
      timeout_start_s: 600,
      checks: FIXTURES.readyProved.proof.checks,
    },
    sudo: {
      status: "ok",
      verb: "restart",
      detail: "operator can run systemctl restart mysql.service through sudo without a password on this host.",
      sudoers_line: FIXTURES.readyProved.sudo.sudoers_line,
      matched_command: "/usr/bin/systemctl restart mysql.service",
    },
    cluster_impact: {
      kind: "galera",
      cluster_size: 3,
      weight_before: 3,
      weight_after: 2,
      quorum_before: true,
      quorum_after: true,
      primary_failover: false,
    },
    warnings: ["Restarting briefly interrupts connections on db1-prod."],
    typed_guard: typedGuard,
    progress_id: progressId,
    review_token: token,
    expires_in: 300,
    policy: {
      action: "confirm",
      kind: "risky",
      category: "remote_service_action",
      connection_type: "production",
      read_only: false,
      tone: "danger",
      title: "Production",
      text: "Type the connection name to confirm.",
    },
  };
}

const h = await open("/api/remote/service", "remote-service", {
  "/api/profiles/list": () => ({
    status: 200,
    body: {
      items: profiles,
      secret_store: { backend: "vault", label: "myflames encrypted vault", available: true },
    },
  }),
  "/api/connect": (body) => {
    const name = typeof body.group_name === "string" ? body.group_name.trim() : "";
    const members = profiles.filter((p) => (p.group || "") === name);
    const active = members.find((m) => m.id === body.active_member_profile_id) || members[0];
    return {
      status: 200,
      body: {
        version: "8.0.46",
        engine: "mysql",
        flavor: "mysql",
        product: "MySQL",
        databases: ["app"],
        schemas: ["app"],
        group_connection: {
          group_name: name,
          effective_safety: { type: "production", read_only: false },
          active_member_profile_id: active.id,
          primary_profile_id: members[0].id,
          members: members.map((m, idx) => ({
            profile_id: m.id,
            profile_name: m.name,
            host: m.host,
            port: m.port,
            safety: { type: m.type, read_only: false },
            server_uuid: null,
            role: idx === 0 ? "PRIMARY" : "SECONDARY",
            state: null,
            reachable: true,
          })),
        },
      },
    };
  },
  "/api/ssh/connections/list": () => ({
    status: 200,
    body: { connections: sshConnectionsList, known_hosts_file: "/tmp/known_hosts" },
  }),
  "/api/remote/access/get": (body) => {
    assertExactKeys("/api/remote/access/get", body);
    calls.accessGet.push(body);
    const access = remoteStore.get(body.profile_id) || null;
    const suggestions = suggestionsByProfile[body.profile_id] || [];
    return { status: 200, body: { access, suggestions } };
  },
  "/api/remote/access/save": (body) => {
    assertExactKeys("/api/remote/access/save", body);
    calls.accessSave.push(body);
    if (forceSaveConflict) {
      forceSaveConflict = false;
      const existing = remoteStore.get(body.profile_id);
      const sshId = existing?.ssh_connection_id || SSH_DB1_ID;
      const ssh = sshConnectionsList.find((c) => c.id === sshId);
      const bumped = {
        profile_id: body.profile_id,
        ssh_connection_id: sshId,
        ssh_name: ssh ? ssh.name : "db1-host",
        unit: "mariadb.service",
        revision: (existing?.revision || 1) + 1,
        valid: true,
      };
      remoteStore.set(body.profile_id, bumped);
      return { status: 409, delay: saveDelay, body: { error: "The remote management link changed elsewhere.", code: "revision_changed" } };
    }
    const ssh = sshConnectionsList.find((c) => c.id === body.ssh_connection_id);
    const prev = remoteStore.get(body.profile_id);
    const next = {
      profile_id: body.profile_id,
      ssh_connection_id: body.ssh_connection_id,
      ssh_name: ssh ? ssh.name : null,
      unit: body.unit,
      revision: (prev?.revision || 0) + 1,
      valid: true,
    };
    remoteStore.set(body.profile_id, next);
    return { status: 200, delay: saveDelay, body: { access: next } };
  },
  "/api/remote/access/delete": (body) => {
    assertExactKeys("/api/remote/access/delete", body);
    calls.accessDelete.push(body);
    if (forceDeleteConflict) {
      forceDeleteConflict = false;
      const existing = remoteStore.get(body.profile_id);
      if (existing) {
        remoteStore.set(body.profile_id, { ...existing, revision: existing.revision + 1 });
      }
      return { status: 409, body: { error: "The remote management link changed elsewhere.", code: "revision_changed" } };
    }
    remoteStore.delete(body.profile_id);
    return { status: 200, body: { deleted: true } };
  },
  "/api/remote/check": (body) => {
    assertExactKeys("/api/remote/check", body);
    calls.check.push(body);
    return { status: 200, delay: checkDelay, body: nextCheckReply };
  },
  "/api/remote/action/plan": (body) => {
    assertExactKeys("/api/remote/action/plan", body);
    calls.actionPlan.push(body);
    return nextActionPlanReply ? nextActionPlanReply(body) : { status: 200, body: makePlanResponse() };
  },
  "/api/remote/action/run": (body, request) => {
    assertExactKeys("/api/remote/action/run", body);
    calls.actionRun.push(body);
    if (nextActionRunHandler) return nextActionRunHandler(body, request);
    return {
      status: 200,
      body: {
        schema: "remote-action-result-1.0",
        action: body.action,
        status: "done",
        outcome: "ok",
        message: "Restarted mysql.service and re-proved.",
        audit_id: "audit-1",
        progress_id: body.progress_id,
        steps: [
          {
            profile_id: body.profile_id,
            unit: "mysql.service",
            command: "sudo -n -- systemctl restart mysql.service",
            exit_code: 0,
            outcome: "ok",
            output: "",
            truncated: false,
            reason: null,
            verification: {
              state: "verified",
              active_state: "active",
              sub_state: "running",
              main_pid: 208,
              started_at: "2026-12-08T20:10:00+00:00",
              sql_answered: true,
              proof_status: "proved",
              cluster_status: "Primary",
              local_state: 4,
              cluster_size: 3,
            },
          },
        ],
        after_report: null,
      },
    };
  },
  "/api/remote/action/cancel": (body) => {
    assertExactKeys("/api/remote/action/cancel", body);
    calls.actionCancel.push(body);
    return { status: 200, body: { cancelled: true } };
  },
  "/api/remote/action/acknowledge": (body) => {
    assertExactKeys("/api/remote/action/acknowledge", body);
    calls.actionAck.push(body);
    return { status: 200, body: { acknowledged: true, audit_id: "audit-ack-1" } };
  },
  "/api/review/revoke": (body) => {
    assertExactKeys("/api/review/revoke", body);
    calls.reviewRevoke.push(body);
    return { status: 200, body: { revoked: true } };
  },
  "/api/live/action/progress": () => ({
    status: 200,
    body: nextProgressReply,
  }),
  "/api/live/readiness": () => ({
    status: 200,
    body: {
      engine: "mysql",
      flavor: "mysql",
      product: "MySQL",
      version: "8.0.46",
      read_only: false,
      super_read_only: false,
      performance_schema: true,
      replica: false,
      group_member: null,
      galera_member: null,
      privileges: {},
      actions: {},
      notes: [],
      checked_at: "2026-12-06T20:01:03Z",
    },
  }),
}, { list: "docked", fallback: { status: 200, body: FIXTURES.readyProved } });

const { page, state, text } = h;
const view = '.server-view[data-view="service"]';

async function waitServiceReady(predicate, arg) {
  await page.waitForFunction(predicate, {}, arg);
}

async function refreshServiceWith(fixture, delayMs = 0) {
  state.delay = delayMs;
  state.queue.length = 0;
  state.queue.push({ status: 200, body: fixture });
  const before = state.seen.length;
  await page.click(`${view} .view-toolbar .view-refresh > button:first-of-type`);
  if (delayMs > 0) {
    await page.waitForFunction((sel) => {
      const btn = document.querySelector(`${sel} .view-toolbar .view-refresh > button:first-of-type`);
      return btn?.getAttribute("aria-busy") === "true";
    }, {}, view);
  }
  for (let i = 0; i < 100 && state.seen.length <= before; i++) await pause(25);
  await page.waitForFunction((sel) => !document.querySelector(`${sel} .view-toolbar .view-refresh > button:first-of-type[aria-busy="true"]`), {}, view);
  state.delay = 0;
  const last = state.seen.at(-1);
  assertExactKeys("/api/remote/service", last);
  return last;
}

async function runFormCheck(fixture, { expectBusy = false } = {}) {
  nextCheckReply = fixture;
  const before = calls.check.length;
  await page.locator('details[data-section="remote"] button ::-p-text(Check)').click();
  if (expectBusy) {
    await page.waitForFunction(() => {
      const btns = [...document.querySelectorAll('details[data-section="remote"] .remote-actions button')];
      return btns.some((b) => b.getAttribute("aria-busy") === "true");
    });
  }
  for (let i = 0; i < 100 && calls.check.length <= before; i++) await pause(25);
  await page.waitForFunction(() => {
    const btns = [...document.querySelectorAll('details[data-section="remote"] .remote-actions button')];
    return !btns.some((b) => b.getAttribute("aria-busy") === "true");
  });
  await page.waitForSelector(`details[data-section="remote"] .remote-check-result[data-check-state="${fixture.state}"]`, { visible: true });
}

try {
  // Select db1-prod as the active saved connection from Home first.
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "db1-prod", "Use");
  assert.equal(state.seen.length, 0, "nothing read before Service view is opened");

  // ---- 1. Server > Setup > Service navigation & single read on open ----
  await h.server();
  const setupLabels = await page.$$eval(".source-list .source-group", (groups) => {
    const setup = groups.find((g) => g.querySelector("h3")?.textContent === "Setup");
    return [...(setup?.querySelectorAll(".source-label") || [])].map((e) => e.textContent);
  });
  assert.deepEqual(setupLabels, ["Parameters", "Instruments", "Maintenance", "Service"],
    "Service appears in Server > Setup right after Maintenance");
  assert.equal(state.seen.length, 0, "opening Server on Health does not read /api/remote/service");

  state.queue.push({ status: 200, body: FIXTURES.readyProved });
  await h.view("service");
  await page.waitForSelector(`${view} .service-unit`, { visible: true });
  assert.equal(state.seen.length, 1, "Service reads once when opened on screen");
  assertExactKeys("/api/remote/service", state.seen[0]);
  assert.equal(state.seen[0].connection.profile_id, "p-db1");

  // Switching away and back does not trigger another read for the same connection.
  await h.view("health");
  await h.view("service");
  await pause(150);
  assert.equal(state.seen.length, 1, "revisiting Service for the same connection does not re-read");

  // ---- 2. ready + proved (MySQL 8.0.46, PID from performance_schema) ----
  assert.equal(await text(`${view} .service-unit`), "mysql.service");
  assert.match(await text(`${view} .service-head .status-pill.is-ok`), /Active \(running\)/);
  const bodyTextProved = await text(view);
  assert.match(bodyTextProved, /\b104\b/, "Main PID shown");
  assert.match(bodyTextProved, /\/usr\/lib\/systemd\/system\/mysql\.service/, "Unit file shown");
  assert.match(bodyTextProved, /db1-host \(operator@db1\.example\)/, "SSH name and target shown");
  assert.match(bodyTextProved, /Proved/, "Proof status shown");
  assert.match(await text(`${view} .service-proof-detail`), /process ID and service start time/);
  assert.match(await text(`${view} .service-proof-detail`), /PID 104 \(performance_schema\); service MainPID 104\./);
  const sinceTitle = await page.$eval(`${view} .service-since`, (e) => e.getAttribute("title"));
  assert.equal(sinceTitle, FIXTURES.readyProved.service.started_at, "Since shows full raw started_at on hover");
  assert.equal(await page.$(`${view} .service-sudo`), null, "no sudo warning when sudo status is ok");

  // Checks list is collapsed by default and opens on demand (keyboard Enter).
  const checksOpenBefore = await page.$eval(`${view} .service-checks-disclosure`, (e) => e.open);
  assert.equal(checksOpenBefore, false, "verification checks are collapsed by default");
  await page.focus(`${view} .service-checks-disclosure summary`);
  await page.keyboard.press("Enter");
  await waitServiceReady((sel) => document.querySelector(`${sel} .service-checks-disclosure`)?.open === true, view);
  const checkIds = await page.$$eval(`${view} .service-check-item`, (els) => els.map((e) => e.dataset.checkId));
  assert.deepEqual(checkIds, ["pid", "start_time", "hostname"]);
  const checkNames = await page.$$eval(`${view} .service-check-name`, (els) => els.map((e) => e.textContent));
  assert.deepEqual(checkNames, ["Process ID", "Start time", "Hostname"]);
  assert.equal((await text(view)).includes("\u2014"), false, "no em dashes in Service view text");

  // ---- 3. ready + proved (MariaDB 10.11.14, canonical mariadb.service, PID from pid_file) ----
  await refreshServiceWith(FIXTURES.readyProvedMariadb);
  assert.equal(await text(`${view} .service-unit`), "mariadb.service");
  assert.match(await text(`${view} .service-head .status-pill.is-ok`), /Active \(running\)/);
  assert.match(await text(view), /\b277\b/, "MariaDB Main PID shown");
  assert.match(await text(view), /\/usr\/lib\/systemd\/system\/mariadb\.service/, "MariaDB unit file shown");
  assert.match(await text(`${view} .service-proof-detail`), /PID 277 \(pid_file\); service MainPID 277\./);
  assert.equal(await page.$(`${view} .service-sudo`), null, "no sudo warning when sudo status is ok");

  // ---- 4. Refresh busy state + ready + warning (PID unavailable, start_time & hostname match) ----
  await refreshServiceWith(FIXTURES.readyWarning, 180);
  await page.waitForSelector(`${view} .service-proof-cell[data-proof-status="warning"] .status-pill.is-watch`, { visible: true });
  const warningDetail = await text(`${view} .service-proof-detail`);
  assert.match(warningDetail, /Start time and Hostname matched; Process ID unavailable\./,
    "warning proof line names the deciding checks");
  assert.ok(warningDetail.includes(FIXTURES.readyWarning.proof.detail),
    "warning proof line shows backend proof.detail how-to sentence");
  assert.equal(warningDetail.includes("\u2014"), false, "no em dashes in warning proof detail");
  const warningChecksOpen = await page.$eval(`${view} .service-checks-disclosure`, (e) => e.open);
  if (!warningChecksOpen) {
    await page.click(`${view} .service-checks-disclosure summary`);
    await waitServiceReady((sel) => document.querySelector(`${sel} .service-checks-disclosure`)?.open === true, view);
  }
  assert.equal(
    await text(`${view} .service-check-item[data-check-id="pid"] .status-pill.is-unknown`),
    "Unavailable",
    "null proof check reads Unavailable",
  );

  // ---- 4b. ready + warning (hostname mismatch): show backend detail alone, no redundant matched-only prefix ----
  await refreshServiceWith(FIXTURES.readyWarningHostname);
  await page.waitForSelector(`${view} .service-proof-cell[data-proof-status="warning"] .status-pill.is-watch`, { visible: true });
  const hostnameWarningDetail = await text(`${view} .service-proof-detail`);
  assert.equal(
    hostnameWarningDetail,
    FIXTURES.readyWarningHostname.proof.detail,
    "hostname mismatch warning reads exact backend detail alone",
  );
  assert.equal(hostnameWarningDetail.includes("\u2014"), false, "no em dashes in hostname warning proof detail");

  // Empty detail fallback on mismatched warning names the mismatched check.
  await refreshServiceWith({
    ...FIXTURES.readyWarningHostname,
    proof: { ...FIXTURES.readyWarningHostname.proof, detail: "" },
  });
  await page.waitForSelector(`${view} .service-proof-cell[data-proof-status="warning"] .status-pill.is-watch`, { visible: true });
  assert.match(
    await text(`${view} .service-proof-detail`),
    /^Hostname: SSH \/etc\/hostname differs from SQL @@hostname\.$/,
    "empty detail fallback on mismatched warning names the mismatched check",
  );

  // ---- 5. ready + failed (SQL PID differs from service MainPID) ----
  await refreshServiceWith(FIXTURES.readyFailed);
  await page.waitForSelector(`${view} .service-proof-cell[data-proof-status="failed"] .status-pill.is-problem`, { visible: true });
  const failedDetail = await text(`${view} .service-proof-detail`);
  assert.ok(failedDetail.includes(FIXTURES.readyFailed.proof.detail),
    "failed proof line shows backend proof.detail");
  assert.match(failedDetail, /PID 999 \(performance_schema\); service MainPID 104\./,
    "failed proof line names the differing PIDs");

  // ---- 6. sudo denied ----
  await refreshServiceWith(FIXTURES.sudoDenied);
  await page.waitForSelector(`${view} .service-sudo[data-sudo-status="denied"]`, { visible: true });
  assert.equal(await text(`${view} .service-unit`), "mysql.service");
  const sudoDeniedText = await text(`${view} .service-sudo-reason`);
  assert.ok(sudoDeniedText.includes(FIXTURES.sudoDenied.sudo.detail),
    "sudo denied shows backend sudo.detail verbatim");
  const sudoCode1 = await text(`${view} .service-sudo .ops-pre code`);
  assert.equal(sudoCode1, FIXTURES.sudoDenied.sudo.sudoers_line);
  // Click Copy and verify immediate feedback.
  await page.click(`${view} .service-sudo .ops-commands button`);
  await page.waitForSelector(`${view} .service-sudo .ops-commands [role="status"]`, { visible: true });

  // Layout matrix at 1440 px and 720 px in both light and dark themes (with sudo code block + facts visible).
  await layoutMatrix(page, h.shots, "service-sudo", { frame: view });
  await page.setViewport({ width: 1440, height: 900 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });

  // ---- 7. sudo missing ----
  await refreshServiceWith(FIXTURES.sudoMissing);
  await page.waitForSelector(`${view} .service-sudo[data-sudo-status="missing"]`, { visible: true });
  assert.equal(await text(`${view} .service-unit`), "mariadb.service");
  const sudoMissingText = await text(`${view} .service-sudo-reason`);
  assert.ok(sudoMissingText.includes(FIXTURES.sudoMissing.sudo.detail),
    "sudo missing shows backend sudo.detail (sudo is not installed)");
  assert.match(sudoMissingText, /sudo is not installed on the SSH host\./);
  assert.equal(await text(`${view} .service-sudo .ops-pre code`), FIXTURES.sudoMissing.sudo.sudoers_line);

  // ---- 8. not_systemd ----
  await refreshServiceWith(FIXTURES.notSystemd);
  await page.waitForSelector(`${view} [data-service-state="not_systemd"]`, { visible: true });
  assert.ok((await text(view)).includes(FIXTURES.notSystemd.reason),
    "not_systemd renders backend reason verbatim");

  // ---- 9. ssh_error (host_key_unknown) -> Open File transfer ----
  await refreshServiceWith(FIXTURES.sshErrorHostKeyUnknown);
  await page.waitForSelector(`${view} [data-service-state="ssh_error"]`, { visible: true });
  assert.ok((await text(view)).includes(FIXTURES.sshErrorHostKeyUnknown.reason),
    "ssh_error renders backend reason verbatim");
  await page.click(`${view} button[data-action="open-file-transfer"]`);
  await page.waitForSelector('.main-nav button[data-place="files"][aria-current="page"]');

  // ---- 10. invalid_link -> renders backend reason ----
  await h.view("service");
  await refreshServiceWith(FIXTURES.invalidLink);
  await page.waitForSelector(`${view} [data-service-state="invalid_link"]`, { visible: true });
  assert.ok((await text(view)).includes(FIXTURES.invalidLink.reason),
    "invalid_link renders backend reason verbatim");

  // ---- 11. no_link -> EmptyState "Set up Remote management" opens connection form at Remote management ----
  await refreshServiceWith(FIXTURES.noLink);
  await page.waitForSelector(`${view} [data-service-state="no_link"]`, { visible: true });
  assert.match(await text(`${view} .view-empty h3`), /Set up Remote management/);
  assert.ok((await text(view)).includes(FIXTURES.noLink.reason),
    "no_link renders backend reason verbatim");
  await page.click(`${view} button[data-action="open-remote-setup"]`);
  await page.waitForSelector('details[data-section="remote"][open]', { visible: true });

  // Verify placement: <details data-section="remote"> immediately follows <details data-section="ssh">.
  const followsSsh = await page.evaluate(() => {
    const ssh = document.querySelector('details[data-section="ssh"]');
    return ssh?.nextElementSibling?.matches('details[data-section="remote"]') === true;
  });
  assert.equal(followsSsh, true, "Remote management section sits right after Connect through SSH");

  // ---- 12. Connections form: pre-selected same_host suggestion, never saved automatically ----
  await page.waitForSelector('details[data-section="remote"] select[aria-label="SSH connection"]', { visible: true });
  assert.equal(calls.accessSave.length, 0, "opening Remote management with a suggestion never auto-saves");
  const preselected = await page.$eval('details[data-section="remote"] select[aria-label="SSH connection"]', (e) => e.value);
  assert.equal(preselected, SSH_DB1_ID, "pre-selected from same_host suggestion");
  assert.match(await text('details[data-section="remote"] [data-remote-suggestion="same_host"]'),
    /Same host as this connection/);

  // Save link (new link: expect_revision must be null), watch busy state.
  await page.locator('details[data-section="remote"] button ::-p-text(Save link)').click();
  await page.waitForFunction(() => document.querySelector('details[data-section="remote"] .remote-feedback')?.textContent?.includes("Remote management link saved."));
  assert.equal(calls.accessSave.length, 1);
  assert.deepEqual(calls.accessSave[0], {
    profile_id: "p-db1",
    ssh_connection_id: SSH_DB1_ID,
    unit: null,
    expect_revision: null,
  });

  // Check with sudoDenied: calls /api/remote/check with exact { profile_id },
  // shows busy state, displays proof + sudo.detail in 2 lines, and populates
  // Service unit datalist with loaded units only (mysql.service).
  await runFormCheck(FIXTURES.sudoDenied, { expectBusy: true });
  assert.equal(calls.check.length, 1);
  assert.deepEqual(calls.check[0], { profile_id: "p-db1" });
  const checkLinesDenied = await page.$$eval('details[data-section="remote"] .remote-check-line', (els) => els.map((e) => e.textContent));
  assert.equal(checkLinesDenied.length, 2, "Check displays proof and sudo in two lines");
  assert.match(checkLinesDenied[0], /Proved/);
  assert.match(checkLinesDenied[0], /mysql\.service/);
  assert.match(checkLinesDenied[0], /PID 104 \(performance_schema\)/);
  assert.ok(checkLinesDenied[1].includes(FIXTURES.sudoDenied.sudo.detail), "Check sudo line uses backend sudo.detail");
  const unitOptions = await page.$$eval('details[data-section="remote"] datalist option', (els) => els.map((e) => e.value));
  assert.deepEqual(unitOptions, ["mysql.service"], "Service unit datalist lists loaded units from the last Check");

  // Check with readyWarning: proof line names deciding checks and shows how-to proof.detail.
  checkDelay = 20;
  await runFormCheck(FIXTURES.readyWarning);
  const checkLinesWarning = await page.$$eval('details[data-section="remote"] .remote-check-line', (els) => els.map((e) => e.textContent));
  assert.match(checkLinesWarning[0], /Start time and Hostname matched; Process ID unavailable\./);
  assert.ok(checkLinesWarning[0].includes(FIXTURES.readyWarning.proof.detail));
  assert.ok(checkLinesWarning[1].includes(FIXTURES.readyWarning.sudo.detail));

  // Check with sudoMissing: sudo line says sudo is not installed on the SSH host.
  await runFormCheck(FIXTURES.sudoMissing);
  const checkLinesMissing = await page.$$eval('details[data-section="remote"] .remote-check-line', (els) => els.map((e) => e.textContent));
  assert.match(checkLinesMissing[1], /sudo missing/);
  assert.ok(checkLinesMissing[1].includes(FIXTURES.sudoMissing.sudo.detail));

  // Check with notSystemd: renders backend reason verbatim.
  await runFormCheck(FIXTURES.notSystemd);
  assert.ok((await text('details[data-section="remote"] .remote-check-result')).includes(FIXTURES.notSystemd.reason),
    "Check non-ready state renders backend reason verbatim");
  assert.equal((await text('details[data-section="remote"]')).includes("\u2014"), false,
    "no em dashes in Remote management form section");

  // Check with readyProved: capture linked form with ready/proved/sudo ok Check result visible.
  await runFormCheck(FIXTURES.readyProved);
  const checkLinesProved = await page.$$eval('details[data-section="remote"] .remote-check-line', (els) => els.map((e) => e.textContent));
  assert.equal(checkLinesProved.length, 2, "readyProved Check displays proof and sudo in two lines");
  assert.match(checkLinesProved[0], /Proved/);
  assert.match(checkLinesProved[1], /Sudo ready/);
  assert.deepEqual(
    await page.$$eval('details[data-section="remote"] datalist option', (els) => els.map((e) => e.value)),
    ["mysql.service"],
    "readyProved Check populates Service unit datalist",
  );
  await page.evaluate(() => {
    document.querySelector('details[data-section="remote"]')?.scrollIntoView({ block: "center" });
  });
  await layoutMatrix(page, h.shots, "connections-remote-linked", { frame: 'details[data-section="remote"]' });
  await page.setViewport({ width: 1440, height: 900 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });

  // Switch SSH connection, type a Service unit, and save with expect_revision: 1:
  // stale Check result and its unit datalist must disappear.
  await page.select('details[data-section="remote"] select[aria-label="SSH connection"]', SSH_BASTION_ID);
  const unitInput = 'details[data-section="remote"] input[list]';
  await page.click(unitInput);
  await page.type(unitInput, "mysql.service");
  await page.locator('details[data-section="remote"] button ::-p-text(Save link)').click();
  for (let i = 0; i < 80 && calls.accessSave.length < 2; i++) await pause(25);
  await page.waitForFunction(() => document.querySelector('details[data-section="remote"] .remote-feedback')?.textContent?.includes("Remote management link saved."));
  assert.deepEqual(calls.accessSave[1], {
    profile_id: "p-db1",
    ssh_connection_id: SSH_BASTION_ID,
    unit: "mysql.service",
    expect_revision: 1,
  });
  assert.equal(
    await page.$('details[data-section="remote"] .remote-check-result'),
    null,
    "stale Check result disappears after Save link with another SSH connection",
  );
  assert.deepEqual(
    await page.$$eval('details[data-section="remote"] datalist option', (els) => els.map((e) => e.value)),
    [],
    "unit datalist clears after Save link",
  );

  // Run Check again so a result and datalist are on screen, then hit 409 revision_changed
  // on Save link: reload must clear the stale Check result and unit datalist.
  await runFormCheck(FIXTURES.readyProved);
  assert.deepEqual(
    await page.$$eval('details[data-section="remote"] datalist option', (els) => els.map((e) => e.value)),
    ["mysql.service"],
  );
  forceSaveConflict = true;
  const getCountBefore409 = calls.accessGet.length;
  await page.locator('details[data-section="remote"] button ::-p-text(Save link)').click();
  await page.waitForFunction(() => document.querySelector('details[data-section="remote"] .remote-feedback')?.textContent?.includes("The link changed elsewhere"));
  for (let i = 0; i < 80 && calls.accessGet.length <= getCountBefore409; i++) await pause(25);
  assert.ok(calls.accessGet.length > getCountBefore409, "409 reloads access via /api/remote/access/get");
  await page.waitForFunction((sel) => document.querySelector(sel)?.value === "mariadb.service", {}, unitInput);
  assert.equal(
    await page.$('details[data-section="remote"] .remote-check-result'),
    null,
    "stale Check result disappears after 409 reload",
  );
  assert.deepEqual(
    await page.$$eval('details[data-section="remote"] datalist option', (els) => els.map((e) => e.value)),
    [],
    "unit datalist clears after 409 reload",
  );

  // Remove link uses the reloaded revision (3) and clears the link, Check result, and unit datalist.
  await runFormCheck(FIXTURES.readyProved);
  await page.locator('details[data-section="remote"] button ::-p-text(Remove link)').click();
  await page.waitForFunction(() => document.querySelector('details[data-section="remote"] .remote-feedback')?.textContent?.includes("Remote management link removed."));
  assert.equal(calls.accessDelete.length, 1);
  assert.deepEqual(calls.accessDelete[0], { profile_id: "p-db1", expect_revision: 3 });
  assert.equal(
    await page.$('details[data-section="remote"] .remote-check-result'),
    null,
    "Check result disappears after Remove link",
  );
  assert.deepEqual(
    await page.$$eval('details[data-section="remote"] datalist option', (els) => els.map((e) => e.value)),
    [],
    "unit datalist clears after Remove link",
  );
  const hasRemoveAfter = await page.$$eval('details[data-section="remote"] button', (els) => els.some((e) => (e.textContent || "").includes("Remove link")));
  assert.equal(hasRemoveAfter, false, "Remove link button disappears after removing the link");

  // File transfer link inside Remote management opens File transfer.
  await page.click('details[data-section="remote"] button[data-action="open-file-transfer"]');
  await page.waitForSelector('.main-nav button[data-place="files"][aria-current="page"]');

  // ---- 13. Connections form: tunnel_host suggestion + unsaved connection message ----
  await h.button("Home", ".main-nav ");
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "tunnel-db", "Edit");
  await page.waitForSelector('details[data-section="remote"]', { visible: true });
  await page.click('details[data-section="remote"] summary');
  await page.waitForSelector('details[data-section="remote"] [data-remote-suggestion="tunnel_host"]', { visible: true });
  assert.match(await text('details[data-section="remote"] [data-remote-suggestion="tunnel_host"]'),
    /The SSH tunnel's host/);

  // Unsaved connection shows "Save the connection first." and makes no /api/remote/* requests.
  await page.locator('.connection-panel button ::-p-text(Cancel)').click();
  await page.waitForSelector("#connections-table", { visible: true });
  // ---- 13b. A link that is not valid starts with no SSH connection chosen ----
  const savesBefore13b = calls.accessSave.length;
  for (const [reason, sentence] of [
    ["ssh_target_changed", "The SSH connection's host or port changed. Link it again."],
    [null, "The saved database endpoint changed. Save the SSH link again."],
  ]) {
    remoteStore.set("p-tunnel", {
      profile_id: "p-tunnel", ssh_connection_id: SSH_BASTION_ID, ssh_name: "bastion-host", unit: null,
      revision: 4, valid: false, stale_reason: reason,
    });
    await connectionAction(page, "tunnel-db", "Edit");
    await page.waitForSelector('details[data-section="remote"]', { visible: true });
    const remoteOpen = await page.$eval('details[data-section="remote"]', (e) => e.open);
    if (!remoteOpen) await page.click('details[data-section="remote"] summary');
    await page.waitForFunction((want) => document.querySelector('details[data-section="remote"] [role="note"]')?.textContent?.trim() === want, {}, sentence);
    const invalidState = await page.evaluate(() => ({
      ssh: document.querySelector('details[data-section="remote"] select[aria-label="SSH connection"]')?.value,
      saveDisabled: [...document.querySelectorAll('details[data-section="remote"] button')].find((b) => b.textContent.trim() === "Save link")?.disabled,
      suggested: !!document.querySelector('details[data-section="remote"] [data-remote-suggestion]'),
      dirtyHint: (document.querySelector('details[data-section="remote"]')?.textContent || "").includes(
        "Check tests the saved link. Click Save link first to apply changes.",
      ),
    }));
    assert.equal(invalidState.ssh, "", `invalid link (${reason}) starts with no SSH connection chosen`);
    assert.equal(invalidState.saveDisabled, true, `Save link stays disabled until one is chosen (${reason})`);
    assert.equal(invalidState.suggested, false, "no suggestion is pre-selected over an invalid link");
    assert.equal(invalidState.dirtyHint, false, `dirty hint is hidden while no SSH connection is chosen (${reason})`);
    await page.select('details[data-section="remote"] select[aria-label="SSH connection"]', SSH_BASTION_ID);
    const chosenState = await page.evaluate(() => ({
      saveDisabled: [...document.querySelectorAll('details[data-section="remote"] button')].find((b) => b.textContent.trim() === "Save link")?.disabled,
      dirtyHint: (document.querySelector('details[data-section="remote"]')?.textContent || "").includes(
        "Check tests the saved link. Click Save link first to apply changes.",
      ),
    }));
    assert.equal(chosenState.saveDisabled, false, "choosing an SSH connection enables Save link");
    assert.equal(chosenState.dirtyHint, true, `choosing an SSH connection shows the Save link hint (${reason})`);
    await page.locator('.connection-panel button ::-p-text(Cancel)').click();
    await page.waitForSelector("#connections-table", { visible: true });
  }
  remoteStore.delete("p-tunnel");
  assert.equal(calls.accessSave.length, savesBefore13b, "no invalid-link scenario saved anything");

  const getBeforeUnsaved = calls.accessGet.length;
  await page.locator('.connections button ::-p-text(Add connection)').click();
  await page.waitForSelector('details[data-section="remote"]', { visible: true });
  await page.click('details[data-section="remote"] summary');
  await page.waitForFunction(() => document.querySelector('details[data-section="remote"]')?.textContent?.includes("Save the connection first."));
  await pause(100);
  assert.equal(calls.accessGet.length, getBeforeUnsaved, "unsaved connection makes no /api/remote/access/get calls");

  // Layout check for the open connection form with Remote management at 1440 px and 720 px.
  await layoutMatrix(page, h.shots, "connections-remote");
  await page.setViewport({ width: 1440, height: 900 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });

  // ---- 14. Topology: Service view uses the member chosen in Server picker ----
  await h.server();
  await openConnectionPicker(page);
  await page.click('button[aria-label="Open topology prod-topo"]');
  await page.waitForFunction(() => document.querySelector(".window-toolbar .connection-pill")?.textContent?.includes("Topology prod-topo · 2 servers"));
  await h.view("service");
  // The active member is p-db1; Refresh reads for p-db1.
  await refreshServiceWith(FIXTURES.readyProved);
  assert.equal(state.seen.at(-1).connection.profile_id, "p-db1", "Topology reads the active member");
  // Switch Server picker to db2-prod (p-db2) and Refresh.
  await page.locator(`${view} .group-server-segmented button ::-p-text(db2-prod)`).click();
  await page.waitForSelector(`${view} .group-server[data-member="p-db2"]`);
  await refreshServiceWith({ ...FIXTURES.readyProved, profile_id: "p-db2" });
  assert.equal(state.seen.at(-1).connection.profile_id, "p-db2", "Topology uses the member chosen in the Server picker");
  assert.equal(state.seen.at(-1).connection.host, "db2.example");

  // ---- 15. Other-connection notice disables report-bound buttons until Refresh ----
  // 15a. "Set up Remote management" (no_link): disabled while showing db1-prod on db2-prod;
  // after Refresh on db2-prod it enables and opens db2-prod's form.
  await page.locator(`${view} .group-server-segmented button ::-p-text(db1-prod)`).click();
  await page.waitForSelector(`${view} .group-server[data-member="p-db1"]`);
  await refreshServiceWith(FIXTURES.noLink);
  await page.waitForSelector(`${view} [data-service-state="no_link"]`, { visible: true });
  await page.locator(`${view} .group-server-segmented button ::-p-text(db2-prod)`).click();
  await page.waitForSelector(`${view} .group-server[data-member="p-db2"]`);
  await page.waitForSelector(`${view}[data-other-connection="true"]`, { visible: true });
  await page.click(`${view} [data-action=other-connection-show]`);
  await page.waitForSelector(`${view} .gate.other-connection`, { visible: true });
  const setupOtherState = await page.$eval(`${view} button[data-action="open-remote-setup"]`, (b) => ({
    text: (b.textContent || "").trim(),
    disabled: b.disabled,
  }));
  assert.deepEqual(
    setupOtherState,
    { text: "Set up Remote management", disabled: true },
    "Set up Remote management is disabled with the other-connection notice",
  );
  await refreshServiceWith({ ...FIXTURES.noLink, profile_id: "p-db2" });
  await page.waitForFunction((sel) => !document.querySelector(`${sel} .gate.other-connection`), {}, view);
  assert.equal(
    await page.$eval(`${view} button[data-action="open-remote-setup"]`, (b) => b.disabled),
    false,
    "Set up Remote management enables after Refresh",
  );
  const getBeforeDb2Setup = calls.accessGet.length;
  await page.click(`${view} button[data-action="open-remote-setup"]`);
  await page.waitForSelector('details[data-section="remote"][open]', { visible: true });
  await page.waitForSelector('details[data-section="remote"] select[aria-label="SSH connection"]', { visible: true });
  for (let i = 0; i < 80 && calls.accessGet.length <= getBeforeDb2Setup; i++) await pause(25);
  assert.match(await text("#connection-form-title"), /db2-prod/, "opens current member db2-prod form");
  assert.equal(calls.accessGet.at(-1)?.profile_id, "p-db2", "loads Remote management for current member p-db2");

  // 15b. "Choose unit in Remote management" (ready with service: null): disabled while showing
  // db2-prod on db1-prod; after Refresh on db1-prod it enables and opens db1-prod's form.
  await h.view("service");
  await page.waitForSelector(`${view} .group-server[data-member="p-db2"]`);
  await refreshServiceWith({ ...FIXTURES.readyProved, profile_id: "p-db2", unit: null, service: null });
  await page.waitForSelector(`${view} .service-no-unit button[data-action="open-remote-setup"]`, { visible: true });
  await page.locator(`${view} .group-server-segmented button ::-p-text(db1-prod)`).click();
  await page.waitForSelector(`${view} .group-server[data-member="p-db1"]`);
  await page.waitForSelector(`${view}[data-other-connection="true"]`, { visible: true });
  await page.click(`${view} [data-action=other-connection-show]`);
  await page.waitForSelector(`${view} .gate.other-connection`, { visible: true });
  const chooseUnitOtherState = await page.$eval(`${view} button[data-action="open-remote-setup"]`, (b) => ({
    text: (b.textContent || "").trim(),
    disabled: b.disabled,
  }));
  assert.deepEqual(
    chooseUnitOtherState,
    { text: "Choose unit in Remote management", disabled: true },
    "Choose unit in Remote management is disabled with the other-connection notice",
  );
  await refreshServiceWith({ ...FIXTURES.readyProved, profile_id: "p-db1", unit: null, service: null });
  await page.waitForFunction((sel) => !document.querySelector(`${sel} .gate.other-connection`), {}, view);
  assert.equal(
    await page.$eval(`${view} button[data-action="open-remote-setup"]`, (b) => b.disabled),
    false,
    "Choose unit in Remote management enables after Refresh",
  );
  const getBeforeDb1Setup = calls.accessGet.length;
  await page.click(`${view} button[data-action="open-remote-setup"]`);
  await page.waitForSelector('details[data-section="remote"][open]', { visible: true });
  await page.waitForSelector('details[data-section="remote"] select[aria-label="SSH connection"]', { visible: true });
  for (let i = 0; i < 80 && calls.accessGet.length <= getBeforeDb1Setup; i++) await pause(25);
  assert.match(await text("#connection-form-title"), /db1-prod/, "opens current member db1-prod form");
  assert.equal(calls.accessGet.at(-1)?.profile_id, "p-db1", "loads Remote management for current member p-db1");

  // 15c. "Open File transfer" (ssh_error): disabled while showing db1-prod on db2-prod;
  // after Refresh on db2-prod it enables and opens File transfer.
  await h.view("service");
  await page.waitForSelector(`${view} .group-server[data-member="p-db1"]`);
  await refreshServiceWith({ ...FIXTURES.sshErrorHostKeyUnknown, profile_id: "p-db1" });
  await page.waitForSelector(`${view} [data-service-state="ssh_error"]`, { visible: true });
  await page.locator(`${view} .group-server-segmented button ::-p-text(db2-prod)`).click();
  await page.waitForSelector(`${view} .group-server[data-member="p-db2"]`);
  await page.waitForSelector(`${view}[data-other-connection="true"]`, { visible: true });
  await page.click(`${view} [data-action=other-connection-show]`);
  await page.waitForSelector(`${view} .gate.other-connection`, { visible: true });
  const filesOtherState = await page.$eval(`${view} button[data-action="open-file-transfer"]`, (b) => ({
    text: (b.textContent || "").trim(),
    disabled: b.disabled,
  }));
  assert.deepEqual(
    filesOtherState,
    { text: "Open File transfer", disabled: true },
    "Open File transfer is disabled with the other-connection notice",
  );
  await refreshServiceWith({ ...FIXTURES.sshErrorHostKeyUnknown, profile_id: "p-db2" });
  await page.waitForFunction((sel) => !document.querySelector(`${sel} .gate.other-connection`), {}, view);
  assert.equal(
    await page.$eval(`${view} button[data-action="open-file-transfer"]`, (b) => b.disabled),
    false,
    "Open File transfer enables after Refresh",
  );
  await page.click(`${view} button[data-action="open-file-transfer"]`);
  await page.waitForSelector('.main-nav button[data-place="files"][aria-current="page"]');

  // ---- 16. Phase 2 Service actions and shared RemoteActionSheet ----
  // Switch back to standalone db1-prod on Service view.
  await h.button("Home", ".main-nav ");
  await page.waitForSelector("#connections-table", { visible: true });
  await connectionAction(page, "db1-prod", "Use");
  await h.server();
  const report11 = makeService11Report(FIXTURES.readyProved, {
    restartEnabled: true,
    stopEnabled: false,
    startEnabled: false,
    mainPid: 104,
  });
  await h.view("service");
  await refreshServiceWith(report11);
  await page.waitForSelector(`${view} .service-actions-section .review-actions`, { visible: true });

  // 16a. All three Service action buttons stay visible; ineligible actions use aria-disabled
  // and open WhyDisabled with why_not + fix + copyable sudoers_line on click.
  const actionButtons = await page.$$eval(`${view} .service-actions-section .review-actions button`, (els) =>
    els.map((e) => ({
      text: (e.textContent || "").trim(),
      disabled: e.disabled,
      ariaDisabled: e.getAttribute("aria-disabled"),
    })),
  );
  assert.deepEqual(actionButtons, [
    { text: "Restart…", disabled: false, ariaDisabled: "false" },
    { text: "Stop…", disabled: false, ariaDisabled: "true" },
    { text: "Start…", disabled: false, ariaDisabled: "true" },
  ]);

  await page.locator(`${view} .service-actions-section button ::-p-text(Stop…)`).click();
  await page.waitForSelector(".why-disabled:popover-open", { visible: true });
  const whyText = await text(".why-disabled:popover-open");
  assert.match(whyText, /cannot run systemctl stop mysql\.service/);
  assert.match(whyText, /Grant passwordless sudo/);
  const whySudoCode = await text(".why-disabled:popover-open .ops-pre code");
  assert.match(whySudoCode, /\/usr\/bin\/systemctl stop mysql\.service/);
  await page.click(".why-disabled:popover-open .ops-commands button");
  await page.waitForSelector('.why-disabled:popover-open .ops-commands [role="status"]', { visible: true });
  await page.keyboard.press("Escape");
  await page.waitForFunction(() => !document.querySelector(".why-disabled:popover-open"));

  // 16b. Click Restart… -> plans and opens modal RemoteActionSheet, checks typed guard,
  // captures 1440/720 light/dark screenshots, and revokes token on Cancel before confirming.
  nextActionPlanReply = () => ({
    status: 200,
    body: makePlanResponse({ token: "tok-rmui-cancel-1", progressId: "1".repeat(32) }),
  });
  await page.locator(`${view} .service-actions-section button ::-p-text(Restart…)`).click();
  const sheetSel = "dialog.remote-action-sheet[open]";
  await page.waitForSelector(sheetSel, { visible: true });
  assert.equal(calls.actionPlan.length, 1);
  assert.equal(calls.actionPlan[0].action, "service_restart");
  assert.equal(calls.actionPlan[0].profile_id, "p-db1");

  const sheetTextOpen = await text(sheetSel);
  assert.match(sheetTextOpen, /Restart service/);
  assert.match(sheetTextOpen, /Risky/);
  assert.match(sheetTextOpen, /sudo -n -- systemctl restart mysql\.service/);
  assert.match(sheetTextOpen, /operator@db1\.example:22/);
  assert.match(sheetTextOpen, /SHA256:FakeHostKeyFingerprintForTests/);
  assert.match(sheetTextOpen, /root via sudo -n/);
  assert.match(sheetTextOpen, /\/usr\/lib\/systemd\/system\/mysql\.service/);
  assert.match(sheetTextOpen, /Cluster impact/);
  assert.match(sheetTextOpen, /Has quorum/);
  assert.equal(sheetTextOpen.includes("\u2014"), false, "no em dashes in open RemoteActionSheet");

  // Typed guard gates the confirm button.
  const confirmSel = `${sheetSel} .sheet-buttons button.danger-solid`;
  const typedSel = `${sheetSel} .action-typed input`;
  assert.equal(await page.$eval(confirmSel, (b) => b.disabled), true, "Confirm disabled before typed guard");
  await page.type(typedSel, "db1");
  assert.equal(await page.$eval(confirmSel, (b) => b.disabled), true, "Confirm stays disabled on partial typed guard");
  await page.type(typedSel, "-prod");
  assert.equal(await page.$eval(confirmSel, (b) => b.disabled), false, "Confirm enables when typed guard matches");

  // Layout check + screenshots at 1440 px and 720 px, light and dark, saved in local/rel371/shots-rmui.
  await fs.mkdir(RMUI_SHOTS_DIR, { recursive: true });
  await layoutMatrix(page, RMUI_SHOTS_DIR, "remote-action-sheet", { frame: sheetSel });
  await page.setViewport({ width: 1440, height: 900 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });

  // Cancel before confirming revokes the review token and runs nothing.
  await page.locator(`${sheetSel} .sheet-buttons button ::-p-text(Cancel)`).click();
  await page.waitForFunction((s) => !document.querySelector(s), {}, sheetSel);
  for (let i = 0; i < 40 && calls.reviewRevoke.length < 1; i++) await pause(25);
  assert.equal(calls.reviewRevoke.length, 1);
  assert.deepEqual(calls.reviewRevoke[0], { review_token: "tok-rmui-cancel-1" });
  assert.equal(calls.actionRun.length, 0, "pre-run Cancel sends no /run");

  // 16c. Run + live progress + in-flight Cancel -> sends /api/remote/action/cancel.
  let releaseCancelledRun;
  nextActionPlanReply = () => ({
    status: 200,
    body: makePlanResponse({ token: "tok-rmui-run-cancel", progressId: "2".repeat(32) }),
  });
  nextActionRunHandler = (_body, request) => {
    void new Promise((resolve) => {
      releaseCancelledRun = resolve;
    }).then((payload) => {
      request.respond(payload).catch(() => {});
    });
    return null;
  };
  await page.locator(`${view} .service-actions-section button ::-p-text(Restart…)`).click();
  await page.waitForSelector(sheetSel, { visible: true });
  await page.type(typedSel, "db1-prod");
  await page.click(confirmSel);
  await page.waitForSelector(`${sheetSel} .action-phase`, { visible: true });
  await page.locator(`${sheetSel} .sheet-buttons button ::-p-text(Cancel)`).click();
  for (let i = 0; i < 60 && calls.actionCancel.length < 1; i++) await pause(25);
  assert.equal(calls.actionCancel.length, 1);
  assert.equal(calls.actionCancel[0].progress_id, "2".repeat(32));

  // Push refreshed report before releasing run so post-action refresh consumes it cleanly.
  state.queue.push({ status: 200, body: report11 });
  const serviceReadsBeforeDone = state.seen.length;
  releaseCancelledRun({
    status: 200,
    contentType: "application/json",
    body: JSON.stringify({
      schema: "remote-action-result-1.0",
      action: "service_restart",
      status: "refused",
      outcome: "cancelled",
      message: "Cancelled before SSH started. Nothing was run.",
      audit_id: "audit-cancel-1",
      progress_id: "2".repeat(32),
      steps: [
        {
          profile_id: "p-db1",
          unit: "mysql.service",
          command: "sudo -n -- systemctl restart mysql.service",
          exit_code: null,
          outcome: "not_sent",
          output: "",
          truncated: false,
          reason: "Cancelled before SSH started. Nothing was run.",
          verification: null,
        },
      ],
      after_report: null,
    }),
  });
  await page.waitForSelector(`${sheetSel} .action-outcome[data-status="refused"]`, { visible: true });
  assert.match(await text(`${sheetSel} .action-outcome`), /Nothing sent/);
  await page.locator(`${sheetSel} .sheet-buttons button ::-p-text(Close)`).click();
  await page.waitForFunction((s) => !document.querySelector(s), {}, sheetSel);
  for (let i = 0; i < 60 && state.seen.length <= serviceReadsBeforeDone; i++) await pause(25);
  assert.ok(state.seen.length > serviceReadsBeforeDone, "service report refreshes after action ends");

  // 16d. Complete run shows Before/After verification table and refreshes ServiceView PID.
  nextActionPlanReply = () => ({
    status: 200,
    body: makePlanResponse({ token: "tok-rmui-done", progressId: "3".repeat(32), mainPid: 104 }),
  });
  nextActionRunHandler = null;
  state.queue.push({
    status: 200,
    body: makeService11Report(FIXTURES.readyProved, { restartEnabled: true, stopEnabled: false, startEnabled: false, mainPid: 208 }),
  });
  await page.locator(`${view} .service-actions-section button ::-p-text(Restart…)`).click();
  await page.waitForSelector(sheetSel, { visible: true });
  await page.type(typedSel, "db1-prod");
  await page.click(confirmSel);
  await page.waitForSelector(`${sheetSel} .action-outcome[data-status="done"]`, { visible: true });
  const tableText = await text(`${sheetSel} .remote-before-after`);
  assert.match(tableText, /Main PID/);
  assert.match(tableText, /104/);
  assert.match(tableText, /208/);
  await page.locator(`${sheetSel} .sheet-buttons button ::-p-text(Close)`).click();
  await page.waitForFunction((s) => !document.querySelector(s), {}, sheetSel);
  await page.waitForFunction((sel) => document.querySelector(sel)?.textContent?.includes("208"), {}, view);

  // 16e. Unknown outcome (HTTP 500 RunOutcomeUnknown) renders plainly that it may have run.
  nextActionPlanReply = () => ({
    status: 200,
    body: makePlanResponse({ token: "tok-rmui-unknown", progressId: "4".repeat(32), mainPid: 208 }),
  });
  nextActionRunHandler = (body) => ({
    status: 500,
    body: {
      error: "SSH stream interrupted after host command started.",
      status: "unknown",
      outcome: "unknown",
      audit_id: "audit-unk-1",
      progress_id: body.progress_id,
    },
  });
  state.queue.push({
    status: 200,
    body: makeService11Report(FIXTURES.readyProved, { restartEnabled: true, stopEnabled: false, startEnabled: false, mainPid: 208 }),
  });
  await page.locator(`${view} .service-actions-section button ::-p-text(Restart…)`).click();
  await page.waitForSelector(sheetSel, { visible: true });
  await page.type(typedSel, "db1-prod");
  await page.click(confirmSel);
  await page.waitForSelector(`${sheetSel} .action-outcome[data-status="unknown"]`, { visible: true });
  const unknownText = await text(`${sheetSel} .action-outcome`);
  assert.match(unknownText, /Outcome unknown/);
  assert.match(unknownText, /may have run/i);
  assert.doesNotMatch(unknownText, /Nothing sent/);
  assert.equal((await text(sheetSel)).includes("\u2014"), false, "no em dashes in unknown outcome sheet");
  await layoutMatrix(page, RMUI_SHOTS_DIR, "remote-action-sheet-unknown", { frame: sheetSel });
  await page.setViewport({ width: 1440, height: 900 });
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });
  await page.locator(`${sheetSel} .sheet-buttons button ::-p-text(Close)`).click();
  await page.waitForFunction((s) => !document.querySelector(s), {}, sheetSel);

  assert.deepEqual(h.errors, [], "no uncaught page errors");
  console.log("remote-service: ok");
} finally {
  await h.close();
}
