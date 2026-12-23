"""离线冒烟测试 —— 不需要登录、不发任何真实请求。

运行::

    <python> tests/smoke_test.py            # 全量
    <python> tests/smoke_test.py --no-gui   # 无显示环境下跳过 GUI 构建用例

覆盖范围
--------
1. 依赖与全模块导入（``-W error::SyntaxWarning`` 下不能报错）
2. 纯函数：文件名清洗 / 重名 / 图片过滤 / tag 过滤 / DWR 转义 / 时间换算
3. 正文模板匹配（7 个模板 + 通用兜底）
4. 归档页条目解析（l4 与 l9 两套正则）
5. l13 的原始数据解析（在家造一段 DWR 响应，验证字段、tag 小写化、图片链接挑选）
6. 配置读写、类型强制、FIELDS 与 dataclass 字段一致性、旧 login_info.py 迁移
7. 进度文件语义（StageFiles）
8. Reporter 协议，含 GUI 的「跨线程提问」握手
9. l13 阶段2/3/4 的离线端到端（关掉所有保存项，纯本地跑完）
10. CLI 子进程：--list / --show-config / --help
11. GUI 无 mainloop 构建（构建 → 切任务 → 建表单 → 销毁）
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
import threading
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 用例在模块导入时就会依次执行，所以这个开关要在最前面读
NO_GUI = "--no-gui" in sys.argv

# 依赖 sys.path 已就绪，这几行必须放在上面之后
import re  # noqa: E402

from lofter.errors import TaskCancelled  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str):
    """装饰器式用例：抛异常即失败。结果边跑边打印，方便中途被中断也能看到进度。"""
    def wrapper(func):
        try:
            detail = func()
            RESULTS.append((name, True, detail or ""))
            print("  ✓ {}".format(name), flush=True)
        except Exception as exc:  # noqa: BLE001
            import traceback

            RESULTS.append((name, False, "{}: {}".format(type(exc).__name__, exc)))
            print("  ✗ {}  → {}: {}".format(name, type(exc).__name__, exc), flush=True)
            if os.environ.get("SMOKE_TRACE"):
                traceback.print_exc()
        return func

    return wrapper


def expect(condition, message: str) -> None:
    if not condition:
        raise AssertionError(message)


# ============================================================ 1. 导入与语法
@check("依赖可导入（requests / lxml / html2text）")
def t_deps():
    import html2text  # noqa: F401
    import lxml  # noqa: F401
    import requests  # noqa: F401

    return "requests {} / lxml {} / html2text {}".format(
        requests.__version__, lxml.__version__, getattr(html2text, "__version__", "?"))


@check("全模块导入无 SyntaxWarning（3.12 非法转义）")
def t_imports():
    import lofter
    from lofter import archive, config, errors, net, progress, reporter, templates, utils  # noqa: F401
    from lofter.tasks import TASKS  # noqa: F401

    problems = []
    checked = 0
    for folder in ("lofter", "cli", "gui"):
        for base, _dirs, files in os.walk(os.path.join(ROOT, folder)):
            for filename in files:
                if not filename.endswith(".py"):
                    continue
                path = os.path.join(base, filename)
                checked += 1
                with open(path, "r", encoding="utf-8") as fp:
                    source = fp.read()
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    compile(source, path, "exec")
                for item in caught:
                    if issubclass(item.category, SyntaxWarning):
                        problems.append("{}:{}".format(os.path.relpath(path, ROOT), item.lineno))
    expect(not problems, "仍有非法转义序列：{}".format(problems))
    return "lofter {} / 检查 {} 个文件，零语法告警".format(lofter.__version__, checked)


# ================================================================= 2. 纯函数
@check("utils.sanitize_filename 清洗 Windows 非法字符")
def t_sanitize():
    from lofter.utils import sanitize_filename

    raw = 'a/b|c\\d<e>f:g"h?i*j(k)\r\nl\tm'
    out = sanitize_filename(raw)
    for bad in '\\/:*?"<>|\r\n\t':
        expect(bad not in out, "{!r} 仍在 {!r} 里".format(bad, out))
    expect(out.startswith("a&b&c&d《e》f：g”h？i·j（k）"), "替换结果不符合预期：{!r}".format(out))
    expect(sanitize_filename("标题,带逗号", fullwidth_comma=True) == "标题，带逗号", "全角逗号开关失效")
    expect(sanitize_filename("标题,带逗号") == "标题,带逗号", "默认不该动半角逗号")
    return repr(out)


@check("utils.dedup_filename 同名去重语义")
def t_dedup():
    from lofter.utils import dedup_filename

    with tempfile.TemporaryDirectory() as tmp:
        name = "同名 by 作者.txt"
        with open(os.path.join(tmp, name), "w", encoding="utf-8") as fp:
            fp.write("内容A")
        expect(dedup_filename(name, "内容A", tmp, "txt") == name, "内容相同应返回原名")
        expect(dedup_filename(name, "内容B", tmp, "txt") == "同名 by 作者(2).txt", "内容不同应加 (2)")
        expect(dedup_filename("新文件.txt", "x", tmp, "txt") == "新文件.txt", "不存在应返回原名")
    return "同名→原名 / 异内容→(2) / 新文件→原名"


@check("utils 图片过滤与 tag 过滤")
def t_img_tag():
    from lofter.utils import detect_img_type, filter_img_urls, is_lofter_img, tag_match

    urls = [
        "https://imglf1.lf1.net/a.jpg?imageView",                    # 去掉裁剪参数后保留
        "https://imglf1.lf1.net/b.png",
        "https://imglf1.lf1.net/b.png",                              # 重复
        "https://imglf1.lf1.net/tiny.jpg?thumbnail=16y16",           # 缩略图尺寸 → 丢弃
        "https://example.com/c.gif?amp;16&amp;",                     # img 类型带 &amp; → 丢弃
        "https://imglf1.lf1.net/d.jpg",
    ]
    kept = filter_img_urls(urls, "img")
    expect(kept == ["https://imglf1.lf1.net/a.jpg?", "https://imglf1.lf1.net/b.png",
                    "https://imglf1.lf1.net/d.jpg"],
           "过滤结果异常：{}".format(kept))
    # 注意：`imageView` 的切法会产生一个尾随 `?`，这是原脚本就有的行为，HTTP 语义上等价
    # 同样的 &amp; 链接在 text/article 类型下不丢（保持原语义）
    kept_text = filter_img_urls(["https://example.com/e.jpg?amp;&amp;"], "text")
    expect(len(kept_text) == 1, "text 类型不该因为 &amp; 丢弃：{}".format(kept_text))
    expect(detect_img_type("x.png") == "png" and detect_img_type("x.gif") == "gif"
           and detect_img_type("x.jpg") == "jpg", "类型识别错误")
    expect(is_lofter_img("https://imglf1.lf1.net/a.jpg"), "站内图判定失败")
    expect(not is_lofter_img("https://example.com/a.jpg"), "外链被误判为站内图")
    expect(tag_match([], ["a"], "in") is True and tag_match([], ["a"], "out") is False,
           "空 tag 的 in/out 语义不符")
    expect(tag_match(["b"], [], "out") is True, "target 为空应直接放行")
    return "保留 {} 张（原 {}）".format(len(kept), len(urls))


@check("utils DWR 转义还原 / literal_list / 时间换算")
def t_escape():
    from lofter.utils import js_unescape_latin, js_unescape_utf8, literal_list, ts_ms_to_date

    expect(js_unescape_latin(r"\u4f5c\u8005") == "作者", "unicode_escape 还原失败")
    expect(js_unescape_latin("中文未转义") == "中文未转义", "非 ASCII 应退回原串而不是丢内容")
    expect(js_unescape_utf8(r"\u8bc4\u8bba") == "评论", "评论转义还原失败")
    raw = r'[{"raw":"https://x/a.jpg","orign":"https://x/a.jpg?imageView"}]'
    value = literal_list(raw)
    expect(isinstance(value, list) and value[0]["raw"] == "https://x/a.jpg", "literal_list 失败")
    expect(literal_list("这不是列表") == [], "非法输入应返回空列表而不是抛异常")
    expect(ts_ms_to_date(1689000000000).startswith("2023-07"), "时间戳换算错误")
    return "转义/字面量/时间均正确"


# ================================================================ 3. 模板匹配
@check("templates 模板识别与正文抽取")
def t_templates():
    from lxml.html import etree

    from lofter import templates

    html = '<html><body><div class="content"><div class="text">标题\n正文内容</div></div></body></html>'
    parse = etree.HTML(html)
    expect(templates.matcher(parse) == 1, "应命中模板1")
    content = templates.get_content(parse, 1, "标题", "article")
    expect("正文内容" in content and "标题" not in content, "模板1应删掉重复标题：{!r}".format(content))

    generic = etree.HTML("<html><body><div>随意</div><p>x</p></body></html>")
    expect(templates.matcher(generic) == 0, "无匹配时应返回通用模板 0")
    expect(templates.get_content(generic, 0, "t", "text"), "通用模板应能取到内容")
    return "模板1命中 / 兜底模板0 可用"


# ============================================================== 4. 归档页解析
@check("archive 归档条目解析（图片 / 文本两套）")
def t_archive():
    from lofter.archive import parse_archive_img_entries, parse_archive_txt_entries

    img_entry = ('s0.blogId=1;\ns0.imgurl="https://imglf1.lf1.net/x.jpg";'
                 's0.permalink="1a2b_100";s0.time=1689000000000;\nnoticeLinkTitle')
    txt_entry = ('s1.blogId=2;\ns1.permalink="1a2b_101";s1.time=1689000000000;'
                 r's1.title="\u6807\u9898\u4e00";s1.content="<p>x</p>";' + "\n")

    imgs = parse_archive_img_entries([img_entry], "https://a.lofter.com/")
    expect(len(imgs) == 1 and imgs[0]["blog_url"].endswith("/post/1a2b_100"), "图片条目解析失败")
    expect(imgs[0]["time"].startswith("2023-07"), "图片条目时间解析失败")

    txts = parse_archive_txt_entries([txt_entry], "https://a.lofter.com/", "作者")
    expect(len(txts) == 1 and txts[0]["title"] == "标题一", "文本条目标题解析失败")
    expect(txts[0]["blog_type"] == "article", "应判定为 article")
    expect(parse_archive_img_entries([img_entry], "https://a.lofter.com/",
                                     end_time="2000-01-01") == [], "结束时间过滤失效")
    return "图片/文本条目、时间过滤均正确"


# ================================================= 5. l13 原始数据解析（离线）
DWR_BLOB = (
    r's1.blogPageUrl="https://writer.lofter.com/post/1a2b_100";'
    r's1.opTime=1690000000000;'
    r's1.hot=88;'
    r's1.blogNickName="\u4f5c\u8005\u7532";'
    r's1.publishTime=1689000000000;'
    r's1.tags="\u6807\u7b7eA,\u6807\u7b7eB";'
    r's1.title="\u957f\u6587\u7ae0";'
    r's1.content="<p>\u6b63\u6587\u4e00</p>";'
    "\n\n"
    r's2.blogPageUrl="https://writer.lofter.com/post/1a2b_101";'
    r's2.opTime=1690000001000;'
    r's2.hot=1;'
    r's2.blogNickName="\u4f5c\u8005\u7532";'
    r's2.publishTime=1689000001000;'
    r's2.tags="";'
    r's2.title="";'
    r's2.content="<p>\u65e0\u6807\u9898\u6b63\u6587</p>";'
    "\n\n"
    r's3.blogPageUrl="https://writer.lofter.com/post/1a2b_102";'
    r's3.opTime=1690000002000;'
    r's3.hot=500;'
    r's3.blogNickName="\u4f5c\u8005\u4e59";'
    r's3.publishTime=1689000002000;'
    r's3.tags="\u56fe\u96c6";'
    r's3.title="\u56fe\u96c6";'
    r's3.content="<p></p>";'
    r's3.originPhotoLinks="[{\"raw\":\"https://imglf1.lf1.net/a.jpg\",'
    r'\"orign\":\"https://imglf1.lf1.net/a.jpg?imageView\"}]";'
)


@check("l13 原始数据解析（字段 / tag 小写化 / 图片挑选）")
def t_l13_parse():
    from lofter.config import LikeShareTagConfig
    from lofter.reporter import NullReporter
    from lofter.tasks.like_share_tag import format_entries
    from lofter.tasks.base import TaskContext

    with tempfile.TemporaryDirectory() as tmp:
        cfg = LikeShareTagConfig(mode="tag", url="https://www.lofter.com/tag/x/total")
        ctx = TaskContext.__new__(TaskContext)  # 只需要 reporter
        ctx.reporter = NullReporter()
        favs = DWR_BLOB.split("\n\n")
        format_entries(ctx, cfg, favs, DWR_BLOB, tmp)

        blogs = json.load(open(os.path.join(tmp, "format_blogs_info.json"), encoding="utf-8"))
        expect(len(blogs) == 3, "应解析出 3 条，实际 {}".format(len(blogs)))
        first = blogs[0]
        expect(first["title"] == "长文章", "标题解码失败：{!r}".format(first["title"]))
        expect(first["author name"] == "作者甲", "作者名解码失败：{!r}".format(first["author name"]))
        expect(first["tags"] == ["标签a", "标签b"], "tag 应小写化：{}".format(first["tags"]))
        expect(first["author ip"] == "writer", "三级域名解析失败：{!r}".format(first["author ip"]))
        expect(blogs[1]["tags"] == [] and blogs[1]["title"] == "", "空 tag / 空标题处理异常")
        expect(blogs[2]["img urls"] == ["https://imglf1.lf1.net/a.jpg"],
               "图片链接挑选失败：{}".format(blogs[2]["img urls"]))
    return "3 条记录：标题/作者/tag/图片链接全部正确"


@check("l13 分类 / key tag / tag 统计")
def t_l13_classify():
    from lofter.tasks.like_share_tag import (article_folder, classify, count_tag, count_type,
                                             update_key_tag)
    from lofter.config import LikeShareTagConfig

    blogs = [
        {"img urls": ["a.jpg"], "long article content": "", "title": "t", "tags": ["插画", "原创"],
         "key tag": ""},
        {"img urls": [], "long article content": "", "title": "t2", "tags": ["漫画"], "key tag": ""},
        {"img urls": [], "long article content": "", "title": "", "tags": [], "key tag": ""},
        {"img urls": [], "long article content": "正文", "title": "t3", "tags": ["原创"],
         "key tag": ""},
    ]
    update_key_tag(blogs, True, ["漫画"], True)
    expect(blogs[0]["key tag"] == "other", "未命中优先 tag 且开了聚合应为 other")
    expect(blogs[1]["key tag"] == "漫画", "命中优先 tag 应为优先 tag 本身")
    expect(blogs[2]["key tag"] == "no tag", "无 tag 应标记 no tag")

    classified = classify(blogs)
    counts = count_type(classified)
    expect(counts == {"img": 1, "article": 1, "long article": 1, "text": 1},
           "分类结果异常：{}".format(counts))

    stats = count_tag(blogs)
    expect(list(stats.items())[0][1] == 2, "tag 统计应按次数降序：{}".format(stats))

    cfg = LikeShareTagConfig(classify_by_tag=True, prior_tags=["漫画"], agg_non_prior_tag=True)
    path = article_folder("/base", blogs[1], cfg, "article")
    expect(path.replace("\\", "/") == "/base/article/prior/漫画", "目录拼接错误：{}".format(path))
    cfg2 = LikeShareTagConfig(classify_by_tag=False)
    expect(article_folder("/base", blogs[0], cfg2, "img").replace("\\", "/") == "/base/img",
           "未开启分类时应直接落在 img/")
    return "分类 / key tag / 目录规则 / 统计全部正确"


@check("l13 请求参数构造与翻页更新")
def t_l13_data():
    from lofter.tasks.like_share_tag import make_data, update_data
    from lofter.errors import ConfigError

    class FakeSession:
        headers = {}

    session = FakeSession()
    data = make_data("tag", "https://www.lofter.com/tag/%E6%80%AA%E6%83%B3%E5%94%AE/total",
                     session=session, reporter=None)
    expect(data["c0-scriptName"] == "TagBean" and data["c0-param0"] == "string:%E6%80%AA%E6%83%B3%E5%94%AE",
           "tag 模式参数构造错误：{}".format(data))
    expect(data["c0-param3"] == "string:total", "榜单类型解析错误")
    data = update_data("tag", data, 100, 200, "1689000000000")
    expect(data["c0-param6"] == "number:100" and data["c0-param8"] == "number:1689000000000",
           "翻页参数未更新：{}".format(data))

    d2 = make_data("like2", "", session=session, reporter=None)
    expect(d2["c0-methodName"] == "getFavTrackItem", "like2 模式参数错误")
    try:
        make_data("tag", "", session=session, reporter=None)
        raise AssertionError("空链接应报 ConfigError")
    except ConfigError:
        pass
    return "tag / like2 参数正确，空链接被拦截"


# =================================================================== 6. 配置
@check("配置 FIELDS 与 dataclass 字段完全一致")
def t_config_consistency():
    from dataclasses import fields as dc_fields

    from lofter.config import CONFIG_CLASSES

    problems = []
    for tid, cls in CONFIG_CLASSES.items():
        declared = set(cls.FIELDS and [f.name for f in cls.FIELDS])
        actual = {f.name for f in dc_fields(cls)}
        if declared != actual:
            problems.append("{} 缺 FIELDS:{} 缺字段:{}".format(
                tid, sorted(actual - declared), sorted(declared - actual)))
    expect(not problems, "；".join(problems))
    return "{} 个配置类声明与字段一致".format(len(CONFIG_CLASSES))


@check("配置读写往返 + 类型强制 + 非法值拦截")
def t_config_roundtrip():
    from lofter.config import LikeShareTagConfig
    from lofter.errors import ConfigError

    cfg = LikeShareTagConfig()
    cfg.mode = "like2"
    cfg.url = "https://x.lofter.com/"
    cfg.prior_tags = ["漫画", "原创"]
    cfg.tag_filt_num = 3
    cfg.save_img = False
    restored = LikeShareTagConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))
    expect(restored.to_dict() == cfg.to_dict(), "往返后配置不一致")

    # 界面/命令行传进来的都是字符串，靠 coerce 转类型
    restored.set("tag_filt_num", "77")
    expect(restored.tag_filt_num == 77, "字符串→int 失败")
    restored.set("save_img", "是")
    expect(restored.save_img is True, "中文布尔值识别失败")
    restored.set("prior_tags", "a\n\nb\n")
    expect(restored.prior_tags == ["a", "b"], "多行→list 失败：{}".format(restored.prior_tags))
    try:
        restored.set("tag_filt_num", "abc")
        raise AssertionError("非法整数应报 ConfigError")
    except ConfigError:
        pass
    try:
        restored.set("mode", "nope")
        raise AssertionError("非法枚举应报 ConfigError")
    except ConfigError:
        pass
    # 未知字段应被忽略而不是报错（向前兼容）
    odd = LikeShareTagConfig.from_dict({"mode": "tag", "未来字段": 1})
    expect(odd.mode == "tag", "未知字段应被忽略")
    expect(LikeShareTagConfig.from_dict({"tag_filt_num": "abc"}).tag_filt_num == 50,
           "非法值应退回默认值")
    return "往返一致；int/bool/list 强制正确；非法值被拦截或退回默认"


@check("配置落盘 / 读取（settings.json）")
def t_config_persist():
    from lofter import config as cfg_mod

    with tempfile.TemporaryDirectory() as tmp:
        old_dir, old_file = cfg_mod.CONFIG_DIR, cfg_mod.SETTINGS_FILE
        cfg_mod.CONFIG_DIR = __import__("pathlib").Path(tmp)
        cfg_mod.SETTINGS_FILE = cfg_mod.CONFIG_DIR / "settings.json"
        try:
            cfg = cfg_mod.LikeShareTagConfig(mode="share", url="https://x/")
            cfg_mod.save_task_configs({"like_share_tag": cfg})
            loaded = cfg_mod.load_task_configs()["like_share_tag"]
            expect(loaded.mode == "share" and loaded.url == "https://x/", "落盘后被读错")
            cfg_mod.save_app_state({"last_task": "blogs", "geometry": "1x1+0+0"})
            expect(cfg_mod.load_app_state()["last_task"] == "blogs", "app state 读写失败")
            cfg_mod.save_task_configs({"like_share_tag": cfg})
            expect(cfg_mod.load_app_state()["last_task"] == "blogs", "保存任务配置覆盖了 app state")
        finally:
            cfg_mod.CONFIG_DIR, cfg_mod.SETTINGS_FILE = old_dir, old_file
    return "任务配置与界面状态互不覆盖"


@check("旧 login_info.py 自动迁移（ast 静态解析，不 exec）")
def t_migrate_login():
    from lofter import config as cfg_mod

    with tempfile.TemporaryDirectory() as tmp:
        login_file = os.path.join(tmp, "login_info.py")
        with open(login_file, "w", encoding="utf-8") as fp:
            fp.write('"""doc"""\n'
                     'login_key = "LOFTER_SESS"\n'
                     'login_auth = "abc123"\n'
                     'evil = __import__("os").system("echo pwned")\n')
        old_root = cfg_mod.PROJECT_ROOT
        cfg_mod.PROJECT_ROOT = __import__("pathlib").Path(tmp)
        try:
            account = cfg_mod.migrate_account_from_login_info()
        finally:
            cfg_mod.PROJECT_ROOT = old_root
        expect(account is not None, "应能迁移出账号")
        expect(account.login_key == "LOFTER_SESS" and account.login_auth == "abc123",
               "迁移结果错误：{}".format(account))
    return "login_key/login_auth 正确迁移，可执行语句未被运行"


@check("账号校验：空 login_auth 必须被拦下")
def t_account_check():
    from lofter.config import Account
    from lofter.errors import AuthError

    account = Account()
    expect(not account.ready, "空账号不该 ready")
    try:
        account.check()
        raise AssertionError("空 login_auth 应抛 AuthError")
    except AuthError:
        pass
    account.login_auth = "x"
    expect(account.cookie_dict() == {"LOFTER-PHONE-LOGIN-AUTH": "x"}, "cookie 字典构造错误")
    return "AuthError 正常抛出"


@check("字段声明都能被 GUI 认识（kind 取值合法）")
def t_field_kinds():
    from lofter.config import CONFIG_CLASSES

    valid = {"str", "int", "bool", "choice", "list", "text", "json", "path", "secret"}
    problems = []
    for tid, cls in CONFIG_CLASSES.items():
        for spec in cls.FIELDS:
            if spec.kind not in valid:
                problems.append("{}.{}={}".format(tid, spec.name, spec.kind))
            if spec.kind == "choice" and not spec.choices:
                problems.append("{}.{} 缺 choices".format(tid, spec.name))
    expect(not problems, "；".join(problems))
    return "全部 kind 合法、choice 均带候选值"


# =================================================================== 7. 进度
@check("StageFiles 进度语义 + 重置")
def t_progress():
    from lofter.progress import StageFiles

    with tempfile.TemporaryDirectory() as tmp:
        stages = StageFiles(tmp)
        expect(stages.describe()["阶段1_完成"] is False, "初始不该有进度")
        stages.write_json(StageFiles.FORMATTED, [{"url": "x"}])
        expect(stages.exists(StageFiles.FORMATTED), "写进度失败")
        expect(stages.read_json(StageFiles.FORMATTED) == [{"url": "x"}], "读进度失败")
        os.makedirs(os.path.join(tmp, "article"))
        removed = stages.reset_all_files()
        expect(removed == [StageFiles.FORMATTED], "重置应只删文件：{}".format(removed))
        expect(os.path.isdir(os.path.join(tmp, "article")), "重置不该删目录")
        expect(StageFiles(tmp).read_json("不存在.json", {"d": 1}) == {"d": 1}, "默认值无效")
    return "写/读/描述/重置（保留子目录）均正确"


@check("UTF-8 编码：中文进度文件读写不出现乱码")
def t_encoding():
    from lofter.progress import read_json, read_text, write_json, write_text

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "中文.json")
        write_json(path, {"作者": "作者甲", "标签": ["漫画", "原创"]})
        raw = open(path, "rb").read().decode("utf-8")
        expect("作者甲" in raw, "落盘不是 UTF-8")
        expect(read_json(path)["作者"] == "作者甲", "读回乱码")
        text_path = os.path.join(tmp, "笔记.txt")
        write_text(text_path, "中文内容")
        expect(read_text(text_path) == "中文内容", "文本读写乱码")
    return "json / 文本均为 UTF-8，中文无损"


# ================================================================ 8. Reporter
@check("Reporter：日志等级 / 确认默认值 / 取消信号")
def t_reporter():
    from lofter.errors import TaskCancelled
    from lofter.reporter import CliReporter, NullReporter

    buffer = io.StringIO()
    cli = CliReporter(verbose=False, stream=buffer)
    cli.debug("不该出现")
    cli.log("该出现")
    expect("该出现" in buffer.getvalue() and "不该出现" not in buffer.getvalue(),
           "日志等级过滤失效：{}".format(buffer.getvalue()))

    null = NullReporter(answers=["ok", "no"])
    expect(null.ask("问题？") == "ok", "ask 未按脚本回答")
    expect(null.confirm("继续？") is False, "confirm 未按脚本回答")
    expect(null.confirm("没人回答？", default=True) is True, "无回答时应返回默认值")

    null.request_cancel()
    try:
        null.check_cancel()
        raise AssertionError("应抛 TaskCancelled")
    except TaskCancelled:
        pass
    return "等级过滤 / 问答 / 取消均正确"


@check("GUI 跨线程提问握手（QueueReporter）")
def t_queue_reporter():
    import queue as _queue

    from gui.worker import QueueReporter
    from lofter.errors import TaskCancelled

    events: "_queue.Queue" = _queue.Queue()
    seen: list[str] = []
    reporter = QueueReporter(events)
    reporter.log("hi")
    reporter.stage("阶段X")
    reporter.progress(1, 10, "半程")

    def answer() -> None:
        while True:
            event = events.get(timeout=3)
            seen.append(event[0])
            if event[0] == "confirm":
                event[3].put(True)
                return

    worker = threading.Thread(target=answer, daemon=True)
    worker.start()
    expect(reporter.confirm("继续？") is True, "主线程回答没有传回子线程")
    worker.join(timeout=3)

    expect([k for k in seen if k != "log"] == ["stage", "progress", "confirm"],
           "事件顺序/类型不符：{}".format(seen))
    expect(seen.count("log") >= 1, "日志事件没投递：{}".format(seen))

    # 取消时不能永久阻塞在等回答上
    stalled = QueueReporter(_queue.Queue())
    stalled.request_cancel()
    try:
        stalled.ask("没人回答的问题", default="x")
        raise AssertionError("已取消时提问应抛 TaskCancelled")
    except TaskCancelled:
        pass
    return "事件投递顺序正确，跨线程回答与取消都不卡死"


# =================================================== 9. l13 离线端到端
@check("l13 阶段2/3/4 离线端到端（关掉全部保存项）")
def t_l13_e2e():
    from lofter.config import LikeShareTagConfig
    from lofter.progress import read_json, write_json
    from lofter.reporter import NullReporter
    from lofter.tasks import get_task
    from lofter.tasks.base import TaskContext

    with tempfile.TemporaryDirectory() as tmp:
        cfg = LikeShareTagConfig(
            mode="like1", url="https://writer.lofter.com/", base_dir=tmp,
            classify_by_tag=True, prior_tags=["漫画"], agg_non_prior_tag=True,
            save_article=False, save_text=False, save_long_article=False, save_img=False,
            save_img_in_text=False, pause_before_save=False, reset_after_save=False,
            tag_filt_num=0,
        )
        task = get_task("like_share_tag")
        file_path = task.base_dir_of(cfg)           # <tmp>/like1_file
        os.makedirs(file_path, exist_ok=True)

        # 手工造一份阶段1产物，等于「阶段1已跑完」，于是整条链路纯本地跑
        from lofter.reporter import NullReporter as _NR
        from lofter.tasks.like_share_tag import format_entries
        ctx_stub = TaskContext.__new__(TaskContext)
        ctx_stub.reporter = _NR()
        format_entries(ctx_stub, cfg, DWR_BLOB.split("\n\n"), DWR_BLOB, file_path)

        reporter = NullReporter()
        reporter.log("")  # 触发一下
        ctx = TaskContext.__new__(TaskContext)
        ctx.account = None
        ctx.reporter = reporter
        ctx.base_dir = file_path

        task.run(ctx, cfg)

        classified = read_json(os.path.join(file_path, "classified_blogs_info.json"))
        expect(classified is not None, "阶段2 没产出 classified_blogs_info.json")
        expect(len(classified["article"]) == 1, "文章分类数不对：{}".format(len(classified["article"])))
        expect(len(classified["text"]) == 1, "文本分类数不对：{}".format(len(classified["text"])))
        expect(len(classified["img"]) == 1, "图片分类数不对：{}".format(len(classified["img"])))
        expect(classified["article"][0]["key tag"] == "other", "key tag 未写入阶段2产物")
        expect(classified["img"][0]["key tag"] == "other", "图片条目 key tag 错误")
        expect(os.path.exists(os.path.join(tmp, "prior_tags.txt")), "没生成 prior_tags.txt")
        stages_hit = [s for s in reporter.stages]
        expect(any("阶段2" in s for s in stages_hit) and any("阶段4" in s for s in stages_hit),
               "阶段事件不全：{}".format(stages_hit))
    return "阶段2分类产出正确，阶段3统计与阶段4跳过逻辑跑通"


@check("取消令牌能在长循环中生效")
def t_cancel():
    from lofter.errors import TaskCancelled
    from lofter.reporter import NullReporter

    reporter = NullReporter()
    reporter.request_cancel()
    try:
        reporter.check_cancel()
        raise AssertionError("应抛 TaskCancelled")
    except TaskCancelled:
        pass
    return "TaskCancelled 正常抛出"


# ===================================================================== 10. CLI
@check("CLI：--help / --list / --show-config / 参数校验")
def t_cli():
    import contextlib

    from cli.run import main as cli_main

    def run(*args):
        """在进程内跑 CLI（避免起子进程，也便于断言退出码）。"""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            try:
                code = cli_main(list(args))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, buffer.getvalue()

    code, out = run("--help")
    expect(code == 0 and "--task" in out, "--help 失败：{}".format(out[:200]))

    code, out = run("--list")
    expect(code == 0 and "like_share_tag" in out, "--list 失败")
    expect(all(tid in out for tid in ("author_img", "author_txt", "blogs", "homepage", "phone_tag")),
           "--list 任务不全：{}".format(out[:300]))

    code, out = run("--show-config", "like_share_tag")
    expect(code == 0 and "pause_before_save" in out and "save_img" in out, "--show-config 失败")
    expect("login_auth" not in out, "--show-config 不该打印登录凭证字段")

    code, out = run("--show-config")
    expect(code == 0 and "author_img" in out, "--show-config 不带 id 应打印全部")

    code, out = run("--task", "不存在的任务")
    expect(code != 0, "未知任务应当返回非 0")

    code, out = run("--cli")
    expect(code == 2, "无任务时应打印帮助并返回 2，实际 {}".format(code))

    code, out = run("--task", "like_share_tag", "--set", "没有这个键=1")
    expect(code != 0 and "没有配置项" in out, "--set 未知键应报错：{}".format(out[:200]))

    code, out = run("--task", "author_img", "--set", "author_url=https://x.lofter.com",
                    "--set", "tags_filter_mode=乱填")
    expect(code != 0, "非法枚举应报错")
    return "help/list/show-config/未知任务/未知键/非法枚举 全部符合预期"


# ===================================================================== 11. GUI
@check("GUI 无 mainloop 构建（建表 → 切任务 → 销毁）")
def t_gui():
    if NO_GUI:
        return "按 --no-gui 跳过"
    try:
        import tkinter as tk
    except Exception as exc:
        return "跳过（无 tkinter：{}）".format(exc)

    from lofter import config as cfg_mod
    from gui.app import App

    with tempfile.TemporaryDirectory() as tmp:
        old_dir, old_file = cfg_mod.CONFIG_DIR, cfg_mod.SETTINGS_FILE
        old_acc = cfg_mod.ACCOUNT_FILE
        from pathlib import Path

        cfg_mod.CONFIG_DIR = Path(tmp)
        cfg_mod.SETTINGS_FILE = cfg_mod.CONFIG_DIR / "settings.json"
        cfg_mod.ACCOUNT_FILE = cfg_mod.CONFIG_DIR / "account.json"
        app = None
        try:
            try:
                # 无显示环境（纯终端 Linux / 远程会话）会在这里抛 TclError；
                # 不要先建一个探测窗口，ttk 的 Style 单例缓存了第一个 root，
                # 反复创建销毁会引发 "application has been destroyed" 噪音。
                app = App()
            except tk.TclError as exc:
                return "跳过（无显示环境：{}）".format(exc)
            app.withdraw()
            app.update()
            built = []
            for task in __import__("lofter.tasks", fromlist=["TASKS"]).TASKS:
                app.select_task(task.tid)
                app.update()
                expect(app.form is not None, "{} 没建出表单".format(task.tid))
                expect(len(app.form._widgets) == len(app.configs[task.tid].FIELDS),
                       "{} 表单控件数与 FIELDS 不一致".format(task.tid))
                built.append("{}:{}".format(task.tid, len(app.form._widgets)))
            app._pump()
            app.update()
            expect("输出目录" in app.dir_label.cget("text"), "输出目录标签未刷新")

            # 主题切换必须真的重绘：ttk 走 style，而 Canvas/Text/Listbox 不吃 style，
            # 只改 ttk 样式的话这几处会「深色窗口配亮色控件」。
            light_list_bg = app.task_list.cget("background")
            light_log_bg = app.log.text.cget("background")
            app._change_theme("深色")
            app.update()
            expect(app._theme.palette["bg"] == "#1e1f22", "深色调色板没生效")
            expect(app.task_list.cget("background") != light_list_bg,
                   "切深色后任务列表背景没变（Canvas/Listbox 没走 apply_palette）")
            expect(app.log.text.cget("background") != light_log_bg,
                   "切深色后日志面板背景没变")
            expect(app.theme_box.get() == "深色", "主题下拉没同步")
            expect(app.state_.get("theme") == "深色", "主题没写进界面状态")

            app._change_theme("浅色")
            app.update()
            expect(app.task_list.cget("background") == light_list_bg, "切回浅色没还原")
            expect(app.log.text.cget("background") == light_log_bg, "切回浅色日志面板没还原")

            # 统计卡片渲染
            from lofter.tasks.base import TaskResult

            app._render_stats(TaskResult(task="probe", ok=True, output_dir=tmp,
                                         elapsed=1.25, stats={"已保存章节": 3, "跳过": 1}))
            text = app.stats_label.cget("text")
            expect("已保存章节 3" in text and "跳过 1" in text and "耗时 1.2s" in text,
                   "统计卡片渲染不对：{}".format(text))
        finally:
            if app is not None:
                app._closing = True
                app.destroy()
            cfg_mod.CONFIG_DIR, cfg_mod.SETTINGS_FILE = old_dir, old_file
            cfg_mod.ACCOUNT_FILE = old_acc
        return "；".join(built)


# ================================================== 12. 合集下载（离线）
PROBE_COLLECTION_ITEMS = [
    {"post": {"title": "第一章 初遇", "content": "<p>正文一</p>", "type": 1,
              "tagList": ["连载", "测试"], "blogPageUrl": "https://a.lofter.com/post/1_1",
              "publishTime": 1689000000000}, "blogInfo": {"blogNickName": "作者甲"}},
    {"post": {"title": "第二章 再会", "content": "<p>正文二</p>", "type": 1,
              "tagList": ["连载"], "blogPageUrl": "https://a.lofter.com/post/1_2",
              "publishTime": 1689100000000}, "blogInfo": {"blogNickName": "作者甲"}},
    {"post": {"noticeLinkTitle": "第三章 归途", "content": "<p>正文三</p>", "type": 1,
              "tagList": [], "blogPageUrl": "https://a.lofter.com/post/1_3",
              "publishTime": 1689200000000}, "blogInfo": {"blogNickName": "作者甲"}},
]


@check("appapi 响应信封 / 类型容错 / collectionId 提取")
def t_appapi_envelope():
    from lofter.appapi import AppApi, find_collection_id, to_int, unwrap

    expect(unwrap({"response": {"a": 1}}) == {"a": 1}, "response 信封没剥开")
    expect(unwrap({"data": {"b": 2}}) == {"b": 2}, "data 信封没剥开")
    expect(unwrap({"c": 3}) == {"c": 3}, "顶层字段不该被动")
    expect(unwrap(None) == {} and unwrap("x") == {}, "非字典要返回空字典")

    expect(to_int("42") == 42 and to_int(None) == 0 and to_int("abc", -1) == -1,
           "to_int 容错不对")
    expect(to_int(True) == 1, "bool 应转成 1")

    expect(find_collection_id("https://x.lofter.com/post/1?collectionId=123456789") == "123456789",
           "链接参数没识别")
    expect(find_collection_id('"collectionId": 987654') == "987654", "JSON 字段没识别")
    expect(find_collection_id("https://www.lofter.com/front/blog/collection/100200") == "100200",
           "路径形式没识别")
    expect(find_collection_id("没有合集信息") == "", "不该误报")

    expect(AppApi.page_count(0, 50) == 1 and AppApi.page_count(50, 50) == 1
           and AppApi.page_count(51, 50) == 2, "页数计算不对")
    return "三种信封 + 类型容错 + 三种 collectionId 写法"


@check("合集条目解析（字段归一化 / 标题兜底 / 图片型）")
def t_collection_parse_item():
    from lofter.tasks.collection import parse_item, parse_photo_links

    first = parse_item(PROBE_COLLECTION_ITEMS[0], index=1)
    expect(first["title"] == "第一章 初遇", "标题解析失败")
    expect(first["author"] == "作者甲", "作者应从 blogInfo 抬上来")
    expect(first["tags"] == ["连载", "测试"], "tagList 解析失败")
    expect(first["publish_ts"] > 0 and first["publish_time"], "发布时间解析失败")
    expect(first["url"].endswith("/post/1_1"), "文章链接解析失败")

    third = parse_item(PROBE_COLLECTION_ITEMS[2], index=3)
    expect(third["title"] == "第三章 归途", "title 为空时应退回 noticeLinkTitle")

    # blogInfo 嵌在 post 里也要能拿到
    nested = parse_item({"post": {"title": "t", "content": "x",
                                  "blogInfo": {"blogNickName": "作者乙"}}})
    expect(nested["author"] == "作者乙", "嵌套的 blogInfo 没抬上来")

    # 图片型：photoLinks 是 JSON 字符串，正文只有配文，图要补到前面
    image_item = {"post": {
        "title": "图集", "content": "配文", "type": 2,
        "photoLinks": '[{"orign": "https://imglf1.lf1.net/a.jpg?imageView", '
                      '"raw": "https://imglf1.lf1.net/a.jpg"}, '
                      '{"orign": "https://imglf1.lf1.net/b.png"}]'}}
    image_record = parse_item(image_item, index=1)
    expect(image_record["photo_urls"] == ["https://imglf1.lf1.net/a.jpg",
                                          "https://imglf1.lf1.net/b.png"],
           "photoLinks 解析失败：{}".format(image_record["photo_urls"]))
    expect(image_record["content_html"].index("<img") < image_record["content_html"].index("配文"),
           "图片应补在配文前面")

    expect(parse_photo_links("") == [], "空值应返回空列表")
    expect(parse_photo_links("不是列表") == [], "非法输入应返回空列表")
    expect(parse_photo_links([{"raw": "https://x/c.jpg"}, "https://x/d.jpg"])
           == ["https://x/c.jpg", "https://x/d.jpg"], "混合元素解析失败")
    return "标题兜底 / 嵌套 blogInfo / 图片型补图 / photoLinks 三种形态"


PROBE_LONG_ARTICLE_ITEMS = [
    # 长文章：title 为空、content 只是摘要，完整正文在 compositeContent
    {"post": {"id": 9001, "blogId": 8001, "type": 6, "title": "",
              "content": "<p>长文摘要一</p>", "digest": "<p>长文摘要一</p>",
              "compositeContent": "<p>{}</p>".format("长文完整正文。" * 40),
              "longInfo": {"title": "长文甲", "content": "<p>备份正文</p>"},
              "tagList": ["连载", "长文章"],
              "blogPageUrl": "https://a.lofter.com/post/1_9001",
              "publishTime": 1689000000000},
     "blogInfo": {"blogNickName": "作者甲"}},
    # 普通文章：content 就是全文，夹在长文章中间
    {"post": {"id": 9002, "blogId": 8001, "type": 1, "title": "普通乙",
              "content": "<p>普通正文乙</p>", "tagList": ["连载"],
              "blogPageUrl": "https://a.lofter.com/post/1_9002",
              "publishTime": 1689000060000},
     "blogInfo": {"blogNickName": "作者甲"}},
    # 列表中只带摘要的长文章（无 compositeContent / longInfo.content）→ 需回查详情
    {"post": {"id": 9003, "blogId": 8001, "type": 6, "title": "",
              "content": "<p>长文摘要丙</p>", "digest": "<p>长文摘要丙</p>",
              "longInfo": {"title": "长文丙"}, "tagList": ["长文章"],
              "blogPageUrl": "https://a.lofter.com/post/1_9003",
              "publishTime": 1689000120000},
     "blogInfo": {"blogNickName": "作者甲"}},
]


@check("合集长文章解析：全文取 compositeContent，标题取 longInfo.title")
def t_collection_long_article_parse():
    from lofter.tasks.collection import parse_item

    first = parse_item(PROBE_LONG_ARTICLE_ITEMS[0], index=1)
    expect(first["title"] == "长文甲",
           "长文章标题应取 longInfo.title：{!r}".format(first["title"]))
    expect(first["is_long_article"] and first["content_source"] == "compositeContent",
           "未识别为长文章或正文来源不对")
    expect("长文完整正文。" in first["content_html"], "长文章正文没取 compositeContent")
    expect("长文摘要一" not in first["content_html"], "不该把摘要当正文")
    expect(first["post_id"] == "9001" and first["blog_id"] == "8001",
           "缺 post_id / blog_id，回查详情用不了")

    normal = parse_item(PROBE_LONG_ARTICLE_ITEMS[1], index=2)
    expect(not normal["is_long_article"] and normal["content_source"] == "content",
           "普通文章不该被当成/改成长文章")
    expect(normal["content_html"] == "<p>普通正文乙</p>", "普通文章正文被改动了")

    only_digest = parse_item(PROBE_LONG_ARTICLE_ITEMS[2], index=3)
    expect(only_digest["title"] == "长文丙" and only_digest["is_long_article"],
           "摘要态长文章的标题/标记不对")
    expect(only_digest["content_source"] == "content",
           "没有完整正文时应标成 content 触发回查")

    # longInfo 也有 JSON 字符串形态；content 是次选完整正文
    json_long = parse_item({"post": {
        "type": 6, "title": "",
        "content": "<p>只有摘要</p>",
        "longInfo": json.dumps({"title": "长文丁", "content": "<p>丁的完整正文</p>"},
                               ensure_ascii=False)}}, index=4)
    expect(json_long["title"] == "长文丁", "longInfo 是 JSON 字符串时标题没取到")
    expect(json_long["content_source"] == "longInfo"
           and "丁的完整正文" in json_long["content_html"], "longInfo.content 未生效")
    return "compositeContent 全文 / longInfo 标题 / 混合普通文章不受影响 / JSON 形态"


@check("合集混合长文章+普通文章：全文落盘，缺正文的长文回查详情补全")
def t_collection_long_article_e2e():
    from lofter import tasks as tasks_pkg
    from lofter.config import Account, CollectionConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module

    detail_calls = []

    class _LongApi:
        def __init__(self, *args, **kwargs):
            pass

        def collection_meta(self, collection_id):
            return {"id": collection_id, "name": "混合合集", "post_count": 3,
                    "blog_id": "8001", "author": "作者甲", "tags": [], "description": ""}

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            yield PROBE_LONG_ARTICLE_ITEMS

        def post_detail(self, blog_id, post_id):
            detail_calls.append((str(blog_id), str(post_id)))
            if str(post_id) == "9003":
                return {"id": 9003, "blogId": 8001, "type": 6, "title": "",
                        "content": "<p>长文摘要丙</p>",
                        "compositeContent": "<p>{}</p>".format("丙章详情补全正文。" * 30),
                        "longInfo": {"title": "长文丙"}}
            return {}

    original = collection_module.AppApi
    collection_module.AppApi = _LongApi
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CollectionConfig(source="collection_id", collection_id="29573389",
                                   base_dir=tmp, save_format="md", img_mode="使用原链接",
                                   save_index=False, save_json=False, merge_into_one=True)
            account = Account()
            account.login_auth = "probe-token"
            ctx = tasks_pkg.TaskContext(account, NullReporter(), tmp)
            result = tasks_pkg.get_task("collection").run(ctx, cfg)
            collection_dir = os.path.join(tmp, "collection", "混合合集")
            expect(detail_calls == [("8001", "9003")],
                   "只应回查缺完整正文的长文章：{}".format(detail_calls))

            first = open(os.path.join(collection_dir, "001_长文甲.md"),
                         encoding="utf-8").read()
            expect("# 1. 长文甲" in first,
                   "长文章标题/章节名不对：{}".format(first.splitlines()[:1]))
            expect("长文完整正文。" in first and "长文摘要一" not in first,
                   "列表带全文的长文章没完整落盘")
            two = open(os.path.join(collection_dir, "002_普通乙.md"),
                       encoding="utf-8").read()
            expect("普通正文乙" in two, "夹在中间的普通文章没保存")
            third = open(os.path.join(collection_dir, "003_长文丙.md"),
                         encoding="utf-8").read()
            expect("丙章详情补全正文。" in third and "长文摘要丙" not in third,
                   "缺正文的长文章没有回查详情补全")
            merged = open(os.path.join(collection_dir, "混合合集 完整版.md"),
                          encoding="utf-8").read()
            expect(all(text in merged for text in (
                "长文完整正文。", "普通正文乙", "丙章详情补全正文。")),
                "合并版没包含全部长文/普通章节")
            expect(result.stats.get("长文正文补全") == 1,
                   "补全统计不对：{}".format(result.stats))
    finally:
        collection_module.AppApi = original
    return "长文全文 + 普通文章 + 稿件回查补全 + 合并版 + 统计"


@check("合集长文章：详情回查失败时保留摘要并计数，不影响其它章节")
def t_collection_long_article_backfill_failure():
    from lofter import tasks as tasks_pkg
    from lofter.config import Account
    from lofter.errors import NetworkError
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module

    class _FailApi:
        def post_detail(self, blog_id, post_id):
            raise NetworkError("detail unavailable")

    account = Account()
    tmp = tempfile.mkdtemp()
    ctx = tasks_pkg.TaskContext(account, NullReporter(), tmp)
    records = [collection_module.parse_item(PROBE_LONG_ARTICLE_ITEMS[2], index=1)]
    out = collection_module.fill_missing_long_articles(ctx, _FailApi(), records)
    expect(out[0]["content_source"] == "content"
           and "长文摘要丙" in out[0]["content_html"], "回查失败时应保留摘要")
    expect(ctx.stats.get("长文正文缺失") == 1,
           "回查失败应计数：{}".format(ctx.stats))
    return "失败保留摘要 + 计入长文正文缺失，不抛出"


@check("合集正文转换：不折行、txt 降级、md 保留图片")
def t_collection_html2text():
    from lofter.tasks.collection import html_to_content

    long_para = "这是一段很长的中文段落，" * 12
    html = "<p>{}</p><p><img src=\"https://imglf1.lf1.net/a.jpg\"/></p>".format(long_para)

    text = html_to_content(html, "txt")
    expect("这是一段很长的中文段落" in text, "正文丢失")
    expect("[图片] https://imglf1.lf1.net/a.jpg" in text,
           "txt 模式应把图片降级成 [图片] url：{}".format(text[-120:]))
    expect(text.count("\n") <= 3,
           "不该按 78 列硬折行（中文会被切碎），实际换行 {} 次".format(text.count("\n")))

    markdown = html_to_content(html, "md")
    expect("](https://imglf1.lf1.net/a.jpg)" in markdown,
           "md 模式应保留图片语法：{}".format(markdown[-120:]))
    expect("[图片]" not in markdown, "md 模式不该降级")
    expect(html_to_content("", "txt") == "", "空输入应返回空串")
    return "长段落不折行 / txt 降级 / md 保留 ![]()"


@check("合集章节排序与文件名补零")
def t_collection_sort_filename():
    from lofter.tasks.collection import chapter_filename, sort_records

    records = [{"title": "c", "publish_ts": 300},
               {"title": "a", "publish_ts": 100},
               {"title": "no-time", "publish_ts": 0},
               {"title": "b", "publish_ts": 200}]
    expect([r["title"] for r in sort_records(records, "asc")] == ["a", "b", "c", "no-time"],
           "正序排序错误")
    expect([r["title"] for r in sort_records(records, "desc")] == ["c", "b", "a", "no-time"],
           "倒序排序错误")
    expect([r["title"] for r in sort_records(records, "api")]
           == ["c", "a", "no-time", "b"], "api 模式应保持原顺序")
    expect(records[0]["title"] == "c", "排序不该改动入参")

    expect(chapter_filename(1, "初遇", ".txt") == "001_初遇.txt", "文件名补零错误")
    expect(chapter_filename(12, "a/b:c", ".md") == "012_a&b：c.md", "文件名清洗错误")
    expect(chapter_filename(3, "", ".txt") == "003_无标题.txt", "空标题应有兜底名")
    return "三种排序模式 + 补零 + 非法字符清洗"


@check("合集元信息解析（缺失时可读报错）")
def t_collection_meta():
    from lofter.appapi import AppApi
    from lofter.errors import ParseError

    class _Stub(AppApi):
        def __init__(self, payload):  # noqa: D107 - 测试替身
            super().__init__()
            self.payload = payload

        def collection_page(self, collection_id, offset=0, limit=50, order=1):
            return self.payload

    api = _Stub({"collection": {"id": 7, "name": " 测试合集 ", "postCount": "3",
                                "blogId": 99, "tags": "连载,测试",
                                "description": "简介"},
                 "blogInfo": {"blogNickName": "作者甲"}})
    meta = api.collection_meta("7")
    expect(meta["name"] == "测试合集", "合集名没去空格")
    expect(meta["post_count"] == 3, "postCount 字符串没转 int")
    expect(meta["tags"] == ["连载", "测试"], "tags 没切成列表")
    expect(meta["author"] == "作者甲", "作者没取到")

    try:
        _Stub({}).collection_meta("7")
        raise AssertionError("没有 collection 字段时应抛 ParseError")
    except ParseError as exc:
        expect("collectionId" in str(exc) or "合集" in str(exc), "报错信息应给出排查方向")
    return "postCount 容错 / tags 切分 / 缺字段报错可读"


@check("合集分页迭代（不触碰网络）")
def t_collection_paging():
    from lofter.appapi import AppApi

    class _Paged(AppApi):
        def __init__(self, total, page_size_api=2):  # noqa: D107 - 测试替身
            super().__init__()
            self.total = total
            self.calls = []
            self._size = page_size_api

        def collection_page(self, collection_id, offset=0, limit=50, order=1):
            self.calls.append((offset, limit))
            chunk = list(range(offset, min(offset + limit, self.total)))
            return {"items": [{"post": {"title": "第{}章".format(i)}, "blogInfo": {}} for i in chunk]}

    api = _Paged(total=5)
    pages = list(api.iter_collection_pages("1", page_size=2, post_count=5))
    expect([len(p) for p in pages] == [2, 2, 1], "分页切分错误：{}".format([len(p) for p in pages]))
    expect(api.calls == [(0, 2), (2, 2), (4, 2)], "翻页 offset 不对：{}".format(api.calls))

    api2 = _Paged(total=5)
    items = api2.collection_items("1", page_size=2, max_items=3)
    expect(len(items) == 3, "max_items 没生效：{}".format(len(items)))
    expect(api2.calls == [(0, 2), (2, 2)], "max_items 应在拿满后停止请求：{}".format(api2.calls))

    api3 = _Paged(total=0)
    expect(list(api3.iter_collection_pages("1", page_size=2)) == [], "空合集不该有页")
    return "分页切分 / offset 递进 / max_items 提前停止 / 空合集"


@check("合集下载离线端到端（假接口 → 真落盘 → 断点续跑）")
def t_collection_e2e():
    from lofter import tasks as tasks_pkg
    from lofter.config import Account, CollectionConfig
    from lofter.progress import read_json
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module

    class _FakeApi:
        """替身：不联网，但接口形状与真实 AppApi 一致。"""

        def __init__(self, *args, **kwargs) -> None:
            pass

        def collection_meta(self, collection_id):
            return {"id": collection_id, "name": "测试合集", "post_count": 3,
                    "blog_id": "1", "author": "作者甲", "tags": ["连载"],
                    "description": "一个用于测试的合集"}

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            yield PROBE_COLLECTION_ITEMS

        def post_detail(self, blog_id, post_id):
            return {}

    original = collection_module.AppApi
    collection_module.AppApi = _FakeApi
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CollectionConfig(
                source="collection_id", collection_id="123456", base_dir=tmp,
                save_format="txt", img_mode="使用原链接", include_tags=True, add_nav=True,
                save_index=True, save_json=True, merge_into_one=True,
                skip_existing=True, merge_filename="完整版",
            )
            account = Account()
            account.login_auth = "probe-token"
            reporter = NullReporter()
            ctx = tasks_pkg.TaskContext(account, reporter, tmp)
            task = tasks_pkg.get_task("collection")

            result = task.run(ctx, cfg)
            collection_dir = os.path.join(tmp, "collection", "测试合集")
            expect(os.path.isdir(collection_dir), "合集目录没建出来：{}".format(collection_dir))

            for name in ("001_第一章 初遇.txt", "002_第二章 再会.txt", "003_第三章 归途.txt"):
                path = os.path.join(collection_dir, name)
                expect(os.path.exists(path), "章节文件缺失：{}".format(name))
                body = open(path, "r", encoding="utf-8").read()
                expect("正文" in body, "{} 里没有正文".format(name))
                expect("原文链接" in body and "合集：" in body, "{} 缺头信息".format(name))
            expect("tag：连载、测试" in open(os.path.join(collection_dir, "001_第一章 初遇.txt"),
                                            encoding="utf-8").read(), "tag 没写进章节")
            expect(os.path.exists(os.path.join(collection_dir, "测试合集 目录.txt")), "目录文件缺失")
            expect(os.path.exists(os.path.join(collection_dir, "测试合集.json")), "JSON 缺失")
            merged = os.path.join(collection_dir, "测试合集 完整版.txt")
            expect(os.path.exists(merged), "合并版缺失")
            expect("第一章 初遇" in open(merged, encoding="utf-8").read(), "合并版内容不全")

            expect(result is not None and result.ok, "任务应返回成功的 TaskResult")
            expect(result.stats.get("已保存章节") == 3,
                   "统计里应有 3 章：{}".format(result.stats))
            expect(result.stats.get("章节总数") == 3, "章节总数统计缺失")

            # 断点续跑：再跑一次应该全部命中「已存在跳过」
            reporter2 = NullReporter()
            ctx2 = tasks_pkg.TaskContext(account, reporter2, tmp)
            result2 = task.run(ctx2, cfg)
            expect(result2.stats.get("已存在跳过") == 3,
                   "第二次运行应跳过 3 章：{}".format(result2.stats))
            expect(result2.stats.get("已保存章节") is None, "第二次不该再保存新章节")

            # 标题过滤
            cfg3 = CollectionConfig(source="collection_id", collection_id="123456",
                                    base_dir=tmp, img_mode="使用原链接", skip_existing=False,
                                    save_index=False, save_json=False, title_filter="第二章")
            reporter3 = NullReporter()
            ctx3 = tasks_pkg.TaskContext(account, reporter3, tmp)
            result3 = task.run(ctx3, cfg3)
            expect(result3.stats.get("标题过滤跳过") == 2,
                   "标题过滤应跳过 2 章：{}".format(result3.stats))
            expect(result3.stats.get("已保存章节") == 1, "标题过滤应只保存 1 章")
    finally:
        collection_module.AppApi = original
    return "3 章落盘 + 目录/JSON/合并版 + 断点续跑 + 标题过滤"


@check("合集配置校验与选项映射")
def t_collection_config():
    from lofter.config import CollectionConfig
    from lofter.errors import ConfigError

    cfg = CollectionConfig()
    expect(cfg.file_suffix == ".txt" and cfg.sort_mode == "api", "默认值不对")
    cfg.save_format = "md"
    expect(cfg.file_suffix == ".md", "md 后缀不对")
    for text, mode in (("自动（接口顺序）", "api"), ("正序（从旧到新）", "asc"),
                       ("倒序（从新到旧）", "desc")):
        cfg.chapter_order = text
        expect(cfg.sort_mode == mode, "{} 应映射成 {}".format(text, mode))

    for bad, why in (
        (CollectionConfig(source="collection_id", collection_id=""), "空合集 ID"),
        (CollectionConfig(source="article", url=""), "空文章链接"),
        (CollectionConfig(source="article", url="not-a-url"), "链接不以 http 开头"),
        (CollectionConfig(source="collection_id", collection_id="1", page_size=0), "页大小为 0"),
    ):
        try:
            bad.validate()
            raise AssertionError("{} 应该报错".format(why))
        except ConfigError:
            pass
    CollectionConfig(source="collection_id", collection_id="123").validate()
    return "后缀/排序映射 + 四类非法配置全部被拦下"


# ============================================ 13. 本轮改进项（v2.2）
@check("合集目录的 Markdown 链接转义（标题含空格 / # / () / []）")
def t_md_escape():
    import re as _re
    from urllib.parse import unquote

    from lofter.config import CollectionConfig
    from lofter.tasks import collection as cm

    with tempfile.TemporaryDirectory() as tmp:
        cfg = CollectionConfig(save_format="md")
        meta = {"name": "测试合集", "author": "作者甲", "tags": [], "description": ""}
        records = [{"title": "第 1 章（上） #引用 [重要]", "tags": []},
                   {"title": "a&b(c) 2", "tags": []}]
        filenames = [cm.chapter_filename(i, r["title"], ".md")
                     for i, r in enumerate(records, 1)]
        path = cm.save_index(tmp, cfg, meta, records, filenames)
        with open(path, encoding="utf-8") as fp:
            text = fp.read()

        targets = _re.findall(r"\]\(([^)]+)\)", text)
        expect(len(targets) == len(records), "目录链接数不对：{}".format(targets))
        for target in targets:
            expect(" " not in target and "#" not in target,
                   "链接目标里的特殊字符没转义：{}".format(target))
            expect("(" not in target and ")" not in target,
                   "半角括号会提前闭合链接：{}".format(target))
            decoded = unquote(target)
            expect(decoded in filenames, "链接目标解出来对不上文件：{}".format(decoded))
        expect("\\[" in text and "\\]" in text,
               "链接文字里的 [] 必须转义，否则链接会错位")

        # 纯文本模式不产生 Markdown 语法，不该被转义逻辑污染
        cfg_txt = CollectionConfig(save_format="txt")
        path2 = cm.save_index(tmp, cfg_txt, meta, records, filenames)
        with open(path2, encoding="utf-8") as fp:
            text2 = fp.read()
        expect("](" not in text2, "txt 模式不该出现 Markdown 链接语法")
        expect("第 1 章（上） #引用 [重要]" in text2, "txt 模式应保留原始标题")
    return "链接目标 percent-encode、链接文字转义、txt 模式不受影响"


@check("并发下载：调用次数守恒（防一个任务下多张图的回归）")
def t_download_many():
    from lofter.download import download_many
    from lofter.reporter import NullReporter

    calls: list = []

    def fake(url):
        calls.append(url)
        return b"data:" + url.encode()

    urls = ["https://x/{}.jpg".format(i) for i in range(7)]
    report = download_many(urls, fake, workers=4, reporter=NullReporter(), desc="测试")
    expect(report.calls == len(urls),
           "下载次数必须等于图片数（这就是参考项目那个 bug 的回归哨兵）：{}".format(report.calls))
    expect(len(calls) == len(urls), "fetcher 实际调用次数不对：{}".format(len(calls)))
    expect(report.ok_count == 7 and report.failed_count == 0, "成功数不对")
    expect(sorted(report.contents) == sorted(urls), "内容映射与 url 不匹配")
    expect(report.contents[urls[0]] == b"data:" + urls[0].encode(), "内容张冠李戴了")

    def partially_broken(url):
        if url.endswith("1.jpg"):
            raise RuntimeError("boom")
        return b"ok"

    report2 = download_many(urls, partially_broken, workers=3)
    expect(report2.failed_count == 1, "单张失败应被记录")
    expect("boom" in report2.errors[urls[1]], "失败原因应保留：{}".format(report2.errors))
    expect(report2.ok_count == 6, "单张失败不该影响其它")

    report3 = download_many(["a", "a", "b"], fake, workers=2)
    expect(report3.calls == 2, "重复 url 应去重：{}".format(report3.calls))
    expect(download_many([], fake).total == 0, "空输入应返回空报告")

    reporter = NullReporter()
    reporter.request_cancel()
    try:
        download_many(urls, fake, workers=2, reporter=reporter)
        raise AssertionError("已取消时应抛 TaskCancelled")
    except TaskCancelled:
        pass
    return "次数守恒 / 内容对应 / 失败隔离 / 去重 / 空输入 / 取消"


@check("合集图片本地化：命名带自己的序号、正文替换、失败保留原链接")
def t_collection_images():
    from lofter.config import Account, CollectionConfig
    from lofter.errors import NetworkError
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as cm
    from lofter.tasks.base import TaskContext

    with tempfile.TemporaryDirectory() as tmp:
        cfg = CollectionConfig(img_mode="下载到本地", img_workers=4, save_format="md")
        account = Account()
        account.login_auth = "probe"
        ctx = TaskContext(account, NullReporter(), tmp)
        image_dir = os.path.join(tmp, "images")
        record = {
            "title": "带图的章",
            "url": "https://a.lofter.com/post/1_1",
            # 三张图都写进正文，才能验证「成功的换成本地路径、失败的保留原链接」
            "content_html": ('<p>看图</p>'
                             '<img src="https://imglf1.lf1.net/a.jpg"/>'
                             '<img src="https://imglf1.lf1.net/b.png"/>'
                             '<img src="https://imglf1.lf1.net/c.gif"/>'),
            "photo_urls": ["https://imglf1.lf1.net/a.jpg",
                           "https://imglf1.lf1.net/b.png",
                           "https://imglf1.lf1.net/c.gif"],
            "tags": [],
            "author": "作者甲",
            "publish_time": "",
        }
        meta = {"name": "测试合集", "author": "作者甲"}

        original = cm.fetch_bytes
        fetched: list = []

        def fake_fetch(session, url, *args, **kwargs):
            # 用宽松签名：真实 fetch_bytes 以后加参数（比如 retries）时，
            # 这里不会因为签名不匹配抛 TypeError 而被 _fetch_one 当成「下载失败」吞掉
            fetched.append(url)
            if url.endswith("b.png"):
                raise NetworkError("模拟失败")
            return b"\xff\xd8\xff" + url.encode()

        cm.fetch_bytes = fake_fetch
        try:
            # 走完整入口：下载 + 渲染（渲染是纯函数，同一次下载可渲染两种形态）
            standalone, merged, html_for_epub, absolute = cm.compose_chapter(
                ctx, cfg, record, 3, 3, meta, image_dir)
        finally:
            cm.fetch_bytes = original

        expect(len(fetched) == 3, "每张图只该下载一次：{}".format(fetched))
        expect(len(set(fetched)) == 3, "不该有重复下载")
        expect(len(absolute) == 2, "成功数不对：{}".format(sorted(absolute)))
        expect(os.path.exists(os.path.join(image_dir, "003-01.jpg")),
               "第一张图应命名为 003-01.jpg（章节序号-图片序号）")
        expect(os.path.exists(os.path.join(image_dir, "003-03.gif")),
               "第三张图必须用自己的序号 003-03.gif，不能都落到 _0 上")
        expect(not os.path.exists(os.path.join(image_dir, "003-02.png")),
               "失败的图不该留下空文件")
        expect("images/003-01.jpg" in standalone,
               "正文里的图片应换成本地路径：{}".format(standalone))
        expect("https://imglf1.lf1.net/b.png" in standalone, "失败的图应保留原链接")
        expect("images/003-01.jpg" in html_for_epub, "EPUB 用的 HTML 也要本地化")
        expect(ctx.stats.get("图片成功") == 2 and ctx.stats.get("图片失败") == 1,
               "统计不对：{}".format(ctx.stats))

        # 没有要求合并时不该白渲染一份合并形态
        expect(merged is None, "未开启合并时不该产出合并形态")
        expect("合集：测试合集（第 3 / 3 章）" in standalone,
               "逐章形态应带「合集：…」行：{}".format(standalone[:200]))

        # 要求合并时，章节要换成「书的一章」形态
        cfg_merged = CollectionConfig(img_mode="使用原链接", save_format="md", merge_into_one=True)
        _, merged2, _, _ = cm.compose_chapter(
            ctx, cfg_merged, record, 3, 3, meta, image_dir)
        expect(merged2 is not None, "开启合并后应产出合并形态")
        expect(merged2.lstrip().startswith("## 第 3 章"), "合并形态标题应是「## 第 N 章」：{}".format(
            merged2[:60]))
        expect("合集：测试合集" not in merged2, "合并形态里不该有重复的「合集：」行")

        # 单个文件模式也要拿到合并形态
        _, merged3, _, _ = cm.compose_chapter(
            ctx, CollectionConfig(img_mode="使用原链接", save_layout="单个文件"),
            record, 3, 3, meta, image_dir)
        expect(merged3 is not None, "单个文件模式必须产出合并形态")
    return "一图一任务、命名按序号、失败降级、两种形态（逐章 / 合并）正确"


@check("合集批量下载：逐个隔离，一个失败不影响其它")
def t_collection_batch():
    from lofter.config import Account, CollectionConfig
    from lofter.errors import ParseError
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module
    from lofter.tasks import get_task
    from lofter.tasks.base import TaskContext

    class _FlakyApi:
        """第二个合集故意失败，验证错误隔离。"""

        def __init__(self, *args, **kwargs) -> None:
            pass

        def collection_meta(self, collection_id):
            if collection_id == "222":
                raise ParseError("模拟：这个合集挂了")
            return {"id": collection_id, "name": "合集{}".format(collection_id),
                    "post_count": 1, "blog_id": "1", "author": "作者甲",
                    "tags": [], "description": ""}

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            yield [{"post": {"title": "第1章", "content": "<p>正文</p>", "type": 1,
                             "blogPageUrl": "https://a.lofter.com/post/1_1"},
                    "blogInfo": {"blogNickName": "作者甲"}}]

    original = collection_module.AppApi
    collection_module.AppApi = _FlakyApi
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CollectionConfig(source="collection_id",
                                   collection_id=["111", "222", "333"],
                                   base_dir=tmp, img_mode="使用原链接",
                                   save_index=False, save_json=False)
            expect(cfg.collection_ids == ["111", "222", "333"], "多 ID 解析错误")
            account = Account()
            account.login_auth = "probe"
            ctx = TaskContext(account, NullReporter(), tmp)
            result = get_task("collection").run(ctx, cfg)

            root = os.path.join(tmp, "collection")
            expect(os.path.isdir(os.path.join(root, "合集111 [111]")), "第一个合集应下好")
            expect(not os.path.exists(os.path.join(root, "合集222 [222]")),
                   "第二个合集失败了不该留下目录")
            expect(os.path.isdir(os.path.join(root, "合集333 [333]")),
                   "第三个合集必须继续下载（参考项目在这里会整批中断）")
            expect(result.stats.get("成功合集") == 2, "成功合集数不对：{}".format(result.stats))
            expect(result.stats.get("失败合集") == 1, "失败合集数不对：{}".format(result.stats))
            expect(result.stats.get("待下载合集") == 3, "待下载合集数不对")
    finally:
        collection_module.AppApi = original
    return "3 个目标：2 成功 1 失败，失败不中断后续，统计可读"


@check("按作者 / 按订阅解析目标合集（含失效剔除）")
def t_collection_targets():
    from lofter.config import Account, CollectionConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as cm
    from lofter.tasks.base import TaskContext

    class _Api:
        def author_collections(self, domain):
            expect(domain == "writer", "三级域名应从主页链接里解析出来，收到 {}".format(domain))
            return [{"id": "1", "name": "连载A", "valid": True, "post_count": 3},
                    {"id": "2", "name": "连载B", "valid": True, "post_count": 0}]

        def subscriptions(self):
            return [{"id": "9", "name": "订阅A", "valid": True},
                    {"id": "8", "name": "过期B", "valid": False}]

    account = Account()
    account.login_auth = "probe"

    def new_ctx():
        return TaskContext(account, NullReporter(), tempfile.mkdtemp())

    cfg_author = CollectionConfig(source="author", author_url="https://writer.lofter.com/")
    expect(cfg_author.author_domain == "writer", "域名解析错误：{}".format(cfg_author.author_domain))
    targets = cm.resolve_targets(new_ctx(), cfg_author, _Api())
    expect([t.collection_id for t in targets] == ["1", "2"], "作者合集解析错误")

    cfg_domain = CollectionConfig(source="author", author_url="writer.lofter.com")
    expect(cfg_domain.author_domain == "writer", "不带协议的写法也要能解析")

    ctx_sub = new_ctx()
    targets_sub = cm.resolve_targets(
        ctx_sub, CollectionConfig(source="subscription", skip_subscription_invalid=True), _Api())
    expect([t.collection_id for t in targets_sub] == ["9"], "失效订阅应被剔除")
    expect(ctx_sub.stats.get("失效订阅跳过") == 1, "失效订阅要计入统计（不能悄悄丢）")

    targets_all = cm.resolve_targets(
        new_ctx(), CollectionConfig(source="subscription", skip_subscription_invalid=False), _Api())
    expect(len(targets_all) == 2, "关掉跳过时失效的也要保留")

    # collection_id 的三种写法都要能吃
    expect(CollectionConfig(collection_id="111,222 333\n444").collection_ids
           == ["111", "222", "333", "444"], "逗号/空格/换行混排解析失败")
    expect(CollectionConfig(collection_id="111，222").collection_ids == ["111", "222"],
           "全角逗号也要支持")
    expect(CollectionConfig(collection_id="111").collection_ids == ["111"],
           "老配置里的单个字符串要兼容")
    expect(CollectionConfig(collection_id="a,a,b").collection_ids == ["a", "b"], "应去重")
    return "作者域名解析 / 订阅失效剔除与统计 / 多 ID 三种写法兼容"


@check("EPUB 导出：包内章节文件名用序号、结构可校验")
def t_epub_export():
    import zipfile

    from lofter import epub as epub_export
    from lofter.errors import LofterError

    usable, reason = epub_export.available()
    if not usable:
        return "跳过（未安装 EbookLib：{}）".format(reason)

    expect(epub_export.media_type("a.PNG") == "image/png", "扩展名大小写应兼容")

    # 片段与完整文档是两种东西：ebooklib 要片段，独立查看/校验要完整文档
    fragment = epub_export.normalize_fragment("<p>a<br>b</p>")
    expect("<br/>" in fragment, "不闭合的标签应被规范化成自闭合：{}".format(fragment))
    expect("<body>" not in fragment and "<html" not in fragment,
           "片段里不能带 html/body 外壳：{}".format(fragment))
    expect(epub_export.normalize_fragment("") == "", "空输入应返回空片段")
    xhtml = epub_export.build_xhtml("<p>a<br>b</p>", "标题")
    expect(xhtml.startswith("<?xml"), "应是完整的 XHTML 文档")
    expect("<br/>" in xhtml, "完整文档里的标签同样要自闭合：{}".format(xhtml[:200]))
    expect(epub_export.build_xhtml("", "空").count("<body>") == 1, "空正文也要能生成")

    with tempfile.TemporaryDirectory() as tmp:
        image_dir = os.path.join(tmp, "images")
        os.makedirs(image_dir)
        image_path = os.path.join(image_dir, "001-01.jpg")
        with open(image_path, "wb") as fp:
            fp.write(b"\xff\xd8\xff\xe0fake")
        chapters = [
            {"title": "第 1 章（上） #引用 [重要]",
             "html": '<p>正文一</p><img src="images/001-01.jpg"/>'},
            {"title": "第 2 章", "html": "<p>正文二</p>"},
        ]
        out = os.path.join(tmp, "book.epub")
        epub_export.export_epub(chapters, out, title="测试合集", author="作者甲",
                                images=[("images/001-01.jpg", image_path)])
        expect(os.path.exists(out), "EPUB 没生成")

        with zipfile.ZipFile(out) as zf:
            names = zf.namelist()
            expect("mimetype" in names, "缺 mimetype：{}".format(names))
            expect(any(name.endswith("META-INF/container.xml") for name in names),
                   "缺 container.xml：{}".format(names))

            # ebooklib 会把内容放在 EPUB/ 前缀下，所以按 basename 判断
            chapter_paths = sorted(name for name in names
                                   if os.path.basename(name).startswith("chapter_"))
            expect(len(chapter_paths) == 2, "章节数不对：{}".format(chapter_paths))
            for name in chapter_paths:
                expect(re.fullmatch(r"chapter_\d+\.xhtml", os.path.basename(name)),
                       "包内章节文件名必须是 chapter_N.xhtml，不能用标题：{}".format(name))
            expect(not any("第" in os.path.basename(name) for name in names),
                   "包内文件名不该出现中文标题（会破坏 EPUB 打包）：{}".format(names))

            image_paths = [name for name in names
                           if os.path.basename(name) == "001-01.jpg"]
            expect(len(image_paths) == 1, "图片应以 images/001-01.jpg 进包：{}".format(names))
            # 章节里写的是相对引用 images/001-01.jpg，所以图片必须落在
            # <章节所在目录>/images/ 下，否则阅读器加载不到
            chapter_dir = os.path.dirname(chapter_paths[0])
            expect(os.path.dirname(image_paths[0]).replace("\\", "/")
                   == "{}/images".format(chapter_dir),
                   "图片应在 {}/images/ 下才对得上相对引用：{}".format(chapter_dir, names))

            first = zf.read(chapter_paths[0]).decode("utf-8")
            second = zf.read(chapter_paths[1]).decode("utf-8")
            # ↓ 这两条是「epub 生成成功但每章 0 字节」那个坑的回归哨兵。
            #   当时 EpubHtml.content 被塞了完整 XHTML 文档，ebooklib 静默返回空字节，
            #   只看「文件存在」是发现不了的，必须逐章读回内容比对。
            expect(len(first) > 100 and len(second) > 100,
                   "章节内容不能为空（长度 {} / {}）".format(len(first), len(second)))
            expect("正文一" in first and "正文二" not in first, "第一章内容不对")
            expect("正文二" in second and "正文一" not in second, "第二章内容不对")
            expect("images/001-01.jpg" in first, "图片相对引用应保留")
            expect("第 1 章（上） #引用 [重要]" in first, "章节标题（显示用）应保留在文档里")

            opf_name = next(name for name in names if name.endswith("content.opf"))
            opf = zf.read(opf_name).decode("utf-8")
            expect("chapter_1.xhtml" in opf and "chapter_2.xhtml" in opf,
                   "两章都应在 spine 里")

    try:
        epub_export.export_epub([], os.path.join(tempfile.mkdtemp(), "x.epub"), title="空")
        raise AssertionError("没有章节时应报错")
    except LofterError:
        pass
    return "XHTML 规范化 / chapter_N.xhtml 命名 / 图片进包 / 结构可校验"


@check("浏览器读取登录信息：可选依赖与可操作报错")
def t_browser_cookie():
    from lofter import browser_cookie
    from lofter.errors import LofterError

    expect(browser_cookie.label_of("edge") == "Edge", "浏览器名映射错误")
    expect(browser_cookie.label_of(None) == "自动（所有浏览器）", "默认值映射错误")
    expect(browser_cookie.PIP_HINT.startswith("pip install"), "安装提示要能直接复制执行")

    usable, reason = browser_cookie.available()
    if not usable:
        try:
            browser_cookie.read_lofter_auth("chrome")
            raise AssertionError("依赖缺失时应报错并给出安装命令")
        except LofterError as exc:
            expect(browser_cookie.PIP_HINT in str(exc), "报错里应包含安装命令")
        return "跳过真读（未安装 browser-cookie3：{}）".format(reason)

    try:
        browser_cookie.read_lofter_auth("这个浏览器不存在")
        raise AssertionError("未知浏览器名应报错")
    except LofterError as exc:
        expect("不支持" in str(exc), "应提示可选值：{}".format(exc))

    # 本机浏览器不一定登录过 lofter，所以只断言「失败时给的是可操作的中文提示」
    try:
        auth = browser_cookie.read_lofter_auth("chrome")
        expect(bool(auth), "读到的 auth 不该为空")
        detail = "本机 Chrome 已登录，实际读到 {} 位".format(len(auth))
    except LofterError as exc:
        message = str(exc)
        expect(any(word in message for word in ("浏览器", "lofter", "cookie")),
               "报错应给出排查方向：{}".format(message))
        detail = "本机未登录，报错可读"
    return "依赖探测 / 未知浏览器拦截 / {}".format(detail)


@check("合集单个文件模式：只出一个正文文件 + 内联目录 + 整本级断点 + 切回多文件")
def t_collection_single_file():
    from lofter.config import Account, CollectionConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module
    from lofter.tasks import get_task
    from lofter.tasks.base import TaskContext

    class _FakeApi:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def collection_meta(self, collection_id):
            return {"id": collection_id, "name": "测试合集", "post_count": 3, "blog_id": "1",
                    "author": "作者甲", "tags": ["连载"], "description": "一个用于测试的合集"}

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            yield PROBE_COLLECTION_ITEMS

    # ---- 配置层面的映射（默认行为必须与旧版一致）
    default = CollectionConfig()
    expect(default.save_layout == "按章节分文件", "默认必须仍是按章节分文件")
    expect(not default.single_file, "默认不是单个文件模式")
    expect(default.write_chapter_files, "默认应出逐章文件")
    expect(not default.write_merged_file, "默认不该出合并文件")
    single = CollectionConfig(save_layout="单个文件")
    expect(single.single_file and not single.write_chapter_files, "单个文件模式映射错误")
    expect(single.write_merged_file, "单个文件模式必然要出那一个文件")
    both = CollectionConfig(merge_into_one=True)
    expect(both.write_chapter_files and both.write_merged_file, "逐章 + 完整版应两者都有")

    original = collection_module.AppApi
    collection_module.AppApi = _FakeApi
    try:
        with tempfile.TemporaryDirectory() as tmp:
            account = Account()
            account.login_auth = "probe"

            def run(cfg):
                ctx = TaskContext(account, NullReporter(), tmp)
                return get_task("collection").run(ctx, cfg)

            # ---- 单个文件模式
            cfg = CollectionConfig(source="collection_id", collection_id="777", base_dir=tmp,
                                   save_layout="单个文件", img_mode="使用原链接")
            result = run(cfg)
            collection_dir = os.path.join(tmp, "collection", "测试合集")
            files = sorted(os.listdir(collection_dir))
            expect(files == ["测试合集 完整版.txt"],
                   "单个文件模式只该有一个正文文件（也没有目录/json）：{}".format(files))
            expect(result.stats.get("已保存章节") == 3, "应保存 3 章：{}".format(result.stats))

            single_path = os.path.join(collection_dir, "测试合集 完整版.txt")
            with open(single_path, encoding="utf-8") as fp:
                text = fp.read()
            expect("测试合集" in text and "作者：作者甲" in text, "缺合集头信息")
            expect("章节数：3" in text, "缺章节数")
            expect("tag：连载" in text, "缺 tag")
            expect("一个用于测试的合集" in text, "缺合集简介")
            expect("目录：" in text, "缺内联目录")
            for title in ("第一章 初遇", "第二章 再会", "第三章 归途"):
                expect(title in text, "正文里应出现 {}".format(title))
            expect("第 1 章 第一章 初遇" in text, "章节标题应是「第 N 章 标题」形态")
            expect("第 3 章 第三章 归途" in text, "第三章标题不对")
            expect("正文一" in text and "正文三" in text, "正文不全")
            expect("合集：" not in text, "单文件里不该再有「合集：…（第 N / M 章）」行")
            expect("上一篇" not in text and "下一篇" not in text,
                   "单文件里不该有跨文件的上下篇导航")
            expect(text.count("第 1 章") == 1 and text.count("第 3 章") == 1,
                   "每章标题只该出现一次")

            # ---- 断点粒度是「整本」
            result2 = run(cfg)
            expect(result2.stats.get("整本跳过") == 1,
                   "第二次应整本跳过：{}".format(result2.stats))
            expect(result2.stats.get("已保存章节") is None, "整本跳过时不该再保存章节")

            # ---- 文件名跟随「合并版文件名」
            cfg_renamed = CollectionConfig(source="collection_id", collection_id="777",
                                           base_dir=tmp, save_layout="单个文件",
                                           img_mode="使用原链接", merge_filename="全本")
            run(cfg_renamed)
            expect(os.path.exists(os.path.join(collection_dir, "测试合集 全本.txt")),
                   "文件名应跟随「合并版文件名」：{}".format(sorted(os.listdir(collection_dir))))

            # ---- 切回多文件模式：逐章文件 + 完整版共存，且不删用户已有文件
            cfg_multi = CollectionConfig(source="collection_id", collection_id="777",
                                         base_dir=tmp, img_mode="使用原链接", merge_into_one=True)
            result3 = run(cfg_multi)
            files3 = sorted(os.listdir(collection_dir))
            expect("001_第一章 初遇.txt" in files3 and "003_第三章 归途.txt" in files3,
                   "切回多文件模式应产出逐章文件：{}".format(files3))
            expect("测试合集 完整版.txt" in files3, "应同时产出完整版")
            expect("测试合集 全本.txt" in files3, "切换模式不该删掉用户已有的文件")
            expect(result3.stats.get("已保存章节") == 3, "首次多文件模式应保存 3 章")
            chapter_one = os.path.join(collection_dir, "001_第一章 初遇.txt")
            with open(chapter_one, encoding="utf-8") as fp:
                chapter_text = fp.read()
            expect("1. 第一章 初遇" in chapter_text,
                   "逐章文件应保持「独立文件」形态（1. 标题）：{}".format(chapter_text[:80]))
            expect("合集：测试合集（第 1 / 3 章）" in chapter_text, "逐章文件应带合集行")
            expect("下一篇" in chapter_text, "逐章文件应有跨文件导航")

            # ---- 多文件模式下的逐章断点仍然有效
            result4 = run(cfg_multi)
            expect(result4.stats.get("已存在跳过") == 3,
                   "多文件模式下第二次应逐章跳过：{}".format(result4.stats))
    finally:
        collection_module.AppApi = original
    return "只出一个文件 / 内联目录 / 整本断点 / 改名生效 / 切模式不删旧文件 / 两套章节形态"


@check("图片下载断流续传（IncompleteRead 是实测最高频的失败）")
def t_fetch_bytes_resume():
    from lofter.errors import NetworkError
    from lofter.net import fetch_bytes

    full = b"x" * 1000

    class _Resp:
        def __init__(self, chunks, status=200, headers=None):
            self._chunks = chunks
            self.status_code = status
            self.headers = dict(headers or {})

        def iter_content(self, size):
            for chunk in self._chunks:
                yield chunk

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Session:
        def __init__(self, script):
            self.script = list(script)
            self.headers: list = []

        def get(self, url, headers=None, cookies=None, timeout=None, stream=False):
            self.headers.append(dict(headers or {}))
            return self.script.pop(0)

    # ① 第一次只收到 400 字节 → 第二次带 Range 把剩下的 600 拿回来
    session = _Session([
        _Resp([full[:400]], 200, {"Content-Length": "1000"}),
        _Resp([full[400:]], 206, {"Content-Range": "bytes 400-999/1000",
                                  "Content-Length": "600"}),
    ])
    data = fetch_bytes(session, "https://img/a.jpg", retries=3)
    expect(data == full, "续传后的内容应与原始一致，实际 {} 字节".format(len(data)))
    expect(len(session.headers) == 2,
           "续传一次就该成功，实际请求 {} 次".format(len(session.headers)))
    expect("Range" not in session.headers[0], "第一次不该带 Range")
    expect(session.headers[1].get("Range") == "bytes=400-",
           "第二次必须从断点续传：{}".format(session.headers[1]))
    expect(all(h.get("Accept-Encoding") == "identity" for h in session.headers),
           "续传必须关掉传输压缩，否则 Range 偏移量对不上、拼出来是坏文件")

    # ② 服务端不吃 Range（返回 200 全量）→ 丢掉那半截，整份重来
    session2 = _Session([
        _Resp([full[:400]], 200, {"Content-Length": "1000"}),
        _Resp([full], 200, {"Content-Length": "1000"}),
    ])
    data2 = fetch_bytes(session2, "https://img/b.jpg", retries=3)
    expect(data2 == full, "服务端不支持 Range 时应整份重下，不能拼接")

    # ③ 一直断流 → 重试耗尽后报错，且说明已重试几次、收到多少
    session3 = _Session([_Resp([full[:400]], 200, {"Content-Length": "1000"}) for _ in range(3)])
    try:
        fetch_bytes(session3, "https://img/c.jpg", retries=3)
        raise AssertionError("重试耗尽后应抛 NetworkError")
    except NetworkError as exc:
        expect("已重试 3 次" in str(exc), "报错应说明重试次数：{}".format(exc))
        expect("400" in str(exc), "报错应说明收到多少字节：{}".format(exc))

    # ④ 403 是 Referer / 防盗链问题，重试没意义 → 只请求一次
    session4 = _Session([_Resp([], 403, {}) for _ in range(3)])
    try:
        fetch_bytes(session4, "https://img/d.jpg", retries=3)
        raise AssertionError("403 应抛 NetworkError")
    except NetworkError as exc:
        expect("403" in str(exc), "报错应带状态码：{}".format(exc))
    expect(len(session4.headers) == 1, "403 不该重试：{}".format(len(session4.headers)))
    return "断点续传 / 不支持 Range 时整份重下 / 重试耗尽 / 403 不重试"


@check("合集「文章图片」选项：使用原链接时一个请求都不发（回归哨兵）")
def t_collection_img_mode():
    from lofter.config import Account, CollectionConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as cm
    from lofter.tasks.base import TaskContext

    # ---- 映射与老配置迁移
    expect(CollectionConfig().img_mode == "下载到本地", "默认应下载图片")
    expect(CollectionConfig().download_images is True, "默认 download_images 应为 True")
    expect(CollectionConfig(img_mode="使用原链接").download_images is False, "选项映射错误")
    expect(CollectionConfig.from_dict({"save_img": False}).img_mode == "使用原链接",
           "老的 save_img=False 必须迁移成「使用原链接」，否则行为被悄悄改回去")
    expect(CollectionConfig.from_dict({"save_img": True}).img_mode == "下载到本地",
           "老的 save_img=True 应迁移成「下载到本地」")
    expect(CollectionConfig.from_dict({"save_img": "false"}).img_mode == "使用原链接",
           "手写成字符串 'false' 也要能识别")
    expect(CollectionConfig.from_dict({"save_img": False, "img_mode": "下载到本地"}).img_mode
           == "下载到本地", "显式 img_mode 应优先于老的 save_img")

    with tempfile.TemporaryDirectory() as tmp:
        account = Account()
        account.login_auth = "probe"
        ctx = TaskContext(account, NullReporter(), tmp)
        image_dir = os.path.join(tmp, "images")
        record = {"title": "带图的章", "url": "https://a.lofter.com/post/1_1",
                  "content_html": '<p>看图</p><img src="https://imglf1.lf1.net/a.jpg"/>',
                  "photo_urls": ["https://imglf1.lf1.net/a.jpg"],
                  "tags": [], "author": "作者甲", "publish_time": ""}
        meta = {"name": "测试合集", "author": "作者甲"}

        original = cm.fetch_bytes
        calls: list = []

        def fake_fetch(*args, **kwargs):
            calls.append(args[1] if len(args) > 1 else kwargs.get("url"))
            return b"IMG"

        cm.fetch_bytes = fake_fetch
        try:
            # ↓ 这几条就是「选项声明了但没人读」那个回归的哨兵：
            #   之前 save_img 完全没被读取，勾不勾都会去下图片。
            links_cfg = CollectionConfig(img_mode="使用原链接", save_format="md")
            text, _, _, absolute = cm.compose_chapter(
                ctx, links_cfg, record, 1, 1, meta, image_dir)
            expect(calls == [], "「使用原链接」下绝不该发下载请求：{}".format(calls))
            expect(not os.path.exists(image_dir), "「使用原链接」下不该建 images/ 目录")
            expect("https://imglf1.lf1.net/a.jpg" in text, "正文应保留原始图片链接")
            expect("images/" not in text, "正文里不该出现本地图片路径")
            expect(absolute == {}, "不该有本地图片映射")

            local_cfg = CollectionConfig(img_mode="下载到本地", save_format="md")
            text2, _, _, absolute2 = cm.compose_chapter(
                ctx, local_cfg, record, 2, 1, meta, image_dir)
            expect(len(calls) == 1, "「下载到本地」应发一次请求：{}".format(calls))
            expect("images/002-01.jpg" in text2, "正文应换成本地路径：{}".format(text2[:120]))
            expect(os.path.exists(os.path.join(image_dir, "002-01.jpg")), "图片应落盘")
            expect(len(absolute2) == 1, "应有一个本地图片映射")
        finally:
            cm.fetch_bytes = original
    return "4 种老配置写法迁移 + 使用原链接零请求、不建目录、保留原链接"


@check("合集批量：取消要向上抛，不能记成「合集处理失败」")
def t_collection_cancel_not_failure():
    from lofter.config import Account, CollectionConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module
    from lofter.tasks import get_task
    from lofter.tasks.base import TaskContext

    class _CancelApi:
        """模拟「抓到一半用户点了取消」。"""

        def __init__(self, *args, **kwargs) -> None:
            pass

        def collection_meta(self, collection_id):
            raise TaskCancelled("用户点了取消")

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            return iter(())

    original = collection_module.AppApi
    collection_module.AppApi = _CancelApi
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CollectionConfig(source="collection_id", collection_id=["111", "222"],
                                   base_dir=tmp, img_mode="使用原链接")
            account = Account()
            account.login_auth = "probe"
            ctx = TaskContext(account, NullReporter(), tmp)
            try:
                get_task("collection").run(ctx, cfg)
                raise AssertionError("取消应该向上抛 TaskCancelled")
            except TaskCancelled:
                pass
            expect(not ctx.stats.get("失败合集"),
                   "取消不该被记成「失败合集」：{}".format(ctx.stats))
    finally:
        collection_module.AppApi = original
    return "TaskCancelled 直接上抛，不污染失败统计"


@check("主页扫描：多种模板链接抽取 / 规范化去重 / 下一页识别")
def t_homepage_extract_templates():
    from lofter.tasks.homepage import (extract_post_links, find_next_page_url,
                                       normalize_homepage_url, set_page_param)

    home = "https://writer.lofter.com/"
    m_post_html = """
    <div class="m-post article">
      <div class="cont"><h2><a href="https://writer.lofter.com/post/abc123_1001">标题</a></h2>
      <div class="text"><p><a href="https://writer.lofter.com/post/abc123_1002?incantation=x#c">前文</a></p></div></div>
      <div class="info">
        <a href="https://writer.lofter.com/post/abc123_1001">2026-01-01</a>
        <a href="https://writer.lofter.com/post/abc123_1001">热度</a>
      </div>
    </div>
    <a href="https://other.lofter.com/post/def456_2001">别作者</a>
    <a href="https://writer.lofter.com/about">关于</a>
    <a href="/post/abc123_1003">相对链接</a>
    """
    links = extract_post_links(m_post_html, home)
    expect(links == [
        "https://writer.lofter.com/post/abc123_1001",
        "https://writer.lofter.com/post/abc123_1002",
        "https://writer.lofter.com/post/abc123_1003",
    ], "m-post 模板抽取/去重/同域过滤不对：{}".format(links))

    old_html = ('<div class="postwrapper"><div>'
                '<div class="day"><a href="https://writer.lofter.com/post/abc123_2001">2026</a></div>'
                '<div class="day"><a href="https://writer.lofter.com/post/abc123_2002">2026</a></div>'
                '</div></div>')
    expect(extract_post_links(old_html, home) == [
        "https://writer.lofter.com/post/abc123_2001",
        "https://writer.lofter.com/post/abc123_2002",
    ], "默认模板（postwrapper/day）反而丢了")

    json_html = ('<div id="app"></div><script>window.state={"posts":['
                 '{"permalink":"https:\\/\\/writer.lofter.com\\/post\\/abc123_3001"},'
                 '{"url":"http://writer.lofter.com/post/abc123_3002"}]}</script>')
    expect(extract_post_links(json_html, home) == [
        "https://writer.lofter.com/post/abc123_3001",
        "https://writer.lofter.com/post/abc123_3002",
    ], "内嵌 JSON 里的文章地址没兜住")
    rel_json = '<script>var x = {"permalink":"/post/abc123_3003"};</script>'
    expect(extract_post_links(rel_json, home) == ["https://writer.lofter.com/post/abc123_3003"],
           "相对路径 JSON 兜底失败")

    expect(normalize_homepage_url("https://writer.lofter.com/?act=qbdashboardlike#x")
           == "https://writer.lofter.com/", "带 ?act 的主页链接没规范化")
    expect(normalize_homepage_url("writer.lofter.com") == "https://writer.lofter.com/",
           "无协议的主页链接没补全")
    expect(set_page_param("https://writer.lofter.com/?act=x", 3)
           == "https://writer.lofter.com/?page=3", "page 参数构造不对")

    page1 = "https://writer.lofter.com/?page=1"
    cases = [
        ('<a class="next" href="?page=2&t=123" title="下一页"></a>',
         "https://writer.lofter.com/?page=2&t=123"),
        ('<a class="icon f-fr" href="?page=2">下一页</a>',
         "https://writer.lofter.com/?page=2"),
        ('<a class="nextpagelink" href="?page=2"></a>',
         "https://writer.lofter.com/?page=2"),
        ('<a class="nxt" href="?page=2"></a>', "https://writer.lofter.com/?page=2"),
        ('<a class="scrollnxt" href="?page=2"></a>', "https://writer.lofter.com/?page=2"),
        ('<a href="?page=2">2</a>', "https://writer.lofter.com/?page=2"),
        ('<a href="/page/2">2</a>', "https://writer.lofter.com/page/2"),
    ]
    for markup, want in cases:
        got = find_next_page_url(markup, page1, home)
        expect(got == want, "下一页识别不对：{!r} -> {!r}".format(markup, got))
    bad = ('<a class="prev" href="?page=0">上一页</a>'
           '<a class="next" href="/tag/foo">下一页</a>'
           '<a class="next" href="https://other.lofter.com/?page=2">下一页</a>'
           '<a class="next" href="https://writer.lofter.com/post/abc123_9999">2</a>')
    expect(find_next_page_url(bad, page1, home) == "",
           "不该跟随上一页/跨域/文章或无关链接")
    return "m-post/默认模板/JSON 兜底 + 去重同域 + 7 种下一页 + 误判拦截"


@check("主页扫描任务：多模板翻页 / 跨页去重 / 无新链接自动停")
def t_homepage_task_multitemplate():
    from lofter import tasks as tasks_pkg
    from lofter.config import Account, HomepageConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import homepage as hm

    calls = []
    page1 = ('<a href="https://writer.lofter.com/post/abc_1001">1</a>'
             '<a href="https://writer.lofter.com/post/abc_1002">2</a>'
             '<a class="next" href="?page=2&t=111">下一页</a>')
    page2 = ('<a href="https://writer.lofter.com/post/abc_1001">置顶重复</a>'
             '<a href="https://writer.lofter.com/post/abc_1003">3</a>'
             '<a href="/post/abc_1004">4</a>')
    pages = {
        "https://writer.lofter.com/?page=1": page1,
        "https://writer.lofter.com/?page=2&t=111": page2,
        "https://writer.lofter.com/?page=3": "<div>该页没有文章</div>",
    }

    def fake_fetch(ctx, homepage_url, page_url):
        calls.append(page_url)
        return pages.get(page_url, "")

    original_fetch = hm.fetch_homepage_html
    original_sleep = hm.time.sleep
    hm.fetch_homepage_html = fake_fetch
    hm.time.sleep = lambda _seconds: None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = HomepageConfig(url="https://writer.lofter.com/?act=qbdashboardlike#top",
                                 output="links.txt", base_dir=tmp)
            account = Account()
            account.login_auth = "probe"
            ctx = tasks_pkg.TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("homepage").run(ctx, cfg)
            lines = open(os.path.join(tmp, "links.txt"), encoding="utf-8").read().splitlines()
            expect(lines == [
                "https://writer.lofter.com/post/abc_1001",
                "https://writer.lofter.com/post/abc_1002",
                "https://writer.lofter.com/post/abc_1003",
                "https://writer.lofter.com/post/abc_1004",
            ], "任务输出链接不对：{}".format(lines))
            expect(calls == ["https://writer.lofter.com/?page=1",
                             "https://writer.lofter.com/?page=2&t=111",
                             "https://writer.lofter.com/?page=3"],
                   "翻页路径不符合预期：{}".format(calls))

        # 模板忽略 page 参数（每页返回同样的链接）时要停下，不能死循环
        calls2 = []
        stuck = '<a href="https://writer.lofter.com/post/abc_2001">1</a>'

        def fake_fetch_stuck(ctx, homepage_url, page_url):
            calls2.append(page_url)
            return stuck

        hm.fetch_homepage_html = fake_fetch_stuck
        with tempfile.TemporaryDirectory() as tmp:
            cfg = HomepageConfig(url="https://writer.lofter.com/", output="links.txt",
                                 base_dir=tmp)
            account = Account()
            account.login_auth = "probe"
            ctx = tasks_pkg.TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("homepage").run(ctx, cfg)
            lines = open(os.path.join(tmp, "links.txt"), encoding="utf-8").read().splitlines()
            expect(lines == ["https://writer.lofter.com/post/abc_2001"],
                   "不翻页模板的输出不对：{}".format(lines))
            expect(len(calls2) == 2, "不翻页模板应探测第 2 页后停止：{}".format(calls2))
    finally:
        hm.fetch_homepage_html = original_fetch
        hm.time.sleep = original_sleep
    return "跟随 next 链接 + 回退 page=N + 跨页去重 + 模板不翻页自动停"


@check("作者主页抓取：链接自动补斜杠 + Host 按目标域名 + 不再 404")
def t_author_host_and_url():
    from lofter.archive import make_archive_head
    from lofter.config import AuthorImgConfig, AuthorTxtConfig
    from lofter.errors import ConfigError
    from lofter.net import get_text
    from lofter.tasks import author_img, author_txt
    from lofter.utils import normalize_author_url

    expect(normalize_author_url("https://writer.lofter.com") == "https://writer.lofter.com/",
           "不带结尾斜杠时没自动补上")
    expect(normalize_author_url("https://writer.lofter.com/?act=x#y") == "https://writer.lofter.com/",
           "查询串/锚点没去掉")
    expect(normalize_author_url("writer.lofter.com") == "https://writer.lofter.com/",
           "无协议时没补 https")
    expect(normalize_author_url("") == "", "空链接应返回空串")

    AuthorTxtConfig(author_url="https://writer.lofter.com").validate()
    AuthorImgConfig(author_url="https://writer.lofter.com").validate()
    for cls in (AuthorTxtConfig, AuthorImgConfig):
        try:
            cls(author_url="https://").validate()
            raise AssertionError("空作者链接应被拦下")
        except ConfigError:
            pass

    class _Resp:
        status_code = 200
        content = "<html>ok</html>".encode("utf-8")

    class _FakeSession:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return _Resp()

    fake = _FakeSession()
    out = get_text(fake, "https://writer.lofter.com/view",
                   referer="https://writer.lofter.com/", cookies={"k": "v"})
    expect(out == "<html>ok</html>", "get_text 返回值不对")
    call_url, kwargs = fake.calls[0]
    expect(call_url == "https://writer.lofter.com/view", "请求 URL 不对")
    expect(kwargs["headers"]["Host"] == "writer.lofter.com",
           "Host 没按目标域名填：{}".format(kwargs["headers"]))
    expect(kwargs["headers"]["Referer"] == "https://writer.lofter.com/", "Referer 丢了")
    expect(kwargs["cookies"] == {"k": "v"}, "cookies 丢了")
    get_text(fake, "https://www.lofter.com/")
    expect(fake.calls[1][1]["headers"]["Host"] == "www.lofter.com", "www 域 Host 不对")

    hdr = make_archive_head("https://writer.lofter.com/")
    expect(hdr["Host"] == "writer.lofter.com", "归档请求 Host 不对：{}".format(hdr.get("Host")))
    expect(hdr["Referer"] == "https://writer.lofter.com/view",
           "归档 Referer 多斜杠/不对：{}".format(hdr.get("Referer")))

    # resolve_author：输入不带结尾 / 也要拼成 .../view（不能是 //view 或 Host=www 导致 404）
    html = ('<html><head><title>归档 - 测试作者</title></head><body>'
            '<iframe id="control_frame" src="//www.lofter.com/control?blogId=12345">'
            '</iframe></body></html>')
    seen = []
    called_urls = []

    class _FakeCtx:
        class _Acc:
            def cookie_dict(self):
                return {"ck": "cv"}
        account = _Acc()

        def session(self, host=None, referer=None):
            sess = _FakeSession()
            seen.append((sess, host, referer))
            return sess

        def log(self, *args, **kwargs):
            pass

        def ask(self, question, default=""):
            return default

    def _fake_get(session, url, **kwargs):
        called_urls.append(url)
        return html

    orig_txt_get = author_txt.get_text
    orig_img_get = author_img.get_text
    author_txt.get_text = _fake_get
    author_img.get_text = _fake_get
    try:
        ctx = _FakeCtx()
        aid, ip, name = author_txt.resolve_author(ctx, "https://writer.lofter.com")
        expect((aid, ip, name) == ("12345", "writer", "测试作者"),
               "author_txt.resolve_author 结果不对：{}".format((aid, ip, name)))
        expect(called_urls[-1] == "https://writer.lofter.com/view",
               "归档页 URL 拼接不对：{}".format(called_urls[-1]))
        expect(seen[-1][1] == "writer.lofter.com" and seen[-1][2] == "https://writer.lofter.com/view",
               "resolve_author 的 session host/referer 不对：{}".format(seen[-1][1:]))
        aid2, ip2, name2 = author_img.resolve_author(ctx, "https://writer.lofter.com")
        expect((aid2, ip2, name2) == ("12345", "writer", "测试作者"),
               "author_img.resolve_author 结果不对：{}".format((aid2, ip2, name2)))
        expect(called_urls[-1] == "https://writer.lofter.com/view",
               "author_img 归档页 URL 拼接不对：{}".format(called_urls[-1]))
    finally:
        author_txt.get_text = orig_txt_get
        author_img.get_text = orig_img_get
    return "补斜杠/去参数 + Host 按目标域名 + 归档头 + resolve_author 均正确"


@check("作者评论含 emoji：代理字符修复 / JS 转义 / 保存不抛 UnicodeEncodeError")
def t_surrogate_repair_author_txt():
    from lofter.config import Account, AuthorTxtConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import author_txt
    from lofter.tasks.base import TaskContext
    from lofter.utils import js_unescape_latin, js_unescape_utf8, repair_surrogates

    emoji = "\U0001F47F"
    packed = "\ud83d\udc7f"
    expect(repair_surrogates("a" + packed + "b") == "a" + emoji + "b",
           "成对代理字符没有合并回 emoji")
    expect(repair_surrogates("a\ud83db") == "a\ufffdb", "孤立代理应替换成 U+FFFD")
    expect(js_unescape_utf8(r"\ud83d\udc7f") == emoji, "评论 JS 转义里的 emoji 还原失败")
    expect(js_unescape_latin(r"\ud83d\udc7f") == emoji, "latin 版 JS 转义 emoji 还原失败")

    html = ('<html><body><div class="content"><div class="text">'
            '<p>正文段落</p></div></div></body></html>')
    old_get = author_txt.get_text
    old_comments = author_txt.fetch_comments
    author_txt.get_text = lambda session, url, **kwargs: html
    author_txt.fetch_comments = lambda ctx, parse: ["2026-01-01 某人：好耶" + packed]
    try:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = TaskContext(Account(), NullReporter(), tmp)
            cfg = AuthorTxtConfig(author_url="https://writer.lofter.com/",
                                  base_dir=tmp, get_comm=True)
            blog = {"url": "https://writer.lofter.com/post/abc_1", "time": "2026-01-01",
                    "title": "带评论的文章", "print_title": "带评论的文章",
                    "blog_type": "article"}
            saved = author_txt.save_file(ctx, cfg, [blog], "测试作者", "writer", tmp)
            expect(saved == ["带评论的文章 by 测试作者.txt"],
                   "保存文件名不对：{}".format(saved))
            text = open(os.path.join(tmp, saved[0]), encoding="utf-8").read()
            expect(emoji in text, "emoji 评论没有保存成正常字符：{}".format(repr(text[-60:])))
            expect("\ud83d" not in text, "文件里仍残留代理字符")
    finally:
        author_txt.get_text = old_get
        author_txt.fetch_comments = old_comments
    return "代理对合并 / 孤立代理替换 / JS 转义 / 评论 emoji 写盘成功"


@check("归档翻页：按最后一条时间继续，不会只抓第一页 50 篇")
def t_archive_pagination():
    from lofter import archive as arc
    import lofter.net as net

    page1 = ("s0.blogId=100;\ns0.time=3000;s0.type=1;\n"
             "s1.blogId=101;\ns1.time=2000;s1.type=1;\n")
    page2 = "s2.blogId=102;\ns2.time=1000;s2.type=1;\n"
    calls = []

    def fake_post_dwr(session, url, data):
        calls.append(data["c0-param2"])
        return page1 if len(calls) == 1 else page2

    orig_post = arc.post_dwr
    orig_sleep = net.polite_sleep
    arc.post_dwr = fake_post_dwr
    net.polite_sleep = lambda *args, **kwargs: None
    try:
        class _Session:
            headers = {}

        entries = arc.fetch_archive_entries(
            _Session(), "https://writer.lofter.com/", "123",
            query_num=2, entry_pattern=arc.ENTRY_PATTERN_TXT)
        expect(len(calls) == 2, "应翻两页，实际请求 {} 次：{}".format(len(calls), calls))
        expect(calls[1] == "number:2000",
               "第二页时间锚点应取本页最后一条的 time：{}".format(calls[1]))
        expect(len(entries) == 3, "两页共应拿到 3 条：{}".format(len(entries)))
    finally:
        arc.post_dwr = orig_post
        net.polite_sleep = orig_sleep
    return "两页衔接：第二页 c0-param2 = 第一页最后一条 time，共 3 条"


@check("作者文章断点续传/增量更新：状态映射、跳过旧文、只补新、覆盖更新")
def t_author_txt_incremental_resume():
    from lofter.config import Account, AuthorTxtConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import author_txt
    from lofter.tasks.base import TaskContext

    with tempfile.TemporaryDirectory() as tmp:
        calls = []
        update_mode = [False]
        bodies = {"u1": "正文一", "u2": "正文二", "u3": "正文三"}

        def fake_get(session, url, **kwargs):
            calls.append(url)
            body = "更新后的正文一" if (url == "u1" and update_mode[0]) else bodies[url]
            return '<div class="content"><div class="text"><p>{}</p></div></div>'.format(body)

        old_get = author_txt.get_text
        old_comments = author_txt.fetch_comments
        author_txt.get_text = fake_get
        author_txt.fetch_comments = lambda ctx, parse: []
        try:
            def blog(key, title):
                return {"url": key, "time": "2026-01-01", "title": title,
                        "print_title": title, "blog_type": "article"}
            b1, b2, b3 = blog("u1", "文章一"), blog("u2", "文章二"), blog("u3", "文章三")
            f1 = "文章一 by 测试作者.txt"
            f2 = "文章二 by 测试作者.txt"
            f3 = "文章三 by 测试作者.txt"
            cfg = AuthorTxtConfig(author_url="https://writer.lofter.com/", base_dir=tmp)
            expect(cfg.skip_existing is True, "默认应开启已保存文章跳过")

            ctx1 = TaskContext(Account(), NullReporter(), tmp)
            saved1 = author_txt.save_file(ctx1, cfg, [b1, b2], "测试作者", "writer", tmp)
            expect(saved1 == [f1, f2], "首次保存文件名不对：{}".format(saved1))
            expect(calls == ["u1", "u2"], "首次应只请求两篇正文：{}".format(calls))
            state_path = os.path.join(tmp, author_txt.STATE_FILE)
            expect(os.path.exists(state_path), "状态文件没生成")
            state = json.load(open(state_path, encoding="utf-8"))
            expect(set(state["posts"]) == {"u1", "u2"}, "状态映射不对：{}".format(state))

            # 增量：只补新增，旧文章一个正文请求都不发
            calls.clear()
            ctx2 = TaskContext(Account(), NullReporter(), tmp)
            saved2 = author_txt.save_file(ctx2, cfg, [b1, b2, b3], "测试作者", "writer", tmp)
            expect(saved2 == [f1, f2, f3], "增量后的全部文件名不对：{}".format(saved2))
            expect(calls == ["u3"], "增量应只请求新文章 u3：{}".format(calls))
            expect(ctx2.stats.get("已存在跳过") == 2 and ctx2.stats.get("已保存文章") == 1,
                   "增量统计不对：{}".format(ctx2.stats))

            # 断点：状态还在但文件丢了 → 重抓写回原文件名，不是 (2)
            os.remove(os.path.join(tmp, f2))
            calls.clear()
            ctx3 = TaskContext(Account(), NullReporter(), tmp)
            saved3 = author_txt.save_file(ctx3, cfg, [b1, b2], "测试作者", "writer", tmp)
            expect(calls == ["u2"], "只应补缺失的第二篇：{}".format(calls))
            expect(saved3 == [f1, f2], "补回后的文件名不对：{}".format(saved3))
            expect(os.path.exists(os.path.join(tmp, f2)) and
                   not os.path.exists(os.path.join(tmp, "文章二 by 测试作者(2).txt")),
                   "补回时不该生成重名副本")

            # 保存更新：skip_existing=False 重抓并原地覆盖，不生成副本
            calls.clear()
            update_mode[0] = True
            cfg_up = AuthorTxtConfig(author_url="https://writer.lofter.com/", base_dir=tmp,
                                     skip_existing=False)
            ctx4 = TaskContext(Account(), NullReporter(), tmp)
            saved4 = author_txt.save_file(ctx4, cfg_up, [b1], "测试作者", "writer", tmp)
            expect(calls == ["u1"] and saved4 == [f1],
                   "更新模式应重抓并覆盖原文件：{} {}".format(calls, saved4))
            body = open(os.path.join(tmp, f1), encoding="utf-8").read()
            expect("更新后的正文一" in body, "旧文件没被更新")
            expect(not os.path.exists(os.path.join(tmp, "文章一 by 测试作者(2).txt")),
                   "更新模式不该生成 (2) 副本")
            expect(ctx4.stats.get("已更新文章") == 1, "更新统计不对：{}".format(ctx4.stats))

            # 兼容旧输出：无状态文件时，同名非空旧文件应认作已保存并补记状态
            os.remove(state_path)
            calls.clear()
            ctx5 = TaskContext(Account(), NullReporter(), tmp)
            saved5 = author_txt.save_file(ctx5, cfg, [b1], "测试作者", "writer", tmp)
            expect(saved5 == [f1] and calls == [],
                   "无状态时同名旧文件应跳过且不发请求：{} {}".format(saved5, calls))
            expect(os.path.exists(state_path), "跳过旧文件后应补齐状态文件")
        finally:
            author_txt.get_text = old_get
            author_txt.fetch_comments = old_comments
    return "状态映射 + 增量只发新请求 + 缺文件补回原名 + 更新原位覆盖 + 旧输出兼容"


@check("作者图片断点续传：失败保留重试 + 已存在图片跳过 + 原子写盘")
def t_author_img_resume_retry_skip():
    from lofter.config import Account, AuthorImgConfig
    from lofter.errors import NetworkError
    from lofter.progress import read_json, read_text, write_json
    from lofter.reporter import NullReporter
    from lofter.tasks import author_img
    from lofter.tasks.base import TaskContext
    from lofter.utils import sanitize_filename

    with tempfile.TemporaryDirectory() as tmp:
        old_get = author_img.get_text
        old_sleep = author_img.polite_sleep
        old_fetch = author_img.fetch_bytes
        author_img.polite_sleep = lambda *args, **kwargs: None
        try:
            ctx = TaskContext(Account(), NullReporter(), tmp)
            cfg = AuthorImgConfig(author_url="https://writer.lofter.com/", base_dir=tmp)
            expect(cfg.skip_existing is True, "图片默认应跳过已存在文件")
            paths = author_img.init_state_files(tmp, ctx)

            # 解析阶段：u1 失败保留、u2 成功；重跑重试 u1，成功后标记 finished
            def fake_get_fail(session, url, **kwargs):
                if url == "u1":
                    raise NetworkError("temporary fail")
                return 'var im = "https://imglf1.lf127.net/img/a.jpg";'

            author_img.get_text = fake_get_fail
            blogs = [{"blog_url": "u1", "time": "2026-01-01"},
                     {"blog_url": "u2", "time": "2026-01-02"}]
            author_img.parse_blogs_info(ctx, cfg, blogs, [], "作者", "writer", tmp, paths, {})
            pending = read_json(paths[author_img.BLOGS_FILE], []) or []
            expect([b["blog_url"] for b in pending] == ["u1"],
                   "失败博客应保留待重试：{}".format(pending))
            imgs = read_json(paths[author_img.IMGS_FILE], []) or []
            expect(len(imgs) == 1, "成功博客的图片应写入待下载：{}".format(imgs))

            author_img.get_text = lambda session, url, **kwargs: 'var im = "https://imglf1.lf127.net/img/b.jpg";'
            author_img.parse_blogs_info(ctx, cfg, pending,
                                        read_json(paths[author_img.PARSED_FILE], []) or [],
                                        "作者", "writer", tmp, paths, {})
            expect(read_text(paths[author_img.BLOGS_FILE]).strip() == author_img.FINISHED,
                   "重试成功后应标记 finished")
            imgs = read_json(paths[author_img.IMGS_FILE], []) or []
            expect(len(imgs) == 2, "两篇博客的图片应都进待下载：{}".format(imgs))

            # 下载阶段：a.jpg 已存在跳过；i2 失败保留；i3 成功原子落盘
            author_dir = os.path.join(tmp, "img", "作者[writer]")
            os.makedirs(author_dir, exist_ok=True)
            pic_a = sanitize_filename("a.jpg")
            pic_b = sanitize_filename("b.jpg")
            pic_c = sanitize_filename("c.jpg")
            with open(os.path.join(author_dir, pic_a), "wb") as fp:
                fp.write(b"already")
            todo = [{"img_url": "i1", "pic_name": "a.jpg"},
                    {"img_url": "i2", "pic_name": "b.jpg"},
                    {"img_url": "i3", "pic_name": "c.jpg"}]
            fetch_calls = []

            def fake_fetch_fail(session, url, **kwargs):
                fetch_calls.append(url)
                if url == "i2":
                    raise NetworkError("img down")
                return b"NEW"

            author_img.fetch_bytes = fake_fetch_fail
            saved = []
            author_img.download_img(ctx, todo, saved, "作者", "writer",
                                    "https://writer.lofter.com/", tmp, paths, 10, True)
            expect(fetch_calls == ["i2", "i3"],
                   "已存在图片应跳过不请求；只请求 i2/i3：{}".format(fetch_calls))
            expect(open(os.path.join(author_dir, pic_a), "rb").read() == b"already",
                   "已存在图片不应被覆盖")
            expect(open(os.path.join(author_dir, pic_c), "rb").read() == b"NEW",
                   "新图片内容不对")
            expect(ctx.stats.get("图片已存在跳过") == 1, "跳过统计不对：{}".format(ctx.stats))
            pending_imgs = read_json(paths[author_img.IMGS_FILE], []) or []
            expect([i["img_url"] for i in pending_imgs] == ["i2"],
                   "失败图片应保留待重试：{}".format(pending_imgs))

            # 重试下载失败的那张，成功后 finished
            ctx2 = TaskContext(Account(), NullReporter(), tmp)
            fetch_calls.clear()
            author_img.fetch_bytes = lambda session, url, **kwargs: (fetch_calls.append(url) or b"RETRY")
            saved2 = []
            author_img.download_img(ctx2, pending_imgs, saved2, "作者", "writer",
                                    "https://writer.lofter.com/", tmp, paths, 10, True)
            expect(fetch_calls == ["i2"], "重试应只下失败的那张：{}".format(fetch_calls))
            expect(open(os.path.join(author_dir, pic_b), "rb").read() == b"RETRY",
                   "重试图片内容不对")
            expect(read_text(paths[author_img.IMGS_FILE]).strip() == author_img.FINISHED,
                   "全部图片完成后应标记 finished")
        finally:
            author_img.get_text = old_get
            author_img.polite_sleep = old_sleep
            author_img.fetch_bytes = old_fetch
    return "失败博客/图片保留重试 + 完成后 finished + 已存在图片跳过 + 原子替换"

@check("合集断点强化：0 字节残留不算已下载 + 原子写章节 + 关跳过=更新覆盖")
def t_collection_resume_empty_atomic():
    from lofter import tasks as tasks_pkg
    from lofter.config import Account, CollectionConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module
    from lofter.tasks.base import TaskContext

    class _Api:
        def __init__(self, *args, **kwargs):
            pass

        def collection_meta(self, collection_id):
            return {"id": collection_id, "name": "断点合集", "post_count": 3,
                    "blog_id": "1", "author": "作者甲", "tags": [], "description": ""}

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            yield PROBE_COLLECTION_ITEMS

        def post_detail(self, blog_id, post_id):
            return {}

    original = collection_module.AppApi
    collection_module.AppApi = _Api
    try:
        with tempfile.TemporaryDirectory() as tmp:
            account = Account()
            account.login_auth = "probe"
            cfg = CollectionConfig(source="collection_id", collection_id="123456",
                                   base_dir=tmp, save_format="txt", img_mode="使用原链接",
                                   save_index=False, save_json=False, merge_into_one=False)
            ctx1 = TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("collection").run(ctx1, cfg)
            cdir = os.path.join(tmp, "collection", "断点合集")
            chapter2 = os.path.join(cdir, "002_第二章 再会.txt")
            expect(os.path.getsize(chapter2) > 0, "第一章运行应写出章节")

            # 模拟中断留下的 0 字节文件：不能算已保存，应重抓补回
            open(chapter2, "w").close()
            ctx2 = TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("collection").run(ctx2, cfg)
            expect(ctx2.stats.get("已保存章节") == 1 and ctx2.stats.get("已存在跳过") == 2,
                   "0 字节章节应被重下，其余两章跳过：{}".format(ctx2.stats))
            expect("正文二" in open(chapter2, encoding="utf-8").read(),
                   "0 字节章节重下后内容不对")
            expect(not os.path.exists(chapter2 + ".part"), "原子写临时文件没清理")

            # 关掉「已下载的章节跳过」= 全部重抓覆盖已有文件（保存更新），不产生副本
            cfg_update = CollectionConfig(source="collection_id", collection_id="123456",
                                          base_dir=tmp, save_format="txt", img_mode="使用原链接",
                                          save_index=False, save_json=False, merge_into_one=False,
                                          skip_existing=False)
            ctx3 = TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("collection").run(ctx3, cfg_update)
            expect(ctx3.stats.get("已保存章节") == 3, "更新模式应重存 3 章：{}".format(ctx3.stats))
            expected_files = {"001_第一章 初遇.txt", "002_第二章 再会.txt", "003_第三章 归途.txt"}
            expect(set(os.listdir(cdir)) == expected_files,
                   "更新模式不该生成重名副本：{}".format(os.listdir(cdir)))
    finally:
        collection_module.AppApi = original
    return "0 字节重下 + 跳过其余 + .part 清理 + skip_existing=False 原位覆盖 3 章"

@check("章节选择表达式：单章 / 区间 / 到末尾 / 中文分隔 / 非法格式拦截")
def t_chapter_selection_parse():
    from lofter.config import CollectionConfig
    from lofter.errors import ConfigError
    from lofter.utils import parse_chapter_selection, validate_chapter_selection

    expect(parse_chapter_selection("1-3,5,8-", 10) == {1, 2, 3, 5, 8, 9, 10},
           "单章/区间/到末尾解析错误")
    expect(parse_chapter_selection("-2，4、6 8~10；99-120", 10) == {1, 2, 4, 6, 8, 9, 10},
           "中文分隔/开头区间/超范围忽略解析错误")
    expect(parse_chapter_selection("1—3", 5) == {1, 2, 3}, "全角破折号区间未识别")
    expect(parse_chapter_selection("5-", 0) == set(), "空合集应返回空集合")
    expect(parse_chapter_selection("", 10) == set(), "空表达式应返回空集合（由调用方视为全部）")
    for bad in ("0", "abc", "3-1", "1--2", "-", "1-2-3"):
        try:
            validate_chapter_selection(bad)
        except ConfigError:
            pass
        else:
            raise AssertionError("非法章节表达式未拦截：{}".format(bad))
    bad_cfg = CollectionConfig(source="collection_id", collection_id="123",
                               chapter_select="1-abc")
    try:
        bad_cfg.validate()
    except ConfigError:
        pass
    else:
        raise AssertionError("配置校验没拦截非法 chapter_select")
    return "1-3,5,8- / -2 / 中文分隔 / 超范围忽略 / 6 种非法格式拦截"


@check("合集选择性下载：保留原编号、导航只在选中章之间、目录标注未下载、合并汇总")
def t_collection_selective_download():
    import copy
    from lofter import tasks as tasks_pkg
    from lofter.config import Account, CollectionConfig
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module
    from lofter.tasks.base import TaskContext

    class _Api:
        def __init__(self, *args, **kwargs):
            pass

        def collection_meta(self, collection_id):
            return {"id": collection_id, "name": "断点合集", "post_count": 3,
                    "blog_id": "1", "author": "作者甲", "tags": [], "description": ""}

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            yield copy.deepcopy(PROBE_COLLECTION_ITEMS)

        def post_detail(self, blog_id, post_id):
            return {}

    original = collection_module.AppApi
    collection_module.AppApi = _Api
    try:
        with tempfile.TemporaryDirectory() as tmp:
            account = Account()
            account.login_auth = "probe"
            common = dict(source="collection_id", collection_id="123456",
                          base_dir=tmp, save_format="txt", img_mode="使用原链接",
                          save_index=True, save_json=True, merge_into_one=True)
            cfg1 = CollectionConfig(chapter_select="1,3", **common)
            ctx1 = TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("collection").run(ctx1, cfg1)
            cdir = os.path.join(tmp, "collection", "断点合集")
            files = set(os.listdir(cdir))
            expect("001_第一章 初遇.txt" in files and "003_第三章 归途.txt" in files,
                   "应保存第 1/3 章并保留原编号：{}".format(files))
            expect("002_第二章 再会.txt" not in files, "未选中的第 2 章不应下载")
            expect(ctx1.stats.get("选中章节") == 2 and ctx1.stats.get("已保存章节") == 2,
                   "选中/保存统计不对：{}".format(ctx1.stats))
            ch1 = open(os.path.join(cdir, "001_第一章 初遇.txt"), encoding="utf-8").read()
            ch3 = open(os.path.join(cdir, "003_第三章 归途.txt"), encoding="utf-8").read()
            expect("003_第三章 归途.txt" in ch1 and "002_第二章 再会.txt" not in ch1,
                   "第 1 章的下一篇应是选中的第 3 章，不能指向未下载的第 2 章")
            expect("001_第一章 初遇.txt" in ch3, "第 3 章的上一篇应是选中的第 1 章")
            merged = open(os.path.join(cdir, "断点合集 完整版.txt"), encoding="utf-8").read()
            expect("初遇" in merged and "归途" in merged and "再会" not in merged,
                   "完整版应只含本次选中的章节")
            index1 = open(os.path.join(cdir, "断点合集 目录.txt"), encoding="utf-8").read()
            expect("第二章 再会（未下载）" in index1 and "（未下载）" in index1,
                   "目录应把未下载的第 2 章标成（未下载）：{}".format(index1))
            expect("001_第一章 初遇.txt" in index1 and "003_第三章 归途.txt" in index1,
                   "目录应链接已下载章节")
            raw = json.load(open(os.path.join(cdir, "断点合集.json"), encoding="utf-8"))
            expect(len(raw) == 3, "原始 JSON 应保留合集全部章节数据")

            # 再选第 2 章：补下 002，目录/完整版汇总磁盘上已有的 1+2+3 章
            cfg2 = CollectionConfig(chapter_select="2", **common)
            ctx2 = TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("collection").run(ctx2, cfg2)
            expect(os.path.exists(os.path.join(cdir, "002_第二章 再会.txt")),
                   "第二次选择没补下第 2 章")
            index2 = open(os.path.join(cdir, "断点合集 目录.txt"), encoding="utf-8").read()
            expect("（未下载）" not in index2, "补全后目录不应再有未下载标记")
            merged2 = open(os.path.join(cdir, "断点合集 完整版.txt"), encoding="utf-8").read()
            expect("初遇" in merged2 and "再会" in merged2 and "归途" in merged2,
                   "补全后完整版应汇总磁盘上已有的全部 3 章")
            expect("第 5 章" not in merged2 and "第 2 章" in merged2,
                   "合并版章节号应使用原序号")

            # 排除章节：不填只选、只填排除 = 全部里去掉第 2 章（1、3 已存在则跳过）
            cfg3 = CollectionConfig(chapter_exclude="2", **common)
            ctx3 = TaskContext(account, NullReporter(), tmp)
            tasks_pkg.get_task("collection").run(ctx3, cfg3)
            expect(ctx3.stats.get("选中章节") == 2 and ctx3.stats.get("已存在跳过") == 2,
                   "排除章节后应只剩 1/3 两章并命中已存在跳过：{}".format(ctx3.stats))

        # 单个文件模式：带章节选择时每次按所选重建（旧文件不能把新选择跳过）
        with tempfile.TemporaryDirectory() as tmp2:
            common2 = dict(source="collection_id", collection_id="123456",
                           base_dir=tmp2, save_format="txt", img_mode="使用原链接",
                           save_layout="单个文件")
            cfg_s1 = CollectionConfig(chapter_select="1", **common2)
            ctx_s1 = TaskContext(account, NullReporter(), tmp2)
            tasks_pkg.get_task("collection").run(ctx_s1, cfg_s1)
            out_path = os.path.join(tmp2, "collection", "断点合集", "断点合集 完整版.txt")
            text1 = open(out_path, encoding="utf-8").read()
            expect("初遇" in text1 and "归途" not in text1, "单文件选择第 1 章内容不对")
            cfg_s3 = CollectionConfig(chapter_select="3", **common2)
            ctx_s3 = TaskContext(account, NullReporter(), tmp2)
            tasks_pkg.get_task("collection").run(ctx_s3, cfg_s3)
            text3 = open(out_path, encoding="utf-8").read()
            expect("归途" in text3 and "初遇" not in text3,
                   "单文件换章节选择应重建，而不是被旧文件跳过")
            expect(len([n for n in os.listdir(os.path.dirname(out_path)) if n.endswith(".txt")]) == 1,
                   "单个文件模式应只出一个正文文件")
    finally:
        collection_module.AppApi = original
    return "保留原编号 / 导航只跳选中章 / 目录标注未下载并汇总 / 合并版汇总已有章 / 单文件按选择重建"

@check("多选接口：NullReporter/CliReporter/QueueReporter 都能按标题选择")
def t_choose_reporter():
    import io
    import queue
    import threading
    from lofter.errors import TaskCancelled
    from lofter.reporter import NullReporter, CliReporter
    from gui.worker import QueueReporter

    null = NullReporter()
    null.interactive = True
    null.on("选择要下载的章节", lambda question: "1、3")
    picked = null.choose("选择要下载的章节", ["第一篇", "第二篇", "第三篇"])
    expect(picked == [0, 2], "NullReporter 多选解析不对：{}".format(picked))
    expect("第一篇" in null.text and "3. 第三篇" in null.text,
           "选择列表应把文章名打印/记录出来：{}".format(null.text))
    cancelled = NullReporter()
    cancelled.interactive = True
    cancelled.on("选择要下载的章节", lambda question: None)
    expect(cancelled.choose("选择要下载的章节", ["甲", "乙"]) is None, "取消应返回 None")

    stream = io.StringIO()
    cli = CliReporter()
    cli._stream = stream
    cli.ask = lambda question, default="": "2-3"
    picked_cli = cli.choose("选择要下载的章节", ["甲", "乙", "丙"])
    expect(picked_cli == [1, 2], "CliReporter 多选解析不对：{}".format(picked_cli))
    expect("2. 乙" in stream.getvalue() and "3. 丙" in stream.getvalue(),
           "CliReporter 应把标题列表打印出来：{}".format(stream.getvalue()))

    events = queue.Queue()
    reporter = QueueReporter(events)
    result = {}

    def ask_worker():
        result["value"] = reporter.choose("选择要下载的章节", ["A", "B"], "请勾选")

    thread = threading.Thread(target=ask_worker)
    thread.start()
    kind, payload, reply = events.get(timeout=3)
    expect(kind == "choose" and payload["options"] == ["A", "B"] and "请勾选" in payload["question"],
           "GUI 队列事件不对：{}".format(payload))
    reply.put([1])
    thread.join(timeout=3)
    expect(result.get("value") == [1], "QueueReporter 没收到 GUI 返回的选择：{}".format(result))
    return "Null 解析+标题记录 / 取消 None / CLI 列表 / GUI 队列往返"


@check("合集下载前显示文章名勾选：只下勾选章 / 取消不下载 / 关闭开关不弹")
def t_collection_pick_chapters_interactive():
    import copy
    from lofter import tasks as tasks_pkg
    from lofter.config import Account, CollectionConfig
    from lofter.errors import TaskCancelled
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as collection_module
    from lofter.tasks.base import TaskContext

    class _Api:
        def __init__(self, *args, **kwargs):
            pass

        def collection_meta(self, collection_id):
            return {"id": collection_id, "name": "选章合集", "post_count": 3,
                    "blog_id": "1", "author": "作者甲", "tags": [], "description": ""}

        def page_count(self, post_count, page_size):
            return 1

        def iter_collection_pages(self, collection_id, **kwargs):
            yield copy.deepcopy(PROBE_COLLECTION_ITEMS)

        def post_detail(self, blog_id, post_id):
            return {}

    original = collection_module.AppApi
    collection_module.AppApi = _Api
    try:
        account = Account()
        account.login_auth = "probe"
        def make_cfg(tmp, **extra):
            return CollectionConfig(source="collection_id", collection_id="123456",
                                    base_dir=tmp, save_format="txt", img_mode="使用原链接",
                                    save_index=False, save_json=False, merge_into_one=False,
                                    **extra)
        # 1) 弹窗列出 3 篇文章名，只勾 1、3（输入 1、3），确认后只下 1/3
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp)
            expect(cfg.pick_chapters is True, "默认应开启下载前选择文章")
            reporter = NullReporter()
            reporter.interactive = True
            reporter.on("选择要下载的章节", lambda question: "1、3")
            ctx = TaskContext(account, reporter, tmp)
            tasks_pkg.get_task("collection").run(ctx, cfg)
            text = reporter.text
            for title in ("第一章 初遇", "第二章 再会", "第三章 归途"):
                expect(title in text, "选择列表里缺少文章名「{}」：{}".format(title, text))
            expect("1. 第一章 初遇" in text and "2. 第二章 再会" in text,
                   "选择列表没有序号+文章名")
            cdir = os.path.join(tmp, "collection", "选章合集")
            files = set(os.listdir(cdir))
            expect("001_第一章 初遇.txt" in files and "003_第三章 归途.txt" in files,
                   "应只下载勾选的第 1/3 章：{}".format(files))
            expect("002_第二章 再会.txt" not in files, "未勾选的第 2 章不应下载")
            expect(ctx.stats.get("选中章节") == 2 and ctx.stats.get("已保存章节") == 2,
                   "交互选择后的统计不对：{}".format(ctx.stats))

        # 2) 用户取消选择 → 任务取消，不下载任何章节
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp)
            reporter = NullReporter()
            reporter.interactive = True
            reporter.on("选择要下载的章节", lambda question: None)
            ctx = TaskContext(account, reporter, tmp)
            try:
                tasks_pkg.get_task("collection").run(ctx, cfg)
            except TaskCancelled:
                pass
            else:
                raise AssertionError("取消选择章节应抛出 TaskCancelled")
            cdir = os.path.join(tmp, "collection", "选章合集")
            txts = [n for n in os.listdir(cdir) if n.endswith(".txt")] if os.path.isdir(cdir) else []
            expect(txts == [], "取消选择后不应保存任何章节：{}".format(txts))

        # 3) 关掉「下载前显示文章名让我选择」→ 不弹列表，直接全部保存
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, pick_chapters=False)
            reporter = NullReporter()
            reporter.interactive = True
            def fail_if_asked(question):
                raise AssertionError("关闭开关后不应弹选择列表")
            reporter.on("选择要下载的章节", fail_if_asked)
            ctx = TaskContext(account, reporter, tmp)
            tasks_pkg.get_task("collection").run(ctx, cfg)
            cdir = os.path.join(tmp, "collection", "选章合集")
            files = set(os.listdir(cdir))
            expect(len([n for n in files if n.endswith(".txt")]) == 3,
                   "关闭弹窗后应直接保存全部 3 章：{}".format(files))
    finally:
        collection_module.AppApi = original
    return "弹窗列出文章名+序号 / 勾选后才下载 / 取消不下载 / 开关可关闭"

@check("选择窗口鼠标语义：普通点击单选 / Ctrl 加减选 / Shift 连选 / Ctrl+Shift 追加 / 搜索过滤")
def t_choice_click_modifiers():
    from gui.app import apply_choice_click

    # 初始全选（默认状态）：普通点击 2 → 只选 2
    checked = [True] * 6
    anchor = apply_choice_click(checked, None, 2, range(6))
    expect(checked == [False, False, True, False, False, False] and anchor == 2,
           "普通点击应只选这一行：{} anchor={}".format(checked, anchor))
    # Ctrl+点击 4 → 保留 2 并加选 4；再 Ctrl+点击 2 → 取消 2
    anchor = apply_choice_click(checked, anchor, 4, range(6), ctrl=True)
    expect(checked == [False, False, True, False, True, False] and anchor == 4,
           "Ctrl+点击应切换单行且不影响其它行：{} anchor={}".format(checked, anchor))
    anchor = apply_choice_click(checked, anchor, 2, range(6), ctrl=True)
    expect(checked == [False, False, False, False, True, False] and anchor == 2,
           "Ctrl+点击已选行应取消勾选：{} anchor={}".format(checked, anchor))
    # Shift+点击 5：从锚点 2 到 5 连选（范围外清空）
    anchor = apply_choice_click(checked, anchor, 5, range(6), shift=True)
    expect(checked == [False, False, True, True, True, True] and anchor == 2,
           "Shift+点击应连选 2..5（含端点）：{} anchor={}".format(checked, anchor))
    # Shift+点击 0：锚点保持 2，选 0..2
    anchor = apply_choice_click(checked, anchor, 0, range(6), shift=True)
    expect(checked == [True, True, True, False, False, False] and anchor == 2,
           "Shift+点击反向区间应选 0..2：{} anchor={}".format(checked, anchor))
    # Ctrl+Shift+点击 4：保留已有 0..2 再追加 2..4 → 0..4
    anchor = apply_choice_click(checked, anchor, 4, range(6), shift=True, ctrl=True)
    expect(checked == [True, True, True, True, True, False] and anchor == 2,
           "Ctrl+Shift+点击应追加一段且保留范围外：{} anchor={}".format(checked, anchor))
    # 搜索过滤后 Shift 只连选可见行（隐藏的 1、3 不应被勾上）
    checked = [False] * 5
    anchor = apply_choice_click(checked, None, 0, [0, 2, 4])
    anchor = apply_choice_click(checked, anchor, 4, [0, 2, 4], shift=True)
    expect(checked == [True, False, True, False, True] and anchor == 0,
           "Shift 应只作用于搜索过滤后的可见行：{} anchor={}".format(checked, anchor))
    # 锚点被搜索过滤掉时，Shift 退化成普通点击（只选当前行）
    checked = [False] * 5
    checked[1] = True
    anchor = apply_choice_click(checked, 1, 4, [0, 2, 4], shift=True)
    expect(checked == [False, False, False, False, True] and anchor == 4,
           "锚点不可见时 Shift 应只选当前行：{} anchor={}".format(checked, anchor))
    return "普通单选 / Ctrl 加减选 / Shift 连选（含反向/过滤后）/ Ctrl+Shift 追加 / 隐藏锚点退化"

@check("文章链接反查合集 ID：control_frame 的 blogId 截到 & 前 + 使用数字 postId")
def t_resolve_collection_id_numeric_postid():
    from lofter.config import Account, CollectionConfig
    from lofter.net import extract_blog_id, extract_post_id
    from lofter.reporter import NullReporter
    from lofter.tasks import collection as cm
    from lofter.tasks.base import TaskContext

    html = ('<html><body><iframe id="control_frame" '
            'src="//www.lofter.com/control?blogId=1941667742&postId=11720780987">'
            '</iframe></body></html>')
    expect(extract_blog_id(html) == "1941667742",
           "blogId 应截到 & 前，不能带 postId：{}".format(extract_blog_id(html)))
    expect(extract_post_id(html) == "11720780987",
           "control_frame 里的数字 postId 没取到：{}".format(extract_post_id(html)))
    old_style = '<html><body><iframe id="control_frame" src="//www.lofter.com/control?blogId=12345"></iframe></body></html>'
    expect(extract_blog_id(old_style) == "12345", "不带 postId 的旧式 control_frame 应照常提取")
    expect(extract_post_id(old_style) == "", "没有 postId 参数应返回空串")
    expect(extract_post_id("<html><body></body></html>") == "", "没有 control_frame 应返回空串")

    called = {}
    class _Api:
        def post_detail(self, blog_id, post_id):
            called["args"] = (blog_id, post_id)
            return {"collectionId": 18790054, "title": "x"}

    old_get = cm.get_text
    cm.get_text = lambda *args, **kwargs: html
    try:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = TaskContext(Account(), NullReporter(), tmp)
            cfg = CollectionConfig(source="article",
                                   url="https://momo6794870.lofter.com/post/73bb7f9e_2ba9cecbb")
            cid, how = cm.resolve_collection_id(ctx, cfg, _Api())
            expect(called.get("args") == ("1941667742", "11720780987"),
                   "详情接口应收到数字 blogId + 数字 postId：{}".format(called))
            expect(cid == "18790054" and "详情" in how,
                   "应从详情接口反查到合集 18790054：{} {}".format(cid, how))
    finally:
        cm.get_text = old_get
    return "blogId=1941667742（截断 &postId）/ postId=11720780987 / 反查到合集 18790054"

# ====================================================================== main
def main() -> int:
    parser = argparse.ArgumentParser(description="lofterSpider 离线冒烟测试")
    parser.add_argument("--no-gui", action="store_true",
                        help="跳过 GUI 用例（无显示环境时用）")
    parser.parse_args()

    # 用例已由装饰器执行完毕（见文件中的定义顺序）
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = len(RESULTS) - passed

    width = max(len(name) for name, _, _ in RESULTS) + 2
    print("\n" + "=" * (width + 58))
    print("lofterSpider 冒烟测试（离线，无需登录）")
    print("Python {} @ {}".format(sys.version.split()[0], sys.executable))
    print("=" * (width + 58))
    for name, ok, detail in RESULTS:
        print("{} {:<{w}} {}".format("✓" if ok else "✗", name, detail, w=width))
    print("-" * (width + 58))
    print("通过 {}/{}，失败 {}".format(passed, len(RESULTS), failed))
    print("=" * (width + 58) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
