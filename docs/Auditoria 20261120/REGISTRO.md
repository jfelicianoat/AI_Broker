# Auditoría integral de AI Broker — 20 de noviembre de 2026

Encargo: `docs/Auditoria 20261120/Audotoria.md.txt` (auditar, corregir lo confirmado, implementar las mejoras incluidas en el plan, probar y arbitrar).

Base de partida: rama `main`, commit `5a0d664d`, árbol limpio salvo esta carpeta y `subir_cambios_github.bat` (sin seguimiento, del usuario, no tocado). Python 3.14 del `.venv`. Contrato `2.12`.

**Estado global: IMPLEMENTADO CON VERIFICACIONES PENDIENTES** (todo el alcance implementado y verificado con el proveedor determinista; sin verificación contra proveedores reales ni broker real reiniciado — §1 y §8).

---

## 1. Situación inicial

| Control | Comando | Resultado en `5a0d664d` |
|---|---|---|
| Lint | `ruff check .` | Limpio |
| Tipos | `mypy` | Limpio (66 ficheros) |
| Tests + cobertura | `pytest --cov=app` | 1358 pasan, 5 omitidos, cobertura 90,74 % (umbral 90 %) |

Fallos previos: ninguno en los controles. Todos los defectos de este registro son previos a la intervención salvo los marcados «introducido y corregido durante la intervención».

### Cómo se ha manejado la aplicación

- **Instancia aislada** del broker (proveedor determinista `bootstrap`, base de datos y YAML temporales en el scratchpad, puerto 8799, sin token) y una segunda con token admin (puerto 8798). Nunca se ha tocado el broker real (puerto 8765) ni su base de datos salvo **lecturas en modo `ro`** para medir.
- **Navegador**: Chromium headless con Playwright (el del `.venv`). La skill `/browse` de gstack no está compilada en este PC (exige instalar `bun`), y el Chrome del usuario no alcanza puertos loopback. Se han recorrido las 10 páginas, los flujos de Probador, Tareas, Ficheros, Configuración, Comparación, Histórico, detalle, acceso y errores, con capturas y lectura de consola/red.
- **API** con `httpx` contra la instancia aislada: idempotencia, validación, cancelación, cola, dependencias, grupos, ficheros, uso, capacidades.

### Límites de la verificación (lo que NO se ha comprobado)

- Ningún proveedor real (Ollama, LM Studio, DeepSeek, NVIDIA, LARM): todo se ejecuta con el proveedor `bootstrap`. El enrutado real, el sondeo, el borrado de modelos y la residencia real **no se han ejercitado de extremo a extremo** en esta intervención; lo cubren sus tests existentes.
- Motores de conversión pesados (docling, faster-whisper, OCR) y sandbox Docker: no ejercitados; la conversión probada es de texto (`passthrough`) en el proceso hijo real.
- Esta revisión de usabilidad es **evaluación heurística y recorridos instrumentados**, no pruebas con usuarios.
- El broker real **no se ha reiniciado**: los cambios no están cargados en producción (ver §8).

---

## 2. Inventario funcional

### Propósito y usuarios

Gateway local de inferencia multi-LLM con cola durable en SQLite, panel web y contrato HTTP versionado. Usuarios: el operador (autor) con el panel de fondo en un segundo monitor; apps cliente por API (ChatyGPT, Agora, Core, LARM); el tribunal del TFM (capturas y ejecución en frío). Fuentes: `PRODUCT.md`, `README.md`, `docs/Client_API.md`, `docs/Phase_5_Dashboard.md`.

### Puntos de entrada

| Superficie | Elementos |
|---|---|
| API de trabajo (`app/main.py`) | `POST/GET/DELETE /api/v1/tasks…`, invocaciones, artefactos, `tool_results`, grupos, ficheros (+Markdown), System-1, `auth/check` |
| API pública | `/health*`, `capabilities`, `models*`, `GET /queue` |
| API de administración | `PATCH /queue`, `dispatcher/*/tick`, `usage`, `dashboard/*`, `client-tokens` |
| Panel (`app/dashboard_web.py`) | Resumen, Tareas (+detalle), Histórico, Probador, Comparación, Modelos, Ficheros, Enrutamiento (+informe/PDF/interpretación IA), Configuración, Acceso; ~25 fragmentos de autorrefresco y ~14 acciones POST |
| Procesos de fondo | Despachadores local, cloud, embeddings e ingesta; recuperación al arranque; sondeo en sombra; descarga por inactividad; retención |
| Scripts | `arrancar/parar/estado/ver_token_ai_broker.bat`, `scripts/run_broker.py`, copias de seguridad, tokens de cliente, medición |

