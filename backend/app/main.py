from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import api_router
from app.api.cards import router as cards_router
from app.api.sessions import router as sessions_router
from app.api.stats import router as stats_router
from app.api.users import router as users_router
from app.api.words import router as words_router
from app.config import Settings, get_settings
from app.core.session_prefetch import SessionPrefetcher
from app.db.base import dispose_engine


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Manage app-scoped background prefetch tasks and DB engine disposal."""
    prefetcher = getattr(application.state, "session_prefetcher", None)
    if not isinstance(prefetcher, SessionPrefetcher):
        prefetcher = SessionPrefetcher()
        application.state.session_prefetcher = prefetcher
    try:
        yield
    finally:
        await prefetcher.shutdown()
        await dispose_engine()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings if settings is not None else get_settings()

    application = FastAPI(
        title=resolved_settings.app_name,
        version="0.1.0",
        lifespan=_lifespan,
    )
    application.state.settings = resolved_settings
    application.include_router(api_router)
    application.include_router(users_router, prefix="/api")
    application.include_router(words_router, prefix="/api")
    application.include_router(cards_router, prefix="/api")
    application.include_router(sessions_router, prefix="/api")
    application.include_router(stats_router, prefix="/api")
    return application


app = create_app()
