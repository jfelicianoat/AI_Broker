# Fase 5 — Contrato operativo del dashboard

## Estado

Contrato lógico y estado de implementación del dashboard. La pantalla de Operación está implementada en la fase 5.2; el Probador tiene base funcional en la fase 5.3; Comparación permanece planificada para la fase 5.4.

Pantallas añadidas después de esta fase (documentadas en sus propios contratos, mismas reglas de frontera y de no simulación): **Modelos** (catálogo, compatibilidad sondeada y filtros), **Enrutamiento** (evidencia del meta-router por tipo de petición, evidencia operativa por modelo y tipo de tarea, y el efecto del filtro de idoneidad `task_affinity` sobre el catálogo de hoy), **Ficheros** (ingesta de adjuntos, fase 7 — [`Phase_7_File_Ingestion.md`](Phase_7_File_Ingestion.md)) y **Configuración** (edición del YAML con revisión de cambios, incluidas las secciones de ingesta y sandbox — [`Phase_8_Sandbox.md`](Phase_8_Sandbox.md)). El Probador incorpora además adjuntos `broker_file`, skills de agente y la casilla de sandbox.

## Frontera de responsabilidad

El dashboard es un cliente del AI Broker. Puede consultar estado, encolar una inferencia ya preparada, reordenar tareas pendientes y solicitar cancelación. No llama directamente a Ollama o DeepSeek, no crea workflows de conocimiento y no modifica información de Obsidian.

`mixture_of_agents/fast` y `mixture_of_agents/slow` se consideran rutas técnicas compuestas solicitadas explícitamente. El Broker ejecuta el algoritmo versionado —proponentes y árbitro—, pero no decide pasos de negocio, no divide documentos y no inventa prompts por rol. Los roles seleccionados son etiquetas auditables; no alteran el prompt original.

## Invariante de concurrencia

- Solo puede existir un workflow Broker activo.
- `single` y `mixture_of_agents/fast` permiten **una invocación LLM activa**.
- `mixture_of_agents/fast` ejecuta `proponente 1 → … → proponente N → árbitro` de forma serial.
- `mixture_of_agents/slow` puede ejecutar varios proponentes en paralelo dentro del único workflow activo. El árbitro se inicia únicamente cuando termina la barrera de proponentes requerida.
- El paralelismo de `slow` queda acotado por `max_parallel_invocations`, reservas de VRAM, presupuesto, cuotas del provider y timeout. El plan efectivo puede ser `parallel`, `waves` o `sequential`.
- Mientras una invocación está esperando al LLM, la API, el dashboard, el alta de nuevas tareas, el polling y la cancelación continúan respondiendo. Las demás tareas permanecen `queued`.
- Elegir `slow` autoriza paralelismo, pero no obliga a ignorar los límites de seguridad. La UI muestra el plan solicitado y el efectivo.

La base del backend ya lanza concurrentemente los proponentes de `slow` y mantiene `fast` serial. Antes de representar carriles en el dashboard deben persistirse timestamps por invocación y completarse la prueba con providers reales, porque el runtime externo todavía podría serializar las solicitudes.

## Pantalla 1 — Operación

| Elemento | Fuente real | Regla de presentación |
|---|---|---|
| Pendientes y tarea activa | `tasks` y cola durable | Mostrar `N pendientes · 1 slot LLM`; nunca “trabajadores” |
| Latencia p50/p95 | `model_invocations.latency_ms` | Ventana temporal explícita y solo invocaciones terminadas |
| Coste | `model_invocations.cost_usd` | Separar coste real, límite de presupuesto y estimación; `N/D` si faltan tarifas |
| Éxito y completadas | estados terminales de `tasks` | Mostrar periodo y denominador |
| VRAM | snapshot real de Ollama `/api/ps` | Uso observado y hora de comprobación; no inferir GPU total si no está disponible |
| Salud | SQLite, dispatcher y providers | Estado, causa, latencia y `checked_at`; sin estados optimistas por defecto |
| Cola | proyección de `tasks.request_json` | ID, destino solicitado, estado, posición, antigüedad y cancelación. Cuenta como pendiente `queued`, `waiting_for_memory` y `waiting_for_dependencies`: las tres son tareas vivas que esperan turno, y dejar una fuera la hacía invisible en cola, resumen e histórico a la vez, sin ninguna pantalla desde la que cancelarla |
| Tarea activa | tarea, progreso e invocaciones | Fase e invocaciones completadas; barra indeterminada durante una llamada individual |

