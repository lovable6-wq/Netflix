import discord
from discord import app_commands
import asyncio
import os
import random
import re
import time
import logging
import threading
import httpx
from flask import Flask
from seleniumbase import sb_cdp

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

TOKEN = os.getenv("DISCORD_TOKEN", "")
TARGET_URL = "https://nftools.top/tools/nftoken-link/"
CACHE_FILE = "links_cache.txt"
CACHE_TARGET = 5           # links a mantener en cola
CACHE_MIN = 3              # si baja de aquí, el worker se activa
WORKER_SLEEP = 30          # segundos entre ciclos del worker
WORKER_COOLDOWN = 10       # segundos tras generar uno

PROXY_SOURCES = [
    "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/all/data.txt",
    "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/all.txt",
    "https://raw.githubusercontent.com/stormsia/proxy-list/main/working_proxies.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
]

VALID_REGIONS = [
    "US", "GB", "CA", "AU", "DE", "FR", "ES", "IT", "MX", "AR", "CO", "CL",
    "PE", "BR", "JP", "KR", "IN", "NL", "SE", "NO", "DK", "FI", "PL", "TR",
    "SA", "AE", "EG", "ZA", "NG", "KE", "PH", "ID", "TH", "VN", "MY", "SG",
]

PROXY_CACHE_TTL = 240
TURNSTILE_WAIT = 15
TOKEN_WAIT = 60            # subido de 30 a 60
MAX_PROXY_FAILS = 1

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("nftoken-bot")

# ---------------------------------------------------------------------------
# HEALTH SERVER (Flask, hilo principal)
# ---------------------------------------------------------------------------

app = Flask(__name__)

@app.route("/")
def health():
    return "OK", 200

@app.route("/healthz")
def healthz():
    return {"status": "alive", "cache": cache_count(), "ts": time.time()}, 200

# ---------------------------------------------------------------------------
# CACHÉ EN TXT
# ---------------------------------------------------------------------------

cache_lock = threading.Lock()

def cache_count() -> int:
    if not os.path.exists(CACHE_FILE):
        return 0
    with cache_lock:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return sum(1 for _ in f if _.strip())

def cache_push(region: str, links: dict):
    line = f"{region}|{links['TV']}|{links['PC']}|{links['Mobile']}\n"
    with cache_lock:
        with open(CACHE_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    log.info(f"Cache +1 region={region} total={cache_count()}")

def cache_pop() -> dict | None:
    """Saca la primera línea del txt y la borra."""
    with cache_lock:
        if not os.path.exists(CACHE_FILE):
            return None
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip()]
        if not lines:
            return None
        first = lines[0]
        rest = lines[1:]
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            for l in rest:
                f.write(l + "\n")
    parts = first.split("|")
    if len(parts) != 4:
        return None
    return {
        "region": parts[0],
        "links": {"TV": parts[1], "PC": parts[2], "Mobile": parts[3]},
    }

# ---------------------------------------------------------------------------
# PROXIES
# ---------------------------------------------------------------------------

_proxy_cache: list[str] = []
_proxy_cache_time: float = 0.0
_proxy_fails: dict[str, int] = {}
_proxy_lock = asyncio.Lock()

def _clean_proxy_line(line: str) -> str | None:
    line = line.strip()
    if not line or line.startswith("#") or ":" not in line:
        return None
    if "://" in line:
        line = line.split("://", 1)[1]
    if line.count(":") != 1:
        return None
    host, port = line.split(":", 1)
    if not host or not port.isdigit():
        return None
    return f"{host}:{port}"

async def fetch_proxies() -> list[str]:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
        for url in PROXY_SOURCES:
            try:
                r = await c.get(url)
                if r.status_code != 200:
                    continue
                cleaned = [_clean_proxy_line(l) for l in r.text.splitlines()]
                cleaned = [p for p in cleaned if p]
                if cleaned:
                    log.info(f"Proxies cargados: {len(cleaned)}")
                    return cleaned
            except Exception as e:
                log.warning(f"Fuente falló: {url} -> {e}")
    return []

async def refresh_proxies_if_needed():
    global _proxy_cache, _proxy_cache_time
    if _proxy_cache and (time.time() - _proxy_cache_time) < PROXY_CACHE_TTL:
        return
    async with _proxy_lock:
        if _proxy_cache and (time.time() - _proxy_cache_time) < PROXY_CACHE_TTL:
            return
        _proxy_cache = await fetch_proxies()
        _proxy_cache_time = time.time()

def mark_proxy_fail(proxy: str | None):
    if not proxy:
        return
    _proxy_fails[proxy] = _proxy_fails.get(proxy, 0) + 1

async def validate_proxy(proxy: str, timeout: float = 5.0) -> bool:
    try:
        async with httpx.AsyncClient(
            proxies=f"http://{proxy}",
            timeout=timeout,
            follow_redirects=True,
        ) as c:
            r = await c.get("http://httpbin.org/ip")
            return r.status_code == 200
    except Exception:
        return False

