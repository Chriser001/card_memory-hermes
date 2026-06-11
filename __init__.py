"""
card-memory plugin: 分层记忆卡片系统。

两层结构：标题索引（lightweight list）→ 详细内容（按需 read）。
SQLite + FTS5 存储。

自动注入：
- pre_llm_call hook: 新 session 首轮自动将卡片标题列表注入到用户消息
  上下文，标识哪些内容在 card_memory 中。
- on_session_start hook: 重置注入守卫。

CRUD 工具：
  card_memory_list / card_memory_read / card_memory_add
  card_memory_update / card_memory_search / card_memory_delete
"""

import logging
from typing import Any, Dict

from .store import CardStore

logger = logging.getLogger(__name__)

_store: CardStore = None

# ── Pre-LLM-Call context injection ──────────────────────────────────
# Inject card title index into the user message on the first turn only.
_card_index_injected: bool = False


def _get_store() -> CardStore:
    global _store
    if _store is None:
        import os
        db_path = os.environ.get(
            "CARD_MEMORY_DB_PATH",
            os.path.expanduser("~/.hermes/card-memory/cards.db"),
        )
        _store = CardStore(db_path=db_path)
    return _store


# ── Tool handlers ──────────────────────────────────────────────────────


def _handle_list(args: dict, **kw) -> str:
    store = _get_store()
    category = args.get("category", "") or None
    stale_raw = args.get("stale", "")
    stale_val = {"yes": True, "no": False}.get(stale_raw)
    sort = args.get("sort", "modified_at")
    cards = store.list_titles(category=category, stale=stale_val, sort=sort)
    if not cards:
        return "📭 记忆卡片为空。"
    lines = [f"📇 共 {len(cards)} 张卡片：\n"]
    for c in cards:
        m = " ⚠️ 过时" if c["stale"] else ""
        lines.append(
            f"  [{c['id']}] {c['title']}  ({c['category'] or '未分类'}){m}"
        )
    return "\n".join(lines)


def _handle_read(args: dict, **kw) -> str:
    store = _get_store()
    title = args["title"]
    card = store.read(title)
    if not card:
        return f"⚠️ 未找到卡片「{title}」。"
    parts = [
        f"📄 **{card['title']}**",
        f"  分类: {card['category'] or '(未分类)'}  |  来源: {card['source']}",
        f"  创建: {card['created_at']}  |  修改: {card['modified_at']}",
        f"  上次读取: {card['last_queried_at'] or '(从未)'}",
    ]
    if card["stale"]:
        parts.append("  ⚠️ 此卡片已标记为可能过时")
    parts.append("")
    parts.append(card["content"])
    return "\n".join(parts)


def _handle_add(args: dict, **kw) -> str:
    store = _get_store()
    title = args["title"]
    content = args["content"]
    category = args.get("category", "")
    source = args.get("source", "user")
    try:
        cid = store.add(title=title, content=content,
                        category=category, source=source)
        return f"✅ 卡片已创建 [#{cid}] {title}"
    except Exception as e:
        if "UNIQUE" in str(e):
            return f"⚠️ 标题「{title}」已存在。用 card_memory_update 修改或换标题。"
        raise


def _handle_update(args: dict, **kw) -> str:
    store = _get_store()
    title = args["title"]
    kw_args: Dict[str, Any] = {}
    for field in ("new_title", "content", "category", "source"):
        if field in args and args[field]:
            kw_args[field] = args[field]
    if "stale" in args and args["stale"] in ("yes", "no"):
        kw_args["stale"] = args["stale"] == "yes"
    if not kw_args:
        return "⚠️ 未提供需要更新的字段。"
    if not store.update(title, **kw_args):
        return f"⚠️ 未找到卡片「{title}」。"
    return f"✅ 卡片已更新: {title}"


def _handle_search(args: dict, **kw) -> str:
    store = _get_store()
    query = args["query"]
    limit = args.get("limit", 10)
    results = store.search(query, limit=limit)
    if not results:
        return f"🔍 未找到匹配「{query}」的卡片。"
    lines = [f"🔍 搜索「{query}」共 {len(results)} 条结果：\n"]
    for r in results:
        m = " ⚠️" if r["stale"] else ""
        snippet = (r.get("snippet") or "")[:200]
        lines.append(f"  [{r['id']}] {r['title']}{m}")
        if snippet:
            lines.append(f"       ...{snippet}...")
    return "\n".join(lines)


def _handle_delete(args: dict, **kw) -> str:
    store = _get_store()
    title = args["title"]
    if not store.delete(title):
        return f"⚠️ 未找到卡片「{title}」。"
    return f"🗑️ 卡片已删除: {title}"


# ── Tool schemas (OpenAI function calling format) ──────────────────────

_CARD_MEMORY_LIST = {
    "name": "card_memory_list",
    "description": "列出所有记忆卡片的标题和元数据（轻量，不含正文内容）。用于浏览目录，找到需要读的卡片标题后再用 card_memory_read。",
    "parameters": {
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "description": "分类过滤（如 ha / config / plugin / project / note）。留空不过滤。",
            },
            "stale": {
                "type": "string",
                "description": "过滤过期状态：'yes' 只看已标记过期的，'no' 只看未过期的，留空不过滤。",
                "enum": ["", "yes", "no"],
            },
            "sort": {
                "type": "string",
                "description": "排序字段：modified_at（默认，最近修改）、created_at、title、last_queried_at",
                "default": "modified_at",
            },
        },
    },
}

