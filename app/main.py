from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.admin_auth import (
    LOOPBACK_HOSTS,
    AdminTokenLookupError,
    resolve_admin_token,
    verify_admin_access,
    verify_api_access,
)
from app.client_tokens import ClientToken, ClientTokenError, ClientTokenStore, Principal
from app.config import BrokerConfig, load_config
from app.coordinator import ConsensusCoordinator
from app.dashboard import DashboardQueryRepository, lane_capacities
from app.dashboard_web import (
    CSRF_COOKIE_NAME,
    create_dashboard_router,
    dashboard_error_response,
    is_https,
    load_dashboard_residency,
    load_dashboard_resources,
    set_csrf_cookie,
    valid_csrf_token_shape,
    wants_dashboard_error_page,
)
from app.db import Database
from app.dispatcher import (
    cloud_dispatcher_loop,
    dispatcher_loop,
    embedding_dispatcher_loop,
    ingestion_dispatcher_loop,
)
from app.health import HealthCache, health_response
from app.ingestion import (
    ALLOWED_FORMATS,
    AttachmentError,
    IngestionError,
    IngestionService,
    UnsupportedFormat,
)
from app.ingestion.service import stream_upload_to_temp
from app.larm import LarmLeaseJournal
from app.logging_config import configure_logging
from app.maintenance import (
    idle_unload_loop,
    prune_ingested_files,
    prune_terminal_task_artifacts,
    prune_terminal_task_events,
)
from app.mcp import MCPRegistry
from app.model_catalog import (
    model_availability_item,
    model_execution_fingerprint,
    model_feature_profile,
)
from app.model_fingerprints import fingerprint_recorder
from app.model_quarantine import load_arbiter_record, load_quarantine, load_role_unfitness
from app.model_stats import load_model_stats
from app.providers import build_provider
from app.capability_tasks import (
    CapabilityTaskStore,
    capability_contracts_map,
    capability_tasks_router,
)
from app.repository import IdempotencyConflict, QueueFull, TaskRepository, request_lane
from app.resource_scheduler import ResourceScheduler
from app.sandbox import SandboxExecutor
from app.schemas import (
    AGENT_SKILLS,
    CONTRACT_VERSION,
    DEFAULT_AGENT_SKILLS,
    EGRESS_AGENT_SKILLS,
    AuthCheckResponse,
    BrokerCapabilitiesResponse,
    ClientTokenCreatedResponse,
    ClientTokenCreateRequest,
    ClientTokenInfo,
    ClientTokenListResponse,
    DashboardResourcesResponse,
    DashboardSummaryResponse,
    DashboardTaskDetail,
    DashboardTaskPage,
    DataClassification,
    EmbeddingLaneCapability,
    ExecutionPreset,
    ExecutionStrategy,
    FileAcceptedResponse,
    FileStateResponse,
    FileStatus,
    HealthResponse,
    MCPServerCapability,
    ModelAvailabilityResponse,
    ModelContextResponse,
    QueueReorderRequest,
    QueueResponse,
    ResidencyReport,
    SchedulingPolicy,
    System1Request,
    System1Response,
    TaskAcceptedResponse,
    TaskArtifactsResponse,
    TaskCreateRequest,
    TaskGroupStateResponse,
    TaskInvocationsResponse,
    TaskKind,
    TaskStateResponse,
    TaskStatus,
    ToolResultsRequest,
    UsageResponse,
    apply_default_timeout,
    attachment_file_id,
    classification_allows_cloud,
    run_code_available,
)
from app.startup import (
    auto_start_local_provider_servers,
    detect_total_vram_gb,
    ensure_admin_credential_for_exposed_host,
    publish_admin_credential_for_local_clients,
    timeout_coherence_warnings,
    vram_budget_mismatch,
    zero_cost_cloud_providers,
)
from app.state_lock import StateLock
from app.system1 import System1Service

# Las rutas /api/v1 que responden sin credencial (Client_API §3). Una petición
# mal formada a cualquier otra se contesta primero con la credencial.
# Rutas de trabajo que acepta un token de cliente (app/client_tokens.py). El
# resto de /api/v1 protegido es administración: cola, despachador, panel, uso,
# métricas y la propia gestión de tokens. tests/test_client_tokens.py comprueba
# que esta lista y la del test son la misma.
_CLIENT_API = {
    ("POST", "/api/v1/system1/judge"),
    ("POST", "/api/v1/tasks"),
    ("GET", "/api/v1/tasks/{task_id}"),
    ("DELETE", "/api/v1/tasks/{task_id}"),
    ("GET", "/api/v1/tasks/{task_id}/invocations"),
    ("GET", "/api/v1/tasks/{task_id}/artifacts"),
    ("GET", "/api/v1/tasks/{task_id}/artifacts/{artifact_id}"),
    ("POST", "/api/v1/tasks/{task_id}/tool_results"),
    ("GET", "/api/v1/groups/{group}"),
    ("POST", "/api/v1/files"),
    ("GET", "/api/v1/files/{file_id}"),
    ("GET", "/api/v1/files/{file_id}/markdown"),
    ("GET", "/api/v1/auth/check"),
}

_PUBLIC_API = {
    ("GET", "/api/v1/queue"),
    ("GET", "/api/v1/capabilities"),
    ("GET", "/api/v1/models"),
    ("GET", "/api/v1/models/availability"),
    ("GET", "/api/v1/models/context"),
}


async def larm_bridge_capabilities(provider: Any) -> dict[str, Any]:
    """Capacidades del puente LARM: solo se anuncia con catálogo vivo.

    Con el puente apagado, o con LARM sin responder, el broker no promete
    modelos `larm`: un cliente que lea `local_runtime_resolver: true` tiene que
    poder pedir un target y que exista."""
    bridge = getattr(provider, "larm", None)
    if bridge is None or not bridge.enabled:
        return {"local_runtime_resolver": False, "larm_contract_version": None}
    await bridge.resolver.refresh_catalog()
    return dict(bridge.capabilities())


async def reconcile_larm_leases(provider: Any, logger: logging.Logger) -> None:
    """Libera en LARM las leases que el diario dejó abiertas en el último cierre.

    Nunca impide arrancar: con LARM caído las filas siguen abiertas y se
    vuelven a intentar en el siguiente arranque; mientras, LARM las caduca
    por TTL."""
    bridge = getattr(provider, "larm", None)
    if bridge is None or not bridge.enabled or bridge.resolver.journal is None:
        return
    try:
        result = await asyncio.wait_for(bridge.resolver.reconcile(), timeout=60)
    except Exception as error:  # noqa: BLE001 - el arranque no depende de LARM
        logger.warning("larm.reconcile_skipped", extra={
            "event": "larm.reconcile_skipped", "error": type(error).__name__,
        })
        return
    if result["released"] or result["failed"]:
        logger.info("larm.reconciled", extra={"event": "larm.reconciled", **result})


