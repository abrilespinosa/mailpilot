"""
Tests del sistema de propuestas.

Aquí se prueba el principio central del proyecto: la IA propone, la usuaria
decide, y queda registro de en qué se equivocó el modelo.
"""

import pytest
from sqlalchemy import select

from mailpilot.models import (
    ActionProposal,
    AuditLog,
    Category,
    Email,
    ProposalStatus,
    ProposedAction,
)
from mailpilot.emails import save_classification, upsert_emails
from mailpilot.proposals import (
    ProposalNotDecided,
    ProposalAlreadyDecided,
    decide_proposal,
    generate_proposals,
    pending_proposals,
    rectify_decision,
)
from tests.test_emails import make_email

pytestmark = pytest.mark.db


def prepare(session, message_id="a", category=Category.PROMOCIONES, confidence=0.9):
    """Deja un correo clasificado y listo para generarle una propuesta."""
    upsert_emails(session, [make_email(message_id)])
    email = session.execute(
        select(Email).where(Email.gmail_message_id == message_id)
    ).scalar_one()

    save_classification(
        session,
        email_id=email.id,
        category=category,
        confidence=confidence,
        reasoning="porque sí",
        model_used="qwen3:8b",
    )
    return email


# ---------------------------------------------------------------------------
# Generación
# ---------------------------------------------------------------------------


def test_genera_una_propuesta_por_correo_clasificado(session):
    prepare(session)

    assert generate_proposals(session) == 1

    proposal = session.execute(select(ActionProposal)).scalar_one()
    assert proposal.status is ProposalStatus.PENDING
    assert proposal.category is Category.PROMOCIONES
    assert proposal.proposed_action is ProposedAction.CATEGORIZE
    assert proposal.final_category is None
    assert proposal.decided_at is None


def test_por_ahora_nunca_propone_papelera(session):
    """
    Decisión explícita: solo se proponen categorías.

    Proponer mover a papelera llega cuando exista la ejecución real (Fase 9) y
    se pueda probar de punta a punta. Si alguien lo adelanta, este test avisa.
    """
    prepare(session)
    generate_proposals(session)

    proposals = session.execute(select(ActionProposal)).scalars().all()
    assert all(p.proposed_action is ProposedAction.CATEGORIZE for p in proposals)


def test_no_genera_dos_veces_para_el_mismo_correo(session):
    prepare(session)

    assert generate_proposals(session) == 1
    assert generate_proposals(session) == 0


def test_no_reabre_lo_que_la_usuaria_ya_decidio(session):
    """
    Regla de CLAUDE.md: si un correo ya tiene una propuesta decidida,
    reprocesarlo NO debe generar una nueva.

    Sin esto, volver a clasificar le preguntaría otra vez a la usuaria algo
    sobre lo que ya opinó.
    """
    email = prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()
    decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    # Llega una clasificación nueva del mismo correo, p. ej. con otro modelo
    save_classification(
        session,
        email_id=email.id,
        category=Category.AVISOS,
        confidence=0.8,
        reasoning="otro modelo",
        model_used="llama3.1:8b",
    )

    assert generate_proposals(session) == 0


def test_usa_la_clasificacion_mas_reciente(session):
    """
    Classification guarda histórico, así que "la categoría actual" es la última
    por fecha. Si se cogiera la primera, reclasificar no serviría de nada.
    """
    email = prepare(session, category=Category.PROMOCIONES)
    save_classification(
        session,
        email_id=email.id,
        category=Category.EMPLEO,
        confidence=0.95,
        reasoning="mejor prompt",
        model_used="qwen3:8b",
    )

    generate_proposals(session)

    proposal = session.execute(select(ActionProposal)).scalar_one()
    assert proposal.category is Category.EMPLEO


# ---------------------------------------------------------------------------
# Decidir
# ---------------------------------------------------------------------------


def test_aprobar_copia_la_categoria_propuesta(session):
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decided = decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    assert decided.status is ProposalStatus.APPROVED
    assert decided.final_category is Category.PROMOCIONES
    assert decided.decided_at is not None


def test_modificar_conserva_lo_que_dijo_el_modelo(session):
    """
    EL TEST CENTRAL DE LA FASE 7.

    Al corregir, `category` sigue siendo lo que propuso la IA y `final_category`
    lo que eligió la usuaria. Si al corregir se machacara `category`, se
    perdería la única forma de saber en qué se equivoca el clasificador.
    """
    prepare(session, category=Category.PROMOCIONES)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decided = decide_proposal(
        session, proposal.id, ProposalStatus.MODIFIED, Category.EMPLEO
    )

    assert decided.category is Category.PROMOCIONES     # lo que dijo la IA
    assert decided.final_category is Category.EMPLEO   # lo que dijo la usuaria
    assert decided.status is ProposalStatus.MODIFIED


