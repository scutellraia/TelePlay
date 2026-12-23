"""Upload / download hub mounted at /up.

Auth is standalone: a password (plus a security question) stored hashed in
/app/session, with server side session tokens. The main site's JWT is not used.

Routes:
  GET  /up                              -> page
  ---- auth ----
  GET  /up/api/auth/status              -> configured / authenticated / question
  POST /up/api/auth/setup               -> first run: password + question + answer
  POST /up/api/auth/login               -> password -> session token
  POST /up/api/auth/logout              -> drop session
  POST /up/api/auth/change              -> old password + answer -> new password
  POST /up/api/auth/reset               -> answer -> new password
  ---- data (session required) ----
  GET  /up/api/status                   -> aria2 + disk
  GET  /up/api/server                   -> host metrics (cpu/mem/disk/net/...)
  POST /up/api/torrent                  -> add magnet/url
  GET  /up/api/tasks                    -> aria2 tasks
  POST /up/api/task/{gid}/{action}       -> pause/unpause/remove/forget
  POST /up/api/upload                   -> upload local file -> telegram -> delete
  GET  /up/api/processed                -> recently pushed files
  GET/POST /up/api/settings             -> reconcile interval
  ---- aria2 hook ----
  POST /up/api/hooks/complete
"""

from datetime import datetime, timedelta
import urllib.request
import socket
import asyncio
import hashlib
import json
import logging
import os
import re
from urllib.parse import quote
import shutil
import time
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse

from .. import hash_sync, up_auth
from ..config import get_settings
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import async_session, get_db
from ..models import File as StoredFile, Folder
from ..tg_upload import resolve_db_user, sha256_of_file, upload_file_auto, upload_path_to_telegram

logger = logging.getLogger(__name__)
router = APIRouter()
settings = get_settings()

ARIA2_RPC_URL = os.environ.get("ARIA2_RPC_URL", "http://aria2:6800/jsonrpc")

# ---- ed2k / mldonkey ----
MLDONKEY_URL = os.environ.get("MLDONKEY_URL", "http://mldonkey:4080/mldonkey")
ED2K_DONE_DIR = Path(os.environ.get("ED2K_DONE_DIR", "/downloads/ed2k/done"))
ED2K_TEMP_DIR = Path(os.environ.get("ED2K_TEMP_DIR", "/downloads/ed2k/incoming/temp"))
ED2K_INCOMING_DIR = Path(os.environ.get("ED2K_INCOMING_DIR", "/downloads/ed2k/incoming/files"))
ED2K_POLL_SECONDS = int(os.environ.get("ED2K_POLL_SECONDS", "20"))
# 下载器兜底扫描间隔：钩子负责即时通知，扫描只做兜底，所以间隔可以很长
DOWNLOADER_SCAN_SECONDS = int(os.environ.get("DOWNLOADER_SCAN_SECONDS", str(8 * 3600)))
# 停滞淘汰：每 12 小时采样一次，与上一次采样相比一个字节都没涨的任务
# 就暂停让位。第一次采样只记快照，绝不暂停（否则重启后会误杀）。
STALL_CHECK_SECONDS = int(os.environ.get("STALL_CHECK_SECONDS", str(12 * 3600)))
STALL_FILE = Path(os.environ.get("STALL_FILE", "/app/session/up-stalled.json"))
ED2K_FOLDERS_FILE = Path(os.environ.get("ED2K_FOLDERS_FILE", "/app/session/ed2k-folders.json"))
ED2K_RE = re.compile(r"ed2k://\|file\|[^|]+\|\d+\|[0-9A-Fa-f]{32}\|/?", re.IGNORECASE)
ARIA2_RPC_SECRET = os.environ.get("ARIA2_RPC_SECRET", "")
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/downloads"))
UPLOAD_TMP_DIR = Path(os.environ.get("UPLOAD_TMP_DIR", "/tmp/tp-uploads"))

# Linux 单段文件名上限 255 字节；中文/日文每字符 3 字节，长标题很容易超限
_FILENAME_MAX_BYTES = int(os.environ.get("UP_TMP_NAME_MAX_BYTES", "200"))


def _fit_filename(name: str, max_bytes: int = 0) -> str:
    """生成落盘用的文件名：超长时截断正文并追加 8 位哈希，保留扩展名。"""
    limit = max_bytes or _FILENAME_MAX_BYTES
    raw = Path(name or "upload.bin").name or "upload.bin"
    if len(raw.encode("utf-8")) <= limit:
        return raw
    stem, dot, suffix = raw.rpartition(".")
    if not dot or len(suffix) > 16:
        stem, suffix, dot = raw, "", ""
    tag = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    tail = ("." + suffix) if dot else ""
    budget = limit - len(tag) - 1 - len(tail.encode("utf-8"))
    out, used = [], 0
    for ch in stem:
        b = len(ch.encode("utf-8"))
        if used + b > budget:
            break
        out.append(ch)
        used += b
    return ("".join(out).strip() or "file") + "-" + tag + tail

# 上传临时目录所在文件系统至少留出的剩余空间；低于等于该值就拒收新上传（507）
MIN_FREE_BYTES = int(os.environ.get("UP_MIN_FREE_BYTES", str(5 * 1024 ** 3)))
# 恢复上传时需要比阈值多出的余量，避免在阈值附近频繁暂停/恢复
RESUME_MARGIN_BYTES = int(os.environ.get("UP_RESUME_MARGIN_BYTES", str(1024 ** 3)))

# —— 服务端主动空间信号（≤5GiB 暂停、≥6GiB 继续）——
_SPACE_LOCK = asyncio.Lock()
_SPACE_STATE = {"paused": False, "free": 0, "version": 0}
_SPACE_WAITERS: set = set()
_SPACE_MONITOR_STARTED = False


def _space_snapshot() -> dict:
    return {
        "paused": _SPACE_STATE["paused"],
        "free": _SPACE_STATE["free"],
        "min_free": MIN_FREE_BYTES,
        "resume_at": MIN_FREE_BYTES + RESUME_MARGIN_BYTES,
        "version": _SPACE_STATE["version"],
    }


def _space_broadcast() -> None:
    """唤醒所有等待者（长轮询返回最新状态）。"""
    snap = _space_snapshot()
    for q in list(_SPACE_WAITERS):
        try:
            q.set_result(snap)
        except Exception:  # noqa: BLE001
            pass
    _SPACE_WAITERS.clear()


async def _space_monitor() -> None:
    """每 5 秒检查一次：到红线发暂停，回到恢复线发继续。"""
    global _SPACE_MONITOR_STARTED
    _SPACE_MONITOR_STARTED = True
    while True:
        try:
            free = _upload_free_bytes()
            paused = _SPACE_STATE["paused"]
            changed = False
            if not paused and free <= MIN_FREE_BYTES:
                _SPACE_STATE.update(paused=True, free=free)
                changed = True
                logger.warning("space signal: PAUSE (free=%d <= %d)", free, MIN_FREE_BYTES)
            elif paused and free >= MIN_FREE_BYTES + RESUME_MARGIN_BYTES:
                _SPACE_STATE.update(paused=False, free=free)
                changed = True
                logger.info("space signal: RESUME (free=%d >= %d)",
                            free, MIN_FREE_BYTES + RESUME_MARGIN_BYTES)
            else:
                _SPACE_STATE["free"] = free
            if changed:
                _SPACE_STATE["version"] += 1
                _space_broadcast()
        except Exception as exc:  # noqa: BLE001
            logger.debug("space monitor error: %s", exc)
        await asyncio.sleep(5)


def _ensure_space_monitor() -> None:
    if not _SPACE_MONITOR_STARTED:
        asyncio.ensure_future(_space_monitor())


def _upload_free_bytes() -> int:
    """上传临时目录所在文件系统的可用字节数。"""
    try:
        st = os.statvfs(str(UPLOAD_TMP_DIR))
        return int(st.f_bavail) * int(st.f_frsize)
    except OSError:
        try:
            return int(shutil.disk_usage(str(UPLOAD_TMP_DIR)).free)
        except OSError:
            return 0


def _ensure_upload_space() -> int:
    """空间不足时抛 507，前端据此自动暂停；返回当前可用字节数。"""
    free = _upload_free_bytes()
    if free <= MIN_FREE_BYTES:
        logger.warning("rejecting upload: free=%d <= min=%d", free, MIN_FREE_BYTES)
        raise HTTPException(
            status_code=507,
            detail={
                "message": "insufficient storage",
                "free": free,
                "min_free": MIN_FREE_BYTES,
            },
        )
    return free

STATE_FILE = Path(os.environ.get("UP_STATE_FILE", "/tmp/tp-up-state.json"))
STATUS_FILE = Path(os.environ.get("UP_STATUS_FILE", "/app/status/status.json"))
STATUS_MAX_AGE = int(os.environ.get("UP_STATUS_MAX_AGE", "30"))

# 0 = 不限制（只受磁盘可用空间约束）；需要时用 UP_MAX_UPLOAD_BYTES 覆盖
MAX_UPLOAD_BYTES = int(os.environ.get("UP_MAX_UPLOAD_BYTES", "0"))

DEFAULT_RECONCILE_SECONDS = int(os.environ.get("ARIA2_RECONCILE_SECONDS", "300"))
SETTINGS_FILE = Path(os.environ.get("UP_SETTINGS_FILE", "/app/session/up-settings.json"))
RECONCILE_CHOICES = [0, 60, 300, 600, 1800, 3600, 7200]
SYNC_CHOICES = [0,
                24 * 3600,        # 1 天
                3 * 24 * 3600,    # 3 天
                7 * 24 * 3600,    # 7 天
                15 * 24 * 3600,   # 15 天
                30 * 24 * 3600]   # 30 天
DEFAULT_SYNC_SECONDS = int(os.environ.get("UP_SYNC_SECONDS", "3600"))
UP_HOOK_SECRET = os.environ.get("UP_HOOK_SECRET", "")

_processed_gids = {}

_active_uploads = set()
UPLOAD_STALE_SECONDS = int(os.environ.get("UP_UPLOAD_STALE_SECONDS", "3600"))


def _sweep_tmp_uploads():
    """Remove orphaned temp uploads left by cancelled requests or restarts."""
    if not UPLOAD_TMP_DIR.is_dir():
        return 0
    cutoff = time.time() - UPLOAD_STALE_SECONDS
    removed = 0
    for path in UPLOAD_TMP_DIR.iterdir():
        try:
            if not path.is_file() or str(path) in _active_uploads:
                continue
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    if removed:
        logger.info("swept %d orphaned upload file(s)", removed)
    return removed


_poller_task = None


# ------------------------------------------------------------------ helpers
def _now():
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def load_settings():
    try:
        if SETTINGS_FILE.is_file():
            data = json.loads(SETTINGS_FILE.read_text() or "{}")
            if isinstance(data, dict):
                return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not read settings: %s", exc)
    return {}


def save_settings(data):
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(data, indent=2))
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not write settings: %s", exc)


def current_sync_seconds():
    try:
        value = int(load_settings().get("sync_interval_seconds", DEFAULT_SYNC_SECONDS))
    except Exception:  # noqa: BLE001
        value = DEFAULT_SYNC_SECONDS
    return max(0, min(value, 30 * 24 * 3600))


def current_reconcile_seconds():
    try:
        value = int(load_settings().get("reconcile_seconds", DEFAULT_RECONCILE_SECONDS))
    except Exception:  # noqa: BLE001
        value = DEFAULT_RECONCILE_SECONDS
    return max(0, min(value, 86400))


def _dir_size(path):
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except Exception:  # noqa: BLE001
        pass
    return total


def _token_from_headers(authorization, cookie_token):
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    elif cookie_token:
        token = cookie_token.strip()
    return token


def require_session(
    authorization: str = Header(default=None),
    x_up_token: str = Header(default=None),
):
    """Standalone session check for every data endpoint."""
    token = _token_from_headers(authorization, x_up_token)
    if not up_auth.check_session(token):
        raise HTTPException(status_code=401, detail="not authenticated")
    return token

def require_write_auth(
    authorization: str = Header(default=None),
    x_up_token: str = Header(default=None),
    x_api_key: str = Header(default=None),
):
    """Write endpoints accept either a browser session or a machine API key."""
    token = _token_from_headers(authorization, x_up_token)
    if up_auth.check_session(token):
        return token
    if x_api_key and up_auth.verify_api_key(x_api_key):
        return "apikey"
    raise HTTPException(status_code=401, detail="not authenticated")


# --------------------------------------------------------------- auth routes
@router.get("/api/auth/status")
async def auth_status(authorization: str = Header(default=None), x_up_token: str = Header(default=None)):
    token = _token_from_headers(authorization, x_up_token)
    configured = up_auth.is_configured()
    question = up_auth.load_auth().get("question") if configured else None
    return {
        "configured": configured,
        "authenticated": up_auth.check_session(token),
        "question": question,
    }


