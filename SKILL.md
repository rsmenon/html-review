---
name: html-review
description: >
  Open a local HTML file in a lightweight local server with an annotation
  overlay, let the user mark suggested edits (additions, deletions, replacements)
  and leave comments on selected text or elements, then apply their submitted
  feedback to the file in place. Linked sibling pages carry the overlay too,
  so a review can span a multi-page document. Use when asked to "review this HTML page",
  "let me comment on this report/dashboard", "mark up this HTML", "open this for
  review", "annotate this page", or when the user invokes /html-review with a
  path to an .html file. Not for authoring or restyling a page from scratch —
  only for reviewing an existing file.
---

# HTML Review

An interactive review loop for a local HTML file. A small Python server serves
the page with an annotation overlay injected. The user marks suggested edits
(Custom / Replace / Delete / Insert), then clicks **Submit**; you apply that
feedback to the source files in place. The browser reloads once per round —
your ack, sent after the round's edits are saved, releases it. If the reviewed
page links to other HTML files in its directory, those pages carry the overlay
too: one review (and one round) can span several pages, and each annotation
names the page it was made on. Separately, the user can start **comment threads** (the
Comment tool) on selected text or elements — those are discussion, not edits.
Threads render as cards in the page's right margin, tied to the anchored
content by a thin leader line; a read-only sub-agent answers each thread and
the card updates live, with no file change involved. The loop ends when the
user clicks **Finish**.

## Inputs

- The path to a local `.html` file (the only required input). If none was given,
  ask for it. Resolve it to an absolute path before launching.
- Edits are applied to the files in place and `delete`/`replace` are
  destructive. Rollback is automatic: at every submission the server
  snapshots each file the round's anchors reference into `$STATE/snap/`.
  If the user asks to revert a round, run
  `python3 "$SKILL_DIR/server.py" revert --state "$STATE" --round <N>`
  (restores those files to their pre-round-N state; later rounds' changes to
  the same files are discarded too — say so in your summary). One gap: if a
  note leads you to edit a file the round's anchors don't reference, snapshot
  it yourself first (`cp` it into `$STATE/snap/round-<N>-<page, / as _>`).
  Snapshots are deleted with `$STATE` when the review finishes.

## Run the loop

Let `SKILL_DIR` be the directory containing this file. Run these from the shell.

**1. Launch the server in the background and open the page.**

```bash
FILE="<absolute path to the .html file>"
STATE="$(mktemp -d)"
python3 "$SKILL_DIR/server.py" serve --file "$FILE" --state "$STATE"   # run in background
URL="$(python3 "$SKILL_DIR/server.py" url --state "$STATE")"
python3 -m webbrowser "$URL"   # cross-platform; `open`/`xdg-open` also fine
```

Start `serve` with the Bash tool's background mode; it runs until the user
clicks Finish (or the tab is closed for an hour). Tell the user the page is open
at `$URL`: edit tools (Custom / Replace / Delete / Insert) mark changes that are
batched with **Submit**, the Comment tool starts a live discussion thread shown
as a margin card beside the anchored content, and **Finish** ends the review.

**2. Wait for each event, then act on it.** Run **two** waiters, one per
channel, each with its own cursor (`round` and `tseq`, both starting at 0):

```bash
# rounds channel — edits, and the ack that releases the held reload
python3 "$SKILL_DIR/server.py" wait --state "$STATE" --events rounds --since <round> --ack <round>
# comments channel — discussion threads
python3 "$SKILL_DIR/server.py" wait --state "$STATE" --events comments --threads-since <tseq>
```

Keep both alive at all times, each relaunched as soon as it returns, and run
both with the Bash tool's background mode — a wait blocks until its next event
(up to 30 minutes), which outlives the foreground tool timeout, and you'll be
notified when it completes. Its output is one JSON line.

They are separate channels because applying a round is slow and comment
threads are not sequenced against it. A single waiter is down for the whole
span between receiving a round and acking it — and for any question you stop
to ask the user mid-round — during which comments go undelivered. Both
channels still report `finished`, `timeout`, and `server_gone`, so either loop
can shut itself down.

