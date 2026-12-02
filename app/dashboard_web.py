from __future__ import annotations

import hashlib
import logging
import math
import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, TypeGuard
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.admin_auth import (
    ADMIN_COOKIE_NAME,
    ADMIN_SESSION_SECONDS,
    AdminTokenLookupError,
    LoginThrottle,
    admin_cookie_value,
    resolve_admin_token,
    verify_admin_access,
)
from app.config import (
    TASK_AFFINITY_TYPES,
    BrokerConfig,
    OpenAICompatibleProviderConfig,
    TaskAffinityConfig,
    local_memory_budget_gb,
    local_memory_pool,
    save_config,
)
from app.coordinator import ConsensusCoordinator
from app.dashboard import DashboardQueryRepository, lane_capacities
from app.dashboard_filters import bytes_size, register_filters
from app.dashboard_forms import (
    PromptTesterError,
    _apply_config_update,
    _apply_probe_results,
    _build_dashboard_config,
    _build_prompt_tester_request,
    _config_review_items,
    _find_custom_provider,
    _prompt_tester_agent_precheck,
    _prompt_tester_defaults,
    _prompt_tester_feature_warnings,
    _prompt_tester_impact,
    _validation_messages,
    custom_provider_credential_sources,
)
from app.ingestion.detection import ALLOWED_FORMATS
from app.ingestion.service import (
    IMAGE_MEDIA_TYPES,
    AttachmentError,
    FileBusy,
    stream_upload_to_temp,
)
from app.model_references import deletion_footprint, deletion_warnings
from app.model_stats import load_model_stats
from app.model_timing import estimate_seconds
from app.prompt_compressor import PromptCompressor
from app.providers import OpenAICompatibleProvider, ProviderError
from app.providers.routing import task_affinity_excluded, task_affinity_patterns
from app.repository import IdempotencyConflict, QueueFull, TaskRepository, request_lane
from app.residency import build_report, local_openai_provider_roots, ollama_log_applies
from app.resource_scheduler import ResourceScheduler
from app.routing_report import (
    INTERPRETATION_REQUEST_PREFIX,
    PdfUnavailable,
    build_report_charts,
    failure_breakdown,
    interpretation_html,
    interpretation_prompt,
    interpretation_request_payload,
    latency_profile,
    render_pdf,
    report_narrative,
    report_summary,
    routing_activity,
    strategy_totals,
    unsupported_numbers,
    worst_day_detail,
    worst_failure_day,
)
from app.schemas import (
    TERMINAL_STATUSES,
    DashboardInvocationItem,
    DashboardResourcesResponse,
    DashboardTaskDetail,
    HealthResponse,
    InferenceKind,
    ResidencyReport,
    TaskCreateRequest,
    TaskKind,
    TaskStatus,
)
from app.strategy_router import describe_bucket, heuristic_for_bucket, recommend_from_cases

# Lo que el panel enseña como "cola": la que nunca ha corrido y las dos que
# cedieron el turno esperando algo —memoria o las tareas de las que dependen—.
# Ocultar cualquiera de las dos deja tareas vivas fuera de la vista, sin forma
# de verlas ni de cancelarlas: es literalmente lo que pasaba con
# `waiting_for_dependencies`, invisible en cola, resumen e histórico a la vez.
PENDING_TASK_STATUSES = (
    TaskStatus.queued,
    TaskStatus.waiting_for_memory,
    TaskStatus.waiting_for_dependencies,
)

# Tope de ids que acepta una cancelación en bloque. No es una regla de negocio:
# es el guardarraíl de un cuerpo POST que llega por la red. El panel nunca pinta
# más de 50 filas, y para "todas" existe el alcance `pending`, que resuelve la
# lista en el servidor.
BULK_CANCEL_MAX_IDS = 1000

TEMPLATES_ROOT = Path(__file__).parent / "templates"
CSRF_COOKIE_NAME = "ai_broker_dashboard_csrf"
CSRF_COOKIE_MAX_AGE_SECONDS = 60 * 60 * 8
templates = Jinja2Templates(directory=TEMPLATES_ROOT)
register_filters(templates.env)


def _asset_version() -> str:
    """Huella de los estáticos para romper la caché del navegador.

    Sin esto, un dashboard.js corregido no llega al usuario hasta que acierta
    con un Ctrl+F5: el navegador reutiliza el suyo y el panel sigue con los
    fallos ya arreglados en disco, sin señal de que está ejecutando otra
    versión que la del servidor.
    """
    digest = hashlib.sha256()
    for name in ("dashboard.js", "dashboard.css"):
        try:
            digest.update((Path(__file__).parent / "static" / name).read_bytes())
        except OSError:
            digest.update(name.encode())
    return digest.hexdigest()[:12]


templates.env.globals["asset_version"] = _asset_version()

logger = logging.getLogger("ai_broker.dashboard")

PROBE_PROGRESS: dict[str, dict[str, Any]] = {}
PROBE_PROGRESS_TTL_SECONDS = 60 * 60


def _log_config_rejected(action: str, errors: list[str]) -> None:
    """Deja en el log por qué se rechazó un guardado.

    El motivo viaja dentro del HTML de respuesta, que es donde el usuario
    debería verlo; pero si su navegador ejecuta un JS antiguo que se lo come,
    el rechazo queda indistinguible de un guardado bueno —mismo 200— y no hay
    forma de diagnosticarlo desde el servidor.
    """
    # El motivo va también en el mensaje: es lo único que sobrevive con
    # cualquier formateador, y pasa por el redactor de secretos.
    logger.warning(
        "config.rejected (%s): %s", action, "; ".join(errors),
        extra={"event": "config.rejected", "action": action, "errors": errors},
    )


def _purge_stale_probe_progress(now: datetime) -> None:
    """El progreso de sondeos vive en memoria de proceso y nadie lo consulta
    pasada la tanda: sin purga, cada sondeo dejaría su entrada para siempre
    en un servidor que corre semanas."""
    for key in list(PROBE_PROGRESS):
        raw = PROBE_PROGRESS[key].get("updated_at")
        try:
            updated = datetime.fromisoformat(raw) if raw else None
        except (TypeError, ValueError):
            updated = None
        if updated is None or (now - updated).total_seconds() > PROBE_PROGRESS_TTL_SECONDS:
            PROBE_PROGRESS.pop(key, None)


