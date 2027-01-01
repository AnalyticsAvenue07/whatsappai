"""Fail deployment on Git conflicts or invalid backend Python source."""

from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
CONFLICT_START = re.compile(rb"^<{7}(?: |\r?$)", re.MULTILINE)
CONFLICT_END = re.compile(rb"^>{7}(?: |\r?$)", re.MULTILINE)


def git_paths(*args: str) -> list[Path]:
    output = subprocess.check_output(["git", "ls-files", "-z", *args], cwd=ROOT)
    return [ROOT / entry.decode("utf-8") for entry in output.split(b"\0") if entry]


def main() -> int:
    if git_paths("--unmerged"):
        print("Deployment blocked by unmerged Git index entries.", file=sys.stderr)
        return 1

    errors = []
    python_count = 0
    for path in git_paths("--cached"):
        if not path.is_file():
            continue
        source = path.read_bytes()
        relative = path.relative_to(ROOT)
        if CONFLICT_START.search(source) and CONFLICT_END.search(source):
            errors.append(f"{relative} contains Git conflict markers")
        if relative.parts[0] == "backend" and path.suffix == ".py":
            python_count += 1
            try:
                compile(source, str(relative), "exec")
            except SyntaxError as exc:
                errors.append(f"{relative}:{exc.lineno} {exc.msg}")

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Deployment preflight passed ({python_count} backend Python files).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