@router.post("/api/auth/setup")
async def auth_setup(payload: dict):
    if up_auth.is_configured():
        raise HTTPException(status_code=400, detail="already configured")
    body = payload or {}
    try:
        up_auth.setup(
            body.get("password") or "",
            body.get("question") or "",
            body.get("answer") or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    token, expires = up_auth.create_session()
    return {"ok": True, "token": token, "expires": expires}


@router.post("/api/auth/login")
async def auth_login(payload: dict):
    if not up_auth.is_configured():
        raise HTTPException(status_code=400, detail="password not configured yet")
    try:
        ok = up_auth.verify_password((payload or {}).get("password") or "")
    except ValueError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    if not ok:
        raise HTTPException(status_code=401, detail="wrong password")
    token, expires = up_auth.create_session()
    return {"ok": True, "token": token, "expires": expires}


@router.post("/api/auth/logout")
async def auth_logout(token: str = Depends(require_session)):
    up_auth.revoke_session(token)
    return {"ok": True}


@router.post("/api/auth/change")
async def auth_change(payload: dict, token: str = Depends(require_session)):
    body = payload or {}
    try:
        up_auth.change_password(
            body.get("old_password") or "",
            body.get("security_answer") or "",
            body.get("new_password") or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    new_token, expires = up_auth.create_session()
    return {"ok": True, "token": new_token, "expires": expires}


@router.post("/api/auth/reset")
async def auth_reset(payload: dict):
    if not up_auth.is_configured():
        raise HTTPException(status_code=400, detail="password not configured yet")
    body = payload or {}
    try:
        up_auth.reset_password(body.get("security_answer") or "", body.get("new_password") or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}




DEFAULT_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker1.bt.moack.co.kr:80/announce",
    "https://tracker.tamersunion.org:443/announce",
]


def _magnet_from_hash(info_hash):
    """Build a magnet that already carries public trackers."""
    base = "magnet:?xt=urn:btih:" + info_hash
    for tr in DEFAULT_TRACKERS:
        base += "&tr=" + quote(tr, safe="")
    return base

MAGNET_RE = re.compile(r"magnet:\?[A-Za-z0-9:/?&=#._~%+\-]+", re.IGNORECASE)
HASH40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
HASH32_RE = re.compile(r"^[A-Za-z2-7]{32}$")


def _extract_targets(raw):
    """从整段文本里挖出所有链接：ed2k、magnet、http(s) 与裸 info hash。

    允许一条消息里混着中文、标点、换行，也允许同时出现多种类型；
    返回值按「ed2k 在前、其它在后」排列，调用方按前缀分流。
    """
    text = (raw or "").strip()
    if not text:
        return []

    out = []
    seen = set()

    def add(value):
        value = (value or "").strip()
        if value and value not in seen:
            seen.add(value)
            out.append(value)

    # 1) ed2k：先按标准格式找；找不到再按空格/换行切块兜底（兼容全角或异常字符）
    for m in ED2K_RE.findall(text):
        add(m.rstrip(")。，,;；、]）"))
    if "ed2k://" in text.lower():
        for chunk in re.split(r"[\s\u3000]+", text):
            if chunk.lower().startswith("ed2k://"):
                add(chunk)

    # 2) magnet
    for m in MAGNET_RE.findall(text):
        add(m.rstrip(")。，,;；、]）"))

    # 3) http(s)
    for m in re.findall(r"https?://[A-Za-z0-9:/?&=#._~%+\-]+", text):
        add(m.rstrip(")。，,;；、]）"))

    # 4) 裸 40 位 info hash（转成带 tracker 的 magnet）
    if not out:
        for h in re.findall(r"\b[0-9a-fA-F]{40}\b", text):
            add(_magnet_from_hash(h.lower()))

    # 5) 都没有时按单条链接处理
    if not out:
        single = _normalize_magnet(text)
        if single:
            add(single)

    return out


def _normalize_magnet(raw):
    """Accept a bare info hash as well as a full magnet / http(s) link."""
    value = (raw or "").strip()
    if not value:
        return ""
    if HASH40_RE.match(value):
        return _magnet_from_hash(value.lower())
    if HASH32_RE.match(value) and re.search(r"[G-Zg-z]", value):
        return _magnet_from_hash(value.upper())
    return value


# ---------------------------------------------------- torrent target folders
TORRENT_FOLDER_FILE = Path(os.environ.get("UP_TORRENT_FOLDERS_FILE", "/app/session/up-torrent-folders.json"))


def _load_torrent_folders():
    try:
        if TORRENT_FOLDER_FILE.is_file():
            data = json.loads(TORRENT_FOLDER_FILE.read_text() or "{}")
            if isinstance(data, dict):
                return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot read torrent folders: %s", exc)
    return {}


def _save_torrent_folders(data):
    try:
        TORRENT_FOLDER_FILE.parent.mkdir(parents=True, exist_ok=True)
        TORRENT_FOLDER_FILE.write_text(json.dumps(data))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot write torrent folders: %s", exc)


def _remember_torrent_folder(gid, folder_id):
    if not gid:
        return
    data = _load_torrent_folders()
    if folder_id:
        data[str(gid)] = int(folder_id)
    else:
        data.pop(str(gid), None)
    _save_torrent_folders(data)


def _forget_torrent_folder(gid):
    data = _load_torrent_folders()
    if data.pop(str(gid), None) is not None:
        _save_torrent_folders(data)


def _torrent_folder_id(gid):
    """Folder id remembered for a gid, or None."""
    try:
        value = _load_torrent_folders().get(str(gid))
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------ live upload view
def _idle_state():
    return {
        "active": False, "name": "", "size": 0, "done": 0, "percent": 0,
        "speed": 0, "folder": "", "started": None, "parts": 1,
    }


# Two independent lanes so a 5 GB video never blocks a stream of small images.
LANES = ("small", "big")
# sha256 -> queue key for uploads that are queued but not yet stored
_inflight_hashes = {}
LANE_SPLIT_BYTES = int(os.environ.get("UP_LANE_SPLIT_BYTES", str(300 * 1024 * 1024)))

_upload_states = {lane: _idle_state() for lane in LANES}
_speed_refs = {lane: {"t": 0.0, "b": 0} for lane in LANES}
_queue_view = []


def _lane_for_size(size):
    try:
        return "big" if int(size or 0) > LANE_SPLIT_BYTES else "small"
    except (TypeError, ValueError):
        return "small"


class UploadCancelled(Exception):
    """Raised inside the progress callback to abort a running upload."""


_upload_stop = {"small": False, "big": False}


def _reset_stop(lane):
    _upload_stop[lane] = False


def _start_active(lane, name, size, folder, parts=1):
    _reset_stop(lane)
    now = time.time()
    _upload_states[lane].update({
        "active": True, "name": name, "size": int(size or 0), "done": 0,
        "percent": 0, "speed": 0, "folder": folder or "根目录",
        "started": _now(), "parts": parts, "lane": lane,
    })
    _speed_refs[lane]["t"] = now
    _speed_refs[lane]["b"] = 0


def _track_progress(lane, current, total):
    if _upload_stop.get(lane):
        raise UploadCancelled("stopped by user")
    state = _upload_states[lane]
    ref = _speed_refs[lane]
    now = time.time()
    current = int(current or 0)
    total = int(total or state.get("size") or 0)
    state["done"] = current
    if total:
        state["size"] = total
        state["percent"] = round(min(100.0, current * 100.0 / total), 1)
    dt = now - ref["t"]
    if dt >= 0.5 and current >= ref["b"]:
        instant = (current - ref["b"]) / dt
        previous = state.get("speed") or 0
        state["speed"] = int(previous * 0.5 + instant * 0.5) if previous else int(instant)
        ref["t"] = now
        ref["b"] = current


def _stop_active(lane):
    _upload_states[lane].update(_idle_state())


async def _folder_name_by_id(folder_id):
    if not folder_id:
        return "根目录"
    try:
        async with async_session() as db:
            row = await db.execute(select(Folder).where(Folder.id == folder_id))
            folder = row.scalar_one_or_none()
            return folder.name if folder else "#%d" % folder_id
    except Exception as exc:  # noqa: BLE001
        logger.debug("folder name lookup failed: %s", exc)
        return "#%d" % folder_id


async def _folder_name_for_gid(gid):
    return await _folder_name_by_id(await _folder_for_gid(gid))


def _queued_entry(gid):
    for item in _queue_view:
        if item.get("gid") == str(gid):
            return item
    return None


def _drop_queue_view(gid):
    """Remove every entry for this gid (the hook and the poller may both queue it)."""
    _queue_view[:] = [i for i in _queue_view if i.get("gid") != str(gid)]


def _propagate_torrent_folder(gid, task):
    """Copy the chosen folder from a metadata gid to its real download gids.

    A magnet runs twice in aria2: the metadata stub keeps the gid returned when
    the task was added, then the actual download gets a brand new gid. Without
    this the folder choice would be lost for everything downloaded via magnet.
    """
    children = (task or {}).get("followedBy") or []
    if not children:
        return []
    folder_id = _torrent_folder_id(gid)
    if not folder_id:
        return []
    inherited = []
    for child in children:
        child_gid = child if isinstance(child, str) else (child or {}).get("gid")
        if not child_gid or child_gid == gid:
            continue
        _remember_torrent_folder(child_gid, folder_id)
        inherited.append(str(child_gid))
    if inherited:
        logger.info(
            "folder %s inherited from gid %s to %s", folder_id, gid, ",".join(inherited)
        )
    return inherited


async def _folder_for_gid(gid):
    """Per task folder, else the global default, else root (None)."""
    remembered = _torrent_folder_id(gid)
    if remembered:
        return remembered

    # A magnet's real download has its own gid; if it finished before the
    # metadata item was processed, walk up "following" to find the folder that
    # was chosen when the task was added.
    try:
        link = await aria2_call("aria2.tellStatus", [gid, ["following", "followedBy"]])
    except Exception as exc:  # noqa: BLE001
        logger.debug("tellStatus(following) failed for %s: %s", gid, exc)
        link = None
    if link:
        parent = link.get("following")
        if parent:
            inherited = _torrent_folder_id(parent)
            if inherited:
                _remember_torrent_folder(gid, inherited)
                logger.info("folder %s adopted from parent gid %s", inherited, parent)
                return inherited
        _propagate_torrent_folder(gid, link)

    spec = load_settings().get("aria2_folder")
    if not spec:
        return None
    async with async_session() as db:
        try:
            return await _resolve_folder_id(db, spec, False)
        except HTTPException:
            logger.warning("aria2 default folder %r not found, uploading to root", spec)
            return None


# ------------------------------------------------------------- aria2 client
def _load_ed2k_folders():
    try:
        if ED2K_FOLDERS_FILE.is_file():
            return json.loads(ED2K_FOLDERS_FILE.read_text(encoding="utf-8") or "{}")
    except Exception:  # noqa: BLE001
        pass
    return {}


def _remember_ed2k_folder(name, folder_id):
    data = _load_ed2k_folders()
    if name:
        data[name] = folder_id
        # 只保留最近 500 条，避免无限增长
        if len(data) > 500:
            for key in list(data.keys())[: len(data) - 500]:
                data.pop(key, None)
    try:
        ED2K_FOLDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        ED2K_FOLDERS_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:  # noqa: BLE001
        logger.warning("cannot save ed2k folder map: %s", exc)


def _ed2k_folder_for(name):
    data = _load_ed2k_folders()
    value = data.get(name)
    if value in (None, ""):
        spec = (load_settings().get("aria2_folder") or "").strip()
        return int(spec) if spec.isdigit() else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def mldonkey_call(command):
    """向 mldonkey 的 Web 接口发一条控制台命令。"""
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
        resp = await client.get(MLDONKEY_URL + "/submit", params={"q": command})
        if resp.status_code >= 400:
            raise RuntimeError("mldonkey HTTP %d" % resp.status_code)
        return resp.text


async def _ed2k_upload_loop():
    """监听 mldonkey 的完成目录：稳定后移入下载目录并排入上传队列。"""
    # 和 aria2 一样「按需自愈」：清理任务可能删掉空目录，这里每轮补齐
    for _d in (ED2K_TEMP_DIR, ED2K_INCOMING_DIR, ED2K_DONE_DIR):
        try:
            _d.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # noqa: BLE001
            logger.debug("cannot ensure %s: %s", _d, exc)
    seen = {}
    logger.info("ed2k watcher started (dir=%s, every %ss)", ED2K_DONE_DIR, ED2K_POLL_SECONDS)
    while True:
        try:
            for entry in sorted(ED2K_DONE_DIR.iterdir()):
                if not entry.is_file() or entry.name.startswith("."):
                    continue
                st = entry.stat()
                sig = (st.st_size, int(st.st_mtime))
                if st.st_size <= 0:
                    seen[entry.name] = sig
                    continue
                if seen.get(entry.name) != sig:
                    seen[entry.name] = sig      # 还在写，等下一轮
                    continue
                folder_id = _ed2k_folder_for(entry.name)
                dest = DOWNLOAD_DIR / entry.name
                try:
                    if dest.exists():
                        dest = DOWNLOAD_DIR / (entry.stem + "-" + str(int(time.time())) + entry.suffix)
                    entry.replace(dest)
                except OSError as exc:  # noqa: BLE001
                    logger.warning("ed2k move failed for %s: %s", entry.name, exc)
                    continue
                logger.info("ed2k download finished: %s (%.1f MB) -> upload queue", entry.name, st.st_size / 1048576.0)
                seen.pop(entry.name, None)
                try:
                    await enqueue_file_upload(dest, folder_id, st.st_size, display_name=entry.name)
                except Exception as exc:  # noqa: BLE001
                    logger.error("ed2k enqueue failed for %s: %s", entry.name, exc)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ed2k watcher error: %s", exc)
        await asyncio.sleep(ED2K_POLL_SECONDS)


# ---------------- 下载器适配层（aria2 / mldonkey） ----------------
# 2026-12-10 事故后重构：不再让 mldonkey 依赖「回调脚本搬文件」，
# 而是和 aria2 一样——完成文件留在后端能读到的目录，由统一循环扫描入队。
from ..downloaders import (  # noqa: E402
    Aria2Downloader, CompletedFile, MldonkeyDownloader, all_downloaders, get as get_downloader, register,
)


def _init_downloaders():
    """注册所有下载器（幂等）。"""
    from ..downloaders import DOWNLOADERS

    if DOWNLOADERS:
        return
    register(Aria2Downloader(aria2_call, _will_upload, _is_metadata_task))
    register(MldonkeyDownloader(
        incoming_dirs=(ED2K_INCOMING_DIR, ED2K_DONE_DIR),
        folder_for_name=_ed2k_folder_for,
        poll_seconds=ED2K_POLL_SECONDS,
    ))
    logger.info("downloader adapters registered: %s", list(DOWNLOADERS))


async def scan_downloaders():
    """统一扫描：所有下载器「已完成但未上传」的文件入队。"""
    _init_downloaders()
    total = 0
    for dl in all_downloaders():
        try:
            files = await dl.list_completed()
        except Exception as exc:  # noqa: BLE001
            logger.debug("scan %s failed: %s", dl.name, exc)
            continue
        for cf in files:
            try:
                key = await enqueue_file_upload(
                    cf.path, cf.folder_hint, cf.size, display_name=cf.name
                )
                if key:
                    total += 1
                    logger.info("%s finished: %s (%.1f MB) -> upload queue",
                                dl.name, cf.name, cf.size / 1048576.0)
            except Exception as exc:  # noqa: BLE001
                logger.error("%s enqueue failed for %s: %s", dl.name, cf.name, exc)
    return total


async def _downloader_scan_loop():
    """统一扫描循环：定期让所有下载器报告「已完成未上传」的文件并入队。

    这是 aria2 reconcile 的通用版本——新增下载器无需再写专门的搬运循环。
    """
    _init_downloaders()
    interval = max(10, DOWNLOADER_SCAN_SECONDS)
    logger.info("downloader scan loop started (every %ss, sources=%s)",
                interval, [d.name for d in all_downloaders()])
    while True:
        try:
            n = await scan_downloaders()
            if n:
                logger.info("downloader scan queued %d file(s)", n)
        except Exception as exc:  # noqa: BLE001
            logger.debug("downloader scan error: %s", exc)
        await asyncio.sleep(interval)


# ---------------- 停滞淘汰 ----------------
# 每 12 小时采样一次：把本次采样和上一次采样比对，一个字节都没涨的任务
# 暂停让位。只统计「真正占用下载位」的任务——排队中的任务还没轮到，
# 把它们算进来会让整个等待队列被误判为停滞。
#
# 新增下载器只要实现 downloaders.Downloader 里的 supports_stall /
# list_progress / pause_task，就会自动纳入淘汰，本文件不需要任何改动。


def _load_stalled() -> list:
    try:
        data = json.loads(STALL_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save_stalled(items: list):
    try:
        STALL_FILE.parent.mkdir(parents=True, exist_ok=True)
        STALL_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot save stall list: %s", exc)


def _stall_snapshot_file() -> Path:
    return STALL_FILE.with_name(STALL_FILE.stem + "-snapshot.json")


def _load_snapshot() -> dict:
    try:
        data = json.loads(_stall_snapshot_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_snapshot(data: dict):
    try:
        p = _stall_snapshot_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot save stall snapshot: %s", exc)


async def check_stalled_tasks(apply: bool = True):
    """采样一次并比对上一次采样。

    只有在「上一次采样距今已满一个检测周期」时才允许淘汰，否则只更新
    快照。否则进程重启会用几分钟前的快照立刻淘汰任务，违背 12 小时的
    前提。

    返回 {"checked": 本轮样本数, "stalled": [判定停滞的],
          "first_run": bool, "age": 上次采样距今秒数}
    """
    _init_downloaders()
    snap = _load_snapshot()
    prev_at = int(snap.pop("_sampled_at", 0) or 0)
    prev = snap
    now = int(time.time())
    interval = max(60, STALL_CHECK_SECONDS)
    age = (now - prev_at) if prev_at else 0
    # 快照不够老或不存在 → 本轮只记快照，绝不暂停
    mature = bool(prev_at) and age >= interval
    do_pause = bool(apply) and mature

    samples = []
    for dl in all_downloaders():
        if not dl.supports_stall():
            continue
        try:
            items = await dl.list_progress()
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s list_progress failed: %s", dl.name, exc)
            continue
        for it in items:
            samples.append(it)

    key = lambda it: "%s|%s" % (it.source, it.task_id)
    fresh: dict = {}
    stalled: list = []
    first_run = not prev_at

    for it in samples:
        k = key(it)
        old = prev.get(k)
        fresh[k] = {
            "done": it.done, "total": it.total, "name": it.name,
            "link": it.link, "source": it.source, "task_id": it.task_id,
            "first_seen": (old or {}).get("first_seen", now),
            "last_seen": now,
        }
        if old is None:
            continue                       # 第一次见到：只记快照，绝不暂停
        if it.done > int(old.get("done") or 0):
            continue                       # 有增长，正常
        # 一个字节都没涨 —— 记为停滞候选
        try:
            ok = bool(await dl.pause_task(it.task_id)) if do_pause else False
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s pause %s failed: %s", it.source, it.task_id, exc)
            ok = False
        entry = it.to_dict()
        entry["prev_done"] = int(old.get("done") or 0)
        entry["first_seen"] = int((old or {}).get("first_seen") or now)
        entry["last_seen"] = now
        entry["elapsed"] = max(0, now - int(entry["first_seen"]))
        entry["evicted_at"] = now
        entry["paused"] = ok
        stalled.append(entry)

    fresh["_sampled_at"] = now
    _save_snapshot(fresh)

    if stalled and do_pause:
        kept = _load_stalled()
        seen = {(x.get("source"), x.get("task_id")) for x in kept}
        for e in stalled:
            if (e.get("source"), e.get("task_id")) in seen:
                continue
            kept.append(e)
        _save_stalled(kept)
        for e in stalled:
            logger.info("stall evict: %s %s stopped at %d/%d bytes (0 growth over %ds)",
                        e.get("source"), e.get("name"), e.get("done", 0),
                        e.get("total", 0), age)

    return {"checked": len(samples), "stalled": stalled,
            "first_run": first_run, "age": age, "paused_applied": do_pause}

    return {"checked": len(samples), "stalled": stalled, "first_run": first_run}


async def _stall_loop():
    """每 STALL_CHECK_SECONDS 采样一次，比对上次结果淘汰停滞任务。

    启动后先立刻采一次样：第一次只记快照不暂停，这样重启不会误杀任务，
    而且 12 小时后就能第一次真正判定，不用白等一轮。
    """
    _init_downloaders()
    interval = max(60, STALL_CHECK_SECONDS)
    logger.info("stall-check loop started (every %ss, sources=%s)",
                interval, [d.name for d in all_downloaders() if d.supports_stall()])
    first = True
    while True:
        if not first:
            await asyncio.sleep(interval)
        first = False
        try:
            res = await check_stalled_tasks()
            logger.info("stall-check: %d downloading, %d evicted%s",
                        res["checked"], len(res["stalled"]),
                        " (first sample, snapshot only)" if res["first_run"] else "")
        except Exception as exc:  # noqa: BLE001
            logger.warning("stall-check error: %s", exc)


async def aria2_call(method, params=None):
    payload = {"jsonrpc": "2.0", "id": "teleplay-up", "method": method}
    call_params = []
    if ARIA2_RPC_SECRET:
        call_params.append("token:" + ARIA2_RPC_SECRET)
    call_params.extend(params or [])
    payload["params"] = call_params
    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(ARIA2_RPC_URL, json=payload)
        data = resp.json()
    if data.get("error"):
        raise RuntimeError(str(data["error"]))
    return data.get("result")


# ------------------------------------------------------- completion worker
def _load_state():
    global _processed_gids
    try:
        if STATE_FILE.is_file():
            _processed_gids = json.loads(STATE_FILE.read_text() or "{}")
    except Exception:  # noqa: BLE001
        _processed_gids = {}


def _save_state():
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(_processed_gids))
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------- failed upload store
FAILED_FILE = Path(os.environ.get("UP_FAILED_FILE", "/app/session/up-failed.json"))
FAILED_MAX = 100


def _load_failed():
    try:
        if FAILED_FILE.is_file():
            data = json.loads(FAILED_FILE.read_text() or "[]")
            if isinstance(data, list):
                return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot read failed list: %s", exc)
    return []


def _save_failed(items):
    try:
        FAILED_FILE.parent.mkdir(parents=True, exist_ok=True)
        FAILED_FILE.write_text(json.dumps(items[:FAILED_MAX], indent=2))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot write failed list: %s", exc)


def _record_failure(path, error, gid=None, folder_id=None):
    """Keep a failed upload in the retry list (the file itself is left on disk)."""
    p = Path(str(path))
    entry = {
        "id": "%d-%d" % (int(time.time()), abs(hash(str(p))) % 100000),
        "path": str(p),
        "name": p.name,
        "size": p.stat().st_size if p.is_file() else 0,
        "error": str(error)[:300],
        "time": _now(),
        "gid": gid,
        "folder_id": folder_id,
    }
    items = [i for i in _load_failed() if i.get("path") != str(p)]
    items.insert(0, entry)
    _save_failed(items)
    logger.warning("kept failed upload for retry: %s", p.name)
    return entry


def _drop_failure(entry_id):
    items = _load_failed()
    kept = [i for i in items if i.get("id") != entry_id]
    if len(kept) == len(items):
        return None
    removed = [i for i in items if i.get("id") == entry_id][0]
    _save_failed(kept)
    return removed


PADDING_FILE_RE = re.compile(r"_+padding_file_\d+_+", re.IGNORECASE)

# Files that torrent authors add for advertising: never worth storing.
JUNK_EXT_ALWAYS = {".html", ".htm", ".url", ".lnk", ".mht", ".mhtml"}
JUNK_EXT_SMALL = {".txt", ".md", ".nfo", ".log"}
JUNK_SMALL_BYTES = 512 * 1024
JUNK_NAME_RE = re.compile(
    r"(扫码|最新情報|最新情报|網址發布|网址发布|发布器|加群|广告|廣告|sukebei|1024-APP)",
    re.IGNORECASE,
)


# Short advertising clips that torrent authors bundle with the real content:
#   "台湾uu美少女直播 20年信誉保证服务全球.mp4"  13.8 MB
#   "宇宙最丰富完整.mp4"                        25.8 MB
#   "社 區 最 新 情 報.mp4"                     15.1 MB
# The marker check ignores spaces and only applies to small files, so normal
# content that merely mentions 直播 (e.g. a 47 MB themed PDF) is kept.
AD_NAME_RE = re.compile(
    r"(最丰富|最豐富|最新情報|最新情报|信誉保证|信譽保證|服务全球|服務全球|"
    r"网址发布|網址發布|扫码下载|掃碼下載)",
    re.IGNORECASE,
)
AD_MAX_BYTES = 100 * 1024 * 1024


def _is_ad_clip(name, size=None):
    if size is not None and int(size) > AD_MAX_BYTES:
        return False
    compact = re.sub(r"\s+", "", str(name or ""))
    return bool(AD_NAME_RE.search(compact))


def _is_junk_name(name, size=None):
    """True for padding files, ad pages and other meaningless extras.

    Name markers only apply to small files: real videos are often named after
    the release site (odnbt.com@xxx.mp4, javdb.com@xxx.mp4) and must be kept.
    """
    raw = str(name or "")
    lower = raw.lower()
    ext = os.path.splitext(lower)[1]
    if PADDING_FILE_RE.search(raw):
        return True
    if ext in JUNK_EXT_ALWAYS:
        return True
    small = size is None or int(size) <= JUNK_SMALL_BYTES
    if ext in JUNK_EXT_SMALL and small:
        return True
    if small and JUNK_NAME_RE.search(raw):
        return True
    if _is_ad_clip(raw, size):
        return True
    return False


def _is_junk_upload(path):
    """Padding files, ad files and empty files must never reach telegram."""
    p = Path(str(path))
    try:
        size = p.stat().st_size
    except OSError:
        size = None
    if size == 0:
        return True
    return _is_junk_name(p.name, size)


ARIA2_MIN_VIDEO_BYTES = int(os.environ.get("UP_ARIA2_MIN_VIDEO_BYTES", str(30 * 1024 * 1024)))
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts",
                    ".m4v", ".webm", ".mpg", ".mpeg", ".rmvb", ".rm"}


def _is_aria2_small_video(path):
    """Torrent bundles almost always attach tiny ad clips as separate videos."""
    p = Path(str(path))
    try:
        size = p.stat().st_size
    except OSError:
        return False
    if size <= 0 or size >= ARIA2_MIN_VIDEO_BYTES:
        return False
    return p.suffix.lower() in VIDEO_EXTENSIONS


async def _upload_completed_task(task):
    gid = task.get("gid")
    files = task.get("files") or []
    paths = [Path(item.get("path") or "") for item in files]
    def _skip_aria2(path):
        """aria2 only: junk files plus videos below the ad-clip threshold."""
        return _is_junk_upload(path) or _is_aria2_small_video(path)

    # drop junk (and tiny ad videos) from disk, never upload them
    for item in files:
        candidate = Path(item.get("path") or "")
        if candidate.is_file() and _skip_aria2(candidate):
            reason = "junk" if _is_junk_upload(candidate) else "small video"
            try:
                candidate.unlink()
                logger.info("removed %s file %s", reason, candidate.name)
            except OSError:
                pass
    paths = [p for p in paths if p.is_file() and not _skip_aria2(p)]
    if not paths:
        _processed_gids[gid] = {"status": "no-file", "time": _now()}
        _save_state()
        return

    pushed, failed = [], []
    folder_name = await _folder_name_for_gid(gid)
    target_folder = await _folder_for_gid(gid)
    for candidate in paths:
        lane = _lane_for_size(candidate.stat().st_size)
        try:
            digest = None
            try:
                digest = sha256_of_file(candidate)
            except OSError:
                digest = None
            if digest:
                duplicate = await hash_sync.find_by_hash(digest)
                if duplicate is not None:
                    logger.info("skip duplicate %s (already id=%s)", candidate.name, duplicate.id)
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
                    pushed.append({
                        "path": str(candidate), "duplicate": True,
                        "existing_id": duplicate.id, "sha256": digest,
                    })
                    continue
            _start_active(lane, candidate.name, candidate.stat().st_size, folder_name)
            res = await upload_file_auto(
                str(candidate), folder_id=target_folder, delete_after=True,
                progress_cb=lambda cur, tot, _l=lane: _track_progress(_l, cur, tot),
            )
            pushed.append({
                "path": str(candidate),
                "parts": res["parts"],
                "file_ids": [f.get("id") for f in res["files"]],
                "name": (res["files"][0].get("file_name") if res["files"] else candidate.name),
            })
        except Exception as exc:  # noqa: BLE001
            logger.error("upload failed for %s: %s", candidate, exc)
            failed.append({"path": str(candidate), "error": str(exc)[:300]})
            _record_failure(candidate, exc, gid=gid, folder_id=target_folder)
        finally:
            _stop_active(lane)

    if not failed:
        try:
            await aria2_call("aria2.removeDownloadResult", [gid])
        except Exception as exc:  # noqa: BLE001
            logger.warning("removeDownloadResult failed for %s: %s", gid, exc)
        _forget_torrent_folder(gid)
        _processed_gids[gid] = {"status": "done", "time": _now(), "files": pushed}
    else:
        _processed_gids[gid] = {"status": "partial", "time": _now(), "files": pushed, "failed": failed}
    _save_state()


async def handle_gid(gid):
    if not gid or gid in _processed_gids:
        return {"ok": False, "reason": "already handled"}
    try:
        task = await aria2_call(
            "aria2.tellStatus",
            [gid, ["gid", "status", "files", "totalLength", "completedLength",
                   "followedBy", "following"]],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("tellStatus failed for %s: %s", gid, exc)
        return {"ok": False, "reason": "aria2 unavailable"}
    if not task:
        return {"ok": False, "reason": "not found"}
    _propagate_torrent_folder(gid, task)
    if task.get("status") != "complete":
        return {"ok": False, "reason": "not complete"}
    queued = await enqueue_upload(gid)
    return {"ok": True, "queued": queued}


async def poll_once():
    active = await aria2_call("aria2.tellActive") or []
    waiting = await aria2_call("aria2.tellWaiting", [0, 100]) or []
    stopped = await aria2_call("aria2.tellStopped", [0, 100]) or []
    for task in list(active) + list(waiting) + list(stopped):
        _propagate_torrent_folder(task.get("gid"), task)
        if task.get("status") != "complete":
            continue
        gid = task.get("gid")
        if not gid:
            continue
        await enqueue_upload(gid)


async def _reconcile_loop():
    _load_state()
    logger.info("aria2 reconcile loop started (rpc=%s)", ARIA2_RPC_URL)
    tick = 0
    sweep_tick = 0
    while True:
        await asyncio.sleep(5)
        sweep_tick += 5
        if sweep_tick >= 600:
            sweep_tick = 0
            try:
                _sweep_tmp_uploads()
            except Exception as exc:  # noqa: BLE001
                logger.debug("tmp sweep failed: %s", exc)
        interval = current_reconcile_seconds()
        if interval <= 0:
            tick = 0
            continue
        tick += 5
        if tick < interval:
            continue
        tick = 0
        try:
            await poll_once()
        except Exception as exc:  # noqa: BLE001
            logger.debug("aria2 reconcile failed: %s", exc)


_upload_queue = None
_queued_gids = set()
_queue_task = None
UPLOAD_QUEUE_RETRIES = int(os.environ.get("UP_QUEUE_RETRIES", "2"))


_queues = {lane: None for lane in LANES}
_queue_seq = 0


def _next_seq():
    global _queue_seq
    _queue_seq += 1
    return _queue_seq


def _get_queue(lane):
    if _queues.get(lane) is None:
        _queues[lane] = asyncio.Queue()
    return _queues[lane]


def _is_metadata_task(task):
    """True for the magnet metadata stub (no real files, nothing to upload)."""
    if not task:
        return False
    files = task.get("files") or []
    for f in files:
        name = os.path.basename(f.get("path") or "")
        if name.startswith("[METADATA]"):
            return True
    info = ((task or {}).get("bittorrent") or {}).get("info") or {}
    if not info and (task or {}).get("bittorrent") is not None:
        return True
    return False


def _will_upload(path_str, length):
    """Would this aria2 file actually be uploaded? (mirrors the completion filter)"""
    name = os.path.basename(path_str or "")
    try:
        size = int(length or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return False
    if _is_junk_name(name, size):
        return False
    if size < ARIA2_MIN_VIDEO_BYTES and Path(name).suffix.lower() in VIDEO_EXTENSIONS:
        return False
    return True


async def enqueue_upload(gid):
    """Put a completed gid on the matching upload lane (deduplicated)."""
    if not gid:
        return False
    if gid in _processed_gids or gid in _queued_gids:
        return False

    try:
        probe = await aria2_call(
            "aria2.tellStatus", [gid, ["files", "bittorrent", "totalLength"]]
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("enqueue probe failed for %s: %s", gid, exc)
        probe = None
    if _is_metadata_task(probe):
        _processed_gids[str(gid)] = {"status": "metadata-skip", "time": _now()}
        _save_state()
        logger.info("skipped metadata stub gid=%s", gid)
        return False

    task = probe or {}
    files = task.get("files") or []
    real_files = [f for f in files if _will_upload(f.get("path"), f.get("length"))]
    name, size = "", 0
    if real_files:
        # use the biggest file for the label: files[0] is often a tiny ad clip
        biggest = max(real_files, key=lambda f: int(f.get("length") or 0))
        name = os.path.basename(biggest.get("path") or "")
        if len(real_files) > 1:
            name += "（共 %d 个文件）" % len(real_files)
        size = sum(int(f.get("length") or 0) for f in real_files)
    if not size:
        size = int(task.get("totalLength") or 0)
    if not name:
        info = (task.get("bittorrent") or {}).get("info") or {}
        name = info.get("name") or ""

    lane = _lane_for_size(size)
    _queued_gids.add(gid)
    await _get_queue(lane).put((_next_seq(), str(gid)))
    if not _queued_entry(gid):
        _queue_view.append({
            "gid": str(gid),
            "name": name or str(gid),
            "size": size,
            "folder": await _folder_name_for_gid(gid),
            "lane": lane,
        })
    logger.info(
        "queued upload gid=%s lane=%s (small=%d big=%d)",
        gid, lane, _get_queue("small").qsize(), _get_queue("big").qsize(),
    )
    return True


async def _process_queued(gid, lane):
    """Upload one queued task, retrying the whole task on partial failure."""
    attempts = 0
    while True:
        attempts += 1
        try:
            task = await aria2_call(
                "aria2.tellStatus",
                [gid, ["gid", "status", "files", "totalLength", "completedLength",
                       "followedBy", "following"]],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("queued gid %s: tellStatus failed (%s)", gid, exc)
            task = None
        if not task:
            logger.warning("queued gid %s not found in aria2, dropping", gid)
            return
        _propagate_torrent_folder(gid, task)
        if task.get("status") != "complete":
            logger.info("queued gid %s status=%s, dropping", gid, task.get("status"))
            return
        if gid in _processed_gids:
            return

        _drop_queue_view(gid)
        await _upload_completed_task(task)
        status = (_processed_gids.get(gid) or {}).get("status")
        if status == "partial" and attempts <= UPLOAD_QUEUE_RETRIES:
            wait = 10 * attempts
            logger.warning(
                "gid %s partially uploaded, retrying in %ss (attempt %d/%d)",
                gid, wait, attempts, UPLOAD_QUEUE_RETRIES + 1,
            )
            await asyncio.sleep(wait)
            _processed_gids.pop(gid, None)
            continue
        return


FILE_JOBS_FILE = Path(os.environ.get("UP_FILE_JOBS_FILE", "/app/session/up-file-jobs.json"))


def _load_file_jobs():
    try:
        if FILE_JOBS_FILE.is_file():
            data = json.loads(FILE_JOBS_FILE.read_text() or "[]")
            if isinstance(data, list):
                return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot read file jobs: %s", exc)
    return []


def _save_file_jobs(items):
    try:
        FILE_JOBS_FILE.parent.mkdir(parents=True, exist_ok=True)
        FILE_JOBS_FILE.write_text(json.dumps(items, indent=2))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot write file jobs: %s", exc)


def _remember_file_job(path, folder_id, size, name=None):
    items = [x for x in _load_file_jobs() if x.get("path") != str(path)]
    items.append({
        "path": str(path), "folder_id": folder_id, "size": int(size or 0),
        "name": name or Path(str(path)).name,
    })
    _save_file_jobs(items)


def _forget_file_job(path):
    items = _load_file_jobs()
    keep = [x for x in items if x.get("path") != str(path)]
    if len(keep) != len(items):
        _save_file_jobs(keep)


async def enqueue_file_upload(path, folder_id, size=0, sha256=None, display_name=None):
    """Queue a local file for the telegram upload worker (returns immediately)."""
    p = Path(str(path))
    shown = display_name or p.name
    key = "file:" + str(p)
    folder = await _folder_name_by_id(folder_id)
    lane = _lane_for_size(size)
    _queue_view.append({
        "gid": key,
        "name": shown,
        "size": int(size or 0),
        "folder": folder,
        "lane": lane,
    })
    _queued_gids.add(key)
    _active_uploads.add(str(p))
    _remember_file_job(p, folder_id, size, shown)
    if sha256:
        _inflight_hashes[sha256] = key
    await _get_queue(lane).put((_next_seq(), {
        "path": str(p),
        "name": shown,
        "folder_id": folder_id,
        "key": key,
        "lane": lane,
        "sha256": sha256,
    }))
    logger.info("queued file %s (%.1f MB) for telegram upload", shown, (size or 0) / 1048576.0)
    return key


async def _process_file(item, lane):
    """Upload one queued local file (from the API or the web page)."""
    path = Path(str(item.get("path") or ""))
    name = item.get("name") or path.name
    display_name = item.get("name") or path.name
    folder_id = item.get("folder_id")
    if not path.is_file():
        logger.warning("queued file %s vanished, skipping", name)
        return
    folder_name = await _folder_name_by_id(folder_id)
    _start_active(lane, name, path.stat().st_size, folder_name)
    try:
        await upload_file_auto(
            str(path), folder_id=folder_id, delete_after=True,
            progress_cb=lambda cur, tot, _l=lane: _track_progress(_l, cur, tot),
            sha256=item.get("sha256"), display_name=display_name,
        )
        logger.info("queued file %s uploaded to telegram", name)
    except Exception as exc:  # noqa: BLE001
        logger.error("queued file %s failed: %s", name, exc)
        _record_failure(path, exc, folder_id=folder_id)
    finally:
        _stop_active(lane)
        _active_uploads.discard(str(path))
        _forget_file_job(path)


async def _lane_worker(lane):
    queue = _get_queue(lane)
    logger.info("upload worker started (lane=%s, serial)", lane)
    while True:
        entry = await queue.get()
        item = entry[1] if isinstance(entry, tuple) and len(entry) == 2 else entry
        key = ""
        try:
            if isinstance(item, dict):
                key = str(item.get("key") or ("file:" + str(item.get("path") or "")))
                await _process_file(item, lane)
            else:
                key = str(item)
                await _process_queued(key, lane)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("queue item %s crashed: %s", key, exc)
        finally:
            _queued_gids.discard(key)
            # The view mirrors the backlog: once an item leaves the queue for any
            # reason (uploaded, not complete, error) it must leave the view too.
            _drop_queue_view(key)
            queue.task_done()


_queue_health = {"stall": {lane: 0 for lane in LANES}}
_lane_tasks = {}


async def _queue_watchdog():
    """Restart a stalled lane worker (telegram can block forever)."""
    while True:
        await asyncio.sleep(30)
        try:
            for lane in LANES:
                queue = _get_queue(lane)
                pending = queue.qsize()
                idle = not _upload_states[lane].get("active")
                if pending > 0 and idle:
                    _queue_health["stall"][lane] += 1
                    logger.warning(
                        "lane %s stalled: %d pending, no active upload (%d/2)",
                        lane, pending, _queue_health["stall"][lane],
                    )
                    if _queue_health["stall"][lane] >= 2:
                        _queue_health["stall"][lane] = 0
                        old = _lane_tasks.get(lane)
                        if old is not None and not old.done():
                            old.cancel()
                            try:
                                await old
                            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                                pass
                        _lane_tasks[lane] = asyncio.create_task(_lane_worker(lane))
                        logger.warning("restarted the stalled lane worker (%s)", lane)
                else:
                    _queue_health["stall"][lane] = 0
        except Exception as exc:  # noqa: BLE001
            logger.debug("queue watchdog error: %s", exc)


async def _sync_loop():
    """Periodic telegram <-> database reconciliation (interval from settings)."""
    tick = 0
    while True:
        await asyncio.sleep(5)
        interval = current_sync_seconds()
        if interval <= 0:
            tick = 0
            continue
        tick += 5
        if tick < interval:
            continue
        tick = 0
        try:
            await hash_sync.sync_once()
        except Exception as exc:  # noqa: BLE001
            logger.debug("sync loop error: %s", exc)


async def _initial_poll(delay=8):
    """Recover work lost while the service was down (restart/deploy)."""
    await asyncio.sleep(delay)
    try:
        _load_state()
        await poll_once()

        # complete aria2 tasks whose files are still on disk: force a re-queue
        recovered = 0
        stopped = await aria2_call("aria2.tellStopped", [0, 200]) or []
        for task in stopped:
            if task.get("status") != "complete":
                continue
            files = task.get("files") or []
            alive = [
                f for f in files
                if Path(f.get("path") or "").is_file() and not _is_junk_upload(f.get("path"))
            ]
            if not alive:
                continue
            gid = str(task.get("gid"))
            _processed_gids.pop(gid, None)
            if await enqueue_upload(gid):
                recovered += 1

        # queued api/web uploads that were persisted before the restart
        for job in _load_file_jobs():
            path = Path(str(job.get("path") or ""))
            if path.is_file():
                await enqueue_file_upload(path, job.get("folder_id"), job.get("size"))
            else:
                _forget_file_job(path)

        logger.info("initial scan done (aria2 re-queued: %d, file jobs re-queued: %d)",
                    recovered, len(_load_file_jobs()))
    except Exception as exc:  # noqa: BLE001
        logger.warning("initial scan failed: %s", exc)


def start_worker():
    global _poller_task
    if _poller_task is None or _poller_task.done():
        _poller_task = asyncio.create_task(_reconcile_loop())
        asyncio.create_task(_initial_poll())
        asyncio.create_task(_queue_watchdog())
        asyncio.create_task(_sync_loop())
        # 所有下载器统一扫描（aria2 由 _reconcile_loop 处理完，这里负责其余下载器）
        asyncio.create_task(_downloader_scan_loop())
        # 停滞淘汰：独立循环，每 12 小时采样比对，零增长的暂停让位
        asyncio.create_task(_stall_loop())
        if os.environ.get("UP_AUTOSTART_HASH_BACKFILL", "1") == "1":
            async def _resume_backfill():
                await asyncio.sleep(20)
                try:
                    async with async_session() as db:
                        pending = (await db.execute(
                            select(StoredFile).where(StoredFile.sha256.is_(None)).limit(1)
                        )).scalar_one_or_none()
                    if pending is not None:
                        await _hash_backfill()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("backfill autostart skipped: %s", exc)
            asyncio.create_task(_resume_backfill())
    for lane in LANES:
        task = _lane_tasks.get(lane)
        if task is None or task.done():
            _lane_tasks[lane] = asyncio.create_task(_lane_worker(lane))
    return _poller_task


async def stop_worker():
    global _poller_task
    for lane in list(_lane_tasks):
        task = _lane_tasks.pop(lane, None)
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    if _poller_task is not None:
        _poller_task.cancel()
        try:
            await _poller_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        _poller_task = None


# ------------------------------------------------------------------- routes

REL_SEG_RE = re.compile(r"^[^/\\:*?\"<>|]{1,200}$")


def _rel_dir_segments(relpath):
    """Split a client relative path into its directory segments (filename dropped)."""
    raw = str(relpath or "").replace("\\", "/").strip()
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise HTTPException(status_code=400, detail="relpath must not contain '..'")
    if len(parts) > 32:
        raise HTTPException(status_code=400, detail="relpath is too deep")
    dirs = parts[:-1] if len(parts) > 1 else []
    for seg in dirs:
        if not REL_SEG_RE.match(seg):
            raise HTTPException(status_code=400, detail="invalid folder name in relpath: %s" % seg)
    return dirs


async def _ensure_relpath(db, base_folder_id, relpath):
    """Create (or reuse) the folder chain for a dropped folder and return its id."""
    dirs = _rel_dir_segments(relpath)
    if not dirs:
        return base_folder_id
    user = await resolve_db_user(db)
    parent = base_folder_id
    for name in dirs:
        stmt = select(Folder).where(Folder.name == name, Folder.user_id == user.id)
        stmt = stmt.where(Folder.parent_id == parent) if parent is not None else stmt.where(Folder.parent_id.is_(None))
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is None:
            row = Folder(user_id=user.id, parent_id=parent, name=name[:255])
            db.add(row)
            await db.flush()
            logger.info("created subfolder %s under %s", row.name, parent)
        parent = row.id
    await db.commit()
    return parent


async def _resolve_folder_id(db, spec, create=False):
    """Turn a folder id or a folder name into a folder id (None = root)."""
    if spec is None or not str(spec).strip():
        return None
    spec = str(spec).strip()
    user = await resolve_db_user(db)
    if spec.isdigit():
        res = await db.execute(
            select(Folder).where(Folder.id == int(spec), Folder.user_id == user.id)
        )
        folder = res.scalar_one_or_none()
        if folder:
            return folder.id
        raise HTTPException(status_code=404, detail="folder id %s not found" % spec)
    res = await db.execute(
        select(Folder).where(Folder.name == spec, Folder.user_id == user.id)
    )
    folder = res.scalar_one_or_none()
    if folder:
        return folder.id
    if create:
        folder = Folder(user_id=user.id, name=spec[:255])
        db.add(folder)
        await db.commit()
        await db.refresh(folder)
        logger.info("created folder %s (%s) on upload", folder.name, folder.id)
        return folder.id
    raise HTTPException(
        status_code=404,
        detail="folder '%s' not found; pass create_folder=1 to create it" % spec,
    )


@router.get("")
@router.get("/")
async def up_page():
    page = Path(__file__).resolve().parent.parent / "static" / "up.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="up.html missing")
    return FileResponse(
        str(page),
        media_type="text/html",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.get("/api/space-wait")
async def up_space_wait(version: int = Query(default=-1), token: str = Depends(require_session)):
    """长轮询：状态有变化（或超时 25 秒）就返回，客户端据此暂停/继续。"""
    _ensure_space_monitor()
    if version != _SPACE_STATE["version"]:
        return _space_snapshot()
    fut = asyncio.get_running_loop().create_future()
    _SPACE_WAITERS.add(fut)
    try:
        return await asyncio.wait_for(fut, timeout=25)
    except asyncio.TimeoutError:
        _SPACE_WAITERS.discard(fut)
        return _space_snapshot()
    finally:
        _SPACE_WAITERS.discard(fut)

@router.get("/api/status")
async def up_status(token: str = Depends(require_session)):
    try:
        stat = await aria2_call("aria2.getGlobalStat") or {}
        version = await aria2_call("aria2.getVersion") or {}
        reachable = True
    except Exception as exc:  # noqa: BLE001
        stat, version, reachable = {}, {}, False
        logger.debug("aria2 status unavailable: %s", exc)

    # mldonkey(ed2k)：连上服务器数 > 0 视为在线。
    # 2026-12-09 事故：容器缺 curl，服务器列表从未刷新，最终 0 台在线、完全无源。
    mld_servers = 0
    try:
        raw = await asyncio.to_thread(_mld_cmd, "vm")
        m = re.search(r"Connected to (\d+) servers", _mld_strip_ansi(raw or ""))
        mld_servers = int(m.group(1)) if m else 0
    except Exception as exc:  # noqa: BLE001
        logger.debug("mldonkey vm check failed: %s", exc)

    usage = shutil.disk_usage(str(DOWNLOAD_DIR) if DOWNLOAD_DIR.exists() else "/")
    return {
        "aria2": reachable,
        "mld_servers": mld_servers,
        "mld_online": mld_servers > 0,
        "version": (version or {}).get("version"),
        "download_speed": int(stat.get("downloadSpeed") or 0),
        "upload_speed": int(stat.get("uploadSpeed") or 0),
        "active": int(stat.get("numActive") or 0),
        "waiting": int(stat.get("numWaiting") or 0),
        "stopped": int(stat.get("numStopped") or 0),
        "space": _space_snapshot(),
        "disk": {
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "min_free": MIN_FREE_BYTES,
            "resume_margin": RESUME_MARGIN_BYTES,
            "downloads_bytes": _dir_size(DOWNLOAD_DIR) if DOWNLOAD_DIR.exists() else 0,
        },
        "limits": {"max_upload_bytes": MAX_UPLOAD_BYTES},
        "upload_queue": {
            "pending": sum(_get_queue(lane).qsize() for lane in LANES),
            "busy": sum(1 for lane in LANES if _upload_states[lane].get("active")),
            "lanes": {
                lane: {
                    "pending": _get_queue(lane).qsize(),
                    "busy": bool(_upload_states[lane].get("active")),
                }
                for lane in LANES
            },
        },
    }


TRAFFIC_CACHE_FILE = Path(os.environ.get("UP_TRAFFIC_CACHE", "/app/session/up-traffic.json"))
TRAFFIC_CACHE_SECONDS = int(os.environ.get("UP_TRAFFIC_CACHE_SECONDS", "28800"))  # 8 小时
TRAFFIC_QUOTA_GIB = float(os.environ.get("UP_TRAFFIC_QUOTA_GIB", "2048"))
TRAFFIC_OVERAGE_USD_PER_GB = float(os.environ.get("UP_TRAFFIC_OVERAGE_PRICE", "0.17"))
AWS_REGION = os.environ.get("UP_AWS_REGION", "ap-southeast-2")
AWS_INSTANCE_NAME = os.environ.get("UP_AWS_INSTANCE", "videos")


def _aws_keys():
    ak = (os.environ.get("UP_AWS_ACCESS_KEY_ID") or "").strip()
    sk = (os.environ.get("UP_AWS_SECRET_ACCESS_KEY") or "").strip()
    return (ak, sk) if ak and sk else (None, None)


def _sigv4_post(host, service, target, payload_dict, ak, sk, region):
    """最小 SigV4 JSON POST（不依赖 boto3）。"""
    import hashlib
    import hmac
    from datetime import datetime, timezone

    body = json.dumps(payload_dict)
    now = datetime.now(timezone.utc)
    amz = now.strftime("%Y%m%dT%H%M%SZ")
    ds = now.strftime("%Y%m%d")
    ctype = "application/x-amz-json-1.1"
    ch = ("content-type:%s\nhost:%s\nx-amz-date:%s\nx-amz-target:%s\n"
          % (ctype, host, amz, target))
    sh = "content-type;host;x-amz-date;x-amz-target"
    cr = "\n".join(["POST", "/", "", ch, sh,
                     hashlib.sha256(body.encode()).hexdigest()])
    scope = "%s/%s/%s/aws4_request" % (ds, region, service)
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope,
                      hashlib.sha256(cr.encode()).hexdigest()])
    k = hmac.new(("AWS4" + sk).encode(), ds.encode(), hashlib.sha256).digest()
    for part in (region, service, "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    auth = ("AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
            % (ak, scope, sh, sig))
    req = urllib.request.Request(
        "https://" + host + "/", data=body.encode(), method="POST",
        headers={"Content-Type": ctype, "X-Amz-Date": amz, "X-Amz-Target": target,
                 "Authorization": auth})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _fetch_traffic():
    """读本月入站/出站（GiB）。返回 dict 或抛异常。"""
    ak, sk = _aws_keys()
    if not ak:
        raise RuntimeError("AWS keys not configured")
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    host = "lightsail.%s.amazonaws.com" % AWS_REGION
    out = {}
    for metric in ("NetworkOut", "NetworkIn"):
        data = _sigv4_post(
            host, "lightsail", "Lightsail_20161128.GetInstanceMetricData",
            {"instanceName": AWS_INSTANCE_NAME, "metricName": metric,
             "period": 86400, "statistics": ["Sum"],
             "startTime": int(start.timestamp()), "endTime": int(now.timestamp()),
             "unit": "Bytes"}, ak, sk, AWS_REGION)
        total = sum(int(p.get("sum", 0) or 0) for p in data.get("metricData", []))
        out[metric] = total
    return {
        "out_bytes": out["NetworkOut"],
        "in_bytes": out["NetworkIn"],
        "month": now.strftime("%Y-%m"),
        "fetched_at": now.isoformat(),
    }


def _load_traffic_cache():
    try:
        if TRAFFIC_CACHE_FILE.is_file():
            return json.loads(TRAFFIC_CACHE_FILE.read_text(encoding="utf-8") or "{}")
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_traffic_cache(data):
    try:
        TRAFFIC_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = TRAFFIC_CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(TRAFFIC_CACHE_FILE)
    except OSError as exc:  # noqa: BLE001
        logger.warning("cannot save traffic cache: %s", exc)


@router.get("/api/traffic")
async def up_traffic(token: str = Depends(require_session)):
    """本月流量（AWS Lightsail 真值），带 8 小时缓存。"""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    month = now.strftime("%Y-%m")
    cached = _load_traffic_cache()

    fresh = False
    if cached.get("month") == month and cached.get("fetched_at"):
        try:
            age = (now - datetime.fromisoformat(cached["fetched_at"])).total_seconds()
            fresh = age < TRAFFIC_CACHE_SECONDS
        except Exception:  # noqa: BLE001
            fresh = False

    if not fresh:
        try:
            cached = await asyncio.to_thread(_fetch_traffic)
            _save_traffic_cache(cached)
        except Exception as exc:  # noqa: BLE001
            logger.warning("traffic fetch failed: %s", exc)
            if not cached.get("out_bytes"):
                return {"available": False, "reason": str(exc)[:120]}

    gib = 1024 ** 3
    out_gib = (cached.get("out_bytes") or 0) / gib
    in_gib = (cached.get("in_bytes") or 0) / gib
    total_gib = out_gib + in_gib
    percent = (total_gib / TRAFFIC_QUOTA_GIB * 100.0) if TRAFFIC_QUOTA_GIB else 0.0

    # 额度用尽后的“可能计费流量”：额度先被「入站+出站」合计吃掉，
    # 超出部分里只有出站才计费；因此可计费出站 = max(0, 出站 - 剩余额度)
    remaining = max(0.0, TRAFFIC_QUOTA_GIB - in_gib)
    billable_gib = max(0.0, out_gib - remaining)
    over_gib = max(0.0, total_gib - TRAFFIC_QUOTA_GIB)

    nxt = (now.replace(day=1) + timedelta(days=32)).replace(day=1, hour=0, minute=0,
                                                            second=0, microsecond=0)
    return {
        "available": True,
        "month": cached.get("month"),
        "out_gib": round(out_gib, 2),
        "in_gib": round(in_gib, 2),
        "total_gib": round(total_gib, 2),
        "quota_gib": TRAFFIC_QUOTA_GIB,
        "percent": round(percent, 1),
        "over_gib": round(over_gib, 2),
        "billable_gib": round(billable_gib, 2),
        "billable_usd": round(billable_gib * 1024 ** 3 / 1e9 * TRAFFIC_OVERAGE_USD_PER_GB, 2),
        "over_usd": round(over_gib * 1024 ** 3 / 1e9 * TRAFFIC_OVERAGE_USD_PER_GB, 2),
        "reset_at": nxt.isoformat(),
        "fetched_at": cached.get("fetched_at"),
        "cached": fresh,
        "source": "aws-lightsail",
    }


@router.get("/api/server")
async def up_server(token: str = Depends(require_session)):
    """Host metrics written by the teleplay-status service on the host."""
    if not STATUS_FILE.is_file():
        return {"available": False, "reason": "collector not installed"}
    try:
        data = json.loads(STATUS_FILE.read_text() or "{}")
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": "unreadable: %s" % exc}
    try:
        ts = datetime.fromisoformat(str(data.get("ts", "")).replace("Z", ""))
        age = (datetime.utcnow() - ts).total_seconds()
    except Exception:  # noqa: BLE001
        age = 9999
    data["available"] = age <= STATUS_MAX_AGE
    data["age"] = int(age)
    return data


@router.post("/api/hooks/complete")
async def hook_complete(payload: dict, x_hook_secret: str = Header(default=None)):
    if UP_HOOK_SECRET and x_hook_secret != UP_HOOK_SECRET:
        raise HTTPException(status_code=403, detail="bad hook secret")
    payload = payload or {}
    source = (payload.get("source") or "aria2").strip()

    if source == "aria2" or "gid" in payload:
        gid = payload.get("gid")
        if not gid:
            raise HTTPException(status_code=400, detail="gid required")
        queued = await enqueue_upload(gid)
        logger.info("completion hook: aria2 gid=%s queued=%s", gid, queued)
        return {"ok": True, "source": "aria2", "gid": gid, "queued": queued}

    # 其它下载器：用 {source, id} 定位文件
    _init_downloaders()
    dl = get_downloader(source)
    if dl is None:
        raise HTTPException(status_code=400, detail="unknown source: " + source)
    ident = payload.get("id")
    if not ident:
        raise HTTPException(status_code=400, detail="id required for source " + source)
    files = await dl.resolve_files(str(ident))
    queued = 0
    for cf in files:
        try:
            if await enqueue_file_upload(cf.path, cf.folder_hint, cf.size, display_name=cf.name):
                queued += 1
        except Exception as exc:  # noqa: BLE001
            logger.error("hook enqueue failed for %s: %s", cf.name, exc)
    logger.info("completion hook: %s id=%s files=%d queued=%d", source, ident, len(files), queued)
    return {"ok": True, "source": source, "id": ident, "files": len(files), "queued": queued}


@router.get("/api/settings")
async def up_get_settings(token: str = Depends(require_session)):
    return {
        "reconcile_seconds": current_reconcile_seconds(),
        "default_reconcile_seconds": DEFAULT_RECONCILE_SECONDS,
        "choices": RECONCILE_CHOICES,
        "aria2_folder": load_settings().get("aria2_folder") or "",
        "sync_interval_seconds": current_sync_seconds(),
        "sync_choices": SYNC_CHOICES,
        "direct_upload_url": os.environ.get("UP_DIRECT_URL", "http://13.54.30.110/up"),
    }


@router.post("/api/settings")
async def up_set_settings(payload: dict, token: str = Depends(require_session)):
    raw = (payload or {}).get("reconcile_seconds")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="reconcile_seconds must be an integer")
    if value < 0 or value > 86400:
        raise HTTPException(status_code=400, detail="reconcile_seconds must be between 0 and 86400")
    data = load_settings()
    data["reconcile_seconds"] = value
    body = payload or {}
    if "aria2_folder" in body:
        data["aria2_folder"] = str(body.get("aria2_folder") or "").strip()
    if "sync_interval_seconds" in body:
        try:
            sync_value = int(body.get("sync_interval_seconds"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="sync_interval_seconds must be an integer")
        if sync_value < 0 or sync_value > 30 * 24 * 3600:
            raise HTTPException(status_code=400, detail="sync interval must be between 0 and 30 days")
        data["sync_interval_seconds"] = sync_value
    save_settings(data)
    logger.info("settings updated: reconcile=%ss aria2_folder=%r", value, data.get("aria2_folder"))
    return {
        "ok": True,
        "reconcile_seconds": value,
        "aria2_folder": data.get("aria2_folder") or "",
        "sync_interval_seconds": int(data.get("sync_interval_seconds", DEFAULT_SYNC_SECONDS)),
    }


@router.post("/api/torrent")
async def up_add_torrent(
    payload: dict,
    token: str = Depends(require_session),
    db: AsyncSession = Depends(get_db),
):
    targets = _extract_targets((payload or {}).get("url"))
    if not targets:
        raise HTTPException(status_code=400, detail="url is required")
    ed2k_targets = [t for t in targets if t.lower().startswith("ed2k://")]
    plain_targets = [t for t in targets if not t.lower().startswith("ed2k://")]
    for target in plain_targets:
        if not (
            target.startswith("magnet:")
            or target.startswith("http://")
            or target.startswith("https://")
        ):
            raise HTTPException(
                status_code=400,
                detail="only magnet, a 40-char info hash, an http(s) link or an ed2k link is supported",
            )
    for target in ed2k_targets:
        # 只做协议头粗校验；文件名/哈希等细节交给 mldonkey 判断
        if not target.strip().lower().startswith("ed2k://"):
            raise HTTPException(status_code=400, detail="invalid ed2k link")
    folder_id = await _resolve_folder_id(
        db, (payload or {}).get("folder"), bool((payload or {}).get("create_folder"))
    )
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    ed2k_ok = 0
    ed2k_dup = 0
    for target in ed2k_targets:
        parts = target.split("|")
        ed2k_name = parts[2].strip() if len(parts) > 3 else ""
        try:
            reply = await mldonkey_call("dllink " + target.strip())
            if "already in download queue" in (reply or "").lower():
                ed2k_dup += 1
                logger.info("ed2k link already queued, skipped: %s", ed2k_name or target[:60])
                _remember_ed2k_folder(ed2k_name, folder_id)
                continue
            ed2k_ok += 1
            _remember_ed2k_folder(ed2k_name, folder_id)
            logger.info("ed2k link queued in mldonkey: %s", ed2k_name or target[:60])
        except Exception as exc:  # noqa: BLE001
            logger.warning("mldonkey rejected %s: %s", target[:60], exc)
            if not ed2k_ok and not plain_targets:
                raise HTTPException(status_code=502, detail="mldonkey error: " + str(exc)[:200])
    gids = []
    for target in plain_targets:
        try:
            gid = await aria2_call("aria2.addUri", [[target], {"dir": str(DOWNLOAD_DIR)}])
        except Exception as exc:  # noqa: BLE001
            logger.warning("aria2 rejected %s: %s", target[:80], exc)
            if not gids:
                raise HTTPException(status_code=502, detail="aria2 error: " + str(exc)[:200])
            continue
        _remember_torrent_folder(gid, folder_id)
        gids.append(gid)
    if not gids and not ed2k_ok and not ed2k_dup:
        raise HTTPException(status_code=502, detail="no task was accepted (aria2/mldonkey)")
    message = ""
    if ed2k_dup and not ed2k_ok and not gids:
        message = "这些 ed2k 链接已在下载队列中，无需重复添加"
    return {
        "ok": True,
        "gid": gids[0] if gids else None,
        "gids": gids,
        "count": len(gids) + ed2k_ok,
        "ed2k": ed2k_ok,
        "ed2k_duplicate": ed2k_dup,
        "message": message,
        "folder_id": folder_id,
    }


# ---------------- mldonkey(ed2k) 任务适配层 ----------------
MLDONKEY_TELNET = os.environ.get("MLDONKEY_TELNET", "mldonkey:4000")
_SIZE_UNITS = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}


def _mld_size(text):
    """把 mldonkey 的体积写法（3.9gb / 1.0mb / 512k）换成字节。"""
    t = (text or "").strip().lower().replace(" ", "")
    if not t or t in ("-", "n/a"):
        return 0
    for suffix in ("tb", "gb", "mb", "kb", "b"):
        if t.endswith(suffix):
            num = t[: -len(suffix)]
            try:
                return int(float(num) * _SIZE_UNITS[suffix[0]])
            except ValueError:
                return 0
    try:
        return int(float(t))
    except ValueError:
        return 0


def _mld_cmd(command, timeout=20.0):
    """通过 mldonkey 的 telnet 接口执行一条命令（返回原始文本）。"""
    host, _, port = MLDONKEY_TELNET.partition(":")
    port = int(port or 4000)
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(3.0)
        time.sleep(0.4)
        # 2026-12-24：先读干净 banner（含初始提示符）再发命令，避免 banner 残留
        # 混进命令输出、被误判成「命令已结束」。
        banner = b""
        banner_deadline = time.time() + 3.0
        while b"command-line:" not in banner and time.time() < banner_deadline:
            try:
                chunk = sock.recv(65536)
            except (socket.timeout, OSError):
                break
            if not chunk:
                break
            banner += chunk
        sock.sendall((command + "\n").encode())
        # 2026-12-24：mldonkey 的输出与提示符通常在同一块到达（len(chunks)==1），
        # 旧判断要求 len(chunks) > 1，导致永远等满 3 秒 recv 超时才返回（每次 3.4 秒）。
        # 现在累计输出里出现提示符 "MLdonkey command-line:" 就立即结束。
        chunks = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            chunks.append(chunk)
            if b"command-line:" in b"".join(chunks):
                break
        return b"".join(chunks).decode("utf-8", "ignore")


def _mld_strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;()]*[A-Za-z]", "", text or "")


def _mld_vd_rows():
    """读取 mldonkey 的下载列表，返回 [{num,name,percent,done,total,sources,rate_kb,state}]。"""
    try:
        raw = _mld_strip_ansi(_mld_cmd("vd"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("mldonkey vd failed: %s", exc)
        return []

    rows = []
    for line in raw.splitlines():
        m = re.match(r"\s*\[([A-Za-z])\s*(\d+)\]\s*(.*)$", line)
        if not m:
            continue
        state, num, rest = m.group(1).upper(), int(m.group(2)), m.group(3).strip()
        if state in ("C", "c"):     # 已取消/已移除的任务不展示
            continue
        tokens = [t for t in re.split(r"\s+", rest) if t]
        # 列顺序（从右数）：prio, rate, active(源 a/b), old, lSeen, size, done, percent
        if len(tokens) < 13:
            continue
        name = " ".join(tokens[4:-8]).strip()
        try:
            percent = float(tokens[-8])
        except ValueError:
            percent = 0.0
        done = _mld_size(tokens[-7])
        total = _mld_size(tokens[-6])
        active = tokens[-3]
        rate_raw = tokens[-2]
        try:
            rate_kb = float(rate_raw)
        except ValueError:
            rate_kb = 0.0
        rows.append({
            "num": num,
            "name": name.strip(),
            "percent": percent,
            "done": done,
            "total": total,
            "sources": active,
            "rate_kb": rate_kb,
            "rate_raw": rate_raw,
            "state": state,
        })
    return rows


def _mld_task_shape(row):
    """把 vd 一行转成 /api/tasks 的任务对象。

    状态判定必须看**速率列**，不能只看 state 字母：mldonkey 里手动暂停
    后 state 仍然是 D，速率列才会变成 Paused。四种取值含义见运维手册 8.4.1。
    """
    rate_raw = (row.get("rate_raw") or "").strip()
    low = rate_raw.lower()
    paused = low == "paused" or row["state"] == "P"
    queued = low == "queued"
    total = row["total"] or 0
    done = row["done"] or 0
    pct = round(done * 100.0 / total, 1) if total else row["percent"]
    if paused:
        bucket, status = "stopped", "paused"
    elif queued:
        bucket, status = "waiting", "queued"
    elif row["rate_kb"] > 0:
        bucket, status = "active", "downloading"
    else:
        # 在下载位但当前没流量：可能正在找源/等对手，与「排队」区分开
        bucket, status = "active", "stalled"
    name = row["name"]
    folder_id = _ed2k_folder_for(name)
    folder = "#%d" % folder_id if folder_id else "根目录"
    return {
        "gid": "ed2k:%d" % row["num"],
        "kind": "ed2k",
        "bucket": bucket,
        "status": status,
        "paused": paused,
        "queued": queued,
        "name": name,
        "total": total,
        "done": done,
        "percent": pct,
        "speed": int(row["rate_kb"] * 1024),
        "connections": row["sources"],
        "error": "",
        "files": 1,
        "folder": folder,
    }


async def _mld_tasks():
    rows = await asyncio.to_thread(_mld_vd_rows)
    return [_mld_task_shape(r) for r in rows]


async def _mld_action(num, action):
    mapping = {"pause": "pause %d", "unpause": "resume %d", "remove": "cancel %d", "forget": "cancel %d"}
    tmpl = mapping.get(action)
    if not tmpl:
        raise RuntimeError("unsupported action")
    out = await asyncio.to_thread(_mld_cmd, tmpl % num)
    # cancel 会要求二次确认（Type 'confirm yes/no'），必须回一句才真正删除
    if "confirm" in (out or "").lower():
        await asyncio.to_thread(_mld_cmd, "confirm yes")


@router.get("/api/stalled")
async def up_stalled(token: str = Depends(require_session)):
    """已淘汰（停滞被暂停）的任务列表，供 /up 展示与重试。"""
    items = _load_stalled()
    items.sort(key=lambda x: int(x.get("evicted_at") or 0), reverse=True)
    return {
        "items": items,
        "interval": STALL_CHECK_SECONDS,
        "snapshot": _load_snapshot(),
    }


@router.delete("/api/stalled")
async def up_stalled_delete(
    source: str = Query(...),
    task_id: str = Query(...),
    token: str = Depends(require_session),
):
    """从淘汰列表里删掉一条（只删记录，不动磁盘文件）。"""
    items = _load_stalled()
    kept = [x for x in items
            if not (x.get("source") == source and str(x.get("task_id")) == str(task_id))]
    if len(kept) == len(items):
        raise HTTPException(status_code=404, detail="entry not found")
    _save_stalled(kept)
    return {"ok": True, "removed": len(items) - len(kept)}


@router.post("/api/stalled/check")
async def up_stalled_check(
    apply: int = Query(0, description="1=允许真的暂停，0=只看不暂停"),
    token: str = Depends(require_session),
):
    """手动触发一次停滞检测，方便验证。

    即使 apply=1，也只有当上次采样距今满一个周期时才会真的暂停；
    否则只更新快照，避免重启后立刻误杀。
    """
    res = await check_stalled_tasks(apply=bool(apply))
    return {
        "checked": res["checked"],
        "first_run": res["first_run"],
        "stalled": res["stalled"],
        "age": res.get("age", 0),
        "paused_applied": res.get("paused_applied", False),
        "interval": STALL_CHECK_SECONDS,
    }


@router.post("/api/downloaders/scan")
async def up_downloaders_scan(token: str = Depends(require_session)):
    """手动触发一次「已完成未上传」扫描，立刻把文件送进上传队列。

    兜底扫描默认 8 小时才跑一次，且 ed2k 的 `_stable()` 靠内存 `_seen`
    判定文件是否写完——后端一重启这批标记就清空，导致文件要等满两个
    周期才会被认领。切分失败留下的文件同样如此，只能干等。

    这个接口让人可以随时点一下，把当前已完成文件立即入队；入队后仍由
    正常上传流程串行处理（一次一个），不会并发切分把磁盘撑爆。
    """
    n = await scan_downloaders()
    logger.info("manual downloader scan queued %d file(s)", n)
    return {"ok": True, "queued": n}


@router.get("/api/tasks")
async def up_tasks(token: str = Depends(require_session), db: AsyncSession = Depends(get_db)):
    try:
        active = await aria2_call("aria2.tellActive") or []
        waiting = await aria2_call("aria2.tellWaiting", [0, 50]) or []
        stopped = await aria2_call("aria2.tellStopped", [0, 50]) or []
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="aria2 error: " + str(exc)[:200])

    folder_names = {}
    try:
        rows = await db.execute(select(Folder))
        for f in rows.scalars().all():
            folder_names[f.id] = f.name
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot list folders for task labels: %s", exc)

    default_spec = (load_settings().get("aria2_folder") or "").strip()
    default_label = ""
    if default_spec:
        if default_spec.isdigit() and int(default_spec) in folder_names:
            default_label = folder_names[int(default_spec)]
        else:
            default_label = default_spec

    assigned = _load_torrent_folders()

    def folder_label(gid):
        raw = assigned.get(str(gid))
        if raw:
            try:
                fid = int(raw)
            except (TypeError, ValueError):
                return str(raw)
            return folder_names.get(fid, "#%d" % fid)
        if default_label:
            return default_label + "（默认）"
        return "根目录"

    def task_name(task, files):
        """任务名用目录名（多文件 torrent），而不是第一个文件名。"""
        bt_name = ((task.get("bittorrent") or {}).get("info") or {}).get("name") or ""
        bt_name = str(bt_name).strip()
        if bt_name:
            return bt_name
        paths = [f.get("path") or "" for f in files if f.get("path")]
        if not paths:
            return task.get("gid")
        if len(paths) == 1:
            base = os.path.basename(paths[0])
            if base.startswith("[METADATA]") or len(base) >= 24 and all(c in "0123456789abcdef" for c in base.lower()):
                return "磁力链接"
            return base
        try:
            common = os.path.commonpath(paths)
        except ValueError:
            common = ""
        base = os.path.basename(common) if common else ""
        if base:
            return base
        dirs = {os.path.dirname(p) for p in paths}
        if len(dirs) == 1:
            return os.path.basename(dirs.pop()) or task.get("gid")
        return "（%d 个文件）" % len(paths)

    def shape(task, bucket):
        files = task.get("files") or []
        name = task_name(task, files)
        total = int(task.get("totalLength") or 0)
        done = int(task.get("completedLength") or 0)
        return {
            "gid": task.get("gid"),
            "bucket": bucket,
            "status": task.get("status"),
            "name": name,
            "total": total,
            "done": done,
            "percent": round(done * 100.0 / total, 1) if total else 0,
            "speed": int(task.get("downloadSpeed") or 0),
            "connections": int(task.get("connections") or 0),
            "error": task.get("errorMessage") or "",
            "files": len(files),
            "folder": folder_label(task.get("gid")),
        }

    items = []
    for bucket, group in (("active", active), ("waiting", waiting), ("stopped", stopped)):
        for t in group:
            shaped = shape(t, bucket)
            shaped["kind"] = "aria2"
            shaped["paused"] = False
            items.append(shaped)

    # ed2k（mldonkey）任务一起列出，前端按 kind 区分渲染与按钮
    try:
        ed2k_items = await _mld_tasks()
        for it in ed2k_items:
            label = it.get("folder") or ""
            if label.startswith("#") and label[1:].isdigit():
                it["folder"] = folder_names.get(int(label[1:]), label)
            elif not label:
                it["folder"] = "根目录"
        items += ed2k_items
    except Exception as exc:  # noqa: BLE001
        logger.warning("cannot list mldonkey tasks: %s", exc)

    return {"tasks": items}


@router.get("/api/task/{gid}/files")
async def up_task_files(gid: str, token: str = Depends(require_session)):
    if gid.startswith("ed2k:"):
        try:
            num = int(gid.split(":", 1)[1])
        except ValueError:
            raise HTTPException(status_code=400, detail="bad ed2k task id")
        rows = await asyncio.to_thread(_mld_vd_rows)
        for r in rows:
            if r["num"] == num:
                return {"files": [{
                    "index": 0,
                    "name": r["name"],
                    "path": r["name"],
                    "length": r["total"],
                    "done": r["done"],
                    "complete": r["percent"] >= 100,
                }]}
        return {"files": []}

    """Per-file list of an aria2 task (to pick finished files manually)."""
    try:
        task = await aria2_call("aria2.tellStatus", [gid, ["gid", "status", "dir", "files"]])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="aria2 error: %s" % str(exc)[:200])
    if not task or not task.get("gid"):
        raise HTTPException(status_code=404, detail="task not found")
    items = []
    for f in task.get("files") or []:
        path = f.get("path") or ""
        length = int(f.get("length") or 0)
        done = int(f.get("completedLength") or 0)
        items.append({
            "index": int(f.get("index", -1)),
            "name": os.path.basename(path),
            "path": path,
            "length": length,
            "done": done,
            "complete": bool(length) and done >= length,
            "selected": (f.get("selected") == "true"),
        })
    return {"gid": gid, "status": task.get("status"), "dir": task.get("dir"), "files": items}


async def _manual_upload_file(path: Path, folder_id, folder_label):
    lane = _lane_for_size(path.stat().st_size)
    try:
        _start_active(lane, path.name, path.stat().st_size, folder_label)
        res = await upload_file_auto(
            str(path), folder_id=folder_id, delete_after=False,
            progress_cb=lambda cur, tot, _l=lane: _track_progress(_l, cur, tot),
        )
        name = (res.get("files") or [{}])[0].get("file_name") or path.name
        logger.info("manual upload finished: %s -> %s", path.name, name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("manual upload failed: %s (%s)", path.name, exc)
    finally:
        _stop_active(lane)


@router.post("/api/task/{gid}/upload-file")
async def up_task_upload_file(gid: str, payload: dict,
                              token: str = Depends(require_session),
                              db: AsyncSession = Depends(get_db)):
    """Upload one already-finished file of a task, leaving the task untouched."""
    index = int(payload.get("index", -1))
    folder_spec = payload.get("folder")
    try:
        task = await aria2_call("aria2.tellStatus", [gid, ["files", "dir", "status"]])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="aria2 error: %s" % str(exc)[:200])
    target = None
    for f in (task or {}).get("files") or []:
        if int(f.get("index", -1)) == index:
            target = f
            break
    if target is None:
        raise HTTPException(status_code=404, detail="file not found in task")
    length = int(target.get("length") or 0)
    done = int(target.get("completedLength") or 0)
    if not length or done < length:
        raise HTTPException(status_code=400, detail="该文件还没下载完成")
    path = Path(target.get("path") or "")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在：%s" % path)
    folder_id = await _resolve_folder_id(db, folder_spec, True) if folder_spec else await _folder_for_gid(gid)
    folder_label = await _folder_name_by_id(folder_id)
    asyncio.create_task(_manual_upload_file(path, folder_id, folder_label))
    return {"ok": True, "queued": True, "name": path.name, "folder": folder_label}


@router.post("/api/task/{gid}/{action}")
async def up_task_action(gid: str, action: str, token: str = Depends(require_session)):
    if gid.startswith("ed2k:"):
        try:
            num = int(gid.split(":", 1)[1])
        except ValueError:
            raise HTTPException(status_code=400, detail="bad ed2k task id")
        try:
            await _mld_action(num, action)
            return {"ok": True, "kind": "ed2k"}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail="mldonkey error: " + str(exc)[:200])

    mapping = {
        "pause": "aria2.pause",
        "unpause": "aria2.unpause",
        "remove": "aria2.forceRemove",
        "forget": "aria2.removeDownloadResult",
    }
    method = mapping.get(action)
    if not method:
        raise HTTPException(status_code=400, detail="unsupported action")
    try:
        await aria2_call(method, [gid])
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        message = str(exc)[:200]
        logger.warning("aria2 %s failed for %s: %s", method, gid, message)

    # Removal is idempotent: a finished/removed task cannot be force-removed, so
    # fall back to dropping the download result and finally report success.
    if action == "remove":
        try:
            await aria2_call("aria2.removeDownloadResult", [gid])
            return {"ok": True, "note": "removed download result"}
        except Exception as exc:  # noqa: BLE001
            logger.info("removeDownloadResult also failed for %s: %s", gid, exc)
        return {"ok": True, "note": "already gone"}
    if action == "forget":
        return {"ok": True, "note": "already gone"}
    if action == "unpause":
        return {"ok": True, "note": "nothing to resume"}
    raise HTTPException(status_code=502, detail="aria2 error: " + message)


HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _claimed_hash(value):
    """Normalise a client supplied sha256 header, or None."""
    candidate = (value or "").strip().lower()
    return candidate if HEX64_RE.match(candidate) else None


async def _duplicate_response(sha256):
    existing = await hash_sync.find_by_hash(sha256)
    if existing is None:
        if sha256 in _inflight_hashes:
            return {
                "ok": True, "duplicate": True, "sha256": sha256, "pending": True,
                "message": "该文件已在上传队列中，无需重复上传",
            }
        return None
    return {
        "ok": True,
        "duplicate": True,
        "sha256": sha256,
        "existing": {
            "id": existing.id,
            "file_name": existing.file_name,
            "file_size": existing.file_size,
            "folder_id": existing.folder_id,
        },
        "message": "该文件已存在",
    }


@router.post("/api/upload")
async def up_upload(
    file: UploadFile = File(...),
    folder: str = Query(default=None, description="folder id or name; empty = root"),
    create_folder: int = Query(default=0, description="1 = create the folder if missing"),
    wait: int = Query(default=0, description="1 = block until telegram upload finishes"),
    relpath: str = Query(default=None, description="relative path of a dropped folder"),
    x_content_sha256: str = Header(default=None, description="client computed sha256"),
    token: str = Depends(require_write_auth),
    db: AsyncSession = Depends(get_db),
):
    folder_id = await _resolve_folder_id(db, folder, bool(create_folder))
    if relpath:
        folder_id = await _ensure_relpath(db, folder_id, relpath)
    claimed = _claimed_hash(x_content_sha256)
    if claimed:
        duplicate = await _duplicate_response(claimed)
        if duplicate is not None:
            return duplicate
    UPLOAD_TMP_DIR.mkdir(parents=True, exist_ok=True)
    display_name = Path(file.filename or "upload.bin").name or "upload.bin"
    target = UPLOAD_TMP_DIR / _fit_filename(display_name)
    written = 0
    _active_uploads.add(str(target))
    finished = False
    try:
        with open(target, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if MAX_UPLOAD_BYTES and written > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="file too large")
                out.write(chunk)
        digest = claimed
        if not digest:
            try:
                digest = sha256_of_file(target)
            except OSError:
                digest = None
        if digest and not claimed:
            existing = await hash_sync.find_by_hash(digest)
            if existing is not None:
                finished = True
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                return {
                    "ok": True,
                    "duplicate": True,
                    "sha256": digest,
                    "existing": {
                        "id": existing.id,
                        "file_name": existing.file_name,
                        "file_size": existing.file_size,
                        "folder_id": existing.folder_id,
                    },
                    "message": "该文件已存在",
                }
        if wait:
            _wait_lane = _lane_for_size(written)
            _start_active(_wait_lane, display_name, written, await _folder_name_by_id(folder_id))
            try:
                res = await upload_file_auto(
                    str(target), folder_id=folder_id, delete_after=True,
                    progress_cb=lambda cur, tot, _l=_wait_lane: _track_progress(_l, cur, tot),
                    display_name=display_name,
                )
            finally:
                _stop_active(_wait_lane)
            finished = True
            return {
                "ok": True,
                "parts": res["parts"],
                "file": (res["files"][0] if res["files"] else None),
                "files": res["files"],
            }
        queue_key = await enqueue_file_upload(target, folder_id, written, sha256=digest,
                                             display_name=display_name)
        finished = True
        return {
            "ok": True,
            "queued": True,
            "bytes": written,
            "name": display_name,
            "folder_id": folder_id,
            "queue_key": queue_key,
        }
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="upload failed: " + str(exc)[:300])
    finally:
        if not finished:
            _active_uploads.discard(str(target))
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass



