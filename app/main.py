import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.v1 import linkedin as linkedin_router
from app.core.cache import CacheManager
from app.core.config import get_settings

settings = get_settings()

logging.basicConfig(
    level=settings.LOG_LEVEL,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Démarrage — initialisation du cache...")
    await CacheManager.initialize(settings.REDIS_URL)
    yield
    logger.info("Arrêt — fermeture du cache...")
    await CacheManager.close()


app = FastAPI(
    title=settings.APP_TITLE,
    version=settings.APP_VERSION,
    description=(
        "API de scraping de profils LinkedIn — faible volume, session authentifiée. "
        "Fournissez un `state.json` Playwright valide pour les requêtes authentifiées."
    ),
    lifespan=lifespan,
    # Le scraping prend 30-60s : uvicorn doit laisser assez de temps à la réponse
    # Lancer avec : uvicorn app.main:app --timeout-keep-alive 120
)

app.include_router(
    linkedin_router.router,
    prefix="/api/v1/linkedin",
    tags=["LinkedIn"],
)


@app.get("/health", tags=["Health"], summary="Vérification de l'état du service")
async def health_check():
    return {"status": "ok", "version": settings.APP_VERSION}
