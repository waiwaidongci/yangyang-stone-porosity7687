"""Shift handover API: neighbor libraries, safety selection, slot desk, orders."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require_roles
from src.schemas.desk import CapacityInput, InstallInput, LibraryInput, OrderInput, SelectionInput
from src.services import shift_desk

router = APIRouter(tags=["Shift library handover"])

_OPERATORS = require_roles(Role.ANALYST, Role.REVIEWER)


# ------------------------------------------------------------- neighbor libraries

@router.get("/api/neighbor-libraries")
def list_libraries(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return shift_desk.list_libraries(limit, offset)


@router.post("/api/neighbor-libraries", status_code=201)
def register_library(
    data: LibraryInput,
    user=Depends(_OPERATORS),
):
    if not write_allowed(f"library-register:{user['id']}", 20):
        raise Problem(429, "library_limited", "Library registration quota reached.")
    return shift_desk.register_library(user["id"], data)


@router.get("/api/neighbor-libraries/{library_id}")
def library_detail(library_id: UUID, _user=Depends(current_user)):
    return shift_desk.library_detail(library_id)


# ------------------------------------------------------------------ selection

@router.post("/api/shift-selection")
def select_libraries(
    data: SelectionInput,
    user=Depends(current_user),
):
    if not write_allowed(f"shift-selection:{user['id']}", 30):
        raise Problem(429, "selection_limited", "Selection quota reached.")
    decision = shift_desk.run_selection(
        data.dataset_id, data.parameters, library_ids=data.library_ids, actor_id=user["id"]
    )
    return shift_desk.selection_response(decision)


# ----------------------------------------------------------------------- desk

@router.get("/api/shift-desk")
def desk_snapshot(_user=Depends(current_user)):
    return shift_desk.desk_snapshot()


@router.put("/api/shift-desk/capacity")
def set_capacity(data: CapacityInput, user=Depends(_OPERATORS)):
    return shift_desk.set_capacity(user["id"], data.capacity)


# --------------------------------------------------------------------- orders

@router.post("/api/shift-orders/recompute")
def recompute_queued(user=Depends(_OPERATORS)):
    if not write_allowed(f"shift-recompute:{user['id']}", 20):
        raise Problem(429, "recompute_limited", "Recompute quota reached.")
    return {"orders": shift_desk.recompute_queued_orders()}


@router.post("/api/shift-orders", status_code=201)
def create_order(
    data: OrderInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(_OPERATORS),
):
    if not write_allowed(f"shift-order:{user['id']}", 60):
        raise Problem(429, "order_limited", "Order quota reached.")
    return shift_desk.create_order(user["id"], data, key)


@router.get("/api/shift-orders")
def list_orders(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return shift_desk.list_orders(limit, offset)


@router.get("/api/shift-orders/{order_id}")
def order_detail(order_id: UUID, _user=Depends(current_user)):
    return shift_desk.order_detail(order_id)


@router.post("/api/shift-orders/{order_id}/close")
def close_order(
    order_id: UUID,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(_OPERATORS),
):
    if not write_allowed(f"shift-close:{user['id']}", 60):
        raise Problem(429, "close_limited", "Close quota reached.")
    return shift_desk.close_order(user["id"], order_id, key)


# ------------------------------------------------------------------ installation

@router.post("/api/shift-desk/install")
def install_library(
    data: InstallInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(_OPERATORS),
):
    if not write_allowed(f"shift-install:{user['id']}", 20):
        raise Problem(429, "install_limited", "Install quota reached.")
    return shift_desk.install_library(user["id"], data, key)
