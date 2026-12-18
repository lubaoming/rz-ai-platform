"""
文档加载器：支持多种文件格式的加载（优化版本）
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from langchain_core.documents import Document
import pandas as pd
from pypdf import PdfReader
from docx2txt import process
import contextvars
import re
import logging
import tempfile
import subprocess
import json
import time
from collections import defaultdict

from bs4 import BeautifulSoup

from config.settings import settings

logger = logging.getLogger(__name__)


# SOP/EOP/MOP 模板段落关键词（用于结构化 XLSX 解析）
_SECTION_PATTERNS: list[tuple[str, str]] = [
    ("cover", r"封面|文档编号|RZKJ-LF|文档控制|版权声明|内部公开|基本信息"),
    ("version", r"版本控制|修订记录|修改记录|变更记录|版本号|修订|版本历史"),
    ("risk", r"风险评估|风险识别|危险源|风险等级|风险分析|安全风险"),
    ("prerequisites", r"操作前检查|前置条件|准备工作|开机条件|启动条件|操作条件"),
    ("tools", r"所需工具|仪器仪表|工具清单|所需仪表|所需仪器|工具材料|备品备件"),
    ("steps", r"操作步骤|操作流程|操作过程|工作步骤|执行步骤|处理步骤|维护步骤|应急步骤|操作程序"),
    ("rollback", r"回滚方案|回退方案|应急措施|恢复方案|异常处理|终止条件"),
    ("signoff", r"签字确认|签发|审批|批准|确认签字|操作确认|拟制|会签|标准化"),
]

# 文件路径中提取 doc_type 的模式
_DOC_TYPE_PATTERNS: list[tuple[str, str]] = [
    ("SOP", r"SOP|标准操作|sop|Sop"),
    ("EOP", r"EOP|应急操作|eop|Eop"),
    ("MOP", r"MOP|维护操作|mop|Mop"),
]

# 文件路径中提取 subsystem 的模式
_SUBSYSTEM_PATTERNS: list[tuple[str, str]] = [
    ("供配电", r"供配电|配电|电源|电力|电气"),
    ("制冷", r"制冷|冷却|空调|暖通"),
    ("智能化", r"智能化|消防|门禁|监控|安防|报警"),
]


def extract_doc_metadata(file_path: str) -> dict[str, str]:
    """从文件路径中提取 doc_type 和 subsystem。

    Returns:
        {"doc_type": "...", "subsystem": "..."}
        匹配不到时返回 "general"，确保所有 chunk 都有元数据字段，
        避免意图过滤器中被直接排除。
    """
    path_str = str(file_path)
    doc_type = "general"
    subsystem = "general"
    for dt, pattern in _DOC_TYPE_PATTERNS:
        if re.search(pattern, path_str):
            doc_type = dt
            break
    for sub, pattern in _SUBSYSTEM_PATTERNS:
        if re.search(pattern, path_str):
            subsystem = sub
            break
    return {"doc_type": doc_type, "subsystem": subsystem}


def _detect_section_type(row_text: str) -> str | None:
    """检测行文本是否匹配某个模板段落。

    仅在短行（<=60 字符，像 section 标题）或 pattern 出现在行首时触发。
    避免长行中偶然包含关键词（如修改记录含"操作步骤"）导致误切 section。
    """
    text = (row_text or "").strip()
    if not text or len(text) < 3:
        return None
    for section_type, pattern in _SECTION_PATTERNS:
        m = re.search(pattern, text)
        if m:
            # 短行直接触发（section 标题通常很短）
            # 长行仅当 pattern 在行首时触发（避免正文偶然命中关键词）
            if len(text) <= 60 or m.start() == 0:
                return section_type
    return None


def _html_table_to_markdown(html_table: str) -> str:
    """将 HTML <table> 转换为 Markdown 表格，支持 rowspan/colspan 合并单元格。"""
    soup = BeautifulSoup(html_table, 'lxml')
    table = soup.find('table')
    if not table:
        return html_table

    # 网格填充算法：处理 rowspan/colspan，把每个单元格文本填到二维网格对应位置
    grid: list[list[str | None]] = []
    for tr in table.find_all('tr'):
        row_idx = len(grid)
        grid.append([])
        col_idx = 0
        for cell in tr.find_all(['td', 'th']):
            # 跳过已被上层 rowspan 占据的位置
            while col_idx < len(grid[row_idx]) and grid[row_idx][col_idx] is not None:
                col_idx += 1
            text = cell.get_text(strip=True)
            try:
                rs = int(cell.get('rowspan', 1) or 1)
            except (TypeError, ValueError):
                rs = 1
            try:
                cs = int(cell.get('colspan', 1) or 1)
            except (TypeError, ValueError):
                cs = 1
            for r in range(row_idx, row_idx + rs):
                while len(grid) <= r:
                    grid.append([])
                for c in range(col_idx, col_idx + cs):
                    while len(grid[r]) <= c:
                        grid[r].append(None)
                    grid[r][c] = text
            col_idx += cs

    rows = [[(c or '') for c in row] for row in grid if any(c is not None for c in row)]
    if len(rows) < 2:
        return html_table

    # 补齐列数
    max_cols = max(len(r) for r in rows)
    for r in rows:
        while len(r) < max_cols:
            r.append('')

    lines: list[str] = []
    # 首行作表头 + 分隔线
    lines.append('| ' + ' | '.join(rows[0]) + ' |')
    lines.append('| ' + ' | '.join(['---'] * max_cols) + ' |')
    for r in rows[1:]:
        lines.append('| ' + ' | '.join(r) + ' |')

    return '\n' + '\n'.join(lines) + '\n'


def clean_text(text: str) -> str:
    """
    清理文本，去除噪声和重复内容。

    保留 markdown 结构化元素（代码围栏、表格分隔线等），
    避免破坏 Mermaid 代码块和 Markdown 表格。
    """
    if not text:
        return ""

    import re

    # 去除多余空白字符（保留代码围栏内的缩进）
    text = re.sub(r"[\r\n]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)

    # HTML 表格 → Markdown 表格
    text = re.sub(
        r'<table>.*?</table>',
        lambda m: _html_table_to_markdown(m.group(0)),
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # 清理内联 HTML 标签（<sub>/<sup>/<br>/<span> 等），保留标签内文本
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(
        r'</?(?:sub|sup|small|font|span|em|strong|b|i|u)[^>]*>', '', text, flags=re.IGNORECASE
    )

    # 去除重复的页眉页脚模式
    lines = text.split("\n")
    cleaned_lines = []
    seen_lines = set()

    for line in lines:
        stripped = line.strip()
        # 保留 markdown 结构化短行：代码围栏、表格分隔线、空标题等
        is_structural = (
            stripped.startswith("```")  # 代码围栏
            or re.match(r"^[\|\-:]+\s*$", stripped)  # markdown 表格分隔线
            or stripped.startswith("##")  # 标题
            or stripped.startswith("![")  # 图片引用
            or stripped in ("", "---", "***")  # 空行、分隔线
        )
        if not is_structural and len(stripped) < 5:
            continue
        # 结构化行不做去重（避免多个 Mermaid/表格被误删）
        if not is_structural:
            line_hash = stripped[:150]
            if line_hash in seen_lines:
                continue
            seen_lines.add(line_hash)
        cleaned_lines.append(line)

    return "\n".join(cleaned_lines).strip()


def load_documents(file_path: str) -> list[Document]:
    """
    根据文件扩展名加载文档。

    Args:
        file_path: 文件路径

    Returns:
        List[Document]: 加载的文档列表

    Raises:
        ValueError: 不支持的文件类型
        FileNotFoundError: 文件不存在
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"文件不存在: {file_path}")

    suffix = path.suffix.lower()

    if suffix == ".pdf":
        return _load_pdf_cached(file_path)
    elif suffix == ".docx":
        return _load_docx(file_path)
    elif suffix == ".xlsx" or suffix == ".xls":
        return _load_excel(file_path)
    elif suffix == ".csv":
        return _load_csv(file_path)
    elif suffix == ".txt":
        return _load_txt(file_path)
    elif suffix == ".md":
        return _load_md(file_path)
    else:
        raise ValueError(f"不支持的文件类型: {suffix}")


