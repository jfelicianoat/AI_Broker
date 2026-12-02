"""Formularios del dashboard: parseo, validación y aplicación de config.

Extraído de app.dashboard_web. Este módulo concentra el código de formularios
HTML → Pydantic que motivó la relajación de Mypy: el override de pyproject se
limita ahora a este archivo en vez de a todo el panel.
"""
from __future__ import annotations

import json
import re
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from app.config import (
    TASK_AFFINITY_TYPES,
    BrokerConfig,
    OpenAICompatibleModelConfig,
    OpenAICompatibleProviderConfig,
)
from app.logging_config import configure_logging
from app.providers.base import (
    CredentialResolver,
    catalog_filter_allows,
    infer_openai_compatible_capabilities,
)
from app.schemas import (
    DEFAULT_TASK_TIMEOUT_SECONDS,
    DataClassification,
    ModelReference,
    OutputFormat,
    TaskCreateRequest,
    classification_allows_cloud,
    is_local_deployment,
)


class PromptTesterError(ValueError):
    pass


# Etiqueta visible y sección de cada campo del formulario de configuración.
# Generado desde app/templates/fragments/config.html: un error de validación
# debe nombrar el campo como el usuario lo ve, no con su clave interna.
CONFIG_FIELD_LABELS: dict[str, tuple[str, str]] = {
    'deepseek_api_key_env': ('Variable API key', 'Proveedores'),
    'deepseek_context_window': ('Contexto', 'Proveedores'),
    'deepseek_default_model': ('Modelo por defecto', 'Proveedores'),
    'deepseek_input_cost_per_million': ('Coste input / 1M', 'Proveedores'),
    'deepseek_output_cost_per_million': ('Coste output / 1M', 'Proveedores'),
    'deepseek_timeout_seconds': ('Timeout segundos', 'Proveedores'),
    'dispatcher_interval_seconds': ('Intervalo del dispatcher (s)', 'Configuración'),
    'health_disk_free_alert_gb': ('Aviso de disco libre (GB)', 'Salud y sondeos'),
    'health_external_providers_interval_seconds': ('Sondeo de proveedores externos (s)', 'Salud y sondeos'),
    'health_local_dependencies_interval_seconds': ('Sondeo de dependencias locales (s)', 'Salud y sondeos'),
    'health_probe_timeout_seconds': ('Timeout de sondeo (s)', 'Salud y sondeos'),
    'health_sqlite_interval_seconds': ('Sondeo de SQLite (s)', 'Salud y sondeos'),
    'idle_unload_seconds': ('Descargar modelos tras inactividad (s)', 'Configuración'),
    'ingestion_conversion_timeout_seconds': ('Timeout de conversión (s)', 'Ingesta de ficheros'),
    'ingestion_ffmpeg_path': ('Ruta de ffmpeg', 'Ingesta de ficheros'),
    'ingestion_images_api_key_env': ('Variable API key de visión', 'Ingesta de ficheros'),
    'ingestion_images_base_url': ('Endpoint de visión (override opcional)', 'Ingesta de ficheros'),
    'ingestion_images_max_images': ('Máx. figuras descritas por documento', 'Ingesta de ficheros'),
    'ingestion_images_model': ('Modelo de visión (override opcional)', 'Ingesta de ficheros'),
    'ingestion_max_file_mb': ('Tamaño máximo de fichero (MB)', 'Ingesta de ficheros'),
    'ingestion_max_pdf_pages': ('Máx. páginas por PDF', 'Ingesta de ficheros'),
    'ingestion_ocr_languages': ('Idiomas de OCR', 'Ingesta de ficheros'),
    'ingestion_whisper_device': ('Dispositivo de Whisper', 'Ingesta de ficheros'),
    'ingestion_whisper_language': ('Idioma de transcripción', 'Ingesta de ficheros'),
    'ingestion_whisper_model': ('Modelo Whisper', 'Ingesta de ficheros'),
    'local_vram_budget_gb': ('Presupuesto VRAM local (GB)', 'Configuración'),
    'logging_level': ('Nivel', 'Registro'),
    'logging_max_bytes': ('Tamaño máximo por fichero (bytes)', 'Registro'),
    'logging_retention_days': ('Días que se conservan los logs', 'Registro'),
    'max_loaded_local_models': ('Máx. modelos locales cargados', 'Configuración'),
    'memory_reserve_after': ('Turnos cedidos antes de reservar', 'Configuración'),
    'memory_reserve_window_seconds': ('Duración de la reserva (s)', 'Configuración'),
    'memory_wait_seconds': ('Espera entre reintentos por memoria (s)', 'Configuración'),
    'max_parallel_invocations': ('Máx. invocaciones paralelas slow', 'Configuración'),
    'max_task_attempts': ('Reintentos por tarea', 'Configuración'),
    'outage_retry_seconds': ('Espera tras caída de proveedor (s)', 'Configuración'),
    'model_enrichment_refresh_hours': ('Refresco (horas)', 'Catálogo externo de modelos'),
    'model_enrichment_url': ('URL del catálogo', 'Catálogo externo de modelos'),
    'ollama_catalog_cache_seconds': ('Caché de catálogo (s)', 'Proveedores'),
    'ollama_timeout_seconds': ('Timeout segundos', 'Proveedores'),
    'ollama_unload_timeout_seconds': ('Timeout de descarga de VRAM (s)', 'Proveedores'),
    'persistence_artifacts_retention_days': ('Artefactos (días)', 'Retención de datos'),
    'persistence_events_retention_days': ('Eventos (días)', 'Retención de datos'),
    'persistence_files_retention_days': ('Ficheros ingeridos (días)', 'Retención de datos'),
    'prompt_compression_level': ('Nivel de compresión', 'Compresión de prompts'),
    'prompt_compression_min_chars': ('Mínimo de caracteres para comprimir', 'Compresión de prompts'),
    'queue_max_size': ('Tamaño máximo de cola', 'Configuración'),
    'routing_exploration_rate': ('Tasa de exploración (0-1)', 'Selección adaptativa de modelo'),
    'routing_cloud_exploration_rate': ('Reparto entre modelos cloud (0-1)', 'Selección adaptativa de modelo'),
    'routing_min_invocations': ('Mín. invocaciones para puntuar (arranque en frío)', 'Selección adaptativa de modelo'),
    'routing_stats_window_days': ('Ventana de histórico (días)', 'Selección adaptativa de modelo'),
    'sandbox_cpus': ('CPUs', 'Sandbox de código'),
    'shadow_probe_max_prompt_chars': ('Máx. caracteres de prompt para sondear', 'Sondeo en sombra'),
    'sandbox_docker_path': ('Binario docker', 'Sandbox de código'),
    'sandbox_image': ('Imagen Docker', 'Sandbox de código'),
    'sandbox_max_output_chars': ('Salida máxima (caracteres)', 'Sandbox de código'),
    'sandbox_memory_mb': ('Memoria (MB)', 'Sandbox de código'),
    'sandbox_pids_limit': ('Límite de procesos', 'Sandbox de código'),
    'sandbox_timeout_seconds': ('Timeout por ejecución (s)', 'Sandbox de código'),
    'sandbox_work_volume_mb': ('Volumen de trabajo (MB)', 'Sandbox de código'),
    'strategy_router_escalation_min_confidence': ('Umbral de confianza (0-1) para escalar', 'Meta-router de estrategia'),
    'strategy_router_learning_escalation_threshold': ('Umbral de escalado aprendido (0-1)', 'Meta-router de estrategia'),
    'strategy_router_learning_failure_threshold': ('Umbral de fallo aprendido (0-1)', 'Meta-router de estrategia'),
    'strategy_router_learning_min_cases': ('Mín. casos por tipo para aprender', 'Meta-router de estrategia'),
    'strategy_router_mixture_min_budget_usd': ('Mín. presupuesto USD para mixture', 'Meta-router de estrategia'),
    'strategy_router_mixture_min_prompt_chars': ('Mín. caracteres para mixture', 'Meta-router de estrategia'),
    'task_affinity_exclude_code': ('Apartar en código', 'Idoneidad por tipo de tarea'),
    'task_affinity_exclude_long_context': ('Apartar en contexto largo', 'Idoneidad por tipo de tarea'),
    'task_affinity_exclude_prose': ('Apartar en prosa', 'Idoneidad por tipo de tarea'),
    'default_task_timeout_seconds': ('Plazo por defecto de una tarea (segundos)', 'Configuración'),
    'task_timeout_seconds': ('Timeout global por tarea (segundos)', 'Configuración'),
    'unified_memory_budget_gb': ('Presupuesto memoria unificada (GB)', 'Configuración'),
    'vram_safety_margin_gb': ('Margen seguridad VRAM (GB)', 'Configuración'),
}