# ------------------------------------------------------- resumable uploads
RESUME_DIR = UPLOAD_TMP_DIR / ".resume"
RESUME_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

# 同一个 key 同时只允许一个写入者：并发写会把 .part 写乱（大小对、内容错）
_RESUME_INFLIGHT: set = set()


@router.get("/api/upload/resume")
async def up_upload_resume(key: str = Query(...), token: str = Depends(require_write_auth)):
    """How many bytes of this upload session does the server already have?"""
    if not RESUME_KEY_RE.match(key or ""):
        raise HTTPException(status_code=400, detail="invalid key")
    part = RESUME_DIR / (key + ".part")
    received = part.stat().st_size if part.is_file() else 0
    return {"ok": True, "key": key, "received": received, "exists": part.is_file()}


async def _finish_resumed_upload(target, folder_id, written, digest, claimed, wait, display_name=None):
    """Same tail as a one-shot upload: dedupe then queue (or upload now)."""
    if digest and not claimed:
        existing = await hash_sync.find_by_hash(digest)
        if existing is not None:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            return {
                "ok": True, "duplicate": True, "sha256": digest,
                "existing": {
                    "id": existing.id, "file_name": existing.file_name,
                    "file_size": existing.file_size, "folder_id": existing.folder_id,
                },
                "message": "该文件已存在",
            }
    if wait:
        lane = _lane_for_size(written)
        _start_active(lane, display_name or target.name, written, await _folder_name_by_id(folder_id))
        try:
            res = await upload_file_auto(
                str(target), folder_id=folder_id, delete_after=True,
                progress_cb=lambda cur, tot, _l=lane: _track_progress(_l, cur, tot),
                sha256=digest, display_name=display_name,
            )
        finally:
            _stop_active(lane)
        return {
            "ok": True, "bytes": written, "parts": res["parts"],
            "file": (res["files"][0] if res["files"] else None),
            "files": res["files"],
        }
    queue_key = await enqueue_file_upload(target, folder_id, written, sha256=digest,
                                         display_name=display_name)
    return {
        "ok": True, "queued": True, "bytes": written, "name": display_name or target.name,
        "folder_id": folder_id, "queue_key": queue_key,
    }