def create_dashboard_router(
    *,
    queries: DashboardQueryRepository,
    repository: TaskRepository,
    coordinator: ConsensusCoordinator,
    provider,
    scheduler: ResourceScheduler,
    config: BrokerConfig,
    config_path: Path,
    health_loader: Callable[[], Awaitable[HealthResponse]],
    ingestion=None,
) -> APIRouter:
    login_throttle = LoginThrottle()

    def _require_dashboard_access(request: Request) -> None:
        """Guard único de todo el panel salvo el login: las vistas muestran
        prompts y resultados completos, así que exigen la misma credencial que
        las mutaciones. Las páginas HTML redirigen al login (el cliente es un
        navegador); fragmentos HTMX, progreso de probes y acciones POST
        responden 403 porque solo se invocan desde una página ya autenticada."""
        try:
            verify_admin_access(request, config)
        except HTTPException as error:
            is_page = request.method == "GET" and not (
                request.url.path.startswith("/dashboard/fragments")
                or request.url.path.startswith("/dashboard/actions")
            )
            if is_page:
                # Se recuerda adónde iba: sin esto, abrir un enlace a una tarea
                # con la sesión caducada acababa en el Resumen tras el login.
                target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
                location = "/dashboard/login"
                if target != "/dashboard":
                    location += "?" + urlencode({"next": target})
                raise HTTPException(status_code=303, headers={"Location": location}) from None
            raise error
        # Sesión deslizante: si la petición trae la cookie admin, se anota una
        # renovación que _template_response reemite con timestamp fresco. Así
        # una sesión en uso no caduca a las 8 horas de la firma original y no
        # se pierde el contenido de un formulario largo contra un 403.
        if request.cookies.get(ADMIN_COOKIE_NAME):
            try:
                token = resolve_admin_token(config)
            except AdminTokenLookupError:
                token = None
            if token:
                request.state.admin_cookie_renewal = admin_cookie_value(token)

    public = APIRouter()
    # Todo el panel salvo el login exige credencial por construcción: una ruta
    # nueva registrada en `protected` queda cubierta sin ningún guard manual
    # (antes cada vista llevaba su verify_admin_access a mano y era fácil
    # olvidarlo al añadir rutas).
    protected = APIRouter(dependencies=[Depends(_require_dashboard_access)])

    async def resources() -> DashboardResourcesResponse:
        return await load_dashboard_resources(provider, scheduler, config)

    async def residency() -> ResidencyReport:
        return await load_dashboard_residency(provider, config)

    async def models() -> tuple[list[dict[str, Any]], str | None]:
        try:
            return await provider.models(), None
        except ProviderError as error:
            return [], f"{error.code}: catálogo no disponible"

    def _config_fingerprint() -> str:
        """Huella del YAML en disco: viaja oculta en el formulario de config
        para detectar que otra pestaña (u otro proceso) guardó entre medias."""
        try:
            return hashlib.sha256(config_path.read_bytes()).hexdigest()[:16]
        except OSError:
            return "missing"

    def _config_conflict_error(form: dict[str, str]) -> str | None:
        supplied = form.get("config_fingerprint", "").strip()
        if not supplied or supplied == _config_fingerprint():
            return None
        return (
            "La configuración cambió después de abrir este formulario (otra "
            "pestaña u otro proceso la guardó). No se ha guardado nada para no "
            "pisar esos cambios: recarga la página (F5) y aplica los tuyos "
            "sobre la versión actual."
        )

    def _config_page_context(
        *,
        cfg: BrokerConfig | None = None,
        config_saved: bool = False,
        config_errors: list[str] | None = None,
        # El panel de errores lo comparten guardar, validar y sondear. Con un
        # título fijo, un sondeo fallido anunciaba "no se ha guardado la
        # configuración" a quien acababa de guardarla bien, y el mensaje real
        # quedaba desmentido por su propia cabecera.
        config_error_title: str = "No se ha guardado la configuración",
        config_review: list[dict[str, str]] | None = None,
        probe_notice: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return {
            "config": cfg if cfg is not None else config,
            "config_saved": config_saved,
            "probe_notice": probe_notice,
            "config_errors": config_errors or [],
            "config_error_title": config_error_title,
            "config_review": config_review if config_review is not None else [],
            "config_fingerprint": _config_fingerprint(),
            "provider_credentials": custom_provider_credential_sources(
                cfg if cfg is not None else config
            ),
            "nav_active": "configuracion",
        }

    @protected.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request):
        context: dict[str, Any] = {
            "summary": queries.summary(window_hours=24, lane_capacities=lane_capacities(config)),
            "lanes": queries.lanes_view(config),
            "active": queries.active_task_detail(),
            "embedding_lane": queries.embedding_lane_view(config),
            "health": await health_loader(),
            "resources": await resources(),
            "residency": await residency(),
            "waiting": queries.waiting_for_client(),
            "nav_active": "resumen",
        }
        return _template_response(request, "dashboard.html", context)

    @protected.get("/dashboard/tasks", response_class=HTMLResponse)
    async def tasks_page(request: Request):
        return _template_response(
            request,
            "tasks.html",
            {
                "lanes": queries.lanes_view(config),
                "queue": queries.list_tasks(page=1, page_size=50, status=PENDING_TASK_STATUSES, origin=None),
                "history": queries.list_terminal_tasks(page_size=20),
                "waiting": queries.waiting_for_client(),
                "nav_active": "tareas",
            },
        )

    def _history_context(params: dict[str, Any], *, with_options: bool = True) -> dict[str, Any]:
        """Filtros ya validados más la página que producen.

        Compartido por la página y el fragmento HTMX para que el resultado no
        pueda depender de por dónde se entró. `with_options` distingue los dos:
        los desplegables solo los pinta la página, y recalcularlos en cada
        filtrado es leer el histórico entero para nada."""
        def enum_or_none(factory, raw: str | None):
            # Un valor inventado en la query string no puede tumbar la página:
            # se ignora el filtro y se enseña el histórico completo.
            try:
                return factory(raw) if raw else None
            except ValueError:
                return None

        def date_or_none(raw: str | None):
            try:
                return datetime.fromisoformat(raw) if raw else None
            except ValueError:
                return None

        excluded_raw = str(params.get("excluded") or "")
        filters = {
            "status": enum_or_none(TaskStatus, params.get("status")),
            "kind": enum_or_none(TaskKind, params.get("kind")),
            "provider": (params.get("provider") or "").strip() or None,
            "model": (params.get("model") or "").strip() or None,
            "origin": (params.get("origin") or "").strip() or None,
            "group": (params.get("group") or "").strip() or None,
            "search": (params.get("search") or "").strip() or None,
            "since": date_or_none(params.get("since")),
            "until": date_or_none(params.get("until")),
            "excluded": {"si": True, "no": False}.get(excluded_raw),
        }
        try:
            page = max(1, int(params.get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = min(200, max(10, int(params.get("page_size") or 50)))
        except (TypeError, ValueError):
            page_size = 50
        history = queries.list_history(page=page, page_size=page_size, **filters)
        # La query string sin `page`, para que los enlaces de paginación
        # conserven los filtros sin arrastrar la página anterior.
        kept = {
            key: str(params.get(key))
            for key in ("status", "kind", "provider", "model", "origin", "group", "search",
                        "since", "until", "excluded", "page_size")
            if params.get(key)
        }
        return {
            "history": history,
            "options": queries.history_options() if with_options else None,
            "form": {key: str(params.get(key) or "") for key in (
                "status", "kind", "provider", "model", "origin", "group", "search",
                "since", "until", "excluded", "page_size",
            )},
            "query": urlencode(kept),
            "nav_active": "historico",
        }

    @protected.get("/dashboard/history", response_class=HTMLResponse)
    async def history_page(request: Request):
        return _template_response(
            request, "task_history.html", _history_context(dict(request.query_params)),
        )

    @protected.get("/dashboard/fragments/task-history", response_class=HTMLResponse)
    async def task_history_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/task_history.html",
            context=_history_context(dict(request.query_params), with_options=False),
        )

    @protected.get("/dashboard/config", response_class=HTMLResponse)
    async def config_page(
        request: Request,
        config_saved: bool = False,
        probe_provider: str | None = None,
        probe_analyzed: int | None = None,
        probe_pending: int | None = None,
        probe_catalog: int | None = None,
        probe_stop: str | None = None,
        probe_detail: str | None = None,
        probe_rate_limited: int | None = None,
        probe_features_paused: bool = False,
    ):
        return _template_response(
            request,
            "config.html",
            _config_page_context(
                config_saved=config_saved,
                probe_notice=_probe_batch_notice(
                    probe_provider, probe_analyzed, probe_pending,
                    probe_catalog, probe_stop, probe_detail,
                    probe_rate_limited, probe_features_paused,
                ),
            ),
        )

    def _ready_file_options() -> list[dict[str, Any]]:
        """Ficheros ingeridos listos para adjuntar desde el probador."""
        if ingestion is None or not config.ingestion.enabled:
            return []
        return [
            {
                "id": record.id,
                "filename": record.filename,
                "kind": record.kind,
                "tokens_estimate": record.meta.get("tokens_estimate"),
            }
            for record in ingestion.list_files()
            if record.status == "ready"
        ]

    @protected.get("/dashboard/prompt-tester", response_class=HTMLResponse)
    async def prompt_tester(request: Request):
        catalog, catalog_error = await models()
        return _template_response(
            request,
            "prompt_tester.html",
            {
                "models": catalog,
                "catalog_error": catalog_error,
                "form": _prompt_tester_defaults(config.processing.default_task_timeout_seconds),
                "errors": [],
                "request_preview": None,
                "impact_preview": None,
                "compression_preview": None,
                "feature_warnings": [],
                "accepted": None,
                "ready_files": _ready_file_options(),
                "sandbox_enabled": config.sandbox.enabled,
                "strategy_router_enabled": config.strategy_router.enabled,
                "nav_active": "probador",
            },
        )

    @protected.get("/dashboard/models", response_class=HTMLResponse)
    async def model_dashboard(
        request: Request,
        model_probe: str | None = None,
        model_name: str | None = None,
        model_error: str | None = None,
        model_delete: str | None = None,
        model_deleted: str | None = None,
        model_freed: str | None = None,
    ):
        catalog, catalog_error = await models()
        resource_snapshot = await resources()
        return _template_response(
            request,
            "models.html",
            {
                "models": catalog,
                "catalog_error": catalog_error,
                "resources": resource_snapshot,
                "config": config,
                "model_stats": _model_dashboard_stats(catalog, resource_snapshot),
                "probeable_provider_ids": _probeable_provider_ids(config),
                "model_probe": _model_probe_notice(model_probe, model_name, model_error),
                "model_delete": _model_delete_notice(
                    model_delete, model_deleted, model_freed, model_error,
                ),
                "csrf_token": _csrf_token(request),
                "nav_active": "modelos",
            },
        )

    @protected.get("/dashboard/routing", response_class=HTMLResponse)
    async def routing_dashboard(request: Request):
        catalog, catalog_error = await models()
        return _template_response(
            request,
            "routing.html",
            {
                "router": config.strategy_router,
                "buckets": _routing_insights(repository, config),
                "model_routing": _model_routing_insights(repository, config),
                "affinity": _task_affinity_insights(catalog, config),
                "catalog_error": catalog_error,
                "nav_active": "enrutamiento",
            },
        )

    async def _routing_report_data() -> dict[str, Any]:
        """Todo lo que lleva el informe, menos lo que depende de cómo se sirve
        (HTML, descarga o PDF). Lo comparten el informe y la petición de
        interpretación, para que el modelo lea exactamente las mismas cifras."""
        catalog, catalog_error = await models()
        buckets = _routing_insights(repository, config)
        model_routing = _model_routing_insights(repository, config)
        affinity = _task_affinity_insights(catalog, config)
        window_days = config.routing.stats_window_days
        activity = routing_activity(repository.db, window_days=window_days)
        for day in activity:
            day["label"] = datetime.fromisoformat(day["day"]).strftime("%d/%m/%Y")
        strategies = strategy_totals(buckets)
        profile = latency_profile(repository.db, window_days=window_days)
        for group in model_routing["groups"]:
            for row in group["rows"]:
                key = (row["provider"], row["deployment"], row["model"], group["task_type"])
                row.update(profile.get(key, {"p50_ms": None, "p95_ms": None, "cold_starts": 0, "warm_starts": 0}))
            group["has_cost"] = any(row["avg_cost_usd"] for row in group["rows"])
        failures = failure_breakdown(repository.db, window_days=window_days)
        worst = worst_failure_day(activity)
        summary = report_summary(buckets, model_routing, activity)
        narrative = report_narrative(
            summary=summary, activity=activity, buckets=buckets, strategies=strategies,
            model_routing=model_routing, failures=failures, affinity=affinity,
            router=config.strategy_router,
            worst_day=worst_day_detail(repository.db, worst["day"]) if worst else None,
        )
        return {
            "router": config.strategy_router,
            "buckets": buckets,
            "model_routing": model_routing,
            "affinity": affinity,
            "catalog_error": catalog_error,
            "activity": activity,
            "strategies": strategies,
            "summary": summary,
            "failures": failures,
            "narrative": narrative,
            "charts": build_report_charts(
                buckets, model_routing, affinity, activity, strategies, failures,
            ),
        }

    def _interpretation_view(task_id: str | None) -> dict[str, Any] | None:
        """La interpretación pedida para este informe, si se pidió. Solo se
        acepta una tarea creada para eso (request_id con el prefijo): el
        parámetro viene en la URL y no puede servir para leer el resultado de
        cualquier otra tarea del broker."""
        if not task_id:
            return None
        try:
            task = repository.get_task(task_id)
        except KeyError:
            return {"ready": False, "message": "La interpretación pedida ya no existe."}
        if not (task.request_id or "").startswith(INTERPRETATION_REQUEST_PREFIX):
            return {"ready": False, "message": "Esa tarea no es una interpretación del informe."}
        if task.status != TaskStatus.completed:
            if task.status in TERMINAL_STATUSES:
                code = (task.error or {}).get("code") or task.status.value
                return {"ready": False, "message": f"El modelo no pudo escribir la interpretación ({code})."}
            return {"ready": False, "message": "La interpretación aún no estaba lista al generar el informe."}
        result = task.result or {}
        text = str(result.get("assistant_content") or result.get("result_markdown") or "").strip()
        if not text:
            return {"ready": False, "message": "El modelo terminó sin escribir texto."}
        used = result.get("model_used") or {}
        try:
            data = repository.get_task_request(task_id).content.prompt or ""
        except KeyError:
            data = ""
        return {
            "ready": True,
            "html": interpretation_html(text),
            "unsupported": unsupported_numbers(text, data) if data else [],
            "model": f"{used.get('provider', '?')}/{used.get('model', '?')}",
            "written_at": task.updated_at.astimezone().strftime("%d/%m/%Y %H:%M"),
        }

    @protected.get("/dashboard/routing/report")
    async def routing_report(
        request: Request,
        download: bool = False,
        format: Literal["html", "pdf"] = "html",
        interpretation: str | None = None,
    ):
        data = await _routing_report_data()
        now = datetime.now().astimezone()
        context = {
            **data,
            "interpretation": _interpretation_view(interpretation),
            "generated_at_label": now.strftime("%d/%m/%Y %H:%M"),
        }
        if format == "pdf":
            html = templates.get_template("routing_report.html").render(
                {**context, "downloaded": True, "script_nonce": "", "pdf": True},
            )
            try:
                pdf = await run_in_threadpool(render_pdf, html)
            except PdfUnavailable as error:
                logger.warning("routing_report.pdf_unavailable", extra={"error": str(error)})
                return PlainTextResponse(f"No se ha podido generar el PDF: {error}", status_code=503)
            filename = f"informe-enrutamiento-{now:%Y%m%d-%H%M}.pdf"
            return Response(
                pdf, media_type="application/pdf",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        # Nonce propio: la CSP global prohíbe scripts en línea y el informe
        # necesita uno (el botón de imprimir) sin depender de /static, porque el
        # fichero descargado se abre sin el broker.
        nonce = secrets.token_urlsafe(16)
        response = _template_response(
            request, "routing_report.html",
            {**context, "downloaded": download, "script_nonce": nonce, "pdf": False},
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; "
            f"script-src 'nonce-{nonce}'; "
            "style-src 'unsafe-inline'; "
            "img-src 'self' data:; "
            "base-uri 'none'; "
            "form-action 'none'; "
            "frame-ancestors 'none'"
        )
        if download:
            filename = f"informe-enrutamiento-{now:%Y%m%d-%H%M}.html"
            response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @protected.post("/dashboard/routing/report/interpretation")
    async def request_routing_interpretation(request: Request):
        """Encola la interpretación con IA. Va por la cola normal del broker
        (con prioridad alta) y no en línea con la petición HTTP: un modelo
        local puede tardar minutos y el navegador no tiene por qué esperar
        con la conexión abierta."""
        _verify_dashboard_mutation(request)
        data = await _routing_report_data()
        prompt = interpretation_prompt(
            summary=data["summary"], narrative=data["narrative"],
            model_routing=data["model_routing"], failures=data["failures"],
            strategies=data["strategies"],
        )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + f".{secrets.token_hex(3)}"
        payload = TaskCreateRequest.model_validate(interpretation_request_payload(
            prompt, stamp=stamp, timeout_seconds=config.processing.default_task_timeout_seconds,
        ))
        try:
            task, created = repository.create_task(
                payload,
                queue_max_size=config.processing.queue_max_size,
                kind=request_lane(payload, config),
            )
        except QueueFull:
            return JSONResponse({"error": "La cola del broker está llena; prueba más tarde."}, status_code=503)
        if created:
            coordinator.initialize_run(task.task_id, payload)
        return JSONResponse({"task_id": task.task_id})

    @protected.get("/dashboard/routing/report/interpretation/{task_id}")
    async def routing_interpretation_status(task_id: str):
        try:
            task = repository.get_task(task_id)
        except KeyError:
            return JSONResponse({"error": "La tarea no existe."}, status_code=404)
        if not (task.request_id or "").startswith(INTERPRETATION_REQUEST_PREFIX):
            return JSONResponse({"error": "Esa tarea no es una interpretación del informe."}, status_code=404)
        done = task.status in TERMINAL_STATUSES
        error = None
        if done and task.status != TaskStatus.completed:
            error = (task.error or {}).get("message") or (task.error or {}).get("code") or task.status.value
        position = None
        if task.status == TaskStatus.queued:
            row = repository.db.query_one(
                "SELECT COUNT(*) AS n FROM tasks WHERE status = 'queued' AND kind = ? "
                "AND (queue_position < (SELECT queue_position FROM tasks WHERE id = ?))",
                (task.kind.value, task_id),
            )
            position = int(row["n"]) if row is not None else None
        return JSONResponse({
            "status": task.status.value,
            "done": done,
            "ok": task.status == TaskStatus.completed,
            "error": error,
            "ahead": position,
        })

    def _file_views() -> list[dict[str, Any]]:
        if ingestion is None:
            return []
        views: list[dict[str, Any]] = []
        for record in ingestion.list_files():
            duration = record.meta.get("duration_seconds")
            views.append({
                "id": record.id,
                "filename": record.filename,
                "kind": record.kind,
                "engine": record.meta.get("engine", record.engine),
                "duration_human": _format_duration(duration) if duration else None,
                "status": record.status,
                "status_class": {
                    "ready": "badge-completed",
                    "failed": "badge-failed",
                    "converting": "badge-queued",
                }.get(record.status, "badge-neutral"),
                # Misma escala que el resto del panel: antes un fichero de
                # menos de 512 bytes salía como "0 KB", que parece vacío.
                "size_human": bytes_size(record.size_bytes),
                "tokens_estimate": record.meta.get("tokens_estimate"),
                "pages": record.meta.get("pages"),
                "error": (record.error or {}).get("message"),
                "error_code": (record.error or {}).get("code"),
                "created_at": record.created_at,
                "cloud_allowed": record.cloud_allowed,
                "data_classification": record.data_classification.value,
                "privacy_policy_known": record.privacy_policy_version > 0,
                "markdown_url": (
                    f"/dashboard/files/{record.id}/markdown"
                    if record.status == "ready" and record.markdown_path
                    else None
                ),
                # Una imagen no tiene Markdown que enseñar, así que sin esto su
                # fila no ofrecía NADA: ni ver el fichero que se acaba de subir.
                "image_url": (
                    f"/dashboard/files/{record.id}/original"
                    if record.kind == "image" and record.status == "ready"
                    else None
                ),
            })
        return views

    def _describe_images_choice(value: str | None) -> bool | None:
        """"" (heredar la configuración) | "yes" | "no" del formulario."""
        if value == "yes":
            return True
        if value == "no":
            return False
        return None

    def _files_page_context(*, upload_error: str | None = None) -> dict[str, Any]:
        return {
            "files": _file_views(),
            "ingestion_enabled": config.ingestion.enabled,
            "ingestion_config": config.ingestion,
            "formats": ALLOWED_FORMATS,
            "upload_error": upload_error,
            "images_default_on": config.ingestion.images.enabled,
            "nav_active": "ficheros",
        }

    @protected.get("/dashboard/files", response_class=HTMLResponse)
    async def files_page(request: Request):
        return _template_response(request, "files.html", _files_page_context())

    @protected.get("/dashboard/fragments/files", response_class=HTMLResponse)
    async def files_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/files_table.html",
            context={"files": _file_views()},
        )

    @protected.get("/dashboard/files/{file_id}/markdown")
    async def view_dashboard_file_markdown(request: Request, file_id: str) -> PlainTextResponse:
        if ingestion is None:
            raise HTTPException(status_code=409, detail="INGESTION_DISABLED")
        record = ingestion.get(file_id)
        if record is None:
            raise HTTPException(status_code=404, detail="FILE_NOT_FOUND")
        if record.status != "ready" or not record.markdown_path:
            raise HTTPException(status_code=409, detail="FILE_NOT_READY")
        content = Path(record.markdown_path).read_text(encoding="utf-8")
        response = PlainTextResponse(content, media_type="text/markdown; charset=utf-8")
        renewal = getattr(request.state, "admin_cookie_renewal", None)
        if renewal:
            _set_admin_cookie(response, renewal, secure=is_https(request))
        return response

    @protected.get("/dashboard/tasks/{task_id}/artifacts/{artifact_id}")
    async def view_dashboard_artifact(request: Request, task_id: str, artifact_id: str) -> FileResponse:
        """Sirve un artefacto de la tarea desde el panel.

        Existe además de la ruta de `/api/v1` porque el panel se autentica con
        su propia sesión: sin esto, ver la imagen que generó un modelo exigiría
        salir a buscar un token y montar una petición a mano, y nadie hace eso
        para mirar un PNG.
        """
        try:
            path, filename, media_type = repository.artifact_path(task_id, artifact_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="ARTIFACT_NOT_FOUND") from error
        if not path.is_file():
            # La fila existe y el fichero no: lo podó la retención, o se
            # restauró una copia de la BD sin `state/tasks`.
            raise HTTPException(status_code=410, detail="ARTIFACT_GONE")
        response = FileResponse(path, media_type=media_type)
        renewal = getattr(request.state, "admin_cookie_renewal", None)
        if renewal:
            _set_admin_cookie(response, renewal, secure=is_https(request))
        return response

    @protected.get("/dashboard/files/{file_id}/original")
    async def view_dashboard_file_original(request: Request, file_id: str) -> FileResponse:
        """El fichero tal y como se subió. Hoy solo para imágenes, que son las
        que no tienen Markdown y por tanto no tenían forma de mirarse."""
        if ingestion is None:
            raise HTTPException(status_code=409, detail="INGESTION_DISABLED")
        record = ingestion.get(file_id)
        if record is None:
            raise HTTPException(status_code=404, detail="FILE_NOT_FOUND")
        if record.kind != "image":
            raise HTTPException(status_code=409, detail="FILE_NOT_VIEWABLE")
        path = Path(record.original_path)
        if not path.is_file():
            raise HTTPException(status_code=410, detail="FILE_GONE")
        response = FileResponse(path, media_type=IMAGE_MEDIA_TYPES.get(record.extension, "application/octet-stream"))
        renewal = getattr(request.state, "admin_cookie_renewal", None)
        if renewal:
            _set_admin_cookie(response, renewal, secure=is_https(request))
        return response

    @protected.post("/dashboard/actions/files/upload", response_class=HTMLResponse)
    async def upload_dashboard_file(request: Request):
        form = await request.form()
        form_fields = {key: value for key, value in form.items() if isinstance(value, str)}
        _verify_dashboard_mutation(request, form_fields)
        if ingestion is None or not config.ingestion.enabled:
            raise HTTPException(status_code=409, detail="INGESTION_DISABLED")
        upload = form.get("file")
        if upload is None or isinstance(upload, str) or not getattr(upload, "filename", ""):
            return _template_response(
                request, "files.html", _files_page_context(upload_error="Selecciona un fichero."),
            )
        max_bytes = config.ingestion.max_file_mb * 1024 * 1024
        try:
            temp_path = await stream_upload_to_temp(upload, max_bytes, ingestion.incoming_dir)
            record, created = await run_in_threadpool(
                ingestion.store_upload_from_file,
                upload.filename or "fichero",
                temp_path,
                _describe_images_choice(form_fields.get("describe_images")),
                form_fields.get("ocr") in {"1", "true", "on", "yes"},
                form_fields.get("data_classification") or "local_only",
                form_fields.get("cloud_allowed") in {"1", "true", "on", "yes"},
            )
        except ValueError as error:  # IngestionError / UnsupportedFormat
            return _template_response(
                request, "files.html", _files_page_context(upload_error=str(error)),
            )
        ingestion.enqueue(repository, record.id)
        return RedirectResponse("/dashboard/files", status_code=303)

    @protected.post("/dashboard/actions/files/{file_id}/delete", status_code=204)
    async def delete_dashboard_file(request: Request, file_id: str) -> Response:
        _verify_dashboard_mutation(request)
        if ingestion is None:
            raise HTTPException(status_code=409, detail="INGESTION_DISABLED")
        try:
            ingestion.delete_file(file_id, repository)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="FILE_NOT_FOUND") from error
        except FileBusy as error:
            raise HTTPException(
                status_code=409, detail={"code": error.code, "message": error.message},
            ) from error
        return Response(status_code=204, headers={"HX-Trigger": "dashboard-refresh"})

    @protected.get("/dashboard/comparison", response_class=HTMLResponse)
    async def comparison(request: Request, task_id: str | None = None):
        tasks = queries.list_comparison_tasks(page_size=25)
        selected = None
        comparison_view = None
        if task_id is not None:
            try:
                selected = queries.task_detail(task_id)
            except KeyError as error:
                raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from error
            # Una conversión no tiene estrategia (execution_strategy es None):
            # tampoco es un mixture, así que cae por el mismo camino.
            if getattr(selected.task.execution_strategy, "value", None) != "mixture_of_agents":
                raise HTTPException(status_code=422, detail="TASK_IS_NOT_MIXTURE")
            comparison_view = _comparison_view(selected)
        elif tasks.items:
            selected = queries.task_detail(tasks.items[0].task_id)
            comparison_view = _comparison_view(selected)
        return _template_response(
            request,
            "comparison.html",
            {
                "tasks": tasks,
                "selected": selected,
                "comparison": comparison_view,
                "nav_active": "comparacion",
            },
        )

    def _task_detail_context(task_id: str) -> dict[str, Any]:
        try:
            detail = queries.task_detail(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from error
        return {
            "detail": detail,
            "task_result": _task_result_view(detail),
            "terminal": detail.task.status.value in {"completed", "failed", "cancelled"},
        }

    @protected.get("/dashboard/tasks/{task_id}", response_class=HTMLResponse)
    async def task_view(request: Request, task_id: str):
        return _template_response(
            request,
            "task_detail.html",
            {**_task_detail_context(task_id), "nav_active": "tareas"},
        )

    @protected.get("/dashboard/fragments/task-detail/{task_id}", response_class=HTMLResponse)
    async def task_detail_fragment(request: Request, task_id: str):
        return templates.TemplateResponse(
            request=request,
            name="fragments/task_detail_body.html",
            context=_task_detail_context(task_id),
        )

    @protected.get("/dashboard/fragments/summary", response_class=HTMLResponse)
    async def summary_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/summary.html",
            context={"summary": queries.summary(window_hours=24, lane_capacities=lane_capacities(config))},
        )

    @protected.get("/dashboard/fragments/queue", response_class=HTMLResponse)
    async def queue_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/queue.html",
            context={
                "queue": queries.list_tasks(
                    page=1,
                    page_size=50,
                    status=PENDING_TASK_STATUSES,
                    origin=None,
                )
            },
        )

    @protected.get("/dashboard/fragments/waiting-client", response_class=HTMLResponse)
    async def waiting_client_fragment(request: Request, compact: bool = False):
        return templates.TemplateResponse(
            request=request,
            name="fragments/waiting_client.html",
            context={"waiting": queries.waiting_for_client(), "compact": compact},
        )

    @protected.get("/dashboard/fragments/queue-preview", response_class=HTMLResponse)
    async def queue_preview_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/queue_preview.html",
            context={
                "queue": queries.list_tasks(
                    page=1,
                    page_size=5,
                    status=PENDING_TASK_STATUSES,
                    origin=None,
                )
            },
        )

    @protected.get("/dashboard/fragments/lanes", response_class=HTMLResponse)
    async def lanes_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/lanes.html",
            context={"lanes": queries.lanes_view(config)},
        )

    @protected.get("/dashboard/fragments/embedding-lane", response_class=HTMLResponse)
    async def embedding_lane_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/embedding_lane.html",
            context={"lane": queries.embedding_lane_view(config)},
        )

    @protected.get("/dashboard/fragments/active", response_class=HTMLResponse)
    async def active_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/active.html",
            context={"active": queries.active_task_detail()},
        )

    @protected.get("/dashboard/fragments/task-status/{task_id}", response_class=HTMLResponse)
    async def task_status_fragment(request: Request, task_id: str):
        try:
            detail = queries.task_detail(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from error
        return templates.TemplateResponse(
            request=request,
            name="fragments/task_status.html",
            context={
                "task": detail.task,
                "progress": detail.progress,
                "terminal": detail.task.status.value in {"completed", "failed", "cancelled"},
            },
        )

    @protected.get("/dashboard/fragments/health", response_class=HTMLResponse)
    async def health_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/health.html",
            context={"health": await health_loader()},
        )

    @protected.get("/dashboard/fragments/resources", response_class=HTMLResponse)
    async def resources_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/resources.html",
            context={"resources": await resources()},
        )

    @protected.get("/dashboard/fragments/residency", response_class=HTMLResponse)
    async def residency_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/residency.html",
            context={"residency": await residency()},
        )

    @protected.get("/dashboard/fragments/history", response_class=HTMLResponse)
    async def history_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/history.html",
            context={"history": queries.list_terminal_tasks(page_size=20)},
        )

    @protected.get("/dashboard/fragments/config", response_class=HTMLResponse)
    async def config_fragment(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="fragments/config.html",
            context={
                "config": config,
                "csrf_token": _csrf_token(request),
                "config_saved": False,
                "config_errors": [],
                "config_review": [],
                "config_fingerprint": _config_fingerprint(),
                "provider_credentials": custom_provider_credential_sources(config),
            },
        )

    @protected.post("/dashboard/actions/config", response_class=HTMLResponse)
    async def update_config(request: Request):
        form = await _read_urlencoded_form(request)
        _verify_dashboard_mutation(request, form)
        errors: list[str] = []
        # Validar no escribe, así que se permite sobre base obsoleta; guardar no.
        conflict = _config_conflict_error(form)
        if conflict and form.get("config_action") != "validate":
            _log_config_rejected("save", [conflict])
            return _template_response(request, "config.html", _config_page_context(config_errors=[conflict]))
        try:
            updated = _build_dashboard_config(config, form)
            if form.get("config_action") == "validate":
                return _template_response(
                    request,
                    "config.html",
                    _config_page_context(cfg=updated, config_review=_config_review_items(config, updated)),
                )
            save_config(updated, config_path)
            _apply_config_update(config, updated)
            if hasattr(provider, "reload_config"):
                await provider.reload_config(config)
        except PromptTesterError as error:
            errors.append(str(error))
        except ValidationError as error:
            errors.extend(_validation_messages(error))
        if errors:
            _log_config_rejected("save", errors)
            return _template_response(request, "config.html", _config_page_context(config_errors=errors))
        return RedirectResponse("/dashboard/config?config_saved=true", status_code=303)

    @protected.post("/dashboard/actions/providers/{provider_id}/probe", response_class=HTMLResponse)
    async def probe_provider_models(request: Request, provider_id: str):
        form = await _read_urlencoded_form(request)
        _verify_dashboard_mutation(request, form)
        errors: list[str] = []
        probe_query = ""
        progress_id = form.get("probe_progress_id", "").strip()
        if progress_id:
            _purge_stale_probe_progress(_utc_now())
            PROBE_PROGRESS[progress_id] = {
                "phase": "preparing",
                "provider_id": provider_id,
                "completed": 0,
                "total": None,
                "current_model": None,
                "last_result": None,
                "error": None,
                "updated_at": _utc_now().isoformat(),
            }
        try:
            # El sondeo también reescribe el YAML desde el formulario: mismo
            # riesgo de pisar un guardado concurrente que el botón Guardar.
            conflict = _config_conflict_error(form)
            if conflict:
                raise PromptTesterError(conflict)
            updated = _build_dashboard_config(config, form)
            provider_config = _find_custom_provider(updated, provider_id)
            if provider_config is None:
                raise PromptTesterError(f"Proveedor custom no encontrado: {provider_id}")
            if not provider_config.enabled:
                raise PromptTesterError(f"Activa el proveedor {provider_id} antes de analizarlo.")
            probe = OpenAICompatibleProvider(provider_config)
            try:
                catalog = await probe.models()

                async def update_probe_progress(payload: dict[str, Any]) -> None:
                    if not progress_id:
                        return
                    PROBE_PROGRESS[progress_id] = {
                        **PROBE_PROGRESS.get(progress_id, {}),
                        **payload,
                        "provider_id": provider_config.id,
                        "updated_at": _utc_now().isoformat(),
                    }

                results = await probe.probe_all_models(progress_callback=update_probe_progress)
                summary = probe.last_probe_run
            finally:
                await probe.close()
            _apply_probe_results(updated, provider_config.id, results, catalog)
            save_config(updated, config_path)
            _apply_config_update(config, updated)
            if hasattr(provider, "reload_config"):
                await provider.reload_config(config)
            if progress_id:
                PROBE_PROGRESS[progress_id] = {
                    **PROBE_PROGRESS.get(progress_id, {}),
                    "phase": "completed",
                    "completed": len(results),
                    "total": PROBE_PROGRESS.get(progress_id, {}).get("total", len(results)),
                    "current_model": None,
                    "error": None,
                    "summary": summary,
                    "updated_at": _utc_now().isoformat(),
                }
            probe_query = _probe_summary_query(provider_config.id, summary)
        except PromptTesterError as error:
            errors.append(str(error))
        except ProviderError as error:
            errors.append(f"{error.code}: {error}")
        except ValidationError as error:
            errors.extend(_validation_messages(error))
        if errors and progress_id:
            PROBE_PROGRESS[progress_id] = {
                **PROBE_PROGRESS.get(progress_id, {}),
                "phase": "failed",
                "error": "; ".join(errors),
                "updated_at": _utc_now().isoformat(),
            }
        if errors:
            _log_config_rejected(f"probe:{provider_id}", errors)
            return _template_response(
                request,
                "config.html",
                _config_page_context(
                    config_errors=errors,
                    config_error_title="No se ha podido analizar la compatibilidad",
                ),
            )
        return RedirectResponse(
            f"/dashboard/config?config_saved=true{probe_query}", status_code=303,
        )

    @protected.get("/dashboard/actions/providers/{provider_id}/probe/progress")
    async def probe_provider_progress(request: Request, provider_id: str, progress_id: str) -> dict[str, Any]:
        progress = PROBE_PROGRESS.get(progress_id)
        if progress is None or str(progress.get("provider_id") or "").lower() != provider_id.lower():
            return {
                "phase": "unknown",
                "provider_id": provider_id,
                "completed": 0,
                "total": None,
                "current_model": None,
                "last_result": None,
                "error": None,
                "updated_at": _utc_now().isoformat(),
            }
        return progress

    @protected.post("/dashboard/actions/models/probe", response_class=HTMLResponse)
    async def probe_single_model(request: Request):
        form = await _read_urlencoded_form(request)
        _verify_dashboard_mutation(request, form)
        provider_id = form.get("provider", "").strip()
        model_name = form.get("model", "").strip()
        query: dict[str, str] = {"model_name": model_name}
        json_response = request.headers.get("accept", "").lower().find("application/json") >= 0
        try:
            if not provider_id or not model_name:
                raise PromptTesterError("Referencia de modelo incompleta.")
            updated = config.model_copy(deep=True)
            provider_config = _find_custom_provider(updated, provider_id)
            if provider_config is None:
                raise PromptTesterError("Este modelo no admite análisis puntual desde el catálogo.")
            if not provider_config.enabled:
                raise PromptTesterError(f"Activa el proveedor {provider_id} antes de analizar modelos.")
            result, catalog = await _probe_single_custom_model(provider_config, model_name)
            _apply_probe_results(updated, provider_config.id, [result], catalog)
            save_config(updated, config_path)
            _apply_config_update(config, updated)
            if hasattr(provider, "reload_config"):
                await provider.reload_config(config)
            query["model_probe"] = str(result.get("compatibility") or "unknown")
            if json_response:
                return JSONResponse(_model_probe_payload(model_name, result))
        except PromptTesterError as error:
            query["model_probe"] = "error"
            query["model_error"] = str(error)
        except ProviderError as error:
            query["model_probe"] = "error"
            query["model_error"] = f"{error.code}: {error}"
        except ValidationError as error:
            query["model_probe"] = "error"
            query["model_error"] = "; ".join(_validation_messages(error))
        if json_response:
            return JSONResponse(
                {
                    "ok": False,
                    "model": model_name,
                    "message": query.get("model_error") or "No se ha podido comprobar el modelo.",
                },
                status_code=422,
            )
        return RedirectResponse(f"/dashboard/models?{urlencode(query)}", status_code=303)

    @protected.post("/dashboard/actions/models/delete", response_class=HTMLResponse)
    async def delete_local_model(request: Request):
        """Borra del disco un modelo local, en dos pasos.

        El primer POST no borra: devuelve la confirmación con el nombre y el
        tamaño que se va a liberar. Solo el segundo, que llega con
        `confirm=<nombre>`, ejecuta el borrado. Se hace así y no con un
        `confirm()` del navegador por dos motivos: el diálogo nativo no puede
        decir cuánto ocupa lo que vas a perder, y se puede tener silenciado.

        Es la única acción irreversible del panel. Un modelo borrado hay que
        volver a descargarlo entero.
        """
        form = await _read_urlencoded_form(request)
        _verify_dashboard_mutation(request, form)
        provider_id = form.get("provider", "").strip()
        model_name = form.get("model", "").strip()
        confirmed = form.get("confirm", "").strip()
        query: dict[str, str] = {}
        if not provider_id or not model_name:
            query["model_delete"] = "error"
            query["model_error"] = "Referencia de modelo incompleta."
            return RedirectResponse(f"/dashboard/models?{urlencode(query)}", status_code=303)

        if confirmed != model_name:
            # Paso 1: se pinta la confirmación en la propia fila.
            catalog, _ = await models()
            footprint = deletion_footprint(catalog, provider_id, model_name)
            return templates.TemplateResponse(
                request=request,
                name="fragments/model_delete_confirm.html",
                context={
                    "provider": provider_id,
                    "model": model_name,
                    # Lo que se libera de verdad, no lo que ocupa: un alias
                    # comparte los ficheros y borrarlo no libera nada.
                    "freed_bytes": footprint.freed_bytes,
                    "shared_with": footprint.shared_with,
                    # Qué deja de funcionar. No bloquea: la decisión sigue
                    # siendo suya, pero no puede tomarla sin saberlo.
                    "consequences": deletion_warnings(config, catalog, provider_id, model_name),
                    "csrf_token": _csrf_token(request),
                },
            )

        # Paso 2: borrado real.
        try:
            if repository.has_unfinished_task():
                # No basta con mirar lo que se está ejecutando: una tarea que
                # aún espera turno puede tener por delante justo este modelo, y
                # se encontraría con un MODEL_UNAVAILABLE inexplicable. Con un
                # solo workflow activo, vaciar la cola es cuestión de poco.
                raise PromptTesterError(
                    "Hay trabajo pendiente en la cola: espera a que termine (o cancélalo) "
                    "antes de borrar modelos."
                )
            deleter = getattr(provider, "delete_local_model", None)
            if deleter is None:
                raise PromptTesterError("Este broker no permite borrar modelos.")
            freed = await deleter(provider_id, model_name)
            logger.warning(
                "models.deleted",
                extra={
                    "event": "models.deleted", "provider": provider_id,
                    "model": model_name, "freed_bytes": freed,
                },
            )
            query["model_delete"] = "ok"
            query["model_deleted"] = model_name
            if freed is not None:
                query["model_freed"] = str(freed)
        except PromptTesterError as error:
            query["model_delete"] = "error"
            query["model_error"] = str(error)
        except ProviderError as error:
            query["model_delete"] = "error"
            query["model_error"] = f"{error.code}: {error}"
        return RedirectResponse(f"/dashboard/models?{urlencode(query)}", status_code=303)

    @protected.post("/dashboard/actions/prompt-tester", response_class=HTMLResponse)
    async def submit_prompt_tester(request: Request):
        form = await _read_urlencoded_form(request)
        _verify_dashboard_mutation(request, form)
        action = form.get("action", "validate")
        errors: list[str] = []
        accepted = None
        request_preview = None
        impact_preview = None
        compression_preview = None
        payload: TaskCreateRequest | None = None
        agent_catalog, _ = await models()
        try:
            payload = _build_prompt_tester_request(
                form, config.processing.default_task_timeout_seconds
            )
            if not config.sandbox.enabled and (
                "run_code" in payload.execution.agent.skills
                or "run_code" in payload.execution.proposer_skills
            ):
                raise PromptTesterError(
                    "La skill 'Ejecutar código' requiere el sandbox activado (sandbox.enabled)."
                )
            if payload.content.attachments and ingestion is not None:
                # Mismo fail-fast que POST /api/v1/tasks: no se encola con
                # adjuntos que no estén 'ready'.
                payload = ingestion.apply_attachment_policy(
                    payload, egress_server_ids=coordinator.mcp.egress_server_ids() if coordinator.mcp is not None else [],
                )
            request_preview = payload.model_dump(mode="json")
            impact_preview = _prompt_tester_impact(payload)
            compression_preview = _compression_preview(config, payload)
            _prompt_tester_agent_precheck(payload, agent_catalog)
            if action == "enqueue":
                task, created = repository.create_task(
                    payload,
                    queue_max_size=config.processing.queue_max_size,
                    kind=request_lane(payload, config),
                )
                if created:
                    coordinator.initialize_run(task.task_id, payload)
                accepted = {
                    "task_id": task.task_id,
                    "status_url": f"/api/v1/tasks/{task.task_id}",
                    "created": created,
                }
        except PromptTesterError as error:
            errors.append(str(error))
        except AttachmentError as error:
            errors.append(f"Adjunto no disponible ({error.code}): {error}")
        except ValidationError as error:
            errors.extend(_validation_messages(error))
        except IdempotencyConflict:
            errors.append("La clave idempotente ya existe con otro contenido.")
        except QueueFull:
            errors.append("La cola está llena; no se ha creado la prueba.")

        catalog, catalog_error = await models()
        return _template_response(
            request,
            "prompt_tester.html",
            {
                "models": catalog,
                "catalog_error": catalog_error,
                "form": {**_prompt_tester_defaults(config.processing.default_task_timeout_seconds), **form},
                "errors": errors,
                "request_preview": request_preview,
                "impact_preview": impact_preview,
                "compression_preview": compression_preview,
                "feature_warnings": (
                    _prompt_tester_feature_warnings(payload, catalog) if payload is not None else []
                ),
                "accepted": accepted,
                "ready_files": _ready_file_options(),
                "sandbox_enabled": config.sandbox.enabled,
                "strategy_router_enabled": config.strategy_router.enabled,
                "nav_active": "probador",
            },
        )

    def _login_page(request: Request, *, admin_enabled: bool, error: str | None, next_path: str,
                    status_code: int = 200):
        response = _template_response(request, "login.html", {
            "admin_enabled": admin_enabled, "admin_error": error, "next_path": next_path,
        })
        response.status_code = status_code
        return response

    @public.get("/dashboard/login", response_class=HTMLResponse)
    async def dashboard_login(request: Request, next: str | None = None):
        try:
            admin_enabled = resolve_admin_token(config) is not None
        except AdminTokenLookupError:
            # Fail-closed: si el backend de credenciales falla, la página se
            # comporta como si hubiera token (pide credencial) en vez de
            # anunciar que la auth está desactivada.
            admin_enabled = True
        return _login_page(request, admin_enabled=admin_enabled, error=None, next_path=safe_next_path(next))

    @public.post("/dashboard/actions/login", response_class=HTMLResponse)
    async def dashboard_login_action(request: Request):
        form = await _read_urlencoded_form(request)
        _verify_dashboard_mutation(request, form)
        next_path = safe_next_path(form.get("next"))
        throttle_key = request.client.host if request.client else "unknown"
        # Los rechazos se pintan en la propia página de acceso: antes el
        # bloqueo por intentos y el fallo del llavero llegaban como JSON crudo
        # a un formulario HTML, sin decir cuánto esperar ni qué hacer.
        blocked = login_throttle.blocked_for(throttle_key)
        if blocked > 0:
            return _login_page(
                request, admin_enabled=True, next_path=next_path, status_code=429,
                error=f"Demasiados intentos fallidos. Espera {math.ceil(blocked)} s y vuelve a probar.",
            )
        try:
            expected = resolve_admin_token(config)
        except AdminTokenLookupError:
            # Sin backend no se puede validar ninguna credencial: 503, no login abierto.
            return _login_page(
                request, admin_enabled=True, next_path=next_path, status_code=503,
                error=("El llavero del sistema no responde, así que no se puede comprobar ningún token. "
                       "Reintentar con otro token no lo arregla: revisa el llavero y reinicia el broker."),
            )
        if not expected:
            return RedirectResponse(next_path, status_code=303)
        supplied = form.get("admin_token") or ""
        if not secrets.compare_digest(supplied, expected):
            login_throttle.record_failure(throttle_key)
            return _login_page(
                request, admin_enabled=True, next_path=next_path, status_code=403,
                error=("Token de administración incorrecto. Si el broker lo genera al arrancar, cambia en "
                       "cada arranque: copia el de la consola actual o el que muestra ver_token_ai_broker.bat."),
            )
        login_throttle.reset(throttle_key)
        response = RedirectResponse(next_path, status_code=303)
        _set_admin_cookie(response, admin_cookie_value(expected), secure=is_https(request))
        return response

    @protected.post("/dashboard/actions/tasks/{task_id}/cancel", status_code=204)
    async def cancel_task(request: Request, task_id: str) -> Response:
        _verify_dashboard_mutation(request)
        try:
            repository.request_cancel(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from error
        return Response(status_code=204, headers={"HX-Trigger": "dashboard-refresh"})

    @protected.post("/dashboard/actions/tasks/cancel")
    async def cancel_tasks(request: Request) -> JSONResponse:
        """Cancela varias tareas de una vez.

        Dos alcances, y la diferencia importa: `scope=pending` resuelve la lista
        en el servidor —todo lo que espera turno, no solo las 50 filas que el
        panel pinta— mientras que la selección explícita cancela exactamente los
        ids marcados. Responde JSON en vez de 204 porque el recuento real
        (cuántas seguían vivas) es la única forma de que el usuario sepa qué ha
        pasado sin releer la tabla.
        """
        # El cuerpo se parsea aquí en crudo: `_read_urlencoded_form` colapsa las
        # claves repetidas al último valor, que es justo lo que no sirve cuando
        # `task_ids` viene una vez por tarea marcada.
        body = (await request.body()).decode("utf-8")
        parsed = parse_qs(body, keep_blank_values=True)
        form = {key: values[-1] for key, values in parsed.items() if values}
        _verify_dashboard_mutation(request, form)
        scope = form.get("scope") or "selection"
        if scope == "pending":
            # Una cola vacía no es un error del cliente: entre pintar el botón
            # y pulsarlo, el despachador puede haberla vaciado. Sigue adelante
            # con cero y lo dice en el mensaje.
            task_ids = repository.pending_task_ids()
        else:
            task_ids = list(dict.fromkeys(
                task_id.strip()
                for value in parsed.get("task_ids", [])
                for task_id in value.split(",")
                if task_id.strip()
            ))
            if not task_ids:
                raise HTTPException(status_code=422, detail="NO_TASKS_SELECTED")
        if len(task_ids) > BULK_CANCEL_MAX_IDS:
            raise HTTPException(status_code=422, detail="TOO_MANY_TASKS")
        cancelled = repository.request_cancel_many(task_ids)
        logger.info(
            "tasks.bulk_cancelled", extra={
                "event": "tasks.bulk_cancelled",
                "requested": len(task_ids),
                "cancelled": len(cancelled),
                "scope": scope,
            },
        )
        return JSONResponse(
            {
                "requested": len(task_ids),
                "cancelled": len(cancelled),
                "message": _bulk_cancel_message(len(task_ids), len(cancelled)),
            },
            headers={"HX-Trigger": "dashboard-refresh"},
        )

    @protected.post("/dashboard/actions/queue/{task_id}/{direction}", status_code=204)
    async def move_task(request: Request, task_id: str, direction: str) -> Response:
        _verify_dashboard_mutation(request)
        if direction not in {"up", "down", "top"}:
            raise HTTPException(status_code=422, detail="INVALID_DIRECTION")
        ids = repository.pending_task_ids()
        if task_id not in ids:
            raise HTTPException(status_code=409, detail="TASK_NOT_QUEUED")
        index = ids.index(task_id)
        reordered: list[str] | None = None
        if direction == "top":
            if index > 0:
                reordered = list(ids)
                reordered.insert(0, reordered.pop(index))
        else:
            target = index - 1 if direction == "up" else index + 1
            if 0 <= target < len(ids):
                reordered = list(ids)
                reordered[index], reordered[target] = reordered[target], reordered[index]
        if reordered is not None:
            try:
                repository.reorder_queue(reordered)
            except ValueError as error:
                # Entre leer la cola y reescribirla entró o salió una tarea:
                # la orden se hizo sobre una cola que ya no existe. Antes esto
                # salía como 500; es un conflicto y se resuelve repitiendo.
                raise HTTPException(status_code=409, detail="QUEUE_CHANGED") from error
        return Response(status_code=204, headers={"HX-Trigger": "dashboard-refresh"})

    router = APIRouter()
    router.include_router(public)
    router.include_router(protected)
    return router


def _format_duration(seconds: float) -> str:
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {secs:02d} s"
    return f"{secs} s"


# Qué contar cuando una página del panel no puede pintarse. La clave es el
# `detail` que ya devuelven las rutas: mismo código para API y panel, pero el
# operador ve una explicación y una salida en vez de JSON.
_DASHBOARD_ERROR_VIEWS: dict[str, tuple[str, str, list[dict[str, str]]]] = {
    "TASK_NOT_FOUND": (
        "Tarea no encontrada",
        "Esa tarea no existe en este broker: puede que el enlace sea de otra instalación "
        "o que la retención de datos la haya borrado. Búscala en el histórico.",
        [{"href": "/dashboard/history", "label": "Ir al histórico"},
         {"href": "/dashboard/tasks", "label": "Ver la cola"}],
    ),
    "TASK_IS_NOT_MIXTURE": (
        "Esta tarea no se puede comparar",
        "La comparación enfrenta las propuestas de varios modelos, y solo existe en tareas "
        "con estrategia mixture. Elige una de la lista de comparables.",
        [{"href": "/dashboard/comparison", "label": "Ver tareas comparables"},
         {"href": "/dashboard/history", "label": "Ir al histórico"}],
    ),
    "FILE_NOT_FOUND": (
        "Fichero no encontrado",
        "Ese fichero ya no está en el broker: se borró o el enlace es antiguo.",
        [{"href": "/dashboard/files", "label": "Ir a Ficheros"}],
    ),
    "FILE_NOT_READY": (
        "El fichero aún no está listo",
        "La conversión a Markdown no ha terminado o falló. Su estado está en Ficheros.",
        [{"href": "/dashboard/files", "label": "Ir a Ficheros"}],
    ),
    "ARTIFACT_NOT_FOUND": (
        "Artefacto no encontrado",
        "La tarea no tiene ese artefacto.",
        [{"href": "/dashboard/history", "label": "Ir al histórico"}],
    ),
    "ARTIFACT_GONE": (
        "Artefacto borrado",
        "El artefacto existió, pero la retención de datos ya lo ha eliminado del disco.",
        [{"href": "/dashboard/history", "label": "Ir al histórico"}],
    ),
}


def wants_dashboard_error_page(request: Request, status_code: int) -> bool:
    """¿Es una navegación del operador a una página del panel?

    Los fragmentos y las acciones los consume dashboard.js, que necesita el
    código en JSON para traducirlo; la API es contrato. Solo las páginas que se
    abren en la barra de direcciones reciben HTML."""
    path = request.url.path
    if request.method != "GET" or not path.startswith("/dashboard"):
        return False
    if path.startswith(("/dashboard/fragments/", "/dashboard/actions/", "/dashboard/login")):
        return False
    if request.headers.get("HX-Request"):
        return False
    if status_code not in {404, 409, 410, 422}:
        return False
    return "text/html" in request.headers.get("accept", "")


def dashboard_error_response(request: Request, status_code: int, detail: Any):
    code = detail if isinstance(detail, str) else (detail or {}).get("code") if isinstance(detail, dict) else None
    title, message, links = _DASHBOARD_ERROR_VIEWS.get(str(code), (
        "No se puede mostrar esta página",
        "La dirección no corresponde a nada que el broker pueda enseñar ahora.",
        [{"href": "/dashboard", "label": "Ir al resumen"}],
    ))
    response = _template_response(request, "error.html", {
        "error_title": title,
        "error_message": message,
        "error_links": links,
        "error_code": code,
        "status_code": status_code,
    })
    response.status_code = status_code
    return response


def safe_next_path(raw: str | None) -> str:
    """Destino tras el login, solo si es una página de este panel.

    Cualquier otra cosa (otro host, `//evil`, esquema, barra invertida, una
    acción POST) vuelve al Resumen: aceptar un destino arbitrario convertiría
    el login en una redirección abierta."""
    if not raw or not raw.startswith("/dashboard") or raw.startswith("//"):
        return "/dashboard"
    if "\\" in raw or "://" in raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return "/dashboard"
    # Un `next` escrito a mano con acentos sin codificar se codifica en vez de
    # descartarse; el navegador ya lo manda codificado.
    raw = quote(raw, safe="/?&=#%:+,;@-._~")
    path = raw.split("?", 1)[0].split("#", 1)[0]
    # Segmentos de punto, también codificados: el navegador normaliza
    # `/dashboard/../api/v1/usage` y `/dashboard/%2e%2e/...` fuera del panel.
    decoded = unquote(path)
    if any(segment in {".", ".."} for segment in decoded.split("/")) or "\\" in decoded:
        return "/dashboard"
    if not (decoded == "/dashboard" or decoded.startswith("/dashboard/")):
        return "/dashboard"
    if decoded.startswith(("/dashboard/actions/", "/dashboard/fragments/", "/dashboard/login")):
        return "/dashboard"
    return raw


def _template_response(request: Request, name: str, context: dict[str, Any]):
    token = _csrf_token(request)
    response = templates.TemplateResponse(
        request=request,
        name=name,
        context={"request": request, "csrf_token": token, **context},
    )
    # Se reenvía siempre, aunque el valor no cambie: cada render renueva el
    # max_age (caducidad deslizante) para que una sesión activa no expire.
    set_csrf_cookie(response, token, secure=is_https(request))
    renewal = getattr(request.state, "admin_cookie_renewal", None)
    if renewal:
        _set_admin_cookie(response, renewal, secure=is_https(request))
    return response


def is_https(request: Request) -> bool:
    # Con server.tls_* la misma app sirve HTTPS en la red y HTTP en loopback:
    # la cookie solo puede ser Secure en la escucha cifrada, o el navegador
    # la descartaría en la de loopback.
    return request.url.scheme == "https"


def _set_admin_cookie(response: Any, value: str, *, secure: bool = False) -> None:
    response.set_cookie(
        ADMIN_COOKIE_NAME,
        value,
        httponly=True,
        samesite="strict",
        secure=secure,
        path="/dashboard",
        max_age=ADMIN_SESSION_SECONDS,
    )


def set_csrf_cookie(response: Any, token: str, *, secure: bool = False) -> None:
    response.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        httponly=True,
        samesite="strict",
        secure=secure,
        path="/dashboard",
        max_age=CSRF_COOKIE_MAX_AGE_SECONDS,
    )