def _describe_image(image_path: str, caption: str = "", footnote: str = "") -> str:
    """使用多模态模型生成图片文字描述。"""
    import base64
    import asyncio

    from core.model_gateway import model_gateway
    from core.scheduler.scheduler import scheduler
    from core.scheduler.enums import TaskType

    with open(image_path, "rb") as f:
        image_data = base64.b64encode(f.read()).decode("utf-8")

    context_parts = ["请用中文描述这张图片的内容。"]
    if caption:
        context_parts.append(f"图片标题：{caption}")
    if footnote:
        context_parts.append(f"图片脚注：{footnote}")
    context_parts.append(
        "如果这是一个流程图、架构图或数据图表，请同时做两件事：\n"
        "1. 用 Mermaid 语法描述该图的结构（flowchart TD/LR、graph、sequenceDiagram 等），"
        "确保 Mermaid 代码可直接渲染；\n"
        "2. 另起一段用文字简要说明图中展示的流程、关系和关键信息。\n"
        "如果图片包含表格数据，请用 Markdown 表格格式输出。"
    )

    async def _run() -> str:
        return await asyncio.wait_for(
            scheduler.schedule(
                task_type=TaskType.INGESTION,
                coro=model_gateway.vision(
                    system_prompt="你是一个专业的技术文档分析助手，擅长描述图片内容并生成结构化输出。",
                    user_text="\n".join(context_parts),
                    images=[image_data],
                    temperature=0.0,
                ),
            ),
            timeout=30,
        )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_run())
    else:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(asyncio.run, _run()).result()


def _extract_mermaid_after_image(md_text: str, match_end: int) -> str | None:
    """匹配图片后的 <details> 块中的 Mermaid 代码。

    若图片后面紧跟 <details>...</details> 且内部含 ```mermaid ... ```，
    则返回 Mermaid 代码块，否则返回 None。
    """
    tail = md_text[match_end:match_end + 3000]
    m = re.match(
        r'\s*\n\s*<details>\s*\n?\s*<summary>.*?</summary>\s*\n?\s*'
        r'```mermaid\s*\n(.*?)```\s*\n?\s*</details>',
        tail, re.DOTALL,
    )
    if m:
        return m.group(1).strip()
    return None


def _process_markdown_images(md_text: str, md_dir: Path | None = None) -> str:
    """将 markdown 中的 ![](images/xxx.jpg) 替换为内联的结构化内容。

    - 图片后面有 <details> 含 Mermaid → 用 Mermaid 代码替换图片引用
    - 去掉 <details> 包装，保留 Mermaid 代码块
    - 普通图片 → 调用 VLM 生成 Mermaid + 文字描述
    - VLM 失败 → 静默丢弃
    """
    img_re = re.compile(r'!\[(.*?)\]\((images/[^)]+)\)')

    def _replace_img(m: re.Match) -> str:
        caption = m.group(1).strip()
        img_rel_path = m.group(2)
        mermaid_code = _extract_mermaid_after_image(md_text, m.end())
        if mermaid_code:
            prefix = f"**{caption}**\n\n" if caption else ""
            return f"\n\n{prefix}```mermaid\n{mermaid_code}\n```\n"

        # 无内置 Mermaid，尝试 VLM 描述图片
        if md_dir:
            full_path = md_dir / img_rel_path
            if full_path.exists():
                try:
                    desc = _describe_image(str(full_path), caption=caption)
                    if desc:
                        prefix = f"**{caption}**\n\n" if caption else ""
                        return f"\n\n{prefix}{desc}\n\n"
                except Exception as e:
                    logger.warning("图片 VLM 描述失败 %s: %s", img_rel_path, e)
                # VLM 失败或返回空：保留占位提示，避免 LLM 丢失上下文
                prefix = f"**{caption}**" if caption else "**图片**"
                return f"\n\n{prefix}（图片内容未能自动解析，请勿基于此图编造信息）\n\n"

        return ""  # 非 MinerU 来源或图片文件不存在：丢弃

    # 替换图片引用
    result = img_re.sub(_replace_img, md_text)

    # 清洗掉已被内联的 <details> 包装（保留内容已在上面替换为 Mermaid 代码块）
    result = re.sub(
        r'\n\s*<details>\s*\n?\s*<summary>.*?</summary>\s*\n?\s*'
        r'```mermaid\s*\n.*?```\s*\n?\s*</details>',
        '', result, flags=re.DOTALL,
    )

    return result


def _replace_images_in_markdown(md_text: str, md_dir: Path, content_list: list) -> str:
    """将 markdown 中的 ![image](...) 引用替换为结构化内容。

    优先使用 markdown 内自带的 Mermaid 流程图，不再调用多模态 LLM。
    用于 fallback 路径：当 content_list 中没有文本条目时，
    将 markdown 中的图片引用替换后以整篇 markdown 作为 Document。
    """
    # 新版：直接用 markdown 内置的 Mermaid/结构化内容，无需 content_list
    if not content_list:
        return _process_markdown_images(md_text, md_dir=md_dir)

    # 旧版兼容：content_list 的 caption/footnote 降级
    image_meta: dict[str, dict[str, str]] = {}
    for item in content_list:
        if isinstance(item, dict) and item.get("type") == "image" and item.get("img_path"):
            image_meta[item["img_path"]] = {
                "caption": " ".join(item.get("image_caption", []) or []),
                "footnote": " ".join(item.get("image_footnote", []) or []),
            }

    # 与 _process_markdown_images 同一套引用格式：此前误用了隔壁函数的局部变量 img_re（NameError）
    img_re = re.compile(r'!\[(.*?)\]\((images/[^)]+)\)')

    def _replace_match(m: re.Match) -> str:
        # group(1) 是替代文字、group(2) 才是图片相对路径（原来取 group(1)，image_meta 必然查不到）
        img_rel_path = m.group(2)
        mermaid_code = _extract_mermaid_after_image(md_text, m.end())
        if mermaid_code:
            return f"\n\n```mermaid\n{mermaid_code}\n```\n"
        meta = image_meta.get(img_rel_path, {})
        caption = meta.get("caption", "")
        footnote = meta.get("footnote", "")
        parts = []
        if caption:
            parts.append(f"图片标题：{caption}")
        if footnote:
            parts.append(f"图片脚注：{footnote}")
        if parts:
            return f"\n\n[{'；'.join(parts)}]\n\n"
        return f"\n\n[图片：{img_rel_path}]\n\n"

    return img_re.sub(_replace_match, md_text)


