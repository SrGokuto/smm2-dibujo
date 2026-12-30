# smm2-dibujo

Script que dibuja una imagen en el lienzo de comentarios de Super Mario Maker 2 corriendo en Ryujinx, controlando el mouse. Funciona en Linux (X11) y en Windows.

## Cómo funciona

1. Convierte la imagen a los 17 colores de la paleta del juego, en 320 × 180 píxeles, con correspondencia perceptual (CIELAB): color sólido para ilustraciones y line art, o con tramado opcional (`--tramado floyd`, `atkinson` o `bayer`) para degradados y fotos. Ver [Conversión de color](#conversión-de-color).
2. Lee el lienzo con una captura de pantalla.
3. Dibuja solo lo que falta, por filas y un color a la vez, con el lápiz de 1 px. Pinta por capas: primero los colores con más área, con trazos que pasan por encima de lo que se pinta después. Borra lo que sobra con el borrador de 1 px.
4. Vuelve a capturar, compara píxel por píxel y corrige, hasta 10 rondas. Si un trazo cayó en otra fila, ajusta el punto de toque y lo recuerda en `calibracion.json`.

La primera vez, para cada tamaño de ventana, calibra la relación entre la posición del mouse y el píxel del lienzo. El resultado se guarda en `calibracion.json`.

## Requisitos

- Python 3 con `numpy` y `Pillow`: `pip install -r requirements.txt`
- **Linux:** sesión X11, `python-xlib` y `xdotool`. `i3-msg` es opcional.
- **Windows:** `pywin32` y `mss` (se instalan con `requirements.txt`).
- **En Ryujinx:**
  - "Acceso directo al mouse" desactivado, para que el clic izquierdo funcione como toque de pantalla.
  - Pantalla completa (F11), sin barra de menú ni barra de estado.
- El juego abierto en la pantalla de dibujo de comentarios.

## Uso

```bash
python3 dibujar_smm2.py --diagnostico                                   # revisa que reconozca la pantalla
python3 dibujar_smm2.py imagen.png --vista-previa vista.png --no-dibujar  # solo ver la conversión
python3 dibujar_smm2.py imagen.png --tramado --vista-previa vista.png --no-dibujar  # probar otro tramado
python3 dibujar_smm2.py imagen.png                                      # dibujar
python3 dibujar_smm2.py --limpiar                                       # borrar el lienzo
```

No muevas el mouse mientras dibuja. Si detecta movimiento o cambias de ventana, se detiene. Ctrl+C también lo detiene y suelta el botón del mouse.

## Opciones principales

| Opción | Para qué sirve |
|---|---|
| `--ancho`, `--alto`, `--x`, `--y` | Tamaño y posición dentro del lienzo |
| `--ajuste contener\|cubrir\|estirar` | Cómo encajar la imagen |
| `--fondo COLOR` | Color del área sin imagen y de la transparencia |
| `--colores a,b,c` | Limitar la paleta |
| `--mapa "R,G,B=color;..."` | Forzar que un tono vaya a un color (orienta el color sólido y `--tramado floyd`/`atkinson`; en `bayer` no se aplica) |
| `--pixelado` | Escalar con vecino más cercano (pixel art) |
| `--tramado [floyd\|atkinson\|bayer]` | Tramado para degradados y fotos (más trazos). Sin valor usa `floyd` (Floyd-Steinberg); `atkinson` deja menos puntos y más contraste; `bayer` hace una trama ordenada de dos colores |
| `--sin-limpiar-bordes` | No corregir las franjas de mezcla (antialiasing) en los bordes |
| `--pintar-blanco` | Pintar el blanco con lápiz en vez de dejar el lienzo sin pintar |
| `--solo-verificar` | Comparar el lienzo con la imagen sin dibujar |
| `--calibrar` | Repetir la calibración |
| `--lento 2` | Más pausa entre trazos, si se salta muchos (el script también las sube solo) |
| `--sin-capas` | No pintar por capas (más trazos) |
| `--rematar` | Asegurar el último píxel de cada trazo desde la primera ronda (más lento) |
| `--volver` | Volver al workspace anterior al terminar (i3) |

## Conversión de color

La imagen se reduce a la paleta fija de 17 colores de SMM2. Para que los colores y los degradados se parezcan lo más posible al original, la conversión trabaja en CIELAB (perceptual) y no directamente en RGB:

- **Correspondencia por familias.** Además de cada color exacto de la paleta, cada color tiene tonos de referencia (`REFERENCIAS` en el script) que describen su familia: piel, marrones, azules medios, rojos oscuros, verdes apagados, etc. Un color de origen toma el color de paleta cuya referencia esté más cerca en CIELAB. Así un azul medio (como el de Sonic en `marioxsonic.png`) va al azul y no a la lila, los rojos oscuros van a `rojo_oscuro` y no al café, y la piel va al crema y no al café. `--mapa` añade referencias propias.
- **Color sólido (por defecto).** Se cuantiza la imagen a 4× (o 1× con `--pixelado`) y cada píxel final toma el color más votado de su bloque de 4×4; si hay empate, el más cercano en CIELAB al color medio del bloque (no el primero de la paleta). Después se limpian las franjas finas de 1-2 px que deja el antialiasing: si el color de origen de un píxel queda lejos de su referencia y forma una franja fina en horizontal y vertical, se reasigna al color vecino cuyo color de origen se le parece más (o, si no, al más repetido entre sus vecinos). Así desaparecen halos como los bordes cian alrededor de un azul y los contornos quedan nítidos. `--sin-limpiar-bordes` desactiva esta limpieza.
- **Tramado.** Para fotos, degradados o sombreados que la paleta no puede representar con un color plano:
  - `--tramado` o `--tramado floyd`: Floyd-Steinberg en serpentina. En cada píxel se elige el color de paleta más cercano según las referencias (igual que en color sólido) y el error que sobra se reparte entre los vecinos en luz lineal, porque mezclar colores en el lienzo es una media de luz. Es el de mejor fidelidad de color y el que más trazos necesita.
  - `--tramado atkinson`: difusión de Atkinson (6 vecinos a 1/8; descarta el 25% del error). Deja menos puntos y algo más de contraste.
  - `--tramado bayer`: trama ordenada con una matriz de Bayer de 8×8. Para cada píxel se busca la pareja de colores de la paleta cuya mezcla en luz lineal se parece más a su color y la matriz decide cuál de los dos toca. El resultado es un patrón regular de dos colores por zona; `--mapa` no se aplica en este modo.

El tramado descompone las zonas en muchos píxeles alternos, así que multiplica los trazos y el tiempo de dibujo. Para ilustraciones y line art suele quedar mejor y más rápido el color sólido; el tramado conviene para fotos y degradados. Usa `--no-dibujar --vista-previa vista.png` para comparar los resultados antes de dibujar.

## Notas

- Probado con Ryujinx 1.1.7 (2026-12-28) y Super Mario Maker 2 v3.0.3 en Linux con i3 y en Windows 11.
- En Windows la captura usa PrintWindow (funciona aunque la ventana esté tapada) y el mouse se mueve con la API de Win32.
- Al terminar no presiona "Aceptar"; eso queda en tus manos.
