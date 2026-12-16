#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
游戏情报日报「今日信号」→ 飞书群机器人

能力
----
1. 抓取 https://yj17671311024-ux.github.io/game-intelligence-report/ 的「今日信号」区块；
2. 解析出三个分组（新进 Top30 / 上升超过 5 位 / 新发行上榜）的产品、厂商、榜单与名次变化；
3. 两种投递方式：
   - card  : 群自定义机器人 Webhook 发「消息卡片」（零审批，最快可用）
   - image : 自建应用机器人截图 .daily-signals 区块 → 上传图片 → 以图片消息发到群
   - both  : 先发卡片再发截图（推荐）
4. --dry-run 不发送任何请求，只把卡片 JSON / 截图落到本地，便于预览与排错。

示例
----
# 只生成本地预览（不发飞书），卡片 + 截图
python daily_signal_bot.py --mode both --dry-run

# 群自定义机器人：只发卡片
python daily_signal_bot.py --mode card --webhook "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"

# 自建应用机器人：截图 + 卡片
python daily_signal_bot.py --mode both --chat-id oc_xxx

环境变量（也可以用 --env-file 从 .env 读取）
------------------------------------------------
FEISHU_WEBHOOK          群自定义机器人 Webhook 地址
FEISHU_WEBHOOK_SECRET   自定义机器人「签名校验」密钥（可选，但推荐开）
FEISHU_APP_ID           自建应用 App ID（截图模式必需）
FEISHU_APP_SECRET       自建应用 App Secret（截图模式必需）
FEISHU_CHAT_ID          目标群 chat_id，形如 oc_xxx（截图模式必需）
REPORT_URL              日报地址，默认线上地址
FEISHU_BASE_URL         飞书开放平台域名，默认 https://open.feishu.cn/open-apis
CHROME_PATH             指定 Chrome/Edge 可执行文件（截图模式，留空自动探测）

依赖：lxml + Pillow 用于解析与裁图；截图调用本机已装的 Chrome / Edge / Chromium，
     不需要额外下载 Chromium（GitHub Actions 的 ubuntu 自带 google-chrome）。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Iterable

DEFAULT_REPORT_URL = "https://yj17671311024-ux.github.io/game-intelligence-report/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) daily-signal-bot/1.0"

FEISHU_BASE = os.environ.get("FEISHU_BASE_URL", "https://open.feishu.cn/open-apis")  # Lark 国际版换成 https://open.larksuite.com/open-apis


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, flush=True)


def http_get_text(url: str, timeout: int = 30, attempts: int = 3) -> str:
    last: Exception | None = None
    for index in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, errors="replace")
        except Exception as exc:  # GitHub Pages 偶发 SSL 握手超时，重试
            last = exc
            time.sleep(1.0 * (index + 1))
    assert last is not None
    raise last


def http_post_json(url: str, payload: dict, headers: dict | None = None, timeout: int = 30) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # 飞书错误体很有价值，不要吞掉
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}\n{body}") from exc


def http_post_multipart(url: str, fields: dict[str, str], file_field: str, file_path: Path,
                        headers: dict | None = None, timeout: int = 60) -> dict:
    boundary = f"----dsh{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
        )
    ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    parts.append(
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
            f"filename=\"{file_path.name}\"\r\nContent-Type: {ctype}\r\n\r\n"
        ).encode()
    )
    parts.append(file_path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    hdrs = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_txt = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}\n{body_txt}") from exc


def load_env_file(path: str | None) -> None:
    if not path:
        return
    p = Path(path)
    if not p.exists():
        log(f"[warn] env 文件不存在：{p}")
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# --------------------------------------------------------------------------
# 解析「今日信号」
# --------------------------------------------------------------------------
@dataclass
class Product:
    name: str
    cn_name: str = ""
    studio: str = ""
    evidence: list[tuple[str, str]] = field(default_factory=list)  # [(文案, 链接)]
    point: str = ""
    store_url: str = ""          # 商店详情页（优先 Google Play）
    family: str = ""             # 玩法族群，例如 "Word / Sudoku / Brain"
    developer: str = ""
    icon_url: str = ""           # 图标 URL（优先日报站点自带 assets）
    icon_url_fallback: str = ""  # 备选图标 URL（快照里的商店图标）
    store_genre: str = ""        # 商店官方分类（榜单默认玩法校准用）
    rank: int = 0                # 榜单名次（仅榜单行使用）
    delta: str = ""              # 名次变化文案，如「↑3」「持平」「新进Top30」


@dataclass
class Group:
    title: str
    count: str
    desc: str
    products: list[Product] = field(default_factory=list)


@dataclass
class InsightProduct:
    name: str
    cn_name: str = ""
    ranks: list[str] = field(default_factory=list)   # ["GP Games 免费 #1", "↑1", ...]
    store_url: str = ""
    family: str = ""
    developer: str = ""
    icon_url: str = ""
    icon_url_fallback: str = ""
    store_genre: str = ""


@dataclass
class InsightCard:
    """「今日结论」里的一个品类卡片，例如「Puzzle 收入头部」「明天继续跟踪」。"""
    title: str
    desc: str = ""
    badge: str = ""
    products: list[InsightProduct] = field(default_factory=list)


@dataclass
class Signals:
    heading: str
    sub: str
    groups: list[Group]
    page_title: str
    page_date: str
    summary_sub: str = ""                        # 「今日结论」的副标题
    cards: list[InsightCard] = field(default_factory=list)
    charts: dict[str, list[Product]] = field(default_factory=dict)  # Puzzle 榜原始行（gpPuzzleGross/gpPuzzleFree/iosPuzzleGross）

    @property
    def total(self) -> int:
        return sum(len(g.products) for g in self.groups)

    @property
    def tomorrow(self) -> InsightCard | None:
        for card in self.cards:
            if "跟踪" in card.title:
                return card
        return None

    @property
    def segments(self) -> list[InsightCard]:
        """品类头部卡片（不含「明天继续跟踪」）。"""
        return [c for c in self.cards if "跟踪" not in c.title]

    @property
    def headline_products(self) -> list[Product]:
        """今日必看：优先取「新进 Top30」，没有再取任何一组的前三个。"""
        for group in self.groups:
            if "新进" in group.title and group.products:
                return group.products[:3]
        for group in self.groups:
            if group.products:
                return group.products[:3]
        return []


def _cls(node, name: str) -> bool:
    """class 属性按 token 精确匹配，避免 signal-group 误匹配 signal-groups。"""
    classes = (node.get("class") or "").split()
    return name in classes


def _text(node, default: str = "") -> str:
    return " ".join(node.text_content().split()) if node is not None else default


# --------------------------------------------------------------------------
# 商店详情页链接（页面里 <script id="rank-source-snapshot"> 存了每个榜单产品的
# appId / sourceUrl，正好可以直接拿到 Google Play 详情页，不用猜）
# --------------------------------------------------------------------------
def _extract_snapshot(html_text: str) -> dict:
    m = re.search(r'<script id="rank-source-snapshot" type="application/json">(.*?)</script>',
                  html_text, re.S)
    if not m:
        return {}
    try:
        data = json.loads(unescape(m.group(1)))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _build_product_index(snapshot: dict) -> dict[str, dict]:
    """产品名 → {url, family, developer, type, release, icon}；同名多榜时优先 Google Play。"""
    index: dict[str, dict] = {}
    for chart in snapshot.values():
        if not isinstance(chart, dict):
            continue
        for row in chart.get("rows") or []:
            name = (row.get("name") or "").strip()
            url = (row.get("sourceUrl") or "").strip()
            if not name or not url.startswith("http"):
                continue
            info = {
                "url": url,
                "family": (row.get("family") or "").strip(),
                "developer": (row.get("developerCn") or row.get("developer") or "").strip(),
                "type": (row.get("type") or "").strip(),
                "release": (row.get("release") or {}).get("date") or "",
                "icon": (row.get("icon") or "").strip(),
            }
            old = index.get(name)
            is_google = "play.google.com" in url
            if old is None or (is_google and "play.google.com" not in old["url"]):
                index[name] = info
    return index


def _store_search_url(name: str) -> str:
    q = urllib.parse.quote_plus(name or "")
    return f"https://play.google.com/store/search?q={q}&c=apps&hl=en_US&gl=US"


def _product_meta(name: str, index: dict[str, dict]) -> dict:
    info = index.get(name) or index.get((name or "").strip()) or {}
    if not info.get("url"):
        info = {**info, "url": _store_search_url(name)}
    return info


# --------------------------------------------------------------------------
# Puzzle / 男向 分块
# --------------------------------------------------------------------------
_MALE_HINTS = ("RPG", "SLG", "Strategy", "男向", "重度塔防", "策略塔防", "放置")
_PUZZLE_HINTS = ("Puzzle", "休闲", "Merge", "消除")


def _segment_of(card: InsightCard) -> str:
    """把品类卡片分到 all / puzzle / male 三块。"""
    if "总榜" in card.title or "全游戏" in (card.badge or ""):
        return "all"
    if card.badge == "男向":
        return "male"
    title = card.title or ""
    if any(keyword in title for keyword in _MALE_HINTS):
        return "male"
    if any(keyword in title for keyword in _PUZZLE_HINTS):
        return "puzzle"
    return "male"


def _split_cn_span(text: str) -> tuple[str, str]:
    """页面里的「中文参考：浪漫餐厅 · Microfun（柠檬微趣）」→（浪漫餐厅, Microfun（柠檬微趣））。"""
    t = (text or "").strip()
    if t.startswith("中文参考："):
        t = t[len("中文参考："):].strip()
    if "·" in t:
        left, right = t.split("·", 1)
        return left.strip(), right.strip()
    return t, ""


# 日报生成器 gameFamily() 的兜底值：名字没命中任何玩法规则时，按榜单直接填这两个默认值
# （Strategy 榜 → SLG / 4X / 生存策略；其它榜 → Physics / Logic Puzzle）。
# 这类产品实际玩法可能对不上，展示时改用商店官方分类（如「策略 / 模拟」）。
_GENERIC_FAMILIES = {"SLG / 4X / 生存策略", "Physics / Logic Puzzle"}

_GENRE_CN = {
    "Strategy": "策略", "Simulation": "模拟", "Roleplaying": "角色扮演", "Role Playing": "角色扮演",
    "Action": "动作", "Puzzle": "解谜", "Casual": "休闲", "Board": "棋盘", "Card": "卡牌",
    "Word": "文字", "Trivia": "问答", "Adventure": "冒险", "Arcade": "街机", "Racing": "竞速",
    "Sports": "体育", "Casino": "博彩", "Music": "音乐", "Education": "教育", "Educational": "教育",
    "Entertainment": "娱乐", "Family": "家庭", "Kids": "儿童",
}

