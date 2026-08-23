# html-review

An agent skill for reviewing a local HTML file in the browser, with the agent
applying your feedback to the source file live.

The agent serves the page through a small local server that injects an
annotation overlay. You mark up the rendered page; the agent edits the file;
the page reloads with the changes. Repeat until you click **Finish**.

<img width="1452" height="724" alt="image" src="assets/html-review-screenshot.png" />


## Usage

Ask your coding agent (Claude Code, Codex, …) to review a file:

```
review ~/reports/q2-costs.html
```

The page opens at `http://localhost:8765` with a floating toolbar:

- **Insert / Delete / Replace / Custom** — mark suggested edits on a selected
  text range or a clicked element. Marked items are batched until you click
  **Submit**, then the agent applies them to the file in place and the page
  reloads once when the whole round has been applied.
- **Comment** — start a discussion thread on selected content. Threads show as
  cards in the right margin; the agent replies in-thread within seconds, with
  no file change involved. **Resolve** closes one and keeps it in the panel's
  history, where it can be reopened; ✕ deletes it for good.
- **Browse** (or Escape) — interact with the page normally (links, tabs).
- Links to other `.html` files in the same folder keep the overlay — a review
  (and a single round) can span a multi-page document.
- **Finish** — close the review to new input. Edits already submitted still get
  applied and open threads can still be answered; the review ends by itself
  once nothing is outstanding. **End now** ends it immediately and tells the
  agent exactly what was abandoned.

Every submitted item gets an outcome — applied, deferred, failed, skipped, or
reverted — shown in the panel, so an edit the agent could not make does not
quietly read as done.

Requires `python3` and a browser; no dependencies. The server is
localhost-only. Edits are made in place; the server snapshots each referenced
file at every submission, so a bad round can be rolled back on request.

## Tests

```
tests/run.sh              # server protocol (python stdlib) + scanner (node)
BROWSER=1 tests/run.sh    # also run headless-Chrome integration tests
```

No test dependencies beyond `python3`, `node`, and (optionally) Chrome. The
browser fixtures drive the overlay themselves and report through comment
threads; they cover anchor capture, exact source offsets, the in-progress
panel lifecycle, duplicate re-anchoring across reloads, and the finishing /
resolve / reopen flows.
