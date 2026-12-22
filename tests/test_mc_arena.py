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
            "type": "athletic", "winner": winner, "start_time": start, "end_time": start,
            "pta_ex": 999, "ptb_ex": 998, "pta": dp if side == "a" else 800,
            "ptb": dp if side == "b" else 900}


class TestStore:
    """仅模拟 SQL 边界，真实的主键、事务与回读另有 MySQL 集成测试。"""
    __test__ = False

    def __init__(self):
        self.profiles = {}
        self.months = {}
        self.writes = []

    async def get_mc_profile(self, name):
        return self.profiles.get(name)

    async def get_mc_battles(self, name, month):
        rows = self.months.get((name, month), {}).values()
        return sorted(rows, key=lambda r: (r["start_time"], r["end_time"]), reverse=True)

    async def sync_mc_data(self, name, month, profile, revision, total, count, changed, removed,
                           *, needs_refresh=False):
        self.writes.append((len(changed), len(removed)))
        self.profiles[name] = dict(
            pt=profile.dp, arena_rank=profile.rank, athletic_all=profile.results.total,
            athletic_win=profile.results.wins, athletic_lose=profile.results.losses,
            athletic_wl_ratio=profile.results.rate,
            sync_month=month, history_total=total, month_count=count, needs_refresh=needs_refresh, revision=revision+1)
        items = self.months.setdefault((name, month), {})
        for key in removed:
            del items[key]
        fields = ("usernamea", "usernameb", "start_time", "end_time", "winner",
                  "pta", "ptb", "userscorea", "userscoreb")
        for game in changed:
            items[game.identity] = dict(zip(fields, game.values, strict=True))
        assert len(items) == count
        return await self.get_mc_battles(name, month)


class Stub:
    def __init__(self, callback, db=None):
        self.now = 0
        self.calls = []
        self.callback = callback
        self.active = 0
        self.last_history_end = None
        self.db = db or TestStore()
        self.client = mc.MCClient(self.db, transport=httpx.MockTransport(self.handle),
                                  clock=lambda: self.now, sleep=self.sleep)

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)

    async def handle(self, request):
        assert self.active == 0
        assert request.method == "GET" and str(request.url).startswith(mc.BASE_URL)
        path, params = request.url.path.split("/")[-1], dict(request.url.params)
        if path == "history" and self.last_history_end is not None:
            assert self.now >= self.last_history_end + 3
        self.active += 1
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
            if path == "history":
                self.last_history_end = self.now


def test_athletic_profile_counts_only_wins_and_losses_and_detects_missing_player():
    profile = mc.parse_profile(USER)
    assert (profile.dp, profile.rank, profile.results.cells()) == (1368, 123, ("63", "36", "63.64%"))
    assert profile.counters == (99, 63, 36)
    assert mc.parse_profile(dict(USER, athletic_draw=0, athletic_all=99)) == profile
    assert mc.parse_profile(dict(USER, athletic_win=0, athletic_lose=0)).results.cells() == ("0", "0", "—")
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
        assert report.history.monthly.cells() == ("1", "1", "50.00%")
        assert [v for _, v in report.history.points] == [1339.25, 1368.5]
        assert report.history.points[0][0].day == 1
        assert len(stub.calls) == 3
        assert await client.report("陆枫", group="two", now=NOW) == report
        assert len(stub.calls) == 3
        assert "第 123 名" in report.text() and "50.00%" in report.text()
        assert "平" not in report.text() and "北京时间" not in report.text()
        assert "1350" not in report.text() and stub.db.writes == [(2, 0)]
        path = chart.make_mc_image(report, tmp_path/"mc.png")
        with Image.open(path) as image:
            assert image.width >= 800 and image.height >= 650
        stub.now += mc.CACHE_SECONDS + 1
        refreshed = await client.report("陆枫", group="one", now=NOW)
        assert refreshed.history == report.history
        assert [path for _, path, _ in stub.calls] == ["user", "history", "history", "user"]
    asyncio.run(run())


def test_undecided_rows_count_only_towards_remote_pagination():
    async def run():
        rows = [game((NOW-timedelta(minutes=i)).isoformat(), winner=winner)
                for i, winner in enumerate((None, "", "none", "draw", "DRAW", "  "))]
        stub = Stub(lambda path, _: USER if path == "user" else {"total": len(rows), "data": rows})
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.monthly.cells() == ("0", "0", "—")
        assert not report.history.points and not report.history.note
        assert stub.db.writes == [(0, 0)] and len(stub.calls) == 2
        assert stub.db.profiles["陆枫"]["history_total"] == len(rows)
        assert stub.db.profiles["陆枫"]["month_count"] == 0
        # 参赛账号本身可以恰好叫做 draw。
        assert mc._game(game(NOW.isoformat(), name="draw", winner="draw"), "draw").outcome == 0
    asyncio.run(run())


def _season(count):
    return [game((NOW - timedelta(minutes=400-i)).isoformat(), dp=1000+i,
                 winner=("对手", "陆枫")[i % 2]) for i in reversed(range(count))]


