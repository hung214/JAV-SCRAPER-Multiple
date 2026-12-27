import json
import os
import time

import pytest

from gui import task_status as TS
from gui.task_persister import save_tasks_backup, load_tasks_backup
from helpers.duplicate_detector import build_organized_code_index
from helpers.template_helper import format_target_path
from lib import detail_cache
from lib.nfo_generator import generate_nfo
from lib.rate_limiter import RateLimiter


# ---------- task_status ----------

def test_status_predicates():
    assert TS.is_running(TS.ORGANIZING)
    assert TS.is_running("正在跨盘复制影片... 45%")  # 旧版备份兼容
    assert TS.is_failed(TS.failed("网络超时"))
    assert TS.is_failed("整理异常: xxx")             # 旧版自由文本兼容
    assert TS.is_success(TS.ORGANIZED)
    assert not TS.is_failed(TS.SCRAPED)
    assert TS.CANCELLED in TS.PENDING_STATES


def test_display_text_prefix_only_in_display_layer():
    assert TS.display_text(TS.ORGANIZED).startswith("✅")
    assert TS.display_text(TS.failed("x")).startswith("❌")
    assert TS.display_text(TS.WAITING) == TS.WAITING


# ---------- task_persister ----------

def test_backup_roundtrip_and_bak_fallback(tmp_path):
    p = str(tmp_path / "tasks.json")
    tasks = {"__virtual__:ABC-1": {"code": "ABC-1", "row": 0, "status": TS.WAITING,
                                   "detail": None, "extra_files": []}}
    save_tasks_backup(tasks, p)
    assert load_tasks_backup(p) == tasks
    save_tasks_backup(tasks, p)          # 产生 .bak
    with open(p, "w") as f:
        f.write("{corrupt")               # 损坏主文件
    assert load_tasks_backup(p) == tasks  # 从 .bak 回退


# ---------- detail_cache ----------

def test_detail_cache_ttl(monkeypatch, tmp_path):
    monkeypatch.setattr(detail_cache, "CACHE_DIR", tmp_path)
    detail_cache.put("javdb", "ABC-123", {"title": "t"})
    assert detail_cache.get("javdb", "ABC-123") == {"title": "t"}
    p = detail_cache._cache_path("javdb", "ABC-123")
    expired = time.time() - detail_cache.TTL_SECONDS - 10
    os.utime(p, (expired, expired))
    assert detail_cache.get("javdb", "ABC-123") is None


def test_detail_cache_ignores_legacy_titles(monkeypatch, tmp_path):
    monkeypatch.setattr(detail_cache, "CACHE_DIR", tmp_path)
    legacy = tmp_path / "javdb_ADN-813.json"
    legacy.write_text(json.dumps({"title": "误取的推荐标题"}), encoding="utf-8")
    assert detail_cache.get("javdb", "ADN-813") is None
    detail_cache.put("javdb", "ADN-813", {"title": "详情主标题"})
    assert detail_cache.get("javdb", "ADN-813") == {"title": "详情主标题"}
    assert legacy.exists()  # 只隔离旧缓存，不删除用户数据。


# ---------- rate_limiter ----------

def test_rate_limiter_spacing():
    lim = RateLimiter(0.05)
    t0 = time.monotonic()
    for _ in range(3):
        lim.acquire()
    assert time.monotonic() - t0 >= 0.09  # 3 次请求至少跨 2 个间隔


# ---------- duplicate_detector ----------

def test_organized_index_two_level(tmp_path):
    (tmp_path / "[ABC-001] 扁平归档").mkdir()
    actor = tmp_path / "演员A"
    actor.mkdir()
    (actor / "[DEF-002] 二级归档").mkdir()
    (actor / "not_a_code_dir").mkdir()
    (tmp_path / "loose_file.txt").write_text("x")

    index = build_organized_code_index(str(tmp_path))
    assert index["ABC-001"].endswith("[ABC-001] 扁平归档")
    assert index["DEF-002"].endswith("[DEF-002] 二级归档")
    assert len(index) == 2


# ---------- template_helper ----------

def test_format_target_path_basic(tmp_path):
    detail = {"actors": ["七沢みあ"], "title": "标题:含非法/字符", "date": "2023-05-12"}
    path = format_target_path("{actor}/{[code]} {title}", str(tmp_path), "MIDA-583", detail)
    assert path.startswith(str(tmp_path))
    assert "七沢みあ" in path
    assert "[MIDA-583]" in path
    assert ":" not in os.path.basename(path)
    assert ".." not in path


def test_format_target_path_traversal_blocked(tmp_path):
    detail = {"actors": ["../../evil"], "title": "t", "date": ""}
    path = format_target_path("{actor}/{code}", str(tmp_path), "ABC-1", detail)
    assert path.startswith(str(tmp_path))


# ---------- template_helper: 演员人数分类 ----------

def test_classify_actor_count():
    from helpers.template_helper import classify_actor_count
    assert classify_actor_count(0) == "0人(女優不詳)"
    assert classify_actor_count(-1) == "0人(女優不詳)"
    assert classify_actor_count(1) == "1人"
    assert classify_actor_count(2) == "2人"
    assert classify_actor_count(3) == "3人"
    assert classify_actor_count(10) == "10人"


