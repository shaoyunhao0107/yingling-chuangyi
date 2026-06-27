"""Admin: sessionid pool management. is_admin required."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlmodel import Session, select

from app.auth import require_admin
from app.database import get_session
from app.models import ProviderCredential, User
from app.page_auth import page_user
from app.security import encrypt
from app.services import health_summary, mark_exhausted
from app.services.pool import _refresh_daily_window  # type: ignore

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def _admin_or_login(request: Request, session: Session):
    """For admin HTML pages: refresh-cookie auth + admin check."""
    user = page_user(request, session)
    if user is None:
        return None, RedirectResponse(url="/login", status_code=303)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user, None


class CredentialIn(BaseModel):
    provider: str = "jimeng"
    region: str = "cn"  # cn | us | hk | jp | sg
    sessionid: str
    notes: str | None = None


@router.get("/admin/credentials")
async def credentials_page(
    request: Request,
    session: Session = Depends(get_session),
):
    user, redir = _admin_or_login(request, session)
    if redir: return redir

    creds = session.exec(
        select(ProviderCredential)
        .where(ProviderCredential.provider_name == "jimeng")
        .order_by(ProviderCredential.created_at.desc())
    ).all()
    # Refresh daily windows in memory for display.
    for c in creds:
        _refresh_daily_window(c)
    summary = health_summary(session, "jimeng")
    return templates.TemplateResponse(
        request, "admin/credentials.html",
        {"user": user, "creds": creds, "summary": summary, "flash": request.query_params.get("flash")},
    )


@router.post("/api/admin/credentials")
async def add_credential(
    body: CredentialIn,
    session: Session = Depends(get_session),
    user: User = Depends(require_admin),
):
    if body.region not in ("cn", "us", "hk", "jp", "sg"):
        raise HTTPException(status_code=400, detail="region 必须是 cn/us/hk/jp/sg")
    if len(body.sessionid) < 10:
        raise HTTPException(status_code=400, detail="sessionid 看起来不正确（太短）")
    cred = ProviderCredential(
        provider_name=body.provider,
        region=body.region,
        sessionid_enc=encrypt(body.sessionid),
        status="healthy",
        notes=body.notes,
    )
    session.add(cred)
    session.commit()
    return {"id": cred.id, "status": "healthy"}


@router.post("/api/admin/credentials/{cred_id}/health-check")
async def health_check_credential(
    cred_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(require_admin),
):
    """Flip exhausted → healthy (after the user refreshes the sessionid via jimeng.com)."""
    c = session.get(ProviderCredential, cred_id)
    if c is None:
        raise HTTPException(status_code=404, detail="凭证不存在")
    c.status = "healthy"
    c.daily_calls = 0
    c.daily_calls_reset_at = datetime.utcnow()
    c.last_health_at = datetime.utcnow()
    session.add(c)
    session.commit()
    return {"id": c.id, "status": c.status}


@router.post("/api/admin/credentials/{cred_id}/delete")
async def delete_credential(
    cred_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(require_admin),
):
    c = session.get(ProviderCredential, cred_id)
    if c is None:
        raise HTTPException(status_code=404, detail="凭证不存在")
    session.delete(c)
    session.commit()
    return RedirectResponse(url="/admin/credentials?flash=deleted", status_code=303)


@router.get("/admin/jobs")
async def admin_jobs_page(
    request: Request,
    status_: str | None = None,
    page: int = 1,
    page_size: int = 50,
    session: Session = Depends(get_session),
):
    """Cross-user jobs view for ops debugging."""
    user, redir = _admin_or_login(request, session)
    if redir: return redir

    from sqlmodel import func as _f
    from app.models import GenerationJob, User as _U
    stmt = select(GenerationJob, _U.name).join(_U, GenerationJob.user_id == _U.id, isouter=True)
    count_stmt = select(_f.count()).select_from(GenerationJob)
    if status_:
        stmt = stmt.where(GenerationJob.status == status_)
        count_stmt = count_stmt.where(GenerationJob.status == status_)
    total = session.exec(count_stmt).one()
    rows = session.exec(
        stmt.order_by(GenerationJob.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    return templates.TemplateResponse(
        request, "admin/jobs.html",
        {"user": user, "rows": rows, "total": total, "page": page,
         "page_size": page_size, "filter_status": status_},
    )


@router.get("/admin/audit")
async def admin_audit_page(
    request: Request,
    action: str | None = None,
    page: int = 1,
    page_size: int = 100,
    session: Session = Depends(get_session),
):
    """Audit log: every credential access, billing change, login, API call."""
    user, redir = _admin_or_login(request, session)
    if redir: return redir

    from sqlmodel import func as _f, select as _sel
    from app.models import AuditLog
    stmt = _sel(AuditLog)
    count_stmt = _sel(_f.count()).select_from(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
        count_stmt = count_stmt.where(AuditLog.action == action)
    total = session.exec(count_stmt).one()
    rows = session.exec(
        stmt.order_by(AuditLog.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    # Distinct action types for the filter dropdown.
    actions = session.exec(_sel(AuditLog.action).distinct()).all()
    return templates.TemplateResponse(
        request, "admin/audit.html",
        {"user": user, "rows": rows, "total": total, "page": page,
         "page_size": page_size, "filter_action": action, "actions": sorted(set(actions))},
    )


@router.get("/admin/health")
async def admin_health_page(
    request: Request,
    session: Session = Depends(get_session),
):
    """Ops dashboard: pool health + counts + storage check + version info."""
    user, redir = _admin_or_login(request, session)
    if redir: return redir

    import os, sys, platform
    from app.config import settings
    from app.models import GenerationJob, Artifact, User as _U
    from app.services import health_summary

    # Quick counts
    from sqlmodel import select as _sel, func as _f
    users_total = session.exec(_sel(_f.count()).select_from(_U).where(_U.deleted_at.is_(None))).one()
    jobs_total = session.exec(_sel(_f.count()).select_from(GenerationJob)).one()
    arts_total = session.exec(_sel(_f.count()).select_from(Artifact).where(Artifact.deleted_at.is_(None))).one()
    failed_24h = session.exec(_sel(_f.count()).select_from(GenerationJob).where(
        GenerationJob.status == "failed").where(
        GenerationJob.created_at > datetime.utcnow() - __import__("datetime").timedelta(hours=24))
    ).one()

    # Storage check
    storage_dir = settings.artifacts_dir
    storage_exists = storage_dir.exists()
    storage_writable = False
    if storage_exists:
        try:
            test_file = storage_dir / ".jsa_writable_test"
            test_file.write_text("ok"); test_file.unlink()
            storage_writable = True
        except Exception:
            pass

    # Redis check
    redis_ok = False
    redis_err = ""
    try:
        from app.worker.connection import get_redis
        r = get_redis()
        r.ping()
        redis_ok = True
    except Exception as e:
        redis_err = str(e)[:100]

    # Jimeng upstream check
    import httpx as _httpx
    upstream_ok = False
    upstream_err = ""
    try:
        with _httpx.Client(timeout=3.0) as c:
            resp = c.get(settings.jimeng_upstream)
            upstream_ok = resp.status_code < 500
    except Exception as e:
        upstream_err = str(e)[:100]

    return templates.TemplateResponse(
        request, "admin/health.html",
        {"user": user,
         "pool": health_summary(session, "jimeng"),
         "users_total": users_total, "jobs_total": jobs_total,
         "arts_total": arts_total, "failed_24h": failed_24h,
         "storage_dir": str(storage_dir),
         "storage_exists": storage_exists, "storage_writable": storage_writable,
         "redis_ok": redis_ok, "redis_err": redis_err,
         "upstream_ok": upstream_ok, "upstream_err": upstream_err,
         "upstream_url": settings.jimeng_upstream,
         "python": sys.version.split()[0], "platform": platform.platform(),
         "env": settings.env, "db_is_pg": not settings.is_sqlite},
    )
