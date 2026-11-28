#!/usr/bin/env python3
"""Tests for tail_progress.py. Run: python3 scripts/test_tail_progress.py -v"""
import contextlib, io, json, os, stat, sys, tempfile, unittest
import unittest.mock
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tail_progress as tp

T0 = "2026-07-18T10:00:00.000Z"
T1 = "2026-07-18T10:05:00.000Z"
T2 = "2026-07-18T10:12:00.000Z"
T3 = "2026-07-18T10:20:00.000Z"
T4 = "2026-07-18T10:30:00.000Z"


def todo_entry(ts, todos, mid="m-todo"):
    """Assistant entry with one TodoWrite tool_use — the shape verified live 2026-07-18."""
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": mid, "usage": {},
                        "content": [{"type": "tool_use", "id": "tu-" + mid,
                                     "name": "TodoWrite", "input": {"todos": todos}}]}}


def dispatch_entry(ts, tool_id, description, name="Agent", model=None, background=None):
    inp = {"description": description, "prompt": "..."}
    if model is not None:
        inp["model"] = model
    if background is not None:
        inp["run_in_background"] = background
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": "m-" + tool_id, "usage": {},
                        "content": [{"type": "tool_use", "id": tool_id, "name": name,
                                     "input": inp}]}}


def result_entry(ts, tool_id):
    return {"type": "user", "timestamp": ts,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                     "content": "done"}]}}


def ack_result_entry(ts, tool_id):
    """Background-dispatch launch acknowledgment (shape verified live 2026-08-15,
    docs/reviews/2026-08-16-macos-run-forensics.md): means 'launched', never 'finished'."""
    return {"type": "user", "timestamp": ts,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                     "content": "Async agent launched successfully. "
                                                "(internal metadata) agentId: a38211c56e7a"}]}}


def notification_entry(ts, tool_id, status="completed"):
    """Background agent completion: plain-user entry, message.content is a STRING."""
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content":
                        "<task-notification>\n<task-id>t-x</task-id>\n"
                        "<tool-use-id>%s</tool-use-id>\n<status>%s</status>\n"
                        "<summary>Agent finished</summary>\n</task-notification>"
                        % (tool_id, status)}}


def artifact_entry(ts, file_path, description="WhenDone progress monitor"):
    """D4: the model's OWN Artifact tool_use — the publish backstop's evidence."""
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": "m-art-" + ts, "usage": {},
                        "content": [{"type": "tool_use", "id": "tu-art-" + ts,
                                     "name": "Artifact",
                                     "input": {"file_path": file_path,
                                               "description": description}}]}}


def iso(s):
    return tp.token_usage.parse_ts(s).isoformat()


def notif_body(task_id, tool_id, status="completed", summary="Agent finished"):
    """<task-notification> body, shape from issue #1 (2026-09-28 run)."""
    return ("<task-notification>\n<task-id>%s</task-id>\n"
            "<tool-use-id>%s</tool-use-id>\n<status>%s</status>\n"
            "<summary>%s</summary>\n</task-notification>"
            % (task_id, tool_id, status, summary))


def enqueue_entry(ts, content, operation="enqueue"):
    """queue-operation entry: every <task-notification> is enqueued, whether or
    not it is later also delivered as a type:"user" entry (issue #1)."""
    return {"type": "queue-operation", "timestamp": ts,
            "operation": operation, "content": content}


def queued_attachment_entry(ts, content):
    """Mid-turn delivery of a queued notification; duplicates the enqueue."""
    return {"type": "attachment", "timestamp": ts,
            "attachment": {"type": "queued_command", "prompt": content}}


def user_notification_entry(ts, content):
    """Turn-starting delivery: a type:"user" string entry with task-notification origin."""
    return {"type": "user", "timestamp": ts, "origin": {"kind": "task-notification"},
            "message": {"role": "user", "content": content}}


def long_ack_result_entry(ts, tool_id, agent_id):
    """Real launch acks run ~9.7k chars with the agentId near char 2,600 -- far
    past the 120-char stored prefix (measured 2026-09-28). agent_id=None omits it."""
    text = ("Async agent launched successfully. (This tool result is internal) "
            + "x" * 2500
            + (" agentId: %s " % agent_id if agent_id else " ")
            + "y" * 7000)
    return {"type": "user", "timestamp": ts,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                     "content": [{"type": "text", "text": text}]}]}}


def sendmessage_entry(ts, tool_id, to):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": "m-" + tool_id, "usage": {},
                        "content": [{"type": "tool_use", "id": tool_id,
                                     "name": "SendMessage",
                                     "input": {"to": to, "message": "..."}}]}}


def resume_result_entry(ts, tool_id, agent_id):
    """SendMessage resume result, shape from issue #1."""
    return {"type": "user", "timestamp": ts,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                     "content": json.dumps({
                                         "success": True,
                                         "message": "Resuming agent %s" % agent_id,
                                         "resumedAgentId": agent_id})}]}}


def handback_entry(ts, agent_id):
    """Opus 5.5+ SubagentHandback delivery (issue #1). The body is prose the
    tailer must never read -- the sentinel lets tests prove it."""
    return {"type": "user", "timestamp": ts,
            "origin": {"kind": "peer", "from": agent_id, "senderTaskId": agent_id,
                       "handback": True, "body": "SENTINEL-REPORT-PROSE"},
            "message": {"role": "user", "content":
                        "Another Claude session sent a message:\n"
                        '<agent-message from="%s">\n[Subagent hand-back] '
                        "SENTINEL-REPORT-PROSE</agent-message>" % agent_id}}


def item(content, status):
    return {"content": content, "status": status, "activeForm": content}


def write_jsonl(path, entries):
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")


_MODULE_CALIB = None


def setUpModule():
    """No test in this module may ever touch the real ~/.claude/whendone-data
    (append_calibration honors WHENDONE_DATA_DIR). Classes that need their own
    isolated dir re-point the var in setUp and restore THIS default in tearDown."""
    global _MODULE_CALIB
    _MODULE_CALIB = tempfile.TemporaryDirectory()
    os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name


def tearDownModule():
    os.environ.pop("WHENDONE_DATA_DIR", None)
    _MODULE_CALIB.cleanup()


class NormalizeTest(unittest.TestCase):
    def test_casefold_and_whitespace(self):
        self.assertEqual(tp.normalize("  Build   the Tailer "), "build the tailer")

    def test_strips_one_leading_ordinal(self):
        for raw in ("3. Build tailer", "3) Build tailer", "3: Build tailer",
                    "Task 3: Build tailer", "task 12. Build tailer"):
            self.assertEqual(tp.normalize(raw), "build tailer", raw)

    def test_non_string_is_empty(self):
        self.assertEqual(tp.normalize(None), "")
        self.assertEqual(tp.normalize(7), "")


class NameIndexTest(unittest.TestCase):
    def test_maps_names_and_marks_duplicates_ambiguous(self):
        tasks = [{"nr": 1, "name": "Alpha"}, {"nr": 2, "name": "Beta"},
                 {"nr": 3, "name": "alpha"}]
        idx = tp.name_index(tasks)
        self.assertIsNone(idx["alpha"])      # duplicate → ambiguous → unmatchable
        self.assertEqual(idx["beta"], 2)

    def test_skips_malformed_tasks(self):
        idx = tp.name_index([{"nr": 1}, "junk", {"name": "x", "nr": 4}])
        self.assertEqual(idx, {"x": 4})


class ExtractEventsTest(unittest.TestCase):
    def test_extracts_todos_dispatch_result_in_ts_order(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, [
                result_entry(T2, "tu-9"),                       # out of order on disk
                todo_entry(T0, [item("Alpha", "in_progress")]),
                dispatch_entry(T1, "tu-9", "Beta"),
                "{not json",                                    # skipped, no exception
                json.dumps({"type": "assistant", "message": {}}),  # no timestamp -> skipped
            ])
            events, last_ts = tp.extract_events([p])
            self.assertEqual([k for _, k, _ in events], ["todos", "dispatch", "result"])
            self.assertEqual(events[0][2][0]["content"], "Alpha")
            self.assertEqual(events[1][2]["description"], "Beta")
            self.assertEqual(events[2][2]["tool_use_id"], "tu-9")
            self.assertEqual(last_ts, tp.token_usage.parse_ts(T2))

    def test_task_tool_name_also_matches(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, [dispatch_entry(T0, "tu-1", "X", name="Task")])
            events, _ = tp.extract_events([p])
            self.assertEqual(events[0][1], "dispatch")

    def test_dispatch_model_passthrough_and_non_string_guard(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, [
                dispatch_entry(T0, "tu-1", "X", model="sonnet"),
                dispatch_entry(T1, "tu-2", "Y", model=True),   # non-string -> None
            ])
            events, _ = tp.extract_events([p])
            self.assertEqual(events[0][2]["model"], "sonnet")
            self.assertIsNone(events[1][2]["model"])

    def test_missing_file_yields_nothing(self):
        events, last_ts = tp.extract_events(["/nonexistent/x.jsonl"])
        self.assertEqual(events, [])
        self.assertIsNone(last_ts)

    def test_extracts_artifact_tool_use(self):
        # D4: the model's own Artifact publish is now observable evidence, not
        # just an instruction the model follows silently.
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, [artifact_entry(T0, "/tmp/out/artifact.html", "WhenDone progress monitor")])
            events, _ = tp.extract_events([p])
            self.assertEqual(events[0][1], "artifact")
            self.assertEqual(events[0][2], {"file_path": "/tmp/out/artifact.html",
                                            "description": "WhenDone progress monitor"})


def taskcreate_entry(ts, tool_id, subject):
    """Assistant entry with one TaskCreate tool_use — the harness's TodoWrite
    successor; shape verified live 2026-08-13 (agent-orchestra transcript)."""
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": "m-" + tool_id, "usage": {},
                        "content": [{"type": "tool_use", "id": tool_id, "name": "TaskCreate",
                                     "input": {"subject": subject, "description": "...",
                                               "activeForm": subject}}]}}


def taskcreate_result(ts, tool_id, task_id, subject):
    return {"type": "user", "timestamp": ts,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                     "content": "Task #%s created successfully: %s"
                                                % (task_id, subject)}]}}


def taskupdate_entry(ts, task_id, status, mid="m-tu"):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": mid, "usage": {},
                        "content": [{"type": "tool_use", "id": "tu-" + mid,
                                     "name": "TaskUpdate",
                                     "input": {"taskId": task_id, "status": status}}]}}


class TaskToolsSynthesisTest(unittest.TestCase):
    """TaskCreate/TaskUpdate (the TodoWrite successor in newer harnesses) must
    synthesize the same 'todos' snapshot events the rest of the pipeline
    consumes — observe/observe_c/mirror_c stay untouched."""

    def _extract(self, entries):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, entries)
            events, _ = tp.extract_events([p])
        return events

    def test_create_bind_update_synthesizes_snapshots(self):
        events = self._extract([
            taskcreate_entry(T0, "tc-1", "Alpha"),
            taskcreate_result(T0, "tc-1", "1", "Alpha"),
            taskcreate_entry(T0, "tc-2", "Beta"),
            taskcreate_result(T0, "tc-2", "2", "Beta"),
            taskupdate_entry(T1, "1", "in_progress", mid="u1"),
            taskupdate_entry(T2, "1", "completed", mid="u2"),
        ])
        kinds = {k for _, k, _ in events}
        self.assertNotIn("taskcreate", kinds)
        self.assertNotIn("taskupdate", kinds)
        snaps = [p for _, k, p in events if k == "todos"]
        # bind-time snapshots expose pending items (total visible before any start)
        self.assertEqual(snaps[0], [{"content": "Alpha", "status": "pending"}])
        self.assertEqual(snaps[-1], [{"content": "Alpha", "status": "completed"},
                                     {"content": "Beta", "status": "pending"}])

    def test_unparseable_result_binds_in_creation_order(self):
        events = self._extract([
            taskcreate_entry(T0, "tc-1", "Alpha"),
            result_entry(T0, "tc-1"),                      # content "done", no "#N"
            taskupdate_entry(T1, "1", "in_progress", mid="u1"),
        ])
        snaps = [p for _, k, p in events if k == "todos"]
        self.assertEqual(snaps[-1], [{"content": "Alpha", "status": "in_progress"}])

    def test_unknown_status_and_unknown_task_are_ignored(self):
        events = self._extract([
            taskcreate_entry(T0, "tc-1", "Alpha"),
            taskcreate_result(T0, "tc-1", "1", "Alpha"),
            taskupdate_entry(T1, "1", "deleted", mid="u1"),   # unknown status
            taskupdate_entry(T1, "9", "completed", mid="u2"),  # unknown taskId
        ])
        snaps = [p for _, k, p in events if k == "todos"]
        self.assertEqual(snaps[-1], [{"content": "Alpha", "status": "pending"}])

    def test_result_content_as_block_list_binds_too(self):
        entry = taskcreate_result(T0, "tc-1", "1", "Alpha")
        block = entry["message"]["content"][0]
        block["content"] = [{"type": "text", "text": block["content"]}]
        events = self._extract([
            taskcreate_entry(T0, "tc-1", "Alpha"), entry,
            taskupdate_entry(T1, "1", "completed", mid="u1"),
        ])
        snaps = [p for _, k, p in events if k == "todos"]
        self.assertEqual(snaps[-1], [{"content": "Alpha", "status": "completed"}])

    def test_source_c_mirrors_task_tool_job_end_to_end(self):
        env = SyncEnv([
            taskcreate_entry(T0, "tc-1", "collect inputs"),
            taskcreate_result(T0, "tc-1", "1", "collect inputs"),
            taskcreate_entry(T0, "tc-2", "write summary"),
            taskcreate_result(T0, "tc-2", "2", "write summary"),
            taskupdate_entry(T1, "1", "in_progress", mid="u1"),
            taskupdate_entry(T2, "1", "completed", mid="u2"),
            taskupdate_entry(T2, "2", "in_progress", mid="u3"),
        ], mkstate(source="c", tasks=[], originalTotalMin=None))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            st = env.state()
            self.assertEqual([(t["name"], t["status"]) for t in st["tasks"]],
                             [("collect inputs", "done"), ("write summary", "running")])
            ev = [l for l in lines if l["event"] == "progress"][-1]
            self.assertEqual((ev["done"], ev["total"]), (1, 2))
        finally:
            env.cleanup()

    def test_source_a_observe_sees_task_tool_checkpoints(self):
        events = self._extract([
            taskcreate_entry(T0, "tc-1", "Task 1: build tailer"),
            taskcreate_result(T0, "tc-1", "1", "Task 1: build tailer"),
            taskupdate_entry(T1, "1", "in_progress", mid="u1"),
            taskupdate_entry(T2, "1", "completed", mid="u2"),
        ])
        obs = tp.observe(events, tp.name_index([{"nr": 1, "name": "build tailer"}]))
        self.assertEqual(obs[1]["startedAt"], tp.token_usage.parse_ts(T1).isoformat())
        self.assertEqual(obs[1]["todoFinishedAt"], tp.token_usage.parse_ts(T2).isoformat())
        self.assertTrue(obs[1]["todoSeen"])       # D1: TaskUpdate closes, same as TodoWrite


def mkstate(**kw):
    d = {"job": "demo job", "jobId": "20260718T0900", "planFile": None,
         "artifactUrl": None, "artifactFile": None,
         "startedAt": "2026-07-18T09:00:00+00:00", "sessionIds": ["sidA"],
         "originalTotalMin": 30, "pausedAt": None, "pausedTotalMin": 0,
         "resumedAt": None, "status": "running", "publish": True,
         "etaAlertSent": False, "source": "a", "tasks": []}
    d.update(kw)
    return d


def mktask(nr=1, **kw):
    d = {"nr": nr, "name": "task %d" % nr, "category": "testing",
         "rawEstimateMin": 10, "estimateMin": 10, "model": None, "effort": None,
         "group": None, "actualMin": None, "status": "pending",
         "startedAt": None, "finishedAt": None}
    d.update(kw)
    return d


class SyncEnv:
    """Builds a fake <projects-dir>/proj/sidA.jsonl + a state file in a tempdir."""
    def __init__(self, entries, state_dict):
        self.dir = tempfile.TemporaryDirectory()
        root = self.dir.name
        self.projects = os.path.join(root, "projects")
        os.makedirs(os.path.join(self.projects, "proj"))
        write_jsonl(os.path.join(self.projects, "proj", "sidA.jsonl"), entries)
        os.makedirs(os.path.join(root, "repo", ".claude"))
        self.state_path = os.path.join(root, "repo", ".claude", "whendone-state.json")
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(state_dict, f)

    def run_one_shot(self, now="2026-07-18T10:30:00+00:00", extra=()):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tp.main([self.state_path, "--now", now,
                          "--projects-dir", self.projects, *extra])
        lines = [json.loads(l) for l in buf.getvalue().splitlines() if l.strip()]
        return rc, lines

    def state(self):
        with open(self.state_path, encoding="utf-8") as f:
            return json.load(f)

    def cleanup(self):
        self.dir.cleanup()


class MainOnlyAuthorityTest(unittest.TestCase):
    """N5: a subagent's own TodoWrite/dispatch must never drive the lead's tasks;
    subagent files still advance the staleness clock."""

    def _env(self, main_entries, sub_entries):
        env = SyncEnv(main_entries, mkstate(tasks=[mktask(1, name="Alpha")]))
        subdir = os.path.join(env.projects, "proj", "sidA", "subagents")
        os.makedirs(subdir)
        write_jsonl(os.path.join(subdir, "agent-a1.jsonl"), sub_entries)
        return env

    def test_subagent_todo_never_closes_lead_task(self):
        env = self._env([], [todo_entry(T1, [item("Alpha", "in_progress")]),
                             todo_entry(T2, [item("Alpha", "completed")])])
        try:
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["status"], "pending")
        finally:
            env.cleanup()

    def test_subagent_entries_still_feed_last_ts(self):
        mains, subs = None, None
        env = self._env([todo_entry(T0, [item("Alpha", "in_progress")])],
                        [todo_entry(T2, [item("other work", "in_progress")])])
        try:
            mains, subs = tp.transcript_files(env.state(), env.projects)
            self.assertTrue(subs)
            events, last_ts = tp.extract_events(mains, subs)
            self.assertEqual(last_ts, tp.token_usage.parse_ts(T2))
        finally:
            env.cleanup()

    def test_oversized_subagent_file_is_skipped_not_fatal(self):
        env = self._env([todo_entry(T0, [item("Alpha", "in_progress")])], [])
        try:
            big = os.path.join(env.projects, "proj", "sidA", "subagents", "agent-big.jsonl")
            with open(big, "wb") as f:          # sparse: the cap is 200 MB — never
                f.seek(tp.token_usage.MAX_TRANSCRIPT_BYTES)   # write that for real
                f.write(b"x")
            mains, subs = tp.transcript_files(env.state(), env.projects)
            self.assertTrue(subs)
            events, last_ts = tp.extract_events(mains, subs)   # must not raise
            self.assertTrue(events)
        finally:
            env.cleanup()


