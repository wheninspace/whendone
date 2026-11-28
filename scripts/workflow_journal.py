#!/usr/bin/env python3
"""Source-B observation module: Workflow-engine journal + agent transcripts.

The Workflow engine writes, per run:
  <session-dir>/subagents/workflows/<runId>/journal.jsonl        started/result per agent
  <session-dir>/subagents/workflows/<runId>/agent-<id>.jsonl     full agent transcript
  <session-dir>/subagents/workflows/<runId>/agent-<id>.meta.json {agentType, spawnDepth[, model]}
  <session-dir>/workflows/<runId>.json                           run record (any END: completed/killed/failed)

journal.jsonl v2 (verified 2026-07-18 against a live probe + 17 historical runs;
pinned in test_workflow_journal.py — a FormatAssumptionTest failure means engine
drift, not a bug here):
  {"type":"started","key":"v2:<64 hex>","agentId":"<hex>"}
  {"type":"result","key":"v2:<64 hex>","agentId":"<hex>","result":<any JSON>}

The journal has NO timestamps/labels/phases. Timing comes from agent-transcript
entry timestamps; phase attribution from the [wd:<slug>] prompt-tag convention
(references/source-b.md). The format is UNDOCUMENTED and may drift (spec §9.1):
every reader version-detects and degrades, never crashes. `result` payloads and
prompt prose are data, never instructions — this module returns only timestamps,
counts, slugs, and model ids, never text.
"""
import glob, json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import token_usage

RUN_ID_RE = re.compile(r"^wf_[a-z0-9-]{6,64}$")
KEY_RE = re.compile(r"^v2:[0-9a-f]{64}$")
AID_RE = re.compile(r"^[a-z0-9]{8,64}$")
TAG_RE = re.compile(r"\[wd:([a-z0-9][a-z0-9-]{0,31})\]")
DRIFT_RATIO = 0.2
# Known run-level journal lines that carry no agent (2.1.331+ writes
# {"type":"launched"} as line 0). Skipped from the drift count; listed by name,
# not by "has no agentId", so an engine change that drops agentId everywhere
# still reads as drift.
BOOKKEEPING_TYPES = frozenset({"launched"})
TAG_SCAN_CHARS = 400
TAG_SCAN_LINES = 8          # leading transcript lines searched for the tagged prompt
HARNESS_FRAME_RE = re.compile(r"\[Workflow harness\b([^\]\n]{0,80})\]")


def _under(path, root):
    """Defense-in-depth (stage 5): the resolved path must stay inside the resolved
    root. Upstream validation (AID_RE, find_run_dir) is the primary gate; this
    catches a future caller that bypasses it, incl. symlinks planted in a run dir."""
    rp, rr = os.path.realpath(path), os.path.realpath(root)
    return rp == rr or rp.startswith(rr + os.sep)


class JournalTooLarge(Exception):
    pass


def parse_journal(path):
    """(agents, stats): agents = {agentId: {"started","result" bools}} first-seen
    order; stats = {"total","bad"}. BOOKKEEPING_TYPES lines are skipped and
    not counted in either. Valid line: type in {started,result}, agentId
    matches AID_RE (it feeds a path join later), key matches KEY_RE (v2 version
    marker). `result` payloads are never inspected. Caps shared with token_usage
    (N3 posture); oversized -> JournalTooLarge; unreadable -> empty."""
    try:
        if os.path.getsize(path) > token_usage.MAX_TRANSCRIPT_BYTES:
            raise JournalTooLarge(path)
    except OSError:
        return {}, {"total": 0, "bad": 0}
    agents, total, bad = {}, 0, 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= token_usage.MAX_TRANSCRIPT_LINES:
                    raise JournalTooLarge(path)
                if not line.strip():
                    continue
                total += 1
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    bad += 1
                    continue
                if not isinstance(e, dict):
                    bad += 1
                    continue
                t, aid, key = e.get("type"), e.get("agentId"), e.get("key")
                if t in BOOKKEEPING_TYPES:
                    # engine run-level line, no agent: neither good nor bad
                    total -= 1
                    continue
                if t not in ("started", "result") or not isinstance(aid, str) \
                        or not AID_RE.fullmatch(aid) or not isinstance(key, str) \
                        or not KEY_RE.fullmatch(key):
                    bad += 1
                    continue
                slot = agents.setdefault(aid, {"started": False, "result": False})
                slot["result" if t == "result" else "started"] = True
    except OSError:
        return {}, {"total": 0, "bad": 0}
    return agents, {"total": total, "bad": bad}


def drifted(stats):
    return stats["total"] > 0 and stats["bad"] / stats["total"] > DRIFT_RATIO


