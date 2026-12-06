#!/usr/bin/env python3
"""Read actual ELF version requirements, not the build host's libc version."""
import argparse
import json
from pathlib import Path
import re
import subprocess


def inspect_elf(binary: Path, maximum: str = "2.35") -> dict:
    info = subprocess.check_output(["readelf", "--version-info", "--wide", str(binary)], text=True)
    versions = sorted(set(re.findall(r"Name: (GLIBC_[A-Za-z0-9_.]+)", info)),
                      key=lambda value: tuple(int(n) for n in value[6:].split('.')) if re.fullmatch(r'GLIBC_[0-9.]+', value) else (999,))
    ceiling = tuple(int(n) for n in maximum.split('.'))
    for value in versions:
        if not re.fullmatch(r"GLIBC_[0-9.]+", value) or tuple(int(n) for n in value[6:].split('.')) > ceiling:
            raise ValueError(f"{binary}: requires {value}, exceeds GLIBC_{maximum}")
    symbols = subprocess.check_output(["objdump", "-T", str(binary)], text=True)
    requirements = {}
    for line in symbols.splitlines():
        match = re.search(r"\((GLIBC_[0-9.]+)\)\s+(\S+)$", line)
        if match:
            requirements.setdefault(match[1], []).append(match[2])
    return {"glibc_ceiling": maximum, "required_glibc_versions": versions,
            "max_required_glibc": versions[-1][6:] if versions else None,
            "required_glibc_symbols": {k: sorted(set(v)) for k, v in requirements.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    parser.add_argument("--max-glibc", default="2.35")
    args = parser.parse_args()
    print(json.dumps(inspect_elf(args.binary, args.max_glibc), indent=2))