class MarkerCloseTest(unittest.TestCase):
    """M1/M2/M3: lead-written close markers are todo-equivalent evidence — the
    confirmed-close authority for harnesses that ship no todo tool at all
    (2026-08-22 live run: TodoWrite, TaskCreate and TaskUpdate all absent)."""

    def setUp(self):
        self.calib = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self.calib.name

    def tearDown(self):
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name
        self.calib.cleanup()

    def _write_markers(self, env, objs, raw_lines=()):
        p = os.path.join(os.path.dirname(env.state_path), "whendone-closes.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            for r in raw_lines:
                f.write(r + "\n")
            for o in objs:
                f.write(json.dumps(o) + "\n")

    def test_completed_marker_confirm_closes_task(self):
        env = SyncEnv([dispatch_entry(T1, "tu-1", "Alpha", background=True),
                       notification_entry(T2, "tu-1")],
                      mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            self._write_markers(env, [
                {"task": "Alpha", "status": "in_progress", "ts": T1},
                {"task": "Alpha", "status": "completed", "ts": T3}])
            env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertNotIn("unconfirmed", t)      # confirmed, todo-equivalent
            self.assertEqual(t["finishedAt"], tp.token_usage.parse_ts(T3).isoformat())
            self.assertEqual(t["startedAt"], tp.token_usage.parse_ts(T1).isoformat())
            self.assertIsNotNone(t["actualMin"])    # calibration pipeline ran
        finally:
            env.cleanup()

    def test_marker_upgrades_display_close_and_all_done_fires_immediately(self):
        """Train-puzzle regression: display close + reopen churn with no todo
        authority; a completed marker confirms the close and all-done fires
        WITHOUT waiting out the N3 quiet grace."""
        env = SyncEnv([dispatch_entry(T0, "tu-1", "Alpha", background=True),
                       notification_entry(T1, "tu-1")],
                      mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            # newest transcript ts is T1 (10:05); now 10:12 -> 7 min quiet < 10
            rc, lines = env.run_one_shot(now="2026-07-18T10:12:00+00:00")
            t = env.state()["tasks"][0]
            self.assertTrue(t.get("unconfirmed"))   # display close, held
            self.assertNotIn("all-done", [e.get("event") for e in lines])
            self._write_markers(env, [{"task": "Alpha", "status": "completed",
                                       "ts": T2}])
            rc, lines = env.run_one_shot(now="2026-07-18T10:14:00+00:00")
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertNotIn("unconfirmed", t)
            self.assertEqual(t["finishedAt"], tp.token_usage.parse_ts(T2).isoformat())
            self.assertIn("all-done", [e.get("event") for e in lines])
        finally:
            env.cleanup()

    def test_marker_matching_uses_normalize(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            self._write_markers(env, [{"task": "  task 1:  ALPHA ",
                                       "status": "completed", "ts": T1}])
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["status"], "done")
        finally:
            env.cleanup()

    def test_malformed_unknown_and_stale_lines_are_skipped(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            self._write_markers(env, [
                {"task": "NoSuchTask", "status": "completed", "ts": T1},
                {"task": "Alpha", "status": "paused", "ts": T1},       # bad status
                {"task": "Alpha", "status": "completed"},              # no ts
                # stale: before the job's startedAt (09:00Z) -> M3 guard
                {"task": "Alpha", "status": "completed",
                 "ts": "2026-07-17T10:00:00.000Z"},
            ], raw_lines=["not json at all", '{"task": 3}'])
            rc, lines = env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["status"], "pending")
        finally:
            env.cleanup()

    def test_oversized_marker_file_skipped_silently(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            p = os.path.join(os.path.dirname(env.state_path),
                             "whendone-closes.jsonl")
            with open(p, "wb") as f:                 # sparse: never write 1 MB
                f.seek(tp.MARKER_MAX_BYTES)
                f.write(b"x")
            rc, lines = env.run_one_shot()           # must not raise
            self.assertEqual(env.state()["tasks"][0]["status"], "pending")
        finally:
            env.cleanup()

    def test_markers_apply_even_when_tail_unavailable(self):
        """Visibility never blocks the work: an oversized MAIN transcript kills
        the tail, but marker evidence still closes the task."""
        env = SyncEnv([], mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            main_t = os.path.join(env.projects, "proj", "sidA.jsonl")
            with open(main_t, "wb") as f:            # sparse > transcript cap
                f.seek(tp.token_usage.MAX_TRANSCRIPT_BYTES)
                f.write(b"x")
            self._write_markers(env, [{"task": "Alpha", "status": "completed",
                                       "ts": T1}])
            rc, lines = env.run_one_shot()
            evs = [e.get("event") for e in lines]
            self.assertIn("tail-unavailable", evs)
            self.assertEqual(env.state()["tasks"][0]["status"], "done")
        finally:
            env.cleanup()


class MarkerMissingTest(unittest.TestCase):
    """P3: a dispatch matched a declared task but no in_progress marker/todo
    evidence arrived within tp.MARKER_MISSING_MIN minutes of the dispatch --
    one nudge per task, persisted so repeated one-shots (L3) never re-emit."""

    def test_fires_after_threshold_with_no_evidence(self):
        env = SyncEnv([dispatch_entry(T0, "tu-1", "task 1")],
                      mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:03:01+00:00")
            evs = [l for l in lines if l["event"] == "marker-missing"]
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]["task"], 1)
            self.assertEqual(evs[0]["name"], "task 1")
            self.assertIsNotNone(env.state()["tasks"][0].get("markerMissingNotifiedAt"))
        finally:
            env.cleanup()

    def test_not_emitted_before_threshold(self):
        env = SyncEnv([dispatch_entry(T0, "tu-1", "task 1")],
                      mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:02:59+00:00")
            self.assertEqual([l for l in lines if l["event"] == "marker-missing"], [])
            self.assertIsNone(env.state()["tasks"][0].get("markerMissingNotifiedAt"))
        finally:
            env.cleanup()

    def test_not_emitted_twice_across_one_shot_calls(self):
        env = SyncEnv([dispatch_entry(T0, "tu-1", "task 1")],
                      mkstate(tasks=[mktask(1)]))
        try:
            env.run_one_shot(now="2026-07-18T10:03:01+00:00")
            rc, lines = env.run_one_shot(now="2026-07-18T10:30:00+00:00")
            self.assertEqual([l for l in lines if l["event"] == "marker-missing"], [])
        finally:
            env.cleanup()

    def test_suppressed_by_native_todo_evidence(self):
        env = SyncEnv([dispatch_entry(T0, "tu-1", "task 1"),
                       todo_entry(T0, [item("task 1", "in_progress")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:10:00+00:00")
            self.assertEqual([l for l in lines if l["event"] == "marker-missing"], [])
        finally:
            env.cleanup()

    def test_suppressed_by_marker_evidence(self):
        env = SyncEnv([dispatch_entry(T0, "tu-1", "task 1")],
                      mkstate(tasks=[mktask(1)]))
        try:
            p = os.path.join(os.path.dirname(env.state_path), "whendone-closes.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"task": "task 1", "status": "in_progress",
                                    "ts": T0}) + "\n")
            rc, lines = env.run_one_shot(now="2026-07-18T10:10:00+00:00")
            self.assertEqual([l for l in lines if l["event"] == "marker-missing"], [])
        finally:
            env.cleanup()

    def test_fails_soft_with_malformed_task_entries(self):
        env = SyncEnv([dispatch_entry(T0, "tu-1", "task 1")],
                      mkstate(tasks=["not a dict", {"nr": None, "name": "x"},
                                     mktask(1)]))
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:03:01+00:00")  # must not raise
            self.assertEqual(rc, 0)
            self.assertEqual(
                sum(1 for l in lines if l["event"] == "marker-missing"), 1)
        finally:
            env.cleanup()


class LocalTimePolicyTest(unittest.TestCase):
    """Local-time policy: when no --now is given (L1 --follow and bare
    one-shot), the tailer's internal `now` must be local-tz aware — the
    renderer displays every time in now's tz, so a UTC default paints the
    whole artifact in UTC (live bug found in the 2026-07-19 resume drill)."""

    def test_one_shot_default_now_renders_local_hhmm(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1)]))
        out_path = None
        try:
            before = datetime.now().astimezone()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tp.main([env.state_path, "--projects-dir", env.projects])
            after = datetime.now().astimezone()
            self.assertEqual(rc, 0)
            out_path = tp._render_out_path(env.state())
            with open(out_path, encoding="utf-8") as f:
                html = f.read()
            accepted = {before.strftime("last updated %H:%M"),
                        after.strftime("last updated %H:%M")}
            self.assertTrue(any(s in html for s in accepted),
                            "banner must show local HH:MM (accepted %r)" % accepted)
        finally:
            if out_path:
                with contextlib.suppress(OSError):
                    os.remove(out_path)
            env.cleanup()

    def test_follow_default_now_stamps_local_offset(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1, status="running",
                                               startedAt="2026-07-18T09:00:00+00:00")]))
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = tp.main([env.state_path, "--projects-dir", env.projects,
                              "--follow", "--max-cycles", "1", "--interval", "0"])
            self.assertEqual(rc, 0)
            stamp = env.state()["tasks"][0]["staleNotifiedAt"]
            self.assertIsNotNone(stamp)      # task started 2026-07-18 -> stale fired
            dt = datetime.fromisoformat(stamp)
            self.assertEqual(dt.utcoffset(), datetime.now().astimezone().utcoffset())
        finally:
            env.cleanup()


class ObserveTest(unittest.TestCase):
    IDX = {"alpha": 1}

    def _ev(self, entries):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, entries)
            events, _ = tp.extract_events([p])
        return events

    def test_todo_transitions_are_authoritative(self):
        ev = self._ev([
            todo_entry(T0, [item("Alpha", "in_progress")]),
            dispatch_entry(T1, "tu-1", "Alpha", model="sonnet"),
            result_entry(T2, "tu-1"),
            todo_entry(T3, [item("Alpha", "completed")]),
        ])
        o = tp.observe(ev, self.IDX)[1]
        self.assertEqual(o["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
        self.assertEqual(o["todoFinishedAt"], tp.token_usage.parse_ts(T3).isoformat())
        self.assertTrue(o["todoSeen"])
        self.assertEqual(o["spans"], [(tp.token_usage.parse_ts(T1).isoformat(),
                                       tp.token_usage.parse_ts(T2).isoformat())])
        self.assertEqual(o["open"], 0)
        self.assertEqual(o["model"], "sonnet")

    def test_todo_start_wins_over_earlier_dispatch(self):
        """D1: dispatch is start-fallback ONLY — a batch of parallel dispatches
        followed by one todo update must not let the dispatch's earlier
        timestamp win, even though it was seen first in ts order."""
        ev = self._ev([
            dispatch_entry(T0, "tu-1", "Alpha"),
            todo_entry(T1, [item("Alpha", "in_progress")]),
            result_entry(T2, "tu-1"),
            todo_entry(T3, [item("Alpha", "completed")]),
        ])
        o = tp.observe(ev, self.IDX)[1]
        self.assertEqual(o["startedAt"], tp.token_usage.parse_ts(T1).isoformat())
        self.assertEqual(set(o), {"startedAt", "todoFinishedAt", "todoSeen",
                                  "spans", "open", "model"})

    def test_result_does_not_set_todo_finish(self):
        ev = self._ev([todo_entry(T0, [item("Alpha", "in_progress")]),
                       dispatch_entry(T1, "tu-1", "Alpha"),
                       result_entry(T2, "tu-1")])
        o = tp.observe(ev, self.IDX)[1]
        self.assertIsNone(o["todoFinishedAt"])   # the 2026-08-14 bug, inverted

    def test_pending_snapshot_does_not_set_todo_seen(self):
        ev = self._ev([todo_entry(T0, [item("Alpha", "pending")]),
                       dispatch_entry(T1, "tu-1", "Alpha"),
                       result_entry(T2, "tu-1")])
        o = tp.observe(ev, self.IDX)[1]
        self.assertFalse(o["todoSeen"])
        self.assertEqual(o["startedAt"], tp.token_usage.parse_ts(T1).isoformat())

    def test_multiple_spans_sum_and_open_counts(self):
        ev = self._ev([dispatch_entry(T0, "tu-1", "Alpha"),
                       result_entry(T1, "tu-1"),
                       dispatch_entry(T2, "tu-2", "Alpha")])
        o = tp.observe(ev, self.IDX)[1]
        self.assertEqual(len(o["spans"]), 1)
        self.assertEqual(o["open"], 1)

    def test_unmatched_names_ignored(self):
        ev = self._ev([dispatch_entry(T0, "tu-1", "Code quality review Alpha"),
                       result_entry(T1, "tu-1")])
        self.assertEqual(tp.observe(ev, self.IDX), {})


class BackgroundDispatchObserveTest(unittest.TestCase):
    IDX = {"alpha": 1}

    def _ev(self, entries):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, entries)
            events, _ = tp.extract_events([p])
        return events

    def test_flagged_background_ack_keeps_span_open(self):
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", model="sonnet", background=True),
            ack_result_entry(T2, "tu-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 1)
        self.assertEqual(o["spans"], [])

    def test_flagless_ack_text_keeps_span_open(self):
        """Harness that backgrounds by default without the explicit param (N2)."""
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha"),
            ack_result_entry(T2, "tu-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 1)
        self.assertEqual(o["spans"], [])

    def test_agent_done_closes_span_at_notification_ts(self):
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            ack_result_entry(T2, "tu-1"),
            notification_entry(T3, "tu-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)
        self.assertEqual(o["spans"], [(tp.token_usage.parse_ts(T1).isoformat(),
                                       tp.token_usage.parse_ts(T3).isoformat())])

    def test_repeat_notification_extends_span_end(self):
        """The harness note says the same task-id may notify more than once (resume)."""
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            notification_entry(T2, "tu-1"),
            notification_entry(T4, "tu-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["spans"][-1][1], tp.token_usage.parse_ts(T4).isoformat())
        self.assertEqual(o["open"], 0)

    def test_non_completed_status_still_closes(self):
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            notification_entry(T2, "tu-1", status="failed"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)

    def test_unmatched_notification_is_ignored(self):
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            notification_entry(T2, "tu-UNKNOWN"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 1)

    def test_foreground_result_still_closes(self):
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha"),
            result_entry(T2, "tu-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)
        self.assertEqual(o["spans"], [(tp.token_usage.parse_ts(T1).isoformat(),
                                       tp.token_usage.parse_ts(T2).isoformat())])

    def test_foreground_result_containing_ack_phrase_still_closes(self):
        """_ACK_RE must be anchored (review finding 1): a FOREGROUND subagent's own
        report that merely CONTAINS the ack phrase later in its text (not at the
        very start) must not be misclassified as a background launch ack -- this
        repo is itself about background dispatch, so a summary discussing it is
        plausible. (Note: the reviewer's own illustrative sentence happened to
        start with the phrase, which anchoring alone does not change -- see
        report; this test instead pins the case anchoring actually fixes: the
        phrase appearing after other text within the first 120 chars.)"""
        def foreground_report_entry(ts, tool_id):
            return {"type": "user", "timestamp": ts,
                    "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id,
                                             "content": "Fix complete: Async agent launched "
                                                        "successfully as part of the fix; "
                                                        "all 12 tests pass."}]}}
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha"),
            foreground_report_entry(T2, "tu-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)
        self.assertEqual(o["spans"], [(tp.token_usage.parse_ts(T1).isoformat(),
                                       tp.token_usage.parse_ts(T2).isoformat())])

    def test_genuine_ack_still_matches_anchored_regex(self):
        """A real launch ack begins with the phrase -- confirms the anchor didn't
        break the shape it exists to recognize."""
        self.assertTrue(tp._ACK_RE.search(
            "Async agent launched successfully. (internal metadata) agentId: a38211c56e7a"))


class QueuedNotificationTest(unittest.TestCase):
    """Issue #1: agent completions that arrive mid-turn exist only as a
    queue-operation enqueue (older builds sometimes, Opus 5.5+ hand-back always)."""
    IDX = {"alpha": 1}

    def _ev(self, entries):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, entries)
            events, _ = tp.extract_events([p])
        return events

    def test_enqueue_only_notification_closes_background_span(self):
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            ack_result_entry(T2, "tu-1"),
            enqueue_entry(T3, notif_body("a-1", "tu-1")),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)
        self.assertEqual(o["spans"], [(iso(T1), iso(T3))])

    def test_enqueue_payload_carries_agent_id(self):
        ev = [e for e in self._ev([enqueue_entry(T3, notif_body("a-1", "tu-1"))])
              if e[1] == "agent-done"]
        self.assertEqual([p for _, _, p in ev], [{"tool_use_id": "tu-1", "agent_id": "a-1"}])

    def test_same_content_on_both_channels_counts_once_at_earlier_ts(self):
        body = notif_body("a-1", "tu-1")
        later = "2026-07-18T10:20:00.066Z"
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            user_notification_entry(later, body),      # written first on disk
            enqueue_entry(T3, body),
        ]), self.IDX)[1]
        self.assertEqual(o["spans"], [(iso(T1), iso(T3))])   # not extended to .066

    def test_same_channel_identical_copies_both_survive(self):
        """Legacy repeats are same-channel; only cross-channel copies pair up."""
        body = notif_body("a-1", "tu-1")
        ev = self._ev([enqueue_entry(T2, body), enqueue_entry(T4, body),
                       user_notification_entry(T3, body)])
        self.assertEqual([k for _, k, _ in ev], ["agent-done", "agent-done"])
        self.assertEqual([ts for ts, _, _ in ev],
                         [tp.token_usage.parse_ts(T2), tp.token_usage.parse_ts(T4)])

    def test_attachment_and_remove_entries_are_ignored(self):
        body = notif_body("a-1", "tu-1")
        ev = self._ev([queued_attachment_entry(T2, body),
                       enqueue_entry(T3, body, operation="remove")])
        self.assertEqual([k for _, k, _ in ev], [])

    def test_monitor_stream_end_never_closes_an_agent_span(self):
        body = notif_body("MON-1", "tu-mon", summary='Monitor "whendone progress watcher" stream ended')
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            enqueue_entry(T2, body),
            user_notification_entry("2026-07-18T10:12:00.066Z", body),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 1)
        self.assertEqual(o["spans"], [])

    def test_malformed_queue_operations_are_skipped(self):
        ev = self._ev([
            {"type": "queue-operation", "timestamp": T1, "operation": "enqueue", "content": 7},
            {"type": "queue-operation", "operation": "enqueue", "content": notif_body("a", "tu")},
            {"type": "queue-operation", "timestamp": T2, "content": notif_body("a", "tu")},
            enqueue_entry(T3, "<task-notification>no ids</task-notification>"),
        ])
        self.assertEqual(ev, [])


