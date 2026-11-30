"""MyCard 超先行补丁缓存和 OneBot 群文件分发。"""

import asyncio
import base64
import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import httpx
from aiocqhttp.exceptions import ActionFailed


LATEST_URLS = (
    "https://cdnyuzu-01.moecube.com/ygopro-super-pre/archive/ygopro-super-pre.ypk",
    "https://cdn02.moecube.com:444/ygopro-super-pre/archive/ygopro-super-pre.ypk",
)
_ARCHIVE = re.compile(r"/ygopro-super-pre/archive/(ygopro-super-pre(?:-[0-9]+(?:\.[0-9]+)*)?\.ypk)")
_VERSIONED_NAME = re.compile(r"ygopro-super-pre-[0-9]+(?:\.[0-9]+)*\.ypk")
_CACHE_NAME = re.compile(r"ygopro-super-pre-[0-9a-f.]+(?:-[0-9a-f]{16})?\.ypk")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_BYTES = 4 * 1024**3
_CHUNK_BYTES = 1024**2
_GROUP_FILE_LOOKUP_TIMEOUT = 10


class SuperPreError(Exception):
    """可以向指令用户展示的错误。"""


@dataclass(frozen=True)
class Patch:
    name: str
    digest: str
    size: int


@dataclass
class DownloadProgress:
    phase: str = "idle"
    received_bytes: int = 0
    total_bytes: int | None = None
    attempt: int = 0
    attempts: int = 0
    message: str = ""