_GENRE_CACHE: dict[str, str] = {}
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _genre_cn(names) -> str:
    out: list[str] = []
    for name in names or []:
        name = (name or "").strip()
        if not name or name == "Games":
            continue
        cn = _GENRE_CN.get(name, name)
        if cn not in out:
            out.append(cn)
    return " / ".join(out[:2])


def store_genre_label(product) -> str:
    """查商店官方分类并转中文：iOS 用 iTunes lookup 的 genres，GP 用商店页的 category。"""
    key = getattr(product, "store_url", "") or getattr(product, "name", "")
    if key in _GENRE_CACHE:
        return _GENRE_CACHE[key]
    label = ""
    store = getattr(product, "store_url", "") or ""
    try:
        if "apps.apple.com" in store:
            m = re.search(r"/id(\d+)", store)
            if m:
                raw = _http_get_bytes(
                    f"https://itunes.apple.com/lookup?id={m.group(1)}&country=us",
                    attempts=2, timeout=12, user_agent=_BROWSER_UA)
                results = json.loads(raw.decode("utf-8", "replace")).get("results") or []
                if results:
                    label = _genre_cn(results[0].get("genres") or [])
        elif "play.google.com" in store:
            m = re.search(r"[?&]id=([\w.]+)", store)
            if m:
                raw = _http_get_bytes(
                    f"https://play.google.com/store/apps/details?id={m.group(1)}&hl=en&gl=US",
                    attempts=2, timeout=15, user_agent=_BROWSER_UA).decode("utf-8", "replace")
                mm = re.search(r'itemprop="genre"[^>]*>\s*<div[^>]*></div>\s*<span[^>]*>([^<]+)</span>', raw)
                if not mm:
                    mm = re.search(r'itemprop="genre".{0,500}?>([A-Za-z &]+)</span>', raw, re.S)
                if mm:
                    label = _genre_cn([mm.group(1)])
    except Exception as exc:
        log(f"[warn] 商店分类查询失败（保留日报玩法）{getattr(product, 'name', '')}：{exc}")
    _GENRE_CACHE[key] = label
    return label


def enrich_store_genres(signals) -> int:
    """给「榜单默认玩法」的产品补商店分类；返回成功校准的个数。"""
    products: list = []
    for group in signals.groups:
        products.extend(group.products[:10])
    if signals.tomorrow:
        products.extend(signals.tomorrow.products[:5])
    for card in signals.segments:
        products.extend(card.products[:1])
    seen: set[str] = set()
    fixed = 0
    for product in products:
        if product.name in seen:
            continue
        seen.add(product.name)
        if (product.family or "") in _GENERIC_FAMILIES:
            label = store_genre_label(product)
            product.store_genre = label
            if label:
                fixed += 1
    return fixed


def _display_family(product) -> str:
    """卡片上展示的玩法：榜单默认玩法 → 商店分类（如「策略 / 模拟」），其余保持日报原值。"""
    family = getattr(product, "family", "") or ""
    if family in _GENERIC_FAMILIES:
        return getattr(product, "store_genre", "") or family
    return family or "—"


# ── 分群规则（2026-12-16 收紧）────────────────────────────────────────────
# Puzzle 专群 = 严格 Puzzle 机制类：
#   物理/逻辑解谜、排序/分类、方块/拼图、文字/数独、拼图/像素、路径/逃脱、找物、
#   卡牌/麻将、螺丝/硬件、黑洞/收集，以及商店分类为「解谜/棋盘/卡牌/文字/问答/拼图/分类/排序/益智」的产品。
# 明确不算 Puzzle（只进全量群）：Merge/Story/Cook、Match-3/Blast、3D Match、ASMR/Unbox、休闲/塔防。
# 男向/策略群（预留）：SLG / RPG / 放置 / 重度塔防 / 休闲策略 / Puzzle+Meta 混合 / 策略 / 角色扮演 / 动作 / 模拟。
_PUZZLE_FAMILIES = {
    "Physics / Logic Puzzle", "Sort / Jam / Queue", "Tile / Block / Woodoku",
    "Word / Sudoku / Brain", "Jigsaw / Pixel / Art", "Traffic / Route / Escape",
    "Hidden Object / Search", "Card / Mahjong / Domino", "Screw / Pin / Hardware",
    "Hole / Collect / Clean-up",
}
_PUZZLE_LABEL_TOKENS = ("解谜", "棋盘", "卡牌", "文字", "问答", "拼图", "分类", "排序", "益智", "找物")
_MALE_FAMILIES = {
    "SLG / 4X / 生存策略", "RPG / 角色收集", "放置 RPG / Idle", "重度塔防 / 策略塔防",
    "休闲策略 / 轻 SLG 入口", "Puzzle + Meta / SLG",
}
_MALE_TOKENS = ("策略", "角色扮演", "动作", "模拟", "射击", "战争", "竞技", "竞速", "体育", "博彩")


def _audience_of_family(family: str) -> str:
    """把玩法标签分成 puzzle（严格机制类）/ male（男向策略）/ all（只进全量群）。"""
    fam = (family or "").strip()
    if not fam or fam == "—":
        return "all"
    if fam in _PUZZLE_FAMILIES:
        return "puzzle"
    if fam in _MALE_FAMILIES:
        return "male"
    tokens = [t.strip() for t in re.split(r"[/／]", fam) if t.strip()]
    if any(any(k in t for k in _PUZZLE_LABEL_TOKENS) for t in tokens):
        return "puzzle"
    first = tokens[0] if tokens else fam
    if any(k in first for k in _MALE_TOKENS):
        return "male"
    return "all"


def _audience(product) -> str:
    """产品属于哪个专群：puzzle（严格 Puzzle 机制）/ male（男向策略）/ all（只进全量群）。"""
    return _audience_of_family(_display_family(product))


def parse_signals(html_text: str, base_url: str = "") -> Signals:
    from lxml import html as lxml_html

    doc = lxml_html.fromstring(html_text)
    snapshot = _extract_snapshot(html_text)
    store_index = _build_product_index(snapshot)
    icon_map = _extract_icon_map(html_text)
    icon_keys = sorted(icon_map, key=len, reverse=True)

    def resolve_icon(name: str, fallback: str) -> tuple[str, str]:
        """日报站点 assets 图标优先（同源稳定、和网页一致），商店图标做备选。"""
        norm = " ".join((name or "").split())
        key = next((k for k in icon_keys if k in norm), None)
        image = (icon_map.get(key) or {}).get("image") if key else ""
        if image:
            url = urllib.parse.urljoin(base_url, image) if base_url else image
            return url, fallback
        return fallback, ""

    boxes = [n for n in doc.xpath("//section") if _cls(n, "daily-signals")]
    if not boxes:
        raise RuntimeError("页面里没找到「今日信号」区块（section.daily-signals），页面结构可能改版了")
    box = boxes[0]

    heading = _text(box.find("h2")) or "今日信号"
    sub = ""
    for child in box:
        if child.tag == "p" and _cls(child, "sub"):
            sub = _text(child)
            break

    groups: list[Group] = []
    for node in box.xpath(".//section"):
        if not _cls(node, "signal-group"):
            continue
        header = node.find("header")
        title = _text(header.find("h3")) if header is not None else ""
        desc = ""
        count = ""
        if header is not None:
            span = header.find("span")
            count = _text(span)
            for child in header:
                if child.tag == "p":
                    desc = _text(child)
                    break

        products: list[Product] = []
        for art in node.xpath(".//article"):
            if not _cls(art, "signal-product"):
                continue
            strong = art.find(".//strong")
            name = _text(strong)
            if not name:
                continue

            cn_name, studio = "", ""
            text_box = None
            for div in art.xpath("./div"):
                if _cls(div, "mini-product-text"):
                    text_box = div
                    break
            if text_box is not None:
                spans = [_text(s) for s in text_box.xpath("./span")]
                spans = [s for s in spans if s]
                if spans:
                    studio = spans[-1]
                if len(spans) > 1:
                    cn_name = spans[0]

            evidence: list[tuple[str, str]] = []
            for div in art.xpath("./div"):
                if _cls(div, "signal-evidence"):
                    for a in div.xpath(".//a"):
                        evidence.append((_text(a), a.get("href") or ""))

            point = ""
            for p in art.xpath("./p"):
                if _cls(p, "signal-point"):
                    point = _text(p)
                    break

            meta = _product_meta(name, store_index)
            icon_url, icon_alt = resolve_icon(name, meta.get("icon", ""))
            products.append(Product(name=name, cn_name=cn_name, studio=studio,
                                    evidence=evidence, point=point,
                                    store_url=meta.get("url", ""),
                                    family=meta.get("family", ""),
                                    developer=meta.get("developer", ""),
                                    icon_url=icon_url,
                                    icon_url_fallback=icon_alt))

        groups.append(Group(title=title, count=count, desc=desc, products=products))

    # 「今日结论」面板 = 今日信号 + 若干品类卡片（最后一张是「明天继续跟踪」）
    summary = next((a for a in box.iterancestors()
                    if a.tag == "section" and a.get("id") == "summary"), None)
    summary_sub = ""
    cards: list[InsightCard] = []
    if summary is not None:
        for p in summary.xpath("./p"):
            if _cls(p, "sub"):
                summary_sub = _text(p)
                break
        for card_node in summary.xpath(".//article"):
            if not _cls(card_node, "insight-card"):
                continue
            head = next((d for d in card_node.xpath("./div") if _cls(d, "insight-card-head")), None)
            title = desc = badge = ""
            if head is not None:
                title = _text(head.find(".//h3"))
                for p in head.xpath(".//p"):
                    desc = _text(p)
                    break
                spans = head.xpath("./span")
                badge = _text(spans[0]) if spans else ""
            if not title:
                continue
            products: list[InsightProduct] = []
            for art in card_node.xpath(".//article"):
                if not _cls(art, "mini-product"):
                    continue
                name = _text(art.find(".//strong"))
                if not name:
                    continue
                cn_name = ""
                text_box = next((d for d in art.xpath("./div") if _cls(d, "mini-product-text")), None)
                if text_box is not None:
                    cn_name, _dev = _split_cn_span(_text(text_box.find("./span")))
                    if not cn_name:
                        cn_name = ""
                ranks: list[str] = []
                for div in art.xpath("./div"):
                    if _cls(div, "mini-ranks"):
                        ranks = [t for t in (_text(s) for s in div.xpath("./span")) if t]
                meta = _product_meta(name, store_index)
                icon_url, icon_alt = resolve_icon(name, meta.get("icon", ""))
                products.append(InsightProduct(name=name, cn_name=cn_name, ranks=ranks,
                                               store_url=meta.get("url", ""),
                                               family=meta.get("family", ""),
                                               developer=meta.get("developer", ""),
                                               icon_url=icon_url,
                                               icon_url_fallback=icon_alt))
            cards.append(InsightCard(title=title, desc=desc, badge=badge, products=products))

    page_title = _text(doc.find(".//h1")) or _text(doc.find(".//title"))
    page_date = ""
    for node in doc.xpath("//div[contains(@class,'meta')]//div[contains(@class,'date')]"):
        page_date = _text(node)
        if page_date:
            break

    # Puzzle 榜原始行（用于 Puzzle 专群的「榜单 Top10」卡片）
    charts: dict[str, list[Product]] = {}
    for chart_key in ("gpPuzzleGross", "gpPuzzleFree", "iosPuzzleGross"):
        items: list[Product] = []
        for row in (snapshot.get(chart_key) or {}).get("rows") or []:
            name = (row.get("name") or "").strip()
            if not name:
                continue
            meta = _product_meta(name, store_index)
            icon_url, icon_alt = resolve_icon(name, meta.get("icon", ""))
            items.append(Product(
                name=name, studio=meta.get("developer", ""),
                store_url=meta.get("url", ""),
                family=(row.get("family") or "").strip(),
                developer=meta.get("developer", ""),
                icon_url=icon_url, icon_url_fallback=icon_alt,
                rank=int(row.get("rank") or 0), delta=(row.get("delta") or "").strip(),
            ))
        charts[chart_key] = items

    return Signals(heading=heading, sub=sub, groups=groups,
                   page_title=page_title, page_date=page_date,
                   summary_sub=summary_sub, cards=cards, charts=charts)


