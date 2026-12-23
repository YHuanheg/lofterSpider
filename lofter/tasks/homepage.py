"""l14：主页扫描，抠出所有博客链接（原 ``l14_default_homepage_extract.py``）。

它的价值是**能拿到仅自己可见的博客链接**——登录后访问自己的主页，lofter 会把
仅自己可见的博客也渲染在列表里，而归档页不会。拿到链接后再交给「单篇保存」即可。

支持多种主页模板
----------------
旧实现只认默认模板（灰色良品）的
``//div[contains(@class,'postwrapper')]/div//div[@class='day']/a/@href``，
换成其它主题（``m-post`` 卡片、文字流、图片流……）就一条都扫不到。

现在不再绑死 XPath：

* 收集页面里所有 ``<a href>``，按「同一作者域名 + 路径是 ``/post/<slug>``」过滤，
  保持文档顺序、规范化 URL 并去重——标题/日期/热度等指向同一篇的重复入口只留一条；
* 页面里没有 ``<a>`` 链接时（有的模板把地址放在内嵌 JSON 里），再从 HTML 原文里
  正则捞 ``/post/<slug>`` 地址兜底；
* 翻页优先跟着页面上的「下一页」走（``rel=next`` / class 含 next / 文字「下一页」/
  数字分页），所以带 ``t=…`` 的翻页链接与 ``/page/N`` 形式都能适配；找不到可跟的
  链接时回退到 ``?page=N`` 逐页探测（旧默认模板走这条）；
* 某页没有新链接（或请求失败）就停，避免某个模板忽略 ``page`` 参数时无限翻页。

仅自己可见的内容是否出现取决于模板与登录状态：登录自己的账号访问自己的主页时，
能渲染出私密内容的模板（如默认模板）就会被扫描到。

**修 bug**：原 ``homepage_extract(homepage_url, page)`` 内部构造 Host 头时用的是
**全局变量 ``url``** 而不是参数 ``homepage_url``，只是碰巧在 ``__main__`` 里两者同名才没出事。
这里改成用参数，否则 GUI 里换个链接就会算错 Host。
"""

from __future__ import annotations

import os
import re
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from lxml.html import etree

from ..config import HomepageConfig
from ..errors import ConfigError, NetworkError
from .base import BaseTask, TaskContext

__all__ = [
    "HomepageTask", "HEADERS_TEMPLATE", "MAX_PAGES", "homepage_extract",
    "fetch_homepage_html", "extract_post_links", "find_next_page_url",
    "normalize_homepage_url", "set_page_param",
]

MAX_PAGES = 1000  # 防呆上限：防止模板忽略 page 参数时无限翻页

HEADERS_TEMPLATE = {
    "Connection": "keep-alive",
    "Cache-Control": "max-age=0",
    "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Upgrade-Insecure-Requests": "1",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
              "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "zh-CN,zh-TW;q=0.9,zh;q=0.8,en;q=0.7",
}

RE_POST_PATH = re.compile(r"^/post/([0-9A-Za-z_-]+)/?$")
_RE_ABS_POST = re.compile(r"https?://([A-Za-z0-9.-]+)/post/([0-9A-Za-z_-]+)", re.I)
_RE_REL_POST = re.compile(r"""['"](/post/[0-9A-Za-z_-]+)['"]""")
_RE_PATH_PAGE = re.compile(r"/page/(\d+)(?:/|$)", re.I)


def normalize_homepage_url(url: str) -> str:
    """规范主页链接：补协议、去查询串/锚点、路径补 ``/``。

    分享/收藏来的链接常带 ``?act=…``（README 里提过要删掉问号后的内容），
    这些参数对主页扫描没用，统一清掉，返回 ``scheme://host/path/``；无法解析返回空串。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.netloc:
        return ""
    path = parts.path or "/"
    if not path.endswith("/"):
        path += "/"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def _host_key(hostname: str) -> str:
    host = (hostname or "").lower().strip(".")
    return host[4:] if host.startswith("www.") else host


def _canonical_post_url(href: str, base_url: str, home_host: str) -> str:
    """把 href 规范成同一作者域名下的 ``https://host/post/<slug>``；不合法返回空串。"""
    href = str(href or "").strip()
    if not href or href.startswith(("#", "javascript:", "mailto:")):
        return ""
    full = urljoin(base_url, href)
    parts = urlsplit(full)
    if parts.scheme.lower() not in ("http", "https"):
        return ""
    if _host_key(parts.hostname or "") != home_host:
        return ""
    path = parts.path or ""
    if not RE_POST_PATH.match(path):
        return ""
    return "https://{}{}".format(parts.netloc.lower(), path.rstrip("/"))


