"""排行表格与胜率趋势图片渲染测试。"""

from PIL import Image, ImageChops, ImageColor

import chart
import pytest
from stats import build_ranking_cells, rank_aligns


@pytest.mark.parametrize('count', [0, 2, 7])
def test_record_images_include_summary_all_ids_and_trend_in_one_image(tmp_path, monkeypatch, count):
    from PIL import ImageDraw
    from stats import build_record_metrics
    texts = []
    original = ImageDraw.ImageDraw.text
    def capture(self, xy, text, *args, **kwargs):
        texts.append(str(text))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', capture)
    players = [f'示例 玩家{i}' for i in range(count)]
    metrics = build_record_metrics(dict(wins=7, losses=3, draws=1, total=11, raid_points=2))
    points = [dict(date='2026-07-01', win_rate=70, total=10)]
    paths = chart.make_record_images('云玩家', 'a队', '2026-07-01 至 2026-07-31', metrics,
                                    points, tmp_path / 'nested' / 'card.png', players=players,
                                    details=[(p, metrics) for p in players])
    assert len(paths) == 1
    for index, path in enumerate(paths):
        with Image.open(path) as img:
            assert img.width == 900 and img.height > 600
            if index == 0:
                assert img.height > img.width
            assert img.height < 4000  # 多组 ID 在单图内纵向续接，宽度保持适合手机。
            assert img.mode == 'RGB'
    assert '友谊对局累计胜率' in texts and '70%' in texts
    assert all(name in texts for name in players)
    assert points == [dict(date='2026-07-01', win_rate=70, total=10)]


def test_card_name_wrap_preserves_every_character_and_space():
    name = '示例  玩家' * 40
    font = chart._load_font(24)
    lines = chart._wrap_card_text(name, font, 300)
    assert ''.join(lines) == name
    assert len(lines) > 1 and all(font.getlength(line) <= 300 for line in lines)


def test_multiple_id_columns_are_beside_summary_and_above_the_trend(tmp_path, monkeypatch):
    from PIL import ImageDraw
    from stats import build_record_metrics
    placed = []
    original = ImageDraw.ImageDraw.text
    def capture(self, xy, text, *args, **kwargs):
        placed.append((str(text), xy, kwargs.get('anchor')))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', capture)
    metrics = build_record_metrics(dict(wins=7, losses=3))
    paths = chart.make_record_images('云玩家', 'a队', '七月', metrics,
                                    [dict(date='2026-07-01', win_rate=70, total=10)],
                                    tmp_path / 'combined.png', details=[('萌新', metrics), ('遗老', metrics)])
    assert len(paths) == 1
    positions = {text: xy for text, xy, _ in placed if text in ('综合战绩', '萌新', '遗老')}
    assert positions['综合战绩'][0] < positions['萌新'][0] < positions['遗老'][0]
    assert len({xy[1] for xy in positions.values()}) == 1
    assert sum(text == '70%' and anchor == 'mm' for text, _, anchor in placed) == 3
    assert sum(text == '70%' and anchor == 'ms' for text, _, anchor in placed) == 1


def test_role_summary_without_details_has_no_dangling_detail_hint(tmp_path, monkeypatch):
    from PIL import ImageDraw
    texts = []
    original = ImageDraw.ImageDraw.text
    def capture(self, xy, text, *args, **kwargs):
        texts.append(str(text))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', capture)
    paths = chart.make_record_images('云玩家', 'a队', '七月', [('胜率', '0%')], [],
                                    tmp_path / 'role.png', players=[f'示例选手{i}' for i in range(7)])
    assert len(paths) == 1
    assert '等 7 个' in ''.join(texts) and '见明细' not in ''.join(texts)


def test_embedded_trend_keeps_daily_labels_readable_for_constant_month(monkeypatch):
    from PIL import ImageDraw
    boxes = []
    original = ImageDraw.ImageDraw.text
    def capture(self, xy, text, *args, **kwargs):
        if kwargs.get('anchor') == 'ms' and kwargs.get('fill') == chart._ACCENT_INK:
            boxes.append(self.textbbox(xy, text, font=kwargs['font'], anchor='ms', stroke_width=2))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', capture)
    points = [dict(date=f'2026-07-{d:02}', win_rate=60, total=d * 5) for d in range(1, 32)]
    img = chart._trend_image(points, '友谊对局累计胜率', 836, 450, scale=1.4)
    img.close()
    assert len(boxes) == 31
    for i, a in enumerate(boxes):
        assert 50 <= a[1] < a[3] <= 373
        assert not any(a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]
                       for b in boxes[:i])