def test_rechazar_no_aplica_ninguna_categoria(session):
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decided = decide_proposal(session, proposal.id, ProposalStatus.REJECTED)

    assert decided.status is ProposalStatus.REJECTED
    assert decided.final_category is None


def test_modificar_sin_categoria_es_un_error(session):
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    with pytest.raises(ValueError):
        decide_proposal(session, proposal.id, ProposalStatus.MODIFIED)


def test_no_se_puede_decidir_dos_veces(session):
    """
    Con dos pestañas abiertas, la segunda no debe pisar la decisión de la
    primera en silencio. Falla de forma ruidosa.
    """
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()
    decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    with pytest.raises(ProposalAlreadyDecided):
        decide_proposal(session, proposal.id, ProposalStatus.REJECTED)


def test_propuesta_inexistente(session):
    with pytest.raises(LookupError):
        decide_proposal(session, 99999, ProposalStatus.APPROVED)


# ---------------------------------------------------------------------------
# Pendientes
# ---------------------------------------------------------------------------


def test_las_decididas_desaparecen_de_pendientes(session):
    prepare(session, "a")
    prepare(session, "b")
    generate_proposals(session)
    assert len(pending_proposals(session)) == 2

    first = pending_proposals(session)[0]
    decide_proposal(session, first.id, ProposalStatus.APPROVED)

    assert len(pending_proposals(session)) == 1


# ---------------------------------------------------------------------------
# Auditoría
# ---------------------------------------------------------------------------


def test_cada_decision_queda_registrada(session):
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decide_proposal(
        session,
        proposal.id,
        ProposalStatus.MODIFIED,
        Category.EMPLEO,
        decidido_a_ciegas=True,
    )

    log_entries = (
        session.execute(
            select(AuditLog).where(AuditLog.event_type == "proposal_modified")
        )
        .scalars()
        .all()
    )

    assert len(log_entries) == 1
    # El detalle se compara ENTERO a propósito: añadir un campo al audit log
    # tiene que romper este test y obligar a mirarlo. Es lo que pasó al añadir
    # `blind`, que era justo la intención.
    assert log_entries[0].detail == {
        "propuesta": "promociones",
        "elegida": "empleo",
        "acierto": False,
        "a_ciegas": True,
    }
    assert log_entries[0].action_proposal_id == proposal.id


def test_el_audit_log_marca_los_aciertos(session):
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    log_entry = (
        session.execute(
            select(AuditLog).where(AuditLog.event_type == "proposal_approved")
        )
        .scalars()
        .one()
    )
    assert log_entry.detail["acierto"] is True


def test_nada_de_esto_toca_gmail(session):
    """
    Recordatorio explícito: decidir una propuesta solo escribe en la base de
    datos. La ejecución contra Gmail llega en la Fase 9, y el scope de OAuth
    sigue siendo gmail.readonly, así que hoy sería imposible aunque se quisiera.
    """
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decided = decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    # No hay estado EXECUTED: aprobar no ejecuta.
    assert decided.status is ProposalStatus.APPROVED
    assert decided.status is not ProposalStatus.EXECUTED


# ---------------------------------------------------------------------------
# Rectificar: volver sobre una decisión ya tomada
# ---------------------------------------------------------------------------


def test_rectificar_cambia_la_eleccion_sin_tocar_lo_que_dijo_el_modelo(session):
    """
    El caso de uso real: clic equivocado.

    Aunque la decisión cambie tres veces, `category` sigue siendo lo que
    propuso la IA. Es el dato con el que se la mide y no se pierde nunca.
    """
    prepare(session, category=Category.PROMOCIONES)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()
    decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    rectified = rectify_decision(session, proposal.id, Category.EMPLEO)

    assert rectified.category is Category.PROMOCIONES     # intacto
    assert rectified.final_category is Category.EMPLEO
    assert rectified.status is ProposalStatus.MODIFIED    # ya no coincide


def test_rectificar_hacia_la_categoria_del_modelo_vuelve_a_aprobada(session):
    """El estado se recalcula solo: si acaba coincidiendo, es una aprobación."""
    prepare(session, category=Category.PROMOCIONES)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()
    decide_proposal(session, proposal.id, ProposalStatus.MODIFIED, Category.EMPLEO)

    rectified = rectify_decision(session, proposal.id, Category.PROMOCIONES)

    assert rectified.status is ProposalStatus.APPROVED
    assert rectified.final_category is Category.PROMOCIONES


