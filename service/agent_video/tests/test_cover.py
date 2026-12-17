"""讲解视频封面自检（纯 assert，不连网不连库）：`python -m service.agent_video.tests.test_cover`。"""

import tempfile
from pathlib import Path

from PIL import Image

from config.settings import settings
from service.agent_video import cover


def _make_png(path: Path, w: int, h: int) -> str:
  Image.new('RGB', (w, h), (30, 80, 140)).save(path)
  return str(path)


def test_make_cover_downscales() -> None:
  with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    img = _make_png(root / 'page_001.png', 1600, 900)
    out = cover.make_cover([{'image': img}], root)
    assert out == str(root / 'cover.jpg'), out
    assert Path(out).is_file()
    with Image.open(out) as im:
      assert im.format == 'JPEG', im.format
      assert im.size == (720, 405), im.size
  print('ok test_make_cover_downscales')


def test_make_cover_no_upscale() -> None:
  with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    img = _make_png(root / 'page_001.png', 400, 300)
    out = cover.make_cover([{'image': img}], root)
    assert out == str(root / 'cover.jpg')
    with Image.open(out) as im:
      assert im.size == (400, 300), im.size
  print('ok test_make_cover_no_upscale')


def test_make_cover_invalid() -> None:
  with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    assert cover.make_cover([], root) == ''
    assert cover.make_cover([{'image': ''}], root) == ''
    assert cover.make_cover([{'image': str(root / 'missing.png')}], root) == ''
  print('ok test_make_cover_invalid')


def test_resolve_cover() -> None:
  with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    prev = settings.AGENT_ANALYSIS_DATA_DIR
    settings.AGENT_ANALYSIS_DATA_DIR = str(root)
    try:
      cover_img = _make_png(root / 'cover.jpg', 720, 405)
      page_img = _make_png(root / 'page_001.png', 800, 450)
      # cover_path 优先
      assert cover.resolve_cover(
        {'cover_path': cover_img, 'pages': [{'image': page_img}]}) == str(Path(cover_img).resolve())
      # 回退 pages[0].image
      assert cover.resolve_cover(
        {'cover_path': '', 'pages': [{'image': page_img}]}) == str(Path(page_img).resolve())
      # 都无 → 空
      assert cover.resolve_cover({'pages': []}) == ''
      assert cover.resolve_cover({}) == ''
      # 数据目录之外拒绝
      outside = _make_png(root.parent / 'outside_cover_xyz.png', 64, 64)
      try:
        assert cover.resolve_cover({'cover_path': outside}) == ''
      finally:
        Path(outside).unlink(missing_ok=True)
    finally:
      settings.AGENT_ANALYSIS_DATA_DIR = prev
  print('ok test_resolve_cover')


if __name__ == '__main__':
  test_make_cover_downscales()
  test_make_cover_no_upscale()
  test_make_cover_invalid()
  test_resolve_cover()
  print('ALL PASS')
