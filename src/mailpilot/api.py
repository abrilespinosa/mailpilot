"""
API HTTP de MailPilot.

Casi todos los endpoints de escritura solo registran decisiones de la usuaria
en la base de datos. La ÚNICA excepción es POST /actions/execute, que sí toca
Gmail, y solo ejecuta acciones que alguien pidió antes de forma explícita.

Ninguna acción ocurre sin una decisión humana explícita. La API no tiene forma
de aprobar nada por su cuenta, ni la IA de llamarse a sí misma.

Arrancar en desarrollo:
    uvicorn mailpilot.api:app --reload
"""

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from googleapiclient.errors import HttpError

from mailpilot import gmail_actions, web
from mailpilot.auth import ReauthenticationRequired
from mailpilot.db import get_session
from mailpilot.gmail import (
    fetch_body,
    fetch_messages,
    get_service,
    trashed_ids,
    list_message_ids,
)
from mailpilot.models import (
    ActionProposal,
    Email,
    GmailActionStatus,
    GmailActionType,
    ProposalStatus,
)
from mailpilot.gmail_queue import (
    pending_actions,
    cancel_trash_request,
    count_pending_actions,
    queue_action,
    queue_restore,
)
from mailpilot.emails import unknown_ids, sync_trashed, upsert_emails
from mailpilot.proposals import (
    ProposalNotDecided,
    ProposalAlreadyDecided,
    create_blank_proposals,
    decide_proposal,
    rectify_decision,
)
from mailpilot.schemas import (
    ActionOut,
    SyncOut,
    DecisionIn,
    ExecutionOut,
    ProposalOut,
)

app = FastAPI(
    title="MailPilot",
    version="0.1.0",
    description="Capa de gestión inteligente sobre Gmail.",
)

# El dashboard (Fase 8) solo añade rutas GET: sirve HTML y nada más. Sus
# botones llaman a los endpoints POST de este mismo archivo, que son el único
# camino de escritura del sistema.
app.include_router(web.router)

# Imágenes, CSS y JavaScript del dashboard. StaticFiles solo responde a GET y
# HEAD, y bloquea las rutas con `..` que intentarían salir de la carpeta, así
# que montar una carpeta no abre la puerta al resto del disco.
app.mount("/static", StaticFiles(directory=web.STATIC_DIR), name="static")

# Métodos que pueden cambiar algo. GET queda fuera a propósito: leer no
# modifica nada, y el dashboard se sirve por GET.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@app.middleware("http")
async def same_origin_only(request, call_next):
    """
    Rechaza las escrituras que vienen de otra página web. Esto es CSRF.

    EL ATAQUE QUE IMPIDE
    --------------------
    La API no tiene autenticación —es de un solo usuario y escucha en
    localhost—, pero "localhost" no protege de nada frente al navegador: si
    tienes el dashboard abierto y visitas una web maliciosa, esa web puede
    lanzar peticiones a http://localhost:8000 desde TU navegador.

        for (let id = 1; id < 3000; id++)
          fetch(`http://localhost:8000/emails/${id}/trash`, {method:'POST', mode:'no-cors'});
        fetch('http://localhost:8000/actions/execute', {method:'POST', mode:'no-cors'});

    La política de mismo origen impide LEER la respuesta, no ENVIAR la
    petición. Y aquí el daño está en el envío: eso mandaría la bandeja entera
    a la papelera sin un clic de la usuaria. Contradice de frente el principio
    del proyecto, que dice que solo se ejecuta lo autorizado.

    POR QUÉ MIRAR `Origin` BASTA
    ----------------------------
    El navegador pone `Origin` en toda petición de escritura y **la página no
    puede falsearlo**: lo escribe el navegador, no el JavaScript. Así que si
    viene y no es esta misma página, no lo ha pedido la usuaria.

    Cuando NO viene es porque no hay navegador detrás —curl, los scripts de
    `scripts/`, los tests—, y ahí no hay sesión que robar: quien ejecuta un
    comando en la terminal ya tiene la máquina. Por eso ausente se permite y
    presente-y-distinto se rechaza.

    No hace falta un token CSRF: sin cookies ni sesión, comparar el origen
    cubre el mismo hueco con una décima parte del código.
    """
    if request.method in WRITE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None:
            own_origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
            if origin != own_origin:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": (
                            "Petición rechazada: viene de otra página. "
                            "MailPilot solo acepta escrituras desde su propio dashboard."
                        )
                    },
                )

    return await call_next(request)


