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
    assert "https://pics.dmm.co.jp/digital/video/1sdnm00523/1sdnm00523pl.jpg" in cands
    assert "https://pics.dmm.co.jp/digital/video/h_086sdnm00523/h_086sdnm00523pl.jpg" in cands
    # 非标准番号不给候选
    assert build_dmm_cover_candidates("") == []
    assert build_dmm_cover_candidates("FC2-PPV-1234567") == []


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
