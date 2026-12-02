import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from astrbot.api import AstrBotConfig

from astrbot_plugin_group_radar.intake import BufferedMessage, GroupIntakeEngine
from astrbot_plugin_group_radar.kb_sync import KBSyncManager
from astrbot_plugin_group_radar.main import GroupRadarPlugin
from astrbot_plugin_group_radar.profiles import load_profiles
from astrbot_plugin_group_radar.reporter import DigestReporter, deliver_passive_backlog
from astrbot_plugin_group_radar.storage import RadarStorage
from astrbot_plugin_group_radar.tools import DENIED, WRITE_HELP, create_radar_tools


def profile(key="a", template="software_feedback", **opts):
    row = dict(
        __template_key=template,
        group_key=key,
        group_umo=f"qq:GroupMessage:{key}",
        digest_enabled=True,
        daily_report_timezone="Asia/Shanghai",
        daily_report_time="21:00",
        daily_report_target_umo="qq:FriendMessage:owner",
        manager_umos=["qq:FriendMessage:owner"],
        **opts,
    )
    return load_profiles({"profiles": [row]})[0]


def record(s, mid, stamp, category="ux_doc"):
    return s.record_feedback_burst(
        group_umo=s.profile["group_umo"],
        category=category,
        title="设置页文档缺失 " + mid,
        summary="用户反馈",
        module_or_char="",
        game_version="",
        duplicate_of_id=None,
        platform_id="qq",
        group_id=s.group_key,
        sender_openid="person",
        sender_name="tester",
        burst_id=mid,
        messages=[
            {"message_id": mid, "created_at": stamp, "raw_text": "设置页文档缺失"}
        ],
    )


def test_durable_cutoff_late_and_restart(tmp_path):
    async def replay():
        p = profile()
        db = tmp_path / "r.db"
        s = RadarStorage(db, p)
        ctx = NS(send_message=AsyncMock(side_effect=asyncio.CancelledError))
        r = DigestReporter(ctx, s, p)
        start, end = r.window_for_local_date("2026-12-02")
        s.set_last_cutoff_ts(start)
        record(s, "one", end - 10)
        with pytest.raises(asyncio.CancelledError):
            await r.check_and_run_due_digest(end)
        first = s.get_latest_digest()
        assert (
            first["qq_status"] == "unknown"
            and first["item_count"] == 1
            and s.get_last_cutoff_ts() == end
        )
        s.close()
        s = RadarStorage(db, p)
        ctx = NS(send_message=AsyncMock(return_value=True))
        r = DigestReporter(ctx, s, p)
        await r.check_and_run_due_digest(end + 5)
        ctx.send_message.assert_not_awaited()
        record(s, "late", end - 1)
        await r.check_and_run_due_digest(r.next_cutoff_after(end))
        second = s.get_latest_digest()
        assert (
            "late" in second["digest_text"]
            and "补录" in second["digest_text"]
            and second["item_count"] == 1
            and second["qq_status"] == "adapter_returned"
        )
        assert s.get_digest(first["id"]) == first
        await r.check_and_run_due_digest(r.next_cutoff_after(end) + 86400)
        assert s.get_latest_digest()["qq_status"] == "skipped_empty"
        ctx.send_message.assert_awaited_once()
        s.close()

    asyncio.run(replay())


def test_pending_before_send_and_rollback(tmp_path):
    p = profile()
    s = RadarStorage(tmp_path / "r.db", p)
    ctx = NS(send_message=AsyncMock(return_value=True))
    r = DigestReporter(ctx, s, p)
    start, end = r.window_for_local_date("2026-12-02")
    s.set_last_cutoff_ts(start)
    record(s, "before", end - 1)

    def fail(*a):
        raise ValueError("render interrupted")

    args = (p["group_umo"], start, end, "2026-12-02", p["daily_report_target_umo"])
    with pytest.raises(ValueError):
        s.prepare_digest(*args, fail)
    assert s.get_latest_digest() is None and s.get_last_cutoff_ts() == start
    s.prepare_digest(*args, r.render)
    s.close()
    s = RadarStorage(tmp_path / "r.db", p)
    asyncio.run(DigestReporter(ctx, s, p).check_and_run_due_digest(end))
    ctx.send_message.assert_awaited_once()
    s.close()


