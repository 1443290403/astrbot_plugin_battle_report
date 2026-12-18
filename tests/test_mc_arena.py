"""全部使用内存 HTTP 传输和模拟时钟，不访问 MC 服务。"""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from PIL import Image

import chart
import mc_arena as mc

NOW = datetime(2026, 12, 17, 18, 0, tzinfo=mc.BEIJING)
USER = {"pt": 1368, "arena_rank": "123", "athletic_win": 63, "athletic_lose": 36,
        "athletic_draw": 1, "athletic_all": 100, "athletic_wl_ratio": "63.00",
        "entertain_win": 350, "exp_rank": 2}


def game(start, name="陆枫", side="a", winner="陆枫", dp=1288.25):
    return {"usernamea": name if side == "a" else "对手",
            "usernameb": name if side == "b" else "对手",
            "type": "athletic", "winner": winner, "start_time": start,
            "pta_ex": 999, "ptb_ex": 998, "pta": dp if side == "a" else 800,
            "ptb": dp if side == "b" else 900}


class Stub:
    def __init__(self, callback, cache_dir=None):
        self.now = 0
        self.calls = []
        self.callback = callback
        self.active = 0
        self.client = mc.MCClient(transport=httpx.MockTransport(self.handle), cache_dir=cache_dir,
                                  clock=lambda: self.now, sleep=self.sleep)

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)

    async def handle(self, request):
        assert self.active == 0
        assert request.method == "GET" and str(request.url).startswith(mc.BASE_URL)
        if self.calls:
            assert self.now >= self.calls[-1][0] + 0.5 + mc.MIN_INTERVAL
        self.active += 1
        path, params = request.url.path.split("/")[-1], dict(request.url.params)
        self.calls.append((self.now, path, params))
        self.now += 0.5
        try:
            result = self.callback(path, params)
            if asyncio.iscoroutine(result):
                result = await result
            if isinstance(result, httpx.Response):
                return result
            return httpx.Response(200, json=result)
        finally:
            self.active -= 1


def test_athletic_profile_uses_official_ratio_and_detects_missing_player():
    profile = mc.parse_profile(USER)
    assert (profile.dp, profile.rank, profile.results.cells()) == (1368, 123, ("63", "36", "1", "63.00%"))
    with pytest.raises(mc.MCNotFound):
        mc.parse_profile(dict(pt=1000, arena_rank=0, athletic_win=0, athletic_lose=0))
    with pytest.raises(ValueError):
        mc.parse_profile(dict(USER, pt="nan"))
    with pytest.raises(KeyError):
        mc.parse_profile({"error": "bad format"})


def test_month_pagination_beijing_boundary_dp_side_and_cache(tmp_path):
    def respond(path, params):
        if path == "user":
            assert params == {"username": "陆枫"}
            return USER
        assert params["page_num"] == "100" and params["type"] == "1"
        if params["page"] == "1":
            return {"total": 400, "data": [
                game("2026-12-10T10:00:00Z", side="b", dp=1368.5),
                game("2026-11-30T16:00:00Z", winner="对手", dp=1339.25),
                game("2026-12-09T15:00:00Z", winner="none", dp=1350),
            ]}
        assert params["page"] == "2"
        return {"total": 400, "data": [game("2026-11-30T15:59:59Z")]}

    async def run():
        stub = Stub(respond)
        client = stub.client
        report = await client.report("陆枫", group="one", now=NOW)
        assert report.history.monthly.cells() == ("1", "1", "1", "33.33%")
        assert [v for _, v in report.history.points] == [1339.25, 1350, 1368.5]
        assert report.history.points[0][0].day == 1
        assert len(stub.calls) == 3
        assert await client.report("陆枫", group="two", now=NOW) == report
        assert len(stub.calls) == 3
        assert "第 123 名" in report.text() and "33.33%" in report.text()
        path = chart.make_mc_image(report, tmp_path/"mc.png")
        with Image.open(path) as image:
            assert image.width >= 800 and image.height >= 650
        stub.now += mc.CACHE_SECONDS + 1
        refreshed = await client.report("陆枫", group="one", now=NOW)
        assert refreshed.history == report.history
        assert [path for _, path, _ in stub.calls] == ["user", "history", "history", "user"]
    asyncio.run(run())


