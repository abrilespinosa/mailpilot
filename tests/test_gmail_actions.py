"""
Tests del único módulo que escribe en Gmail.

Ninguno llama a Gmail de verdad. Los dobles de `fakes.py` no tienen `send()`
ni `delete()` a propósito: si el código intentara usarlos, el test reventaría
con AttributeError en vez de pasar en silencio.
"""

import pytest
from sqlalchemy import select

from mailpilot import gmail_actions
from mailpilot.models import (
    ActionProposal,
    AuditLog,
    Category,
    Email,
    GmailAction,
    GmailActionStatus,
    GmailActionType,
    ProposalStatus,
)
from mailpilot.gmail_queue import cancel_trash_request
from mailpilot.emails import save_classification, upsert_emails
from mailpilot.proposals import decide_proposal, generate_proposals
from tests.fakes import FakeLabels, FakeWritableMessages, FakeWritableService
from tests.test_emails import make_email

pytestmark = pytest.mark.db


@pytest.fixture
def service():
    return FakeWritableService(FakeWritableMessages(), FakeLabels())


def prepare_decided(session, category=Category.PROMOCIONES, chosen=None):
    """Un correo clasificado, con propuesta ya decidida por la usuaria."""
    upsert_emails(session, [make_email("a")])
    email = session.execute(select(Email)).scalar_one()
    save_classification(
        session,
        email_id=email.id,
        category=category,
        confidence=0.9,
        reasoning="porque sí",
        model_used="qwen3:8b",
    )
    generate_proposals(session)
    proposal = session.execute(select(ActionProposal)).scalar_one()

    if chosen and chosen != category:
        decide_proposal(session, proposal.id, ProposalStatus.MODIFIED, chosen)
    else:
        decide_proposal(session, proposal.id, ProposalStatus.APPROVED)

    return email, proposal


def queue(session, email, action, proposal=None):
    """
    Devuelve la acción pendiente de ese tipo, creándola si no la hay.

    Decidir una propuesta YA encola su `apply_label`, así que en ese caso aquí
    solo hay que recogerla. Crear otra chocaría con el índice único parcial,
    que es justo lo que debe pasar.
    """
    already = session.execute(
        select(GmailAction).where(
            GmailAction.email_id == email.id,
            GmailAction.action == action,
            GmailAction.status == GmailActionStatus.PENDING,
        )
    ).scalar_one_or_none()
    if already is not None:
        return already

    row = GmailAction(
        email_id=email.id,
        action=action,
        action_proposal_id=proposal.id if proposal else None,
    )
    session.add(row)
    session.commit()
    return row


# ---------------------------------------------------------------------------
# Etiquetar
# ---------------------------------------------------------------------------


def test_las_etiquetas_se_llaman_como_las_ve_la_usuaria(session, service):
    """
    En Gmail se llaman "Trámites", con tilde y mayúscula, no `tramites`.

    El enum interno sigue sin tildes: los identificadores del código y lo
    que lee una persona son cosas distintas.
    """
    email, proposal = prepare_decided(session)
    action = queue(session, email, GmailActionType.APPLY_LABEL, proposal)

    gmail_actions.execute_action(session, service, action)

    assert service.labels().create_calls[0]["body"]["name"] == "Promociones"
    assert action.detail == {"etiqueta": "Promociones", "archivado": True}


def test_no_recrea_una_etiqueta_que_ya_existe(session):
    email, proposal = prepare_decided(session)
    action = queue(session, email, GmailActionType.APPLY_LABEL, proposal)
    service = FakeWritableService(
        FakeWritableMessages(), FakeLabels({"Promociones": "Label_7"})
    )

    gmail_actions.execute_action(session, service, action)

    assert service.labels().create_calls == []
    assert service.messages().modify_calls[0]["body"] == {
        "addLabelIds": ["Label_7"],
        "removeLabelIds": ["INBOX"],   # archivar, ADR 004
    }