### Entidades y estados

- **Tarea** (`tasks`): `queued → routing/planning/resource_planning/chunking/generating/proposing/evaluating/debating/synthesizing/verifying → completed | failed | cancelled`; esperas `waiting_for_memory`, `waiting_for_dependencies` (cola) y `waiting_for_tools` (cliente); carriles `inference`, `ingestion` (`converting`), `embedding`.
- **Fichero** (`ingested_files`): `received → converting → ready | failed`, con política de privacidad propia y dueño (`client_id`).
- Invocaciones, eventos, artefactos, casos de enrutamiento, huellas, tokens de cliente, leases LARM.

### Mapa objetivo → flujo → componentes → pruebas

| Objetivo del usuario | Flujo | Componentes | Evidencia de esta auditoría |
|---|---|---|---|
| Probar un prompt contra un modelo | Probador → Validar → Encolar → aviso → detalle | `prompt_tester.html`, `dashboard_forms`, `repository.create_task`, dispatcher | Recorrido E2E (P-01..P-04), D-01, U-01, test_d01 |
| Dejar que el broker elija | Probador «Automática» / `strategy: auto` | `dashboard_forms` (rama `auto`), meta-router | D-14 E2E + test_d14 ×2 |
| Vigilar y ordenar la cola | Tareas → mover/cancelar | `queue.html`, `move_task`, `reorder_queue` | P-05, D-10, U-02, test_d10 |
| Saber qué espera al cliente y pararlo | Resumen/Tareas → En espera del cliente → Cancelar | `waiting_client.html`, `waiting_for_client()` | D-12 E2E + test_d12 ×2 |
| Integrar una app (API) | crear → sondear → resultado; reintento idempotente | `main.create_task`, `repository` | API-01..API-20, D-03/04/05/06/07 |
| Usar documentos | Ficheros → subir → convertir → adjuntar → borrar | `ingestion/service`, worker, `files_table.html` | P-06/P-07, D-08, D-09, test_d08 ×4, test_d09 |
| Cambiar configuración | Configuración → revisar → guardar | `update_config`, `save_config` | P-08 (validación, conservación, revisión, conflicto) |
| Entrar al panel protegido | Acceso → token → página pedida | `login.html`, `dashboard_login_action` | U-09 E2E + test_u09 ×4 |
| Diagnosticar memoria | Resumen → Residencia real | `residency.py` | D-11 + test_d11 ×2 |
| Abrir un enlace antiguo | URL de panel inexistente | `error.html`, manejador HTTP | U-06 E2E + test_u06 |

---

## 3. Registro de problemas, mejoras y tareas

Leyenda de categoría: **DEF** defecto, **LOG** mejora de lógica, **USA** mejora de usabilidad, **TEC** tarea técnica. Certeza: *reproducido* (observado antes de arreglar), *código* (deducido del código y confirmado por test), *medido*.

### Defectos

