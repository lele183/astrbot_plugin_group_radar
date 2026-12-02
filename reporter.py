"""Calendar scheduling and durable delivery of group digests."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from astrbot.api.event import MessageChain


class DigestReporter:
    def __init__(self, context, storage, profile):
        self.context = context
        self.storage = storage
        self.profile = profile
        self.target_group_umo = profile["group_umo"]
        self.daily_report_target_umo = profile["daily_report_target_umo"]
        self.report_hour, self.report_minute = map(
            int, profile["daily_report_time"].split(":")
        )
        self._zone = ZoneInfo(profile["daily_report_timezone"])
        self._run_lock = asyncio.Lock()

    def tz(self):
        return self._zone

    def next_cutoff_after(self, ts: int) -> int:
        """Compute the first local HH:MM cutoff strictly after unix timestamp ts."""
        tz = self.tz()
        dt = datetime.fromtimestamp(int(ts), tz=tz)
        candidate = dt.replace(
            hour=self.report_hour,
            minute=self.report_minute,
            second=0,
            microsecond=0,
        )
        if int(candidate.timestamp()) <= int(ts):
            next_day = dt.date() + timedelta(days=1)
            candidate = datetime(
                next_day.year,
                next_day.month,
                next_day.day,
                self.report_hour,
                self.report_minute,
                0,
                tzinfo=tz,
            )
        return int(candidate.timestamp())

    def most_recent_cutoff_at_or_before(self, ts: int) -> int:
        """Compute the most recent local HH:MM cutoff at or before unix timestamp ts."""
        tz = self.tz()
        dt = datetime.fromtimestamp(int(ts), tz=tz)
        candidate = dt.replace(
            hour=self.report_hour,
            minute=self.report_minute,
            second=0,
            microsecond=0,
        )
        if int(candidate.timestamp()) > int(ts):
            prev_day = dt.date() - timedelta(days=1)
            candidate = datetime(
                prev_day.year,
                prev_day.month,
                prev_day.day,
                self.report_hour,
                self.report_minute,
                0,
                tzinfo=tz,
            )
        return int(candidate.timestamp())

    def window_for_local_date(self, date_str: str) -> tuple[int, int]:
        """Return (prev_day HH:MM, date_str HH:MM] unix timestamps in configured timezone."""
        tz = self.tz()
        d = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
        end_dt = datetime(
            d.year, d.month, d.day, self.report_hour, self.report_minute, 0, tzinfo=tz
        )
        prev_d = d - timedelta(days=1)
        start_dt = datetime(
            prev_d.year,
            prev_d.month,
            prev_d.day,
            self.report_hour,
            self.report_minute,
            0,
            tzinfo=tz,
        )
        return int(start_dt.timestamp()), int(end_dt.timestamp())

    def render(self, activity, start, end):
        date = datetime.fromtimestamp(end, self._zone).date()
        lines = [f"{self.profile['display_name']} · {date} 日报"]
        notices, items = activity["notices"], activity["items"]
        if notices:
            lines.append("公告")
            lines.extend(f"#{n['id']} {n['summary']}" for n in notices)
        for topic in self.profile["watch_topics"]:
            rows = [i for i in items if i["category"] == topic["key"]]
            if rows:
                lines.append(topic["label"])
                for row in rows:
                    late = "（补录）" if row["earliest_mention"] <= start else ""
                    lines.append(
                        f"#{row['id']} {row['title']}{late} · {row['window_reporters']}人/{row['window_mentions']}次 · {row['status']}"
                    )
        if not notices and not items:
            lines.append("本期没有新增记录。")
        return "\n".join(lines), [r["id"] for r in items], [r["id"] for r in notices]

    async def build_window_digest_preview(self, start, end):
        activity = await asyncio.to_thread(
            self.storage.get_window_activity, self.target_group_umo, start, end
        )
        return self.render(activity, start, end)[0], activity

    def compact(self, row):
        text = row["digest_text"]
        limit = self.profile["max_digest_chars"]
        if len(text) <= limit:
            return text
        footer = (
            f"\n共 {row['notice_count']} 条公告、{row['item_count']} 项反馈。全文见 "
            f"/gr digest {self.profile['group_key']} {row['digest_date']}"
        )
        return text[: max(0, limit - len(footer))] + footer

    async def send(self, target, text):
        chain = MessageChain().message(text).use_markdown(self.profile["use_markdown"])
        return await asyncio.wait_for(self.context.send_message(target, chain), 20)

    async def _deliver(self, row):
        target = row["recipient"]
        if target != self.daily_report_target_umo:
            return
        token = self.storage.claim_active(row["id"])
        if token is None:
            return
        error = ""
        try:
            ok = await self.send(target, self.compact(row))
            status = "adapter_returned" if ok else "failed_pending_passive"
        except TimeoutError:
            status, error = "unknown", "adapter timed out"
        except Exception as exc:  # noqa: BLE001 - isolate provider and adapter failures at the job boundary.
            status, error = "failed_pending_passive", str(exc)
        self.storage.finish_active(row["id"], token, status, error)

    async def _alert(self, row):
        fallback = self.profile["fallback_alert_umo"]
        if fallback and self.storage.claim_alert(row["id"]):
            alert = f"日报发送异常（{row['qq_status']}）\n" + self.compact(row)
            try:
                result = (
                    "sent"
                    if await self.send(
                        fallback, alert[: self.profile["max_digest_chars"]]
                    )
                    else "failed"
                )
            except Exception:  # noqa: BLE001 - isolate provider and adapter failures at the job boundary.
                result = "unknown"
            self.storage.set_fallback_status(row["id"], result)

    async def check_and_run_due_digest(self, now_ts=None):
        if not self.profile["digest_enabled"]:
            return
        async with self._run_lock:
            now = int(time.time() if now_ts is None else now_ts)
            start = self.storage.initialize_cutoff(now)
            end = self.next_cutoff_after(start)
            while end <= now:
                date = str(datetime.fromtimestamp(end, self._zone).date())
                self.storage.prepare_digest(
                    self.target_group_umo,
                    start,
                    end,
                    date,
                    self.daily_report_target_umo,
                    self.render,
                    self.profile["skip_push_if_empty"],
                )
                start = end
                end = self.next_cutoff_after(start)
            for row in self.storage.pending_active():
                await self._deliver(row)
            if self.profile["fallback_alert_umo"]:
                for row in self.storage.pending_alerts():
                    if row["recipient"] == self.daily_report_target_umo:
                        await self._alert(row)

    async def send_manual_push_test(self):
        return await self.send(
            self.daily_report_target_umo,
            f"{self.profile['display_name']} 日报通道测试。",
        )


async def deliver_passive_backlog(reporters, event):
    recipient = str(event.unified_msg_origin)
    candidates = []
    for reporter in reporters:
        if (
            reporter.daily_report_target_umo == recipient
            and reporter.profile["digest_enabled"]
        ):
            for row in reporter.storage.get_pending_passive_digests():
                if row["recipient"] in (None, recipient):
                    candidates.append((reporter, row))
    if not candidates:
        return
    limit = min(r.profile["max_digest_chars"] for r, _ in candidates)
    token = uuid.uuid4().hex
    parts, claimed = ["补发日报（按日期查询全文）"], []
    for reporter, row in sorted(candidates, key=lambda p: p[1]["window_end_ts"]):
        line = (
            f"/gr digest {reporter.profile['group_key']} {row['digest_date']} "
            f"· 公告{row['notice_count']} / 反馈{row['item_count']}"
        )
        if len("\n".join([*parts, line])) > limit:
            break
        if reporter.storage.claim_passive(row["id"], token):
            parts.append(line)
            claimed.append((reporter, row))
    if not claimed:
        return
    remaining = limit - len("\n".join(parts)) - 1
    if remaining > 0:
        parts.append(claimed[0][1]["digest_text"][:remaining])
    result = await asyncio.wait_for(
        event.send(MessageChain().message("\n".join(parts)).use_markdown(False)), 15
    )
    for reporter, row in claimed:
        reporter.storage.finish_passive([row["id"]], token, success=result is not False)