def _official_archive(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname, parsed.port or 443
        allowed = {("cdnyuzu-01.moecube.com", 443), ("cdn02.moecube.com", 443), ("cdn02.moecube.com", 444)}
        match = _ARCHIVE.fullmatch(parsed.path)
        if (parsed.scheme == "https" and host in allowed and match and parsed.username is None
                and parsed.password is None and not parsed.fragment):
            return match[1]
    except ValueError:
        pass
    raise SuperPreError("请使用萌卡官网的超先行补丁下载链接。")


def _check_archive(path: Path) -> None:
    try:
        with ZipFile(path) as archive:
            if not any(not member.is_dir() for member in archive.infolist()):
                raise SuperPreError("官网返回了空补丁包。")
    except BadZipFile as exc:
        raise SuperPreError("官网返回的补丁包无效或未下载完整。") from exc


async def _download(client: httpx.AsyncClient, url: str, target: Path, progress: DownloadProgress) -> Patch:
    for _ in range(6):
        name = _official_archive(url)
        async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
            if response.is_redirect and response.headers.get("location"):
                url = urljoin(url, response.headers["location"])
                continue
            response.raise_for_status()
            if response.status_code != 200:
                raise SuperPreError("官网没有返回完整补丁。")
            length = response.headers.get("content-length")
            if length is not None and (not length.isdigit() or not 0 < int(length) <= _MAX_BYTES):
                raise SuperPreError("官网返回的补丁大小无效或超过 4 GiB。")
            progress.total_bytes = int(length) if length is not None else None
            progress.phase = "downloading"
            digest = hashlib.sha256()
            size = 0
            with target.open("wb") as stream:
                async for chunk in response.aiter_raw(chunk_size=_CHUNK_BYTES):
                    size += len(chunk)
                    if size > _MAX_BYTES:
                        raise SuperPreError("补丁超过 4 GiB。")
                    digest.update(chunk)
                    stream.write(chunk)
                    progress.received_bytes = size
            if not size or progress.total_bytes is not None and size != progress.total_bytes:
                raise SuperPreError("官网补丁未下载完整。")
            progress.phase = "verifying"
            await asyncio.to_thread(_check_archive, target)
            checksum = digest.hexdigest()
            if not _VERSIONED_NAME.fullmatch(name):
                embedded = _VERSIONED_NAME.search(response.headers.get("content-disposition", ""))
                name = embedded[0] if embedded else f"ygopro-super-pre-{checksum[:16]}.ypk"
            return Patch(name, checksum, size)
    raise SuperPreError("官网补丁链接重定向过多。")


def _atomic_json(path: Path, state: dict) -> None:
    fd, name = tempfile.mkstemp(prefix="state-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _onebot_data(result):
    if not isinstance(result, dict):
        return {}
    if result.get("status") == "failed" or result.get("retcode", 0) != 0:
        raise ActionFailed(result=result)
    data = result.get("data", result)
    return data if isinstance(data, dict) else {}


async def _group_has_patch(call, group_id: int, patch: Patch) -> bool:
    pending_folders = [None]
    seen_folders = set()
    while pending_folders:
        folder_id = pending_folders.pop()
        if folder_id is None:
            listing = await call("get_group_root_files", group_id=group_id)
        else:
            listing = await call("get_group_files_by_folder", group_id=group_id, folder_id=folder_id)
        data = _onebot_data(listing)
        files, folders = data.get("files"), data.get("folders", [])
        if not isinstance(files, list) or not isinstance(folders, list):
            raise ValueError("群文件列表格式无效")
        for file in files:
            if not isinstance(file, dict) or not isinstance(file.get("file_name"), str):
                raise ValueError("群文件条目格式无效")
            if file["file_name"] == patch.name:
                size = str(file.get("file_size"))
                if not size.isascii() or not size.isdecimal():
                    raise ValueError("群文件大小格式无效")
                if size == str(patch.size):
                    return True
        for folder in folders:
            child_id = folder.get("folder_id") if isinstance(folder, dict) else None
            if not isinstance(child_id, str) or not child_id:
                raise ValueError("群文件夹编号格式无效")
            if child_id not in seen_folders:
                seen_folders.add(child_id)
                pending_folders.append(child_id)
    return False


async def _stage_file(call, path: Path, patch: Patch) -> str:
    stream_id = uuid4().hex
    total = (patch.size + _CHUNK_BYTES - 1) // _CHUNK_BYTES
    started = False
    try:
        with path.open("rb") as stream:
            for index in range(total):
                data = stream.read(_CHUNK_BYTES)
                if not data:
                    raise SuperPreError("缓存文件不完整，请让超级管理员更新先行包。")
                reply = _onebot_data(await call(
                    "upload_file_stream", stream_id=stream_id, filename=patch.name,
                    total_chunks=total, file_size=patch.size, chunk_index=index,
                    chunk_data=base64.b64encode(data).decode("ascii"), file_retention=600_000,
                ))
                started = True
                if reply.get("status") != "chunk_received" or reply.get("stream_id") != stream_id:
                    raise SuperPreError("SnowLuma 未确认补丁分块，请稍后重试。")
        reply = _onebot_data(await call(
            "upload_file_stream", stream_id=stream_id, is_complete=True, expected_sha256=patch.digest,
        ))
        remote_path = reply.get("file_path")
        if (reply.get("status") != "file_complete" or reply.get("stream_id") != stream_id
                or reply.get("sha256") != patch.digest or reply.get("file_size") != patch.size
                or not isinstance(remote_path, str)
                or not (remote_path.startswith("/") or PureWindowsPath(remote_path).is_absolute())):
            raise SuperPreError("SnowLuma 未确认完整补丁，请稍后重试。")
        return remote_path
    except Exception:
        if started:
            try:
                await asyncio.wait_for(call("upload_file_stream", stream_id=stream_id, reset=True), 3)
            except Exception:
                pass  # SnowLuma 的 reset 本身返回错误帧，未清理的分块会自动回收。
        raise


class SuperPrePackages:
    def __init__(self, root: Path):
        self.root = root
        self.state_path = root / "state.json"
        self.update_lock = asyncio.Lock()
        self.sending: dict[str, str] = {}
        self._progress = DownloadProgress()

    def download_status(self) -> dict:
        return asdict(self._progress)

    def _state(self) -> dict:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"patch": None, "groups": {}}
        except ValueError as exc:
            raise SuperPreError("先行包缓存状态无法读取，请联系超级管理员。") from exc
        if not isinstance(state, dict) or not isinstance(state.get("groups"), dict) or "patch" not in state:
            raise SuperPreError("先行包缓存状态格式有误，请联系超级管理员。")
        return state

    def _path(self, patch: Patch) -> Path:
        return self.root / f"{patch.digest}.ypk"

    def _latest(self, state: dict) -> Patch | None:
        meta = state["patch"]
        if meta is None:
            return None
        if (not isinstance(meta, dict) or not isinstance(meta.get("name"), str)
                or not _CACHE_NAME.fullmatch(meta["name"]) or not isinstance(meta.get("digest"), str)
                or not _DIGEST.fullmatch(meta["digest"]) or type(meta.get("size")) is not int
                or not 0 < meta["size"] <= _MAX_BYTES):
            raise SuperPreError("先行包缓存状态格式有误，请联系超级管理员。")
        patch = Patch(meta["name"], meta["digest"], meta["size"])
        try:
            return patch if self._path(patch).stat().st_size == patch.size else None
        except FileNotFoundError:
            return None

    def _discard_old_cache(self) -> None:
        try:
            latest = self._latest(self._state())
        except (OSError, SuperPreError):
            return
        keep = set(self.sending.values())
        if latest:
            keep.add(latest.digest)
        for file in self.root.glob("*.ypk"):
            if _DIGEST.fullmatch(file.stem) and file.stem not in keep:
                try:
                    file.unlink(missing_ok=True)
                except OSError:
                    pass

    async def update(self, official_url: str | None = None, *, on_start=None) -> str:
        if self.update_lock.locked():
            return "先行包正在更新，请稍候。"
        if official_url:
            _official_archive(official_url)
        urls = (official_url,) if official_url else LATEST_URLS
        async with self.update_lock:
            progress = self._progress = DownloadProgress(phase="preparing", attempt=1, attempts=len(urls))
            temporary = None
            try:
                if on_start is not None:
                    await on_start()
                self.root.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(prefix="patch-", suffix=".part", dir=self.root)
                temporary = Path(name)
                os.close(fd)
                progress.phase = "connecting"
                async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10)) as client:
                    for attempt, url in enumerate(urls, start=1):
                        if attempt > 1:
                            progress = self._progress = DownloadProgress(phase="connecting", attempt=attempt, attempts=len(urls))
                        try:
                            patch = await asyncio.wait_for(_download(client, url, temporary, progress), 600)
                            break
                        except (httpx.HTTPError, TimeoutError, SuperPreError) as exc:
                            error = exc
                    else:
                        raise SuperPreError("官网先行包下载失败，已有缓存仍可使用。请稍后重试或指定官方下载链接。") from error
                state = self._state()
                previous = self._latest(state)
                if previous and previous.digest == patch.digest:
                    reply = f"先行包已是当前版本（{previous.name}）。"
                else:
                    stem = patch.name.removesuffix(".ypk")
                    if previous and (previous.name == patch.name or previous.name.startswith(stem + "-")):
                        patch = Patch(f"{stem}-{patch.digest[:16]}.ypk", patch.digest, patch.size)
                    os.replace(temporary, self._path(patch))
                    state["patch"] = asdict(patch)
                    _atomic_json(self.state_path, state)
                    self._discard_old_cache()
                    reply = f"✅ 已缓存先行包 {patch.name}（{patch.size / 1024**2:.1f} MiB）。群内可用 /下载先行包 获取。"
                progress.phase = "completed"
                progress.total_bytes = patch.size
                progress.message = reply
                return reply
            except asyncio.CancelledError:
                progress.phase = "cancelled"
                raise
            except SuperPreError as exc:
                progress.phase, progress.message = "failed", str(exc)
                raise
            except Exception:
                progress.phase, progress.message = "failed", "更新先行包失败，请检查服务器日志后重试。"
                raise
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def _record(self, group: str, patch: Patch, status: str | None) -> None:
        state = self._state()
        if status is None:
            state["groups"].pop(group, None)
        else:
            state["groups"][group] = {"digest": patch.digest, "status": status}
        _atomic_json(self.state_path, state)

    async def send_to_group(self, group: str, call, *, on_start=None) -> str:
        if group in self.sending:
            return "本群正在处理先行包下载请求，请稍候。"
        state = self._state()
        patch = self._latest(state)
        if patch is None:
            return "还没有可用的先行包，请超级管理员先 /更新先行包。"
        group_id = int(group)
        record = state["groups"].get(group, {})
        self.sending[group] = patch.digest
        try:
            if on_start is not None:
                await on_start()
            if (isinstance(record, dict) and record.get("digest") == patch.digest
                    and record.get("status") in ("sent", "pending")):
                try:
                    exists = await asyncio.wait_for(_group_has_patch(call, group_id, patch), _GROUP_FILE_LOOKUP_TIMEOUT)
                except (ActionFailed, OSError, asyncio.TimeoutError, ValueError) as exc:
                    raise SuperPreError("暂时无法核对本群群文件，请稍后重试。") from exc
                if exists:
                    if record["status"] == "pending":
                        self._record(group, patch, "sent")
                    return f"本群已收到 {patch.name}，请到群文件查看。"
            try:
                remote = await _stage_file(call, self._path(patch), patch)
            except ActionFailed as exc:
                raise SuperPreError("SnowLuma 接收补丁失败，请检查 OneBot 的分块上传接口后重试。") from exc
            except OSError as exc:
                raise SuperPreError("传输先行包到 SnowLuma 失败，请稍后重试。") from exc
            self._record(group, patch, "pending")
            try:
                result = _onebot_data(await call("upload_group_file", group_id=group_id, file=remote, name=patch.name))
            except ActionFailed as exc:
                self._record(group, patch, None)
                raise SuperPreError("上传群文件失败，请检查机器人群文件权限和群文件空间后重试。") from exc
            except OSError:
                result = {}
            if not result.get("file_id"):
                return "上传结果未确认。再次发送 /下载先行包 时会先核对群文件。"
            self._record(group, patch, "sent")
            return f"✅ {patch.name} 已上传到本群群文件。"
        finally:
            self.sending.pop(group, None)
            self._discard_old_cache()