async def _handle_resume(raw_request, key, offset, size, name, folder_id, claimed, wait):
    if not RESUME_KEY_RE.match(key or ""):
        raise HTTPException(status_code=400, detail="invalid key")
    if size <= 0:
        raise HTTPException(status_code=400, detail="size is required for resumable uploads")
    RESUME_DIR.mkdir(parents=True, exist_ok=True)
    part = RESUME_DIR / (key + ".part")
    if key in _RESUME_INFLIGHT:
        current = part.stat().st_size if part.is_file() else 0
        raise HTTPException(
            status_code=409,
            detail={"message": "another upload is writing this key", "received": current},
        )
    _RESUME_INFLIGHT.add(key)
    try:
        return await _handle_resume_locked(
            raw_request, key, part, offset, size, name, folder_id, claimed, wait
        )
    finally:
        _RESUME_INFLIGHT.discard(key)


async def _handle_resume_locked(raw_request, key, part, offset, size, name, folder_id, claimed, wait):
    current = part.stat().st_size if part.is_file() else 0
    if offset > current:
        raise HTTPException(
            status_code=409,
            detail={"message": "offset ahead of server", "received": current},
        )
    if offset < current:
        with open(part, "r+b") as fh:
            fh.truncate(offset)
        current = offset
    written = current
    with open(part, "ab") as out:
        async for chunk in raw_request.stream():
            if not chunk:
                continue
            written += len(chunk)
            if written > size:
                raise HTTPException(status_code=400, detail="more bytes than the declared size")
            out.write(chunk)
    if written < size:
        return {"ok": True, "partial": True, "received": written, "size": size}

    # assembled: move into the normal temp dir and hand it to the queue
    display_name = Path(name).name or "upload.bin"
    safe_name = _fit_filename(display_name)
    target = UPLOAD_TMP_DIR / safe_name
    try:
        part.replace(target)
    except OSError:
        shutil.copyfile(part, target)
        part.unlink(missing_ok=True)
    digest = claimed
    if not digest:
        try:
            digest = sha256_of_file(target)
        except OSError:
            digest = None
    logger.info("resumed upload finished: %s (%d bytes)", display_name, written)
    return await _finish_resumed_upload(target, folder_id, written, digest, claimed, wait,
                                        display_name=display_name)