@pytest.mark.parametrize('note', [None, '趋势暂时不可用'])
def test_empty_record_card_distinguishes_no_trend_from_query_failure(tmp_path, monkeypatch, note):
    from PIL import ImageDraw
    texts = []
    original = ImageDraw.ImageDraw.text
    def capture(self, xy, text, *args, **kwargs):
        texts.append(str(text))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', capture)
    chart.make_record_images('a队', 'a队', '2026-07-01 至 2026-07-31', [('胜率', '0%')],
                             [], tmp_path / 'empty.png', team=True, trend_note=note)
    assert (note or '本期暂无友谊胜负记录') in texts
    assert '友谊对局累计胜率' not in texts


@pytest.mark.parametrize("rates", [
    [55, 57, 60], [55, 55.1, 55.2], [60], [60, 60],
    [0], [100], [0, 0], [100, 100], [0, 1], [99, 100], [0, 100],
    [35.7, 60], [60.3, 60.3], [4.9], [94.9, 95.1], [64.9], [65],
])
def test_win_rate_axis_covers_values_without_excessive_zoom(rates):
    ticks = chart._win_rate_ticks(rates)
    assert 0 <= ticks[0] <= min(rates) <= max(rates) <= ticks[-1] <= 100
    assert ticks[-1] - max(rates) <= 5
    assert ticks[-1] % 5 == 0
    assert all(isinstance(tick, int) for tick in ticks)
    assert len({b - a for a, b in zip(ticks, ticks[1:])}) == 1
    assert 5 <= ticks[-1] - ticks[0] <= 100
    if max(rates) >= 5:
        assert ticks[-1] - ticks[0] >= 10
    assert ticks == sorted(set(ticks))
    if max(rates) - min(rates) <= 10:
        assert ticks[-1] - ticks[0] <= 20


def test_trend_small_changes_are_visible_in_rendered_curve(tmp_path):
    """54%–56% 的变化应占足够像素，防止坐标仍按固定 0–100 绘制。"""
    points = [
        {"date": f"2026-10-{i + 1:02d}", "win_rate": rate, "total": 100 + i}
        for i, rate in enumerate([54, 55, 56, 55.5])
    ]
    original = [p.copy() for p in points]
    out = tmp_path / "nested" / "trend.png"
    assert chart.make_trend_chart(points, "云玩家 胜率走势", out) == out.resolve()
    with Image.open(out) as img:
        assert img.format == "PNG" and img.size == (960, 480)
        # 仅检查绘图区的胜率线，避免图例或文字干扰。
        ink = ImageColor.getrgb(chart._ACCENT_INK)
        ys = [y for y in range(50, 426) for x in range(80, 871)
              if img.getpixel((x, y)) == ink]
    assert max(ys) - min(ys) >= 60
    assert points == original


@pytest.mark.parametrize("rates,totals", [
    ([0], [0]), ([100], [1]), ([60, 60], [10, 20]),
    ([0, 100], [1, 10]), ([100, 100], [10, 20]),
])
def test_trend_renders_single_flat_and_boundary_data(tmp_path, rates, totals):
    points = [{"date": f"2026-10-{i + 1:02d}", "win_rate": rate, "total": total}
              for i, (rate, total) in enumerate(zip(rates, totals))]
    with Image.open(chart.make_trend_chart(points, "示例趋势", tmp_path / "trend.png")) as img:
        assert img.size == (960, 480)


def test_trend_empty_data_raises(tmp_path):
    with pytest.raises(ValueError, match="无可绘制的数据点"):
        chart.make_trend_chart([], "示例趋势", tmp_path / "empty.png")


