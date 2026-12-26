"""JABLE (jable.tv) 輔助來源：補充動作標籤（中出/白虎/熟女 等）與演員名單，
並在 JAVDB/JAV321 都拿不到資料時充當最後備援的完整資訊來源。

JAVDB 的標籤偏官方分類（單体作品/高清 等），JABLE 的動作標籤更齊全；
刮削後將兩來源去重合併。抓取失敗一律靜默回空，不影響主流程。
"""
import re

from lib.ca_bundle import CALocalSession, prepare_local_ca_bundle
from lib.logger import get_logger

log = get_logger(__name__)

JABLE_BASE_URL = "https://jable.tv"


def fetch_jable_page_data(code: str, proxies: dict = None, timeout: int = 10) -> dict:
    """抓取 jable.tv 影片頁，一次取回標籤、女優、標題與封面；失敗回傳空 dict。

    演員為空的影片靠 JABLE 補齊（JAV321 對大量冷門片沒有演員欄位）；
    JAVDB/JAV321 全數失敗時（登入頁/限流）也靠本函式取得完整基本資訊。
    """
    normalized = str(code or "").strip().lower()
    if not normalized:
        return {}
    try:
        from bs4 import BeautifulSoup
        session = CALocalSession(impersonate="chrome120", ca_bundle=prepare_local_ca_bundle())
        session.headers.update({"Accept-Language": "zh-TW,zh;q=0.9"})
        r = session.get(f"{JABLE_BASE_URL}/videos/{normalized}/", proxies=proxies, timeout=timeout)
        if r.status_code != 200:
            return {}
        soup = BeautifulSoup(r.text, "lxml")
        tags = []
        for a in soup.select(".tags a"):
            name = a.get_text(strip=True)
            if name and name not in tags:
                tags.append(name)
        # 標題：h4.title 為主（無站名後綴）；JABLE 標題自帶番號前綴，去掉避免
        # 與 {code} 樣板重複（ADN-462 ADN-462 義父の…）
        title = ""
        node = soup.select_one("h4.title") or soup.select_one("title")
        if node:
            title = node.get_text(" ", strip=True)
            title = re.sub(r"\s*-\s*Jable.*$", "", title, flags=re.I).strip()
            title = re.sub(r"^[A-Za-z]{2,10}[-_ ]?\d+\s*", "", title).strip()
        cover = ""
        meta = soup.select_one('meta[property="og:image"]')
        if meta:
            cover = str(meta.get("content") or "").strip()
        return {"tags": tags, "actors": _extract_jable_actors(soup),
                "title": title, "cover_url": cover}
    except Exception as e:
        log.debug(f"[JABLE] 頁面抓取失敗 {code}: {e}")
        return {}


def _extract_jable_actors(soup) -> list:
    """由影片頁擷取女優名單。

    jable 實測兩種晶片：演員連結都是 <a class="model" href="…/models/<slug>/">，
    完整名稱一律在內層元素的 tooltip title 屬性——
      有頭像： <img class="avatar" title="夏目彩春">            （ADN-463）
      無頭像： <span class="placeholder" title="三宮つばき">三</span>（ADN-462，圓圈只顯示首字）
    導覽列「👩 按女優」是分類根連結（無 model class、href 以 /models/ 結尾），
    一律排除。整頁實測僅 2 個 /models/ 連結（導覽 + 資訊面板演員），
    無相關影片區污染問題。
    """
    names = []
    nodes = soup.select("a.model[href*='/models/']") or soup.select("a[href*='/models/']")
    for a in nodes:
        if str(a.get("href", "")).rstrip("/").endswith("/models"):
            continue  # 「按女優」分類根連結
        node = a.select_one("[title]") or a.select_one("h6") or a
        name = (node.get("title") or node.get_text(strip=True) or "").strip()
        if not name or name in names or "全部" in name or "暫無" in name:
            continue
        names.append(name)
    return names


def fetch_jable_tags(code: str, proxies: dict = None, timeout: int = 10) -> list:
    """抓取 jable.tv 影片頁的標籤清單；失敗回傳空清單（相容既有呼叫）。"""
    return fetch_jable_page_data(code, proxies=proxies, timeout=timeout).get("tags", [])


def merge_actors(existing: list, extra: list) -> list:
    """去重合併演員：保留既有順序，僅附加新演員，剔除空值。"""
    merged = [str(a).strip() for a in (existing or []) if str(a).strip()]
    for actor in (extra or []):
        actor = str(actor).strip()
        if actor and actor not in merged:
            merged.append(actor)
    return merged


def merge_tags(existing: list, extra: list) -> list:
    """去重合併標籤：保留既有順序，僅附加新標籤，剔除空值。"""
    merged = [str(t).strip() for t in (existing or []) if str(t).strip()]
    for tag in (extra or []):
        tag = str(tag).strip()
        if tag and tag not in merged:
            merged.append(tag)
    return merged