_CARD_MEMORY_READ = {
    "name": "card_memory_read",
    "description": "读取一张卡片的完整正文内容。先用 card_memory_list 浏览标题确定要读哪张。",
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "要读取的卡片精确标题。",
            },
        },
        "required": ["title"],
    },
}

_CARD_MEMORY_ADD = {
    "name": "card_memory_add",
    "description": "创建一张新的记忆卡片。标题必须唯一，正文写入完整内容。",
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "唯一标题，用于索引和后续查找。建议用有意义的短标题。",
            },
            "content": {
                "type": "string",
                "description": "完整正文内容，支持 markdown 格式。",
            },
            "category": {
                "type": "string",
                "description": "分类标签（如 ha、config、plugin、project、note）。方便后续过滤列表。",
            },
            "source": {
                "type": "string",
                "description": "信息来源：'user'（你手动告诉我的）或 'session'（从对话中摘取的）。",
                "default": "user",
            },
        },
        "required": ["title", "content"],
    },
}

_CARD_MEMORY_UPDATE = {
    "name": "card_memory_update",
    "description": "更新一张已有卡片。只更新显式提供的字段，不传的字段保持不变。",
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "要更新的卡片精确标题。",
            },
            "new_title": {
                "type": "string",
                "description": "新标题（重命名用）。留空不修改标题。",
            },
            "content": {
                "type": "string",
                "description": "新的正文内容。留空不修改正文。",
            },
            "category": {
                "type": "string",
                "description": "新分类。留空不修改分类。",
            },
            "source": {
                "type": "string",
                "description": "新的来源标记。留空不修改。",
            },
            "stale": {
                "type": "string",
                "description": "'yes' 标记为可能过时，'no' 标记为当前有效。留空不修改。",
                "enum": ["", "yes", "no"],
            },
        },
        "required": ["title"],
    },
}

_CARD_MEMORY_SEARCH = {
    "name": "card_memory_search",
    "description": "全文搜索所有卡片的标题和正文。支持 FTS5 语法：空格=AND，OR 显式或，短语精确匹配，后缀*通配。",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "搜索关键词。多关键词自动 AND 匹配，用 OR 显式或，双引号精确短语。",
            },
            "limit": {
                "type": "integer",
                "description": "最大返回结果数（默认 10，最大 50）。",
                "default": 10,
            },
        },
        "required": ["query"],
    },
}

_CARD_MEMORY_DELETE = {
    "name": "card_memory_delete",
    "description": "删除一张记忆卡片及其全部内容。不可恢复，谨慎操作。",
    "parameters": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "要删除的卡片精确标题。",
            },
        },
        "required": ["title"],
    },
}

_TOOLS = [
    ("card_memory", _CARD_MEMORY_LIST, _handle_list),
    ("card_memory", _CARD_MEMORY_READ, _handle_read),
    ("card_memory", _CARD_MEMORY_ADD, _handle_add),
    ("card_memory", _CARD_MEMORY_UPDATE, _handle_update),
    ("card_memory", _CARD_MEMORY_SEARCH, _handle_search),
    ("card_memory", _CARD_MEMORY_DELETE, _handle_delete),
]


# ── Hook handlers ────────────────────────────────────────────────────


def _on_session_start(**kwargs) -> None:
    """Reset the injection guard when a new session begins."""
    global _card_index_injected
    _card_index_injected = False


def _on_pre_llm_call(**kwargs) -> dict | None:
    """Inject card title index into the first turn's user message."""
    global _card_index_injected
    if _card_index_injected:
        return None
    _card_index_injected = True

    try:
        store = _get_store()
        cards = store.list_titles()
    except Exception:
        logger.warning("card-memory: failed to read card index", exc_info=True)
        return None

    if not cards:
        return None

    lines = [
        "📇 【Card Memory — 以下内容在 card_memory 插件中，"
        "用 card_memory_read(title) 取详情】"
    ]
    for c in cards:
        m = " ⚠️过时" if c["stale"] else ""
        lines.append(
            f"  [{c['id']}] ({c['category'] or '-'}) {c['title']}{m}"
        )
    return {"context": "\n".join(lines)}


def register(ctx):
    register_tool = getattr(ctx, "register_tool", None)
    register_hook = getattr(ctx, "register_hook", None)
    if not callable(register_tool):
        logger.warning("card-memory: ctx.register_tool not available")
        return

    for toolset, schema, handler in _TOOLS:
        try:
            register_tool(
                name=schema["name"],
                toolset=toolset,
                schema=schema,
                handler=handler,
                description=schema.get("description", ""),
            )
        except Exception as e:
            logger.warning("card-memory: tool %s registration failed: %s",
                          schema["name"], e)

    # Register lifecycle hooks
    if callable(register_hook):
        register_hook("on_session_start", _on_session_start)
        register_hook("pre_llm_call", _on_pre_llm_call)
        logger.info("card-memory: registered on_session_start + pre_llm_call hooks")
    else:
        logger.warning("card-memory: ctx.register_hook not available")

    logger.info("card-memory plugin loaded: 6 tools registered")
