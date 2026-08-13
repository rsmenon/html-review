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
  wait  --state DIR --since N [--threads-since M] [--ack N] [--timeout S]
        [--events all|rounds|comments]
        Block until the next event; print one JSON line. --events narrows
        which classes of event this waiter answers to, so the agent can run
        one waiter per channel: comment threads never touch a file and are
        not sequenced against a round, but a single waiter is deaf to them
        for the whole span between receiving a round and acking it. `rounds`
        and `comments` both still report finished/server_gone/timeout, so
        either loop can shut itself down. --ack marks rounds
        <= N as applied first (pass your round cursor after saving a round's
        edits), folding the acknowledgement into the wait relaunch so it
        costs no extra agent step. The ack also releases the browser's held
        reload — the page refreshes once per applied round, not on every
        save. Events:
        {"event":"submitted","round":N,"annotations":[...]} — a batch of edits
          (rounds submitted since N are merged, oldest first);
        {"event":"comments","seq":M,"pending":[...],"live_threads":K} —
          comment threads are waiting on a reply (seq > M); `pending` names
          them as {id, n, page} stubs, not transcripts;
        {"event":"finished"}, {"event":"timeout"}, or {"event":"server_gone"}.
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
  revert --state DIR --round N
        Restore every file referenced by round N from the snapshots the
        server took at submission time (i.e. each file as it was before
        round N was applied). Later rounds' changes to those files are
        discarded too — the semantics are "this file, pre-round-N".
  ack   --state DIR --round N [--defer ID ...] [--resolve ID ...]
        Standalone form of --ack, for acknowledging without waiting. The
        overlay's status line uses the applied marker to move items from
        "in progress" to "completed". --defer names annotations in that round
        that were NOT applied (they are blocked on a question); they stay
        visible in the panel as awaiting the user instead of being counted
        completed, so acking the rest of the round never claims work that
        did not happen. --resolve clears that state once the item is applied.
        Both are tracked as "<round>:<id>" because ids restart each round; a
        bare id is qualified with --round, or pass the full key.

Annotation state passes through <DIR>/state.json and <DIR>/server.json.
Comment threads live in <DIR>/threads.json, written only by the server
process (the browser and the reply subcommand both go through HTTP), so
there is a single writer. Threads persist across reloads and server
restarts until the user dismisses them; they are never part of the file.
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


def state_path(d):
    return os.path.join(d, "state.json")


def server_path(d):
    return os.path.join(d, "server.json")


def threads_path(d):
    return os.path.join(d, "threads.json")


EMPTY_THREADS = {"seq": 0, "rev": 0, "counter": 0, "threads": []}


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

    def overlay_asset(name):
        # read per request so a running review always serves the current overlay
        return open(os.path.join(HERE, name)).read()

    def inject(html, page):
        tag = ("<script>window.__hrPage=%s;window.__hrTarget=%s;</script>"
               '<link rel="stylesheet" href="/__review__/overlay.css">'
               '<script src="/__review__/overlay.js" defer></script>'
               % (json.dumps(page), json.dumps(target_name)))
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
                     "deferred": deferred}),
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
                    st["applied"] = max(int(st.get("applied", 0)),
                                        int(payload.get("round") or 0))
                    deferred = [d for d in st.get("deferred", []) if d]
                    # Ids repeat across rounds, so deferrals are keyed
                    # "<round>:<id>"; a bare id is qualified with the round
                    # being acked, which is the round it came from.
                    rnd = int(payload.get("round") or 0)
                    def key(aid):
                        return aid if ":" in str(aid) else "%d:%s" % (rnd, aid)
                    for aid in payload.get("defer") or []:
                        if key(aid) not in deferred:
                            deferred.append(key(aid))
                    resolved = {key(a) for a in payload.get("resolve") or []}
                    st["deferred"] = [d for d in deferred if d not in resolved]
                    write_json(state_path(state_dir), st)
                return self._send(200, json.dumps({"ok": True}), "application/json")
            if path == PREFIX + "finish":
                with LOCK:
                    st = read_json(state_path(state_dir), {"round": 0})
                    st["status"] = "finished"
                    write_json(state_path(state_dir), st)
                self._send(200, json.dumps({"ok": True}), "application/json")
                threading.Timer(1.0, lambda: os._exit(0)).start()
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
                        kept = [t for t in th["threads"] if t["id"] != tid]
                        if len(kept) == len(th["threads"]):
                            return self._send(404, json.dumps({"ok": False}),
                                              "application/json")
                        th["threads"] = kept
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
    if args.ack or args.defer or args.resolve:
        # Ack folded into the wait relaunch so it costs no extra agent step;
        # stdout stays reserved for the single event JSON line. If the server
        # is gone, the loop below reports server_gone.
        try:
            http_post(state_dir, "ack", {"round": args.ack,
                                         "defer": args.defer,
                                         "resolve": args.resolve})
        except (urllib.error.URLError, urllib.error.HTTPError, OSError,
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
            if st.get("status") == "finished":
                print(json.dumps({"event": "finished"}))
                return
        th = read_json(threads_path(state_dir)) if want_comments else None
        if th and int(th.get("seq", 0)) > args.threads_since:
            # Stubs, not transcripts. Threads are answered in a sub-agent that
            # reads threads.json itself; emitting every message here would put
            # the whole discussion history into the review loop's context on
            # each new comment, which is exactly what delegating avoids.
            print(json.dumps({"event": "comments", "seq": th["seq"],
                              "pending": pending_threads(th),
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
    """Threads whose last message is from the user, i.e. awaiting a reply."""
    out = []
    for t in th.get("threads", []):
        msgs = t.get("messages") or []
        if not msgs or msgs[-1].get("who") != "user":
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


def cmd_ack(args):
    try:
        print(http_post(os.path.abspath(args.state), "ack",
                        {"round": args.round, "defer": args.defer,
                         "resolve": args.resolve}))
    except (urllib.error.URLError, OSError) as e:
        sys.exit(f"ack failed: {e}")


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
    w.add_argument("--ack", type=int, default=0)
    w.add_argument("--timeout", type=int, default=1800)
    w.add_argument("--events", choices=("all", "rounds", "comments"),
                   default="all")
    w.add_argument("--defer", action="append", default=[])
    w.add_argument("--resolve", action="append", default=[])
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

    a = sub.add_parser("ack")
    a.add_argument("--state", required=True)
    a.add_argument("--round", type=int, required=True)
    a.add_argument("--defer", action="append", default=[])
    a.add_argument("--resolve", action="append", default=[])
    a.set_defaults(func=cmd_ack)

    v = sub.add_parser("revert")
    v.add_argument("--state", required=True)
    v.add_argument("--round", type=int, required=True)
    v.set_defaults(func=cmd_revert)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