@pytest.mark.parametrize('width,height,scale', [(960, 480, 1), (836, 450, 1.4)])
@pytest.mark.parametrize('count', [1, 2, 31])
def test_trend_points_have_symmetric_horizontal_space_and_aligned_dates(monkeypatch, width, height, scale, count):
    from PIL import ImageDraw
    dots, dates, games = [], [], []
    original_ellipse = ImageDraw.ImageDraw.ellipse
    original_text = ImageDraw.ImageDraw.text
    def capture_ellipse(draw, xy, *args, **kwargs):
        if kwargs.get('fill') == chart._ACCENT_INK:
            dots.append((xy[0] + xy[2]) / 2)
        return original_ellipse(draw, xy, *args, **kwargs)
    def capture_text(draw, xy, text, *args, **kwargs):
        if kwargs.get('anchor') == 'ma':
            dates.append((xy[0], text))
        return original_text(draw, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'ellipse', capture_ellipse)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', capture_text)
    def capture_games(draw, start, end):
        if start[1] != end[1]:
            games.append((start[0], end[0]))
    monkeypatch.setattr(chart, '_dashed_line', capture_games)
    points = [dict(date=f'2026-07-{d:02}', win_rate=60, total=d) for d in range(1, count + 1)]
    chart._trend_image(points, '示例趋势', width, height, scale).close()
    left, right = round(80 * scale), width - round(90 * scale)
    assert len(dots) == count
    assert dots[0] - left == pytest.approx(right - dots[-1])
    assert dots[0] - left >= 24 * scale
    if count == 1:
        assert dots == [(left + right) / 2]
    else:
        assert [end - start for start, end in zip(dots, dots[1:])] == pytest.approx([dots[1] - dots[0]] * (count - 1))
        assert games == list(zip(dots, dots[1:]))
    assert all(x == dots[int(date[-2:]) - 1] for x, date in dates)


def test_trend_win_rate_zoom_does_not_change_games_axis(tmp_path, monkeypatch):
    lines = []
    def capture_games(draw, start, end):
        if start[1] != end[1]:
            lines.append((start, end))
    monkeypatch.setattr(chart, "_dashed_line", capture_games)
    for index, rates in enumerate(([54, 55, 56], [0, 50, 100])):
        points = [{"date": f"2026-10-{i + 1:02d}", "win_rate": rate, "total": 10 * (i + 1)}
                  for i, rate in enumerate(rates)]
        chart.make_trend_chart(points, "示例趋势", tmp_path / f"{index}.png")
    assert len(lines) == 4 and lines[:2] == lines[2:]


def test_trend_labels_each_point_with_actual_percentage(tmp_path, monkeypatch):
    from PIL import ImageDraw

    labels = []
    original_text = ImageDraw.ImageDraw.text

    def capture_text(draw, xy, text, *args, **kwargs):
        if kwargs.get("anchor") == "ms":
            labels.append((xy, text))
        return original_text(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture_text)
    points = [{"date": f"2026-10-{i + 1:02d}", "win_rate": rate, "total": 10 + i}
              for i, rate in enumerate([55.0, 59.4, 100.0])]
    chart.make_trend_chart(points, "示例趋势", tmp_path / "labels.png")
    assert [text for _, text in labels] == ["55%", "59.4%", "100%"]
    ticks = chart._win_rate_ticks([p["win_rate"] for p in points])
    for ((x, y), _), point in zip(labels, points):
        point_y = 50 + 360 * (1 - (point["win_rate"] - ticks[0]) / (ticks[-1] - ticks[0]))
        assert y < point_y


def _rows():
    return [
        {"player": "老千", "points": 6.0, "wins": 6, "losses": 2, "draws": 1,
         "total": 9, "friendship": 3, "wushuang": 2},
        {"player": "牌大", "points": 2.5, "wins": 5, "losses": 5, "draws": 0,
         "total": 10, "friendship": 3, "wushuang": 1},
        {"player": "一吻便杀狗", "points": 1.33, "wins": 4, "losses": 5, "draws": 2,
         "total": 11, "friendship": 2, "wushuang": 0},
    ]


def _aligns(cells):
    return rank_aligns(len(cells[0]))


def test_make_ranking_image_basic(tmp_path):
    cells = build_ranking_cells(_rows())
    out = tmp_path / "rank.png"
    p = chart.make_ranking_image(cells, _aligns(cells), "个人积分榜（测试）", out)
    assert p.exists() and p == out.resolve()
    img = Image.open(p)
    assert img.format == "PNG"
    assert img.width > 400 and img.height > 150


