"""MyCard 竞技场只读接口。所有外部访问经过同一个串行闸门，测试使用 MockTransport。"""

import asyncio
import hashlib
import json
import logging
import math
import tempfile
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

BASE_URL = "https://sapi.moecube.com:444/ygopro/arena/"
BEIJING = timezone(timedelta(hours=8))
MIN_INTERVAL = 5
CACHE_SECONDS = 300
GROUP_CAPACITY = 4
PAGE_SIZE = 100
MAX_PAGES = 10
MONTH_CACHE_LIMIT = 128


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


def _start(row):
    # MC 按 start_time 倒序分页，按同一字段划分北京时间自然月。
    value = datetime.fromisoformat(row["start_time"].replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BEIJING)


def _game(row, name):
    a, b = row["usernamea"], row["usernameb"]
    if name not in (a, b) or row.get("type", "athletic") not in ("athletic", "1", 1):
        raise ValueError
    winner = row["winner"]
    if winner in (a, b):
        outcome = 0 if winner == name else 1
    elif winner in ("none", "draw", "", None):
        outcome = 2
    else:
        raise ValueError
    # pta_ex / ptb_ex 是赛前分，走势图使用本人赛后分。
    return outcome, _number(row["pta" if name == a else "ptb"])


@dataclass(frozen=True, slots=True)
class _Match:
    started: datetime
    identity: str
    outcome: int
    dp: float


@dataclass(frozen=True)
class _Month:
    """只保留完整月数据。按接口顺序从新到旧排列，以便核对新旧分页的交界。"""
    counters: tuple[int, int, int, int]
    dp: float
    history_total: int | None
    matches: tuple[_Match, ...]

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


def _digest(parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _read_month(path, month):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["month"] != month:
            return None
        counters = tuple(_count(c) for c in data["counters"])
        total = data["total"]
        matches = tuple(
            _Match(datetime.fromisoformat(start).astimezone(BEIJING), identity,
                   _count(outcome), _number(dp))
            for start, identity, outcome, dp in data["matches"]
        )
        if (len(counters) != 4 or len(matches) != len({m.identity for m in matches})
                or any(m.started.strftime("%Y-%m") != month or m.outcome > 2 for m in matches)):
            return None
        return _Month(counters, _number(data["dp"]), None if total is None else _count(total), matches)
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        # 缓存损坏、过期或被手动清理不影响正常查询。
        return None


def _write_month(path, month, snapshot):
    data = {
        "month": month, "counters": snapshot.counters, "dp": snapshot.dp,
        "total": snapshot.history_total,
        "matches": [(m.started.isoformat(), m.identity, m.outcome, m.dp) for m in snapshot.matches],
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8")
    tmp = Path(f.name)
    try:
        with f:
            json.dump(data, f, separators=(",", ":"))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    # 此目录只存放插件的可再生缓存。每个账号仅保留一份，避免长期累积。
    files = sorted(path.parent.glob("v1-" + "[0-9a-f]" * 64 + ".json"),
                   key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for old in files[MONTH_CACHE_LIMIT:]:
        old.unlink(missing_ok=True)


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

    def __init__(self, *, transport=None, clock=time.monotonic, sleep=asyncio.sleep, cache_dir=None):
        self._transport = transport
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next = self._blocked = 0.0
        self._cache = OrderedDict()
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._months = OrderedDict()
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
        self._months.clear()

    async def _get_month(self, key):
        if key in self._months:
            self._months.move_to_end(key)
            return self._months[key]
        if self._cache_dir is not None:
            name, month = key
            path = self._cache_dir / f"v1-{_digest(name)}.json"
            snapshot = await asyncio.to_thread(_read_month, path, month)
            if snapshot is not None:
                self._remember_month(key, snapshot)
            return snapshot

    def _remember_month(self, key, snapshot):
        self._months[key] = snapshot
        self._months.move_to_end(key)
        if len(self._months) > MONTH_CACHE_LIMIT:
            self._months.popitem(last=False)

    async def _save_month(self, key, snapshot):
        self._remember_month(key, snapshot)
        if self._cache_dir is not None:
            name, month = key
            path = self._cache_dir / f"v1-{_digest(name)}.json"
            try:
                await asyncio.to_thread(_write_month, path, month, snapshot)
            except OSError:
                logging.getLogger(__name__).warning("MC 对局缓存写入失败，继续使用内存缓存。")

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
        async with self._lock:
            self._check_available()
            wait = self._next - self._clock()
            if wait > 0:
                await self._sleep(wait)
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
                self._next = self._clock() + MIN_INTERVAL

    def _cached(self, key):
        item = self._cache.get(key)
        if item and item[0] > self._clock():
            return item[1]
        self._cache.pop(key, None)
        return None

    def has_report(self, name):
        return self._cached((name, datetime.now(BEIJING).strftime("%Y-%m"))) is not None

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
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
                self._blocked = max(self._blocked, self._clock() + 60)
                raise MCError("MC 返回的数据格式异常，请稍后再试喵。") from exc
            ttl = 60 if isinstance(value, Report) and value.history.note else CACHE_SECONDS
            self._cache[key] = (self._clock() + ttl, value)
            if len(self._cache) > 256:
                self._cache.popitem(last=False)
            if isinstance(value, MCNotFound):
                raise MCNotFound(str(value))
            return value
        finally:
            self._pending.pop(key, None)

    async def _profile(self, name):
        async def fetch():
            return parse_profile(await self._request("user", username=name))
        return await self._shared((name, "user"), fetch)

    async def report(self, name, *, group, now=None):
        now = (now or datetime.now(BEIJING)).astimezone(BEIJING)
        key = (name, now.strftime("%Y-%m"))

        async def fetch():
            profile = await self._profile(name)
            cached = await self._get_month(key)
            matches = []
            note = ""
            monthly = None
            try:
                # 排名受其他玩家影响，单独变化时只更新个人资料。
                if cached and cached.counters == profile.counters and cached.dp == profile.dp:
                    matches = cached.matches
                else:
                    snapshot = await self._monthly(name, now, matches, profile, cached)
                    if snapshot is not None:
                        await self._save_month(key, snapshot)
                counts = _counts(matches)
                rate = 100 * counts[0] / len(matches) if matches else None
                monthly = Results(*counts, rate)
            except MCError as exc:
                note = f"本月数据未取全。{exc}"
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                self._blocked = max(self._blocked, self._clock() + 60)
                note = "历史数据格式异常，暂时无法统计本月战绩喵。"
            # 后续页失败时只展示已完整读取的页，月统计留空。
            points = tuple((m.started, m.dp) for m in sorted(matches, key=lambda m: m.started))
            history = History(monthly, points, note)
            return Report(name, profile, history, now)

        if self._cached(key) is not None or key in self._pending:
            return await self._shared(key, fetch)
        async with self._turn(group):
            return await self._shared(key, fetch)

    async def _monthly(self, name, now, matches, profile, cached):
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
                started = _start(row)
                if started < month:
                    older = True
                    continue
                identity = _digest((started.isoformat(), row.get("end_time"),
                                    row["usernamea"], row["usernameb"]))
                if identity in seen:
                    raise MCError("历史分页出现重复，请稍后再查喵。")
                seen.add(identity)
                if started > now:
                    future = True
                    continue
                outcome, dp = _game(row, name)
                page_matches.append(_Match(started, identity, outcome, dp))
            if (page == 1 and cached and total is not None and total == cached.history_total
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
        if future:
            return None
        return _Month(profile.counters, profile.dp, total, tuple(matches))
