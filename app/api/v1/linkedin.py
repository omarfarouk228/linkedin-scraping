import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from app.core.cache import BaseCache, CacheManager
from app.core.config import get_settings
from app.models.linkedin import LinkedInProfile
from app.services.linkedin_scraper import (
    CaptchaDetectedError,
    LinkedInScraperError,
    ProfileNotFoundError,
    ScraperTimeoutError,
    LinkedInScraper,
)

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter()


def get_cache() -> BaseCache:
    return CacheManager.get_cache()


@router.get(
    "/profile",
    response_model=LinkedInProfile,
    summary="Récupérer un profil LinkedIn",
    responses={
        200: {"description": "Profil structuré (potentiellement depuis le cache)"},
        400: {"description": "URL invalide"},
        404: {"description": "Profil inaccessible"},
        503: {"description": "CAPTCHA ou challenge détecté"},
        504: {"description": "Timeout lors du scraping"},
    },
)
async def get_linkedin_profile(
    url: str = Query(
        ...,
        description="URL complète du profil LinkedIn",
        examples=["https://www.linkedin.com/in/username"],
    ),
    refresh: bool = Query(
        False,
        description="Forcer un nouveau scraping en ignorant le cache",
    ),
    cache: BaseCache = Depends(get_cache),
) -> JSONResponse | LinkedInProfile:
    """
    Retourne les données structurées d'un profil LinkedIn.

    - Le résultat est mis en cache (TTL configurable, 24h par défaut).
    - Utilisez `?refresh=true` pour forcer un nouveau scraping.
    """
    if "linkedin.com/in/" not in url:
        raise HTTPException(status_code=400, detail="URL LinkedIn invalide. Format attendu : https://www.linkedin.com/in/username")

    cache_key = f"linkedin:profile:{url}"

    if not refresh:
        cached_data = await cache.get(cache_key)
        if cached_data:
            logger.info("Cache HIT — %s", url)
            cached_data["cached"] = True
            return JSONResponse(content=cached_data)

    logger.info("Cache MISS — scraping en cours : %s", url)

    try:
        profile = await LinkedInScraper().scrape(url)
    except ScraperTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc))
    except CaptchaDetectedError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ProfileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except LinkedInScraperError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Erreur inattendue lors du scraping : %s", exc)
        raise HTTPException(status_code=500, detail="Erreur interne du scraper.")

    profile_dict = profile.model_dump()
    await cache.set(cache_key, profile_dict, ttl=settings.CACHE_TTL)

    return profile
