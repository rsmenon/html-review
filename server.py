#!/usr/bin/env python3
"""Local review server for the html-review skill.

Serves a local HTML file with an annotation overlay injected, collects
suggested edits/comments from the browser, and exposes them to the agent.
Sibling .html files under the reviewed file's directory are served with the
overlay injected too, so a review can span linked pages; annotations carry a
`page` path naming the file they belong to.

Subcommands:
  serve --file PATH --state DIR [--port N] [--idle-timeout S]
        Run the server (call this in the background from the skill).
  url   --state DIR [--timeout S]
        Block until the server is up, then print its URL.
  ready --state DIR [--timeout S]
        Block until the overlay in the browser reports in, then print
        {"ready":true,...}. Exits non-zero if it never does, saying whether
        the page was opened at all: a page served with no beacon behind it
        loaded without the overlay (a Content-Security-Policy on the document
        is the usual cause), which otherwise looks exactly like a review the
        user is being slow to start.
  wait  --state DIR --since N [--threads-since M] [--asks-since A] [--ack N]
        [--timeout S] [--events all|rounds|comments] [--finish-seen]
        Block until the next event; print one JSON line. --events narrows
        which classes of event this waiter answers to, so the two readers can
        each run their own: the review loop takes `rounds` (edits, plus
        answers to its own questions) and a watcher sub-agent takes
        `comments`. They are split because comment threads never touch a file
        and are not sequenced against a round, while a single waiter is deaf
        for the whole span between receiving a round and acking it — and the
        watcher, being a separate agent, wakes on its own tool return rather
        than at the review loop's turn boundaries. Both channels still report
        finished/server_gone/timeout, so either loop can shut itself down.
        --ack marks rounds <= N as applied first (pass your round cursor after
        saving a round's edits), folding the acknowledgement into the wait
        relaunch so it costs no extra agent step. The ack also releases the
        browser's held reload — the page refreshes once per applied round, not
        on every save. Events:
        {"event":"submitted","round":N,"annotations":[...]} — a batch of edits
          (rounds submitted since N are merged, oldest first);
        {"event":"asks","ask_seq":A,"pending":[...][,"withdrawn":[...]]} — a
          loop-owned thread changed (ask_seq > A): a user message on an `ask`
          card or an escalated thread, in `pending`; or, in `withdrawn`, an
          ask card the user closed without answering. A withdrawal already
          recorded the blocked annotation as skipped, so `pending` can be
          empty — the entry names the annotation so the agent can say what
          went unanswered, or record a different outcome, which drops it from
          the list. `rounds` only;
        {"event":"comments","seq":M,"pending":[...],"live_threads":K} —
          comment threads are waiting on a reply (seq > M); `pending` names
          them as {id, n, page} stubs, not transcripts. Loop-owned threads are
          never listed here, and the event is withheld until at least one
          thread this channel owns is pending. `comments` only;
        {"event":"finishing","outstanding":{...}} — the user pressed Finish.
          No new edits or threads can start, but what is already submitted
          still lands and open threads can still be answered. `outstanding`
          names what is left: unapplied annotations, deferred items, pending
          threads. Delivered once; pass --finish-seen on later waits so a loop
          blocked on an answer is not spun. `rounds` only;
        {"event":"finish_ready"} — nothing is outstanding; call `finalize`.
          `rounds` only;
        {"event":"finished","unanswered":[...][,"abandoned":{...}]} — the
          review is over. `unanswered` lists any thread still awaiting a
          reply, as the same stubs; `abandoned` is present only when the user
          used End now, and names the work they chose to drop. Both channels
          report it, with the same lists;
        {"event":"timeout"} or {"event":"server_gone"}.
  reply --state DIR --thread ID --text TEXT
        Post an agent reply into a comment thread. The overlay picks it up
        within about a second; no file save or reload is involved.
  ask   --state DIR --annotation ID [--round N] --text TEXT
        Open a thread on an annotation the agent cannot apply without the
        user's input, anchored to that annotation's own target so the card
        lands beside the content in question. The thread is marked
        owner="loop": its replies are instructions about an edit, so the
        review loop answers them itself rather than delegating. Asking in
        the page matters because that is where the user is looking; a
        question asked only in the terminal can sit unseen indefinitely.
        Ids restart each round: without --round the newest round holding
        that id wins.
  escalate --state DIR --thread ID [--text TEXT] [--release]
        Hand a comment thread to the review loop. The watcher answers threads
        but never edits, so a thread whose last message asks for a document
        change is marked owner="loop" and surfaces on the rounds channel as an
        `asks` event. --text records why, for the loop to read alongside the
        transcript. Every file change in a review therefore still originates
        in the loop, keeping snapshots and round sequencing intact.
        --release is the inverse, for the loop to call once the edit is done:
        it clears the flag so a thread that goes back to being discussion goes
        back to the watcher. `ask` cards cannot be released.
  revert --state DIR --round N
        Restore every file referenced by round N from the snapshots the
        server took at submission time (i.e. each file as it was before
        round N was applied). Later rounds' changes to those files are
        discarded too — the semantics are "this file, pre-round-N".
  ack   --state DIR --round N [--defer ID ...] [--resolve ID ...]
        [--result ID=STATUS[:MESSAGE] ...]
        Standalone form of --ack, for acknowledging without waiting. The
        overlay's status line uses the applied marker to move items from
        "in progress" to "completed". --result records what actually happened
        to one annotation — applied, deferred, failed, skipped, or reverted,
        with an optional message shown to the user beside the item. Without
        one, acking a round still means "applied", which is what it always
        meant; the point of naming a result is that an edit which failed or
        was skipped otherwise reads as done. An id that was never submitted
        is rejected rather than recorded. --defer names annotations in that
        round that were NOT applied (they are blocked on a question); they
        stay visible in the panel as awaiting the user instead of being
        counted completed, so acking the rest of the round never claims work
        that did not happen. --resolve clears that state once the item is
        applied. Both are the older spelling of two result states and can be
        mixed with --result freely. All are tracked as "<round>:<id>" because
        ids restart each round; a bare id is qualified with --round, or pass
        the full key.
  finalize --state DIR
        End the review and shut the server down. Call it on `finish_ready`,
        and again after your closing summary if the user ended early with
        End now. Nothing else exits the server: `finish` only opens the
        finishing phase, so a round still being applied is never cut off.

Annotation state passes through <DIR>/state.json and <DIR>/server.json.
Comment threads live in <DIR>/threads.json, written only by the server
process (the browser and the reply subcommand both go through HTTP), so
there is a single writer. Threads persist across reloads and server
restarts until the user resolves them (kept, reopenable, no longer awaiting
a reply) or deletes them; they are never part of the file.
The round counter in state.json also persists across restarts, keeping the
agent's `wait --since` cursor valid after a relaunch into the same DIR.

All POST endpoints require the per-session token from <DIR>/token in an
X-Review-Token header (the overlay picks it up from the ?t= query in the
page URL). Annotations become agent-driven file edits, so posting must not
be forgeable by other local processes or cross-origin pages.
"""

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
PREFIX = "/__review__/"
# Serializes read-modify-write cycles on state.json/threads.json across the
# ThreadingHTTPServer handler threads; without it an ack racing a submit can
# clobber the freshly appended round.
LOCK = threading.Lock()
EXIT_LOCK = threading.Lock()

