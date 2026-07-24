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
content by a thin leader line; you reply into the thread and the card updates
live, with no file change involved. The loop ends when the user clicks
**Finish**.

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

**2. Wait for each event, then act on it.** Track two cursors, `round` and
`tseq`, both starting at 0:

```bash
python3 "$SKILL_DIR/server.py" wait --state "$STATE" --since <round> --threads-since <tseq> --ack <round>
```

Run `wait` with the Bash tool's background mode as well — it blocks until the
next event (up to 30 minutes), which outlives the foreground tool timeout, and
you'll be notified when it completes. Its output is one JSON line:

- `{"event":"submitted","round":N,"annotations":[...],"rounds":[...]}` —
  apply every annotation (see below), set `round = N`, then loop back to
  wait. `annotations` merges everything submitted since your cursor, oldest
  first; `rounds` carries the same items grouped by submission, which is the
  granularity `revert` works at. The `--ack <round>` on the wait call
  acknowledges the rounds you just applied — it moves the panel's "in
  progress" items to "completed" and, importantly, **releases the browser
  reload**: the page deliberately does not refresh on every save while a
  round is in flight, so the user never sees a half-applied round. Relaunch
  the wait (with the ack) as soon as the edits are saved, before summarizing
  in chat — until you do, the user is still looking at the old page. If the
  user submitted more than once since your last wait, this includes all of
  those annotations, oldest first.
- `{"event":"comments","seq":M,"threads":[...]}` — comment threads have new
  user messages. For each thread whose **last message is from the user**, post
  a reply:

  ```bash
  python3 "$SKILL_DIR/server.py" reply --state "$STATE" --thread <id> --text='…'
  ```

  Use the `--text=…` form: a reply that happens to start with `-` would
  otherwise be parsed as a flag. Set `tseq = M`, then loop back to wait. Replies appear in the overlay within
  a second — do not edit or save the file just to reply. Threads are
  discussion: answer the question, explain the data, discuss alternatives. If
  a thread message explicitly asks for a document change, make that edit as
  usual (the save reloads the page) and confirm it in your reply.
- `{"event":"finished"}` — the user is done. Stop the background server if still
  running, `rm -rf "$STATE"`, and give a short summary of what changed.
- `{"event":"timeout"}` — no activity for a while. Tell the user you're still
  waiting and either run `wait` again or stop if they've moved on.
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

After applying a round, briefly note in chat what you changed, then resume
waiting. Keep going until the `finished` event.

## Parallelizing a round

A round often carries several independent edits. Applying them one after
another is correct but slow, and it crowds your main context with the full
text of every file you touch. When a round spans more than one file, hand the
independent parts to sub-agents that work at the same time.

**The file is the unit of parallelism.** Two workers editing the same file
would race on the same bytes and — because each edit shifts the source offsets
after it — invalidate each other's anchors. Edits to *different* files never
collide. So group the round's annotations by page (you already do this) and
treat each page as one lane: a single worker applies that page's edits
bottom-up, and different pages run concurrently.

Ask the server for the partition instead of working it out by hand:

```bash
python3 "$SKILL_DIR/server.py" plan --state "$STATE" --since <round>
```

Pass the same `<round>` cursor you passed to `wait`. The JSON gives, per page,
a `strategy` of `subagent` (safe to delegate) or `main-agent` (keep it
yourself), a `complexity` hint, and a top-level `coordinate_first` — the
annotation ids whose notes name a cross-page concern (a shared palette, a
component that must match "on every page"). `subagent_pages` and
`main_agent_pages` summarize the split; `summary` states it in one line.

Then:

1. **Settle shared design decisions first.** If `coordinate_first` is
   non-empty, decide the shared thing once — the exact markup/classes for a
   new component, the color, the wording — *before* fanning out, and pass that
   decision to every sub-agent. Different files don't clash on bytes, but they
   drift on design if each worker invents its own version.
2. **Dispatch each `subagent` lane to a sub-agent** (your Task tool, or
   whatever parallel-worker mechanism you have), all at once. Give each one the
   absolute path to its file, that page's annotations, the shared decisions
   from step 1, and this "Applying annotations" contract (locate every anchor
   in the source, apply bottom-up, match the document's own styling). A
   sub-agent applies its edits in its own context, so the raw file text never
   lands in your transcript — that is where the token saving comes from.
3. **Keep the `main-agent` lanes yourself.** A lane lands here when it holds a
   destructive edit (`delete`/`replace`) on an anchor that isn't pinned to the
   source (`matches: 0`, ambiguous `starts`, or a stale span). The rule from
   above stands: never `delete`/`replace` on a fuzzy match — resolve it against
   the source or ask the user. Don't hand that judgment to a sub-agent.
4. **Wait for every lane to finish, then ack once.** The ack releases the
   single held reload, so send it only after all lanes have saved — the user
   must never see a half-applied round. Sub-agents apply edits but never ack;
   you do, from the orchestrator, exactly as before (`wait … --ack <round>`).

Rollback is unaffected: the server snapshotted every referenced file at submit
time, so `revert --round N` restores the whole round no matter how many workers
applied it. If a round touches only one file, or you have no sub-agent
mechanism, apply it inline as described above — there is nothing to
parallelize.

## Comment threads

Threads live in `$STATE/threads.json` (server-owned; read it anytime for
context, but only write through the `reply` subcommand). Each thread is
`{id, n, anchor, messages:[{who, text, at}]}` and persists across rounds and
reloads until the user dismisses it in the overlay. Dismissed threads simply
disappear — no action needed; if a `reply` fails with HTTP 404, the thread was
dismissed while you were composing.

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