| ID | Descripción y origen | Cat. | Evidencia y certeza | Impacto / prioridad | Criterio de aceptación | Componentes | Implementación | Verificación | Estado |
|---|---|---|---|---|---|---|---|---|---|
| D-01 | La vista «Request validado» del Probador y los argumentos de herramienta del detalle mostraban `qu\u00e9` en vez de `qué` (`tojson` escapa lo no ASCII). Recorrido del Probador. | DEF | Reproducido (captura `f3_enqueue`) | Media: prompts en español ilegibles | Texto con tildes y `¿`; HTML escapado | `dashboard_filters.pretty_json`, `prompt_tester.html`, `task_detail_body.html` | Filtro `pretty_json` (`ensure_ascii=False`, autoescape) | test_d01 ×2; navegador | VERIFICADO |
| D-02 | `chunking`, `planning`, `evaluating`, `debating`, `verifying` sin etiqueta: el panel mostraba el valor en inglés. Lectura de `STATUS_LABELS` contra `TaskStatus`. | DEF | Código (map_reduce usa `chunking`) | Baja | Todo `TaskStatus` tiene etiqueta | `dashboard_filters` | Etiquetas añadidas | test_d02 (recorre el enum) | VERIFICADO |
| D-03 | Repetición idempotente respondía `status: "queued"` aunque la tarea ya hubiera terminado; Client_API §5.2 promete «la tarea original». Prueba API. | DEF | Reproducido (API-01) | Media: clientes que deciden por `status` | Estado real en la repetición | `main.create_task` | `status = queued if created else task.status` | test_d03 | VERIFICADO |
| D-04 | Un `content.prompt` de solo espacios se aceptaba y llegaba vacío al modelo (coste sin trabajo). Prueba API. | DEF | Reproducido (API-04) | Media | `422` con `loc` en `content.prompt`; tareas antiguas siguen legibles | `main.create_task` | Validación en la ruta (no en el esquema, para no invalidar filas guardadas) | test_d04 ×2 | VERIFICADO |
| D-05 | El `422` decía «Broker contract v1» con el contrato en 2.12. | DEF | Reproducido | Baja | Mensaje con `CONTRACT_VERSION` | `main` | f-string con la constante | test_d05 | VERIFICADO |
| D-06 | `GET /api/v1/queue` (pública, sin credencial) hacía `SELECT * FROM tasks` sin filtro en cada llamada: en la BD real 21 748 tareas leídas en 4 139 ms para devolver ids y estados; también el reordenado del panel. Riesgo de rendimiento y de amplificación sin autenticar. | DEF | Medido en BD real (solo lectura) | **Alta** | Pendientes y en curso completos; terminales acotadas; columnas mínimas | `repository.list_queue`, `dashboard_web.move_task` | Dos consultas filtradas; `terminal` = 100 más recientes; el panel usa `pending_task_ids()` | test_d06; medición: 3 ms y 100 filas | VERIFICADO |
| D-07 | Client_API decía que la cola trae qué modelo espera memoria y quién la ocupa; `QueueItem` no lo tenía. Contradicción documentación/código. | DEF | Código | Media (clientes que explican la espera) | `memory_wait` con modelo, ocupantes, motivo, intentos y reintento; sin cifras de hardware; solo para el operador (S-03) | `schemas.QueueMemoryWait`, `repository`, `main.get_queue` | Campo aditivo opcional, vaciado para tokens de cliente y anónimos | test_d07, test_s03 | VERIFICADO |
| D-08 | Borrar un fichero: (a) se tragaba el error de `rmtree`: la fila desaparecía y el original quedaba en disco (privacidad); (b) se permitía borrar el adjunto de una tarea viva, que fallaba después; (c) la conversión aún en cola «se completaba» sobre un fichero inexistente; (d) se podía borrar en plena conversión. | DEF | Código + reproducción por test | **Alta** (privacidad y trabajo perdido) | 409 `FILE_LOCKED`/`FILE_IN_USE`/`FILE_CONVERTING` con instrucciones; fila conservada; conversión cancelada | `ingestion.service.delete_file`/`run_task`, `dashboard_web`, `files_table.html` | `FileBusy`, `live_task_references`, cancelación de la conversión; tras el arbitraje (A1-01, A1-02): renombrado atómico antes de borrar y `run_task` que no pisa una cancelación | test_d08 ×6 (incluye fichero abierto de verdad y la carrera de la conversión); borrado real en navegador | VERIFICADO |
| D-09 | La conversión aislada fallaba con `No such file or directory` si el broker no arrancaba desde la raíz del proyecto (el hijo se lanzaba con `cwd` en la raíz y las rutas son relativas al broker). Afecta a servicio de Windows, `--config` en otra carpeta y a la máquina del tribunal. | DEF | **Reproducido** (captura `f8_files`) | **Alta** (ingesta inservible) | Conversión correcta desde otra carpeta, sin migrar rutas guardadas | `ingestion.service` | Hijo en `os.getcwd()` con el proyecto en `PYTHONPATH` | test_d09 (proceso hijo real); navegador tras el arreglo | VERIFICADO |
| D-10 | Reordenar con «Subir/Bajar» cuando la cola cambiaba entre lectura y escritura lanzaba `ValueError` → `500`. | DEF | Código + test | Baja | `409 QUEUE_CHANGED` y mensaje | `dashboard_web.move_task` | Captura del conflicto | test_d10 | VERIFICADO |
| D-11 | «Residencia real» leía el log de Ollama de `%LOCALAPPDATA%` aunque Ollama no fuera proveedor (modo bootstrap, desactivado o remoto) y lo presentaba como del runtime del broker (5 desalojos en la instancia aislada). Viola «toda cifra lleva su procedencia». | DEF | Reproducido (captura `dashboard`) | Media | Solo con Ollama local activo; motivo visible si no | `residency.py`, `residency.html`, `schemas.ResidencyReport` | `ollama_log_applies`, `log_unavailable_reason` | test_d11 ×2 (incluye lector de log determinista) | VERIFICADO |
| D-12 | Tareas en `waiting_for_tools` invisibles en todo el panel y sin forma de cancelarlas (pendiente conocido desde 2026-09-04; decisión registrada: sección propia, no cola). | DEF | Reproducido (API + 6 páginas) | **Alta** (tareas colgadas sin salida) | Sección «En espera del cliente» en Tareas y Resumen; cancelar desde ella y desde el detalle | `dashboard.waiting_for_client`, `waiting_client.html`, `task_detail_body.html`, `dashboard.js` | Implementado según la decisión; tras A1-03, `refresh()` respeta el `hx-swap` del panel (cancelar desde el Resumen congelaba sus métricas) | test_d12 ×2; E2E y sonda del árbitro repetida (`#summary-panel` conservado, contador 0→1 sin recargar) | VERIFICADO |
| D-13 | El título del Resumen mostraba `Servicio degraded`/`unavailable` en inglés. | DEF | Código | Baja | Estado traducido | `dashboard.html` | `health_label` | test_d13 ×3: sano, proveedor degradado y caído (A1-04) | VERIFICADO |
| D-14 | Enrutamiento invitaba a probar `strategy: auto` «desde el probador», que no ofrecía esa estrategia: el meta-router solo se podía ejercitar por API (superficie que evalúa el tribunal). | DEF | Reproducido (captura `dashboard_routing`) | Media-alta | Opción «Automática» funcional, con aviso si el router está apagado; respeta frontera de datos | `dashboard_forms`, `prompt_tester.html`, `dashboard.js`, `routing.html`, `config.html` | Rama `auto` + visibilidad multi-estrategia + anclas | test_d14 ×2; E2E (captura `tester_auto`) | VERIFICADO |
| D-15 | `ver_token_ai_broker.bat` ejecutaba `C:\Procesos\AI_Broker\.venv\...` en ruta absoluta: fuera de esa carpeta no muestra el token (impide entrar al panel). | DEF | Código | Media (instalación ajena) | Funciona desde cualquier carpeta | `ver_token_ai_broker.bat` | Ruta relativa tras `cd /d %~dp0` | Copia en otra carpeta con un `.venv` mínimo sin `keyring`: el antiguo usa el venv de `C:\Procesos`, el nuevo el de su carpeta (A1-05) | VERIFICADO |

