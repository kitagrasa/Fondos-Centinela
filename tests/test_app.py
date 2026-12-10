"""Tests del orquestador: fusión, validación de puntos, limpieza y avisos."""
from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from unittest import mock

import src.app as app


class MergeUpdatesTests(unittest.TestCase):
    def test_prioridad_gana_la_ultima_fuente(self):
        existente = {"2026-01-01": 1.0}
        resultado = app.merge_updates(
            existente,
            [("2026-01-01", 2.0)],
            [{"date": "2026-01-02", "close": 3.0}],
        )
        self.assertEqual(resultado, {"2026-01-01": 2.0, "2026-01-02": 3.0})

    def test_ignora_fuentes_vacias_y_precios_nulos(self):
        resultado = app.merge_updates(
            {},
            None,
            [],
            [("2026-01-03", None)],
            [("2026-01-04", 4.5)],
        )
        self.assertEqual(resultado, {"2026-01-04": 4.5})

    def test_no_modifica_el_diccionario_original(self):
        existente = {"2026-01-01": 1.0}
        app.merge_updates(existente, [("2026-01-01", 9.0)])
        self.assertEqual(existente, {"2026-01-01": 1.0})

    def test_fecha_maxima(self):
        self.assertEqual(
            app.max_existing_date({"2026-01-01": 1.0, "2026-03-01": 2.0}),
            date(2026, 3, 1),
        )
        self.assertIsNone(app.max_existing_date({}))

    def test_descarta_fecha_futura(self):
        futuro = (date.today() + timedelta(days=5)).isoformat()
        self.assertEqual(app.merge_updates({}, [(futuro, 2.0)]), {})

    def test_descarta_precios_imposibles(self):
        self.assertEqual(
            app.merge_updates(
                {},
                [("2026-01-02", 0), ("2026-01-03", -1.0), ("2026-01-04", 2e6)],
            ),
            {},
        )

    def test_descarta_fecha_mal_formada(self):
        self.assertEqual(app.merge_updates({}, [("basura", 2.0)]), {})

    def test_no_pierde_el_historico_previo(self):
        existente = {"2026-01-01": 1.0}
        self.assertEqual(app.merge_updates(existente, [("2030-01-01", 2.0)]), existente)


class YahooFullRefreshTests(unittest.TestCase):
    """El histórico máximo de Yahoo se pide una vez y se recuerda en los metadatos."""

    URL = "https://finance.yahoo.com/quote/0P0000ABC"

    def test_fondo_nuevo_pide_el_maximo(self):
        self.assertTrue(app.needs_yahoo_full_refresh({}, {}, self.URL))

    def test_sin_marca_pide_el_maximo(self):
        self.assertTrue(
            app.needs_yahoo_full_refresh({"2018-01-02": 1.0}, {}, self.URL)
        )

    def test_con_marca_solo_pide_seis_meses(self):
        meta = {"yahoo_full": True, "yahoourl": self.URL}
        self.assertFalse(
            app.needs_yahoo_full_refresh({"2018-01-02": 1.0}, meta, self.URL)
        )

    def test_url_nueva_vuelve_a_pedir_el_maximo(self):
        meta = {"yahoo_full": True, "yahoourl": self.URL}
        self.assertTrue(
            app.needs_yahoo_full_refresh({"2018-01-02": 1.0}, meta, "otra-url")
        )

    def test_refresco_completo_fuerza_el_maximo(self):
        meta = {"yahoo_full": True, "yahoourl": self.URL}
        self.assertTrue(
            app.needs_yahoo_full_refresh(
                {"2018-01-02": 1.0}, meta, self.URL, force_full=True
            )
        )


