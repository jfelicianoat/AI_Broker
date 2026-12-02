from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal, cast, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: Versión vigente del contrato con los clientes. Única fuente: la publican
#: `GET /api/v1/capabilities` y `GET /health`. No es la versión del paquete
#: (pyproject), que no sigue al contrato.
CONTRACT_VERSION = "2.12"


class StrictBaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class System1Target(StrictBaseModel):
    """Pins the judge for evaluation: that provider only, no fallback."""
    provider: Literal["ollama_system1", "laya_mcp"]
    # None = the model the operator configured for that provider.
    model: str | None = Field(default=None, min_length=1, max_length=200)


class System1Request(StrictBaseModel):
    use_case: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    input: dict[str, Any] = Field(min_length=1)
    decision_type: Literal["binary", "choice", "score"]
    options: list[str] = Field(default_factory=list, max_length=20)
    criteria: dict[str, str] = Field(default_factory=dict)
    rubric: list[str] = Field(default_factory=list, max_length=20)
    instructions: str | None = Field(default=None, min_length=1, max_length=4000)
    threshold_profile: str | None = Field(default=None, max_length=128)
    # Closed by default, including MCP tools declared egress and remote Ollama models.
    cloud_allowed: bool = False
    target: System1Target | None = None

    @model_validator(mode="after")
    def validate_decision_shape(self) -> System1Request:
        if len(set(self.options)) != len(self.options) or any(not option.strip() for option in self.options):
            raise ValueError("options must contain distinct nonempty labels")
        if self.decision_type == "choice":
            if len(self.options) < 2 or self.rubric:
                raise ValueError("choice requires at least two options and no rubric")
            if self.criteria and set(self.criteria) != set(self.options):
                raise ValueError("criteria must describe exactly the options")
        elif self.decision_type == "score":
            if len(self.rubric) < 2 or self.options or self.criteria or any(not level.strip() for level in self.rubric):
                raise ValueError("score requires at least two ordinal rubric levels and no options/criteria")
        elif self.options or self.criteria or self.rubric:
            raise ValueError("binary does not accept options, criteria or rubric")
        return self


class System1Alternative(StrictBaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    value: bool | str | float
    confidence: float = Field(strict=True, ge=0, le=1, allow_inf_nan=False)


class System1ModelJudgment(StrictBaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: bool | str | float
    confidence: float = Field(strict=True, ge=0, le=1, allow_inf_nan=False)
    alternatives: list[System1Alternative] = Field(default_factory=list, max_length=20)


class System1Attempt(StrictBaseModel):
    provider: str
    model: str | None = None
    latency_ms: float
    reason_code: str | None = None
    tokens_input: int | None = None
    tokens_output: int | None = None
    # Raw scores of a valid judgment, also when the threshold rejected it.
    # Evidence for calibration, never a decision to act on: that is the
    # top-level `decision`, set only when `accepted`.
    decision: bool | str | float | None = None
    confidence: float | None = None
    alternatives: list[System1Alternative] = Field(default_factory=list)
    # native: probabilities measured by the runtime (Nimble, Laya).
    # self_reported: numbers a generative model wrote itself; never accepted.
    score_source: Literal["native", "self_reported"] | None = None


class System1Response(StrictBaseModel):
    use_case: str
    decision: bool | str | float | None = None
    confidence: float | None = None
    confidence_is_calibrated: bool = False
    alternatives: list[System1Alternative] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    latency_ms: float = 0
    fallback_used: bool = False
    reason_code: str | None = None
    accepted: bool = False
    attempts: list[System1Attempt] = Field(default_factory=list)


class TaskStatus(str, Enum):
    queued = "queued"
    routing = "routing"
    planning = "planning"
    resource_planning = "resource_planning"
    chunking = "chunking"
    generating = "generating"
    proposing = "proposing"
    evaluating = "evaluating"
    debating = "debating"
    synthesizing = "synthesizing"
    verifying = "verifying"
    # Estado propio del carril de ingesta: la conversión de un fichero a
    # Markdown está en marcha. Ocupa la máquina, así que cuenta como trabajo
    # activo, pero no consume el workflow único de la inferencia.
    converting = "converting"
    waiting_for_tools = "waiting_for_tools"
    # La tarea cabe en el presupuesto, pero ahora mismo no hay memoria libre:
    # algo la ocupa (otro proceso, un modelo cargado a mano en LM Studio). No
    # es un fallo y no consume el workflow único — espera su turno mientras el
    # resto de la cola sigue avanzando.
    waiting_for_memory = "waiting_for_memory"
    # La tarea declara depender de otras que aún no han terminado. Hermano de
    # `waiting_for_memory`: no es un fallo, no consume el workflow único y no
    # pierde el sitio en la cola. Se distingue de aquel en que aquí lo que falta
    # es trabajo ajeno, no máquina.
    waiting_for_dependencies = "waiting_for_dependencies"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


TERMINAL_STATUSES = {TaskStatus.completed, TaskStatus.failed, TaskStatus.cancelled}


class TaskKind(str, Enum):
    """Carril al que pertenece una unidad de trabajo.

    Los dos comparten cola, historial y panel —era el objetivo: ver la carga
    real de la máquina en un solo sitio— pero NO comparten capacidad. La
    inferencia mantiene su invariante de un único workflow activo; la ingesta
    tiene su propia concurrencia. Sin esta separación, subir un PDF congelaría
    la cola de inferencia.
    """

    inference = "inference"
    ingestion = "ingestion"
    # Contrato 2.12. Las tareas `inference_kind: embedding` corren aquí cuando
    # el carril está activo (processing.embedding_lane). Un embedding dura
    # décimas de segundo y antes hacía cola detrás de una generación de minutos:
    # con una tarea por fragmento, indexar unas notas llevaba horas.
    embedding = "embedding"
    # Tareas single que van a un modelo remoto (processing.cloud_lane). Corren
    # en paralelo y sin tocar la GPU; si ningún remoto responde, la tarea pasa
    # a `inference` en vez de fallar.
    cloud = "cloud"


# Carriles cuya fila lleva un TaskCreateRequest en `request_json`. La ingesta
# guarda un descriptor de conversión y validarlo como petición reventaría.
REQUEST_CARRYING_KINDS = frozenset({TaskKind.inference, TaskKind.embedding, TaskKind.cloud})

# Política de privacidad fail-closed: solo lo que se ejecuta en esta máquina
# cuenta como local ("bootstrap" es el proveedor fake in-process). Cualquier
# otro deployment ("cloud", "api" o valores futuros) se trata como externo y
# exige cloud_allowed=true.
LOCAL_DEPLOYMENTS = {"local", "bootstrap"}


def is_local_deployment(deployment: str | None) -> bool:
    return str(deployment or "").strip().lower() in LOCAL_DEPLOYMENTS


class ExecutionStrategy(str, Enum):
    single = "single"
    mixture_of_agents = "mixture_of_agents"
    agent = "agent"
    # El broker elige la estrategia concreta (meta-router); requiere
    # strategy_router.enabled en la configuración.
    auto = "auto"


# Skills técnicas genéricas ejecutables por el broker en la estrategia agent.
# Son deliberadamente neutrales al dominio: la orquestación de negocio sigue
# perteneciendo a las apps cliente.
#
# Cada una declara por dónde salen sus datos: "egress" saca contenido de la
# tarea de esta máquina, "local" se resuelve dentro (el sandbox de run_code
# corre con --network none). Sin esta tabla la frontera de datos era una
# promesa a medias: `local_only` apagaba los proveedores cloud por validación y
# acto seguido `web_search` mandaba el texto de la consulta a un buscador. La
# lista de skills se DERIVA de aquí a propósito, para que no pueda existir una
# skill sin declarar su frontera.
AGENT_SKILL_DATA_BOUNDARY: dict[str, Literal["local", "egress"]] = {
    "web_search": "egress",
    "fetch_url": "egress",
    "calculator": "local",
    "current_datetime": "local",
    "run_code": "local",
}
AGENT_SKILLS = tuple(AGENT_SKILL_DATA_BOUNDARY)
EGRESS_AGENT_SKILLS = frozenset(
    name for name, boundary in AGENT_SKILL_DATA_BOUNDARY.items() if boundary == "egress"
)
# run_code queda fuera del default: requiere sandbox.enabled y Docker en
# marcha, así que solo participa cuando la tarea lo pide explícitamente.
DEFAULT_AGENT_SKILLS = ("web_search", "fetch_url", "calculator", "current_datetime")


class ExecutionPreset(str, Enum):
    fast = "fast"
    slow = "slow"
    standard = "standard"
    verified = "verified"
    high_stakes = "high_stakes"


class SchedulingPolicy(str, Enum):
    adaptive = "adaptive"
    parallel = "parallel"
    waves = "waves"
    sequential = "sequential"


class SelectionMode(str, Enum):
    auto = "auto"
    manual = "manual"
    hybrid = "hybrid"


class OutputFormat(str, Enum):
    markdown = "markdown"
    json = "json"
    text = "text"


class InferenceKind(str, Enum):
    chat = "chat"
    embedding = "embedding"


class DataClassification(str, Enum):
    public = "public"
    internal = "internal"
    confidential = "confidential"
    local_only = "local_only"


# Clasificaciones que obligan a quedarse en esta máquina. `confidential` entra
# aquí desde 2026-07-26: hasta entonces el nombre prometía una frontera que no
# cumplía (solo marcaba high_stakes para el meta-router de estrategia, y la
# tarea podía salir a cloud igual que una `internal`).
LOCAL_ONLY_CLASSIFICATIONS = frozenset(
    {DataClassification.confidential, DataClassification.local_only}
)


def classification_allows_cloud(classification: DataClassification) -> bool:
    """Única fuente de verdad de la frontera de datos.

    `data_classification` es el mando de privacidad del contrato: lo declara la
    app cliente y de él se derivan los demás cerrojos (cloud_allowed y
    allowed_providers) cuando el cliente no se pronuncia sobre ellos."""
    return classification not in LOCAL_ONLY_CLASSIFICATIONS


class FilePrivacyPolicy(StrictBaseModel):
    """Permiso del documento, elegido antes de cualquier conversión."""

    data_classification: DataClassification = DataClassification.local_only
    cloud_allowed: bool = False

    @model_validator(mode="after")
    def validate_document_privacy(self) -> FilePrivacyPolicy:
        if self.cloud_allowed and not classification_allows_cloud(self.data_classification):
            raise ValueError("Un documento confidencial o solo local no puede autorizar el uso de la nube")
        return self


# Adjuntos de fichero ingeridos por el broker (POST /api/v1/files). El único
# tipo soportado: referencia por file_id a un fichero ya convertido a Markdown.
BROKER_FILE_ATTACHMENT_TYPE = "broker_file"
BROKER_FILE_URI_PREFIX = "broker://files/"


class FileStatus(str, Enum):
    received = "received"
    converting = "converting"
    ready = "ready"
    failed = "failed"


class ContentAttachment(StrictBaseModel):
    type: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=255)
    content: str | None = None
    uri: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_content_or_uri(self) -> ContentAttachment:
        if not self.content and not self.uri and not self.metadata.get("file_id"):
            raise ValueError("attachment requires content, uri or metadata.file_id")
        return self


def attachment_file_id(attachment: ContentAttachment) -> str | None:
    """file_id de un adjunto broker_file (metadata.file_id o uri broker://files/...)."""
    candidate = attachment.metadata.get("file_id")
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    if attachment.uri and attachment.uri.startswith(BROKER_FILE_URI_PREFIX):
        return attachment.uri[len(BROKER_FILE_URI_PREFIX):] or None
    return None


class InlineImage(StrictBaseModel):
    """Una imagen adjunta viajando entera dentro de la petición.

    No es un campo del contrato público: lo rellena el broker al expandir la
    tarea (app.ingestion.service.expand_request) y lo consumen los adapters de
    proveedor, cada uno en su dialecto. Un cliente que lo mande se rechaza —ver
    `reject_broker_managed_fields`—: la única puerta de entrada de bytes al
    broker es la ingesta, que valida formato, tamaño y contenido.
    """

    file_id: str = Field(min_length=1, max_length=128)
    filename: str = Field(min_length=1, max_length=255)
    media_type: str = Field(min_length=1, max_length=128)
    data_base64: str = Field(min_length=1)


class TaskContent(StrictBaseModel):
    # Obligatorio salvo en un lote de embeddings, que va por `inputs`. Se queda
    # como `str` (vacío cuando no viaja) para no obligar a todo el broker a
    # tratar un prompt ausente: quien lee un lote lo hace por `embedding_texts`.
    prompt: str = ""
    # Contrato 2.12: lote de textos de una tarea de embedding, un vector por
    # texto y en el mismo orden. Excluyente con `prompt`.
    inputs: list[Annotated[str, Field(min_length=1)]] | None = Field(default=None, min_length=1)
    attachments: list[ContentAttachment] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_prompt_or_inputs(self) -> TaskContent:
        if self.inputs is not None:
            # Vacío cuenta como ausente: es como se persiste un lote (el campo
            # sale en `request_json` con su default) y al releerlo no puede
            # parecer que trae los dos.
            if self.prompt:
                # Con los dos no hay forma de saber cuál de los dos quería
                # vectorizar el cliente, y adivinar daría un índice equivocado.
                raise ValueError("content.inputs and content.prompt are mutually exclusive")
            return self
        if not self.prompt:
            raise ValueError("content.prompt is required (min length 1)")
        return self


class TaskOutput(StrictBaseModel):
    format: OutputFormat = OutputFormat.markdown
    json_schema: dict[str, Any] | None = None
    language: str = Field(default="es", min_length=2, max_length=16)
    # El esquema obligatorio con format=json se exige en TaskCreateRequest,
    # que sabe el inference_kind: un embedding devuelve un vector y no tiene
    # nada que validar contra un esquema (contrato 2.12).


class GenerationConfig(StrictBaseModel):
    temperature: float = Field(default=0.3, ge=0, le=2)
    max_output_tokens: int = Field(default=4000, ge=1)
    # None = no enviar el campo, NO "enviar el valor por defecto del proveedor":
    # una petición sin semilla produce exactamente el mismo cuerpo que antes de
    # que estos dos campos existieran.
    #
    # Que el broker envíe la semilla no garantiza que el modelo la honre: eso
    # depende del runtime y no se puede comprobar desde fuera. Por eso la
    # telemetría de la invocación declara si llegó a enviarse (`seed_status`);
    # una semilla aceptada en silencio y descartada por debajo es peor que no
    # tenerla, porque hace creer que un resultado es reproducible cuando no lo es.
    seed: int | None = Field(default=None, ge=0, le=2**63 - 1)
    top_p: float | None = Field(default=None, ge=0, le=1)


class ModelReference(StrictBaseModel):
    provider: str = Field(min_length=1, max_length=64)
    deployment: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=128)
    role: str | None = Field(default=None, max_length=64)
    required: bool = False