def test_format_target_path_actor_count_folders(tmp_path):
    detail1 = {"actors": ["七沢みあ"], "title": "T", "date": ""}
    p1 = format_target_path("{actor_class}/{actor_count}/{code}", str(tmp_path), "ABC-1", detail1)
    assert os.path.relpath(p1, str(tmp_path)).split(os.sep) == ["1人", "1", "ABC-1"]

    detail2 = {"actors": ["A", "B"], "title": "T", "date": ""}
    p2 = format_target_path("{actor_class}/{actor_count}", str(tmp_path), "ABC-1", detail2)
    assert os.path.relpath(p2, str(tmp_path)).split(os.sep) == ["2人", "2"]

    detail3 = {"actors": ["A", "B", "C"], "title": "T", "date": ""}
    p3 = format_target_path("{actor_class}", str(tmp_path), "ABC-1", detail3)
    assert os.path.basename(p3) == "3人"


def test_format_target_path_actor_class_unknown_without_actors(tmp_path):
    detail = {"actors": [], "title": "T", "date": ""}
    path = format_target_path("{actor_class}/{actors}/{actor_count}", str(tmp_path), "ABC-1", detail)
    parts = os.path.relpath(path, str(tmp_path)).split(os.sep)
    assert parts == ["0人(女優不詳)", "未知演员", "0"]


def test_format_target_path_all_actors_joined(tmp_path):
    detail = {"actors": ["三上悠亚", " 明里紬 ", ""], "title": "T", "date": ""}
    path = format_target_path("{actors}/{code}", str(tmp_path), "ABC-1", detail)
    parts = os.path.relpath(path, str(tmp_path)).split(os.sep)
    # 空名字段剔除、首尾空白清理，多人作品完整显示全体演员
    assert parts[0] == "三上悠亚 明里紬"


def test_format_target_path_long_keys_not_shadowed_by_actor(tmp_path):
    # actor_count / actor_class / actors 不能被更短的 actor 键误替换
    detail = {"actors": ["A", "B"], "title": "T", "date": ""}
    path = format_target_path("{actor_count}號/{actor_class}/{actors}", str(tmp_path), "ABC-1", detail)
    parts = os.path.relpath(path, str(tmp_path)).split(os.sep)
    assert parts == ["2號", "2人", "A B"]


def test_format_target_path_default_template_classifies_by_count(tmp_path):
    from helpers.template_helper import DEFAULT_RENAME_TEMPLATE, LEGACY_DEFAULT_RENAME_TEMPLATES
    assert DEFAULT_RENAME_TEMPLATE.startswith("{actor_class}/{actors}/")
    assert "{actor}/{[code]} {title}" in LEGACY_DEFAULT_RENAME_TEMPLATES

    detail = {"actors": ["A", "B"], "title": "T", "date": ""}
    path = format_target_path("", str(tmp_path), "ABC-1", detail)
    parts = os.path.relpath(path, str(tmp_path)).split(os.sep)
    assert parts[0] == "2人"
    # 第二层显示全体演员（空格分隔），而非只有第一位
    assert parts[1] == "A B"


# ---------- template_helper: 文件名套用模板 ----------

def test_format_file_name_uses_last_template_level():
    from helpers.template_helper import format_file_name
    detail = {"actors": ["A", "B"], "title": "标/题:x", "date": ""}
    name = format_file_name("{actor_class}/{actor}/{[code]} {title}", "ABC-1", detail)
    assert name == "[ABC-1] 标 题 x"


def test_format_file_name_cleanup_and_fallback():
    from helpers.template_helper import format_file_name
    # 空模板退化为默认模板的最后一级
    assert format_file_name("", "ABC-1", {"actors": ["A"], "title": "T"}) == "[ABC-1] T"
    # 字面量模板取最后一级
    assert format_file_name("收藏/{code}", "ABC-1", {"title": "T"}) == "ABC-1"
    # 超长标题截断到 80 字符
    assert len(format_file_name("{title}", "ABC-1", {"title": "x" * 200})) <= 80


# ---------- template_helper/nfo: 标题番号前缀去重 ----------

def test_format_target_path_title_code_prefix_dedup(tmp_path):
    # 标题自带番号前缀且模板另有 {code} 占位符时，去掉标题中的重复番号
    detail = {"actors": ["A"], "title": "MIRD-261 人妻の浮気", "date": ""}
    path = format_target_path("{[code]} {title}", str(tmp_path), "MIRD-261", detail)
    assert os.path.basename(path) == "[MIRD-261] 人妻の浮気"

    # 模板未使用番号占位符时保留标题原样（番号仅经由标题呈现）
    path2 = format_target_path("{title}", str(tmp_path), "MIRD-261", detail)
    assert os.path.basename(path2) == "MIRD-261 人妻の浮気"

    # 大小写不敏感；不误伤仅前缀相同的长番号
    detail3 = {"actors": ["A"], "title": "mird-2610 别部影片", "date": ""}
    path3 = format_target_path("{[code]} {title}", str(tmp_path), "MIRD-261", detail3)
    assert os.path.basename(path3) == "[MIRD-261] mird-2610 别部影片"


def test_nfo_title_code_prefix_dedup(tmp_path):
    from lib.nfo_generator import generate_nfo
    out = str(tmp_path / "t3.nfo")
    generate_nfo({"code": "MIRD-261", "title": "MIRD-261 人妻の浮気", "date": "",
                  "studio": "", "tags": [], "actors": [], "plot": ""}, out)
    content = open(out, encoding="utf-8").read()
    assert "<title>[MIRD-261] 人妻の浮気</title>" in content
    assert "<originaltitle>MIRD-261 人妻の浮気</originaltitle>" in content


