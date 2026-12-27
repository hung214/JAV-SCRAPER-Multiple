"""JABLE (jable.tv) 輔助來源：補充動作標籤（中出/白虎/熟女 等）與演員名單，
並在 JAVDB/JAV321 都拿不到資料時充當最後備援的完整資訊來源。

JAVDB 的標籤偏官方分類（單体作品/高清 等），JABLE 的動作標籤更齊全；
刮削後將兩來源去重合併。抓取失敗一律靜默回空，不影響主流程。
"""
import re
import threading

from lib.ca_bundle import CALocalSession, prepare_local_ca_bundle
from lib.logger import get_logger

log = get_logger(__name__)

JABLE_BASE_URL = "https://jable.tv"

# TLS 指紋 fallback 鏈：Cloudflare 會針對特定指紋（如 chrome120）出 JS 挑戰頁
# （"Just a moment..."，cf-mitigated: challenge），實測 safari17_0 可通過。
# 任一 profile 拿到 200 即採用；全數失敗回空（交由呼叫端統計/重試）。
IMPERSONATE_PROFILES = ("chrome120", "safari17_0", "chrome131")

# 批次補標籤加速：
# 1) 挑戰頁的通過 profile 是站點特性，記住後續請求直接從它開始（省一次白抓）。
# 2) session 以 (profile, proxy) 為 key 做 thread-local 快取，批次間重用 TLS 連線
#    （curl_cffi Session 非執行緒安全，故每執行緒各自持有一條）。
_profile_lock = threading.Lock()
_preferred_profile = None
_tls = threading.local()


def _get_session(profile: str, proxies: dict):
    key = (profile, tuple(sorted((proxies or {}).items())))
    cache = getattr(_tls, "sessions", None)
    if cache is None:
        cache = _tls.sessions = {}
    session = cache.get(key)
    if session is None:
        session = CALocalSession(impersonate=profile, ca_bundle=prepare_local_ca_bundle())
        session.headers.update({"Accept-Language": "zh-TW,zh;q=0.9"})
        cache[key] = session
    return session


def _drop_session(profile: str, proxies: dict):
    cache = getattr(_tls, "sessions", None)
    if cache:
        cache.pop((profile, tuple(sorted((proxies or {}).items()))), None)


def parse_jable_tags_html(html: str) -> list:
    """regex 輕量解析標籤區塊（免建整份 soup）；解析不出再由呼叫端走完整路徑。"""
    m = re.search(r'<div[^>]*class="[^"]*\btags\b[^"]*"[^>]*>(.*?)</div>', html, re.S)
    if not m:
        return []
    tags = []
    for name in re.findall(r'<a[^>]*>([^<]+)</a>', m.group(1)):
        name = name.strip()
        if name and name not in tags:
            tags.append(name)
    return tags

# JABLE 全站標籤詞庫（nav 目錄實測，8 大分類）。僅供對照與診斷（詞庫外標籤記 debug log），
# 不做硬過濾——實測存在詞庫外的標籤（如「直接開啪」），硬過濾會漏掉新標籤。
JABLE_TAG_CATEGORIES = {
    "衣著": ["過膝襪", "眼鏡娘", "兔女郎", "漁網", "水着", "肉絲", "婚紗", "黑絲", "獸耳",
             "和服", "運動裝", "女僕", "Cosplay", "校服", "旗袍", "絲襪", "吊帶襪"],
    "身材": ["白虎", "貧乳", "美尻", "紋身", "短髮", "嬌小", "軟體", "美腿", "少女", "巨乳",
             "熟女", "黑肉", "長身"],
    "交合": ["痙攣", "口交", "乳交", "腳交", "深喉", "接吻", "中出", "潮吹", "口爆", "肛交", "顏射"],
    "玩法": ["刑具", "綑綁", "凌辱", "瞬間插入", "痴女", "多P", "集團進犯", "調教", "一日十回",
             "按摩", "痴漢", "男M", "進犯", "泡姬", "3P", "放尿", "泥醉", "露出", "母乳"],
    "劇情": ["年齡差", "童貞", "時間停止", "NTR", "誘惑", "媚藥", "復仇", "催眠", "出軌", "偷拍",
             "下雨天", "巨漢", "親屬", "黑人", "醜男", "夫目前犯"],
    "角色": ["護士", "OL", "偶像", "醫生", "家政婦", "空姐", "未亡人", "搜查官", "球隊經理",
             "風俗娘", "主播", "家庭教師", "情侶", "逃犯", "人妻", "老師"],
    "地點": ["洗浴場", "泳池", "學校", "健身房", "汽車", "溫泉", "電車", "便利店", "圖書館",
             "處女", "廁所", "監獄", "魔鏡號"],
    "雜項": ["錄像", "綜藝", "感謝祭", "節日", "主題", "4小時以上", "處女作/引退作"],
}
JABLE_KNOWN_TAGS = {t for tags in JABLE_TAG_CATEGORIES.values() for t in tags}


