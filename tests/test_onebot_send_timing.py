import asyncio
import time
from types import SimpleNamespace

import pytest

import onebot_send_timing as timing


def test_concurrent_reports_share_socket_probe_without_mixing_writes():
    async def run():
        entered = {name: asyncio.Event() for name in ("first", "second")}
        released = {name: asyncio.Event() for name in entered}
        frames = []

        class Socket:
            async def send(self, data):
                frames.append(data)
                if data in entered:
                    entered[data].set()
                    await released[data].wait()
                return data

        socket = Socket()
        event = SimpleNamespace(
            bot=SimpleNamespace(_wsr_api_clients={"10001": socket, "10002": Socket()}),
            message_obj=SimpleNamespace(raw_message={"self_id": 10001}),
        )
        traces = {name: [] for name in entered}

        async def send(name):
            def log(stage, **fields):
                traces[name].append((stage, fields))

            with timing.observe_onebot_send(event, log) as observation:
                assert await socket.send(name) == name
            assert "ws_after_write_ms" in observation.fields()

        first = asyncio.create_task(send("first"))
        await entered["first"].wait()
        wrapped_send = socket.send
        second = asyncio.create_task(send("second"))
        await entered["second"].wait()
        assert socket.send is wrapped_send
        assert await socket.send("unrelated") == "unrelated"
        released["first"].set()
        await first
        assert socket.send is wrapped_send
        released["second"].set()
        await second

        assert vars(socket) == {}
        assert frames == ["first", "second", "unrelated"]
        for trace in traces.values():
            assert [stage for stage, _ in trace] == ["OneBot写入开始", "OneBot写入返回"]
            assert "ws_before_write_ms" in trace[0][1] and "ws_write_ms" in trace[1][1]

    asyncio.run(run())


def test_probe_records_overdue_loop_tick_and_restores_socket_after_error(monkeypatch):
    monkeypatch.setattr(timing, "_PROBE_INTERVAL", 0.01)

    async def run():
        async def send(_):
            time.sleep(0.03)
            raise OSError("fixture error details")

        socket = SimpleNamespace(send=send)
        event = SimpleNamespace(bot=SimpleNamespace(_wsr_api_clients={"10001": socket}))
        logs = []

        def log(stage, **fields):
            logs.append((stage, fields))

        with pytest.raises(OSError, match="fixture error details"):
            with timing.observe_onebot_send(event, log) as observation:
                await socket.send("fixture payload")
        assert vars(socket) == {"send": send}
        assert float(observation.fields()["loop_lag_ms"]) >= 15
        assert "ws_after_write_ms" not in observation.fields()
        assert logs[-1][0] == "OneBot写入异常"
        assert logs[-1][1]["error_type"] == "OSError"
        assert "fixture" not in str(logs)

    asyncio.run(run())


def test_slow_probe_keeps_caller_and_suspended_coroutine_in_deep_stack(monkeypatch):
    monkeypatch.setattr(timing, "_PROBE_INTERVAL", 0.005)
    monkeypatch.setattr(timing, "_AWAIT_CHAIN_AFTER", 0.01)

    async def run():
        release = asyncio.Event()
        sampled = asyncio.Event()
        entries = []

        def log(stage, **fields):
            entries.append((stage, fields))
            if stage == "OneBot写入前等待":
                sampled.set()

        async def simulated_delay():
            await release.wait()

        async def library_layers(depth):
            if depth:
                await library_layers(depth - 1)
            else:
                await simulated_delay()

        async def request_in_send():
            await library_layers(40)

        async def write(_):
            return "written"

        socket = SimpleNamespace(send=write)
        event = SimpleNamespace(bot=SimpleNamespace(_wsr_api_clients={"10001": socket}))

        async def adapter():
            with timing.observe_onebot_send(event, log, send_entry=adapter.__code__):
                await request_in_send()
                return await socket.send("fixture payload")

        async def outside_send():
            return await adapter()

        task = asyncio.create_task(outside_send())
        try:
            await asyncio.wait_for(sampled.wait(), timeout=1)
        finally:
            release.set()
            assert await task == "written"
        assert [stage for stage, _ in entries] == [
            "OneBot写入前等待", "OneBot写入开始", "OneBot写入返回",
        ]
        chain = entries[0][1]["await_chain"]
        assert ".adapter:" in chain and ".simulated_delay:" in chain and "asyncio.locks.wait:" in chain
        assert ".request_in_send:" in chain and ">...>" in chain
        assert ".outside_send:" not in chain
        assert "fixture payload" not in str(entries)

    asyncio.run(run())