def _parse_images_to_docs(content_list: list, file_path: str, md_dir: Path) -> list[Document]:
    """遍历 content_list 中的 image 条目，生成图片文字描述并返回 Document 列表。

    每个图片生成一个独立的 Document，metadata 中标记 content_type="image_description"，
    便于后续检索时区分文本内容和图片描述。
    调用失败时降级使用 MinerU 提取的 caption/footnote。
    """
    docs: list[Document] = []
    for item in content_list:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "image":
            continue
        img_path = item.get("img_path", "")
        if not img_path:
            continue
        full_path = md_dir / img_path
        if not full_path.exists():
            logger.warning("图片文件不存在: %s", full_path)
            continue

        caption = " ".join(item.get("image_caption", []) or [])
        footnote = " ".join(item.get("image_footnote", []) or [])

        try:
            desc = _describe_image(str(full_path), caption, footnote)
            if desc:
                docs.append(Document(
                    page_content=desc,
                    metadata={
                        "source": file_path,
                        "page": item.get("page_idx", 0) + 1,
                        "parser": "mineru",
                        "image_path": img_path,
                        "content_type": "image_description",
                    },
                ))
                logger.info("图片描述生成成功: %s", img_path)
                continue
        except Exception as e:
            logger.warning("图片描述失败 %s: %s", img_path, e)

        # 降级：使用 caption/footnote
        fallback_parts = []
        if caption:
            fallback_parts.append(f"图片标题：{caption}")
        if footnote:
            fallback_parts.append(f"图片脚注：{footnote}")
        if fallback_parts:
            docs.append(Document(
                page_content="\n".join(fallback_parts),
                metadata={
                    "source": file_path,
                    "page": item.get("page_idx", 0) + 1,
                    "parser": "mineru",
                    "image_path": img_path,
                    "content_type": "image_description",
                },
            ))

    return docs


def _process_api_images(md_text: str, markdown_url: str) -> str:
    """下载 MinerU API 返回的 markdown 中的图片，替换为多模态 LLM 的文字描述。

    markdown_url 用于解析相对路径的图片 URL。
    下载失败时保留原始图片引用，不阻塞整体流程。
    """
    import requests
    from urllib.parse import urljoin

    # 构建图片 URL 的 base（用于解析相对路径）
    base_url = markdown_url.rsplit("/", 1)[0] + "/" if markdown_url else ""

    def _download_and_describe(m: re.Match) -> str:
        img_url = m.group(1)
        # 解析为绝对 URL
        if not img_url.startswith(("http://", "https://")):
            img_url = urljoin(base_url, img_url)

        try:
            img_resp = requests.get(img_url, timeout=30)
            img_resp.raise_for_status()
        except Exception as e:
            logger.warning("图片下载失败 %s: %s", img_url, e)
            return m.group(0)  # 保留原始引用

        # 写入临时文件并调用 _describe_image
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp.write(img_resp.content)
            tmp_path = tmp.name

        try:
            desc = _describe_image(tmp_path)
            if desc:
                return f"\n\n[图片描述：{desc}]\n\n"
        except Exception as e:
            logger.warning("图片描述失败 %s: %s", img_url, e)
        finally:
            try:
                Path(tmp_path).unlink()
            except OSError:
                pass

        return m.group(0)  # 降级：保留原始引用

    return re.sub(r'!\[.*?\]\(([^)]+)\)', _download_and_describe, md_text)


# 缓存 _load_pdf 结果，避免同一次上传中 add_file 和 export_chunks 重复解析
_pdf_load_cache: dict[str, list[Document]] = {}


def _load_pdf_cached(file_path: str) -> list[Document]:
    """带缓存的 PDF 加载，同一路径在会话内只解析一次。"""
    if file_path not in _pdf_load_cache:
        _pdf_load_cache[file_path] = _load_pdf_uncached(file_path)
    return _pdf_load_cache[file_path]


def _load_pdf_uncached(file_path: str) -> list[Document]:
    """加载 PDF：本地 mineru-api → 本地 Gradio → 云端 → CLI，失败降级 pypdf"""
    if settings.MINERU_ENABLED:
        if settings.MINERU_LOCAL_API_URL:
            try:
                return _load_pdf_mineru_local_api(file_path)
            except Exception as e:
                logger.warning("MinerU 本地 API 解析失败，尝试其他方式: %s", e)
        if settings.MINERU_GRADIO_URL:
            try:
                return _load_pdf_mineru_gradio(file_path)
            except Exception as e:
                logger.warning("MinerU 本地 Gradio 解析失败，尝试云端: %s", e)
        if settings.MINERU_API_BASE:
            try:
                return _load_pdf_mineru_api(file_path)
            except Exception as e:
                logger.warning("MinerU 云端 API 解析失败，尝试 CLI: %s", e)
        try:
            return _load_pdf_mineru(file_path)
        except Exception as e:
            logger.warning("MinerU 解析失败，降级到 pypdf: %s", e)
    return _load_pdf_pypdf(file_path)


def _mineru_api_lang() -> str:
    """mineru-api / CLI 语言码：zh 映射为 ch。"""
    lang = (settings.MINERU_LANG or "ch").strip()
    return "ch" if lang == "zh" else lang


def _mineru_local_file_parse_data() -> dict:
    """构建本地 mineru-api /file_parse 表单字段。"""
    data = {
        "return_md": "true",
        "return_images": "true",
        "backend": settings.MINERU_BACKEND,
    }
    # lang_list 仅 pipeline 后端需要；vlm-engine 传 zh 会 400
    if settings.MINERU_BACKEND == "pipeline":
        data["lang_list"] = _mineru_api_lang()
    return data


