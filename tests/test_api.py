import asyncio
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app.dashboard_web as dashboard_web
import app.providers as providers_module
from app.config import (
    BrokerConfig,
    LoggingConfig,
    OllamaConfig,
    OpenAICompatibleModelConfig,
    OpenAICompatibleProviderConfig,
    PersistenceConfig,
    ProcessingConfig,
    ProvidersConfig,
    ResourceConfig,
    ServerConfig,
    load_config,
)
from app.dashboard_forms import _build_dashboard_config
from app.dashboard_web import load_dashboard_resources
from app.main import create_app
from app.maintenance import create_state_backup, restore_state_backup, verify_state_backup
from app.providers import BootstrapModelProvider, ModelOutput, ProviderError
from app.resource_scheduler import ResourceScheduler
from app.schemas import TaskStatus
from app.startup import timeout_coherence_warnings


class ConcurrencyProbeProvider(BootstrapModelProvider):
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0

    async def propose(self, request, model, ordinal):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.05)
            return await super().propose(request, model, ordinal)
        finally:
            self.active -= 1


class TimeoutProbeProvider(BootstrapModelProvider):
    def __init__(self) -> None:
        self.cancelled = False

    async def propose(self, request, model, ordinal):
        try:
            await asyncio.sleep(5)
            return await super().propose(request, model, ordinal)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class TimelineProbeProvider(BootstrapModelProvider):
    async def propose(self, request, model, ordinal):
        await asyncio.sleep(0.05)
        return ModelOutput(
            content=f"Propuesta {ordinal}",
            tokens_input=10,
            tokens_output=20,
            cost_usd=0.0,
            latency_ms=50.0,
        )

    async def synthesize(self, request, model, proposals):
        await asyncio.sleep(0.01)
        return ModelOutput(
            content="Sintesis final",
            tokens_input=15,
            tokens_output=25,
            cost_usd=0.0,
            latency_ms=10.0,
        )


class RetryableFirstProposerProvider(TimelineProbeProvider):
    async def propose(self, request, model, ordinal):
        if model.role == "generalist":
            raise ProviderError("MODEL_ERROR", "fallo retryable", retryable=True)
        return await super().propose(request, model, ordinal)


class FailingSynthesisProvider(TimelineProbeProvider):
    async def synthesize(self, request, model, proposals):
        raise ProviderError("MODEL_ERROR", "fallo controlado", retryable=True)


class PromptTooLargeProvider(BootstrapModelProvider):
    async def propose(self, request, model, ordinal):
        raise ProviderError(
            "CONTEXT_LIMIT_EXCEEDED",
            "El prompt ya supera la ventana del modelo",
            details={
                "reason": "prompt_context_exceeded",
                "prompt_tokens_estimate": 1200,
                "context_window": 1000,
                "max_output_tokens_requested": 4000,
                "max_output_tokens_allowed": 0,
            },
        )


class UnavailableResourceProvider(BootstrapModelProvider):
    async def resource_snapshot(self):
        raise ProviderError("PROVIDER_UNAVAILABLE", "offline", retryable=True)


def make_client(tmp_path: Path) -> TestClient:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    return TestClient(create_app(config))


def dashboard_csrf(client: TestClient, path: str = "/dashboard") -> str:
    response = client.get(path)
    assert response.status_code == 200
    token = client.cookies.get("ai_broker_dashboard_csrf")
    assert token
    return token


def test_create_and_read_task(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.post("/api/v1/tasks", json={"idempotency_key": "test:create", "content": {"prompt": "Hola"}})

        assert response.status_code == 202
        body = response.json()
        assert body["status"] == "queued"
        assert body["execution_strategy"] == "single"

        task_response = client.get(body["status_url"])
        assert task_response.status_code == 200
        task = task_response.json()
        assert task["task_id"] == body["task_id"]
        assert task["progress"]["phase"] == "queued"


def test_invalid_contract_has_structured_error(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.post("/api/v1/tasks", json={"idempotency_key": "test:invalid", "content": {"prompt": ""}})

        assert response.status_code == 422
        assert response.json()["code"] == "CONTRACT_VALIDATION_FAILED"


def test_cancel_is_idempotent(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post("/api/v1/tasks", json={"idempotency_key": "test:cancel", "content": {"prompt": "Hola"}}).json()

        first = client.delete(created["cancel_url"])
        second = client.delete(created["cancel_url"])

        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["status"] == "cancelled"
        assert second.json()["status"] == "cancelled"


def test_health_ready(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.get("/health/ready")

        assert response.status_code == 200
        assert response.json()["dependencies"]["sqlite"]["status"] == "healthy"


def test_models_endpoint_is_available(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.get("/api/v1/models")

        assert response.status_code == 200
        assert response.json()["models"][0]["deployment"] == "bootstrap"


def test_model_availability_endpoint_marks_dispatchable_models(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.get("/api/v1/models/availability")
        filtered = client.get("/api/v1/models/availability?only_dispatchable=true")

    assert response.status_code == 200
    payload = response.json()
    assert payload["counts"]["online"] == 1
    assert payload["counts"]["dispatchable"] == 1
    assert payload["items"][0]["availability"] == "online"
    assert payload["items"][0]["dispatchable"] is True
    assert payload["items"][0]["provider_status"] == "healthy"
    assert payload["items"][0]["model"] == "bootstrap-single"
    assert filtered.json()["items"][0]["model"] == "bootstrap-single"


def test_model_availability_endpoint_marks_incompatible_and_unknown_models(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-model-availability-custom.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="real"),
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="nvidia",
                    enabled=True,
                    base_url="https://integrate.api.nvidia.com/v1",
                    models=[
                        OpenAICompatibleModelConfig(
                            name="chat-ok",
                            context_window=128000,
                            compatibility="compatible",
                        ),
                        OpenAICompatibleModelConfig(
                            name="vision-only",
                            context_window=128000,
                            compatibility="incompatible",
                            compatibility_error="No compatible con chat completions",
                        ),
                        OpenAICompatibleModelConfig(
                            name="pending",
                            context_window=128000,
                            compatibility="unknown",
                        ),
                    ],
                )
            ]
        ),
    )
    with TestClient(create_app(config)) as client:
        response = client.get("/api/v1/models/availability?provider=nvidia")
        dispatchable = client.get("/api/v1/models/availability?provider=nvidia&only_dispatchable=true")

    assert response.status_code == 200
    by_model = {item["model"]: item for item in response.json()["items"]}
    assert by_model["chat-ok"]["availability"] == "online"
    assert by_model["chat-ok"]["dispatchable"] is True
    assert by_model["vision-only"]["availability"] == "incompatible"
    assert by_model["vision-only"]["dispatchable"] is False
    assert by_model["pending"]["availability"] == "unknown"
    assert by_model["pending"]["dispatchable"] is False
    assert [item["model"] for item in dispatchable.json()["items"]] == ["chat-ok"]


def test_model_availability_endpoint_marks_embedding_models_dispatchable(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-model-availability-embedding.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="real"),
        providers=ProvidersConfig(
            ollama=OllamaConfig(enabled=False),
            custom=[
                OpenAICompatibleProviderConfig(
                    id="nvidia",
                    enabled=True,
                    base_url="https://integrate.api.nvidia.com/v1",
                    models=[
                        OpenAICompatibleModelConfig(
                            name="nvidia/nv-embedqa-e5-v5",
                            context_window=8192,
                            capabilities=["embedding"],
                            compatibility="compatible",
                        )
                    ],
                )
            ],
        ),
    )
    with TestClient(create_app(config)) as client:
        response = client.get("/api/v1/models/availability?provider=nvidia&capability=embedding")

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["model"] == "nvidia/nv-embedqa-e5-v5"
    assert item["availability"] == "online"
    assert item["dispatchable"] is True


def test_model_context_endpoint_returns_llm_context_window(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.get(
            "/api/v1/models/context",
            params={
                "provider": "ollama",
                "deployment": "bootstrap",
                "model": "bootstrap-single",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["provider"] == "ollama"
    assert payload["deployment"] == "bootstrap"
    assert payload["model"] == "bootstrap-single"
    assert payload["context_window"] == 1_000_000
    assert payload["context_window_known"] is True
    assert "completion" in payload["capabilities"]
    assert payload["features"]["modalities"]["text_input"] == "supported"
    assert payload["features"]["modalities"]["embedding_output"] == "supported"
    assert payload["features"]["tools"]["web_search"] == "unknown"
    assert payload["features"]["tools"]["computer_use"] == "unknown"
    assert payload["features"]["understanding"]["coding"] == "unknown"
    assert payload["features"]["generation"]["structured_outputs"] == "unknown"
    assert payload["features"]["operations"]["fine_tuning"] == "unknown"
    assert payload["features"]["deployment"]["local_execution"] == "unsupported"
    assert payload["features"]["deployment"]["offline_capable"] == "unknown"
    assert payload["features"]["broker_support"]["mixture_proposer"] == "supported"
    assert payload["feature_notes"]


def test_model_context_endpoint_infers_multimodal_features(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-model-context-custom.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="real"),
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="nvidia",
                    enabled=True,
                    base_url="https://integrate.api.nvidia.com/v1",
                    models=[
                        OpenAICompatibleModelConfig(
                            name="microsoft/phi-4-multimodal-instruct",
                            context_window=262144,
                            compatibility="compatible",
                        )
                    ],
                )
            ]
        ),
    )
    with TestClient(create_app(config)) as client:
        response = client.get(
            "/api/v1/models/context",
            params={
                "provider": "nvidia",
                "deployment": "cloud",
                "model": "microsoft/phi-4-multimodal-instruct",
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["context_window"] == 262144
    assert payload["features"]["modalities"]["image_input"] == "supported"
    assert payload["features"]["modalities"]["multimodal_input"] == "supported"
    assert payload["features"]["understanding"]["ocr"] == "supported"
    assert payload["features"]["understanding"]["chart_understanding"] == "supported"
    assert payload["features"]["reasoning"]["mixture_compatible"] == "supported"
    assert payload["features"]["tools"]["deep_research"] == "unknown"
    assert payload["features"]["deployment"]["cloud_execution"] == "supported"
    assert any("image_input inferido" in item for item in payload["feature_notes"])


def test_model_context_endpoint_returns_404_for_unknown_model(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.get(
            "/api/v1/models/context",
            params={
                "provider": "ollama",
                "deployment": "bootstrap",
                "model": "missing",
            },
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "MODEL_NOT_FOUND"


def test_capabilities_publish_slow_and_runtime_limits(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-capabilities.db")),
        processing=ProcessingConfig(
            auto_dispatch=False,
            provider_mode="bootstrap",
            max_parallel_invocations=2,
        ),
    )
    with TestClient(create_app(config)) as client:
        response = client.get("/api/v1/capabilities")

    assert response.status_code == 200
    body = response.json()
    assert body["contract_version"] == "2.12"
    assert body["system1_judgments"] is False
    assert body["system1_semantic_routing"] is False
    assert body["system1_evaluation"] is False
    # 2.6: la frontera de datos se declara en un único campo y los carriles de
    # trabajo son consultables. Un cliente que lo vea puede omitir
    # cloud_allowed/allowed_providers y confiar en su clasificación.
    assert body["derived_data_boundary"] is True
    assert body["work_lanes"] == ["inference", "ingestion", "embedding", "cloud"]
    assert body["presets"]["mixture_of_agents"] == ["fast", "slow"]
    assert body["presets"]["agent"] == ["fast"]
    assert body["scheduling_by_preset"]["fast"] == ["sequential"]
    assert "parallel" in body["scheduling_by_preset"]["slow"]
    assert body["max_active_workflows"] == 1
    assert body["max_parallel_invocations"] == 2
    assert body["prompt_compression_override"] is True
    assert "web_search" in body["agent_skills"]
    assert "agent" in body["strategies"]
    assert body["proposer_skills"] is True
    assert body["client_tool_passthrough"] is True
    # El meta-router está desactivado por defecto: no se anuncia strategy auto.
    assert body["auto_strategy"] is False
    assert body["confidence_escalation"] is False
    assert body["adaptive_strategy_learning"] is False
    assert "auto" not in body["strategies"]


def test_dashboard_read_models_are_paged_filterable_and_source_backed(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        first = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "dashboard:first",
                "content": {
                    "prompt": "Primera tarea",
                    "metadata": {"origin": "prompt_tester"},
                },
            },
        ).json()
        client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "dashboard:second",
                "content": {
                    "prompt": "Segunda tarea",
                    "metadata": {"origin": "orchestrator"},
                },
            },
        )
        client.post("/api/v1/dispatcher/tick")

        summary = client.get("/api/v1/dashboard/summary?window_hours=24")
        page = client.get("/api/v1/dashboard/tasks?page=1&page_size=1")
        filtered = client.get("/api/v1/dashboard/tasks?origin=prompt_tester")
        detail = client.get(f"/api/v1/dashboard/tasks/{first['task_id']}")
        usage = client.get("/api/v1/usage")
        resources = client.get("/api/v1/dashboard/resources")

    assert summary.status_code == 200
    assert summary.json()["queued"] == 1
    assert summary.json()["completed"] == 1
    assert summary.json()["invocations"] == 1
    assert page.status_code == 200
    assert page.json()["total"] == 2
    assert page.json()["page_size"] == 1
    assert page.json()["total_pages"] == 2
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["origin"] == "prompt_tester"
    assert detail.status_code == 200
    assert detail.json()["request"]["content"]["prompt"] == "Primera tarea"
    assert len(detail.json()["invocations"]) == 1
    assert detail.json()["events"]
    assert usage.status_code == 200
    # El proveedor fake se nombra a sí mismo. Antes heredaba "ollama" del
    # default allowed_providers=["ollama"] del contrato, que ya no existe:
    # atribuirle a Ollama invocaciones que nunca hizo era una métrica falsa.
    assert usage.json()["providers"]["bootstrap"]["invocations"] == 1.0
    assert resources.status_code == 200
    assert resources.json()["provider"] == "bootstrap"
    assert resources.json()["used_vram_bytes"] == 0


def test_operational_dashboard_renders_and_queue_actions_work(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        first = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "ui:first", "content": {"prompt": "Primera"}},
        ).json()
        second = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "ui:second", "content": {"prompt": "Segunda"}},
        ).json()

        token = dashboard_csrf(client)
        page = client.get("/dashboard")
        tasks_page = client.get("/dashboard/tasks")
        fragment = client.get("/dashboard/fragments/queue")
        moved = client.post(
            f"/dashboard/actions/queue/{second['task_id']}/up",
            headers={"X-CSRF-Token": token},
        )
        reordered = client.get("/api/v1/queue").json()["pending"]
        cancelled = client.post(
            f"/dashboard/actions/tasks/{first['task_id']}/cancel",
            headers={"X-CSRF-Token": token},
        )
        css = client.get("/static/dashboard.css")
        script = client.get("/static/dashboard.js")

    assert page.status_code == 200
    assert "Panel operativo" in page.text
    assert "lanes-panel" in page.text
    assert "Coste real" in page.text
    assert "data-refresh-pauseable" in page.text
    assert tasks_page.status_code == 200
    assert "Cola de tareas" in tasks_page.text
    assert "Historial" in tasks_page.text
    assert fragment.status_code == 200
    assert first["task_id"] in fragment.text
    assert f"¿Cancelar la tarea {first['task_id']}?" in fragment.text
    assert moved.status_code == 204
    assert moved.headers["hx-trigger"] == "dashboard-refresh"
    assert reordered[0]["task_id"] == second["task_id"]
    assert cancelled.status_code == 204
    assert css.status_code == 200
    assert "--teal" in css.text
    assert script.status_code == 200
    assert "refreshDashboard" in script.text
    assert "refreshPaused" in script.text


