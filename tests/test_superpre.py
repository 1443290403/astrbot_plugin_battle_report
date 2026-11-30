import asyncio
import base64
import hashlib
import io
from zipfile import ZipFile

import httpx
import pytest
from aiocqhttp.exceptions import ActionFailed

import superpre


def archive(contents: str) -> bytes:
    stream = io.BytesIO()
    with ZipFile(stream, "w") as package:
        package.writestr("cards.cdb", contents)
    return stream.getvalue()


class ResponseBody(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


@pytest.fixture
def upstream(monkeypatch):
    source = {"body": archive("first"), "version": "29.40", "status": 200, "requests": []}
    client = httpx.AsyncClient

    def respond(request):
        source["requests"].append(str(request.url))
        if source["status"] != 200:
            return httpx.Response(source["status"])
        if request.url.path.endswith("ygopro-super-pre.ypk"):
            filename = f"ygopro-super-pre-{source['version']}.ypk"
            return httpx.Response(302, headers={"location": filename})
        payload = source["body"]
        return httpx.Response(200, headers={"content-length": str(len(payload))}, stream=ResponseBody(payload))

    monkeypatch.setattr(superpre.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    return source


class OneBot:
    def __init__(self):
        self.calls = []
        self.streams = {}
        self.files = {}
        self.folders = {}
        self.publish = asyncio.Event()
        self.publish.set()
        self.entered = asyncio.Event()
        self.failure = None

    async def __call__(self, action, **params):
        self.calls.append(action)
        if action == "get_group_root_files":
            group_id = params["group_id"]
            return {"files": list(self.files.get(group_id, [])),
                    "folders": [{"folder_id": folder} for group, folder in self.folders if group == group_id]}
        if action == "get_group_files_by_folder":
            return {"files": list(self.folders[params["group_id"], params["folder_id"]]), "folders": []}
        if action == "upload_file_stream":
            stream_id = params["stream_id"]
            if params.get("is_complete"):
                data = self.streams[stream_id]
                digest = hashlib.sha256(data).hexdigest()
                assert params["expected_sha256"] == digest
                return {"stream_id": stream_id, "status": "file_complete", "file_size": len(data),
                        "sha256": digest, "file_path": f"/files/{stream_id}"}
            data = self.streams.setdefault(stream_id, bytearray())
            data.extend(base64.b64decode(params["chunk_data"], validate=True))
            return {"stream_id": stream_id, "status": "chunk_received"}
        assert action == "upload_group_file"
        self.entered.set()
        await self.publish.wait()
        if self.failure == "reject":
            raise ActionFailed(result={"status": "failed", "retcode": 1200})
        stream_id = params["file"].removeprefix("/files/")
        self.files.setdefault(params["group_id"], []).append({"file_id": "file-id", "file_name": params["name"],
                                                            "file_size": len(self.streams[stream_id])})
        if self.failure == "unknown":
            raise TimeoutError
        return {"file_id": "file-id"}


def test_latest_source_and_persistent_group_dedup_across_updates(tmp_path, upstream, monkeypatch):
    monkeypatch.setattr(superpre, "_CHUNK_BYTES", 64)
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        bot = OneBot()
        assert "还没有" in await cache.send_to_group("100", bot)
        assert "29.40.ypk" in await cache.update()
        assert upstream["requests"][0] in superpre.LATEST_URLS
        assert upstream["requests"][1].endswith("29.40.ypk")
        assert "已上传" in await cache.send_to_group("100", bot)
        assert set(map(bytes, bot.streams.values())) == {upstream["body"]}
        assert "当前版本" in await cache.update()
        restarted = superpre.SuperPrePackages(tmp_path)
        assert "已收到" in await restarted.send_to_group("100", bot)
        assert "已上传" in await restarted.send_to_group("200", bot)
        assert bot.calls.count("upload_group_file") == 2
        upstream.update(version="29.41", body=archive("second"))
        assert "29.41.ypk" in await restarted.update()
        assert "已上传" in await restarted.send_to_group("100", bot)
        assert bot.calls.count("upload_group_file") == 3
        assert len(list(tmp_path.glob("*.ypk"))) == 1

    asyncio.run(run())


def test_invalid_or_unavailable_upstream_does_not_replace_cache(tmp_path, upstream):
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        await cache.update()
        before = cache.state_path.read_bytes()
        for status, body in [(200, b"<html>error</html>"), (503, archive("new"))]:
            upstream.update(status=status, body=body)
            with pytest.raises(superpre.SuperPreError, match="下载失败"):
                await cache.update()
            status = cache.download_status()
            assert status['phase'] == 'failed' and status['attempt'] == status['attempts'] == 2
            assert '下载失败' in status['message']
            assert cache.state_path.read_bytes() == before
            assert not list(tmp_path.glob("*.part"))
        calls = len(upstream["requests"])
        with pytest.raises(superpre.SuperPreError, match="官网"):
            await cache.update("https://example.org/ygopro-super-pre/archive/ygopro-super-pre-29.40.ypk")
        assert len(upstream["requests"]) == calls

    asyncio.run(run())


def test_update_announces_before_download_and_skips_duplicate(tmp_path, upstream):
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        started = asyncio.Event()
        continue_update = asyncio.Event()
        announcements = []

        async def announce():
            announcements.append('正在下载')
            started.set()
            await continue_update.wait()

        pending = asyncio.create_task(cache.update(on_start=announce))
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert cache.download_status()['phase'] == 'preparing'
            assert not upstream['requests']
            assert '正在更新' in await asyncio.wait_for(cache.update(on_start=announce), 1)
        finally:
            continue_update.set()
            result = await pending
        assert '29.40.ypk' in result
        assert announcements == ['正在下载']

    asyncio.run(run())


@pytest.mark.parametrize('known_length, cancelled', [(True, False), (False, False), (True, True)])
def test_streamed_download_progress(tmp_path, monkeypatch, known_length, cancelled):
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        payload = archive('first')
        partial = asyncio.Event()
        release = asyncio.Event()
        first_chunk = 64

        class PausedBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield payload[:first_chunk]
                partial.set()
                await release.wait()
                yield payload[first_chunk:]

        monkeypatch.setattr(superpre, '_CHUNK_BYTES', first_chunk)
        headers = {'content-length': str(len(payload))} if known_length else {}
        client = httpx.AsyncClient
        transport = httpx.MockTransport(lambda req: httpx.Response(200, headers=headers, stream=PausedBody()))
        monkeypatch.setattr(superpre.httpx, 'AsyncClient', lambda **kw: client(transport=transport, **kw))
        assert cache.download_status()['phase'] == 'idle'
        pending = asyncio.create_task(cache.update(superpre.LATEST_URLS[0]))
        try:
            await asyncio.wait_for(partial.wait(), 1)
            assert cache.download_status() == dict(
                phase='downloading', received_bytes=first_chunk, total_bytes=len(payload) if known_length else None,
                attempt=1, attempts=1, message='',
            )
            if cancelled:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert cache.download_status()['phase'] == 'cancelled'
                assert not list(tmp_path.glob('*.part'))
                return
        finally:
            release.set()
            if not pending.cancelled():
                await pending
        completed = cache.download_status()
        assert completed['phase'] == 'completed'
        assert completed['received_bytes'] == completed['total_bytes'] == len(payload)
        assert '已缓存' in completed['message']

    asyncio.run(run())


def test_one_group_upload_during_cache_update_keeps_original_snapshot(tmp_path, upstream):
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        await cache.update()
        first = next(tmp_path.glob("*.ypk"))
        bot = OneBot()
        bot.publish.clear()
        pending = asyncio.create_task(cache.send_to_group("100", bot))
        await asyncio.wait_for(bot.entered.wait(), 1)
        try:
            assert "请稍候" in await cache.send_to_group("100", bot)
            assert bot.calls.count("upload_group_file") == 1
            upstream.update(version="29.41", body=archive("second"))
            await cache.update()
            assert first.exists()
        finally:
            bot.publish.set()
            assert "29.40.ypk" in await pending
        assert not first.exists()
        assert "29.41.ypk" in await cache.send_to_group("100", bot)

    asyncio.run(run())


def test_group_upload_retries_explicit_failure_and_reconciles_unknown(tmp_path, upstream):
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        await cache.update()
        bot = OneBot()
        bot.failure = "reject"
        with pytest.raises(superpre.SuperPreError, match="上传群文件失败"):
            await cache.send_to_group("100", bot)
        bot.failure = "unknown"
        assert "未确认" in await cache.send_to_group("100", bot)
        restarted = superpre.SuperPrePackages(tmp_path)
        assert "已收到" in await restarted.send_to_group("100", bot)
        assert bot.calls.count("get_group_root_files") == 1
        assert bot.calls.count("upload_group_file") == 2
        assert "已收到" in await restarted.send_to_group("100", bot)
        assert bot.calls.count("get_group_root_files") == 2
        assert bot.calls.count("upload_group_file") == 2

    asyncio.run(run())


def test_group_checks_current_file_and_reuploads_only_after_deletion(tmp_path, upstream):
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        await cache.update()
        bot = OneBot()
        assert "已上传" in await cache.send_to_group("100", bot)
        bot.folders[100, "/patches"] = bot.files.pop(100)

        restarted = superpre.SuperPrePackages(tmp_path)
        assert "已收到" in await restarted.send_to_group("100", bot)
        assert bot.calls.count("get_group_files_by_folder") == 1
        assert bot.calls.count("upload_group_file") == 1

        bot.folders[100, "/patches"].clear()
        before = list(bot.calls)
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def announce():
            assert bot.calls == before
            entered.set()
            await resume.wait()

        job = asyncio.create_task(restarted.send_to_group("100", bot, on_start=announce))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert "请稍候" in await asyncio.wait_for(restarted.send_to_group("100", bot, on_start=announce), 1)
            assert bot.calls == before
        finally:
            resume.set()
            result = await job
        assert "已上传" in result
        assert "已收到" in await restarted.send_to_group("100", bot)
        assert bot.calls.count("upload_group_file") == 2

    asyncio.run(run())


@pytest.mark.parametrize('malformed', [False, True])
def test_group_lookup_failure_does_not_repeat_upload(tmp_path, upstream, malformed):
    async def run():
        cache = superpre.SuperPrePackages(tmp_path)
        await cache.update()
        bot = OneBot()
        assert "已上传" in await cache.send_to_group("100", bot)
        before = cache.state_path.read_bytes()

        async def unavailable(action, **params):
            assert action == "get_group_root_files"
            if malformed:
                return {"files": [{"file_size": 123}], "folders": []}
            raise TimeoutError

        with pytest.raises(superpre.SuperPreError, match="无法核对"):
            await cache.send_to_group("100", unavailable)
        assert cache.state_path.read_bytes() == before
        assert "已收到" in await cache.send_to_group("100", bot)
        assert bot.calls.count("upload_group_file") == 1

    asyncio.run(run())
