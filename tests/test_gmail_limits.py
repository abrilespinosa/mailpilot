"""
Los límites de lo que MailPilot puede hacerle a Gmail.

Estos tests no comprueban que algo funcione: comprueban que algo NO EXISTE.
Son la clase de test que se escribe una vez y protege durante años, porque
avisan cuando alguien —yo dentro de seis meses, o cualquiera— añade una
capacidad que se decidió no tener.

Dos reglas, y no son igual de fuertes (ver ADR 003):

- NUNCA borrado permanente: lo impide Google. Pedimos `gmail.modify`, y
  `users.messages.delete` exige el scope completo. Un bug no puede saltárselo.
- NUNCA enviar correo: NO lo impide Google. `gmail.modify` permite enviar. Solo
  lo impide nuestro código, y por eso este archivo existe.
"""

import re
from pathlib import Path

import pytest

from mailpilot import auth
from mailpilot.models import GmailActionType

SOURCE_FILES = Path(__file__).resolve().parents[1] / "src" / "mailpilot"


def modules():
    return sorted(SOURCE_FILES.rglob("*.py"))


# ---------------------------------------------------------------------------
# El enum: no se puede ni nombrar
# ---------------------------------------------------------------------------


def test_las_acciones_posibles_son_exactamente_estas():
    """
    Enum cerrado, la misma defensa que se usa contra la prompt injection.

    No se trata de vigilar que nadie pida enviar o borrar: es que no hay
    ninguna forma de expresarlo.

    La lista creció de dos a tres al añadir `restore_from_trash`, y eso obligó
    a venir aquí a cambiarlo a mano. Es exactamente lo que tiene que pasar:
    ampliar lo que MailPilot puede hacerle a tu cuenta no puede colarse en un
    commit sin que nadie lo mire.
    """
    assert {a.value for a in GmailActionType} == {
        "apply_label",
        "move_to_trash",
        "restore_from_trash",   # deshace; es la única que no quita nada
    }


@pytest.mark.parametrize("forbidden", ["send", "delete", "forward", "reply", "draft"])
def test_el_enum_no_contiene_acciones_prohibidas(forbidden):
    for action in GmailActionType:
        assert forbidden not in action.value


# ---------------------------------------------------------------------------
# El scope: lo que Google nos deja hacer
# ---------------------------------------------------------------------------


def test_no_pedimos_el_scope_que_permite_borrar_para_siempre():
    """
    `https://mail.google.com/` es el único scope que habilita
    `users.messages.delete`. No pedirlo convierte "nunca borrado permanente"
    en una garantía externa: la impone Google, no nuestra disciplina.
    """
    assert "https://mail.google.com/" not in auth.SCOPES


def test_no_pedimos_scopes_de_envio():
    """
    Defensa en profundidad. `gmail.modify` ya permite enviar, así que quitar
    esto no bastaría; pero pedir además `gmail.send` o `gmail.compose` sería
    declarar una intención que el proyecto no tiene.
    """
    for scope in auth.SCOPES:
        assert "gmail.send" not in scope
        assert "gmail.compose" not in scope


# ---------------------------------------------------------------------------
# El código: rastrear llamadas prohibidas
# ---------------------------------------------------------------------------


# Llamadas de la Gmail API que este proyecto no debe contener nunca. Se buscan
# como texto en el código fuente: es tosco, pero es lo que detecta el caso que
# importa, alguien escribiendo la llamada en cualquier módulo.
FORBIDDEN = {
    r"\.send\s*\(": "enviar correo",
    r"\.drafts\s*\(": "crear borradores",
    r"messages\(\)\s*\.\s*delete": "borrado permanente",
    r"\.batchDelete": "borrado permanente masivo",
}


def test_ningun_modulo_llama_a_enviar_ni_a_borrar():
    """
    EL TEST QUE SOSTIENE LA REGLA "NUNCA ENVIAR".

    Las otras defensas —el enum de dos valores, un solo módulo que escribe— son
    disciplina, y la disciplina se olvida. Esto no.

    Si algún día hace falta enviar correo de verdad, el camino no es borrar
    este test: es una decisión de producto que se discute, se escribe en un ADR
    y entonces se cambia aquí a propósito.
    """
    found = []

    for module in modules():
        source = module.read_text()
        for pattern, what in FORBIDDEN.items():
            for line_number, line in enumerate(source.splitlines(), 1):
                # Los comentarios y docstrings hablan de estas llamadas
                # precisamente para explicar por qué no están.
                if line.lstrip().startswith("#"):
                    continue
                if re.search(pattern, line):
                    found.append(f"{module.name}:{line_number} {what}: {line.strip()}")

    assert not found, "Llamadas prohibidas a Gmail:\n" + "\n".join(found)


# Llamadas que SÍ existen, pero solo pueden vivir en un módulo.
WRITE_CALLS = {
    r"\.modify\s*\(": "modificar etiquetas de un mensaje",
    r"\.trash\s*\(": "mover a papelera",
    r"\.untrash\s*\(": "sacar de la papelera",
    r"labels\(\)\s*\.\s*create": "crear una etiqueta",
}

AUTHORIZED_MODULE = "gmail_actions.py"


def test_solo_un_modulo_escribe_en_gmail():
    """
    La propiedad que hace revisable el proyecto entero.

    Con las escrituras concentradas en un archivo, auditar qué puede hacerle
    MailPilot a tu cuenta es leer 150 líneas. Repartidas por seis módulos,
    nadie las revisa nunca y cualquiera añade una capacidad sin querer.

    Es la misma idea que hace que `auth.py` sea el único que toca
    `credentials/`: una frontera estrecha y vigilada vale más que muchas
    reglas repartidas.
    """
    intruders = []

    for module in modules():
        if module.name == AUTHORIZED_MODULE:
            continue
        for line_number, line in enumerate(module.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for pattern, what in WRITE_CALLS.items():
                if re.search(pattern, line):
                    intruders.append(f"{module.name}:{line_number} {what}")

    assert not intruders, (
        f"Solo {AUTHORIZED_MODULE} puede escribir en Gmail:\n" + "\n".join(intruders)
    )