class YahooResponseDepthTests(unittest.TestCase):
    """La descarga profunda solo se da por hecha si abarca al menos un año."""

    hoy = date(2026, 12, 10)

    def test_respuesta_de_diez_anios_es_profunda(self):
        self.assertTrue(app.yahoo_response_is_deep([("2016-06-29", 1.0)], self.hoy))

    def test_respuesta_recortada_no_es_profunda(self):
        self.assertFalse(app.yahoo_response_is_deep([("2026-06-10", 1.0)], self.hoy))

    def test_respuesta_vacia_no_es_profunda(self):
        self.assertFalse(app.yahoo_response_is_deep([], self.hoy))

    def test_fecha_ilegible_no_es_profunda(self):
        self.assertFalse(app.yahoo_response_is_deep([("basura", 1.0)], self.hoy))


class StaleFundsTests(unittest.TestCase):
    """El aviso de fondos parados: los que llevan demasiados días sin precio."""

    hoy = date(2026, 12, 10)

    def test_fondo_con_precio_de_ayer_no_avisa(self):
        self.assertEqual(
            app.find_stale_funds(["A"], {"A": date(2026, 12, 9)}, self.hoy, 7), []
        )

    def test_justo_en_el_limite_no_avisa(self):
        self.assertEqual(
            app.find_stale_funds(["A"], {"A": date(2026, 12, 3)}, self.hoy, 7), []
        )

    def test_fondo_parado_avisa(self):
        self.assertEqual(
            app.find_stale_funds(["A"], {"A": date(2026, 11, 1)}, self.hoy, 7),
            [("A", date(2026, 11, 1), 39)],
        )

    def test_fondo_sin_ningun_dato_avisa(self):
        self.assertEqual(
            app.find_stale_funds(["A"], {"A": None}, self.hoy, 7),
            [("A", None, None)],
        )


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.prices = Path(self._tmp.name) / "prices"
        self.prices.mkdir(parents=True)
        parche = mock.patch.object(app, "PRICES_DIR", self.prices)
        parche.start()
        self.addCleanup(parche.stop)

    def _crear(self, cuantos: int) -> list:
        isines = [f"ISIN{i:03d}" for i in range(cuantos)]
        for isin in isines:
            (self.prices / isin).write_text("<table></table>", encoding="utf-8")
        return isines

    def _meta(self, isines) -> dict:
        return {"funds": {isin: {"name": isin} for isin in isines}}

    def test_sin_permiso_no_borra_nada(self):
        isines = self._crear(10)
        meta = self._meta(isines)
        self.assertFalse(app.cleanup_removed_funds(isines[:9], meta))
        self.assertEqual(len(list(self.prices.iterdir())), 10)
        self.assertEqual(len(meta["funds"]), 10)

    def test_con_permiso_borra_solo_los_que_faltan(self):
        isines = self._crear(10)
        meta = self._meta(isines)
        self.assertTrue(app.cleanup_removed_funds(isines[:9], meta, True))
        self.assertEqual(len(list(self.prices.iterdir())), 9)
        self.assertEqual(list(meta["funds"]), isines[:9])

    def test_metadata_huerfana_se_borra_con_permiso(self):
        isines = self._crear(3)
        meta = {"funds": {**self._meta(isines)["funds"], "VIEJO": {"name": "x"}}}
        self.assertTrue(app.cleanup_removed_funds(isines, meta, True))
        self.assertNotIn("VIEJO", meta["funds"])

    def test_metadata_huerfana_sin_permiso_no_se_toca(self):
        isines = self._crear(2)
        meta = {"funds": {**self._meta(isines)["funds"], "VIEJO": {"name": "x"}}}
        self.assertFalse(app.cleanup_removed_funds(isines, meta))
        self.assertIn("VIEJO", meta["funds"])

    def test_sin_cambios_devuelve_false(self):
        isines = self._crear(4)
        self.assertFalse(app.cleanup_removed_funds(isines, self._meta(isines), True))

    def test_sin_historicos_no_borra_ni_falla(self):
        self.assertFalse(app.cleanup_removed_funds(["ISIN000"], {"funds": {}}, True))


if __name__ == "__main__":
    unittest.main()