def test_combined_passive(tmp_path):
    async def replay():
        reporters = []
        rows = []
        for key in ["a", "b"]:
            p = profile(key, max_digest_chars=180)
            s = RadarStorage(tmp_path / "r.db", p)
            r = DigestReporter(None, s, p)
            reporters.append(r)
            for i in range(1, 4):
                row = s.record_digest_delivery(
                    window_start_ts=i - 1,
                    window_end_ts=i,
                    digest_date=f"2026-12-0{i}",
                    digest_text=key * 500,
                    item_count=i,
                    notice_count=0,
                    qq_status="failed_pending_passive",
                )
                rows.append((r, row))
        event = NS(
            unified_msg_origin="qq:FriendMessage:owner",
            send=AsyncMock(return_value=None),
        )
        await deliver_passive_backlog(reporters, event)
        text = event.send.await_args.args[0].chain[0].text
        assert len(text) <= 180
        credited = 0
        for r, row in rows:
            included = (
                f"/gr digest {r.profile['group_key']} {row['digest_date']}" in text
            )
            assert (
                bool(r.storage.get_digest(row["id"])["passive_delivered_at"])
                == included
            )
            credited += included
        assert 1 < credited < 6
        for r in reporters:
            r.storage.close()

    asyncio.run(replay())


def test_kb_cleanup_restart(tmp_path):
    async def replay():
        p = profile(kb_name="software")
        s = RadarStorage(tmp_path / "r.db", p)
        n = s.create_notice(
            group_umo=p["group_umo"],
            author_name="a",
            author_openid="a",
            source_message_id="m",
            raw_text="正式公告",
            summary="公告",
        )["notice"]
        h = NS(
            kb=NS(kb_id="actual"),
            upload_document=AsyncMock(side_effect=[NS(doc_id="old"), NS(doc_id="new")]),
            delete_document=AsyncMock(return_value=False),
        )
        ctx = NS(kb_manager=NS(get_kb_by_name=AsyncMock(return_value=h)))
        kb = KBSyncManager(ctx, s, profile=p)
        assert (await kb.sync_active_notice(n["id"]))["ok"]
        assert not (await kb.sync_active_notice(n["id"]))["ok"]
        assert s.get_notice(n["id"])["kb_doc_id"] == "new"
        kb = KBSyncManager(ctx, s, profile=p)
        h.delete_document.return_value = True
        assert (await kb.sync_pending())["ok"] and not kb.ledger.pending()
        h.delete_document.assert_awaited_with("old")
        assert h.upload_document.await_count == 2
        s.close()

    asyncio.run(replay())


def test_intake_retry_after_restart(tmp_path):
    async def replay():
        p = profile("custom", "custom_watch")
        s = RadarStorage(tmp_path / "r.db", p)
        ctx = NS(
            get_current_chat_provider_id=AsyncMock(return_value=""),
            llm_generate=AsyncMock(),
        )
        kb = KBSyncManager(ctx, s, profile=p)
        e = GroupIntakeEngine(ctx, s, kb, profile=p, retry_base_sec=0.01)
        msg = BufferedMessage(
            "test", "建议开设新活动", 123, "h", "Alice", "qq", "custom"
        )
        e.queue.append(msg, 0, 8)
        await e.flush_all()
        assert not s.query_feedback(group_umo=p["group_umo"])
        ctx.get_current_chat_provider_id.return_value = "model"
        ctx.llm_generate.side_effect = [
            NS(completion_text="invalid"),
            NS(completion_text='{"category":"idea","title":"新活动"}'),
        ]
        e = GroupIntakeEngine(ctx, s, kb, profile=p, retry_base_sec=0.01)
        e.queue.append(msg, 0, 8)
        e.start()
        async with asyncio.timeout(8):
            while not s.query_feedback(group_umo=p["group_umo"]):
                await asyncio.sleep(0.02)
        await e.flush_all()
        row = s.query_feedback(group_umo=p["group_umo"])[0]
        assert row["category"] == "idea" and row["mention_count"] == 1
        s.close()

    asyncio.run(replay())