class AgentResumeObserveTest(unittest.TestCase):
    """Issue #1: the agentId (launch ack) is the stable key; a SendMessage fix
    round's notification carries the SendMessage's tool-use id."""
    IDX = {"alpha": 1}
    R1 = "2026-07-18T10:14:00.000Z"          # resume sent
    R1A = "2026-07-18T10:14:01.000Z"         # resume result

    def _ev(self, entries):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, entries)
            events, _ = tp.extract_events([p])
        return events

    def _round1(self, agent_id="a-1"):
        return [dispatch_entry(T1, "tu-1", "Alpha", background=True),
                long_ack_result_entry("2026-07-18T10:05:01.000Z", "tu-1", agent_id),
                enqueue_entry(T2, notif_body("a-1", "tu-1"))]

    def test_long_ack_binds_agent_id_and_keeps_text_short(self):
        ev = [p for _, k, p in self._ev(self._round1()) if k == "result"]
        self.assertEqual(ev[0]["agent_id"], "a-1")
        self.assertLessEqual(len(ev[0]["text"]), 120)

    def test_non_ack_result_mentioning_agent_id_never_binds(self):
        ev = [p for _, k, p in self._ev([
            {"type": "user", "timestamp": T1,
             "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-9",
                                      "content": "Report: agentId: zzz was mentioned"}]}}])
              if k == "result"]
        self.assertIsNone(ev[0]["agent_id"])
        self.assertIsNone(ev[0]["resumed_agent_id"])

    def test_non_string_sendmessage_id_is_skipped(self):
        odd = sendmessage_entry(self.R1, "tu-2", "a-1")
        odd["message"]["content"][0]["id"] = ["x"]
        o = tp.observe(self._ev(self._round1() + [
            odd,
            resume_result_entry(self.R1A, "tu-2", "a-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)
        self.assertEqual(len(o["spans"]), 1)

    def test_resume_opens_a_new_span_on_the_same_task(self):
        o = tp.observe(self._ev(self._round1() + [
            sendmessage_entry(self.R1, "tu-2", "a-1"),
            resume_result_entry(self.R1A, "tu-2", "a-1"),
            enqueue_entry(T3, notif_body("a-1", "tu-2")),
        ]), self.IDX)[1]
        self.assertEqual(o["spans"], [(iso(T1), iso(T2)), (iso(self.R1), iso(T3))])
        self.assertEqual(o["open"], 0)

    def test_open_resume_keeps_task_open(self):
        o = tp.observe(self._ev(self._round1() + [
            sendmessage_entry(self.R1, "tu-2", "a-1"),
            resume_result_entry(self.R1A, "tu-2", "a-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 1)

    def test_sendmessage_without_resumed_id_opens_no_span(self):
        o = tp.observe(self._ev(self._round1() + [
            sendmessage_entry(self.R1, "tu-2", "a-1"),
            {"type": "user", "timestamp": self.R1A,
             "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-2",
                                      "content": '{"success": false, "error": "no such agent"}'}]}},
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)
        self.assertEqual(len(o["spans"]), 1)

    def test_resume_of_unknown_agent_is_ignored(self):
        o = tp.observe(self._ev(self._round1() + [
            sendmessage_entry(self.R1, "tu-2", "peer-session"),
            resume_result_entry(self.R1A, "tu-2", "a-other"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 0)
        self.assertEqual(len(o["spans"]), 1)

    def test_message_to_running_agent_opens_no_second_span(self):
        o = tp.observe(self._ev([
            dispatch_entry(T1, "tu-1", "Alpha", background=True),
            long_ack_result_entry("2026-07-18T10:05:01.000Z", "tu-1", "a-1"),
            sendmessage_entry(self.R1, "tu-2", "a-1"),
            resume_result_entry(self.R1A, "tu-2", "a-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 1)

    def test_agent_bound_from_notification_when_ack_lacks_id(self):
        """Ack without an agentId: the notification's <task-id> binds the agent
        when it closes the span, so a later fix round still attributes."""
        o = tp.observe(self._ev(self._round1(agent_id=None) + [
            sendmessage_entry(self.R1, "tu-2", "a-1"),
            resume_result_entry(self.R1A, "tu-2", "a-1"),
            enqueue_entry(T3, notif_body("a-1", "tu-2")),
        ]), self.IDX)[1]
        self.assertEqual(o["spans"], [(iso(T1), iso(T2)), (iso(self.R1), iso(T3))])


class HandbackObserveTest(unittest.TestCase):
    """Issue #1: the hand-back is the agent's true finish (1-8 s before its
    notification). It closes an open round; it never extends one."""
    IDX = {"alpha": 1}
    ACK = "2026-07-18T10:05:01.000Z"
    HB = "2026-07-18T10:12:00.000Z"
    NOTIF = "2026-07-18T10:12:02.000Z"

    def _ev(self, entries):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            write_jsonl(p, entries)
            events, _ = tp.extract_events([p])
        return events

    def _launch(self):
        return [dispatch_entry(T1, "tu-1", "Alpha", background=True),
                long_ack_result_entry(self.ACK, "tu-1", "a-1")]

    def test_handback_payload_is_metadata_only(self):
        ev = self._ev([handback_entry(self.HB, "a-1")])
        self.assertEqual([p for _, _, p in ev],
                         [{"tool_use_id": None, "agent_id": "a-1", "handback": True}])
        self.assertNotIn("SENTINEL", repr(ev))

    def test_handback_closes_and_paired_notification_does_not_extend(self):
        o = tp.observe(self._ev(self._launch() + [
            handback_entry(self.HB, "a-1"),
            enqueue_entry(self.NOTIF, notif_body("a-1", "tu-1")),
        ]), self.IDX)[1]
        self.assertEqual(o["spans"], [(iso(T1), iso(self.HB))])
        self.assertEqual(o["open"], 0)

    def test_late_round1_notification_does_not_close_round2(self):
        """Review Focus 1: the lead resumes inside the hand-back -> notification gap."""
        o = tp.observe(self._ev(self._launch() + [
            handback_entry(self.HB, "a-1"),
            sendmessage_entry("2026-07-18T10:12:00.500Z", "tu-2", "a-1"),
            resume_result_entry("2026-07-18T10:12:01.000Z", "tu-2", "a-1"),
            enqueue_entry(self.NOTIF, notif_body("a-1", "tu-1")),
        ]), self.IDX)[1]
        self.assertEqual(o["open"], 1)                       # round 2 still running
        self.assertEqual(o["spans"], [(iso(T1), iso(self.HB))])

    def test_second_round_closes_on_its_own_handback(self):
        o = tp.observe(self._ev(self._launch() + [
            handback_entry(self.HB, "a-1"),
            enqueue_entry(self.NOTIF, notif_body("a-1", "tu-1")),
            sendmessage_entry("2026-07-18T10:14:00.000Z", "tu-2", "a-1"),
            resume_result_entry("2026-07-18T10:14:01.000Z", "tu-2", "a-1"),
            handback_entry(T3, "a-1"),
            enqueue_entry("2026-07-18T10:20:02.000Z", notif_body("a-1", "tu-2")),
        ]), self.IDX)[1]
        self.assertEqual(o["spans"], [(iso(T1), iso(self.HB)),
                                      (iso("2026-07-18T10:14:00.000Z"), iso(T3))])
        self.assertEqual(o["open"], 0)

    def test_handback_from_unknown_sender_is_ignored(self):
        o = tp.observe(self._ev(self._launch() + [handback_entry(self.HB, "a-stranger")]),
                       self.IDX)[1]
        self.assertEqual(o["open"], 1)
        self.assertEqual(o["spans"], [])

    def test_handback_after_notification_does_not_extend(self):
        o = tp.observe(self._ev(self._launch() + [
            enqueue_entry(self.HB, notif_body("a-1", "tu-1")),
            handback_entry(self.NOTIF, "a-1"),
        ]), self.IDX)[1]
        self.assertEqual(o["spans"], [(iso(T1), iso(self.HB))])


class SourceCObserveUnitTest(unittest.TestCase):
    """Spec §4.3: Source C has no declared plan — the TodoWrite list IS the plan."""

    def _ev(self, ts, todos):
        return (tp.token_usage.parse_ts(ts), "todos", todos)

    def test_latest_snapshot_wins_and_timestamps_are_first_seen(self):
        events = [
            self._ev(T0, [{"content": "Alpha", "status": "in_progress"},
                          {"content": "Beta", "status": "pending"}]),
            self._ev(T1, [{"content": "Alpha", "status": "completed"},
                          {"content": "Beta", "status": "in_progress"}]),
        ]
        snap, started, finished = tp.observe_c(events)
        self.assertEqual([i["content"] for i in snap], ["Alpha", "Beta"])
        self.assertEqual(started["alpha"], tp.token_usage.parse_ts(T0).isoformat())
        self.assertEqual(started["beta"], tp.token_usage.parse_ts(T1).isoformat())
        self.assertEqual(finished["alpha"], tp.token_usage.parse_ts(T1).isoformat())
        self.assertNotIn("beta", finished)

    def test_no_todos_events_yields_none_snapshot(self):
        snap, started, finished = tp.observe_c([])
        self.assertIsNone(snap)
        self.assertEqual((started, finished), ({}, {}))

    def test_mirror_maps_statuses_and_positions(self):
        snap = [{"content": "Alpha", "status": "completed"},
                {"content": "Beta", "status": "in_progress"},
                {"content": "Gamma", "status": "pending"},
                {"content": "", "status": "pending"},          # skipped: empty
                {"content": 7, "status": "pending"}]           # skipped: non-string
        tasks = tp.mirror_c(snap, {"alpha": T0, "beta": T1}, {"alpha": T1})
        self.assertEqual([(t["nr"], t["name"], t["status"]) for t in tasks],
                         [(1, "Alpha", "done"), (2, "Beta", "running"),
                          (3, "Gamma", "pending")])
        self.assertEqual(tasks[0]["startedAt"], T0)
        self.assertEqual(tasks[0]["finishedAt"], T1)
        self.assertEqual(tasks[1]["finishedAt"], None)
        self.assertNotIn("estimateMin", tasks[0])              # spec §5.1: no estimates
        self.assertNotIn("category", tasks[0])

    def test_mirror_revert_clears_finishedAt(self):
        # completed -> pending revert: status mirrors the newest snapshot;
        # a non-done task never displays a finish time
        snap = [{"content": "Alpha", "status": "pending"}]
        tasks = tp.mirror_c(snap, {"alpha": T0}, {"alpha": T1})
        self.assertEqual(tasks[0]["status"], "pending")
        self.assertIsNone(tasks[0]["startedAt"])
        self.assertIsNone(tasks[0]["finishedAt"])

    def test_unknown_status_degrades_to_pending(self):
        tasks = tp.mirror_c([{"content": "Alpha", "status": "someday"}], {}, {})
        self.assertEqual(tasks[0]["status"], "pending")


class SourceCSyncTest(unittest.TestCase):
    def _env(self, entries, **kw):
        return SyncEnv(entries, mkstate(source="c", tasks=[],
                                        originalTotalMin=None, **kw))

    def test_mirror_creates_tasks_marks_progress_and_labels_uncalibrated(self):
        env = self._env([
            todo_entry(T0, [item("collect inputs", "in_progress"),
                            item("write summary", "pending")], mid="m1"),
            todo_entry(T1, [item("collect inputs", "completed"),
                            item("write summary", "in_progress")], mid="m2"),
        ])
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            st = env.state()
            self.assertEqual([(t["name"], t["status"]) for t in st["tasks"]],
                             [("collect inputs", "done"), ("write summary", "running")])
            ev = [l for l in lines if l["event"] == "progress"][-1]
            self.assertEqual((ev["done"], ev["total"]), (1, 2))
            self.assertEqual(ev["justDone"], ["collect inputs"])
            self.assertIn("uncalibrated", ev.get("etaText") or "")
        finally:
            env.cleanup()

    def test_all_done_event_when_every_item_completes(self):
        env = self._env([
            todo_entry(T0, [item("only step", "in_progress")], mid="m1"),
            todo_entry(T1, [item("only step", "completed")], mid="m2"),
        ])
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "all-done")
        finally:
            env.cleanup()

    def test_removed_and_reverted_items_follow_newest_snapshot(self):
        env = self._env([
            todo_entry(T0, [item("a", "completed"), item("b", "in_progress")], mid="m1"),
            todo_entry(T1, [item("a", "pending")], mid="m2"),   # b removed, a reverted
        ])
        try:
            env.run_one_shot()
            st = env.state()
            self.assertEqual([(t["name"], t["status"]) for t in st["tasks"]],
                             [("a", "pending")])
        finally:
            env.cleanup()

    def test_no_snapshot_yet_is_quiet_no_change(self):
        env = self._env([])                     # transcript has no TodoWrite at all
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertEqual(env.state()["tasks"], [])
            # one_shot forces a render (progress event) but done/total are 0/0
            ev = [l for l in lines if l["event"] == "progress"][-1]
            self.assertEqual((ev["done"], ev["total"], ev["changed"]), (0, 0, False))
        finally:
            env.cleanup()

    def test_non_running_status_is_noop(self):
        env = self._env([], status="paused")
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(lines[0]["event"], "no-op")
        finally:
            env.cleanup()

    def test_stale_flag_carries_across_mirror_rebuild(self):
        env = self._env([todo_entry(T0, [item("long step", "in_progress")], mid="m1")])
        try:
            env.run_one_shot()
            st = env.state()
            st["tasks"][0]["staleNotifiedAt"] = T1     # as check_staleness would set
            with open(env.state_path, "w", encoding="utf-8") as f:
                json.dump(st, f)
            write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), [
                todo_entry(T0, [item("long step", "in_progress")], mid="m1"),
                todo_entry(T2, [item("long step", "in_progress"),
                                item("new item", "pending")], mid="m2"),
            ])
            env.run_one_shot()
            st = env.state()
            self.assertEqual(st["tasks"][0]["staleNotifiedAt"], T1)
            self.assertEqual(len(st["tasks"]), 2)
        finally:
            env.cleanup()


class OneShotTest(unittest.TestCase):
    def test_completion_marks_done_and_stamps_transcript_times(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertEqual(t["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
            self.assertEqual(t["finishedAt"], tp.token_usage.parse_ts(T1).isoformat())
            self.assertTrue(any(l["event"] in ("progress", "all-done") for l in lines))
        finally:
            env.cleanup()

    def test_idempotent_rescan_never_retouches_done(self):
        env = SyncEnv([todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1, status="done",
                                            startedAt="2026-07-18T09:00:00+00:00",
                                            finishedAt="2026-07-18T09:10:00+00:00",
                                            actualMin=10.0)]))
        try:
            rc, _ = env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["finishedAt"], "2026-07-18T09:10:00+00:00")  # untouched
        finally:
            env.cleanup()

    def test_start_evidence_marks_running(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["status"], "running")
        finally:
            env.cleanup()

    def test_job_id_mismatch_writes_nothing(self):
        env = SyncEnv([todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot(extra=("--job-id", "OTHER"))
            self.assertEqual(rc, 3)
            self.assertEqual(lines[-1]["event"], "ownership-lost")
            self.assertEqual(env.state()["tasks"][0]["status"], "pending")
        finally:
            env.cleanup()

    def test_paused_and_unsupported_source_are_noops(self):
        # sources "b" and "c" are now observed sources (Tasks 4/3) — "x" pins the
        # unknown-source contract.
        for st, want in ((mkstate(status="paused", tasks=[mktask(1)]), "no-op"),
                         (mkstate(source="x", tasks=[mktask(1)]), "unsupported-source")):
            env = SyncEnv([todo_entry(T1, [item("task 1", "completed")])], st)
            try:
                rc, lines = env.run_one_shot()
                self.assertEqual(rc, 0)
                self.assertEqual(lines[-1]["event"], want)
                self.assertEqual(env.state()["tasks"][0]["status"], "pending")
            finally:
                env.cleanup()

    def test_malformed_state_fails_closed(self):
        env = SyncEnv([], mkstate())
        try:
            with open(env.state_path, "w") as f:
                f.write("{truncated")
            rc, lines = env.run_one_shot()
            self.assertNotEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "error")
        finally:
            env.cleanup()

    def test_atomic_write_leaves_no_temp_files(self):
        env = SyncEnv([todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            env.run_one_shot()
            leftovers = [n for n in os.listdir(os.path.dirname(env.state_path))
                         if n not in ("whendone-state.json",)]
            self.assertEqual(leftovers, [])
        finally:
            env.cleanup()

    def test_stop_file_emits_stop_requested_and_keeps_monitoring(self):
        # C1: Source-A twin of StopRequestedTest's first case.
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")])],
                      mkstate(tasks=[mktask(1)]))
        stop_path = os.path.join(os.path.dirname(env.state_path), "STOP")
        open(stop_path, "w").close()
        try:
            rc, lines = env.run_one_shot()
            kinds = [e["event"] for e in lines]
            self.assertIn("stop-requested", kinds)
            self.assertEqual(kinds.index("stop-requested"), 0)   # before source events
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(stop_path))  # tailer never deletes
        finally:
            env.cleanup()


class BackgroundDisplayCloseTest(unittest.TestCase):
    """R9 regression (forensics §Consequence 3): a background dispatch's ack must
    not display-close the task; the agent-done notification does."""

    def test_ack_alone_never_display_closes(self):
        env = SyncEnv([dispatch_entry(T1, "tu-1", "Alpha", background=True),
                       ack_result_entry(T2, "tu-1")],
                      mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            rc, lines = env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertNotEqual(t["status"], "done")
            self.assertNotIn("unconfirmed", t)
        finally:
            env.cleanup()

    def test_notification_display_closes_with_real_span(self):
        env = SyncEnv([dispatch_entry(T1, "tu-1", "Alpha", background=True),
                       ack_result_entry(T2, "tu-1"),
                       notification_entry(T3, "tu-1")],
                      mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            rc, lines = env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertTrue(t.get("unconfirmed"))
            self.assertEqual(t["finishedAt"], tp.token_usage.parse_ts(T3).isoformat())
            # T1 10:05 -> T3 10:20 = 15.0 agent-minutes, not the 2-second ack span
            self.assertEqual(t["delegatedMin"], 15.0)
        finally:
            env.cleanup()

    def test_finishedAt_takes_max_span_end_not_last(self):
        """Review finding 3: a repeat notification extends an EARLIER span in
        place, so span-end order in the list is not guaranteed non-decreasing.
        Two parallel background dispatches to the same task, tu-1 notified first
        (closing into spans[0]), tu-2 notified next (closing into spans[1] with
        a LATER end than tu-1's), then a repeat notification for tu-1 that
        extends spans[0] past tu-2's end -- finishedAt must reflect the true
        max, not whichever span happens to be last in the list."""
        d1 = "2026-07-18T12:00:00.000Z"
        d2 = "2026-07-18T12:01:00.000Z"
        n1 = "2026-07-18T12:20:00.000Z"          # tu-1 first notif -> spans[0] end
        n2 = "2026-07-18T12:25:00.000Z"          # tu-2 notif -> spans[1] end (12:25)
        n3 = "2026-07-18T12:40:00.000Z"          # tu-1 repeat notif -> spans[0] extended
        env = SyncEnv([dispatch_entry(d1, "tu-1", "Alpha", background=True),
                       dispatch_entry(d2, "tu-2", "Alpha", background=True),
                       notification_entry(n1, "tu-1"),
                       notification_entry(n2, "tu-2"),
                       notification_entry(n3, "tu-1")],
                      mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            rc, lines = env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertTrue(t.get("unconfirmed"))
            # max span end is n3 (12:40), NOT spans[-1] which is spans[1] ending 12:25
            self.assertEqual(t["finishedAt"], tp.token_usage.parse_ts(n3).isoformat())
        finally:
            env.cleanup()

    def test_never_notified_background_dispatch_never_display_closes(self):
        """Review finding 2/4 steady state: a background dispatch that never
        sends its agent-done notification must leave the task open forever --
        it must NOT display-close, and the job must NOT reach all-done, no
        matter how many sync cycles run. This is the regression net for the
        corrected formulas.md prose (no fallback if a notification is lost)."""
        env = SyncEnv([dispatch_entry(T1, "tu-1", "Alpha", background=True),
                       ack_result_entry(T2, "tu-1")],
                      mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            rc, lines = env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertNotEqual(t["status"], "done")
            self.assertNotIn("unconfirmed", t)
            self.assertNotIn("all-done", [e.get("event") for e in lines])
            # run again to confirm the steady state holds, not just cycle one
            rc2, lines2 = env.run_one_shot()
            t2 = env.state()["tasks"][0]
            self.assertNotEqual(t2["status"], "done")
            self.assertNotIn("all-done", [e.get("event") for e in lines2])
        finally:
            env.cleanup()


class Issue1ReplayTest(unittest.TestCase):
    """The issue #1 lifecycle through one_shot: dispatch -> ack (agentId deep in
    the text) -> hand-back -> enqueue/attachment/remove -> SendMessage fix
    round -> hand-back -> enqueue. Agent time: 10:05->10:12 (7) + 10:14->10:20 (6)."""

    def setUp(self):
        self.calib = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self.calib.name

    def tearDown(self):
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name
        self.calib.cleanup()

    def _entries(self):
        n1, n2 = notif_body("a-1", "tu-1"), notif_body("a-1", "tu-2")
        return [
            dispatch_entry(T1, "tu-1", "Alpha", model="sonnet", background=True),
            long_ack_result_entry("2026-07-18T10:05:01.000Z", "tu-1", "a-1"),
            handback_entry(T2, "a-1"),
            enqueue_entry("2026-07-18T10:12:02.000Z", n1),
            enqueue_entry("2026-07-18T10:12:08.000Z", n1, operation="remove"),
            queued_attachment_entry("2026-07-18T10:12:02.000Z", n1),   # after later ts on disk
            sendmessage_entry("2026-07-18T10:14:00.000Z", "tu-2", "a-1"),
            resume_result_entry("2026-07-18T10:14:01.000Z", "tu-2", "a-1"),
            handback_entry(T3, "a-1"),
            enqueue_entry("2026-07-18T10:20:02.000Z", n2),
        ]

    def test_marker_close_now_carries_delegated_min(self):
        env = SyncEnv(self._entries(), mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            p = os.path.join(os.path.dirname(env.state_path), "whendone-closes.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write(json.dumps({"task": "Alpha", "status": "in_progress", "ts": T1}) + "\n")
                f.write(json.dumps({"task": "Alpha", "status": "completed",
                                    "ts": "2026-07-18T10:25:00.000Z"}) + "\n")
            env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertNotIn("unconfirmed", t)
            self.assertEqual(t["delegatedMin"], 13.0)
            self.assertIsNotNone(t["actualMin"])
        finally:
            env.cleanup()

    def test_display_close_fallback_fires_without_markers(self):
        env = SyncEnv(self._entries(), mkstate(tasks=[mktask(1, name="Alpha")]))
        try:
            env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertTrue(t.get("unconfirmed"))
            self.assertEqual(t["finishedAt"], iso(T3))
            self.assertEqual(t["delegatedMin"], 13.0)
            self.assertIsNone(t["actualMin"])            # display close never logs
        finally:
            env.cleanup()


def usage_entry(ts, model, out_tokens, mid):
    return {"type": "assistant", "timestamp": ts,
            "message": {"id": mid, "model": model,
                        "usage": {"output_tokens": out_tokens, "input_tokens": 5}}}


class CompletionPipelineTest(unittest.TestCase):
    def setUp(self):
        self.calib = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self.calib.name
        self.env = None                    # only the write_transcript/sync tests use it

    def tearDown(self):
        if self.env is not None:
            self.env.cleanup()
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name   # restore module default
        self.calib.cleanup()

    def rows(self):
        p = os.path.join(self.calib.name, "calibration.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]

    def write_transcript(self, entries):
        """First call builds the env (ONE declared task, "Alpha"); later calls
        rewrite the same transcript in place, so a test can drive several sync
        passes over a growing transcript the way the live tailer sees it."""
        if self.env is None:
            self.env = SyncEnv(entries, mkstate(tasks=[mktask(1, name="Alpha")]))
        else:
            write_jsonl(os.path.join(self.env.projects, "proj", "sidA.jsonl"), entries)

    def sync(self):
        rc, lines = self.env.run_one_shot()
        self.assertEqual(rc, 0)
        return self.env.state(), lines

    # --- D1/D2/D3: close authority (the 2026-08-14 attribution rework) ---

    def test_result_alone_does_not_close_todo_evidenced_task(self):
        # in_progress todo + matched dispatch + result, NO completed todo
        self.write_transcript([
            todo_entry(T0, [item("Alpha", "in_progress")]),
            dispatch_entry(T1, "tu-1", "Alpha"),
            result_entry(T2, "tu-1")])
        state, events = self.sync()
        t = state["tasks"][0]
        self.assertEqual(t["status"], "running")          # NOT done
        self.assertIsNone(t.get("actualMin"))
        self.assertEqual(self.rows(), [])                 # no row — the 2026-08-14 bug

    def test_todo_completed_closes_and_appends_full_span(self):
        self.write_transcript([
            todo_entry(T0, [item("Alpha", "in_progress")]),
            dispatch_entry(T1, "tu-1", "Alpha"),
            result_entry(T2, "tu-1"),
            todo_entry(T3, [item("Alpha", "completed")], mid="m2")])
        state, events = self.sync()
        t = state["tasks"][0]
        self.assertEqual(t["status"], "done")
        self.assertNotIn("unconfirmed", t)
        self.assertEqual(t["delegatedMin"], 7.0)          # T1->T2, display metadata
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
        self.assertEqual(rows[0]["finishedAt"], tp.token_usage.parse_ts(T3).isoformat())
        self.assertEqual(rows[0]["actualMin"], 20.0)      # D3: FULL span, not the 7
        self.assertEqual(rows[0]["delegatedMin"], t["delegatedMin"])

    def test_dispatch_only_task_display_closes_without_row(self):
        self.write_transcript([dispatch_entry(T0, "tu-1", "Alpha"),
                               result_entry(T1, "tu-1")])
        state, events = self.sync()
        t = state["tasks"][0]
        self.assertEqual(t["status"], "done")
        self.assertTrue(t["unconfirmed"])
        self.assertIsNone(t.get("actualMin"))
        self.assertEqual(t["delegatedMin"], 5.0)
        self.assertEqual(self.rows(), [])                 # D2: no data beats biased data
        self.assertEqual(events[-1]["event"], "all-done")  # still LOOKS done

    def test_late_matching_dispatch_reopens_unconfirmed_close(self):
        # first cycle: display close; second cycle: new matching dispatch in flight
        self.write_transcript([dispatch_entry(T0, "tu-1", "Alpha"),
                               result_entry(T1, "tu-1")])
        state, _ = self.sync()
        self.assertEqual(state["tasks"][0]["status"], "done")
        self.write_transcript([dispatch_entry(T0, "tu-1", "Alpha"),
                               result_entry(T1, "tu-1"),
                               dispatch_entry(T2, "tu-2", "Alpha")])
        state, _ = self.sync()
        t = state["tasks"][0]
        self.assertEqual(t["status"], "running")
        self.assertIsNone(t["finishedAt"])
        self.assertNotIn("unconfirmed", t)
        self.assertEqual(self.rows(), [])                 # never any row on this path

    def test_todo_close_upgrades_unconfirmed_and_appends_once(self):
        self.write_transcript([dispatch_entry(T0, "tu-1", "Alpha"),
                               result_entry(T1, "tu-1")])
        state, _ = self.sync()
        self.assertTrue(state["tasks"][0]["unconfirmed"])
        self.assertEqual(self.rows(), [])
        self.write_transcript([dispatch_entry(T0, "tu-1", "Alpha"),
                               result_entry(T1, "tu-1"),
                               todo_entry(T2, [item("Alpha", "completed")])])
        state, _ = self.sync()
        t = state["tasks"][0]
        self.assertEqual(t["status"], "done")
        self.assertNotIn("unconfirmed", t)                # upgraded to a confirmed close
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
        self.assertEqual(rows[0]["finishedAt"], tp.token_usage.parse_ts(T2).isoformat())
        self.assertEqual(rows[0]["delegatedMin"], 5.0)
        self.sync()                                       # third pass: exactly once
        self.assertEqual(len(self.rows()), 1)

    def test_all_unconfirmed_job_still_terminates_all_done(self):
        """ACCEPTED, RULED TRADE-OFF — do NOT "fix" this into a hang.

        A job whose every task closes on the forgetful path (D2) still emits
        all-done, and follow() treats all-done as terminal: the tailer exits,
        so it can no longer observe a later `completed` todo and D2's
        append-on-upgrade is unreachable for such a job. The alternative
        (all_done_now ignoring `displays`) is strictly worse — a fully
        forgetful job would then NEVER emit all-done and would wedge the whole
        job-end protocol. The failure direction kept here is the one D2 picks
        on purpose: zero rows, never biased rows. Display closes are therefore
        revertible only while the watcher process lives, and that bound is
        deliberate, not an oversight."""
        self.write_transcript([dispatch_entry(T0, "tu-1", "Alpha"),
                               result_entry(T1, "tu-1")])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tp.main([self.env.state_path, "--follow", "--interval", "0",
                          "--max-cycles", "3",        # hang guard, NOT the exit path
                          "--projects-dir", self.env.projects])
        lines = [json.loads(l) for l in buf.getvalue().splitlines() if l.strip()]
        self.assertEqual(rc, 0)
        self.assertEqual(lines[-1]["event"], "all-done")   # terminal: follow() returned
        self.assertTrue(self.env.state()["tasks"][0]["unconfirmed"])
        self.assertEqual(self.rows(), [])                  # and still never a row

    def test_confirmed_close_is_never_reopened_by_a_late_dispatch(self):
        """Safety invariant: once a task has logged a calibration row it is
        frozen — no transcript evidence may reopen it, because a reopened task
        could close a second time and append a SECOND row for the same work.
        Enforced solely by the unconditional `continue` in plan_transitions'
        done branch, so it is pinned here rather than left incidental. Only an
        `unconfirmed` (row-less) close is ever revertible."""
        self.write_transcript([todo_entry(T0, [item("Alpha", "in_progress")]),
                               todo_entry(T2, [item("Alpha", "completed")], mid="m2")])
        state, _ = self.sync()
        t = state["tasks"][0]
        self.assertEqual(t["status"], "done")
        self.assertNotIn("unconfirmed", t)                 # confirmed: a row exists
        self.assertEqual(len(self.rows()), 1)
        finished = t["finishedAt"]
        self.write_transcript([todo_entry(T0, [item("Alpha", "in_progress")]),
                               todo_entry(T2, [item("Alpha", "completed")], mid="m2"),
                               dispatch_entry(T3, "tu-9", "Alpha")])   # late dispatch
        state, _ = self.sync()
        t = state["tasks"][0]
        self.assertEqual(t["status"], "done")              # never resurrected
        self.assertEqual(t["finishedAt"], finished)
        self.assertEqual(len(self.rows()), 1)              # and never a second row

    def test_bool_delegated_min_in_state_never_sinks_the_row(self):
        """`isinstance(True, int)` is True in Python, so a corrupt or
        hand-edited state carrying `"delegatedMin": true` would otherwise be
        copied into the row and rejected by append_calibration's validator —
        taking the WHOLE row down (no row, actualMin null) over a display-only
        field. The bool is dropped; the row still lands."""
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T2, [item("task 1", "completed")], mid="m2")],
                      mkstate(tasks=[mktask(1, delegatedMin=True)]))
        try:
            env.run_one_shot()
            rows = self.rows()
            self.assertEqual(len(rows), 1)             # not sunk
            self.assertNotIn("delegatedMin", rows[0])  # and not smuggled through
            self.assertEqual(env.state()["tasks"][0]["actualMin"], rows[0]["actualMin"])
        finally:
            env.cleanup()

    def test_dispatch_model_alias_lands_on_task(self):
        self.write_transcript([todo_entry(T0, [item("Alpha", "in_progress")]),
                               dispatch_entry(T1, "tu-1", "Alpha", model="sonnet")])
        state, events = self.sync()
        self.assertEqual(state["tasks"][0]["model"], "sonnet")
        self.assertEqual(state["tasks"][0]["status"], "running")

    def test_declared_model_is_never_overwritten_by_dispatch_alias(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       dispatch_entry(T1, "tu-1", "task 1", model="sonnet")],
                      mkstate(tasks=[mktask(1, model="haiku")]))
        try:
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["model"], "haiku")
        finally:
            env.cleanup()

    def test_null_model_adopts_a_unique_task_window_model(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       usage_entry(T1, "claude-sonnet-4-5-20250929", 80, "m-u3"),
                       todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1, model=None)]))
        try:
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["model"],
                             "claude-sonnet-4-5-20250929")
            self.assertEqual(self.rows()[0]["model"], "claude-sonnet-4-5-20250929")
        finally:
            env.cleanup()

    def test_null_model_stays_unknown_when_window_is_ambiguous(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       usage_entry(T1, "claude-sonnet-4-5-20250929", 80, "m-u3"),
                       usage_entry(T1, "claude-haiku-4-5-20251001", 40, "m-u4"),
                       todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1, model=None)]))
        try:
            env.run_one_shot()
            self.assertIsNone(env.state()["tasks"][0]["model"])   # two models -> no guess
            self.assertEqual(self.rows()[0]["model"], "unknown")
        finally:
            env.cleanup()

    def test_row_appended_with_transcript_times_and_resolved_alias(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       usage_entry(T1, "claude-haiku-4-5-20251001", 50, "m-u1"),
                       todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1, model="haiku")]))
        try:
            env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["model"], "claude-haiku-4-5-20251001")   # substring upgrade
            rows = self.rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["model"], "claude-haiku-4-5-20251001")
            self.assertEqual(rows[0]["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
            self.assertEqual(rows[0]["finishedAt"], tp.token_usage.parse_ts(T2).isoformat())
            self.assertEqual(t["actualMin"], rows[0]["actualMin"])       # (d) mirrors the log
        finally:
            env.cleanup()

    def test_alias_upgrades_from_second_model_in_window(self):
        """R1 regression: window models [claude-opus-5, claude-sonnet-5] (lead
        busiest) must still upgrade alias 'sonnet' to claude-sonnet-5 (N9)."""
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       usage_entry(T1, "claude-opus-5", 500, "m-u5"),
                       usage_entry(T1, "claude-sonnet-5", 80, "m-u6"),
                       todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1, model="sonnet")]))
        try:
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["model"], "claude-sonnet-5")
        finally:
            env.cleanup()

    def test_cross_family_top_model_never_upgrades_alias(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       usage_entry(T1, "claude-opus-4-8", 500, "m-u2"),
                       todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1, model="haiku")]))
        try:
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["model"], "haiku")  # guard held
            self.assertEqual(self.rows()[0]["model"], "haiku")
        finally:
            env.cleanup()

    def test_completion_without_start_gets_no_row_and_null_actual(self):
        env = SyncEnv([todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertIsNone(t["actualMin"])
            self.assertEqual(self.rows(), [])                            # D6
        finally:
            env.cleanup()

    def test_group_members_log_individual_parallel_rows(self):
        # P2 (fixes C5): parallel-group members must feed calibration INDIVIDUALLY --
        # the retired synthetic combined row never entered per-category factors at
        # all, so fan-out work never fed estimation. D1: the results end the
        # delegated spans; the todo transitions are what actually close the two
        # members (the dispatch/result pairs stay in the fixture so delegated spans
        # are present, same as before).
        tasks = [mktask(1, name="member a", group="g1", category="testing",
                        estimateMin=10, rawEstimateMin=8),
                 mktask(2, name="member b", group="g1", category="debugging",
                        estimateMin=20, rawEstimateMin=25)]
        env = SyncEnv([todo_entry(T0, [item("member a", "in_progress"),
                                       item("member b", "in_progress")], mid="m1"),
                       dispatch_entry(T0, "tu-a", "member a"),
                       dispatch_entry(T0, "tu-b", "member b"),
                       result_entry(T1, "tu-a"),
                       todo_entry(T1, [item("member a", "completed"),
                                       item("member b", "in_progress")], mid="m2"),
                       result_entry(T2, "tu-b"),
                       todo_entry(T2, [item("member a", "completed"),
                                       item("member b", "completed")], mid="m3")],
                      mkstate(tasks=tasks))
        try:
            env.run_one_shot()
            rows = self.rows()
            self.assertEqual(len(rows), 2)                 # one row PER member, logged once each
            self.assertTrue(all(r["parallel"] is True for r in rows))
            self.assertNotIn("parallel-group", [r["category"] for r in rows])  # retired
            by_cat = {r["category"]: r for r in rows}
            a, b = by_cat["testing"], by_cat["debugging"]
            self.assertEqual(a["rawEstimateMin"], 8)
            self.assertEqual(a["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
            self.assertEqual(a["finishedAt"], tp.token_usage.parse_ts(T1).isoformat())
            self.assertEqual(b["rawEstimateMin"], 25)
            self.assertEqual(b["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
            self.assertEqual(b["finishedAt"], tp.token_usage.parse_ts(T2).isoformat())
        finally:
            env.cleanup()

    def test_group_member_logs_without_waiting_for_the_rest_of_the_group(self):
        # The actual defect (C5): calibration used to log ONLY once the group's
        # LAST member confirmed, as one combined row -- a member that finished
        # early never fed its category factor while a sibling was still running.
        # Now each member's own confirmed close logs immediately.
        tasks = [mktask(1, name="member a", group="g1", rawEstimateMin=8),
                 mktask(2, name="member b", group="g1", rawEstimateMin=25)]
        env = SyncEnv([todo_entry(T0, [item("member a", "in_progress"),
                                       item("member b", "in_progress")], mid="m1"),
                       todo_entry(T1, [item("member a", "completed"),
                                       item("member b", "in_progress")], mid="m2")],
                      mkstate(tasks=tasks))
        try:
            env.run_one_shot()
            rows = self.rows()
            self.assertEqual(len(rows), 1)                # a logged; b is still running
            self.assertEqual(rows[0]["parallel"], True)
            self.assertEqual(rows[0]["finishedAt"], tp.token_usage.parse_ts(T1).isoformat())
            b = env.state()["tasks"][1]
            self.assertEqual(b["status"], "running")
        finally:
            env.cleanup()

    def test_append_failure_still_leaves_task_done(self):
        # a data dir beneath a regular file is uncreatable on every platform
        # (POSIX ENOTDIR, Windows "directory name is invalid"); /dev/null-style
        # poison paths are creatable on Windows and silently skip the failure
        blocker = os.path.join(self.calib.name, "blocker")
        open(blocker, "w").close()
        os.environ["WHENDONE_DATA_DIR"] = os.path.join(blocker, "impossible")
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            rc, _ = env.run_one_shot()
            self.assertEqual(rc, 0)                                      # fail-soft
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertIsNone(t["actualMin"])
        finally:
            env.cleanup()

    def test_effort_and_client_passthrough(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T2, [item("task 1", "completed")])],
                      mkstate(client="cli", tasks=[mktask(1, effort="low")]))
        try:
            env.run_one_shot()
            r = self.rows()[0]
            self.assertEqual(r["effort"], "low")
            self.assertEqual(r["client"], "cli")
        finally:
            env.cleanup()


class GroupMemberCalibrationTest(unittest.TestCase):
    """P2 (fixes C5): each parallel-group member logs its OWN row on its OWN
    confirmed (todo-evidenced) close, independent of its siblings' state -- the
    RETIRED synthetic parallel-group row used to wait for the WHOLE group to
    confirm before logging anything, so fan-out work never fed calibration
    until the slowest member finally landed (and a job whose group never fully
    confirmed logged nothing at all, ever). Every member still only ever logs
    once, guarded by the same general done-is-done rule ordinary sequential
    tasks rely on (CompletionPipelineTest) -- no group-specific guard is needed
    now that nothing is keyed on the GROUP anymore."""

    #  member a: dispatched at T0, never results, todo-completed at T2
    #  member b: dispatched at T0, results at T1 (display close), todo later
    C1 = [dispatch_entry(T0, "tu-a", "member a"),
          dispatch_entry(T0, "tu-b", "member b"),
          result_entry(T1, "tu-b")]
    C2 = C1 + [todo_entry(T2, [item("member a", "completed")], mid="m2")]
    C3 = C2 + [todo_entry(T3, [item("member a", "completed"),
                               item("member b", "completed")], mid="m3")]

    def setUp(self):
        self.calib = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self.calib.name
        self.envs = []

    def tearDown(self):
        for e in self.envs:
            e.cleanup()
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name
        self.calib.cleanup()

    def rows(self, calib_dir=None):
        p = os.path.join(calib_dir or self.calib.name, "calibration.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]

    def group_env(self, entries):
        env = SyncEnv(entries, mkstate(tasks=[
            mktask(1, name="member a", group="g1", estimateMin=10, rawEstimateMin=8),
            mktask(2, name="member b", group="g1", estimateMin=20, rawEstimateMin=25)]))
        self.envs.append(env)
        return env

    def feed(self, env, entries):
        write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), entries)
        rc, _ = env.run_one_shot()
        self.assertEqual(rc, 0)
        return env.state()

    def test_member_logs_as_soon_as_it_confirms_not_when_the_group_does(self):
        """The reviewer's original repro (b display-closes, a confirms, then the
        model catches up on b) used to log NOTHING until b finally confirmed
        too -- a's real span sat unlearned-from the whole time. Now a logs the
        moment IT confirms, and b's own row lands separately when IT confirms."""
        env = self.group_env(self.C1)
        state = self.feed(env, self.C1)                  # cycle 1
        a, b = state["tasks"]
        self.assertEqual(a["status"], "running")
        self.assertTrue(b["unconfirmed"])                # display close, no row
        self.assertEqual(self.rows(), [])

        state = self.feed(env, self.C2)                  # cycle 2: a confirm-closes
        a, b = state["tasks"]
        self.assertEqual(a["status"], "done")
        self.assertNotIn("unconfirmed", a)
        self.assertTrue(b["unconfirmed"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)                   # a logged already -- no waiting
        self.assertEqual(rows[0]["parallel"], True)
        self.assertEqual(rows[0]["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
        self.assertEqual(rows[0]["finishedAt"], tp.token_usage.parse_ts(T2).isoformat())

        state = self.feed(env, self.C3)                  # cycle 3: b upgrades
        self.assertNotIn("unconfirmed", state["tasks"][1])
        rows = self.rows()
        self.assertEqual(len(rows), 2)                   # b's own row, alongside a's
        self.assertEqual(rows[1]["parallel"], True)
        self.assertEqual(rows[1]["startedAt"], tp.token_usage.parse_ts(T0).isoformat())
        self.assertEqual(rows[1]["finishedAt"], tp.token_usage.parse_ts(T3).isoformat())
        self.assertNotIn("parallel-group", [r["category"] for r in rows])  # retired

        self.feed(env, self.C3)                          # and stays at two forever
        self.assertEqual(len(self.rows()), 2)

    def test_same_evidence_logs_the_same_rows_regardless_of_cadence(self):
        """Calibration data must not depend on watcher cadence: the same
        transcript evidence read in one cycle or split across three must
        produce the same set of rows."""
        one_dir = tempfile.TemporaryDirectory()
        self.addCleanup(one_dir.cleanup)
        os.environ["WHENDONE_DATA_DIR"] = one_dir.name
        self.feed(self.group_env(self.C3), self.C3)      # every event in ONE cycle
        one_cycle = self.rows(one_dir.name)

        os.environ["WHENDONE_DATA_DIR"] = self.calib.name
        env = self.group_env(self.C1)
        for entries in (self.C1, self.C2, self.C3):      # the same events, split
            self.feed(env, entries)
        self.assertEqual(len(one_cycle), 2)
        self.assertEqual(self.rows(), one_cycle)         # byte-identical row sets


class SourceCNeverCalibratesTest(unittest.TestCase):
    """Spec §5.1: no calibration rows are ever written from Source C jobs."""

    def setUp(self):
        self._own = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self._own.name

    def tearDown(self):
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name
        self._own.cleanup()

    def _calib_path(self):
        return os.path.join(self._own.name, "calibration.jsonl")

    def test_full_source_c_completion_appends_nothing(self):
        env = SyncEnv([
            todo_entry(T0, [item("only step", "in_progress")], mid="m1"),
            todo_entry(T1, [item("only step", "completed")], mid="m2"),
        ], mkstate(source="c", tasks=[], originalTotalMin=None))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(lines[-1]["event"], "all-done")
            self.assertFalse(os.path.exists(self._calib_path()))
        finally:
            env.cleanup()

    def test_handle_completion_refuses_source_c_outright(self):
        # Defense-in-depth: even a future caller that routes a C state here logs nothing
        st = mkstate(source="c", tasks=[mktask(1, status="running")])
        t = st["tasks"][0]
        with tempfile.TemporaryDirectory() as sd:
            sp = os.path.join(sd, "state.json")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump(st, f)
            tp.handle_completion(sp, st, t, T0, T1, unittest.mock.Mock(projects_dir=None))
        self.assertNotEqual(t["status"], "done")        # guard fired before any write
        self.assertFalse(os.path.exists(self._calib_path()))

    def test_source_a_control_still_appends(self):
        # Control: the guard must not leak into Source A behavior
        env = SyncEnv([
            todo_entry(T0, [item("task 1", "in_progress")], mid="m1"),
            todo_entry(T1, [item("task 1", "completed")], mid="m2"),
        ], mkstate(tasks=[mktask(1)]))
        try:
            env.run_one_shot()
            self.assertTrue(os.path.exists(self._calib_path()))
        finally:
            env.cleanup()


class FinishCycleTest(unittest.TestCase):
    def setUp(self):
        self.calib = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self.calib.name

    def tearDown(self):
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name   # restore module default
        self.calib.cleanup()

    def _env(self, entries, state_dict):
        env = SyncEnv(entries, state_dict)
        art = os.path.join(env.dir.name, "artifact.html")
        st = env.state(); st["artifactFile"] = art
        with open(env.state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        return env, art

    def test_progress_event_carries_etatext_and_writes_html_and_tokens(self):
        env, art = self._env(
            [todo_entry(T0, [item("task 1", "in_progress")]),
             usage_entry(T1, "claude-haiku-4-5-20251001", 50, "m-u1"),
             todo_entry(T2, [item("task 1", "completed")])],
            mkstate(tasks=[mktask(1), mktask(2)]))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            ev = [l for l in lines if l["event"] == "progress"][-1]
            self.assertTrue(ev["rendered"])
            self.assertIn("etaText", ev)
            self.assertEqual(ev["justDone"], ["task 1"])
            self.assertTrue(os.path.exists(art))
            self.assertTrue(os.path.exists(art + ".tokens.json"))
            with open(art, encoding="utf-8") as f:
                self.assertIn("task 1", f.read())
        finally:
            env.cleanup()

    def test_all_done_event_when_last_task_completes(self):
        env, _ = self._env([todo_entry(T0, [item("task 1", "in_progress")]),
                            todo_entry(T1, [item("task 1", "completed")])],
                           mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(lines[-1]["event"], "all-done")
        finally:
            env.cleanup()

    def test_render_failure_is_fail_soft(self):
        # artifactFile stays a validly-hardened path (see RenderOutPathHardeningTest for
        # the missing-parent/invalid-path cases, now intercepted upstream in
        # _render_out_path itself); the render step's own failure is forced directly.
        env, _ = self._env([todo_entry(T0, [item("task 1", "in_progress")]),
                            todo_entry(T1, [item("task 1", "completed")])],
                           mkstate(tasks=[mktask(1), mktask(2)]))
        try:
            with unittest.mock.patch.object(tp.render_artifact, "main", return_value=1):
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)                      # job never wedged
            ev = [l for l in lines if l["event"] == "progress"][-1]
            self.assertFalse(ev["rendered"])
            self.assertNotIn("etaText", ev)
            self.assertEqual(env.state()["tasks"][0]["status"], "done")  # state still advanced
        finally:
            env.cleanup()

    def test_slip_alert_once(self):
        # originalTotalMin 10; task 1 done at actual 30 -> left side 30+10 > 15 -> slip
        done = mktask(1, status="done", actualMin=30.0,
                      startedAt="2026-07-18T09:00:00+00:00",
                      finishedAt="2026-07-18T09:30:00+00:00")
        env, _ = self._env([todo_entry(T0, [item("task 2", "in_progress")]),
                            todo_entry(T1, [item("task 2", "completed")])],
                           mkstate(originalTotalMin=10, tasks=[done, mktask(2), mktask(3)]))
        try:
            rc, lines = env.run_one_shot()
            ev = [l for l in lines if l["event"] == "progress"][-1]
            self.assertTrue(ev.get("slipAlert"))
            self.assertTrue(env.state()["etaAlertSent"])
            rc2, lines2 = env.run_one_shot()             # re-render: no second alert
            ev2 = [l for l in lines2 if l["event"] in ("progress", "all-done")][-1]
            self.assertFalse(ev2.get("slipAlert", False))
        finally:
            env.cleanup()

    def test_unchanged_one_shot_still_renders_eta(self):
        env, art = self._env([], mkstate(tasks=[mktask(1, status="running",
                                                startedAt="2026-07-18T10:00:00+00:00")]))
        try:
            rc, lines = env.run_one_shot()
            ev = lines[-1]
            self.assertEqual(ev["event"], "progress")
            self.assertFalse(ev["changed"])
            self.assertTrue(ev["rendered"])              # L3 boundary refresh
        finally:
            env.cleanup()

    @staticmethod
    def _summary(nr, out, job_out):
        """A task-scoped token_usage.summarize() result, mimicking the real
        --task filter (token_usage.py:237): 'tasks' holds ONE entry."""
        entry = {"nr": nr, "output": out, "freshInput": 1, "cacheRead": 0, "models": []}
        job = {"output": job_out, "freshInput": 5, "cacheRead": 0, "models": []}
        subs = {"output": 0, "freshInput": 0, "cacheRead": 0, "models": []}
        return {"available": True, "job": job, "tasks": [entry], "subagents": subs}

    def test_sidecar_merges_across_sequential_completions(self):
        # Bug repro: each wake's handle_completion holds only ITS task's scoped
        # summary (token_usage.py:237 filters by nr). Before the fix, finish_cycle
        # overwrote the sidecar wholesale on wake 2, dropping task 1's entry.
        env, art = self._env(
            [todo_entry(T0, [item("task 1", "in_progress")]),
             todo_entry(T1, [item("task 1", "completed")])],
            mkstate(tasks=[mktask(1), mktask(2)]))
        sidecar = art + ".tokens.json"
        try:
            with unittest.mock.patch.object(tp.token_usage, "summarize",
                                            return_value=self._summary(1, 20, 100)):
                rc1, lines1 = env.run_one_shot()
            self.assertEqual(rc1, 0)
            with open(sidecar, encoding="utf-8") as f:
                after_first = json.load(f)
            self.assertEqual([e["nr"] for e in after_first["tasks"]], [1])

            # Wake 2: transcript now shows task 2 running -> completed too.
            write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), [
                todo_entry(T0, [item("task 1", "in_progress")]),
                todo_entry(T1, [item("task 1", "completed")]),
                todo_entry(T1, [item("task 2", "in_progress")]),
                todo_entry(T2, [item("task 2", "completed")]),
            ])
            with unittest.mock.patch.object(tp.token_usage, "summarize",
                                            return_value=self._summary(2, 50, 300)):
                rc2, lines2 = env.run_one_shot()
            self.assertEqual(rc2, 0)

            with open(sidecar, encoding="utf-8") as f:
                merged = json.load(f)
            self.assertEqual(sorted(e["nr"] for e in merged["tasks"]), [1, 2])
            by_nr = {e["nr"]: e for e in merged["tasks"]}
            self.assertEqual(by_nr[1]["output"], 20)      # earlier task carried forward
            self.assertEqual(by_nr[2]["output"], 50)       # newest wake's entry wins for nr 2
            self.assertEqual(merged["job"]["output"], 300)  # job totals: freshest held object
        finally:
            env.cleanup()

    def test_sidecar_merge_degrades_gracefully_on_corrupt_existing_file(self):
        env, art = self._env(
            [todo_entry(T0, [item("task 1", "in_progress")]),
             todo_entry(T1, [item("task 1", "completed")])],
            mkstate(tasks=[mktask(1)]))
        sidecar = art + ".tokens.json"
        try:
            with open(sidecar, "w", encoding="utf-8") as f:
                f.write("{not valid json at all")
            with unittest.mock.patch.object(tp.token_usage, "summarize",
                                            return_value=self._summary(1, 20, 100)):
                rc, lines = env.run_one_shot()          # must not raise
            self.assertEqual(rc, 0)
            with open(sidecar, encoding="utf-8") as f:
                merged = json.load(f)
            self.assertEqual([e["nr"] for e in merged["tasks"]], [1])
            self.assertEqual(merged["tasks"][0]["output"], 20)
        finally:
            env.cleanup()

    @unittest.skipUnless(os.name == "posix", "POSIX file-mode semantics")
    def test_no_publish_render_output_is_0600(self):
        # M9: under publish:false the tailer still renders every wake (the chat
        # table needs etaText) to a predictable /tmp path with a null artifactFile
        # (tempdir fallback) -- both the HTML and its .tokens.json sidecar must
        # land 0600, never the default-open 0644.
        job_id = "nopubtest01"
        out_path = os.path.join(tempfile.gettempdir(),
                                 "whendone-render-%s.html" % job_id)
        sidecar = out_path + ".tokens.json"
        for p in (out_path, sidecar):
            with contextlib.suppress(OSError):
                os.remove(p)
        env = SyncEnv(
            [todo_entry(T0, [item("task 1", "in_progress")]),
             usage_entry(T1, "claude-haiku-4-5-20251001", 50, "m-u1"),
             todo_entry(T2, [item("task 1", "completed")])],
            mkstate(jobId=job_id, publish=False, artifactFile=None,
                    tasks=[mktask(1), mktask(2)]))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(out_path))
            self.assertTrue(os.path.exists(sidecar))
            self.assertEqual(stat.S_IMODE(os.stat(out_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(sidecar).st_mode), 0o600)
        finally:
            env.cleanup()
            for p in (out_path, sidecar):
                with contextlib.suppress(OSError):
                    os.remove(p)


class FollowTest(unittest.TestCase):
    def setUp(self):
        self.calib = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self.calib.name

    def tearDown(self):
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name   # restore module default
        self.calib.cleanup()

    def run_follow(self, env, extra=()):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tp.main([env.state_path, "--follow", "--interval", "0",
                          "--projects-dir", env.projects, *extra])
        return rc, [json.loads(l) for l in buf.getvalue().splitlines() if l.strip()]

    def test_all_done_terminates_without_max_cycles(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = self.run_follow(env)
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "all-done")
        finally:
            env.cleanup()

    def test_exit_on_event_stops_after_first_progress(self):
        env = SyncEnv([todo_entry(T1, [item("task 1", "completed"),
                                       item("task 2", "pending")]),
                       todo_entry(T0, [item("task 1", "in_progress")])],
                      mkstate(tasks=[mktask(1), mktask(2)]))
        try:
            rc, lines = self.run_follow(env, extra=("--exit-on-event",))
            self.assertEqual(rc, 0)
            self.assertEqual(sum(1 for l in lines if l["event"] == "progress"), 1)
        finally:
            env.cleanup()

    def test_quiet_cycles_emit_nothing(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = self.run_follow(env, extra=("--max-cycles", "3"))
            self.assertEqual(rc, 0)
            self.assertEqual([l for l in lines
                              if l["event"] in ("progress", "all-done")], [])
        finally:
            env.cleanup()

    def test_stale_event_once_and_persisted(self):
        # Deterministic anchor: pre-running task with an old startedAt and an
        # EMPTY transcript (no events, no last_ts) — staleness must not depend
        # on when the suite happens to run relative to the fixture timestamps.
        env = SyncEnv([], mkstate(tasks=[mktask(
            1, status="running", startedAt="2026-01-01T00:00:00+00:00")]))
        try:
            rc, lines = self.run_follow(env, extra=("--max-cycles", "3",
                                                    "--stale-min", "5"))
            stales = [l for l in lines if l["event"] == "stale"]
            self.assertEqual(len(stales), 1)             # once, not per cycle
            self.assertEqual(stales[0]["task"], 1)
            self.assertGreater(stales[0]["stalledMin"], 5)
            self.assertIsNotNone(env.state()["tasks"][0]["staleNotifiedAt"])
            rc2, lines2 = self.run_follow(env, extra=("--max-cycles", "2",
                                                      "--stale-min", "5"))
            self.assertEqual([l for l in lines2 if l["event"] == "stale"], [])
        finally:
            env.cleanup()

    def test_live_lock_refuses_dead_lock_taken_over(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1)]))
        lock = os.path.join(os.path.dirname(env.state_path), "whendone-tail.lock")
        try:
            with open(lock, "w") as f:
                f.write(str(os.getpid()))                # alive -> refuse
            rc, lines = self.run_follow(env, extra=("--max-cycles", "1"))
            self.assertEqual(rc, 4)
            self.assertEqual(lines[-1]["event"], "already-running")
            with open(lock, "w") as f:
                f.write("999999999")                     # dead -> take over
            rc2, _ = self.run_follow(env, extra=("--max-cycles", "1"))
            self.assertEqual(rc2, 0)
            self.assertFalse(os.path.exists(lock))       # released on exit
        finally:
            env.cleanup()

    def test_job_id_mismatch_exits_3(self):
        env = SyncEnv([], mkstate(tasks=[mktask(1)]))
        try:
            rc, lines = self.run_follow(env, extra=("--job-id", "OTHER"))
            self.assertEqual(rc, 3)
            self.assertEqual(lines[-1]["event"], "ownership-lost")
        finally:
            env.cleanup()

    def test_paused_state_exits_clean(self):
        env = SyncEnv([], mkstate(status="paused", tasks=[mktask(1)]))
        try:
            rc, lines = self.run_follow(env)
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "no-op")
        finally:
            env.cleanup()

    def test_idle_fires_through_follow_wiring(self):
        # End-to-end proof that follow() actually calls check_idle -- anchor is
        # a fixed past date (like test_stale_event_once_and_persisted) so the
        # real datetime.now() the loop uses is always far enough past it.
        env = SyncEnv([], mkstate(tasks=[
            mktask(1, status="done", finishedAt="2026-01-01T00:00:00+00:00"),
            mktask(2, status="pending"),
        ]))
        try:
            rc, lines = self.run_follow(env, extra=("--max-cycles", "1",
                                                    "--stale-min", "5"))
            idles = [l for l in lines if l["event"] == "idle"]
            self.assertEqual(len(idles), 1)
            self.assertEqual(idles[0]["nextTask"], "task 2")
            self.assertIsNotNone(env.state().get("idleNotifiedAt"))
        finally:
            env.cleanup()


class IdleCheckTest(unittest.TestCase):
    """D5 (2026-08-14 rework): job-level 'no task in flight' gap check. Direct
    calls to check_idle (rather than through follow(), like check_staleness's
    coverage above) so the anchor/notified timestamps are fully controlled --
    the re-arm case (c) specifically needs a newer ANCHOR, not just a later
    `now`, and only synthetic timestamps make that non-vacuous."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "whendone-state.json")

    def tearDown(self):
        self.tmp.cleanup()

    def _now(self, iso):
        return tp.token_usage.parse_ts(iso)

    def test_a_fires_once_past_threshold_and_persists(self):
        anchor = "2026-07-18T09:00:00+00:00"
        now = self._now("2026-07-18T09:06:00+00:00")   # 6 min > stale_min=5
        state = mkstate(tasks=[mktask(1, status="done", finishedAt=anchor),
                               mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        evs = tp.check_idle(self.state_path, state, now, 5, None)
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev["event"], "idle")
        self.assertEqual(ev["nextTask"], "task 2")
        self.assertAlmostEqual(ev["idleMin"], 6.0, places=1)
        self.assertEqual(state["idleNotifiedAt"], now.isoformat())
        self.assertEqual(tp.load_state(self.state_path)["idleNotifiedAt"],
                         now.isoformat())

    def test_b_second_cycle_same_anchor_does_not_repeat(self):
        anchor = "2026-07-18T09:00:00+00:00"
        now1 = self._now("2026-07-18T09:06:00+00:00")
        state = mkstate(tasks=[mktask(1, status="done", finishedAt=anchor),
                               mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        first = tp.check_idle(self.state_path, state, now1, 5, None)
        self.assertEqual(len(first), 1)
        now2 = self._now("2026-07-18T09:30:00+00:00")   # later `now`, same anchor
        second = tp.check_idle(self.state_path, state, now2, 5, None)
        self.assertEqual(second, [])

    def test_c_newer_anchor_reopens_a_fresh_gap(self):
        anchor1 = "2026-07-18T09:00:00+00:00"
        now1 = self._now("2026-07-18T09:06:00+00:00")   # fires; idleNotifiedAt=09:06
        state = mkstate(tasks=[mktask(1, status="done", finishedAt=anchor1),
                               mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        first = tp.check_idle(self.state_path, state, now1, 5, None)
        self.assertEqual(len(first), 1)
        # A LATER task finishes at 09:10 -- strictly after the 09:06 notified
        # stamp, i.e. a genuinely newer anchor, not just a later `now`.
        state["tasks"].append(mktask(3, status="done",
                                      finishedAt="2026-07-18T09:10:00+00:00"))
        now2 = self._now("2026-07-18T09:20:00+00:00")   # 10 min past the new anchor
        second = tp.check_idle(self.state_path, state, now2, 5, None)
        self.assertEqual(len(second), 1)
        self.assertAlmostEqual(second[0]["idleMin"], 10.0, places=1)
        self.assertEqual(state["idleNotifiedAt"], now2.isoformat())

    def test_d_running_task_never_fires(self):
        state = mkstate(tasks=[mktask(1, status="running",
                                       startedAt="2026-01-01T00:00:00+00:00"),
                               mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        now = self._now("2026-07-18T09:06:00+00:00")
        evs = tp.check_idle(self.state_path, state, now, 5, None)
        self.assertEqual(evs, [])

    def test_e_all_done_never_fires(self):
        state = mkstate(tasks=[mktask(1, status="done",
                                       finishedAt="2026-01-01T00:00:00+00:00")])
        tp.write_state(self.state_path, state)
        now = self._now("2026-07-18T09:06:00+00:00")
        evs = tp.check_idle(self.state_path, state, now, 5, None)
        self.assertEqual(evs, [])

    def test_f_fresh_job_anchors_on_job_started_at(self):
        state = mkstate(startedAt="2026-07-18T09:00:00+00:00",
                        tasks=[mktask(1, status="pending")])
        tp.write_state(self.state_path, state)
        now = self._now("2026-07-18T09:06:00+00:00")   # 6 min > stale_min=5
        evs = tp.check_idle(self.state_path, state, now, 5, None)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["nextTask"], "task 1")

    def test_anchor_prefers_resumed_at_over_started_at(self):
        state = mkstate(startedAt="2026-01-01T00:00:00+00:00",
                        resumedAt="2026-07-18T09:00:00+00:00",
                        tasks=[mktask(1, status="pending")])
        tp.write_state(self.state_path, state)
        # If startedAt (way in the past) were used instead, this would fire
        # with a huge idleMin instead of ~6.
        now = self._now("2026-07-18T09:06:00+00:00")
        evs = tp.check_idle(self.state_path, state, now, 5, None)
        self.assertEqual(len(evs), 1)
        self.assertAlmostEqual(evs[0]["idleMin"], 6.0, places=1)

    def test_resume_does_not_count_the_pause_as_idle(self):
        """D0: pause time is its OWN bucket. resumedAt is a co-equal anchor
        candidate, not a fallback -- a resumed job whose earlier tasks are
        already done otherwise anchors on the pre-pause finish and fires
        `idle` seconds after resume with the entire pause as idleMin (and
        under --exit-on-event burns the L2 ladder's single relaunch)."""
        state = mkstate(startedAt="2026-07-18T09:00:00+00:00",
                        pausedAt="2026-07-18T10:05:00+00:00", pausedTotalMin=235,
                        resumedAt="2026-07-18T14:00:00+00:00",
                        tasks=[mktask(1, status="done",
                                      finishedAt="2026-07-18T10:05:00+00:00"),
                               mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        self.assertEqual(                                  # 30s after resume
            tp.check_idle(self.state_path, state,
                          self._now("2026-07-18T14:00:30+00:00"), 5, None), [])
        evs = tp.check_idle(self.state_path, state,        # 6 min after resume
                            self._now("2026-07-18T14:06:00+00:00"), 5, None)
        self.assertEqual(len(evs), 1)                      # a REAL post-resume gap
        self.assertAlmostEqual(evs[0]["idleMin"], 6.0, places=1)

    def test_done_task_after_resume_still_wins_the_anchor(self):
        """Co-equal, not a swap: the newest of (done finishes, resumedAt)."""
        state = mkstate(startedAt="2026-07-18T09:00:00+00:00",
                        resumedAt="2026-07-18T14:00:00+00:00",
                        tasks=[mktask(1, status="done",
                                      finishedAt="2026-07-18T14:10:00+00:00"),
                               mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        evs = tp.check_idle(self.state_path, state,
                            self._now("2026-07-18T14:16:00+00:00"), 5, None)
        self.assertEqual(len(evs), 1)
        self.assertAlmostEqual(evs[0]["idleMin"], 6.0, places=1)

    def test_source_b_running_job_never_emits_idle(self):
        # My ruling (D5 gate): Source B's between-phase gaps are normal
        # (journal-driven, no todo to point the model at) -- must never fire.
        state = mkstate(source="b", tasks=[
            mktask(1, status="done", finishedAt="2026-01-01T00:00:00+00:00"),
            mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        now = self._now("2026-07-18T09:06:00+00:00")
        evs = tp.check_idle(self.state_path, state, now, 5, None)
        self.assertEqual(evs, [])

    def test_source_c_running_job_never_emits_idle(self):
        state = mkstate(source="c", tasks=[
            mktask(1, status="done", finishedAt="2026-01-01T00:00:00+00:00"),
            mktask(2, status="pending")])
        tp.write_state(self.state_path, state)
        now = self._now("2026-07-18T09:06:00+00:00")
        evs = tp.check_idle(self.state_path, state, now, 5, None)
        self.assertEqual(evs, [])


class SourceCFollowTest(unittest.TestCase):
    def _follow(self, env, extra=()):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = tp.main([env.state_path, "--follow", "--interval", "0.01",
                          "--debounce", "0", "--projects-dir", env.projects, *extra])
        return rc, [json.loads(l) for l in buf.getvalue().splitlines() if l.strip()]

    def test_watcher_exits_zero_on_all_done_with_uncalibrated_label(self):
        env = SyncEnv([
            todo_entry(T0, [item("only step", "in_progress")], mid="m1"),
            todo_entry(T1, [item("only step", "completed")], mid="m2"),
        ], mkstate(source="c", tasks=[], originalTotalMin=None))
        try:
            rc, lines = self._follow(env, extra=("--max-cycles", "3"))
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "all-done")
            self.assertIn("uncalibrated", lines[-1].get("etaText") or "")
        finally:
            env.cleanup()

    def test_stale_fires_once_for_a_hung_mirrored_item(self):
        env = SyncEnv([todo_entry(T0, [item("long step", "in_progress")], mid="m1")],
                      mkstate(source="c", tasks=[], originalTotalMin=None))
        try:
            rc, lines = self._follow(env, extra=("--max-cycles", "3",
                                                 "--stale-min", "0.001"))
            stale = [l for l in lines if l["event"] == "stale"]
            self.assertEqual(len(stale), 1)
            self.assertEqual(stale[0]["name"], "long step")
            self.assertIsNotNone(env.state()["tasks"][0].get("staleNotifiedAt"))
        finally:
            env.cleanup()

    def test_lock_released_after_all_done(self):
        env = SyncEnv([
            todo_entry(T0, [item("only step", "completed")], mid="m1"),
        ], mkstate(source="c", tasks=[], originalTotalMin=None))
        try:
            rc, lines = self._follow(env, extra=("--max-cycles", "3"))
            self.assertEqual(lines[-1]["event"], "all-done")
            lock = os.path.join(os.path.dirname(env.state_path), "whendone-tail.lock")
            self.assertFalse(os.path.exists(lock))
        finally:
            env.cleanup()


def wf_started(aid):
    return {"type": "started", "key": "v2:" + "0" * 63 + "1", "agentId": aid}


def wf_result(aid):
    return dict(wf_started(aid), type="result", result="ok")


def agent_entry(ts, text):
    return {"type": "user", "timestamp": ts,
            "message": {"role": "user", "content": text}}


B_A1, B_A2, B_A3 = "a" * 17, "b1" + "c" * 15, "d" * 17
BT0, BT1, BT2 = ("2026-07-18T09:05:00.000Z", "2026-07-18T09:20:00.000Z",
                 "2026-07-18T09:35:00.000Z")


def mkstate_b(**kw):
    d = mkstate(source="b", workflowRunId="wf_test01-abc",
                tasks=[dict(mktask(1, name="Scan", category="review"),
                            wdTag="scan", agentsExpected=2),
                       dict(mktask(2, name="Fix", category="judgment-coding"),
                            wdTag="fix", agentsExpected=1)])
    d.update(kw)
    return d


class WfEnv(SyncEnv):
    """SyncEnv + a workflow run dir under projects/proj/sidA/."""
    def __init__(self, state_dict, journal=(), agents=()):
        super().__init__([], state_dict)
        self.run_dir = os.path.join(self.projects, "proj", "sidA",
                                    "subagents", "workflows", "wf_test01-abc")
        os.makedirs(self.run_dir)
        write_jsonl(os.path.join(self.run_dir, "journal.jsonl"), list(journal))
        for aid, entries in agents:
            write_jsonl(os.path.join(self.run_dir, "agent-%s.jsonl" % aid),
                        list(entries))

    def finish_run(self, status="completed"):
        # Real record shape (surveyed 2026-07-19): "status" always present;
        # killed/failed runs get a record too, so tests must write one.
        wf = os.path.join(self.projects, "proj", "sidA", "workflows")
        os.makedirs(wf, exist_ok=True)
        with open(os.path.join(wf, "wf_test01-abc.json"), "w") as f:
            json.dump({"runId": "wf_test01-abc", "status": status}, f)


class SourceBObserveTest(unittest.TestCase):
    def test_phase_starts_and_counters(self):
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1), wf_started(B_A2)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go")]),
                            (B_A2, [agent_entry(BT1, "[wd:scan] go")])])
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            st = env.state()
            t1 = st["tasks"][0]
            self.assertEqual(t1["status"], "running")
            self.assertEqual(t1["startedAt"],
                             tp.token_usage.parse_ts(BT0).isoformat())
            self.assertEqual((t1["agentsStarted"], t1["agentsDone"]), (2, 0))
            self.assertEqual((st["wfAgentsStarted"], st["wfAgentsDone"]), (2, 0))
            self.assertEqual(st["tasks"][1]["status"], "pending")
        finally:
            env.cleanup()

    def test_display_done_when_expected_met_and_none_inflight(self):
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1), wf_result(B_A1),
                             wf_started(B_A2), wf_result(B_A2)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")]),
                            (B_A2, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT2, "x")])])
        try:
            rc, lines = env.run_one_shot()
            st = env.state()
            t1 = st["tasks"][0]
            self.assertEqual(t1["status"], "done")
            self.assertEqual(t1["finishedAt"],
                             tp.token_usage.parse_ts(BT2).isoformat())
            self.assertIsNone(t1["actualMin"])  # no row before finalize (B4)
            ev = [l for l in lines if l.get("event") == "progress"]
            self.assertTrue(ev and ev[-1]["agentsDone"] == 2)
        finally:
            env.cleanup()

    def test_late_agent_reverts_display_done(self):
        st = mkstate_b()
        st["tasks"][0].update(status="done", startedAt="2026-07-18T09:05:00+00:00",
                              finishedAt="2026-07-18T09:20:00+00:00",
                              agentsStarted=2, agentsDone=2)
        env = WfEnv(st,
                    journal=[wf_started(B_A1), wf_result(B_A1),
                             wf_started(B_A2), wf_result(B_A2),
                             wf_started(B_A3)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")]),
                            (B_A2, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")]),
                            (B_A3, [agent_entry(BT2, "[wd:scan] go")])])
        try:
            env.run_one_shot()
            self.assertEqual(env.state()["tasks"][0]["status"], "running")
        finally:
            env.cleanup()

    def test_untagged_agents_counted_job_level_only(self):
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1)],
                    agents=[(B_A1, [agent_entry(BT0, "no tag at all")])])
        try:
            env.run_one_shot()
            st = env.state()
            self.assertEqual(st["wfAgentsStarted"], 1)
            self.assertEqual(st["tasks"][0]["status"], "pending")
        finally:
            env.cleanup()

    def test_run_dir_missing_tail_unavailable_once(self):
        env = SyncEnv([], mkstate_b(workflowRunId="wf_absent-run1"))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            evs = [l for l in lines if l.get("event") == "tail-unavailable"]
            self.assertEqual(len(evs), 1)
            self.assertIn("run dir", evs[0]["reason"])
        finally:
            env.cleanup()

    def test_drift_event_once_and_no_phase_transitions(self):
        env = WfEnv(mkstate_b(),
                    journal=[dict(wf_started(B_A1), key="v9:" + "0" * 64)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go")])])
        try:
            rc, lines = env.run_one_shot()
            drift = [l for l in lines if l.get("event") == "journal-format-drift"]
            self.assertEqual(len(drift), 1)
            st = env.state()
            self.assertTrue(st["wfDriftNotified"])
            self.assertEqual(st["tasks"][0]["status"], "pending")
            rc2, lines2 = env.run_one_shot()   # second cycle: no repeat
            self.assertFalse([l for l in lines2
                              if l.get("event") == "journal-format-drift"])
        finally:
            env.cleanup()

    def test_drift_and_completed_run_terminates_all_done(self):
        """FIX 1: drift (>20% bad journal lines) discovered on the SAME cycle
        the completion record already exists must not leave the watcher
        looping forever — degrade to all-done with every task marked done,
        NO calibration rows (drift means no per-phase attribution)."""
        env = WfEnv(mkstate_b(),
                    journal=[dict(wf_started(B_A1), key="v9:" + "0" * 64)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go")])])
        env.finish_run()
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj") as ap:
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            drift = [l for l in lines if l.get("event") == "journal-format-drift"]
            self.assertEqual(len(drift), 1)
            self.assertEqual(lines[-1]["event"], "all-done")
            st = env.state()
            self.assertTrue(all(t["status"] == "done" for t in st["tasks"]))
            self.assertTrue(all(t["actualMin"] is None for t in st["tasks"]))
            ap.assert_not_called()               # no rows: agents counted, phases unknown

            # second cycle: idempotent — no re-emitted drift, stays all-done
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj") as ap2:
                rc2, lines2 = env.run_one_shot()
            self.assertEqual(rc2, 0)
            self.assertFalse([l for l in lines2
                              if l.get("event") == "journal-format-drift"])
            self.assertEqual(lines2[-1]["event"], "all-done")
            ap2.assert_not_called()
        finally:
            env.cleanup()

    def test_all_done_agents_untagged_is_drift_not_silent(self):
        """Regression (2026-11-28, CC 2.1.314): every agent finished, none
        attributed — phases closed done with actualMin null and no event. Now:
        journal-format-drift once (with a reason), still no calibration rows."""
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1), wf_result(B_A1),
                             wf_started(B_A2), wf_result(B_A2)],
                    agents=[(B_A1, [agent_entry(BT0, "untagged"),
                                    agent_entry(BT1, "x")]),
                            (B_A2, [agent_entry(BT0, "untagged"),
                                    agent_entry(BT2, "x")])])
        env.finish_run()
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj") as ap:
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            drift = [l for l in lines if l.get("event") == "journal-format-drift"]
            self.assertEqual(len(drift), 1)
            self.assertIn("tag", drift[0]["reason"])
            self.assertEqual(lines[-1]["event"], "all-done")
            st = env.state()
            self.assertTrue(st["wfDriftNotified"])
            self.assertEqual((st["wfAgentsStarted"], st["wfAgentsDone"]), (2, 2))
            ap.assert_not_called()
        finally:
            env.cleanup()

    def test_one_tagged_agent_is_not_tag_drift(self):
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1), wf_result(B_A1), wf_started(B_A2)],
                    agents=[(B_A1, [agent_entry(BT0, "untagged"),
                                    agent_entry(BT1, "x")]),
                            (B_A2, [agent_entry(BT1, "[wd:scan] go")])])
        try:
            rc, lines = env.run_one_shot()
            self.assertFalse([l for l in lines
                              if l.get("event") == "journal-format-drift"])
            self.assertEqual(env.state()["tasks"][0]["status"], "running")
        finally:
            env.cleanup()

    def test_killed_record_does_not_finalize(self):
        """A session kill writes the completion record too (status "killed",
        observed live 2026-07-19, B12 resume drill): the tailer must keep the
        job open — no all-done, no calibration rows, no phase stamped done off
        the dead run — so a later resume can relaunch and finish it."""
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1), wf_result(B_A1)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "done")])])
        env.finish_run(status="killed")
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj") as ap:
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertFalse([l for l in lines if l.get("event") == "all-done"])
            st = env.state()
            self.assertNotEqual(st["tasks"][1]["status"], "done")
            self.assertTrue(all(t["actualMin"] is None for t in st["tasks"]))
            ap.assert_not_called()
        finally:
            env.cleanup()

    def test_source_x_still_unsupported(self):
        env = SyncEnv([], mkstate(source="x"))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(lines[0]["event"], "unsupported-source")
        finally:
            env.cleanup()


