"""Minimal drive index endpoint for TelePlayDrive local index (P2-2)."""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models import File, Folder, User
from ..auth import get_current_user

router = APIRouter()


@router.get("/drive/index")
async def drive_index(
    since: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(5000, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Bulk/incremental index: folders + files for the owner.
    since=ISO8601 -> only rows updated after it; omit -> full (paginated files)."""
    dt = None
    if since:
        try:
            dt = datetime.fromisoformat(since.replace("Z", ""))
        except ValueError:
            raise HTTPException(status_code=400, detail="bad since")
    qf = select(Folder).where(Folder.user_id == user.id)
    qi = select(File).where(File.user_id == user.id)
    qc = select(func.count()).select_from(File).where(File.user_id == user.id)
    if dt is not None:
        qf = qf.where(Folder.updated_at > dt)
        qi = qi.where(File.updated_at > dt)
        qc = qc.where(File.updated_at > dt)
    folders = (await db.execute(qf)).scalars().all()
    total = (await db.execute(qc)).scalar() or 0
    files = (await db.execute(
        qi.order_by(File.id).offset((page - 1) * per_page).limit(per_page)
    )).scalars().all()
    return {
        "ts": datetime.utcnow().isoformat(),
        "since": since,
        "total": total,
        "page": page,
        "per_page": per_page,
        "folders": [
            {"id": f.id, "parent_id": f.parent_id, "name": f.name,
             "updated_at": f.updated_at.isoformat() if f.updated_at else None,
             "is_private": f.is_private}
            for f in folders
        ],
        "files": [
            {"id": f.id, "folder_id": f.folder_id, "file_name": f.file_name,
             "file_size": f.file_size, "mime_type": f.mime_type,
             "updated_at": f.updated_at.isoformat() if f.updated_at else None,
             "sha256": f.sha256, "channel_message_id": f.channel_message_id}
            for f in files
        ],
    }