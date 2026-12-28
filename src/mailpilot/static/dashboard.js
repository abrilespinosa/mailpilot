// Lo que pasa al pulsar en el dashboard. Qué hay en la página está en
// templates/dashboard.html y cómo se ve, en dashboard.css.

// En qué modo se está mirando esta página, pintado por el servidor.
// Viaja con cada decisión para que quede registrado si la etiqueta se
// puso viendo la propuesta del modelo o no. Sin este dato, un montón de
// etiquetas mezcladas es indistinguible de un montón de etiquetas buenas.
const CIEGO = document.body.dataset.ciego === "1";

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
// (Sin escribir la etiqueta literal: hay un test que exige que no haya
// ninguna imagen en el HTML cuando no hay logo, y la caza por texto.)
async function verCorreoEntero(boton) {
  const tarjeta = boton.closest(".propuesta");
  const caja = tarjeta.querySelector(".cuerpo");

  if (caja.dataset.cargado) {
    caja.hidden = !caja.hidden;
    boton.textContent = caja.hidden ? "Leer entero" : "Ver menos";
    return;
  }

  boton.disabled = true;
  boton.textContent = "Cargando…";
  try {
    const r = await fetch(`/emails/${tarjeta.dataset.emailId}/body`);
    const cuerpo = await r.json();
    if (!r.ok) throw new Error(cuerpo.detail || r.status);

    caja.textContent = cuerpo.texto || "(este correo no tiene cuerpo)";
    caja.dataset.cargado = "1";
    caja.hidden = false;
    boton.textContent = "Ver menos";
  } catch (error) {
    // Un token caducado sale como 503 con el comando exacto. Enseñarlo aquí
    // evita el "no funciona" sin causa: el aviso dice qué hay que hacer.
    caja.textContent = `No se pudo traer el correo: ${error.message}`;
    caja.hidden = false;
    boton.textContent = "Reintentar";
  } finally {
    boton.disabled = false;
  }
}

document.addEventListener("click", (evento) => {
  if (evento.target.id === "ejecutar") return aplicarEnGmail(evento.target);
  if (evento.target.id === "recuperar") return recuperarAtrasadas(evento.target);
  if (evento.target.id === "sincronizar") return sincronizar(evento.target);
  if (evento.target.id === "siguientes") return siguientePagina();
  if (evento.target.id === "ver-nuevos") return siguientePagina();
  if (evento.target.id === "cargar") return cargarCorreos(evento.target);

  const rescate = evento.target.closest("[data-recuperar]");
  if (rescate) return recuperar(rescate);

  const vermas = evento.target.closest("[data-vermas]");
  if (vermas) return verCorreoEntero(vermas);

  const boton = evento.target.closest(".chip, .descartar, .papelera");
  if (!boton) return;

  const tarjeta = boton.closest(".propuesta");
  if (tarjeta.dataset.ocupada) return;   // evita el doble clic nervioso

  // La papelera no decide la categoría ni quita la tarjeta de la lista: son
  // dos preguntas y las dos siguen abiertas.
  if (boton.dataset.papelera) return pedirPapelera(tarjeta, boton);

  // En "ya revisadas" todo clic es una rectificación: la propuesta ya se
  // decidió, así que approve/modify devolverían 409 a propósito.
  if (tarjeta.dataset.rectificar) {
    return rectificar(tarjeta, boton.dataset.rechazar ? null : boton.dataset.categoria);
  }

  if (boton.dataset.rechazar) return decidir(tarjeta, "reject");
  // Pulsar la categoría que ya proponía el modelo es aceptarla; pulsar otra
  // es corregirle. Un solo gesto para las dos cosas.
  if (boton.dataset.propuesta) return decidir(tarjeta, "approve");
  return decidir(tarjeta, "modify", boton.dataset.categoria);
});

