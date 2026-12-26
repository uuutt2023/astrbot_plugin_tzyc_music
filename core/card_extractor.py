# -*- coding: utf-8 -*-
"""从 OneBot 分享卡片（Json 段）中提取音乐小程序 URL。

用途：音乐分享卡片（网易云 / QQ 音乐小程序）在消息里只有 OneBot 的 Json 段，
message_str 里通常没有可用的链接。本模块只做“卡片 → URL”的提取和音乐域名
白名单过滤，真正的链接解析仍交给 core/ncm_parser.py。

移植自 astrbot_plugin_music_parser（MIT，uuutt2023）的 core/link_extractor.py
（fix/v0.3.15-send-pipeline 分支，v0.3.16）里的卡片提取部分，仅保留：
  - 按 meta.music / meta.detail_1 / meta.news 的顺序收集候选 URL；
  - 音乐域名白名单过滤（非音乐卡片静默丢弃，避免把所有 Json 段都当音乐卡片）；
不引入该插件的平台分发 / 下载 / 消息构造模块，也不直接 import 其代码。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

# 音乐小程序域名白名单（与 music_parser 保持一致）
_MUSIC_DOMAINS = (
    "music.163.com",  # 网易云主域
    "163cn.tv",  # 网易云短链
    "y.music.163.com",  # 网易云移动版（QQ 分享常用）
    "y.qq.com",  # QQ 音乐
    "c6.y.qq.com",  # QQ 音乐短链
)
_NETEASE_DOMAINS = ("music.163.com", "163cn.tv", "y.music.163.com")
_TENCENT_DOMAINS = ("y.qq.com", "c6.y.qq.com")


@dataclass
class CardMusicLink:
    """从卡片里提取出的一个音乐 URL。"""

    platform: str  # "netease" | "tencent"
    url: str


def _platform_of(url: str) -> str:
    text = (url or "").strip().lower()
    if not text:
        return ""
    if any(domain in text for domain in _NETEASE_DOMAINS):
        return "netease"
    if any(domain in text for domain in _TENCENT_DOMAINS):
        return "tencent"
    return ""


def _is_music_url(url: str) -> bool:
    text = (url or "").strip().lower()
    return any(domain in text for domain in _MUSIC_DOMAINS)


def _candidate_urls(meta: dict) -> list[str]:
    """从一个 meta dict 里尽可能多地抽 URL 候选。

    字段优先级（按出现概率排序）：
    1. meta.music.jumpUrl / musicUrl / shareUrl  ← 音乐小程序卡片
    2. meta.detail_1.qqdocurl / jumpUrl / url    ← 标准 miniapp 卡片
    3. meta.news.jumpUrl                         ← 公众号 / 新闻卡片
    """
    if not isinstance(meta, dict):
        return []
    candidates: list[str] = []

    music = meta.get("music") or {}
    if isinstance(music, dict):
        for key in ("jumpUrl", "musicUrl", "shareUrl"):
            value = music.get(key)
            if isinstance(value, str) and value:
                candidates.append(value)

    detail_1 = meta.get("detail_1") or {}
    if isinstance(detail_1, dict):
        for key in ("qqdocurl", "jumpUrl", "url"):
            value = detail_1.get(key)
            if isinstance(value, str) and value:
                candidates.append(value)

    news = meta.get("news") or {}
    if isinstance(news, dict):
        value = news.get("jumpUrl")
        if isinstance(value, str) and value:
            candidates.append(value)

    return candidates


def _as_card_dict(data) -> Optional[dict]:
    """把 Json 组件的 data 统一成卡片 dict（含 meta）。

    真实 AstrBot 的 Json.data 是卡片 JSON 解析后的 dict（`{"app":..., "meta":...}`）；
    不同协议端也可能给出 `{"data": "<json string>"}` 这种 OneBot 原始包装，
    这里一并兼容。解析失败返回 None。
    """
    for _ in range(3):
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                return None
            continue
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("meta"), dict):
            return data
        inner = data.get("data")
        if inner is not None and inner is not data:
            data = inner
            continue
        return data
    return None


def extract_urls_from_card_data(msg_data) -> list[str]:
    """从单个 Json 段的 data 字段中提取第一个通过白名单的音乐 URL。

    一张卡片里 meta.music 的 jumpUrl / musicUrl / shareUrl 常指向同一首歌、
    只是查询参数不同（如 ts-wakeup / uct2）。这里与 music_parser 一致，
    按优先级只取第一个，避免把一张卡片误计成多张卡片。
    """
    card = _as_card_dict(msg_data)
    if not isinstance(card, dict):
        return []
    for url in _candidate_urls(card.get("meta") or {}):
        if _is_music_url(url):
            return [url]
    return []


def extract_card_music_links(event) -> list[CardMusicLink]:
    """从事件消息链里所有 Json 段提取音乐卡片 URL。

    - 只认白名单域名（网易云 / QQ 音乐）；普通小程序、新闻、公众号卡片静默忽略；
    - 不修改事件，不触发任何网络请求。
    """
    try:
        components = event.get_messages() or []
    except Exception:
        return []
    links: list[CardMusicLink] = []
    seen: set[str] = set()
    for comp in components:
        data = getattr(comp, "data", None)
        if data is None:
            continue
        for url in extract_urls_from_card_data(data):
            platform = _platform_of(url)
            if not platform or url in seen:
                continue
            seen.add(url)
            links.append(CardMusicLink(platform=platform, url=url))
    return links
