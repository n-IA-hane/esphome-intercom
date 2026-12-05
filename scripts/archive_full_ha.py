"""Archive one completed full-HA JUnit report under its verified Git tree."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", type=Path, help="complete, original pytest JUnit XML")
    parser.add_argument("tree", help="full Git tree hash verified at the start and end of the run")
    parser.add_argument("--output", type=Path, help="directory for local qualification receipts")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", args.tree):
        parser.error("expected the full hash of the tested Git tree")
    kind = subprocess.run(["git", "cat-file", "-t", args.tree], text=True, capture_output=True)
    if kind.returncode or kind.stdout.strip() != "tree":
        parser.error("the tested tree must exist in this repository")

    # Parse incrementally so an interrupted XML cannot become a published receipt.
    with args.junit.open("rb") as source:
        report = ET.iterparse(source)
        for _, element in report:
            element.clear()
        if report.root.tag not in {"testsuite", "testsuites"}:
            parser.error("expected a JUnit testsuite or testsuites root")
        source.seek(0)
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        output = args.output or state / "voip-stack" / "qualification" / "full-ha"
        output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output) as work:
            temporary = Path(work) / "report.gz"
            digest = hashlib.sha256()
            with temporary.open("wb") as archive:
                with gzip.GzipFile(filename="", fileobj=archive, mode="wb", mtime=0) as compressed:
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                        compressed.write(chunk)
            destination = output / f"{args.tree}-{digest.hexdigest()}.xml.gz"
            temporary.replace(destination)
    print(destination)


if __name__ == "__main__":
    main()