# --------------------------------------------------------------------------
# 消息卡片
# --------------------------------------------------------------------------
def _month_day(page_date: str) -> str:
    """'2026-12-10' -> '12月10日'；解析不了就原样返回。"""
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(page_date.strip(), fmt)
            return f"{dt.month}月{dt.day}日"
        except ValueError:
            continue
    return page_date.strip()


def _md_escape(text: str) -> str:
    return text.replace("[", "［").replace("]", "］")


def _product_link(name: str, url: str) -> str:
    """产品名做成可点的商店链接（飞书 lark_md 支持 [文字](链接)）。"""
    label = _md_escape(name)
    return f"[{label}]({url})" if url else f"**{label}**"


def _count_num(text: str) -> int:
    m = re.search(r"\d+", text or "")
    return int(m.group()) if m else 0


def _compact_evidence(evidence: list[tuple[str, str]]) -> str:
    """把「GP Games 免费 · #38 → #25」「商店发行 2026-11-29 · 11 天」压成「#38 → #25」「11 天」。"""
    parts: list[str] = []
    for text, _url in evidence:
        t = (text or "").strip()
        if "#" in t:
            parts.append(t[t.index("#"):].strip())
        elif "天" in t:
            parts.append(t.split("·")[-1].strip())
    return " · ".join(p for p in parts if p)


def _compact_rank(ranks: list[str], first_only: bool = False) -> str:
    """把品类卡片里的「GP Games 免费 #1」「↑1」压成「#1 ↑1」；first_only 只保留第一个名次。"""
    out: list[str] = []
    for rank in ranks:
        r = (rank or "").strip()
        if not r:
            continue
        if "#" in r:
            r = r[r.index("#"):].strip()
        elif not any(k in r for k in ("↑", "↓", "新进", "持平", "—")):
            continue
        if r not in out:
            out.append(r)
    if first_only:
        return out[0] if out else ""
    return " ".join(out[:2])


def _primary_rank(ranks: list[str], badge: str) -> str:
    """品类卡片里一个产品可能同时出现在多个榜；按卡片标签优先取对应榜的名次。"""
    texts = [r.strip() for r in ranks if r and r.strip()]

    def compact(text: str) -> str:
        return text[text.index("#"):].strip() if "#" in text else ""

    candidates = [compact(t) for t in texts if "#" in t]
    if not candidates:
        return ""
    for keyword in ("收入", "免费"):
        if keyword in (badge or ""):
            for text in texts:
                if keyword in text and "#" in text:
                    return compact(text)
    return candidates[0]


def _sub_short(sub: str) -> str:
    """副标题里只留对比口径，比如「对比 2026-12-09（12/09 07:35 抓取）」。"""
    for part in (sub or "").split("|"):
        part = part.strip()
        if "对比" in part:
            return part
    return (sub or "").strip()


def _div(content: str) -> dict:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content}}


def _footer_elements(report_url: str, stamp: str, footer_note: str) -> list[dict]:
    elements: list[dict] = [{
        "tag": "note",
        "elements": [{
            "tag": "lark_md",
            "content": f"📄 [打开完整日报（今日结论）]({report_url}#summary)　🕘 生成于 {stamp}",
        }],
    }]
    if footer_note:
        elements.append({"tag": "note",
                         "elements": [{"tag": "lark_md", "content": footer_note}]})
    elements.append({
        "tag": "action",
        "actions": [{
            "tag": "button",
            "text": {"tag": "plain_text", "content": "打开完整日报"},
            "type": "primary",
            "url": f"{report_url}#summary",
        }],
    })
    return elements


def _card(header_title: str, template: str, elements: list[dict]) -> dict:
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": template,
                   "title": {"tag": "plain_text", "content": header_title}},
        "elements": elements,
    }


def build_brief_card(signals: Signals, report_url: str, max_per_group: int = 3,
                     footer_note: str = "") -> dict:
    """精简版卡片：只列今日信号三个分组（每组前 N 款）+ 链接，适合「只看变化」。"""
    date_label = _month_day(signals.page_date)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    elements: list[dict] = []
    counts = " · ".join(
        f"{g.title} {_count_num(g.count)}" for g in signals.groups if _count_num(g.count)
    )
    summary = f"**今日信号 {signals.total} 条**" + (f"｜{counts}" if counts else "")
    if signals.sub:
        summary += f"\n🗂 {_sub_short(signals.sub)}"
    elements.append(_div(summary))

    for group in signals.groups:
        if not group.products:
            continue
        lines: list[str] = [f"**{group.title}**　{group.count}"]
        if group.desc:
            lines.append(group.desc)
        shown = group.products[:max_per_group] if max_per_group > 0 else group.products
        for product in shown:
            line = f"· {_product_link(product.name, product.store_url)}"
            evidence = _compact_evidence(product.evidence)
            if evidence:
                line += f"　{evidence}"
            lines.append(line)
        rest = len(group.products) - len(shown)
        if rest > 0:
            lines.append(f"· …另 {rest} 款，见完整日报")
        elements.append(_div("\n".join(lines)))
        elements.append({"tag": "hr"})

    if elements and elements[-1].get("tag") == "hr":
        elements.pop()
    elements.extend(_footer_elements(report_url, stamp, footer_note))
    return _card(f"🎮 今日信号 · {date_label}｜{signals.total} 条", "turquoise", elements)


def build_digest_card(signals: Signals, report_url: str, max_per_group: int = 3,
                      footer_note: str = "") -> dict:
    """完整版卡片（默认）：今日信号 + 明日跟踪 + 品类头部速览，即「今日结论」的浓缩。"""
    date_label = _month_day(signals.page_date)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    elements: list[dict] = []
    counts = " · ".join(
        f"{g.title} {_count_num(g.count)}" for g in signals.groups if _count_num(g.count)
    )
    summary = f"**今日信号 {signals.total} 条**" + (f"｜{counts}" if counts else "")
    if signals.sub:
        summary += f"\n🗂 {_sub_short(signals.sub)}"
    elements.append(_div(summary))

    headline = signals.headline_products
    if headline:
        items = "、".join(
            f"{_product_link(p.name, p.store_url)}（{_compact_evidence(p.evidence) or '—'}）"
            for p in headline
        )
        elements.append(_div(f"👉 **今日必看**：{items}"))
    elements.append({"tag": "hr"})

    for group in signals.groups:
        if not group.products:
            continue
        lines: list[str] = [f"**{group.title}**　{group.count}"]
        if group.desc:
            lines.append(group.desc)
        shown = group.products[:max_per_group] if max_per_group > 0 else group.products
        for product in shown:
            line = f"· {_product_link(product.name, product.store_url)}"
            evidence = _compact_evidence(product.evidence)
            if evidence:
                line += f"　{evidence}"
            lines.append(line)
        rest = len(group.products) - len(shown)
        if rest > 0:
            lines.append(f"· …另 {rest} 款，见完整日报")
        elements.append(_div("\n".join(lines)))
        elements.append({"tag": "hr"})

    tomorrow = signals.tomorrow
    if tomorrow and tomorrow.products:
        lines = ["**👀 明天继续跟踪**"]
        for product in tomorrow.products[:5]:
            rank = _compact_rank(product.ranks)
            lines.append(f"· {_product_link(product.name, product.store_url)}"
                         + (f"　{rank}" if rank else ""))
        elements.append(_div("\n".join(lines)))
        elements.append({"tag": "hr"})

    segments = [c for c in signals.segments if c.products]
    if segments:
        buckets: dict[str, list[InsightCard]] = {"all": [], "puzzle": [], "male": []}
        for card in segments:
            buckets[_segment_of(card)].append(card)

        def segment_lines(cards: list[InsightCard]) -> list[str]:
            lines = []
            for card in cards:
                product = card.products[0]
                rank = _primary_rank(product.ranks, card.badge)
                lines.append(f"**{_md_escape(card.title)}**　"
                             f"{_product_link(product.name, product.store_url)}"
                             + (f" {rank}" if rank else ""))
            return lines

        lines = ["**📊 全游戏免费总榜雷达**"]
        if buckets["all"]:
            card = buckets["all"][0]
            product = card.products[0]
            rank = _primary_rank(product.ranks, card.badge)
            lines = ["**📊 全游戏免费总榜雷达**　"
                     + _product_link(product.name, product.store_url)
                     + (f" {rank}" if rank else "")]
            elements.append(_div("\n".join(lines)))
        if buckets["puzzle"]:
            elements.append(_div("\n".join(["**🧩 Puzzle / 休闲 品类头部**"]
                                           + segment_lines(buckets["puzzle"]))))
        if buckets["male"]:
            elements.append(_div("\n".join(["**⚔️ 男向 / 策略 品类头部**"]
                                           + segment_lines(buckets["male"]))))

    if elements and elements[-1].get("tag") == "hr":
        elements.pop()
    elements.extend(_footer_elements(report_url, stamp, footer_note))
    return _card(f"🎮 游戏情报日报 · {date_label}｜今日结论", "blue", elements)


