import os
import re
import sys

# Windows 保留设备名：即使加了扩展名（如 "CON.txt"）也不能作为文件/目录名
_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

# Windows 经典 MAX_PATH 为 260；留出文件名（如 ABC-123-CD1.mp4 / extrafanart/fanart10.jpg）的余量
_WIN_MAX_DIR_LEN = 200

# 文件名/末级目录的最大安全长度（防超出系统限制）
_MAX_NAME_LEN = 80

# 默认归档模板：首层按演员人数分夹（0人(女優不詳)/1人/2人/3人/...），
# 第二层为全体演员名（空格分隔）——多人作品完整显示每位女优，不再只能归到第一位演员名下
DEFAULT_RENAME_TEMPLATE = "{actor_class}/{actors}/{[code]} {title}"

# 旧版出厂默认模板：用于识别"从未自定义过模板"的旧设置，升级时自动迁移到新默认值；
# 用户改过的模板一律原样保留
LEGACY_DEFAULT_RENAME_TEMPLATES = (
    "{actor}/{[code]} {title}",                # v2.3.2 及更早出厂默认
    "{actor_class}/{actor}/{[code]} {title}",  # v2.4.0 初版出厂默认（仅显示第一主演）
)


def classify_actor_count(count: int) -> str:
    """按演员人数生成分类文件夹名：0 或无资料 → "0人(女優不詳)"，n → "n人" """
    if count <= 0:
        return "0人(女優不詳)"
    return f"{count}人"


def clean_path_component(val: str) -> str:
    r"""
    把一个路径分量清洗成三大平台都合法的目录名：
    - 替换 \ / : * ? " < > | 与控制字符（Windows 全部非法，POSIX 至少 / 非法）
    - 去掉首尾空白与结尾的 . （Windows 会静默截掉结尾的点/空格，导致路径不一致）
    - 命中 Windows 保留设备名时加下划线前缀
    """
    val = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(val))
    val = val.strip().rstrip(". ")
    if val.split(".")[0].upper() in _WIN_RESERVED:
        val = "_" + val
    return val


def _template_replacements(code: str, detail: dict, template: str = "") -> dict:
    """汇总模板变量替换表（值均已清洗为合法路径分量）"""
    # 提取演员（剔除空名字段后统一处理，避免空串干扰人数统计）
    actors = [str(a).strip() for a in (detail.get("actors") or []) if str(a).strip()]
    actor = actors[0] if actors else "未知演员"
    actors_all = " ".join(actors) if actors else "未知演员"
    actor_count = str(len(actors))
    actor_class = classify_actor_count(len(actors))

    # 提取片商
    studio = (detail.get("series", "") or detail.get("maker", "")
              or detail.get("publisher", "") or detail.get("producer", "") or "未知片商").strip()

    # 提取标题与日期
    title = detail.get("title", "").strip()
    date = detail.get("date", "").strip()

    # 平台标题常自带番号前缀（如 "MIRD-261 人妻の..."）；当模板中另有 {code}/{[code]}
    # 占位符时会渲染成双番号，这里去掉标题开头的重复番号。
    # 模板未使用番号占位符时保留原样（番号仅经由标题呈现）。
    code_for_title = clean_path_component(code) or ""
    if (code_for_title and title
            and re.search(r'\{[^{}]*code[^{}]*\}', str(template), re.IGNORECASE)):
        prefix_re = re.compile(
            r'^' + re.escape(code_for_title) + r'(?=[\s\-_.：:]|$)', re.IGNORECASE)
        if prefix_re.match(title):
            stripped = prefix_re.sub('', title, count=1).strip(" \t-_.").strip()
            if stripped:
                title = stripped

    # 提取年份
    year = "未知年份"
    if date:
        match = re.search(r'\b\d{4}\b', date)
        if match:
            year = match.group(0)

    code_clean = clean_path_component(code) or "未知番号"
    return {
        "actor": clean_path_component(actor) or "未知演员",
        "actors": clean_path_component(actors_all) or "未知演员",
        "actor_count": clean_path_component(actor_count) or "0",
        "actor_class": clean_path_component(actor_class) or "0人(女優不詳)",
        "studio": clean_path_component(studio) or "未知片商",
        "code": code_clean,
        "title": clean_path_component(title) or "未知标题",
        "year": clean_path_component(year) or "未知年份",
        "date": clean_path_component(date) or "未知日期",
    }


