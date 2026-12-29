"""
Propuestas: qué categoría se propone para cada correo y qué decide la usuaria.

Nada de aquí toca Gmail. Una propuesta es solo una fila en la base de datos
esperando a que la usuaria decida. Decidir tampoco escribe en Gmail: deja
pedida la etiqueta en la cola (gmail_queue.py), y quien escribe de verdad es
`gmail_actions.ejecutar`, a través de un único endpoint: `POST /actions/execute`.
"""

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mailpilot.gmail_queue import encolar_etiqueta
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


# ---------------------------------------------------------------------------
# Crear propuestas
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

    Hoy la web no clasifica con ningún modelo: esto espera al mío.

    Por ahora solo propone CATEGORIZE. Proponer papelera llegará cuando exista
    la ejecución real y se pueda probar de punta a punta.
    """
    con_propuesta = select(ActionProposal.email_id)

    clasificaciones = session.scalars(
        ultima_clasificacion_por_email()
        .where(Classification.email_id.not_in(con_propuesta))
        .limit(limit)
    )
    propuestas = [
        ActionProposal(
            email_id=clasificacion.email_id,
            proposed_action=ProposedAction.CATEGORIZE,
            category=clasificacion.category,
            reason=clasificacion.reasoning,
            confidence=clasificacion.confidence,
        )
        for clasificacion in clasificaciones
    ]
    return _guardar_propuestas(session, propuestas, "proposals_generated")


def crear_propuestas_en_blanco(
    session: Session, limit: int = 50, solo: set[str] | None = None
) -> int:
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

    `solo` limita la búsqueda a esos ids de Gmail. Lo usa «Cargar correos» para
    preparar los recién llegados sin sacar a la lista los que están apartados.

    Reutiliza toda la maquinaria que ya existe: los chips, `decidir_propuesta`,
    el audit log y la cola de pendientes funcionan igual. En la pantalla, como
    ningún chip queda marcado como "lo que dijo el modelo", cada clic entra por
    `modify` y guarda la elección en `final_category`.

    Se saltan los correos que están en la papelera: ya se decidió sobre ellos,
    y preguntarlo otra vez es hacer perder el tiempo (ADR 002).
    """
    con_propuesta = select(ActionProposal.email_id)

    consulta = select(Email).where(Email.id.not_in(con_propuesta), ~Email.en_papelera)
    if solo is not None:
        consulta = consulta.where(Email.gmail_message_id.in_(solo))

    correos = session.scalars(
        consulta.order_by(Email.received_at.desc()).limit(limit)
    )
    propuestas = [
        ActionProposal(
            email_id=correo.id,
            proposed_action=ProposedAction.CATEGORIZE,
            category=None,
        )
        for correo in correos
    ]
    return _guardar_propuestas(session, propuestas, "blank_proposals_created")


def _guardar_propuestas(
    session: Session, propuestas: list[ActionProposal], evento: str
) -> int:
    """Guarda las propuestas nuevas, lo apunta en el audit log y las cuenta."""
    session.add_all(propuestas)
    if propuestas:
        session.add(AuditLog(event_type=evento, detail={"count": len(propuestas)}))
    session.commit()

    return len(propuestas)


# ---------------------------------------------------------------------------
# Listar propuestas
# ---------------------------------------------------------------------------


def propuestas_pendientes(
    session: Session, limit: int | None = 50, offset: int = 0
) -> list[ActionProposal]:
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
    pedidos_tirar = select(GmailAction.email_id).where(
        GmailAction.action == GmailActionType.MOVE_TO_TRASH,
        GmailAction.status == GmailActionStatus.PENDING,
    )

    return list(
        session.scalars(
            select(ActionProposal)
            .join(Email)
            .where(
                ActionProposal.status == ProposalStatus.PENDING,
                ~Email.en_papelera,
                Email.id.not_in(pedidos_tirar),
            )
            .order_by(Email.received_at.desc())
            .limit(limit)
            .offset(offset)
        )
    )


# Decididas cuyo correo NO está en la papelera. Lo usan la lista y su total,
# para que los dos cuenten exactamente lo mismo.
ES_CLASIFICADA = (ActionProposal.status != ProposalStatus.PENDING, ~Email.en_papelera)