def _md(content: str) -> dict:
    """卡片 JSON 2.0 的富文本组件。"""
    return {"tag": "markdown", "content": content}


def _feishu_table(columns: list[dict], rows: list[dict], row_height: str = "low") -> dict:
    """卡片 JSON 2.0 的表格组件（单卡最多 5 个，每页最多 10 行）。"""
    return {
        "tag": "table",
        "page_size": max(1, min(10, len(rows))),
        "row_height": row_height,
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "text_color": "grey",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": rows,
    }


PRODUCT_COLUMNS = [
    {"name": "product", "display_name": "产品", "data_type": "lark_md", "width": "46%"},
    {"name": "family", "display_name": "玩法", "data_type": "text", "width": "36%"},
    {"name": "change", "display_name": "变化", "data_type": "text", "width": "18%",
     "horizontal_align": "right"},
]
PRODUCT_COLUMNS_ICON = [
    {"name": "icon", "display_name": "图标", "data_type": "markdown", "width": "10%",
     "horizontal_align": "center"},
    {"name": "product", "display_name": "产品", "data_type": "lark_md", "width": "48%"},
    {"name": "family", "display_name": "玩法", "data_type": "text", "width": "28%"},
    {"name": "change", "display_name": "变化", "data_type": "text", "width": "14%",
     "horizontal_align": "right"},
]
SEGMENT_COLUMNS = [
    {"name": "category", "display_name": "品类", "data_type": "text", "width": "34%"},
    {"name": "product", "display_name": "头部产品", "data_type": "lark_md", "width": "50%"},
    {"name": "rank", "display_name": "名次", "data_type": "text", "width": "16%",
     "horizontal_align": "right"},
]
SEGMENT_COLUMNS_ICON = [
    {"name": "icon", "display_name": "图标", "data_type": "markdown", "width": "10%",
     "horizontal_align": "center"},
    {"name": "product", "display_name": "头部产品", "data_type": "lark_md", "width": "50%"},
    {"name": "category", "display_name": "品类", "data_type": "text", "width": "26%"},
    {"name": "rank", "display_name": "名次", "data_type": "text", "width": "14%",
     "horizontal_align": "right"},
]


def _product_cell(name: str, cn_name: str, url: str) -> str:
    label = _md_escape(name) + (f"（{_md_escape(cn_name)}）" if cn_name else "")
    return f"[{label}]({url})" if url else f"**{label}**"


def _icon_cell(icons: dict[str, str] | None, name: str) -> str:
    key = (icons or {}).get(name, "")
    return f"![icon]({key})" if key else ""


def _segment_rows(cards: list[InsightCard], icons, columns: list[dict],
                  row_height: str) -> dict:
    rows = []
    for card in cards:
        product = card.products[0]
        row = {
            "category": _md_escape(card.title),
            "product": _product_cell(product.name, product.cn_name, product.store_url),
            "rank": _primary_rank(product.ranks, card.badge) or "—",
        }
        if icons is not None:
            row["icon"] = _icon_cell(icons, product.name)
        rows.append(row)
    return _feishu_table(columns, rows, row_height=row_height)


def build_table_card(signals: Signals, report_url: str, footer_note: str = "",
                     icons: dict[str, str] | None = None, view: str = "all") -> dict:
    """表格版卡片（卡片 JSON 2.0）。

    view="all"    全量：今日信号 + 明日跟踪 + 全榜 + Puzzle/男向 品类表（主群）
    view="puzzle" 只发 Puzzle / 休闲 相关内容（Puzzle 专群）
    view="male"   只发男向 / 策略 相关内容

    icons: {产品名: 飞书 image_key}，传了就在表格第一列加图标。
    """
    date_label = _month_day(signals.page_date)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    row_height = "auto" if icons else "low"
    product_columns = PRODUCT_COLUMNS_ICON if icons else PRODUCT_COLUMNS
    segment_columns = SEGMENT_COLUMNS_ICON if icons else SEGMENT_COLUMNS
    filtered = view in ("puzzle", "male")

    def keep(product) -> bool:
        return (not filtered) or _audience(product) == view

    groups: list[Group] = []
    for group in signals.groups:
        products = [p for p in group.products if keep(p)]
        if products:
            groups.append(Group(title=group.title, count=f"{len(products)} 款",
                                desc=group.desc, products=products))
    total = sum(len(g.products) for g in groups)

    elements: list[dict] = []
    counts = " · ".join(f"{g.title} {len(g.products)}" for g in groups)
    label = {"puzzle": "Puzzle 侧信号", "male": "男向信号"}.get(view, "今日信号")
    summary = f"**{label} {total} 条**" + (f"｜{counts}" if counts else "")
    sub = _sub_short(signals.sub)
    if sub:
        summary += f"\n<font color='grey'>{_md_escape(sub)}｜点产品名进商店</font>"
    elements.append(_md(summary))

    for group in groups:
        rows = []
        for product in group.products[:10]:
            row = {
                "product": _product_cell(product.name, product.cn_name, product.store_url),
                "family": _display_family(product),
                "change": _compact_evidence(product.evidence) or "—",
            }
            if icons is not None:
                row["icon"] = _icon_cell(icons, product.name)
            rows.append(row)
        elements.append(_md(f"**{group.title}**（{group.count}）"))
        elements.append(_feishu_table(product_columns, rows, row_height=row_height))

    tomorrow = signals.tomorrow
    tomorrow_products = [p for p in (tomorrow.products if tomorrow else []) if keep(p)]
    if tomorrow_products:
        lines = ["**👀 明天继续跟踪**"]
        for product in tomorrow_products[:5]:
            rank = _compact_rank(product.ranks)
            lines.append(f"· {_product_link(product.name, product.store_url)}"
                         f"　<font color='grey'>{_md_escape(_display_family(product))}</font>"
                         + (f"　{rank}" if rank else ""))
        elements.append(_md("\n".join(lines)))

    segments = [c for c in signals.segments if c.products]
    buckets: dict[str, list[InsightCard]] = {"all": [], "puzzle": [], "male": []}
    for card in segments:
        buckets[_segment_of(card)].append(card)

    def radar_line(cards: list[InsightCard]) -> str:
        parts: list[str] = []
        for card in cards:
            for product in card.products:
                if not keep(product):
                    continue
                rank = _primary_rank(product.ranks, card.badge)
                parts.append(f"{_product_link(product.name, product.store_url)}"
                             f"<font color='grey'> {_md_escape(_display_family(product))}</font>"
                             + (f" {rank}" if rank else ""))
        return ("**📊 全游戏免费总榜**　" + "｜".join(parts[:3])) if parts else ""

    line = radar_line(buckets["all"])
    if line:
        elements.append(_md(line))

    if filtered:
        cards = buckets[view]
        if view == "puzzle":  # Puzzle 专群的榜单信息由第二张「Puzzle 榜单 Top10」卡承担，这里不再放品类头部
            cards = []
        if cards:
            title = "🧩 Puzzle 品类头部" if view == "puzzle" else "⚔️ 男向 / 策略 品类头部"
            elements.append(_md(f"**{title}**"))
            elements.append(_segment_rows(cards, icons, segment_columns, row_height))
    else:
        for key, title in (("puzzle", "🧩 Puzzle / 休闲 品类头部"),
                           ("male", "⚔️ 男向 / 策略 品类头部")):
            cards = buckets[key]
            if not cards:
                continue
            elements.append(_md(f"**{title}**"))
            elements.append(_segment_rows(cards, icons, segment_columns, row_height))

    elements.append(_md(
        f"<font color='grey'>📄 [打开完整日报（今日结论）]({report_url}#summary)　🕘 生成于 {stamp}</font>"
    ))
    if footer_note:
        elements.append(_md(footer_note))
    elements.append({
        "tag": "button",
        "type": "primary_filled",
        "text": {"tag": "plain_text", "content": "打开完整日报"},
        "behaviors": [{"type": "open_url", "default_url": f"{report_url}#summary"}],
    })

    header_title = {
        "puzzle": f"🧩 Puzzle 情报日报 · {date_label}",
        "male": f"⚔️ 男向 情报日报 · {date_label}",
    }.get(view, f"🎮 游戏情报日报 · {date_label}｜今日结论")
    template = {"puzzle": "turquoise", "male": "orange"}.get(view, "blue")
    return {
        "schema": "2.0",
        "config": {"width_mode": "fill"},
        "header": {"template": template,
                   "title": {"tag": "plain_text", "content": header_title}},
        "body": {"elements": elements},
    }


BOARD_COLUMNS = [
    {"name": "product", "display_name": "产品", "data_type": "lark_md", "width": "48%"},
    {"name": "family", "display_name": "玩法", "data_type": "text", "width": "30%"},
    {"name": "change", "display_name": "名次", "data_type": "text", "width": "22%",
     "horizontal_align": "right"},
]
BOARD_COLUMNS_ICON = [
    {"name": "icon", "display_name": "图标", "data_type": "markdown", "width": "10%",
     "horizontal_align": "center"},
    {"name": "product", "display_name": "产品", "data_type": "lark_md", "width": "44%"},
    {"name": "family", "display_name": "玩法", "data_type": "text", "width": "28%"},
    {"name": "change", "display_name": "名次", "data_type": "text", "width": "18%",
     "horizontal_align": "right"},
]
MECH_COLUMNS = [
    {"name": "mech", "display_name": "机制", "data_type": "lark_md", "width": "22%"},
    {"name": "tops", "display_name": "头部产品", "data_type": "lark_md", "width": "48%"},
    {"name": "rank", "display_name": "名次变化", "data_type": "text", "width": "30%"},
]
MECH_COLUMNS_ICON = [
    {"name": "icon", "display_name": "图标", "data_type": "markdown", "width": "9%",
     "horizontal_align": "center"},
    {"name": "mech", "display_name": "机制", "data_type": "lark_md", "width": "19%"},
    {"name": "tops", "display_name": "头部产品", "data_type": "lark_md", "width": "46%"},
    {"name": "rank", "display_name": "名次变化", "data_type": "text", "width": "26%"},
]
_PUZZLE_CHARTS = (
    ("gpPuzzleGross", "Google Play Puzzle 收入榜 Top10", "GP收入"),
    ("gpPuzzleFree", "Google Play Puzzle 免费榜 Top10", "GP免费"),
    ("iosPuzzleGross", "iOS Puzzle 收入榜 Top10", "iOS"),
)
_FAMILY_SHORT = {
    "Physics / Logic Puzzle": "物理 / 逻辑",
    "Sort / Jam / Queue": "排序 / 分类",
    "Tile / Block / Woodoku": "方块 / 拼图",
    "Word / Sudoku / Brain": "文字 / 数独",
    "Jigsaw / Pixel / Art": "拼图 / 像素",
    "Traffic / Route / Escape": "路径 / 逃脱",
    "Hidden Object / Search": "找物",
    "Card / Mahjong / Domino": "卡牌 / 麻将",
    "Screw / Pin / Hardware": "螺丝 / 硬件",
    "Hole / Collect / Clean-up": "黑洞 / 收集",
}
_SIGNAL_KIND_ORDER = ("新进", "上升", "新发行")


