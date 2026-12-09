# Reels de Viajar por Viajar

Genera Reels verticales (1440x2560) para Facebook a partir de una guia de viajarporviajar.com.
Estilo de marca: cobre del logo, crema de la web, tipografias Cormorant Garamond y Lora (SIL OFL).
Cada escena usa una foto distinta del propio articulo (API de WordPress, `post_id`).

- `generate.py guia.json salida.mp4` (ver `examples/granada.json`).
- `.github/workflows/reel.yml`: se lanza por `workflow_dispatch` desde Make y publica el mp4 como release `reel-<name>`.
- `music/`: pistas CC0 (ver `music/LICENSE.txt`).


## Diseno v3 (diciembre 2026): fotos a pantalla completa

El reel esta pensado para despertar ganas de viajar: un plano nuevo cada ~2,4 s con la foto a pantalla completa (zoom/paneo suave,
fundidos), una sola frase corta encima y barra de progreso. Estructura: portada (la foto mas espectacular + destino) -> un plano por
lugar de `lugares` (con un dato si algun apartado lo menciona) -> cierre con la guia completa.

Las fotos de cada lugar se buscan en **Wikimedia Commons** (fotos reales, >=1600 px, licencias CC0 / dominio publico / CC BY / CC BY-SA;
se descartan mapas, satelite y fotos veladas, y entre las candidatas gana la de mejor contraste y color). El credito del autor sale en
la propia foto y en `<video>.mp4.credits.txt`. Si no hay foto en Commons se usa la del articulo. Para pruebas locales,
`REEL_CACHE=/tmp/cache` evita repetir descargas. Salida: 1080x1920.
