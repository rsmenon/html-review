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
content by a thin leader line; a long-lived read-only **watcher** sub-agent
answers them and the cards update live, with no file change involved. Clicking
**Finish** does not end the review outright: it opens a finishing phase where
no new edits or comments can start but everything already submitted still
lands and open threads can still be answered. The review ends when you call
`finalize`, or when the user overrides with **End now**.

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
python3 "$SKILL_DIR/server.py" ready --state "$STATE" --timeout 90
```

Start `serve` with your harness's own background execution; it runs until the
review ends (or the tab is closed for an hour). It is the one call whose output
you never need back, but it must outlive the call that launched it. Tell the
user the page is open at
`$URL`: edit tools (Custom / Replace / Delete / Insert) mark changes that are
batched with **Submit**, the Comment tool starts a live discussion thread shown
as a margin card beside the anchored content, and **Finish** closes the review
to new input.

`ready` blocks until the overlay in the browser reports in. If it exits
non-zero, say so rather than settling in to wait for annotations that cannot
arrive: `"reason":"page was never opened"` means the tab is not up yet (offer
the URL again), and `"overlay did not run"` means the page loaded without the
overlay — a `Content-Security-Policy` on the document is the usual cause, and
the review cannot proceed until it is relaxed for this file.

**2. Spawn the comment watcher** (see **The watcher** below) as a background
sub-agent, once, right after the server is up. It owns comment threads for the
whole review. You never run a `comments` waiter yourself.

**3. Wait for each event, then act on it.** You run one waiter, on the rounds
channel, with two cursors (`round` and `aseq`, both starting at 0):

```bash
python3 "$SKILL_DIR/server.py" wait --state "$STATE" --events rounds \
    --since <round> --asks-since <aseq> --ack <round> \
    --result <id>=applied --result <id>=failed:'why'