### Mejoras de usabilidad

| ID | Dificultad concreta → consecuencia | Comportamiento propuesto e implementado | Componentes | Verificación | Estado |
|---|---|---|---|---|---|
| U-01 | En el Probador el resultado se pinta encima del formulario y los botones están abajo: tras «Encolar» se veía el pie de página y el aviso «Probador actualizado», **también cuando no se había creado nada**. | El aviso dice lo ocurrido («Tarea encolada», «No se ha creado ninguna tarea», «Petición validada…»), la página se desplaza al resultado y le da el foco (respeta `prefers-reduced-motion`). | `dashboard.js` | Navegador: toast «Tarea encolada», foco en `alert success` | VERIFICADO |
| U-02 | Errores de acción como «Error 409» y éxitos siempre «Panel actualizado». | Traducción de códigos (`TASK_NOT_QUEUED`, `QUEUE_CHANGED`, `FILE_IN_USE`…) a qué pasó y cómo seguir; repintado ante 404/409; mensaje de éxito por acción; confirmaciones con «¿…?» y consecuencia. | `dashboard.js`, `queue.html`, `active.html`, `files_table.html` | Navegador: «Tarea movida al principio de la cola»; acción obsoleta → mensaje + fila desaparece | VERIFICADO |
| U-05 | Un fichero de 79 bytes aparecía como «0 KB» (parece vacío). | Escala común `bytes_size` (B/KB/MB/GB). | `dashboard_web._file_views` | test_u05_u08 | VERIFICADO |
| U-06 | Una URL de panel obsoleta mostraba JSON crudo, sin menú ni salida. | Página del panel con explicación y enlaces (histórico, cola, comparables, ficheros), solo con sesión (A1-07); API y fragmentos siguen en JSON. | `error.html`, `main` (manejador), `dashboard_web` | test_u06 ×2; navegador | VERIFICADO |
| U-07 | Mensajes de error sin tildes («vacio», «catalogo», «invalido», «esta llena»…). | Ortografía corregida en todos los mensajes visibles localizados. | `dashboard_forms`, `dashboard_web` | Tests existentes actualizados | VERIFICADO |
| U-08 | Contexto `1000000` difícil de leer de reojo. | `1.000.000`. | `models.html`, filtro `thousands` | test_u05_u08 | VERIFICADO |
| U-09 | Acceso: se perdía la página pedida; el texto decía que solo las «acciones mutables» pedían token y no decía dónde encontrarlo; «Volver al panel» devolvía al propio login; el bloqueo por intentos y el fallo del llavero llegaban como JSON a un formulario. | `next` validado (solo páginas del panel, sin redirección abierta ni segmentos `.`/`..` aunque vayan codificados — A1-06), texto con dónde está el token (condicional si se fijó por entorno — S-01), sin enlace en bucle, errores en la propia página con espera concreta. | `dashboard_web`, `login.html` | test_u09 ×4 (14 destinos hostiles); navegador | VERIFICADO |