def _load_pdf_mineru_local_api(file_path: str) -> list[Document]:
    """通过自建 mineru-api (POST /file_parse) 解析 PDF（对齐云端 vlm + 图片后处理）。"""
    import base64
    import tempfile
    import requests

    api_base = settings.MINERU_LOCAL_API_URL.rstrip("/")
    file_name = Path(file_path).name
    file_size = Path(file_path).stat().st_size

    logger.info(
        "MinerU 本地 API 开始解析: %s (%.1f MB) -> %s backend=%s",
        file_name, file_size / 1024 / 1024, api_base, settings.MINERU_BACKEND,
    )

    with open(file_path, "rb") as f:
        files = [("files", (file_name, f, "application/pdf"))]
        data = _mineru_local_file_parse_data()
        resp = requests.post(
            f"{api_base}/file_parse",
            files=files,
            data=data,
            timeout=settings.MINERU_TIMEOUT,
        )

    if resp.status_code != 200:
        raise RuntimeError(
            f"本地 mineru-api 失败: HTTP {resp.status_code} {resp.text[:300]}"
        )

    payload = resp.json()
    results = payload.get("results") or {}
    if not results:
        raise RuntimeError(f"本地 mineru-api 无 results: {str(payload)[:300]}")

    first = next(iter(results.values()))
    markdown_text = first.get("md_content") or first.get("md") or ""
    if not markdown_text:
        raise RuntimeError("本地 mineru-api 未返回 md_content")

    _debug_dir = Path(settings.UPLOAD_DIR).parent / "debug_mineru_output"
    _debug_dir.mkdir(exist_ok=True)
    _debug_stem = Path(file_path).stem
    (_debug_dir / f"{_debug_stem}_01_raw.md").write_text(markdown_text, encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="mineru_local_") as tmpdir:
        md_dir = Path(tmpdir)
        images_dir = md_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        for img_name, img_data in (first.get("images") or {}).items():
            raw = img_data
            if isinstance(raw, str) and "," in raw and raw.startswith("data:"):
                raw = raw.split(",", 1)[1]
            try:
                safe_name = Path(str(img_name)).name
                (images_dir / safe_name).write_bytes(base64.b64decode(raw))
            except Exception as e:
                logger.warning("写入 MinerU 图片失败 %s: %s", img_name, e)

        processed_md = _process_markdown_images(markdown_text, md_dir=md_dir)
        (_debug_dir / f"{_debug_stem}_02_processed.md").write_text(
            processed_md, encoding="utf-8"
        )
        cleaned = clean_text(processed_md)
        (_debug_dir / f"{_debug_stem}_03_cleaned.md").write_text(cleaned, encoding="utf-8")

    docs = [Document(
        page_content=cleaned,
        metadata={"source": file_path, "parser": "mineru_local_api"},
    )]
    logger.info(
        "MinerU 本地 API 解析完成: %s → markdown %d chars",
        file_name, len(cleaned),
    )
    return docs


# Gradio 的 language 参数是长标签（不是 `ch`），取自官方 Gradio 服务的下拉选项。
_GRADIO_LANG_LABELS = {
    "ch": "ch (Chinese, English, Japanese, Chinese Traditional, Latin)",
    "ch_server": "ch_server (Chinese, English, Japanese, Chinese Traditional, Latin)",
    "korean": "korean (Korean, English)",
    "ta": "ta (Tamil, English)",
    "te": "te (Telugu, English)",
    "ka": "ka (Kannada)",
    "th": "th (Thai, English)",
    "el": "el (Greek, English)",
    "arabic": "arabic (Arabic, Persian, Uyghur, Urdu, Pashto, Kurdish, Sindhi, Balochi, English)",
    "east_slavic": "east_slavic (Russian, Belarusian, Ukrainian, English)",
    "cyrillic": (
        "cyrillic (Russian, Belarusian, Ukrainian, Serbian (Cyrillic), Bulgarian, Mongolian, "
        "Abkhazian, Adyghe, Kabardian, Avar, Dargin, Ingush, Chechen, Lak, Lezgin, Tabasaran, "
        "Kazakh, Kyrgyz, Tajik, Macedonian, Tatar, Chuvash, Bashkir, Malian, Moldovan, Udmurt, "
        "Komi, Ossetian, Buryat, Kalmyk, Tuvan, Sakha, Karakalpak, English)"
    ),
    "devanagari": (
        "devanagari (Hindi, Marathi, Nepali, Bihari, Maithili, Angika, Bhojpuri, Magahi, "
        "Santali, Newari, Konkani, Sanskrit, Haryanvi, English)"
    ),
}

# 同步版计数信号量（DistributedSemaphore 是 redis.asyncio，而 loader 是同步函数）。
_SLOT_ACQUIRE_LUA = """
local cur = redis.call('GET', KEYS[1]) or 0
if tonumber(cur) < tonumber(ARGV[1]) then
  redis.call('INCR', KEYS[1])
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
  return 1
end
return 0
"""


def _mineru_gradio_lang() -> str:
    """MINERU_LANG（ch / zh / 长标签）→ Gradio 的 language 长标签。"""
    raw = (settings.MINERU_LANG or "ch").strip()
    if raw == "zh":
        raw = "ch"
    if raw in _GRADIO_LANG_LABELS:
        return _GRADIO_LANG_LABELS[raw]
    if "(" in raw:  # 已是长标签，原样透传
        return raw
    return _GRADIO_LANG_LABELS["ch"]


@contextmanager
def _mineru_gradio_slot():
    """跨进程并发闸（Redis 计数），Redis 不可用时 fail-open 直接放行。

    实测 Gradio 服务端约只支持 3 路并行，4 路起排队；生产 `--workers 4`
    下进程内信号量会变成 4×3，故必须走 Redis。租约 TTL 让被 kill 的 worker
    漏掉的槽位自愈。
    """
    import time

    limit = int(settings.MINERU_GRADIO_CONCURRENCY or 0)
    if limit <= 0:
        yield
        return
    try:
        from config.redis_conn import redis_manager

        client = redis_manager.client
        key = redis_manager.key("mineru:gradio:slots")
        acquire = client.register_script(_SLOT_ACQUIRE_LUA)
        ttl = max(120, int(settings.MINERU_GRADIO_TIMEOUT or 300) + 60)
    except Exception as e:
        logger.warning("MinerU Gradio 并发闸不可用（fail-open）: %s", e)
        yield
        return

    held = False
    try:
        while True:
            try:
                if acquire(keys=[key], args=[limit, ttl]) == 1:
                    held = True
                    break
            except Exception as e:
                logger.warning("MinerU Gradio 槽位获取失败（fail-open）: %s", e)
                break
            time.sleep(0.2)
        yield
    finally:
        if held:
            try:
                client.decr(key)
            except Exception as e:
                logger.warning("MinerU Gradio 槽位释放失败（待 TTL 自愈）: %s", e)


def _payload_blocks(raw) -> list[dict]:
  """从 Gradio 返回的 content_list 元素取文字块坐标。

  服务端把 content_list 直接放在 complete 事件的返回值里（第 5 个元素），
  不用再下结果 zip：那个 zip 里同名的 content_list.json 只有 1.4KB，其余
  全是原文件和版面 PDF 的副本，一份要白下 100KB 以上。

  坐标是 0~1000 的归一化值，`page` 从 0 开始。只保留文字块，正文截到 60 字：
  调用方只用它定位短标签行，用不上整段条款。
  """
  import json

  if not isinstance(raw, str) or not raw.strip():
    return []
  try:
    items = json.loads(raw)
  except Exception:
    return []
  blocks = []
  for item in items or []:
    text = str(item.get('text') or '').strip()
    bbox = item.get('bbox')
    if not text or not isinstance(bbox, list) or len(bbox) != 4:
      continue
    blocks.append({'page': int(item.get('page_idx') or 0),
                   'bbox': [float(v) for v in bbox], 'text': text[:60]})
  return blocks


