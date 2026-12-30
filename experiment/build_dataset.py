"""
Paso 1 del entrenamiento: sacar el conjunto de la base y CONGELAR la partición.

POR QUÉ SE GUARDA EN UN ARCHIVO EN VEZ DE LEER LA BASE CADA VEZ
---------------------------------------------------------------
La base cambia: cada correo que se etiqueta añade una fila. Si el conjunto se
leyera al vuelo, dos entrenamientos del mismo código darían resultados
distintos y no habría forma de saber si la diferencia la trajo el cambio que
hiciste o los datos nuevos. Un experimento necesita datos quietos.

POR QUÉ LA PARTICIÓN SE CONGELA
-------------------------------
El `test` solo mide mientras no se mire. En cuanto ajustas algo viendo sus
fallos, deja de ser una medición y pasa a ser una expectativa. Este proyecto ya
pagó por aprenderlo: en la Fase 6 el `test` decía 92,5 % y el número honesto
era 73,8 %, porque los prompts se habían escrito mirando sus errores.

Guardar la partición en disco es lo que hace que ese error sea difícil de
cometer sin querer: para cambiarla hay que borrar el archivo a propósito.

QUÉ ETIQUETAS ENTRAN
--------------------
Solo las decididas A CIEGAS. Ver la propuesta del modelo antes de decidir
empuja a darle la razón, así que una etiqueta anclada sirve para afinar pero no
para entrenar ni para medir: enseñaría al modelo nuevo a copiar los sesgos del
viejo, sin forma de saber cuánto.

CUANDO EL `test` SE GASTA
-------------------------
Un `test` se gasta al mirarlo: en cuanto conoces sus fallos concretos, cualquier
ajuste que hagas está informado por él y el número deja de ser honesto. No se
"desgasta" de a poco, se gasta entero y de golpe.

`--replace-test` lo jubila y pone en su lugar las etiquetas nuevas. El test viejo
NO se tira: pasa a `train`, porque está quemado para medir pero sigue siendo
material válido para aprender.

Ojo con lo que eso significa: el número que salga del test nuevo **no es
comparable** con el del viejo. Es otro examen, con otros correos y otra mezcla
de categorías. Comparar los dos es justo el error que costó 18,7 puntos
imaginarios en la Fase 6.

Uso:
    python experiment/build_dataset.py                 # crea el conjunto
    python experiment/build_dataset.py --extend        # etiquetas nuevas -> train
    python experiment/build_dataset.py --replace-test  # jubila el test, pone uno nuevo
    python experiment/build_dataset.py --force         # lo regenera desde cero
"""

import argparse
import json
import math
import random
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import select

from mailpilot.db import SessionLocal
from mailpilot.models import ActionProposal, Email

DATASET_PATH = Path(__file__).resolve().parents[1] / "experiment" / "data" / "dataset.json"

# Proporción que se aparta para medir. 20 % de 450 son 90 correos: pocos, pero
# la alternativa es apartar más y quedarse sin con qué entrenar.
TEST_RATIO = 0.2

# Semilla fija. Sin ella la partición cambiaría en cada ejecución y el `test`
# de hoy contendría correos que ayer estaban en `train`: el modelo habría visto
# lo que se le pide predecir, y el acierto saldría inflado sin que se note.
SEED = 20260826


def extract_labels(session) -> list[dict]:
    """
    Las etiquetas utilizables, con el texto que las tiene que predecir.

    El remitente se guarda entero Y troceado en dominio: el dominio es la señal
    más fuerte que hay —`goodreads.com` decide la categoría casi solo— y
    dejarlo enterrado dentro de una cadena obliga al vectorizador a
    redescubrirlo palabra a palabra.
    """
    rows = session.execute(
        select(ActionProposal, Email)
        .join(Email, Email.id == ActionProposal.email_id)
        .where(
            ActionProposal.final_category.is_not(None),
            ActionProposal.decidido_a_ciegas.is_(True),
        )
        .order_by(ActionProposal.id)
    ).all()

    dataset = []
    for proposal, email in rows:
        sender = email.sender or ""
        domain = ""
        if "@" in sender:
            domain = sender.split("@")[-1].strip().rstrip(">").lower()

        dataset.append(
            {
                "email_id": email.id,
                "remitente": sender,
                "dominio": domain,
                "asunto": email.subject or "",
                "snippet": email.snippet or "",
                "categoria": proposal.final_category.value,
                # Se guarda para poder demostrar después que ninguna etiqueta
                # anclada se coló en el conjunto.
                "a_ciegas": proposal.decidido_a_ciegas,
            }
        )

    return dataset


