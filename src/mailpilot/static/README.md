# Assets del dashboard

Todo lo que haya en esta carpeta se sirve tal cual en `/static/<archivo>`.

## Las imágenes

- `logo.svg` y `logo-oscuro.svg`: el sobre de la cabecera, en claro y en oscuro.
- `favicon.svg`: el icono de la pestaña.
- `logo.png` y `logo-oscuro.png`: los usan los README, no la página.
- `favicon.png` y `marca/`: los originales de antes del rediseño.

## Los archivos de la página

- `dashboard.css`: cómo se ve.
- `dashboard.js`: qué pasa al pulsar.
- `../templates/dashboard.html`: qué hay en la página.

## Cualquier otro archivo

Se sirve igual en `/static/loquesea.png`, pero para que aparezca hay que
escribirlo a mano en `templates/dashboard.html`.

## Colores de la marca

```
#0067B8   azul    el logo, enlaces, la categoría elegida
#06263F   tinta   el texto en claro, el fondo entero en oscuro
#EEF6FC   pálido  el fondo en claro
```

Están en las variables del principio de `dashboard.css`. Cambiarlas ahí repinta
la página entera, menos los `.svg`, que llevan su color dentro.

## Cuidado con lo que dejas aquí

Esta carpeta **sí se sube al repositorio**, a diferencia de `credentials/` o
`evaluation/`. No dejes aquí capturas de la bandeja con remitentes y asuntos
reales: acabarían publicadas el día que el repo se haga público.
