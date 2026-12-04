#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
czzy_spider.py —— 影视站「列表 + 播放地址」抓取器
针对 厂长资源（www.4kcz.com / cz01.vip / czzy.top / cz4k.com 等同模板镜像站）编写，
同模板（mibt 主题）的其它影视站也能直接用。

────────────────────────────────────────────────────────────
快速上手
    python3 czzy_spider.py list                      # 抓全站列表（所有分类，各 3 页）
    python3 czzy_spider.py list -c meijutt -p 5      # 只抓美剧，抓 5 页
    python3 czzy_spider.py probe  https://www.4kcz.com/movie/20294.html
    python3 czzy_spider.py play   https://www.4kcz.com/movie/20294.html
    python3 czzy_spider.py all    -c zuixindianying -p 2 --out ./data

────────────────────────────────────────────────────────────
常用参数
    --base URL     换域名/镜像（默认 https://www.4kcz.com）
    --out DIR      输出目录（默认 ./data）
    -w N           并发线程数（默认 6，别超过 10，容易被封）
    --delay 秒     每次请求间隔（默认 0.3）
    --cookie STR   浏览器里复制整段 Cookie（登录后才有用，能看更多片）
    --proxy URL    http://127.0.0.1:7890 之类
    --resume       断点续跑，跳过已抓过的

────────────────────────────────────────────────────────────
重要：这个站对访问来源卡得很死
    只放行中国大陆的家庭宽带 / 手机网络。海外 IP、机房 IP、云服务器 IP 一律返回
    HTTP 403（页面写着 Access Forbidden / SafeLine WAF）。
    所以：
      1. 在自己电脑上跑，别丢到 VPS 上跑；
      2. 挂代理/梯子反而会 403，跑之前先把代理关掉；
      3. 先用浏览器手动打开一次，能正常看到页面再跑脚本。

────────────────────────────────────────────────────────────
输出（都在 --out 目录里）
    list.json      影片列表：标题 / 链接 / 封面 / 清晰度 / 主演
    detail.json    详情：年份 / 地区 / 类型 / 导演 / 主演 / 简介
    playurls.json  播放地址：每部片对应的 m3u8 / mp4 直链
    channels.m3u   播放列表，VLC / 电视盒子 / TVBox 直接导入
    failed.txt     失败的条目，重跑会自动跳过成功的