# Every submitted annotation ends in one of these, recorded per item so the
# review can report what actually happened to each rather than inferring it
# from a round-level ack. `deferred` is the only non-terminal one: it means
# the item is waiting on the user, and it keeps the review out of
# `finish_ready`.
RESULT_STATES = ("applied", "deferred", "failed", "skipped", "reverted")

# Recorded as the result message when the user closes an `ask` card without
# answering it. Also the marker `withdrawn_asks` matches on, so the item drops
# off that list as soon as the agent records a real outcome for it.
WITHDRAWN_MSG = "question withdrawn without an answer"

# How long the server lingers after reaching `finished`. The old behaviour was
# a 1s timer, which raced every reader: an agent mid-round, or a watcher about
# to post a reply, simply lost. Now the loop calls `finalize` when it is done
# and this is only the backstop for a loop that died.
FINISHED_GRACE = 120


def state_path(d):
    return os.path.join(d, "state.json")


def server_path(d):
    return os.path.join(d, "server.json")


def threads_path(d):
    return os.path.join(d, "threads.json")


# `seq` counts user messages on threads the comment watcher owns; `ask_seq`
# counts them on threads owned by the review loop (its own `ask` cards and
# anything the watcher escalated). Two counters, because the two channels have
# different readers: without them the loop's rounds waiter would wake on every
# ordinary comment and the watcher would wake on every answer to a question it
# must not touch.
EMPTY_THREADS = {"seq": 0, "ask_seq": 0, "rev": 0, "counter": 0, "threads": []}


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def attr_escape(s):
    return (str(s).replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def annotation_keys(st):
    """Every submitted annotation, as the "<round>:<id>" key results use."""
    out = set()
    for r in st.get("rounds", []):
        rnd = int(r.get("round", 0))
        for a in r.get("annotations", []):
            out.add("%d:%s" % (rnd, a.get("id")))
    return out


def outstanding(st, th):
    """Work that would be lost if the review ended right now.

    Three kinds: annotations submitted but not yet acked or given a terminal
    result, items the agent deferred (waiting on the user), and threads whose
    last message is the user's. `finish` waits for all three to empty; `End
    now` records them as abandoned.
    """
    applied = int(st.get("applied", 0))
    results = st.get("results") or {}
    unapplied, deferred = [], []
    for r in st.get("rounds", []):
        rnd = int(r.get("round", 0))
        for a in r.get("annotations", []):
            res = (results.get("%d:%s" % (rnd, a.get("id"))) or {}).get("status")
            item = {"round": rnd, "id": a.get("id"), "kind": a.get("kind"),
                    "page": (a.get("anchor") or {}).get("page")}
            if res == "deferred":
                deferred.append(item)
            elif res is None and rnd > applied:
                # No explicit result and the round was never acked. An acked
                # round with no per-item result still means applied, which is
                # what every pre-results caller meant by acking.
                unapplied.append(item)
    threads = pending_threads(th) if th else []
    return {"unapplied": unapplied, "deferred": deferred, "threads": threads,
            "total": len(unapplied) + len(deferred) + len(threads)}


def withdraw_deferral(st, key):
    """Close out an annotation whose `ask` card the user shut without answering.

    A deferred item is waiting on an answer that is now never coming, and a
    deferral is counted as outstanding forever, so leaving it would park the
    review in `finishing` with no way to reach `finish_ready`. Recording it as
    skipped both unblocks the end of the review and gives the user an honest
    line beside the item instead of a card that quietly waits on nothing.
    """
    results = dict(st.get("results") or {})
    if (results.get(key) or {}).get("status") != "deferred":
        return False
    results[key] = {"status": "skipped", "message": WITHDRAWN_MSG,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    st["results"] = results
    st["deferred"] = [k for k, v in results.items()
                      if v.get("status") == "deferred"]
    return True


def withdrawn_asks(st, th):
    """Ask cards closed without an answer, for the `asks` event to carry.

    The agent is woken for these (the thread is gone or resolved, so `pending`
    would be empty and the wake would look spurious). An entry drops off as
    soon as the agent records any other result for the item, so re-reporting
    stops on its own.
    """
    by_key = {}
    for t in th.get("threads", []):
        if t.get("owner") == "loop" and t.get("annotation"):
            by_key[t["annotation"]] = t
    out = []
    for key, rec in (st.get("results") or {}).items():
        if rec.get("status") != "skipped" or rec.get("message") != WITHDRAWN_MSG:
            continue
        t = by_key.get(key) or {}
        # `id`/`n` are absent when the card was deleted rather than resolved —
        # there is nothing left to point at, only the annotation it blocked.
        out.append({"annotation": key, "id": t.get("id"), "n": t.get("n")})
    return out


def apply_ack(st, payload):
    """Fold one ack (round marker + per-item results) into state.

    `--defer`/`--resolve` are the older spelling of two of the result states
    and are kept: they write the same records, so both forms can be mixed.
    Returns the list of unknown annotation ids, which the caller rejects.
    """
    rnd = int(payload.get("round") or 0)
    st["applied"] = max(int(st.get("applied", 0)), rnd)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    known = annotation_keys(st)

    def key(aid):
        # Ids restart each round, so a bare id is qualified with the round
        # being acked, which is the round it came from.
        return aid if ":" in str(aid) else "%d:%s" % (rnd, aid)

    results = dict(st.get("results") or {})
    unknown = []
    for item in payload.get("results") or []:
        status = (item or {}).get("status")
        if status not in RESULT_STATES:
            unknown.append("%s=%s" % ((item or {}).get("id"), status))
            continue
        k = key((item or {}).get("id"))
        if k not in known:
            unknown.append(k)
            continue
        rec = {"status": status, "at": now}
        if item.get("message"):
            rec["message"] = str(item["message"])[:400]
        results[k] = rec
    if unknown:
        return unknown
    for aid in payload.get("defer") or []:
        results[key(aid)] = {"status": "deferred", "at": now}
    for aid in payload.get("resolve") or []:
        results[key(aid)] = {"status": "applied", "at": now}
    st["results"] = results
    # Kept as its own key: the overlay polls it to hold the cards of items
    # that were submitted but deliberately not applied.
    st["deferred"] = [k for k, v in results.items()
                      if v.get("status") == "deferred"]
    return []


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def cmd_serve(args):
    target = os.path.abspath(args.file)
    if not os.path.isfile(target):
        sys.exit(f"file not found: {target}")
    state_dir = os.path.abspath(args.state)
    os.makedirs(state_dir, exist_ok=True)
    # State survives a server restart within the same state dir: the round
    # counter must keep increasing or the agent's `wait --since` cursor would
    # filter out every submit after a relaunch, and undelivered rounds should
    # not be lost with the crashed process.
    st = read_json(state_path(state_dir))
    if st:
        st["status"] = "active"
    else:
        st = {"status": "active", "round": 0, "rounds": [], "applied": 0}
    write_json(state_path(state_dir), st)
    if not os.path.isfile(threads_path(state_dir)):
        write_json(threads_path(state_dir), dict(EMPTY_THREADS))
    # Per-session token, also reused across restarts so an already-open tab
    # keeps working. POSTs drive agent file edits, so they must be forgeable
    # neither by other local processes nor by cross-origin pages (the custom
    # header additionally forces a CORS preflight we never answer).
    tok_file = os.path.join(state_dir, "token")
    if os.path.isfile(tok_file):
        token = open(tok_file).read().strip()
    else:
        token = secrets.token_urlsafe(16)
        with open(tok_file, "w") as f:
            f.write(token)

    target_dir = os.path.dirname(target)
    target_name = os.path.basename(target)
    last_activity = {"t": time.time()}
    # Launch health, in memory because it describes this process: how many
    # overlay-injected pages we served, and how many of them called home. A
    # page served with no beacon behind it means the overlay never ran (CSP,
    # usually) — the one failure the agent otherwise cannot see, since `url`
    # succeeds and the tab looks fine.
    live = {"served": 0, "ready": 0, "pages": {}}
    exit_timer = {"t": None, "at": None}

    def close_loop_thread(state_dir, th, t):
        """A loop-owned thread the user closed (resolved or deleted).

        Two things have to happen or the review dead-ends: the agent has to be
        woken, since nothing else on this path moves a cursor it watches, and
        any annotation the thread was blocking has to stop counting as
        outstanding. Callers hold LOCK and write `th` themselves.
        """
        if t.get("owner") != "loop":
            return
        th["ask_seq"] = int(th.get("ask_seq", 0)) + 1
        key = t.get("annotation")
        if not key:
            return
        st = read_json(state_path(state_dir), {})
        if withdraw_deferral(st, key):
            write_json(state_path(state_dir), st)

    def schedule_exit(delay):
        # Earliest wins: `finalize` must be able to shorten the grace the
        # browser's End now started, but a late caller must never extend it.
        due = time.time() + delay
        with EXIT_LOCK:
            if exit_timer["at"] is not None and exit_timer["at"] <= due:
                return
            if exit_timer["t"]:
                exit_timer["t"].cancel()
            exit_timer["at"] = due
            exit_timer["t"] = threading.Timer(delay, lambda: os._exit(0))
            exit_timer["t"].daemon = True
            exit_timer["t"].start()

    def overlay_asset(name):
        # read per request so a running review always serves the current overlay
        return open(os.path.join(HERE, name)).read()

    def inject(html, page):
        # Page identity rides as data-* attributes on the overlay's own script
        # tag rather than an inline <script>. A document with a strict CSP
        # (no 'unsafe-inline') drops an inline block silently, and the overlay
        # would then load with no idea which page it is on; attributes survive
        # any policy that admits the external script at all. If the policy
        # blocks that too, the ready beacon is what catches it.
        tag = ('<link rel="stylesheet" href="/__review__/overlay.css">'
               '<script src="/__review__/overlay.js" defer'
               ' data-hr-page="%s" data-hr-target="%s"></script>'
               % (attr_escape(page), attr_escape(target_name)))
        i = html.lower().rfind("</body>")
        return html + tag if i == -1 else html[:i] + tag + html[i:]

    def page_file(page):
        # resolve a page path (or raw request path) to a file under target_dir
        cand = os.path.normpath(
            os.path.join(target_dir, unquote(page or target_name).lstrip("/")))
        if not cand.startswith(target_dir + os.sep):
            return None
        return cand if os.path.isfile(cand) else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            if isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self):
            # DNS-rebinding guard: a hostile page pointing an attacker-owned
            # domain at 127.0.0.1 arrives with a foreign Host header.
            h = self.headers.get("Host") or ""
            if h.startswith("["):
                h = h[1:h.index("]")] if "]" in h else h[1:]
            else:
                h = h.split(":", 1)[0]
            return h.lower() in ("localhost", "127.0.0.1", "::1")

        def do_GET(self):
            last_activity["t"] = time.time()
            if not self._host_ok():
                return self._send(403, "forbidden")
            u = urlparse(self.path)
            path = "/" + target_name if u.path == "/" else u.path
            if path == PREFIX + "overlay.js":
                return self._send(200, overlay_asset("overlay.js"),
                                  "application/javascript; charset=utf-8")
            if path == PREFIX + "overlay.css":
                return self._send(200, overlay_asset("overlay.css"),
                                  "text/css; charset=utf-8")
            if path == PREFIX + "status":
                # Launch health for the `ready` subcommand. No token: it
                # carries counts, nothing about the document.
                st = read_json(state_path(state_dir), {})
                return self._send(200, json.dumps(
                    {"status": st.get("status", "active"),
                     "served": live["served"], "ready": live["ready"],
                     "pages": live["pages"]}), "application/json")
            if path == PREFIX + "mtime":
                page = (parse_qs(u.query).get("page") or [target_name])[0]
                try:
                    m = os.path.getmtime(page_file(page) or target)
                except OSError:
                    m = 0
                th = read_json(threads_path(state_dir), EMPTY_THREADS)
                # piggyback progress counts on the 1s poll for the status
                # line; `applied` also clears the panel's in-progress section
                # and releases the held reload (one reload per round)
                st = read_json(state_path(state_dir), {})
                applied = int(st.get("applied", 0))
                # A deferred annotation was submitted but deliberately not
                # applied — it is waiting on the user. Counting it either as
                # in-progress or as completed would misreport the round, so
                # it gets its own bucket and the overlay keeps its card.
                deferred = [d for d in st.get("deferred", []) if d]
                in_prog = done = 0
                for r in st.get("rounds", []):
                    rnd = int(r.get("round", 0))
                    acked = rnd <= applied
                    for a in r.get("annotations", []):
                        if "%d:%s" % (rnd, a.get("id")) in deferred:
                            continue
                        if acked:
                            done += 1
                        else:
                            in_prog += 1
                return self._send(200, json.dumps(
                    {"mtime": m, "rev": th.get("rev", 0), "applied": applied,
                     "in_progress": in_prog, "completed": done,
                     "deferred": deferred,
                     # lifecycle + per-item results drive the overlay's
                     # finishing panel and its failed/skipped labels
                     "status": st.get("status", "active"),
                     "results": st.get("results") or {},
                     "outstanding": outstanding(st, th),
                     "abandoned": st.get("abandoned")}),
                    "application/json")
            if path == PREFIX + "source":
                # raw page source, so the overlay can stamp anchors with
                # exact file offsets at capture time
                page = (parse_qs(u.query).get("page") or [target_name])[0]
                f = page_file(page)
                if not f:
                    return self._send(404, json.dumps({"error": "no such page"}),
                                      "application/json")
                try:
                    m = os.path.getmtime(f)
                    text = open(f, encoding="utf-8", errors="replace").read()
                except OSError:
                    return self._send(404, json.dumps({"error": "unreadable"}),
                                      "application/json")
                # hash of the text as both sides see it (post newline
                # translation) — anchors carry it so staleness is decidable
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                return self._send(200, json.dumps(
                    {"text": text, "mtime": m, "sha256": sha}),
                    "application/json")
            if path == PREFIX + "threads":
                th = read_json(threads_path(state_dir), EMPTY_THREADS)
                return self._send(200, json.dumps(th), "application/json")
            # Serve files from the reviewed file's directory. Sibling .html
            # pages get the overlay injected too, so navigating a multi-page
            # document never silently leaves review mode.
            cand = page_file(path)
            if cand:
                if cand.endswith((".html", ".htm")):
                    rel = os.path.relpath(cand, target_dir).replace(os.sep, "/")
                    html = open(cand, encoding="utf-8", errors="replace").read()
                    live["served"] += 1
                    return self._send(200, inject(html, rel))
                ctype = mimetypes.guess_type(cand)[0] or "application/octet-stream"
                with open(cand, "rb") as f:
                    return self._send(200, f.read(), ctype)
            return self._send(404, "not found")

        def do_POST(self):
            last_activity["t"] = time.time()
            if not self._host_ok():
                return self._send(403, json.dumps({"ok": False, "error": "bad host"}),
                                  "application/json")
            path = urlparse(self.path).path
            if not hmac.compare_digest(self.headers.get("X-Review-Token") or "",
                                       token):
                return self._send(403, json.dumps({"ok": False, "error": "bad token"}),
                                  "application/json")
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if path == PREFIX + "submit":
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, json.dumps({"ok": False}), "application/json")
                with LOCK:
                    st = read_json(state_path(state_dir), {"round": 0, "rounds": []})
                    st["round"] = int(st.get("round", 0)) + 1
                    st["status"] = "active"
                    # Snapshot every file this round's anchors reference, now,
                    # before the agent has seen the round — automatic rollback
                    # that doesn't depend on agent discipline. Consumed by the
                    # `revert` subcommand.
                    snap_dir = os.path.join(state_dir, "snap")
                    os.makedirs(snap_dir, exist_ok=True)
                    pages = {(a.get("anchor") or {}).get("page") or target_name
                             for a in payload.get("annotations", [])}
                    snaps = {}
                    for p in sorted(pages):
                        f = page_file(p)
                        if not f:
                            continue
                        name = "round-%d-%s" % (st["round"], p.replace("/", "_"))
                        try:
                            shutil.copy2(f, os.path.join(snap_dir, name))
                            snaps[p] = name
                        except OSError:
                            pass
                    st.setdefault("rounds", []).append({
                        "round": st["round"],
                        "annotations": payload.get("annotations", []),
                        "snapshots": snaps,
                        "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    })
                    write_json(state_path(state_dir), st)
                return self._send(200, json.dumps({"ok": True, "round": st["round"]}),
                                  "application/json")
            if path == PREFIX + "ack":
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, json.dumps({"ok": False}), "application/json")
                with LOCK:
                    st = read_json(state_path(state_dir), {"round": 0, "rounds": []})
                    unknown = apply_ack(st, payload)
                    if unknown:
                        # A result for an id that was never submitted is a
                        # typo, and recording it would leave the real item
                        # looking unreported. Say so instead.
                        return self._send(400, json.dumps(
                            {"ok": False, "error": "unknown result",
                             "ids": unknown}), "application/json")
                    write_json(state_path(state_dir), st)
                return self._send(200, json.dumps({"ok": True}), "application/json")
            if path == PREFIX + "ready":
                # Overlay beacon: the page parsed and the script ran.
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    payload = {}
                live["ready"] += 1
                live["pages"][str(payload.get("page") or target_name)] = \
                    time.strftime("%Y-%m-%dT%H:%M:%S")
                return self._send(200, json.dumps({"ok": True}),
                                  "application/json")
            if path in (PREFIX + "finish", PREFIX + "end", PREFIX + "finalize"):
                # active -> finishing -> finished.
                #
                # Finish no longer ends the review, because ending it here
                # (and exiting a second later) lost whatever was still in
                # flight: a round the agent was mid-way through applying, a
                # thread about to be answered. It now opens a `finishing`
                # phase — no new edits or threads, but everything already
                # submitted still lands and open threads can still be
                # answered — and the agent calls `finalize` once nothing is
                # outstanding. `end` is the user's explicit override, which
                # abandons the remainder and records exactly what it was.
                with LOCK:
                    st = read_json(state_path(state_dir), {"round": 0})
                    th = read_json(threads_path(state_dir)) or {}
                    now = time.strftime("%Y-%m-%dT%H:%M:%S")
                    out = outstanding(st, th)
                    if st.get("status") != "finished":
                        if path == PREFIX + "finish":
                            st["status"] = "finishing"
                            st.setdefault("finishing_at", now)
                        else:
                            if path == PREFIX + "end":
                                st["abandoned"] = out
                            st["status"] = "finished"
                            st.setdefault("finished_at", now)
                    write_json(state_path(state_dir), st)
                    status = st["status"]
                self._send(200, json.dumps(
                    {"ok": True, "status": status, "outstanding": out}),
                    "application/json")
                if status == "finished":
                    # `finalize` is the agent saying it has read the last
                    # event and written its summary, so it can be short. The
                    # browser's End now leaves the full grace, because the
                    # agent still has to be told.
                    schedule_exit(2.0 if path == PREFIX + "finalize"
                                  else FINISHED_GRACE)
                return
            if path == PREFIX + "ask":
                # Agent-opened thread, anchored to an annotation it can't
                # apply unimpeded. First message is the agent's, so seq does
                # not move — there is nothing for the agent to answer yet.
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, json.dumps({"ok": False}), "application/json")
                aid = payload.get("annotation")
                text = (payload.get("text") or "").strip()
                if not text:
                    return self._send(400, json.dumps({"ok": False}), "application/json")
                st = read_json(state_path(state_dir), {})
                # Annotation ids restart each round, so a bare id is only
                # unique within one; search newest round first and record the
                # round-qualified key the deferral machinery uses.
                want = int(payload.get("round") or 0)
                ann = key = None
                for r in sorted(st.get("rounds", []),
                                key=lambda r: int(r.get("round", 0)), reverse=True):
                    rnd = int(r.get("round", 0))
                    if want and rnd != want:
                        continue
                    for a in r.get("annotations", []):
                        if a.get("id") == aid:
                            ann, key = a, "%d:%s" % (rnd, aid)
                            break
                    if ann:
                        break
                if ann is None:
                    return self._send(404, json.dumps(
                        {"ok": False, "error": "no such annotation"}),
                        "application/json")
                with LOCK:
                    th = read_json(threads_path(state_dir), dict(EMPTY_THREADS))
                    th["counter"] = int(th.get("counter", 0)) + 1
                    t = {"id": "t%d" % th["counter"], "n": th["counter"],
                         "anchor": ann.get("anchor"), "owner": "loop",
                         "annotation": key,
                         "messages": [{"who": "agent", "text": text,
                                       "at": time.strftime("%Y-%m-%dT%H:%M:%S")}]}
                    th["threads"].append(t)
                    th["rev"] = int(th.get("rev", 0)) + 1
                    write_json(threads_path(state_dir), th)
                return self._send(200, json.dumps({"ok": True, "id": t["id"]}),
                                  "application/json")
            if path == PREFIX + "escalate":
                # The watcher hands a thread back to the review loop: the user
                # asked for a document change, and only the loop edits files.
                # Same owner flag `ask` sets, so both directions of loop-bound
                # traffic travel one channel.
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, json.dumps({"ok": False}), "application/json")
                tid = payload.get("id")
                text = (payload.get("text") or "").strip()
                with LOCK:
                    th = read_json(threads_path(state_dir), dict(EMPTY_THREADS))
                    t = next((x for x in th["threads"] if x["id"] == tid), None)
                    if t is None:
                        return self._send(404, json.dumps({"ok": False}),
                                          "application/json")
                    if payload.get("release"):
                        # Ownership is reversible: once the loop has made the
                        # edit, a thread that drifts back to discussion belongs
                        # to the watcher again. `ask` cards are not released —
                        # they are the loop's by construction.
                        if t.get("annotation"):
                            return self._send(400, json.dumps(
                                {"ok": False, "error": "ask thread"}),
                                "application/json")
                        t.pop("owner", None)
                        t.pop("escalation", None)
                    else:
                        t["owner"] = "loop"
                        if text:
                            t["escalation"] = text
                        # Bump unconditionally: the loop has to be told the
                        # thread exists even though the user's message that
                        # made it pending predates the flag.
                        th["ask_seq"] = int(th.get("ask_seq", 0)) + 1
                    th["rev"] = int(th.get("rev", 0)) + 1
                    write_json(threads_path(state_dir), th)
                return self._send(200, json.dumps({"ok": True, "id": tid}),
                                  "application/json")
            if path == PREFIX + "thread/resolve":
                # Resolve is the non-destructive end of a thread: the
                # discussion is kept and can be reopened. Deleting one
                # (thread/dismiss) throws the transcript away, which is why
                # the overlay keeps that behind its own confirmation.
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, json.dumps({"ok": False}), "application/json")
                tid = payload.get("id")
                with LOCK:
                    th = read_json(threads_path(state_dir), dict(EMPTY_THREADS))
                    t = next((x for x in th["threads"] if x["id"] == tid), None)
                    if t is None:
                        return self._send(404, json.dumps({"ok": False}),
                                          "application/json")
                    if payload.get("reopen"):
                        t.pop("resolved", None)
                        msgs = t.get("messages") or []
                        if msgs and msgs[-1].get("who") == "user":
                            # It went quiet while resolved and the cursors
                            # moved on; without a bump the reader would never
                            # hear about a thread that is pending again.
                            k = "ask_seq" if t.get("owner") == "loop" else "seq"
                            th[k] = int(th.get(k, 0)) + 1
                    else:
                        t["resolved"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                        close_loop_thread(state_dir, th, t)
                    th["rev"] = int(th.get("rev", 0)) + 1
                    write_json(threads_path(state_dir), th)
                return self._send(200, json.dumps({"ok": True, "id": tid}),
                                  "application/json")
            if path in (PREFIX + "thread", PREFIX + "thread/dismiss", PREFIX + "reply"):
                try:
                    payload = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    return self._send(400, json.dumps({"ok": False}), "application/json")
                tp = threads_path(state_dir)
                now = time.strftime("%Y-%m-%dT%H:%M:%S")
                tid = payload.get("id")
                text = (payload.get("text") or "").strip()
                with LOCK:
                    th = read_json(tp, dict(EMPTY_THREADS))
                    if path == PREFIX + "thread/dismiss":
                        gone = next((x for x in th["threads"]
                                     if x["id"] == tid), None)
                        if gone is None:
                            return self._send(404, json.dumps({"ok": False}),
                                              "application/json")
                        th["threads"] = [t for t in th["threads"]
                                         if t["id"] != tid]
                        # Deleting an ask card ends the question as surely as
                        # resolving it does, and leaves even less behind.
                        close_loop_thread(state_dir, th, gone)
                    else:
                        if not text:
                            return self._send(400, json.dumps({"ok": False}),
                                              "application/json")
                        if path == PREFIX + "thread" and not tid:
                            th["counter"] = int(th.get("counter", 0)) + 1
                            t = {"id": "t%d" % th["counter"], "n": th["counter"],
                                 "anchor": payload.get("anchor"), "messages": []}
                            th["threads"].append(t)
                            tid = t["id"]
                        else:
                            t = next((x for x in th["threads"] if x["id"] == tid), None)
                            if t is None:
                                return self._send(404, json.dumps({"ok": False}),
                                                  "application/json")
                        who = "agent" if path == PREFIX + "reply" else "user"
                        t["messages"].append({"who": who, "text": text, "at": now})
                        if who == "user":
                            # Writing into a resolved thread revives it; the
                            # bump below is then what announces it.
                            t.pop("resolved", None)
                            # Route by owner: a reply to a loop-owned thread is
                            # an instruction about an edit, so it must reach the
                            # review loop, not the watcher.
                            if t.get("owner") == "loop":
                                th["ask_seq"] = int(th.get("ask_seq", 0)) + 1
                            else:
                                th["seq"] = int(th.get("seq", 0)) + 1
                    th["rev"] = int(th.get("rev", 0)) + 1
                    write_json(tp, th)
                return self._send(200, json.dumps({"ok": True, "id": tid}),
                                  "application/json")
            return self._send(404, "not found")

    httpd = None
    port = args.port
    for p in range(args.port, args.port + 40):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    if httpd is None:
        sys.exit("no free port found")
    write_json(server_path(state_dir),
               {"url": f"http://localhost:{port}", "port": port, "file": target,
                "pid": os.getpid()})

    def watchdog():
        while True:
            time.sleep(30)
            if time.time() - last_activity["t"] > args.idle_timeout:
                os._exit(0)

    threading.Thread(target=watchdog, daemon=True).start()
    print(f"http://localhost:{port}/?t={token}", flush=True)
    httpd.serve_forever()


def read_token(state_dir):
    try:
        return open(os.path.join(state_dir, "token")).read().strip()
    except OSError:
        return ""


def cmd_url(args):
    state_dir = os.path.abspath(args.state)
    sp = server_path(state_dir)
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        info = read_json(sp)
        # a stale server.json from a crashed server would hand out a dead
        # URL instantly — require the recorded pid to be alive
        pid = (info or {}).get("pid")
        if info and info.get("url") and pid and process_alive(pid):
            tok = read_token(state_dir)
            print(info["url"] + ("/?t=" + tok if tok else "/"))
            return
        time.sleep(0.2)
    sys.exit("server did not start in time")


def cmd_wait(args):
    state_dir = os.path.abspath(args.state)
    results = parse_results(args.result)
    if args.ack or args.defer or args.resolve or results:
        # Ack folded into the wait relaunch so it costs no extra agent step;
        # stdout stays reserved for the single event JSON line. If the server
        # is gone, the loop below reports server_gone.
        try:
            http_post(state_dir, "ack", {"round": args.ack,
                                         "defer": args.defer,
                                         "resolve": args.resolve,
                                         "results": results})
        except urllib.error.HTTPError as e:
            # A rejected result (unknown id) must not vanish into the wait —
            # the item would read as unreported for the rest of the review.
            print("ack rejected: HTTP %d %s" % (e.code, e.read().decode()[:200]),
                  file=sys.stderr)
        except (urllib.error.URLError, OSError,
                SystemExit):  # http_post exits if server.json is missing
            pass
    sp = state_path(state_dir)
    want_rounds = args.events in ("all", "rounds")
    want_comments = args.events in ("all", "comments")
    deadline = time.time() + args.timeout
    while True:
        st = read_json(sp)
        if st:
            # unread rounds first: a submit followed quickly by finish must
            # still be delivered before the finished event
            rounds = [r for r in st.get("rounds", [])
                      if int(r.get("round", 0)) > args.since] if want_rounds else []
            if rounds:
                anns = [a for r in rounds for a in r.get("annotations", [])]
                print(json.dumps({"event": "submitted",
                                  "round": max(int(r["round"]) for r in rounds),
                                  "annotations": anns,
                                  # boundaries preserved for per-round revert
                                  "rounds": [{"round": int(r.get("round", 0)),
                                              "annotations": r.get("annotations", [])}
                                             for r in rounds]}))
                return
            # Answers to the loop's own questions ride the rounds channel:
            # they are instructions about an edit, and the loop is already
            # waiting here while it applies a round. Before `finished`, so a
            # blocked annotation can still be unblocked at the last moment.
            if want_rounds:
                th = read_json(threads_path(state_dir))
                if th and int(th.get("ask_seq", 0)) > args.asks_since:
                    ev = {"event": "asks", "ask_seq": th["ask_seq"],
                          "pending": [p for p in pending_threads(th)
                                      if p.get("owner")]}
                    # Closing an ask card without answering also wakes the
                    # loop, and leaves nothing in `pending` to explain why.
                    w = withdrawn_asks(st, th)
                    if w:
                        ev["withdrawn"] = w
                    print(json.dumps(ev))
                    return
            if st.get("status") == "finished":
                # Terminal. `unanswered` is what the user asked and nobody
                # answered; `abandoned` is only set when they used End now,
                # and names the work they chose to drop. Both go in the
                # closing summary — a question the user asked and never got
                # an answer to is the thing they notice afterwards.
                th = read_json(threads_path(state_dir))
                ev = {"event": "finished",
                      "unanswered": pending_threads(th) if th else []}
                if st.get("abandoned"):
                    ev["abandoned"] = st["abandoned"]
                print(json.dumps(ev))
                return
            if want_rounds and st.get("status") == "finishing":
                # The user pressed Finish. Deliver the outstanding list once
                # (the loop re-runs with --finish-seen afterwards, so a loop
                # that is blocked on a thread answer isn't spun), then hold
                # until the last item clears and say so.
                th = read_json(threads_path(state_dir))
                out = outstanding(st, th or {})
                if not out["total"]:
                    print(json.dumps({"event": "finish_ready"}))
                    return
                if not args.finish_seen:
                    print(json.dumps({"event": "finishing", "outstanding": out}))
                    return
        th = read_json(threads_path(state_dir)) if want_comments else None
        if th and int(th.get("seq", 0)) > args.threads_since:
            # Stubs, not transcripts. Threads are answered by a watcher
            # sub-agent that reads threads.json itself; emitting every message
            # here would put the whole discussion history into the reader's
            # context on each new comment, which is what delegating avoids.
            pend = [p for p in pending_threads(th) if not p.get("owner")]
            # Hold the event until there is work this channel owns. `seq` and
            # `ask_seq` move independently, but a thread can be escalated after
            # its message bumped `seq`, leaving a cursor gap with nothing to
            # answer; waking the watcher for a loop-owned thread would only
            # teach it to skip.
            if pend:
                print(json.dumps({"event": "comments", "seq": th["seq"],
                                  "pending": pend,
                                  "live_threads": len(th.get("threads", []))}))
                return
        pid = (read_json(server_path(state_dir)) or {}).get("pid")
        if pid and not process_alive(pid):
            print(json.dumps({"event": "server_gone"}))
            return
        if time.time() > deadline:
            print(json.dumps({"event": "timeout"}))
            return
        time.sleep(0.5)


def pending_threads(th):
    """Threads whose last message is from the user, i.e. awaiting a reply.

    Callers split the result on `owner`: loop-owned threads belong to the
    review loop's rounds channel, the rest to the watcher's comments channel.
    A resolved thread is never pending: the user closed it, so nobody owes it
    a reply and it does not hold up `finish`.
    """
    out = []
    for t in th.get("threads", []):
        msgs = t.get("messages") or []
        if not msgs or msgs[-1].get("who") != "user" or t.get("resolved"):
            continue
        stub = {"id": t.get("id"), "n": t.get("n"),
                "page": (t.get("anchor") or {}).get("page")}
        # owner="loop" threads are the agent's own question about an edit it
        # could not apply; the answer is an instruction, so the review loop
        # handles it instead of a read-only sub-agent.
        if t.get("owner"):
            stub["owner"] = t["owner"]
            stub["annotation"] = t.get("annotation")
        out.append(stub)
    return out


def parse_results(items):
    """`--result ID=STATUS[:MESSAGE]` into the wire form."""
    out = []
    for s in items or []:
        aid, sep, rest = str(s).partition("=")
        if not sep:
            sys.exit("bad --result %r: expected ID=STATUS[:MESSAGE]" % s)
        status, _, msg = rest.partition(":")
        status = status.strip()
        if status not in RESULT_STATES:
            sys.exit("bad result status %r: expected one of %s"
                     % (status, ", ".join(RESULT_STATES)))
        rec = {"id": aid.strip(), "status": status}
        if msg.strip():
            rec["message"] = msg.strip()
        out.append(rec)
    return out


def http_get(state_dir, path):
    info = read_json(server_path(state_dir))
    if not info or not info.get("url"):
        return None
    try:
        with urllib.request.urlopen(info["url"] + PREFIX + path, timeout=5) as r:
            return json.loads(r.read().decode())
    except (urllib.error.URLError, urllib.error.HTTPError, OSError,
            json.JSONDecodeError):
        return None


def http_post(state_dir, path, payload):
    info = read_json(server_path(state_dir))
    if not info or not info.get("url"):
        sys.exit("server not running (no server.json)")
    req = urllib.request.Request(info["url"] + PREFIX + path,
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          "X-Review-Token": read_token(state_dir)})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.read().decode()


