// Lo que pasa al pulsar en el dashboard. Qué hay en la página está en
// templates/dashboard.html y cómo se ve, en dashboard.css.

// En qué modo se está mirando esta página, pintado por el servidor.
// Viaja con cada decisión para que quede registrado si la etiqueta se
// puso viendo la propuesta del modelo o no. Sin este dato, un montón de
// etiquetas mezcladas es indistinguible de un montón de etiquetas buenas.
const BLIND = document.body.dataset.ciego === "1";

// El dashboard NO tiene endpoints propios de escritura: habla con la misma API
// JSON que usaría cualquier otro cliente. Si esta página desapareciera, las
// reglas seguirían intactas en el servidor.

// Pide el cuerpo del correo a Gmail y lo enseña debajo del extracto.
//
// Se guarda en el propio nodo (`dataset.cargado`) para no volver a pedirlo:
// plegar y desplegar es gratis a partir de la segunda vez.
//
// SEGURIDAD: el texto se mete con `textContent`. Con `innerHTML`, cualquiera
// que te mande un correo con una etiqueta de imagen y un manejador onerror
// ejecutaria codigo en esta pagina. Es el mismo motivo por el que la plantilla
// nunca usa `|safe`, pero aqui no hay Jinja2 que lo haga por nosotros.
async function toggleFullEmail(button) {
  const card = button.closest(".propuesta");
  const box = card.querySelector(".cuerpo");

  if (box.dataset.cargado) {
    box.hidden = !box.hidden;
    button.textContent = box.hidden ? "Leer entero" : "Ver menos";
    return;
  }

  button.disabled = true;
  button.textContent = "Cargando…";
  try {
    const r = await fetch(`/emails/${card.dataset.emailId}/body`);
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || r.status);

    box.textContent = body.text || "(este correo no tiene cuerpo)";
    box.dataset.cargado = "1";
    box.hidden = false;
    button.textContent = "Ver menos";
  } catch (error) {
    // Un token caducado sale como 503 con el comando exacto. Enseñarlo aquí
    // evita el "no funciona" sin causa: el aviso dice qué hay que hacer.
    box.textContent = `No se pudo traer el correo: ${error.message}`;
    box.hidden = false;
    button.textContent = "Reintentar";
  } finally {
    button.disabled = false;
  }
}

document.addEventListener("click", (event) => {
  if (event.target.id === "ejecutar") return applyInGmail(event.target);
  if (event.target.id === "sincronizar") return syncTrash(event.target);
  if (event.target.id === "siguientes") return nextPage();
  if (event.target.id === "ver-nuevos") return nextPage();
  if (event.target.id === "cargar") return loadEmails(event.target);

  const restoreButton = event.target.closest("[data-recuperar]");
  if (restoreButton) return restoreEmail(restoreButton);

  const readMoreButton = event.target.closest("[data-vermas]");
  if (readMoreButton) return toggleFullEmail(readMoreButton);

  const button = event.target.closest(".chip, .descartar, .papelera");
  if (!button) return;

  const card = button.closest(".propuesta");
  if (card.dataset.ocupada) return;   // evita el doble clic nervioso

  // La papelera no decide la categoría ni quita la tarjeta de la lista: son
  // dos preguntas y las dos siguen abiertas.
  if (button.dataset.papelera) return toggleTrash(card, button);

  // En "ya revisadas" todo clic es una rectificación: la propuesta ya se
  // decidió, así que approve/modify devolverían 409 a propósito.
  if (card.dataset.rectificar) {
    return rectify(card, button.dataset.rechazar ? null : button.dataset.categoria);
  }

  if (button.dataset.rechazar) return decide(card, "reject");
  // Pulsar la categoría que ya proponía el modelo es aceptarla; pulsar otra
  // es corregirle. Un solo gesto para las dos cosas.
  if (button.dataset.propuesta) return decide(card, "approve");
  return decide(card, "modify", button.dataset.categoria);
});