# ---------------------------------------------------------------------------
# Propuestas
#
# Escriben en la
# base de datos, nunca en Gmail, y solo para registrar lo que decidió una
# persona.
# ---------------------------------------------------------------------------


def _decide(
    session: Session,
    proposal_id: int,
    decision: ProposalStatus,
    category=None,
    blind: bool | None = None,
) -> ActionProposal:
    """
    Traduce los errores del repositorio a códigos HTTP.

    404 si no existe, 409 si ya se decidió. El 409 (Conflict) es el correcto:
    la petición es válida, pero choca con el estado actual del recurso. Con dos
    pestañas abiertas, la segunda recibe 409 en vez de pisar la decisión de la
    primera en silencio.
    """
    try:
        return decide_proposal(session, proposal_id, decision, category, blind)
    except LookupError:
        raise HTTPException(status_code=404, detail="Propuesta no encontrada")
    except ProposalAlreadyDecided as error:
        raise HTTPException(status_code=409, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))


@app.post("/proposals/{proposal_id}/approve", response_model=ProposalOut, tags=["proposals"])
def approve_proposal(
    proposal_id: int,
    decision: DecisionIn | None = None,
    session: Session = Depends(get_session),
) -> ActionProposal:
    """
    Acepta la categoría propuesta. final_category = category.

    El cuerpo es OPCIONAL: aprobar no necesita categoría. Solo se lee de él
    `decidido_a_ciegas`, para que aprobar registre el modo igual que corregir.
    Sin esto, la mitad de las decisiones se quedarían sin procedencia y el
    conjunto volvería a ser una mezcla imposible de separar.
    """
    return _decide(
        session,
        proposal_id,
        ProposalStatus.APPROVED,
        None,
        decision.decidido_a_ciegas if decision else None,
    )


@app.post("/proposals/{proposal_id}/modify", response_model=ProposalOut, tags=["proposals"])
def modify_proposal(
    proposal_id: int,
    decision: DecisionIn,
    session: Session = Depends(get_session),
) -> ActionProposal:
    """
    Corrige la categoría.

    Lo que propuso el modelo se conserva en `category`; la elección de la
    usuaria va a `final_category`. Esa diferencia es el dato que permite saber
    en qué se equivoca el clasificador, con uso real y sin etiquetar a mano.
    """
    if decision.category is None:
        raise HTTPException(
            status_code=422, detail="Modificar requiere indicar una categoría"
        )
    return _decide(
        session,
        proposal_id,
        ProposalStatus.MODIFIED,
        decision.category,
        decision.decidido_a_ciegas,
    )


@app.post("/proposals/{proposal_id}/reject", response_model=ProposalOut, tags=["proposals"])
def reject_proposal(
    proposal_id: int, session: Session = Depends(get_session)
) -> ActionProposal:
    """Descarta la propuesta. No se aplica ninguna categoría."""
    return _decide(session, proposal_id, ProposalStatus.REJECTED)


@app.post("/proposals/{proposal_id}/rectify", response_model=ProposalOut, tags=["proposals"])
def rectify_proposal(
    proposal_id: int,
    decision: DecisionIn,
    session: Session = Depends(get_session),
) -> ActionProposal:
    """
    Cambia una decisión ya tomada. Para arreglar un clic equivocado.

    Endpoint aparte a propósito, no un `approve` que ignore el 409: aquel
    conflicto existe para que dos pestañas abiertas no se pisen sin avisar, y
    esto es una corrección deliberada. Si se relajara el otro, el 409 dejaría
    de proteger nada.

    `category` (lo que dijo el modelo) sigue intacto. Sin categoría en el
    cuerpo, la propuesta queda descartada.
    """
    try:
        return rectify_decision(session, proposal_id, decision.category)
    except LookupError:
        raise HTTPException(status_code=404, detail="Propuesta no encontrada")
    except ProposalNotDecided as error:
        raise HTTPException(status_code=409, detail=str(error))