def test_nunca_quita_una_etiqueta_que_no_sea_suya(session):
    """
    LA REGLA QUE NO SE PUEDE ROMPER.

    MailPilot puede quitar sus propias etiquetas —las diez del enum— porque
    las decisiones cambian y un correo no puede acabar con dos. Lo que no puede
    tocar es nada más: ni las etiquetas de la usuaria ni las de Gmail.

    Al quitar el prefijo `MailPilot/`, el criterio de "cuáles son nuestras"
    pasó a ser este conjunto cerrado. Si se ampliara sin pensar, MailPilot
    podría empezar a quitar etiquetas ajenas.

    INBOX se quita a propósito desde el ADR 004: archivar es el motivo del
    proyecto. Lo que sigue siendo intocable es todo lo demás, y en concreto
    UNREAD y STARRED, que se colarían con un descuido al construir la lista.
    """
    email, proposal = prepare_decided(session)
    action = queue(session, email, GmailActionType.APPLY_LABEL, proposal)
    service = FakeWritableService(
        FakeWritableMessages(),
        FakeLabels({
            "Empleo": "Label_mp1",       # nuestra, sobra -> se quita
            "Promociones": "Label_mp2",   # nuestra, es la que toca
            "Universidad": "Label_suya",  # SUYA
            "INBOX": "INBOX",             # archivar: se quita (ADR 004)
            "STARRED": "STARRED",
            "UNREAD": "UNREAD",
        }),
    )

    gmail_actions.execute_action(session, service, action)

    body = service.messages().modify_calls[0]["body"]
    assert body["addLabelIds"] == ["Label_mp2"]
    assert set(body["removeLabelIds"]) == {"Label_mp1", "INBOX"}
    for untouchable in ("Label_suya", "STARRED", "UNREAD"):
        assert untouchable not in body["removeLabelIds"]


def test_lo_quitable_es_un_conjunto_cerrado():
    """
    La lista blanca completa, escrita una vez y fijada aquí.

    Es la frontera que decide qué puede deshacer MailPilot de lo que hiciste
    tú. Ampliarla tiene que costar un cambio visible en un test, igual que
    ampliar el enum de acciones.
    """
    assert gmail_actions.REMOVABLE_LABELS == {
        "Personal", "Seguridad", "Trámites", "Compras", "Empleo",
        "Boletines", "Social", "Avisos", "Promociones", "Otros",
        "INBOX",
    }
    for never in ("UNREAD", "STARRED", "IMPORTANT", "SPAM", "TRASH", "SENT"):
        assert never not in gmail_actions.REMOVABLE_LABELS


def test_clasificar_saca_el_correo_de_recibidos(session, service):
    """
    ADR 004, y el motivo por el que existe el proyecto.

    La bandeja de entrada tiene que quedarse con lo que aún no has mirado. Si
    clasificar dejara el correo en Recibidos, MailPilot solo añadiría etiquetas
    a un montón que sigue creciendo.

    Archivar NO borra: el correo sigue en Todos, sigue buscable y sigue con su
    etiqueta en la barra lateral. Volver a añadir INBOX lo deshace.
    """
    email, proposal = prepare_decided(session)
    action = queue(session, email, GmailActionType.APPLY_LABEL, proposal)

    gmail_actions.execute_action(session, service, action)

    assert "INBOX" in service.messages().modify_calls[0]["body"]["removeLabelIds"]
    assert action.detail["archivado"] is True


def test_etiqueta_lo_que_eligio_la_usuaria_no_lo_que_dijo_la_ia(session, service):
    """
    EL TEST CENTRAL DE LA FASE 9.

    El modelo dijo `promociones` y la usuaria lo corrigió a `trabajo`. En Gmail
    tiene que aparecer `trabajo`. Etiquetar con la propuesta de la IA sería
    ejecutar algo que la usuaria había rechazado, que es justo lo que el
    proyecto promete no hacer.
    """
    email, proposal = prepare_decided(
        session, category=Category.PROMOCIONES, chosen=Category.EMPLEO
    )
    action = queue(session, email, GmailActionType.APPLY_LABEL, proposal)

    gmail_actions.execute_action(session, service, action)

    assert action.detail["etiqueta"] == "Empleo"


def test_no_etiqueta_si_la_usuaria_no_ha_decidido(session, service):
    """Sin decisión humana no hay etiqueta: la acción falla, no adivina."""
    upsert_emails(session, [make_email("a")])
    email = session.execute(select(Email)).scalar_one()
    action = queue(session, email, GmailActionType.APPLY_LABEL)

    gmail_actions.execute_action(session, service, action)

    assert action.status is GmailActionStatus.FAILED
    assert "ValueError" in action.detail["error"]
    assert service.messages().modify_calls == []


# ---------------------------------------------------------------------------
# Papelera
# ---------------------------------------------------------------------------


