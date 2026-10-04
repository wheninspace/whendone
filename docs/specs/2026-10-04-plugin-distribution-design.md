# WhenDone Plugin Distribution — Design Spec

**Date:** 2026-10-04
**Status:** Approved in brainstorming (all four sections owner-approved); written spec awaiting owner review
**Next step:** implementation plan via `superpowers:writing-plans`, executed in a fresh session
**Related, out of scope here:** the companion mod (a separate spec once its spike has run)

---

## 1. Goal

Make a Claude Code plugin, installed from a marketplace, WhenDone's main install channel, with
the git clone kept as a fallback. The plugin channel has to serve four outcomes, all wanted:

1. **Carry the mod** — one install will later deliver skill + companion mod (mod itself not in
   this spec; the packaging must leave room for it).
2. **Easier updates** — `/plugin` update or marketplace auto-update instead of the README's
   fetch/diff/merge ritual.
3. **Discoverability** — install by name; directory listing is a later step (§7).
4. **Simpler install** — one slash command, same on macOS, Linux and Windows.

Constraints carried over unchanged: the skill's behavior, invariants, privacy guarantees and
per-session context cost; calibration data in `~/.claude/whendone-data/`; one-motion releases
via `scripts/release.py`. Few people have installed the current skill, so migration needs no
tooling — one README line is enough.

## 2. Approach: the repository root is the plugin

Chosen over a conventional `skills/whendone/` layout (breaks the clone channel, large path
churn) and a trimmed generated release build (lean installs, but a generated branch and more
release tooling — a possible later addition, §7).

Two documented behaviors make the existing tree a valid plugin with no file moves
(code.claude.com/docs, verified 2026-10-04):

- Manifest reference, Standard layout: a plugin with `SKILL.md` at its root, no `skills/`, and
  no `skills` key loads as a single skill.
- Create a plugin: any folder in `~/.claude/skills/` that contains `.claude-plugin/plugin.json`
  loads as a plugin (`<name>@skills-dir`) in every session; its root `SKILL.md` is also a
  personal skill.

So one tree serves three routes: the marketplace install (main channel), the git clone into
`~/.claude/skills/whendone` (fallback, which will also carry the mod), and `--plugin-dir`
(development).

## 3. Packaging and manifests

Two new files under `.claude-plugin/`; nothing else moves.

**`.claude-plugin/plugin.json`**

- `name: "whendone"`; `displayName`, `description`, `author` (WhenInSpace AB), `homepage`,
  `repository`, `license: "MIT"`, `keywords`.
- `version`: the release version without the `v` (first: `"0.9.0"`), written only by
  `release.py`. A set version keeps users on it until the next release — the plugin-channel
  form of the README's "update tag to tag".