class DebounceGateTest(unittest.TestCase):
    """The sync_cycle gate: suppressed change-cycles coalesce into the next
    rendered event (the follow loop drives _render_ok/_force_render)."""
    def test_suppressed_then_coalesced(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1), mktask(2)]))
        try:
            import argparse as ap
            args = ap.Namespace(job_id=None, projects_dir=env.projects, now=None,
                                stale_min=None, _render_ok=False)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                _, ev1 = tp.sync_cycle(env.state_path,
                                       tp.token_usage.parse_ts(T2), args)
            self.assertEqual([e for e in ev1
                              if e.get("event") in ("progress", "all-done")], [])
            self.assertTrue(args._pending)
            self.assertEqual(args._pending_names, ["task 1"])
            args._render_ok, args._force_render = True, True
            with contextlib.redirect_stdout(buf):
                _, ev2 = tp.sync_cycle(env.state_path,
                                       tp.token_usage.parse_ts(T2), args)
            prog = [e for e in ev2 if e.get("event") == "progress"][-1]
            self.assertEqual(prog["justDone"], ["task 1"])   # carried over
        finally:
            env.cleanup()

    def test_no_transition_complete_job_still_fires_all_done(self):
        """N10: all-done must fire on a cycle with NO in-cycle transition at
        all (no completions, no displays) as long as the job is already
        complete and not held — it is no longer gated on
        `bool(completions or displays)`. Fixture: both tasks are already
        `done` and confirmed (no `unconfirmed`) before this cycle even runs,
        the transcript contributes nothing new, and the debounce window is
        OPEN (`_render_ok=False`, no `_force_render`) — the old
        `all_done_now = bool(completions or displays) and complete and not
        held` gate would evaluate to False here and swallow the event; this
        pins that a revert back to that gate would be caught."""
        done1 = mktask(1, status="done",
                      startedAt=tp.token_usage.parse_ts(T0).isoformat(),
                      finishedAt=tp.token_usage.parse_ts(T1).isoformat(),
                      actualMin=5.0)
        done2 = mktask(2, status="done",
                      startedAt=tp.token_usage.parse_ts(T1).isoformat(),
                      finishedAt=tp.token_usage.parse_ts(T2).isoformat(),
                      actualMin=7.0)
        env = SyncEnv([], mkstate(tasks=[done1, done2]))
        try:
            import argparse as ap
            args = ap.Namespace(job_id=None, projects_dir=env.projects, now=None,
                                stale_min=None, _render_ok=False)   # window OPEN
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                _, events = tp.sync_cycle(env.state_path,
                                          tp.token_usage.parse_ts(T3), args)
            self.assertEqual(len([e for e in events
                                  if e.get("event") == "all-done"]), 1)
            self.assertFalse(getattr(args, "_pending", False))   # not deferred
        finally:
            env.cleanup()

    def test_display_close_all_done_bypasses_debounce(self):
        """D2 + D11: an all-`unconfirmed` job's terminal cycle carries only
        `displays`, no `completions` — so all_done_now must count displays too,
        or the job's LAST transition gets swallowed by an open debounce window
        and the all-done wake is delayed to whenever the next cycle happens to
        land. Companion to CompletionPipelineTest's ruled trade-off test: that
        one pins that a forgetful job terminates at all, this one pins that it
        terminates on the cycle that finished it. `now` is pushed to T3 (15 min
        past the transcript's last entry T1) rather than T2's 7 min so N3's
        quiet-transcript grace (unconfirmed close held under staleAfterMin,
        default 10) isn't itself what's gating all-done here — this test is
        about the debounce gate, not the grace."""
        env = SyncEnv([dispatch_entry(T0, "tu-1", "task 1"),
                       result_entry(T1, "tu-1")],
                      mkstate(tasks=[mktask(1)]))
        try:
            import argparse as ap
            args = ap.Namespace(job_id=None, projects_dir=env.projects, now=None,
                                stale_min=None, _render_ok=False)   # window OPEN
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                _, events = tp.sync_cycle(env.state_path,
                                          tp.token_usage.parse_ts(T3), args)
            self.assertEqual(len([e for e in events
                                  if e.get("event") == "all-done"]), 1)
            self.assertFalse(getattr(args, "_pending", False))   # not deferred
            self.assertTrue(env.state()["tasks"][0]["unconfirmed"])
        finally:
            env.cleanup()

    def test_all_done_and_slip_bypass_debounce(self):
        """D11: all-done (and the slipAlert it can reveal) must render+emit in
        the SAME cycle even while the debounce window is open (_render_ok=False,
        no _force_render) — only a plain progress completion stays debounced.
        Fixture mirrors FinishCycleTest.test_slip_alert_once's slip math, but
        the completing task is the job's LAST one, so this cycle is all-done."""
        done = mktask(1, status="done", actualMin=30.0,
                      startedAt="2026-07-18T09:00:00+00:00",
                      finishedAt="2026-07-18T09:30:00+00:00")
        env = SyncEnv([todo_entry(T0, [item("task 2", "in_progress")]),
                       todo_entry(T1, [item("task 2", "completed")])],
                      mkstate(originalTotalMin=10, tasks=[done, mktask(2)]))
        try:
            import argparse as ap
            args = ap.Namespace(job_id=None, projects_dir=env.projects, now=None,
                                stale_min=None, _render_ok=False)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                _, events = tp.sync_cycle(env.state_path,
                                          tp.token_usage.parse_ts(T2), args)
            all_done_evs = [e for e in events if e.get("event") == "all-done"]
            self.assertEqual(len(all_done_evs), 1)              # not suppressed
            self.assertTrue(all_done_evs[0].get("slipAlert"))
            self.assertFalse(getattr(args, "_pending", False))  # not deferred
            self.assertTrue(env.state()["etaAlertSent"])
        finally:
            env.cleanup()