def test_dashboard_bulk_cancel_selection_and_all_pending(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = [
            client.post(
                "/api/v1/tasks",
                json={"idempotency_key": f"ui:bulk:{index}", "content": {"prompt": f"Tarea {index}"}},
            ).json()["task_id"]
            for index in range(4)
        ]
        token = dashboard_csrf(client)
        headers = {"X-CSRF-Token": token}

        fragment = client.get("/dashboard/fragments/queue")
        selection = client.post(
            "/dashboard/actions/tasks/cancel",
            headers=headers,
            data={"task_ids": created[:2]},
        )
        # Repetir la misma selección no vuelve a contar: ya estaban canceladas.
        repeated = client.post(
            "/dashboard/actions/tasks/cancel",
            headers=headers,
            data={"task_ids": created[:2]},
        )
        empty = client.post("/dashboard/actions/tasks/cancel", headers=headers, data={})
        rest = client.post(
            "/dashboard/actions/tasks/cancel",
            headers=headers,
            data={"scope": "pending"},
        )
        # Cola ya vacía: no es un error del cliente, responde con cero.
        drained = client.post(
            "/dashboard/actions/tasks/cancel",
            headers=headers,
            data={"scope": "pending"},
        )
        queue = client.get("/api/v1/queue").json()
        states = [client.get(f"/api/v1/tasks/{task_id}").json()["status"] for task_id in created]

    assert "data-queue-select-all" in fragment.text
    assert all(f'data-queue-row="{task_id}"' in fragment.text for task_id in created)
    assert selection.status_code == 200
    assert selection.json() == {
        "requested": 2, "cancelled": 2, "message": "2 tareas canceladas.",
    }
    assert selection.headers["hx-trigger"] == "dashboard-refresh"
    assert repeated.json()["cancelled"] == 0
    assert repeated.json()["message"].startswith("Ninguna")
    assert empty.status_code == 422
    assert empty.json()["detail"] == "NO_TASKS_SELECTED"
    # El alcance "pendientes" lo resuelve el servidor: alcanza a las dos que
    # quedaban sin que el panel tenga que enumerarlas.
    assert rest.json() == {
        "requested": 2, "cancelled": 2, "message": "2 tareas canceladas.",
    }
    assert drained.status_code == 200
    assert drained.json()["cancelled"] == 0
    assert queue["pending"] == []
    assert states == ["cancelled"] * 4


def test_dashboard_bulk_cancel_requires_csrf(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "ui:bulk:csrf", "content": {"prompt": "Protegida"}},
        ).json()
        token = dashboard_csrf(client)

        missing = client.post(
            "/dashboard/actions/tasks/cancel", data={"task_ids": [created["task_id"]]},
        )
        bad_origin = client.post(
            "/dashboard/actions/tasks/cancel",
            headers={"X-CSRF-Token": token, "Origin": "http://evil.example"},
            data={"task_ids": [created["task_id"]]},
        )
        state = client.get(f"/api/v1/tasks/{created['task_id']}").json()

    assert missing.status_code == 403
    assert missing.json()["detail"] == "CSRF_VALIDATION_FAILED"
    assert bad_origin.status_code == 403
    assert state["status"] == "queued"


def test_queue_fragment_keeps_tasks_waiting_for_memory(tmp_path: Path) -> None:
    """El fragmento que refresca cada 5 s tiene que enseñar lo MISMO que la
    página: filtrar solo por `queued` hacía desaparecer de la vista —y de
    cualquier posibilidad de cancelarla— a la tarea que espera memoria."""
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "ui:waiting", "content": {"prompt": "Espera memoria"}},
        ).json()
        repository = client.app.state.repository
        repository.update_task(created["task_id"], TaskStatus.waiting_for_memory)

        page = client.get("/dashboard/tasks")
        fragment = client.get("/dashboard/fragments/queue")
        preview = client.get("/dashboard/fragments/queue-preview")

    assert created["task_id"] in page.text
    assert created["task_id"] in fragment.text
    assert created["task_id"] in preview.text


def test_dashboard_actions_require_csrf_and_same_origin(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "ui:csrf", "content": {"prompt": "Protegida"}},
        ).json()
        token = dashboard_csrf(client)

        missing = client.post(f"/dashboard/actions/tasks/{created['task_id']}/cancel")
        bad_origin = client.post(
            f"/dashboard/actions/tasks/{created['task_id']}/cancel",
            headers={"X-CSRF-Token": token, "Origin": "http://evil.example"},
        )
        ok = client.post(
            f"/dashboard/actions/tasks/{created['task_id']}/cancel",
            headers={"X-CSRF-Token": token, "Origin": "http://testserver"},
        )

    assert missing.status_code == 403
    assert missing.json()["detail"] == "CSRF_VALIDATION_FAILED"
    assert bad_origin.status_code == 403
    assert bad_origin.json()["detail"] == "ORIGIN_VALIDATION_FAILED"
    assert ok.status_code == 204


def test_dashboard_configuration_updates_runtime_and_yaml(tmp_path: Path) -> None:
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-config.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        page = client.get("/dashboard/config")
        response = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "3",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "allow_execution_waves": "on",
            },
        )

    saved = load_config(config_path)
    assert page.status_code == 200
    assert "Configuración" in page.text
    assert response.status_code == 200
    assert "Configuración guardada" in response.text
    assert config.processing.task_timeout_seconds == 900
    assert config.processing.max_parallel_invocations == 3
    assert config.processing.queue_max_size == 250
    assert config.resources.local_vram_budget_gb == 48
    assert config.resources.vram_safety_margin_gb == 4
    assert config.resources.max_loaded_local_models == "auto"
    assert saved.processing.task_timeout_seconds == 900
    assert saved.resources.allow_execution_waves is True


def test_dashboard_configuration_updates_routing_live(tmp_path: Path) -> None:
    """El router (RoutedModelProvider) guarda una referencia al BrokerConfig
    compartido y lee config.routing en vivo: guardar desde el panel debe
    reemplazar ese atributo en memoria, no solo el YAML en disco."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-config-routing.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        page = client.get("/dashboard/config")
        assert "routing_exploration_rate" in page.text
        response = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "3",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "allow_execution_waves": "on",
                "routing_adaptive_selection": "on",
                "routing_stats_window_days": "10",
                "routing_min_invocations": "5",
                "routing_exploration_rate": "0.2",
            },
        )

    saved = load_config(config_path)
    assert response.status_code == 200
    assert "Configuración guardada" in response.text
    # En memoria (lo que de verdad usa RoutedModelProvider en la próxima selección):
    assert config.routing.min_invocations == 5
    assert config.routing.exploration_rate == 0.2
    # Y persistido en disco, para que sobreviva a un reinicio:
    assert saved.routing.min_invocations == 5
    assert saved.routing.exploration_rate == 0.2


def test_dashboard_configuration_updates_task_affinity(tmp_path: Path) -> None:
    """Los patrones de idoneidad se consultan en vivo contra el BrokerConfig
    compartido en cada selección: guardarlos debe cambiar memoria y disco.
    Y un textarea vacío significa 'sin patrones', no 'deja los de antes'."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-config-affinity.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        page = client.get("/dashboard/config")
        assert "task_affinity_exclude_always" in page.text
        response = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "3",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "task_affinity_enabled": "on",
                "task_affinity_exclude_always": "*guard*\n  *-ocr*  \n\n",
                "task_affinity_exclude_prose": "*-coder*",
                "task_affinity_exclude_long_context": "",
                "task_affinity_exclude_code": "",
            },
        )

    saved = load_config(config_path)
    assert response.status_code == 200
    assert config.task_affinity.enabled is True
    assert config.task_affinity.exclude_always == ["*guard*", "*-ocr*"]
    assert config.task_affinity.exclude_by_task_type["prose"] == ["*-coder*"]
    assert config.task_affinity.exclude_by_task_type["long_context"] == []
    assert saved.task_affinity.exclude_always == ["*guard*", "*-ocr*"]


def test_dashboard_routing_shows_task_affinity_effect(tmp_path: Path) -> None:
    """El panel muestra a quién aparta el filtro en el catálogo de hoy: sin
    esa vista, los patrones son una lista de texto sin efecto observable."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-routing-affinity.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        page = client.get("/dashboard/routing")

    assert page.status_code == 200
    assert "Idoneidad por tipo de tarea" in page.text


def test_dashboard_configuration_rejects_concurrent_edit(tmp_path: Path) -> None:
    import re

    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-config-conflict.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    form = {
        "task_timeout_seconds": "900",
        "max_parallel_invocations": "3",
        "queue_max_size": "250",
        "local_vram_budget_gb": "48",
        "vram_safety_margin_gb": "4",
        "max_loaded_local_models": "auto",
        "allow_execution_waves": "on",
    }
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        first = client.post("/dashboard/actions/config", data={"csrf_token": token, **form})
        # Formulario abierto antes del primer guardado: su huella ya no casa.
        stale = client.post(
            "/dashboard/actions/config",
            data={"csrf_token": token, "config_fingerprint": "0" * 16, **{**form, "queue_max_size": "99"}},
        )
        page = client.get("/dashboard/config")
        fingerprint = re.search(r'name="config_fingerprint" value="([0-9a-f]{16})"', page.text)
        assert fingerprint is not None
        fresh = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "config_fingerprint": fingerprint.group(1),
                **{**form, "queue_max_size": "300"},
            },
        )

    assert first.status_code == 200
    assert stale.status_code == 200
    assert "La configuración cambió" in stale.text
    assert fresh.status_code == 200
    assert "Configuración guardada" in fresh.text
    assert load_config(config_path).processing.queue_max_size == 300


def test_dashboard_saves_log_retention_and_applies_it(tmp_path: Path) -> None:
    """Retención de logs desde pantalla: casilla de «para siempre» y días."""
    config_path = tmp_path / "broker_config.yaml"
    log_dir = tmp_path / "logs"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-log-retention.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        logging=LoggingConfig(directory=str(log_dir), console_enabled=False),
    )
    form = {
        "task_timeout_seconds": "900",
        "max_parallel_invocations": "3",
        "queue_max_size": "250",
        "local_vram_budget_gb": "48",
        "vram_safety_margin_gb": "4",
        "max_loaded_local_models": "auto",
        "logging_level": "INFO",
        "logging_max_bytes": "0",
        "logging_retention_days": "90",
    }
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        page = client.get("/dashboard/config")
        days = client.post("/dashboard/actions/config", data={"csrf_token": token, **form})
        forever = client.post(
            "/dashboard/actions/config",
            data={"csrf_token": token, **form, "logging_keep_forever": "on"},
        )
        out_of_range = client.post(
            "/dashboard/actions/config",
            data={"csrf_token": token, **form, "logging_retention_days": "0"},
        )

    assert 'name="logging_keep_forever"' in page.text
    assert 'name="logging_retention_days"' in page.text
    assert 'name="logging_backup_count"' not in page.text
    assert "Configuración guardada" in days.text
    assert "Configuración guardada" in forever.text
    assert "entre 1 y 36500" in out_of_range.text
    saved = load_config(config_path).logging
    assert saved.keep_forever is True
    assert saved.retention_days == 90
    assert saved.max_bytes == 0
    assert "backup_count" not in config_path.read_text(encoding="utf-8")
    assert list(log_dir.glob("ai-broker-*.log"))


def test_dashboard_configuration_can_be_reviewed_without_saving(tmp_path: Path) -> None:
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-config-review.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        response = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "config_action": "validate",
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "3",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "allow_execution_waves": "on",
            },
        )

    assert response.status_code == 200
    assert "Revisión lista; no se ha guardado nada" in response.text
    assert "Timeout global por tarea" in response.text
    assert config.processing.task_timeout_seconds != 900
    assert not config_path.exists()


def test_dashboard_configuration_form_errors_are_rendered(tmp_path: Path) -> None:
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-config-errors.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        # Margen de VRAM >= presupuesto: error de formulario, no un 500.
        response = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "3",
                "queue_max_size": "250",
                "local_vram_budget_gb": "8",
                "vram_safety_margin_gb": "16",
                "max_loaded_local_models": "auto",
            },
        )
    assert response.status_code == 200
    assert "margen de VRAM" in response.text
    # Nada se guardó: la config en memoria y el YAML quedan intactos.
    assert config.resources.local_vram_budget_gb != 8
    assert not config_path.exists()


def test_resources_panel_reports_the_pool_that_gates_admission(tmp_path: Path) -> None:
    """El panel tiene que pintar el mismo depósito que decide si una tarea entra:
    con memoria unificada, el pool entero y con su nombre."""
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-pool.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        resources=ResourceConfig(
            local_vram_budget_gb=64.0, unified_memory_budget_gb=112.0, vram_safety_margin_gb=2.0
        ),
    )
    with TestClient(create_app(config)) as client:
        payload = client.get("/api/v1/dashboard/resources").json()
        fragment = client.get("/dashboard/fragments/resources")

    assert payload["memory_pool"] == "unified"
    assert payload["vram_budget_bytes"] == int(112.0 * 1024**3)
    assert fragment.status_code == 200
    assert "Memoria unificada observada" in fragment.text
    assert "VRAM observada" not in fragment.text


def test_dashboard_configuration_saves_unified_memory_budget(tmp_path: Path) -> None:
    """Memoria unificada (APU): el campo se guarda, y vaciarlo vuelve a dejar
    mandando al presupuesto de VRAM."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-unified.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    base = {
        "task_timeout_seconds": "900",
        "max_parallel_invocations": "3",
        "queue_max_size": "250",
        "local_vram_budget_gb": "64",
        "vram_safety_margin_gb": "2",
        "max_loaded_local_models": "auto",
    }
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        saved_ok = client.post(
            "/dashboard/actions/config",
            data={"csrf_token": token, **base, "unified_memory_budget_gb": "112"},
        )
        assert saved_ok.status_code == 200
        assert config.resources.unified_memory_budget_gb == 112
        assert load_config(config_path).resources.unified_memory_budget_gb == 112

        # Pool menor que la VRAM: no describe ninguna máquina.
        rejected = client.post(
            "/dashboard/actions/config",
            data={"csrf_token": token, **base, "unified_memory_budget_gb": "32"},
        )
        assert rejected.status_code == 200
        assert "memoria unificada" in rejected.text
        assert config.resources.unified_memory_budget_gb == 112

        cleared = client.post(
            "/dashboard/actions/config",
            data={"csrf_token": token, **base, "unified_memory_budget_gb": ""},
        )
        assert cleared.status_code == 200
        assert config.resources.unified_memory_budget_gb is None


def test_dashboard_views_render_and_validate_task_kind(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        mixture = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "views:mixture",
                "content": {"prompt": "Consenso para comparar"},
                "execution": {"strategy": "mixture_of_agents", "preset": "fast"},
            },
        ).json()
        single = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "views:single", "content": {"prompt": "Tarea simple"}},
        ).json()
        client.post("/api/v1/dispatcher/tick")
        client.post("/api/v1/dispatcher/tick")

        assert client.get("/dashboard/prompt-tester").status_code == 200
        assert client.get("/dashboard/models").status_code == 200
        assert client.get("/dashboard/comparison").status_code == 200
        assert client.get("/dashboard/tasks").status_code == 200
        assert client.get("/dashboard/config").status_code == 200
        assert client.get(f"/dashboard/comparison?task_id={mixture['task_id']}").status_code == 200
        assert client.get(f"/dashboard/tasks/{mixture['task_id']}").status_code == 200
        for fragment in ("summary", "queue", "queue-preview", "active", "health", "resources", "history", "config"):
            assert client.get(f"/dashboard/fragments/{fragment}").status_code == 200, fragment

        # La comparación solo aplica a consensos; una single devuelve 422.
        assert client.get(f"/dashboard/comparison?task_id={single['task_id']}").status_code == 422
        assert client.get("/dashboard/comparison?task_id=task_inexistente").status_code == 404
        assert client.get("/dashboard/tasks/task_inexistente").status_code == 404


