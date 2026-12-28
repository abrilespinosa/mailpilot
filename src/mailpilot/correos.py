"""
Guardar correos y sus clasificaciones en la base de datos.

Es el principio del recorrido: gmail.py trae los correos y este módulo los
guarda. No sabe hablar con Gmail, y gmail.py no sabe hablar con PostgreSQL.

Lo que viene después está en propuestas.py (qué decide la usuaria) y en
cola_gmail.py (qué hay que cambiar en Gmail).
"""

from dataclasses import asdict
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from mailpilot.gmail import EmailData
from mailpilot.models import AuditLog, Category, Classification, Email


def _contar_correos(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Email))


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

    # Los campos de EmailData se llaman igual que las columnas de la tabla.
    filas = [asdict(email) for email in emails]
    antes = _contar_correos(session)

    orden = insert(Email).values(filas)
    orden = orden.on_conflict_do_update(
        index_elements=[Email.gmail_message_id],
        set_={
            # `excluded` es la fila que se intentaba insertar. Es vocabulario
            # de PostgreSQL, no de SQLAlchemy.
            "raw_labels": orden.excluded.raw_labels,
            "snippet": orden.excluded.snippet,
        },
    )
    session.execute(orden)

    # Contar antes y después es suficiente aquí porque la ingestión corre en
    # un solo proceso. Si algún día hubiera ingestiones concurrentes, este
    # cálculo dejaría de ser fiable.
    nuevos = _contar_correos(session) - antes
    actualizados = len(filas) - nuevos

    session.add(
        AuditLog(
            event_type="emails_ingested",
            detail={
                "requested": len(filas),
                "inserted": nuevos,
                "updated": actualizados,
            },
        )
    )
    session.commit()

    return (nuevos, actualizados)


def emails_sin_clasificar(session: Session, limit: int = 50) -> list[Email]:
    """
    Correos que todavía no tiene ninguna clasificación.

    Permite reejecutar la clasificación sin volver a pagar el coste de los
    correos ya procesados: un modelo de 8B tarda segundos por correo.
    """
    ya_clasificados = select(Classification.email_id)

    return list(
        session.scalars(
            select(Email)
            .where(Email.id.not_in(ya_clasificados))
            .order_by(Email.received_at.desc())
            .limit(limit)
        )
    )


def save_classification(
    session: Session,
    email_id: int,
    category: Category,
    confidence: float,
    reasoning: str,
    model_used: str,
) -> Classification:
    """
    Guarda una clasificación. Siempre INSERT, nunca UPDATE.

    Reclasificar un correo añade una fila nueva en vez de sobrescribir la
    anterior. Eso deja histórico para comparar modelos y prompts en la Fase 6.
    """
    clasificacion = Classification(
        email_id=email_id,
        category=category,
        confidence=confidence,
        reasoning=reasoning,
        model_used=model_used,
    )
    session.add(clasificacion)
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

    return clasificacion


# ---------------------------------------------------------------------------
# La papelera de Gmail, vista desde aquí
# ---------------------------------------------------------------------------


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
    ahora = datetime.now(timezone.utc)
    marcados = rescatados = 0

    for correo in session.scalars(select(Email)):
        esta_en_papelera = correo.gmail_message_id in ids_papelera
        if esta_en_papelera and not correo.en_papelera:
            marcados += 1
        if correo.en_papelera and not esta_en_papelera:
            rescatados += 1
        correo.en_papelera = esta_en_papelera
        correo.sincronizado_at = ahora

    session.add(
        AuditLog(
            event_type="trash_synced",
            detail={
                "en_papelera_en_gmail": len(ids_papelera),
                "marcados": marcados,
                "rescatados": rescatados,
            },
        )
    )
    session.commit()

    return {"marcados": marcados, "rescatados": rescatados}


def emails_en_papelera(session: Session, limit: int = 20, offset: int = 0) -> list[Email]:
    """Correos que están hoy en la papelera de Gmail, los tirara quien los tirara."""
    return list(
        session.scalars(
            select(Email)
            .where(Email.en_papelera)
            .order_by(Email.received_at.desc())
            .limit(limit)
            .offset(offset)
        )
    )


def contar_en_papelera(session: Session) -> int:
    """Cuántos correos hay en la papelera en total, para paginar."""
    return session.scalar(
        select(func.count()).select_from(Email).where(Email.en_papelera)
    )
