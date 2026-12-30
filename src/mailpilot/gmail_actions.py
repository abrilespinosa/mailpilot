"""
El ÚNICO módulo que escribe en Gmail.

Todo lo que MailPilot puede hacerle a tu cuenta está aquí, y son tres cosas:
etiquetar (que además archiva), mover a la papelera y sacar de la papelera.
Ningún otro módulo debe llamar a la API de escritura;
`tests/test_gmail_limits.py` lo comprueba rastreando el código fuente.

LO QUE NO HACE, Y POR QUÉ IMPORTA
---------------------------------
- **No envía correo.** `gmail.modify` lo permitiría: esa garantía no la impone
  Google, la impone este módulo más el test que lo vigila. Ver ADR 003.
- **No borra permanentemente.** Eso sí lo impide Google: `messages.delete`
  exige el scope `https://mail.google.com/`, que no pedimos.
- **No toca tus etiquetas.** Solo puede quitar las diez suyas e INBOX, que es
  la lista blanca cerrada `REMOVABLE_LABELS`. Nunca las tuyas, nunca UNREAD, nunca
  STARRED. Y no borra ninguna etiqueta de la cuenta, solo las despega de un
  mensaje.
- **Archiva al clasificar** (ADR 004): quitar INBOX es lo que en Gmail
  significa archivar. Ni borra ni mueve nada, y volver a añadir INBOX lo
  deshace.
- **No decide nada.** Ejecuta filas de `gmail_actions` que existen porque
  alguien las pidió. Este módulo no sabe clasificar ni le pregunta al modelo.

IDEMPOTENCIA
------------
Entre "Gmail ya lo hizo" y "PostgreSQL se enteró" no hay transacción posible:
son dos sistemas. Si el proceso muere en medio, la fila se queda en `pending` y
la acción ya está hecha.

La defensa no es evitar ese hueco, es que repetir no duela. Añadir una etiqueta
que ya está es un no-op en Gmail, y mandar a la papelera algo que ya está en la
papelera, también. Así que reintentar una acción `pending` siempre es seguro.
"""

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from mailpilot.models import (
    AuditLog,
    Category,
    GmailAction,
    GmailActionStatus,
    GmailActionType,
)

# Cómo se llaman las etiquetas EN GMAIL.
#
# Con tildes y mayúscula, porque las vas a ver a diario en la barra lateral.
# En la base de datos el enum sigue siendo `tramites` sin tilde: los
# identificadores internos y lo que se le enseña a una persona son cosas
# distintas, y mezclarlas obliga a poner tildes en el código.
#
# Hubo una versión anterior con prefijo (`MailPilot/tramites`) que se descartó
# a petición de la usuaria. El prefijo servía para saber qué etiquetas eran
# nuestras; ahora ese papel lo hace este diccionario, que es un conjunto igual
# de cerrado porque sale del enum `Category`.
GMAIL_LABEL_NAMES = {
    Category.PERSONAL: "Personal",
    Category.SEGURIDAD: "Seguridad",
    Category.TRAMITES: "Trámites",
    Category.COMPRAS: "Compras",
    Category.EMPLEO: "Empleo",
    Category.BOLETINES: "Boletines",
    Category.SOCIAL: "Social",
    Category.AVISOS: "Avisos",
    Category.PROMOCIONES: "Promociones",
    Category.OTROS: "Otros",
}

# OJO: la etiqueta `Trabajo` que ya existe en la cuenta de Gmail se queda
# huérfana al renombrar la categoría a `empleo` (ADR 006). No se borra desde
# aquí a propósito: MailPilot no borra etiquetas de nadie, ni las suyas. Hay
# que quitarla a mano desde Gmail cuando ya no queden correos con ella.

# El conjunto de etiquetas que MailPilot considera SUYAS. Es lo único que
# `removeLabelIds` puede llegar a contener: ver `apply_label`.
OUR_LABELS = frozenset(GMAIL_LABEL_NAMES.values())

