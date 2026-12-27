import os
import re
import json
import shutil
import requests
import config
from lib import undo_journal
from lib import detail_cache
from collections import OrderedDict
from PySide6.QtCore import QThreadPool, Qt, Signal, QRunnable, QObject, QTimer
from PySide6.QtWidgets import (
    QTableWidgetItem, QMessageBox, QFileDialog, QDialog, QVBoxLayout, 
    QHBoxLayout, QLabel, QTextEdit, QPushButton, QProgressBar, QWidget, QMenu
)
from PySide6.QtGui import QPixmap, QGuiApplication

from gui.main_window import MainWindow
from gui.scrape_worker import ScrapeWorker
from lib.code_extractor import extract_code
from gui.folder_cleaner import clean_empty_parent_dirs, remove_empty_dir
from gui.task_persister import (
    save_tasks_backup, load_tasks_backup,
    save_settings_backup, load_settings_backup
)
from gui.widgets import (
    SortableTableWidgetItem, PhotoDialog, ClickableLabel, ConflictResolutionDialog,
    DuplicateScanDialog, MultiCodeInputDialog
)
from gui.image_loader import ImageLoadWorker, SearchWorker
from gui import task_status as TS

# 导入公共辅助类
from helpers.subtitle_helper import find_matching_subtitles
from helpers.player_helper import FILE_MANAGER_OPEN_LABEL
from helpers.duplicate_detector import (
    build_organized_code_index, find_duplicate_video_groups, _COPY_SUFFIX_RE
)
from helpers.player_helper import play_video, open_local_folder
from helpers.template_helper import (
    format_target_path, DEFAULT_RENAME_TEMPLATE, LEGACY_DEFAULT_RENAME_TEMPLATES
)
from lib.logger import get_logger

log = get_logger(__name__)

# 支持的视频扩展名（导入过滤与目标目录扫描共用）
VIDEO_EXTENSIONS = ('.mp4', '.mkv', '.avi', '.wmv', '.mov', '.flv', '.rmvb')

# 重复影片处理选项：下拉索引 ↔ ScrapeWorker.conflict_resolution 值（出厂默认覆盖）
DUPLICATE_RESOLUTIONS = ["overwrite", "keep_both", "only_meta", "skip"]


class ProxyTestWorkerSignals(QObject):
    finished = Signal(bool, str)

class ProxyTestWorker(QRunnable):
    def __init__(self, proxy, timeout=8):
        super().__init__()
        self.proxy = proxy
        self.timeout = timeout
        self.signals = ProxyTestWorkerSignals()

    def run(self):
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
        try:
            r = requests.get("https://www.google.com", timeout=self.timeout, proxies=proxies, headers=headers)
            if r.status_code == 200:
                self.signals.finished.emit(True, "连接正常 (OK)")
                return
        except Exception:
            pass

        target_url = "https://javdb.com"
        try:
            r = requests.get(target_url, timeout=self.timeout, proxies=proxies, headers=headers)
            if r.status_code in [200, 301, 302, 403]:
                self.signals.finished.emit(True, "连接正常 (OK)")
            else:
                self.signals.finished.emit(False, f"连接失败: 状态码 {r.status_code}")
        except Exception as e:
            self.signals.finished.emit(False, "连接超时/不可用")

