"""
Pre-flight Syntax Compilation Test.

Scans every Python file in the `app` and `tests` packages and compiles it using `py_compile`.
Guarantees that ANY syntax or indentation error in ANY module (even unimported ones)
is caught immediately during pytest runs before deployment.
"""

import py_compile
from pathlib import Path


def test_all_python_files_compile_cleanly():
    backend_dir = Path(__file__).resolve().parent.parent
    app_dir = backend_dir / "app"
    tests_dir = backend_dir / "tests"

    python_files = list(app_dir.rglob("*.py")) + list(tests_dir.rglob("*.py"))
    assert len(python_files) > 0, "No python files found to compile!"

    failed_files = []
    for py_file in python_files:
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            failed_files.append((str(py_file), str(exc)))

    assert not failed_files, f"Syntax compilation failed for files:\n" + "\n".join(
        [f"- {f}: {err}" for f, err in failed_files]
    )