# ---------- jable_helper: 标签合并 ----------

def test_merge_tags_dedup_and_order():
    from lib.jable_helper import merge_tags
    # 保留既有顺序、附加新标签、去重、剔除空值
    assert merge_tags(["單體作品", "中出"], ["中出", "白虎", "", "熟女"]) == \
        ["單體作品", "中出", "白虎", "熟女"]
    # 空输入安全
    assert merge_tags([], ["中出"]) == ["中出"]
    assert merge_tags(None, None) == []


# ---------- scrape_worker: DMM 封面候选 ----------

def test_build_dmm_cover_candidates():
    from gui.scrape_worker import build_dmm_cover_candidates
    cands = build_dmm_cover_candidates("SDNM-523")
    assert "https://pics.dmm.co.jp/digital/video/sdnm00523/sdnm00523pl.jpg" in cands
    assert "https://pics.dmm.co.jp/digital/video/1sdnm00523/1sdnm00523pl.jpg" in cands
    assert "https://pics.dmm.co.jp/digital/video/h_086sdnm00523/h_086sdnm00523pl.jpg" in cands
    assert "https://pics.dmm.co.jp/mono/movie/sdnm00523/sdnm00523pl.jpg" in cands
    # 无前缀 ID 排最前（kawd00898 这类旧片只有无前缀 ID）
    assert cands[0] == "https://pics.dmm.co.jp/digital/video/sdnm00523/sdnm00523pl.jpg"
    # 非标准番号不给候选
    assert build_dmm_cover_candidates("") == []
    assert build_dmm_cover_candidates("FC2-PPV-1234567") == []


# ---------- scrape_worker: DMM 占位图识别（ABF-242 海报错图教训） ----------

_DMM_FAKE_PLACEHOLDER = b"DMM-NO-IMAGE-PLACEHOLDER"


class _FakeResp:
    def __init__(self, content, status_code=200, content_type="image/jpeg"):
        self.content = content
        self.status_code = status_code
        self.headers = {"content-type": content_type}


def _landscape_jpeg_bytes() -> bytes:
    from io import BytesIO
    from PIL import Image
    buf = BytesIO()
    Image.new("RGB", (840, 566)).save(buf, "JPEG")
    return buf.getvalue()


def _portrait_jpeg_bytes() -> bytes:
    from io import BytesIO
    from PIL import Image
    buf = BytesIO()
    Image.new("RGB", (590, 800)).save(buf, "JPEG")
    return buf.getvalue()


def test_is_dmm_placeholder_by_digest(monkeypatch):
    import hashlib
    import gui.scrape_worker as sw
    monkeypatch.setattr(sw, "_DMM_PLACEHOLDER_SHA256",
                        hashlib.sha256(_DMM_FAKE_PLACEHOLDER).hexdigest())
    assert sw._is_dmm_placeholder(_DMM_FAKE_PLACEHOLDER)
    # 与摘要不符但等于现场取回的占位图（缓存预置，不出网）也识别为占位图
    monkeypatch.setattr(sw, "_DMM_PLACEHOLDER_SHA256", "0" * 64)
    monkeypatch.setitem(sw._dmm_placeholder_cache, "{}", _DMM_FAKE_PLACEHOLDER)
    assert sw._is_dmm_placeholder(_DMM_FAKE_PLACEHOLDER)
    assert not sw._is_dmm_placeholder(b"real poster bytes")


def test_fix_landscape_cover_keeps_cover_when_dmm_placeholder_only(monkeypatch):
    """横式 JAVDB 封面 + DMM 全是占位图 → 保留原封面（ABF-242 情境）。"""
    import gui.scrape_worker as sw
    detail = {"cover_url": "https://c0.jdbstatic.com/covers/0e/0edm90.jpg"}
    requested = []

    def fake_get(url, **kwargs):
        requested.append(url)
        if "jdbstatic.com" in url:
            return _FakeResp(_landscape_jpeg_bytes())
        return _FakeResp(_DMM_FAKE_PLACEHOLDER)

    monkeypatch.setattr(sw.requests, "get", fake_get)
    monkeypatch.setitem(sw._dmm_placeholder_cache, "{}", _DMM_FAKE_PLACEHOLDER)
    assert sw.fix_landscape_cover(detail, "ABF-242") is False
    assert detail["cover_url"] == "https://c0.jdbstatic.com/covers/0e/0edm90.jpg"
    assert any("pics.dmm.co.jp" in u for u in requested)  # 确实尝试过 DMM 候选


def test_fix_landscape_cover_replaces_with_real_dmm_poster(monkeypatch):
    """横式 JAVDB 封面 + DMM 有真海报 → 正常替换。"""
    import gui.scrape_worker as sw
    detail = {"cover_url": "https://c0.jdbstatic.com/covers/xx/XxYyZz.jpg"}

    def fake_get(url, **kwargs):
        if "jdbstatic.com" in url:
            return _FakeResp(_landscape_jpeg_bytes())
        return _FakeResp(_portrait_jpeg_bytes())  # 真 DMM 海报（直式）

    monkeypatch.setattr(sw.requests, "get", fake_get)
    monkeypatch.setitem(sw._dmm_placeholder_cache, "{}", _DMM_FAKE_PLACEHOLDER)
    assert sw.fix_landscape_cover(detail, "SDNM-523") is True
    assert detail["cover_url"].startswith("https://pics.dmm.co.jp/digital/video/")


