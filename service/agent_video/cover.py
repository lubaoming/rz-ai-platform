"""讲解视频封面：从第一页页图生成并持久化 `cover.jpg`。

为什么不直接依赖 `pages[0].image`：它在 `slides/` 中间产物目录里，会被
`store.prune_old_intermediates` 清掉；封面单独存任务目录根，永远保留。
旧任务没有 `cover_path` 时仍回退 `pages[0].image`（可能已清理 → 返回空串，
前端降级为无封面占位，不报错）。
"""

import logging
from pathlib import Path

from config.settings import settings

logger = logging.getLogger(__name__)

COVER_MAX_WIDTH = 720
COVER_JPEG_QUALITY = 82


def make_cover(pages: list[dict], work: Path) -> str:
  """从第一页页图生成 JPEG 封面（宽 ≤720 等比），返回路径；任何失败返回空串。"""
  try:
    image = (pages[0].get('image') if pages else '') or ''
    if not image or not Path(image).is_file():
      return ''
    from PIL import Image

    with Image.open(image) as img:
      rgb = img.convert('RGB')
      w, h = rgb.size
      if w > COVER_MAX_WIDTH:
        rgb = rgb.resize((COVER_MAX_WIDTH, max(1, round(h * COVER_MAX_WIDTH / w))))
      out = work / 'cover.jpg'
      rgb.save(out, format='JPEG', quality=COVER_JPEG_QUALITY)
    return str(out)
  except Exception as e:  # noqa: BLE001 - 封面失败不能影响成片
    logger.warning('生成视频封面失败（忽略）: %s', e)
    return ''


def _in_data_root(path: Path) -> bool:
  try:
    return path.is_relative_to(Path(settings.AGENT_ANALYSIS_DATA_DIR).resolve())
  except Exception:  # noqa: BLE001
    return False


def resolve_cover(task: dict) -> str:
  """解析任务封面的可读路径：cover_path 优先，回退 pages[0].image；无效返回空串。"""
  candidates: list[str] = [task.get('cover_path') or '']
  pages = task.get('pages') or []
  if pages:
    candidates.append(pages[0].get('image') or '')
  for raw in candidates:
    if not raw:
      continue
    try:
      path = Path(raw).resolve()
    except Exception:  # noqa: BLE001
      continue
    if path.is_file() and _in_data_root(path):
      return str(path)
  return ''