def extract_post_links(html: str, homepage_url: str, page_url: str = "") -> list[str]:
    """从一页主页 HTML 里提取作者的博客链接（规范化、去重、保持出现顺序）。"""
    if not html:
        return []
    base = normalize_homepage_url(homepage_url) or homepage_url
    home_host = _host_key(urlsplit(base).hostname or "")
    if not home_host:
        return []
    page_base = page_url or base

    parse = etree.HTML(html)
    hrefs = parse.xpath("//a/@href") if parse is not None else []

    found: list[str] = []
    seen: set = set()

    def add(href: str) -> None:
        url = _canonical_post_url(href, page_base, home_host)
        if url and url not in seen:
            seen.add(url)
            found.append(url)

    for href in hrefs:
        add(href)

    if not found:
        # 有的模板不输出 <a> 或在 JS/JSON 里存文章地址：从原文里捞绝对地址兜底。
        text = html.replace("\\/", "/")
        for match in _RE_ABS_POST.finditer(text):
            if _host_key(match.group(1)) != home_host:
                continue
            add("/post/{}".format(match.group(2)))
        if not found:
            for match in _RE_REL_POST.finditer(text):
                add(match.group(1))
    return found


def set_page_param(url: str, page: int) -> str:
    """给主页 URL 加上/替换 ``page`` 查询参数（用于没有「下一页」链接时的兜底翻页）。"""
    base = normalize_homepage_url(url) or str(url)
    parts = urlsplit(base)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    pairs.append(("page", str(int(page))))
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", urlencode(pairs), ""))


def _page_from_url(url: str) -> int:
    """从 URL 里取页码（``?page=N`` 或 ``/page/N``），取不到返回 0。"""
    parts = urlsplit(url)
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "page" and value.isdigit():
            return int(value)
    match = _RE_PATH_PAGE.search(parts.path or "")
    return int(match.group(1)) if match else 0


def _page_number(url: str) -> int:
    """同 :func:`_page_from_url`，但取不到页码时按第 1 页算。"""
    return _page_from_url(url) or 1


def _page_key(url: str):
    """判断「是不是同一页」用的键：忽略缓存刷新参数 ``t`` / ``_``。"""
    parts = urlsplit(url)
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                   if k not in ("t", "_"))
    return (parts.netloc.lower(), parts.path or "/", tuple(query))