def test_fix_landscape_cover_skips_dmm_for_portrait_cover(monkeypatch):
    """直式封面可信，不请求 DMM。"""
    import gui.scrape_worker as sw
    detail = {"cover_url": "https://c0.jdbstatic.com/covers/xx/XxYyZz.jpg"}
    requested = []

    def fake_get(url, **kwargs):
        requested.append(url)
        return _FakeResp(_portrait_jpeg_bytes())

    monkeypatch.setattr(sw.requests, "get", fake_get)
    assert sw.fix_landscape_cover(detail, "SDNM-523") is False
    assert detail["cover_url"] == "https://c0.jdbstatic.com/covers/xx/XxYyZz.jpg"
    assert all("pics.dmm.co.jp" not in u for u in requested)


def test_upgrade_samples_cover_from_stale_cache(monkeypatch):
    """舊快取的 /samples/ 劇照封面 → 自動升級成 /covers/ 真封面（ABF-242 情境）。

    升級後仍是橫式時會再試 DMM（本測試 DMM 全 404），但已升級成功即回 True。
    """
    import gui.scrape_worker as sw
    detail = {"cover_url": "https://c0.jdbstatic.com/samples/0e/0edm90_l_0.jpg"}
    requested = []

    def fake_get(url, **kwargs):
        requested.append(url)
        if "/covers/" in url:
            return _FakeResp(_landscape_jpeg_bytes())
        return _FakeResp(b"", status_code=404, content_type="text/html")

    monkeypatch.setattr(sw.requests, "get", fake_get)
    assert sw.fix_landscape_cover(detail, "ABF-242") is True
    assert detail["cover_url"] == "https://c0.jdbstatic.com/covers/0e/0edm90.jpg"
    assert requested[0] == "https://c0.jdbstatic.com/covers/0e/0edm90.jpg"


def test_fix_landscape_cover_skips_landscape_dmm_candidate(monkeypatch):
    """橫式 JAVDB 封面 + DMM 候选也是橫式（書衣攤開照）→ 保留原封面。

    海報一律優先直式；DMM 橫式圖不是海報，绝不能拿來替换。
    """
    import gui.scrape_worker as sw
    detail = {"cover_url": "https://c0.jdbstatic.com/covers/xx/XxYyZz.jpg"}

    def fake_get(url, **kwargs):
        return _FakeResp(_landscape_jpeg_bytes())

    monkeypatch.setattr(sw.requests, "get", fake_get)
    assert sw.fix_landscape_cover(detail, "KAWD-898") is False
    assert detail["cover_url"] == "https://c0.jdbstatic.com/covers/xx/XxYyZz.jpg"


def test_fix_landscape_cover_samples_upgrade_still_tries_dmm(monkeypatch):
    """samples 升級後仍是橫式 → 繼續嘗試 DMM 直式海報。"""
    import gui.scrape_worker as sw
    detail = {"cover_url": "https://c0.jdbstatic.com/samples/0e/0edm90_l_0.jpg"}

    def fake_get(url, **kwargs):
        if "jdbstatic.com" in url:
            return _FakeResp(_landscape_jpeg_bytes())
        return _FakeResp(_portrait_jpeg_bytes())  # DMM 直式真海报

    monkeypatch.setattr(sw.requests, "get", fake_get)
    monkeypatch.setitem(sw._dmm_placeholder_cache, "{}", _DMM_FAKE_PLACEHOLDER)
    assert sw.fix_landscape_cover(detail, "KAWD-898") is True
    assert detail["cover_url"].startswith("https://pics.dmm.co.jp/digital/video/")


def test_fix_landscape_cover_rejects_tiny_dmm_candidate(monkeypatch):
    """DMM mono 路徑的 90×122 縮略佔位圖不得當海報（直式判定曾會誤收）。"""
    import gui.scrape_worker as sw
    from io import BytesIO
    from PIL import Image
    detail = {"cover_url": "https://c0.jdbstatic.com/covers/xx/XxYyZz.jpg"}

    def fake_get(url, **kwargs):
        if "jdbstatic.com" in url:
            return _FakeResp(_landscape_jpeg_bytes())
        buf = BytesIO()
        Image.new("RGB", (90, 122)).save(buf, "JPEG")
        return _FakeResp(buf.getvalue())

    monkeypatch.setattr(sw.requests, "get", fake_get)
    monkeypatch.setitem(sw._dmm_placeholder_cache, "{}", _DMM_FAKE_PLACEHOLDER)
    assert sw.fix_landscape_cover(detail, "KAWD-898") is False
    assert detail["cover_url"].startswith("https://c0.jdbstatic.com/")


# ---------- scrape_worker: 橫式書衣攤開圖裁正面海報 ----------

def _spread_jpeg_bytes() -> bytes:
    """800×538 摊开图：左半＝背面（杂讯灰），右半＝正面（渐层，同 ps 内容）。"""
    from io import BytesIO
    from PIL import Image
    ps = Image.new("RGB", (147, 200))
    for y in range(200):
        for x in range(0, 147, 10):
            ps.putpixel((x, y), (200 - y, 50 + x, 100))
    spread = Image.new("RGB", (800, 538), (30, 30, 30))
    for y in range(538):
        for x in range(0, 400, 7):
            spread.putpixel((x, y), (17 + (x % 23), 5, 9 + (y % 11)))  # 背面杂讯
    spread.paste(ps.resize((400, 538)), (400, 0))
    buf = BytesIO()
    spread.save(buf, "JPEG", quality=95)
    return buf.getvalue()


