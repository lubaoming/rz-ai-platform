"""
RAG 文件管理 API 端点
"""
import asyncio
import hashlib
import logging
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Query, File, UploadFile, Body, Request
from fastapi.responses import JSONResponse

from config.settings import settings
from config.mongodb_conn import mongodb_manager
from core.rbac import require_permission
from repository.vector_store import milvus_store as store
from repository.vector_store.milvus_store import _safe_group_dir
from service.rag.pipeline.rag_service import rag_service
from service.rag.utils.audit import log_upload, log_delete, log_query
from models.rag.schemas import UploadResponse, DeleteRequest, DeleteResponse
from config.trace_id import get_trace_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["rag"])


_DIR_SEP = ' / '


def _clean_dir_name(name: str) -> str:
    """目录名去掉首尾空白。空串、斜杠都不收，避免把路径切碎。"""
    text = (name or '').replace('\u3000', ' ').strip()
    if not text or '/' in text or '\\' in text:
        return ''
    return text


def _join_dir(parent: str, name: str) -> str:
    parent = (parent or '').strip()
    return f'{parent}{_DIR_SEP}{name}' if parent else name


def _valid_rel_path(path: str) -> bool:
    if not path:
        return True
    parts = path.split(_DIR_SEP)
    return bool(parts) and all(_clean_dir_name(part) == part for part in parts)


def _disk_name(rel_path: str, safe_name: str) -> str:
    """不同目录可以同名。磁盘名带目录哈希，页面仍显示原文件名。根目录保持原名。"""
    if not rel_path:
        return safe_name
    digest = hashlib.sha1(rel_path.encode()).hexdigest()[:10]
    return f'{digest}_{safe_name}'


def _resolve_group_upload_path(group_id: str, filename: str) -> Path:
    safe_name = Path(filename).name
    return (Path(settings.UPLOAD_DIR) / _safe_group_dir(group_id) / safe_name).resolve()


def _resolve_group_embedded_dir(group_id: str) -> Path:
    return (Path(settings.EMBEDDED_DIR) / _safe_group_dir(group_id)).resolve()


def _is_ops_tree(group_id: str) -> bool:
    return (group_id or '').strip() == settings.KB_OPS_TREE_GROUP_ID


@router.post("/upload")
@require_permission("ai:knowledge")
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    group_id: str = Query("default", description="知识库组 ID"),
    rel_path: str = Query("", description="所在目录，空串表示分组根"),
):
    if not file.filename:
        return JSONResponse(status_code=400, content={"ok": False, "msg": "文件名为空"})

    group_id = group_id.strip() or "default"
    if _is_ops_tree(group_id):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "该知识库由系统同步，不能手工上传"})
    user_id = request.state.user_id
    safe_name = Path(file.filename).name
    rel_path = (rel_path or '').strip()
    if not _valid_rel_path(rel_path):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "目录无效"})
    if rel_path:
        group = await mongodb_manager.db.knowledge_groups.find_one(
            {'group_id': group_id}, {'dirs': 1},
        )
        if rel_path not in ((group or {}).get('dirs') or []):
            return JSONResponse(status_code=400, content={"ok": False, "msg": "目录不存在"})
    suffix = Path(safe_name).suffix.lower().lstrip('.')
    supported = [e.strip() for e in settings.SUPPORTED_EXTENSIONS.split(",")]

    if suffix not in supported:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "msg": f"不支持的文件类型 {suffix}，支持: {', '.join(sorted(supported))}",
            },
        )

    filepath = _resolve_group_upload_path(group_id, _disk_name(rel_path, safe_name))
    upload_dir = filepath.parent
    logger.info("[Upload] 开始处理: filename=%s, group_id=%s, user_id=%s", safe_name, group_id, user_id)
    upload_dir.mkdir(parents=True, exist_ok=True)

    is_overwrite = filepath.exists()
    if is_overwrite:
        logger.info("[Upload] 检测到同名文件，将覆盖更新: %s", filepath)

    try:
        content = await file.read()
        filepath.write_bytes(content)
        logger.info("[Upload] 文件保存成功: size=%d bytes", len(content))
    except Exception as e:
        logger.exception("[Upload] 文件保存失败")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "msg": "文件保存失败", "detail": str(e)},
        )

    try:
        count = await asyncio.to_thread(
          rag_service.add_file, str(filepath), group_id=group_id, open_id=user_id)
        logger.info("[Upload] 向量入库成功: group_id=%s, chunks=%d", group_id, count)

        # 写入 MongoDB 文件索引
        try:
          db = mongodb_manager.db
          await db.kb_files.update_one(
            {'group_id': group_id, 'source': str(filepath)},
            {'$set': {
              'group_id': group_id,
              'source': str(filepath),
              'file_name': safe_name,
              'rel_path': rel_path,
              'size': filepath.stat().st_size,
              'chunks': count,
              'uploaded_by': user_id,
              'uploaded_at': datetime.now(),
            }},
            upsert=True,
          )
        except Exception:
          logger.exception("[Upload] kb_files 写入失败，回滚 Milvus")
          try:
            vs = store.get_vector_store(group_id)
            escaped_source = store.VectorStoreManager._escape_expr_value(
              store.FileMetadataExtractor.normalize_path(str(filepath)))
            escaped_group = store.VectorStoreManager._escape_expr_value(group_id)
            vs.client.delete(
              collection_name=vs.collection_name,
              filter=f'source == "{escaped_source}" && group_id == "{escaped_group}"',
            )
          except Exception:
            logger.exception("[Upload] 回滚 Milvus 失败")
          return JSONResponse(
            status_code=500,
            content={"ok": False, "msg": "索引写入失败，请重试"},
          )

        try:
            embedded_dir = _resolve_group_embedded_dir(group_id)
            await asyncio.to_thread(
              rag_service.export_chunks, str(filepath), output_dir=str(embedded_dir))
        except Exception as e:
            logger.exception("[Upload] 切分导出失败")

        log_upload(user_id, group_id, safe_name, count, get_trace_id())
        return UploadResponse(ok=True, name=safe_name, size=filepath.stat().st_size, chunks=count)
    except Exception as e:
        logger.exception("[Upload] 向量入库失败")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "msg": "文件已保存但向量入库失败", "detail": str(e)},
        )


