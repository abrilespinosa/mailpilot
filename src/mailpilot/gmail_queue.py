"""
La cola de cambios pedidos y todavía sin aplicar en Gmail.

Aquí se PIDE, no se hace. Cada petición es una fila `pending` en la tabla
`gmail_actions`; quien las aplica de verdad es gmail_actions.py, al pulsar
"Aplicar en Gmail". Entre pedir y aplicar hay un paso a propósito, para poder
ver qué está a punto de pasar.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mailpilot.models import (
    ActionProposal,
    AuditLog,
    GmailAction,
    GmailActionStatus,
    GmailActionType,
    ProposalStatus,
)


def _buscar_pendiente(
    session: Session, email_id: int, accion: GmailActionType
) -> GmailAction | None:
    """La petición de este tipo que aún no se ha aplicado, si la hay."""
    return session.scalar(
        select(GmailAction).where(
            GmailAction.email_id == email_id,
            GmailAction.action == accion,
            GmailAction.status == GmailActionStatus.PENDING,
        )
    )


# ---------------------------------------------------------------------------
# Pedir y cancelar
# ---------------------------------------------------------------------------


def encolar_etiqueta(session: Session, propuesta: ActionProposal) -> None:
    """
    Deja pedida la etiqueta que corresponde a la decisión de la usuaria.

    No ejecuta nada: solo escribe una fila `pending`. Entre decidir y que Gmail
    cambie hay un paso más, deliberado, para que se pueda ver qué está a punto
    de pasar antes de que pase.

    Si al rectificar ya había una petición pendiente, se reaprovecha en vez de
    encolar otra: lo que importa es la categoría final, y esa se lee de la
    propuesta en el momento de ejecutar.
    """
    pendiente = _buscar_pendiente(
        session, propuesta.email_id, GmailActionType.APPLY_LABEL
    )
    if pendiente is not None:
        pendiente.action_proposal_id = propuesta.id
        return

    session.add(
        GmailAction(
            email_id=propuesta.email_id,
            action=GmailActionType.APPLY_LABEL,
            action_proposal_id=propuesta.id,
        )
    )


def encolar_accion(
    session: Session,
    email_id: int,
    accion: GmailActionType,
    proposal_id: int | None = None,
) -> GmailAction | None:
    """
    Pide una acción sobre Gmail. Devuelve la fila, o None si ya estaba pedida.

    Crear la fila ES la autorización: no hay estado de "esperando permiso"
    porque nada crea filas por su cuenta. Ni el clasificador ni ningún proceso
    automático llaman aquí.

    Devolver None en vez de fallar cuando ya existe una pendiente es
    deliberado: dos clics seguidos en "a la papelera" no son un error de la
    usuaria, y el índice único parcial ya impide el duplicado en la base de
    datos. Aquí solo evitamos el golpe.
    """
    if _buscar_pendiente(session, email_id, accion) is not None:
        return None

    fila = GmailAction(
        email_id=email_id, action=accion, action_proposal_id=proposal_id
    )
    session.add(fila)
    session.add(
        AuditLog(
            email_id=email_id,
            action_proposal_id=proposal_id,
            event_type="gmail_action_requested",
            detail={"accion": accion.value},
        )
    )
    session.commit()

    return fila


def cancelar_papelera(session: Session, email_id: int) -> bool:
    """
    Retira una petición de papelera que TODAVÍA NO se ha ejecutado.

    Devuelve True si había algo que cancelar.

    NO es lo mismo que `pedir_recuperacion`, y la diferencia es el momento:

        cancelar_papelera   la papelera aún no ha pasado -> se borra la fila,
                            Gmail no se entera de nada
        pedir_recuperacion  el correo YA está en la papelera -> hay que pedirle
                            a Gmail que lo saque, y eso es otra acción

    Por eso solo toca filas `pending`. Una acción ya ejecutada es historia y no
    se reescribe: si se borrara, la base diría que nunca se tiró un correo que
    sí se tiró, y `en_papelera` quedaría sin nada que lo explique.

    Existe porque tirar a la papelera desde la pantalla de pendientes no tenía
    deshacer: el único camino de vuelta era irse a otra pestaña y recuperar el
    correo, que además es una acción más cara. Un gesto destructivo sin
    deshacer inmediato invita a no usarlo, y entonces la bandeja no se vacía.
    """
    pendiente = _buscar_pendiente(session, email_id, GmailActionType.MOVE_TO_TRASH)
    if pendiente is None:
        return False

    session.delete(pendiente)
    session.add(
        AuditLog(
            email_id=email_id,
            event_type="trash_request_cancelled",
            detail={"gmail_action_id": pendiente.id},
        )
    )
    session.commit()
    return True


def pedir_recuperacion(session: Session, email_id: int) -> bool:
    """
    Pide sacar un correo de la papelera Y devolverle su categoría.

    Son dos acciones porque son dos cosas distintas en Gmail, y encolar las dos
    juntas es lo que hace que "recuperar" signifique lo que una persona espera:
    el correo vuelve, y vuelve organizado.

    La etiqueta hace falta más de lo que parece. Si el correo se tiró ANTES de
    que se aplicara su categoría —el caso de todo lo que se tiró a mano en
    Gmail—, al recuperarlo aparecería sin etiquetar. Aquí se aprovecha que la
    decisión sigue guardada: no hay que volver a preguntar nada.

    EL ORDEN IMPORTA, y por eso la etiqueta se encola PRIMERO.

    Las acciones se ejecutan por `id`, así que la última en correr es la que
    deja el correo como queda. Y `apply_label` archiva: quita INBOX. Al revés
    —recuperar y luego etiquetar— el correo saldría de la papelera para
    desaparecer de Recibidos en la misma tanda, que es justo lo contrario de
    lo que pide quien pulsa "recuperar".

    Recuperar es un gesto posterior a clasificar, y el gesto más reciente
    manda.

    Devuelve False si ya estaba pedida.
    """
    if _buscar_pendiente(session, email_id, GmailActionType.RESTORE_FROM_TRASH):
        return False

    decidida = session.scalars(
        select(ActionProposal).where(
            ActionProposal.email_id == email_id,
            ActionProposal.final_category.is_not(None),
        )
    ).first()

    if decidida is not None and not _ya_etiquetado(session, email_id):
        encolar_accion(session, email_id, GmailActionType.APPLY_LABEL, decidida.id)

    encolar_accion(session, email_id, GmailActionType.RESTORE_FROM_TRASH)
    return True


def _ya_etiquetado(session: Session, email_id: int) -> bool:
    """¿Se le ha puesto ya alguna vez una etiqueta nuestra en Gmail?"""
    etiquetado = session.scalars(
        select(GmailAction).where(
            GmailAction.email_id == email_id,
            GmailAction.action == GmailActionType.APPLY_LABEL,
            GmailAction.status == GmailActionStatus.EXECUTED,
        )
    ).first()
    return etiquetado is not None


# ---------------------------------------------------------------------------
# Consultar la cola
# ---------------------------------------------------------------------------


def acciones_pendientes(session: Session, limit: int = 50) -> list[GmailAction]:
    """Acciones pedidas y todavía sin ejecutar, en el orden en que se pidieron."""
    return list(
        session.scalars(
            select(GmailAction)
            .where(GmailAction.status == GmailActionStatus.PENDING)
            .order_by(GmailAction.id)
            .limit(limit)
        )
    )


def contar_pendientes(session: Session) -> int:
    """Cuántas acciones esperan a que se pulse "Aplicar en Gmail"."""
    return session.scalar(
        select(func.count())
        .select_from(GmailAction)
        .where(GmailAction.status == GmailActionStatus.PENDING)
    )


def contar_acciones(session: Session) -> dict:
    """Lo que el dashboard avisa sobre la cola: lo que espera y lo que falló."""
    # Los fallos se avisan hasta que la usuaria descarta el correo. La fila
    # `failed` no se toca nunca (es histórico), así que sin este filtro el aviso
    # se quedaría en la pantalla para siempre.
    descartados = select(ActionProposal.email_id).where(
        ActionProposal.status == ProposalStatus.REJECTED
    )
    fallos = session.scalars(
        select(GmailAction).where(
            GmailAction.status == GmailActionStatus.FAILED,
            GmailAction.email_id.not_in(descartados),
        )
    ).all()

    # Un 404 significa que el correo ya no existe en Gmail, normalmente porque
    # lleva más de 30 días en la papelera. Se cuenta aparte porque tiene una
    # salida clara (descartarlo) y los demás fallos no.
    no_existen = [f for f in fallos if "HttpError 404" in f.detail.get("error", "")]

    return {
        "pendientes": contar_pendientes(session),
        "ya_no_existen": len({fallo.email_id for fallo in no_existen}),
        "fallidas": len(fallos) - len(no_existen),
    }
