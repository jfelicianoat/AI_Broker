(() => {
  const processed = new WeakSet();
  const processedScroll = new WeakSet();
  const scrollStorageKey = "ai-broker-dashboard-scroll";
  const testerStorageKey = "ai-broker-tester-form";
  // Solo se usa cuando la respuesta llega sin título propio; el habitual lo pone
  // el servidor, que es quien sabe si ha fallado guardar, validar o sondear.
  const CONFIG_ERROR_TITLE = "No se ha guardado la configuración";
  const refreshMap = {
    "#summary-panel": "/dashboard/fragments/summary",
    "#queue-panel": "/dashboard/fragments/queue",
    "#queue-preview-panel": "/dashboard/fragments/queue-preview",
    "#active-panel": "/dashboard/fragments/active",
    "#health-panel": "/dashboard/fragments/health",
    "#resources-panel": "/dashboard/fragments/resources",
    "#history-panel": "/dashboard/fragments/history",
    "#waiting-client-panel": "/dashboard/fragments/waiting-client",
    // Sin URL fija: depende de la tarea y la lleva el propio panel en hx-get
    // (solo mientras la tarea sigue viva, que es cuando se puede cancelar).
    "#task-detail-panel": null
  };

  function toast(message) {
    const node = document.querySelector("#toast");
    if (!node) return;
    node.textContent = message;
    node.classList.add("visible");
    window.setTimeout(() => node.classList.remove("visible"), 2600);
  }

  function csrfToken() {
    const meta = document.querySelector("meta[name='csrf-token']");
    return meta ? meta.getAttribute("content") : "";
  }

  // Banner persistente para fallos del autorrefresco: a diferencia del toast
  // (2,6s y se pisa entre errores), permanece visible mientras el broker no
  // responda y desaparece con la primera respuesta correcta.
  function setConnBanner(message) {
    const node = document.querySelector("#conn-banner");
    if (!node) return;
    if (message) {
      node.textContent = message;
      node.hidden = false;
    } else if (!node.hidden) {
      node.hidden = true;
      node.textContent = "";
    }
  }

  // Confirmación con <dialog> propio en lugar de window.confirm: el modal
  // nativo bloquea la cola de eventos del navegador y rompe cualquier
  // automatización o test headless del panel.
  function confirmDialog(message) {
    const dialog = document.querySelector("#confirm-dialog");
    if (!dialog || typeof dialog.showModal !== "function") {
      return Promise.resolve(window.confirm(message));
    }
    const text = dialog.querySelector("[data-confirm-message]");
    if (text) text.textContent = message;
    return new Promise((resolve) => {
      const accept = dialog.querySelector("[data-confirm-accept]");
      const cancel = dialog.querySelector("[data-confirm-cancel]");
      const onAccept = () => dialog.close("accept");
      const onCancel = () => dialog.close("cancel");
      const onClose = () => {
        if (accept) accept.removeEventListener("click", onAccept);
        if (cancel) cancel.removeEventListener("click", onCancel);
        dialog.removeEventListener("close", onClose);
        resolve(dialog.returnValue === "accept");
      };
      if (accept) accept.addEventListener("click", onAccept);
      if (cancel) cancel.addEventListener("click", onCancel);
      dialog.addEventListener("close", onClose);
      dialog.returnValue = "cancel";
      dialog.showModal();
      if (cancel) cancel.focus();
    });
  }

  function connBannerMessage(error) {
    const message = error && error.message ? error.message : "";
    // Errores HTTP propios (403 de sesión, "Error NNN") ya vienen redactados;
    // cualquier otra cosa es un fallo de red del fetch.
    if (/^(Error \d|Sesión)/.test(message)) return message;
    return "Sin conexión con el broker: se reintenta automáticamente.";
  }

  function httpErrorMessage(status) {
    // El 403 del panel es casi siempre una sesión/cookie CSRF caducada en una
    // pestaña vieja: recargar la página emite credenciales frescas.
    if (status === 403) return "Sesión del panel caducada: recarga la página (F5) y vuelve a intentarlo.";
    return `Error ${status}`;
  }

  // Códigos que el servidor devuelve en `detail` para las acciones del panel.
  // Un "Error 409" a secas no le dice al operador ni qué ha pasado ni qué
  // hacer; estos textos sí, y casi todos se resuelven mirando el panel ya
  // refrescado.
  const ACTION_ERROR_MESSAGES = {
    TASK_NOT_QUEUED: "La tarea ya no está en cola (ha empezado, terminado o se canceló). El panel se ha refrescado.",
    QUEUE_CHANGED: "La cola cambió mientras la reordenabas. El panel se ha refrescado: vuelve a intentarlo.",
    TASK_NOT_FOUND: "Esa tarea ya no existe. El panel se ha refrescado.",
    FILE_NOT_FOUND: "Ese fichero ya no existe. El panel se ha refrescado.",
    INVALID_DIRECTION: "Movimiento de cola no válido.",
    NO_TASKS_SELECTED: "No hay ninguna tarea marcada.",
    TOO_MANY_TASKS: "Demasiadas tareas en una sola cancelación: usa «Cancelar todas las pendientes».",
  };

  async function actionErrorMessage(response) {
    let code = null;
    let message = null;
    try {
      const payload = await response.clone().json();
      const detail = payload && payload.detail;
      if (typeof detail === "string") code = detail;
      else if (detail && typeof detail === "object") {
        code = detail.code || null;
        message = detail.message || null;
      }
    } catch (_) {
      // Cuerpo no JSON (HTML de error, vacío): se queda el mensaje por estado.
    }
    if (code && ACTION_ERROR_MESSAGES[code]) return ACTION_ERROR_MESSAGES[code];
    if (message) return message;
    if (response.status === 403) return httpErrorMessage(403);
    return code ? `${httpErrorMessage(response.status)}: ${code}` : httpErrorMessage(response.status);
  }

  function rememberScroll() {
    try {
      window.sessionStorage.setItem(scrollStorageKey, JSON.stringify({
        path: window.location.pathname,
        x: window.scrollX,
        y: window.scrollY,
        at: Date.now()
      }));
    } catch (_) {
      // Session storage can be disabled; the action still works without scroll restore.
    }
  }

  function restoreScroll() {
    if (window.location.hash) return;
    try {
      const raw = window.sessionStorage.getItem(scrollStorageKey);
      if (!raw) return;
      const saved = JSON.parse(raw);
      window.sessionStorage.removeItem(scrollStorageKey);
      if (saved.path !== window.location.pathname || Date.now() - Number(saved.at || 0) > 10 * 60 * 1000) return;
      window.requestAnimationFrame(() => window.scrollTo(Number(saved.x || 0), Number(saved.y || 0)));
    } catch (_) {
      // Ignore stale or malformed scroll state.
    }
  }

  function progressId() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return `probe-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  function setProbeProgress(panel, progress) {
    if (!panel) return;
    const label = panel.querySelector("[data-probe-progress-label]");
    const detail = panel.querySelector("[data-probe-progress-detail]");
    const bar = panel.querySelector("[data-probe-progress-bar]");
    const title = panel.querySelector("[data-probe-progress-title]");
    const completed = Number(progress.completed || 0);
    const total = Number(progress.total || 0);
    const percent = total > 0 ? Math.max(0, Math.min(100, Math.round((completed / total) * 100))) : 8;
    panel.hidden = false;
    // Una tanda que se cortó o que deja cola termina en "stopped", no en el
    // verde de "completado": el color es lo primero que se lee, y decía que
    // todo había ido bien cuando quedaban 233 modelos sin analizar.
    const summary = progress.summary || null;
    const unfinished = Boolean(summary && (summary.stop_reason || Number(summary.pending || 0) > 0));
    panel.dataset.phase = progress.phase === "completed" && unfinished ? "stopped" : (progress.phase || "running");
    if (title) title.textContent = probeTitleText(progress, unfinished);
    // scaleX en vez de width: el ancho es fijo al 100% y solo se escala, así
    // que el avance no fuerza recálculo de layout en cada fotograma.
    if (bar) bar.style.transform = `scaleX(${(percent / 100).toFixed(4)})`;
    // La tanda no es el catálogo: con 242 modelos y un tope de 50, "50/50"
    // parecía el final del análisis. El resto de la cola va siempre al lado.
    const queued = Number(progress.queued || 0);
    const rest = queued > total ? ` de ${queued} en cola` : "";
    if (label) {
      const stopped = Boolean(summary && summary.stop_reason);
      if (progress.phase === "completed") label.textContent = `${stopped ? "Tanda parada" : "Tanda completada"}: ${completed}/${total || completed}${rest}`;
      else if (progress.phase === "failed") label.textContent = "Análisis detenido";
      else if (total > 0) label.textContent = `Progreso de tanda: ${completed}/${total}${rest}`;
      else label.textContent = "Preparando catálogo...";
    }
    if (detail) {
      const summaryText = probeSummaryText(progress.summary);
      if (progress.error) detail.textContent = progress.error;
      else if (progress.phase === "completed" && summaryText) detail.textContent = summaryText;
      else if (progress.current_model) detail.textContent = `Modelo actual: ${progress.current_model}`;
      else if (progress.last_result && progress.last_result.name) {
        detail.textContent = `Ultimo: ${progress.last_result.name} - ${progress.last_result.compatibility || "sin clasificar"}`;
      } else detail.textContent = "Esperando primera respuesta del proveedor.";
    }
  }

  // "Detenida" y "queda cola" no son lo mismo: una tanda que recorre entera su
  // tope y deja 214 por analizar ha funcionado, solo que el catálogo no cabe en
  // una pulsación. Llamarlas igual hacía leer como avería lo que es normal.
  function probeTitleText(progress, unfinished) {
    if (progress.phase === "failed") return "No se pudo analizar";
    if (progress.phase !== "completed") return "Analizando compatibilidad";
    if (progress.summary && progress.summary.stop_reason) return "Análisis detenido";
    return unfinished ? "Tanda completada: queda cola" : "Análisis completado";
  }

  // Lo que la tanda dejó sin hacer, en una línea. Sin esto el panel anunciaba
  // "Compatibilidad actualizada" igual cuando no había analizado ni un modelo.
  function probeSummaryText(summary) {
    if (!summary) return "";
    const resolved = Number(summary.resolved || 0);
    const total = Number(summary.catalog_total || 0);
    const pending = Number(summary.pending || 0);
    const limited = Number(summary.rate_limited || 0);
    const parts = [`${resolved} clasificados de ${total}`];
    // Un límite de tasa suelto ya no corta la tanda: en una pasarela es una
    // ruta agotada entre muchas. Se cuenta aparte de la parada, que ahora solo
    // ocurre cuando ninguna llamada llega a pasar.
    if (limited > 0) parts.push(`${limited} con límite de tasa (se reintentan)`);
    if (summary.features_paused) parts.push("sondeo de capacidades aparcado por límite de tasa");
    if (summary.stop_reason === "rate_limited") parts.push("detenida: el proveedor no atiende ahora mismo");
    if (pending > 0) parts.push(`quedan ${pending} sin analizar: vuelve a pulsar para seguir`);
    else parts.push("no queda ninguno pendiente");
    return parts.join(" · ");
  }

  async function fetchProbeProgress(providerId, id) {
    try {
      const response = await fetch(`/dashboard/actions/providers/${encodeURIComponent(providerId)}/probe/progress?progress_id=${encodeURIComponent(id)}`, {
        headers: {"Accept": "application/json"}
      });
      return response.ok ? await response.json() : null;
    } catch (_) {
      // The form submission result will surface the real failure if polling misses once.
      return null;
    }
  }

  async function pollProbeProgress(providerId, id, panel, stop) {
    while (!stop.done) {
      const progress = await fetchProbeProgress(providerId, id);
      if (progress) {
        stop.progress = progress;
        setProbeProgress(panel, progress);
        if (progress.phase === "completed" || progress.phase === "failed") return;
      }
      await new Promise((resolve) => window.setTimeout(resolve, 850));
    }
  }

  function submitterProviderId(submitter) {
    return submitter ? submitter.getAttribute("data-provider-probe") : null;
  }

  // Tras reemplazar #config-panel el nodo anterior ya no está en el documento:
  // hay que volver a buscar la barra de esta misma fila para escribir en ella.
  function freshProbePanel(index) {
    return index ? document.querySelector(`[data-probe-progress="${index}"]`) : null;
  }

  // El id del proveedor se lee del formulario, no del atributo: una fila
  // recién dada de alta todavía no existe en el YAML y el servidor la
  // renderiza con el relleno 'provider-N', que nunca casa con nada.
  function probeProviderId(form, submitter) {
    const index = submitter.getAttribute("data-provider-index");
    const field = index ? form.querySelector(`[name="custom_provider_${index}_id"]`) : null;
    const typed = field ? field.value.trim() : "";
    return typed || (submitterProviderId(submitter) || "");
  }

  // Las acciones del panel responden 303 al éxito y 200 con la página de
  // errores al fallo, así que `response.ok` da verde en los dos casos: lo que
  // distingue de verdad es si la respuesta trae el aviso de error.
  function configErrorMessages(doc) {
    const alert = doc.querySelector(".alert.danger.config-alert");
    if (!alert) return [];
    const items = Array.from(alert.querySelectorAll("li"))
      .map((item) => item.textContent.trim())
      .filter(Boolean);
    return items.length ? items : [alert.textContent.trim()];
  }

  // Guardar, validar y sondear comparten esta barra, y solo el servidor sabe
  // cuál de las tres ha fallado: el título viaja en el aviso que devuelve, en
  // vez de estar fijo aquí contradiciendo al mensaje que encabeza.
  function alertTitle(alert) {
    const heading = alert ? alert.querySelector("strong") : null;
    const title = heading ? heading.textContent.trim() : "";
    return title || CONFIG_ERROR_TITLE;
  }

  function configErrorTitle(doc) {
    return alertTitle(doc.querySelector(".alert.danger.config-alert"));
  }

  // Campo al que apunta cada error, cuando el mensaje permite deducirlo. Los
  // del panel de proveedores nombran el índice de la fila o el id del
  // proveedor, que es lo que se puede resolver contra el formulario; los
  // demás se quedan sin salto en vez de adivinar.
  // El sondeo nombra al proveedor por su rótulo visible (display_name, o el id
  // si no lo tiene), no por el índice de la fila: hay que buscarlo por los dos
  // campos para saber qué ficha abrir.
  function providerIndexByName(form, name) {
    const needle = (name || "").trim().toLowerCase();
    if (!needle) return null;
    const owner = Array.from(form.querySelectorAll('[name^="custom_provider_"][name$="_id"], [name^="custom_provider_"][name$="_display_name"]'))
      .find((input) => input.value.trim().toLowerCase() === needle);
    return owner ? owner.getAttribute("name").split("_")[2] : null;
  }

  function errorTargetField(message) {
    const form = document.querySelector("form.config-form");
    if (!form) return null;
    // "Activa el proveedor X antes de analizarlo": la casilla que falta está en
    // la cabecera de la ficha, lejos de los campos que el usuario acaba de
    // rellenar, así que sin este salto el aviso no dice dónde se corrige.
    const inactive = message.match(/Activa el proveedor (.+?) antes de analizar/i);
    if (inactive) {
      const index = providerIndexByName(form, inactive[1]);
      if (index) return form.querySelector(`[name="custom_provider_${index}_enabled"]`);
    }
    // Falta la credencial de un api_key_env declarado: casi siempre sobra el
    // campo, no falta la variable.
    const credentials = message.match(/Falta credencial para (.+?):/i);
    if (credentials) {
      const index = providerIndexByName(form, credentials[1]);
      if (index) return form.querySelector(`[name="custom_provider_${index}_api_key_env"]`);
    }
    const byIndex = message.match(/Proveedor custom (\d+)\s*:/i);
    if (byIndex) return form.querySelector(`[name="custom_provider_${byIndex[1]}_id"]`);
    const byId = message.match(/Proveedor custom ([A-Za-z0-9_-]+)\s*:/i);
    if (!byId) return null;
    const owner = Array.from(form.querySelectorAll('[name^="custom_provider_"][name$="_id"]'))
      .find((input) => input.value.trim().toLowerCase() === byId[1].toLowerCase());
    if (!owner) return null;
    const index = owner.getAttribute("name").split("_")[2];
    if (/base_url/i.test(message)) return form.querySelector(`[name="custom_provider_${index}_base_url"]`);
    if (/modelo|sincronizar/i.test(message)) return form.querySelector(`[name="custom_provider_${index}_sync_models"]`);
    return owner;
  }

  // Las fichas de proveedor viven ocultas tras un combo: saltar a un campo sin
  // abrir la suya llevaría a un elemento invisible.
  function revealField(field) {
    const card = field.closest("[data-provider-card]");
    if (!card) return;
    const picker = document.querySelector("[data-provider-picker]");
    const value = card.getAttribute("data-provider-card");
    if (picker && picker.value !== value) {
      picker.value = value;
      picker.dispatchEvent(new Event("change", {bubbles: true}));
    }
  }

  function jumpToField(field) {
    revealField(field);
    const wrapper = field.closest(".field") || field.parentElement;
    document.querySelectorAll(".field-flagged").forEach((node) => node.classList.remove("field-flagged"));
    if (wrapper) wrapper.classList.add("field-flagged");
    if (field.scrollIntoView) field.scrollIntoView({block: "center"});
    field.focus({preventScroll: true});
  }

  function dismissConfigErrors() {
    document.querySelectorAll(".config-error-bar").forEach((node) => node.remove());
    document.body.classList.remove("has-config-error-bar");
  }

  // El aviso se ancla al borde inferior en vez de reemplazar el panel: el
  // formulario mide varias pantallas, y repintarlo desde el servidor borraría
  // lo que el usuario acaba de escribir, que es justo lo que debe corregir.
  function showConfigErrors(messages, heading) {
    if (!messages.length) return;
    dismissConfigErrors();
    const bar = document.createElement("div");
    bar.className = "config-error-bar";
    bar.setAttribute("role", "alert");
    const list = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = heading || CONFIG_ERROR_TITLE;
    const items = document.createElement("ul");
    messages.forEach((message) => {
      const item = document.createElement("li");
      item.textContent = message;
      const field = errorTargetField(message);
      if (field) {
        const jump = document.createElement("button");
        jump.type = "button";
        jump.className = "jump";
        jump.textContent = "Ir al campo";
        jump.addEventListener("click", () => jumpToField(field));
        item.appendChild(jump);
      }
      items.appendChild(item);
    });
    list.appendChild(title);
    list.appendChild(items);
    const close = document.createElement("button");
    close.type = "button";
    close.className = "close";
    close.textContent = "Cerrar";
    close.setAttribute("aria-label", "Cerrar avisos");
    close.addEventListener("click", dismissConfigErrors);
    bar.appendChild(list);
    bar.appendChild(close);
    document.body.appendChild(bar);
    document.body.classList.add("has-config-error-bar");
  }

  function formPayload(form, submitter) {
    const data = new FormData(form);
    if (submitter && submitter.name) data.set(submitter.name, submitter.value || "");
    return new URLSearchParams(data);
  }

  async function submitHtmlForm(form, submitter, targetSelector, successMessage) {
    const target = document.querySelector(targetSelector);
    if (!target) return false;
    const action = (submitter && submitter.getAttribute("formaction")) || form.getAttribute("action") || window.location.href;
    const method = (form.getAttribute("method") || "POST").toUpperCase();
    if (submitter) {
      submitter.disabled = true;
      submitter.setAttribute("aria-busy", "true");
    }
    try {
      const response = await fetch(action, {
        method,
        body: formPayload(form, submitter),
        headers: {
          "Accept": "text/html",
          "X-CSRF-Token": csrfToken()
        }
      });
      if (!response.ok) throw new Error(httpErrorMessage(response.status));
      const html = await response.text();
      const next = new DOMParser().parseFromString(html, "text/html");
      const errors = configErrorMessages(next);
      if (errors.length) {
        showConfigErrors(errors, configErrorTitle(next));
        return true;
      }
      const nextTarget = next.querySelector(targetSelector);
      if (!nextTarget) throw new Error("Respuesta sin fragmento actualizable");
      dismissConfigErrors();
      target.outerHTML = nextTarget.outerHTML;
      bind(document);
      if (successMessage) toast(successMessage);
      return true;
    } catch (error) {
      toast(error.message || "No se pudo actualizar");
      return true;
    } finally {
      if (submitter) {
        submitter.disabled = false;
        submitter.removeAttribute("aria-busy");
      }
    }
  }

  // El probador pinta su resultado (error, tarea encolada o validación) ARRIBA
  // del formulario, pero los botones están abajo del todo: tras pulsar Encolar
  // el operador seguía viendo el pie de la página y un aviso genérico
  // "Probador actualizado" que salía igual cuando NO se había creado nada.
  // Aquí se anuncia lo que pasó de verdad y se lleva el aviso a la vista.
  function announceTesterOutcome() {
    const main = document.querySelector("main.content");
    if (!main) return;
    const notice = main.querySelector(".alert.danger, .alert.success")
      || main.querySelector(".alert.info");
    if (!notice) {
      toast("Probador actualizado");
      return;
    }
    const heading = notice.querySelector("strong");
    const text = heading ? heading.textContent.trim() : "Probador actualizado";
    toast(text === "Impacto operativo validado" ? "Petición validada: no se ha creado ninguna tarea" : text);
    if (!notice.hasAttribute("tabindex")) notice.setAttribute("tabindex", "-1");
    const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    notice.scrollIntoView({ block: "start", behavior: reduce ? "auto" : "smooth" });
    notice.focus({ preventScroll: true });
  }

  async function submitProbeForm(form, submitter) {
    if (!submitterProviderId(submitter)) return false;
    const providerId = probeProviderId(form, submitter);
    const index = submitter.getAttribute("data-provider-index");
    const panel = index ? form.querySelector(`[data-probe-progress="${index}"]`) : null;
    if (!providerId) {
      setProbeProgress(panel, {phase: "failed", error: "Indica el id del proveedor antes de analizarlo."});
      toast("Indica el id del proveedor antes de analizarlo.");
      return true;
    }
    const id = progressId();
    const stop = {done: false};
    const data = new FormData(form);
    data.set("probe_progress_id", id);
    submitter.disabled = true;
    submitter.setAttribute("aria-busy", "true");
    setProbeProgress(panel, {phase: "preparing", completed: 0, total: null, current_model: null});
    const poll = pollProbeProgress(providerId, id, panel, stop);
    try {
      const action = `/dashboard/actions/providers/${encodeURIComponent(providerId)}/probe`;
      const response = await fetch(action, {
        method: "POST",
        body: new URLSearchParams(data),
        headers: {
          "Accept": "text/html",
          "X-CSRF-Token": csrfToken()
        }
      });
      stop.done = true;
      await poll;
      // El sondeo periódico duerme 850 ms: cuando la tanda termina dentro de
      // esa ventana, el último progreso leído es todavía un "running" sin
      // resumen y el resultado se anunciaba en blanco. Se lee una vez más,
      // ya con la tanda cerrada en el servidor.
      // "unknown" es la entrada ya purgada del servidor: no sustituye a lo que
      // el sondeo periódico sí llegó a leer.
      const finalProgress = await fetchProbeProgress(providerId, id);
      if (finalProgress && finalProgress.phase !== "unknown") stop.progress = finalProgress;
      if (!response.ok) throw new Error(httpErrorMessage(response.status));
      const html = await response.text();
      const next = new DOMParser().parseFromString(html, "text/html");
      const errors = configErrorMessages(next);
      if (errors.length) {
        // La barra se queda hasta que se corrige; el toast dura 2,6 s y el
        // usuario necesita leer qué falla sin perder lo escrito.
        showConfigErrors(errors, configErrorTitle(next));
        throw new Error(errors[0]);
      }
      const nextPanel = next.querySelector("#config-panel");
      const current = document.querySelector("#config-panel");
      if (!nextPanel || !current) throw new Error("Respuesta sin panel de configuración");
      dismissConfigErrors();
      current.outerHTML = nextPanel.outerHTML;
      bind(document);
      // El panel que vuelve del servidor trae la barra de progreso otra vez
      // oculta, así que el resultado de la tanda desaparecía en cuanto se
      // pintaba: solo quedaba el toast, 2,6 s, y el aviso del servidor, que
      // está arriba del formulario y varias pantallas por encima del botón.
      // Se repinta sobre el panel nuevo y se queda hasta la próxima pulsación.
      if (stop.progress) setProbeProgress(freshProbePanel(index), stop.progress);
      const summaryText = probeSummaryText(stop.progress && stop.progress.summary);
      toast(summaryText ? `Compatibilidad: ${summaryText}` : "Compatibilidad actualizada");
      return true;
    } catch (error) {
      stop.done = true;
      setProbeProgress(panel, {phase: "failed", error: error.message || "No se pudo analizar compatibilidad"});
      toast(error.message || "No se pudo analizar compatibilidad");
      submitter.disabled = false;
      submitter.removeAttribute("aria-busy");
      return true;
    }
  }

  async function requestAndSwap(element, method, url, options) {
    const silent = Boolean(options && options.silent);
    const confirmMessage = element.getAttribute("hx-confirm");
    if (confirmMessage && !(await confirmDialog(confirmMessage))) return true;
    element.setAttribute("aria-busy", "true");
    try {
      // hx-vals viaja como formulario urlencoded: es lo que leen los
      // endpoints del panel (_read_urlencoded_form). Sin esto el POST llegaba
      // vacío y el botón Borrar de Modelos no hacía nada.
      const vals = element.getAttribute("hx-vals");
      const body = vals ? new URLSearchParams(JSON.parse(vals)) : undefined;
      const response = await fetch(url, {
        method,
        body,
        headers: {
          "HX-Request": "true",
          "Accept": "text/html",
          "X-CSRF-Token": csrfToken()
        }
      });
      if (!response.ok) {
        const error = new Error(silent ? httpErrorMessage(response.status) : await actionErrorMessage(response));
        // 404/409 en una acción significan que el panel enseñaba un estado
        // que ya no existe: se repinta para que el operador vea el real.
        if (!silent && method !== "GET" && (response.status === 404 || response.status === 409)) {
          await refreshDashboard();
        }
        throw error;
      }
      const targetSelector = element.getAttribute("hx-target");
      // "closest <selector>" como en htmx: el destino es un antepasado del
      // propio elemento, no algo que buscar en todo el documento.
      const target = !targetSelector
        ? element
        : targetSelector.startsWith("closest ")
          ? element.closest(targetSelector.slice("closest ".length))
          : document.querySelector(targetSelector);
      const swap = element.getAttribute("hx-swap") || "innerHTML";
      if (response.status !== 204 && target) {
        const html = await response.text();
        if (swap === "outerHTML") target.outerHTML = html;
        else target.innerHTML = html;
        bind(document);
      }
      if (method !== "GET") {
        await refreshDashboard();
        toast(element.getAttribute("data-success") || "Panel actualizado");
      }
      setConnBanner(null);
      return true;
    } catch (error) {
      // El autorrefresco falla en silencio hacia el banner persistente; solo
      // las acciones iniciadas por el usuario producen toast.
      if (silent) setConnBanner(connBannerMessage(error));
      else toast(error.message || "No se pudo actualizar el panel");
      return false;
    } finally {
      element.removeAttribute("aria-busy");
    }
  }

  async function submitCompatibilityProbe(form, submitter) {
    const button = submitter || form.querySelector("button[type='submit']");
    const row = form.closest("tr");
    if (button) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    }
    try {
      const response = await fetch(form.getAttribute("action") || window.location.href, {
        method: "POST",
        body: new URLSearchParams(new FormData(form)),
        headers: {
          "Accept": "application/json",
          "X-CSRF-Token": csrfToken()
        }
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) throw new Error(payload.message || httpErrorMessage(response.status));
      const badge = form.querySelector(".compatibility-state");
      if (badge) {
        badge.classList.remove("model-compatible", "model-incompatible", "model-unknown");
        badge.classList.add(payload.compatibility_class || "model-unknown");
        badge.textContent = payload.compatibility_text || "Pendiente de analizar";
      }
      // El error vive en la fila-detalle que sigue al modelo, no dentro de la
      // fila: es la que se oculta entera cuando el sondeo deja de devolverlo.
      const errorRow = row && row.nextElementSibling && row.nextElementSibling.matches("[data-row-detail]")
        ? row.nextElementSibling
        : null;
      const errorNode = errorRow ? errorRow.querySelector(".compatibility-error") : null;
      if (errorRow && errorNode) {
        errorNode.textContent = payload.compatibility_error || "";
        errorRow.hidden = !payload.compatibility_error;
        const details = errorRow.querySelector("details");
        if (details) details.open = false;
      }
      toast(payload.message || "Compatibilidad actualizada");
    } catch (error) {
      toast(error.message || "No se pudo comprobar el modelo");
    } finally {
      if (button) {
        button.disabled = false;
        button.removeAttribute("aria-busy");
      }
    }
  }

  function applyTableFilters(tableSelector) {
    // Filtro combinado de la tabla de modelos: texto libre + chips de
    // capacidad (data-caps de cada fila) + estado (data-compat).
    const table = document.querySelector(tableSelector);
    if (!table) return;
    const search = document.querySelector(`[data-table-filter='${tableSelector}']`);
    const needle = search ? search.value.trim().toLowerCase() : "";
    const activeChips = Array.from(
      document.querySelectorAll(`[data-caps-toggle][data-caps-table='${tableSelector}'].active`)
    ).map((chip) => chip.getAttribute("data-caps-toggle"));
    const requiredCaps = activeChips.filter((value) => !value.startsWith("compat:"));
    const requiredCompat = activeChips
      .filter((value) => value.startsWith("compat:"))
      .map((value) => value.slice("compat:".length));
    table.querySelectorAll("tbody tr:not([data-row-detail])").forEach((row) => {
      const textOk = needle === "" || row.textContent.toLowerCase().includes(needle);
      const rowCaps = (row.getAttribute("data-caps") || "").split(/\s+/).filter(Boolean);
      const capsOk = requiredCaps.every((cap) => rowCaps.includes(cap));
      const compatOk = requiredCompat.length === 0 || requiredCompat.includes(row.getAttribute("data-compat") || "");
      row.hidden = !(textOk && capsOk && compatOk);
      // La fila-detalle no se filtra por su cuenta: sigue a su modelo. Si se
      // evaluara sola, un filtro por nombre dejaria el error colgando bajo
      // otro modelo. Sin error propio se queda oculta pase lo que pase.
      const detail = row.nextElementSibling;
      if (detail && detail.matches("[data-row-detail]")) {
        const errorText = detail.querySelector(".compatibility-error");
        const hasError = !!errorText && errorText.textContent.trim() !== "";
        detail.hidden = row.hidden || !hasError;
      }
    });
  }

  // Ordenación en el navegador de las tablas marcadas con data-sortable. La
  // celda puede dar su clave en data-sort (el valor crudo, sin unidades ni
  // texto como «sin medir»); si no, se ordena por el texto visible. Las claves
  // vacías van siempre al final, en ambos sentidos: «sin dato» no es ni el
  // mayor ni el menor.
  function sortKey(cell) {
    if (!cell) return "";
    const raw = cell.hasAttribute("data-sort") ? cell.getAttribute("data-sort") : cell.textContent;
    return raw.trim();
  }

  function sortTable(table, index, direction) {
    const body = table.tBodies[0];
    if (!body) return;
    const rows = Array.from(body.rows).map((row, position) => ({
      row, position, key: sortKey(row.cells[index])
    }));
    const numeric = rows.every(({key}) => key === "" || Number.isFinite(Number(key)));
    const collator = new Intl.Collator("es", {numeric: true, sensitivity: "base"});
    rows.sort((a, b) => {
      if (a.key === "" || b.key === "") {
        if (a.key === b.key) return a.position - b.position;
        return a.key === "" ? 1 : -1;
      }
      const order = numeric ? Number(a.key) - Number(b.key) : collator.compare(a.key, b.key);
      if (order === 0) return a.position - b.position;
      return direction === "ascending" ? order : -order;
    });
    rows.forEach(({row}) => body.appendChild(row));
  }

  function bindSortableTables(root) {
    root.querySelectorAll("table[data-sortable]").forEach((table) => {
      if (processed.has(table)) return;
      processed.add(table);
      const headers = Array.from(table.querySelectorAll("thead th"));
      headers.forEach((th, index) => {
        const label = th.textContent.trim();
        const button = document.createElement("button");
        button.type = "button";
        button.className = "sort-button";
        button.textContent = label;
        const indicator = document.createElement("span");
        indicator.className = "sort-indicator";
        indicator.setAttribute("aria-hidden", "true");
        button.appendChild(indicator);
        th.textContent = "";
        th.appendChild(button);
        button.addEventListener("click", () => {
          const current = th.getAttribute("aria-sort");
          let direction;
          if (current === "ascending") direction = "descending";
          else if (current === "descending") direction = "ascending";
          else {
            // Primer clic: las medidas de mayor a menor (lo que se busca es el
            // que más casos, éxito o latencia tiene) y el texto de la A a la Z.
            const body = table.tBodies[0];
            const keys = body ? Array.from(body.rows).map((row) => sortKey(row.cells[index])) : [];
            const numeric = keys.some((key) => key !== "")
              && keys.every((key) => key === "" || Number.isFinite(Number(key)));
            direction = numeric ? "descending" : "ascending";
          }
          headers.forEach((other) => other.removeAttribute("aria-sort"));
          th.setAttribute("aria-sort", direction);
          sortTable(table, index, direction);
          const region = document.getElementById("live-region");
          if (region) {
            region.textContent = `Ordenado por ${label}, ${direction === "ascending" ? "ascendente" : "descendente"}`;
          }
        });
      });
    });
  }

  // Formulario del informe de enrutamiento. Sin la casilla de IA es un GET
  // normal (HTML en pestaña nueva, PDF como descarga). Con ella, antes hay que
  // encolar la interpretación y esperar a que un modelo la escriba; cuando está
  // lista el botón pasa a «Abrir informe» y es el usuario quien lo pulsa: abrir
  // una pestaña desde un temporizador lo bloquearía el navegador como popup.
  const REPORT_STATUS_LABELS = {
    queued: "en cola",
    routing: "eligiendo modelo",
    resource_planning: "preparando memoria",
    waiting_for_memory: "esperando memoria libre",
    generating: "el modelo está escribiendo"
  };

  function bindReportForm(root) {
    root.querySelectorAll("form[data-report-form]").forEach((form) => {
      if (processed.has(form)) return;
      processed.add(form);
      const panel = form.closest(".report-panel") || form.parentElement;
      const status = panel.querySelector("[data-report-status]");
      const ai = form.querySelector("[data-report-ai]");
      const format = form.querySelector("[data-report-format]");
      const hidden = form.querySelector("[data-report-interpretation]");
      const submit = form.querySelector("[data-report-submit]");
      let polling = null;
      let busy = false;

      const say = (message, kind) => {
        if (!status) return;
        status.textContent = message;
        status.classList.toggle("error", kind === "error");
        status.classList.toggle("ready", kind === "ready");
      };
      const reset = () => {
        if (polling) window.clearTimeout(polling);
        polling = null;
        busy = false;
        hidden.value = "";
        hidden.disabled = true;
        submit.disabled = false;
        submit.removeAttribute("aria-busy");
        submit.textContent = "Generar informe";
      };
      const syncTarget = () => {
        // El PDF se descarga: en una pestaña nueva dejaría una pestaña vacía.
        form.target = format.value === "pdf" ? "_self" : "_blank";
      };
      format.addEventListener("change", syncTarget);
      syncTarget();
      ai.addEventListener("change", () => { reset(); say(""); });

      const poll = async (taskId, startedAt) => {
        try {
          const response = await fetch(`/dashboard/routing/report/interpretation/${encodeURIComponent(taskId)}`);
          const data = await response.json();
          if (!response.ok) throw new Error(data.error || httpErrorMessage(response.status));
          if (data.done) {
            busy = false;
            submit.disabled = false;
            submit.removeAttribute("aria-busy");
            if (data.ok) {
              hidden.value = taskId;
              hidden.disabled = false;
              submit.textContent = "Abrir informe";
              say("La interpretación está lista. Pulsa «Abrir informe».", "ready");
            } else {
              submit.textContent = "Generar informe";
              say(`El modelo no pudo escribir la interpretación (${data.error}). Puedes generar el informe sin ella desmarcando la casilla.`, "error");
            }
            return;
          }
          const seconds = Math.round((Date.now() - startedAt) / 1000);
          const label = REPORT_STATUS_LABELS[data.status] || data.status;
          let detail = "";
          if (data.status === "queued") {
            // Primera de la cola pero sin arrancar: hay una tarea en marcha y el
            // broker solo ejecuta una a la vez. Las largas (consenso, troceado)
            // pueden tardar varios minutos en dejar sitio.
            detail = data.ahead ? ` (${data.ahead} por delante)` : " (es la siguiente; espera a que termine la tarea en marcha)";
          }
          say(`Interpretación: ${label}${detail}. Llevas ${seconds} s esperando.`);
        } catch (error) {
          say(`No se pudo consultar la interpretación: ${error.message}. Se reintenta.`, "error");
        }
        polling = window.setTimeout(() => poll(taskId, startedAt), 4000);
      };

      form.addEventListener("submit", async (event) => {
        syncTarget();
        if (!ai.checked || !hidden.disabled) return;
        event.preventDefault();
        if (busy) return;
        busy = true;
        submit.disabled = true;
        submit.setAttribute("aria-busy", "true");
        say("Pidiendo la interpretación a un modelo del broker…");
        try {
          const response = await fetch("/dashboard/routing/report/interpretation", {
            method: "POST",
            headers: {"X-CSRF-Token": csrfToken()}
          });
          const data = await response.json().catch(() => ({}));
          if (!response.ok) throw new Error(data.error || httpErrorMessage(response.status));
          poll(data.task_id, Date.now());
        } catch (error) {
          reset();
          say(`No se pudo pedir la interpretación: ${error.message}`, "error");
        }
      });
    });
  }

  function intervalFrom(trigger) {
    const match = /every\s+(\d+)s/.exec(trigger || "");
    return match ? Number(match[1]) * 1000 : null;
  }

  function selectionInside(panel) {
    // Una selección de texto viva dentro del panel (p. ej. copiando un
    // task-id) también pausa el refresco: el swap con outerHTML la destruiría.
    const selection = window.getSelection ? window.getSelection() : null;
    if (!selection || selection.isCollapsed || !selection.anchorNode) return false;
    const node = selection.anchorNode;
    return panel.contains(node.nodeType === Node.ELEMENT_NODE ? node : node.parentNode);
  }

  // Controles cuyo hover sí debe pausar el refresco: el swap con outerHTML
  // destruiría el nodo justo antes del clic y el puntero acabaría sobre otra
  // fila. El resto del panel no pausa.
  const HOVER_GUARD = "a:hover, button:hover, input:hover, select:hover, textarea:hover, summary:hover, label:hover";

  // Selección de la cola para cancelar en bloque. El estado vive FUERA del DOM
  // a propósito: el panel se reemplaza entero cada 5 s, así que guardarlo en
  // las casillas lo perdería en el primer refresco, a media selección.
  const queueSelection = new Set();
  let queueFilter = "";

  function queuePanel() {
    return document.querySelector("#queue-panel");
  }

  function queueRows() {
    const panel = queuePanel();
    return panel ? Array.from(panel.querySelectorAll("tbody tr[data-queue-row]")) : [];
  }

  function syncQueuePanel() {
    const panel = queuePanel();
    if (!panel) return;
    const rows = queueRows();
    // Una tarea que ya no está en la cola (empezó a correr, o acaba de
    // cancelarse) no puede seguir contando como seleccionada: el recuento que
    // se enseña tiene que ser el de lo que aún se puede cancelar.
    const present = new Set(rows.map((row) => row.dataset.queueRow));
    queueSelection.forEach((id) => {
      if (!present.has(id)) queueSelection.delete(id);
    });
    const filterInput = panel.querySelector("[data-queue-filter]");
    if (filterInput && filterInput.value !== queueFilter) filterInput.value = queueFilter;
    const needle = queueFilter.trim().toLowerCase();
    rows.forEach((row) => {
      row.hidden = needle !== "" && !row.textContent.toLowerCase().includes(needle);
    });
    const visible = rows.filter((row) => !row.hidden);
    let selectedVisible = 0;
    rows.forEach((row) => {
      const box = row.querySelector("[data-queue-select]");
      if (!box) return;
      box.checked = queueSelection.has(row.dataset.queueRow);
      if (box.checked && !row.hidden) selectedVisible += 1;
    });
    const total = queueSelection.size;
    const outsideFilter = total - selectedVisible;
    const count = panel.querySelector("[data-queue-count]");
    if (count) {
      // Lo marcado que el filtro esconde se dice en voz alta: si no, el botón
      // cancelaría más tareas de las que se están viendo.
      const plural = total === 1 ? "seleccionada" : "seleccionadas";
      const hidden = outsideFilter > 0 ? ` (${outsideFilter} fuera del filtro)` : "";
      count.textContent = total === 0 ? "Ninguna seleccionada" : `${total} ${plural}${hidden}`;
    }
    const selectAll = panel.querySelector("[data-queue-select-all]");
    if (selectAll) {
      selectAll.checked = visible.length > 0 && selectedVisible === visible.length;
      selectAll.indeterminate = selectedVisible > 0 && selectedVisible < visible.length;
      selectAll.disabled = visible.length === 0;
    }
    const cancelButton = panel.querySelector("[data-queue-cancel]");
    if (cancelButton) cancelButton.disabled = total === 0;
    const clearButton = panel.querySelector("[data-queue-clear]");
    if (clearButton) clearButton.hidden = total === 0;
    const noMatches = panel.querySelector("[data-queue-no-matches]");
    if (noMatches) noMatches.hidden = !(rows.length > 0 && visible.length === 0);
  }

  async function cancelQueueTasks(params, confirmMessage, trigger) {
    if (!(await confirmDialog(confirmMessage))) return;
    if (trigger) {
      trigger.disabled = true;
      trigger.setAttribute("aria-busy", "true");
    }
    try {
      const response = await fetch("/dashboard/actions/tasks/cancel", {
        method: "POST",
        headers: {
          "Accept": "application/json",
          "Content-Type": "application/x-www-form-urlencoded",
          "X-CSRF-Token": csrfToken()
        },
        body: params
      });
      if (!response.ok) throw new Error(httpErrorMessage(response.status));
      const payload = await response.json();
      // La selección se limpia antes de repintar: si no, las filas que
      // sobrevivan volverían marcadas y el refresco seguiría en pausa.
      queueSelection.clear();
      await refreshDashboard();
      toast(payload.message || "Tareas canceladas");
      setConnBanner(null);
    } catch (error) {
      toast(error.message || "No se pudieron cancelar las tareas");
    } finally {
      if (trigger) {
        trigger.removeAttribute("aria-busy");
        trigger.disabled = false;
      }
    }
  }

  function refreshPaused(element) {
    const panel = element.closest("[data-refresh-pauseable]") || element;
    if (!panel.matches("[data-refresh-pauseable]")) return false;
    // Con tareas marcadas el refresco se detiene: reemplazar la tabla a mitad
    // de una selección reordena las filas bajo el cursor y el clic siguiente
    // cae sobre otra tarea. Se reanuda al cancelar o al limpiar la selección.
    if (panel.id === "queue-panel" && queueSelection.size > 0) return true;
    // El hover sobre el panel ENTERO no pausa. Pausarlo así dejaba la tabla de
    // ficheros congelada mientras se convertía un documento: el cursor descansa
    // sobre la tabla precisamente porque estás mirando cómo cambia el estado, y
    // el refresco de 5 s no llegaba a dispararse nunca.
    const active = document.activeElement;
    return Boolean(
      panel.querySelector(HOVER_GUARD) || (active && panel.contains(active)) || selectionInside(panel)
    );
  }

  // Anuncio accesible de cambios de estado. Los paneles se reemplazan enteros
  // cada 3-30 s, así que un `aria-live` puesto sobre ellos se destruiría en cada
  // swap y no llegaría a anunciar nada. La región viva es estable (base.html) y
  // aquí solo se escribe cuando el resumen del panel CAMBIA: anunciar cada
  // refresco convertiría el lector de pantalla en un metrónomo.
  const announcedState = new Map();

  function announceStateChanges() {
    const region = document.getElementById("live-region");
    if (!region) return;
    const messages = [];
    document.querySelectorAll("[data-announce]").forEach((panel) => {
      const key = panel.id || panel.getAttribute("data-announce");
      const value = panel.getAttribute("data-announce");
      if (announcedState.get(key) === value) return;
      // El primer render no se anuncia: el lector ya está leyendo la página.
      if (announcedState.has(key)) messages.push(value);
      announcedState.set(key, value);
    });
    if (messages.length) region.textContent = messages.join(". ");
  }

  // Movimiento continuo de la barra de fase. Dos problemas que el CSS solo no
  // puede resolver: (1) el fragmento de tarea activa se reemplaza entero cada
  // 3 s con outerHTML, así que la animación reiniciaría desde el fotograma 0 y
  // produciría un salto visible cada 3 s — se compensa con un desfase negativo
  // calculado sobre un reloj continuo; (2) un bucle infinito no debe seguir
  // corriendo cuando nadie lo ve, así que se pausa fuera del viewport.
  const MOTION_EPOCH = performance.now();
  const PHASE_CYCLE_MS = 5200; // 2.6s de ida + 2.6s de vuelta (alternate)
  let phaseObserver = null;

  function syncPhaseBand(band) {
    const offset = (performance.now() - MOTION_EPOCH) % PHASE_CYCLE_MS;
    band.style.animationDelay = `-${Math.round(offset)}ms`;
  }

  function bindPhaseTracks() {
    // Los nodos observados se destruyen en cada swap; desconectar antes de
    // volver a observar evita retener nodos muertos.
    if (phaseObserver) phaseObserver.disconnect();
    const bands = document.querySelectorAll(".phase-track > span");
    if (!bands.length) return;
    if (!phaseObserver && "IntersectionObserver" in window) {
      phaseObserver = new IntersectionObserver((entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            syncPhaseBand(entry.target);
            entry.target.style.animationPlayState = "running";
          } else {
            entry.target.style.animationPlayState = "paused";
          }
        });
      });
    }
    bands.forEach((band) => {
      syncPhaseBand(band);
      if (phaseObserver) phaseObserver.observe(band);
    });
  }

  function bind(root) {
    // Recarga completa del navegador (sin JS en el envío): el aviso viene del
    // servidor arriba del panel. Se traslada a la barra inferior para que el
    // sitio donde se leen los errores sea siempre el mismo.
    const rendered = document.querySelector("#config-panel .alert.danger.config-alert");
    if (rendered) {
      const messages = Array.from(rendered.querySelectorAll("li"))
        .map((item) => item.textContent.trim())
        .filter(Boolean);
      const heading = alertTitle(rendered);
      rendered.remove();
      showConfigErrors(messages.length ? messages : [heading + "."], heading);
    }
    root.querySelectorAll("form").forEach((form) => {
      if (processedScroll.has(form)) return;
      processedScroll.add(form);
      form.addEventListener("submit", () => {
        if (form.classList.contains("compatibility-probe-form")) return;
        rememberScroll();
      }, {capture: true});
    });
    root.querySelectorAll("[hx-get], [hx-post], [hx-delete]").forEach((element) => {
      if (processed.has(element)) return;
      processed.add(element);
      const get = element.getAttribute("hx-get");
      const post = element.getAttribute("hx-post");
      const remove = element.getAttribute("hx-delete");
      const method = post ? "POST" : remove ? "DELETE" : "GET";
      const url = post || remove || get;
      const trigger = element.getAttribute("hx-trigger") || "click";
      const interval = intervalFrom(trigger);
      if (interval) {
        // Backoff exponencial tras fallos consecutivos (cap: 60s) para no
        // martillear un broker caído; un swap correcto reemplaza el nodo y
        // el fragmento nuevo arranca con su intervalo base.
        let failures = 0;
        const delay = () => Math.max(interval, Math.min(interval * (2 ** failures), 60000));
        const schedule = () => window.setTimeout(async () => {
          if (!document.contains(element)) return;
          if (document.hidden || refreshPaused(element)) {
            schedule();
            return;
          }
          const ok = await requestAndSwap(element, method, url, {silent: true});
          failures = ok ? 0 : failures + 1;
          schedule();
        }, delay());
        schedule();
      }
      if (!interval || trigger.includes("click")) {
        element.addEventListener("click", (event) => {
          if (element.tagName === "A" && method === "GET") return;
          event.preventDefault();
          requestAndSwap(element, method, url);
        });
      }
    });
    root.querySelectorAll("[data-queue-filter]").forEach((input) => {
      if (processed.has(input)) return;
      processed.add(input);
      input.addEventListener("input", () => {
        queueFilter = input.value;
        syncQueuePanel();
      });
    });
    root.querySelectorAll("[data-queue-select]").forEach((box) => {
      if (processed.has(box)) return;
      processed.add(box);
      box.addEventListener("change", () => {
        if (box.checked) queueSelection.add(box.value);
        else queueSelection.delete(box.value);
        syncQueuePanel();
      });
    });
    root.querySelectorAll("[data-queue-select-all]").forEach((box) => {
      if (processed.has(box)) return;
      processed.add(box);
      box.addEventListener("change", () => {
        // Solo alcanza a las filas visibles: marcar "todas" con un filtro
        // puesto y llevarse por delante lo que no se ve sería una trampa.
        queueRows().filter((row) => !row.hidden).forEach((row) => {
          if (box.checked) queueSelection.add(row.dataset.queueRow);
          else queueSelection.delete(row.dataset.queueRow);
        });
        syncQueuePanel();
      });
    });
    root.querySelectorAll("[data-queue-clear]").forEach((button) => {
      if (processed.has(button)) return;
      processed.add(button);
      button.addEventListener("click", () => {
        queueSelection.clear();
        syncQueuePanel();
      });
    });
    root.querySelectorAll("[data-queue-cancel]").forEach((button) => {
      if (processed.has(button)) return;
      processed.add(button);
      button.addEventListener("click", () => {
        const total = queueSelection.size;
        if (total === 0) return;
        const params = new URLSearchParams();
        queueSelection.forEach((id) => params.append("task_ids", id));
        const noun = total === 1 ? "1 tarea seleccionada" : `${total} tareas seleccionadas`;
        cancelQueueTasks(params, `¿Cancelar ${noun}?`, button);
      });
    });
    root.querySelectorAll("[data-queue-cancel-all]").forEach((button) => {
      if (processed.has(button)) return;
      processed.add(button);
      button.addEventListener("click", () => {
        const toolbar = button.closest("[data-queue-toolbar]");
        const total = toolbar ? Number(toolbar.dataset.queueTotal || 0) : 0;
        // El alcance lo resuelve el servidor: el número solo sirve para que la
        // confirmación diga cuántas se va a llevar por delante.
        cancelQueueTasks(
          new URLSearchParams({scope: "pending"}),
          `¿Cancelar TODAS las tareas pendientes de la cola${total ? ` (${total})` : ""}?`,
          button
        );
      });
    });
    root.querySelectorAll("[data-refresh-target]").forEach((button) => {
      if (processed.has(button)) return;
      processed.add(button);
      button.addEventListener("click", () => refresh(button.dataset.refreshTarget));
    });
    root.querySelectorAll("[data-table-filter]").forEach((input) => {
      if (processed.has(input)) return;
      processed.add(input);
      input.addEventListener("input", () => applyTableFilters(input.dataset.tableFilter));
    });
    root.querySelectorAll("[data-caps-toggle]").forEach((chip) => {
      if (processed.has(chip)) return;
      processed.add(chip);
      chip.setAttribute("aria-pressed", "false");
      chip.addEventListener("click", () => {
        chip.classList.toggle("active");
        chip.setAttribute("aria-pressed", chip.classList.contains("active") ? "true" : "false");
        applyTableFilters(chip.getAttribute("data-caps-table"));
      });
    });
    root.querySelectorAll("form.compatibility-probe-form").forEach((form) => {
      if (processed.has(form)) return;
      processed.add(form);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        await submitCompatibilityProbe(form, event.submitter);
      });
    });
    root.querySelectorAll("[data-provider-picker]").forEach((picker) => {
      if (processed.has(picker)) return;
      processed.add(picker);
      const apply = () => {
        const section = picker.closest(".config-subsection");
        if (!section) return;
        section.querySelectorAll("[data-provider-card]").forEach((card) => {
          card.hidden = card.getAttribute("data-provider-card") !== picker.value;
        });
        try {
          window.sessionStorage.setItem("ai-broker-provider-picker", picker.value);
        } catch (_) {
          // Sin sessionStorage el combo funciona igual, solo no recuerda la selección.
        }
      };
      try {
        const saved = window.sessionStorage.getItem("ai-broker-provider-picker");
        if (saved && picker.querySelector(`option[value='${saved}']`)) picker.value = saved;
      } catch (_) {
        // Selección por defecto: el primer proveedor.
      }
      apply();
      picker.addEventListener("change", apply);
    });
    root.querySelectorAll("form.config-form").forEach((form) => {
      if (processed.has(form)) return;
      processed.add(form);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const deleteTarget = event.submitter ? event.submitter.getAttribute("data-provider-delete") : null;
        if (deleteTarget !== null) {
          const confirmed = await confirmDialog(
            `¿Eliminar el proveedor ${deleteTarget}? Se borrará su configuración y su lista de modelos al guardar.`
          );
          if (!confirmed) return;
          await submitHtmlForm(form, event.submitter, "#config-panel", `Proveedor ${deleteTarget} eliminado`);
          return;
        }
        if (submitterProviderId(event.submitter)) await submitProbeForm(form, event.submitter);
        else await submitHtmlForm(form, event.submitter, "#config-panel", "Configuración actualizada");
      });
    });
    root.querySelectorAll("form.tester-grid").forEach((form) => {
      if (processed.has(form)) return;
      processed.add(form);
      restoreTesterForm(form);
      syncModelComboLabels(form);
      bindModelCombos(form);
      updateTesterVisibility(form);
      updateTesterFeatureWarnings(form);
      ["strategy", "output_format"].forEach((name) => {
        const control = form.querySelector(`select[name='${name}']`);
        if (control) control.addEventListener("change", () => {
          updateTesterVisibility(form);
          updateTesterFeatureWarnings(form);
        });
      });
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        saveTesterForm(form);
        const before = document.querySelector("main.content");
        await submitHtmlForm(form, event.submitter, "main.content", null);
        // Si el fragmento no se sustituyó (error de red, CSRF...), el toast de
        // error de submitHtmlForm ya explica lo ocurrido: no se pisa.
        if (document.querySelector("main.content") !== before) announceTesterOutcome();
      });
    });
    bindSortableTables(root);
    bindReportForm(root);
    bindPhaseTracks();
    // Va al final: reconstruye sobre el panel recién pintado el filtro escrito
    // y las casillas marcadas, que el servidor no conoce.
    syncQueuePanel();
    announceStateChanges();
  }

  function testerModelFieldNames() {
    return [
      "single_model", "agent_model",
      "proposer_model_1", "proposer_model_2", "proposer_model_3", "proposer_model_4", "proposer_model_5",
      "arbiter_model"
    ];
  }

  function testerModelCatalog() {
    // Catálogo del datalist compartido: label visible <-> referencia JSON.
    const byLabel = new Map();
    const byValue = new Map();
    document.querySelectorAll("#tester-models option").forEach((option) => {
      const entry = {label: option.value, value: option.dataset.value || "", jsonMode: option.dataset.jsonMode || ""};
      byLabel.set(entry.label, entry);
      byValue.set(entry.value, entry);
    });
    return {byLabel, byValue};
  }

  function bindModelCombos(form) {
    const catalog = testerModelCatalog();
    form.querySelectorAll(".model-combo").forEach((combo) => {
      const input = combo.querySelector("[data-model-combo]");
      const hidden = combo.querySelector("[data-model-combo-value]");
      const hint = combo.querySelector("[data-model-combo-hint]");
      if (!input || !hidden || processed.has(input)) return;
      processed.add(input);
      const sync = () => {
        const entry = catalog.byLabel.get(input.value.trim());
        hidden.value = entry ? entry.value : "";
        const invalid = input.value.trim() !== "" && !entry;
        input.classList.toggle("model-combo-invalid", invalid);
        if (hint) hint.hidden = !invalid;
        updateTesterFeatureWarnings(form);
      };
      input.addEventListener("input", sync);
      input.addEventListener("change", sync);
    });
  }

  function syncModelComboLabels(form) {
    // Tras restaurar el formulario (los hidden llevan el JSON), repinta los
    // labels visibles; si el modelo ya no está en el catálogo, se descarta.
    const catalog = testerModelCatalog();
    form.querySelectorAll(".model-combo").forEach((combo) => {
      const input = combo.querySelector("[data-model-combo]");
      const hidden = combo.querySelector("[data-model-combo-value]");
      if (!input || !hidden || !hidden.value) return;
      const entry = catalog.byValue.get(hidden.value);
      if (entry) input.value = entry.label;
      else {
        hidden.value = "";
        input.value = "";
      }
    });
  }

  function updateTesterFeatureWarnings(form) {
    // Aviso en vivo: salida JSON pedida con modelos cuyo sondeo verificó que
    // no soportan JSON estructurado (data-json-mode="no" en el datalist).
    const box = form.querySelector("[data-feature-warnings]");
    if (!box) return;
    const format = form.querySelector("select[name='output_format']");
    const strategy = form.querySelector("select[name='strategy']");
    const mixture = Boolean(strategy) && strategy.value === "mixture_of_agents";
    const flagged = new Set();
    if (format && format.value === "json") {
      const catalog = testerModelCatalog();
      testerModelFieldNames()
        .filter((name) => (name === "single_model") !== mixture)
        .forEach((name) => {
          const hidden = form.querySelector(`input[name='${name}']`);
          const entry = hidden && hidden.value ? catalog.byValue.get(hidden.value) : null;
          if (entry && entry.jsonMode === "no") flagged.add(entry.label);
        });
    }
    box.hidden = flagged.size === 0;
    box.textContent = "";
    if (flagged.size === 0) return;
    const title = document.createElement("strong");
    title.textContent = "Sondeo de JSON estructurado";
    box.appendChild(title);
    const list = document.createElement("ul");
    flagged.forEach((label) => {
      const item = document.createElement("li");
      item.textContent = `${label} no superó el sondeo: la salida JSON puede llegar como texto plano o fallar.`;
      list.appendChild(item);
    });
    box.appendChild(list);
  }

  function updateTesterVisibility(form) {
    const strategy = form.querySelector("select[name='strategy']");
    const format = form.querySelector("select[name='output_format']");
    form.querySelectorAll("[data-show-strategy]").forEach((node) => {
      // Admite varias estrategias separadas por espacios ("single auto").
      const shownFor = node.getAttribute("data-show-strategy").split(/\s+/);
      node.hidden = Boolean(strategy) && !shownFor.includes(strategy.value);
    });
    form.querySelectorAll("[data-show-format]").forEach((node) => {
      node.hidden = Boolean(format) && node.getAttribute("data-show-format") !== format.value;
    });
  }

  function testerFields(form) {
    return Array.from(form.elements).filter(
      (element) => element.name && element.name !== "csrf_token" && element.name !== "action"
    );
  }

  function saveTesterForm(form) {
    try {
      const data = {};
      testerFields(form).forEach((element) => {
        data[element.name] = element.type === "checkbox" ? element.checked : element.value;
      });
      window.localStorage.setItem(testerStorageKey, JSON.stringify(data));
    } catch (_) {
      // Sin localStorage el probador funciona igual, solo no recuerda valores.
    }
  }

  function restoreTesterForm(form) {
    // Solo en carga limpia: si el servidor re-rendió el formulario tras un
    // submit (hay alertas o preview), su estado manda y no se pisa.
    if (document.querySelector("main.content .alert") || form.querySelector(".code-preview")) return;
    const prompt = form.querySelector("textarea[name='prompt']");
    if (!prompt || prompt.value.trim() !== "") return;
    try {
      const raw = window.localStorage.getItem(testerStorageKey);
      if (!raw) return;
      const data = JSON.parse(raw);
      let restored = false;
      testerFields(form).forEach((element) => {
        if (!(element.name in data)) return;
        if (element.type === "checkbox") element.checked = Boolean(data[element.name]);
        else element.value = data[element.name];
        restored = true;
      });
      if (restored) toast("Restaurada la última configuración del probador");
    } catch (_) {
      // Estado guardado corrupto: se ignora y quedan los valores por defecto.
    }
  }

  async function refresh(selector) {
    const target = document.querySelector(selector);
    // El propio elemento manda: un mismo fragmento puede pintarse en dos
    // variantes (la sección "en espera del cliente" es compacta en Resumen).
    const url = (target && target.getAttribute("hx-get")) || refreshMap[selector];
    if (!url || !target) return;
    try {
      const response = await fetch(url, {headers: {"HX-Request": "true"}});
      if (!response.ok) throw new Error(httpErrorMessage(response.status));
      // Respeta el hx-swap del panel, como el autorrefresco. `#summary-panel`
      // es innerHTML (su fragmento no trae el envoltorio): sustituirlo entero
      // perdía el id y el autorrefresco, y las métricas se congelaban hasta
      // recargar tras cualquier acción hecha desde el Resumen.
      const html = await response.text();
      if ((target.getAttribute("hx-swap") || "outerHTML") === "innerHTML") target.innerHTML = html;
      else target.outerHTML = html;
      bind(document);
    } catch (error) {
      toast(error.message || "No se pudo actualizar");
    }
  }

  async function refreshDashboard() {
    await Promise.all(Object.keys(refreshMap).map(refresh));
  }

  document.addEventListener("DOMContentLoaded", () => {
    restoreScroll();
    bind(document);
    document.querySelectorAll("[data-refresh-dashboard]").forEach((button) => {
      button.addEventListener("click", refreshDashboard);
    });
  });
})();
