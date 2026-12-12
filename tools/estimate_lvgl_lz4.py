#!/usr/bin/env python3
"""Measure lossless LVGL 9 LZ4-HC payloads in an ESPHome build, offline.

Run with firmware.elf and its generated main.cpp. Requires pyelftools and
the host's liblz4. Only opaque, native RGB565 image arrays are measured.
Sizes include LVGL's variable-image compression header per independent
block. They exclude linker padding, descriptors, decoder code and cache.
"""

import argparse
import ctypes
import ctypes.util
import json
from pathlib import Path
import re
import struct

from elftools.common.exceptions import ELFError
from elftools.elf.elffile import ELFFile


# ESPHome emits placement new inside setup(). Match the concrete class so
# runtime images such as Sendspin artwork cannot enter the flash estimate.
IMAGE = re.compile(
    r"\s*new\((\w+)\)\s+image::Image\((\w+),\s*(\d+),\s*(\d+),\s*"
    r"image::IMAGE_TYPE_RGB565,\s*image::TRANSPARENCY_OPAQUE,\s*false\);\s*"
)
LVGL_HEADER = struct.Struct("<III")  # LVGL 9.6 scripts/LVGLImage.py
LV_IMAGE_COMPRESS_LZ4 = 2
HC_LEVEL = 12


def load_lz4():
    name = ctypes.util.find_library("lz4")
    if not name:
        raise RuntimeError("Host liblz4 is required")
    lib = ctypes.CDLL(name)
    ptr, integer = ctypes.c_void_p, ctypes.c_int
    lib.LZ4_versionString.argtypes = []
    lib.LZ4_versionString.restype = ctypes.c_char_p
    lib.LZ4_compressBound.argtypes = [integer]
    lib.LZ4_compress_HC.argtypes = [ptr, ptr, integer, integer, integer]
    lib.LZ4_decompress_safe.argtypes = [ptr, ptr, integer, integer]
    return lib


def verified_size(raw: bytes, lib) -> int:
    if not 0 < len(raw) <= 0x7E000000:  # LZ4_MAX_INPUT_SIZE
        raise ValueError("Invalid LZ4 input size")
    capacity = lib.LZ4_compressBound(len(raw))
    if capacity <= 0:
        raise ValueError("Invalid LZ4 input size")
    payload = ctypes.create_string_buffer(LVGL_HEADER.size + capacity)
    block = ctypes.byref(payload, LVGL_HEADER.size)
    size = lib.LZ4_compress_HC(raw, block, len(raw), capacity, HC_LEVEL)
    if size <= 0:
        raise RuntimeError("LZ4-HC compression failed")
    # LVGL stores a raw block, without an extra size prefix or frame wrapper.
    LVGL_HEADER.pack_into(payload, 0, LV_IMAGE_COMPRESS_LZ4, size, len(raw))
    decoded = ctypes.create_string_buffer(len(raw))
    count = lib.LZ4_decompress_safe(block, decoded, size, len(raw))
    if count != len(raw) or decoded.raw != raw:
        raise RuntimeError("LZ4 round trip changed the image")
    return LVGL_HEADER.size + size


def image_arrays(main: Path):
    with main.open(encoding="utf-8") as source:
        for line in source:
            if "image::Image(" not in line or "image::IMAGE_TYPE_RGB565" not in line:
                continue
            match = IMAGE.fullmatch(line)
            if not match:
                raise ValueError("Unsupported RGB565 constructor or pixel layout")
            name, array, width, height = match.groups()
            group = "idle" if re.fullmatch(r"idle_\d+", name) else "static"
            yield group, array, int(width) * int(height) * 2


def measure(firmware: Path, main: Path) -> dict:
    lib = load_lz4()
    groups = {
        group: dict(images=0, raw_bytes=0, lvgl_bytes=0, largest_raw_bytes=0)
        for group in ("static", "idle", "total")
    }
    seen = set()
    with firmware.open("rb") as stream:
        elf = ELFFile(stream)
        table = elf.get_section_by_name(".symtab")
        if table is None:
            raise ValueError("A firmware ELF with a symbol table is required")
        for group, array, expected in image_arrays(main):
            # Itanium C++ ABI for a local static in setup().
            matches = table.get_symbol_by_name(f"_ZZ5setupvE{len(array)}{array}")
            if not matches or len(matches) != 1:
                raise ValueError("Missing or ambiguous image symbol")
            symbol = matches[0]
            if symbol["st_info"]["type"] != "STT_OBJECT" or symbol["st_size"] != expected or not expected:
                raise ValueError("ELF symbol does not match the RGB565 dimensions")
            section = elf.get_section(symbol["st_shndx"])
            offset = symbol["st_value"] - section["sh_addr"]
            if section["sh_type"] != "SHT_PROGBITS" or offset < 0 or offset + expected > section["sh_size"]:
                raise ValueError("Image is outside the file-backed ELF section")
            position = section["sh_offset"] + offset
            if position in seen:
                raise ValueError("Shared image storage would be counted twice")
            seen.add(position)
            stream.seek(position)
            raw = stream.read(expected)
            if len(raw) != expected:
                raise ValueError("Truncated ELF image")
            size = verified_size(raw, lib)
            for row in (groups[group], groups["total"]):
                row["images"] += 1
                row["raw_bytes"] += expected
                row["lvgl_bytes"] += size
                row["largest_raw_bytes"] = max(row["largest_raw_bytes"], expected)
    if not seen:
        raise ValueError("No native RGB565 image arrays found")
    for row in groups.values():
        row["saved_bytes"] = row["raw_bytes"] - row["lvgl_bytes"]
    return {
        "liblz4": lib.LZ4_versionString().decode("ascii"),
        "hc_level": HC_LEVEL,
        "header_bytes_per_image": LVGL_HEADER.size,
        "verified_images": len(seen),
        **groups,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("firmware", type=Path)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    try:
        report = measure(args.firmware, args.source)
    except (ELFError, OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