async function pedirPapelera(tarjeta, boton) {
  const emailId = tarjeta.dataset.emailId;

  // EL BOTÓN ES UN INTERRUPTOR, no un gesto de ida.
  //
  // Antes, pedir la papelera no tenía deshacer aquí: había que irse a la
  // pestaña de papelera y recuperar el correo, que además es una acción más
  // cara (dos peticiones a Gmail en vez de ninguna). Un gesto destructivo sin
  // deshacer a mano invita a no usarlo, y entonces la bandeja no se vacía.
  //
  // Cancelar es barato porque LA PAPELERA AÚN NO HA PASADO: es una fila
  // pendiente esperando a «Aplicar en Gmail». Se borra y Gmail ni se entera.
  const cancelando = boton.classList.contains("pedida");
  const ruta = cancelando ? `/emails/${emailId}/trash/cancel` : `/emails/${emailId}/trash`;

  try {
    const respuesta = await fetch(ruta, { method: "POST" });
    if (!respuesta.ok) {
      const queja = cancelando ? "No se pudo cancelar" : "No se pudo pedir";
      return avisar(tarjeta, `${queja} (${respuesta.status}).`);
    }

    boton.classList.toggle("pedida", !cancelando);
    boton.textContent = cancelando ? "Tirar" : "Deshacer";

    // Igual que al categorizar: la tarjeta se queda, con los chips a mano.
    // "Lo tiro" no responde a "qué es esto", y son dos preguntas (ADR 002).
    tarjeta.classList.toggle("tirada", !cancelando);
    if (cancelando) {
      delete tarjeta.dataset.tirada;
    } else {
      tarjeta.dataset.tirada = "1";
    }
    revisarPantalla();
    actualizarContadores();
  } catch (error) {
    avisar(tarjeta, "No hay conexión con el servidor.");
  }
}

// ---------------------------------------------------------------------------
// Cargar correos nuevos de Gmail
//
// El servidor contesta "he empezado" al instante, no "ya está": clasificar son
// ~10 s por correo y ninguna petición HTTP aguanta un lote entero. Así que a
// partir de ahí esto pregunta el progreso cada dos segundos.
// ---------------------------------------------------------------------------

let vigilante = null;

async function cargarCorreos(boton) {
  boton.disabled = true;
  boton.textContent = "Cargando…";
  document.getElementById("zona-carga").hidden = false;

  try {
    const respuesta = await fetch("/jobs/load", { method: "POST" });

    if (!respuesta.ok) {
      const cuerpo = await respuesta.json().catch(() => ({}));
      // El 503 del token caducado llega aquí. Se enseña tal cual porque el
      // servidor manda el comando exacto que hay que ejecutar, y esconderlo
      // detrás de un "algo ha fallado" obligaría a ir a mirar los logs.
      return pararCarga(cuerpo.detail || "No se ha podido empezar.", boton);
    }

    document.getElementById("progreso").hidden = false;
    vigilante = setInterval(mirarProgreso, 2000);
    mirarProgreso();
  } catch (error) {
    pararCarga("No hay conexión con el servidor.", boton);
  }
}

async function mirarProgreso() {
  let estado;
  try {
    estado = await (await fetch("/jobs/status")).json();
  } catch (error) {
    return; // un fallo suelto de red no debe matar la vigilancia
  }

  const texto = document.getElementById("carga-texto");
  document.getElementById("progreso-relleno").style.width = estado.porcentaje + "%";

  if (estado.ocupado) {
    let linea = estado.mensaje;
    if (estado.total) {
      linea = `${estado.hechos} de ${estado.total} · ${estado.porcentaje} %`;
      if (estado.segundos_restantes !== null) {
        linea += ` · quedan ${formatearTiempo(estado.segundos_restantes)}`;
      }
    }
    texto.textContent = linea;
    return;
  }

  // Ha terminado o ha fallado: se deja de preguntar.
  clearInterval(vigilante);
  vigilante = null;

  const boton = document.getElementById("cargar");
  if (estado.estado === "error") {
    return pararCarga(estado.mensaje, boton);
  }

  texto.textContent = estado.mensaje + " Recarga para verlos.";
  boton.disabled = false;
  boton.textContent = "Ver los nuevos";
  // Recargar solo sería repetir el error del que ya escarmentamos: la página
  // se llevaría por delante tarjetas que quizá estabas corrigiendo. Avanzar
  // es un botón, siempre.
  boton.id = "ver-nuevos";
}