@router.put("/api/upload/raw")
async def up_upload_raw(
    request: Request,
    name: str = Query(..., description="file name"),
    folder: str = Query(default=None, description="folder id or name; empty = root"),
    create_folder: int = Query(default=0, description="1 = create the folder if missing"),
    wait: int = Query(default=0, description="1 = block until telegram upload finishes"),
    check_only: int = Query(default=0, description="1 = only check the hash, no body needed"),
    relpath: str = Query(default=None, description="relative path of a dropped folder, e.g. A/B/C.mp4"),
    key: str = Query(default=None, description="resume session key: enables resumable upload"),
    offset: int = Query(default=0, description="resume: byte offset to continue from"),
    size: int = Query(default=0, description="resume: total file size"),
    x_content_sha256: str = Header(default=None, description="client computed sha256 (enables pre-check)"),
    token: str = Depends(require_write_auth),
    db: AsyncSession = Depends(get_db),
):
    _ensure_upload_space()
    folder_id = await _resolve_folder_id(db, folder, bool(create_folder))
    if relpath:
        folder_id = await _ensure_relpath(db, folder_id, relpath)
    """Stream a raw request body straight to Telegram (no multipart overhead)."""
    # Pre-check: reject a duplicate before a single byte of the body is read.
    claimed = _claimed_hash(x_content_sha256)
    if check_only:
        if not claimed:
            raise HTTPException(status_code=400, detail="check_only requires X-Content-SHA256")
        duplicate = await _duplicate_response(claimed)
        return duplicate or {"ok": True, "duplicate": False, "sha256": claimed}
    if claimed:
        duplicate = await _duplicate_response(claimed)
        if duplicate is not None:
            logger.info("pre-check hit for %s (sha256=%s)", name, claimed[:12])
            return duplicate
    if key:
        return await _handle_resume(request, key, offset, size, name, folder_id, claimed, bool(wait))
    UPLOAD_TMP_DIR.mkdir(parents=True, exist_ok=True)
    display_name = Path(name).name or "upload.bin"
    target = UPLOAD_TMP_DIR / _fit_filename(display_name)
    written = 0
    _active_uploads.add(str(target))
    finished = False
    try:
        with open(target, "wb") as out:
            async for chunk in request.stream():
                if not chunk:
                    continue
                written += len(chunk)
                if MAX_UPLOAD_BYTES and written > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="file too large")
                out.write(chunk)
        if written == 0:
            raise HTTPException(status_code=400, detail="empty body")
        digest = claimed
        if not digest:
            try:
                digest = sha256_of_file(target)
            except OSError:
                digest = None
        if digest and not claimed:
            existing = await hash_sync.find_by_hash(digest)
            if existing is not None:
                finished = True
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                return {
                    "ok": True,
                    "duplicate": True,
                    "sha256": digest,
                    "existing": {
                        "id": existing.id,
                        "file_name": existing.file_name,
                        "file_size": existing.file_size,
                        "folder_id": existing.folder_id,
                    },
                    "message": "该文件已存在",
                }
        if wait:
            _wait_lane = _lane_for_size(written)
            _start_active(_wait_lane, display_name, written, await _folder_name_by_id(folder_id))
            try:
                res = await upload_file_auto(
                    str(target), folder_id=folder_id, delete_after=True,
                    progress_cb=lambda cur, tot, _l=_wait_lane: _track_progress(_l, cur, tot),
                    display_name=display_name,
                )
            finally:
                _stop_active(_wait_lane)
            finished = True
            return {
                "ok": True,
                "bytes": written,
                "parts": res["parts"],
                "file": (res["files"][0] if res["files"] else None),
                "files": res["files"],
            }
        queue_key = await enqueue_file_upload(target, folder_id, written, sha256=digest,
                                             display_name=display_name)
        finished = True
        return {
            "ok": True,
            "queued": True,
            "bytes": written,
            "name": display_name,
            "folder_id": folder_id,
            "queue_key": queue_key,
        }
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="upload failed: " + str(exc)[:300])
    finally:
        if not finished:
            _active_uploads.discard(str(target))
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass



@router.get("/api/folders")
async def up_folders(token: str = Depends(require_write_auth), db: AsyncSession = Depends(get_db)):
    """List folders so scripts can pick a target."""
    user = await resolve_db_user(db)
    res = await db.execute(select(Folder).where(Folder.user_id == user.id).order_by(Folder.name))
    return {
        "folders": [
            {"id": f.id, "name": f.name, "parent_id": f.parent_id}
            for f in res.scalars().all()
        ]
    }


@router.get("/api/keys")
async def list_keys(token: str = Depends(require_session)):
    return {"keys": up_auth.list_api_keys()}


@router.post("/api/keys")
async def create_key(payload: dict, token: str = Depends(require_session)):
    label = ((payload or {}).get("label") or "api").strip()[:40]
    new_key = up_auth.create_api_key(label)
    return {"ok": True, "key": new_key, "label": label}


@router.delete("/api/keys/{key_id}")
async def delete_key(key_id: str, token: str = Depends(require_session)):
    if not up_auth.revoke_api_key(key_id):
        raise HTTPException(status_code=404, detail="key not found")
    return {"ok": True}

# ------------------------------------------------------------- content hashes
HASH_BACKFILL = {"running": False, "done": 0, "failed": 0, "total": 0, "current": "", "started": None}


async def _hash_backfill(limit=0, folder_id=None):
    """Compute sha256 for files already stored in telegram (streams, no temp file)."""
    from ..streaming import stream_file as _stream
    from ..telegram import get_message_from_channel, tg_client

    HASH_BACKFILL.update({
        "running": True, "done": 0, "failed": 0, "total": 0, "current": "", "started": _now(),
    })
    try:
        async with async_session() as db:
            stmt = select(StoredFile).where(StoredFile.sha256.is_(None)).order_by(StoredFile.file_size)
            if folder_id:
                stmt = stmt.where(StoredFile.folder_id == int(folder_id))
            rows = (await db.execute(stmt)).scalars().all()
        if limit:
            rows = rows[:limit]
        HASH_BACKFILL["total"] = len(rows)
        logger.info("hash backfill started for %d file(s)", len(rows))

        for file in rows:
            # let uploads win: pause while either lane is busy
            while any(_upload_states[lane]["active"] for lane in _upload_states):
                await asyncio.sleep(5)
            HASH_BACKFILL["current"] = file.file_name
            try:
                message = await get_message_from_channel(file.channel_message_id)
                if message is None:
                    raise RuntimeError("message not found")
                digest = hashlib.sha256()
                last = max(0, int(file.file_size) - 1)
                async for chunk in _stream(tg_client, message, 0, last):
                    digest.update(chunk)
                async with async_session() as db:
                    await db.execute(
                        update(StoredFile).where(StoredFile.id == file.id).values(sha256=digest.hexdigest())
                    )
                    await db.commit()
                HASH_BACKFILL["done"] += 1
            except Exception as exc:  # noqa: BLE001
                HASH_BACKFILL["failed"] += 1
                logger.warning("hash backfill failed for %s: %s", file.file_name, exc)
    finally:
        HASH_BACKFILL["running"] = False
        HASH_BACKFILL["current"] = ""
        logger.info(
            "hash backfill finished: done=%s failed=%s total=%s",
            HASH_BACKFILL["done"], HASH_BACKFILL["failed"], HASH_BACKFILL["total"],
        )