"""

import argparse
import base64
import concurrent.futures as futures
import html as htmllib
import json
import os
import random
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional

try:
    import requests
except ImportError:
    sys.exit("缺少 requests：pip install requests")

# ────────────────────────────────────────────────────────────
# 默认配置
# ────────────────────────────────────────────────────────────

DEFAULT_BASE = "https://www.4kcz.com"

UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
]

# 首页分类（站点改版时下面还会自动从首页发现新分类，两头一起用）
CATEGORIES = {
    "zuixindianying": "最新电影",
    "meijutt": "美剧",
    "hanjutv": "韩剧",
    "fanju": "番剧",
    "gcj": "国产剧",
    "riju": "日剧",
    "dongmanjuchangban": "剧场版",
    "haiwaijuqita": "海外剧",
    "dbtop250": "豆瓣Top250",
    "movie_bt": "厂长推荐",
}

# 详情 → 播放入口的各种可能形式
PLAY_ENTRY_RE = re.compile(
    r'href=["\']([^"\']*(?:vodplay|v_play|/play/|play\.html|\?play=)[^"\']*)["\']', re.I
)


# ────────────────────────────────────────────────────────────
# 抓取器
# ────────────────────────────────────────────────────────────

class Fetcher:
    def __init__(self, base=DEFAULT_BASE, cookie="", proxy="", timeout=20,
                 retries=3, delay=0.3):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.delay = delay
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": random.choice(UAS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
            "Upgrade-Insecure-Requests": "1",
        })
        if cookie:
            self.s.headers["Cookie"] = cookie
        if proxy:
            self.s.proxies = {"http": proxy, "https": proxy}
        self.count = 0
        self.blocked = 0
        self.hard_blocked = False

    def abs(self, url: str) -> str:
        if not url:
            return ""
        url = htmllib.unescape(url.strip())
        if url.startswith("//"):
            return "https:" + url
        if url.startswith("/"):
            return self.base + url
        if url.startswith("http"):
            return url
        return self.base + "/" + url.lstrip("./")

    def get(self, url: str, referer: str = "", allow_fail=False) -> Optional[str]:
        url = self.abs(url)
        if self.hard_blocked:
            return None
        last = ""
        for attempt in range(1, self.retries + 1):
            try:
                if self.delay:
                    time.sleep(self.delay + random.uniform(0, self.delay))
                h = dict(self.s.headers)
                if referer:
                    h["Referer"] = referer
                else:
                    h["Referer"] = self.base + "/"
                r = self.s.get(url, headers=h, timeout=self.timeout, allow_redirects=True)
                self.count += 1
                if r.status_code == 200 and r.text:
                    r.encoding = r.apparent_encoding or r.encoding
                    return r.text
                if r.status_code in (403, 401):
                    # 被墙 / 被 WAF 拦，重试没意义
                    self.blocked += 1
                    if self.blocked >= 3:
                        self.hard_blocked = True
                    if allow_fail:
                        return None
                    sys.exit(
                        "被拦截了（HTTP %s）：%s\n"
                        "这个站只放行中国大陆家庭宽带，海外 IP / 机房 IP 会直接 403。\n"
                        "请关掉一切代理后在自己电脑上重试；如果仍然 403，说明站点换了域名。"
                        % (r.status_code, url)
                    )
                last = "HTTP %s" % r.status_code
                if r.status_code == 404:
                    return None
            except requests.RequestException as e:
                last = type(e).__name__
            if attempt < self.retries:
                time.sleep(attempt * 1.5)
        if allow_fail:
            return None
        print("  [失败] %s (%s)" % (url, last), file=sys.stderr)
        return None


# ────────────────────────────────────────────────────────────
# 列表页解析
# ────────────────────────────────────────────────────────────

@dataclass
class Item:
    id: str
    title: str = ""
    url: str = ""
    cover: str = ""
    quality: str = ""
    actors: str = ""
    category: str = ""


def clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def parse_list(html: str, base: str, category: str = "") -> List[Item]:
    """从列表页抽条目。优先按 <li> 分块，失败则退回窗口法。"""
    items: List[Item] = []
    seen = set()

    for block in re.findall(r"<li[^>]*>(.*?)</li>", html, flags=re.S):
        m = re.search(r'href=["\']([^"\']*?/(?:movie|voddetail|detail|video)/(\d+)\.html)["\']', block)
        if not m:
            continue
        url, mid = m.group(1), m.group(2)
        if mid in seen:
            continue

        title = ""
        t = re.search(r'class="dytit"[^>]*>\s*<a[^>]*>(.*?)</a>', block, flags=re.S)
        if t:
            title = clean(t.group(1))
        if not title:
            t = re.search(r'<img[^>]+alt=["\']([^"\']+)["\']', block)
            if t:
                title = clean(t.group(1))
        if not title:
            t = re.search(r'<a[^>]+title=["\']([^"\']+)["\']', block)
            if t:
                title = clean(t.group(1))

        cover = ""
        for attr in ("data-original", "data-src", "src"):
            c = re.search(r'<img[^>]+%s=["\']([^"\']+)["\']' % attr, block)
            if c and "blank.gif" not in c.group(1):
                cover = c.group(1)
                break

        q = re.search(r'class="qb"[^>]*>([^<]+)<', block)
        quality = clean(q.group(1)) if q else ""

        a = re.search(r'class="inzhuy"[^>]*>(.*?)</p>', block, flags=re.S)
        actors = clean(a.group(1)).replace("主演：", "").replace("主演:", "") if a else ""
        if actors.lower() == "false":
            actors = ""

        seen.add(mid)
        items.append(Item(id=mid, title=title, url=base + url if url.startswith("/") else url,
                          cover=cover, quality=quality, actors=actors, category=category))

    if items:
        return items

    # 兜底：全局找链接，取前后窗口
    for m in re.finditer(r'href=["\']([^"\']*?/(?:movie|voddetail|detail|video)/(\d+)\.html)["\']', html):
        url, mid = m.group(1), m.group(2)
        if mid in seen:
            continue
        seen.add(mid)
        win = html[max(0, m.start() - 300): m.start() + 900]
        img = re.search(r'<img[^>]+(?:data-original|data-src|src)=["\']([^"\']+)["\']', win)
        items.append(Item(id=mid, title="", url=base + url if url.startswith("/") else url,
                          cover=img.group(1) if img else "", category=category))
    return items


def page_url(base: str, cat: str, page: int, style: int = 0) -> str:
    if page <= 1:
        return "%s/%s" % (base, cat) if cat else base + "/"
    styles = ["%s/%s/page/%d/", "%s/%s/page/%d", "%s/%s?page=%d"]
    fmt = styles[style % len(styles)]
    return fmt % (base, cat, page)


def discover_categories(f: Fetcher) -> Dict[str, str]:
    """从首页导航里捞分类，和内置表合并。"""
    cats = dict(CATEGORIES)
    home = f.get("/", allow_fail=True)
    if not home:
        return cats
    skip = {"movie", "vodplay", "voddetail", "page", "wp", "feed", "comment", "gonggao",
            "wangzhanliuyan", "movie_bt", "search", "tag", "author"}
    for href, text in re.findall(r'<a[^>]+href=["\']/([a-z0-9_-]{2,24})/?["\'][^>]*>([^<]{1,12})<', home):
        if href in skip or href.isdigit():
            continue
        if re.match(r"^(https?|javascript)", href):
            continue
        cats.setdefault(href, clean(text) or href)
    return cats


# ────────────────────────────────────────────────────────────
# 详情页解析
# ────────────────────────────────────────────────────────────

@dataclass
class Detail:
    id: str
    title: str = ""
    year: str = ""
    area: str = ""
    genre: str = ""
    director: str = ""
    actors: str = ""
    intro: str = ""
    cover: str = ""
    url: str = ""
    play_entries: List[str] = field(default_factory=list)


def parse_detail(html: str, url: str, fid: str) -> Detail:
    d = Detail(id=fid, url=url)

    m = re.search(r"<h1[^>]*>(.*?)</h1>", html, flags=re.S)
    if m:
        d.title = clean(m.group(1))
    if not d.title:
        m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html)
        if m:
            d.title = clean(m.group(1)).split(" - ")[0]
    if not d.title:
        m = re.search(r"<title>(.*?)</title>", html, flags=re.S)
        if m:
            d.title = clean(m.group(1)).split(" - ")[0]

    txt = re.sub(r"<script.*?</script>", "", html, flags=re.S)
    for key, attr in (("年份", "year"), ("上映", "year"), ("地区", "area"),
                      ("类型", "genre"), ("导演", "director"), ("主演", "actors")):
        if not getattr(d, attr):
            m = re.search(key + r"[:：]\s*(?:<[^>]+>\s*)*([^<\n]{1,80})", txt)
            if m:
                setattr(d, attr, clean(m.group(1)))

    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html)
    if m:
        d.cover = m.group(1)
    if not d.cover:
        m = re.search(r'<img[^>]+class="[^"]*(?:poster|pic|cover)[^"]*"[^>]+(?:data-original|src)=["\']([^"\']+)', html)
        if m:
            d.cover = m.group(1)

    for pat in (r'class="[^"]*(?:mi_cont|intro|desc|jj)[^"]*"[^>]*>(.*?)</(?:div|p)>',
                r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']{20,})'):
        m = re.search(pat, html, flags=re.S)
        if m:
            d.intro = clean(m.group(1))[:800]
            break

    root = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(url))
    entries = []
    for m in re.finditer(PLAY_ENTRY_RE, html):
        u = htmllib.unescape(m.group(1).strip())
        if u.startswith("//"):
            u = "https:" + u
        elif u.startswith("/"):
            u = root + u
        elif not u.startswith("http"):
            u = root + "/" + u.lstrip("./")
        if u not in entries:
            entries.append(u)
    d.play_entries = entries[:40]
    return d


# ────────────────────────────────────────────────────────────
# 播放地址解析
# ────────────────────────────────────────────────────────────

MEDIA_RE = re.compile(r'https?://[^\s"\'<>\\]+?\.(?:m3u8|mp4)(?:\?[^\s"\'<>\\]*)?', re.I)


def decode_maybe(u: str, encrypt: int = 0) -> Optional[str]:
    """播放器里的 url 有时是 urlencode / base64 过的。"""
    if not u:
        return None
    u = u.strip().replace("\\/", "/")
    if u.lower().startswith(("http://", "https://")):
        return u
    s = urllib.parse.unquote(u)
    if s.lower().startswith(("http://", "https://")):
        return s
    if encrypt or len(s) > 20:
        try:
            pad = "=" * (-len(s) % 4)
            b = base64.b64decode(s + pad).decode("utf-8", "ignore")
            b = urllib.parse.unquote(b)
            if b.lower().startswith(("http://", "https://")):
                return b
        except Exception:
            pass
    return None


def extract_media(html: str) -> List[str]:
    """从一个页面里挖出所有播放直链，去重后返回。"""
    h = htmllib.unescape(html).replace("\\/", "/")
    found: List[str] = []

    def push(u):
        u = u.strip().replace("&amp;", "&")
        if u and u not in found:
            found.append(u)

    # 1) 播放器配置 JSON：var player_aaaa={"url":"...","encrypt":1}
    for m in re.finditer(r'(?:player_[0-9A-Za-z]+|player_data|playerData|playerConfig|vodConfig)\s*=\s*(\{.*?\})\s*;?\s*</script>', h, flags=re.S):
        try:
            obj = json.loads(m.group(1))
        except Exception:
            continue
        url = obj.get("url") or obj.get("src") or obj.get("video")
        if isinstance(url, str):
            dec = decode_maybe(url, int(obj.get("encrypt") or 0))
            if dec:
                push(dec)

    # 2) 任意 json 里带 url/m3u8 字段
    for m in re.finditer(r'["\'](?:url|src|video|m3u8|playUrl|play_url)["\']\s*:\s*["\']([^"\']{10,})["\']', h):
        v = m.group(1)
        if "m3u8" in v or v.lower().startswith("http") and v.endswith((".mp4",)):
            dec = decode_maybe(htmllib.unescape(v))
            if dec:
                push(dec)

    # 3) 裸链接
    for m in MEDIA_RE.finditer(h):
        push(m.group(0))

    # 4) 相对路径的 m3u8
    for m in re.finditer(r'["\'](/[^"\'\s]+?\.m3u8[^"\'\s]*)["\']', h):
        push(m.group(1))

    return found


def check_playable(url: str, timeout: int = 8) -> bool:
    """真去拉一下 m3u8，能看到 #EXTM3U 才算活。"""
    if not url:
        return False
    try:
        r = requests.get(url, timeout=timeout, allow_redirects=True, stream=True,
                         headers={"User-Agent": random.choice(UAS)})
        if r.status_code != 200:
            return False
        head = next(r.iter_content(4096), b"") or b""
        r.close()
        return b"#EXTM3U" in head or b"#EXTINF" in head
    except Exception:
        return False


