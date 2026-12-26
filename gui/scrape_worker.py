import hashlib
import json
import os
import re
import shutil
import threading
import traceback
import requests
from PySide6.QtCore import QRunnable, QObject, Signal
from lib import AdapterFactory
from lib import detail_cache
from lib import undo_journal
from helpers.subtitle_helper import find_matching_subtitles, move_and_rename_subtitles
from helpers.template_helper import format_target_path, format_file_name, DEFAULT_RENAME_TEMPLATE
from lib.jable_helper import fetch_jable_page_data, merge_tags
from lib.logger import get_logger

log = get_logger(__name__)

# 线程本地适配器缓存：QThreadPool 的每个工作线程复用自己的实例
# （连接与 TLS 会话得以保持），线程之间互不共享（并发安全）。
# 切勿改回 AdapterFactory 的类级单例——多 worker 并发时会互相清除实例。
_thread_local = threading.local()


def _get_thread_adapter(platform_name: str, proxies: dict = None):
    key = f"{platform_name}:{json.dumps(proxies, sort_keys=True, default=str)}"
    cache = getattr(_thread_local, 'adapters', None)
    if cache is None:
        cache = _thread_local.adapters = {}
    if key not in cache:
        cache[key] = AdapterFactory.create_adapter(platform_name, proxies=proxies)
    return cache[key]


def build_dmm_cover_candidates(code: str) -> list:
    """由番号构造 DMM 官方封面 (pl.jpg) 候选 URL（DMM 常见 ID 规则）。

    SDNM-523 → sdnm00523 / 1sdnm00523 / h_086sdnm00523 × digital/video、
    mono/movie、digital/amateur 等路径；非标准番号（FC2 等）返回空。
    早期只试 1前缀+digital/video，漏掉 kawd00898 这类无前缀旧片 ID，
    导致 KAWD-898 等一直回退到 JAVDB 横式书衣摊开图。
    """
    m = re.match(r'^([A-Za-z]+)[-_ ]?(\d+)$', str(code or '').strip())
    if not m:
        return []
    label = m.group(1).lower()
    num = int(m.group(2))
    ids = [f"{label}{num:05d}", f"1{label}{num:05d}", f"h_086{label}{num:05d}"]
    cands = [f"https://pics.dmm.co.jp/digital/video/{i}/{i}pl.jpg" for i in ids]
    cands += [f"https://pics.dmm.co.jp/mono/movie/{i}/{i}pl.jpg" for i in ids[:2]]
    cands.append(f"https://pics.dmm.co.jp/mono/movie/adult/{ids[0]}/{ids[0]}pl.jpg")
    cands += [f"https://pics.dmm.co.jp/digital/amateur/{i}/{i}pl.jpg" for i in ids[:2]]
    return cands


# DMM 对「不存在的图片」一律回 HTTP 200 的灰色占位图（不回 404），曾导致
# DMM 查无此片的番号（如 ABF-242）把占位图当成官方海报替换掉 JAVDB 真封面。
# 已知占位图 SHA-256 先行比对；若 DMM 日后更换占位图，
# _is_dmm_placeholder 会再以假 ID 现场取回占位图逐字节比对兜底。
_DMM_PLACEHOLDER_SHA256 = "ecb1841dd147c6b7e0b092ea390a17ebee3ab0965f5e88a610965769214f5a75"
_DMM_FAKE_ID = "1zzzzzzzz"  # 永不存在的 DMM 产品 ID，用于现场取回占位图
_dmm_placeholder_cache: dict = {}


def _dmm_placeholder_bytes(proxies: dict = None):
    """取一次 DMM 查无图片时返回的占位图字节（按代理配置缓存）。"""
    key = json.dumps(proxies or {}, sort_keys=True, default=str)
    if key not in _dmm_placeholder_cache:
        url = f"https://pics.dmm.co.jp/digital/video/{_DMM_FAKE_ID}/{_DMM_FAKE_ID}pl.jpg"
        try:
            r = requests.get(url, timeout=10, proxies=proxies)
            _dmm_placeholder_cache[key] = r.content if r.status_code == 200 else None
        except Exception:
            _dmm_placeholder_cache[key] = None
    return _dmm_placeholder_cache[key]


