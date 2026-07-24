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
        self.assertEqual(d["threads"][0]["messages"][0]["text"], "question")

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

    # ---------- plan ----------

    def test_plan_cli_partitions_unapplied_round(self):
        self.rv.submit([
            {"id": "a1", "kind": "replace", "note": "fix copy",
             "anchor": {"page": "index.html", "type": "text",
                        "src": {"matches": 1, "start": 3, "end": 8}}},
            {"id": "a2", "kind": "delete",
             "anchor": {"page": "index.html", "type": "text",
                        "src": {"matches": 1, "start": 20, "end": 24}}},
            {"id": "a3", "kind": "insert", "note": "add a footer",
             "anchor": {"page": "detail.html", "type": "element",
                        "src": {"matches": 1, "start": 0, "end": 4, "pin": True}}},
            {"id": "a4", "kind": "replace", "note": "rewrite generated caption",
             "anchor": {"page": "sub/deep.html", "type": "text",
                        "src": {"matches": 0}}},
        ])
        out = self.rv.cli("plan", "--since", "0")
        self.assertEqual(out.returncode, 0, out.stderr)
        plan = json.loads(out.stdout)
        self.assertEqual(plan["annotations"], 4)
        # index + detail run concurrently; the runtime-only replace does not
        self.assertEqual(sorted(plan["subagent_pages"]),
                         ["detail.html", "index.html"])
        self.assertEqual(plan["main_agent_pages"], ["sub/deep.html"])
        self.assertEqual(plan["parallel_lanes"], 2)

    def test_plan_cli_since_skips_applied_rounds(self):
        self.rv.submit([{"id": "old", "kind": "delete",
                         "anchor": {"page": "index.html",
                                    "src": {"matches": 1, "start": 0, "end": 4}}}])
        self.rv.submit([{"id": "new", "kind": "insert",
                         "anchor": {"page": "detail.html",
                                    "src": {"matches": 1, "start": 0, "end": 4}}}])
        plan = json.loads(self.rv.cli("plan", "--since", "1").stdout)
        self.assertEqual(plan["annotations"], 1)
        self.assertEqual([a["id"] for l in plan["lanes"]
                          for a in l["annotations"]], ["new"])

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


class PlanUnitTest(unittest.TestCase):
    """The partitioning logic in isolation (pure functions, no server)."""

    def setUp(self):
        sys.path.insert(0, ROOT)
        import server
        self.server = server

    def test_resolved_vs_unresolved_anchors(self):
        r = self.server.annotation_resolved
        self.assertTrue(r({"anchor": {"src": {"matches": 1, "start": 3, "end": 8}}}))
        self.assertFalse(r({"anchor": {"src": {"matches": 0}}}))  # runtime-only
        self.assertFalse(r({"anchor": {"src": {"starts": [1, 9]}}}))  # ambiguous
        self.assertFalse(r({"anchor": {}}))  # no src -> search fallback

    def test_one_lane_per_file(self):
        lanes = self.server.plan_lanes([
            {"id": "a1", "kind": "delete",
             "anchor": {"page": "a.html", "src": {"matches": 1, "start": 0, "end": 4}}},
            {"id": "a2", "kind": "replace",
             "anchor": {"page": "a.html", "src": {"matches": 1, "start": 9, "end": 12}}},
            {"id": "a3", "kind": "insert",
             "anchor": {"page": "b.html", "src": {"matches": 1, "start": 0, "end": 4}}},
        ], "a.html")
        self.assertEqual([l["page"] for l in lanes], ["a.html", "b.html"])
        self.assertEqual(lanes[0]["count"], 2)
        self.assertTrue(all(l["strategy"] == "subagent" for l in lanes))

    def test_destructive_edit_on_fuzzy_anchor_stays_with_orchestrator(self):
        [lane] = self.server.plan_lanes([
            {"id": "x", "kind": "delete",
             "anchor": {"page": "p.html", "src": {"matches": 0}}}], "p.html")
        self.assertEqual(lane["strategy"], "main-agent")
        self.assertTrue(lane["annotations"][0]["needs_confirmation"])

    def test_insert_on_fuzzy_anchor_is_not_destructive(self):
        # an unresolved insert needs judgment, but is not a blind destroy, so
        # it does not by itself force the whole lane onto the orchestrator
        [lane] = self.server.plan_lanes([
            {"id": "x", "kind": "insert",
             "anchor": {"page": "p.html", "src": {"matches": 0}}}], "p.html")
        self.assertEqual(lane["strategy"], "subagent")
        self.assertEqual(lane["complexity"], "needs-judgment")

    def test_no_annotations(self):
        plan = self.server.build_plan([], "x.html")
        self.assertEqual(plan["parallel_lanes"], 0)
        self.assertEqual(plan["lanes"], [])
        self.assertIn("No unapplied", plan["summary"])

    def test_shared_design_flagged_only_across_files(self):
        anns = [
            {"id": "a1", "kind": "custom", "note": "keep the palette consistent",
             "anchor": {"page": "a.html", "src": {"matches": 1, "start": 0, "end": 4}}},
            {"id": "a2", "kind": "insert", "note": "add a note",
             "anchor": {"page": "b.html", "src": {"matches": 1, "start": 0, "end": 4}}},
        ]
        self.assertEqual(self.server.build_plan(anns, "a.html")["coordinate_first"],
                         ["a1"])
        # same signal, single file: nothing to coordinate across
        one = [dict(anns[0]), dict(anns[1], anchor={"page": "a.html",
               "src": {"matches": 1, "start": 9, "end": 12}})]
        self.assertEqual(self.server.build_plan(one, "a.html")["coordinate_first"], [])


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
