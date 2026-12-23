"""JABLE (jable.tv) 標籤輔助：為影片補充動作類標籤（中出/白虎/熟女 等）。

JAVDB 的標籤偏官方分類（單体作品/高清 等），JABLE 的動作標籤更齊全；
刮削後將兩來源去重合併。抓取失敗一律靜默回空清單，不影響主流程。
"""
from lib.ca_bundle import CALocalSession, prepare_local_ca_bundle
from lib.logger import get_logger

log = get_logger(__name__)

JABLE_BASE_URL = "https://jable.tv"


def fetch_jable_tags(code: str, proxies: dict = None, timeout: int = 10) -> list:
    """抓取 jable.tv 影片頁的標籤清單；失敗回傳空清單。"""
    normalized = str(code or "").strip().lower()
    if not normalized:
        return []
    try:
        from bs4 import BeautifulSoup
        session = CALocalSession(impersonate="chrome120", ca_bundle=prepare_local_ca_bundle())
        session.headers.update({"Accept-Language": "zh-TW,zh;q=0.9"})
        r = session.get(f"{JABLE_BASE_URL}/videos/{normalized}/", proxies=proxies, timeout=timeout)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "lxml")
        tags = []
        for a in soup.select(".tags a"):
            name = a.get_text(strip=True)
            if name and name not in tags:
                tags.append(name)
        return tags
    except Exception as e:
        log.debug(f"[JABLE] 標籤抓取失敗 {code}: {e}")
        return []


def merge_tags(existing: list, extra: list) -> list:
    """去重合併標籤：保留既有順序，僅附加新標籤，剔除空值。"""
    merged = [str(t).strip() for t in (existing or []) if str(t).strip()]
    for tag in (extra or []):
        tag = str(tag).strip()
        if tag and tag not in merged:
            merged.append(tag)
    return merged
