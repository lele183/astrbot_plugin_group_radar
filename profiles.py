"""Validate WebUI profiles and convert the previous single-group configuration."""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from zoneinfo import ZoneInfo

_TEMPLATES = json.loads(
    Path(__file__).with_name("_conf_schema.json").read_text("utf-8")
)["profiles"]["templates"]
_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}\Z")


def _strings(value, name):
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(f"{name} needs a list of nonempty strings")
    return list(dict.fromkeys(item.strip() for item in value))


def _umo(value, kind):
    parts = value.split(":", 2)
    return len(parts) == 3 and bool(parts[0] and parts[2]) and parts[1] == kind


def load_profiles(config):
    profiles = []
    keys, groups, kb_names = set(), set(), set()
    for entry in config.get("profiles", []):
        kind = entry.get("__template_key", "custom_watch")
        if kind not in _TEMPLATES:
            raise ValueError(f"Unknown group template {kind!r}")
        profile = {
            name: copy.deepcopy(field["default"])
            for name, field in _TEMPLATES[kind]["items"].items()
        }
        profile.update(entry)
        key = str(profile["group_key"]).strip()
        umo = str(profile["group_umo"]).strip()
        if (
            not _KEY.fullmatch(key)
            or key in keys
            or not _umo(umo, "GroupMessage")
            or umo in groups
        ):
            raise ValueError(f"Invalid or duplicate group_key / group_umo in {key!r}")
        keys.add(key)
        groups.add(umo)
        profile.update(group_key=key, group_umo=umo, target_group_umo=umo)
        profile["display_name"] = str(profile["display_name"]).strip() or key
        for name in ("manager_umos", "authority_sender_ids", "notice_triggers"):
            profile[name] = _strings(profile[name], name)
        if any(not _umo(x, "FriendMessage") for x in profile["manager_umos"]):
            raise ValueError(f"{key}: manager_umos requires private sessions")
        profile["group_authority_sender_ids"] = profile["authority_sender_ids"]
        kb = profile["kb_name"] = str(profile["kb_name"]).strip()
        if kb and kb.casefold() in kb_names:
            raise ValueError(
                f"{key}: each group must have its own notice knowledge base"
            )
        kb_names.add(kb.casefold())
        for name in ("daily_report_target_umo", "fallback_alert_umo"):
            target = profile[name] = str(profile[name]).strip()
            if target and not _umo(target, "FriendMessage"):
                raise ValueError(f"{key}: {name} requires a private session")
        if profile["digest_enabled"] and not profile["daily_report_target_umo"]:
            raise ValueError(f"{key}: enabled digest needs a recipient")
        ZoneInfo(profile["daily_report_timezone"])
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", profile["daily_report_time"]):
            raise ValueError(f"{key}: invalid daily_report_time")
        if (
            not math.isfinite(float(profile["debounce_sec"]))
            or not 0 <= float(profile["debounce_sec"]) <= 300
        ):
            raise ValueError(f"{key}: debounce_sec must be between 0 and 300")
        if not 100 <= int(profile["max_digest_chars"]) <= 10000:
            raise ValueError(f"{key}: max_digest_chars must be between 100 and 10000")
        topics = []
        for raw in profile["watch_topics"]:
            topic = dict(raw)
            topic_key = str(topic.get("key", "")).strip()
            statuses = _strings(topic.get("statuses"), "statuses")
            if (
                not _KEY.fullmatch(topic_key)
                or any(t["key"] == topic_key for t in topics)
                or topic.get("default_status") not in statuses
                or not str(topic.get("label", "")).strip()
            ):
                raise ValueError(
                    f"{key}: invalid topic {topic_key!r} or default status"
                )
            topic.update(key=topic_key, statuses=statuses)
            topics.append(topic)
        if not topics and not profile["notices_enabled"]:
            raise ValueError(f"{key}: select a topic or enable notices")
        profile["watch_topics"] = topics
        profiles.append(profile)
    return profiles


def from_legacy(config):
    fields = _TEMPLATES["game_community"]["items"]
    profile = {
        k: copy.deepcopy(config.get(k, schema["default"]))
        for k, schema in fields.items()
    }
    profile.update(
        __template_key="game_community",
        group_key="xuandou",
        display_name="炫斗众筹群",
        group_umo=config["target_group_umo"],
        authority_sender_ids=config["group_authority_sender_ids"],
        domain_context="炫斗众筹群的玩家反馈、招式讨论和官方游戏更新。",
        notice_triggers=["#公告", "【公告】", "[公告]", "＃公告"],
        digest_enabled=bool(config.get("daily_report_target_umo")),
    )
    result = {"enabled": config.get("enabled", True), "profiles": [profile]}
    load_profiles(result)
    return result
