"""Station image renditions for grids: made once from the stored original, kept
beside it, and deleted with it — a 1024 px upload decoded for a 200 px card
was most of the Radio's opening on the kiosk."""
import io

import pytest
from PIL import Image

from backend.sources.radio.data import ImageManager


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(ImageManager, "IMAGES_DIR", tmp_path)
    return ImageManager()


def store(manager, name="logo.webp", side=1024):
    buffer = io.BytesIO()
    Image.new("RGB", (side, side), (200, 30, 30)).save(buffer, format="WEBP")
    (manager.IMAGES_DIR / name).write_bytes(buffer.getvalue())
    return name


def test_a_request_takes_the_smallest_rendition_that_covers_it():
    sizes = ImageManager.THUMBNAIL_SIZES
    for smaller, larger in zip(sizes, sizes[1:]):
        assert ImageManager.thumbnail_size(smaller + 1) == larger
    for size in sizes:
        assert ImageManager.thumbnail_size(size) == size
    assert ImageManager.thumbnail_size(1) == sizes[0]
    assert ImageManager.thumbnail_size(sizes[-1] + 1) is None


async def test_the_rendition_is_made_at_its_size_and_kept(manager):
    name = store(manager)

    first = await manager.as_thumbnail(name, 256)

    assert Image.open(io.BytesIO(first)).size == (256, 256)
    assert (manager.IMAGES_DIR / "logo.256.webp").read_bytes() == first
    assert await manager.as_thumbnail(name, 256) == first


async def test_an_original_no_larger_than_the_size_has_no_rendition(manager):
    name = store(manager, side=200)

    assert await manager.as_thumbnail(name, 256) is None
    assert not (manager.IMAGES_DIR / "logo.256.webp").exists()


async def test_no_image_no_rendition(manager):
    assert await manager.as_thumbnail("gone.webp", 256) is None


async def test_deleting_the_image_deletes_its_renditions(manager):
    name = store(manager)
    await manager.as_thumbnail(name, 256)
    await manager.as_thumbnail(name, 512)

    assert await manager.delete_image(name)

    assert sorted(p.name for p in manager.IMAGES_DIR.iterdir()) == []
