"""
Tests del botón "Cargar correos": trae de Gmail y deja lo nuevo por clasificar.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from mailpilot.api import app, get_session
from mailpilot.auth import NecesitaReautenticacion
from mailpilot.emails import upsert_emails
from mailpilot.models import ActionProposal, Classification
from tests.test_emails import make_email

pytestmark = pytest.mark.db


@pytest.fixture
def client(session):
    app.dependency_overrides[get_session] = lambda: session
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def gmail(monkeypatch):
    """Una bandeja de mentira con dos correos, "a" y "b"."""
    monkeypatch.setattr("mailpilot.api.get_service", lambda *a, **k: object())
    monkeypatch.setattr("mailpilot.api.list_message_ids", lambda *a, **k: ["a", "b"])
    monkeypatch.setattr(
        "mailpilot.api.fetch_messages", lambda _, ids: [make_email(i) for i in ids]
    )


def test_los_nuevos_quedan_por_clasificar_sin_que_opine_nadie(client, session, gmail):
    assert client.post("/emails/load").json() == {"nuevos": 2}

    propuestas = session.scalars(select(ActionProposal)).all()
    assert [p.category for p in propuestas] == [None, None]
    assert session.scalars(select(Classification)).all() == []


def test_cargar_dos_veces_no_duplica_nada(client, session, gmail):
    client.post("/emails/load")

    assert client.post("/emails/load").json() == {"nuevos": 0}
    assert len(session.scalars(select(ActionProposal)).all()) == 2


def test_los_correos_apartados_no_salen_a_la_lista(client, session, gmail):
    """
    Un correo guardado sin propuesta está apartado a propósito, para el examen.
    Cargar no puede sacarlo de ahí, aunque Gmail lo vuelva a devolver.
    """
    upsert_emails(session, [make_email("a")])

    assert client.post("/emails/load").json() == {"nuevos": 1}
    propuesta = session.scalars(select(ActionProposal)).one()
    assert propuesta.email.gmail_message_id == "b"


def test_un_token_caducado_sale_como_503_con_instrucciones(client, monkeypatch):
    """
    Con el OAuth en modo Testing el token caduca a los 7 días, así que este
    camino se recorre cada semana y tiene que explicarse solo.

    Y NO puede acabar en `flow.run_local_server()`, que se queda esperando un
    callback del navegador que a un servidor no le llega nunca.
    """
    def caducado(*args, **kwargs):
        raise NecesitaReautenticacion(
            "El token de Gmail ha caducado o no existe. Reautentica "
            "desde una terminal:  python scripts/connect_gmail.py"
        )

    monkeypatch.setattr("mailpilot.api.get_service", caducado)

    respuesta = client.post("/emails/load")

    assert respuesta.status_code == 503
    assert "scripts/connect_gmail.py" in respuesta.json()["detail"]
