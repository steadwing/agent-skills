#!/usr/bin/env python3
"""
Install the Steadwing RCA detection hook into Claude Code's user settings.

Registers `steadwing_rca_hook.py` for Bash commands in `~/.claude/settings.json`: as a `PostToolUse`
hook for commands that succeed and as a `PostToolUseFailure` hook for commands that fail. Running it
again updates an older installation. Everything else in the settings stays as it is.

Usage:
    python3 install_hook.py            # install or update in ~/.claude/settings.json
    python3 install_hook.py --check    # only say whether it is installed and up to date
    python3 install_hook.py --uninstall
    python3 install_hook.py --settings /path/to/settings.json
"""

import argparse
import filecmp
import json
import os
import re
import shutil
import subprocess
import sys

HOOK_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "steadwing_rca_hook.py")
MATCHER = "Bash"
SUCCESS_EVENT = "PostToolUse"
FAILURE_EVENT = "PostToolUseFailure"
# The first Claude Code version that knows FAILURE_EVENT. Versions this old ignore the whole settings
# file when it names an event they don't know, so they must not get the entry.
FAILURE_EVENT_SINCE = (2, 0, 56)
OWN_COMMAND_RE = re.compile(r'^python3 "([^"]*[/\\]steadwing_rca_hook\.py)"$')


def _default_settings_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def _hook_command() -> str:
    # Quote the path so spaces in the home dir are handled.
    return f'python3 "{HOOK_SCRIPT}"'


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except ValueError:
        sys.exit(f"error: {path} is not valid JSON; refusing to overwrite.")
    hooks = data.get("hooks", {}) if isinstance(data, dict) else None
    if not isinstance(hooks, dict) or not all(
        isinstance(hooks.get(event, []), list) for event in (SUCCESS_EVENT, FAILURE_EVENT)
    ):
        sys.exit(f"error: {path} has an unexpected structure; refusing to overwrite.")
    return data


def _save(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def _is_own(hook) -> bool:
    return isinstance(hook, dict) and bool(OWN_COMMAND_RE.match(str(hook.get("command", ""))))


def _own_hooks(settings: dict, event: str) -> list:
    return [
        hook
        for group in settings.get("hooks", {}).get(event, [])
        if isinstance(group, dict) and isinstance(group.get("hooks"), list)
        for hook in group["hooks"]
        if _is_own(hook)
    ]


def _remove_own(settings: dict, event: str) -> None:
    """Remove our hooks for `event`, and what is empty only because of that."""
    if not _own_hooks(settings, event):
        return
    kept = []
    for group in settings["hooks"][event]:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list) and any(map(_is_own, group["hooks"])):
            others = [hook for hook in group["hooks"] if not _is_own(hook)]
            if not others:
                continue
            group = {**group, "hooks": others}
        kept.append(group)
    settings["hooks"][event] = kept
    if not kept:
        del settings["hooks"][event]
    if not settings["hooks"]:
        del settings["hooks"]


def _claude_version():
    """The oldest Claude Code found, as a tuple, or None. The one that runs this script and the one on
    the PATH can differ, and both read the same settings file."""
    versions = []
    for program in {os.environ.get("CLAUDE_CODE_EXECPATH"), shutil.which("claude")} - {None, ""}:
        try:
            output = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(r"(\d+)\.(\d+)\.(\d+)\S* \(Claude Code\)", output)
        if match:
            versions.append(tuple(map(int, match.groups())))
    return min(versions, default=None)


def _events() -> list:
    version = _claude_version()
    if version and version >= FAILURE_EVENT_SINCE:
        return [SUCCESS_EVENT, FAILURE_EVENT]
    return [SUCCESS_EVENT]


def _is_current(settings: dict, event: str) -> bool:
    """Whether `event` runs our hook once, in this version. The skill can be installed in several
    projects, so the entry may point to another copy of the same script."""
    own = _own_hooks(settings, event)
    if len(own) != 1:
        return False
    try:
        return filecmp.cmp(OWN_COMMAND_RE.match(own[0]["command"]).group(1), HOOK_SCRIPT, shallow=False)
    except OSError:
        return False


def install(path: str) -> None:
    settings = _load(path)
    events = _events()
    outdated = [event for event in events if not _is_current(settings, event)]
    if outdated:
        updating = any(_own_hooks(settings, event) for event in (SUCCESS_EVENT, FAILURE_EVENT))
        for event in outdated:
            _remove_own(settings, event)
            group = {"matcher": MATCHER, "hooks": [{"type": "command", "command": _hook_command()}]}
            settings.setdefault("hooks", {}).setdefault(event, []).append(group)
        _save(path, settings)
        print(f"{'Updated' if updating else 'Installed'} the Steadwing RCA detection hook in {path}")
        print("Restart Claude Code (or start a new session) for the hook to take effect.")
    else:
        print("Steadwing RCA hook already installed and up to date — nothing to do.")
    if FAILURE_EVENT not in events:
        needed = ".".join(map(str, FAILURE_EVENT_SINCE))
        print(
            "Note: it only sees commands that succeed. To cover failed commands as well, it needs Claude Code "
            f"{needed} or later. Update Claude Code, then run this script again."
        )


def check(path: str) -> None:
    settings = _load(path)
    if not any(_own_hooks(settings, event) for event in (SUCCESS_EVENT, FAILURE_EVENT)):
        print("not installed")
    elif all(_is_current(settings, event) for event in _events()):
        print("up to date")
    else:
        print("update available")


def uninstall(path: str) -> None:
    settings = _load(path)
    if not any(_own_hooks(settings, event) for event in (SUCCESS_EVENT, FAILURE_EVENT)):
        print("No Steadwing RCA hook found — nothing to remove.")
        return
    for event in (SUCCESS_EVENT, FAILURE_EVENT):
        _remove_own(settings, event)
    _save(path, settings)
    print("Removed Steadwing RCA hook.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Install/remove the Steadwing RCA detection hook.")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Only say whether it is installed and up to date.")
    action.add_argument("--uninstall", action="store_true", help="Remove the hook instead of installing.")
    parser.add_argument("--settings", default=_default_settings_path(), help="Path to settings.json.")
    args = parser.parse_args()

    if not os.path.exists(HOOK_SCRIPT):
        print(f"error: hook script not found at {HOOK_SCRIPT}", file=sys.stderr)
        return 1

    if args.check:
        check(args.settings)
    elif args.uninstall:
        uninstall(args.settings)
    else:
        install(args.settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
