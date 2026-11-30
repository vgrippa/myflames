function exportSVG() {
  var svg = document.querySelector('#chart-panel svg');
  if (!svg) { alert('No SVG found'); return; }
  var data = new XMLSerializer().serializeToString(svg);
  var blob = new Blob(['<?xml version="1.0" standalone="no"?>\n', data], {type: 'image/svg+xml'});
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'query-plan.svg';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(a.href);
}

function exportJSON() {
  // Export the embedded sidecar (same data the JSON-LD script carries).
  var script = document.querySelector('script[type="application/ld+json"]');
  if (!script) { alert('No sidecar found'); return; }
  var blob = new Blob([script.textContent], {type: 'application/json'});
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'query-analysis.json';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(a.href);
}

(function wireTeachBridge() {
  var hooks = window.__MYFLAMES_TEACH_HOOKS || [];
  if (!hooks.length) return;
  var complexityMap = window.__MYFLAMES_COMPLEXITY || {};
  var complexityCharts = window.__MYFLAMES_COMPLEXITY_CHARTS || {};

  var chart = document.getElementById("chart-panel");
  var ctaBtn = document.getElementById("open-teach-btn");
  var ctaHint = document.getElementById("teach-cta-hint");
  var dialog = document.getElementById("teach-dialog");
  var frame = document.getElementById("teach-dialog-frame");
  var closeBtn = document.getElementById("teach-dialog-close");
  var subtitle = document.getElementById("teach-dialog-subtitle");
  var selectedIndex = -1;

  function escapeHTML(s) {
    return String(s || "")
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // Build an HTML fragment that renders the Big O complexity for a given
  // operator — inserted inline at the bottom of each teach lesson so it's
  // just part of the lesson's regular content flow (no modal panel, no
  // floating overlay). Returns "" if we have no complexity for the op.
  function complexityFragmentFor(hook) {
    var folded = (hook && hook.match && hook.match.folded_label) || "";
    var info = folded ? complexityMap[folded] : null;
    if (!info || !info.big_o) return "";
    var chartSvg = complexityCharts[info.kind] || complexityCharts[""] || "";
    var conf = info.confidence || "exact";
    var confLine = "";
    if (conf !== "exact") {
      var confText = conf === "typical"
        ? "Confidence: typical (EXPLAIN does not expose every parameter)."
        : "Confidence: worst-case upper bound.";
      confLine = '<p class="mf-complexity-confidence">' + escapeHTML(confText) + "</p>";
    }
    var sevClass = "mf-sev-" + (info.severity || "medium");
    return ""
      + '<style>'
      + '  .mf-complexity-section { margin: 28px auto 16px; max-width: 900px; '
      +       'padding: 18px 22px 22px; background: #f8fafc; '
      +       'border: 1px solid #e2e8f0; border-radius: 10px; '
      +       'font-family: Inter, system-ui, -apple-system, BlinkMacSystemFont, sans-serif; }'
      + '  .mf-complexity-header { display: flex; justify-content: space-between; '
      +       'align-items: center; gap: 14px; margin-bottom: 10px; flex-wrap: wrap; }'
      + '  .mf-complexity-header h3 { margin: 0; font-size: 15px; font-weight: 700; '
      +       'color: #0f172a; letter-spacing: 0.1px; }'
      + '  .mf-complexity-badge { display: inline-block; padding: 4px 12px; '
      +       'border-radius: 999px; font-family: ui-monospace, Menlo, monospace; '
      +       'font-size: 13px; font-weight: 700; color: #0f172a; '
      +       'border: 1px solid rgba(0,0,0,0.12); }'
      + '  .mf-complexity-badge.mf-sev-good { background: rgb(100,180,180); }'
      + '  .mf-complexity-badge.mf-sev-medium { background: rgb(255,200,50); }'
      + '  .mf-complexity-badge.mf-sev-bad { background: rgb(255,90,90); color: #1a0000; }'
      + '  .mf-complexity-rationale { margin: 0 0 10px; color: #1f2937; '
      +       'font-size: 13.5px; line-height: 1.5; }'
      + '  .mf-complexity-confidence { margin: 0 0 10px; color: #64748b; '
      +       'font-size: 12px; font-style: italic; }'
      + '  .mf-complexity-chart { overflow-x: auto; }'
      + '  .mf-complexity-chart svg { max-width: 100%; height: auto; display: block; margin: 0 auto; }'
      + '</style>'
      + '<section class="mf-complexity-section" aria-labelledby="mf-complexity-heading">'
      +   '<header class="mf-complexity-header">'
      +     '<h3 id="mf-complexity-heading">Big O complexity</h3>'
      +     '<span class="mf-complexity-badge ' + sevClass + '">' + escapeHTML(info.big_o) + '</span>'
      +   '</header>'
      +   '<p class="mf-complexity-rationale">' + escapeHTML(info.rationale || "") + '</p>'
      +   confLine
      +   '<div class="mf-complexity-chart">' + chartSvg + '</div>'
      + '</section>';
  }

  function hookAt(idx) {
    var i = Number(idx);
    if (!isFinite(i) || i < 0 || i >= hooks.length) return null;
    return hooks[i];
  }
  function findTeachTarget(start) {
    var el = start;
    while (el && el !== document.body) {
      if (el.getAttribute && el.getAttribute("data-teach-index")) return el;
      el = el.parentNode;
    }
    return null;
  }
  function srcDocForHook(hook) {
    var lesson = hook.lesson;
    var tpl = document.getElementById("teach-tpl-" + lesson);
    if (!tpl) return "";
    var html = tpl.innerHTML || "";
    var payload = {
      controls: hook.controls || {},
      note: hook.note || ""
    };
    // JSON.stringify does not escape script terminators, U+2028/U+2029 or
    // "&", any of which can break out of the inline bootstrap below (plan
    // text like table names reaches note). Escape them as \uXXXX so the
    // srcdoc parser never sees a script terminator or markup from plan data.
    var payloadJson = JSON.stringify(payload).replace(/[<>&\u2028\u2029]/g, function(c) {
      return "\\u" + ("0000" + c.charCodeAt(0).toString(16)).slice(-4);
    });
    // Bootstrap the lesson's teachRuntime controls.
    var bootstrap = "<script>(function(){"
      + "var ctx=" + payloadJson + ";"
      + "function run(){"
      + "if(window.teachRuntime&&typeof window.teachRuntime.bootstrapFromObject==='function'){"
      + "window.teachRuntime.bootstrapFromObject(ctx);"
      + "}"
      + "}"
      // The report page cannot read this frame's DOM (sandboxed without
      // allow-same-origin), so the lesson measures itself and posts its
      // height; the parent sizes the iframe from that message. Once on
      // load, and again a beat later to catch post-load async content
      // growth (some lessons mount widgets after DOMContentLoaded).
      + "function sendSize(){"
      + "try{"
      + "var h=Math.max(document.documentElement.scrollHeight||0,document.body?document.body.scrollHeight||0:0,640);"
      + "parent.postMessage({type:'myflames-teach-size',height:h},'*');"
      + "}catch(_e){}"
      + "}"
      + "if(document.readyState==='loading'){document.addEventListener('DOMContentLoaded',run,{once:true});}else{run();}"
      + "if(document.readyState==='complete'){sendSize();setTimeout(sendSize,300);}"
      + "else{window.addEventListener('load',function(){sendSize();setTimeout(sendSize,300);},{once:true});}"
      + "})();<\/script>";
    // Append the Big O complexity section as normal in-page content —
    // after the lesson's main content but BEFORE the lesson's <footer>
    // ("Generated by myflames teach — …") so that footer stays as the
    // last visible element on the page.
    var complexity = complexityFragmentFor(hook);
    if (complexity && /<footer\b/i.test(html)) {
      html = html.replace(/<footer\b/i, function () { return complexity + "<footer"; });
    } else if (complexity && /<\/main>/i.test(html)) {
      html = html.replace(/<\/main>/i, function () { return "</main>" + complexity; });
    } else {
      // Last resort — fall back to just before </body>.
      html = /<\/body>/i.test(html)
        ? html.replace(/<\/body>/i, function () { return complexity + "</body>"; })
        : html + complexity;
    }
    // Bootstrap script goes before </body> as before. Every insertion above
    // and below uses a function replacer, so $&, $` and $' are never expanded
    // if plan text (the note in the bootstrap) ever reaches a replacement.
    if (/<\/body>/i.test(html)) {
      return html.replace(/<\/body>/i, function () { return bootstrap + "</body>"; });
    }
    return html + bootstrap;
  }
  // Iframe content scrolling inside the dialog made the Big O panel at
  // the bottom feel "pinned": the outer dialog didn't scroll, the iframe
  // did. The iframe is auto-sized to its content's height so the whole
  // dialog scrolls as one unit and the panel reads as a page-end footer.
  // The frame is sandboxed without allow-same-origin, so the parent cannot
  // read its DOM: the lesson posts its height (see the srcdoc bootstrap)
  // and only this frame's own messages are accepted (the workspace's
  // Teach.tsx uses the same event.source check). Until a message arrives
  // the CSS height (640px) applies.
  window.addEventListener("message", function(event) {
    if (!frame || event.source !== frame.contentWindow) return;
    var data = event.data;
    if (!data || data.type !== "myflames-teach-size") return;
    var h = Number(data.height);
    if (!isFinite(h) || h <= 0) return;
    frame.style.height = Math.max(h, 640) + "px";
  });
  function openForIndex(idx) {
    var hook = hookAt(idx);
    if (!hook || !dialog || !frame) return;
    selectedIndex = Number(idx);
    var lesson = hook.lesson || "lesson";
    if (subtitle) {
      subtitle.textContent = (hook.note || "").slice(0, 180) || ("Lesson: " + lesson);
    }
    // The frame announces its content height by postMessage once it loads
    // (see the srcdoc bootstrap); nothing here needs the load event.
    frame.setAttribute("srcdoc", srcDocForHook(hook));
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    }
  }
  function closeTeachDialog() {
    if (!dialog || !dialog.open) return;
    dialog.close();
    if (frame) frame.removeAttribute("srcdoc");
  }
  if (chart) {
    // Use capture phase so we see the click before SVG-internal handlers
    // call stopPropagation (diagram, flamegraph, tree all do this).
    chart.addEventListener("click", function(e) {
      var t = findTeachTarget(e.target);
      if (!t) return;
      var idx = t.getAttribute("data-teach-index");
      var hook = hookAt(idx);
      if (!hook) return;
      selectedIndex = Number(idx);
      if (ctaBtn) ctaBtn.hidden = false;
      if (ctaHint) {
        ctaHint.textContent = "Selected: " + (hook.note || hook.lesson || "operator");
      }
    }, true);
  }
  if (ctaBtn) {
    ctaBtn.addEventListener("click", function() {
      if (selectedIndex >= 0) openForIndex(selectedIndex);
    });
  }
  if (closeBtn) closeBtn.addEventListener("click", closeTeachDialog);
  if (dialog) {
    dialog.addEventListener("click", function(evt) {
      var rect = dialog.getBoundingClientRect();
      var inside = (
        evt.clientX >= rect.left &&
        evt.clientX <= rect.right &&
        evt.clientY >= rect.top &&
        evt.clientY <= rect.bottom
      );
      if (!inside) closeTeachDialog();
    });
    dialog.addEventListener("close", function() {
      if (frame) frame.removeAttribute("srcdoc");
    });
  }
  window.addEventListener("keydown", function(e) {
    if (e.key === "Escape") closeTeachDialog();
  });

  // Slice 4 / U3: when the URL hash targets a glossary item, make sure
  // its wrapper <details> is open. Pure CSS can't toggle [open] so a
  // small shim runs on load and on every hashchange.
  function openGlossaryForHash() {
    var h = (window.location.hash || "").replace(/^#/, "");
    if (!h || h.indexOf("gloss-") !== 0) return;
    var el = document.getElementById(h);
    if (!el) return;
    var details = el.closest ? el.closest("details") : null;
    if (details && !details.open) details.open = true;
    // Re-scroll after opening — some browsers ignore the initial
    // :target scroll when the element was inside a collapsed details.
    try { el.scrollIntoView({block: "center"}); } catch (_) {}
  }
  window.addEventListener("hashchange", openGlossaryForHash);
  if (document.readyState !== "loading") openGlossaryForHash();
  else document.addEventListener("DOMContentLoaded", openGlossaryForHash,
                                  {once: true});
})();