### Tareas técnicas

| ID | Descripción | Estado |
|---|---|---|
| T-01 | Pruebas de regresión `tests/test_audit_20261120.py` (una por defecto/mejora, nombradas por ID) | VERIFICADO |
| T-02 | `scan_runtime_log` solo se cubría leyendo el log real de Ollama de este PC (en CI y máquinas ajenas, nunca); test determinista con log falso. Recupera la cobertura perdida al corregir D-11. | VERIFICADO |
| T-03 | Documentación: Client_API (§3, §5.2, §8, §12 «20 de noviembre»), Phase_5_Dashboard, Prompt_Tester, Phase_7_File_Ingestion, README | VERIFICADO |
| T-04 | Tests existentes adaptados a textos corregidos (confirmación de cancelación, tildes) | VERIFICADO |

### Observaciones de la ronda 2 del arbitraje (bajas, corregidas igualmente)

| ID | Observación | Corrección | Prueba | Estado |
|---|---|---|---|---|
| A2-01 | `safe_next_path` descartaba un `next` con acentos sin codificar | Se codifica en vez de descartarse | test_a2_01 | VERIFICADO |
| A2-02 | Si la fila del fichero desaparecía por otra vía, la conversión quedaba viva en `converting` | `run_task` la cancela | test_a2_02 | VERIFICADO |
| A2-03 | Los restos `.deleting-*` solo se reintentaban en el siguiente borrado | Purga también al arrancar | test_a2_03 (y que no toca directorios vivos) | VERIFICADO |

### Decisiones de regla tomadas por el constructor (A1-09)

Ninguna la pidió el usuario; las tomé yo con el criterio indicado y quedan a su revisión:

- **D-04:** un prompt de solo espacios se rechaza con `422` también cuando la tarea lleva adjuntos (antes se aceptaba). Criterio: un adjunto sin instrucción no es una petición; el contrato ya exigía `prompt` no vacío.
- **D-06:** `terminal` de la cola pasa a las 100 más recientes. Criterio: es contexto, no histórico; nadie en `C:\Procesos` usa ese campo (comprobado por el árbitro).
- **D-08 (b):** borrar el adjunto de una tarea viva pasa de «avisar y permitir» a «negar y explicar». Criterio: el aviso no impedía perder el trabajo de la tarea; cancelarla primero sigue siendo posible.
- **S-03:** `memory_wait` solo para el operador. Criterio: la guía lo prometía cuando no había tokens por cliente; con ellos sería información de otros clientes.

