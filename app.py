from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from config import AppConfig
from database import PAGE_SIZE, USER_ACTIVITY_REFRESH_INTERVAL, Database
from lottery import LOTTERIES, LotteryDefinition, get_lottery, normalize_count, validate_selection
from random_engine import RandomNumberService
from security import load_session_secret, new_csrf_token, password_signature, valid_csrf


HISTORY_CLEANUP_INTERVAL_SECONDS = 60 * 60
BEIJING_TZ = timezone(timedelta(hours=8))
PAGE = Query(1, ge=1, le=10_000_000)

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_beijing_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _compute_asset_version(static_dir: Path) -> str:
    digest = hashlib.sha256()
    found = False
    for name in ("style.css", "app.js"):
        asset = static_dir / name
        if asset.is_file():
            digest.update(asset.read_bytes())
            found = True
    return digest.hexdigest()[:10] if found else "1"


def _parse_lottery(value: Any) -> LotteryDefinition:
    try:
        if not isinstance(value, str):
            raise ValueError("彩票类型必须为字符串")
        return get_lottery(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _parse_count(lottery: LotteryDefinition, value: Any = None) -> int:
    if value in (None, ""):
        raw = None
    elif isinstance(value, bool):
        raw = value
    elif isinstance(value, int):
        raw = value
    elif isinstance(value, str) and re.fullmatch(r"\d{1,2}", value.strip()):
        raw = int(value.strip())
    else:
        raw = value
    try:
        return normalize_count(lottery.key, raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _is_trusted_proxy(peer: str, trusted_proxies: tuple[str, ...] = ()) -> bool:
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if not trusted_proxies:
        return ip.is_loopback
    return any(ip in ipaddress.ip_network(entry, strict=False) for entry in trusted_proxies)


def _client_ip(
    request: Request,
    trust_proxy: bool = True,
    trusted_proxies: tuple[str, ...] = (),
    client_ip_header: str = "x-forwarded-for",
) -> str:
    peer = request.client.host if request.client else "unknown"
    if not trust_proxy or not _is_trusted_proxy(peer, trusted_proxies):
        return peer
    # Only use the configured header, never fall back to a different one.
    values = request.headers.getlist(client_ip_header) if hasattr(request.headers, "getlist") else [
        request.headers.get(client_ip_header, "")
    ]
    if len(values) != 1:
        return peer
    raw = values[0]
    hops = raw.split(",") if client_ip_header == "x-forwarded-for" else [raw]
    current = peer
    for hop in reversed(hops):
        if not _is_trusted_proxy(current, trusted_proxies):
            break
        try:
            current = str(ipaddress.ip_address(hop.strip()))
        except ValueError:
            return peer
    return current


async def _payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    # Bound both streamed and fixed-size bodies before JSON/form parsing.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            raise HTTPException(413, "请求内容过大")
        body.extend(chunk)

    async def receive_body():
        return {"type": "http.request", "body": bytes(body), "more_body": False}

    request = Request(request.scope, receive_body)
    if content_type == "application/json":
        try:
            data = await request.json()
        except (ValueError, RecursionError) as exc:
            raise HTTPException(400, "JSON 格式无效") from exc
    elif content_type in {"multipart/form-data", "application/x-www-form-urlencoded"}:
        try:
            async with request.form(max_files=0, max_fields=16) as form:
                data = dict(form)
        except ValueError as exc:
            raise HTTPException(400, "表单格式无效") from exc
    else:
        raise HTTPException(415, "不支持的请求格式")
    if not isinstance(data, dict) or any(
        not isinstance(v, str) and k != "count" for k, v in data.items()
    ):
        raise HTTPException(400, "请求字段类型无效")
    try:
        for value in data.values():
            if isinstance(value, str):
                value.encode("utf-8")
    except UnicodeError as exc:
        raise HTTPException(400, "请求字符无效") from exc
    return data


def _write_csrf(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token:
        token = new_csrf_token()
        request.session["csrf_token"] = token
    return str(token)


def _check_csrf(request: Request, supplied: Any = None) -> None:
    expected = request.session.get("csrf_token")
    supplied = supplied or request.headers.get("X-CSRF-Token")
    if not valid_csrf(str(expected or ""), str(supplied or "")):
        raise HTTPException(status_code=403, detail="CSRF token invalid or missing")


def _clear_auth_session(request: Request) -> None:
    request.session.pop("user_id", None)
    request.session.pop("pwd_sig", None)


def _current_user(request: Request, db: Database) -> dict[str, Any] | None:
    raw_id = request.session.get("user_id")
    pwd_sig = request.session.get("pwd_sig")
    if raw_id is None or not pwd_sig:
        if raw_id is not None or pwd_sig is not None:
            _clear_auth_session(request)
        return None
    try:
        user = db.get_user(int(raw_id))
    except (TypeError, ValueError):
        user = None
    if user is None or not db.can_sign_in(user):
        _clear_auth_session(request)
        return None
    expected_sig = password_signature(user["password_hash"])
    if not hmac.compare_digest(str(pwd_sig), expected_sig):
        _clear_auth_session(request)
        return None
    now = datetime.now(timezone.utc)
    if user["last_active_at"] < (now - USER_ACTIVITY_REFRESH_INTERVAL).isoformat():
        db.touch_user_active(user["id"], now=now)
    return user


def _require_user(request: Request, db: Database) -> dict[str, Any]:
    user = _current_user(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    return user


def _safe_next(value: Any, default: str = "/") -> str:
    candidate = str(value or "").strip()
    if any(ord(char) < 32 for char in candidate) or not candidate.startswith("/") or candidate.startswith("//") or "\\" in candidate:
        return default
    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc:
        return default
    return candidate


def _next_query(next_path: str) -> str:
    if not next_path or next_path == "/":
        return ""
    return f"?{urlencode({'next': next_path})}"


def _login_redirect(next_path: str) -> RedirectResponse:
    return RedirectResponse(f"/login?{urlencode({'next': _safe_next(next_path, '/analysis')})}", status_code=303)


def _csv_safe(value: Any) -> str:
    text = "" if value is None else str(value)
    stripped = text.lstrip()
    if text.startswith(("\t", "\r", "\n")) or (stripped and stripped[0] in {"=", "+", "-", "@"}):
        return f"'{text}"
    return text


def _template_context(
    request: Request,
    *,
    csrf_token: str,
    user: dict[str, Any] | None,
    lottery: LotteryDefinition,
    count: int,
    active: str,
    asset_version: str,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "request": request,
        "csrf_token": csrf_token,
        "user": user,
        "lotteries": list(LOTTERIES.values()),
        "current_lottery": lottery,
        "current_lottery_key": lottery.key,
        "current_count": count,
        "active": active,
        "asset_version": asset_version,
        **extra,
    }


async def _retention_loop(db: Database) -> None:
    while True:
        await asyncio.sleep(HISTORY_CLEANUP_INTERVAL_SECONDS)
        for cleanup in (db.purge_expired, db.purge_expired_rate_events, db.purge_inactive_users):
            try:
                await asyncio.to_thread(cleanup)
            except Exception:
                logger.exception("Failed to run %s", cleanup.__name__)


def create_app(
    config: AppConfig | None = None,
    random_service: RandomNumberService | None = None,
) -> FastAPI:
    config = config or AppConfig.from_env()
    db = Database(config.db_path, config)
    db.purge_expired()
    db.purge_expired_rate_events()
    db.purge_inactive_users()
    service = random_service or RandomNumberService()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        cleanup_task = asyncio.create_task(_retention_loop(db))
        try:
            yield
        finally:
            cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cleanup_task

    app = FastAPI(title="AI幸运猜数字", lifespan=lifespan)
    app.state.config = config
    app.state.db = db
    app.state.random_service = service

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=load_session_secret(config.data_dir, config.session_secret),
        max_age=60 * 60 * 24 * 30,
        same_site="lax",
        https_only=config.cookie_secure,
    )
    static_dir = config.base_dir / "static"
    templates_dir = config.base_dir / "templates"
    asset_version = _compute_asset_version(static_dir)
    templates = Jinja2Templates(directory=str(templates_dir))
    templates.env.filters["beijing_time"] = _format_beijing_time
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/healthz")
    async def healthz():
        try:
            await asyncio.to_thread(db.ping)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, lottery: str = "kl8", count: str | None = None):
        definition = _parse_lottery(lottery)
        count_value = _parse_count(definition, count)
        user = _current_user(request, db)
        return templates.TemplateResponse(
            request=request,
            name="home.html",
            context=_template_context(
                request,
                csrf_token=_write_csrf(request),
                user=user,
                lottery=definition,
                count=count_value,
                active="home",
                asset_version=asset_version,
            ),
        )

    @app.get("/api/csrf")
    def csrf(request: Request):
        return {"csrf_token": _write_csrf(request)}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/"):
        next_path = _safe_next(next)
        if _current_user(request, db) is not None:
            return RedirectResponse(next_path, status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context=_template_context(
                request,
                csrf_token=_write_csrf(request),
                user=None,
                lottery=LOTTERIES["kl8"],
                count=11,
                active="member",
                asset_version=asset_version,
                title="登录",
                action="/login",
                next_path=next_path,
                next_query=_next_query(next_path),
                username_value="",
                nickname_value="",
                error="",
            ),
        )

    @app.post("/login")
    async def login(request: Request):
        data = await _payload(request)
        _check_csrf(request, data.get("csrf_token"))
        next_path = _safe_next(data.get("next"))
        next_query = _next_query(next_path)
        username_value = str(data.get("username", "")).strip()
        client_ip = _client_ip(request, config.trust_proxy, config.trusted_proxies, config.client_ip_header)
        allowed = await asyncio.to_thread(
            db.allow_rate,
            f"auth:login:{client_ip}",
            config.auth_rate_limit,
            config.rate_window_seconds,
        )
        if not allowed:
            return templates.TemplateResponse(
                request=request,
                name="auth.html",
                status_code=429,
                context=_template_context(
                    request,
                    csrf_token=_write_csrf(request),
                    user=None,
                    lottery=LOTTERIES["kl8"],
                    count=11,
                    active="member",
                    asset_version=asset_version,
                    title="登录",
                    action="/login",
                    next_path=next_path,
                    next_query=next_query,
                    username_value=username_value,
                    nickname_value="",
                    error="登录尝试过于频繁，请稍后再试",
                ),
            )
        user = await asyncio.to_thread(db.authenticate, username_value, str(data.get("password", "")))
        if user is None:
            return templates.TemplateResponse(
                request=request,
                name="auth.html",
                status_code=401,
                context=_template_context(
                    request,
                    csrf_token=_write_csrf(request),
                    user=None,
                    lottery=LOTTERIES["kl8"],
                    count=11,
                    active="member",
                    asset_version=asset_version,
                    title="登录",
                    action="/login",
                    next_path=next_path,
                    next_query=next_query,
                    username_value=username_value,
                    nickname_value="",
                    error="用户名或密码错误",
                ),
            )
        request.session["user_id"] = user["id"]
        request.session["pwd_sig"] = password_signature(user["password_hash"])
        request.session["csrf_token"] = new_csrf_token()
        return RedirectResponse(next_path, status_code=303)

    @app.get("/register", response_class=HTMLResponse)
    def register_page(request: Request, next: str = "/"):
        next_path = _safe_next(next)
        if _current_user(request, db) is not None:
            return RedirectResponse(next_path, status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context=_template_context(
                request,
                csrf_token=_write_csrf(request),
                user=None,
                lottery=LOTTERIES["kl8"],
                count=11,
                active="member",
                asset_version=asset_version,
                title="注册",
                action="/register",
                next_path=next_path,
                next_query=_next_query(next_path),
                username_value="",
                nickname_value="",
                error="",
            ),
        )

    @app.post("/register")
    async def register(request: Request):
        data = await _payload(request)
        _check_csrf(request, data.get("csrf_token"))
        next_path = _safe_next(data.get("next"))
        next_query = _next_query(next_path)
        username_value = str(data.get("username", "")).strip()
        nickname_value = str(data.get("nickname", "")).strip()
        client_ip = _client_ip(request, config.trust_proxy, config.trusted_proxies, config.client_ip_header)
        allowed = await asyncio.to_thread(
            db.allow_rate,
            f"auth:register:{client_ip}",
            config.auth_rate_limit,
            config.rate_window_seconds,
        )
        if not allowed:
            return templates.TemplateResponse(
                request=request,
                name="auth.html",
                status_code=429,
                context=_template_context(
                    request,
                    csrf_token=_write_csrf(request),
                    user=None,
                    lottery=LOTTERIES["kl8"],
                    count=11,
                    active="member",
                    asset_version=asset_version,
                    title="注册",
                    action="/register",
                    next_path=next_path,
                    next_query=next_query,
                    username_value=username_value,
                    nickname_value=nickname_value,
                    error="注册请求过于频繁，请稍后再试",
                ),
            )
        try:
            user = await asyncio.to_thread(
                db.create_user,
                username_value,
                nickname_value,
                str(data.get("password", "")),
            )
        except ValueError as exc:
            return templates.TemplateResponse(
                request=request,
                name="auth.html",
                status_code=400,
                context=_template_context(
                    request,
                    csrf_token=_write_csrf(request),
                    user=None,
                    lottery=LOTTERIES["kl8"],
                    count=11,
                    active="member",
                    asset_version=asset_version,
                    title="注册",
                    action="/register",
                    next_path=next_path,
                    next_query=next_query,
                    username_value=username_value,
                    nickname_value=nickname_value,
                    error=str(exc),
                ),
            )
        request.session["user_id"] = user["id"]
        request.session["pwd_sig"] = password_signature(user["password_hash"])
        request.session["csrf_token"] = new_csrf_token()
        return RedirectResponse(next_path, status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        data = await _payload(request)
        _check_csrf(request, data.get("csrf_token"))
        request.session.clear()
        request.session["csrf_token"] = new_csrf_token()
        return RedirectResponse("/", status_code=303)

    @app.post("/api/recommendation")
    async def recommendation(request: Request):
        data = await _payload(request)
        _check_csrf(request, data.get("csrf_token"))
        definition = _parse_lottery(data.get("lottery", "kl8"))
        count = _parse_count(definition, data.get("count"))
        user = await asyncio.to_thread(_current_user, request, db)
        client_ip = _client_ip(request, config.trust_proxy, config.trusted_proxies, config.client_ip_header)
        if user is not None:
            keys: tuple[str, ...] = (
                f"recommendation:ip:{client_ip}:{definition.key}",
                f"recommendation:user:{user['id']}:{definition.key}",
            )
        else:
            keys = (f"recommendation:ip:{client_ip}:{definition.key}",)
        allowed = await asyncio.to_thread(
            db.allow_rates,
            keys,
            config.primary_rate_limit,
            config.rate_window_seconds,
        )
        if not allowed:
            raise HTTPException(status_code=429, detail="操作太频繁，请稍后再试")
        try:
            result = service.recommend(definition.key, count=count if definition.key == "kl8" else None)
            selection = result["selection"]
            if not validate_selection(definition.key, selection, count if definition.key == "kl8" else None):
                raise ValueError("推荐结果不符合彩票规则")
        except ValueError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        created_at = _now_iso()
        record = await asyncio.to_thread(
            db.create_recommendation,
            user_id=user["id"] if user is not None else None,
            guest_label="" if user is not None else client_ip,
            lottery=definition.key,
            play_type=result["play_type"],
            selection=selection,
            created_at=created_at,
        )
        response: dict[str, Any] = {
            "success": True,
            "saved": user is not None,
            "lottery": definition.key,
            "selection": selection,
            "play_type": result["play_type"],
            "created_at": created_at,
        }
        if user is not None:
            response["record_id"] = record["record_id"]
        return response

    def history_scope(user, lottery):
        return {
            "user_id": user["id"],
            "is_admin": user["role"] == "admin",
            "lottery": _parse_lottery(lottery).key if lottery else None,
        }

    @app.get("/api/history")
    def history(request: Request, lottery: str | None = None, page: int = PAGE):
        scope = history_scope(_require_user(request, db), lottery)
        records = db.list_recommendations(**scope, page=page, limit=PAGE_SIZE + 1)
        return {
            "records": records[:PAGE_SIZE],
            "lottery": scope["lottery"],
            "scope": "all" if scope["is_admin"] else "personal",
            "retention_hours": 240,
            "page": page,
            "page_size": PAGE_SIZE,
            "has_next": len(records) > PAGE_SIZE,
        }

    def csv_chunks(batches):
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(
            stream,
            fieldnames=[
                "record_id",
                "username",
                "nickname",
                "lottery",
                "play_type",
                "selection",
                "created_at",
            ],
        )
        writer.writeheader()
        yield "\ufeff" + stream.getvalue()
        for records in batches:
            stream.seek(0)
            stream.truncate()
            for record in records:
                writer.writerow(
                    {
                        "record_id": _csv_safe(record["record_id"]),
                        "username": _csv_safe(record["account"]["username"]),
                        "nickname": _csv_safe(record["account"]["nickname"]),
                        "lottery": _csv_safe(record["lottery"]),
                        "play_type": _csv_safe(record["play_type"]),
                        "selection": _csv_safe(json_dumps(record["selection"])),
                        "created_at": _csv_safe(_format_beijing_time(record["created_at"])),
                    }
                )
            yield stream.getvalue()

    @app.get("/api/history/export")
    def export_history(request: Request, lottery: str | None = None):
        scope = history_scope(_require_user(request, db), lottery)
        return StreamingResponse(
            csv_chunks(db.export_batches(**scope)),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=ai-lucky-history.csv"},
        )

    @app.post("/api/history/delete")
    async def delete_history(request: Request):
        data = await _payload(request)
        _check_csrf(request, data.get("csrf_token"))
        user = await asyncio.to_thread(_require_user, request, db)
        deleted = await asyncio.to_thread(
            db.delete_recommendation,
            str(data.get("record_id", "")),
            user_id=user["id"],
            is_admin=user["role"] == "admin",
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="记录不存在或无权操作")
        return {"success": True}

    @app.get("/analysis", response_class=HTMLResponse)
    def analysis_page(request: Request, lottery: str | None = None, page: int = PAGE):
        user = _current_user(request, db)
        if user is None:
            next_target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            return _login_redirect(next_target)
        scope = history_scope(user, lottery)
        lottery_value = LOTTERIES.get(scope["lottery"])
        records = db.list_recommendations(**scope, page=page, limit=PAGE_SIZE + 1)
        return templates.TemplateResponse(
            request=request,
            name="analysis.html",
            context=_template_context(
                request,
                csrf_token=_write_csrf(request),
                user=user,
                lottery=lottery_value or LOTTERIES["kl8"],
                count=11,
                active="analysis",
                asset_version=asset_version,
                records=records[:PAGE_SIZE],
                page=page,
                has_next=len(records) > PAGE_SIZE,
                filter_lottery=lottery_value.key if lottery_value else None,
                is_admin=user["role"] == "admin",
            ),
        )

    @app.get("/member", response_class=HTMLResponse)
    def member_page(request: Request, page: int = PAGE):
        user = _current_user(request, db)
        is_admin = user and user["role"] == "admin"
        registered_users = db.list_registered_users(page=page) if is_admin else None
        total = db.registered_user_count() if is_admin else 0
        return templates.TemplateResponse(
            request=request,
            name="member.html",
            context=_template_context(
                request,
                csrf_token=_write_csrf(request),
                user=user,
                lottery=LOTTERIES["kl8"],
                count=11,
                active="member",
                asset_version=asset_version,
                registered_users=registered_users,
                total=total,
                page=page,
                has_next=page * PAGE_SIZE < total,
            ),
        )

    return app


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


_default_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