class ModelRequirements(StrictBaseModel):
    preferred_model: str | None = Field(default=None, max_length=128)
    target_model: ModelReference | None = None
    fallback_allowed: bool = True
    # Tri-estado deliberado. None = "no me pronuncio": lo deriva el broker de
    # risk.data_classification (ver TaskCreateRequest.enforce_data_boundary).
    # True/False son declaraciones explícitas del cliente y siguen mandando,
    # salvo que la clasificación imponga frontera local, que no se puede ceder.
    cloud_allowed: bool | None = None
    # None = sin restricción por proveedor. El default anterior era ["ollama"],
    # que dejaba fuera a todo proveedor cloud aunque cloud_allowed fuese true:
    # era un segundo cerrojo silencioso que la app cliente tenía que acertar.
    allowed_providers: list[str] | None = None
    max_cost_usd: float | None = Field(default=None, ge=0)

    @field_validator("allowed_providers")
    @classmethod
    def providers_must_be_non_empty(cls, value: list[str] | None) -> list[str] | None:
        # None es "sin restricción"; la lista vacía sigue siendo un error,
        # porque significa "ningún proveedor" y deja la petición inatendible.
        if value is not None and not value:
            raise ValueError("allowed_providers must not be empty")
        return value

    @model_validator(mode="after")
    def enforce_cloud_policy(self) -> ModelRequirements:
        # Solo se comprueba la negativa EXPLÍCITA del cliente: con None la
        # decisión aún no se ha tomado (la toma enforce_data_boundary con la
        # clasificación delante), y prohibir aquí sería negar lo que ese
        # validador está a punto de conceder.
        explicit_local = self.cloud_allowed is False
        allowed = (
            {provider.lower() for provider in self.allowed_providers}
            if self.allowed_providers is not None
            else None
        )
        if explicit_local and allowed is not None:
            cloudish = {"deepseek", "ollama_cloud", "openai", "anthropic", "google"}
            if cloudish.intersection(allowed):
                raise ValueError("cloud providers are not allowed when cloud_allowed is false")
        if self.target_model is not None:
            target_provider = self.target_model.provider.lower()
            if allowed is not None and target_provider not in allowed:
                raise ValueError("target_model.provider must be included in allowed_providers")
            if self.preferred_model is not None and self.preferred_model != self.target_model.model:
                raise ValueError("preferred_model and target_model.model must match when both are provided")
            target_is_cloud = (
                not is_local_deployment(self.target_model.deployment)
                or target_provider in {"deepseek", "ollama_cloud", "openai", "anthropic", "google"}
            )
            if target_is_cloud and explicit_local:
                raise ValueError("target_model requires cloud_allowed=true")
        return self


class SelectionPolicy(StrictBaseModel):
    mode: SelectionMode = SelectionMode.auto
    diversity_policy: str = "different_families"
    # El árbitro no es un proposer más: no aporta una respuesta, decide cuál de
    # las que hay es cierta. Ordenarlo por rapidez, como al resto, pone a
    # juzgar al modelo que antes conteste; `strongest_available` ordena por
    # tamaño declarado, que es el único indicio de capacidad que hay en el
    # catálogo. `fastest_available` conserva el orden por tiempo esperado.
    arbiter_policy: Literal["strongest_available", "fastest_available"] = "strongest_available"
    preferred_arbiter: ModelReference | None = None
    allow_substitution: bool = True
    proposers: list[ModelReference] = Field(default_factory=list)
    required_proposers: list[ModelReference] = Field(default_factory=list)
    arbiter: ModelReference | None = None
    proposer_count: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def validate_mode(self) -> SelectionPolicy:
        if self.mode == SelectionMode.manual:
            if not self.proposers:
                raise ValueError("manual selection requires proposers")
            if self.arbiter is None:
                raise ValueError("manual selection requires arbiter")
        if self.mode == SelectionMode.hybrid and self.proposer_count < len(self.required_proposers):
            raise ValueError("proposer_count must cover required_proposers")
        return self