def resolve_play(f: Fetcher, detail_url: str, deep: bool = True) -> List[str]:
    """详情页 → 播放地址。详情页没有就跳播放页再挖一层。"""
    html = f.get(detail_url, allow_fail=True)
    if not html:
        return []
    urls = extract_media(html)

    if not urls and deep:
        d = parse_detail(html, detail_url, "")
        tried = set()
        for entry in d.play_entries:
            if entry in tried:
                continue
            tried.add(entry)
            sub = f.get(entry, referer=detail_url, allow_fail=True)
            if sub:
                urls.extend(x for x in extract_media(sub) if x not in urls)
            if len(urls) >= 3:
                break

    return urls


# ────────────────────────────────────────────────────────────
# 输出
# ────────────────────────────────────────────────────────────

def save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    print("  → %s (%d 条)" % (path, len(data) if hasattr(data, "__len__") else 1))


def save_m3u(path: str, rows) -> None:
    lines = ["#EXTM3U"]
    for r in rows:
        url = r.get("play") or ""
        if not url:
            continue
        name = r.get("title") or r.get("id") or "未命名"
        group = r.get("category") or "影视"
        logo = r.get("cover") or ""
        lines.append('#EXTINF:-1 tvg-name="%s" tvg-logo="%s" group-title="%s",%s'
                     % (name, logo, group, name))
        lines.append(url)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines) + "\n")
    print("  → %s" % path)