def test_build_portrait_poster_crops_right_half(monkeypatch):
    """正面固定在右半：裁幾何右側窗口（800×538 → 380×538），全程不出網。"""
    import gui.scrape_worker as sw
    from io import BytesIO
    from PIL import Image

    def forbidden_get(url, **kwargs):
        raise AssertionError("crop 不应发出任何网络请求: " + url)

    monkeypatch.setattr(sw.requests, "get", forbidden_get)
    out = sw.build_portrait_poster_from_landscape(_spread_jpeg_bytes(), "KAWD-898")
    assert out is not None
    im = Image.open(BytesIO(out))
    assert (im.width, im.height) == (380, 538)
    # 内容应贴近右半（正面）而非左半
    spread = Image.open(BytesIO(_spread_jpeg_bytes()))

    def gm(a, b):
        pa = list(a.convert("L").resize((24, 32)).getdata())
        pb = list(b.convert("L").resize((24, 32)).getdata())
        return sum((x - y) ** 2 for x, y in zip(pa, pb)) / len(pa)

    assert gm(im, spread.crop((420, 0, 800, 538))) < gm(im, spread.crop((0, 0, 380, 538)))


def test_build_portrait_poster_rejects_portrait_input():
    """直式輸入不裁（交由呼叫端判定，此處僅防禦）。"""
    import gui.scrape_worker as sw
    assert sw.build_portrait_poster_from_landscape(_portrait_jpeg_bytes(), "KAWD-898") is None


def test_upgrade_samples_cover_404_falls_back_to_dmm(monkeypatch):
    """/covers/ 不存在時回退原行為：橫式劇照封面嘗試 DMM。"""
    import gui.scrape_worker as sw
    detail = {"cover_url": "https://c0.jdbstatic.com/samples/0e/0edm90_l_0.jpg"}
    requested = []

    def fake_get(url, **kwargs):
        requested.append(url)
        if "/covers/" in url:
            return _FakeResp(b"", status_code=404, content_type="text/html")
        if "jdbstatic.com" in url:
            return _FakeResp(_landscape_jpeg_bytes())  # 劇照本身存在
        return _FakeResp(_DMM_FAKE_PLACEHOLDER)  # DMM 佔位圖

    monkeypatch.setattr(sw.requests, "get", fake_get)
    monkeypatch.setitem(sw._dmm_placeholder_cache, "{}", _DMM_FAKE_PLACEHOLDER)
    assert sw.fix_landscape_cover(detail, "ABF-242") is False
    assert detail["cover_url"] == "https://c0.jdbstatic.com/samples/0e/0edm90_l_0.jpg"
    assert any("pics.dmm.co.jp" in u for u in requested)


# ---------- controller: Cookie 欄位解析（純值曾存成 {} 導致「重啟後沒保存」） ----------

def test_cookie_text_to_dict_formats():
    from gui.controller import Controller
    parse = Controller._cookie_text_to_dict
    # 整串 k=v
    d = parse("_jdb_session=abc123; over18=1; locale=zh")
    assert d == {"_jdb_session": "abc123", "over18": "1", "locale": "zh"}
    # 純值（貼 _jdb_session 的值，沒有 =）→ 兜底為 _jdb_session
    assert parse("0a1b2c3d-e4f5-6789-abcd-ef0123456789") == \
        {"_jdb_session": "0a1b2c3d-e4f5-6789-abcd-ef0123456789"}
    # 空字串 → 空 dict（欄位清空 = 清除 cookie）
    assert parse("") == {}
    assert parse(None) == {}


# ---------- nfo_generator ----------

def test_nfo_fields(tmp_path):
    out = str(tmp_path / "t.nfo")
    generate_nfo({
        "code": "ABC-123", "title": "T", "date": "2026-01-01",
        "studio": "片商S", "series": "系列X",
        "tags": [f"t{i}" for i in range(8)], "actors": ["n"], "plot": "p",
        "rating": "8.9", "trailer": "https://cdn.example.com/p.mp4",
        "javdb_id": "YwG8Ve",
    }, out)
    content = open(out, encoding="utf-8").read()
    assert "<studio>片商S</studio>" in content
    assert "<name>系列X</name>" in content        # series 进 <set>，不进 studio
    assert "系列X</studio>" not in content
    assert "<plot>p</plot>" in content
    assert "<rating>8.9</rating>" in content
    assert "<trailer>https://cdn.example.com/p.mp4</trailer>" in content
    assert '<uniqueid type="javdb">YwG8Ve</uniqueid>' in content
    assert "<year>2026</year>" in content
    assert content.count("<genre>") == 5          # genre 封顶 5 个
    assert content.count("<tag>") == 8            # tag 保留全量
    assert "fanart.jpg" in content


def test_nfo_optional_fields_absent(tmp_path):
    out = str(tmp_path / "t2.nfo")
    generate_nfo({"code": "ABC-1", "title": "T", "date": "", "studio": "",
                  "tags": [], "actors": [], "plot": ""}, out)
    content = open(out, encoding="utf-8").read()
    assert "<rating>" not in content
    assert "<trailer>" not in content
    assert "<year>" not in content
    assert 'type="javdb"' not in content


# ---------- undo_journal ----------