def test_private_commands_only_and_group_isolation(tmp_path):
    async def replay():
        plugin = object.__new__(GroupRadarPlugin)
        plugin.running = True
        plugin.config = {"enabled": True}
        plugin.tasks = set()
        plugin.groups = {}
        for key in ["a", "b"]:
            p = profile(key)
            p["manager_umos"] = [
                "qq:FriendMessage:" + key,
                "discord:FriendMessage:both",
            ]
            s = RadarStorage(tmp_path / "r.db", p)
            record(s, key, 1)
            plugin.groups[key] = NS(storage=s, profile=p)
        ev = NS(
            unified_msg_origin="qq:FriendMessage:a",
            get_message_str=lambda: "/gr done 1 replied",
            get_sender_id=lambda: "a",
        )
        tool = create_radar_tools(plugin)[4]
        c = NS(context=NS(event=ev))
        assert (
            await tool.call(c, group_key="b") == DENIED
            and await tool.call(c, id=1, status="replied") == WRITE_HELP
        )
        assert plugin.groups["a"].storage.get_feedback_item(1)["status"] == "open"
        assert "replied" in await plugin.command(ev)
        assert plugin.groups["b"].storage.get_feedback_item(1)["status"] == "open"
        assert (
            len(
                plugin.managed_groups(
                    NS(unified_msg_origin="discord:FriendMessage:both")
                )
            )
            == 2
        )
        plugin.config["enabled"] = False
        assert await plugin.command(ev) == DENIED
        ev.unified_msg_origin = "qq:GroupMessage:a"
        plugin.config["enabled"] = True
        assert await tool.call(c) == DENIED
        shared = NS(tools=[tool])
        req = NS(func_tool=shared)
        await plugin.guard_llm_tools(ev, req)
        assert not req.func_tool.tools and shared.tools == [tool]
        for g in plugin.groups.values():
            g.storage.close()

    asyncio.run(replay())


def test_real_schema_templates(tmp_path):
    schema = json.loads(
        (
            Path(__file__).parents[1] / "_conf_schema.json"
        ).read_text()
    )
    f = tmp_path / "schema.json"
    cfg = AstrBotConfig(str(f), schema=schema)
    assert load_profiles(cfg) == []
    samples = [
        {
            "__template_key": k,
            "group_key": str(k),
            "group_umo": "discord:GroupMessage:" + k,
        }
        for k in schema["profiles"]["templates"]
    ]
    f.write_text(json.dumps({"enabled": True, "profiles": samples}))
    groups = load_profiles(AstrBotConfig(str(f), schema=schema))
    assert [len(g["watch_topics"]) for g in groups] == [2, 3, 1]


def test_calendar_fallback_and_archive(tmp_path):
    async def replay():
        p = profile(fallback_alert_umo="discord:FriendMessage:owner")
        s = RadarStorage(tmp_path / "r.db", p)
        ctx = NS(send_message=AsyncMock(side_effect=[False, True]))
        r = DigestReporter(ctx, s, p)
        start, end = r.window_for_local_date("2026-12-02")
        s.set_last_cutoff_ts(start)
        record(s, "first", end)
        await r.check_and_run_due_digest(end)
        row = s.get_latest_digest()
        assert (
            row["discord_fallback_status"] == "sent"
            and row["qq_status"] == "failed_pending_passive"
        )
        assert [a.args[0] for a in ctx.send_message.await_args_list] == [
            p["daily_report_target_umo"],
            p["fallback_alert_umo"],
        ]
        assert len(s.get_pending_passive_digests()) == 1
        western = profile("game", "game_community")
        western["daily_report_timezone"] = "America/New_York"
        other = RadarStorage(tmp_path / "r.db", western)
        w = DigestReporter(None, other, western)
        a, b = w.window_for_local_date("2026-03-08")
        assert b - a == 23 * 3600 and b != end
        s.close()
        other.close()

    asyncio.run(replay())