def _field_label(key: str) -> str:
    """Nombre legible de un campo, con su sección, para mensajes de error.

    Sin entrada en el mapa (proveedores dados de alta por el usuario, cuyos
    campos son dinámicos) se devuelve la clave: es peor que la etiqueta, pero
    sigue siendo localizable con el buscador del navegador."""
    entry = CONFIG_FIELD_LABELS.get(key)
    if entry is None:
        return key
    label, section = entry
    return f"«{label}», en {section},"





def _prompt_tester_defaults(default_timeout_seconds: int = DEFAULT_TASK_TIMEOUT_SECONDS) -> dict[str, str]:
    return {
        "input_mode": "prompt",
        "prompt": "",
        "prompt_compression": "",
        "strategy": "single",
        "preset": "fast",
        "scheduling": "adaptive",
        "temperature": "0.3",
        "max_output_tokens": "4000",
        "output_format": "markdown",
        "json_schema": "",
        "data_classification": "internal",
        "fallback_allowed": "",
        # Opt-in: por defecto el probador sigue enseñando al router, como
        # siempre. Se marca cuando se está reproduciendo un fallo a propósito.
        "exclude_from_model_learning": "",
        "timeout_seconds": str(default_timeout_seconds),
        "max_cost_usd": "",
        "priority": "100",
        "single_model": "",
        "long_context_map_reduce": "",
        "agent_model": "",
        "agent_max_iterations": "6",
        "agent_skill_web_search": "on",
        "agent_skill_fetch_url": "on",
        "agent_skill_calculator": "on",
        "agent_skill_current_datetime": "on",
        # Opt-in: requiere sandbox.enabled y Docker en marcha.
        "agent_skill_run_code": "",
        "arbiter_model": "",
        "proposer_model_1": "",
        "proposer_role_1": "generalist",
        "proposer_model_2": "",
        "proposer_role_2": "specialist",
        "proposer_model_3": "",
        "proposer_role_3": "skeptic",
        "proposer_model_4": "",
        "proposer_role_4": "analyst",
        "proposer_model_5": "",
        "proposer_role_5": "reviewer",
        "proposer_skills_enabled": "",
        "proposer_skill_web_search": "on",
        "proposer_skill_fetch_url": "on",
        "proposer_skill_calculator": "on",
        "proposer_skill_current_datetime": "on",
        "proposer_skill_run_code": "",
    }


def _config_review_items(current: BrokerConfig, updated: BrokerConfig) -> list[dict[str, str]]:
    current_data = current.model_dump(mode="json")
    updated_data = updated.model_dump(mode="json")
    checks = [
        ("processing.task_timeout_seconds", "Timeout global por tarea"),
        ("processing.default_task_timeout_seconds", "Plazo por defecto de una tarea"),
        ("processing.queue_max_size", "Tamaño máximo de cola"),
        ("processing.max_parallel_invocations", "Máx. invocaciones paralelas slow"),
        ("resources.local_vram_budget_gb", "Presupuesto VRAM local"),
        ("resources.unified_memory_budget_gb", "Presupuesto memoria unificada"),
        ("resources.vram_safety_margin_gb", "Margen seguridad VRAM"),
        ("resources.max_loaded_local_models", "Máx. modelos locales cargados"),
        ("resources.allow_execution_waves", "Permitir waves"),
        ("resources.memory_wait_seconds", "Espera entre reintentos por memoria"),
        ("resources.memory_reserve_after", "Turnos cedidos antes de reservar"),
        ("resources.memory_reserve_window_seconds", "Duración de la reserva"),
        ("processing.max_task_attempts", "Reintentos por tarea"),
        ("processing.outage_retry_seconds", "Espera tras caída de proveedor"),
        ("processing.dispatcher_interval_seconds", "Intervalo del dispatcher"),
        ("processing.unload_after_task", "Descargar modelos al terminar"),
        ("processing.idle_unload_seconds", "Descargar modelos tras inactividad"),
        ("processing.auto_dispatch", "Despacho automático"),
        ("persistence.events_retention_days", "Retención de eventos"),
        ("persistence.artifacts_retention_days", "Retención de artefactos"),
        ("persistence.files_retention_days", "Retención de ficheros ingeridos"),
        ("model_enrichment.enabled", "Catálogo externo activo"),
        ("model_enrichment.url", "URL del catálogo externo"),
        ("model_enrichment.refresh_hours", "Refresco del catálogo externo"),
        ("health.sqlite_interval_seconds", "Sondeo de SQLite"),
        ("health.local_dependencies_interval_seconds", "Sondeo de dependencias locales"),
        ("health.external_providers_interval_seconds", "Sondeo de proveedores externos"),
        ("health.disk_free_alert_gb", "Aviso de disco libre"),
        ("health.probe_timeout_seconds", "Timeout de sondeo"),
        ("logging.level", "Nivel de registro"),
        ("logging.max_bytes", "Tamaño máximo del log"),
        ("logging.keep_forever", "Conservar los logs para siempre"),
        ("logging.retention_days", "Días que se conservan los logs"),
        ("logging.console_enabled", "Registro por consola"),
        ("strategy_router.learning_escalation_threshold", "Umbral de escalado aprendido"),
        ("strategy_router.learning_failure_threshold", "Umbral de fallo aprendido"),
        ("prompt_compression.enabled", "Compresión de prompts activa"),
        ("prompt_compression.level", "Nivel de compresión de prompts"),
        ("prompt_compression.min_chars", "Mínimo de caracteres para comprimir"),
        ("sandbox.enabled", "Sandbox de código activo"),
        ("sandbox.image", "Imagen del sandbox"),
        ("sandbox.timeout_seconds", "Timeout del sandbox"),
        ("sandbox.memory_mb", "Memoria del sandbox"),
        ("sandbox.cpus", "CPUs del sandbox"),
        ("sandbox.pids_limit", "Límite de procesos del sandbox"),
        ("sandbox.max_output_chars", "Salida máxima del sandbox"),
        ("sandbox.work_volume_mb", "Volumen de trabajo del sandbox"),
        ("ingestion.enabled", "Ingesta de ficheros activa"),
        ("ingestion.max_file_mb", "Tamaño máximo de fichero"),
        ("ingestion.ocr_enabled", "OCR de escaneos activo"),
        ("ingestion.conversion_timeout_seconds", "Timeout de conversión"),
        ("ingestion.images.enabled", "Descripción de figuras activa"),
        ("ingestion.images.base_url", "Endpoint de visión"),
        ("ingestion.images.model", "Modelo de visión"),
        ("ingestion.images.max_images", "Máx. figuras descritas"),
        ("ingestion.images.api_key_env", "Variable API key de visión"),
        ("ingestion.max_pdf_pages", "Máx. páginas por PDF"),
        ("ingestion.ocr_languages", "Idiomas de OCR"),
        ("ingestion.transcription.device", "Dispositivo de Whisper"),
        ("ingestion.transcription.language", "Idioma de transcripción"),
        ("ingestion.transcription.enabled", "Transcripción de audio activa"),
        ("ingestion.transcription.model_size", "Modelo Whisper"),
        ("ingestion.transcription.ffmpeg_path", "Ruta de ffmpeg"),
        ("task_affinity.enabled", "Filtro de idoneidad activo"),
        ("providers.ollama.enabled", "Ollama activo"),
        ("providers.ollama.base_url", "Ollama base URL"),
        ("providers.ollama.timeout_seconds", "Ollama timeout"),
        ("providers.ollama.unload_timeout_seconds", "Ollama timeout de descarga"),
        ("providers.ollama.catalog_cache_seconds", "Ollama caché de catálogo"),
        ("providers.deepseek.enabled", "DeepSeek activo"),
        ("providers.deepseek.base_url", "DeepSeek base URL"),
        ("providers.deepseek.timeout_seconds", "DeepSeek timeout"),
        ("providers.deepseek.api_key_env", "DeepSeek variable API key"),
        ("providers.deepseek.default_model", "DeepSeek modelo por defecto"),
        ("providers.deepseek.context_window", "DeepSeek contexto"),
        ("providers.deepseek.input_cost_per_million", "DeepSeek coste input"),
        ("providers.deepseek.output_cost_per_million", "DeepSeek coste output"),
    ]
    changes: list[dict[str, str]] = []
    for path, label in checks:
        before = _nested_value(current_data, path)
        after = _nested_value(updated_data, path)
        if before != after:
            changes.append({"label": label, "before": _display_config_value(before), "after": _display_config_value(after)})

    # Las listas de patrones se comparan aparte: el repr de una lista de Python
    # en la tabla de revisión no se lee, y aquí lo que importa es qué patrón
    # entró o salió.
    affinity_lists = [("task_affinity.exclude_always", "Idoneidad: apartar siempre")]
    affinity_lists += [
        (f"task_affinity.exclude_by_task_type.{task_type}", f"Idoneidad: apartar en {task_type}")
        for task_type in TASK_AFFINITY_TYPES
    ]
    for path, label in affinity_lists:
        before_list = _nested_value(current_data, path) or []
        after_list = _nested_value(updated_data, path) or []
        if before_list != after_list:
            changes.append({
                "label": label,
                "before": ", ".join(before_list) or "sin patrones",
                "after": ", ".join(after_list) or "sin patrones",
            })

    current_custom = current_data.get("providers", {}).get("custom", [])
    updated_custom = updated_data.get("providers", {}).get("custom", [])
    for index in range(max(len(current_custom), len(updated_custom))):
        before_provider = current_custom[index] if index < len(current_custom) else {}
        after_provider = updated_custom[index] if index < len(updated_custom) else {}
        prefix = after_provider.get("id") or before_provider.get("id") or f"Proveedor {index + 1}"
        provider_checks = [
            ("enabled", "activo"),
            ("id", "id"),
            ("display_name", "nombre visible"),
            ("base_url", "base URL"),
            ("api_key_env", "variable API key"),
            ("deployment", "deployment"),
            ("auto_start", "autoarranque"),
            ("timeout_seconds", "timeout"),
            ("default_context_window", "contexto"),
            ("probe_max_output_tokens", "tokens probe"),
            ("probe_delay_seconds", "pausa probe"),
            ("probe_max_models", "máx. modelos por análisis"),
            ("sync_models", "sincronizar catálogo"),
            ("probe_skip_compatible", "omitir operativos"),
            ("probe_skip_checked", "omitir analizados"),
            ("probe_features", "sondear capacidades"),
        ]
        for key, label in provider_checks:
            before = before_provider.get(key)
            after = after_provider.get(key)
            if before != after:
                changes.append({
                    "label": f"{prefix}: {label}",
                    "before": _display_config_value(before),
                    "after": _display_config_value(after),
                })
        if _model_names(before_provider.get("models") or []) != _model_names(after_provider.get("models") or []):
            changes.append({
                "label": f"{prefix}: modelos",
                "before": _display_model_list(before_provider.get("models") or []),
                "after": _display_model_list(after_provider.get("models") or []),
            })
    return changes