class ClientToolDefinition(StrictBaseModel):
    """Herramienta de dominio que aporta el cliente: el broker la ofrece al
    modelo pero NO la ejecuta — pausa la tarea y devuelve la llamada para que
    el cliente la resuelva (passthrough)."""
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    description: str = Field(min_length=1, max_length=1024)
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


class AgentExecutionConfig(StrictBaseModel):
    # Guardarraíles del loop agéntico: sin tope de iteraciones un modelo que
    # nunca concluye consumiría presupuesto y tiempo indefinidamente.
    skills: list[Literal["web_search", "fetch_url", "calculator", "current_datetime", "run_code"]] = Field(
        default_factory=lambda: list(DEFAULT_AGENT_SKILLS), max_length=8,  # type: ignore[arg-type]
    )
    max_iterations: int = Field(default=6, ge=1, le=20)
    # Tools del cliente (passthrough): al llamarlas, la tarea pasa a
    # waiting_for_tools y el cliente las resuelve vía POST /tasks/{id}/tool_results.
    client_tools: list[ClientToolDefinition] = Field(default_factory=list, max_length=16)
    # Servidores MCP (ids de `mcp.servers` en la configuración del broker) cuyas
    # herramientas se ofrecen al modelo en esta tarea. Opt-in explícito: un
    # servidor configurado no se cuela en todas las tareas, porque cada
    # herramienta que se añade es contexto que el modelo tiene que leer y una
    # forma más de que la tarea se vaya por las ramas.
    mcp_servers: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_skills(self) -> AgentExecutionConfig:
        if not self.skills and not self.client_tools and not self.mcp_servers:
            raise ValueError("agent strategy requires at least one skill, client tool or MCP server")
        if len(set(self.mcp_servers)) != len(self.mcp_servers):
            raise ValueError("mcp_servers must not repeat")
        # Solo se reasigna si la deduplicación cambia algo: asignar un atributo
        # lo marca como "puesto por el cliente" en model_fields_set, y de ese
        # dato depende la frontera de datos para distinguir una skill elegida de
        # un default del broker (ver TaskCreateRequest.enforce_data_boundary).
        deduped = list(dict.fromkeys(self.skills))
        if deduped != self.skills:
            self.skills = deduped
        names = [tool.name for tool in self.client_tools]
        if len(names) != len(set(names)):
            raise ValueError("client_tools names must be unique")
        # La colisión real es con las skills HABILITADAS en esta tarea: dos
        # definiciones del mismo nombre en la misma llamada al modelo. Si la
        # skill no está activa el nombre queda libre — una app que orquesta su
        # propia investigación necesita poder llamar `web_search` a su
        # herramienta, que es el nombre con el que los modelos vienen
        # entrenados, sin heredar la búsqueda que ejecuta el broker.
        shadowed = sorted(set(self.skills).intersection(names))
        if shadowed:
            raise ValueError(
                "client_tools cannot reuse an enabled skill name: " + ", ".join(shadowed)
            )
        return self


# Plazo que se le da a una tarea cuya petición no trae el suyo. Es el default
# del contrato y también el del mando del operador
# (processing.default_task_timeout_seconds), que es lo que el API aplica de
# verdad: así el número se puede cambiar sin tocar código.
#
# 2400 y no 600: un modelo local grande paga la carga desde disco DENTRO de su
# primera invocación, y varios minutos de carga agotaban el plazo antes de que
# generase el primer token. El techo sigue siendo processing.task_timeout_seconds.
DEFAULT_TASK_TIMEOUT_SECONDS = 2400


class ExecutionConfig(StrictBaseModel):
    strategy: ExecutionStrategy = ExecutionStrategy.single
    preset: ExecutionPreset = ExecutionPreset.fast
    # Política cuando los documentos adjuntos no caben en el contexto de ningún
    # modelo elegible. "fail" (default) conserva el contrato clásico: error
    # explícito, nunca se divide en silencio. "map_reduce" AUTORIZA al broker a
    # trocear los documentos, procesar cada fragmento y sintetizar (algoritmo
    # técnico versionado, como el árbitro del consenso). Solo estrategia
    # single/auto con inference chat.
    long_context: Literal["fail", "map_reduce"] = "fail"
    scheduling: SchedulingPolicy = SchedulingPolicy.adaptive
    max_proposers: int = Field(default=3, ge=1, le=5)
    max_judges: int = Field(default=1, ge=0, le=2)
    max_rounds: int = Field(default=1, ge=1, le=2)
    timeout_seconds: int = Field(default=DEFAULT_TASK_TIMEOUT_SECONDS, ge=1)
    early_stop: bool = True
    selection: SelectionPolicy = Field(default_factory=SelectionPolicy)
    agent: AgentExecutionConfig = Field(default_factory=AgentExecutionConfig)
    # Skills que cada proponente del mixture puede usar antes de proponer
    # (verifica datos, calcula, consulta fecha). Vacío = comportamiento clásico:
    # una sola generación por proponente, sin tools. No afecta al árbitro.
    proposer_skills: list[Literal["web_search", "fetch_url", "calculator", "current_datetime", "run_code"]] = Field(
        default_factory=list, max_length=8,
    )

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_mode_alias(cls, data: Any) -> Any:
        if isinstance(data, dict) and "strategy" not in data and "mode" in data:
            data = dict(data)
            data["strategy"] = data.pop("mode")
        return data

    @model_validator(mode="after")
    def validate_strategy(self) -> ExecutionConfig:
        if self.strategy == ExecutionStrategy.single and self.preset != ExecutionPreset.fast:
            raise ValueError("single strategy only supports preset fast")
        if self.strategy == ExecutionStrategy.agent and self.preset != ExecutionPreset.fast:
            raise ValueError("agent strategy only supports preset fast")
        if self.strategy == ExecutionStrategy.mixture_of_agents:
            self.max_proposers = min(self.max_proposers, self.selection.proposer_count)
            self.proposer_skills = list(dict.fromkeys(self.proposer_skills))
        elif self.proposer_skills:
            raise ValueError("proposer_skills solo aplica a la estrategia mixture_of_agents")
        return self


def run_code_available(execution: ExecutionConfig) -> bool:
    """True si esta ejecución podría llegar a invocar la skill run_code.

    single no tiene mecanismo de tool-calling en absoluto: nunca es True.
    auto se resuelve más tarde (ver strategy_router); antes de resolverse no
    se puede saber con certeza, así que se trata como True (no bloquear
    prematuramente una tarea que auto podría resolver a agent/mixture con
    run_code) — el bloqueo real para auto ocurre después de resolver, en
    ConsensusCoordinator._process_task_request.
    """
    if execution.strategy == ExecutionStrategy.agent:
        return "run_code" in execution.agent.skills
    if execution.strategy == ExecutionStrategy.mixture_of_agents:
        return "run_code" in execution.proposer_skills
    if execution.strategy == ExecutionStrategy.auto:
        return True
    return False


def uses_tool_loop(execution: ExecutionConfig) -> bool:
    """True si el prompt del usuario va a viajar dentro de un loop agéntico.

    En ese loop el prompt no es un enunciado que se lee una vez: se reenvía en
    cada iteración como las instrucciones que el modelo debe seguir mientras
    decide qué tool llamar e interpreta lo que devuelve. Lo usa `user_prompt`
    para no comprimirlo tan agresivamente como una generación de un solo turno
    (ver RoutedModelProvider.user_prompt).

    auto se trata como True por la misma razón que en run_code_available: aún
    no se sabe a qué estrategia resolverá, y equivocarse hacia la compresión
    prudente solo cuesta unos tokens.
    """
    if execution.strategy == ExecutionStrategy.agent:
        return True
    if execution.strategy == ExecutionStrategy.mixture_of_agents:
        return bool(execution.proposer_skills)
    return execution.strategy == ExecutionStrategy.auto


class RiskConfig(StrictBaseModel):
    data_classification: DataClassification = DataClassification.internal
    human_review_required: bool = False