def test_prompt_tester_validates_enqueues_and_reports_errors(tmp_path: Path) -> None:
    bootstrap_model = json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": "bootstrap-single"})
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client)

        # Validar sin encolar: devuelve la previsualización del contrato.
        preview = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "csrf_token": token,
                "action": "validate",
                "prompt": "Prueba de validación",
                "strategy": "single",
                "single_model": bootstrap_model,
            },
        )
        assert preview.status_code == 200
        assert "prompt-tester" in preview.text or "Prueba" in preview.text

        # Encolar: crea la tarea de verdad.
        enqueued = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "csrf_token": token,
                "action": "enqueue",
                "prompt": "Prueba encolada",
                "strategy": "single",
                "single_model": bootstrap_model,
            },
        )
        assert enqueued.status_code == 200
        # La plantilla enlaza a la vista de la tarea recién creada.
        assert "/dashboard/tasks/task_" in enqueued.text

        # Errores de formulario: prompt vacío y JSON de entrada inválido.
        empty = client.post(
            "/dashboard/actions/prompt-tester",
            data={"csrf_token": token, "action": "validate", "prompt": "   ", "strategy": "single"},
        )
        assert empty.status_code == 200
        assert "no puede estar vacío" in empty.text

        bad_json = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "csrf_token": token,
                "action": "validate",
                "prompt": "{no es json",
                "input_mode": "json",
                "strategy": "single",
                "single_model": bootstrap_model,
            },
        )
        assert bad_json.status_code == 200
        assert "JSON de entrada inválido" in bad_json.text


def test_single_model_probe_reports_errors_without_breaking(tmp_path: Path) -> None:
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-probe.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)

        # Proveedor inexistente: redirección con el error en la query.
        redirect = client.post(
            "/dashboard/actions/models/probe",
            data={"csrf_token": token, "provider": "desconocido", "model": "algo"},
            follow_redirects=False,
        )
        assert redirect.status_code == 303
        assert "model_probe=error" in redirect.headers["location"]

        # La variante JSON (HTMX) responde 422 con el mensaje.
        as_json = client.post(
            "/dashboard/actions/models/probe",
            data={"csrf_token": token, "provider": "desconocido", "model": "algo"},
            headers={"Accept": "application/json"},
        )
        assert as_json.status_code == 422
        assert as_json.json()["ok"] is False


def test_dashboard_configuration_adds_custom_api_provider(tmp_path: Path) -> None:
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-custom-provider.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        response = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "auto",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "allow_execution_waves": "on",
                "custom_provider_1_enabled": "on",
                "custom_provider_1_id": "nvidia",
                "custom_provider_1_display_name": "NVIDIA NIM",
                "custom_provider_1_base_url": "https://integrate.api.nvidia.com/v1",
                "custom_provider_1_api_key_env": "NVIDIA_API_KEY",
                "custom_provider_1_deployment": "cloud",
                "custom_provider_1_auto_start": "on",
                "custom_provider_1_timeout_seconds": "300",
                "custom_provider_1_default_context_window": "128000",
                "custom_provider_1_input_cost_per_million": "0",
                "custom_provider_1_output_cost_per_million": "0",
                "custom_provider_1_models": "meta/llama-3.1-70b-instruct|128000|0|0",
            },
        )

    saved = load_config(config_path)
    assert response.status_code == 200
    assert config.providers.custom[0].id == "nvidia"
    assert config.providers.custom[0].enabled is True
    assert saved.providers.custom[0].base_url == "https://integrate.api.nvidia.com/v1"
    assert saved.providers.custom[0].auto_start is True
    assert saved.providers.custom[0].models[0].name == "meta/llama-3.1-70b-instruct"


def test_config_page_uses_provider_picker_and_hides_model_listings(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="lmstudio",
                    display_name="LM Studio",
                    enabled=True,
                    base_url="http://127.0.0.1:1234/v1",
                    deployment="local",
                    sync_models=True,
                    models=[OpenAICompatibleModelConfig(name="modelo-uno", compatibility="compatible")],
                ),
            ]
        ),
    )
    with TestClient(create_app(config, config_path=tmp_path / "broker_config.yaml")) as client:
        page = client.get("/dashboard/config").text

    # Combo con los integrados, el proveedor existente y la opción de alta.
    assert "data-provider-picker" in page
    assert 'data-provider-card="ollama"' in page
    assert 'data-provider-card="deepseek"' in page
    assert 'name="ollama_base_url"' in page
    assert "LM Studio" in page
    assert "Dar de alta un proveedor nuevo" in page
    # Tarjeta extra vacía para el alta (índice siguiente al último proveedor).
    assert 'data-provider-card="2"' in page
    assert 'name="custom_provider_2_id" value=""' in page
    # El estado de los modelos ya no se lista en config (vive en /dashboard/models);
    # el textarea queda plegado en un details.
    assert "model-compat-list" not in page
    assert "provider-models-details" in page
    assert "Modelos declarados a mano (1)" in page


def test_config_delete_button_removes_provider_from_saved_config(tmp_path: Path) -> None:
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="lmstudio",
                    enabled=True,
                    base_url="http://127.0.0.1:1234/v1",
                    deployment="local",
                    sync_models=True,
                ),
            ]
        ),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        page = client.get("/dashboard/config").text
        response = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "300",
                "max_parallel_invocations": "auto",
                "queue_max_size": "1000",
                "local_vram_budget_gb": "64",
                "vram_safety_margin_gb": "6",
                "max_loaded_local_models": "auto",
                "prompt_compression_level": "medium",
                "prompt_compression_min_chars": "40",
                # El botón de eliminar viaja como un campo más del formulario.
                "custom_provider_1_delete": "on",
                "custom_provider_1_enabled": "on",
                "custom_provider_1_id": "lmstudio",
                "custom_provider_1_base_url": "http://127.0.0.1:1234/v1",
                "custom_provider_1_deployment": "local",
                "custom_provider_1_sync_models": "on",
            },
        )

    saved = load_config(config_path)
    assert 'data-provider-delete="lmstudio"' in page
    assert response.status_code == 200
    assert saved.providers.custom == []
    assert config.providers.custom == []


def test_lmstudio_auto_start_uses_configured_port(monkeypatch) -> None:
    calls = []

    async def fake_run_process(args, *, timeout_seconds):
        calls.append((args, timeout_seconds))
        if args == ["lms", "server", "status"]:
            return {"returncode": 0, "stdout": "The server is not running.", "stderr": ""}
        return {"returncode": 0, "stdout": "Success! Server is now running on port 1234", "stderr": ""}

    import app.startup as startup_module

    monkeypatch.setattr(startup_module, "run_process", fake_run_process)
    logger = startup_module.logging.getLogger("test.lmstudio")
    asyncio.run(startup_module.ensure_lmstudio_server("http://127.0.0.1:1234/v1", logger))

    assert calls == [
        (["lms", "server", "status"], 10),
        (["lms", "server", "start", "--port", "1234"], 30),
    ]


def test_dashboard_provider_probe_persists_model_compatibility(tmp_path: Path, monkeypatch) -> None:
    class FakeProbeProvider:
        def __init__(self, config):
            self.config = config

        async def models(self):
            return [
                {
                    "name": "chat-ok",
                    "context_window": 128000,
                    "capabilities": ["completion"],
                    "compatibility": "unknown",
                },
                {
                    "name": "vision-only",
                    "context_window": 128000,
                    "capabilities": ["completion"],
                    "compatibility": "unknown",
                },
                {
                    "name": "not-probed-yet",
                    "context_window": 64000,
                    "capabilities": ["completion"],
                    "compatibility": "unknown",
                },
            ]

        last_probe_run = {
            "catalog_total": 2,
            "queued": 2,
            "candidates": 2,
            "analyzed": 2,
            "resolved": 2,
            "pending": 0,
            "limit": 50,
            "truncated_by_limit": 0,
            "limit_capped": False,
            "stop_reason": None,
            "stop_detail": None,
        }

        async def probe_all_models(self, progress_callback=None):
            if progress_callback is not None:
                await progress_callback(
                    {
                        "phase": "running",
                        "completed": 1,
                        "total": 2,
                        "current_model": "vision-only",
                        "last_result": {"name": "chat-ok", "compatibility": "compatible"},
                    }
                )
            return [
                {
                    "name": "chat-ok",
                    "compatibility": "compatible",
                    "compatibility_checked_at": "2026-06-26T20:00:00+00:00",
                    "compatibility_error": None,
                    "features": {"vision": True, "json_mode": True, "tools": False},
                    "features_checked_at": "2026-06-26T20:00:02+00:00",
                },
                {
                    "name": "vision-only",
                    "compatibility": "incompatible",
                    "compatibility_checked_at": "2026-06-26T20:00:01+00:00",
                    "compatibility_error": "HTTP 400: unsupported endpoint",
                },
            ]

        async def close(self):
            return None

    monkeypatch.setattr(dashboard_web, "OpenAICompatibleProvider", FakeProbeProvider)
    monkeypatch.setattr(providers_module, "OpenAICompatibleProvider", FakeProbeProvider)
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-probe-provider.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        response = client.post(
            "/dashboard/actions/providers/nvidia/probe",
            data={
                "csrf_token": token,
                "probe_progress_id": "probe-test-id",
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "auto",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "allow_execution_waves": "on",
                "custom_provider_1_enabled": "on",
                "custom_provider_1_id": "nvidia",
                "custom_provider_1_display_name": "NVIDIA NIM",
                "custom_provider_1_base_url": "https://integrate.api.nvidia.com/v1",
                "custom_provider_1_api_key_env": "NVIDIA_API_KEY",
                "custom_provider_1_deployment": "api",
                "custom_provider_1_timeout_seconds": "300",
                "custom_provider_1_default_context_window": "128000",
                "custom_provider_1_probe_max_output_tokens": "1",
                "custom_provider_1_probe_delay_seconds": "0",
                "custom_provider_1_probe_max_models": "50",
                "custom_provider_1_probe_skip_compatible": "on",
                "custom_provider_1_probe_skip_checked": "on",
                "custom_provider_1_input_cost_per_million": "0",
                "custom_provider_1_output_cost_per_million": "0",
                "custom_provider_1_sync_models": "on",
            },
        )
        progress = client.get(
            "/dashboard/actions/providers/nvidia/probe/progress",
            params={"progress_id": "probe-test-id"},
        )

    saved = load_config(config_path)
    by_name = {item.name: item for item in saved.providers.custom[0].models}
    assert response.status_code == 200
    assert progress.status_code == 200
    assert progress.json()["phase"] == "completed"
    assert progress.json()["completed"] == 2
    assert by_name["chat-ok"].compatibility == "compatible"
    assert by_name["chat-ok"].features == {"vision": True, "json_mode": True, "tools": False}
    assert by_name["vision-only"].compatibility == "incompatible"
    assert by_name["vision-only"].features == {}
    assert by_name["not-probed-yet"].compatibility == "unknown"
    assert by_name["not-probed-yet"].context_window == 64000
    assert saved.providers.custom[0].probe_skip_compatible is True
    assert saved.providers.custom[0].probe_skip_checked is True
    # El estado por modelo ya no se lista en config: se consulta en /dashboard/models.
    assert "model-compat-list" not in response.text
    assert "Modelos declarados a mano (3)" in response.text


def test_dashboard_provider_probe_warns_when_batch_leaves_models_unanalyzed(
    tmp_path: Path, monkeypatch,
) -> None:
    """Una tanda cortada por límite de tasa respondía «Configuración guardada»
    igual que una completa: desde la pantalla no había forma de saber que no
    se había analizado ni un modelo y que quedaban 200 en cola."""

    class RateLimitedProbeProvider:
        last_probe_run = {
            "catalog_total": 242,
            "queued": 239,
            "candidates": 50,
            "analyzed": 8,
            "resolved": 0,
            "pending": 239,
            "limit": 50,
            "truncated_by_limit": 189,
            "limit_capped": False,
            "rate_limited": 8,
            "features_paused": False,
            "stop_reason": "rate_limited",
            "stop_detail": "HTTP 429: All models exhausted",
        }

        def __init__(self, config):
            self.config = config

        async def models(self):
            return [{
                "name": "kimi-k3",
                "context_window": 512000,
                "capabilities": ["completion"],
                "compatibility": "unknown",
            }]

        async def probe_all_models(self, progress_callback=None):
            return [{
                "name": "kimi-k3",
                "compatibility": "error",
                "compatibility_checked_at": "2026-09-18T19:34:51+00:00",
                "compatibility_error": "Límite de tasa del proveedor: HTTP 429",
            }]

        async def close(self):
            return None

    monkeypatch.setattr(dashboard_web, "OpenAICompatibleProvider", RateLimitedProbeProvider)
    monkeypatch.setattr(providers_module, "OpenAICompatibleProvider", RateLimitedProbeProvider)
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-probe-rate.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        response = client.post(
            "/dashboard/actions/providers/freellmapi/probe",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "auto",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "allow_execution_waves": "on",
                "custom_provider_1_enabled": "on",
                "custom_provider_1_id": "freellmapi",
                "custom_provider_1_display_name": "FreeLLMapi",
                "custom_provider_1_base_url": "http://127.0.0.1:31415/v1",
                "custom_provider_1_deployment": "cloud",
                "custom_provider_1_timeout_seconds": "300",
                "custom_provider_1_default_context_window": "512000",
                "custom_provider_1_probe_max_output_tokens": "1",
                "custom_provider_1_probe_delay_seconds": "0",
                "custom_provider_1_probe_max_models": "50",
                "custom_provider_1_probe_skip_compatible": "on",
                "custom_provider_1_probe_skip_checked": "on",
                "custom_provider_1_input_cost_per_million": "0",
                "custom_provider_1_output_cost_per_million": "0",
                "custom_provider_1_sync_models": "on",
            },
        )

    assert response.status_code == 200
    # El aviso dice lo que pasó de verdad, y no se disfraza de error del panel.
    # La parada ya no la provoca un 429 suelto —en una pasarela eso es una ruta
    # agotada entre muchas— sino encadenarlos sin que pase ninguna llamada, así
    # que el título habla del proveedor y los limitados se cuentan aparte.
    assert "Análisis detenido: el proveedor no atiende" in response.text
    assert "8 devolvieron límite de tasa" in response.text
    assert "Quedan 239 sin clasificar" in response.text
    assert "0 modelo(s) clasificados de 242" in response.text
    assert "alert danger config-alert" not in response.text


def test_probe_notice_separates_a_rate_limited_route_from_a_downed_provider() -> None:
    """Una tanda que esquiva rutas agotadas y recorre su tope entera no es una
    avería: es el caso normal de una pasarela. El aviso tiene que contar los
    limitados sin acusar al proveedor de no atender, que es lo contrario."""
    notice = dashboard_web._probe_batch_notice(
        "FreeLLMapi", 19, 214, 242, None, None, 75, False,
    )
    assert notice is not None
    assert notice["kind"] == "warning"
    assert notice["title"] == "Análisis incompleto: quedan modelos"
    assert "75 devolvieron límite de tasa" in notice["message"]
    assert "no atiende" not in notice["message"]
    assert "Quedan 214 sin clasificar" in notice["message"]


