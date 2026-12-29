# KT: How this repo works

## What is this?

This repo is a **skill** for AI coding agents (Claude Code, Cursor, Windsurf, and others).
Once installed, the agent can send an error or stack trace to **Steadwing**, which works out
the root cause (RCA). There is no app code here. It is mostly instructions for the agent, plus
two small Python scripts.

## The main idea

An agent reads `skills/steadwing/SKILL.md` and follows it like a recipe. That file is the whole
product. The agent itself makes the API calls. We don't ship an SDK or a CLI.

## The flow

1. **Register (first time only).** The agent asks the user to accept the Terms. If they say yes,
   it calls `POST /api/agents/register`. This needs no login. The API returns a key, and the agent
   saves it to `~/.steadwing/credentials.json`.
2. **Claim.** The agent shows a claim URL. The user opens it to link the agent to their Steadwing
   account. If nobody claims it, it expires after **3 days**.
3. **Run RCA.** When the user asks, the agent calls `POST /api/mcp/analyze` with the error log and
   up to 5–10 related source files. It gets back an incident URL. The analysis takes 1–3 minutes.
4. **If the API returns 401,** the key has expired. Delete the credentials file and register again.

## Auto-detection hook

`skills/steadwing/scripts/steadwing_rca_hook.py` runs after every Bash command in Claude Code, whether
it succeeds (`PostToolUse`) or fails (`PostToolUseFailure`). It looks for real crash patterns like
Python tracebacks, Go panics, Java exceptions, and JS stack frames. When it finds one, it tells the
agent to **ask** the user about running RCA.

- It **never** calls the API by itself. The user always has to say yes first.
- It stays quiet for common test, lint and build commands and for inline snippets, which fail as part of normal work.
- It offers once per error and session, and at most once in 5 minutes, so it doesn't nag.
- It always exits 0, so it can never break the session.

There are two ways the hook gets installed:

| Install method | How the hook is set up |
|----------------|------------------------|
| Claude Code plugin | Automatically, through `hooks/hooks.json` |
| `npx skills add` | The agent offers once to run `scripts/install_hook.py`, which adds it to `~/.claude/settings.json` |

If you move the hook script or change its events, update **both** of these.

`PostToolUseFailure` needs Claude Code 2.0.56 or later. Older versions ignore the whole settings file
when it names an event they don't know, so the installer adds that entry only if `claude --version` is
new enough. Running it again updates an older installation and touches nobody else's hooks.

Tests: `python3 -m unittest discover tests`. They use a temporary home folder.

## Files at a glance

| File | What it's for |
|------|---------------|
| `skills/steadwing/SKILL.md` | The instructions the agent follows. **Start here.** |
| `skills/steadwing/references/api-reference.md` | Full API details. The agent reads this only when it needs more. |
| `skills/steadwing/scripts/steadwing_rca_hook.py` | The error-detection hook |
| `skills/steadwing/scripts/install_hook.py` | Adds, updates or removes the hook (`--uninstall`) for non-plugin installs |
| `hooks/hooks.json` | Registers the hook for plugin installs |
| `.claude-plugin/plugin.json` | Claude Code plugin info: name and version |
| `.claude-plugin/marketplace.json` | Lets people run `claude plugin marketplace add steadwing/agent-skills` |
| `skills.sh.json` | Grouping info for the `skills` CLI |
| `.github/workflows/validate.yml` | CI. Checks that JSON is valid, that SKILL.md has `name`/`description`, that the Python compiles, and runs the tests. |

## Rules to keep in mind

- **No dependencies.** Scripts use only the Python 3 standard library.
- **Always ask first.** Never send data to Steadwing without the user's OK.
- **Keep SKILL.md short.** Put long details in `references/`.
- The `description` in the SKILL.md frontmatter decides when agents pick up the skill, so word it
  carefully.

## Releasing a new version

The version number is written by hand in several places. Bump all of them together:

- `skills/steadwing/SKILL.md`: the frontmatter `version` and every `X-Skill-Version` header
- `skills/steadwing/references/api-reference.md`
- `.claude-plugin/plugin.json`
- `.claude-plugin/marketplace.json`

Tip: `grep -rn '0.1.3' .` finds them all. Swap in the current version.

There's no publish step. Both installers read straight from this GitHub repo, so pushing to
`main` is the release.