def valid_csrf_token_shape(token: str | None) -> TypeGuard[str]:
    return token is not None and 24 <= len(token) <= 160


def _csrf_token(request: Request) -> str:
    existing = request.cookies.get(CSRF_COOKIE_NAME)
    if valid_csrf_token_shape(existing):
        return existing
    return secrets.token_urlsafe(32)


def _bulk_cancel_message(requested: int, cancelled: int) -> str:
    """Resultado en una frase. El caso interesante es el parcial: entre pedir y
    ejecutar, alguna tarea pudo terminar sola, y decir solo "N canceladas"
    dejaría al usuario buscando las que faltan."""
    if cancelled == 0:
        return "Ninguna de las tareas seguía activa: no había nada que cancelar."
    noun = "tarea cancelada" if cancelled == 1 else "tareas canceladas"
    if cancelled == requested:
        return f"{cancelled} {noun}."
    return f"{cancelled} de {requested} {noun}; el resto ya había terminado."


def _verify_dashboard_mutation(request: Request, form: dict[str, str] | None = None) -> None:
    _verify_same_origin(request)
    expected = request.cookies.get(CSRF_COOKIE_NAME)
    supplied = request.headers.get("x-csrf-token") or (form or {}).get("csrf_token")
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        raise HTTPException(status_code=403, detail="CSRF_VALIDATION_FAILED")


