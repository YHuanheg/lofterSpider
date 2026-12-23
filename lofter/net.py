"""HTTP 层：Session 构造、登录、DWR 调用、页面/图片获取。

原代码里每个脚本各写一份请求头、各自处理 cookies。这里统一，并修掉两个真实缺陷：

1. ``useragentutil.get_headers()`` 原来返回的是**列表里那个 dict 本身**，调用方
   ``tmp_headers["Referer"] = ...`` 会永久污染全局常量，导致后续请求带上上一个
   作者的 Referer。这里返回**新字典副本**。
2. 请求返回非 2xx 时原代码一路往下走，最后在解析阶段报一个看不懂的错。
   这里显式抛 :class:`NetworkError`。
"""

from __future__ import annotations

import random
import re
import time
from typing import Mapping, Optional
from urllib.parse import urlsplit

import requests
from lxml.html import etree

from .errors import AuthError, NetworkError

__all__ = [
    "USER_AGENTS",
    "get_headers",
    "make_session",
    "login_session",
    "extract_blog_id",
    "extract_post_id",
    "post_dwr",
    "get_text",
    "fetch_bytes",
    "polite_sleep",
]

USER_AGENTS = [
    {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
    },
]

LOFTER_HOST = "www.lofter.com"
LOGIN_PAGE_URL = "http://www.lofter.com/login"


def get_headers(extra: Optional[Mapping[str, str]] = None) -> dict:
    """取一份请求头。**返回副本**，调用方随便改都不会影响别人。"""
    base = dict(random.choice(USER_AGENTS))
    if extra:
        base.update(extra)
    return base


def make_session(referer: Optional[str] = None,
                 host: Optional[str] = None,
                 cookies: Optional[Mapping[str, str]] = None) -> requests.Session:
    """建一个带标准请求头的 Session。"""
    session = requests.Session()
    session.headers = get_headers({
        "Host": host or LOFTER_HOST,
        **({"Referer": referer} if referer else {}),
    })
    if cookies:
        session.cookies.update(dict(cookies))
    return session


def login_session(login_key: str, login_auth: str, reporter=None) -> requests.Session:
    """走一次 ``lofter.com/login`` → 首页，拿到带登录 cookie 的 Session。

    等价于原 ``get_logion_session``。失败时抛 :class:`AuthError`（原代码是 ``exit()``）。
    """
    if not login_auth:
        raise AuthError("登录信息为空：请先在「登录信息」里填入 login_auth。"
                        "获取方式见 README 的『填写登录信息』一节。")

    session = requests.Session()
    session.headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/79.0.3945.88 Safari/537.36",
        "Host": LOFTER_HOST,
    }
    try:
        resp = session.get(LOGIN_PAGE_URL, params={"urschecked": "true"}, timeout=20)
    except requests.RequestException as exc:
        raise NetworkError("访问登录页失败：{}".format(exc)) from exc
    if reporter:
        reporter.debug("登录页状态码 {}".format(resp.status_code))

    session.headers["Referer"] = LOGIN_PAGE_URL
    session.cookies.set(login_key, login_auth)

    try:
        resp = session.get("http://www.lofter.com/", timeout=20)
    except requests.RequestException as exc:
        raise NetworkError("访问 lofter 首页失败：{}".format(exc)) from exc
    if reporter:
        reporter.debug("主页请求状态码 {}".format(resp.status_code))
    if resp.status_code >= 400:
        raise NetworkError("lofter 首页返回 {}，可能是网络被拦截或需要代理".format(resp.status_code))
    return session


def _control_frame_src(html: str) -> str:
    """取页面里隐藏的 ``control_frame`` iframe 地址；没有就抛异常。"""
    page = etree.HTML(html)
    return page.xpath("//body//iframe[@id='control_frame']/@src")[0]


