// Which connection counts as one the user opened (connectionInUse.ts). The
// untouched default form of a first start is shown as the connection in use but
// is never signed in to (privileges, Client tools) until the user opens exactly
// that endpoint with Use, Test connection or a Query editor session. Every
// other connection (a saved one, an edited form, a typed password, a topology,
// SSH) is opened as it stands. The opened endpoint is a key, not a flag, so a
// session that replaces the form without a choice never matches it.
// Socket-free: node --test test/connection-opened-unit.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const entry = fileURLToPath(new URL("../src/connectionInUse.ts", import.meta.url));
const reactStub = {
  name: "react-stub",
  setup(b) {
    b.onResolve({ filter: /^react(-dom)?(\/.*)?$/ }, (args) => ({ path: args.path, namespace: "react-stub" }));
    b.onLoad({ filter: /.*/, namespace: "react-stub" }, () => ({
      contents: [
        "const noop = () => null;",
        "export const createContext = () => ({ Provider: noop });",
        "export const createElement = noop;",
        "export const useContext = noop;",
        "export const useState = (v) => [typeof v === 'function' ? v() : v, noop];",
        "export const useEffect = noop;",
        "export const useLayoutEffect = noop;",
        "export const useRef = (v) => ({ current: v });",
        "export const useId = () => 'id';",
        "export const useCallback = (fn) => fn;",
        "export const useMemo = (fn) => fn();",
        "export const useReducer = (_r, i) => [i, noop];",
        "export const forwardRef = (fn) => fn;",
        "export const memo = (c) => c;",
        "export const Fragment = 'fragment';",
        "export const Suspense = 'suspense';",
        "export const Children = { toArray: () => [] };",
        "export const cloneElement = noop;",
        "export const isValidElement = () => false;",
        "export const lazy = () => noop;",
        "export const jsx = noop;",
        "export const jsxs = noop;",
        "export const jsxDEV = noop;",
        "export const createPortal = noop;",
        "export default { createContext, createElement, useContext, useState, useEffect, useLayoutEffect, useRef, useId, useCallback, useMemo, useReducer, forwardRef, memo, Fragment, Suspense, Children, cloneElement, isValidElement, lazy, jsx, jsxs, jsxDEV, createPortal };",
      ].join("\n"),
      loader: "js",
    }));
  },
};
const out = await build({
  entryPoints: [entry], bundle: true, format: "esm", write: false, platform: "neutral",
  loader: { ".css": "empty" }, plugins: [reactStub], logLevel: "silent",
});
const { isUntouchedDefaultConnection, isOpenedConnection, openedEndpoint, testOpens } =
  await import("data:text/javascript;base64," + Buffer.from(out.outputFiles[0].text).toString("base64"));

// As the workspace sends the default form (requestConnection adds password and type).
const DEFAULT = { name: "Local MySQL", host: "127.0.0.1", port: 3306, user: "", database: "", ssl_mode: "PREFERRED", ssl_ca: "", read_only: false, password: "", type: "production" };
const VARIANTS = {
  "a typed password": { ...DEFAULT, password: "typed" },
  "a saved connection": { ...DEFAULT, profile_id: "p1" },
  "a topology": { ...DEFAULT, group_name: "g" },
  "a topology member": { ...DEFAULT, group_name: "g", profile_id: "p1" },
  "an SSH host": { ...DEFAULT, ssh_host: "bastion" },
  "an SSH user and port": { ...DEFAULT, ssh_host: "bastion", ssh_user: "deploy", ssh_port: 2222 },
  "a user": { ...DEFAULT, user: "root" },
  "port 3307": { ...DEFAULT, port: 3307 },
  "port typed as text 3307": { ...DEFAULT, port: "3307" },
  "host localhost": { ...DEFAULT, host: "localhost" },
  "another host": { ...DEFAULT, host: "db.example" },
  "TLS REQUIRED": { ...DEFAULT, ssl_mode: "REQUIRED" },
  "a CA path": { ...DEFAULT, ssl_ca: "/etc/ca.pem" },
};

test("the untouched default form is not a connection the user opened", () => {
  assert.equal(isUntouchedDefaultConnection(DEFAULT), true);
  assert.equal(isOpenedConnection(DEFAULT, ""), false);
  // Pasted spaces around the host are the same form.
  assert.equal(isUntouchedDefaultConnection({ ...DEFAULT, host: " 127.0.0.1 " }), true);
  // Its type and read-only flag come from the write policy, not from the user.
  assert.equal(isUntouchedDefaultConnection({ ...DEFAULT, type: "development" }), false);
});

for (const [name, connection] of Object.entries(VARIANTS)) {
  test(`${name} counts as opened without any Use or Test`, () => {
    assert.equal(isUntouchedDefaultConnection(connection), false);
    assert.equal(isOpenedConnection(connection, ""), true);
  });
}

test("a Use, Test connection or session on the default form's own endpoint opens it", () => {
  assert.equal(isOpenedConnection(DEFAULT, openedEndpoint(DEFAULT)), true);
  // A read-only form is another connection key: it is opened as it stands.
  assert.equal(isOpenedConnection({ ...DEFAULT, read_only: true }, ""), true);
});

test("another endpoint's opening never opens the default form", () => {
  // A window that opened Staging, then adopted the untouched default form from
  // another window (a save conflict) or a restore: nothing signs in to it.
  const staging = { ...DEFAULT, name: "Staging", host: "db.staging", port: 3307, user: "dev", profile_id: "p-staging" };
  assert.equal(isOpenedConnection(staging, openedEndpoint(staging)), true);
  assert.equal(isOpenedConnection(DEFAULT, openedEndpoint(staging)), false);
  for (const [name, connection] of Object.entries(VARIANTS)) {
    // The same server with a typed password or in a topology is that endpoint too.
    const sameServer = openedEndpoint(connection) === openedEndpoint(DEFAULT);
    assert.equal(isOpenedConnection(DEFAULT, openedEndpoint(connection)), sameServer, `opening ${name}`);
  }
  assert.equal(isOpenedConnection(DEFAULT, ""), false, "nothing opened");
});

test("a Test opens the connection in use only with the same endpoint and the same password", () => {
  // The privileges read that follows signs in with the connection in use, so a
  // Test whose form carries a password the connection in use lacks opens nothing.
  assert.equal(testOpens(DEFAULT, DEFAULT), true, "the connection in use, tested as it stands");
  assert.equal(testOpens({ ...DEFAULT, password: undefined }, DEFAULT), true, "no password on either side");
  assert.equal(testOpens({ ...DEFAULT, password: "typed" }, DEFAULT), false, "a password typed in the form only");
  assert.equal(testOpens(DEFAULT, { ...DEFAULT, password: "typed" }), false, "a password in use only");
  assert.equal(testOpens({ ...DEFAULT, password: "typed" }, { ...DEFAULT, password: "typed" }), true, "the same password on both");
  assert.equal(testOpens({ ...DEFAULT, password: "one" }, { ...DEFAULT, password: "two" }), false, "another password");
  assert.equal(testOpens({ ...DEFAULT, host: "db.example" }, DEFAULT), false, "another endpoint");
  assert.equal(testOpens({ ...DEFAULT, port: 3307 }, DEFAULT), false, "another port");
  assert.equal(testOpens({ ...DEFAULT, user: "root" }, DEFAULT), false, "another user");
});
