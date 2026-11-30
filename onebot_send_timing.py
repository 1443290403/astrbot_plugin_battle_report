"""Observe a reply's reverse WebSocket write and event-loop scheduling."""

import asyncio
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import CodeType, CoroutineType, GeneratorType


_ACTIVE_WRITE = ContextVar("battle_report_onebot_write", default=None)
_SOCKET_HOOK = "_battle_report_send_timing"
_MISSING = object()
_PROBE_INTERVAL = 0.1
_AWAIT_CHAIN_AFTER = 0.5


def _await_chain(task, send_entry: CodeType | None):
    frames = []
    current = task.get_coro()
    for _ in range(128):
        if isinstance(current, CoroutineType):
            frame, current = current.cr_frame, current.cr_await
        elif isinstance(current, GeneratorType):
            frame, current = current.gi_frame, current.gi_yieldfrom
        else:
            break
        if frame is not None:
            if frame.f_code is send_entry:
                frames.clear()
            module = frame.f_globals.get("__name__", "unknown")
            frames.append(f"{module}.{frame.f_code.co_name}:{frame.f_lineno}")
    if len(frames) > 32:
        frames = frames[:20] + ["..."] + frames[-12:]
    return ">".join(frames)


class _SendObservation:
    def __init__(self, log, send_entry: CodeType | None):
        self.log = log
        self.send_entry = send_entry
        self.loop = asyncio.get_running_loop()
        self.started_at = self.loop.time()
        self.write_returned_at = None
        self.waiting_task = None
        self.loop_lag = 0.0
        self.active = True
        self._schedule(self.started_at)

    def _schedule(self, now):
        self.deadline = now + _PROBE_INTERVAL
        self.handle = self.loop.call_at(self.deadline, self._tick)

    def _tick(self):
        now = self.loop.time()
        self.loop_lag = max(self.loop_lag, now - self.deadline)
        self._schedule(now)
        if self.waiting_task is not None and now - self.started_at >= _AWAIT_CHAIN_AFTER:
            chain = _await_chain(self.waiting_task, self.send_entry)
            self.waiting_task = None
            if chain:
                self.log("OneBot写入前等待", wait_ms=f"{(now - self.started_at) * 1000:.1f}", await_chain=chain)

    async def write(self, send, *args, **kwargs):
        self.waiting_task = None
        self.log("OneBot写入开始", ws_before_write_ms=f"{(self.loop.time() - self.started_at) * 1000:.1f}")
        started_at = self.loop.time()
        try:
            result = await send(*args, **kwargs)
        except BaseException as exc:
            self.log(
                "OneBot写入异常", ws_write_ms=f"{(self.loop.time() - started_at) * 1000:.1f}",
                error_type=type(exc).__name__,
            )
            raise
        self.write_returned_at = self.loop.time()
        self.log("OneBot写入返回", ws_write_ms=f"{(self.write_returned_at - started_at) * 1000:.1f}")
        return result

    def close(self):
        self.active = False
        self.waiting_task = None
        self.handle.cancel()
        # Include a callback that became overdue without the task yielding again.
        self.finished_at = self.loop.time()
        self.loop_lag = max(self.loop_lag, self.finished_at - self.deadline)

    def fields(self):
        fields = {"loop_lag_ms": f"{self.loop_lag * 1000:.1f}"}
        if self.write_returned_at is not None:
            fields["ws_after_write_ms"] = f"{(self.finished_at - self.write_returned_at) * 1000:.1f}"
        return fields


class _SocketHook:
    def __init__(self, socket, attributes):
        self.original_send = socket.send
        self.instance_send = attributes.get("send", _MISSING)
        self.users = 0

        async def send(*args, **kwargs):
            active = _ACTIVE_WRITE.get()
            if active is not None:
                hook, observation = active
                if hook is self and observation.active:
                    return await observation.write(self.original_send, *args, **kwargs)
            return await self.original_send(*args, **kwargs)

        self.send = send
        attributes["send"] = send
        attributes[_SOCKET_HOOK] = self

    def restore(self, attributes):
        if attributes.get("send") is self.send:
            if self.instance_send is _MISSING:
                del attributes["send"]
            else:
                attributes["send"] = self.instance_send
        if attributes.get(_SOCKET_HOOK) is self:
            del attributes[_SOCKET_HOOK]


def _socket_for_event(event):
    # aiocqhttp selects the reverse API connection using the OneBot self_id.
    clients = getattr(getattr(event, "bot", None), "_wsr_api_clients", None)
    if not isinstance(clients, Mapping):
        return None
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    self_id = raw.get("self_id") if isinstance(raw, Mapping) else None
    if self_id:
        return clients.get(str(self_id))
    if len(clients) == 1:
        return next(iter(clients.values()))
    return None


@contextmanager
def observe_onebot_send(event, log, *, send_entry: CodeType | None = None):
    """Attach only for this send, and share the wrapper across concurrent sends."""
    socket = _socket_for_event(event)
    attributes = getattr(socket, "__dict__", None)
    observation = _SendObservation(log, send_entry)
    try:
        if attributes is None or not callable(getattr(socket, "send", None)):
            yield observation
            return
        hook = attributes.get(_SOCKET_HOOK)
        if hook is None:
            hook = _SocketHook(socket, attributes)
        hook.users += 1
        token = _ACTIVE_WRITE.set((hook, observation))
        observation.waiting_task = asyncio.current_task()
        try:
            yield observation
        finally:
            _ACTIVE_WRITE.reset(token)
            hook.users -= 1
            if not hook.users:
                hook.restore(attributes)
    finally:
        observation.close()