# ────────────────────────────────────────────────────────────
# 命令
# ────────────────────────────────────────────────────────────

def cmd_list(args) -> List[Item]:
    f = Fetcher(args.base, args.cookie, args.proxy, args.timeout, args.retries, args.delay)
    cats = discover_categories(f) if not args.cat else {args.cat: CATEGORIES.get(args.cat, args.cat)}
    all_items: Dict[str, Item] = {}

    for cat, cat_name in cats.items():
        if args.cat and cat != args.cat:
            continue
        for page in range(1, args.pages + 1):
            got = []
            for style in range(3):
                url = page_url(f.base, cat, page, style)
                html = f.get(url, allow_fail=True)
                if not html:
                    continue
                got = parse_list(html, f.base, cat_name)
                if got:
                    break
            if not got:
                if page == 1:
                    print("  [跳过] %s 第 1 页没解析到条目" % cat)
                break
            new = 0
            for it in got:
                if it.id not in all_items:
                    all_items[it.id] = it
                    new += 1
            print("  %-18s 第%d页 %3d 条（新增 %d）" % (cat, page, len(got), new))
            if new == 0:
                break

    items = list(all_items.values())
    if not items and f.blocked:
        print("\n一条都没抓到，站点返回 403（共被拦 %d 次）。" % f.blocked)
        print("原因只有两种：一是不在国内家庭宽带上（关了代理/VPN 再试），二是站点换了域名。")
        print("先用浏览器打开 %s 看看能不能正常访问，能访问再跑本脚本。" % f.base)
        return items
    out = os.path.join(args.out, "list.json")
    save_json(out, [asdict(i) for i in items])
    print("列表抓完，共 %d 部，请求 %d 次" % (len(items), f.count))
    return items


