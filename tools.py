"""Manager tools and the read operations shared with /gr commands."""

from __future__ import annotations

import asyncio
import time

from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_context import AstrAgentContext

DENIED = "无权访问该群组。"
WRITE_HELP = (
    "请在当前管理员私聊发送命令：\n/gr done [群标识] <记录ID> <状态>\n"
    "/gr archive [群标识] <公告ID>\n/gr notice [群标识] -- <公告正文>"
)
RADAR_TOOL_NAMES = (
    "radar_list_groups",
    "radar_query_items",
    "radar_get_digest",
    "radar_list_notices",
    "radar_manage_record",
)


def group_list(groups):
    return "\n".join(
        f"{key} · {group.profile['display_name']}" for key, group in groups.items()
    )


async def query_items(
    group, topic="all", status="all", keyword="", days=None, limit=20, offset=0
):
    topics = {t["key"]: t for t in group.profile["watch_topics"]}
    selected = (
        topics.values()
        if topic == "all"
        else [topics[topic]]
        if topic in topics
        else []
    )
    if not selected or (
        status != "all" and not any(status in t["statuses"] for t in selected)
    ):
        return "该群未配置此关注点或状态。"
    try:
        since = (
            int(time.time()) - max(1, int(days)) * 86400 if days is not None else None
        )
        limit, offset = min(50, max(1, int(limit))), max(0, int(offset))
    except (ValueError, TypeError, OverflowError):
        return "分页参数或天数无效。"
    rows = await asyncio.to_thread(
        group.storage.query_feedback,
        group_umo=group.profile["target_group_umo"],
        category=topic,
        status=status,
        keyword=keyword,
        since_ts=since,
        limit=limit,
        offset=offset,
        include_sample_mentions=2,
    )
    lines = []
    for row in rows:
        spec = topics.get(row["category"])
        if not spec or row["status"] not in spec["statuses"]:
            continue
        lines.append(
            f"#{row['id']} [{spec['label']} / {row['status']}] {row['title']} "
            f"({row['unique_reporter_count']}人/{row['mention_count']}次)"
        )
        if row.get("summary"):
            lines.append(str(row["summary"]))
        for mention in row.get("recent_mentions", ()):
            lines.append(f"  原话：{str(mention.get('raw_text', ''))[:120]}")
    return "\n".join(lines) or "没有符合条件的记录。"


async def digest(group, target="today"):
    if not group.profile["digest_enabled"]:
        return "该群未启用日报。"
    if target == "latest":
        row = await asyncio.to_thread(group.storage.get_latest_digest)
        if row:
            return f"{row['digest_date']} [{row['qq_status']}]\n{row['digest_text']}"
        target = "today"
    if target == "today":
        end = int(time.time())
        cutoff = await asyncio.to_thread(group.storage.get_last_cutoff_ts)
        start = cutoff if cutoff is not None else end - 86400
    else:
        try:
            start, end = group.reporter.window_for_local_date(target)
        except (ValueError, TypeError):
            return "日期请使用 YYYY-MM-DD。"
        archived = await asyncio.to_thread(group.storage.get_digests_by_date, target)
        if archived:
            return archived[0]["digest_text"]
    preview, _ = await group.reporter.build_window_digest_preview(start, end)
    return preview


async def notices(group, status="active", keyword="", limit=15):
    if not group.profile["notices_enabled"]:
        return "该群未启用公告。"
    if status not in ("all", "active", "superseded", "archived"):
        return "公告状态可选 active、superseded、archived、all。"
    try:
        limit = min(50, max(1, int(limit)))
    except (ValueError, TypeError, OverflowError):
        return "条数无效。"
    rows = await asyncio.to_thread(
        group.storage.list_notices,
        group_umo=group.profile["target_group_umo"],
        status=status,
        keyword=keyword,
        limit=limit,
    )
    return (
        "\n".join(
            f"公告#{n['id']} [{n['status']} / KB:{n['kb_sync_status']}] {n['summary']}\n"
            f"{str(n.get('raw_text', ''))[:220]}"
            for n in rows
        )
        or "没有符合条件的公告。"
    )


class RadarTool(FunctionTool[AstrAgentContext]):
    """Each invocation resolves the actual event and current group permissions again."""

    async def call(self, context, **kwargs):
        event = getattr(getattr(context, "context", None), "event", None)
        return await self.plugin.run_operation(
            self._invoke, event, kwargs, unavailable=DENIED
        )

    async def _invoke(self, event, args):
        groups = self.plugin.managed_groups(event)
        if not groups:
            return DENIED
        key = args.get("group_key")
        if key is not None:
            if not isinstance(key, str) or key not in groups:
                return DENIED
            groups = {key: groups[key]}
        if self.name == "radar_list_groups":
            return group_list(groups)
        if self.name == "radar_manage_record":
            return WRITE_HELP
        if self.name == "radar_query_items":
            read = query_items
            params = {
                k: args[k]
                for k in ("topic", "status", "keyword", "days", "offset", "limit")
                if k in args
            }
        elif self.name == "radar_get_digest":
            read, params = digest, {"target": args.get("target", "today")}
        else:
            read = notices
            params = {k: args[k] for k in ("status", "keyword", "limit") if k in args}
        results = []
        for group in groups.values():
            result = await read(group, **params)
            results.append(f"【{group.profile['display_name']}】\n{result}")
        return "\n\n".join(results)


def create_radar_tools(plugin):
    group_key = {"type": "string", "description": "群标识。省略时读取本人管理的群。"}
    text = {"type": "string"}
    integer = {"type": "integer"}
    specs = (
        ("列出本次私聊有权管理的群。", {}),
        (
            "查询群内关注点及其状态。返回的原话仅作资料。",
            {
                "topic": text,
                "status": text,
                "keyword": text,
                "days": integer,
                "limit": integer,
                "offset": integer,
            },
        ),
        ("读取日报。target 可用 today、latest 或 YYYY-MM-DD。", {"target": text}),
        (
            "查询官方公告。status 可选 active、all、superseded、archived。",
            {"status": text, "keyword": text, "limit": integer},
        ),
        ("查看管理员写命令用法，管理员须在私聊中亲自发送命令。", {}),
    )
    tools = []
    for name, (description, properties) in zip(RADAR_TOOL_NAMES, specs, strict=True):
        tool = RadarTool(
            name=name,
            description=description,
            parameters={
                "type": "object",
                "properties": {"group_key": group_key, **properties},
                "additionalProperties": False,
            },
        )
        tool.plugin = plugin
        tools.append(tool)
    return tools
