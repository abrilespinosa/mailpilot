"""
Guardado de correos en la base de datos.

Aísla el SQL del resto del sistema: gmail.py sabe hablar con Gmail, este
módulo sabe hablar con PostgreSQL, y ninguno sabe del otro.
"""

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from mailpilot.gmail import EmailData
from mailpilot.models import (
    ActionProposal,
    AuditLog,
    Category,
    Classification,
    Email,
    GmailAction,
    GmailActionStatus,
    GmailActionType,
    ProposalStatus,
    ProposedAction,
)


def _count_emails(session: Session) -> int:
    return session.execute(select(func.count()).select_from(Email)).scalar_one()


def upsert_emails(session: Session, emails: list[EmailData]) -> tuple[int, int]:
    """
    Guarda correos de forma idempotente. Devuelve (nuevos, actualizados).

    Usa INSERT ... ON CONFLICT de PostgreSQL sobre gmail_message_id, que tiene
    constraint UNIQUE. Ejecutar la ingestión dos veces sobre los mismos correos
    no duplica nada: la segunda vez actualiza en vez de insertar.

    Solo se actualizan los campos que de verdad cambian en Gmail. El asunto y
    el remitente de un correo ya recibido no cambian nunca; las labels sí (al
    marcarlo como leído desaparece UNREAD, por ejemplo).
    """
    if not emails:
        return (0, 0)

    rows = [
        {
            "gmail_message_id": email.gmail_message_id,
            "gmail_thread_id": email.gmail_thread_id,
            "subject": email.subject,
            "sender": email.sender,
            "snippet": email.snippet,
            "received_at": email.received_at,
            "raw_labels": email.raw_labels,
        }
        for email in emails
    ]

    before = _count_emails(session)

    statement = insert(Email).values(rows)
    statement = statement.on_conflict_do_update(
        index_elements=[Email.gmail_message_id],
        set_={
            # `excluded` es la fila que se intentaba insertar. Es vocabulario
            # de PostgreSQL, no de SQLAlchemy.
            "raw_labels": statement.excluded.raw_labels,
            "snippet": statement.excluded.snippet,
        },
    )
    session.execute(statement)

    # Contar antes y después es suficiente aquí porque la ingestión corre en
    # un solo proceso. Si algún día hubiera ingestiones concurrentes, este
    # cálculo dejaría de ser fiable.
    after = _count_emails(session)
    inserted = after - before
    updated = len(rows) - inserted

    session.add(
        AuditLog(
            event_type="emails_ingested",
            detail={
                "requested": len(rows),
                "inserted": inserted,
                "updated": updated,
            },
        )
    )
    session.commit()

    return (inserted, updated)