class SourceBFinalizeTest(unittest.TestCase):
    def _env(self):
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1), wf_result(B_A1),
                             wf_started(B_A2), wf_result(B_A2),
                             wf_started(B_A3), wf_result(B_A3)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")]),
                            (B_A2, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")]),
                            (B_A3, [agent_entry(BT1, "[wd:fix] go"),
                                    agent_entry(BT2, "x")])])
        env.finish_run()
        return env

    def test_finalize_appends_one_row_per_phase(self):
        env = self._env()
        data_dir = os.path.join(env.dir.name, "wd-data")
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=lambda row, data_dir=None:
                        (True, dict(row, actualMin=15.0))) as ap:
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            rows = [c.args[0] for c in ap.call_args_list]
            self.assertEqual([r["category"] for r in rows],
                             ["review", "judgment-coding"])
            self.assertEqual(rows[0]["startedAt"],
                             tp.token_usage.parse_ts(BT0).isoformat())
            self.assertEqual(rows[0]["finishedAt"],
                             tp.token_usage.parse_ts(BT1).isoformat())
            self.assertEqual(rows[0]["rawEstimateMin"], 10)
            self.assertEqual(rows[0]["model"], "unknown")  # no meta.json written
            st = env.state()
            self.assertTrue(all(t["status"] == "done" for t in st["tasks"]))
            self.assertEqual(st["tasks"][0]["actualMin"], 15.0)
            self.assertEqual(lines[-1]["event"], "all-done")
        finally:
            env.cleanup()

    def test_finalize_never_reappends_done_phase(self):
        env = self._env()
        st = env.state()
        st["tasks"][0].update(status="done", actualMin=9.9,
                              startedAt="2026-07-18T09:05:00+00:00",
                              finishedAt="2026-07-18T09:20:00+00:00")
        with open(env.state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=lambda row, data_dir=None:
                        (True, dict(row, actualMin=15.0))) as ap:
                env.run_one_shot()
            rows = [c.args[0] for c in ap.call_args_list]
            self.assertEqual(len(rows), 1)             # only "fix"
            self.assertEqual(rows[0]["category"], "judgment-coding")
            self.assertEqual(env.state()["tasks"][0]["actualMin"], 9.9)
        finally:
            env.cleanup()

    def test_phase_without_span_gets_no_row(self):
        env = WfEnv(mkstate_b(),
                    journal=[wf_started(B_A1), wf_result(B_A1)],
                    agents=[])                        # transcript never readable
        env.finish_run()
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj") as ap:
                rc, lines = env.run_one_shot()
            ap.assert_not_called()                    # missing evidence -> no row
            st = env.state()
            self.assertTrue(all(t["status"] == "done" for t in st["tasks"]))
            self.assertTrue(all(t["actualMin"] is None for t in st["tasks"]))
            self.assertEqual(lines[-1]["event"], "all-done")
        finally:
            env.cleanup()

    def test_append_failure_fails_soft(self):
        env = self._env()
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=RuntimeError("disk gone")):
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "all-done")
            self.assertTrue(all(t["actualMin"] is None
                                for t in env.state()["tasks"]))
        finally:
            env.cleanup()

    def test_display_done_and_finalize_same_cycle_no_duplicate_justdone(self):
        """FIX 2: a phase that display-transitions to done AND gets finalized
        in the SAME cycle must appear once in justDone, not twice."""
        env = self._env()
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=lambda row, data_dir=None:
                        (True, dict(row, actualMin=15.0))):
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            all_done = [l for l in lines if l["event"] == "all-done"]
            self.assertEqual(len(all_done), 1)
            jd = all_done[0]["justDone"]
            self.assertEqual(jd, ["Scan", "Fix"])
            self.assertEqual(len(jd), len(set(jd)))
        finally:
            env.cleanup()

    def test_uniform_meta_model_reaches_row(self):
        env = self._env()
        for aid in (B_A1, B_A2):
            with open(os.path.join(env.run_dir,
                                   "agent-%s.meta.json" % aid), "w") as f:
                json.dump({"agentType": "workflow-subagent",
                           "model": "claude-haiku-4-5-20251001"}, f)
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=lambda row, data_dir=None:
                        (True, dict(row, actualMin=15.0))) as ap:
                env.run_one_shot()
            rows = [c.args[0] for c in ap.call_args_list]
            self.assertEqual(rows[0]["model"], "claude-haiku-4-5-20251001")
        finally:
            env.cleanup()

    def test_paused_b_state_noops_without_writes(self):
        env = self._env()
        st = env.state()
        st["status"] = "paused"
        with open(env.state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        before = env.state()
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj") as ap:
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "no-op")
            ap.assert_not_called()
            self.assertEqual(env.state(), before)   # not one byte written
        finally:
            env.cleanup()

    def test_finalized_phase_with_null_actual_is_never_reappended(self):
        # the I2 crash window: done + bFinalized on disk, actualMin never written
        env = self._env()
        st = env.state()
        st["tasks"][0].update(status="done", bFinalized=True, actualMin=None,
                              startedAt="2026-07-18T09:05:00+00:00",
                              finishedAt="2026-07-18T09:20:00+00:00")
        with open(env.state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=lambda row, data_dir=None:
                        (True, dict(row, actualMin=15.0))) as ap:
                env.run_one_shot()
            rows = [c.args[0] for c in ap.call_args_list]
            self.assertEqual(len(rows), 1)              # only "fix", "scan" never again
            self.assertEqual(rows[0]["category"], "judgment-coding")
        finally:
            env.cleanup()

    def test_finalize_sets_bfinalized_with_done_marker(self):
        env = self._env()
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=lambda row, data_dir=None:
                        (True, dict(row, actualMin=15.0))):
                env.run_one_shot()
            self.assertTrue(all(t.get("bFinalized") is True
                                for t in env.state()["tasks"]))
        finally:
            env.cleanup()


