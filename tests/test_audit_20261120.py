"""Regresiones de la auditoría integral del 2026-11-20.

Cada test lleva el ID del registro (docs/Auditoria 20261120/REGISTRO.md) y
reproduce el fallo tal como se observó, no la implementación del arreglo.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import (
    BrokerConfig,
    IngestionConfig,
    LoggingConfig,
    OllamaConfig,
    PersistenceConfig,
    ProcessingConfig,
    ProvidersConfig,
)
from app.dashboard_filters import STATUS_LABELS, pretty_json, register_filters
from app.ingestion.service import FileBusy
from app.main import create_app
from app.residency import build_report, ollama_log_applies
from app.schemas import TaskCreateRequest, TaskStatus


def make_client(tmp_path: Path, **ingestion) -> TestClient:
    config = BrokerConfig(
        persistence=PersistenceConfig(database=str(tmp_path / "broker.db")),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        logging=LoggingConfig(directory=str(tmp_path / "logs")),
        ingestion=IngestionConfig(
            storage_dir=str(tmp_path / "files"), isolate_conversions=False, **ingestion,
        ),
    )
    return TestClient(create_app(config, config_path=tmp_path / "broker_config.yaml"))


def csrf(client: TestClient) -> str:
    assert client.get("/dashboard").status_code == 200
    token = client.cookies.get("ai_broker_dashboard_csrf")
    assert token
    return token


def task(key: str, prompt: str = "Hola", **extra) -> dict:
    return {"idempotency_key": key, "content": {"prompt": prompt, **extra.pop("content", {})}, **extra}


def upload_ready(client: TestClient, name: str, body: bytes) -> str:
    created = client.post("/api/v1/files", files={"file": (name, body)})
    assert created.status_code == 202, created.text
    file_id = created.json()["file_id"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        client.post("/api/v1/dispatcher/ingestion/tick")
        state = client.get(f"/api/v1/files/{file_id}").json()
        if state["status"] in {"ready", "failed"}:
            assert state["status"] == "ready", state
            return file_id
        time.sleep(0.05)
    raise AssertionError("conversión sin terminar")


# --- D-01: JSON mostrado con escapes \\uXXXX -----------------------------------

def test_d01_prompt_tester_preview_shows_accents_not_escapes(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        token = csrf(client)
        model = client.get("/dashboard/prompt-tester")
        assert model.status_code == 200
        response = client.post("/dashboard/actions/prompt-tester", data={
            "csrf_token": token, "action": "validate", "input_mode": "prompt",
            "prompt": "¿Qué es una cola durable?", "strategy": "single",
            "single_model": '{"provider":"ollama","deployment":"bootstrap","model":"bootstrap-single"}',
            "temperature": "0.3", "max_output_tokens": "100", "timeout_seconds": "60",
            "output_format": "markdown", "data_classification": "internal", "priority": "100",
        })
        assert response.status_code == 200
        assert "¿Qué es una cola durable?" in response.text
        assert "\\u00bf" not in response.text and "\\u00e9" not in response.text


def test_d01_pretty_json_keeps_text_and_escapes_html_through_autoescape() -> None:
    from jinja2 import Environment

    env = Environment(autoescape=True)
    register_filters(env)
    rendered = env.from_string("{{ v | pretty_json }}").render(v={"p": "año <b>"})
    assert "año" in rendered
    assert "<b>" not in rendered and "&lt;b&gt;" in rendered
    assert pretty_json({"a": "é"}, None) == '{"a": "é"}'


# --- D-02: estados sin etiqueta en el panel ----------------------------------

def test_d02_every_task_status_has_a_spanish_label() -> None:
    missing = [status.value for status in TaskStatus if status.value not in STATUS_LABELS]
    assert missing == []


# --- D-03: la repetición idempotente decía `queued` ---------------------------

def test_d03_idempotent_replay_reports_the_real_status(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        first = client.post("/api/v1/tasks", json=task("audit:replay"))
        assert first.status_code == 202 and first.json()["status"] == "queued"
        task_id = first.json()["task_id"]
        client.delete(f"/api/v1/tasks/{task_id}")
        replay = client.post("/api/v1/tasks", json=task("audit:replay"))
        assert replay.status_code == 200
        assert replay.json()["task_id"] == task_id
        assert replay.json()["status"] == "cancelled"
        assert client.get(f"/api/v1/tasks/{task_id}").json()["status"] == "cancelled"


# --- D-04 / D-05: prompt en blanco y versión de contrato en el 422 ------------

@pytest.mark.parametrize("prompt", ["   ", "\n\t "])
def test_d04_whitespace_only_prompt_is_rejected_before_queueing(tmp_path: Path, prompt: str) -> None:
    with make_client(tmp_path) as client:
        response = client.post("/api/v1/tasks", json=task("audit:blank", prompt))
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "CONTRACT_VALIDATION_FAILED"
        assert body["fields"][0]["loc"] == ["body", "content", "prompt"]
        assert client.get("/api/v1/queue").json()["pending"] == []


def test_d05_validation_message_names_the_current_contract(tmp_path: Path) -> None:
    from app.schemas import CONTRACT_VERSION

    with make_client(tmp_path) as client:
        response = client.post("/api/v1/tasks", json={"idempotency_key": "x", "content": {"prompt": ""}})
        assert response.status_code == 422
        assert response.json()["message"].endswith(f"contract {CONTRACT_VERSION}")
        assert "v1" not in response.json()["message"]


# --- D-06: GET /api/v1/queue leía la tabla entera ------------------------------

def test_d06_queue_returns_all_live_tasks_and_only_recent_terminal(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        ids = [client.post("/api/v1/tasks", json=task(f"audit:q{i}")).json()["task_id"] for i in range(5)]
        for task_id in ids[:3]:
            client.delete(f"/api/v1/tasks/{task_id}")
        repository = client.app.state.repository
        trimmed = repository.list_queue(terminal_limit=2)
        assert [item.task_id for item in trimmed.pending] == ids[3:]
        assert len(trimmed.terminal) == 2
        # Las más recientes primero: la última cancelada encabeza.
        assert trimmed.terminal[0].task_id == ids[2]
        full = client.get("/api/v1/queue").json()
        assert len(full["terminal"]) == 3
        assert [item["task_id"] for item in full["pending"]] == ids[3:]


# --- D-07: la cola no decía qué esperaba memoria -------------------------------

def test_d07_queue_explains_waiting_for_memory_without_hardware_figures(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        task_id = client.post("/api/v1/tasks", json=task("audit:mem")).json()["task_id"]
        client.app.state.repository.defer_task_for_memory(
            task_id,
            {"model": "qwen3:32b", "holders": ["gemma3:27b"], "needed_bytes": 20 * 1024**3,
             "occupied_bytes": 40 * 1024**3, "budget_bytes": 48 * 1024**3},
            wait_seconds=30, reserve_after=3, reserve_window_seconds=600,
        )
        item = client.get("/api/v1/queue").json()["pending"][0]
        assert item["status"] == "waiting_for_memory"
        assert item["memory_wait"]["model"] == "qwen3:32b"
        assert item["memory_wait"]["holders"] == ["gemma3:27b"]
        assert item["memory_wait"]["deferrals"] == 1
        assert "budget_bytes" not in item["memory_wait"]
        other = client.post("/api/v1/tasks", json=task("audit:mem2")).json()["task_id"]
        plain = next(i for i in client.get("/api/v1/queue").json()["pending"] if i["task_id"] == other)
        assert plain["memory_wait"] is None


# --- D-08: borrar un fichero en uso o bloqueado --------------------------------

def test_d08_file_used_by_a_live_task_cannot_be_deleted(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        token = csrf(client)
        file_id = upload_ready(client, "nota.txt", b"contenido de la nota")
        created = client.post("/api/v1/tasks", json=task(
            "audit:att", "Resume",
            content={"attachments": [{"type": "broker_file", "metadata": {"file_id": file_id}}]},
        ))
        assert created.status_code == 202, created.text
        refused = client.post(f"/dashboard/actions/files/{file_id}/delete", headers={"X-CSRF-Token": token})
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "FILE_IN_USE"
        assert created.json()["task_id"] in refused.json()["detail"]["message"]
        assert client.get(f"/api/v1/files/{file_id}").status_code == 200
        # Terminada la tarea, el borrado vuelve a estar permitido.
        client.delete(f"/api/v1/tasks/{created.json()['task_id']}")
        deleted = client.post(f"/dashboard/actions/files/{file_id}/delete", headers={"X-CSRF-Token": token})
        assert deleted.status_code == 204
        assert client.get(f"/api/v1/files/{file_id}").status_code == 404


def test_d08_locked_file_is_left_intact_and_usable(tmp_path: Path, monkeypatch) -> None:
    """Arbitraje A1-01: en Windows, con el original abierto por otro programa,
    el borrado fallaba A MEDIAS (desaparecía el Markdown y el fichero quedaba
    inservible). Ahora se rechaza sin tocar nada. Fuera de Windows abrir un
    fichero no impide renombrarlo, así que allí se simula el rechazo."""
    import os
    import sys

    with make_client(tmp_path) as client:
        token = csrf(client)
        file_id = upload_ready(client, "bloqueado.txt", b"abierto por otro programa")
        record = client.app.state.ingestion.get(file_id)
        folder = Path(record.original_path).parent
        before = sorted(item.name for item in folder.iterdir())
        holder = open(record.original_path, "rb")  # noqa: SIM115 - se cierra en el finally
        try:
            if sys.platform != "win32":
                def refuse(src, dst):
                    raise PermissionError(13, "El proceso no tiene acceso al archivo")
                monkeypatch.setattr(os, "replace", refuse)
            refused = client.post(f"/dashboard/actions/files/{file_id}/delete", headers={"X-CSRF-Token": token})
        finally:
            holder.close()
            monkeypatch.undo()
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "FILE_LOCKED"
        assert sorted(item.name for item in folder.iterdir()) == before
        assert client.get(f"/api/v1/files/{file_id}/markdown").text == "abierto por otro programa"
        attached = client.post("/api/v1/tasks", json=task(
            "audit:locked", "Resume",
            content={"attachments": [{"type": "broker_file", "metadata": {"file_id": file_id}}]},
        ))
        assert attached.status_code == 202, attached.text
        client.delete(f"/api/v1/tasks/{attached.json()['task_id']}")
        # Cerrado el programa, el borrado se completa y no deja restos.
        deleted = client.post(f"/dashboard/actions/files/{file_id}/delete", headers={"X-CSRF-Token": token})
        assert deleted.status_code == 204
        assert not folder.exists()
        assert list(folder.parent.glob("*.deleting-*")) == []


def test_d08_cancelled_conversion_is_not_overwritten_as_completed(tmp_path: Path) -> None:
    """Arbitraje A1-02: borrado el fichero entre el reclamo y la ejecución, la
    conversión cancelada acababa `completed`."""
    import asyncio

    with make_client(tmp_path) as client:
        token = csrf(client)
        created = client.post("/api/v1/files", files={"file": ("carrera.txt", b"carrera")})
        file_id = created.json()["file_id"]
        repository = client.app.state.repository
        conversion = repository.ingestion_task_for_file(file_id)
        client.app.state.ingestion.db.execute(
            "UPDATE ingested_files SET status = 'received' WHERE id = ?", (file_id,),
        )
        deleted = client.post(f"/dashboard/actions/files/{file_id}/delete", headers={"X-CSRF-Token": token})
        assert deleted.status_code == 204
        asyncio.run(client.app.state.ingestion.run_task(repository, conversion, file_id))
        assert repository.get_task(conversion).status == TaskStatus.cancelled


def test_d08_deleting_a_file_before_conversion_cancels_its_conversion(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        token = csrf(client)
        created = client.post("/api/v1/files", files={"file": ("pendiente.txt", b"sin convertir")})
        file_id = created.json()["file_id"]
        repository = client.app.state.repository
        conversion = repository.ingestion_task_for_file(file_id)
        assert conversion is not None
        assert repository.get_task(conversion).status == TaskStatus.queued
        deleted = client.post(f"/dashboard/actions/files/{file_id}/delete", headers={"X-CSRF-Token": token})
        assert deleted.status_code == 204
        assert repository.get_task(conversion).status == TaskStatus.cancelled


def test_d08_converting_file_is_refused(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        created = client.post("/api/v1/files", files={"file": ("enmarcha.txt", b"convirtiendo")})
        file_id = created.json()["file_id"]
        ingestion = client.app.state.ingestion
        ingestion.db.execute("UPDATE ingested_files SET status = 'converting' WHERE id = ?", (file_id,))
        with pytest.raises(FileBusy) as busy:
            ingestion.delete_file(file_id, client.app.state.repository)
        assert busy.value.code == "FILE_CONVERTING"
        assert ingestion.get(file_id) is not None


# --- D-09: el hijo de conversión buscaba el fichero en otro directorio ---------

def test_d09_isolated_conversion_works_when_broker_runs_outside_the_project(tmp_path, monkeypatch) -> None:
    workdir = tmp_path / "otra_carpeta"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    config = BrokerConfig(
        persistence=PersistenceConfig(database="state/broker.db"),
        processing=ProcessingConfig(auto_dispatch=False, provider_mode="bootstrap"),
        logging=LoggingConfig(directory=str(tmp_path / "logs")),
        # Relativo, como el valor por defecto: se resuelve contra el directorio
        # desde el que arranca el broker, que aquí NO es la raíz del proyecto.
        ingestion=IngestionConfig(storage_dir="state/files", isolate_conversions=True),
    )
    with TestClient(create_app(config, config_path=workdir / "broker_config.yaml")) as client:
        created = client.post("/api/v1/files", files={"file": ("fuera.txt", "texto con eñe".encode())})
        file_id = created.json()["file_id"]
        deadline = time.monotonic() + 60
        state = {}
        while time.monotonic() < deadline:
            client.post("/api/v1/dispatcher/ingestion/tick")
            state = client.get(f"/api/v1/files/{file_id}").json()
            if state["status"] in {"ready", "failed"}:
                break
            time.sleep(0.2)
        assert state["status"] == "ready", state
        assert client.get(f"/api/v1/files/{file_id}/markdown").text == "texto con eñe"
    assert (workdir / "state" / "files" / file_id).is_dir()


# --- D-10: reordenar sobre una cola que cambió ---------------------------------

def test_d10_queue_move_on_a_changed_queue_is_a_conflict_not_a_crash(tmp_path: Path, monkeypatch) -> None:
    with make_client(tmp_path) as client:
        token = csrf(client)
        a = client.post("/api/v1/tasks", json=task("audit:a")).json()["task_id"]
        b = client.post("/api/v1/tasks", json=task("audit:b")).json()["task_id"]
        repository = client.app.state.repository
        original = repository.pending_task_ids

        def stale() -> list[str]:
            ids = original()
            repository.create_task(TaskCreateRequest.model_validate(task("audit:intrusa")), queue_max_size=100)
            return ids

        monkeypatch.setattr(repository, "pending_task_ids", stale)
        moved = client.post(f"/dashboard/actions/queue/{b}/up", headers={"X-CSRF-Token": token})
        assert moved.status_code == 409
        assert moved.json()["detail"] == "QUEUE_CHANGED"
        monkeypatch.setattr(repository, "pending_task_ids", original)
        assert client.get("/api/v1/queue").json()["pending"][0]["task_id"] == a


# --- D-11: el informe de residencia leía un Ollama que no era proveedor --------

def test_d11_residency_ignores_the_local_ollama_log_when_ollama_is_not_a_provider(monkeypatch) -> None:
    import app.residency as residency

    monkeypatch.setattr(residency, "scan_runtime_log", lambda hours: {
        "evictions": [{"at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
                       "predicted_bytes": 10, "gpu_free_bytes": 100, "system_free_bytes": 1}],
        "pool_bytes": 99, "available": True,
    })
    monkeypatch.setattr(residency, "lmstudio_loaded_models", lambda urls: [])
    off = build_report(budget_bytes=1, reserved_bytes=0, loaded_models=[], lmstudio_urls=[], runtime_log=False)
    assert off.log_available is False
    assert off.eviction_count == 0 and off.runtime_pool_bytes is None
    assert "no es un proveedor" in (off.log_unavailable_reason or "")
    on = build_report(budget_bytes=1, reserved_bytes=0, loaded_models=[], lmstudio_urls=[])
    assert on.eviction_count == 1 and on.runtime_pool_bytes == 99

    assert not ollama_log_applies(BrokerConfig(processing=ProcessingConfig(provider_mode="bootstrap")))
    assert not ollama_log_applies(BrokerConfig(providers=ProvidersConfig(ollama=OllamaConfig(enabled=False))))
    assert not ollama_log_applies(BrokerConfig(
        providers=ProvidersConfig(ollama=OllamaConfig(base_url="http://192.168.1.52:11434")),
    ))
    assert ollama_log_applies(BrokerConfig())


# --- U-06: URL obsoleta del panel -> página explicada --------------------------

def test_u06_stale_dashboard_links_render_a_page_with_a_way_out(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        page = client.get("/dashboard/tasks/task_inexistente", headers={"Accept": "text/html"})
        assert page.status_code == 404
        assert "Tarea no encontrada" in page.text
        assert 'href="/dashboard/history"' in page.text
        single = client.post("/api/v1/tasks", json=task("audit:single")).json()["task_id"]
        compare = client.get(f"/dashboard/comparison?task_id={single}", headers={"Accept": "text/html"})
        assert compare.status_code == 422
        assert 'href="/dashboard/comparison"' in compare.text
        # La API y los fragmentos siguen siendo contrato JSON.
        assert client.get("/api/v1/tasks/task_inexistente").json() == {"detail": "TASK_NOT_FOUND"}
        fragment = client.get("/dashboard/fragments/task-detail/task_inexistente", headers={"Accept": "text/html"})
        assert fragment.json() == {"detail": "TASK_NOT_FOUND"}


# --- D-12: tareas en waiting_for_tools invisibles e imposibles de cancelar ----

def _waiting_for_tools_task(client: TestClient) -> str:
    created = client.post("/api/v1/tasks", json={
        "idempotency_key": "audit:wft",
        "content": {"prompt": "Consulta el inventario"},
        "execution": {"strategy": "agent", "agent": {"skills": [], "client_tools": [{
            "name": "consultar_inventario", "description": "Consulta stock",
            "parameters": {"type": "object", "properties": {"input": {"type": "string"}}},
        }]}},
    })
    assert created.status_code == 202, created.text
    task_id = created.json()["task_id"]
    for _ in range(20):
        client.post("/api/v1/dispatcher/tick")
        if client.get(f"/api/v1/tasks/{task_id}").json()["status"] == "waiting_for_tools":
            return task_id
    raise AssertionError("la tarea no llegó a waiting_for_tools")


def test_d12_waiting_for_client_tasks_are_listed_and_cancellable(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        token = csrf(client)
        empty_summary = client.get("/dashboard")
        assert 'id="waiting-client-panel"' in empty_summary.text
        task_id = _waiting_for_tools_task(client)
        for page in ("/dashboard", "/dashboard/tasks", "/dashboard/fragments/waiting-client"):
            body = client.get(page).text
            assert task_id in body, page
            assert "consultar_inventario" in body, page
        # No es cola: ni se ofrece reordenar ni cuenta como pendiente.
        assert f"/dashboard/actions/queue/{task_id}/up" not in client.get("/dashboard/tasks").text
        detail = client.get(f"/dashboard/tasks/{task_id}").text
        assert f"/dashboard/actions/tasks/{task_id}/cancel" in detail
        cancelled = client.post(f"/dashboard/actions/tasks/{task_id}/cancel", headers={"X-CSRF-Token": token})
        assert cancelled.status_code == 204
        assert client.get(f"/api/v1/tasks/{task_id}").json()["status"] == "cancelled"
        assert task_id not in client.get("/dashboard/fragments/waiting-client").text
        compact = client.get("/dashboard/fragments/waiting-client?compact=1").text
        assert "hidden" in compact.split(">", 1)[0]
        # Entregar herramientas a una tarea cancelada es un conflicto, como avisa la confirmación.
        late = client.post(f"/api/v1/tasks/{task_id}/tool_results", json={
            "tool_results": [{"tool_call_id": "call_0", "content": "3 unidades"}],
        })
        assert late.status_code == 409


def test_d12_terminal_task_detail_offers_no_cancel(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        task_id = client.post("/api/v1/tasks", json=task("audit:term")).json()["task_id"]
        assert f"/dashboard/actions/tasks/{task_id}/cancel" in client.get(f"/dashboard/tasks/{task_id}").text
        client.delete(f"/api/v1/tasks/{task_id}")
        assert f"/dashboard/actions/tasks/{task_id}/cancel" not in client.get(f"/dashboard/tasks/{task_id}").text


# --- D-13: el título del Resumen mostraba el estado de salud en inglés --------

@pytest.mark.parametrize(("provider_status", "title"), [
    ("healthy", "Servicio operativo"),
    ("degraded", "Servicio degradado"),
    ("unavailable", "Servicio degradado"),
])
def test_d13_summary_title_translates_health_status(tmp_path: Path, monkeypatch, provider_status, title) -> None:
    """Un proveedor caído deja el servicio degradado (no caído: SQLite y el
    despachador siguen); lo que se comprueba es que el título no sale en inglés."""
    from app.providers import BootstrapModelProvider

    async def health(self):
        return {"bootstrap": {"status": provider_status, "detail": "sonda", "latency_ms": 0.0}}

    monkeypatch.setattr(BootstrapModelProvider, "health", health)
    with make_client(tmp_path) as client:
        page = client.get("/dashboard").text
        assert title in page, page[page.find("Servicio"):page.find("Servicio") + 60]
        for english in ("healthy", "degraded", "unavailable"):
            assert f"Servicio {english}" not in page


# --- D-14: el probador no ofrecía la estrategia automática ---------------------

def _tester_form(token: str, **fields) -> dict:
    base = {
        "csrf_token": token, "action": "enqueue", "input_mode": "prompt", "prompt": "¿Qué es p95?",
        "temperature": "0.3", "max_output_tokens": "100", "timeout_seconds": "60",
        "output_format": "markdown", "data_classification": "internal", "priority": "100",
    }
    base.update(fields)
    return base


def test_d14_prompt_tester_can_let_the_broker_choose(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        token = csrf(client)
        page = client.get("/dashboard/prompt-tester").text
        assert 'value="auto"' in page
        response = client.post("/dashboard/actions/prompt-tester", data=_tester_form(token, strategy="auto"))
        assert response.status_code == 200
        assert "Tarea encolada" in response.text, response.text[-2000:]
        item = client.get("/api/v1/dashboard/tasks?page_size=5").json()["items"][0]
        assert item["execution_strategy"] == "auto"
        stored = client.app.state.repository.get_task_request(item["task_id"])
        assert stored.model_requirements.target_model is None
        assert stored.content.metadata["origin"] == "prompt_tester"
        confidential = client.post("/dashboard/actions/prompt-tester", data=_tester_form(
            token, strategy="auto", data_classification="confidential", prompt="Dato interno",
        ))
        assert "Tarea encolada" in confidential.text


def test_d14_auto_with_confidential_data_drops_network_skills_instead_of_failing(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        token = csrf(client)
        response = client.post("/dashboard/actions/prompt-tester", data=_tester_form(
            token, strategy="auto", data_classification="confidential",
        ))
        assert "Tarea encolada" in response.text
        item = client.get("/api/v1/dashboard/tasks?page_size=1").json()["items"][0]
        stored = client.app.state.repository.get_task_request(item["task_id"])
        assert not {"web_search", "fetch_url"} & set(stored.execution.agent.skills)
        assert stored.model_requirements.cloud_allowed is False


def test_d11_runtime_log_parser_reads_evictions_and_pool_from_ollama_log(tmp_path, monkeypatch) -> None:
    """El lector del log se cubría solo si el PC tenía Ollama instalado: en CI
    y en una máquina ajena esas líneas nunca se ejecutaban."""
    import datetime as dt

    import app.residency as residency

    ollama = tmp_path / "Ollama"
    ollama.mkdir()
    now = dt.datetime.now(dt.timezone.utc)
    old = now - dt.timedelta(hours=100)
    (ollama / "server.log").write_text("\n".join([
        f'time={old.isoformat()} level=INFO msg="inference compute" total="99.7 GiB"',
        f'time={old.isoformat()} level=INFO msg="evicting" system_limited=true predicted="1 GiB" '
        'gpu_free="80 GiB" system_free="2 GiB"',
        f'time={now.isoformat()} level=INFO msg="evicting" system_limited=true predicted="13.6 GiB" '
        'gpu_free="84.2 GiB" system_free="9.5 GiB"',
        f'time={now.isoformat()} level=INFO msg="evicting" system_limited=false predicted="1 GiB"',
        "linea sin formato",
    ]), encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(residency, "_log_cache", {})
    scanned = residency.scan_runtime_log(48)
    assert scanned["available"] is True
    assert round(scanned["pool_bytes"] / 1024**3, 1) == 99.7
    assert len(scanned["evictions"]) == 1
    assert round(scanned["evictions"][0]["gpu_free_bytes"] / 1024**3, 1) == 84.2
    # Segunda lectura dentro de la ventana: sale de la caché aunque el fichero cambie.
    (ollama / "server.log").write_text("", encoding="utf-8")
    assert residency.scan_runtime_log(48) is scanned

    monkeypatch.setattr(residency, "_log_cache", {})
    monkeypatch.setattr(residency, "lmstudio_loaded_models", lambda urls: [])
    (ollama / "server.log").unlink()
    report = build_report(budget_bytes=1, reserved_bytes=0, loaded_models=[], lmstudio_urls=[])
    assert report.log_available is False
    assert report.log_unavailable_reason == "No hay log de Ollama en este equipo"


# --- U-09: el login perdía la página pedida y respondía JSON a un formulario ----

ADMIN = "token-de-auditoria-1234567890"


@pytest.fixture
def admin_client(tmp_path, monkeypatch):
    import app.admin_auth as admin_auth

    monkeypatch.setattr("keyring.get_password", lambda *args, **kwargs: None)
    admin_auth._keyring_cache.clear()
    monkeypatch.setenv("AI_BROKER_ADMIN_TOKEN", ADMIN)
    with make_client(tmp_path) as client:
        yield client
    admin_auth._keyring_cache.clear()


def _login_csrf(client: TestClient, url: str = "/dashboard/login") -> str:
    page = client.get(url)
    assert page.status_code == 200
    return client.cookies.get("ai_broker_dashboard_csrf")


def test_u09_login_returns_to_the_requested_page(admin_client: TestClient) -> None:
    bounced = admin_client.get("/dashboard/history?status=failed", follow_redirects=False)
    assert bounced.status_code == 303
    assert bounced.headers["location"] == "/dashboard/login?next=%2Fdashboard%2Fhistory%3Fstatus%3Dfailed"
    token = _login_csrf(admin_client, bounced.headers["location"])
    page = admin_client.get(bounced.headers["location"]).text
    assert 'name="next" value="/dashboard/history?status=failed"' in page
    assert "ver_token_ai_broker.bat" in page
    done = admin_client.post("/dashboard/actions/login", data={
        "csrf_token": token, "admin_token": ADMIN, "next": "/dashboard/history?status=failed",
    }, follow_redirects=False)
    assert done.status_code == 303
    assert done.headers["location"] == "/dashboard/history?status=failed"
    assert admin_client.get("/dashboard/history?status=failed").status_code == 200


@pytest.mark.parametrize("hostile", [
    "https://evil.example/x", "//evil.example", r"/dashboard\..\x", r"/\evil", "javascript:alert(1)",
    "/dashboard/actions/tasks/cancel", "/dashboard/login?next=/x", "/api/v1/tasks",
    # Arbitraje A1-06: segmentos de punto, también codificados.
    "/dashboard/../api/v1/tasks", "/dashboard/%2e%2e/api/v1/usage", "/dashboard/./actions/tasks/cancel",
    "/dashboardx", "/dashboard/%2E%2E%2Fapi", "/dashboard/\x7f",
])
def test_u09_login_never_redirects_outside_the_panel(admin_client: TestClient, hostile: str) -> None:
    from app.dashboard_web import safe_next_path

    assert safe_next_path(hostile) == "/dashboard"
    token = _login_csrf(admin_client)
    done = admin_client.post("/dashboard/actions/login", data={
        "csrf_token": token, "admin_token": ADMIN, "next": hostile,
    }, follow_redirects=False)
    assert done.headers["location"] == "/dashboard"


def test_u09_rejections_are_explained_on_the_login_page(admin_client: TestClient) -> None:
    token = _login_csrf(admin_client)
    wrong = admin_client.post("/dashboard/actions/login", data={"csrf_token": token, "admin_token": "x"})
    assert wrong.status_code == 403
    assert "Token de administración incorrecto" in wrong.text
    for _ in range(20):
        throttled = admin_client.post("/dashboard/actions/login", data={"csrf_token": token, "admin_token": "x"})
        if throttled.status_code == 429:
            break
    assert throttled.status_code == 429
    assert "Demasiados intentos fallidos" in throttled.text
    assert throttled.headers["content-type"].startswith("text/html")


def test_u09_keyring_failure_is_explained_not_json(admin_client: TestClient, monkeypatch) -> None:
    import app.dashboard_web as dashboard_web
    from app.admin_auth import AdminTokenLookupError

    token = _login_csrf(admin_client)

    def broken(config):
        raise AdminTokenLookupError("llavero caído")

    monkeypatch.setattr(dashboard_web, "resolve_admin_token", broken)
    response = admin_client.post("/dashboard/actions/login", data={"csrf_token": token, "admin_token": ADMIN})
    assert response.status_code == 503
    assert "llavero del sistema no responde" in response.text


# --- U-05 / U-08: tamaños y contextos legibles de un vistazo -------------------

def test_u05_u08_sizes_and_context_windows_read_at_a_glance(tmp_path: Path) -> None:
    from app.dashboard_filters import thousands

    assert thousands(1000000) == "1.000.000"
    assert thousands(None) == "None"
    with make_client(tmp_path) as client:
        assert "1.000.000" in client.get("/dashboard/models").text
        file_id = upload_ready(client, "mini.txt", b"79 bytes" * 9)
        files = client.get("/dashboard/fragments/files").text
        assert "72 B" in files
        assert "0 KB" not in files
        assert file_id in files


def test_u06_error_page_is_not_shown_without_a_session(admin_client: TestClient) -> None:
    """Arbitraje A1-07: con token admin y sin sesión, nada de armazón del panel."""
    anonymous = admin_client.get("/dashboard/no-existe", headers={"Accept": "text/html"})
    assert anonymous.status_code == 404
    assert anonymous.headers["content-type"].startswith("application/json")
    token = _login_csrf(admin_client)
    admin_client.post("/dashboard/actions/login", data={"csrf_token": token, "admin_token": ADMIN})
    logged = admin_client.get("/dashboard/tasks/task_x", headers={"Accept": "text/html"})
    assert logged.status_code == 404 and "Tarea no encontrada" in logged.text


def test_s03_queue_hides_memory_wait_from_client_tokens(admin_client: TestClient) -> None:
    """Arbitraje S-03: `memory_wait` revela qué modelos piden otros clientes."""
    admin = {"X-Admin-Token": ADMIN}
    task_id = admin_client.post("/api/v1/tasks", json=task("audit:mem-tok"), headers=admin).json()["task_id"]
    admin_client.app.state.repository.defer_task_for_memory(
        task_id, {"model": "qwen3:32b", "holders": ["gemma3:27b"]},
        wait_seconds=30, reserve_after=3, reserve_window_seconds=600,
    )
    secret = admin_client.post("/api/v1/admin/client-tokens", json={"name": "otra-app"}, headers=admin).json()
    as_client = admin_client.get("/api/v1/queue", headers={"X-Admin-Token": secret["token"]}).json()
    anonymous = admin_client.get("/api/v1/queue").json()
    as_admin = admin_client.get("/api/v1/queue", headers=admin).json()
    assert as_client["pending"][0]["memory_wait"] is None
    assert anonymous["pending"][0]["memory_wait"] is None
    assert as_admin["pending"][0]["memory_wait"]["model"] == "qwen3:32b"


def test_a2_01_handwritten_accents_in_next_are_encoded_not_dropped() -> None:
    from app.dashboard_web import safe_next_path

    assert safe_next_path("/dashboard/history?q=ñ") == "/dashboard/history?q=%C3%B1"
    assert safe_next_path("/dashboard/history?q=caf%C3%A9&status=failed") == (
        "/dashboard/history?q=caf%C3%A9&status=failed"
    )


def test_a2_02_conversion_whose_file_vanished_is_closed(tmp_path: Path) -> None:
    import asyncio

    with make_client(tmp_path) as client:
        created = client.post("/api/v1/files", files={"file": ("huerfano.txt", b"x")})
        file_id = created.json()["file_id"]
        repository = client.app.state.repository
        conversion = repository.ingestion_task_for_file(file_id)
        client.app.state.ingestion.db.execute("DELETE FROM ingested_files WHERE id = ?", (file_id,))
        asyncio.run(client.app.state.ingestion.run_task(repository, conversion, file_id))
        assert repository.get_task(conversion).status == TaskStatus.cancelled


def test_a2_03_leftovers_of_deleted_files_are_purged_on_startup(tmp_path: Path) -> None:
    leftover = tmp_path / "files" / "file_abc.deleting-1234abcd"
    leftover.mkdir(parents=True)
    (leftover / "original.txt").write_text("confidencial", encoding="utf-8")
    alive = tmp_path / "files" / "file_vivo"
    alive.mkdir()
    with make_client(tmp_path) as client:
        assert client.get("/health/live").status_code == 200
    assert not leftover.exists()
    assert alive.exists()