def _load_pdf_mineru_gradio(
    file_path: str,
    *,
    is_ocr: bool | None = None,
    describe_images: bool = True,
    layout_out: dict | None = None,
) -> list[Document]:
    """通过现场自建的 MinerU Gradio 服务解析 PDF（raw REST，不引 gradio_client）。

    流程：upload → FileData → call/convert_to_markdown_stream → SSE complete →
    取 md_text（**不用 content_list**：其中表格字段是 table_body，现有解析器读
    text 会丢表）。md 含图片引用时再下结果 zip 解出 images/，复用
    `_process_markdown_images`。失败抛异常，由调用方继续降级。

    传 `describe_images=False` 时不为每张图调视觉模型生成描述，图片引用只留
    `[图片N]` 标记、Mermaid 包装去掉：附件检查只需要知道签署栏有没有内容，
    手写签名被切成图也算填了，用不上图片描述，也省掉每张图一次模型请求。

    传 `layout_out`（空 dict）时把返回里每个文字块的 `{page, bbox, text}` 填进
    `layout_out['blocks']`：调用方据此定位某一行在页面上的位置（附件检查按签署
    标签坐标裁剪截图，省图像 token）。坐标随 markdown 一起返回，不用下 zip。
    """
    import io
    import time
    import zipfile
    import requests

    base = settings.MINERU_GRADIO_URL.rstrip("/")
    if not base:
        raise RuntimeError("MINERU_GRADIO_URL 未配置")
    file_name = Path(file_path).name
    file_size = Path(file_path).stat().st_size
    backend = settings.MINERU_GRADIO_BACKEND or "vlm-engine"
    timeout = int(settings.MINERU_GRADIO_TIMEOUT or 300)

    logger.info(
        "MinerU Gradio 开始解析: %s (%.1f MB) -> %s backend=%s is_ocr=%s",
        file_name, file_size / 1024 / 1024, base, backend, is_ocr,
    )

    with _mineru_gradio_slot(), requests.Session() as session:
        with open(file_path, "rb") as fh:
            up = session.post(
                f"{base}/gradio_api/upload",
                files=[("files", (file_name, fh, "application/pdf"))],
                timeout=120,
            )
        if up.status_code != 200:
            raise RuntimeError(f"Gradio 上传失败: HTTP {up.status_code} {up.text[:200]}")
        server_paths = up.json()
        if not server_paths:
            raise RuntimeError("Gradio 上传未返回服务器路径")

        file_data = {
            "path": server_paths[0],
            "orig_name": file_name,
            "meta": {"_type": "gradio.FileData"},
            "_type": "gradio.FileData",
        }
        body = {"data": [
            file_data, 1000, bool(is_ocr), True, True, True, "medium",
            _mineru_gradio_lang(), backend, "http://localhost:30000",
        ]}
        started = session.post(
            f"{base}/gradio_api/call/convert_to_markdown_stream",
            json=body, timeout=60,
        )
        if started.status_code != 200:
            raise RuntimeError(
                f"Gradio 调用失败: HTTP {started.status_code} {started.text[:200]}"
            )
        event_id = started.json().get("event_id")
        if not event_id:
            raise RuntimeError("Gradio 未返回 event_id")

        deadline = time.monotonic() + timeout
        event, data, complete, error = "", [], None, None
        with session.get(
            f"{base}/gradio_api/call/convert_to_markdown_stream/{event_id}",
            headers={"Accept": "text/event-stream"},
            stream=True,
            timeout=(15, timeout),
        ) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"Gradio SSE 失败: HTTP {resp.status_code}")
            for raw in resp.iter_lines(decode_unicode=True):
                if time.monotonic() > deadline:
                    raise RuntimeError(f"Gradio 解析超时 ({timeout}s)")
                if raw is None:
                    continue
                if raw == "":
                    if event == "complete" and complete is None:
                        complete = "\n".join(data)
                    elif event == "error" and error is None:
                        error = "\n".join(data)
                    event, data = "", []
                    if complete is not None or error is not None:
                        break
                    continue
                if raw.startswith("event:"):
                    event = raw[6:].strip()
                elif raw.startswith("data:"):
                    data.append(raw[5:].lstrip())
        if complete is None and event == "complete":
            complete = "\n".join(data)
        if complete is None:
            raise RuntimeError(f"Gradio 未返回 complete 事件: {(error or '无错误信息')[:300]}")

        payload = json.loads(complete)
        md_text = payload[3] if len(payload) > 3 else ""
        zip_info = payload[1] if len(payload) > 1 else None
        if not md_text:
            raise RuntimeError("Gradio 返回的 md_text 为空")
        if layout_out is not None:
            layout_out["blocks"] = _payload_blocks(
                payload[4] if len(payload) > 4 else "")

        with tempfile.TemporaryDirectory(prefix="mineru_gradio_") as tmpdir:
            md_dir = Path(tmpdir)
            # 只有要生成图片描述时才需要 images/，这时才下结果 zip
            need_zip = describe_images and bool(
                re.search(r"!\[.*?\]\(images/", md_text))
            zip_url = ""
            if need_zip:
                if isinstance(zip_info, dict):
                    zip_url = zip_info.get("url") or ""
                if not zip_url:
                    raise RuntimeError("Gradio markdown 含图片但未返回结果 zip")
                zr = session.get(zip_url, timeout=180)
                zr.raise_for_status()
                with zipfile.ZipFile(io.BytesIO(zr.content)) as zf:
                    zf.extractall(md_dir)

            _debug_dir = Path(settings.UPLOAD_DIR).parent / "debug_mineru_output"
            _debug_dir.mkdir(exist_ok=True)
            _debug_stem = Path(file_path).stem
            (_debug_dir / f"{_debug_stem}_01_raw.md").write_text(md_text, encoding="utf-8")

            if describe_images:
                processed_md = _process_markdown_images(md_text, md_dir=md_dir)
            else:
                # 不生成图片描述：图片位置留带序号的 [图片N] 标记。签署栏里的手写
                # 签名会被 MinerU 切成图，这个标记代表「该栏有内容」，判空时按已填
                # 处理；带序号是为了不被 clean_text 的短行过滤和重复行去重丢掉。
                processed_md = re.sub(r"<details>.*?</details>", "", md_text, flags=re.S)
                seq = iter(range(1, 1000))
                processed_md = re.sub(
                    r"!\[[^\]]*\]\(images/[^)]+\)",
                    lambda _m: f"[图片{next(seq)}]", processed_md)
            (_debug_dir / f"{_debug_stem}_02_processed.md").write_text(
                processed_md, encoding="utf-8"
            )
            cleaned = clean_text(processed_md)
            (_debug_dir / f"{_debug_stem}_03_cleaned.md").write_text(
                cleaned, encoding="utf-8"
            )

    docs = [Document(
        page_content=cleaned,
        metadata={"source": file_path, "parser": "mineru_gradio"},
    )]
    logger.info(
        "MinerU Gradio 解析完成: %s → markdown %d chars", file_name, len(cleaned),
    )
    return docs