No se muestran tokens, tokens/s ni porcentaje de generación en directo: los providers actuales devuelven esas métricas al finalizar y usan `stream=false`.

La reordenación envía la lista completa de tareas pendientes. Si la cola cambia entre lectura y escritura, la UI muestra el conflicto `409`, recarga el snapshot y no aplica un orden parcial.

Reordenar una tarea que espera memoria o dependencias no la adelanta de verdad: el reclamo sigue respetando su `not_before`, así que solo se le cambia el sitio para cuando le toque. Es la razón de que las tres compartan el mismo conjunto de estados pendientes en el repositorio (`PENDING_QUEUE_STATUSES`), que es lo que hace coherentes a la vez el listado, la reordenación —que exige la lista exacta de pendientes— y la cancelación.

La cancelación en bloque (`POST /dashboard/actions/tasks/cancel`) admite dos alcances y no son intercambiables. Con `task_ids` cancela exactamente los ids marcados; con `scope=pending` el servidor resuelve la lista —todo lo que espera turno, no solo las filas pintadas— porque el panel muestra como mucho 50 de las hasta `queue_max_size` pendientes y marcar «todas» sobre la página cancelaría de menos sin decirlo. Las tareas ya terminales se ignoran y la respuesta devuelve `requested` y `cancelled` para que la diferencia sea visible. Todo el bloque va en una única transacción: con una por tarea, el despachador podría reclamar entre medias una de las que aún faltan y ejecutar trabajo ya dado por cancelado.

La selección vive en el cliente, fuera del DOM, y el autorrefresco de 5 s se detiene mientras haya tareas marcadas: reemplazar la tabla a media selección reordena las filas bajo el cursor. El filtro es local a las filas pintadas, así que lo marcado que el filtro esconde se declara en el contador («N seleccionadas (M fuera del filtro)»).

### En espera del cliente (desde 2026-11-20)

Una tarea en `waiting_for_tools` está a mitad del bucle agéntico esperando que la app cliente devuelva sus herramientas (Client_API §9). No es cola: el despachador no puede reclamarla, así que no entra en `PENDING_QUEUE_STATUSES` ni se puede reordenar. Hasta esta fecha no aparecía en ninguna pantalla y no había forma de cancelarla desde el panel.

- **Tareas** muestra siempre la sección «En espera del cliente»: tarea, cliente (`operador` o el token de cliente), herramientas pedidas, desde cuándo espera y **Cancelar**. Fuente: `tasks` en `waiting_for_tools` y `result.pending_tool_calls`.
- **Resumen** pinta la misma sección solo cuando hay alguna; vacía queda oculta pero sigue refrescándose cada 10 s.
- El **detalle de cualquier tarea viva** tiene botón «Cancelar tarea». Si el cliente entrega después sus herramientas, recibe `409`.

### Respuesta a las acciones y URLs obsoletas (desde 2026-11-20)

- Las acciones de cola y cancelación anuncian lo que hicieron («Tarea movida al principio de la cola», «Tarea cancelada»). Si fallan, el aviso traduce el código del servidor (`TASK_NOT_QUEUED`, `QUEUE_CHANGED`, `FILE_IN_USE`…) a qué ha pasado y cómo seguir, y ante un `404`/`409` el panel se repinta para enseñar el estado real.
- Reordenar sobre una cola que cambió entre la lectura y la escritura responde `409 QUEUE_CHANGED`; antes era un `500`.
- Navegar a una página del panel que ya no existe (tarea podada, enlace de otra instalación, comparación de una tarea que no es mixture) pinta una página del panel con la explicación y enlaces de salida. La API y los fragmentos siguen respondiendo JSON.
- El acceso recuerda la página pedida (`/dashboard/login?next=…`, solo rutas de página del panel: cualquier otro destino vuelve al Resumen) y explica en la propia página el token incorrecto, el bloqueo por intentos y el fallo del llavero.

