from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime
from typing import Any

# Expresión regular simplificada y robusta para la fecha de Financial Times
RE_FT_LONG_DATE = re.compile(r"([a-zA-Z]+,\s+[a-zA-Z]+\s+\d{1,2},\s+\d{4})")

# Fecha ISO con guiones: YYYY-MM-DD (admite un dígito en mes y día).
RE_ISO_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")

# Librerías HTTP que registran la URL completa (ruta y query) a nivel DEBUG.
# En un repo público eso expondría el enlace del CSV, así que nunca bajamos de WARNING.
QUIET_HTTP_LOGGERS = ("urllib3", "requests")

def setup_logging() -> None:
    level = os.getenv("LOGLEVEL", "INFO").upper().strip()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    for name in QUIET_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

def parse_float(text: str) -> float:
    """
    Convierte un número en texto al formato del proyecto (punto decimal).

    Reglas, pensadas para las webs de fondos:
    - Con coma y punto, el último separador es el decimal: "1.234,56" y "35,450.82".
    - Con dos o más grupos de tres cifras, los separadores son de miles:
      "1.234.567" y "1,234,567".
    - Con un solo separador se toma como decimal: "363,20" y "1.234".
    """
    s = str(text).strip().replace("\xa0", "").replace(" ", "")
    s = re.sub(r"[^\d\.\,\-]", "", s)
    if not re.search(r"\d", s):
        raise ValueError(f"No se pudo parsear número de {text!r}")

    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            # Formato europeo: 1.234,56 → 1234.56
            s = s.replace(".", "").replace(",", ".")
        else:
            # Formato inglés: 35,450.82 → 35450.82
            s = s.replace(",", "")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3}){2,}", s):
        # Miles con punto y sin decimales: 1.234.567 → 1234567
        s = s.replace(".", "")
    elif re.fullmatch(r"-?\d{1,3}(,\d{3}){2,}", s):
        # Miles con coma y sin decimales: 1,234,567 → 1234567
        s = s.replace(",", "")
    elif "," in s:
        # Coma decimal simple: 363,20 → 363.20
        s = s.replace(",", ".")

    return float(s)

def _iso_date(year, month, day) -> str:
    """Construye YYYY-MM-DD validando que la fecha exista (rechaza 31/02, mes 26…)."""
    return datetime(int(year), int(month), int(day)).date().isoformat()

def parse_date(date_str: str) -> str:
    """
    Parsea ISO (YYYY-MM-DD), DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY, DDMMYYYY o
    YYYYMMDD. Valida que la fecha exista. Devuelve YYYY-MM-DD.
    """
    s = str(date_str).strip()

    m = RE_ISO_DATE.match(s)
    if m:
        return _iso_date(m.group(1), m.group(2), m.group(3))

    cleaned = re.sub(r"[^\d]", "", s)
    if len(cleaned) == 8 and cleaned == s:
        # Formato compacto sin separadores: primero YYYYMMDD; si no es una fecha
        # válida (p. ej. "20022026"), se interpreta como DDMMYYYY.
        try:
            return _iso_date(cleaned[:4], cleaned[4:6], cleaned[6:8])
        except ValueError:
            return _iso_date(cleaned[4:8], cleaned[2:4], cleaned[0:2])

    separators = re.findall(r"(\D)", s)
    if separators:
        sep = separators[0]
        parts = [p.strip() for p in s.split(sep)]
        if len(parts) == 3:
            a, b, c = parts
            if len(a) == 4 and len(c) <= 2:
                # YYYY-MM-DD con otro separador
                return _iso_date(a, b, c)
            if len(c) == 2:
                c = f"20{c}"
            return _iso_date(c, b, a)

    raise ValueError(f"Formato de fecha no reconocido: {date_str}")

def parse_ft_date(datecell_text: str) -> str:
    m = RE_FT_LONG_DATE.search(datecell_text)
    if not m:
        raise ValueError(f"No se pudo extraer fecha larga de {datecell_text!r}")
    dt = datetime.strptime(m.group(1), "%A, %B %d, %Y").date()
    return dt.isoformat()

def json_dumps_canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2)