def _nested_value(data: dict[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _display_config_value(value: Any) -> str:
    if value is None or value == "":
        return "N/D"
    if isinstance(value, bool):
        return "si" if value else "no"
    return str(value)


def _model_names(models: list[dict[str, Any]]) -> list[str]:
    return [str(item.get("name") or item.get("path") or "modelo") for item in models]


def _display_model_list(models: list[dict[str, Any]]) -> str:
    names = _model_names(models)
    if not names:
        return "0 modelos"
    preview = ", ".join(names[:3])
    suffix = f" +{len(names) - 3}" if len(names) > 3 else ""
    return f"{len(names)} modelos: {preview}{suffix}"


def _build_dashboard_config(current: BrokerConfig, form: dict[str, str]) -> BrokerConfig:
    payload = current.model_dump(mode="json")
    processing = dict(payload["processing"])
    resources = dict(payload["resources"])
    processing["task_timeout_seconds"] = _int_range_field(
        form, "task_timeout_seconds", minimum=30, maximum=86400
    )
    # Guard de presencia (como el de unified_memory_budget_gb): sin él, un
    # formulario que no traiga el campo —cliente antiguo, POST parcial— lo
    # dejaría en el mínimo y toda tarea sin plazo propio moriría en 30 s.
    if form.get("default_task_timeout_seconds") is not None:
        processing["default_task_timeout_seconds"] = _int_range_field(
            form, "default_task_timeout_seconds", minimum=30, maximum=86400
        )
    processing["queue_max_size"] = _int_range_field(
        form, "queue_max_size", minimum=1, maximum=100000
    )
    processing["max_parallel_invocations"] = _auto_or_int_field(
        form, "max_parallel_invocations", minimum=1, maximum=64
    )
    resources["local_vram_budget_gb"] = _float_range_field(
        form, "local_vram_budget_gb", minimum=1.0, maximum=1024.0
    )
    resources["vram_safety_margin_gb"] = _float_range_field(
        form, "vram_safety_margin_gb", minimum=0.0, maximum=512.0
    )
    # Vacío = GPU discreta. Guard de presencia como el de más abajo: un
    # formulario parcial no debe desactivar la memoria unificada al guardar.
    if form.get("unified_memory_budget_gb") is not None:
        resources["unified_memory_budget_gb"] = _optional_float_range(
            form, "unified_memory_budget_gb", minimum=1.0, maximum=4096.0
        )
    resources["max_loaded_local_models"] = _auto_or_int_field(
        form, "max_loaded_local_models", minimum=1, maximum=64
    )
    resources["allow_execution_waves"] = _checked(form, "allow_execution_waves")
    resources["memory_wait_seconds"] = _float_range_field(
        form, "memory_wait_seconds", minimum=1.0, maximum=3600.0
    )
    resources["memory_reserve_after"] = _int_range_field(
        form, "memory_reserve_after", minimum=1, maximum=100
    )
    resources["memory_reserve_window_seconds"] = _float_range_field(
        form, "memory_reserve_window_seconds", minimum=10.0, maximum=86400.0
    )
    # Guard de presencia: sin él, un formulario parcial que no incluya estas
    # casillas desactivaría el dispatcher automático al guardar.
    if form.get("max_task_attempts") is not None:
        processing["max_task_attempts"] = _int_range_field(
            form, "max_task_attempts", minimum=1, maximum=100
        )
        if form.get("outage_retry_seconds") is not None:
            processing["outage_retry_seconds"] = _float_range_field(
                form, "outage_retry_seconds", minimum=1.0, maximum=3600.0
            )
        processing["dispatcher_interval_seconds"] = _float_range_field(
            form, "dispatcher_interval_seconds", minimum=0.01, maximum=60.0
        )
        processing["idle_unload_seconds"] = _float_range_field(
            form, "idle_unload_seconds", minimum=0.0, maximum=86400.0
        )
        processing["unload_after_task"] = _checked(form, "unload_after_task")
        processing["auto_dispatch"] = _checked(form, "auto_dispatch")
    if resources["vram_safety_margin_gb"] >= resources["local_vram_budget_gb"]:
        raise PromptTesterError("El margen de VRAM debe ser menor que el presupuesto total de VRAM.")
    unified = resources.get("unified_memory_budget_gb")
    if unified is not None and unified < resources["local_vram_budget_gb"]:
        raise PromptTesterError(
            "El presupuesto de memoria unificada no puede ser menor que el de VRAM: "
            "el pool unificado incluye la VRAM."
        )
    level = form.get("prompt_compression_level", "medium").strip().lower() or "medium"
    if level not in {"light", "medium", "aggressive"}:
        raise PromptTesterError("prompt_compression_level debe ser light, medium o aggressive.")
    payload["prompt_compression"] = {
        "enabled": _checked(form, "prompt_compression_enabled"),
        "level": level,
        "min_chars": _int_range_field(form, "prompt_compression_min_chars", minimum=0, maximum=100000),
    }
    payload["processing"] = processing
    payload["resources"] = resources
    if form.get("strategy_router_mixture_min_prompt_chars") is not None:
        payload["strategy_router"] = {
            "enabled": _checked(form, "strategy_router_enabled"),
            "heuristic_classifier": _checked(form, "strategy_router_heuristic"),
            "confidence_escalation": _checked(form, "strategy_router_confidence"),
            "adaptive_learning": _checked(form, "strategy_router_learning"),
            "record_cases": _checked(form, "strategy_router_record_cases"),
            "mixture_min_prompt_chars": _int_range_field(
                form, "strategy_router_mixture_min_prompt_chars", minimum=0, maximum=100000,
            ),
            "mixture_min_budget_usd": _float_range_field(
                form, "strategy_router_mixture_min_budget_usd", minimum=0.0, maximum=1000.0,
            ),
            "escalation_min_confidence": _float_range_field(
                form, "strategy_router_escalation_min_confidence", minimum=0.0, maximum=1.0,
            ),
            "learning_min_cases": _int_range_field(
                form, "strategy_router_learning_min_cases", minimum=1, maximum=10000,
            ),
            "learning_escalation_threshold": _float_range_field(
                form, "strategy_router_learning_escalation_threshold", minimum=0.0, maximum=1.0,
            ),
            "learning_failure_threshold": _float_range_field(
                form, "strategy_router_learning_failure_threshold", minimum=0.0, maximum=1.0,
            ),
        }
    if form.get("routing_min_invocations") is not None:
        payload["routing"] = {
            "adaptive_selection": _checked(form, "routing_adaptive_selection"),
            "stats_window_days": _int_range_field(form, "routing_stats_window_days", minimum=1, maximum=365),
            "min_invocations": _int_range_field(form, "routing_min_invocations", minimum=1, maximum=1000),
            "exploration_rate": _float_range_field(form, "routing_exploration_rate", minimum=0.0, maximum=1.0),
            "prefer_cloud_when_allowed": _checked(form, "routing_prefer_cloud_when_allowed"),
            "cloud_exploration_rate": _float_range_field(
                form, "routing_cloud_exploration_rate", minimum=0.0, maximum=1.0,
            ),
        }
    if form.get("shadow_probe_max_prompt_chars") is not None:
        payload["shadow_probe"] = {
            "enabled": _checked(form, "shadow_probe_enabled"),
            "probe_local_models": _checked(form, "shadow_probe_local_models"),
            "max_prompt_chars": _int_range_field(
                form, "shadow_probe_max_prompt_chars", minimum=1, maximum=1000000,
            ),
        }
    if form.get("task_affinity_exclude_always") is not None:
        payload["task_affinity"] = {
            "enabled": _checked(form, "task_affinity_enabled"),
            "exclude_always": _pattern_lines(form, "task_affinity_exclude_always"),
            "exclude_by_task_type": {
                task_type: _pattern_lines(form, f"task_affinity_exclude_{task_type}")
                for task_type in TASK_AFFINITY_TYPES
            },
        }
    # Guard de presencia (como los proveedores): un formulario sin la sección
    # no toca esa parte de la config.
    if form.get("sandbox_image") is not None:
        sandbox = dict(payload["sandbox"])
        sandbox["enabled"] = _checked(form, "sandbox_enabled")
        sandbox["image"] = form.get("sandbox_image", "").strip() or sandbox["image"]
        sandbox["docker_path"] = form.get("sandbox_docker_path", "").strip() or sandbox["docker_path"]
        sandbox["timeout_seconds"] = _float_range_field(
            form, "sandbox_timeout_seconds", minimum=5.0, maximum=600.0,
        )
        sandbox["memory_mb"] = _int_range_field(form, "sandbox_memory_mb", minimum=64, maximum=16384)
        sandbox["cpus"] = _float_range_field(form, "sandbox_cpus", minimum=0.1, maximum=32.0)
        sandbox["pids_limit"] = _int_range_field(form, "sandbox_pids_limit", minimum=16, maximum=4096)
        sandbox["max_output_chars"] = _int_range_field(
            form, "sandbox_max_output_chars", minimum=500, maximum=100000
        )
        sandbox["work_volume_mb"] = _int_range_field(
            form, "sandbox_work_volume_mb", minimum=32, maximum=4096
        )
        payload["sandbox"] = sandbox
    if form.get("ingestion_max_file_mb") is not None:
        ingestion = dict(payload["ingestion"])
        images = dict(ingestion["images"])
        transcription = dict(ingestion["transcription"])
        ingestion["enabled"] = _checked(form, "ingestion_enabled")
        ingestion["max_file_mb"] = _int_range_field(form, "ingestion_max_file_mb", minimum=1, maximum=32768)
        ingestion["ocr_enabled"] = _checked(form, "ingestion_ocr_enabled")
        ingestion["conversion_timeout_seconds"] = _int_range_field(
            form, "ingestion_conversion_timeout_seconds", minimum=10, maximum=43200,
        )
        ingestion["max_pdf_pages"] = _int_range_field(
            form, "ingestion_max_pdf_pages", minimum=1, maximum=10000
        )
        ingestion["ocr_languages"] = _csv_list(form, "ingestion_ocr_languages") or ingestion["ocr_languages"]
        images["enabled"] = _checked(form, "ingestion_images_enabled")
        images["base_url"] = form.get("ingestion_images_base_url", "").strip().rstrip("/") or images["base_url"]
        images["model"] = form.get("ingestion_images_model", "").strip()
        images["max_images"] = _int_range_field(
            form, "ingestion_images_max_images", minimum=0, maximum=200
        )
        images["api_key_env"] = form.get("ingestion_images_api_key_env", "").strip() or None
        transcription["enabled"] = _checked(form, "ingestion_transcription_enabled")
        transcription["model_size"] = form.get("ingestion_whisper_model", "").strip() or transcription["model_size"]
        transcription["ffmpeg_path"] = form.get("ingestion_ffmpeg_path", "").strip() or transcription["ffmpeg_path"]
        device = form.get("ingestion_whisper_device", "auto").strip().lower() or "auto"
        if device not in {"auto", "cpu", "cuda"}:
            raise PromptTesterError("El dispositivo de Whisper debe ser auto, cpu o cuda.")
        transcription["device"] = device
        transcription["language"] = form.get("ingestion_whisper_language", "").strip() or None
        ingestion["images"] = images
        ingestion["transcription"] = transcription
        payload["ingestion"] = ingestion
    if form.get("persistence_events_retention_days") is not None:
        persistence = dict(payload["persistence"])
        persistence["events_retention_days"] = _int_range_field(
            form, "persistence_events_retention_days", minimum=0, maximum=36500
        )
        persistence["artifacts_retention_days"] = _int_range_field(
            form, "persistence_artifacts_retention_days", minimum=0, maximum=36500
        )
        persistence["files_retention_days"] = _int_range_field(
            form, "persistence_files_retention_days", minimum=0, maximum=36500
        )
        payload["persistence"] = persistence
    if form.get("model_enrichment_url") is not None:
        enrichment = dict(payload["model_enrichment"])
        enrichment["enabled"] = _checked(form, "model_enrichment_enabled")
        enrichment["url"] = form.get("model_enrichment_url", "").strip() or enrichment["url"]
        enrichment["refresh_hours"] = _float_range_field(
            form, "model_enrichment_refresh_hours", minimum=0.1, maximum=720.0
        )
        payload["model_enrichment"] = enrichment
    if form.get("health_sqlite_interval_seconds") is not None:
        health = dict(payload["health"])
        health["sqlite_interval_seconds"] = _int_range_field(
            form, "health_sqlite_interval_seconds", minimum=1, maximum=3600
        )
        health["local_dependencies_interval_seconds"] = _int_range_field(
            form, "health_local_dependencies_interval_seconds", minimum=1, maximum=3600
        )
        health["external_providers_interval_seconds"] = _int_range_field(
            form, "health_external_providers_interval_seconds", minimum=1, maximum=86400
        )
        health["disk_free_alert_gb"] = _int_range_field(
            form, "health_disk_free_alert_gb", minimum=0, maximum=100000
        )
        health["probe_timeout_seconds"] = _float_range_field(
            form, "health_probe_timeout_seconds", minimum=0.1, maximum=120.0
        )
        payload["health"] = health
    if form.get("logging_level") is not None:
        logging_cfg = dict(payload["logging"])
        log_level = form.get("logging_level", "INFO").strip().upper() or "INFO"
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise PromptTesterError(
                "El nivel de registro debe ser DEBUG, INFO, WARNING, ERROR o CRITICAL."
            )
        logging_cfg["level"] = log_level
        logging_cfg["max_bytes"] = _int_range_field(
            form, "logging_max_bytes", minimum=0, maximum=1073741824
        )
        logging_cfg["keep_forever"] = _checked(form, "logging_keep_forever")
        logging_cfg["retention_days"] = _int_range_field(
            form, "logging_retention_days", minimum=1, maximum=36500
        )
        # Retirado: la retención ya no se cuenta en copias sino en días.
        logging_cfg.pop("backup_count", None)
        logging_cfg["console_enabled"] = _checked(form, "logging_console_enabled")
        payload["logging"] = logging_cfg
    payload["providers"]["ollama"] = _parse_ollama_provider(current, form)
    payload["providers"]["deepseek"] = _parse_deepseek_provider(current, form)
    # Antes de construir la config: el botón Analizar comparte formulario con
    # Guardar y sondea con la credencial recién tecleada, que ya tiene que estar
    # en el llavero cuando el adapter la busque. "Revisar sin guardar" no
    # escribe nada, tampoco esto.
    if form.get("config_action") != "validate":
        _store_custom_provider_credentials(form)
    payload["providers"]["custom"] = _parse_custom_providers(current, form)
    return BrokerConfig.model_validate(payload)


def _parse_ollama_provider(current: BrokerConfig, form: dict[str, str]) -> dict[str, Any]:
    cur = current.providers.ollama.model_dump(mode="json")
    # Formularios que no incluyen la tarjeta (parciales o antiguos) no tocan
    # la config: sin este guard, un checkbox ausente desactivaría Ollama.
    if form.get("ollama_base_url") is None:
        return cur
    return {
        **cur,
        "enabled": _checked(form, "ollama_enabled"),
        "base_url": form.get("ollama_base_url", "").strip().rstrip("/") or cur["base_url"],
        "timeout_seconds": _float_field(form, "ollama_timeout_seconds", cur["timeout_seconds"]),
        "unload_timeout_seconds": _float_field(form, "ollama_unload_timeout_seconds", cur["unload_timeout_seconds"]),
        "catalog_cache_seconds": _float_field(form, "ollama_catalog_cache_seconds", cur["catalog_cache_seconds"]),
    }


def _parse_deepseek_provider(current: BrokerConfig, form: dict[str, str]) -> dict[str, Any]:
    cur = current.providers.deepseek.model_dump(mode="json")
    if form.get("deepseek_base_url") is None:
        return cur
    return {
        **cur,
        "enabled": _checked(form, "deepseek_enabled"),
        "base_url": form.get("deepseek_base_url", "").strip().rstrip("/") or cur["base_url"],
        "timeout_seconds": _float_field(form, "deepseek_timeout_seconds", cur["timeout_seconds"]),
        "api_key_env": form.get("deepseek_api_key_env", "").strip() or cur["api_key_env"],
        "default_model": form.get("deepseek_default_model", "").strip() or cur["default_model"],
        "context_window": _int_field(form, "deepseek_context_window", cur["context_window"]),
        "input_cost_per_million": _float_field(form, "deepseek_input_cost_per_million", cur["input_cost_per_million"]),
        "output_cost_per_million": _float_field(form, "deepseek_output_cost_per_million", cur["output_cost_per_million"]),
    }


def _apply_config_update(target: BrokerConfig, updated: BrokerConfig) -> None:
    target.processing = updated.processing
    target.prompt_compression = updated.prompt_compression
    target.resources = updated.resources
    target.strategy_router = updated.strategy_router
    # RoutedModelProvider guarda una referencia al BrokerConfig compartido y
    # lee self.config.routing en vivo en cada selección: sin esto, guardar
    # desde el panel persistía el YAML pero exploration_rate/pesos/etc.
    # seguían con el valor antiguo hasta reiniciar el proceso.
    target.routing = updated.routing
    target.system1 = updated.system1
    # ShadowProbe.settings lee config.shadow_probe en cada sondeo, así que
    # activarlo o apagarlo desde el panel surte efecto sin reiniciar.
    target.shadow_probe = updated.shadow_probe
    # Misma razón: el filtro de idoneidad se consulta en cada selección contra
    # el BrokerConfig compartido.
    target.task_affinity = updated.task_affinity
    target.providers = updated.providers
    # SandboxExecutor e IngestionService leen estas secciones en vivo desde el
    # BrokerConfig compartido: reemplazar el atributo basta, sin reiniciar.
    target.sandbox = updated.sandbox
    target.ingestion = updated.ingestion
    # Retenciones: las lee maintenance.py en cada poda, así que aplican sin
    # reiniciar. Enriquecimiento y salud: sus servicios consultan el
    # BrokerConfig compartido en cada ciclo.
    target.persistence = updated.persistence
    target.model_enrichment = updated.model_enrichment
    target.health = updated.health
    # El registro se reconfigura de verdad: configure_logging cierra los
    # handlers vivos y los reinstala, así que nivel, rotación, retención (la
    # poda corre al reinstalar) y salida por consola aplican sin reiniciar. Reemplazar solo el
    # atributo habría guardado el YAML dejando el logger con el valor viejo.
    logging_changed = target.logging != updated.logging
    target.logging = updated.logging
    if logging_changed:
        configure_logging(target.logging)



_CUSTOM_PROVIDER_FIELD_PATTERN = re.compile(r"^custom_provider_(\d+)_")


def _custom_provider_form_indexes(form: dict[str, str]) -> list[int]:
    """Índices de proveedor presentes en el formulario: el número de
    proveedores es dinámico (el combo permite dar de alta los que hagan falta)."""
    indexes = {
        int(match.group(1))
        for key in form
        if (match := _CUSTOM_PROVIDER_FIELD_PATTERN.match(key))
    }
    return sorted(indexes)


DEFAULT_KEYRING_SERVICE = "ai-broker"


def custom_provider_credential_sources(config: BrokerConfig) -> dict[str, str]:
    """De dónde saldría la credencial de cada proveedor custom, si la hay.

    El panel pinta el campo "API key" siempre vacío, así que sin esto no habría
    forma de distinguir "no hay clave" de "hay una guardada y no te la enseño".
    Devuelve el origen (config/env/keyring), nunca el secreto.
    """
    sources: dict[str, str] = {}
    for provider in config.providers.custom:
        source = CredentialResolver.source(provider)
        if source:
            sources[provider.id] = source
    return sources


def _custom_provider_keyring_slot(provider_id: str, index: int, form: dict[str, str]) -> tuple[str, str]:
    """Ranura del keyring de un proveedor del formulario.

    Replica el default del modelo (`<id>_api_key` cuando no se declara
    keyring_username) porque aquí todavía no hay config validada: la clave se
    guarda antes de construirla, para que el botón Analizar sondee con ella.
    """
    username = form.get(f"custom_provider_{index}_keyring_username", "").strip()
    return DEFAULT_KEYRING_SERVICE, username or f"{provider_id}_api_key"


def _store_custom_provider_credentials(form: dict[str, str]) -> None:
    """Guarda en el keyring las API keys tecleadas en el panel.

    El campo no viaja al YAML a propósito: broker_config.yaml está versionado y
    una clave en claro ahí acabaría en el repositorio. Va al mismo sitio que ya
    consulta CredentialResolver, así que el proveedor la encuentra sin declarar
    ninguna variable de entorno.

    Vacío significa "deja la que haya", no "bórrala": el campo se pinta siempre
    en blanco (el secreto no vuelve al navegador), así que cualquier otro
    criterio haría que guardar la configuración borrase la clave sin querer.
    Para quitarla está la casilla de borrado.
    """
    import keyring

    for index in _custom_provider_form_indexes(form):
        provider_id = form.get(f"custom_provider_{index}_id", "").strip()
        if not provider_id:
            continue
        secret = form.get(f"custom_provider_{index}_api_key", "").strip()
        clear = _checked(form, f"custom_provider_{index}_api_key_clear")
        deleted = _checked(form, f"custom_provider_{index}_delete")
        if not secret and not clear and not deleted:
            continue
        service, username = _custom_provider_keyring_slot(provider_id, index, form)
        # Dar de baja el proveedor se lleva su credencial: dejarla huérfana en
        # el llavero es un secreto vivo que ya no aparece en ninguna pantalla.
        if clear or deleted:
            try:
                keyring.delete_password(service, username)
            except Exception:
                # Borrar lo que no existe (o un backend que no lo permite) no es
                # un error para quien está guardando la configuración.
                pass
            continue
        try:
            keyring.set_password(service, username, secret)
        except Exception as error:
            raise PromptTesterError(
                f"Proveedor custom {provider_id}: no se pudo guardar la API key en "
                f"el keyring ({service}/{username}): {error}"
            ) from error


def _parse_custom_providers(current: BrokerConfig, form: dict[str, str]) -> list[dict[str, Any]]:
    providers: list[dict[str, Any]] = []
    for index in _custom_provider_form_indexes(form):
        # Baja explícita desde el botón "Eliminar proveedor": el proveedor se
        # omite del YAML resultante, modelos incluidos.
        if _checked(form, f"custom_provider_{index}_delete"):
            continue
        provider_id = form.get(f"custom_provider_{index}_id", "").strip()
        base_url = form.get(f"custom_provider_{index}_base_url", "").strip()
        models_field = form.get(f"custom_provider_{index}_models")
        models_text = (models_field or "").strip()
        enabled = _checked(form, f"custom_provider_{index}_enabled")
        if not provider_id and not base_url and not models_text:
            continue
        if not provider_id:
            raise PromptTesterError(f"Proveedor custom {index}: indica un id.")
        if not base_url:
            raise PromptTesterError(f"Proveedor custom {provider_id}: indica base_url.")
        previous = _find_custom_provider(current, provider_id)
        previous_models = {item.name: item for item in previous.models} if previous is not None else {}
        if models_field is None:
            # El formulario ya no lista los modelos: se conservan los del YAML
            # (los mantienen el analizador y la sincronización de catálogo).
            models = list(previous.models) if previous is not None else []
        else:
            models = _parse_custom_provider_models(provider_id, models_text, previous_models)
        sync_models = _checked(form, f"custom_provider_{index}_sync_models")
        # Ausente del formulario = conservar (igual que los modelos); presente y
        # vacío = quitar los patrones, que es una decisión legítima.
        sync_include = (
            _pattern_lines(form, f"custom_provider_{index}_sync_include")
            if form.get(f"custom_provider_{index}_sync_include") is not None
            else list(previous.sync_include) if previous is not None else []
        )
        sync_exclude = (
            _pattern_lines(form, f"custom_provider_{index}_sync_exclude")
            if form.get(f"custom_provider_{index}_sync_exclude") is not None
            else list(previous.sync_exclude) if previous is not None else []
        )
        if enabled and not sync_models and not models:
            raise PromptTesterError(
                f"Proveedor custom {provider_id}: añade al menos un modelo o activa «sincronizar catálogo»."
            )
        providers.append({
            "id": provider_id,
            "enabled": enabled,
            "adapter": "openai_compatible",
            "display_name": form.get(f"custom_provider_{index}_display_name", "").strip() or None,
            "base_url": base_url.rstrip("/"),
            "timeout_seconds": _float_field(form, f"custom_provider_{index}_timeout_seconds", 300.0),
            "api_key_env": form.get(f"custom_provider_{index}_api_key_env", "").strip() or None,
            # El formulario no ofrece este campo (su clave va al keyring): se
            # arrastra el valor del YAML para no borrar la de quien lo edita a mano.
            "api_key": previous.api_key if previous is not None else None,
            "keyring_service": DEFAULT_KEYRING_SERVICE,
            "keyring_username": form.get(f"custom_provider_{index}_keyring_username", "").strip() or None,
            "deployment": form.get(f"custom_provider_{index}_deployment", "cloud") or "cloud",
            "auto_start": _checked(form, f"custom_provider_{index}_auto_start"),
            "sync_models": sync_models,
            "sync_include": sync_include,
            "sync_exclude": sync_exclude,
            "default_context_window": _int_field(form, f"custom_provider_{index}_default_context_window", 128000),
            "probe_max_output_tokens": _int_field(form, f"custom_provider_{index}_probe_max_output_tokens", 1),
            "probe_delay_seconds": _float_field(form, f"custom_provider_{index}_probe_delay_seconds", 0.25),
            "probe_max_models": _int_field(form, f"custom_provider_{index}_probe_max_models", 50),
            "probe_skip_compatible": _checked(form, f"custom_provider_{index}_probe_skip_compatible"),
            "probe_skip_checked": _checked(form, f"custom_provider_{index}_probe_skip_checked"),
            "probe_features": _checked(form, f"custom_provider_{index}_probe_features"),
            "input_cost_per_million": _float_field(form, f"custom_provider_{index}_input_cost_per_million", 0.0),
            "output_cost_per_million": _float_field(form, f"custom_provider_{index}_output_cost_per_million", 0.0),
            "models": [item.model_dump(mode="json") for item in models],
        })
    return providers


def _parse_custom_provider_models(
    provider_id: str,
    models_text: str,
    previous_models: dict[str, OpenAICompatibleModelConfig] | None = None,
) -> list[OpenAICompatibleModelConfig]:
    if not models_text:
        return []
    previous_models = previous_models or {}
    models: list[OpenAICompatibleModelConfig] = []
    for line_number, raw_line in enumerate(models_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        try:
            previous = previous_models.get(parts[0])
            # Modelo ya conocido: se conserva su capability verificada en vez de
            # reinferirla, para no pisar un ajuste manual previo.
            capabilities = (
                list(previous.capabilities)
                if previous is not None
                else infer_openai_compatible_capabilities(parts[0])
            )
            models.append(OpenAICompatibleModelConfig(
                name=parts[0],
                context_window=int(parts[1]) if len(parts) > 1 and parts[1] else 128000,
                input_cost_per_million=float(parts[2]) if len(parts) > 2 and parts[2] else 0.0,
                output_cost_per_million=float(parts[3]) if len(parts) > 3 and parts[3] else 0.0,
                capabilities=capabilities,
                compatibility=previous.compatibility if previous is not None else "unknown",
                compatibility_checked_at=previous.compatibility_checked_at if previous is not None else None,
                compatibility_error=previous.compatibility_error if previous is not None else None,
                features=dict(previous.features) if previous is not None else {},
                features_checked_at=previous.features_checked_at if previous is not None else None,
            ))
        except (ValueError, ValidationError) as error:
            raise PromptTesterError(
                f"Proveedor custom {provider_id}: modelo inválido en la línea {line_number}. "
                "Usa nombre|contexto|coste_input_millon|coste_output_millon."
            ) from error
    return models


def _find_custom_provider(
    config: BrokerConfig,
    provider_id: str,
) -> OpenAICompatibleProviderConfig | None:
    return next(
        (item for item in config.providers.custom if item.id.lower() == provider_id.lower()),
        None,
    )


def _apply_probe_results(
    config: BrokerConfig,
    provider_id: str,
    results: list[dict[str, Any]],
    catalog: list[dict[str, Any]] | None = None,
) -> None:
    provider_config = _find_custom_provider(config, provider_id)
    if provider_config is None:
        raise PromptTesterError(f"Proveedor custom no encontrado: {provider_id}")
    existing = {item.name: item for item in provider_config.models}
    updated_by_name: dict[str, OpenAICompatibleModelConfig] = dict(existing)
    for entry in catalog or []:
        name = str(entry.get("name") or entry.get("id") or "")
        if not name:
            continue
        previous = updated_by_name.get(name)
        inferred_capabilities = list(entry.get("capabilities") or [])
        if previous is not None:
            updated_by_name[name] = OpenAICompatibleModelConfig(
                name=name,
                context_window=previous.context_window,
                input_cost_per_million=previous.input_cost_per_million,
                output_cost_per_million=previous.output_cost_per_million,
                capabilities=inferred_capabilities or list(previous.capabilities),
                compatibility=previous.compatibility,
                compatibility_checked_at=previous.compatibility_checked_at,
                compatibility_error=previous.compatibility_error,
                features=dict(previous.features),
                features_checked_at=previous.features_checked_at,
            )
            continue
        updated_by_name[name] = OpenAICompatibleModelConfig(
            name=name,
            context_window=int(entry.get("context_window") or provider_config.default_context_window),
            input_cost_per_million=provider_config.input_cost_per_million,
            output_cost_per_million=provider_config.output_cost_per_million,
            capabilities=inferred_capabilities or ["completion"],
            compatibility=str(entry.get("compatibility") or "unknown"),
            compatibility_checked_at=entry.get("compatibility_checked_at"),
            compatibility_error=entry.get("compatibility_error"),
        )
    for result in results:
        name = str(result["name"])
        previous = updated_by_name.get(name)
        result_features = result.get("features")
        updated_by_name[name] = OpenAICompatibleModelConfig(
            name=name,
            context_window=previous.context_window if previous is not None else provider_config.default_context_window,
            input_cost_per_million=(
                previous.input_cost_per_million if previous is not None else provider_config.input_cost_per_million
            ),
            output_cost_per_million=(
                previous.output_cost_per_million if previous is not None else provider_config.output_cost_per_million
            ),
            capabilities=list(previous.capabilities) if previous is not None else ["completion"],
            compatibility=str(result.get("compatibility") or "unknown"),
            compatibility_checked_at=result.get("compatibility_checked_at"),
            compatibility_error=result.get("compatibility_error"),
            # El sondeo de capacidades puede no haberse ejecutado (modelo no
            # operativo, rate limit): en ese caso se conserva lo ya verificado.
            features=(
                dict(result_features)
                if isinstance(result_features, dict)
                else (dict(previous.features) if previous is not None else {})
            ),
            features_checked_at=(
                result.get("features_checked_at")
                if isinstance(result_features, dict)
                else (previous.features_checked_at if previous is not None else None)
            ),
        )
    # El merge solo acumula: un modelo que entró una vez al YAML se queda ahí
    # aunque el endpoint deje de ofrecerlo. Con un filtro de catálogo eso
    # dejaría a la vista justo lo que se acaba de excluir, así que al aplicar
    # los resultados se podan los que el filtro ya no admite. Sin patrones
    # configurados no aparta nada y el comportamiento es el de siempre.
    provider_config.models = [
        model for model in updated_by_name.values()
        if catalog_filter_allows(provider_config, model.name)
    ]


def _build_prompt_tester_request(
    form: dict[str, str],
    default_timeout_seconds: int = DEFAULT_TASK_TIMEOUT_SECONDS,
) -> TaskCreateRequest:
    prompt = form.get("prompt", "")
    if not prompt.strip():
        raise PromptTesterError("El prompt no puede estar vacío.")
    input_mode = form.get("input_mode", "prompt")
    if input_mode == "json":
        try:
            json.loads(prompt)
        except json.JSONDecodeError as error:
            raise PromptTesterError(
                f"JSON de entrada inválido: línea {error.lineno}, columna {error.colno}."
            ) from error
    elif input_mode != "prompt":
        raise PromptTesterError("Modo de entrada no soportado.")

    prompt_compression = form.get("prompt_compression", "").strip()
    if prompt_compression not in {"", "off", "light", "medium", "aggressive"}:
        raise PromptTesterError(
            "Compresión de prompt no soportada: usa la global, off, light, medium o aggressive."
        )

    output_format = form.get("output_format", "markdown")
    output: dict[str, Any] = {"format": output_format, "language": "es"}
    json_schema_text = form.get("json_schema", "").strip()
    if output_format == "json":
        if not json_schema_text:
            raise PromptTesterError("El formato de salida JSON requiere JSON Schema.")
        try:
            output["json_schema"] = json.loads(json_schema_text)
        except json.JSONDecodeError as error:
            raise PromptTesterError(
                f"JSON Schema inválido: línea {error.lineno}, columna {error.colno}."
            ) from error

    strategy = form.get("strategy", "single")
    # El probador ya no tiene casilla "Permitir cloud": la privacidad se declara
    # una sola vez, en Clasificación de datos, y de ahí se deriva el permiso.
    # Tener dos mandos que había que acertar a la vez era justo el problema.
    try:
        classification = DataClassification(form.get("data_classification", "internal"))
    except ValueError as error:
        raise PromptTesterError("Clasificación de datos no válida.") from error
    cloud_allowed = classification_allows_cloud(classification)
    fallback_allowed = _checked(form, "fallback_allowed")
    if strategy == "single":
        target = _parse_model_reference(form.get("single_model", ""))
        _ensure_cloud_allowed([target], cloud_allowed)
        execution = {
            "strategy": "single",
            "preset": "fast",
            "scheduling": "sequential",
            "timeout_seconds": _int_field(form, "timeout_seconds", default_timeout_seconds),
            "long_context": "map_reduce" if _checked(form, "long_context_map_reduce") else "fail",
        }
        model_requirements = {
            "preferred_model": target.model,
            "target_model": target.model_dump(mode="json"),
            "fallback_allowed": fallback_allowed,
            "cloud_allowed": cloud_allowed,
            "allowed_providers": [target.provider],
            "max_cost_usd": _optional_float(form, "max_cost_usd"),
        }
    elif strategy == "mixture_of_agents":
        preset = form.get("preset", "fast")
        if preset not in {"fast", "slow"}:
            raise PromptTesterError("El probador solo admite mixture_of_agents/fast o slow.")
        proposers = _parse_proposers(form)
        arbiter = _parse_model_reference(form.get("arbiter_model", ""))
        selected_models = proposers + [arbiter]
        _ensure_cloud_allowed(selected_models, cloud_allowed)
        proposer_skills: list[str] = []
        if _checked(form, "proposer_skills_enabled"):
            proposer_skills = [
                name for name, field in (
                    ("web_search", "proposer_skill_web_search"),
                    ("fetch_url", "proposer_skill_fetch_url"),
                    ("calculator", "proposer_skill_calculator"),
                    ("current_datetime", "proposer_skill_current_datetime"),
                    ("run_code", "proposer_skill_run_code"),
                )
                if _checked(form, field)
            ]
            if not proposer_skills:
                raise PromptTesterError("Activa al menos una skill para los proponentes, o desmarca la opción.")
        execution = {
            "strategy": "mixture_of_agents",
            "preset": preset,
            "scheduling": "sequential" if preset == "fast" else form.get("scheduling", "adaptive"),
            "max_proposers": len(proposers),
            "max_judges": 1,
            "max_rounds": 1,
            "timeout_seconds": _int_field(form, "timeout_seconds", default_timeout_seconds),
            "proposer_skills": proposer_skills,
            "selection": {
                "mode": "manual",
                "allow_substitution": False,
                "proposer_count": len(proposers),
                "proposers": [item.model_dump(mode="json") for item in proposers],
                "arbiter": arbiter.model_dump(mode="json"),
            },
        }
        model_requirements = {
            "fallback_allowed": fallback_allowed,
            "cloud_allowed": cloud_allowed,
            "allowed_providers": sorted({item.provider for item in selected_models}),
            "max_cost_usd": _optional_float(form, "max_cost_usd"),
        }
    elif strategy == "agent":
        target = _parse_model_reference(form.get("agent_model", ""))
        _ensure_cloud_allowed([target], cloud_allowed)
        skills = [
            name for name, field in (
                ("web_search", "agent_skill_web_search"),
                ("fetch_url", "agent_skill_fetch_url"),
                ("calculator", "agent_skill_calculator"),
                ("current_datetime", "agent_skill_current_datetime"),
                ("run_code", "agent_skill_run_code"),
            )
            if _checked(form, field)
        ]
        if not skills:
            raise PromptTesterError("El agente necesita al menos una skill activa.")
        execution = {
            "strategy": "agent",
            "preset": "fast",
            "scheduling": "sequential",
            "timeout_seconds": _int_field(form, "timeout_seconds", default_timeout_seconds),
            "agent": {
                "skills": skills,
                "max_iterations": _int_range_field(form, "agent_max_iterations", minimum=1, maximum=20),
            },
        }
        model_requirements = {
            "preferred_model": target.model,
            "target_model": target.model_dump(mode="json"),
            "fallback_allowed": fallback_allowed,
            "cloud_allowed": cloud_allowed,
            "allowed_providers": [target.provider],
            "max_cost_usd": _optional_float(form, "max_cost_usd"),
        }
    elif strategy == "auto":
        # El broker elige: sin modelo, sin lista de proveedores y sin preset.
        # La frontera de datos sale solo de la clasificación, como en el API;
        # el contrato acota por su cuenta las skills por defecto si es local.
        execution = {
            "strategy": "auto",
            "timeout_seconds": _int_field(form, "timeout_seconds", default_timeout_seconds),
            "long_context": "map_reduce" if _checked(form, "long_context_map_reduce") else "fail",
        }
        model_requirements = {
            "fallback_allowed": fallback_allowed,
            "cloud_allowed": cloud_allowed,
            "max_cost_usd": _optional_float(form, "max_cost_usd"),
        }
    else:
        raise PromptTesterError("Estrategia no soportada.")

    # Adjuntos: casillas attach_file_<file_id> con los ficheros ya ingeridos
    # (el patrón indexado sobrevive al aplanado del formulario urlencoded).
    attachments = [
        {"type": "broker_file", "metadata": {"file_id": key[len("attach_file_"):]}}
        for key in sorted(form)
        if key.startswith("attach_file_") and form.get(key)
    ]

    return TaskCreateRequest.model_validate({
        "idempotency_key": f"prompt-tester:{uuid4().hex}",
        "request_id": f"prompt-tester-{uuid4().hex[:12]}",
        "prompt_compression": prompt_compression or None,
        "content": {
            "prompt": prompt,
            "attachments": attachments,
            "metadata": {
                "origin": "prompt_tester",
                "input_mode": input_mode,
            },
        },
        "output": output,
        "generation": {
            "temperature": _float_field(form, "temperature", 0.3),
            "max_output_tokens": _int_field(form, "max_output_tokens", 4000),
        },
        "model_requirements": model_requirements,
        "execution": execution,
        "risk": {
            "data_classification": classification.value,
            "human_review_required": False,
        },
        "priority": _int_field(form, "priority", 100),
        "exclude_from_model_learning": _checked(form, "exclude_from_model_learning"),
    })


def _prompt_tester_impact(payload: TaskCreateRequest) -> dict[str, Any]:
    data = payload.model_dump(mode="json")
    execution = data.get("execution") or {}
    model_requirements = data.get("model_requirements") or {}
    generation = data.get("generation") or {}
    strategy = execution.get("strategy", "single")
    preset = execution.get("preset", "fast")
    if strategy == "mixture_of_agents":
        selection = execution.get("selection") if isinstance(execution.get("selection"), dict) else {}
        proposers = selection.get("proposers") if isinstance(selection.get("proposers"), list) else []
        expected_invocations = len(proposers) + int(execution.get("max_judges") or 1)
        selected_models = proposers + ([selection.get("arbiter")] if selection.get("arbiter") else [])
    elif strategy == "agent":
        agent = execution.get("agent") if isinstance(execution.get("agent"), dict) else {}
        expected_invocations = int(agent.get("max_iterations") or 1)
        selected_models = [model_requirements.get("target_model")]
    else:
        expected_invocations = 1
        selected_models = [model_requirements.get("target_model")]
    selected_models = [item for item in selected_models if isinstance(item, dict)]
    cloud_models = [
        f"{item.get('provider')}/{item.get('deployment')}/{item.get('model')}"
        for item in selected_models
        if str(item.get("deployment") or "").lower() == "cloud"
    ]
    return {
        "strategy": f"{strategy}/{preset}",
        "expected_invocations": expected_invocations,
        "scheduling": execution.get("scheduling", "sequential"),
        "timeout_seconds": execution.get("timeout_seconds"),
        "max_output_tokens": generation.get("max_output_tokens"),
        "cloud_allowed": bool(model_requirements.get("cloud_allowed")),
        "fallback_allowed": bool(model_requirements.get("fallback_allowed")),
        "cloud_models": cloud_models,
    }


def _prompt_tester_selected_models(payload: TaskCreateRequest) -> list[dict[str, Any]]:
    """Referencias de modelo (dicts provider/deployment/model) que ejecutará la tarea."""
    data = payload.model_dump(mode="json")
    execution = data.get("execution") or {}
    if execution.get("strategy") == "mixture_of_agents":
        selection = execution.get("selection") if isinstance(execution.get("selection"), dict) else {}
        proposers = selection.get("proposers") if isinstance(selection.get("proposers"), list) else []
        selected = list(proposers) + ([selection.get("arbiter")] if selection.get("arbiter") else [])
    else:
        model_requirements = data.get("model_requirements") or {}
        selected = [model_requirements.get("target_model")]
    return [item for item in selected if isinstance(item, dict)]


def _model_tools_unsupported(reference: ModelReference, catalog: list[dict[str, Any]]) -> bool:
    """True solo si el sondeo/runtime/catálogo verificó que NO soporta tools.
    'Sin verificar' devuelve False: no hay evidencia de fallo, se deja intentar."""
    entry = next(
        (
            item for item in catalog
            if str(item.get("name")) == reference.model
            and str(item.get("provider") or "").lower() == reference.provider.lower()
        ),
        None,
    )
    if entry is None:
        return False
    features = entry.get("features") or {}
    catalog_info = entry.get("catalog") or {}
    tools_support = features.get("tools")
    if tools_support is None and isinstance(catalog_info.get("tools"), bool):
        tools_support = catalog_info.get("tools")
    return tools_support is False


def _prompt_tester_agent_precheck(payload: TaskCreateRequest, catalog: list[dict[str, Any]]) -> None:
    """Rechaza antes de encolar tareas cuyo modelo con tools requeridas no las
    soporte (estrategia agent, o proponentes de mixture con skills)."""
    strategy = payload.execution.strategy.value
    if strategy == "agent":
        target = payload.model_requirements.target_model
        if target is not None and _model_tools_unsupported(target, catalog):
            raise PromptTesterError(
                f"El modelo {target.provider}/{target.model} no soporta tools (function calling); "
                "elige otro modelo con tools o usa la estrategia Modelo único."
            )
    elif strategy == "mixture_of_agents" and payload.execution.proposer_skills:
        selection = payload.execution.selection
        for proposer in selection.proposers:
            if _model_tools_unsupported(proposer, catalog):
                raise PromptTesterError(
                    f"El proponente {proposer.provider}/{proposer.model} no soporta tools; "
                    "elige proponentes con tools o desactiva las herramientas de los proponentes."
                )


def _prompt_tester_feature_warnings(
    payload: TaskCreateRequest,
    catalog: list[dict[str, Any]],
) -> list[str]:
    """Avisos no bloqueantes: la petición exige una capacidad que el sondeo
    verificó como no soportada en algún modelo seleccionado. Sin sondeo
    (clave ausente en features) no se avisa: solo cuenta el negativo probado."""
    if payload.output.format != OutputFormat.json:
        return []
    entries = {
        (str(item.get("provider") or "").lower(), str(item.get("name") or "")): item
        for item in catalog
    }
    warnings: list[str] = []
    seen: set[str] = set()
    for item in _prompt_tester_selected_models(payload):
        label = f"{item.get('provider')}/{item.get('model')}"
        if label in seen:
            continue
        entry = entries.get((str(item.get("provider") or "").lower(), str(item.get("model") or "")))
        features = (entry or {}).get("features") or {}
        if features.get("json_mode") is False:
            seen.add(label)
            warnings.append(
                f"El modelo {label} no superó el sondeo de JSON estructurado: "
                "la salida JSON puede llegar como texto plano o fallar."
            )
    return warnings


def _parse_proposers(form: dict[str, str]) -> list[ModelReference]:
    proposers: list[ModelReference] = []
    for index in range(1, 6):
        raw = form.get(f"proposer_model_{index}", "")
        if not raw:
            continue
        role = form.get(f"proposer_role_{index}", "").strip() or f"proposer_{index}"
        proposers.append(_parse_model_reference(raw).model_copy(update={"role": role}))
    if not proposers:
        raise PromptTesterError("Selecciona al menos un proponente.")
    return proposers


def _parse_model_reference(raw: str) -> ModelReference:
    if not raw:
        raise PromptTesterError("Selecciona un modelo del catálogo.")
    try:
        payload = json.loads(raw)
        return ModelReference(
            provider=payload["provider"],
            deployment=payload["deployment"],
            model=payload["model"],
        )
    except (KeyError, TypeError, json.JSONDecodeError, ValidationError) as error:
        raise PromptTesterError("Referencia de modelo inválida.") from error


def _ensure_cloud_allowed(models: list[ModelReference], cloud_allowed: bool) -> None:
    if cloud_allowed:
        return
    blocked = [
        f"{item.provider}/{item.deployment}/{item.model}"
        for item in models
        if not is_local_deployment(item.deployment)
    ]
    if blocked:
        raise PromptTesterError(
            "Esta clasificación de datos no permite salir de la máquina: "
            "cambia Clasificación de datos o selecciona solo modelos locales: "
            + ", ".join(blocked)
        )


def _checked(form: dict[str, str], key: str) -> bool:
    return form.get(key) in {"1", "true", "on", "yes"}


def _pattern_lines(form: dict[str, str], key: str) -> list[str]:
    """Patrones fnmatch escritos uno por línea en un textarea. Un textarea
    vacío significa "sin patrones", no "deja los de antes": vaciar la lista es
    una decisión legítima del usuario y debe poder tomarse desde el panel."""
    raw = form.get(key, "")
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _csv_list(form: dict[str, str], key: str) -> list[str]:
    """Lista separada por comas. Vacío devuelve [] para que el llamante decida
    si eso significa «sin valores» o «conserva los de antes»."""
    raw = form.get(key, "")
    return [part.strip() for part in raw.replace("\n", ",").split(",") if part.strip()]


def _int_field(form: dict[str, str], key: str, default: int) -> int:
    raw = form.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as error:
        raise PromptTesterError(f"{_field_label(key)} debe ser un número entero.") from error


def _int_range_field(form: dict[str, str], key: str, *, minimum: int, maximum: int) -> int:
    value = _int_field(form, key, minimum)
    if value < minimum or value > maximum:
        raise PromptTesterError(f"{_field_label(key)} debe estar entre {minimum} y {maximum}.")
    return value


def _float_field(form: dict[str, str], key: str, default: float) -> float:
    raw = form.get(key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as error:
        raise PromptTesterError(f"{_field_label(key)} debe ser un número.") from error


def _float_range_field(form: dict[str, str], key: str, *, minimum: float, maximum: float) -> float:
    value = _float_field(form, key, minimum)
    if value < minimum or value > maximum:
        raise PromptTesterError(f"{_field_label(key)} debe estar entre {minimum:g} y {maximum:g}.")
    return value


def _auto_or_int_field(form: dict[str, str], key: str, *, minimum: int, maximum: int) -> int | str:
    raw = form.get(key, "").strip().lower()
    if not raw or raw == "auto":
        return "auto"
    try:
        value = int(raw)
    except ValueError as error:
        raise PromptTesterError(f"{_field_label(key)} debe ser 'auto' o un número entero.") from error
    if value < minimum or value > maximum:
        raise PromptTesterError(f"{_field_label(key)} debe ser 'auto' o estar entre {minimum} y {maximum}.")
    return value


def _optional_float(form: dict[str, str], key: str) -> float | None:
    raw = form.get(key, "").strip()
    if not raw:
        return None
    return _float_field(form, key, 0.0)


def _optional_float_range(
    form: dict[str, str], key: str, *, minimum: float, maximum: float
) -> float | None:
    """Como _float_range_field pero el vacío es un valor: "no aplica"."""
    if not form.get(key, "").strip():
        return None
    return _float_range_field(form, key, minimum=minimum, maximum=maximum)


def _validation_messages(error: ValidationError) -> list[str]:
    """Traduce errores de Pydantic al vocabulario del panel.

    La ruta que emite Pydantic (`strategy_router.learning_min_cases`) no es un
    nombre que el usuario haya visto nunca. Cuando corresponde a un campo del
    formulario se sustituye por su etiqueta y su sección; si no —validadores de
    modelo, listas de proveedores— se conserva la ruta como única pista útil.
    """
    messages = []
    for item in error.errors():
        parts = [str(part) for part in item.get("loc", ())]
        label = next(
            (_field_label(name) for name in ("_".join(parts), parts[-1] if parts else "")
             if name in CONFIG_FIELD_LABELS),
            None,
        )
        prefix = label or f"{'.'.join(parts)}:"
        messages.append(f"{prefix} {item.get('msg')}")
    return messages


