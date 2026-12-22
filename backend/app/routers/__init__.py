"""
Router package initialization.
"""
from .files import router as files_router
from .folders import router as folders_router
from .streaming import router as streaming_router
from .auth import router as auth_router
from .tv import router as tv_router
from .up import router as up_router

__all__ = ["files_router", "folders_router", "streaming_router", "auth_router", "tv_router", "up_router"]

from .drive import router as drive_router
