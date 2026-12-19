"""Contact photos: normalization, the per-entry photo folder and its token."""

import io
import os
import time

import pytest
from PIL import Image

from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact

pytestmark = pytest.mark.ha


def image_bytes(size, colors, fmt="PNG", exif=None):
    """A test image split into vertical (two colors) or horizontal bands."""
    width, height = size
    image = Image.new("RGB", size, colors[0])
    if len(colors) > 1:
        image.paste(colors[1], (width // 2, 0, width, height))
    out = io.BytesIO()
    image.save(out, format=fmt, **({"exif": exif} if exif is not None else {}))
    return out.getvalue()


def near(pixel, color, tolerance=40):
    return all(abs(a - b) <= tolerance for a, b in zip(pixel, color, strict=True))


@pytest.fixture
def photos(hass, tmp_path):
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore

    hass.config.config_dir = str(tmp_path)
    return PhotoStore(hass, "entry1")


def test_normalize_makes_256_square_jpeg_without_exif():
    from custom_components.voip_stack.ha.contacts.photos import normalize_photo

    out = Image.open(io.BytesIO(normalize_photo(image_bytes((800, 400), ["red", "blue"]))))
    assert (out.format, out.size, out.mode) == ("JPEG", (256, 256), "RGB")
    assert near(out.getpixel((32, 128)), (255, 0, 0)) and near(out.getpixel((224, 128)), (0, 0, 255))

    # Orientation 6 means "rotate 90 degrees clockwise to display": the left band ends up on top.
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x010F] = "Example Camera"
    rotated = normalize_photo(image_bytes((400, 200), ["lime", "red"], fmt="JPEG", exif=exif.tobytes()))
    out = Image.open(io.BytesIO(rotated))
    assert near(out.getpixel((128, 32)), (0, 255, 0)) and near(out.getpixel((128, 224)), (255, 0, 0))
    assert "exif" not in out.info and not out.getexif()


def test_normalize_flattens_transparency_on_white():
    from custom_components.voip_stack.ha.contacts.photos import normalize_photo

    clear = io.BytesIO()
    Image.new("RGBA", (64, 64), (0, 0, 0, 0)).save(clear, format="PNG")
    out = Image.open(io.BytesIO(normalize_photo(clear.getvalue())))
    assert near(out.getpixel((128, 128)), (255, 255, 255))


def test_normalize_rejects_garbage_and_bombs(monkeypatch):
    from custom_components.voip_stack.ha.contacts import photos

    with pytest.raises(ValueError):
        photos.normalize_photo(b"definitely not an image")
    with pytest.raises(ValueError):
        photos.normalize_photo(b"")
    monkeypatch.setattr(photos, "MAX_PHOTO_PIXELS", 99 * 99)
    with pytest.raises(ValueError):
        photos.normalize_photo(image_bytes((100, 100), ["red"]))
    monkeypatch.setattr(photos, "MAX_PHOTO_INPUT", 10)
    with pytest.raises(ValueError):
        photos.normalize_photo(image_bytes((8, 8), ["red"]))


@pytest.mark.parametrize("error", ["struct", "index", "zero", "eof"])
def test_normalize_turns_any_decoder_failure_into_value_error(monkeypatch, error):
    """A malformed image can make a Pillow plugin raise almost anything."""
    import struct

    from custom_components.voip_stack.ha.contacts import photos

    raised = {"struct": struct.error("bad EXIF"), "index": IndexError("tag"),
              "zero": ZeroDivisionError("ratio"), "eof": EOFError("short")}[error]

    def broken(image):
        raise raised

    monkeypatch.setattr(photos.ImageOps, "exif_transpose", broken)
    with pytest.raises(ValueError):
        photos.normalize_photo(image_bytes((20, 20), ["red"]))


async def test_store_many_survives_any_decoder_failure(hass, photos, monkeypatch):
    import struct

    from custom_components.voip_stack.ha.contacts import photos as photo_module

    real = photo_module.ImageOps.exif_transpose

    def broken_for_blue(image):
        if image.getpixel((0, 0))[:3] == (0, 0, 255):
            raise struct.error("bad EXIF")
        return real(image)

    monkeypatch.setattr(photo_module.ImageOps, "exif_transpose", broken_for_blue)
    ids = await photos.async_store_many([image_bytes((20, 20), ["blue"]), image_bytes((20, 20), ["red"])])
    assert ids[0] == "" and ids[1]


async def test_store_is_content_addressed_and_idempotent(hass, photos):
    from custom_components.voip_stack.pbx.contacts.model import valid_photo_id

    data = image_bytes((300, 300), ["red", "blue"])
    first = await photos.async_store(data)
    again = await photos.async_store(data)
    assert first == again and valid_photo_id(first)
    assert photos.has(first) and not photos.has("0" * 40) and not photos.has("../../etc/passwd")
    assert sorted(os.listdir(photos.root)) == [f"{first}.jpg"]
    stored = await photos.async_read(first)
    assert Image.open(io.BytesIO(stored)).size == (256, 256)
    assert await photos.async_read("0" * 40) is None
    with pytest.raises(ValueError):
        await photos.async_store(b"garbage")


async def test_store_many_marks_failures_with_an_empty_id(hass, photos):
    good = image_bytes((50, 50), ["red"])
    ids = await photos.async_store_many([good, b"garbage", good])
    assert ids[0] and ids[1] == "" and ids[2] == ids[0]


async def test_prune_keeps_referenced_and_young_files(hass, photos):
    young = await photos.async_store(image_bytes((40, 40), ["red"]))
    old = await photos.async_store(image_bytes((40, 40), ["blue"]))
    kept = await photos.async_store(image_bytes((40, 40), ["lime"]))
    hour_ago = time.time() - 3700
    for pid in (old, kept):
        os.utime(os.path.join(photos.root, f"{pid}.jpg"), (hour_ago, hour_ago))
    stray = os.path.join(photos.root, "notes.txt")
    with open(stray, "w") as handle:
        handle.write("not ours")

    assert await photos.async_prune({kept}) == 1
    assert photos.has(young) and not photos.has(old) and photos.has(kept)
    assert os.path.exists(stray)


async def test_prune_without_a_folder_is_a_no_op(hass, photos):
    assert await photos.async_prune(set()) == 0


async def test_remove_all_deletes_the_folder(hass, photos):
    await photos.async_store(image_bytes((40, 40), ["red"]))
    await photos.async_remove_all()
    assert not os.path.exists(photos.root)
    await photos.async_remove_all()


async def test_photo_token_persists_and_is_stable(hass, hass_storage):
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    store = ContactStore(hass, "e1")
    await store.async_load()
    pid = "a" * 40
    token = store.photo_token(pid)
    assert token != store.photo_token("b" * 40)
    assert len(token) == 43 and token == store.photo_token(pid)
    await store.async_flush()

    again = ContactStore(hass, "e1")
    await again.async_load()
    assert again.photo_token(pid) == token


async def test_photo_ids_cover_manual_and_synced_contacts(hass, hass_storage):
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    store = ContactStore(hass, "e1")
    await store.async_load()
    store.upsert_manual([
        Contact(id="m1", source_id=MANUAL_SOURCE, name="Alice Example", photo="a" * 40),
        Contact(id="m2", source_id=MANUAL_SOURCE, name="Bob Example"),
    ])
    store.replace_partition("ab1", [Contact(id="ab1:u1", source_id="ab1", name="Cy Example", photo="b" * 40)])
    assert store.photo_ids() == {"a" * 40, "b" * 40}
