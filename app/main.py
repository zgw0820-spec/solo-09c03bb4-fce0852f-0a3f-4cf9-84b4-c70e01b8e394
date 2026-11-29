"""FastAPI 应用与路由。"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI, HTTPException, Response, status

from . import allocator
from .collector import load_inventory
from .config import settings
from .database import ConnectionPool
from .inventory_view import build_inventory
from .models import (
    ErrorResponse,
    ReservationRequest,
    ReservationResponse,
    ReservationSummary,
)


_pool: ConnectionPool | None = None


def get_conn() -> sqlite3.Connection:
    assert _pool is not None, "应用尚未初始化"
    return _pool.get()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    global _pool
    inventory = load_inventory(settings)
    _pool = ConnectionPool(settings.db_path)
    _pool.initialize(inventory, source=settings.inventory_file or "sysfs")
    yield
    _pool.close()
    _pool = None


app = FastAPI(
    title="DPDK 双口转发容器资源预留 API",
    version="1.0.0",
    description=(
        "单机 CPU 整核 / 2 MiB 大页 / SR-IOV VF 预留服务。"
        "两块网卡各取一个 VF，与整核、大页落在同一 NUMA 节点；"
        "同 IOMMU 组只给一个容器；无解整笔退回。"
    ),
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/inventory")
def inventory() -> dict:
    return build_inventory(get_conn())


@app.post(
    "/reservations",
    response_model=ReservationResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"model": ErrorResponse, "description": "无可行组合或容器 ID 重复"},
    },
)
def create_reservation(req: ReservationRequest) -> ReservationResponse:
    try:
        return allocator.reserve(get_conn(), req)
    except allocator.AllocationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@app.get("/reservations", response_model=list[ReservationSummary])
def list_reservations() -> list[ReservationSummary]:
    return allocator.list_reservations(get_conn())


@app.get(
    "/reservations/{container_id}",
    response_model=ReservationSummary,
    responses={404: {"model": ErrorResponse}},
)
def get_reservation(container_id: str) -> ReservationSummary:
    result = allocator.get_reservation(get_conn(), container_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"容器 {container_id} 无预留记录")
    return result


@app.delete(
    "/reservations/{container_id}",
    responses={404: {"model": ErrorResponse}},
)
def delete_reservation(container_id: str) -> Response:
    removed = allocator.release(get_conn(), container_id)
    if not removed:
        raise HTTPException(status_code=404, detail=f"容器 {container_id} 无预留记录")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
