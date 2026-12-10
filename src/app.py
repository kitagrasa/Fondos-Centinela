"""
Orquestador principal: descarga precios de múltiples fuentes y fusiona
según prioridad.
Jerarquía (de menor a mayor prioridad):
  Generic1 → Generic2 → Ariva → Fundsquare → FT → Yahoo → Cobas
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from .config import load_funds_csv
from .http_client import build_session
from .portfolio import read_prices, write_prices_if_changed
from .utils import setup_logging, json_dumps_canonical
from .scrapers.ft_scraper import scrape_ft_prices
from .scrapers.fundsquare_scraper import scrape_fundsquare_prices
from .scrapers.ariva_scraper import scrape_ariva_prices
from .scrapers.yahoo_finance_scraper import scrape_yahoo_finance_prices
from .scrapers.cobas_scraper import scrape_cobas_prices
from .scrapers.generic_scraper import scrape_generic_prices

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
PRICES_DIR = DATA_DIR / "prices"
META_FILE = DATA_DIR / "fundsmetadata.json"

# Validación de puntos: fuera de este rango no entra nada en el histórico.
MAX_PRICE = 1_000_000.0
MAX_FUTURE_DAYS = 1

# Presupuesto por fondo (segundos): al agotarse se omiten las fuentes que queden,
# para que una web lenta no arrastre toda la ejecución.
DEFAULT_FUND_TIME_BUDGET = 60

# Un fondo sin precios nuevos en más de estos días se considera averiado: la
# ejecución termina con error (el workflow avisa) para que no falle en silencio.
DEFAULT_STALE_DAYS = 7

# Yahoo: la descarga profunda (`range=10y`) se recuerda en los metadatos, pero solo
# si lo devuelto abarca al menos esta antigüedad. Si la respuesta llega recortada
# (p. ej. solo 6 meses), no se marca y se reintenta en la siguiente pasada.
YAHOO_FULL_MIN_DAYS = 365

log = logging.getLogger("app")


def load_metadata() -> Dict:
    """Carga fundsmetadata.json. Si no existe o está corrupto, retorna estructura vacía."""
    if not META_FILE.exists():
        return {"funds": {}}
    try:
        data = json.loads(META_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"funds": {}}
        if "funds" not in data or not isinstance(data["funds"], dict):
            data["funds"] = {}
        return data
    except Exception as e:
        log.warning("Error leyendo metadatos: %s", e)
        return {"funds": {}}


def save_metadata_if_changed(meta: Dict) -> bool:
    """Guarda metadatos solo si ha habido cambios."""
    META_FILE.parent.mkdir(parents=True, exist_ok=True)
    new_text = json_dumps_canonical(meta)
    old_text = META_FILE.read_text(encoding="utf-8") if META_FILE.exists() else None
    if old_text == new_text:
        return False
    META_FILE.write_text(new_text, encoding="utf-8")
    return True


def cleanup_removed_funds(active_isins: List[str], meta: Dict, allow_delete: bool = False) -> bool:
    """
    Borra las tablas HTML y los metadatos de ISINs que ya no están en el CSV.

    Un borrado no tiene vuelta atrás y el archivo publicado lo consume Portfolio
    Performance, así que solo se borra con `allow_delete` (ALLOW_MASS_DELETE=1).
    Sin la variable se avisa de los fondos huérfanos y se deja todo como está:
    los precios del resto de fondos se actualizan igual.
    """
    active_set = set(active_isins)
    PRICES_DIR.mkdir(parents=True, exist_ok=True)

    existing = sorted(
        p.name.strip()
        for p in PRICES_DIR.iterdir()
        if p.is_file() and p.name.strip() and not p.name.startswith(".")
    )
    funds_meta = meta.get("funds", {})
    huerfanos = sorted(
        (set(existing) - active_set) | (set(funds_meta) - active_set)
    )

    if not huerfanos:
        return False

    if not allow_delete:
        log.warning(
            "%d fondos de data/ ya no están en el CSV (%s) y no se borra nada. "
            "Si la reducción es intencionada, define ALLOW_MASS_DELETE=1.",
            len(huerfanos),
            ", ".join(huerfanos[:10]) + ("…" if len(huerfanos) > 10 else ""),
        )
        return False

    changed = False
    for isin in huerfanos:
        ruta = PRICES_DIR / isin
        if ruta.is_file():
            log.info("Eliminando histórico de fondo eliminado: %s", isin)
            try:
                ruta.unlink()
                changed = True
            except Exception as e:
                log.error("No se pudo borrar el histórico de %s: %s", isin, e)
        if isin in funds_meta:
            log.info("Eliminando metadata de fondo eliminado: %s", isin)
            funds_meta.pop(isin, None)
            changed = True

    meta["funds"] = funds_meta
    return changed


def _valid_series_point(date_str, price, max_date: date) -> bool:
    """
    True si el punto puede entrar en el histórico: fecha ISO que existe y no está
    en el futuro (+1 día de margen por husos), y precio positivo y razonable.
    """
    try:
        d = datetime.strptime(str(date_str), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    if d > max_date:
        return False
    try:
        p = float(price)
    except (TypeError, ValueError):
        return False
    return 0 < p < MAX_PRICE


def merge_updates(
    existing: Dict[str, float], *sources, today: Optional[date] = None
) -> Dict[str, float]:
    """
    Fusiona el histórico existente con los datos de nuevas fuentes.
    El último en la lista tiene máxima prioridad.
    Jerarquía: Generic1 → Generic2 → Ariva → Fundsquare → FT → Yahoo → Cobas

    Los puntos con fecha futura o precio imposible se descartan (no se inventan
    ni se corrigen): un error de parseo no debe contaminar el histórico.
    """
    max_date = (today or date.today()) + timedelta(days=MAX_FUTURE_DAYS)
    result = dict(existing)
    for source in sources:
        if not source:
            continue
        for item in source:
            if isinstance(item, dict):
                date_str = item.get("date")
                price = item.get("close")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                date_str, price = item
            else:
                continue
            if not date_str or price is None:
                continue
            if _valid_series_point(date_str, price, max_date):
                result[date_str] = float(price)
            else:
                log.warning("Punto descartado por fecha o precio no válidos: %s=%r", date_str, price)
    return result


def max_existing_date(existing: Dict[str, float]):
    """Retorna la fecha más reciente del histórico actual, None si vacío."""
    if not existing:
        return None
    try:
        return max(datetime.strptime(d, "%Y-%m-%d").date() for d in existing.keys())
    except Exception:
        return None


def needs_yahoo_full_refresh(
    existing: Dict[str, float],
    fund_meta: Dict,
    yahoo_url: str,
    force_full: bool = False,
) -> bool:
    """
    True si hay que pedir a Yahoo su histórico máximo (`range=10y`).

    Yahoo no dice hasta dónde llega: solo se sabe pidiéndolo a fondo una vez. Se
    hace en la primera pasada del fondo (sin histórico), si cambia su URL o con
    `FULL_REFRESH=1`. Después, la marca `yahoo_full` de los metadatos indica que
    esa descarga ya se hizo (Yahoo no dará nada más antiguo) y basta con 6 meses.
    """
    if force_full or not existing:
        return True
    if not fund_meta.get("yahoo_full"):
        return True
    previous_url = fund_meta.get("yahoourl")
    return bool(previous_url) and previous_url != yahoo_url


def yahoo_response_is_deep(
    yf_prices: List, today: date, min_days: int = YAHOO_FULL_MIN_DAYS
) -> bool:
    """
    True si lo que devolvió Yahoo abarca al menos `min_days`. Evita dar por hecha
    la descarga profunda cuando la respuesta viene recortada.
    """
    if not yf_prices:
        return False
    try:
        oldest = datetime.strptime(yf_prices[0][0], "%Y-%m-%d").date()
    except (TypeError, ValueError, IndexError):
        return False
    return (today - oldest).days >= min_days


def _hay_tiempo(deadline: float) -> bool:
    """True si aún queda presupuesto de tiempo para consultar otra fuente."""
    return time.monotonic() < deadline


def _env_int(name: str, default: int) -> int:
    """Lee un entero del entorno; si no es válido, usa el valor por defecto."""
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        log.warning("%s no es un número válido; se usa %s", name, default)
        return default


def find_stale_funds(
    isins: List[str],
    last_dates: Dict[str, Optional[date]],
    today: date,
    stale_days: int,
) -> List[tuple]:
    """
    Fondos sin precios recientes: [(isin, última_fecha_o_None, días_o_None)].
    Un fondo sin ningún dato también cuenta: es el caso de un scraper roto.
    """
    stale = []
    for isin in isins:
        ultima = last_dates.get(isin)
        dias = None if ultima is None else (today - ultima).days
        if dias is None or dias > stale_days:
            stale.append((isin, ultima, dias))
    return stale


def main() -> int:
    setup_logging()
    log.info("Inicio de actualización de precios")

    funds_csv_url = os.environ.get("FUNDS_CSV_URL", "").strip()
    if not funds_csv_url.startswith(("http://", "https://")):
        log.error("CRÍTICO: La variable FUNDS_CSV_URL no es una URL válida. Abortando.")
        return 1

    funds = load_funds_csv(funds_csv_url)
    if not funds:
        log.error("CRÍTICO: No se cargaron fondos desde el CSV.")
        return 1

    session = build_session()
    meta = load_metadata()
    any_changed = False

    allow_delete = os.getenv("ALLOW_MASS_DELETE", "0").strip() == "1"
    if cleanup_removed_funds([f.isin for f in funds], meta, allow_delete):
        any_changed = True

    full_refresh = os.getenv("FULL_REFRESH", "0").strip() == "1"
    lookback_days = _env_int("LOOKBACK_DAYS", 14)
    fund_budget = _env_int("FUND_TIME_BUDGET", DEFAULT_FUND_TIME_BUDGET)
    stale_days = _env_int("STALE_DAYS", DEFAULT_STALE_DAYS)
    today = date.today()
    last_dates: Dict[str, Optional[date]] = {}

    for fund in funds:
        isin = fund.isin
        ariva_url = fund.arivaurl or None
        yahoo_url = fund.yahoourl or None
        cobas_url = fund.cobasurl or None

        # Datos de las dos fuentes genéricas
        gen1_url = fund.gen_url1 or None
        gen1_selector = fund.gen_selector1 or None
        gen1_fecha = fund.gen_fecha1 or None
        gen2_url = fund.gen_url2 or None
        gen2_selector = fund.gen_selector2 or None
        gen2_fecha = fund.gen_fecha2 or None

        log.info(
            "Procesando %s | FT=%s | FS=%s | ARIVA=%s | COBAS=%s | YAHOO=%s | GEN1=%s | GEN2=%s",
            isin,
            fund.fturl or "—",
            fund.fundsquareurl or "—",
            ariva_url or "—",
            cobas_url or "—",
            yahoo_url or "—",
            gen1_url or "—",
            gen2_url or "—",
        )

        existing_path = PRICES_DIR / isin
        existing = read_prices(existing_path)
        last_date = max_existing_date(existing)
        f_meta = meta.setdefault("funds", {}).setdefault(isin, {})
        deadline = time.monotonic() + fund_budget

        do_full = full_refresh or not existing
        start_date = (
            max(date(2000, 1, 1), last_date - timedelta(days=lookback_days))
            if not do_full and last_date
            else None
        )

        # Fuentes de mayor a menor prioridad: si el presupuesto del fondo se agota
        # (web colgada), se omiten las que quedan en vez de arrastrar la ejecución.
        # 1. Cobas AM (máxima prioridad)
        cobas_prices = (
            scrape_cobas_prices(session, cobas_url)
            if cobas_url and _hay_tiempo(deadline)
            else []
        )

        # 2. Yahoo Finance — histórico máximo (10 años) la primera vez; después
        #    6 meses, porque entonces ya se pidió a fondo y Yahoo no da más.
        yf_prices, yf_meta = [], {}
        if yahoo_url and _hay_tiempo(deadline):
            yf_full = needs_yahoo_full_refresh(existing, f_meta, yahoo_url, full_refresh)
            log.debug("%s: Yahoo range=%s", isin, "10y" if yf_full else "6mo")
            yf_prices, yf_meta = scrape_yahoo_finance_prices(
                session,
                yahoo_url,
                startdate=None,
                enddate=today,
                full_refresh=yf_full,
            )
            if (
                yf_full
                and not f_meta.get("yahoo_full")
                and yahoo_response_is_deep(yf_prices, today)
            ):
                f_meta["yahoo_full"] = True
                log.info("%s: histórico máximo de Yahoo solicitado", isin)

        # 3. Financial Times — incremental o completo
        ft_prices, ft_meta = [], {}
        if fund.fturl and _hay_tiempo(deadline):
            ft_prices, ft_meta = scrape_ft_prices(
                session,
                fund.fturl,
                startdate=start_date,
                enddate=today,
                fullrefresh=do_full,
            )

        # 4. Fundsquare
        fs_prices = (
            scrape_fundsquare_prices(session, fund.fundsquareurl)
            if _hay_tiempo(deadline)
            else []
        )

        # 5. Ariva
        ariva_tuples = []
        if ariva_url and _hay_tiempo(deadline):
            ariva_result = scrape_ariva_prices(ariva_url, session=session)
            if isinstance(ariva_result, tuple) and len(ariva_result) >= 1:
                raw_ariva = ariva_result[0]
                if raw_ariva:
                    if isinstance(raw_ariva[0], dict):
                        ariva_tuples = [
                            (p["date"], p["close"])
                            for p in raw_ariva
                            if "date" in p and "close" in p
                        ]
                    else:
                        ariva_tuples = raw_ariva

        # 6. Scraper genérico 2 (prioridad intermedia)
        generic_prices2 = []
        if gen2_url and gen2_selector and _hay_tiempo(deadline):
            result = scrape_generic_prices(
                session=session,
                url=gen2_url,
                selector=gen2_selector,
                selector_fecha=gen2_fecha,
            )
            generic_prices2 = result if result else []

        # 7. Scraper genérico 1 (mínima prioridad)
        generic_prices1 = []
        if gen1_url and gen1_selector and _hay_tiempo(deadline):
            result = scrape_generic_prices(
                session=session,
                url=gen1_url,
                selector=gen1_selector,
                selector_fecha=gen1_fecha,
            )
            generic_prices1 = result if result else []

        if not _hay_tiempo(deadline):
            log.warning(
                "%s: presupuesto de %ds agotado; se han omitido las fuentes que quedaban",
                isin,
                fund_budget,
            )

        # Fusión por prioridad, independiente del orden en que se consultaron.
        merged = merge_updates(
            existing,
            generic_prices1,
            generic_prices2,
            ariva_tuples,
            fs_prices,
            ft_prices,
            yf_prices,
            cobas_prices,
            today=today,
        )
        last_dates[isin] = max_existing_date(merged)

        if not merged:
            log.warning(
                "%s: ninguna fuente devolvió precios válidos; no se crea el histórico",
                isin,
            )
        elif write_prices_if_changed(existing_path, merged):
            log.info(
                "Actualizado %s: %s puntos, último %s",
                isin,
                len(merged),
                last_dates[isin],
            )
            any_changed = True
        else:
            log.info("Sin cambios en %s (último %s)", isin, last_dates[isin])

        # Actualizar metadatos (usar las nuevas claves)
        # Limpiar claves antiguas si existen (migración)
        for oldkey in ["genericurl", "genericselector", "genericselectorfecha"]:
            if oldkey in f_meta:
                del f_meta[oldkey]

        for key, val in [
            ("fturl", fund.fturl),
            ("fundsquareurl", fund.fundsquareurl),
            ("arivaurl", ariva_url),
            ("cobasurl", cobas_url),
            ("yahoourl", yahoo_url),
            ("gen_url1", gen1_url),
            ("gen_selector1", gen1_selector),
            ("gen_fecha1", gen1_fecha),
            ("gen_url2", gen2_url),
            ("gen_selector2", gen2_selector),
            ("gen_fecha2", gen2_fecha),
        ]:
            if val and f_meta.get(key) != val:
                f_meta[key] = val
                any_changed = True

        ft_name = ft_meta.get("name") if isinstance(ft_meta, dict) else None
        ft_curr = ft_meta.get("currency") if isinstance(ft_meta, dict) else None
        yf_curr = yf_meta.get("currency") if isinstance(yf_meta, dict) else None
        yf_sym = yf_meta.get("yahoo_symbol") if isinstance(yf_meta, dict) else None

        for key, val in [
            ("name", ft_name or (yf_meta.get("name") if isinstance(yf_meta, dict) else None)),
            ("currency", ft_curr or yf_curr),
            ("yahoo_symbol", yf_sym),
        ]:
            if val and f_meta.get(key) != val:
                f_meta[key] = val
                any_changed = True

    if save_metadata_if_changed(meta):
        any_changed = True

    # Aviso de fondos parados: un scraper roto deja de dar precios sin fallar, así
    # que la ejecución termina en error y el workflow avisa (los datos ya están
    # escritos y se commitean igualmente).
    stale = find_stale_funds([f.isin for f in funds], last_dates, today, stale_days)

    if stale:
        for isin, ultima, dias in stale:
            if ultima is None:
                log.error("%s: sin ningún precio en el histórico", isin)
            else:
                log.error("%s: último precio %s (%d días)", isin, ultima, dias)
        log.error(
            "CRÍTICO: %d de %d fondos sin precios recientes (más de %d días)",
            len(stale),
            len(funds),
            stale_days,
        )
        log.info("Proceso finalizado con avisos. Cambios detectados: %s", any_changed)
        return 1

    log.info("Proceso finalizado. Cambios detectados: %s", any_changed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