@router.post("/api/hash/backfill")
async def up_hash_backfill(
    limit: int = Query(default=0),
    folder: int = Query(default=0, description="only hash files in this folder id"),
    token: str = Depends(require_session),
):
    """Start (or check) the sha256 backfill for files already in telegram."""
    if HASH_BACKFILL.get("running"):
        return {"ok": True, "started": False, "status": dict(HASH_BACKFILL)}
    asyncio.create_task(_hash_backfill(limit, folder or None))
    return {"ok": True, "started": True, "status": dict(HASH_BACKFILL)}


@router.get("/api/hash/status")
async def up_hash_status(token: str = Depends(require_session)):
    return dict(HASH_BACKFILL)


@router.post("/api/sync/run")
async def up_sync_run(token: str = Depends(require_session)):
    """Run one reconciliation pass now."""
    if hash_sync.STATUS.get("running"):
        return {"ok": True, "started": False, "status": dict(hash_sync.STATUS)}
    asyncio.create_task(hash_sync.sync_once())
    return {"ok": True, "started": True, "status": dict(hash_sync.STATUS)}


@router.get("/api/sync/status")
async def up_sync_status(token: str = Depends(require_session)):
    return dict(hash_sync.STATUS)


@router.post("/api/upload/stop")
async def up_upload_stop(lane: str = Query(default="all"), token: str = Depends(require_session)):
    """Abort the upload currently running on a lane (or all lanes)."""
    if lane in ("all", "", None):
        _upload_stop["small"] = True
        _upload_stop["big"] = True
    elif lane in _upload_stop:
        _upload_stop[lane] = True
    else:
        raise HTTPException(status_code=400, detail="lane must be small, big or all")
    logger.warning("upload stop requested (lane=%s)", lane)
    return {"ok": True, "stop": dict(_upload_stop)}