def _season(count):
    return [game((NOW - timedelta(minutes=400-i)).isoformat(), dp=1000+i,
                 winner=("陆枫", "对手", "none")[i % 3]) for i in reversed(range(count))]


def _season_stub(rows, cache_dir=None):
    def respond(path, params):
        if path == "user":
            return dict(USER, athletic_all=len(rows), athletic_win=sum(r["winner"] == "陆枫" for r in rows),
                        athletic_lose=sum(r["winner"] == "对手" for r in rows),
                        athletic_draw=sum(r["winner"] == "none" for r in rows), arena_rank=stub.rank)
        page = int(params["page"])
        if page == stub.fail:
            raise httpx.ReadTimeout("offline")
        return {"total": len(rows), "data": rows[(page-1)*100:page*100]}

    stub = Stub(respond, cache_dir)
    stub.rank, stub.fail = 123, None
    return stub


@pytest.mark.parametrize("added, pages", [(0, 0), (1, 1), (3, 1), (101, 2)])
def test_mc_profile_probe_and_incremental_month_updates(added, pages):
    async def run():
        rows = _season(237)
        stub = _season_stub(rows)
        old = await stub.client.report("陆枫", group="one", now=NOW)
        assert len(old.history.points) == 237 and len(stub.calls) == 4
        rows[:] = _season(237 + added)
        stub.rank = 77
        assert await stub.client.report("陆枫", group="two", now=NOW) == old
        assert len(stub.calls) == 4
        stub.now += mc.CACHE_SECONDS + 1
        a, b = await asyncio.gather(*(stub.client.report("陆枫", group=g, now=NOW)
                                      for g in ("one", "two")))
        assert a == b and a.profile.rank == 77
        assert a.history.monthly.cells()[:3] == a.profile.results.cells()[:3]
        assert [v for _, v in a.history.points] == list(range(1000, 1237+added))
        assert [path for _, path, _ in stub.calls[4:]] == ["user"] + ["history"] * pages
        assert not stub.client._pending and not stub.client._groups
    asyncio.run(run())


@pytest.mark.parametrize("change", ["corrected_overlap", "fewer_games", "corrected_winner", "dp_only"])
def test_mc_corrections_fall_back_to_normal_pagination(change):
    async def run():
        rows = _season(237)
        stub = _season_stub(rows)
        await stub.client.report("陆枫", group="one", now=NOW)
        stub.now += mc.CACHE_SECONDS + 1
        if change == "corrected_overlap":
            rows[:] = _season(238)
            rows[50]["pta"] = 1555
        elif change == "fewer_games":
            rows.pop()
        elif change == "corrected_winner":
            rows[0]["winner"] = "陆枫"
        else:
            original = stub.callback
            stub.callback = lambda path, args: (dict(original(path, args), pt=1456)
                                                if path == "user" else original(path, args))
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert not report.history.note
        assert [v for _, v in report.history.points] == [row["pta"] for row in reversed(rows)]
        assert [path for _, path, _ in stub.calls[4:]] == ["user"] + ["history"] * 3
    asyncio.run(run())


def test_mc_disk_cache_restart_partial_failure_and_recovery(tmp_path):
    async def run():
        rows = _season(237)
        stub = _season_stub(rows, tmp_path)
        old = await stub.client.report("陆枫", group="one", now=NOW)
        await stub.client.close()
        path, = tmp_path.glob("*.json")
        data = path.read_bytes()
        assert "陆枫" not in path.name and "对手" not in data.decode()
        stub = _season_stub(rows, tmp_path)
        assert await stub.client.report("陆枫", group="two", now=NOW) == old
        assert [p for _, p, _ in stub.calls] == ["user"]
        rows[:] = _season(338)
        stub.fail = 2
        stub.now += mc.CACHE_SECONDS + 1
        partial = await stub.client.report("陆枫", group="one", now=NOW)
        assert partial.history.note and partial.history.monthly is None
        assert len(partial.history.points) == 100 and path.read_bytes() == data
        await stub.client.close()
        stub = _season_stub(rows, tmp_path)
        recovered = await stub.client.report("陆枫", group="three", now=NOW)
        assert len(recovered.history.points) == 338 and len(stub.calls) == 3
        assert path.read_bytes() != data
        await stub.client.close()
        path.write_text("corrupt")
        stub = _season_stub(rows, tmp_path)
        assert await stub.client.report("陆枫", group="one", now=NOW) == recovered
        assert len(stub.calls) == 5
    asyncio.run(run())


