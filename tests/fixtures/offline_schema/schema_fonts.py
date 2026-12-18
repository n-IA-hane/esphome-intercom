"""Prepare genuine display fonts once before the timed ESPHome schema tests.

fonts.json records the Google Fonts CSS responses and maps the two Material
Design URLs in the profiles to the same immutable revision. Only metadata
is tracked. The font files stay in the runner's temporary directory.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys

CATALOG = json.loads(Path(__file__).with_name("fonts.json").read_text())


def _verified(data: bytes, digest: str) -> bytes:
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Schema font SHA256 mismatch, expected {digest}")
    return data


def font_bytes(directory: Path, url: str) -> bytes | None:
    if url in CATALOG["css"]:
        return CATALOG["css"][url].encode()
    pinned = CATALOG["aliases"].get(url, url)
    if digest := CATALOG["ttf"].get(pinned):
        return _verified((directory / digest).read_bytes(), digest)
    return None


def prepare(directory: Path) -> None:
    from esphome.net_retry import fetch_with_retry, http_request

    directory.mkdir(parents=True, exist_ok=True)

    def fetch(url: str) -> None:
        digest = CATALOG["ttf"][url]
        path = directory / digest
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            return

        def download() -> bytes:
            response = http_request("GET", url, timeout=15)
            response.raise_for_status()
            return response.content

        path.write_bytes(_verified(fetch_with_retry(url, download), digest))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(fetch, CATALOG["ttf"]))


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
    print(f"Verified {len(CATALOG['ttf'])} ESPHome schema fonts")
