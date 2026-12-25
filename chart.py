"""Pillow 排行、战绩卡和胜率趋势图，使用维多利亚信笺样式。

图表内容：左轴按胜率范围自动缩放，主曲线为累计胜率，次曲线（虚线，右轴）为
累计场次，x 轴为日期（抽样显示 MM-DD）。
"""

import os
from functools import lru_cache
from math import ceil, floor
from pathlib import Path

# 中文字体候选（Windows / Linux）
_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",        # 微软雅黑
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",      # 黑体
    r"C:\Windows\Fonts\simsun.ttc",      # 宋体
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
]

# 粗体候选：优先微软雅黑粗体/黑体/Noto Bold，缺则回退到常规字体列表
_FONT_CANDIDATES_BOLD = [
    r"C:\Windows\Fonts\msyhbd.ttc",        # 微软雅黑 粗体
    r"C:\Windows\Fonts\simhei.ttf",        # 黑体（近似粗）
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
] + _FONT_CANDIDATES

_SERIF_FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
]

_font_cache: dict[tuple, object] = {}
_warned = False
_VICTORIAN_CORNER = Path(__file__).with_name("assets") / "victorian_corner.png"
_CREST = Path(__file__).with_name("assets") / "duelist_crest.png"

_LETTER_PAPER = "#f8f4ec"
_TABLE_PAPER = "#fcf9f2"
_INK = "#253744"
_MUTED_INK = "#565f61"
_ACCENT_INK = "#365b70"
_GAMES_INK = "#826b48"
_FRAME_HAIRLINE = "#a5a7a3"
_TEAM_BG = "#eee6d5"
_HEADER_BG = "#f1ebdf"
_SUMMARY_HEAD = "#e9deca"
_SUMMARY_BG = "#f0e8d7"
_ROW_STRIPE = "#f6f0e4"
_ROW_LINE = "#e4dac7"
_BORDER = "#c9bda5"


@lru_cache(maxsize=1)
def _crest_art(path: Path):
    """保留原画的颜色、高光和透明度。缓存只读的原尺寸图，避免重复解码。"""
    from PIL import Image

    try:
        with Image.open(path) as source:
            return source.convert("RGBA")
    except OSError:
        return None


def _draw_crest(image, bounds, *, opacity=0.23):
    """只在纸面和单元格底色上叠加原图，保留闪电和背景的明暗差异。"""
    from PIL import Image, ImageChops, ImageColor

    art = _crest_art(_CREST)
    left, top, right, bottom = bounds
    if art is None or right <= left or bottom <= top:
        return
    scale = min((right - left) / art.width, (bottom - top) / art.height, 1)
    w, h = max(1, round(art.width * scale)), max(1, round(art.height * scale))
    x, y = (left + right - w) // 2, (top + bottom - h) // 2
    box = x, y, x + w, y + h
    # 跳过文字、曲线、网格和边框，避免在深色笔画上再次着色。
    paper = {ImageColor.getcolor(color, "L") for color in (
        _LETTER_PAPER, _TABLE_PAPER, _ROW_STRIPE, _TEAM_BG, _HEADER_BG, _SUMMARY_HEAD, _SUMMARY_BG
    )}
    with image.crop(box) as region, art.resize((w, h), Image.Resampling.LANCZOS) as scaled:
        mask = region.convert("L").point(lambda v: round(255 * opacity) if v in paper else 0)
        image.paste(scaled, box, ImageChops.multiply(scaled.getchannel("A"), mask))