def _mech_key(family: str) -> str:
    """机制分组归一：商店分类的「解谜 / 休闲」「解谜 / 动作」并到「解谜」。"""
    fam = (family or "").strip()
    if fam.startswith("解谜"):
        return "解谜"
    return _FAMILY_SHORT.get(fam, fam)


def _delta_text(delta: str) -> str:
    d = (delta or "").strip()
    if not d or d == "持平":
        return "—"
    if "新进" in d:
        return "新进"
    return d


def _signal_kind(title: str) -> str:
    if "新进" in title:
        return "新进"
    if "上升" in title:
        return "上升"
    if "新发行" in title:
        return "新发行"
    return title


def _delta_num(text: str) -> int:
    m = re.search(r"↑\s*(\d+)", text or "")
    return int(m.group(1)) if m else 0


def _kind_rank(kind: str) -> int:
    return _SIGNAL_KIND_ORDER.index(kind) if kind in _SIGNAL_KIND_ORDER else 9


def _puzzle_signal_rows(signals: Signals) -> list[dict]:
    """严格 Puzzle 信号：按产品去重，类型优先级 新进 → 上升(幅度降序) → 新发行。"""
    entries: dict[str, dict] = {}
    for group in signals.groups:
        kind = _signal_kind(group.title)
        for product in group.products:
            if _audience(product) != "puzzle":
                continue
            entry = entries.setdefault(product.name, {"product": product, "kinds": [], "change": ""})
            if kind not in entry["kinds"]:
                entry["kinds"].append(kind)
            if not entry["change"]:
                entry["change"] = _compact_evidence(product.evidence)
    rows = []
    for entry in entries.values():
        entry["kinds"].sort(key=_kind_rank)
        entry["primary"] = entry["kinds"][0]
        rows.append(entry)
    rows.sort(key=lambda r: (_kind_rank(r["primary"]),
                             -_delta_num(r["change"]) if r["primary"] == "上升" else 0))
    return rows


def build_puzzle_daily_card(signals: Signals, report_url: str, footer_note: str = "",
                            icons: dict[str, str] | None = None) -> dict:
    """Puzzle 专群单卡（最多 5 张表）：
    ① 变动较大的 Puzzle 产品（信号去重，按新进/上升幅度/新发行排序）
    ② Google Play Puzzle 收入榜 Top10 ③ Google Play Puzzle 免费榜 Top10 ④ iOS Puzzle 收入榜 Top10
    ⑤ 各机制头部与排名变化（三榜合并，每机制取排名最好的 2 款）
    + 明日跟踪 / 全榜 Puzzle 文字行。
    """
    date_label = _month_day(signals.page_date)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    row_height = "auto" if icons else "low"
    p_columns = PRODUCT_COLUMNS_ICON if icons else PRODUCT_COLUMNS
    b_columns = BOARD_COLUMNS_ICON if icons else BOARD_COLUMNS

    signal_rows = _puzzle_signal_rows(signals)
    kind_counts = {k: 0 for k in _SIGNAL_KIND_ORDER}
    for r in signal_rows:
        if r["primary"] in kind_counts:
            kind_counts[r["primary"]] += 1

    chart_rows: list[tuple[str, str, list[Product]]] = []
    for key, title, tag in _PUZZLE_CHARTS:
        rows = [p for p in signals.charts.get(key, []) if p.rank and _audience(p) == "puzzle"]
        rows.sort(key=lambda p: p.rank)
        chart_rows.append((title, tag, rows))
    total_board = len({p.name for _t, _tag, rows in chart_rows for p in rows})

    # 各机制：三榜合并；同名产品取排名最好的那条；每机制取 Top2
    mech: dict[str, dict[str, dict]] = {}
    for key, _title, tag in _PUZZLE_CHARTS:
        for p in [x for x in signals.charts.get(key, []) if x.rank and _audience(x) == "puzzle"]:
            short = _mech_key(_display_family(p))
            bucket = mech.setdefault(short, {})
            cur = bucket.get(p.name)
            if cur is None or p.rank < cur["product"].rank:
                bucket[p.name] = {"product": p, "tag": tag}
    mech_rows = []
    for short, best in mech.items():
        tops = sorted(best.values(), key=lambda it: it["product"].rank)[:2]
        mech_rows.append((short, len(best), tops))
    mech_rows.sort(key=lambda r: -r[1])

    elements: list[dict] = []
    summary = (f"**Puzzle 侧信号 {len(signal_rows)} 款**（新进 {kind_counts['新进']} · 上升 {kind_counts['上升']}"
               f" · 新发行 {kind_counts['新发行']}）｜**三榜严格 Puzzle {total_board} 款**")
    sub = _sub_short(signals.sub)
    summary += (f"\n<font color='grey'>{_md_escape(sub) if sub else ''}｜"
                "已剔除 Merge、Match-3、3D 匹配、Puzzle+Meta 混合、休闲、塔防</font>")
    elements.append(_md(summary))

    # ① 变动较大的 Puzzle 产品
    if signal_rows:
        elements.append(_md("**🚀 变动较大的 Puzzle 产品**（新进 / 上升 / 新发行，按变动幅度排）"))
        rows = []
        for entry in signal_rows[:10]:
            p = entry["product"]
            kinds = " / ".join(entry["kinds"])
            change = f"{kinds} · {entry['change']}" if entry["change"] else kinds
            row = {
                "product": _product_cell(p.name, p.cn_name, p.store_url),
                "family": _md_escape(_display_family(p)),
                "change": change,
            }
            if icons is not None:
                row["icon"] = _icon_cell(icons, p.name)
            rows.append(row)
        elements.append(_feishu_table(p_columns, rows, row_height=row_height))
        if len(signal_rows) > 10:
            elements.append(_md(f"<font color='grey'>…另有 {len(signal_rows) - 10} 款 Puzzle 信号，见完整日报</font>"))

    # ②③④ 三张榜：卡片里只放 Top3，第 4-10 名折叠展开（点开再看，避免卡片太长）
    for title, _tag, rows in chart_rows:
        if not rows:
            continue
        elements.append(_md(f"**📊 {title}**"))
        trows = []
        for p in rows[:3]:
            row = {
                "product": _product_cell(p.name, "", p.store_url),
                "family": _md_escape(_display_family(p)),
                "change": f"#{p.rank} {_delta_text(p.delta)}".strip(),
            }
            if icons is not None:
                row["icon"] = _icon_cell(icons, p.name)
            trows.append(row)
        elements.append(_feishu_table(b_columns, trows, row_height=row_height))
        rest = rows[3:10]
        if rest:
            short_title = title.replace(" Top10", "")
            lines = []
            for idx, p in enumerate(rest, start=4):
                lines.append(
                    f"{idx}. {_product_link(p.name, p.store_url)}　"
                    f"<font color='grey'>{_md_escape(_display_family(p))} · "
                    f"#{p.rank} {_delta_text(p.delta)}</font>"
                )
            elements.append({
                "tag": "collapsible_panel",
                "expanded": False,
                "header": {
                    "title": {"tag": "markdown",
                              "content": f"**展开 {short_title} 第 4–10 名（{len(rest)} 款）**"},
                    "vertical_align": "center",
                    "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined",
                             "color": "", "size": "16px 16px"},
                    "icon_position": "right",
                    "icon_expanded_angle": -180,
                },
                "border": {"color": "grey", "corner_radius": "5px"},
                "vertical_spacing": "8px",
                "padding": "8px 8px 8px 8px",
                "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
            })

    # ⑤ 各机制头部与排名变化：一行一个机制，图标 + 头部产品 + 名次变化，次席放小字
    if mech_rows:
        elements.append(_md("**🧩 各机制头部与排名变化**（三榜合并，每机制取排名最好的 2 款）"))
        m_columns = MECH_COLUMNS_ICON if icons else MECH_COLUMNS
        mrows = []
        for short, count, tops in mech_rows[:10]:
            first = tops[0]
            p0 = first["product"]
            tops_cell = _product_link(p0.name, p0.store_url)
            if len(tops) > 1:
                p2 = tops[1]["product"]
                tops_cell += (f"\n<font color='grey'>次席：{_product_link(p2.name, p2.store_url)} "
                              f"#{p2.rank} {_delta_text(p2.delta)} · {tops[1]['tag']}</font>")
            row = {
                "mech": f"**{_md_escape(short)}**\n<font color='grey'>{count} 款</font>",
                "tops": tops_cell,
                "rank": f"#{p0.rank} {_delta_text(p0.delta)} · {first['tag']}",
            }
            if icons is not None:
                row["icon"] = _icon_cell(icons, p0.name)
            mrows.append(row)
        elements.append(_feishu_table(m_columns, mrows, row_height=row_height))

    # 明日跟踪 + 全榜 Puzzle（文字行）
    extras: list[str] = []
    tm = [p for p in (signals.tomorrow.products if signals.tomorrow else []) if _audience(p) == "puzzle"]
    if tm:
        extras.append("**👀 明日跟踪**　" + "｜".join(
            f"{_product_link(p.name, p.store_url)} "
            f"<font color='grey'>{_md_escape(_display_family(p))} {_compact_rank(p.ranks)}</font>".strip()
            for p in tm[:5]))
    radar = []
    for card_item in signals.segments:
        if _segment_of(card_item) != "all":
            continue
        for p in card_item.products:
            if _audience(p) == "puzzle":
                radar.append(f"{_product_link(p.name, p.store_url)} "
                             f"<font color='grey'>{_md_escape(_display_family(p))}</font>")
    if radar:
        extras.append("**📊 全游戏免费总榜里的 Puzzle**　" + "｜".join(radar[:3]))
    if extras:
        elements.append(_md("\n".join(extras)))

    elements.append(_md(
        f"<font color='grey'>📄 [打开完整日报（今日结论）]({report_url}#summary)　🕘 生成于 {stamp}</font>"
    ))
    if footer_note:
        elements.append(_md(footer_note))
    elements.append({
        "tag": "button",
        "type": "primary_filled",
        "text": {"tag": "plain_text", "content": "打开完整日报"},
        "behaviors": [{"type": "open_url", "default_url": f"{report_url}#summary"}],
    })
    return {
        "schema": "2.0",
        "config": {"width_mode": "fill"},
        "header": {"template": "turquoise",
                   "title": {"tag": "plain_text", "content": f"🧩 Puzzle 日报 · {date_label}｜信号 · 榜单 · 机制"}},
        "body": {"elements": elements},
    }


