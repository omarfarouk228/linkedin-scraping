"""
Utilitaires Playwright — contexte navigateur anti-détection.

Pourquoi LinkedIn sert parfois le profil public SSR malgré des cookies valides :
  LinkedIn utilise PerimeterX/HUMAN Security pour détecter les navigateurs automatisés.
  Même avec li_at valide, un fingerprint headless déclenche une vue dégradée.

Contre-mesures appliquées ici :
  1. Stealth script complet (WebGL, canvas, plugins, hardware, permissions, chrome runtime)
  2. En-têtes HTTP Client Hints (sec-ch-ua) qui imitent un vrai Chrome sur macOS
  3. Option channel="chrome" pour utiliser Chrome installé (moins détectable que Chromium)
  4. Si HEADLESS=false dans .env → fenêtre visible, quasi indétectable
"""
import asyncio
import json
import logging
import random
from pathlib import Path
from typing import Optional, Tuple

from playwright.async_api import Browser, BrowserContext, Playwright

logger = logging.getLogger(__name__)

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Stealth complet — masque tous les indicateurs connus de détection headless
_STEALTH_SCRIPT = """
(() => {
  // 1. Supprimer navigator.webdriver
  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

  // 2. Simuler des plugins réalistes
  const makePlugin = (name, filename, desc, mimeTypes) => {
    const plugin = Object.create(Plugin.prototype);
    Object.defineProperties(plugin, {
      name: { value: name }, filename: { value: filename }, description: { value: desc },
      length: { value: mimeTypes.length }
    });
    mimeTypes.forEach((mt, i) => { plugin[i] = mt; });
    return plugin;
  };
  const pluginArray = Object.create(PluginArray.prototype);
  const plugins = [
    makePlugin('Chrome PDF Plugin', 'internal-pdf-viewer', 'Portable Document Format', []),
    makePlugin('Chrome PDF Viewer', 'mhjfbmdgcfjbbpaeojofohoefgiehjai', '', []),
    makePlugin('Native Client', 'internal-nacl-plugin', '', []),
  ];
  plugins.forEach((p, i) => { pluginArray[i] = p; });
  Object.defineProperty(pluginArray, 'length', { value: plugins.length });
  Object.defineProperty(navigator, 'plugins', { get: () => pluginArray });

  // 3. Langues réalistes
  Object.defineProperty(navigator, 'languages', { get: () => ['fr-FR', 'fr', 'en-US', 'en'] });

  // 4. Écran réaliste (macOS Retina)
  Object.defineProperty(window, 'devicePixelRatio', { get: () => 2 });
  Object.defineProperty(screen, 'width',       { get: () => 1440 });
  Object.defineProperty(screen, 'height',      { get: () => 900  });
  Object.defineProperty(screen, 'availWidth',  { get: () => 1440 });
  Object.defineProperty(screen, 'availHeight', { get: () => 877  });
  Object.defineProperty(screen, 'colorDepth',  { get: () => 24  });
  Object.defineProperty(screen, 'pixelDepth',  { get: () => 24  });

  // 5. Chrome runtime complet
  window.chrome = {
    app: { isInstalled: false, InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' }, RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' } },
    runtime: { OnInstalledReason: {}, OnRestartRequiredReason: {}, PlatformArch: {}, PlatformNaclArch: {}, PlatformOs: {}, RequestUpdateCheckStatus: {} },
    loadTimes: function() { return { commitLoadTime: 0, connectionInfo: 'http/1.1', finishDocumentLoadTime: 0, finishLoadTime: 0, firstPaintAfterLoadTime: 0, firstPaintTime: 0, navigationType: 'Other', npnNegotiatedProtocol: 'unknown', requestTime: 0, startLoadTime: 0, wasAlternateProtocolAvailable: false, wasFetchedViaSpdy: false, wasNpnNegotiated: false }; },
    csi: function() { return { onloadT: Date.now(), pageT: 0, startE: 0, tran: 15 }; },
  };

  // 6. Permissions API réaliste
  const originalQuery = window.Permissions && window.Permissions.prototype.query;
  if (originalQuery) {
    window.Permissions.prototype.query = function(parameters) {
      return parameters.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : originalQuery.call(this, parameters);
    };
  }

  // 7. WebGL — usurper un GPU Apple réaliste
  const getParameterProxyHandler = {
    apply: function(target, ctx, args) {
      const param = args[0];
      const UNMASKED_VENDOR_WEBGL   = 0x9245;
      const UNMASKED_RENDERER_WEBGL = 0x9246;
      if (param === UNMASKED_VENDOR_WEBGL)   return 'Apple Inc.';
      if (param === UNMASKED_RENDERER_WEBGL) return 'Apple M1';
      return Reflect.apply(target, ctx, args);
    }
  };
  const origGetCtx = HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = function(type, attribs) {
    const ctx = origGetCtx.call(this, type, attribs);
    if (ctx && (type === 'webgl' || type === 'webgl2') && ctx.getParameter) {
      ctx.getParameter = new Proxy(ctx.getParameter, getParameterProxyHandler);
    }
    return ctx;
  };

  // 8. Connexion réseau réaliste
  if (navigator.connection) {
    Object.defineProperty(navigator.connection, 'rtt',                { get: () => 50   });
    Object.defineProperty(navigator.connection, 'downlink',           { get: () => 10   });
    Object.defineProperty(navigator.connection, 'effectiveType',      { get: () => '4g' });
    Object.defineProperty(navigator.connection, 'saveData',           { get: () => false });
  }

  // 9. Hardware réaliste
  Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8  });
  Object.defineProperty(navigator, 'deviceMemory',        { get: () => 8  });

  // 10. Supprimer les marqueurs headless dans navigator
  delete navigator.__proto__.webdriver;
})();
"""


