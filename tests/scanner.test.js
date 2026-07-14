/* Scanner tests for the html-review overlay.
   Extracts the source-mapping section from overlay.js (pure string code, no
   DOM) and exercises it in Node:  node tests/scanner.test.js
   In Node, DOMParser is absent, so tier-3 entity decoding must fail safe.
   (Deliberately not strict mode: the eval'd section must share this scope.) */
const fs = require("fs");
const path = require("path");

const overlay = fs.readFileSync(path.join(__dirname, "..", "overlay.js"), "utf8");
const a = overlay.indexOf("  var src = null");
const b = overlay.indexOf("  function textAnchor");
if (a < 0 || b < 0 || b <= a) {
  console.error("FAIL  could not locate the source-mapping section in overlay.js");
  process.exit(1);
}
eval(overlay.slice(a, b)); // defines src, NAMED, decodeEntity, buildSourceMap, srcStamp, …

let failed = 0;
function check(name, cond, extra) {
  console.log((cond ? "PASS" : "FAIL") + "  " + name + (extra ? " :: " + extra : ""));
  if (!cond) failed = 1;
}
function load(html) {
  const m = buildSourceMap(html);
  src = { mtime: 1, sha: "testsha", dec: m.dec, start: m.start, end: m.end };
}
// offsets are Unicode code points — slice the way Python would
function cpSlice(html, s, e) {
  return Array.from(html).slice(s, e).join("");
}

// ---------- entities ----------
let html = "<p>4&nbsp;% &mdash; AT&amp;T caf&#233; &#x2014; ok</p>";
load(html);
let s = srcStamp("4 % — AT&T café — ok", null, "", "");
check("table + numeric entities, exact raw span",
  s.matches === 1 &&
  cpSlice(html, s.start, s.end) === "4&nbsp;% &mdash; AT&amp;T caf&#233; &#x2014; ok",
  JSON.stringify(s));
check("sha stamped on anchors", s.sha === "testsha");

// unknown named entity: no DOMParser in Node -> stays literal, fails safe
html = "<p>caf&eacute; x</p>";
load(html);
check("tier-3 fail-safe: unknown entity not decoded",
  srcStamp("café x", null, "", "").matches === 0);
check("tier-3 fail-safe: literal form still findable",
  srcStamp("caf&eacute; x", null, "", "").matches === 1);

// ---------- duplicates ----------
html = "<p>duplicate <b>line</b></p>\n<p>duplicate line</p>\n<!-- duplicate line -->";
load(html);
s = srcStamp("duplicate line", { idx: 0, total: 2 }, "", "");
check("comments not counted", s.matches === 2);
check("occurrence 0 spans interior tag, excludes trailing tag",
  cpSlice(html, s.start, s.end) === "duplicate <b>line");
s = srcStamp("duplicate line", { idx: 1, total: 2 }, "", "");
check("occurrence 1 exact",
  cpSlice(html, s.start, s.end) === "duplicate line");
s = srcStamp("duplicate line", null, "", "");
check("no alignment + no context -> ambiguous with candidates",
  !("start" in s) && Array.isArray(s.starts) && s.starts.length === 2);
s = srcStamp("duplicate line", { idx: 0, total: 3 }, "", "");
check("count mismatch falls through, stays ambiguous",
  s.matches === 2 && !("start" in s));

// prefix/suffix filter resolves when alignment can't
html = "<p>x tag y</p><p>z tag w</p>";
load(html);
s = srcStamp("tag", null, "x ", " y");
check("prefix+suffix filter picks unique occurrence",
  s.matches === 2 && cpSlice(html, s.start, s.end) === "tag" &&
  cpSlice(html, s.start - 2, s.start) === "x ");

// ---------- raw-text elements, comments, tricky tags ----------
html = "<head><title>x &amp; y</title><style>p { color: red }</style></head>" +
       "<body><script>var q = \"<p>fake</p>\";</scr" + "ipt>" +
       "<a title=\"a>b\">anchor text</a></body>";
load(html);
check("title content skipped", srcStamp("x & y", null, "", "").matches === 0);
check("style content skipped", srcStamp("color: red", null, "", "").matches === 0);
check("script content skipped", srcStamp("fake", null, "", "").matches === 0);
check("'>' inside quoted attribute handled",
  srcStamp("anchor text", null, "", "").matches === 1);
check("runtime-only content reports matches 0",
  srcStamp("not in the file at all", null, "", "").matches === 0);

// ---------- CRLF ----------
html = "<p>line one</p>\r\n<p>line two</p>";
load(html);
check("CRLF normalized in decoded stream",
  src.dec.indexOf("line one\n") !== -1);
s = srcStamp("line two", null, "", "");
check("offsets straddle CRLF correctly",
  s.matches === 1 && cpSlice(html, s.start, s.end) === "line two");

// ---------- code points (astral) ----------
html = "<p>\u{1F600}\u{1F680} rockets &amp; \u{1F600} emoji</p><p>target &mdash; here</p>";
load(html);
s = srcStamp("target — here", null, "", "");
check("astral chars before anchor: code-point slice exact",
  s.matches === 1 && cpSlice(html, s.start, s.end) === "target &mdash; here",
  JSON.stringify(cpSlice(html, s.start, s.end)));
s = srcStamp("\u{1F680} rockets & \u{1F600}", null, "", "");
check("astral chars inside quote: code-point slice exact",
  s.matches === 1 &&
  cpSlice(html, s.start, s.end) === "\u{1F680} rockets &amp; \u{1F600}");

// ---------- degenerate inputs ----------
check("empty quote reports matches 0", srcStamp("", null, "", "").matches === 0);
src = null;
check("no source loaded -> null stamp", srcStamp("x", null, "", "") === null);

process.exit(failed);