# Archivar en Gmail es exactamente esto: quitar INBOX. El correo no se borra
# ni se mueve, sigue en Todos y sigue con su etiqueta.
INBOX = "INBOX"

# La lista blanca COMPLETA de lo que se puede quitar de un mensaje. Es una
# frontera de seguridad, no una comodidad: ampliarla es darle a MailPilot
# permiso para deshacer algo que hiciste tú.
#
# Lo que NO está aquí, y por qué:
#   UNREAD   quitarlo marcaría como leído lo que no has leído
#   STARRED  quitarlo borraría tus destacados
#   las tuyas   son tuyas
REMOVABLE_LABELS = OUR_LABELS | {INBOX}


def label_name(category: Category) -> str:
    return GMAIL_LABEL_NAMES[category]


# Códigos HTTP que significan "vuelve a intentarlo", no "esto está mal".
#
#   429  vas demasiado rápido (Gmail limita por usuario y por segundo)
#   5xx  se ha caído algo de su lado
#
# Un 404 (el correo ya no existe) o un 403 de permisos NO están aquí: repetir
# eso mil veces daría el mismo resultado.
TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})

# Cuántas veces se reintenta algo pasajero antes de rendirse. Sin tope, un
# correo que siempre falla bloquearía la cola para siempre.
MAX_ATTEMPTS = 5


class TransientError(Exception):
    """Gmail dijo 'ahora no'. La acción se queda pendiente y se reintenta."""


def _is_transient(error: Exception) -> bool:
    """
    Decide si merece la pena reintentar.

    Tratar todos los errores igual era el bug: procesar 2.000 correos son más
    de 3.000 llamadas, Gmail devuelve 429 en cuanto aprietas, y cada uno mataba
    la acción para siempre sin forma de recuperarla.

    Los errores de red (sin `status`) cuentan como pasajeros: un corte de wifi
    no dice nada sobre si la acción era válida.
    """
    response = getattr(error, "resp", None)
    status_code = getattr(response, "status", None)

    if status_code is None:
        return isinstance(error, (TimeoutError, ConnectionError, OSError))

    return int(status_code) in TRANSIENT_STATUSES


# ---------------------------------------------------------------------------
# Operaciones sobre Gmail. Ninguna toca la base de datos.
# ---------------------------------------------------------------------------


def existing_labels(service) -> dict[str, str]:
    """Devuelve {nombre: id} de todas las etiquetas de la cuenta."""
    response = service.users().labels().list(userId="me").execute()
    return {label["name"]: label["id"] for label in response.get("labels", [])}


def ensure_label(service, name: str, cache: dict[str, str] | None = None) -> str:
    """
    Devuelve el id de la etiqueta, creándola si no existe.

    El `cache` evita pedir la lista de etiquetas una vez por correo: al
    procesar cien acciones seguidas, sin él serían cien llamadas idénticas.
    """
    if cache is None:
        cache = existing_labels(service)

    if name in cache:
        return cache[name]

    created = (
        service.users()
        .labels()
        .create(
            userId="me",
            body={
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            },
        )
        .execute()
    )
    cache[name] = created["id"]
    return created["id"]