### Numeración

U-03 no existe como elemento propio: el texto de confirmación del borrado de ficheros que iba a ser U-03 se **fusionó en D-08**, donde cambió con el comportamiento («Se elimina del disco y no se puede deshacer»).

### Hipótesis descartadas (con evidencia)

| ID | Hipótesis | Motivo del descarte | Evidencia |
|---|---|---|---|
| H-01 | `broker_config.yaml` versionado con `api_key` en claro | Falso positivo: los seis `api_key` valen `null`; ninguno de los 51 commits que tocan el fichero contiene una clave | `git show` de cada commit, filtrado sin imprimir valores |
| H-03 | Una tarea cancelada en vuelo podía acabar `completed` (`update_task` no protege terminales) | El coordinador comprueba la cancelación antes de escribir el resultado | Pruebas sonda en single, mixture y agente: las tres terminan `cancelled` |
| H-04 | La deduplicación por SHA-256 cruzaba ficheros entre clientes | Falso positivo: `_reusable_row` filtra por `client_id` | `app/ingestion/service.py` |
| U-04 | Huecos en la columna «Pos.» de la cola tras cancelar | No es defecto: la posición ordena dentro de cada carril y el panel lo dice | Texto de `queue.html` |

(H-02 se confirmó y pasó a D-11.)

### Introducido y corregido durante la intervención

- `waiting.items` en Jinja resolvía al método `dict.items` (500 en el fragmento nuevo): detectado en el recorrido, corregido a `rows` antes de cerrar.
- Un 500 del Probador observado a mitad de la sesión era de la instancia aislada con código viejo en memoria y plantillas nuevas: falso positivo, desaparece al reiniciarla.
- Una comprobación rápida creó la app sin directorio de logs propio y escribió **2 líneas informativas** (`logging.configured` y una petición de `testclient`) en el log real `logs/ai-broker-2026-11-20.log`. No se han borrado para no editar el log de un broker vivo.

---

## 4. Pruebas ejecutadas

### Recorridos en navegador (instancia aislada, Chromium headless)

| ID | Objetivo | Resultado esperado | Observado | Estado |
|---|---|---|---|---|
| P-00 | Las 10 páginas cargan sin errores de consola ni de red, sin scroll horizontal a 1440 px | 200 y consola limpia | 10/10 | PASA |
| P-01 | Encolar sin modelo | Error visible, sin tarea | «Selecciona un modelo del catálogo», 0 tareas | PASA |
| P-02 | El texto se conserva tras un error | Prompt intacto | Intacto | PASA |
| P-03 | Doble clic en Encolar | Una sola tarea | 1 tarea | PASA |
| P-04 | Encolar con modelo → aviso → seguimiento | Aviso «Tarea encolada», estado en vivo, foco | Tras U-01: correcto | PASA |
| P-05 | Mover al principio / acción sobre tarea ya cancelada | Mensajes claros, panel coherente | Tras U-02: correcto | PASA |
| P-06 | Subir → convertir → ver | `Preparado` | Antes: `CONVERSION_FAILED` (D-09). Después: `Preparado` | PASA |
| P-07 | Adjuntar en Probador → completar → borrar fichero | Tarea completada con documento; «Fichero borrado»; directorio eliminado | Correcto | PASA |
| P-08 | Configuración: negativo, no numérico, revisión, guardado, edición concurrente | Errores explicados sin guardar; guardado persistido; conflicto detectado | Correcto (YAML 1000 → 777 → 778; el obsoleto no pisa) | PASA |
| P-09 | `auto` desde el Probador | Tarea `auto` completada; aviso de router apagado | Correcto | PASA |
| P-10 | Tarea en `waiting_for_tools` | Visible en Resumen y Tareas, cancelable, sección se oculta al vaciarse | Correcto | PASA |
| P-11 | URL obsoleta | Página explicada; API sigue JSON | Correcto | PASA |
| P-12 | Acceso con token: incorrecto, bloqueo, correcto con `next`, `next` externo | Mensajes en página; vuelve a la página pedida; externo → Resumen | Correcto | PASA |
| P-13 | Comparación, histórico con filtros raros (`page=999`, `status=nope`, `page=-1`), detalle de 23 tareas | Sin 500 | 0 errores 5xx | PASA |

