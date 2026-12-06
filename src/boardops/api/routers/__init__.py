"""BoardOps-Agent 按业务域拆分的 FastAPI APIRouter 集合。"""

from __future__ import annotations

from boardops.api.routers.agent import router as agent_router
from boardops.api.routers.auth_iam import router as auth_iam_router
from boardops.api.routers.chat import router as chat_router
from boardops.api.routers.ops_eval import router as ops_eval_router
from boardops.api.routers.plugins import router as plugins_router
from boardops.api.routers.rag import router as rag_router
from boardops.api.routers.system import router as system_router

ALL_ROUTERS = (
    system_router,
    rag_router,
    agent_router,
    ops_eval_router,
    auth_iam_router,
    plugins_router,
    chat_router,
)

__all__ = [
    "ALL_ROUTERS",
    "agent_router",
    "auth_iam_router",
    "chat_router",
    "ops_eval_router",
    "plugins_router",
    "rag_router",
    "system_router",
]
