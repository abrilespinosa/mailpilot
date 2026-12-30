"""
Guardar correos y sus clasificaciones en la base de datos.

Es el principio del recorrido: gmail.py trae los correos y este módulo los
guarda. No sabe hablar con Gmail, y gmail.py no sabe hablar con PostgreSQL.

Lo que viene después está en proposals.py (qué decide la usuaria) y en
gmail_queue.py (qué hay que cambiar en Gmail).
"""

from dataclasses import asdict
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from mailpilot.gmail import EmailData
from mailpilot.models import AuditLog, Category, Classification, Email


def _count_emails(session: Session) -> int:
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
    rows = [asdict(email) for email in emails]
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
    new = _count_emails(session) - before
    updated = len(rows) - new

    session.add(
        AuditLog(
            event_type="emails_ingested",
            detail={
                "requested": len(rows),
                "inserted": new,
                "updated": updated,
            },
        )
    )
    session.commit()

    return (new, updated)


def unknown_ids(session: Session, ids: list[str]) -> set[str]:
    """De estos ids de Gmail, los que todavía no están guardados."""
    known = session.scalars(
        select(Email.gmail_message_id).where(Email.gmail_message_id.in_(ids))
    )
    return set(ids) - set(known)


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
    anterior. Eso deja histórico para comparar modelos.

    Hoy la web no clasifica con ningún modelo: esto espera al mío.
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
# La papelera de Gmail, vista desde aquí
# ---------------------------------------------------------------------------


def sync_trashed(session: Session, trash_ids: set[str]) -> dict:
    """
    Pone al día `Email.en_papelera` con lo que hay ahora mismo en Gmail.

    Va en las DOS direcciones a propósito. Marcar los que se tiraron a mano es
    lo evidente; desmarcar los que se rescataron lo es menos, y sin ello el
    dato se quedaría mintiendo en cuanto la usuaria sacara algo de la papelera.

    No borra ni toca `gmail_actions`: si MailPilot tiró un correo y luego se
    rescató, ese registro sigue siendo cierto —se tiró— y el estado actual lo
    cuenta este campo. Histórico y estado actual son cosas distintas.
    """
    now = datetime.now(timezone.utc)
    marked = restored = 0

    for email in session.scalars(select(Email)):
        is_trashed = email.gmail_message_id in trash_ids
        if is_trashed and not email.en_papelera:
            marked += 1
        if email.en_papelera and not is_trashed:
            restored += 1
        email.en_papelera = is_trashed
        email.sincronizado_at = now

    session.add(
        AuditLog(
            event_type="trash_synced",
            detail={
                "en_papelera_en_gmail": len(trash_ids),
                "marcados": marked,
                "rescatados": restored,
            },
        )
    )
    session.commit()

    return {"marked": marked, "restored": restored}


def trashed_emails(session: Session, limit: int = 20, offset: int = 0) -> list[Email]:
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


def count_trashed(session: Session) -> int:
    """Cuántos correos hay en la papelera en total, para paginar."""
    return session.scalar(
        select(func.count()).select_from(Email).where(Email.en_papelera)
    )