def _load_pdf_mineru_api(
    file_path: str,
    *,
    is_ocr: bool | None = None,
    language: str | None = None,
) -> list[Document]:
    """通过 MinerU v4 API 解析 PDF（无需本地 CLI）。

    流程：
      1. POST /api/v4/file-urls/batch → 获取 batch_id + 上传 URL
      2. PUT 本地文件到 OSS
      3. 轮询 GET /api/v4/extract-results/batch/{batch_id} 直到 done
      4. 下载 full_zip_url → 解压 → 解析 content_list + images/

    要求：MINERU_API_BASE 和 MINERU_API_TOKEN 均需在 .env 中配置。

    `is_ocr` / `language` 只在**非 None** 时写进 batch 请求体 —— 不传即保持既往
    行为逐字不变（RAG 摄入路径不受影响）。扫描件（如演练记录 PDF）需显式开 OCR：
    `is_ocr=True, language='ch'`（仅对 pipeline / vlm 模型有效）。
    """
    import requests
    import time
    import zipfile
    import io

    api_base = settings.MINERU_API_BASE.rstrip("/")
    token = settings.MINERU_API_TOKEN
    if not token:
        raise RuntimeError("MINERU_API_TOKEN 未配置")
    file_name = Path(file_path).name
    file_size = Path(file_path).stat().st_size
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    logger.info(
        "MinerU v4 API 开始解析: %s (%.1f MB)", file_name, file_size / 1024 / 1024,
    )

    # —— Step 1: 申请上传 URL ——
    batch_payload = {
        "files": [{"name": file_name}],
        "model_version": "vlm",
        "return_images": "true",
        "image_extract": "true",
        "no_cache": "true",
    }
    if is_ocr is not None:
        batch_payload["is_ocr"] = is_ocr
    if language is not None:
        batch_payload["language"] = language
    batch_resp = requests.post(
        f"{api_base}/api/v4/file-urls/batch",
        json=batch_payload,
        headers=headers,
        timeout=30,
    )
    batch_resp.raise_for_status()
    batch_data = batch_resp.json()
    logger.info("MinerU v4 batch 响应: %s", json.dumps(batch_data, ensure_ascii=False)[:500])
    if batch_data.get("code") != 0:
        raise RuntimeError(f"v4 申请上传失败: {batch_data.get('msg')}")

    batch_id = batch_data["data"]["batch_id"]
    file_urls = batch_data["data"]["file_urls"]

    # —— Step 2: 上传本地文件 ——
    with open(file_path, "rb") as f:
        upload_resp = requests.put(file_urls[0], data=f, timeout=120)
    if upload_resp.status_code != 200:
        raise RuntimeError(f"v4 文件上传失败: HTTP {upload_resp.status_code}")
    logger.info("MinerU v4: 文件上传完成")

    # —— Step 3: 轮询结果 ——
    poll_interval = settings.MINERU_API_POLL_INTERVAL
    max_poll = settings.MINERU_API_MAX_POLL
    zip_url = None

    for attempt in range(max_poll):
        time.sleep(poll_interval)
        result_resp = requests.get(
            f"{api_base}/api/v4/extract-results/batch/{batch_id}",
            headers=headers,
            timeout=30,
        )
        result_resp.raise_for_status()
        result_data = result_resp.json()

        if result_data.get("code") != 0:
            logger.debug("MinerU v4 轮询 %d: code=%s", attempt + 1, result_data.get("code"))
            continue

        extract_results = result_data.get("data", {}).get("extract_result", [])
        if not extract_results:
            continue

        item = extract_results[0]
        state = item.get("state", "")

        if state == "done":
            zip_url = item.get("full_zip_url")
            if zip_url:
                logger.info("MinerU v4 解析完成: %ds", (attempt + 1) * poll_interval)
                break
            else:
                raise RuntimeError("v4 返回 done 但缺少 full_zip_url")
        elif state == "failed":
            err_msg = item.get("err_msg", "未知错误")
            raise RuntimeError(f"v4 解析失败: {err_msg}")

        logger.debug("MinerU v4 轮询 %d: state=%s", attempt + 1, state)

    if not zip_url:
        raise RuntimeError(f"MinerU v4 轮询超时 ({max_poll * poll_interval}s)")

    # —— Step 4: 下载并解压结果 ——
    logger.info("MinerU v4 下载结果: %s", zip_url[:100])
    zip_resp = requests.get(zip_url, timeout=120)
    zip_resp.raise_for_status()

    pdf_stem = Path(file_path).stem

    with tempfile.TemporaryDirectory(prefix="mineru_v4_") as tmpdir:
        md_dir = Path(tmpdir) / pdf_stem

        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            zf.extractall(md_dir)

        # 定位 .md 文件
        md_files = list(md_dir.rglob("*.md"))
        if not md_files:
            raise RuntimeError("v4 ZIP 中未找到 .md 文件")
        markdown_text = md_files[0].read_text(encoding="utf-8")

        # DEBUG: 保存 MinerU 原始输出
        _debug_dir = Path(settings.UPLOAD_DIR).parent / 'debug_mineru_output'
        _debug_dir.mkdir(exist_ok=True)
        _debug_stem = Path(file_path).stem
        (_debug_dir / f'{_debug_stem}_01_raw.md').write_text(markdown_text, encoding='utf-8')

        # 处理图片：Mermaid 优先，否则 VLM 描述
        processed_md = _process_markdown_images(markdown_text, md_dir=md_dir)
        (_debug_dir / f'{_debug_stem}_02_processed.md').write_text(processed_md, encoding='utf-8')

        cleaned = clean_text(processed_md)
        (_debug_dir / f'{_debug_stem}_03_cleaned.md').write_text(cleaned, encoding='utf-8')
        docs = [Document(
            page_content=cleaned,
            metadata={"source": file_path, "parser": "mineru_api_v4"},
        )]

        logger.info(
            "MinerU v4 解析完成: %s → markdown %d chars",
            file_name,
            len(cleaned),
        )
        return docs


def _load_pdf(file_path: str) -> list[Document]:
    """向后兼容别名，实际走缓存版本。"""
    return _load_pdf_cached(file_path)


def _find_mineru_bin() -> str:
    """查找 mineru CLI 可执行文件路径。"""
    import shutil
    import sys
    # 优先 PATH
    found = shutil.which("mineru")
    if found:
        return found
    # 当前 Python 同目录下（conda env 场景）
    bin_dir = Path(sys.executable).parent
    candidate = bin_dir / "mineru"
    if candidate.exists():
        return str(candidate)
    return "mineru"  # 降级