def cmd_reply(args):
    try:
        print(http_post(os.path.abspath(args.state), "reply",
                        {"id": args.thread, "text": args.text}))
    except urllib.error.HTTPError as e:
        sys.exit(f"reply failed: HTTP {e.code} (thread dismissed?)")
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"reply failed: {e}")


def cmd_ask(args):
    try:
        print(http_post(os.path.abspath(args.state), "ask",
                        {"annotation": args.annotation, "round": args.round,
                         "text": args.text}))
    except urllib.error.HTTPError as e:
        sys.exit(f"ask failed: HTTP {e.code} (unknown annotation id?)")
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"ask failed: {e}")


def cmd_escalate(args):
    try:
        print(http_post(os.path.abspath(args.state), "escalate",
                        {"id": args.thread, "text": args.text,
                         "release": args.release}))
    except urllib.error.HTTPError as e:
        sys.exit(f"escalate failed: HTTP {e.code} (thread dismissed?)")
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"escalate failed: {e}")


def cmd_ack(args):
    try:
        print(http_post(os.path.abspath(args.state), "ack",
                        {"round": args.round, "defer": args.defer,
                         "resolve": args.resolve,
                         "results": parse_results(args.result)}))
    except urllib.error.HTTPError as e:
        sys.exit("ack failed: HTTP %d %s" % (e.code, e.read().decode()[:200]))
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"ack failed: {e}")