def test_undo_journal_roundtrip(monkeypatch, tmp_path):
    from lib import undo_journal
    monkeypatch.setattr(undo_journal, "JOURNAL_DIR", tmp_path)
    record = {"code": "ABC-123", "target_folder": "/x/y",
              "moves": [["/a/v.mp4", "/x/y/ABC-123.mp4"]]}
    undo_journal.save("ABC-123", record)
    loaded = undo_journal.load("ABC-123")
    assert loaded["moves"] == record["moves"]
    assert "saved_at" in loaded
    undo_journal.delete("ABC-123")
    assert undo_journal.load("ABC-123") is None


# ---------- subtitle move pairs ----------

def test_subtitle_move_returns_pairs(tmp_path):
    from helpers.subtitle_helper import find_matching_subtitles, move_and_rename_subtitles
    src_dir = tmp_path / "src"; src_dir.mkdir()
    dst_dir = tmp_path / "dst"; dst_dir.mkdir()
    video = src_dir / "ABC-123.mp4"; video.write_bytes(b"v")
    sub = src_dir / "ABC-123.zh-CN.srt"; sub.write_text("s")
    subs = find_matching_subtitles(str(video))
    assert subs == [str(sub)]
    moved = move_and_rename_subtitles(str(video), str(dst_dir / "ABC-123.mp4"), subs)
    assert moved == [(str(sub), str(dst_dir / "ABC-123.zh-CN.srt"))]
    assert (dst_dir / "ABC-123.zh-CN.srt").exists()


def test_clean_path_component_windows_rules():
    from helpers.template_helper import clean_path_component
    # Windows 非法字符与结尾点/空格
    assert clean_path_component('a:b*c?d"e<f>g|h') == "a b c d e f g h"
    assert clean_path_component("Mr. Nice...") == "Mr. Nice"
    assert clean_path_component("  trailing space  ") == "trailing space"
    # 保留设备名（含带扩展名形式）
    assert clean_path_component("CON") == "_CON"
    assert clean_path_component("com1.txt") == "_com1.txt"
    assert clean_path_component("CONSOLE") == "CONSOLE"
    # 控制字符
    assert clean_path_component("a\x00b\x1fc") == "a b c"


def test_format_target_path_template_literal_cleaned(tmp_path):
    detail = {"actors": ["A"], "title": "T", "date": ""}
    path = format_target_path("收藏./{code}", str(tmp_path), "ABC-1", detail)
    parts = os.path.relpath(path, str(tmp_path)).split(os.sep)
    assert parts == ["收藏", "ABC-1"]


def test_format_target_path_no_trailing_dot_after_truncate(tmp_path):
    detail = {"actors": ["A"], "title": "x" * 78 + "..", "date": ""}
    path = format_target_path("{title}", str(tmp_path), "ABC-1", detail)
    assert not os.path.basename(path).endswith(".")


# ---------- JAVDB / JAV321 登入頁防護 ----------

def test_jav321_parse_login_page_returns_none():
    """JAV321 限流/需登入時回登入頁（h3=登入），不得解析成影片資料。"""
    from lib.jav321_adapter import Jav321Adapter
    ad = Jav321Adapter()
    assert ad._parse_html("<html><body><h3>登入</h3></body></html>",
                          "https://www.jav321.com/login", "SABA-742") is None


def test_jav321_parse_real_page_still_works():
    from lib.jav321_adapter import Jav321Adapter
    ad = Jav321Adapter()
    html = ('<html><body><div class="col-md-9"><h3>影片標題 abc-123</h3>'
            "<p><b>上市日期:</b> 2024-01-01</p></div></body></html>")
    d = ad._parse_html(html, "https://www.jav321.com/video/abc00123", "ABC-123")
    assert d is not None and d["title"].startswith("影片標題")


def test_javdb_search_login_redirect_returns_none(monkeypatch):
    """JAVDB Cookie 無效時 /search 被導向 /login，應回 None 並警告而非當查無結果。"""
    from lib import AdapterFactory  # 先載 lib，javdb_api 才會註冊到 sys.modules
    import javdb_api as japi
    api = japi.JavdbAPI(domain_index=0)

    class _Resp:
        url = "https://javdb.com/login"
        status_code = 200
        text = "<html><head><title>登入 | JavDB 成人影片數據庫</title></head></html>"

    monkeypatch.setattr(api, "get", lambda path, **kw: _Resp())
    assert api.get_video_by_code("ABC-1") is None


# ---------- JABLE 演員/標籤 helper ----------

class _FakeJableResp:
    status_code = 200
    text = ('<html><head>'
            '<meta property="og:image" content="https://assets-cdn.jable.tv/contents/videos_screenshots/0/123/adn-462.jpg">'
            '</head><body>'
            '<h4 class="title">ADN-462 影片標題 奏みく</h4>'
            '<div class="tags"><a>中出</a><a>白虎</a></div>'
            "<div class=\"actors\">"
            '<a href="https://jable.tv/models/miku/"><h6>奏みく</h6></a>'
            "</div></body></html>")


class _FakeSession:
    def __init__(self, **kw):
        self.headers = {}

    def get(self, *a, **kw):
        return _FakeJableResp()


def test_fetch_jable_page_data_parses_tags_and_actors(monkeypatch):
    from lib import jable_helper
    monkeypatch.setattr(jable_helper, "CALocalSession", _FakeSession)
    monkeypatch.setattr(jable_helper, "prepare_local_ca_bundle", lambda: None)
    data = jable_helper.fetch_jable_page_data("ADN-462")
    assert data["tags"] == ["中出", "白虎"]
    assert data["actors"] == ["奏みく"]
    assert data["title"] == "影片標題 奏みく"  # 番號前綴去除，避免與 {code} 樣板重複
    assert data["cover_url"] == "https://assets-cdn.jable.tv/contents/videos_screenshots/0/123/adn-462.jpg"


