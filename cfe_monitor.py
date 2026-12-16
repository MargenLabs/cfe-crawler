import os
import json
import time
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

CFE_URL = "https://msc.cfe.mx/Aplicaciones/NCFE/Concursos/"
ESTADO_OBJETIVO = "Baja California"
STATE_FILE = "cfe_state.json"
WORK_START = 9
WORK_END = 20
MAX_PAGES = int(os.getenv("MAX_PAGES", "5"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def now_tijuana():
    return datetime.now(ZoneInfo("America/Tijuana"))


def current_year():
    return now_tijuana().year


def within_business_hours():
    return WORK_START <= now_tijuana().hour <= WORK_END


def send_telegram_rate_limited(text, bot_token, chat_id):
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    while True:
        r = requests.post(url, data=data, timeout=30)
        if r.ok:
            time.sleep(1.2)
            return True
        if r.status_code == 429:
            try:
                retry_after = int(r.json().get("parameters", {}).get("retry_after", 5))
            except Exception:
                retry_after = 5
            time.sleep(retry_after + 1)
            continue
        print(f"[ERROR] Telegram {r.status_code}: {r.text}")
        return False


def send_telegram(msg):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[WARN] Telegram no configurado; mensaje no enviado.")
        return
    if send_telegram_rate_limited(msg, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID):
        print("[OK] Mensaje enviado a Telegram")
    else:
        print("[ERROR] Falló el envío a Telegram")


def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(data):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def norm(text):
    return ((text or "").lower().replace("\n", " ").strip()
            .replace("ñ", "n").replace("á", "a").replace("é", "e")
            .replace("í", "i").replace("ó", "o").replace("ú", "u"))


def publication_year(data):
    fecha = (data.get("fecha_publicacion") or "").strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(fecha, fmt).year
        except ValueError:
            pass
    numero = (data.get("numero") or "").strip()
    try:
        suffix = numero.rsplit("-", 1)[-1]
        if len(suffix) == 4 and suffix.isdigit():
            return int(suffix)
    except Exception:
        pass
    return None


def is_current_year_procedure(data):
    return publication_year(data) == current_year()


async def dump_page_diagnostics(page):
    print(f"[DIAG] URL final: {page.url}")
    print(f"[DIAG] Título: {await page.title()}")
    print(f"[DIAG] Frames: {len(page.frames)}")
    for idx, frame in enumerate(page.frames):
        try:
            print(f"[DIAG] Frame {idx}: {frame.url}")
            print(f"[DIAG] Frame {idx} selects={await frame.locator('select').count()} buttons={await frame.locator('button').count()} inputs={await frame.locator('input').count()}")
            body = norm((await frame.locator('body').inner_text())[:4000])
            print(f"[DIAG] Frame {idx} body: {body[:2000]}")
            controls = await frame.locator("select, input, button, [role='combobox'], [role='listbox']").evaluate_all("els => els.slice(0,80).map(e => ({tag:e.tagName, id:e.id, name:e.getAttribute('name'), type:e.getAttribute('type'), role:e.getAttribute('role'), aria:e.getAttribute('aria-label'), placeholder:e.getAttribute('placeholder'), text:(e.tagName==='INPUT'?'':(e.innerText||'')).slice(0,120)}))")
            print(f"[DIAG] Frame {idx} controls: {json.dumps(controls, ensure_ascii=False)}")
        except Exception as exc:
            print(f"[DIAG] Error inspeccionando frame {idx}: {exc}")


async def find_results_table(page):
    for frame in page.frames:
        tables = frame.locator("table, [role='table']")
        for i in range(await tables.count()):
            table = tables.nth(i)
            try:
                text = norm(await table.inner_text(timeout=2000))
            except Exception:
                continue
            if "numero de procedimiento" in text and "fecha publicacion" in text:
                return table
    return None


async def wait_for_results_table(page, timeout_ms=30000):
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        table = await find_results_table(page)
        if table is not None and await table.locator("tr").count() >= 2:
            return table
        await page.wait_for_timeout(500)
    return None


async def select_baja_california(page):
    for frame in page.frames:
        selects = frame.locator("select")
        for i in range(await selects.count()):
            sel = selects.nth(i)
            try:
                options = " ".join(await sel.locator("option").all_inner_texts())
            except Exception:
                continue
            if "baja california" in norm(options):
                await sel.select_option(label=ESTADO_OBJETIVO)
                print(f"[INFO] Entidad seleccionada por <select>: {ESTADO_OBJETIVO}")
                return

    for frame in page.frames:
        combos = frame.locator("[role='combobox'], input[aria-haspopup='listbox'], input[autocomplete]")
        for i in range(await combos.count()):
            combo = combos.nth(i)
            try:
                meta = norm(" ".join(filter(None, [
                    await combo.get_attribute("aria-label"),
                    await combo.get_attribute("placeholder"),
                    await combo.get_attribute("name"),
                    await combo.get_attribute("id"),
                ])))
            except Exception:
                meta = ""
            if meta and not any(k in meta for k in ["entidad", "estado", "federativa"]):
                continue
            try:
                await combo.click()
                await frame.wait_for_timeout(300)
                option = frame.get_by_text(ESTADO_OBJETIVO, exact=True)
                if await option.count():
                    await option.last.click()
                    print(f"[INFO] Entidad seleccionada por combobox: {ESTADO_OBJETIVO}")
                    return
            except Exception:
                continue

    for frame in page.frames:
        try:
            labels = frame.get_by_text("Entidad", exact=False)
            if await labels.count():
                await labels.first.click()
                await frame.wait_for_timeout(300)
                option = frame.get_by_text(ESTADO_OBJETIVO, exact=True)
                if await option.count():
                    await option.last.click()
                    print(f"[INFO] Entidad seleccionada por texto: {ESTADO_OBJETIVO}")
                    return
        except Exception:
            pass

    await dump_page_diagnostics(page)
    raise RuntimeError("No se encontró el control actual de Entidad Federativa con Baja California")


class CFEOverlayError(RuntimeError):
    """Un aviso o capa modal de CFE impide continuar con seguridad."""


OVERLAY_SELECTOR = ".sweet-overlay:visible, .swal2-container:visible"
DIALOG_SELECTOR = ".sweet-alert:visible, .swal2-popup:visible"


async def wait_for_cfe_overlay(page, timeout_ms=45000):
    """Espera capas transitorias y cierra únicamente avisos informativos simples."""
    deadline = time.monotonic() + timeout_ms / 1000
    last_notice = ""
    warned = False
    dismissed = set()

    while True:
        blocked = False
        for frame in page.frames:
            overlays = frame.locator(OVERLAY_SELECTOR)
            dialogs = frame.locator(DIALOG_SELECTOR)
            if not (await overlays.count() or await dialogs.count()):
                continue
            blocked = True
            if not warned:
                print("[WARN] CFE presenta una capa SweetAlert; esperando que se libere.")
                warned = True
            if not await dialogs.count():
                continue
            dialog = dialogs.first
            try:
                notice = " ".join(await dialog.locator(
                    "h2, p, .swal2-title, .swal2-html-container, .swal2-content"
                ).all_inner_texts()).split()
                notice = " ".join(notice)
                if not notice:
                    notice = " ".join((await dialog.inner_text(timeout=1000)).split())
                notice_full = norm(notice)
                title = norm(await dialog.locator("h2, .swal2-title").first.inner_text(timeout=1000)) if await dialog.locator("h2, .swal2-title").count() else ""
                # Aviso observado en CFE: mantenimiento solo de firma electrónica,
                # no de búsqueda pública. Se reconoce por título y alcance específicos.
                signing_notice = (
                    title.strip("¡! ") == "aviso de mantenimiento programado"
                    and "servicios de firma electronica" in notice_full
                    and "no sera posible cargar ofertas" in notice_full
                    and "procesos que involucren firma electronica" in notice_full
                )
                notice = notice[:500]
                if notice and notice != last_notice:
                    print(f"[DIAG] Aviso SweetAlert de CFE: {notice}")
                    last_notice = notice
                # No aceptar confirmaciones, errores, captcha ni condiciones de acceso.
                info = await dialog.locator(
                    ".sa-icon.sa-info:visible, .sa-icon.sa-success:visible, "
                    ".swal2-icon.swal2-info:visible, .swal2-icon.swal2-success:visible"
                ).count()
                buttons = dialog.locator("button:visible")
                button = buttons.first
                if ((info or signing_notice) and notice and notice not in dismissed
                        and await buttons.count() == 1
                        and not await dialog.locator("input:visible, select:visible, textarea:visible, a:visible").count()
                        and (signing_notice or not any(term in notice_full for term in (
                            "captcha", "verific", "condicion", "terminos", "acepta",
                            "autoriz", "acceso", "confirm", "error", "mantenimiento",
                            "no disponible", "intente", "sesion", "bloque", "restric"
                        )))
                        and norm(await button.inner_text(timeout=1000)) in (
                            "ok", "aceptar", "cerrar", "entendido", "de acuerdo"
                        )):
                    await button.click(timeout=2000)
                    dismissed.add(notice)
                    print("[INFO] Aviso informativo de CFE cerrado por su botón.")
            except PlaywrightTimeoutError:
                # El aviso puede desaparecer entre la inspección y el clic.
                pass

        if not blocked:
            if warned:
                print("[INFO] Capa SweetAlert liberada.")
            return
        if time.monotonic() >= deadline:
            raise CFEOverlayError(
                f"CFE mantiene una capa SweetAlert después de {timeout_ms / 1000:g} s. "
                f"Aviso: {last_notice or 'sin texto visible'}"
            )
        await page.wait_for_timeout(250)


async def click_search_button(page, button):
    await wait_for_cfe_overlay(page)
    try:
        await button.click()
    except PlaywrightTimeoutError as exc:
        # La capa puede aparecer después de comprobar su visibilidad.
        if not any(token in str(exc).lower() for token in ("sweet-overlay", "sweet-alert", "swal2-")):
            raise
        await wait_for_cfe_overlay(page)
        try:
            await button.click()
        except PlaywrightTimeoutError as retry_exc:
            if any(token in str(retry_exc).lower() for token in ("sweet-overlay", "sweet-alert", "swal2-")):
                raise CFEOverlayError("SweetAlert volvió a interceptar el botón Buscar") from retry_exc
            raise


async def click_search(page):
    await wait_for_cfe_overlay(page)
    # Priorizar el identificador observado en CFE y no un botón de un diálogo.
    for frame in page.frames:
        btn = frame.locator("button#buscar:visible")
        if await btn.count():
            await click_search_button(page, btn.first)
            print("[INFO] Botón de búsqueda: #buscar")
            return
    for frame in page.frames:
        for text in ["Buscar", "Consultar", "Filtrar", "Aceptar"]:
            btn = frame.get_by_role("button", name=text, exact=False)
            if await btn.count():
                await click_search_button(page, btn.first)
                print(f"[INFO] Botón de búsqueda: {text}")
                return
        submit = frame.locator("input[type='submit'], button[type='submit']")
        if await submit.count():
            await click_search_button(page, submit.first)
            print("[INFO] Botón de búsqueda: submit")
            return
    raise RuntimeError("No se encontró el botón Buscar/Consultar")


async def parse_table(table, results):
    rows = table.locator("tr")
    row_count = await rows.count()
    header_idx = None
    headers = []
    for j in range(min(row_count, 8)):
        cells = rows.nth(j).locator("th,td")
        texts = [norm(await cells.nth(k).inner_text()) for k in range(await cells.count())]
        if any("numero de procedimiento" in h for h in texts):
            header_idx = j
            headers = texts
            break
    if header_idx is None:
        raise RuntimeError("Se encontró una tabla, pero no el encabezado Número de Procedimiento")

    def find_idx(*opts):
        for idx, header in enumerate(headers):
            if any(norm(opt) in header for opt in opts):
                return idx
        return None

    idx_numero = find_idx("numero de procedimiento")
    idx_desc = find_idx("descripcion")
    idx_fecha = find_idx("fecha publicacion")
    idx_estado = find_idx("estado")
    idx_adj = find_idx("adjudicado a")
    idx_monto = find_idx("monto adjudicado en pesos", "monto adjudicado", "monto")

    async def cell_text(cells, idx):
        if idx is None or idx >= await cells.count():
            return ""
        return (await cells.nth(idx).inner_text()).strip()

    found = 0
    for r in range(header_idx + 1, row_count):
        cells = rows.nth(r).locator("td")
        if not await cells.count():
            continue
        numero = await cell_text(cells, idx_numero)
        if not numero:
            continue
        results[numero] = {
            "numero": numero,
            "descripcion": (await cell_text(cells, idx_desc)).replace("\n", " ").strip(),
            "fecha_publicacion": await cell_text(cells, idx_fecha),
            "estado": await cell_text(cells, idx_estado),
            "adjudicado_a": await cell_text(cells, idx_adj),
            "monto_adjudicado": await cell_text(cells, idx_monto),
            "ultima_lectura": now_tijuana().isoformat(),
        }
        found += 1
    return found


async def go_next_page(page, current_table):
    for frame in page.frames:
        candidates = frame.locator("a, button")
        for i in range(await candidates.count()):
            el = candidates.nth(i)
            try:
                text = norm((await el.inner_text()) + " " + (await el.get_attribute("aria-label") or "") + " " + (await el.get_attribute("title") or ""))
            except Exception:
                continue
            if not any(token in text for token in ["siguiente", "next"]):
                continue
            try:
                if await el.is_disabled():
                    continue
            except Exception:
                pass
            cls = norm(await el.get_attribute("class") or "")
            if "disabled" in cls:
                continue
            await el.click()
            await page.wait_for_timeout(1200)
            return True
    return False


async def scrape_listings_once():
    results = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1440, "height": 1200}, locale="es-MX")
        page = await context.new_page()
        page.set_default_timeout(15000)

        response = await page.goto(CFE_URL, wait_until="domcontentloaded", timeout=45000)
        if response and response.status >= 400:
            raise RuntimeError(f"CFE respondió HTTP {response.status}")
        try:
            await page.wait_for_load_state("networkidle", timeout=20000)
        except PlaywrightTimeoutError:
            print("[WARN] networkidle no se alcanzó; continúo con DOM cargado")

        try:
            await wait_for_cfe_overlay(page)
            await select_baja_california(page)
            await click_search(page)
        except CFEOverlayError:
            try:
                await dump_page_diagnostics(page)
            except Exception as exc:
                print(f"[DIAG] No se pudo completar el diagnóstico: {exc}")
            raise

        table = await wait_for_results_table(page, 30000)
        if table is None:
            await dump_page_diagnostics(page)
            raise RuntimeError("CFE no mostró la tabla de resultados después de seleccionar Baja California")

        for page_idx in range(MAX_PAGES):
            found = await parse_table(table, results)
            print(f"[INFO] Página {page_idx + 1}: {found} procedimientos; acumulados: {len(results)}")
            if page_idx >= MAX_PAGES - 1 or not await go_next_page(page, table):
                break
            table = await wait_for_results_table(page, 15000)
            if table is None:
                raise RuntimeError(f"La tabla desapareció al paginar a página {page_idx + 2}")

        await context.close()
        await browser.close()

    if not results:
        raise RuntimeError("El scraping terminó con 0 procedimientos; se aborta para no registrar un falso éxito")
    current_year_count = sum(1 for data in results.values() if is_current_year_procedure(data))
    print(f"[INFO] Scraping válido: {len(results)} procedimientos totales; {current_year_count} corresponden a {current_year()}.")
    return results


