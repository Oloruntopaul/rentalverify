"""Helpers for permission-gated account lifecycle actions."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AccountLifecycleAction, AccountReview


def reapplication_is_permitted(db: Session, user_id: str) -> bool:
    """Return true only when an administrator permit follows the latest rejection."""
    latest_review = db.scalar(
        select(AccountReview)
        .where(AccountReview.user_id == user_id)
        .order_by(AccountReview.created_at.desc(), AccountReview.review_id.desc())
        .limit(1)
    )
    if latest_review is None or latest_review.event_type != "Rejected":
        return False

    latest_permission = db.scalar(
        select(AccountLifecycleAction)
        .where(
            AccountLifecycleAction.user_id == user_id,
            AccountLifecycleAction.action_type == "ReapplicationPermitted",
        )
        .order_by(
            AccountLifecycleAction.created_at.desc(),
            AccountLifecycleAction.action_id.desc(),
        )
        .limit(1)
    )
    if latest_permission is None:
        return False

    # SQLite returns timezone-aware SQLAlchemy DateTime columns as naive values.
    # Normalize both sides to UTC before comparing across database drivers.
    permission_time = _as_utc_naive(latest_permission.created_at)
    review_time = _as_utc_naive(latest_review.created_at)
    return permission_time > review_time


def _as_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)
