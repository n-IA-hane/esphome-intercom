#!/usr/bin/env python3
"""Build a separate, explicit-loopback Baresip test runner from an installed ABI.

No installed file, account, protocol implementation or host setting is changed.
Stock optional modules may be supplied from a build of the same Baresip version.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile


SOURCE = Path(__file__).with_name("baresip_loopback_module.c")


def fingerprint(path: Path) -> dict:
    return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def build(prefix: Path, output: Path, extras: list[Path], compiler: str) -> dict:
    prefix, output = prefix.resolve(), output.resolve()
    if output == prefix or output.is_relative_to(prefix):
        raise ValueError("The runner must be outside the installed Baresip prefix")
    binary = prefix / "bin/baresip"
    include, libraries = prefix / "include", prefix / "lib"
    stock = libraries / "baresip/modules"
    required = (binary, include / "baresip.h", include / "re/re.h",
                libraries / "libbaresip.so", libraries / "libre.so")
    for path in required:
        if not path.is_file():
            raise FileNotFoundError(path)
    if not os.access(binary, os.X_OK) or not stock.is_dir():
        raise ValueError("The prefix needs an executable Baresip and stock module directory")
    sources = {path.name: path.resolve() for path in sorted(stock.glob("*.so"))}
    for path in extras:
        path = path.resolve()
        if not path.is_file() or path.suffix != ".so":
            raise ValueError(f"Not a shared Baresip module: {path}")
        if path.name in sources and sources[path.name] != path:
            raise ValueError(f"Conflicting stock module: {path.name}")
        sources[path.name] = path
    if "test_loopback.so" in sources:
        raise ValueError("The supplied modules must not replace the test-host adapter")
    modules, runners = output / "modules", output / "bin"
    for name, source in sources.items():
        target = modules / name
        if target.exists() or target.is_symlink():
            if not target.is_symlink() or target.resolve() != source:
                raise ValueError(f"Refusing to overwrite an unrelated module: {target}")
    modules.mkdir(parents=True, exist_ok=True)
    runners.mkdir(parents=True, exist_ok=True)
    command = [compiler, "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
               f"-I{include}", f"-I{include / 're'}", str(SOURCE.resolve()),
               f"-L{libraries}", f"-Wl,-rpath,{libraries}", "-lbaresip", "-lre"]
    with tempfile.TemporaryDirectory(prefix="baresip-loopback-", dir=output) as temporary:
        compiled = Path(temporary) / "test_loopback.so"
        subprocess.run([*command, "-o", str(compiled)], check=True)
        compiled.replace(modules / compiled.name)
    for name, source in sources.items():
        target = modules / name
        if not target.is_symlink():
            target.symlink_to(source)
    wrapper = runners / "baresip"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(str(binary))} -m test_loopback.so "$@"\n')
    wrapper.chmod(0o755)
    manifest = {
        "purpose": "Explicit 127.0.0.1 test-host address using public Baresip APIs",
        "compiler": subprocess.check_output([compiler, "--version"], text=True).splitlines()[0],
        "compile_argv": [*command, "-o", str(modules / "test_loopback.so")],
        "input_source": fingerprint(SOURCE),
        "inputs": [fingerprint(path) for path in required],
        "modules": [fingerprint(path) for path in sorted(modules.glob("*.so"))],
        "runner": fingerprint(wrapper),
        "test_environment": {"PATH_prefix": str(runners),
                             "VOIP_TEST_BARESIP_MODULE_PATH": str(modules)},
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baresip-prefix", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--module", action="append", type=Path, default=[],
                        help="Additional stock module built for this exact Baresip ABI")
    parser.add_argument("--cc", default=shutil.which("cc") or "cc")
    args = parser.parse_args()
    result = build(args.baresip_prefix, args.output, args.module, args.cc)
    print(json.dumps(result["test_environment"], indent=2))


if __name__ == "__main__":
    main()