async def pick_live_proxy(max_tries: int = 15) -> str | None:
    await refresh_proxies_if_needed()
    if not _proxy_cache:
        return None
    for _ in range(max_tries):
        candidates = [p for p in _proxy_cache if _proxy_fails.get(p, 0) < MAX_PROXY_FAILS]
        if not candidates:
            _proxy_fails.clear()
            candidates = _proxy_cache
        proxy = random.choice(candidates)
        if await validate_proxy(proxy):
            return proxy
        mark_proxy_fail(proxy)
    return None

# ---------------------------------------------------------------------------
# GENERACIÓN
# ---------------------------------------------------------------------------

def build_links(token: str) -> dict:
    return {
        "TV": f"https://netflix.com/tv2?nftoken={token}",
        "PC": f"https://netflix.com/?nftoken={token}",
        "Mobile": f"https://netflix.com/unsupported?nftoken={token}",
    }

def _select_country(sb, region: str) -> bool:
    try:
        sb.select_option_by_text("select", region)
        return True
    except Exception:
        pass
    try:
        sb.click("button[role='combobox'], [data-radix-collection-item]")
        sb.sleep(0.5)
        sb.click(f"text={region}")
        return True
    except Exception:
        pass
    try:
        sb.execute_script(f"""
            const sel = document.querySelector('select');
            if (sel) {{
                for (let o of sel.options) {{
                    if (o.value === '{region}' || o.text.includes('{region}')) {{
                        sel.value = o.value;
                        sel.dispatchEvent(new Event('change', {{bubbles:true}}));
                        break;
                    }}
                }}
            }}
        """)
        return True
    except Exception:
        return False

def _click_generate(sb) -> bool:
    """Click en el botón de generar con muchos textos posibles."""
    texts = [
        "Generate", "Get Link", "Get NFToken", "Create", "Obtener",
        "Generar", "Get Link Now", "Generate Link", "Create Link",
        "Get Free Link", "Fetch Link", "New Link",
    ]
    for text in texts:
        try:
            sb.click(f"button:contains('{text}')")
            return True
        except Exception:
            continue
    # Fallback: cualquier botón que no sea el del país ni el de cerrar
    try:
        sb.click("button:not([role='combobox']):not([aria-label='Close'])")
        return True
    except Exception:
        return False

def _extract_token(sb) -> tuple[str | None, str]:
    """
    Espera el nftoken escarbando TODO el DOM:
    hrefs, inputs, textareas, code, pre, divs, cualquier texto.
    """
    deadline = time.time() + TOKEN_WAIT
    while time.time() < deadline:
        sb.sleep(1)

        # 1. JS: recorrer todos los elementos y devolver cualquier texto con nftoken=
        try:
            found = sb.execute_script("""
                const results = [];
                // inputs y textareas
                document.querySelectorAll('input, textarea').forEach(el => {
                    if (el.value && el.value.includes('nftoken=')) results.push(el.value);
                });
                // hrefs
                document.querySelectorAll('a[href]').forEach(el => {
                    if (el.href && el.href.includes('nftoken=')) results.push(el.href);
                });
                // cualquier elemento visible que contenga 'nftoken='
                document.querySelectorAll('code, pre, div, span, p').forEach(el => {
                    const t = el.innerText || el.textContent || '';
                    if (t.includes('nftoken=')) results.push(t);
                });
                // también buscar en atributos data-*
                document.querySelectorAll('*').forEach(el => {
                    for (const attr of el.attributes || []) {
                        if (attr.value && attr.value.includes('nftoken=')) results.push(attr.value);
                    }
                });
                return results.length ? results[0] : null;
            """)
            if found:
                m = re.search(r"nftoken=([A-Za-z0-9_\-]+)", found)
                if m:
                    return m.group(1), "ok"
        except Exception:
            pass

        # 2. Fallback: HTML crudo
        try:
            html = sb.get_page_source()
            m = re.search(r"nftoken=([A-Za-z0-9_\-]+)", html)
            if m:
                return m.group(1), "ok"
            lower = html.lower()
            if any(k in lower for k in (
                "quota", "limit", "3 links", "daily", "exceeded",
                "limit reached", "try again tomorrow", "out of links",
            )):
                return None, "QUOTA_EXCEEDED"
        except Exception:
            pass

    return None, "NO_TOKEN_FOUND"

