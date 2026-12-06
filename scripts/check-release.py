#!/usr/bin/env python3
"""Reject tags that disagree with the extension's release inputs."""
import argparse
import os
from pathlib import Path
import re
import subprocess
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

parser = argparse.ArgumentParser()
parser.add_argument("tag")
parser.add_argument("--branch")
args = parser.parse_args()
if not re.fullmatch(r"0\.1\.(0|[1-9][0-9]*)", args.tag):
    parser.error("expected an unprefixed 0.1.N tag, for example 0.1.0")
root = Path(__file__).resolve().parent.parent
cargo = tomllib.loads((root / "Cargo.toml").read_text())["package"]["version"]
control = re.search(r"^default_version\s*=\s*'([^']+)'", (root / "pg_dml_guard.control").read_text(), re.M)
if not control or not args.tag == cargo == control[1]:
    parser.error("tag, Cargo.toml and control default_version must agree")
for path in (root / "sql" / f"pg_dml_guard--{args.tag}.sql", root / "docs/releases" / f"{args.tag}.md"):
    if not path.is_file() or not path.read_text().strip():
        parser.error(f"missing release input: {path.name}")
if args.branch:
    subprocess.run(["git", "merge-base", "--is-ancestor", "HEAD", f"origin/{args.branch}"], check=True, cwd=root)
if os.environ.get("GITHUB_OUTPUT"):
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"version={args.tag}\n")
print(args.tag)