def test_mover_a_papelera_usa_trash_no_delete(session, service):
    """
    `messages.trash` es reversible 30 días. `messages.delete` no existe en este
    proyecto y además sería imposible: exige un scope que no pedimos.
    """
    email, _ = prepare_decided(session)
    action = queue(session, email, GmailActionType.MOVE_TO_TRASH)

    gmail_actions.execute_action(session, service, action)

    assert service.messages().trash_calls[0]["id"] == email.gmail_message_id
    assert action.status is GmailActionStatus.EXECUTED
    assert action.detail["reversible_dias"] == 30


def test_la_papelera_no_necesita_propuesta(session, service):
    """
    Tirar y clasificar son ejes independientes (ADR 002). Mover a la papelera
    lo pide la usuaria directamente, sin que la IA haya propuesto nada.
    """
    upsert_emails(session, [make_email("a")])
    email = session.execute(select(Email)).scalar_one()
    action = queue(session, email, GmailActionType.MOVE_TO_TRASH)

    gmail_actions.execute_action(session, service, action)

    assert action.status is GmailActionStatus.EXECUTED


# ---------------------------------------------------------------------------
# Fallos
# ---------------------------------------------------------------------------


def test_un_fallo_de_gmail_no_se_traga_en_silencio(session):
    email, proposal = prepare_decided(session)
    action = queue(session, email, GmailActionType.APPLY_LABEL, proposal)
    service = FakeWritableService(
        FakeWritableMessages(fail_with=RuntimeError("503 Service Unavailable")),
        FakeLabels({"Promociones": "Label_1"}),
    )

    gmail_actions.execute_action(session, service, action)

    assert action.status is GmailActionStatus.FAILED
    assert "503" in action.detail["error"]

    log_entry = session.execute(
        select(AuditLog).where(AuditLog.event_type == "gmail_action_failed")
    ).scalars().one()
    assert log_entry.detail["accion"] == "apply_label"


def test_no_reejecuta_lo_ya_ejecutado(session, service):
    """
    Corta antes de llamar a Gmail en vez de fiarse solo de que la API sea
    idempotente. Una llamada que no se hace no puede fallar.
    """
    email, _ = prepare_decided(session)
    action = queue(session, email, GmailActionType.MOVE_TO_TRASH)

    gmail_actions.execute_action(session, service, action)
    gmail_actions.execute_action(session, service, action)

    assert len(service.messages().trash_calls) == 1


def test_cada_ejecucion_queda_en_el_audit_log(session, service):
    email, proposal = prepare_decided(session)
    action = queue(session, email, GmailActionType.APPLY_LABEL, proposal)

    gmail_actions.execute_action(session, service, action)

    log_entry = session.execute(
        select(AuditLog).where(AuditLog.event_type == "gmail_action_executed")
    ).scalars().one()
    # `archivado` está aquí a propósito: el nombre del enum no dice que además
    # se saque el correo de Recibidos, así que lo dice el registro.
    assert log_entry.detail == {
        "accion": "apply_label",
        "etiqueta": "Promociones",
        "archivado": True,
    }
    assert log_entry.email_id == email.id


# ---------------------------------------------------------------------------
# Lo que el módulo NO expone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("forbidden", ["enviar", "send", "borrar", "delete", "responder"])
def test_el_modulo_no_expone_funciones_de_envio_ni_borrado(forbidden):
    """
    La superficie pública es la garantía: si no existe la función, nadie la
    llama por error desde otro módulo.
    """
    public = [n for n in dir(gmail_actions) if not n.startswith("_")]
    assert not [n for n in public if forbidden in n.lower()]


# ---------------------------------------------------------------------------
# El flujo entero, de punta a punta
# ---------------------------------------------------------------------------


def test_de_la_decision_a_gmail(session, service):
    """
    EL TEST QUE RESUME LA FASE 9.

    La IA dice `promociones`, la usuaria corrige a `trabajo` y además lo tira.
    Al final, en Gmail: etiqueta `MailPilot/trabajo` y el mensaje en la
    papelera. Y en la base de datos, todo el rastro de por qué.
    """
    email, proposal = prepare_decided(
        session, category=Category.PROMOCIONES, chosen=Category.EMPLEO
    )
    from mailpilot.gmail_queue import queue_action

    # Aprobar/corregir ya encoló la etiqueta; la papelera la pide ella aparte.
    queue_action(session, email.id, GmailActionType.MOVE_TO_TRASH)

    from mailpilot.gmail_queue import pending_actions

    pending = pending_actions(session)
    assert len(pending) == 2

    for action in pending:
        gmail_actions.execute_action(session, service, action)

    assert service.labels().create_calls[0]["body"]["name"] == "Empleo"
    assert service.messages().trash_calls[0]["id"] == email.gmail_message_id
    assert all(a.status is GmailActionStatus.EXECUTED for a in pending)

    # Lo tirado NO desaparece del cálculo del acierto: sigue siendo una
    # corrección del modelo, esté en la papelera o no (ADR 002).
    assert proposal.status is ProposalStatus.MODIFIED


