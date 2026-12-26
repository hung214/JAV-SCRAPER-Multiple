"""
按番号磁盘缓存刮削详情。

同一番号在 TTL 内重复刮削直接命中本地缓存，零网络请求——
既加速批量重跑，也降低出网频率与封禁风险。
"""
import json
import os
import re
import time

import config

CACHE_DIR = config.DATA_DIR / "detail_cache"
TTL_SECONDS = 7 * 86400  # 7 天：元数据基本不变，磁力/评分允许一周内滞后
# 解析规则变化后隔离旧缓存，避免继续使用误取的推荐影片标题。
# v3：演员解析改为只认女优（actor-female / ♀），旧缓存含男优名与空演员数据，全部作废。
# v4：修复打包版在网络盘上 curl 无法读取 CAfile（curl error 77）导致的失败降级缓存。
# v5：JAV321 降级结果改存 jav321 键位，作废曾写入 javdb 键位的空演员/降级数据。
CACHE_VERSION = 5


def _cache_path(platform: str, code: str):
    safe = re.sub(r'[^A-Za-z0-9_-]', '_', f"{platform}_{code.upper()}")
    return CACHE_DIR / f"v{CACHE_VERSION}_{safe}.json"


def get(platform: str, code: str):
    """命中且未过期返回 detail dict，否则返回 None。"""
    path = _cache_path(platform, code)
    try:
        if not path.exists():
            return None
        if time.time() - path.stat().st_mtime > TTL_SECONDS:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def put(platform: str, code: str, detail: dict):
    """写入缓存，失败静默（缓存不可用不应影响主流程）。"""
    if not detail:
        return
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _cache_path(platform, code)
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(detail, f, ensure_ascii=False)
        os.replace(tmp, path)
        # 同番号旧版本缓存立即清除（CACHE_VERSION 升级后旧数据不再可用）
        try:
            safe = re.sub(r'[^A-Za-z0-9_-]', '_', f"{platform}_{code.upper()}")
            for old in CACHE_DIR.glob(f"*_{safe}.json"):
                if old != path:
                    old.unlink(missing_ok=True)
        except Exception:
            pass
    except Exception:
        pass


def clear(codes=None):
    """清除磁盘缓存，返回实际删除的条数。

    codes=None：清除全部快取。
    codes 为番号集合/列表：只清除这些番号的所有平台键位（javdb/jav321 等）。
    """
    try:
        if not CACHE_DIR.exists():
            return 0
        if codes is None:
            count = 0
            for f in CACHE_DIR.glob("*.json"):
                try:
                    f.unlink()
                    count += 1
                except OSError:
                    pass
            return count
        count = 0
        for code in codes:
            safe = re.sub(r'[^A-Za-z0-9_-]', '_', str(code).upper())
            for f in CACHE_DIR.glob(f"*_{safe}.json"):
                try:
                    f.unlink()
                    count += 1
                except OSError:
                    pass
        return count
    except Exception:
        return 0
