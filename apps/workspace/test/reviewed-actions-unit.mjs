// Exercise the actual hook without a DOM or a listening socket. State and
// effects follow render order; child components remain inspectable JSX nodes.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import vm from "node:vm";
import { webcrypto } from "node:crypto";
import { transformWithEsbuild } from "vite";

export async function reviewedActionsUnit() {
  const source = await fs.readFile(new URL("../src/ActionReview.tsx", import.meta.url), "utf8");
  const ops = await fs.readFile(new URL("../src/opsApi.ts", import.meta.url), "utf8");
  const scope = ops.slice(ops.indexOf("export function useOpsScope("), ops.indexOf("/** Engine-specific data"));
  const { code } = await transformWithEsbuild(scope + source.replace(/^import[\s\S]*?;\n/gm, ""), "ActionReview.tsx", {
    loader: "tsx", format: "cjs", target: "es2020", jsx: "transform", jsxFactory: "jsx", jsxFragment: "Fragment",
    tsconfigRaw: { compilerOptions: { jsx: "react" } },
  });
  let cases = 0;
  for (const waitForPolicy of [false, true]) for (const outcome of ["done", "partial", "unknown", "refused", "error", "lost"]) {
    for (const switchTo of (waitForPolicy ? [null, "B", "ABA", "reset", "reset-back"] : [null, "B", "ABA"])) for (const leave of [false, true]) {
      cases++;
      const slots = [], effects = [];
      let cursor = 0, resolve, reject, resolvePolicy, sent = 0, refreshed = 0, followed = 0, declined = 0;
      const refusals = [];
      const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
      const policyPromise = new Promise((yes) => { resolvePolicy = yes; });
      class ApiError extends Error { constructor(message, status) { super(message); this.status = status; } }
      const context = {
        module: { exports: {} }, exports: {}, crypto: webcrypto, Date,
        // Polling is deliberately parked: the send's own response decides.
        window: { setTimeout: () => 0 },
        jsx: (type, props, ...children) => ({ type, props: { ...props, children } }), Fragment: "fragment",
        useState(initial) {
          const i = cursor++;
          if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial;
          return [slots[i], (value) => { slots[i] = typeof value === "function" ? value(slots[i]) : value; }];
        },
        useRef(initial) { const i = cursor++; return slots[i] || (slots[i] = { current: initial }); },
        useEffect(effect, deps) {
          const i = cursor++;
          if (!slots[i] || deps.some((v, n) => v !== slots[i].deps[n])) {
            const previous = slots[i];
            slots[i] = { deps };
            effects.push(() => { previous?.cleanup?.(); slots[i].cleanup = effect(); });
          }
        },
        connectionKey: (c) => c.host, connectionLabel: (c) => c.host,
        ActionStatus: "ActionStatus", useWritePolicy: () => waitForPolicy ? { check: () => policyPromise } : null,
        recordDeclined: async () => { declined++; }, api: async (path, body) => { refusals.push({ path, body }); return {}; }, ApiError,
      };
      vm.runInNewContext(code, context);
      const hook = context.module.exports.useReviewedActions;
      let connection = { host: "A" };
      let resetKey = "";
      function render() {
        cursor = 0;
        const result = hook({ connection, operation: "proxysql_action", resetKey,
          send: () => { sent++; return promise; }, onSent: () => { refreshed++; }, onNext: () => { followed++; } });
        while (effects.length) effects.shift()();
        return result;
      }
      const reviewSheet = (value) => value.sheet.props.children.find((n) => n?.type?.name === "ReviewSheet");
      let value = render();
      const plan = { title: "Change?", action: "servers_save", statements: ["SAVE MYSQL SERVERS TO DISK"], typed_guard: null,
        review_token: "review-for-A" };
      await value.review("save", async () => plan);
      value = render();
      reviewSheet(value).props.onConfirm();
      value = render();
      assert.equal(sent, waitForPolicy ? 0 : 1, "policy must finish before the action is sent");
      if (leave) {
        reviewSheet(value).props.onLeave();
        value = render();
        assert.equal(reviewSheet(value), undefined, "Close hides only the sheet");
        assert.equal(value.busy, true, "the send is still pending");
        const status = value.sheet.props.children.find((n) => n?.type === "ActionStatus");
        assert.equal(status.props.state.phase, "pending");
        await value.review("again", async () => plan);
        assert.equal(reviewSheet(render()), undefined, "no second review while the send waits");
        assert.equal(declined, 0, "Close is not a declined write");
      }
      if (switchTo === "reset") { resetKey = "stale-review"; render(); }
      // Away and back restores the same key string while the policy refresh is
      // still pending: the monotonic revision must still refuse the old review.
      else if (switchTo === "reset-back") { resetKey = "stale-review"; render(); resetKey = ""; render(); }
      else if (switchTo) {
        connection = { host: "B" }; render();
        if (switchTo === "ABA") { connection = { host: "A" }; render(); }
      }
      if (waitForPolicy) {
        resolvePolicy({ host: "A" });
        await new Promise(setImmediate);
        value = render();
        if (switchTo) {
          assert.equal(sent, 0, `${switchTo}: a stale unsent review must never reach send`);
          assert.equal(refreshed, 0, "a refused review never refreshes the replacement view");
          assert.equal(value.busy, false, "local refusal releases the flow");
          assert.equal(reviewSheet(value), undefined, "refusal does not reopen a closed sheet");
          assert.equal(value.result, null, "no old result is applied to the current view");
          assert.deepEqual(JSON.parse(JSON.stringify(refusals.map(({ path, body }) => [path, body.reason, body.review_token, body.connection.host]))),
            [["audit/declined", "policy_changed", "review-for-A", "A"]], "the original review is returned for revocation exactly once");
          const notice = value.sheet.props.children.find((n) => n?.props?.className === "reviewed-action-refusal");
          assert.match(notice.props.state.message, /Nothing was sent to A:.*changed before sending/);
          notice.props.onDismiss();
          assert.equal(render().sheet.props.children.some((n) => n?.props?.className === "reviewed-action-refusal"), false);
          continue;
        }
        assert.equal(sent, 1, "an unchanged review sends once after policy refresh");
      }
      if (outcome === "error") reject(new ApiError("Nothing was sent.", 400));
      else if (outcome === "lost") reject(new Error("Reply lost"));
      else resolve({ status: outcome, next: { action: "servers_save" } });
      await new Promise(setImmediate);
      value = render();
      const sheet = reviewSheet(value);
      if (switchTo) {
        assert.equal(sheet, undefined, `${outcome}/${switchTo}: old send must close after completion`);
        assert.equal(value.result, null, `${outcome}/${switchTo}: no old result or follow-up on this connection`);
        assert.equal(value.error, "");
        assert.equal(refreshed, 0, "no refresh using the replacement connection");
        assert.equal(value.busy, false, "a stale completed send must release the review flow");
      } else if (leave) {
        assert.equal(sheet, undefined, "a late reply never reopens the sheet");
        assert.equal(value.busy, false, "the answered send releases the review flow");
        assert.equal(value.result.value.status, outcome === "lost" ? "unknown" : outcome === "error" ? "refused" : outcome);
      } else {
        assert.ok(sheet?.props.run.result, `${outcome}: current connection keeps its answered sheet`);
        assert.equal(!!sheet.props.onNext, outcome === "done");
      }
      assert.equal(followed, 0);
      assert.equal(sent, 1, "no retry");
    }
  }
  console.log(`reviewed action hook: ${cases} outcome/scope/Close/pending-policy cases passed`);
}