def cmd_finalize(args):
    try:
        print(http_post(os.path.abspath(args.state), "finalize", {}))
    except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
        sys.exit(f"finalize failed: {e}")


def cmd_ready(args):
    """Block until the overlay reports in, or explain why it never did."""
    state_dir = os.path.abspath(args.state)
    deadline = time.time() + args.timeout
    last = None
    while True:
        last = http_get(state_dir, "status") or last
        if last and last.get("ready"):
            print(json.dumps({"ready": True, "pages": last.get("pages", {})}))
            return
        if time.time() > deadline:
            break
        time.sleep(0.5)
    if last is None:
        print(json.dumps({"ready": False, "reason": "server not reachable"}))
        sys.exit(1)
    # Distinguishing these two matters: one is the user not having opened the
    # tab yet, the other is a page that loaded and silently has no overlay on
    # it, which otherwise looks like a review where nobody says anything.
    served = int(last.get("served", 0))
    print(json.dumps({"ready": False, "served": served,
                      "reason": "overlay did not run (page served %d time(s) "
                                "— a Content-Security-Policy on the document "
                                "is the usual cause)" % served if served else
                                "page was never opened"}))
    sys.exit(1)


def cmd_revert(args):
    state_dir = os.path.abspath(args.state)
    st = read_json(state_path(state_dir)) or {}
    rec = next((r for r in st.get("rounds", [])
                if int(r.get("round", 0)) == args.round), None)
    if rec is None:
        sys.exit(f"no such round: {args.round}")
    snaps = rec.get("snapshots") or {}
    if not snaps:
        sys.exit(f"no snapshots recorded for round {args.round}")
    info = read_json(server_path(state_dir)) or {}
    target = info.get("file")
    if not target:
        sys.exit("server.json missing the reviewed file path")
    tdir = os.path.dirname(os.path.abspath(target))
    for page, name in sorted(snaps.items()):
        snap = os.path.join(state_dir, "snap", name)
        dst = os.path.normpath(os.path.join(tdir, page))
        if not (dst == os.path.abspath(target) or dst.startswith(tdir + os.sep)):
            print(f"skipped {page}: outside the reviewed directory")
            continue
        if not os.path.isfile(snap):
            print(f"skipped {page}: snapshot missing")
            continue
        shutil.copy2(snap, dst)
        print(f"restored {page} to its pre-round-{args.round} state")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve")
    s.add_argument("--file", required=True)
    s.add_argument("--state", required=True)
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--idle-timeout", type=int, default=3600)
    s.set_defaults(func=cmd_serve)

    u = sub.add_parser("url")
    u.add_argument("--state", required=True)
    u.add_argument("--timeout", type=int, default=10)
    u.set_defaults(func=cmd_url)

    w = sub.add_parser("wait")
    w.add_argument("--state", required=True)
    w.add_argument("--since", type=int, default=0)
    w.add_argument("--threads-since", type=int, default=0)
    w.add_argument("--asks-since", type=int, default=0)
    w.add_argument("--ack", type=int, default=0)
    w.add_argument("--timeout", type=int, default=1800)
    w.add_argument("--events", choices=("all", "rounds", "comments"),
                   default="all")
    w.add_argument("--defer", action="append", default=[])
    w.add_argument("--resolve", action="append", default=[])
    w.add_argument("--result", action="append", default=[],
                   metavar="ID=STATUS[:MESSAGE]")
    w.add_argument("--finish-seen", action="store_true")
    w.set_defaults(func=cmd_wait)

    r = sub.add_parser("reply")
    r.add_argument("--state", required=True)
    r.add_argument("--thread", required=True)
    r.add_argument("--text", required=True)
    r.set_defaults(func=cmd_reply)

    k = sub.add_parser("ask")
    k.add_argument("--state", required=True)
    k.add_argument("--annotation", required=True)
    k.add_argument("--round", type=int, default=0)
    k.add_argument("--text", required=True)
    k.set_defaults(func=cmd_ask)

    e = sub.add_parser("escalate")
    e.add_argument("--state", required=True)
    e.add_argument("--thread", required=True)
    e.add_argument("--text", default="")
    e.add_argument("--release", action="store_true")
    e.set_defaults(func=cmd_escalate)

    a = sub.add_parser("ack")
    a.add_argument("--state", required=True)
    a.add_argument("--round", type=int, required=True)
    a.add_argument("--defer", action="append", default=[])
    a.add_argument("--resolve", action="append", default=[])
    a.add_argument("--result", action="append", default=[],
                   metavar="ID=STATUS[:MESSAGE]")
    a.set_defaults(func=cmd_ack)

    f = sub.add_parser("finalize")
    f.add_argument("--state", required=True)
    f.set_defaults(func=cmd_finalize)

    rd = sub.add_parser("ready")
    rd.add_argument("--state", required=True)
    rd.add_argument("--timeout", type=int, default=90)
    rd.set_defaults(func=cmd_ready)

    v = sub.add_parser("revert")
    v.add_argument("--state", required=True)
    v.add_argument("--round", type=int, required=True)
    v.set_defaults(func=cmd_revert)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
