/* html-review annotation overlay.
   Lets the user mark suggested edits (custom / replace / delete / insert) on a
   rendered HTML page, anchored to text ranges or elements, and submit them back
   to the agent, plus start comment threads the agent replies to live (threads
   are server-side state, never part of the file). Live-reloads when the agent
   edits the underlying file. */
(function () {
  "use strict";
  if (window.__hrReview) return;
  window.__hrReview = true;

  var API = "/__review__/";
  // Session token from the page URL; the server rejects POSTs without it so
  // other local processes / cross-origin pages can't forge feedback. The
  // custom header also forces a CORS preflight the server never answers.
  var TOKEN = new URLSearchParams(location.search).get("t") || "";
  function post(path, body) {
    return fetch(API + path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Review-Token": TOKEN },
      body: JSON.stringify(body)
    });
  }
  var TOOLS = ["comment", "custom", "replace", "delete", "insert"];
  var mode = "browse";   // "browse" | "annotate"
  var tool = null;       // one of TOOLS when annotating
  var anns = [];         // pending edits: {id, n, kind, anchor, note, _t}
  var progress = { in_progress: 0, completed: 0 };  // server-side round counts
  var threads = [];      // comment threads, fetched from the server
  var lastRev = -1;      // threads.json revision last rendered
  var counter = 0;
  var hovered = null;

  // ---------- small DOM helpers ----------
  function el(tag, attrs, html) {
    var n = document.createElement(tag);
    if (attrs) for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (html != null) n.innerHTML = html;
    return n;
  }
  function isOurs(node) {
    var e = node && node.nodeType === 1 ? node : node && node.parentElement;
    return !!(e && e.closest("#hr-toolbar, #hr-markers, #hr-modal, #hr-toast, #hr-comments"));
  }

  // ---------- anchoring ----------
  function cssPath(node) {
    var e = node && node.nodeType === 1 ? node : node && node.parentElement;
    if (!e) return "";
    var parts = [];
    while (e && e.nodeType === 1 && e.tagName.toLowerCase() !== "html") {
      if (e.id) { parts.unshift("#" + CSS.escape(e.id)); break; }
      var sel = e.tagName.toLowerCase();
      var p = e.parentElement;
      if (p) {
        var same = Array.prototype.filter.call(p.children, function (c) {
          return c.tagName === e.tagName;
        });
        if (same.length > 1) sel += ":nth-of-type(" + (same.indexOf(e) + 1) + ")";
      }
      parts.unshift(sel);
      e = p;
    }
    return parts.join(" > ");
  }

  function textAnchor(range) {
    // prefix/suffix come from the containers that actually hold the range's
    // endpoints — a selection can start and end in different text nodes. A
    // triple-click yields element containers whose offsets are child indexes,
    // not character positions; no usable context there, so leave it empty.
    var sc = range.startContainer, ec = range.endContainer;
    var startText = sc.nodeType === 3 ? sc.textContent || "" : "";
    var endText = ec.nodeType === 3 ? ec.textContent || "" : "";
    return {
      type: "text",
      quote: range.toString(),
      prefix: startText.slice(Math.max(0, range.startOffset - 48), range.startOffset),
      suffix: endText.slice(range.endOffset, range.endOffset + 48),
      selector: cssPath(range.commonAncestorContainer)
    };
  }

  function precedingHeading(elm) {
    var hs = document.querySelectorAll("h1,h2,h3,h4,h5,h6");
    var best = null;
    for (var i = 0; i < hs.length; i++) {
      if (hs[i].compareDocumentPosition(elm) & Node.DOCUMENT_POSITION_FOLLOWING) best = hs[i];
      else break;
    }
    return best ? (best.textContent || "").trim().replace(/\s+/g, " ").slice(0, 80) : null;
  }

  function elementAnchor(elm) {
    var out = elm.outerHTML || "";
    return {
      type: "element",
      tag: elm.tagName.toLowerCase(),
      selector: cssPath(elm),
      heading: precedingHeading(elm),
      snippet: out.length > 320 ? out.slice(0, 320) + "…" : out
    };
  }

  // ---------- modal note entry ----------
  function ask(title, sub, placeholder, initial) {
    return new Promise(function (resolve) {
      var wrap = el("div", { id: "hr-modal" });
      wrap.appendChild(el("div", { class: "hr-modal-card" },
        '<div class="hr-modal-t"></div>' +
        '<div class="hr-modal-sub"></div>' +
        '<textarea class="hr-modal-ta" rows="4"></textarea>' +
        '<div class="hr-modal-b"><span class="hr-modal-hint"></span>' +
        '<button class="hr-cancel">Cancel</button>' +
        '<button class="hr-ok">Save</button></div>'));
      wrap.querySelector(".hr-modal-t").textContent = title;
      wrap.querySelector(".hr-modal-sub").textContent = sub || "";
      wrap.querySelector(".hr-modal-hint").textContent =
        (navigator.platform.indexOf("Mac") > -1 ? "⌘" : "ctrl") + "↵ save · esc cancel";
      var ta = wrap.querySelector(".hr-modal-ta");
      ta.placeholder = placeholder || "";
      ta.value = initial || "";
      document.body.appendChild(wrap);
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
      function done(v) { wrap.remove(); resolve(v); }
      wrap.querySelector(".hr-ok").onclick = function () { done(ta.value.trim()); };
      wrap.querySelector(".hr-cancel").onclick = function () { done(null); };
      wrap.addEventListener("mousedown", function (e) { if (e.target === wrap) done(null); });
      ta.addEventListener("keydown", function (e) {
        if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) done(ta.value.trim());
        else if (e.key === "Escape") { e.stopPropagation(); done(null); }
      });
    });
  }

  // ---------- annotation lifecycle ----------
  // Pending annotations survive the live reload (sessionStorage is per-tab, so
  // they never leak into another review). After a reload the _t element is
  // re-resolved from the anchor's selector.
  var ANN_KEY = "hrAnns";
  function resolveEl(anchor) {
    try { return anchor && anchor.selector ? document.querySelector(anchor.selector) : null; }
    catch (e) { return null; }
  }
  // Rebuild a live Range for a text anchor so its marker hugs the selected
  // text rather than the whole container. Used after reloads, where the
  // original selection Range is gone; returns null when the quote can't be
  // found (the marker then falls back to the container element).
  function findTextRange(anchor) {
    if (!anchor || anchor.type !== "text" || !anchor.quote) return null;
    var root = resolveEl(anchor) || document.body;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function (n) {
        return isOurs(n) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
      }
    });
    var nodes = [], full = "", n;
    while ((n = walker.nextNode())) {
      nodes.push({ node: n, start: full.length });
      full += n.textContent;
    }
    var hits = [], i = full.indexOf(anchor.quote);
    while (i !== -1) { hits.push(i); i = full.indexOf(anchor.quote, i + 1); }
    if (!hits.length) return null;
    var at = hits[0];
    if (hits.length > 1 && anchor.prefix) {
      for (var h = 0; h < hits.length; h++) {
        if (full.slice(Math.max(0, hits[h] - anchor.prefix.length), hits[h]) === anchor.prefix) {
          at = hits[h];
          break;
        }
      }
    }
    var range = document.createRange();
    function place(pos, isStart) {
      for (var k = 0; k < nodes.length; k++) {
        var s = nodes[k].start, len = nodes[k].node.textContent.length;
        if (pos <= s + len) {
          if (isStart) range.setStart(nodes[k].node, pos - s);
          else range.setEnd(nodes[k].node, pos - s);
          return true;
        }
      }
      return false;
    }
    return place(at, true) && place(at + anchor.quote.length, false) ? range : null;
  }
  function persist() {
    try {
      sessionStorage.setItem(ANN_KEY, JSON.stringify(anns.map(function (a) {
        return { id: a.id, n: a.n, kind: a.kind, anchor: a.anchor, note: a.note };
      })));
    } catch (e) {}
  }
  function restoreAnns() {
    var saved = [];
    try { saved = JSON.parse(sessionStorage.getItem(ANN_KEY) || "[]"); } catch (e) {}
    saved.forEach(function (a) {
      a._t = resolveEl(a.anchor);
      a._r = findTextRange(a.anchor);
      anns.push(a);
      if (a.n > counter) counter = a.n;
    });
  }

  // ---------- comment threads (server-side state, never part of the file) ----------
  function fetchThreads() {
    fetch(API + "threads", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        lastRev = d.rev || 0;
        threads = (d.threads || []).map(function (t) {
          t._t = resolveEl(t.anchor);
          t._r = findTextRange(t.anchor);
          return t;
        });
        renderThreads();
        layout();
      }).catch(function () {});
  }

  function postThread(anchor, text, id) {
    return post("thread",
      id ? { id: id, text: text } : { anchor: anchor, text: text }
    ).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      toast(id ? "Reply posted." : "Comment posted — the agent replies here in the panel.");
      fetchThreads();
    }).catch(function (e) { toast("Comment failed: " + e); });
  }

  async function replyThread(t) {
    var note = await ask("Reply to comment C" + t.n, threadQuote(t), "Your reply…");
    if (note) postThread(null, note, t.id);
  }

  var dismissArmed = {};
  function dismissThread(id) {
    if (!dismissArmed[id]) {
      dismissArmed[id] = setTimeout(function () { delete dismissArmed[id]; }, 3500);
      toast("Click ✕ again to dismiss this thread.");
      return;
    }
    clearTimeout(dismissArmed[id]);
    delete dismissArmed[id];
    post("thread/dismiss", { id: id })
      .then(function () { toast("Thread dismissed."); fetchThreads(); })
      .catch(function () {});
  }

  function threadQuote(t) {
    var a = t.anchor || {};
    // cards are user-facing: show the anchored text, not raw markup
    var q = a.quote || (a.snippet || "").replace(/<[^>]*>/g, "") || a.selector || "";
    return q.replace(/\s+/g, " ").trim().slice(0, 80);
  }

  // Threads render as cards in the page's right margin, each connected to its
  // anchor by a thin leader line drawn on an SVG layer.
  var commentsLayer, linksSvg;
  var SVG_NS = "http://www.w3.org/2000/svg";
  var CARD_W = 260;

  function buildCard(t) {
    var card = el("div", { class: "hr-th", title: "Scroll to target" });
    var head = el("div", { class: "hr-th-h" });
    head.appendChild(el("span", { class: "hr-th-n" }, "C" + t.n));
    var q = el("span", { class: "hr-th-q" });
    q.textContent = threadQuote(t);
    head.appendChild(q);
    var rm = el("span", { class: "hr-rm", title: "dismiss thread" }, "×");
    rm.onclick = function (e) { e.stopPropagation(); dismissThread(t.id); };
    head.appendChild(rm);
    card.appendChild(head);
    var body = el("div", { class: "hr-th-b" });
    (t.messages || []).forEach(function (m) {
      var row = el("div", { class: "hr-th-m" });
      row.appendChild(el("span", { class: "hr-th-w w-" + m.who },
        m.who === "agent" ? "agent" : "you"));
      var tx = el("span", { class: "hr-th-t" });
      tx.textContent = m.text;
      row.appendChild(tx);
      body.appendChild(row);
    });
    var last = (t.messages || [])[(t.messages || []).length - 1];
    if (last && last.who === "user") {
      body.appendChild(el("div", { class: "hr-th-wait" }, "awaiting reply…"));
    }
    card.appendChild(body);
    var act = el("div", { class: "hr-th-a" });
    var rep = el("button", { class: "hr-th-reply" }, "Reply");
    rep.onclick = function (e) { e.stopPropagation(); replyThread(t); };
    act.appendChild(rep);
    card.appendChild(act);
    card.onclick = function () {
      if (t._t && t._t.scrollIntoView) t._t.scrollIntoView({ block: "center", behavior: "smooth" });
    };
    return card;
  }

  function renderThreads() {
    if (!commentsLayer) return;
    commentsLayer.innerHTML = "";
    threads.forEach(function (t) {
      t._card = buildCard(t);
      commentsLayer.appendChild(t._card);
    });
    positionThreads();
  }

  function positionThreads() {
    if (!commentsLayer || !linksSvg) return;
    linksSvg.innerHTML = "";
    var x = Math.max(8, window.innerWidth - CARD_W - 16);
    var order = threads.slice().sort(function (a, b) {
      var ra = targetRect(a), rb = targetRect(b);
      return (ra ? ra.top : 1e9) - (rb ? rb.top : 1e9);
    });
    // cards follow their anchor (even off-screen); nextTop only prevents
    // successive cards from overlapping. The toolbar shares the right rail
    // and sits above this layer, so treat its band as occupied.
    var barRect = bar ? bar.getBoundingClientRect() : null;
    var obstacle = barRect && barRect.right > x ? barRect : null;
    var nextTop = -1e9;
    order.forEach(function (t) {
      if (!t._card) return;
      var r = targetRect(t);
      var top = Math.max(r ? r.top : Math.max(nextTop, 8), nextTop);
      if (obstacle && top < obstacle.bottom + 8 &&
          top + t._card.offsetHeight > obstacle.top - 8) {
        top = obstacle.bottom + 8;
      }
      t._card.style.left = x + "px";
      t._card.style.top = top + "px";
      nextTop = top + t._card.offsetHeight + 8;
      if (!r || r.right + 6 >= x) return;
      var ln = document.createElementNS(SVG_NS, "line");
      ln.setAttribute("x1", r.right + 3);
      ln.setAttribute("y1", r.top + 10);
      ln.setAttribute("x2", x);
      ln.setAttribute("y2", top + 13);
      linksSvg.appendChild(ln);
      var dot = document.createElementNS(SVG_NS, "circle");
      dot.setAttribute("cx", r.right + 3);
      dot.setAttribute("cy", r.top + 10);
      dot.setAttribute("r", "2.5");
      linksSvg.appendChild(dot);
    });
  }

  function add(kind, anchor, note, target, range) {
    counter++;
    anns.push({ id: "a" + counter, n: counter, kind: kind, anchor: anchor,
                note: note || null, _t: target, _r: range || null });
    persist();
    renderList();
    layout();
    toast("Added #" + counter + " (" + kind + ")");
  }

  function remove(id) {
    anns = anns.filter(function (a) { return a.id !== id; });
    persist();
    renderList();
    layout();
  }

  async function editAnn(a) {
    var note = await ask(
      "Edit " + a.kind + " #" + a.n,
      threadQuote(a),
      "Your note…",
      a.note || "");
    if (!note || note === a.note) return;
    a.note = note;
    persist();
    renderList();
    toast("Updated #" + a.n);
  }

  function targetRect(a) {
    if (a._r) {
      // text anchors: hug the selected range, not its container
      var rr = a._r.getBoundingClientRect();
      if (rr && (rr.width || rr.height)) return rr;
    }
    var t = a._t;
    if (!t) return null;
    var r = t.getBoundingClientRect ? t.getBoundingClientRect() : null;
    return r && (r.width || r.height) ? r : null;
  }

  async function createFromText(range, kind) {
    var anchor = textAnchor(range);
    var snippet = anchor.quote.length > 60 ? anchor.quote.slice(0, 60) + "…" : anchor.quote;
    var holder = range.startContainer.parentElement;
    // clone before the selection is cleared — getRangeAt ranges can be
    // mutated by later selection changes
    var live = range.cloneRange();
    if (kind === "delete") return add(kind, anchor, null, holder, live);
    var note = await ask(
      kind === "comment" ? "Comment on selection" :
      kind === "replace" ? "Replace selected text" : "Custom edit on selection",
      "“" + snippet + "”",
      kind === "comment" ? "Start a comment thread…" :
      kind === "replace" ? "New text, or an instruction…" : "Describe the change…");
    if (!note) return;
    if (kind === "comment") return postThread(anchor, note);
    add(kind, anchor, note, holder, live);
  }

  async function createFromElement(elm, kind) {
    var anchor = elementAnchor(elm);
    var label = "<" + anchor.tag + ">";
    if (kind === "delete") return add(kind, anchor, null, elm);
    var note = await ask(
      kind === "comment" ? "Comment on " + label :
      kind === "insert" ? "Insert after " + label :
      kind === "replace" ? "Replace " + label : "Custom edit on " + label,
      anchor.snippet.replace(/\s+/g, " ").slice(0, 90),
      kind === "comment" ? "Start a comment thread…" :
      kind === "insert" ? "Content to add after this element…" :
      kind === "replace" ? "New content, or an instruction…" : "Describe the change…");
    if (!note) return;
    if (kind === "comment") return postThread(anchor, note);
    add(kind, anchor, note, elm);
  }

  // ---------- page interaction ----------
  function onMove(e) {
    if (mode !== "annotate" || isOurs(e.target)) { clearHover(); return; }
    if (e.target === hovered) return;
    clearHover();
    hovered = e.target;
    hovered.classList.add("hr-hover");
  }
  function clearHover() {
    if (hovered) {
      hovered.classList.remove("hr-hover");
      // don't leave a class="" residue that would pollute snippet anchors
      if (!hovered.getAttribute("class")) hovered.removeAttribute("class");
      hovered = null;
    }
  }

  function onClick(e) {
    if (mode !== "annotate" || !tool || isOurs(e.target)) return;
    e.preventDefault();
    e.stopPropagation();
    clearHover();
    var sel = window.getSelection();
    var hasText = sel && !sel.isCollapsed && sel.toString().trim();
    if (hasText && tool !== "insert") {
      var range = sel.getRangeAt(0);
      if (!isOurs(range.commonAncestorContainer)) createFromText(range, tool);
      sel.removeAllRanges();
    } else {
      createFromElement(e.target, tool);
    }
  }

  // ---------- marker layer ----------
  var markers = el("div", { id: "hr-markers" });
  function mark(kind, label, r) {
    var box = el("div", { class: "hr-box k-" + kind });
    box.style.cssText += ";left:" + r.left + "px;top:" + r.top + "px;width:" +
      r.width + "px;height:" + r.height + "px";
    var bx = kind === "insert" ? r.left + r.width : r.left;
    var by = kind === "insert" ? r.bottom : r.top;
    var badge = el("div", { class: "hr-badge k-" + kind }, label);
    badge.style.cssText += ";left:" + bx + "px;top:" + by + "px";
    markers.appendChild(box);
    markers.appendChild(badge);
  }
  function layout() {
    markers.innerHTML = "";
    anns.forEach(function (a) {
      var r = targetRect(a);
      if (r) mark(a.kind, String(a.n), r);
    });
    // threads get an anchor box only — the margin card carries the label
    threads.forEach(function (t) {
      var r = targetRect(t);
      if (!r) return;
      var box = el("div", { class: "hr-box k-comment" });
      box.style.cssText += ";left:" + r.left + "px;top:" + r.top + "px;width:" +
        r.width + "px;height:" + r.height + "px";
      markers.appendChild(box);
    });
    positionThreads();
  }

  // ---------- toolbar ----------
  var listEl, modeEl, bar, submitBtn, statusEl;
  function updateSubmit() {
    if (!submitBtn) return;
    submitBtn.disabled = !anns.length;
    submitBtn.textContent = anns.length ? "Submit " + anns.length : "Submit";
  }
  // Status line for rapid sessions where the user batches ahead of the agent:
  // submitted-but-not-yet-acked items are "in progress", pending panel items
  // are "not submitted", acked rounds are "completed".
  function renderStatus() {
    if (!statusEl) return;
    var total = progress.in_progress + progress.completed + anns.length;
    statusEl.style.display = total ? "" : "none";
    statusEl.textContent = progress.in_progress + " in progress · " +
      anns.length + " not submitted · " + progress.completed + " completed";
  }
  function renderList() {
    updateSubmit();
    renderStatus();
    listEl.innerHTML = "";
    if (!anns.length) {
      listEl.appendChild(el("div", { id: "hr-empty" },
        "No annotations yet. Pick a tool, then click an element or select text."));
      return;
    }
    anns.forEach(function (a) {
      var item = el("div", { class: "hr-item k-" + a.kind, title: "Scroll to target" });
      var q = a.anchor.quote || a.anchor.snippet || a.anchor.selector || "";
      item.appendChild(el("span", { class: "hr-num" }, String(a.n)));
      var meta = el("div", { class: "hr-meta" });
      meta.appendChild(el("div", { class: "hr-kind" }, a.kind));
      meta.appendChild(el("div", { class: "hr-q" }, escapeHtml(q.replace(/\s+/g, " ").slice(0, 80))));
      if (a.note) meta.appendChild(el("div", { class: "hr-note" }, escapeHtml(a.note)));
      // anchor lost (e.g. that region changed in the last round): no marker is
      // drawn, so tell the user rather than let them submit a stale anchor
      if (!a._t || !a._t.isConnected) {
        meta.appendChild(el("div", { class: "hr-lost" },
          "anchor not found on the current page — remove (×) and re-add"));
      }
      item.appendChild(meta);
      if (a.note != null) {
        var ed = el("span", { class: "hr-ed", title: "edit note" }, "✎");
        ed.onclick = function (e) { e.stopPropagation(); editAnn(a); };
        item.appendChild(ed);
      }
      var rm = el("span", { class: "hr-rm", title: "remove" }, "×");
      rm.onclick = function (e) { e.stopPropagation(); remove(a.id); };
      item.appendChild(rm);
      item.onclick = function () {
        if (a._t && a._t.scrollIntoView) a._t.scrollIntoView({ block: "center", behavior: "smooth" });
      };
      listEl.appendChild(item);
    });
  }
  function escapeHtml(s) {
    return s.replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function setTool(t) {
    tool = t;
    mode = "annotate";
    document.body.classList.add("hr-annotating");
    refreshButtons();
  }
  function setBrowse() {
    tool = null;
    mode = "browse";
    document.body.classList.remove("hr-annotating");
    clearHover();
    refreshButtons();
  }
  function refreshButtons() {
    TOOLS.forEach(function (t) {
      bar.querySelector(".hr-" + t).classList.toggle("hr-active", mode === "annotate" && tool === t);
    });
    bar.querySelector("#hr-browse").classList.toggle("hr-active", mode === "browse");
    modeEl.textContent = mode === "annotate" ? tool + " mode" : "browsing";
    modeEl.className = mode === "annotate" && tool ? "k-" + tool : "";
  }

  async function submit() {
    if (!anns.length) { toast("Nothing to submit"); return; }
    var payload = {
      annotations: anns.map(function (a) {
        return { id: a.id, kind: a.kind, anchor: a.anchor, note: a.note };
      })
    };
    try {
      var r = await post("submit", payload);
      if (!r.ok) throw new Error("HTTP " + r.status);
    } catch (err) { toast("Submit failed: " + err); return; }
    // optimistic: the poll confirms within a second
    progress.in_progress += payload.annotations.length;
    anns = [];
    persist();
    renderList();
    layout();
    setBrowse();
    toast("Submitted — the agent is applying edits; the page will refresh.", 9000);
  }

  var finishArmed = null;
  async function finish() {
    if (anns.length && !finishArmed) {
      finishArmed = setTimeout(function () { finishArmed = null; }, 3500);
      toast(anns.length + " annotation" + (anns.length > 1 ? "s" : "") +
        " not submitted — click Finish again to discard and end the review.", 3500);
      return;
    }
    clearTimeout(finishArmed);
    try { await post("finish", {}); } catch (e) {}
    anns = [];
    persist();
    bar.innerHTML = '<div id="hr-empty">Review complete. You can close this tab.</div>';
  }

  // ---------- toast ----------
  var toastTimer;
  function toast(msg, ms) {
    var t = document.getElementById("hr-toast");
    if (!t) { t = el("div", { id: "hr-toast" }); document.body.appendChild(t); }
    t.textContent = msg;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.remove(); }, ms || 2500);
  }

  // ---------- overlay theme ----------
  // Dark mode for the overlay chrome only; the page keeps its own colors.
  var THEME_KEY = "hrTheme";
  function setDark(dark) {
    document.body.classList.toggle("hr-dark", dark);
    var b = document.getElementById("hr-theme");
    if (b) {
      b.textContent = dark ? "☀︎" : "☾";
      b.title = "Switch overlay to " + (dark ? "light" : "dark") + " mode";
    }
    try { localStorage.setItem(THEME_KEY, dark ? "dark" : "light"); } catch (e) {}
  }

  // ---------- draggable panel ----------
  var POS_KEY = "hrToolbarPos";
  function clampPos(bar, x, y) {
    var maxX = window.innerWidth - bar.offsetWidth - 4;
    var maxY = window.innerHeight - bar.offsetHeight - 4;
    return [Math.max(4, Math.min(x, maxX)), Math.max(4, Math.min(y, maxY))];
  }
  function restorePos(bar) {
    try {
      var s = JSON.parse(localStorage.getItem(POS_KEY) || "null");
      if (!s) return;
      var c = clampPos(bar, s.x, s.y);
      bar.style.left = c[0] + "px"; bar.style.top = c[1] + "px";
      bar.style.right = "auto"; bar.style.bottom = "auto";
    } catch (e) {}
  }
  function makeDraggable(bar, handle) {
    if (!handle) return;
    var sx, sy, ox, oy, on = false;
    handle.addEventListener("mousedown", function (e) {
      // buttons in the handle (theme toggle) are clicks, not drags
      if (e.target.closest && e.target.closest("button")) return;
      on = true;
      var r = bar.getBoundingClientRect();
      bar.style.left = r.left + "px"; bar.style.top = r.top + "px";
      bar.style.right = "auto"; bar.style.bottom = "auto";
      sx = e.clientX; sy = e.clientY; ox = r.left; oy = r.top;
      e.preventDefault();
      document.addEventListener("mousemove", move, true);
      document.addEventListener("mouseup", up, true);
    });
    function move(e) {
      if (!on) return;
      var c = clampPos(bar, ox + (e.clientX - sx), oy + (e.clientY - sy));
      bar.style.left = c[0] + "px"; bar.style.top = c[1] + "px";
      positionThreads();
    }
    function up() {
      on = false;
      document.removeEventListener("mousemove", move, true);
      document.removeEventListener("mouseup", up, true);
      try {
        localStorage.setItem(POS_KEY, JSON.stringify({ x: parseInt(bar.style.left, 10), y: parseInt(bar.style.top, 10) }));
      } catch (e) {}
    }
  }

  // ---------- live reload + thread refresh ----------
  var baseMtime = null;
  setInterval(function () {
    fetch(API + "mtime", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        if (baseMtime === null) baseMtime = d.mtime;
        else if (d.mtime > baseMtime) { location.reload(); return; }
        if (d.rev !== undefined && d.rev !== lastRev) fetchThreads();
        progress.in_progress = d.in_progress || 0;
        progress.completed = d.completed || 0;
        renderStatus();
      }).catch(function () {});
  }, 1000);

  // ---------- build UI ----------
  function build() {
    bar = el("div", { id: "hr-toolbar" });
    bar.appendChild(el("div", { id: "hr-title" },
      "<span class=\"hr-tt\">HTML Review</span>" +
      "<span class=\"hr-title-r\"><span id=\"hr-mode\">browsing</span>" +
      "<button id=\"hr-theme\" type=\"button\">☾</button></span>"));
    var labels = { comment: "Comment", custom: "Custom", replace: "Replace",
                   "delete": "Delete", insert: "Insert" };
    function toolButton(t) {
      var b = el("button", { class: "hr-tool hr-" + t }, '<i class="hr-chip"></i>' + labels[t]);
      b.onclick = function () { setTool(t); };
      return b;
    }
    var row1 = el("div", { class: "hr-row" });
    ["insert", "delete", "replace"].forEach(function (t) { row1.appendChild(toolButton(t)); });
    bar.appendChild(row1);
    var row2 = el("div", { class: "hr-row" });
    ["comment", "custom"].forEach(function (t) { row2.appendChild(toolButton(t)); });
    var browseBtn = el("button", { id: "hr-browse", title: "Interact with the page normally" }, "Browse");
    browseBtn.onclick = setBrowse;
    row2.appendChild(browseBtn);
    bar.appendChild(row2);
    listEl = el("div", { id: "hr-list" });
    bar.appendChild(listEl);
    var actions = el("div", { id: "hr-actions" });
    submitBtn = el("button", { id: "hr-submit" }, "Submit");
    submitBtn.onclick = submit;
    var fin = el("button", { id: "hr-finish" }, "Finish");
    fin.onclick = finish;
    actions.appendChild(submitBtn);
    actions.appendChild(fin);
    bar.appendChild(actions);
    statusEl = el("div", { id: "hr-status" });
    bar.appendChild(statusEl);

    document.body.appendChild(markers);
    linksSvg = document.createElementNS(SVG_NS, "svg");
    linksSvg.setAttribute("id", "hr-links");
    document.body.appendChild(linksSvg);
    commentsLayer = el("div", { id: "hr-comments" });
    document.body.appendChild(commentsLayer);
    document.body.appendChild(bar);
    modeEl = bar.querySelector("#hr-mode");
    restoreAnns();
    renderList();
    fetchThreads();
    layout();
    restorePos(bar);
    makeDraggable(bar, bar.querySelector("#hr-title"));
    bar.querySelector("#hr-theme").onclick = function () {
      setDark(!document.body.classList.contains("hr-dark"));
    };
    var savedTheme = null;
    try { savedTheme = localStorage.getItem(THEME_KEY); } catch (e) {}
    setDark(savedTheme === "dark");

    document.addEventListener("mousemove", onMove, true);
    document.addEventListener("click", onClick, true);
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && mode === "annotate" && !document.getElementById("hr-modal")) setBrowse();
    });
    window.addEventListener("scroll", layout, true);
    window.addEventListener("resize", layout);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", build);
  } else {
    build();
  }
})();