function pararCarga(mensaje, boton) {
  if (vigilante) { clearInterval(vigilante); vigilante = null; }
  document.getElementById("progreso").hidden = true;
  document.getElementById("carga-texto").textContent = mensaje;
  boton.disabled = false;
  boton.textContent = "Cargar correos";
}

function formatearTiempo(segundos) {
  if (segundos < 60) return `${segundos} s`;
  const minutos = Math.round(segundos / 60);
  return minutos === 1 ? "1 minuto" : `${minutos} minutos`;
}

// Si al abrir la página ya hay una carga en marcha —arrancada desde otra
// pestaña, o antes de recargar—, se engancha a ella en vez de fingir que no
// pasa nada.
(async function engancharseSiYaVa() {
  try {
    const estado = await (await fetch("/jobs/status")).json();
    if (!estado.ocupado) return;
    document.getElementById("zona-carga").hidden = false;
    document.getElementById("progreso").hidden = false;
    const boton = document.getElementById("cargar");
    boton.disabled = true;
    boton.textContent = "Cargando…";
    vigilante = setInterval(mirarProgreso, 2000);
    mirarProgreso();
  } catch (error) { /* sin conexión: la página funciona igual */ }
})();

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
function siguientePagina() {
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
function revisarPantalla() {
  const boton = document.getElementById("siguientes");
  if (!boton) return;
  const queda = document.querySelector(
    ".propuesta:not([data-tirada]):not([data-decidida])"
  );
  boton.hidden = queda !== null;
}

async function recuperar(boton) {
  boton.disabled = true;
  try {
    const respuesta = await fetch(`/emails/${boton.dataset.emailId}/restore`,
                                  { method: "POST" });
    if (!respuesta.ok) throw new Error(respuesta.status);
    // No desaparece de la lista: sigue en la papelera hasta que se aplique.
    boton.classList.add("pedida");
    boton.textContent = "Se recuperará al aplicar";
    actualizarContadores();
  } catch (error) {
    boton.disabled = false;
    boton.textContent = "No se pudo. Reintentar";
  }
}

async function sincronizar(boton) {
  boton.disabled = true;
  boton.textContent = "Preguntando a Gmail…";
  try {
    const r = await (await fetch("/actions/sync-trash", { method: "POST" })).json();
    boton.textContent = `${r.marcados} nuevos, ${r.rescatados} rescatados`;
    setTimeout(() => location.reload(), 1100);
  } catch (error) {
    boton.disabled = false;
    boton.textContent = "No se pudo. Reintentar";
  }
}

async function recuperarAtrasadas(boton) {
  boton.disabled = true;
  boton.textContent = "Preparando…";
  try {
    const r = await (await fetch("/actions/backfill", { method: "POST" })).json();
    boton.textContent = `${r.encoladas} preparadas`;
    setTimeout(() => location.reload(), 900);
  } catch (error) {
    boton.disabled = false;
    boton.textContent = "No se pudo. Reintentar";
  }
}

async function aplicarEnGmail(boton) {
  boton.disabled = true;
  boton.dataset.aplicando = "1";   // actualizarContadores no lo toca mientras
  let hechas = 0, fallos = 0;

  // Se ejecuta por tandas EN BUCLE, no de una vez. Cada acción es una llamada
  // de red a Gmail: mandar doscientas en una sola petición la haría tardar
  // minutos y morir por timeout. Como cada acción se guarda al terminar,
  // trocear deja el estado consistente aunque se corte a la mitad.
  // Espera creciente cuando Gmail pide calma. Empieza en 2 s y dobla: si el
  // límite de ritmo sigue puesto, insistir cada segundo solo lo alarga.
  let espera = 2000;

  try {
    while (true) {
      const respuesta = await fetch("/actions/execute", { method: "POST" });

      // 503 = el token de Gmail caducó. No es un fallo pasajero: hasta que no
      // reautentiques desde una terminal no hay nada que hacer, así que se
      // para y se dice qué hacer en vez de reintentar en bucle.
      if (respuesta.status === 503) {
        const { detail } = await respuesta.json();
        boton.textContent = detail || "Reautentica: python scripts/test_auth.py";
        return;
      }

      const r = await respuesta.json();
      hechas += r.ejecutadas;
      fallos += r.fallidas;
      boton.textContent = `Aplicando… ${hechas}`;

      if (r.frenado) {
        boton.textContent = `${hechas} aplicadas · Gmail pide esperar…`;
        await new Promise((listo) => setTimeout(listo, espera));
        espera = Math.min(espera * 2, 30000);
        continue;
      }

      espera = 2000;   // una tanda limpia reinicia la espera
      if (r.pendientes === 0 || (r.ejecutadas === 0 && r.fallidas === 0)) break;
    }
    boton.textContent = `${hechas} aplicadas` + (fallos ? `, ${fallos} fallaron` : "");
    setTimeout(() => location.reload(), 1200);
  } catch (error) {
    boton.disabled = false;
    delete boton.dataset.aplicando;
    boton.textContent = `Se cortó en ${hechas}. Reintentar`;
  }
}

async function rectificar(tarjeta, categoria) {
  tarjeta.dataset.ocupada = "1";

  try {
    const respuesta = await fetch(`/proposals/${tarjeta.dataset.id}/rectify`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: categoria }),
    });

    if (respuesta.ok) {
      // La tarjeta NO se quita: aquí no estás vaciando una bandeja, estás
      // repasando. Se actualiza en el sitio para no perder dónde ibas.
      pintarElegida(tarjeta, await respuesta.json());
      actualizarContadores();
      // En pendientes, corregir también te devuelve a lo que queda por hacer.
      if (tarjeta.dataset.decidida) abrirSiguiente(tarjeta);
    } else {
      avisar(tarjeta, `No se pudo guardar (error ${respuesta.status}).`);
    }
  } catch (error) {
    avisar(tarjeta, "No hay conexión con el servidor. ¿Sigue vivo uvicorn?");
  }

  delete tarjeta.dataset.ocupada;
}

