#!/usr/bin/env python3
"""
Steadwing RCA detection hook (Claude Code `PostToolUse` and `PostToolUseFailure`).

This hook is intentionally PASSIVE. It inspects the output of Bash commands, successful or failed,
for production-style error signals — tracebacks, unhandled exceptions, stack traces — and,
when it finds one, injects a note via `additionalContext` asking the agent to OFFER to run
Steadwing RCA. It never contacts the Steadwing API and never sends anything on its own;
the agent always asks the user first (per the steadwing SKILL.md).

It stays quiet for test runs, linters, builds and inline snippets, which fail as part of normal
work. For everything else it offers once per error and session, and at most once in 5 minutes.

Input: the hook event's JSON on stdin.
Output: JSON on stdout (additionalContext) when an error is detected; nothing otherwise.
Exit code is always 0 — this hook must never block tool execution.
"""

import hashlib
import itertools
import json
import os
import re
import sys
import time

PAUSE_SECONDS = 300  # at most one offer per session in this time
REMEMBER_SECONDS = 7 * 24 * 3600  # how long a session's reported errors are remembered
MAX_LOG_CHARS = 4000  # cap the snippet we echo back into context

# Strong, production-style error signals. Ordinary failures (plain "exit 1",
# "command not found", a single "error:" line) are deliberately NOT matched here so the
# hook stays quiet for routine command failures.
TRACEBACK = "Traceback (most recent call last)"  # Python
ERROR_PATTERNS = [
    re.escape(TRACEBACK),
    r"\bUnhandled (?:promise rejection|exception)\b",  # Node / general
    r"\bpanic:\s",                                    # Go
    r"Exception in thread \"",                        # Java
    r"\bcaused by:\s",                                # Java/Kotlin chained
    r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception):",       # SomethingError: / SomethingException:
    r"\bsegmentation fault\b",
    r"\bfatal error:\s",
]
STACK_PATTERNS = [
    r"\bgoroutine \d+ \[",                            # Go stack
    r"^\s*at [\w.$<>]+\([^)]*:\d+:\d+\)",             # JS/TS stack frame
]
_ERROR_RE = re.compile("|".join(f"(?:{p})" for p in ERROR_PATTERNS))
_STACK_RE = re.compile("|".join(f"(?:{p})" for p in STACK_PATTERNS))

# Commands whose errors are part of normal work: test runs, linters, builds (with installs) and
# inline snippets.
ROUTINE_TOOLS = set(
    "pytest py.test unittest tox nox jest vitest mocha ava rspec phpunit ctest cypress playwright "
    "ruff flake8 pylint mypy pyright black isort eslint stylelint prettier biome tsc shellcheck "
    "golangci-lint rubocop pre-commit cmake ninja gcc g++ clang clang++ javac xcodebuild webpack "
    "rollup esbuild pip pip3 py_compile compileall".split()
)
TASK_RUNNERS = set(
    "npm pnpm yarn bun go cargo dotnet swift bazel make rake rails mvn mvnw gradle gradlew vite "
    "next deno docker manage.py setup.py".split()
)
_ROUTINE_TASK_RE = re.compile(
    r"(?:tests?|t|lint|build|check|type-?check|vet|clippy|format|compile|package|verify|assemble"
    r"|clean|all|install|ci|i|add)(?::|$)"
)
# Words in front of the program or task that matters, as in `sudo timeout 60 uv run pytest`
WRAPPERS = set(
    "sudo env time timeout nice exec npx bunx uv poetry pipenv bundle coverage run bash sh".split()
)
TASK_PREFIXES = {
    "docker": {"compose", "buildx", "image"},
    **dict.fromkeys(("npm", "pnpm", "yarn", "bun"), {"run", "run-script", "exec"}),
}
INTERPRETERS = {"python", "node", "bun", "deno", "ruby", "perl"}
INLINE_FLAGS = {"-c", "-e", "-p", "--eval", "--print", "eval", "-"}
# The same for test runs behind a script or a container: their reports are easy to recognize.
_TEST_REPORT_RE = re.compile(
    r"^(?:={3,} (?:test session starts|FAILURES|ERRORS|short test summary info) ={3,}"
    r"|Ran \d+ tests? in |--- FAIL: |Test Suites?: |[ \t]*Test Files[ \t]+\d)",
    re.MULTILINE,
)


def _state_dir() -> str:
    base = os.environ.get("APPDATA") if os.name == "nt" else os.path.expanduser("~/.steadwing")
    if os.name == "nt" and base:
        base = os.path.join(base, "steadwing")
    return os.path.join(base or os.path.expanduser("~/.steadwing"), ".rca_hook_seen")