- No `skills` key (the root `SKILL.md` is the single skill). No `hooks/`, no `types` (the
  mod's spec adds them).

**`.claude-plugin/marketplace.json`**

- `name: "whendone"`, `owner: WhenInSpace`, one entry `{ "name": "whendone", "source": "./" }`.
- No `version` on the entry: `plugin.json` is the single version source.

**User commands**

- One step (Claude Code ≥ v2.1.275):
  `/plugin install whendone --marketplace WhenInSpace/whendone#release`
- Two steps (older): `/plugin marketplace add WhenInSpace/whendone#release`, then
  `/plugin install whendone@whendone`.
- Updates: third-party marketplaces have auto-update off by default. Users either use
  **Update now** / `claude plugin update whendone@whendone`, or enable auto-update in the
  `/plugin` Marketplaces tab. The README keeps the advice to read the CHANGELOG before updating.

**Non-components:** `docs/`, `assets/`, tests and `release.py` ship in the install but load as
nothing. There is no `bin/` directory (claude.ai and Cowork refuse plugins with one) and no
root `CLAUDE.md` (the validator warns about one).

## 4. Release flow and the `release` branch

The marketplace tracks a `release` branch, so `main` can keep carrying unreleased work while
marketplace users only ever receive tagged releases. `release.py vX.Y.Z` stays one
all-or-nothing motion:

1. **Preconditions (added to today's):** `release` is absent or an ancestor of `main`
   (fast-forward only); `claude plugin validate --strict .` passes — if the `claude` CLI is
   absent, warn and continue, as the script already does for a missing CHANGELOG entry.
2. **Writes, in the one release commit:** the README `--branch vX.Y.Z` clone lines (as today)
   and `version` in `.claude-plugin/plugin.json` (`X.Y.Z`). Plugin install lines carry no
   version and are never rewritten.
3. **After tagging:** fast-forward `release` to the tag. `release` is never committed to
   directly.
4. **`--push`:** pushes `main`, the tag and `release` together; without it, prints the three
   push commands. `--dry-run` shows all three moves and touches nothing.

**CI (`.github/workflows/tests.yml`):** the tag-consistency job also asserts that
`plugin.json`'s `version` equals the tag (stdlib Python, consistent with the repo). The
Claude Code CLI is deliberately not installed in CI: local validation in `release.py` plus
the CI version check cover the realistic failure (a release cut with a stale or broken
manifest) without an npm dependency and a moving CLI version in every run. Bump
`actions/checkout` and `actions/setup-python` off Node 20 in the same change.

**Version sequence:** v0.8.5 ships the issue #1 fix on the clone channel once its live checks
are done. v0.9.0 is the first plugin release: it creates `release`, and its CHANGELOG entry
describes a new install channel with no behavior change. If v0.8.5 is still pending when the
plugin work is ready, the fix ships in v0.9.0 instead (a scheduling call, not a design one).

**Rollback:** cut a new tag and fast-forward again; never force-push `release`.

## 5. Skill-side changes

**Path placeholder.** `${CLAUDE_SKILL_DIR}` is substituted only in skill content (`SKILL.md`),
not in files the model later reads with the Read tool. Therefore:

- `SKILL.md` gains one binding line: `<skill-dir>` = `${CLAUDE_SKILL_DIR}` — after
  substitution the model sees the literal installed path once.
- `references/` keeps `<skill-dir>` unchanged (6 occurrences in `artifact-template.md`,
  `resume.md`, `source-a.md`), now with a defined meaning on every channel.
- The one command spelled out in `SKILL.md` itself (accuracy report) uses
  `${CLAUDE_SKILL_DIR}` directly.

**Permissions.** `SKILL.md` frontmatter pre-approves the shipped scripts while the skill is
active, replacing the README's manual allowlist step:

```yaml
allowed-tools: Bash(python3 ${CLAUDE_SKILL_DIR}/scripts/*), Bash(python ${CLAUDE_SKILL_DIR}/scripts/*), Bash(py -3 ${CLAUDE_SKILL_DIR}/scripts/*)
```

Scripts only: `date`, `printf` and everything else keep prompting, so the README warning
against broad `python3`/`printf` allowlists stands. The README trust section changes from "add
this scoped rule" to "the skill pre-approves its own six scripts while active, nothing else".

**Unchanged:** the scripts (they locate themselves via `__file__`); calibration data in
`~/.claude/whendone-data/` (deliberately not `${CLAUDE_PLUGIN_DATA}`, which is deleted on
uninstall and absent on the clone channel); what leaves the machine; the invariants; the
~140-token per-session cost.

**Doc lint (new stdlib test):** asserts that `SKILL.md` binds `<skill-dir>`, that the
frontmatter carries the three `allowed-tools` rules, and that `<skill-dir>` appears only in
`SKILL.md` and `references/`.

## 6. Docs, verification and success criteria

**README**

- *Quickstart*: the plugin one-liner, with the two-step form for Claude Code < v2.1.275.
- *Other ways to install*: the pinned git clone, noting it now loads as `whendone@skills-dir`.
- *Install, update, uninstall*: Update now / auto-update toggle, read the CHANGELOG first;
  uninstall = `claude plugin uninstall whendone@whendone` + the data directory (gallery pages
  remain the user's to delete); one migration line: remove the git-clone copy when switching.
- *Requirements and first run*: drop the manual allowlist step, explain the pre-approval.
- *Privacy* and *Overhead*: unchanged.

`docs/design.md` gains a short *Distribution* section (why the root is the plugin, why a
`release` branch). CHANGELOG gets the v0.9.0 entry.

**Open questions — settled by verification step 1 before anything else is built.** The docs
do not settle these; answers may change §5's details, not the approach:

1. Is a root-`SKILL.md` single-skill plugin invoked as `/whendone` or `/whendone:whendone`?
   (Description-based auto-triggering works either way; affects README wording.)
2. Does `${CLAUDE_SKILL_DIR}` substitute in `allowed-tools` and in the body, both for a
   marketplace install and for a `~/.claude/skills` clone? If only for plugins, the clone
   section keeps the manual rule.
3. Do the `allowed-tools` rules remove the prompts for the scripts' Bash calls?
4. Does the L1 tailer, launched through the Monitor tool rather than Bash, still prompt? If
   yes: add a Monitor rule if the syntax allows one, else document the single prompt.
5. With both the clone and the marketplace plugin present, does the clone's root `SKILL.md`
   still load as a personal `/whendone`? (Docs: the marketplace plugin wins and the
   skills-dir plugin shows "Not loaded".) Note-only given the small install base.
6. Does a marketplace added with `#release` follow the branch on update? Only testable at
   the first follow-up release (v0.9.1).
7. Windows: do the pattern rules match when the model quotes a path containing spaces? If
   not, those users keep today's prompts; the README says so.

**Verification steps (results logged in `docs/test-log.md`)**

1. On a branch, load the repo with `--plugin-dir`; settle questions 1–4. Gates the rest.
2. Add the marketplace from a local path; install; run a short real job.
3. After v0.9.0 is pushed: fresh install from `WhenInSpace/whendone#release` on macOS.
   Question 6 is recorded as a v0.9.1 follow-up check, not claimed as covered.
4. Clone the v0.9.0 tag into `~/.claude/skills/whendone`; confirm it loads and runs
   (question 5 noted).
5. Owner-run on Windows: question 7.

**Success criteria**

- A new user installs with one command and runs a job with no manual permission setup
  (subject to questions 4 and 7).
- `release.py v0.9.0` produces a consistent tag, `plugin.json` version and `release` branch in
  one motion.
- CI fails on a `plugin.json` version / tag mismatch.
- The clone channel still installs and runs.

## 7. Out of scope (candidate later specs)

- The companion mod (`hooks/hooks.json` with `modules`, `types`), after its spike.
- Submission to Anthropic's plugin directory or community marketplace — after the plugin
  channel has carried a release or two, and after deciding how a listing handles claude.ai
  chat (where WhenDone cannot run) and Cowork (untested).
- A trimmed runtime-only release build (approach C).
- Any change to where calibration data lives.