def test_extract_jable_actors_real_markup():
    """jable 實測結構：名字在 span title，頭像文字只有首字；排除分類根連結。"""
    from bs4 import BeautifulSoup
    from lib.jable_helper import _extract_jable_actors
    html = ("<div>"
            '<a class="h5 text-light" href="https://jable.tv/models/">👩 按女優</a>'
            '<a class="model" href="https://jable.tv/models/f0e279c00b2a7e1aca2ef4d31d611020/">'
            '<span class="placeholder rounded-circle" title="三宮つばき">三</span></a>'
            '<a class="model" href="https://jable.tv/models/natsume-ayumi/">'
            '<span class="placeholder rounded-circle" title="夏目彩春">夏</span></a>'
            "</div>")
    assert _extract_jable_actors(BeautifulSoup(html, "lxml")) == ["三宮つばき", "夏目彩春"]


def test_extract_jable_actors_primary_selector():
    from bs4 import BeautifulSoup
    from lib.jable_helper import _extract_jable_actors
    html = ('<div class="video-info"><div class="actors">'
            '<a href="https://jable.tv/models/sannomiya-tsubaki/"><h6>三宮つばき</h6></a>'
            '<a href="https://jable.tv/models/natsume-ayumi/"><h6>夏目彩春</h6></a>'
            "</div></div>")
    assert _extract_jable_actors(BeautifulSoup(html, "lxml")) == ["三宮つばき", "夏目彩春"]


def test_extract_jable_actors_avatar_img_variant():
    """有頭像圖的晶片：名字在 <img title>（ADN-463 夏目彩春 實測結構）。"""
    from bs4 import BeautifulSoup
    from lib.jable_helper import _extract_jable_actors
    html = ('<a class="model" href="https://jable.tv/models/hara-sarasa/">'
            '<img class="avatar rounded-circle" '
            'src="https://assets-cdn.jable.tv/contents/models/38/s1_Hara Sarasa.jpg" '
            'width="24" height="24" data-toggle="tooltip" data-placement="bottom" '
            'title="夏目彩春"></a>')
    assert _extract_jable_actors(BeautifulSoup(html, "lxml")) == ["夏目彩春"]


def test_extract_jable_actors_fallback_and_filters():
    from bs4 import BeautifulSoup
    from lib.jable_helper import _extract_jable_actors
    html = ('<div>'
            '<a href="https://jable.tv/models/all/">全部</a>'
            '<a href="https://jable.tv/models/miku-kanade/">奏みく</a>'
            "</div>")
    assert _extract_jable_actors(BeautifulSoup(html, "lxml")) == ["奏みく"]


def test_merge_actors_dedup_keep_order():
    from lib.jable_helper import merge_actors
    assert merge_actors(["A", "B"], ["B", "C", " ", ""]) == ["A", "B", "C"]
    assert merge_actors(None, ["X"]) == ["X"]
    assert merge_actors(["X"], None) == ["X"]


def test_fetch_jable_page_data_empty_code():
    from lib import jable_helper
    assert jable_helper.fetch_jable_page_data("") == {}
    assert jable_helper.fetch_jable_tags("") == []


# ---------- duplicate_detector: 重複影片掃描 ----------

def test_find_duplicate_video_groups(tmp_path):
    """同番號跨資料夾/同夾 _副本 都算一組；單檔番號不回報；番號取資料夾前綴優先。"""
    from helpers.duplicate_detector import find_duplicate_video_groups
    out = tmp_path / "out"
    a = out / "演員A" / "[ABC-1] 舊"
    b = out / "演員B" / "[ABC-1] 新"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    (a / "ABC-1.mp4").write_bytes(b"x" * 10)
    (a / "ABC-1_副本.mp4").write_bytes(b"x" * 5)
    (b / "ABC-1.mkv").write_bytes(b"x" * 20)
    # 固定時間戳：B 夾較新（同刻度連續寫入 mtime 會平手，排序測試需決定性）
    os.utime(a / "ABC-1.mp4", (1000, 1000))
    os.utime(a / "ABC-1_副本.mp4", (1000, 1000))
    os.utime(b / "ABC-1.mkv", (2000, 2000))
    c = out / "[DEF-2] 單"
    c.mkdir(parents=True)
    (c / "DEF-2.mp4").write_bytes(b"x")
    d = out / "misc"  # 資料夾無前綴 → 從檔名提取番號（extract_code 需 3~5 位數字）
    d.mkdir(parents=True)
    (d / "GHI-345.mp4").write_bytes(b"x")
    (d / "GHI-345_副本.mp4").write_bytes(b"x")

    groups = find_duplicate_video_groups(str(out))
    assert set(groups) == {"ABC-1", "GHI-345"}
    assert len(groups["ABC-1"]) == 3
    # 新→舊排序：最新檔（跨資料夾合併時的主檔）在首位
    assert groups["ABC-1"][0]["folder"] == str(b)
    assert groups["GHI-345"][0]["folder"] == str(d)
    assert find_duplicate_video_groups("") == {}


# ---------- duplicate_detector: 歸檔索引（任意層級） ----------