class TaskCreateRequest(StrictBaseModel):
    idempotency_key: str = Field(min_length=1, max_length=240, pattern=r"^[A-Za-z0-9._:-]+$")
    request_id: str | None = Field(default=None, max_length=240)
    inference_kind: InferenceKind = InferenceKind.chat
    content: TaskContent
    output: TaskOutput = Field(default_factory=TaskOutput)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    model_requirements: ModelRequirements = Field(default_factory=ModelRequirements)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    priority: int = Field(default=100, ge=0, le=1000)
    # Override por tarea de la compresión de prompts. None = usar la
    # configuración global del broker; "off" = enviar el prompt tal cual.
    prompt_compression: Literal["off", "light", "medium", "aggressive"] | None = None
    # Esta tarea NO debe enseñarle nada al broker. Lo respetan las métricas por
    # modelo (app.model_stats), la cuarentena (app.model_quarantine), la
    # estimación de tiempo que se deriva de ellas (app.model_timing) y la
    # elección de aspirante del sondeo en sombra (app.shadow_probe).
    #
    # Existe porque medir un modelo lo degradaba en producción: quien lo somete
    # a prompts deliberadamente difíciles —contexto extremo, instrucciones
    # contradictorias, entradas adversariales— le bajaba la tasa de fiabilidad
    # al router y podía llegar a apartarlo del catálogo por acumulación de
    # fallos. El broker no podía distinguir "falló porque el modelo es malo" de
    # "falló porque el cliente estaba intentando que fallara". Le pasa igual al
    # probador de prompts del propio panel cuando se usa para reproducir un fallo.
    #
    # Es un campo de primera clase y no una cadena en content.metadata a
    # propósito: hacer que el router adaptativo dependa de metadata opaca del
    # cliente sería un acoplamiento oculto que nadie que lea model_stats.py
    # podría sospechar.
    #
    # Excluido del APRENDIZAJE, no de la CONTABILIDAD: sigue consumiendo
    # presupuesto, cuotas, semáforo y VRAM, y sigue apareciendo en uso, coste y
    # panel. Lo único que no hace es mover los indicadores que alimentan
    # decisiones automáticas.
    exclude_from_model_learning: bool = False
    # Autorización para que el broker lance invocaciones AUXILIARES bajo esta
    # tarea: llamadas que nadie ha pedido, con el contenido de la tarea, a un
    # modelo que no es el que la sirve. Hoy eso es el sondeo en sombra
    # (app.shadow_probe), que existe para dar evidencia de tiempo a modelos sin
    # medir y sin hacer esperar a nadie.
    #
    # `false` es la promesa que necesita quien firma un contrato de ejecución:
    # SOLO el modelo aprobado ve este contenido. No se apoya en la clasificación
    # de datos porque son dos preguntas distintas —la clasificación dice por
    # dónde puede salir el contenido, esto dice cuántos modelos pueden verlo— y
    # una tarea `internal` que fija un modelo exacto por reproducibilidad tiene
    # el mismo derecho a exigirlo que una confidencial.
    #
    # Ojo: el opt-out explícito no es la única vía. Una petición con
    # `model_requirements.target_model` y `fallback_allowed: false` ya no se
    # sondea aunque no envíe este campo — declarar un modelo exacto sin fallback
    # ES declarar que solo ese modelo debe ver el contenido, y respetarlo solo
    # para la invocación que responde era cumplir la letra y no el trato.
    auxiliary_invocations: bool = True
    # --- Dependencias entre tareas ---
    # Etiqueta a la que pertenece esta tarea. Existe para que otra pueda
    # esperarla en bloque sin conocer sus identificadores: el caso real es un
    # documento que se indexa en cientos de embeddings y una pregunta que no
    # debe correr hasta que el índice esté entero. Enviar esos cientos de ids
    # en cada pregunta sería inutilizable.
    group: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:\-]+$")
    # Tareas concretas que deben haber terminado antes que esta.
    depends_on: list[str] = Field(default_factory=list, max_length=64)
    # Grupo que debe estar drenado (ninguna tarea suya sin terminar) antes que
    # esta. Se evalúa al reclamar, así que solo cuentan las que ya existen.
    depends_on_group: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:\-]+$"
    )
    # Imágenes adjuntas, ya en base64, tal y como llegarán al modelo. Lo pone
    # el broker en el despacho, nunca el cliente. `exclude=True` mantiene los
    # bytes fuera de todo lo que se serialice —request_json, artefactos,
    # telemetría—: la imagen ya está guardada una vez en la ingesta y
    # duplicarla en cada volcado sería megabytes de base64 por tarea.
    inline_images: list[InlineImage] = Field(default_factory=list, exclude=True)

    @model_validator(mode="after")
    def reject_broker_managed_fields(self) -> TaskCreateRequest:
        """Un cliente no puede inyectar imágenes directamente en la petición.

        `model_copy(update=...)` no revalida, así que la expansión del broker
        pasa por encima de esta puerta; una petición que llega por la API, no.
        Sin esto, cualquiera podría meter bytes arbitrarios en el prompt
        saltándose los límites de tamaño y la validación de formato de la
        ingesta.
        """
        if self.inline_images:
            raise ValueError(
                "inline_images is set by the broker when it expands attachments; "
                "upload images via POST /api/v1/files and reference them as "
                "broker_file attachments"
            )
        return self

    @model_validator(mode="after")
    def validate_dependencies(self) -> TaskCreateRequest:
        if self.depends_on_group is not None and self.depends_on_group == self.group:
            # Esperar a tu propio grupo es esperarte a ti mismo con pasos
            # extra: las 259 tareas de un índice se bloquearían entre ellas.
            raise ValueError("depends_on_group must not be the task's own group")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError("depends_on must not repeat task ids")
        return self

    @model_validator(mode="after")
    def validate_agent_constraints(self) -> TaskCreateRequest:
        if self.execution.strategy == ExecutionStrategy.agent:
            if self.inference_kind != InferenceKind.chat:
                raise ValueError("agent strategy only supports chat inference")
            if self.output.format == OutputFormat.json:
                raise ValueError("agent strategy does not support json output format yet")
        if self.execution.long_context == "map_reduce":
            if self.execution.strategy not in {ExecutionStrategy.single, ExecutionStrategy.auto}:
                raise ValueError("long_context=map_reduce only supports single or auto strategy")
            if self.inference_kind != InferenceKind.chat:
                raise ValueError("long_context=map_reduce only supports chat inference")
            if self.output.format == OutputFormat.json:
                raise ValueError("long_context=map_reduce does not support json output format")
        return self

    @model_validator(mode="after")
    def enforce_data_boundary(self) -> TaskCreateRequest:
        # La clasificación de datos es el mando único: de ella se derivan los
        # cerrojos que el cliente no haya declarado. Derivar en un solo sitio
        # evita el fallo de antes, donde una app tenía que acertar tres campos
        # a la vez para que un modelo cloud fuese siquiera candidato.
        requirements = self.model_requirements
        classification = self.risk.data_classification
        if classification_allows_cloud(classification):
            if requirements.cloud_allowed is None:
                # Sin frontera declarada, el silencio se resuelve a favor de la
                # velocidad: el catálogo cloud entra en la selección.
                requirements.cloud_allowed = True
        else:
            # `larm` es local por contrato: su API y el endpoint de cada lease
            # son loopback, y el provider rechaza cualquier otro endpoint antes
            # de enviar nada (app.providers.larm).
            local_provider_names = {"ollama", "lmstudio", "larm"}
            target = requirements.target_model
            if target is not None and (
                target.provider.lower() not in local_provider_names
                or target.deployment.lower() == "cloud"
            ):
                raise ValueError(
                    f"{classification.value} target_model must be a local deployment"
                )
            # La frontera gana a un cloud_allowed=true explícito: pedir ambas
            # cosas es contradictorio, y de las dos la que no se puede ceder es
            # la privacidad. Se degrada en silencio, como se venía haciendo.
            requirements.cloud_allowed = False
            if requirements.allowed_providers is not None:
                requirements.allowed_providers = [
                    provider
                    for provider in requirements.allowed_providers
                    if provider.lower() in local_provider_names
                ] or ["ollama"]
            # Las skills con salida a red se rechazan en vez de apagarse en
            # silencio: quitarlas dejaría correr una investigación mutilada que
            # el cliente cree completa, y aquí lo que pidió y lo que se puede
            # hacer son incompatibles de verdad. Mismo criterio que target_model
            # cloud unas líneas más arriba.
            #
            # Solo cuenta lo que el cliente PIDIÓ. `agent.skills` trae defaults
            # que viajan en toda petición: hacer fallar la tarea por un default
            # del broker sería culpar al cliente de una elección que no hizo, así
            # que ahí la lista se acota a las skills locales y punto. Lo que el
            # cliente nombró explícitamente sí es incompatible y se rechaza.
            agent = self.execution.agent
            chose_skills = "skills" in agent.model_fields_set
            requested_skills: set[str] = set(self.execution.proposer_skills)
            if chose_skills:
                requested_skills |= set(agent.skills)
            offending = sorted(requested_skills & EGRESS_AGENT_SKILLS)
            if offending:
                raise ValueError(
                    f"{classification.value} does not allow skills that send task content "
                    f"off this machine: {', '.join(offending)}"
                )
            if not chose_skills:
                agent.skills = [  # type: ignore[assignment]
                    skill for skill in agent.skills if skill not in EGRESS_AGENT_SKILLS
                ]
        for attachment in self.content.attachments:
            # Solo adjuntos ya ingeridos por el broker: el mapeo es sin pérdida
            # porque el fichero llega al modelo como Markdown dentro del prompt.
            if attachment.type != BROKER_FILE_ATTACHMENT_TYPE or attachment_file_id(attachment) is None:
                raise ValueError(
                    "only broker_file attachments referencing an ingested file_id are supported "
                    "(upload via POST /api/v1/files first)"
                )
        if self.inference_kind == InferenceKind.embedding:
            if self.execution.strategy != ExecutionStrategy.single:
                raise ValueError("embedding only supports single strategy")
            if self.output.format != OutputFormat.json:
                raise ValueError("embedding requires output.format=json")
        else:
            if self.content.inputs is not None:
                raise ValueError("content.inputs is only supported with inference_kind=embedding")
            if self.output.format == OutputFormat.json and self.output.json_schema is None:
                raise ValueError("output.json_schema is required when output.format is json")
        return self


def embedding_texts(request: TaskCreateRequest) -> list[str]:
    """Los textos que vectoriza una tarea de embedding, en orden.

    Un lote los trae en `content.inputs`; la petición de un solo texto, en
    `content.prompt`. Fuente única para que nadie confunda el prompt vacío de un
    lote con un texto que vectorizar."""
    if request.content.inputs is not None:
        return list(request.content.inputs)
    return [request.content.prompt]