def fetch_jable_page_data(code: str, proxies: dict = None, timeout: int = 10,
                          tags_only: bool = False) -> dict:
    """抓取 jable.tv 影片頁，一次取回標籤、女優、標題與封面；失敗回傳空 dict。

    演員為空的影片靠 JABLE 補齊（JAV321 對大量冷門片沒有演員欄位）；
    JAVDB/JAV321 全數失敗時（登入頁/限流）也靠本函式取得完整基本資訊。

    tags_only=True：批次補標籤用——regex 直接抽標籤（不建 soup、不取封面演員），
    版面變動咬不到時自動退回完整解析。配合通過指紋記憶與 thread-local session
    重用，批次併發時每碼省一次白抓與 TLS 交握。
    """
    global _preferred_profile
    normalized = str(code or "").strip().lower()
    if not normalized:
        return {}
    html = None
    try:
        with _profile_lock:
            preferred = _preferred_profile
        order = [p for p in IMPERSONATE_PROFILES if p != preferred]
        if preferred in IMPERSONATE_PROFILES:
            order.insert(0, preferred)
        url = f"{JABLE_BASE_URL}/videos/{normalized}/"
        for profile in order:
            for _retry in (1, 2):  # 連線層錯誤：丟棄快取 session 重建再試一次
                try:
                    session = _get_session(profile, proxies)
                    r = session.get(url, proxies=proxies, timeout=timeout)
                    if r.status_code == 200:
                        html = r.text
                        if profile != preferred:
                            with _profile_lock:
                                _preferred_profile = profile  # 記住可通過 CF 的指紋
                        break
                    if r.status_code == 404:  # 影片不存在：不必再試其他指紋
                        log.debug(f"[JABLE] {normalized} 不存在（404）")
                        return {}
                    body_low = (r.text or "")[:4000].lower()
                    if r.status_code == 429 or "1015" in body_low or "rate limit" in body_low:
                        # Cloudflare 1015／429：IP 已被暫時限流——換指紋也沒用，
                        # 立刻回報讓呼叫端熔斷冷卻，硬撞只會延長封鎖。
                        log.debug(f"[JABLE] {normalized} 被限流（{r.status_code}）")
                        return {"tags": [], "rate_limited": True}
                    log.debug(f"[JABLE] {normalized} 以 {profile} 取得 {r.status_code}")
                    break  # 挑戰頁：換指紋而非重建連線
                except Exception as e:
                    _drop_session(profile, proxies)
                    log.debug(f"[JABLE] {normalized} 以 {profile} 請求失敗: {e}")
            if html is not None:
                break
        if html is None:
            return {}
        if tags_only:
            tags = parse_jable_tags_html(html)
            if tags:
                unknown = [t for t in tags if t not in JABLE_KNOWN_TAGS]
                if unknown:
                    log.debug(f"[JABLE] 詞庫外標籤（不過濾，僅記錄）: {unknown}")
                return {"tags": tags}
            # 版面變動導致 regex 落空 → 繼續走完整解析
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "lxml")
        tags = []
        for a in soup.select(".tags a"):
            name = a.get_text(strip=True)
            if name and name not in tags:
                tags.append(name)
        unknown = [t for t in tags if t not in JABLE_KNOWN_TAGS]
        if unknown:
            log.debug(f"[JABLE] 詞庫外標籤（不過濾，僅記錄）: {unknown}")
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