def _season_stub(rows, db=None):
    def respond(path, params):
        if path == "user":
            return dict(USER, athletic_all=len(rows), athletic_win=sum(r["winner"] == "陆枫" for r in rows),
                        athletic_lose=sum(r["winner"] == "对手" for r in rows),
                        arena_rank=stub.rank)
        page = int(params["page"])
        if page == stub.fail:
            raise httpx.ReadTimeout("offline")
        return {"total": len(rows), "data": rows[(page-1)*100:page*100]}

    stub = Stub(respond, db)
    stub.rank, stub.fail = 123, None
    return stub


@pytest.mark.parametrize("added, pages", [(0, 0), (1, 1), (3, 1), (101, 2)])
def test_mc_profile_probe_and_incremental_month_updates(added, pages):
    async def run():
        rows = _season(237)
        stub = _season_stub(rows)
        old = await stub.client.report("陆枫", group="one", now=NOW)
        assert len(old.history.points) == 237 and len(stub.calls) == 4
        assert stub.db.writes == [(237, 0)]
        rows[:] = _season(237 + added)
        stub.rank = 77
        assert await stub.client.report("陆枫", group="two", now=NOW) == old
        assert len(stub.calls) == 4
        stub.now += mc.CACHE_SECONDS + 1
        a, b = await asyncio.gather(*(stub.client.report("陆枫", group=g, now=NOW)
                                      for g in ("one", "two")))
        assert a == b and a.profile.rank == 77
        assert stub.db.writes == [(237, 0), (added, 0)]
        assert a.history.monthly == a.profile.results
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
        assert [path for _, path, _ in stub.calls[4:]] == ["user"] + ["history"] * (0 if change == "dp_only" else 3)
    asyncio.run(run())


def test_mc_database_survives_restart_partial_failure_and_recovery():
    async def run():
        rows = _season(237)
        db = TestStore()
        stub = _season_stub(rows, db)
        old = await stub.client.report("陆枫", group="one", now=NOW)
        await stub.client.close()
        stub = _season_stub(rows, db)
        assert await stub.client.report("陆枫", group="two", now=NOW) == old
        assert [p for _, p, _ in stub.calls] == ["user"]
        rows[:] = _season(338)
        stub.fail = 2
        stub.now += mc.CACHE_SECONDS + 1
        partial = await stub.client.report("陆枫", group="one", now=NOW)
        assert partial.history.note and partial.history.monthly is None
        assert not partial.history.points and db.profiles["陆枫"]["month_count"] == 237
        assert len(db.writes) == 2
        await stub.client.close()
        stub = _season_stub(rows, db)
        recovered = await stub.client.report("陆枫", group="three", now=NOW)
        assert len(recovered.history.points) == 338 and len(stub.calls) == 3
        assert db.writes[-1] == (101, 0)
    asyncio.run(run())


@pytest.mark.parametrize("with_total", [False, True])
def test_lagging_history_does_not_advance_saved_counts(with_total):
    async def run():
        rows = _season(237)
        stub = _season_stub(rows)
        if not with_total:
            original = stub.callback
            stub.callback = lambda p, args: (original(p, args) if p == "user" else
                                               {"data": original(p, args)["data"]})
        await stub.client.report("陆枫", group="one", now=NOW)
        fresh = _season_stub(_season(238))
        old_response = stub.callback
        stub.callback = lambda p, args: (fresh.callback(p, args) if p == "user"
                                         else old_response(p, args))
        stub.now += mc.CACHE_SECONDS + 1
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert "尚未同步" in report.history.note and report.history.monthly is None
        assert stub.db.writes == [(237, 0)]
        rows[:] = _season(238)
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert not report.history.note and len(report.history.points) == 238
        assert stub.db.writes[-1] == (1, 0)
    asyncio.run(run())


def test_mc_composite_key_uses_both_names_and_normalized_end_time():
    row = game(NOW.isoformat())
    first = mc._game(row, "陆枫")
    assert first.identity == mc._game(row, "对手").identity
    same = dict(row, start_time="2026-12-17T09:35:00Z", end_time="2026-12-17T10:00:00Z", pta=998)
    assert first.identity == mc._game(same, "陆枫").identity
    assert first.identity != mc._game(dict(row, end_time="2026-12-17T10:00:00.000001Z"), "陆枫").identity
    assert first.identity != mc._game(dict(row, usernameb="其他"), "陆枫").identity
    assert first.identity != mc._game(dict(row, usernamea="对手", usernameb="陆枫"), "陆枫").identity
    del row["end_time"]
    with pytest.raises(KeyError):
        mc._game(row, "陆枫")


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
        assert report.history.monthly.cells() == ("2", "0", "100.00%")
        assert [dp for _, dp in report.history.points] == [1300, 1350]
        assert "本月 D.P" in report.text() and "1300.00 → 1350.00" in report.text()
        assert "1299" not in report.text() and "1999" not in report.text()
        assert len(stub.calls) == 2
        assert stub.db.profiles["陆枫"]["needs_refresh"]
        stub.now += 301
        after = await stub.client.report("陆枫", group="one", now=NOW + timedelta(minutes=6))
        assert len(stub.calls) == 4
        assert [dp for _, dp in after.history.points] == [1300, 1350, 1999]
        assert not stub.db.profiles["陆枫"]["needs_refresh"]
        assert stub.db.writes == [(2, 0), (1, 0)]
    asyncio.run(run())