def _verify_same_origin(request: Request) -> None:
    host = request.headers.get("host")
    if not host:
        raise HTTPException(status_code=403, detail="HOST_HEADER_REQUIRED")
    for header_name in ("origin", "referer"):
        header_value = request.headers.get(header_name)
        if not header_value:
            continue
        parsed = urlparse(header_value)
        if parsed.netloc and parsed.netloc.lower() != host.lower():
            raise HTTPException(status_code=403, detail="ORIGIN_VALIDATION_FAILED")


async def _read_urlencoded_form(request: Request) -> dict[str, str]:
    body = (await request.body()).decode("utf-8")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items() if values}


def _compression_preview(config: BrokerConfig, payload: TaskCreateRequest) -> dict[str, Any] | None:
    """Vista previa fiel de la reducción de prompt: mismo compresor y misma
    regla que el router, incluido el override por tarea (los embeddings nunca
    se comprimen)."""
    if payload.inference_kind == InferenceKind.embedding:
        return None
    settings = config.prompt_compression
    override = payload.prompt_compression
    enabled = settings.enabled if override is None else override != "off"
    level = settings.level if override is None or override == "off" else override
    compressor = PromptCompressor(
        enabled=enabled,
        level=level,
        min_chars=settings.min_chars,
    )
    result = compressor.compress(payload.content.prompt)
    applied = result.applied and result.compressed_chars < result.original_chars
    return {
        "enabled": enabled,
        "level": level,
        "override": override,
        "min_chars": settings.min_chars,
        "applied": applied,
        "original_chars": result.original_chars,
        "compressed_chars": result.compressed_chars,
        "saved_percent": round((1 - result.ratio) * 100, 1),
        "text": result.text,
    }


