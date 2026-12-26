"""Local check for STYDIS-OWO. No CI, nothing is pushed: run it by hand before you start the bot.

    python tools/check.py

Steps, in order. They run from the project folder with this same Python:
  a. compileall on the application folders.
  b. ruff, when `python -m ruff` works. Its findings are printed and counted but do not change the exit code.
     ruff is not in requirements.txt, so it is skipped when it is missing.
  c. pytest (testpaths = tests, see pytest.ini). A missing pytest counts as a failure.
  d. discum/ against discum/MANIFEST.sha256 (tools/verify_discum.py). A mismatch counts as a failure.
  e. print the summary. Exit code 1 if compilation, pytest or the manifest check failed.
"""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOLDERS = ("core", "data", "web", "modules", "utils", "desktop", "pack", "main.py", "app.py")


def run(args):
    """(return code, stdout + stderr) of `python <args>`, run in the project folder."""
    proc = subprocess.run([sys.executable] + args, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def existing_folders():
    return [name for name in FOLDERS if os.path.exists(os.path.join(ROOT, name))]



def pytest_counts(output):
    """{'passed', 'failed', 'error', 'skipped'} read from pytest's last summary line (zeros when there is none)."""
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    summary = [line for line in output.splitlines() if " in " in line and re.search(r"\d+ (passed|failed|error)", line)]
    if summary:
        for number, word in re.findall(r"(\d+) (passed|failed|errors?|skipped)", summary[-1]):
            counts["error" if word.startswith("error") else word] = int(number)
    return counts


def main():
    failed = []
    folders = existing_folders()
    print("check: project folder %s" % ROOT)

    # a. compile
    code, out = run(["-m", "compileall", "-q"] + folders)
    if code == 0:
        compile_text = "compile OK"
    else:
        compile_text = "compile FAILED"
        failed.append("compile")
        print(out.rstrip())
    print("a. %s (%s)" % (compile_text, ", ".join(folders)))

    # b. ruff (informational)
    code, _ = run(["-m", "ruff", "--version"])
    if code != 0:
        ruff_text = "ruff not installed, skipped"
    else:
        code, out = run(["-m", "ruff", "check"] + folders)
        ruff_text = "ruff clean" if code == 0 else "ruff findings (not counted as a failure)"
        if code != 0:
            print(out.rstrip())
    print("b. %s" % ruff_text)

    # c. pytest
    code, _ = run(["-m", "pytest", "--version"])
    if code != 0:
        failed.append("pytest")
        pytest_text = "pytest is not installed (python -m pip install pytest; it is not in requirements.txt)"
        print("c. %s" % pytest_text)
    else:
        code, out = run(["-m", "pytest", "-q", "-p", "no:cacheprovider"])
        counts = pytest_counts(out)
        for line in out.splitlines():
            if line.startswith(("FAILED ", "ERROR ")):
                print("c.   %s" % line.strip())
        if code != 0:
            failed.append("pytest")
        pytest_text = "%d passed, %d failed, %d errors, %d skipped" % (
            counts["passed"], counts["failed"], counts["error"], counts["skipped"])
        print("c. pytest exit %d: %s" % (code, pytest_text))

    # d. discum/ against its manifest: a mismatch means discum changed without --write, so it is a failure
    code, out = run([os.path.join("tools", "verify_discum.py")])
    lines = out.rstrip().splitlines()
    for line in lines:
        print("d. %s" % line)
    if code != 0:
        failed.append("discum")
    discum_text = lines[-1].replace("discum ", "", 1) if lines else "no output"

    status = "FAILED (%s)" % ", ".join(failed) if failed else "OK"
    print("CHECK %s | compile: %s | ruff: %s | pytest: %s | discum: %s | exit %d"
          % (status, compile_text, ruff_text, pytest_text, discum_text,
             1 if failed else 0))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