def propuestas_clasificadas(
    session: Session, limit: int = 20, offset: int = 0
) -> list[ActionProposal]:
    """
    Propuestas ya decididas cuyo correo NO está en la papelera.

    Lo tirado se excluye porque tiene su propia pestaña: un correo en la
    papelera ya no es algo que estés organizando. Su clasificación no se borra
    y sigue contando para medir al modelo (ADR 002), simplemente no se lista
    aquí.
    """
    return list(
        session.scalars(
            select(ActionProposal)
            .join(Email)
            .where(*ES_CLASIFICADA)
            .order_by(ActionProposal.decided_at.desc(), ActionProposal.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )


def contar_clasificadas(session: Session) -> int:
    """Cuántas propuestas clasificadas hay en total, para paginar."""
    return session.scalar(
        select(func.count())
        .select_from(ActionProposal)
        .join(Email)
        .where(*ES_CLASIFICADA)
    )


# ---------------------------------------------------------------------------
# Decidir y rectificar
# ---------------------------------------------------------------------------


class PropuestaYaDecidida(Exception):
    """Se intentó decidir una propuesta que ya no está pendiente."""


class PropuestaNoDecidida(Exception):
    """Se intentó rectificar una propuesta que todavía está pendiente."""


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
    propuesta = _buscar(session, proposal_id)

    if propuesta.status is not ProposalStatus.PENDING:
        raise PropuestaYaDecidida(
            f"La propuesta {proposal_id} ya está en estado "
            f"'{propuesta.status.value}'"
        )

    if decision is ProposalStatus.MODIFIED and categoria_elegida is None:
        raise ValueError("Modificar requiere indicar la categoría elegida")

    if decision is ProposalStatus.APPROVED:
        final = propuesta.category
    elif decision is ProposalStatus.MODIFIED:
        final = categoria_elegida
    else:
        final = None

    _aplicar_decision(session, propuesta, decision, final)

    # None significa "no consta" y se deja como estaba: quien no lo informe no
    # debe poder convertir en anclada una etiqueta que no lo es.
    if decidido_a_ciegas is not None:
        propuesta.decidido_a_ciegas = decidido_a_ciegas

    # Sin propuesta del modelo no hay acierto que medir: la etiqueta es 100 %
    # humana. Sin este caso, `None == Category.X` daría False y contaría como
    # fallo del modelo un correo sobre el que el modelo nunca opinó.
    acierto = None
    if propuesta.category and final:
        acierto = propuesta.category == final

    session.add(
        AuditLog(
            action_proposal_id=propuesta.id,
            email_id=propuesta.email_id,
            event_type=f"proposal_{decision.value}",
            detail={
                "propuesta": propuesta.category,
                "elegida": final,
                "acierto": acierto,
                "a_ciegas": propuesta.decidido_a_ciegas,
            },
        )
    )
    session.commit()

    return propuesta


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
    propuesta = _buscar(session, proposal_id)

    if propuesta.status is ProposalStatus.PENDING:
        raise PropuestaNoDecidida(
            f"La propuesta {proposal_id} está pendiente: decídela primero"
        )

    if categoria_elegida is None:
        estado = ProposalStatus.REJECTED
    elif categoria_elegida == propuesta.category:
        estado = ProposalStatus.APPROVED
    else:
        estado = ProposalStatus.MODIFIED

    anterior = propuesta.final_category
    _aplicar_decision(session, propuesta, estado, categoria_elegida)

    session.add(
        AuditLog(
            action_proposal_id=propuesta.id,
            email_id=propuesta.email_id,
            event_type="proposal_rectified",
            detail={
                "propuesta": propuesta.category,
                "antes": anterior,
                "ahora": categoria_elegida,
            },
        )
    )
    session.commit()

    return propuesta


def _buscar(session: Session, proposal_id: int) -> ActionProposal:
    propuesta = session.get(ActionProposal, proposal_id)
    if propuesta is None:
        raise LookupError(f"No existe la propuesta {proposal_id}")
    return propuesta


def _aplicar_decision(
    session: Session,
    propuesta: ActionProposal,
    estado: ProposalStatus,
    final: Category | None,
) -> None:
    """
    Lo que tienen en común decidir y rectificar: apuntar la decisión y pedir la
    etiqueta. No hace commit; lo hace quien llama, junto con su audit log.
    """
    propuesta.status = estado
    propuesta.final_category = final
    propuesta.decided_at = datetime.now(timezone.utc)

    # Aceptar o corregir una categoría es pedir que se etiquete en Gmail:
    # `categorize` era justo la acción propuesta. Rechazar no encola nada,
    # porque rechazar significa "no apliques nada".
    #
    # Al rectificar, si ya se aplicó la etiqueta anterior, `aplicar_etiqueta`
    # la quita al poner esta, así que el correo no acaba con dos.
    if final is not None:
        encolar_etiqueta(session, propuesta)


# ---------------------------------------------------------------------------
# Contar
# ---------------------------------------------------------------------------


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
    conteo = dict(
        session.execute(
            select(ActionProposal.status, func.count()).group_by(ActionProposal.status)
        ).all()
    )
    aprobadas = conteo.get(ProposalStatus.APPROVED, 0)
    corregidas = conteo.get(ProposalStatus.MODIFIED, 0)
    con_categoria = aprobadas + corregidas

    return {
        "aprobadas": aprobadas,
        "corregidas": corregidas,
        "rechazadas": conteo.get(ProposalStatus.REJECTED, 0),
        "acierto": aprobadas / con_categoria if con_categoria else None,
    }