def build_card(signals: Signals, report_url: str, max_per_group: int = 3,
               footer_note: str = "", template: str = "table",
               icons: dict[str, str] | None = None, view: str = "all") -> dict:
    if template == "table":
        return build_table_card(signals, report_url, footer_note=footer_note,
                                icons=icons, view=view)
    builder = build_brief_card if template == "brief" else build_digest_card
    return builder(signals, report_url, max_per_group=max_per_group, footer_note=footer_note)


def build_mention_text(signals: Signals) -> str:
    """可 @所有人 的纯文本提醒（可选，默认不发，避免每天 @ 全员）。"""
    date_label = _month_day(signals.page_date)
    parts = [f"{g.title} {_count_num(g.count)} 款" for g in signals.groups if _count_num(g.count)]
    headline = "、".join(
        f"{p.name}（{_compact_evidence(p.evidence) or '—'}）" for p in signals.headline_products[:3]
    )
    text = f"游戏情报日报（{date_label}）已更新：今日信号 {signals.total} 条"
    if parts:
        text += f"（{' · '.join(parts)}）"
    if headline:
        text += f"。今天优先看：{headline}"
    return f'<at user_id="all">所有人</at> {text}'


def build_reminder_text(signals: Signals) -> str:
    """纯文本版预览（dry-run 时打印，方便快速核对文案）。"""
    date_label = _month_day(signals.page_date)
    lines = [f"【今日结论 · {date_label}】今日信号 {signals.total} 条"]
    for group in signals.groups:
        if not group.products:
            continue
        names = "、".join(p.name for p in group.products[:5])
        lines.append(f"{group.title}（{group.count}）：{names}")
    tomorrow = signals.tomorrow
    if tomorrow and tomorrow.products:
        lines.append(f"明天继续跟踪：{'、'.join(p.name for p in tomorrow.products[:3])}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 投递：Webhook / 自建应用
# --------------------------------------------------------------------------
def send_webhook(webhook: str, body: dict, secret: str = "") -> dict:
    """body 是完整的消息体，例如 {"msg_type": "interactive", "card": {...}}。"""
    body = dict(body)
    if secret:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret}"
        sign = base64.b64encode(
            hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        body["timestamp"] = ts
        body["sign"] = sign

    resp = http_post_json(webhook, body)
    code = resp.get("code", resp.get("StatusCode", -1))
    if code != 0:
        raise RuntimeError(f"自定义机器人发送失败：{json.dumps(resp, ensure_ascii=False)}")
    return resp


def _mask_url(url: str) -> str:
    tail = url.rstrip("/").split("/")[-1]
    return f"…{tail[-6:]}" if tail else url


def resolve_webhook_targets(args) -> list[tuple[str, str, str]]:
    """解析要发到哪些群。

    FEISHU_WEBHOOKS 一行一个群，格式 `webhook|签名密钥|视图`；视图可选，默认 all：
      all    = 全量（今日信号 + 明日跟踪 + 全榜 + Puzzle/男向 品类表）
      puzzle = 只发 Puzzle / 休闲
      male   = 只发男向 / 策略
    没配 FEISHU_WEBHOOKS 时退回单个 --webhook / FEISHU_WEBHOOK（视图用 --view）。
    """
    raw = os.environ.get("FEISHU_WEBHOOKS", "")
    targets: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        url = parts[0] if parts else ""
        secret = parts[1] if len(parts) > 1 else ""
        view = parts[2] if len(parts) > 2 and parts[2] else "all"
        if view not in ("all", "puzzle", "male"):
            view = "all"
        if not url.startswith("http") or url in seen:
            continue
        seen.add(url)
        targets.append((url, secret or args.webhook_secret, view))
    if not targets and args.webhook:
        targets.append((args.webhook, args.webhook_secret, args.view))
    return targets


def send_to_webhooks(jobs: list[tuple[str, str, dict]], label: str = "卡片") -> None:
    """jobs: [(webhook, secret, body)]；单个群最多重试 3 次，全失败才报错。"""
    failures: list[tuple[str, Exception]] = []
    for url, secret, body in jobs:
        error: Exception | None = None
        for attempt in range(3):
            try:
                send_webhook(url, body, secret)
                error = None
                break
            except Exception as exc:  # 网络抖动 / 飞书限流
                error = exc
                time.sleep(1.2 * (attempt + 1))
        if error is not None:
            failures.append((url, error))
            log(f"[warn] {label}发送失败 {_mask_url(url)}：{error}")
        else:
            log(f"      {label}已发送 → {_mask_url(url)}")
    if failures:
        raise RuntimeError(f"{len(failures)}/{len(jobs)} 个群{label}发送失败")


def get_tenant_token(app_id: str, app_secret: str, attempts: int = 3) -> str:
    last: Exception | None = None
    resp: dict = {}
    for index in range(attempts):
        try:
            resp = http_post_json(
                f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
                {"app_id": app_id, "app_secret": app_secret},
            )
            last = None
            break
        except Exception as exc:
            last = exc
            time.sleep(1.0 * (index + 1))
    if last is not None:
        raise last
    if resp.get("code") != 0:
        raise RuntimeError(f"获取 tenant_access_token 失败：{json.dumps(resp, ensure_ascii=False)}")
    return resp["tenant_access_token"]


def upload_image(token: str, png_path: Path) -> str:
    resp = http_post_multipart(
        f"{FEISHU_BASE}/im/v1/images",
        fields={"image_type": "message"},
        file_field="image",
        file_path=png_path,
        headers={"Authorization": f"Bearer {token}"},
    )
    if resp.get("code") != 0:
        raise RuntimeError(f"上传图片失败：{json.dumps(resp, ensure_ascii=False)}")
    return resp["data"]["image_key"]


def _http_get_bytes(url: str, attempts: int = 3, timeout: int = 20,
                    user_agent: str = UA) -> bytes:
    """带重试的下载：图标 CDN 偶发 SSL EOF / 连接被关，重试一次基本就好。"""
    last: Exception | None = None
    for index in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": user_agent})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last = exc
            time.sleep(0.6 * (index + 1))
    assert last is not None
    raise last


def _app_store_icon_bytes(store_url: str) -> bytes | None:
    """iOS 榜产品在日报里没有图标地址，用 App Store id 查 iTunes 公开接口拿图标。"""
    m = re.search(r"/id(\d+)", store_url or "")
    if not m:
        return None
    try:
        raw = _http_get_bytes(f"https://itunes.apple.com/lookup?id={m.group(1)}", attempts=2)
        results = json.loads(raw.decode("utf-8", "replace")).get("results") or []
        if not results:
            return None
        art = results[0].get("artworkUrl512") or results[0].get("artworkUrl100") or ""
        return _http_get_bytes(art, attempts=2) if art else None
    except Exception as exc:
        log(f"[warn] App Store 图标获取失败（id={m.group(1)}）：{exc}")
        return None


def _letter_avatar(product) -> "Image.Image":
    """实在拿不到图标时，用「首字母/首字 + 渐变色块」兜底（和日报网页的 fallback 一致）。"""
    from PIL import Image, ImageDraw

    label = (getattr(product, "cn_name", "") or getattr(product, "name", "") or "?").strip()
    label = "".join(label.split())[:2] or "?"
    palette = [
        ((37, 102, 216), (242, 201, 76)), ((19, 180, 223), (246, 216, 77)),
        ((228, 85, 56), (254, 209, 74)), ((46, 107, 201), (127, 208, 255)),
        ((80, 122, 68), (203, 221, 196)), ((99, 86, 168), (196, 188, 232)),
    ]
    seed = int(hashlib.md5(label.encode("utf-8")).hexdigest()[:8], 16)
    top, bottom = palette[seed % len(palette)]
    image = Image.new("RGB", (96, 96), top)
    draw = ImageDraw.Draw(image)
    for y in range(96):
        ratio = y / 95
        draw.line([(0, y), (96, y)],
                  fill=tuple(int(a + (b - a) * ratio) for a, b in zip(top, bottom)))
    font = None
    for path in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc",
                 "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"):
        try:
            from PIL import ImageFont
            font = ImageFont.truetype(path, 40)
            break
        except Exception:
            continue
    if font is None:
        from PIL import ImageFont
        font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), label, font=font)
    draw.text(((96 - (bbox[2] - bbox[0])) / 2, (96 - (bbox[3] - bbox[1])) / 2 - 4),
              label, fill=(255, 255, 255), font=font)
    return image


def product_icon_image(product) -> "Image.Image":
    """取产品图标：商店图标 → iOS 用 iTunes 补 → 首字母色块兜底。"""
    from PIL import Image

    for url in (getattr(product, "icon_url", "") or "", getattr(product, "icon_url_fallback", "") or ""):
        if not url:
            continue
        try:
            return Image.open(io.BytesIO(_http_get_bytes(url, attempts=2, timeout=12))).convert("RGB")
        except Exception as exc:
            log(f"[warn] 图标下载失败（{url[:48]}…），换下一个来源 {getattr(product, 'name', '')}：{exc}")
    raw = _app_store_icon_bytes(getattr(product, "store_url", "") or "")
    if raw:
        try:
            return Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception:
            pass
    return _letter_avatar(product)


def upload_icon_images(token: str, products: list, work_dir: Path,
                       cache: dict[str, str] | None = None) -> dict[str, str]:
    """逐个产品取图标 → 缩到 96px → 上传飞书拿 image_key，返回 {产品名: image_key}。"""
    cache = {} if cache is None else cache
    work_dir.mkdir(parents=True, exist_ok=True)
    keys: dict[str, str] = {}
    from PIL import Image

    for product in products:
        name = getattr(product, "name", "")
        if not name or name in keys:
            continue
        try:
            image = product_icon_image(product)
            image.thumbnail((96, 96), Image.LANCZOS)
            path = work_dir / f"icon-{len(cache)}.jpg"
            image.save(path, format="JPEG", quality=88, optimize=True)
            image_key = upload_image(token, path)
            cache[name] = image_key
            keys[name] = image_key
        except Exception as exc:  # 单个图标失败不影响整体
            log(f"[warn] 图标处理失败，跳过 {name}：{exc}")
    return keys