class RenderOutPathHardeningTest(unittest.TestCase):
    def test_valid_absolute_html_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "out.html")
            self.assertEqual(tp._render_out_path({"artifactFile": p}), p)

    def test_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "target.html")
            open(target, "w").close()
            link = os.path.join(d, "link.html")
            try:
                os.symlink(target, link)
            except OSError as e:   # Windows: symlinks need Developer Mode or admin
                self.skipTest("cannot create symlink here: %s" % e)
            self.assertNotEqual(tp._render_out_path({"artifactFile": link}), link)

    def test_wrong_suffix_and_missing_parent_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertNotEqual(
                tp._render_out_path({"artifactFile": os.path.join(d, "x.sh")}),
                os.path.join(d, "x.sh"))
            gone = os.path.join(d, "no-such-dir", "x.html")
            self.assertNotEqual(tp._render_out_path({"artifactFile": gone}), gone)

    def test_fallback_jobid_sanitized(self):
        out = tp._render_out_path({"jobId": "../../etc/passwd"})
        self.assertNotIn("..", os.path.basename(out))
        self.assertTrue(out.startswith(tempfile.gettempdir()))


class OneShotLockTest(unittest.TestCase):
    def test_one_shot_defers_to_live_lock_holder(self):
        env = WfEnv(mkstate_b(), journal=[wf_started(B_A1), wf_result(B_A1)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")])])
        env.finish_run()
        before = env.state()
        lock = tp._lock_path(env.state_path)
        with open(lock, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))                 # this test process: alive
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj") as ap:
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 4)
            self.assertEqual(lines[-1]["event"], "already-running")
            ap.assert_not_called()
            self.assertEqual(env.state(), before)
        finally:
            os.remove(lock)
            env.cleanup()

    def test_one_shot_proceeds_past_dead_pid_lock(self):
        env = WfEnv(mkstate_b(), journal=[wf_started(B_A1), wf_result(B_A1)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")])])
        env.finish_run()
        lock = tp._lock_path(env.state_path)
        with open(lock, "w", encoding="utf-8") as f:
            f.write("99999999")                        # not a live pid
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)                    # proceeded normally
        finally:
            with contextlib.suppress(OSError):
                os.remove(lock)
            env.cleanup()


class StopRequestedTest(unittest.TestCase):
    def _stop_path(self, env):
        return os.path.join(os.path.dirname(env.state_path), "STOP")

    def test_stop_file_emits_stop_requested_and_keeps_monitoring(self):
        env = WfEnv(mkstate_b(), journal=[wf_started(B_A1)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go")])])
        open(self._stop_path(env), "w").close()
        try:
            rc, lines = env.run_one_shot()
            kinds = [e["event"] for e in lines]
            self.assertIn("stop-requested", kinds)
            self.assertEqual(kinds.index("stop-requested"), 0)   # before source events
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(self._stop_path(env)))  # tailer never deletes
        finally:
            env.cleanup()

    def test_no_stop_file_no_event(self):
        env = WfEnv(mkstate_b(), journal=[wf_started(B_A1)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go")])])
        try:
            rc, lines = env.run_one_shot()
            self.assertNotIn("stop-requested", [e["event"] for e in lines])
        finally:
            env.cleanup()

    def test_paused_status_suppresses_stop_requested(self):
        env = WfEnv(mkstate_b(), journal=[wf_started(B_A1)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go")])])
        st = env.state(); st["status"] = "paused"
        with open(env.state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        open(self._stop_path(env), "w").close()
        try:
            rc, lines = env.run_one_shot()
            self.assertNotIn("stop-requested", [e["event"] for e in lines])
        finally:
            env.cleanup()


class MatchPublishTest(unittest.TestCase):
    """_match_publish: file_path equality is normcase/normpath-insensitive;
    falls back to the description sentinel when the path doesn't line up
    (or artifactFile isn't known yet)."""

    def test_matches_on_normalized_file_path(self):
        state = {"artifactFile": "/a/b/x.html"}
        # macOS/posix os.path.normcase is a no-op, so the two spellings below
        # differ in a way only os.path.normpath resolves -- this is the half
        # of the contract that's actually exercisable on this platform.
        payload = {"file_path": "/a/b/../b/x.html", "description": "something else"}
        self.assertTrue(tp._match_publish(state, payload))

    def test_mismatched_path_falls_back_to_description_sentinel(self):
        state = {"artifactFile": "/a/b/x.html"}
        payload = {"file_path": "/somewhere/else.html",
                   "description": "WhenDone progress monitor"}
        self.assertTrue(tp._match_publish(state, payload))

    def test_neither_path_nor_description_match_fails(self):
        state = {"artifactFile": "/a/b/x.html"}
        payload = {"file_path": "/somewhere/else.html", "description": "unrelated"}
        self.assertFalse(tp._match_publish(state, payload))

    def test_no_artifact_file_in_state_falls_back_to_description(self):
        state = {"artifactFile": None}
        payload = {"file_path": "/a/b/x.html", "description": "WhenDone progress monitor"}
        self.assertTrue(tp._match_publish(state, payload))


class PublishObservationTest(unittest.TestCase):
    """sync_cycle's Source-A publish scan: records lastPublishedAt from the
    model's own Artifact tool_use entries in the transcript."""

    def test_sync_cycle_records_last_published_at_from_matching_artifact(self):
        env = SyncEnv([artifact_entry(T0, "/tmp/whendone/artifact.html")],
                      mkstate(artifactFile="/tmp/whendone/artifact.html",
                              artifactUrl="https://example.com/a", tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertEqual(env.state()["lastPublishedAt"],
                             tp.token_usage.parse_ts(T0).isoformat())
        finally:
            env.cleanup()

    def test_no_matching_artifact_leaves_last_published_at_unset(self):
        env = SyncEnv([artifact_entry(T0, "/other/path.html", description="not it")],
                      mkstate(artifactFile="/tmp/whendone/artifact.html", tasks=[mktask(1)]))
        try:
            rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertIsNone(env.state().get("lastPublishedAt"))
        finally:
            env.cleanup()


class PublishLagTest(unittest.TestCase):
    """D4: the tailer's backstop against the model finishing a wake without
    publishing -- flags publishLag on a changed event emitted while the
    PREVIOUS changed event's artifact is still unpublished. Gated to Source A
    only (D4 ruling): lastPublishedAt is only ever written on Source A's
    publish scan, so an ungated flag would false-positive on every changed
    event after the first for Source B/C, whose lastPublishedAt never leaves
    None."""

    def setUp(self):
        self.calib = tempfile.TemporaryDirectory()
        os.environ["WHENDONE_DATA_DIR"] = self.calib.name

    def tearDown(self):
        os.environ["WHENDONE_DATA_DIR"] = _MODULE_CALIB.name
        self.calib.cleanup()

    def test_first_changed_event_never_flagged(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1), mktask(2)],
                              artifactUrl="https://example.com/a"))
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:07:00+00:00")
            ev = [l for l in lines if l["event"] == "progress"][-1]
            self.assertNotIn("publishLag", ev)
        finally:
            env.cleanup()

    def test_second_changed_event_with_no_publish_ever_flags_without_since(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1), mktask(2), mktask(3)],
                              artifactUrl="https://example.com/a"))
        try:
            rc1, lines1 = env.run_one_shot(now="2026-07-18T10:07:00+00:00")
            ev1 = [l for l in lines1 if l["event"] == "progress"][-1]
            self.assertNotIn("publishLag", ev1)
            self.assertIsNone(env.state().get("lastPublishedAt"))

            write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), [
                todo_entry(T0, [item("task 1", "in_progress")]),
                todo_entry(T1, [item("task 1", "completed")]),
                todo_entry(T1, [item("task 2", "in_progress")]),
                todo_entry(T2, [item("task 2", "completed")]),
            ])
            rc2, lines2 = env.run_one_shot(now="2026-07-18T10:15:00+00:00")
            ev2 = [l for l in lines2 if l["event"] == "progress"][-1]
            self.assertTrue(ev2.get("publishLag"))
            self.assertNotIn("sincePublishMin", ev2)
        finally:
            env.cleanup()

    def test_second_changed_event_with_stale_publish_flags_with_since(self):
        env = SyncEnv([artifact_entry(T0, None),                # T0=10:00, stale by wake 2
                       todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1), mktask(2), mktask(3)],
                              artifactUrl="https://example.com/a"))
        try:
            rc1, lines1 = env.run_one_shot(now="2026-07-18T10:06:00+00:00")
            self.assertEqual(env.state()["lastPublishedAt"],
                             tp.token_usage.parse_ts(T0).isoformat())
            ev1 = [l for l in lines1 if l["event"] == "progress"][-1]
            self.assertNotIn("publishLag", ev1)               # first changed event never flagged

            write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), [
                artifact_entry(T0, None),
                todo_entry(T0, [item("task 1", "in_progress")]),
                todo_entry(T1, [item("task 1", "completed")]),
                todo_entry(T1, [item("task 2", "in_progress")]),
                todo_entry(T2, [item("task 2", "completed")]),
            ])
            rc2, lines2 = env.run_one_shot(now="2026-07-18T10:15:00+00:00")
            ev2 = [l for l in lines2 if l["event"] == "progress"][-1]
            self.assertTrue(ev2.get("publishLag"))
            self.assertEqual(ev2.get("sincePublishMin"), 15.0)   # 10:15 - 10:00
        finally:
            env.cleanup()

    def test_publish_between_two_changed_events_clears_flag(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1), mktask(2), mktask(3)],
                              artifactUrl="https://example.com/a"))
        try:
            env.run_one_shot(now="2026-07-18T10:07:00+00:00")
            self.assertIsNone(env.state().get("lastPublishedAt"))

            write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), [
                todo_entry(T0, [item("task 1", "in_progress")]),
                todo_entry(T1, [item("task 1", "completed")]),
                artifact_entry(T2, None),                    # 10:12, after wake 1's "now" (10:07)
                todo_entry(T2, [item("task 2", "in_progress")]),
                todo_entry(T3, [item("task 2", "completed")]),
            ])
            rc2, lines2 = env.run_one_shot(now="2026-07-18T10:25:00+00:00")
            ev2 = [l for l in lines2 if l["event"] == "progress"][-1]
            self.assertEqual(env.state()["lastPublishedAt"],
                             tp.token_usage.parse_ts(T2).isoformat())
            self.assertNotIn("publishLag", ev2)
        finally:
            env.cleanup()

    def test_publish_false_never_flags(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1), mktask(2), mktask(3)],
                              artifactUrl="https://example.com/a", publish=False))
        try:
            env.run_one_shot(now="2026-07-18T10:07:00+00:00")
            write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), [
                todo_entry(T0, [item("task 1", "in_progress")]),
                todo_entry(T1, [item("task 1", "completed")]),
                todo_entry(T1, [item("task 2", "in_progress")]),
                todo_entry(T2, [item("task 2", "completed")]),
            ])
            rc2, lines2 = env.run_one_shot(now="2026-07-18T10:15:00+00:00")
            ev2 = [l for l in lines2 if l["event"] == "progress"][-1]
            self.assertNotIn("publishLag", ev2)
        finally:
            env.cleanup()

    def test_no_artifact_url_never_flags(self):
        env = SyncEnv([todo_entry(T0, [item("task 1", "in_progress")]),
                       todo_entry(T1, [item("task 1", "completed")])],
                      mkstate(tasks=[mktask(1), mktask(2), mktask(3)]))  # artifactUrl stays None
        try:
            env.run_one_shot(now="2026-07-18T10:07:00+00:00")
            write_jsonl(os.path.join(env.projects, "proj", "sidA.jsonl"), [
                todo_entry(T0, [item("task 1", "in_progress")]),
                todo_entry(T1, [item("task 1", "completed")]),
                todo_entry(T1, [item("task 2", "in_progress")]),
                todo_entry(T2, [item("task 2", "completed")]),
            ])
            rc2, lines2 = env.run_one_shot(now="2026-07-18T10:15:00+00:00")
            ev2 = [l for l in lines2 if l["event"] == "progress"][-1]
            self.assertNotIn("publishLag", ev2)
        finally:
            env.cleanup()

    def test_source_b_never_flagged_even_with_stale_prior_changed_event(self):
        # D4 ruling: Source B shares finish_cycle but never runs the publish
        # scan, so lastPublishedAt would stay None forever. Prove the gate
        # actually suppresses the flag rather than the scenario being
        # vacuously unflagged (lastChangedEventAt is pre-seeded here so
        # `prev is not None` is true going in -- without the source gate this
        # would trip on "lastpub is None").
        env = WfEnv(mkstate_b(artifactUrl="https://example.com/a.html"),
                    journal=[wf_started(B_A1), wf_result(B_A1),
                             wf_started(B_A2), wf_result(B_A2),
                             wf_started(B_A3), wf_result(B_A3)],
                    agents=[(B_A1, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")]),
                            (B_A2, [agent_entry(BT0, "[wd:scan] go"),
                                    agent_entry(BT1, "x")]),
                            (B_A3, [agent_entry(BT1, "[wd:fix] go"),
                                    agent_entry(BT2, "x")])])
        env.finish_run()
        st = env.state()
        st["lastChangedEventAt"] = "2026-07-18T08:00:00+00:00"
        with open(env.state_path, "w", encoding="utf-8") as f:
            json.dump(st, f)
        try:
            with unittest.mock.patch.object(
                    tp.append_calibration, "append_obj",
                    side_effect=lambda row, data_dir=None:
                        (True, dict(row, actualMin=15.0))):
                rc, lines = env.run_one_shot()
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1]["event"], "all-done")
            self.assertNotIn("publishLag", lines[-1])
            self.assertIsNone(env.state().get("lastPublishedAt"))
        finally:
            env.cleanup()


