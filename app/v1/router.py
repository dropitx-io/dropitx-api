"""V1 API router — aggregates all sub-routers under /api/v1."""

from fastapi import APIRouter

from app.v1.access import router as access_router
from app.v1.documents import router as documents_router
from app.v1.favorites import router as favorites_router
from app.v1.keys import router as keys_router
from app.v1.profile import router as profile_router
from app.v1.revisions import router as revisions_router

router = APIRouter()

router.include_router(access_router)
router.include_router(documents_router)
router.include_router(favorites_router)
router.include_router(keys_router)
router.include_router(profile_router)
router.include_router(revisions_router)
