#!/usr/bin/env python3
"""Install the packages changed in the working tree in a Gentoo container."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

STAGE3_IMAGE = "docker.io/gentoo/stage3:latest"
PORTAGE_IMAGE = "docker.io/gentoo/portage:latest"
LOG_LINES = 40

# Not worth it here, and the reason why.
SKIPPED = {
    "www-client/firefox": "takes hours to build, and Gentoo tests the ebuilds this mirrors",
}


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def changed_packages(root: Path) -> list[str]:
    status = git(root, "status", "--porcelain", "--no-renames", "--untracked-files=all", "-z")
    packages = set()
    for entry in filter(None, status.split("\0")):
        parts = Path(entry[3:]).parts
        if len(parts) >= 3 and any((root / parts[0] / parts[1]).glob("*.ebuild")):
            packages.add(f"{parts[0]}/{parts[1]}")
    return sorted(packages)


def revert(root: Path, package: str) -> None:
    git(root, "reset", "--quiet", "HEAD", "--", package)
    if git(root, "ls-files", "--", package):
        git(root, "checkout", "--quiet", "HEAD", "--", package)
    git(root, "clean", "-fdq", "--", package)


def run_tests(engine: str, root: Path, packages: list[str], logs: Path) -> dict[str, str]:
    """Return the result of every package that got one."""
    tree = f"overlay-test-tree-{os.getpid()}"
    results: dict[str, str] = {}
    try:
        # Starting it once fills the volume that holds the Gentoo repository.
        subprocess.run([engine, "run", "--name", tree, PORTAGE_IMAGE, "/bin/true"], check=True)
        proc = subprocess.Popen(
            [
                engine, "run", "--rm",
                "--volumes-from", tree,
                "--volume", f"{root}:/src:ro",
                "--volume", f"{logs}:/logs",
                STAGE3_IMAGE,
                "bash", "/src/scripts/install_test.sh", *packages,
            ],
            stdout=subprocess.PIPE,
            text=True,
        )  # fmt: skip
        assert proc.stdout is not None
        for line in proc.stdout:
            print(line, end="", flush=True)
            m = re.match(r"RESULT (\S+) (.+)", line)
            if m:
                results[m.group(1)] = m.group(2)
        if proc.wait() != 0:
            print(f"The test container exited with status {proc.returncode}")
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Unable to run the test container: {exc}")
    finally:
        subprocess.run([engine, "rm", "--force", "--volumes", tree], capture_output=True)
    return results


def append_to(variable: str, text: str) -> None:
    path = os.getenv(variable)
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "packages", nargs="*", help="category/name to test instead of what changed"
    )
    parser.add_argument(
        "--revert", action="store_true", help="Undo the changes to packages that fail"
    )
    args = parser.parse_args()
    if args.revert and args.packages:
        parser.error("--revert only works on the changed packages")

    root = Path(__file__).resolve().parents[1]
    packages = args.packages or changed_packages(root)
    for package in packages:
        if not any((root / package).glob("*.ebuild")):
            parser.error(f"no such package: {package}")
    for package in [p for p in packages if p in SKIPPED]:
        print(f"Not testing {package}: {SKIPPED[package]}")
        packages.remove(package)

    failures: dict[str, str] = {}
    if packages:
        engine = shutil.which("docker") or shutil.which("podman")
        if engine is None:
            parser.error("docker or podman is required")
        print(f"Testing {', '.join(packages)}", flush=True)
        with tempfile.TemporaryDirectory() as td:
            logs = Path(td)
            logs.chmod(0o777)
            results = run_tests(engine, root, packages, logs)
            for package in packages:
                # No result means that the container broke down: not tested, so not good.
                result = results.get(package, "failed: the test did not finish")
                if result == "ok":
                    continue
                failures[package] = result.removeprefix("failed: ")
                log = logs / f"{package.split('/')[1]}.log"
                if log.is_file():
                    print(f"\n--- end of the log of {package}")
                    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
                    print("\n".join(lines[-LOG_LINES:]))
    else:
        print("No packages to test")

    for package, reason in failures.items():
        if args.revert:
            revert(root, package)
            reason += " (update not committed)"
        print(f"{package}: {reason}")
        if os.getenv("GITHUB_ACTIONS") == "true":
            print(f"::error title=Install test failed::{package}: {reason}")
        append_to("GITHUB_STEP_SUMMARY", f"- :x: **{package}** failed the install test: {reason}")

    # The workflow only commits after this, so a crash above commits nothing.
    append_to("GITHUB_OUTPUT", "checked=true")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
