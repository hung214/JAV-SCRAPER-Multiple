# 🏷️ JAV SCRAPER

<div align="center">
  <p><b>高效能、多執行緒非同步 JAV 影片本地整理與元資料刮削利器</b></p>
  <p>
    <a href="#-開源授權"><img src="https://img.shields.io/badge/License-MIT-gold.svg" alt="License: MIT"></a>
    <img src="https://img.shields.io/badge/Python-3.9+-yellow.svg" alt="Python Version">
    <img src="https://img.shields.io/badge/Platform-macOS%20%7C%20Windows%20%7C%20Linux-blue.svg" alt="Platforms">
  </p>
</div>

---

## 📷 軟體截圖

![JAV SCRAPER 介面截圖](screenshot.png)

---

## 🚀 核心功能

1. **智慧番號識別與清洗**：
   * **廣告浮水印清洗**：自動識別並剔除檔案名稱中含有的發布站網址、網域、浮水印前綴（如 `hhd800.com@`、`www.xxx.net` 等），還原純淨番號。
   * **中文字幕標識**：智慧提取數字後緊跟 `C` / `c` 的字幕標識（如 `CESD194C` -> `CESD-194`），並在 NFO 中寫入中文字幕標籤。
   * **自動規範格式**：自動將番號中的小寫英文字母糾偏轉化為規範的大寫（如 `ipx-123` -> `IPX-123`）。

2. **多執行緒非同步秒級刮削**：
   * **介面零卡頓**：網路請求和磁碟 I/O 均在獨立的背景執行緒中執行，載入大圖自動非同步化，軟體介面始終保持極速流暢回應。
   * **多源自癒與災備降級**：首選 JAVDB 刮削，若網路逾時、風控 403 阻斷或無匹配影片，程式會自動降級切換至 `JAV321` 發起直連災備抓取，實現無感自癒。

3. **一鍵實體整理落盤**：
   * **人數分類 + 全體女優歸檔**：預設模板按 `儲存目標路徑/人數分類/全體女優/[番號] 標題/` 歸檔——首層先按女優人數建立資料夾（`0人(女優不詳)`、`1人`、`2人`、`3人`……），第二層為全體女優名，每位之間以空格分隔（如 `三上悠亚 明里紬`），多人作品完整顯示每位女優、不再只歸到第一位演員名下；♂ 男優一律不入列表、不影響人數。
   * **彈性命名模板**：歸檔模板支援變數 `{actor}`（第一女優）、`{actors}`（全體女優，空格連接）、`{actor_count}`（人數數字，無資料為 0）、`{actor_class}`（人數分類資料夾名）、`{studio}`（片商）、`{code}`（番號）、`{title}`（標題）、`{year}`（年份）、`{date}`（日期）。例如 `{actors}/{[code]} {title}` 可把同一女優組合的作品歸到同一資料夾，`{actor_class}/{[code]} {title}` 則只按人數分層。
   * **檔案名稱套用模板（可開關）**：整理首選項中勾選「視訊檔案名稱也套用命名模板」後，影片檔名會使用模板最後一級（如 `[ABC-123] 標題.mp4`，多分段自動附帶 `-CD1` 後綴）；取消勾選則保持純番號命名（`ABC-123.mp4`）。
   * **舊模板自動遷移**：升級時，若歸檔模板仍是歷代出廠預設（v2.3.2 的 `{actor}/{[code]} {title}` 或 v2.4.0 初版的 `{actor_class}/{actor}/{[code]} {title}`），將自動升級為最新預設模板；自訂過的模板原樣保留。
   * **跨磁碟/外接碟相容**：自動繞開跨掛載分割區、外接碟（如 exFAT/NTFS 格式）在移動檔案時由於 POSIX 權限寫入被拒導致的報錯，優先使用 `rename`，失敗時平滑降級為實體資料流複製與來源檔抹除組合，確保外接碟整理堅如磐石。

4. **Emby / Jellyfin 相容元資料**：
   * 自動生成標準的 Emby/Jellyfin 相容 `.nfo` 元資料 XML 檔案。
   * 自動下載 `poster.jpg` 封面，並開啟 8 執行緒高並發下載劇照樣本（Sample Photos）至 `extrafanart/` 目錄。

5. **極致便捷的互動設計**：
   * **雙擊自動重刮**：可直接在表格中雙擊番號進行手動修改，按下 Enter 儲存後，背景將立刻自動拉起二次非同步刮削。
   * **0 毫秒圖片快取**：部署高效能記憶體快取系統，縮放好的本地/網路海報和劇照一次載入後永久快取，上下切換列時 **0 毫秒秒開** 呈現，絕無重複讀取和昂貴的 CPU 縮放計算開銷。
   * **一鍵重試失敗任務**：對於因網路抖動、磁碟佔用等偶發報錯的任務，點擊 **「重試失敗」** 按鈕即可一鍵將其重歸佇列並重新投遞執行。
   * **資料夾智慧安全清理**：移動整理完成後，自動檢測已空的原父資料夾，並在確保非系統敏感目錄前提下，單次詢問並一鍵安全清理殘留空目錄（忽略 `.DS_Store` 等隱藏檔）。