### API (instancia aislada)

API-01..API-20: repetición idempotente (D-03), conflicto idempotente (409), prompt vacío (422), solo espacios (D-04), prioridad −5 y 10⁹ (422), cancelar terminada (200 idempotente), cancelar inexistente (404), dependencia desconocida (encola y avisa: regla «ordena, no condiciona»), grupo propio como dependencia (422), `PATCH /queue` incompleto (409), `tool_results` mal formado (422), grupo inexistente (404), confidencial con skills de red (422 explicado), uso, capacidades, ficheros/artefactos inexistentes (404). Todos con el comportamiento documentado salvo D-03, D-04 y D-05.

### Automatizadas

- `tests/test_audit_20261120.py`: **49 pruebas** nuevas (ver §3 y §9).
- Versión final: `ruff check .` limpio; `mypy` limpio (66 ficheros); `pytest --cov=app` **1407 pasan, 5 omitidos, 0 fallos, cobertura 90,85 %** (base: 1358 / 5 / 90,74 %).

### Recorridos repetidos sobre la versión final

| ID | Recorrido | Estado |
|---|---|---|
| F-00 | 9 páginas sin 5xx ni errores de consola | PASA |
| F-01 | Subir `.md` → `Preparado` | PASA |
| F-02 | Probador modelo único + adjunto → «Tarea encolada» → `completed` | PASA |
| F-03 | Probador «Automática» → `auto` `completed` | PASA |
| F-04 | `waiting_for_tools` visible en Resumen, cancelada desde allí, `#summary-panel` intacto | PASA |
| F-05 | Borrar fichero → «Fichero borrado», `404` en la API | PASA |
| F-06 | Cola pública acotada con el campo `memory_wait` | PASA |
| F-07 | URL obsoleta → página explicada `404` | PASA |

---

## 5. Cambios relevantes y motivo

| Fichero | Cambio | Motivo |
|---|---|---|
| `app/repository.py` | `list_queue` filtrado y acotado; `memory_wait` en la cola | D-06, D-07 |
| `app/schemas.py` | `QueueMemoryWait`, `queue_memory_wait`, `ResidencyReport.log_unavailable_reason` | D-07, D-11 |
| `app/main.py` | Estado real en repetición idempotente; rechazo de prompt en blanco; versión de contrato en el 422; manejador de páginas de error del panel | D-03, D-04, D-05, U-06 |
| `app/ingestion/service.py` | Borrado seguro (`FileBusy`, referencias vivas, cancelación de la conversión); hijo en el `cwd` del broker | D-08, D-09 |
| `app/dashboard_web.py` | Reordenado con 409; borrado con 409 explicado; sección en espera del cliente; residencia condicionada; acceso con `next` y errores en página; página de error; tamaños | D-08, D-10, D-11, D-12, U-05, U-06, U-09 |
| `app/dashboard.py` | `waiting_for_client()` | D-12 |
| `app/dashboard_forms.py` | Estrategia `auto`; ortografía | D-14, U-07 |
| `app/dashboard_filters.py` | `pretty_json`, `thousands`, etiquetas de estado | D-01, D-02, U-08 |
| `app/residency.py` | `ollama_log_applies`, motivo de ausencia | D-11 |
| `app/static/dashboard.js` | Aviso real del Probador; mensajes de acción; refresco por `hx-get` propio; visibilidad multi-estrategia | U-01, U-02, D-12, D-14 |
| Plantillas | `error.html` y `fragments/waiting_client.html` nuevas; Probador, Tareas, Resumen, detalle, cola, ficheros, residencia, acceso, Modelos, Enrutamiento, Configuración | Varios |
| `ver_token_ai_broker.bat` | Ruta relativa | D-15 |

---