def emails_sin_clasificar(session: Session, limit: int = 50) -> list[Email]:
    """
    Correos que todavía no tiene ninguna clasificación.

    Permite reejecutar la clasificación sin volver a pagar el coste de los
    correos ya procesados: un modelo de 8B tarda segundos por correo.
    """
    ya_clasificados = select(Classification.email_id).distinct()

    return list(
        session.execute(
            select(Email)
            .where(Email.id.not_in(ya_clasificados))
            .order_by(Email.received_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )


def save_classification(
    session: Session,
    email_id: int,
    category,
    confidence: float,
    reasoning: str,
    model_used: str,
) -> Classification:
    """
    Guarda una clasificación. Siempre INSERT, nunca UPDATE.

    Reclasificar un correo añade una fila nueva en vez de sobrescribir la
    anterior. Eso deja histórico para comparar modelos y prompts en la Fase 6.
    """
    classification = Classification(
        email_id=email_id,
        category=category,
        confidence=confidence,
        reasoning=reasoning,
        model_used=model_used,
    )
    session.add(classification)

    session.add(
        AuditLog(
            email_id=email_id,
            event_type="email_classified",
            detail={
                "category": category.value,
                "confidence": confidence,
                "model": model_used,
            },
        )
    )
    session.commit()

    return classification


# ---------------------------------------------------------------------------
# Propuestas
#
# Nada de aquí toca Gmail. Una propuesta es solo una fila en la base de datos
# esperando a que la usuaria decida. Decidir tampoco escribe en Gmail: encola una
# fila en `gmail_actions`, y quien escribe de verdad es `gmail_actions.ejecutar`,
# a través del único endpoint que lo hace, `POST /actions/execute`.
# ---------------------------------------------------------------------------


def ultima_clasificacion_por_email():
    """
    La clasificación más reciente de cada correo.

    Classification es uno-a-muchos a propósito (guarda histórico), así que
    "la categoría actual" es la última fila por fecha. DISTINCT ON es la
    forma de PostgreSQL de decir "una fila por grupo, la primera según el
    ORDER BY". Es mucho más rápido que una subconsulta con MAX.

    El desempate por `id` NO es decorativo. `created_at` usa func.now(), que en
    PostgreSQL devuelve la hora de INICIO DE LA TRANSACCIÓN, no la del INSERT:
    dos filas escritas en la misma transacción tienen el mismo timestamp al
    microsegundo. Sin desempate, con un empate el orden queda indefinido y
    "la última clasificación" podía salir la primera. El id es creciente y
    resuelve el empate siempre.
    """
    return (
        select(Classification)
        .distinct(Classification.email_id)
        .order_by(
            Classification.email_id,
            Classification.created_at.desc(),
            Classification.id.desc(),
        )
    )


def generar_propuestas(session: Session, limit: int = 100) -> int:
    """
    Crea propuestas pendientes a partir de las clasificaciones. Devuelve
    cuántas creó.

    Dos reglas de idempotencia, y las dos vienen de CLAUDE.md:

    1. Si un correo YA tiene una propuesta decidida (aprobada, rechazada,
       modificada...), no se genera otra. La usuaria ya opinó; volver a
       preguntarle lo mismo sería un error.
    2. Si ya tiene una pendiente, tampoco. Esto además lo garantiza el índice
       único parcial de PostgreSQL, no solo este código.

    Por ahora solo propone CATEGORIZE. Proponer papelera llegará cuando exista
    la ejecución real y se pueda probar de punta a punta.
    """
    con_propuesta = select(ActionProposal.email_id).distinct()

    clasificaciones = (
        session.execute(
            ultima_clasificacion_por_email().where(
                Classification.email_id.not_in(con_propuesta)
            )
        )
        .scalars()
        .all()
    )[:limit]

    for clasificacion in clasificaciones:
        session.add(
            ActionProposal(
                email_id=clasificacion.email_id,
                proposed_action=ProposedAction.CATEGORIZE,
                category=clasificacion.category,
                reason=clasificacion.reasoning,
                confidence=clasificacion.confidence,
                status=ProposalStatus.PENDING,
            )
        )

    if clasificaciones:
        session.add(
            AuditLog(
                event_type="proposals_generated",
                detail={"count": len(clasificaciones)},
            )
        )
    session.commit()

    return len(clasificaciones)


def crear_propuestas_en_blanco(session: Session, limit: int = 50) -> int:
    """
    Crea propuestas SIN categoría, para que la usuaria etiquete desde cero.

    POR QUÉ EXISTE
    --------------
    El dashboard pinta `action_proposals`, no correos. Sin una fila ahí, un
    correo es invisible por mucho que esté en la base. Para etiquetar a mano
    hace falta una propuesta, aunque el modelo no haya opinado.

    `category` a NULL es exactamente eso: "el modelo no dice nada, decides tú".
    No es un hueco a rellenar por un valor por defecto —no lo pongas nunca—,
    es el dato: `category IS NULL` marca para siempre las etiquetas que son
    100 % humanas, sin ninguna propuesta que las haya podido anclar.

    Reutiliza toda la maquinaria que ya existe: los chips, `decidir_propuesta`,
    el audit log y la cola de pendientes funcionan igual. En la pantalla, como
    ningún chip queda marcado como "lo que dijo el modelo", cada clic entra por
    `modify` y guarda la elección en `final_category`.

    Se saltan los correos que están en la papelera: ya se decidió sobre ellos,
    y preguntarlo otra vez es hacer perder el tiempo (ADR 002).
    """
    con_propuesta = select(ActionProposal.email_id).distinct()

    correos = (
        session.execute(
            select(Email)
            .where(
                Email.id.not_in(con_propuesta),
                Email.en_papelera.is_(False),
            )
            .order_by(Email.received_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )

    for correo in correos:
        session.add(
            ActionProposal(
                email_id=correo.id,
                proposed_action=ProposedAction.CATEGORIZE,
                category=None,
                reason=None,
                confidence=None,
                status=ProposalStatus.PENDING,
            )
        )

    if correos:
        session.add(
            AuditLog(
                event_type="blank_proposals_created",
                detail={"count": len(correos)},
            )
        )
    session.commit()

    return len(correos)


def propuestas_pendientes(session: Session, limit: int = 50, offset: int = 0):
    """
    Propuestas sin decidir, de la más reciente a la más antigua.

    Los correos que ya están en la papelera quedan fuera: preguntar por algo
    que la usuaria ya tiró es hacerle perder el tiempo con una decisión que ya
    tomó, aunque la tomara desde Gmail y no desde aquí.

    Y los que ha PEDIDO tirar, también. Las dos condiciones hacen falta porque
    miran cosas distintas (ADR 002): `en_papelera` es el estado actual, que no
    cambia hasta pulsar «Aplicar en Gmail», mientras que la fila pendiente en
    `gmail_actions` es la intención, que existe desde el clic.

    Filtrar solo por el estado dejaba un hueco entre las dos: el correo estaba
    pedido para la papelera y la lista seguía preguntando por él. Como la
    propuesta tampoco se decidía, la página nunca pasaba a los siguientes 20 y
    al recargar salían los mismos.
    """
    pedido_tirar = (
        select(GmailAction.id)
        .where(
            GmailAction.email_id == Email.id,
            GmailAction.action == GmailActionType.MOVE_TO_TRASH,
            GmailAction.status == GmailActionStatus.PENDING,
        )
        .exists()
    )

    return (
        session.execute(
            select(ActionProposal)
            .join(Email)
            .where(
                ActionProposal.status == ProposalStatus.PENDING,
                Email.en_papelera.is_(False),
                ~pedido_tirar,
            )
            .order_by(Email.received_at.desc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )


class PropuestaYaDecidida(Exception):
    """Se intentó decidir una propuesta que ya no está pendiente."""


def decidir_propuesta(
    session: Session,
    proposal_id: int,
    decision: ProposalStatus,
    categoria_elegida: Category | None = None,
    decidido_a_ciegas: bool | None = None,
) -> ActionProposal:
    """
    Registra la decisión de la usuaria sobre una propuesta.

    - APPROVED: se acepta la categoría propuesta. final_category = category.
    - MODIFIED: la usuaria elige otra. final_category = su elección, y
      `category` se conserva intacta para poder saber en qué falló el modelo.
    - REJECTED: no se aplica nada. final_category queda a null.

    `category` NUNCA se sobrescribe. Si al corregir machacáramos la propuesta
    original, perderíamos exactamente la información que hace útil todo esto.

    Solo se puede decidir una vez: una propuesta ya decidida lanza excepción en
    vez de cambiar en silencio. Sin eso, dos pestañas abiertas podrían
    sobrescribirse la una a la otra sin que nadie se entere.
    """
    propuesta = session.get(ActionProposal, proposal_id)
    if propuesta is None:
        raise LookupError(f"No existe la propuesta {proposal_id}")

    if propuesta.status is not ProposalStatus.PENDING:
        raise PropuestaYaDecidida(
            f"La propuesta {proposal_id} ya está en estado "
            f"'{propuesta.status.value}'"
        )

    if decision is ProposalStatus.MODIFIED:
        if categoria_elegida is None:
            raise ValueError("Modificar requiere indicar la categoría elegida")
        propuesta.final_category = categoria_elegida
    elif decision is ProposalStatus.APPROVED:
        propuesta.final_category = propuesta.category

    propuesta.status = decision
    propuesta.decided_at = datetime.now(timezone.utc)
    # None significa "no consta" y se deja como estaba: quien no lo informe no
    # debe poder convertir en anclada una etiqueta que no lo es.
    if decidido_a_ciegas is not None:
        propuesta.decidido_a_ciegas = decidido_a_ciegas

    # Aceptar o corregir una categoría es pedir que se etiquete en Gmail:
    # `categorize` era justo la acción propuesta. Rechazar no encola nada,
    # porque rechazar significa "no apliques nada".
    if propuesta.final_category is not None:
        _encolar_etiqueta(session, propuesta)

    session.add(
        AuditLog(
            action_proposal_id=propuesta.id,
            email_id=propuesta.email_id,
            event_type=f"proposal_{decision.value}",
            detail={
                "propuesta": propuesta.category.value if propuesta.category else None,
                "elegida": (
                    propuesta.final_category.value
                    if propuesta.final_category
                    else None
                ),
                # Sin propuesta del modelo no hay acierto que medir: la
                # etiqueta es 100 % humana. Sin este caso, `None == Category.X`
                # daría False y contaría como fallo del modelo un correo sobre
                # el que el modelo nunca opinó.
                "acierto": (
                    propuesta.category == propuesta.final_category
                    if propuesta.final_category and propuesta.category
                    else None
                ),
                "a_ciegas": propuesta.decidido_a_ciegas,
            },
        )
    )
    session.commit()

    return propuesta


def _encolar_etiqueta(session: Session, propuesta: ActionProposal) -> None:
    """
    Deja pedida la etiqueta que corresponde a la decisión de la usuaria.

    No ejecuta nada: solo escribe una fila `pending`. Entre decidir y que Gmail
    cambie hay un paso más, deliberado, para que se pueda ver qué está a punto
    de pasar antes de que pase.

    Si al rectificar ya había una petición pendiente, se reaprovecha en vez de
    encolar otra: lo que importa es la categoría final, y esa se lee de la
    propuesta en el momento de ejecutar.
    """
    ya = session.execute(
        select(GmailAction).where(
            GmailAction.email_id == propuesta.email_id,
            GmailAction.action == GmailActionType.APPLY_LABEL,
            GmailAction.status == GmailActionStatus.PENDING,
        )
    ).scalar_one_or_none()

    if ya is not None:
        ya.action_proposal_id = propuesta.id
        return

    session.add(
        GmailAction(
            email_id=propuesta.email_id,
            action=GmailActionType.APPLY_LABEL,
            action_proposal_id=propuesta.id,
            status=GmailActionStatus.PENDING,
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
    ya = session.execute(
        select(GmailAction).where(
            GmailAction.email_id == email_id,
            GmailAction.action == accion,
            GmailAction.status == GmailActionStatus.PENDING,
        )
    ).scalar_one_or_none()

    if ya is not None:
        return None

    fila = GmailAction(
        email_id=email_id,
        action=accion,
        action_proposal_id=proposal_id,
        status=GmailActionStatus.PENDING,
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
    pendiente = session.execute(
        select(GmailAction).where(
            GmailAction.email_id == email_id,
            GmailAction.action == GmailActionType.MOVE_TO_TRASH,
            GmailAction.status == GmailActionStatus.PENDING,
        )
    ).scalar_one_or_none()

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


def sincronizar_papelera(session: Session, ids_papelera: set[str]) -> dict:
    """
    Pone al día `Email.en_papelera` con lo que hay ahora mismo en Gmail.

    Va en las DOS direcciones a propósito. Marcar los que se tiraron a mano es
    lo evidente; desmarcar los que se rescataron lo es menos, y sin ello el
    dato se quedaría mintiendo en cuanto la usuaria sacara algo de la papelera.

    No borra ni toca `gmail_actions`: si MailPilot tiró un correo y luego se
    rescató, ese registro sigue siendo cierto —se tiró— y el estado actual lo
    cuenta este campo. Histórico y estado actual son cosas distintas.
    """
    correos = session.execute(select(Email)).scalars().all()
    ahora = datetime.now(timezone.utc)

    marcados = desmarcados = 0
    for correo in correos:
        deberia = correo.gmail_message_id in ids_papelera
        if correo.en_papelera != deberia:
            correo.en_papelera = deberia
            marcados += deberia
            desmarcados += not deberia
        correo.sincronizado_at = ahora

    session.add(
        AuditLog(
            event_type="trash_synced",
            detail={
                "en_papelera_en_gmail": len(ids_papelera),
                "marcados": marcados,
                "rescatados": desmarcados,
            },
        )
    )
    session.commit()

    return {"marcados": marcados, "rescatados": desmarcados}


def emails_en_papelera(session: Session, limit: int = 20, offset: int = 0):
    """Correos que están hoy en la papelera de Gmail, los tirara quien los tirara."""
    return list(
        session.execute(
            select(Email)
            .where(Email.en_papelera.is_(True))
            .order_by(Email.received_at.desc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )


def propuestas_clasificadas(session: Session, limit: int = 20, offset: int = 0):
    """
    Propuestas ya decididas cuyo correo NO está en la papelera.

    Lo tirado se excluye porque tiene su propia pestaña: un correo en la
    papelera ya no es algo que estés organizando. Su clasificación no se borra
    y sigue contando para medir al modelo (ADR 002), simplemente no se lista
    aquí.
    """
    return list(
        session.execute(
            select(ActionProposal)
            .join(Email)
            .where(
                ActionProposal.status != ProposalStatus.PENDING,
                Email.en_papelera.is_(False),
            )
            .order_by(
                ActionProposal.decided_at.desc(),
                ActionProposal.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )


def encolar_etiquetas_atrasadas(session: Session, limit: int = 1000) -> int:
    """
    Encola la etiqueta de las decisiones que se tomaron antes de la Fase 9.

    Cuando la usuaria decidió esas propuestas todavía no existía el eje de
    acciones, así que nadie encoló nada. Sin esto habría que volver a pulsar
    correo por correo algo que ya estaba decidido, que es exactamente lo que
    este proyecto intenta evitar.

    No reencola lo que ya tiene una acción de etiqueta (pendiente, ejecutada o
    fallida): ejecutar dos veces sería inofensivo, pero duplicar filas
    ensuciaría el registro de qué se hizo y cuándo.
    """
    con_accion = select(GmailAction.email_id).where(
        GmailAction.action == GmailActionType.APPLY_LABEL
    )

    propuestas = (
        session.execute(
            select(ActionProposal)
            .where(
                ActionProposal.final_category.is_not(None),
                ActionProposal.email_id.not_in(con_accion),
            )
            .order_by(ActionProposal.id)
            .limit(limit)
        )
        .scalars()
        .all()
    )

    for propuesta in propuestas:
        session.add(
            GmailAction(
                email_id=propuesta.email_id,
                action=GmailActionType.APPLY_LABEL,
                action_proposal_id=propuesta.id,
                status=GmailActionStatus.PENDING,
            )
        )

    if propuestas:
        session.add(
            AuditLog(
                event_type="labels_backfilled",
                detail={"count": len(propuestas)},
            )
        )
    session.commit()

    return len(propuestas)


def decisiones_sin_aplicar(session: Session) -> int:
    """Cuántas decisiones ya tomadas no tienen todavía su etiqueta encolada."""
    con_accion = select(GmailAction.email_id).where(
        GmailAction.action == GmailActionType.APPLY_LABEL
    )
    return session.execute(
        select(func.count())
        .select_from(ActionProposal)
        .where(
            ActionProposal.final_category.is_not(None),
            ActionProposal.email_id.not_in(con_accion),
        )
    ).scalar_one()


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
    ya_pedida = session.execute(
        select(GmailAction).where(
            GmailAction.email_id == email_id,
            GmailAction.action == GmailActionType.RESTORE_FROM_TRASH,
            GmailAction.status == GmailActionStatus.PENDING,
        )
    ).scalar_one_or_none()
    if ya_pedida is not None:
        return False

    decidida = session.execute(
        select(ActionProposal).where(
            ActionProposal.email_id == email_id,
            ActionProposal.final_category.is_not(None),
        )
    ).scalars().first()

    if decidida is not None:
        ya_etiquetado = session.execute(
            select(GmailAction).where(
                GmailAction.email_id == email_id,
                GmailAction.action == GmailActionType.APPLY_LABEL,
                GmailAction.status == GmailActionStatus.EXECUTED,
            )
        ).scalar_one_or_none()

        if ya_etiquetado is None:
            encolar_accion(
                session, email_id, GmailActionType.APPLY_LABEL, decidida.id
            )

    encolar_accion(session, email_id, GmailActionType.RESTORE_FROM_TRASH)
    return True


def acciones_pendientes(session: Session, limit: int = 50) -> list[GmailAction]:
    """Acciones pedidas y todavía sin ejecutar, en el orden en que se pidieron."""
    return list(
        session.execute(
            select(GmailAction)
            .where(GmailAction.status == GmailActionStatus.PENDING)
            .order_by(GmailAction.id)
            .limit(limit)
        )
        .scalars()
        .all()
    )


def contar_acciones(session: Session) -> dict:
    """Cuántas acciones hay en cada estado, para la cabecera del dashboard."""
    filas = session.execute(
        select(GmailAction.status, func.count()).group_by(GmailAction.status)
    ).all()
    conteo = {estado: total for estado, total in filas}

    # Los fallos se avisan hasta que la usuaria descarta el correo. La fila
    # `failed` no se toca nunca (es histórico), así que sin este filtro el aviso
    # se quedaría en la pantalla para siempre.
    descartados = select(ActionProposal.email_id).where(
        ActionProposal.status == ProposalStatus.REJECTED
    )
    fallos = session.execute(
        select(GmailAction.email_id, GmailAction.detail)
        .where(GmailAction.status == GmailActionStatus.FAILED)
        .where(GmailAction.email_id.not_in(descartados))
    ).all()

    # Un 404 significa que el correo ya no existe en Gmail, normalmente porque
    # lleva más de 30 días en la papelera. Se cuenta aparte porque tiene una
    # salida clara (descartarlo) y los demás fallos no.
    no_existen = [
        email_id
        for email_id, detalle in fallos
        if "HttpError 404" in (detalle or {}).get("error", "")
    ]

    return {
        "pendientes": conteo.get(GmailActionStatus.PENDING, 0),
        "ejecutadas": conteo.get(GmailActionStatus.EXECUTED, 0),
        "ya_no_existen": len(set(no_existen)),
        "fallidas": len(fallos) - len(no_existen),
    }


def propuestas_decididas(session: Session, limit: int = 20, offset: int = 0):
    """Propuestas ya decididas, de la decisión más reciente a la más antigua."""
    return list(
        session.execute(
            select(ActionProposal)
            .where(ActionProposal.status != ProposalStatus.PENDING)
            .order_by(
                ActionProposal.decided_at.desc(),
                ActionProposal.id.desc(),   # desempate, igual que en las clasificaciones
            )
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )


class PropuestaNoDecidida(Exception):
    """Se intentó rectificar una propuesta que todavía está pendiente."""


def rectificar_decision(
    session: Session,
    proposal_id: int,
    categoria_elegida: Category | None,
) -> ActionProposal:
    """
    Cambia una decisión YA TOMADA. Para cuando el clic fue el equivocado.

    Es un camino distinto de `decidir_propuesta` a propósito, no una versión
    relajada. Aquella se niega a decidir dos veces (409) para que dos pestañas
    abiertas no se pisen en silencio; esto es lo contrario: alguien vuelve a
    propósito sobre algo que ya miró. Mezclar las dos cosas convertiría el 409
    en papel mojado.

    `category` sigue sin tocarse NUNCA: es lo que dijo el modelo y es el dato
    que permite medirlo. Lo que cambia es `final_category`, y el estado se
    recalcula solo: coincide con el modelo -> aprobada; no coincide ->
    modificada; sin categoría -> rechazada.

    Cada rectificación deja su propia entrada en el audit log con el valor
    anterior. Eso importa más de lo que parece: los números de evaluación salen
    de estas filas, así que sin el registro, rectificar hoy haría irreproducible
    una medición de ayer.
    """
    propuesta = session.get(ActionProposal, proposal_id)
    if propuesta is None:
        raise LookupError(f"No existe la propuesta {proposal_id}")

    if propuesta.status is ProposalStatus.PENDING:
        raise PropuestaNoDecidida(
            f"La propuesta {proposal_id} está pendiente: decídela primero"
        )

    anterior = propuesta.final_category

    if categoria_elegida is None:
        propuesta.final_category = None
        propuesta.status = ProposalStatus.REJECTED
    else:
        propuesta.final_category = categoria_elegida
        propuesta.status = (
            ProposalStatus.APPROVED
            if categoria_elegida == propuesta.category
            else ProposalStatus.MODIFIED
        )

    propuesta.decided_at = datetime.now(timezone.utc)

    # Rectificar cambia la etiqueta que hay que poner en Gmail. Si ya se aplicó
    # la anterior, `aplicar_etiqueta` quita las demás MailPilot/* al poner esta,
    # así que el correo no acaba con dos.
    if propuesta.final_category is not None:
        _encolar_etiqueta(session, propuesta)

    session.add(
        AuditLog(
            action_proposal_id=propuesta.id,
            email_id=propuesta.email_id,
            event_type="proposal_rectified",
            detail={
                "propuesta": propuesta.category.value if propuesta.category else None,
                "antes": anterior.value if anterior else None,
                "ahora": (
                    propuesta.final_category.value
                    if propuesta.final_category
                    else None
                ),
            },
        )
    )
    session.commit()

    return propuesta


def estadisticas(session: Session) -> dict:
    """
    Resumen de lo decidido hasta ahora, para la cabecera del dashboard.

    `acierto` es el porcentaje de veces que la usuaria aceptó lo que propuso el
    modelo, contando solo aprobadas y corregidas: las rechazadas no dicen si la
    categoría era buena o mala, así que no entran en el cálculo.

    Ojo con este número: NO es comparable con el 73,8 % de la Fase 6. Aquel se
    midió sobre correos elegidos al azar; este sale de los correos que a la
    usuaria le apeteció revisar, que no son una muestra representativa. Sirve
    para ver la tendencia, no para presumir.
    """
    filas = session.execute(
        select(ActionProposal.status, func.count())
        .group_by(ActionProposal.status)
    ).all()

    conteo = {estado: total for estado, total in filas}

    aprobadas = conteo.get(ProposalStatus.APPROVED, 0)
    corregidas = conteo.get(ProposalStatus.MODIFIED, 0)
    decididas_con_categoria = aprobadas + corregidas

    return {
        "pendientes": conteo.get(ProposalStatus.PENDING, 0),
        "aprobadas": aprobadas,
        "corregidas": corregidas,
        "rechazadas": conteo.get(ProposalStatus.REJECTED, 0),
        "acierto": (
            aprobadas / decididas_con_categoria if decididas_con_categoria else None
        ),
    }


def correcciones(session: Session) -> list[ActionProposal]:
    """
    Propuestas donde la usuaria eligió algo distinto a lo que dijo el modelo.

    Es la consulta que da valor a todo esto: son etiquetas correctas
    conseguidas con uso real, sin etiquetar nada a mano. Alimentan el conjunto
    de evaluación y señalan qué categorías conviene afinar.
    """
    return list(
        session.execute(
            select(ActionProposal)
            .where(ActionProposal.status == ProposalStatus.MODIFIED)
            .order_by(ActionProposal.decided_at.desc())
        )
        .scalars()
        .all()
    )
