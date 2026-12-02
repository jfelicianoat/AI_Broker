"""Filtros Jinja2 del panel operativo, separados de las rutas."""

from __future__ import annotations

import json
from typing import Any

STATUS_LABELS = {
    "queued": "En cola",
    "routing": "Enrutando",
    "planning": "Preparando plan",
    "resource_planning": "Planificando",
    "chunking": "Troceando",
    "generating": "Generando",
    "proposing": "Proponiendo",
    "evaluating": "Evaluando",
    "debating": "Deliberando",
    "synthesizing": "Sintetizando",
    "verifying": "Verificando",
    "converting": "Convirtiendo",
    "waiting_for_tools": "Esperando herramientas",
    "waiting_for_memory": "Esperando memoria",
    "waiting_for_dependencies": "Esperando dependencias",
    "completed": "Completada",
    "failed": "Fallida",
    "cancelled": "Cancelada",
    # Estados propios de una invocación, no de la tarea.
    "started": "En curso",
    "ambiguous": "Ambigua",
}

# El estado de salud viaja por la API en inglés (`healthy`/`degraded`/
# `unavailable`) porque es contrato; el panel no debe mostrarlo así. El
# vocabulario se alinea con COMPATIBILITY_TEXTS ("No operativo").
# Carriles de trabajo. "Conversiones" en vez de "Ingesta" porque el panel debe
# nombrar lo que el usuario ve pasar, no el módulo que lo implementa. Y
# "Local" en vez de "Inferencia" desde que existe el carril cloud: los dos
# infieren, lo que los separa es dónde corre el modelo.
LANE_LABELS = {
    "inference": "Local",
    "cloud": "Cloud",
    "ingestion": "Conversiones",
    "embedding": "Embeddings",
}

HEALTH_LABELS = {
    "healthy": "Operativo",
    "degraded": "Degradado",
    "unavailable": "No disponible",
}

# Estados de un fichero ingerido. Mapa aparte del de tareas porque `failed`
# concuerda distinto: una tarea es "Fallida", un fichero es "Fallido".
FILE_STATUS_LABELS = {
    "received": "Recibido",
    "converting": "Convirtiendo",
    "ready": "Preparado",
    "failed": "Fallido",
}

COMPATIBILITY_LABELS = {
    "compatible": "[OK]",
    "incompatible": "[NO OPERATIVO]",
    "error": "[ERROR TEMP]",
    "unknown": "[PENDIENTE]",
}

COMPATIBILITY_TEXTS = {
    "compatible": "Operativo",
    "incompatible": "No operativo",
    "error": "Error temporal",
    "unknown": "Pendiente de analizar",
}

FEATURE_LABELS = {
    "vision": "visión",
    "json_mode": "JSON",
    "tools": "tools",
}

# Claves del catálogo externo comparables con las del sondeo.
CATALOG_FEATURE_KEYS = ("vision", "json_mode", "tools")


def _compatibility(value: Any) -> str:
    return str((value or {}).get("compatibility") or "unknown")


def gb(value: Any) -> str:
    return f"{float(value or 0) / 1024**3:.1f} GB"


def bytes_size(value: Any) -> str:
    """Tamaño de un fichero en la unidad en la que se lee de un vistazo.

    `gb` sirve para modelos, que pesan decenas de GB; un artefacto pesa KB o MB
    y con esa escala saldría siempre "0.0 GB", que no informa de nada.
    """
    size = float(value or 0)
    for unit, factor in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if size >= factor:
            return f"{size / factor:.1f} {unit}"
    return f"{size:.0f} B"


def short_time(value: Any) -> str:
    return value.astimezone().strftime("%H:%M:%S") if value else "—"


def short_date(value: Any) -> str:
    return value.astimezone().strftime("%d/%m %H:%M") if value else "—"


def ms(value: Any) -> str:
    return f"{float(value):.0f} ms" if value is not None else "N/D"


