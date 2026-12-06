"""Pillow 胜率走势图生成（含中文字体多路径兜底）。

图表内容：左轴按胜率范围自动缩放，主曲线为累计胜率，次曲线（虚线，右轴）为
累计场次，x 轴为日期（抽样显示 MM-DD）。
"""

import os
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

_font_cache: dict[tuple, object] = {}
_warned = False
_DRAGON_ENGRAVING = Path(__file__).with_name("assets") / "dragon_engraving.png"
_VICTORIAN_CORNER = _DRAGON_ENGRAVING.with_name("victorian_corner.png")
_LETTER_PAPER = "#faf7f0"


def _draw_dragon_border(image) -> None:
    """绘制带卷叶角花和青眼白龙徽饰的维多利亚信笺边框。"""
    from PIL import Image, ImageDraw, ImageOps

    width, height = image.size
    if width < 160 or height < 90:
        return
    try:
        with Image.open(_VICTORIAN_CORNER) as ornament, Image.open(_DRAGON_ENGRAVING) as asset:
            corner = ornament.convert("RGBA")
            engraving = asset.convert("RGBA")
    except OSError:
        return

    with corner, engraving:
        corner_size = min(115, width // 6, height // 4)
        corner.thumbnail((corner_size, corner_size), Image.Resampling.LANCZOS)
        crest_half_width = min(52, width // 8)
        engraving.thumbnail((crest_half_width * 2 - 14, 20), Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(image)
        ink, hairline = "#60758c", "#a0aebd"
        draw.rectangle((6, 6, width - 7, height - 7), outline=ink)

        left, top = 10, 9
        corner_w, corner_h = corner.size
        right, bottom = width - left - corner_w, height - top - corner_h
        rail_x, rail_y = left + corner_w - 2, top + corner_h - 2
        for y in (15, height - 16):
            draw.line((rail_x, y, width - rail_x - 1, y), fill=hairline)
        for x in (15, width - 16):
            draw.line((x, rail_y, x, height - rail_y - 1), fill=hairline)

        image.paste(corner, (left, top), corner)
        with ImageOps.mirror(corner) as reflected, ImageOps.flip(corner) as inverted:
            image.paste(reflected, (right, top), reflected)
            image.paste(inverted, (left, bottom), inverted)
            with ImageOps.mirror(inverted) as opposite:
                image.paste(opposite, (right, bottom), opposite)

        # 椭圆徽框嵌入底边线，青眼白龙沿徽框的横轴排列。
        center = width // 2
        crest_left, crest_right = center - crest_half_width, center + crest_half_width
        draw.ellipse((crest_left, height - 31, crest_right, height - 3), fill=_LETTER_PAPER, outline=ink)
        draw.ellipse((crest_left + 4, height - 28, crest_right - 4, height - 6), outline=hairline)
        image.paste(engraving, (center - engraving.width // 2, height - 17 - engraving.height // 2), engraving)


def _load_font(size: int, bold: bool = False):
    """加载指定字号的中文字体，带缓存；找不到则退回默认字体并告警一次。"""
    global _warned
    key = (size, bold)
    if key in _font_cache:
        return _font_cache[key]
    from PIL import ImageFont

    font = None
    for p in (_FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES):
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


def _dashed_line(draw, start, end, fill="#999999", dash=6, gap=4, width=1):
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
):
    """生成内存中的趋势图，坐标轴由独立趋势图与战绩卡共用。"""
    from PIL import Image, ImageDraw

    if not points:
        raise ValueError("无可绘制的数据点")

    img = Image.new("RGB", (width, height), _LETTER_PAPER if framed else "white")
    if framed:
        _draw_dragon_border(img)
    draw = ImageDraw.Draw(img)

    font_title = _load_font(round(20 * scale))
    font_small = _load_font(round(12 * scale))

    margin_left, margin_right = round(80 * scale), round(90 * scale)
    margin_top = round(50 * scale)
    margin_bottom = round((70 if framed else 55) * scale)
    plot_w = width - margin_left - margin_right
    plot_h = height - margin_top - margin_bottom

    title_y = round((30 if framed else 22) * scale)
    draw.text((width / 2, title_y), title, font=font_title, fill="black", anchor="mm")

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
        draw.line([(margin_left, y), (width - margin_right, y)], fill="#DDDDDD", width=1)
        draw.text((margin_left - 8, y), f"{v}%", font=font_small, fill="gray", anchor="rm")

    # 主曲线：累计胜率
    coords = [(px(i), py(p["win_rate"])) for i, p in enumerate(points)]
    if n == 1:
        c = coords[0]
        draw.ellipse([c[0] - 4, c[1] - 4, c[0] + 4, c[1] + 4], fill="#2f6fed")
    else:
        draw.line(coords, fill="#2f6fed", width=2)
        for c in coords:
            draw.ellipse([c[0] - 3, c[1] - 3, c[0] + 3, c[1] + 3], fill="#2f6fed")

    # 次曲线（虚线，右轴）：累计场次
    max_games = max(p["total"] for p in points)
    if max_games > 0:
        draw.text((width - margin_right + 8, margin_top), str(max_games),
                  font=font_small, fill="gray", anchor="lm")
        draw.text((width - margin_right + 8, margin_top + plot_h), "0",
                  font=font_small, fill="gray", anchor="lm")
        gcoords = [(px(i), margin_top + plot_h * (1 - p["total"] / max_games)) for i, p in enumerate(points)]
        if n > 1:
            for i in range(n - 1):
                _dashed_line(draw, gcoords[i], gcoords[i + 1])
        else:
            draw.ellipse([gcoords[0][0] - 3, gcoords[0][1] - 3, gcoords[0][0] + 3, gcoords[0][1] + 3],
                         fill="#999999")

    # 点位标注使用实际胜率；白色描边保证与灰色场次线交叉时仍可辨认。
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
                          fill="#bad0fa", width=1)
        draw.text((x, label_y), text, font=font_small,
                  fill="#2f6fed", anchor="ms", stroke_width=2, stroke_fill="white")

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
                                fill="black", anchor="ma", align="center", spacing=1)
        else:
            draw.text(label_pos, end, font=font_small, fill="black", anchor="ma")

    # 图例放在绘图区外，标明缩放范围，避免遮住放大后的曲线。
    legend_y = height - (25 if framed else 14)
    corner_inset = min(132, width // 5) if framed else 0
    legend_left = max(margin_left, corner_inset)
    legend_right = width - max(margin_right, corner_inset)
    draw.text((legend_left, legend_y), f"胜率轴：{y_min}%–{y_max}%",
              font=font_small, fill="gray", anchor="lm")
    draw.text((legend_right - 100, legend_y), "■ 累计胜率",
              font=font_small, fill="#2f6fed", anchor="rm")
    draw.text((legend_right, legend_y), "-- 累计场次",
              font=font_small, fill="#999999", anchor="rm")

    return img


def make_trend_chart(points: list[dict], title: str, out_path: Path,
                     width: int = 960, height: int = 480) -> Path:
    """保存独立趋势图；与战绩卡片复用同一绘图和坐标轴逻辑。"""
    img = _trend_image(points, title, width, height, framed=True)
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


def make_record_images(title: str, home_team: str, period: str,
                       metrics: list[tuple[str, str]], points: list[dict], out_path: Path,
                       *, team: bool = False, players: list[str] | None = None,
                       details: list[tuple[str, list[tuple[str, str]]]] | None = None,
                       trend_note: str | None = None) -> list[Path]:
    """战绩与趋势同图，多 ID 时综合战绩与各 ID 横向对照，始终输出一张图。"""
    from PIL import Image, ImageDraw

    width, pad, gap = 900, 36, 16
    content_w = width - pad * 2
    title_font, body_font = _load_font(40, True), _load_font(24)
    small_font, value_font = _load_font(22), _load_font(40, True)
    blue, ink, muted = "#2f6fed", "#17243b", "#63718a"
    players, details = players or [], details or []
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    def header_lines():
        scope = "战队战绩" if team else "个人战绩"
        result = [(scope, body_font, blue)]
        result += [(line, title_font, ink) for line in _wrap_card_text(title, title_font, content_w)]
        for text in (f"战队：{home_team}", period):
            result += [(line, small_font, muted) for line in _wrap_card_text(text, small_font, content_w)]
        if players:
            text = "参赛 ID：" + "、".join(players[:4])
            if len(players) > 4:
                text += f" 等 {len(players)} 个"
                if details:
                    text += "，完整列表见明细"
            result += [(line, small_font, muted) for line in _wrap_card_text(text, small_font, content_w)]
        return result

    def text_height(lines):
        return sum(font.size + 14 for _, font, _ in lines)

    def draw_header(draw, lines):
        y = pad
        for text, font, color in lines:
            draw.text((pad, y), text, font=font, fill=color)
            y += font.size + 14
        return y + 12

    def draw_metrics(draw, data, y):
        cell_w = (content_w - gap) // 2
        cell_h = 108
        label_font = body_font
        number_font = value_font
        for i, (label, value) in enumerate(data):
            x = pad + (i % 2) * (cell_w + gap)
            top = y + (i // 2) * cell_h
            draw.rounded_rectangle((x, top, x + cell_w, top + cell_h - gap), radius=14,
                                   fill="#eaf1ff" if i < 2 else "white")
            draw.text((x + 18, top + 8), label, font=label_font, fill=muted)
            # 极端大数也不会越过单元格；只缩小数值字号，不修改数值文本。
            fitting = number_font
            while fitting.getlength(value) > cell_w - 36 and fitting.size > 12:
                fitting = _load_font(fitting.size - 2, True)
            draw.text((x + 18, top + 40), value, font=fitting,
                      fill=blue if label in ("胜率", "总积分") else ink)
        return y + ((len(data) + 1) // 2) * cell_h

    # 多 ID 列与综合列共用指标行；每组最多三个 ID，组间纵向衔接在同一张图内。
    label_w, summary_w = 148, 176
    table_groups = []
    for offset in range(0, len(details), 3):
        group = details[offset:offset + 3]
        id_w = (content_w - label_w - summary_w) // len(group)
        headers = [("指标", label_w), ("综合战绩", summary_w)] + [(name, id_w) for name, _ in group]
        wrapped = [(_wrap_card_text(name, body_font, cell_w - 24), cell_w) for name, cell_w in headers]
        head_h = max(76, max(len(names) for names, _ in wrapped) * 34 + 24)
        table_groups.append((group, wrapped, head_h))

    def draw_tables(draw, y):
        for group, headers, head_h in table_groups:
            x = pad
            for column, (names, cell_w) in enumerate(headers):
                draw.rectangle((x, y, x + cell_w, y + head_h), fill="#dce8ff" if column == 1 else "#eaf1ff")
                text_y = y + (head_h - len(names) * 34) / 2
                for name in names:
                    draw.text((x + cell_w / 2, text_y + 17), name, font=body_font, fill=blue, anchor="mm")
                    text_y += 34
                x += cell_w
            y += head_h
            values = [dict(data) for _, data in group]
            for row, (label, summary) in enumerate(metrics):
                x = pad
                row_values = [label, summary] + [data.get(label, "—") for data in values]
                for column, ((_, cell_w), value) in enumerate(zip(headers, row_values)):
                    fill = "#eaf1ff" if column == 1 else ("white" if row % 2 == 0 else "#f8faff")
                    draw.rectangle((x, y, x + cell_w, y + 58), fill=fill)
                    font = body_font if column == 0 else _load_font(32, True)
                    while font.getlength(value) > cell_w - 24 and font.size > 12:
                        font = _load_font(font.size - 2, column != 0)
                    draw.text((x + cell_w / 2, y + 29), value, font=font,
                              fill=muted if column == 0 else ink, anchor="mm")
                    x += cell_w
                y += 58
            y += 24
        return y

    lines = header_lines()
    chart_h = 450 if points and not trend_note else 200
    header_h = pad + text_height(lines) + 12
    metrics_h = (sum(head_h + len(metrics) * 58 + 24 for _, _, head_h in table_groups)
                 if details else ((len(metrics) + 1) // 2) * 108)
    height = header_h + metrics_h + chart_h + 76
    img = Image.new("RGB", (width, height), _LETTER_PAPER)
    _draw_dragon_border(img)
    draw = ImageDraw.Draw(img)
    y = draw_header(draw, lines)
    y = (draw_tables(draw, y) if details else draw_metrics(draw, metrics, y)) + 8
    if points and not trend_note:
        trend = _trend_image(points, "友谊赛整场累计胜率" if team else "友谊对局累计胜率",
                             content_w, chart_h, scale=1.4)
        img.paste(trend, (pad, y))
        trend.close()
    else:
        draw.rounded_rectangle((pad, y, width - pad, y + chart_h), radius=16, fill="white")
        draw.text((width // 2, y + chart_h // 2), trend_note or "本期暂无友谊胜负记录",
                  font=body_font, fill=muted, anchor="mm")
    draw.text((pad, height - 60), "平局不计胜率 · 踢馆积分单独统计", font=small_font, fill=muted)
    img.save(out_path)
    img.close()
    return [out_path.resolve()]

_RANK_INK = "#182d2c"
_RANK_MUTED = "#516665"
_RANK_ACCENT = "#126357"
_TEAM_BG = "#eaf4ef"
_HEADER_BG = "#f3f6f5"
_ROW_STRIPE = "#fafcfb"
_ROW_LINE = "#e6edeb"
_BORDER = "#d6e2de"
_MEDAL = {
    1: ("#f8eed6", "#78500f"),
    2: ("#eaf0f4", "#435969"),
    3: ("#f5eae3", "#784931"),
}
_CELL_PAD_X = 15


def make_ranking_image(
    cells: list[list[object]],
    aligns: list[str],
    title: str,
    out_path: Path,
    max_rows: int | None = 30,
    panel: list[tuple[str, str]] | None = None,
) -> Path:
    """把排行单元格网格渲染成 PNG 表格图片（浅色简洁风格）。

    Args:
        cells: stats.build_ranking_cells 的输出（首行=表头，其后为数据行）。
        aligns: 各列对齐方式（"left"/"right"/"center"），表头行同样适用。
        title: 图片顶部标题。
        out_path: PNG 保存路径（目录自动创建）。
        max_rows: 最多渲染的数据行数，超出部分以省略行提示；传 None 则显示全部。
        panel: 可选的 `(指标, 数值)` 列表，由 `stats.build_team_panel` 生成。
            指标和数值分别作为两行，紧贴队员榜上方。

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

    font_title = _load_font(25, bold=True)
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
    title_h = 68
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
    rank_h = head_h + row_h * len(shown) + note_h
    team_h = metric_head_h + metric_row_h if panel else 0
    right = margin + table_w
    img_w = 2 * margin + table_w
    img_h = 2 * paper_margin_y + title_h + team_h + rank_h + footer_h

    img = Image.new("RGB", (img_w, img_h), _LETTER_PAPER)
    _draw_dragon_border(img)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((margin, paper_margin_y, right, img_h - paper_margin_y), radius=14,
                           fill="white", outline=_BORDER)

    draw.text((margin + _CELL_PAD_X, paper_margin_y + title_h / 2), title, font=font_title,
              fill=_RANK_INK, anchor="lm")

    def draw_cell(x, y, w, h, text, font, fill, align, badge=None):
        t = str(text)
        text_w = font.getlength(t)
        if align == "left":
            tx = x + _CELL_PAD_X
        elif align == "center":
            tx = x + (w - text_w) / 2
        else:  # right
            tx = x + w - _CELL_PAD_X - text_w
        center_y = y + h / 2
        if badge:
            draw.rounded_rectangle((tx - 8, center_y - 12, tx + text_w + 8, center_y + 12),
                                   radius=12, fill=badge)
        draw.text((tx, center_y), t, font=font, fill=fill, anchor="lm")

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
            draw_cell(xs[c], y, widths[c], header_h, label, font_head, _RANK_MUTED, alignments[c])
        if not ranked:
            for x in xs[1:-1]:
                draw.line((x, top + 16, x, top + background_h - 16), fill=_BORDER)
        y += header_h

        for i, row in enumerate(rows):
            if ranked:
                if i % 2 == 1:
                    draw.rectangle((margin + 1, y, right - 1, y + data_h - 1), fill=_ROW_STRIPE)
                draw.line((margin + 1, y, right - 1, y), fill=_ROW_LINE)
            for c, w in enumerate(widths):
                value = row[c]
                fill = _RANK_ACCENT if header[c] in accent_labels else _RANK_INK
                badge, fill = _MEDAL.get(value, (None, fill)) if ranked and c == 0 else (None, fill)
                draw_cell(xs[c], y, w, data_h, value, fonts[c], fill, alignments[c], badge)
            y += data_h

        if ranked and note_text:
            draw.line((margin + 1, y, right - 1, y), fill=_ROW_LINE)
            draw.text((margin + _CELL_PAD_X, y + note_h / 2), note_text,
                      font=font_note, fill=_RANK_MUTED, anchor="lm")

    y = paper_margin_y + title_h
    if panel:
        draw_table(team_header, [team_values], team_widths, team_fonts, y, ["center"] * len(team_header))
    draw_table(rank_header, shown, rank_widths, rank_fonts, y + team_h, aligns, ranked=True)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_path))
    return out_path.resolve()
