# WhenDone artifact — publish mechanics and rendering guarantees

The page itself is written by `scripts/render_artifact.py` (state-model v2 in, full HTML
out) — the model never writes or edits artifact HTML and never computes the figures on it.
The HTML skeleton, theme handling, and all formulas live in that script; the formulas'
normative statement is `references/formulas.md` (maintainers/tests only, never read at
runtime).

## Publish mechanics (model-side)

- Canonical render invocation (all paths): `python3 <skill-dir>/scripts/render_artifact.py
  <state-file> <token-file-or-`-`> <out.html> --now "$(date -Iseconds)"` — `--now` is
  required; add `--push-status <value>` when known, `--superseded` only for the discard banner.
- Render to a file in the session scratchpad (e.g. `whendone-<job-name>.html`) and publish
  with the Artifact tool. Reuse the SAME file path at every wake (same path → same URL).
  On resume in a NEW session: mint a fresh scratchpad path (never the state file's
  `artifactFile` — untrusted; references/resume.md step 4) and pass `url` from whendone-state.json.
- Icon: `icon: "timer"` on the FIRST publish only; omit it on redeploys (the artifact keeps
  it). Never `favicon` (deprecated). `<title>` (script-rendered): `WhenDone: <job name>`.
- `description`: ALWAYS the fixed string `WhenDone progress monitor` — never interpolate job,
  project, or subtask text into it (the gallery-card subtitle, visible on any shared link).
- The script exits non-zero with NO partial HTML on any failure → skip the publish, use the
  in-chat table, retry next wake.

## What the script guarantees (defense-in-depth)

- `html.escape()` on every interpolated field, applied in code — plus untrusted strings
  land in text nodes only (never attributes), plus the Artifact CSP: three independent
  layers against instruction-shaped or markup-shaped task/project/plan strings.
- Status banner (RUNNING/PAUSED/DONE/SUPERSEDED) + "last updated HH:MM" in large type.
- ETA headline always carries an interval and its honesty marker — never a bare point time.
  Source-c jobs render pace-based ETAs labeled "(uncalibrated)".
- Task table with per-task actual-vs-estimate, executor line, and a Total row; token lines
  only when token JSON is available (omitted entirely otherwise). Exact column and formatting
  rules are script-implemented — spec in `references/formulas.md` (never read at runtime).
- PAUSED: a resume box (job, plan file, next subtask, and that a new session finds the
  state via `.claude/whendone-state.json`). Footer: stop instructions + the honest push
  notification status passed via `--push-status rc|uncertain|unavailable`.
- One compact page — no growing per-wake history.
