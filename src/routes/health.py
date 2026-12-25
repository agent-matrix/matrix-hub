"""
Health endpoints for Matrix Hub.

- GET /health : returns {"status": "ok"} for simple smoke tests
- Optional DB connectivity probe via ?check_db=true
"""

from __future__ import annotations

import os
import re

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db import get_db

router = APIRouter(tags=["health"])


@router.get("/health")
def health(response: Response, check_db: bool = Query(False), db: Session = Depends(get_db)):
    """
    Lightweight liveness/readiness endpoint.
    By default only returns {"status": "ok"}.
    If `check_db=true`, runs a fast DB query and adds {"db": "ok"|"error"}.
    A failed query answers 503, so monitors and the deploy check notice.
    """
    payload = {"status": "ok"}
    if check_db:
        try:
            db.execute(text("SELECT 1"))
            payload["db"] = "ok"
        except Exception:
            payload.update(status="error", db="error")
            response.status_code = 503
    return payload


@router.get("/version")
def version(response: Response):
    """Report only the nonsecret immutable build revision; never cache it."""
    revision = os.environ.get("MATRIX_BUILD_COMMIT", "")
    response.headers["Cache-Control"] = "no-store"
    return {"build_commit": revision if re.fullmatch(r"[a-f0-9]{40}", revision) else "unknown"}