def send_message(token: str, chat_id: str, msg_type: str, content: dict) -> dict:
    payload = {
        "receive_id": chat_id,
        "msg_type": msg_type,
        "content": json.dumps(content, ensure_ascii=False),
    }
    resp = http_post_json(
        f"{FEISHU_BASE}/im/v1/messages?receive_id_type=chat_id",
        payload,
        headers={"Authorization": f"Bearer {token}"},
    )
    if resp.get("code") != 0:
        raise RuntimeError(f"发送消息失败：{json.dumps(resp, ensure_ascii=False)}")
    return resp


def list_chats(token: str) -> list[dict]:
    req = urllib.request.Request(
        f"{FEISHU_BASE}/im/v1/chats?page_size=50",
        headers={"Authorization": f"Bearer {token}", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError(f"获取群列表失败：{json.dumps(data, ensure_ascii=False)}")
    return data.get("data", {}).get("items", [])


# --------------------------------------------------------------------------
# 截图（只用本机已有的 Chrome / Edge，不需要 Playwright，也不用下载 Chromium）
# --------------------------------------------------------------------------
SENTINEL = (244, 246, 248)  # 预览页背景色 = 日报本身的浅灰底，裁边后留下的就是自然的页边距

_BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]


def find_browser(explicit: str = "") -> str:
    candidates: list[str] = [explicit, os.environ.get("CHROME_PATH", "")]
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                 "msedge", "chrome", "microsoft-edge"):
        candidates.append(shutil.which(name) or "")
    candidates += _BROWSER_CANDIDATES
    for item in candidates:
        if item and Path(item).exists():
            return item
    raise RuntimeError(
        "没找到 Chrome / Edge / Chromium。请安装其中一个，或用 --browser 指定可执行文件路径"
    )


def _balanced_object(text: str, start: int) -> str:
    """从 { 开始做一个字符串感知的括号配对，取出 JS 对象字面量。"""
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def _extract_icon_map(html_text: str) -> dict:
    """页面末尾的 <script> 里有 iconMap：每个游戏的图标图 + 兜底首字母/渐变色。

    页面靠这段 JS 在加载后把 <span class="app-icon"> 填上 <img>；我们截的是抽取出来的
    静态 HTML，JS 不会执行，所以要把图标自己补回去。

    注意它不是严格 JSON（内层键名是 JS 写法 `{ initial: "PS", ... }`），所以按条目解析。
    """
    idx = html_text.find("const iconMap")
    if idx < 0:
        return {}
    brace = html_text.find("{", idx)
    if brace < 0:
        return {}
    literal = _balanced_object(html_text, brace)
    if not literal:
        return {}

    out: dict[str, dict] = {}
    for name, body in re.findall(r'"((?:[^"\\]|\\.)*)"\s*:\s*\{([^{}]*)\}', literal):
        entry: dict[str, str] = {}
        for field in ("initial", "color", "image"):
            m = re.search(field + r'\s*:\s*"((?:[^"\\]|\\.)*)"', body)
            if m:
                entry[field] = m.group(1)
        if entry:
            out[name] = entry
    return out


def _icon_data_uri(url: str, cache: dict[str, str], max_px: int = 96) -> str:
    """把图标下载、缩到 96px 以内再转 data URI 内嵌；截图不依赖浏览器再拉远程图片。"""
    if url in cache:
        return cache[url]
    uri = ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            ctype = resp.headers.get_content_type() or mimetypes.guess_type(url)[0] or "image/jpeg"
        try:  # 原图动辄一两百 KB，缩到图标实际需要的尺寸，避免 print.html 变成几 MB
            import io

            from PIL import Image

            im = Image.open(io.BytesIO(raw)).convert("RGB")
            if max(im.size) > max_px:
                im.thumbnail((max_px, max_px), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=88, optimize=True)
            raw, ctype = buf.getvalue(), "image/jpeg"
        except Exception:
            pass  # 解码失败就内嵌原图
        uri = f"data:{ctype};base64," + base64.b64encode(raw).decode("ascii")
    except Exception as exc:  # 图标挂了不能阻断推送，退回首字母
        log(f"[warn] 图标下载失败，改用首字母兜底：{url}（{exc}）")
    cache[url] = uri
    return uri


def _fill_icons(section, icon_map: dict, base_url: str) -> tuple[int, int]:
    """复刻页面 JS 的图标逻辑，返回（补上图标的产品数, 产品总数）。"""
    from lxml import etree

    items = [n for n in section.xpath(".//article") if _cls(n, "mini-product")]
    if not icon_map:
        return 0, len(items)

    keys = sorted(icon_map, key=len, reverse=True)  # 和页面一致：长 key 优先，做“包含”匹配
    cache: dict[str, str] = {}
    filled = 0
    for item in items:
        game = (item.get("data-game") or "").strip()
        if not game:
            continue
        holder = next(
            (c for c in item
             if c.tag == "span" and "mini-product-icon" in (c.get("class") or "").split()),
            None,
        )
        if holder is None or holder.getparent() is None:
            continue

        norm = " ".join(game.split())
        key = next((k for k in keys if k in norm), game)
        entry = icon_map.get(key) or {}
        color = entry.get("color") or "linear-gradient(135deg,#e9f4f8,#f8f1df)"

        new = etree.Element("span")
        new.set("style", f"background:{color}")
        if entry.get("image"):
            url = urllib.parse.urljoin(base_url, entry["image"]) if base_url else entry["image"]
            uri = _icon_data_uri(url, cache)
            if uri:
                img = etree.SubElement(new, "img")
                img.set("src", uri)
                img.set("alt", f"{game} icon")
                new.set("class", "mini-product-icon app-icon")
        if len(new) == 0:  # 没图 / 下载失败 → 首字母兜底，和页面 JS 的 onerror 一致
            new.set("class", "mini-product-icon app-icon fallback")
            new.text = entry.get("initial") or key[:2].upper()
        holder.getparent().replace(holder, new)
        filled += 1
    return filled, len(items)