def test_tirar_un_correo_no_cambia_las_estadisticas_de_acierto(session, service):
    """
    EL CANARIO DEL ADR 002.

    Si algún día hay que tocar `decision_stats()` para tener en cuenta lo tirado,
    es que los dos ejes se han mezclado. Aquí se comprueba que tirar un correo
    deja el acierto exactamente igual.
    """
    from mailpilot.gmail_queue import queue_action
    from mailpilot.proposals import decision_stats

    email, _ = prepare_decided(session)
    before = decision_stats(session)

    action = queue(session, email, GmailActionType.MOVE_TO_TRASH)
    gmail_actions.execute_action(session, service, action)

    assert decision_stats(session) == before


# ---------------------------------------------------------------------------
# Recuperar de la papelera
# ---------------------------------------------------------------------------


def test_recuperar_saca_de_la_papelera(session, service):
    email, _ = prepare_decided(session)
    email.en_papelera = True
    session.commit()
    action = queue(session, email, GmailActionType.RESTORE_FROM_TRASH)

    gmail_actions.execute_action(session, service, action)

    assert service.messages().untrash_calls[0]["id"] == email.gmail_message_id
    assert email.en_papelera is False
    assert action.detail["recuperado"] is True


def test_recuperar_devuelve_a_recibidos_solo_si_estaba_ahi(session, service):
    """
    `untrash` únicamente quita la etiqueta TRASH: NO devuelve el correo a
    Recibidos, porque Gmail le quitó INBOX al tirarlo. Sin añadirlo, el correo
    saldría de la papelera y quedaría archivado, imposible de encontrar.

    Se mira `raw_labels`, que es la foto de justo antes: un correo tirado
    desaparece de la ingestión, así que ese campo nunca se sobrescribió.
    """
    email, _ = prepare_decided(session)          # make_email trae INBOX
    email.en_papelera = True
    session.commit()
    action = queue(session, email, GmailActionType.RESTORE_FROM_TRASH)

    gmail_actions.execute_action(session, service, action)

    assert service.messages().modify_calls[-1]["body"] == {"addLabelIds": ["INBOX"]}
    assert action.detail["a_recibidos"] is True


def test_recuperar_algo_archivado_no_lo_desarchiva(session, service):
    """Hacer más de lo que se pidió también es un error."""
    upsert_emails(session, [make_email("a", raw_labels=["CATEGORY_PROMOTIONS"])])
    email = session.execute(select(Email)).scalar_one()
    email.en_papelera = True
    session.commit()
    action = queue(session, email, GmailActionType.RESTORE_FROM_TRASH)

    gmail_actions.execute_action(session, service, action)

    assert service.messages().untrash_calls
    assert service.messages().modify_calls == []
    assert action.detail["a_recibidos"] is False


def test_recuperar_devuelve_tambien_su_categoria(session, service):
    """
    Lo que pidió la usuaria: al recuperar, el correo vuelve CON su categoría.

    Importa sobre todo en lo que se tiró a mano en Gmail antes de que se
    aplicara la etiqueta: sin esto reaparecería sin clasificar, aunque la
    decisión llevara semanas guardada.
    """
    from mailpilot.gmail_queue import pending_actions, queue_restore

    email, proposal = prepare_decided(
        session, category=Category.PROMOCIONES, chosen=Category.EMPLEO
    )
    # Se tiró antes de aplicar nada: la etiqueta pendiente se descarta.
    for a in session.execute(select(GmailAction)).scalars().all():
        session.delete(a)
    email.en_papelera = True
    session.commit()

    assert queue_restore(session, email.id) is True

    kinds = {a.action for a in pending_actions(session)}
    assert kinds == {
        GmailActionType.RESTORE_FROM_TRASH,
        GmailActionType.APPLY_LABEL,
    }

    for action in pending_actions(session):
        gmail_actions.execute_action(session, service, action)

    assert email.en_papelera is False
    assert service.labels().create_calls[0]["body"]["name"] == "Empleo"