@router.post("/delete")
@require_permission("ai:knowledge")
async def delete_file(
    request: Request,
    body: DeleteRequest = Body(...),
    group_id: str = Query("default", description="知识库组 ID"),
):
    name = (body.name or "").strip()
    if not name:
        return JSONResponse(status_code=400, content={"ok": False, "msg": "文件名为空"})

    group_id = group_id.strip() or "default"
    if _is_ops_tree(group_id):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "该知识库由系统同步，不能手工删除"})
    user_id = request.state.user_id

    try:
        name_path = Path(name)
        if name_path.is_absolute() or "/" in name:
            filepath = name_path
        else:
            filepath = _resolve_group_upload_path(group_id, name)

        vectors_deleted, file_deleted = await asyncio.to_thread(
          rag_service.delete_file, str(filepath), group_id=group_id)

        # 同步删除 MongoDB 文件索引
        try:
          await mongodb_manager.db.kb_files.delete_one({
            'group_id': group_id,
            'source': str(filepath),
          })
        except Exception:
          logger.exception("[Delete] kb_files 清理失败（不影响主体流程）")

        log_delete(user_id, group_id, Path(name).name, vectors_deleted, get_trace_id())

        return DeleteResponse(
            ok=True, name=name,
            vectors_deleted=vectors_deleted,
            file_deleted=file_deleted,
        )
    except Exception as e:
        logger.exception("[Delete] 删除失败")
        return JSONResponse(
            status_code=500,
            content={"ok": False, "msg": "删除失败", "detail": str(e)},
        )


@router.get("/vector-store-info")
@require_permission("ai:chat")
async def get_vector_store_info(
    request: Request,
    group_id: str = Query("default", description="知识库组 ID"),
    source: str = Query(None, description="文件来源过滤"),
):
    try:
        db = mongodb_manager.db
        gid = group_id.strip() or "default"
        query: dict = {"group_id": gid}
        if source:
            query["source"] = source
        records = await db.kb_files.find(query).to_list(None)

        sources: dict[str, dict] = {}
        total_chunks = 0
        for r in records:
            sources[r["source"]] = {
                "size": r.get("size", 0),
                "chunks": r.get("chunks", 0),
                "file_name": r.get("file_name") or "",
                "rel_path": r.get("rel_path") or "",
            }
            total_chunks += r.get("chunks", 0)
        return {"ok": True, "data": {"total_chunks": total_chunks, "sources": sources}}
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"ok": False, "msg": "获取向量库信息失败", "detail": str(e)},
        )