def split(dataset: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Parte en train/test ESTRATIFICADO: cada categoría se reparte por separado.

    Con una partición al azar, `social` (15 ejemplos) podría quedarse con cero
    en `test` y entonces no se sabría nada de esa categoría; o con cero en
    `train`, y el modelo no la aprendería en absoluto. Estratificar garantiza
    que las dos mitades se parezcan al conjunto entero.
    """
    rng = random.Random(SEED)
    by_category: dict[str, list[dict]] = defaultdict(list)
    for row in dataset:
        by_category[row["categoria"]].append(row)

    train: list[dict] = []
    test: list[dict] = []

    for category in sorted(by_category):
        rows = by_category[category][:]
        rng.shuffle(rows)

        # `round` y no `int`: truncando, una categoría de 15 ejemplos daría
        # 3 al test, y redondeando da 3 también, pero una de 14 daría 2 en vez
        # de 3. Con clases pequeñas cada ejemplo del test cuenta.
        count = round(len(rows) * TEST_RATIO)
        # Al menos uno en cada lado, siempre que haya de sobra: una categoría
        # sin representación en test es una categoría sobre la que no se puede
        # afirmar nada.
        count = max(1, min(count, len(rows) - 1)) if len(rows) > 1 else 0

        test.extend(rows[:count])
        train.extend(rows[count:])

    rng.shuffle(train)
    rng.shuffle(test)
    return train, test


def print_summary(name: str, rows: list[dict]) -> None:
    counts = Counter(f["categoria"] for f in rows)
    print(f"\n  {name} ({len(rows)})")
    for category, n in counts.most_common():
        print(f"    {category:14} {n:3}")


def load_dataset() -> dict:
    if not DATASET_PATH.exists():
        raise SystemExit("No hay conjunto todavía. Ejecuta el script sin argumentos.")
    return json.loads(DATASET_PATH.read_text(encoding="utf-8"))


def save_dataset(data: dict) -> None:
    DATASET_PATH.parent.mkdir(exist_ok=True)
    DATASET_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def new_labels(data: dict) -> list[dict]:
    """
    Las etiquetas de la base que aún no están ni en `train` ni en `test`.

    Que se descarten también las de `test` es lo que impide que el modelo
    entrene con las respuestas del examen.
    """
    existing_ids = {f["email_id"] for f in data["train"] + data["test"]}
    with SessionLocal() as session:
        new_rows = [f for f in extract_labels(session) if f["email_id"] not in existing_ids]

    assert all(f["a_ciegas"] for f in new_rows), "se coló una etiqueta anclada"
    return new_rows


def extend_train() -> None:
    """
    Mete las etiquetas nuevas en `train` y NO TOCA `test`.

    POR QUÉ ESTO Y NO REHACER LA PARTICIÓN
    --------------------------------------
    Rehacerla movería correos entre las dos mitades, y entonces el resultado
    nuevo no se podría comparar con el anterior: no se sabría si cambió por
    tener más datos o por haber cambiado el examen.

    Dejando el `test` clavado, la comparación responde una sola pregunta:
    **¿mejora el modelo con más ejemplos de entrenamiento?** Mismo examen,
    mismos 91 correos, más material para estudiar.

    Un correo que ya esté en `test` NUNCA pasa a `train`, aunque se hubiera
    reetiquetado. Eso sería enseñarle al modelo las respuestas del examen.
    """
    data = load_dataset()
    new_rows = new_labels(data)

    if not new_rows:
        print("No hay etiquetas nuevas desde la última vez.")
        return

    before = len(data["train"])
    data["train"].extend(new_rows)
    data["total"] = len(data["train"]) + len(data["test"])
    data["ampliaciones"] = data.get("ampliaciones", []) + [
        {"añadidas": len(new_rows), "train_resultante": len(data["train"])}
    ]
    save_dataset(data)

    print(f"train: {before} -> {len(data['train'])}  (+{len(new_rows)})")
    print(f"test:  {len(data['test'])}  SIN TOCAR")
    print_summary("train (ampliado)", data["train"])


# Cuántos correos hacen falta para que el test diga algo. Por debajo de esto el
# margen de error se come cualquier diferencia que quieras detectar: con 50, un
# 75 % viene con +-12 puntos. Se puede saltar con --force, a sabiendas.
MIN_TEST_SIZE = 50


def margin_of_error(n: int, hit: float = 0.75) -> float:
    """
    Cuánto vale el número que va a salir, en puntos porcentuales (95 %).

    Se imprime porque un acierto sin su margen invita a leer diferencias que no
    existen. Con 91 correos, un 75,8 % y un 82 % son el mismo resultado.
    """
    if n <= 0:
        return 0.0
    return 1.96 * math.sqrt(hit * (1 - hit) / n) * 100


def replace_test(force: bool = False) -> None:
    """
    Jubila el `test` actual y lo sustituye por las etiquetas nuevas.

    QUÉ PASA CON EL TEST VIEJO
    --------------------------
    Se va a `train`. Mirarlo lo inutiliza para MEDIR, no para APRENDER: las
    etiquetas siguen siendo correctas y humanas. Tirarlas sería desperdiciar
    trabajo irrepetible.

    QUÉ NO SE PUEDE HACER DESPUÉS
    -----------------------------
    Comparar el acierto nuevo con el viejo como si fuera la misma medida. Son
    exámenes distintos: distintos correos y distinta mezcla de categorías. Lo
    único que se puede afirmar con el test nuevo es cómo van los modelos
    ENTRE SÍ, medidos hoy sobre los mismos correos.

    Si ya pasaste `--extend`, esas etiquetas están en `train` y no volverán:
    para reservarlas hay que llamar a esto ANTES de ampliar.
    """
    data = load_dataset()
    new_rows = new_labels(data)

    if not new_rows:
        print("No hay etiquetas nuevas. Etiqueta más antes de jubilar el test:")
        print("    python experiment/label.py --limit 100")
        return

    if len(new_rows) < MIN_TEST_SIZE and not force:
        print(f"Solo hay {len(new_rows)} etiquetas nuevas, y el mínimo son {MIN_TEST_SIZE}.")
        print(f"Un test así mediría con +-{margin_of_error(len(new_rows)):.0f} puntos de")
        print("margen, que es tanto como no medir. Etiqueta más, o --force si sabes")
        print("lo que haces.")
        return

    generation = data.get("generacion_test", 1) + 1
    old_test = data["test"]
    train = data["train"] + old_test
    random.Random(SEED + generation).shuffle(train)

    data["train"] = train
    data["test"] = new_rows
    data["total"] = len(train) + len(new_rows)
    data["generacion_test"] = generation
    data["tests_retirados"] = data.get("tests_retirados", []) + [
        {"generacion": generation - 1, "n": len(old_test), "destino": "train"}
    ]
    save_dataset(data)

    print(f"Test generación {generation - 1} JUBILADO ({len(old_test)} correos) -> train")
    print(f"Test generación {generation} EN PIE  ({len(new_rows)} correos, nunca vistos)")
    print(f"train: {len(train)}")
    warn_test_limits(train, new_rows)


def warn_test_limits(train: list[dict], test: list[dict]) -> None:
    """Dice qué NO se podrá afirmar con este test, antes de que nadie lo mida."""
    print(f"\n  Margen de error del test nuevo: +-{margin_of_error(len(test)):.1f} puntos.")
    print("  Dos resultados que disten menos que eso son el mismo resultado.")
    print_summary("test nuevo", test)

    by_category = Counter(f["categoria"] for f in test)
    weak = sorted(c for c, n in by_category.items() if n < 5)
    missing = sorted({f["categoria"] for f in train} - set(by_category))
    if weak:
        print("\n  AVISO: con menos de 5 ejemplos no se puede afirmar nada de: "
              f"{', '.join(weak)}")
    if missing:
        print(f"  AVISO: sin NINGÚN ejemplo en el test: {', '.join(missing)}")

    print("\n  El número que salga NO es comparable con el del test anterior.")
    print("  Otro examen. Solo sirve para comparar modelos ENTRE SÍ, hoy.")


def create_from_scratch() -> None:
    """Parte en train y test todas las etiquetas a ciegas que haya."""
    with SessionLocal() as session:
        dataset = extract_labels(session)

    if not dataset:
        print("No hay ninguna etiqueta decidida a ciegas. Nada que hacer.")
        return

    train, test = split(dataset)
    save_dataset(
        {
            "semilla": SEED,
            "proporcion_test": TEST_RATIO,
            "solo_a_ciegas": True,
            "total": len(dataset),
            "train": train,
            "test": test,
        }
    )

    print(f"Conjunto guardado en {DATASET_PATH}")
    print(f"Total: {len(dataset)} etiquetas, todas decididas a ciegas.")
    print_summary("train", train)
    print_summary("test", test)
    print("\n  A partir de aquí, el `test` NO se mira hasta el final.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--extend",
        action="store_true",
        help="añade las etiquetas nuevas SOLO a train, dejando el test intacto",
    )
    parser.add_argument(
        "--replace-test",
        action="store_true",
        help="jubila el test actual (pasa a train) y lo sustituye por las etiquetas nuevas",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="regenera la partición aunque ya exista (INVALIDA las medidas anteriores)",
    )
    args = parser.parse_args()

    if args.extend and args.replace_test:
        raise SystemExit(
            "--extend y --replace-test se contradicen: uno manda las etiquetas nuevas\n"
            "a train y el otro las reserva para medir. Elige."
        )

    if args.replace_test:
        replace_test(force=args.force)
    elif args.extend:
        extend_train()
    elif DATASET_PATH.exists() and not args.force:
        print(f"Ya existe {DATASET_PATH.relative_to(DATASET_PATH.parents[2])}.")
        print("La partición está congelada a propósito: rehacerla movería correos")
        print("de `train` a `test` y las medidas anteriores dejarían de valer.")
        print("Si de verdad quieres rehacerla: --force")
    else:
        create_from_scratch()


if __name__ == "__main__":
    main()
