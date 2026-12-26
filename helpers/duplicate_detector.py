import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Optional
from lib.logger import get_logger

log = get_logger(__name__)

# 归档文件夹命名模式："[番号] 标题"，提取方括号内的番号
_CODE_PREFIX_RE = re.compile(r"^\[([^\]]+)\]")

# 扫描重复影片时认得的视频扩展名（与 controller.VIDEO_EXTENSIONS 一致）
VIDEO_EXTENSIONS = ('.mp4', '.mkv', '.avi', '.wmv', '.mov', '.flv', '.rmvb')


def build_organized_code_index(
    output_dir: str,
    cancel_check: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    max_workers: int = 16,
) -> dict:
    """
    单次遍历目标归档目录，返回 {番号大写: 归档文件夹路径} 索引。
    支持两级结构（演员/番号 或 扁平番号），供批量防重校验一次查完。

    网络盘（SMB/NFS）上每次 listdir/stat 都是一趟往返：
    用 scandir 免掉逐条目 stat，第二层用线程池并发扫，
    cancel_check 返回 True 时尽快放弃，progress(done, total) 报告二层扫描进度。
    """
    index = {}
    if not output_dir or not os.path.isdir(output_dir):
        return index

    cancelled = cancel_check or (lambda: False)
    actor_dirs = []
    try:
        with os.scandir(output_dir) as it:
            for entry in it:
                if cancelled():
                    return index
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                m = _CODE_PREFIX_RE.match(entry.name)
                if m:
                    # 扁平结构：根目录下直接是番号文件夹
                    index.setdefault(m.group(1).upper(), entry.path)
                else:
                    actor_dirs.append(entry.path)
    except OSError as e:
        log.error(f"检索重复归档文件夹异常: {e}")
        return index

    def scan_actor_dir(path):
        found = []
        try:
            with os.scandir(path) as it2:
                for entry in it2:
                    if cancelled():
                        break
                    try:
                        if not entry.is_dir():
                            continue
                    except OSError:
                        continue
                    m2 = _CODE_PREFIX_RE.match(entry.name)
                    if m2:
                        found.append((m2.group(1).upper(), entry.path))
        except OSError:
            pass
        return found

    total = len(actor_dirs)
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(scan_actor_dir, p) for p in actor_dirs]
        for future in as_completed(futures):
            if cancelled():
                for f in futures:
                    f.cancel()
                break
            done += 1
            if progress:
                progress(done, total)
            for code, path in future.result():
                index.setdefault(code, path)
    return index


# CD 分段后缀（与 scrape_worker 的多 CD 命名规则一致）：-CD1/-CD2/-A/-B
_CD_SUFFIX_RE = re.compile(r'[-_](cd\d+|[ab])$', re.IGNORECASE)
# 本工具的 _副本/_副本N 链式后缀
_COPY_SUFFIX_RE = re.compile(r'(_副本\d*)+$')


def _video_identity(video_path: str) -> str:
    """影片在番号内的分段身份：先剥 _副本 链再认 CD 后缀。

    IPX-858-CD2.mp4 → "CD2"；IPX-858-CD1_副本_副本.mp4 → "CD1"；
    CAWD-519.mp4 / CAWD-519_副本_副本.mp4 → ""（同一分段的多个副本）。
    CD 分段之间不算重复，同一分段的多份拷贝才算。
    """
    stem = os.path.splitext(os.path.basename(video_path))[0]
    stem = _COPY_SUFFIX_RE.sub('', stem)
    m = _CD_SUFFIX_RE.search(stem)
    return m.group(1).upper() if m else ""


def _video_code(video_path: str) -> str:
    """影片所属番号：所在归档文件夹的 [番号] 前缀优先，否则从文件名提取。"""
    folder_code = _CODE_PREFIX_RE.match(os.path.basename(os.path.dirname(video_path)))
    if folder_code:
        return folder_code.group(1).upper()
    # 本工具的 _副本/_副本N 后缀会让尾部数字后的 \b 字边界失效，
    # 提取番号前先剥掉；其余命名（CD 分段等）不受影响。
    name = re.sub(r'_副本\d*(?=\.[^.]+$)', '', os.path.basename(video_path))
    # 延迟导入避免模块加载顺序问题
    from lib.code_extractor import extract_code
    code = extract_code(name)
    return (code or "").upper()


def find_duplicate_video_groups(
    output_dir: str,
    cancel_check: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[int, int], None]] = None,
) -> dict:
    """
    递归扫描归档目录，按番号聚合视频文件，返回 {番号大写: [档案信息...]}，
    只保留文件数 ≥ 2 的组（即存在重复）。

    档案信息：{"path", "folder", "mtime", "size", "identity"}，按修改时间新→旧排序。
    番号归属：影片所在文件夹的 [番号] 前缀优先，其次从文件名提取；
    无法确定番号的文件不参与分组。
    重复判定到「分段」粒度：CD1/CD2（含 _副本 链后剥出的分段）视为不同身份，
    只有同一番号同一分段存在 ≥2 份拷贝才算重复。
    """
    groups: dict = {}
    if not output_dir or not os.path.isdir(output_dir):
        return groups

    cancelled = cancel_check or (lambda: False)
    total_files = 0
    for root, _dirs, files in os.walk(output_dir):
        if cancelled():
            return {}
        if progress:
            progress(total_files, 0)  # 走过的目录数由调用方以文件数近似呈现
        for name in files:
            if not name.lower().endswith(VIDEO_EXTENSIONS):
                continue
            path = os.path.join(root, name)
            code = _video_code(path)
            if not code:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            identity = _video_identity(path)
            groups.setdefault(code, {}).setdefault(identity, []).append({
                "path": path,
                "folder": root,
                "mtime": st.st_mtime,
                "size": st.st_size,
                "identity": identity,
            })
            total_files += 1

    if progress:
        progress(total_files, total_files)
    result = {}
    for code, ident_map in groups.items():
        dup_files = []
        for lst in ident_map.values():
            if len(lst) >= 2:
                dup_files.extend(lst)
        if dup_files:
            result[code] = sorted(dup_files, key=lambda f: f["mtime"], reverse=True)
    return result