# ---------------------------------------------------------------------------
# Acciones sobre Gmail (Fase 9)
#
# Estos endpoints pueden acabar cambiando algo en la cuenta. Van en dos pasos a propósito: pedir y ejecutar. Entre uno y otro se
# puede ver qué está a punto de pasar, y eso es lo que hace revisable una
# acción destructiva.
# ---------------------------------------------------------------------------


def _email_or_404(session: Session, email_id: int) -> Email:
    """Devuelve el correo, o contesta 404 si ese id no existe."""
    email = session.get(Email, email_id)
    if email is None:
        raise HTTPException(status_code=404, detail="Correo no encontrado")
    return email


@app.post("/emails/{email_id}/trash", response_model=ActionOut, tags=["actions"])
def request_trash(
    email_id: int, session: Session = Depends(get_session)
) -> dict:
    """
    Pide mover un correo a la papelera. NO lo mueve todavía.

    Es un eje distinto del de la categoría (ADR 002): la usuaria tira muchos
    correos de `promociones` y `otros` que están bien clasificados, y tirar no
    dice nada sobre si la etiqueta era correcta.

    La papelera de Gmail es reversible 30 días. El borrado permanente no
    existe en este proyecto y el scope que pedimos tampoco lo permitiría.
    """
    _email_or_404(session, email_id)

    gmail_action = queue_action(session, email_id, GmailActionType.MOVE_TO_TRASH)

    # Ya estaba pedida: no es un error, es un segundo clic.
    return {"requested": gmail_action is not None, "action": "move_to_trash"}


@app.post("/emails/{email_id}/trash/cancel", response_model=ActionOut, tags=["actions"])
def cancel_trash(email_id: int, session: Session = Depends(get_session)) -> dict:
    """
    Retira una petición de papelera que aún no se ha aplicado en Gmail.

    Es el deshacer del botón de papelera, y es barato precisamente porque nada
    ha pasado todavía: se borra la fila pendiente y ya está. Recuperar un
    correo que YA está en la papelera es otra cosa y va por `/restore`.

    Devuelve `requested: false` para decir "ya no está pedida". Cancelar algo que
    no estaba pedido no es un error: es un segundo clic, y contestar 200 deja
    la pantalla y la base diciendo lo mismo.
    """
    _email_or_404(session, email_id)

    cancel_trash_request(session, email_id)
    return {"requested": False, "action": "move_to_trash"}


@app.post("/emails/{email_id}/restore", response_model=ActionOut, tags=["actions"])
def request_restore(email_id: int, session: Session = Depends(get_session)) -> dict:
    """
    Pide sacar un correo de la papelera y devolverle su categoría.

    Como todo lo demás, solo deja la petición: Gmail no cambia hasta pulsar
    "Aplicar en Gmail". Es la única acción del proyecto que no quita nada.
    """
    _email_or_404(session, email_id)

    return {
        "requested": queue_restore(session, email_id),
        "action": "restore_from_trash",
    }


def _gmail_service():
    """
    El ÚNICO sitio donde la API construye un cliente de Gmail.

    `interactive=False` es lo que impide que una petición HTTP acabe dentro de
    `flow.run_local_server()`, que se queda esperando un callback del navegador
    que aquí nunca llega: la petición se colgaría para siempre y el botón del
    dashboard giraría sin decir nada.

    En su lugar sale un 503 con la instrucción exacta. Con el OAuth en modo
    Testing el token caduca cada 7 días, así que este camino se recorre todas
    las semanas y tiene que explicarse solo.
    """
    try:
        return get_service(interactive=False)
    except ReauthenticationRequired as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/emails/{email_id}/body", tags=["emails"])
def read_body(email_id: int, session: Session = Depends(get_session)) -> dict:
    """
    El cuerpo de un correo, traído de Gmail EN EL MOMENTO.

    Existe porque la ingestión guarda `format="metadata"`: en la base de datos
    solo hay asunto, remitente y un `snippet` de ~200 caracteres —y 146 correos
    lo tienen vacío—, que muchas veces no basta para decidir la categoría.

    Es una LECTURA y no persiste nada: el cuerpo va del navegador a la pantalla
    y se acaba ahí. Guardarlo habría exigido migración, reingerir 2.498 correos
    y dejar el contenido en disco para siempre.

    QUIEN LO PINTE DEBE USAR `textContent`, NUNCA `innerHTML`. Esto es el texto
    más hostil de todo el sistema: lo escribe cualquiera que sepa tu dirección.
    Jinja2 no puede protegerte aquí porque no pasa por Jinja2.
    """
    email = _email_or_404(session, email_id)

    service = _gmail_service()
    try:
        text = fetch_body(service, email.gmail_message_id)
    except HttpError as error:
        # Un correo borrado a mano en Gmail da 404 ahí y aquí sería un 500
        # sin explicación. Se traduce a algo que la pantalla pueda enseñar.
        raise HTTPException(
            status_code=502,
            detail=f"Gmail no devolvió el correo: {error}",
        ) from error

    return {"text": text}