---

## 📦 多版本 GUI 支援

本軟體提供兩種版本以適配不同使用者的需求：

### 1. Python 開發版 (跨平台)
* **適用平台**：macOS、Windows、Linux
* **執行方式**：安裝 Python 3.9+ 環境和依賴庫後，在終端機中直接執行入口腳本：
  ```bash
  python3 main.py
  ```
* **特點**：適合開發者與進階使用者，方便隨時進行二次重構和功能擴展。

### 2. macOS 獨立執行版 (免安裝 DMG)
* **適用平台**：Apple Silicon / Intel macOS 12+
* **取得方式**：到 [Releases](https://github.com/hung214/JAV-SCRAPER-Multiple/releases) 下載對應晶片的 DMG：Apple Silicon 選 `_macOS_arm64.dmg`，Intel 選 `_macOS_x86_64.dmg`。雙擊開啟後拖入「應用程式」資料夾即可使用。
* **特點**：**無需設定 Python 環境，零依賴，雙擊即用**。已在打包中設定了 CFBundle 描述資訊，完美適配 macOS 隱私權管理（支援文件、下載、桌面、網路共享卷/NAS 和行動硬碟的實體存取）。

### 3. Windows 獨立執行版 (.exe，免安裝綠色版)
* **適用平台**：Windows 10 / 11（64 位元）
* **取得方式**：到本倉庫的 [Releases](https://github.com/hung214/JAV-SCRAPER-Multiple/releases) 頁面下載 `JAV_SCRAPER_v<版本>_windows_x64.zip`，解壓後雙擊 `JAV SCRAPER.exe` 即可，**無需安裝 Python**。
* **首次執行提示**：程式未做程式碼簽章，SmartScreen 可能彈出「Windows 已保護你的電腦」，點擊「更多資訊 → 仍要執行」即可。
* **資料目錄**：設定、任務備份、日誌保存在 `%APPDATA%\JAV SCRAPER\`（日誌在其下 `logs\app.log`，回饋問題時可附上）。

---

## 🛠 快速開始 (Python 版本)

### 1. 安裝依賴
確保您的系統已安裝 Python 3.9+。在終端機中執行以下命令安裝必要的 GUI 框架和網路元件：
```bash
pip install -r requirements.txt
```

### 2. 啟動應用
在專案根目錄下直接執行主入口腳本：
```bash
python3 main.py
```

### 3. 一分鐘上手指南
1. **設定目標路徑**：點擊左下角 **「瀏覽並選擇路徑...」** 選定您希望歸檔到的硬碟根目錄（軟體會自動記住選擇，下次開啟無需重複設定）。
2. **填入 Cookie (建議必填)**：JAVDB 已將搜尋功能改為**需登入使用**，未登入時刮削會失敗並顯示「找不到番號」。請依下方 [🔑 登入 JAVDB](#-登入-javdbcookie-取得教學) 教學貼上 Cookie，輸入框內容會在輸入時自動靜默持久化。
3. **匯入影片**：
   * **方法 A**：將任意影片檔案或包含影片的資料夾，直接滑鼠拖入中部的虛線金邊提示區。
   * **方法 B**：點擊虛線提示區任一處，在彈出的檔案瀏覽器中多選影片匯入。
   * **方法 C (虛擬刮削)**：點擊 **「手動輸入番號...」** 直接新增無影片的虛擬任務，僅刮削元資料、海報與劇照樣本。
4. **即時刮削與編輯**：
   * 匯入影片後，背景會自動識別號碼並在背景執行緒池中**自動拉起多執行緒刮削**，秒級呈現場景細節。
   * 若提取不準確，可直接雙擊番號列，修改完成後按下 Enter，程式會**立刻自動為您拉起二次多執行緒刮削**。
5. **一鍵整理落盤**：
   * 點擊底部醒目的金色 **「執行整理落盤」** 按鈕，開始重新命名、移動並生成本地 `.nfo` 和圖片。
   * 整理成功後，點擊列表列，右下角將自適應回顯其**整理後實體絕對路徑**，方便快速定位和欣賞。
6. **重試失敗**：
   * 若個別任務因網路波動等原因報錯，點擊控制列的 **「重試失敗」** 按鈕即可一鍵重新投遞執行！

---

## 🔑 登入 JAVDB (Cookie 取得教學)

JAVDB 的**搜尋功能需要登入**：未登入時，搜尋請求會被導向登入頁，導致所有番號都「無法刮削到資料」（作品詳情頁則不受影響）。程式透過貼上 Cookie 的方式登入，關鍵是名為 **`_jdb_session`** 的 session cookie。

### 取得並貼上 Cookie

1. 用瀏覽器開啟 `https://javdb.com` 並**登入帳號**。
2. 按 **F12** 開啟開發者工具 → **Application**（應用程式）分頁 → 左側 **Cookies** → 點選 `https://javdb.com`。
3. 找到名稱為 **`_jdb_session`** 的那一列，複製它的**值**（一長串英數字元）。
   > 替代做法：安裝 [Cookie-Editor](https://chrome.google.com/webstore/detail/cookie-editor/hlkenndednhfkekhgcdicdfddnkalmdm) 擴充功能，在 javdb.com 頁面點擊圖示 → **Export** → **Header String**，整串複製。
4. 在軟體左側設定區，貼到 **「粘贴 JAVDB Cookie...」** 欄位（內容會自動存檔至本機 `cookies.json`，不會上傳）。
   * 可以只貼 `_jdb_session` 的值，或貼整串 cookie（如 `_jdb_session=xxx; over18=1; locale=zh`）皆可。
5. **重新啟動軟體** ⚠️ 刮削引擎的連線是在啟動時載入 Cookie 的，貼完不重啟不會生效。
6. 重啟後重新刮削即可。

### 常見問題

* **Cookie 失效**：Cookie 有期限。若某天明明 JAVDB 網頁查得到的番號卻刮削失敗，多半是 session 過期，重複上面步驟 1~5 換新的值即可。
* **備援平台**：JAVDB 刮削失敗時程式會自動降級改用 JAV321，但部分番號 JAV321 也沒有收錄，登入 JAVDB 仍是最完整的資料來源。

---

## 📦 編譯與打包

### 雲端自動建置（三平台一次出包）

倉庫內建 [`.github/workflows/build.yml`](.github/workflows/build.yml)，會並行產出：

| 產物 | 執行器 |
|---|---|
| `JAV_SCRAPER_v<版本>_windows_x64.zip` | windows-latest |
| `JAV_SCRAPER_v<版本>_macOS_arm64.dmg`（Apple Silicon） | macos-15 |
| `JAV_SCRAPER_v<版本>_macOS_x86_64.dmg`（Intel） | macos-15-intel |

每個平台都會先跑單元測試，再打包並冒煙啟動一次。觸發方式：
* **發布版**：修改 `config.py` 裡的 `APP_VERSION` 後推送 tag，三個包全部成功後自動建立 Release 並附上：
  ```bash
  git tag v2.4.0 && git push origin v2.4.0
  ```
  ⚠️ **注意**：推送 tag（以及手動 Run workflow、開 Pull Request）都會觸發 GitHub Actions 雲端建置並消耗 Actions 免費額度；只想本機打包時，請勿推送 tag，直接使用下方本機打包即可。
* **試建置**：GitHub 的 **Actions → Build → Run workflow**，產物在該次執行的 **Artifacts** 裡；Pull Request 也會自動建置。

### Windows 本機打包
在 Windows 上安裝 Python 3.10 ~ 3.12（64 位元，勾選 Add to PATH）後，雙擊或在終端機執行：
```bat
build_win.bat
```
腳本會自動安裝依賴與 PyInstaller，生成圖示，按 [`JAV_SCRAPER_win.spec`](JAV_SCRAPER_win.spec) 打包到 `dist\JAV SCRAPER\`，並壓縮出同名 zip。exe 的「內容 → 詳細資訊」中會顯示與 `config.APP_VERSION` 一致的版本號。

### macOS 本機打包 (生成 DMG)
在 macOS 本機終端機執行以下命令：
1. **編譯應用**：
   ```bash
   bash build_mac.sh
   ```
   該腳本會自動轉換生成 `.icns` 圖示並在 `dist/` 目錄下生成 `JAV SCRAPER.app` 應用程式。
2. **製作 DMG 安裝包**：
   ```bash
   bash build_dmg.sh
   ```
   打包成功後，可在 **`dist/`** 目錄下取得 **`JAV_SCRAPER_macOS.dmg`** 映像檔（可用環境變數 `DMG_NAME` 改名）。本機只能打出目前 CPU 架構的包。

---

## 🧪 開發者單元測試

`tests/` 覆蓋 javdb 解析層（HTML 結構快照）、番號提取、任務狀態機、持久化原子寫、限速器與磁碟快取。安裝 `pip install pytest` 後執行：
```bash
python3 -m pytest tests/ -v
```
解析層測試基於 `tests/fixtures/` 的頁面結構快照——javdb 改版導致 selector 失效時，測試會先於線上報錯暴露問題。

---

## 📄 開源授權

本專案基於 **[MIT License](LICENSE)** 協議開源。可免費用於個人本地娛樂或進行二次重構和優化。