def apply_default_timeout(request: TaskCreateRequest, default_seconds: int) -> TaskCreateRequest:
    """Pone el plazo del operador a la petición que no trajo el suyo.

    Se aplica al ENTRAR (antes de persistir la tarea), no al ejecutarla, para
    que el plazo que se ve en la petición guardada, en el panel y en el error
    de timeout sea el mismo que se aplicó. Distingue "no lo pidió" de "pidió
    justo este número" por `model_fields_set`, igual que la frontera de datos
    hace con `agent.skills`: un cliente que fija su plazo manda sobre el
    default del operador, y quien calla hereda la configuración del broker.

    No es el plazo definitivo: processing.task_timeout_seconds sigue siendo el
    techo y el coordinador se queda con el menor de los dos.
    """
    if "timeout_seconds" in request.execution.model_fields_set:
        return request
    execution = request.execution.model_copy(update={"timeout_seconds": default_seconds})
    return request.model_copy(update={"execution": execution})


def requires_vision(request: TaskCreateRequest) -> bool:
    """True si atender esta petición exige mirar una imagen.

    Se responde por los adjuntos ya resueltos, no por el texto del prompt: una
    tarea lleva imágenes o no las lleva, y eso no es una heurística. Manda el
    filtro de capacidad del enrutado (app.providers.routing.eligible_catalog):
    un modelo solo-texto ante una imagen no da error, da una respuesta
    inventada a partir del nombre del fichero.
    """
    return bool(request.inline_images)


class TaskAcceptedResponse(StrictBaseModel):
    task_id: str
    status: TaskStatus
    execution_strategy: ExecutionStrategy
    execution_preset: ExecutionPreset
    selection_mode: SelectionMode
    status_url: str
    cancel_url: str


class ExecutionFingerprintComponent(StrictBaseModel):
    """Un componente de la huella con su procedencia (app.execution_fingerprint).

    `no_disponible` es un resultado legítimo y hay que verlo: en un modelo cloud
    la plantilla y el tokenizador no son observables, y eso es información real
    sobre el límite de lo que se puede afirmar de esa ejecución."""

    value: str | None = None
    status: Literal["verificado", "declarado", "no_disponible"] = "no_disponible"


class ExecutionFingerprint(StrictBaseModel):
    """Configuración efectiva que produce (o produjo) una respuesta.

    `hash` es canónico y estable: dos arranques con la misma configuración dan
    el mismo valor, así que sirve para comparar dos respuestas separadas en el
    tiempo sin mirar componente a componente."""

    hash: str
    components: dict[str, ExecutionFingerprintComponent] = Field(default_factory=dict)
    # Identidad técnica que no cabe en los componentes fijos, bajo una clave
    # versionada (hoy `larm.v1`: variante, runtime y backend efectivos de una
    # lease LARM). Ausente en todo lo que no sirve LARM: aditivo, sin cambiar
    # los componentes que ya leen los clientes 2.11.
    extensions: dict[str, dict[str, Any]] | None = None


# Estado de un parámetro de generación en la petición que llegó al proveedor.
# "sent" significa que el broker lo incluyó en el cuerpo, no que el modelo lo
# haya honrado: eso último no es observable desde fuera y no se afirma.
GenerationParameterStatus = Literal["not_requested", "sent", "unsupported"]
# Por qué el broker mandó think=false (Ollama). None = el modelo razonó con
# su comportamiento por defecto, o no tiene razonamiento que apagar.
ThinkingMode = Literal["disabled_short_budget", "disabled_known_runaway", "disabled_after_runaway"]

# --- Vocabulario cerrado de invocaciones (contrato 2.10) ---------------------
#
# `role` y `status` viajaban como `str` libre, así que un cliente que quisiera
# separar SU trabajo del que el broker hace por su cuenta no tenía más remedio
# que escribir a mano una lista negra de nombres de rol: cualquier rol nuevo la
# rompía en silencio y le colaba invocaciones ajenas en la validación de
# política y en la factura de la tarea. Se enumeran aquí para que eso sea
# verificable contra el OpenAPI.
#
# "unknown" no lo escribe nunca este código: es la red de seguridad para filas
# escritas por una versión con más vocabulario del que esta conoce. Una
# telemetría que responde 500 por un rol futuro sería peor que una que dice que
# no lo reconoce.
InvocationRole = Literal[
    # Contractuales: ejecutan el trabajo que pidió el cliente.
    "single",
    "agent",
    "proposer",
    "generalist",
    "specialist",
    "skeptic",
    "analyst",
    "reviewer",
    # Segunda ronda del consenso: los mismos proponentes revisando la síntesis.
    "refiner",
    "arbiter",
    "chunk_map",
    "chunk_reduce",
    "confidence_judge",
    "vision",
    # Auxiliares: trabajo propio del broker (ver AUXILIARY_INVOCATION_ROLES).
    "shadow_probe",
    "unknown",
]

InvocationStatus = Literal["started", "completed", "failed", "ambiguous", "unknown"]

# Roles que NO forman parte del trabajo pedido: el broker los lanza por su
# cuenta, para aprender. Es la lista que decide `TaskInvocationItem.contractual`
# y vive aquí —y no repartida por el código que las crea— para que añadir un rol
# auxiliar obligue a pasar por este punto.
AUXILIARY_INVOCATION_ROLES: frozenset[str] = frozenset({"shadow_probe"})


# Valores admitidos, derivados de los Literal para que no haya dos listas.
INVOCATION_ROLES: frozenset[str] = frozenset(get_args(InvocationRole))
INVOCATION_STATUSES: frozenset[str] = frozenset(get_args(InvocationStatus))


def invocation_role(value: str) -> InvocationRole:
    """El rol si está enumerado; si no, "unknown".

    Solo salta con filas escritas por una versión de vocabulario más amplio
    (una vuelta atrás sobre la misma BD). Responder 500 en la telemetría por un
    rol futuro sería peor que decir que no se reconoce.
    """
    return cast(InvocationRole, value) if value in INVOCATION_ROLES else "unknown"


def invocation_status(value: str) -> InvocationStatus:
    """El estado si está enumerado; si no, "unknown" (ver invocation_role)."""
    return cast(InvocationStatus, value) if value in INVOCATION_STATUSES else "unknown"


def invocation_is_contractual(role: str) -> bool:
    """Si esta invocación forma parte del trabajo que pidió el cliente.

    Un rol desconocido se declara contractual: equivocarse hacia "es tuya"
    sobrefactura, equivocarse hacia "es mía" oculta trabajo que sí procesó el
    contenido del cliente, que es el error que no se puede permitir.
    """
    return role not in AUXILIARY_INVOCATION_ROLES


class PromptCompressionEcho(StrictBaseModel):
    """Qué compresión se pidió y cuál se aplicó de verdad a esta invocación.

    Los dos valores existen porque no siempre coinciden. `aggressive` se degrada
    a `medium` por política global cuando el prompt viaja dentro de un loop de
    tools o hay `output.language` fijado (ver
    RoutedModelProvider._effective_global_level), y el broker fuerza `off` en
    las invocaciones que procesan contenido generado —fragmentos de map-reduce,
    síntesis de segunda ronda, el juez de confianza—. Sin `effective` un cliente
    solo puede probar lo que PIDIÓ, no lo que se CUMPLIÓ.
    """

    requested: Literal["off", "light", "medium", "aggressive", "broker_default"]
    effective: Literal["off", "light", "medium", "aggressive"]



class EffectiveGeneration(StrictBaseModel):
    """Parámetros con los que se invocó de verdad al modelo.

    Puede diferir de lo pedido: `max_output_tokens` se recorta cuando el prompt
    y la reserva de salida no caben juntos en la ventana del modelo (ver
    app.providers.base.request_with_context_capped_output)."""

    temperature: float | None = None
    max_output_tokens: int | None = None
    seed: int | None = None
    seed_status: GenerationParameterStatus = "not_requested"
    top_p: float | None = None
    top_p_status: GenerationParameterStatus = "not_requested"
    # Solo cuando el broker apagó el razonamiento (ver ThinkingMode).
    thinking: ThinkingMode | None = None


class TaskExecutionSummary(StrictBaseModel):
    """Quién sirvió la tarea, bajo contrato.

    Hasta ahora `fallback_used` solo existía en la superficie de dashboard, que
    es administrativa y tiene otra autenticación: un cliente de la API v1 que
    quisiera saber si le respondió el modelo que pidió tenía que parsear
    `result`, que es un diccionario sin contrato."""

    requested_model: ModelReference | None = None
    served_by: ModelReference | None = None
    models_used: list[ModelReference] = Field(default_factory=list)
    fallback_used: bool | None = None


class TaskInvocationItem(StrictBaseModel):
    """Una llamada a un modelo dentro de una tarea.

    No se recoge ningún dato nuevo: es lo que `model_invocations` ya almacenaba
    reexpuesto bajo contrato estable, fuera de la superficie de dashboard."""

    invocation_id: str
    # Enumerados desde el contrato 2.10: ver InvocationRole/InvocationStatus.
    role: InvocationRole
    model: ModelReference
    status: InvocationStatus
    # Esta invocación ejecuta el trabajo que pidió el cliente (true) o es
    # trabajo propio del broker, que nadie encargó (false: hoy solo el sondeo
    # en sombra). Se publica como booleano y no se deja deducir del nombre del
    # rol porque esa deducción es exactamente la lista negra a mano que un rol
    # nuevo rompe en silencio. Regla de lectura: `false` NO cuenta ni para la
    # factura de la tarea ni para validar la política de ejecución.
    contractual: bool = True
    error_code: str | None = None
    tokens_input: int = 0
    tokens_output: int = 0
    cost_usd: float = 0.0
    latency_ms: float | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    # Parámetros efectivos de esta invocación concreta. None en filas anteriores
    # a esta versión y en las que fallaron antes de llegar al proveedor.
    generation: EffectiveGeneration | None = None
    # Huella vigente en el momento de servir, no la del catálogo actual: si el
    # proveedor cambia a mitad de una tirada larga, tiene que verse aquí.
    execution_fingerprint: ExecutionFingerprint | None = None
    # Esta invocación no alimenta las métricas del router (ver
    # TaskCreateRequest.exclude_from_model_learning).
    excluded_from_model_learning: bool = False
    # De qué campo de la respuesta salió el texto. "reasoning_content" significa
    # que el modelo dejó el contenido vacío y se rescató su razonamiento: la
    # respuesta es válida, pero el modelo no está entregándola donde debe, y al
    # comparar modelos eso importa.
    content_source: str | None = None
    # Compresión de prompt pedida y aplicada de verdad en esta invocación. None
    # en filas anteriores a esta versión y en las que no envían prompt de
    # usuario (embeddings, visión de la ingesta).
    prompt_compression: PromptCompressionEcho | None = None