def test_probe_notice_says_when_feature_probing_was_parked() -> None:
    """Aparcar las capacidades deja fichas a medias: no puede anunciarse con el
    verde de "completado" sin decir qué falta."""
    notice = dashboard_web._probe_batch_notice(
        "nvidia", 40, 0, 40, None, None, 0, True,
    )
    assert notice is not None
    assert notice["kind"] == "warning"
    assert notice["title"] == "Análisis completado sin las capacidades"
    assert "El sondeo de capacidades" in notice["message"]


def test_new_provider_row_exposes_its_index_for_the_probe_button(tmp_path: Path) -> None:
    """La fila «Nuevo proveedor» aún no existe en el YAML, así que su id de
    sondeo es un relleno ('provider-N') que el servidor no puede resolver. El
    JS manda en su lugar el id escrito en el formulario, y para encontrarlo
    necesita el índice de la fila en el botón y en su panel de progreso."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-newprovider.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        page = client.get("/dashboard/config").text

    # Sin proveedores custom configurados, la fila nueva es la número 1.
    assert 'data-provider-probe="provider-1"' in page
    assert 'data-provider-index="1"' in page
    assert 'name="custom_provider_1_id"' in page
    assert 'data-probe-progress="1"' in page


class _RecordCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_rejected_config_save_is_logged_with_its_reason(tmp_path: Path) -> None:
    """El motivo del rechazo viaja en el HTML, que es donde el usuario debería
    verlo; si su navegador ejecuta un JS viejo que se lo come, el 200 es
    indistinguible de un guardado bueno. Sin esta línea de log no hay forma de
    diagnosticarlo desde el servidor."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-rejected.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    # El broker configura su propio logging sin propagar a root, así que el
    # colector se engancha al logger concreto.
    collector = _RecordCollector()
    dashboard_logger = logging.getLogger("ai_broker.dashboard")
    dashboard_logger.addHandler(collector)
    try:
        with TestClient(create_app(config, config_path=config_path)) as client:
            token = dashboard_csrf(client)
            response = client.post(
                "/dashboard/actions/config",
                data={
                    "csrf_token": token,
                    "custom_provider_1_enabled": "on",
                    "custom_provider_1_base_url": "https://ejemplo.test/v1",
                },
                follow_redirects=False,
            )
    finally:
        dashboard_logger.removeHandler(collector)

    assert response.status_code == 200
    logged = [record for record in collector.records if getattr(record, "event", "") == "config.rejected"]
    assert logged, "el rechazo debe quedar registrado"
    assert "indica un id" in logged[0].getMessage()
    assert logged[0].action == "save"  # type: ignore[attr-defined]


def test_static_assets_carry_a_version_to_break_browser_cache(tmp_path: Path) -> None:
    """Un dashboard.js corregido no llega si el navegador sirve el suyo."""
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-assets.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=tmp_path / "broker_config.yaml")) as client:
        page = client.get("/dashboard").text

    assert re.search(r'/static/dashboard\.js\?v=[0-9a-f]{12}" defer', page)
    assert re.search(r'/static/dashboard\.css\?v=[0-9a-f]{12}"', page)


def test_new_provider_row_defaults_to_syncing_the_catalog(tmp_path: Path) -> None:
    """La fila nueva no ofrece lista de modelos, así que sin sincronizar
    catálogo su primer guardado sería siempre rechazado por
    _parse_custom_providers. Debe venir marcada."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-sync-default.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        page = client.get("/dashboard/config").text
        token = dashboard_csrf(client)
        # Y con ese default, el alta mínima (id + base_url) se guarda.
        saved = client.post(
            "/dashboard/actions/config",
            data={
                "csrf_token": token,
                "custom_provider_1_enabled": "on",
                "custom_provider_1_id": "openrouter",
                "custom_provider_1_base_url": "https://openrouter.ai/api/v1",
                "custom_provider_1_deployment": "api",
                "custom_provider_1_sync_models": "on",
            },
            follow_redirects=False,
        )

    marker = '<input type="checkbox" name="custom_provider_1_sync_models" checked>'
    assert marker in page
    assert saved.status_code == 303
    assert [item.id for item in load_config(config_path).providers.custom] == ["openrouter"]


def test_probe_rejects_the_placeholder_id_of_an_unsaved_row(tmp_path: Path) -> None:
    """Contrapartida del anterior: si el relleno llegara a viajar en la URL, el
    servidor responde 200 con el aviso (no 303), que es lo que el JS mira para
    saber que ha fallado."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-placeholder.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        response = client.post(
            "/dashboard/actions/providers/provider-1/probe",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "auto",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                "custom_provider_1_enabled": "on",
                "custom_provider_1_id": "openrouter",
                "custom_provider_1_base_url": "https://openrouter.ai/api/v1",
                "custom_provider_1_deployment": "api",
                "custom_provider_1_sync_models": "on",
            },
            follow_redirects=False,
        )

    assert response.status_code == 200
    assert "Proveedor custom no encontrado: provider-1" in response.text


def test_probe_error_does_not_claim_the_config_was_not_saved(tmp_path: Path) -> None:
    """El aviso rojo lo comparten guardar, validar y sondear. Con el titulo fijo,
    un sondeo fallido anunciaba "no se ha guardado la configuracion" a quien
    acababa de guardarla bien, y la cabecera desmentia al propio mensaje."""
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-titulo.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client)
        response = client.post(
            "/dashboard/actions/providers/lemonade/probe",
            data={
                "csrf_token": token,
                "task_timeout_seconds": "900",
                "max_parallel_invocations": "auto",
                "queue_max_size": "250",
                "local_vram_budget_gb": "48",
                "vram_safety_margin_gb": "4",
                "max_loaded_local_models": "auto",
                # Sin "custom_provider_1_enabled": la casilla Activo es lo unico
                # que falta, y el sondeo no llega a tocar el proveedor.
                "custom_provider_1_id": "lemonade",
                "custom_provider_1_base_url": "http://localhost:13305/v1",
                "custom_provider_1_deployment": "api",
                "custom_provider_1_sync_models": "on",
            },
            follow_redirects=False,
        )

    assert response.status_code == 200
    assert "Activa el proveedor lemonade antes de analizarlo." in response.text
    assert "No se ha podido analizar la compatibilidad" in response.text
    assert "No se ha guardado la configuraci" not in response.text


def test_models_dashboard_can_probe_one_custom_model(tmp_path: Path, monkeypatch) -> None:
    class FakeProbeProvider:
        def __init__(self, config):
            self.config = config

        async def models(self):
            return [
                {
                    "name": item.name,
                    "provider": self.config.id,
                    "deployment": self.config.deployment,
                    "context_window": item.context_window,
                    "capabilities": list(item.capabilities),
                    "compatibility": item.compatibility,
                    "compatibility_checked_at": item.compatibility_checked_at,
                    "compatibility_error": item.compatibility_error,
                }
                for item in self.config.models
            ]

        async def probe_chat_compatibility(self, model):
            return {
                "name": model,
                "compatibility": "compatible",
                "compatibility_checked_at": "2026-07-01T12:00:00+00:00",
                "compatibility_error": None,
            }

        async def probe_model_features(self, model):
            return {"vision": False, "json_mode": True, "tools": True}

        async def close(self):
            return None

    monkeypatch.setattr(dashboard_web, "OpenAICompatibleProvider", FakeProbeProvider)
    monkeypatch.setattr(providers_module, "OpenAICompatibleProvider", FakeProbeProvider)
    config_path = tmp_path / "broker_config.yaml"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-model-probe.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="real"),
        providers=ProvidersConfig(
            ollama=OllamaConfig(enabled=False),
            custom=[
                OpenAICompatibleProviderConfig(
                    id="nvidia",
                    enabled=True,
                    base_url="https://integrate.api.nvidia.com/v1",
                    deployment="api",
                    probe_delay_seconds=0,
                    models=[
                        OpenAICompatibleModelConfig(
                            name="chat-pending",
                            context_window=128000,
                            capabilities=["completion"],
                            compatibility="unknown",
                        ),
                        OpenAICompatibleModelConfig(
                            name="leave-alone",
                            context_window=64000,
                            capabilities=["completion"],
                            compatibility="unknown",
                        ),
                    ],
                )
            ],
        ),
    )
    with TestClient(create_app(config, config_path=config_path)) as client:
        token = dashboard_csrf(client, "/dashboard/models")
        page = client.get("/dashboard/models")
        response = client.post(
            "/dashboard/actions/models/probe",
            headers={"Accept": "application/json"},
            data={
                "csrf_token": token,
                "provider": "nvidia",
                "model": "chat-pending",
            },
        )

    saved = load_config(config_path)
    by_name = {item.name: item for item in saved.providers.custom[0].models}
    assert page.status_code == 200
    assert 'action="/dashboard/actions/models/probe"' in page.text
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["compatibility"] == "compatible"
    assert response.json()["compatibility_text"] == "Operativo"
    assert by_name["chat-pending"].compatibility == "compatible"
    assert by_name["chat-pending"].compatibility_checked_at == "2026-07-01T12:00:00+00:00"
    assert by_name["chat-pending"].features == {"vision": False, "json_mode": True, "tools": True}
    assert by_name["chat-pending"].features_checked_at is not None
    assert by_name["leave-alone"].compatibility == "unknown"
    assert by_name["leave-alone"].features == {}


def test_dashboard_javascript_reads_form_action_attribute() -> None:
    script = Path("app/static/dashboard.js").read_text(encoding="utf-8")

    assert 'form.getAttribute("action")' in script
    assert "form.action" not in script
    assert 'form.getAttribute("method")' in script
    assert "form.method" not in script


def test_dashboard_task_detail_renders_results_and_errors(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-detail.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config)) as client:
        completed = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "detail:ok", "content": {"prompt": "Resume"}},
        ).json()
        client.post("/api/v1/dispatcher/tick")
        completed_page = client.get(f"/dashboard/tasks/{completed['task_id']}")

        failed = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "detail:fail",
                "content": {"prompt": "No valido"},
                "execution": {"strategy": "mixture_of_agents", "preset": "standard"},
            },
        ).json()
        client.post("/api/v1/dispatcher/tick")
        failed_page = client.get(f"/dashboard/tasks/{failed['task_id']}")

    assert completed_page.status_code == 200
    assert "Resultado final" in completed_page.text
    assert "Proveedor bootstrap" in completed_page.text
    assert failed_page.status_code == 200
    assert "CONSENSUS_PRESET_NOT_IMPLEMENTED" in failed_page.text


def test_dashboard_task_detail_identifies_failed_model(tmp_path: Path) -> None:
    """Un árbitro caído ya no tumba la tarea, pero el panel sigue diciendo
    quién falló: si la degradación fuese invisible, un consenso sin síntesis
    pasaría por un consenso normal."""
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-model-error.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config)) as client:
        client.app.state.coordinator.provider = FailingSynthesisProvider()
        created = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "detail:model-error",
                "content": {"prompt": "Compara alternativas"},
                "execution": {
                    "strategy": "mixture_of_agents",
                    "preset": "slow",
                    "scheduling": "parallel",
                    "max_proposers": 2,
                    "selection": {"mode": "auto", "proposer_count": 2},
                },
            },
        ).json()
        client.post("/api/v1/dispatcher/tick")
        detail = client.get(f"/api/v1/dashboard/tasks/{created['task_id']}").json()
        page = client.get(f"/dashboard/tasks/{created['task_id']}")

    assert detail["task"]["status"] == "completed"
    failures = detail["result"]["arbiter_failures"]
    assert [item["model"] for item in failures] == ["bootstrap-1", "bootstrap-2"]
    assert {item["stage"] for item in failures} == {"synthesizing"}
    assert {item["role"] for item in failures} == {"arbiter"}
    assert detail["result"]["consensus"]["synthesized"] is False
    assert page.status_code == 200
    assert "Consenso sin síntesis" in page.text
    assert "bootstrap/bootstrap-1" in page.text


def test_dashboard_serves_security_headers(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.get("/dashboard")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"
    csp = response.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp


def test_state_backup_verify_and_restore_roundtrip(tmp_path: Path) -> None:
    database = tmp_path / "broker.db"
    artifacts = tmp_path / "tasks"
    backup = tmp_path / "backup.zip"
    restored_database = tmp_path / "restored" / "broker.db"
    restored_artifacts = tmp_path / "restored" / "tasks"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(database)),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config)) as client:
        from app.artifacts import ArtifactStore

        client.app.state.coordinator.artifacts = ArtifactStore(artifacts)
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "backup:task", "content": {"prompt": "Persistir"}},
        ).json()
        client.post("/api/v1/dispatcher/tick")
        task_id = created["task_id"]

    artifacts.joinpath(task_id, "manual.txt").parent.mkdir(parents=True, exist_ok=True)
    artifacts.joinpath(task_id, "manual.txt").write_text("artifact", encoding="utf-8")

    result = create_state_backup(
        database_path=database,
        artifacts_root=artifacts,
        output_path=backup,
    )
    manifest = verify_state_backup(backup)
    restore_state_backup(
        backup_path=backup,
        database_path=restored_database,
        artifacts_root=restored_artifacts,
    )

    assert result.files >= 2
    assert manifest["format"] == "ai-broker-backup-v2"
    assert restored_database.exists()
    assert restored_artifacts.joinpath(task_id, "manual.txt").read_text(encoding="utf-8") == "artifact"


def test_operational_logging_rotates_and_does_not_log_prompt_body(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-log.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        logging=LoggingConfig(
            directory=str(log_dir),
            filename="broker.log",
            max_bytes=1024,
            console_enabled=False,
        ),
    )
    secret_prompt = "NO_DEBE_APARECER_EN_LOGS"
    with TestClient(create_app(config)) as client:
        for _ in range(40):
            client.get("/health/live")
        client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "logs:prompt", "content": {"prompt": secret_prompt}},
        )

    log_files = list(log_dir.glob("broker-*.log"))
    combined = "\n".join(path.read_text(encoding="utf-8") for path in log_files)
    today = datetime.now().date().isoformat()
    assert (log_dir / f"broker-{today}.log").exists()
    assert (log_dir / f"broker-{today}.1.log").exists()
    assert "http.request" in combined
    assert "/health/live" in combined
    assert secret_prompt not in combined


def test_windows_service_and_readiness_scripts_are_present() -> None:
    root = Path(__file__).parents[1]
    install = root / "scripts" / "install_windows_service.ps1"
    uninstall = root / "scripts" / "uninstall_windows_service.ps1"
    firewall = root / "scripts" / "configure_firewall_lan.ps1"
    readiness = root / "scripts" / "check_readiness.py"
    runner = root / "scripts" / "run_broker.py"

    assert install.exists()
    assert uninstall.exists()
    assert firewall.exists()
    assert readiness.exists()
    assert runner.exists()
    assert "nssm" in install.read_text(encoding="utf-8").lower()
    assert "SupportsShouldProcess" in firewall.read_text(encoding="utf-8")
    assert "/health/ready" in readiness.read_text(encoding="utf-8")
    runner_source = runner.read_text(encoding="utf-8")
    # El runner debe construir la app con el mismo --config (antes el factory
    # de Uvicorn recargaba la config por defecto e ignoraba el path) y pasar
    # la instancia a uvicorn.run: proceso único sin necesitar workers=1.
    assert "config_path=args.config" in runner_source
    assert '"app.main:create_app"' not in runner_source


