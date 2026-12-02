"""AstrBot entry point for per-group collection, digests and private management."""

from __future__ import annotations

import asyncio
from copy import copy
from dataclasses import dataclass

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .intake import GroupIntakeEngine
from .kb_sync import KBSyncManager
from .profiles import load_profiles
from .reporter import DigestReporter, deliver_passive_backlog
from .storage import RadarStorage
from .tools import (
    DENIED,
    RADAR_TOOL_NAMES,
    create_radar_tools,
    digest,
    group_list,
    notices,
    query_items,
)


@dataclass
class Group:
    profile: dict
    storage: RadarStorage
    kb: KBSyncManager
    intake: GroupIntakeEngine
    reporter: DigestReporter


class GroupRadarPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.groups = {}
        self.routes = {}
        self.tasks = set()
        self.scheduler = None
        self.running = False
        self.registered = False

    @property
    def enabled(self):
        return self.running and self.config.get("enabled", True)

    def managed_groups(self, event):
        umo = getattr(event, "unified_msg_origin", None)
        if not self.enabled or not umo:
            return {}
        return {
            key: g for key, g in self.groups.items() if umo in g.profile["manager_umos"]
        }

    async def initialize(self):
        if self.running or not self.config.get("enabled", True):
            return
        profiles = load_profiles(self.config)
        root = StarTools.get_data_dir("astrbot_plugin_group_radar")
        legacy = root.parent / "astrbot_plugin_xuandou_ops" / "xuandou_ops.db"
        try:
            for p in profiles:
                store = RadarStorage(
                    root / "group_radar.db",
                    p,
                    legacy_db_path=legacy if p["group_key"] == "xuandou" else None,
                )
                try:
                    kb = KBSyncManager(self.context, store, profile=p)
                    intake = GroupIntakeEngine(self.context, store, kb, profile=p)
                    group = Group(
                        p, store, kb, intake, DigestReporter(self.context, store, p)
                    )
                except BaseException:
                    store.close()
                    raise
                self.groups[p["group_key"]] = self.routes[p["group_umo"]] = group
            self.context.add_llm_tools(*create_radar_tools(self))
            self.registered = self.running = True
            for g in self.groups.values():
                g.intake.start()
            self.scheduler = asyncio.create_task(self._schedule())
            logger.info("[group_radar] Ready: %d configured group(s)", len(self.groups))
        except BaseException:
            await self.terminate()
            raise

    async def _schedule(self):
        tick = 0
        while True:
            if self.enabled:
                for g in self.groups.values():
                    try:
                        await g.reporter.check_and_run_due_digest()
                        if (
                            tick % 10 == 0
                            and g.profile["notices_enabled"]
                            and g.kb.is_kb_manager_ready()
                        ) and await g.kb.ensure_kb():
                            res = await g.kb.sync_pending()
                            if not res["ok"]:
                                logger.warning(
                                    "[group_radar] KB cleanup pending in %s",
                                    g.profile["group_key"],
                                )
                    except Exception:  # noqa: BLE001 - isolate provider and adapter failures at the job boundary.
                        logger.exception(
                            "[group_radar] Schedule failed for %s",
                            g.profile["group_key"],
                        )
            tick += 1
            await asyncio.sleep(30)

    async def run_operation(self, fn, *args, unavailable=None):
        if not self.enabled:
            return unavailable
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            return await fn(*args)
        finally:
            self.tasks.discard(task)

    async def terminate(self):
        self.running = False
        if self.scheduler:
            self.scheduler.cancel()
            await asyncio.gather(self.scheduler, return_exceptions=True)
            self.scheduler = None
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
        for g in self.groups.values():
            try:
                await g.intake.flush_all()
            finally:
                g.storage.close()
        self.groups.clear()
        self.routes.clear()
        if self.registered:
            manager = self.context.provider_manager.llm_tools
            for name in RADAR_TOOL_NAMES:
                manager.remove_func(name)
            self.registered = False

    @filter.on_llm_request(priority=5)
    async def guard_llm_tools(self, event: AstrMessageEvent, req: ProviderRequest):
        groups = self.managed_groups(event)
        if groups:
            req.system_prompt = (
                (req.system_prompt or "")
                + "\n可查询的群："
                + group_list(groups)
                + "。修改记录请让管理员在私聊发送 /gr 命令。"
            )
        elif req.func_tool is not None:
            tools = copy(req.func_tool)
            tools.tools = [t for t in tools.tools if t.name not in RADAR_TOOL_NAMES]
            req.func_tool = tools

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_all_messages(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        if umo in self.routes:
            await self.run_operation(self.routes[umo].intake.on_group_message, event)
        elif ":FriendMessage:" in umo:
            await self.run_operation(
                deliver_passive_backlog,
                [g.reporter for g in self.groups.values()],
                event,
            )

    @filter.command("gr")
    async def gr(self, event: AstrMessageEvent):
        """查询关注点、公告和日报，或管理本群记录。"""
        if self.managed_groups(event):
            result = await self.run_operation(self.command, event)
            if result:
                yield event.plain_result(result)

    async def command(self, event):
        groups = self.managed_groups(event)
        if not groups:
            return DENIED
        parts = event.get_message_str().strip().split()
        if not parts or parts.pop(0) not in ("gr", "/gr"):
            return DENIED
        action = parts.pop(0) if parts else "groups"
        if action == "groups":
            return group_list(groups)
        if parts and parts[0] in groups:
            g = groups[parts.pop(0)]
        elif len(groups) == 1:
            g = next(iter(groups.values()))
        else:
            return "请在子命令后指定群标识。\n" + group_list(groups)
        p = g.profile
        operator = {
            "operator_umo": event.unified_msg_origin,
            "operator_id": str(event.get_sender_id()),
        }
        if action == "status" and not parts:
            return f"{p['display_name']} · {g.storage.get_stats(p['group_umo'])}"
        if action == "digest" and len(parts) <= 1:
            return await digest(g, *parts)
        if action == "list" and len(parts) <= 3:
            return await query_items(g, *parts)
        if action == "notices" and len(parts) <= 2:
            return await notices(g, *parts)
        if (
            action == "done"
            and len(parts) == 2
            and parts[0].isascii()
            and parts[0].isdigit()
        ):
            row = g.storage.get_feedback_item(int(parts[0]))
            if not row or parts[1] not in g.storage.valid_statuses_for(row["category"]):
                return "记录或状态无效。"
            row = g.storage.update_feedback_status(int(parts[0]), parts[1], **operator)
            return f"#{row['id']} · {row['status']}" if row else "记录不存在。"
        if action == "push-test" and not parts and p["digest_enabled"]:
            return (
                "适配器已接受测试消息。"
                if await g.reporter.send_manual_push_test()
                else "适配器未接受测试消息。"
            )
        if p["notices_enabled"]:
            if action == "notice" and len(parts) > 1 and parts[0] == "--":
                body = " ".join(parts[1:])
                msg = event.message_obj
                res = g.storage.create_notice(
                    group_umo=p["group_umo"],
                    author_name=str(event.get_sender_name()),
                    author_openid=operator["operator_id"],
                    source_message_id=f"{event.unified_msg_origin}:{msg.message_id}",
                    raw_text=body,
                    summary=body[:160],
                    **operator,
                )
                n = res["notice"]
                sync = await g.kb.sync_active_notice(n["id"])
                return f"已记录公告 #{n['id']}。" + (
                    "" if sync["ok"] else "知识库同步待处理。"
                )
            if (
                action == "archive"
                and len(parts) == 1
                and parts[0].isascii()
                and parts[0].isdigit()
            ):
                nid = int(parts[0])
                row = g.storage.update_notice_status(nid, "archived", **operator)
                if not row:
                    return "公告不存在。"
                res = await g.kb.remove_notice_doc(nid)
                return "已归档。" if res["ok"] else "已归档，旧知识库文档待清理。"
            if action == "sync-kb" and not parts and p["kb_name"]:
                res = await g.kb.sync_pending()
                return f"上传 {res['uploaded']} 条，清理 {res['removed']} 条。" + (
                    "" if res["ok"] else "仍有待处理项：" + "；".join(res["errors"])
                )
        return "用法：/gr groups、status、digest、list、notices、done、notice、archive、sync-kb、push-test。"