def apply_label(
    service,
    gmail_message_id: str,
    label_id: str,
    cache: dict[str, str],
    archive: bool = True,
) -> None:
    """
    Deja el mensaje con UNA etiqueta de MailPilot y fuera de Recibidos.

    Quita las demás etiquetas nuestras porque las decisiones cambian: si
    clasificas un correo como `promociones` y luego lo corriges a `trabajo`,
    sin quitar la primera acabarían las dos y la etiqueta dejaría de
    significar nada.

    Y quita INBOX, que en Gmail es exactamente lo que significa archivar. Es
    el motivo del proyecto: la bandeja de entrada se queda con lo que aún no
    has mirado. El correo no se borra —sigue en Todos, sigue buscable y sigue
    con su etiqueta—, y volver a añadir INBOX lo deshace.

    LA REGLA QUE NO SE PUEDE ROMPER
    -------------------------------
    `removeLabelIds` solo puede contener etiquetas de `REMOVABLE_LABELS`: las diez
    nuestras e INBOX. Nunca las de la usuaria, nunca UNREAD (marcaría como
    leído lo que no has leído), nunca STARRED (borraría tus destacados).

    Antes esa regla era un comentario y la lista la construía quien llamaba.
    Ahora se construye AQUÍ, filtrando el catálogo de etiquetas contra el
    conjunto cerrado: por construcción no hay forma de colar nada más.

    Añadir una etiqueta que ya está, o quitar una que no está, no hace nada en
    Gmail. Reintentar siempre es seguro.
    """
    to_remove = [
        id_
        for name, id_ in cache.items()
        if name in OUR_LABELS and id_ != label_id
    ]
    if archive:
        to_remove.append(INBOX)

    body: dict[str, list[str]] = {"addLabelIds": [label_id]}
    if to_remove:
        body["removeLabelIds"] = to_remove

    service.users().messages().modify(
        userId="me", id=gmail_message_id, body=body
    ).execute()


def restore_from_trash(service, gmail_message_id: str, return_to_inbox: bool) -> None:
    """
    Saca un mensaje de la papelera. La única acción que no quita nada.

    `untrash` solo borra la etiqueta TRASH. NO devuelve el correo a Recibidos,
    porque Gmail le quitó INBOX al tirarlo: sin más, el correo saldría de la
    papelera pero quedaría archivado, y buscarlo sería un misterio.

    Por eso `return_to_inbox` se decide fuera, mirando si el correo TENÍA
    INBOX antes de que lo tiraran (lo sabemos: está en `raw_labels`). Así
    recuperar un correo archivado no lo desarchiva de propina, que sería hacer
    más de lo que nadie pidió.
    """
    service.users().messages().untrash(userId="me", id=gmail_message_id).execute()

    if return_to_inbox:
        service.users().messages().modify(
            userId="me", id=gmail_message_id, body={"addLabelIds": ["INBOX"]}
        ).execute()


def move_to_trash(service, gmail_message_id: str) -> None:
    """
    Mueve un mensaje a la papelera de Gmail. Reversible 30 días.

    Es la ÚNICA acción destructiva del proyecto. El borrado permanente
    (`messages.delete`) no se implementa y además sería imposible: exige el
    scope completo, que no pedimos. Ver ADR 003.
    """
    service.users().messages().trash(userId="me", id=gmail_message_id).execute()


# ---------------------------------------------------------------------------
# Ejecutar una acción pedida
# ---------------------------------------------------------------------------


def execute_action(session: Session, service, gmail_action: GmailAction, cache=None) -> GmailAction:
    """
    Ejecuta una acción pendiente y registra qué pasó.

    Un fallo NUNCA se traga en silencio: la fila queda en `failed` con el error
    guardado en `detail`, y el audit log recoge las dos cosas. Si algo saliera
    mal a las tres de la mañana, la base de datos tiene que poder contarlo.

    Reejecutar una acción ya ejecutada no vuelve a llamar a Gmail: cortamos
    aquí en vez de fiarnos solo de la idempotencia de la API.
    """
    if gmail_action.status is not GmailActionStatus.PENDING:
        return gmail_action

    try:
        detail = _run_in_gmail(service, gmail_action, cache)
    except Exception as error:
        return _record_failure(session, gmail_action, error)

    gmail_action.status = GmailActionStatus.EXECUTED
    gmail_action.detail = detail
    gmail_action.executed_at = datetime.now(timezone.utc)
    _log_execution(session, gmail_action, "gmail_action_executed")
    session.commit()

    return gmail_action