## 6. Cómo ejecutar y comprobar esta versión

```bat
cd C:\Procesos\AI_Broker
.venv\Scripts\ruff check .
.venv\Scripts\mypy
.venv\Scripts\python -m pytest --cov=app --cov-report=term-missing
.venv\Scripts\python -m pytest tests\test_audit_20261120.py -v
```

Para ver los cambios en el panel real hay que **reiniciar el broker** (`parar_ai_broker.bat` y `arrancar_ai_broker.bat`, o el procedimiento desacoplado habitual). Comprobaciones manuales sugeridas tras reiniciar: Probador → estrategia «Automática»; Tareas → sección «En espera del cliente»; Ficheros → subir un `.txt` y verlo `Preparado`; abrir `/dashboard/tasks/task_inexistente`.

## 7. Migraciones y pasos de actualización

- **Sin migración de esquema.** `memory_wait` y `log_unavailable_reason` son campos de respuesta nuevos y opcionales; `QueueItem` lee la columna `memory_block_json`, que ya existía.
- **Compatibilidad del contrato 2.12** (anotado en Client_API §12, «20 de noviembre de 2026»): `terminal` de `GET /api/v1/queue` pasa a las 100 más recientes; la repetición idempotente devuelve el estado real; un prompt de solo espacios es `422`. Las tareas ya guardadas con prompt en blanco siguen siendo legibles (la validación está en la ruta de creación, no en el esquema).
- Las rutas relativas de `ingested_files` no cambian.

## 8. Pendientes reales

- **Reinicio del broker real**: no realizado, por ser una acción sobre el sistema en uso. Hasta reiniciarlo, el panel en 8765 sigue con la versión anterior.
- **Commit**: los cambios quedan sin commitear en `main` (el encargo no pide publicar ni commitear).
- **Proveedores reales**: sin verificación E2E en esta intervención (ver §1, límites).

## 9. Resultado

### Arbitraje

- **Modalidad real:** agente independiente (subagente de propósito general) con el encargo, el registro, el diff y acceso de solo lectura; ejecutó sus propias sondas (`probe1.py`, `probe2.py`, `probe_race.py`, `probe_browser.py`, `probe_mem.py`) y no modificó el repositorio.
- **Ronda 1: NO APROBADO.** 9 objeciones verificadas (A1-01 alta: borrado a medias en Windows; A1-02 media: conversión cancelada escrita como `completed`; A1-03 media: el Resumen perdía su autorrefresco al actuar desde él; A1-04..A1-09 bajas) y 3 sospechas (S-01 texto del token, S-02 afirmación sobre la GPU, S-03 `memory_wait` entre clientes). Todas corregidas, con prueba.
- **Ronda 2: APROBADO**, sin objeciones bloqueantes, altas ni medias; comprobó cada corrección reejecutando sus sondas y buscó regresiones sin hallarlas. Dejó 3 observaciones bajas (A2-01..A2-03), corregidas y probadas después.
- Rondas formales realizadas: **2 de 3**.

### Conciliación

- Inventario inicial (§2) contra resultado: cada flujo del mapa tiene al menos un recorrido o prueba final.
- IDs: D-01..D-15, U-01, U-02, U-05..U-09, T-01..T-04, A1-01..A1-09, S-01..S-03 y A2-01..A2-03 en estado VERIFICADO; H-01, H-03, H-04 y U-04 descartados con evidencia; H-02 convertido en D-11; U-03 fusionado en D-08.
- Sin TODO, placeholders ni controles sin efecto introducidos (`grep` sobre el diff).

### Estado final

**IMPLEMENTADO CON VERIFICACIONES PENDIENTES.** Todo el plan está implementado y verificado con el proveedor determinista, navegador real y la suite. Falta, y no depende de este encargo:

1. Reiniciar el broker real para cargar los cambios (acción sobre el sistema en uso; se deja al operador).
2. Ejercitar con proveedores reales (Ollama, LM Studio, cloud) y motores de conversión pesados los flujos tocados: Probador «Automática» con el meta-router activado, residencia con Ollama real, conversión de PDF/audio en el proceso hijo desde otra carpeta.
3. Decidir si se commitean los cambios (quedan sin commitear en `main`).