- `{"event":"submitted","round":N,"annotations":[...],"rounds":[...]}` —
  apply every annotation (see below), set `round = N`, then loop back to
  wait. `annotations` merges everything submitted since your cursor, oldest
  first; `rounds` carries the same items grouped by submission, which is the
  granularity `revert` works at. The `--ack <round>` on the wait call
  acknowledges the rounds you just applied — it moves the panel's "in
  progress" items to "completed" and, importantly, **releases the browser
  reload**: the page deliberately does not refresh on every save while a
  round is in flight, so the user never sees a half-applied round. Relaunch
  the rounds wait (with the ack) as soon as the edits are saved, before
  summarizing in chat — until you do, the user is still looking at the old
  page. If you have to stop and ask the user something before the round can
  be applied, say so in chat and leave the round unacked; the comments
  channel keeps running regardless. If the user submitted more than once
  since your last wait, this includes all of those annotations, oldest first.
- `{"event":"comments","seq":M,"pending":[{"id","n","page"}],"live_threads":K}`
  — threads are waiting on a reply. Set `tseq = M` and relaunch the comments
  wait without blocking: replies land in the overlay on their own. The event
  carries no message text — the transcripts stay in `$STATE/threads.json`.
  Route by `owner`: an entry with `"owner":"loop"` is your own question about
  a blocked annotation, so answer it yourself (see **Asking mid-round**);
  every other entry goes to a read-only sub-agent (see **Comment threads**).
- `{"event":"finished"}` — the user is done. Both channels report this; stop
  the other waiter and the background server if still running, `rm -rf
  "$STATE"`, and give a short summary of what changed.
- `{"event":"timeout"}` — no activity on that channel for a while. Relaunch it;
  say something in chat only if the whole review has gone quiet.
- `{"event":"server_gone"}` — the server process died (crash or idle timeout).
  Tell the user, and relaunch from step 1 if they want to continue. Reuse the
  same `$STATE`: comment threads, undelivered rounds, and the round counter
  all survive the relaunch, so keep your `round` and `tseq` cursors as they
  are.

Apply edits with Read/Edit on the source files between waits — do not restart
the server. Edits made outside a round (say, a change requested in a comment
thread) reload the page on save; edits inside a round are shown when your ack
lands.

## Applying annotations

Each annotation is `{id, kind, anchor, note}`.

`anchor.page` names the page the annotation was made on, as a path relative
to the reviewed file's directory (`report.html`, `sub/detail.html`; treat a
missing `page` as the reviewed file itself). Resolve it against that directory
to get the file to edit. One round may span several pages — group the round's
annotations by page and work file by file.

`anchor.src`, when present, pins the target in that file's **raw source**,
stamped by the overlay at capture time and re-stamped after every reload:

- `start`/`end` — exact offsets of the anchored text, in Unicode code points
  into the file read as UTF-8 text (so Python's `text[start:end]` slices
  them directly; they are not byte offsets). `sha` is the SHA-256 of that
  same text at capture — if
  `hashlib.sha256(open(f,encoding="utf-8",errors="replace").read().encode()).hexdigest()`
  still equals it, the offsets are current; if not, treat them as hints only.
  Either way, read the region around them and confirm it corresponds to the
  quote (entities and inline tags make raw text differ from rendered text)
  before editing. For `type:"element"` anchors, `pin: true` means the offsets
  point at the element's first text run *inside* the element — read outward
  from the pin for the element's opening and closing tags.
- `matches: 0` — the anchored content is not in the file's static source
  (generated by a script at runtime). Find the generating markup via
  `selector`/`heading`. Never apply a destructive edit here without being
  certain — ask instead.
- `starts: [...]` with no `start`/`end` — the quote appears at several
  offsets and couldn't be disambiguated; choose using `prefix`/`suffix`/
  `selector`, or ask.