def test_dashboard_resources_degrade_without_breaking_the_panel() -> None:
    config = BrokerConfig(processing=ProcessingConfig(provider_mode="bootstrap", auto_dispatch=False))
    resources = asyncio.run(
        load_dashboard_resources(UnavailableResourceProvider(), ResourceScheduler(config), config)
    )

    assert resources.status == "unavailable"
    assert resources.used_vram_bytes == 0
    assert resources.detail == "PROVIDER_UNAVAILABLE: snapshot de recursos no disponible"


def test_models_dashboard_has_dedicated_screen_and_navigation(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        dashboard = client.get("/dashboard")
        models = client.get("/dashboard/models")
        tester = client.get("/dashboard/prompt-tester")

    assert dashboard.status_code == 200
    assert models.status_code == 200
    assert tester.status_code == 200
    assert 'href="/dashboard/models">Modelos' in dashboard.text
    assert 'href="/dashboard/models">Modelos' in tester.text
    assert 'href="#resources-panel">Modelos' not in dashboard.text
    assert "Catálogo operativo" in models.text
    assert "Runtime local" in models.text


def test_models_dashboard_capability_filter_chips_and_row_attributes(tmp_path: Path, monkeypatch) -> None:
    async def catalog_with_features(self):
        def entry(name: str, compatibility: str, features: dict) -> dict:
            return {
                "name": name,
                "provider": "ollama",
                "deployment": "bootstrap",
                "status": "available",
                "context_window": 1000,
                "capabilities": ["completion"],
                "compatibility": compatibility,
                "compatibility_checked_at": None,
                "compatibility_error": None,
                "features": features,
            }

        return [
            entry("todo-capaz", "compatible", {"vision": True, "json_mode": True, "tools": True}),
            entry("solo-texto", "compatible", {"vision": False, "json_mode": False, "tools": False}),
            entry("sin-sondear", "unknown", {}),
        ]

    monkeypatch.setattr(BootstrapModelProvider, "models", catalog_with_features)
    with make_client(tmp_path) as client:
        page = client.get("/dashboard/models").text

    # Chips de filtrado por capacidad y estado.
    assert 'data-caps-toggle="vision"' in page
    assert 'data-caps-toggle="json_mode"' in page
    assert 'data-caps-toggle="tools"' in page
    assert 'data-caps-toggle="compat:compatible"' in page
    # Cada fila lleva sus capacidades verificadas y su estado para el filtro JS.
    assert 'data-caps="vision json_mode tools"' in page
    assert 'data-caps=""' in page
    assert 'data-compat="unknown"' in page


def test_prompt_tester_validates_json_without_creating_task(tmp_path: Path) -> None:
    model_value = json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": "bootstrap-single"})
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client, "/dashboard/prompt-tester")
        page = client.get("/dashboard/prompt-tester")
        invalid = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "action": "enqueue",
                "csrf_token": token,
                "input_mode": "json",
                "prompt": "{\"broken\":",
                "strategy": "single",
                "single_model": model_value,
            },
        )
        queue = client.get("/api/v1/queue").json()

    assert page.status_code == 200
    assert "Probador de Prompts" in page.text
    assert invalid.status_code == 200
    assert "JSON de entrada inválido" in invalid.text
    assert queue["pending"] == []


def test_prompt_tester_enqueues_exact_single_model(tmp_path: Path) -> None:
    model_value = json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": "bootstrap-single"})
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client, "/dashboard/prompt-tester")
        response = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "action": "enqueue",
                "csrf_token": token,
                "input_mode": "prompt",
                "prompt": "<script>alert('x')</script>",
                "strategy": "single",
                "single_model": model_value,
                "fallback_allowed": "",
            },
        )
        queue = client.get("/api/v1/queue").json()
        detail = client.get(f"/api/v1/dashboard/tasks/{queue['pending'][0]['task_id']}").json()

    assert response.status_code == 200
    assert "Tarea encolada" in response.text
    assert "Impacto operativo validado" in response.text
    assert "single/fast - 1 invocación(es)" in response.text
    # Sin clasificación declarada el formulario usa "internal", que sí permite
    # cloud: el permiso lo deriva la clasificación, no una casilla aparte.
    assert "Cloud permitido - fallback bloqueado" in response.text
    assert f"/dashboard/tasks/{queue['pending'][0]['task_id']}" in response.text
    assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in response.text
    assert "<script>alert('x')</script>" not in response.text
    assert detail["request"]["content"]["metadata"]["origin"] == "prompt_tester"
    assert detail["request"]["model_requirements"]["target_model"] == {
        "provider": "ollama",
        "deployment": "bootstrap",
        "model": "bootstrap-single",
        "role": None,
        "required": False,
    }
    assert detail["request"]["model_requirements"]["fallback_allowed"] is False


def test_prompt_tester_enqueues_manual_mixture(tmp_path: Path) -> None:
    model_value = json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": "bootstrap-single"})
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client, "/dashboard/prompt-tester")
        response = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "action": "enqueue",
                "csrf_token": token,
                "input_mode": "prompt",
                "prompt": "Compara opciones",
                "strategy": "mixture_of_agents",
                "preset": "slow",
                "scheduling": "parallel",
                "proposer_model_1": model_value,
                "proposer_role_1": "architect",
                "proposer_model_2": model_value,
                "proposer_role_2": "reviewer",
                "arbiter_model": model_value,
            },
        )
        queue = client.get("/api/v1/queue").json()
        detail = client.get(f"/api/v1/dashboard/tasks/{queue['pending'][0]['task_id']}").json()

    assert response.status_code == 200
    request = detail["request"]
    assert request["execution"]["strategy"] == "mixture_of_agents"
    assert request["execution"]["preset"] == "slow"
    assert request["execution"]["scheduling"] == "parallel"
    assert request["execution"]["selection"]["mode"] == "manual"
    assert request["execution"]["selection"]["allow_substitution"] is False
    assert [item["role"] for item in request["execution"]["selection"]["proposers"]] == ["architect", "reviewer"]
    assert request["execution"]["selection"]["arbiter"]["model"] == "bootstrap-single"


def test_prompt_tester_shows_compression_preview(tmp_path: Path) -> None:
    model_value = json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": "bootstrap-single"})
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client, "/dashboard/prompt-tester")
        response = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "action": "validate",
                "csrf_token": token,
                "input_mode": "prompt",
                "prompt": "Hola, por favor, ¿podrías resumir este documento tan largo? Muchas gracias de antemano.",
                "strategy": "single",
                "single_model": model_value,
            },
        )
        short = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "action": "validate",
                "csrf_token": token,
                "input_mode": "prompt",
                "prompt": "Resumen corto",
                "strategy": "single",
                "single_model": model_value,
            },
        )

    assert response.status_code == 200
    assert "Reducción del prompt" in response.text
    assert "Prompt reducido" in response.text
    assert "caracteres con nivel" in response.text
    assert short.status_code == 200
    # Bajo el mínimo configurado no se reduce, y el panel lo explica.
    assert "no llega al mínimo" in short.text


def test_prompt_tester_hides_incompatible_models_and_uses_filter_combos(tmp_path: Path, monkeypatch) -> None:
    async def catalog_with_incompatible(self):
        def entry(name: str, compatibility: str) -> dict:
            return {
                "name": name,
                "provider": "ollama",
                "deployment": "bootstrap",
                "status": "available",
                "context_window": 1000,
                "capabilities": ["completion"],
                "compatibility": compatibility,
                "compatibility_checked_at": None,
                "compatibility_error": None,
            }

        return [entry("apto", "compatible"), entry("vetado", "incompatible"), entry("pendiente", "unknown")]

    monkeypatch.setattr(BootstrapModelProvider, "models", catalog_with_incompatible)
    with make_client(tmp_path) as client:
        page = client.get("/dashboard/prompt-tester").text

    datalist = page.split('<datalist id="tester-models">')[1].split("</datalist>")[0]
    # Los no operativos no se ofrecen en ningún selector del probador.
    assert "vetado" not in datalist
    assert "vetado" not in page.split("</datalist>")[1]
    # Los operativos y pendientes siguen disponibles.
    assert "apto" in datalist
    assert "pendiente" in datalist
    # Los selectores son combos con autocompletado sobre el datalist compartido:
    # input visible + hidden con la referencia JSON para el backend.
    for field in ("single_model", "agent_model", "proposer_model_1", "arbiter_model"):
        assert f'name="{field}"' in page
    assert page.count('list="tester-models"') == 8
    assert page.count("data-model-combo-value") == 8


def test_prompt_tester_compression_override_controls_preview_and_request(tmp_path: Path) -> None:
    model_value = json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": "bootstrap-single"})
    base_form = {
        "action": "validate",
        "input_mode": "prompt",
        "prompt": "Por favor, ¿podrías resumirme este texto tan largo? Muchas gracias de antemano por tu ayuda.",
        "strategy": "single",
        "single_model": model_value,
    }
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client, "/dashboard/prompt-tester")
        page = client.get("/dashboard/prompt-tester").text
        off = client.post(
            "/dashboard/actions/prompt-tester",
            data={**base_form, "csrf_token": token, "prompt_compression": "off"},
        )
        aggressive = client.post(
            "/dashboard/actions/prompt-tester",
            data={**base_form, "csrf_token": token, "prompt_compression": "aggressive"},
        )
        invalid = client.post(
            "/dashboard/actions/prompt-tester",
            data={**base_form, "csrf_token": token, "prompt_compression": "turbo"},
        )

    # El selector existe con sus opciones.
    assert 'name="prompt_compression"' in page
    assert "Según configuración global" in page
    assert "Sin compresión — enviar tal cual" in page
    # "off" fuerza el envío tal cual aunque la config global comprima.
    assert off.status_code == 200
    assert "Compresión desactivada para esta prueba" in off.text
    # Un nivel elegido en el probador se aplica y la preview lo dice.
    assert aggressive.status_code == 200
    assert "elegido en el probador" in aggressive.text
    assert "aggressive" in aggressive.text
    # Valores desconocidos no crean tarea y explican las opciones válidas.
    assert invalid.status_code == 200
    assert "Compresión de prompt no soportada" in invalid.text


def test_prompt_tester_warns_when_json_output_uses_model_without_json_mode(tmp_path: Path, monkeypatch) -> None:
    async def catalog_with_features(self):
        def entry(name: str, features: dict) -> dict:
            return {
                "name": name,
                "provider": "ollama",
                "deployment": "bootstrap",
                "status": "available",
                "context_window": 1000,
                "capabilities": ["completion"],
                "compatibility": "compatible",
                "compatibility_checked_at": None,
                "compatibility_error": None,
                "features": features,
            }

        return [
            entry("con-json", {"json_mode": True, "tools": True}),
            entry("sin-json", {"json_mode": False, "vision": True}),
            entry("sin-sondear", {}),
        ]

    monkeypatch.setattr(BootstrapModelProvider, "models", catalog_with_features)
    base_form = {
        "action": "validate",
        "input_mode": "prompt",
        "prompt": "Devuelve un resumen estructurado",
        "strategy": "single",
        "output_format": "json",
        "json_schema": '{"type": "object"}',
    }

    def model_value(name: str) -> str:
        return json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": name})

    with make_client(tmp_path) as client:
        token = dashboard_csrf(client, "/dashboard/prompt-tester")
        page = client.get("/dashboard/prompt-tester").text
        flagged = client.post(
            "/dashboard/actions/prompt-tester",
            data={**base_form, "csrf_token": token, "single_model": model_value("sin-json")},
        )
        clean = client.post(
            "/dashboard/actions/prompt-tester",
            data={**base_form, "csrf_token": token, "single_model": model_value("con-json")},
        )
        unprobed = client.post(
            "/dashboard/actions/prompt-tester",
            data={**base_form, "csrf_token": token, "single_model": model_value("sin-sondear")},
        )
        markdown = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                **base_form,
                "csrf_token": token,
                "single_model": model_value("sin-json"),
                "output_format": "markdown",
                "json_schema": "",
            },
        )

    # Las opciones exponen el sondeo para el aviso en vivo del navegador.
    assert 'data-json-mode="no"' in page
    assert 'data-json-mode="yes"' in page
    # Aviso servidor: solo cuando se pide JSON con un negativo verificado.
    assert flagged.status_code == 200
    assert "Aviso de capacidades sondeadas" in flagged.text
    assert "ollama/sin-json no superó el sondeo de JSON estructurado" in flagged.text
    assert "Aviso de capacidades sondeadas" not in clean.text
    assert "Aviso de capacidades sondeadas" not in unprobed.text
    assert "Aviso de capacidades sondeadas" not in markdown.text


def test_dashboard_csrf_cookie_slides_on_fragment_polling(tmp_path: Path) -> None:
    """El polling de fragmentos renueva el max_age de la cookie CSRF: una
    pestaña abierta y activa no debe acabar en 403 por cookie caducada."""
    with make_client(tmp_path) as client:
        page = client.get("/dashboard")
        token = client.cookies.get("ai_broker_dashboard_csrf")
        fragment = client.get("/dashboard/fragments/summary")

    assert page.status_code == 200
    assert token
    set_cookie = fragment.headers.get("set-cookie", "")
    assert "ai_broker_dashboard_csrf" in set_cookie
    assert token in set_cookie
    assert "Max-Age=28800" in set_cookie


def test_task_detail_shows_original_and_compressed_prompt(tmp_path: Path) -> None:
    from app.prompt_compressor import PromptCompressor
    from app.schemas import ModelReference

    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    app = create_app(config, config_path=tmp_path / "broker_config.yaml")

    class CompressingProvider:
        prompt_compressor = PromptCompressor(enabled=True, level="aggressive", min_chars=0)

        def user_prompt(self, request):
            return self.prompt_compressor.compress_text(request.content.prompt)

        async def select(self, request, count, roles):
            return [ModelReference(provider="ollama", deployment="test", model="literal", role=roles[0])]

        async def propose(self, request, model, ordinal):
            return ModelOutput("respuesta", 2, 4, 0.0, 1.0)

    app.state.coordinator.provider = CompressingProvider()
    prompt = "Por favor, ¿podrías decirme cuál es la capital de Francia? Muchas gracias de antemano."
    with TestClient(app) as client:
        created = client.post("/api/v1/tasks", json={
            "idempotency_key": "detail:prompts",
            "content": {"prompt": prompt},
        }).json()
        client.post("/api/v1/dispatcher/tick")
        page = client.get(f"/dashboard/tasks/{created['task_id']}")

    assert page.status_code == 200
    assert "Prompt original" in page.text
    assert "capital de Francia" in page.text
    assert "Prompt comprimido que viajó a los modelos" in page.text
    assert "Sin reducción registrada" not in page.text