class Controller:
    def __init__(self, view: MainWindow):
        self.view = view
        self.thread_pool = QThreadPool.globalInstance()
        
        # 专用刮削线程池。出网频率由 lib/rate_limiter 全局限速兜底，
        # 并发数只决定流水线深度（详情解析/图片下载可重叠），不放大 QPS
        self.scrape_pool = QThreadPool()
        self.scrape_pool.setMaxThreadCount(getattr(config, 'SCRAPE_CONCURRENCY', 3))
        
        # 存储所有正在排队或执行的任务文件：
        # {file_path: {"code": str, "row": int, "detail": dict, "status": str, "extra_files": list}}
        self.task_files = {}
        self.current_preview_filepath = None
        self.processed_parent_dirs = set()
        self.active_workers = set()
        self.running_scrape_workers = {}
        self.image_session = requests.Session()
        # LRU 缩放图片缓存：(path_or_url, w, h) -> QPixmap，超上限淘汰最久未用项
        self.pixmap_cache = OrderedDict()
        self.pixmap_cache_max = 300
        self._pending_image_urls = set()  # 正在下载中的 (filepath, url)，防重复下载
        self._cleanup_prompt_showing = False

        # 备份/设置写盘防抖：textChanged 每键一次全量 json.dump 会拖卡 UI
        self._save_settings_timer = QTimer()
        self._save_settings_timer.setSingleShot(True)
        self._save_settings_timer.setInterval(400)
        self._save_settings_timer.timeout.connect(self._do_save_settings)
        self._save_backup_timer = QTimer()
        self._save_backup_timer.setSingleShot(True)
        self._save_backup_timer.setInterval(400)
        self._save_backup_timer.timeout.connect(self._do_save_backup)
        # 退出时冲刷未落盘的防抖写入
        _app = QGuiApplication.instance()
        if _app is not None:
            _app.aboutToQuit.connect(self._flush_pending_saves)

        # 信号槽绑定
        self.view.files_dropped.connect(self.handle_files_dropped)
        self.view.btn_browse.clicked.connect(self.browse_output_dir)
        self.view.btn_clear.clicked.connect(self.clear_all_tasks)
        self.view.drop_label.clicked.connect(self.import_files_manually)
        self.view.btn_import_dir.clicked.connect(self.import_dir_manually)
        self.view.btn_add_code.clicked.connect(self.add_code_manually)
        self.view.btn_settings.clicked.connect(self.open_settings_dialog)
        self.view.btn_scan_dup.clicked.connect(self.scan_duplicate_videos)
        self.view.btn_backfill_tags.clicked.connect(self.backfill_jable_tags)
        self.view.confirm_close_callback = self._confirm_close
        self.view.btn_start.clicked.connect(self.start_scraping)
        self.view.btn_organize.clicked.connect(self.start_organizing)
        self.view.btn_test_proxy.clicked.connect(self.test_proxy_connection)
        self.view.table.itemSelectionChanged.connect(self.handle_selection_changed)
        self.view.table.itemChanged.connect(self.handle_cell_changed)
        self.view.btn_save_cookie.clicked.connect(self.save_cookie_config)
        self.view.btn_remove_selected.clicked.connect(self.remove_selected_task)
        self.view.btn_retry_failed.clicked.connect(self.retry_failed_tasks)
        self.view.btn_clear_cache.clicked.connect(self.clear_detail_cache)
        self.view.table.delete_pressed.connect(self.remove_selected_task)
        self.view.table.cellDoubleClicked.connect(self.handle_cell_double_clicked)
        
        # 搜索过滤联动信号
        self.view.search_input.textChanged.connect(self.apply_task_filter)
        self.view.filter_group.buttonClicked.connect(self.apply_task_filter)

        # 自动配置自动保存机制
        self.view.path_input.textChanged.connect(self.save_settings)
        self.view.tmpl_input.textChanged.connect(self.save_settings)
        self.view.chk_download_samples.toggled.connect(self.save_settings)
        self.view.chk_subtitle_tag.toggled.connect(self.save_settings)
        self.view.chk_custom_proxy.toggled.connect(self.save_settings)
        self.view.proxy_input.textChanged.connect(self.save_settings)
        self.view.duplicate_combo.currentIndexChanged.connect(self.save_settings)

        # 右键上下文菜单
        self.view.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.table.customContextMenuRequested.connect(self.show_table_context_menu)

        # 加载 Cookie & 配置 & 任务
        self.load_cookie_config()
        self.view.cookie_input.textChanged.connect(self.auto_save_cookie_config)
        self.load_settings()
        self.restore_backup_tasks()

    def save_backup(self):
        """防抖：400ms 内多次调用只落盘一次"""
        self._save_backup_timer.start()

    def _do_save_backup(self):
        save_tasks_backup(self.task_files)

    def _cache_pixmap(self, key, pix):
        """写入 LRU 缓存并按上限淘汰"""
        cache = self.pixmap_cache
        if key in cache:
            cache.move_to_end(key)
        cache[key] = pix
        while len(cache) > self.pixmap_cache_max:
            cache.popitem(last=False)

    def _start_image_worker(self, filepath, url, is_poster):
        """去重启动图片下载：同一 (filepath, url) 只允许一个在途 worker"""
        if (filepath, url) in self._pending_image_urls:
            return
        self._pending_image_urls.add((filepath, url))
        proxies = self.get_active_proxies()
        worker = ImageLoadWorker(filepath, url, proxies, self.image_session, is_poster=is_poster)
        worker.signals.loaded.connect(self.on_network_image_loaded)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.active_workers.add(worker)
        self.thread_pool.start(worker)

    def _flush_pending_saves(self):
        if self._save_settings_timer.isActive():
            self._save_settings_timer.stop()
            self._do_save_settings()
        if self._save_backup_timer.isActive():
            self._save_backup_timer.stop()
            self._do_save_backup()

    def restore_backup_tasks(self):
        restored = load_tasks_backup()
        if not restored:
            self.view.update_empty_placeholder_visibility(True)
            return

        self.view.update_empty_placeholder_visibility(False)
        self.view.table.setRowCount(0)
        
        sorted_tasks = sorted(restored.items(), key=lambda x: x[1].get("row", 0))
        
        for filepath, info in sorted_tasks:
            row = self.view.table.rowCount()
            self.view.table.insertRow(row)

            info["row"] = row

            id_item = QTableWidgetItem(f"{row + 1:02d}")
            id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 0, id_item)

            extra_count = len(info.get("extra_files", []))
            if filepath.startswith("__virtual__"):
                name_text = "[无本地视频: 仅刮削元数据]"
            elif extra_count > 0:
                name_text = f"[多分段] {os.path.basename(filepath)} (+{extra_count}个文件)"
            else:
                name_text = os.path.basename(filepath)
                
            name_item = QTableWidgetItem(name_text)
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 1, name_item)

            code_item = QTableWidgetItem(info.get("code", ""))
            self.view.table.setItem(row, 2, code_item)

            status_text = info.get("status", TS.WAITING)
            if TS.is_running(status_text):
                status_text = TS.WAITING
                info["status"] = TS.WAITING
            status_item = QTableWidgetItem(status_text)
            status_item.setFlags(status_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 3, status_item)

            self.task_files[filepath] = info

        if self.view.table.rowCount() > 0:
            self.view.table.selectRow(0)
        self.apply_task_filter()

    def handle_files_dropped(self, paths: list):
        valid_extensions = VIDEO_EXTENSIONS
        all_files = []
        
        for path in paths:
            if os.path.isdir(path):
                for root, _, files in os.walk(path):
                    for file in files:
                        if file.lower().endswith(valid_extensions):
                            all_files.append(os.path.join(root, file))
            elif os.path.isfile(path) and path.lower().endswith(valid_extensions):
                all_files.append(path)

        # 智能多 CD 番号分组算法
        grouped_files = {}
        ungrouped_files = []

        for file_path in all_files:
            # 避开已经在任务列表里的主文件或额外分段文件
            if file_path in self.task_files:
                continue
            is_already_extra = False
            for info in self.task_files.values():
                if file_path in info.get("extra_files", []):
                    is_already_extra = True
                    break
            if is_already_extra:
                continue

            code = extract_code(os.path.basename(file_path)) or ""
            if code:
                code_upper = code.strip().upper()
                grouped_files.setdefault(code_upper, []).append(file_path)
            else:
                ungrouped_files.append(file_path)

        added_primary_files = []
        # 无输出路径时不会启动刮削，状态必须如实标"等待中"，否则任务卡死
        initial_status = TS.SCRAPING if self.view.path_input.text().strip() else TS.WAITING

        # 1. 导入有号码的影片分组
        for code, file_list in grouped_files.items():
            # 检查当前任务列表中是否已有该番号
            existing_primary_path = None
            for fp, info in self.task_files.items():
                if info.get("code") == code:
                    existing_primary_path = fp
                    break

            if existing_primary_path:
                # 累加到现有任务的分段中
                info = self.task_files[existing_primary_path]
                for f in file_list:
                    if f != existing_primary_path and f not in info["extra_files"]:
                        info["extra_files"].append(f)
                # 更新 UI 的原文件名显示
                row = info["row"]
                extra_count = len(info["extra_files"])
                name_text = f"[多分段] {os.path.basename(existing_primary_path)} (+{extra_count}个文件)"
                self.view.table.item(row, 1).setText(name_text)
            else:
                # 创建新组合任务
                file_list.sort()
                primary_path = file_list[0]
                extra_files = file_list[1:]
                
                row = self.view.table.rowCount()
                self.view.table.insertRow(row)

                id_item = QTableWidgetItem(f"{row + 1:02d}")
                id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 0, id_item)

                extra_count = len(extra_files)
                name_text = f"[多分段] {os.path.basename(primary_path)} (+{extra_count}个文件)" if extra_count > 0 else os.path.basename(primary_path)
                name_item = QTableWidgetItem(name_text)
                name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 1, name_item)

                code_item = QTableWidgetItem(code)
                self.view.table.setItem(row, 2, code_item)

                status_item = QTableWidgetItem(initial_status)
                status_item.setFlags(status_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 3, status_item)

                self.task_files[primary_path] = {
                    "code": code,
                    "row": row,
                    "detail": None,
                    "status": initial_status,
                    "extra_files": extra_files
                }
                added_primary_files.append(primary_path)

        # 2. 导入无号码的普通影片
        for file_path in ungrouped_files:
            row = self.view.table.rowCount()
            self.view.table.insertRow(row)

            id_item = QTableWidgetItem(f"{row + 1:02d}")
            id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 0, id_item)

            name_item = QTableWidgetItem(os.path.basename(file_path))
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 1, name_item)

            code_item = QTableWidgetItem("")
            self.view.table.setItem(row, 2, code_item)

            status_item = QTableWidgetItem(TS.CODE_MISSING)
            status_item.setFlags(status_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.view.table.setItem(row, 3, status_item)

            self.task_files[file_path] = {
                "code": "",
                "row": row,
                "detail": None,
                "status": TS.CODE_MISSING,
                "extra_files": []
            }

        # 自动触发多线程刮削
        if added_primary_files:
            first_info = self.task_files[added_primary_files[0]]
            self.view.table.selectRow(first_info["row"])

            output_dir = self.view.path_input.text().strip()
            if output_dir:
                proxies = self.get_active_proxies()
                for fp in added_primary_files:
                    worker = ScrapeWorker(fp, self.task_files[fp]["code"], output_dir, "javdb", proxies, only_scrape=True)
                    self.start_worker(worker)

        self.save_backup()
        self.view.update_empty_placeholder_visibility(len(self.task_files) == 0)
        self.apply_task_filter()

    def import_files_manually(self):
        video_filters = "视频文件 (*.mp4 *.mkv *.avi *.wmv *.mov *.flv *.rmvb)"
        files, _ = QFileDialog.getOpenFileNames(self.view, "选择视频文件", "", video_filters)
        if files:
            self.handle_files_dropped(files)

    def import_dir_manually(self):
        dir_path = QFileDialog.getExistingDirectory(self.view, "选择视频文件夹")
        if dir_path:
            self.handle_files_dropped([dir_path])

    def add_code_manually(self):
        dialog = MultiCodeInputDialog(self.view)
        
        # 绑定搜索请求到主控制器的后台线程查询
        dialog.search_requested.connect(lambda keyword, page: self.handle_dialog_search(keyword, page, dialog))
        
        if dialog.exec() == QDialog.DialogCode.Accepted:
            codes = dialog.get_entered_codes()
            if not codes:
                return
            output_dir = self.view.path_input.text().strip()
            proxies = self.get_active_proxies()
            added_any = False
            first_row = None
            initial_status = TS.SCRAPING if output_dir else TS.WAITING

            for code in codes:
                virtual_path = f"__virtual__:{code}"
                if virtual_path in self.task_files:
                    continue
                row = self.view.table.rowCount()
                self.view.table.insertRow(row)
                if first_row is None:
                    first_row = row
                id_item = QTableWidgetItem(f"{row + 1:02d}")
                id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 0, id_item)
                name_item = QTableWidgetItem("[无本地视频: 仅刮削元数据]")
                name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 1, name_item)
                code_item = QTableWidgetItem(code)
                self.view.table.setItem(row, 2, code_item)
                status_item = QTableWidgetItem(initial_status)
                status_item.setFlags(status_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.view.table.setItem(row, 3, status_item)

                self.task_files[virtual_path] = {
                    "code": code,
                    "row": row,
                    "detail": None,
                    "status": initial_status,
                    "extra_files": []
                }
                if output_dir:
                    worker = ScrapeWorker(virtual_path, code, output_dir, "javdb", proxies, only_scrape=True)
                    self.start_worker(worker)
                added_any = True
            if added_any:
                if first_row is not None:
                    self.view.table.selectRow(first_row)
                self.save_backup()
                self.view.update_empty_placeholder_visibility(False)
                self.apply_task_filter()

    def handle_dialog_search(self, keyword: str, page: int, dialog):
        dialog.set_search_loading(True)
        proxies = self.get_active_proxies()
        cookie_string = self.view.cookie_input.text().strip()
        worker = SearchWorker(keyword, page, proxies, cookie_string)
        
        # 禁用后台线程自动析构，并加入强引用集合中以防意外垃圾回收
        worker.setAutoDelete(False)
        self.active_workers.add(worker)
        
        def on_search_finished(codes, error_msg):
            dialog.set_search_loading(False)
            if error_msg:
                dialog.lbl_search_status.setText(f"搜索失败: {error_msg}")
                dialog.lbl_search_status.setStyleSheet("color: #FF453A; font-weight: bold; background-color: transparent;")
            else:
                dialog.add_searched_codes(codes)
                
        worker.signals.finished.connect(on_search_finished)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.thread_pool.start(worker)

    def handle_cell_changed(self, item):
        if item.column() == 2:
            row = item.row()
            new_code = None
            target_fp = self._fp_by_row(row)
            if target_fp:
                new_code = item.text().strip().upper()
                self.view.table.blockSignals(True)
                item.setText(new_code)
                self.view.table.blockSignals(False)
                self.task_files[target_fp]["code"] = new_code

            if target_fp and new_code:
                info = self.task_files[target_fp]
                output_dir = self.view.path_input.text().strip()
                new_status = TS.SCRAPING if output_dir else TS.WAITING
                info["status"] = new_status

                status_item = self.view.table.item(row, 3)
                if status_item:
                    status_item.setText(new_status)

                self.save_backup()

                if output_dir:
                    proxies = self.get_active_proxies()
                    worker = ScrapeWorker(target_fp, new_code, output_dir, "javdb", proxies, only_scrape=True)
                    self.start_worker(worker)
            elif target_fp:
                info = self.task_files[target_fp]
                info["status"] = TS.CODE_MISSING
                status_item = self.view.table.item(row, 3)
                if status_item:
                    status_item.setText(TS.CODE_MISSING)
                self.save_backup()
            self.apply_task_filter()

    def handle_cell_double_clicked(self, row, column):
        # 排除“识别番号”编辑列。其他列双击则调用视频播放
        if column != 2:
            filepath = self._fp_by_row(row)
            if filepath:
                self.play_task_video(filepath)

    def apply_task_filter(self):
        """
        实时过滤算法，实现搜索输入框和状态药丸的交集隐显过滤。
        """
        search_txt = self.view.search_input.text().strip().upper()
        filter_id = self.view.filter_group.checkedId()
        
        visible_row_count = 0
        
        for fp, info in self.task_files.items():
            row = info["row"]
            code = info["code"].upper()
            filename = os.path.basename(fp).upper()
            status = info["status"]
            
            # 搜索框匹配
            matches_search = (not search_txt) or (search_txt in code) or (search_txt in filename)
            
            # 分类过滤匹配
            matches_filter = True
            if filter_id == 1:    # 待整理（已取消的任务可重跑，归入此类）
                matches_filter = status in TS.PENDING_STATES
            elif filter_id == 2:  # 进行中
                matches_filter = TS.is_running(status)
            elif filter_id == 3:  # 已成功
                matches_filter = TS.is_success(status)
            elif filter_id == 4:  # 失败项
                matches_filter = TS.is_failed(status)
                
            is_visible = matches_search and matches_filter
            self.view.table.setRowHidden(row, not is_visible)
            if is_visible:
                visible_row_count += 1
                
        # 更新列表是否为空占位盘
        is_empty = len(self.task_files) == 0
        self.view.update_empty_placeholder_visibility(is_empty)

    def browse_output_dir(self):
        dir_path = QFileDialog.getExistingDirectory(self.view, "选择保存目标文件夹")
        if dir_path:
            abs_path = os.path.abspath(dir_path)
            self.view.path_input.blockSignals(True)
            self.view.path_input.setText(abs_path)
            self.view.path_input.setCursorPosition(0)
            self.view.path_input.blockSignals(False)
            self.save_settings()

    def save_settings(self):
        """防抖：输入框每键触发，400ms 静默后才真正写盘"""
        self._save_settings_timer.start()

    def _do_save_settings(self):
        settings = {
            "output_dir": self.view.path_input.text().strip(),
            "rename_template": self.view.tmpl_input.text().strip(),
            "apply_template_to_filename": self.view.chk_filename_template.isChecked(),
            "merge_jable_tags": self.view.chk_jable_tags.isChecked(),
            "download_samples": self.view.chk_download_samples.isChecked(),
            "write_subtitle_tag": self.view.chk_subtitle_tag.isChecked(),
            "conflict_resolution": self._configured_conflict_resolution(),
            "custom_proxy": self.view.chk_custom_proxy.isChecked(),
            "proxy_url": self.view.proxy_input.text().strip()
        }
        settings.update(self.app_settings)
        save_settings_backup(settings)

    def open_settings_dialog(self):
        from gui.settings_dialog import SettingsDialog
        dialog = SettingsDialog(self.view, self.app_settings)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.app_settings.update(dialog.values())
            self._apply_app_settings()
            self._do_save_settings()

    def _apply_app_settings(self):
        """把面板设置应用到运行时（并发池 / 全局限速器）"""
        concurrency = int(self.app_settings.get("scrape_concurrency", 3))
        self.scrape_pool.setMaxThreadCount(max(1, min(concurrency, 8)))

        interval = float(self.app_settings.get("rate_limit_interval", 1.0))
        config.JAVDB['rate_limit_interval'] = interval
        from lib.rate_limiter import get_limiter
        get_limiter('javdb', interval).min_interval = interval

    def load_settings(self):
        settings = load_settings_backup()
        # 设置面板项（独立于主窗口输入框的运行时配置）
        self.app_settings = {
            "scrape_concurrency": settings.get("scrape_concurrency", 3),
            "rate_limit_interval": settings.get("rate_limit_interval", 1.0),
            "custom_player_path": settings.get("custom_player_path", ""),
        }
        self._apply_app_settings()
        self.view.path_input.blockSignals(True)
        self.view.path_input.setText(settings.get("output_dir", str(config.OUTPUT_DIR['root'])))
        self.view.path_input.setCursorPosition(0)
        self.view.path_input.blockSignals(False)
        # 模板迁移：历代出厂默认模板视为"从未自定义"，自动升级为最新默认模板；
        # 用户改过的模板一律原样保留
        saved_template = str(settings.get("rename_template", "") or "").strip()
        if not saved_template or saved_template in LEGACY_DEFAULT_RENAME_TEMPLATES:
            saved_template = DEFAULT_RENAME_TEMPLATE
        self.view.tmpl_input.setText(saved_template)
        self.view.chk_download_samples.setChecked(settings.get("download_samples", True))
        self.view.chk_subtitle_tag.setChecked(settings.get("write_subtitle_tag", True))
        self.view.chk_filename_template.setChecked(settings.get("apply_template_to_filename", True))
        self.view.chk_jable_tags.setChecked(settings.get("merge_jable_tags", True))
        self.view.chk_custom_proxy.setChecked(settings.get("custom_proxy", False))
        self.view.proxy_input.setText(settings.get("proxy_url", "http://127.0.0.1:10808"))
        saved_resolution = settings.get("conflict_resolution", "overwrite")
        self.view.duplicate_combo.setCurrentIndex(
            DUPLICATE_RESOLUTIONS.index(saved_resolution)
            if saved_resolution in DUPLICATE_RESOLUTIONS else 0)

    def get_active_proxies(self) -> dict or None:
        if self.view.chk_custom_proxy.isChecked():
            proxy = self.view.proxy_input.text().strip()
            return {"http": proxy, "https": proxy} if proxy else None
        return None

    def _confirm_close(self) -> bool:
        """窗口关闭前拦截：任务进行中需用户二次确认。"""
        running = sum(1 for info in self.task_files.values()
                      if TS.is_running(info.get("status", "")))
        if not running:
            return True
        reply = QMessageBox.question(
            self.view, "任务进行中",
            f"仍有 {running} 个任务正在执行，强行退出可能留下未完成的文件。\n确定退出吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return reply == QMessageBox.StandardButton.Yes

    def _fp_by_row(self, row):
        """按表格行号反查任务 filepath，找不到返回 None"""
        for fp, info in self.task_files.items():
            if info["row"] == row:
                return fp
        return None

    def _detach_worker(self, worker):
        """
        取消 worker 并断开 UI 相关信号。
        finished_worker 保持连接：on_worker_destroyed 靠它把对象从
        active_workers 移除，断开会导致被取消的 worker 永久泄漏。
        """
        worker.is_cancelled = True
        try:
            worker.signals.started.disconnect()
            worker.signals.progress.disconnect()
            worker.signals.preview_loaded.disconnect()
            worker.signals.finished.disconnect()
        except Exception:
            pass

    def start_worker(self, worker):
        fp = worker.file_path
        if fp in self.running_scrape_workers:
            old_worker = self.running_scrape_workers[fp]
            self._detach_worker(old_worker)
            self.running_scrape_workers.pop(fp, None)

        worker.setAutoDelete(False)
        worker.signals.started.connect(self.on_worker_started)
        worker.signals.progress.connect(self.on_worker_progress)
        worker.signals.preview_loaded.connect(self.on_worker_preview_loaded)
        worker.signals.finished.connect(self.on_worker_finished)
        worker.signals.finished_worker.connect(self.on_worker_destroyed)
        self.active_workers.add(worker)
        self.running_scrape_workers[fp] = worker
        self.scrape_pool.start(worker)

    def clear_all_tasks(self):
        # 立即取消所有运行中的 worker 并断开信号连接
        for fp, worker in list(self.running_scrape_workers.items()):
            self._detach_worker(worker)
        self.running_scrape_workers.clear()

        self.view.table.setRowCount(0)
        self.task_files.clear()
        self.pixmap_cache.clear()
        self.current_preview_filepath = None
        self.reset_preview_panel()
        self.save_backup()
        self.view.update_empty_placeholder_visibility(True)

    def remove_selected_task(self):
        selected_rows = set()
        for range_obj in self.view.table.selectedRanges():
            for r in range(range_obj.topRow(), range_obj.bottomRow() + 1):
                selected_rows.add(r)
                
        if not selected_rows:
            return
            
        sorted_rows = sorted(list(selected_rows), reverse=True)
        
        for row in sorted_rows:
            target_fp = self._fp_by_row(row)

            if target_fp:
                if target_fp in self.running_scrape_workers:
                    self._detach_worker(self.running_scrape_workers[target_fp])
                    self.running_scrape_workers.pop(target_fp, None)

                if target_fp in self.task_files:
                    del self.task_files[target_fp]
                self.view.table.removeRow(row)
                
                # 整理后续 row 索引偏移
                for fp, info in self.task_files.items():
                    if info["row"] > row:
                        info["row"] -= 1

        for r in range(self.view.table.rowCount()):
            id_item = self.view.table.item(r, 0)
            if id_item:
                id_item.setText(f"{r + 1:02d}")

        # 删除完成后，若当前预览项已不在任务列表中（含列表已清空的情况），则重置右侧面板
        if self.current_preview_filepath not in self.task_files:
            self.reset_preview_panel()
            self.current_preview_filepath = None
            
        self.save_backup()
        self.apply_task_filter()

    def show_table_context_menu(self, pos):
        item = self.view.table.itemAt(pos)
        if not item:
            return
            
        row = item.row()
        selected_rows = set()
        for range_obj in self.view.table.selectedRanges():
            for r in range(range_obj.topRow(), range_obj.bottomRow() + 1):
                selected_rows.add(r)
                
        if row not in selected_rows:
            self.view.table.selectRow(row)
            selected_rows = {row}
            
        selected_fps = []
        for r in selected_rows:
            for fp, info in self.task_files.items():
                if info["row"] == r:
                    selected_fps.append(fp)
                    break
                    
        if not selected_fps:
            return
            
        count = len(selected_fps)
        menu = QMenu(self.view)
        
        # 菜单的美化白金橙样式
        menu.setStyleSheet("""
            QMenu {
                background-color: #FFFFFF;
                border: 1px solid #E5EAF2;
                border-radius: 8px;
                padding: 4px;
            }
            QMenu::item {
                background-color: transparent;
                padding: 6px 20px;
                color: #1A1C2E;
                font-size: 12px;
                border-radius: 4px;
            }
            QMenu::item:selected {
                background-color: rgba(255, 89, 36, 0.08);
                color: #FF5924;
            }
            QMenu::item:disabled {
                color: #C0C4CC;
            }
        """)
        
        # 单/多影片的整理控制
        if count > 1:
            action_scrape = menu.addAction(f"仅刮削选中的影片 ({count}部)")
            action_organize = menu.addAction(f"仅整理选中的影片 ({count}部)")
            action_rescrape = menu.addAction(f"重新刮削·清除快取 ({count}部)")
            menu.addSeparator()
            action_remove = menu.addAction(f"从列表中移除选中的影片 ({count}部)")
        else:
            action_scrape = menu.addAction("仅刮削此影片")
            action_organize = menu.addAction("仅整理此影片")
            action_rescrape = menu.addAction("重新刮削·清除快取")
            # 引入直接播放
            filepath = selected_fps[0]
            is_organized = TS.is_success(self.task_files[filepath]["status"])
            
            action_play = menu.addAction("播放归档影片")
            action_open = menu.addAction(FILE_MANAGER_OPEN_LABEL)
            action_play.setEnabled(is_organized)
            action_open.setEnabled(is_organized)

            action_undo = menu.addAction("撤销整理 (移回原位置)")
            action_undo.setEnabled(
                is_organized and undo_journal.load(self.task_files[filepath]["code"]) is not None)

            action_online = menu.addAction("在线试看 (流媒体)")
            action_online.setEnabled(bool(self.task_files[filepath]["code"]))

            menu.addSeparator()
            action_remove = menu.addAction("从列表中移除")
            
        any_has_code = any(self.task_files[fp]["code"] for fp in selected_fps)
        any_running = any(TS.is_running(self.task_files[fp]["status"]) for fp in selected_fps)
        
        if not any_has_code or any_running:
            action_scrape.setEnabled(False)
            action_organize.setEnabled(False)
            action_rescrape.setEnabled(False)

        global_pos = self.view.table.viewport().mapToGlobal(pos)
        selected_action = menu.exec(global_pos)

        if selected_action == action_scrape:
            self.scrape_multiple_tasks(selected_fps)
        elif selected_action == action_organize:
            self.organize_multiple_tasks(selected_fps)
        elif selected_action == action_rescrape:
            self.rescrape_selected_fresh(selected_fps)
        elif selected_action == action_remove:
            self.remove_selected_task()
        elif count == 1 and selected_action == action_play:
            self.play_task_video(selected_fps[0])
        elif count == 1 and selected_action == action_open:
            self.open_task_folder(selected_fps[0])
        elif count == 1 and selected_action == action_undo:
            self.undo_organize(selected_fps[0])
        elif count == 1 and selected_action == action_online:
            self.open_online_preview(selected_fps[0])

    def open_online_preview(self, filepath):
        """启动本地播放服务并在浏览器打开在线试看页（自动填入番号）。"""
        info = self.task_files.get(filepath)
        if not info or not info["code"]:
            return
        try:
            from gui.player_service import ensure_server
            proxy_url = None
            if self.view.chk_custom_proxy.isChecked():
                proxy_url = self.view.proxy_input.text().strip() or None
            port = ensure_server(proxy_url)
        except Exception as e:
            QMessageBox.warning(
                self.view, "在线试看不可用",
                f"本地播放服务启动失败：{e}\n\n源码运行请先安装 flask：pip install flask")
            return
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{port}/?code={info['code']}")

    def undo_organize(self, filepath):
        """按整理日志回滚：文件移回原位置，删除生成的元数据，状态退回已刮削。"""
        info = self.task_files.get(filepath)
        if not info or not info["code"]:
            return
        journal = undo_journal.load(info["code"])
        if not journal:
            QMessageBox.information(self.view, "提示", "没有该影片的整理日志，无法撤销。")
            return

        moves = journal.get("moves", [])
        target_folder = journal.get("target_folder", "")
        reply = QMessageBox.question(
            self.view, "撤销整理",
            f"将把 {len(moves)} 个文件移回整理前的位置，并删除生成的 NFO/封面/剧照。\n"
            f"归档目录：{target_folder}\n确定撤销吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return

        errors = []
        # 1. 文件移回原位置（倒序回放）
        for src, dst in reversed(moves):
            try:
                if not os.path.exists(dst):
                    continue  # 归档后被外部移动/删除，跳过
                if os.path.exists(src):
                    errors.append(f"原位置已被占用: {src}")
                    continue
                os.makedirs(os.path.dirname(src), exist_ok=True)
                shutil.move(dst, src)
            except Exception as e:
                errors.append(f"{os.path.basename(dst)}: {e}")

        # 2. 删除本工具生成的元数据（只删已知产物，不碰其他文件）
        if target_folder and os.path.isdir(target_folder):
            for name in (f"{info['code']}.nfo", "poster.jpg", "fanart.jpg"):
                try:
                    p = os.path.join(target_folder, name)
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass
            extrafanart = os.path.join(target_folder, "extrafanart")
            if os.path.isdir(extrafanart):
                try:
                    for f in os.listdir(extrafanart):
                        if f.startswith("fanart") and f.endswith(".jpg"):
                            os.remove(os.path.join(extrafanart, f))
                    os.rmdir(extrafanart)  # 非空自动失败，不误删
                except OSError:
                    pass
            # 3. 归档目录与演员父目录若已空则移除
            try:
                os.rmdir(target_folder)
                parent = os.path.dirname(target_folder)
                output_dir = self.view.path_input.text().strip()
                if parent and os.path.abspath(parent) != os.path.abspath(output_dir):
                    os.rmdir(parent)
            except OSError:
                pass

        undo_journal.delete(info["code"])
        info["status"] = TS.SCRAPED
        row = info.get("row", -1)
        if 0 <= row < self.view.table.rowCount():
            self.view.table.setItem(row, 3, QTableWidgetItem(TS.SCRAPED))
        self.save_backup()
        self.apply_task_filter()

        if errors:
            QMessageBox.warning(self.view, "撤销完成（部分失败）", "\n".join(errors[:10]))

    def play_task_video(self, filepath):
        video_path = self.get_organized_video_path(filepath)
        if video_path and os.path.exists(video_path):
            play_video(video_path, self.app_settings.get("custom_player_path", ""))
        else:
            QMessageBox.warning(self.view, "提示", "找不到对应的本地已归档视频文件。")

    def open_task_folder(self, filepath):
        video_path = self.get_organized_video_path(filepath)
        if video_path and os.path.exists(video_path):
            open_local_folder(video_path)
        else:
            # 尝试直接打开算出路径下的根文件夹
            info = self.task_files.get(filepath)
            if info and info.get("detail"):
                output_dir = self.view.path_input.text().strip()
                tmpl = self.view.tmpl_input.text().strip()
                target_folder = format_target_path(tmpl, output_dir, info["code"], info["detail"])
                if os.path.exists(target_folder):
                    open_local_folder(target_folder)
                    return
            QMessageBox.warning(self.view, "提示", "归档目录尚未创建。")

    def get_organized_video_path(self, filepath) -> str or None:
        info = self.task_files.get(filepath)
        if not info or not info.get("detail"):
            return None
        output_dir = self.view.path_input.text().strip()
        tmpl = self.view.tmpl_input.text().strip()
        target_folder = format_target_path(tmpl, output_dir, info["code"], info["detail"])
        if not os.path.isdir(target_folder):
            return None
        
        # 寻找匹配的视频
        valid_extensions = VIDEO_EXTENSIONS
        try:
            for entry in os.listdir(target_folder):
                if entry.lower().endswith(valid_extensions) and info["code"].upper() in entry.upper():
                    return os.path.join(target_folder, entry)
        except Exception:
            pass
        return None

    def scrape_multiple_tasks(self, file_paths):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return
            
        proxies = self.get_active_proxies()
        
        for fp in file_paths:
            info = self.task_files.get(fp)
            if not info or not info["code"] or TS.is_running(info["status"]):
                continue

            info["status"] = TS.SCRAPING
            self.view.table.setItem(info["row"], 3, QTableWidgetItem(TS.SCRAPING))
            
            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=True)
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    def organize_multiple_tasks(self, file_paths):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return
            
        todo_files = []
        for fp in file_paths:
            info = self.task_files.get(fp)
            if not info or not info["code"] or info["status"] == TS.ORGANIZING:
                continue
            todo_files.append(fp)
            
        if not todo_files:
            return

        # 1. 冲突预检并弹出抉择框
        conflict_resolution = self.pre_check_conflicts_and_prompt(todo_files, output_dir)
        if conflict_resolution is None:
            return  # 取消整理

        proxies = self.get_active_proxies()
        rename_tmpl = self.view.tmpl_input.text().strip()
        download_samples = self.view.chk_download_samples.isChecked()
        write_sub_tag = self.view.chk_subtitle_tag.isChecked()
        
        for fp in todo_files:
            info = self.task_files.get(fp)
            info["status"] = TS.ORGANIZING
            self.view.table.setItem(info["row"], 3, QTableWidgetItem(TS.ORGANIZING))
            
            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=False, 
                                 cached_detail=info["detail"], extra_files=info.get("extra_files", []),
                                 rename_template=rename_tmpl, download_samples=download_samples,
                                 write_subtitle_tag=write_sub_tag, conflict_resolution=conflict_resolution,
                                 apply_template_to_filename=self.view.chk_filename_template.isChecked(),
                                 merge_jable_tags=self.view.chk_jable_tags.isChecked())
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    def _scan_organized_index_with_progress(self, output_dir: str) -> dict or None:
        """
        后台线程扫描归档目录建立 {番号: 路径} 索引，
        前台弹可取消的进度框保持 UI 响应。用户取消返回 None。
        """
        import threading
        import time
        from PySide6.QtWidgets import QApplication, QProgressDialog

        dlg = QProgressDialog("正在检查目标目录中的已归档影片...", "取消", 0, 0, self.view)
        dlg.setWindowTitle("防重预检")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(300)

        state = {"done": False, "cancelled": False, "scanned": 0, "total": 0}
        result = {}

        def on_progress(done, total):
            state["scanned"] = done
            state["total"] = total

        def work():
            result.update(build_organized_code_index(
                output_dir,
                cancel_check=lambda: state["cancelled"],
                progress=on_progress,
            ))
            state["done"] = True

        threading.Thread(target=work, daemon=True).start()
        while not state["done"]:
            if dlg.wasCanceled():
                state["cancelled"] = True
                return None
            if state["total"]:
                dlg.setLabelText(
                    f"正在检查目标目录中的已归档影片... ({state['scanned']}/{state['total']})")
            elif state["scanned"]:
                dlg.setLabelText(
                    f"正在检查目标目录中的已归档影片... 已扫描 {state['scanned']} 个资料夹")
            QApplication.processEvents()
            time.sleep(0.03)
        dlg.close()
        return result

    def pre_check_conflicts_and_prompt(self, file_paths: list, output_dir: str) -> str or None:
        """
        进行整理前的番号归档防重冲突校验。
        """
        has_virtual = any(fp.startswith("__virtual__:") for fp in file_paths)
        if has_virtual:
            reply = QMessageBox.question(
                self.view, "提示",
                "包含手动输入番号的虚拟影片，本地并无视频文件。是否继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                return None

        # 扫描重名目录：一次性后台建索引（NAS 上逐番号全扫会把 UI 冻死几分钟）
        check_files = [
            fp for fp in file_paths
            if (info := self.task_files.get(fp)) and info["code"] and info.get("detail")
        ]
        conflicts = []
        if check_files:
            index = self._scan_organized_index_with_progress(output_dir)
            if index is None:
                return None  # 用户取消扫描
            for fp in check_files:
                info = self.task_files[fp]
                existing = index.get(info["code"].upper())
                if existing:
                    conflicts.append((fp, info["code"], existing))

        if conflicts:
            dialog = ConflictResolutionDialog(
                conflicts, self.view,
                default_resolution=self._configured_conflict_resolution())
            if dialog.exec() == QDialog.DialogCode.Accepted:
                return dialog.selected_resolution()
            else:
                return None  # 取消执行整理

        return self._configured_conflict_resolution()  # 无冲突时按设置面板选择的重复处理方式执行

    def _configured_conflict_resolution(self) -> str:
        """设置面板选择的重复影片处理方式（无冲突时与冲突框预选共用）。"""
        try:
            idx = self.view.duplicate_combo.currentIndex()
            if 0 <= idx < len(DUPLICATE_RESOLUTIONS):
                return DUPLICATE_RESOLUTIONS[idx]
        except (AttributeError, RuntimeError):
            pass
        return "overwrite"

    def scan_duplicate_videos(self):
        """扫描目标目录中同番号的重复影片，弹窗预览并可合并/删除。"""
        output_dir = self.view.path_input.text().strip()
        if not output_dir or not os.path.isdir(output_dir):
            QMessageBox.warning(self.view, "警告", "请先选择有效的目标保存路径！")
            return
        groups = self._scan_duplicate_groups_with_progress(output_dir)
        if groups is None:
            return  # 用户取消扫描
        if not groups:
            QMessageBox.information(self.view, "扫描完成", "未发现重复影片。")
            return
        dialog = DuplicateScanDialog(groups, output_dir, self.view)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        actions = dialog.get_actions()
        if not actions:
            return
        if not self._confirm_duplicate_actions(actions, groups):
            return
        merged, kept, deleted, errors = self._apply_duplicate_actions(actions, groups)
        summary = [f"合并(覆盖) {len(merged)} 组：{', '.join(merged) if merged else '－'}",
                   f"保留两者 {len(kept)} 组：{', '.join(kept) if kept else '－'}",
                   f"删除 {len(deleted)} 组：{', '.join(deleted) if deleted else '－'}"]
        if errors:
            summary.insert(0, f"有 {len(errors)} 项失败：")
            summary.extend("  " + e for e in errors[:10])
        QMessageBox.information(self.view, "处理完成", "\n".join(summary))
        # 处理完自动重扫，让对话框反映最新状态
        self.scan_duplicate_videos()

    def _confirm_duplicate_actions(self, actions: dict, groups: dict) -> bool:
        merge_codes = [c for c, a in actions.items() if a == "merge"]
        delete_codes = [c for c, a in actions.items() if a == "delete"]
        lines = []
        if merge_codes:
            lines.append(f"合并(覆盖) {len(merge_codes)} 组：{', '.join(merge_codes)}")
            lines.append("　（每组各分段保留最新档，其余同位置旧档删除——该部分无法撤销；"
                         "次资料夹其余内容并入主夹后移除，搬移部分可撤销整理）")
        keep_codes = [c for c, a in actions.items() if a == "keep_both"]
        if keep_codes:
            lines.append(f"保留两者 {len(keep_codes)} 组：{', '.join(keep_codes)}")
            lines.append("　（全部搬进主资料夹：最新档用标准名、旧档加 _副本，不删除任何档案；搬移可撤销整理）")
        if delete_codes:
            n_del = 0
            for c in delete_codes:
                if c in groups:
                    n_del += len(groups[c]) - len(self._bucket_by_identity(groups[c]))
            lines.append(f"永久删除 {len(delete_codes)} 组的 {n_del} 个多余档案"
                         "（每分段保留最新档，CD1/CD2 独立计算）——无法撤销！")
        reply = QMessageBox.question(
            self.view, "确认处理", "\n".join(lines) + "\n\n确定执行吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return reply == QMessageBox.StandardButton.Yes

    def _scan_duplicate_groups_with_progress(self, output_dir: str) -> dict or None:
        """后台线程扫描重复影片，前台弹可取消进度框。用户取消返回 None。"""
        import threading
        import time
        from PySide6.QtWidgets import QApplication, QProgressDialog

        dlg = QProgressDialog("正在扫描目标目录中的影片...", "取消", 0, 0, self.view)
        dlg.setWindowTitle("扫描重复影片")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(300)

        state = {"done": False, "cancelled": False, "seen": 0}
        result = {}

        def on_progress(seen, _total):
            state["seen"] = seen

        def work():
            result.update(find_duplicate_video_groups(
                output_dir,
                cancel_check=lambda: state["cancelled"],
                progress=on_progress,
            ))
            state["done"] = True

        threading.Thread(target=work, daemon=True).start()
        while not state["done"]:
            if dlg.wasCanceled():
                state["cancelled"] = True
                return None
            if state["seen"]:
                dlg.setLabelText(f"正在扫描目标目录中的影片... 已读取 {state['seen']} 个影片档")
            QApplication.processEvents()
            time.sleep(0.03)
        dlg.close()
        return result

    @staticmethod
    def _dedupe_target_name(folder: str, filename: str, reserved=()) -> str:
        """folder 内 filename 撞名（或命中 reserved 保留名）时追加 _副本/_副本2…。"""
        base, ext = os.path.splitext(filename)
        candidate = os.path.join(folder, filename)
        idx = 1
        while os.path.exists(candidate) or candidate in reserved:
            tag = "_副本" if idx == 1 else f"_副本{idx}"
            candidate = os.path.join(folder, f"{base}{tag}{ext}")
            idx += 1
        return candidate

    @staticmethod
    def _is_redundant_meta(name: str, rel_dir: str) -> bool:
        """同名时可直接删除的冗余元数据（主夹已有同片同名档案）。"""
        lower = name.lower()
        if lower.endswith(".nfo") or lower in ("poster.jpg", "fanart.jpg"):
            return True
        if rel_dir == "extrafanart" and lower.startswith("fanart") and lower.endswith(".jpg"):
            return True
        return False

    @staticmethod
    def _move_folder_contents(folder: str, primary_folder: str) -> list:
        """把次资料夹的全部剩余内容并入主资料夹。

        同名冗余元数据（NFO/poster/fanart，主夹已有同片同名档案）直接删除；
        其他同名档案保守保留在次夹（不覆盖主夹版本）。子目录（如 extrafanart）
        逐档并入；搬空后由深层到浅层自动移除目录（非空自动失败）。
        返回 [(原路径, 新路径), ...] 供撤销日志记账。
        """
        moves = []
        for root, _dirs, files in os.walk(folder, topdown=False):
            rel = os.path.relpath(root, folder)
            rel_dir = "." if rel == "." else os.path.basename(rel) if os.path.dirname(rel) == "." else rel.split(os.sep)[0]
            for name in files:
                src = os.path.join(root, name)
                dst = os.path.join(primary_folder, name) if rel == "." \
                    else os.path.join(primary_folder, rel, name)
                if os.path.exists(dst):
                    if Controller._is_redundant_meta(name, rel_dir):
                        try:
                            os.remove(src)  # 同片冗余元数据，删次夹版本
                        except OSError as e:
                            log.error(f"删除冗余元数据失败 {src}: {e}")
                    continue  # 其他同名保留主夹版本
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    os.rename(src, dst)
                    moves.append([src, dst])
                except OSError as e:
                    log.error(f"合并搬移失败 {src} -> {dst}: {e}")
            try:
                os.rmdir(root)  # 已搬空才删得掉
            except OSError:
                pass
        return moves

    @staticmethod
    def _remove_archive_metadata(folder: str):
        """删除归档文件夹内本工具生成的冗余元数据（NFO/海报/剧照），不碰其他文件。"""
        for name in ("poster.jpg", "fanart.jpg"):
            try:
                p = os.path.join(folder, name)
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        try:
            nfo_files = [f for f in os.listdir(folder) if f.lower().endswith(".nfo")]
        except OSError:
            nfo_files = []
        for name in nfo_files:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
        extrafanart = os.path.join(folder, "extrafanart")
        if os.path.isdir(extrafanart):
            try:
                for f in os.listdir(extrafanart):
                    if f.startswith("fanart") and f.endswith(".jpg"):
                        os.remove(os.path.join(extrafanart, f))
                os.rmdir(extrafanart)  # 非空自动失败，不误删
            except OSError:
                pass

    def backfill_jable_tags(self):
        """為已歸檔影片補上 JABLE 標籤：掃描歸檔索引，逐碼抓 JABLE 寫回 NFO <tag>。

        幂等（已有標籤不重複寫）；JABLE 有 Cloudflare，逐碼放慢節奏、
        失敗重試一次，仍失敗則跳過並統計，不中斷整批。
        """
        from lib.jable_helper import fetch_jable_page_data
        from lib.nfo_generator import append_tags
        import time as _time

        output_dir = self.view.path_input.text().strip()
        if not output_dir or not os.path.isdir(output_dir):
            QMessageBox.warning(self.view, "警告", "请先选择有效的目标保存路径！")
            return
        index = self._scan_organized_index_with_progress(output_dir)
        if index is None:
            return  # 用户取消扫描
        if not index:
            QMessageBox.information(self.view, "提示", "目标目录中未找到已归档影片。")
            return
        from PySide6.QtWidgets import QDialogButtonBox, QSpinBox
        confirm = QDialog(self.view)
        confirm.setWindowTitle("补 JABLE 标签")
        v = QVBoxLayout(confirm)
        v.addWidget(QLabel(
            f"将为 {len(index)} 个已归档番号逐一抓取 JABLE 标签并补写进各自 NFO。\n"
            "已補過的番號會自動跳過（快取）；被 Cloudflare 擋住的之後再跑一次即可補齊。\n"
            "建議 20~30 併發；過高會被 JABLE 限流（自動冷卻，連續多次會中止，稍後再跑即可）。"))
        h = QHBoxLayout()
        h.addWidget(QLabel("同时下载数（1-50）："))
        spin = QSpinBox()
        spin.setRange(1, 50)
        spin.setValue(int(getattr(config, "JABLE_BACKFILL_WORKERS", 6)))
        h.addWidget(spin)
        h.addStretch(1)
        v.addLayout(h)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(confirm.accept)
        bb.rejected.connect(confirm.reject)
        v.addWidget(bb)
        if confirm.exec() != QDialog.DialogCode.Accepted:
            return
        backfill_workers = spin.value()

        proxies = self.get_active_proxies()
        codes = sorted(index.keys())

        import threading
        import time
        from PySide6.QtWidgets import QApplication, QProgressDialog

        dlg = QProgressDialog("正在补 JABLE 标签...", "取消", 0, len(codes), self.view)
        dlg.setWindowTitle("补 JABLE 标签")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(300)
        dlg.setValue(0)  # 明確進度條並立即顯示（0,0 模式不會自動彈出，看起來像當機）
        dlg.show()
        t_start = time.time()

        state = {"done": False, "cancelled": False, "done_count": 0, "label": "",
                 "updated": [], "nojable": [], "errors": []}

        def find_nfo(folder: str) -> str:
            try:
                for name in os.listdir(folder):
                    if name.lower().endswith(".nfo"):
                        return os.path.join(folder, name)
            except OSError:
                pass
            return ""

        from concurrent.futures import ThreadPoolExecutor
        from lib.rate_limiter import get_limiter

        # 全站間隔隨併發數自適應（6 執行緒≈0.25s=4 req/s；50 執行緒≈0.1s≈10 req/s），
        # 失敗時由 process_code 放大間隔、成功後緩慢回落。與併發數解耦：
        # worker 只用併發隱藏延遲，QPS 由 limiter 統一控制。
        # 下限 0.1：實測 >10 req/s 會觸發 JABLE Cloudflare 1015 暫時封鎖。
        base_interval = max(0.1, min(0.4, 1.5 / backfill_workers))
        limiter = get_limiter("jable", base_interval)
        limiter.min_interval = base_interval  # 同進程重跑時重置（limiter 是單例）
        state_lock = threading.Lock()
        state = {"done": False, "cancelled": False, "done_count": 0, "next": 0, "label": "",
                 "skipped": 0, "updated": [], "nojable": [], "errors": [],
                 "cooldown_until": 0.0, "rl_hits": 0, "rl_wait_s": 0, "rl_abort": False}

        # 已補過快取：{番號: NFO mtime_ns}——重跑時直接跳過，免再抓
        cache_path = os.path.join(str(config.USER_DATA_DIR), "jable_backfill_cache.json")
        cache = {}
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except (OSError, ValueError):
            cache = {}
        ok_since_backoff = {"n": 0}

        def find_nfo(folder: str) -> str:
            try:
                for name in os.listdir(folder):
                    if name.lower().endswith(".nfo"):
                        return os.path.join(folder, name)
            except OSError:
                pass
            return ""

        def process_code(code: str, folder: str):
            nfo_path = find_nfo(folder)
            if not nfo_path:
                with state_lock:
                    state["errors"].append(f"{code}: 资料夹内找不到 NFO")
                return
            try:
                mtime_ns = os.stat(nfo_path).st_mtime_ns
            except OSError:
                mtime_ns = 0
            if mtime_ns and cache.get(code) == mtime_ns:
                with state_lock:  # 先前已補過且 NFO 未再動過 → 直接跳過
                    state["skipped"] += 1
                return
            tags = []
            rate_limited = False
            for _attempt in (1, 2):  # Cloudflare 瞬断重试一次
                limiter.acquire()
                data = fetch_jable_page_data(code, proxies=proxies, timeout=12, tags_only=True)
                tags = data.get("tags", [])
                rate_limited = bool(data.get("rate_limited"))
                if tags or rate_limited:
                    break
                time.sleep(2.5)  # 挑战/失败：拉大间距再试
            if rate_limited:
                # 被限流：熔斷——全體 worker 進入指數冷卻；連續 4 次直接中止
                # （被擋的碼不寫快取，等封鎖解除重跑會自動只補這些）。
                with state_lock:
                    state["rl_hits"] += 1
                    state["rl_wait_s"] = min(60 * (2 ** (state["rl_hits"] - 1)), 600)
                    state["cooldown_until"] = time.time() + state["rl_wait_s"]
                    if state["rl_hits"] >= 4:
                        state["rl_abort"] = True
                        state["cancelled"] = True
                return
            if not tags:
                with state_lock:
                    state["nojable"].append(code)
                    limiter.min_interval = min(limiter.min_interval * 1.3, 2.0)  # 被挡→放慢
                return
            try:
                added = append_tags(nfo_path, tags)
                if added:
                    with state_lock:
                        state["updated"].append(f"{code}(+{added})")
                try:
                    cache[code] = os.stat(nfo_path).st_mtime_ns  # 記住已補過（寫後 mtime）
                except OSError:
                    cache[code] = 0
                with state_lock:
                    ok_since_backoff["n"] += 1
                    if ok_since_backoff["n"] >= 30:  # 連續順利→緩慢回落到 base
                        ok_since_backoff["n"] = 0
                        limiter.min_interval = max(base_interval, limiter.min_interval * 0.9)
            except Exception as e:
                with state_lock:
                    state["errors"].append(f"{code}: {e}")

        def worker():
            while True:
                # 限流熔斷冷卻：全體 worker 暫停出網，倒數結束再繼續
                while time.time() < state["cooldown_until"]:
                    if state["cancelled"]:
                        return
                    time.sleep(1.0)
                with state_lock:
                    if state["cancelled"] or state["next"] >= len(codes):
                        return
                    i = state["next"]
                    state["next"] += 1
                    state["label"] = f"({i + 1}/{len(codes)}) {codes[i]}"
                process_code(codes[i], index[codes[i]])
                with state_lock:
                    state["done_count"] += 1

        def work():
            # 執行緒池整體必須活在背景執行緒——pool.shutdown(wait=True) 若留在
            # UI 執行緒會把整個軟體卡到跑完為止（看起來就是當機）。
            from concurrent.futures import ThreadPoolExecutor
            pool = ThreadPoolExecutor(max_workers=backfill_workers)
            for _ in range(backfill_workers):
                pool.submit(worker)
            pool.shutdown(wait=True)
            try:  # 收尾：保存已補過快取（取消/完成都保存）
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(cache, f, ensure_ascii=False)
            except OSError:
                pass
            state["done"] = True

        def finish_and_report():
            dlg.close()
            if state["rl_abort"]:
                QMessageBox.information(
                    self.view, "JABLE 限流中止",
                    f"连续 {state['rl_hits']} 次被 Cloudflare 限流（Error 1015），已自动中止以避免延长封鎖。\n"
                    f"本次完成：更新 {len(state['updated'])}、跳过(已补过) {state['skipped']}、"
                    f"查无 {len(state['nojable'])}、错误 {len(state['errors'])}。\n"
                    f"未完成的番号没有写入快取——通常等 30~60 分钟再按一次「补JABLE标签」，"
                    f"会自动只补剩下的部分。")
                return
            if state["cancelled"]:
                QMessageBox.information(
                    self.view, "已取消",
                    f"已处理 {state['done_count']}/{len(codes)} 个番号后取消。\n"
                    f"更新 {len(state['updated'])}、查无 {len(state['nojable'])}、错误 {len(state['errors'])}。")
                return
            summary = [f"更新 {len(state['updated'])} 部：{', '.join(state['updated'][:20]) or '－'}"
                       + ("…" if len(state['updated']) > 20 else ""),
                       f"跳过（先前已補過）{state['skipped']} 部",
                       f"JABLE 查无/失败 {len(state['nojable'])} 部"
                       + (f"：{', '.join(state['nojable'][:20])}" if state['nojable'] else ""),
                       f"错误 {len(state['errors'])} 项"]
            summary.extend("  " + e for e in state["errors"][:10])
            QMessageBox.information(self.view, "补 JABLE 标签完成", "\n".join(summary))

        # 進度用 QTimer 排程（事件迴圈原生驅動，UI 不會被 worker 搶 GIL 卡到沒回應），
        # 不再用 processEvents() 手動幫浦。
        timer = QTimer(self.view)

        def pump():
            if dlg.wasCanceled():
                with state_lock:
                    state["cancelled"] = True
            if state["done"]:
                timer.stop()
                finish_and_report()
                return
            with state_lock:
                done_n = state["done_count"]
                updated_n = len(state["updated"])
                nojable_n = len(state["nojable"])
                errors_n = len(state["errors"])
                skipped_n = state["skipped"]
                label_txt = state["label"]
            dlg.setValue(min(done_n, len(codes)))
            elapsed = max(time.time() - t_start, 0.001)
            eta = int(elapsed / max(done_n, 1) * (len(codes) - done_n))
            cool = max(0, int(state["cooldown_until"] - time.time()))
            status_line = (f"被 JABLE 限流，全體冷卻中…剩 {cool} 秒（第 {state['rl_hits']} 次）"
                           if cool else
                           f"已用 {int(elapsed)} 秒，预估剩余 {eta} 秒")
            dlg.setLabelText(
                f"正在补 JABLE 标签... {label_txt}\n"
                f"已更新 {updated_n} / 跳过(已补过) {skipped_n} / 查无 {nojable_n} / 错误 {errors_n}\n"
                f"{status_line}")

        timer.timeout.connect(pump)
        timer.start(150)
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _bucket_by_identity(files: list) -> dict:
        """按分段身份分组（CD1/CD2/基础各自独立），每桶新→旧排序。"""
        buckets = {}
        for f in files:
            buckets.setdefault(f.get("identity", ""), []).append(f)
        for lst in buckets.values():
            lst.sort(key=lambda f: f["mtime"], reverse=True)
        return buckets

    def _apply_duplicate_actions(self, actions: dict, groups: dict):
        """执行扫描对话框选择的合并(覆盖)/保留两者/删除（分段级：CD1/CD2 各自保留一份）。

        返回 (merged, kept, deleted, errors)。
        """
        from helpers.subtitle_helper import find_matching_subtitles, move_and_rename_subtitles
        from gui.folder_cleaner import clean_empty_parent_dirs, remove_empty_dir

        merged, kept, deleted, errors = [], [], [], []
        touched_parents = set()
        for code, action in actions.items():
            files = groups.get(code) or []
            if len(files) < 2:
                continue
            primary = files[0]  # 全组最新档，其所在资料夹为主夹
            primary_folder = primary["folder"]
            try:
                moves = []
                buckets = self._bucket_by_identity(files)
                for _ident, lst in buckets.items():
                    keeper = lst[0]
                    stem, ext = os.path.splitext(os.path.basename(keeper["path"]))
                    canonical = _COPY_SUFFIX_RE.sub('', stem) + ext
                    canonical_path = os.path.join(primary_folder, canonical)
                    if action == "delete":
                        # 同分段较旧拷贝删除（不可撤销）
                        for old in lst[1:]:
                            try:
                                subs = find_matching_subtitles(old["path"])
                                if os.path.exists(old["path"]):
                                    os.remove(old["path"])
                                for sub in subs:
                                    if os.path.exists(sub):
                                        os.remove(sub)
                            except OSError as e:
                                errors.append(f"{code} 删除失败 {os.path.basename(old['path'])}: {e}")
                                continue
                            if old["folder"] != primary_folder:
                                touched_parents.add(old["folder"])
                    else:
                        # merge(覆盖)：旧档删除；keep_both：旧档搬进主夹加 _副本
                        for old in lst[1:]:
                            o_stem, o_ext = os.path.splitext(os.path.basename(old["path"]))
                            o_canonical = _COPY_SUFFIX_RE.sub('', o_stem) + o_ext
                            subs = find_matching_subtitles(old["path"])
                            if action == "merge":
                                try:
                                    if os.path.exists(old["path"]):
                                        os.remove(old["path"])
                                    for sub in subs:
                                        if os.path.exists(sub):
                                            os.remove(sub)
                                except OSError as e:
                                    errors.append(f"{code} 删除旧档失败 {os.path.basename(old['path'])}: {e}")
                                if old["folder"] != primary_folder:
                                    touched_parents.add(old["folder"])
                            else:  # keep_both：避开 keeper 的标准名（reserved），旧档统一加 _副本
                                target = self._dedupe_target_name(
                                    primary_folder, o_canonical, reserved={canonical_path})
                                if os.path.abspath(old["path"]) != os.path.abspath(target):
                                    os.rename(old["path"], target)
                                    moves.append([old["path"], target])
                                for s_src, s_dst in move_and_rename_subtitles(old["path"], target, subs):
                                    moves.append([s_src, s_dst])
                                if old["folder"] != primary_folder:
                                    touched_parents.add(old["folder"])
                    # keeper 归位主夹并正名为标准名（剥 _副本 链）
                    kpath = keeper["path"]
                    kfolder = keeper["folder"]
                    subs = find_matching_subtitles(kpath)
                    if kfolder != primary_folder:
                        target = canonical_path if not os.path.exists(canonical_path) \
                            else self._dedupe_target_name(primary_folder, canonical)
                        os.rename(kpath, target)
                        moves.append([kpath, target])
                        for s_src, s_dst in move_and_rename_subtitles(kpath, target, subs):
                            moves.append([s_src, s_dst])
                        touched_parents.add(kfolder)
                    elif os.path.basename(kpath) != canonical and not os.path.exists(canonical_path):
                        os.rename(kpath, canonical_path)
                        moves.append([kpath, canonical_path])
                        for s_src, s_dst in move_and_rename_subtitles(kpath, canonical_path, subs):
                            moves.append([s_src, s_dst])
                if action == "delete":
                    for folder in {f["folder"] for f in files if f["folder"] != primary_folder}:
                        self._remove_archive_metadata(folder)
                    deleted.append(code)
                else:
                    # 次资料夹剩余内容（其他分段、元数据、extrafanart 等）全部并入主夹
                    for folder in {f["folder"] for f in files if f["folder"] != primary_folder}:
                        moves.extend(self._move_folder_contents(folder, primary_folder))
                        touched_parents.add(folder)
                    # 沿用既有 per-code 撤销日志，追加搬移记录（搬移可撤销；merge 的删除部分不可）
                    journal = undo_journal.load(code) or {
                        "code": code, "file_path": primary["path"],
                        "target_folder": primary_folder, "moves": []}
                    journal["target_folder"] = primary_folder
                    journal["moves"] = list(journal.get("moves", [])) + moves
                    undo_journal.save(code, journal)
                    (merged if action == "merge" else kept).append(code)
            except Exception as e:
                errors.append(f"{code}: {e}")
        # 清掉清空后的次资料夹与其空演员父夹
        for folder in touched_parents:
            remove_empty_dir(folder)
        clean_empty_parent_dirs(touched_parents)
        return merged, kept, deleted, errors

    def start_scraping(self):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return

        # 确保默认输出目录按需创建
        if output_dir == str(config.OUTPUT_DIR['root']):
            config.ensure_output_dirs()

        todo_files = []
        done_files = []
        for fp, info in self.task_files.items():
            if not info["code"]:
                continue
            if TS.is_running(info["status"]):
                continue
            if info["status"] in (TS.SCRAPED, TS.ORGANIZED):
                done_files.append(fp)
            else:
                todo_files.append(fp)

        if not todo_files and not done_files:
            QMessageBox.information(self.view, "提示", "列表中没有可以刮削的影片")
            return

        if not todo_files and done_files:
            reply = QMessageBox.question(
                self.view, "重新刮削提示",
                "所选影片均已刮削，是否重新刮削？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                todo_files = done_files
                # 用户明确要求重新刮削：绕过磁盘缓存拿新数据
                rescrape_confirmed = True
            else:
                return
        else:
            rescrape_confirmed = False

        proxies = self.get_active_proxies()
        for fp in todo_files:
            info = self.task_files[fp]
            info["status"] = TS.SCRAPING
            self.view.table.setItem(info["row"], 3, QTableWidgetItem(TS.SCRAPING))

            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=True,
                                 force_refresh=rescrape_confirmed)
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    def start_organizing(self):
        output_dir = self.view.path_input.text().strip()
        if not output_dir:
            QMessageBox.warning(self.view, "警告", "请先选择目标保存路径！")
            return

        # 确保默认输出目录按需创建
        if output_dir == str(config.OUTPUT_DIR['root']):
            config.ensure_output_dirs()

        todo_files = []
        done_files = []
        for fp, info in self.task_files.items():
            if not info["code"]:
                continue
            if info["status"] == TS.ORGANIZING:
                continue
            if TS.is_success(info["status"]):
                done_files.append(fp)
            else:
                todo_files.append(fp)

        if not todo_files and not done_files:
            QMessageBox.information(self.view, "提示", "列表中没有可以整理的视频")
            return

        if not todo_files and done_files:
            reply = QMessageBox.question(
                self.view, "重新整理提示",
                "所选影片均已整理成功，是否要重新整理？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                todo_files = done_files
            else:
                return

        # 冲突与虚拟任务预检
        resolution = self.pre_check_conflicts_and_prompt(todo_files, output_dir)
        if resolution is None:
            return  # 取消

        proxies = self.get_active_proxies()
        rename_tmpl = self.view.tmpl_input.text().strip()
        download_samples = self.view.chk_download_samples.isChecked()
        write_sub_tag = self.view.chk_subtitle_tag.isChecked()

        for fp in todo_files:
            info = self.task_files[fp]
            info["status"] = TS.ORGANIZING
            self.view.table.setItem(info["row"], 3, QTableWidgetItem(TS.ORGANIZING))

            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=False, 
                                 cached_detail=info["detail"], extra_files=info.get("extra_files", []),
                                 rename_template=rename_tmpl, download_samples=download_samples,
                                 write_subtitle_tag=write_sub_tag, conflict_resolution=resolution,
                                 apply_template_to_filename=self.view.chk_filename_template.isChecked(),
                                 merge_jable_tags=self.view.chk_jable_tags.isChecked())
            self.start_worker(worker)
        self.save_backup()
        self.apply_task_filter()

    # ================== 后台线程信号槽 ==================
    def on_worker_destroyed(self, worker):
        self.active_workers.discard(worker)
        fp = getattr(worker, 'file_path', None)
        if fp and self.running_scrape_workers.get(fp) == worker:
            self.running_scrape_workers.pop(fp, None)

    def on_worker_started(self, filepath):
        if filepath not in self.task_files:
            return
        info = self.task_files[filepath]
        row = info.get("row", -1)
        if row < 0 or row >= self.view.table.rowCount():
            return
        info["status"] = TS.STARTED
        try:
            self.view.table.removeCellWidget(row, 3)
            self.view.table.setItem(row, 3, QTableWidgetItem(TS.STARTED))
            self.save_backup()
            self.apply_task_filter()
        except Exception as e:
            log.error(f"Error on_worker_started: {e}")

    def on_worker_progress(self, filepath, message):
        if filepath not in self.task_files:
            return
        info = self.task_files[filepath]
        # 进度文案只进 progress_text，绝不覆盖 status——
        # 覆盖会让状态集合变成开放的自由文本，破坏过滤与恢复逻辑
        info["progress_text"] = message
        row = info.get("row", -1)
        if row < 0 or row >= self.view.table.rowCount():
            return
            
        import re
        match = re.search(r"\((\d+)/(\d+)\)", message)
        try:
            if match:
                current = int(match.group(1))
                total = int(match.group(2))
                
                widget = self.view.table.cellWidget(row, 3)
                if not widget:
                    self.view.table.setItem(row, 3, QTableWidgetItem(""))
                    widget = QWidget()
                    layout = QVBoxLayout(widget)
                    layout.setContentsMargins(5, 2, 5, 2)
                    layout.setSpacing(2)
                    
                    lbl = QLabel(message)
                    lbl.setStyleSheet("color: #1A1C2E; font-size: 11px; font-weight: normal; background-color: transparent;")
                    lbl.setObjectName("ProgressLabel")
                    
                    bar = QProgressBar()
                    bar.setObjectName("ProgressBar")
                    bar.setRange(0, total)
                    bar.setValue(current)
                    bar.setTextVisible(False)
                    bar.setStyleSheet("""
                        QProgressBar {
                            border: 1px solid #E5EAF2;
                            border-radius: 3px;
                            background-color: #F0F2F5;
                            height: 6px;
                        }
                        QProgressBar::chunk {
                            background-color: #FF5924;
                            border-radius: 2px;
                        }
                    """)
                    
                    layout.addWidget(lbl)
                    layout.addWidget(bar)
                    widget.setLayout(layout)
                    self.view.table.setCellWidget(row, 3, widget)
                else:
                    lbl = widget.findChild(QLabel, "ProgressLabel")
                    bar = widget.findChild(QProgressBar, "ProgressBar")
                    if lbl:
                        lbl.setText(message)
                    if bar:
                        bar.setRange(0, total)
                        bar.setValue(current)
            else:
                self.view.table.removeCellWidget(row, 3)
                self.view.table.setItem(row, 3, QTableWidgetItem(message))
        except Exception as e:
            log.error(f"Error on_worker_progress: {e}")

    def on_worker_preview_loaded(self, filepath, detail):
        if filepath not in self.task_files:
            return
        self.task_files[filepath]["detail"] = detail
        
        self.save_backup()

        selected_ranges = self.view.table.selectedRanges()
        if selected_ranges:
            current_row = selected_ranges[0].topRow()
            row = self.task_files[filepath].get("row", -1)
            if row == current_row and 0 <= row < self.view.table.rowCount():
                try:
                    self.show_preview_details(detail, filepath)
                except Exception as e:
                    log.error(f"Error show_preview_details in preview_loaded: {e}")

    def on_worker_finished(self, filepath, status):
        if filepath not in self.task_files:
            return
        info = self.task_files[filepath]
        row = info.get("row", -1)
        if 0 <= row < self.view.table.rowCount():
            try:
                self.view.table.removeCellWidget(row, 3)
                info.pop("progress_text", None)
                if status == "success":
                    info["status"] = TS.ORGANIZED
                    self.view.table.setItem(row, 3, QTableWidgetItem(TS.display_text(TS.ORGANIZED)))
                    
                    selected_ranges = self.view.table.selectedRanges()
                    if selected_ranges and selected_ranges[0].topRow() == row:
                        detail = info["detail"]
                        self.show_preview_details(detail, filepath, loaded_local=True)
                    
                    if not filepath.startswith("__virtual__:"):
                        parent_dir = os.path.dirname(filepath)
                        self.processed_parent_dirs.add(parent_dir)
                        # 联动分段文件目录
                        for extra_f in info.get("extra_files", []):
                            self.processed_parent_dirs.add(os.path.dirname(extra_f))
                elif status == "scrape_success":
                    info["status"] = TS.SCRAPED
                    self.view.table.setItem(row, 3, QTableWidgetItem(TS.SCRAPED))
                    
                    selected_ranges = self.view.table.selectedRanges()
                    if selected_ranges and selected_ranges[0].topRow() == row:
                        detail = info["detail"]
                        self.show_preview_details(detail, filepath, loaded_local=False)
                elif status == "cancelled":
                    info["status"] = TS.CANCELLED
                    self.view.table.setItem(row, 3, QTableWidgetItem(TS.CANCELLED))
                else:
                    info["status"] = TS.failed(status)
                    self.view.table.setItem(row, 3, QTableWidgetItem(TS.display_text(info["status"])))
                
                self.save_backup()
                self.apply_task_filter()
            except Exception as e:
                log.error(f"Error updating UI in on_worker_finished: {e}")

        # 检查是否所有正在执行的任务都已执行完毕
        all_done = True
        for fp, t_info in self.task_files.items():
            if TS.is_running(t_info.get("status", "")):
                all_done = False
                break

        if all_done and self.processed_parent_dirs:
            # 延迟到事件循环下一拍再弹框：on_worker_finished 内直接 exec 模态框
            # 会开局部事件循环，期间其他 worker 的 finished 信号导致本函数重入、双弹框
            QTimer.singleShot(0, self._prompt_cleanup_empty_dirs)

    def _prompt_cleanup_empty_dirs(self):
        if self._cleanup_prompt_showing or not self.processed_parent_dirs:
            return
        self._cleanup_prompt_showing = True
        try:
            empty_dirs = clean_empty_parent_dirs(self.processed_parent_dirs)
            if empty_dirs:
                dir_list_str = "\n".join(empty_dirs)
                reply = QMessageBox.question(
                    self.view,
                    "清理空文件夹",
                    f"以下原视频所在的文件夹在整理后已变为空，是否删除它们？\n\n{dir_list_str}",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No
                )
                if reply == QMessageBox.StandardButton.Yes:
                    # 只删真空目录（rmdir），确认期间新写入的文件会让删除自然失败
                    for pdir in empty_dirs:
                        remove_empty_dir(pdir)
            self.processed_parent_dirs.clear()
            self.save_backup()
        finally:
            self._cleanup_prompt_showing = False

    def handle_selection_changed(self):
        selected_ranges = self.view.table.selectedRanges()
        if not selected_ranges:
            self.reset_preview_panel()
            return
            
        row = self.view.table.currentRow()
        if row < 0:
            row = selected_ranges[0].topRow()
        filepath = self._fp_by_row(row)
        info = self.task_files.get(filepath) if filepath else None

        if not filepath or not info:
            self.reset_preview_panel()
            return

        detail = info["detail"]
        if detail:
            is_success = TS.is_success(info["status"])
            self.show_preview_details(detail, filepath, loaded_local=is_success)
        else:
            self.reset_preview_panel()
            self.view.lbl_info_title.setText(
                f"<div style='margin-top: 10px;'>"
                f"  <span style='color: #748297; font-size: 11px; font-weight: bold; background-color: #F0F2F5; padding: 2px 6px; border-radius: 3px;'>本地影片</span>"
                f"  <div style='color: #1A1C2E; font-size: 13px; font-weight: bold; margin-top: 6px; line-height: 1.35;'>{os.path.basename(filepath)}</div>"
                f"</div>"
            )
            self.view.lbl_info_details.setText(f"当前状态: {info['status']}\n完整路径: {filepath}")

    def show_preview_details(self, detail: dict, filepath: str, loaded_local: bool = False):
        self.current_preview_filepath = filepath
        code = detail.get("code", "")
        title = detail.get("title", "")
        self.view.lbl_info_title.setText(
            f"<div style='margin-top: 10px;'>"
            f"  <span style='color: #FF5924; font-size: 11px; font-weight: bold; background-color: #FFF1F1; padding: 3px 10px; border-radius: 12px; border: 1.5px solid #FF5924;'>{code}</span>"
            f"  <div style='color: #1A1C2E; font-family: Lora, Georgia, serif; font-style: italic; font-size: 15px; font-weight: 500; margin-top: 10px; line-height: 1.35;'>{title}</div>"
            f"</div>"
        )

        actors_str = ", ".join(detail.get("actors", [])) or "无"
        studio_str = detail.get("series", "") or detail.get("maker", "") or detail.get("publisher", "") or "无"
        date_str = detail.get("date", "") or "无"
        
        info_details_text = (
            f"片商: {studio_str}\n"
            f"发行日期: {date_str}\n"
            f"演员: {actors_str}\n\n"
        )
        if not filepath.startswith("__virtual__:"):
            if loaded_local:
                output_dir = self.view.path_input.text().strip()
                tmpl = self.view.tmpl_input.text().strip()
                target_folder = format_target_path(tmpl, output_dir, code, detail)
                info_details_text += f"整理后路径: {target_folder}\n\n"
            else:
                info_details_text += f"原文件路径: {filepath}\n\n"
                # 显示附加的分段信息
                extra_files = self.task_files[filepath].get("extra_files", [])
                if extra_files:
                    info_details_text += f"包含其他分段 ({len(extra_files)}个):\n"
                    for ext_f in extra_files:
                        info_details_text += f"  - {os.path.basename(ext_f)}\n"
                    info_details_text += "\n"
            
        info_details_text += f"标签: {', '.join(detail.get('tags', []))}"
        self.view.lbl_info_details.setText(info_details_text)

        # 渲染磁力表格
        self.view.table_magnet.setSortingEnabled(False)
        self.view.table_magnet.setRowCount(0)
        
        magnets = detail.get("magnets", [])
        import re
        for mag in magnets:
            row = self.view.table_magnet.rowCount()
            self.view.table_magnet.insertRow(row)

            magnet_link = mag.get("magnet") or mag.get("link") or ""

            if "magnet" in mag:
                size_text = mag.get("size_text") or "未知大小"
                date_match = re.search(r'\d{4}-\d{2}-\d{2}', size_text)
                if date_match:
                    d_str = date_match.group(0)
                    size_str = size_text.replace(d_str, "").strip(", ")
                else:
                    d_str = "-"
                    size_str = size_text
                size_mb = mag.get("size_mb") or self._parse_size_mb(size_str)
            else:
                size_str = mag.get("size") or "未知大小"
                d_str = mag.get("share_date") or "-"
                size_mb = self._parse_size_mb(size_str)

            size_item = SortableTableWidgetItem(size_str, size_mb)
            size_item.setFlags(size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.view.table_magnet.setItem(row, 0, size_item)

            date_item = SortableTableWidgetItem(d_str, d_str)
            date_item.setFlags(date_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            date_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.view.table_magnet.setItem(row, 1, date_item)

            # 用 QWidget 容器包裹按钮，在 macOS 下避免原生按钮强制白化遮罩并行内限制大小
            container = QWidget()
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

            btn_copy = QPushButton("复制")
            btn_copy.setObjectName("CopyMagnetBtn")
            btn_copy.setStyleSheet("""
                QPushButton {
                    background-color: #FF5924;
                    color: #FFFFFF;
                    border: 1px solid #FF5924;
                    border-radius: 6px;
                    padding: 3px 8px;
                    font-size: 11px;
                    font-weight: bold;
                    min-width: 44px;
                }
                QPushButton:hover {
                    background-color: #FF8550;
                    border-color: #FF8550;
                }
                QPushButton:pressed {
                    background-color: #E04414;
                    border-color: #E04414;
                }
            """)
            btn_copy.clicked.connect(lambda checked=False, link=magnet_link: self.copy_to_clipboard(link))
            layout.addWidget(btn_copy)
            self.view.table_magnet.setCellWidget(row, 2, container)

        self.view.table_magnet.sortByColumn(0, Qt.SortOrder.DescendingOrder)
        self.view.table_magnet.setSortingEnabled(True)

        # 渲染海报图片
        poster_loaded = False
        w, h = self.view.lbl_cover.width(), self.view.lbl_cover.height()

        if loaded_local:
            output_dir = self.view.path_input.text().strip()
            tmpl = self.view.tmpl_input.text().strip()
            local_poster_path = os.path.join(format_target_path(tmpl, output_dir, code, detail), "poster.jpg")
            
            # key 需含檔案 mtime：重新刮削覆寫 poster.jpg 後，舊縮圖才不會殘留
            try:
                poster_mtime = os.path.getmtime(local_poster_path)
            except OSError:
                poster_mtime = None
            cache_key = (local_poster_path, poster_mtime, w, h)
            if cache_key in self.pixmap_cache:
                self.view.lbl_cover.setPixmap(self.pixmap_cache[cache_key])
                poster_loaded = True
            elif poster_mtime is not None:
                pixmap = QPixmap(local_poster_path)
                if not pixmap.isNull():
                    scaled_pixmap = pixmap.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                    self._cache_pixmap(cache_key, scaled_pixmap)
                    self.view.lbl_cover.setPixmap(scaled_pixmap)
                    poster_loaded = True

        if not poster_loaded:
            cover_url = detail.get("cover_url")
            if cover_url:
                cache_key = (cover_url, w, h)
                if cache_key in self.pixmap_cache:
                    self.view.lbl_cover.setPixmap(self.pixmap_cache[cache_key])
                    poster_loaded = True
                else:
                    self.view.lbl_cover.setText("正在加载海报...")
                    self._start_image_worker(filepath, cover_url, is_poster=True)
                    poster_loaded = True
            
            if not poster_loaded:
                self.view.lbl_cover.setText("暂无封面")

        # 清空剧照 samples_layout
        if hasattr(self.view, "samples_layout"):
            while self.view.samples_layout.count():
                item = self.view.samples_layout.takeAt(0)
                widget = item.widget()
                if widget:
                    widget.deleteLater()

        # 渲染剧照样品预览
        if loaded_local:
            output_dir = self.view.path_input.text().strip()
            tmpl = self.view.tmpl_input.text().strip()
            local_folder = format_target_path(tmpl, output_dir, code, detail)
            local_extrafanart_dir = os.path.join(local_folder, "extrafanart")
            
            if os.path.exists(local_extrafanart_dir):
                for file_name in sorted(os.listdir(local_extrafanart_dir)):
                    if file_name.lower().endswith(('.jpg', '.jpeg', '.png')):
                        full_img_path = os.path.join(local_extrafanart_dir, file_name)
                        
                        cache_key = (full_img_path, 90)
                        lbl = ClickableLabel()
                        lbl.setCursor(Qt.CursorShape.PointingHandCursor)
                        
                        if cache_key in self.pixmap_cache:
                            lbl.setPixmap(self.pixmap_cache[cache_key])
                            lbl.pixmap_data = QPixmap(full_img_path)
                        else:
                            pix = QPixmap(full_img_path)
                            if not pix.isNull():
                                scaled_pix = pix.scaledToHeight(90, Qt.TransformationMode.SmoothTransformation)
                                self._cache_pixmap(cache_key, scaled_pix)
                                lbl.setPixmap(scaled_pix)
                                lbl.pixmap_data = pix
                        
                        lbl.clicked.connect(self.show_zoomed_image)
                        self.view.samples_layout.addWidget(lbl)
        else:
            thumbnails = detail.get("thumbnail_images", [])
            if thumbnails:
                urls_to_load = thumbnails[1:] if len(thumbnails) > 1 else thumbnails
                for url in urls_to_load:
                    cache_key = (url, 90)
                    if cache_key in self.pixmap_cache:
                        lbl = ClickableLabel()
                        lbl.setCursor(Qt.CursorShape.PointingHandCursor)
                        lbl.setPixmap(self.pixmap_cache[cache_key])
                        
                        raw_key = (url, "raw")
                        if raw_key in self.pixmap_cache:
                            lbl.pixmap_data = self.pixmap_cache[raw_key]
                        else:
                            lbl.pixmap_data = self.pixmap_cache[cache_key]
                            
                        lbl.clicked.connect(self.show_zoomed_image)
                        self.view.samples_layout.addWidget(lbl)
                    else:
                        self._start_image_worker(filepath, url, is_poster=False)

    def on_network_image_loaded(self, filepath, url, data, is_poster):
        self._pending_image_urls.discard((filepath, url))
        if self.current_preview_filepath == filepath:
            pix = QPixmap()
            pix.loadFromData(data)
            if not pix.isNull():
                if is_poster:
                    w, h = self.view.lbl_cover.width(), self.view.lbl_cover.height()
                    scaled_pix = pix.scaled(w, h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                    self._cache_pixmap((url, w, h), scaled_pix)
                    self.view.lbl_cover.setPixmap(scaled_pix)
                else:
                    h_target = 90
                    cache_key = (url, h_target)
                    raw_key = (url, "raw")

                    # 缓存里已有说明该 URL 的剧照标签已渲染过（并发 worker / 切回视图），避免重复添加
                    if cache_key in self.pixmap_cache:
                        return

                    self._cache_pixmap(raw_key, pix)
                    scaled_pix = pix.scaledToHeight(h_target, Qt.TransformationMode.SmoothTransformation)
                    self._cache_pixmap(cache_key, scaled_pix)

                    lbl = ClickableLabel()
                    lbl.setCursor(Qt.CursorShape.PointingHandCursor)
                    lbl.setPixmap(scaled_pix)
                    lbl.pixmap_data = pix
                    lbl.clicked.connect(self.show_zoomed_image)
                    self.view.samples_layout.addWidget(lbl)

    def show_zoomed_image(self, clicked_label):
        pixmaps = []
        current_index = 0
        if hasattr(self.view, "samples_layout"):
            for i in range(self.view.samples_layout.count()):
                widget = self.view.samples_layout.itemAt(i).widget()
                if isinstance(widget, ClickableLabel) and widget.pixmap_data:
                    pixmaps.append(widget.pixmap_data)
                    if widget == clicked_label:
                        current_index = len(pixmaps) - 1

        if pixmaps:
            dialog = PhotoDialog(pixmaps, current_index, self.view)
            dialog.exec()

    def reset_preview_panel(self):
        self.view.lbl_cover.setText("选择影片以预览海报")
        self.view.lbl_cover.setPixmap(QPixmap())
        self.view.lbl_info_title.setText(
            "<div style='margin-top: 10px; color: #8E8E93; font-size: 13px; font-weight: bold;'>影片番号与标题</div>"
        )
        self.view.lbl_info_details.setText("制片商: -\n发行日期: -\n演员: -")
        self.view.table_magnet.setRowCount(0)
        
        if hasattr(self.view, "samples_layout"):
            while self.view.samples_layout.count():
                item = self.view.samples_layout.takeAt(0)
                widget = item.widget()
                if widget:
                    widget.deleteLater()

    def _parse_size_mb(self, size_str) -> float:
        if not size_str:
            return 0.0
        import re
        s = size_str.upper().strip()
        match = re.match(r'^(\d+(?:\.\d+)?)\s*(GB|MB|KB|B|G|M|K)?', s)
        if not match:
            return 0.0
        num = float(match.group(1))
        unit = match.group(2)
        if unit in ('GB', 'G'):
            return num * 1024.0
        elif unit in ('MB', 'M'):
            return num
        elif unit in ('KB', 'K'):
            return num / 1024.0
        elif unit == 'B':
            return num / (1024.0 * 1024.0)
        return num

    def test_proxy_connection(self):
        proxy = self.view.proxy_input.text().strip()
        self.view.lbl_proxy_status.setText("正在测试连接...")
        self.view.lbl_proxy_status.setStyleSheet("color: #E5C158;")
        self.view.btn_test_proxy.setEnabled(False)

        worker = ProxyTestWorker(proxy)

        def on_test_finished(success, msg):
            self.view.lbl_proxy_status.setText(msg)
            if success:
                self.view.lbl_proxy_status.setStyleSheet("color: #34C759;")
            else:
                self.view.lbl_proxy_status.setStyleSheet("color: #FF453A;")
            self.view.btn_test_proxy.setEnabled(True)

        worker.signals.finished.connect(on_test_finished)
        self.thread_pool.start(worker)

    @staticmethod
    def _cookie_text_to_dict(cookie_str: str) -> dict:
        """Cookie 欄位文字 → dict。

        支援「k=v; k2=v2」整串格式；不含 '=' 的純值（直接貼 _jdb_session 的值）
        視為 _jdb_session，與搜尋列的解析行為一致。
        """
        from gui.image_loader import _parse_cookie_string
        cookies_dict = _parse_cookie_string(cookie_str)
        if not cookies_dict and str(cookie_str or '').strip():
            cookies_dict = {"_jdb_session": str(cookie_str).strip()}
        return cookies_dict

    def load_cookie_config(self):
        cookie_path = config.COOKIE_FILE
        if os.path.exists(cookie_path):
            try:
                with open(cookie_path, 'r', encoding='utf-8') as f:
                    cookies_data = json.load(f)
                    cookie_str = "; ".join([f"{k}={v}" for k, v in cookies_data.items()])
                    self.view.cookie_input.setText(cookie_str)
            except:
                pass

    def save_cookie_config(self):
        cookie_str = self.view.cookie_input.text().strip()
        if not cookie_str:
            QMessageBox.information(self.view, "提示", "Cookie 为空")
            return

        cookies_dict = self._cookie_text_to_dict(cookie_str)
        if not cookies_dict:
            QMessageBox.warning(self.view, "錯誤", "Cookie 無法解析：請貼上 k=v; 格式，或 _jdb_session 的值")
            return

        cookie_path = config.COOKIE_FILE
        try:
            with open(cookie_path, 'w', encoding='utf-8') as f:
                json.dump(cookies_dict, f, indent=2)
            QMessageBox.information(self.view, "成功", "Cookie 已成功保存至本地 cookies.json")
        except Exception as e:
            QMessageBox.critical(self.view, "错误", f"Cookie 保存失败: {e}")

    def auto_save_cookie_config(self):
        cookie_str = self.view.cookie_input.text().strip()
        # 欄位清空才存空字典；有內容但解析不到 k=v 時以 _jdb_session 兜底，
        # 避免純值輸入被存成 {}（曾導致 Cookie「重啟後沒有保存」）
        cookies_dict = self._cookie_text_to_dict(cookie_str) if cookie_str else {}

        cookie_path = config.COOKIE_FILE
        try:
            with open(cookie_path, 'w', encoding='utf-8') as f:
                json.dump(cookies_dict, f, indent=2)
        except Exception as e:
            log.error(f"自动保存 Cookie 失败: {e}")

    def clear_detail_cache(self):
        """清除刮削磁碟快取：預設只清清單內番號，清單空則詢問是否全清。"""
        codes = sorted({info["code"].upper() for info in self.task_files.values() if info.get("code")})
        if not codes:
            reply = QMessageBox.question(
                self.view, "清除快取",
                "清單內沒有可對應的番號。\n要清除【全部】刮削快取嗎？\n清除後重新刮削將直接連線抓取最新資料。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply == QMessageBox.StandardButton.Yes:
                n = detail_cache.clear()
                QMessageBox.information(self.view, "清除快取", f"已清除全部刮削快取，共 {n} 筆。")
            return

        reply = QMessageBox.question(
            self.view, "清除快取",
            f"要清除清單內 {len(codes)} 個番號的刮削快取嗎？\n清除後重新刮削將直接連線抓取最新資料。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            n = detail_cache.clear(codes)
            QMessageBox.information(self.view, "清除快取", f"已清除 {n} 筆刮削快取（{len(codes)} 個番號）。")

    def rescrape_selected_fresh(self, file_paths):
        """右鍵重新刮削：先清除這些番號的磁碟快取，再強制重刮（force_refresh=True）。"""
        targets = []
        for fp in file_paths:
            info = self.task_files.get(fp)
            if not info or not info["code"] or TS.is_running(info["status"]):
                continue
            targets.append(fp)
        if not targets:
            return

        codes = sorted({self.task_files[fp]["code"].upper() for fp in targets})
        cleared = detail_cache.clear(codes)

        output_dir = self.view.path_input.text().strip()
        proxies = self.get_active_proxies()
        for fp in targets:
            info = self.task_files[fp]
            info["status"] = TS.SCRAPING
            self.view.table.setItem(info["row"], 3, QTableWidgetItem(TS.SCRAPING))
            worker = ScrapeWorker(fp, info["code"], output_dir, "javdb", proxies, only_scrape=True,
                                  force_refresh=True)
            self.start_worker(worker)
        log.info(f"清除快取 {cleared} 筆後強制重刮 {len(targets)} 個任務")
        self.save_backup()
        self.apply_task_filter()

    def retry_failed_tasks(self):
        # 按失败阶段分别重试：有 detail 说明刮削已成功、失败发生在整理阶段。
        # 只重试失败项本身，不把列表里其他等待中的任务一并带上。
        scrape_fps = []
        organize_fps = []
        for fp, info in self.task_files.items():
            status = info.get("status", "")
            if TS.is_failed(status):
                info["status"] = TS.WAITING
                row = info["row"]
                status_item = self.view.table.item(row, 3)
                if status_item:
                    status_item.setText(TS.WAITING)
                (organize_fps if info.get("detail") else scrape_fps).append(fp)

        if not scrape_fps and not organize_fps:
            QMessageBox.information(self.view, "提示", "列表中没有失败的任务需要重试")
            return

        self.save_backup()
        if scrape_fps:
            self.scrape_multiple_tasks(scrape_fps)
        if organize_fps:
            self.organize_multiple_tasks(organize_fps)
        self.apply_task_filter()

    def copy_to_clipboard(self, text):
        if text:
            clipboard = QGuiApplication.clipboard()
            clipboard.setText(text)
            QMessageBox.information(self.view, "提示", "磁力链接已成功复制到剪贴板！")