def _load_pdf_mineru(file_path: str) -> list[Document]:
    """
    使用 MinerU 将 PDF 转为 Markdown，再解析为 Document 列表。

    通过 subprocess 调用 mineru CLI：
        mineru -p file.pdf -o tmpdir -b pipeline
    然后读取生成的 .md 和 content_list.json，按页转换为 Document。
    """
    with tempfile.TemporaryDirectory(prefix="mineru_") as tmpdir:
        # 优先使用 PATH 中的 mineru，找不到则用当前 Python 同目录下的
        mineru_bin = _find_mineru_bin()
        cmd = [
            mineru_bin,
            "-p", file_path,
            "-o", tmpdir,
            "-b", settings.MINERU_BACKEND,
            "-l", _mineru_api_lang(),
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=settings.MINERU_TIMEOUT,
        )
        if result.returncode != 0:
            raise RuntimeError(f"MinerU 解析失败 (exit={result.returncode}): {result.stderr}")

        # 定位生成的 .md 文件
        pdf_stem = Path(file_path).stem
        md_path = Path(tmpdir) / pdf_stem / f"{pdf_stem}.md"
        if not md_path.exists():
            # 3.x 版本可能直接放在 tmpdir 下，或者文件名不同
            candidates = list(Path(tmpdir).rglob("*.md"))
            if not candidates:
                raise RuntimeError("MinerU 未生成 markdown 输出")
            md_path = candidates[0]

        markdown_text = md_path.read_text(encoding="utf-8")

        # DEBUG: 保存 MinerU CLI 原始输出
        _debug_dir = Path(settings.UPLOAD_DIR).parent / 'debug_mineru_output'
        _debug_dir.mkdir(exist_ok=True)
        _debug_stem = Path(file_path).stem
        (_debug_dir / f'{_debug_stem}_01_raw.md').write_text(markdown_text, encoding='utf-8')

        # 处理图片：Mermaid 优先，否则 VLM 描述
        processed_md = _process_markdown_images(markdown_text, md_dir=md_path.parent)
        (_debug_dir / f'{_debug_stem}_02_processed.md').write_text(processed_md, encoding='utf-8')

        cleaned = clean_text(processed_md)
        (_debug_dir / f'{_debug_stem}_03_cleaned.md').write_text(cleaned, encoding='utf-8')

        docs = [Document(
            page_content=cleaned,
            metadata={"source": file_path, "parser": "mineru"},
        )]

        logger.info(
            "MinerU CLI 解析完成: %s → markdown %d chars",
            Path(file_path).name,
            len(cleaned),
        )
        return docs


def _parse_content_list_to_docs(content_list: list, file_path: str, md_dir: Path | None = None) -> list[Document]:
    """将 MinerU 的 content_list 按页分组为 Document 列表。

    content_list 中每个元素包含:
      - type: "text" | "table" | "image" | "equation" 等
      - text: 文本内容（表格/公式保留 markdown 格式）
      - img_path / image_caption / image_footnote: 图片相关字段
      - page_idx: 页码

    图片描述会被内联到同页文本中，确保标题和对应的流程图不会被切碎到不同 chunk。
    """
    pages: dict[int, list[str]] = defaultdict(list)
    for item in content_list:
        if not isinstance(item, dict):
            continue
        page = item.get("page_idx", 0)
        item_type = item.get("type", "")

        if item_type == "image" and md_dir:
            img_path = item.get("img_path", "")
            if img_path:
                full_path = md_dir / img_path
                if full_path.exists():
                    caption = " ".join(item.get("image_caption", []) or [])
                    footnote = " ".join(item.get("image_footnote", []) or [])
                    try:
                        desc = _describe_image(str(full_path), caption, footnote)
                        if desc:
                            pages[page].append(f"[图片描述] {desc}")
                            continue
                    except Exception as e:
                        logger.warning("图片描述失败 %s: %s", img_path, e)
                    # 降级：caption/footnote
                    fallback = []
                    if caption:
                        fallback.append(f"图片标题：{caption}")
                    if footnote:
                        fallback.append(f"图片脚注：{footnote}")
                    if fallback:
                        pages[page].append("[图片] " + "；".join(fallback))
                else:
                    logger.warning("图片文件不存在: %s", full_path)
        else:
            text = (item.get("text") or "").strip()
            if text:
                pages[page].append(text)

    docs: list[Document] = []
    for page_idx in sorted(pages.keys()):
        page_text = "\n\n".join(pages[page_idx])
        cleaned = clean_text(page_text)
        if cleaned:
            docs.append(Document(
                page_content=cleaned,
                metadata={
                    "source": file_path,
                    "page": page_idx + 1,
                    "parser": "mineru",
                },
            ))
    return docs


def _load_pdf_pypdf(file_path: str) -> list[Document]:
    """加载 PDF 文件（pypdf 降级方案）"""
    reader = PdfReader(file_path)
    docs = []
    for page_num, page in enumerate(reader.pages):
        text = page.extract_text()
        if text:
            text = clean_text(text)
            if text:
                docs.append(Document(
                    page_content=text,
                    metadata={
                        "source": file_path,
                        "page": page_num + 1,
                    },
                ))
    return docs


def _load_docx(file_path: str) -> list[Document]:
    """加载 Word 文档（优化版本）"""
    text = process(file_path)
    text = clean_text(text)
    if not text:
        return []
    return [Document(page_content=text, metadata={"source": file_path})]


def _load_excel(file_path: str) -> list[Document]:
    """加载 Excel 文件（支持多 sheet，合并单元格处理）"""
    # 使用 openpyxl 加载 .xlsx 文件
    if file_path.lower().endswith('.xlsx'):
        return _load_excel_xlsx(file_path)
    # 使用 pandas 加载 .xls 文件
    else:
        return _load_excel_xls(file_path)


def _load_csv(file_path: str) -> list[Document]:
    """加载 CSV 文件"""
    df = pd.read_csv(file_path)
    text = df.to_string(index=False)
    return [Document(page_content=text, metadata={"source": file_path})]


def _load_txt(file_path: str) -> list[Document]:
    """加载文本文件（优化版本）"""
    with open(file_path, "r", encoding="utf-8") as f:
        text = f.read()
    text = clean_text(text)
    if not text:
        return []
    return [Document(page_content=text, metadata={"source": file_path})]


def _load_md(file_path: str) -> list[Document]:
    """加载 Markdown 文件（优化版本）"""
    with open(file_path, "r", encoding="utf-8") as f:
        text = f.read()
    text = clean_text(text)
    if not text:
        return []
    return [Document(page_content=text, metadata={"source": file_path})]


# 声明/页脚类重复句：整行主要是该内容时只保留一次，减少向量库噪音
_BOILERPLATE_PREFIX = "本文中的所有信息均为润泽科技数据中心内部公开信息"


def _is_boilerplate_line(line: str) -> bool:
    """判断是否为声明类页脚（可扩展更多关键词）"""
    s = line.strip()
    if not s or len(s) < 10:
        return False
    return _BOILERPLATE_PREFIX in s or s.startswith("本文中的所有信息")


