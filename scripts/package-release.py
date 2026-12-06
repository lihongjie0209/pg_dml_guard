#!/usr/bin/env python3
"""Package the built extension without embedding the build PG installation path."""
import argparse
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib

parser = argparse.ArgumentParser()
parser.add_argument("--pg-config", required=True)
parser.add_argument("--output", type=Path, default=Path("dist"))
args = parser.parse_args()
root = Path(__file__).resolve().parent.parent
version = tomllib.loads((root / "Cargo.toml").read_text())["package"]["version"]
pg_version = subprocess.check_output([args.pg_config, "--version"], text=True).strip()
match = re.search(r"PostgreSQL\s+(\d+)\.", pg_version)
if not match or platform.system() != "Linux" or platform.machine() != "x86_64":
    parser.error("release binaries are built for Linux x86_64 PostgreSQL")
major = int(match[1])
if major not in range(12, 20):
    parser.error("supported PostgreSQL majors: 12 through 19")
# A clean build avoids reusing an object compiled against another PG major.
subprocess.run(["make", "clean", f"PG_CONFIG={args.pg_config}"], cwd=root, check=True)
subprocess.run(["make", f"PG_CONFIG={args.pg_config}"], cwd=root, check=True)
commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, text=True, capture_output=True)
metadata = {
    "extension": "pg_dml_guard", "version": version,
    "postgres_version": pg_version, "postgres_major": major,
    "platform": "linux-x86_64", "build_platform": platform.platform(),
    "libc": platform.libc_ver(), "commit": commit.stdout.strip() if commit.returncode == 0 else None,
}
name = f"pg_dml_guard-{version}-pg{major}-linux-x86_64"
args.output.mkdir(parents=True, exist_ok=True)
archive = args.output.resolve() / f"{name}.tar.gz"
with tempfile.TemporaryDirectory(prefix="pg-dml-guard-package-") as temp:
    stage = Path(temp) / name
    (stage / "lib").mkdir(parents=True)
    (stage / "share/extension").mkdir(parents=True)
    shutil.copy2(root / "pg_dml_guard.so", stage / "lib")
    shutil.copy2(root / "pg_dml_guard.control", stage / "share/extension")
    for script in sorted((root / "sql").glob("pg_dml_guard--*.sql")):
        shutil.copy2(script, stage / "share/extension")
    for filename in ("README.md", "README.zh-CN.md", "LICENSE"):
        shutil.copy2(root / filename, stage)
    shutil.copy2(root / "scripts/install-release.sh", stage / "install.sh")
    (stage / "PG_MAJOR").write_text(f"{major}\n")
    (stage / "BUILD.json").write_text(json.dumps(metadata, indent=2) + "\n")
    with tarfile.open(archive, "w:gz") as output:
        output.add(stage, arcname=name)
print(archive)