class TaskInvocationsResponse(StrictBaseModel):
    task_id: str
    items: list[TaskInvocationItem] = Field(default_factory=list)


# Tipos de artefacto que SON el entregable de la tarea, uno por estrategia. El
# resto de lo que cuelga de /artifacts (hoy `image_output`) acompaña a la
# respuesta pero no la sustituye. Se publica como `TaskArtifactItem.final` para
# que nadie tenga que replicar esta lista en el cliente.
FINAL_ARTIFACT_TYPES: frozenset[str] = frozenset({
    "single_output",      # estrategia single (y su variante map-reduce)
    "agent_output",       # estrategia agent
    "synthesis_output",   # mixture_of_agents: la síntesis del árbitro
    "embedding_output",   # inference_kind=embedding
})


class TaskArtifactItem(StrictBaseModel):
    """Un fichero que produjo la tarea y que se puede descargar.

    Existe porque había salida que el broker guardaba y nadie podía recoger: una
    imagen generada por un modelo se escribía en disco y ahí se quedaba, fuera
    del resultado JSON (que se lee entero en cada sondeo y no puede llevar
    megabytes de base64) y sin ninguna ruta HTTP que la sirviera. El listado da
    los metadatos; `download_url` da los bytes.
    """

    artifact_id: str
    artifact_type: str
    filename: str
    media_type: str
    size_bytes: int
    sha256: str
    created_at: datetime
    download_url: str
    # Un artefacto cuya fila existe pero cuyo fichero ya no está en disco: lo
    # podó la retención, o se restauró una copia de la BD sin `state/tasks`. Se
    # lista igualmente —el registro de que existió es información— pero se dice,
    # en vez de ofrecer una descarga que va a dar 404.
    available: bool = True
    # Este artefacto ES la respuesta de la tarea, no algo que la acompaña (ver
    # FINAL_ARTIFACT_TYPES). Una tarea completada tiene exactamente uno; el
    # cliente que cierra con trazabilidad busca este y se lleva su `sha256`.
    final: bool = False


class TaskArtifactsResponse(StrictBaseModel):
    task_id: str
    items: list[TaskArtifactItem] = Field(default_factory=list)


class TaskStateResponse(StrictBaseModel):
    task_id: str
    kind: TaskKind = TaskKind.inference
    status: TaskStatus
    request_id: str | None
    created_at: datetime
    updated_at: datetime
    # None en el carril de ingesta: una conversión de fichero no tiene
    # estrategia, ni preset, ni modo de selección. Rellenarlas con "single" para
    # que el modelo validara sería inventarle una ejecución que no existe.
    execution_strategy: ExecutionStrategy | None = None
    execution_preset: ExecutionPreset | None = None
    selection_mode: SelectionMode | None = None
    progress: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    # Resumen tipado de la ejecución. `result` se queda como está, sin tipo y
    # sin garantía de forma, por compatibilidad: esto no rompe a nadie, solo da
    # una vía con contrato a lo que antes había que adivinar parseando.
    execution_summary: TaskExecutionSummary | None = None


class TaskGroupStateResponse(StrictBaseModel):
    """Estado agregado de una tirada de tareas (`TaskCreateRequest.group`).

    El contrato ya dejaba etiquetar tareas con un grupo, y el broker lo usaba
    por dentro para resolver `depends_on_group`, pero desde fuera no había forma
    de preguntar por él: un cliente que encolaba doscientas tareas de una tirada
    tenía que sondear doscientos identificadores para saber si había terminado.
    Eso empujaba a mandarlas de una en una —esperando cada una antes de enviar
    la siguiente—, que es justo lo que la cola durable existe para evitar.
    """

    group: str
    total: int
    pending: int
    active: int
    completed: int
    failed: int
    cancelled: int
    # Ninguna tarea del grupo sigue viva. Es la pregunta que de verdad hace
    # quien lanza una tirada, y se responde aquí para que nadie tenga que
    # deducirla sumando contadores (y equivocarse con los estados de espera).
    finished: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


class QueueItem(StrictBaseModel):
    task_id: str
    # Default por compatibilidad: todo lo que existía antes de los carriles es
    # inferencia, y las filas antiguas no llevan la columna.
    kind: TaskKind = TaskKind.inference
    status: TaskStatus
    request_id: str | None
    priority: int
    queue_position: int | None
    created_at: datetime
    updated_at: datetime
    # Solo en `waiting_for_memory`: qué modelo pedía y quién ocupa la memoria,
    # que es lo que Client_API promete para explicar la espera. Sin bytes ni
    # presupuesto: esta ruta es pública y no debe inventariar el hardware.
    memory_wait: QueueMemoryWait | None = None


class QueueMemoryWait(StrictBaseModel):
    model: str | None = None
    holders: list[str] = Field(default_factory=list)
    reason: str | None = None
    deferrals: int | None = None
    retry_at: datetime | None = None


def queue_memory_wait(block: dict[str, Any] | None) -> QueueMemoryWait | None:
    """Recorta el bloqueo guardado por el aplazamiento a lo publicable."""
    if not isinstance(block, dict):
        return None
    holders = block.get("holders")
    retry_at = block.get("retry_at")
    try:
        parsed_retry = datetime.fromisoformat(retry_at) if isinstance(retry_at, str) else None
    except ValueError:
        parsed_retry = None
    deferrals = block.get("deferrals")
    return QueueMemoryWait(
        model=str(block["model"]) if block.get("model") else None,
        holders=[str(item) for item in holders] if isinstance(holders, list) else [],
        reason=str(block["reason"]) if block.get("reason") else None,
        deferrals=deferrals if isinstance(deferrals, int) else None,
        retry_at=parsed_retry,
    )


QueueItem.model_rebuild()


class QueueResponse(StrictBaseModel):
    pending: list[QueueItem]
    active: list[QueueItem]
    terminal: list[QueueItem]


class QueueReorderRequest(StrictBaseModel):
    task_ids: list[str] = Field(min_length=1)


class ToolResultItem(StrictBaseModel):
    tool_call_id: str = Field(min_length=1, max_length=128)
    content: str = Field(max_length=200_000)


class ToolResultsRequest(StrictBaseModel):
    tool_results: list[ToolResultItem] = Field(min_length=1, max_length=16)


class UsageResponse(StrictBaseModel):
    month: str
    providers: dict[str, dict[str, float]]


class ModelContextResponse(StrictBaseModel):
    provider: str
    deployment: str
    model: str
    context_window: int | None
    context_window_known: bool
    capabilities: list[str] = Field(default_factory=list)
    features: dict[str, dict[str, Literal["supported", "unsupported", "unknown"]]] = Field(default_factory=dict)
    feature_notes: list[str] = Field(default_factory=list)
    compatibility: str | None = None
    compatibility_checked_at: str | None = None
    compatibility_error: str | None = None
    # Configuración efectiva con la que se ejecutaría este modelo ahora mismo.
    # None cuando el proveedor no aporta nada (ver app.execution_fingerprint).
    execution_fingerprint: ExecutionFingerprint | None = None


class ModelAvailabilityItem(StrictBaseModel):
    provider: str
    deployment: str
    model: str
    availability: Literal["online", "offline", "unknown", "incompatible"]
    dispatchable: bool
    reason: str
    provider_status: Literal["healthy", "degraded", "unavailable", "unknown"]
    model_status: str | None = None
    compatibility: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    context_window: int | None = None
    compatibility_error: str | None = None
    execution_fingerprint: ExecutionFingerprint | None = None


class ModelAvailabilityResponse(StrictBaseModel):
    checked_at: datetime
    items: list[ModelAvailabilityItem]
    counts: dict[str, int]


class MCPServerCapability(StrictBaseModel):
    """Un servidor MCP disponible, tal como lo ve una app cliente.

    Se publica la frontera de datos porque es lo que decide si ese servidor
    puede usarse en una tarea `confidential`/`local_only`, y el cliente prefiere
    saberlo antes de pedirlo que recibir un 409.
    """
    id: str
    data_boundary: Literal["local", "egress"]


class EmbeddingLaneCapability(StrictBaseModel):
    # Embeddings que pueden correr a la vez en el carril.
    max_parallel: int
    # Igual que `embedding_batch_max`; se repite aquí para que quien mire el
    # carril tenga sus dos límites juntos.
    batch_max: int