def test_build_organized_code_index_three_levels(tmp_path):
    """三層模板 {actor_class}/{actors}/{[番號]} 也要掃得到；扁平兩層相容。"""
    from helpers.duplicate_detector import build_organized_code_index
    d1 = tmp_path / "1人" / "演員A" / "[ABC-1] x"
    d2 = tmp_path / "多人" / "演員B" / "[DEF-2] y"
    flat = tmp_path / "[GHI-3] z"
    d1.mkdir(parents=True)
    d2.mkdir(parents=True)
    flat.mkdir(parents=True)

    idx = build_organized_code_index(str(tmp_path))
    assert idx["ABC-1"] == str(d1)
    assert idx["DEF-2"] == str(d2)
    assert idx["GHI-3"] == str(flat)
    assert build_organized_code_index("") == {}


# ---------- nfo_generator: append_tags 回填 JABLE 標籤 ----------

def test_append_tags_merges_and_idempotent(tmp_path):
    """追加缺失 <tag>：與既有 tag/genre 去重、插入位置接在 tag 區、重跑冪等。"""
    import xml.etree.ElementTree as ET
    from lib.nfo_generator import generate_nfo, append_tags
    nfo = str(tmp_path / "movie.nfo")
    generate_nfo({"code": "ABC-123", "title": "測試", "tags": ["中文字幕", "單体作品", "巨乳", "NTR", "凌辱"],
                  "actors": ["某人"], "date": "2024-01-01"}, nfo)

    added = append_tags(nfo, ["巨乳", "一日十回", "潮吹"])  # 巨乳已在 genre+tag → 跳過
    assert added == 2
    root = ET.parse(nfo).getroot()
    tags = [t.text for t in root.findall("tag")]
    assert "一日十回" in tags and "潮吹" in tags
    assert tags.count("巨乳") == 1  # generate_nfo 本就寫入，append 不重複加
    # 插入位置：tag 應鄰接原有 tag 區（在 actor 之前）
    first_actor = root.find("actor")
    assert list(root).index(root.findall("tag")[-1]) < list(root).index(first_actor)
    # 冪等：再跑一次不新增
    assert append_tags(nfo, ["一日十回", "潮吹", "巨乳"]) == 0
    root2 = ET.parse(nfo).getroot()
    assert len(root2.findall("tag")) == len(tags)


def test_find_duplicate_video_groups_cd_segments(tmp_path):
    """CD1/CD2 同夾不算重複（分段獨立）；同分段多份拷貝才算；_副本 鏈不影響分段判定。"""
    from helpers.duplicate_detector import find_duplicate_video_groups
    p = tmp_path / "[IPX-858] x"
    p.mkdir()
    (p / "IPX-858-CD1.mp4").write_bytes(b"a")
    (p / "IPX-858-CD2.mp4").write_bytes(b"b")
    (p / "IPX-858-CD1_副本_副本.mp4").write_bytes(b"c")  # CD1 的第二份 → 重複
    (p / "IPX-858-CD2_副本_副本.mp4").write_bytes(b"d")  # CD2 的第二份 → 重複
    # 另一部片只有 CD1+CD2 各一份 → 不應出現
    q = tmp_path / "[OKA-1] y"
    q.mkdir()
    (q / "OKA-1-CD1.mp4").write_bytes(b"e")
    (q / "OKA-1-CD2.mp4").write_bytes(b"f")

    groups = find_duplicate_video_groups(str(tmp_path))
    assert set(groups) == {"IPX-858"}
    idents = {f["identity"] for f in groups["IPX-858"]}
    assert idents == {"CD1", "CD2"}
    assert len(groups["IPX-858"]) == 4


def test_find_duplicate_video_groups_cancel(tmp_path):
    """cancel_check 立即為真 → 回空結果。"""
    from helpers.duplicate_detector import find_duplicate_video_groups
    p = tmp_path / "[ABC-1] x"
    p.mkdir()
    (p / "ABC-1.mp4").write_bytes(b"x")
    (p / "ABC-1_副本.mp4").write_bytes(b"x")
    groups = find_duplicate_video_groups(str(tmp_path), cancel_check=lambda: True)
    assert groups == {}


def test_merge_folder_contents(tmp_path):
    """合併：次資料夾全部內容併入主夾；同名保留主夾版本；子目錄逐檔併入後清夾。"""
    from gui.controller import Controller
    primary = tmp_path / "primary"
    sec = tmp_path / "sec"
    (primary / "extrafanart").mkdir(parents=True)
    (sec / "extrafanart").mkdir(parents=True)
    (primary / "poster.jpg").write_bytes(b"p")
    (primary / "extrafanart" / "fanart1.jpg").write_bytes(b"a")
    (sec / "poster.jpg").write_bytes(b"secondary-wins-nope")  # 同名元数据 → 刪次夾冗余版本
    (sec / "extra.jpg").write_bytes(b"e")                     # 搬移
    (sec / "extrafanart" / "fanart2.jpg").write_bytes(b"b")   # 子目錄併入

    moves = Controller._move_folder_contents(str(sec), str(primary))

    assert (primary / "extra.jpg").read_bytes() == b"e"
    assert (primary / "poster.jpg").read_bytes() == b"p"  # 主夾版本未被覆蓋
    assert (primary / "extrafanart" / "fanart1.jpg").exists()
    assert (primary / "extrafanart" / "fanart2.jpg").read_bytes() == b"b"
    moved_dsts = {dst for _src, dst in moves}
    assert str(primary / "extra.jpg") in moved_dsts
    assert str(primary / "extrafanart" / "fanart2.jpg") in moved_dsts
    assert not sec.exists()  # 搬空後資料夾一併移除