def _dedupe_boilerplate_in_line(line: str) -> str:
    """若一行内声明段出现多次，只保留一段（用于多列同内容拼成一行时）"""
    s = line.strip()
    if not s or _BOILERPLATE_PREFIX not in s:
        return line
    if s.count(_BOILERPLATE_PREFIX) <= 1:
        return line
    # 取第一段完整句（从「本文」到第一个句号）
    start = s.find(_BOILERPLATE_PREFIX)
    if start == -1:
        return line
    end = s.find("。", start)
    if end == -1:
        end = len(s)
    else:
        end += 1
    return s[start:end]


def _cell_value(val) -> str:
    """将单元格值转为字符串，None/NaN 为空串"""
    if val is None:
        return ""
    if hasattr(val, "__iter__") and not isinstance(val, (str, bytes)):
        try:
            return " ".join(str(x) for x in val if x is not None)
        except Exception:
            pass
    s = str(val).strip()
    return s if s and s.lower() != "nan" else ""


# 单文件入库时限。同步任务在进线程前写入，线程内只读这份拷贝。
ingest_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "ingest_deadline", default=None,
)
# 超过这个格子数的合并区域不逐格展开，只保留左上角已有的值。
_XLSX_MERGE_EXPAND_LIMIT = 5000


def raise_if_ingest_expired() -> None:
    """调用方设了入库时限且已到点时抛 TimeoutError。未设时限则什么都不做。"""
    deadline = ingest_deadline.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("入库超时")


def _stream_sheet_values(ws) -> dict[tuple[int, int], object]:
    """按表格 XML 里真正写过的格子收集。

    普通 ``load_workbook`` 会把合并区域逐格填进内存，十万行的合并就能撑出几百万个格子。
    这里直接走解析器，小块合并再补左上角的值，超过上限的合并不展开。
    """
    from openpyxl.utils import range_boundaries
    from openpyxl.worksheet._reader import WorkSheetParser

    values: dict[tuple[int, int], object] = {}
    with ws._get_source() as src:
        parser = WorkSheetParser(
            src,
            ws._shared_strings,
            data_only=ws.parent.data_only,
            epoch=ws.parent.epoch,
            date_formats=ws.parent._date_formats,
            timedelta_formats=ws.parent._timedelta_formats,
        )
        for _row_idx, cells in parser.parse():
            raise_if_ingest_expired()
            for cell in cells:
                if cell.get("value") is None:
                    continue
                values[(cell["row"], cell["column"])] = cell["value"]
        merges = parser.merged_cells
    skipped = 0
    if merges is not None:
        for cr in merges.mergeCell:
            min_col, min_row, max_col, max_row = range_boundaries(cr.ref)
            if (max_row - min_row + 1) * (max_col - min_col + 1) > _XLSX_MERGE_EXPAND_LIMIT:
                skipped += 1
                continue
            top_left = values.get((min_row, min_col))
            if _cell_value(top_left) == "":
                continue
            for r in range(min_row, max_row + 1):
                for c in range(min_col, max_col + 1):
                    values.setdefault((r, c), top_left)
    if skipped:
        logger.warning(
            "[Loader] 工作表 %s 有 %d 处合并区域超过 %d 格，只保留左上角",
            ws.title, skipped, _XLSX_MERGE_EXPAND_LIMIT,
        )
    return values


def _xlsx_row_lines(values: dict[tuple[int, int], object]) -> list[str]:
    """按行拼文本。连续相同的格子只留一个，空行丢掉。"""
    by_row: dict[int, list[tuple[int, str]]] = {}
    for (r, c), val in values.items():
        text = _cell_value(val)
        if not text:
            continue
        by_row.setdefault(r, []).append((c, text))
    lines: list[str] = []
    boilerplate_seen = False
    for r in sorted(by_row):
        raise_if_ingest_expired()
        deduped: list[str] = []
        for _, text in sorted(by_row[r]):
            if deduped and deduped[-1] == text:
                continue
            deduped.append(text)
        row_text = _dedupe_boilerplate_in_line(" ".join(deduped)).strip()
        if not row_text:
            continue
        if lines and lines[-1] == row_text:
            continue
        if _is_boilerplate_line(row_text):
            if boilerplate_seen:
                continue
            boilerplate_seen = True
        lines.append(row_text)
    return lines


def _load_excel_xlsx(file_path: str) -> list[Document]:
    """
    使用 openpyxl 加载 .xlsx：支持多 sheet，小块合并单元格展开后按行拼成文本。
    只读实际写过的格子，不按 max_row × max_column 扫整张表。
    每 sheet 产出完整的一个 Document，保留原始行顺序，不按 section_type 拆散。
    """
    try:
        return _load_excel_xlsx_openpyxl(file_path)
    except TimeoutError:
        raise
    except Exception:
        # 如果 openpyxl 加载失败，回退到 pandas
        return _load_excel_xls(file_path)


def _load_excel_xlsx_openpyxl(file_path: str) -> list[Document]:
    from openpyxl import load_workbook

    doc_meta = extract_doc_metadata(file_path)
    wb = load_workbook(file_path, read_only=True, data_only=True)
    docs: list[Document] = []
    _SKIP_SHEETS = {"封面", "版本控制"}
    try:
        for sheet_name in wb.sheetnames:
            if sheet_name in _SKIP_SHEETS:
                continue
            raise_if_ingest_expired()
            ws = wb[sheet_name]
            rows_text = _xlsx_row_lines(_stream_sheet_values(ws))
            full_text = "\n".join(rows_text).strip()
            if not full_text:
                continue
            if len(full_text) < 30 and "|" not in full_text:
                continue
            metadata = {
                "sheet": sheet_name,
                "source": file_path,
            }
            metadata.update(doc_meta)
            docs.append(Document(page_content=full_text, metadata=metadata))
    finally:
        if getattr(wb, "close", None):
            wb.close()

    if docs and doc_meta:
        logger.info(
            "[Loader] 加载 %s: doc_type=%s subsystem=%s sheets=%d",
            Path(file_path).name,
            doc_meta.get("doc_type", "-"),
            doc_meta.get("subsystem", "-"),
            len(docs),
        )
    return docs


def _load_excel_xls(file_path: str) -> list[Document]:
    """
    .xls 使用 pandas 读取，支持多 sheet；按行拼接，放宽空行过滤。
    """
    dfs = pd.read_excel(file_path, sheet_name=None)
    docs: list[Document] = []
    for sheet_name, df in dfs.items():
        if df.empty:
            continue
        for i, row in df.iterrows():
            parts = [f"{k}: {v}" for k, v in row.items() if pd.notna(v) and _cell_value(v)]
            text = " ".join(parts)
            if not text.strip():
                continue
            docs.append(
                Document(
                    page_content=text,
                    metadata={"sheet": sheet_name, "row": i, "source": file_path},
                )
            )
    return docs