"""MyCard 竞技场只读接口。所有外部访问经过同一个串行闸门，测试使用 MockTransport。"""

import asyncio
import hashlib
import json
import math
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

BASE_URL = "https://sapi.moecube.com:444/ygopro/arena/"
BEIJING = timezone(timedelta(hours=8))
HISTORY_INTERVAL = 3
CACHE_SECONDS = 300
GROUP_CAPACITY = 8
PAGE_SIZE = 100
MAX_PAGES = 10


class MCError(Exception):
    """只向用户展示可操作的信息，不透出 URL 或上游正文。"""


class MCNotFound(MCError):
    pass


@dataclass(frozen=True)
class Results:
    wins: int
    losses: int
    draws: int
    rate: float | None

    def cells(self):
        return (str(self.wins), str(self.losses), str(self.draws),
                "—" if self.rate is None else f"{self.rate:.2f}%")


@dataclass(frozen=True)
class Profile:
    dp: float
    rank: int
    results: Results
    total: int | None = None

    @property
    def counters(self):
        counts = self.results.wins, self.results.losses, self.results.draws
        return (self.total if self.total is not None else sum(counts), *counts)


@dataclass(frozen=True)
class History:
    monthly: Results | None
    points: tuple[tuple[datetime, float], ...] = ()
    note: str = ""


@dataclass(frozen=True)
class Report:
    name: str
    profile: Profile
    history: History
    as_of: datetime

    @property
    def rank(self):
        return f"第 {self.profile.rank} 名" if self.profile.rank else "暂无排名"

    @property
    def rows(self):
        return [("累计", *self.profile.results.cells()),
                ("本月", *(self.history.monthly.cells() if self.history.monthly else ("—",) * 4))]

    def text(self):
        lines = [f"MC 竞技场 · {self.name}", f"D.P {self.profile.dp:g}  |  排行 {self.rank}",
                 f"{self.as_of:%Y-%m-%d %H:%M} 北京时间"]
        for period, wins, losses, draws, rate in self.rows:
            lines.append(f"{period}  {wins} 胜  {losses} 负  {draws} 平  胜率 {rate}")
        if self.history.note:
            lines.append(self.history.note)
        pts = self.history.points[-8:]
        if pts:
            lines.append(f"本月 D.P（最近 {len(pts)} 场）  " + " → ".join(f"{pt:.2f}" for _, pt in pts))
        elif self.history.monthly is not None:
            lines.append("本月暂无竞技场对局记录。")
        return "\n".join(lines)


def _number(value):
    if isinstance(value, bool):
        raise ValueError
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


def _count(value):
    number = _number(value)
    if not number.is_integer() or number < 0:
        raise ValueError
    return int(number)


def parse_profile(data):
    # 官方 /user 对未找到的用户名也会返回 HTTP 200，全零且默认分为 1000。
    dp = _number(data["pt"])
    rank = _count(data["arena_rank"])
    wins, losses = _count(data["athletic_win"]), _count(data["athletic_lose"])
    draws = _count(data.get("athletic_draw", 0))
    total = _count(data.get("athletic_all", wins + losses + draws))
    if not rank and not total and not wins and not losses and dp == 1000:
        raise MCNotFound("没查到这个 MC ID，请核对名字和大小写喵。")
    rate = data.get("athletic_wl_ratio")
    rate = _number(rate) if rate is not None else (100 * wins / total if total else None)
    if total < wins + losses or rate is not None and not 0 <= rate <= 100:
        raise ValueError
    return Profile(dp, rank, Results(wins, losses, draws, rate), total)


def _timestamp(value):
    if isinstance(value, datetime):
        stamp = value
    else:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(BEIJING)


@dataclass(frozen=True, slots=True)
class _Match:
    started: datetime
    identity: str
    outcome: int
    dp: float
    # 数据库存 UTC，保留 MC 原始 A/B 顺序，同一场对局只保存一次。
    values: tuple


def _game(row, name):
    a, b = row["usernamea"], row["usernameb"]
    if (not all(isinstance(x, str) and 0 < len(x) <= 100 for x in (a, b))
            or name not in (a, b) or row.get("type", "athletic") not in ("athletic", "1", 1)):
        raise ValueError
    winner = row["winner"]
    if winner in (a, b):
        outcome = 0 if winner == name else 1
    elif winner in ("none", "draw", "", None):
        outcome = 2
        winner = None
    else:
        raise ValueError
    started, ended = _timestamp(row["start_time"]), _timestamp(row["end_time"])
    # 与 MC BattleHistory 复合主键一致，时区表示不同仍是同一场。
    key = json.dumps([a, b, ended.isoformat()], separators=(",", ":")).encode()
    identity = hashlib.sha256(key).hexdigest()
    pta, ptb = _number(row["pta"]), _number(row["ptb"])
    scores = tuple(int(row[k]) if row.get(k) is not None else None for k in ("userscorea", "userscoreb"))
    values = (a, b, started.astimezone(timezone.utc).replace(tzinfo=None),
              ended.astimezone(timezone.utc).replace(tzinfo=None), winner, pta, ptb, *scores)
    return _Match(started, identity, outcome, pta if name == a else ptb, values)