def _is_dmm_placeholder(content: bytes, proxies: dict = None) -> bool:
    """判断 DMM 返回的图片字节是否为「查无图片」占位图。"""
    if hashlib.sha256(content).hexdigest() == _DMM_PLACEHOLDER_SHA256:
        return True
    ref = _dmm_placeholder_bytes(proxies)
    return bool(ref) and content == ref


# 舊版快取曾把第一張劇照 /samples/{dir}/{id}_l_0.jpg 當封面存檔。
# JavDB 的 URL 規則固定，同一影片的真封面就是 /covers/{dir}/{id}.jpg。
_SAMPLES_COVER_RE = re.compile(
    r'^https?://c\d+\.jdbstatic\.com/samples/'
    r'(?P<d>[0-9a-zA-Z]+)/(?P<v>[0-9a-zA-Z]+)_l_0\.jpg$'
)


def _upgrade_samples_cover(detail: dict, proxies: dict = None) -> bool:
    """把舊快取遺留的 /samples/ 劇照封面升級成 /covers/ 真封面。

    下載驗證通過才替換；covers 不存在（404 等）時保持原樣，交給後續 DMM 邏輯。
    """
    m = _SAMPLES_COVER_RE.match(str(detail.get("cover_url") or ""))
    if not m:
        return False
    upgraded = f"https://c0.jdbstatic.com/covers/{m.group('d')}/{m.group('v')}.jpg"
    try:
        from io import BytesIO
        from PIL import Image
        r = requests.get(upgraded, timeout=10, proxies=proxies)
        ct = str(r.headers.get("content-type", ""))
        if r.status_code == 200 and ct.startswith("image"):
            Image.open(BytesIO(r.content)).verify()
            detail["cover_url"] = upgraded
            return True
    except Exception:
        pass
    return False


def fix_landscape_cover(detail: dict, code: str, proxies: dict = None) -> bool:
    """海報一律優先直式（DMM 官方 pl.jpg），橫式書衣攤開圖只是退路。

    舊快取把 /samples/ 劇照當封面的，先升級成 /covers/ 真封面；
    直式封面（正常番号海报）保持不变；已指向 DMM 的不再处理；
    橫式封面則依序嘗試 DMM 候选，且只接受「直式」真海报——
    DMM 若也回橫式圖（多半同樣是書衣攤開照）或命中「查无图片」占位图
    （部分作品 DMM 查无此片，如 ABF-242）都視為無效，保留原橫式封面。
    失败静默，返回是否已替换/升级。
    """
    cover = str(detail.get("cover_url") or "")
    if not cover or "pics.dmm.co.jp" in cover:
        return False
    changed = _upgrade_samples_cover(detail, proxies)
    cover = str(detail.get("cover_url") or "")
    try:
        from io import BytesIO
        from PIL import Image
        r = requests.get(cover, timeout=10, proxies=proxies)
        img = Image.open(BytesIO(r.content))
        if img.width <= img.height:
            return changed  # 直式，可信
        for cand in build_dmm_cover_candidates(code):
            try:
                r2 = requests.get(cand, timeout=10, proxies=proxies)
                ct = str(r2.headers.get("content-type", ""))
                if r2.status_code == 200 and ct.startswith("image"):
                    if _is_dmm_placeholder(r2.content, proxies):
                        continue  # DMM 占位图不是真海报
                    img2 = Image.open(BytesIO(r2.content))
                    w, h = img2.size
                    img2.verify()
                    if h <= w:
                        continue  # DMM 也是橫式圖，不是直式海報，继续找
                    if min(w, h) < 300:
                        continue  # mono 路径的 90×122 缩略占位图不是海报
                    detail["cover_url"] = cand
                    return True
            except Exception:
                continue
    except Exception:
        return changed
    return changed