def _stringify(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        # Prefer common text-bearing fields, then fall back to the whole dict.
        parts = [str(value.get(k, "")) for k in ("stdout", "stderr", "output", "content", "text", "error")]
        joined = "\n".join(p for p in parts if p)
        return joined or json.dumps(value, default=str)
    if isinstance(value, list):
        return "\n".join(_stringify(v) for v in value)
    return str(value)


def _is_routine(command: str) -> bool:
    """Whether any part of a shell command is a test run, linter, build or inline snippet."""
    for part in re.split(r"[;&|()\n]+", command):
        words = [word.strip("'\"") for word in part.split()]
        words = list(itertools.dropwhile(lambda w: w in WRAPPERS or re.match(r"-|\d|\w+=|$", w), words))
        if not words:
            continue
        program, args = os.path.basename(words[0]), words[1:]
        interpreter = program.rstrip("0123456789.")
        if interpreter in INTERPRETERS:
            flags = list(itertools.takewhile(lambda arg: arg.startswith("-") or arg == "eval", args))
            if INLINE_FLAGS.intersection(flags) or any(arg.startswith("<<") for arg in args):
                return True
            if interpreter == "python":
                # What Python runs: the module after -m, or the script
                args = args[len(flags) :]
                if not args:
                    continue
                program, args = os.path.basename(args[0]), args[1:]
                if re.match(r"test_.*\.py$|.*_test\.py$", program):
                    return True
        if program in ROUTINE_TOOLS:
            return True
        if program in TASK_RUNNERS:
            skipped = TASK_PREFIXES.get(program, set())
            task = next((a for a in args if not a.startswith("-") and a not in skipped), "")
            if task in ROUTINE_TOOLS or _ROUTINE_TASK_RE.match(task) or (program == "make" and not task):
                return True
    return False


def _find_error(output: str) -> str:
    """The line that names the most recent error in `output`, or "" if there is none."""
    lines = output.splitlines()
    for pattern in (_ERROR_RE, _STACK_RE):
        for i in range(len(lines) - 1, -1, -1):
            if not pattern.search(lines[i]):
                continue
            start = lines[i].find(TRACEBACK)
            if start < 0:
                return lines[i].strip()
            # A traceback names its error in the first line after the indented ones. `start` skips
            # what a log puts in front of every line.
            for line in lines[i + 1 :]:
                if line[start:].strip() and not line[start].isspace():
                    return line[start:].strip()
            return TRACEBACK
    return ""


def _already_offered(session: str, error: str) -> bool:
    """Claim an offer for `error`, returning True if this session had it already, or any other one
    in the last few minutes.

    One marker file per session and error, created with O_CREAT|O_EXCL so the claim is atomic: when
    two hook instances see the same error at once, exactly one wins and reports. Both are
    registered for anyone who ran install_hook.py and then also installed the plugin, and a
    read-modify-write on a single shared file would race there and let both through.

    Numbers and ids don't count as a difference between two errors. Old markers are deleted first,
    which keeps the directory from growing without bound.
    """
    directory = _state_dir()
    now = time.time()
    prefix = _digest(session) + "-"
    marker = prefix + _digest(re.sub(r"\w+", lambda m: "#" if re.search(r"\d", m[0]) else m[0], error))
    try:
        os.makedirs(directory, exist_ok=True)
        for name in os.listdir(directory):
            try:
                age = now - os.path.getmtime(os.path.join(directory, name))
                if age >= REMEMBER_SECONDS:
                    os.unlink(os.path.join(directory, name))
                elif name.startswith(prefix) and age < PAUSE_SECONDS:
                    return True
            except OSError:
                pass  # another instance may have pruned it first
        os.close(os.open(os.path.join(directory, marker), os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        # Best-effort: never stay silent because of any other filesystem failure
        return os.path.exists(os.path.join(directory, marker))
    return False


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0

    if payload.get("tool_name") != "Bash":
        return 0

    command = ""
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        command = str(tool_input.get("command", ""))

    # A failed command delivers its output in `error`.
    output = _stringify(payload.get("tool_response") or payload.get("error"))
    if _is_routine(command) or _TEST_REPORT_RE.search(output):
        return 0

    error = _find_error(output)
    if not error or _already_offered(str(payload.get("session_id", "")), error):
        return 0

    snippet = output.strip()[:MAX_LOG_CHARS]
    note = (
        "A production-style error was detected in the previous command's output "
        f"(matched: {error[:200]!r}).\n\n"
        "Per the `steadwing` skill, OFFER to run Root Cause Analysis: ask the user whether "
        "they want you to trigger Steadwing RCA on this error. Only if they confirm, follow the "
        "skill to register (if needed) and POST to /api/mcp/analyze, attaching the relevant source "
        "files referenced in the stack trace. Do NOT send anything without explicit confirmation.\n\n"
        f"Detected error output (truncated):\n{snippet}"
    )

    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": payload.get("hook_event_name", "PostToolUse"),
                    "additionalContext": note,
                }
            }
        )
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # A hook must never crash the session. Fail silent.
        sys.exit(0)