function pintarElegida(tarjeta, propuesta) {
  tarjeta.querySelectorAll(".chip").forEach((chip) => {
    const elegido = chip.dataset.categoria === propuesta.final_category;
    chip.classList.toggle("propuesta-actual", elegido);
    chip.setAttribute("aria-pressed", elegido);
  });

  // La fila plegada enseña la decisión donde antes estaba la fecha.
  const etiqueta = tarjeta.querySelector(".etiqueta");
  etiqueta.textContent = nombreDe(tarjeta, propuesta.final_category) || "Descartado";
  etiqueta.classList.add("puesta");

  const veredicto = tarjeta.querySelector(".veredicto");
  if (veredicto) {
    const modelo = nombreDe(tarjeta, propuesta.category)?.toLowerCase();
    const tuya = nombreDe(tarjeta, propuesta.final_category)?.toLowerCase();
    veredicto.textContent = !modelo
      ? "Decidido por ti: el modelo no opinó."
      : !tuya
      ? `Descartada. El modelo proponía ${modelo}.`
      : modelo === tuya
      ? `Le diste la razón: ${tuya}.`
      : `El modelo dijo ${modelo}, tú elegiste ${tuya}.`;
    veredicto.classList.toggle("corregida", Boolean(tuya) && modelo !== tuya);
  }

  let ok = tarjeta.querySelector(".guardado");
  if (!ok) {
    ok = document.createElement("p");
    ok.className = "guardado";
    tarjeta.querySelector(".cuerpo-tarjeta").append(ok);
  }
  ok.textContent = "Cambio guardado.";
}

// El nombre visible de una categoría ("tramites" se enseña como "Trámites").
// Se lee del propio botón, que ya lo pintó el servidor: así la lista de
// nombres vive en un solo sitio, en Python.
function nombreDe(tarjeta, categoria) {
  if (!categoria) return null;
  return tarjeta.querySelector(`[data-categoria="${categoria}"]`).textContent.trim();
}

