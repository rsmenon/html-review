"""Server protocol tests for the html-review skill.

Runs the real server as a subprocess per test (it calls os._exit, so it can
never run in-process) and talks to it over HTTP. Stdlib only:

    python3 -m unittest discover -s tests -v
"""

import contextlib
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "server.py")

INDEX = ("<html><body><h1>Main</h1><p>alpha &amp; beta</p>"
         "<a href='detail.html'>d</a></body></html>")
DETAIL = "<html><body><p>detail page</p></body></html>"
DEEP = "<html><body><p>deep page</p></body></html>"
CSS = "body { color: red }"


def write(base, rel, text):
    p = os.path.join(base, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)
    return p


class Review:
    """A live review server on a fresh doc dir + state dir."""

    def __init__(self, docdir, file="index.html"):
        self.docdir = docdir
        self.state = tempfile.mkdtemp(prefix="hr-state-")
        self.proc = subprocess.Popen(
            [sys.executable, SERVER, "serve",
             "--file", os.path.join(docdir, file),
             "--state", self.state, "--port", "18800"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        info = None
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with open(os.path.join(self.state, "server.json")) as f:
                    info = json.load(f)
                break
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.05)
        if not info:
            raise RuntimeError("server did not start")
        self.port = info["port"]
        with open(os.path.join(self.state, "token")) as f:
            self.token = f.read().strip()
        deadline = time.time() + 5
        while time.time() < deadline:  # wait until it accepts connections
            try:
                self.get("/__review__/mtime")
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("server not accepting connections")

    def http(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            return r.status, r.read()
        finally:
            conn.close()

    def get(self, path, headers=None):
        return self.http("GET", path, headers=headers)

    def post(self, path, obj=None, token=None, headers=None):
        hdrs = dict(headers or {})
        hdrs.setdefault("Content-Type", "application/json")
        tok = self.token if token is None else token
        if tok:
            hdrs["X-Review-Token"] = tok
        return self.http("POST", path, body=json.dumps(obj or {}), headers=hdrs)

    def submit(self, annotations):
        status, body = self.post("/__review__/submit",
                                 {"annotations": annotations})
        assert status == 200, body
        return json.loads(body)["round"]

    def state_json(self):
        with open(os.path.join(self.state, "state.json")) as f:
            return json.load(f)

    def threads_json(self):
        with open(os.path.join(self.state, "threads.json")) as f:
            return json.load(f)

    def cli(self, *args, timeout=15):
        return subprocess.run(
            [sys.executable, SERVER, *args, "--state", self.state],
            capture_output=True, text=True, timeout=timeout)

    def close(self):
        with contextlib.suppress(Exception):
            self.proc.kill()
            self.proc.wait(timeout=5)
        shutil.rmtree(self.state, ignore_errors=True)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.docs = tempfile.mkdtemp(prefix="hr-docs-")
        write(self.docs, "index.html", INDEX)
        write(self.docs, "detail.html", DETAIL)
        write(self.docs, "sub/deep.html", DEEP)
        write(self.docs, "style.css", CSS)
        self.rv = Review(self.docs)
        self.addCleanup(self.rv.close)
        self.addCleanup(shutil.rmtree, self.docs, True)

    # ---------- serving & injection ----------

    def test_root_injects_overlay_and_page_vars(self):
        status, body = self.rv.get("/")
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertIn('window.__hrPage="index.html"', text)
        self.assertIn('window.__hrTarget="index.html"', text)
        self.assertIn("/__review__/overlay.js", text)

    def test_sibling_and_subdir_pages_injected(self):
        for path, page in [("/detail.html", "detail.html"),
                           ("/sub/deep.html", "sub/deep.html")]:
            status, body = self.rv.get(path)
            self.assertEqual(status, 200)
            self.assertIn('window.__hrPage="%s"' % page, body.decode())

    def test_asset_served_raw(self):
        status, body = self.rv.get("/style.css")
        self.assertEqual(status, 200)
        self.assertEqual(body.decode(), CSS)

    def test_path_traversal_blocked(self):
        secret = write(os.path.dirname(self.docs), "hr-secret.txt", "s3cret")
        self.addCleanup(os.remove, secret)
        status, body = self.rv.get("/../hr-secret.txt")
        self.assertEqual(status, 404)
        self.assertNotIn(b"s3cret", body)

    # ---------- security ----------

    def test_foreign_host_rejected(self):
        status, _ = self.rv.get("/", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        status, _ = self.rv.post("/__review__/submit", {},
                                 headers={"Host": "evil.example"})
        self.assertEqual(status, 403)

    def test_post_requires_token(self):
        status, _ = self.rv.post("/__review__/submit", {}, token="")
        self.assertEqual(status, 403)
        status, _ = self.rv.post("/__review__/submit", {}, token="wrong")
        self.assertEqual(status, 403)

    # ---------- source & mtime ----------

    def test_source_returns_text_and_matching_sha(self):
        status, body = self.rv.get("/__review__/source?page=detail.html")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["text"], DETAIL)
        self.assertEqual(
            d["sha256"], hashlib.sha256(d["text"].encode()).hexdigest())
        status, _ = self.rv.get("/__review__/source?page=missing.html")
        self.assertEqual(status, 404)

    def test_mtime_is_per_page_with_progress_fields(self):
        f = os.path.join(self.docs, "detail.html")
        os.utime(f, (1000000000, 1000000000))
        status, body = self.rv.get("/__review__/mtime?page=detail.html")
        d = json.loads(body)
        self.assertEqual(d["mtime"], 1000000000)
        for k in ("applied", "in_progress", "completed", "rev"):
            self.assertIn(k, d)

    # ---------- rounds, snapshots, ack ----------

    def test_submit_records_round_and_snapshots_referenced_pages(self):
        self.rv.submit([
            {"id": "a1", "kind": "replace",
             "anchor": {"page": "index.html", "type": "text", "quote": "alpha"}},
            {"id": "a2", "kind": "delete",
             "anchor": {"page": "detail.html", "type": "text", "quote": "detail"}},
        ])
        st = self.rv.state_json()
        self.assertEqual(st["round"], 1)
        self.assertEqual(len(st["rounds"][0]["annotations"]), 2)
        snap = os.path.join(self.rv.state, "snap")
        with open(os.path.join(snap, "round-1-index.html")) as f:
            self.assertEqual(f.read(), INDEX)
        with open(os.path.join(snap, "round-1-detail.html")) as f:
            self.assertEqual(f.read(), DETAIL)

    def test_ack_is_monotonic(self):
        self.rv.post("/__review__/ack", {"round": 3})
        self.rv.post("/__review__/ack", {"round": 1})
        self.assertEqual(self.rv.state_json()["applied"], 3)

    def test_concurrent_submit_and_ack_lose_no_rounds(self):
        n = 20
        def submit(i):
            self.rv.submit([{"id": "r%d" % i}])
        def ack(i):
            self.rv.post("/__review__/ack", {"round": i})
        threads = []
        for i in range(1, n + 1):
            threads.append(threading.Thread(target=submit, args=(i,)))
            threads.append(threading.Thread(target=ack, args=(i,)))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        st = self.rv.state_json()
        rounds = sorted(int(r["round"]) for r in st["rounds"])
        self.assertEqual(rounds, list(range(1, n + 1)))
        self.assertEqual(st["round"], n)

    # ---------- wait ----------

    def test_wait_merges_rounds_and_preserves_grouping(self):
        self.rv.submit([{"id": "a1"}, {"id": "a2"}])
        self.rv.submit([{"id": "a3"}])
        out = self.rv.cli("wait", "--since", "0", "--timeout", "3")
        d = json.loads(out.stdout)
        self.assertEqual(d["event"], "submitted")
        self.assertEqual(d["round"], 2)
        self.assertEqual([a["id"] for a in d["annotations"]],
                         ["a1", "a2", "a3"])
        self.assertEqual([(r["round"], len(r["annotations"]))
                          for r in d["rounds"]], [(1, 2), (2, 1)])

    def test_wait_folds_ack_and_times_out(self):
        self.rv.submit([{"id": "a1"}])
        out = self.rv.cli("wait", "--since", "1", "--ack", "1",
                          "--timeout", "1")
        self.assertEqual(json.loads(out.stdout)["event"], "timeout")
        self.assertEqual(self.rv.state_json()["applied"], 1)

    def test_wait_reports_server_gone(self):
        self.rv.proc.kill()
        self.rv.proc.wait(timeout=5)
        out = self.rv.cli("wait", "--since", "0", "--timeout", "5")
        self.assertEqual(json.loads(out.stdout)["event"], "server_gone")

    # ---------- threads ----------

    def test_thread_create_reply_dismiss(self):
        status, body = self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "type": "text", "quote": "alpha"},
            "text": "why alpha?"})
        self.assertEqual(status, 200)
        tid = json.loads(body)["id"]
        self.assertEqual(self.rv.threads_json()["seq"], 1)

        # agent reply via the CLI; leading dash must not parse as a flag
        out = self.rv.cli("reply", "--thread", tid, "--text=-because.")
        self.assertEqual(out.returncode, 0, out.stderr)
        th = self.rv.threads_json()["threads"][0]
        self.assertEqual([m["who"] for m in th["messages"]],
                         ["user", "agent"])
        self.assertEqual(th["messages"][1]["text"], "-because.")
        self.assertEqual(self.rv.threads_json()["seq"], 1)  # agent: no bump

        status, _ = self.rv.post("/__review__/thread/dismiss", {"id": tid})
        self.assertEqual(status, 200)
        out = self.rv.cli("reply", "--thread", tid, "--text=late")
        self.assertNotEqual(out.returncode, 0)

    def test_wait_delivers_comments_event(self):
        self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "type": "text", "quote": "beta"},
            "text": "question"})
        out = self.rv.cli("wait", "--since", "0", "--threads-since", "0",
                          "--timeout", "3")
        d = json.loads(out.stdout)
        self.assertEqual(d["event"], "comments")
        self.assertEqual(d["seq"], 1)
        self.assertEqual(d["live_threads"], 1)
        self.assertEqual(d["pending"], [{"id": "t1", "n": 1,
                                         "page": "index.html"}])
        # transcripts stay in threads.json — the sub-agent reads them there
        self.assertNotIn("threads", d)
        self.assertNotIn("question", out.stdout)

    def test_an_unanswered_thread_is_not_reannounced(self):
        # the cursor only moves forward, so a thread the watcher failed to
        # answer goes quiet — which is why its timeout sweep re-reads
        # threads.json instead of trusting the event stream
        self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "beta"}, "text": "q"})
        d = json.loads(self.rv.cli("wait", "--events", "comments",
                                   "--threads-since", "0",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["seq"], 1)
        d = json.loads(self.rv.cli("wait", "--events", "comments",
                                   "--threads-since", "1",
                                   "--timeout", "1").stdout)
        self.assertEqual(d["event"], "timeout")
        self.assertEqual(
            [t["id"] for t in self.rv.threads_json()["threads"]], ["t1"])

    def test_comments_channel_ignores_a_pending_round(self):
        # the gap this closes: a waiter that also answers to rounds is deaf to
        # comments for the whole span between receiving a round and acking it
        self.rv.submit([{"id": "a1"}])
        self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "beta"}, "text": "q"})
        d = json.loads(self.rv.cli("wait", "--since", "0", "--threads-since",
                                   "0", "--events", "comments",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "comments")
        self.assertEqual([p["id"] for p in d["pending"]], ["t1"])

    def test_rounds_channel_ignores_a_pending_comment(self):
        self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "beta"}, "text": "q"})
        self.rv.submit([{"id": "a1"}])
        d = json.loads(self.rv.cli("wait", "--since", "0", "--threads-since",
                                   "0", "--events", "rounds",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "submitted")
        self.assertEqual(d["round"], 1)

    def test_rounds_channel_times_out_on_comments_alone(self):
        self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "beta"}, "text": "q"})
        d = json.loads(self.rv.cli("wait", "--since", "0", "--threads-since",
                                   "0", "--events", "rounds",
                                   "--timeout", "1").stdout)
        self.assertEqual(d["event"], "timeout")

    def test_finished_names_threads_left_unanswered(self):
        # a comment posted in the moment before Finish can never be answered:
        # the server exits seconds later and `reply` needs it alive. Report it
        # rather than dropping it silently, so the loop can say what was lost.
        answered = json.loads(self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "alpha"},
            "text": "q1"})[1])["id"]
        self.rv.cli("reply", "--thread", answered, "--text=answered")
        self.rv.post("/__review__/thread", {
            "anchor": {"page": "sub/deep.html", "quote": "beta"},
            "text": "last-second question"})
        self.rv.post("/__review__/finish", {})
        for events in ("comments", "rounds"):
            d = json.loads(self.rv.cli("wait", "--events", events, "--since",
                                       "0", "--threads-since", "0",
                                       "--timeout", "3").stdout)
            self.assertEqual(d["event"], "finished", events)
            self.assertEqual([p["id"] for p in d["unanswered"]], ["t2"], events)
            self.assertEqual(d["unanswered"][0]["page"], "sub/deep.html")

    def test_finished_reports_no_unanswered_when_all_replied(self):
        tid = json.loads(self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "alpha"},
            "text": "q"})[1])["id"]
        self.rv.cli("reply", "--thread", tid, "--text=answered")
        self.rv.post("/__review__/finish", {})
        d = json.loads(self.rv.cli("wait", "--events", "comments",
                                   "--threads-since", "0",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["unanswered"], [])

    def test_finished_counts_a_loop_owned_thread_as_unanswered(self):
        # an ask card the user never answered is lost the same way
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.cli("ask", "--annotation", "a1", "--text=which reading?")
        self.rv.post("/__review__/thread", {"id": "t1", "text": "option 2"})
        self.rv.post("/__review__/finish", {})
        d = json.loads(self.rv.cli("wait", "--events", "rounds", "--since", "1",
                                   "--asks-since", "1",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "finished")
        self.assertEqual(d["unanswered"][0]["owner"], "loop")

    def test_comments_channel_still_reports_finished(self):
        # so the comments loop can shut itself down instead of hanging until
        # the server exits and it sees server_gone
        self.rv.post("/__review__/finish", {})
        d = json.loads(self.rv.cli("wait", "--since", "0", "--events",
                                   "comments", "--timeout", "3").stdout)
        self.assertEqual(d["event"], "finished")

    # ---------- ask / defer ----------

    def test_ask_opens_loop_owned_thread_on_the_annotation_anchor(self):
        self.rv.submit([{"id": "a1", "kind": "insert", "note": "FY23",
                         "anchor": {"page": "index.html", "type": "element",
                                    "tag": "th", "snippet": "<th>Q2</th>"}}])
        out = self.rv.cli("ask", "--annotation", "a1",
                          "--text=1) qualify both headers 2) group header")
        self.assertEqual(out.returncode, 0, out.stderr)
        t = self.rv.threads_json()["threads"][0]
        self.assertEqual(t["owner"], "loop")
        self.assertEqual(t["annotation"], "1:a1")
        self.assertEqual(t["anchor"]["snippet"], "<th>Q2</th>")
        self.assertEqual([m["who"] for m in t["messages"]], ["agent"])
        # an agent-authored message must not look like something to answer
        self.assertEqual(self.rv.threads_json()["seq"], 0)

    def test_ask_rejects_unknown_annotation(self):
        out = self.rv.cli("ask", "--annotation", "nope", "--text=hello")
        self.assertNotEqual(out.returncode, 0)

    def test_ask_reply_reaches_the_loop_on_the_rounds_channel(self):
        # the loop owns `ask` cards, and it is waiting on `rounds` while a
        # round is in flight — that is where the answer has to arrive
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.cli("ask", "--annotation", "a1", "--text=which reading?")
        self.rv.post("/__review__/thread", {"id": "t1", "text": "option 2"})
        d = json.loads(self.rv.cli("wait", "--events", "rounds", "--since", "1",
                                   "--asks-since", "0",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "asks")
        self.assertEqual(d["ask_seq"], 1)
        self.assertEqual(d["pending"][0]["owner"], "loop")
        self.assertEqual(d["pending"][0]["annotation"], "1:a1")
        # transcripts stay in threads.json here too
        self.assertNotIn("option 2", self.rv.cli(
            "wait", "--events", "rounds", "--since", "1", "--asks-since", "0",
            "--timeout", "3").stdout)

    def test_ask_reply_does_not_wake_the_comments_channel(self):
        # the watcher must not answer a question the loop asked: its reply
        # would be an instruction about an edit, which the watcher cannot make
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.cli("ask", "--annotation", "a1", "--text=which reading?")
        self.rv.post("/__review__/thread", {"id": "t1", "text": "option 2"})
        d = json.loads(self.rv.cli("wait", "--events", "comments",
                                   "--threads-since", "0",
                                   "--timeout", "1").stdout)
        self.assertEqual(d["event"], "timeout")
        th = self.rv.threads_json()
        self.assertEqual(th["ask_seq"], 1)
        self.assertEqual(th["seq"], 0)  # counters move independently

    def test_ask_reply_is_delivered_before_finished(self):
        # answering the card and immediately clicking Finish must still
        # unblock the deferred annotation
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.cli("ask", "--annotation", "a1", "--text=which reading?")
        self.rv.post("/__review__/thread", {"id": "t1", "text": "option 2"})
        self.rv.post("/__review__/finish", {})
        d = json.loads(self.rv.cli("wait", "--events", "rounds", "--since", "1",
                                   "--asks-since", "0",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "asks")
        d = json.loads(self.rv.cli("wait", "--events", "rounds", "--since", "1",
                                   "--asks-since", "1",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "finished")

    # ---------- escalate ----------

    def test_escalate_moves_a_thread_from_the_watcher_to_the_loop(self):
        tid = json.loads(self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "beta"},
            "text": "drop this paragraph"})[1])["id"]
        # before: the watcher's channel owns it
        d = json.loads(self.rv.cli("wait", "--events", "comments",
                                   "--threads-since", "0",
                                   "--timeout", "3").stdout)
        self.assertEqual([p["id"] for p in d["pending"]], [tid])
        self.assertNotIn("owner", d["pending"][0])

        out = self.rv.cli("escalate", "--thread", tid,
                          "--text=asks for a document change")
        self.assertEqual(out.returncode, 0, out.stderr)
        t = self.rv.threads_json()["threads"][0]
        self.assertEqual(t["owner"], "loop")
        self.assertEqual(t["escalation"], "asks for a document change")

        # after: it surfaces on the loop's channel and leaves the watcher's,
        # even though the user message that bumped seq predates the flag
        d = json.loads(self.rv.cli("wait", "--events", "rounds", "--since", "0",
                                   "--asks-since", "0",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "asks")
        self.assertEqual([p["id"] for p in d["pending"]], [tid])
        d = json.loads(self.rv.cli("wait", "--events", "comments",
                                   "--threads-since", "0",
                                   "--timeout", "1").stdout)
        self.assertEqual(d["event"], "timeout")

    def test_escalate_rejects_unknown_thread(self):
        out = self.rv.cli("escalate", "--thread", "t99", "--text=nope")
        self.assertNotEqual(out.returncode, 0)

    def test_release_hands_a_thread_back_to_the_watcher(self):
        tid = json.loads(self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "beta"},
            "text": "drop this paragraph"})[1])["id"]
        self.rv.cli("escalate", "--thread", tid, "--text=wants an edit")
        self.rv.cli("reply", "--thread", tid, "--text=done, removed it")
        out = self.rv.cli("escalate", "--thread", tid, "--release")
        self.assertEqual(out.returncode, 0, out.stderr)
        t = self.rv.threads_json()["threads"][0]
        self.assertNotIn("owner", t)
        self.assertNotIn("escalation", t)
        # the next user message goes to the watcher, not the loop
        self.rv.post("/__review__/thread", {"id": tid, "text": "why though?"})
        d = json.loads(self.rv.cli("wait", "--events", "comments",
                                   "--threads-since", "1",
                                   "--timeout", "3").stdout)
        self.assertEqual(d["event"], "comments")
        self.assertEqual([p["id"] for p in d["pending"]], [tid])
        d = json.loads(self.rv.cli("wait", "--events", "rounds", "--since", "0",
                                   "--asks-since", "1",
                                   "--timeout", "1").stdout)
        self.assertEqual(d["event"], "timeout")

    def test_ask_card_cannot_be_released(self):
        # an ask card is the loop's by construction; handing it to the watcher
        # would invite a reply the watcher has no way to act on
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.cli("ask", "--annotation", "a1", "--text=which reading?")
        out = self.rv.cli("escalate", "--thread", "t1", "--release")
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(self.rv.threads_json()["threads"][0]["owner"], "loop")

    def test_deferred_item_is_neither_completed_nor_in_progress(self):
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}},
                        {"id": "a2", "anchor": {"page": "index.html"}}])
        self.rv.cli("ack", "--round", "1", "--defer", "a2")
        d = json.loads(self.rv.get("/__review__/mtime")[1])
        self.assertEqual(d["completed"], 1)
        self.assertEqual(d["in_progress"], 0)
        self.assertEqual(d["deferred"], ["1:a2"])
        # resolving it once applied puts it back in the completed count
        self.rv.cli("ack", "--round", "1", "--resolve", "a2")
        d = json.loads(self.rv.get("/__review__/mtime")[1])
        self.assertEqual(d["completed"], 2)
        self.assertEqual(d["deferred"], [])

    def test_defer_does_not_collide_across_rounds(self):
        # the overlay numbers annotations per round, so "a1" exists in every
        # round; an unqualified deferral would blank the wrong card
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.cli("ack", "--round", "1", "--defer", "a1")
        d = json.loads(self.rv.get("/__review__/mtime")[1])
        self.assertEqual(d["deferred"], ["1:a1"])
        self.assertEqual(d["completed"], 0)   # round 1's only item is deferred
        self.assertEqual(d["in_progress"], 1)  # round 2's a1 is untouched
        # and the second round's item can be deferred independently
        self.rv.cli("ack", "--round", "2", "--defer", "a1")
        d = json.loads(self.rv.get("/__review__/mtime")[1])
        self.assertEqual(sorted(d["deferred"]), ["1:a1", "2:a1"])

    def test_ask_targets_the_newest_round_or_the_named_one(self):
        self.rv.submit([{"id": "a1", "kind": "insert",
                         "anchor": {"page": "index.html", "snippet": "<old>"}}])
        self.rv.submit([{"id": "a1", "kind": "delete",
                         "anchor": {"page": "index.html", "snippet": "<new>"}}])
        self.rv.cli("ask", "--annotation", "a1", "--text=which?")
        t = self.rv.threads_json()["threads"][-1]
        self.assertEqual(t["annotation"], "2:a1")
        self.assertEqual(t["anchor"]["snippet"], "<new>")
        self.rv.cli("ask", "--annotation", "a1", "--round", "1", "--text=which?")
        t = self.rv.threads_json()["threads"][-1]
        self.assertEqual(t["annotation"], "1:a1")
        self.assertEqual(t["anchor"]["snippet"], "<old>")

    def test_wait_carries_defer_with_the_ack(self):
        self.rv.submit([{"id": "a1", "anchor": {"page": "index.html"}}])
        self.rv.cli("wait", "--events", "rounds", "--since", "1", "--ack", "1",
                    "--defer", "a1", "--timeout", "1")
        self.assertEqual(self.rv.state_json()["deferred"], ["1:a1"])
        self.assertEqual(self.rv.state_json()["applied"], 1)

    def test_pending_excludes_answered_threads(self):
        answered = json.loads(self.rv.post("/__review__/thread", {
            "anchor": {"page": "index.html", "quote": "beta"},
            "text": "q1"})[1])["id"]
        waiting = json.loads(self.rv.post("/__review__/thread", {
            "anchor": {"page": "sub/deep.html", "quote": "gamma"},
            "text": "q2"})[1])["id"]
        self.rv.cli("reply", "--thread", answered, "--text=answered")
        d = json.loads(self.rv.cli("wait", "--since", "0", "--threads-since",
                                   "0", "--timeout", "3").stdout)
        self.assertEqual(d["live_threads"], 2)
        self.assertEqual([p["id"] for p in d["pending"]], [waiting])
        self.assertEqual(d["pending"][0]["page"], "sub/deep.html")

    # ---------- finish ----------

    def test_finish_delivers_pending_round_first_then_exits(self):
        self.rv.submit([{"id": "a1"}])
        status, _ = self.rv.post("/__review__/finish", {})
        self.assertEqual(status, 200)
        out = self.rv.cli("wait", "--since", "0", "--timeout", "3")
        self.assertEqual(json.loads(out.stdout)["event"], "submitted")
        out = self.rv.cli("wait", "--since", "1", "--timeout", "3")
        self.assertEqual(json.loads(out.stdout)["event"], "finished")
        self.rv.proc.wait(timeout=5)  # server exits shortly after finish
        self.assertIsNotNone(self.rv.proc.poll())

    # ---------- revert ----------

    def test_revert_restores_pre_round_files(self):
        self.rv.submit([
            {"id": "a1", "kind": "replace",
             "anchor": {"page": "index.html", "type": "text", "quote": "alpha"}},
            {"id": "a2", "kind": "replace",
             "anchor": {"page": "detail.html", "type": "text", "quote": "detail"}},
        ])
        write(self.docs, "index.html", INDEX.replace("alpha", "ALPHA"))
        write(self.docs, "detail.html", DETAIL.replace("detail", "DETAIL"))
        out = self.rv.cli("revert", "--round", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        with open(os.path.join(self.docs, "index.html")) as f:
            self.assertEqual(f.read(), INDEX)
        with open(os.path.join(self.docs, "detail.html")) as f:
            self.assertEqual(f.read(), DETAIL)

    def test_revert_unknown_round_fails(self):
        out = self.rv.cli("revert", "--round", "9")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("no such round", out.stderr)


class UrlStaleTest(unittest.TestCase):
    def test_url_refuses_dead_server_json(self):
        state = tempfile.mkdtemp(prefix="hr-state-")
        self.addCleanup(shutil.rmtree, state, True)
        with open(os.path.join(state, "server.json"), "w") as f:
            json.dump({"url": "http://localhost:9999", "port": 9999,
                       "file": "/nonexistent", "pid": 999999999}, f)
        out = subprocess.run(
            [sys.executable, SERVER, "url", "--state", state,
             "--timeout", "1"],
            capture_output=True, text=True, timeout=15)
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("9999", out.stdout)


if __name__ == "__main__":
    unittest.main()
