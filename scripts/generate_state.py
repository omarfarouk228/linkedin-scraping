"""
Génère un state.json Playwright en vous laissant vous connecter manuellement à LinkedIn.

Usage :
    pip install playwright
    playwright install chromium
    python scripts/generate_state.py

Un navigateur Chromium s'ouvre. Connectez-vous à LinkedIn, puis fermez la fenêtre.
Le fichier state.json est automatiquement sauvegardé à la racine du projet.

Pour rafraîchir la session (state.json expiré) :
    Relancez ce script — il écrasera l'ancien fichier.
"""
import asyncio
from pathlib import Path

from playwright.async_api import async_playwright

STATE_PATH = Path(__file__).parent.parent / "state.json"


async def main() -> None:
    print("Ouverture du navigateur — connectez-vous à LinkedIn.")
    print(f"Le fichier sera sauvegardé dans : {STATE_PATH.resolve()}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()

        await page.goto("https://www.linkedin.com/login")

        print("En attente de la connexion (5 min max)...")
        try:
            # Attend la redirection vers le fil d'actualité après connexion
            await page.wait_for_url("**/feed/**", timeout=300_000)
            print("Connexion détectée !")
        except Exception:
            print("Délai dépassé ou navigation inattendue — sauvegarde en cours...")

        await context.storage_state(path=str(STATE_PATH))
        print(f"Session sauvegardée : {STATE_PATH}")
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