# DVD 透明殼內頁攤開版式固定：[背面 135mm | 書脊 14mm | 正面 135mm]，全寬 284mm。
# 故正面寬 = 全寬 × 135/284 ≈ 0.475（800×538 實測約 378~380×538）。
# 正面固定在右半（AMBI-166 實測：用 DMM ps.jpg 模板比對左右，兩邊 MSE 都破萬，
# 雜訊選到背面那半；用戶也確認右邊才是正面），故一律裁右半、不做任何模板判斷。
_FRONT_SIDE_FRAC = 135 / 284


def build_portrait_poster_from_landscape(spread_bytes: bytes, code: str, proxies: dict = None):
    """横式书衣摊开图裁出正面那半（固定右半），作直式海報。

    DMM 对这类番号的 pl.jpg 与 JAVDB 摊开图相同（实测 KAWD-898/SORA-611/
    NNPJ-505，800×538），并无更大直式来源，只能裁图。摊开图版式固定为
    [背面|书脊|正面]，正面在右半；边界按实体版式几何切（135/284，
    800×538 → 380×538）。曾用 DMM ps.jpg 模板比对决定左右，但 ps 常对
    不上同作品（AMBI-166 两边 MSE 都破万，噪声选到背面），已废弃。
    返回裁后 JPEG 字节；失败返回 None（保留原横式图）。
    """
    try:
        from io import BytesIO
        from PIL import Image
        spread = Image.open(BytesIO(spread_bytes)).convert("RGB")
        w, h = spread.size
        if w <= h:
            return None
        front_w = max(1, round(w * _FRONT_SIDE_FRAC))
        crop = spread.crop((w - front_w, 0, w, h))
        out = BytesIO()
        crop.save(out, "JPEG", quality=92)
        return out.getvalue()
    except Exception:
        return None

class WorkerSignals(QObject):
    started = Signal(str)           # filepath
    preview_loaded = Signal(str, dict)  # filepath, video_detail
    finished = Signal(str, str)     # filepath, status ("success" or error message)
    progress = Signal(str, str)     # filepath, current action description
    finished_worker = Signal(object) # worker object itself