def test_rectificar_sin_categoria_descarta(session):
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()
    decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    rectified = rectify_decision(session, proposal.id, None)

    assert rectified.status is ProposalStatus.REJECTED
    assert rectified.final_category is None


def test_no_se_rectifica_lo_que_aun_no_se_ha_decidido(session):
    """
    Rectificar es para volver sobre algo ya mirado. Una propuesta pendiente se
    decide por el camino normal; si se pudieran hacer las dos cosas, el 409 que
    protege de dos pestañas abiertas dejaría de servir para nada.
    """
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    with pytest.raises(ProposalNotDecided):
        rectify_decision(session, proposal.id, Category.EMPLEO)


def test_rectificar_algo_inexistente(session):
    with pytest.raises(LookupError):
        rectify_decision(session, 99999, Category.EMPLEO)


def test_cada_rectificacion_deja_rastro_con_el_valor_anterior(session):
    """
    Sin esto, rectificar hoy haría irreproducible una medición de ayer: los
    números de evaluación salen de estas filas. El audit log guarda de qué a
    qué se cambió, así que siempre se puede reconstruir.
    """
    prepare(session, category=Category.PROMOCIONES)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()
    decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    rectify_decision(session, proposal.id, Category.AVISOS)

    log_entry = session.execute(
        select(AuditLog).where(AuditLog.event_type == "proposal_rectified")
    ).scalars().one()

    assert log_entry.detail == {
        "propuesta": "promociones",   # lo que dijo el modelo
        "antes": "promociones",       # lo que habías elegido
        "ahora": "avisos",            # lo que eliges ahora
    }


# ---------------------------------------------------------------------------
# Procedencia de las etiquetas: ¿se decidió a ciegas?
# ---------------------------------------------------------------------------


def test_el_modo_ciego_queda_registrado(session):
    """
    Sin este dato, un montón de etiquetas mezcladas es indistinguible de un
    montón de etiquetas buenas. Es lo que obligó a resetear el conjunto entero:
    había 371 etiquetas y ninguna forma de saber cuáles valían para entrenar.
    """
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decided = decide_proposal(
        session,
        proposal.id,
        ProposalStatus.MODIFIED,
        Category.EMPLEO,
        decidido_a_ciegas=True,
    )

    assert decided.decidido_a_ciegas is True


def test_aprobar_tambien_registra_el_modo(session):
    """
    Aprobar es una etiqueta igual que corregir. Si solo se registrara al
    corregir, la mitad del conjunto se quedaría sin procedencia.
    """
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decided = decide_proposal(
        session, proposal.id, ProposalStatus.APPROVED, decidido_a_ciegas=False
    )

    assert decided.decidido_a_ciegas is False


def test_no_informar_el_modo_no_lo_inventa(session):
    """
    NULL significa "no consta", y es distinto de False ("se vio la propuesta").

    Quien no informe el campo no debe poder marcar como anclada una etiqueta
    que no lo es: eso descartaría datos buenos para siempre.
    """
    prepare(session)
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    decided = decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    assert decided.decidido_a_ciegas is None


def test_una_propuesta_en_blanco_no_cuenta_como_fallo_del_modelo(session):
    """
    Las propuestas del reseteo llevan `category` a NULL: el modelo no opinó,
    etiqueta la usuaria desde cero.

    Sin tratar ese caso, `None == Category.X` da False y el audit log contaría
    como error del modelo un correo sobre el que nunca dijo nada.
    """
    email = prepare(session)
    session.add(
        ActionProposal(
            email_id=email.id,
            proposed_action=ProposedAction.CATEGORIZE,
            category=None,
            status=ProposalStatus.PENDING,
        )
    )
    session.commit()
    proposal = session.execute(
        select(ActionProposal).where(ActionProposal.category.is_(None))
    ).scalar_one()

    decide_proposal(
        session,
        proposal.id,
        ProposalStatus.MODIFIED,
        Category.PERSONAL,
        decidido_a_ciegas=True,
    )

    log_entry = (
        session.execute(
            select(AuditLog).where(AuditLog.action_proposal_id == proposal.id)
        )
        .scalars()
        .one()
    )

    assert log_entry.detail["acierto"] is None
    assert log_entry.detail["a_ciegas"] is True