def cmd_probe(args):
    f = Fetcher(args.base, args.cookie, args.proxy, args.timeout, 1, 0)
    url = args.url
    print("抓取:", url)
    html = f.get(url, allow_fail=True)
    if not html:
        print("拿不到页面（403 或 404）。先在浏览器里打开看看能不能访问。")
        return
    print("页面大小: %d 字节" % len(html))

    os.makedirs(args.out, exist_ok=True)
    raw = os.path.join(args.out, "probe.html")
    with open(raw, "w", encoding="utf-8") as fp:
        fp.write(html)
    print("原始 HTML 已存到:", raw)

    d = parse_detail(html, url, "")
    print("\n【详情】")
    for k, v in asdict(d).items():
        if v and k != "play_entries":
            print("  %-8s %s" % (k, str(v)[:110]))
    print("  播放入口 %d 个:" % len(d.play_entries))
    for e in d.play_entries[:8]:
        print("    ", e)

    urls = extract_media(html)
    print("\n【详情页里直接挖到的直链】%d 个" % len(urls))
    for u in urls[:10]:
        print("    ", u[:150])

    if not urls and d.play_entries:
        print("\n【再进一层播放入口找】")
        for e in d.play_entries[:3]:
            sub = f.get(e, referer=url, allow_fail=True)
            if not sub:
                print("    ", e, "→ 打不开")
                continue
            got = extract_media(sub)
            print("    ", e, "→", ("%d 个直链" % len(got)) if got else "没有直链")
            for u in got[:5]:
                print("        ", u[:150])
            fn = os.path.join(args.out, "probe_play_%d.html" % (abs(hash(e)) % 10000))
            with open(fn, "w", encoding="utf-8") as fp:
                fp.write(sub)

    for kw in ("m3u8", "player_", "iframe", "vodplay", "ajax"):
        print("  [%s] 出现 %d 次" % (kw, html.count(kw)))


def cmd_play(args):
    f = Fetcher(args.base, args.cookie, args.proxy, args.timeout, args.retries, args.delay)
    urls = resolve_play(f, args.url)
    print(json.dumps({"url": args.url, "play": urls}, ensure_ascii=False, indent=2))


