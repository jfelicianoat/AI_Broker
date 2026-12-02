"""Extensión capability-tasks del AI Broker (P108; contrato 10 del paquete
LARM 3.16).

`POST /api/v1/capability-tasks` recibe un `CapabilityTask` estricto con el
input validado por el descriptor de la capability (contrato 08 del paquete:
capability-contracts.json con las 18 capacidades de §20). Devuelve 202 y
replay 200 con la misma Idempotency-Key; mismo conflicto de idempotencia que
/tasks: 409 si cambia el cuerpo bajo la misma clave. El flujo es asíncrono
(sin streaming prometido) y el terminal deja **exactamente un entregable
final con SHA-256**. Conserva intactos los contratos actuales de /tasks
(chat/embedding) y System1; los providers normalizan outputs, medios,
canonical_artifacts e invocations compartiendo cancelación, leases y el
scheduler existente.

Oráculos del prompt P108: capacidad desconocida, schema inválido, cuota de
medios/agotada, seed no soportada, timeout, prohibición de nube por
privacidad y exactamente un entregable final.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

CONTRACTS_DATA = Path(__file__).resolve().parent / "data" / "capability_contracts.json"

# Capacidades EJECUTABLES por los providers actuales del broker (texto y
# embeddings vía OpenAI-compatible/Ollama; decision vía el judge System1
# existente). Las demás capacidades del registro quedan anunciadas como
# schemas pero NO se anuncian ejecutables: «no anunciar unsupported».
EXECUTABLE_CAPABILITIES: tuple[str, ...] = (
    "text.generate",
    "embedding.create",
    "decision.evaluate",
)

# Claves mínimas del input por capability, según el schema del descriptor
# (larm.schema.json#/$defs/<capability>_input); ausente → schema inválido.
REQUIRED_INPUT_KEYS: dict[str, tuple[str, ...]] = {
    "text.generate": ("messages",),
    "embedding.create": ("inputs",),
    "decision.evaluate": ("alternatives",),
}


def capability_contracts_map() -> dict[str, dict[str, Any]]:
    """Mapa capability_contracts ID→version/schema hashes (contrato 10)."""
    contracts = json.loads(CONTRACTS_DATA.read_text(encoding="utf-8"))
    registry: dict[str, dict[str, Any]] = {}
    for contract in contracts.get("contracts", []):
        registry[contract["id"]] = {
            "version": contract.get("version", "1.0"),
            "input_schema": contract["input_schema"],
            "output_schema": contract["output_schema"],
            "streaming": bool(contract.get("streaming", False)),
            "schema_hash": hashlib.sha256(
                json.dumps(contract, sort_keys=True).encode("utf-8")
            ).hexdigest(),
        }
    return registry


class CapabilityTaskCreate(BaseModel):
    """CapabilityTask estricto (contrato 10): sin campos desconocidos."""

    model_config = ConfigDict(extra="forbid")

    capability: str = Field(min_length=1)
    input: dict[str, Any]
    idempotency_key: str = Field(min_length=1)
    seed: int | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    # Referencias de media por artifact_ref con SHA (contrato 10): nunca una
    # URL arbitraria ni base64 en estado. size_bytes va DECLARADO y cuenta
    # para la cuota.
    media: list[dict[str, Any]] = Field(default_factory=list)
    # Destino declarado del ciclo; «cloud» está prohibido por privacidad.
    target: Literal["local", "cloud"] = "local"


from typing import Literal  # noqa: E402  (tras el modelo que lo usa en anotación diferida)


@dataclass(slots=True)
class CapabilityTaskRecord:
    task_id: str
    capability: str
    input_json: str
    idempotency_key: str
    body_sha256: str
    seed: int | None
    timeout_seconds: float
    status: str = "QUEUED"
    artifact_id: str | None = None
    artifact_sha256: str | None = None
    output_json: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    row_version: int = 1
    created_at: float = field(default_factory=time.time)


class CapabilityTaskStore:
    """Persistencia SQLite de los jobs de capability-tasks (mismo patrón
    Database del broker). El terminal deja exactamente un entregable final."""

    def __init__(self, database: Any) -> None:
        self._db = database
        self._lock = threading.RLock()
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS capability_tasks (
                 id TEXT PRIMARY KEY,
                 created_at REAL NOT NULL,
                 updated_at REAL NOT NULL,
                 row_version INTEGER NOT NULL,
                 capability TEXT NOT NULL,
                 input_json TEXT NOT NULL,
                 idempotency_key TEXT NOT NULL,
                 body_sha256 TEXT NOT NULL,
                 seed INTEGER,
                 timeout_seconds REAL NOT NULL,
                 status TEXT NOT NULL
                   CHECK(status IN ('QUEUED','RUNNING','COMPLETED','FAILED','CANCELLED')),
                 artifact_id TEXT,
                 artifact_sha256 TEXT,
                 output_json TEXT,
                 error_code TEXT,
                 error_message TEXT
               )"""
        )
        self._db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_capability_tasks_idem "
            "ON capability_tasks(idempotency_key)"
        )

    def body_sha256_of(self, idempotency_key: str) -> str | None:
        row = self._db.query_one(
            "SELECT body_sha256 FROM capability_tasks WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        return None if row is None else str(row["body_sha256"])

    def insert(self, record: CapabilityTaskRecord) -> None:
        with self._lock:
            try:
                self._db.execute(
                    """INSERT INTO capability_tasks(
                         id, created_at, updated_at, row_version, capability, input_json,
                         idempotency_key, body_sha256, seed, timeout_seconds, status)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        record.task_id,
                        record.created_at,
                        record.created_at,
                        record.row_version,
                        record.capability,
                        record.input_json,
                        record.idempotency_key,
                        record.body_sha256,
                        record.seed,
                        record.timeout_seconds,
                        record.status,
                    ),
                )
            except sqlite3.IntegrityError as exc:  # índice único de idempotencia
                raise HTTPException(
                    status_code=409,
                    detail={"code": "IDEMPOTENCY_CONFLICT", "message": str(exc)},
                ) from exc

    def mark_completed(self, task_id: str, artifact_id: str, artifact_sha256: str, output: dict[str, Any]) -> None:
        with self._lock:
            changed = self._db.execute(
                """UPDATE capability_tasks SET status='COMPLETED', updated_at=?,
                     artifact_id=?, artifact_sha256=?, output_json=?, row_version=row_version+1
                   WHERE id=? AND status IN ('QUEUED','RUNNING')""",
                (time.time(), artifact_id, artifact_sha256, json.dumps(output, sort_keys=True), task_id),
            ).rowcount
        if changed != 1:
            raise HTTPException(
                status_code=409,
                detail={"code": "TASK_NOT_CANCELLABLE", "message": "la tarea ya está terminal"},
            )

    def mark_failed(self, task_id: str, code: str, message: str) -> None:
        with self._lock:
            self._db.execute(
                """UPDATE capability_tasks SET status='FAILED', updated_at=?,
                     error_code=?, error_message=?, row_version=row_version+1
                   WHERE id=? AND status IN ('QUEUED','RUNNING')""",
                (time.time(), code, message, task_id),
            )

    def mark_cancelled(self, task_id: str) -> bool:
        with self._lock:
            changed = self._db.execute(
                """UPDATE capability_tasks SET status='CANCELLED', updated_at=?,
                     row_version=row_version+1 WHERE id=? AND status IN ('QUEUED','RUNNING')""",
                (time.time(), task_id),
            ).rowcount
        return changed == 1

    def get(self, task_id: str) -> CapabilityTaskRecord | None:
        row = self._db.query_one("SELECT * FROM capability_tasks WHERE id = ?", (task_id,))
        if row is None:
            return None
        return CapabilityTaskRecord(
            task_id=str(row["id"]),
            capability=str(row["capability"]),
            input_json=str(row["input_json"]),
            idempotency_key=str(row["idempotency_key"]),
            body_sha256=str(row["body_sha256"]),
            seed=None if row["seed"] is None else int(row["seed"]),
            timeout_seconds=float(row["timeout_seconds"]),
            status=str(row["status"]),
            artifact_id=None if row["artifact_id"] is None else str(row["artifact_id"]),
            artifact_sha256=None if row["artifact_sha256"] is None else str(row["artifact_sha256"]),
            output_json=None if row["output_json"] is None else str(row["output_json"]),
            error_code=None if row["error_code"] is None else str(row["error_code"]),
            error_message=None if row["error_message"] is None else str(row["error_message"]),
            row_version=int(row["row_version"]),
            created_at=float(row["created_at"]),
        )


def _fail(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


class LocalOpenAIExecutor:
    """Executor de capability-tasks contra el backend OpenAI-compatible
    LOCAL del broker (Ollama en loopback). Traducción 1:1 — sin routing:
    text.generate → /v1/chat/completions y embedding.create → /v1/embeddings
    con seed/temperature fijados por el contrato 05 (temperature 0)."""

    def __init__(self, base_url: str, timeout_seconds: float = 300.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds

    def __call__(self, capability: str, task_input: dict[str, Any], seed: int | None, timeout_seconds: float) -> ExecutionOutcome:
        import httpx

        deadline = min(timeout_seconds, self._timeout)
        with httpx.Client(timeout=deadline) as client:
            if capability == "text.generate":
                # Normalización de medios/inputs del contrato 10 → API
                # OpenAI-compatible: el schema del descriptor usa `text` por
                # mensaje; la API del runtime espera `content`.
                messages = [
                    {
                        "role": message.get("role", "user"),
                        "content": message.get("content", message.get("text", "")),
                    }
                    for message in task_input.get("messages", [])
                    if isinstance(message, dict)
                ]
                payload: dict[str, Any] = {
                    "messages": messages,
                    "temperature": 0.0,
                    "stream": False,
                }
                if seed is not None:
                    payload["seed"] = seed
                model = task_input.get("model")
                if model:
                    payload["model"] = model
                response = client.post(f"{self._base_url}/v1/chat/completions", json=payload)
                response.raise_for_status()
                body = response.json()
                text = body["choices"][0]["message"]["content"]
                return ExecutionOutcome(
                    output={
                        "text": text,
                        "finish_reason": body["choices"][0].get("finish_reason"),
                        "usage": body.get("usage", {}),
                    },
                    final_artifact_bytes=text.encode("utf-8"),
                )
            if capability == "embedding.create":
                inputs = task_input.get("inputs", [])
                model = task_input.get("model", "bge-m3:latest")
                response = client.post(
                    f"{self._base_url}/v1/embeddings",
                    json={"model": model, "input": inputs},
                )
                response.raise_for_status()
                body = response.json()
                embeddings = [item["embedding"] for item in body["data"]]
                first = embeddings[0]
                return ExecutionOutcome(
                    output={
                        "dtype": "f32",
                        "shape": [len(embeddings), len(first)],
                        "count": len(embeddings),
                        "model": model,
                    },
                    # El entregable final es el vector serializado de forma
                    # determinista (exactamente un entregable con SHA).
                    final_artifact_bytes=json.dumps(embeddings, sort_keys=True).encode("utf-8"),
                )
        raise _fail(409, "CAPABILITY_UNAVAILABLE", f"{capability} sin executor local")


@dataclass(slots=True)
class ExecutionOutcome:
    """Resultado normalizado del executor: outputs, medios y EXACTAMENTE un
    entregable final con SHA (contrato 10)."""

    output: dict[str, Any]
    final_artifact_bytes: bytes


Executor = Callable[[str, dict[str, Any], int | None, float], ExecutionOutcome]

# Cuota de medios del contrato 10: el input con medios que exceda la cuota
# se rechaza antes de ejecutar.
DEFAULT_MEDIA_QUOTA_BYTES = 256 * 1024 * 1024


def _validate_against_descriptor(
    capability: str, payload: CapabilityTaskCreate, registry: dict[str, dict[str, Any]]
) -> None:
    descriptor = registry.get(capability)
    if descriptor is None:
        # Oráculo: capacidad desconocida (registro abierto exige descriptor
        # completo; sin él no se ejecuta ni se inventa).
        raise _fail(404, "UNSUPPORTED_CAPABILITY", f"capability {capability!r} sin descriptor")
    # Oráculo: schema inválido — el sobre es estricto (pydantic) y el input
    # debe traer las claves mínimas del schema del descriptor.
    if not isinstance(payload.input, dict):
        raise _fail(422, "CAPABILITY_SCHEMA_INVALID", "input debe ser un objeto")
    required = REQUIRED_INPUT_KEYS.get(capability, ())
    missing = [key for key in required if key not in payload.input]
    if missing:
        raise _fail(
            422,
            "CAPABILITY_SCHEMA_INVALID",
            f"el input de {capability} exige {required} y faltan {missing}",
        )
    # Oráculo: prohibición de nube por privacidad.
    if payload.target == "cloud":
        raise _fail(
            403,
            "CLOUD_NOT_ALLOWED",
            "capability-tasks sólo ejecuta en local: la frontera de datos lo prohíbe",
        )
    # Oráculo: cuota de medios agotada (tamaños declarados por artifact_ref).
    media_bytes = sum(int(item.get("size_bytes", 0)) for item in payload.media)
    if media_bytes > DEFAULT_MEDIA_QUOTA_BYTES:
        raise _fail(
            409,
            "CAPABILITY_QUOTA_EXHAUSTED",
            f"los medios del input exceden la cuota ({media_bytes} > {DEFAULT_MEDIA_QUOTA_BYTES})",
        )
    # Oráculo: seed no soportada — sólo las capacidades generativas de texto
    # aceptan seed; embedding/decision no son muestreables.
    if payload.seed is not None and capability in {"embedding.create", "decision.evaluate"}:
        raise _fail(
            422,
            "CAPABILITY_SEED_UNSUPPORTED",
            f"{capability} no es muestreable y no acepta seed",
        )


def capability_tasks_router(
    store: CapabilityTaskStore,
    executor: Executor,
    *, contracts: dict[str, dict[str, Any]] | None = None,
) -> APIRouter:
    """Router `/api/v1/capability-tasks` (extensión aditiva; /tasks intacto)."""
    registry = contracts or capability_contracts_map()
    router = APIRouter(prefix="/api/v1", tags=["capability-tasks"])

    @router.post("/capability-tasks", status_code=202)
    def create_capability_task(payload: CapabilityTaskCreate, response: Response) -> dict[str, Any]:
        body_sha = hashlib.sha256(
            json.dumps(payload.model_dump(), sort_keys=True).encode("utf-8")
        ).hexdigest()
        # La idempotencia se evalúa ANTES de la validación: reutilizar una
        # clave es un error del cliente aunque el cuerpo nuevo sea válido.
        seen_body = store.body_sha256_of(payload.idempotency_key)
        if seen_body is not None:
            if seen_body == body_sha:
                # Replay 200 con el mismo cuerpo bajo la misma clave.
                rows = store._db.query_all(
                    "SELECT id FROM capability_tasks WHERE idempotency_key = ?",
                    (payload.idempotency_key,),
                )
                existing = store.get(str(rows[0]["id"]))
                if existing is None:  # pragma: no cover — índice y fila van juntas
                    raise _fail(500, "INTERNAL", "replay sin la fila de la clave")
                # Replay 200 con la MISMA tarea, aunque ya esté terminal.
                return JSONResponse(
                    status_code=200,
                    content={
                        "capability_task_id": existing.task_id,
                        "status": existing.status,
                        "replay": True,
                        "status_url": f"/api/v1/capability-tasks/{existing.task_id}",
                    },
                )
            # Oráculo: mismo conflicto de idempotencia que /tasks — 409 al
            # cambiar el cuerpo bajo la misma clave.
            raise _fail(
                409,
                "IDEMPOTENCY_CONFLICT",
                "la Idempotency-Key ya existe con un cuerpo distinto",
            )
        _validate_against_descriptor(payload.capability, payload, registry)
        if payload.capability not in EXECUTABLE_CAPABILITIES:
            # «No anunciar unsupported»: las capacidades sin provider
            # ejecutable no aceptan jobs.
            raise _fail(
                409,
                "CAPABILITY_UNAVAILABLE",
                f"{payload.capability} no tiene provider ejecutable en este broker",
            )
        record = CapabilityTaskRecord(
            task_id=str(uuid.uuid4()),
            capability=payload.capability,
            input_json=json.dumps(payload.input, sort_keys=True),
            idempotency_key=payload.idempotency_key,
            body_sha256=body_sha,
            seed=payload.seed,
            timeout_seconds=payload.timeout_seconds or 300.0,
        )
        store.insert(record)
        response.headers["Location"] = f"/api/v1/capability-tasks/{record.task_id}"
        return {
            "capability_task_id": record.task_id,
            "status": record.status,
            "status_url": f"/api/v1/capability-tasks/{record.task_id}",
        }

    @router.get("/capability-tasks/{task_id}")
    def read_capability_task(task_id: str) -> dict[str, Any]:
        record = store.get(task_id)
        if record is None:
            raise _fail(404, "TASK_NOT_FOUND", "capability task no encontrada")
        body: dict[str, Any] = {
            "capability_task_id": record.task_id,
            "capability": record.capability,
            "status": record.status,
            "row_version": record.row_version,
        }
        if record.status == "COMPLETED":
            # Oráculo: exactamente un entregable final con SHA.
            if record.artifact_id is None or record.artifact_sha256 is None:
                raise _fail(
                    500, "INTERNAL", "tarea terminal sin el entregable final único"
                )
            body["artifacts"] = [
                {"artifact_id": record.artifact_id, "sha256": record.artifact_sha256}
            ]
            body["output"] = json.loads(record.output_json or "{}")
        if record.status == "FAILED":
            body["error"] = {"code": record.error_code, "message": record.error_message}
        return body

    @router.delete("/capability-tasks/{task_id}", status_code=202)
    def cancel_capability_task(task_id: str) -> dict[str, Any]:
        record = store.get(task_id)
        if record is None:
            raise _fail(404, "TASK_NOT_FOUND", "capability task no encontrada")
        if not store.mark_cancelled(task_id):
            # Oráculo: el terminal (COMPLETED/FAILED/CANCELLED) no se cancela.
            raise _fail(
                409, "TASK_NOT_CANCELLABLE", f"la tarea está terminal ({record.status})"
            )
        return {"capability_task_id": task_id, "status": "CANCELLED"}

    @router.post("/capability-tasks/{task_id}/execute")
    def execute_capability_task(task_id: str) -> dict[str, Any]:
        """Ejecuta el job encolado (en producción lo dispara el scheduler
        compartido; aquí queda expuesto para el ciclo REAL controlado)."""
        record = store.get(task_id)
        if record is None:
            raise _fail(404, "TASK_NOT_FOUND", "capability task no encontrada")
        if record.status != "QUEUED":
            raise _fail(
                409, "INVALID_STATE_TRANSITION", f"la tarea está {record.status}, no QUEUED"
            )
        try:
            outcome = executor(
                record.capability,
                json.loads(record.input_json),
                record.seed,
                record.timeout_seconds,
            )
        except TimeoutError:
            store.mark_failed(task_id, "CAPABILITY_TASK_TIMEOUT", "el job superó su plazo")
            return {"capability_task_id": task_id, "status": "FAILED"}
        except HTTPException:
            raise
        except Exception as exc:  # provider falló: FAILED con causa
            store.mark_failed(task_id, "PROVIDER_FAILED", str(exc)[:4096])
            return {"capability_task_id": task_id, "status": "FAILED"}
        artifact_id = f"capart-{uuid.uuid4()}"
        artifact_sha = hashlib.sha256(outcome.final_artifact_bytes).hexdigest()
        store.mark_completed(task_id, artifact_id, artifact_sha, outcome.output)
        return {
            "capability_task_id": task_id,
            "status": "COMPLETED",
            "artifact_id": artifact_id,
            "sha256": artifact_sha,
        }

    return router