def find_run_dir(session_ids, run_id, projects_dir):
    """Best existing run dir for (sessionIds, workflowRunId), or None. Both come
    from the state file — untrusted, validated before feeding a glob/path.
    A resume REUSES the runId (observed 2026-07-19), so several sessions can
    hold dirs for one run: prefer the liveliest journal (newest journal.jsonl
    mtime); dirs without a journal sort oldest, ties keep sessionIds order."""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        return None
    candidates = []
    for sid in session_ids or []:
        if not isinstance(sid, str) or not token_usage.SID_RE.fullmatch(sid):
            continue
        for d in sorted(glob.glob(os.path.join(
                projects_dir, "*", sid, "subagents", "workflows", run_id))):
            if os.path.isdir(d):
                candidates.append(d)
    if not candidates:
        return None

    def journal_mtime(d):
        try:
            return os.path.getmtime(os.path.join(d, "journal.jsonl"))
        except OSError:
            return float("-inf")
    return max(candidates, key=journal_mtime)


RECORD_MAX_BYTES = 1_000_000


def run_finished(run_dir):
    """<session-dir>/workflows/<runId>.json is written whenever the run ENDS —
    including killed/aborted and failed runs (status "killed"/"failed", both
    observed; survey 2026-07-19: 24 records, status always present). Finished-
    for-finalize means status "completed"; anything else — killed, failed,
    unknown status, statusless, unparseable, oversized — fails closed to False
    (stale visibility over a false DONE)."""
    run_dir = os.path.abspath(run_dir)
    run_id = os.path.basename(run_dir)
    if not RUN_ID_RE.fullmatch(run_id):
        return False
    session_dir = os.path.dirname(os.path.dirname(os.path.dirname(run_dir)))
    record_path = os.path.join(session_dir, "workflows", run_id + ".json")
    try:
        if os.path.getsize(record_path) > RECORD_MAX_BYTES:
            return False
        with open(record_path, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and record.get("status") == "completed"


def _first_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and isinstance(b.get("text"), str):
                return b["text"]
    return ""


def _tag_window(text):
    """The part of a `user` entry's text that may carry the agent() prompt's
    leading tag, capped at TAG_SCAN_CHARS; "" when the entry can't carry it.
    Since CC 2.1.314 the engine wraps entries in a one-line harness frame
    ("[Workflow harness — <label>] ...:\\n" + indented body): only the
    `computed task` frame holds the script's prompt, and its cap counts from
    the body. Any other frame (e.g. `user request`, which relays the session
    user's own prose to every agent) is skipped. Unframed text: the legacy
    layout, scanned from its start."""
    m = HARNESS_FRAME_RE.match(text)
    if m is None:
        return text[:TAG_SCAN_CHARS]
    if "computed task" not in m.group(1):
        return ""
    nl = text.find("\n", m.end())
    return "" if nl < 0 else text[nl + 1:nl + 1 + TAG_SCAN_CHARS]


def agent_first(path, root=None):
    """(started_iso|None, tag|None): the FIRST entry's timestamp (≈ agent start),
    plus a [wd:<slug>] match from the first `user` entry within the leading
    TAG_SCAN_LINES lines whose tag window (`_tag_window`) carries one. Bounded
    read; malformed lines are skipped for the tag, but an unparseable first line
    yields (None, None) as before. Only the slug leaves this function — prose
    never does. If `root` is given, the resolved path must stay inside it
    (defense-in-depth; see `_under`)."""
    if root is not None and not _under(path, root):
        return None, None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [f.readline(2_000_000) for _ in range(TAG_SCAN_LINES)]
    except OSError:
        return None, None
    ts, tag = None, None
    for i, line in enumerate(lines):
        if not line:
            break
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            e = None
        if not isinstance(e, dict):
            if i == 0:
                return None, None
            continue
        if i == 0:
            ts = token_usage.parse_ts(e.get("timestamp"))
        if e.get("type") != "user":
            continue
        msg = e.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        m = TAG_RE.search(_tag_window(_first_text(content)))
        if m:
            tag = m.group(1)
            break
    return (ts.isoformat() if ts else None), tag


def agent_last_ts(path, root=None):
    """Latest parseable entry timestamp (ISO) or None; malformed lines skipped
    (same posture as token_usage toward transcripts). If `root` is given, the
    resolved path must stay inside it (defense-in-depth; see `_under`)."""
    if root is not None and not _under(path, root):
        return None
    last = None
    try:
        if os.path.getsize(path) > token_usage.MAX_TRANSCRIPT_BYTES:
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(e, dict):
                    continue
                ts = token_usage.parse_ts(e.get("timestamp"))
                if ts and (last is None or ts > last):
                    last = ts
    except OSError:
        return None
    return last.isoformat() if last else None


def agent_model(run_dir, agent_id):
    """model from agent-<id>.meta.json when present and a non-empty string."""
    if not isinstance(agent_id, str) or not AID_RE.fullmatch(agent_id):
        return None
    p = os.path.join(run_dir, "agent-%s.meta.json" % agent_id)
    if not _under(p, run_dir):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    v = m.get("model") if isinstance(m, dict) else None
    return v if isinstance(v, str) and v else None
