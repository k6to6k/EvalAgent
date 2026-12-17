"""Local account sessions, password hashing and persisted login throttling."""

import secrets
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from ..db import lock_scope
from ..models import LoginRate, Session, User, now
from ..models_v13 import V13Exposure
from ..schemas import Login, UserCreate, UserRestore, UserUpdate
from ..security import (
    Actor,
    ApiError,
    Db,
    check_password,
    digest,
    expiry,
    hash_password,
    origin_allowed,
    require_role,
    user_view,
)
from ..services.common import audit

router = APIRouter()


async def require_account_admin(actor: User, db: Db) -> None:
    require_role(actor, "admin")
    await lock_scope(db, "s4-account-management")
    current = await db.scalar(select(User).where(User.id == actor.id).execution_options(populate_existing=True))
    if current is None or not current.active or current.deleted_at is not None:
        raise ApiError(401, "UNAUTHENTICATED", "会话已失效")
    require_role(current, "admin")


@router.post("/auth/login")
async def login(body: Login, request: Request, response: Response, db: Db) -> dict[str, Any]:
    if not origin_allowed(request, request.headers.get("origin")):
        raise ApiError(403, "ORIGIN_REJECTED", "请求来源不允许")
    key = digest(
        f"{request.client.host if request.client else 'unknown'}:{body.username.casefold()}"
    )
    await db.execute(
        insert(LoginRate).values(key=key, count=0, window_start=now()).on_conflict_do_nothing()
    )
    rate = await db.scalar(select(LoginRate).where(LoginRate.key == key).with_for_update())
    assert rate is not None
    if now() - rate.window_start > timedelta(minutes=15):
        rate.count, rate.window_start = 0, now()
    if rate.count >= request.app.state.settings.login_limit:
        raise ApiError(429, "LOGIN_RATE_LIMIT", "尝试次数过多，请稍后再试")
    user = await db.scalar(select(User).where(
        User.username == body.username, User.deleted_at.is_(None),
    ).with_for_update())
    if not user or not user.active or not check_password(user.password_hash, body.password):
        rate.count += 1
        audit(db, request, None, "LOGIN_FAILED", None)
        await db.commit()
        raise ApiError(401, "INVALID_CREDENTIALS", "账号或密码不正确")
    rate.count = 0
    token, csrf = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    db.add(
        Session(
            user_id=user.id,
            token_hash=digest(token),
            csrf_hash=digest(csrf),
            csrf_token=csrf,
            expires_at=expiry(request.app.state.settings.session_hours),
        )
    )
    response.set_cookie(
        "s4_session",
        token,
        httponly=True,
        secure=request.app.state.settings.cookie_secure_enabled,
        # The preview runs the web UI and the API as two ports on one host;
        # "strict" would drop the session cookie on that cross-port hop while
        # still being same-site, so "lax" keeps the double-blind demo usable.
        samesite="lax",
        max_age=request.app.state.settings.session_hours * 3600,
        path="/",
    )
    audit(db, request, user.id, "LOGIN_SUCCESS", user.id)
    return {"user": user_view(user), "csrf_token": csrf}


@router.get("/auth/me")
async def me(request: Request, actor: Actor) -> dict[str, Any]:
    return {"user": user_view(actor), "csrf_token": request.state.auth_session.csrf_token}


@router.post("/auth/logout")
async def logout(request: Request, response: Response, actor: Actor, db: Db) -> dict[str, bool]:
    request.state.auth_session.revoked = True
    response.delete_cookie("s4_session", path="/", secure=request.app.state.settings.cookie_secure_enabled)
    audit(db, request, actor.id, "LOGOUT", actor.id)
    return {"ok": True}


@router.get("/users")
async def users(
    actor: Actor, db: Db, offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=500),
    deleted: bool = False,
) -> dict[str, Any]:
    if deleted:
        require_role(actor, "admin")
    else:
        require_role(actor, "admin", "lead")
    visible_users = User.deleted_at.is_not(None) if deleted else User.deleted_at.is_(None)
    rows = (
        await db.scalars(
            select(User).where(visible_users).order_by(User.created_at, User.id).offset(offset).limit(limit)
        )
    ).all()
    return {
        "items": [user_view(user) for user in rows],
        "total": await db.scalar(select(func.count()).select_from(User).where(visible_users)),
        "offset": offset,
        "limit": limit,
    }


