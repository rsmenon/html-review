/* html-review annotation overlay.
   Lets the user mark suggested edits (custom / replace / delete / insert) on a
   rendered HTML page, anchored to text ranges or elements, and submit them back
   to the agent, plus start comment threads the agent replies to live (threads
   are server-side state, never part of the file). Anchors carry exact offsets
   into the page's raw source (mapped through an entity/tag-aware scan) and the
   page's path, so one review can span linked sibling pages. Reloads once per
   round: file changes are held while a round is in flight and released by the
   agent's ack. */
(function () {
  "use strict";
  if (window.__hrReview) return;
  window.__hrReview = true;

  var API = "/__review__/";
  // Session token from the page URL; the server rejects POSTs without it so
  // other local processes / cross-origin pages can't forge feedback. The
  // custom header also forces a CORS preflight the server never answers.
  // Cached per-tab so it survives navigation to sibling pages, whose links
  // don't carry the ?t= query.
  var TOKEN = new URLSearchParams(location.search).get("t") || "";
  try {
    if (TOKEN) sessionStorage.setItem("hrToken", TOKEN);
    else TOKEN = sessionStorage.getItem("hrToken") || "";
  } catch (e) {}
  // Server-relative path of this page and of the file the review was launched
  // on, both read from data-* attributes the server puts on this script tag.
  // Not an inline <script>: a document with a strict CSP drops one silently,
  // and the overlay would come up not knowing which page it is on. Anchors
  // carry PAGE so one round can span multiple pages.
  var CFG = (function () {
    var s = document.currentScript ||
      document.querySelector("script[data-hr-page]");
    return (s && s.dataset) || {};
  })();
  var PAGE = CFG.hrPage || "";
  var TARGET = CFG.hrTarget || PAGE;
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
  var inflight = [];     // submitted rounds not yet applied: {round, items}
  // Annotations the agent acked but deliberately left unapplied, keyed
  // "<round>:<id>" — ids restart each round, so a bare id is ambiguous.
  var deferred = [];
  function isDeferred(round, it) {
    return deferred.indexOf(round + ":" + it.id) !== -1;
  }
  // Per-item outcomes the agent reported, keyed "<round>:<id>".
  var results = {};
  function resultOf(round, it) { return results[round + ":" + it.id] || null; }
  // An item whose round was acked normally drops out of the panel. One that
  // was deferred, or that failed / was skipped, stays: the user has to be
  // able to read what happened to it.
  function heldBack(round, it) {
    if (isDeferred(round, it)) return true;
    var r = resultOf(round, it);
    return !!(r && r.status !== "applied");
  }
  var progress = { in_progress: 0, completed: 0 };  // server-side round counts
  // active | finishing | finished, from the poll; drives the finishing panel.
  var reviewStatus = "active";
  var outstandingNow = null;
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

  // ---------- source mapping ----------
  // The page's raw source, fetched once per load and scanned into a decoded
  // text stream aligned with the DOM's text (tags and comments skipped,
  // entities decoded, CRLF normalized), with per-character raw offsets. Lets
  // anchors carry exact source spans instead of leaving the agent to
  // fuzzy-match rendered text back to the file.
  var src = null; // {mtime, dec, start, end}
  // Entity decoding runs in tiers: numeric refs arithmetically, this table
  // for the common named refs (pure, fast, Node-testable), then the browser's
  // parser for anything else (decodeUnknown below).
  var NAMED = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'",
    nbsp: "\u00a0", shy: "\u00ad", mdash: "\u2014", ndash: "\u2013",
    hellip: "\u2026", ldquo: "\u201c", rdquo: "\u201d", lsquo: "\u2018",
    rsquo: "\u2019", copy: "\u00a9", reg: "\u00ae", trade: "\u2122",
    deg: "\u00b0", middot: "\u00b7", bull: "\u2022", times: "\u00d7",
    divide: "\u00f7", plusmn: "\u00b1", laquo: "\u00ab", raquo: "\u00bb",
    sect: "\u00a7", para: "\u00b6", euro: "\u20ac", pound: "\u00a3",
    yen: "\u00a5", cent: "\u00a2", micro: "\u00b5", dagger: "\u2020",
    Dagger: "\u2021", permil: "\u2030", larr: "\u2190", rarr: "\u2192",
    uarr: "\u2191", darr: "\u2193" };
  // Tier 3 for names outside the table: let the browser's own parser decode
  // (full HTML5 coverage, all 2,231 names), memoized per distinct name.
  // DOMParser builds an inert document and is not a Trusted-Types sink; if it
  // still throws (or doesn't exist — e.g. the Node test harness), the entity
  // stays literal and the anchor falls back to search heuristics — fail-safe.
  var entMemo = {};
  function decodeUnknown(name) {
    if (entMemo.hasOwnProperty(name)) return entMemo[name];
    var out = null;
    try {
      var body = new DOMParser()
        .parseFromString("<!doctype html><body>&" + name + ";", "text/html").body;
      var t = body ? body.textContent : "";
      if (t && t !== "&" + name + ";") out = t;
    } catch (e) {}
    return (entMemo[name] = out);
  }
  function decodeEntity(text, i) {
    var m = /^&#x([0-9a-fA-F]{1,6});/.exec(text.slice(i, i + 10));
    if (m) return [String.fromCodePoint(parseInt(m[1], 16)), m[0].length];
    m = /^&#([0-9]{1,7});/.exec(text.slice(i, i + 10));
    if (m) return [String.fromCodePoint(parseInt(m[1], 10)), m[0].length];
    m = /^&([a-zA-Z][a-zA-Z0-9]{1,31});/.exec(text.slice(i, i + 34));
    if (m) {
      var v = NAMED.hasOwnProperty(m[1]) ? NAMED[m[1]] : decodeUnknown(m[1]);
      if (v != null) return [v, m[0].length];
    }
    return null; // undecodable entity stays literal, so a match just fails safe
  }
  function buildSourceMap(text) {
    var dec = [], start = [], end = [], lower = text.toLowerCase();
    var i = 0, n = text.length;
    // Offsets are recorded in Unicode code points, not UTF-16 units, so the
    // agent can slice the file text directly (e.g. Python str indexing).
    // cpAt is called with non-decreasing unit offsets and advances a cursor.
    var cp = 0, cpUnit = 0;
    function cpAt(unit) {
      while (cpUnit < unit) {
        var u = text.charCodeAt(cpUnit);
        cpUnit += (u >= 0xd800 && u <= 0xdbff && cpUnit + 1 < n &&
                   (text.charCodeAt(cpUnit + 1) & 0xfc00) === 0xdc00) ? 2 : 1;
        cp++;
      }
      return cp;
    }
    while (i < n) {
      var c = text[i];
      if (c === "<") {
        if (text.startsWith("<!--", i)) {
          var e = text.indexOf("-->", i + 4);
          i = e === -1 ? n : e + 3;
          continue;
        }
        var open = /^<([a-zA-Z][a-zA-Z0-9-]*)/.exec(text.slice(i, i + 40));
        var j = i + 1, q = null; // scan to tag end, honoring quoted attributes
        while (j < n) {
          var ch = text[j];
          if (q) { if (ch === q) q = null; }
          else if (ch === '"' || ch === "'") q = ch;
          else if (ch === ">") break;
          j++;
        }
        i = j >= n ? n : j + 1;
        if (open) { // raw-text elements: skip contents wholesale
          var name = open[1].toLowerCase();
          if (name === "script" || name === "style" || name === "title") {
            var close = lower.indexOf("</" + name, i);
            i = close === -1 ? n : close;
          }
        }
        continue;
      }
      if (c === "&") {
        var d = decodeEntity(text, i);
        if (d) {
          var cs = cpAt(i), ce = cpAt(i + d[1]);
          for (var k = 0; k < d[0].length; k++) {
            dec.push(d[0][k]); start.push(cs); end.push(ce);
          }
          i += d[1];
          continue;
        }
      }
      if (c === "\r") { // the DOM sees parser-normalized newlines
        var re = i + (text[i + 1] === "\n" ? 2 : 1);
        dec.push("\n"); start.push(cpAt(i)); end.push(cpAt(re));
        i = re;
        continue;
      }
      dec.push(c); start.push(cpAt(i)); end.push(cpAt(i + 1));
      i++;
    }
    return { dec: dec.join(""), start: start, end: end };
  }
  function fetchSource() {
    fetch(API + "source?page=" + encodeURIComponent(PAGE), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var m = buildSourceMap(d.text || "");
        src = { mtime: d.mtime || 0, sha: d.sha256 || null,
                dec: m.dec, start: m.start, end: m.end };
        // re-stamp anchors captured or restored before the source arrived,
        // so submitted offsets always describe the current file
        anns.forEach(recapture);
        persist();
        renderList();
      }).catch(function () { src = null; });
  }
  // Occurrence index of the range's quote within the DOM's own text stream.
  // When the DOM and the decoded source agree on the occurrence count, the
  // nth DOM occurrence is the nth source occurrence — exact disambiguation
  // for duplicated quotes.
  // The page's text nodes and their concatenated text — the single stream
  // both occurrence indexing (capture) and re-anchoring (restore) run over,
  // so occurrence counts always compare like with like.
  function bodyTextNodes() {
    var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode: function (n) {
        if (isOurs(n)) return NodeFilter.FILTER_REJECT;
        var p = n.parentElement;
        return p && p.closest("script,style") ? NodeFilter.FILTER_REJECT
                                              : NodeFilter.FILTER_ACCEPT;
      }
    });
    var nodes = [], full = "", n;
    while ((n = walker.nextNode())) {
      nodes.push({ node: n, start: full.length });
      full += n.textContent;
    }
    return { nodes: nodes, full: full };
  }
  function domQuoteIndex(range, quote) {
    if (!quote) return null;
    var bt = bodyTextNodes();
    var pos = -1;
    for (var k = 0; k < bt.nodes.length; k++) {
      if (bt.nodes[k].node === range.startContainer) {
        pos = bt.nodes[k].start + range.startOffset;
        break;
      }
    }
    if (pos < 0 || bt.full.substr(pos, quote.length) !== quote) return null;
    var idx = 0, total = 0, found = false, i = bt.full.indexOf(quote);
    while (i !== -1) {
      if (i === pos) found = true;
      if (i < pos) idx++;
      total++;
      i = bt.full.indexOf(quote, i + 1);
    }
    return found ? { idx: idx, total: total } : null;
  }
  // Exact source span for a DOM quote: unique match, else nth-occurrence
  // alignment, else prefix/suffix filtering, else report the ambiguity.
  function srcStamp(quote, dom, prefix, suffix) {
    if (!src) return null;
    if (!quote) return { mtime: src.mtime, sha: src.sha, matches: 0 };
    var hits = [], i = src.dec.indexOf(quote);
    while (i !== -1) { hits.push(i); i = src.dec.indexOf(quote, i + 1); }
    var out = { mtime: src.mtime, sha: src.sha, matches: hits.length };
    if (!hits.length) return out; // not in static source (runtime-generated)
    var pick = -1;
    if (hits.length === 1) pick = 0;
    else if (dom && dom.total === hits.length) pick = dom.idx;
    else {
      var left = [];
      for (var h = 0; h < hits.length; h++) {
        var a = hits[h];
        if (prefix && src.dec.slice(Math.max(0, a - prefix.length), a) !== prefix) continue;
        if (suffix && src.dec.substr(a + quote.length, suffix.length) !== suffix) continue;
        left.push(h);
      }
      if (left.length === 1) pick = left[0];
    }
    if (pick >= 0 && pick < hits.length) {
      out.start = src.start[hits[pick]];
      out.end = src.end[hits[pick] + quote.length - 1];
    } else {
      out.starts = hits.slice(0, 8).map(function (h) { return src.start[h]; });
    }
    return out;
  }

  function textAnchor(range) {
    // prefix/suffix come from the containers that actually hold the range's
    // endpoints — a selection can start and end in different text nodes. A
    // triple-click yields element containers whose offsets are child indexes,
    // not character positions; no usable context there, so leave it empty.
    var sc = range.startContainer, ec = range.endContainer;
    var startText = sc.nodeType === 3 ? sc.textContent || "" : "";
    var endText = ec.nodeType === 3 ? ec.textContent || "" : "";
    var quote = range.toString();
    var prefix = startText.slice(Math.max(0, range.startOffset - 48), range.startOffset);
    var suffix = endText.slice(range.endOffset, range.endOffset + 48);
    var dom = domQuoteIndex(range, quote);
    return {
      type: "text",
      page: PAGE,
      quote: quote,
      prefix: prefix,
      suffix: suffix,
      // which occurrence of quote (of how many) this was in the DOM text —
      // restores after a reload re-anchor to the same occurrence, not the first
      occ: dom ? dom.idx : null,
      occN: dom ? dom.total : null,
      selector: cssPath(range.commonAncestorContainer),
      src: srcStamp(quote, dom, prefix, suffix)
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

  function firstTextIn(elm) {
    var walker = document.createTreeWalker(elm, NodeFilter.SHOW_TEXT, {
      acceptNode: function (n) {
        if (isOurs(n) || !n.textContent.trim()) return NodeFilter.FILTER_REJECT;
        var p = n.parentElement;
        return p && p.closest("script,style") ? NodeFilter.FILTER_REJECT
                                              : NodeFilter.FILTER_ACCEPT;
      }
    });
    return walker.nextNode();
  }

  function elementAnchor(elm) {
    var out = elm.outerHTML || "";
    var a = {
      type: "element",
      page: PAGE,
      tag: elm.tagName.toLowerCase(),
      selector: cssPath(elm),
      heading: precedingHeading(elm),
      snippet: out.length > 320 ? out.slice(0, 320) + "…" : out
    };
    // Exact source pin: the element's first text run. The offsets point
    // *inside* the element — the agent reads outward for the tag boundaries,
    // since outerHTML is a re-serialization that can't be matched verbatim.
    var pinNode = firstTextIn(elm);
    if (pinNode) {
      var r = document.createRange();
      r.setStart(pinNode, 0);
      r.setEnd(pinNode, Math.min(pinNode.textContent.length, 120));
      var pin = r.toString();
      var s = srcStamp(pin, domQuoteIndex(r, pin), "", "");
      if (s) { s.pin = true; a.src = s; }
    }
    return a;
  }

  // ---------- modal note entry ----------
  var modalSeq = 0;
  function ask(title, sub, placeholder, initial) {
    return new Promise(function (resolve) {
      var uid = "hr-m" + (++modalSeq);
      var wrap = el("div", { id: "hr-modal" });
      wrap.appendChild(el("div", { class: "hr-modal-card", role: "dialog",
                                   "aria-modal": "true",
                                   "aria-labelledby": uid + "-t",
                                   "aria-describedby": uid + "-s" },
        '<div class="hr-modal-t" id="' + uid + '-t"></div>' +
        '<div class="hr-modal-sub" id="' + uid + '-s"></div>' +
        '<label class="hr-sr" for="' + uid + '-ta"></label>' +
        '<textarea class="hr-modal-ta" id="' + uid + '-ta" rows="4"></textarea>' +
        '<div class="hr-modal-b"><span class="hr-modal-hint"></span>' +
        '<button type="button" class="hr-cancel">Cancel</button>' +
        '<button type="button" class="hr-ok">Save</button></div>'));
      wrap.querySelector(".hr-modal-t").textContent = title;
      wrap.querySelector(".hr-modal-sub").textContent = sub || "";
      wrap.querySelector(".hr-sr").textContent = title;
      wrap.querySelector(".hr-modal-hint").textContent =
        (navigator.platform.indexOf("Mac") > -1 ? "⌘" : "ctrl") + "↵ save · esc cancel";
      var ta = wrap.querySelector(".hr-modal-ta");
      ta.placeholder = placeholder || "";
      ta.value = initial || "";
      // Focus goes back where it came from on close, so a keyboard user is
      // not dumped at the top of the document after every note.
      var prev = document.activeElement;
      document.body.appendChild(wrap);
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
      function done(v) {
        wrap.remove();
        try { if (prev && prev.isConnected) prev.focus(); } catch (e) {}
        resolve(v);
      }
      wrap.querySelector(".hr-ok").onclick = function () { done(ta.value.trim()); };
      wrap.querySelector(".hr-cancel").onclick = function () { done(null); };
      wrap.addEventListener("mousedown", function (e) { if (e.target === wrap) done(null); });
      // Tab must not escape into the page behind the dialog.
      wrap.addEventListener("keydown", function (e) {
        if (e.key === "Escape") { e.stopPropagation(); done(null); return; }
        if (e.key !== "Tab") return;
        var f = wrap.querySelectorAll("textarea, button");
        var first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault(); last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault(); first.focus();
        }
      });
      ta.addEventListener("keydown", function (e) {
        if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) done(ta.value.trim());
      });
    });
  }

  // ---------- annotation lifecycle ----------
  // Pending annotations survive the live reload (sessionStorage is per-tab, so
  // they never leak into another review). After a reload the _t element is
  // re-resolved from the anchor's selector.
  var ANN_KEY = "hrAnns";
  var INFLIGHT_KEY = "hrInflight";
  function pageOf(anchor) { return (anchor && anchor.page) || TARGET; }
  function isForeign(a) { return pageOf(a.anchor) !== PAGE; }
  function isLost(a) {
    if (isForeign(a)) return false;
    // text anchors live or die by their quote: a dead quote with a live
    // container selector must not masquerade as found — after structural
    // edits the selector can resolve to a different element entirely
    if (a.anchor && a.anchor.type === "text") return !a._r;
    return !a._t || !a._t.isConnected;
  }
  function resolveEl(anchor) {
    try { return anchor && anchor.selector ? document.querySelector(anchor.selector) : null; }
    catch (e) { return null; }
  }
  // Rebuild a live Range for a text anchor so its marker hugs the selected
  // text rather than the whole container. Used after reloads, where the
  // original selection Range is gone; returns null when the quote can't be
  // found or can't be disambiguated (the annotation then reads as lost).
  // Deliberately searches the whole body, not the anchor's selector: after a
  // structural edit the selector can resolve to a different element whose
  // lone quote occurrence would masquerade as an unambiguous match — and the
  // stored occurrence index is body-wide, so the search must be too.
  function findTextRange(anchor) {
    if (!anchor || anchor.type !== "text" || !anchor.quote) return null;
    var bt = bodyTextNodes(), nodes = bt.nodes, full = bt.full;
    var hits = [], i = full.indexOf(anchor.quote);
    while (i !== -1) { hits.push(i); i = full.indexOf(anchor.quote, i + 1); }
    if (!hits.length) return null;
    // Duplicates must resolve to the occurrence the user actually marked:
    // same-count alignment via the stored occurrence index, else a
    // prefix+suffix filter that must be unique. Ambiguity means lost (the
    // panel warns) — never a silent first-occurrence guess.
    var at = -1;
    if (hits.length === 1) {
      at = hits[0];
    } else if (anchor.occ != null && anchor.occN === hits.length &&
               anchor.occ < hits.length) {
      at = hits[anchor.occ];
    } else {
      var left = hits.filter(function (h) {
        if (anchor.prefix &&
            full.slice(Math.max(0, h - anchor.prefix.length), h) !== anchor.prefix) return false;
        if (anchor.suffix &&
            full.substr(h + anchor.quote.length, anchor.suffix.length) !== anchor.suffix) return false;
        return true;
      });
      if (left.length === 1) at = left[0];
    }
    if (at < 0) return null;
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
  // An element selector can silently re-resolve to a *different* element after
  // a structural edit (:nth-of-type shifts). Require the stored snippet's text
  // to still appear in the candidate before trusting it.
  function validSnippet(elm, anchor) {
    if (!elm || elm.tagName.toLowerCase() !== anchor.tag) return false;
    var s = anchor.snippet || "";
    var lt = s.lastIndexOf("<"), gt = s.lastIndexOf(">");
    if (lt > gt) s = s.slice(0, lt); // drop a truncated trailing tag
    var want = s.replace(/<[^>]*>/g, " ").replace(/…/g, " ")
                .replace(/\s+/g, " ").trim().slice(0, 40);
    if (!want) return true; // nothing textual to compare (e.g. <img>)
    var have = (elm.textContent || "").replace(/\s+/g, " ").trim();
    return have.indexOf(want) !== -1;
  }
  // Refresh a re-anchored annotation so its anchor (selector, context, source
  // offsets) describes the file as it exists now — not the pre-round version
  // it was originally marked against.
  function recapture(a) {
    if (isForeign(a)) return;
    if (a.anchor.type === "text") {
      if (!a._r) return; // lost: keep the stale anchor so the panel warns
      var na = textAnchor(a._r);
      if (na.quote !== a.anchor.quote) return;
      a.anchor = na;
      var sc = a._r.startContainer;
      a._t = sc.nodeType === 1 ? sc : sc.parentElement;
    } else if (a._t && a._t.isConnected) {
      a.anchor = elementAnchor(a._t);
    }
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
      if (isForeign(a)) {
        a._t = null; a._r = null; // lives on another page; no marker here
      } else {
        a._t = resolveEl(a.anchor);
        a._r = findTextRange(a.anchor);
        if (a.anchor.type === "element" && a._t && !validSnippet(a._t, a.anchor)) {
          a._t = null; // selector re-resolved to some other element
        }
      }
      anns.push(a);
      if (a.n > counter) counter = a.n;
    });
  }
  function persistInflight() {
    try { sessionStorage.setItem(INFLIGHT_KEY, JSON.stringify(inflight)); } catch (e) {}
  }
  function restoreInflight() {
    try { inflight = JSON.parse(sessionStorage.getItem(INFLIGHT_KEY) || "[]"); } catch (e) {}
  }

  // ---------- comment threads (server-side state, never part of the file) ----------
  function fetchThreads() {
    fetch(API + "threads", { cache: "no-store" }).then(function (r) { return r.json(); })
      .then(function (d) {
        lastRev = d.rev || 0;
        threads = (d.threads || []).map(function (t) {
          if (pageOf(t.anchor) === PAGE) {
            t._t = resolveEl(t.anchor);
            t._r = findTextRange(t.anchor);
            // Same trap the pending annotations guard against: after a
            // structural edit, :nth-of-type can resolve to a different element
            // of the same tag. A card silently parked beside the wrong content
            // is worse than one with no leader line, because the discussion in
            // it then reads as being about that content.
            if (t.anchor && t.anchor.type === "element" && t._t &&
                !validSnippet(t._t, t.anchor)) {
              t._t = null;
            }
          }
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

  // Delete throws the transcript away, so it stays behind a second click.
  // Resolve is the everyday close: the discussion is kept, stops awaiting a
  // reply, and can be reopened.
  var dismissArmed = {};
  function dismissThread(id) {
    if (!dismissArmed[id]) {
      dismissArmed[id] = setTimeout(function () { delete dismissArmed[id]; }, 3500);
      toast("Click ✕ again to delete this thread and its replies.");
      return;
    }
    clearTimeout(dismissArmed[id]);
    delete dismissArmed[id];
    post("thread/dismiss", { id: id })
      .then(function () { toast("Thread deleted."); fetchThreads(); })
      .catch(function () {});
  }
  function resolveThread(id, reopen) {
    post("thread/resolve", { id: id, reopen: !!reopen })
      .then(function () {
        toast(reopen ? "Thread reopened." : "Thread resolved — kept in history.");
        fetchThreads();
      })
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
    var card = el("div", { class: "hr-th", role: "group",
                           "aria-label": "Comment C" + t.n });
    var head = el("div", { class: "hr-th-h" });
    head.appendChild(el("span", { class: "hr-th-n" }, "C" + t.n));
    var q = el("span", { class: "hr-th-q" });
    q.textContent = threadQuote(t);
    head.appendChild(q);
    var rm = el("button", { type: "button", class: "hr-rm",
                            "aria-label": "Delete comment C" + t.n,
                            title: "delete thread" }, "×");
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
    // A card with nothing to point at floats in the margin with no leader
    // line; say so, or it reads as pointing at whatever it happens to sit
    // beside.
    if (!t._t && !t._r) {
      body.appendChild(el("div", { class: "hr-th-lost" },
        "anchor lost — the marked content changed"));
    }
    card.appendChild(body);
    var act = el("div", { class: "hr-th-a" });
    if (t._t || t._r) {
      // The whole card is click-to-scroll for the mouse, but that is not
      // reachable from the keyboard and a card is not a button (it contains
      // buttons), so the action gets its own control.
      var go = el("button", { type: "button", class: "hr-th-go",
                              "aria-label": "Scroll to the content C" + t.n +
                                            " is about" }, "Go to");
      go.onclick = function (e) { e.stopPropagation(); scrollToThread(t); };
      act.appendChild(go);
    }
    var res = el("button", { type: "button", class: "hr-th-resolve",
                             "aria-label": "Resolve comment C" + t.n },
                 "Resolve");
    res.onclick = function (e) { e.stopPropagation(); resolveThread(t.id); };
    act.appendChild(res);
    var rep = el("button", { type: "button", class: "hr-th-reply" }, "Reply");
    rep.setAttribute("aria-label", "Reply to comment C" + t.n);
    rep.onclick = function (e) { e.stopPropagation(); replyThread(t); };
    act.appendChild(rep);
    card.appendChild(act);
    card.onclick = function () { scrollToThread(t); };
    return card;
  }

  function scrollToThread(t) {
    var n = t._t || (t._r && t._r.startContainer &&
      (t._r.startContainer.nodeType === 1 ? t._r.startContainer
                                          : t._r.startContainer.parentElement));
    if (n && n.scrollIntoView) n.scrollIntoView({ block: "center", behavior: "smooth" });
  }

  function renderThreads() {
    if (!commentsLayer) return;
    commentsLayer.innerHTML = "";
    threads.forEach(function (t) {
      // cards only for this page's live threads; other pages render their
      // own, and resolved ones move to the panel's history section
      if (pageOf(t.anchor) !== PAGE || t.resolved) { t._card = null; return; }
      t._card = buildCard(t);
      commentsLayer.appendChild(t._card);
    });
    positionThreads();
    renderResolved();
  }

  // Resolved threads keep their transcript but leave the margin: they are
  // listed, collapsed, in the panel, and can be reopened from there.
  var RES_OPEN_KEY = "hrResOpen";
  function renderResolved() {
    if (!resolvedEl || uiTorn) return;
    var done = threads.filter(function (t) { return t.resolved; });
    resolvedEl.style.display = done.length ? "" : "none";
    if (!done.length) return;
    var open = false;
    try { open = sessionStorage.getItem(RES_OPEN_KEY) === "1"; } catch (e) {}
    resolvedHead.textContent = (open ? "▾" : "▸") + " Resolved (" + done.length + ")";
    resolvedHead.setAttribute("aria-expanded", open ? "true" : "false");
    resolvedList.style.display = open ? "" : "none";
    if (!open) return;
    resolvedList.innerHTML = "";
    done.forEach(function (t) {
      var row = el("div", { class: "hr-item hr-res-item" });
      row.appendChild(el("span", { class: "hr-num" }, "C" + t.n));
      var meta = el("div", { class: "hr-meta" });
      meta.appendChild(el("div", { class: "hr-q" },
        escapeHtml(threadQuote(t))));
      var msgs = t.messages || [];
      if (msgs.length) {
        meta.appendChild(el("div", { class: "hr-note" },
          escapeHtml(msgs[msgs.length - 1].text.slice(0, 80))));
      }
      if (pageOf(t.anchor) !== PAGE) {
        meta.appendChild(el("div", { class: "hr-page-tag" },
          escapeHtml(pageOf(t.anchor))));
      }
      row.appendChild(meta);
      var re = el("button", { type: "button", class: "hr-reopen",
                              "aria-label": "Reopen comment C" + t.n }, "Reopen");
      re.onclick = function (e) { e.stopPropagation(); resolveThread(t.id, true); };
      row.appendChild(re);
      resolvedList.appendChild(row);
    });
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
      kind === "insert" ? "Insert after selection" :
      kind === "replace" ? "Replace selected text" : "Custom edit on selection",
      "“" + snippet + "”",
      kind === "comment" ? "Start a comment thread…" :
      kind === "insert" ? "Content to add right after the selected text…" :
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
    if (hasText) {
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
      if (isLost(a)) return; // no confident marker for a lost anchor
      var r = targetRect(a);
      if (r) mark(a.kind, String(a.n), r);
    });
    // threads get an anchor box only — the margin card carries the label
    threads.forEach(function (t) {
      if (t.resolved) return;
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
  var listEl, modeEl, bar, submitBtn, statusEl, finishBtn;
  var inflightEl, inflightHead, inflightList;
  var resolvedEl, resolvedHead, resolvedList;
  var finishingEl, finishingMsg;
  var uiTorn = false;
  var IF_OPEN_KEY = "hrIfOpen";
  function updateSubmit() {
    if (!submitBtn || uiTorn) return;
    var closed = reviewStatus !== "active";
    submitBtn.disabled = !anns.length || closed;
    submitBtn.textContent = closed ? "Closed"
      : anns.length ? "Submit " + anns.length : "Submit";
  }
  // Status line for rapid sessions where the user batches ahead of the agent:
  // submitted-but-not-yet-acked items are "in progress", pending panel items
  // are "not submitted", acked rounds are "completed".
  function renderStatus() {
    if (!statusEl || uiTorn) return;
    var total = progress.in_progress + progress.completed + anns.length +
      deferred.length;
    var bad = 0;
    for (var k in results) {
      if (results.hasOwnProperty(k) && results[k].status !== "applied" &&
          results[k].status !== "deferred") bad++;
    }
    statusEl.style.display = total ? "" : "none";
    statusEl.textContent = progress.in_progress + " in progress · " +
      anns.length + " not submitted · " + progress.completed + " completed" +
      (deferred.length ? " · " + deferred.length + " awaiting you" : "") +
      (bad ? " · " + bad + " not applied" : "");
  }
  function renderList() {
    if (uiTorn) return;
    updateSubmit();
    renderStatus();
    listEl.innerHTML = "";
    if (!anns.length) {
      listEl.appendChild(el("div", { id: "hr-empty" },
        "No annotations yet. Pick a tool, then click an element or select text."));
      return;
    }
    anns.forEach(function (a) {
      var item = el("div", { class: "hr-item k-" + a.kind });
      var q = a.anchor.quote || a.anchor.snippet || a.anchor.selector || "";
      // The row's own action is a button rather than a click handler on the
      // div: it is the only way to reach it from the keyboard, and buttons
      // cannot be nested, so edit/remove sit outside it as siblings.
      var open = el("button", { type: "button", class: "hr-open",
                                title: isForeign(a) ? "Open " + pageOf(a.anchor)
                                                    : "Scroll to target" });
      open.appendChild(el("span", { class: "hr-num" }, String(a.n)));
      var meta = el("div", { class: "hr-meta" });
      meta.appendChild(el("div", { class: "hr-kind" }, a.kind));
      meta.appendChild(el("div", { class: "hr-q" }, escapeHtml(q.replace(/\s+/g, " ").slice(0, 80))));
      if (a.note) meta.appendChild(el("div", { class: "hr-note" }, escapeHtml(a.note)));
      if (isForeign(a)) {
        // anchored to another page of the review — click opens that page
        meta.appendChild(el("div", { class: "hr-page-tag" },
          escapeHtml(pageOf(a.anchor))));
      } else if (isLost(a)) {
        // anchor lost (e.g. that region changed in the last round): no marker
        // is drawn, so tell the user rather than let them submit a stale anchor
        meta.appendChild(el("div", { class: "hr-lost" },
          "anchor not found on the current page — remove (×) and re-add"));
      }
      open.appendChild(meta);
      open.onclick = function () {
        if (isForeign(a)) { location.href = "/" + encodeURI(pageOf(a.anchor)); return; }
        if (a._t && a._t.scrollIntoView) a._t.scrollIntoView({ block: "center", behavior: "smooth" });
      };
      item.appendChild(open);
      if (a.note != null) {
        var ed = el("button", { type: "button", class: "hr-ed",
                                "aria-label": "Edit the note on #" + a.n,
                                title: "edit note" }, "✎");
        ed.onclick = function (e) { e.stopPropagation(); editAnn(a); };
        item.appendChild(ed);
      }
      var rm = el("button", { type: "button", class: "hr-rm",
                              "aria-label": "Remove annotation #" + a.n,
                              title: "remove" }, "×");
      rm.onclick = function (e) { e.stopPropagation(); remove(a.id); };
      item.appendChild(rm);
      listEl.appendChild(item);
    });
  }
  // Submitted-but-not-yet-applied items, visible (collapsed by default) until
  // the agent's ack marks their round applied — so the user can re-read what's
  // in flight and catch a mis-marked edit early.
  function renderInflight() {
    if (!inflightEl || uiTorn) return;
    var total = 0;
    inflight.forEach(function (g) { total += g.items.length; });
    inflightEl.style.display = total ? "" : "none";
    if (!total) return;
    var open = false;
    try { open = sessionStorage.getItem(IF_OPEN_KEY) === "1"; } catch (e) {}
    var waiting = 0, reported = 0;
    inflight.forEach(function (g) {
      g.items.forEach(function (it) {
        if (isDeferred(g.round, it)) waiting++;
        else if (resultOf(g.round, it)) reported++;
      });
    });
    inflightHead.textContent = (open ? "▾" : "▸") + " In progress (" + total + ") — " +
      (waiting === total ? "waiting on your reply" :
       reported === total ? "see results" : "applying…");
    inflightHead.setAttribute("aria-expanded", open ? "true" : "false");
    inflightList.style.display = open ? "" : "none";
    if (!open) return;
    inflightList.innerHTML = "";
    inflight.forEach(function (g) {
      g.items.forEach(function (it) {
        var item = el("div", { class: "hr-item hr-if-item k-" + it.kind });
        var a = it.anchor || {};
        var q = a.quote || a.snippet || a.selector || "";
        item.appendChild(el("span", { class: "hr-num" }, String(it.n)));
        var meta = el("div", { class: "hr-meta" });
        meta.appendChild(el("div", { class: "hr-kind" },
          it.kind + (isDeferred(g.round, it) ? " · awaiting your reply" : "")));
        meta.appendChild(el("div", { class: "hr-q" },
          escapeHtml(q.replace(/\s+/g, " ").slice(0, 80))));
        if (it.note) meta.appendChild(el("div", { class: "hr-note" }, escapeHtml(it.note)));
        // What actually happened to this item, once the agent has said. An
        // edit that failed or was skipped otherwise reads as applied.
        var res = results[g.round + ":" + it.id];
        if (res && res.status !== "applied") {
          var line = el("div", { class: "hr-result r-" + res.status });
          line.textContent = res.status + (res.message ? " — " + res.message : "");
          meta.appendChild(line);
        }
        if (pageOf(a) !== PAGE) {
          meta.appendChild(el("div", { class: "hr-page-tag" }, escapeHtml(pageOf(a))));
        }
        item.appendChild(meta);
        inflightList.appendChild(item);
      });
    });
  }
  function escapeHtml(s) {
    return s.replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function setTool(t) {
    if (reviewStatus !== "active") {
      toast("The review is finishing — no new edits or comments. You can " +
        "still reply to open comments.", 4000);
      return;
    }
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
    if (uiTorn || !bar || !bar.querySelector("#hr-browse")) return;
    var closed = reviewStatus !== "active";
    TOOLS.forEach(function (t) {
      var b = bar.querySelector(".hr-" + t);
      var on = mode === "annotate" && tool === t;
      b.classList.toggle("hr-active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.disabled = closed;
    });
    var br = bar.querySelector("#hr-browse");
    br.classList.toggle("hr-active", mode === "browse");
    br.setAttribute("aria-pressed", mode === "browse" ? "true" : "false");
    if (finishBtn) finishBtn.disabled = closed;
    modeEl.textContent = closed ? "finishing"
      : mode === "annotate" ? tool + " mode" : "browsing";
    modeEl.className = !closed && mode === "annotate" && tool ? "k-" + tool : "";
  }

  var submitArmed = null;
  async function submit() {
    if (!anns.length) { toast("Nothing to submit"); return; }
    // lost anchors describe content that no longer exists on this page —
    // hold them back (arm-to-confirm) instead of submitting stale targets
    var lost = anns.filter(isLost);
    var good = anns.filter(function (a) { return !isLost(a); });
    if (lost.length && !good.length) {
      toast("All pending annotations lost their anchors — remove (×) and re-add.");
      return;
    }
    if (lost.length && !submitArmed) {
      submitArmed = setTimeout(function () { submitArmed = null; }, 3500);
      toast(lost.length + " lost-anchor annotation" + (lost.length > 1 ? "s" : "") +
        " will be held back — click Submit again to send the other " + good.length + ".", 3500);
      return;
    }
    clearTimeout(submitArmed);
    submitArmed = null;
    var payload = {
      annotations: good.map(function (a) {
        return { id: a.id, kind: a.kind, anchor: a.anchor, note: a.note };
      })
    };
    submitBtn.disabled = true; // no double-submit while the POST is in flight
    submitBtn.textContent = "Submitting…";
    var round = 0;
    try {
      var r = await post("submit", payload);
      if (!r.ok) throw new Error("HTTP " + r.status);
      round = ((await r.json()) || {}).round || 0;
    } catch (err) { toast("Submit failed: " + err); updateSubmit(); return; }
    // optimistic: the poll confirms within a second
    progress.in_progress += payload.annotations.length;
    // `id` has to travel with the item: the server keys deferrals and results
    // "<round>:<id>", so an item without one can never be matched to either.
    inflight.push({ round: round, items: good.map(function (a) {
      return { id: a.id, n: a.n, kind: a.kind, anchor: a.anchor, note: a.note };
    }) });
    persistInflight();
    anns = lost; // held-back items stay in the panel for re-adding
    persist();
    renderList();
    renderInflight();
    layout();
    setBrowse();
    toast("Submitted — the agent is applying edits; the page refreshes when the round is done.", 9000);
  }

  // Finish opens the finishing phase rather than ending the review outright:
  // no new edits or comments, but whatever is already submitted still gets
  // applied and open threads can still be answered. The review ends when the
  // agent has nothing left (it calls finalize) or when the user says End now.
  var finishArmed = null;
  async function finish() {
    if (anns.length && !finishArmed) {
      finishArmed = setTimeout(function () { finishArmed = null; }, 3500);
      toast(anns.length + " annotation" + (anns.length > 1 ? "s" : "") +
        " not submitted — click Finish again to discard and end the review.", 3500);
      return;
    }
    clearTimeout(finishArmed);
    var resp = null;
    try { resp = await post("finish", {}); } catch (e) {}
    if (!resp || !resp.ok) {
      // don't claim completion the agent never heard about
      toast("Finish failed — the review server is unreachable. Try again, or just close the tab.", 5000);
      return;
    }
    anns = [];
    persist();
    renderList();
    layout();
    setStatus("finishing", null);
  }

  var endArmed = null;
  async function endNow() {
    var n = outstandingNow ? outstandingNow.total : 0;
    if (n && !endArmed) {
      endArmed = setTimeout(function () { endArmed = null; }, 4000);
      toast("Ending now abandons " + n + " outstanding item" +
        (n > 1 ? "s" : "") + " — click End now again to confirm.", 4000);
      return;
    }
    clearTimeout(endArmed);
    endArmed = null;
    var resp = null, body = null;
    try {
      resp = await post("end", {});
      body = await resp.json();
    } catch (e) {}
    if (!resp || !resp.ok) {
      toast("End failed — the review server is unreachable. You can close the tab.", 5000);
      return;
    }
    // The response carries what was outstanding at the moment it ended, which
    // is what the agent is about to be told; name it here too rather than
    // closing with a bare "complete" over work the user just dropped.
    setStatus("finished", (body && body.outstanding) || null);
  }

  function setStatus(s, abandoned) {
    if (s === reviewStatus) {
      if (s === "finishing") renderFinishing();
      return;
    }
    reviewStatus = s;
    if (s === "finishing") {
      setBrowse();
      renderFinishing();
    } else if (s === "finished") {
      showFinished(abandoned);
    }
    refreshButtons();
    updateSubmit();
  }

  function renderFinishing() {
    if (!finishingEl || uiTorn) return;
    finishingEl.style.display = reviewStatus === "finishing" ? "" : "none";
    if (reviewStatus !== "finishing") return;
    var o = outstandingNow || { unapplied: [], deferred: [], threads: [], total: 0 };
    var parts = [];
    if (o.unapplied.length) parts.push(o.unapplied.length + " edit(s) still being applied");
    if (o.deferred.length) parts.push(o.deferred.length + " awaiting your reply");
    if (o.threads.length) parts.push(o.threads.length + " comment(s) awaiting a reply");
    finishingMsg.textContent = parts.length
      ? "Finishing — " + parts.join(", ") + ". You can still reply to comments."
      : "Finishing — all work is done. The review closes in a moment.";
  }

  function showFinished(abandoned) {
    var n = abandoned ? abandoned.total : 0;
    // The panel is replaced wholesale, so every renderer has to stop: the
    // 1s poll keeps running and would otherwise be writing into detached
    // nodes for as long as the tab stays open.
    uiTorn = true;
    bar.innerHTML = "";
    var done = el("div", { id: "hr-empty", role: "status" });
    done.textContent = n
      ? "Review ended with " + n + " item(s) left unfinished — the agent has " +
        "been told which. You can close this tab."
      : "Review complete. You can close this tab.";
    bar.appendChild(done);
    inflight = [];
    persistInflight();
  }

  // ---------- toast ----------
  var toastTimer;
  function toast(msg, ms) {
    var t = document.getElementById("hr-toast");
    if (!t) {
      t = el("div", { id: "hr-toast", role: "status", "aria-live": "polite" });
      document.body.appendChild(t);
    }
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
  // One reload per round: while a round is in flight (submitted, not yet
  // acked) file changes are held, and the agent's ack releases a single
  // reload — the user never sees a half-applied round. A 30s-stable mtime
  // forces the reload anyway in case the agent died after saving; edits made
  // outside any round (e.g. from a thread request) reload immediately.
  var baseMtime = null, lastMtime = null, lastChangeAt = 0, appliedBase = null;
  setInterval(function () {
    fetch(API + "mtime?page=" + encodeURIComponent(PAGE), { cache: "no-store" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (d) {
        netOk();
        var now = Date.now();
        var applied = d.applied || 0;
        if (baseMtime === null) {
          baseMtime = d.mtime; lastMtime = d.mtime;
          lastChangeAt = now; appliedBase = applied;
        }
        if (d.mtime !== lastMtime) { lastMtime = d.mtime; lastChangeAt = now; }
        var inFlight = (d.in_progress || 0) > 0;
        if (d.mtime > baseMtime &&
            (!inFlight || applied > appliedBase || now - lastChangeAt > 30000)) {
          location.reload();
          return;
        }
        if (d.rev !== undefined && d.rev !== lastRev) fetchThreads();
        progress.in_progress = d.in_progress || 0;
        progress.completed = d.completed || 0;
        deferred = d.deferred || [];
        results = d.results || {};
        outstandingNow = d.outstanding || null;
        setStatus(d.status || "active", d.abandoned || null);
        // An acked round drops out of the panel, except for items the agent
        // deferred or reported as anything other than applied: those are
        // waiting on the user or need reading, so their cards stay.
        var before = 0, after = 0;
        inflight.forEach(function (g) { before += g.items.length; });
        var kept = [];
        inflight.forEach(function (g) {
          if (g.round > applied) { kept.push(g); after += g.items.length; return; }
          var items = g.items.filter(function (it) {
            return heldBack(g.round, it);
          });
          if (items.length) { kept.push({ round: g.round, items: items }); after += items.length; }
        });
        if (kept.length !== inflight.length || before !== after) {
          inflight = kept;
          persistInflight();
        }
        renderInflight();
        renderStatus();
      }).catch(netFail);
  }, 1000);

  // ---------- connection health ----------
  // The poll is the overlay's heartbeat. Swallowing its failures left a page
  // that looked fine but was delivering nothing — the server could have died
  // ten minutes ago. Three consecutive failures is past a stray blip.
  var netFails = 0, offlineEl = null;
  function netFail() {
    if (++netFails < 3 || offlineEl) return;
    offlineEl = el("div", { id: "hr-offline", role: "status" });
    offlineEl.textContent =
      "Review server unreachable — annotations you have already made are " +
      "kept in this tab, but nothing is reaching the agent.";
    document.body.appendChild(offlineEl);
  }
  function netOk() {
    netFails = 0;
    if (offlineEl) { offlineEl.remove(); offlineEl = null; }
  }

  // ---------- build UI ----------
  function build() {
    bar = el("div", { id: "hr-toolbar", role: "region",
                      "aria-label": "HTML Review annotation panel" });
    bar.appendChild(el("div", { id: "hr-title" },
      "<span class=\"hr-tt\">HTML Review</span>" +
      "<span class=\"hr-title-r\"><span id=\"hr-mode\">browsing</span>" +
      "<button id=\"hr-theme\" type=\"button\">☾</button></span>"));
    var pageLine = el("div", { id: "hr-page", title: PAGE });
    pageLine.textContent = PAGE + (PAGE === TARGET ? "" : "  (linked page)");
    bar.appendChild(pageLine);
    var labels = { comment: "Comment", custom: "Custom", replace: "Replace",
                   "delete": "Delete", insert: "Insert" };
    function toolButton(t) {
      var b = el("button", { type: "button", class: "hr-tool hr-" + t,
                             "aria-pressed": "false" },
                 '<i class="hr-chip" aria-hidden="true"></i>' + labels[t]);
      b.onclick = function () { setTool(t); };
      return b;
    }
    var row1 = el("div", { class: "hr-row" });
    ["insert", "delete", "replace"].forEach(function (t) { row1.appendChild(toolButton(t)); });
    bar.appendChild(row1);
    var row2 = el("div", { class: "hr-row" });
    ["comment", "custom"].forEach(function (t) { row2.appendChild(toolButton(t)); });
    var browseBtn = el("button", { type: "button", id: "hr-browse",
                                   "aria-pressed": "true",
                                   title: "Interact with the page normally" },
                       "Browse");
    browseBtn.onclick = setBrowse;
    row2.appendChild(browseBtn);
    bar.appendChild(row2);
    listEl = el("div", { id: "hr-list" });
    bar.appendChild(listEl);
    inflightEl = el("div", { id: "hr-inflight" });
    inflightHead = el("button", { type: "button", id: "hr-if-head",
                                  "aria-expanded": "false",
                                  "aria-controls": "hr-if-list",
                                  title: "Submitted, awaiting the agent" });
    inflightHead.onclick = function () {
      try {
        sessionStorage.setItem(IF_OPEN_KEY,
          sessionStorage.getItem(IF_OPEN_KEY) === "1" ? "0" : "1");
      } catch (e) {}
      renderInflight();
    };
    inflightList = el("div", { id: "hr-if-list" });
    inflightEl.appendChild(inflightHead);
    inflightEl.appendChild(inflightList);
    bar.appendChild(inflightEl);
    resolvedEl = el("div", { id: "hr-resolved" });
    resolvedHead = el("button", { type: "button", id: "hr-res-head",
                                  "aria-expanded": "false",
                                  "aria-controls": "hr-res-list",
                                  title: "Resolved comment threads" });
    resolvedHead.onclick = function () {
      try {
        sessionStorage.setItem(RES_OPEN_KEY,
          sessionStorage.getItem(RES_OPEN_KEY) === "1" ? "0" : "1");
      } catch (e) {}
      renderResolved();
    };
    resolvedList = el("div", { id: "hr-res-list" });
    resolvedEl.appendChild(resolvedHead);
    resolvedEl.appendChild(resolvedList);
    bar.appendChild(resolvedEl);
    finishingEl = el("div", { id: "hr-finishing" });
    finishingMsg = el("div", { id: "hr-fin-msg", role: "status" });
    finishingEl.appendChild(finishingMsg);
    var endBtn = el("button", { type: "button", id: "hr-end" }, "End now");
    endBtn.title = "End the review immediately, abandoning anything still outstanding";
    endBtn.onclick = endNow;
    finishingEl.appendChild(endBtn);
    finishingEl.style.display = "none";
    bar.appendChild(finishingEl);
    var actions = el("div", { id: "hr-actions" });
    submitBtn = el("button", { type: "button", id: "hr-submit" }, "Submit");
    submitBtn.onclick = submit;
    finishBtn = el("button", { type: "button", id: "hr-finish" }, "Finish");
    finishBtn.onclick = finish;
    actions.appendChild(submitBtn);
    actions.appendChild(finishBtn);
    bar.appendChild(actions);
    statusEl = el("div", { id: "hr-status", role: "status" });
    bar.appendChild(statusEl);

    markers.setAttribute("aria-hidden", "true");
    document.body.appendChild(markers);
    linksSvg = document.createElementNS(SVG_NS, "svg");
    linksSvg.setAttribute("id", "hr-links");
    linksSvg.setAttribute("aria-hidden", "true");
    document.body.appendChild(linksSvg);
    commentsLayer = el("div", { id: "hr-comments", role: "region",
                                "aria-label": "Comment threads" });
    document.body.appendChild(commentsLayer);
    document.body.appendChild(bar);
    modeEl = bar.querySelector("#hr-mode");
    restoreAnns();
    restoreInflight();
    renderList();
    renderInflight();
    fetchThreads();
    fetchSource();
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

    // Beacon: the overlay parsed and ran. Without it a page whose CSP blocked
    // the script looks, from the agent's side, exactly like a review the user
    // simply hasn't started yet.
    post("ready", { page: PAGE }).catch(function () {});
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", build);
  } else {
    build();
  }
})();