@router.post("/retrieve")
@require_permission("ai:chat")
async def retrieve_documents(
    request: Request,
    body: dict,
    group_id: str = Query("default", description="知识库组 ID"),
):
    try:
        query = body.get("query", "")
        k = body.get("k", settings.RAG_TOP_K)

        if not query:
            return JSONResponse(status_code=400, content={"ok": False, "msg": "查询内容为空"})

        group_id = group_id.strip() or "default"
        vector_store = store.get_vector_store(group_id=group_id)
        retriever = vector_store.as_retriever(search_kwargs={"k": k})
        docs = await asyncio.to_thread(retriever.invoke, query.strip())

        documents = [
            {"content": doc.page_content, "metadata": doc.metadata}
            for doc in docs
        ]

        log_query(request.state.user_id, group_id, query.strip(), len(documents), get_trace_id())
        return {"ok": True, "documents": documents}
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"ok": False, "msg": "检索失败", "detail": str(e)},
        )


@router.get("/stats")
@require_permission("ai:chat")
async def get_overall_stats(request: Request):
    """获取所有知识库的文档总数和切片总数"""
    db = mongodb_manager.db
    try:
        pipeline = [
            {"$group": {"_id": None, "total_docs": {"$sum": 1}, "total_chunks": {"$sum": "$chunks"}}}
        ]
        result = await db.kb_files.aggregate(pipeline).to_list(1)
        if result:
            return {"ok": True, "total_docs": result[0]["total_docs"], "total_chunks": result[0]["total_chunks"]}
        return {"ok": True, "total_docs": 0, "total_chunks": 0}
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"ok": False, "msg": "获取统计信息失败", "detail": str(e)},
        )


# ==================== 知识库分组管理 ====================

@router.get("/groups")
@require_permission("ai:chat")
async def list_groups(request: Request):
    """列出所有知识库分组（全员可见）"""
    db = mongodb_manager.db
    docs = await db.knowledge_groups.find().sort("created_at", 1).to_list(None)
    groups = [
        {
            "group_id": d["group_id"],
            "name": d["name"],
            "created_at": d.get("created_at"),
            "system": bool(d.get("system")),
            "sync_status": d.get("sync_status") or "",
            "sync_message": d.get("sync_message") or "",
            "last_synced_at": d.get("last_synced_at") or "",
            "dirs": d.get("dirs") or [],
        }
        for d in docs
    ]
    if not any(g["group_id"] == "default" for g in groups):
        groups.insert(0, {
            "group_id": "default", "name": "默认知识库", "created_at": None,
            "system": False, "sync_status": "", "sync_message": "", "dirs": [],
        })
    return {"ok": True, "groups": groups}


@router.post("/groups")
@require_permission("ai:knowledge")
async def create_group(request: Request, body: dict):
    """创建知识库分组"""
    name = (body.get("name") or body.get("group_id") or "").strip()
    if not name:
        return JSONResponse(status_code=400, content={"ok": False, "msg": "名称不能为空"})
    if name in (settings.KB_OPS_TREE_GROUP_ID, settings.KB_OPS_TREE_GROUP_NAME):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "该名称已由系统使用"})
    group_id = name
    db = mongodb_manager.db
    now = datetime.now().isoformat()
    try:
        await db.knowledge_groups.insert_one({
            "group_id": group_id,
            "name": name,
            "user_id": request.state.user_id,
            "created_at": now,
        })
    except Exception as e:
        if "duplicate key" in str(e).lower() or "E11000" in str(e):
            return JSONResponse(status_code=400, content={"ok": False, "msg": "分组已存在"})
        raise

    # 创建对应的 embedded 目录
    _resolve_group_embedded_dir(group_id).mkdir(parents=True, exist_ok=True)

    return {"ok": True, "group": {"group_id": group_id, "name": name, "created_at": now}}


async def _dir_has_files(group_id: str, path: str) -> bool:
    prefix = path + _DIR_SEP
    cursor = mongodb_manager.db.kb_files.find({'group_id': group_id}, {'rel_path': 1})
    async for row in cursor:
        rel = row.get('rel_path') or ''
        if rel == path or rel.startswith(prefix):
            return True
    return False


