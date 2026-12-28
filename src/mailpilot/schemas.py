"""
Esquemas de la API (Pydantic).

Deliberadamente separados de models.py. Los modelos de SQLAlchemy describen
cómo se GUARDAN los datos; estos describen cómo se EXPONEN.

La ventaja aparece el día que añadas una columna interna a una tabla: no se
publica sola por la API. Exponer un campo es una decisión explícita que se
toma aquí, escribiéndolo.
"""

from pydantic import BaseModel, ConfigDict

from mailpilot.models import Category, ProposalStatus


class ProposalOut(BaseModel):
    """
    Cómo ha quedado una propuesta tras decidirla.

    Lleva lo que dijo el modelo y lo que eligió la usuaria, que es lo que la
    página necesita para repintar la tarjeta.
    """

    # from_attributes permite construir el esquema desde un objeto de
    # SQLAlchemy leyendo sus atributos, en vez de desde un diccionario.
    model_config = ConfigDict(from_attributes=True)

    id: int
    category: Category | None
    final_category: Category | None
    status: ProposalStatus


class DecisionIn(BaseModel):
    """
    Lo que manda la usuaria al decidir.

    `category` solo se usa al modificar. Es un enum, así que la API rechaza
    con 422 cualquier categoría inventada antes de tocar la base de datos:
    la misma defensa que se aplica a la salida del LLM, ahora en la entrada
    de la API.
    """

    category: Category | None = None

    # ¿La usuaria decidió SIN ver la propuesta del modelo?
    #
    # Lo manda el navegador porque es el único que sabe en qué modo se estaba
    # mirando la página. El servidor no puede deducirlo: la misma propuesta se
    # puede decidir desde `/` (ciego) o desde `/?ciego=0`.
    #
    # Por defecto None ("no consta") y no False, para que un cliente que no
    # mande el campo no acabe marcando etiquetas como ancladas sin serlo.
    decidido_a_ciegas: bool | None = None


class ActionOut(BaseModel):
    """Respuesta al PEDIR una acción. Nada ha pasado en Gmail todavía."""

    pedida: bool
    accion: str


class ExecutionOut(BaseModel):
    """Resultado de ejecutar acciones contra Gmail. Aquí sí ha pasado algo."""

    ejecutadas: int
    fallidas: int
    pendientes: int

    # La tanda se cortó porque Gmail pidió esperar. Lo que quedaba sigue
    # pendiente: no se ha perdido nada, solo hay que volver a llamar más tarde.
    # Sin este dato el bucle del dashboard reintentaría en el acto y
    # convertiría un límite de ritmo en un castigo más largo.
    frenado: bool = False


class SyncOut(BaseModel):
    """Resultado de sincronizar con la papelera de Gmail. No mueve nada."""

    marcados: int
    rescatados: int