async def scrape_listings():
    # Cada intento crea un navegador/contexto nuevo. No se modifica el estado
    # ni se envían alertas hasta que la lectura completa termina correctamente.
    for attempt in range(1, 3):
        try:
            return await scrape_listings_once()
        except CFEOverlayError as exc:
            if attempt == 2:
                raise
            print(f"[WARN] Intento {attempt}/2 bloqueado: {exc}. Reintentando con contexto nuevo.")
            await asyncio.sleep(3)


def compare_and_alert(old, new):
    updated = dict(old)
    ignored_old = 0
    for num, data in new.items():
        if num not in old:
            if not is_current_year_procedure(data):
                ignored_old += 1
                updated[num] = data
                continue
            msg = f"🚨 Nueva Licitación\n{data['descripcion']}\n{data['numero']}\n{data['fecha_publicacion'] or 'Fecha no disponible'}"
            print("[NEW]", msg)
            send_telegram(msg)
            updated[num] = data

    campos = ["descripcion", "fecha_publicacion", "estado", "adjudicado_a", "monto_adjudicado"]
    for num, data in new.items():
        if num not in old:
            continue
        if not is_current_year_procedure(data):
            updated[num] = data
            continue
        prev = old[num]
        diffs = []
        for c in campos:
            pv = (prev.get(c, "") or "").strip()
            nv = (data.get(c, "") or "").strip()
            if pv != nv:
                diffs.append(f"{c}: '{pv[:180]}' → '{nv[:180]}'")
        if diffs:
            msg = f"⚠️ Actualización\n{data['descripcion']}\n{data['numero']}\nCambios:\n- " + "\n- ".join(diffs)
            print("[CHG]", msg)
            send_telegram(msg)
            updated[num] = data

    if ignored_old:
        print(f"[INFO] {ignored_old} procedimientos anteriores a {current_year()} se incorporaron al estado sin enviar Telegram.")
    return updated


async def main():
    if not within_business_hours():
        print("[INFO] Fuera de horario laboral de 09:00–20:00 (America/Tijuana). Saliendo.")
        return
    old_state = load_state()
    new_state = await scrape_listings()
    updated = compare_and_alert(old_state, new_state)
    save_state(updated)
    print(f"[OK] Finalizado. Leídos ahora: {len(new_state)}; total registrados: {len(updated)}")


if __name__ == "__main__":
    asyncio.run(main())
