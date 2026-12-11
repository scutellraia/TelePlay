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
import re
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


class TaskProgress:
    """一个「正在下载」任务的进度快照，供停滞淘汰循环比对。

    只表示真正占用下载位的任务；排队等待的任务不进入这个结构，
    否则一个排了 50 个任务的队列会被误判为全部停滞。
    """

    __slots__ = ("task_id", "name", "done", "total", "link", "elapsed", "source")

    def __init__(self, task_id, name, done, total=0, link="", elapsed=0, source=""):
        self.task_id = str(task_id)
        self.name = name or ""
        self.done = int(done or 0)
        self.total = int(total or 0)
        self.link = link or ""
        self.elapsed = int(elapsed or 0)
        self.source = source or ""

    @property
    def percent(self):
        if not self.total:
            return 0.0
        return round(self.done * 100.0 / self.total, 1)

    def to_dict(self):
        return {
            "task_id": self.task_id,
            "name": self.name,
            "done": self.done,
            "total": self.total,
            "percent": self.percent,
            "link": self.link,
            "elapsed": self.elapsed,
            "source": self.source,
        }

    def __repr__(self):
        return "TaskProgress(%r, %s, %d/%d)" % (
            self.name, self.task_id, self.done, self.total)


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

    # ---- 停滞淘汰（可选能力）------------------------------------------
    # 新下载器只要实现下面三个方法就能自动获得停滞淘汰，主循环里没有
    # 任何针对具体下载器的分支。不实现则默认「不支持」，循环会跳过它。

    def supports_stall(self) -> bool:
        """是否支持停滞检测。"""
        return False

    async def list_progress(self) -> List[TaskProgress]:
        """列出**真正正在下载**的任务（排队等待的不算）。

        返回空列表表示当前没有任务在下，调用方不会据此判定停滞。
        """
        return []

    async def pause_task(self, task_id: str) -> bool:
        """暂停指定任务，让出下载位。返回是否成功。"""
        return False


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

    # ---- 停滞淘汰 -----------------------------------------------------

    def supports_stall(self) -> bool:
        return True

    async def list_progress(self) -> List[TaskProgress]:
        """aria2 的下载位任务就是 tellActive 返回的那些。

        tellWaiting/tellStopped 都是排队或已结束的任务，一律不算，
        否则等待中的队列会被误判为停滞。
        """
        out: List[TaskProgress] = []
        try:
            active = await self._call("aria2.tellActive") or []
        except Exception as exc:  # noqa: BLE001
            logger.debug("aria2 tellActive failed: %s", exc)
            return out
        for task in active:
            gid = task.get("gid") or ""
            if not gid:
                continue
            total = int(task.get("totalLength") or 0)
            done = int(task.get("completedLength") or 0)
            if not total:
                total = done
            name = ""
            link = task.get("magnetUri") or ""
            files = task.get("files") or []
            for item in files:
                path = (item.get("path") or "").strip()
                if path:
                    name = os.path.basename(path)
                    break
            if not name:
                info = task.get("bittorrent") or {}
                name = (info.get("info") or {}).get("name") or gid
            if not link:
                for item in files:
                    u = (item.get("uris") or [])
                    if u:
                        link = (u[0] or {}).get("uri") or ""
                        if link:
                            break
            out.append(TaskProgress(
                task_id=gid, name=name, done=done, total=total,
                link=link, source=self.name,
            ))
        return out

    async def pause_task(self, task_id: str) -> bool:
        for method in ("aria2.forcePause", "aria2.pause"):
            try:
                await self._call(method, [task_id])
                return True
            except Exception as exc:  # noqa: BLE001
                logger.debug("%s(%s) failed: %s", method, task_id, exc)
        return False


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

    # ---- 停滞淘汰 -----------------------------------------------------

    def supports_stall(self) -> bool:
        return True

    @staticmethod
    def _skip_token(token: str) -> str:
        """判断某行是否该排除在停滞判定之外，返回原因（空串表示要判定）。

        mldonkey 的速率列会写三种非数字内容，含义完全不同：
        - `Queued`：还没轮到下载位（并发上限挤出去的，进度仍保留）；
        - `Paused`：被「手动」暂停的任务，用户主动停的；
        - `-`/`0`：任务在下载位但当前没流量 —— 这正是「卡死」的形态，
          必须留下来判定，不能排除。
        """
        t = (token or "").strip().lower()
        if t == "queued":
            return "queued"
        if t == "paused":
            return "paused"
        return ""

    @staticmethod
    def _is_queued(token: str) -> bool:
        return MldonkeyDownloader._skip_token(token) == "queued"

    def _vd_raw(self, command: str) -> str:
        from .routers.up import _mld_cmd, _mld_strip_ansi

        return _mld_strip_ansi(_mld_cmd(command))

    def _vd_detail(self, num: int):
        """用 `vd <num>` 拿单个任务的精确 Total/Partial 与真实文件名。

        `vd` 列表里的 Done 只到 0.1 精度（如 4.7gb），不能用来判断
        「涨了哪怕 1 字节」。`vd <num>` 的 Total/Partial 是精确整数。
        """
        raw = self._vd_raw("vd %d" % num)
        total = partial = 0
        real = ""
        md4 = ""
        lines = raw.splitlines()
        for idx, line in enumerate(lines):
            t = line.strip()
            m = re.match(r"^Total\s+(\d+)$", t)
            if m:
                total = int(m.group(1))
                continue
            m = re.match(r"^Partial\s+(\d+)$", t)
            if m:
                partial = int(m.group(1))
                continue
            m = re.match(r"^urn:ed2k:([0-9A-Fa-f]{32})$", t)
            if m:
                md4 = m.group(1).upper()
                continue
            # 任务名是 [Donkey  N] 之后的第一个非空行
            if not real and idx > 0 and lines[idx - 1].strip().startswith("[Donkey") and t:
                real = t
        link = ""
        if real and total and md4:
            link = "ed2k://|file|%s|%d|%s|/" % (real, total, md4)
        return total, partial, real, link

    async def list_progress(self) -> List[TaskProgress]:
        """只返回真正占用下载位、且用户没手动暂停的 ed2k 任务。

        排除两类：
        - `Queued`：并发上限挤出去、还没轮到下载位的（进度保留，非停滞）；
        - `Paused`：用户手动暂停的，不该由我们再去「淘汰」一次。
        保留 `-`/`0`：这类仍在下载位却没流量，正是要淘汰的卡死任务。
        """
        import asyncio as _a

        rows = await _a.to_thread(self._vd_rows)
        out: List[TaskProgress] = []
        for row in rows:
            if self._skip_token(row.get("rate_raw", "")):
                continue
            if row.get("state") == "P":
                continue          # 已暂停的不用再管
            num = int(row["num"])
            try:
                total, partial, _real, link = await _a.to_thread(
                    self._vd_detail, num)
            except Exception as exc:  # noqa: BLE001
                logger.debug("vd %d detail failed: %s", num, exc)
                continue
            if not total:
                total = int(row.get("total") or 0)
            if not partial:
                partial = int(row.get("done") or 0)
            out.append(TaskProgress(
                task_id="ed2k:%d" % num, name=row.get("name") or "",
                done=partial, total=total, link=link, source=self.name,
            ))
        return out

    async def pause_task(self, task_id: str) -> bool:
        import asyncio as _a

        try:
            num = int(str(task_id).split(":")[-1])
        except (TypeError, ValueError):
            return False
        try:
            from .routers.up import _mld_cmd

            await _a.to_thread(_mld_cmd, "pause %d" % num)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("pause ed2k %d failed: %s", num, exc)
            return False


#: 全局注册表，由 up.py 在启动时填充
DOWNLOADERS: dict = {}


def register(dl: Downloader):
    DOWNLOADERS[dl.name] = dl
    return dl


def get(name: str) -> Optional[Downloader]:
    return DOWNLOADERS.get(name)


def all_downloaders() -> List[Downloader]:
    return list(DOWNLOADERS.values())