async def random_delay(min_ms: int = 1000, max_ms: int = 3000) -> None:
    await asyncio.sleep(random.uniform(min_ms, max_ms) / 1000)


def _resolve_state_path(state_json_path: str) -> Optional[str]:
    p = Path(state_json_path)
    if not p.is_absolute():
        p = Path.cwd() / p
    return str(p) if p.exists() else None


def _count_cookies(state_json_path: str) -> int:
    try:
        return len(json.loads(Path(state_json_path).read_text()).get("cookies", []))
    except Exception:
        return 0


async def create_browser_context(
    playwright: Playwright,
    state_json_path: str,
    headless: bool = True,
) -> Tuple[Browser, BrowserContext]:
    """
    Crée un contexte Playwright avec anti-détection maximale.

    Conseil : si LinkedIn sert encore le profil public SSR malgré les cookies,
    positionner HEADLESS=false dans .env pour ouvrir une fenêtre visible.
    Les navigateurs visibles sont quasi indétectables par PerimeterX.
    """
    launch_kwargs = dict(
        headless=headless,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
        ],
    )

    # Tenter d'utiliser Chrome installé (moins détectable que Chromium bundlé)
    try:
        browser = await playwright.chromium.launch(channel="chrome", **launch_kwargs)
        logger.info("Navigateur : Chrome installé (channel=chrome)")
    except Exception:
        browser = await playwright.chromium.launch(**launch_kwargs)
        logger.info("Navigateur : Chromium (Chrome non trouvé)")

    resolved_path = _resolve_state_path(state_json_path)
    if resolved_path:
        logger.info("Session chargée : %s (%d cookies)", resolved_path, _count_cookies(resolved_path))
    else:
        logger.warning("state.json introuvable à '%s'", state_json_path)

    context = await browser.new_context(
        storage_state=resolved_path,
        user_agent=_DEFAULT_USER_AGENT,
        viewport={"width": 1280, "height": 900},
        locale="fr-FR",
        timezone_id="Europe/Paris",
        # Client Hints — indique à LinkedIn un vrai Chrome sur macOS
        extra_http_headers={
            "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
            "sec-ch-ua": '"Google Chrome";v="124", "Chromium";v="124", "Not-A.Brand";v="99"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
        },
    )

    await context.add_init_script(_STEALTH_SCRIPT)
    return browser, context