## Pantalla 2 — Probador de prompts

La entrada `Prompt` y la entrada `JSON` terminan en `content.prompt`. En modo JSON se valida únicamente la sintaxis y se conserva el texto exacto. El formato de entrada y `output.format` son controles independientes.

### Modelo único

La selección exacta está implementada mediante la referencia opcional `target_model`, que contiene `provider`, `deployment` y `model`. Con fallback desactivado, el router comprueba la coincidencia completa y falla si no está disponible. `preferred_model` se mantiene por compatibilidad, pero no identifica deployment ni proveedor.

### Automática

`execution.strategy = auto` sin modelo: elige el broker. Ver `docs/Prompt_Tester.md`. Tras encolar o validar, el aviso dice qué ocurrió («Tarea encolada», el error de validación…) y la página se desplaza hasta él, porque el resultado se pinta encima del formulario y los botones están debajo.

### Mixture manual

- Se ofrecen `mixture_of_agents/fast` —serial— y `mixture_of_agents/slow` —paralelismo interno acotado— cuando sus respectivos backends estén implementados.
- Se seleccionan de uno a cinco proponentes y un árbitro del catálogo actual.
- Cada referencia se valida por `provider/deployment/model` antes de encolar y de nuevo antes de invocar.
- Los roles son etiquetas de trazabilidad; todos los proponentes reciben el mismo prompt opaco.
- `slow` ejecuta los proponentes en paralelo o por oleadas según el plan de recursos; el árbitro siempre se ejecuta después. `fast` permanece serial.

### Resultado e historial

- `raw` presenta exactamente el contenido persistido y escapado.
- La vista JSON solo formatea una copia para lectura cuando la respuesta es JSON válido; no modifica el resultado.
- Tokens, coste y latencia aparecen después de cada invocación terminada.
- El historial procede de SQLite, se pagina y se filtra mediante `content.metadata.origin = prompt_tester`.
- Repetir crea una nueva `idempotency_key`; reenviar accidentalmente la misma operación conserva la semántica idempotente normal.
- El timeout visible gobierna la operación completa mediante `execution.timeout_seconds`, acotado por el límite administrativo del Broker. Al vencer, se cancelan las operaciones provider y se persiste `TASK_TIMEOUT`.

`output.language` no se implementa reescribiendo el prompt del usuario, que sigue viajando intacto. Manda solo donde el Broker ya escribe un system prompt propio —`agent` y `mixture_of_agents`—, ahí como instrucción de redactar la respuesta final en ese idioma. En `single` sigue siendo metadata contractual y la interfaz no debe presentarlo como una orden que el modelo vaya a obedecer.

## Pantalla 3 — Comparación de modelos

La vista representa una única tarea `mixture_of_agents`, no varios workflows concurrentes.

- En `fast`, la línea temporal muestra la secuencia serial real.
- En `slow`, la línea temporal muestra carriles solapados únicamente cuando las invocaciones se ejecutaron realmente en paralelo, además de waves, límites y pico de VRAM observado.
- Cada propuesta muestra estado, modelo solicitado y efectivo, tokens, coste y latencia al terminar.
- El panel del árbitro muestra la síntesis raw y la lista completa de candidatos que recibió.
- No se muestra “confianza”, “relevancia”, “cobertura”, “consistencia” ni qué candidato influyó en la síntesis mientras esos valores no sean producidos por un contrato validado.
- No existe un interruptor que fuerce paralelismo inseguro: el usuario elige `slow` y puede fijar un máximo, pero el Resource Scheduler decide el plan seguro.
- No se ofrecen presets `standard`, `verified` o `high_stakes` hasta que estén implementados y probados.

## Proyecciones de lectura necesarias

Las rutas HTMX deben depender de servicios de consulta, nunca de SQL dentro de las plantillas. Antes de construir las pantallas se implementarán DTOs paginados para:

- resumen operativo por ventana temporal;
- cola y tareas con destino solicitado/efectivo;
- detalle de tarea, eventos e invocaciones;
- historial del probador;
- catálogo con provider/deployment/model/capacidades/contexto;
- recursos observados de Ollama y leases;
- salud actual e historial de cambios;
- uso agregado por periodo y proveedor.

La base de estas proyecciones está implementada en `app/dashboard.py` y documentada en [`Phase_5_Read_Models.md`](Phase_5_Read_Models.md). La pantalla de Operación usa `app/dashboard_web.py`, plantillas Jinja2 y fragmentos hipermedia servidos localmente. Permanecen pendientes el historial proactivo de salud y los timestamps de inicio/fin necesarios para medir concurrencia observada.

Los endpoints JSON públicos existentes mantienen su compatibilidad. Las proyecciones se exponen bajo `/api/v1/dashboard/*` y alimentan `/dashboard` y los fragmentos `/dashboard/fragments/*` mediante una misma capa de aplicación.

## Estado de la fase 5.2

- Implementados resumen operativo, cola, tarea activa, salud y recursos/VRAM.
- Implementados polling independiente, actualización manual, reordenación subir/bajar y cancelación.
- Las acciones reutilizan `TaskRepository`; no llaman a providers ni crean rutas de ejecución alternativas.
- La UI muestra únicamente datos persistidos o snapshots actuales con timestamp y usa `N/D` cuando no existe una medición.
- Si Ollama no permite obtener `/api/ps`, el panel sigue cargando y marca recursos como `unavailable`/`N/D`.
- Los recursos CSS y JavaScript son locales. El runtime actual implementa solo el subconjunto de atributos hipermedia utilizado por la pantalla, sin dependencia de CDN.
- Prueba de integración disponible para renderizado, fragmento de cola, reordenación, cancelación y recursos estáticos.

## Estado de la fase 5.3

- Implementada base de `/dashboard/prompt-tester`.
- Implementado `POST /dashboard/actions/prompt-tester` para `Validar` y `Encolar`.
- La accion construye `TaskCreateRequest` y usa `TaskRepository.create_task`; no llama a providers directamente.
- Implementados modos `single` exacto y `mixture_of_agents/fast|slow` manual con proponentes, roles y arbitro.
- JSON de entrada invalido no crea tarea; JSON valido se conserva como `content.prompt`.
- `fallback_allowed` no se activa implicitamente. El permiso de cloud ya no es una casilla: lo deriva el broker de la clasificación de datos elegida (contrato 2.6).
- El request validado se muestra escapado y las pruebas cubren XSS basico.
- Pendiente: historial HTML del probador, cancelacion/repeticion desde la pantalla, resultado raw/uso/fallback/metadata de consenso y seguridad 5.5.

## Estado de la fase 5.4

- Implementada base de `/dashboard/comparison`.
- Se listan tareas `mixture_of_agents` desde SQLite y se abre una comparacion por `task_id`.
- `model_invocations` persiste `started_at` y `completed_at`; filas antiguas sin estos campos degradan a aviso de medicion insuficiente.
- La pantalla separa proponentes y arbitro, muestra modelo, rol, latencia, tokens y coste real.
- Los carriles se calculan desde timestamps persistidos. Solo se muestra solapamiento como `observado` cuando las ventanas temporales se cruzan.
- En `fast` se avisa que la ejecucion es serial. En `slow`, si no hay solapamiento medido, se muestra como no observado.
- No se muestran confianza, atribucion, cobertura ni paralelismo inventado.
- Pendiente: filtros/paginacion completos, detalle por candidato, comparacion entre varias tareas, QA visual automatizada y seguridad 5.5.

## Borrado de modelos del disco (pantalla Modelos)

Cada modelo **local de Ollama** lleva a su izquierda un botón `Borrar` que elimina el modelo del disco duro. Es la única acción irreversible del panel, y su diseño responde a eso:

- **Dos pasos, no un `confirm()` del navegador.** El primer POST no borra: devuelve una confirmación dentro de la propia fila, con el nombre del modelo y los GB que se van a liberar. Solo el segundo POST, que viaja con `confirm=<nombre del modelo>`, ejecuta el borrado. El diálogo nativo no puede decir cuánto vas a perder, se puede tener silenciado en el navegador, y aparece desligado de la fila que lo lanzó.
- **La confirmación se lee sin esfuerzo.** No se encoge a tamaño de nota al pie: es la pregunta más consecuente de la interfaz.
- **Dice qué se va a romper**, no solo cuánto libera (`app.model_references.deletion_warnings`). Comprueba dos cosas: si el nombre del modelo está escrito a mano en `broker_config.yaml` —`ingestion.images.model`, `providers.deepseek.default_model`, `providers.custom[].models`—, que quedaría apuntando a algo inexistente y fallaría en la siguiente tarea que lo use; y si es el **último modelo local** con una capacidad crítica (`embedding`), en cuyo caso esa clase de tareas se queda sin dónde ejecutarse. Un modelo cloud superviviente no cuenta como recambio: sería contestar a otra pregunta, y a una que la clasificación de datos de esas tareas puede tener prohibida. Los patrones de `task_affinity` quedan fuera a propósito: una exclusión que deja de casar con algo no rompe nada, solo sobra. Y **sin consecuencias no se añade ruido**: un aviso que sale siempre enseña a ignorarlo.
- **Solo donde el borrado es posible y honesto.** Ollama es el único proveedor con API de borrado, y el único capaz de saber qué blobs quedan sin referenciar cuando varios modelos comparten capas. Los modelos de Ollama Cloud no ocupan este disco (`MODEL_NOT_LOCAL`) y el resto de proveedores se rechazan (`MODEL_DELETE_UNSUPPORTED`) en vez de adivinar rutas y borrar ficheros a mano.
- **No se borra con trabajo pendiente.** Basta una tarea en cola —no hace falta que se esté ejecutando— para rechazar la operación: una tarea que aún espera turno puede tener por delante justo ese modelo y se encontraría con un `MODEL_UNAVAILABLE` que nadie sabría explicar. Con un solo workflow activo, vaciar la cola es cuestión de poco.
- **Antes de borrar se descarga de memoria**, para no dejar una copia en VRAM sirviendo un modelo que ya no existe en disco.
- Queda registro: log `models.deleted` con proveedor, modelo y bytes liberados.

El borrado físico lo ejecuta el runtime de Ollama (`DELETE /api/delete`), no el broker: es lo que garantiza que el almacén quede consistente.

## Artefactos de la tarea (pantalla Tareas → detalle)

Panel propio en el detalle de una tarea, con los ficheros que produjo. Nace de
un agujero: un modelo capaz de generar imágenes las devolvía, el broker las
guardaba en `state/tasks/…` y la única superficie que podía enseñarlas no las
enseñaba. Se veía el texto *"el modelo respondió con una imagen"* y ahí acababa
todo.

- **La imagen se pinta, no se enumera.** Si el modelo dibujó algo, mirarlo es la
  razón entera de abrir esa pantalla; una fila de tabla con el nombre del
  fichero no responde a "¿ha salido bien?". El tamaño de presentación es
  generoso a propósito (hasta 360 px de alto, con enlace al original a tamaño
  completo): una miniatura obliga a abrir otra pestaña para saber si sirve.
- **La tabla acompaña, no sustituye**: tipo, nombre, tamaño y fecha de cada
  artefacto, incluidos los que no son imágenes (`single_output`,
  `synthesis_output`).
- **Un artefacto podado se sigue listando**, marcado como "ya no está en disco".
  La fila es información —existió y la retención se lo llevó—; lo que no se
  ofrece es un enlace que iba a dar error.
- Los sirve `/dashboard/tasks/{task_id}/artifacts/{artifact_id}`, con la sesión
  del panel. La ruta equivalente de `/api/v1` existe para las apps cliente
  ([`Client_API.md`](Client_API.md) §8.3); duplicarla aquí es lo que evita que
  mirar un PNG exija ir a buscar un token.

En la pantalla **Ficheros**, la contrapartida: una imagen subida no tiene
Markdown, así que su fila no ofrecía nada que mirar. Ahora lleva "Ver imagen"
(`/dashboard/files/{id}/original`).