@router.get("/api/queue")
async def up_queue(token: str = Depends(require_session)):
    """Live view of both telegram upload lanes."""
    pending = [i for i in _queue_view if i.get("gid") not in _processed_gids]
    if len(pending) != len(_queue_view):
        _queue_view[:] = pending

    actives = []
    for lane in LANES:
        state = _upload_states[lane]
        if state.get("active"):
            item = dict(state)
            item["lane"] = lane
            actives.append(item)

    return {
        "active": actives[0] if actives else None,
        "actives": actives,
        "pending": list(pending),
        "pending_count": len(pending),
        "lanes": {
            lane: {
                "pending": _get_queue(lane).qsize(),
                "busy": bool(_upload_states[lane].get("active")),
                "limit_bytes": LANE_SPLIT_BYTES,
            }
            for lane in LANES
        },
    }


@router.get("/api/failed")
async def up_failed(token: str = Depends(require_session)):
    items = []
    for entry in _load_failed():
        item = dict(entry)
        p = Path(str(entry.get("path") or ""))
        item["exists"] = p.is_file()
        item["size"] = p.stat().st_size if p.is_file() else 0
        items.append(item)
    return {"items": items}


@router.post("/api/failed/retry")
async def up_failed_retry(payload: dict, token: str = Depends(require_session)):
    target_id = (payload or {}).get("id")
    todo = [i for i in _load_failed() if not target_id or i.get("id") == target_id]
    if not todo:
        raise HTTPException(status_code=404, detail="nothing to retry")
    results = []
    for entry in todo:
        p = Path(str(entry.get("path") or ""))
        if not p.is_file():
            results.append({"id": entry.get("id"), "ok": False, "error": "file missing"})
            continue
        try:
            res = await upload_file_auto(
                str(p), folder_id=entry.get("folder_id"), delete_after=True
            )
            _drop_failure(entry.get("id"))
            results.append({
                "id": entry.get("id"),
                "ok": True,
                "file_ids": [f.get("id") for f in res["files"]],
            })
            logger.info("retry succeeded for %s", p.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("retry failed for %s: %s", p.name, exc)
            _record_failure(p, exc, folder_id=entry.get("folder_id"))
            results.append({"id": entry.get("id"), "ok": False, "error": str(exc)[:200]})
    return {"ok": True, "results": results}


@router.delete("/api/failed/{entry_id}")
async def up_failed_delete(
    entry_id: str,
    purge: int = Query(default=1, description="1 = also delete the file on disk"),
    token: str = Depends(require_session),
):
    removed = _drop_failure(entry_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="entry not found")
    if purge:
        p = Path(str(removed.get("path") or ""))
        try:
            p.unlink(missing_ok=True)
        except OSError as exc:  # noqa: BLE001
            logger.warning("could not delete %s: %s", p, exc)
    return {"ok": True}


@router.get("/api/processed")
async def up_processed(limit: int = 20, token: str = Depends(require_session),
                       db: AsyncSession = Depends(get_db)):
    """最近入库的文件（直接查库，覆盖网页/API/aria2 所有上传途径）。"""
    rows = await db.execute(
        select(StoredFile, Folder)
        .outerjoin(Folder, Folder.id == StoredFile.folder_id)
        .order_by(StoredFile.created_at.desc())
        .limit(max(1, min(limit, 100)))
    )
    items = []
    for f, folder in rows.all():
        items.append({
            "status": "done",
            "name": f.file_name,
            "size": f.file_size,
            "time": f.created_at.strftime("%Y-%m-%d %H:%M:%S") if f.created_at else "",
            "folder": folder.name if folder else "根目录",
            "files": [{"id": f.id, "name": f.file_name, "size": f.file_size}],
        })
    return {"items": items}