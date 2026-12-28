"""
Tests de la API.

Usan TestClient, que llama a los endpoints en el mismo proceso: no hace falta
levantar uvicorn ni abrir puertos. Y `get_session` se sustituye por la sesión
de test, así que la API habla con la base de datos de pruebas, nunca con la
real. Eso es lo que compra la inyección de dependencias.
"""

import pytest
from fastapi.testclient import TestClient

from mailpilot.api import app, get_session

pytestmark = pytest.mark.db


@pytest.fixture
def client(session):
    app.dependency_overrides[get_session] = lambda: session
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


ESCRITURA_PERMITIDA = {
    ("POST", "/proposals/{proposal_id}/approve"),
    ("POST", "/proposals/{proposal_id}/modify"),
    ("POST", "/proposals/{proposal_id}/reject"),
    # Rectificar una decisión ya tomada. Endpoint aparte a propósito: los tres
    # de arriba devuelven 409 sobre algo ya decidido, y esa protección contra
    # dos pestañas pisándose tiene que seguir intacta.
    ("POST", "/proposals/{proposal_id}/rectify"),
    # --- Fase 9: los dos únicos que pueden acabar cambiando algo en Gmail ---
    # Pedir la papelera. Solo escribe una fila `pending`: no toca Gmail.
    ("POST", "/emails/{email_id}/trash"),
    # Deshacer lo anterior. Borra la fila `pending` y ya está: como la papelera
    # todavía no ha pasado, Gmail no se entera. Es el deshacer del botón, y es
    # distinto de `/restore`, que sí saca de la papelera un correo ya tirado.
    ("POST", "/emails/{email_id}/trash/cancel"),
    # Sacar de la papelera. La única acción del proyecto que no quita nada.
    ("POST", "/emails/{email_id}/restore"),
    # Preguntar a Gmail qué hay en la papelera. Es una LECTURA de Gmail que
    # escribe en nuestra base de datos: no mueve ni etiqueta nada.
    ("POST", "/actions/sync-trash"),
    # EL ÚNICO ENDPOINT DE TODO EL PROYECTO QUE ESCRIBE EN GMAIL.
    # Ejecuta acciones que ya estaban pedidas; no puede inventarse trabajo.
    ("POST", "/actions/execute"),
    # Cargar correos nuevos. LEE de Gmail y escribe en nuestra base de datos:
    # correos, clasificaciones y propuestas `pending`. No modifica nada en la
    # cuenta y no decide nada por la usuaria — deja propuestas esperando, que
    # es exactamente lo que hacía `scripts/ingest.py` desde una terminal.
    ("POST", "/jobs/load"),
}


def test_solo_escriben_los_endpoints_de_decision():
    """
    Lista blanca de escritura.

    Los únicos endpoints que modifican algo son los que registran una decisión
    de la usuaria sobre una propuesta. Cualquier endpoint de escritura nuevo
    hace fallar este test hasta que alguien lo añada aquí a propósito.

    Es la salvaguarda del principio del proyecto: la IA propone, la usuaria
    decide. Si algún día aparece un POST /emails/{id}/trash que no pase por una
    propuesta aprobada, saltará por aquí.
    """
    metodos_de_escritura = {"POST", "PUT", "PATCH", "DELETE"}
    encontrados = set()

    for route in app.routes:
        if not hasattr(route, "methods"):
            continue
        for metodo in route.methods & metodos_de_escritura:
            encontrados.add((metodo, route.path))

    assert encontrados == ESCRITURA_PERMITIDA


def test_ningun_endpoint_borra_nada():
    """
    DELETE no existe y no debe existir.

    El borrado permanente está fuera del alcance del proyecto, no solo del MVP.
    Lo único destructivo permitido es mover a papelera, reversible 30 días en
    Gmail, y llegará como ejecución de una propuesta aprobada.
    """
    for route in app.routes:
        if hasattr(route, "methods"):
            assert "DELETE" not in route.methods, route.path


# ---------------------------------------------------------------------------
# CSRF: solo se escribe desde el propio dashboard
# ---------------------------------------------------------------------------


def test_una_web_ajena_no_puede_escribir(client):
    """
    EL TEST QUE IMPIDE VOLVER A ABRIRLO.

    La API no tiene autenticación, y "escucha solo en localhost" no protege
    frente al navegador: con el dashboard abierto, cualquier web que visites
    puede lanzar peticiones a localhost:8000 desde TU navegador. La política de
    mismo origen impide leer la respuesta, no enviar la petición, y aquí el
    daño está en el envío — bastaba un bucle para mandar la bandeja entera a
    la papelera sin un solo clic de la usuaria.
    """
    respuesta = client.post(
        "/actions/sync-trash",
        headers={"Origin": "https://sitio-malicioso.example"},
    )

    assert respuesta.status_code == 403


def test_el_dashboard_si_puede_escribir(client):
    """El origen propio pasa: si no, la interfaz dejaría de funcionar."""
    respuesta = client.post(
        "/proposals/999999/approve",
        headers={"Origin": "http://testserver"},
    )

    # 404 porque la propuesta no existe, NO 403: la petición pasó el control.
    assert respuesta.status_code == 404


def test_sin_navegador_detras_se_permite(client):
    """
    Sin cabecera `Origin` no hay navegador: es curl o un script de scripts/.

    Ahí no hay sesión que robar —quien ejecuta un comando ya tiene la máquina—
    y bloquearlo rompería la ingestión y las herramientas manuales.
    """
    respuesta = client.post("/proposals/999999/approve")

    assert respuesta.status_code == 404


def test_leer_desde_fuera_sigue_permitido(client):
    """GET no cambia nada, así que no necesita esta protección."""
    respuesta = client.get(
        "/", headers={"Origin": "https://sitio-malicioso.example"}
    )

    assert respuesta.status_code == 200