def _render_template(template: str, code: str, detail: dict) -> str:
    """单趟替换模板中的全部变量，返回渲染后的相对路径字符串（不做分量分割）。
    键按长度降序排列：正则 alternation 取首个命中，短键（actor）排前会截断
    长键（actor_count/actor_class/actors）导致错误替换。"""
    replacements = _template_replacements(code, detail, template)
    keys_pattern = re.compile(
        '|'.join(re.escape(k) for k in sorted(replacements, key=len, reverse=True)),
        re.IGNORECASE
    )

    def replace_placeholder(match):
        inner = match.group(1)
        if not keys_pattern.search(inner):
            return match.group(0)
        return keys_pattern.sub(lambda m: replacements[m.group(0).lower()], inner)

    return re.sub(r'\{([^{}]+)\}', replace_placeholder, template)


def _split_parts(path_rel: str, code_clean: str, title_clean: str) -> list:
    """分割相对路径，规范化并防范路径穿越 (..)"""
    parts = []
    # 兼容斜杠和反斜杠分割
    for p in re.split(r'[\\/]', path_rel):
        # 模板里用户手写的字面量（如 "我的收藏."）同样要过一遍清洗，
        # 否则 Windows 上会得到与预期不一致的目录名
        p_clean = clean_path_component(p)
        if not p_clean or p_clean in ('.', '..'):
            continue
        parts.append(p_clean)

    if not parts:
        parts = [f"[{code_clean}] {title_clean}"]
    return parts


def format_target_path(template: str, output_dir: str, code: str, detail: dict) -> str:
    """
    根据用户定义的分级命名模板，格式化出归档文件夹的目标物理绝对路径。
    模板支持变量：
      - {actor}: 影片第一主演。若无，退化为 "未知演员"
      - {actors}: 全体演员（以空格连接，多人作品可完整显示）。若无，退化为 "未知演员"
      - {actor_count}: 演员人数（纯数字 0/1/2/3/...，无演员资料为 0）
      - {actor_class}: 人数分类文件夹名（0人(女優不詳)/1人/2人/3人/...）
      - {studio}: 片商（依次取 series, maker, publisher, producer）。若无，退化为 "未知片商"
      - {code}: 影片清洗后的番号
      - {title}: 影片的原始中文标题
      - {year}: 影片发行年份（从发行日期中智能匹配前4位数字）
      - {date}: 影片发行日期（格式 YYYY-MM-DD）
    """
    if not template:
        template = DEFAULT_RENAME_TEMPLATE

    replacements = _template_replacements(code, detail)
    path_rel = _render_template(template, code, detail)
    parts = _split_parts(path_rel, replacements["code"], replacements["title"])

    # 最后一级目录进行最大安全长度截断，防止超出系统限制
    parts[-1] = parts[-1][:_MAX_NAME_LEN].rstrip(". ").strip()

    # 拼接并生成最终绝对路径
    target_folder = os.path.abspath(os.path.join(output_dir, *parts))

    # Windows 未开启长路径支持时整条路径不能超过 260 字符；
    # 保存路径本身很深（如 D:\影片库\整理\...）时继续压缩最后一级目录
    if sys.platform == "win32" and len(target_folder) > _WIN_MAX_DIR_LEN:
        overflow = len(target_folder) - _WIN_MAX_DIR_LEN
        keep = max(len(parts[-1]) - overflow, len(replacements["code"]) + 2)
        parts[-1] = parts[-1][:keep].rstrip(". ").strip()
        target_folder = os.path.abspath(os.path.join(output_dir, *parts))
    return target_folder


def format_file_name(template: str, code: str, detail: dict) -> str:
    """渲染模板的最后一级作为视频文件名（不含扩展名），
    供开启"文件名也套用模板"开关时使用（如 "[ABC-123] 标题.mp4"）。
    返回值已清洗非法字符并截断到安全长度。"""
    if not template:
        template = DEFAULT_RENAME_TEMPLATE

    replacements = _template_replacements(code, detail)
    path_rel = _render_template(template, code, detail)
    parts = _split_parts(path_rel, replacements["code"], replacements["title"])
    name = parts[-1][:_MAX_NAME_LEN].rstrip(". ").strip()
    return name or replacements["code"]
