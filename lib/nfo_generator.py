import re
import xml.etree.ElementTree as ET
import xml.dom.minidom as minidom

def generate_nfo(data: dict, output_path: str):
    root = ET.Element("movie")

    # 标题：平台标题常自带番号前缀（如 "MIRD-261 人妻の..."），
    # 与 "[code]" 组合会双番号，这里去掉标题开头的重复番号
    code_val = str(data.get('code', '')).strip()
    raw_title = str(data.get('title', '')).strip()
    if code_val and raw_title:
        prefix_re = re.compile(r'^' + re.escape(code_val) + r'(?=[\s\-_.：:]|$)', re.IGNORECASE)
        if prefix_re.match(raw_title):
            stripped = prefix_re.sub('', raw_title, count=1).strip(" \t-_.").strip()
            if stripped:
                raw_title = stripped
    title_val = f"[{code_val}] {raw_title}".strip()
    ET.SubElement(root, "title").text = title_val
    ET.SubElement(root, "originaltitle").text = data.get("title", "")
    
    # 番号 ID
    uniqueid = ET.SubElement(root, "uniqueid", type="num", default="true")
    uniqueid.text = data.get("code", "")
    if data.get("javdb_id"):
        javdb_uid = ET.SubElement(root, "uniqueid", type="javdb")
        javdb_uid.text = data["javdb_id"]

    # 发行日期
    date = data.get("date", "")
    ET.SubElement(root, "premiered").text = date
    ET.SubElement(root, "releasedate").text = date
    if len(date) >= 4 and date[:4].isdigit():
        ET.SubElement(root, "year").text = date[:4]

    # 评分（10 分制）
    if data.get("rating"):
        ET.SubElement(root, "rating").text = str(data["rating"])
    
    # 片商
    ET.SubElement(root, "studio").text = data.get("studio", "")

    # 系列 → <set>（Kodi/Jellyfin 的合集字段，勿与片商混写）
    series = data.get("series", "")
    if series:
        set_el = ET.SubElement(root, "set")
        ET.SubElement(set_el, "name").text = series

    # 标签：genre 只放前 5 个主类别（javdb 单片可有 20+ 标签，
    # 全塞 genre 会淹没媒体库的类型筛选），完整列表进 tag
    tags = data.get("tags", [])
    for tag in tags[:5]:
        ET.SubElement(root, "genre").text = tag
    for tag in tags:
        ET.SubElement(root, "tag").text = tag
        
    # 演员
    for actor_name in data.get("actors", []):
        actor_el = ET.SubElement(root, "actor")
        ET.SubElement(actor_el, "name").text = actor_name
        ET.SubElement(actor_el, "role").text = "Actor"
        
    # 简介
    ET.SubElement(root, "plot").text = data.get("plot", "")

    # 预告片
    if data.get("trailer"):
        ET.SubElement(root, "trailer").text = data["trailer"]
    
    # 海报/背景图：顶层 <poster>/<fanart> 兼容部分刮削器，
    # <art> 包裹的写法才是 Kodi movie.nfo 标准，两者都写
    ET.SubElement(root, "poster").text = "poster.jpg"
    fanart_el = ET.SubElement(root, "fanart")
    ET.SubElement(fanart_el, "thumb").text = "fanart.jpg"
    art_el = ET.SubElement(root, "art")
    ET.SubElement(art_el, "poster").text = "poster.jpg"
    ET.SubElement(art_el, "fanart").text = "fanart.jpg"
    
    # 美化 XML 输出
    raw_xml = ET.tostring(root, encoding="utf-8")
    parsed = minidom.parseString(raw_xml)
    pretty_xml = parsed.toprettyxml(indent="  ", encoding="utf-8")

    with open(output_path, "wb") as f:
        f.write(pretty_xml)


def append_tags(nfo_path: str, new_tags: list) -> int:
    """向既有 NFO 追加缺失的 <tag>（不动 <genre> 与其他字段）。

    与既有 <tag>/<genre> 去重，幂等可重复执行。返回新增数量；
    XML 解析失败抛异常交由调用方统计。
    """
    tree = ET.parse(nfo_path)
    root = tree.getroot()

    existing = {t.text.strip() for t in root.findall("tag") if t.text}
    existing |= {g.text.strip() for g in root.findall("genre") if g.text}

    to_add = []
    for tag in new_tags or []:
        tag = str(tag).strip()
        if tag and tag not in existing and tag not in to_add:
            to_add.append(tag)
    if not to_add:
        return 0

    # 插入位置：接在最后一个 <tag> 之后；没有 <tag> 时接在最后一个 <genre> 之后
    children = list(root)
    tag_els = root.findall("tag")
    if tag_els:
        idx = children.index(tag_els[-1]) + 1
    else:
        genre_els = root.findall("genre")
        idx = children.index(genre_els[-1]) + 1 if genre_els else len(children)
    for offset, tag in enumerate(to_add):
        el = ET.Element("tag")
        el.text = tag
        root.insert(idx + offset, el)

    # 去掉解析带来的纯空白节点，避免 toprettyxml 产生空行
    for el in root.iter():
        if el.text is not None and not el.text.strip():
            el.text = None
        if el.tail is not None and not el.tail.strip():
            el.tail = None
    raw_xml = ET.tostring(root, encoding="utf-8")
    pretty_xml = minidom.parseString(raw_xml).toprettyxml(indent="  ", encoding="utf-8")
    with open(nfo_path, "wb") as f:
        f.write(pretty_xml)
    return len(to_add)