class InProgressReopensDisplayCloseTest(unittest.TestCase):
    """N4 / R7 regression (forensics §Consequence 2): in_progress evidence must
    revert a provisional display-close, not leave the task falsely done."""

    def test_in_progress_after_display_close_reopens(self):
        done_task = mktask(1, name="Alpha", status="done",
                           startedAt=tp.token_usage.parse_ts(T0).isoformat(),
                           finishedAt=tp.token_usage.parse_ts(T1).isoformat())
        done_task["unconfirmed"] = True
        env = SyncEnv([dispatch_entry(T0, "tu-1", "Alpha", background=True),
                       notification_entry(T1, "tu-1"),
                       todo_entry(T2, [item("Alpha", "in_progress")])],
                      mkstate(tasks=[done_task]))
        try:
            env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "running")
            self.assertIsNone(t["finishedAt"])
            self.assertNotIn("unconfirmed", t)
        finally:
            env.cleanup()

    def test_completed_todo_still_upgrades_not_reopens(self):
        done_task = mktask(1, name="Alpha", status="done",
                           startedAt=tp.token_usage.parse_ts(T0).isoformat(),
                           finishedAt=tp.token_usage.parse_ts(T1).isoformat())
        done_task["unconfirmed"] = True
        env = SyncEnv([dispatch_entry(T0, "tu-1", "Alpha", background=True),
                       notification_entry(T1, "tu-1"),
                       todo_entry(T2, [item("Alpha", "in_progress")]),
                       todo_entry(T3, [item("Alpha", "completed")])],
                      mkstate(tasks=[done_task]))
        try:
            env.run_one_shot()
            t = env.state()["tasks"][0]
            self.assertEqual(t["status"], "done")
            self.assertNotIn("unconfirmed", t)
            self.assertEqual(t["finishedAt"], tp.token_usage.parse_ts(T3).isoformat())
        finally:
            env.cleanup()


