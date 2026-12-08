"""The git that Claude runs see: it refuses the options that would let a git command run another program or write a
file, and otherwise runs the real git.

Every Claude run may use `git -C <source> log|show|diff|grep|blame|status|rev-parse ...`, to read the code. Those
commands have options that do much more: `git grep -O<program>` (--open-files-in-pager) runs any program, and
`--output=<file>` writes any file. Claude Code's permission rules let them through, so a run steered by text it reads
(a log line someone made OBP-API write, a comment in the code) could use them to run commands or send Senti's
secrets away. Senti puts the folder `shims/` first on each run's PATH (analyst.run_claude), so `git` there is this
script, which refuses those options and runs the real git (SENTI_REAL_GIT) with everything else.

Standard library only, and run with python3 -I, so nothing in the folder a run works in can change what it does.
"""

import os
import sys

# Subcommands whose options are checked: what the runs are allowed. Any other is run as it is (Claude Code's own git
# calls, a build's), since the runs' permission rules allow no other.
CHECKED = {"log", "show", "diff", "grep", "blame", "status", "rev-parse", "whatchanged", "shortlog"}
# Long options that run a program, write a file or read outside the repository. git takes any unambiguous start of a
# long option (--out for --output), so each start of these is refused too.
REFUSED = ("open-files-in-pager", "output", "ext-diff", "textconv", "no-index")
# Whole options that are the start of a refused one but are options in their own right
ALLOWED = {"text"}
# git grep's short options that take a value, joined (-m5) or as the next argument (-m 5)
GREP_VALUES = set("ABCefm")
# Options before the subcommand that take the next argument as their value
TOP_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}


def refusal(args: list[str]) -> str | None:
    """Why the git command `git <args>` is refused, or None when it may run."""
    i = 0
    while i < len(args) and args[i].startswith("-"):  # options before the subcommand
        if args[i].startswith("--exec-path="):
            return "--exec-path runs git's commands from another folder"
        i += 2 if args[i] in TOP_VALUES else 1
    if i >= len(args) or args[i] not in CHECKED:
        return None
    command, rest = args[i], args[i + 1:]
    value_next = False
    for arg in rest:
        if arg == "--":  # paths only from here on
            break
        if value_next:  # the value of the option before, such as the pattern after -e
            value_next = False
            continue
        if arg.startswith("--"):
            name = arg[2:].split("=", 1)[0]
            if name and name not in ALLOWED and any(option.startswith(name) for option in REFUSED):
                option = next(option for option in REFUSED if option.startswith(name))
                return f"--{option} can run another program, write a file or read outside the repository"
        elif command == "grep" and arg.startswith("-") and len(arg) > 1:
            for position, letter in enumerate(arg[1:], start=1):
                if letter == "O":
                    return "-O (--open-files-in-pager) runs another program"
                if letter in GREP_VALUES:
                    value_next = position == len(arg) - 1  # -e alone: the pattern is the next argument
                    break
    return None


def real_git() -> str | None:
    """The real git: as Senti found it before putting shims/ first, else the first git on PATH that is not this one."""
    if (found := os.environ.get("SENTI_REAL_GIT")) and os.access(found, os.X_OK):
        return found
    here = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "shims"))
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(folder, "git")
        if folder and os.path.realpath(folder) != here and os.access(candidate, os.X_OK):
            return candidate
    return None


def main() -> None:
    args = sys.argv[1:]
    if reason := refusal(args):
        sys.exit(f"Senti refused this git command: {reason}. Read the code with git log, show, diff, grep or blame "
                 "without that option.")
    git = real_git()
    if not git:
        sys.exit("Senti could not find git on PATH.")
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_EXTERNAL_DIFF", "GIT_PAGER", "PAGER")}
    env.update(GIT_PAGER="cat", PAGER="cat")
    os.execve(git, [git, *args], env)


if __name__ == "__main__":
    main()
