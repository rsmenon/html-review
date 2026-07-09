# html-review

An agent skill for reviewing a local HTML file in the browser, with the agent
applying your feedback to the source file live.

The agent serves the page through a small local server that injects an
annotation overlay. You mark up the rendered page; the agent edits the file;
the page reloads with the changes. Repeat until you click **Finish**.

<img width="1452" height="724" alt="image" src="https://github.com/user-attachments/assets/f09d5853-970f-4393-8e59-69770453e31b" />


## Usage

Ask your coding agent (Claude Code, Codex, …) to review a file:

```
review ~/reports/q2-costs.html
```

The page opens at `http://localhost:8765` with a floating toolbar:

- **Insert / Delete / Replace / Custom** — mark suggested edits on a selected
  text range or a clicked element. Marked items are batched until you click
  **Submit**, then the agent applies them to the file in place and the page
  live-reloads.
- **Comment** — start a discussion thread on selected content. Threads show as
  cards in the right margin; the agent replies in-thread within seconds, with
  no file change involved.
- **Browse** (or Escape) — interact with the page normally (links, tabs).
- **Finish** — end the review.

Requires `python3` and a browser; no dependencies. The server is
localhost-only. Edits are made in place — keep the file under version control
or let the agent copy it aside first.
