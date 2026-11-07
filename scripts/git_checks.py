"""Local Git checks: staged YAML on commit, unit tests on push."""

import os
from pathlib import Path
import subprocess
import sys


def git(*args):
    """Read Git output without shell interpolation."""
    return subprocess.check_output(["git", *args])


def pre_commit():
    """Validate staged YAML using the staged linter configuration."""
    subprocess.run(["git", "diff", "--cached", "--check"], check=True)
    paths = git("diff", "--cached", "--name-only", "--diff-filter=ACMR",
                "-z").split(b"\0")
    paths = [os.fsdecode(p) for p in paths if p]
    paths = [p for p in paths if p.endswith((".yml", ".yaml"))]
    if not paths:
        return
    try:
        from yamllint import config, linter
    except ImportError:
        raise SystemExit(
            "yamllint missing: install requirements-ci.txt in .venv "
            "or the Python selected by PYTHON") from None
    configuration = config.YamlLintConfig(
        git("show", ":.yamllint.yml").decode("utf-8"))
    failed = False
    for path in paths:
        source = git("show", ":" + path).decode("utf-8")
        for issue in linter.run(source, configuration, filepath=path):
            print(f"{path}:{issue.line}:{issue.column}: {issue}",
                  file=sys.stderr)
            failed = True
    if failed:
        raise SystemExit(1)


def pre_push():
    """Skip deletion-only pushes; test the checkout before other pushes."""
    updates = [line.split() for line in sys.stdin if line.strip()]
    if not any(len(row) == 4 and set(row[1]) != {"0"}
               for row in updates):
        return
    subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", "-m",
         "unittest", "discover", "-v"], check=True)


def main():
    """Run the requested check from the repository root."""
    root = os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))
    os.chdir(Path(root).resolve())
    if len(sys.argv) != 2 or sys.argv[1] not in {"pre-commit", "pre-push"}:
        raise SystemExit("Usage: git_checks.py pre-commit|pre-push")
    if sys.version_info < (3, 12):
        raise SystemExit("Hooks require Python 3.12+")
    if sys.argv[1] == "pre-commit":
        pre_commit()
    else:
        pre_push()


if __name__ == "__main__":
    main()
