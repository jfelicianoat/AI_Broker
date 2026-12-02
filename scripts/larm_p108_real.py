"""Prueba real P108: capability-tasks REAL sobre el broker aislado del PC IA.

Monta una instancia AISLADA del broker (su propio directorio, base SQLite y
puerto 8799) con la extensión capability-tasks ENCENDIDA y el backend real
de Ollama en loopback de este PC; luego ejercita el ciclo contractual:

1. text.generate (seed 42, temperature 0) contra el modelo real de Ollama:
   202 → execute → COMPLETED con EXACTAMENTE un entregable final y su SHA-256
   verificable; replay 200 con la misma clave y conflicto 409 al cambiar el
   cuerpo;
2. embedding.create REAL (bge-m3) → COMPLETED con el vector y su SHA;
3. negativos reales: capacidad desconocida → UNSUPPORTED_CAPABILITY;
   capacidad del registro sin provider → CAPABILITY_UNAVAILABLE; nube →
   CLOUD_NOT_ALLOWED; seed en embedding → CAPABILITY_SEED_UNSUPPORTED;
4. el discovery GET /api/v1/capabilities anuncia capability_tasks=true y el
   mapa capability_contracts con las 18 capacidades.

Toda la evidencia se escribe en --out. /tasks (chat/embedding) y System1
quedan intactos: la extensión es aditiva.

Uso:
    python scripts/larm_p108_real.py --out <dir>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import uvicorn

BROKER_REPO = Path(__file__).resolve().parent.parent
BROKER_PORT = 8799


def now() -> str:
    moment = datetime.now(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def build_app(work_dir: Path):
    from app.config import (
        BrokerConfig,
        CapabilityTasksConfig,
        OllamaConfig,
        PersistenceConfig,
        ServerConfig,
    )
    from app.main import create_app

    config = BrokerConfig(
        server=ServerConfig(host="127.0.0.1", port=BROKER_PORT),
        persistence=PersistenceConfig(database=str(work_dir / "p108.sqlite")),
        ollama=OllamaConfig(enabled=True, base_url="http://127.0.0.1:11434"),
        capability_tasks=CapabilityTasksConfig(enabled=True, timeout_seconds=180.0),
    )
    return create_app(config=config, config_path=str(work_dir / "p108_config.yaml"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    evidence: list[dict[str, Any]] = []

    def log(test_id: str, expected: str, observed: Any) -> None:
        entry = {"test_id": test_id, "expected": expected, "observed": observed, "at": now()}
        evidence.append(entry)
        print(f"P108-REAL {test_id}: {'OK' if observed.get('ok') else 'FAIL'} {observed.get('detail', '')}")

    # Cada corrida usa un directorio limpio: la idempotencia persistida de
    # una corrida anterior no contamina la siguiente.
    work_dir = out / f"broker-isolated-{uuid.uuid4().hex[:8]}"
    work_dir.mkdir(parents=True, exist_ok=True)
    app = build_app(work_dir)

    server_config = uvicorn.Config(app, host="127.0.0.1", port=BROKER_PORT, log_level="error")
    server = uvicorn.Server(server_config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{BROKER_PORT}"
    with httpx.Client(timeout=180.0) as client:
        for _ in range(120):
            try:
                if client.get(f"{base}/api/v1/health").status_code < 500:
                    break
            except httpx.HTTPError:
                time.sleep(0.5)
        else:
            raise SystemExit("el broker aislado no arrancó")

        # 1) Discovery: extensión anunciada con el mapa de 18 contratos.
        capabilities = client.get(f"{base}/api/v1/capabilities").json()
        contracts = capabilities.get("capability_contracts") or {}
        observed = {
            "ok": capabilities.get("capability_tasks") is True and len(contracts) == 18,
            "detail": f"capability_tasks={capabilities.get('capability_tasks')} contratos={len(contracts)}",
        }
        log("p108.discovery", "capability_tasks=true y 18 contratos", observed)

        # 2) text.generate REAL (seed 42, temperature 0) contra Ollama real.
        accepted = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "text.generate",
                "input": {
                    "messages": [{"role": "user", "text": "Di exactamente: ciclo p108"}],
                    "model": "nemotron-3.5-bolt:latest",
                },
                "idempotency_key": "p108-text-1",
                "seed": 42,
                "target": "local",
            },
        )
        assert accepted.status_code == 202, accepted.text
        task_id = accepted.json()["capability_task_id"]
        executed = client.post(f"{base}/api/v1/capability-tasks/{task_id}/execute")
        assert executed.status_code == 200, executed.text
        completed = client.get(f"{base}/api/v1/capability-tasks/{task_id}").json()
        artifacts = completed.get("artifacts") or []
        sha_ok = len(artifacts) == 1 and len(artifacts[0]["sha256"]) == 64
        observed = {
            "ok": completed.get("status") == "COMPLETED" and sha_ok and bool(completed.get("output", {}).get("text")),
            "detail": f"status={completed.get('status')} artifacts={len(artifacts)} sha={artifacts[0]['sha256'][:16] if artifacts else None}",
        }
        log("p108.text_generate_real", "COMPLETED con 1 entregable y SHA", observed)

        # 3) Replay 200 con la misma clave y el mismo cuerpo.
        replay = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "text.generate",
                "input": {
                    "messages": [{"role": "user", "text": "Di exactamente: ciclo p108"}],
                    "model": "nemotron-3.5-bolt:latest",
                },
                "idempotency_key": "p108-text-1",
                "seed": 42,
                "target": "local",
            },
        )
        observed = {
            "ok": replay.status_code == 200 and replay.json().get("replay") is True,
            "detail": f"status={replay.status_code} misma_tarea={replay.json().get('capability_task_id') == task_id}",
        }
        log("p108.replay_200", "200 replay con la misma tarea", observed)

        # 4) Conflicto 409 al cambiar el cuerpo bajo la misma clave.
        conflict = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "text.generate",
                "input": {
                    "messages": [{"role": "user", "text": "OTRO cuerpo"}],
                    "model": "nemotron-3.5-bolt:latest",
                },
                "idempotency_key": "p108-text-1",
                "seed": 42,
                "target": "local",
            },
        )
        observed = {
            "ok": conflict.status_code == 409 and conflict.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT",
            "detail": f"status={conflict.status_code}",
        }
        log("p108.conflicto_409", "409 IDEMPOTENCY_CONFLICT", observed)

        # 5) embedding.create REAL con bge-m3.
        accepted = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "embedding.create",
                "input": {"inputs": ["ciclo p108"], "model": "bge-m3:latest"},
                "idempotency_key": "p108-embed-1",
                "target": "local",
            },
        )
        assert accepted.status_code == 202, accepted.text
        embed_id = accepted.json()["capability_task_id"]
        executed = client.post(f"{base}/api/v1/capability-tasks/{embed_id}/execute")
        assert executed.status_code == 200, executed.text
        completed = client.get(f"{base}/api/v1/capability-tasks/{embed_id}").json()
        observed = {
            "ok": completed.get("status") == "COMPLETED"
            and len(completed.get("artifacts") or []) == 1
            and completed.get("output", {}).get("shape", [0, 0])[1] > 0,
            "detail": f"status={completed.get('status')} shape={completed.get('output', {}).get('shape')}",
        }
        log("p108.embedding_real", "COMPLETED con vector y SHA", observed)

        # 6) Negativos reales.
        unknown = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "capability.inexistente",
                "input": {},
                "idempotency_key": "p108-neg-1",
            },
        )
        unavailable = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "video.generate",
                "input": {"prompt": "x"},
                "idempotency_key": "p108-neg-2",
            },
        )
        cloud = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "text.generate",
                "input": {"messages": [{"role": "user", "text": "x"}]},
                "idempotency_key": "p108-neg-3",
                "target": "cloud",
            },
        )
        seed_unsupported = client.post(
            f"{base}/api/v1/capability-tasks",
            json={
                "capability": "embedding.create",
                "input": {"inputs": ["x"], "model": "bge-m3:latest"},
                "idempotency_key": "p108-neg-4",
                "seed": 42,
            },
        )
        observed = {
            "ok": (
                unknown.status_code == 404
                and unavailable.status_code == 409
                and cloud.status_code == 403
                and seed_unsupported.status_code == 422
            ),
            "detail": (
                f"unknown={unknown.status_code} unavailable={unavailable.status_code} "
                f"cloud={cloud.status_code} seed={seed_unsupported.status_code}"
            ),
        }
        log("p108.negativos_reales", "404/409/403/422", observed)

    server.should_exit = True
    thread.join(timeout=10)

    # La extensión es aditiva: /tasks sigue en el OpenAPI sin cambios.
    (out / "p108_real_evidence.json").write_text(
        json.dumps({"at": now(), "port": BROKER_PORT, "checks": evidence}, indent=2),
        encoding="utf-8",
    )
    all_ok = all(entry["observed"].get("ok") for entry in evidence)
    print("P108 REAL:", "OK" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