def find_next_page_url(html: str, page_url: str, homepage_url: str = "") -> str:
    """在已扫描的一页 HTML 里找「下一页」链接（绝对 URL）；找不到返回空串。

    优先认显式的下一页控件（``rel=next``、class/id/title 含 next、文字「下一页/下页」），
    其次认只有数字的分页（``?page=2`` 或 ``/page/2``）。不会返回文章链接或跨域链接。
    """
    if not html:
        return ""
    home = normalize_homepage_url(homepage_url) or normalize_homepage_url(page_url)
    home_host = _host_key(urlsplit(home).hostname or "")
    base = page_url or home
    parse = etree.HTML(html)
    if parse is None:
        return ""

    cur = _page_number(base)
    candidates: list = []
    for order, link in enumerate(parse.xpath("//a[@href]")):
        href = str(link.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        full = urljoin(base, href)
        parts = urlsplit(full)
        if parts.scheme.lower() not in ("http", "https"):
            continue
        if _host_key(parts.hostname or "") != home_host:
            continue
        path = parts.path or "/"
        if "/post/" in path:  # 文章链接 / 下一篇，不是翻页
            continue
        clean = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        if _page_key(clean) == _page_key(base):
            continue

        target = _page_from_url(full)
        raw_attrs = " ".join(str(link.get(k) or "") for k in
                             ("class", "id", "rel", "title", "aria-label")).lower()
        text = "".join(link.itertext()).strip().lower()
        if any(word in text for word in ("上一页", "上页", "previous", "prev")) \
                or "prev" in re.findall(r"[a-z]+", raw_attrs):
            continue

        explicit = ("next" in raw_attrs or "nxt" in raw_attrs
                    or "下一页" in raw_attrs or "下一页" in text or "下页" in text
                    or text in ("next", "next page", "›", "»", ">"))
        if explicit:
            if target and target <= cur:  # 指回已看过的页，不跟
                continue
            path_low = parts.path.lower()
            pagination_like = bool(target) or "page" in full.lower() or "next" in path_low \
                or "下一页" in raw_attrs
            if not pagination_like:  # class 碰巧叫 next 的轮播/导航链接，不跟
                continue
            score = 10 + (5 if target else 0)
        elif target > cur:  # 纯数字分页（如「2」「3」），只往后走
            score = 3
        else:
            continue
        candidates.append((-score, target or 10 ** 6, order, clean))

    if not candidates:
        return ""
    candidates.sort()
    return candidates[0][3]


def fetch_homepage_html(ctx: TaskContext, homepage_url: str, page_url: str) -> str:
    """请求一页主页 HTML。失败抛 :class:`NetworkError`（上层决定是否按末尾处理）。"""
    parts = urlsplit(homepage_url)
    headers = dict(HEADERS_TEMPLATE)
    headers["Host"] = parts.netloc
    headers["Referer"] = homepage_url
    session = ctx.session()
    try:
        resp = session.get(page_url, headers=headers, cookies=ctx.account.cookie_dict(),
                           timeout=30)
    except Exception as exc:  # noqa: BLE001 - requests 的异常统一转成可读错误
        raise NetworkError("请求主页页面失败：{}（{}）".format(page_url, exc)) from exc
    if resp.status_code >= 400:
        raise NetworkError("请求主页页面失败：{} 返回状态码 {}".format(page_url, resp.status_code))
    return resp.content.decode("utf-8", errors="replace")


def homepage_extract(ctx: TaskContext, homepage_url: str, page: int) -> list[str]:
    """取主页第 ``page`` 页里的博客链接（兼容旧调用方式）。"""
    base = normalize_homepage_url(homepage_url) or homepage_url
    page_url = set_page_param(base, page)
    html = fetch_homepage_html(ctx, base, page_url)
    return extract_post_links(html, base, page_url)


class HomepageTask(BaseTask):
    tid = "homepage"
    name = "主页扫描（多种模板，含仅自己可见）"
    summary = "翻作者主页（支持多种主页模板），把所有博客链接导成 links.txt，供「单篇保存」使用"
    config_class = HomepageConfig
    order = 50

    def run(self, ctx: TaskContext, cfg: HomepageConfig):
        cfg.validate()
        base_dir = self.base_dir_of(cfg)
        os.makedirs(base_dir, exist_ok=True)
        out_path = cfg.output if os.path.isabs(cfg.output) else os.path.join(base_dir, cfg.output)

        homepage_url = normalize_homepage_url(cfg.url)
        if not homepage_url:
            raise ConfigError("主页链接无法解析：{}（应形如 https://xxx.lofter.com/）".format(cfg.url))
        ctx.log("扫描主页：{}".format(homepage_url))

        all_links: list[str] = []
        seen: set = set()
        scanned = 0
        page = 1
        page_url = set_page_param(homepage_url, 1)
        visited_pages = {_page_key(page_url)}

        while True:
            if page > MAX_PAGES:
                ctx.warn("已扫描 {} 页仍未结束，达到上限 {}，停止".format(scanned, MAX_PAGES))
                break
            ctx.check_cancel()
            try:
                html = fetch_homepage_html(ctx, homepage_url, page_url)
            except NetworkError as exc:
                if page == 1:
                    raise
                ctx.log("第 {} 页取不到，按已到末尾处理：{}".format(page, exc))
                break
            scanned += 1

            links = extract_post_links(html, homepage_url, page_url)
            if not links:
                ctx.log("第 {} 页没有博客链接，结束".format(page))
                break
            new_links = [link for link in links if link not in seen]
            if not new_links:
                ctx.log("第 {} 页 {} 个链接都是已见过的，停止（模板不翻页或已到最后一页）".format(
                    page, len(links)))
                break
            for link in new_links:
                seen.add(link)
                all_links.append(link)
            ctx.log("第 {} 页 链接数 {}（新增 {}，累计 {}）".format(
                page, len(links), len(new_links), len(all_links)))
            ctx.progress(page, 0, "已扫 {} 页，{} 个链接".format(page, len(all_links)))

            next_page = page + 1
            next_url = find_next_page_url(html, page_url, homepage_url)
            if next_url and _page_key(next_url) not in visited_pages:
                # 跟着页面自己的「下一页」（可能是 ?page=2&t=… 或 /page/2）
                page_url = next_url
            else:
                # 没有可跟的下一页链接：按 ?page=N 探测（旧默认模板走这条）
                page_url = set_page_param(homepage_url, next_page)
                if _page_key(page_url) in visited_pages:
                    break
            visited_pages.add(_page_key(page_url))
            page = next_page
            time.sleep(1.5)

        if not all_links:
            raise ConfigError(
                "一个链接都没扫到。请确认：\n"
                "1) 主页链接是否正确（形如 https://xxx.lofter.com/，多种主页模板都已支持）；\n"
                "2) login_auth 是否有效（仅自己可见内容和部分主题需要登录）；\n"
                "3) 主页是否需要 JS 动态渲染/点击加载更多——可先用浏览器打开确认。")

        ctx.log("共扫描 {} 页，提取 {} 个链接".format(scanned, len(all_links)))
        parent = os.path.dirname(out_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fp:
            for link in all_links:
                fp.write(link + "\n")
        ctx.log("已写入 {}".format(out_path))