def generate_links_sync(region: str, proxy: str | None) -> dict:
    kwargs = {
        "incognito": True,
        "headless": True,
        "locale": random.choice(["en-US", "es-ES", "en-GB"]),
        "chromium_arg": "--no-sandbox,--disable-dev-shm-usage,--disable-gpu",
    }
    if proxy:
        kwargs["proxy"] = proxy

    log.info(f"Generando region={region} proxy={proxy or 'directo'}")

    try:
        sb = sb_cdp.Chrome(**kwargs)
    except Exception as e:
        return {"ok": False, "error": f"CHROME_LAUNCH: {e}", "links": {}}

    try:
        sb.goto(TARGET_URL)
        sb.sleep(2)

        for _ in range(TURNSTILE_WAIT):
            if sb.is_element_present("select") or sb.is_element_present("button"):
                break
            try:
                sb.solve_captcha()
            except Exception:
                pass
            sb.sleep(1)

        if not _select_country(sb, region):
            return {"ok": False, "error": "COUNTRY_SELECT_FAILED", "links": {}}

        sb.sleep(0.5)

        if not _click_generate(sb):
            return {"ok": False, "error": "GENERATE_BUTTON_FAILED", "links": {}}

        token, reason = _extract_token(sb)
        if not token:
            # HTML dump de debug para ver dónde está el token o qué mensaje muestra
            try:
                log.warning("HTML DUMP: " + sb.get_page_source()[:5000])
            except Exception:
                pass
            return {"ok": False, "error": reason, "links": {}}

        return {"ok": True, "error": "", "links": build_links(token)}

    except Exception as e:
        log.exception("Error en generate_links_sync")
        return {"ok": False, "error": f"EXCEPTION: {e}", "links": {}}
    finally:
        try:
            sb.quit()
        except Exception:
            pass

async def generate_with_retry(region: str, max_retries: int = 3) -> dict:
    last_error = "UNKNOWN"
    for attempt in range(1, max_retries + 1):
        proxy = await pick_live_proxy()
        if not proxy:
            return {"ok": False, "error": "NO_LIVE_PROXY", "links": {}}
        log.info(f"Intento {attempt}/{max_retries} region={region} proxy={proxy}")
        result = await asyncio.to_thread(generate_links_sync, region, proxy)
        if result["ok"]:
            return result
        last_error = result["error"]
        mark_proxy_fail(proxy)
        await asyncio.sleep(1)
    return {"ok": False, "error": last_error, "links": {}}

# ---------------------------------------------------------------------------
# WORKER DE FONDO (rellena el caché solo)
# ---------------------------------------------------------------------------

async def cache_worker():
    log.info("Cache worker iniciado")
    while True:
        try:
            count = cache_count()
            if count < CACHE_MIN:
                region = random.choice(VALID_REGIONS)
                log.info(f"Worker: caché={count} < {CACHE_MIN}, generando {region}")
                result = await generate_with_retry(region)
                if result["ok"]:
                    cache_push(region, result["links"])
                else:
                    log.warning(f"Worker falló: {result['error']}")
            await asyncio.sleep(WORKER_COOLDOWN if cache_count() < CACHE_TARGET else WORKER_SLEEP)
        except Exception as e:
            log.exception(f"Worker error: {e}")
            await asyncio.sleep(15)

# ---------------------------------------------------------------------------
# DISCORD
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

@tree.command(name="netflix", description="Entrega los 3 links NFToken de Netflix al instante")
async def netflix(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)

    entry = cache_pop()

    if entry:
        region = entry["region"]
        links = entry["links"]
        source = "caché"
    else:
        region = random.choice(VALID_REGIONS)
        log.info(f"Cache vacío, generando on-demand region={region}")
        result = await generate_with_retry(region)
        if not result["ok"]:
            await interaction.followup.send(f"Sin links disponibles: `{result['error']}`")
            return
        links = result["links"]
        source = "generado ahora"

    embed = discord.Embed(
        title=f"Netflix NFToken — {region}",
        description=f"Links entregados ({source}).",
        color=0xE50914,
    )
    embed.add_field(name="📺 TV", value=f"```{links['TV']}```", inline=False)
    embed.add_field(name="💻 PC", value=f"```{links['PC']}```", inline=False)
    embed.add_field(name="📱 Mobile", value=f"```{links['Mobile']}```", inline=False)
    embed.set_footer(text=f"Entregado: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    await interaction.followup.send(embed=embed)

@bot.event
async def on_ready():
    log.info(f"Bot listo como {bot.user}")
    try:
        await tree.sync()
        log.info("Slash commands sincronizados")
    except Exception as e:
        log.error(f"Error sincronizando: {e}")
    if not getattr(bot, "_worker_started", False):
        bot._worker_started = True
        asyncio.create_task(cache_worker())

# ---------------------------------------------------------------------------
# ARRANQUE: Flask en el hilo principal, Discord en daemon.
# ---------------------------------------------------------------------------

def run_discord():
    if not TOKEN:
        log.error("DISCORD_TOKEN vacío.")
        return
    log.info("Iniciando bot de Discord en hilo secundario...")
    try:
        bot.run(TOKEN)
    except Exception as e:
        log.exception(f"Error en bot.run: {e}")

if __name__ == "__main__":
    discord_thread = threading.Thread(target=run_discord, daemon=True)
    discord_thread.start()
    port = int(os.getenv("PORT", "8080"))
    log.info(f"Servidor web escuchando en 0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, use_reloader=False)
