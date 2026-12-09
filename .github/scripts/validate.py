#!/usr/bin/env python3
"""Run `claude plugin validate --strict --json` on each path given and fail on any error or warning, except the
accepted ones below. In CI (GITHUB_ACTIONS set) a missing CLI or an unreadable report fails; locally it only warns and
leaves the verdict to check_manifests.py. Usage: validate.py PATH..."""
import os
import json
import shutil
import subprocess
import sys

# The only accepted finding: strict validate warns (and exits 1) on any plugin with a bin/ folder, because claude.ai
# refuses those. bin/ puts copilot-delegate and tf-readonly on PATH by design; claude.ai distribution is out of scope.
ACCEPTED = [("bin", "claude.ai refuses a plugin with files in its bin/ folder")]


def findings(report):
    sections = [report.get("manifest") or {}] + list(report.get("contents") or [])
    for s in sections:
        for kind in ("errors", "warnings"):
            for item in s.get(kind) or []:
                yield kind, item.get("path"), item.get("message", "")


def main(paths):
    ci = bool(os.environ.get("GITHUB_ACTIONS"))
    level = "error" if ci else "warning"
    claude = shutil.which("claude")
    if not claude:
        print(f"::{level}::claude is not installed" + ("" if ci else "; relying on check_manifests.py"))
        return 1 if ci else 0
    failed = False
    for path in paths:
        proc = subprocess.run([claude, "plugin", "validate", "--strict", "--json", path], capture_output=True,
                              text=True)
        try:
            report = json.loads(proc.stdout)
        except json.JSONDecodeError:
            report = None
        if not isinstance(report, dict):
            print(f"::{level}::no validate report for {path} (exit {proc.returncode}): {proc.stderr.strip()[:500]}"
                  + ("" if ci else "; relying on check_manifests.py"))
            failed = failed or ci
            continue
        bad = [(k, p, m) for k, p, m in findings(report)
               if k == "errors" or not any(p == ap and m.startswith(am) for ap, am in ACCEPTED)]
        for k, p, m in bad:
            print(f"::error::{path}: {k[:-1]} at {p}: {m}")
        accepted = sum(1 for _ in findings(report)) - len(bad)
        if proc.returncode != 0 and not bad and not accepted:
            bad = [("errors", None, f"exit {proc.returncode} without findings")]
            print(f"::error::{path}: validate exited {proc.returncode} without findings")
        print(f"{path}: {'ok' if not bad else 'FAILED'}" + (f" ({accepted} accepted warning(s))" if accepted else ""))
        failed = failed or bool(bad)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] or ["."]))
