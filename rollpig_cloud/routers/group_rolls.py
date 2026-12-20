from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from ..auth import verify_token
from ..config import ApiKeyIdentity
from ..db import database_cutoff_value, get_session, run_transaction_with_sqlite_lock_retry
from ..models import GroupRoll
from ..schemas import GroupRollItem, GroupRollListResponse, GroupRollMarkSeenRequest
from ..services.roast_refills import mark_group_active_users
from ..services.key_usage import record_key_mutation_outcome

router = APIRouter(prefix="/v1/group-rolls", tags=["group-rolls"], dependencies=[Depends(verify_token)])


def _run_mark_seen_transaction(session: Session, transaction):
    """并发首次插入冲突或 MySQL 锁竞争时回滚重试，保证幂等返回。"""
    for attempt in range(3):
        try:
            return run_transaction_with_sqlite_lock_retry(session, transaction)
        except (IntegrityError, OperationalError) as error:
            session.rollback()
            mysql_conflict = (
                session.get_bind().dialect.name == "mysql"
                and getattr(error.orig, "args", (None,))[0] in {1205, 1213}
            )
            if attempt == 2 or not (isinstance(error, IntegrityError) or mysql_conflict):
                raise


@router.post("/mark-seen")
def mark_seen(
    req: GroupRollMarkSeenRequest,
    session: Session = Depends(get_session, scope="function"),
    identity: ApiKeyIdentity = Depends(verify_token),
):
    def transaction():
        existing = session.execute(
            select(GroupRoll).where(
                GroupRoll.group_id == req.group_id,
                GroupRoll.user_id == req.user_id,
                GroupRoll.date_str == req.date_str,
            )
        ).scalar_one_or_none()
        created = existing is None
        if existing is None:
            session.add(
                GroupRoll(
                    group_id=req.group_id,
                    user_id=req.user_id,
                    pig_id=req.pig_id,
                    date_str=req.date_str,
                )
            )
        # 群内首次见到的小猪属于日报截止点历史；后续冲突写入不能改写已经发生的结果。
        mark_group_active_users(
            session,
            date_str=req.date_str,
            group_id=req.group_id,
            user_ids=[req.user_id],
        )
        record_key_mutation_outcome(
            session,
            identity,
            operation="POST /v1/group-rolls/mark-seen",
            created_records=int(created),
            idempotent_hits=int(not created),
        )
        session.commit()
        return {"ok": True}

    return _run_mark_seen_transaction(session, transaction)


@router.get("", response_model=GroupRollListResponse)
def get_group_rolls(
    group_id: str,
    date_str: dt.date,
    session: Session = Depends(get_session, scope="function"),
    cutoff_at: dt.datetime | None = None,
):
    stmt = select(GroupRoll).where(
        GroupRoll.group_id == group_id,
        GroupRoll.date_str == date_str,
    )
    if cutoff_at is not None:
        normalized_cutoff = database_cutoff_value(session, cutoff_at)
        stmt = stmt.where(GroupRoll.seen_at <= normalized_cutoff)
    rows = session.execute(stmt).scalars().all()
    return GroupRollListResponse(items=[GroupRollItem(user_id=row.user_id, pig_id=row.pig_id) for row in rows])