```

Keep it alive at all times, relaunched as soon as it returns. Launch it so that
its exit hands its output back to you: never with shell backgrounding (`&`,
`nohup`, `setsid`, `disown`, `tmux`, or a redirect to a file), which returns
instantly and leaves nothing to wake you. Read **Running a wait** below before
the first one.

The channels are split because applying a round is slow and comment threads
are not sequenced against it. One waiter is down for the whole span between
receiving a round and acking it, and for any question you stop to ask the user
mid-round. That gap is why the watcher is a separate agent rather than a
sub-agent you dispatch per event: a background waiter you own can only wake you
between tool calls, so a long round would still stall every comment behind it.
The watcher blocks on its own `wait` and wakes on its own tool return, so
nothing you do to the files delays it. Both channels report `finished`,
`timeout`, and `server_gone`, so either agent can shut itself down.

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
  be applied, say so in chat and leave the round unacked; the watcher keeps
  running regardless. If the user submitted more than once
  since your last wait, this includes all of those annotations, oldest first.
  Pass a `--result` for every annotation whose outcome was not a plain
  application — `failed`, `skipped`, or `reverted`, with a short reason after
  a colon. The user reads it beside the item in the panel. Acking without one
  means applied, so an edit you could not make otherwise shows up as done,
  which is the one thing they cannot check without re-reading the file. A
  `--result` for an id that was never submitted is rejected, and `wait`
  prints the rejection to stderr rather than swallowing it.
- `{"event":"asks","ask_seq":A,"pending":[{"id","n","page","owner",...}]}` —
  a thread you own has a user message. Set `aseq = A` and handle each entry;
  the transcripts are in `$STATE/threads.json`. Two kinds arrive here, told
  apart by whether the thread has an `annotation`: your own question about a
  blocked annotation, answered by you because the reply is an instruction
  about an edit (see **Asking mid-round**), or a thread the watcher escalated
  because the user asked for a document change in it (see **Comment
  threads**). Both end in a file edit and a confirming `reply`.
  A `withdrawn` list on the same event means the opposite: the user closed an
  `ask` card (resolved or deleted it) without answering. `pending` can be
  empty when that happens, which is why the entry names the `annotation` it
  was blocking. The server has already recorded that item as `skipped`, so
  nothing is holding the review open; your job is to mention it in your
  summary, or to record a different result if you decide to act anyway, which
  also drops it from the list.
- `{"event":"finishing","outstanding":{...}}` — the user pressed Finish. The
  review is closed to new input but not over: finish what is listed in
  `outstanding` (`unapplied` annotations, `deferred` items waiting on an
  answer, `threads` awaiting a reply), acking with results as usual. Add
  `--finish-seen` to every later wait, so a loop that is blocked on an answer
  waits quietly instead of being handed the same event on each relaunch. Tell
  the user in chat what is holding the review open; they can override with
  **End now** in the panel, which abandons the rest.
- `{"event":"finish_ready"}` — nothing is outstanding. End the review:

  ```bash
  python3 "$SKILL_DIR/server.py" finalize --state "$STATE"
  ```

  Then handle the `finished` event that follows. Nothing else stops the
  server, which is the point: a round you are still applying is never cut off
  mid-edit.
- `{"event":"finished","unanswered":[...],"abandoned":{...}}` — the review is
  over. Both channels report this, so the watcher stops itself; call
  `finalize` (a second call is harmless and is what shuts the server down if
  the user ended with **End now**), `rm -rf "$STATE"`, and give a short
  summary of what changed. `unanswered` lists any thread still awaiting a
  reply, including your own unanswered `ask` cards. `abandoned` is present
  only when the user used End now, and names the edits and threads they chose
  to drop. Both are lost once the server exits, so name them in your summary
  (`C4 on sub/detail.html went unanswered`) rather than letting them
  disappear with `$STATE` — a question the user asked and never got an answer
  to is the one thing they will notice afterwards.
- `{"event":"timeout"}` — no activity on that channel for a while. Relaunch it;
  say something in chat only if the whole review has gone quiet.
- `{"event":"server_gone"}` — the server process died (crash or idle timeout).
  Tell the user, and relaunch from step 1 if they want to continue (the
  watcher will have exited on the same event, so respawn it too). Reuse the
  same `$STATE`: comment threads, undelivered rounds, and the round counter
  all survive the relaunch, so keep your `round` and `aseq` cursors as they
  are.

Apply edits with Read/Edit on the source files between waits — do not restart
the server. Edits made outside a round (say, a change requested in a comment
thread) reload the page on save; edits inside a round are shown when your ack
lands.

## Running a wait

A `wait` blocks until its next event, up to 30 minutes, then prints exactly one
JSON line and exits. That line is the event, and it is the only copy. If you
never see it, you did not receive the event: the round it carried stays
undelivered, the panel keeps the items under "In progress", and the browser
never reloads, so the user sits looking at a stale page waiting on you. Nothing
else in the review will tell you this happened.

So a wait has to be launched in a way that returns its output to you when it
exits. Two mechanisms do that, and which one you use depends on the harness,
not on the review:

1. Harness-managed background execution, if you have it: a mode that registers
   the call as a task and delivers its output to you when the process ends. Use
   the server's default `--timeout` (1800). This is the better mode, since it
   leaves you free to act between events.
2. A blocking foreground call. Set the tool's own timeout to its maximum and
   `--timeout` at least a minute under that ceiling, so the server is what
   returns. A tool that kills the call prints nothing, which is
   indistinguishable from a crash.

Shell backgrounding is not one of them, and it is the specific mistake to guard
against, because "run it in the background" reads like an invitation to type
`&`. `nohup … &`, `setsid`, `disown`, a `tmux`/`screen` session, or any redirect
of stdout to a file all return control instantly. The wait then runs unheard,
prints its event into a file or the void, and exits, and no completion ever
reaches you. The review looks alive and is not.

Settle this before step 1: check which of the two mechanisms your harness has,
and use it for every wait afterwards. If it has neither (no background tasks,
and a foreground ceiling too short to be worth blocking on), fall back to short
foreground waits, `--timeout 60`, relaunched back to back. That costs a turn per
minute of idle review and loses no events.

Then hold this invariant: from the moment the server is up until you see
`finished`, exactly one rounds wait is outstanding. Never two, because two
waiters sharing a cursor wake on the same event and apply the same round twice.
Never zero, because a review with no waiter is indistinguishable, from your
side, from a review where the user simply hasn't done anything yet. Check it
before you end a turn: if you are about to write to the user and no wait is
live, launch it first. Relaunch as part of the same action that acks a round,
not after your summary.

Suspect a missed event whenever the user asks whether you got their edits, or
prompts you at all during a stretch you thought was idle. To check, run one
short foreground wait (`--timeout 5`) with your current cursors. Every wait
re-reads state from scratch, so anything undelivered comes back immediately,
and `{"event":"timeout"}` means you really were idle. Recovery is always just
that: the cursors live with you and the server holds a round until you ack it,
so an event that went unheard is still there to collect.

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

The thread is marked `"owner":"loop"`, which routes the user's answer to your
rounds channel as an `asks` event and keeps it away from the watcher. Answer it
yourself: the reply is an instruction about an edit, and the watcher doesn't
edit. Treat their choice as the note, apply the annotation, and `reply` to
confirm.

If the round's other annotations are done and the answer hasn't arrived, don't
hold the whole round hostage — ack the rest and defer the blocked one:

```bash
python3 "$SKILL_DIR/server.py" wait --state "$STATE" --events rounds \
    --since <round> --asks-since <aseq> --ack <round> --defer <id>