def extract_blog_id(html: str, *, what: str = "用户主页") -> str:
    """从 ``<iframe id="control_frame" src="...blogId=xxx">`` 里抠出数字 id。

    文章页的 src 往往同时带 ``&postId=...``，必须按参数边界截断——之前直接
    ``src.split("blogId=")[1]`` 会把后面的 ``&postId=...`` 一起当成 blogId 传给接口。
    拿不到通常意味着没登录（或 cookie 过期），抛 :class:`AuthError`。
    """
    try:
        src = _control_frame_src(html)
    except (IndexError, AttributeError, TypeError) as exc:
        raise AuthError(
            "{}登录验证失败，拿不到 blogId。请检查 login_key/login_auth 是否有效、是否过期。".format(what)
        ) from exc
    match = re.search(r"[?&]blogId=(\d+)", src)
    if not match:
        raise AuthError(
            "{}登录验证失败，拿不到 blogId。请检查 login_key/login_auth 是否有效、是否过期。".format(what)
        )
    return match.group(1)


def extract_post_id(html: str) -> str:
    """从文章页 ``control_frame`` 的 src 里取数字 postId；没有则返回空串。

    反查「文章属于哪个合集」时，App 详情接口需要数字 postId，不能传 permalink
    （如 ``73bb7f9e_2ba9cecbb``，接口会返回 status 500 / 查不到合集）。
    """
    try:
        src = _control_frame_src(html)
    except (IndexError, AttributeError, TypeError):
        return ""
    match = re.search(r"[?&]postId=(\d+)", src)
    return match.group(1) if match else ""


def post_dwr(session: requests.Session, url: str, data: Mapping[str, str],
             timeout: int = 30, verify: bool = True) -> str:
    """POST 一个 DWR 接口并返回 utf-8 正文。"""
    try:
        resp = session.post(url, data=data, timeout=timeout, verify=verify)
    except requests.RequestException as exc:
        raise NetworkError("请求 {} 失败：{}".format(url, exc)) from exc
    if resp.status_code >= 400:
        raise NetworkError("{} 返回状态码 {}".format(url, resp.status_code))
    return resp.content.decode("utf-8", errors="replace")


def get_text(session: Optional[requests.Session], url: str, *,
             referer: Optional[str] = None,
             cookies: Optional[Mapping[str, str]] = None,
             timeout: int = 30) -> str:
    """GET 一个 HTML 页面并返回 utf-8 正文。

    给了 ``session`` 就走 session（沿用 UA / cookie），否则用一套新请求头。
    **Host 永远按目标 URL 填**：``ctx.session()`` 默认带的是 ``Host: www.lofter.com``，
    拿它去请求作者子域名（``xxx.lofter.com/view``、文章页）会被服务端按 Host 路由到
    www 上返回 404——作者主页抓取的 404 就是这么来的。
    """
    headers = {}
    host = urlsplit(url).netloc
    if host:
        headers["Host"] = host
    if referer:
        headers["Referer"] = referer
    try:
        if session is not None:
            resp = session.get(url, headers=headers or None, cookies=cookies, timeout=timeout)
        else:
            resp = requests.get(url, headers=get_headers(headers or None), cookies=cookies,
                                timeout=timeout)
    except requests.RequestException as exc:
        raise NetworkError("请求 {} 失败：{}".format(url, exc)) from exc
    if resp.status_code >= 400:
        raise NetworkError("{} 返回状态码 {}".format(url, resp.status_code))
    return resp.content.decode("utf-8", errors="replace")


DOWNLOAD_CHUNK = 64 * 1024


def _declared_size(resp, already: int) -> Optional[int]:
    """从响应头推断**整个文件**的字节数；推断不出来返回 ``None``。

    * 有 ``Content-Range: bytes 100-999/1000`` → 1000（续传时必须看它）；
    * 只有 ``Content-Length`` → 它就是本段长度，加上已收到的才是整份大小。
    """
    content_range = resp.headers.get("Content-Range") or ""
    if "/" in content_range:
        tail = content_range.rsplit("/", 1)[-1].strip()
        if tail.isdigit():
            return int(tail)
    length = (resp.headers.get("Content-Length") or "").strip()
    if length.isdigit():
        return already + int(length)
    return None