## Memoria de los modelos locales (pantalla Configuración)

Dos controles contiguos en la sección *Configuración* del formulario, que se
leen juntos o no se entienden:

- **`unload_after_task`** (casilla) — descargar los modelos locales al terminar
  cada tarea. La etiqueta dice explícitamente que **anula el plazo de
  inactividad**: son dos ajustes que se pisan, y descubrirlo probando es un mal
  uso del tiempo de quien opera.
- **`idle_unload_seconds`** (número, `0 = nunca`) — con el broker parado ese
  tiempo (sin tareas corriendo *ni en cola*), los modelos locales que nadie use
  sueltan la memoria. Es el contrapeso de la casilla anterior: sin descargar al
  terminar cada tarea, dos tareas seguidas con el mismo modelo dejan de pagar
  la recarga, y este plazo evita que el último se quede residente toda la
  noche.

Los dos aplican **en caliente**, sin reiniciar: el bucle de inactividad relee la
configuración en cada vuelta ([`Phase_6_Operations.md`](Phase_6_Operations.md)).
Ambos aparecen en la revisión de cambios previa a aplicar, con su etiqueta en
castellano, como el resto de los campos.

## Seguridad

- Todo prompt, respuesta y error se escapa como texto; no se renderiza Markdown o HTML del modelo sin sanitización explícita.
- HTMX y los recursos estáticos se sirven localmente; el dashboard no depende de CDN.
- Las acciones mutables validan `Origin`/`Host` y usan protección CSRF.
- Los prompts se ocultan en listados y solo se revelan en el detalle de una tarea.
- No se muestran headers, claves ni cadenas privadas de razonamiento.
- La gestión de claves queda fuera de la primera entrega del dashboard. Se mantiene Windows Credential Manager mediante CLI hasta disponer de autenticación administrativa y auditoría específicas.

## Estado de la fase 5.5

- Implementado token CSRF de doble envio para `/dashboard/actions/*`.
- Implementada validacion `Origin`/`Referer` contra `Host` en acciones mutables del dashboard.
- Las paginas HTML sirven token en meta/formulario y el runtime local envia `X-CSRF-Token`.
- Implementadas cabeceras `Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options` y `Referrer-Policy`.
- Pendiente: autenticacion administrativa, auditoria persistente, CSP sin `unsafe-inline`, QA visual automatizada y revision final de XSS en todas las superficies.

## Prerrequisitos bloqueantes

1. **Base completada:** admisión con capacidad uno para `single/fast` y capacidad acotada para proponentes `slow`, manteniendo un solo workflow activo.
2. **Completado:** selección exacta `provider/deployment/model`, incluida la comprobación previa a cada invocación manual.
3. **Completado:** `execution.timeout_seconds` aplicado a la tarea completa con error tipado y cancelación.
4. **Base completada:** crear las proyecciones paginadas y agregaciones de resumen, tareas, detalle, recursos y uso, sin cargar todo el historial en memoria.
5. **Parcial:** exponer snapshot real de VRAM/leases. Sigue pendiente persistir cambios de salud.
6. **Completado en contrato/progreso:** diferenciar coste real, presupuesto máximo y estimación; `max_cost_usd` ya no se presenta como coste reservado.
7. Convertir los leases de modelo en contadores por invocación para impedir que una llamada descargue un modelo todavía usado por otra.
8. Reservar VRAM y peor coste de toda una wave antes de lanzarla; una reserva parcial no inicia ninguna invocación de la wave.
9. Ejecutar las waves de `slow` con `asyncio.TaskGroup`, cancelación conjunta, deadline compartido y persistencia individual de inicio/fin/error.
10. Añadir tests de autorización, CSRF, XSS, paginación, `fast` serial, solapamiento real en `slow`, límites de concurrencia, degradación a waves/secuencial, cancelación y consistencia de métricas.

## Criterio de terminación

Una pantalla solo se considera implementada cuando cada cifra y estado puede rastrearse hasta SQLite o una comprobación de infraestructura con timestamp, y cada acción tiene una prueba de integración que demuestra que usa la cola normal y respeta el slot LLM único.