@router.post("/groups/{group_id}/dirs")
@require_permission("ai:knowledge")
async def create_dir(group_id: str, request: Request, body: dict):
    """在自己的知识库里新建目录。系统同步分组拒绝。"""
    if _is_ops_tree(group_id):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "该知识库由系统同步，不能新建目录"})
    name = _clean_dir_name(body.get('name') or '')
    if not name:
        return JSONResponse(status_code=400, content={"ok": False, "msg": "目录名不能为空，且不能包含斜杠"})
    parent = (body.get('parent') or '').strip()
    if parent and not _valid_rel_path(parent):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "上级目录无效"})
    db = mongodb_manager.db
    group = await db.knowledge_groups.find_one({'group_id': group_id}, {'dirs': 1})
    dirs = list((group or {}).get('dirs') or [])
    if parent and parent not in dirs:
        return JSONResponse(status_code=400, content={"ok": False, "msg": "上级目录不存在"})
    path = _join_dir(parent, name)
    if path in dirs:
        return JSONResponse(status_code=400, content={"ok": False, "msg": "目录已存在"})
    now = datetime.now().isoformat()
    await db.knowledge_groups.update_one(
        {'group_id': group_id},
        {
            '$setOnInsert': {
                'name': '默认知识库' if group_id == 'default' else group_id,
                'user_id': request.state.user_id,
                'created_at': now,
                'system': False,
            },
            '$addToSet': {'dirs': path},
        },
        upsert=True,
    )
    return {"ok": True, "path": path, "dirs": dirs + [path]}


@router.delete("/groups/{group_id}/dirs")
@require_permission("ai:knowledge")
async def delete_dir(
    group_id: str,
    request: Request,
    path: str = Query(..., description="要删除的目录路径"),
):
    """删除空目录及其下的空子目录。里面有文件时拒绝。"""
    if _is_ops_tree(group_id):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "该知识库由系统同步，不能删除目录"})
    path = (path or '').strip()
    if not path or not _valid_rel_path(path):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "目录无效"})
    if await _dir_has_files(group_id, path):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "目录下还有文件，请先删除文件"})
    db = mongodb_manager.db
    group = await db.knowledge_groups.find_one({'group_id': group_id}, {'dirs': 1})
    dirs = list((group or {}).get('dirs') or [])
    prefix = path + _DIR_SEP
    kept = [item for item in dirs if item != path and not item.startswith(prefix)]
    if len(kept) == len(dirs):
        return JSONResponse(status_code=404, content={"ok": False, "msg": "目录不存在"})
    await db.knowledge_groups.update_one({'group_id': group_id}, {'$set': {'dirs': kept}})
    return {"ok": True, "dirs": kept}


@router.delete("/groups/{group_id}")
@require_permission("ai:knowledge")
async def delete_group(group_id: str, request: Request):
    """删除知识库分组"""
    if group_id == "default":
        return JSONResponse(status_code=400, content={"ok": False, "msg": "默认知识库不可删除"})
    if _is_ops_tree(group_id):
        return JSONResponse(status_code=400, content={"ok": False, "msg": "该知识库由系统同步，不能删除"})
    db = mongodb_manager.db
    result = await db.knowledge_groups.delete_one({
        "user_id": request.state.user_id,
        "group_id": group_id,
    })
    if result.deleted_count == 0:
        return JSONResponse(status_code=404, content={"ok": False, "msg": "分组不存在"})

    # 清理 MongoDB 文件索引
    kb_deleted = await db.kb_files.delete_many({'group_id': group_id})
    logger.info("[DeleteGroup] 删除 kb_files 记录: %d 条", kb_deleted.deleted_count)

    # 清理 Milvus 向量
    try:
        await asyncio.to_thread(store.clear_vector_store, group_id)
    except Exception:
        logger.exception("[DeleteGroup] Milvus 向量清理失败")

    # 清理磁盘目录
    import shutil
    for base in (Path(settings.UPLOAD_DIR), Path(settings.EMBEDDED_DIR)):
        target = (base / _safe_group_dir(group_id)).resolve()
        try:
            target.relative_to(base.resolve())
        except ValueError:
            logger.warning("[DeleteGroup] 路径越界，跳过: %s", target)
            continue
        if target.is_dir():
            try:
                shutil.rmtree(target)
                logger.info("[DeleteGroup] 已删除目录: %s", target)
            except Exception:
                logger.exception("[DeleteGroup] 删除目录失败: %s", target)

    return {"ok": True}


@router.post("/ops-tree/sync")
@require_permission("ai:knowledge")
async def sync_ops_tree(request: Request):
    """手动把数据中心运维管理体系同步进知识库。立即返回，同步在后台进行。"""
    if not settings.KB_OPS_TREE_SYNC_ENABLED:
        return JSONResponse(status_code=400, content={"ok": False, "msg": "运维管理体系同步未开启"})
    from service.kb_ops_tree.sync import start_background

    started = start_background()
    if not started:
        return {"ok": True, "started": False, "msg": "同步进行中"}
    return {"ok": True, "started": True, "msg": "已开始同步"}