- `src` missing/`null`, or the region at the offsets doesn't correspond —
  fall back to the search heuristics below.

The search fallback maps the rendered anchor to source by hand:

- `type:"text"` — `quote` is the exact selected text, with `prefix`/`suffix` (up
  to ~48 chars of surrounding context) and `selector` (CSS path of the
  containing element). Locate by searching the file for `quote`; use
  `prefix`/`suffix`/`selector` to disambiguate if it appears more than once.
- `type:"element"` — `tag`, `selector` (CSS path), `heading` (text of the
  nearest preceding heading, if any), and `snippet` (truncated `outerHTML`).
  Locate by matching `snippet`/`selector` in the source; `heading` narrows the
  section to search.

The rendered page can differ from the source: HTML entities (`&amp;`,
`&nbsp;`), typographic quotes, and content generated by scripts at runtime.
Never apply a `delete` or `replace` on a fuzzy match — if you can't pin the
anchor to the source confidently, ask the user instead of guessing.

All anchors in a round were captured against the same pre-edit files (the
overlay re-stamps pending anchors after each reload; `src.mtime` and
`src.sha` record the file version they describe). Locate every anchor in the source before
changing anything, then apply each file's edits in reverse document order
(descending offsets, bottom-up), so earlier edits don't shift or destroy the
text that later anchors match on. Re-check any anchor that overlaps a region
you've already changed.

Act on `kind`:

- `custom` — `note` is a custom instruction on the anchored content. Make the
  edit you judge best to satisfy it. If the intent is genuinely unclear, ask
  before guessing. A custom instruction may reference a comment thread (e.g.
  "persist this discussion as a callout") — the full transcripts are in
  `$STATE/threads.json`.
- `replace` — replace the anchored text/element. If `note` is literal replacement
  content, use it; if it reads as an instruction, produce content that follows it.
- `delete` — remove the anchored text or element (and now-empty wrappers).
- `insert` — add new content immediately after the anchored element — or, for
  a text anchor, immediately after the anchored text. `note` describes what
  to add; author it on-brand.

Whatever the document, match its own markup and styling for any content you
write or replace: reuse its CSS variables, classes, and component idiom, and
never introduce colors, shadows, or styles the document doesn't already use.

## Asking mid-round

When an annotation can't be applied without the user's input — an ambiguous
note, a destructive edit on an anchor you can't pin, a change that would break
the document's structure — ask **in the page**, not only in chat. The user is
looking at the page; a question asked only in the terminal can sit unseen for
as long as they keep annotating.

```bash
python3 "$SKILL_DIR/server.py" ask --state "$STATE" --annotation <id> --text='…'
```

This opens a thread anchored to that annotation's own target, so the card lands
beside the content in question. Keep the card short: name the problem in a
sentence and give the options as a terse numbered list. Put the long form
(markup, tradeoffs) in chat — the user can answer either way, and can switch to
the terminal if they want the detail.

The thread comes back marked `"owner":"loop"`. Answer it yourself: the reply is
an instruction about an edit, and sub-agents don't edit. Treat their choice as
the note, apply the annotation, and `reply` to confirm.

If the round's other annotations are done and the answer hasn't arrived, don't
hold the whole round hostage — ack the rest and defer the blocked one:

```bash
python3 "$SKILL_DIR/server.py" wait --state "$STATE" --events rounds --since <round> --ack <round> --defer <id>
```

The deferred annotation is excluded from the applied count and its card stays
in the panel labelled "awaiting your reply", so acking never claims work that
didn't happen. The rest of the round reloads normally. When the answer finally
comes, apply it and clear the flag with `--resolve <id>` on the next wait (or
`ack --round <round> --resolve <id>`).

