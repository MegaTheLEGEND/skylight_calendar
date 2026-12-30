#!/usr/bin/env python3
"""Vendor a released skylight_api package under custom_components/skylight/lib/.

A Home Assistant custom integration cannot declare pip requirements, so the
Skylight client library ships inside the component as a byte-exact copy of a
published release. This script makes that copy and verifies it.

    python scripts/vendor_skylight_api.py --source /repos/skylight-api --version 0.3.0
    python scripts/vendor_skylight_api.py --check

--source is a clone of skylight-community/skylight-api that has the tag v<version>.
The package is read with `git archive`, never pip, so the copy is offline and
deterministic. VENDORED.md records the version and a sha256 per file; --check
recomputes them and exits 1 on any drift (CI runs it). Never edit the vendored
files here — fix the library, release, re-vendor.

Standard library only (Python 3.13+), so it runs in CI with no install step.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "custom_components" / "skylight" / "lib"
PKG = LIB / "skylight_api"
MANIFEST = LIB / "VENDORED.md"
UPSTREAM = "https://github.com/skylight-community/skylight-api"
PACKAGE = "skylight_api"


def files_under(pkg: Path) -> list[Path]:
    return sorted(
        p
        for p in pkg.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    )


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_version(pkg: Path) -> str:
    match = re.search(r'^__version__ = "([^"]+)"$', (pkg / "__init__.py").read_text(encoding="utf-8"), re.MULTILINE)
    if not match:
        raise SystemExit(f"{pkg / '__init__.py'} declares no __version__")
    return match.group(1)


def vendor(source: Path, version: str) -> int:
    tag = f"v{version}"
    try:
        commit = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "--verify", f"{tag}^{{commit}}"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as err:
        raise SystemExit(f"{source} has no tag {tag}: {err.stderr.strip()}") from err
    try:
        archive = subprocess.run(
            ["git", "-C", str(source), "archive", "--format=tar", tag, PACKAGE],
            capture_output=True, check=True,
        ).stdout
    except subprocess.CalledProcessError as err:
        raise SystemExit(f"git archive {tag} {PACKAGE} failed in {source}: {err.stderr.decode().strip()}") from err
    LIB.mkdir(parents=True, exist_ok=True)
    staging = LIB / ".vendoring-staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(staging, filter="data")
        staged = staging / PACKAGE
        got = read_version(staged)
        if got != version:
            raise SystemExit(f"tag {tag} carries __version__ {got}, expected {version} — not vendoring")
        if PKG.exists():
            shutil.rmtree(PKG)
        staged.rename(PKG)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    files = files_under(PKG)
    today = dt.datetime.now(dt.UTC).date().isoformat()
    lines = [
        f"# Vendored: {PACKAGE} {version}",
        "",
        f"Source: {UPSTREAM} at tag `{tag}` (commit `{commit[:12]}`), read with `git archive`",
        f"on {today} by `scripts/vendor_skylight_api.py`. A byte-exact copy of the published",
        "release — do not edit it here; fix the library, release, re-vendor. The integration's",
        "wire behaviour is this package's, and `skills/skylight-api` in that repo is the wire's",
        "source of truth. `python scripts/vendor_skylight_api.py --check` verifies this table.",
        "",
        "| file | sha256 |",
        "|---|---|",
    ]
    lines += [f"| `{p.relative_to(PKG).as_posix()}` | `{sha256(p)}` |" for p in files]
    MANIFEST.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"vendored {PACKAGE} {version}: {len(files)} files from {tag} ({commit[:12]})")
    return 0


def check() -> int:
    if not MANIFEST.exists() or not PKG.exists():
        print("nothing vendored under custom_components/skylight/lib — run with --source and --version")
        return 1
    text = MANIFEST.read_text(encoding="utf-8")
    version = re.search(r"^# Vendored: skylight_api (\S+)$", text, re.MULTILINE)
    recorded = dict(re.findall(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \|$", text, re.MULTILINE))
    if not version or not recorded:
        print("VENDORED.md is malformed")
        return 1
    on_disk = {p.relative_to(PKG).as_posix(): sha256(p) for p in files_under(PKG)}
    problems = []
    # A row the hash regex does not match must not vanish from the comparison:
    # a removed file plus a mangled row would otherwise read as "in sync".
    rows = [ln for ln in text.splitlines() if ln.startswith("| ") and not ln.startswith("| file ") and ln != "|---|---|"]
    problems += [f"malformed row: {ln[:60]}" for ln in rows if not re.fullmatch(r"\| `[^`]+` \| `[0-9a-f]{64}` \|", ln)]
    for name, digest in recorded.items():
        if name not in on_disk:
            problems.append(f"missing: {name}")
        elif on_disk[name] != digest:
            problems.append(f"changed: {name}")
    problems += [f"unrecorded: {name}" for name in on_disk if name not in recorded]
    got = read_version(PKG)
    if got != version.group(1):
        problems.append(f"__version__ {got} vs manifest {version.group(1)}")
    for problem in problems:
        print("DRIFT:", problem)
    state = "in sync" if not problems else f"{len(problems)} problem(s)"
    print(f"vendored skylight_api {version.group(1)}: {len(recorded)} files, {state}")
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, help="a clone of skylight-community/skylight-api holding the tag")
    parser.add_argument("--version", help="the release to vendor, e.g. 0.3.0 (tag v0.3.0)")
    parser.add_argument("--check", action="store_true", help="verify the vendored copy against VENDORED.md")
    args = parser.parse_args()
    if args.check:
        return check()
    if not (args.source and args.version):
        parser.error("--source and --version are required unless --check")
    return vendor(args.source, args.version)


if __name__ == "__main__":
    sys.exit(main())