def cmd_all(args):
    items = cmd_list(args)
    if not items:
        return

    f = Fetcher(args.base, args.cookie, args.proxy, args.timeout, args.retries, args.delay)
    done_path = os.path.join(args.out, "playurls.json")
    done: Dict[str, dict] = {}
    if args.resume and os.path.exists(done_path):
        try:
            for r in json.load(open(done_path, encoding="utf-8")):
                done[r["id"]] = r
            print("断点续跑：已有 %d 条，跳过" % len(done))
        except Exception:
            pass

    todo = [i for i in items if i.id not in done]
    if args.limit:
        todo = todo[: args.limit]
    print("\n开始抓播放地址：%d 部，%d 线程" % (len(todo), args.workers))

    results = list(done.values())
    fails = []
    t0 = time.time()

    def work(it: Item):
        try:
            urls = resolve_play(f, it.url)
        except Exception as e:
            return it, [], str(e)
        return it, urls, ""

    with futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(work, it) for it in todo]
        for n, fu in enumerate(futures.as_completed(futs), 1):
            it, urls, err = fu.result()
            rec = asdict(it)
            if urls and args.verify:
                live = [u for u in urls if check_playable(u)]
                rec["play"] = (live or urls)[0]
                rec["play_all"] = live or urls
                rec["alive"] = bool(live)
            else:
                rec["play"] = urls[0] if urls else ""
                rec["play_all"] = urls
            rec["error"] = err
            results.append(rec)
            if not urls:
                fails.append(it.id)
            if n % 10 == 0 or n == len(todo):
                ok = sum(1 for r in results if r.get("play"))
                print("  进度 %d/%d  有直链 %d  耗时 %.0fs"
                      % (n, len(todo), ok, time.time() - t0))
            if n % 20 == 0:
                save_json(done_path, results)

    save_json(done_path, results)
    save_m3u(os.path.join(args.out, "channels.m3u"), results)

    with open(os.path.join(args.out, "failed.txt"), "w", encoding="utf-8") as fp:
        for i in fails:
            it = next((x for x in items if x.id == i), None)
            fp.write("%s\t%s\n" % (i, it.url if it else ""))

    ok = sum(1 for r in results if r.get("play"))
    print("\n搞定：共 %d 部，拿到直链 %d 部，失败 %d 部" % (len(results), ok, len(fails)))
    if fails:
        print("失败的记在 failed.txt 里，重跑加 --resume 只补失败的")


# ────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="影视站列表 + 播放地址抓取器")
    ap.add_argument("--base", default=DEFAULT_BASE, help="站点地址（换镜像用）")
    ap.add_argument("--out", default="./data", help="输出目录")
    ap.add_argument("--cookie", default="", help="浏览器 Cookie")
    ap.add_argument("--proxy", default="", help="代理，如 http://127.0.0.1:7890")
    ap.add_argument("--timeout", type=int, default=20)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--delay", type=float, default=0.3)
    ap.add_argument("-w", "--workers", type=int, default=6)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="只抓前 N 部，试水用")
    ap.add_argument("--verify", action="store_true", help="拿到地址后再验一次能不能真播")

    # 这些参数写在子命令前后都认
    common = argparse.ArgumentParser(add_help=False)
    for flags, kw in (
        (("--base",), dict(default=argparse.SUPPRESS)),
        (("--out",), dict(default=argparse.SUPPRESS)),
        (("--cookie",), dict(default=argparse.SUPPRESS)),
        (("--proxy",), dict(default=argparse.SUPPRESS)),
        (("--timeout",), dict(type=int, default=argparse.SUPPRESS)),
        (("--retries",), dict(type=int, default=argparse.SUPPRESS)),
        (("--delay",), dict(type=float, default=argparse.SUPPRESS)),
        (("-w", "--workers"), dict(type=int, default=argparse.SUPPRESS)),
        (("--limit",), dict(type=int, default=argparse.SUPPRESS)),
        (("--resume",), dict(action="store_true", default=argparse.SUPPRESS)),
        (("--verify",), dict(action="store_true", default=argparse.SUPPRESS)),
    ):
        common.add_argument(*flags, **kw)

    sub = ap.add_subparsers(dest="cmd")

    p1 = sub.add_parser("list", help="只抓列表", parents=[common])
    p1.add_argument("-c", "--cat", default="")
    p1.add_argument("-p", "--pages", type=int, default=3)

    p2 = sub.add_parser("probe", help="诊断单个页面", parents=[common])
    p2.add_argument("url")

    p3 = sub.add_parser("play", help="单一部片的播放地址", parents=[common])
    p3.add_argument("url")

    p4 = sub.add_parser("all", help="列表 + 播放地址 + 导出", parents=[common])
    p4.add_argument("-c", "--cat", default="")
    p4.add_argument("-p", "--pages", type=int, default=3)

    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return

    if args.cmd == "list":
        cmd_list(args)
    elif args.cmd == "probe":
        cmd_probe(args)
    elif args.cmd == "play":
        cmd_play(args)
    elif args.cmd == "all":
        cmd_all(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n中断了，已抓到的都在输出目录里")
