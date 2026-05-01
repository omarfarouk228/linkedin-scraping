"""
LinkedIn profile scraper — Playwright async, faible volume, session authentifiée.

Deux structures HTML LinkedIn coexistent :
  - Public / SSR  : classes top-card-layout__*, sections avec data-section="..."
                    et items li.profile-section-card  (ce que page.content() capture)
  - Auth / SPA    : classes artdeco-*, sections avec id="experience" etc.
                    et items li.artdeco-list__item  (React hydraté côté client)

Le scraper détecte automatiquement la structure présente et adapte ses sélecteurs.
"""
import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import List, Literal, Optional

from playwright.async_api import (
    ElementHandle,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from app.core.config import get_settings
from app.models.linkedin import Certification, Education, Experience, LinkedInProfile
from app.utils.browser import create_browser_context, random_delay

logger = logging.getLogger(__name__)
settings = get_settings()

ProfileType = Literal["public", "authenticated", "unknown"]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class LinkedInScraperError(Exception):
    """Erreur de base du scraper LinkedIn."""


class ProfileNotFoundError(LinkedInScraperError):
    """Profil inaccessible ou redirection vers la page de connexion."""


class CaptchaDetectedError(LinkedInScraperError):
    """Page de challenge / CAPTCHA détectée."""


class ScraperTimeoutError(LinkedInScraperError):
    """Timeout lors du chargement de la page."""


# ---------------------------------------------------------------------------
# Scraper principal
# ---------------------------------------------------------------------------


class LinkedInScraper:
    """
    Scrape un profil LinkedIn avec Playwright.

    Supporte deux modes de rendu LinkedIn :
      - Profil public  (SSR, visible sans login)
      - Profil authentifié (SPA React, visible après login)

    Pour un volume plus élevé : encapsuler scrape() dans une tâche Celery
    ou un BackgroundTask FastAPI avec une file Redis.
    """

    async def scrape(self, url: str) -> LinkedInProfile:
        logger.info("Démarrage du scraping : %s", url)

        api_responses: dict = {}
        js_query_ids: list = []  # queryIds trouvés dans les chunks JS chargés dynamiquement

        async with async_playwright() as playwright:
            browser, context = await create_browser_context(
                playwright,
                state_json_path=settings.STATE_JSON_PATH,
                headless=settings.HEADLESS,
            )
            try:
                page = await context.new_page()
                page.set_default_timeout(settings.PAGE_TIMEOUT)
                page.set_default_navigation_timeout(settings.NAVIGATION_TIMEOUT)

                _SKIP_EXTS = (".js", ".css", ".png", ".jpg", ".gif", ".svg",
                              ".ico", ".woff", ".woff2", ".ttf", ".mp4", ".webp")

                _JS_QID_RE = re.compile(r'[a-zA-Z]+Dash[a-zA-Z]+\.[a-f0-9]{20,}')

                async def _capture_api(response) -> None:
                    rurl = response.url
                    if "linkedin.com" not in rurl and "licdn.com" not in rurl:
                        return
                    ct = response.headers.get("content-type", "")

                    # Intercepter les chunks JS pour extraire des queryIds
                    if "javascript" in ct and "licdn.com" in rurl:
                        try:
                            content = await response.text()
                            for qid in _JS_QID_RE.findall(content):
                                if qid not in js_query_ids:
                                    js_query_ids.append(qid)
                                    if "rofile" in qid or "dentity" in qid:
                                        logger.info("QueryId JS (profil) : %s", qid)
                                    else:
                                        logger.debug("QueryId JS : %s", qid)
                        except Exception:
                            pass
                        return

                    if any(rurl.endswith(ext) or f"{ext}?" in rurl for ext in _SKIP_EXTS):
                        return
                    try:
                        if "json" not in ct:
                            return
                        data = await response.json()
                        if not data:
                            return
                        api_responses[rurl] = data
                        short = rurl.split("linkedin.com/")[-1][:100]
                        logger.debug("JSON intercepté : %s", short)
                    except Exception:
                        pass

                page.on("response", _capture_api)

                # Capturer les erreurs console pour détecter les blocages JavaScript
                def _on_console(msg) -> None:
                    if msg.type in ("error", "warning") and settings.DEBUG:
                        logger.debug("Console %s : %s", msg.type, msg.text[:200])
                page.on("console", _on_console)

                await self._navigate(page, url)
                self._check_redirects(page)

                # Sauvegarder les cookies rafraîchis par LinkedIn pendant la navigation
                await self._save_session(context)

                await self._scroll_to_load(page)
                await self._expand_all_sections(page)

                slug = url.rstrip("/").split("/in/")[-1].split("/")[0].split("?")[0]

                if js_query_ids:
                    profile_qids = [q for q in js_query_ids if "rofile" in q or "dentity" in q]
                    logger.info("QueryIds JS capturés : %d total, %d profil — %s",
                                len(js_query_ids), len(profile_qids),
                                str(profile_qids[:3]))
                else:
                    logger.warning("Aucun queryId JS capturé — chunks profil non chargés")

                fetched = await self._fetch_profile_api(page, slug, js_query_ids)
                api_responses.update(fetched)

                if settings.DEBUG:
                    await self._debug_dump(page)
                    await self._debug_dump_api(api_responses)

                profile = await self._extract_profile(page, url, api_responses)
                logger.info("Scraping réussi — %s (%s)", profile.full_name, profile.profile_url)
                return profile

            finally:
                await context.close()
                await browser.close()

    async def _save_session(self, context) -> None:
        from pathlib import Path
        path = Path(settings.STATE_JSON_PATH)
        if not path.is_absolute():
            path = Path.cwd() / path
        try:
            await context.storage_state(path=str(path))
            logger.info("Session rafraîchie → %s", path)
        except Exception as exc:
            logger.warning("Impossible de rafraîchir state.json : %s", exc)

    async def _fetch_profile_api(self, page: Page, slug: str, js_query_ids: list | None = None) -> dict:
        """
        Appelle directement les endpoints LinkedIn depuis le contexte authentifié
        du navigateur. Essaie dans l'ordre :
          1. Dash API avec l'URN extrait du DOM (endpoints actuels de LinkedIn)
          2. profileView (endpoint REST legacy complet, encore actif pour certains comptes)
          3. Endpoints certifications (format data.elements — toujours actif)
        """
        logger.info("Appels API directs pour : %s", slug)
        try:
            result = await page.evaluate("""
                async (slug) => {
                    const csrfMatch = document.cookie.match(/JSESSIONID="?([^";]+)"?/);
                    const csrf = csrfMatch ? csrfMatch[1] : '';
                    if (!csrf) return { error: 'no_csrf' };

                    const headers = {
                        'accept': 'application/vnd.linkedin.normalized+json+2.1',
                        'csrf-token': csrf,
                        'x-restli-protocol-version': '2.0.0',
                        'x-li-lang': 'fr_FR',
                    };

                    const fetchJson = async (url) => {
                        try {
                            const r = await fetch(url, { method: 'GET', headers, credentials: 'include' });
                            return { ok: r.ok, status: r.status, data: r.ok ? await r.json() : null };
                        } catch (e) {
                            return { ok: false, status: 0, data: null, error: String(e) };
                        }
                    };

                    // Extraire l'ID de profil depuis le componentkey du Topcard
                    // ex: "com.linkedin.sdui.profile.card.refACoAAAF-x9gB...Topcard"
                    const topcardKey = document.querySelector("section[componentkey*='Topcard']")
                        ?.getAttribute('componentkey') || '';
                    const idMatch = topcardKey.match(/\\.ref([A-Za-z0-9+\\/=_-]+)Topcard/);
                    const profileId = idMatch ? idMatch[1] : null;

                    const results = { profileId, slug };

                    if (profileId) {
                        // Dash API (endpoints actuels LinkedIn 2024+)
                        const urnEncoded = encodeURIComponent(`urn:li:fsd_profile:${profileId}`);
                        const dashBase = `/voyager/api/identity/dash/profiles/${urnEncoded}`;
                        const [dashPos, dashEdu, dashCert] = await Promise.all([
                            fetchJson(`${dashBase}/positions?q=profilePositions&count=20`),
                            fetchJson(`${dashBase}/educations?q=profileEducations&count=20`),
                            fetchJson(`${dashBase}/certifications?q=profileCertifications&count=20`),
                        ]);
                        results.dashPositions = dashPos;
                        results.dashEducations = dashEdu;
                        results.dashCertifications = dashCert;
                    }

                    // profileView (endpoint legacy complet — encore actif pour certains comptes)
                    const pv = await fetchJson(`/voyager/api/identity/profiles/${slug}/profileView`);
                    results.profileView = pv;

                    // Certifications via l'ancien endpoint (toujours actif, format data.elements)
                    const cert = await fetchJson(
                        `/voyager/api/identity/profiles/${slug}/certifications?count=20`
                    );
                    results.certifications = cert;

                    return results;
                }
            """, slug)

            if not result:
                logger.warning("Fetch API : résultat vide")
                return {}
            if result.get("error") == "no_csrf":
                logger.warning("Fetch API : JSESSIONID absent")
                return {}

            profile_id = result.get("profileId")
            logger.info("Profile ID extrait : %s", profile_id or "NON TROUVÉ")

            fetched: dict = {}

            def _extract_elements(resp: dict | None) -> list:
                """Gère les deux formats : {elements:[...]} et {data:{elements:[...]}}."""
                if not resp or not resp.get("ok"):
                    return []
                data = resp.get("data") or {}
                return (
                    data.get("elements")
                    or (data.get("data") or {}).get("elements")
                    or []
                )

            def _log_resp(label: str, resp: dict | None) -> None:
                if not resp:
                    return
                if resp.get("ok"):
                    elems = _extract_elements(resp)
                    logger.info("%s : %d élément(s)", label, len(elems))
                else:
                    logger.warning("%s : HTTP %s", label, resp.get("status", "?"))

            # 1. Dash API
            dash_pos  = result.get("dashPositions")
            dash_edu  = result.get("dashEducations")
            dash_cert = result.get("dashCertifications")
            _log_resp("Dash positions", dash_pos)
            _log_resp("Dash educations", dash_edu)
            _log_resp("Dash certifications", dash_cert)

            pos_elems  = _extract_elements(dash_pos)
            edu_elems  = _extract_elements(dash_edu)
            cert_elems = _extract_elements(dash_cert)

            # 2. profileView fallback si dash a tout raté
            pv = result.get("profileView") or {}
            if not pos_elems or not edu_elems:
                _log_resp("profileView", pv)

            # 3. certifications legacy
            cert_legacy = result.get("certifications")
            if not cert_elems:
                _log_resp("Certifications (legacy)", cert_legacy)
                cert_elems = _extract_elements(cert_legacy)

            base_key = f"voyager/api/identity/profiles/{slug}"

            if pos_elems:
                fetched[f"{base_key}/positions"] = {"elements": pos_elems}
            elif pv.get("ok"):
                pv_data = (pv.get("data") or {})
                pv_positions = (
                    (pv_data.get("positionGroupView") or {}).get("elements")
                    or (pv_data.get("positionView") or {}).get("elements")
                    or []
                )
                if pv_positions:
                    fetched[f"{base_key}/positions"] = {"elements": pv_positions}
                    logger.info("profileView positions : %d élément(s)", len(pv_positions))

            if edu_elems:
                fetched[f"{base_key}/education"] = {"elements": edu_elems}
            elif pv.get("ok"):
                pv_data = (pv.get("data") or {})
                pv_edu = (pv_data.get("educationView") or {}).get("elements") or []
                if pv_edu:
                    fetched[f"{base_key}/education"] = {"elements": pv_edu}
                    logger.info("profileView educations : %d élément(s)", len(pv_edu))

            if cert_elems:
                fetched[f"{base_key}/certification"] = {"elements": cert_elems}

            # 4. GraphQL avec les queryIds extraits des chunks JS chargés dynamiquement
            if js_query_ids and result.get("profileId"):
                logger.info("Tentative GraphQL — %d queryIds disponibles", len(js_query_ids))
                gql = await self._fetch_graphql_sections(
                    page, result["profileId"], js_query_ids
                )
                for k, v in gql.items():
                    if k not in fetched:
                        fetched[k] = v

            if not fetched:
                logger.warning("Fetch API : 0 donnée récupérée — profil peut-être privé ou endpoints dépréciés")

            return fetched

        except Exception as exc:
            logger.warning("Fetch API échoué : %s", exc)
            return {}

    async def _fetch_graphql_sections(
        self, page: Page, profile_id: str, js_query_ids: list
    ) -> dict:
        """
        Essaie plusieurs queryIds et formats de variables pour récupérer
        Expériences, Formation, Certifications via GraphQL LinkedIn.

        Stratégie :
          1. QueryIds section-spécifiques (ProfilePositions, ProfileEducations, ProfileCertifications)
             avec plusieurs formats de variables (count/start optionnels)
          2. Fallback sur voyagerIdentityDashProfileComponents avec sectionType
        """
        import json as _json

        # Catégoriser les queryIds disponibles
        pos_qids  = [q for q in js_query_ids if "ProfilePosition"    in q or "rofilePosition"    in q]
        edu_qids  = [q for q in js_query_ids if "ProfileEducation"   in q or "rofileEducation"   in q]
        cert_qids = [q for q in js_query_ids if "ProfileCertif"      in q or "rofileCertif"      in q]
        comp_qids = [q for q in js_query_ids if "ProfileComponent"   in q or "rofileComponent"   in q]

        logger.info(
            "GraphQL queryIds — pos=%d edu=%d cert=%d comp=%d",
            len(pos_qids), len(edu_qids), len(cert_qids), len(comp_qids),
        )
        if pos_qids:
            logger.info("Positions qids: %s", pos_qids[:2])
        if edu_qids:
            logger.info("Educations qids: %s", edu_qids[:2])

        try:
            result = await page.evaluate("""
                async ([profileId, posQids, eduQids, certQids, compQids]) => {
                    const csrfMatch = document.cookie.match(/JSESSIONID="?([^";]+)"?/);
                    const csrf = csrfMatch ? csrfMatch[1] : '';
                    if (!csrf) return { error: 'no_csrf' };

                    const headers = {
                        'accept': 'application/vnd.linkedin.normalized+json+2.1',
                        'csrf-token': csrf,
                        'x-restli-protocol-version': '2.0.0',
                        'x-li-lang': 'fr_FR',
                    };
                    const profileUrn = `urn:li:fsd_profile:${profileId}`;

                    const tryFetch = async (queryId, vars) => {
                        const url = `/voyager/api/graphql?includeWebMetadata=true&variables=${encodeURIComponent(vars)}&queryId=${queryId}`;
                        try {
                            const r = await fetch(url, { headers, credentials: 'include' });
                            let data = null;
                            try { data = await r.json(); } catch(e) {}
                            return { ok: r.ok, status: r.status, data, queryId, vars };
                        } catch (e) {
                            return { ok: false, status: 0, error: String(e), queryId, vars };
                        }
                    };

                    // Formats de variables à essayer pour les queryIds section-spécifiques.
                    // LinkedIn utilise tantôt profileUrn (URN complet) tantôt memberIdentity (ID seul).
                    const sectionVarFormats = (urn, id) => [
                        `(memberIdentity:${id},count:20,start:0)`,
                        `(memberIdentity:${id})`,
                        `(memberIdentity:${id},count:50,start:0)`,
                        `(profileUrn:${urn},count:20,start:0)`,
                        `(profileUrn:${urn})`,
                        `(profileUrn:${urn},count:50,start:0)`,
                    ];

                    const tryQids = async (qids) => {
                        for (const qid of qids.slice(0, 3)) {
                            for (const vars of sectionVarFormats(profileUrn, profileId)) {
                                const r = await tryFetch(qid, vars);
                                if (r.ok) return r;
                                // 400 = wrong format, try next; anything else → skip this qid
                                if (r.status !== 400) break;
                            }
                        }
                        return null;
                    };

                    const out = {};

                    // 1. Section-specific queryIds
                    const posR = await tryQids(posQids);
                    if (posR) out.positions = posR;

                    const eduR = await tryQids(eduQids);
                    if (eduR) out.educations = eduR;

                    const certR = await tryQids(certQids);
                    if (certR) out.certifications = certR;

                    // 2. Components queryId fallback — essaie sans sectionType d'abord,
                    //    puis avec sectionType pour chaque section manquante
                    if (!out.positions || !out.educations) {
                        const compVarFormats = [
                            `(memberIdentity:${profileId})`,
                            `(memberIdentity:${profileId},count:20,start:0)`,
                            `(profileUrn:${profileUrn})`,
                            `(profileUrn:${profileUrn},count:20,start:0)`,
                        ];
                        const compSectionVars = (sectionType) => [
                            `(memberIdentity:${profileId},sectionType:${sectionType},locale:fr_FR,count:20,start:0)`,
                            `(memberIdentity:${profileId},sectionType:${sectionType})`,
                            `(profileUrn:${profileUrn},sectionType:${sectionType},locale:fr_FR,count:20,start:0)`,
                            `(profileUrn:${profileUrn},sectionType:${sectionType},locale:fr_FR)`,
                            `(profileUrn:${profileUrn},sectionType:${sectionType},count:20,start:0)`,
                            `(profileUrn:${profileUrn},sectionType:${sectionType})`,
                        ];
                        for (const qid of compQids.slice(0, 3)) {
                            // Sans sectionType
                            for (const vars of compVarFormats) {
                                const r = await tryFetch(qid, vars);
                                if (r.ok) { out.components = r; break; }
                                if (r.status !== 400) break;
                            }
                            if (out.components) break;
                            // Avec sectionType — experience
                            if (!out.positions) {
                                for (const vars of compSectionVars('experience')) {
                                    const r = await tryFetch(qid, vars);
                                    if (r.ok) { out.compExp = r; break; }
                                    if (r.status !== 400) break;
                                }
                            }
                            // Avec sectionType — education
                            if (!out.educations) {
                                for (const vars of compSectionVars('education')) {
                                    const r = await tryFetch(qid, vars);
                                    if (r.ok) { out.compEdu = r; break; }
                                    if (r.status !== 400) break;
                                }
                            }
                            if (out.compExp || out.compEdu) break;
                        }
                    }

                    return out;
                }
            """, [profile_id, pos_qids[:3], edu_qids[:3], cert_qids[:3], comp_qids[:3]])

            if result is None or result.get("error"):
                logger.warning("GraphQL : %s", result)
                return {}

            fetched: dict = {}
            base = "voyager/api/identity/profiles/graphql"

            def _extract_and_store(resp: dict | None, section_name: str, key_suffix: str) -> None:
                if not resp:
                    return
                qid_short = (resp.get("queryId") or "")[:60]
                if resp.get("ok"):
                    data = resp.get("data") or {}
                    if settings.DEBUG:
                        logger.debug("GraphQL %s raw (queryId=%s): %s",
                                     section_name, qid_short, _json.dumps(data)[:800])
                    elems = (
                        data.get("elements")
                        or (data.get("data") or {}).get("elements")
                        or self._gql_extract_elements(data, section_name)
                        or []
                    )
                    if elems:
                        fetched[f"{base}/{key_suffix}"] = {"elements": elems}
                        logger.info("GraphQL %s : %d élément(s) (queryId=%s)",
                                    section_name, len(elems), qid_short)
                    else:
                        keys = list(data.keys())[:10]
                        logger.info("GraphQL %s : OK mais 0 élément — keys=%s (queryId=%s)",
                                    section_name, keys, qid_short)
                else:
                    logger.warning("GraphQL %s : HTTP %s (queryId=%s vars=%s)",
                                   section_name, resp.get("status"), qid_short,
                                   (resp.get("vars") or "")[:80])

            _extract_and_store(result.get("positions"),     "positions",     "positions")
            _extract_and_store(result.get("educations"),    "education",     "education")
            _extract_and_store(result.get("certifications"),"certification", "certification")

            # Components sans sectionType — peut contenir toutes les sections
            comp = result.get("components")
            if comp and comp.get("ok"):
                data = comp.get("data") or {}
                logger.info("GraphQL components (sans sectionType) — keys=%s", list(data.keys())[:10])
                if settings.DEBUG:
                    logger.debug("GraphQL components raw : %s", _json.dumps(data)[:1000])

            _extract_and_store(result.get("compExp"), "experience",    "positions")
            _extract_and_store(result.get("compEdu"), "education",     "education")

            return fetched

        except Exception as exc:
            logger.warning("GraphQL sections échoué : %s", exc)
            return {}

    @staticmethod
    def _gql_extract_elements(data: dict, section_type: str) -> list:
        """Parcourt récursivement le GraphQL response pour trouver les éléments de section."""
        if not isinstance(data, dict):
            return []
        section_keys = {
            "positions":     ["positionView", "positionGroupView", "workExperienceView", "elements"],
            "experience":    ["positionView", "positionGroupView", "workExperienceView", "elements"],
            "education":     ["educationView", "elements"],
            "certification": ["certificationView", "honorsView", "elements"],
        }
        for key in section_keys.get(section_type, ["elements"]):
            if key in data:
                val = data[key]
                if isinstance(val, list):
                    return val
                if isinstance(val, dict):
                    return val.get("elements", [])
        for v in data.values():
            if isinstance(v, dict):
                elems = LinkedInScraper._gql_extract_elements(v, section_type)
                if elems:
                    return elems
        return []

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    async def _navigate(self, page: Page, url: str) -> None:
        try:
            # 1. Charger le feed — vérifier l'authentification sans attendre le JS complet
            await page.goto(
                "https://www.linkedin.com/feed/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await asyncio.sleep(1.5)

            if "/login" in page.url or "authwall" in page.url or "checkpoint" in page.url:
                raise ProfileNotFoundError(
                    "Session invalide — relancez scripts/generate_state.py pour renouveler state.json"
                )
            await self._assert_authenticated(page, context="feed")
            logger.info("Feed chargé — session valide (%s)", page.url[:50])

            # 2. Navigation vers le profil — wait_until="load" attend le chargement
            #    complet des scripts JS (nécessaire pour la hydratation React)
            logger.info("Navigation vers le profil : %s", url)
            await page.goto(
                url,
                wait_until="load",
                referer="https://www.linkedin.com/feed/",
                timeout=60000,
            )
            # Laisser React hydrater après le load event
            await asyncio.sleep(3)

            landed = page.url
            logger.info("URL atterrissage : %s", landed)
            if "linkedin.com/in/" not in landed:
                raise ProfileNotFoundError(
                    f"LinkedIn a redirigé vers une page inattendue : {landed}. "
                    "Relancez generate_state.py et naviguez sur quelques profils avant de fermer."
                )
            await self._assert_authenticated(page, context="profil")

            # Attente networkidle courte : laisse les XHR de sections se terminer
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except PlaywrightTimeoutError:
                pass

            logger.info("Attente du rendu du profil...")
            try:
                # LinkedIn 2024+ : sections avec componentkey, ou ancienne structure
                await page.wait_for_selector(
                    "h1, h2, section[componentkey], .scaffold-layout__main, .top-card-layout__title, [data-section]",
                    state="visible",
                    timeout=25000,
                )
                logger.info("Contenu profil détecté")
            except PlaywrightTimeoutError:
                logger.warning("Sélecteur profil non trouvé — extraction tentée quand même")

        except PlaywrightTimeoutError as exc:
            raise ScraperTimeoutError(f"Timeout lors du chargement : {url}") from exc

    @staticmethod
    async def _assert_authenticated(page: Page, context: str = "") -> None:
        """
        Détecte si LinkedIn sert la page guest sans rediriger.

        L'élément #config avec data-member-id="0" est présent UNIQUEMENT sur les pages
        guest (SSR). Le feed/profil authentifié (SPA React) n'a pas de #config du tout —
        donc on vérifie l'existence du marqueur guest, pas l'absence de membre.
        """
        is_guest: bool = await page.evaluate("""
            () => {
                const config = document.getElementById('config');
                if (!config) return false;  // SPA authentifié — pas de #config
                const memberId = config.dataset?.memberId ?? '';
                const jetTags = config.dataset?.jetTags ?? '';
                return memberId === '0' || jetTags.includes('guest');
            }
        """)
        if is_guest:
            raise ProfileNotFoundError(
                f"Session expirée — LinkedIn sert la page guest{' (' + context + ')' if context else ''}. "
                "Relancez scripts/generate_state.py pour renouveler state.json."
            )

    def _check_redirects(self, page: Page) -> None:
        current_url = page.url
        if "checkpoint" in current_url or "captcha" in current_url.lower():
            raise CaptchaDetectedError(f"Challenge détecté : {current_url}")
        if "authwall" in current_url or "/login" in current_url:
            raise ProfileNotFoundError(f"Redirection vers la page de connexion : {current_url}")

    async def _scroll_to_load(self, page: Page) -> None:
        """Scroll progressif pour déclencher le lazy-loading des sections."""
        try:
            for _ in range(8):
                await page.evaluate("window.scrollBy(0, window.innerHeight * 0.75)")
                await asyncio.sleep(0.8)
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except PlaywrightTimeoutError:
                pass
            await page.evaluate("window.scrollTo(0, 0)")
            await asyncio.sleep(0.5)
        except Exception as exc:
            # LinkedIn peut naviguer (rediriger) pendant le scroll — on continue sans crasher
            logger.warning("Scroll interrompu (%s) — extraction tentée quand même", exc)

    async def _expand_all_sections(self, page: Page) -> None:
        """Clique sur tous les boutons 'voir plus' / 'show more' non encore dépliés."""
        keywords = {"show more", "voir plus", "afficher plus", "more", "plus"}
        try:
            buttons = await page.query_selector_all("button[aria-expanded='false']")
            for btn in buttons:
                try:
                    text = (await btn.text_content() or "").strip().lower()
                    if any(kw in text for kw in keywords):
                        await btn.click()
                        await asyncio.sleep(0.35)
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("expand_all_sections interrompu : %s", exc)

    async def _debug_dump(self, page: Page) -> None:
        try:
            html = await page.content()
            with open("debug_profile.html", "w", encoding="utf-8") as f:
                f.write(html)
            logger.debug("HTML sauvegardé dans debug_profile.html")
        except Exception as exc:
            logger.debug("Impossible de sauvegarder le HTML : %s", exc)

    @staticmethod
    async def _debug_dump_api(api_responses: dict) -> None:
        import json
        try:
            out = {}
            for url, data in api_responses.items():
                key = url.split("linkedin.com/")[-1][:300]
                out[key] = data
            with open("debug_api_responses.json", "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
            logger.debug("API responses sauvegardées dans debug_api_responses.json (%d entrées)", len(out))
        except Exception as exc:
            logger.debug("Impossible de sauvegarder les API responses : %s", exc)

    # ------------------------------------------------------------------
    # Détection du type de profil
    # ------------------------------------------------------------------

    async def _detect_type(self, page: Page) -> ProfileType:
        """
        Renvoie 'authenticated' si le SPA React a hydraté la page,
        'public' si on est sur la version SSR publique.

        LinkedIn 2024+ utilise des classes CSS hachées mais conserve l'attribut
        componentkey sur les sections — c'est le sélecteur stable à privilégier.
        """
        # Nouvelle structure LinkedIn (2024+) : sections avec componentkey
        if await page.query_selector("section[componentkey]"):
            return "authenticated"
        # Ancienne structure SPA authentifiée
        if await page.query_selector("[id='experience'], .artdeco-card, .scaffold-layout__main"):
            return "authenticated"
        # Profil public SSR
        if await page.query_selector(".top-card-layout__title, [data-section]"):
            return "public"
        return "unknown"

    # ------------------------------------------------------------------
    # Extraction principale (routage selon type de profil)
    # ------------------------------------------------------------------

    async def _extract_profile(self, page: Page, url: str, api_responses: dict | None = None) -> LinkedInProfile:
        ptype = await self._detect_type(page)
        logger.info("Type de profil : %s", ptype)

        if ptype == "authenticated":
            return await self._extract_authenticated(page, url, api_responses or {})
        else:
            return await self._extract_public(page, url)

    # ==================================================================
    # PROFIL AUTHENTIFIÉ (SPA React — artdeco, id="experience" etc.)
    # ==================================================================

    async def _extract_authenticated(self, page: Page, url: str, api_responses: dict | None = None) -> LinkedInProfile:
        api_responses = api_responses or {}
        full_name = await self._auth_name(page)
        headline = await self._auth_headline(page)
        location = await self._auth_location(page)
        about = await self._auth_about(page)

        # Tenter l'extraction depuis les réponses API interceptées avant le DOM
        experiences = self._api_experiences(api_responses) or await self._auth_experiences(page)
        education   = self._api_education(api_responses)   or await self._auth_education(page)
        certifications = self._api_certifications(api_responses) or await self._auth_certifications(page)

        logger.info(
            "Extraction API : %d exp / %d edu / %d cert — DOM fallback si 0",
            len(experiences), len(education), len(certifications),
        )

        return LinkedInProfile(
            full_name=full_name,
            headline=headline,
            location=location,
            about=about,
            experiences=experiences,
            education=education,
            certifications=certifications,
            profile_url=url,
            scraped_at=datetime.now(timezone.utc).isoformat(),
        )

    # ==================================================================
    # EXTRACTION DEPUIS LES RÉPONSES API VOYAGER INTERCEPTÉES
    # ==================================================================

    @staticmethod
    def _api_elements(api_responses: dict, *keywords: str) -> list:
        """Renvoie la liste 'elements' de la première réponse API correspondant aux keywords.
        Gère les deux formats LinkedIn : {elements:[...]} et {data:{elements:[...]}}."""
        for url, data in api_responses.items():
            if any(k in url for k in keywords):
                elements = (
                    data.get("elements")
                    or (data.get("data") or {}).get("elements")
                    or []
                )
                if elements:
                    logger.debug("API source : %s (%d elements)", url.split("/")[-1][:60], len(elements))
                    return elements
        return []

    def _api_experiences(self, api_responses: dict) -> List[Experience]:
        elements = self._api_elements(api_responses, "position", "workExperience")
        results = []
        for el in elements:
            title   = el.get("title") or el.get("localizedTitle", "")
            company = (el.get("company") or {}).get("miniCompany", {}).get("name") or el.get("companyName", "")
            tp      = el.get("timePeriod") or {}
            start   = tp.get("startDate", {})
            end     = tp.get("endDate", {})
            duration = self._fmt_period(start, end)
            loc     = el.get("locationName") or el.get("geoLocationName")
            desc    = el.get("description") or el.get("localizedDescription")
            if title:
                results.append(Experience(title=title, company=company or "Unknown", duration=duration, location=loc, description=desc))
        return results

    def _api_education(self, api_responses: dict) -> List[Education]:
        elements = self._api_elements(api_responses, "education")
        results = []
        for el in elements:
            school = el.get("schoolName") or (el.get("school") or {}).get("schoolName", "")
            degree = el.get("degreeName") or el.get("localizedDegreeName")
            field  = el.get("fieldOfStudy")
            tp     = el.get("timePeriod") or {}
            duration = self._fmt_period(tp.get("startDate", {}), tp.get("endDate", {}))
            if school:
                results.append(Education(school=school, degree=degree, field=field, duration=duration))
        return results

    def _api_certifications(self, api_responses: dict) -> List[Certification]:
        elements = self._api_elements(api_responses, "certification")
        results = []
        for el in elements:
            name   = el.get("name") or el.get("localizedName", "")
            org    = (el.get("company") or {}).get("miniCompany", {}).get("name") or el.get("authority")
            issued = el.get("timePeriod", {}).get("startDate") or {}
            issued_str = f"{issued.get('month', '')}/{issued.get('year', '')}".strip("/") or None
            if name:
                results.append(Certification(name=name, organization=org, issued_date=issued_str))
        return results

    @staticmethod
    def _fmt_period(start: dict, end: dict) -> Optional[str]:
        def fmt(d: dict) -> str:
            if not d:
                return ""
            month = d.get("month", "")
            year  = d.get("year", "")
            return f"{month}/{year}".strip("/") if month else str(year)
        s, e = fmt(start), fmt(end)
        if s and e:
            return f"{s} – {e}"
        if s:
            return f"{s} – présent"
        return None

    async def _auth_name(self, page: Page) -> str:
        # Source la plus fiable : <title> "Prénom Nom | LinkedIn" (rendu côté serveur)
        title = await page.title()
        if " | " in title:
            name = title.split(" | ")[0].strip()
            if name and len(name) > 2:
                return name
        # Fallback : h1 ou h2 dans la section Topcard uniquement (évite les toasts/nav)
        topcard = await page.query_selector("section[componentkey*='Topcard']")
        if topcard:
            for sel in ("h1", "h2"):
                el = await topcard.query_selector(sel)
                if el:
                    t = (await el.text_content() or "").strip()
                    if t and len(t) > 2:
                        return t
        return "Unknown"

    async def _auth_headline(self, page: Page) -> Optional[str]:
        # Ancienne structure : classes sémantiques
        for sel in ('div[class*="headline"]', ".text-body-medium.break-words", "div.text-body-medium"):
            el = await page.query_selector(sel)
            if el:
                t = (await el.text_content() or "").strip()
                if t and len(t) > 2:
                    return t
        # Nouvelle structure : extraire les textes aria-hidden de la Topcard,
        # puis renvoyer le premier texte qui n'est pas le nom
        topcard = await page.query_selector("section[componentkey*='Topcard']")
        if topcard:
            name = (await page.title()).split(" | ")[0].strip()
            texts = await self._aria_hidden_texts(topcard)
            for t in texts:
                if t == name or len(t) < 4:
                    continue
                if not self._is_duration(t) and not self._is_location(t):
                    return t
        return None

    async def _auth_location(self, page: Page) -> Optional[str]:
        # Ancienne structure
        for sel in ("span.text-body-small.inline.t-black--light.break-words", "span[class*='geo']"):
            el = await page.query_selector(sel)
            if el:
                t = (await el.text_content() or "").strip()
                if t:
                    return t
        # Nouvelle structure : dans la Topcard, chercher un texte qui ressemble à une localisation
        topcard = await page.query_selector("section[componentkey*='Topcard']")
        if topcard:
            name = (await page.title()).split(" | ")[0].strip()
            texts = await self._aria_hidden_texts(topcard)
            for t in texts:
                if t == name or len(t) < 3:
                    continue
                if self._is_location(t):
                    return t
        return None

    async def _auth_about(self, page: Page) -> Optional[str]:
        section = await self._find_auth_section(page, "about")
        if not section:
            return None
        result: Optional[str] = await section.evaluate("""
            el => {
                // Nouvelle structure : texte direct dans le DOM (pas de aria-hidden)
                const spans = el.querySelectorAll('span[aria-hidden="true"]');
                for (const s of spans) {
                    const t = s.innerText?.trim();
                    if (t && t.length > 30) return t;
                }
                // Fallback : innerText de la section, en retirant le titre h2
                const heading = el.querySelector('h2')?.innerText?.trim() || '';
                const full = el.innerText?.trim() || '';
                const body = heading && full.startsWith(heading)
                    ? full.slice(heading.length).trim()
                    : full;
                return body.length > 30 ? body : null;
            }
        """)
        return result or None

    async def _auth_experiences(self, page: Page) -> List[Experience]:
        section = await self._find_auth_section(page, "experience")
        if not section:
            return []
        items = await self._get_items(section)
        logger.debug("Experience (auth) : %d items", len(items))
        return [r for r in [await self._parse_auth_exp(i) for i in items] if r]

    async def _auth_education(self, page: Page) -> List[Education]:
        section = await self._find_auth_section(page, "education")
        if not section:
            return []
        items = await self._get_items(section)
        return [r for r in [await self._parse_auth_edu(i) for i in items] if r]

    async def _auth_certifications(self, page: Page) -> List[Certification]:
        section = await self._find_auth_section(page, "licenses_and_certifications")
        if not section:
            return []
        items = await self._get_items(section)
        return [r for r in [await self._parse_auth_cert(i) for i in items] if r]

    async def _find_auth_section(self, page: Page, section_id: str) -> Optional[ElementHandle]:
        # Log des componentkeys disponibles (aide au diagnostic des sections manquantes)
        if logger.isEnabledFor(logging.DEBUG):
            ckeys = await page.evaluate(
                "() => [...document.querySelectorAll('section[componentkey]')].map(s => s.getAttribute('componentkey'))"
            )
            logger.debug("componentkeys présents : %s", ckeys)

        # LinkedIn 2024+ : attribut componentkey avec suffixe stable par section
        _componentkey_suffixes = {
            "experience":                   ["Experience"],
            "education":                    ["Education"],
            "licenses_and_certifications":  ["Certification", "License", "Licenses"],
            "about":                        ["About"],
        }
        for suffix in _componentkey_suffixes.get(section_id, []):
            el = await page.query_selector(f"section[componentkey*='{suffix}']")
            if el:
                return el

        # Ancienne structure : ancre id dans la section
        handle = await page.evaluate_handle(f"""
            () => {{
                const anchor = document.getElementById('{section_id}');
                if (anchor) return anchor.closest('section') || null;
                return null;
            }}
        """)
        el = handle.as_element()
        if el:
            return el

        # Fallback texte h2
        labels = {
            "experience": ["experience", "expérience"],
            "education": ["education", "formation"],
            "licenses_and_certifications": ["licence", "certification", "license"],
            "about": ["about", "à propos", "infos"],
        }.get(section_id, [])
        for section in await page.query_selector_all("section"):
            h2 = await section.query_selector("h2")
            if h2:
                txt = (await h2.text_content() or "").lower()
                if any(kw in txt for kw in labels):
                    return section
        return None

    async def _get_items(self, section: ElementHandle) -> List[ElementHandle]:
        return (
            await section.query_selector_all("li.artdeco-list__item")
            or await section.query_selector_all("ul > li")
            or await section.query_selector_all("li")
        )

    async def _parse_auth_exp(self, item: ElementHandle) -> Optional[Experience]:
        texts = await self._aria_hidden_texts(item)
        if len(texts) < 2:
            return None
        title, company = texts[0], texts[1]
        duration = next((t for t in texts[2:] if self._is_duration(t)), None)
        location = next((t for t in texts[2:] if self._is_location(t) and t != duration), None)
        description = next((t for t in texts[2:] if len(t) > 60 and t not in (duration, location)), None)
        return Experience(title=title, company=company, duration=duration, location=location, description=description)

    async def _parse_auth_edu(self, item: ElementHandle) -> Optional[Education]:
        texts = await self._aria_hidden_texts(item)
        if not texts:
            return None
        school = texts[0]
        degree = texts[1] if len(texts) > 1 else None
        duration = next((t for t in texts if self._is_duration(t)), None)
        field = texts[2] if len(texts) > 2 and not self._is_duration(texts[2]) else None
        return Education(school=school, degree=degree, field=field, duration=duration)

    async def _parse_auth_cert(self, item: ElementHandle) -> Optional[Certification]:
        texts = await self._aria_hidden_texts(item)
        if not texts:
            return None
        name = texts[0]
        organization = texts[1] if len(texts) > 1 else None
        issued_date = next((t for t in texts[2:] if self._is_date(t) or "issued" in t.lower()), None)
        return Certification(name=name, organization=organization, issued_date=issued_date)

    # ==================================================================
    # PROFIL PUBLIC (SSR — top-card-layout__*, data-section, profile-section-card)
    # ==================================================================

    async def _extract_public(self, page: Page, url: str) -> LinkedInProfile:
        full_name = await self._pub_name(page)
        headline = await self._pub_headline(page)
        location = await self._pub_location(page)
        about = await self._pub_about(page)
        experiences = await self._pub_section_items(page, "experience", self._parse_pub_exp)
        education = await self._pub_section_items(page, "education", self._parse_pub_edu)
        certifications = await self._pub_section_items(page, "certifications", self._parse_pub_cert)

        return LinkedInProfile(
            full_name=full_name,
            headline=headline,
            location=location,
            about=about,
            experiences=experiences,
            education=education,
            certifications=certifications,
            profile_url=url,
            scraped_at=datetime.now(timezone.utc).isoformat(),
        )

    async def _pub_name(self, page: Page) -> str:
        for sel in ("h1.top-card-layout__title", "h1"):
            el = await page.query_selector(sel)
            if el:
                t = (await el.text_content() or "").strip()
                if t:
                    return t
        return "Unknown"

    async def _pub_headline(self, page: Page) -> Optional[str]:
        """
        Dans le profil public, le titre professionnel est dans un h2 ou un span
        juste après le h1 — mais seulement si l'utilisateur l'a renseigné.
        """
        for sel in ("h2.top-card-layout__headline", ".top-card-layout__headline"):
            el = await page.query_selector(sel)
            if el:
                t = (await el.text_content() or "").strip()
                if t:
                    return t
        return None

    async def _pub_location(self, page: Page) -> Optional[str]:
        """
        Structure confirmée dans debug_profile.html :
        div.profile-info-subheader > span:first-child → "Dubai, United Arab Emirates"
        """
        el = await page.query_selector("div.profile-info-subheader > span:first-child")
        if el:
            t = (await el.text_content() or "").strip()
            if t:
                return t
        # Fallback : h3.top-card-layout__first-subline span
        el = await page.query_selector("h3.top-card-layout__first-subline span")
        if el:
            t = (await el.text_content() or "").strip()
            if t and "Contact" not in t:
                return t
        return None

    async def _pub_about(self, page: Page) -> Optional[str]:
        for sel in ("section[data-section='summary']", "section[data-section='about']"):
            section = await page.query_selector(sel)
            if section:
                el = await section.query_selector("p, div.core-section-container__content")
                if el:
                    t = (await el.text_content() or "").strip()
                    if t:
                        return t
        return None

    async def _pub_section_items(self, page: Page, section_name: str, parser) -> list:
        """
        Structure confirmée : section[data-section="certifications"] > ul > li.profile-section-card
        Même pattern pour experience et education si présents.
        """
        section = await page.query_selector(f"section[data-section='{section_name}']")
        if not section:
            logger.debug("Section publique '%s' absente (profil limité ou non rempli)", section_name)
            return []
        items = (
            await section.query_selector_all("li.profile-section-card")
            or await section.query_selector_all("ul > li")
        )
        logger.debug("Section '%s' : %d item(s)", section_name, len(items))
        return [r for r in [await parser(i) for i in items] if r]

    async def _parse_pub_exp(self, item: ElementHandle) -> Optional[Experience]:
        """
        Structure publique experience (même pattern que certifications) :
          h3 → titre du poste
          h4 → entreprise
          time ou span avec dates → durée
        """
        title = await self._pub_h3_text(item)
        if not title:
            return None
        company = await self._pub_h4_text(item)
        duration = await self._pub_date_text(item)
        return Experience(title=title, company=company or "Unknown", duration=duration)

    async def _parse_pub_edu(self, item: ElementHandle) -> Optional[Education]:
        school = await self._pub_h3_text(item)
        if not school:
            return None
        degree = await self._pub_h4_text(item)
        duration = await self._pub_date_text(item)
        return Education(school=school, degree=degree, duration=duration)

    async def _parse_pub_cert(self, item: ElementHandle) -> Optional[Certification]:
        """
        Structure confirmée dans debug_profile.html :
          h3 (text ou h3 > a) → nom de la certification
          h4 > a              → organisation émettrice
          span > time         → date d'émission
        """
        name = await self._pub_h3_text(item)
        if not name:
            return None
        organization = await self._pub_h4_text(item)
        issued_date = await self._pub_date_text(item)
        return Certification(name=name, organization=organization, issued_date=issued_date)

    # ------------------------------------------------------------------
    # Helpers pub (extraire texte de h3, h4, time dans un item public)
    # ------------------------------------------------------------------

    @staticmethod
    async def _pub_h3_text(item: ElementHandle) -> Optional[str]:
        el = await item.query_selector("h3")
        return (await el.text_content() or "").strip() or None if el else None

    @staticmethod
    async def _pub_h4_text(item: ElementHandle) -> Optional[str]:
        for sel in ("h4 a", "h4"):
            el = await item.query_selector(sel)
            if el:
                t = (await el.text_content() or "").strip()
                if t:
                    return t
        return None

    @staticmethod
    async def _pub_date_text(item: ElementHandle) -> Optional[str]:
        # Chercher d'abord l'élément <time> (plus sémantique)
        el = await item.query_selector("time")
        if el:
            # Préférer le span parent qui contient "Issued Mar 2024" → on garde juste la date
            t = (await el.text_content() or "").strip()
            if t:
                return t
        # Fallback : span avec texte ressemblant à une date
        for span in await item.query_selector_all("span"):
            t = (await span.text_content() or "").strip()
            # Nettoyer le préfixe "Issued " / "Délivré "
            t = t.removeprefix("Issued ").removeprefix("Délivré ").strip()
            if LinkedInScraper._is_date(t) or LinkedInScraper._is_duration(t):
                return t
        return None

    # ------------------------------------------------------------------
    # Helpers communs
    # ------------------------------------------------------------------

    @staticmethod
    async def _aria_hidden_texts(el: ElementHandle) -> List[str]:
        """Extrait le texte des spans aria-hidden (pattern SPA authentifié)."""
        spans = await el.query_selector_all("span[aria-hidden='true']")
        texts = []
        for span in spans:
            t = (await span.text_content() or "").strip()
            if t and t not in texts:
                texts.append(t)
        if not texts:
            raw: str = await el.evaluate("e => e.innerText || ''")
            texts = [line.strip() for line in raw.splitlines() if line.strip()]
        return texts

    @staticmethod
    def _is_duration(text: str) -> bool:
        markers = ("·", "yr", "mos", " an", "mois", "présent", "present", " - ", "–", "—")
        return any(m in text.lower() for m in markers)

    @staticmethod
    def _is_location(text: str) -> bool:
        return "," in text and len(text) < 70 and not LinkedInScraper._is_duration(text)

    @staticmethod
    def _is_date(text: str) -> bool:
        months = (
            "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
            "janv", "févr", "mars", "avr", "mai", "juin", "juil", "août", "sept",
        )
        lower = text.lower()
        return any(m in lower for m in months) or any(c.isdigit() for c in text)