def test_task_detail_shows_prompt_fallback_when_no_compression_recorded(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post("/api/v1/tasks", json={
            "idempotency_key": "detail:sin-compresion",
            "content": {"prompt": "hola"},
        }).json()
        client.post("/api/v1/dispatcher/tick")
        page = client.get(f"/dashboard/tasks/{created['task_id']}")

    assert page.status_code == 200
    assert "Prompt original" in page.text
    # El provider bootstrap no comprime: el panel lo dice en vez de callar.
    assert "Sin reducción registrada" in page.text


def test_queue_move_to_top(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        ids = [
            client.post(
                "/api/v1/tasks",
                json={"idempotency_key": f"top:{index}", "content": {"prompt": f"Tarea {index}"}},
            ).json()["task_id"]
            for index in range(3)
        ]
        token = dashboard_csrf(client)
        moved = client.post(
            f"/dashboard/actions/queue/{ids[2]}/top",
            headers={"X-CSRF-Token": token},
        )
        pending = client.get("/api/v1/queue").json()["pending"]

    assert moved.status_code == 204
    assert [item["task_id"] for item in pending] == [ids[2], ids[0], ids[1]]


def test_task_detail_page_polls_via_fragment_until_terminal(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "detail:poll", "content": {"prompt": "Detalle en vivo"}},
        ).json()
        pending_page = client.get(f"/dashboard/tasks/{created['task_id']}")
        pending_fragment = client.get(f"/dashboard/fragments/task-detail/{created['task_id']}")
        client.post("/api/v1/dispatcher/tick")
        finished_page = client.get(f"/dashboard/tasks/{created['task_id']}")
        missing = client.get("/dashboard/fragments/task-detail/task_inexistente")

    assert pending_page.status_code == 200
    # El meta refresh desapareció: el refresco es por fragmento HTMX.
    assert "http-equiv" not in pending_page.text
    assert f"/dashboard/fragments/task-detail/{created['task_id']}" in pending_page.text
    assert pending_fragment.status_code == 200
    assert "task-detail-panel" in pending_fragment.text
    # Terminal: la página deja de sondear.
    assert finished_page.status_code == 200
    assert "/dashboard/fragments/task-detail/" not in finished_page.text
    assert missing.status_code == 404


def test_task_status_fragment_polls_until_terminal(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "status:fragment", "content": {"prompt": "Estado en vivo"}},
        ).json()
        queued = client.get(f"/dashboard/fragments/task-status/{created['task_id']}")
        client.post("/api/v1/dispatcher/tick")
        finished = client.get(f"/dashboard/fragments/task-status/{created['task_id']}")
        missing = client.get("/dashboard/fragments/task-status/task_inexistente")

    assert queued.status_code == 200
    assert "hx-get" in queued.text  # sigue sondeando mientras no es terminal
    assert finished.status_code == 200
    assert "hx-get" not in finished.text  # terminal: el fragmento deja de sondear
    assert "Ver resultado" in finished.text
    assert missing.status_code == 404


def test_prompt_tester_rejects_cloud_models_when_cloud_is_not_allowed(tmp_path: Path) -> None:
    """La clasificación de datos es el único mando: marcar la prueba como
    confidencial basta para que un proponente cloud sea rechazado, sin casilla
    aparte que haya que acordarse de desmarcar."""
    local_model = json.dumps({"provider": "ollama", "deployment": "bootstrap", "model": "bootstrap-single"})
    cloud_model = json.dumps({"provider": "ollama", "deployment": "cloud", "model": "remote:cloud"})
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client, "/dashboard/prompt-tester")
        response = client.post(
            "/dashboard/actions/prompt-tester",
            data={
                "action": "enqueue",
                "csrf_token": token,
                "input_mode": "prompt",
                "prompt": "Compara opciones",
                "strategy": "mixture_of_agents",
                "preset": "slow",
                "scheduling": "parallel",
                "data_classification": "confidential",
                "proposer_model_1": local_model,
                "proposer_role_1": "architect",
                "proposer_model_2": cloud_model,
                "proposer_role_2": "reviewer",
                "arbiter_model": local_model,
            },
        )
        queue = client.get("/api/v1/queue").json()

    assert response.status_code == 200
    assert "Esta clasificación de datos no permite salir de la máquina" in response.text
    assert queue["pending"] == []


def test_dispatcher_processes_single_task(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post("/api/v1/tasks", json={"idempotency_key": "test:single", "content": {"prompt": "Resume esto"}}).json()

        tick = client.post("/api/v1/dispatcher/tick")
        task = client.get(created["status_url"]).json()

        assert tick.status_code == 200
        assert tick.json()["task_id"] == created["task_id"]
        assert task["status"] == "completed"
        assert task["result"]["usage"]["invocations"] == 1
        assert "result_markdown" in task["result"]


def test_dispatcher_processes_fast_consensus(tmp_path: Path) -> None:
    payload = {
        "idempotency_key": "test:consensus",
        "content": {"prompt": "Compara dos enfoques de routing"},
        "execution": {
            "strategy": "mixture_of_agents",
            "preset": "fast",
            "max_proposers": 3,
            "selection": {"mode": "auto", "proposer_count": 3},
        },
    }
    with make_client(tmp_path) as client:
        created = client.post("/api/v1/tasks", json=payload).json()

        tick = client.post("/api/v1/dispatcher/tick")
        task = client.get(created["status_url"]).json()

        assert tick.status_code == 200
        assert task["status"] == "completed"
        assert task["result"]["consensus"]["proposers_completed"] == 3
        assert task["result"]["usage"]["invocations"] == 4
        assert task["result"]["scheduling"]["mode_used"] in {"parallel", "waves", "sequential"}
        assert Path(task["result"]["artifacts_root"]).exists()
        assert (Path(task["result"]["artifacts_root"]) / "synthesis" / "final.md").exists()


def test_slow_consensus_runs_proposers_in_parallel_but_fast_remains_serial(tmp_path: Path) -> None:
    def execute(preset: str, database_name: str) -> tuple[dict, int]:
        config = BrokerConfig(
            persistence=PersistenceConfig(database=str(tmp_path / database_name)),
            processing=ProcessingConfig(
                auto_dispatch=False,
                provider_mode="bootstrap",
                max_parallel_invocations=3,
            ),
        )
        probe = ConcurrencyProbeProvider()
        with TestClient(create_app(config)) as client:
            client.app.state.coordinator.provider = probe
            payload = {
                "idempotency_key": f"test:{preset}:parallelism",
                "content": {"prompt": "Compara tres alternativas"},
                "execution": {
                    "strategy": "mixture_of_agents",
                    "preset": preset,
                    "scheduling": "adaptive",
                    "max_proposers": 3,
                    "selection": {"mode": "auto", "proposer_count": 3},
                },
            }
            created = client.post("/api/v1/tasks", json=payload)
            assert created.status_code == 202
            task_id = created.json()["task_id"]
            client.post("/api/v1/dispatcher/tick")
            task = client.get(f"/api/v1/tasks/{task_id}").json()
        return task, probe.max_active

    slow_task, slow_parallelism = execute("slow", "broker-slow.db")
    fast_task, fast_parallelism = execute("fast", "broker-fast.db")

    assert slow_task["status"] == "completed"
    assert slow_task["result"]["consensus"]["level"] == "slow"
    assert slow_task["result"]["scheduling"]["mode_used"] == "parallel"
    assert slow_task["result"]["scheduling"]["max_parallel_invocations_launched"] == 3
    assert slow_parallelism == 3

    assert fast_task["status"] == "completed"
    assert fast_task["result"]["consensus"]["level"] == "fast"
    assert fast_task["result"]["scheduling"]["mode_used"] == "sequential"
    assert fast_parallelism == 1


def test_slow_parallel_fails_before_launch_when_capacity_is_insufficient(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-slow-capacity.db")),
        processing=ProcessingConfig(
            auto_dispatch=False,
            provider_mode="bootstrap",
            max_parallel_invocations=1,
        ),
    )
    probe = ConcurrencyProbeProvider()
    with TestClient(create_app(config)) as client:
        client.app.state.coordinator.provider = probe
        created = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "test:slow:insufficient",
                "content": {"prompt": "Compara tres alternativas"},
                "execution": {
                    "strategy": "mixture_of_agents",
                    "preset": "slow",
                    "scheduling": "parallel",
                    "max_proposers": 3,
                    "selection": {"mode": "auto", "proposer_count": 3},
                },
            },
        ).json()

        client.post("/api/v1/dispatcher/tick")
        task = client.get(created["status_url"]).json()

    assert task["status"] == "failed"
    assert task["error"]["code"] == "PARALLEL_CAPACITY_INSUFFICIENT"
    assert probe.max_active == 0


def test_slow_waves_do_not_repeat_models_after_retryable_proposer_failure(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-waves-retryable.db")),
        processing=ProcessingConfig(
            auto_dispatch=False,
            provider_mode="bootstrap",
            max_parallel_invocations=3,
        ),
    )
    provider = RetryableFirstProposerProvider()
    proposers = [
        {"provider": "ollama", "deployment": "test", "model": "m1", "role": "generalist"},
        {"provider": "ollama", "deployment": "test", "model": "m2", "role": "specialist"},
        {"provider": "ollama", "deployment": "test", "model": "m3", "role": "skeptic"},
        {"provider": "ollama", "deployment": "test", "model": "m4", "role": "analyst"},
        {"provider": "ollama", "deployment": "test", "model": "m5", "role": "reviewer"},
    ]
    with TestClient(create_app(config)) as client:
        client.app.state.coordinator.provider = provider
        created = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "waves:retryable-proposer",
                "content": {"prompt": "Compara cinco perspectivas"},
                "model_requirements": {"allowed_providers": ["ollama"]},
                "execution": {
                    "strategy": "mixture_of_agents",
                    "preset": "slow",
                    "scheduling": "adaptive",
                    "max_proposers": 5,
                    "selection": {
                        "mode": "manual",
                        "proposer_count": 5,
                        "proposers": proposers,
                        "arbiter": {"provider": "ollama", "deployment": "test", "model": "arbiter"},
                    },
                },
            },
        ).json()
        client.post("/api/v1/dispatcher/tick")
        detail = client.get(f"/api/v1/dashboard/tasks/{created['task_id']}").json()
        page = client.get(f"/dashboard/tasks/{created['task_id']}")

    # Con los checkpoints de invocación, el intento fallido de m1 también deja
    # su fila (status='failed'); las completadas siguen siendo m2..m5 sin repetir.
    invoked_proposers = [
        item["model"]
        for item in detail["invocations"]
        if item["role"] != "arbiter" and item["status"] == "completed"
    ]
    failed_proposers = [
        item["model"]
        for item in detail["invocations"]
        if item["role"] != "arbiter" and item["status"] == "failed"
    ]
    skipped = detail["result"]["skipped_proposers"]
    assert detail["task"]["status"] == "completed"
    assert invoked_proposers == ["m2", "m3", "m4", "m5"]
    assert len(invoked_proposers) == len(set(invoked_proposers))
    assert failed_proposers == ["m1"]
    assert detail["result"]["consensus"]["proposers_failed"] == 1
    assert skipped[0]["model"] == "m1"
    assert skipped[0]["role"] == "generalist"
    assert "m1" in detail["result"]["consensus"]["warnings"][0]
    assert "Modelos omitidos" in page.text
    assert "ollama/test/m1" in page.text


def test_comparison_dashboard_renders_measured_slow_overlap(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-comparison.db")),
        processing=ProcessingConfig(
            auto_dispatch=False,
            provider_mode="bootstrap",
            max_parallel_invocations=3,
        ),
    )
    with TestClient(create_app(config)) as client:
        client.app.state.coordinator.provider = TimelineProbeProvider()
        created = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "comparison:slow",
                "content": {"prompt": "Compara alternativas"},
                "execution": {
                    "strategy": "mixture_of_agents",
                    "preset": "slow",
                    "scheduling": "parallel",
                    "max_proposers": 3,
                    "selection": {"mode": "auto", "proposer_count": 3},
                },
            },
        ).json()

        client.post("/api/v1/dispatcher/tick")
        detail = client.get(f"/api/v1/dashboard/tasks/{created['task_id']}").json()
        page = client.get(f"/dashboard/comparison?task_id={created['task_id']}")

    assert detail["invocations"][0]["started_at"] is not None
    assert detail["invocations"][0]["completed_at"] is not None
    assert page.status_code == 200
    assert "Comparaci" in page.text
    assert created["task_id"] in page.text
    assert "observado" in page.text
    assert "Propuesta" not in page.text


def test_single_rejects_slow_preset(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "test:single:slow",
                "content": {"prompt": "No válido"},
                "execution": {"strategy": "single", "preset": "slow"},
            },
        )

    assert response.status_code == 422
    assert response.json()["code"] == "CONTRACT_VALIDATION_FAILED"


def test_task_without_timeout_inherits_configured_default(tmp_path: Path) -> None:
    """La petición que calla hereda el plazo del operador; la que lo fija, manda.

    Es la diferencia entre poder cambiar el plazo por defecto desde el YAML y
    tener que editar el esquema: sin esto, el default del contrato era el techo
    real de toda tarea que no lo enviara.
    """
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-default-timeout.db")),
        processing=ProcessingConfig(
            auto_dispatch=False,
            provider_mode="bootstrap",
            default_task_timeout_seconds=1800,
        ),
    )
    with TestClient(create_app(config)) as client:
        heredado = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "test:timeout:inherited",
                "content": {"prompt": "Sin plazo propio"},
                "execution": {"strategy": "single"},
            },
        ).json()
        propio = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "test:timeout:explicit",
                "content": {"prompt": "Con plazo propio"},
                "execution": {"strategy": "single", "timeout_seconds": 45},
            },
        ).json()
        repository = client.app.state.repository
        assert repository.get_task_request(heredado["task_id"]).execution.timeout_seconds == 1800
        assert repository.get_task_request(propio["task_id"]).execution.timeout_seconds == 45


def test_dashboard_config_form_updates_default_task_timeout(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-default-timeout-form.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    updated = _build_dashboard_config(
        config,
        {
            "task_timeout_seconds": "3000",
            "default_task_timeout_seconds": "2400",
            "queue_max_size": "1000",
        },
    )
    assert updated.processing.default_task_timeout_seconds == 2400
    # Un formulario sin el campo conserva el valor guardado: el guard de
    # presencia es lo que impide que un POST parcial lo baje al mínimo.
    intacto = _build_dashboard_config(
        updated, {"task_timeout_seconds": "3000", "queue_max_size": "1000"}
    )
    assert intacto.processing.default_task_timeout_seconds == 2400


def test_execution_timeout_cancels_provider_and_persists_typed_error(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-timeout.db")),
        processing=ProcessingConfig(
            auto_dispatch=False,
            provider_mode="bootstrap",
            task_timeout_seconds=10,
        ),
    )
    probe = TimeoutProbeProvider()
    with TestClient(create_app(config)) as client:
        client.app.state.coordinator.provider = probe
        created = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "test:task:timeout",
                "content": {"prompt": "Tarea lenta"},
                "execution": {"strategy": "single", "timeout_seconds": 1},
            },
        ).json()

        client.post("/api/v1/dispatcher/tick")
        task = client.get(created["status_url"]).json()

    assert task["status"] == "failed"
    assert task["error"]["code"] == "TASK_TIMEOUT"
    assert task["progress"]["timeout_seconds"] == 1
    assert probe.cancelled


def test_context_limit_error_json_explains_prompt_exceeds_model_window(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-context-error.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config)) as client:
        client.app.state.coordinator.provider = PromptTooLargeProvider()
        created = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "test:context:prompt-too-large",
                "content": {"prompt": "Prompt enorme"},
            },
        ).json()

        client.post("/api/v1/dispatcher/tick")
        task = client.get(created["status_url"]).json()

    assert task["status"] == "failed"
    assert task["error"]["code"] == "CONTEXT_LIMIT_EXCEEDED"
    assert task["error"]["details"]["reason"] == "prompt_context_exceeded"
    assert task["error"]["details"]["prompt_tokens_estimate"] == 1200
    assert task["error"]["details"]["context_window"] == 1000
    assert task["error"]["details"]["max_output_tokens_allowed"] == 0
    assert task["error"]["stage"] == "generating"
    # Con failover en single se prueban el elegido y sus dos relevos; el error
    # final es el del último, que tampoco cabía.
    assert task["error"]["model"] == "bootstrap-3"


