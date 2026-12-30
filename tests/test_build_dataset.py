"""
Los guardarraíles de la partición train/test.

Estos tests protegen el activo más caro del proyecto: 758 etiquetas puestas a
mano, a ciegas, una por una. El código que las reparte puede romperlas de tres
maneras, y ninguna de las tres da error al ejecutarse:

- **Filtrar el examen**: que un correo acabe en `train` Y en `test`. El modelo
  estudia las respuestas y el acierto sale inflado sin que nada avise.
- **Perder trabajo humano**: que el test jubilado se tire en vez de reciclarse
  a `train`. Está quemado para MEDIR, no para APRENDER.
- **Colar una etiqueta anclada**: una decidida viendo la propuesta del modelo.
  Enseñaría al modelo nuevo a copiar los sesgos del viejo, sin forma de saber
  cuánto (el anclaje está medido: `otros` sube del 65,4 % al 87,5 %).

Los tres fallos se descubrirían semanas después, al no cuadrar un número, y
para entonces no habría manera de saber cuál de los experimentos guardados está
contaminado. Por eso se prueban aquí y no a ojo.

No tocan PostgreSQL: `extract_labels` se sustituye por un doble. Lo que se prueba es
el reparto, no la consulta.
"""

import json

import pytest

import experiment.build_dataset as bd


# ---------------------------------------------------------------------------
# Andamiaje
# ---------------------------------------------------------------------------


def row(email_id: int, category: str = "avisos", blind: bool = True) -> dict:
    """Una etiqueta con la forma que devuelve `extract_labels`, sin base de datos."""
    return {
        "email_id": email_id,
        "remitente": f"quien{email_id}@ejemplo.com",
        "dominio": "ejemplo.com",
        "asunto": f"asunto {email_id}",
        "snippet": "",
        "categoria": category,
        "a_ciegas": blind,
    }