def _routing_insights(repository: TaskRepository, config: BrokerConfig) -> list[dict[str, Any]]:
    """Qué ha aprendido el meta-router por tipo de petición: casos agregados +
    la recomendación que aplicaría ahora con la evidencia y config actuales."""
    router = config.strategy_router
    insights: list[dict[str, Any]] = []
    for bucket in repository.routing_case_buckets():
        cases = repository.routing_cases_for_bucket(bucket["signal_bucket"])
        heuristic = heuristic_for_bucket(bucket["signal_bucket"])
        # La huella del bucket no incluye la clasificación de datos, y bajo
        # `confidential`/`local_only` el clasificador rebaja `agent` (ver
        # strategy_router.classify_request). Por eso la heurística recalculada
        # aquí puede no ser la que corrió: se toma como punto de partida la
        # elegida de verdad en los casos recientes, que es la que el aprendizaje
        # compara en ejecución, y se dice cuando no coinciden.
        chosen_counts: dict[str, int] = {}
        for case in cases:
            chosen_counts[case["chosen_strategy"]] = chosen_counts.get(case["chosen_strategy"], 0) + 1
        chosen = max(chosen_counts, key=lambda name: chosen_counts[name]) if chosen_counts else heuristic
        recommendation = None
        if cases:
            rec = recommend_from_cases(
                chosen, cases,
                min_cases=router.learning_min_cases,
                escalation_threshold=router.learning_escalation_threshold,
                failure_threshold=router.learning_failure_threshold,
            )
            recommendation = {"strategy": rec[0], "reason": rec[1]} if rec else None
        escalation_rate = (
            bucket["escalated"] / bucket["single_chosen"] if bucket["single_chosen"] else 0.0
        )
        strategies = [
            {
                "name": name, "total": data["total"], "completed": data["completed"],
                "success_rate": round(data["completed"] / data["total"] * 100) if data["total"] else 0,
            }
            for name, data in sorted(
                bucket["strategies"].items(), key=lambda kv: kv[1]["total"], reverse=True,
            )
        ]
        insights.append({
            "label": describe_bucket(bucket["signal_bucket"]),
            "heuristic": chosen,
            "nominal_heuristic": heuristic,
            "heuristic_overridden": chosen != heuristic,
            "total": bucket["total"],
            "escalation_rate": round(escalation_rate * 100),
            "single_chosen": bucket["single_chosen"],
            "strategies": strategies,
            "recommendation": recommendation,
        })
    return insights