def model_value(value: Any) -> str:
    return json.dumps(
        {"provider": value["provider"], "deployment": value["deployment"], "model": value["name"]},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def thousands(value: Any) -> str:
    """Entero con separador de miles español: 1000000 -> "1.000.000"."""
    try:
        return f"{int(value):,}".replace(",", ".")
    except (TypeError, ValueError):
        return str(value)


def pretty_json(value: Any, indent: int | None = 2) -> str:
    """JSON legible para MOSTRAR, no para incrustar en un atributo o un script.

    El `tojson` de Jinja escapa todo lo que no es ASCII (`qué` sale como
    `qu\\u00e9`) porque está pensado para meter datos en JavaScript. En un
    `<pre>` eso convierte cualquier prompt en español en un texto ilegible. Aquí
    se deja el texto tal cual y el autoescape de la plantilla se encarga del HTML.
    """
    return json.dumps(value, ensure_ascii=False, indent=indent, default=str)


def model_compatibility_label(value: Any) -> str:
    return COMPATIBILITY_LABELS.get(_compatibility(value), "[PENDIENTE]")


def model_compatibility_text(value: Any) -> str:
    return COMPATIBILITY_TEXTS.get(_compatibility(value), "Pendiente de analizar")


def model_compatibility_class(value: Any) -> str:
    compatibility = _compatibility(value)
    if compatibility == "compatible":
        return "model-compatible"
    if compatibility == "incompatible":
        return "model-incompatible"
    if compatibility == "error":
        return "model-error"
    return "model-unknown"


def model_features_text(value: Any) -> str:
    """Capacidades de un modelo: primero las verificadas (sondeo/runtime) y,
    para claves sin verificar, lo que declara el catálogo externo con su marca."""
    features = (value or {}).get("features") or {}
    catalog = (value or {}).get("catalog") or {}
    verified = [FEATURE_LABELS.get(key, key) for key, ok in features.items() if ok]
    from_catalog = [
        FEATURE_LABELS.get(key, key)
        for key in CATALOG_FEATURE_KEYS
        if key not in features and catalog.get(key)
    ]
    parts = []
    if verified:
        parts.append(" · ".join(verified))
    if from_catalog:
        parts.append("catálogo: " + " · ".join(from_catalog))
    if parts:
        return " · ".join(parts)
    if features or catalog:
        return "solo texto"
    return "sin sondear"


def model_effective_caps(value: Any) -> list[str]:
    """Capacidades para filtrar: verificadas true + declaradas por el catálogo
    en claves sin verificar. Un negativo verificado excluye aunque el catálogo
    afirme lo contrario."""
    features = (value or {}).get("features") or {}
    catalog = (value or {}).get("catalog") or {}
    caps = [key for key, ok in features.items() if ok]
    caps += [key for key in CATALOG_FEATURE_KEYS if key not in features and catalog.get(key)]
    return caps


def status_label(value: Any) -> str:
    key = getattr(value, "value", value)
    return STATUS_LABELS.get(key, str(key))


def health_label(value: Any) -> str:
    key = getattr(value, "value", value)
    return HEALTH_LABELS.get(key, str(key))


def file_status_label(value: Any) -> str:
    key = getattr(value, "value", value)
    return FILE_STATUS_LABELS.get(key, str(key))


def lane_label(value: Any) -> str:
    key = getattr(value, "value", value)
    return LANE_LABELS.get(key, str(key))


def register_filters(env: Any) -> None:
    env.filters["gb"] = gb
    env.filters["bytes_size"] = bytes_size
    env.filters["short_time"] = short_time
    env.filters["short_date"] = short_date
    env.filters["ms"] = ms
    env.filters["model_value"] = model_value
    env.filters["pretty_json"] = pretty_json
    env.filters["thousands"] = thousands
    env.filters["model_compatibility_label"] = model_compatibility_label
    env.filters["model_compatibility_text"] = model_compatibility_text
    env.filters["model_compatibility_class"] = model_compatibility_class
    env.filters["model_features_text"] = model_features_text
    env.filters["model_effective_caps"] = model_effective_caps
    env.filters["status_label"] = status_label
    env.filters["health_label"] = health_label
    env.filters["file_status_label"] = file_status_label
    env.filters["lane_label"] = lane_label
