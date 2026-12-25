"""战队对战战报插件入口。

功能：
- 排表：`/排表 [规则]` + 战队名单 → 生成随机配对的第一轮战报模板
- 提交：`/发送` + 粘贴战报文本 → 解析入库（MySQL）。友谊赛与**踢馆**都走这里，
  按首行（`战队: …` 或 `A踢馆B`）自动分流到对应的解析器。
- 查询：排行 / 战绩 / 踢馆 / 趋势图 / 导出 / 删除 / 撤销 / 帮助
- 数据存储于线上 MySQL（配置 mysql_* 字段）。
- 写入/删除按群隔离（group_id）；**统计按战队跨群聚合**（home_team），
  同一战队的多个群会合并统计——别在聚合 SQL 里加 group_id 过滤。
  唯一例外是踢馆：按 `team_a`/`team_b` 对称取数（否则守馆方拿不到分）。
"""

import asyncio
import csv
import io
import json
import re
import time
from collections import defaultdict, deque
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from uuid import uuid4

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import CustomFilter
from astrbot.api.message_components import At, File, Image, Node, Nodes, Plain, Reply
from astrbot.api.star import Star, StarTools, register

from . import chart, help_guide, lineup, stats
from .official_queue import WaitingQueues, PLATFORMS as QUEUE_PLATFORMS, parse_command as parse_queue_command, HELP as OFFICIAL_QUEUE_HELP, safe as queue_safe
from .official_queue import CallAllClosed, call_all_closed_message, call_all_invitation
from .official_queue import group_nickname as queue_group_nickname
from .official_queue import require_receipt as require_queue_receipt
from .onebot_call_all import OneBotCallAll
from .onebot_send_timing import observe_onebot_send
from .superpre import SuperPreError, SuperPrePackages
from .queue_callback import (QueueCallbackHooks, callback_identity, click_time, lookup_requester,
                             mapped_group, field as callback_field)
from .command_args import parse_command_args, parse_managed_ids, single_name
from .command_guard import command_candidates, is_command_message, message_text as command_message_text
from . import platform_policy
from .mc_arena import MCClient, MCError
from .request_review import ReviewInbox, invite_card_payload, parse_decision, request_payload
from .lineup import _int_to_cn, format_duel_results, format_raid_results
from .battle_report_parser import (
    KIND_FRIENDLY,
    KIND_RAID,
    ROUND_RE,
    TEAM_RE,
    TIME_RE,
    _BARE_DATE_RE,
    _RAID_START_RE,
    _TOKEN_MONTH_RE,
    _cn_to_int,
    _clean_player_name,
    _parse_month_filter,
    determine_match_winner,
    is_raid_header,
    month_range,
    settle_month_range,
    parse_battle_report,
    parse_export_payload,
    parse_raid_report,
    split_reports,
)
from .database import Database, DuplicateReportError, MCBindingResult, report_write_timings

_SUBMIT_CMDS = ("发送", "/发送", "战报", "/战报")
_LINEUP_CMDS = ("排表", "/排表")
_AUTO_RECORD_CMD_RE = re.compile(r"/?(?:自动记录|auto)(?:\s+(.*))?", re.DOTALL | re.IGNORECASE)
# 比分之后可以跟备注。若下一段仍以数字开头，避免把长数字、日期或多个比分截成一场。
_AUTO_SCORE_RE = re.compile(r"(?P<score>[0-9](?:[^\S\r\n]*[:：][^\S\r\n]*)?[0-9])(?![\W_]*\d)[^\r\n]*")

# 查询类命令：新名称为主（去掉 战报 前缀），旧名称 战报Xxx 仍兼容
_RANK_CMDS = ("排行", "/排行", "战报排行", "/战报排行")
_RECORD_CMDS = ("战绩", "/战绩", "战报战绩", "/战报战绩")
_RAID_CMDS = ("踢馆", "/踢馆", "战报踢馆", "/战报踢馆")
_TREND_CMDS = ("趋势", "/趋势", "战报趋势", "/战报趋势")
_EXPORT_CMDS = ("导出", "/导出", "战报导出", "/战报导出")
_SETTLE_CMDS = ("结算", "/结算")
_RESET_SETTLE_CMDS = ("重置结算", "/重置结算")

# /第N轮 命令（N 为数字或中文，第 1 轮由排表生成）
_ROUND_CMD_RE = re.compile(r"^\s*/?第\s*([一二三四五六七八九十百零\d]+)\s*轮(?=\s|$)")


class RoundCommandFilter(CustomFilter):
    """匹配 /第N轮 形式的追加轮次命令（用 CustomFilter 避免仪表盘显示正则字符串）。"""

    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        return bool(_ROUND_CMD_RE.match(event.get_message_str().strip()))


def _auto_record_action(event: AstrMessageEvent) -> str | None:
    raw = command_message_text(event, Plain).strip()
    match = _AUTO_RECORD_CMD_RE.fullmatch(raw) if raw.startswith("/") else None
    if match is None and getattr(event, "is_at_or_wake_command", False):
        match = _AUTO_RECORD_CMD_RE.fullmatch(event.get_message_str().strip())
    return (match[1] or "").strip().lower() if match else None