def test_make_ranking_image_rows_scale_height(tmp_path):
    rows = _rows() * 12  # 36 行，触发截断
    cells = build_ranking_cells(rows)
    aligns = _aligns(cells)
    h30 = Image.open(chart.make_ranking_image(cells, aligns, "t", tmp_path / "a.png", max_rows=30)).height
    h10 = Image.open(chart.make_ranking_image(cells, aligns, "t", tmp_path / "b.png", max_rows=10)).height
    h1 = Image.open(chart.make_ranking_image(cells, aligns, "t", tmp_path / "c.png", max_rows=1)).height
    assert h30 > h10 > h1
    # max_rows=0 视为 1，不崩溃
    Image.open(chart.make_ranking_image(cells, aligns, "t", tmp_path / "d.png", max_rows=0)).close()


def test_make_ranking_image_long_player_name(tmp_path):
    cells = build_ranking_cells([
        {"player": "这是一个特别特别特别特别特别长的队员名字一吻便杀狗", "points": 1.0,
         "wins": 1, "losses": 0, "draws": 0, "total": 1, "friendship": 1, "wushuang": 0},
    ])
    img = Image.open(
        chart.make_ranking_image(cells, _aligns(cells), "t", tmp_path / "l.png")
    )
    assert img.width > 800


def test_make_ranking_image_no_truncation_renders_all(tmp_path):
    cells = build_ranking_cells(_rows() * 40)  # 120 行
    aligns = _aligns(cells)
    h_all = Image.open(chart.make_ranking_image(cells, aligns, "t", tmp_path / "a.png", max_rows=None)).height
    h_exact = Image.open(chart.make_ranking_image(cells, aligns, "t", tmp_path / "b.png", max_rows=120)).height
    h30 = Image.open(chart.make_ranking_image(cells, aligns, "t", tmp_path / "c.png", max_rows=30)).height
    # max_rows=None 与 恰好不截断 时等高（无省略行、全部渲染）
    assert h_all == h_exact
    assert h_all > h30


def test_make_ranking_image_empty_raises(tmp_path):
    with pytest.raises(ValueError):
        chart.make_ranking_image([["a"]], ["left"], "t", tmp_path / "x.png")
    with pytest.raises(ValueError):
        chart.make_ranking_image([], ["left"], "t", tmp_path / "y.png")


def test_make_ranking_image_with_bonus_column(tmp_path):
    """带奖金列（15 列）也要能渲染 —— 列数与 14 列时不同。"""
    rows = _rows()
    for r in rows:
        r["bonus"] = 130
    cells = build_ranking_cells(rows)
    assert len(cells[0]) == 15
    img = Image.open(
        chart.make_ranking_image(cells, _aligns(cells), "t", tmp_path / "b.png", panel=_panel())
    )
    assert img.format == "PNG"


def _panel():
    return [
        ("总场数", "264"), ("守馆首轮", "1"), ("守馆", "2"), ("踢馆", "13"),
        ("胜场", "158"), ("负场", "106"), ("胜率", "59.8%"), ("积分", "110.56"),
    ]