@app.post("/actions/sync-trash", response_model=SyncOut, tags=["actions"])
def sync_trash(session: Session = Depends(get_session)) -> dict:
    """
    Pregunta a Gmail qué hay en la papelera y pone al día la base de datos.

    Hace falta porque un correo tirado a mano en Gmail desaparece de la
    ingestión: `messages.list` excluye la papelera por defecto, así que su fila
    se queda con datos viejos y nunca vuelve a pasar por el upsert.

    Es una LECTURA de Gmail: no mueve ni etiqueta nada. Va en las dos
    direcciones, así que rescatar un correo desde Gmail también se refleja.
    """
    return sync_trashed(session, trashed_ids(_gmail_service()))


@app.post("/actions/execute", response_model=ExecutionOut, tags=["actions"])
def execute_actions(
    limit: int = Query(25, ge=1, le=100),
    session: Session = Depends(get_session),
) -> dict:
    """
    Ejecuta contra Gmail las acciones ya pedidas. AQUÍ SÍ CAMBIA TU CUENTA.

    Solo toca filas en estado `pending`, y esas filas solo existen porque
    alguien las pidió: no hay forma de que este endpoint invente trabajo.

    El tope de 100 no es decorativo. Cada acción es una llamada de red a
    Gmail, así que sin límite una petición podría tardar minutos y morir a la
    mitad. Como cada acción se guarda al terminar, cortar por lo sano deja el
    estado consistente y basta con volver a llamar.
    """
    pending = pending_actions(session, limit=limit)
    if not pending:
        return {"executed": 0, "failed": 0, "pending": 0}

    service = _gmail_service()
    cache = gmail_actions.existing_labels(service)

    executed = failed = 0
    throttled = False

    for gmail_action in pending:
        try:
            result = gmail_actions.execute_action(session, service, gmail_action, cache)
        except gmail_actions.TransientError:
            # Gmail ha dicho "ahora no" (429, o algo caído de su lado). Se
            # CORTA la tanda: seguir pidiendo es lo que convierte un límite de
            # ritmo en cincuenta. La acción sigue pendiente, así que no se ha
            # perdido nada y la siguiente llamada la recoge.
            throttled = True
            break

        if result.status is GmailActionStatus.EXECUTED:
            executed += 1
        else:
            failed += 1

    return {
        "executed": executed,
        "failed": failed,
        "pending": count_pending_actions(session),
        "throttled": throttled,
    }


# ---------------------------------------------------------------------------
# Cargar correos nuevos (el botón del dashboard)
# ---------------------------------------------------------------------------


@app.post("/emails/load", tags=["emails"])
def load_emails(
    limit: int = Query(100, ge=1, le=100),
    session: Session = Depends(get_session),
) -> dict:
    """
    Trae los correos más recientes de Gmail y deja los nuevos por clasificar.

    Ningún modelo opina: cada correo nuevo entra con una propuesta en blanco y
    la categoría la eliges tú.

    Solo salen en la lista los que MailPilot no conocía. Los que ya estaban
    guardados sin propuesta siguen apartados: se preparan a propósito con
    `experiment/label.py`.

    La petición tarda lo que tarde Gmail, una llamada por correo. De ahí el
    tope de 100.
    """
    service = _gmail_service()
    try:
        ids = list_message_ids(service, limit=limit)
        emails = fetch_messages(service, ids)
    except HttpError as error:
        raise HTTPException(
            status_code=502, detail=f"Gmail no devolvió los correos: {error}"
        ) from error

    new_ids = unknown_ids(session, ids)   # antes de guardarlos
    upsert_emails(session, emails)
    created = create_blank_proposals(session, limit=limit, only=new_ids)

    return {"created": created}