def test_standard_consensus_fails_until_phase_c(tmp_path: Path) -> None:
    payload = {
        "idempotency_key": "test:standard",
        "content": {"prompt": "Analiza con rúbrica"},
        "execution": {
            "strategy": "mixture_of_agents",
            "preset": "standard",
            "selection": {"mode": "auto", "proposer_count": 3},
        },
    }
    with make_client(tmp_path) as client:
        created = client.post("/api/v1/tasks", json=payload).json()

        client.post("/api/v1/dispatcher/tick")
        task = client.get(created["status_url"]).json()

        assert task["status"] == "failed"
        assert task["error"]["code"] == "CONSENSUS_PRESET_NOT_IMPLEMENTED"


def test_create_is_idempotent_and_conflicting_payload_returns_409(tmp_path: Path) -> None:
    payload = {"idempotency_key": "idem:same", "request_id": "local-1", "content": {"prompt": "Hola"}}
    with make_client(tmp_path) as client:
        first = client.post("/api/v1/tasks", json=payload)
        replay = client.post("/api/v1/tasks", json=payload)
        conflict = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "idem:same", "request_id": "local-1", "content": {"prompt": "Otro"}},
        )

        assert first.status_code == 202
        assert replay.status_code == 200
        assert replay.json()["task_id"] == first.json()["task_id"]
        assert conflict.status_code == 409
        assert len(client.get("/api/v1/queue").json()["pending"]) == 1


def test_background_dispatcher_consumes_queue_without_tick(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker-auto.db")),
        processing=ProcessingConfig(auto_dispatch=True, dispatcher_interval_seconds=0.01, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config)) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "auto:single", "content": {"prompt": "Procesa automáticamente"}},
        ).json()
        deadline = time.monotonic() + 2
        task = client.get(created["status_url"]).json()
        while task["status"] not in {"completed", "failed", "cancelled"} and time.monotonic() < deadline:
            time.sleep(0.01)
            task = client.get(created["status_url"]).json()

        assert task["status"] == "completed"
        assert task["result"]["result_markdown"]


def test_idempotency_survives_broker_restart(tmp_path: Path) -> None:
    database = tmp_path / "broker-restart.db"
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(database)),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    payload = {"idempotency_key": "restart:same", "content": {"prompt": "No duplicar"}}
    with TestClient(create_app(config)) as first_client:
        first = first_client.post("/api/v1/tasks", json=payload)
        assert first.status_code == 202
        task_id = first.json()["task_id"]

    with TestClient(create_app(config)) as restarted_client:
        replay = restarted_client.post("/api/v1/tasks", json=payload)
        assert replay.status_code == 200
        assert replay.json()["task_id"] == task_id
        assert len(restarted_client.get("/api/v1/queue").json()["pending"]) == 1


def test_claim_is_atomic_and_never_activates_second_workflow(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        for ordinal in (1, 2):
            response = client.post(
                "/api/v1/tasks",
                json={"idempotency_key": f"claim:{ordinal}", "content": {"prompt": f"Tarea {ordinal}"}},
            )
            assert response.status_code == 202
        repository = client.app.state.repository
        first = repository.claim_next_queued_task_id()
        second = repository.claim_next_queued_task_id()
        queue = client.get("/api/v1/queue").json()

        assert first is not None
        assert second is None
        assert len(queue["active"]) == 1
        assert len(queue["pending"]) == 1


def test_recovery_respects_max_task_attempts(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        for ordinal in (1, 2):
            response = client.post(
                "/api/v1/tasks",
                json={"idempotency_key": f"recover:{ordinal}", "content": {"prompt": f"Tarea {ordinal}"}},
            )
            assert response.status_code == 202
        repository = client.app.state.repository
        db = client.app.state.db
        queue = client.get("/api/v1/queue").json()
        fresh_id = queue["pending"][0]["task_id"]
        exhausted_id = queue["pending"][1]["task_id"]
        db.execute("UPDATE tasks SET status = 'generating', attempt = 0 WHERE id = ?", (fresh_id,))
        db.execute("UPDATE tasks SET status = 'proposing', attempt = 2 WHERE id = ?", (exhausted_id,))

        recovered = repository.recover_interrupted_tasks(max_attempts=3)

        assert recovered == 1
        fresh = client.get(f"/api/v1/tasks/{fresh_id}").json()
        exhausted = client.get(f"/api/v1/tasks/{exhausted_id}").json()
        assert fresh["status"] == "queued"
        assert exhausted["status"] == "failed"
        assert exhausted["error"]["code"] == "TASK_RETRY_LIMIT_EXCEEDED"
        assert exhausted["error"]["retryable"] is False


def test_recovery_distinguishes_local_and_remote_in_flight_calls(tmp_path: Path) -> None:
    from app.schemas import ModelReference

    with make_client(tmp_path) as client:
        for ordinal in (1, 2):
            response = client.post(
                "/api/v1/tasks",
                json={"idempotency_key": f"crash:{ordinal}", "content": {"prompt": f"Tarea {ordinal}"}},
            )
            assert response.status_code == 202
        repository = client.app.state.repository
        db = client.app.state.db
        queue = client.get("/api/v1/queue").json()
        local_id = queue["pending"][0]["task_id"]
        remote_id = queue["pending"][1]["task_id"]
        # Simula un crash con una llamada en vuelo en cada tarea: el checkpoint
        # 'started' existe pero nunca llegó la respuesta.
        db.execute("UPDATE tasks SET status = 'generating' WHERE id = ?", (local_id,))
        db.execute("UPDATE tasks SET status = 'proposing' WHERE id = ?", (remote_id,))
        local_inv = repository.start_invocation(
            local_id, None, "single", ModelReference(provider="ollama", deployment="local", model="llama3"), "prose",
        )
        remote_inv = repository.start_invocation(
            remote_id, None, "proposer", ModelReference(provider="nvidia", deployment="api", model="yi-large"), "prose",
        )

        recovered = repository.recover_interrupted_tasks(max_attempts=3)

        # Solo la tarea con llamada local en vuelo se reintenta: repetirla
        # cuesta cómputo, no dinero.
        assert recovered == 1
        assert client.get(f"/api/v1/tasks/{local_id}").json()["status"] == "queued"
        # La llamada remota pudo facturarse: la tarea no se reintenta sola.
        remote_task = client.get(f"/api/v1/tasks/{remote_id}").json()
        assert remote_task["status"] == "failed"
        assert remote_task["error"]["code"] == "RECOVERY_AMBIGUOUS_REMOTE_CALL"
        assert remote_task["error"]["retryable"] is False
        assert "nvidia/api/yi-large" in remote_task["error"]["ambiguous_invocations"]
        # Ambas invocaciones en vuelo quedaron marcadas como ambiguas.
        for invocation_id in (local_inv, remote_inv):
            row = db.query_one("SELECT status FROM model_invocations WHERE id = ?", (invocation_id,))
            assert row["status"] == "ambiguous"


def test_consensus_stages_record_checkpoints(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={
                "idempotency_key": "stages:checkpoints",
                "content": {"prompt": "Consenso"},
                "execution": {"strategy": "mixture_of_agents", "preset": "fast"},
            },
        ).json()
        client.post("/api/v1/dispatcher/tick")

        db = client.app.state.db
        rows = db.query_all(
            "SELECT stage_type, status, attempts FROM stages WHERE task_id = ? ORDER BY ordinal",
            (created["task_id"],),
        )
        # Las etapas dejan de ser filas inertes: avanzan con el run y cada
        # 'running' incrementa attempts.
        assert [(row["stage_type"], row["status"]) for row in rows] == [
            ("resource_planning", "completed"),
            ("proposing", "completed"),
            ("synthesizing", "completed"),
        ]
        assert all(row["attempts"] == 1 for row in rows)
        invocations = db.query_all(
            "SELECT status, started_at, completed_at FROM model_invocations WHERE task_id = ?",
            (created["task_id"],),
        )
        assert invocations
        assert all(
            row["status"] == "completed" and row["started_at"] and row["completed_at"]
            for row in invocations
        )


def test_dashboard_actions_require_admin_token_when_configured(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_BROKER_ADMIN_TOKEN", "secreto-admin")
    with make_client(tmp_path) as client:
        anonymous = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "admin:cancel", "content": {"prompt": "Tarea"}},
        )
        assert anonymous.status_code == 403
        assert anonymous.json()["detail"] == "ADMIN_AUTH_REQUIRED"

        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "admin:cancel", "content": {"prompt": "Tarea"}},
            headers={"X-Admin-Token": "secreto-admin"},
        )
        assert created.status_code == 202
        task_id = created.json()["task_id"]
        token = dashboard_csrf(client)

        denied = client.post(
            f"/dashboard/actions/tasks/{task_id}/cancel",
            headers={"X-CSRF-Token": token},
        )
        assert denied.status_code == 403
        assert denied.json()["detail"] == "ADMIN_AUTH_REQUIRED"

        bad_login = client.post(
            "/dashboard/actions/login",
            data={"csrf_token": token, "admin_token": "incorrecto"},
        )
        assert bad_login.status_code == 403

        good_login = client.post(
            "/dashboard/actions/login",
            data={"csrf_token": token, "admin_token": "secreto-admin"},
            follow_redirects=False,
        )
        assert good_login.status_code == 303
        assert "ai_broker_dashboard_admin" in good_login.cookies

        allowed = client.post(
            f"/dashboard/actions/tasks/{task_id}/cancel",
            headers={"X-CSRF-Token": token},
        )
        assert allowed.status_code == 204
        # La lectura del estado también exige credencial: incluye result/progress.
        state = client.get(f"/api/v1/tasks/{task_id}", headers={"X-Admin-Token": "secreto-admin"})
        assert state.json()["status"] == "cancelled"


def test_dashboard_actions_accept_admin_token_header(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_BROKER_ADMIN_TOKEN", "secreto-admin")
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "admin:header", "content": {"prompt": "Tarea"}},
            headers={"X-Admin-Token": "secreto-admin"},
        )
        task_id = created.json()["task_id"]

        api_denied = client.patch("/api/v1/queue", json={"task_ids": [task_id]})
        assert api_denied.status_code == 403

        api_allowed = client.patch(
            "/api/v1/queue",
            json={"task_ids": [task_id]},
            headers={"X-Admin-Token": "secreto-admin"},
        )
        assert api_allowed.status_code == 200
        token = dashboard_csrf(client)
        allowed = client.post(
            f"/dashboard/actions/tasks/{task_id}/cancel",
            headers={"X-CSRF-Token": token, "X-Admin-Token": "secreto-admin"},
        )
        assert allowed.status_code == 204


def _fresh_keyring(monkeypatch, fake_get_password) -> None:
    """Limpia la caché del token y sustituye el backend de credenciales."""
    import keyring

    from app import admin_auth

    admin_auth._keyring_cache.clear()
    monkeypatch.setattr(keyring, "get_password", fake_get_password)


def test_sensitive_reads_require_admin_token_when_configured(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_BROKER_ADMIN_TOKEN", "secreto-admin")
    with make_client(tmp_path) as client:
        admin = {"X-Admin-Token": "secreto-admin"}
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "admin:reads", "content": {"prompt": "Contenido privado"}},
            headers=admin,
        )
        task_id = created.json()["task_id"]

        # Lecturas con prompts/resultados: cerradas sin credencial.
        assert client.get(f"/api/v1/tasks/{task_id}").status_code == 403
        assert client.get("/api/v1/dashboard/tasks").status_code == 403
        assert client.get(f"/api/v1/dashboard/tasks/{task_id}").status_code == 403
        # Con credencial siguen funcionando.
        assert client.get(f"/api/v1/tasks/{task_id}", headers=admin).status_code == 200
        assert client.get("/api/v1/dashboard/tasks", headers=admin).status_code == 200
        assert client.get(f"/api/v1/dashboard/tasks/{task_id}", headers=admin).status_code == 200
        # La cola solo expone ids/estados (sin contenido): sigue abierta.
        assert client.get("/api/v1/queue").status_code == 200

        # Las páginas del panel redirigen al login; los fragmentos responden 403.
        page = client.get("/dashboard", follow_redirects=False)
        assert page.status_code == 303
        assert page.headers["location"] == "/dashboard/login"
        assert client.get("/dashboard/login").status_code == 200
        assert client.get("/dashboard/fragments/active").status_code == 403
        assert client.get(f"/dashboard/tasks/{task_id}", follow_redirects=False).status_code == 303
        # Con la cabecera admin las vistas cargan.
        assert client.get("/dashboard", headers=admin).status_code == 200


def test_startup_refuses_lan_exposure_without_admin_token(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_BROKER_ADMIN_TOKEN", raising=False)
    config = BrokerConfig(
        server=ServerConfig(host="0.0.0.0"),
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )

    # Sin token (keyring responde pero no hay credencial guardada): no arranca.
    _fresh_keyring(monkeypatch, lambda service, username: None)
    with pytest.raises(RuntimeError, match="sin token admin"):
        create_app(config)

    # Backend de credenciales roto: tampoco arranca (no verificable != sin token).
    def broken_backend(service, username):
        raise RuntimeError("keyring roto")

    _fresh_keyring(monkeypatch, broken_backend)
    with pytest.raises(RuntimeError, match="backend de credenciales"):
        create_app(config)

    # Con token por variable de entorno arranca con normalidad.
    monkeypatch.setenv("AI_BROKER_ADMIN_TOKEN", "secreto")
    with TestClient(create_app(config)) as client:
        assert client.get("/health/live").status_code == 200

    # Opt-out explícito: arranca sin token (queda solo el warning de exposición).
    monkeypatch.delenv("AI_BROKER_ADMIN_TOKEN", raising=False)
    _fresh_keyring(monkeypatch, lambda service, username: None)
    exposed = BrokerConfig(
        server=ServerConfig(host="0.0.0.0", allow_unauthenticated_lan=True),
        persistence=PersistenceConfig(database=str(tmp_path / "optout.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
    )
    with TestClient(create_app(exposed)) as client:
        assert client.get("/health/live").status_code == 200


def test_admin_verification_fails_closed_when_keyring_breaks(monkeypatch) -> None:
    from fastapi import HTTPException

    from app.admin_auth import verify_admin_access

    monkeypatch.delenv("AI_BROKER_ADMIN_TOKEN", raising=False)

    def broken_backend(service, username):
        raise RuntimeError("keyring roto")

    _fresh_keyring(monkeypatch, broken_backend)

    # Fuera de loopback un keyring roto deniega el acceso (503), no lo abre.
    exposed = BrokerConfig(server=ServerConfig(host="0.0.0.0", allow_unauthenticated_lan=False))
    with pytest.raises(HTTPException) as raised:
        verify_admin_access(None, exposed)
    assert raised.value.status_code == 503
    assert raised.value.detail == "ADMIN_AUTH_BACKEND_UNAVAILABLE"

    # En loopback se degrada a "sin token": la API solo es alcanzable localmente.
    _fresh_keyring(monkeypatch, broken_backend)
    verify_admin_access(None, BrokerConfig())


def test_health_reports_dispatcher_state(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=True, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config)) as client:
        healthy = client.get("/health").json()
        assert healthy["dependencies"]["dispatcher"]["status"] == "healthy"

        # Simula la muerte del bucle: el estado global debe pasar a degraded.
        task = client.app.state.dispatcher_task
        task.get_loop().call_soon_threadsafe(task.cancel)
        for _ in range(50):
            report = client.get("/health").json()
            if report["dependencies"]["dispatcher"]["status"] == "unavailable":
                break
        else:
            raise AssertionError("dispatcher dependency never became unavailable")
        assert report["status"] == "degraded"
        client.app.state.dispatcher_task = None


def test_health_omits_dispatcher_when_auto_dispatch_disabled(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        report = client.get("/health").json()
        assert "dispatcher" not in report["dependencies"]


def test_ready_returns_503_when_dispatcher_stops(tmp_path: Path) -> None:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=True, provider_mode="bootstrap"),
    )
    with TestClient(create_app(config)) as client:
        ready = client.get("/health/ready")
        assert ready.status_code == 200

        # Con el bucle de despacho muerto el servicio acepta tareas que nadie
        # despachará: /health/ready debe dejar de responder 200.
        task = client.app.state.dispatcher_task
        task.get_loop().call_soon_threadsafe(task.cancel)
        for _ in range(50):
            not_ready = client.get("/health/ready")
            if not_ready.status_code == 503:
                break
        else:
            raise AssertionError("/health/ready never returned 503 after dispatcher death")
        assert not_ready.json()["dependencies"]["dispatcher"]["status"] == "unavailable"
        client.app.state.dispatcher_task = None


def test_health_reports_disk_dependency(tmp_path: Path) -> None:
    from app.config import HealthConfig

    # Umbral 0: el resultado no depende del espacio libre real de la máquina
    # (con el umbral por defecto de 10 GB, un disco casi lleno daba degraded).
    healthy_config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        health=HealthConfig(disk_free_alert_gb=0),
    )
    with TestClient(create_app(healthy_config)) as client:
        report = client.get("/health").json()
        assert report["dependencies"]["disk"]["status"] == "healthy"

    # Con un umbral imposible (1 PB libre) el mismo volumen pasa a degraded.
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "alert.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        health=HealthConfig(disk_free_alert_gb=1_000_000),
    )
    with TestClient(create_app(config)) as client:
        report = client.get("/health").json()
        assert report["dependencies"]["disk"]["status"] == "degraded"
        assert report["status"] == "degraded"
        # El disco degradado no tumba la readiness: solo sqlite o dispatcher.
        assert client.get("/health/ready").status_code == 200


