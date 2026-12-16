# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""LVGL 9 variable-image LZ4-HC encoding shared by codegen and offline measurement."""

import ctypes
import ctypes.util
import struct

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


def encode(raw: bytes, lib) -> bytes:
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
    return payload.raw[:LVGL_HEADER.size + size]