async function toggleTrash(card, button) {
  const emailId = card.dataset.emailId;

  // EL BOTÓN ES UN INTERRUPTOR, no un gesto de ida.
  //
  // Antes, pedir la papelera no tenía deshacer aquí: había que irse a la
  // pestaña de papelera y recuperar el correo, que además es una acción más
  // cara (dos peticiones a Gmail en vez de ninguna). Un gesto destructivo sin
  // deshacer a mano invita a no usarlo, y entonces la bandeja no se vacía.
  //
  // Cancelar es barato porque LA PAPELERA AÚN NO HA PASADO: es una fila
  // pendiente esperando a «Aplicar en Gmail». Se borra y Gmail ni se entera.
  const cancelling = button.classList.contains("pedida");
  const path = cancelling ? `/emails/${emailId}/trash/cancel` : `/emails/${emailId}/trash`;

  try {
    const response = await fetch(path, { method: "POST" });
    if (!response.ok) {
      const complaint = cancelling ? "No se pudo cancelar" : "No se pudo pedir";
      return showNotice(card, `${complaint} (${response.status}).`);
    }

    button.classList.toggle("pedida", !cancelling);
    button.textContent = cancelling ? "Tirar" : "Deshacer";

    // Igual que al categorizar: la tarjeta se queda, con los chips a mano.
    // "Lo tiro" no responde a "qué es esto", y son dos preguntas (ADR 002).
    card.classList.toggle("tirada", !cancelling);
    if (cancelling) {
      delete card.dataset.tirada;
    } else {
      card.dataset.tirada = "1";
    }
    checkPageDone();
    refreshCounters();
  } catch (error) {
    showNotice(card, "No hay conexión con el servidor.");
  }
}

// ---------------------------------------------------------------------------
// Cargar correos nuevos de Gmail
// ---------------------------------------------------------------------------

async function loadEmails(button) {
  button.disabled = true;
  button.textContent = "Cargando…";
  const area = document.getElementById("zona-carga");
  area.textContent = "Trayendo correos de Gmail. Puede tardar un poco.";
  area.hidden = false;

  try {
    const response = await fetch("/emails/load", { method: "POST" });
    const body = await response.json().catch(() => ({}));

    if (!response.ok) {
      // El 503 del token caducado llega aquí. Se enseña tal cual porque el
      // servidor manda el comando exacto que hay que ejecutar, y esconderlo
      // detrás de un "algo ha fallado" obligaría a ir a mirar los logs.
      area.textContent = body.detail || "No se han podido cargar.";
    } else if (body.created === 0) {
      area.textContent = "No hay correos nuevos.";
    } else {
      area.textContent = `Correos nuevos: ${body.created}.`;
      // Verlos es un botón y no una recarga automática: la página se llevaría
      // por delante tarjetas que quizá estabas corrigiendo.
      button.id = "ver-nuevos";
      button.textContent = "Ver los nuevos";
      button.disabled = false;
      return;
    }
  } catch (error) {
    area.textContent = "No hay conexión con el servidor.";
  }
  button.disabled = false;
  button.textContent = "Cargar correos";
}

// Pasa al siguiente lote y DEJA LA PÁGINA ARRIBA.
//
// Recargar a secas no bastaba: el navegador restaura la posición del scroll al
// recargar, así que el lote nuevo aparecía con la vista clavada al final y
// había que subir a mano cada vez. Y no vale con un scrollTo(0,0) antes de
// recargar, porque la restauración ocurre DESPUÉS de cargar y lo pisa.
//
// `scrollRestoration = "manual"` le dice al navegador que no restaure nada en
// esta entrada del historial. Aquí siempre es lo correcto: tras recargar, la
// lista es otra —los ya decididos salen de la consulta de pendientes—, así que
// conservar el scroll de la lista anterior no significa nada.
function nextPage() {
  if ("scrollRestoration" in history) history.scrollRestoration = "manual";
  window.scrollTo(0, 0);
  location.reload();
}

// Enseña el botón de "siguientes" cuando ya no queda nada sin resolver.
//
// Una tarjeta está resuelta si se ha categorizado O si se ha pedido tirarla.
// Y esto NO recarga solo a propósito: la versión que recargaba sola se llevaba
// de delante tarjetas que aún se podían corregir, que es peor que un clic de
// más.
function checkPageDone() {
  const button = document.getElementById("siguientes");
  if (!button) return;
  const unresolved = document.querySelector(
    ".propuesta:not([data-tirada]):not([data-decidida])"
  );
  button.hidden = unresolved !== null;
}

async function restoreEmail(button) {
  button.disabled = true;
  try {
    const response = await fetch(`/emails/${button.dataset.emailId}/restore`,
                                  { method: "POST" });
    if (!response.ok) throw new Error(response.status);
    // No desaparece de la lista: sigue en la papelera hasta que se aplique.
    button.classList.add("pedida");
    button.textContent = "Se recuperará al aplicar";
    refreshCounters();
  } catch (error) {
    button.disabled = false;
    button.textContent = "No se pudo. Reintentar";
  }
}