def create_app(config: BrokerConfig | None = None, config_path: str | Path = "broker_config.yaml") -> FastAPI:
    """Única vía para construir la app; no existe instancia global a nivel de módulo.

    Cada llamada abre su propia BD y clientes de proveedores, así que crear apps
    implícitas al importar duplicaría recursos sin cierre. Producción:
    scripts/run_broker.py (propaga --config). Desarrollo con autoreload:
    `uvicorn app.main:create_app --factory`. config_path es además el YAML que
    el dashboard edita y recarga en caliente.
    """
    broker_config = config or load_config(config_path)
    ensure_admin_credential_for_exposed_host(broker_config)
    configure_logging(broker_config.logging)
    logger = logging.getLogger("ai_broker.http")
    publish_admin_credential_for_local_clients(broker_config, logger)
    db = Database(Path(broker_config.persistence.database), broker_config.persistence.journal_mode, defer_open=True)
    repository = TaskRepository(db)
    client_tokens = ClientTokenStore(db)
    dashboard_queries = DashboardQueryRepository(db)
    scheduler = ResourceScheduler(broker_config)
    # La selección adaptativa lee la evidencia operativa de esta misma BD;
    # el lambda difiere la consulta a cada selección (ventana configurable).
    provider = build_provider(
        broker_config,
        stats_loader=lambda: load_model_stats(db, window_days=broker_config.routing.stats_window_days),
        # Misma BD y mismo diferido: la cuarentena caduca sola, así que hay que
        # releerla en cada selección y no cachearla al arrancar.
        quarantine_loader=lambda: load_quarantine(db, broker_config.model_quarantine),
        # Aptitud por rol de consenso, releída igual en cada selección.
        role_fitness_loader=lambda: load_role_unfitness(db, broker_config.model_quarantine),
        arbiter_record_loader=lambda: load_arbiter_record(db, broker_config.model_quarantine),
        # Deja constancia de la configuración con la que se ejecuta cada modelo
        # y señala cuándo cambia (app.model_fingerprints): un modelo que empeora
        # porque le actualizaron la plantilla era hasta ahora indetectable.
        fingerprint_recorder=fingerprint_recorder(db),
    )
    # El proveedor enrutado permite que la descripción de figuras elija entre
    # todos los modelos con visión en vez de usar siempre un endpoint fijo.
    ingestion = IngestionService(db, broker_config, provider=provider)
    # Siempre construido: lee sandbox.* en vivo, así que activarlo/desactivarlo
    # desde el panel de Configuración aplica sin reiniciar el broker.
    sandbox = SandboxExecutor(broker_config)
    # Registro de servidores MCP. Se construye siempre; los procesos se lanzan
    # de forma perezosa, así que un servidor configurado y nunca usado no cuesta
    # nada, y uno roto no impide arrancar el broker.
    mcp_registry = MCPRegistry(broker_config.mcp)
    system1 = System1Service(
        broker_config, mcp_registry, getattr(provider, "ollama", None),
        getattr(provider, "_serial_inference_slot", None),
    )
    if hasattr(provider, "system1"):
        provider.system1 = system1
    larm_bridge = getattr(provider, "larm", None)
    if larm_bridge is not None:
        # Diario durable de leases: lo que permite liberar al arrancar las que
        # quedaron abiertas si el broker murió sirviendo un modelo LARM.
        larm_bridge.resolver.journal = LarmLeaseJournal(db)
    coordinator = ConsensusCoordinator(
        db, scheduler, provider=provider, ingestion=ingestion, sandbox=sandbox,
        mcp=mcp_registry,
    )

    @asynccontextmanager
    async def running_lifespan(app: FastAPI):
        if broker_config.server.host not in LOOPBACK_HOSTS:
            try:
                exposed_token = resolve_admin_token(broker_config)
            except AdminTokenLookupError:
                exposed_token = None
            if not exposed_token:
                # Solo alcanzable con allow_unauthenticated_lan=true: el guard
                # de arranque fail-closed ya rechazó el resto de casos.
                logger.warning(
                    "security.exposed_without_token",
                    extra={
                        "event": "security.exposed_without_token",
                        "host": broker_config.server.host,
                        "detail": (
                            "allow_unauthenticated_lan=true sin token admin: "
                            "la API completa queda abierta a la red"
                        ),
                    },
                )
        for aviso in timeout_coherence_warnings(broker_config):
            logger.warning(
                "config.timeout_incoherent",
                extra={"event": "config.timeout_incoherent", "detail": aviso},
            )
        for provider_id in zero_cost_cloud_providers(broker_config):
            logger.warning(
                "providers.cloud_zero_cost",
                extra={
                    "event": "providers.cloud_zero_cost",
                    "provider": provider_id,
                    "detail": (
                        f"El proveedor cloud '{provider_id}' no tiene precios configurados: "
                        "el coste reportado será 0 y el presupuesto (max_cost_usd) nunca cortará"
                    ),
                },
            )
        if broker_config.providers.ollama.enabled:
            detected_vram = await asyncio.to_thread(detect_total_vram_gb)
            vram_alert = vram_budget_mismatch(broker_config.resources.local_vram_budget_gb, detected_vram)
            if vram_alert:
                logger.warning(
                    "resources.vram_budget_mismatch",
                    extra={
                        "event": "resources.vram_budget_mismatch",
                        "budget_gb": broker_config.resources.local_vram_budget_gb,
                        "detected_gb": detected_vram,
                        "detail": vram_alert,
                    },
                )
        await auto_start_local_provider_servers(broker_config, logger)
        db.init_schema()
        repository.recover_interrupted_tasks(max_attempts=broker_config.processing.max_task_attempts)
        await reconcile_larm_leases(provider, logger)
        ingestion.cleanup_incoming()
        if broker_config.ingestion.enabled:
            # Conversiones interrumpidas por un reinicio: vuelven a la cola del
            # carril de ingesta (convertir otra vez es idempotente). Se cubren
            # los dos casos: las que ya tenían tarea y las de ficheros
            # pendientes anteriores a los carriles, que aún no la tienen.
            repository.requeue_interrupted_ingestion_tasks()
            for pending_file_id in ingestion.recover_pending():
                ingestion.enqueue(repository, pending_file_id)
            # Directorios de ficheros ya borrados que algo retuvo (antivirus,
            # indexador): sin esto un original confidencial podía quedarse en
            # disco hasta el siguiente borrado desde el panel.
            ingestion.purge_deleted_leftovers()
        pruned_events = prune_terminal_task_events(
            db, older_than_days=broker_config.persistence.events_retention_days
        )
        if pruned_events:
            logger.info(
                "maintenance.events_pruned",
                extra={"event": "maintenance.events_pruned", "removed": pruned_events},
            )
        pruned_artifacts = prune_terminal_task_artifacts(
            db,
            coordinator.artifacts.root,
            older_than_days=broker_config.persistence.artifacts_retention_days,
        )
        if pruned_artifacts:
            logger.info(
                "maintenance.artifacts_pruned",
                extra={"event": "maintenance.artifacts_pruned", "removed": pruned_artifacts},
            )
        pruned_files = prune_ingested_files(
            db,
            broker_config.ingestion.storage_dir,
            older_than_days=broker_config.persistence.files_retention_days,
        )
        if pruned_files:
            logger.info(
                "maintenance.files_pruned",
                extra={"event": "maintenance.files_pruned", "removed": pruned_files},
            )
        stop_dispatcher = asyncio.Event()
        dispatcher_task = None
        ingestion_dispatcher_task = None
        embedding_dispatcher_task = None
        cloud_dispatcher_task = None
        if broker_config.processing.auto_dispatch:
            dispatcher_task = asyncio.create_task(
                dispatcher_loop(
                    repository,
                    coordinator,
                    stop_dispatcher,
                    broker_config.processing.dispatcher_interval_seconds,
                )
            )
            if broker_config.ingestion.enabled:
                # Carril propio: nunca compite por el workflow único de
                # inferencia, y tiene su propio tope de concurrencia.
                ingestion_dispatcher_task = asyncio.create_task(
                    ingestion_dispatcher_loop(
                        repository,
                        ingestion,
                        stop_dispatcher,
                        broker_config.processing.dispatcher_interval_seconds,
                        broker_config.ingestion.max_concurrent,
                    )
                )
            embedding_lane = broker_config.processing.embedding_lane
            if embedding_lane.enabled:
                # Carril propio (contrato 2.12): un embedding no espera a que
                # termine la generación de chat en curso. La capacidad se fija
                # al arrancar; cambiarla pide reinicio, como la de la ingesta.
                embedding_dispatcher_task = asyncio.create_task(
                    embedding_dispatcher_loop(
                        repository,
                        coordinator,
                        stop_dispatcher,
                        broker_config.processing.dispatcher_interval_seconds,
                        embedding_lane.max_parallel,
                    )
                )
            cloud_lane = broker_config.processing.cloud_lane
            if cloud_lane.enabled:
                # Se arranca aunque «cloud primero» esté apagado: ese ajuste se
                # cambia desde el panel con el broker en marcha, y una tarea
                # encolada en el carril cloud sin bucle no correría nunca.
                cloud_dispatcher_task = asyncio.create_task(
                    cloud_dispatcher_loop(
                        repository,
                        coordinator,
                        stop_dispatcher,
                        broker_config.processing.dispatcher_interval_seconds,
                        cloud_lane.max_parallel,
                    )
                )
        # Descarga por inactividad: carril propio, con el mismo evento de
        # parada. Se arranca siempre que haya un Ollama al que preguntar, no
        # solo cuando el ajuste está puesto: el plazo y `unload_after_task` se
        # cambian desde el panel con el broker en marcha, y decidir aquí si el
        # bucle existe convertiría ese cambio en un reinicio obligatorio.
        idle_unload_task = None
        ollama_provider = getattr(provider, "ollama", None)
        if broker_config.providers.ollama.enabled and ollama_provider is not None:
            idle_unload_task = asyncio.create_task(
                idle_unload_loop(
                    repository,
                    ollama_provider.lifecycle,
                    broker_config,
                    stop_dispatcher,
                )
            )
        # En segundo plano: un servidor MCP que tarda en cargar su modelo no
        # retrasa el arranque del broker, y una tarea que lo pida antes espera
        # en el mismo cerrojo en vez de lanzar un segundo proceso.
        mcp_warm_up_task = asyncio.create_task(mcp_registry.warm_up())
        app.state.dispatcher_task = dispatcher_task
        app.state.ingestion_dispatcher_task = ingestion_dispatcher_task
        app.state.embedding_dispatcher_task = embedding_dispatcher_task
        app.state.cloud_dispatcher_task = cloud_dispatcher_task
        app.state.idle_unload_task = idle_unload_task
        try:
            yield
        finally:
            mcp_warm_up_task.cancel()
            await asyncio.gather(mcp_warm_up_task, return_exceptions=True)
            stop_dispatcher.set()
            pending_loops = [
                task
                for task in (
                    dispatcher_task, ingestion_dispatcher_task, embedding_dispatcher_task,
                    cloud_dispatcher_task, idle_unload_task,
                )
                if task is not None
            ]
            if pending_loops:
                await asyncio.gather(*pending_loops, return_exceptions=True)
            # Los sondeos en sombra son trabajo desechable: se cancelan antes
            # de cerrar el proveedor para no dejar peticiones en vuelo contra
            # clientes HTTP que están a punto de cerrarse.
            await coordinator.shadow_probe.shutdown()
            await ingestion.shutdown()
            # Los servidores MCP son procesos hijo: sin esto quedarían huérfanos
            # al parar el broker.
            await mcp_registry.aclose()
            await provider.close()
            db.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            with StateLock(db.path):
                async with running_lifespan(app):
                    yield
        finally:
            db.close()

    app = FastAPI(
        title="AI Broker",
        version="0.1.0",
        lifespan=lifespan,
        # Las rutas de documentación las registra FastAPI en `setup()` y no
        # admiten dependencias, así que se apagan aquí y se vuelven a declarar
        # más abajo detrás del guard admin.
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    if broker_config.server.cors_enabled:
        # Solo los orígenes declarados, y sin credenciales de navegador: la
        # autenticación del API es la cabecera `X-Admin-Token`, que la app
        # cliente pone a mano. Permitir cookies aquí expondría además la sesión
        # del panel a cualquiera de esos orígenes, que es otra cosa y nadie la
        # ha pedido. `expose_headers` no hace falta: el broker no devuelve
        # ninguna cabecera propia que un cliente tenga que leer.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(broker_config.server.cors_allow_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Admin-Token", "X-CSRF-Token"],
        )
    app.state.config = broker_config
    app.state.db = db
    app.state.repository = repository
    app.state.dashboard_queries = dashboard_queries
    app.state.scheduler = scheduler
    app.state.coordinator = coordinator
    app.state.provider = provider
    app.state.ingestion = ingestion
    app.state.system1 = system1

    def _dispatcher_state() -> str | None:
        if not broker_config.processing.auto_dispatch:
            return None
        task = getattr(app.state, "dispatcher_task", None)
        if task is None or task.done():
            return "stopped"
        return "running"

    # Caché de dependencias de salud compartida por /health, /health/ready y
    # el panel; vive lo que la app y usa los TTL de config.health.
    health_cache: HealthCache = {}

    async def _health_snapshot() -> HealthResponse:
        return await health_response(db, provider, _dispatcher_state(), broker_config, health_cache)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'none'",
        )
        return response

    @app.middleware("http")
    async def renew_dashboard_csrf_cookie(request: Request, call_next):
        response = await call_next(request)
        # Caducidad deslizante: cualquier tráfico del panel (fragmentos de
        # refresco incluidos) renueva el max_age de la cookie CSRF, para que
        # una pestaña abierta y activa no acabe en 403 por cookie expirada.
        if request.url.path.startswith("/dashboard") and "set-cookie" not in response.headers:
            token = request.cookies.get(CSRF_COOKIE_NAME)
            if valid_csrf_token_shape(token):
                set_csrf_cookie(response, token, secure=is_https(request))
        return response

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        logger.info(
            "http.request",
            extra={
                "event": "http.request",
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
                "client": request.client.host if request.client else None,
            },
        )
        return response

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    # Extensión capability-tasks (P108): aditiva y APAGADA por defecto;
    # no cambia ninguna petición de /tasks ni de System1.
    if broker_config.capability_tasks.enabled:
        from app.capability_tasks import LocalOpenAIExecutor

        capability_executor = LocalOpenAIExecutor(
            broker_config.providers.ollama.base_url,
            broker_config.capability_tasks.timeout_seconds,
        )
        app.include_router(
            capability_tasks_router(
                CapabilityTaskStore(db),
                capability_executor,
            )
        )

    app.include_router(
        create_dashboard_router(
            queries=dashboard_queries,
            repository=repository,
            coordinator=coordinator,
            provider=provider,
            scheduler=scheduler,
            config=broker_config,
            config_path=Path(config_path),
            health_loader=_health_snapshot,
            ingestion=ingestion,
        )
    )

    def _api_principal(request: Request) -> Principal:
        return verify_api_access(request, broker_config, client_tokens)

    def _require_task_owner(principal: Principal, task_id: str) -> None:
        """Un cliente solo ve sus tareas; la ajena responde como si no existiera."""
        if principal.is_admin:
            return
        try:
            owner = repository.task_owner(task_id)
        except KeyError:
            owner = None
        if owner is None or owner != principal.client_id:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")

    def _require_file_owner(principal: Principal, file_id: str, *, detail: str = "FILE_NOT_FOUND") -> None:
        if principal.is_admin:
            return
        try:
            owner = ingestion.file_owner(file_id)
        except KeyError:
            owner = None
        if owner is None or owner != principal.client_id:
            raise HTTPException(status_code=404, detail=detail)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_page(request: Request, exc: StarletteHTTPException):
        # Navegación del operador a una página del panel que no existe: página
        # explicada con salida. Todo lo demás (API, fragmentos, acciones)
        # conserva la respuesta JSON de siempre.
        if wants_dashboard_error_page(request, exc.status_code):
            try:
                # Sin sesión no se enseña el armazón del panel: una ruta que no
                # existe responde como siempre (JSON), igual que la API.
                verify_admin_access(request, broker_config)
            except HTTPException:
                return await http_exception_handler(request, exc)
            return dashboard_error_response(request, exc.status_code, exc.detail)
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        # FastAPI validates the body before the handler checks the token, so an
        # anonymous caller learnt the contract's field names from a 422. On a
        # protected route the credential is answered first.
        if request.url.path.startswith("/api/v1/") and (request.method, request.url.path) not in _PUBLIC_API:
            route = request.scope.get("route")
            template = getattr(route, "path", request.url.path)
            try:
                # Un token de cliente solo ve el 422 de las rutas que puede usar:
                # en las de administración, los nombres de campo son del operador.
                if (request.method, template) in _CLIENT_API:
                    _api_principal(request)
                else:
                    verify_admin_access(request, broker_config)
            except HTTPException as denied:
                return JSONResponse(status_code=denied.status_code, content={"detail": denied.detail})
        return JSONResponse(
            status_code=422,
            content={
                "code": "CONTRACT_VALIDATION_FAILED",
                "message": f"Request does not satisfy Broker contract {CONTRACT_VERSION}",
                "fields": jsonable_encoder(exc.errors(), custom_encoder={ValueError: str}),
            },
        )

    @app.post("/api/v1/system1/judge", response_model=System1Response)
    async def system1_judge(payload: System1Request, request: Request) -> System1Response:
        _api_principal(request)
        return await system1.judge(payload)

    @app.get("/api/v1/system1/metrics")
    async def system1_metrics(request: Request):
        verify_admin_access(request, broker_config)
        return system1.metrics()

    @app.post("/api/v1/tasks", response_model=TaskAcceptedResponse, status_code=202)
    def create_task(payload: TaskCreateRequest, response: Response, request: Request) -> TaskAcceptedResponse | JSONResponse:
        principal = _api_principal(request)
        if payload.content.inputs is None and not payload.content.prompt.strip():
            # El esquema exige longitud >= 1 y un prompt de solo espacios la
            # cumple: llegaba al modelo una petición vacía que se pagaba igual.
            # Se rechaza aquí y no en el esquema para no invalidar al releerlas
            # las tareas antiguas que ya se guardaron así.
            return JSONResponse(status_code=422, content={
                "code": "CONTRACT_VALIDATION_FAILED",
                "message": f"Request does not satisfy Broker contract {CONTRACT_VERSION}",
                "fields": [{
                    "type": "value_error", "loc": ["body", "content", "prompt"],
                    "msg": "Value error, content.prompt must contain non-whitespace text",
                }],
            })
        # Un cliente solo puede adjuntar sus ficheros. Se comprueba antes que
        # nada: el 404 es el mismo que el de un fichero que no existe.
        for attachment in payload.content.attachments:
            attached_id = attachment_file_id(attachment)
            if attached_id is not None:
                _require_file_owner(principal, attached_id, detail="ATTACHED_FILE_NOT_FOUND")
        # Antes de cualquier otra cosa: la petición que no trae plazo hereda el
        # del operador, y lo hace aquí para que se persista con la tarea en vez
        # de resolverse cada vez que alguien lea el plazo.
        payload = apply_default_timeout(
            payload, broker_config.processing.default_task_timeout_seconds
        )
        if payload.content.attachments and broker_config.ingestion.enabled:
            try:
                payload = ingestion.apply_attachment_policy(payload, egress_server_ids=mcp_registry.egress_server_ids())
            except AttachmentError as exc:
                status = 404 if exc.code == "ATTACHED_FILE_NOT_FOUND" else 409
                raise HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc)}) from exc
        inputs = payload.content.inputs
        if inputs is not None:
            # Depende de la configuración del broker, así que no cabe en el
            # esquema: se comprueba aquí, antes de encolar, con el mismo 422
            # que cualquier otra petición que el contrato no admite.
            batch_max = broker_config.processing.embedding_lane.batch_max
            if len(inputs) > batch_max:
                raise HTTPException(status_code=422, detail={
                    "code": "EMBEDDING_BATCH_TOO_LARGE",
                    "message": (
                        f"content.inputs trae {len(inputs)} textos y el máximo por lote es "
                        f"{batch_max} (capabilities.embedding_batch_max)"
                    ),
                    "batch_max": batch_max,
                })
        if not broker_config.sandbox.enabled and (
            "run_code" in payload.execution.agent.skills
            or "run_code" in payload.execution.proposer_skills
        ):
            # Fail-fast: sin sandbox la skill solo produciría errores de tool
            # en cada iteración del agente, gastando presupuesto.
            raise HTTPException(status_code=409, detail="SANDBOX_DISABLED")
        requested_mcp = payload.execution.agent.mcp_servers
        if requested_mcp:
            # Mismo criterio que el sandbox: lo que depende de la configuración
            # del broker se rechaza al crear, no al ejecutar. Aquí además está la
            # frontera de datos, que en las skills se aplica en el contrato y en
            # MCP no puede: qué servidor saca datos fuera lo declara el operador
            # en el YAML, no lo sabe el esquema.
            if not mcp_registry.config.enabled:
                raise HTTPException(status_code=409, detail="MCP_DISABLED")
            unknown = sorted(set(requested_mcp) - set(mcp_registry.server_ids()))
            if unknown:
                raise HTTPException(status_code=409, detail={
                    "code": "MCP_SERVER_UNKNOWN",
                    "message": "Servidores MCP no configurados o desactivados: " + ", ".join(unknown),
                })
            if not classification_allows_cloud(payload.risk.data_classification):
                egress = sorted(set(requested_mcp) & set(mcp_registry.egress_server_ids()))
                if egress:
                    raise HTTPException(status_code=409, detail={
                        "code": "MCP_SERVER_NOT_LOCAL",
                        "message": (
                            f"{payload.risk.data_classification.value} no admite servidores MCP "
                            "que saquen contenido de la máquina: " + ", ".join(egress)
                        ),
                    })
        if payload.content.attachments:
            if not broker_config.ingestion.enabled:
                raise HTTPException(status_code=409, detail="INGESTION_DISABLED")
            try:
                # Fail-fast: no se encola una tarea cuyos adjuntos no están 'ready';
                # el cliente sondea GET /api/v1/files/{id} hasta entonces.
                ingestion.check_attachments(payload)
            except AttachmentError as exc:
                status = 404 if exc.code == "ATTACHED_FILE_NOT_FOUND" else 409
                raise HTTPException(
                    status_code=status, detail={"code": exc.code, "message": str(exc)},
                ) from exc
            # Fail-fast (caso estático, resoluble sin esperar a "auto"): un CSV/TSV/XLSX
            # no se inyecta en el prompt (ver app.ingestion.detection.TABULAR_EXTENSIONS),
            # así que sin run_code disponible la tarea nunca podría procesarlo. Con
            # strategy=auto no se puede saber aún (se resuelve en el coordinador tras
            # clasificar) — run_code_available trata auto como disponible a propósito.
            if not run_code_available(payload.execution) and ingestion.has_tabular_attachments(payload):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "TABULAR_ATTACHMENT_REQUIRES_SANDBOX",
                        "message": (
                            "Esta tarea tiene un adjunto tabular (CSV/TSV/XLSX): necesita la "
                            "skill run_code (estrategia agent con run_code en "
                            "execution.agent.skills, o mixture_of_agents con run_code en "
                            "execution.proposer_skills) para poder procesarlo."
                        ),
                    },
                )
        try:
            task, created = repository.create_task(
                payload,
                queue_max_size=broker_config.processing.queue_max_size,
                kind=request_lane(payload, broker_config),
                client_id=principal.client_id,
            )
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail="IDEMPOTENCY_CONFLICT") from exc
        except QueueFull as exc:
            raise HTTPException(status_code=429, detail="QUEUE_FULL") from exc
        if created:
            coordinator.initialize_run(task.task_id, payload)
        else:
            response.status_code = 200
        return TaskAcceptedResponse(
            task_id=task.task_id,
            # Una repetición idempotente devuelve "la tarea original" (Client_API
            # §5.2): con su estado real, no un `queued` fijo que contradecía a
            # GET /tasks/{id} cuando la original ya había terminado.
            status=TaskStatus.queued if created else task.status,
            execution_strategy=payload.execution.strategy,
            execution_preset=payload.execution.preset,
            selection_mode=payload.execution.selection.mode,
            status_url=f"/api/v1/tasks/{task.task_id}",
            cancel_url=f"/api/v1/tasks/{task.task_id}",
        )

    @app.get("/api/v1/tasks/{task_id}", response_model=TaskStateResponse)
    def get_task(task_id: str, request: Request) -> TaskStateResponse:
        # La respuesta incluye result/progress (salida completa del modelo):
        # con token configurado es una lectura protegida, igual que las mutaciones.
        _require_task_owner(_api_principal(request), task_id)
        try:
            return repository.get_task(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from exc

    @app.get("/api/v1/tasks/{task_id}/invocations", response_model=TaskInvocationsResponse)
    def get_task_invocations(task_id: str, request: Request) -> TaskInvocationsResponse:
        """Qué modelos atendieron la tarea, con qué parámetros y a qué coste.

        Misma sesión y misma autorización que el resto de /api/v1: hasta ahora
        esta información solo existía bajo el panel de administración, que tiene
        otra autenticación y otro ciclo de vida, o dentro de `result`, que es un
        diccionario sin contrato."""
        _require_task_owner(_api_principal(request), task_id)
        try:
            return repository.list_task_invocations(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from exc

    @app.get("/api/v1/tasks/{task_id}/artifacts", response_model=TaskArtifactsResponse)
    def list_task_artifacts(task_id: str, request: Request) -> TaskArtifactsResponse:
        """Los ficheros que produjo la tarea, con su URL de descarga.

        Sin esto, una imagen generada por un modelo se guardaba en disco y no
        había forma de recogerla: no cabe en `result` —ese documento se lee
        entero en cada sondeo del estado— y ninguna ruta la servía. El listado
        es barato (una consulta) y la descarga va aparte, que es como se sirve
        cualquier binario."""
        _require_task_owner(_api_principal(request), task_id)
        try:
            return repository.list_task_artifacts(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from exc

    @app.get("/api/v1/tasks/{task_id}/artifacts/{artifact_id}")
    def download_task_artifact(task_id: str, artifact_id: str, request: Request) -> FileResponse:
        """Los bytes de un artefacto.

        El identificador se resuelve contra la fila de la BD, nunca contra una
        ruta que venga del cliente: por aquí no hay camino a otro fichero del
        disco. Un artefacto podado por retención responde 410 y no 404, porque
        la diferencia importa —existió y se borró a propósito, frente a nunca
        existió—."""
        _require_task_owner(_api_principal(request), task_id)
        try:
            path, filename, media_type = repository.artifact_path(task_id, artifact_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="ARTIFACT_NOT_FOUND") from exc
        if not path.is_file():
            raise HTTPException(status_code=410, detail="ARTIFACT_GONE")
        return FileResponse(path, media_type=media_type, filename=filename)

    @app.get("/api/v1/groups/{group}", response_model=TaskGroupStateResponse)
    def get_group_state(group: str, request: Request) -> TaskGroupStateResponse:
        """Estado agregado de una tirada etiquetada con `group`.

        Es lo que permite encolar las tareas de una tanda de golpe y sondear una
        sola cosa. Sin esto, un cliente con doscientas tareas tenía que sondear
        doscientos identificadores, y lo barato era mandarlas de una en una —que
        deja la cola vacía y desaprovecha la cola durable."""
        principal = _api_principal(request)
        try:
            return repository.get_group_state(
                group, client_id=principal.client_id, all_owners=principal.is_admin,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="GROUP_NOT_FOUND") from exc

    @app.delete("/api/v1/tasks/{task_id}", response_model=TaskStateResponse)
    def cancel_task(task_id: str, request: Request) -> TaskStateResponse:
        _require_task_owner(_api_principal(request), task_id)
        try:
            return repository.request_cancel(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from exc

    @app.post("/api/v1/tasks/{task_id}/tool_results", response_model=TaskStateResponse)
    def submit_tool_results(task_id: str, payload: ToolResultsRequest, request: Request) -> TaskStateResponse:
        """Passthrough: el cliente entrega los resultados de sus tools de dominio
        y el broker reanuda el bucle del agente re-encolando la tarea."""
        _require_task_owner(_api_principal(request), task_id)
        try:
            repository.resume_with_tool_results(
                task_id, [item.model_dump() for item in payload.tool_results],
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return repository.get_task(task_id)

    def _file_state_response(record) -> FileStateResponse:
        return FileStateResponse(
            file_id=record.id,
            status=FileStatus(record.status),
            filename=record.filename,
            kind=record.kind,
            engine=record.engine,
            size_bytes=record.size_bytes,
            sha256=record.sha256,
            meta=record.meta,
            error=record.error,
            created_at=datetime.fromisoformat(record.created_at),
            updated_at=datetime.fromisoformat(record.updated_at),
            # Un adjunto que no se convierte (una imagen) no tiene Markdown que
            # ofrecer: enlazarlo daría un 409 al primer clic.
            markdown_url=(
                f"/api/v1/files/{record.id}/markdown"
                if record.status == "ready" and record.markdown_path
                else None
            ),
            describe_images=record.describe_images,
            ocr=record.ocr,
            data_classification=record.data_classification,
            cloud_allowed=record.cloud_allowed,
            privacy_policy_known=record.privacy_policy_version > 0,
        )

    @app.post("/api/v1/files", response_model=FileAcceptedResponse, status_code=202)
    async def upload_file(
        request: Request,
        file: UploadFile,
        describe_images: bool | None = Form(default=None),
        ocr: bool = Form(default=False),
        data_classification: Annotated[DataClassification, Form()] = DataClassification.local_only,
        cloud_allowed: bool = Form(default=False),
    ) -> FileAcceptedResponse:
        """Sube un fichero y lo pone en cola de conversión a Markdown.

        `describe_images` decide si las figuras del documento se extraen y se
        describen con el modelo de visión. Omitirlo hereda la configuración del
        broker; describir imágenes es con diferencia la parte más cara de la
        conversión, y en documentos donde las figuras no aportan nada (sellos,
        logotipos, decoración) desactivarlo es la diferencia entre segundos y
        una espera larguísima.
        """
        principal = _api_principal(request)
        if not broker_config.ingestion.enabled:
            raise HTTPException(status_code=409, detail="INGESTION_DISABLED")
        max_bytes = broker_config.ingestion.max_file_mb * 1024 * 1024
        try:
            # Streaming a disco por chunks: un vídeo de gigabytes no pasa por RAM
            # y el límite corta la subida en cuanto se supera.
            temp_path = await stream_upload_to_temp(file, max_bytes, ingestion.incoming_dir)
        except IngestionError as exc:
            raise HTTPException(status_code=413, detail="INGEST_TOO_LARGE") from exc
        try:
            record, created = await asyncio.to_thread(
                ingestion.store_upload_from_file,
                file.filename or "fichero",
                temp_path,
                describe_images,
                ocr,
                data_classification,
                cloud_allowed,
                principal.client_id,
            )
        except (IngestionError, UnsupportedFormat) as exc:
            status = 415 if exc.code in {"INGEST_UNSUPPORTED_FORMAT", "INGEST_CONTENT_MISMATCH"} else 422
            raise HTTPException(
                status_code=status, detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"code": "FILE_PRIVACY_INVALID", "message": str(exc)}) from exc
        ingestion.enqueue(repository, record.id)
        return FileAcceptedResponse(
            file_id=record.id,
            status=FileStatus(record.status),
            filename=record.filename,
            size_bytes=record.size_bytes,
            sha256=record.sha256,
            created=created,
            status_url=f"/api/v1/files/{record.id}",
            describe_images=record.describe_images,
            ocr=record.ocr,
            data_classification=record.data_classification,
            cloud_allowed=record.cloud_allowed,
            privacy_policy_known=record.privacy_policy_version > 0,
        )

    @app.get("/api/v1/files/{file_id}", response_model=FileStateResponse)
    def get_file(file_id: str, request: Request) -> FileStateResponse:
        _require_file_owner(_api_principal(request), file_id)
        record = ingestion.get(file_id)
        if record is None:
            raise HTTPException(status_code=404, detail="FILE_NOT_FOUND")
        return _file_state_response(record)

    @app.get("/api/v1/files/{file_id}/markdown")
    def get_file_markdown(file_id: str, request: Request) -> PlainTextResponse:
        # Devuelve el documento convertido íntegro: lectura protegida, como
        # los resultados de tareas.
        _require_file_owner(_api_principal(request), file_id)
        record = ingestion.get(file_id)
        if record is None:
            raise HTTPException(status_code=404, detail="FILE_NOT_FOUND")
        if record.status != "ready" or not record.markdown_path:
            raise HTTPException(status_code=409, detail="FILE_NOT_READY")
        content = Path(record.markdown_path).read_text(encoding="utf-8")
        return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")

    @app.get("/api/v1/queue", response_model=QueueResponse)
    def get_queue(request: Request) -> QueueResponse:
        # Lectura abierta a propósito: solo ids, estados y posiciones — sin
        # prompts ni resultados. Reordenar (PATCH) sí exige credencial.
        queue = repository.list_queue()
        try:
            verify_admin_access(request, broker_config)
        except HTTPException:
            # `memory_wait` dice qué modelo pidió cada tarea y qué hay cargado:
            # con tokens por cliente, eso es información de otros clientes.
            # Solo lo ve el operador (o cualquiera si el broker no pide token).
            for item in (*queue.pending, *queue.active):
                item.memory_wait = None
        return queue

    @app.patch("/api/v1/queue", response_model=QueueResponse)
    def reorder_queue(payload: QueueReorderRequest, request: Request) -> QueueResponse:
        verify_admin_access(request, broker_config)
        try:
            return repository.reorder_queue(payload.task_ids)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/dispatcher/tick")
    async def dispatcher_tick(request: Request) -> dict[str, str | None]:
        verify_admin_access(request, broker_config)
        task_id = await coordinator.process_next(repository)
        if task_id is None and broker_config.processing.embedding_lane.enabled:
            # Sin inferencia pendiente avanza un embedding: con el carril
            # activo, un cliente que ya usaba este tick para sus embeddings
            # seguiría viéndolos en cola para siempre.
            task_id = await _embedding_tick()
        if task_id is None and broker_config.processing.cloud_lane.enabled:
            task_id = await _cloud_tick()
        return {"task_id": task_id}

    async def _cloud_tick() -> str | None:
        task_id = await asyncio.to_thread(
            repository.claim_next_cloud_task,
            broker_config.processing.cloud_lane.max_parallel,
        )
        if task_id is not None:
            await coordinator.process_task(repository, task_id)
        return task_id

    @app.post("/api/v1/dispatcher/cloud/tick")
    async def cloud_dispatcher_tick(request: Request) -> dict[str, str | None]:
        """Avanza el carril cloud una tarea (con auto_dispatch apagado)."""
        verify_admin_access(request, broker_config)
        if not broker_config.processing.cloud_lane.enabled:
            raise HTTPException(status_code=409, detail="CLOUD_LANE_DISABLED")
        return {"task_id": await _cloud_tick()}

    async def _embedding_tick() -> str | None:
        task_id = await asyncio.to_thread(
            repository.claim_next_embedding_task,
            broker_config.processing.embedding_lane.max_parallel,
        )
        if task_id is not None:
            await coordinator.process_task(repository, task_id)
        return task_id

    @app.post("/api/v1/dispatcher/embedding/tick")
    async def embedding_dispatcher_tick(request: Request) -> dict[str, str | None]:
        """Avanza el carril de embeddings una tarea (con auto_dispatch apagado)."""
        verify_admin_access(request, broker_config)
        if not broker_config.processing.embedding_lane.enabled:
            raise HTTPException(status_code=409, detail="EMBEDDING_LANE_DISABLED")
        return {"task_id": await _embedding_tick()}

    @app.post("/api/v1/dispatcher/ingestion/tick")
    async def ingestion_dispatcher_tick(request: Request) -> dict[str, str | None]:
        """Avanza el carril de ingesta una conversión.

        Contrapartida de /dispatcher/tick para el otro carril: con
        auto_dispatch desactivado, es la única forma de que una conversión
        progrese sin esperar al bucle de fondo."""
        verify_admin_access(request, broker_config)
        if not broker_config.ingestion.enabled:
            raise HTTPException(status_code=409, detail="INGESTION_DISABLED")
        claimed = await asyncio.to_thread(
            repository.claim_next_ingestion_task, broker_config.ingestion.max_concurrent,
        )
        if claimed is None:
            return {"task_id": None, "file_id": None}
        task_id, file_id = claimed
        await ingestion.run_task(repository, task_id, file_id)
        return {"task_id": task_id, "file_id": file_id}

    @app.get("/api/v1/models")
    async def list_models() -> dict[str, object]:
        return {"models": await provider.models()}

    @app.get("/api/v1/models/availability", response_model=ModelAvailabilityResponse)
    async def model_availability(
        provider_filter: str | None = Query(default=None, alias="provider", min_length=1, max_length=64),
        deployment_filter: str | None = Query(default=None, alias="deployment", min_length=1, max_length=64),
        capability: str | None = Query(default=None, min_length=1, max_length=64),
        only_dispatchable: bool = Query(default=False),
    ) -> ModelAvailabilityResponse:
        checked_at = datetime.now(timezone.utc)
        catalog = await provider.models()
        health = await provider.health()
        items = [
            model_availability_item(entry, health)
            for entry in catalog
            if provider_filter is None or str(entry.get("provider") or "").lower() == provider_filter.lower()
            if deployment_filter is None or str(entry.get("deployment") or "").lower() == deployment_filter.lower()
            if capability is None or capability.lower() in {str(item).lower() for item in entry.get("capabilities") or []}
        ]
        if only_dispatchable:
            items = [item for item in items if item.dispatchable]
        counts = {"online": 0, "offline": 0, "unknown": 0, "incompatible": 0, "dispatchable": 0}
        for item in items:
            counts[item.availability] += 1
            if item.dispatchable:
                counts["dispatchable"] += 1
        return ModelAvailabilityResponse(checked_at=checked_at, items=items, counts=counts)

    @app.get("/api/v1/models/context", response_model=ModelContextResponse)
    async def model_context(
        provider_id: str = Query(alias="provider", min_length=1, max_length=64),
        deployment: str = Query(min_length=1, max_length=64),
        model: str = Query(min_length=1, max_length=128),
    ) -> ModelContextResponse:
        catalog = await provider.models()
        entry = next(
            (
                item for item in catalog
                if str(item.get("provider") or "").lower() == provider_id.lower()
                and str(item.get("deployment") or "").lower() == deployment.lower()
                and str(item.get("name") or "") == model
            ),
            None,
        )
        if entry is None:
            raise HTTPException(status_code=404, detail="MODEL_NOT_FOUND")
        context_window = entry.get("context_window")
        try:
            context_window = int(context_window) if context_window is not None else None
        except (TypeError, ValueError):
            context_window = None
        return ModelContextResponse(
            provider=str(entry.get("provider") or provider_id),
            deployment=str(entry.get("deployment") or deployment),
            model=str(entry.get("name") or model),
            context_window=context_window,
            context_window_known=context_window is not None,
            capabilities=list(entry.get("capabilities") or []),
            **model_feature_profile(entry),
            compatibility=entry.get("compatibility"),
            compatibility_checked_at=entry.get("compatibility_checked_at"),
            compatibility_error=entry.get("compatibility_error"),
            execution_fingerprint=model_execution_fingerprint(entry),
        )

    @app.get("/api/v1/capabilities", response_model=BrokerCapabilitiesResponse)
    async def capabilities() -> BrokerCapabilitiesResponse:
        larm_capabilities = await larm_bridge_capabilities(provider)
        return BrokerCapabilitiesResponse(
            capability_tasks=broker_config.capability_tasks.enabled,
            capability_contracts=capability_contracts_map() if broker_config.capability_tasks.enabled else None,
            **larm_capabilities,
            system1_judgments=broker_config.system1.enabled,
            system1_semantic_routing=broker_config.system1.enabled and broker_config.system1.routing.enabled,
            system1_evaluation=broker_config.system1.enabled,
            contract_version=CONTRACT_VERSION,
            strategies=[
                ExecutionStrategy.single,
                ExecutionStrategy.mixture_of_agents,
                ExecutionStrategy.agent,
            ] + ([ExecutionStrategy.auto] if broker_config.strategy_router.enabled else []),
            presets={
                "single": [ExecutionPreset.fast],
                "mixture_of_agents": [ExecutionPreset.fast, ExecutionPreset.slow],
                "agent": [ExecutionPreset.fast],
            },
            scheduling_by_preset={
                "fast": [SchedulingPolicy.sequential],
                "slow": [
                    SchedulingPolicy.adaptive,
                    SchedulingPolicy.parallel,
                    SchedulingPolicy.waves,
                    SchedulingPolicy.sequential,
                ],
            },
            max_active_workflows=broker_config.processing.max_active_workflows,
            max_parallel_invocations=scheduler.max_parallel_invocations(),
            exact_target_model=True,
            task_timeout=True,
            prompt_compression_override=True,
            agent_skills=list(AGENT_SKILLS if broker_config.sandbox.enabled else DEFAULT_AGENT_SKILLS),
            agent_skills_egress=sorted(EGRESS_AGENT_SKILLS),
            sandbox_run_code=broker_config.sandbox.enabled,
            proposer_skills=True,
            client_tool_passthrough=True,
            task_dependencies=True,
            task_group_status=True,
            mcp_servers=[
                MCPServerCapability(id=server.id, data_boundary=server.data_boundary)
                for server in broker_config.mcp.servers
                if broker_config.mcp.enabled and server.enabled
            ],
            auto_strategy=broker_config.strategy_router.enabled,
            confidence_escalation=(
                broker_config.strategy_router.enabled
                and broker_config.strategy_router.confidence_escalation
            ),
            adaptive_strategy_learning=(
                broker_config.strategy_router.enabled
                and broker_config.strategy_router.adaptive_learning
            ),
            file_ingestion=broker_config.ingestion.enabled,
            ingestion_formats=ALLOWED_FORMATS if broker_config.ingestion.enabled else {},
            long_context_map_reduce=True,
            derived_data_boundary=True,
            work_lanes=(
                [TaskKind.inference]
                + ([TaskKind.ingestion] if broker_config.ingestion.enabled else [])
                + ([TaskKind.embedding] if broker_config.processing.embedding_lane.enabled else [])
                + ([TaskKind.cloud] if broker_config.processing.cloud_lane.enabled else [])
            ),
            # Contrato 2.12. El lote se anuncia siempre (no depende del carril);
            # el carril, solo si está activo.
            embedding_batch_max=broker_config.processing.embedding_lane.batch_max,
            embedding_lane=(
                EmbeddingLaneCapability(
                    max_parallel=broker_config.processing.embedding_lane.max_parallel,
                    batch_max=broker_config.processing.embedding_lane.batch_max,
                )
                if broker_config.processing.embedding_lane.enabled
                else None
            ),
            generation_determinism=True,
            exclude_from_model_learning=True,
            invocation_telemetry=True,
            execution_fingerprint=True,
            task_artifacts=True,
            auxiliary_invocations=broker_config.shadow_probe.enabled,
            auxiliary_invocations_optout=True,
            invocation_contract=True,
            prompt_compression_echo=True,
            canonical_artifacts=True,
        )

    @app.get("/api/v1/usage", response_model=UsageResponse)
    def get_usage(
        request: Request,
        month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    ) -> UsageResponse:
        # Gasto, tokens y latencias por proveedor: no lleva prompts, pero
        # describe cuánto y con quién trabajas. Protegido desde 2026-09.
        verify_admin_access(request, broker_config)
        selected_month = month or datetime.now(timezone.utc).strftime("%Y-%m")
        try:
            return dashboard_queries.usage(selected_month)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="INVALID_MONTH") from error

    @app.get("/api/v1/dashboard/summary", response_model=DashboardSummaryResponse)
    def dashboard_summary(
        request: Request,
        window_hours: int = Query(default=24, ge=1, le=24 * 90),
    ) -> DashboardSummaryResponse:
        # Volumen, tasa de exito y coste agregados. Sus vecinos de
        # /api/v1/dashboard/* siempre exigieron credencial; este no, sin que
        # hubiera decisión escrita detrás. Protegido desde 2026-09.
        verify_admin_access(request, broker_config)
        return dashboard_queries.summary(
            window_hours=window_hours, lane_capacities=lane_capacities(broker_config),
        )

    @app.get("/api/v1/dashboard/tasks", response_model=DashboardTaskPage)
    def dashboard_tasks(
        request: Request,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        status: TaskStatus | None = None,
        origin: str | None = Query(default=None, min_length=1, max_length=64),
        # Carril de trabajo: inference o ingestion. Sin valor, ambos.
        kind: TaskKind | None = None,
    ) -> DashboardTaskPage:
        verify_admin_access(request, broker_config)
        return dashboard_queries.list_tasks(
            page=page,
            page_size=page_size,
            status=status,
            origin=origin,
            kind=kind,
        )

    @app.get("/api/v1/dashboard/tasks/{task_id}", response_model=DashboardTaskDetail)
    def dashboard_task_detail(task_id: str, request: Request) -> DashboardTaskDetail:
        # Devuelve request_json (el prompt íntegro) y result_json: lectura
        # protegida cuando hay token configurado.
        verify_admin_access(request, broker_config)
        try:
            return dashboard_queries.task_detail(task_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND") from error

    @app.get("/api/v1/dashboard/resources", response_model=DashboardResourcesResponse)
    async def dashboard_resources(request: Request) -> DashboardResourcesResponse:
        # Presupuesto de VRAM, modelos cargados y paralelismo: inventario del
        # hardware de quien hospeda el broker. Protegido desde 2026-09.
        verify_admin_access(request, broker_config)
        return await load_dashboard_resources(provider, scheduler, broker_config)

    @app.get("/api/v1/dashboard/residency", response_model=ResidencyReport)
    async def dashboard_residency(request: Request) -> ResidencyReport:
        verify_admin_access(request, broker_config)
        return await load_dashboard_residency(provider, broker_config)

    @app.get("/api/v1/auth/check", response_model=AuthCheckResponse)
    def auth_check(request: Request) -> AuthCheckResponse:
        """Comprueba una credencial admin sin efectos secundarios.

        Existe porque sin él no había forma barata de validar un token: un
        cliente que quería comprobarlo acababa llamando a /health o
        /capabilities —abiertos a propósito— y daba por bueno cualquier
        cadena. Con token configurado responde 403 a quien no lo traiga.

        `auth_required=false` es el otro medio caso: el broker no pide
        credencial (loopback sin token, u opt-out LAN), así que el cliente
        debe decir "este broker no exige token" en vez de "token válido".
        """
        principal = _api_principal(request)
        if not principal.is_admin:
            return AuthCheckResponse(auth_required=True, scope="client", client_name=principal.name)
        try:
            configured = resolve_admin_token(broker_config) is not None
        except AdminTokenLookupError:
            # verify_admin_access ya decidió que se podía pasar: en loopback
            # (o con el opt-out) un keyring roto equivale a "sin token"; fuera
            # de ahí habría respondido 503 y no se llega a esta línea.
            configured = False
        return AuthCheckResponse(auth_required=configured)

    def _client_token_info(token: ClientToken) -> ClientTokenInfo:
        return ClientTokenInfo(
            id=token.id, name=token.name, token_prefix=token.token_prefix,
            created_at=datetime.fromisoformat(token.created_at),
            revoked_at=datetime.fromisoformat(token.revoked_at) if token.revoked_at else None,
            last_used_at=datetime.fromisoformat(token.last_used_at) if token.last_used_at else None,
            active=token.revoked_at is None,
        )

    @app.post("/api/v1/admin/client-tokens", response_model=ClientTokenCreatedResponse, status_code=201)
    def create_client_token(payload: ClientTokenCreateRequest, request: Request) -> ClientTokenCreatedResponse:
        """Emite un token de cliente. El token en claro solo sale en esta respuesta."""
        verify_admin_access(request, broker_config)
        try:
            token, secret = client_tokens.create(payload.name)
        except ClientTokenError as exc:
            status = 409 if exc.code == "CLIENT_TOKEN_NAME_TAKEN" else 422
            raise HTTPException(status_code=status, detail={"code": exc.code, "message": str(exc)}) from exc
        logger.info(
            "client_token.created",
            extra={"event": "client_token.created", "client_id": token.id, "client_name": token.name},
        )
        return ClientTokenCreatedResponse(**_client_token_info(token).model_dump(), token=secret)

    @app.get("/api/v1/admin/client-tokens", response_model=ClientTokenListResponse)
    def list_client_tokens(request: Request) -> ClientTokenListResponse:
        verify_admin_access(request, broker_config)
        return ClientTokenListResponse(items=[_client_token_info(t) for t in client_tokens.list()])

    @app.delete("/api/v1/admin/client-tokens/{token_id}", response_model=ClientTokenInfo)
    def revoke_client_token(token_id: str, request: Request) -> ClientTokenInfo:
        """Revoca un token. Deja de valer en la siguiente petición; sus tareas siguen ahí."""
        verify_admin_access(request, broker_config)
        try:
            token = client_tokens.revoke(token_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="CLIENT_TOKEN_NOT_FOUND") from exc
        logger.info(
            "client_token.revoked",
            extra={"event": "client_token.revoked", "client_id": token.id, "client_name": token.name},
        )
        return _client_token_info(token)

    # --- Documentación del API, detrás de credencial -------------------------
    # FastAPI la sirve abierta por defecto. El esquema enumera cada ruta, sus
    # parámetros y sus modelos: es el mapa del broker, y no tiene por qué
    # leerlo quien no puede usarlo.
    #
    # Swagger UI y ReDoc piden `/openapi.json` desde el navegador y no pueden
    # añadir la cabecera `X-Admin-Token`, así que abrir /docs a mano exige la
    # cookie de sesión del panel (pasar antes por /dashboard/login). Un cliente
    # programático usa la cabecera contra /openapi.json y no necesita la UI.

    @app.get("/openapi.json", include_in_schema=False)
    def openapi_schema(request: Request) -> JSONResponse:
        verify_admin_access(request, broker_config)
        return JSONResponse(app.openapi())

    @app.get("/docs", include_in_schema=False)
    def swagger_ui(request: Request) -> HTMLResponse:
        verify_admin_access(request, broker_config)
        return get_swagger_ui_html(
            openapi_url="/openapi.json",
            title=f"{app.title} - API",
            oauth2_redirect_url="/docs/oauth2-redirect",
        )

    @app.get("/docs/oauth2-redirect", include_in_schema=False)
    def swagger_ui_oauth2_redirect(request: Request) -> HTMLResponse:
        verify_admin_access(request, broker_config)
        return get_swagger_ui_oauth2_redirect_html()

    @app.get("/redoc", include_in_schema=False)
    def redoc_ui(request: Request) -> HTMLResponse:
        verify_admin_access(request, broker_config)
        return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - API")

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return await _health_snapshot()

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/health/ready", response_model=HealthResponse)
    async def ready(response: Response) -> HealthResponse:
        snapshot = await _health_snapshot()
        # No listo sin SQLite ni con el bucle de despacho muerto: aceptar
        # tareas que nadie va a despachar sería un 200 engañoso. Los
        # proveedores caídos solo degradan: encolar sigue siendo válido.
        dispatcher = snapshot.dependencies.get("dispatcher")
        if snapshot.dependencies["sqlite"].status == "unavailable" or (
            dispatcher is not None and dispatcher.status == "unavailable"
        ):
            response.status_code = 503
        return snapshot

    return app

