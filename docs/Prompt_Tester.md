# Probador de Prompts del AI Broker

## Estado y fase

Funcionalidad de la **fase 5.3 del dashboard operativo**. La base del probador ya existe en `/dashboard/prompt-tester` y `/dashboard/actions/prompt-tester`; este documento mantiene el alcance completo y los pendientes. La lógica común de las tres pantallas y sus prerrequisitos están en [`Phase_5_Dashboard.md`](Phase_5_Dashboard.md).

## Estado actual de implementacion

La base de la fase 5.3 ya esta implementada en:

- `GET /dashboard/prompt-tester`: formulario local del probador.
- `POST /dashboard/actions/prompt-tester`: validacion y encolado.

La ruta construye un `TaskCreateRequest` normal y usa la cola durable del Broker. No llama directamente a Ollama, DeepSeek ni a ningun provider. La base implementada cubre entrada `Prompt`/`JSON`, modelo `single` exacto, `mixture_of_agents/fast|slow` manual, roles de proponentes, arbitro exacto, limites de generacion, privacidad, cloud, fallback, timeout, coste, prioridad y preview del request validado.

Añadido despues de la base (julio 2026): estrategia `agent` con casillas de skills (incluida "Ejecutar código (sandbox)" cuando `sandbox.enabled`), proponentes del mixture con skills, selector de compresion de prompt por prueba con vista previa fiel, combos de modelo filtrables que excluyen modelos no operativos, avisos por capacidades sondeadas (JSON mode/tools), precheck de tools antes de encolar, seguimiento del estado de la tarea encolada por fragmento, y casillas de **ficheros adjuntos** (`broker_file` con tokens estimados; adjuntos no `ready` se rechazan sin encolar). CSRF/Origin y sesion admin quedaron cubiertos por la fase 5.5.

Quedan pendientes: historial HTML filtrado por `origin = prompt_tester`, cancelacion y repeticion desde la propia pantalla, y visualizacion completa de resultado raw/uso/fallback/metadata de consenso (parcialmente cubierta por el detalle de tarea y la pantalla Comparacion).

## Objetivo

Permitir probar manualmente un prompt contra un modelo concreto o contra una selección concreta de `mixture_of_agents`, usando exactamente la misma API, cola, límites, persistencia y seguridad que cualquier otro cliente del Broker.

El probador es una interfaz de diagnóstico. No crea workflows de conocimiento, no consulta Internet, no modifica Obsidian y no llama directamente a Ollama o DeepSeek.

## Modos de entrada

### Prompt libre

Editor de texto multilínea. El contenido se copia sin reescritura a `content.prompt`.

### JSON

Editor de JSON con validación sintáctica previa. El JSON es **contenido para el LLM**, no un request administrativo del Broker. El texto original —incluidos orden, espacios y saltos— se conserva en `content.prompt`; parsearlo sirve únicamente para detectar errores de sintaxis y no autoriza al Broker a interpretar su semántica.

En ambos modos se muestran longitud, cota conservadora de contexto y errores antes del envío. No se trunca automáticamente.

## Estrategias de ejecución

### Modelo único

- `execution.strategy = single`.
- El usuario elige una referencia exacta `provider + deployment + model` del catálogo descubierto.
- La selección exacta usa la referencia contractual `target_model` con `provider + deployment + model`; `preferred_model` se conserva para compatibilidad, pero no basta para distinguir destinos homónimos.
- La UI desactiva sustitución cuando se solicita probar exactamente ese modelo.
- Puede habilitarse fallback explícitamente; nunca se activa de forma implícita.

### Automática — el broker elige (desde 2026-11-20)

- `execution.strategy = auto`, sin `target_model` ni lista de proveedores: el broker elige.
- Con `strategy_router.enabled`, el meta-router clasifica la petición y elige estrategia y modelos; la decisión y sus motivos quedan en el detalle de la tarea y en **Enrutamiento**. Con el meta-router desactivado se resuelve a modelo único y el modelo sale del ranking de tiempo esperado; la página lo avisa y enlaza a Configuración.
- La frontera de datos sale solo de la clasificación, igual que por API: con `confidential` o `local_only` el contrato acota las skills por defecto a las locales en vez de rechazar la petición.
- Admite el troceo de adjuntos que no caben (`long_context: map_reduce`), como `single`.
- Motivo: la página Enrutamiento invitaba a probar `auto` «desde el probador» y el probador no lo ofrecía; el meta-router solo se podía ejercitar por API.

### Mixture of LLMs determinado

- `execution.strategy = mixture_of_agents`.
- `preset = fast` usa ejecución serial; `preset = slow` permite proponentes paralelos o por oleadas. Ambos usan `selection.mode = manual` en el probador.
- El usuario selecciona de uno a cinco proponentes, sus etiquetas de rol y un árbitro exacto.
- Cada referencia incluye proveedor, deployment y modelo para distinguir local de cloud.
- La UI valida modelos disponibles, referencias completas, política cloud, presupuesto, quórum, timeout y contexto antes de encolar.
- En `fast`, proponentes y árbitro se ejecutan uno a uno. En `slow`, los proponentes pueden solaparse dentro de una única tarea y el árbitro espera a la barrera. Los roles son metadata auditable y no provocan que el Broker reescriba el prompt.
- Presets `standard`, `verified` y `high_stakes` solo se habilitarán cuando estén implementados en el coordinador; no aparecerán como opciones funcionales antes.

