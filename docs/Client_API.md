# Especificación para aplicaciones cliente

*Contrato 2.12 · 21 de octubre de 2026*

Este documento describe **cómo una aplicación envía tareas al broker, recoge el resultado y solicita juicios estructurados a modelos System-1**. Está escrito desde el contrato real (`app/schemas.py`), no desde el histórico de versiones: lo que hay aquí es la forma actual, sin tener que reconstruirla leyendo cinco listas de novedades.

Para los cambios de versión, consulta [§12 Qué ha cambiado](#12-qué-ha-cambiado). Para usar System-1 directamente, consulta [§15 System-1](#15-system-1-juicios-estructurados).

---

## 1. Para empezar: el flujo en cuatro pasos

1. **Preguntas qué sabe hacer este broker** (`GET /api/v1/capabilities`). Depende de su configuración: no todos tienen sandbox, ni ingesta de ficheros, ni meta-router.
2. **Envías la tarea** (`POST /api/v1/tasks`). El broker responde `202` inmediatamente con un `task_id`: no espera a tener la respuesta.
3. **Consultas el estado** (`GET /api/v1/tasks/{id}`) cada pocos segundos hasta que el estado sea terminal.
4. **Lees el resultado** del mismo objeto, en `result`.

No hay webhooks ni streaming. Las tareas usan aceptación asíncrona + sondeo. Los juicios System-1 usan otro flujo: `POST /api/v1/system1/judge` espera al juicio y devuelve `200`, sin crear una tarea ni requerir sondeo (§15).

```
POST /api/v1/tasks       →  202  { task_id, status: "queued", status_url }
GET  /api/v1/tasks/{id}  →  200  { status: "generating", progress }
GET  /api/v1/tasks/{id}  →  200  { status: "completed", result }
```

---

## 2. Antes de nada: descubrir el broker

```http
GET /api/v1/capabilities
```

Devuelve, entre otros:

| Campo | Forma | Para qué te sirve |
|---|---|---|
| `contract_version` | `string` | `"2.12"`. Si no coincide con lo que esperas, revisa §12 |
| `system1_judgments` | `bool` | Si el servicio de juicios System-1 está habilitado (§15) |
| `system1_semantic_routing` | `bool` | Si System-1 y su enrutado semántico están habilitados. Puede operar en modo sombra (§15.6) |
| `system1_evaluation` | `bool` | Si el juicio admite `target` y devuelve la nota de cada intento, también la rechazada (§15.8) |
| `derived_data_boundary` | `bool` | `true` → puedes omitir `cloud_allowed` y `allowed_providers` (§4) |
| `work_lanes` | `[string]` | Carriles activos: `inference` siempre; `ingestion`, `embedding` y `cloud` si están encendidos |
| `embedding_batch_max` | `int \| null` | Máximo de textos en `content.inputs` (§5.10). Ausente o `null` = broker sin lotes: manda un texto por tarea |
| `embedding_lane` | `{max_parallel, batch_max} \| null` | Carril propio de embeddings (§5.10). `null` = apagado: tus embeddings hacen cola con el chat |
| `strategies` | `[string]` | Qué estrategias acepta. `auto` solo aparece si el meta-router está activo |
| `presets` | `{string: [string]}` | Presets válidos **por estrategia**: la clave es la estrategia |
| `scheduling_by_preset` | `{string: [string]}` | Políticas de planificación válidas **por preset**: la clave es el preset |
| `agent_skills` | `[string]` | Skills que el agente puede usar. `run_code` solo si hay sandbox |
| `agent_skills_egress` | `[string]` | Subconjunto que saca contenido de la máquina. Prohibidas bajo frontera local (§4) |
| `task_dependencies` | `bool` | Si puedes usar `group`, `depends_on` y `depends_on_group` (§5.6) |
| `mcp_servers` | `[{id, data_boundary}]` | Servidores MCP disponibles para `execution.agent.mcp_servers`. Vacío = MCP apagado |
| `sandbox_run_code` | `bool` | Si es `false`, pedir `run_code` da `409` |
| `file_ingestion` | `bool` | Si puedes adjuntar ficheros |
| `ingestion_formats` | `{string: [string]}` | Extensiones admitidas **agrupadas por tipo**: la clave es el grupo (`pdf`, `office`, `text`, `image`, `audio`, `video`), el valor su lista de extensiones con punto |
| `long_context_map_reduce` | `bool` | Si puedes autorizar troceo de documentos largos |
| `task_artifacts` | `bool` | Si puedes listar y descargar los ficheros que produce una tarea (§8.3) |
| `auxiliary_invocations` | `bool` | Si está habilitado el sondeo auxiliar de modelos (§8.4). Consulta también `system1_semantic_routing` para el clasificador System-1 |
| `auxiliary_invocations_optout` | `bool` | Si puedes apagarlas con `auxiliary_invocations: false` (§8.4) |
| `invocation_contract` | `bool` | Si `role`/`status` vienen enumerados y cada invocación declara `contractual` (§8.2) |
| `prompt_compression_echo` | `bool` | Si cada invocación declara la compresión que se le aplicó de verdad (§8.5) |
| `canonical_artifacts` | `bool` | Si el entregable viene marcado con `final: true` en `/artifacts` (§8.3) |
| `max_active_workflows` | `int` | Cuántas inferencias corren a la vez (es 1 por invariante) |
| `local_runtime_resolver` | `bool` | Si puedes pedir modelos locales gestionados por LARM con target exacto (§16). `false` con el puente apagado o con LARM sin responder |
| `larm_contract_version` | `string \| null` | Versión del contrato Broker–LARM (`"1.0"`). `null` mientras el puente no esté anunciado |

**Ojo con los tres campos `{string: [string]}`.** Son **objetos**, no listas. Es el error de integración más común: un cliente con tipado estricto que declara `ingestion_formats` como array falla al deserializar la respuesta entera y se queda sin ninguna capacidad — no solo sin la de ficheros. Si lo que necesitas es la lista plana de extensiones para filtrar un selector de ficheros, aplana tú los valores del mapa.

Respuesta real abreviada, para que no tengas que adivinar la forma:

```json
{
  "contract_version": "2.12",
  "system1_judgments": true,
  "system1_semantic_routing": true,
  "strategies": ["single", "mixture_of_agents", "agent"],
  "presets": { "single": ["fast"], "mixture_of_agents": ["fast", "slow"], "agent": ["fast"] },
  "scheduling_by_preset": { "fast": ["sequential"], "slow": ["adaptive", "parallel", "waves", "sequential"] },
  "agent_skills": ["web_search", "fetch_url", "calculator", "current_datetime", "run_code"],
  "agent_skills_egress": ["fetch_url", "web_search"],
  "sandbox_run_code": true,
  "file_ingestion": true,
  "ingestion_formats": {
    "pdf": [".pdf"],
    "office": [".docx", ".epub", ".pptx", ".xlsx"],
    "text": [".csv", ".json", ".md", ".py", ".txt"],
    "image": [".jpg", ".png", ".webp"],
    "audio": [".mp3", ".wav"],
    "video": [".mkv", ".mp4"]
  },
  "derived_data_boundary": true,
  "task_group_status": true,
  "work_lanes": ["inference", "ingestion", "embedding", "cloud"],
  "embedding_batch_max": 64,
  "embedding_lane": { "max_parallel": 1, "batch_max": 64 },
  "generation_determinism": true,
  "exclude_from_model_learning": true,
  "invocation_telemetry": true,
  "execution_fingerprint": true,
  "task_artifacts": true,
  "auxiliary_invocations": true,
  "auxiliary_invocations_optout": true,
  "invocation_contract": true,
  "prompt_compression_echo": true,
  "canonical_artifacts": true
}
```

**Consúltalo al arrancar tu aplicación, no en cada petición.** Cambia solo cuando cambia la configuración del broker.

**`GET /health` también trae `contract_version`**, con el mismo valor que `capabilities`, para quien ya sondea la salud y no quiere otra llamada. Es la versión del contrato, no la del paquete: `pyproject.toml` y `/openapi.json` dicen `0.1.0` y no siguen al contrato. Un broker anterior al 15-nov-2026 no lo incluye en `/health`; en ese caso, léelo de `capabilities`.

Los flags System-1 indican habilitación, no disponibilidad garantizada de sus proveedores. No publican el modelo primario, los umbrales ni el modo sombra; son configuración del operador. Si faltan en un broker anterior, trátalos como `false`.

**El contrato crece de forma aditiva: no rechaces campos desconocidos.** Entre 2.5 y 2.7 aparecieron `derived_data_boundary`, `work_lanes` y el estado `converting`, y seguirán apareciendo otros. Un cliente que trate un campo nuevo como error se romperá en la siguiente versión del broker sin que nada haya cambiado para él. Ignora lo que no conozcas y da valor por defecto a lo que falte.

**Si no puedes leer `capabilities`, no bloquees al usuario.** La respuesta puede fallar por red, por token o por un campo que tu cliente aún no entiende; ninguna de esas tres cosas significa que el broker no sepa hacer lo que le pides. Avisa, deja enviar la tarea igualmente y confía en el `409` (§11): ese sí distingue un sandbox apagado de un parseo roto. Deducir "no hay sandbox" de un fallo de lectura produce mensajes que apuntan al sitio equivocado y esconden la avería real.

---

## 3. Autenticación

Si el broker tiene token admin configurado, lo exigen todas las rutas que envían trabajo o devuelven contenido:

```http
X-Admin-Token: <token>
```

Un broker en loopback sin token configurado acepta peticiones sin cabecera. Un broker que escucha fuera de loopback **no arranca** sin token, salvo opt-out explícito. Si recibes `401`/`403`, es esto.

### Qué responde sin credencial

Un puñado de rutas contesta `200` siempre, con token o sin él. Son metadatos —estado, catálogo, forma del contrato— y no llevan prompts, resultados, gasto ni inventario de hardware:

`/health`, `/health/live`, `/health/ready`, `/api/v1/capabilities`, `/api/v1/models`, `/api/v1/models/availability`, `/api/v1/models/context` y `GET /api/v1/queue` (solo ids, estados y posiciones, más el motivo de una espera de memoria; reordenar con `PATCH` sí exige credencial). La cola devuelve completas las tareas pendientes (`pending`) y en curso (`active`), y en `terminal` solo las **100 terminadas más recientes**: es contexto de lo que acaba de pasar, no un histórico.

Todo lo demás bajo `/api/v1/*` pide credencial, y la credencial se comprueba antes que el cuerpo: sin ella, una petición mal formada recibe `403`, no un `422` con los nombres de los campos. Esas rutas son: crear y leer tareas, artefactos, ficheros, uso, resúmenes del panel y recursos, incluidos `POST /api/v1/system1/judge` y `GET /api/v1/system1/metrics`. También `/openapi.json`, `/docs` y `/redoc`: el esquema enumera cada ruta, parámetro y modelo del broker. Swagger UI no puede poner la cabecera `X-Admin-Token` por su cuenta, así que abrir `/docs` en un navegador exige haber pasado antes por `/dashboard/login`; desde código, `GET /openapi.json` con la cabecera funciona igual que cualquier otra ruta.

### Cómo validar un token

**No uses `/health` ni `/api/v1/capabilities` para comprobar una credencial.** Responden `200` a cualquiera, así que una pantalla de conexión construida sobre ellas da por bueno un token inventado y el fallo real no aparece hasta la primera tarea. Para eso está:

```http
GET /api/v1/auth/check
```

```json
{ "authenticated": true, "auth_required": true }
```

- `200` con `auth_required: true` — tu credencial vale.
- `200` con `auth_required: false` — el broker **no pide ninguna credencial** (loopback sin token, u opt-out LAN). No significa que tu token sea correcto: significa que da igual lo que envíes. Dilo así en tu interfaz.
- `403 ADMIN_AUTH_REQUIRED` — falta el token o no es el correcto.
- `503 ADMIN_AUTH_BACKEND_UNAVAILABLE` — el llavero del sistema falla; reintentar con otro token no arregla nada.

No tiene efectos secundarios ni cuesta nada, pero sigue siendo una comprobación de arranque y de reintento tras un `403`, no algo que hacer antes de cada petición.

**El token cambia en cada arranque del broker** salvo que se fije `AI_BROKER_ADMIN_TOKEN` desde fuera. Para una app de larga vida eso significa que un `403` a mitad de trabajo casi nunca es un fallo de integración: es que el broker se ha reiniciado. Trátalo como "hay que renovar credencial y reintentar", no como tarea fallida — **tus tareas siguen ahí**. En particular, una tarea en `waiting_for_tools` sobrevive intacta al reinicio, con su conversación congelada, y te espera. Lo que sí se toca en el arranque son las tareas que estaban ejecutándose: se reencolan, o fallan con `RECOVERY_AMBIGUOUS_REMOTE_CALL` si tenían una llamada remota en vuelo que pudo facturarse.

Distingue `403 ADMIN_AUTH_REQUIRED` (credencial: renuévala) de `503 ADMIN_AUTH_BACKEND_UNAVAILABLE` (el llavero del sistema falla: pedir otro token no arregla nada).

### 3.1 De dónde saca el token un proceso co-ubicado

Esto es para un cliente que corre **en la misma máquina que el broker** —un runner, una pasarela— y arranca sin nadie delante: la máquina se enciende sola (Wake-on-LAN, tarea programada), Windows arranca el broker, y el token no puede cruzar la red hasta otro equipo. Un cliente que habla con el broker desde otra máquina no necesita nada de esto: su token lo pone su operador.

**Ciclo de vida del token.** El broker genera uno nuevo **en cada arranque** (`secrets.token_urlsafe`), lo publica en la variable de entorno de su propio proceso y lo imprime en su consola. No es persistente y no debes cachearlo entre reinicios. La excepción: si `AI_BROKER_ADMIN_TOKEN` ya viene definida desde fuera, el broker respeta ese valor — es la vía para fijar un token estable.

**Dónde leerlo.** Con `server.publish_session_token: keyring` en la configuración del broker, cada arranque deja el token de esa sesión en el almacén de credenciales del sistema operativo:

| | |
|---|---|
| Servicio | `server.admin_keyring_service` (por defecto `ai-broker`) |
| Usuario | `server.session_token_keyring_username` (por defecto `session_admin_token`) |

```python
import keyring

token = keyring.get_password("ai-broker", "session_admin_token")
```

En Windows es el Administrador de credenciales: cifrado, con ACL del usuario que corre el broker, y el valor no aparece en logs ni en líneas de comando. Los dos nombres son parte del contrato: no cambian sin nota en §12.

**No leas `ai-broker/dashboard_admin_token`.** Esa entrada es del operador, para fijar un token estable, y el broker solo la consulta como *fallback*. La que se refresca en cada arranque es `session_admin_token`.

**Qué hacer ante un `401`/`403`.** Volver a leer la fuente y reintentar **una** vez es el comportamiento correcto: casi siempre significa que el broker se reinició y rotó el token. Si el segundo intento vuelve a fallar, es un problema real de credencial y no un reinicio — no entres en bucle de reintentos. Y recuerda que tus tareas siguen ahí (ver arriba).

**Si `publish_session_token` está en `none`** (el default), no hay fuente local que leer: el token solo existe en la consola del broker. Habla con quien opera el broker antes de construir sobre esto.

### 3.2 Tokens de cliente

El token de administración lo abre todo: configuración, borrado de modelos, reordenar la cola, el panel. Una app que solo manda trabajo no necesita nada de eso. Para ella está el **token de cliente**, anunciado en `capabilities.client_tokens`.

**Qué abre.** Solo las rutas de trabajo:

- crear, leer y cancelar tareas, con sus `invocations`, `artifacts` y `tool_results`;
- `GET /api/v1/groups/{group}`;
- subir y leer ficheros (`/api/v1/files`);
- `POST /api/v1/system1/judge`;
- `GET /api/v1/auth/check`.

Todo lo demás protegido responde `403 ADMIN_AUTH_REQUIRED`, con el cuerpo bien o mal formado: la cola (`PATCH`), el despachador, el uso, las métricas, el panel, la documentación del API y la gestión de tokens.

**Solo sobre lo suyo.** Cada tarea y cada fichero guardan quién los creó:

- **Lo ajeno no existe:** una tarea o un fichero de otro cliente responde `404 TASK_NOT_FOUND` / `FILE_NOT_FOUND`, igual que si no existiera.
- **Adjuntos:** adjuntar un fichero ajeno da `404 ATTACHED_FILE_NOT_FOUND`.
- **Idempotencia:** las claves son de cada cliente. Dos apps pueden usar `informe-42` sin pisarse, y ninguna puede averiguar las del otro.
- **Deduplicación de ficheros:** solo dentro del mismo cliente. El mismo documento subido por dos apps da dos `file_id`.
- **Grupos:** un grupo es el par (cliente, nombre). `GET /api/v1/groups/{group}` cuenta solo tus tareas, y `depends_on_group` solo espera a las tuyas.
- **Dependencias:** en `depends_on`, la tarea de otro cliente cuenta como desconocida: no bloquea y te llega el aviso de siempre.
- **El operador** (token de administración) lo ve todo. Su vista de un grupo suma las tareas de todos los clientes con ese nombre.

**Cómo se envía.** En la misma cabecera de siempre, o como Bearer:

```http
X-Admin-Token: abk_…
Authorization: Bearer abk_…
```

Una app que ya habla con el broker no cambia código: solo el valor del token. `GET /api/v1/auth/check` dice cuál tienes:

```json
{ "authenticated": true, "auth_required": true, "scope": "client", "client_name": "knowledge-orchestrator" }
```

Con el token de administración, `scope` es `"admin"` y `client_name` es `null`.

**No caduca con los reinicios.** Al contrario que el de administración (§3), un token de cliente vive en la base del broker hasta que el operador lo revoca. Un reinicio del broker ya no deja a la app con `403`.

**Gestión (solo con el token de administración):**

| Petición | Qué hace |
|---|---|
| `POST /api/v1/admin/client-tokens` con `{"name": "knowledge-orchestrator"}` | Emite un token. Responde `201` con `token`: **es la única vez que se ve**, el broker solo guarda su hash. Nombre: 1-64 caracteres `A-Za-z0-9._-`; `409 CLIENT_TOKEN_NAME_TAKEN` si ya hay uno activo con ese nombre |
| `GET /api/v1/admin/client-tokens` | Lista los tokens: `id`, `name`, `token_prefix` (los primeros caracteres), `created_at`, `last_used_at`, `revoked_at`, `active`. Nunca el token |
| `DELETE /api/v1/admin/client-tokens/{id}` | Revoca el token: deja de valer en la siguiente petición. Sus tareas y ficheros siguen ahí, y el operador los ve |

Para rotar el token de una app: revoca el viejo y emite otro con el mismo nombre. Desde la consola del PC del broker, `scripts\client_tokens.py` hace lo mismo con el token de administración del llavero.

**Sin token de administración configurado** (loopback, u opt-out LAN), el broker sigue abierto como siempre: todo el mundo es operador y los tokens de cliente no restringen nada.

---

## 4. La decisión más importante: la clasificación de datos

En las peticiones de tareas, es el campo que determina la frontera de datos. Declara qué es el contenido que envías y el broker deriva de ahí a qué modelos puede ir:

```json
{ "risk": { "data_classification": "internal" } }
```

| Valor | ¿Puede salir a la nube? | Proveedores elegibles | Skills con salida a red |
|---|---|---|---|
| `public` | sí | todos los configurados | sí |
| `internal` | sí | todos los configurados | sí |
| `confidential` | **no** | solo locales | **no** |
| `local_only` | **no** | solo locales | **no** |

Default si no lo envías: `internal`.

**Esto es una restricción, no una recomendación.** Con `confidential` o `local_only`, un `target_model` que apunte a un proveedor externo hace que la petición falle en validación; no se degrada en silencio a otro modelo.

**La frontera cubre las herramientas, no solo los modelos.** De poco sirve elegir un modelo local si el agente manda tu consulta a un buscador: bajo frontera local, `web_search` y `fetch_url` se rechazan igual que un proveedor cloud (§6.3). La lista exacta está en `capabilities.agent_skills_egress`.

### Si quieres controlar más fino

Puedes seguir enviando los campos de siempre en `model_requirements`, y mandan sobre la derivación:

```json
{
  "model_requirements": {
    "cloud_allowed": false,
    "allowed_providers": ["ollama", "lmstudio"]
  }
}
```

Con un límite que no se cede: **una clasificación restrictiva no se puede abrir con `cloud_allowed: true`**. Si declaras `confidential`, la tarea se queda en local aunque pidas lo contrario.

Omitirlos es lo normal y lo recomendado: si los envías, tienes dos sitios que mantener coherentes.

**Los juicios directos System-1 tienen su propia petición** (§15.1): no admiten `risk` ni `model_requirements`, y usan `cloud_allowed: false` por defecto. Si tu aplicación parte de datos `confidential` o `local_only`, debe conservar ese `false`. El enrutado System-1 automático de una tarea sí hereda su frontera derivada.

---

## 5. Crear una tarea

```http
POST /api/v1/tasks
Content-Type: application/json
```

La petición más pequeña que funciona:

```json
{
  "idempotency_key": "mi-app:informe-42",
  "content": { "prompt": "Resume este texto: ..." }
}
```

Todo lo demás tiene default. Respuesta `202`:

```json
{
  "task_id": "task_9f2c…",
  "status": "queued",
  "execution_strategy": "single",
  "execution_preset": "fast",
  "selection_mode": "auto",
  "status_url": "/api/v1/tasks/task_9f2c…",
  "cancel_url": "/api/v1/tasks/task_9f2c…"
}
```

### 5.1 Campos de primer nivel

| Campo | Tipo | Default | Notas |
|---|---|---|---|
| `idempotency_key` | string **obligatorio** | — | 1–240 caracteres, solo `A-Za-z0-9._:-`. Ver §5.2 |
| `request_id` | string \| null | `null` | Tu identificador de correlación; el broker lo devuelve tal cual |
| `inference_kind` | `chat` \| `embedding` | `chat` | `embedding` exige estrategia `single` y `output.format: "json"`; desde 2.12 sin `json_schema`. Admite lote con `content.inputs` (§5.10) |
| `content` | objeto **obligatorio** | — | §5.3 |
| `output` | objeto | markdown/es | §5.4 |
| `generation` | objeto | 0.3 / 4000 | `temperature` 0–2, `max_output_tokens` ≥ 1, `seed`, `top_p`. Ver §5.7 |
| `model_requirements` | objeto | ver §4 y §5.5 | |
| `execution` | objeto | `single`/`fast` | §6 |
| `risk` | objeto | `internal` | §4 |
| `priority` | int 0–1000 | `100` | **Menor valor = antes en la cola.** Al encolar, la tarea entra delante de la primera pendiente menos urgente; entre iguales, orden de llegada. Un agente en marcha le cede el turno entre iteraciones. Ver §5.1.1 |
| `prompt_compression` | `off` \| `light` \| `medium` \| `aggressive` \| null | `null` | `null` = usar la política global del broker |
| `group` | string \| null | `null` | Etiqueta de esta tarea, para que otras puedan esperarla en bloque. Ver §5.6 |
| `depends_on` | lista de task_id | `[]` | Tareas que deben terminar antes que esta. Máximo 64 |
| `depends_on_group` | string \| null | `null` | Grupo que debe estar drenado antes que esta |
| `exclude_from_model_learning` | bool | `false` | Esta tarea no alimenta las métricas del router. Ver §5.8 |
| `auxiliary_invocations` | bool | `true` | `false` = solo el modelo que responde ve este contenido. Ver §8.4 |

La validación es estricta (`extra="forbid"`): **un campo que no exista en el contrato hace fallar la petición con `422`**, no se ignora. Es deliberado — un typo en un nombre de campo es un error silencioso caro.

### 5.1.1 Prioridad

El broker ejecuta **una inferencia a la vez**; `priority` decide quién va después. Úsala para las apps que necesitan respuesta rápida (p. ej. `10`) y deja `100` para el trabajo normal, o sube a `500` el trabajo de fondo que puede esperar.

- **Se aplica al encolar.** La tarea se coloca delante de la primera tarea pendiente con número mayor; las de igual prioridad conservan el orden de llegada.
- **Un agente cede el turno entre iteraciones.** Si la tarea en marcha es `strategy: agent` (explícita, no `auto`), al cerrar cada iteración mira si espera algo más urgente; si lo hay, congela su conversación, vuelve a la cola detrás de lo urgente y luego sigue donde quedó, sin repetir trabajo. Se ve como el evento `agent.yielded`. El operador puede apagarlo con `processing.yield_to_urgent_tasks`.
- **Un `mixture_of_agents` cede entre oleadas.** Con `strategy: mixture_of_agents` explícita, cede al cerrar cada oleada de proponentes (en `fast`, entre un proponente y el siguiente) y, si le queda segunda ronda, tras la primera síntesis. Guarda las propuestas, los modelos elegidos y el plan, y al retomar no repite ninguna llamada ni vuelve a elegir modelos. Se ve como los eventos `consensus.yielded` y `consensus.resumed`.
- **Un map-reduce cede entre fragmentos y entre reducciones.** Con `strategy: single` explícita y `long_context: "map_reduce"`, cede al terminar cada fragmento y cada grupo de reducción. Guarda el modelo, la ventana y los resultados parciales; al retomar vuelve a trocear el documento y, si el troceado no coincide con el guardado (por ejemplo, porque el adjunto se convirtió distinto), descarta lo guardado y empieza de cero. Se ve como los eventos `chunking.yielded`, `chunking.resumed` y, si descarta, `chunking.checkpoint_discarded`.
- **El resto no se interrumpe:** una tarea `single` normal es una sola llamada y corre hasta el final. Tampoco se corta una llamada en curso: la iteración del agente, la oleada, la síntesis, el fragmento o la reducción terminan antes de ceder. La segunda ronda de un consenso y la reducción final de un map-reduce tampoco ceden.
- **Pasa por delante de una reserva por memoria** cuando es más urgente que la tarea reservada y esta aún no puede reintentar.
- Al **reanudar** tras `waiting_for_tools`, la tarea vuelve según su prioridad y su hora de llegada.
- El **reordenado manual** del panel o de la API tiene la última palabra: mover una tarea a mano la deja donde se dijo.
- **Los embeddings tienen su propia cola** (2.12, si `capabilities.embedding_lane` no es `null`): no esperan a la inferencia en curso y la prioridad ordena dentro de su carril. Un embedding de pregunta a `1` pasa delante de un indexado masivo a `100`. Ver §5.10.

### 5.2 Idempotencia

`idempotency_key` es tu seguro contra reintentos y contra enviar dos veces lo mismo.

- Mismo `idempotency_key` + **mismo cuerpo** → `200` con la tarea original y **su estado actual** en `status` (puede ser ya `completed`, `failed` o `cancelled`). No se crea nada nuevo. Solo una creación nueva responde `202` con `status: "queued"`.
- Mismo `idempotency_key` + **cuerpo distinto** → `409 IDEMPOTENCY_CONFLICT`.

La comparación es sobre un hash canónico del cuerpo completo, así que un cambio en cualquier campo cuenta como cuerpo distinto. Usa una clave estable por unidad de trabajo de tu dominio (`"mi-app:factura-42:resumen"`), no un UUID nuevo en cada intento: eso anula la protección.

### 5.3 `content`

| Campo | Tipo | Notas |
|---|---|---|
| `prompt` | string **obligatorio** salvo en un lote | Mínimo 1 carácter |
| `inputs` | lista de string | Solo con `inference_kind: "embedding"`: lote de textos, un vector por texto (§5.10). **Excluyente con `prompt`**: si llegan los dos, `422` |
| `attachments` | lista | Solo ficheros ya ingeridos. Ver §7 |
| `metadata` | objeto libre | Se persiste con la tarea; el panel usa `origin` para etiquetar la procedencia |

#### Datos frente a encargo: cómo marcar lo que no son instrucciones

Antes de enrutar, el broker decide si la tarea pide que **salga** una imagen (generarla o editarla) o el texto que hay dentro de una (OCR). Para eso solo lee las palabras de quien pide. Si lee un documento que *habla* de imágenes, la tarea acaba en `IMAGE_GENERATION_UNSUPPORTED` aunque nadie pidiera dibujar nada.

La regla, que aplica `petition_text` en `app/task_classifier.py`, es esta:

- **Cuentan como encargo** el texto suelto y el contenido de estos envoltorios: `user_request`, `system_instructions`, `instructions`, `instrucciones`, `request`, `peticion`, `task`, `tarea` y `prompt`. Se abren hasta el fondo, así que un bloque de datos puede ir dentro de `<user_request>`.
- **Cualquier otra etiqueta con apertura y cierre es dato** y no se lee: `<transcripcion>`, `<documento>`, `<titulo>`, `<fragmento>` o `<untrusted_document>`, por ejemplo. El nombre es libre (letras, cifras y `_`), y el bloque puede llevar atributos.
- También se ignoran los documentos adjuntos que expande el broker y los bloques de contexto `<…history…_json>`, `<…memory…_json>`, `<…scope…_json>`, `<…attachment…_json>` y `<…context…_json>`.

```text
<system_instructions>Convierte la fuente en apuntes.</system_instructions>
<titulo>Generar imágenes con MCP</titulo>
<user_request>Haz los apuntes.
<transcripcion>… con MCP puedes generar imágenes y vídeos …</transcripcion>
</user_request>
```

Este prompt **no** pide una imagen. Sin la etiqueta `<transcripcion>`, el texto pegado dentro de `<user_request>` es indistinguible de lo que pides, y «puedes generar imágenes» lo es todo.

Dos cosas que te tocan a ti:

- **Un bloque sin etiqueta de cierre no es un bloque.** Si recortas la fuente, recorta antes de envolverla.
- **Si el dato puede contener tus etiquetas** (una transcripción que diga `</transcripcion>`), neutralízalas antes de enviar. Si no, el resto del dato queda fuera del bloque y vuelve a contar como encargo. El broker no puede distinguir un cierre legítimo de uno inyectado.

Esto solo decide la detección de imagen y OCR. **No protege del modelo**: un modelo puede seguir obedeciendo una instrucción escrita dentro del dato. Para el tipo de tarea (código, contexto largo) sí cuentan los adjuntos: un `.py` adjunto hace de la tarea una de código.

### 5.4 `output`

| Campo | Valores | Default |
|---|---|---|
| `format` | `markdown` \| `text` \| `json` | `markdown` |
| `json_schema` | objeto | **obligatorio si `format: "json"`**, salvo en `inference_kind: "embedding"`, donde no se usa (2.12) |
| `language` | string 2–16 | `"es"` |

Con `format: "json"` el broker avisa si el modelo elegido tiene verificado por sondeo que **no** soporta salida estructurada.

`language` solo manda donde el broker ya escribe un system prompt propio: `agent` y `mixture_of_agents` (proponentes y árbitro), donde se añade la instrucción de redactar la respuesta final en ese idioma sea cual sea el de la petición o el de las fuentes consultadas. En `single` sigue siendo **metadata inerte**: esa inferencia es transparente por contrato —no recibe system prompt— y el broker no reescribe tu prompt, así que si necesitas fijar el idioma en `single`, dilo en el texto. El valor debe ser una etiqueta de idioma (`es`, `pt-BR`, `zh_Hans`); cualquier otra cosa se ignora entera en vez de sanearse. El texto literal de cada system prompt que el broker escribe está en [`System_Prompts.md`](System_Prompts.md).

### 5.5 `model_requirements`

| Campo | Tipo | Default | Notas |
|---|---|---|---|
| `preferred_model` | string \| null | `null` | Preferencia blanda por nombre de modelo |
| `target_model` | objeto \| null | `null` | Modelo exacto: `{provider, deployment, model}` |
| `fallback_allowed` | bool | `true` | Con `false`, si el modelo exacto no está disponible la tarea **falla** en vez de sustituirlo |
| `cloud_allowed` | bool \| null | `null` (derivado) | §4 |
| `allowed_providers` | lista \| null | `null` (sin restricción) | §4 |
| `max_cost_usd` | float ≥ 0 \| null | `null` | Presupuesto duro: corta la ejecución con `BUDGET_EXCEEDED` |

**Sobre elegir modelo tú mismo:** puedes hacerlo con `target_model`, pero lo normal es no hacerlo. El broker ordena los candidatos por **tiempo esperado hasta una respuesta correcta**, medido en tu propia máquina; fijar un modelo a mano desactiva esa optimización. Úsalo cuando el modelo sea parte del requisito (una comparativa, una reproducción exacta), no por costumbre.

### 5.6 Dependencias entre tareas

El caso que las motiva: subes un documento, se indexa en cientos de tareas de embedding, y la pregunta sobre ese documento **no debe correr hasta que el índice esté entero**. Si la envías antes, se responde con un índice a medias y la respuesta parece buena.

Dos formas de declararlo, combinables:

```json
{ "depends_on": ["task_abc", "task_def"] }
```

```json
{ "group": "idx-doc7" }        // en cada tarea de indexado
{ "depends_on_group": "idx-doc7" }   // en la pregunta
```

El grupo existe porque enviar los cientos de identificadores en cada pregunta no es viable. Una tarea **no puede** depender de su propio grupo (`422`): sería esperarse a sí misma, y las tareas del índice se bloquearían entre ellas.

**Mientras espera**, la tarea queda en `waiting_for_dependencies`. Es hermano de `waiting_for_memory`: no es un fallo, **no consume el workflow único** —el resto de la cola sigue avanzando, que es lo que permite que su propia dependencia corra— y no pierde su sitio en la cola. El panel muestra a qué espera.

**Reglas que conviene conocer antes de usarlo:**

| Situación | Qué hace el broker |
|---|---|
| La dependencia termina `failed` o `cancelled` | La considera resuelta y **sigue adelante**, con un aviso en `result.warnings`. Esperar eternamente a algo que ya no va a terminar sería peor |
| El `task_id` no existe | No bloquea (no se puede esperar a algo que no está) y lo dice en `result.warnings` |
| La espera supera `execution.timeout_seconds` | **Se ejecuta igual**, con un aviso en `result.warnings` y un evento `task.dependency_timeout` |
| Se crean tareas del grupo *después* de que la que espera haya sido reclamada | No las espera: el grupo se evalúa en cada reclamo sobre lo que existe en ese momento |

Es decir: **la dependencia ordena, no condiciona**. En ningún caso una dependencia incumplida hace fallar tu tarea; siempre acaba ejecutándose. Si para tu caso una dependencia rota debe impedir la respuesta, tienes que mirar `result.warnings` y decidir tú — por eso el aviso viaja en el resultado y no solo en los eventos.

Un grupo que no drena nunca no cuelga la cola: cada tarea que espera tiene su propio tope y acaba pasando.

---

### 5.7 Reproducibilidad: `seed` y `top_p`

`generation` admite dos campos más, ambos opcionales:

| Campo | Tipo | Default | Notas |
|---|---|---|---|
| `seed` | int ≥ 0 \| null | `null` | Semilla de muestreo |
| `top_p` | float 0–1 \| null | `null` | Muestreo por núcleo. Fuera de rango → `CONTRACT_VALIDATION_FAILED` |

**`null` significa «no enviar el campo»**, no «enviar el valor por defecto del proveedor». Una petición sin `seed` produce exactamente el mismo cuerpo hacia el modelo que antes de que estos campos existieran: si no los usas, no cambia nada para ti.

**El broker no promete que la semilla se aplique.** Que un modelo la honre depende de su runtime, y eso no es observable desde fuera. Lo que sí se declara es qué se envió, por invocación (§8.1):

| `seed_status` | Significa |
|---|---|
| `not_requested` | No pediste semilla |
| `sent` | El broker la incluyó en la petición al proveedor |
| `unsupported` | Ese endpoint no tiene por dónde llevarla (p. ej. `embeddings`); pedirla no cambió nada |

Si mides reproducibilidad, **mira `seed_status` antes de dar por buena una comparación**: una semilla aceptada en silencio y descartada por debajo es peor que no tenerla.

**Razonamiento apagado por el broker (2.12, solo Ollama).** La telemetría de la invocación puede traer además `generation.thinking`. Solo aparece cuando el broker mandó `think: false` a un modelo que razona; si no está, el modelo usó su comportamiento por defecto:

| `thinking` | Significa |
|---|---|
| `disabled_short_budget` | `max_output_tokens` < 512: razonando no le habría quedado sitio para responder |
| `disabled_after_runaway` | El modelo gastó todo el presupuesto razonando y no respondió; el broker repitió **una vez** sin razonamiento. `tokens_output` suma los dos intentos |
| `disabled_known_runaway` | Ese modelo se desbocó razonando en las últimas 24 h **con el mismo tipo de tarea** (código, prosa, contexto largo), así que se le llamó directamente sin razonamiento. Desbocarse con código no le apaga el razonamiento al resumir un documento |

No hay campo de petición para pedirlo: es un rescate del broker, no una opción. Si comparas calidad entre invocaciones del mismo modelo, sepáralas por este campo, porque sin razonamiento la respuesta es otra.

### 5.8 Tráfico que no debe enseñar al broker

`exclude_from_model_learning: true` marca una tarea como **no representativa**.

El problema que resuelve: el broker aprende de lo que pasa. Cada invocación mueve la tasa de fiabilidad del modelo, su latencia media y su cercanía a la cuarentena. Si sometes a un modelo a prompts deliberadamente difíciles —contexto extremo, instrucciones contradictorias, entradas adversariales— le estás bajando la nota al modelo en producción por hacer justo lo que esperabas que hiciera. Con este marcador, **medir un modelo deja de degradarlo**.

Qué hace exactamente:

- **No** cuenta para `model_stats`, la cuarentena, la estimación de tiempo ni la elección de aspirante del sondeo en sombra.
- **Sí** consume presupuesto, cuota, semáforo y VRAM como cualquier otra tarea, y **sí** aparece en coste, uso y panel. Está excluida del aprendizaje, no de la contabilidad.

Es un campo de primer nivel a propósito, y no una etiqueta dentro de `content.metadata`: esa metadata es opaca por contrato, y hacer que el router dependa de una cadena libre sería un acoplamiento que nadie podría sospechar leyendo el código. Anunciado en `capabilities.exclude_from_model_learning`.

**No lo confundas con `auxiliary_invocations: false` (§8.4).** Los dos apagan el sondeo en sombra, pero por razones distintas y con alcances distintos: este dice «no aprendas de esta tarea» y afecta a todas las métricas del router; aquel dice «solo el modelo aprobado puede ver este contenido» y no toca el aprendizaje de nada más. Si lo que te preocupa es quién ve el prompt, usa el segundo: es el que promete eso, y el que seguirá prometiéndolo si mañana el broker aprende de otra forma.

---

### 5.9 Lanzar una tanda y seguirla

Si vas a mandar decenas o cientos de tareas —una evaluación, un índice—, **mándalas todas de golpe con el mismo `group`** y deja que la cola durable las ordene. No esperes a que termine una para enviar la siguiente: el broker ejecuta una cada vez de todos modos (es su invariante), así que esperar no protege la máquina, solo desaprovecha la cola y deja el panel vacío mientras trabajas.

Para seguirla no hace falta sondear N identificadores:

```http
GET /api/v1/groups/{group}
```

| Campo | Contenido |
|---|---|
| `total` | Tareas de la tirada |
| `pending` | En cola o esperando (memoria, dependencias, herramientas) |
| `active` | Ejecutándose ahora |
| `completed`, `failed`, `cancelled` | Cómo acabaron |
| `finished` | `true` cuando ninguna sigue viva. **Es el campo que hay que sondear** |
| `created_at`, `updated_at` | Cuándo empezó la tirada y cuándo se movió por última vez |

`finished: true` significa terminada, **no** exitosa: una tirada con fallos también termina. Mira `failed` para eso.

Un grupo sin ninguna tarea devuelve `404 GROUP_NOT_FOUND` en vez de ceros, para que un nombre mal escrito no parezca una tirada ya acabada. Anunciado en `capabilities.task_group_status`.

---

### 5.10 Embeddings en lote y carril propio

*Contrato 2.12.* Antes de enviar un lote comprueba `contract_version >= "2.12"` y que `capabilities.embedding_batch_max` existe. Un broker anterior no anuncia ninguna de las dos cosas: con él, manda un texto por tarea.

**Lote.** Pon los textos en `content.inputs` y no mandes `content.prompt`:

```json
{
  "idempotency_key": "ko:indice:nota-42:v3",
  "inference_kind": "embedding",
  "content": { "inputs": ["fragmento 1…", "fragmento 2…", "fragmento 3…"] },
  "output": { "format": "json" },
  "model_requirements": {
    "target_model": { "provider": "ollama", "deployment": "local", "model": "bge-m3:latest" },
    "fallback_allowed": false
  },
  "risk": { "data_classification": "local_only" },
  "priority": 100
}
```

- Como máximo `embedding_batch_max` textos (64 por defecto). Más → `422 EMBEDDING_BATCH_TOO_LARGE` con `batch_max` en el detalle.
- `result.embeddings` trae un vector por texto, **en el mismo orden que `inputs`**. La petición de un solo texto (`content.prompt`) sigue devolviendo `result.embedding` como antes.
- **Un lote, un modelo.** El lote entero se calcula con un solo modelo, que no se cambia a mitad. Si ese modelo no está disponible, falla el lote entero.
- **Nada se trunca.** Si un texto no cabe en el contexto del modelo, la tarea falla con `EMBEDDING_INPUT_TOO_LONG`, `error.details.index` dice qué texto es y no se entrega ningún vector. Trocea ese texto y reenvía el lote. (El vector de un texto recortado parece válido y no lo es.)
- Los modelos `larm` no admiten lotes: `EMBEDDING_BATCH_UNSUPPORTED`.
- El artefacto final (`embedding_output`, `final: true`, §8.3) es un JSON con `embeddings` y `embedding_model`.

**Identidad del modelo.** Junto a los vectores, `result.embedding_model` trae `{provider, deployment, model, dimensions, digest, fingerprint_hash}`; `result.dimensions` repite la dimensión. Guarda `model` y `digest` con tu índice: si cambian, el espacio vectorial ha cambiado y hay que recalcular. Mezclar vectores de dos modelos da búsquedas basura sin ningún error visible. `digest` es el mismo valor que `execution_fingerprint.components.digest` (§8.2); puede ser `null` si el proveedor no lo publica.

**Carril propio.** Con `capabilities.embedding_lane` presente, las tareas `inference_kind: "embedding"` corren en su propio carril (`kind: "embedding"`) y no esperan a que termine la inferencia de chat en curso. `embedding_lane.max_parallel` es cuántas corren a la vez. Dentro del carril manda `priority` (§5.1.1): el embedding de una pregunta a prioridad `1` pasa delante de un indexado a `100`.

- **Memoria.** El modelo de embeddings pasa por el mismo planificador de memoria que el resto. Si cargarlo obligara a descargar el modelo de una inferencia en curso, la tarea espera en `waiting_for_memory`; nunca expulsa ese modelo.
- **Métricas.** Las invocaciones de embeddings cuentan en las métricas por modelo y en la cuarentena como cualquier otra, en su propio tipo de tarea (`embedding`), sin mezclarse con las de chat.
- Con el carril apagado (`embedding_lane: null`) todo funciona igual, pero los embeddings hacen cola con el chat.

## 6. Elegir estrategia

```json
{ "execution": { "strategy": "single", "timeout_seconds": 2400 } }
```

| Estrategia | Qué hace | Presets |
|---|---|---|
| `single` | Un modelo responde | `fast` |
| `mixture_of_agents` | Varios proponen, un árbitro sintetiza | `fast`, `slow` |
| `agent` | Bucle de herramientas hasta resolver | `fast` |
| `auto` | El broker clasifica la petición y elige | — |

Campos comunes:

| Campo | Default | Notas |
|---|---|---|
| `timeout_seconds` | `processing.default_task_timeout_seconds` (2400) | Plazo total de la tarea. Omitirlo hereda el plazo configurado en el broker; el techo `processing.task_timeout_seconds` manda sobre ambos |
| `long_context` | `"fail"` | Ver §6.4 |
| `scheduling` | `adaptive` | Solo relevante en `mixture_of_agents/slow` |

### 6.1 `single`

Sin más configuración. Es el default y cubre la mayoría de los casos.

### 6.2 `mixture_of_agents`

```json
{
  "execution": {
    "strategy": "mixture_of_agents",
    "preset": "slow",
    "max_proposers": 3,
    "selection": { "mode": "auto", "proposer_count": 3 },
    "proposer_skills": ["web_search", "calculator"]
  }
}
```

- `preset: "fast"` ejecuta los proponentes en serie; `"slow"` los paraleliza según la VRAM disponible.
- `selection.mode`: `auto` (el broker elige), `manual` (exige `proposers` **y** `arbiter` explícitos) o `hybrid`.
- `selection.arbiter_policy`: `strongest_available` (por defecto) elige el árbitro por su historial como árbitro en ese tipo de tarea y, a igualdad, por tamaño declarado; nunca por rapidez — el árbitro juzga, no responde. Incluye modelos cloud si la tarea los permite, así que puede no ser local. `fastest_available` lo elige con el mismo ranking por tiempo que a los proponentes. Cualquier otro valor se **rechaza** en la validación.
- `proposer_skills` da herramientas a los proponentes antes de proponer. **El árbitro nunca usa herramientas.** Solo válido en esta estrategia.
- Se necesitan al menos 2 proponentes con éxito o la tarea falla con `CONSENSUS_QUORUM_NOT_REACHED`.
  El error trae `message` con cuántos respondieron y por qué cayó cada uno, `retryable` (`true` si alguna baja fue transitoria; `false` si todas fueron fallos definitivos del modelo, que repetirían igual) y `skipped_proposers` con el detalle.
- Un modelo que como proponente (o como árbitro) acaba en fallo definitivo al menos el 30 % de las veces en los últimos 7 días, con 5 invocaciones o más en ese rol, deja de elegirse para ese rol en la selección automática; sigue disponible para `single`. Una selección `manual`, `required_proposers`, `target_model` o `preferred_model` mandan sobre esta regla.
- Entre los árbitros candidatos manda lo medido como árbitro en **ese tipo de tarea** (código, prosa, contexto largo), por niveles: primero los probados y fiables (al menos `model_quarantine.arbiter_proven_attempts` arbitrajes, 3 por defecto, con menos fallos definitivos que `role_max_failure_rate`); después los que aún no tienen pruebas suficientes; después los probados con más fallos; y al final los que fallan más de lo que aciertan. El tamaño declarado solo desempata dentro de cada nivel, así que un modelo más pequeño y fiable, como qwen3.8:27b en apuntes largos, va delante de uno mayor que hace eco. Para que los no probados lleguen a tener historial, en una fracción de las tareas (`routing.exploration_rate`) el mayor de ellos pasa delante de los probados, rematando antes al que ya tiene la prueba a medias; si falla, el árbitro tiene sustituto y, detrás, la degradación a la mejor propuesta. Nadie queda excluido por este orden. Las invocaciones del árbitro de una tarea con `exclude_from_model_learning: true` no cuentan en ese historial.
- El contexto de los modelos de LM Studio es el que tienen de verdad: el cargado, si están en memoria, o el que LM Studio usa al cargarlos bajo demanda (`jit_context_window`). Un modelo al que no le cabe el texto deja de ser candidato, en vez de fallar con un 400 a mitad de tarea.
- Si falla el árbitro, el broker prueba otro y si tampoco puede entrega la mejor propuesta (ver «El resultado»). Con `selection.arbiter`, `preferred_arbiter` o `allow_substitution: false` no se cambia de árbitro: solo se degrada.

**Segunda ronda (`max_rounds`).** Con `max_rounds: 2` los proponentes pueden ver la síntesis de la primera ronda y mejorarla, y el árbitro sintetiza otra vez sobre lo refinado. Es un **techo, no una orden**, igual que `max_proposers`:

| `max_judges` | Qué pasa con `max_rounds: 2` |
|---|---|
| `1` (por defecto) | Un juez puntúa la síntesis de la ronda 1. Solo se paga la segunda si baja del umbral. Coste típico: una invocación extra si la primera ronda ya era buena |
| `0` | Sin juez: la segunda ronda se gasta siempre. Coste: el doble de proponentes más otro árbitro |

**La segunda ronda no puede dejarte peor que la primera.** Si no queda presupuesto, no hay quorum, el árbitro cae o el contexto se desborda con la síntesis añadida, recibes la síntesis de la ronda 1 y la tarea termina `completed`. No hay ningún caso en que pedir dos rondas convierta en fallo una tarea que con una habría funcionado.

En el resultado, `consensus.rounds` te dice cuántas se ejecutaron de verdad y `consensus.confidence` la puntuación del juez (`null` si no lo hubo). El coste de la ronda 1 sigue contando en `usage` aunque su respuesta no sea la que recibes: se pagó.

### 6.3 `agent`

```json
{
  "execution": {
    "strategy": "agent",
    "agent": {
      "skills": ["web_search", "fetch_url"],
      "max_iterations": 6,
      "client_tools": []
    }
  }
}
```

- Skills disponibles: `web_search`, `fetch_url`, `calculator`, `current_datetime`, `run_code`. Confirma cuáles con `capabilities.agent_skills`.
- **Frontera de datos.** `web_search` y `fetch_url` sacan contenido de la tarea de esta máquina; el resto se resuelve dentro (el sandbox de `run_code` corre con `--network none`). Con `risk.data_classification` en `confidential` o `local_only`, pedirlas explícitamente —en `agent.skills` o en `proposer_skills`— falla la creación con `422`, igual que pedir un `target_model` cloud: da igual que el modelo sea local si el texto de la tarea sale igual. Si **no** eliges skills, la lista por defecto se acota sola a las locales y la tarea sigue adelante: un default del broker no debe hacer fallar tu petición. La lista exacta está en `capabilities.agent_skills_egress`.
- Con `strategy: "auto"` y frontera local, el meta-router no elige `agent` por señales de red (`needs_recent`, `has_url`): sin skills de red esa estrategia no puede cumplir su motivo. Sí lo sigue eligiendo por señal de cálculo, que se resuelve en la máquina.
- **Herramientas de servidores MCP**: `agent.mcp_servers: ["<id>"]` añade las herramientas de un servidor MCP configurado en el broker, con nombres `mcp__<servidor>__<tool>`. Los ids disponibles y su frontera de datos están en `capabilities.mcp_servers`; pedir uno inexistente, con MCP apagado, o uno `egress` bajo frontera local da `409`. Detalle en [`MCP_Servers.md`](MCP_Servers.md).
- `max_iterations`: 1–20, default 6. Acota las rondas **con** herramientas. Al agotarlas, el broker pide una última respuesta **sin** herramientas en vez de devolverte un mensaje de error con el trabajo hecho tirado: la tarea termina `completed`, con `result.agent.stop_reason: "max_iterations"` y `result.agent.final_turn: true`. Ese turno de cierre no suma en `result.agent.iterations` (que sigue respetando el tope) pero sí en `result.usage.invocations` y en el coste, porque es una invocación real. Si el turno de cierre también falla, recibes el mensaje de iteraciones agotadas y `final_turn: false`.
- Agotar `max_cost_usd` a media investigación no dispara turno de cierre —costaría por encima de un techo que tú fijaste como duro—: se te entrega lo último que llegó a decir el modelo, si dijo algo, seguido del aviso de presupuesto (`stop_reason: "budget_exhausted"`).
- La conversación del bucle se mide contra la ventana del modelo antes de cada vuelta y los resultados de herramienta más antiguos se recortan para que quepa. Si aun así no cabe, `stop_reason: "context_exhausted"` con lo último que dijo el modelo. Un `max_iterations` alto con `fetch_url` es la receta para llegar ahí: cada página descargada ocupa contexto que ya no se recupera.
- **Solo `inference_kind: "chat"` y no admite `output.format: "json"`.**
- Necesita al menos una skill o una `client_tool`.
- `run_code` requiere sandbox activo; si no lo está, la creación falla con `409 SANDBOX_DISABLED`.

Para herramientas propias de tu dominio, ver §9.

### 6.4 Documentos que no caben

Si los adjuntos exceden el contexto de todos los modelos elegibles, el comportamiento por defecto es **fallar explícitamente** con `CONTEXT_LIMIT_EXCEEDED`. El broker nunca trocea ni trunca en silencio.

Puedes autorizar el troceo:

```json
{ "execution": { "strategy": "single", "long_context": "map_reduce" } }
```

Solo con estrategia `single` o `auto`, `inference_kind: "chat"` y sin salida JSON. El resultado incluye `result.long_context` con el número de fragmentos y de invocaciones.

---

## 7. Adjuntar ficheros

Son **tres pasos**, y el segundo no se puede saltar… salvo con imágenes, que no
se convierten (ver *Adjuntar imágenes*, al final de esta sección).

### Paso 1 — subir

```http
POST /api/v1/files
Content-Type: multipart/form-data

file=@informe.pdf
describe_images=false        # opcional
ocr=false                    # opcional, solo tiene efecto en imágenes
data_classification=local_only # predeterminado: solo en este equipo
cloud_allowed=false          # predeterminado: sin autorización de nube
```

```json
{
  "file_id": "file_abc123",
  "status": "received",
  "created": true,
  "status_url": "/api/v1/files/file_abc123",
  "describe_images": false,
  "ocr": false,
  "data_classification": "local_only",
  "cloud_allowed": false,
  "privacy_policy_known": true
}
```

`created: false` significa que el registro del fichero ya existía. Si sus archivos
están íntegros se reutiliza; si faltan o están dañados se repara conservando el
`file_id` y puede volver a convertirse. Comprueba siempre `status` y espera a
`ready` antes de adjuntarlo.

#### Permiso de nube del documento

Omitir los campos de privacidad significa procesamiento local. Para autorizar
la nube, envía **ambos** `data_classification=internal` (o `public`) y
`cloud_allowed=true`. `confidential` y `local_only` rechazan ese permiso con
`422 FILE_PRIVACY_INVALID`. El permiso cubre el documento y las figuras y el
texto enviados para describirlas.

Una tarea también respeta el permiso de sus adjuntos. Un documento local
impide que la tarea use nube; si pide expresamente un destino o herramienta
externa incompatible, responde `409 ATTACHED_FILE_PRIVACY_CONFLICT`. Con varios
documentos se aplica la restricción más fuerte. El permiso de nube de un archivo
no anula la clasificación local de la tarea.

`privacy_policy_known=false` identifica documentos anteriores al registro de
esta política. Se restringen a uso local futuro, sin afirmar cómo se convirtieron
anteriormente. Para cambiar la autorización de una subida, sube otra copia con
la política deseada: no se modifica el permiso de un registro compartido con
tareas anteriores.

#### `describe_images` — el interruptor de las figuras

Decide si las figuras **embebidas en un documento** se extraen y se describen con un modelo de visión para que su contenido acabe en el Markdown. No afecta a las imágenes que adjuntas sueltas: esas no se convierten nunca.

| valor | efecto |
|---|---|
| omitido | hereda `ingestion.images.enabled` del broker |
| `true` | describe las figuras |
| `false` | las ignora: la conversión va **mucho** más rápida |

Es la parte cara de la ingesta —una llamada a un modelo por figura, además del renderizado de cada imagen—, y en un documento grande puede tardar más que todo lo demás junto. Cuando las imágenes son sellos, logotipos o decoración, `false` no pierde nada de información útil.

La respuesta y el estado del fichero devuelven siempre la política **ya resuelta**, así que sabes qué vas a recibir sin consultar la configuración del broker. En el Markdown de un fichero convertido sin descripciones, `meta.images_described` vale `false`: un documento sin descripciones no es lo mismo que un documento sin figuras.

**Efecto sobre la deduplicación**: la política forma parte de la identidad de la conversión. Una conversión *con* descripciones se reutiliza para quien las pide *sin* ellas —contiene todo lo que tendría la otra y algo más—, pero pedirlas cuando lo guardado no las tiene genera una conversión nueva, con su propio `file_id`.

#### Adjuntar imágenes

Una imagen (`.png .jpg .jpeg .webp .tiff .tif .bmp`) se sube igual que cualquier otro fichero, pero **no se convierte a texto**: se adjunta tal cual y la mira el modelo.

- La subida responde ya con `status: "ready"` — no hay conversión que esperar, así que el paso 2 sobra. No hay `markdown_url`.
- **TIFF y BMP se guardan como PNG** (ningún endpoint de visión los acepta). El `file_id`, el nombre y el contenido visible son los mismos; `meta.transcoded_from` lo deja anotado.
- Al despachar la tarea, el prompt recibe un manifiesto `<attached_image id name orden>` y la imagen viaja aparte hasta el modelo, en el formato que hable su proveedor.
- El broker **exige** que el modelo que atienda la tarea tenga visión. Si ninguno de los modelos disponibles para esa tarea la tiene, falla con `VISION_MODEL_UNAVAILABLE` y un mensaje que lo explica. Si el modelo con visión es de cloud, la tarea tiene que permitirlo (`model_requirements.cloud_allowed`, sujeto a la clasificación de datos).

#### Pedir el texto que hay dentro de la imagen (OCR)

Sube la imagen con `ocr=true`:

```http
POST /api/v1/files
Content-Type: multipart/form-data

file=@recibo.png
ocr=true
```

Esa imagen **sí** se convierte (nace `received`, hay que esperar a `ready`) y su `markdown_url` devuelve el texto reconocido. Es OCR de verdad, sin modelo de por medio: transcribe, no interpreta.

Al adjuntarla a una tarea viajan las dos cosas — la imagen para quien pueda verla, y la transcripción en un bloque `<attached_image_text>`.

**Y si no hay ningún modelo con visión**: cuando la petición va de leer lo que pone en la imagen ("extrae el texto", "¿qué pone aquí?", "transcribe", "hazle un OCR"), el broker corre el OCR en ese momento y responde con el texto en vez de fallar. Para cualquier otra pregunta sobre la imagen ("¿de qué color es el fondo?") sigue fallando con `VISION_MODEL_UNAVAILABLE`: un OCR no contesta eso, y fingir que sí sería peor que el error.

#### Pedir una imagen de salida

Si la petición pide **generar** una imagen ("genera una imagen de…", "dibújame…") o **modificar** una adjunta ("recorta la foto"), el broker solo considera modelos capaces de producir imágenes. Cuando no hay ninguno, la tarea falla con:

```json
{
  "code": "IMAGE_GENERATION_UNSUPPORTED",
  "message": "La petición pide generar una imagen y ningún modelo disponible para esta tarea sabe producir imágenes. …"
}
```

Cuando sí lo hay, las imágenes que devuelva se guardan como **artefactos** de la tarea (`image_output`), no dentro del resultado JSON: ese documento se lee entero en cada consulta del estado, y un PNG en base64 dentro lo convertiría en megabytes por sondeo.

**Cómo recogerlas:** `GET /api/v1/tasks/{id}/artifacts` las lista y `download_url` sirve los bytes (§8.3). Y `result.assistant_content` en ese caso trae un texto que lo dice (*"el modelo respondió con una imagen; está en los artefactos de la tarea"*): no lo enseñes como si fuera la respuesta al usuario sin más — el contenido de verdad es el artefacto.

La detección es deliberadamente conservadora: "resume la imagen adjunta" o "genera un diagrama de flujo" **no** cuentan como petición de imagen, porque un falso positivo tumbaría una tarea que el broker sabe atender.

### Paso 2 — esperar a que esté listo

```http
GET /api/v1/files/file_abc123
```

Estados: `received` → `converting` → `ready` | `failed`.

**Sondea hasta `ready`.** Una conversión puede tardar minutos (un PDF escaneado con OCR, un vídeo de una hora). Cuando llega a `ready`, la respuesta incluye `meta.tokens_estimate`: una cota superior de tokens que te sirve para elegir estrategia antes de encolar nada.

### Paso 3 — referenciar en la tarea

```json
{
  "idempotency_key": "mi-app:informe-42",
  "content": {
    "prompt": "Extrae los riesgos del informe adjunto",
    "attachments": [
      { "type": "broker_file", "metadata": { "file_id": "file_abc123" } }
    ]
  }
}
```

También vale `{"type": "broker_file", "uri": "broker://files/file_abc123"}`.

**Solo se admiten adjuntos `broker_file`.** No puedes mandar contenido en línea ni una URL externa: si lo intentas, `422`. Si el fichero aún no está `ready`, la tarea se rechaza con `409 ATTACHED_FILE_NOT_READY` — no se encola para esperar.

Dos comportamientos que conviene conocer:

- Con adjuntos, **la compresión de prompts pasa a `off`** salvo que la pidas explícitamente: comprimir tablas o código de un documento los corrompería.
- Un adjunto **tabular** (`.csv`, `.tsv`, `.xlsx`) no se inyecta en el prompt: llega como manifiesto y se procesa con código. Requiere la skill `run_code`, o la creación falla con `409 TABULAR_ATTACHMENT_REQUIRES_SANDBOX`.

---

## 8. Consultar el estado y leer el resultado

```http
GET /api/v1/tasks/{task_id}
```

```json
{
  "task_id": "task_9f2c…",
  "kind": "inference",
  "status": "completed",
  "request_id": "mi-correlacion-42",
  "created_at": "2026-07-26T10:00:00+00:00",
  "updated_at": "2026-07-26T10:00:07+00:00",
  "execution_strategy": "single",
  "execution_preset": "fast",
  "selection_mode": "auto",
  "progress": { "phase": "completed", "invocations_completed": 1, "invocations_total": 1 },
  "result": { "…": "…" },
  "error": null
}
```

### Estados

| Grupo | Estados |
|---|---|
| En espera | `queued`, `waiting_for_memory`, `waiting_for_dependencies` (§5.6) |
| En curso (inferencia) | `routing`, `planning`, `resource_planning`, `chunking`, `generating`, `proposing`, `evaluating`, `debating`, `synthesizing`, `verifying` |
| En curso (conversión) | `converting` |
| Pausada | `waiting_for_tools` (ver §9) |
| Terminales | `completed`, `failed`, `cancelled` |

**No hagas lógica sobre los estados intermedios concretos**: son etapas técnicas y pueden cambiar. Trata cualquier estado no terminal como "sigue trabajando". Los terminales sí son contrato.

`waiting_for_memory` (contrato 2.7) merece una nota porque **no es un fallo y no requiere que hagas nada**: la máquina no tiene memoria libre ahora mismo, así que la tarea ha cedido el turno conservando su sitio en la cola y volverá sola. Mientras espera, el broker adelanta a las tareas que sí quepan. Sigue sondeando igual que en `queued`. Si quieres explicarlo en tu interfaz, `GET /api/v1/queue` trae en esa tarea el objeto `memory_wait`: `model` (qué modelo pedía), `holders` (quién ocupa la memoria), `reason` (`model_slots` si el límite es de modelos cargados; `null` si es de memoria), `deferrals` (cuántas veces ha cedido el turno) y `retry_at` (cuándo vuelve a intentarlo). En el resto de tareas `memory_wait` es `null`. No incluye cifras de memoria, y **solo se rellena para el operador** (credencial de administración, o broker sin token): con un token de cliente o sin credencial llega `null`, porque revelaría qué modelos piden las tareas de otros clientes. La espera no caduca: si algo ajeno al broker retiene la memoria para siempre, la tarea seguirá esperando hasta que la canceles con `DELETE /api/v1/tasks/{id}` (§10).

El caso contrario sí es terminal: si el modelo pedido **pesa más que todo el presupuesto de memoria local configurado** (menos el margen de seguridad), la tarea falla al momento con `VRAM_MODEL_TOO_LARGE` en vez de esperar un turno que no llegaría nunca. Ojo con lo que este error no dice: no habla de la memoria libre real ni de otros procesos, solo compara el peso del modelo con el presupuesto.

Cuál es ese presupuesto depende de la máquina donde corra el broker. En GPU discreta es `resources.local_vram_budget_gb`, y un modelo mayor que la VRAM es terminal aunque Ollama supiera repartirlo a RAM. En máquinas de memoria unificada (APU, Apple Silicon) el operador declara `resources.unified_memory_budget_gb` con el pool completo, y entonces manda ese: ahí la VRAM es una porción de la misma RAM física, así que un modelo mayor que la VRAM se reparte y sigue siendo ejecutable. El mensaje de error dice siempre cuál de los dos techos ha cortado.

Ritmo de sondeo recomendado: cada 2–5 s. `progress.phase` e `invocations_completed`/`invocations_total` sirven para pintar avance.

### El esquema de esta respuesta

`progress` y `result` son objetos abiertos, así que conviene decir qué parte es promesa y qué parte es información. El **núcleo garantizado** está publicado como JSON Schema en `tests/fixtures/broker_task_state_response.schema.json`, y un test de contrato valida contra él las respuestas reales del endpoint: no puede quedarse obsoleto en silencio. Cópialo a tu repo si quieres validar en tu lado.

Lo que fija:

- Siempre: `task_id`, `kind`, `status`, `request_id`, `created_at`, `updated_at`, `progress.phase`.
- Con `kind: "inference"`: además `progress.invocations_completed` y `progress.invocations_total`.
- Con `status: "waiting_for_tools"`: `result.pending_tool_calls`, cada una con `id`, `name` y `arguments` (ver §9); y en la estrategia `agent`, `progress.agent_iteration` y `progress.agent_max_iterations`.
- Con `status: "failed"`: `error` con `code`, `message` y `retryable`.

**Cualquier otra clave de `progress` es informativa** —existe, puede ser útil para pintar, y puede cambiar o desaparecer sin subir versión de contrato—. Los contadores son un **agregado**: te dicen cuántas invocaciones van, no cuáles. El detalle por invocación tiene endpoint propio y tipado desde 2.9: §8.1.

`execution_summary` sí es contrato, y es la vía estable para saber quién respondió:

| Campo | Contenido |
|---|---|
| `requested_model` | El `target_model` que pediste, o `null` |
| `served_by` | El que respondió de verdad |
| `models_used` | Todos los que intervinieron |
| `fallback_used` | `true` si respondió uno distinto del pedido |

Es `null` mientras la tarea no ha elegido modelo y en el carril de ingesta. Los mismos datos siguen en `result` por compatibilidad, pero `result` no tiene contrato: no construyas lógica sobre él.

### El resultado

**`result` no está tipado en el OpenAPI y no va a estarlo.** Es `{"anyOf": [{"type": "object"}, {"type": "null"}]}`: un cliente que solo lea el contrato no puede saber en qué clave está la respuesta. Se queda así por compatibilidad —lleva versiones con la misma forma y hay clientes encima—, pero la vía con contrato para cada cosa es otra: **quién sirvió la tarea** está en `execution_summary`, **lo que costó cada llamada** en `/invocations` (§8.1) y **el entregable** en `/artifacts` con `final: true` (§8.3). Usa `result` para pintar la respuesta en pantalla; no lo uses como fuente de verdad de un sistema que tiene que rendir cuentas después.

Para `chat`:

| Campo | Contenido |
|---|---|
| `assistant_content` | **La respuesta**, para enseñarla. Para cerrar con trazabilidad usa `/artifacts` (§8.3) |
| `result_markdown` | Igual que el anterior (alias histórico) |
| `model_used` | `{provider, deployment, model}` que respondió |
| `models_used` | Todos los que intervinieron |
| `fallback_used` | `true` si no se pudo usar el modelo exacto pedido |
| `usage` | Tokens y coste reales |
| `inference_kind`, `output_format` | Eco de lo que pediste |

Para `embedding`:

| Campo | Contenido |
|---|---|
| `embedding` | El vector, si mandaste un solo texto en `content.prompt` |
| `embeddings` | Un vector por texto de `content.inputs`, en el mismo orden (2.12) |
| `dimensions` | Longitud de cada vector (2.12) |
| `embedding_model` | `{provider, deployment, model, dimensions, digest, fingerprint_hash}`: con qué espacio vectorial se calculó (2.12, §5.10) |
| `model_used`, `usage`, `inference_kind` | Como en `chat` |

Según la estrategia aparecen además `result.agent` (iteraciones, skills usadas), `result.long_context` (fragmentos) o el detalle del consenso.

**Los enlaces del agente vienen cotejados.** Si la respuesta de un `agent` cita URLs, el broker las compara con las que el agente llegó a mirar de verdad —las que pidió abrir con `fetch_url` y las que aparecieron en los resultados de sus skills— y lo deja en `result.agent.citations`:

| Campo | Contenido |
|---|---|
| `citations.cited` | Cuántos enlaces distintos cita la respuesta |
| `citations.unsupported` | Los que no salen de ninguna consulta del agente |

La comprobación es determinista (comparación de URLs normalizadas: sin `www.`, sin barra final, sin fragmento) y **no censura nada**: la respuesta se entrega íntegra y esto la acompaña. Un `unsupported` no vacío no significa que la respuesta sea falsa, significa que esos enlaces no los vio el agente en esta tarea — típicamente los recuerda de su entrenamiento, y ahí es donde suele haber URLs que ya no existen. El campo no aparece cuando la respuesta no cita ningún enlace, que es el caso normal.

**Un consenso puede llegar degradado.** Si el árbitro falla, el broker prueba otro y, si tampoco sintetiza, entrega la mejor propuesta en lugar de fallar: prefiere una respuesta sin contrastar a ninguna respuesta. Se ve en dos campos:

| Campo | Contenido |
|---|---|
| `consensus.synthesized` | `false` si respondió una propuesta porque ningún árbitro sintetizó |
| `arbiter_failures` | Los árbitros descartados, con `model`, `code` y `message` |

Con `synthesized: false`, `model_used` es el proposer que respondió y `consensus.warnings` lo dice en texto. Si tu interfaz presenta la respuesta como «consenso de N modelos», mira este campo antes: en ese caso contestó uno solo.

### 8.1 Telemetría por invocación

`GET /api/v1/tasks/{task_id}/invocations` — misma sesión y misma autorización que el resto de `/api/v1`. Devuelve `{task_id, items[]}`, una entrada por llamada a un modelo, en orden cronológico. Un `task_id` inexistente devuelve el mismo `404 TASK_NOT_FOUND` que `GET /api/v1/tasks/{id}`.

| Campo | Contenido |
|---|---|
| `invocation_id`, `role` | Identidad de la llamada. En `mixture_of_agents` hay una por proponente más la del árbitro (`role: "arbiter"`) |
| `contractual` | **`true` si esa llamada ejecuta el trabajo que pediste; `false` si es trabajo propio del broker.** Ver abajo |
| `model` | `{provider, deployment, model, role}` que atendió esa llamada |
| `status`, `error_code` | `completed`, `failed`, `started`… y el código del fallo si lo hubo |
| `tokens_input`, `tokens_output`, `cost_usd`, `latency_ms` | Lo que costó esa llamada, no el agregado de la tarea |
| `started_at`, `completed_at`, `created_at`, `updated_at` | Marcas de tiempo |
| `generation` | Parámetros **efectivos**: ver §5.7. Ojo: `max_output_tokens` puede ser menor que el pedido si hubo que recortarlo para caber en la ventana del modelo |
| `execution_fingerprint` | Con qué configuración se sirvió. Ver §8.2 |
| `excluded_from_model_learning` | Si esta invocación alimentó o no las métricas del router (§5.8) |
| `content_source` | De qué campo de la respuesta salió el texto. Ausente o `"content"` es lo normal; `"reasoning_content"` significa que el modelo dejó el contenido vacío y el broker rescató su razonamiento —la respuesta es válida, pero el modelo no la está entregando donde debe, y al **comparar modelos** eso importa—; `"image"`, que contestó solo con una imagen |
| `prompt_compression` | `{requested, effective}`: la compresión que pediste y la que se aplicó de verdad a esa llamada. Ver §8.5 |

No se recoge nada nuevo: es lo que el broker ya guardaba, ahora bajo contrato de cliente en vez de solo bajo el panel de administración. Anunciado en `capabilities.invocation_telemetry`.

**`role` y `status` están enumerados** (contrato 2.10, `capabilities.invocation_contract`), así que tu cliente puede validarlos contra el OpenAPI en vez de aceptar cualquier cadena:

| Campo | Valores |
|---|---|
| `role` | `single`, `agent`, `proposer`, `generalist`, `specialist`, `skeptic`, `analyst`, `reviewer`, `refiner`, `arbiter`, `chunk_map`, `chunk_reduce`, `confidence_judge`, `vision`, `shadow_probe`, `unknown` |
| `status` | `started`, `completed`, `failed`, `ambiguous`, `unknown` |

`unknown` no lo escribe el broker: es lo que verás si lees una base de datos escrita por una versión con más vocabulario que la que responde. Trátalo como "no lo reconozco", no como error.

**Usa `contractual`, no el nombre del rol.** Bajo un mismo `task_id` conviven las llamadas que ejecutan tu tarea y las que el broker lanza por su cuenta para aprender (§8.4). La regla es corta:

- **`contractual: false`** → no cuenta para tu factura ni para validar la política de ejecución de tu tarea. Hoy eso es solo `shadow_probe`, pero puede haber más mañana.
- **`contractual: true`** → es trabajo tuyo, aunque el rol no sea el que entrega la respuesta. `confidence_judge` y `arbiter` son tuyos: los pagas y respetan tu `model_requirements`.

Deducirlo del nombre del rol —una lista negra de cadenas en tu código— es exactamente lo que este campo viene a evitar: esa lista se rompe en silencio en cuanto el broker añade un rol, y el síntoma es que empiezas a validar tu política contra una llamada que no era tuya.

Ejemplo, en el caso que lo motivó:

```bash
curl -s -H "X-Admin-Token: $TOKEN"      http://<broker>/api/v1/tasks/task_712487.../invocations   | jq '[.items[] | select(.contractual)] | {llamadas: length,
        coste: (map(.cost_usd) | add),
        modelos: (map(.model.model) | unique)}'
```

### 8.2 Huella de ejecución

Un nombre de modelo **no es una identidad**. `qwen3:8b` de hoy y `qwen3:8b` de dentro de dos meses pueden ser binarios distintos. Y los pesos tampoco bastan: la misma red, con los mismos pesos, responde distinto si cambia la plantilla de chat, el tokenizador o el runtime. Actualizar Ollama puede reescribir la plantilla sin tocar un byte del modelo, y el `digest` seguirá siendo idéntico.

Por eso cada invocación y cada entrada del catálogo (`/api/v1/models/availability` y `/api/v1/models/context`) llevan un bloque:

```json
{
  "hash": "…",
  "components": {
    "digest":        {"value": "sha256:…", "status": "verificado"},
    "chat_template": {"value": "8f2c…",    "status": "verificado"},
    "system_fingerprint": {"value": null,  "status": "no_disponible"}
  }
}
```

- `hash` es **canónico y estable**: dos arranques del broker con la misma configuración dan el mismo valor. Si vas a comparar dos respuestas separadas en el tiempo, compara este campo.
- Cada componente declara su procedencia: `verificado` (obtenido del entorno de ejecución), `declarado` (dicho por la configuración, sin comprobar) o `no_disponible`.
- **`no_disponible` no es un hueco pendiente de rellenar.** En un modelo cloud la plantilla y el tokenizador no son observables, y eso es información real sobre el límite de lo que se puede afirmar de él. Ningún componente se deduce del nombre del modelo ni de ninguna heurística.
- La huella persistida es la **vigente en el momento de servir**, no la del catálogo actual: si el proveedor cambia a mitad de una tirada larga, se ve.

El conjunto de componentes es fijo: `provider`, `deployment`, `model` (capa declarada); `digest`, `quantization`, `parameter_size`, `family`, `tokenizer`, `chat_template`, `runtime`, `runtime_version` (capa técnica); `system_fingerprint`, `remote_model`, `api_version` (lo que dice de sí mismo un proveedor remoto). Anunciado en `capabilities.execution_fingerprint`.

**Extensiones versionadas.** Una huella puede traer además `extensions`, un objeto cuyas claves llevan versión. Hoy solo existe `larm.v1`, en los modelos servidos por LARM (§16): variante, huella técnica de LARM (`fingerprint_hash`) y sus componentes con el estado que les da LARM (`VERIFIED`, `DECLARED`, `UNAVAILABLE`), entre ellos el backend efectivo. `source: "lease"` indica que es la huella con la que se sirvió de verdad; `"catalog"`, la anunciada. Las extensiones entran en `hash`; una huella sin extensiones conserva exactamente el hash de siempre. Si no conoces una extensión, ignórala.

### 8.3 Artefactos: los ficheros que produce la tarea

```http
GET /api/v1/tasks/{task_id}/artifacts
```

```json
{
  "task_id": "task_abc",
  "items": [
    {
      "artifact_id": "art_9f2c…",
      "artifact_type": "image_output",
      "filename": "image_01.png",
      "media_type": "image/png",
      "size_bytes": 184320,
      "sha256": "…",
      "created_at": "2026-08-23T09:12:44Z",
      "download_url": "/api/v1/tasks/task_abc/artifacts/art_9f2c…",
      "available": true,
      "final": false
    }
  ]
}
```

`GET` sobre `download_url` devuelve los bytes con su `Content-Type`. Misma autorización que el resto de `/api/v1`.

**Esta es la vía canónica para recoger el entregable.** `result.assistant_content` (§8, «El resultado») es una comodidad: sirve para enseñar la respuesta, pero `result` no tiene esquema en el OpenAPI, así que un cliente que solo lea el contrato no puede saber en qué clave está el texto. Si lo que necesitas es **cerrar una unidad de trabajo con trazabilidad** —guardar el entregable, firmarlo, compararlo más tarde—, hazlo aquí: el artefacto viene tipado y con su `sha256`.

- **`final: true` marca el entregable.** Una tarea completada tiene exactamente uno, sea cual sea la estrategia: `single_output` (incluido map-reduce), `agent_output`, `synthesis_output` o `embedding_output`. Fíltralo por este campo y no por `artifact_type`: la lista de tipos crece con cada estrategia nueva, el booleano no.
- **Lo demás acompaña, no sustituye.** Un `image_output` con `final: false` es una imagen que produjo la tarea; cerrar con «el primer artefacto de la lista» te haría cerrar con el PNG.
- **El `sha256` cierra sobre los bytes exactos** que produjo el modelo, sin reescrituras de la plataforma que los guardó.
- **Qué hay aquí**: la respuesta final y la salida que no cabe en `result`, sobre todo las **imágenes** que devuelve un modelo (`image_output`). El resultado JSON se lee entero en cada sondeo del estado, así que un PNG en base64 dentro lo convertiría en megabytes por lectura: por eso los binarios van aparte.
- **`available: false`** significa que la fila existe y el fichero ya no: lo podó `persistence.artifacts_retention_days`, o se restauró una copia de la BD sin `state/tasks`. La descarga responde entonces `410`, no `404` — existió y se borró a propósito, que no es lo mismo que no haber existido nunca. Si tu aplicación guarda referencias a artefactos, cuenta con esto antes que con un 200 perpetuo.
- **`artifact_id` se resuelve contra la pareja (tarea, artefacto)**: pedir el artefacto de otra tarea da `404` aunque el identificador exista.

Anunciado en `capabilities.task_artifacts` y `capabilities.canonical_artifacts`.

### 8.4 Invocaciones auxiliares: quién más ve tu contenido

El broker mide los modelos de su catálogo para poder estimar cuánto tardarán. Medirlos sirviendo peticiones reales significaría hacerte esperar con un modelo del que no sabe nada, así que lo hace aparte: cuando tu tarea **ya ha terminado**, invoca a un aspirante con el mismo prompt solo para cronometrarlo y tira su salida. Es el **sondeo en sombra**, y aparece en tu telemetría como una invocación `role: "shadow_probe"` con `contractual: false` bajo tu propio `task_id`.

Conviene decir con precisión qué garantiza y qué no:

| Qué respeta | Detalle |
|---|---|
| `risk.data_classification` | Sí. Una tarea `confidential` o `local_only` solo puede sondear modelos locales |
| `model_requirements.cloud_allowed` | Sí, fail-closed: sin cloud solo entran despliegues locales |
| `model_requirements.allowed_providers` | Sí. El aspirante sale de la misma lista de proveedores que la selección real |
| Ventana de contexto y capacidades | Sí: misma cadena de elegibilidad que la invocación que te responde |
| `model_requirements.target_model` | **No por sí solo.** Un modelo exacto que admite fallback es una preferencia de enrutado, y el sondeo puede medir otro |
| Tu presupuesto (`max_cost_usd`) | No lo consume: el sondeo no se factura a tu tarea |

**Cómo apagarlo.** Hay dos vías, y la primera no necesita que cambies nada:

1. **Implícita** — `model_requirements.target_model` **con** `fallback_allowed: false`. Declarar un modelo exacto sin fallback es declarar que solo ese modelo debe ver el contenido, así que esa tarea no se sondea.
2. **Explícita** — `"auxiliary_invocations": false` en la petición. Vale para cualquier tarea, la fije o no a un modelo concreto. Úsala cuando la razón sea la exclusividad y no el enrutado.

Una tarea con `exclude_from_model_learning: true` (§5.8) tampoco se sondea: el sondeo existe solo para producir evidencia, y ahí esa evidencia no contaría.

```json
{
  "idempotency_key": "tarjeta-42",
  "content": {"prompt": "…"},
  "auxiliary_invocations": false,
  "model_requirements": {
    "target_model": {"provider": "lmstudio", "deployment": "local", "model": "laguna-xs-2.1"},
    "allowed_providers": ["lmstudio"],
    "fallback_allowed": false
  }
}
```

**Antes de encolar, mira `capabilities.auxiliary_invocations`.** Dice si el sondeo auxiliar está habilitado (el operador puede tenerlo apagado); `capabilities.auxiliary_invocations_optout` dice si acepta que lo apagues. Si tus contratos no lo toleran y el broker no ofrece el opt-out, rechaza la tarjeta ahí y no al leer la telemetría.

**Desde 2.11, consulta también `capabilities.system1_semantic_routing`.** El clasificador System-1 puede leer el prompt antes de elegir el modelo, incluso en modo sombra. `auxiliary_invocations: false` también desactiva esa clasificación automática. Un `target_model` explícito evita el enrutado semántico. Estos juicios se observan en `/api/v1/system1/metrics` (§15.7); no son filas de `/tasks/{id}/invocations`. Una llamada directa a `/system1/judge` es una petición independiente y explícita, y no se controla con el opt-out de otra tarea.

### 8.5 Eco de la compresión de prompt

El broker puede podar cortesías y relleno del prompt antes de enviarlo (`prompt_compression`, §5). Pedir `"off"` no bastaba para demostrar nada: era una petición sin acuse de recibo. Desde el contrato 2.10 cada invocación lo declara:

```json
"prompt_compression": {"requested": "off", "effective": "off"}
```

- **`requested`** — lo que pediste: `off`, `light`, `medium`, `aggressive`, o `broker_default` si no te pronunciaste y mandó la configuración del broker.
- **`effective`** — lo que se aplicó de verdad a **esa llamada**: `off`, `light`, `medium` o `aggressive`.

Los dos no siempre coinciden, y ahí está el valor del campo:

- `aggressive` se degrada a `medium` cuando el prompt viaja dentro de un loop de tools o hay `output.language` fijado (que lo está por defecto).
- El broker fuerza `off` en las invocaciones que procesan **contenido generado**: fragmentos de map-reduce, síntesis de segunda ronda, el juez de confianza. Por eso el eco va por invocación y no por tarea.
- `effective: "off"` cubre también las formas de no comprimir que no son una decisión de política: compresión global apagada, o prompt por debajo del mínimo de caracteres configurado.

**Si tu especificación exige probar que no hubo compresión**, la aserción es sobre las invocaciones contractuales:

```bash
curl -s -H "X-Admin-Token: $TOKEN"      http://<broker>/api/v1/tasks/$TASK/invocations   | jq -e 'all(.items[] | select(.contractual);
              .prompt_compression.effective == "off")'
```

`null` en filas anteriores al contrato 2.10 y en llamadas que no envían prompt de usuario. Anunciado en `capabilities.prompt_compression_echo`.

### Cuando falla

`status: "failed"` y `error` con `{code, message, retryable}`. **`retryable` te dice si tiene sentido reintentar**: un `PROVIDER_UNAVAILABLE` transitorio sí, un `CONTEXT_LIMIT_EXCEEDED` no.

### El campo `kind`

`inference` para tus tareas. `embedding` para las de `inference_kind: "embedding"` cuando el broker tiene el carril de embeddings encendido (2.12). `ingestion` aparece si consultas tareas de conversión de ficheros, que el broker también expone como tareas; en esas, `execution_strategy`, `execution_preset` y `selection_mode` son `null` — una conversión no tiene ejecución que describir. Si tu cliente asume que esos campos siempre traen valor, míralo antes.

---

## 9. Herramientas propias (passthrough)

Si el modelo necesita algo que solo tu aplicación sabe hacer —consultar tu base de datos, crear un ticket—, decláralo como `client_tool`. El broker **ofrece** la herramienta al modelo pero **no la ejecuta**: pausa la tarea y te devuelve la llamada.

```json
{
  "execution": {
    "strategy": "agent",
    "agent": {
      "skills": [],
      "client_tools": [
        {
          "name": "consultar_stock",
          "description": "Devuelve unidades disponibles de un artículo",
          "parameters": {
            "type": "object",
            "properties": { "sku": { "type": "string" } },
            "required": ["sku"]
          }
        }
      ]
    }
  }
}
```

Flujo:

1. La tarea pasa a `waiting_for_tools` y `result.pending_tool_calls` trae las llamadas con su `tool_call_id`.
2. Las ejecutas tú.
3. Devuelves los resultados:

```http
POST /api/v1/tasks/{task_id}/tool_results
{
  "tool_results": [
    { "tool_call_id": "call_1", "content": "42 unidades" }
  ]
}
```

4. La tarea vuelve a `queued` y el bucle continúa donde estaba.

Reglas: hasta 16 herramientas, nombres `^[A-Za-z0-9_-]+$` únicos, y **no pueden llamarse igual que una skill habilitada en esa misma tarea** — dos definiciones del mismo nombre en una llamada al modelo son ambiguas. Con `skills: []` la lista de nombres queda libre: puedes llamar `web_search` a tu propia búsqueda, que es el nombre con el que los modelos vienen entrenados. Debes responder a **todas** las llamadas pendientes en la misma petición o recibes `409`. `waiting_for_tools` no consume el slot de inferencia: la tarea puede esperarte indefinidamente sin bloquear la cola.

### Cuando la orquestación es tuya

Si tu aplicación quiere conservar el control del bucle —decidir qué se busca, con qué fuentes y cuándo parar— declara **todas** las herramientas como `client_tools` y deja `skills: []`. El broker aporta el razonamiento del modelo y tú ejecutas cada paso, así que ves cada subtarea con su nombre y sus argumentos en `result.pending_tool_calls` antes de resolverla. Es el punto medio entre pedir una inferencia suelta por paso (control total, sin agente) y entregar el bucle entero al broker con sus skills integradas (sin visibilidad del detalle: solo el agregado de `progress`).

`progress.agent_iteration` y `progress.agent_max_iterations` te dicen por qué vuelta del bucle vas. Ojo: **el tope de `max_iterations` cuenta el bucle entero**, pausas incluidas — al reanudar se sigue contando donde se quedó, no se reinicia. Con un máximo de 20, esa es la profundidad total de la investigación.

Reanudar **no te manda al final de la cola**: la tarea vuelve al sitio que le da su hora de llegada, por delante de lo que entró mientras tú ejecutabas la herramienta. Pausar para pedirte algo no degrada tu tarea, igual que no la degrada esperar memoria.

---

## 10. Cancelar

```http
DELETE /api/v1/tasks/{task_id}
```

Idempotente: cancelar algo ya terminal devuelve su estado sin error. Una tarea en curso se marca cancelada y se interrumpe entre invocaciones.

---

## 11. Errores

Para `POST /api/v1/system1/judge`, una petición inválida devuelve `422 CONTRACT_VALIDATION_FAILED` y la autenticación sigue §3. La falta de un juicio aceptable —incluido un servicio apagado, baja confianza o un proveedor caído— se expresa con **`200` y `accepted: false`**, no como tarea fallida. Consulta `reason_code` y `attempts`, y aplica tu alternativa (§15.4).

| HTTP | Código | Qué ha pasado | Qué hacer |
|---|---|---|---|
| `422` | `CONTRACT_VALIDATION_FAILED` | El cuerpo no cumple el contrato. Trae `fields` con las rutas exactas | Corregir. No reintentar igual |
| `409` | `IDEMPOTENCY_CONFLICT` | Misma clave, cuerpo distinto | Usar otra clave, o reenviar el cuerpo original |
| `409` | `ATTACHED_FILE_NOT_READY` | Adjunto aún convirtiéndose | Sondear `/files/{id}` y reintentar |
| `404` | `ATTACHED_FILE_NOT_FOUND` | El `file_id` no existe | Volver a subir |
| `409` | `INGESTION_DISABLED` | Este broker no acepta adjuntos | Comprobar `capabilities.file_ingestion` |
| `409` | `SANDBOX_DISABLED` | Pediste `run_code` sin sandbox | Comprobar `capabilities.sandbox_run_code` |
| `409` | `TABULAR_ATTACHMENT_REQUIRES_SANDBOX` | CSV/XLSX sin `run_code` | Usar `agent` o `mixture_of_agents` con `run_code` |
| `422` | `EMBEDDING_BATCH_TOO_LARGE` | `content.inputs` trae más textos que `embedding_batch_max` | Partir el lote |
| `429` | `QUEUE_FULL` | Cola llena | Backoff y reintentar |
| `401`/`403` | — | Falta o no vale el token admin | Revisar `X-Admin-Token` |

Errores **durante la ejecución** no son HTTP: la petición ya se aceptó con `202` y el fallo llega en `error` del estado de la tarea. Los que verás:

| Código | Significa | `retryable` |
|---|---|---|
| `MODEL_UNAVAILABLE` | No hay modelo elegible, o el exacto pedido no está | no |
| `CONTEXT_LIMIT_EXCEEDED` | La petición no cabe en el contexto | no — acorta o autoriza `map_reduce` |
| `CONTEXT_WINDOW_UNKNOWN` | El modelo exacto no declara su contexto | no |
| `BUDGET_EXCEEDED` | Se agotó `max_cost_usd` a mitad | no — sube el presupuesto |
| `CONSENSUS_QUORUM_NOT_REACHED` | Menos de 2 proponentes con éxito. `message` dice quién cayó y por qué | `true` si alguna baja fue transitoria |
| `PROVIDER_UNAVAILABLE` | Proveedor caído o apagado | **sí** |
| `PROVIDER_NOT_ALLOWED` / `CLOUD_NOT_ALLOWED` | La frontera de datos bloqueó el modelo | no — revisa §4 |
| `MODEL_CAPABILITY_MISMATCH` | El modelo no hace lo que pide la tarea (visión, JSON, tools) | no |
| `VISION_MODEL_UNAVAILABLE` | La tarea lleva imágenes y ningún modelo disponible puede verlas | no — habilita uno con visión |
| `IMAGE_GENERATION_UNSUPPORTED` | La tarea pide generar o modificar una imagen y nadie sabe producirlas | no |
| `PROMPT_ECHOED` | El modelo devolvió su prompt en vez de responder | no — el broker lo aparta tras dos veces |
| `DEGENERATE_OUTPUT` | El modelo se quedó repitiendo una frase hasta el final | no — igual que el anterior |
| `OUTPUT_TRUNCATED` | La respuesta se cortó al agotar `max_output_tokens` (`finish_reason`/`done_reason` = `length`). En `single` el broker prueba antes con los relevos; este error solo llega si todos se cortaron. Si el tope se había recortado para caber en la ventana del modelo, el mensaje lo dice y la tarea lleva el evento `generation.output_capped` | no — sube `max_output_tokens` o pide una respuesta más corta |
| `EMBEDDING_INPUT_TOO_LONG` | Un texto del lote no cabe en el contexto del modelo; `details.index` dice cuál. No se entrega ningún vector | no — trocea ese texto |
| `EMBEDDING_BATCH_UNSUPPORTED` | El modelo elegido (LARM) no admite lotes | no — un texto por tarea |
| `TASK_TIMEOUT` | Se agotó `execution.timeout_seconds` | según causa |
| `ATTACHMENT_EXPANSION_FAILED` | No se pudo inyectar el documento adjunto | no |
| `TASK_RETRY_LIMIT_EXCEEDED` | La tarea se reintentó tras varios reinicios del broker | no |

Guíate por el campo `retryable` del error, no por la tabla: es el broker quien sabe si aquel fallo concreto fue transitorio.

---

## 12. Qué ha cambiado

### 20 de noviembre de 2026, sin cambio de versión

Correcciones de la auditoría integral; `contract_version` sigue en `"2.12"`. Revisa el segundo y el tercer punto si tu cliente dependía del comportamiento anterior.

- **`GET /api/v1/queue` incluye `memory_wait`** en las tareas `waiting_for_memory` (§8, Estados), solo para el operador. Lo prometía esta guía y no lo hacía.
- **`terminal` de la cola se limita a las 100 terminadas más recientes.** Antes devolvía todas las tareas terminadas de la historia del broker en cada llamada; para el histórico usa el panel.
- **Una repetición idempotente devuelve el estado real** de la tarea original (§5.2). Antes respondía siempre `status: "queued"`, aunque la tarea ya hubiera terminado.
- **Un `content.prompt` formado solo por espacios se rechaza con `422`** (`loc: ["body","content","prompt"]`), igual que uno vacío. Antes se encolaba y llegaba vacío al modelo.
- El `message` de `CONTRACT_VALIDATION_FAILED` nombra la versión real del contrato (`Broker contract 2.12`); antes decía `v1`. No construyas lógica sobre ese texto: el código es `code`.

### 15 de noviembre de 2026, sin cambio de versión

Ampliación aditiva sobre 2.12; `contract_version` sigue en `"2.12"`.

- **Tokens de cliente** (§3.2): credenciales que solo abren las rutas de trabajo y solo sobre lo que creó ese cliente. Sobreviven a los reinicios. `capabilities.client_tokens` lo anuncia, y `auth/check` añade `scope` y `client_name`.
- **`contract_version` también en `GET /health`** (y en `/health/ready`), con el mismo valor que `capabilities` (§2).
- **Documentada la regla de datos frente a encargo** de la detección de imagen y OCR, con las etiquetas que se leen como instrucción (§5.3). El comportamiento ya estaba desde el 20 de octubre; lo nuevo es que es contrato.
- **`run_code` corta la salida desmesurada.** Si el código escribe por stdout o stderr más de `sandbox.max_output_chars × 4 + 64 KiB` bytes (unos 95 KiB con la configuración por defecto), el contenedor se para en el acto y la herramienta devuelve `ERROR: el código escribió más de N bytes de salida y fue interrumpido.` seguido del principio de la salida. Antes, el broker lo guardaba todo en memoria hasta el plazo y solo después lo truncaba.

### 2.12 — embeddings en lote y carril propio (21 de octubre de 2026)

Ampliación aditiva: toda petición válida en 2.11 sigue siéndolo y devuelve lo mismo.

- **`content.inputs`** para vectorizar un lote en una tarea, con `embedding_batch_max` en `/capabilities` y `result.embeddings` en el mismo orden (§5.10).
- **Carril `embedding`**: las tareas de embedding no consumen el workflow único de inferencia. Se anuncia en `work_lanes` y en `embedding_lane: {max_parallel, batch_max}`. Las tareas de ese carril llevan `kind: "embedding"`.
- **Carril `cloud`**: las tareas `single` de chat que pueden ir a la nube (`cloud_allowed: true`, algún proveedor remoto entre `allowed_providers`, sin `target_model`) corren en paralelo contra modelos remotos y no esperan a la inferencia local. Llevan `kind: "cloud"`; si ningún remoto responde, la tarea pasa a la cola local y su `kind` cambia a `"inference"`. Se anuncia en `work_lanes`. Nada cambia en lo que envías: el carril lo decide el broker.
- **`EMBEDDING_INPUT_TOO_LONG`** con el índice del texto: nunca se trunca.
- **Identidad del modelo** junto a los vectores: `result.embedding_model` y `result.dimensions`, también en la petición de un solo texto.
- **Arreglo:** `inference_kind: "embedding"` ya no exige `output.json_schema`.
- **Rescate del razonamiento desbocado** (Ollama): si un modelo agota `max_output_tokens` razonando y no responde, se repite una vez con `think: false` y se declara en `generation.thinking` (§5.7). Antes la invocación fallaba con `INVALID_PROVIDER_RESPONSE`.

### Puente LARM — 10 de octubre de 2026, sin cambio de versión

Ampliación aditiva sobre 2.11; `contract_version` sigue siendo `"2.11"` y ninguna petición existente cambia.

- **`local_runtime_resolver` y `larm_contract_version`** en `/capabilities` (§2).
- **Modelos `larm`** con target exacto `{provider: "larm", deployment: "local", model: <variant_id>}`, servidos con lease (§16).
- **`execution_fingerprint.extensions`** con la clave versionada `larm.v1` (§8.2). Solo aparece en invocaciones servidas por LARM.

### 2.11 — juicios System-1 y enrutado semántico (2 de octubre de 2026)

Ampliación aditiva: las peticiones y respuestas de tareas siguen siendo compatibles con 2.10. Se añaden rutas independientes y flags de descubrimiento.

- **`POST /api/v1/system1/judge`** (§15): juicio síncrono `binary`, `choice` o `score`, con validación del resultado, umbrales del operador, intentos y fallback. No crea un `task_id`.
- **`GET /api/v1/system1/metrics`** (§15.7): contadores y eventos recientes del servicio, protegido por la misma credencial admin.
- **`system1_judgments` y `system1_semantic_routing`** en `/capabilities`: habilitación del servicio y de su uso por el router. El segundo flag también puede estar activo en modo sombra.
- **Nimble `nimble:latest` mediante Ollama es el primario de esta instalación**; Laya mediante MCP es el siguiente proveedor. Si ninguno entrega un juicio aceptable, el router conserva la selección anterior y el cliente directo recibe `accepted: false`.
- **`auxiliary_invocations: false` también evita la clasificación semántica automática**. Se mantiene la frontera de datos de la tarea antes de elegir candidatos (§8.4 y §15.6).
- **La confianza se declara sin calibrar**: `confidence_is_calibrated: false`. El cliente debe comprobar `accepted`, también cuando `decision` sea `false` o `0`.
- **Ampliación del 3 de octubre, sin cambio de versión** (aditiva, anunciada en `capabilities.system1_evaluation`): `target` fija el juez para evaluarlo y cada intento trae su nota en bruto, también la rechazada (§15.8).

### 2.10 — ejecución demostrable (septiembre de 2026)

Todo es **aditivo**: campos nuevos en respuestas que ya existían y un campo opcional en la petición. Un cliente de 2.9 sigue funcionando sin tocar nada. Lo que cambia es lo que puedes **probar** después de que una tarea se haya ejecutado sin nadie delante.

- **`role` y `status` de las invocaciones vienen enumerados** en el OpenAPI, y cada invocación declara **`contractual`** (§8.1): `true` si ejecuta tu trabajo, `false` si es trabajo propio del broker. Si mantienes una lista negra de nombres de rol para separar lo tuyo, bórrala y usa este booleano — la lista se rompe en silencio en cuanto el broker añade un rol.
- **`auxiliary_invocations: false`** en la petición (§8.4): garantiza que solo el modelo que responde ve el contenido de esa tarea. Y una garantía implícita que no tienes que pedir: **una tarea con `target_model` y `fallback_allowed: false` ya no se sondea** en ningún otro modelo. Antes sí, bajo tu propio `task_id`.
- **Las garantías del sondeo en sombra están escritas** (§8.4), no solo observadas: qué respeta (clasificación de datos, `cloud_allowed`, `allowed_providers`, contexto y capacidades) y qué no respetaba (`target_model` a secas). Y `capabilities.auxiliary_invocations` dice si este broker las hace, para que puedas rechazar de antemano lo que no las tolere.
- **`prompt_compression: {requested, effective}`** en cada invocación (§8.5): pedir `"off"` deja de ser una petición sin acuse de recibo. Ahora puedes escribir la aserción de que se cumplió.
- **`final: true` marca el entregable** en `/artifacts` (§8.3), que pasa a ser la **vía canónica** para recogerlo. `result.assistant_content` sigue igual y sigue siendo una comodidad: `result` no tiene esquema y no lo tendrá (§8, «El resultado»).
- **De dónde saca el token un proceso co-ubicado** (§3.1): el token es efímero por arranque, y con `server.publish_session_token: keyring` el broker lo deja en el almacén de credenciales del sistema, bajo `ai-broker` / `session_admin_token`, para que un runner que arranca con la máquina pueda leerlo sin que cruce la red.

### Después de 2.9 — las imágenes se miran (agosto de 2026)

No sube la versión del contrato: son campos opcionales de subida y códigos de error de ejecución. Pero **sí cambia el comportamiento** de una app que ya adjuntaba imágenes, así que léelo si es tu caso.

- **Una imagen ya no se convierte a texto** (§7). Antes se le hacía OCR y un modelo de visión escribía un párrafo describiéndola, y ese párrafo era lo único que veía el modelo que atendía la tarea. Ahora la imagen viaja entera. Para tu cliente: la subida responde `status: "ready"` de inmediato —el paso 2 sobra— y **no hay `markdown_url`**; si el tuyo lo enlazaba sin comprobar, mira que venga informado antes de pintarlo.
- **`ocr=true`** al subir (§7): pide el texto que hay dentro de la imagen. Solo entonces una imagen pasa por conversión y tiene `markdown_url`. Nuevo campo `ocr` en la respuesta de subida y en el estado del fichero.
- **TIFF y BMP se guardan como PNG.** Mismo `file_id` y mismo nombre; `extension` cambia y `meta.transcoded_from` lo anota.
- **Dos códigos de error nuevos** en ejecución (§11): `VISION_MODEL_UNAVAILABLE` cuando la tarea lleva imágenes y ningún modelo disponible puede verlas, e `IMAGE_GENERATION_UNSUPPORTED` cuando pide generar o modificar una imagen y nadie sabe producirlas. Los dos son deliberados: la alternativa era una respuesta de texto inventada a partir del nombre del fichero, indistinguible de una buena.
- Si el modelo devuelve imágenes, quedan como **artefactos** de la tarea (`image_output`), no en el resultado JSON, y se recogen con `GET /api/v1/tasks/{id}/artifacts` (§8.3).
- **`GET /api/v1/tasks/{id}/artifacts`** y la descarga por `download_url`: los ficheros que produce una tarea dejan de ser inalcanzables desde fuera de la máquina del broker. Anunciado en `capabilities.task_artifacts`.

### 2.9 — evaluación reproducible

Todo lo de esta versión es **aditivo y opcional**: si tu cliente ya funcionaba, sigue funcionando sin tocar nada.

- **`generation.seed` y `generation.top_p`** (§5.7): generación reproducible. Sin ellos el cuerpo que llega al modelo es idéntico al de antes.
- **`exclude_from_model_learning`** (§5.8): tráfico que no debe enseñarle al broker. Si mides modelos, **querrás esto**: sin él, medir un modelo le baja la fiabilidad al router y puede llegar a apartarlo del catálogo.
- **`GET /api/v1/tasks/{id}/invocations`** (§8.1): qué modelo respondió, con qué parámetros efectivos y a qué coste, invocación a invocación. Antes solo estaba bajo el panel de administración.
- **`execution_summary`** en el estado de tarea (§8): `served_by` y `fallback_used` tipados, sin parsear `result`.
- **Huella de ejecución** (§8.2) en el catálogo y en cada invocación: la configuración exacta que produjo una respuesta.
- **`GET /api/v1/groups/{group}`** (§5.9): estado agregado de una tanda. Si mandas las tareas de una en una esperando cada respuesta, esto es lo que te permite mandarlas todas de golpe y sondear una sola cosa.

### 2.8 — dependencias, guardarraíles del agente y la frontera de las herramientas

**Lo nuevo que puede que quieras usar:**

- **Dependencias entre tareas** (§5.6): `group`, `depends_on` y `depends_on_group`, con el estado nuevo `waiting_for_dependencies`. Trátalo como cualquier otro estado no terminal: sigue sondeando y no hagas nada. Anunciado en `capabilities.task_dependencies`.
- **`result.warnings`**: lista de avisos en texto sobre cómo se ejecutó la tarea. Hoy la usan las dependencias incumplidas. Si tu interfaz muestra la respuesta sin mirar este campo, no se enterará de que se construyó sobre trabajo incompleto.
- **`result.agent.citations`**: los enlaces que cita un agente, cotejados contra los que consultó de verdad. `unsupported` son los que no salen de ninguna consulta suya.
- **Segunda ronda de consenso**: `max_rounds: 2` ya hace algo (§6.2). Antes se aceptaba y se ignoraba en silencio, y `consensus.rounds` devolvía siempre `1`.
- **Herramientas MCP** (§6.3): `agent.mcp_servers` ofrece al modelo las herramientas de servidores MCP que el operador haya configurado en el broker. Lo disponible está en `capabilities.mcp_servers`; si viene vacío, no hay nada configurado y no tienes que hacer nada.

**Un cambio de comportamiento que debes revisar:**

**La frontera de datos ahora cubre las herramientas.** Con `risk.data_classification` en `confidential` o `local_only`, pedir explícitamente `web_search` o `fetch_url` —en `agent.skills` o en `proposer_skills`— **falla con `422`**. Antes se aceptaba: el modelo se quedaba en local y la consulta salía igual a un buscador, que hacía la promesa de la clasificación falsa a medias. Si no eliges skills, la lista por defecto se acota sola a las locales y no falla nada. La lista está en `capabilities.agent_skills_egress`.

**Detalles del bucle agéntico que puede que notes:**

- Al agotar `max_iterations`, la tarea termina `completed` con una última respuesta sin herramientas en vez de con un mensaje de error (§6.3). `result.agent.final_turn` lo indica.
- Nuevo `stop_reason: "context_exhausted"` cuando la conversación desborda la ventana del modelo.
- Al agotar `max_cost_usd`, se entrega lo último que dijo el modelo en vez de solo el aviso.

### Desde 2.5

Si tu cliente ya funcionaba, **lo más probable es que siga funcionando sin tocar nada**. Los cambios son aditivos o relajaciones, con una excepción de comportamiento.

### Puede que quieras simplificar

`cloud_allowed` y `allowed_providers` pasan de obligatoriamente-explícitos a derivados. Antes, para que un modelo cloud fuese candidato tenías que acertar **tres** campos a la vez, y dos de ellos tenían defaults restrictivos (`false` y `["ollama"]`). Si tu cliente solo declaraba la clasificación de datos, se quedaba en local sin saberlo.

Ahora basta con `risk.data_classification`. Puedes borrar los otros dos de tus peticiones.

### Un cambio de comportamiento que debes revisar

**`confidential` ahora bloquea el cloud.** Antes solo marcaba la tarea como sensible para el meta-router y podía salir a la nube igual que una `internal`. Si tu aplicación usaba `confidential` esperando que la tarea saliera a un modelo externo, ahora se quedará en local.

Es un endurecimiento deliberado: el nombre prometía una frontera que no se aplicaba.

### Novedades que puedes ignorar si no las necesitas

- `TaskStateResponse` trae `kind`; `execution_strategy`, `execution_preset` y `selection_mode` pueden ser `null` (solo en tareas de tipo `ingestion`).
- Estado nuevo `converting`, solo en el carril de conversiones.
- `capabilities` trae `derived_data_boundary` y `work_lanes`.
- `GET /api/v1/dashboard/tasks?kind=` filtra por carril.

---

## 13. Ejemplos completos

### Resumen sencillo, sin salir de la máquina

```json
{
  "idempotency_key": "mi-app:acta-2026-07-26",
  "content": { "prompt": "Resume esta acta en cinco puntos:\n\n…" },
  "risk": { "data_classification": "confidential" }
}
```

### Extracción estructurada de un PDF, priorizando velocidad

```json
{
  "idempotency_key": "mi-app:factura-8891",
  "content": {
    "prompt": "Extrae los campos de la factura adjunta",
    "attachments": [
      { "type": "broker_file", "metadata": { "file_id": "file_abc123" } }
    ]
  },
  "output": {
    "format": "json",
    "json_schema": {
      "type": "object",
      "properties": {
        "numero": { "type": "string" },
        "total": { "type": "number" }
      },
      "required": ["numero", "total"]
    }
  },
  "risk": { "data_classification": "internal" },
  "model_requirements": { "max_cost_usd": 0.10 }
}
```

### Análisis deliberado con presupuesto y troceo autorizado

```json
{
  "idempotency_key": "mi-app:auditoria-q3",
  "content": {
    "prompt": "Compara los tres informes adjuntos y señala contradicciones",
    "attachments": [
      { "type": "broker_file", "metadata": { "file_id": "file_a" } },
      { "type": "broker_file", "metadata": { "file_id": "file_b" } },
      { "type": "broker_file", "metadata": { "file_id": "file_c" } }
    ]
  },
  "execution": {
    "strategy": "auto",
    "long_context": "map_reduce",
    "timeout_seconds": 1800
  },
  "model_requirements": { "max_cost_usd": 1.0 },
  "risk": { "data_classification": "internal" }
}
```

### Agente con herramienta propia

```json
{
  "idempotency_key": "mi-app:pedido-551",
  "content": { "prompt": "¿Podemos servir el pedido 551 esta semana?" },
  "execution": {
    "strategy": "agent",
    "agent": {
      "skills": ["current_datetime"],
      "max_iterations": 8,
      "client_tools": [
        {
          "name": "consultar_pedido",
          "description": "Devuelve líneas y stock de un pedido",
          "parameters": {
            "type": "object",
            "properties": { "id": { "type": "integer" } },
            "required": ["id"]
          }
        }
      ]
    }
  }
}
```

---

## 14. Recomendaciones de integración

- **Consulta `capabilities` al arrancar** y adapta lo que ofreces a tu usuario. Pedir `run_code` a un broker sin sandbox es un `409` evitable.
- **Deserializa `capabilities` con tolerancia** (§2): `presets`, `scheduling_by_preset` e `ingestion_formats` son objetos, no listas; los campos que no conozcas se ignoran, los que falten van por defecto. Y si aun así no puedes leerlo, avisa pero deja enviar: un fallo de lectura no es una capacidad ausente.
- **Deja elegir el modelo al broker.** Ordena por tiempo esperado con evidencia de su propia máquina; un `target_model` fijo desactiva eso.
- **Declara la clasificación de datos siempre**, aunque sea `internal`. Es el campo que gobierna a dónde van tus datos, y el default no es una decisión tuya.
- **Usa claves de idempotencia estables** por unidad de trabajo, no UUIDs por intento.
- **Sondea con backoff** y trata cualquier estado no terminal como "sigue trabajando".
- **Pon `max_cost_usd`** si usas modelos de pago: es un corte duro, no un aviso.
- **Respeta `retryable`** del error antes de reintentar.
- **En System-1, comprueba `accepted` antes de usar `decision`** y prepara tu alternativa cuando no haya un juicio aceptado (§15). No sondees una tarea para recoger este resultado.

---

## 15. System-1: juicios estructurados

System-1 resuelve decisiones acotadas: comprobar si se ha terminado un objetivo, elegir una categoría o asignar un nivel de una rúbrica. Devuelve un valor tipado y la información necesaria para decidir si usarlo. Para generar una respuesta extensa o ejecutar un agente, utiliza las tareas de §5.

| Ruta | Respuesta | Uso |
|---|---|---|
| `POST /api/v1/system1/judge` | `200`, objeto de juicio | Evaluar una decisión y esperar el resultado en la misma petición |
| `GET /api/v1/system1/metrics` | `200`, contadores y eventos | Observar intentos, decisiones, fallbacks y enrutado |

Ambas rutas usan `X-Admin-Token` cuando el broker exige credencial (§3). Comprueba `capabilities.system1_judgments` al arrancar. En versiones anteriores las rutas pueden no existir.

### 15.1 Petición

```http
POST /api/v1/system1/judge
Content-Type: application/json
X-Admin-Token: <token>
```

| Campo | Tipo / default | Regla |
|---|---|---|
| `use_case` | `string`, obligatorio | Entre 1 y 128 caracteres, solo letras ASCII, números, `_` y `-`. Identifica el caso de uso y su perfil configurado |
| `input` | `object`, obligatorio | Objeto JSON no vacío con los datos que hay que evaluar |
| `decision_type` | `"binary"`, `"choice"` o `"score"`, obligatorio | Forma del juicio (§15.2) |
| `options` | `[string]`, `[]` | Solo `choice`: de 2 a 20 etiquetas distintas y no vacías |
| `criteria` | `{string: string}`, `{}` | Solo `choice`: descripciones opcionales. Si se informa, sus claves deben coincidir exactamente con `options` |
| `rubric` | `[string]`, `[]` | Solo `score`: de 2 a 20 descripciones no vacías, en orden ordinal |
| `instructions` | `string \| null`, `null` | Instrucción entre 1 y 4000 caracteres; si falta, se obtiene de la configuración del operador |
| `threshold_profile` | `string \| null`, `null` | Nombre de perfil, máximo 128 caracteres. Un nombre explícito desconocido produce `UNKNOWN_THRESHOLD_PROFILE`. El nombre reservado `default` pide el umbral por defecto |
| `cloud_allowed` | `bool`, `false` | Autoriza usar un proveedor que pueda sacar contenido de la máquina |
| `target` | `{provider, model} \| null`, `null` | Solo para evaluar: fija el juez. `provider` es `ollama_system1` o `laya_mcp`; `model` es opcional (sin él, el configurado). Sin fallback a otro proveedor (§15.8) |

Se rechazan campos desconocidos con `422`. No admite `idempotency_key`, `task_id`, `risk`, `attachments`, `execution`, `generation` ni un timeout por petición. El juez solo se elige con `target`, pensado para evaluar (§15.8). Si necesitas evaluar un documento, pasa en `input` el contenido que tu aplicación haya obtenido; un `file_id` no se resuelve automáticamente.

`use_case` permite casos propios. El operador configura los perfiles y sus instrucciones; si no existe un perfil para ese caso, la petición debe pedir el umbral por defecto con `threshold_profile: "default"`; sin él se devuelve `accepted: false` con `UNKNOWN_USE_CASE`, para que una errata en el nombre no rebaje el umbral en silencio. Las instrucciones se buscan en este orden: las de la petición, las del perfil del caso de uso y las del perfil de umbrales elegido. Si ninguna existe, se devuelve `accepted: false` con `MISSING_INSTRUCTIONS` sin invocar un modelo.

`threshold_profile` selecciona umbrales; no selecciona proveedor ni cambia por sí mismo las instrucciones del caso de uso. En esta instalación existen `goal_completion`, `semantic_routing`, `ranking` y `agora_review_gate`. Para un caso propio, envía `instructions` y `threshold_profile: "default"`, o acuerda un perfil con el operador. Una decisión que se salta una revisión humana debería tener perfil propio con un umbral alto, no el de por defecto.

**Privacidad.** `cloud_allowed: false` impide invocar un servidor MCP declarado `egress` y un despliegue Ollama remoto. Permitir cloud no obliga a usarlo: el primario sigue siendo Nimble local. La frontera de Laya depende de cómo el operador haya declarado su servidor MCP. Para datos `confidential` o `local_only`, mantén `false`; esta ruta no recibe una clasificación de datos que pueda corregir un `true` enviado por tu aplicación.

### 15.2 Tipos de decisión y ejemplos

**`binary`** devuelve un booleano JSON. No admite `options`, `criteria` ni `rubric` informados.

```json
{
  "use_case": "goal_completion",
  "input": {
    "goal": "Corregir el error y verificar la solución",
    "evidence": {"fix_applied": true, "tests_passed": true}
  },
  "decision_type": "binary",
  "instructions": "¿La evidencia demuestra que se han completado y verificado todas las partes del objetivo?",
  "cloud_allowed": false
}
```

**`choice`** devuelve exactamente una de las etiquetas de `options`. No admite `rubric`. Este ejemplo clasifica complejidad; no ejecuta una tarea ni selecciona directamente un modelo.

```json
{
  "use_case": "semantic_routing",
  "input": {"request": "Traduce una frase corta del español al inglés"},
  "decision_type": "choice",
  "options": ["simple", "medium", "complex"],
  "criteria": {
    "simple": "Una consulta, traducción breve o transformación de formato",
    "medium": "Varios pasos habituales, resumen o programación rutinaria",
    "complex": "Demostraciones, arquitectura, seguridad o razonamiento especializado"
  },
  "instructions": "Elige el nivel mínimo de complejidad suficiente para resolver la petición.",
  "cloud_allowed": false
}
```

**`score`** devuelve el **índice del nivel elegido**, empezando en cero. Para una rúbrica de cuatro niveles los valores válidos son `0`, `1`, `2` y `3` (pueden serializarse como `0.0`, etc.). Es el nivel con mayor puntuación del proveedor, no una media ponderada ni una escala continua. No admite `options` ni `criteria`.

```json
{
  "use_case": "ranking",
  "input": {"answer": "La respuesta explica la solución y aporta una comprobación reproducible."},
  "decision_type": "score",
  "rubric": ["Incorrecta", "Parcial", "Correcta", "Correcta y verificada"],
  "instructions": "Evalúa la calidad de la respuesta usando los niveles de la rúbrica.",
  "cloud_allowed": false
}
```

### 15.3 Respuesta

Ejemplo ilustrativo de un juicio binario aceptado por el primario:

```json
{
  "use_case": "goal_completion",
  "decision": true,
  "confidence": 0.98,
  "confidence_is_calibrated": false,
  "alternatives": [{"value": false, "confidence": 0.02}],
  "provider": "ollama_system1",
  "model": "nimble:latest",
  "latency_ms": 180.0,
  "fallback_used": false,
  "reason_code": null,
  "accepted": true,
  "attempts": [
    {
      "provider": "ollama_system1",
      "model": "nimble:latest",
      "latency_ms": 179.0,
      "reason_code": null,
      "tokens_input": 152,
      "tokens_output": 1
    }
  ]
}
```

| Campo | Tipo | Interpretación |
|---|---|---|
| `use_case` | `string` | Eco del caso de uso |
| `accepted` | `bool` | El resultado pasó la validación y los umbrales del broker |
| `decision` | `bool \| string \| number \| null` | Valor del tipo solicitado; `null` si no se aceptó ningún juicio |
| `confidence` | `number \| null` | Puntuación entre 0 y 1 de la decisión elegida; `null` sin juicio aceptado |
| `confidence_is_calibrated` | `bool` | Actualmente `false`; no interpretes el score como una probabilidad de acierto validada |
| `alternatives` | `[{value, confidence}]` | Otras decisiones y sus puntuaciones. En `choice` y `score`, incluye todas las restantes |
| `provider` | `string \| null` | Proveedor aceptado o último intentado: `ollama_system1` o `laya_mcp` |
| `model` | `string \| null` | Modelo utilizado o último intentado; puede ser `null` |
| `latency_ms` | `number` | Tiempo total del juicio, incluidos los intentos anteriores |
| `fallback_used` | `bool` | Se pasó a otro proveedor o se agotó la vía System-1 |
| `reason_code` | `string \| null` | Causa del fallback; también puede estar informado en un resultado aceptado |
| `attempts` | `[object]` | Intentos en orden, con `provider`, `model`, `latency_ms`, `reason_code`, `tokens_input`, `tokens_output` y, si el proveedor devolvió un juicio válido, `decision`, `confidence`, `alternatives` y `score_source` en bruto, aunque no se aceptara (§15.8) |

En cada intento, `reason_code: null` indica aceptación; los contadores de tokens pueden ser `null` si el proveedor no los informa. No hay `task_id`, `status_url` ni estado que sondear. Estos juicios no tienen persistencia de tareas ni deduplicación por clave: repetir el POST puede volver a ejecutar proveedores.

La confianza es la puntuación de la decisión mejor clasificada (`top1`). En la integración nativa de Nimble, se usan las puntuaciones de sus candidatos; no se sustituye esta confianza por su medida de concentración basada en entropía. El broker comprueba el tipo, el dominio y las alternativas antes de aceptar. En `choice` y `score` exige también el margen entre la primera y la segunda puntuación. `accepted: true` significa que se cumplió ese contrato, no que el contenido sea infalible.

### 15.4 Fallback y errores de juicio

La configuración actual intenta **Ollama / `nimble:latest` → Laya / MCP → comportamiento anterior**. El orden y la política pertenecen al operador. La única excepción es `target` (§15.8): fija un proveedor y desactiva el paso al otro.

| Resultado | `accepted` | `fallback_used` | Acción del cliente |
|---|---|---|---|
| Se acepta el primer proveedor | `true` | `false` | Usar `decision` |
| Falla el primario y se acepta el siguiente | `true` | `true` | Usar `decision`; revisar los intentos si necesita diagnosticar |
| Un proveedor responde pero con baja confianza o margen insuficiente | `false` | `true` | Aplicar su alternativa. No se consulta al siguiente proveedor: está para cubrir fallos, no como segunda opinión |
| No se acepta ningún proveedor, servicio apagado o perfil/instrucciones inválidos | `false` | `true` | Aplicar su alternativa; `decision` y `confidence` son `null` |

En un éxito del segundo proveedor, `reason_code` conserva el fallo del primer intento. En un rechazo final, refleja el último fallo. `attempts` puede estar vacío cuando no se llegó a invocar ningún proveedor. **No deduzcas aceptación de `fallback_used`, de la presencia de `provider` ni de que HTTP sea `200`.**

| `reason_code` habitual | Significado |
|---|---|
| `SYSTEM1_DISABLED` | Servicio deshabilitado |
| `UNKNOWN_THRESHOLD_PROFILE` | Perfil explícito no configurado |
| `UNKNOWN_USE_CASE` | `use_case` sin perfil configurado y sin `threshold_profile: "default"` |
| `MISSING_INSTRUCTIONS` | Sin instrucciones en la petición ni en los perfiles |
| `LOW_CONFIDENCE` | Puntuación por debajo del umbral |
| `INSUFFICIENT_MARGIN` | Diferencia insuficiente entre las dos mejores opciones o niveles |
| `TIMEOUT` | El intento agotó su plazo |
| `INVALID_OUTPUT` | Resultado incompatible con el contrato |
| `MCP_ERROR` | Error del servidor o herramienta MCP |
| `PROVIDER_UNAVAILABLE`, `MODEL_UNAVAILABLE`, `MODEL_CAPABILITY_MISMATCH` | Proveedor/modelo ausente o incompatible |
| `CLOUD_NOT_ALLOWED` | Ese proveedor cruza una frontera de datos no autorizada |
| `SELF_REPORTED_SCORE` | Juzgó un modelo generativo fijado con `target`: su nota es evidencia, nunca un juicio aceptado (§15.8) |
| `INPUT_TOO_LARGE` | El `input` supera lo que ese proveedor puede leer entero; no se juzga sobre un recorte |
| `INTERNAL_PROVIDER_ERROR` | Fallo no clasificado de la infraestructura del proveedor |

La lista es abierta: pueden aparecer otros códigos propagados por un proveedor. Un código desconocido con `accepted: false` sigue requiriendo la alternativa del cliente.

En la ruta directa, el broker **no ejecuta automáticamente una tarea generativa como alternativa**: entrega el rechazo y la aplicación decide qué hacer. En el enrutado automático (§15.6), la alternativa consiste en conservar el router anterior.

### 15.5 Umbrales, tiempos y consumo desde un cliente

Los umbrales actuales de esta instalación son:

| Perfil | Confianza mínima | Margen mínimo (`choice` / `score`) |
|---|---|---|
| Por defecto | `0.85` | `0.15` |
| `goal_completion` | `0.97` | `0.15` |
| `semantic_routing` | `0.90` | `0.15` |
| `ranking` | `0.85` | `0.15` |
| `agora_review_gate` | `0.97` | `0.15` |

Son valores del operador, no constantes de la API ni parámetros modificables por petición. El juicio binario solo aplica el umbral de confianza.

El plazo actual es **30 segundos por proveedor**, y los intentos son secuenciales. Incluye la llamada al proveedor y, si el modelo System-1 no es nativo de decisión, la espera por el turno de inferencia. Un modelo nativo como Nimble no espera a las generaciones en curso. Con dos proveedores, configura el timeout HTTP por encima de 60 segundos más el margen de transporte; por ejemplo, 75 segundos. Si el operador cambia el número de proveedores o su plazo, ajusta ese timeout. Un timeout del cliente no contiene un juicio aceptado.

Ejemplo Python para consumir el resultado del primer ejemplo (§15.2). `base_url`, `admin_token` y `payload` los proporciona tu aplicación:

```python
import httpx

response = httpx.post(
    f"{base_url.rstrip('/')}/api/v1/system1/judge",
    headers={"X-Admin-Token": admin_token},
    json=payload,
    timeout=75.0,
)
response.raise_for_status()
judgment = response.json()
if judgment["accepted"]:
    decision = judgment["decision"]  # false y 0 también son decisiones válidas
else:
    decision = None  # ejecutar aquí la alternativa de la aplicación
```

Gestiona aparte los errores HTTP y de transporte. No uses `if judgment["decision"]`: confundiría una negativa aceptada con un fallo. No reintentes indefinidamente un rechazo por baja confianza; un nuevo intento también consume inferencia.

### 15.6 Uso automático en el router de tareas

Las tareas de §5 pueden usar System-1 sin cambiar su cuerpo. Se mantiene primero la selección determinista por privacidad, proveedores permitidos, capacidades, contexto y presupuesto. Después, en una selección de un solo modelo para chat con rol `single`, sin modelo objetivo ni preferencia explícita, el clasificador puede proponer `simple`, `medium` o `complex`.

El operador asigna niveles de capacidad a los modelos. Solo se consulta al clasificador si hay candidatos elegibles de al menos dos niveles conocidos. Un juicio aceptado propone el nivel mínimo suficiente, conservando el orden basado en evidencia dentro de cada nivel. Si faltan niveles, no hay modelo suficiente o falla el juicio, se conserva la selección anterior. No se aplica esta clasificación a embeddings ni a selecciones de proponentes, árbitros o agentes.

**Esta instalación mantiene `system1.routing.shadow_mode: true`.** Calcula y registra la propuesta, pero sigue ejecutando la selección anterior. `system1_semantic_routing: true` no garantiza que el router esté aplicando la propuesta: también cubre este modo. No hay un campo por petición para activar o desactivar el modo sombra.

La clasificación hereda `model_requirements.cloud_allowed` de la tarea, sujeto a §4. `auxiliary_invocations: false` la omite incluso en modo sombra. Un `target_model` explícito tampoco pasa por el clasificador. Los modelos nativos de decisión, como Nimble, sirven a System-1 y se excluyen de la selección automática para generar respuestas normales cuando el servicio está habilitado.

### 15.7 Métricas

```http
GET /api/v1/system1/metrics
X-Admin-Token: <token>
```

Ejemplo abreviado; las claves de los contadores y los campos de cada evento dependen de lo ocurrido:

```json
{
  "counts": {
    "system1.call": 1,
    "system1.attempt": 1,
    "provider:ollama_system1": 1,
    "use_case:goal_completion": 1,
    "system1.decision": 1
  },
  "recent": [
    {"event": "system1.call", "use_case": "goal_completion"},
    {
      "event": "system1.decision",
      "use_case": "goal_completion",
      "provider": "ollama_system1",
      "model": "nimble:latest",
      "latency_ms": 180.0,
      "confidence": 0.98,
      "decision": true,
      "fallback_used": false,
      "reason_code": null
    }
  ],
  "confidence_is_calibrated": false
}
```

Los eventos incluyen `system1.call`, `system1.attempt`, `system1.decision`, `system1.fallback`, `system1.routing` y `system1.routing_skipped`. Los intentos alimentan contadores `provider:<id>`, `use_case:<nombre>` y, cuando fallan, `error:<código>`. En los eventos de enrutado aparecen también `previous_model`, `proposed_model` y `shadow_mode`.

Los contadores son del proceso actual y `recent` conserva como máximo 1000 eventos; se reinician con el broker. La instrumentación no incluye el objeto `input` ni el prompt completo; sí puede incluir la etiqueta de una decisión. También se escriben eventos en el log del servicio. No confundas estos contadores con el uso mensual ni con las invocaciones persistidas de una tarea: la telemetría System-1 se consulta por esta ruta.


### 15.8 Evaluar y calibrar un modelo System-1

Para medir un juez concreto —calibrar umbrales, vigilar deriva, comparar Nimble con Laya— hacen falta dos cosas que el uso normal no da: saber qué modelo contestó sin que el broker lo sustituya, y ver también las notas bajas.

**Fijar el juez.** `target` elige proveedor y, opcionalmente, modelo:

```json
{
  "use_case": "goal_completion",
  "decision_type": "binary",
  "input": {"goal": "…", "evidence": {"tests_passed": true}},
  "target": {"provider": "laya_mcp", "model": "multilingual"}
}
```

Con `target` solo se intenta ese proveedor: si falla, la respuesta es `accepted: false` con su `reason_code` y un único intento, nunca el juicio de otro modelo atribuido al que estás midiendo. Sin `model` se usa el configurado por el operador. Un modelo de Ollama tiene que estar en su catálogo, y ser local (o `cloud_allowed: true`); uno de Laya tiene que estar cargado en su servidor. Si no, `MODEL_UNAVAILABLE`, `MCP_ERROR` o el error que dé el proveedor. Los umbrales y las demás reglas son las mismas que sin `target`.

**Identifica el modelo por lo que devuelve el broker, no por lo que pediste.** `model` en la petición puede ser un alias: con Laya, `multilingual` vuelve como `convaiinnovations/laya/multilingual`. En un informe de calibración usa el `model` de la respuesta y del intento, que es el que juzgó de verdad.

**Modelos System 2 como profesor.** Un modelo generativo (sin la capacidad nativa `decision` de Nimble) puede juzgar **solo si lo fijas con `target`**; como juez automático se rechaza con `MODEL_CAPABILITY_MISMATCH` sin invocarlo. Sirve para destilar: el System 2 da la etiqueta del profesor y el System 1 se mide contra ella. Pero su «confianza» no es una probabilidad medida: es un número que el modelo escribe en su JSON, a menudo un 1,0 plano. Por eso:

- cada intento declara `score_source`: `native` (Nimble, Laya: probabilidades del runtime) o `self_reported` (lo que escribió un System 2);
- un juicio `self_reported` **nunca** sale `accepted: true`: la respuesta es `accepted: false` con `SELF_REPORTED_SCORE`, y la etiqueta y su número están en el intento.

Usa del profesor la **etiqueta** (`attempts[0].decision`); su `confidence` como mucho para filtrar, nunca para calibrar al alumno. El plazo es el mismo de siempre (`30 s` por intento) e incluye cargar el modelo y esperar el turno de generación: un System 2 grande en frío puede agotarlo (`TIMEOUT`). Si pasa, repite la llamada con el modelo ya cargado o pide al operador más plazo.

**Leer todas las notas.** Cada elemento de `attempts` trae `decision`, `confidence` y `alternatives` cuando el proveedor devolvió un juicio válido, **también si el umbral lo rechazó** (`LOW_CONFIDENCE`, `INSUFFICIENT_MARGIN`). La respuesta de primer nivel no cambia: `decision` y `confidence` siguen a `null` sin `accepted: true`. Una salida que rompe el contrato (`INVALID_OUTPUT`) o un fallo del proveedor dejan esos campos vacíos: no hay nota fiable que dar.

```json
{
  "accepted": false,
  "decision": null,
  "confidence": null,
  "reason_code": "LOW_CONFIDENCE",
  "attempts": [{
    "provider": "ollama_system1", "model": "nimble:latest", "reason_code": "LOW_CONFIDENCE",
    "decision": true, "confidence": 0.62, "alternatives": [{"value": false, "confidence": 0.38}],
    "latency_ms": 140.2, "tokens_input": 151, "tokens_output": 1
  }]
}
```

**No ejecutes lógica de negocio sobre la nota de un intento.** Es evidencia para medir, no una decisión: la única que el broker avala es la de primer nivel con `accepted: true`. Para calibrar, pide el perfil del caso que vas a evaluar (sus umbrales deciden `accepted`, pero no ocultan la nota), o `threshold_profile: "default"` si es un caso propio. La nota sigue sin calibrar (`confidence_is_calibrated: false`): calibrarla es justo lo que harás con ella.

---

## 16. Modelos locales gestionados por LARM

LARM (Local AI Runtime Manager) administra en el PC IA qué variantes de modelo hay, con qué runtime y backend se sirven y si caben en memoria. **Tu aplicación sigue hablando solo con el broker**: no llames a LARM para inferir. El broker pide a LARM una *lease* por cada invocación, llama al modelo por el endpoint de esa lease, la renueva mientras dura y la libera al terminar, también si cancelas.

**Cuándo está disponible.** Solo si `capabilities.local_runtime_resolver` es `true`. Entonces `/api/v1/models` lista las variantes que LARM declara aptas para el broker con `provider: "larm"`, `deployment: "local"` y, como `name`, el identificador de la variante (un UUIDv7).

**Cómo pedirla.** Siempre por target exacto:

```json
{
  "idempotency_key": "eval:caso-17",
  "content": {"prompt": "…"},
  "model_requirements": {
    "target_model": {"provider": "larm", "deployment": "local", "model": "0199d7a4-…"},
    "fallback_allowed": false
  }
}
```

- `model` es el **identificador de la variante**, no un nombre ni un alias: `qwen3:8b` no se resuelve aquí y la tarea falla con `MODEL_UNAVAILABLE`. Resuelve el alias antes con el catálogo.
- Los modelos `larm` **nunca se eligen por su cuenta**: no entran en el ranking adaptativo, en el router System-1 ni en el sondeo auxiliar. Con `fallback_allowed: true`, el fallback va a los proveedores normales, nunca a otra variante LARM.
- El contexto y la memoria los admite LARM con los requisitos de tu petición (tokens de entrada estimados y `max_output_tokens`). Por eso estos modelos no publican `context_window`.
- Sirve `inference_kind: "chat"` y `"embedding"`. Otras capacidades de LARM (imagen, audio, `decision.evaluate`) no se degradan a chat.

**Qué devuelve.** `execution_summary.served_by` es exactamente `larm/local/<variant_id>`, y la huella de la invocación trae la extensión `larm.v1` con la huella efectiva de la lease (§8.2). Si LARM sirviera con un backend distinto del anunciado y no lo permitía, la tarea falla antes de llamar al modelo.

**Errores.**

| Código | Retry | Qué significa |
|---|---|---|
| `PROVIDER_UNAVAILABLE` | no | El puente está apagado en este broker |
| `PROVIDER_UNAVAILABLE` | sí | LARM no responde, no consiguió cargar el modelo a tiempo o la lease se perdió durante la inferencia |
| `MODEL_UNAVAILABLE` | no | La variante no existe, no es apta para el broker o pediste un alias |
| `waiting_for_memory` (estado) | — | LARM no puede admitirla **ahora**; la tarea conserva su turno y vuelve a intentarlo |
| `VRAM_MODEL_TOO_LARGE` | no | No cabe en el presupuesto total de memoria de LARM |
| `MODEL_CAPABILITY_MISMATCH` | no | La variante no anuncia la capacidad pedida, no habla un protocolo que el broker sepa usar o se sirvió con otro backend |
| `CREDENTIALS_UNAVAILABLE` | no | LARM rechazó la credencial del broker (configuración del operador) |

El error original de LARM viaja en `error.details.larm_error` (código, mensaje, `correlation_id`, evidencias), sin rutas ni secretos.

---

Documentos relacionados: [`../Agent_AI_Broker.md`](../Agent_AI_Broker.md) (guía extensa e histórico de contratos) · [`Phase_9_Speed_And_Lanes.md`](Phase_9_Speed_And_Lanes.md) (por qué el enrutado elige lo que elige) · [`Phase_7_File_Ingestion.md`](Phase_7_File_Ingestion.md) (detalle de la ingesta).