class FakeSession:
    """Doble de SessionLocal: no conecta a nada, solo hace de gestor de contexto."""

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@pytest.fixture
def dataset(tmp_path, monkeypatch):
    """
    Redirige el script a un dataset.json de usar y tirar.

    Sin esto los tests escribirían sobre `experiment/data/dataset.json`, que es
    justo el archivo cuya integridad se está probando.
    """
    path = tmp_path / "dataset.json"
    monkeypatch.setattr(bd, "DATASET_PATH", path)
    monkeypatch.setattr(bd, "SessionLocal", FakeSession())

    def write(train: list[dict], test: list[dict], **extra) -> None:
        path.write_text(
            json.dumps(
                {
                    "semilla": bd.SEED,
                    "proporcion_test": bd.TEST_RATIO,
                    "solo_a_ciegas": True,
                    "total": len(train) + len(test),
                    "train": train,
                    "test": test,
                    **extra,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def read() -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    write.read = read
    write.path = path
    return write


def with_labels_in_db(monkeypatch, rows: list[dict]) -> None:
    monkeypatch.setattr(bd, "extract_labels", lambda _session: rows)


# ---------------------------------------------------------------------------
# --replace-test: jubilar el examen gastado
# ---------------------------------------------------------------------------


def test_el_test_jubilado_pasa_entero_a_train(dataset, monkeypatch):
    """
    Ni una etiqueta se pierde al jubilar.

    Mirar un test lo inutiliza para medir, no para aprender: las etiquetas
    siguen siendo correctas y humanas. Tirarlas sería tirar trabajo
    irrepetible.
    """
    old_train_rows = [row(i) for i in range(1, 11)]
    old_test_rows = [row(i) for i in range(100, 105)]
    new_rows = [row(i) for i in range(200, 260)]
    dataset(old_train_rows, old_test_rows)
    with_labels_in_db(monkeypatch, old_train_rows + old_test_rows + new_rows)

    bd.replace_test()

    data = dataset.read()
    in_train = {f["email_id"] for f in data["train"]}
    assert {f["email_id"] for f in old_test_rows} <= in_train
    assert {f["email_id"] for f in old_train_rows} <= in_train
    assert len(data["train"]) == len(old_train_rows) + len(old_test_rows)


def test_el_test_nuevo_son_solo_correos_nunca_vistos(dataset, monkeypatch):
    old_train_rows = [row(i) for i in range(1, 11)]
    old_test_rows = [row(i) for i in range(100, 105)]
    new_rows = [row(i) for i in range(200, 260)]
    dataset(old_train_rows, old_test_rows)
    with_labels_in_db(monkeypatch, old_train_rows + old_test_rows + new_rows)

    bd.replace_test()

    data = dataset.read()
    assert {f["email_id"] for f in data["test"]} == {f["email_id"] for f in new_rows}


def test_ningun_correo_queda_en_las_dos_mitades(dataset, monkeypatch):
    """
    EL invariante. Un correo en `train` y en `test` a la vez es el modelo
    estudiando las respuestas del examen, y el acierto sale inflado en
    silencio.
    """
    old_train_rows = [row(i) for i in range(1, 11)]
    old_test_rows = [row(i) for i in range(100, 105)]
    new_rows = [row(i) for i in range(200, 260)]
    dataset(old_train_rows, old_test_rows)
    with_labels_in_db(monkeypatch, old_train_rows + old_test_rows + new_rows)

    bd.replace_test()

    data = dataset.read()
    in_train = {f["email_id"] for f in data["train"]}
    in_test = {f["email_id"] for f in data["test"]}
    assert not (in_train & in_test)
    assert data["total"] == len(data["train"]) + len(data["test"])


def test_una_etiqueta_anclada_no_puede_entrar_en_el_test(dataset, monkeypatch):
    """
    Segunda línea de defensa. `extract_labels` ya filtra por `decidido_a_ciegas`, pero
    si esa consulta cambiara, el `assert` del script es lo único que queda
    entre una etiqueta contaminada y el conjunto de medir.
    """
    dataset([row(i) for i in range(1, 11)], [row(i) for i in range(100, 105)])
    new_rows = [row(i) for i in range(200, 260)]
    new_rows[7]["a_ciegas"] = False
    with_labels_in_db(monkeypatch, new_rows)

    with pytest.raises(AssertionError, match="anclada"):
        bd.replace_test()


def test_se_planta_por_debajo_del_minimo_y_no_toca_nada(dataset, monkeypatch):
    """
    Un test de 20 correos mide con ±19 puntos: es tanto como no medir. Y
    gastaría el examen viejo a cambio de nada, que es lo irreversible.
    """
    old_test_rows = [row(i) for i in range(100, 191)]
    dataset([row(i) for i in range(1, 11)], old_test_rows)
    with_labels_in_db(monkeypatch, [row(i) for i in range(200, 220)])
    before = dataset.path.read_text(encoding="utf-8")

    bd.replace_test()

    assert dataset.path.read_text(encoding="utf-8") == before


def test_force_salta_el_minimo_a_sabiendas(dataset, monkeypatch):
    dataset([row(i) for i in range(1, 11)], [row(i) for i in range(100, 105)])
    new_rows = [row(i) for i in range(200, 220)]
    with_labels_in_db(monkeypatch, new_rows)

    bd.replace_test(force=True)

    assert len(dataset.read()["test"]) == len(new_rows)


def test_sin_etiquetas_nuevas_no_se_jubila_nada(dataset, monkeypatch):
    """
    El peor momento para quedarse sin examen es cuando no hay con qué
    sustituirlo.
    """
    old_test_rows = [row(i) for i in range(100, 105)]
    dataset([row(i) for i in range(1, 11)], old_test_rows)
    with_labels_in_db(monkeypatch, [row(i) for i in range(1, 11)] + old_test_rows)
    before = dataset.path.read_text(encoding="utf-8")

    bd.replace_test()

    assert dataset.path.read_text(encoding="utf-8") == before


def test_la_generacion_sube_y_queda_registrada(dataset, monkeypatch):
    """
    Sin el número de generación no hay forma de saber, meses después, a qué
    examen se refiere un acierto guardado. Y los aciertos de dos generaciones
    NO son comparables.
    """
    old_test_rows = [row(i) for i in range(100, 105)]
    dataset([row(i) for i in range(1, 11)], old_test_rows)
    with_labels_in_db(monkeypatch, [row(i) for i in range(200, 260)])

    bd.replace_test()

    data = dataset.read()
    assert data["generacion_test"] == 2
    assert data["tests_retirados"] == [
        {"generacion": 1, "n": len(old_test_rows), "destino": "train"}
    ]


# ---------------------------------------------------------------------------
# --extend: la operación contraria
# ---------------------------------------------------------------------------


def test_ampliar_no_toca_el_test(dataset, monkeypatch):
    """
    Es lo que hace comparable el resultado con el anterior: mismo examen, más
    material de estudio. Si se moviera el test, no se sabría si el modelo
    mejoró o si el examen se puso más fácil.
    """
    old_test_rows = [row(i) for i in range(100, 105)]
    dataset([row(i) for i in range(1, 11)], old_test_rows)
    with_labels_in_db(monkeypatch, [row(i) for i in range(200, 230)])

    bd.extend_train()

    data = dataset.read()
    assert data["test"] == old_test_rows
    assert len(data["train"]) == 10 + 30


def test_ampliar_nunca_mueve_un_correo_de_test_a_train(dataset, monkeypatch):
    """
    El doble devuelve una fila de `test` disfrazada de nueva. Si el filtro por
    `email_id` fallara, el modelo entrenaría con las respuestas del examen.
    """
    old_test_rows = [row(i) for i in range(100, 105)]
    dataset([row(i) for i in range(1, 11)], old_test_rows)
    with_labels_in_db(monkeypatch, old_test_rows + [row(200)])

    bd.extend_train()

    data = dataset.read()
    in_train = {f["email_id"] for f in data["train"]}
    assert not (in_train & {f["email_id"] for f in old_test_rows})
    assert 200 in in_train


def test_ampliar_y_nuevo_test_se_rechazan_juntos(dataset, monkeypatch):
    """
    Se contradicen: uno manda las etiquetas nuevas a `train`, el otro las
    reserva para medir. Ejecutar los dos gastaría el examen sin ponerle
    sustituto, y no hay forma de deshacerlo.
    """
    monkeypatch.setattr(
        "sys.argv", ["experiment/build_dataset.py", "--extend", "--replace-test"]
    )

    with pytest.raises(SystemExit, match="Elige"):
        bd.main()


# ---------------------------------------------------------------------------
# La partición inicial
# ---------------------------------------------------------------------------


def test_partir_deja_cada_categoria_en_las_dos_mitades():
    """
    Estratificar existe para esto: una categoría con cero ejemplos en `test` es
    una categoría sobre la que no se puede afirmar nada, y con cero en `train`
    es una que el modelo no aprende.
    """
    rows = [row(i, "avisos") for i in range(100)]
    rows += [row(500 + i, "social") for i in range(8)]
    rows += [row(700 + i, "personal") for i in range(20)]

    train, test = check_split(rows)

    for category in {"avisos", "social", "personal"}:
        assert any(f["categoria"] == category for f in train), category
        assert any(f["categoria"] == category for f in test), category


def test_partir_no_repite_ni_pierde_correos():
    rows = [row(i, "avisos") for i in range(50)] + [
        row(500 + i, "social") for i in range(9)
    ]

    train, test = check_split(rows)

    ids_train = {f["email_id"] for f in train}
    ids_test = {f["email_id"] for f in test}
    assert not (ids_train & ids_test)
    assert ids_train | ids_test == {f["email_id"] for f in rows}


def test_partir_es_determinista():
    """
    La semilla fija es lo que permite reproducir un experimento. Si la
    partición cambiara entre ejecuciones, el `test` de hoy tendría correos que
    ayer estaban en `train`.
    """
    rows = [row(i, "avisos") for i in range(40)]

    assert check_split(rows) == check_split(rows)


def check_split(rows: list[dict]):
    return bd.split([dict(f) for f in rows])


# ---------------------------------------------------------------------------
# El margen de error
# ---------------------------------------------------------------------------


def test_el_margen_de_error_baja_al_crecer_la_muestra():
    assert bd.margin_of_error(50) > bd.margin_of_error(200) > bd.margin_of_error(800)


def test_los_margenes_citados_en_la_documentacion_son_los_que_salen():
    """
    Las decisiones de cuántos correos etiquetar se tomaron con estos números
    (91 -> ±9, 200 -> ±6). Si la fórmula cambia, el razonamiento guardado deja
    de sostenerse y hay que enterarse aquí.
    """
    assert round(bd.margin_of_error(91)) == 9
    assert round(bd.margin_of_error(200)) == 6
    assert bd.margin_of_error(0) == 0.0