class AutoRecordCommandFilter(CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        return event.get_platform_name() == "aiocqhttp" and _auto_record_action(event) is not None


def _onebot_group_text(event: AstrMessageEvent) -> str | None:
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if callback_field(raw, "post_type") != "message" or callback_field(raw, "message_type") != "group":
        return None
    segments = callback_field(raw, "message")
    if not isinstance(segments, list) or not segments:
        return None
    parts = []
    for segment in segments:
        if callback_field(segment, "type") != "text":
            return None
        part = callback_field(callback_field(segment, "data"), "text")
        if not isinstance(part, str):
            return None
        parts.append(part)
    return "".join(parts).strip()


def _automatic_score(event: AstrMessageEvent) -> tuple[int, int] | None:
    if (getattr(event, "get_platform_name", lambda: "")() != "aiocqhttp" or not event.get_group_id()
            or event.get_sender_id() == event.get_self_id()):
        return None
    text = _onebot_group_text(event)
    if not text:
        return None
    match = _AUTO_SCORE_RE.fullmatch(text)
    score = lineup.parse_score_token(match["score"]) if match else None
    return score if score != (0, 0) else None


class AutoScoreFilter(CustomFilter):
    def __init__(self, raise_error=False):
        super().__init__(raise_error)
        self.enabled_groups: set[str] = set()

    def filter(self, event, cfg):
        return str(event.get_group_id()) in self.enabled_groups and _automatic_score(event) is not None


@dataclass
class _RecentDrafts:
    history_key: tuple[str, str] | None = None
    sent: deque[str] = field(default_factory=lambda: deque(maxlen=50))
    recorded_messages: deque[str] = field(default_factory=lambda: deque(maxlen=50))
    sent_at: float = 0


@dataclass(frozen=True)
class _ReportSubmissionFailure:
    reason: str
    detail: str = ""
    hint: str = ""

    def receipt(self, original: str, number: int | None = None) -> str:
        subject = f"第 {number} 份战报" if number is not None else "战报"
        lines = [f"❌ {subject}提交失败喵。", f"失败原因：{self.reason}"]
        lines.extend(text for text in (self.detail, self.hint) if text)
        if original:
            lines.extend(("", "📄 战报原文：", original))
        return "\n".join(lines)


_REPORT_REPLY_TIMING = "battle_report.reply_timing"


class _ReportTiming:
    """Correlate a single command's handler, database, and reply timing."""

    def __init__(self, event: AstrMessageEvent, operation: str, *, enabled: bool):
        self.enabled = enabled
        if not enabled:
            return
        self.started_at = time.monotonic()
        self.trace_id = uuid4().hex[:12]
        self.operation = operation
        self.platform = getattr(event, "get_platform_name", lambda: "")()
        self.connection = getattr(event, "get_platform_id", lambda: "")()
        self.group_id = event.get_group_id()
        self.message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        self.phases: dict[str, float] = {}
        self.log("插件开始")

    @contextmanager
    def measure(self, phase: str):
        if not self.enabled:
            yield
            return
        start = time.monotonic()
        try:
            yield
        finally:
            self.phases[phase] = self.phases.get(phase, 0) + time.monotonic() - start

    @contextmanager
    def write(self):
        if not self.enabled:
            yield
            return
        token = report_write_timings.set(self.phases)
        try:
            with self.measure("db_write"):
                yield
        finally:
            report_write_timings.reset(token)

    def log(self, stage: str, **details):
        if not self.enabled:
            return
        elapsed = (time.monotonic() - self.started_at) * 1000
        phases = (f"{key}_ms={seconds * 1000:.1f}" for key, seconds in self.phases.items())
        fields = (f"{key}={value}" for key, value in details.items())
        logger.info(
            "[战报耗时] trace=%s operation=%s platform=%s connection=%s group=%s message_id=%s stage=%s total_ms=%.1f %s",
            self.trace_id, self.operation, self.platform, self.connection, self.group_id,
            self.message_id, stage, elapsed, " ".join((*phases, *fields)),
        )

    @contextmanager
    def framework_reply(self, event: AstrMessageEvent):
        if not self.enabled:
            yield
            return
        self.log("移交框架回复")
        pending = (self, time.monotonic())
        event.set_extra(_REPORT_REPLY_TIMING, pending)
        try:
            with self._trace_platform_send(event, pending):
                yield
        finally:
            if event.get_extra(_REPORT_REPLY_TIMING) is pending:
                event.set_extra(_REPORT_REPLY_TIMING, None)

    @contextmanager
    def _trace_platform_send(self, event: AstrMessageEvent, pending):
        attributes = getattr(event, "__dict__", None)
        if self.platform != "aiocqhttp" or attributes is None:
            yield
            return

        send = event.send
        had_instance_send = "send" in attributes
        instance_send = attributes.get("send")
        _, reply_started_at = pending

        async def timed_send(*args, **kwargs):
            if event.get_extra(_REPORT_REPLY_TIMING) is not pending:
                return await send(*args, **kwargs)
            started_at = time.monotonic()
            self.log("开始平台发送", pre_send_ms=f"{(started_at - reply_started_at) * 1000:.1f}")
            try:
                with observe_onebot_send(event, self.log, send_entry=timed_send.__code__) as observation:
                    result = await send(*args, **kwargs)
            except BaseException as exc:
                self.log(
                    "平台发送异常",
                    platform_send_ms=f"{(time.monotonic() - started_at) * 1000:.1f}",
                    error_type=type(exc).__name__,
                )
                raise
            self.log(
                "平台发送返回", platform_send_ms=f"{(time.monotonic() - started_at) * 1000:.1f}",
                **observation.fields(),
            )
            return result

        # Instrument just this event while its reply goes through the framework.
        attributes["send"] = timed_send
        try:
            yield
        finally:
            if attributes.get("send") is timed_send:
                if had_instance_send:
                    attributes["send"] = instance_send
                else:
                    del attributes["send"]


def _review_scope(event) -> tuple[str, str] | None:
    """审批仅使用原 OneBot 平台及机器人连接。"""
    if not callable(getattr(event, "get_platform_name", None)) or event.get_platform_name() != "aiocqhttp":
        return None
    platform_id = str(event.get_platform_id() or "")
    self_id = str(event.get_self_id() or "")
    if not platform_id or not self_id.isascii() or not self_id.isdigit() or int(self_id) <= 0:
        return None
    return platform_id, self_id


def _registered_command_names():
    # 读取全部已注册指令，包括当前连接未启用的插件；不调用 filter()，
    # 避免参数校验、权限检查或 parsed_params 污染。重载后即时反映新名单。
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.filter.command_group import CommandGroupFilter
    from astrbot.core.star.star_handler import EventType, star_handlers_registry
    for handler in star_handlers_registry.get_handlers_by_event_type(
            EventType.AdapterMessageEvent, only_activated=False):
        for handler_filter in handler.event_filters:
            if isinstance(handler_filter, (CommandFilter, CommandGroupFilter)):
                yield from handler_filter.get_complete_command_names()


def _message_command(event, wake_prefixes=()):
    for text in command_candidates(event, Plain, wake_prefixes):
        queue = parse_queue_command(text)
        if queue:
            return platform_policy.QUEUE_COMMANDS[queue[0]]
        if _ROUND_CMD_RE.match(text):
            return '第N轮'
        command = platform_policy.match_command(text)
        if command:
            return command
    if callable(getattr(event, 'get_self_id', None)) and RequestReviewFilter().filter(event, {}):
        return '申请审批'
    return None


class PlatformCommandPermissionFilter(CustomFilter):
    """插入本插件处理器首位，在参数转换前静默检查平台配置。"""
    _battle_platform_policy = True

    def __init__(self, command, allowed):
        super().__init__(False)
        self.command, self.allowed = command, allowed

    def filter(self, event, cfg):
        return self.allowed(event, self.command)


class OfficialQueueFilter(CustomFilter):
    def filter(self, event, cfg) -> bool:
        name = getattr(event, "get_platform_name", None)
        if not callable(name):
            return False
        platform = name()
        # 官方平台统一在此分流：本插件只开放等车，不拦其他插件。
        # OneBot 仅呼叫全体可执行；其他等车指令静默，群命令禁止默认 LLM。
        if platform in QUEUE_PLATFORMS:
            return True
        prefixes = cfg.get('wake_prefix', [])
        if _message_command(event, prefixes):
            return True
        if platform != 'aiocqhttp':
            return False
        return bool(event.get_group_id() and is_command_message(event, Plain, _registered_command_names, prefixes))


class RequestReviewFilter(CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        scope = _review_scope(event)
        if scope is None:
            return False
        raw = getattr(event.message_obj, "raw_message", None)
        if request_payload(raw, scope[1]) is not None or invite_card_payload(raw, scope[1]) is not None:
            return True
        return (isinstance(raw, dict) and raw.get("post_type") == "message"
                and raw.get("message_type") == "private"
                and parse_decision(event.get_message_str()) is not None)

_HELP_HINT = "\n还想看点别的就发：/帮助 喵～"
# 未绑定战队 / 非群聊 的统一提示（全插件共用，避免同一种情况出现多套说法）
_NEED_GROUP = "⚠️ 这个要在群里用喵。"

# 以下几条在多个 handler 里逐字重复，抽成常量；改文案只改这里
_ERR_QUERY = "❌ 查询出错喵…稍后再试一次嘛 (；・∀・)"
_ERR_EXPORT = "❌ 导出出错喵…稍后再试一次嘛 (；・∀・)"
_NEED_BIND = (
    "喵…你还没有绑定参赛ID喵。\n"
    "先 /查ID <参赛ID> 模糊查一下，再用 /绑定ID <参赛ID> 绑上就好啦～"
)
_NO_REPORT = "❌ 群里翻不到战报喵，先用 /排表 生成一份吧。"
_ADMIN_ONLY = "❌ 这个只有超级管理员能用喵。"
_USAGE_MANAGE_ID = "用法喵：管理ID <参赛ID[,参赛ID...]> <用户名>"
_USAGE_BROADCAST = "用法喵：通告 <内容>\n　或：通告 <群号/QQ号>\n<内容>"
_GROUP_DISABLED = "🚫 群 {} 已经禁用插件功能喵。"


def _letter_aliases(prefix: str, letters: str = "ID") -> set[str]:
    """AstrBot 逐字匹配指令，兼容已剥离和仍保留斜杠的消息。"""
    return {
        slash + prefix + "".join(suffix)
        for slash in ("", "/")
        for suffix in product(*((letter.upper(), letter.lower()) for letter in letters))
    } - {prefix + letters}


def _strip_command(raw: str, cmds: tuple[str, ...]) -> str:
    """剥离指令词前缀（兼容带/不带唤醒前缀）。"""
    raw = raw.strip()
    for cmd in sorted(cmds, key=len, reverse=True):
        if raw[:len(cmd)].casefold() == cmd.casefold():
            return raw[len(cmd):].strip()
    return raw


def _parse_settle_args(payload: str) -> tuple[list[int | None], int]:
    """逐个解析月份与一个名次数；不写月份仍使用上个月。"""
    months: list[int | None] = []
    ranks = None
    for tok in re.split(r"[\s,，、]+", payload.strip()):
        if not tok:
            continue
        if tok.isdigit():
            if ranks is not None:
                raise ValueError("名次数只需填写一次喵。")
            ranks = int(tok)
            continue
        m = _TOKEN_MONTH_RE.fullmatch(tok)
        if m:
            month = _cn_to_int(m.group(1) or m.group(2))
            if month is None or not 1 <= month <= 12:
                raise ValueError("月份要在 1~12 之间喵。")
            if month not in months:
                months.append(month)
            continue
        raise ValueError(f"无法识别参数「{tok}」喵，请用：/结算 [月份...] [名次数]。")
    return months or [None], ranks if ranks is not None else 4


def _is_report_text(text: str) -> bool:
    """文本首行是否是一份战报的开头（友谊赛 `战队: …` 或踢馆 `A踢馆B`）。"""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    first = lines[0].lstrip()
    return bool(TEAM_RE.match(first)) or is_raid_header(first)


def _single_report_text(event: AstrMessageEvent) -> str | None:
    """只读取成员直接发送的单份纯文本战报。"""
    sender = event.get_sender_id()
    if not event.get_group_id() or not sender or str(sender) == str(event.get_self_id()):
        return None
    parts = event.get_messages()
    if not parts or any(not isinstance(part, Plain) or not isinstance(part.text, str) for part in parts):
        return None
    platform = event.get_platform_name()
    if platform == "aiocqhttp":
        # 原始消息段能识别适配器未呈现的合并转发、引用和附件。
        text = _onebot_group_text(event)
    else:
        if platform in QUEUE_PLATFORMS:
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if callback_field(raw, "message_reference") or str(callback_field(raw, "message_type")) == "103":
                return None
        text = "".join(part.text for part in parts).strip()
    if not text:
        return None
    header, *body = text.splitlines()
    if TEAM_RE.match(header):
        report_body = any(TIME_RE.match(line) or ROUND_RE.match(line) for line in body)
    elif is_raid_header(header):
        report_body = any(_BARE_DATE_RE.match(line) or _RAID_START_RE.match(line) for line in body)
    else:
        return None
    if not report_body:
        return None
    chunks = split_reports(text)
    return chunks[0] if len(chunks) == 1 else None


class SingleReportFilter(CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        return _single_report_text(event) is not None


def _parse_chunk(chunk: str) -> "ParseResult":
    """按首行分流解析：`A踢馆B` 走踢馆解析器，其余按友谊赛解析。

    两种格式的差异太大（无 `战队:`/`时间:` 前缀、无轮次、有 `(馆主)` 与 `规则`
    占位），共用一套 `parse_battle_report` 只会让友谊赛路径连带承担回归风险。
    """
    for line in chunk.splitlines():
        if line.strip():
            return parse_raid_report(chunk) if is_raid_header(line) else parse_battle_report(chunk)
    return parse_battle_report(chunk)


@register("battle_report", "RLotusX", "战队对战战报：排表、提交、排行、踢馆、趋势、导出", "1.47.1")
class BattleReportPlugin(Star):
    def __init__(self, context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        self.db: Database | None = None
        self.db_ready = False
        self._auto_record_groups: set[str] = set()
        self._draft_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._recent_drafts: dict[str, _RecentDrafts] = defaultdict(_RecentDrafts)
        self._review_inbox: ReviewInbox | None = None
        self._waiting_queues: WaitingQueues | None = None
        self._onebot_call_all: OneBotCallAll | None = None
        self._queue_callback_hooks = None
        self._waiting_task: asyncio.Task | None = None
        try:
            self.data_dir = StarTools.get_data_dir()
        except Exception as e:
            logger.warning(f"get_data_dir 失败，使用兜底目录: {e}")
            self.data_dir = Path("data/plugin_data/battle_report")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._superpre = SuperPrePackages(self.data_dir / "superpre")
        self._migrate_superpre_defaults()
        self._migrate_mc_defaults()
        self._mc: MCClient | None = None
        self._install_platform_permissions()
        self._comparison_webui = None
        self._standalone_frontend = None
        if callable(getattr(self.context, 'register_web_api', None)):
            try:
                from .report_webui import ComparisonWebUI
                self._comparison_webui = ComparisonWebUI(self, logger)
                self._comparison_webui.register()
            except Exception:
                logger.exception('战报对比 WebUI 初始化失败，原有指令继续可用')
        if self._comparison_webui:
            try:
                from .standalone_web import StandaloneFrontend
                self._standalone_frontend = StandaloneFrontend(self.context, logger,webui=self._comparison_webui)
                self._register_standalone_frontend()
            except Exception:
                logger.exception('独立战报入口初始化失败，后台 Pages 及原有指令继续可用')

    def _register_standalone_frontend(self):
        frontend = getattr(self, '_standalone_frontend', None)
        if not frontend:
            return False
        try:
            return frontend.register()
        except Exception:
            logger.exception('独立战报入口注册失败，后台 Pages 及原有指令继续可用')
            return False

    @property
    def _debug_enabled(self) -> bool:
        return self.config.get("debug_mode") is True

    @property
    def _show_chart_crest(self) -> bool:
        return self.config.get("show_chart_crest") is True

    def _migrate_superpre_defaults(self):
        """给升级前保存过原始默认配置的 OneBot 补上先行包指令。"""
        save = getattr(self.config, "save_config", None)
        if not callable(save):
            return
        marker = self.data_dir / ".superpre-defaults-v1"
        try:
            if marker.exists():
                return
            defaults = self.config.get("platform_command_defaults")
            onebot = defaults.get("aiocqhttp") if isinstance(defaults, dict) else None
            if isinstance(onebot, dict) and onebot.get("mode") == "仅开放勾选指令":
                allowed = onebot.get("allowed_commands")
                if allowed == list(platform_policy.LEGACY_ONEBOT_DEFAULTS):
                    onebot["allowed_commands"] = list(platform_policy.DEFAULT_COMMANDS["aiocqhttp"])
                    try:
                        save()
                    except Exception:
                        onebot["allowed_commands"] = allowed
                        raise
            marker.touch()
        except Exception:
            logger.exception("同步旧版 OneBot 默认先行包权限失败")

    def _migrate_mc_defaults(self):
        """只更新与旧版出厂配置完全相同的平台勾选，保留手动配置及连接专属规则。"""
        save = getattr(self.config, "save_config", None)
        marker = self.data_dir / "mc-defaults-v2"
        if not callable(save) or marker.exists():
            return
        changed = []
        try:
            defaults = self.config.get("platform_command_defaults", {})
            checked_v1 = (self.data_dir / "mc-defaults-v1").exists()
            for kind in ("aiocqhttp", "other"):
                rule = defaults.get(kind, {}) if isinstance(defaults, dict) else {}
                if not isinstance(rule, dict) or rule.get("mode") != "仅开放勾选指令":
                    continue
                old = rule.get("allowed_commands")
                # v1 对这个精确顺序已执行过迁移，随后手动取消勾选的不能重新开启。
                if checked_v1 and old == list(platform_policy.PRE_MC_DEFAULTS[kind]):
                    continue
                upgraded = platform_policy.upgraded_mc_selection(kind, old)
                if upgraded is not None:
                    changed.append((rule, old))
                    rule["allowed_commands"] = upgraded
            if changed:
                save()
            marker.touch()
        except Exception:
            for rule, old in changed:
                rule["allowed_commands"] = old
            logger.exception("同步 MC 默认指令权限失败")

    @staticmethod
    async def _announce_superpre(event: AstrMessageEvent, message: str):
        try:
            await asyncio.wait_for(event.send(event.plain_result(message)), 5)
        except Exception as exc:
            logger.warning("先行包开始回执发送失败：%s", type(exc).__name__)

    @filter.command("更新先行包", alias={"/更新先行包"})
    async def update_superpre(self, event: AstrMessageEvent):
        """由 OneBot 超级管理员从萌卡 CDN 更新当前超先行补丁。"""
        if event.get_platform_name() != "aiocqhttp" or not await self._is_super_admin(event):
            yield event.plain_result("只有超级管理员可以更新先行包。")
            return
        if not self._command_allowed(event, "更新先行包"):
            yield event.plain_result("当前 OneBot 连接未开放 /更新先行包，请在战报插件配置中开启。")
            return
        url = _strip_command(event.get_message_str(), ("/更新先行包", "更新先行包"))

        async def announce():
            await self._announce_superpre(event, "正在从萌卡下载先行包，完成后会回复。")

        try:
            reply = await self._superpre.update(url or None, on_start=announce)
        except SuperPreError as exc:
            if exc.__cause__:
                logger.warning("超先行补丁更新失败：%s", type(exc.__cause__).__name__)
            reply = str(exc)
        except Exception:
            logger.exception("先行包缓存更新失败")
            reply = "更新先行包失败，请检查服务器日志后重试。"
        yield event.plain_result(reply)

    @filter.command("下载先行包", alias={"/下载先行包"})
    async def download_superpre(self, event: AstrMessageEvent):
        """把服务器缓存的超先行补丁发到当前 QQ 群的群文件。"""
        group = str(event.get_group_id() or "")
        if not group.isascii() or not group.isdigit() or int(group) <= 0:
            yield event.plain_result("请在 QQ 群内使用 /下载先行包。")
            return
        bot = getattr(event, "bot", None)
        if event.get_platform_name() != "aiocqhttp" or bot is None:
            yield event.plain_result("请使用 SnowLuma / OneBot 机器人上传群文件。")
            return
        if not self._command_allowed(event, "下载先行包"):
            yield event.plain_result("当前 OneBot 连接未开放 /下载先行包，请在战报插件配置中开启。")
            return
        if error := await self._check_enabled(event):
            yield event.plain_result(error)
            return
        self_id = event.get_self_id()

        async def call(action, **params):
            return await bot.call_action(action, self_id=self_id, **params)

        async def announce():
            await self._announce_superpre(event, "正在处理先行包下载请求，完成后会回复。")

        try:
            reply = await self._superpre.send_to_group(str(int(group)), call, on_start=announce)
        except SuperPreError as exc:
            if exc.__cause__:
                logger.warning("先行包上传失败：%s", type(exc.__cause__).__name__)
            reply = str(exc)
        except Exception:
            logger.exception("先行包群文件发送失败")
            reply = "下载先行包失败，请检查服务器日志后重试。"
        yield event.plain_result(reply)

    @filter.on_astrbot_loaded()
    async def report_frontend_loaded(self):
        self._sync_queue_callbacks()
        # On cold startup the dashboard APP is constructed after plugin loading.
        if getattr(self, '_standalone_frontend', None) and not self._register_standalone_frontend():
            logger.warning('当前 AstrBot 未提供兼容的独立页面挂载接口，可继续使用后台 Pages 入口')

    @filter.on_platform_loaded()
    async def queue_platform_loaded(self):
        # 平台实例已创建、SDK登录任务尚未运行，此时加入INTERACTION订阅。
        self._sync_queue_callbacks()

    @filter.command('战报登录',alias={'/战报登录'})
    async def report_web_login(self,event:AstrMessageEvent):
        if getattr(event,'get_platform_name',lambda:'')()!='aiocqhttp':
            return
        if event.get_group_id():
            yield event.plain_result('请私聊机器人使用 /战报登录 获取账号和登录码喵。')
            return
        ui=getattr(self,'_comparison_webui',None)
        if ui is None or ui.auth is None:
            yield event.plain_result('战报登录暂不可用，请联系管理员喵。')
            return
        try:
            from .web_accounts import WebAuthError
            qq=str(event.get_sender_id())
            code=await ui.auth.issue_code(qq)
        except WebAuthError as exc:
            message=str(exc)
            yield event.plain_result(message if '喵' in message else message.rstrip('。')+'喵。')
            return
        except Exception:
            logger.exception('战报登录码生成失败')
            yield event.plain_result('登录码暂时无法生成，请稍后重试喵。')
            return
        account_text=''
        try:
            await ui.auth.ensure_accounts([qq])
            account=await ui.auth.credentials(qq)
            account_text='\n登录账号：'+account['username']
            if not account['enabled']:
                account_text+='\n密码登录已停用，仍可使用QQ登录码喵。'
            elif account['password']:
                account_text+='\n初始密码：'+account['password']+'\n登录后可修改密码喵。'
            else:
                account_text+='\n密码已修改，请使用现有密码喵。'
        except Exception:
            logger.exception('战报密码账号同步失败，QQ登录码仍可使用')
            account_text='\n密码账号暂未同步，可先使用QQ登录码喵。'
        event.stop_event()
        await event.send(event.plain_result('战报登录码：\n'+code+
            '\n在网页选择“QQ登录码”登录，5分钟内有效、限用一次喵。'+account_text))

    def _command_allowed(self, event, command):
        platform = getattr(event, 'get_platform_name', lambda: '')()
        platform_id = str(getattr(event, 'get_platform_id', lambda: '')() or '')
        return platform_policy.command_allowed(self.config, platform, platform_id, command)

    def _accept_command_handler(self, event, command):
        # 先行包处理器在 OneBot 上自行检查权限，以便回复未开放提示。
        if command in platform_policy.SUPERPRE_COMMANDS and getattr(event, "get_platform_name", lambda: "")() == "aiocqhttp":
            return True
        if self._command_allowed(event, command):
            return True
        # MC 没勾选时只让标准指令入口解释缺少的权限，执行前仍须复核。
        return command in platform_policy.MC_COMMANDS and bool(self._mc_whitelist_location(event))

    def _mc_whitelist_location(self, event):
        if getattr(event, "get_platform_name", lambda: "")() != "aiocqhttp":
            return None
        connection = str(getattr(event, "get_platform_id", lambda: "")() or "")
        return platform_policy.mc_whitelist_location(self.config, connection)

    def _install_platform_permissions(self):
        from astrbot.core.star.star_handler import EventType, star_handlers_registry
        for handler in star_handlers_registry.get_handlers_by_module_name(__name__):
            if handler.event_type != EventType.AdapterMessageEvent or handler.handler_name == 'official_queue_cmd':
                continue
            command = platform_policy.handler_command(handler)
            if command is None:
                continue
            filters = handler.event_filters
            filters[:] = [f for f in filters if not getattr(f, '_battle_platform_policy', False)]
            for handler_filter in filters:
                if isinstance(handler_filter, AutoScoreFilter):
                    handler_filter.enabled_groups = self._auto_record_groups
            filters.insert(0, PlatformCommandPermissionFilter(command, self._accept_command_handler))

    def _filter_platform_handlers(self, event):
        handlers = event.get_extra('activated_handlers')
        if not isinstance(handlers, list):
            return False

        def own(handler):
            return (getattr(handler, 'handler_module_path', None) == __name__
                    or getattr(getattr(handler, 'handler', None), '__self__', None) is self)

        def keep(handler):
            return (not own(handler) or getattr(handler, 'handler_name', '') == 'official_queue_cmd'
                    or self._accept_command_handler(event, platform_policy.handler_command(handler)))

        # 当前入口必须留在原位，避免 StarRequestSubStage 的迭代下标跳过下一项。
        handlers[:] = [handler for handler in handlers if keep(handler)]
        return any(not own(h) or getattr(h, 'handler_name', '') != 'official_queue_cmd' for h in handlers)

    async def initialize(self):
        """初始化：覆写 /第N轮 处理器显示名 + 连接 MySQL。"""
        self._friendly_round_display()
        self._sync_queue_callbacks()
        self._auto_record_groups.clear()
        try:
            self.db = Database(
                host=str(self.config.get("mysql_host", "127.0.0.1")),
                port=int(self.config.get("mysql_port", 3306)),
                user=str(self.config.get("mysql_user", "root")),
                password=str(self.config.get("mysql_password", "")),
                db=str(self.config.get("mysql_db", "astrbot_battle_report")),
            )
            await self.db.initialize()
            self._mc = MCClient(self.db)
            self.db_ready = True
            logger.info(f"战报插件数据库就绪: {self.config.get('mysql_db', 'astrbot_battle_report')}")
        except Exception as e:
            logger.error(f"战报插件数据库连接失败: {e}")
            self.db_ready = False
        if self.db_ready:
            try:
                self._auto_record_groups.update(await self.db.get_auto_record_groups())
            except Exception:
                logger.exception("读取自动记分群设置失败，可用 /自动记录 on 重新开启")
        if self.db_ready and getattr(self,'_comparison_webui',None):
            try:
                await self._comparison_webui.sync_accounts()
            except Exception:
                logger.exception('战队管理员账号自动同步失败，可私聊 /战报登录 重试')
        try:
            self._get_waiting_queues()
            self._waiting_task = asyncio.create_task(self._waiting_loop())
        except Exception:
            logger.exception("QQ 官方等车模块初始化失败，原战报功能继续运行")

    def _friendly_round_display(self):
        """覆写 /第N轮 处理器在仪表盘的显示名（函数名 round_cmd 不变）。

        仪表盘对 CustomFilter 处理器显示 handler_name（即函数名），这里在
        注册后把显示名改为友好的『/第N轮』。
        """
        try:
            from astrbot.core.star.star_handler import star_handlers_registry

            for handler in star_handlers_registry:
                if (
                    handler.handler_name == "round_cmd"
                    and "astrbot_plugin_battle_report" in (handler.handler_module_path or "")
                ):
                    handler.handler_name = "/第N轮"
                    return
        except Exception as e:
            logger.warning(f"设置 /第N轮 显示名失败: {e}")

    async def terminate(self):
        if getattr(self, "_mc", None):
            await self._mc.close()
        hooks = getattr(self, '_queue_callback_hooks', None)
        if hooks:
            try:
                await hooks.close()
            except Exception:
                logger.exception('等车按钮回调清理失败，继续关闭其他资源')
        frontend = getattr(self, '_standalone_frontend', None)
        if frontend:
            try:
                frontend.close()
            except Exception:
                logger.exception('独立战报入口移除失败，继续清理任务和数据库')
        task = getattr(self, "_waiting_task", None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        comparison = getattr(self, '_comparison_webui', None)
        if comparison:
            try:
                await comparison.close()
            except Exception:
                logger.exception('战报对比 WebUI 停止失败')
        if self.db:
            await self.db.close()

    # ---------- QQ 官方机器人友谊等车 ----------

    def _call_all_closed(self, now):
        return call_all_closed_message(now, self.config)

    def _get_waiting_queues(self):
        if getattr(self, "_waiting_queues", None) is None:
            self._waiting_queues = WaitingQueues(
                self.data_dir / "official_waiting_queues.json", self._send_waiting_message,
                self._waiting_roster, self._bind_waiting_id,
                proactive=bool(self.config.get("official_queue_proactive", True)), log=logger,
                call_all_closed=self._call_all_closed)
        self._waiting_queues.proactive = bool(self.config.get("official_queue_proactive", True))
        return self._waiting_queues

    async def _waiting_loop(self):
        while True:
            try:
                self._sync_queue_callbacks()
                if self.config.get("official_queue_enabled", True):
                    queues = self._get_waiting_queues()
                    await queues.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("QQ 官方等车定时处理失败")
            await asyncio.sleep(15)

    async def _send_waiting_message(self, scope, text, keyboard, reply, *, plain=False, call_all=False):
        platform_id, appid, group_id = scope
        platform = self.context.get_platform_inst(platform_id)
        if (platform is None or platform.meta().name not in QUEUE_PLATFORMS
                or str(platform.appid) != appid):
            raise RuntimeError("原 QQ 官方机器人连接不可用")
        if self._check_db() or await self._is_group_banned(group_id, appid):
            raise RuntimeError("本群等车推送暂不可用")
        closed = self._call_all_closed(self._get_waiting_queues().clock()) if call_all or keyboard else None
        if call_all and closed:
            raise CallAllClosed(closed)
        if plain:
            params = dict(msg_type=0, content=text, **reply)
        else:
            template = str(self.config.get("official_queue_markdown_template_id", "") or "").strip()
            markdown = ({"custom_template_id": template, "params": [
                {"key": str(self.config.get("official_queue_markdown_param", "content") or "content"),
                 "values": [text]}]} if template else {"content": text})
            params = dict(msg_type=2, markdown=markdown, **reply)
            if keyboard:
                try:
                    target_scope = mapped_group(self.config, platform_id, group_id)
                except ValueError:
                    target_scope = None
                if closed or (target_scope and self._get_onebot_call_all().remaining(target_scope) > 0):
                    rows = [{**row, 'buttons': [b for b in row['buttons'] if b.get('id') != 'call_all']}
                            for row in keyboard['content']['rows']]
                    keyboard = {**keyboard, 'content': {**keyboard['content'],
                        'rows': [row for row in rows if row['buttons']]}}
                params["keyboard"] = keyboard
        result = await asyncio.wait_for(platform.client.api.post_group_message(
            group_openid=group_id, **params), timeout=20)
        return require_queue_receipt(result)

    async def _bind_waiting_id(self, scope, uid, query):
        home = await self._get_group_home(scope[2], scope[1])
        if not home:
            home = await self.db.find_official_link_home(query)
        result = await self.db.request_official_link(home, scope[1], uid, query)
        if result['linked']:
            return dict(linked=True, home_team=home, user_id=result['user_id'], query=result['name'])
        return dict(pending=True, message=(f"正在关联「{queue_safe(result['name'])}」喵。\n"
                    f"请用该角色原 QQ 给原来的机器人发送：/确认关联 {result['code']}\n"
                    "确认码10分钟有效，确认后即可使用原账号权限喵。"))

    async def _waiting_roster(self, scope, openids):
        if self._check_db():
            return '', {}
        _, appid, group_id = scope
        home = await self._get_group_home(group_id, appid)
        if not home:
            return '', {}
        return home, await self.db.get_official_role_names(home, appid, openids)

    @filter.custom_filter(OfficialQueueFilter, priority=10000)
    async def official_queue_cmd(self, event: AstrMessageEvent):
        """官方等车，以及 QQ 两种接入的命令与默认对话分流。"""
        command = (parse_queue_command(command_message_text(event, Plain))
                   or parse_queue_command(event.get_message_str() or ''))
        if command is None:
            event.should_call_llm(True)
            has_handlers = self._filter_platform_handlers(event)
            if self._debug_enabled:
                key = platform_policy.match_command(event.get_message_str() or "")
                if key in platform_policy.MC_COMMANDS:
                    selected = any(platform_policy.handler_command(h) == key for h in
                                   (event.get_extra("activated_handlers") or []))
                    logger.info("[MC 指令] command=%s platform=%s connection=%s wake=%s allowed=%s selected=%s",
                                key, event.get_platform_name(), event.get_platform_id(),
                                getattr(event, "is_at_or_wake_command", False),
                                self._command_allowed(event, key), selected)
            if event.get_platform_name() in QUEUE_PLATFORMS and not has_handlers:
                event.stop_event()
                event.clear_result()
            return
        event.stop_event()
        if not self._command_allowed(event, platform_policy.QUEUE_COMMANDS[command[0]]):
            event.clear_result()
            return
        try:
            if event.get_platform_name() == 'aiocqhttp' and command[0] == '呼叫全体':
                await self._call_all_onebot(event, command[1])
                return
            if event.get_platform_name() not in QUEUE_PLATFORMS:
                return
            if command is None:
                return
            if not self.config.get("official_queue_enabled", True):
                await event.send(event.plain_result("友谊等车功能尚未启用喵。"))
                return
            source = getattr(event.message_obj, "raw_message", None)
            group = getattr(source, "group_openid", None)
            if isinstance(source, dict):
                group = source.get("group_openid")
            if not group or str(group) != str(event.get_group_id()):
                await event.send(event.plain_result("友谊等车要在 QQ 官方机器人的群聊里用喵。"))
                return
            action, raw = command
            request_options = {}
            if action == '呼叫全体':
                request_options['requested_at'] = self._get_waiting_queues().clock()
            err = await self._group_check(event)
            if err:
                await event.send(event.plain_result(err))
                return
            platform_id = event.get_platform_id()
            platform = self.context.get_platform_inst(platform_id)
            if platform is None or platform.meta().name not in QUEUE_PLATFORMS:
                raise RuntimeError("QQ 官方机器人连接不可用")
            scope = (str(platform_id), str(platform.appid), str(group))
            uid = str(event.get_sender_id())
            name = queue_group_nickname(source, str(event.get_sender_name() or ''))
            await self._get_waiting_queues().execute(
                scope, action, raw, uid, '' if name == uid else name,
                str(event.message_obj.message_id or ''), **request_options)
        except Exception:
            if event.get_platform_name() == 'aiocqhttp':
                logger.exception('OneBot 呼叫全体操作失败')
                await event.send(event.plain_result('呼叫全体操作失败，请稍后重新发送指令喵。'))
                return
            logger.exception("QQ 官方等车操作或面板发送失败")
            await event.send(event.plain_result("友谊等车操作或面板发送失败喵，请 /友谊等车 查看当前队列。"))
        finally:
            event.clear_result()

    async def _call_all_onebot(self, event, raw):
        if raw:
            await event.send(event.plain_result('用法喵：/呼叫全体'))
            return
        scope = _review_scope(event)
        group = str(event.get_group_id() or '')
        if scope is None or not group.isascii() or not group.isdigit() or int(group) <= 0:
            await event.send(event.plain_result('呼叫全体要在 SnowLuma 群聊里用喵。'))
            return
        if not self.config.get('official_queue_enabled', True):
            await event.send(event.plain_result('友谊等车功能尚未启用喵。'))
            return
        service = self._get_onebot_call_all()
        requested_at = service.clock()
        err = await self._group_check(event)
        if err:
            await event.send(event.plain_result(err))
            return
        async def send():
            sender = callback_field(getattr(event.message_obj, 'raw_message', None), 'sender')
            name = queue_group_nickname(sender, callback_field(sender, 'nickname')) or event.get_sender_name()
            if not isinstance(name, str) or name == str(event.get_sender_id()):
                name = ''
            invitation = call_all_invitation(name, requested_at)
            return await self._send_onebot_call_all(event.bot, scope[1], group, invitation)
        prompt = await service.execute((*scope, group), str(event.message_obj.message_id or ''),
                                       send, requested_at=requested_at)
        if prompt:
            await event.send(event.plain_result(prompt))

    def _get_onebot_call_all(self):
        if getattr(self, '_onebot_call_all', None) is None:
            self._onebot_call_all = OneBotCallAll(self.data_dir / 'onebot_call_all.json', log=logger,
                                                 call_all_closed=self._call_all_closed)
        return self._onebot_call_all

    async def _send_onebot_call_all(self, bot, self_id, group, invitation):
        return await asyncio.wait_for(bot.call_action('send_group_msg',
            self_id=int(self_id), group_id=int(group), message=[
                {'type': 'at', 'data': {'qq': 'all'}},
                {'type': 'text', 'data': {'text': '\n' + invitation}},
            ]), timeout=20)

    def _sync_queue_callbacks(self):
        try:
            if getattr(self, '_queue_callback_hooks', None) is None:
                self._queue_callback_hooks = QueueCallbackHooks(self.context, self._queue_call_all_callback, logger)
            self._queue_callback_hooks.sync()
        except Exception:
            logger.exception('等车互动回调挂接失败，手动指令和其他功能继续可用')

    async def _queue_call_all_callback(self, platform, interaction):
        hooks = self._queue_callback_hooks
        interaction_id = callback_field(interaction, 'id')
        if not isinstance(interaction_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', interaction_id):
            logger.warning('呼叫全体回调缺少有效互动ID，未发送')
            return
        try:
            _, group_openid, member_openid = callback_identity(platform, interaction)
            appid = str(platform.appid)
            source_id = str(platform.meta().id)
            if (self.context.get_platform_inst(source_id) is not platform
                    or platform.meta().name not in QUEUE_PLATFORMS
                    or not self.config.get('official_queue_enabled', True) or self._check_db()):
                raise ValueError('官方连接或友谊等车功能暂不可用')
            source_allowed = any(platform_policy.command_allowed(self.config, platform.meta().name, source_id, cmd)
                                 for cmd in platform_policy.QUEUE_COMMANDS.values())
            scope = mapped_group(self.config, source_id, group_openid)
            target = self.context.get_platform_inst(scope[0])
            if target is None or target.meta().name != 'aiocqhttp':
                raise ValueError('映射的SnowLuma连接不可用')
            if not source_allowed or not platform_policy.command_allowed(self.config, 'aiocqhttp', scope[0], '呼叫全体'):
                await hooks.acknowledge(platform, interaction_id, 4)
                return
            service = self._get_onebot_call_all()
            requested_at = service.clock()
            clicked_at = click_time(interaction, requested_at)
            was_cooling = service.remaining(scope) > 0
        except ValueError as error:
            logger.warning('呼叫全体回调未执行：%s；官方连接=%s，群OpenID=%s', error,
                           platform.meta().id, callback_field(interaction, 'group_openid', ''))
            await hooks.acknowledge(platform, interaction_id, 1)
            return
        # 先回应收到事件，避免QQ客户端持续loading；确认回应后才开始业务发送。
        if not await hooks.acknowledge(platform, interaction_id, 0):
            return
        if await self.db.get_group_ban(group_openid) or await self.db.get_group_ban(scope[2]):
            logger.warning('呼叫全体回调命中禁用群，未发送')
            return
        bot = target.get_client()
        requester = ''
        async def verify_target(*, for_call):
            nonlocal requester
            # 映射/权限变化时不能继续把旧目标当作新配置发送。
            if (mapped_group(self.config, source_id, group_openid) != scope
                    or self.context.get_platform_inst(scope[0]) is not target
                    or not self.config.get('official_queue_enabled', True)
                    or not platform_policy.command_allowed(self.config, 'aiocqhttp', scope[0], '呼叫全体')):
                raise ValueError('呼叫全体配置已改变，请重新点击')
            login = await asyncio.wait_for(bot.call_action('get_login_info', self_id=int(scope[1])), timeout=10)
            if isinstance(login, dict) and (login.get('status') == 'failed' or login.get('retcode', 0) != 0):
                login = None
            if isinstance(login, dict) and 'data' in login:
                login = login['data'] if login.get('retcode', 0) == 0 else None
            if not isinstance(login, dict) or str(login.get('user_id')) != scope[1]:
                raise ValueError('无法确认映射的SnowLuma机器人QQ')
            if for_call and not self._call_all_closed(service.clock()):
                try:
                    requester = await asyncio.wait_for(lookup_requester(
                        self.context, self.db, bot, scope, appid, group_openid, member_openid), timeout=2)
                except Exception as error:
                    logger.warning('呼叫全体群昵称查询失败：%s', type(error).__name__)
                if not requester or requester == member_openid:
                    requester = queue_group_nickname(interaction)
                queues = getattr(self, '_waiting_queues', None)
                if queues and (not requester or requester == member_openid):
                    requester = queues.current_nickname((source_id, appid, group_openid), member_openid)
                if requester == member_openid:
                    requester = ''
            if (mapped_group(self.config, source_id, group_openid) != scope
                    or self.context.get_platform_inst(scope[0]) is not target
                    or self.context.get_platform_inst(source_id) is not platform
                    or str(platform.appid) != appid
                    or not self.config.get('official_queue_enabled', True) or self._check_db()
                    or not platform_policy.command_allowed(self.config, 'aiocqhttp', scope[0], '呼叫全体')
                    or not any(platform_policy.command_allowed(self.config, platform.meta().name, source_id, cmd)
                               for cmd in platform_policy.QUEUE_COMMANDS.values())
                    or await self.db.get_group_ban(group_openid) or await self.db.get_group_ban(scope[2])):
                raise ValueError('呼叫全体映射、权限或群状态已改变，未发送')
        async def send():
            invitation = call_all_invitation(requester, clicked_at)
            return await self._send_onebot_call_all(bot, scope[1], scope[2], invitation)
        prompt = await service.execute(scope, f'qqinteraction:{appid}:{interaction_id}', send,
                                       status_only=was_cooling, requested_at=requested_at,
                                       verify_target=verify_target)
        if prompt:
            # 普通文字回执；永远不在通知失败后再次@全体。
            await asyncio.wait_for(bot.call_action('send_group_msg', self_id=int(scope[1]),
                group_id=int(scope[2]), message=[{'type': 'text', 'data': {'text': prompt}}]), timeout=20)

    def _official_appid(self, event):
        get_name = getattr(event, "get_platform_name", None)
        if not callable(get_name) or get_name() not in QUEUE_PLATFORMS:
            return None
        platform = self.context.get_platform_inst(event.get_platform_id())
        if platform is None or platform.meta().name not in QUEUE_PLATFORMS:
            return None
        return str(platform.appid)

    async def _identity_qq(self, event):
        """SnowLuma 使用 QQ；官方账号仅通过已验证、AppID 隔离的身份关联取原 QQ。"""
        name = getattr(event, "get_platform_name", None)
        if not callable(name) or name() not in QUEUE_PLATFORMS:
            return str(event.get_sender_id()) if event.get_sender_id() else None
        if self._check_db():
            return None
        appid = self._official_appid(event)
        if not appid:
            return None
        identity = await self.db.get_official_identity(appid, str(event.get_sender_id()))
        return str(identity['qq_id']) if identity else None

    async def _has_team_permission(self, event, home):
        qq = await self._identity_qq(event)
        return bool(qq) and await self.db.is_team_admin(home, qq)

    @filter.command("确认关联", alias={"/确认关联"})
    async def confirm_identity(self, event: AstrMessageEvent):
        """角色原 QQ 在 SnowLuma 端确认一次官方身份关联。"""
        platform = getattr(event, "get_platform_name", None)
        if not callable(platform) or platform() != 'aiocqhttp':
            yield event.plain_result("请用原 QQ 在 SnowLuma 端确认关联喵。")
            return
        err = await self._group_check(event)
        if err:
            yield event.plain_result(err)
            return
        code = _strip_command(event.get_message_str(), ('确认关联', '/确认关联')).strip()
        if not re.fullmatch(r'[A-Fa-f0-9]{16}', code):
            yield event.plain_result("用法喵：/确认关联 确认码")
            return
        status = await self.db.confirm_official_link(code, str(event.get_sender_id()))
        messages = {'ok': '账号关联成功喵，官方账号现在可使用原账号已有的插件权限。',
                    'invalid': '确认码无效或已过期喵，请在官方端重新 /等车ID。',
                    'denied': '只有该角色的原 QQ 可以确认关联喵。',
                    'conflict': '账号已有其他关联喵，请先由原 QQ 解除关联。'}
        yield event.plain_result(messages[status])

    @filter.command("解除官方关联", alias={"/解除官方关联"})
    async def revoke_identity(self, event: AstrMessageEvent):
        """仅原 QQ 撤销自己的官方账号关联，不删除角色或参赛 ID。"""
        platform = getattr(event, "get_platform_name", None)
        if not callable(platform) or platform() != 'aiocqhttp':
            yield event.plain_result("请用原 QQ 在 SnowLuma 端解除关联喵。")
            return
        err = await self._group_check(event)
        if err:
            yield event.plain_result(err)
            return
        if _strip_command(event.get_message_str(), ('解除官方关联', '/解除官方关联')):
            yield event.plain_result("用法喵：/解除官方关联")
            return
        count = await self.db.revoke_official_links(str(event.get_sender_id()))
        yield event.plain_result('官方账号关联已解除喵。' if count else '没有需要解除的官方关联喵。')

    # ---------- 内部工具 ----------

    def _get_review_inbox(self) -> ReviewInbox:
        if getattr(self, "_review_inbox", None) is None:
            self._review_inbox = ReviewInbox(self.data_dir / "request_reviews.json", log=logger)
        return self._review_inbox

    @filter.custom_filter(RequestReviewFilter, priority=100)
    async def review_request(self, event: AstrMessageEvent):
        """接收申请或超管私聊审批，不依赖 MySQL、群绑定或群权限。"""
        scope = _review_scope(event)
        if scope is None:
            return
        raw = getattr(event.message_obj, "raw_message", None)
        payload = request_payload(raw, scope[1])
        card = invite_card_payload(raw, scope[1]) if payload is None and not event.get_group_id() else None
        if card is not None:
            payload = card
        if payload is not None:
            admin = str(self.config.get("super_admin", "") or "").strip()
            if not admin.isascii() or not admin.isdigit() or int(admin) <= 0:
                event.stop_event()
                logger.warning("收到 QQ 申请，但未配置有效的 super_admin")
                return
            try:
                inbox = self._get_review_inbox()
                if card is not None and not await inbox.supports_invite_cards(scope, event.bot):
                    return
                event.stop_event()
                await inbox.receive(payload, scope, event.bot, admin)
            except Exception:
                event.stop_event()
                logger.exception("保存或转发 QQ 申请失败")
            return
        if (not isinstance(raw, dict) or raw.get("post_type") != "message"
                or raw.get("message_type") != "private" or event.get_group_id()
                or not await self._is_super_admin(event)):
            return
        decision = parse_decision(event.get_message_str())
        if decision is None:
            return
        event.stop_event()
        reply = next((m for m in event.get_messages() if isinstance(m, Reply)), None)
        reply_ids = [str(reply.id)] if reply is not None else []
        raw_messages = raw.get("message", [])
        if isinstance(raw_messages, list):
            for segment in raw_messages:
                if isinstance(segment, dict) and segment.get("type") == "reply":
                    data = segment.get("data")
                    reply_ids.append(str(data.get("id", "")) if isinstance(data, dict) else "")
        reply_message = ({"sender_id": getattr(reply, "sender_id", None),
                          "message_str": getattr(reply, "message_str", "")}
                         if reply is not None else None)
        try:
            result = await self._get_review_inbox().decide(
                scope, event.bot, str(event.get_sender_id()), *decision,
                reply_ids=reply_ids, reply_message=reply_message,
            )
        except Exception:
            logger.exception("处理 QQ 申请记录失败")
            result = "❌ 申请记录暂不可用，请联系维护者检查喵。"
        await event.send(event.plain_result(result))

    @filter.command("申请列表", alias={"/申请列表"})
    async def request_list(self, event: AstrMessageEvent):
        if event.get_group_id() or not await self._is_super_admin(event):
            return
        event.stop_event()
        scope = _review_scope(event)
        if scope is None:
            await event.send(event.plain_result("请在 QQ 私聊中查看申请喵。"))
            return
        try:
            result = await self._get_review_inbox().list_requests(scope)
        except Exception:
            logger.exception("读取 QQ 申请列表失败")
            result = "❌ 申请记录暂不可用，请联系维护者检查喵。"
        await event.send(event.plain_result(result))

    @filter.command("刷新申请", alias={"/刷新申请"})
    async def request_refresh(self, event: AstrMessageEvent):
        if event.get_group_id() or not await self._is_super_admin(event):
            return
        event.stop_event()
        scope = _review_scope(event)
        raw = getattr(event.message_obj, "raw_message", None)
        if (scope is None or not isinstance(raw, dict) or raw.get("post_type") != "message"
                or raw.get("message_type") != "private"):
            await event.send(event.plain_result("请在 QQ 私聊中刷新申请喵。"))
            return
        token = _strip_command(event.get_message_str(), ("/刷新申请", "刷新申请")).strip().upper()
        if token and not re.fullmatch(r"[0-9A-F]{8}", token):
            await event.send(event.plain_result("用法：/刷新申请，或 /刷新申请 编号"))
            return
        try:
            result = await self._get_review_inbox().refresh_requests(
                scope, event.bot, str(event.get_sender_id()), token=token or None)
        except Exception:
            logger.exception("刷新 QQ 申请失败")
            result = "❌ 刷新申请失败，请查看日志喵。"
        await event.send(event.plain_result(result))

    def _check_db(self) -> str | None:
        """数据库未就绪时返回提示文案。"""
        if not self.db_ready or self.db is None:
            return "❌ 连不上数据库喵…检查一下插件配置里的 MySQL 连接信息吧 (；・∀・)"
        return None

    def _date_from(self, days: int) -> str | None:
        if not days or days <= 0:
            return None
        return (datetime.now() - timedelta(days=days)).date().isoformat()

    async def _is_manager(self, event: AstrMessageEvent, group_id: str | None = None) -> bool:
        """本队管理员兼具插件内的群管理权限；不会改变 QQ 平台角色。"""
        if await self._is_super_admin(event) or event.is_admin():
            return True
        original_qq = await self._identity_qq(event)
        get_config = getattr(getattr(self, 'context', None), 'get_config', None)
        if self._official_appid(event) and original_qq and callable(get_config):
            config = get_config(getattr(event, 'unified_msg_origin', None))
            if original_qq in {str(value) for value in config.get('admins_id', [])}:
                return True
        target_group = group_id or event.get_group_id()
        if target_group and self.db_ready and self.db:
            home = await self._get_group_home(target_group, self._official_appid(event))
            if home and original_qq and await self.db.is_team_admin(home, original_qq):
                return True
        try:
            group = await event.get_group(group_id) if group_id else await event.get_group()
        except Exception as e:
            logger.warning(f"获取群信息失败: {e}")
            group = None
        if group is None:
            return False
        senders = {str(event.get_sender_id())}
        if original_qq:
            senders.add(original_qq)
        if str(getattr(group, 'group_owner', None)) in senders:
            return True
        admins = {str(a) for a in (getattr(group, 'group_admins', None) or [])}
        return bool(senders & admins)

    @staticmethod
    def _extract_msg_text(msg: dict) -> str:
        """从 OneBot 消息对象中提取纯文本。

        优先取 message 段拼接；若某来源（message 段 / raw_message）被平台截断，
        取两者中较长者，避免只拿到半截战报。
        """
        arr = msg.get("message")
        seg_text = ""
        if isinstance(arr, list):
            parts = []
            for seg in arr:
                if isinstance(seg, dict) and seg.get("type") == "text":
                    parts.append(str(seg.get("data", {}).get("text", "")))
            seg_text = "".join(parts)
        raw = str(msg.get("raw_message") or msg.get("message_str") or "")
        return seg_text if len(seg_text) >= len(raw) else raw

    async def _read_latest_report(self, event: AstrMessageEvent) -> str | None:
        """从群聊记录中读取最近一条以『战队:』开头的战报文本。"""
        bot = getattr(event, "bot", None)
        group_id = event.get_group_id()
        if bot is None or not group_id:
            return None
        try:
            gid = int(group_id)
        except (ValueError, TypeError):
            gid = group_id
        try:
            ret = await bot.call_action(
                "get_group_msg_history",
                group_id=gid,
                count=50,
                message_id=0,
            )
        except Exception as e:
            logger.warning(f"读取群消息历史失败: {e}")
            return None
        messages = (ret or {}).get("messages", []) if isinstance(ret, dict) else []
        best = None  # (time, text, message)
        for msg in messages:
            text = self._extract_msg_text(msg)
            if text.strip() and TEAM_RE.match(text.lstrip().splitlines()[0]):
                t = msg.get("time") or 0
                if best is None or t >= best[0]:
                    best = (t, text, msg)
        group_id = str(group_id)
        if group_id not in self._auto_record_groups and group_id not in self._recent_drafts:
            return best[1] if best else None

        recent = self._recent_drafts[group_id]
        if best is None:
            if recent.sent and time.monotonic() - recent.sent_at < 30:
                return recent.sent[-1]
            return None
        _, text, message = best
        key = (str(message.get("message_id") or ""), text)
        if key != recent.history_key:
            recent.history_key = key
            sender = message.get("user_id") or (message.get("sender") or {}).get("user_id")
            # 平台可能先列出较早的回执。群里新发的草稿优先，已发送但未被历史列出的更新继续保留。
            if str(sender) == str(event.get_self_id()) and text.strip() in recent.sent:
                while recent.sent.popleft() != text.strip():
                    pass
            else:
                recent.sent.clear()
        return recent.sent[-1] if recent.sent else text

    @staticmethod
    def _find_forward_id(msg: dict) -> str | None:
        """从消息对象的 message 段中提取合并转发 id。"""
        arr = msg.get("message") if isinstance(msg, dict) else None
        if isinstance(arr, list):
            for seg in arr:
                if isinstance(seg, dict) and seg.get("type") == "forward":
                    data = seg.get("data") or {}
                    for k in ("id", "res_id", "forward_id"):
                        if data.get(k):
                            return str(data[k])
        return None

    @staticmethod
    def _extract_forward_text(item: dict) -> str:
        """提取合并转发内单条消息的纯文本（兼容 content / message 两种段结构）。

        与 _extract_msg_text 同理：取 message 段拼接与 raw_message 中较长者，防平台截断。
        """
        seg_text = ""
        for key in ("content", "message"):
            arr = item.get(key)
            if isinstance(arr, list):
                parts = []
                for seg in arr:
                    if isinstance(seg, dict) and seg.get("type") == "text":
                        parts.append(str(seg.get("data", {}).get("text", "")))
                if parts:
                    seg_text = "".join(parts)
                    break
        raw = str(item.get("raw_message") or item.get("message_str") or "")
        return seg_text if len(seg_text) >= len(raw) else raw

    async def _extract_reply_reports(self, event: AstrMessageEvent) -> list[str] | None:
        """从回复引用中提取战报文本列表。

        支持：引用的消息本身是战报文本，或引用的消息是合并转发（内含多条战报）。
        无回复/获取失败返回 None。
        """
        bot = getattr(event, "bot", None)
        if bot is None:
            return None
        reply = next(
            (c for c in event.get_messages() if isinstance(c, Reply)),
            None,
        )
        if reply is None or not reply.id:
            return None
        try:
            msg = await bot.call_action("get_msg", message_id=int(reply.id))
        except Exception as e:
            logger.warning(f"获取被引用消息失败: {e}")
            return None
        if not isinstance(msg, dict):
            return None

        forward_id = self._find_forward_id(msg)
        if forward_id:
            try:
                ret = await bot.call_action("get_forward_msg", id=forward_id)
            except Exception as e:
                logger.warning(f"获取合并转发消息失败: {e}")
                return None
            inner = (ret or {}).get("messages", []) if isinstance(ret, dict) else []
            texts = [self._extract_forward_text(m) for m in inner]
            if self._debug_enabled:
                for idx, t in enumerate(texts):
                    logger.info(
                        "引用转发第 %d 条 text_len=%d forward_msg=%s",
                        idx, len(t), str(t)[:50],
                    )
            # 只取战报消息（友谊赛『战队:』开头，或踢馆『A踢馆B』开头）
            return [chunk for t in texts if _is_report_text(t) for chunk in split_reports(t)]

        # 非转发：被引用消息自身的文本（须为战报）
        text = self._extract_msg_text(msg)
        if self._debug_enabled:
            logger.info(
                "引用消息 text_len=%d segs=%s raw_message_len=%d text_head=%s",
                len(text),
                len(msg.get("message")) if isinstance(msg.get("message"), list) else "?",
                len(str(msg.get("raw_message") or "")),
                text[:40].replace("\n", "\\n"),
            )
        if _is_report_text(text):
            # 兜底：get_msg 返回疑似被平台截断（无法完整解析）时，从群消息历史按 ID 重取
            if _parse_chunk(text).errors:
                alt = await self._read_msg_by_id_from_history(event, reply.id)
                if alt and len(alt) > len(text):
                    if self._debug_enabled:
                        logger.info("引用消息 get_msg 疑似截断，已从群消息历史取到更完整文本 (%d→%d)", len(text), len(alt))
                    text = alt
            return split_reports(text)
        return None

    async def _read_msg_by_id_from_history(self, event, message_id) -> str | None:
        """从群消息历史中按消息 ID 取文本（`get_msg` 返回被平台截断时的兜底路径）。

        取最近 50 条中 message_id 匹配的那条；未找到返回 None。
        """
        bot = getattr(event, "bot", None)
        group_id = event.get_group_id()
        if bot is None or not group_id:
            return None
        try:
            gid = int(group_id)
        except (ValueError, TypeError):
            gid = group_id
        try:
            ret = await bot.call_action(
                "get_group_msg_history", group_id=gid, count=50, message_id=0
            )
        except Exception as e:
            logger.warning(f"读取群消息历史失败: {e}")
            return None
        messages = (ret or {}).get("messages", []) if isinstance(ret, dict) else []
        for m in messages:
            if str(m.get("message_id")) == str(message_id):
                return self._extract_msg_text(m)
        return None

    async def _has_reply(self, event: AstrMessageEvent) -> bool:
        """消息是否带回复引用（轻量检查）。"""
        try:
            return any(isinstance(c, Reply) for c in event.get_messages())
        except Exception:
            return False

    # ---------- 排表 ----------

    async def _send_report_text(self, event: AstrMessageEvent, text: str):
        """可复制战报直接发送，避免回复装饰/清理/转图改写正文空白。"""
        text = lineup.normalize_duel_spacing(text)
        event.stop_event()
        await event.send(event.plain_result(text))
        group_id = str(event.get_group_id())
        if group_id in self._auto_record_groups or group_id in self._recent_drafts:
            recent = self._recent_drafts[group_id]
            recent.sent.append(text.strip())
            recent.sent_at = time.monotonic()
        if self._debug_enabled:
            logger.info("战报原文已按纯文本直接发送")

    async def _prepare_lineup(self, event: AstrMessageEvent, payload: str, timing: _ReportTiming):
        """命令与 LLM 工具共用群检查、名单解析、保存及模板生成。"""
        with timing.measure("group_check"):
            err = await self._group_check(event)
        if err:
            return [err + _HELP_HINT], None
        group_id = event.get_group_id()
        if not group_id:
            return ["⚠️ 排表要在群里用喵。" + _HELP_HINT], None

        if not payload:
            # 未传任何参数：分两段发送排表使用指南
            return [
                "欢迎使用海马集团 智能排表秘书喵～ (=^･ω･^=)\n"
                "指定规则：/排表 规则名称\n"
                "更多功能请发送：/帮助\n"
                "排表格式：",
                "/排表\n"
                "a队:云玩家 萌新 遗老\n"
                "b队:复读机 鸽子 柠檬"
            ], None
        with timing.measure("parse"):
            result = lineup.parse_lineup(payload, self.config.get("default_rule", "2/3【KOF】"))
        if result.errors:
            return [
                "❌ 排表没成功喵：\n" + "\n".join(result.errors)
                + "\n\n格式长这样喵：\na队:云玩家 萌新 遗老\nb队:复读机 鸽子 柠檬"
                + _HELP_HINT
            ], None
        if len(result.teams) < 2:
            return ["❌ 至少要两支队伍才排得起来喵。" + _HELP_HINT], None

        with timing.write():
            await self.db.replace_teams(group_id, result.teams)

        (team_a, players_a), (team_b, players_b) = result.teams[0], result.teams[1]
        today = datetime.now().strftime("%Y-%m-%d")
        gen = lineup.generate_template(
            team_a, players_a, team_b, players_b,
            today, result.rule, group_id,
            seed=(self.config.get("pairing_seed") or None),
        )

        return [], gen

    async def _publish_lineup(self, event: AstrMessageEvent, payload: str, timing: _ReportTiming) -> list[str]:
        group_id = str(event.get_group_id())
        lock_start = time.monotonic() if timing.enabled else None
        async with self._draft_locks[group_id]:
            if lock_start is not None:
                timing.phases["draft_lock"] = time.monotonic() - lock_start
            messages, gen = await self._prepare_lineup(event, payload, timing)
            if gen is None:
                return messages
            if group_id in self._auto_record_groups or group_id in self._recent_drafts:
                with timing.measure("group_history"):
                    await self._read_latest_report(event)
            timing.log("开始直发")
            try:
                with timing.measure("direct_send"):
                    await self._send_report_text(event, gen.template)
            except BaseException:
                timing.log("直发未完成")
                raise
            timing.log("直发返回")
            for warning in gen.warnings:
                await event.send(event.plain_result(warning))
            return []

    @filter.command("排表", alias={"/排表"})
    async def lineup_cmd(self, event: AstrMessageEvent):
        """排表：解析名单 → 存库 → 生成随机配对模板。"""
        timing = _ReportTiming(event, "排表", enabled=self._debug_enabled)
        messages = await self._publish_lineup(
            event, _strip_command(event.get_message_str(), _LINEUP_CMDS), timing)
        for message in messages:
            with timing.framework_reply(event):
                yield event.plain_result(message)

    @filter.llm_tool(name="battle_report_lineup")
    async def lineup_tool(self, event: AstrMessageEvent, lineup_text: str):
        r"""根据双方名单随机排表，在当前群发送今日比赛的完整战报模板。

        用户明确要求排表且提供双方队名、参赛 ID 后调用。只使用用户提供的名单，
        缺少队名或选手时先询问，不编造名单。规则未指定时使用插件默认规则。
        仅群聊可用，成功会直接发送战报并结束本轮回复，无需重写或重复发送；
        只保存排表名单，不提交比赛结果。发送失败不要自动重试。
        QQ 官方机器人仅提供友谊等车，不调用此工具。

        Args:
            lineup_text(string): 排表文本，双方各占一行“队名:选手1 选手2”；指定规则时放在首行。
                例如“a队:云玩家 萌新\nb队:遗老 鸽子”。含空格的完整 ID 用英文双引号包住，
                例如“a队:"示例 玩家" 萌新\nb队:遗老 鸽子”。不要附加解释或 Markdown 代码块。
        """
        if not self._command_allowed(event, '排表'):
            event.stop_event()
            event.clear_result()
            return None
        payload = lineup_text.strip()
        # 工具参数通常没有命令词；别把“排表队:选手”中的队名前缀删掉。
        if re.match(r"^/?排表(?:\s|$)", payload):
            payload = _strip_command(payload, _LINEUP_CMDS)
        timing = _ReportTiming(event, "AI排表", enabled=self._debug_enabled)
        messages = await self._publish_lineup(event, payload, timing)
        if messages:
            return "\n\n".join(messages)
        # 工具已直发；清除待处理结果，防止 AstrBot 工具执行器再次发送遗留消息。
        # stop_event 的强制停止标志仍保留，返回 None 使工具循环结束。
        event.clear_result()
        return None

    # ---------- 群战队绑定 ----------

    @filter.command("绑定战队", alias={"/绑定战队"})
    async def bind_home(self, event: AstrMessageEvent, team: str = ""):
        """超管可任意绑定；战队管理员重绑需同时管理原队和目标队。"""
        is_super = await self._is_super_admin(event)
        err = self._check_db() if is_super else await self._group_check(event)
        if err:
            yield event.plain_result(err)
            return
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        try:
            team = single_name(_strip_command(event.get_message_str(), ("绑定战队", "/绑定战队")) or team).upper()
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        if not team or len(team) > 64:
            yield event.plain_result("用法喵：绑定战队 <战队名>\n战队名最多 64 字。")
            return
        if not is_super and not await self._has_team_permission(event, team):
            yield event.plain_result(f"❌ 只有 {team} 的战队管理员才能绑定该战队喵，请超管先设置战队管理员。")
            return
        old_home = await self._get_group_home(group_id, self._official_appid(event))
        if not is_super and old_home and old_home != team and not await self._has_team_permission(event, old_home):
            yield event.plain_result(f"❌ 本群属于 {old_home} 喵，重绑需要同时拥有原战队和目标战队的管理权限。")
            return
        await self.db.set_group_home(group_id, team)
        await self.db.backfill_group_home(group_id, team)
        yield event.plain_result(
            f"✅ 本群战队已经绑定成 {team} 啦喵～ (=^･ω･^=)"
        )
        role = await self.db.get_group_chat_type_setting(group_id)
        guide = help_guide.render_group_help(role, team)
        if role is None:
            guide = help_guide.render_setup_guide(team, role) + "\n\n" + guide
        yield event.plain_result(guide)

    @filter.command("查看战队", alias={"/查看战队"})
    async def view_home(self, event: AstrMessageEvent):
        """查看本群战队"""
        err = await self._group_check(event)
        if err:
            yield event.plain_result(err)
            return
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        home = await self._get_group_home(group_id, self._official_appid(event))
        if home:
            yield event.plain_result(f"🏠 本群战队：{home} 喵～")
        else:
            yield event.plain_result(
                "喵…本群还没绑定战队，请超管或战队管理员用 /绑定战队 <战队> 绑一下。"
            )

    # ---------- 群禁用管理（超级管理员） ----------

    async def _admin_check(self, event) -> str | None:
        """组合检查：数据库就绪 + 超级管理员。"""
        err = self._check_db()
        if err:
            return err
        if not await self._is_super_admin(event):
            return _ADMIN_ONLY
        return None

    @filter.command("设置战队管理员", alias={"/设置战队管理员"})
    async def set_team_admins(self, event: AstrMessageEvent):
        """超管覆盖指定战队的管理员名单，支持多个 QQ。"""
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        try:
            args = parse_command_args(_strip_command(event.get_message_str(), ("设置战队管理员", "/设置战队管理员")), split_commas=True)
            if len(args) < 2:
                raise ValueError("用法喵：/设置战队管理员 <战队> <QQ号[,QQ号...]>")
            home, qqs = args[0].value.upper(), [a.value for a in args[1:]]
            if len(home) > 64 or any(not re.fullmatch(r"[1-9][0-9]{0,19}", qq) for qq in qqs):
                raise ValueError("战队名最多 64 字，QQ号须为不以 0 开头的纯数字喵。")
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        await self.db.set_team_admins(home, qqs)
        message=f"✅ {home} 的战队管理员已设为 {'、'.join(dict.fromkeys(qqs))} 喵～"
        try:
            ui=getattr(self,'_comparison_webui',None)
            if ui is None:raise RuntimeError('战报网页登录未初始化')
            await ui.sync_accounts(qqs)
            message+='\n网页账号已自动配置，管理员本人私聊 /战报登录 获取账号和初始密码喵。'
        except Exception:
            logger.exception('管理员授权已保存，网页账号自动配置失败')
            message+='\n管理员授权已保存，网页账号暂未同步，请稍后重试喵。'
        yield event.plain_result(message)

    @filter.command("移除战队管理员", alias={"/移除战队管理员"})
    async def remove_team_admin(self, event: AstrMessageEvent):
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        try:
            args = parse_command_args(_strip_command(event.get_message_str(), ("移除战队管理员", "/移除战队管理员")))
            if len(args) != 2 or not re.fullmatch(r"[1-9][0-9]{0,19}", args[1].value):
                raise ValueError("用法喵：/移除战队管理员 <战队> <QQ号>")
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        home, qq = args[0].value.upper(), args[1].value
        removed = await self.db.remove_team_admin(home, qq)
        yield event.plain_result(f"✅ 已移除 {home} 的战队管理员 {qq} 喵～" if removed else f"喵…{qq} 本来就不是 {home} 的战队管理员。")

    @filter.command("查看战队管理员", alias={"/查看战队管理员"})
    async def view_team_admins(self, event: AstrMessageEvent):
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        try:
            home = single_name(_strip_command(event.get_message_str(), ("查看战队管理员", "/查看战队管理员"))).upper()
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        if not home:
            yield event.plain_result("用法喵：/查看战队管理员 <战队>")
            return
        admins = await self.db.get_team_admins(home)
        yield event.plain_result(f"📋 {home} 的战队管理员喵：{'、'.join(admins) if admins else '尚未设置'}")

    @filter.command("禁群", alias={"/禁群"})
    async def ban_group(self, event: AstrMessageEvent, group_id: str = ""):
        """禁用某个群的全部插件功能（仅超级管理员）"""
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        gid = group_id.strip()
        if not gid:
            yield event.plain_result("用法喵：禁群 <群号>")
            return
        await self.db.set_group_ban(gid, True)
        yield event.plain_result(_GROUP_DISABLED.format(gid))

    @filter.command("启群", alias={"/启群"})
    async def enable_group(self, event: AstrMessageEvent, group_id: str = ""):
        """开启某个群的全部插件功能（仅超级管理员）"""
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        gid = group_id.strip()
        if not gid:
            yield event.plain_result("用法喵：启群 <群号>")
            return
        await self.db.set_group_ban(gid, False)
        yield event.plain_result(f"✅ 群 {gid} 的插件功能开回来啦喵～ (=^･ω･^=)")

    @filter.command("查群", alias={"/查群"})
    async def check_group(self, event: AstrMessageEvent, group_id: str = ""):
        """查询群的禁用状态（仅超级管理员）"""
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        gid = group_id.strip()
        if not gid:
            yield event.plain_result("用法喵：查群 <群号>")
            return
        banned = await self.db.get_group_ban(gid)
        yield event.plain_result(
            _GROUP_DISABLED.format(gid)
            if banned
            else f"✅ 群 {gid} 的插件功能好好的喵～"
        )

    @filter.command("战队列表", alias={"/战队列表"})
    async def list_teams(self, event: AstrMessageEvent):
        """查看全部战队"""
        err = self._check_db()
        if err:
            yield event.plain_result(err)
            return
        teams = await self.db.get_all_teams()
        if not teams:
            yield event.plain_result("喵…一个战队都还没有呢。")
            return
        yield event.plain_result("🏆 全部战队喵～\n" + "、".join(teams))

    @filter.command("群列表", alias={"/群列表"})
    async def list_groups(self, event: AstrMessageEvent, team: str = ""):
        """查看全部群及其绑定战队（可按战队过滤，仅超管）"""
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        filter_team = team.strip().upper() or None
        groups = await self.db.get_all_groups(filter_team)
        if not groups:
            yield event.plain_result(
                "喵…一个群都还没有呢。"
                if not filter_team
                else f"喵…还没有绑定 {filter_team} 的群呢。"
            )
            return
        title = (
            "📋 群列表喵～"
            if not filter_team
            else f"📋 绑定 {filter_team} 的群喵～"
        )
        lines = [title]
        for g in groups:
            mark = "🚫" if g["banned"] else "✅"
            home = g["home_team"] or "未绑定"
            lines.append(f"{mark} {g['group_id']} → {home}")
        yield event.plain_result("\n".join(lines))

    @filter.command("群聊属性", alias={"/群聊属性"})
    async def set_chat_type(self, event: AstrMessageEvent, chat_type: str = ""):
        """超管可设置任意群，本群绑定战队的管理员可设置本队群属性。"""
        is_super = await self._is_super_admin(event)
        err = self._check_db() if is_super else await self._group_check(event)
        if err:
            yield event.plain_result(err)
            return
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        home, role = await self._get_group_settings(group_id, self._official_appid(event))
        if not is_super:
            if not home:
                yield event.plain_result(help_guide.render_setup_guide(
                    home, role,
                ))
                return
            if not await self._has_team_permission(event, home):
                yield event.plain_result(f"❌ 只有超管或 {home} 的战队管理员才能设置群聊属性喵。")
                return
        chat_type = help_guide.normalize_chat_type(chat_type)
        if chat_type is None:
            yield event.plain_result("用法喵：群聊属性 <友谊群|战报群|主群>")
            return
        await self.db.set_group_chat_type(group_id, chat_type)
        yield event.plain_result(f"✅ 本群属性设成「{chat_type}」啦喵～ (=^･ω･^=)")
        guide = help_guide.render_group_help(chat_type, home)
        if not home:
            guide = help_guide.render_setup_guide(home, chat_type) + "\n\n" + guide
        yield event.plain_result(guide)

    @filter.command("通告", alias={"/通告"})
    async def broadcast(self, event: AstrMessageEvent):
        """发布通告（仅超管）：`通告 <内容>` 发到所有群；`通告 <群号/QQ号>\n<内容>` 仅发指定目标。"""
        err = await self._admin_check(event)
        if err:
            yield event.plain_result(err)
            return
        raw = event.get_message_str()
        rest = _strip_command(raw, ("通告", "/通告"))
        if not rest:
            yield event.plain_result(_USAGE_BROADCAST)
            return
        bot = getattr(event, "bot", None)
        if bot is None:
            yield event.plain_result("❌ 连不上平台喵… (；・∀・)")
            return

        # 首行是纯数字 → 视为指定目标（群/人），其余为内容
        lines = rest.split("\n")
        target = lines[0].strip() if lines and lines[0].strip().isdigit() else ""
        content = "\n".join(lines[1:]).strip() if target else rest
        if not content:
            yield event.plain_result(_USAGE_BROADCAST)
            return

        beijing = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        content = f"{content}\n{beijing}"

        # 指定目标：是群则发群消息，否则按私聊发给该用户
        if target:
            groups: list = []
            try:
                groups = await bot.call_action("get_group_list")
            except Exception as e:
                logger.warning(f"获取群列表失败: {e}")
            if not isinstance(groups, list):
                groups = []
            if any(str(g.get("group_id") or g.get("group")) == target for g in groups):
                try:
                    await bot.call_action("send_group_msg", group_id=int(target), message=content)
                except Exception as e:
                    logger.warning(f"通告发送失败 {target}: {e}")
                    yield event.plain_result(f"❌ 发到群 {target} 失败了喵：{e}")
                    return
                yield event.plain_result(f"📢 通告已经发到群 {target} 啦喵～ 🐾")
            else:
                try:
                    await bot.call_action("send_private_msg", user_id=int(target), message=content)
                except Exception as e:
                    logger.warning(f"通告发送失败 {target}: {e}")
                    yield event.plain_result(f"❌ 发给 {target} 失败了喵：{e}")
                    return
                yield event.plain_result(f"📢 通告已经发给 {target} 啦喵～ 🐾")
            return

        # 发送到所有群
        try:
            groups = await bot.call_action("get_group_list")
        except Exception as e:
            logger.warning(f"获取群列表失败: {e}")
            yield event.plain_result("❌ 拿不到群列表喵… (；・∀・)")
            return
        if not isinstance(groups, list):
            groups = []
        if not groups:
            yield event.plain_result("喵…机器人现在一个群都没在。")
            return

        ok = 0
        failed: list[str] = []
        for g in groups:
            gid = g.get("group_id") or g.get("group")
            if not gid:
                continue
            try:
                await bot.call_action("send_group_msg", group_id=gid, message=content)
                ok += 1
                await asyncio.sleep(0.2)  # 限速，避免被风控
            except Exception as e:
                failed.append(str(gid))
                logger.warning(f"通告发送失败 {gid}: {e}")

        msg = f"📢 通告已经发到 {ok} 个群啦喵～ 🐾"
        if failed:
            msg += f"\n⚠️ 有 {len(failed)} 个群没发出去喵：{'、'.join(failed[:10])}"
        yield event.plain_result(msg)

    # ---------- 用户与参赛ID ----------

    async def _is_super_admin(self, event) -> bool:
        """是否超级管理员。"""
        admin = str(self.config.get("super_admin", "") or "").strip()
        if not admin:
            return False
        return await self._identity_qq(event) == admin

    async def _check_enabled(self, event) -> str | None:
        """群被禁用时返回提示文案。"""
        group_id = event.get_group_id()
        if group_id and self.db_ready and self.db:
            if await self._is_group_banned(group_id, self._official_appid(event)):
                return "🚫 本群已经被管理员禁用插件功能了喵。"
        return None

    async def _is_group_banned(self, group_id: str, appid: str | None) -> bool:
        if await self.db.get_group_ban(group_id):
            return True
        linked = await self.db.get_official_group_qq(appid, group_id) if appid else None
        return bool(linked and await self.db.get_group_ban(linked))

    async def _get_group_home(self, group_id: str, appid: str | None) -> str | None:
        home = await self.db.get_group_home(group_id)
        if home or not appid:
            return home
        linked = await self.db.get_official_group_qq(appid, group_id)
        return await self.db.get_group_home(linked) if linked else None

    async def _group_check(self, event) -> str | None:
        """组合检查：数据库就绪 + 群未被禁用。"""
        err = self._check_db()
        if err:
            return err
        return await self._check_enabled(event)

    async def _require_home(self, event, *, main_only=False) -> tuple[str | None, str | None]:
        """检查战队与明确设置的群属性；缺项返回可操作的开通流程。

        战队解析只有这一条路径：**必须本群已绑定**，没有配置兜底（v1.13.0 起
        原先"未绑定就吃配置 home_team"的宽松路径已删除，以免未绑定的群把战报
        统计挂到别的战队上）。
        """
        err = await self._group_check(event)
        if err:
            return err, None
        group_id = event.get_group_id()
        if not group_id:
            return _NEED_GROUP, None
        home, role = await self._get_group_settings(group_id, self._official_appid(event))
        if main_only and role != help_guide.MAIN_GROUP:
            return "MC 指令只能在战队主群使用喵。", None
        if not home or role is None:
            return help_guide.render_setup_guide(home, role), None
        return None, home

    async def _get_group_settings(self, group_id: str, appid: str | None = None) -> tuple[str | None, str | None]:
        """明确配置与默认用途分开读取，默认友谊群不等于已经完成开通。"""
        home, role = await asyncio.gather(
            self.db.get_group_home(group_id), self.db.get_group_chat_type_setting(group_id),
        )
        if not home and appid:
            linked = await self.db.get_official_group_qq(appid, group_id)
            if linked:
                home, linked_role = await self._get_group_settings(linked)
                role = role or linked_role
        return home, role

    @filter.command("我的ID", alias=_letter_aliases("我的"))
    async def auth(self, event: AstrMessageEvent):
        """查看/确认自己的用户身份"""
        err, home = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        qq = await self._identity_qq(event)
        user = await self.db.get_user_by_qq(home, qq) if qq else None
        if not user:
            yield event.plain_result(_NEED_BIND)
            return
        players = await self.db.get_user_players(home, user["id"])
        yield event.plain_result(
            f"👤 你的身份喵：{user['name']}（{home}）\n"
            f"📌 已绑参赛ID：{'、'.join(players) if players else '（无）'}"
        )

    @filter.command("查ID", alias=_letter_aliases("查"))
    async def search_id(self, event: AstrMessageEvent, keyword: str = ""):
        """模糊查询本战队参赛ID"""
        err, home = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        try:
            keyword = single_name(_strip_command(event.get_message_str(), ("查ID", "/查ID")) or keyword)
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        status = await self.db.get_pool_status(home, keyword or None, 20)
        if not status:
            yield event.plain_result(f"喵…战队 {home} 里没有匹配的参赛ID呢。")
            return
        lines = [f"🔍 战队 {home} 参赛ID喵："]
        for s in status:
            if s["user_name"] and not s["qq_id"]:
                # 已绑定角色但角色尚未被任何人认领
                mark = f"（已绑 {s['user_name']}，可认领）"
            elif s["user_name"]:
                mark = f"（已绑 {s['user_name']}）"
            else:
                mark = "（未绑定）"
            lines.append(f"{s['player']} {mark}")
        yield event.plain_result("\n".join(lines))

    @filter.command("绑定ID", alias=_letter_aliases("绑定"))
    async def bind_id(self, event: AstrMessageEvent):
        """批量将参赛ID绑定到自己的用户（或认领已有用户）"""
        err, home = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        raw = event.get_message_str()
        payload = _strip_command(raw, ("绑定ID", "/绑定ID"))
        try:
            names = await self._parse_player_ids(home, payload)
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        if not names:
            yield event.plain_result("用法喵：绑定ID <参赛ID> [参赛ID ...]")
            return

        qq = await self._identity_qq(event)
        if not qq:
            yield event.plain_result("请先 /等车ID 角色名，并用原 QQ 确认关联喵。")
            return
        my_user = await self.db.get_user_by_qq(home, qq)
        lines: list[str] = []
        for p in names:
            msg, my_user = await self._bind_one_id(home, p, qq, my_user)
            lines.append(msg)
        yield event.plain_result("\n".join(lines))

    @filter.command("解绑ID", alias=_letter_aliases("解绑"))
    async def unbind_id(self, event: AstrMessageEvent):
        """批量解除参赛ID绑定：自己的或管理/群主操作"""
        err, home = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        raw = event.get_message_str()
        payload = _strip_command(raw, ("解绑ID", "/解绑ID"))
        try:
            names = await self._parse_player_ids(home, payload)
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        if not names:
            yield event.plain_result("用法喵：解绑ID <参赛ID> [参赛ID ...]")
            return

        qq = await self._identity_qq(event)
        my_user = await self.db.get_user_by_qq(home, qq) if qq else None
        is_manager = await self._is_manager(event)
        lines: list[str] = []
        for p in names:
            binding = await self.db.get_player_binding(home, p)
            if not binding or not binding.get("user_id"):
                lines.append(f"⚠️ 参赛ID「{p}」本来就没绑角色喵，不用解。")
                continue
            if (my_user and binding["user_id"] == my_user["id"]) or is_manager:
                changed = await self.db.unbind_player(home, p, None if is_manager else my_user["id"])
                if not changed:
                    lines.append(f"⚠️ 参赛ID「{p}」的绑定已变化喵，请重新查询。")
                    continue
                lines.append(f"✅ 参赛ID「{p}」解绑好啦喵～")
            else:
                lines.append(
                    f"❌ 参赛ID「{p}」属于角色「{binding['user_name']}」，你没有解绑权限喵。"
                )
        yield event.plain_result("\n".join(lines))

    async def _bind_one_id(self, home, player, qq, my_user):
        """绑定单个参赛ID到用户。返回 (提示文案, 生效的 my_user)。"""
        status, user = await self.db.bind_player_to_self(home, player, qq)
        if status == "not_found":
            return f"❌ 战队 {home} 的参赛记录里没有「{player}」这个参赛ID喵。", my_user
        if status in ("bound_else", "claimed_else"):
            return f"❌ 参赛ID「{player}」或同名角色已被其他角色绑定或认领喵，请超管、战队管理员或群管理/群主处理。", my_user
        return f"✅ 参赛ID「{player}」绑到你的角色「{user['name']}」上啦喵～ (=^･ω･^=)", user

    async def _parse_player_ids(self, home: str, payload: str) -> list[str]:
        args = parse_command_args(payload, split_commas=True)
        # 兼容数据库中已有的裸空格 ID；明确引用/逗号列表时按列表解释。
        if len(args) > 1 and not any(a.quoted for a in args) and not any(c in payload for c in ",，、"):
            whole = _clean_player_name(payload.strip())[0]
            if await self.db.get_player_binding(home, whole) is not None:
                return [whole]
        names = list(dict.fromkeys(_clean_player_name(a.value)[0] for a in args))
        if any(not name for name in names):
            raise ValueError("参赛ID不能为空喵。")
        return names

    @filter.command("管理ID", alias=_letter_aliases("管理"))
    async def admin_id(self, event: AstrMessageEvent):
        """管理/群主：查看/批量绑定本战队参赛ID（逗号分隔）"""
        err, home = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        if not await self._is_manager(event):
            yield event.plain_result("❌ 管理参赛ID需要超管、战队管理员或群管理/群主权限喵。")
            return

        raw = event.get_message_str()
        payload = _strip_command(raw, ("管理ID", "/管理ID")).strip()
        if not payload:
            status = await self.db.get_pool_status(home, None, 50)
            if not status:
                yield event.plain_result(f"喵…战队 {home} 还没有参赛ID呢。")
                return
            lines = [f"📋 战队 {home} 参赛ID列表喵～"]
            for s in status:
                mark = f"→ {s['user_name']}" if s["user_name"] else "（未绑定）"
                lines.append(f"{s['player']} {mark}")
            lines.append("绑定：/管理ID <参赛ID[,参赛ID...]> <用户名>")
            yield event.plain_result("\n".join(lines))
            return

        try:
            players, username = parse_managed_ids(payload)
            players = [_clean_player_name(p)[0] for p in players]
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return

        uid = None
        lines = []
        for p in players:
            if await self.db.get_player_binding(home, p) is None:
                lines.append(f"❌ 战队 {home} 的参赛记录里没有「{p}」这个参赛ID喵。")
                continue
            if uid is None:
                uid = await self.db.find_or_create_user(home, username)
            await self.db.bind_player_to_user(home, p, uid)
            lines.append(f"✅ 参赛ID「{p}」绑到用户「{username}」上啦喵～")
        yield event.plain_result("\n".join(lines))

    @filter.command("绑定MC", alias=_letter_aliases("绑定", "MC"))
    async def bind_mc(self, event: AstrMessageEvent):
        """绑定或切换本人的全局 MC ID，仅主群可用。"""
        async for result in self._mc_command(event, "绑定MC"):
            yield result

    @filter.command("解绑MC", alias=_letter_aliases("解绑", "MC"))
    async def unbind_mc(self, event: AstrMessageEvent):
        """直接解除本人当前的全局 MC ID 绑定，无需填写名字。"""
        async for result in self._mc_command(event, "解绑MC"):
            yield result

    @filter.command("我的MC", alias=_letter_aliases("我的", "MC"))
    async def my_mc(self, event: AstrMessageEvent):
        """查看本人已绑定的 MC 账号。"""
        async for result in self._mc_command(event, "我的MC"):
            yield result

    @filter.command("MC", alias=_letter_aliases("", "MC"))
    async def query_mc(self, event: AstrMessageEvent):
        """查询任意 MC ID 的竞技战绩与本月 D.P 走势。"""
        async for result in self._mc_command(event, "MC"):
            yield result

    async def _mc_command(self, event, command):
        try:
            if not self._command_allowed(event, command):
                location = self._mc_whitelist_location(event)
                if location:
                    yield event.plain_result(
                        f"当前连接未开放 /{command}。请管理员在战报插件「{location} → 允许的指令」"
                        f"勾选「{command}」并保存喵。")
                return
            err, _ = await self._require_home(event, main_only=True)
            if err:
                yield event.plain_result(err)
                return
            platform = getattr(event, "get_platform_name", lambda: "aiocqhttp")()
            payload = _strip_command(event.get_message_str(), (command, "/" + command))
            if command == "MC" and not payload:
                yield event.plain_result("用 /MC 名字 查询指定账号，用 /我的MC 查看自己绑定的账号喵。")
                return
            if command != "MC":
                owner = await self._identity_qq(event)
                if not owner:
                    yield event.plain_result("请先关联原 QQ，再管理自己的 MC ID 喵。")
                    return
                if platform not in QUEUE_PLATFORMS and platform != "aiocqhttp":
                    owner = f"{platform}:{owner}"
            if command == "我的MC" or (command == "解绑MC" and not payload):
                if payload and payload != "1":
                    yield event.plain_result("用 /我的MC 查看当前绑定的账号，切换账号请发 /绑定MC 名字 喵。")
                    return
                names = await self.db.get_mc_ids(owner)
                if not names:
                    message = ("你还没有绑定 MC ID 喵。" if command == "解绑MC"
                               else "你还没有绑定 MC ID，请先发 /绑定MC 名字 喵。")
                    yield event.plain_result(message)
                    return
                name = names[0]
            else:
                try:
                    name = single_name(payload)
                except ValueError as exc:
                    yield event.plain_result(str(exc))
                    return
                if not name or len(name) > 64 or name != name.strip() or not name.isprintable():
                    usage = ("直接发送 /解绑MC 即可解绑当前账号喵。" if command == "解绑MC"
                             else f"请用 /{command} 名字，MC ID 限 1 至 64 个可见字符喵。")
                    yield event.plain_result(usage)
                    return
                if command == "绑定MC":
                    result = await self.db.bind_mc_id(owner, name)
                    if result == MCBindingResult.SWITCHED:
                        message = f"你的 MC ID 已切换为「{name}」"
                    elif result == MCBindingResult.CREATED:
                        message = f"MC「{name}」绑定成功"
                    else:
                        message = f"MC「{name}」已绑定"
                    yield event.plain_result(f"{message}，用 /我的MC 查询喵。")
                    return

            if command == "解绑MC":
                # 即使省略名字，也按刚查到的 ID 删除，避免误删期间新切换的绑定。
                removed = await self.db.unbind_mc_id(owner, name)
                if removed:
                    message = f"已解绑 MC「{name}」喵。"
                elif payload:
                    message = f"你没有绑定 MC「{name}」喵。"
                else:
                    message = "你的 MC 绑定已变化，本次未解绑喵。"
                yield event.plain_result(message)
                return

            connection = getattr(event, "get_platform_id", lambda: "")()
            group = (platform, connection, str(event.get_group_id()))
            if not self._mc.has_report(name):
                yield event.plain_result("正在查询 MC 竞技场，请稍候喵。")
            try:
                report = await self._mc.report(name, group=group)
            except MCError as exc:
                yield event.plain_result(f"MC「{name}」{exc}")
                return
            try:
                path = self.data_dir / "records" / f"mc_{uuid4().hex}.png"
                await asyncio.to_thread(chart.make_mc_image, report, path, show_crest=self._show_chart_crest)
                yield event.chain_result([Image.fromFileSystem(str(path))])
            except Exception:
                logger.exception("MC 战绩图片生成失败，回退文字")
                yield event.plain_result(report.text())
        except MCError as exc:
            yield event.plain_result(str(exc))
        except Exception:
            logger.exception("MC 账号操作失败")
            yield event.plain_result("MC 账号操作失败，请稍后再试喵。")

    @filter.command("我的战绩", alias={"/我的战绩"})
    async def my_record(self, event: AstrMessageEvent):
        """按自己绑定的参赛ID查询战绩"""
        err, home = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        try:
            qq = await self._identity_qq(event)
            user = await self.db.get_user_by_qq(home, qq) if qq else None
            if not user:
                yield event.plain_result(_NEED_BIND)
                return
            players = await self.db.get_user_players(home, user["id"])
            if not players:
                yield event.plain_result(f"喵…用户「{user['name']}」还没绑任何参赛ID呢。")
                return
            _, month = _parse_month_filter(
                _strip_command(event.get_message_str(), ("我的战绩", "/我的战绩")))
            date_from, date_to = month_range(month)
            agg = await self.db.get_players_aggregate(home, players, date_from, date_to)
            visible_players = agg["active_players"]
            details = await self._record_id_details(home, visible_players, date_from, date_to)
        except Exception:
            logger.exception("我的战绩查询失败")
            yield event.plain_result(_ERR_QUERY)
            return
        async for result in self._record_results(
                event, user["name"], home, agg, date_from, date_to, players=players,
                visible_players=visible_players, details=details):
            yield result

    @filter.command("改名", alias={"/改名"})
    async def rename_me(self, event: AstrMessageEvent, name: str = ""):
        """修改自己的用户名称（角色名）"""
        err, home = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        qq = await self._identity_qq(event)
        user = await self.db.get_user_by_qq(home, qq) if qq else None
        if not user:
            yield event.plain_result(_NEED_BIND)
            return
        try:
            name = single_name(_strip_command(event.get_message_str(), ("改名", "/改名")) or name)
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        if not name:
            yield event.plain_result("用法喵：改名 <新名字>")
            return
        if len(name) > 30:
            yield event.plain_result("喵…名字最多 30 字。")
            return
        status = await self.db.rename_user(home, user["id"], name)
        if status == "conflict":
            yield event.plain_result(f"❌ 名字「{name}」被本战队别人先占啦喵。")
            return
        yield event.plain_result(f"✅ 改名成功喵～ 以后就叫「{name}」了（{home}）(=^･ω･^=)")

    # ---------- 追加轮次（/第N轮） ----------

    @filter.custom_filter(RoundCommandFilter)
    async def round_cmd(self, event: AstrMessageEvent):
        """追加轮次：/第N轮 [玩家A [比分] 玩家B]；无追加时随机匹配上一轮胜者"""
        # 自定义过滤器匹配即可唤醒；AstrBot 此时仅设置 is_wake，
        # 不保证设置 @/唤醒前缀专用的 is_at_or_wake_command。
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        disabled = await self._check_enabled(event)
        if disabled:
            yield event.plain_result(disabled)
            return

        text = event.get_message_str().strip()
        m = _ROUND_CMD_RE.match(text)
        if not m:
            return
        round_no = lineup.parse_round_no(m.group(1))
        if round_no is None:
            yield event.plain_result("❌ 请从 /第二轮 开始追加轮次喵。")
            return

        info_lines = [ln.strip() for ln in text[m.end():].splitlines() if ln.strip()]

        async with self._draft_locks[str(group_id)]:
            draft = await self._read_latest_report(event)
            if not draft:
                yield event.plain_result(_NO_REPORT)
                return

            result = lineup.build_next_round(
                draft, round_no, info_lines,
                seed=(self.config.get("pairing_seed") or None),
            )
            if not result.ok:
                yield event.plain_result("❌ " + "\n".join(result.errors))
                return
            await self._send_report_text(event, result.new_text)
        if result.errors:
            await event.send(event.plain_result("⚠️ 有几行对局没看懂喵：\n" + "\n".join(result.errors)))

    # ---------- 记录比分（/记录） ----------

    @filter.custom_filter(AutoRecordCommandFilter, False)
    async def set_auto_record(self, event: AstrMessageEvent):
        """在当前 QQ 群开启或关闭自动记分。"""
        if not self._command_allowed(event, "自动记录"):
            return
        group_id = str(event.get_group_id() or "")
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        action = _auto_record_action(event)
        if action is None:
            return
        if action not in {"on", "off"}:
            yield event.plain_result("用法喵：/自动记录 on 或 /自动记录 off，也可以用 /auto。")
            return
        enabled = action == "on"
        try:
            async with self._draft_locks[group_id]:
                error = await self._group_check(event)
                if error:
                    yield event.plain_result(error)
                    return
                await self.db.set_group_auto_record(group_id, enabled)
                if enabled:
                    self._auto_record_groups.add(group_id)
                else:
                    self._auto_record_groups.discard(group_id)
        except Exception:
            logger.exception("保存自动记分群设置失败")
            yield event.plain_result("❌ 保存自动记分设置失败，请稍后再试喵。")
            return
        yield event.plain_result("✅ 本群自动记分已开启喵。" if enabled else "✅ 本群自动记分已关闭喵。")

    @filter.custom_filter(AutoScoreFilter, False, priority=50)
    async def auto_record_score(self, event: AstrMessageEvent):
        group_id = str(event.get_group_id() or "")
        if group_id not in self._auto_record_groups or not self._command_allowed(event, "自动记录"):
            return
        score = _automatic_score(event)
        if score is None:
            return

        try:
            async with self._draft_locks[group_id]:
                if group_id not in self._auto_record_groups or await self._group_check(event):
                    return
                recent = self._recent_drafts[group_id]
                message_id = str(event.message_obj.message_id or "")
                if message_id and message_id in recent.recorded_messages:
                    return
                draft = await self._read_latest_report(event)
                if not draft or sum(bool(TEAM_RE.match(line)) for line in draft.splitlines()) != 1:
                    return
                report = parse_battle_report(draft).report
                if report is None:
                    return
                teams = (report.team_a, report.team_b)
                sender = callback_field(event.message_obj.raw_message, "sender")
                card = callback_field(sender, "card")
                card = card if isinstance(card, str) else ""
                players = lineup.card_player_matches(card, report)
                if len(players) > 1:
                    return
                if not players:
                    players = await self.db.get_qq_players_for_teams(str(event.get_sender_id()), teams)
                    if not players:
                        players = lineup.card_player_matches(card, report, with_team_tag=False)
                        if len(players) != 1:
                            return
                result = lineup.record_automatic_score(draft, teams, players, score)
                if result is not None:
                    await self._send_report_text(event, result.new_text)
                    if message_id:
                        recent.recorded_messages.append(message_id)
        except Exception:
            logger.exception("自动记分失败")

    @filter.command("记录", alias={"/记录"})
    async def record_cmd(self, event: AstrMessageEvent):
        """记录比分：/记录 玩家名 比分 [对手]；无参数时提示格式"""
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        disabled = await self._check_enabled(event)
        if disabled:
            yield event.plain_result(disabled)
            return

        raw = event.get_message_str()
        payload = _strip_command(raw, ("记录", "/记录"))
        if not payload.strip():
            yield event.plain_result(
                "告诉我要记录什么喵～ 格式是这样：\n"
                "记录 玩家名 比分\n"
                "记录 玩家名 比分 对手\n"
                "比分写 2:0 或者紧凑的 20 都行喵。"
            )
            return

        info_lines = [ln.strip() for ln in payload.splitlines() if ln.strip()]
        async with self._draft_locks[str(group_id)]:
            draft = await self._read_latest_report(event)
            if not draft:
                yield event.plain_result(_NO_REPORT)
                return

            # 逐行处理记录信息（一行失败不影响其余行）
            all_added: list[str] = []
            errors: list[str] = []
            current = draft
            for info in info_lines:
                result = lineup.record_from_info(current, info)
                if result.ok:
                    all_added.extend(result.added_lines)
                    current = result.new_text
                else:
                    errors.extend(result.errors)

            if not all_added:
                yield event.plain_result("❌ 一局都没记上喵… (；・∀・)\n" + "\n".join(errors))
                return
            await self._send_report_text(event, current)
        if errors:
            await event.send(event.plain_result("⚠️ 有几条没记上喵：\n" + "\n".join(errors)))

    # ---------- 提交战报 ----------

    def _send_responses(self, event, responses: list[str]):
        """发送一组回复：≥2 条用合并转发封装，1 条逐条发送。空列表不发送。"""
        if not responses:
            return
        if len(responses) < 2:
            for r in responses:
                yield event.plain_result(r)
            return
        nodes = [
            Node(
                name=event.get_sender_name(),
                uin=event.get_sender_id(),
                content=[Plain(r)],
            )
            for r in responses
        ]
        for start in range(0, len(nodes), 100):
            yield event.chain_result([Nodes(nodes[start:start + 100])])

    @filter.after_message_sent()
    async def _report_reply_finished(self, event: AstrMessageEvent):
        pending = event.get_extra(_REPORT_REPLY_TIMING)
        if pending is not None:
            timing, started_at = pending
            event.set_extra(_REPORT_REPLY_TIMING, None)
            timing.log("框架回复结束", reply_ms=f"{(time.monotonic() - started_at) * 1000:.1f}")

    @filter.custom_filter(SingleReportFilter, False, priority=50)
    async def auto_submit_report(self, event: AstrMessageEvent):
        """战报群中直接粘贴一份战报时自动提交。"""
        if not self._command_allowed(event, "发送"):
            return
        report = _single_report_text(event)
        if report is not None:
            async with aclosing(self._submit_report(event, automatic_report=report)) as responses:
                async for response in responses:
                    yield response

    @filter.command("发送", alias={"/发送", "战报", "/战报"})
    async def submit_report(self, event: AstrMessageEvent):
        """提交战报（可一次粘贴多份，按『战队:』行拆分）"""
        async with aclosing(self._submit_report(event)) as responses:
            async for response in responses:
                yield response

    async def _submit_report(self, event: AstrMessageEvent, *, automatic_report: str | None = None):
        operation = "自动入库" if automatic_report is not None else "发送"
        timing = _ReportTiming(event, operation, enabled=self._debug_enabled)
        async for response in self._prepare_report_submission(event, automatic_report, timing):
            with timing.framework_reply(event):
                yield response

    async def _prepare_report_submission(
        self, event: AstrMessageEvent, automatic_report: str | None, timing: _ReportTiming,
    ):
        automatic = automatic_report is not None
        payload = automatic_report if automatic else _strip_command(event.get_message_str(), _SUBMIT_CMDS)

        def reject(reason: str, detail: str = "", hint: str = ""):
            return event.plain_result(_ReportSubmissionFailure(reason, detail, hint).receipt(payload))

        group_id = event.get_group_id()
        if not group_id:
            yield reject("禁止私聊提交", "请到本战队的战报群使用 /发送。")
            return
        try:
            with timing.measure("group_check"):
                err = await self._group_check(event)
            if not err:
                with timing.measure("group_settings"):
                    home_team, role = await self._get_group_settings(group_id, self._official_appid(event))
        except Exception:
            logger.exception("战报提交读取群设置失败")
            if not automatic:
                yield reject("群设置查询失败", "暂时无法核验本群的提交设置，请稍后重试喵。")
            return
        if err:
            if not automatic:
                reason = "数据库不可用" if self._check_db() else "群功能已禁用"
                yield reject(reason, err)
            return

        if automatic:
            if role != help_guide.REPORT_GROUP:
                return
            event.should_call_llm(True)
        if not home_team or role is None:
            yield reject("群设置未完成", help_guide.render_setup_guide(
                home_team, role, required_type="战报群",
            ))
            return
        if role != help_guide.REPORT_GROUP:
            yield reject(
                "只有战报群可以提交",
                f"本群用途是{role}，请把完整战报发到本战队的战报群喵。",
                "发 /帮助 战报群 可以先查看提交、修改和删除流程。",
            )
            return
        if self.config.get("submit_requires_admin", False):
            try:
                with timing.measure("permission"):
                    can_submit = await self._is_manager(event)
            except Exception:
                logger.exception("战报提交权限查询失败")
                yield reject("权限查询失败", "暂时无法核验提交权限，请稍后重试喵。")
                return
            if not can_submit:
                yield reject("提交权限不足", "当前配置下只有战队管理员、群管理/群主或 AstrBot 管理员能提交战报喵。")
                return

        from_reply = False
        if automatic:
            report_chunks = [payload]
        else:
            has_reply = await self._has_reply(event)
            reply_reports = None
            if has_reply:
                try:
                    with timing.measure("reply_lookup"):
                        reply_reports = await self._extract_reply_reports(event)
                except Exception:
                    logger.exception("战报提交读取引用失败")
            from_reply = bool(reply_reports)
            report_chunks = reply_reports or split_reports(payload)
            if not report_chunks:
                if has_reply:
                    yield reject("引用中未能读取到战报", "请用 /发送 粘贴完整战报重试喵。")
                else:
                    yield reject("缺少战报内容", "请在 /发送 后粘贴战报，或引用包含战报的原消息再发 /发送。")
                return

        successes: list[str] = []
        failures: list[str] = []
        for number, chunk in enumerate(report_chunks, 1):
            try:
                outcome = await self._submit_report_chunk(event, home_team, chunk, timing, from_reply=from_reply)
            except Exception:
                logger.exception("第 %d 份战报处理失败", number)
                outcome = _ReportSubmissionFailure("处理异常", "这份战报处理失败，请稍后重试喵。")
            if isinstance(outcome, _ReportSubmissionFailure):
                failures.append(outcome.receipt(chunk, number))
            else:
                successes.extend(outcome)

        for responses in (successes, failures):
            for response in self._send_responses(event, responses):
                yield response

    async def _submit_report_chunk(
        self, event: AstrMessageEvent, home_team: str, chunk: str, timing: _ReportTiming, *, from_reply: bool,
    ) -> list[str] | _ReportSubmissionFailure:
        with timing.measure("parse"):
            result = _parse_chunk(chunk)
        if result.errors or result.report is None:
            hint = "请用 /发送 粘贴完整战报重试喵。" if from_reply else ""
            return _ReportSubmissionFailure("格式错误", "\n".join(result.errors), hint)

        report = result.report
        raid = report.kind == KIND_RAID
        separator = "踢馆" if raid else "VS"
        overview = f"{report.team_a} {separator} {report.team_b} | {report.match_time}"
        if home_team not in (report.team_a, report.team_b):
            return _ReportSubmissionFailure("战队不匹配", f"未包含本群战队「{home_team}」。\n{overview}")

        # 踢馆可以只有一局或无人守馆。最少对局数仅用于友谊战报。
        if not raid:
            min_duels = max(1, int(self.config.get("min_duels", 3) or 3))
            if len(report.duels) < min_duels:
                return _ReportSubmissionFailure(
                    "对局不足", f"{overview}\n至少需要 {min_duels} 场，当前 {len(report.duels)} 场。",
                )

        with timing.measure("validate"):
            winner = determine_match_winner(report)
        if winner is None:
            if raid:
                unfinished = [
                    f"{d.player_a} {d.score_a}:{d.score_b} {d.player_b}"
                    for d in report.duels if d.score_a == d.score_b and d.score_a > 0
                ]
            else:
                unfinished = [
                    f"第{_int_to_cn(d.round_no)}轮 {d.player_a} 0:0 {d.player_b}"
                    for d in report.duels if d.score_a == 0 and d.score_b == 0
                ]
            detail = overview
            if unfinished:
                detail += "\n待确认的对局：\n" + "\n".join(unfinished)
            return _ReportSubmissionFailure("比赛还没分出胜负", detail, "请填好比分后重新提交喵。")

        report.group_id = event.get_group_id()
        report.submitted_by = event.get_sender_id()
        report.submitted_name = event.get_sender_name()
        report.created_at = int(time.time())

        home_win = home_team == winner
        if raid:
            title = "踢馆战报"
            if home_team == report.team_b:
                home_result = f"🛡️ {home_team} 守馆成功喵！(๑•̀ㅂ•́)و" if home_win else f"💀 {home_team} 被踢破了喵…"
            else:
                home_result = f"⚔️ {home_team} 踢馆成功喵！(๑•̀ㅂ•́)و" if home_win else f"💀 {home_team} 踢馆失败了喵…"
            details = format_raid_results(report, home_team)
        else:
            title = "战报"
            home_result = f"🏆 {home_team} 赢啦喵！(=^･ω･^=)" if home_win else f"💀 {home_team} 输掉了喵…"
            details = format_duel_results(report, home_team)
        summary = f"{overview} | 共 {len(report.duels)} 局\n{home_result}\n{details}"

        try:
            with timing.write():
                match_id = await self.db.insert_report(report, winner, home_team, chunk)
        except DuplicateReportError as exc:
            duplicate = "相同战报已经有了喵。"
            hint = "若需修正，请先删除旧记录，再提交正确的战报喵。"
            if exc.match_id is not None:
                duplicate = f"相同战报已经有了喵（ID {exc.match_id}）。"
                hint = (
                    f"若需修正，原提交人或管理员可在原提交群用 /战报删除 {exc.match_id} 删除旧记录，再重新提交喵。"
                )
            return _ReportSubmissionFailure("重复提交", f"{duplicate}\n{overview}", hint)
        except Exception:
            logger.exception("战报入库失败")
            return _ReportSubmissionFailure("入库失败", overview, "请稍后重试喵。")

        timing.log("入库完成", report_id=match_id)
        responses = [f"✅ {title}记好啦喵～（ID {match_id}）\n{summary}"]
        if result.warnings:
            responses.append("⚠️ 解析时有点小警告喵：\n" + "\n".join(result.warnings))
        return responses

    # ---------- 查询 ----------

    def _ai_persona_prompt(self) -> str:
        """插件内 AI 功能共用的人格；未配置或禁用时不启用 AI。"""
        persona_id = str(self.config.get("ai_persona_id", "") or "").strip()
        if not persona_id or persona_id == "[%None]":
            return ""
        manager = getattr(self.context, "persona_manager", None)
        if not callable(getattr(manager, "get_persona_v3_by_id", None)):
            return ""
        persona = manager.get_persona_v3_by_id(persona_id)
        if persona is None:
            raise ValueError("插件 AI 人格不存在")
        return persona.get("prompt", "")

    async def _ranking_commentary(self, event: AstrMessageEvent, home_team: str, scope: str,
                                  date_from: str, date_to: str, rows: list[dict], panel=None) -> str | None:
        if not rows or not self.config.get("ranking_ai_comment", True):
            return None
        try:
            persona = self._ai_persona_prompt()
        except Exception:
            logger.exception("读取插件 AI 人格失败")
            return None
        if not isinstance(persona, str) or not persona.strip():
            return None

        async def generate():
            # 复用展示函数，不把数据库行中的 QQ、内部 ID 等额外字段传给模型。
            data = {
                "战队": home_team, "范围": scope,
                "统计开始日期": date_from, "统计结束日期": date_to,
                "本次榜单条目数": len(rows),
                "榜单": (stats.format_home_team_vs(home_team, rows) if scope == "队伍对战记录"
                         else stats.build_ranking_cells(rows)),
                "战队战绩面板": panel,
            }
            provider_id = await self.context.get_current_chat_provider_id(umo=event.unified_msg_origin)
            response = await self.context.llm_generate(
                chat_provider_id=provider_id, system_prompt=persona or None, contexts=[],
                prompt="请自由点评以下排行，100字以内，用一段话表达，不加标题、不分段：\n"
                       + json.dumps(data, ensure_ascii=False),
            )
            text = response.completion_text
            if not isinstance(text, str) or not text.strip():
                raise ValueError("排行点评返回空文本")
            text = re.sub(r"^(?:💬\s*)?排行点评(?:[：:]|\s|$)\s*", "", text.strip(), count=1)
            text = " ".join(text.split())
            if not text:
                raise ValueError("排行点评返回空文本")
            if len(text) > 160:
                prefix = text[:159].rstrip()
                end = max(prefix.rfind(mark) for mark in "。！？!?")
                text = prefix[:end + 1] if end >= 60 else prefix + "…"
            return text

        try:
            return await asyncio.wait_for(generate(), timeout=30)
        except TimeoutError:
            logger.warning("排行点评超时")
            return "点评这次没赶上喵，稍后再试。"
        except Exception:
            logger.exception("生成排行点评失败")
            return "点评暂时没生成出来喵。"

    @filter.command("排行", alias={"/排行", "战报排行", "/战报排行"})
    async def ranking(self, event: AstrMessageEvent):
        """排行榜（个人/队伍），默认本月，末尾可加 X月"""
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return

        payload, month = _parse_month_filter(
            _strip_command(event.get_message_str(), _RANK_CMDS)
        )
        tokens = payload.split()
        scope = tokens[0] if tokens else "个人"
        date_from, date_to = month_range(month)
        limit = int(self.config.get("ranking_limit", 10) or 10)

        try:
            panel = None
            if scope in ("队伍", "战队", "队"):
                rows = await self.db.get_home_team_vs_opponents(
                    home_team, date_from, date_to
                )
                result = event.plain_result(stats.format_home_team_vs(home_team, rows))
                comment_scope = "队伍对战记录"
                comment_rows = rows
            else:
                min_games = int(self.config.get("min_games", 1) or 1)
                month_label = f"{month}月" if month else "本月"
                # 战队战绩表只用于单个战队的个人榜。
                if scope in ("全部", "所有"):
                    comment_scope = "全战队个人榜"
                    rows = await self.db.get_player_ranking(
                        home_team, date_from, date_to, min_games, limit, team=None
                    )
                    fallback = stats.format_player_ranking(rows, limit)
                    title = f"个人积分榜（全战队 · 前 {limit}）"
                    caption = f"🏆 全战队个人榜喵～（前 {limit} · {month_label}）"
                    # 全战队 top-N 按配置截断（默认 30 行）
                    max_rows = int(self.config.get("ranking_image_max_rows", 30) or 30)
                else:
                    comment_scope = "本队个人榜"
                    # 默认只统计战队选手，显示全部队员（不设上限，图片不截断）
                    rows = await self.db.get_player_ranking(
                        home_team, date_from, date_to, min_games, None, team=home_team
                    )
                    # 该月已结算过就带上「奖金」列。月份键直接取查出来的区间
                    # （'2026-07-01'[:7] = '2026-07'），保证与上面查的是同一个月。
                    # 「未结算就不加键」这层判断在 attach_bonus 里面。
                    # `/排行 全部` 是跨队榜，结算记录属于单个战队，故不给它加。
                    stats.attach_bonus(
                        rows, await self.db.get_settlement(home_team, date_from[:7])
                    )
                    note = f"\n（战队 {home_team}，一共 {len(rows)} 个人喵）" if home_team else ""
                    fallback = stats.format_player_ranking(rows, None) + note
                    title = f"个人积分榜（{home_team} · 共 {len(rows)} 人 · {month_label}）"
                    caption = f"🏆 {home_team} 个人榜喵～（{month_label}）"
                    max_rows = None  # 全部队员，不截断
                    # 战队战绩与队员榜共用查询日期。
                    rec = await self.db.get_home_team_record(home_team, date_from, date_to)
                    panel = stats.build_team_panel(rec)
                comment_rows = rows
                result = event.plain_result(fallback)
                if rows and self.config.get("ranking_image", True):
                    # 图片表格展示，生成失败回退文字表格
                    try:
                        cells = stats.build_ranking_cells(rows)
                        aligns = stats.rank_aligns(len(cells[0]))
                        out = self.data_dir / "rankings" / f"rank_{uuid4().hex}.png"
                        path = await asyncio.to_thread(
                            chart.make_ranking_image, cells, aligns, title, out, max_rows, panel,
                            show_crest=self._show_chart_crest,
                        )
                        result = event.chain_result([
                            Plain(f"{caption}："),
                            Image.fromFileSystem(str(path)),
                        ])
                        if max_rows is not None:
                            comment_rows = rows[:max(int(max_rows), 1)]
                    except Exception:
                        logger.exception("排行图片生成失败，回退文字表格")
        except Exception:
            logger.exception("排行查询失败")
            yield event.plain_result(_ERR_QUERY)
            return

        yield result
        commentary = await self._ranking_commentary(
            event, home_team, comment_scope, date_from, date_to, comment_rows, panel)
        if commentary:
            yield event.plain_result(commentary)

    async def _publish_settlement_notice(
        self, event: AstrMessageEvent, home_team: str, settlements: list[tuple[str, list[dict]]]
    ) -> None:
        """结算提交后发布本群公告；调用失败交给独立通知分支处理，不重试。"""
        bot = getattr(event, "bot", None)
        platform = getattr(event, "get_platform_name", None)
        if bot is None or (callable(platform) and platform() != "aiocqhttp"):
            raise ValueError("当前平台不支持 QQ 群公告")
        params = dict(group_id=int(event.get_group_id()),
                      content=stats.format_settlement_notice(home_team, settlements),
                      pinned=0, is_show_edit_card=0, tip_window_type=0, confirm_required=1)
        get_self_id = getattr(event, "get_self_id", None)
        if callable(get_self_id):
            params["self_id"] = int(get_self_id())
        result = await asyncio.wait_for(bot.call_action("_send_group_notice", **params), timeout=20)
        if isinstance(result, dict) and (result.get("status") == "failed"
                                        or result.get("retcode") not in (None, 0)):
            raise RuntimeError("平台返回群公告发布失败")

    @filter.command("结算", alias={"/结算"})
    async def settle(self, event: AstrMessageEvent):
        """管理人员按月批量结算并发布汇总群公告；其他成员只读查询。"""
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        is_admin = await self._is_manager(event)
        try:
            months, reward_ranks = _parse_settle_args(
                _strip_command(event.get_message_str(), _SETTLE_CMDS))
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        if not 1 <= reward_ranks <= stats.MAX_REWARD_RANKS:
            yield event.plain_result(f"❌ 名次数要在 1~{stats.MAX_REWARD_RANKS} 之间喵。")
            return

        # 共用原来的上个月缺省/跨年规则，去重后按实际年月排列。
        periods = sorted({settle_month_range(month) for month in months}, key=lambda p: p[2])
        if not is_admin:
            try:
                receipts = []
                for _, _, key in periods:
                    year, mon = int(key[:4]), int(key[5:7])
                    entries = await self.db.get_settlement_entries(home_team, key)
                    receipts.append(stats.format_settlement_view(home_team, year, mon, entries)
                                    if entries else f"📋 {home_team} {year}年{mon}月：这个月还没结算呢喵。\n请联系本队管理员结算喵。")
                yield event.plain_result("\n\n".join(receipts))
            except Exception:
                logger.exception("结算查询失败")
                yield event.plain_result(_ERR_QUERY)
            return

        # 所有月份都通过校验后才读榜/写库，防止有效月份先被部分结算。
        for _, date_to, key in periods:
            if date_to >= datetime.now().date().isoformat():
                yield event.plain_result(f"❌ {int(key[5:7])} 月还没过完喵，结算不了。")
                return
        try:
            settlements, receipts, changed_names = [], [], []
            min_games = int(self.config.get("min_games", 1) or 1)
            for date_from, date_to, key in periods:
                year, mon = int(key[:4]), int(key[5:7])
                rows = await self.db.get_player_ranking(
                    home_team, date_from, date_to, min_games, None, team=home_team)
                if not rows:
                    receipts.append(f"📋 {year}年{mon}月没有能结算的战绩喵，已跳过。")
                    continue
                ranks = stats.ranks_for(rows)
                entries = [dict(rank_no=ranks[i], player=row["player"],
                                total_points=row.get("total_points") or 0,
                                bonus=stats.rank_bonus(ranks[i], row.get("total_points") or 0))
                           for i, row in enumerate(rows[:reward_ranks])]
                old_entries = await self.db.get_settlement_entries(home_team, key)
                receipt = stats.format_settlement(home_team, year, mon, entries, reward_ranks)
                if stats.settlement_awards_changed(old_entries, entries):
                    changed_names.extend(e["player"] for e in entries)
                else:
                    receipt += stats.format_settlement_repeat()
                receipts.append(receipt)
                settlements.append((key, entries))
            if not settlements:
                yield event.plain_result("\n\n".join(receipts))
                return
            await self.db.set_settlements(home_team, settlements)
        except Exception:
            logger.exception("结算失败")
            yield event.plain_result("❌ 结算出错了喵…稍后再试一次嘛 (；・∀・)")
            return

        # 群公告发布与 @ 查询独立于数据库事务，失败不能谎报结算失败。
        try:
            await self._publish_settlement_notice(event, home_team, settlements)
            notice_result = "📢 本次奖励已发布群公告，请获奖成员领取喵～"
        except asyncio.TimeoutError:
            logger.warning("结算已保存，群公告发布超时，结果未确认")
            notice_result = "⚠️ 结算已保存，群公告发布结果未确认喵，请查看群公告。"
        except Exception:
            logger.exception("结算已保存，群公告发布失败")
            notice_result = "⚠️ 结算已保存，群公告发布失败喵，请检查机器人群管理权限并手动提醒领取。"
        chain = [Plain("\n\n".join(receipts) + "\n\n" + notice_result)]
        names = list(dict.fromkeys(changed_names))
        if names:
            try:
                qq_of = await self.db.get_qq_ids_by_names(home_team, names)
            except Exception:
                logger.exception("结算领奖提醒获取 QQ 失败")
                qq_of = {}
            chain.append(Plain("\n\n"))
            period_text = "、".join(f"{int(key[:4])}年{int(key[5:7])}月" for key, _ in settlements)
            for kind, value in stats.settlement_announcement(names, period_text):
                chain.append(At(qq=qq_of[value]) if kind == "at" and qq_of.get(value)
                             else Plain(f"@{value}" if kind == "at" else value))
        yield event.chain_result(chain)

    @filter.command("重置结算", alias={"/重置结算"})
    async def reset_settle(self, event: AstrMessageEvent):
        """把指定月份恢复成**未结算**（删掉该月的结算记录）。管理/群主专用。

        `month` 缺省 = 上个月，与 `/结算` 一致。删完不补数据，于是 `/排行` 回到
        14 列、`/结算` 又能被当成「该月第一次结算」重新发公告。
        """
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        if not await self._is_manager(event):
            yield event.plain_result("❌ 重置结算需要超管、战队管理员或群管理/群主权限喵。")
            return

        # 复用 `/结算` 的参数解析（月份在中/在末尾都认）。名次数对重置没有意义，
        # 解析出来直接丢掉 —— `/重置结算 7月 12` 与 `/重置结算 7月` 等价。
        try:
            months, _ = _parse_settle_args(
                _strip_command(event.get_message_str(), _RESET_SETTLE_CMDS)
            )
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        if len(months) != 1:
            yield event.plain_result("❌ 重置结算每次只指定一个月份喵。")
            return
        _, _, key = settle_month_range(months[0])
        year, mon = int(key[:4]), int(key[5:7])

        try:
            removed = await self.db.clear_settlement(home_team, key)
            if not removed:
                yield event.plain_result(
                    f"📋 {home_team} {year}年{mon}月：这个月本来就没结算过喵，不用重置。"
                )
                return
            yield event.plain_result(
                f"♻️ {home_team} {year}年{mon}月 的结算重置好啦喵～ "
                f"\n重新结算：/结算 {mon}月"
            )
        except Exception:
            logger.exception("重置结算失败")
            yield event.plain_result("❌ 重置出错了喵…稍后再试一次嘛 (；・∀・)")

    async def _record_id_details(self, home_team, players, date_from, date_to):
        """两个战绩入口共用有场次 ID 的明细，单个 ID 不重复查询。"""
        details = []
        if len(players) > 1:
            for player in players:
                rec = await self.db.get_player_record(home_team, player, date_from, date_to)
                details.append((player, stats.build_record_metrics(rec)))
        return details

    async def _record_results(self, event, display, home_team, agg, date_from, date_to,
                              *, players=None, visible_players=None, details=None, team=False):
        """战绩统计与同范围趋势同图展示，使用标准响应链，不接管发送阶段。"""
        metrics = stats.build_record_metrics(agg, team=team)
        shown_players = players if visible_players is None else visible_players
        period = f"{date_from} 至 {date_to}"
        trend_note = None
        points = []
        try:
            if team:
                raw = await self.db.get_team_trend(home_team, home_team, date_from, date_to)
            elif players is not None:
                raw = await self.db.get_players_trend(home_team, players, date_from, date_to)
            else:
                raw = await self.db.get_player_trend(
                    home_team, display, date_from, date_to, side_team=home_team)
            points = stats.compute_trend_points(raw)
        except Exception:
            logger.exception("战绩趋势查询失败")
            trend_note = "趋势暂时不可用"
        try:
            out = self.data_dir / "records" / f"record_{uuid4().hex}.png"
            paths = await asyncio.to_thread(
                chart.make_record_images, display, home_team, period, metrics, points, out,
                team=team, players=shown_players, details=details, trend_note=trend_note,
                show_crest=self._show_chart_crest)
        except Exception:
            logger.exception("战绩图片生成失败，回退文字")
            lines = [f"📊 {display}（{home_team}）战绩喵～", period]
            if shown_players:
                lines += ["参赛 ID："] + list(shown_players)
            lines += [f"{label}：{value}" for label, value in metrics]
            lines += [trend_note or ("友谊累计胜率：" if points else "本期暂无友谊胜负记录")]
            for point in points:
                date = point["date"]
                if "period_start" in point:
                    date = f"{point['period_start']} 至 {date}"
                lines.append(f"{date}  {point['win_rate']:g}%")
            for name, data in details or []:
                lines += [f"参赛 ID：{name}"] + [f"{label}：{value}" for label, value in data]
            yield event.plain_result("\n".join(lines))
            return
        for path in paths:
            yield event.chain_result([Image.fromFileSystem(str(path))])

    @filter.command("战绩", alias={"/战绩", "战报战绩", "/战报战绩"})
    async def record(self, event: AstrMessageEvent):
        """个人战绩，默认本月，末尾可加 X月"""
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        payload, month = _parse_month_filter(
            _strip_command(event.get_message_str(), _RECORD_CMDS)
        )
        try:
            name = single_name(payload)
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        date_from, date_to = month_range(month)
        players = None
        visible_players = None
        details = []
        display = name or home_team
        try:
            if not name:
                agg = await self.db.get_home_team_record(home_team, date_from, date_to)
            else:
                role = await self.db.resolve_role(home_team, name)
                if role:
                    players = role["players"]
                    display = role["user_name"]
                    agg = await self.db.get_players_aggregate(home_team, players, date_from, date_to)
                    visible_players = agg["active_players"]
                    details = await self._record_id_details(home_team, visible_players, date_from, date_to)
                else:
                    agg = await self.db.get_player_record(home_team, name, date_from, date_to)
        except Exception:
            logger.exception("战绩查询失败")
            yield event.plain_result(_ERR_QUERY)
            return
        async for result in self._record_results(
                event, display, home_team, agg, date_from, date_to, players=players,
                visible_players=visible_players, details=details, team=not name):
            yield result

    @filter.command("踢馆", alias={"/踢馆", "战报踢馆", "/战报踢馆"})
    async def raid(self, event: AstrMessageEvent):
        """踢馆成绩（无玩家名=本战队），默认本月，末尾可加 X月"""
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        payload, month = _parse_month_filter(
            _strip_command(event.get_message_str(), _RAID_CMDS)
        )
        try:
            name = single_name(payload)
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        date_from, date_to = month_range(month)
        suffix = f"{month}月" if month else "本月"
        try:
            if not name:
                agg = await self.db.get_raid_team_stats(home_team, date_from, date_to)
                yield event.plain_result(
                    stats.format_raid_record(f"{home_team}（{suffix}）", agg)
                )
                return
            # 绑定角色 → 合并其全部参赛ID按同一套规则重算；否则按单个参赛ID查
            role = await self.db.resolve_role(home_team, name)
            players = role["players"] if role else [name]
            agg = await self.db.get_raid_stats_for_players(
                home_team, players, date_from, date_to
            )
            who = role["user_name"] if role else name
            yield event.plain_result(stats.format_raid_record(f"{who}（{suffix}）", agg))
        except Exception:
            logger.exception("踢馆查询失败")
            yield event.plain_result(_ERR_QUERY)

    @filter.command("趋势", alias={"/趋势", "战报趋势", "/战报趋势"})
    async def trend(self, event: AstrMessageEvent):
        """胜率走势图，默认本月，末尾可加 X月 或 [最近N天]"""
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        payload = _strip_command(event.get_message_str(), _TREND_CMDS)
        try:
            # 趋势与导出共用引号/月份/最近N天解析；兼容旧的末尾裸数字天数。
            args = parse_export_payload(payload, allow_kind=False, allow_status=False)
            tokens = parse_command_args(payload)
            if len(tokens) >= 2 and not tokens[-1].quoted and tokens[-1].value.isdigit():
                args = parse_export_payload(payload[:tokens[-1].start], allow_kind=False, allow_status=False)
                args["days"] = int(tokens[-1].value)
            name = args["player"] or home_team
            month = args["month"]
            if month is not None:
                date_from, date_to = month_range(month)
                title_suffix = f"{month}月"
            elif args["days"]:
                date_from, date_to = self._date_from(args["days"]), None
                title_suffix = f"最近 {args['days']} 天"
            else:
                date_from, date_to = month_range(None)
                title_suffix = "本月"
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return

        try:
            role = await self.db.resolve_role(home_team, name)
            if role:
                # 绑定角色：聚合该角色全部参赛ID走势，展示角色名
                display = role["user_name"]
                pts = await self.db.get_players_trend(
                    home_team, role["players"], date_from, date_to
                )
            else:
                display = name
                pts = await self.db.get_player_trend(home_team, name, date_from, date_to, side_team=home_team)
            if not pts:
                pts = await self.db.get_team_trend(home_team, name, date_from, date_to)
            points = stats.compute_trend_points(pts)
            if not points:
                yield event.plain_result(f"喵…没找到「{name}」{title_suffix}的友谊胜负记录呢。")
                return
            out = self.data_dir / "trends" / f"trend_{uuid4().hex}.png"
            path = await asyncio.to_thread(
                chart.make_trend_chart, points,
                f"{display} 胜率走势（{title_suffix}）",
                out,
                int(self.config.get("trend_chart_width", 960) or 960),
                int(self.config.get("trend_chart_height", 480) or 480),
                show_crest=self._show_chart_crest,
            )
            yield event.chain_result([
                Plain(f"📈 {display} 的胜率走势喵～"),
                Image.fromFileSystem(str(path)),
            ])
        except Exception:
            logger.exception("趋势图生成失败")
            yield event.plain_result("❌ 走势图生成失败了喵…稍后再试一次嘛 (；・∀・)")

    @filter.command("导出", alias={"/导出", "战报导出", "/战报导出"})
    async def export(self, event: AstrMessageEvent):
        """导出战报：可指定踢馆/玩家/胜场负场/时间，合并转发或 csv/json 文件"""
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        group_id = event.get_group_id()
        try:
            args = parse_export_payload(
                _strip_command(event.get_message_str(), _EXPORT_CMDS)
            )
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        fmt = args["fmt"]
        outcome = args["outcome"]
        kind = args["kind"] or KIND_FRIENDLY
        sent = args["sent"]

        # 时间三态：月份 优先 → 最近N天 → 默认本月
        if args["month"]:
            date_from, date_to = month_range(args["month"])
            period_label = f"{args['month']}月"
        elif args["days"]:
            date_from, date_to = self._date_from(args["days"]), None
            period_label = f"最近 {args['days']} 天"
        else:
            date_from, date_to = month_range(None)
            period_label = "本月"

        # 指定玩家 → 参赛ID集合（绑定角色聚合/直接按参赛ID）
        players = None
        player_label = ""
        member_team = None  # 已绑定本战队成员时，限制其在本战队一侧出场（跨队同名排除）
        if args["player"]:
            role = await self.db.resolve_role(home_team, args["player"])
            if role:
                players = role["players"]
                player_label = role["user_name"]
                member_team = home_team
            else:
                players = [args["player"]]
                player_label = args["player"]
        kind_label = "踢馆" if kind == KIND_RAID else "友谊"
        filter_label = " · ".join(x for x in (kind_label, outcome, player_label, period_label) if x)

        # ---------- 文件导出（csv/json） ----------
        if fmt:
            try:
                rows = await self.db.get_export_rows(home_team, date_from, date_to)
            except Exception:
                logger.exception("导出查询失败")
                yield event.plain_result(_ERR_EXPORT)
                return
            if sent is not None or kind is not None or players is not None or outcome != "全部":
                # 以比赛级聚合过滤出命中 match_id，再裁剪对局行
                try:
                    reports = await self.db.get_reports_for_export(home_team, date_from, date_to)
                except Exception:
                    logger.exception("导出查询失败")
                    yield event.plain_result(_ERR_EXPORT)
                    return
                reports = lineup.filter_report_outcome(reports, outcome, players, member_team, kind=kind, sent=sent)
                # 两次读取之间可能有人标记状态；文件分组沿用本次筛选的同一份状态。
                states = {r["match_id"]: bool(r.get("export_sent", False)) for r in reports}
                rows = [{**r, "export_sent": states[r["match_id"]]}
                        for r in rows if r["match_id"] in states]
            if not rows:
                msg = (
                    f"喵…{player_label} 没有符合条件的战报呢。"
                    if player_label
                    else "喵…没有符合这个条件的战报呢。"
                )
                yield event.plain_result(msg)
                return

            for status, status_rows in lineup.split_export_status(rows):
                status_label = "已发送" if status else "未发送"
                if fmt == "csv":
                    buffer = io.StringIO()
                    writer = csv.writer(buffer)
                    writer.writerow([
                        "战报ID", "群号", "战报类型", "队伍A", "队伍B", "日期", "规则", "地点",
                        "轮次", "玩家A", "比分A", "玩家B", "比分B", "胜者",
                        "玩家A替补", "玩家B替补", "防守方馆主", "发送状态",
                    ])
                    for r in status_rows:
                        writer.writerow([
                            r["match_id"], r["group_id"],
                            # 战报类型：踢馆报的 A 侧恒为踢馆方（见 REQUIREMENTS §5-M13）
                            "踢馆" if r.get("kind") == KIND_RAID else "友谊",
                            r["team_a"], r["team_b"], r["match_time"],
                            r["rule"], r["location"], r["round_no"], r["player_a"], r["score_a"],
                            r["player_b"], r["score_b"], r["result"],
                            "是" if r["a_sub"] else "", "是" if r["b_sub"] else "",
                            "是" if r.get("owner") else "",
                            status_label,
                        ])
                    content = buffer.getvalue()
                    encoding = "utf-8-sig"
                else:
                    content = json.dumps(status_rows, ensure_ascii=False, indent=2, default=str)
                    encoding = "utf-8"

                out = self.data_dir / "exports" / f"battle_report_{group_id}_{status_label}_{uuid4().hex}.{fmt}"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(content, encoding=encoding)
                yield event.chain_result([
                    Plain(f"📦 {status_label}战报数据喵～"),
                    File(name=out.name, file=str(out)),
                ])
            return

        # ---------- 合并转发导出（全部/胜场/负场） ----------
        try:
            reports = await self.db.get_reports_for_export(home_team, date_from, date_to)
        except Exception:
            logger.exception("导出查询失败")
            yield event.plain_result(_ERR_EXPORT)
            return
        reports = lineup.filter_report_outcome(reports, outcome, players, member_team, kind=kind, sent=sent)
        if not reports:
            msg = (
                f"喵…{player_label} 没有符合条件的战报呢。"
                if player_label
                else "喵…没有符合这个条件的战报呢。"
            )
            yield event.plain_result(msg)
            return

        # 每个转发包只含一种发送状态；节点正文仍是可复制的完整战报。
        batch = 0
        counts = []
        for status, status_reports in lineup.split_export_status(reports):
            status_label = "已发送" if status else "未发送"
            counts.append(f"{status_label} {len(status_reports)} 份")
            nodes = [
                Node(
                    name=f"{r['submitted_name'] or '战队战报'} · {status_label} · ID {r['match_id']}",
                    uin=r["submitted_by"] or "10001",
                    content=[Plain(lineup.report_to_text(r))],
                )
                for r in status_reports
            ]
            for i in range(0, len(nodes), 100):
                yield event.chain_result([Nodes(nodes[i:i + 100])])
                batch += 1
        yield event.plain_result(
            f"📤 导出好啦喵～ 一共 {len(reports)} 份战报（{filter_label}），"
            f"{'，'.join(counts)}，分 {batch} 条转发打包好了 🐾"
        )

    @filter.command("标记已发送", alias={"/标记已发送"})
    async def mark_export_sent(self, event: AstrMessageEvent):
        async for result in self._mark_export_status(event, True):
            yield result

    @filter.command("标记未发送", alias={"/标记未发送"})
    async def mark_export_unsent(self, event: AstrMessageEvent):
        async for result in self._mark_export_status(event, False):
            yield result

    async def _mark_export_status(self, event: AstrMessageEvent, sent: bool):
        err, home_team = await self._require_home(event)
        if err:
            yield event.plain_result(err)
            return
        if not await self._is_manager(event):
            yield event.plain_result("❌ 标记战报需要管理员权限喵。")
            return
        command = "标记已发送" if sent else "标记未发送"
        payload = _strip_command(event.get_message_str(), (command, "/" + command))
        try:
            if not re.fullmatch(r"[1-9]\d{0,18}", payload) or int(payload) >= 2**63:
                raise ValueError(f"用法喵：/{command} <截止战报ID>")
            cutoff_id = int(payload)
            await self.db.set_reports_export_sent_through(home_team, cutoff_id, sent)
        except ValueError as e:
            yield event.plain_result(f"❌ {e}")
            return
        except Exception:
            logger.exception("标记战报发送状态失败")
            yield event.plain_result("❌ 标记失败了喵，请稍后重试。")
            return
        label = "已发送" if sent else "未发送"
        yield event.plain_result(f"✅ {home_team} ID {cutoff_id} 及之前的战报已标记为{label}喵～")

    @filter.command("导出群成员", alias={"/导出群成员"})
    async def export_group_members(self, event: AstrMessageEvent, group_id: str = ""):
        """导出群成员列表到 CSV 文件（仅超级管理员）"""
        if not await self._is_super_admin(event):
            yield event.plain_result(_ADMIN_ONLY)
            return

        gid = group_id.strip() or event.get_group_id()
        if not gid:
            yield event.plain_result("⚠️ 用法喵：/导出群成员 <群号>")
            return
        if not str(gid).isdigit():
            yield event.plain_result("❌ 群号得是数字喵。")
            return

        bot = getattr(event, "bot", None)
        if bot is None:
            yield event.plain_result("❌ 拿不到 Bot 实例喵… (；・∀・)")
            return
        try:
            ret = await bot.call_action("get_group_member_list", group_id=int(gid))
        except Exception as e:
            logger.warning(f"获取群成员列表失败 {gid}: {e}")
            yield event.plain_result(f"❌ 拿群成员列表失败了喵：{e}")
            return
        # AstrBot call_action 返回解包后的 data：成员列表是 list，个别适配器可能包一层 dict
        members = ret.get("data") if isinstance(ret, dict) else ret
        if not isinstance(members, list):
            members = []
        if not members:
            yield event.plain_result("⚠️ 暂时无法获取本群成员列表喵。")
            return

        # 排序：群主 → 管理员 → 成员，同角色按入群时间升序
        role_rank = {"owner": 0, "admin": 1, "member": 2}
        members.sort(key=lambda m: (role_rank.get(m.get("role"), 9), m.get("join_time") or 0))

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["序号", "QQ号", "昵称", "群名片", "角色", "所在地", "入群时间"])
        for i, m in enumerate(members, 1):
            role = {"owner": "群主", "admin": "管理员", "member": "成员"}.get(
                m.get("role"), str(m.get("role", "")))
            join_ts = m.get("join_time") or 0
            join_time = datetime.fromtimestamp(join_ts).strftime("%Y-%m-%d %H:%M") if join_ts else ""
            writer.writerow([
                i, m.get("user_id", ""), m.get("nickname", ""),
                m.get("card", ""), role, m.get("area", ""), join_time,
            ])

        out = self.data_dir / "exports" / f"members_{gid}_{uuid4().hex}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(buffer.getvalue(), encoding="utf-8-sig")

        yield event.chain_result([
            Plain(f"📋 群 {gid} 的成员列表喵～ 一共 {len(members)} 个人"),
            File(name=out.name, file=str(out)),
        ])

    # ---------- 管理 ----------

    @staticmethod
    def _deleted_report_reply(message: str, report: tuple[int, str | None]) -> str:
        match_id, original = report
        receipt = f"✅ {message}（ID {match_id}）"
        if original and original.strip():
            return f"{receipt}\n\n提交原文\n{original}"
        return f"{receipt}\n这份战报的提交原文未存档。"

    @filter.command("战报删除", alias={"/战报删除"})
    async def delete(self, event: AstrMessageEvent, match_id: str = ""):
        """提交者或管理员在原提交群按 ID 删除战报。"""
        err = await self._group_check(event)
        if err:
            yield event.plain_result(err)
            return
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        if not re.fullmatch(r"[0-9]{1,19}", match_id) or int(match_id) >= 2**63:
            yield event.plain_result("用法喵：战报删除 <战报ID>")
            return
        report_id = int(match_id)
        submitter = event.get_sender_id()
        report = None
        if submitter:
            report = await self.db.delete_group_report(group_id, report_id, submitter=submitter)
        if report is None:
            if not await self._is_manager(event):
                yield event.plain_result("❌ 没找到你在本群提交的这条战报喵。删除他人战报需要管理权限。")
                return
            report = await self.db.delete_group_report(group_id, report_id)
        yield event.plain_result(
            self._deleted_report_reply("战报删掉啦喵～", report)
            if report else "❌ 没找到这条战报喵，或者它不属于本群。"
        )

    @filter.command("战报撤销", alias={"/战报撤销"})
    async def undo(self, event: AstrMessageEvent):
        """撤销自己最近一条战报"""
        err = await self._group_check(event)
        if err:
            yield event.plain_result(err)
            return
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result(_NEED_GROUP)
            return
        submitter = event.get_sender_id()
        if not submitter:
            yield event.plain_result("喵…没有能撤销的记录呢。")
            return
        report = await self.db.delete_latest_group_report(group_id, submitter)
        yield event.plain_result(
            self._deleted_report_reply("最近那条战报撤销好啦喵～", report)
            if report else "喵…没有能撤销的记录呢。"
        )

    @filter.command("帮助", alias={"/帮助", "战报帮助", "/战报帮助"})
    async def help_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """按当前群用途展示流程，命令索引和跨群流程可显式查看。"""
        arg = arg.strip()
        if arg in ("友谊等车", "等车") and (not callable(getattr(event, "get_platform_name", None))
                            or event.get_platform_name() not in QUEUE_PLATFORMS):
            event.stop_event()
            event.clear_result()
            return
        try:
            disabled = await self._check_enabled(event)
        except Exception:
            logger.exception("读取帮助群状态失败")
            disabled = None
            settings_readable = False
        else:
            settings_readable = self.db_ready and self.db is not None
        if disabled:
            yield event.plain_result(disabled)
            return
        if arg in ("友谊等车", "等车") and callable(getattr(event, "get_platform_name", None)) and event.get_platform_name() in QUEUE_PLATFORMS:
            yield event.plain_result(OFFICIAL_QUEUE_HELP)
            return
        if arg == "超管":
            yield event.plain_result(stats.render_help(["超级管理"]))
            return
        if arg in ("命令", "命令集", "索引"):
            yield event.plain_result(stats.render_help(stats.ALL_SECTIONS))
            return
        group_id = event.get_group_id()
        home, role = None, None
        if group_id and settings_readable:
            try:
                home, role = await self._get_group_settings(group_id, self._official_appid(event))
            except Exception:
                logger.exception("读取帮助群设置失败")
                settings_readable = False
        if arg == "全部":
            for group_type in help_guide.GROUP_TYPES:
                yield event.plain_result(help_guide.render_group_help(group_type, home, preview=True))
            return
        if arg == "设置":
            if group_id and not settings_readable:
                yield event.plain_result("⚠️ 暂时读不到本群设置喵，请维护者检查数据库连接；以下是开通步骤示例。")
            yield event.plain_result(help_guide.render_setup_guide(home, role))
            return
        requested = help_guide.normalize_chat_type(arg)
        if requested:
            yield event.plain_result(help_guide.render_group_help(requested, home, preview=True))
            return
        if arg:
            yield event.plain_result("用法喵：/帮助 [友谊群|战报群|主群|设置|全部|命令]")
            return
        if not group_id:
            yield event.plain_result("请到要使用插件的群里发 /帮助，我会按本群用途显示流程喵；私聊不能提交战报。")
            yield event.plain_result(help_guide.render_group_help(preview=True))
            return
        if not settings_readable:
            yield event.plain_result("⚠️ 暂时读不到本群设置喵，请维护者检查数据库连接；下面先展示通用比赛流程。")
            yield event.plain_result(help_guide.render_group_help(preview=True))
            return
        yield event.plain_result(help_guide.render_group_help(
            role, home,
        ))
