from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from app import execution_fingerprint, invocation_context
from app.artifacts import ArtifactRecord
from app.config import BrokerConfig, cloud_lane_providers
from app.db import Database, dumps_json, loads_json
from app.providers import ModelOutput, ProviderError
from app.schemas import (
    FINAL_ARTIFACT_TYPES,
    REQUEST_CARRYING_KINDS,
    TERMINAL_STATUSES,
    EffectiveGeneration,
    ExecutionFingerprint,
    ExecutionStrategy,
    InferenceKind,
    ModelReference,
    PromptCompressionEcho,
    QueueItem,
    QueueResponse,
    TaskArtifactItem,
    TaskArtifactsResponse,
    TaskCreateRequest,
    TaskExecutionSummary,
    TaskGroupStateResponse,
    TaskInvocationItem,
    TaskInvocationsResponse,
    TaskKind,
    TaskStateResponse,
    TaskStatus,
    invocation_is_contractual,
    invocation_role,
    invocation_status,
    is_local_deployment,
    queue_memory_wait,
)

# Estados en los que una tarea ocupa el workflow activo. Fuente única: la usan
# el reclamo del despachador (invariante de un solo workflow) y la
# comprobación de máquina ociosa del sondeo en sombra.
ACTIVE_TASK_STATUSES = (
    "routing", "planning", "resource_planning", "chunking", "generating",
    "proposing", "evaluating", "debating", "synthesizing", "verifying",
    # Carril de ingesta: ocupa la máquina, pero no el workflow de inferencia.
    "converting",
)

# Estados activos que consumen el workflow ÚNICO de inferencia. Deliberadamente
# sin "converting": si una conversión bloqueara este invariante, subir un PDF
# congelaría la cola de respuestas, que es justo lo que los carriles evitan.
ACTIVE_INFERENCE_STATUSES = tuple(
    status for status in ACTIVE_TASK_STATUSES if status != "converting"
)

# Estados de una tarea que sigue esperando turno. `waiting_for_memory` y
# `waiting_for_dependencies` cuentan como pendientes en todo lo que mira la cola
# —listado, reordenación, mover arriba/abajo— porque para el usuario SON tareas
# en cola: no han corrido, no han fallado, y quiere poder colocarlas o
# cancelarlas como cualquier otra. Reordenar una que espera no la adelanta de
# verdad: el reclamo respeta `not_before`, así que solo cambia su sitio para
# cuando le toque.
PENDING_QUEUE_STATUSES = ("queued", "waiting_for_memory", "waiting_for_dependencies")
TERMINAL_QUEUE_STATUSES = ("completed", "failed", "cancelled")
# Cuántas terminadas acompañan a la cola viva. Es contexto ("qué acaba de
# pasar"), no histórico: el histórico paginado está en /api/v1/dashboard/tasks.
QUEUE_TERMINAL_LIMIT = 100


def _make_room_in_queue(
    connection: Any, priority: int, created_at: str, *, exclude_id: str | None = None,
    kind: str = TaskKind.inference.value,
) -> int:
    """Posición donde entra una tarea de inferencia según su prioridad.

    `kind` es el carril con el que se compite: un embedding solo adelanta a
    otros embeddings, porque cada carril se reclama por separado.

    El reclamo ordena antes por `queue_position` que por `priority`, así que la
    prioridad solo tiene efecto si se traduce en posición al encolar: la tarea
    se coloca delante de la primera pendiente que deba ir detrás de ella —peor
    prioridad (número mayor) o la misma y llegada después— y las de detrás
    corren un puesto. Con prioridades iguales queda el FIFO de siempre.

    Se decide al encolar y no al reclamar para que el reordenado manual del
    panel siga mandando: mover una tarea a mano es la última palabra.
    """
    marks = ",".join("?" for _ in PENDING_QUEUE_STATUSES)
    row = connection.execute(
        f"SELECT MIN(queue_position) AS pos FROM tasks "
        f"WHERE kind = ? AND status IN ({marks}) AND queue_position IS NOT NULL "
        f"AND id <> ? AND (priority > ? OR (priority = ? AND created_at > ?))",
        (kind, *PENDING_QUEUE_STATUSES, exclude_id or "", priority, priority, created_at),
    ).fetchone()
    if row is None or row["pos"] is None:
        tail = connection.execute(
            "SELECT COALESCE(MAX(queue_position), 0) + 1 AS pos FROM tasks"
        ).fetchone()
        return int(tail["pos"])
    position = int(row["pos"])
    # Se corre todo lo que está detrás, ingestas incluidas: su orden relativo
    # no cambia y así ninguna posición se repite.
    connection.execute(
        "UPDATE tasks SET queue_position = queue_position + 1 WHERE queue_position >= ?",
        (position,),
    )
    return position


def lane_for_request(
    request: TaskCreateRequest, *, embedding_lane: bool,
    cloud_providers: frozenset[str] | None = None,
) -> TaskKind:
    """Carril en el que se encola una petición. Fuente única para la API y el
    probador del panel: si discreparan, la misma petición correría en carriles
    distintos según por dónde entrase.

    `cloud_providers` es `app.config.cloud_lane_providers`: None con el carril
    cloud apagado. Van al carril cloud las single y las auto de chat que pueden
    ir a la nube y tienen algún proveedor remoto entre los permitidos; con
    «cloud primero» es justo lo que el ranking iba a probar primero. Un
    target_model se queda en inferencia: elegir carril por él obligaría a saber
    dónde corre antes de mirar el catálogo, y lo pedido no se cambia de sitio.

    Las auto entran aunque el router acabe eligiendo agente o consenso: dentro
    del carril cloud toda elección de modelo (proponentes, árbitro, escalado)
    pasa por remote_only_scope, y si los remotos no bastan la tarea baja a la
    cola local. Antes iban siempre a la local, donde ocupaban el único turno
    con la GPU ociosa mientras proponían modelos remotos (2026-10-27). Las que
    piden agente o consenso de forma explícita se quedan en la local: ahí la
    mezcla con modelos locales es lo pedido, no un accidente del router.
    """
    if request.inference_kind == InferenceKind.embedding:
        return TaskKind.embedding if embedding_lane else TaskKind.inference
    requirements = request.model_requirements
    if (
        cloud_providers
        and request.execution.strategy in {ExecutionStrategy.single, ExecutionStrategy.auto}
        and requirements.cloud_allowed is True
        and requirements.target_model is None
        and (
            requirements.allowed_providers is None
            or any(item.lower() in cloud_providers for item in requirements.allowed_providers)
        )
    ):
        return TaskKind.cloud
    return TaskKind.inference


def request_lane(request: TaskCreateRequest, config: BrokerConfig) -> TaskKind:
    """`lane_for_request` con los carriles tal como los dejó la config."""
    return lane_for_request(
        request,
        embedding_lane=config.processing.embedding_lane.enabled,
        cloud_providers=cloud_lane_providers(config),
    )


def idempotency_storage_key(key: str, client_id: str | None) -> str:
    """Clave tal como se guarda: la del operador sin tocar, la de un cliente
    con su id delante (ver TaskRepository.create_task)."""
    return key if client_id is None else f"{client_id}/{key}"


class IdempotencyConflict(ValueError):
    pass


class QueueFull(ValueError):
    pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _model_reference_or_none(value: Any) -> ModelReference | None:
    """Referencia de modelo guardada en el resultado, o None si no la hay.

    El resultado es un diccionario sin contrato: puede venir de una versión
    anterior o de una tarea que aún no ha elegido modelo, así que se valida en
    vez de confiar."""
    if not isinstance(value, dict):
        return None
    try:
        return ModelReference.model_validate(value)
    except Exception:
        return None


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


class TaskRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create_task(
        self, request: TaskCreateRequest, *, queue_max_size: int,
        kind: TaskKind = TaskKind.inference, client_id: str | None = None,
    ) -> tuple[TaskStateResponse, bool]:
        """Encola una petición en su carril. `kind` lo decide quien sabe la
        configuración (si el carril de embeddings está activo): el repositorio
        no la conoce.

        `client_id` es el token de cliente que la crea (None = el operador).
        La clave de idempotencia se guarda con su propietario delante: dos
        clientes pueden usar la misma clave sin pisarse, y ninguno puede
        sondear las del otro. La `/` no es válida en una clave del contrato,
        así que no puede chocar con una del operador."""
        stored_key = idempotency_storage_key(request.idempotency_key, client_id)
        task_id = f"task_{uuid4().hex}"
        now = _utc_now_iso()
        request_json = request.model_dump(mode="json")
        canonical = json.dumps(request_json, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        request_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        progress = {
            "phase": TaskStatus.queued.value,
            "invocations_completed": 0,
            "invocations_total": 1
            if request.execution.strategy == ExecutionStrategy.single
            else request.execution.max_proposers,
        }

        with self.db.transaction() as connection:
            existing = connection.execute(
                "SELECT id, request_hash FROM tasks WHERE idempotency_key = ?", (stored_key,)
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise IdempotencyConflict(request.idempotency_key)
                return self.get_task(existing["id"]), False
            queued = connection.execute("SELECT COUNT(*) FROM tasks WHERE status = 'queued'").fetchone()[0]
            if int(queued) >= queue_max_size:
                raise QueueFull("QUEUE_FULL")
            queue_position = _make_room_in_queue(connection, request.priority, now, kind=kind.value)
            connection.execute(
                """
                INSERT INTO tasks (
                    id, request_id, idempotency_key, request_hash, request_json, kind, status, priority,
                    queue_position, progress_json, task_group, client_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, request.request_id, stored_key, request_hash, dumps_json(request_json),
                 kind.value, TaskStatus.queued.value, request.priority, queue_position, dumps_json(progress),
                 request.group, client_id, now, now),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.created", dumps_json({"status": TaskStatus.queued.value}), now),
            )
        return self.get_task(task_id), True

    def task_owner(self, task_id: str) -> str | None:
        """client_id de la tarea (None = el operador). KeyError si no existe."""
        row = self.db.query_one("SELECT client_id FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return row["client_id"]

    def get_task(self, task_id: str) -> TaskStateResponse:
        row = self.db.query_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return self._row_to_task_state(row)

    def get_task_request(self, task_id: str) -> TaskCreateRequest:
        row = self.db.query_one("SELECT request_json, kind FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        kind = TaskKind(row["kind"])
        if kind not in REQUEST_CARRYING_KINDS:
            raise ValueError(
                f"la tarea {task_id} es del carril {kind.value} y no lleva una petición de inferencia"
            )
        return TaskCreateRequest.model_validate(loads_json(row["request_json"]))

    def has_unfinished_task(self) -> bool:
        """¿Queda trabajo por hacer: ejecutándose, esperando turno o en cola?

        Más amplia que `has_active_task` a propósito. La usa el borrado de
        modelos del panel: una tarea que aún no ha corrido puede tener por
        delante justo el modelo que se va a borrar, y se encontraría con un
        MODEL_UNAVAILABLE que nadie sabría explicar. Con un solo workflow
        activo, esperar a que la cola se vacíe es cuestión de poco.
        """
        statuses = (*ACTIVE_TASK_STATUSES, *PENDING_QUEUE_STATUSES,
                    TaskStatus.waiting_for_tools.value)
        marks = ",".join("?" for _ in statuses)
        row = self.db.query_one(
            f"SELECT 1 FROM tasks WHERE status IN ({marks}) LIMIT 1", statuses,
        )
        return row is not None

    def has_active_task(self) -> bool:
        """¿Está la máquina ocupada ahora mismo, en cualquiera de los carriles?

        La consulta el sondeo en sombra para no meter trabajo local en una
        máquina que ya trabaja. Cuenta las conversiones a propósito: son las
        que más recursos consumen y, antes de los carriles, eran invisibles —
        el broker creía la máquina libre con dos Doclings dentro. Es una foto
        del instante: el despachador puede reclamar la siguiente justo después.
        """
        marks = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
        row = self.db.query_one(
            f"SELECT 1 FROM tasks WHERE status IN ({marks}) LIMIT 1", ACTIVE_TASK_STATUSES,
        )
        return row is not None

    # Estados desde los que una tarea de inferencia puede entrar a ejecutarse:
    # la que nunca ha corrido y la que cedió el turno esperando memoria. Son un
    # único conjunto a propósito — para el orden de la cola, esperar memoria no
    # degrada a la tarea ni la manda al final.
    CLAIMABLE_INFERENCE_STATUSES = (
        TaskStatus.queued.value, TaskStatus.waiting_for_memory.value,
        TaskStatus.waiting_for_dependencies.value,
    )

    def claim_next_queued_task_id(self) -> str | None:
        """Reclama como máximo un workflow de INFERENCIA en una transacción
        inmediata. El carril de ingesta va por `claim_next_ingestion_task`.

        Dos reglas por encima del orden FIFO, ambas por la memoria:

        1. **Se salta a quien está esperando su turno.** Una tarea aplazada
           lleva `not_before` en el futuro; mientras tanto pasa la siguiente
           que sí quepa. Es lo que evita que la máquina se quede ociosa
           delante de una cola llena solo porque la cabeza no cabe.
        2. **Salvo que alguien tenga reserva.** Tras `memory_reserve_after`
           turnos cedidos, la tarea aplazada reserva el suyo y nadie la
           adelanta hasta que la ventana expire. Sin esto, una petición grande
           no correría jamás mientras siguieran llegando pequeñas. La reserva
           frena a sus iguales, no a lo urgente: una tarea de prioridad mejor
           (número menor) que la reservada puede correr mientras esta aún no
           puede reintentar.
        """
        active = ACTIVE_INFERENCE_STATUSES
        marks = ",".join("?" for _ in active)
        claimable = self.CLAIMABLE_INFERENCE_STATUSES
        claim_marks = ",".join("?" for _ in claimable)
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            if connection.execute(
                f"SELECT 1 FROM tasks WHERE kind = 'inference' AND status IN ({marks}) LIMIT 1",
                active,
            ).fetchone():
                return None
            # La reserva vencida se limpia antes de mirar nada: si siguiera en
            # pie tras expirar, la cola quedaría congelada para siempre cuando
            # la memoria no llega a liberarse.
            connection.execute(
                "UPDATE tasks SET memory_reserved_until = NULL, memory_deferrals = 0 "
                "WHERE memory_reserved_until IS NOT NULL AND memory_reserved_until <= ?",
                (now,),
            )
            order = "ORDER BY queue_position ASC, priority ASC, created_at ASC LIMIT 1"
            reserved = connection.execute(
                f"SELECT id, priority, progress_json FROM tasks WHERE status IN ({claim_marks}) "
                f"AND kind = 'inference' AND memory_reserved_until > ? {order}",
                (*claimable, now),
            ).fetchone()
            if reserved is not None:
                # Con reserva en pie corre la reservada en cuanto le toca
                # reintentar. Si aún no le toca, solo pasa lo más urgente que
                # ella; sus iguales y las menos urgentes esperan: eso es lo que
                # la reserva significa.
                row = connection.execute(
                    "SELECT id, progress_json FROM tasks WHERE id = ? "
                    "AND (not_before IS NULL OR not_before <= ?)",
                    (reserved["id"], now),
                ).fetchone()
                if row is None:
                    row = connection.execute(
                        f"SELECT id, progress_json FROM tasks WHERE status IN ({claim_marks}) "
                        f"AND kind = 'inference' AND (not_before IS NULL OR not_before <= ?) "
                        f"AND priority < ? {order}",
                        (*claimable, now, int(reserved["priority"])),
                    ).fetchone()
            else:
                row = connection.execute(
                    f"SELECT id, progress_json FROM tasks WHERE status IN ({claim_marks}) "
                    f"AND kind = 'inference' AND (not_before IS NULL OR not_before <= ?) {order}",
                    (*claimable, now),
                ).fetchone()
            if row is None:
                return None
            progress = loads_json(row["progress_json"], {})
            progress["phase"] = TaskStatus.routing.value
            cursor = connection.execute(
                f"UPDATE tasks SET status = ?, queue_position = NULL, progress_json = ?, "
                f"not_before = NULL, updated_at = ? "
                f"WHERE id = ? AND status IN ({claim_marks})",
                (TaskStatus.routing.value, dumps_json(progress), now, row["id"], *claimable),
            )
            if cursor.rowcount != 1:
                return None
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (row["id"], "task.claimed", dumps_json({"status": "routing"}), now),
            )
            return str(row["id"])

    def claim_next_embedding_task(self, max_parallel: int) -> str | None:
        """Reclama un embedding si su carril tiene sitio.

        Sin reserva anti-inanición: aquí todos piden el mismo modelo pequeño,
        y nadie se queda sin turno por tamaño."""
        return self.claim_next_lane_task(TaskKind.embedding, max_parallel)

    def claim_next_cloud_task(self, max_parallel: int) -> str | None:
        """Reclama una tarea del carril cloud si tiene sitio.

        Sin reserva anti-inanición por memoria: nada de aquí ocupa memoria
        local, así que nadie espera por tamaño."""
        return self.claim_next_lane_task(TaskKind.cloud, max_parallel)

    def claim_next_lane_task(self, kind: TaskKind, max_parallel: int) -> str | None:
        """Reclama una tarea de un carril con concurrencia propia.

        Mismo orden que la inferencia —`queue_position`, que ya refleja la
        prioridad al encolar— y la misma regla de `not_before` para lo que
        espera memoria o dependencias.

        El conteo de activos y el reclamo van en la misma transacción
        inmediata: dos vueltas del despachador no pueden pasar el mismo hueco.
        """
        lane = kind.value
        active = ACTIVE_INFERENCE_STATUSES
        marks = ",".join("?" for _ in active)
        claimable = self.CLAIMABLE_INFERENCE_STATUSES
        claim_marks = ",".join("?" for _ in claimable)
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            running = connection.execute(
                f"SELECT COUNT(*) AS total FROM tasks WHERE kind = ? AND status IN ({marks})",
                (lane, *active),
            ).fetchone()
            if int(running["total"]) >= max_parallel:
                return None
            row = connection.execute(
                f"SELECT id, progress_json FROM tasks WHERE status IN ({claim_marks}) "
                f"AND kind = ? AND (not_before IS NULL OR not_before <= ?) "
                f"ORDER BY queue_position ASC, priority ASC, created_at ASC LIMIT 1",
                (*claimable, lane, now),
            ).fetchone()
            if row is None:
                return None
            progress = loads_json(row["progress_json"], {})
            progress["phase"] = TaskStatus.routing.value
            cursor = connection.execute(
                f"UPDATE tasks SET status = ?, queue_position = NULL, progress_json = ?, "
                f"not_before = NULL, updated_at = ? "
                f"WHERE id = ? AND status IN ({claim_marks})",
                (TaskStatus.routing.value, dumps_json(progress), now, row["id"], *claimable),
            )
            if cursor.rowcount != 1:
                return None
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (row["id"], "task.claimed", dumps_json({"status": "routing", "lane": lane}), now),
            )
            return str(row["id"])

    def pending_dependencies(
        self, task_id: str, depends_on: list[str], depends_on_group: str | None,
    ) -> dict[str, Any]:
        """Qué le falta a una tarea para poder correr. Diccionario vacío = nada.

        «Terminada» es cualquier estado terminal, incluidos `failed` y
        `cancelled`: la dependencia se considera resuelta y quien esperaba sigue
        adelante con un aviso (ver ConsensusCoordinator._await_dependencies).
        Esperar eternamente a algo que ya no va a terminar sería peor.

        Un id desconocido NO bloquea: no se puede esperar a una tarea que no
        existe, y un cliente que manda un id caducado dejaría la suya colgada
        para siempre. Se informa aparte para que el aviso lo diga.
        """
        terminal = tuple(status.value for status in TERMINAL_STATUSES)
        pending: dict[str, Any] = {}
        # Solo cuentan las tareas del mismo propietario: la de otro cliente es,
        # para esta, una que no existe (no bloquea), y un grupo es el par
        # (propietario, nombre). Si no, dos apps que usan el mismo nombre de
        # grupo se bloquearían entre sí, y una podría seguir el estado de otra.
        owner_row = self.db.query_one("SELECT client_id FROM tasks WHERE id = ?", (task_id,))
        owner = owner_row["client_id"] if owner_row is not None else None
        if depends_on:
            id_marks = ",".join("?" for _ in depends_on)
            terminal_marks = ",".join("?" for _ in terminal)
            rows = self.db.query_all(
                f"SELECT id, status FROM tasks WHERE id IN ({id_marks}) AND client_id IS ?",
                (*depends_on, owner),
            )
            known = {str(row["id"]): str(row["status"]) for row in rows}
            unfinished = [
                task for task, status in known.items() if status not in terminal
            ]
            missing = [task for task in depends_on if task not in known]
            if unfinished:
                pending["tasks"] = sorted(unfinished)
            if missing:
                pending["unknown_tasks"] = sorted(missing)
        if depends_on_group:
            terminal_marks = ",".join("?" for _ in terminal)
            row = self.db.query_one(
                f"SELECT COUNT(*) AS pending FROM tasks WHERE task_group = ? AND id <> ? "
                f"AND client_id IS ? AND status NOT IN ({terminal_marks})",
                (depends_on_group, task_id, owner, *terminal),
            )
            remaining = int(row["pending"]) if row else 0
            if remaining:
                pending["group"] = depends_on_group
                pending["group_pending"] = remaining
        return pending

    def defer_task_for_dependencies(
        self, task_id: str, pending: dict[str, Any], *, wait_seconds: float,
    ) -> dict[str, Any]:
        """Devuelve la tarea a la cola porque aún le falta trabajo ajeno.

        Misma mecánica que `defer_task_for_memory` —conserva `queue_position` y
        vuelve a ser reclamable dentro de `wait_seconds`— pero sin reserva
        anti-inanición: aquí no compite por un recurso que otros le quiten, solo
        espera a que algo termine, y reservar turno no lo aceleraría.
        """
        now = datetime.now(timezone.utc)
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT dependency_wait_json FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(task_id)
            previous = loads_json(row["dependency_wait_json"], {}) or {}
            not_before = (now + timedelta(seconds=wait_seconds)).isoformat()
            state = {
                **pending,
                "waits": int(previous.get("waits") or 0) + 1,
                "waiting_since": previous.get("waiting_since") or now.isoformat(),
                "retry_at": not_before,
            }
            connection.execute(
                "UPDATE tasks SET status = ?, not_before = ?, dependency_wait_json = ?, "
                "updated_at = ? WHERE id = ?",
                (
                    TaskStatus.waiting_for_dependencies.value, not_before,
                    dumps_json(state), now.isoformat(), task_id,
                ),
            )
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.waiting_for_dependencies", dumps_json(state), now.isoformat()),
            )
            return state

    def dependency_wait_state(self, task_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT dependency_wait_json FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return loads_json(row["dependency_wait_json"], {}) or {}

    def clear_dependency_wait(self, task_id: str) -> None:
        self.db.execute(
            "UPDATE tasks SET not_before = NULL, dependency_wait_json = NULL WHERE id = ?",
            (task_id,),
        )

    def defer_task_for_memory(
        self,
        task_id: str,
        block: dict[str, Any],
        *,
        wait_seconds: float,
        reserve_after: int,
        reserve_window_seconds: float,
    ) -> dict[str, Any]:
        """Devuelve la tarea a la cola porque ahora mismo no hay memoria.

        No es un fallo y no se pierde trabajo: la tarea conserva su sitio en la
        cola (`queue_position` intacto) y vuelve a ser reclamable dentro de
        `wait_seconds`. Mientras tanto el despachador puede adelantar a quien
        sí quepa, que es de lo que se trata.

        Al alcanzar `reserve_after` turnos cedidos abre una ventana de reserva:
        durante ella nadie la adelanta. La ventana caduca sola para que una
        máquina que nunca libera memoria no acabe congelando toda la cola.

        Devuelve el estado de la espera, para el evento y para el panel.
        """
        now = datetime.now(timezone.utc)
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT status, memory_deferrals, memory_reserved_until FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(task_id)
            deferrals = int(row["memory_deferrals"] or 0) + 1
            reserved_until = row["memory_reserved_until"]
            # La reserva se abre una vez al cruzar el umbral y no se renueva en
            # cada aplazamiento: renovarla la haría perpetua, que es justo lo
            # que la ventana existe para impedir.
            if deferrals >= reserve_after and not reserved_until:
                reserved_until = (
                    now + timedelta(seconds=reserve_window_seconds)
                ).isoformat()
            not_before = (now + timedelta(seconds=wait_seconds)).isoformat()
            state = {
                **block,
                "deferrals": deferrals,
                "waiting_since": block.get("waiting_since") or now.isoformat(),
                "retry_at": not_before,
                "reserved_until": reserved_until,
            }
            connection.execute(
                "UPDATE tasks SET status = ?, not_before = ?, memory_deferrals = ?, "
                "memory_reserved_until = ?, memory_block_json = ?, updated_at = ? WHERE id = ?",
                (
                    TaskStatus.waiting_for_memory.value, not_before, deferrals,
                    reserved_until, dumps_json(state), now.isoformat(), task_id,
                ),
            )
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.waiting_for_memory", dumps_json(state), now.isoformat()),
            )
            return state

    def schedule_outage_retry(
        self,
        task_id: str,
        error: dict[str, Any],
        *,
        base_wait_seconds: float,
        max_attempts: int,
    ) -> dict[str, Any] | None:
        """Devuelve a la cola una tarea que cayó con el proveedor, no por ella.

        Una caída de Ollama (2026-10-24, 15:48) tumbó en ráfaga todas las
        tareas que llegaron a reclamarse mientras el runtime se levantaba: con
        el catálogo vacío no había modelos, y la cola entera se fue a `failed`
        con errores que ya decían retryable=true. Aquí ese reintento lo hace el
        broker: espera creciente (base × intento) y el mismo tope que la
        recuperación al arrancar (`processing.max_task_attempts`).

        No reintenta si alguna llamada remota de la tarea llegó a completarse:
        repetir el workflow la pagaría dos veces. Devuelve None cuando no
        procede, y entonces la tarea falla como antes.
        """
        now = datetime.now(timezone.utc)
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT attempt, progress_json FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(task_id)
            next_attempt = int(row["attempt"] or 0) + 1
            if next_attempt >= max_attempts:
                return None
            billed = connection.execute(
                "SELECT deployment FROM model_invocations WHERE task_id = ? AND status = 'completed'",
                (task_id,),
            ).fetchall()
            if any(not is_local_deployment(item["deployment"]) for item in billed):
                return None
            wait_seconds = base_wait_seconds * next_attempt
            not_before = (now + timedelta(seconds=wait_seconds)).isoformat()
            state = {
                "attempt": next_attempt,
                "max_attempts": max_attempts,
                "retry_at": not_before,
                "code": error.get("code"),
                "message": error.get("message"),
            }
            progress = loads_json(row["progress_json"], {})
            progress["phase"] = TaskStatus.queued.value
            progress["outage_retry"] = state
            connection.execute(
                "UPDATE tasks SET status = ?, attempt = ?, not_before = ?, progress_json = ?, "
                "error_json = NULL, updated_at = ? WHERE id = ?",
                (
                    TaskStatus.queued.value, next_attempt, not_before, dumps_json(progress),
                    now.isoformat(), task_id,
                ),
            )
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.retry_scheduled", dumps_json(state), now.isoformat()),
            )
            return state

    def demote_to_inference_lane(self, task_id: str, error: dict[str, Any]) -> bool:
        """Pasa una tarea del carril cloud a la cola local.

        Se usa cuando ningún modelo remoto la atendió. Entra en la cola de
        inferencia según su prioridad, como si acabara de llegar, y no gasta
        un intento: el fallo fue de los remotos, y los locales aún no la han
        visto. El evento lleva el motivo para que el panel diga por qué una
        tarea cloud acabó en la GPU. False si ya no estaba en el carril cloud
        (cancelada entre medias, o bajada por otra vuelta).
        """
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT kind, priority, created_at, progress_json FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row["kind"] != TaskKind.cloud.value:
                return False
            position = _make_room_in_queue(
                connection, int(row["priority"]), str(row["created_at"]),
                exclude_id=task_id, kind=TaskKind.inference.value,
            )
            progress = loads_json(row["progress_json"], {})
            progress = {
                "phase": TaskStatus.queued.value,
                "invocations_completed": 0,
                "invocations_total": progress.get("invocations_total", 1),
                "demoted_from_cloud": {"code": error.get("code"), "message": error.get("message")},
            }
            cursor = connection.execute(
                "UPDATE tasks SET kind = ?, status = ?, queue_position = ?, not_before = NULL, "
                "progress_json = ?, error_json = NULL, updated_at = ? WHERE id = ? AND kind = ?",
                (
                    TaskKind.inference.value, TaskStatus.queued.value, position,
                    dumps_json(progress), now, task_id, TaskKind.cloud.value,
                ),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.lane_demoted", dumps_json({
                    "from": TaskKind.cloud.value, "to": TaskKind.inference.value,
                    "code": error.get("code"), "message": error.get("message"),
                }), now),
            )
            return True

    def abandon_open_invocations(self, task_id: str) -> int:
        """Cierra como 'ambiguous' las invocaciones que la tarea dejó abiertas.

        Una conexión cortada a mitad de respuesta o un timeout de tarea no
        pasan por fail_invocation, y la fila se quedaba en 'started' para
        siempre (192 a 2026-10-25). 'ambiguous' es el mismo estado que usa la
        recuperación al arrancar: no se sabe qué hizo el proveedor, y por eso
        no cuenta ni como acierto ni como fallo en las métricas.
        """
        now = _utc_now_iso()
        cursor = self.db.execute(
            "UPDATE model_invocations SET status = 'ambiguous', completed_at = ?, updated_at = ? "
            "WHERE task_id = ? AND status = 'started'",
            (now, now, task_id),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)

    def clear_memory_wait(self, task_id: str) -> None:
        """Borra el rastro de la espera cuando la tarea por fin arranca.

        Se llama al empezar a ejecutar de verdad, no al reclamar: entre reclamo
        y ejecución todavía puede volver a no haber memoria, y en ese caso el
        contador de aplazamientos debe seguir contando."""
        self.db.execute(
            "UPDATE tasks SET not_before = NULL, memory_deferrals = 0, "
            "memory_reserved_until = NULL, memory_block_json = NULL WHERE id = ?",
            (task_id,),
        )

    def create_ingestion_task(self, file_id: str, filename: str, size_bytes: int) -> str:
        """Fila de tarea para una conversión de fichero.

        `request_json` no es un TaskCreateRequest: es un descriptor del trabajo.
        Una conversión no tiene prompt, ni modelo, ni estrategia, y fabricarle
        un contrato de inferencia sintético solo para que valide contaminaría
        el contrato con un caso que no es una inferencia. Quien lea la petición
        debe mirar antes el `kind` (ver `get_task_kind`).
        """
        task_id = f"task_{uuid4().hex}"
        now = _utc_now_iso()
        descriptor = {"file_id": file_id, "filename": filename, "size_bytes": size_bytes}
        progress = {"phase": TaskStatus.queued.value, "filename": filename}
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(queue_position), 0) AS pos FROM tasks"
            ).fetchone()
            queue_position = int(row["pos"]) + 1 if row else 1
            connection.execute(
                """
                INSERT INTO tasks (
                    id, request_id, request_json, kind, status, priority, queue_position,
                    progress_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id, f"ingestion-{file_id}", dumps_json(descriptor),
                    TaskKind.ingestion.value, TaskStatus.queued.value, 100, queue_position,
                    dumps_json(progress), now, now,
                ),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.created", dumps_json({"kind": TaskKind.ingestion.value}), now),
            )
        return task_id

    def get_task_kind(self, task_id: str) -> TaskKind:
        row = self.db.query_one("SELECT kind FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return TaskKind(row["kind"])

    def claim_next_ingestion_task(self, max_concurrent: int) -> tuple[str, str] | None:
        """Reclama una conversión si el carril tiene sitio: (task_id, file_id).

        A diferencia de la inferencia, aquí no hay invariante de uno: el límite
        es configurable porque convertir dos ficheros a la vez es razonable y
        convertir diez es asfixiar la máquina. Antes de los carriles no había
        límite ninguno: cada subida arrancaba su propio hilo."""
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            active = connection.execute(
                "SELECT COUNT(*) AS total FROM tasks WHERE kind = 'ingestion' AND status = ?",
                (TaskStatus.converting.value,),
            ).fetchone()
            if int(active["total"]) >= max_concurrent:
                return None
            row = connection.execute(
                "SELECT id, request_json, progress_json FROM tasks "
                "WHERE kind = 'ingestion' AND status = 'queued' "
                "ORDER BY queue_position ASC, created_at ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            progress = loads_json(row["progress_json"], {})
            progress["phase"] = TaskStatus.converting.value
            cursor = connection.execute(
                "UPDATE tasks SET status = ?, queue_position = NULL, progress_json = ?, updated_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (TaskStatus.converting.value, dumps_json(progress), now, row["id"]),
            )
            if cursor.rowcount != 1:
                return None
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (row["id"], "task.claimed", dumps_json({"status": TaskStatus.converting.value}), now),
            )
            descriptor = loads_json(row["request_json"], {}) or {}
            return str(row["id"]), str(descriptor.get("file_id") or "")

    def requeue_interrupted_ingestion_tasks(self) -> int:
        """Devuelve a la cola las conversiones que quedaron a medias.

        Su recuperación es más simple que la de inferencia: no hay invocaciones
        ambiguas que resolver ni coste que se haya podido facturar. Convertir
        otra vez es idempotente."""
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            rows = connection.execute(
                "SELECT id FROM tasks WHERE kind = 'ingestion' AND status = ?",
                (TaskStatus.converting.value,),
            ).fetchall()
            for row in rows:
                connection.execute(
                    "UPDATE tasks SET status = 'queued', updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                connection.execute(
                    "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                    (row["id"], "task.requeued", dumps_json({"reason": "interrupted"}), now),
                )
            return len(rows)

    def ingestion_task_for_file(self, file_id: str) -> str | None:
        row = self.db.query_one(
            "SELECT id FROM tasks WHERE kind = 'ingestion' AND request_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (f"ingestion-{file_id}",),
        )
        return str(row["id"]) if row else None

    def update_task(
        self,
        task_id: str,
        status: TaskStatus,
        progress: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        clear_queue_position: bool = False,
    ) -> TaskStateResponse:
        now = _utc_now_iso()
        assignments = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status.value, now]
        if progress is not None:
            assignments.append("progress_json = ?")
            params.append(dumps_json(progress))
        if result is not None:
            assignments.append("result_json = ?")
            params.append(dumps_json(result))
        if error is not None:
            assignments.append("error_json = ?")
            params.append(dumps_json(error))
        if clear_queue_position:
            assignments.append("queue_position = NULL")
        params.append(task_id)
        with self.db.transaction() as connection:
            connection.execute(f"UPDATE tasks SET {', '.join(assignments)} WHERE id = ?", params)
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.status_changed", dumps_json({"status": status.value}), now),
            )
        return self.get_task(task_id)

    def is_cancel_requested(self, task_id: str) -> bool:
        row = self.db.query_one("SELECT cancel_requested, status FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return bool(row["cancel_requested"]) or row["status"] == TaskStatus.cancelled.value

    def get_consensus_run_id(self, task_id: str) -> str | None:
        row = self.db.query_one(
            "SELECT id FROM consensus_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
            (task_id,),
        )
        return str(row["id"]) if row else None

    def start_invocation(
        self,
        task_id: str,
        run_id: str | None,
        role: str,
        model: ModelReference,
        task_type: str,
        was_loaded: bool | None = None,
        *,
        excluded_from_learning: bool = False,
        fingerprint: dict[str, Any] | None = None,
        compression: dict[str, str] | None = None,
    ) -> str:
        """Checkpoint pre-vuelo: la fila existe ANTES de llamar al proveedor.

        Si el proceso muere con la llamada en el aire, la recuperación
        encontrará esta fila en 'started' y sabrá que la inferencia pudo
        llegar a ejecutarse (y facturarse) aunque no haya respuesta persistida.
        task_type (app.task_classifier) permite luego segmentar las métricas
        de enrutamiento por naturaleza de la tarea (código/prosa/contexto
        largo) en vez de agregarlas todas en un único score.

        was_loaded registra si el modelo ya estaba en VRAM al arrancar: la
        latencia de un modelo local en frío incluye la carga desde disco, y
        mezclar ambas poblaciones en una media hace inservible la estimación
        de tiempo. None = no se sabe (o no aplica, como en cloud).

        excluded_from_learning propaga el marcador de la tarea: esta fila se
        contabiliza como cualquier otra pero no alimenta las métricas del router
        (ver TaskCreateRequest.exclude_from_model_learning).

        fingerprint es la configuración con la que se va a servir, capturada
        AHORA y no al terminar: es lo que permite comparar dos invocaciones de
        una tirada larga que el proveedor cambió por medio.

        compression es el eco {requested, effective} de la compresión de prompt
        de ESTA llamada (no de la tarea): el broker fuerza `off` en las que
        procesan contenido generado, así que el valor de la petición no describe
        lo que le pasó a cada invocación.
        """
        invocation_id = f"inv_{uuid4().hex}"
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO model_invocations (id, task_id, run_id, role, provider, deployment, model, "
                "task_type, was_loaded, excluded_from_learning, fingerprint_hash, fingerprint_json, "
                "prompt_compression_json, "
                "tokens_input, tokens_output, cost_usd, started_at, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, 'started', ?, ?)",
                (
                    invocation_id, task_id, run_id, role,
                    model.provider, model.deployment, model.model, task_type,
                    None if was_loaded is None else int(was_loaded),
                    int(excluded_from_learning),
                    (fingerprint or {}).get("hash"),
                    dumps_json(fingerprint) if fingerprint else None,
                    dumps_json(compression) if compression else None,
                    now, now, now,
                ),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (
                    task_id,
                    "model_invocation.started",
                    dumps_json({
                        "invocation_id": invocation_id,
                        "role": role,
                        "provider": model.provider,
                        "deployment": model.deployment,
                        "model": model.model,
                    }),
                    now,
                ),
            )
        # La llamada al proveedor que sigue a este checkpoint corre en este
        # mismo contexto: así sabe a qué invocación pertenece (app.larm).
        invocation_context.bind(task_id, invocation_id)
        return invocation_id

    @staticmethod
    def _record_output_cap(
        connection: Any, task_id: str, invocation_id: str, output: ModelOutput, now: str,
    ) -> None:
        """Evento `generation.output_capped` cuando el proveedor recortó el
        tope de salida para caber en la ventana. Antes el recorte solo se veía
        comparando generation_json con la petición a mano."""
        generation = output.generation or {}
        requested = generation.get("max_output_tokens_requested")
        if requested is None:
            return
        connection.execute(
            "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (
                task_id,
                "generation.output_capped",
                dumps_json({
                    "invocation_id": invocation_id,
                    "max_output_tokens_requested": requested,
                    "max_output_tokens": generation.get("max_output_tokens"),
                }),
                now,
            ),
        )

    @staticmethod
    def _served_with(connection: Any, invocation_id: str, output: ModelOutput) -> tuple[str, list[Any]]:
        """Fragmento SQL con lo que el proveedor declara de la llamada real.

        Son dos cosas que solo se saben al volver: los parámetros efectivos
        —`max_output_tokens` puede haberse recortado para caber en la ventana—
        y los componentes de huella que viajan en la respuesta (capa C:
        `system_fingerprint` de un proveedor cloud no está en ningún catálogo).
        La huella guardada al arrancar se conserva y solo se le añade lo nuevo.
        """
        assignments: list[str] = []
        params: list[Any] = []
        if output.generation:
            assignments.append("generation_json = ?")
            params.append(dumps_json(output.generation))
        if output.fingerprint_observed or output.fingerprint_extensions:
            row = connection.execute(
                "SELECT fingerprint_json FROM model_invocations WHERE id = ?", (invocation_id,),
            ).fetchone()
            stored = loads_json(row["fingerprint_json"], None) if row is not None else None
            merged = execution_fingerprint.merge(
                stored, output.fingerprint_observed, output.fingerprint_extensions,
            )
            if merged is not None:
                assignments.extend(["fingerprint_hash = ?", "fingerprint_json = ?"])
                params.extend([merged["hash"], dumps_json(merged)])
        return ("".join(f", {item}" for item in assignments), params)

    def complete_invocation(self, invocation_id: str, task_id: str, output: ModelOutput) -> None:
        """Cierra el checkpoint con la respuesta real (tokens, coste, latencia)."""
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            served, served_params = self._served_with(connection, invocation_id, output)
            connection.execute(
                "UPDATE model_invocations SET output_json = ?, tokens_input = ?, tokens_output = ?, "
                f"cost_usd = ?, latency_ms = ?, completed_at = ?, status = 'completed'{served}, updated_at = ? "
                "WHERE id = ?",
                (
                    dumps_json(output.technical_output()),
                    output.tokens_input,
                    output.tokens_output,
                    output.cost_usd,
                    output.latency_ms,
                    now,
                    *served_params,
                    now,
                    invocation_id,
                ),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "model_invocation.completed", dumps_json({"invocation_id": invocation_id}), now),
            )
            self._record_output_cap(connection, task_id, invocation_id, output, now)

    def fail_invocation(
        self,
        invocation_id: str,
        task_id: str,
        code: str,
        message: str,
        output: ModelOutput | None = None,
    ) -> None:
        """Cierra el checkpoint como fallido.

        output es lo que el modelo llegó a devolver cuando quien declara el
        fallo es el broker DESPUÉS de recibir la respuesta (PROMPT_ECHOED es el
        caso vivo). Sin él la fila quedaba a cero tokens, sin coste y sin
        texto: el gasto real desaparecía de las métricas y de la respuesta que
        rompió la tarea no quedaba nada que auditar, justo la que más falta
        hace ver. Un fallo de transporte no trae output y la fila se queda como
        siempre.
        """
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            if output is None:
                connection.execute(
                    "UPDATE model_invocations SET completed_at = ?, status = 'failed', "
                    "error_code = ?, updated_at = ? WHERE id = ?",
                    (now, code, now, invocation_id),
                )
            else:
                served, served_params = self._served_with(connection, invocation_id, output)
                connection.execute(
                    "UPDATE model_invocations SET output_json = ?, tokens_input = ?, "
                    "tokens_output = ?, cost_usd = ?, latency_ms = ?, completed_at = ?, "
                    f"status = 'failed', error_code = ?{served}, updated_at = ? WHERE id = ?",
                    (
                        dumps_json(output.technical_output()),
                        output.tokens_input,
                        output.tokens_output,
                        output.cost_usd,
                        output.latency_ms,
                        now,
                        code,
                        *served_params,
                        now,
                        invocation_id,
                    ),
                )
                self._record_output_cap(connection, task_id, invocation_id, output, now)
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (
                    task_id,
                    "model_invocation.failed",
                    dumps_json({"invocation_id": invocation_id, "code": code, "message": message}),
                    now,
                ),
            )

    def set_stage_status(self, task_id: str, run_id: str | None, stage_type: str, status: str) -> None:
        """Checkpoint de etapa del consenso (queued → running → completed/failed).

        Da observabilidad del punto exacto de una interrupción; las tareas
        single no tienen run ni etapas y la llamada es un no-op.
        """
        if run_id is None:
            return
        now = _utc_now_iso()
        self.db.execute(
            "UPDATE stages SET status = ?, "
            "attempts = attempts + CASE WHEN ? = 'running' THEN 1 ELSE 0 END, updated_at = ? "
            "WHERE task_id = ? AND run_id = ? AND stage_type = ?",
            (status, status, now, task_id, run_id, stage_type),
        )

    def complete_single_task(
        self,
        task_id: str,
        invocation_id: str,
        model: ModelReference,
        output: ModelOutput,
        *,
        progress: dict[str, Any],
        result: dict[str, Any],
    ) -> str:
        """Cierra el checkpoint de invocación y el resultado terminal en la
        misma transacción: o queda todo persistido o nada (la recuperación
        tratará la fila 'started' como ambigua)."""
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            row = connection.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None or row["status"] == TaskStatus.cancelled.value:
                raise ProviderError("TASK_CANCELLED", "La tarea fue cancelada antes de persistir el resultado")
            served, served_params = self._served_with(connection, invocation_id, output)
            connection.execute(
                "UPDATE model_invocations SET output_json = ?, tokens_input = ?, tokens_output = ?, "
                f"cost_usd = ?, latency_ms = ?, completed_at = ?, status = 'completed'{served}, updated_at = ? "
                "WHERE id = ?",
                (
                    dumps_json(output.technical_output()), output.tokens_input, output.tokens_output,
                    output.cost_usd, output.latency_ms, now, *served_params, now, invocation_id,
                ),
            )
            connection.execute(
                "UPDATE tasks SET status = ?, progress_json = ?, result_json = ?, queue_position = NULL, updated_at = ? "
                "WHERE id = ?",
                (TaskStatus.completed.value, dumps_json(progress), dumps_json(result), now, task_id),
            )
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "model_invocation.completed", dumps_json({
                    "invocation_id": invocation_id, "role": "single", "model": model.model,
                }), now),
            )
            connection.execute(
                "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "task.status_changed", dumps_json({"status": TaskStatus.completed.value}), now),
            )
        return invocation_id

    def record_artifact(
        self,
        task_id: str,
        run_id: str | None,
        invocation_id: str | None,
        artifact_type: str,
        artifact: ArtifactRecord,
    ) -> str:
        artifact_id = f"art_{uuid4().hex}"
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO artifacts (
                    id, task_id, run_id, invocation_id, artifact_type,
                    path, sha256, size_bytes, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    task_id,
                    run_id,
                    invocation_id,
                    artifact_type,
                    artifact.path,
                    artifact.sha256,
                    artifact.size_bytes,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (
                    task_id,
                    "artifact.created",
                    dumps_json({"artifact_id": artifact_id, "type": artifact_type, "path": artifact.path}),
                    now,
                ),
            )
        return artifact_id

    def list_queue(self, *, terminal_limit: int = QUEUE_TERMINAL_LIMIT) -> QueueResponse:
        """Cola viva completa y solo las últimas tareas terminadas.

        Hasta 2026-11-20 esto era un `SELECT * FROM tasks` sin filtro: cada
        llamada a `GET /api/v1/queue` —ruta pública, sin credencial— leía la
        tabla entera con prompts y resultados. En la BD real del autor eran
        21.748 tareas y ~784 MB por petición, para devolver ids y estados. Ahora
        pendientes y en curso salen completas (son la cola) y las terminadas se
        recortan a las `terminal_limit` más recientes, leyendo solo las columnas
        que el contrato devuelve.
        """
        columns = (
            "id, kind, status, request_id, priority, queue_position, created_at, updated_at, "
            "memory_block_json"
        )
        # `waiting_for_tools` queda fuera a propósito, como siempre: la tarea
        # espera al cliente, no a la máquina (Client_API §9).
        live = (*PENDING_QUEUE_STATUSES, *ACTIVE_TASK_STATUSES)
        marks = ",".join("?" for _ in live)
        live_rows = self.db.query_all(
            f"SELECT {columns} FROM tasks WHERE status IN ({marks}) "
            "ORDER BY queue_position ASC, updated_at DESC",
            live,
        )
        terminal_marks = ",".join("?" for _ in TERMINAL_QUEUE_STATUSES)
        terminal_rows = self.db.query_all(
            f"SELECT {columns} FROM tasks WHERE status IN ({terminal_marks}) "
            "ORDER BY updated_at DESC LIMIT ?",
            (*TERMINAL_QUEUE_STATUSES, max(0, terminal_limit)),
        )
        pending: list[QueueItem] = []
        active: list[QueueItem] = []
        for row in live_rows:
            item = self._row_to_queue_item(row)
            if item.status.value in PENDING_QUEUE_STATUSES:
                pending.append(item)
            else:
                active.append(item)
        terminal = [self._row_to_queue_item(row) for row in terminal_rows]
        return QueueResponse(pending=pending, active=active, terminal=terminal)

    def request_cancel(self, task_id: str) -> TaskStateResponse:
        task = self.get_task(task_id)
        now = _utc_now_iso()
        if task.status in {TaskStatus.completed, TaskStatus.failed, TaskStatus.cancelled}:
            return task
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET cancel_requested = 1, status = ?, queue_position = NULL, updated_at = ?
                WHERE id = ? AND status NOT IN ('completed', 'failed', 'cancelled')
                """,
                (TaskStatus.cancelled.value, now, task_id),
            )
            if cursor.rowcount == 1:
                connection.execute(
                    "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, "task.cancelled", dumps_json({"requested": True}), now),
                )
        return self.get_task(task_id)

    def pending_task_ids(self) -> list[str]:
        """Ids de todo lo que sigue esperando turno, en orden de cola.

        Lo usa la cancelación en bloque cuando el alcance es "todas las
        pendientes": el panel solo pinta las primeras 50, así que sacar los ids
        de lo que se ve cancelaría de menos sin decirlo.
        """
        marks = ",".join("?" for _ in PENDING_QUEUE_STATUSES)
        rows = self.db.query_all(
            f"SELECT id FROM tasks WHERE status IN ({marks}) "
            "ORDER BY queue_position ASC, created_at ASC",
            PENDING_QUEUE_STATUSES,
        )
        return [str(row["id"]) for row in rows]

    def request_cancel_many(self, task_ids: Sequence[str]) -> list[str]:
        """Cancela varias tareas en UNA transacción; devuelve las canceladas.

        La transacción única no es cosmética: con una por tarea, el despachador
        puede reclamar entre medias una de las que aún faltan y ponerse a
        ejecutar trabajo que el usuario ya había dado por cancelado. Las que ya
        estaban terminadas o no existen se ignoran —lo que se pedía, que no
        corran, ya se cumple— y quedan fuera del resultado para que el recuento
        que se le enseña al usuario sea el de verdad.
        """
        unique = list(dict.fromkeys(task_ids))
        if not unique:
            return []
        now = _utc_now_iso()
        cancelled: list[str] = []
        with self.db.transaction() as connection:
            for task_id in unique:
                cursor = connection.execute(
                    """
                    UPDATE tasks
                    SET cancel_requested = 1, status = ?, queue_position = NULL, updated_at = ?
                    WHERE id = ? AND status NOT IN ('completed', 'failed', 'cancelled')
                    """,
                    (TaskStatus.cancelled.value, now, task_id),
                )
                if cursor.rowcount != 1:
                    continue
                connection.execute(
                    "INSERT INTO events (task_id, event_type, payload_json, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (task_id, "task.cancelled", dumps_json({"requested": True, "bulk": True}), now),
                )
                cancelled.append(task_id)
        return cancelled

    def reorder_queue(self, task_ids: list[str]) -> QueueResponse:
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            marks = ",".join("?" for _ in PENDING_QUEUE_STATUSES)
            rows = connection.execute(
                f"SELECT id FROM tasks WHERE status IN ({marks})", PENDING_QUEUE_STATUSES,
            ).fetchall()
            current_ids = {str(row["id"]) for row in rows}
            if set(task_ids) != current_ids:
                raise ValueError("task_ids must contain exactly all queued task ids")
            for position, task_id in enumerate(task_ids, start=1):
                connection.execute(
                    f"UPDATE tasks SET queue_position = ?, updated_at = ? "
                    f"WHERE id = ? AND status IN ({marks})",
                    (position, now, task_id, *PENDING_QUEUE_STATUSES),
                )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (None, "queue.reordered", dumps_json({"task_ids": task_ids}), now),
            )
        return self.list_queue()

    def event_payloads(self, task_id: str, event_type: str) -> list[dict[str, Any]]:
        """Payloads de un tipo de evento de una tarea, en orden cronológico."""
        rows = self.db.query_all(
            "SELECT payload_json FROM events WHERE task_id = ? AND event_type = ? ORDER BY id ASC",
            (task_id, event_type),
        )
        return [loads_json(row["payload_json"], {}) or {} for row in rows]

    def append_result_warnings(self, task_id: str, warnings: list[str]) -> None:
        """Añade avisos al resultado ya escrito, sin tocar nada más.

        Los escribe quien sabe del aviso pero no del resultado: la espera por
        dependencias ocurre antes de elegir estrategia y el resultado lo redacta
        cada estrategia por su cuenta. Sin este canal el aviso se quedaría en el
        log de eventos, que es justo donde nadie lo va a ver.
        """
        if not warnings:
            return
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT result_json FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if row is None or not row["result_json"]:
                return
            result = loads_json(row["result_json"], None)
            if not isinstance(result, dict):
                return
            existing = result.get("warnings")
            result["warnings"] = [*existing, *warnings] if isinstance(existing, list) else list(warnings)
            connection.execute(
                "UPDATE tasks SET result_json = ?, updated_at = ? WHERE id = ?",
                (dumps_json(result), _utc_now_iso(), task_id),
            )

    def add_event(self, task_id: str | None, event_type: str, payload: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (task_id, event_type, dumps_json(payload), _utc_now_iso()),
        )

    def record_routing_case(
        self,
        task_id: str,
        signal_bucket: str,
        chosen_strategy: str,
        final_strategy: str,
        escalated: bool,
        status: str,
        cost_usd: float,
        latency_ms: float | None,
    ) -> None:
        """Persiste un caso de enrutamiento (señales → decisión → resultado) para
        que el aprendizaje adaptativo (pieza 3) aprenda de la evidencia."""
        self.db.execute(
            "INSERT INTO routing_cases (task_id, signal_bucket, chosen_strategy, final_strategy, "
            "escalated, status, cost_usd, latency_ms, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id, signal_bucket, chosen_strategy, final_strategy,
                1 if escalated else 0, status, float(cost_usd), latency_ms, _utc_now_iso(),
            ),
        )

    def routing_cases_for_bucket(self, signal_bucket: str, limit: int = 500) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT chosen_strategy, final_strategy, escalated, status, cost_usd, latency_ms "
            "FROM routing_cases WHERE signal_bucket = ? ORDER BY created_at DESC LIMIT ?",
            (signal_bucket, limit),
        )
        return [
            {
                "chosen_strategy": row["chosen_strategy"],
                "final_strategy": row["final_strategy"],
                "escalated": bool(row["escalated"]),
                "status": row["status"],
                "cost_usd": float(row["cost_usd"] or 0),
                "latency_ms": row["latency_ms"],
            }
            for row in rows
        ]

    def latest_event_payload(self, task_id: str, event_type: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT payload_json FROM events WHERE task_id = ? AND event_type = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (task_id, event_type),
        )
        if row is None:
            return None
        payload = loads_json(row["payload_json"], None)
        return payload if isinstance(payload, dict) else None

    def has_event(self, task_id: str, event_type: str) -> bool:
        return self.db.query_one(
            "SELECT 1 FROM events WHERE task_id = ? AND event_type = ? LIMIT 1",
            (task_id, event_type),
        ) is not None

    def routing_case_buckets(self, limit: int = 50) -> list[dict[str, Any]]:
        """Resumen agregado de casos por tipo de petición (bucket de señales):
        total, escalados, y desglose por estrategia final con tasa de éxito."""
        rows = self.db.query_all(
            "SELECT signal_bucket, final_strategy, chosen_strategy, escalated, status, "
            "COUNT(*) AS n FROM routing_cases "
            "GROUP BY signal_bucket, final_strategy, chosen_strategy, escalated, status",
        )
        buckets: dict[str, dict[str, Any]] = {}
        for row in rows:
            bucket = buckets.setdefault(row["signal_bucket"], {
                "signal_bucket": row["signal_bucket"], "total": 0, "escalated": 0,
                "single_chosen": 0, "strategies": {},
            })
            n = int(row["n"])
            bucket["total"] += n
            if row["escalated"]:
                bucket["escalated"] += n
            if row["chosen_strategy"] == "single":
                bucket["single_chosen"] += n
            strat = bucket["strategies"].setdefault(
                row["final_strategy"], {"total": 0, "completed": 0},
            )
            strat["total"] += n
            if row["status"] == "completed":
                strat["completed"] += n
        ordered = sorted(buckets.values(), key=lambda b: b["total"], reverse=True)
        return ordered[:limit]

    def task_cost_and_latency(self, task_id: str) -> tuple[float, float | None]:
        row = self.db.query_one(
            "SELECT COALESCE(SUM(cost_usd), 0) AS cost, SUM(latency_ms) AS latency "
            "FROM model_invocations WHERE task_id = ?",
            (task_id,),
        )
        if row is None:
            return 0.0, None
        return float(row["cost"] or 0), (float(row["latency"]) if row["latency"] is not None else None)

    def pause_for_client_tools(
        self,
        task_id: str,
        agent_state: dict[str, Any],
        pending_tool_calls: list[dict[str, Any]],
        progress: dict[str, Any],
    ) -> None:
        """Congela la conversación del agente y deja la tarea a la espera de que
        el cliente resuelva las tool_calls pendientes (passthrough)."""
        now = _utc_now_iso()
        result = {"pending_tool_calls": pending_tool_calls, "status": "waiting_for_tools"}
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE tasks SET status = ?, agent_state_json = ?, progress_json = ?, "
                "result_json = ?, queue_position = NULL, updated_at = ? WHERE id = ?",
                (
                    TaskStatus.waiting_for_tools.value, dumps_json(agent_state),
                    dumps_json(progress), dumps_json(result), now, task_id,
                ),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "agent.paused", dumps_json({"pending_tool_calls": pending_tool_calls}), now),
            )

    def urgent_task_waiting(self, priority: int, *, exclude_id: str) -> str | None:
        """Tarea en cola, lista para correr y más urgente que `priority`.

        Solo cuenta `queued`: una que espera memoria o dependencias no correría
        aunque se le cediera el turno, y cederlo en balde haría que el agente
        se pausara y retomara en bucle cada pocos segundos."""
        row = self.db.query_one(
            "SELECT id FROM tasks WHERE kind = 'inference' AND status = 'queued' "
            "AND (not_before IS NULL OR not_before <= ?) AND priority < ? AND id <> ? "
            "ORDER BY queue_position ASC, priority ASC, created_at ASC LIMIT 1",
            (_utc_now_iso(), priority, exclude_id),
        )
        return str(row["id"]) if row is not None else None

    def yield_agent_turn(
        self,
        task_id: str,
        agent_state: dict[str, Any],
        progress: dict[str, Any],
        *,
        urgent_task_id: str,
    ) -> None:
        """Congela al agente entre iteraciones y lo devuelve a la cola para que
        pase una tarea más urgente."""
        self._yield_turn(
            task_id, "agent_state_json", agent_state, progress,
            event_type="agent.yielded", urgent_task_id=urgent_task_id,
            event_payload={"iteration": agent_state.get("iteration")},
        )

    def yield_consensus_turn(
        self,
        task_id: str,
        consensus_state: dict[str, Any],
        progress: dict[str, Any],
        *,
        urgent_task_id: str,
    ) -> None:
        """Congela un mixture_of_agents entre oleadas (o tras la primera
        síntesis) y lo devuelve a la cola para que pase una tarea más urgente."""
        self._yield_turn(
            task_id, "consensus_state_json", consensus_state, progress,
            event_type="consensus.yielded", urgent_task_id=urgent_task_id,
            event_payload={
                "waves_done": consensus_state.get("waves_done"),
                "proposals": len(consensus_state.get("proposals") or []),
                "synthesized": consensus_state.get("synthesis") is not None,
            },
        )

    def yield_map_reduce_turn(
        self,
        task_id: str,
        map_reduce_state: dict[str, Any],
        progress: dict[str, Any],
        *,
        urgent_task_id: str,
    ) -> None:
        """Congela un map-reduce entre fragmentos (o entre reducciones) y lo
        devuelve a la cola para que pase una tarea más urgente."""
        self._yield_turn(
            task_id, "map_reduce_state_json", map_reduce_state, progress,
            event_type="chunking.yielded", urgent_task_id=urgent_task_id,
            event_payload={
                "phase": map_reduce_state.get("phase"),
                "chunks_done": len(map_reduce_state.get("map_partials") or []),
                "chunks_total": map_reduce_state.get("chunks_total"),
            },
        )

    def load_consensus_state(self, task_id: str) -> dict[str, Any] | None:
        return self._load_state(task_id, "consensus_state_json")

    def load_map_reduce_state(self, task_id: str) -> dict[str, Any] | None:
        return self._load_state(task_id, "map_reduce_state_json")

    def _load_state(self, task_id: str, state_column: str) -> dict[str, Any] | None:
        assert state_column in {"consensus_state_json", "map_reduce_state_json"}
        row = self.db.query_one(f"SELECT {state_column} FROM tasks WHERE id = ?", (task_id,))
        if row is None or row[state_column] is None:
            return None
        state = loads_json(row[state_column], None)
        return state if isinstance(state, dict) else None

    def _yield_turn(
        self,
        task_id: str,
        state_column: str,
        state: dict[str, Any],
        progress: dict[str, Any],
        *,
        event_type: str,
        urgent_task_id: str,
        event_payload: dict[str, Any],
    ) -> None:
        """Devuelve a la cola una tarea que cede el turno con su estado
        congelado. Vuelve por su prioridad y su hora de llegada: detrás de lo
        urgente, delante de lo que entró después."""
        assert state_column in {"agent_state_json", "consensus_state_json", "map_reduce_state_json"}
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            own = connection.execute(
                "SELECT priority, created_at FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if own is None:
                raise KeyError(task_id)
            position = _make_room_in_queue(
                connection, int(own["priority"]), str(own["created_at"]), exclude_id=task_id,
            )
            connection.execute(
                f"UPDATE tasks SET status = 'queued', {state_column} = ?, progress_json = ?, "
                f"result_json = NULL, queue_position = ?, updated_at = ? WHERE id = ?",
                (dumps_json(state), dumps_json(progress), position, now, task_id),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, event_type, dumps_json({
                    **event_payload, "urgent_task_id": urgent_task_id,
                }), now),
            )

    def load_agent_state(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT agent_state_json FROM tasks WHERE id = ?", (task_id,))
        if row is None or row["agent_state_json"] is None:
            return None
        state = loads_json(row["agent_state_json"], None)
        return state if isinstance(state, dict) else None

    def resume_with_tool_results(self, task_id: str, tool_results: list[dict[str, str]]) -> None:
        """Añade los resultados de las tools del cliente a la conversación y
        re-encola la tarea para que el dispatcher reanude el bucle del agente."""
        now = _utc_now_iso()
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT status, agent_state_json FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row["status"] != TaskStatus.waiting_for_tools.value:
                raise ValueError(f"La tarea no está esperando tools (estado {row['status']})")
            state = loads_json(row["agent_state_json"], None)
            if not isinstance(state, dict):
                raise ValueError("No hay estado de agente que reanudar")
            pending_ids = {str(item.get("id")) for item in state.get("pending_tool_calls") or []}
            provided_ids = {str(item.get("tool_call_id")) for item in tool_results}
            if pending_ids != provided_ids:
                raise ValueError(
                    f"Los tool_call_id no coinciden con los pendientes: esperados {sorted(pending_ids)}"
                )
            messages = list(state.get("messages") or [])
            for item in tool_results:
                messages.append({
                    "role": "tool",
                    "tool_call_id": str(item.get("tool_call_id")),
                    "content": str(item.get("content") or ""),
                })
            state["messages"] = messages
            state["pending_tool_calls"] = []
            state["resumed"] = True
            # Reentra por ORDEN DE LLEGADA, no por el final de la cola. Es la
            # misma regla que ya rige para quien cede el turno esperando memoria
            # (ver CLAIMABLE_INFERENCE_STATUSES): ceder el turno no degrada a la
            # tarea. Mandarla al final penalizaba justo al trabajo que ya está
            # en vuelo —una investigación de diez pasos pagaba diez veces la
            # espera de la cola entera— y ninguna prioridad podía rescatarla,
            # porque `queue_position` manda sobre `priority` en el reclamo.
            # Se cuela delante de lo que llegó después de ella; los empates los
            # rompe `created_at`, que es el desempate final del ORDER BY.
            # La prioridad también cuenta aquí: lo urgente que entró después
            # sigue por delante, y la reanudada no adelanta a nadie más urgente.
            own = connection.execute(
                "SELECT priority, created_at FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            position = _make_room_in_queue(
                connection, int(own["priority"]), str(own["created_at"]), exclude_id=task_id,
            )
            connection.execute(
                "UPDATE tasks SET status = 'queued', agent_state_json = ?, result_json = NULL, "
                "queue_position = ?, updated_at = ? WHERE id = ?",
                (dumps_json(state), position, now, task_id),
            )
            connection.execute(
                "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, "agent.resumed", dumps_json({"tool_results": len(tool_results)}), now),
            )

    def recover_interrupted_tasks(self, max_attempts: int | None = None) -> int:
        """Re-encola tareas interrumpidas según lo que había en vuelo al morir.

        Las invocaciones que quedaron en 'started' pasan a 'ambiguous': no se
        sabe si el proveedor llegó a ejecutar (y facturar) la llamada. Si
        alguna era remota, la tarea NO se reintenta automáticamente — repetir
        el workflow podría pagar dos veces la misma inferencia — y se marca
        failed con código explícito para que el operador decida. Con solo
        llamadas locales el reintento automático es seguro: cuesta cómputo,
        no dinero.
        """
        # Inferencia, embeddings y cloud: las conversiones interrumpidas las
        # recupera `requeue_interrupted_ingestion_tasks`, que no tiene que
        # razonar sobre invocaciones ambiguas ni sobre coste ya facturado.
        active_statuses = ACTIVE_INFERENCE_STATUSES
        placeholders = ",".join("?" for _ in active_statuses)
        now = _utc_now_iso()
        recovered = 0
        with self.db.transaction() as connection:
            rows = connection.execute(
                "SELECT id, attempt, progress_json FROM tasks "
                f"WHERE kind IN ('inference', 'embedding', 'cloud') AND status IN ({placeholders})",
                active_statuses,
            ).fetchall()
            position = 0
            for row in rows:
                started = connection.execute(
                    "SELECT id, provider, deployment, model FROM model_invocations "
                    "WHERE task_id = ? AND status = 'started'",
                    (row["id"],),
                ).fetchall()
                for item in started:
                    connection.execute(
                        "UPDATE model_invocations SET status = 'ambiguous', updated_at = ? WHERE id = ?",
                        (now, item["id"]),
                    )
                    connection.execute(
                        "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                        (
                            row["id"],
                            "model_invocation.ambiguous",
                            dumps_json({
                                "invocation_id": item["id"],
                                "provider": item["provider"],
                                "deployment": item["deployment"],
                                "model": item["model"],
                            }),
                            now,
                        ),
                    )
                ambiguous_remote = [
                    f"{item['provider']}/{item['deployment']}/{item['model']}"
                    for item in started
                    if not is_local_deployment(item["deployment"])
                ]
                if ambiguous_remote:
                    progress = loads_json(row["progress_json"], {})
                    progress["phase"] = TaskStatus.failed.value
                    error = {
                        "code": "RECOVERY_AMBIGUOUS_REMOTE_CALL",
                        "message": (
                            "La tarea se interrumpió con llamadas remotas en vuelo que pudieron "
                            "facturarse: " + ", ".join(ambiguous_remote) + ". No se reintenta "
                            "automáticamente; verifica el consumo en el proveedor y reenvía la "
                            "tarea si procede."
                        ),
                        "retryable": False,
                        "ambiguous_invocations": ambiguous_remote,
                    }
                    connection.execute(
                        """
                        UPDATE tasks
                        SET status = 'failed',
                            queue_position = NULL,
                            progress_json = ?,
                            error_json = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (dumps_json(progress), dumps_json(error), now, row["id"]),
                    )
                    connection.execute(
                        "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                        (
                            row["id"],
                            "task.status_changed",
                            dumps_json({"status": "failed", "code": "RECOVERY_AMBIGUOUS_REMOTE_CALL"}),
                            now,
                        ),
                    )
                    continue
                next_attempt = int(row["attempt"]) + 1
                if max_attempts is not None and next_attempt >= max_attempts:
                    progress = loads_json(row["progress_json"], {})
                    progress["phase"] = TaskStatus.failed.value
                    error = {
                        "code": "TASK_RETRY_LIMIT_EXCEEDED",
                        "message": (
                            f"La tarea fue interrumpida {next_attempt} veces y alcanzó el límite "
                            f"de {max_attempts} intentos"
                        ),
                        "retryable": False,
                    }
                    connection.execute(
                        """
                        UPDATE tasks
                        SET status = 'failed',
                            queue_position = NULL,
                            attempt = ?,
                            progress_json = ?,
                            error_json = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (next_attempt, dumps_json(progress), dumps_json(error), now, row["id"]),
                    )
                    connection.execute(
                        "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                        (
                            row["id"],
                            "task.status_changed",
                            dumps_json({"status": "failed", "code": "TASK_RETRY_LIMIT_EXCEEDED"}),
                            now,
                        ),
                    )
                    continue
                position += 1
                connection.execute(
                    """
                    UPDATE tasks
                    SET status = 'queued',
                        queue_position = COALESCE(queue_position, ?),
                        attempt = attempt + 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (position, now, row["id"]),
                )
                connection.execute(
                    "INSERT INTO events (task_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                    (row["id"], "task.recovered", dumps_json({"status": "queued"}), now),
                )
                recovered += 1
        return recovered

    def get_group_state(self, group: str, *, client_id: str | None = None,
                        all_owners: bool = True) -> TaskGroupStateResponse:
        """Recuento por estado de una tirada. KeyError si el grupo no existe.

        Un grupo sin tareas es indistinguible de uno mal escrito, y devolver
        ceros haría que un cliente diera por terminada una tirada que en
        realidad nunca llegó a encolarse."""
        row = self.db.query_one(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                   SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled,
                   SUM(CASE WHEN status IN ('queued', 'waiting_for_memory',
                                            'waiting_for_dependencies', 'waiting_for_tools')
                       THEN 1 ELSE 0 END) AS pending,
                   MIN(created_at) AS created_at,
                   MAX(updated_at) AS updated_at
            FROM tasks WHERE task_group = ? AND (? OR client_id IS ?)
            """,
            (group, int(all_owners), client_id),
        )
        if row is None or not int(row["total"] or 0):
            raise KeyError(group)
        total = int(row["total"])
        completed = int(row["completed"] or 0)
        failed = int(row["failed"] or 0)
        cancelled = int(row["cancelled"] or 0)
        pending = int(row["pending"] or 0)
        return TaskGroupStateResponse(
            group=group,
            total=total,
            pending=pending,
            # Lo que no está en cola ni ha terminado está corriendo. Se deriva
            # en vez de enumerar los estados activos para que un estado nuevo no
            # desaparezca del recuento por olvidar añadirlo aquí.
            active=total - pending - completed - failed - cancelled,
            completed=completed,
            failed=failed,
            cancelled=cancelled,
            finished=(completed + failed + cancelled) == total,
            created_at=_parse_dt(row["created_at"]) if row["created_at"] else None,
            updated_at=_parse_dt(row["updated_at"]) if row["updated_at"] else None,
        )

    # Tipo MIME por extensión de los artefactos que el broker escribe. Sin
    # esto, una imagen se descargaría como `application/octet-stream` y el
    # navegador la ofrecería como fichero en vez de enseñarla, que es justo lo
    # que hacía falta arreglar.
    _ARTIFACT_MEDIA_TYPES = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
        ".tiff": "image/tiff", ".md": "text/markdown; charset=utf-8",
        ".txt": "text/plain; charset=utf-8", ".json": "application/json",
    }

    def list_task_artifacts(self, task_id: str) -> TaskArtifactsResponse:
        """Los ficheros que produjo la tarea, con su URL de descarga."""
        exists = self.db.query_one("SELECT 1 FROM tasks WHERE id = ?", (task_id,))
        if exists is None:
            raise KeyError(task_id)
        rows = self.db.query_all(
            "SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at ASC, id ASC",
            (task_id,),
        )
        return TaskArtifactsResponse(
            task_id=task_id,
            items=[self._row_to_artifact(task_id, row) for row in rows],
        )

    def artifact_path(self, task_id: str, artifact_id: str) -> tuple[Path, str, str]:
        """Ruta en disco, nombre y tipo MIME de un artefacto concreto.

        La fila manda sobre cualquier ruta que venga de fuera: el cliente pide
        un identificador y el broker resuelve el fichero, así que no hay ningún
        camino por el que un `..` en la petición alcance el disco.
        """
        row = self.db.query_one(
            "SELECT * FROM artifacts WHERE id = ? AND task_id = ?", (artifact_id, task_id),
        )
        if row is None:
            raise KeyError(artifact_id)
        path = Path(row["path"])
        return path, path.name, self._media_type(path)

    @classmethod
    def _media_type(cls, path: Path) -> str:
        return cls._ARTIFACT_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")

    @classmethod
    def _row_to_artifact(cls, task_id: str, row: Any) -> TaskArtifactItem:
        path = Path(row["path"])
        return TaskArtifactItem(
            artifact_id=row["id"],
            artifact_type=row["artifact_type"],
            filename=path.name,
            media_type=cls._media_type(path),
            size_bytes=int(row["size_bytes"] or 0),
            sha256=row["sha256"],
            created_at=datetime.fromisoformat(row["created_at"]),
            download_url=f"/api/v1/tasks/{task_id}/artifacts/{row['id']}",
            available=path.exists(),
            final=row["artifact_type"] in FINAL_ARTIFACT_TYPES,
        )

    def list_task_invocations(self, task_id: str) -> TaskInvocationsResponse:
        """Telemetría por invocación de una tarea, bajo el contrato v1.

        No recoge nada nuevo: es lo que `model_invocations` ya guardaba, que
        hasta ahora solo se podía ver por la superficie de dashboard —otra
        autenticación, otro ciclo de vida— o parseando `result`, que es un
        diccionario sin contrato."""
        exists = self.db.query_one("SELECT 1 FROM tasks WHERE id = ?", (task_id,))
        if exists is None:
            raise KeyError(task_id)
        rows = self.db.query_all(
            "SELECT * FROM model_invocations WHERE task_id = ? ORDER BY created_at ASC, id ASC",
            (task_id,),
        )
        return TaskInvocationsResponse(
            task_id=task_id,
            items=[self._row_to_invocation(row) for row in rows],
        )

    @staticmethod
    def _row_to_invocation(row: Any) -> TaskInvocationItem:
        keys = row.keys()
        generation = loads_json(row["generation_json"], None) if "generation_json" in keys else None
        output = loads_json(row["output_json"], None) if "output_json" in keys else None
        fingerprint = loads_json(row["fingerprint_json"], None) if "fingerprint_json" in keys else None
        compression = (
            loads_json(row["prompt_compression_json"], None)
            if "prompt_compression_json" in keys else None
        )
        stored_role = str(row["role"] or "")
        return TaskInvocationItem(
            invocation_id=row["id"],
            role=invocation_role(stored_role),
            model=ModelReference(
                provider=row["provider"],
                deployment=row["deployment"],
                model=row["model"],
                # El rol crudo, sin sanear: ModelReference.role no está
                # enumerado y aquí sí conviene ver lo que hay en la fila.
                role=stored_role or None,
            ),
            status=invocation_status(str(row["status"] or "")),
            # Se decide sobre el rol CRUDO, no sobre el saneado: si la fila la
            # escribió una versión con más vocabulario, lo que decide es su
            # nombre real y no el "unknown" con que se reporta.
            contractual=invocation_is_contractual(stored_role),
            error_code=row["error_code"] if "error_code" in keys else None,
            tokens_input=int(row["tokens_input"] or 0),
            tokens_output=int(row["tokens_output"] or 0),
            cost_usd=float(row["cost_usd"] or 0),
            latency_ms=float(row["latency_ms"]) if row["latency_ms"] is not None else None,
            started_at=_parse_dt(row["started_at"]) if row["started_at"] else None,
            completed_at=_parse_dt(row["completed_at"]) if row["completed_at"] else None,
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]),
            generation=EffectiveGeneration.model_validate(generation) if generation else None,
            execution_fingerprint=(
                ExecutionFingerprint.model_validate(fingerprint) if fingerprint else None
            ),
            excluded_from_model_learning=bool(
                row["excluded_from_learning"] if "excluded_from_learning" in keys else 0
            ),
            content_source=(output or {}).get("content_source") if isinstance(output, dict) else None,
            prompt_compression=(
                PromptCompressionEcho.model_validate(compression) if compression else None
            ),
        )

    @staticmethod
    def _execution_summary(
        request: TaskCreateRequest | None, result: dict[str, Any] | None,
    ) -> TaskExecutionSummary | None:
        """Quién sirvió la tarea, leído del resultado ya persistido.

        Se deriva y no se guarda aparte a propósito: duplicar el dato abre la
        puerta a que las dos copias digan cosas distintas."""
        if request is None:
            return None
        served = _model_reference_or_none((result or {}).get("model_used"))
        models = [
            reference
            for reference in (
                _model_reference_or_none(item) for item in (result or {}).get("models_used") or []
            )
            if reference is not None
        ]
        fallback = (result or {}).get("fallback_used")
        summary = TaskExecutionSummary(
            requested_model=request.model_requirements.target_model,
            served_by=served,
            models_used=models,
            fallback_used=fallback if isinstance(fallback, bool) else None,
        )
        # Sin nada que declarar (tarea aún en cola) el bloque se omite entero:
        # un resumen con todos los campos a null no informa de nada.
        if summary.served_by is None and not summary.models_used and summary.fallback_used is None:
            return None if summary.requested_model is None else summary
        return summary

    def _row_to_task_state(self, row: Any) -> TaskStateResponse:
        kind = TaskKind(row["kind"] if "kind" in row.keys() else TaskKind.inference.value)
        # El request_json del carril de ingesta es un descriptor de conversión,
        # no un TaskCreateRequest: validarlo como tal reventaría. Es la razón
        # de que haya que mirar el kind ANTES de interpretar la petición.
        request = (
            TaskCreateRequest.model_validate(loads_json(row["request_json"]))
            if kind in REQUEST_CARRYING_KINDS
            else None
        )
        return TaskStateResponse(
            task_id=row["id"],
            kind=kind,
            status=TaskStatus(row["status"]),
            request_id=row["request_id"],
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]),
            execution_strategy=request.execution.strategy if request else None,
            execution_preset=request.execution.preset if request else None,
            selection_mode=request.execution.selection.mode if request else None,
            progress=loads_json(row["progress_json"], {}),
            result=loads_json(row["result_json"], None),
            error=loads_json(row["error_json"], None),
            execution_summary=self._execution_summary(request, loads_json(row["result_json"], None)),
        )

    def _row_to_queue_item(self, row: Any) -> QueueItem:
        keys = row.keys()
        memory_wait = None
        if row["status"] == TaskStatus.waiting_for_memory.value and "memory_block_json" in keys:
            memory_wait = queue_memory_wait(loads_json(row["memory_block_json"], None))
        return QueueItem(
            memory_wait=memory_wait,
            task_id=row["id"],
            kind=TaskKind(row["kind"] if "kind" in row.keys() else TaskKind.inference.value),
            status=TaskStatus(row["status"]),
            request_id=row["request_id"],
            priority=row["priority"],
            queue_position=row["queue_position"],
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]),
        )


