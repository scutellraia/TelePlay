"""下载器适配层：aria2 与 mldonkey 统一成同一套接口。

设计目标（2026-12-10 事故后确立）：
- 任何下载器只需实现三个方法，后端主流程不再关心具体是哪个下载器；
- 「完成通知」只传 {source, id}，文件解析一律由适配器自己负责；
- 扫描兜底由 reconcile 循环统一驱动，不依赖某个钩子脚本正确执行。

新增下载器时：
1. 写一个 Downloader 子类，实现 list_completed() / resolve_files() / ping()；
2. 注册进 DOWNLOADERS；
3. 如它有完成回调，让它 POST /up/api/hooks/complete {"source": "<name>", "id": "..."}。
不需要改上传队列、不需要写文件搬运脚本。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)


class CompletedFile:
    """一个待上传的完成文件。"""

    __slots__ = ("path", "size", "name", "folder_hint")

    def __init__(self, path: str, size: int = 0, name: str = "", folder_hint=None):
        self.path = str(path)
        self.size = int(size or 0)
        self.name = name or os.path.basename(self.path)
        self.folder_hint = folder_hint

    def __repr__(self):
        return "CompletedFile(%r, %d, %r)" % (self.name, self.size, self.path)


class Downloader:
    """下载器适配器基类。"""

    name = "base"
    #: 该下载器把文件最终放在哪里（供 reconcile 扫描兜底）
    watch_dirs: tuple = ()

    async def ping(self) -> bool:
        """是否可用。"""
        raise NotImplementedError

    async def list_completed(self) -> List[CompletedFile]:
        """列出「已完成但可能尚未上传」的文件。

        必须返回真实存在于磁盘上的文件；调用方会据此入队上传。
        """
        raise NotImplementedError

    async def resolve_files(self, ident: str) -> List[CompletedFile]:
        """按完成通知里的 id 解析出文件。"""
        raise NotImplementedError

    def status_line(self) -> str:
        """给 /up 状态卡片用的一行描述。"""
        return self.name


class Aria2Downloader(Downloader):
    """aria2：文件原地留在 /downloads，靠 gid 查 tellStatus 拿路径。"""

    name = "aria2"

    def __init__(self, call, will_upload, is_metadata):
        # 注入依赖，避免循环 import
        self._call = call
        self._will_upload = will_upload
        self._is_metadata = is_metadata

    async def ping(self) -> bool:
        try:
            await self._call("aria2.getVersion")
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _files_from_task(self, task) -> List[CompletedFile]:
        out: List[CompletedFile] = []
        for item in task.get("files") or []:
            path = (item.get("path") or "").strip()
            if not path:
                continue
            length = int(item.get("length") or 0)
            if not self._will_upload(path, length):
                continue
            if not Path(path).is_file():
                continue
            out.append(CompletedFile(path, length))
        return out

    async def list_completed(self) -> List[CompletedFile]:
        out: List[CompletedFile] = []
        try:
            stopped = await self._call("aria2.tellStopped", [0, 200]) or []
        except Exception as exc:  # noqa: BLE001
            logger.debug("aria2 tellStopped failed: %s", exc)
            return out
        for task in stopped:
            if task.get("status") != "complete":
                continue
            if self._is_metadata(task):
                continue
            out.extend(await self._files_from_task(task))
        return out

    async def resolve_files(self, ident: str) -> List[CompletedFile]:
        try:
            task = await self._call(
                "aria2.tellStatus", [ident, ["files", "bittorrent", "totalLength", "status"]]
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("aria2 tellStatus(%s) failed: %s", ident, exc)
            return []
        if not task or task.get("status") != "complete":
            return []
        if self._is_metadata(task):
            return []
        return await self._files_from_task(task)


class MldonkeyDownloader(Downloader):
    """mldonkey(ed2k)：auto_commit=true 时完成文件自动进 incoming/files。

    与 aria2 的关键差别：mldonkey 没有 gid，用磁盘上的文件本身作为标识。
    因此 list_completed() 直接扫 incoming 目录——这正是 aria2 那种
    「文件就在后端能读到的地方」的等价做法，不需要任何搬运脚本。
    """

    name = "ed2k"

    def __init__(self, incoming_dirs, folder_for_name, poll_seconds: int = 20):
        self._dirs = [Path(str(d)) for d in incoming_dirs]
        self._folder_for_name = folder_for_name
        self._poll = poll_seconds
        #: path -> (size, mtime) 上一次看到的签名，用于判断文件是否已写完
        self._seen: dict = {}

    @property
    def watch_dirs(self):
        return tuple(str(d) for d in self._dirs)

    async def ping(self) -> bool:
        try:
            import asyncio as _a

            rows = await _a.to_thread(self._vd_rows)
            return bool(rows) or any(d.is_dir() for d in self._dirs)
        except Exception:  # noqa: BLE001
            return any(d.is_dir() for d in self._dirs)

    def _vd_rows(self):
        # 延迟 import，避免循环依赖
        from .routers.up import _mld_vd_rows

        return _mld_vd_rows()

    def _stable(self, path: Path) -> bool:
        """文件连续两次扫描大小/时间不变，才算写完。"""
        try:
            st = path.stat()
        except OSError:
            return False
        sig = (st.st_size, int(st.st_mtime))
        prev = self._seen.get(str(path))
        self._seen[str(path)] = sig
        return prev == sig

    async def list_completed(self) -> List[CompletedFile]:
        out: List[CompletedFile] = []
        for d in self._dirs:
            if not d.is_dir():
                continue
            for entry in sorted(d.iterdir()):
                if not entry.is_file() or entry.name.startswith("."):
                    continue
                # 跳过 mldonkey 的临时分片
                if entry.name.startswith("urn_ed2k_"):
                    continue
                if not self._stable(entry):
                    continue           # 还在写，下一轮再看
                try:
                    size = entry.stat().st_size
                except OSError:
                    continue
                if size <= 0:
                    continue
                folder = None
                try:
                    fid = self._folder_for_name(entry.name)
                    folder = fid
                except Exception:  # noqa: BLE001
                    folder = None
                out.append(CompletedFile(entry, size, entry.name, folder))
                self._seen.pop(str(entry), None)
        return out

    async def resolve_files(self, ident: str) -> List[CompletedFile]:
        p = Path(ident)
        if p.is_file() and not p.name.startswith("urn_ed2k_"):
            try:
                size = p.stat().st_size
            except OSError:
                return []
            folder = None
            try:
                folder = self._folder_for_name(p.name)
            except Exception:  # noqa: BLE001
                folder = None
            return [CompletedFile(p, size, p.name, folder)]
        return []


#: 全局注册表，由 up.py 在启动时填充
DOWNLOADERS: dict = {}


def register(dl: Downloader):
    DOWNLOADERS[dl.name] = dl
    return dl


def get(name: str) -> Optional[Downloader]:
    return DOWNLOADERS.get(name)


def all_downloaders() -> List[Downloader]:
    return list(DOWNLOADERS.values())