def test_mc_disk_cache_respects_month_and_falls_back_when_unwritable(tmp_path):
    async def run():
        rows = _season(5)
        stub = _season_stub(rows, tmp_path)
        await stub.client.report("陆枫", group="one", now=NOW)
        await stub.client.close()
        stub = _season_stub(rows, tmp_path)
        report = await stub.client.report("陆枫", group="two", now=NOW.replace(year=2027, month=1))
        assert not report.history.points and len(stub.calls) == 2
        bad_dir = tmp_path / "not_a_dir"
        bad_dir.write_text("reserved")
        stub = _season_stub(rows, bad_dir)
        a = await stub.client.report("陆枫", group="one", now=NOW)
        stub.now += mc.CACHE_SECONDS + 1
        b = await stub.client.report("陆枫", group="one", now=NOW)
        assert not a.history.note and a == b and len(stub.calls) == 3
        assert bad_dir.read_text() == "reserved"
    asyncio.run(run())


def test_lagging_history_does_not_replace_complete_cache(tmp_path):
    async def run():
        rows = _season(237)
        stub = _season_stub(rows, tmp_path)
        await stub.client.report("陆枫", group="one", now=NOW)
        path, = tmp_path.glob("*.json")
        previous = path.read_bytes()
        fresh = _season_stub(_season(238))
        old_response = stub.callback
        stub.callback = lambda p, args: (fresh.callback(p, args) if p == "user"
                                         else old_response(p, args))
        stub.now += mc.CACHE_SECONDS + 1
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert "尚未同步" in report.history.note and report.history.monthly is None
        assert path.read_bytes() == previous
        stub.now += 61
        rows[:] = _season(238)
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert not report.history.note and len(report.history.points) == 238
        assert path.read_bytes() != previous
    asyncio.run(run())


def test_mc_month_cache_is_bounded_and_uses_exact_names(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "MONTH_CACHE_LIMIT", 2)
    unrelated = tmp_path / "v1-notes.json"
    unrelated.write_text("keep")

    async def run():
        def respond(path, params):
            if path == "user":
                return USER
            name = params["username"]
            return {"total": 1, "data": [game(NOW.isoformat(), name=name, winner=name)]}

        stub = Stub(respond, tmp_path)
        for name in ("Ice", "ice", "../名字"):
            await stub.client.report(name, group="one", now=NOW)
        assert len(stub.calls) == 6 and len(stub.client._months) == 2
        assert len(list(tmp_path.glob("*.json"))) == 3
        assert unrelated.read_text() == "keep"
        assert all(len(p.stem) == 67 for p in tmp_path.glob("*.json") if p != unrelated)
    asyncio.run(run())


def test_trend_and_stats_only_use_this_month_on_a_mixed_page():
    def respond(path, params):
        if path == "user":
            return USER
        assert params["page"] == "1"
        return {"total": 200, "data": [
            game((NOW + timedelta(minutes=1)).isoformat(), dp=1999),
            game(NOW.isoformat(), side="b", dp=1350),
            game("2026-11-30T16:00:00Z", dp=1300),
            game("2026-11-30T15:59:59Z", winner="对手", dp=1299),
        ]}

    async def run():
        stub = Stub(respond)
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.monthly.cells() == ("2", "0", "0", "100.00%")
        assert [dp for _, dp in report.history.points] == [1300, 1350]
        assert "本月 D.P" in report.text() and "1300.00 → 1350.00" in report.text()
        assert "1299" not in report.text() and "1999" not in report.text()
        assert len(stub.calls) == 2
    asyncio.run(run())


def test_only_older_games_show_no_trend_but_keep_lifetime_stats(tmp_path):
    async def run():
        stub = Stub(lambda path, _: USER if path == "user" else {
            "total": 500, "data": [game("2026-11-30T15:59:59Z", dp=1299)]})
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.monthly.cells() == ("0", "0", "0", "—")
        assert not report.history.points and not report.history.note
        assert report.profile.results.wins == 63 and report.profile.dp == 1368
        assert "本月暂无" in report.text() and "1299" not in report.text()
        with Image.open(chart.make_mc_image(report, tmp_path/"empty-month.png")) as image:
            assert image.height < 650
        assert len(stub.calls) == 2
    asyncio.run(run())


