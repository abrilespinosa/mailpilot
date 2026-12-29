# El experimento

¿Puede un modelo pequeño, entrenado con mis propias etiquetas, clasificar mi
correo mejor que `qwen3:8b`, un modelo de lenguaje mucho más grande?

**Estado: el modelo está por hacer.** Los datos ya están preparados.

## Qué hay

| | |
|---|---|
| `label.py` | 1. prepara correos para etiquetar a mano, sin opinión de ningún modelo |
| `build_dataset.py` | 2. separa `train` y `test` |
| `fetch_bodies.py` | 3. trae el texto de los correos |
| `qwen3.py` | el rival: clasifica con `qwen3:8b`. Solo se usa aquí, no en la web |
| `data/` | **gitignored**: contiene correos reales |

## Los datos

Por ahora, 954 correos etiquetados a mano, en diez categorías: 758 en `train` y 196 en
`test`.

Salen de `action_proposals.final_category`, con dos filtros:

```sql
WHERE final_category IS NOT NULL
  AND decidido_a_ciegas IS TRUE
```

El segundo es el importante. Ver la propuesta de un modelo antes de decidir
empuja a darle la razón: en este proyecto, el acierto sobre `otros` pasaba del
65,4 % al 87,5 % **solo por enseñarla**. Entrenar con etiquetas así le enseñaría
al modelo nuevo a copiar los errores del viejo.

El texto de los correos vive en `data/bodies.json` y en ningún otro sitio: no va
a PostgreSQL ni a git, y se puede borrar cuando se quiera.

## La regla del `test`

> El `test` solo mide mientras no se mire.

En cuanto se ajusta algo viendo sus fallos, deja de ser una medición. Ya pasó al
afinar el prompt de qwen3: el `test` decía 92,5 % y el número honesto era 73,8 %.

**El `test` actual está gastado**, así que sirve para practicar, no para dar un
resultado. El examen de verdad necesita correos nuevos, posteriores a los de
`train`: es como se usaría el modelo.

## Resultados

Pendientes.