def build_print_html(html_text: str, width: int, footer: str = "",
                     base_url: str = "") -> str:
    """把日报里的「今日信号」区块抽出来，内联页面自带 CSS，做成一个可独立截图的页面。"""
    from lxml import etree, html as lxml_html

    doc = lxml_html.fromstring(html_text)
    boxes = [n for n in doc.xpath("//section") if _cls(n, "daily-signals")]
    if not boxes:
        raise RuntimeError("页面里没找到「今日信号」区块，日报结构可能改版了")
    section = boxes[0]
    # 折叠的「展开其余 N 款」全部展开，并隐藏那行 toggle 文案
    for details in section.xpath(".//details"):
        details.set("open", "open")

    filled, total = _fill_icons(section, _extract_icon_map(html_text), base_url)
    if total:
        log(f"      产品图标：{filled}/{total} 个已内嵌")

    section_html = etree.tostring(section, method="html", encoding="unicode")
    page_css = "\n".join(style.text_content() for style in doc.xpath("//style"))

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
{page_css}
</style>
<style>
html,body{{margin:0;padding:0;background:rgb{SENTINEL};}}
body{{width:{width}px;}}
.print-root{{padding:16px;}}
.print-root details.signal-more > summary{{display:none;}}
.print-footer{{margin:10px 4px 0;color:#5f6975;font:600 13px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;}}
</style>
</head>
<body>
<div class="print-root">
<div class="section">
{section_html}
</div>
<div class="print-footer">{footer}</div>
</div>
</body>
</html>
"""


def render_signal_png(html_text: str, out_png: Path, width: int = 1500, scale: float = 1.5,
                      browser: str = "", footer: str = "", base_url: str = "") -> Path:
    """渲染并裁掉空白，产出「今日信号」长图。"""
    from PIL import Image, ImageChops

    out_png = out_png.resolve()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    html_path = out_png.with_suffix(".print.html")
    html_path.write_text(build_print_html(html_text, width, footer, base_url), encoding="utf-8")
    exe = find_browser(browser)

    profile = out_png.parent / ".chrome-profile"
    profile.mkdir(parents=True, exist_ok=True)

    img = None
    for height in (4200, 8000, 15000):
        cmd = [
            exe,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-sandbox",
            "--no-first-run",
            "--disable-extensions",
            "--force-device-scale-factor={:g}".format(scale),
            f"--window-size={width},{height}",
            "--virtual-time-budget=4000",
            f"--user-data-dir={profile}",
            f"--screenshot={out_png}",
            html_path.as_uri(),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=180)
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
        if not out_png.exists():
            raise RuntimeError(f"浏览器截图失败（exit={proc.returncode}）\n{stderr[-1500:]}")

        img = Image.open(out_png).convert("RGB")
        bg = Image.new("RGB", img.size, SENTINEL)
        mask = ImageChops.difference(img, bg).convert("L").point(lambda v: 255 if v > 6 else 0)
        bbox = mask.getbbox()
        if bbox is None:
            raise RuntimeError("截出来是空图：今日信号区块没有渲染出来")
        if bbox[3] < img.height - 4:  # 内容没被视口切掉
            break
    assert img is not None
    pad = max(8, int(18 * scale))
    left, top, right, bottom = bbox
    box = (max(0, left - pad), max(0, top - pad),
           min(img.width, right + pad), min(img.height, bottom + pad))
    img.crop(box).save(out_png, optimize=True)
    return out_png


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把日报「今日信号」推到飞书群")
    parser.add_argument("--mode", choices=["card", "image", "both"], default="card",
                        help="card=只发消息卡片；image=只发截图；both=先卡片后截图（默认 card）")
    parser.add_argument("--url", default=os.environ.get("REPORT_URL", DEFAULT_REPORT_URL),
                        help="日报地址")
    parser.add_argument("--dry-run", action="store_true", help="只生成本地预览，不发飞书")
    parser.add_argument("--out-dir", default="out", help="dry-run / 截图输出的目录")
    parser.add_argument("--env-file", default=".env", help="从 .env 读取配置（可选）")
    parser.add_argument("--webhook", default=os.environ.get("FEISHU_WEBHOOK", ""))
    parser.add_argument("--webhook-secret", default=os.environ.get("FEISHU_WEBHOOK_SECRET", ""))
    parser.add_argument("--app-id", default=os.environ.get("FEISHU_APP_ID", ""))
    parser.add_argument("--app-secret", default=os.environ.get("FEISHU_APP_SECRET", ""))
    parser.add_argument("--chat-id", default=os.environ.get("FEISHU_CHAT_ID", ""))
    parser.add_argument("--no-genre-fix", action="store_true",
                        help="不校准「榜单默认玩法」（默认会用商店分类替换 SLG/4X/生存策略、Physics/Logic Puzzle 这两个兜底值）")
    parser.add_argument("--no-board", action="store_true",
                        help="Puzzle 群不附「Puzzle 榜单 Top10」第二张卡（默认附）")
    parser.add_argument("--no-icons", action="store_true",
                        help="表格里不加产品图标（默认配了自建应用就会加；图标需先上传拿 image_key）")
    parser.add_argument("--max-per-group", type=int, default=3,
                        help="卡片里每组最多列几款（截图不受限制），0 表示不截断")
    parser.add_argument("--template", choices=["table", "digest", "brief"], default="table",
                        help="table=表格版（默认，卡片 JSON 2.0）；digest=完整版图文卡片；brief=只列今日信号")
    parser.add_argument("--view", choices=["all", "puzzle", "male"], default="all",
                        help="单群发送时的视图：all=全量（默认）、puzzle=只发 Puzzle/休闲、male=只发男向/策略")
    parser.add_argument("--mention-all", action="store_true",
                        help="卡片前先发一条 @所有人 的纯文本提醒（默认不发，避免每天 @ 全员）")
    parser.add_argument("--footer-note", default=os.environ.get("FOOTER_NOTE", ""),
                        help="卡片底部自定义提醒语，例如：产品同学看到请当天拆解")
    parser.add_argument("--width", type=int, default=1500, help="截图页面宽度（CSS px）")
    parser.add_argument("--scale", type=float, default=1.5, help="截图倍率（2=更清晰，文件更大）")
    parser.add_argument("--browser", default=os.environ.get("CHROME_PATH", ""),
                        help="Chrome/Edge 可执行文件路径，留空自动探测")
    parser.add_argument("--list-chats", action="store_true", help="列出机器人所在群的 chat_id 后退出")
    args = parser.parse_args(list(argv) if argv is not None else None)

    load_env_file(args.env_file)
    # --env-file 读取的值不会覆盖显式参数，这里重新读一次环境变量兜底
    args.webhook = args.webhook or os.environ.get("FEISHU_WEBHOOK", "")
    args.webhook_secret = args.webhook_secret or os.environ.get("FEISHU_WEBHOOK_SECRET", "")
    args.app_id = args.app_id or os.environ.get("FEISHU_APP_ID", "")
    args.app_secret = args.app_secret or os.environ.get("FEISHU_APP_SECRET", "")
    args.chat_id = args.chat_id or os.environ.get("FEISHU_CHAT_ID", "")

    if args.list_chats:
        token = get_tenant_token(args.app_id, args.app_secret)
        for chat in list_chats(token):
            log(f"{chat.get('chat_id')}  {chat.get('name')}")
        return 0

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    log(f"[1/4] 抓取日报：{args.url}")
    html_text = http_get_text(args.url)
    signals = parse_signals(html_text, base_url=args.url.rstrip("/") + "/")
    log(f"      「{signals.heading}」{len(signals.groups)} 组 / {signals.total} 款产品（{signals.page_date}）")
    for group in signals.groups:
        log(f"      · {group.title} {group.count or ''} → {len(group.products)} 款")
    if signals.cards:
        tomorrow = "、".join(p.name for p in (signals.tomorrow.products[:3] if signals.tomorrow else []))
        log(f"      今日结论：{len(signals.cards)} 张卡片（{len(signals.segments)} 个品类"
            + (f"，明日跟踪 {tomorrow}" if tomorrow else "") + "）")

    base_url = args.url.rstrip("/") + "/"

    # 目标群：FEISHU_WEBHOOKS 一行一个群，可带视图：webhook|secret|puzzle
    targets = resolve_webhook_targets(args)
    has_webhook = bool(targets)
    if targets:
        desc = "、".join(f"{_mask_url(u)}({v})" for u, _s, v in targets)
        log(f"      目标群：{len(targets)} 个 → {desc}")

    # 凭证需求：截图 / 应用机器人发送 / 图标上传都需要自建应用；应用发送和截图消息还需要 chat_id
    has_app = bool(args.app_id and args.app_secret)
    icons_wanted = args.template == "table" and has_app and not args.no_icons
    if args.template == "table" and not has_app and not args.no_icons:
        log("[warn] 没配自建应用凭证，表格不带图标（--no-icons 也没关系，发消息仍走 Webhook）")
    mode = args.mode
    if mode in ("image", "both") and not (has_app and args.chat_id):
        if has_webhook and mode == "both":
            log("[warn] 没有自建应用凭证/chat_id，自定义机器人不能发图片 → 本次只发卡片")
            mode = "card"
        elif not args.dry_run:
            raise SystemExit(
                "截图模式需要企业自建应用：请设置 FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_CHAT_ID，"
                "或改用 --mode card 走群自定义机器人"
            )

    token = ""
    token_needed = bool(icons_wanted or mode in ("image", "both") or not has_webhook)
    if token_needed and not args.dry_run:
        if not has_app:
            raise SystemExit("缺少自建应用凭证：请设置 FEISHU_APP_ID / FEISHU_APP_SECRET（或 --app-id/--app-secret）")
        if mode in ("image", "both") and not args.chat_id:
            raise SystemExit("缺少目标群 chat_id：请设置 FEISHU_CHAT_ID（或 --chat-id），可用 --list-chats 查询")
        token = get_tenant_token(args.app_id, args.app_secret)
        log("[3/4] 已获取 tenant_access_token")

    # 玩法校准：日报对没收录进玩法库的产品会填榜单默认玩法，这里用商店分类替换，避免误导
    if not args.no_genre_fix and not args.dry_run:
        fixed = enrich_store_genres(signals)
        if fixed:
            log(f"      玩法校准：{fixed} 个产品原为榜单默认玩法，已改用商店分类")

    # 图标：先上传（飞书卡片里的图片必须是 image_key）
    icons: dict[str, str] | None = None
    if icons_wanted:
        if args.dry_run:
            log("[warn] --dry-run 不上传图标，正式发送时才会带图标")
        elif token:
            products: list = []
            for group in signals.groups:
                products.extend(group.products[:10])
            if signals.tomorrow:
                products.extend(signals.tomorrow.products[:5])
            for card in signals.segments:
                products.extend(card.products[:1])
            for chart_rows in signals.charts.values():  # Puzzle 榜单卡要用到的图标
                products.extend([p for p in chart_rows if _audience(p) == "puzzle"])
            icons = upload_icon_images(token, products, out_dir / ".icons")
            log(f"      已上传 {len(icons)} 个产品图标")

    cards: dict[str, list[dict]] = {}

    def cards_for(view: str) -> list[dict]:
        if view not in cards:
            if view == "puzzle" and args.template == "table" and not args.no_board:
                # Puzzle 专群：单卡 = 变动信号 + 三榜 Top10 + 各机制头部
                items = [build_puzzle_daily_card(signals, base_url,
                                                 footer_note=args.footer_note, icons=icons)]
            else:
                items = [build_card(
                    signals, base_url, max_per_group=args.max_per_group,
                    footer_note=args.footer_note, template=args.template,
                    icons=icons, view=view,
                )]
            cards[view] = items
        return cards[view]

    # 没有 Webhook（走应用机器人）时只发一张（列表里的第一张）
    if not has_webhook:
        cards_for(args.view)
    else:
        for _url, _secret, view in targets:
            cards_for(view)

    png_path: Path | None = None
    if mode in ("image", "both"):
        log("[2/4] 截图「今日信号」区块 …")
        footer = f"完整日报：{base_url}#summary　·　数据源：游戏产品动态与厂商学习日报"
        png_path = render_signal_png(
            html_text,
            out_dir / f"today-signals-{signals.page_date or 'latest'}.png",
            width=args.width, scale=args.scale, browser=args.browser, footer=footer,
            base_url=base_url,
        )
        size_kb = png_path.stat().st_size / 1024
        log(f"      已保存 {png_path}（{size_kb:.0f} KB）")

    if args.dry_run:
        stamp_date = signals.page_date or "latest"
        for tpl in ("table", "digest", "brief"):
            preview = build_card(signals, base_url, max_per_group=args.max_per_group,
                                 footer_note=args.footer_note, template=tpl)
            (out_dir / f"card-{tpl}-{stamp_date}.json").write_text(
                json.dumps({"msg_type": "interactive", "card": preview},
                           ensure_ascii=False, indent=2), encoding="utf-8")
        puzzle_card = build_puzzle_daily_card(signals, base_url)
        (out_dir / f"card-puzzle-{stamp_date}.json").write_text(
            json.dumps({"msg_type": "interactive", "card": puzzle_card}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        (out_dir / f"mention-{stamp_date}.txt").write_text(
            build_mention_text(signals), encoding="utf-8")
        log(f"[dry-run] 卡片 JSON 已写入 {out_dir}/card-table-*.json、card-digest-*.json"
            f"、card-brief-*.json、mention-*.txt（未发送任何飞书请求）")
        log("[dry-run] 纯文本版预览：")
        log(build_reminder_text(signals))
        return 0

    if args.mention_all and mode in ("card", "both"):
        mention = build_mention_text(signals)
        try:
            if has_webhook:
                send_to_webhooks(
                    [(url, secret, {"msg_type": "text", "content": {"text": mention}})
                     for url, secret, _view in targets], "提醒")
            else:
                send_message(token, args.chat_id, "text", {"text": mention})
            log("      @所有人 提醒已发送")
        except Exception as exc:  # @ 失败不影响卡片
            log(f"[warn] @提醒发送失败（继续发卡片）：{exc}")

    if mode in ("card", "both"):
        if has_webhook:
            jobs = [(url, secret, {"msg_type": "interactive", "card": card})
                    for url, secret, view in targets for card in cards_for(view)]
            send_to_webhooks(jobs, "卡片")
            log(f"[4/4] 卡片已发出（{len(targets)} 个群："
                + "、".join(sorted({view for _u, _s, view in targets})) + "）")
        else:
            send_message(token, args.chat_id, "interactive", cards_for(args.view)[0])
            log("[4/4] 卡片已通过应用机器人发出")

    if mode in ("image", "both") and png_path is not None:
        image_key = upload_image(token, png_path)
        send_message(token, args.chat_id, "image", {"image_key": image_key})
        log("[4/4] 截图已发到群里")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