def test_recuperar_deja_el_correo_en_recibidos_pese_a_que_etiquetar_archiva(
    session, service
):
    """
    EL ORDEN DE LA COLA, que es lo que hace que "recuperar" signifique algo.

    Desde el ADR 004 `apply_label` archiva. Recuperar encola las dos acciones,
    así que si la etiqueta se ejecutara la última, el correo saldría de la
    papelera y desaparecería de Recibidos en la misma tanda: el gesto de la
    usuaria quedaría deshecho por un efecto secundario.

    Se ejecutan por `id`, así que la etiqueta va PRIMERO y la recuperación
    después. El gesto más reciente es el que manda.
    """
    from mailpilot.gmail_queue import pending_actions, queue_restore

    email, proposal = prepare_decided(session)
    for a in session.execute(select(GmailAction)).scalars().all():
        session.delete(a)
    email.en_papelera = True
    email.raw_labels = ["INBOX", "TRASH"]   # estaba en Recibidos al tirarlo
    session.commit()

    assert queue_restore(session, email.id) is True

    statement = [a.action for a in pending_actions(session)]
    assert statement == [
        GmailActionType.APPLY_LABEL,
        GmailActionType.RESTORE_FROM_TRASH,
    ]

    for action in pending_actions(session):
        gmail_actions.execute_action(session, service, action)

    # La última llamada a modify es la que deja el correo como queda, y tiene
    # que ser la que devuelve INBOX.
    assert service.messages().modify_calls[-1]["body"] == {"addLabelIds": ["INBOX"]}
    assert email.en_papelera is False


def test_pedir_recuperacion_dos_veces_no_duplica(session):
    from mailpilot.gmail_queue import queue_restore

    email, _ = prepare_decided(session)
    email.en_papelera = True
    session.commit()

    assert queue_restore(session, email.id) is True
    assert queue_restore(session, email.id) is False


# ---------------------------------------------------------------------------
# Deshacer la papelera antes de que ocurra
# ---------------------------------------------------------------------------


def _email_with_trash_request(session):
    """Deja un correo con una petición de papelera pendiente."""
    upsert_emails(session, [make_email("t1")])
    email = session.execute(
        select(Email).where(Email.gmail_message_id == "t1")
    ).scalar_one()

    session.add(
        GmailAction(
            email_id=email.id,
            action=GmailActionType.MOVE_TO_TRASH,
            status=GmailActionStatus.PENDING,
        )
    )
    session.commit()
    return email


def test_cancelar_retira_la_peticion_de_papelera(session):
    email = _email_with_trash_request(session)

    assert cancel_trash_request(session, email.id) is True

    quedan = (
        session.execute(
            select(GmailAction).where(
                GmailAction.email_id == email.id,
                GmailAction.action == GmailActionType.MOVE_TO_TRASH,
            )
        )
        .scalars()
        .all()
    )
    assert quedan == []


def test_cancelar_lo_que_no_estaba_pedido_no_es_un_error(session):
    """Un segundo clic no debe reventar: la pantalla y la base acaban igual."""
    upsert_emails(session, [make_email("t2")])
    email = session.execute(
        select(Email).where(Email.gmail_message_id == "t2")
    ).scalar_one()

    assert cancel_trash_request(session, email.id) is False


def test_cancelar_NO_borra_una_papelera_YA_EJECUTADA(session):
    """
    EL TEST QUE IMPORTA.

    Una acción ejecutada es historia y no se reescribe. Si cancelar borrara una
    fila `executed`, la base diría que ese correo nunca se tiró —cuando sí se
    tiró— y `en_papelera` se quedaría sin nada que lo explique.

    Para un correo que YA está en la papelera el camino es `queue_restore`,
    que sí habla con Gmail. Son dos cosas distintas y este test las separa.
    """
    upsert_emails(session, [make_email("t3")])
    email = session.execute(
        select(Email).where(Email.gmail_message_id == "t3")
    ).scalar_one()

    session.add(
        GmailAction(
            email_id=email.id,
            action=GmailActionType.MOVE_TO_TRASH,
            status=GmailActionStatus.EXECUTED,
        )
    )
    session.commit()

    assert cancel_trash_request(session, email.id) is False

    still_there = session.execute(
        select(GmailAction).where(GmailAction.email_id == email.id)
    ).scalar_one()
    assert still_there.status is GmailActionStatus.EXECUTED