// Despliega el siguiente correo sin resolver. El navegador pliega solo el
// anterior: todos los <details> comparten `name`, y con el mismo nombre solo
// puede haber uno abierto.
//
// Primero busca hacia abajo y, si no queda ninguno, vuelve al principio por
// los que te hubieras saltado.
function abrirSiguiente(tarjeta) {
  const todas = [...document.querySelectorAll(".propuesta")];
  const aqui = todas.indexOf(tarjeta);
  const enOrden = [...todas.slice(aqui + 1), ...todas.slice(0, aqui)];
  const siguiente = enOrden.find((t) => !t.dataset.decidida && !t.dataset.tirada);

  const detalle = tarjeta.querySelector("details");
  if (!siguiente) {
    detalle.open = false;
    return;
  }
  siguiente.querySelector("details").open = true;
  detalle.open = false;   // por si el navegador no entiende `name`
  // El foco va detrás, para quien se mueve por la página con el teclado.
  siguiente.querySelector("summary").focus({ preventScroll: true });
  siguiente.scrollIntoView({ block: "nearest" });
}

// Pone al día "Quedan N correos" y la barra de abajo tras cada decisión.
//
// No se suma ni se resta aquí: las reglas de qué acción genera cada gesto
// viven en Python, y repetirlas en el navegador acabaría en dos números
// distintos. Se vuelve a pedir la página y se copian esos dos textos.
async function actualizarContadores() {
  const boton = document.getElementById("ejecutar");
  if (boton.dataset.aplicando) return;
  try {
    const html = await (await fetch(location.href)).text();
    const nueva = new DOMParser().parseFromString(html, "text/html");
    for (const id of ["titulo", "espera"]) {
      document.getElementById(id).replaceChildren(
        ...nueva.getElementById(id).childNodes);
    }
    if (!boton.dataset.aplicando) {
      boton.disabled = nueva.getElementById("ejecutar").disabled;
    }
  } catch (error) { /* sin conexión: ya avisa la acción que lo ha pedido */ }
}

async function decidir(tarjeta, accion, categoria) {
  tarjeta.dataset.ocupada = "1";

  try {
    const respuesta = await fetch(`/proposals/${tarjeta.dataset.id}/${accion}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // `ciego` lo pinta el servidor al renderizar, así que es el modo real
      // en el que se está mirando esta página. Va en las DOS acciones: aprobar
      // también es una etiqueta, y también hay que saber si estaba anclada.
      body: JSON.stringify({
        category: categoria ?? null,
        decidido_a_ciegas: CIEGO,
      }),
    });

    if (respuesta.ok) {
      // LA TARJETA NO SE QUITA.
      //
      // Antes sí, y se llevaba dentro el botón de papelera: categorizar hacía
      // imposible tirar el mismo correo, aunque la API acepte las dos cosas en
      // cualquier orden. También dejaba sin arreglo un clic equivocado.
      //
      // Ahora se marca y se queda. A partir de aquí la propuesta ya está
      // decidida, así que los siguientes clics en un chip son rectificaciones:
      // approve y modify devolverían 409 a propósito.
      pintarElegida(tarjeta, await respuesta.json());
      tarjeta.classList.add("decidida");
      tarjeta.dataset.decidida = "1";
      tarjeta.dataset.rectificar = "1";
      delete tarjeta.dataset.ocupada;
      revisarPantalla();
      actualizarContadores();
      return abrirSiguiente(tarjeta);
    }

    // 409 = alguien decidió esta misma propuesta en otra pestaña. El servidor
    // se niega a sobrescribir en silencio, así que aquí solo hay que contarlo.
    avisar(tarjeta, respuesta.status === 409
      ? "Ya la habías decidido en otra pestaña. Recarga para verla actualizada."
      : `No se pudo guardar (error ${respuesta.status}).`);
  } catch (error) {
    avisar(tarjeta, "No hay conexión con el servidor. ¿Sigue vivo uvicorn?");
  }

  delete tarjeta.dataset.ocupada;
}

function avisar(tarjeta, mensaje) {
  let aviso = tarjeta.querySelector(".aviso");
  if (!aviso) {
    aviso = document.createElement("p");
    aviso.className = "aviso";
    tarjeta.querySelector(".cuerpo-tarjeta").append(aviso);
  }
  tarjeta.querySelector("details").open = true;   // plegada no se leería
  aviso.textContent = mensaje;   // textContent, no innerHTML: ver nota de arriba
}
