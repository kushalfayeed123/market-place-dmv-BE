"""Public /r/{short_code} redirect + admin referral summary.

Security: the redirect destination is ALWAYS the stored ``target_url`` — a
request parameter can never set it (no open redirect). Unknown codes 404.
Rate limited. The admin summary is platform-admin only with CSV export.
"""

import csv
import io
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import sliding_window_allow
from app.core.security import get_current_active_user
from app.db.session import get_db
from app.models.external_referral import ExternalReferral
from app.models.unmet_request import UnmetRequest
from app.models.user import UserRole

router = APIRouter(tags=["referrals"])


@router.get("/r/{short_code}")
async def tracked_redirect(
    request: Request,
    short_code: str,
    db: AsyncSession = Depends(get_db),
):
    """Public redirect: increment click counters, then 302 to the stored URL."""
    ip = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or (
        request.client.host if request.client else "unknown"
    )
    allowed = await sliding_window_allow(f"rl:redirect:{ip}", 30, 60)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many requests", headers={"Retry-After": "60"})

    result = await db.execute(
        select(ExternalReferral).where(ExternalReferral.short_code == short_code)
    )
    ref = result.scalar_one_or_none()
    if ref is None:
        raise HTTPException(status_code=404, detail="Link not found")

    ref.click_count = (ref.click_count or 0) + 1
    if ref.first_clicked_at is None:
        ref.first_clicked_at = datetime.now(UTC)
    await db.commit()

    # NEVER take the destination from the request — only the stored URL.
    return RedirectResponse(url=ref.target_url, status_code=302)


@router.get("/admin/external-referrals/summary")
async def external_referrals_summary(
    current_user: dict = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Platform-admin-only summary of referral + unmet-demand data."""
    if current_user.role != UserRole.PLATFORM_ADMIN:
        raise HTTPException(status_code=403, detail="Admin only")

    unmet_rows = (await db.execute(
        select(UnmetRequest.query_text, func.count().label("n"))
        .group_by(UnmetRequest.query_text)
        .order_by(func.count().desc())
        .limit(20)
    )).all()

    dom_rows = (await db.execute(
        select(
            ExternalReferral.store_domain,
            func.count().label("shown"),
            func.coalesce(func.sum(ExternalReferral.click_count), 0).label("clicks"),
        )
        .group_by(ExternalReferral.store_domain)
        .order_by(func.coalesce(func.sum(ExternalReferral.click_count), 0).desc())
        .limit(20)
    )).all()

    day_rows = (await db.execute(
        select(
            func.date(ExternalReferral.first_clicked_at).label("day"),
            func.count().label("clicks"),
        )
        .where(ExternalReferral.first_clicked_at.isnot(None))
        .group_by(func.date(ExternalReferral.first_clicked_at))
        .order_by(func.date(ExternalReferral.first_clicked_at).desc())
        .limit(30)
    )).all()

    return {
        "top_unmet_queries": [{"query": q, "count": n} for q, n in unmet_rows],
        "top_domains": [
            {"domain": d, "shown": s, "clicks": c} for d, s, c in dom_rows
        ],
        "clicks_per_day": [{"day": str(d), "clicks": c} for d, c in day_rows],
    }


@router.get("/admin/external-referrals/summary.csv")
async def external_referrals_summary_csv(
    current_user: dict = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """CSV export of the admin referral summary (recruitment-lead report)."""
    if current_user.role != UserRole.PLATFORM_ADMIN:
        raise HTTPException(status_code=403, detail="Admin only")

    dom_rows = (await db.execute(
        select(
            ExternalReferral.store_domain,
            ExternalReferral.store_name,
            func.count().label("shown"),
            func.coalesce(func.sum(ExternalReferral.click_count), 0).label("clicks"),
        )
        .group_by(ExternalReferral.store_domain, ExternalReferral.store_name)
        .order_by(func.coalesce(func.sum(ExternalReferral.click_count), 0).desc())
    )).all()

    unmet_rows = (await db.execute(
        select(UnmetRequest.query_text, func.count().label("n"))
        .group_by(UnmetRequest.query_text)
        .order_by(func.count().desc())
    )).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["section", "key", "value", "extra"])
    for q, n in unmet_rows:
        writer.writerow(["unmet_query", q, n, ""])
    for d, name, shown, clicks in dom_rows:
        writer.writerow(["external_domain", d, shown, f"clicks={clicks}; name={name}"])

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=external-referrals-summary.csv"},
    )
