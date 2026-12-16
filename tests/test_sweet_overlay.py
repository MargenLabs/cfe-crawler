import os
import unittest
from unittest.mock import AsyncMock, patch

from playwright.async_api import async_playwright
import cfe_monitor as monitor


HTML = """
<style>
.sweet-overlay, .swal2-container {position:fixed; inset:0; background:#0008; z-index:10}
.sweet-alert, .swal2-popup {position:fixed; top:20px; left:100px; z-index:11; background:white}
.sa-icon, .swal2-icon {width:10px; height:10px}
</style>
<button id="buscar" onclick="window.searches++">Buscar</button>
<script>window.searches=0; window.dismissals=0;</script>
"""


class OverlayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        executable = os.getenv("CFE_TEST_CHROMIUM")
        self.browser = await self.playwright.chromium.launch(
            **({"executable_path": executable} if executable else {})
        )
        self.page = await self.browser.new_page()
        self.page.set_default_timeout(1500)
        await self.page.set_content(HTML)

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def test_normal_search(self):
        await monitor.click_search(self.page)
        self.assertEqual(await self.page.evaluate("searches"), 1)

    async def test_transient_overlay(self):
        await self.page.evaluate("""() => {
            const overlay = document.createElement('div');
            overlay.className = 'sweet-overlay'; document.body.append(overlay);
            setTimeout(() => overlay.remove(), 350);
        }""")
        await monitor.click_search(self.page)
        self.assertEqual(await self.page.evaluate("searches"), 1)

    async def add_dialog(self, icon, message, modern=False):
        await self.page.evaluate("""({icon, message, modern}) => {
            const overlay = document.createElement('div');
            overlay.className = modern ? 'swal2-container' : 'sweet-overlay';
            const dialog = document.createElement('div');
            dialog.className = modern ? 'swal2-popup' : 'sweet-alert';
            dialog.innerHTML = '<div class="' + icon + '"></div><h2>' +
                message + '</h2><button>Aceptar</button>';
            dialog.querySelector('button').onclick = () => {
                window.dismissals++; dialog.remove(); overlay.remove();
            };
            document.body.append(overlay, dialog);
        }""", {"icon": icon, "message": message, "modern": modern})

    async def test_informational_sweetalert(self):
        await self.add_dialog("sa-icon sa-info", "Bienvenido al portal")
        await monitor.click_search(self.page)
        self.assertEqual(await self.page.evaluate("[dismissals, searches]"), [1, 1])

    async def test_informational_sweetalert2(self):
        await self.add_dialog("swal2-icon swal2-info", "Bienvenido al portal", True)
        await monitor.click_search(self.page)
        self.assertEqual(await self.page.evaluate("[dismissals, searches]"), [1, 1])

    async def test_known_signing_maintenance_dismissed(self):
        await self.page.evaluate("""() => {
            const overlay = document.createElement('div');
            overlay.className = 'sweet-overlay';
            const dialog = document.createElement('div');
            dialog.className = 'sweet-alert';
            dialog.innerHTML = '<h2>¡Aviso de mantenimiento programado!</h2>' +
                '<p>Se realizará una ventana de mantenimiento en los servicios de firma electrónica. Durante este periodo no será posible cargar ofertas ni realizar otros procesos que involucren firma electrónica.</p>' +
                '<input style="display:none"><button style="display:none">Cancel</button><button>Aceptar</button>';
            dialog.querySelector('button:last-child').onclick = () => {
                window.dismissals++; dialog.remove(); overlay.remove();
            };
            document.body.append(overlay, dialog);
        }""")
        await monitor.click_search(self.page)
        self.assertEqual(await self.page.evaluate("[dismissals, searches]"), [1, 1])

    async def test_search_maintenance_not_dismissed(self):
        await self.add_dialog("sa-icon sa-info", "Aviso de mantenimiento: consulta pública no disponible")
        with self.assertRaises(monitor.CFEOverlayError):
            await monitor.wait_for_cfe_overlay(self.page, timeout_ms=350)
        self.assertEqual(await self.page.evaluate("[dismissals, searches]"), [0, 0])

    async def test_error_not_dismissed(self):
        await self.add_dialog("sa-icon sa-error", "Servicio no disponible")
        with self.assertRaisesRegex(monitor.CFEOverlayError, "Servicio no disponible"):
            await monitor.wait_for_cfe_overlay(self.page, timeout_ms=350)
        self.assertEqual(await self.page.evaluate("[dismissals, searches]"), [0, 0])

    async def test_access_notice_not_dismissed(self):
        await self.add_dialog("sa-icon sa-info", "Confirme las condiciones de acceso")
        with self.assertRaises(monitor.CFEOverlayError):
            await monitor.wait_for_cfe_overlay(self.page, timeout_ms=350)
        self.assertEqual(await self.page.evaluate("[dismissals, searches]"), [0, 0])

    async def test_persistent_overlay(self):
        await self.page.evaluate("""() => {
            const el = document.createElement('div');
            el.className = 'sweet-overlay'; document.body.append(el);
        }""")
        with self.assertRaisesRegex(monitor.CFEOverlayError, "sin texto visible"):
            await monitor.wait_for_cfe_overlay(self.page, timeout_ms=350)
        self.assertEqual(await self.page.evaluate("searches"), 0)


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_retry(self):
        expected = {"fixture": {}}
        with patch.object(monitor, "scrape_listings_once", new=AsyncMock(
            side_effect=[monitor.CFEOverlayError("bloqueo"), expected]
        )) as scrape, patch.object(monitor.asyncio, "sleep", new=AsyncMock()):
            self.assertEqual(await monitor.scrape_listings(), expected)
            self.assertEqual(scrape.await_count, 2)

    async def test_persistent_failure_never_updates_state_or_sends_alerts(self):
        with patch.object(monitor, "within_business_hours", return_value=True), \
             patch.object(monitor, "load_state", return_value={"previous": {}}), \
             patch.object(monitor, "save_state") as save, \
             patch.object(monitor, "send_telegram") as send, \
             patch.object(monitor, "scrape_listings_once", new=AsyncMock(
                 side_effect=monitor.CFEOverlayError("persistent")
             )) as scrape, patch.object(monitor.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(monitor.CFEOverlayError):
                await monitor.main()
            self.assertEqual(scrape.await_count, 2)
            save.assert_not_called()
            send.assert_not_called()

    async def test_existing_alert_rules(self):
        year = monitor.current_year()
        def data(num, year, desc):
            return dict(numero=num, descripcion=desc, fecha_publicacion=f"01/01/{year}",
                        estado="", adjudicado_a="", monto_adjudicado="")
        old = {"known": data("known", year, "unchanged"), "missing": data("missing", year, "stored")}
        new = {"known": old["known"], "new": data("new", year, "new"),
               "historical": data("historical", year-1, "old")}
        with patch.object(monitor, "send_telegram") as send:
            updated = monitor.compare_and_alert(old, new)
            self.assertEqual(send.call_count, 1)
            self.assertIn("Nueva Licitación", send.call_args.args[0])
            self.assertIn("missing", updated)
            self.assertIn("historical", updated)
            send.reset_mock()
            monitor.compare_and_alert(updated, new)
            send.assert_not_called()
            changed = dict(new, known=data("known", year, "changed"))
            monitor.compare_and_alert(updated, changed)
            self.assertEqual(send.call_count, 1)
            self.assertIn("Actualización", send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
