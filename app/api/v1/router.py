"""Aggregates every v1 router.

Domain routers are registered here and nowhere else, which keeps
:mod:`app.main` free of feature-by-feature churn::

    from app.api.v1 import appointments

    api_router.include_router(appointments.router, prefix="/appointments", tags=["appointments"])
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import auth, businesses

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(businesses.router)