@dataclass(frozen=True)
class _Month:
    """本次同步读取的完整月记录，按对局开始时间倒序排列。"""
    counters: tuple[int, int, int, int]
    history_total: int | None
    matches: tuple[_Match, ...]
    needs_refresh: bool = False

    def merge(self, profile, total, incoming):
        """仅当新增场数、胜负平和重叠对局全部吻合，才复用未翻到的旧页。"""
        delta, *changes = (a - b for a, b in zip(profile.counters, self.counters))
        if not 0 < delta < len(incoming) or min(changes) < 0 or sum(changes) != delta:
            return None
        if (total is None) != (self.history_total is None):
            return None
        if total is not None and total - self.history_total != delta:
            return None
        overlap = len(incoming) - delta
        if tuple(incoming[delta:]) != self.matches[:overlap]:
            return None
        added = incoming[:delta]
        if _counts(added) != changes:
            return None
        old_ids = {m.identity for m in self.matches}
        if any(m.identity in old_ids for m in added):
            return None
        return tuple(added) + self.matches


def _counts(matches):
    counts = [0, 0, 0]
    for match in matches:
        counts[match.outcome] += 1
    return counts


def _retry_after(value):
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, AttributeError):
            return 0


class MCClient:
    """公开查询、本人查询及所有分页均走 _request，绑定与解绑只操作本地数据库。"""

    def __init__(self, db, *, transport=None, clock=time.monotonic, sleep=asyncio.sleep):
        self._db = db
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._history_lock = asyncio.Lock()
        self._next_history = self._blocked = 0.0
        self._cache = OrderedDict()
        self._pending = {}
        self._groups = {}
        self._closed = False

    async def close(self):
        self._closed = True
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._cache.clear()

    def _check_available(self):
        remaining = self._blocked - self._clock()
        if self._closed:
            raise MCError("MC 查询已暂停喵。")
        if remaining > 0:
            raise MCError(f"MC 接口暂时休息中，约 {math.ceil(remaining / 60)} 分钟后再试喵。")

    @asynccontextmanager
    async def _turn(self, group):
        """各群独立排队。每群至多一个任务竞争全局 FIFO 锁，每次只取一页。"""
        self._check_available()
        if group not in self._groups:
            self._groups[group] = (asyncio.Lock(), 0)
        lock, count = self._groups[group]
        if count >= GROUP_CAPACITY:
            raise MCError("本群 MC 查询队列已满，请稍后再试喵。")
        self._groups[group] = lock, count + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._groups[group][1] - 1
            if remaining:
                self._groups[group] = lock, remaining
            else:
                del self._groups[group]

    async def _request(self, path, **params):
        if path != "history":
            return await self._send_request(path, params)

        # 全群共享历史请求间隔。等待时释放 HTTP 通道，让基础信息可以查询。
        async with self._history_lock:
            self._check_available()
            wait = self._next_history - self._clock()
            if wait > 0:
                await self._sleep(wait)
            return await self._send_request(path, params)

    async def _send_request(self, path, params):
        async with self._lock:
            # 等待期间另一个请求可能触发了全局暂停。
            self._check_available()
            try:
                async with httpx.AsyncClient(transport=self._transport, timeout=10,
                                             follow_redirects=False) as client:
                    response = await asyncio.wait_for(
                        client.get(BASE_URL + path, params=params), timeout=15)
                if response.status_code in (403, 429) or (
                        response.status_code == 503 and "Retry-After" in response.headers):
                    delay = max(900, _retry_after(response.headers.get("Retry-After")))
                    self._blocked = self._clock() + delay
                    raise MCError(f"MC 限制了访问，已暂停查询至少 {math.ceil(delay / 60)} 分钟喵。")
                if response.status_code == 404 and path == "user":
                    raise MCNotFound("没查到这个 MC ID，请核对名字和大小写喵。")
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError
                return data
            except (httpx.HTTPError, asyncio.TimeoutError, ValueError) as exc:
                self._blocked = self._clock() + 60
                raise MCError("MC 接口暂时不可用，已暂停查询 1 分钟喵。") from exc
            finally:
                if path == "history":
                    self._next_history = self._clock() + HISTORY_INTERVAL

    def _cached(self, key):
        item = self._cache.get(key)
        if item and item[0] > self._clock():
            return item[1]
        self._cache.pop(key, None)
        return None

    def has_report(self, name):
        return self._cached((name, datetime.now(BEIJING).date().replace(day=1))) is not None

    async def _shared(self, key, fetch):
        value = self._cached(key)
        if isinstance(value, MCNotFound):
            raise MCNotFound(str(value))
        if value is not None:
            return value
        task = self._pending.get(key)
        if task is None:
            self._check_available()
            task = asyncio.create_task(self._load(key, fetch))
            self._pending[key] = task
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        # 一个群取消查询不会取消其他群共用的请求。
        return await asyncio.shield(task)

    async def _load(self, key, fetch):
        try:
            try:
                value = await fetch()
            except MCNotFound as exc:
                value = MCNotFound(str(exc))
            if isinstance(value, Report) and value.history.note:
                return value
            self._cache[key] = (self._clock() + CACHE_SECONDS, value)
            if len(self._cache) > 256:
                self._cache.popitem(last=False)
            if isinstance(value, MCNotFound):
                raise MCNotFound(str(value))
            return value
        finally:
            self._pending.pop(key, None)

    async def report(self, name, *, group, now=None):
        now = (now or datetime.now(BEIJING)).astimezone(BEIJING)
        month = now.date().replace(day=1)
        key = (name, month)

        async def fetch():
            data = await self._request("user", username=name)
            try:
                profile = parse_profile(data)
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
                self._blocked = max(self._blocked, self._clock() + 60)
                raise MCError("MC 返回的数据格式异常，请稍后再试喵。") from exc
            previous = await self._db.get_mc_profile(name)
            revision = previous["revision"] if previous else 0
            complete = previous and not previous["needs_refresh"]
            current = complete and previous["sync_month"] == month
            needs_refresh = False
            prior = ()
            changed, removed = [], set()
            old_counts = parse_profile(previous).counters if previous else None
            if current and profile.counters == old_counts:
                # 排名或积分变动不一定有新对局，直接使用已同步的月度明细。
                total, count = previous["history_total"], previous["month_count"]
            elif complete and previous["sync_month"] < month and profile.counters == old_counts:
                # 上次完整同步后没有对局，新自然月从空列表开始。
                total, count = previous["history_total"], 0
            else:
                if previous:
                    prior = tuple(_game(row, name) for row in await self._db.get_mc_battles(name, month))
                saved = None
                if current and len(prior) == previous["month_count"]:
                    saved = _Month(old_counts, previous["history_total"], prior)
                try:
                    snapshot = await self._monthly(name, now, profile, saved)
                except MCError as exc:
                    return Report(name, profile, History(None, note=f"本月数据未取全。{exc}"), now)
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    self._blocked = max(self._blocked, self._clock() + 60)
                    return Report(name, profile, History(None, note="历史数据格式异常，暂时无法统计本月战绩喵。"), now)
                total, count = snapshot.history_total, len(snapshot.matches)
                needs_refresh = snapshot.needs_refresh
                existing = {game.identity: game for game in prior}
                for game in snapshot.matches:
                    if existing.pop(game.identity, None) != game:
                        changed.append(game)
                removed = set(existing)

            # 全部 HTTP 请求都在写事务之前结束。仅以数据库回读的记录计算胜率和曲线。
            rows = await self._db.sync_mc_data(
                name, month, profile, revision, total, count, changed, removed, needs_refresh=needs_refresh)
            games = [_game(row, name) for row in reversed(rows)]
            counts = _counts(games)
            rate = 100 * counts[0] / len(games) if games else None
            history = History(Results(*counts, rate), tuple((m.started, m.dp) for m in games))
            return Report(name, profile, history, now)

        if self._cached(key) is not None or key in self._pending:
            return await self._shared(key, fetch)
        async with self._turn(group):
            return await self._shared(key, fetch)

    async def _monthly(self, name, now, profile, cached):
        matches = []
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        seen = set()
        future = False
        total = None
        for page in range(1, MAX_PAGES + 1):
            payload = await self._request("history", username=name, type=1,
                                          page_num=PAGE_SIZE, page=page)
            rows = payload["data"]
            if not isinstance(rows, list):
                raise ValueError
            size = _count(payload["total"]) if "total" in payload else None
            if page > 1 and total != size:
                raise MCError("查询期间对局数发生变化，请稍后再查喵。")
            total = size
            older = False
            page_matches = []
            for row in rows:
                started = _timestamp(row["start_time"])
                if started < month:
                    older = True
                    continue
                match = _game(row, name)
                if match.identity in seen:
                    raise MCError("历史分页出现重复，请稍后再查喵。")
                seen.add(match.identity)
                if started > now:
                    # 排队期间出现的新对局不计入本次，下次查询重新核对。
                    future = True
                    continue
                page_matches.append(match)
            if (page == 1 and cached and not future and total == cached.history_total
                    and profile.counters[0] > cached.counters[0]
                    and tuple(page_matches) == cached.matches[:len(page_matches)]):
                # 资料已更新而历史仍是旧版本，不能让新计数永久命中旧对局。
                raise MCError("MC 资料和对局数尚未同步，请稍后再查喵。")
            matches.extend(page_matches)
            if older or (total is not None and len(seen) >= total):
                break
            if total is None and len(rows) < PAGE_SIZE:
                break
            if not rows:
                raise MCError("历史记录缺页，请稍后再查喵。")
            if cached and not future:
                merged = cached.merge(profile, total, matches)
                if merged is not None:
                    matches[:] = merged
                    break
        else:
            raise MCError(f"已达单次 {MAX_PAGES} 页的保护上限喵。")
        return _Month(profile.counters, total, tuple(matches), needs_refresh=future)
