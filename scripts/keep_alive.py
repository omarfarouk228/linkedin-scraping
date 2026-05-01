"""
Maintient la session LinkedIn active en visitant le feed périodiquement.

Usage manuel :
    python scripts/keep_alive.py

Via cron (toutes les 6h) :
    0 */6 * * * cd /chemin/vers/projet && .venv/bin/python scripts/keep_alive.py >> logs/keep_alive.log 2>&1

Le script charge state.json, visite linkedin.com/feed/, puis sauvegarde
les cookies rafraîchis — sans rien scraper. Il sort avec le code 0 si la
session est valide, 1 si elle est expirée (utile pour alertes cron).
"""
import asyncio
import logging
import sys
from pathlib import Path

# Permettre l'import des modules app/ depuis la racine du projet
sys.path.insert(0, str(Path(__file__).parent.parent))

from playwright.async_api import async_playwright

from app.core.config import get_settings
from app.utils.browser import create_browser_context

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)
settings = get_settings()


async def main() -> int:
    logger.info("Keep-alive LinkedIn démarré")

    async with async_playwright() as playwright:
        browser, context = await create_browser_context(
            playwright,
            state_json_path=settings.STATE_JSON_PATH,
            headless=True,
        )
        try:
            page = await context.new_page()
            page.set_default_timeout(30000)
            page.set_default_navigation_timeout(30000)

            await page.goto(
                "https://www.linkedin.com/feed/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await asyncio.sleep(2)

            url = page.url
            if "/login" in url or "authwall" in url or "checkpoint" in url:
                logger.error("Session expirée — relancez scripts/generate_state.py (%s)", url)
                return 1

            logger.info("Session valide (%s)", url[:60])

            # Sauvegarder les cookies rafraîchis
            path = Path(settings.STATE_JSON_PATH)
            if not path.is_absolute():
                path = Path.cwd() / path
            await context.storage_state(path=str(path))
            logger.info("state.json mis à jour → %s", path)
            return 0

        except Exception as exc:
            logger.error("Erreur inattendue : %s", exc)
            return 1
        finally:
            await context.close()
            await browser.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