_TASK_TYPE_LABELS = {
    "code": "Código",
    "long_context": "Contexto largo",
    "prose": "Prosa",
    "embedding": "Embeddings",
    # Bucket propio de las descripciones de figuras (app.ingestion.service).
    # No compite en la selección de modelo para texto, pero sí se enseña: es
    # trabajo real de un modelo real y se paga en GPU.
    "vision": "Visión",
}


def _model_routing_insights(repository: TaskRepository, config: BrokerConfig) -> dict[str, Any]:
    """Quién lidera la selección adaptativa por tipo de tarea (app.task_classifier)
    y cuánta evidencia (invocaciones) respalda esa posición: el historial de un
    modelo en código no se mezcla con el de prosa ni contexto largo (ver
    app.model_stats.ModelKey)."""
    routing = config.routing
    stats = load_model_stats(repository.db, window_days=routing.stats_window_days)
    groups: dict[str, list[dict[str, Any]]] = {}
    for (provider, deployment, model, task_type), stat in stats.items():
        # El mismo cálculo que decide el enrutado, para que el panel enseñe el
        # criterio real y no una aproximación parecida. `loaded=None` porque
        # esta vista no mira la VRAM: el tiempo se muestra sin distinguir carga.
        estimate = estimate_seconds(stat, loaded=None, min_invocations=routing.min_invocations)
        groups.setdefault(task_type, []).append({
            "provider": provider,
            "deployment": deployment,
            "model": model,
            "attempts": stat.attempts,
            "successes": stat.successes,
            # Lo que se enseña es la tasa observada. La suavizada (Laplace,
            # (aciertos+1)/(intentos+2)) es la que usa el router y con pocos
            # casos se aleja mucho: 1 de 1 sale 67 %, 3 de 3 sale 80 %.
            "observed_rate": round(stat.successes / stat.attempts * 100) if stat.attempts else None,
            "success_rate": round(stat.success_rate * 100),
            "avg_latency_ms": round(stat.avg_latency_ms) if stat.avg_latency_ms is not None else None,
            "avg_cost_usd": stat.avg_cost_usd,
            "estimated_seconds": round(estimate.seconds, 1) if estimate is not None else None,
            "estimate_detail": estimate.explain() if estimate is not None else None,
            "tokens_per_second": (
                round(estimate.tokens_per_second)
                if estimate is not None and estimate.tokens_per_second is not None
                else None
            ),
            "usable": stat.attempts >= routing.min_invocations,
        })
    task_groups = []
    for task_type in sorted(groups, key=lambda t: _TASK_TYPE_LABELS.get(t, t)):
        # Mismo orden que usa el router: primero los que tienen estimación, de
        # menos segundos a más; después los que aún no la tienen.
        rows = sorted(
            groups[task_type],
            key=lambda r: (
                r["estimated_seconds"] is None,
                r["estimated_seconds"] if r["estimated_seconds"] is not None else 0.0,
                -r["attempts"],
            ),
        )
        task_groups.append({
            "task_type": task_type,
            "label": _TASK_TYPE_LABELS.get(task_type, task_type),
            "rows": rows,
        })
    return {
        "adaptive_selection": routing.adaptive_selection,
        "exploration_rate": routing.exploration_rate,
        "min_invocations": routing.min_invocations,
        "stats_window_days": routing.stats_window_days,
        "groups": task_groups,
    }