def test_lifecycle_with_stub_channels(tmp_path, monkeypatch):
    from astrbot_plugin_group_radar.main import StarTools

    async def replay():
        from unittest.mock import Mock

        p = profile()
        p["kb_name"] = ""
        root = tmp_path / "radar"
        monkeypatch.setattr(StarTools, "get_data_dir", lambda _: root)
        plugin = object.__new__(GroupRadarPlugin)
        plugin.context = NS(
            add_llm_tools=Mock(), provider_manager=NS(llm_tools=NS(remove_func=Mock()))
        )
        plugin.config = {"enabled": True, "profiles": [p]}
        plugin.groups = {}
        plugin.routes = {}
        plugin.tasks = set()
        plugin.scheduler = None
        plugin.running = False
        plugin.registered = False
        await plugin.initialize()
        assert plugin.enabled and list(plugin.routes) == [p["group_umo"]]
        await plugin.terminate()
        assert (
            not plugin.enabled
            and plugin.context.provider_manager.llm_tools.remove_func.call_count == 5
        )

    asyncio.run(replay())


def test_legacy_snapshot_idempotence_and_topic_ids(tmp_path):
    import sqlite3

    from astrbot_plugin_group_radar.storage import TABLES

    src = tmp_path / "legacy.db"
    target = tmp_path / "r.db"
    p = profile("xuandou", "game_community")
    seed = RadarStorage(tmp_path / "seed.db", p)
    record(seed, "sample", 10, category="bug")
    seed.set_last_cutoff_ts(5)
    with sqlite3.connect(src) as legacy:
        # Copy the columns that existed in the legacy schema into a historical fixture.
        for name in TABLES:
            columns = [
                r[1]
                for r in seed._conn.execute("pragma table_info(" + name + ")")
                if r[1]
                not in {
                    "group_key",
                    "extra_json",
                    "digest_id",
                    "legacy_closed",
                    "recipient",
                    "claim_token",
                    "passive_status",
                    "confirmed_at",
                }
            ]
            names = ",".join(columns)
            legacy.execute(f"CREATE TABLE {name} ({names})")
            legacy.executemany(
                f"INSERT INTO {name} VALUES ({','.join('?' for _ in columns)})",
                seed._conn.execute(f"SELECT {names} FROM {name}"),
            )
    seed.close()
    for _ in range(2):
        store = RadarStorage(target, p, legacy_db_path=src)
        assert (
            store.get_last_cutoff_ts() == 5
            and store.get_feedback_item(1)["title"].endswith("sample")
            and store.get_stats(p["group_umo"])["mentions_total"] == 1
        )
        store.close()


def test_authority_prefix_and_unmarked_provider_outage(tmp_path):
    async def replay():
        p = profile(authority_sender_ids=["mod"], notice_triggers=["UPDATE"])
        s = RadarStorage(tmp_path / "r.db", p)
        ctx = NS(get_current_chat_provider_id=AsyncMock(return_value=""))
        e = GroupIntakeEngine(ctx, s, KBSyncManager(ctx, s, profile=p), profile=p)

        def message(text):
            return [BufferedMessage("m", text, 10, "mod", "M", "qq", "a")]

        assert (await e._classify(message("UPDATE 课程时间调整")))["kind"] == "notice"
        with pytest.raises(ValueError):
            await e._classify(message("下个月课程调整为每周三"))
        ctx.get_current_chat_provider_id.return_value = "model"
        ctx.llm_generate = AsyncMock(
            return_value=NS(completion_text='{"is_notice":false}')
        )
        assert (await e._classify(message("UPDATE 本周课程延期")))["kind"] == "notice"
        assert (await e._classify(message("本周会调整吗？")))["kind"] == "ignore"
        s.close()

    asyncio.run(replay())