class ScrapeWorker(QRunnable):
    def __init__(self, file_path: str, code: str, output_dir: str, platform: str, proxies: dict = None, 
                 only_scrape: bool = False, cached_detail: dict = None, extra_files: list = None,
                 rename_template: str = DEFAULT_RENAME_TEMPLATE, download_samples: bool = True,
                  write_subtitle_tag: bool = True, conflict_resolution: str = "overwrite",
                 force_refresh: bool = False, apply_template_to_filename: bool = False,
                 merge_jable_tags: bool = True):
        super().__init__()
        self.file_path = file_path
        self.code = code
        self.output_dir = output_dir
        self.platform = platform
        self.proxies = proxies
        self.only_scrape = only_scrape
        self.cached_detail = cached_detail
        self.extra_files = extra_files if extra_files is not None else []
        self.rename_template = rename_template
        self.download_samples = download_samples
        self.write_subtitle_tag = write_subtitle_tag
        self.conflict_resolution = conflict_resolution
        self.force_refresh = force_refresh
        self.apply_template_to_filename = apply_template_to_filename
        self.merge_jable_tags = merge_jable_tags
        self.signals = WorkerSignals()
        self.is_cancelled = False

    def _copy_file_cancellable(self, src: str, dst: str, chunk_size: int = 16 * 1024 * 1024):
        """
        分块复制，块间检查取消标记。
        被取消时删除写了一半的目标文件后返回（不删源文件）。
        """
        total = os.path.getsize(src)
        copied = 0
        try:
            with open(src, 'rb') as fsrc, open(dst, 'wb') as fdst:
                while True:
                    if self.is_cancelled:
                        break
                    chunk = fsrc.read(chunk_size)
                    if not chunk:
                        break
                    fdst.write(chunk)
                    copied += len(chunk)
                    if total > 0:
                        self.signals.progress.emit(
                            self.file_path, f"正在跨盘复制影片... {copied * 100 // total}%")
        except Exception:
            try:
                os.remove(dst)
            except OSError:
                pass
            raise
        if self.is_cancelled:
            try:
                os.remove(dst)
            except OSError:
                pass

    def run(self):
        self.signals.started.emit(self.file_path)
        try:
            try:
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return

                if not self.code:
                    self.signals.finished.emit(self.file_path, "未识别出番号，请双击补充。")
                    return

                if ".." in self.code or "/" in self.code or "\\" in self.code:
                    raise PermissionError(f"安全校验失败：检测到恶意番号或路径穿越符号 ({self.code})")

                last_error = None
                if self.cached_detail:
                    # 浅拷贝：cached_detail 与主线程共享同一对象，
                    # 工作线程直接改（如清空 magnets）会与预览渲染竞争
                    detail = dict(self.cached_detail)
                    self.signals.progress.emit(self.file_path, "使用已缓存的刮削数据...")
                else:
                    detail = None

                    # 磁盘缓存：TTL 内同番号重复刮削零网络请求。
                    # 用户明确要求重新刮削时（force_refresh）跳过缓存
                    if not self.force_refresh:
                        detail = detail_cache.get("javdb", self.code)
                        if not detail:
                            # 降级来源单独缓存：JAVDB 短暂故障不会让 JAV321 结果
                            # 长期占用 javdb 键位（曾导致空演员旧数据反复命中）
                            detail = detail_cache.get("jav321", self.code)
                        if detail:
                            self.signals.progress.emit(self.file_path, "命中本地刮削缓存...")

                    if not detail:
                        try:
                            if self.is_cancelled:
                                self.signals.finished.emit(self.file_path, "cancelled")
                                return
                            self.signals.progress.emit(self.file_path, "正在从 JAVDB 平台刮削数据...")
                            adapter = _get_thread_adapter("javdb", self.proxies)
                            detail = adapter.get_video_by_code(self.code)
                            if detail and not detail.get("actors"):
                                # 演员为空视为不完整结果：优先用 JAV321 补抓演员，
                                # JAV321 也拿不到演员时才沿用 JAVDB 结果。
                                # 未补齐前不写入 javdb 缓存，避免空演员资料被锁 7 天
                                try:
                                    if self.is_cancelled:
                                        self.signals.finished.emit(self.file_path, "cancelled")
                                        return
                                    self.signals.progress.emit(self.file_path, "JAVDB 演员为空，正在以 JAV321 补抓演员...")
                                    actor_fill = _get_thread_adapter("jav321", self.proxies).get_video_by_code(self.code)
                                    if actor_fill and actor_fill.get("actors"):
                                        detail["actors"] = actor_fill["actors"]
                                except Exception as fill_err:
                                    log.error(f"[JAV321] 演员补抓失败: {fill_err}")
                            if detail and detail.get("actors"):
                                detail_cache.put("javdb", self.code, detail)
                        except Exception as scrape_err:
                            last_error = scrape_err
                            log.error(f"[JAVDB] 刮削过程中发生网络异常: {scrape_err}")

                    # 若 JAVDB 刮削失败或返回空，降级回退至 JAV321 直连
                    if not detail:
                        try:
                            if self.is_cancelled:
                                self.signals.finished.emit(self.file_path, "cancelled")
                                return
                            self.signals.progress.emit(self.file_path, "JAVDB 刮削失败，正在降级回退至 JAV321 (直连)...")
                            adapter_fallback = _get_thread_adapter("jav321", self.proxies)
                            detail = adapter_fallback.get_video_by_code(self.code)
                            if detail:
                                # 演员为空或封面缺失通常是 JAV321 页面解析不完整，
                                # 不写入缓存以便下次重试到完整数据
                                if detail.get("actors") and detail.get("cover_url"):
                                    detail_cache.put("jav321", self.code, detail)
                                self.signals.progress.emit(self.file_path, "成功从 JAV321 平台获取到刮削数据。")
                        except Exception as fallback_err:
                            last_error = fallback_err
                            log.error(f"[JAV321] 降级刮削也失败: {fallback_err}")

                # JAVDB / JAV321 都拿不到資料（登入頁、限流、查無）時，
                # JABLE 當最後備援來源，避免把存在的影片誤判成「找不到番號」
                if not detail:
                    try:
                        if self.is_cancelled:
                            self.signals.finished.emit(self.file_path, "cancelled")
                            return
                        self.signals.progress.emit(self.file_path, "JAVDB/JAV321 查無資料，改由 JABLE 搜尋...")
                        jd = fetch_jable_page_data(self.code, proxies=self.proxies)
                        if jd and (jd.get("title") or jd.get("actors")):
                            detail = {
                                "code": self.code,
                                "title": jd.get("title") or self.code,
                                "actors": jd.get("actors") or [],
                                "tags": jd.get("tags") or [],
                                "cover_url": jd.get("cover_url") or "",
                                "magnets": [],
                                "jable_merged": True,
                            }
                            actors_txt = ", ".join(detail["actors"]) or "無"
                            self.signals.progress.emit(self.file_path, f"已由 JABLE 取得影片資訊（演員: {actors_txt}）")
                            log.info(f"[JABLE] 作為備援來源取得 {self.code} 影片資訊")
                    except Exception as jable_fb_err:
                        last_error = last_error or jable_fb_err
                        log.error(f"[JABLE] 備援搜尋失敗 {self.code}: {jable_fb_err}")

                if not detail:
                    # 区分"确实查不到"与"网络/代理异常"，否则用户无从排查
                    if last_error is not None:
                        self.signals.finished.emit(self.file_path, f"刮削失败 ({last_error})")
                    else:
                        self.signals.finished.emit(self.file_path, f"在平台中找不到番号: {self.code}")
                    return

                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return

                if not self.file_path.startswith("__virtual__:"):
                    detail["magnets"] = []

                # JAVDB 横式封面常是剧照，尝试改用 DMM 官方海报（直式封面不受影响）。
                # 演员仍为空的不完整结果不入缓存，避免空演员资料被锁 7 天
                try:
                    if fix_landscape_cover(detail, self.code, self.proxies) and detail.get("actors"):
                        detail_cache.put("javdb", self.code, detail)
                except Exception as cover_err:
                    log.debug(f"[COVER] 封面修正失败 {self.code}: {cover_err}")

                # JABLE 一次抓取：演員為空時補齊演員 + 合併動作標籤（中出/白虎 等）。
                # 頁面只抓一次；無論成敗都以 jable_merged 標記避免重複出網
                need_actors = not detail.get("actors")
                jable_data = None
                if (self.merge_jable_tags or need_actors) and not detail.get("jable_merged"):
                    try:
                        jable_data = fetch_jable_page_data(self.code, proxies=self.proxies)
                        if jable_data.get("actors") and need_actors:
                            detail["actors"] = jable_data["actors"]
                            log.info(f"[JABLE] 演員為空，已由 JABLE 補齊 {self.code}: {', '.join(jable_data['actors'])}")
                            self.signals.progress.emit(self.file_path, f"演員為空，已由 JABLE 補齊: {', '.join(jable_data['actors'])}")
                    except Exception as jable_err:
                        log.debug(f"[JABLE] 抓取失敗 {self.code}: {jable_err}")
                    detail["jable_merged"] = True
                if jable_data and self.merge_jable_tags:
                    jable_tags = jable_data.get("tags") or []
                    if jable_tags:
                        detail["tags"] = merge_tags(detail.get("tags", []), jable_tags)
                # 演員補齊後補寫緩存，避免下輪對同番號重刮
                if need_actors and detail.get("actors"):
                    try:
                        detail_cache.put("javdb", self.code, detail)
                    except Exception:
                        pass

                self.signals.preview_loaded.emit(self.file_path, detail)

                if self.only_scrape:
                    self.signals.finished.emit(self.file_path, "scrape_success")
                    return

                # 2. 根据模板计算目标文件夹绝对路径
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                self.signals.progress.emit(self.file_path, "正在生成归档路径...")
                target_folder = format_target_path(self.rename_template, self.output_dir, self.code, detail)
                
                # 安全防御（commonpath 而非 startswith，避免 /out-backup 被误判在 /out 内）
                abs_target = os.path.abspath(target_folder)
                abs_output = os.path.abspath(self.output_dir)
                if os.path.commonpath([abs_target, abs_output]) != abs_output:
                    raise PermissionError(f"安全校验失败：目标路径试图跳出根保存目录 ({abs_target})")
                    
                os.makedirs(target_folder, exist_ok=True)

                # 3. 处理字幕和重命名整理
                has_subtitle_file = False
                journal_moves = []  # [(原路径, 新路径)]，供撤销整理回放
                video_files = []
                if not self.file_path.startswith("__virtual__:"):
                    video_files = [self.file_path] + self.extra_files
                    # 过滤掉物理不存在的文件
                    video_files = [f for f in video_files if os.path.exists(f)]
                    video_files.sort() # 保证 -cd1, -cd2 顺序稳定

                if video_files:
                    if self.is_cancelled:
                        self.signals.finished.emit(self.file_path, "cancelled")
                        return
                    self.signals.progress.emit(self.file_path, "正在移动与重命名影片及外挂字幕...")
                    
                    # 开关开启时，视频文件名也套用模板的最后一级（如 "[ABC-123] 标题.mp4"）；
                    # 关闭时保持纯番号命名（如 "ABC-123.mp4"）
                    name_base = (format_file_name(self.rename_template, self.code, detail)
                                 if self.apply_template_to_filename else self.code)

                    for idx, v_path in enumerate(video_files):
                        if self.is_cancelled:
                            self.signals.finished.emit(self.file_path, "cancelled")
                            return
                        ext = os.path.splitext(v_path)[1]
                        
                        # 查找外挂字幕
                        subs = find_matching_subtitles(v_path)
                        if subs:
                            has_subtitle_file = True
                            
                        # 智能多 CD 命名规则
                        cd_suffix = ""
                        # 只匹配文件名"末尾"的分段标记，避免 file_backup.mp4 里的 _b 误判
                        base_no_ext = os.path.splitext(os.path.basename(v_path))[0].lower()
                        cd_match = re.search(r'[-_](cd\d+|[ab])$', base_no_ext)
                        if cd_match:
                            cd_suffix = f"-{cd_match.group(1).upper()}"
                        # 如果没有分段标记但确实有多个视频，按索引分段
                        if not cd_suffix and len(video_files) > 1:
                            cd_suffix = f"-CD{idx+1}"
                            
                        target_video_name = f"{name_base}{cd_suffix}{ext}"
                        target_video_path = os.path.join(target_folder, target_video_name)
                        
                        # 冲突检验与解决
                        if os.path.exists(target_video_path):
                            if self.conflict_resolution == "skip":
                                continue
                            elif self.conflict_resolution == "only_meta":
                                pass # 不移动视频，继续往下做元数据写入
                            elif self.conflict_resolution == "keep_both":
                                # 附带副本后缀，探测到不存在的名字为止，避免覆盖旧副本
                                copy_idx = 1
                                while True:
                                    copy_tag = "_副本" if copy_idx == 1 else f"_副本{copy_idx}"
                                    target_video_name = f"{name_base}{cd_suffix}{copy_tag}{ext}"
                                    target_video_path = os.path.join(target_folder, target_video_name)
                                    if not os.path.exists(target_video_path):
                                        break
                                    copy_idx += 1
                            elif self.conflict_resolution == "overwrite":
                                try:
                                    os.remove(target_video_path)
                                except Exception:
                                    pass

                        # 执行物理移动或拷贝
                        if self.conflict_resolution != "only_meta" and os.path.abspath(v_path) != os.path.abspath(target_video_path):
                            try:
                                os.rename(v_path, target_video_path)
                            except Exception:
                                try:
                                    # 跨盘降级为分块复制：几十 GB 的文件期间可响应取消
                                    self._copy_file_cancellable(v_path, target_video_path)
                                    if self.is_cancelled:
                                        self.signals.finished.emit(self.file_path, "cancelled")
                                        return
                                    os.remove(v_path)
                                except Exception as move_err:
                                    raise OSError(move_err.errno if hasattr(move_err, 'errno') else 1, f"移动视频失败: {move_err}")
                            journal_moves.append((v_path, target_video_path))

                        # 同步移动外挂字幕
                        if subs:
                            journal_moves.extend(
                                move_and_rename_subtitles(v_path, target_video_path, subs))

                # 4. 写入元数据 NFO
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                self.signals.progress.emit(self.file_path, "正在生成元数据 NFO...")
                nfo_path = os.path.join(target_folder, f"{self.code}.nfo")
                
                abs_nfo = os.path.abspath(nfo_path)
                if os.path.commonpath([abs_nfo, abs_output]) != abs_output:
                    raise PermissionError(f"安全校验失败：NFO 写路径试图跳出根保存目录 ({abs_nfo})")
                
                # 是否判定为中文字幕。
                # 注意不能用 self.code.endswith("C")：code_extractor 在提取时
                # 已剥掉 -C/-CH 后缀，只能回看原始文件名。
                orig_name = os.path.basename(self.file_path)
                has_c_suffix = bool(
                    re.search(r'(?i)[-_](ch|c)\b', orig_name)
                    or re.search(r'(?<=\d)[cC]\b', orig_name)
                    or "中文" in orig_name or "字幕" in orig_name
                )
                is_chinese_sub = False
                if has_c_suffix or "中文字幕" in detail.get("tags", []) or has_subtitle_file:
                    is_chinese_sub = True
                    
                tags = list(detail.get("tags", []))
                if is_chinese_sub and self.write_subtitle_tag and "中文字幕" not in tags:
                    tags.append("中文字幕")
                
                # studio 只放片商（series 是合集概念，写 <set>，混进 studio 会
                # 污染媒体库的片商筛选）
                # javdb 评分是 5 分制文本（如 "4.48分, 由652人評價"），换算 10 分制
                rating_10 = ""
                rating_match = re.search(r'(\d+(?:\.\d+)?)', str(detail.get("rating", "")))
                if rating_match:
                    rating_10 = f"{float(rating_match.group(1)) * 2:.1f}"

                nfo_data = {
                    "code": self.code,
                    "title": detail.get("title", ""),
                    "date": detail.get("date", ""),
                    "studio": detail.get("maker", "") or detail.get("publisher", "") or detail.get("producer", ""),
                    "series": detail.get("series", ""),
                    "tags": tags,
                    "actors": detail.get("actors", []),
                    "plot": detail.get("plot", ""),
                    "rating": rating_10,
                    "trailer": detail.get("preview_video", ""),
                    "javdb_id": detail.get("video_id", ""),
                }
                from lib.nfo_generator import generate_nfo
                generate_nfo(nfo_data, nfo_path)

                # 5. 下载海报大图 poster.jpg
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                self.signals.progress.emit(self.file_path, "正在下载封面大图...")
                cover_url = detail.get("cover_url")
                if cover_url:
                    r = requests.get(cover_url, timeout=10, proxies=self.proxies)
                    if r.status_code == 200:
                        if self.is_cancelled:
                            self.signals.finished.emit(self.file_path, "cancelled")
                            return
                        poster_bytes = r.content
                        # 横式书衣摊开图裁出正面作直式海報（fanart 仍保留整张摊开图）
                        try:
                            from io import BytesIO
                            from PIL import Image
                            _im = Image.open(BytesIO(r.content))
                            if _im.width > _im.height:
                                cropped = build_portrait_poster_from_landscape(
                                    r.content, self.code, self.proxies)
                                if cropped:
                                    poster_bytes = cropped
                        except Exception:
                            pass
                        with open(os.path.join(target_folder, "poster.jpg"), "wb") as f:
                            f.write(poster_bytes)
                        # NFO 引用了 fanart.jpg，必须真实落盘一份
                        with open(os.path.join(target_folder, "fanart.jpg"), "wb") as f:
                            f.write(r.content)

                # 6. 下载样品预览图 (根据偏好设置控制)
                thumbnails = detail.get("thumbnail_images", [])
                if thumbnails and self.download_samples:
                    if self.is_cancelled:
                        self.signals.finished.emit(self.file_path, "cancelled")
                        return
                    self.signals.progress.emit(self.file_path, f"正在下载预览图 (0/{len(thumbnails)})...")
                    extrafanart_dir = os.path.join(target_folder, "extrafanart")
                    os.makedirs(extrafanart_dir, exist_ok=True)
                    
                    import concurrent.futures

                    def download_image(args):
                        idx, img_url = args
                        if self.is_cancelled:
                            return False
                        try:
                            r = requests.get(img_url, timeout=8, proxies=self.proxies)
                            if r.status_code == 200:
                                if self.is_cancelled:
                                    return False
                                img_path = os.path.join(extrafanart_dir, f"fanart{idx+1}.jpg")
                                with open(img_path, "wb") as f:
                                    f.write(r.content)
                                return True
                        except Exception as img_err:
                            log.error(f"下载剧照失败 {img_url}: {img_err}")
                        return False

                    completed = 0
                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                        tasks = {executor.submit(download_image, (idx, img_url)): idx for idx, img_url in enumerate(thumbnails)}
                        for future in concurrent.futures.as_completed(tasks):
                            if self.is_cancelled:
                                break
                            completed += 1
                            self.signals.progress.emit(self.file_path, f"正在下载预览图 ({completed}/{len(thumbnails)})...")

                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return

                # 记录撤销日志（虚拟任务无文件移动也记录，撤销时只清元数据）
                undo_journal.save(self.code, {
                    "code": self.code,
                    "file_path": self.file_path,
                    "target_folder": target_folder,
                    "moves": [list(m) for m in journal_moves],
                })

                self.signals.finished.emit(self.file_path, "success")

            except Exception as e:
                if self.is_cancelled:
                    self.signals.finished.emit(self.file_path, "cancelled")
                    return
                tb_str = traceback.format_exc()
                try:
                    import config
                    log_path = str(config.DATA_DIR / "jav_scraper_error.log")
                    with open(log_path, "a", encoding="utf-8") as log_f:
                        log_f.write(f"=== Error for {self.file_path} ===\n{tb_str}\n\n")
                except Exception as log_err:
                    log.error(f"写入 error.log 失败: {log_err}")
                traceback.print_exc()
                
                err_msg = str(e)
                if isinstance(e, OSError):
                    if e.errno == 30:
                        err_msg = "磁盘已变为只读挂载状态，请重新插拔或检查读写权限"
                    elif e.errno == 22:
                        err_msg = "文件名过长或路径格式不受当前磁盘文件系统支持"
                    elif e.errno in (1, 13):
                        err_msg = "文件正被其他程序(如播放器/下载器)锁定占用或无写入权限"
                self.signals.finished.emit(self.file_path, f"整理异常: {err_msg}")
        finally:
            self.signals.finished_worker.emit(self)