def test_more_than_100_this_month_includes_all_games_in_trend_and_stats():
    def respond(path, params):
        if path == "user":
            return USER
        start = (int(params["page"])-1)*100
        return {"total": "111", "data": [
            game((NOW-timedelta(minutes=i)).isoformat(), dp=1200-i)
            for i in range(start, min(start+100, 111))]}

    async def run():
        stub = Stub(respond)
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.monthly.wins == 111
        assert [dp for _, dp in report.history.points] == list(range(1090, 1201))
        assert len(stub.calls) == 3
    asyncio.run(run())


def test_mc_ticks_use_nearest_games_and_always_include_both_endpoints():
    assert list(chart._mc_tick_indices(0)) == []
    for count in range(1, mc.PAGE_SIZE * mc.MAX_PAGES + 1):
        ticks = list(chart._mc_tick_indices(count))
        assert len(ticks) == min(count, 5)
        assert ticks[0] == 0 and ticks[-1] == count - 1
        if count <= 5:
            assert ticks == list(range(count))
        if count > 1:
            gaps = [b - a for a, b in zip(ticks, ticks[1:])]
            assert min(gaps) > 0 and max(gaps) - min(gaps) <= 1
            assert all(abs(index - i * (count - 1) / (len(ticks) - 1)) <= 0.5
                       for i, index in enumerate(ticks))


@pytest.mark.parametrize("count", [1, 2, 5, 6, 7, 8, 9, 10, 11, 12, 17, 20, 111, 1000])
def test_mc_chart_tick_labels_match_plotted_games(tmp_path, monkeypatch, count):
    from PIL import ImageDraw

    labels = []
    dots = []
    original_text, original_dot = ImageDraw.ImageDraw.text, ImageDraw.ImageDraw.ellipse

    def capture_label(draw, xy, text, *args, **kwargs):
        if text.startswith("第") and text.endswith("场"):
            labels.append((int(text[1:-1]), xy[0]))
        return original_text(draw, xy, text, *args, **kwargs)

    def capture_dot(draw, box, *args, **kwargs):
        if kwargs.get("fill") in (chart._ACCENT_INK, chart._GAMES_INK):
            dots.append((box[0] + box[2]) / 2)
        return original_dot(draw, box, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture_label)
    monkeypatch.setattr(ImageDraw.ImageDraw, "ellipse", capture_dot)
    points = tuple((NOW - timedelta(minutes=count-i), 1300+i) for i in range(count))
    history = mc.History(mc.Results(count, 0, 0, 100), points)
    report = mc.Report("陆枫", mc.parse_profile(USER), history, NOW)
    chart.make_mc_image(report, tmp_path / "ticks.png")
    assert len(labels) == min(count, 5)
    assert labels[0][0] == 1 and labels[-1][0] == count
    expected = {8: [1, 3, 5, 6, 8], 9: [1, 3, 5, 7, 9], 20: [1, 6, 11, 15, 20]}
    if count in expected:
        assert [game for game, _ in labels] == expected[count]
    if count <= 24:
        assert len(dots) == count
        assert all(x == pytest.approx(dots[game-1]) for game, x in labels)
    gaps = [b[1] - a[1] for a, b in zip(labels, labels[1:])]
    if gaps:
        assert max(gaps) - min(gaps) <= (labels[-1][1] - labels[0][1]) / (count-1) + 0.01
        assert min(gaps) > 90


def test_partial_trend_keeps_complete_pages_only_in_time_order():
    def respond(path, params):
        if path == "user":
            return USER
        page = int(params["page"])
        rows = [game((NOW - timedelta(hours=page)).isoformat(), dp=1300-page)]
        if page == 3:
            rows.append({"start_time": "invalid"})
        return {"total": 400, "data": rows}

    async def run():
        stub = Stub(respond)
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.monthly is None and report.history.note
        assert [dp for _, dp in report.history.points] == [1298, 1299]
        assert len(stub.calls) == 4
    asyncio.run(run())


def test_no_games_and_month_rollover_are_not_fetch_failures(tmp_path):
    async def run():
        stub = Stub(lambda p, args: USER if p == "user" else {"total": 0, "data": []})
        for date in (NOW, NOW.replace(month=11)):
            report = await stub.client.report("陆枫", group="one", now=date)
            assert report.history.monthly.cells() == ("0", "0", "0", "—")
            assert not report.history.note
            assert chart.make_mc_image(report, tmp_path/"empty.png").is_file()
        assert len(stub.calls) == 3
    asyncio.run(run())