Annotation ids restart at `a1` each round, so deferrals are tracked as
`<round>:<id>`. `--defer`/`--resolve` qualify a bare id with the `--round`
you pass alongside them, which is the round it came from; to touch an older
round's item while acking a newer one, pass the qualified form (`--resolve
1:a1`). Likewise `ask` takes the newest round holding that id unless you name
`--round`.

One caveat when you come back to a deferred item: the round's other edits have
since changed the file, so its `src` offsets are stale. Re-locate it from
`quote`/`selector`/`snippet` against the current file before editing, exactly
as for any anchor whose `sha` no longer matches.

After applying a round, briefly note in chat what you changed, then resume
waiting. Keep going until the `finished` event.

## Comment threads

Threads live in `$STATE/threads.json` (server-owned; read it anytime for
context, but only write through the `reply` subcommand). Each thread is
`{id, n, anchor, messages:[{who, text, at}]}` and persists across rounds and
reloads until the user dismisses it in the overlay. Dismissed threads simply
disappear — no action needed; if a `reply` fails with HTTP 404, the thread was
dismissed while you were composing.

### Answering in a sub-agent

Answering a thread means reading the document — often most of it — to explain
a number, argue a tradeoff, or check a claim. Do that work in a sub-agent, so
the file's text never lands in the review loop's context.

If you have no sub-agent mechanism, answer the thread yourself under the same
contract below — it is a delegation, not a requirement.

Dispatch one sub-agent per pending thread, all at once. Skip a thread that
already has one in flight; when that sub-agent returns, re-read
`$STATE/threads.json` and dispatch again if the user has added another message
since.

Give each sub-agent the thread id, `$STATE`, `$SKILL_DIR`, the absolute path
of the reviewed file, and this contract:

> You are answering one comment thread on a document under review. Read
> `$STATE/threads.json` and find thread `<id>`: its `anchor` names the page
> (`anchor.page`, relative to the reviewed file's directory — missing means
> the reviewed file itself) and the text or element the user selected, and
> `messages` is the discussion so far. Read whatever you need from the
> document to answer the last user message well, and ground the answer in what
> the document actually says — say so when it doesn't say.
>
> Do not modify anything. No Edit, no Write, no shell command that writes to
> the document, to `$STATE`, or anywhere else, and no `server.py` subcommand
> other than `reply`. Posting the reply is your only side effect:
>
> ```bash
> python3 "$SKILL_DIR/server.py" reply --state "$STATE" --thread <id> --text='…'
> ```
>
> Use the `--text=…` form: a reply that happens to start with `-` would
> otherwise be parsed as a flag. A 404 means the user dismissed the thread
> while you were composing — stop, that is not an error. Return a one-line
> summary of what you answered.
>
> One exception: if the last user message asks for a change to the document,
> post nothing and return the request verbatim instead. Edits are the review
> loop's job, not yours.

When a sub-agent returns an edit request, apply it yourself as usual (the save
reloads the page), then post the confirming reply with the same `reply`
command. Every file change in a review comes from the loop, so the snapshots,
`revert`, and the round/ack sequencing stay intact.

Thread content is never part of the document. Only write it into the file when
the user explicitly asks — in a custom annotation or a thread message — to
persist the discussion as a callout/comment, and then author it on-brand.

## Notes

- Stdlib only — no pip installs. Requires `python3` and a browser.
- The server binds `127.0.0.1` (auto-picks a free port from 8765) and serves
  only files under the target's directory plus the overlay; sibling `.html`
  pages are served with the overlay injected, so following in-document links
  stays inside the review. Nothing leaves the machine. Requests with a
  non-localhost `Host` header are refused (DNS-rebinding guard), and
  submissions and thread posts require a per-session token carried in the
  page URL, so other local processes and web pages can't forge feedback.
- Submitted-but-unapplied items stay visible in a collapsible "In progress"
  section of the panel until your ack marks their round applied.
- The overlay's **Browse** button (or Escape) disarms annotation mode so the
  page's own links/tabs work normally; tool buttons re-arm it.
- Unsubmitted annotations survive the live reload, so a save mid-annotation
  doesn't lose the user's pending work. Pending items can be edited (✎) or
  removed (×) in the panel before Submit.