def test_only_older_games_show_no_trend_but_keep_lifetime_stats(tmp_path):
    async def run():
        stub = Stub(lambda path, _: USER if path == "user" else {
            "total": 500, "data": [game("2026-11-30T15:59:59Z", dp=1299)]})
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.monthly.cells() == ("0", "0", "—")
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
    texts = []
    dots = []
    original_text, original_dot = ImageDraw.ImageDraw.text, ImageDraw.ImageDraw.ellipse

    def capture_label(draw, xy, text, *args, **kwargs):
        texts.append(text)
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
    history = mc.History(mc.Results(count, 0), points)
    report = mc.Report("陆枫", mc.parse_profile(USER), history, NOW)
    chart.make_mc_image(report, tmp_path / "ticks.png")
    assert {"竞技战绩", "胜场", "负场", "胜率", "本月 D.P 走势", "63.64%"} <= set(texts)
    assert not any(word in text for text in texts for word in ("平", "北京时间", "赛后积分", "共 ", "已获取"))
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


def test_partial_trend_never_uses_uncommitted_rows():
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
        assert not report.history.points and not stub.db.writes
        assert len(stub.calls) == 4
    asyncio.run(run())


def test_no_games_and_month_rollover_are_not_fetch_failures(tmp_path):
    async def run():
        stub = Stub(lambda p, args: USER if p == "user" else {"total": 0, "data": []})
        for date in (NOW, NOW.replace(month=11)):
            report = await stub.client.report("陆枫", group="one", now=date)
            assert report.history.monthly.cells() == ("0", "0", "—")
            assert not report.history.note
            assert chart.make_mc_image(report, tmp_path/"empty.png").is_file()
        assert len(stub.calls) == 4
    asyncio.run(run())


def test_only_history_has_a_three_second_interval_across_pages_and_groups():
    async def run():
        stub = _season_stub(_season(237))
        await stub.client.report("陆枫", group="alpha", now=NOW)
        # 模拟每次 HTTP 耗时 0.5 秒。资料查完即取第一页，其余页等 3 秒。
        assert [(t, path) for t, path, _ in stub.calls] == [
            (0, "user"), (0.5, "history"), (4, "history"), (7.5, "history")]
        stub.callback = lambda path, params: USER if path == "user" else {"total": 0, "data": []}
        await stub.client.report("玩家B", group="beta", now=NOW)
        # 另一群立即查资料，资料所用时间也计入两次历史请求间的间隔。
        assert [(t, path) for t, path, _ in stub.calls[4:]] == [(8, "user"), (11, "history")]
    asyncio.run(run())


@pytest.mark.parametrize("denied", [False, True])
def test_waiting_history_allows_profile_requests_and_rechecks_cooldown(denied):
    async def run():
        stub = Stub(lambda path, _: httpx.Response(429) if denied and path == "user" else {})
        client = stub.client
        waiting, resume = asyncio.Event(), asyncio.Event()

        async def pause(seconds):
            assert seconds == 3
            waiting.set()
            await resume.wait()
            stub.now += seconds - 0.5

        client._sleep = pause
        await client._request("history", username="A", page=1)
        next_page = asyncio.create_task(client._request("history", username="A", page=2))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        profile = asyncio.wait_for(client._request("user", username="B"), timeout=2)
        if denied:
            with pytest.raises(mc.MCError, match="限制"):
                await profile
        else:
            assert await profile == {}
        assert [(t, path) for t, path, _ in stub.calls] == [(0, "history"), (0.5, "user")]
        resume.set()
        if denied:
            with pytest.raises(mc.MCError, match="休息"):
                await next_page
            assert len(stub.calls) == 2
        else:
            assert await next_page == {}
            assert stub.calls[-1][:2] == (3.5, "history")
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
        assert len(a) == 8  # 每群 1 个执行中，7 个等待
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


@pytest.mark.parametrize("failure", ["empty", "duplicate", "bad_data", "timeout", "limit", "wrong_player", "wrong_winner"])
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
        if failure == "wrong_winner":
            return {"total": 222, "data": [game(NOW.isoformat(), winner="else")]}
        if failure == "wrong_player":
            return {"total": 222, "data": [game(NOW.isoformat(), name="else")]}
        return {"total": 222, "data": []}

    async def run():
        if failure == "limit":
            monkeypatch.setattr(mc, "MAX_PAGES", 1)
        stub = Stub(respond)
        report = await stub.client.report("陆枫", group="one", now=NOW)
        assert report.history.note and report.history.monthly is None
        assert not report.history.points and not stub.db.writes
        assert report.profile.rank == 123 and "本月  — 胜" in report.text()
        assert len(stub.calls) == (2 if failure == "limit" else 3)
    asyncio.run(run())
