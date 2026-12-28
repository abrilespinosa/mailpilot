# Assets del dashboard

Todo lo que haya en esta carpeta se sirve tal cual en `/static/<archivo>`.

## Nombres que la plantilla reconoce sola

Si existe el archivo, se usa. Si no, la página funciona igual sin él: no hay
imágenes rotas ni huecos.

| archivo | dónde sale | tamaño recomendado |
|---|---|---|
| `logo.*` | arriba a la izquierda, junto al nombre escrito | solo el símbolo, fondo transparente |
| `logo-oscuro.*` | lo mismo, con el sistema en modo oscuro | igual, en un azul más claro |
| `favicon.*` | la pestaña del navegador | 32×32 o 64×64 |

Extensiones aceptadas, por orden de preferencia: `svg`, `png`, `webp`, `jpg`,
`jpeg`, `gif`. Un `svg` se ve nítido en cualquier pantalla y suele pesar menos.

No hace falta reiniciar uvicorn al añadir una imagen: la plantilla la busca en
cada petición. Basta con recargar la página.

Los `.png` de antes del rediseño siguen aquí (los usan los README), pero la
página usa los `.svg`, que van primero.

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