async function syncTrash(button) {
  button.disabled = true;
  button.textContent = "Preguntando a Gmail…";
  try {
    const r = await (await fetch("/actions/sync-trash", { method: "POST" })).json();
    button.textContent = `${r.marked} nuevos, ${r.restored} rescatados`;
    setTimeout(() => location.reload(), 1100);
  } catch (error) {
    button.disabled = false;
    button.textContent = "No se pudo. Reintentar";
  }
}

async function applyInGmail(button) {
  button.disabled = true;
  button.dataset.aplicando = "1";   // refreshCounters no lo toca mientras
  let done = 0, failures = 0;

  // Se ejecuta por tandas EN BUCLE, no de una vez. Cada acción es una llamada
  // de red a Gmail: mandar doscientas en una sola petición la haría tardar
  // minutos y morir por timeout. Como cada acción se guarda al terminar,
  // trocear deja el estado consistente aunque se corte a la mitad.
  // Espera creciente cuando Gmail pide calma. Empieza en 2 s y dobla: si el
  // límite de ritmo sigue puesto, insistir cada segundo solo lo alarga.
  let delay = 2000;

  try {
    while (true) {
      const response = await fetch("/actions/execute", { method: "POST" });

      // 503 = el token de Gmail caducó. No es un fallo pasajero: hasta que no
      // reautentiques desde una terminal no hay nada que hacer, así que se
      // para y se dice qué hacer en vez de reintentar en bucle.
      if (response.status === 503) {
        const { detail } = await response.json();
        button.textContent = detail || "Reautentica: python scripts/connect_gmail.py";
        return;
      }

      const r = await response.json();
      done += r.executed;
      failures += r.failed;
      button.textContent = `Aplicando… ${done}`;

      if (r.throttled) {
        button.textContent = `${done} aplicadas · Gmail pide esperar…`;
        await new Promise((resolve) => setTimeout(resolve, delay));
        delay = Math.min(delay * 2, 30000);
        continue;
      }

      delay = 2000;   // una tanda limpia reinicia la espera
      if (r.pending === 0 || (r.executed === 0 && r.failed === 0)) break;
    }
    button.textContent = `${done} aplicadas` + (failures ? `, ${failures} fallaron` : "");
    setTimeout(() => location.reload(), 1200);
  } catch (error) {
    button.disabled = false;
    delete button.dataset.aplicando;
    button.textContent = `Se cortó en ${done}. Reintentar`;
  }
}

async function rectify(card, category) {
  card.dataset.ocupada = "1";

  try {
    const response = await fetch(`/proposals/${card.dataset.id}/rectify`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: category }),
    });

    if (response.ok) {
      // La tarjeta NO se quita: aquí no estás vaciando una bandeja, estás
      // repasando. Se actualiza en el sitio para no perder dónde ibas.
      showChoice(card, await response.json());
      refreshCounters();
      // En pendientes, corregir también te devuelve a lo que queda por hacer.
      if (card.dataset.decidida) openNext(card);
    } else {
      showNotice(card, `No se pudo guardar (error ${response.status}).`);
    }
  } catch (error) {
    showNotice(card, "No hay conexión con el servidor. ¿Sigue vivo uvicorn?");
  }

  delete card.dataset.ocupada;
}

function showChoice(card, proposal) {
  card.querySelectorAll(".chip").forEach((chip) => {
    const chosen = chip.dataset.categoria === proposal.final_category;
    chip.classList.toggle("propuesta-actual", chosen);
    chip.setAttribute("aria-pressed", chosen);
  });

  // La fila plegada enseña la decisión donde antes estaba la fecha.
  const label = card.querySelector(".etiqueta");
  label.textContent = categoryName(card, proposal.final_category) || "Descartado";
  label.classList.add("puesta");

  const verdict = card.querySelector(".veredicto");
  if (verdict) {
    const modelChoice = categoryName(card, proposal.category)?.toLowerCase();
    const yourChoice = categoryName(card, proposal.final_category)?.toLowerCase();
    verdict.textContent = !modelChoice
      ? "Decidido por ti: el modelo no opinó."
      : !yourChoice
      ? `Descartada. El modelo proponía ${modelChoice}.`
      : modelChoice === yourChoice
      ? `Le diste la razón: ${yourChoice}.`
      : `El modelo dijo ${modelChoice}, tú elegiste ${yourChoice}.`;
    verdict.classList.toggle("corregida", Boolean(yourChoice) && modelChoice !== yourChoice);
  }

  let ok = card.querySelector(".guardado");
  if (!ok) {
    ok = document.createElement("p");
    ok.className = "guardado";
    card.querySelector(".cuerpo-tarjeta").append(ok);
  }
  ok.textContent = "Cambio guardado.";
}