def _task_affinity_insights(
    catalog: list[dict[str, Any]], config: BrokerConfig,
) -> dict[str, Any]:
    """Efecto real del filtro de idoneidad sobre el catálogo de hoy: qué
    modelos aparta en cada tipo de tarea y cuántos quedan.

    Los patrones sin efecto son la señal útil (un patrón mal escrito no falla,
    simplemente no casa con nada), así que se listan aparte. Y como el filtro
    es best-effort — si dejara la selección vacía se ignora — se marca ese caso
    en vez de prometer una exclusión que no ocurriría."""
    settings = config.task_affinity
    groups = []
    for task_type in TASK_AFFINITY_TYPES:
        excluded = task_affinity_excluded(catalog, settings, task_type)
        names = sorted(str(entry.get("name") or "") for entry in excluded)
        groups.append({
            "task_type": task_type,
            "label": _TASK_TYPE_LABELS.get(task_type, task_type),
            "excluded": len(excluded),
            "remaining": len(catalog) - len(excluded),
            "models": names,
            # El filtro se ignora si no dejaría ningún candidato: mostrarlo
            # como exclusión efectiva sería mentir sobre lo que hace.
            "ignored": bool(catalog) and len(excluded) == len(catalog),
        })
    all_patterns = sorted({
        pattern
        for task_type in TASK_AFFINITY_TYPES
        for pattern in task_affinity_patterns(settings, task_type)
    })
    unused = [
        pattern for pattern in all_patterns
        if not task_affinity_excluded(catalog, _one_pattern(pattern), "code")
    ]
    return {
        "enabled": settings.enabled,
        "groups": groups,
        "catalog_size": len(catalog),
        "unused_patterns": unused,
    }


def _one_pattern(pattern: str) -> TaskAffinityConfig:
    """Config de idoneidad con un solo patrón, en `exclude_always` para que el
    tipo de tarea no influya: sirve para saber si ese patrón casa con algo del
    catálogo actual."""
    return TaskAffinityConfig(
        enabled=True,
        exclude_always=[pattern],
        exclude_by_task_type={key: [] for key in TASK_AFFINITY_TYPES},
    )


def _model_dashboard_stats(
    catalog: list[dict[str, Any]],
    resources: DashboardResourcesResponse,
) -> dict[str, Any]:
    providers = {str(item.get("provider") or "unknown") for item in catalog}
    deployments = {str(item.get("deployment") or "unknown") for item in catalog}
    compatible = sum(1 for item in catalog if str(item.get("compatibility") or "unknown") == "compatible")
    incompatible = sum(1 for item in catalog if str(item.get("compatibility") or "unknown") == "incompatible")
    errors = sum(1 for item in catalog if str(item.get("compatibility") or "unknown") == "error")
    unknown = len(catalog) - compatible - incompatible - errors
    return {
        "total": len(catalog),
        "providers": len(providers),
        "deployments": len(deployments),
        "compatible": compatible,
        "incompatible": incompatible,
        "errors": errors,
        "unknown": unknown,
        "loaded": len(resources.loaded_models),
    }


def _probeable_provider_ids(config: BrokerConfig) -> list[str]:
    return [
        item.id.lower()
        for item in config.providers.custom
        if item.enabled
    ]


def _probe_summary_query(provider_id: str, summary: dict[str, Any] | None) -> str:
    """El resultado de la tanda viaja en la URL del redirect: sin esto la
    página solo decía "configuración guardada" y una tanda que no analizó
    ningún modelo era indistinguible de una que los analizó todos."""
    if not summary:
        return ""
    params = {
        "probe_provider": provider_id,
        "probe_analyzed": str(int(summary.get("resolved") or 0)),
        "probe_pending": str(int(summary.get("pending") or 0)),
        "probe_catalog": str(int(summary.get("catalog_total") or 0)),
        "probe_rate_limited": str(int(summary.get("rate_limited") or 0)),
    }
    if summary.get("features_paused"):
        params["probe_features_paused"] = "true"
    if summary.get("stop_reason"):
        params["probe_stop"] = str(summary["stop_reason"])
        detail = str(summary.get("stop_detail") or "")[:300]
        if detail:
            params["probe_detail"] = detail
    return "&" + urlencode(params)


def _probe_batch_notice(
    provider_id: str | None,
    analyzed: int | None,
    pending: int | None,
    catalog_total: int | None,
    stop_reason: str | None,
    stop_detail: str | None,
    rate_limited: int | None = None,
    features_paused: bool = False,
) -> dict[str, str] | None:
    """Qué dejó hecho la tanda y qué queda. Un catálogo grande necesita varias
    pulsaciones, y el límite de tasa no es un fallo del panel: las dos cosas
    tienen que decirse, porque desde la pantalla no se deducen.

    Un límite de tasa suelto ya no corta nada —en una pasarela es una ruta
    agotada entre muchas—, así que se cuenta aparte de la parada: son dos
    hechos distintos y antes se contaban como uno solo.
    """
    if provider_id is None or analyzed is None:
        return None
    pendientes = max(int(pending or 0), 0)
    total = int(catalog_total or 0)
    limitados = max(int(rate_limited or 0), 0)
    partes = [
        f"{analyzed} modelo(s) clasificados de {total} en el catálogo de {provider_id}."
    ]
    if limitados:
        partes.append(
            f"{limitados} devolvieron límite de tasa y quedan como error temporal: "
            "en una pasarela con varias cuentas eso es una ruta agotada, no el proveedor entero."
        )
    if stop_reason == "rate_limited":
        partes.append(
            "La tanda se detuvo al encadenar límites de tasa sin que pasara ninguna "
            "llamada entre medias: el proveedor no está atendiendo ahora mismo."
        )
        if stop_detail:
            partes.append(f"Última respuesta del proveedor: {stop_detail}.")
    if features_paused:
        partes.append(
            "El sondeo de capacidades (visión, JSON, tools) se aparcó por límite de tasa; "
            "la compatibilidad de chat sí se siguió comprobando."
        )
    if pendientes:
        partes.append(
            f"Quedan {pendientes} sin clasificar: vuelve a pulsar «Analizar compatibilidad» "
            "para seguir por donde se quedó."
        )
    else:
        partes.append("No queda ningún modelo pendiente de clasificar.")
    # Aparcar el sondeo de capacidades tampoco es un final limpio: deja
    # modelos clasificados pero con su ficha de capacidades a medias.
    kind = "warning" if (pendientes or stop_reason or features_paused) else "success"
    title = (
        "Análisis detenido: el proveedor no atiende"
        if stop_reason == "rate_limited"
        else (
            "Análisis incompleto: quedan modelos"
            if pendientes
            else ("Análisis completado sin las capacidades" if features_paused else "Análisis completado")
        )
    )
    return {"kind": kind, "title": title, "message": " ".join(partes)}


def _model_probe_notice(
    result: str | None,
    model_name: str | None,
    error: str | None,
) -> dict[str, str] | None:
    if result is None:
        return None
    if result == "error":
        return {
            "kind": "danger",
            "title": "No se ha podido comprobar el modelo",
            "message": error or "El proveedor no ha devuelto un resultado válido.",
        }
    label = {
        "compatible": "operativo (chat verificado)",
        "incompatible": "no operativo: el proveedor rechaza el modelo",
        "error": "con error temporal del proveedor; se reintentará en la próxima tanda",
        "unknown": "pendiente de clasificar",
    }.get(result, result)
    return {
        "kind": "success" if result == "compatible" else "warning",
        "title": "Compatibilidad actualizada",
        "message": f"{model_name or 'Modelo'} queda marcado como {label}.",
    }