## Controles

- Tipo de entrada: `Prompt` o `JSON`.
- Estrategia: `Modelo único` o `Mixture of LLMs`.
- Catálogo filtrable por proveedor, deployment, capacidad y contexto.
- Modelo único o lista ordenada de proponentes más árbitro.
- Temperatura, máximo de tokens, formato de salida y JSON Schema opcional.
- Clasificación de datos, autorización cloud, proveedores permitidos, fallback, timeout y coste máximo.
- Acciones `Validar`, `Encolar`, `Cancelar` y `Repetir como nueva prueba`.

## Ejecución y persistencia

`Encolar` construye un `TaskCreateRequest` v2 normal y llama a `POST /api/v1/tasks`. No se crea un canal privilegiado:

- la tarea queda en la cola durable;
- solo existe un workflow activo global;
- se aplican semáforo, VRAM, contexto, coste, cancelación e idempotencia;
- el origen se marca únicamente como metadata opaca `origin = prompt_tester`;
- cada ejecución usa una nueva clave idempotente, salvo repetición explícita del mismo request.

El historial se obtiene de las tareas persistidas, no de estado exclusivo del navegador.

## Resultado visible

La pantalla muestra sin interpretar:

- estado, posición, fase y tiempo transcurrido;
- contenido raw o embedding;
- modelo efectivo y si hubo fallback;
- tokens, coste y latencia;
- para mixture: proponentes, árbitro, plan solicitado/efectivo, waves, concurrencia observada, advertencias y metadata de consenso disponible;
- request final validado y respuesta técnica para copiar.

El HTML escapa siempre prompts y respuestas. El contenido del LLM nunca se inserta como HTML confiable. No se muestran secretos, cabeceras de autorización ni cadenas privadas de razonamiento.

No se muestran porcentajes de generación, tokens/s, confianza ni atribución de candidatos si el provider o el contrato no producen esos datos. `output.language` nunca se añade al prompt del usuario: en `agent` y `mixture_of_agents` viaja como instrucción dentro del system prompt que el Broker ya escribe, y en `single` es metadata sin efecto.

## Errores esperados

La UI presenta códigos tipados como `CONTRACT_VALIDATION_FAILED`, `MODEL_UNAVAILABLE`, `MODEL_CAPABILITY_MISMATCH`, `CONTEXT_LIMIT_EXCEEDED`, `BUDGET_EXCEEDED`, `PROVIDER_UNAVAILABLE`, `CONSENSUS_QUORUM_NOT_REACHED` y `CANCELLED`, conservando el request para corregirlo y volver a enviarlo.

## Criterios de aceptación

1. Un prompt libre llega al provider sin modificaciones.
2. Un JSON inválido no crea una tarea; uno válido conserva exactamente el texto introducido.
3. El modo single usa el modelo exacto seleccionado o falla si fallback está desactivado.
4. El modo mixture persiste los proponentes, etiquetas de rol y árbitro elegidos; `fast` es serial y `slow` demuestra solapamiento real cuando el plan efectivo es paralelo.
5. Las pruebas comparten cola y nunca ejecutan LLMs fuera del worker normal.
6. Una generación lenta no bloquea la interfaz; puede consultarse y cancelarse.
7. Recargar el navegador conserva el historial y los estados mediante SQLite.
8. Prompts y respuestas con HTML o instrucciones hostiles se muestran como texto seguro.
9. Privacidad, cloud, presupuesto y contexto se validan igual que en la API pública.
10. Las pruebas automáticas cubren construcción de requests, validación JSON, selección manual, XSS, cancelación y recuperación tras reinicio.
11. El timeout elegido limita realmente la ejecución completa y produce un error tipado.
12. Ningún dato visible se simula: las métricas proceden de tareas, invocaciones o health checks con timestamp.
13. `slow` nunca activa un segundo workflow Broker y nunca supera el límite de invocaciones, VRAM, presupuesto o cuotas reservado para su wave.

## Base backend completada

- `target_model` se valida por identidad completa y vuelve a comprobarse justo antes de invocar.
- `execution.timeout_seconds` limita la tarea completa y cancela las operaciones provider pendientes con `TASK_TIMEOUT`.
- El progreso separa `budget_limit_usd`, `cost_estimated_usd` y `cost_actual_usd`; un límite no se presenta como coste reservado.
- `fast` conserva concurrencia uno y `slow` puede lanzar proponentes concurrentes dentro del único workflow activo.

## Base UI completada

- Formulario server-rendered sin CDN.
- Validacion sintactica de JSON sin interpretar su semantica.
- Encolado de `single` con `target_model.provider/deployment/model`.
- Encolado de `mixture_of_agents/fast|slow` con `selection.mode = manual`.
- `fallback_allowed` solo se activa cuando el usuario lo marca. La casilla «Permitir cloud» se retiró: tener dos mandos de privacidad que había que acertar a la vez era el problema, así que el permiso se deriva del desplegable «Clasificación de datos» (Confidencial y Solo local se quedan en la máquina).
- El contenido del usuario y el preview se escapan como texto.
- Pruebas de integracion para render, JSON invalido sin tarea, single exacto, mixture manual y XSS basico.
