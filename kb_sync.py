"""Synchronize one group's active notices and retry its retired document deletions."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .kb_cleanup import CleanupLedger


class KBSyncManager:
    def __init__(
        self,
        context,
        storage,
        *,
        kb_name=None,
        embedding_provider_id=None,
        timezone_name=None,
        profile=None,
    ):
        self.context, self.storage = context, storage
        self.profile = dict(
            profile if profile is not None else getattr(storage, "profile", {})
        )
        self.group_key = storage.group_key
        if self.profile.get("group_key", self.group_key) != self.group_key:
            raise ValueError("KB and storage group keys differ")
        self.target_group_umo = (
            self.profile.get("target_group_umo") or self.profile.get("group_umo") or ""
        )
        self.kb_name = str(
            (self.profile.get("kb_name") if kb_name is None else kb_name) or ""
        ).strip()
        self.embedding_provider_id = str(
            (
                self.profile.get("embedding_provider_id")
                if embedding_provider_id is None
                else embedding_provider_id
            )
            or ""
        ).strip()
        self.timezone_name = (
            timezone_name
            or self.profile.get("daily_report_timezone")
            or "America/New_York"
        )
        self._lock = asyncio.Lock()
        self.ledger = CleanupLedger(storage.db_path, self.group_key, self.kb_name)

    def bind_group(self, umo):
        if self.target_group_umo and self.target_group_umo != umo:
            raise ValueError("KB and intake target groups differ")
        self.target_group_umo = umo

    def _in_scope(self, notice):
        return notice and (
            not self.target_group_umo or notice["group_umo"] == self.target_group_umo
        )

    def is_kb_manager_ready(self):
        manager = getattr(self.context, "kb_manager", None)
        return bool(
            self.kb_name
            and manager is not None
            and (
                not hasattr(manager, "kb_insts")
                or getattr(manager, "kb_db", None) is not None
            )
        )

    async def ensure_kb(self, *, create=True):
        if not self.is_kb_manager_ready():
            return None
        manager = self.context.kb_manager
        helper = await manager.get_kb_by_name(self.kb_name)
        if helper is not None or not create or not self.embedding_provider_id:
            return helper
        providers = getattr(
            getattr(self.context, "provider_manager", None), "inst_map", None
        )
        if isinstance(providers, dict) and self.embedding_provider_id not in providers:
            return None
        try:
            return await manager.create_kb(
                kb_name=self.kb_name,
                description="当前有效的群公告",
                emoji="📢",
                embedding_provider_id=self.embedding_provider_id,
                chunk_size=512,
                chunk_overlap=50,
            )
        except Exception:
            helper = await manager.get_kb_by_name(self.kb_name)
            if helper is None:
                raise
            return helper

    def render_notice_markdown(self, notice):
        try:
            zone = ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError:
            zone = UTC
        stamp = datetime.fromtimestamp(notice["created_at"], zone).strftime(
            "%Y-%m-%d %H:%M %Z"
        )
        version_label = self.profile.get("version_label")
        version_line = (
            f"- {version_label}：{notice['game_version'] or '未注明'}\n"
            if version_label
            else ""
        )
        return (
            f"# {self.profile.get('display_name') or '群'}公告 #{notice['id']}\n\n"
            f"- 发布时间：{stamp}\n- 发布人：{notice['author_name'] or notice['author_openid']}\n"
            f"{version_line}\n"
            f"## 公告摘要\n\n{notice['summary']}\n\n## 公告原文\n\n{notice['raw_text']}\n"
        )

    @staticmethod
    def _remote(helper):
        return str(getattr(getattr(helper, "kb", None), "kb_id", "") or "")

    async def _upload(self, notice):
        nid = notice["id"]
        try:
            owner = await asyncio.to_thread(self.ledger.owner, nid)
            if owner and owner[0] != self.kb_name:
                raise ValueError("Document belongs to a different KB")
            helper = await self.ensure_kb(create=not owner)
            if helper is None:
                raise ValueError(f"Knowledge base {self.kb_name!r} unavailable")
            remote = self._remote(helper)
            if owner and owner[1] and owner[1] != remote:
                raise ValueError("KB identity changed")
            doc = await helper.upload_document(
                file_name=f"notice_{nid:04d}.md",
                file_content=self.render_notice_markdown(notice).encode(),
                file_type="md",
                chunk_size=512,
                chunk_overlap=50,
            )
            doc_id = str(getattr(doc, "doc_id", "") or "").strip()
            if not doc_id:
                raise ValueError("Upload returned no document ID")
            await asyncio.to_thread(self.ledger.uploaded, nid, doc_id, remote)
            return {"ok": True, "uploaded": True, "notice_id": nid, "kb_doc_id": doc_id}
        except Exception as error:  # noqa: BLE001 - isolate provider and adapter failures at the job boundary.
            await asyncio.to_thread(
                self.storage.update_notice_kb_sync,
                nid,
                kb_sync_status="failed",
                kb_sync_error=str(error),
            )
            return {
                "ok": False,
                "uploaded": False,
                "notice_id": nid,
                "error": str(error),
            }

    async def _cleanup(self):
        removed, errors = [], []
        for remote, nid, doc in await asyncio.to_thread(self.ledger.pending):
            try:
                if not await asyncio.to_thread(self.ledger.active_reference, doc):
                    helper = await self.ensure_kb(create=False)
                    if helper is None or (remote and remote != self._remote(helper)):
                        raise ValueError("Original KB unavailable")
                    if getattr(helper, "vec_db", None) is None and hasattr(
                        helper, "_ensure_vec_db"
                    ):
                        await helper._ensure_vec_db()
                    try:
                        if await helper.delete_document(doc) is False:
                            raise ValueError("Deletion was rejected")
                    except Exception as error:
                        # A successful delete may be replayed after losing its local acknowledgement.
                        if getattr(
                            error, "status_code", None
                        ) != 404 and not isinstance(error, FileNotFoundError):
                            raise
                    removed.append(nid)
                await asyncio.to_thread(self.ledger.finish, remote, nid, doc)
            except Exception as error:  # noqa: BLE001 - isolate provider and adapter failures at the job boundary.
                errors.append(f"cleanup #{nid}: {error}")
        return removed, errors

    async def sync_active_notice(self, notice_id, superseded_docs=None):
        async with self._lock:
            notice = await asyncio.to_thread(self.storage.get_notice, notice_id)
            if not self._in_scope(notice) or notice["status"] != "active":
                return {"ok": False, "error": "No active notice in this group"}
            if not self.kb_name:
                return {"ok": False, "disabled": True, "error": "No KB configured"}
            errors = []
            for hint in superseded_docs or []:
                old = await asyncio.to_thread(
                    self.storage.get_notice, hint["notice_id"]
                )
                if self._in_scope(old) and old["kb_doc_id"] == hint.get("kb_doc_id"):
                    try:
                        await asyncio.to_thread(self.ledger.inactive, old)
                    except ValueError as error:
                        errors.append(str(error))
            result = await self._upload(notice)
            removed, cleanup_errors = await self._cleanup()
            errors.extend(cleanup_errors)
            result.update(
                removed_superseded_ids=[i for i in removed if i != notice_id],
                remove_errors=errors,
            )
            if errors:
                result.update(
                    ok=False,
                    error="; ".join(filter(None, [result.get("error"), *errors])),
                )
            return result

    async def remove_notice_doc(self, notice_id):
        async with self._lock:
            notice = await asyncio.to_thread(self.storage.get_notice, notice_id)
            if not self._in_scope(notice) or notice["status"] == "active":
                return {"ok": False, "error": "No inactive notice in this group"}
            if not self.kb_name:
                return {"ok": False, "disabled": True, "error": "No KB configured"}
            try:
                await asyncio.to_thread(self.ledger.inactive, notice)
            except ValueError as error:
                return {"ok": False, "error": str(error)}
            removed, errors = await self._cleanup()
            return {
                "ok": not errors,
                "removed": notice_id in removed,
                "error": "; ".join(errors),
            }

    async def sync_pending(self):
        async with self._lock:
            result = {
                "ok": True,
                "kb_name": self.kb_name,
                "uploaded": 0,
                "removed": 0,
                "errors": [],
            }
            if not self.kb_name:
                return dict(result, disabled=True)
            uploads, removals = await asyncio.to_thread(
                self.storage.list_notices_needing_kb_sync
            )
            for notice in removals:
                if self._in_scope(notice):
                    try:
                        await asyncio.to_thread(self.ledger.inactive, notice)
                    except ValueError as error:
                        result["errors"].append(str(error))
            for notice in uploads:
                current = await asyncio.to_thread(self.storage.get_notice, notice["id"])
                if (
                    self._in_scope(current)
                    and current["status"] == "active"
                    and (
                        current["kb_sync_status"] != "synced"
                        or not current["kb_doc_id"]
                    )
                ):
                    upload = await self._upload(current)
                    if upload["ok"]:
                        result["uploaded"] += 1
                    else:
                        result["errors"].append(
                            f"upload #{notice['id']}: {upload['error']}"
                        )
            removed, errors = await self._cleanup()
            result["removed"] = len(removed)
            result["errors"].extend(errors)
            result["ok"] = not result["errors"]
            return result
