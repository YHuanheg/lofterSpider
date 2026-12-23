"""l9：保存某个作者主页的所有文章与文本（原 ``l9_author_txt.py``）。

比 l4 多做三件事：

1. 先用**第一篇**博客自动匹配正文模板（7 个候选 + 通用兜底），后续所有博客复用；
2. 可选抓评论；
3. 可选章节合并（把标题里含指定词的文章按发表顺序拼成一本）。

迁移时保留了一个坑位提示：原 ``merge_chapter_al``（章节合并 v2）写文件写在了循环里，
属于废弃分支，这里保留同名函数但修正了缩进，且默认不会被调用。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections import Counter
from urllib.parse import unquote, urlsplit

from lxml.html import etree

from .. import templates
from ..archive import ENTRY_PATTERN_TXT, fetch_archive_entries, parse_archive_txt_entries
from ..config import AuthorTxtConfig
from ..errors import ConfigError, NetworkError
from ..net import extract_blog_id, get_text
from ..progress import read_json
from ..utils import (dedup_filename, filter_img_urls, js_unescape_utf8, tag_match,
                     normalize_author_url, repair_surrogates, ts_to_datetime_str)
from .base import BaseTask, TaskContext

__all__ = ["AuthorTxtTask"]

COMMENT_DWR = "https://www.lofter.com/dwr/call/plaincall/PostBean.getPostResponses.dwr"
RE_IMG_NEW = re.compile(r'"(http[s]{0,1}://imglf\d{0,1}.lf\d*.[0-9]{0,3}.net.*?)"')
RE_IMG_OLD = re.compile(r'"(http[s]{0,1}://imglf\d.nosdn\d*.[0-9]{0,3}\d.net.*?)"')


# --------------------------------------------------------------- 作者信息
def resolve_author(ctx: TaskContext, author_url: str) -> tuple[str, str, str]:
    author_url = normalize_author_url(author_url) or author_url
    host = urlsplit(author_url).netloc
    view_url = author_url + "view"
    html = get_text(ctx.session(host=host, referer=view_url), view_url,
                    cookies=ctx.account.cookie_dict(), referer=view_url)
    page = etree.HTML(html)
    author_id = extract_blog_id(html, what="作者归档页")

    m = re.search(r"http[s]*://(.*).lofter.com/", author_url)
    if not m:
        raise ConfigError("作者链接格式不对：{}".format(author_url))
    author_ip = m.group(1)

    try:
        author_name = page.xpath("//title//text()")[0].replace("归档 - ", "")
    except IndexError:
        author_name = ctx.ask("解析作者名时出现异常，请手动输入作者名", default=author_ip)
        if not author_name:
            author_name = author_ip
    ctx.log("作者名 {}，lofter 三级域名 {}，主页链接 {}".format(author_name, author_ip, author_url))
    return author_id, author_ip, author_name


# ------------------------------------------------------------------ 抓评论
def fetch_comments(ctx: TaskContext, parse) -> list[str]:
    """抓一篇博客下的所有评论，返回排好序的文本行。"""
    frames = parse.xpath("//iframe[@id='comment_frame']/@src")
    if not frames:
        return []
    m = re.search(r"pid=(\d+)&bid=", frames[0])
    if not m:
        return []

    param0 = m.group(1)
    headers = {
        "Host": "www.lofter.com",
        "Origin": "https://www.lofter.com",
        "Referer": "https:" + frames[0],
        "Accept-Encoding": "gzip, deflate",
    }
    number1, number2 = 50, 0
    all_comm_str = ""
    comm_list: list[str] = []

    while True:
        ctx.check_cancel()
        comm_data = {
            "callCount": "1",
            "scriptSessionId": "${scriptSessionId}187",
            "httpSessionId": "",
            "c0-scriptName": "PostBean",
            "c0-methodName": "getPostResponses",
            "c0-id": "0",
            "c0-param0": "number:{}".format(param0),
            "c0-param1": "number:{}".format(number1),
            "c0-param2": "number:{}".format(number2),
            "batchId": "334950",
        }
        number2 += number1
        try:
            resp = ctx.session().post(COMMENT_DWR, data=comm_data, headers=headers, timeout=30)
            comm_text = resp.content.decode("utf-8")
        except Exception as exc:
            ctx.warn("抓评论失败：{}".format(exc))
            break
        all_comm_str += comm_text
        comm_infos = comm_text.split("anonymousUser")[1:]
        if not comm_infos:
            break

        for comm_info in comm_infos:
            try:
                sid = re.search(r"(s\d+)\.appVersion", comm_info).group(1)
                comm_content = js_unescape_utf8(
                    re.search(sid + r'\.content="(.*?)";', comm_info).group(1))
                publish_time = re.search(sid + r'\.publishTime=(\d+);', comm_info).group(1)
                published = ts_to_datetime_str(publish_time)

                publisher_sid = re.search(sid + r"\.publisherMainBlogInfo=(.*?);", comm_info).group(1)
                publisher_nickname = _nickname(publisher_sid, comm_info, all_comm_str)
                publisher_blogname = _blogname(publisher_sid, comm_info, all_comm_str)

                reply_sid = re.search(sid + r"\.replyBlogInfo=(.*?);", comm_info).group(1)
                if reply_sid == "null":
                    reply_nickname = reply_blogname = ""
                else:
                    reply_nickname = _nickname(reply_sid, comm_info, all_comm_str)
                    reply_blogname = _blogname(reply_sid, comm_info, all_comm_str)

                if reply_nickname:
                    comm_list.append("{} {}[{}] 回复 {}[{}]：{}".format(
                        published, publisher_nickname, publisher_blogname,
                        reply_nickname, reply_blogname, comm_content))
                else:
                    comm_list.append("{}  {}[{}]：{}".format(
                        published, publisher_nickname, publisher_blogname, comm_content))
            except (AttributeError, IndexError):
                continue

    return comm_list[::-1]


def _nickname(sid: str, comm_info: str, all_comm_str: str) -> str:
    match = re.search(sid + r'\.blogNickName="(.*?)";', comm_info)
    if not match:
        match = re.search(sid + r'\.blogNickName="(.*?)";', all_comm_str)
    if not match:
        return ""
    return js_unescape_utf8(match.group(1))


def _blogname(sid: str, comm_info: str, all_comm_str: str) -> str:
    match = re.search(sid + r'\.blogName="(.*?)";', comm_info)
    if not match:
        match = re.search(sid + r'\.blogName="(.*?)";', all_comm_str)
    if not match:
        return ""
    return js_unescape_utf8(match.group(1))


# ------------------------------------------------------------------ 保存
STATE_FILE = "_author_txt_state.json"


def _state_path(article_path: str) -> str:
    return os.path.join(article_path, STATE_FILE)


def _load_state(article_path: str) -> dict:
    """读增量/断点状态（原文链接 → 已保存文件）；不存在或损坏时当空状态。"""
    try:
        with open(_state_path(article_path), "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        data = {}
    posts = data.get("posts") if isinstance(data, dict) else {}
    return {"version": 1, "posts": posts if isinstance(posts, dict) else {}}


def _save_state(article_path: str, state: dict) -> None:
    path = _state_path(article_path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(state, fp, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _candidate_filename(title: str, author_name: str, blog_type: str) -> str:
    from ..utils import sanitize_filename

    if blog_type == "article":
        raw = "{} by {}.txt".format(title, author_name)
    else:
        raw = "{}.txt".format(title)
    return sanitize_filename(raw, fullwidth_comma=True)


def _file_ready(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _write_article_atomic(article_path: str, file_name: str, article: str) -> None:
    """先写 .part 再原子替换，避免中断留下半截 .txt 被当成已保存。"""
    path = os.path.join(article_path, file_name)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as fp:
        fp.write(article)
    os.replace(tmp, path)


def save_file(ctx: TaskContext, cfg: AuthorTxtConfig, blog_infos: list[dict],
              author_name: str, author_ip: str, article_path: str) -> list[str]:
    """逐篇保存文章/文本，返回全部对应文件名（按归档顺序）。

    增量与断点（``_author_txt_state.json`` 记录原文链接 → 本地文件）：

    * ``skip_existing=True``：记录里有且文件非空就跳过，连正文页都不请求（只补新文章）；
    * ``skip_existing=False``：重抓并覆盖同一个文件（保存更新，不再产生「(2)」副本）；
    * 正文先写 ``.part`` 再原子替换，状态每篇更新一次；中断后重跑不会丢进度或留下半截文件；
    * 兼容旧输出：没有状态文件时，按原命名规则算出的同名文件已存在且非空也会被认作已保存并补记状态。
    """
    if not blog_infos:
        return []
    author_name = repair_surrogates(author_name)
    state = _load_state(article_path)
    posts = state["posts"]
    used_files = {str(entry.get("file")) for entry in posts.values()
                  if isinstance(entry, dict) and entry.get("file")}
    template_id = None
    template_cancelled = False
    all_file_name: list[str] = []
    total = len(blog_infos)
    join_word = "\n" * max(0, int(cfg.additional_break))
    state_dirty = False

    def ensure_template(parse) -> bool:
        """第一次真要保存时才匹配正文模板（全部跳过时一个请求都不发）。"""
        nonlocal template_id, template_cancelled
        if template_id is not None:
            return not template_cancelled
        template_id = templates.matcher(parse)
        ctx.log("文字匹配模板为模板 {}".format(template_id))
        if template_id == templates.TEMPLATE_GENERIC:
            ctx.warn("模板 0 是通用兜底模板，正文之外可能掺入别的内容，也可能有内容缺失。")
            # 原脚本在这里强制 input("ok")；无人值守时只告警不阻塞
            if not ctx.confirm_if_interactive("使用通用模板继续保存？", default=True):
                ctx.log("已退出（未保存）")
                template_cancelled = True
                return False
        return True

    for index, blog in enumerate(blog_infos, 1):
        ctx.check_cancel()
        title = repair_surrogates(blog["title"])
        print_title = repair_surrogates(blog["print_title"])
        public_time = blog["time"]
        url = blog["url"]
        blog_type = blog["blog_type"]

        entry = posts.get(url)
        existing_file = str(entry.get("file") or "") if isinstance(entry, dict) else ""

        if cfg.skip_existing:
            saved_file = ""
            if existing_file and _file_ready(os.path.join(article_path, existing_file)):
                saved_file = existing_file
            elif not existing_file:
                candidate = _candidate_filename(title, author_name, blog_type)
                if candidate not in used_files and _file_ready(os.path.join(article_path, candidate)):
                    saved_file = candidate
                    posts[url] = {"file": candidate, "title": title, "time": public_time,
                                  "saved_at": int(time.time()),
                                  "size": os.path.getsize(os.path.join(article_path, candidate))}
                    used_files.add(candidate)
                    state_dirty = True
            if saved_file:
                ctx.log("已保存过，跳过：{}".format(saved_file))
                ctx.count("已存在跳过")
                all_file_name.append(saved_file)
                ctx.progress(index, total, "跳过已保存")
                continue

        ctx.log("准备保存：{}，原文链接：{}".format(print_title, url))
        if blog_type == "article":
            head = "{} by {}[{}]\n发表时间：{}\n原文链接： {}".format(
                title, author_name, author_ip, public_time, url)
        else:
            head = "{}\n原文链接： {}".format(title, url)

        try:
            content = get_text(ctx.session(), url, cookies=ctx.account.cookie_dict(), referer=url)
        except NetworkError as exc:
            ctx.warn("读取博客失败，跳过：{}".format(exc))
            continue

        blog_tags = re.findall(r'"http[s]{0,1}://.*?.lofter.com/tag/(.*?)"', content)
        blog_tags = [unquote(t, "utf-8").replace("\xa0", " ") for t in blog_tags]
        if not tag_match(blog_tags, cfg.target_tags, cfg.tags_filter_mode):
            ctx.log("博客 {} 不包含指定 tag，跳过".format(print_title))
            continue

        parse = etree.HTML(content)
        if not ensure_template(parse):
            break
        article_content = templates.get_content(parse, template_id, title, blog_type, join_word)

        comments = fetch_comments(ctx, parse) if cfg.get_comm else []

        illustration = RE_IMG_NEW.findall(content)
        if not filter_img_urls(illustration, blog_type):
            illustration = RE_IMG_OLD.findall(content)
        illustration = filter_img_urls(illustration, blog_type)
        tail = ("博客中包含的图片：\n" + "\n".join(illustration)) if illustration else ""

        article = head + "\n\n\n\n" + article_content + "\n\n\n" + tail
        if comments:
            article += "\n\n\n-----评论-----\n\n" + "\n".join(comments)
        # 评论/标题里的 JS 转义 emoji 可能变成代理码点，直接写 UTF-8 会抛
        # UnicodeEncodeError: surrogates not allowed；合并成正常字符后再落盘。
        article = repair_surrogates(article)

        if existing_file:
            file_name = existing_file
        else:
            file_name = _candidate_filename(title, author_name, blog_type)
            if cfg.skip_existing:
                file_name = dedup_filename(file_name, article, article_path, "txt")
            else:
                # 更新已有文件：旧版本没有状态文件时也认原命名文件并原地覆盖
                legacy_path = os.path.join(article_path, file_name)
                if file_name in used_files or not os.path.exists(legacy_path):
                    file_name = dedup_filename(file_name, article, article_path, "txt")

        _write_article_atomic(article_path, file_name, article)
        used_files.add(file_name)
        is_update = isinstance(entry, dict) and bool(existing_file)
        posts[url] = {"file": file_name, "title": title, "time": public_time,
                      "saved_at": int(time.time()), "size": os.path.getsize(
                          os.path.join(article_path, file_name))}
        _save_state(article_path, state)
        state_dirty = False
        ctx.log("{} {}（{} 字）".format("已更新" if is_update else "保存完毕",
                                      file_name, len(article)))
        ctx.count("已更新文章" if is_update else "已保存文章")
        all_file_name.append(file_name)
        ctx.progress(index, total, "保存文章/文本")

        time.sleep(0.5)

    if state_dirty:
        _save_state(article_path, state)
    if template_cancelled:
        return []
    return all_file_name


# --------------------------------------------------------------- 章节合并
def merge_chapter(ctx: TaskContext, merge_titles: list[str], auto_detect: bool,
                  file_path: str, additional_index: bool,
                  all_file_names: list[str]) -> None:
    """章节合并 v3：按归档顺序（即发表顺序）拼接同名章节。"""
    if not all_file_names:
        ctx.warn("没有可合并的文件")
        return
    ctx.log("开始章节合并")
    merge_path = os.path.join(file_path, "merge_file")
    origin_path = os.path.join(file_path, "origin_file")
    for path in (merge_path, origin_path):
        os.makedirs(path, exist_ok=True)

    author_name = all_file_names[0].split("by ")[-1].split(".txt")[0]

    if auto_detect:
        ctx.log("已开启自动章节合并，检索需合并的文章")
        counter: Counter = Counter()
        for filename in all_file_names:
            counter[filename.split("(")[0].split("（")[0]] += 1
        for name, count in counter.items():
            if count > 1 and name not in merge_titles:
                merge_titles.append(name)

    ctx.log("以下标题的文章将被合并：{}".format(merge_titles))
    moved: set[str] = set()
    for merge_title in merge_titles:
        chapters = [name for name in all_file_names if merge_title in name]
        if not chapters:
            continue
        moved.update(chapters)

        result = ""
        for index, chapter in enumerate(chapters, 1):
            with open(os.path.join(file_path, chapter), "r", encoding="utf-8") as fp:
                body = fp.read()
            if additional_index:
                body = "第{}章\n".format(index) + body
            result += body + "\n\n"
        with open(os.path.join(merge_path, "{} by {}.txt".format(merge_title, author_name)),
                  "w", encoding="utf-8") as fp:
            fp.write(result)
        ctx.log("{} 共 {} 章，合并完成".format(merge_title, len(chapters)))
        ctx.log("包括文件：{}".format(
            [name.split("by")[0] for name in chapters] if _printable(chapters) else "[文件名含特殊字符，无法输出]"))

    for filename in moved:
        shutil.move(os.path.join(file_path, filename), os.path.join(origin_path, filename))
    ctx.log("章节合并结束，合并后的文件位于 {}，源文件已移动到 {}".format(merge_path, origin_path))


def _printable(names: list[str]) -> bool:
    """文件名里可能有 emoji，打印时会炸（原脚本踩过），这里先探测一下。"""
    import sys

    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        for name in names:
            name.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


class AuthorTxtTask(BaseTask):
    tid = "author_txt"
    name = "保存作者主页的文章与文本（PC 端）"
    summary = "翻作者归档页，把文章/文本正文抽出来存成 txt，可选抓评论与章节合并"
    config_class = AuthorTxtConfig
    order = 30

    def run(self, ctx: TaskContext, cfg: AuthorTxtConfig):
        cfg.validate()
        base_dir = self.base_dir_of(cfg)
        author_url = normalize_author_url(cfg.author_url) or cfg.author_url
        author_id, author_ip, author_name = resolve_author(ctx, author_url)

        article_root = os.path.join(base_dir, "article")
        # 与原脚本一致：作者名里的非法字符统一换成下划线（保证老用户的目录名不变）
        article_path = os.path.join(article_root, re.sub(r'[<>:"/\\|?*]', "_", author_name))
        for path in (article_root, article_path):
            os.makedirs(path, exist_ok=True)

        ctx.stage("阶段1：获取归档页")
        session = ctx.session(host=urlsplit(author_url).netloc,
                              referer=author_url + "view")
        entries = fetch_archive_entries(
            session, author_url, author_id, query_num=50,
            start_time=cfg.start_time, end_time=cfg.end_time,
            entry_pattern=ENTRY_PATTERN_TXT, reporter=ctx.reporter)
        blog_infos = parse_archive_txt_entries(
            entries, author_url, author_name, start_time=cfg.start_time,
            end_time=cfg.end_time, reporter=ctx.reporter)

        if not blog_infos:
            ctx.warn("作者主页中无文本/文字博客，无需爬取")
            return

        ctx.stage("阶段2：抓取并保存正文")
        all_file_name = save_file(ctx, cfg, blog_infos, author_name, author_ip, article_path)
        all_file_name.reverse()  # 归档是从新到旧，反转成发表顺序
        ctx.log("保存完毕，共 {} 篇".format(len(all_file_name)))

        if cfg.chapter_merge_title or cfg.auto_chapter_merge_title:
            ctx.stage("阶段3：章节合并")
            merge_chapter(ctx, list(cfg.chapter_merge_title), bool(cfg.auto_chapter_merge_title),
                          article_path, bool(cfg.additional_chapter_index), all_file_name)