def _model_delete_notice(
    result: str | None,
    model_name: str | None,
    freed_bytes: str | None,
    error: str | None,
) -> dict[str, str] | None:
    if result is None:
        return None
    if result != "ok":
        return {
            "kind": "danger",
            "title": "No se ha borrado el modelo",
            "message": error or "El proveedor no ha podido borrarlo.",
        }
    # Sin cifra no se dice nada del espacio: mejor callar que inventar.
    try:
        freed = int(freed_bytes) if freed_bytes else None
    except ValueError:
        freed = None
    if freed is None:
        liberado = ""
    elif freed == 0:
        liberado = " No ha liberado espacio: sus ficheros los sigue usando otro modelo."
    else:
        liberado = f" Liberados {freed / 1024**3:.1f} GB."
    return {
        "kind": "success",
        "title": "Modelo borrado del disco",
        "message": f"{model_name or 'El modelo'} ya no está en esta máquina.{liberado}",
    }


def _model_probe_payload(model_name: str, result: dict[str, Any]) -> dict[str, Any]:
    compatibility = str(result.get("compatibility") or "unknown")
    catalog_model = {
        "compatibility": compatibility,
        "compatibility_error": result.get("compatibility_error"),
    }
    return {
        "ok": True,
        "model": model_name,
        "compatibility": compatibility,
        "compatibility_text": templates.env.filters["model_compatibility_text"](catalog_model),
        "compatibility_class": templates.env.filters["model_compatibility_class"](catalog_model),
        "compatibility_error": result.get("compatibility_error"),
        "checked_at": result.get("compatibility_checked_at"),
        "message": (_model_probe_notice(compatibility, model_name, None) or {}).get("message", ""),
    }


async def _probe_single_custom_model(
    provider_config: OpenAICompatibleProviderConfig,
    model_name: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    probe = OpenAICompatibleProvider(provider_config)
    try:
        catalog = await probe.models()
        entry = next((item for item in catalog if str(item.get("name") or "") == model_name), None)
        if entry is None:
            raise PromptTesterError(f"Modelo no encontrado en {provider_config.id}: {model_name}")
        capabilities = {str(capability).lower() for capability in entry.get("capabilities") or []}
        if "completion" in capabilities:
            result = await probe.probe_chat_compatibility(model_name)
            if result.get("compatibility") == "compatible" and provider_config.probe_features:
                result["features"] = await probe.probe_model_features(model_name)
                result["features_checked_at"] = _utc_now().isoformat()
            return result, catalog
        if "embedding" in capabilities:
            return await probe.probe_embedding_compatibility(model_name), catalog
        return {
            "name": model_name,
            "compatibility": "unknown",
            "compatibility_checked_at": _utc_now().isoformat(),
            "compatibility_error": "Capacidad no-chat catalogada; endpoint de ejecucion aun no soportado.",
        }, catalog
    finally:
        await probe.close()


def _comparison_view(detail: DashboardTaskDetail) -> dict[str, Any]:
    invocations = detail.invocations
    timed = [item for item in invocations if item.started_at is not None and item.completed_at is not None]
    timeline_available = len(timed) == len(invocations) and bool(invocations)
    base = min((item.started_at for item in timed if item.started_at is not None), default=None)
    end = max((item.completed_at for item in timed if item.completed_at is not None), default=None)
    total_ms = (
        max(1.0, (end - base).total_seconds() * 1000)
        if base is not None and end is not None
        else 1.0
    )
    lanes = [_invocation_lane(item, base, total_ms) for item in invocations]
    proposer_lanes = [item for item in lanes if item["role"] != "arbiter"]
    arbiter_lanes = [item for item in lanes if item["role"] == "arbiter"]
    overlap_detected = _has_overlap([item for item in lanes if item["role"] != "arbiter" and item["timed"]])
    result = detail.result or {}
    consensus = result.get("consensus") if isinstance(result.get("consensus"), dict) else {}
    scheduling = result.get("scheduling") if isinstance(result.get("scheduling"), dict) else {}
    return {
        "timeline_available": timeline_available,
        "overlap_detected": overlap_detected,
        "total_ms": total_ms if timeline_available else None,
        "proposers": proposer_lanes,
        "arbiter": arbiter_lanes,
        "consensus": consensus,
        "scheduling": scheduling,
        "warnings": _comparison_warnings(detail, timeline_available, overlap_detected),
    }


def _invocation_lane(
    invocation: DashboardInvocationItem,
    base,
    total_ms: float,
) -> dict[str, Any]:
    timed = invocation.started_at is not None and invocation.completed_at is not None and base is not None
    if timed:
        assert invocation.started_at is not None
        assert invocation.completed_at is not None
        left = max(0.0, ((invocation.started_at - base).total_seconds() * 1000) / total_ms * 100)
        width = max(2.0, ((invocation.completed_at - invocation.started_at).total_seconds() * 1000) / total_ms * 100)
    else:
        left = 0.0
        width = 100.0
    return {
        "invocation": invocation,
        "role": invocation.role,
        "timed": timed,
        "left": round(left, 3),
        "width": round(min(width, 100.0 - left), 3),
        "start_ms": ((invocation.started_at - base).total_seconds() * 1000) if timed else None,
        "end_ms": ((invocation.completed_at - base).total_seconds() * 1000) if timed else None,
    }


def _has_overlap(lanes: list[dict[str, Any]]) -> bool:
    windows = [
        (float(item["start_ms"]), float(item["end_ms"]))
        for item in lanes
        if item["start_ms"] is not None and item["end_ms"] is not None
    ]
    windows.sort()
    for index in range(1, len(windows)):
        if windows[index][0] < windows[index - 1][1]:
            return True
    return False


def _comparison_warnings(
    detail: DashboardTaskDetail,
    timeline_available: bool,
    overlap_detected: bool,
) -> list[str]:
    warnings: list[str] = []
    if not timeline_available:
        warnings.append("No hay timestamps started_at/completed_at suficientes para demostrar solapamiento real.")
    preset = getattr(detail.task.execution_preset, "value", None)
    if preset == "fast":
        warnings.append("fast se representa como secuencia serial; no se debe interpretar como paralelismo.")
    if preset == "slow" and timeline_available and not overlap_detected:
        warnings.append("slow fue solicitado, pero las invocaciones registradas no muestran solapamiento.")
    if detail.result is None:
        warnings.append("La tarea aún no tiene resultado terminal; solo se muestra el estado persistido.")
    return warnings


def _task_result_view(detail: DashboardTaskDetail) -> dict[str, Any]:
    result = detail.result or {}
    error = detail.error or {}
    assistant_content = result.get("assistant_content") or result.get("result_markdown")
    if assistant_content is None and error:
        assistant_content = error.get("message")
    active = detail.progress.get("active_invocations")
    if not isinstance(active, list):
        active = []
    skipped_proposers = result.get("skipped_proposers")
    if not isinstance(skipped_proposers, list):
        skipped_proposers = detail.progress.get("skipped_proposers")
    if not isinstance(skipped_proposers, list):
        skipped_proposers = []
    consensus = result.get("consensus") if isinstance(result.get("consensus"), dict) else {}
    warnings = consensus.get("warnings") if isinstance(consensus, dict) else []
    if not isinstance(warnings, list):
        warnings = []
    arbiter_failures = result.get("arbiter_failures")
    if not isinstance(arbiter_failures, list):
        arbiter_failures = []
    # Tareas anteriores a la degradación del árbitro no llevan la marca y
    # siempre fueron sintetizadas: sin el default aparecerían como degradadas.
    synthesized = consensus.get("synthesized", True) if isinstance(consensus, dict) else True
    expected_total = detail.progress.get("invocations_total")
    if not isinstance(expected_total, int):
        expected_total = _expected_invocations(detail)
    return {
        "assistant_content": assistant_content,
        "error_code": error.get("code") if isinstance(error, dict) else None,
        "error_message": error.get("message") if isinstance(error, dict) else None,
        "error_stage": error.get("stage") if isinstance(error, dict) else None,
        "error_role": error.get("role") if isinstance(error, dict) else None,
        "error_provider": error.get("provider") if isinstance(error, dict) else None,
        "error_deployment": error.get("deployment") if isinstance(error, dict) else None,
        "error_model": error.get("model") if isinstance(error, dict) else None,
        "active_invocations": active,
        "skipped_proposers": skipped_proposers,
        "warnings": warnings,
        "arbiter_failures": arbiter_failures,
        "synthesized": bool(synthesized),
        "expected_invocations": expected_total,
    }


def _expected_invocations(detail: DashboardTaskDetail) -> int:
    execution = detail.request.get("execution") if isinstance(detail.request, dict) else {}
    if not isinstance(execution, dict):
        return 1
    if execution.get("strategy") == "mixture_of_agents":
        raw_selection = execution.get("selection")
        selection = raw_selection if isinstance(raw_selection, dict) else {}
        raw_proposers = selection.get("proposers")
        proposers = raw_proposers if isinstance(raw_proposers, list) else []
        judges = int(execution.get("max_judges") or 1)
        return len(proposers) + judges if proposers else int(execution.get("max_proposers") or 0) + judges
    return 1


async def load_dashboard_resources(
    provider,
    scheduler: ResourceScheduler,
    config: BrokerConfig,
) -> DashboardResourcesResponse:
    try:
        snapshot = await provider.resource_snapshot()
        status: Literal["healthy", "unavailable"] = "healthy"
        detail = None
    except ProviderError as error:
        snapshot = {
            "provider": "ollama",
            "used_vram_bytes": 0,
            "reserved_vram_bytes": 0,
            "loaded_models": [],
        }
        status = "unavailable"
        detail = f"{error.code}: snapshot de recursos no disponible"
    return DashboardResourcesResponse(
        checked_at=_utc_now(),
        provider=snapshot["provider"],
        status=status,
        detail=detail,
        vram_budget_bytes=int(local_memory_budget_gb(config) * 1024**3),
        vram_safety_margin_bytes=int(config.resources.vram_safety_margin_gb * 1024**3),
        memory_pool=local_memory_pool(config),
        used_vram_bytes=int(snapshot["used_vram_bytes"]),
        reserved_vram_bytes=int(snapshot["reserved_vram_bytes"]),
        max_parallel_invocations=scheduler.max_parallel_invocations(),
        loaded_models=snapshot["loaded_models"],
    )


async def load_dashboard_residency(
    provider,
    config: BrokerConfig,
) -> ResidencyReport:
    """Informe de residencia sobre el mismo snapshot que pinta el panel.

    Se pide el snapshot aquí y no se recibe hecho para que la ruta del fragmento
    siga siendo una sola llamada; si el proveedor no responde, el informe se
    emite igual con lo que se pueda leer del sistema y del log, que es
    precisamente cuando más falta hace.
    """
    try:
        snapshot = await provider.resource_snapshot()
        loaded = snapshot["loaded_models"]
        reserved = int(snapshot["reserved_vram_bytes"])
    except ProviderError:
        loaded, reserved = [], 0
    return await run_in_threadpool(
        build_report,
        budget_bytes=int(local_memory_budget_gb(config) * 1024**3),
        reserved_bytes=reserved,
        loaded_models=loaded,
        lmstudio_urls=local_openai_provider_roots(config),
        runtime_log=ollama_log_applies(config),
    )


def _utc_now():
    return datetime.now(timezone.utc)