def test_distinct_group_queues_are_bounded_and_interleave_without_http_overlap():
    async def run():
        ready, release = asyncio.Event(), asyncio.Event()

        async def respond(path, params):
            if params["username"] == "A0" and path == "user":
                ready.set()
                await release.wait()
            return USER if path == "user" else {"total": 0, "data": []}

        stub = Stub(respond)
        client = stub.client
        a = [asyncio.create_task(client.report("A0", group="alpha", now=NOW))]
        await ready.wait()
        a += [asyncio.create_task(client.report(f"A{i}", group="alpha", now=NOW))
              for i in range(1, mc.GROUP_CAPACITY)]
        await asyncio.sleep(0)
        with pytest.raises(mc.MCError, match="本群"):
            await client.report("A-extra", group="alpha", now=NOW)
        b = asyncio.create_task(client.report("B", group="beta", now=NOW))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(*a, b)
        assert [(path, params["username"]) for _, path, params in stub.calls[:3]] == [
            ("user", "A0"), ("user", "B"), ("history", "A0")]
        assert len(stub.calls) == 2 * (mc.GROUP_CAPACITY + 1)
        assert not client._pending and not client._groups
    asyncio.run(run())


def test_cross_group_lookups_coalesce_even_when_a_caller_cancels():
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def respond(path, params):
            assert params["username"] == "Ice +&枫"
            if path == "user":
                started.set()
                await release.wait()
                return USER
            return {"total": 0, "data": []}

        stub = Stub(respond)
        client = stub.client
        task = asyncio.create_task(client.report("Ice +&枫", group="A"))
        await started.wait()
        other = asyncio.create_task(client.report("Ice +&枫", group="B"))
        third = asyncio.create_task(client.report("Ice +&枫", group="C"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await other == await third
        assert len(stub.calls) == 2
        await client.close()
        with pytest.raises(mc.MCError):
            await client.report("new", group="C")
    asyncio.run(run())


@pytest.mark.parametrize("status,headers,seconds", [
    (403, {}, 900), (429, {"Retry-After": "1800"}, 1800), (503, {}, 60),
    (302, {"Location": "https://example.org"}, 60),
])
def test_remote_denial_freezes_all_groups_no_retry_or_redirect(status, headers, seconds):
    async def run():
        stub = Stub(lambda *_: httpx.Response(status, headers=headers))
        client = stub.client
        with pytest.raises(mc.MCError):
            await client.report("a", group="one")
        stub.now += seconds - 1
        with pytest.raises(mc.MCError, match="休息"):
            await client.report("b", group="two")
        assert len(stub.calls) == 1
        stub.now += 2
        with pytest.raises(mc.MCError):
            await client.report("b", group="two")
        assert len(stub.calls) == 2
    asyncio.run(run())


def test_no_history_after_not_found_and_negative_cache():
    async def run():
        stub = Stub(lambda *_: dict(pt=1000, arena_rank=0, athletic_win=0, athletic_lose=0))
        for group in ("one", "two"):
            with pytest.raises(mc.MCNotFound):
                await stub.client.report("missing", group=group)
        assert len(stub.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["empty", "duplicate", "bad_data", "timeout", "limit", "wrong_player"])
def test_incomplete_history_never_presents_partial_month_as_complete(failure, monkeypatch):
    def respond(path, params):
        if path == "user":
            return USER
        if params["page"] == "1" or failure == "duplicate":
            return {"total": 222, "data": [game(NOW.isoformat())]}
        if failure == "timeout":
            raise httpx.ReadTimeout("test")
        if failure == "bad_data":
            return {"data": "not a list"}
        if failure == "wrong_player":
            return {"total": 222, "data": [game(NOW.isoformat(), name="else")]}
        return {"total": 222, "data": []}

    async def run():
        if failure == "limit":
            monkeypatch.setattr(mc, "MAX_PAGES", 1)
        stub = Stub(respond)
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.note and report.history.monthly is None
        assert report.history.points == ((NOW, 1288.25),)
        assert report.profile.rank == 123 and "本月  — 胜" in report.text()
        assert len(stub.calls) == (2 if failure == "limit" else 3)
    asyncio.run(run())