def test_zero_cost_cloud_providers_detection() -> None:
    from app.config import DeepSeekConfig, OpenAICompatibleProviderConfig, ProvidersConfig
    from app.startup import zero_cost_cloud_providers

    config = BrokerConfig(
        providers=ProvidersConfig(
            deepseek=DeepSeekConfig(enabled=True),
            custom=[
                OpenAICompatibleProviderConfig(
                    id="nvidia", enabled=True, base_url="https://example", deployment="cloud"
                ),
                OpenAICompatibleProviderConfig(
                    id="paid", enabled=True, base_url="https://example", deployment="cloud",
                    input_cost_per_million=0.5,
                ),
                OpenAICompatibleProviderConfig(
                    id="lmstudio", enabled=True, base_url="http://localhost:1234", deployment="local"
                ),
            ],
        )
    )
    assert zero_cost_cloud_providers(config) == ["deepseek", "nvidia"]

    config.providers.deepseek.input_cost_per_million = 0.27
    assert zero_cost_cloud_providers(config) == ["nvidia"]


def test_database_rejects_execute_inside_transaction(tmp_path: Path) -> None:
    from app.db import Database

    db = Database(tmp_path / "guard.db")
    db.init_schema()
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.execute("INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (NULL, 'x', '{}', 'now')")
    with pytest.raises(RuntimeError):
        with db.transaction():
            with db.transaction():
                pass
    # Tras el fallo, la conexión queda utilizable y sin transacción colgada.
    db.execute("INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (NULL, 'ok', '{}', 'now')")
    assert db.query_one("SELECT COUNT(*) AS n FROM events")["n"] == 1
    db.close()


def test_prune_terminal_task_events(tmp_path: Path) -> None:
    from app.db import Database, dumps_json
    from app.maintenance import prune_terminal_task_events

    db = Database(tmp_path / "prune.db")
    db.init_schema()
    old, recent = "2024-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"
    for task_id, status, stamp in (
        ("t-old-done", "completed", old),
        ("t-old-live", "queued", old),
        ("t-new-done", "completed", recent),
    ):
        db.execute(
            "INSERT INTO tasks(id, request_json, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, dumps_json({}), status, stamp, stamp),
        )
        db.execute(
            "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, 'x', '{}', ?)",
            (task_id, stamp),
        )
    # El prompt comprimido debe durar lo que la tarea: exento de la poda.
    db.execute(
        "INSERT INTO events(task_id, event_type, payload_json, created_at) VALUES (?, 'prompt.compressed', '{}', ?)",
        ("t-old-done", old),
    )

    assert prune_terminal_task_events(db, older_than_days=30) == 1
    remaining = {
        (row["task_id"], row["event_type"])
        for row in db.query_all("SELECT task_id, event_type FROM events")
    }
    # Solo cae el evento de progreso de la tarea terminal antigua; la viva, la
    # reciente y el prompt comprimido de la antigua se conservan.
    assert remaining == {
        ("t-old-live", "x"),
        ("t-new-done", "x"),
        ("t-old-done", "prompt.compressed"),
    }
    assert prune_terminal_task_events(db, older_than_days=0) == 0
    db.close()


def test_default_timeouts_are_coherent_out_of_the_box() -> None:
    """El techo de fábrica deja alcanzable el plazo de fábrica.

    Con el techo por debajo, default_task_timeout_seconds sería decorativo:
    subirlo no cambiaría nada y el broker mataría la tarea antes.
    """
    processing = BrokerConfig().processing
    assert processing.task_timeout_seconds >= processing.default_task_timeout_seconds
    assert not timeout_coherence_warnings(BrokerConfig())


def test_timeout_coherence_warnings_name_the_knob_that_cuts_first() -> None:
    from app.config import OllamaConfig, OpenAICompatibleProviderConfig, ProvidersConfig

    techo_bajo = BrokerConfig(
        processing=ProcessingConfig(task_timeout_seconds=300, default_task_timeout_seconds=2400),
        providers=ProvidersConfig(ollama=OllamaConfig(enabled=False)),
    )
    avisos = timeout_coherence_warnings(techo_bajo)
    assert len(avisos) == 1
    assert "default_task_timeout_seconds=2400" in avisos[0]
    assert "task_timeout_seconds=300" in avisos[0]

    proveedor_corto = BrokerConfig(
        processing=ProcessingConfig(task_timeout_seconds=3000, default_task_timeout_seconds=2400),
        providers=ProvidersConfig(
            ollama=OllamaConfig(enabled=False),
            custom=[
                OpenAICompatibleProviderConfig(
                    id="lmstudio", enabled=True, base_url="http://localhost:1234",
                    deployment="local", timeout_seconds=300.0,
                ),
                # Cloud: no se compara. Una espera de 40 minutos contra un
                # servicio remoto no es un modelo cargando desde disco.
                OpenAICompatibleProviderConfig(
                    id="nvidia", enabled=True, base_url="https://example",
                    deployment="cloud", timeout_seconds=60.0,
                ),
            ],
        ),
    )
    avisos = timeout_coherence_warnings(proveedor_corto)
    assert len(avisos) == 1
    assert "providers.custom[lmstudio].timeout_seconds=300 s" in avisos[0]


def test_vram_budget_mismatch_detection() -> None:
    from app.startup import vram_budget_mismatch

    assert vram_budget_mismatch(64.0, 8.0) is not None
    assert vram_budget_mismatch(10.0, 8.0) is None
    assert vram_budget_mismatch(64.0, None) is None
    assert vram_budget_mismatch(64.0, 64.0) is None


def test_save_config_is_atomic_and_keeps_backup(tmp_path: Path) -> None:
    from app.config import save_config

    target = tmp_path / "broker_config.yaml"
    first = BrokerConfig()
    save_config(first, target)
    assert target.exists()
    assert not (tmp_path / "broker_config.yaml.tmp").exists()

    second = BrokerConfig(server=ServerConfig(port=9999))
    save_config(second, target)
    backup = tmp_path / "broker_config.yaml.bak"
    assert backup.exists()
    assert load_config(target).server.port == 9999
    # El .bak conserva la versión anterior íntegra y parseable.
    assert load_config(backup).server.port == 8765


def test_server_config_rejects_multiple_workers() -> None:
    with pytest.raises(ValueError):
        ServerConfig(workers=2)
    assert ServerConfig(workers=1).workers == 1


def test_admin_cookie_expires_server_side(tmp_path: Path, monkeypatch) -> None:
    from app.admin_auth import ADMIN_SESSION_SECONDS, admin_cookie_value

    monkeypatch.setenv("AI_BROKER_ADMIN_TOKEN", "secreto-admin")
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/v1/tasks",
            json={"idempotency_key": "admin:expiry", "content": {"prompt": "Tarea"}},
            headers={"X-Admin-Token": "secreto-admin"},
        )
        task_id = created.json()["task_id"]
        token = dashboard_csrf(client)

        stale = admin_cookie_value("secreto-admin", timestamp=time.time() - ADMIN_SESSION_SECONDS - 60)
        client.cookies.set("ai_broker_dashboard_admin", stale)
        expired = client.post(
            f"/dashboard/actions/tasks/{task_id}/cancel",
            headers={"X-CSRF-Token": token},
        )
        assert expired.status_code == 403

        fresh = admin_cookie_value("secreto-admin")
        client.cookies.set("ai_broker_dashboard_admin", fresh)
        allowed = client.post(
            f"/dashboard/actions/tasks/{task_id}/cancel",
            headers={"X-CSRF-Token": token},
        )
        assert allowed.status_code == 204


def test_admin_login_rate_limited_after_repeated_failures(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_BROKER_ADMIN_TOKEN", "secreto-admin")
    with make_client(tmp_path) as client:
        token = dashboard_csrf(client)
        for _ in range(5):
            attempt = client.post(
                "/dashboard/actions/login",
                data={"csrf_token": token, "admin_token": "incorrecto"},
            )
            assert attempt.status_code == 403
        blocked = client.post(
            "/dashboard/actions/login",
            data={"csrf_token": token, "admin_token": "incorrecto"},
        )
        assert blocked.status_code == 429
        # Incluso con el token correcto sigue bloqueado hasta que pase el backoff.
        still_blocked = client.post(
            "/dashboard/actions/login",
            data={"csrf_token": token, "admin_token": "secreto-admin"},
        )
        assert still_blocked.status_code == 429


def test_single_strategy_retries_transient_provider_errors(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        provider = client.app.state.provider
        original_propose = provider.propose
        calls = {"count": 0}

        async def flaky_propose(request, model, ordinal):
            calls["count"] += 1
            if calls["count"] == 1:
                raise providers_module.ProviderError("PROVIDER_UNAVAILABLE", "blip transitorio", retryable=True)
            return await original_propose(request, model, ordinal)

        provider.propose = flaky_propose
        try:
            created = client.post(
                "/api/v1/tasks",
                json={"idempotency_key": "retry:single", "content": {"prompt": "Hola"}},
            )
            task_id = created.json()["task_id"]
            client.post("/api/v1/dispatcher/tick")
            final = client.get(f"/api/v1/tasks/{task_id}").json()
            assert final["status"] == "completed"
            assert calls["count"] == 2
        finally:
            provider.propose = original_propose


def test_single_strategy_does_not_retry_permanent_errors(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        provider = client.app.state.provider
        original_propose = provider.propose
        calls: list[str] = []

        async def broken_propose(request, model, ordinal):
            calls.append(model.model)
            raise providers_module.ProviderError("MODEL_UNAVAILABLE", "no existe", retryable=False)

        provider.propose = broken_propose
        try:
            created = client.post(
                "/api/v1/tasks",
                json={"idempotency_key": "retry:permanent", "content": {"prompt": "Hola"}},
            )
            task_id = created.json()["task_id"]
            client.post("/api/v1/dispatcher/tick")
            final = client.get(f"/api/v1/tasks/{task_id}").json()
            assert final["status"] == "failed"
            # Un error permanente no se reintenta en el mismo modelo; sí se
            # pasa a los relevos (failover), cada uno una sola vez.
            assert len(calls) == len(set(calls)) == 3
        finally:
            provider.propose = original_propose


def test_consensus_completes_even_if_artifact_writes_fail(tmp_path: Path) -> None:
    payload = {
        "idempotency_key": "artifacts:fail",
        "content": {"prompt": "Compara dos enfoques"},
        "execution": {
            "strategy": "mixture_of_agents",
            "preset": "fast",
            "max_proposers": 3,
            "selection": {"mode": "auto", "proposer_count": 3},
        },
    }
    with make_client(tmp_path) as client:
        coordinator = client.app.state.coordinator

        def broken_write(*args, **kwargs):
            raise OSError("disco lleno")

        coordinator.artifacts.write_markdown = broken_write  # type: ignore[method-assign]
        coordinator.artifacts.write_text = broken_write  # type: ignore[method-assign]

        created = client.post("/api/v1/tasks", json=payload).json()
        client.post("/api/v1/dispatcher/tick")
        task = client.get(created["status_url"]).json()

        # La inferencia ya está pagada: el resultado se persiste en BD aunque el disco falle.
        assert task["status"] == "completed"
        assert task["result"]["result_markdown"]
        assert task["result"]["consensus"]["proposers_completed"] == 3


def test_prune_terminal_task_artifacts(tmp_path: Path) -> None:
    from app.db import Database, dumps_json
    from app.maintenance import prune_terminal_task_artifacts

    db = Database(tmp_path / "artifacts.db")
    db.init_schema()
    artifacts_root = tmp_path / "tasks"
    old_file = artifacts_root / "t-old" / "final.md"
    old_file.parent.mkdir(parents=True)
    old_file.write_text("resultado", encoding="utf-8")

    old = "2024-01-01T00:00:00+00:00"
    db.execute(
        "INSERT INTO tasks(id, request_json, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        ("t-old", dumps_json({}), "completed", old, old),
    )
    db.execute(
        "INSERT INTO artifacts(id, task_id, artifact_type, path, sha256, size_bytes, created_at) "
        "VALUES ('a1', 't-old', 'final_output', ?, 'x', 9, ?)",
        (str(old_file), old),
    )

    assert prune_terminal_task_artifacts(db, artifacts_root, older_than_days=30) == 1
    assert not old_file.exists()
    assert db.query_one("SELECT COUNT(*) AS n FROM artifacts")["n"] == 0
    assert prune_terminal_task_artifacts(db, artifacts_root, older_than_days=0) == 0
    db.close()


def test_config_page_offers_an_api_key_field_without_ever_echoing_the_secret(tmp_path: Path) -> None:
    """La clave se teclea en el panel, se guarda en el llavero y no vuelve al
    navegador: el campo se pinta vacío y la página solo dice de dónde sale."""
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="unsloth",
                    enabled=True,
                    base_url="http://127.0.0.1:8888/v1",
                    api_key_env=None,
                    sync_models=True,
                ),
            ]
        ),
    )
    # Solo la ranura del proveedor: devolver algo para cualquier consulta
    # también le daría token de admin al panel y la página iría al login.
    def stored(service: str, username: str) -> str | None:
        return "sk-unsloth-secretisima" if (service, username) == ("ai-broker", "unsloth_api_key") else None

    with patch("keyring.get_password", side_effect=stored):
        with TestClient(create_app(config, config_path=tmp_path / "broker_config.yaml")) as client:
            page = client.get("/dashboard/config").text

    assert 'name="custom_provider_1_api_key"' in page
    assert 'type="password"' in page
    assert "sk-unsloth-secretisima" not in page
    # Hay clave guardada: se dice dónde está y se ofrece borrarla.
    assert "ai-broker/unsloth_api_key" in page
    assert 'name="custom_provider_1_api_key_clear"' in page
    # La tarjeta vacía del alta no puede anunciar una credencial que no existe.
    assert 'name="custom_provider_2_api_key_clear"' not in page
