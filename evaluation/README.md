# Evaluación de los prompts de qwen3 (cerrada)

Aquí se midieron los prompts v1 a v5 con la taxonomía de siete categorías, sobre
240 correos etiquetados en `labels.json`. Las cifras y sus conclusiones están en
el README principal.

Los scripts que lo hacían (`build_labels.py` y `evaluate.py`) se quitaron en
diciembre de 2026: ese conjunto está gastado y su taxonomía ya no existe. Se
pueden recuperar del historial de git.

Hoy los modelos se miden con `scripts/comparar.py`. Ver `entrenamiento/README.md`.

`labels.json` y `runs/` no se suben: contienen remitentes y asuntos reales.