@router.post("/users", status_code=201)
async def create_user(body: UserCreate, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    await require_account_admin(actor, db)
    conflicts = (await db.scalars(select(User).where(or_(
        User.username == body.username, User.person_id == body.person_id,
    )))).all()
    for existing in conflicts:
        if existing.deleted_at is not None:
            field = "登录名" if existing.username == body.username else "人员标识"
            raise ApiError(409, "DELETED_ACCOUNT_EXISTS", f"{field}由已删除账号保留。若为同一人，请从「已删除账号」恢复原账号。")
    if conflicts:
        if any(existing.username == body.username for existing in conflicts):
            raise ApiError(409, "USERNAME_IN_USE", "该登录名已被使用，请管理原账号或选择其他登录名。")
        raise ApiError(409, "PERSON_ID_IN_USE", "该人员标识已绑定账号，请管理原账号。")
    user = User(
        username=body.username,
        display_name=body.display_name,
        person_id=body.person_id,
        roles=list(dict.fromkeys(body.roles)),
        password_hash=hash_password(body.password),
    )
    db.add(user)
    await db.flush()
    audit(db, request, actor.id, "USER_CREATED", user.id, {"roles": user.roles})
    return user_view(user)


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str, body: UserUpdate, request: Request, actor: Actor, db: Db
) -> dict[str, Any]:
    await require_account_admin(actor, db)
    user = await db.get(User, user_id, with_for_update=True)
    if not user or user.deleted_at is not None:
        raise ApiError(404, "NOT_FOUND", "账号不存在")
    if user.id == actor.id and (
        body.active is False or (body.roles is not None and "admin" not in body.roles)
    ):
        raise ApiError(409, "SELF_ADMIN_LOCKOUT", "不能移除当前管理员本人的管理权限")
    if body.active is not None:
        user.active = body.active
    if body.roles is not None:
        user.roles = list(dict.fromkeys(body.roles))
    if body.password:
        user.password_hash = hash_password(body.password)
    await db.execute(update(Session).where(Session.user_id == user.id).values(revoked=True))
    audit(
        db, request, actor.id, "USER_UPDATED", user.id, {"active": user.active, "roles": user.roles}
    )
    return user_view(user)


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, request: Request, actor: Actor, db: Db) -> dict[str, bool]:
    await require_account_admin(actor, db)
    if user_id == actor.id:
        raise ApiError(409, "SELF_ADMIN_LOCKOUT", "不能删除当前登录的管理员账号")
    user = await db.get(User, user_id)
    if user is None:
        return {"deleted": True}
    # Exposure records are keyed by person ID rather than a user foreign key.
    await lock_scope(db, "v13-person:" + user.person_id)
    await db.refresh(user, with_for_update=True)
    if await db.scalar(select(V13Exposure.id).where(V13Exposure.person_id == user.person_id).limit(1)):
        raise ApiError(409, "ACCOUNT_HAS_BUSINESS_RECORDS", "该账号关联盲审接触记录，请使用停用。")
    await db.execute(delete(Session).where(Session.user_id == user_id))
    await db.delete(user)
    try:
        await db.flush()
    except IntegrityError as failure:
        if getattr(failure.orig, "sqlstate", None) == "23503":
            raise ApiError(409, "ACCOUNT_HAS_BUSINESS_RECORDS", "该账号关联任务或其他业务记录，请使用停用。") from None
        raise
    audit(db, request, actor.id, "USER_DELETED", user_id, {"permanent": True})
    return {"deleted": True}


@router.post("/users/{user_id}/restore")
async def restore_user(
    user_id: str, body: UserRestore, request: Request, actor: Actor, db: Db,
) -> dict[str, Any]:
    await require_account_admin(actor, db)
    user = await db.get(User, user_id, with_for_update=True)
    if user is None:
        raise ApiError(404, "NOT_FOUND", "账号不存在")
    if user.deleted_at is None:
        raise ApiError(409, "ACCOUNT_NOT_DELETED", "该账号已在工作账号列表中")
    user.password_hash = hash_password(body.password)
    if body.display_name is not None:
        user.display_name = body.display_name
    user.deleted_at = None
    user.active = True
    await db.execute(update(Session).where(Session.user_id == user.id).values(revoked=True))
    audit(db, request, actor.id, "USER_RESTORED", user.id)
    return user_view(user)