def test_team_summary_uses_one_header_row_and_one_value_row(tmp_path, monkeypatch):
    from PIL import ImageDraw

    texts = []
    draw_text = ImageDraw.ImageDraw.text

    def capture(draw, xy, text, *args, **kwargs):
        texts.append((xy, text))
        return draw_text(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    cells = build_ranking_cells(_rows()[:1])
    panel = _panel()
    chart.make_ranking_image(cells, _aligns(cells), "t", tmp_path / "p.png", panel=panel)

    assert [text for _, text in texts] == [
        "t", *(label for label, _ in panel), *(value for _, value in panel),
        *(str(cell) for row in cells for cell in row),
    ]
    count = len(panel)
    team_header_y = {xy[1] for xy, _ in texts[1:1 + count]}
    team_value_y = {xy[1] for xy, _ in texts[1 + count:1 + 2 * count]}
    assert len(team_header_y) == len(team_value_y) == 1
    assert max(team_header_y) < min(team_value_y) < texts[1 + 2 * count][0][1]


def test_panel_none_matches_omitted(tmp_path):
    """`panel=None` / 不传 / `[]` 三者尺寸逐像素相同 —— 「默认退化成今天」的契约。

    main.py 里 `/排行 全部` 走的正是 `panel = None` 这条路。
    """
    cells = build_ranking_cells(_rows())
    a = Image.open(chart.make_ranking_image(cells, _aligns(cells), "t", tmp_path / "a.png"))
    b = Image.open(
        chart.make_ranking_image(cells, _aligns(cells), "t", tmp_path / "b.png", 30, None)
    )
    c = Image.open(
        chart.make_ranking_image(cells, _aligns(cells), "t", tmp_path / "c.png", 30, [])
    )
    assert (a.width, a.height) == (b.width, b.height) == (c.width, c.height)


def test_victorian_border_frames_all_chart_outputs_with_one_rule_and_clear_outer_margin(tmp_path, monkeypatch):
    cells = build_ranking_cells(_rows())
    points = [{"date": "2026-12-01", "win_rate": 60, "total": 10}]

    def render(folder):
        ranking = chart.make_ranking_image(cells, _aligns(cells), "示例排行", folder / "rank.png", panel=_panel())
        record, = chart.make_record_images(
            "示例选手", "示例战队", "本月", [("胜率", "60%")], points, folder / "record.png"
        )
        trend = chart.make_trend_chart(points, "示例趋势", folder / "trend.png")
        return ranking, record, trend

    decorated = render(tmp_path / "decorated")
    monkeypatch.setattr(chart, "_draw_victorian_border", lambda image: None)
    for artwork, baseline in zip(decorated, render(tmp_path / "baseline")):
        with Image.open(artwork) as actual, Image.open(baseline) as plain:
            assert actual.size == plain.size
            difference = ImageChops.difference(actual, plain)
            width, height = actual.size
            for side in ((0, 0, width, 16), (0, height - 16, width, height),
                         (0, 32, 16, height - 32), (width - 16, 32, width, height - 32)):
                assert difference.crop(side).getbbox() is not None
            assert difference.getbbox() == (10, 9, width - 10, height - 9)
            assert difference.crop((34, 34, width - 34, height - 34)).getbbox() is None
            for y in range(height - 31, height):
                center = (width // 2 - 40, y, width // 2 + 40, y + 1)
                assert (difference.crop(center).getbbox() is not None) == (y == height - 16)


def test_crest_keeps_source_colors_highlights_and_alpha(tmp_path, monkeypatch):
    path = tmp_path / "art.png"
    pixels = [(0, 155, 245, 255), (171, 84, 36, 255), (255, 255, 255, 255),
              (5, 17, 61, 128), (0, 0, 0, 0)]
    with Image.new("RGBA", (len(pixels), 1)) as art:
        art.putdata(pixels)
        art.save(path)
    monkeypatch.setattr(chart, "_CREST", path)
    paper = ImageColor.getrgb(chart._LETTER_PAPER)
    with Image.new("RGB", (len(pixels), 1), paper) as card:
        chart._draw_crest(card, (0, 0, card.width, 1), opacity=1)
        assert [card.getpixel((x, 0)) for x in range(3)] == [p[:3] for p in pixels[:3]]
        assert card.getpixel((3, 0)) == tuple(round((a*127 + b*128) / 255)
                                             for a, b in zip(paper, pixels[3]))
        assert card.getpixel((4, 0)) == paper


def test_crest_only_tints_the_background_and_keeps_the_embedded_trend_clear(tmp_path, monkeypatch):
    from datetime import datetime
    import mc_arena as mc
    from stats import build_record_metrics

    cells = build_ranking_cells(_rows() * 4)
    metrics = build_record_metrics(dict(wins=7, losses=3))
    points = [dict(date="2026-12-01", win_rate=70, total=10),
              dict(date="2026-12-02", win_rate=60, total=15)]
    now = datetime(2026, 12, 2, tzinfo=mc.BEIJING)
    history = mc.History(mc.Results(1, 1), ((now, 1300), (now, 1320)))
    report = mc.Report("云玩家", mc.Profile(1320, 123, history.monthly), history, now)

    def render(folder, **options):
        chart.make_record_images("云玩家", "KC", "本月", metrics, points, folder / "player.png",
                                 details=[("云玩家", metrics)], **options)
        chart.make_record_images("KC", "KC", "本月", metrics, points, folder / "team.png", team=True, **options)
        chart.make_ranking_image(cells, _aligns(cells), "排行", folder / "rank.png", panel=_panel(), **options)
        chart.make_trend_chart(points, "趋势", folder / "trend.png", **options)
        chart.make_mc_image(report, folder / "mc.png", **options)

    with monkeypatch.context() as hidden:
        hidden.setattr(chart, "_crest_art", lambda path: pytest.fail("默认隐藏时不应加载纹章"))
        render(tmp_path / "plain")
    render(tmp_path / "decorated", show_crest=True)
    monkeypatch.setattr(chart, "_CREST", tmp_path / "missing.png")
    render(tmp_path / "fallback", show_crest=True)
    for name in ("player.png", "team.png", "rank.png", "trend.png", "mc.png"):
        assert (tmp_path / "plain" / name).read_bytes() == (tmp_path / "fallback" / name).read_bytes()
        with Image.open(tmp_path / "decorated" / name) as actual, Image.open(tmp_path / "plain" / name) as plain:
            assert actual.size == plain.size
            diff = ImageChops.difference(actual, plain)
            left, top, right, bottom = diff.getbbox()
            assert 34 < left < right < actual.width - 34
            assert 34 < top < bottom < actual.height - 34
            assert right - left > 200 and bottom - top > 200
            assert max(hi for _, hi in diff.getextrema()) < 50
            foreground = plain.convert("L").point(lambda v: 255 if v < 220 else 0)
            assert ImageChops.multiply(diff.convert("L"), foreground).getbbox() is None
            if name in ("player.png", "team.png"):
                assert bottom < actual.height - 450


@pytest.mark.parametrize("max_rows", [1, None])
def test_team_summary_stacks_without_widening_or_changing_ranking_rows(tmp_path, max_rows):
    cells = build_ranking_cells(_rows() * 12)
    aligns = _aligns(cells)
    base_path = chart.make_ranking_image(cells, aligns, "t", tmp_path / "n.png", max_rows)
    stacked_path = chart.make_ranking_image(cells, aligns, "t", tmp_path / "p.png", max_rows, _panel())
    with Image.open(base_path) as base, Image.open(stacked_path) as stacked:
        assert stacked.width == base.width and stacked.height > base.height
        offset = stacked.height - base.height
        rank_color = ImageColor.getrgb(chart._HEADER_BG)
        team_color = ImageColor.getrgb(chart._TEAM_BG)
        rank_top = next(y for y in range(base.height) if base.getpixel((40, y)) == rank_color)
        # 队员表及省略行仅向下平移，两张表在有效宽度上对齐。
        assert ImageChops.difference(
            base.crop((34, rank_top, base.width - 34, base.height - 34)),
            stacked.crop((34, rank_top + offset, stacked.width - 34, stacked.height - 34)),
        ).getbbox() is None
        team_header_y = next(y for y in range(rank_top + offset) if stacked.getpixel((40, y)) == team_color)
        seam = rank_top + offset - 1
        assert team_header_y == rank_top
        for x in (40, stacked.width - 40):
            assert all(stacked.getpixel((x, y)) == team_color for y in range(team_header_y, seam))
            assert stacked.getpixel((x, seam)) == ImageColor.getrgb(chart._BORDER)


def test_rank_aligns_matches_header_columns():
    """rank_aligns(ncols) 必须与表头列数一致 —— 加列时忘了给它传对列数会在这里炸。

    这正是 §10-11 的回归护栏：对齐列表以前在 main.py / stats.py /
    本文件里各写了一遍，加列时 8 处一起错位，测试还跟着一起错。
    v1.15.0 起全部居中，所以额外钉死「不再有 left/right 混排」。
    """
    header = build_ranking_cells(_rows())[0]
    aligns = rank_aligns(len(header))
    assert len(aligns) == len(header)
    assert set(aligns) == {"center"}

    rows = _rows()
    for r in rows:
        r["bonus"] = 10
    header15 = build_ranking_cells(rows)[0]
    assert len(rank_aligns(len(header15))) == len(header15) == 15
