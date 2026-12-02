"""P108: tests de la extensión capability-tasks (contrato 10 del paquete
LARM). Cada capacidad anunciada tiene caso positivo y negativo con fixtures;
los oráculos del prompt: capacidad desconocida, schema inválido, cuota de
medios agotada, seed no soportada, timeout, prohibición de nube por
privacidad y exactamente un entregable final; replay 200/conflicto 409.
Los contratos actuales de /tasks y System1 quedan intactos."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.capability_tasks import (
    CapabilityTaskCreate,
    CapabilityTaskStore,
    ExecutionOutcome,
    capability_contracts_map,
    capability_tasks_router,
)
from app.db import Database


@pytest.fixture()
def store(tmp_path) -> CapabilityTaskStore:
    database = Database(tmp_path / "cap.sqlite")
    return CapabilityTaskStore(database)


@pytest.fixture()
def fake_executor():
    def execute(capability: str, task_input: dict, seed: int | None, timeout: float) -> ExecutionOutcome:
        if capability == "text.generate":
            text = f"respuesta determinista seed={seed}"
            return ExecutionOutcome(
                output={"text": text, "finish_reason": "stop"},
                final_artifact_bytes=text.encode("utf-8"),
            )
        if capability == "embedding.create":
            return ExecutionOutcome(
                output={"dtype": "f32", "shape": [4]},
                final_artifact_bytes=b"\x00" * 16,
            )
        if capability == "decision.evaluate":
            return ExecutionOutcome(
                output={"decision": "alt-b", "probabilities": {"alt-a": 0.4, "alt-b": 0.6}},
                final_artifact_bytes=b'{"decision":"alt-b"}',
            )
        raise AssertionError(f"capability no ejecutable en el fixture: {capability}")

    return execute


@pytest.fixture()
def client(store, fake_executor) -> TestClient:
    app = FastAPI()
    app.include_router(capability_tasks_router(store, fake_executor))
    return TestClient(app)


def task_body(capability: str = "text.generate", **overrides) -> dict:
    default_inputs = {
        "text.generate": {"messages": [{"role": "user", "text": "Resume esto."}]},
        "embedding.create": {"inputs": ["uno"]},
        "decision.evaluate": {"alternatives": ["alt-a", "alt-b"]},
    }
    body: dict = {
        "capability": capability,
        "input": default_inputs.get(capability, {"prompt": "Resume esto."}),
        "idempotency_key": "key-1",
        "seed": 42 if capability == "text.generate" else None,
        "target": "local",
        "media": [],
    }
    body.update(overrides)
    return body


def test_registro_18_capacidades_con_version_y_hashes():
    registry = capability_contracts_map()
    assert len(registry) == 18
    assert registry["text.generate"]["streaming"] is True
    assert registry["embedding.create"]["streaming"] is False
    for capability_id, entry in registry.items():
        assert entry["version"] == "1.0"
        assert len(entry["schema_hash"]) == 64
        assert "larm.schema.json" in entry["input_schema"]


def test_positivo_text_generate_con_exactly_un_entregable(client, store):
    accepted = client.post("/api/v1/capability-tasks", json=task_body())
    assert accepted.status_code == 202, accepted.text
    task_id = accepted.json()["capability_task_id"]
    assert accepted.json()["status_url"] == f"/api/v1/capability-tasks/{task_id}"
    executed = client.post(f"/api/v1/capability-tasks/{task_id}/execute")
    assert executed.status_code == 200
    read = client.get(f"/api/v1/capability-tasks/{task_id}")
    assert read.status_code == 200
    body = read.json()
    assert body["status"] == "COMPLETED"
    # Oráculo: exactamente un entregable final con SHA.
    assert len(body["artifacts"]) == 1
    assert len(body["artifacts"][0]["sha256"]) == 64
    record = store.get(task_id)
    assert record.artifact_sha256 == body["artifacts"][0]["sha256"]


def test_positivo_embedding_create(client):
    accepted = client.post("/api/v1/capability-tasks", json=task_body("embedding.create"))
    assert accepted.status_code == 202
    task_id = accepted.json()["capability_task_id"]
    executed = client.post(f"/api/v1/capability-tasks/{task_id}/execute")
    assert executed.status_code == 200
    body = client.get(f"/api/v1/capability-tasks/{task_id}").json()
    assert body["status"] == "COMPLETED"
    assert body["output"]["dtype"] == "f32"


def test_positivo_decision_evaluate(client):
    accepted = client.post("/api/v1/capability-tasks", json=task_body("decision.evaluate"))
    assert accepted.status_code == 202
    task_id = accepted.json()["capability_task_id"]
    client.post(f"/api/v1/capability-tasks/{task_id}/execute")
    body = client.get(f"/api/v1/capability-tasks/{task_id}").json()
    assert body["status"] == "COMPLETED"
    assert body["output"]["decision"] == "alt-b"


def test_negativo_capacidad_desconocida(client):
    # Capacidad FUERA del registro de 18: sin descriptor -> no se ejecuta ni
    # se inventa (politica REQUIRE_SCHEMA_AND_QUALIFICATION).
    response = client.post("/api/v1/capability-tasks", json=task_body("capability.inexistente"))
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "UNSUPPORTED_CAPABILITY"
    # Capacidades DEL registro pero sin provider ejecutable no aceptan jobs
    # ("no anunciar unsupported").
    for not_executable in ("video.generate", "vision.ocr", "audio.transcribe"):
        response = client.post("/api/v1/capability-tasks", json=task_body(not_executable))
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "CAPABILITY_UNAVAILABLE"


def test_negativo_schema_invalido(client):
    # Sobre estricto: tipo incorrecto del input -> 422 de validacion estricta.
    response = client.post("/api/v1/capability-tasks", json=task_body(input="no soy un objeto"))
    assert response.status_code == 422
    # Campo desconocido en el sobre -> 422 estricta (no se convierte unknown
    # en dato verificado).
    response = client.post("/api/v1/capability-tasks", json=task_body(inference_kind="image"))
    assert response.status_code == 422
    # Input con forma de objeto pero SIN las claves minimas del schema del
    # descriptor -> CAPABILITY_SCHEMA_INVALID.
    response = client.post(
        "/api/v1/capability-tasks",
        json=task_body(input={"prompt_inventado": "x"}),
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "CAPABILITY_SCHEMA_INVALID"


def test_negativo_cuota_de_medios_agotada(client):
    media = [
        {"artifact_id": f"art-{index}", "sha256": "b" * 64, "size_bytes": 200 * 1024 * 1024}
        for index in range(2)
    ]
    response = client.post("/api/v1/capability-tasks", json=task_body(media=media))
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "CAPABILITY_QUOTA_EXHAUSTED"


def test_negativo_seed_no_soportada(client):
    response = client.post(
        "/api/v1/capability-tasks", json=task_body("embedding.create", seed=42)
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "CAPABILITY_SEED_UNSUPPORTED"


def test_negativo_prohibicion_de_nube_por_privacidad(client):
    response = client.post("/api/v1/capability-tasks", json=task_body(target="cloud"))
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "CLOUD_NOT_ALLOWED"


def test_negativo_timeout(client, store, fake_executor):
    def slow_executor(capability: str, task_input: dict, seed: int | None, timeout: float) -> ExecutionOutcome:
        raise TimeoutError("el job superó su plazo")

    slow_app = FastAPI()
    slow_app.include_router(capability_tasks_router(store, slow_executor))
    slow_client = TestClient(slow_app)
    accepted = slow_client.post("/api/v1/capability-tasks", json=task_body())
    task_id = accepted.json()["capability_task_id"]
    executed = slow_client.post(f"/api/v1/capability-tasks/{task_id}/execute")
    assert executed.status_code == 200
    body = slow_client.get(f"/api/v1/capability-tasks/{task_id}").json()
    assert body["status"] == "FAILED"
    assert body["error"]["code"] == "CAPABILITY_TASK_TIMEOUT"


def test_replay_200_y_conflicto_409_mismo_cuerpo_distinto(client, store):
    first = client.post("/api/v1/capability-tasks", json=task_body())
    assert first.status_code == 202
    # Mismo cuerpo bajo la misma clave: replay 200 (no 202) y la MISMA tarea.
    replay = client.post("/api/v1/capability-tasks", json=task_body())
    assert replay.status_code == 200
    assert replay.json()["replay"] is True
    assert replay.json()["capability_task_id"] == first.json()["capability_task_id"]
    # Mismo cuerpo + misma clave en la BD: replay incluso tras terminal.
    task_id = first.json()["capability_task_id"]
    client.post(f"/api/v1/capability-tasks/{task_id}/execute")
    replay_terminal = client.post("/api/v1/capability-tasks", json=task_body())
    assert replay_terminal.status_code == 200
    # Cuerpo distinto bajo la misma clave: conflicto 409 (mismo conflicto de
    # idempotencia que /tasks).
    different = client.post(
        "/api/v1/capability-tasks", json=task_body(input={"prompt": "OTRO prompt"})
    )
    assert different.status_code == 409
    assert different.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_cancelacion_y_terminal_no_cancellable(client, store):
    accepted = client.post("/api/v1/capability-tasks", json=task_body())
    task_id = accepted.json()["capability_task_id"]
    cancelled = client.delete(f"/api/v1/capability-tasks/{task_id}")
    assert cancelled.status_code == 202
    assert cancelled.json()["status"] == "CANCELLED"
    # El terminal no se cancela de nuevo (estado inválido).
    again = client.delete(f"/api/v1/capability-tasks/{task_id}")
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "TASK_NOT_CANCELLABLE"
    # La tarea terminal tampoco se ejecuta (transición inválida).
    executed = client.post(f"/api/v1/capability-tasks/{task_id}/execute")
    assert executed.status_code == 409
    assert executed.json()["detail"]["code"] == "INVALID_STATE_TRANSITION"


def test_tarea_desconocida_404(client):
    assert client.get("/api/v1/capability-tasks/no-existe").status_code == 404
    assert client.delete("/api/v1/capability-tasks/no-existe").status_code == 404
    assert client.post("/api/v1/capability-tasks/no-existe/execute").status_code == 404


def test_provider_fallido_marca_failed_con_causa(client, store):
    def broken_executor(capability: str, task_input: dict, seed: int | None, timeout: float) -> ExecutionOutcome:
        raise RuntimeError("ollama no responde")

    broken_app = FastAPI()
    broken_app.include_router(capability_tasks_router(store, broken_executor))
    broken_client = TestClient(broken_app)
    accepted = broken_client.post("/api/v1/capability-tasks", json=task_body())
    task_id = accepted.json()["capability_task_id"]
    executed = broken_client.post(f"/api/v1/capability-tasks/{task_id}/execute")
    assert executed.status_code == 200
    body = broken_client.get(f"/api/v1/capability-tasks/{task_id}").json()
    assert body["status"] == "FAILED"
    assert body["error"]["code"] == "PROVIDER_FAILED"
    assert "ollama" in body["error"]["message"]


def test_modelo_estricto_rechaza_campos_desconocidos_en_create():
    with pytest.raises(Exception):
        CapabilityTaskCreate.model_validate(task_body(campo_inventado="x"))