class AllDoneGraceTest(unittest.TestCase):
    """N3: an unconfirmed final close holds all-done until the transcript has been
    quiet for staleAfterMin (default 10)."""

    def _state(self):
        t1 = mktask(1, name="Alpha", status="done",
                    startedAt=tp.token_usage.parse_ts(T0).isoformat(),
                    finishedAt=tp.token_usage.parse_ts(T1).isoformat(),
                    actualMin=5.0)
        t2 = mktask(2, name="Beta", status="done",
                    startedAt=tp.token_usage.parse_ts(T1).isoformat(),
                    finishedAt=tp.token_usage.parse_ts(T2).isoformat())
        t2["unconfirmed"] = True
        return mkstate(tasks=[t1, t2])

    def _events(self, ev_lines):
        return [e.get("event") for e in ev_lines]

    def test_active_transcript_holds_all_done(self):
        # newest transcript entry T3 = 10:20Z; now 10:25Z -> 5 min quiet < 10 -> held
        env = SyncEnv([todo_entry(T3, [item("off-plan work", "in_progress")])],
                      self._state())
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:25:00+00:00")
            evs = self._events(lines)
            self.assertNotIn("all-done", evs)
            self.assertIn("progress", evs)          # one-shot forces a render
        finally:
            env.cleanup()

    def test_quiet_transcript_fires_all_done(self):
        env = SyncEnv([todo_entry(T3, [item("off-plan work", "in_progress")])],
                      self._state())
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:31:00+00:00")  # 11 min quiet
            self.assertIn("all-done", self._events(lines))
        finally:
            env.cleanup()

    def test_no_transcript_timestamp_never_holds(self):
        env = SyncEnv([], self._state())
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:25:00+00:00")
            self.assertIn("all-done", self._events(lines))
        finally:
            env.cleanup()

    def test_confirmed_closes_fire_immediately(self):
        st = self._state()
        st["tasks"][1].pop("unconfirmed")
        env = SyncEnv([todo_entry(T3, [item("off-plan work", "in_progress")])], st)
        try:
            rc, lines = env.run_one_shot(now="2026-07-18T10:25:00+00:00")
            self.assertIn("all-done", self._events(lines))
        finally:
            env.cleanup()


if __name__ == "__main__":
    unittest.main()