// El nombre visible de una categoría ("tramites" se enseña como "Trámites").
// Se lee del propio botón, que ya lo pintó el servidor: así la lista de
// nombres vive en un solo sitio, en Python.
function categoryName(card, category) {
  if (!category) return null;
  return card.querySelector(`[data-categoria="${category}"]`).textContent.trim();
}

// Despliega el siguiente correo sin resolver. El navegador pliega solo el
// anterior: todos los <details> comparten `name`, y con el mismo nombre solo
// puede haber uno abierto.
//
// Primero busca hacia abajo y, si no queda ninguno, vuelve al principio por
// los que te hubieras saltado.
function openNext(card) {
  const cards = [...document.querySelectorAll(".propuesta")];
  const position = cards.indexOf(card);
  const inOrder = [...cards.slice(position + 1), ...cards.slice(0, position)];
  const next = inOrder.find((t) => !t.dataset.decidida && !t.dataset.tirada);

  const details = card.querySelector("details");
  if (!next) {
    details.open = false;
    return;
  }
  next.querySelector("details").open = true;
  details.open = false;   // por si el navegador no entiende `name`
  // El foco va detrás, para quien se mueve por la página con el teclado.
  next.querySelector("summary").focus({ preventScroll: true });
  next.scrollIntoView({ block: "nearest" });
}

// Pone al día "Quedan N correos" y la barra de abajo tras cada decisión.
//
// No se suma ni se resta aquí: las reglas de qué acción genera cada gesto
// viven en Python, y repetirlas en el navegador acabaría en dos números
// distintos. Se vuelve a pedir la página y se copian esos dos textos.
async function refreshCounters() {
  const button = document.getElementById("ejecutar");
  if (button.dataset.aplicando) return;
  try {
    const html = await (await fetch(location.href)).text();
    const freshPage = new DOMParser().parseFromString(html, "text/html");
    for (const id of ["titulo", "espera"]) {
      document.getElementById(id).replaceChildren(
        ...freshPage.getElementById(id).childNodes);
    }
    if (!button.dataset.aplicando) {
      button.disabled = freshPage.getElementById("ejecutar").disabled;
    }
  } catch (error) { /* sin conexión: ya avisa la acción que lo ha pedido */ }
}

async function decide(card, action, category) {
  card.dataset.ocupada = "1";

  try {
    const response = await fetch(`/proposals/${card.dataset.id}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // `ciego` lo pinta el servidor al renderizar, así que es el modo real
      // en el que se está mirando esta página. Va en las DOS acciones: aprobar
      // también es una etiqueta, y también hay que saber si estaba anclada.
      body: JSON.stringify({
        category: category ?? null,
        decidido_a_ciegas: BLIND,
      }),
    });

    if (response.ok) {
      // LA TARJETA NO SE QUITA.
      //
      // Antes sí, y se llevaba dentro el botón de papelera: categorizar hacía
      // imposible tirar el mismo correo, aunque la API acepte las dos cosas en
      // cualquier orden. También dejaba sin arreglo un clic equivocado.
      //
      // Ahora se marca y se queda. A partir de aquí la propuesta ya está
      // decidida, así que los siguientes clics en un chip son rectificaciones:
      // approve y modify devolverían 409 a propósito.
      showChoice(card, await response.json());
      card.classList.add("decidida");
      card.dataset.decidida = "1";
      card.dataset.rectificar = "1";
      delete card.dataset.ocupada;
      checkPageDone();
      refreshCounters();
      return openNext(card);
    }

    // 409 = alguien decidió esta misma propuesta en otra pestaña. El servidor
    // se niega a sobrescribir en silencio, así que aquí solo hay que contarlo.
    showNotice(card, response.status === 409
      ? "Ya la habías decidido en otra pestaña. Recarga para verla actualizada."
      : `No se pudo guardar (error ${response.status}).`);
  } catch (error) {
    showNotice(card, "No hay conexión con el servidor. ¿Sigue vivo uvicorn?");
  }

  delete card.dataset.ocupada;
}

function showNotice(card, message) {
  let notice = card.querySelector(".aviso");
  if (!notice) {
    notice = document.createElement("p");
    notice.className = "aviso";
    card.querySelector(".cuerpo-tarjeta").append(notice);
  }
  card.querySelector("details").open = true;   // plegada no se leería
  notice.textContent = message;   // textContent, no innerHTML: ver nota de arriba
}