def _run_in_gmail(service, gmail_action: GmailAction, cache: dict[str, str] | None) -> dict:
    """
    Llama a Gmail según el tipo de acción y devuelve qué se hizo.

    Es el único sitio que decide qué llamada corresponde a cada acción. Si
    Gmail falla, la excepción sube tal cual y la trata `execute_action`.
    """
    email = gmail_action.email

    if gmail_action.action is GmailActionType.APPLY_LABEL:
        name = label_name(_category_to_apply(gmail_action))
        if cache is None:
            cache = existing_labels(service)
        label_id = ensure_label(service, name, cache)
        apply_label(service, email.gmail_message_id, label_id, cache)
        # `archivado` se escribe en el audit log a propósito: el valor del
        # enum se llama `apply_label` y no dice que además saque el correo
        # de Recibidos. Auditar no debería depender de leerse el código.
        return {"etiqueta": name, "archivado": True}

    if gmail_action.action is GmailActionType.RESTORE_FROM_TRASH:
        # Solo vuelve a Recibidos si estaba ahí antes de que lo tiraran.
        # `raw_labels` es la foto de justo antes: un correo tirado
        # desaparece de la ingestión, así que nunca se sobrescribió.
        was_in_inbox = "INBOX" in (email.raw_labels or [])
        restore_from_trash(service, email.gmail_message_id, was_in_inbox)
        email.en_papelera = False
        return {"recuperado": True, "a_recibidos": was_in_inbox}

    move_to_trash(service, email.gmail_message_id)
    # El estado actual se marca aquí mismo para que la pestaña de
    # papelera lo refleje sin esperar a una sincronización.
    email.en_papelera = True
    return {"papelera": True, "reversible_dias": 30}


def _record_failure(
    session: Session, gmail_action: GmailAction, error: Exception
) -> GmailAction:
    """
    Decide si el fallo es pasajero o definitivo, y lo deja escrito.

    PASAJERO: la fila se queda PENDING y se reintenta sola en la siguiente
    tanda. Antes todo error acababa en `failed`, así que un simple 429
    —garantizado al mandar miles de acciones— mataba la acción para siempre y
    solo se arreglaba a mano en SQL.
    """
    description = f"{type(error).__name__}: {error}"
    gmail_action.intentos += 1

    if _is_transient(error) and gmail_action.intentos < MAX_ATTEMPTS:
        gmail_action.detail = {
            "ultimo_error": description,
            "intentos": gmail_action.intentos,
            "pasajero": True,
        }
        _log_execution(session, gmail_action, "gmail_action_reintentable")
        session.commit()
        # Se avisa hacia arriba para que la tanda pare en vez de seguir
        # dándole a Gmail, que es lo que convierte un 429 en veinte.
        raise TransientError(description) from error

    gmail_action.status = GmailActionStatus.FAILED
    gmail_action.detail = {"error": description, "intentos": gmail_action.intentos}
    _log_execution(session, gmail_action, "gmail_action_failed")
    session.commit()
    return gmail_action


def _log_execution(session: Session, gmail_action: GmailAction, event: str) -> None:
    """Apunta en el audit log lo que acaba de pasar con esta acción."""
    session.add(
        AuditLog(
            email_id=gmail_action.email_id,
            action_proposal_id=gmail_action.action_proposal_id,
            event_type=event,
            detail={"accion": gmail_action.action.value, **gmail_action.detail},
        )
    )


def _category_to_apply(gmail_action: GmailAction) -> Category:
    """
    Qué etiqueta poner: la que decidió la usuaria, nunca la que dijo el modelo.

    `final_category` es su decisión y `category` es la propuesta de la IA. Usar
    la segunda haría que MailPilot etiquetara en Gmail algo que ella había
    corregido, que es exactamente lo que el proyecto promete no hacer.
    """
    proposal = gmail_action.proposal
    if proposal is None or proposal.final_category is None:
        raise ValueError(
            f"La acción {gmail_action.id} no tiene una categoría decidida por la usuaria"
        )
    return proposal.final_category