class BrokerCapabilitiesResponse(StrictBaseModel):
    # Extensión capability-tasks (P108): aditiva y apagada por defecto.
    capability_tasks: bool = False
    # Mapa capability_contracts ID -> {version, schemas, hash} (contrato 10);
    # None cuando la extensión está apagada.
    capability_contracts: dict[str, dict[str, Any]] | None = None
    system1_judgments: bool = False
    system1_semantic_routing: bool = False
    # The judge accepts `target` and reports raw scores per attempt.
    system1_evaluation: bool = False
    contract_version: str
    # Tokens de cliente con alcance limitado (/api/v1/admin/client-tokens).
    client_tokens: bool = True
    strategies: list[ExecutionStrategy]
    presets: dict[str, list[ExecutionPreset]]
    scheduling_by_preset: dict[str, list[SchedulingPolicy]]
    max_active_workflows: int
    max_parallel_invocations: int
    exact_target_model: bool
    task_timeout: bool
    # La tarea puede fijar su propia compresión de prompt (campo opcional
    # prompt_compression: off/light/medium/aggressive; ausente = config global).
    prompt_compression_override: bool
    # Estrategia agent con skills técnicas ejecutadas por el broker.
    agent_skills: list[str]
    # Subconjunto de agent_skills que saca contenido de la tarea de esta
    # máquina. Una clasificación con frontera local (`confidential`,
    # `local_only`) las rechaza igual que rechaza un proveedor cloud, así que el
    # cliente necesita saber cuáles son antes de pedirlas, no al recibir un 422.
    agent_skills_egress: list[str]
    # Los proponentes de un mixture pueden usar esas mismas skills antes de proponer.
    proposer_skills: bool
    # Passthrough: la estrategia agent acepta tools del cliente y pausa la tarea
    # (waiting_for_tools) hasta que el cliente las resuelve vía tool_results.
    client_tool_passthrough: bool
    # Dependencias entre tareas: `group`, `depends_on` y `depends_on_group` en la
    # petición, y estado `waiting_for_dependencies` mientras espera.
    task_dependencies: bool
    # GET /api/v1/groups/{group}: recuento por estado de una tirada entera, para
    # encolarla de golpe y sondear una sola cosa en vez de N identificadores.
    task_group_status: bool = False
    # Servidores MCP disponibles para `execution.agent.mcp_servers`, con la
    # frontera de datos que declaró el operador para cada uno. Lista vacía = MCP
    # apagado o sin servidores; pedir uno daría 409.
    mcp_servers: list[MCPServerCapability] = Field(default_factory=list)
    # El broker elige la estrategia si se pide strategy: auto (meta-router).
    auto_strategy: bool
    # Pieza 2: single puede escalar a mixture si sale de baja confianza.
    confidence_escalation: bool
    # Pieza 3: el router aprende de casos previos para afinar la estrategia.
    adaptive_strategy_learning: bool
    # Ingesta de ficheros: POST /api/v1/files convierte a Markdown y las tareas
    # adjuntan por file_id (attachments type=broker_file).
    file_ingestion: bool = False
    # Skill run_code disponible (sandbox Docker habilitado en la configuración).
    sandbox_run_code: bool = False
    # La tarea puede autorizar map-reduce cuando los adjuntos exceden el
    # contexto (execution.long_context: "map_reduce"); default sigue siendo fail.
    long_context_map_reduce: bool = False
    # Extensiones admitidas por la ingesta, agrupadas por tipo.
    ingestion_formats: dict[str, list[str]] = Field(default_factory=dict)
    # Contrato 2.6. La frontera de datos se declara en UN solo campo,
    # risk.data_classification, y de él se derivan cloud_allowed y
    # allowed_providers cuando el cliente no se pronuncia. Un cliente que vea
    # esta capacidad puede omitir los dos campos derivados y confiar en su
    # clasificación; sin ella, tiene que seguir enviando los tres a la vez.
    derived_data_boundary: bool = False
    # Carriles de trabajo: las conversiones de fichero son tareas visibles
    # (kind=ingestion) con su propia concurrencia, y se consultan por las
    # mismas vías que la inferencia.
    work_lanes: list[TaskKind] = Field(default_factory=list)
    # Contrato 2.9 — evaluación reproducible.
    # La petición puede fijar `generation.seed` y `generation.top_p`, y la
    # telemetría declara si llegaron a enviarse al proveedor.
    generation_determinism: bool = False
    # La petición puede marcarse con `exclude_from_model_learning`: consume
    # recursos y se contabiliza, pero no mueve las métricas del router.
    exclude_from_model_learning: bool = False
    # GET /api/v1/tasks/{id}/invocations: telemetría por invocación bajo
    # contrato v1, y bloque `execution_summary` en el estado de tarea.
    invocation_telemetry: bool = False
    # El catálogo y cada invocación declaran la configuración efectiva que
    # produce la respuesta (app.execution_fingerprint).
    execution_fingerprint: bool = False
    # GET /api/v1/tasks/{id}/artifacts: los ficheros que produjo la tarea se
    # pueden listar y descargar. Es lo que hace recuperable una imagen generada
    # por un modelo, que no cabe en `result`.
    task_artifacts: bool = False
    # --- Contrato 2.10 — ejecución demostrable -------------------------------
    # Este broker PUEDE lanzar invocaciones auxiliares (sondeo en sombra) bajo
    # el task_id de una tarea: llamadas que nadie pidió, con el contenido de la
    # tarea, en un modelo distinto del que responde. Se publica para que un
    # cliente con contratos estrictos lo sepa ANTES de encolar, y no al leer la
    # telemetría. `false` = el operador lo tiene apagado y ninguna tarea de este
    # broker verá una invocación no contractual.
    auxiliary_invocations: bool = False
    # La petición puede apagarlas con `auxiliary_invocations: false`. Se declara
    # aparte del anterior: "el broker las hace" y "puedo impedirlo" son dos
    # preguntas distintas, y un cliente que no vea esta capacidad debe rechazar
    # sus tarjetas estrictas en vez de confiar en un campo que se ignora.
    auxiliary_invocations_optout: bool = False
    # `role` y `status` de las invocaciones están enumerados en el OpenAPI y
    # cada invocación declara `contractual`. Sin esta capacidad, separar el
    # trabajo propio del broker exige adivinar por el nombre del rol.
    invocation_contract: bool = False
    # Cada invocación declara la compresión de prompt pedida y la aplicada
    # (`prompt_compression: {requested, effective}`), así que
    # `prompt_compression: "off"` deja de ser una petición sin acuse.
    prompt_compression_echo: bool = False
    # El entregable de la tarea se identifica en /artifacts con `final: true`,
    # y esa es la vía canónica para recogerlo (`result` sigue sin contrato).
    canonical_artifacts: bool = False
    # --- Contrato 2.12 — embeddings en lote y carril propio ------------------
    # Máximo de textos en `content.inputs`. None = este broker no admite lotes
    # y el cliente debe mandar un texto por tarea.
    embedding_batch_max: int | None = None
    # Carril de embeddings: las tareas `inference_kind: embedding` no consumen
    # el workflow único de inferencia. None = carril apagado (los embeddings
    # hacen cola con el chat, como antes de 2.12).
    embedding_lane: EmbeddingLaneCapability | None = None
    # --- Puente LARM (aditivo; contract_version sigue en 2.11) ----------------
    # El broker resuelve modelos locales gestionados por LARM: target exacto
    # {provider: "larm", deployment: "local", model: <variant_id>}, servido con
    # lease. `false` = puente apagado o LARM sin catálogo ahora mismo; entonces
    # no hay modelos `larm` en /api/v1/models.
    local_runtime_resolver: bool = False
    # Versión del contrato Broker–LARM que habla el catálogo de LARM ("1.0").
    # None mientras el puente no esté anunciado.
    larm_contract_version: str | None = None


class FileAcceptedResponse(FilePrivacyPolicy):
    file_id: str
    status: FileStatus
    filename: str
    size_bytes: int
    sha256: str
    # False cuando la subida dedujo a un fichero ya ingerido (mismo SHA-256 y
    # una política de imágenes que sirve para la pedida).
    created: bool
    status_url: str
    # Política con la que se convierte (o se convirtió, si se reutilizó): ya
    # resuelta, para que el cliente sepa qué va a recibir sin consultar la
    # configuración del broker.
    describe_images: bool = False
    # Se pidió reconocer el texto de la imagen. Con `false`, una imagen llega
    # ya en `ready` (no se convierte); con `true` pasa por el carril y hay que
    # esperar a que termine, como cualquier otra conversión.
    ocr: bool = False
    privacy_policy_known: bool = True


class FileStateResponse(FilePrivacyPolicy):
    file_id: str
    status: FileStatus
    filename: str
    kind: str
    engine: str
    size_bytes: int
    sha256: str
    meta: dict[str, Any] = Field(default_factory=dict)
    error: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime
    # Solo presente cuando status=ready.
    markdown_url: str | None = None
    # Si el Markdown lleva descripciones de las figuras del documento.
    describe_images: bool = False
    # Si el Markdown de esta imagen es el texto que se le reconoció.
    ocr: bool = False
    privacy_policy_known: bool = True


class LaneOccupancy(StrictBaseModel):
    """Ocupación de un carril de trabajo: la carga real de la máquina.

    Existe porque antes solo se veía la inferencia. Las conversiones corrían al
    margen de toda proyección, así que el panel podía decir «sin tarea activa»
    con dos Doclings comiéndose la CPU."""

    kind: TaskKind
    active: int
    queued: int
    capacity: int


class DashboardSummaryResponse(StrictBaseModel):
    checked_at: datetime
    window_hours: int
    queued: int
    active: int
    completed: int
    failed: int
    cancelled: int
    success_rate: float | None
    invocations: int
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    tokens_input: int
    tokens_output: int
    cost_actual_usd: float
    oldest_queued_seconds: float | None
    lanes: list[LaneOccupancy] = Field(default_factory=list)