def _backoff(attempt: int) -> None:
    time.sleep(min(0.5 * (2 ** (attempt - 1)), 4.0))


def fetch_bytes(session: Optional[requests.Session], url: str, *,
                referer: Optional[str] = None,
                cookies: Optional[Mapping[str, str]] = None,
                timeout: int = 60,
                retries: int = 3) -> bytes:
    """下载二进制内容（图片等）。

    lofter 的 ``imglf`` 图床对部分链接校验 Referer，所以调用方应尽量给 referer。

    **断流自动续传**：图床 / CDN / 中间代理会在大响应传到一半时断开连接，报
    ``IncompleteRead(N bytes read, M more expected)``（实测一次合集下载里出现 127 次，
    占全部图片失败的 100%）。所以这里 ``stream=True`` 逐块收，断掉之后用 HTTP ``Range``
    **从已收到的位置继续**，而不是整份重下——既更容易成功，也省流量。

    一个容易写错的关键点：**续传必须 ``Accept-Encoding: identity``**。
    带压缩的响应里 Range 偏移量指的是**压缩后**的字节流，拿到半截 gzip 根本解不开，
    续传出来的文件是坏的。图片本身已经压缩过，关掉传输压缩没什么损失。

    :param retries: 总尝试次数（含首次）。4xx（除 429）不重试——那是 Referer / 防盗链问题。
    """
    headers = get_headers({"Referer": referer} if referer else None)
    headers["Accept-Encoding"] = "identity"
    attempts = max(1, int(retries))
    buffer = bytearray()
    last_error = ""

    for attempt in range(1, attempts + 1):
        request_headers = dict(headers)
        if buffer:
            request_headers["Range"] = "bytes={}-".format(len(buffer))

        try:
            if session is not None:
                resp = session.get(url, headers=request_headers, cookies=cookies,
                                   timeout=timeout, stream=True)
            else:
                resp = requests.get(url, headers=request_headers, cookies=cookies,
                                    timeout=timeout, stream=True)
        except requests.RequestException as exc:
            last_error = "{}: {}".format(type(exc).__name__, exc)
            if attempt < attempts:
                _backoff(attempt)
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            last_error = "状态码 {}".format(resp.status_code)
            resp.close()
            if attempt < attempts:
                _backoff(attempt)
            continue
        if resp.status_code >= 400:
            resp.close()
            raise NetworkError("下载 {} 返回状态码 {}".format(url, resp.status_code))

        try:
            with resp:
                if buffer and resp.status_code == 200:
                    # 服务端不支持 Range，只能丢掉已有进度整份重下
                    buffer = bytearray()
                already = len(buffer)
                declared = _declared_size(resp, already)
                for chunk in resp.iter_content(DOWNLOAD_CHUNK):
                    if chunk:
                        buffer.extend(chunk)
                if declared is not None and len(buffer) < declared:
                    # 中途断流：带着已经收到的进度进下一轮，用 Range 续传
                    raise requests.exceptions.ChunkedEncodingError(
                        "只收到 {}/{} 字节".format(len(buffer), declared))
                return bytes(buffer)
        except requests.RequestException as exc:
            last_error = "{}: {}".format(type(exc).__name__, exc)
            if attempt < attempts:
                _backoff(attempt)
            continue

    raise NetworkError(
        "下载 {} 失败（已重试 {} 次，累计收到 {} 字节）：{}".format(
            url, attempts, len(buffer), last_error or "未知原因"))


def polite_sleep(lo: float = 1.0, hi: float = 2.0, reporter=None) -> None:
    """随机 sleep，降低被限流的概率。被取消时可提前跳出。"""
    delay = random.uniform(lo, hi) if hi > lo else lo
    if reporter is not None:
        end = time.time() + delay
        while time.time() < end:
            reporter.check_cancel()
            time.sleep(min(0.2, end - time.time()))
    else:
        time.sleep(delay)