```

The deferred annotation is excluded from the applied count and its card stays
in the panel labelled "awaiting your reply", so acking never claims work that
didn't happen. The rest of the round reloads normally. When the answer finally
comes, apply it and clear the flag with `--resolve <id>` on the next wait (or
`ack --round <round> --resolve <id>`).

The user can also close the card without answering, by resolving or deleting
it — often that *is* the answer ("never mind"). The server records the blocked
annotation as `skipped` and wakes you with a `withdrawn` entry on the `asks`
event, so the deferral cannot outlive the question. It has to work that way:
deferrals count as outstanding, so one left behind by a card that no longer
exists would hold the review in `finishing` forever, with nothing left on the
page that could clear it.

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
context, but only write through the `reply` and `escalate` subcommands). Each thread is
`{id, n, anchor, messages:[{who, text, at}]}` and persists across rounds and
reloads. The user closes one in two ways. **Resolve** keeps the transcript,
sets `resolved`, and moves the card out of the margin into the panel's
collapsible history, where it can be reopened; a resolved thread stops being
pending, so nobody owes it a reply and it no longer holds up `finish`.
**Delete** (✕, confirmed twice) removes it outright — no action needed; if a
`reply` fails with HTTP 404, the thread was deleted while you were composing.

Threads are answered by the watcher, not by you. Two things still come back to
you, both as `asks` events on the rounds channel: replies to your own `ask`
cards, and threads the watcher escalated because the user asked for a document
change. For an escalation, read the thread in `$STATE/threads.json`, make the
edit as usual (the save reloads the page), then post the confirming reply:

```bash
python3 "$SKILL_DIR/server.py" reply --state "$STATE" --thread <id> --text='…'
```

Every file change in a review comes from you, so the snapshots, `revert`, and
the round/ack sequencing stay intact.

An escalated thread stays yours, which is right while the discussion is about
the edit you just made. If it turns back into a question about the document,
hand it to the watcher rather than answering it yourself:

```bash
python3 "$SKILL_DIR/server.py" escalate --state "$STATE" --thread <id> --release
```

Thread content is never part of the document. Only write it into the file when
the user explicitly asks — in a custom annotation or a thread message — to
persist the discussion as a callout/comment, and then author it on-brand.

## The watcher

Answering a thread means reading the document — often most of it — to explain
a number, argue a tradeoff, or check a claim. That work belongs in a sub-agent,
so the file's text never lands in your context, and the sub-agent has to own
the waiting as well as the answering, so a slow round in your loop never delays
a reply.

Spawn it once, in the background, right after the server is up. If you have no
sub-agent mechanism, run the same loop yourself between rounds — it is a
delegation, not a requirement, but comments will then queue behind your edits.

Give it `$STATE`, `$SKILL_DIR`, the absolute path of the reviewed file, and
this contract. If the agent mechanism supports per-agent tool restrictions,
give it file-reading tools and shell access, nothing else. Most allowlists
name tools, not arguments, so shell access cannot be narrowed to the three
`server.py` subcommands below, and some harnesses have no per-agent allowlist
at all — the contract has to state the boundary itself either way. The watcher
is authorized to read the reviewed files and run `wait`, `reply`, and
`escalate`; it is not authorized to modify files or run unrelated shell
commands.

> You are the comment watcher for a document under review. You answer the
> user's comment threads for as long as the review runs. You never modify
> anything.
>
> Loop, starting with `tseq = 0`:
>
> ```bash
> python3 "$SKILL_DIR/server.py" wait --state "$STATE" \
>     --events comments --threads-since <tseq> --timeout 540
> ```
>
> Run it in the foreground and let it block; it prints one JSON line, and that
> line is the only copy of the event. Set your shell tool's own timeout to its
> maximum (commonly 600s) and keep `--timeout` under that ceiling by a minute
> or so, at 540, so the server is what returns. At a typical default tool
> timeout of 120s the call is killed mid-wait and prints nothing, which reads
> as the failure case below and stops you a few minutes into the review. The
> server's own default is 1800, which every shell tool would kill first.
>
> Do not background the wait with `&`, `nohup`, `setsid`, `disown`, `tmux`, or a
> redirect of its output to a file. Those return instantly, so you never see the
> JSON line and never learn the event happened; the threads it named then sit
> unanswered for the rest of the review. If your harness offers background
> execution that hands you the output when the process exits, that works too.
> A shell `&` does not.
>
> The shell tool may also return a live session before the command finishes;
> when that happens, continue waiting on the same session until the command
> prints its JSON result. A live-session yield is not a failure and must not
> start a second waiter — two waiters on one cursor wake on the same event and
> answer the same threads, and the user sees every reply twice.
>
> - `{"event":"comments","seq":M,"pending":[{"id","n","page"}]}` — set
>   `tseq = M` and answer every listed thread, skipping any you are already
>   working on in this turn. Then loop. Everything in `pending` is yours: the
>   server excludes loop-owned and resolved threads from this channel, so you
>   never have to filter it. Answering several at once is safe — the server serializes
>   writes to `threads.json`, so concurrent replies cannot clobber each other.
> - `{"event":"timeout"}` — read `$STATE/threads.json` and answer any thread
>   whose last message is from the user and that has neither an `owner` nor a
>   `resolved` field, then loop. This sweep is what catches a thread you missed: the cursor only
>   moves forward, so a thread left unanswered will not be announced again.
> - `{"event":"finished","unanswered":[...]}` or `{"event":"server_gone"}` —
>   the review is over. Post nothing further: the server is gone or going, so
>   a reply would fail. Stop looping and return a short summary of the threads
>   you answered, and name anything in `unanswered` that was yours to answer
>   so the review loop can pass it on.
>
> To answer thread `<id>`: read `$STATE/threads.json` and find it. Its `anchor`
> names the page (`anchor.page`, relative to the reviewed file's directory —
> missing means the reviewed file itself) and the text or element the user
> selected; `messages` is the discussion so far. Read whatever you need from
> the document to answer the last user message well, and ground the answer in
> what the document actually says — say so when it doesn't say. Then post it:
>
> ```bash
> python3 "$SKILL_DIR/server.py" reply --state "$STATE" --thread <id> --text='…'
> ```
>
> Use the `--text=…` form: a reply that happens to start with `-` would
> otherwise be parsed as a flag. A 404 means the user deleted the thread while
> you were composing — skip it, that is not an error. A thread the user
> resolved simply stops appearing in `pending`; leave it alone, resolved means
> they consider it closed.
>
> One exception: if the last user message asks for a change to the document,
> post no reply. Hand the thread to the review loop instead, which will make
> the edit and answer in the thread itself:
>
> ```bash
> python3 "$SKILL_DIR/server.py" escalate --state "$STATE" --thread <id> \
>     --text='one line on what they want changed'
> ```
>
> Edits are the review loop's job, not yours. An escalated thread stops
> appearing in your `pending` lists, so you will not be asked about it again
> unless the loop hands it back. A 404 here means the same thing it does on
> `reply`: the thread was deleted, so skip it.
>
> If a `wait` call fails outright (non-zero exit, or output that isn't one
> JSON line), treat it as transient: run it again with the same cursor. If it
> fails twice in a row, stop and report that instead of looping.
>
> You are read-only except for the protocol operations performed by
> `server.py reply` and `server.py escalate`. Do not modify any document,
> repository file, or state file directly. Beyond reading files, do not run
> shell commands other than `server.py wait`, `reply`, and `escalate`. Do not
> use any other available write-capable tool. Threads marked `"owner":"loop"`
> are the review loop's — never reply to one, even if you see it in
> `threads.json` during a sweep. The `pending` list already excludes them; the
> rule matters only when you read `threads.json` yourself.

One more thing to tell it, if your harness lets you add to the contract: after
Finish the review waits on its replies, so a thread it leaves unanswered holds
the whole review open until the user gives up and ends it.

Two operational notes for your side. The watcher is meant to run until the
review ends, so treat its background task completing before you see `finished`
as a fault: respawn it with the same contract and `tseq = 0`, which makes its
first wait list every thread still pending. And its context grows across the
review, since each answer reads the document; on a long review, expect it to
slow down, and respawn it (again from `tseq = 0`) if it degrades.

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
  section of the panel until your ack marks their round applied. Items you
  reported as anything but `applied` stay there afterwards, showing the status
  and your message, so a failed edit is never silently counted as done.
- The review has three states: `active`, `finishing` (Finish pressed; tools
  and Submit are disabled in the overlay, replies still work), and `finished`.
  Only `finalize` and the user's **End now** reach the last one, and the
  server exits shortly after — never on Finish, which used to end the review
  and kill the process a second later regardless of what was still in flight.
  If you die without calling `finalize`, the server exits on its own two
  minutes after `finished`.
- The overlay polls once a second, and shows a persistent banner if that poll
  fails three times running. A user whose server has died sees it rather than
  a page that looks fine and delivers nothing.
- Threads carry an `owner` field that decides which channel announces them:
  absent for the user's own comments (the watcher's), `"loop"` for `ask` cards
  and escalations (yours). The two channels count user messages separately —
  `seq` and `ask_seq` — so neither agent is woken by the other's traffic.
- The overlay's **Browse** button (or Escape) disarms annotation mode so the
  page's own links/tabs work normally; tool buttons re-arm it.
- Unsubmitted annotations survive the live reload, so a save mid-annotation
  doesn't lose the user's pending work. Pending items can be edited (✎) or
  removed (×) in the panel before Submit.