class DashboardTaskItem(StrictBaseModel):
    task_id: str
    kind: TaskKind = TaskKind.inference
    # Nombre legible del trabajo cuando no es una inferencia: el fichero que se
    # está convirtiendo. Una conversión no tiene prompt que enseñar.
    label: str | None = None
    request_id: str | None
    status: TaskStatus
    priority: int
    queue_position: int | None
    origin: str | None
    # None en el carril de ingesta, como en TaskStateResponse: una conversión
    # no tiene estrategia ni preset.
    execution_strategy: ExecutionStrategy | None = None
    execution_preset: ExecutionPreset | None = None
    requested_model: ModelReference | None
    effective_model: ModelReference | None
    fallback_used: bool | None
    # Por qué está esperando memoria y quién se la ocupa, cuando el estado es
    # `waiting_for_memory`. None en cualquier otro caso.
    memory_block: dict[str, Any] | None = None
    # A qué tareas o grupo espera, y desde cuándo, con estado
    # `waiting_for_dependencies`. None en cualquier otro caso.
    dependency_wait: dict[str, Any] | None = None
    invocations: int
    tokens_input: int
    tokens_output: int
    cost_actual_usd: float
    # La tarea declaró no querer enseñarle nada al router. Se marca en el panel
    # para que nadie lea un indicador de fiabilidad sin saber qué se contó.
    excluded_from_model_learning: bool = False
    created_at: datetime
    updated_at: datetime


class DashboardTaskPage(StrictBaseModel):
    items: list[DashboardTaskItem]
    page: int
    page_size: int
    total: int
    total_pages: int


class DashboardHistoryItem(StrictBaseModel):
    """Una tarea terminada, tal como se busca en el histórico.

    No reutiliza `DashboardTaskItem` porque las preguntas son otras. Allí lo que
    importa es qué está pasando ahora (posición en cola, bloqueo de memoria, a
    qué espera); aquí lo que importa es qué pasó: **por qué falló**, cuánto
    tardó y qué modelos intervinieron —en plural, porque un mixture usa varios
    y buscar «tareas de tal modelo» tiene que encontrarlas también.
    """

    task_id: str
    kind: TaskKind = TaskKind.inference
    label: str | None = None
    request_id: str | None = None
    status: TaskStatus
    origin: str | None = None
    execution_strategy: ExecutionStrategy | None = None
    execution_preset: ExecutionPreset | None = None
    # Todos los que intervinieron, no solo el que firmó la respuesta.
    models: list[ModelReference] = Field(default_factory=list)
    fallback_used: bool | None = None
    # Código del fallo cuando `status` es `failed`. Es la columna que convierte
    # una lista de fallos en un diagnóstico: cien tareas rojas no dicen nada,
    # cien tareas rojas con el mismo código sí.
    error_code: str | None = None
    invocations: int = 0
    tokens_input: int = 0
    tokens_output: int = 0
    cost_actual_usd: float = 0.0
    duration_seconds: float | None = None
    excluded_from_model_learning: bool = False
    created_at: datetime
    updated_at: datetime


class DashboardHistoryPage(StrictBaseModel):
    items: list[DashboardHistoryItem] = Field(default_factory=list)
    page: int
    page_size: int
    total: int
    total_pages: int


class DashboardHistoryOptions(StrictBaseModel):
    """Valores que de verdad existen en el histórico, para los desplegables.

    Se leen de los datos y no de la configuración a propósito: un proveedor
    configurado que nunca sirvió nada no ayuda a filtrar, y uno que se borró de
    la configuración pero dejó mil tareas detrás sí hace falta."""

    providers: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    origins: list[str] = Field(default_factory=list)
    # Tiradas recientes (`TaskCreateRequest.group`), de la más nueva a la más
    # antigua: es la unidad en la que se lanza una evaluación y en la que se
    # quiere revisarla después.
    groups: list[str] = Field(default_factory=list)


class DashboardInvocationItem(StrictBaseModel):
    invocation_id: str
    role: str
    provider: str
    deployment: str
    model: str
    status: str
    tokens_input: int
    tokens_output: int
    cost_usd: float
    latency_ms: float | None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    error_code: str | None = None
    # Hash de la huella con la que se sirvió (app.execution_fingerprint). El
    # detalle completo va en /api/v1/tasks/{id}/invocations; aquí basta el hash
    # para ver de un vistazo que dos invocaciones no salieron de lo mismo.
    execution_fingerprint_hash: str | None = None
    excluded_from_model_learning: bool = False


class DashboardEventItem(StrictBaseModel):
    event_id: int
    event_type: str
    payload: dict[str, Any]
    created_at: datetime


class DashboardTaskDetail(StrictBaseModel):
    task: DashboardTaskItem
    request: dict[str, Any]
    progress: dict[str, Any]
    result: dict[str, Any] | None
    error: dict[str, Any] | None
    invocations: list[DashboardInvocationItem]
    events: list[DashboardEventItem]
    # Ficheros que produjo la tarea. Hasta agosto de 2026 el panel no los
    # enseñaba: una imagen generada por un modelo estaba en disco y en la BD,
    # y no se veía por ninguna superficie.
    artifacts: list[TaskArtifactItem] = Field(default_factory=list)


class DashboardLoadedModel(StrictBaseModel):
    model: str
    size_vram_bytes: int
    context_length: int | None = None
    lease_count: int = 0


class ResidencyFinding(StrictBaseModel):
    """Un desajuste entre lo que el broker cree residente y lo que hay cargado."""
    level: Literal["problema", "aviso", "info"]
    title: str
    detail: str


class ResidencyReport(StrictBaseModel):
    """Contraste del presupuesto local contra el estado real del runtime.

    Va aparte de DashboardResourcesResponse a propósito: aquello es la lectura
    del proveedor y esto es un diagnóstico de mejor esfuerzo sobre fuentes que
    pueden faltar (log del runtime, LM Studio, memoria del sistema). Mezclarlos
    obligaría a que el panel de recursos dependiera de que todas respondan.
    """
    checked_at: datetime
    # None = no se pudo leer. Es el techo que el runtime aplica de verdad en una
    # máquina de memoria unificada, y por eso se publica junto al presupuesto.
    system_free_bytes: int | None = None
    runtime_pool_bytes: int | None = None
    lmstudio_loaded: list[str] = Field(default_factory=list)
    eviction_count: int = 0
    eviction_window_hours: int = 48
    last_eviction_at: datetime | None = None
    log_available: bool = False
    # Por qué no hay log, cuando no lo hay. "No disponible" a secas no distingue
    # "este PC no tiene Ollama" de "Ollama no es proveedor de este broker".
    log_unavailable_reason: str | None = None
    findings: list[ResidencyFinding] = Field(default_factory=list)


class DashboardResourcesResponse(StrictBaseModel):
    checked_at: datetime
    provider: str
    status: Literal["healthy", "unavailable"] = "healthy"
    detail: str | None = None
    # Presupuesto que gobierna la admisión local, ya sea VRAM o pool unificado
    # (ver config.local_memory_budget_bytes). `memory_pool` dice cuál es, para
    # que el panel no etiquete como VRAM lo que es memoria compartida.
    vram_budget_bytes: int
    vram_safety_margin_bytes: int
    memory_pool: Literal["vram", "unified"] = "vram"
    used_vram_bytes: int
    reserved_vram_bytes: int
    max_parallel_invocations: int
    loaded_models: list[DashboardLoadedModel]


class HealthDependency(StrictBaseModel):
    status: Literal["healthy", "degraded", "unavailable"]
    checked_at: datetime
    detail: str | None = None
    latency_ms: float | None = None


class HealthResponse(StrictBaseModel):
    status: Literal["healthy", "degraded", "unavailable"]
    checked_at: datetime
    dependencies: dict[str, HealthDependency]
    # Versión del contrato con los clientes (la misma que capabilities): un
    # cliente sabe qué broker tiene delante sin pedir otro endpoint.
    contract_version: str = CONTRACT_VERSION


class AuthCheckResponse(StrictBaseModel):
    """Respuesta de `GET /api/v1/auth/check`.

    `authenticated` solo puede ser True: llegar a la respuesta significa que
    el guard dejó pasar. Lo que de verdad aporta el endpoint es
    `auth_required`, que distingue "tu credencial vale" de "este broker no
    pide ninguna" — sin ese matiz un cliente da por bueno cualquier token
    contra un broker sin token configurado.
    """

    authenticated: Literal[True] = True
    auth_required: bool
    # Qué credencial es (contrato aditivo, 15-nov-2026): "admin" para el token
    # de administración (o un broker sin token), "client" para un token de
    # cliente, que solo abre las rutas de trabajo y solo sobre lo suyo.
    scope: Literal["admin", "client"] = "admin"
    client_name: str | None = None


class ClientTokenCreateRequest(StrictBaseModel):
    """Alta de un token de cliente. El nombre identifica a la app en el panel y en los logs."""
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")


class ClientTokenInfo(StrictBaseModel):
    id: str
    name: str
    # Los primeros caracteres del token, para reconocerlo sin poder usarlo.
    token_prefix: str
    created_at: datetime
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None
    active: bool


class ClientTokenCreatedResponse(ClientTokenInfo):
    # El token en claro. Solo aparece en esta respuesta: el broker guarda su hash.
    token: str


class ClientTokenListResponse(StrictBaseModel):
    items: list[ClientTokenInfo]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)