def _draw_victorian_border(image) -> None:
    """用细线连接四角卷叶纹，形成信笺边框。"""
    from PIL import Image, ImageDraw, ImageOps

    width, height = image.size
    if width < 160 or height < 90:
        return
    draw = ImageDraw.Draw(image)
    try:
        with Image.open(_VICTORIAN_CORNER) as ornament:
            corner = ornament.convert("RGBA")
    except OSError:
        draw.rectangle((15, 15, width - 16, height - 16), outline=_FRAME_HAIRLINE)
        return

    with corner:
        corner_size = min(115, width // 6, height // 4)
        corner.thumbnail((corner_size, corner_size), Image.Resampling.LANCZOS)

        left, top = 10, 9
        corner_w, corner_h = corner.size
        right, bottom = width - left - corner_w, height - top - corner_h
        rail_x, rail_y = left + corner_w - 2, top + corner_h - 2
        for y in (15, height - 16):
            draw.line((rail_x, y, width - rail_x - 1, y), fill=_FRAME_HAIRLINE)
        for x in (15, width - 16):
            draw.line((x, rail_y, x, height - rail_y - 1), fill=_FRAME_HAIRLINE)

        image.paste(corner, (left, top), corner)
        with ImageOps.mirror(corner) as reflected, ImageOps.flip(corner) as inverted:
            image.paste(reflected, (right, top), reflected)
            image.paste(inverted, (left, bottom), inverted)
            with ImageOps.mirror(inverted) as opposite:
                image.paste(opposite, (right, bottom), opposite)


def _load_font(size: int, bold: bool = False, *, serif: bool = False):
    """加载指定字号的中文字体，带缓存；找不到则退回默认字体并告警一次。"""
    global _warned
    key = (size, bold, serif)
    if key in _font_cache:
        return _font_cache[key]
    from PIL import ImageFont

    font = None
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES
    if serif:
        candidates = _SERIF_FONT_CANDIDATES + candidates
    for p in candidates:
        if os.path.exists(p):
            try:
                font = ImageFont.truetype(p, size)
                break
            except Exception:
                continue
    if font is None:
        if not _warned:
            _warned = True
            print("[battle_report] 未找到中文字体，图表中文可能显示为方块。"
                  "请安装 微软雅黑 / Noto Sans CJK。")
        font = ImageFont.load_default()
    _font_cache[key] = font
    return font


def _dashed_line(draw, start, end, fill=_GAMES_INK, dash=6, gap=4, width=2):
    """在两点间绘制虚线。"""
    import math

    x1, y1 = start
    x2, y2 = end
    total = math.hypot(x2 - x1, y2 - y1)
    if total == 0:
        return
    steps = int(total // (dash + gap)) + 1
    for i in range(steps):
        t0 = i * (dash + gap) / total
        t1 = min((i * (dash + gap) + dash) / total, 1.0)
        draw.line(
            [(x1 + (x2 - x1) * t0, y1 + (y2 - y1) * t0),
             (x1 + (x2 - x1) * t1, y1 + (y2 - y1) * t1)],
            fill=fill,
            width=width,
        )


def _short_date(date: str) -> str:
    """"2026-08-01" -> "08-01"。"""
    parts = str(date).split("-")
    return "-".join(parts[1:]) if len(parts) == 3 else str(date)


def _win_rate_ticks(rates: list[float]) -> list[int]:
    """上界取下一个 5 的整数倍，最多高于最高胜率 5 个百分点。"""
    low, high = min(rates), max(rates)
    span = min(100.0, max(10.0, (high - low) * 1.2))
    # 碰到 0/100 边界时整体平移窗口，保持单点、恒定胜率也有足够跨度。
    lower = max(0.0, min((low + high - span) / 2, 100.0 - span))
    # 上界限制在最终取整后执行，避免 60% 的数据又被刻度扩到 70%。
    stop = min(100, (floor(high / 5) + 1) * 5)
    # 根据范围选择步长，并让上界落在均匀刻度上。
    target_step = next(s for s in (5, 10, 20) if s >= span / 5)
    step = max(s for s in (5, 10, 20) if s <= target_step and stop % s == 0)
    # 尽量维持 10 个百分点跨度；接近 0% 时优先满足上界限制。
    lower = max(0, min(lower, stop - 10))
    start = floor(lower / step) * step
    return list(range(start, stop + 1, step))


def _trend_image(
    points: list[dict],
    title: str,
    width: int = 960,
    height: int = 480,
    scale: float = 1,
    *,
    framed: bool = False,
    show_crest: bool = False,
):
    """生成内存中的趋势图，坐标轴由独立趋势图与战绩卡共用。"""
    from PIL import Image, ImageDraw

    if not points:
        raise ValueError("无可绘制的数据点")

    img = Image.new("RGB", (width, height), _LETTER_PAPER)
    if framed:
        _draw_victorian_border(img)
    draw = ImageDraw.Draw(img)

    font_title = _load_font(round(21 * scale), True, serif=True)
    font_small = _load_font(round(12 * scale))

    margin_left, margin_right = round(80 * scale), round(90 * scale)
    margin_top = round(50 * scale)
    margin_bottom = round((70 if framed else 55) * scale)
    plot_w = width - margin_left - margin_right
    plot_h = height - margin_top - margin_bottom

    title_y = round((30 if framed else 22) * scale)
    draw.text((width / 2, title_y), title, font=font_title, fill=_INK, anchor="mm")

    n = len(points)
    # 首尾点与坐标轴边界留出等量空白，单点居中；两条曲线和日期共用。
    x_padding = min(plot_w / 4, max(24 * scale, plot_w * 0.05))
    data_w = plot_w - 2 * x_padding
    ticks = _win_rate_ticks([p["win_rate"] for p in points])
    y_min, y_max = ticks[0], ticks[-1]

    def px(i: int) -> float:
        if n == 1:
            return margin_left + plot_w / 2
        return margin_left + x_padding + i / (n - 1) * data_w

    def py(v: float) -> float:
        return margin_top + plot_h * (1 - (v - y_min) / (y_max - y_min))

    # 网格、刻度与曲线共用同一映射；累计场次仍使用独立右轴。
    for v in ticks:
        y = py(v)
        draw.line((margin_left, y, width - margin_right, y), fill=_BORDER if v == y_min else _ROW_LINE)
        draw.text((margin_left - 8, y), f"{v}%", font=font_small, fill=_MUTED_INK, anchor="rm")

    # 次曲线（虚线，右轴）：累计场次
    max_games = max(p["total"] for p in points)
    if max_games > 0:
        draw.text((width - margin_right + 8, margin_top), str(max_games),
                  font=font_small, fill=_GAMES_INK, anchor="lm")
        draw.text((width - margin_right + 8, margin_top + plot_h), "0",
                  font=font_small, fill=_GAMES_INK, anchor="lm")
        gcoords = [(px(i), margin_top + plot_h * (1 - p["total"] / max_games)) for i, p in enumerate(points)]
        if n > 1:
            for i in range(n - 1):
                _dashed_line(draw, gcoords[i], gcoords[i + 1])
        else:
            draw.ellipse([gcoords[0][0] - 3, gcoords[0][1] - 3, gcoords[0][0] + 3, gcoords[0][1] + 3],
                         fill=_GAMES_INK)

    # 在场次虚线上方绘制累计胜率，交叉时仍能连续辨认主曲线。
    coords = [(px(i), py(p["win_rate"])) for i, p in enumerate(points)]
    if n > 1:
        draw.line(coords, fill=_ACCENT_INK, width=round(2 * scale))
    radius = round(4 * scale)
    for x, y in coords:
        draw.ellipse((x - radius, y - radius, x + radius, y + radius),
                     fill=_ACCENT_INK, outline=_LETTER_PAPER)

    # 点位标注使用实际胜率，纸色描边在网格线上保持可读。
    label_boxes = []
    for point, (x, y) in zip(points, coords):
        text = f"{point['win_rate']:g}%"
        label_y = y - 8
        if scale != 1:
            # 嵌入手机卡片时，密集/恒定胜率的标签上下错开，仍保留每个点的百分比。
            offsets = [0] + [delta * direction for delta in (24, 48, 72, 96) for direction in (-1, 1)]
            for offset in offsets:
                candidate = y - 8 + offset
                box = draw.textbbox((x, candidate), text, font=font_small, anchor="ms", stroke_width=2)
                if box[1] < margin_top - 20 or box[3] > height - margin_bottom:
                    continue
                if not any(box[0] < b[2] + 3 and box[2] > b[0] - 3
                           and box[1] < b[3] + 3 and box[3] > b[1] - 3 for b in label_boxes):
                    label_y = candidate
                    label_boxes.append(box)
                    break
            if label_y != y - 8:
                draw.line([(x, y), (x, box[3] + 2 if label_y < y else box[1] - 2)],
                          fill=_FRAME_HAIRLINE, width=1)
        draw.text((x, label_y), text, font=font_small,
                  fill=_ACCENT_INK, anchor="ms", stroke_width=2, stroke_fill=_LETTER_PAPER)

    # x 轴日期标签按宽度抽样，合并点分两行展示起止日期。
    step = max(1, n // 10)
    if scale != 1:
        date_sample = "00-00～" if any("period_start" in p for p in points) else "00-00"
        slots = max(2, int(data_w / (draw.textlength(date_sample, font=font_small) + 16)))
        step = max(1, (n + slots - 1) // slots)
    for i in range(0, n, step):
        x = px(i)
        point = points[i]
        end = _short_date(point["date"])
        label_pos = (x, height - margin_bottom + 8)
        if "period_start" in point:
            start = _short_date(point["period_start"])
            draw.multiline_text(label_pos, f"{start}～\n{end}", font=font_small,
                                fill=_INK, anchor="ma", align="center", spacing=1)
        else:
            draw.text(label_pos, end, font=font_small, fill=_INK, anchor="ma")

    # 图例放在绘图区外，标明缩放范围，避免遮住放大后的曲线。
    legend_y = height - (25 if framed else 14)
    corner_inset = min(132, width // 5) if framed else 0
    legend_left = max(margin_left, corner_inset)
    legend_right = width - max(margin_right, corner_inset)
    draw.text((legend_left, legend_y), f"胜率轴：{y_min}%–{y_max}%",
              font=font_small, fill=_MUTED_INK, anchor="lm")
    for label, color in (("累计场次", _GAMES_INK), ("累计胜率", _ACCENT_INK)):
        draw.text((legend_right, legend_y), label, font=font_small, fill=color, anchor="rm")
        key_end = legend_right - font_small.getlength(label) - 7
        key_start = key_end - round(18 * scale)
        if color == _GAMES_INK:
            _dashed_line(draw, (key_start, legend_y), (key_end, legend_y))
        else:
            draw.line((key_start, legend_y, key_end, legend_y), fill=color, width=2)
        legend_right = key_start - round(16 * scale)

    if framed and show_crest:
        _draw_crest(img, (margin_left, 42, width - margin_right, height - 50), opacity=0.17)
    return img


def make_trend_chart(points: list[dict], title: str, out_path: Path,
                     width: int = 960, height: int = 480, *, show_crest: bool = False) -> Path:
    """保存独立趋势图；与战绩卡片复用同一绘图和坐标轴逻辑。"""
    img = _trend_image(points, title, width, height, framed=True, show_crest=show_crest)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_path))
    img.close()
    return out_path.resolve()


# ---------- 排行表格图片 ----------

def _wrap_card_text(text: str, font, width: int) -> list[str]:
    """按实际字宽换行，保留名字中的空格，不截断长 ID。"""
    lines = []
    for paragraph in str(text).split("\n"):
        current = ""
        for char in paragraph:
            if current and font.getlength(current + char) > width:
                lines.append(current)
                current = ""
            current += char
        lines.append(current)
    return lines


def _mc_tick_indices(count: int) -> list[int]:
    """将四等分位置就近取到真实场次，保留首尾。"""
    if count <= 5:
        return list(range(count))
    return [(i * (count - 1) + 2) // 4 for i in range(5)]


def make_mc_image(report, out_path: Path, *, show_crest: bool = False) -> Path:
    """MC 竞技场信笺。按对局先后绘制本人赛后 D.P，胜率直接取同一份统计。"""
    from PIL import Image, ImageDraw

    width, pad = 960, 56
    title, value = _load_font(44, True, serif=True), _load_font(32, True)
    head, body, small = _load_font(26, True), _load_font(23), _load_font(20)
    names = _wrap_card_text(report.name, title, 560)
    top = 204 + 60 * (len(names) - 1)
    points = report.history.points
    note = report.history.note or ("" if points else "本月暂无竞技场对局记录。")
    notes = _wrap_card_text(note, small, width - pad * 2) if note else []
    bottom = top + 185 + (360 if points else 0)
    height = bottom + len(notes) * 30 + 50
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.new("RGB", (width, height), _LETTER_PAPER) as image:
        draw = ImageDraw.Draw(image)
        _draw_victorian_border(image)

        def label(x, y, text, font=body, color=_INK, anchor="lm", limit=None):
            if limit and font.getlength(text) > limit:
                font = _load_font(max(14, int(font.size * limit / font.getlength(text))), True)
            draw.text((x, y), text, font=font, fill=color, anchor=anchor)

        label(pad, 62, "MYCARD   /   竞技场", head, _ACCENT_INK)
        label(width-pad, 62, f"排行  ·  {report.rank}", body, _GAMES_INK, "rm")
        for i, line in enumerate(names):
            label(pad, 123 + 60*i, line, title)
        label(pad, top-30, f"{report.as_of:%Y-%m-%d %H:%M}", small, _MUTED_INK)
        label(width-pad, 123, f"{report.profile.dp:g}", _load_font(54, True), _ACCENT_INK, "rm", 190)
        label(width-pad, 172, "当前 D.P", small, _MUTED_INK, "rm")

        headers = ("竞技战绩", "胜场", "负场", "胜率")
        cell_width = (width - 2 * pad) / len(headers)
        for i, cells in enumerate([headers, *report.rows]):
            y = top + i*60
            draw.rectangle((pad, y, width-pad, y+60), fill=(_SUMMARY_HEAD, _TABLE_PAPER, _ROW_STRIPE)[i])
            draw.line((pad, y, width-pad, y), fill=_BORDER if i == 0 else _ROW_LINE)
            for col, text in enumerate(cells):
                font = body if i == 0 or col == 0 else value
                color = _ACCENT_INK if col == len(headers)-1 else (_MUTED_INK if i == 0 else _INK)
                label(pad + (col + 0.5) * cell_width, y+30, text, font, color, "mm", cell_width-16)
        draw.line((pad, top+180, width-pad, top+180), fill=_BORDER)

        if points:
            y = top + 231
            label(pad, y, "本月 D.P 走势", head, _ACCENT_INK)
            left, right, high, low = pad+90, width-pad-30, y+48, y+260
            values = [v for _, v in points]
            scale = max(5, 5 * ceil((max(values) - min(values))/15))
            baseline = 5 * round(((min(values) + max(values))/2 - 2*scale) / 5)
            for i in range(5):
                yy = low - (low-high)*i/4
                label(left-15, yy, str(baseline + i*scale), small, _MUTED_INK, "rm", 72)
                draw.line((left, yy, right, yy), fill=_ROW_LINE if i else _FRAME_HAIRLINE)
            xy = [(left+(right-left)*(i/(len(values)-1) if len(values)>1 else 0.5),
                   low-(v-baseline)*(low-high)/(4*scale)) for i, v in enumerate(values)]
            if len(xy) > 1:
                with Image.new("L", (width*3, (low-high+16)*3)) as mask:
                    ImageDraw.Draw(mask).line([(round(x*3), round((yy-high+8)*3)) for x, yy in xy],
                                              fill=255, width=11, joint="curve")
                    with mask.resize((width, low-high+16), Image.Resampling.LANCZOS) as line:
                        image.paste(_ACCENT_INK, (0, high-8, width, low+8), line)
            for i, (x, yy) in enumerate(xy):
                if i == len(xy)-1 or len(xy) <= 24:
                    r = 7 if i == len(xy)-1 else 4
                    draw.ellipse((x-r, yy-r, x+r, yy+r), fill=_GAMES_INK if r == 7 else _ACCENT_INK)
            for i in _mc_tick_indices(len(points)):
                x = xy[i][0]
                draw.line((x, low, x, low+6), fill=_FRAME_HAIRLINE)
                label(x, low+25, f"第{i+1}场", small, _MUTED_INK, "mm")

        for i, line in enumerate(notes):
            label(pad, bottom+16+i*30, line, small, _GAMES_INK if report.history.note else _MUTED_INK)
        if show_crest:
            _draw_crest(image, (pad, 60, width - pad, height - 60), opacity=0.20)
        image.save(out_path)
    return out_path.resolve()


def make_record_images(title: str, home_team: str, period: str,
                       metrics: list[tuple[str, str]], points: list[dict], out_path: Path,
                       *, team: bool = False, players: list[str] | None = None,
                       details: list[tuple[str, list[tuple[str, str]]]] | None = None,
                       trend_note: str | None = None, show_crest: bool = False) -> list[Path]:
    """战绩与趋势同图，多 ID 时综合战绩与各 ID 横向对照，始终输出一张图。"""
    from PIL import Image, ImageDraw

    width, pad, gap = 900, 44, 14
    content_w = width - pad * 2
    title_font, body_font = _load_font(40, True, serif=True), _load_font(23)
    small_font, value_font = _load_font(21), _load_font(36, True)
    players, details = players or [], details or []
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    def header_lines():
        scope = "战队战绩" if team else "个人战绩"
        result = [(scope, body_font, _ACCENT_INK)]
        result += [(line, title_font, _INK) for line in _wrap_card_text(title, title_font, content_w)]
        metadata = f"战队：{home_team}  ·  {period}"
        result += [(line, small_font, _MUTED_INK) for line in _wrap_card_text(metadata, small_font, content_w)]
        if players:
            text = "参赛 ID：" + "、".join(players[:4])
            if len(players) > 4:
                text += f" 等 {len(players)} 个"
                if details:
                    text += "，完整列表见明细"
            result += [(line, small_font, _MUTED_INK) for line in _wrap_card_text(text, small_font, content_w)]
        return result

    def text_height(lines):
        return sum(font.size + 11 for _, font, _ in lines)

    def draw_header(draw, lines):
        y = pad
        for text, font, color in lines:
            draw.text((width / 2, y), text, font=font, fill=color, anchor="mt")
            y += font.size + 11
        return y + 12

    def draw_metrics(draw, data, y):
        cell_w = (content_w - gap) // 2
        cell_h = 108
        label_font = body_font
        number_font = value_font
        for i, (label, value) in enumerate(data):
            x = pad + (i % 2) * (cell_w + gap)
            top = y + (i // 2) * cell_h
            draw.rectangle((x, top, x + cell_w, top + cell_h - gap),
                           fill=_SUMMARY_BG if i < 2 else _TABLE_PAPER, outline=_BORDER)
            draw.text((x + 18, top + 10), label, font=label_font, fill=_MUTED_INK, anchor="lt")
            # 极端大数也不会越过单元格；只缩小数值字号，不修改数值文本。
            fitting = number_font
            while fitting.getlength(value) > cell_w - 36 and fitting.size > 12:
                fitting = _load_font(fitting.size - 2, True)
            draw.text((x + 18, top + 42), value, font=fitting,
                      fill=_ACCENT_INK if label in ("胜率", "总积分") else _INK, anchor="lt")
        return y + ((len(data) + 1) // 2) * cell_h

    # 多 ID 列与综合列共用指标行；每组最多三个 ID，组间纵向衔接在同一张图内。
    label_w, summary_w, row_h = 144, 168, 54
    head_font = _load_font(22, True)
    table_groups = []
    for offset in range(0, len(details), 3):
        group = details[offset:offset + 3]
        id_w, remainder = divmod(content_w - label_w - summary_w, len(group))
        headers = [("指标", label_w), ("综合战绩", summary_w)] + [
            (name, id_w + (i < remainder)) for i, (name, _) in enumerate(group)
        ]
        wrapped = [(_wrap_card_text(name, head_font, cell_w - 24), cell_w) for name, cell_w in headers]
        head_h = max(66, max(len(names) for names, _ in wrapped) * 32 + 22)
        table_groups.append((group, wrapped, head_h))

    def draw_tables(draw, y):
        for group, headers, head_h in table_groups:
            table_top = y
            x = pad
            for column, (names, cell_w) in enumerate(headers):
                draw.rectangle((x, y, x + cell_w, y + head_h), fill=_SUMMARY_HEAD if column == 1 else _HEADER_BG)
                text_y = y + (head_h - len(names) * 32) / 2
                for name in names:
                    draw.text((x + cell_w / 2, text_y + 16), name, font=head_font,
                              fill=_ACCENT_INK if column == 1 else _INK, anchor="mm")
                    text_y += 32
                x += cell_w
            y += head_h
            values = [dict(data) for _, data in group]
            colors = [_MUTED_INK, _ACCENT_INK] + [_INK] * len(group)
            for row, (label, summary) in enumerate(metrics):
                x = pad
                row_values = [label, summary] + [data.get(label, "—") for data in values]
                for column, ((_, cell_w), value) in enumerate(zip(headers, row_values)):
                    fill = _SUMMARY_BG if column == 1 else (_TABLE_PAPER if row % 2 == 0 else _ROW_STRIPE)
                    draw.rectangle((x, y, x + cell_w, y + row_h), fill=fill)
                    emphasis = column == 1
                    font = body_font if column == 0 else _load_font(30 if emphasis else 27, emphasis)
                    while font.getlength(value) > cell_w - 24 and font.size > 12:
                        font = _load_font(font.size - 2, emphasis)
                    draw.text((x + cell_w / 2, y + row_h / 2), value,
                              font=font, fill=colors[column], anchor="mm")
                    x += cell_w
                draw.line((pad, y, width - pad, y), fill=_BORDER if row == 0 else _ROW_LINE)
                y += row_h
            draw.rectangle((pad, table_top, width - pad, y), outline=_BORDER)
            y += 24
        return y

    lines = header_lines()
    chart_h = 450 if points and not trend_note else 200
    header_h = pad + text_height(lines) + 12
    metrics_h = (sum(head_h + len(metrics) * row_h + 24 for _, _, head_h in table_groups)
                 if details else ((len(metrics) + 1) // 2) * 108)
    height = header_h + metrics_h + chart_h + 76
    img = Image.new("RGB", (width, height), _LETTER_PAPER)
    _draw_victorian_border(img)
    draw = ImageDraw.Draw(img)
    y = draw_header(draw, lines)
    y = (draw_tables(draw, y) if details else draw_metrics(draw, metrics, y)) + 8
    if points and not trend_note:
        draw.line((pad, y, width - pad, y), fill=_BORDER)
        trend = _trend_image(points, "友谊赛整场累计胜率" if team else "友谊对局累计胜率",
                             content_w, chart_h, scale=1.4)
        img.paste(trend, (pad, y + 1))
        trend.close()
    else:
        draw.rectangle((pad, y, width - pad, y + chart_h), fill=_TABLE_PAPER, outline=_BORDER)
        draw.text((width // 2, y + chart_h // 2), trend_note or "本期暂无友谊胜负记录",
                  font=body_font, fill=_MUTED_INK, anchor="mm")
    draw.text((width / 2, height - 43), "平局不计胜率 · 踢馆积分单独统计",
              font=small_font, fill=_MUTED_INK, anchor="mm")
    if show_crest:
        metrics_bottom = header_h + metrics_h - (24 if details else gap)
        _draw_crest(img, (pad, header_h, width - pad, metrics_bottom))
    img.save(out_path)
    img.close()
    return [out_path.resolve()]

_MEDAL_INK = {1: "#74521f", 2: "#4f6270", 3: "#805340"}
_CELL_PAD_X = 15


def make_ranking_image(
    cells: list[list[object]],
    aligns: list[str],
    title: str,
    out_path: Path,
    max_rows: int | None = 30,
    panel: list[tuple[str, str]] | None = None,
    *,
    show_crest: bool = False,
) -> Path:
    """把排行单元格网格渲染成维多利亚信笺风格的 PNG 表格。

    Args:
        cells: stats.build_ranking_cells 的输出（首行=表头，其后为数据行）。
        aligns: 各列对齐方式（"left"/"right"/"center"），表头行同样适用。
        title: 图片顶部标题。
        out_path: PNG 保存路径（目录自动创建）。
        max_rows: 最多渲染的数据行数，超出部分以省略行提示；传 None 则显示全部。
        panel: 可选的 `(指标, 数值)` 列表，由 `stats.build_team_panel` 生成。
            指标和数值分别作为两行，紧贴队员榜上方。
        show_crest: 是否显示背景纹章，默认隐藏。

    Returns:
        保存后的绝对路径。
    """
    from PIL import Image, ImageDraw

    if not cells or len(cells) < 2 or not cells[0]:
        raise ValueError("无可渲染的排行数据")
    data_rows = cells[1:]
    if max_rows is None:
        truncated = 0  # 显示全部，不截断
    else:
        max_rows = max(int(max_rows), 1)
        truncated = len(data_rows) - max_rows
    shown = data_rows if truncated <= 0 else data_rows[:max_rows]

    font_title = _load_font(28, True, serif=True)
    font_head = _load_font(14, bold=True)
    font_data = _load_font(15)
    font_emphasis = _load_font(15, bold=True)
    font_metric = _load_font(22, bold=True)
    font_note = _load_font(13)
    note_text = f"… 其余 {truncated} 人未显示" if truncated > 0 else None

    def column_widths(header, rows, fonts):
        return [
            ceil(max(font_head.getlength(str(label)),
                     max(font.getlength(str(row[c])) for row in rows)))
            + 2 * _CELL_PAD_X
            for c, (label, font) in enumerate(zip(header, fonts))
        ]

    margin = 34
    paper_margin_y = 39
    head_h = 40
    row_h = 44
    metric_head_h = 34
    metric_row_h = 46
    note_h = 36 if note_text else 0
    footer_h = 12

    rank_header = cells[0]
    rank_fonts = [font_emphasis if label in ("排名", "队员", "总积分") else font_data
                  for label in rank_header]
    rank_widths = column_widths(rank_header, shown, rank_fonts)
    team_header, team_values = zip(*panel) if panel else ((), ())
    team_fonts = [font_metric] * len(team_header)
    team_widths = column_widths(team_header, [team_values], team_fonts)
    table_w = max(sum(rank_widths), sum(team_widths))
    title_lines = _wrap_card_text(title, font_title, table_w - 2 * _CELL_PAD_X)
    title_h = 64 + (len(title_lines) - 1) * 36
    rank_h = head_h + row_h * len(shown) + note_h
    team_h = metric_head_h + metric_row_h if panel else 0
    right = margin + table_w
    img_w = 2 * margin + table_w
    img_h = 2 * paper_margin_y + title_h + team_h + rank_h + footer_h

    img = Image.new("RGB", (img_w, img_h), _LETTER_PAPER)
    _draw_victorian_border(img)
    draw = ImageDraw.Draw(img)

    for index, line in enumerate(title_lines):
        draw.text((img_w / 2, paper_margin_y + 28 + index * 36), line,
                  font=font_title, fill=_INK, anchor="mm")

    def draw_cell(x, y, w, h, text, font, fill, align):
        t = str(text)
        text_w = font.getlength(t)
        if align == "left":
            tx = x + _CELL_PAD_X
        elif align == "center":
            tx = x + (w - text_w) / 2
        else:  # right
            tx = x + w - _CELL_PAD_X - text_w
        draw.text((tx, y + h / 2), t, font=font, fill=fill, anchor="lm")

    def draw_table(header, rows, widths, fonts, top, alignments, *, ranked=False):
        # 将剩余宽度分配给各列，让两张表的左右边缘对齐。
        extra, remainder = divmod(table_w - sum(widths), len(widths))
        widths = [w + extra + (c < remainder) for c, w in enumerate(widths)]
        xs = [margin]
        for w in widths:
            xs.append(xs[-1] + w)

        header_h, data_h = (head_h, row_h) if ranked else (metric_head_h, metric_row_h)
        accent_labels = ("总积分",) if ranked else ("胜率", "积分")
        y = top
        background_h = header_h if ranked else header_h + data_h
        draw.rectangle((margin + 1, y, right - 1, y + background_h - 1),
                       fill=_HEADER_BG if ranked else _TEAM_BG)
        if ranked:
            draw.line((margin + 1, y, right - 1, y), fill=_BORDER)
        for c, label in enumerate(header):
            draw_cell(xs[c], y, widths[c], header_h, label, font_head, _MUTED_INK, alignments[c])
        if not ranked:
            for x in xs[1:-1]:
                draw.line((x, top + 16, x, top + background_h - 16), fill=_BORDER)
        y += header_h

        for i, row in enumerate(rows):
            if ranked:
                draw.rectangle((margin + 1, y, right - 1, y + data_h - 1),
                               fill=_ROW_STRIPE if i % 2 else _TABLE_PAPER)
                draw.line((margin + 1, y, right - 1, y), fill=_ROW_LINE)
            for c, w in enumerate(widths):
                value = row[c]
                fill = _ACCENT_INK if header[c] in accent_labels else _INK
                if ranked and c == 0:
                    fill = _MEDAL_INK.get(value, fill)
                draw_cell(xs[c], y, w, data_h, value, fonts[c], fill, alignments[c])
            y += data_h

        if ranked and note_text:
            draw.line((margin + 1, y, right - 1, y), fill=_ROW_LINE)
            draw.text((margin + _CELL_PAD_X, y + note_h / 2), note_text,
                      font=font_note, fill=_MUTED_INK, anchor="lm")

    y = paper_margin_y + title_h
    if panel:
        draw_table(team_header, [team_values], team_widths, team_fonts, y, ["center"] * len(team_header))
    draw_table(rank_header, shown, rank_widths, rank_fonts, y + team_h, aligns, ranked=True)
    draw.rectangle((margin, y, right, y + team_h + rank_h), outline=_BORDER)
    if show_crest:
        _draw_crest(img, (margin + 50, paper_margin_y + team_h, right - 50,
                          y + team_h + rank_h - note_h), opacity=0.19)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_path))
    return out_path.resolve()
