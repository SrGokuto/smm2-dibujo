#!/usr/bin/env python3
"""
dibujar_smm2.py
Dibuja una imagen en el lienzo de comentarios de Super Mario Maker 2 que corre en Ryujinx.
Funciona en Linux (X11) y en Windows.

Cómo funciona
  1. Convierte la imagen a los 17 colores de la paleta del juego (320 x 180 píxeles) en CIELAB:
     color sólido por bloques de 4x con tonos de referencia por familia de color, o con
     tramado opcional (--tramado floyd/atkinson/bayer) para degradados y fotos.
  2. Lee el lienzo actual con una captura de pantalla.
  3. Dibuja con el lápiz de 1 px solo lo que falta, por filas, un color a la vez.
     Borra con el borrador de 1 px lo que sobra.
  4. Vuelve a capturar, compara píxel por píxel y corrige. Repite hasta que coincida.

Requisitos
  - Pillow y numpy (pip install -r requirements.txt).
  - Linux: sesión X11, python-xlib y xdotool. i3-msg es opcional (cambia de workspace).
  - Windows: pywin32 y mss (pip install -r requirements.txt); usa PrintWindow para capturar
    la ventana y la API de Win32 para el mouse.
  - Ryujinx en pantalla completa (F11), sin barra de menú ni barra de estado visibles.
  - Ryujinx con "acceso directo al mouse" DESACTIVADO (así el clic izquierdo es toque de pantalla).
  - El juego abierto en la pantalla de dibujo de comentarios.

Calibrado con Ryujinx 1.1.7 nightly (2026-12-28) y SMM2 v3.0.3. Si cambia la versión,
revisa con --diagnostico antes de dibujar.

Durante el dibujo no muevas el mouse: si el script detecta movimiento, se detiene.
Ctrl+C también lo detiene de forma segura (suelta el botón del mouse).
"""
import argparse
import ctypes
import json
import math
import os
import subprocess
import sys
import re
import time

import numpy as np
from PIL import Image, ImageOps

ES_WINDOWS = sys.platform.startswith("win")
if ES_WINDOWS:
    try:
        import mss
        import win32api
        import win32con
        import win32gui
        import win32ui
        WIN_LIBS_OK = True
    except ImportError:
        WIN_LIBS_OK = False
else:
    WIN_LIBS_OK = False


def _safe_print(*a, **kw):
    """print() tolerante a títulos de ventana con caracteres que la consola Windows no codifica."""
    try:
        print(*a, **kw)
    except UnicodeEncodeError:
        print(*(str(x).encode("ascii", "replace").decode() for x in a), **kw)

# --------------------------------------------------------------------------------------
# Constantes del juego
# --------------------------------------------------------------------------------------
LIENZO_W, LIENZO_H = 320, 180

# Toque de Ryujinx (espacio 1280x720) -> píxel del lienzo. Medido con barridos:
#   columna p recibe los toques x = 2p+319 y 2p+320 ; fila q recibe y = 2q+157 y 2q+158
TOQUE_X0, TOQUE_Y0 = 319, 157

# Posición del lienzo dentro de la imagen del juego (fracciones del ancho/alto).
# x: 480..1440 de 1920 ; y: 237..777 de 1080 (en 1080p, 3 px de pantalla por píxel del lienzo)
LIENZO_U0, LIENZO_V0 = 0.25, 79.0 / 360.0

# nombre, RGB, centro del círculo en coordenadas del juego (1280x720)
PALETA = [
    ("rojo",         (255, 0, 0),     (316.6, 606.0)),
    ("crema",        (255, 244, 208), (397.6, 606.0)),
    ("amarillo",     (255, 255, 0),   (478.6, 606.0)),
    ("verde",        (0, 255, 0),     (559.6, 606.0)),
    ("cian",         (0, 255, 255),   (639.6, 606.0)),
    ("lila",         (188, 99, 255),  (720.6, 606.0)),
    ("rosado",       (255, 193, 255), (801.6, 606.0)),
    ("gris",         (188, 188, 188), (882.6, 606.0)),
    ("blanco",       (255, 255, 255), (962.6, 606.0)),
    ("rojo_oscuro",  (188, 0, 0),     (356.6, 658.0)),
    ("cafe",         (173, 128, 71),  (437.6, 658.0)),
    ("naranja",      (255, 193, 0),   (518.6, 658.0)),
    ("verde_oscuro", (0, 188, 0),     (599.6, 658.0)),
    ("azul",         (0, 0, 255),     (679.6, 658.0)),
    ("morado",       (137, 0, 188),   (760.6, 658.0)),
    ("magenta",      (188, 0, 137),   (841.6, 658.0)),
    ("negro",        (0, 0, 0),       (922.6, 658.0)),
]
NOMBRES = [p[0] for p in PALETA]
RGB = np.array([p[1] for p in PALETA], dtype=np.int16)
BLANCO = NOMBRES.index("blanco")
RADIO_CIRCULO = 20.0  # en unidades del juego (el círculo mide ~25 de radio)

BOTON_LAPIZ_1 = (646.2, 66.0)      # lápiz más fino
BOTON_BORRADOR_1 = (974.4, 66.0)   # borrador más fino
MUESTRA_FONDO_BOTON = (-19.0, 19.0)  # desplazamiento dentro del botón para leer su fondo

# Pausas (s): tras mover, con el botón presionado, tras arrastrar, tras soltar
PAUSAS_BASE = (0.015, 0.025, 0.025, 0.015)  # medido: ~3x más rápido que (0.04, 0.07, 0.07, 0.04)
TOLERANCIA_COLOR = 20  # diferencia máxima por canal para reconocer un color de la paleta
RUTA_CALIBRACION = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibracion.json")


class Interrumpido(Exception):
    pass


# --------------------------------------------------------------------------------------
# Conversión de la imagen
# --------------------------------------------------------------------------------------
def _srgb_a_lab(rgb):
    c = np.asarray(rgb, dtype=np.float64) / 255.0
    lin = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    m = np.array([[0.4124564, 0.3575761, 0.1804375],
                  [0.2126729, 0.7151522, 0.0721750],
                  [0.0193339, 0.1191920, 0.9503041]])
    xyz = lin @ m.T / np.array([0.95047, 1.0, 1.08883])
    f = np.where(xyz > 0.008856, np.cbrt(xyz), 7.787 * xyz + 16.0 / 116.0)
    return np.stack([116.0 * f[..., 1] - 16.0,
                     500.0 * (f[..., 0] - f[..., 1]),
                     200.0 * (f[..., 1] - f[..., 2])], axis=-1)


# Tonos de referencia: además de su RGB exacto, cada color de la paleta "atrae" estos tonos.
# La paleta de SMM2 tiene huecos grandes (no hay piel, celeste ni rosa medio), y la distancia
# pura en CIELAB manda, por ejemplo, la piel al café o un azul medio a la lila. Estas
# referencias describen cada familia de color (piel, marrones, azules medios, rojos oscuros,
# verdes apagados...) para que el color de origen más cercano a cada referencia herede su
# color de paleta. Están repartidas para que ninguna invada la familia vecina: los rojos
# oscuros saturan a rojo_oscuro y no al café, y los azules medios al azul y no a la lila.
REFERENCIAS = {
    "rojo":         [(236, 12, 36), (220, 40, 40), (236, 52, 52), (235, 60, 75), (250, 70, 80)],
    "rojo_oscuro":  [(172, 4, 28), (140, 20, 20), (190, 25, 35), (150, 20, 30), (120, 12, 22), (105, 8, 18)],
    "crema":        [(255, 224, 189), (252, 216, 168), (244, 188, 140), (230, 170, 120), (255, 200, 180)],
    "cafe":         [(160, 110, 60), (148, 68, 28), (120, 80, 40), (135, 90, 55)],
    "naranja":      [(255, 140, 0), (236, 148, 12), (245, 160, 40)],
    "amarillo":     [(250, 230, 60), (244, 212, 4)],
    "verde":        [(40, 220, 60), (120, 230, 80), (170, 225, 90)],
    "verde_oscuro": [(40, 150, 60), (30, 130, 45)],
    "cian":         [(100, 200, 255), (60, 196, 236), (4, 164, 220), (0, 160, 170), (0, 128, 128)],
    "azul":         [(40, 60, 200), (20, 40, 140), (60, 90, 220), (85, 115, 232), (110, 140, 245)],
    "rosado":       [(255, 170, 200), (248, 160, 180), (240, 120, 160)],
    "magenta":      [(200, 40, 140)],
    "morado":       [(120, 40, 160), (100, 35, 145)],
    "lila":         [(180, 120, 220), (160, 105, 225)],
    "gris":         [(128, 128, 128), (200, 200, 200), (150, 150, 150)],
    "negro":        [(30, 30, 30), (45, 45, 50)],
}


def _prototipos(permitidos, mapa_extra):
    """Lista de (lab, índice de paleta) con los colores exactos, las referencias y el --mapa."""
    rgb, idx = [], []
    for k in permitidos:
        rgb.append(PALETA[k][1]); idx.append(k)
        for c in REFERENCIAS.get(NOMBRES[k], []):
            rgb.append(c); idx.append(k)
    for c, k in mapa_extra:
        if k in permitidos:
            rgb.append(c); idx.append(k)
    return _srgb_a_lab(np.array(rgb)), np.array(idx)


def _cuantizar_lab(lab, lab_pro, idx_pro, lote=16):
    """Vecino más cercano en CIELAB por bloques de filas para no usar mucha memoria."""
    h = lab.shape[0]
    out = np.empty(lab.shape[:2], dtype=np.int64)
    for y0 in range(0, h, lote):
        d = ((lab[y0:y0 + lote, :, None, :] - lab_pro[None, None, :, :]) ** 2).sum(-1)
        out[y0:y0 + lote] = idx_pro[d.argmin(-1)]
    return out


def cuantizar(rgb, permitidos, mapa_extra=()):
    """rgb (h,w,3) -> índices de la paleta (h,w). Color sólido: vecino más cercano en CIELAB
    entre los colores de la paleta y sus tonos de referencia (más el --mapa)."""
    lab_pro, idx_pro = _prototipos(permitidos, mapa_extra)
    return _cuantizar_lab(_srgb_a_lab(np.asarray(rgb, dtype=np.float64)), lab_pro, idx_pro)


def _srgb_a_lineal(rgb):
    """sRGB 0..255 -> luz lineal 0..1."""
    c = np.asarray(rgb, dtype=np.float64) / 255.0
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


# Matriz sRGB lineal -> XYZ (la misma que usa _srgb_a_lab), para clasificar dentro del bucle.
_M_XYZ = ((0.4124564, 0.3575761, 0.1804375),
          (0.2126729, 0.7151522, 0.0721750),
          (0.0193339, 0.1191920, 0.9503041))


def _difundir_error(rgb, lab_pro, idx_pro, metodo):
    """Tramado por difusión de error en luz lineal, en serpentina (una fila de izquierda a
    derecha y la siguiente al revés).

    El error se reparte en luz lineal porque mezclar dos colores en el lienzo (tinta y papel,
    o dos colores de paleta) es una media de luz, no de CIELAB. En cambio, el color que se
    elige en cada píxel es el del prototipo CIELAB más cercano al color actual: así las
    referencias y --mapa orientan la elección (piel -> crema, azul medio -> azul) igual que
    en color sólido, y el error que sobra se encarga de acercar el tono medio."""
    pro = [(float(L), float(a), float(b), int(k)) for (L, a, b), k in zip(lab_pro, idx_pro)]
    pal = _srgb_a_lineal(RGB).tolist()
    h, w, _ = rgb.shape
    estado = _srgb_a_lineal(rgb).tolist()
    out = [[0] * w for _ in range(h)]
    m0, m1, m2 = _M_XYZ
    cbrt = math.cbrt
    for y in range(h):
        fila = estado[y]
        par = (y % 2) == 0
        xs = range(w) if par else range(w - 1, -1, -1)
        dx = 1 if par else -1
        for x in xs:
            r, g, b = fila[x]
            rc = 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)
            gc = 0.0 if g < 0.0 else (1.0 if g > 1.0 else g)
            bc = 0.0 if b < 0.0 else (1.0 if b > 1.0 else b)
            xx = (m0[0] * rc + m0[1] * gc + m0[2] * bc) / 0.95047
            yy = m1[0] * rc + m1[1] * gc + m1[2] * bc
            zz = (m2[0] * rc + m2[1] * gc + m2[2] * bc) / 1.08883
            fx = cbrt(xx) if xx > 0.008856 else 7.787 * xx + 16.0 / 116.0
            fy = cbrt(yy) if yy > 0.008856 else 7.787 * yy + 16.0 / 116.0
            fz = cbrt(zz) if zz > 0.008856 else 7.787 * zz + 16.0 / 116.0
            L = 116.0 * fy - 16.0
            a = 500.0 * (fx - fy)
            bb = 200.0 * (fy - fz)
            mejor, k = 1e300, 0
            for Lp, ap, bp, kp in pro:
                dL = L - Lp
                da = a - ap
                db = bb - bp
                d = dL * dL + da * da + db * db
                if d < mejor:
                    mejor, k = d, kp
            out[y][x] = k
            pr, pg, pb = pal[k]
            er, eg, eb = r - pr, g - pg, b - pb
            if metodo == "atkinson":
                # 6 vecinos a 1/8: se descarta el 25% del error; quedan menos puntos y más
                # contraste
                vecinos = ((dx, 0, 1 / 8), (2 * dx, 0, 1 / 8), (-dx, 1, 1 / 8),
                           (0, 1, 1 / 8), (dx, 1, 1 / 8), (0, 2, 1 / 8))
            else:
                # Floyd-Steinberg: 7/16 adelante, 3/16 abajo-atrás, 5/16 abajo, 1/16 abajo-delante
                vecinos = ((dx, 0, 7 / 16), (-dx, 1, 3 / 16), (0, 1, 5 / 16), (dx, 1, 1 / 16))
            for ddx, ddy, peso in vecinos:
                xd = x + ddx
                yd = y + ddy
                if 0 <= xd < w and yd < h:
                    dest = estado[yd][xd]
                    dest[0] += er * peso
                    dest[1] += eg * peso
                    dest[2] += eb * peso
    return np.array(out, dtype=np.int64)


def _matriz_bayer(n=8):
    m = np.array([[0, 2], [3, 1]], dtype=np.float64)
    while m.shape[0] < n:
        m = np.block([[4 * m, 4 * m + 2], [4 * m + 3, 4 * m + 1]])
    return (m + 0.5) / (n * n)


def _tramar_bayer(rgb, permitidos, n=8):
    """Trama ordenada: para cada píxel se elige la pareja de colores de la paleta cuya mezcla
    en luz lineal mejor aproxima su color, y la matriz de Bayer decide cuál de los dos toca.
    El resultado es un patrón regular de dos colores por zona, sin difusión de error."""
    cand = np.array(permitidos, dtype=np.int64)
    pal = _srgb_a_lineal(RGB[cand].astype(np.float64))
    objetivo = _srgb_a_lineal(rgb)
    h, w, _ = objetivo.shape
    if len(cand) == 1:
        return np.full((h, w), cand[0], dtype=np.int64)
    ia, ib = np.triu_indices(len(cand), 1)
    A, B = pal[ia], pal[ib]
    AB = B - A
    den = (AB ** 2).sum(-1) + 1e-12
    bm = _matriz_bayer(n)
    ys, xs = np.meshgrid(np.arange(h), np.arange(w), indexing="ij")
    umbral = bm[ys % n, xs % n].reshape(-1)
    plano = objetivo.reshape(-1, 3)
    salida = np.empty(len(plano), dtype=np.int64)
    for i0 in range(0, len(plano), 1024):
        v = plano[i0:i0 + 1024, None, :]
        t = ((v - A[None]) * AB[None]).sum(-1) / den[None]
        tc = np.clip(t, 0.0, 1.0)
        proy = A[None] + tc[..., None] * AB[None]
        error = ((v - proy) ** 2).sum(-1)
        j = error.argmin(-1)
        tt = tc[np.arange(len(j)), j]
        salida[i0:i0 + 1024] = np.where(umbral[i0:i0 + 1024] < tt, cand[ib[j]], cand[ia[j]])
    return salida.reshape(h, w)


def tramar(rgb, permitidos, mapa_extra=(), metodo="floyd"):
    """rgb (h,w,3) -> índices de la paleta (h,w) con tramado ('floyd', 'atkinson' o 'bayer')."""
    if metodo not in ("floyd", "atkinson", "bayer"):
        raise ValueError(f"Método de tramado desconocido: {metodo!r}")
    if metodo == "bayer":
        return _tramar_bayer(rgb, permitidos)
    lab_pro, idx_pro = _prototipos(permitidos, mapa_extra)
    return _difundir_error(np.asarray(rgb, dtype=np.float64), lab_pro, idx_pro, metodo)


def limpiar_bordes(idx, rgb, lab_pro, idx_pro, umbral=15.0, margen=2.0, max_franja=2):
    """Quita las franjas finas (1-2 px) que deja el antialiasing al reducir la imagen.

    Un píxel es dudoso si su color de origen queda lejos del prototipo de su color asignado
    (es una mezcla, no un color real) y además está en una franja fina en horizontal y en
    vertical. Primero se reasigna al vecino cuyo color de origen se le parece más; si no hay
    uno claramente más cercano, toma el color más repetido entre sus vecinos. Los colores
    reales (cerca de algún prototipo de su color) no se tocan, así que una línea fina legítima
    se conserva. Se mide en CIELAB, que es donde se decidió el color."""
    out = idx.copy()
    h, w = out.shape
    lab = _srgb_a_lab(rgb)
    lab_pro = np.asarray(lab_pro)
    idx_pro = np.asarray(idx_pro)
    propio = np.zeros((h, w), dtype=np.float64)
    for k in np.unique(out):
        seleccion = out == k
        pr = lab_pro[idx_pro == k]
        if not len(pr):
            continue
        v = lab[seleccion]
        d = np.full(len(v), np.inf)
        for p in pr:
            d = np.minimum(d, ((v - p) ** 2).sum(-1))
        propio[seleccion] = np.sqrt(d)

    def franjas_finas():
        rh = np.empty((h, w), dtype=np.int16)
        for y in range(h):
            fila = out[y]
            cortes = np.flatnonzero(fila[1:] != fila[:-1]) + 1
            for a, b in zip(np.concatenate(([0], cortes)), np.concatenate((cortes, [w]))):
                rh[y, a:b] = b - a
        rv = np.empty((h, w), dtype=np.int16)
        for x in range(w):
            col = out[:, x]
            cortes = np.flatnonzero(col[1:] != col[:-1]) + 1
            for a, b in zip(np.concatenate(([0], cortes)), np.concatenate((cortes, [h]))):
                rv[a:b, x] = b - a
        return (rh <= max_franja) & (rv <= max_franja)

    def vecinos(y, x):
        for yy in range(max(0, y - 1), min(h, y + 2)):
            for xx in range(max(0, x - 1), min(w, x + 2)):
                yield yy, xx

    for _ in range(2):  # al vecino de color de origen más parecido
        candidatos = (propio > umbral) & franjas_finas()
        nuevo = out.copy()
        cambios = 0
        for y, x in zip(*np.where(candidatos)):
            p = out[y, x]
            mejor_d, mejor_k = np.inf, None
            for yy, xx in vecinos(y, x):
                k = out[yy, xx]
                if k == p:
                    continue
                d = float(np.sqrt(((lab[yy, xx] - lab[y, x]) ** 2).sum()))
                if d < mejor_d:
                    mejor_d, mejor_k = d, k
            if mejor_k is not None and mejor_d + margen < propio[y, x]:
                nuevo[y, x] = mejor_k
                cambios += 1
        out = nuevo
        if not cambios:
            break

    for _ in range(2):  # los que sigan dudosos: color más repetido entre los vecinos
        candidatos = (propio > umbral) & franjas_finas()
        nuevo = out.copy()
        cambios = 0
        for y, x in zip(*np.where(candidatos)):
            p = out[y, x]
            votos = {}
            for yy, xx in vecinos(y, x):
                k = int(out[yy, xx])
                if k != p:
                    votos[k] = votos.get(k, 0) + 1
            if not votos:
                continue
            maximo = max(votos.values())
            empatados = [k for k, v in votos.items() if v == maximo]
            if len(empatados) > 1:
                def dist_min(k):
                    return min(float(((lab[yy, xx] - lab[y, x]) ** 2).sum())
                               for yy, xx in vecinos(y, x) if out[yy, xx] == k)
                empatados.sort(key=dist_min)
            if maximo >= 2 or len(votos) == 1:
                nuevo[y, x] = empatados[0]
                cambios += 1
        out = nuevo
        if not cambios:
            break
    return out


def preparar_objetivo(args):
    """Devuelve la matriz objetivo (180,320) con índices de la paleta."""
    fondo = NOMBRES.index(args.fondo)
    objetivo = np.full((LIENZO_H, LIENZO_W), fondo, dtype=np.int64)
    if args.limpiar:
        objetivo[:] = BLANCO
        return objetivo
    permitidos = list(range(len(PALETA)))
    if args.colores:
        permitidos = [NOMBRES.index(c) for c in args.colores.split(",")]
    im = ImageOps.exif_transpose(Image.open(args.imagen))
    base = Image.new("RGBA", im.size, PALETA[fondo][1] + (255,))
    im = Image.alpha_composite(base, im.convert("RGBA")).convert("RGB")

    caja_w = args.ancho or LIENZO_W
    caja_h = args.alto or LIENZO_H
    iw, ih = im.size
    if args.ajuste == "estirar":
        w, h = caja_w, caja_h
    elif args.ajuste == "cubrir":
        esc = max(caja_w / iw, caja_h / ih)
        w, h = max(caja_w, round(iw * esc)), max(caja_h, round(ih * esc))
    else:  # contener
        esc = min(caja_w / iw, caja_h / ih)
        w, h = max(1, round(iw * esc)), max(1, round(ih * esc))
    mapa_extra = []
    for regla in filter(None, (args.mapa or "").split(";")):
        try:
            c, nombre = regla.split("=")
            mapa_extra.append((tuple(int(v) for v in c.split(",")), NOMBRES.index(nombre.strip())))
        except ValueError:
            sys.exit(f"Regla de --mapa inválida: {regla!r} (formato: R,G,B=color)")

    if args.tramado:
        filtro = Image.NEAREST if args.pixelado else (
            Image.BOX if iw >= w and ih >= h else Image.BILINEAR)
        im = im.resize((w, h), filtro)
        if args.ajuste == "cubrir":
            x0, y0 = (w - caja_w) // 2, (h - caja_h) // 2
            im = im.crop((x0, y0, x0 + caja_w, y0 + caja_h))
            w, h = caja_w, caja_h
        rgb = np.asarray(im, dtype=np.float64)
        idx = tramar(rgb, permitidos, mapa_extra, args.tramado)
    else:
        # Color sólido: se cuantiza a 4x y cada píxel final toma el color más votado de su
        # bloque. En empate decide el color de paleta más cercano en CIELAB al color medio del
        # bloque, no el orden de la paleta. Así los bordes mezclados no inventan colores.
        # Nunca se agranda con un filtro que genere halos: el factor es 4 (o 1 en pixel art).
        f = 1 if args.pixelado else 4
        if args.pixelado:
            filtro = Image.NEAREST
        elif iw >= w * f and ih >= h * f:
            filtro = Image.BOX       # reducir: promedio, sin halos
        else:
            filtro = Image.BILINEAR  # agrandar: sin sobreoscilaciones
        im = im.resize((w * f, h * f), filtro)
        if args.ajuste == "cubrir":
            x0, y0 = (w - caja_w) // 2 * f, (h - caja_h) // 2 * f
            im = im.crop((x0, y0, x0 + caja_w * f, y0 + caja_h * f))
            w, h = caja_w, caja_h
        rgb_hi = np.asarray(im, dtype=np.float64)
        lab_pro, idx_pro = _prototipos(permitidos, mapa_extra)
        idx_hi = _cuantizar_lab(_srgb_a_lab(rgb_hi), lab_pro, idx_pro)
        if f > 1:
            bloques = idx_hi.reshape(h, f, w, f)
            votos = np.stack([(bloques == k).sum(axis=(1, 3)) for k in permitidos])
            rgb_final = rgb_hi.reshape(h, f, w, f, 3).mean(axis=(1, 3))
            media = _srgb_a_lab(rgb_final)
            cand = np.array(permitidos, dtype=np.int64)
            pal_lab = _srgb_a_lab(RGB[cand].astype(np.float64))
            d = ((media[:, :, None, :] - pal_lab[None, None, :, :]) ** 2).sum(-1)
            d[votos.transpose(1, 2, 0) != votos.max(0)[:, :, None]] = np.inf
            idx = cand[d.argmin(-1)]
        else:
            idx = idx_hi
            rgb_final = rgb_hi
        if not args.sin_limpiar_bordes:
            idx = limpiar_bordes(idx, rgb_final, lab_pro, idx_pro)

    px = args.x if args.x is not None else (LIENZO_W - w) // 2
    py = args.y if args.y is not None else (LIENZO_H - h) // 2
    # recorta lo que quede fuera del lienzo
    sx0, sy0 = max(0, -px), max(0, -py)
    dx0, dy0 = max(0, px), max(0, py)
    cw = min(w - sx0, LIENZO_W - dx0)
    ch = min(h - sy0, LIENZO_H - dy0)
    if cw <= 0 or ch <= 0:
        sys.exit("La imagen queda fuera del lienzo con esa posición.")
    objetivo[dy0:dy0 + ch, dx0:dx0 + cw] = idx[sy0:sy0 + ch, sx0:sx0 + cw]
    return objetivo


def guardar_png(indices, ruta, escala=3):
    rgb = RGB[np.clip(indices, 0, None)].astype(np.uint8)
    rgb[indices < 0] = (255, 0, 255)
    Image.fromarray(rgb).resize((LIENZO_W * escala, LIENZO_H * escala), Image.NEAREST).save(ruta)


# --------------------------------------------------------------------------------------
# Acceso al sistema: ventana, mouse y captura (Linux/X11 y Windows)
# --------------------------------------------------------------------------------------
class SistemaX11:
    def __init__(self):
        from Xlib import X, display
        from Xlib.ext import xtest
        self.X, self.xtest = X, xtest
        self.d = display.Display()
        self.root = self.d.screen().root

    def buscar(self, titulo):
        try:
            ids = subprocess.check_output(["xdotool", "search", "--name", titulo], text=True).split()
        except (OSError, subprocess.CalledProcessError):
            ids = []
        return int(ids[0]) if ids else None

    def geometria(self, wid):
        """Área de la ventana en coordenadas de pantalla: x, y, ancho, alto."""
        g = subprocess.check_output(["xdotool", "getwindowgeometry", "--shell", str(wid)], text=True)
        v = dict(l.split("=", 1) for l in g.split())
        return int(v["X"]), int(v["Y"]), int(v["WIDTH"]), int(v["HEIGHT"])

    def capturar(self, x, y, w, h):
        raw = self.root.get_image(x, y, w, h, self.X.ZPixmap, 0xFFFFFFFF)
        return Image.frombytes("RGB", (w, h), raw.data, "raw", "BGRX")

    def activa(self, wid):
        atom = self.d.intern_atom("_NET_ACTIVE_WINDOW")
        prop = self.root.get_full_property(atom, self.X.AnyPropertyType)
        return bool(prop) and prop.value[0] == wid

    def enfocar(self, wid):
        try:
            subprocess.run(["i3-msg", "-q", f"[id={wid}] focus"], check=True)
        except (OSError, subprocess.CalledProcessError):
            subprocess.run(["xdotool", "windowactivate", "--sync", str(wid)])

    def mover(self, x, y):
        self.xtest.fake_input(self.d, self.X.MotionNotify, x=int(x), y=int(y))
        self.d.sync()

    def boton(self, presionar):
        self.xtest.fake_input(self.d, self.X.ButtonPress if presionar else self.X.ButtonRelease, 1)
        self.d.sync()

    def puntero(self):
        p = self.root.query_pointer()
        return p.root_x, p.root_y

    def workspace_actual(self):
        try:
            ws = json.loads(subprocess.check_output(["i3-msg", "-t", "get_workspaces"], text=True))
            return next((w["name"] for w in ws if w["focused"]), None)
        except (OSError, subprocess.CalledProcessError, ValueError):
            return None

    def volver_workspace(self, nombre):
        if nombre:
            subprocess.run(["i3-msg", "-q", f"workspace {nombre}"])


class SistemaWindows:
    def __init__(self):
        if not WIN_LIBS_OK:
            sys.exit("En Windows faltan librerías: ejecuta  pip install pywin32 mss pillow numpy")
        # Coordenadas en píxeles físicos aunque Windows tenga escalado (125 %, 150 %, ...)
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
        self.hwnd = None

    def buscar(self, titulo):
        """Busca la ventana del juego de Ryujinx.

        Acepta un regex (p. ej. "Ryujinx" o "Ryujinx.*MARIO MAKER 2"), ignora la ventana
        de consola/log de Ryujinx y prefiere la ventana grande del juego. En Windows el
        título del juego trae saltos de línea, por eso se compila con re.DOTALL.
        """
        try:
            patron = re.compile(titulo, re.IGNORECASE | re.DOTALL)
        except re.error:
            patron = re.compile(re.escape(titulo), re.IGNORECASE | re.DOTALL)
        candidatos = []

        def revisar(hwnd, _):
            if not (win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd)):
                return True
            try:
                title = win32gui.GetWindowText(hwnd)
            except Exception:
                return True
            if not title or not patron.search(title):
                return True
            try:
                cls = win32gui.GetClassName(hwnd)
            except Exception:
                cls = ""
            if cls in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"):
                return True  # consola clásica o Windows Terminal
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            w, h = right - left, bottom - top
            if w < 320 or h < 180:
                return True  # ventana minúscula/minimizada
            tl = title.lower()
            es_consola = any(k in tl for k in ("console", "consola", "log de", "ryujinx.exe"))
            score = w * h
            if "mario maker" in tl:
                score += 10_000_000  # el título del juego manda
            if not es_consola:
                score += 1_000_000
            candidatos.append((score, hwnd, title))
            return True

        win32gui.EnumWindows(revisar, None)
        if not candidatos:
            return None
        candidatos.sort(key=lambda c: c[0], reverse=True)
        for _, hwnd, title in candidatos:
            _safe_print(f"Ventana candidata: {title!r}")
        _, hwnd, title = candidatos[0]
        _safe_print(f"Usando ventana: {title!r}")
        self.hwnd = hwnd
        return hwnd

    def geometria(self, hwnd):
        """Rectángulo de la ventana en coordenadas de pantalla: x, y, ancho, alto."""
        self.hwnd = hwnd
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        return left, top, right - left, bottom - top

    def _capturar_printwindow(self, w, h):
        """Captura el contenido de la ventana aunque esté tapada por otra. Devuelve RGB o None."""
        hwndDC = srcDC = memDC = bmp = None
        try:
            hwndDC = win32gui.GetWindowDC(self.hwnd)
            srcDC = win32ui.CreateDCFromHandle(hwndDC)
            memDC = srcDC.CreateCompatibleDC()
            bmp = win32ui.CreateBitmap()
            bmp.CreateCompatibleBitmap(srcDC, w, h)
            memDC.SelectObject(bmp)
            if not ctypes.windll.user32.PrintWindow(self.hwnd, memDC.GetSafeHdc(), 2):
                return None
            bits = bmp.GetBitmapBits(True)
            arr = np.frombuffer(bits, dtype=np.uint8).reshape(h, w, 4)[:, :, :3][:, :, ::-1]
            return arr.copy()
        except Exception:
            return None
        finally:
            try:
                if bmp is not None:
                    win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
            try:
                if memDC is not None:
                    memDC.DeleteDC()
                if srcDC is not None:
                    srcDC.DeleteDC()
                if hwndDC is not None:
                    win32gui.ReleaseDC(self.hwnd, hwndDC)
            except Exception:
                pass

    def _capturar_pantalla(self, x, y, w, h):
        """Captura la región de pantalla que ocupa la ventana (necesita que esté visible)."""
        with mss.MSS() as sct:
            img = np.array(sct.grab({"left": int(x), "top": int(y), "width": int(w), "height": int(h)}))
        return img[:, :, :3][:, :, ::-1].copy()  # BGRA -> RGB

    def capturar(self, x, y, w, h):
        if self.hwnd:
            left, top, right, bottom = win32gui.GetWindowRect(self.hwnd)
            if (right - left, bottom - top) == (w, h):
                img = self._capturar_printwindow(w, h)
                if img is not None and img.any():
                    return img
        return self._capturar_pantalla(x, y, w, h)

    def activa(self, hwnd):
        return win32gui.GetForegroundWindow() == hwnd

    def enfocar(self, hwnd):
        """Trae la ventana al frente. Windows solo deja usar SetForegroundWindow al proceso
        que ya tiene el foco; si se lanzó desde una terminal, pulsar ALT desbloquea el cambio."""
        for _ in range(3):
            if win32gui.GetForegroundWindow() == hwnd:
                return True
            try:
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
            if win32gui.GetForegroundWindow() == hwnd:
                return True
            try:
                win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
                win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(hwnd)
                win32gui.BringWindowToTop(hwnd)
            except Exception:
                pass
            time.sleep(0.2)
        return win32gui.GetForegroundWindow() == hwnd

    def mover(self, x, y):
        win32api.SetCursorPos((int(x), int(y)))

    def boton(self, presionar):
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN if presionar else win32con.MOUSEEVENTF_LEFTUP,
                             0, 0, 0, 0)

    def puntero(self):
        return win32api.GetCursorPos()

    def workspace_actual(self):
        return None

    def volver_workspace(self, nombre):
        pass


def crear_sistema():
    return SistemaWindows() if ES_WINDOWS else SistemaX11()


# --------------------------------------------------------------------------------------
# Ventana de Ryujinx: geometría del juego y tablas píxel <-> pantalla
# --------------------------------------------------------------------------------------
class Ryujinx:
    def __init__(self, titulo):
        self.so = crear_sistema()
        self.wid = self.so.buscar(titulo)
        if not self.wid:
            sys.exit(f"No encontré la ventana de Ryujinx (título que coincida con: {titulo}).")
        self.toque_x0, self.toque_y0 = TOQUE_X0, TOQUE_Y0
        self.lineal = None  # {"x": [c, k], "y": [c, k]} en píxeles de pantalla relativos a la ventana
        self.geometria()

    def clave(self):
        return f"{self.ww}x{self.wh}"

    def cargar_calibracion(self):
        try:
            with open(RUTA_CALIBRACION, encoding="utf-8") as f:
                datos = json.load(f)
        except (OSError, ValueError):
            return False
        if not isinstance(datos.get(self.clave()), dict):
            return False
        self.lineal = datos[self.clave()]
        self.geometria()
        aj = self.lineal.get("ajustes", {})
        for p, v in aj.get("x", {}).items():
            self.ix[int(p)] = v
        for q, v in aj.get("y", {}).items():
            self.iy[int(q)] = v
        self.actualizar_toques()
        return True

    def guardar_calibracion(self):
        if self.lineal is None:
            return
        try:
            with open(RUTA_CALIBRACION, encoding="utf-8") as f:
                datos = json.load(f)
        except (OSError, ValueError):
            datos = {}
        self.lineal["ajustes"] = {
            "x": {str(p): int(v) for p, v in enumerate(self.ix) if v},
            "y": {str(q): int(v) for q, v in enumerate(self.iy) if v},
        }
        datos[self.clave()] = self.lineal
        with open(RUTA_CALIBRACION, "w", encoding="utf-8") as f:
            json.dump(datos, f, indent=1)

    def geometria(self):
        self.wx, self.wy, self.ww, self.wh = self.so.geometria(self.wid)
        ww, wh = self.ww, self.wh
        # Igual que Ryujinx (IMouse.GetScreenPosition) con relación 16:9
        if ww > wh * 1280 / 720:
            self.SW, self.SH = int(wh * 1280.0) // 720, wh
        else:
            self.SW, self.SH = ww, (ww * 720) // 1280
        self.SX0, self.SY0 = (ww - self.SW) >> 1, (wh - self.SH) >> 1

        # Tabla píxel -> coordenada de pantalla para tocar (centro del rango que cae en ese píxel)
        cols = {}
        for s in range(self.SX0, self.SX0 + self.SW):
            p = ((s - self.SX0) * 1280 // self.SW - self.toque_x0) // 2
            cols.setdefault(p, []).append(s)
        filas = {}
        for s in range(self.SY0, self.SY0 + self.SH):
            q = ((s - self.SY0) * 720 // self.SH - self.toque_y0) // 2
            filas.setdefault(q, []).append(s)
        if self.lineal:
            # calibración medida: el píxel v ocupa [c + v*k, c + (v+1)*k) en pantalla
            def grupos(c, k, n):
                g = {}
                for v in range(n):
                    lo, hi = c + v * k, c + (v + 1) * k
                    # un píxel de margen a cada lado: la rejilla del juego no es exactamente lineal
                    g[v] = list(range(int(np.ceil(lo)) - 1, int(np.ceil(hi)) + 1))
                return g
            cols = grupos(*self.lineal["x"], LIENZO_W)
            filas = grupos(*self.lineal["y"], LIENZO_H)
        if any(not cols.get(p) for p in range(LIENZO_W)) or any(not filas.get(q) for q in range(LIENZO_H)):
            sys.exit("La ventana es demasiado pequeña: hay píxeles del lienzo que no se pueden tocar.")

        # candidatos ordenados por posición; ix/iy = desplazamiento desde el del centro
        self.cand_x = [[self.wx + s for s in sorted(cols[p])] for p in range(LIENZO_W)]
        self.cand_y = [[self.wy + s for s in sorted(filas[q])] for q in range(LIENZO_H)]
        if getattr(self, "ix", None) is None or len(self.ix) != LIENZO_W:
            self.ix = np.zeros(LIENZO_W, dtype=int)
            self.iy = np.zeros(LIENZO_H, dtype=int)
        self.actualizar_toques()

        # Tabla píxel -> punto de muestreo en la captura (relativo a la ventana)
        self.muestra_x = np.floor(self.SX0 + (LIENZO_U0 + (np.arange(LIENZO_W) + 0.5) / 640.0) * self.SW).astype(int)
        self.muestra_y = np.floor(self.SY0 + (LIENZO_V0 + (np.arange(LIENZO_H) + 0.5) / 360.0) * self.SH).astype(int)
        return (self.wx, self.wy, self.ww, self.wh)

    @staticmethod
    def _elegir(c, d):
        base = (len(c) - 1) // 2
        return c[min(max(base + int(d), 0), len(c) - 1)]

    def actualizar_toques(self):
        self.toque_x = np.array([self._elegir(c, self.ix[p]) for p, c in enumerate(self.cand_x)])
        self.toque_y = np.array([self._elegir(c, self.iy[q]) for q, c in enumerate(self.cand_y)])

    def juego_a_ventana(self, gx, gy):
        return (self.SX0 + int((gx + 0.5) * self.SW / 1280), self.SY0 + int((gy + 0.5) * self.SH / 720))

    def juego_a_pantalla(self, gx, gy):
        x, y = self.juego_a_ventana(gx, gy)
        return self.wx + x, self.wy + y

    def zona_neutra(self):
        """Punto de la ventana sin botones ni lienzo, para dejar el puntero al capturar."""
        return self.juego_a_pantalla(120.0, 400.0)

    def capturar(self):
        img = self.so.capturar(self.wx, self.wy, self.ww, self.wh)
        return np.asarray(img).astype(np.int16)

    def activa(self):
        return self.so.activa(self.wid)

    def mover(self, x, y):
        self.so.mover(x, y)

    def boton(self, presionar):
        self.so.boton(presionar)

    def puntero(self):
        return self.so.puntero()


def enfocar(ryu):
    ryu.so.enfocar(ryu.wid)
    time.sleep(0.6)


# --------------------------------------------------------------------------------------
# Lectura del estado del juego
# --------------------------------------------------------------------------------------
def leer_lienzo(ryu, img):
    """Índices de la paleta por píxel; -1 donde no se reconoce (cursor del juego u otra cosa)."""
    px = img[ryu.muestra_y[:, None], ryu.muestra_x[None, :]]
    dif = np.abs(px[:, :, None, :] - RGB[None, None, :, :]).max(-1)
    mejor = dif.argmin(-1)
    idx = np.where(dif.min(-1) <= TOLERANCIA_COLOR, mejor, -1)
    m = idx < 0
    d = m.copy()  # dilatar 1 px: los bordes del cursor pueden mezclarse con colores válidos
    d[1:, :] |= m[:-1, :]; d[:-1, :] |= m[1:, :]
    d[:, 1:] |= m[:, :-1]; d[:, :-1] |= m[:, 1:]
    d[1:, 1:] |= m[:-1, :-1]; d[:-1, :-1] |= m[1:, 1:]
    d[1:, :-1] |= m[:-1, 1:]; d[:-1, 1:] |= m[1:, :-1]
    idx[d] = -1
    return idx


def fraccion_circulo(ryu, img, k):
    gx, gy = PALETA[k][2]
    cx, cy = ryu.juego_a_ventana(gx, gy)
    r = int(RADIO_CIRCULO * ryu.SW / 1280)
    zona = img[cy - r:cy + r + 1, cx - r:cx + r + 1]
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    disco = xx ** 2 + yy ** 2 <= r * r
    ok = np.abs(zona - RGB[k]).max(-1) <= 12
    return float(ok[disco].mean())


def color_seleccionado(ryu, img):
    """Índice del color seleccionado (el círculo con el icono del lápiz), o None si no es claro."""
    fr = np.array([fraccion_circulo(ryu, img, k) for k in range(len(PALETA))])
    orden = np.argsort(fr)
    if fr[orden[0]] < 0.9 and fr[orden[1]] >= 0.95:
        return int(orden[0])
    return None


def fondo_boton(ryu, img, boton):
    x, y = ryu.juego_a_ventana(boton[0] + MUESTRA_FONDO_BOTON[0], boton[1] + MUESTRA_FONDO_BOTON[1])
    return img[y - 1:y + 2, x - 1:x + 2].reshape(-1, 3).mean(0)


def herramienta(ryu, img):
    """'lapiz' si el lápiz fino está activo, 'borrador' si el borrador fino lo está, si no None."""
    oscuro = lambda c: c.sum() < 350
    claro = lambda c: c.min() > 230
    l, b = fondo_boton(ryu, img, BOTON_LAPIZ_1), fondo_boton(ryu, img, BOTON_BORRADOR_1)
    if oscuro(l) and claro(b):
        return "lapiz"
    if oscuro(b) and claro(l):
        return "borrador"
    return None


def verificar_pantalla(ryu, img):
    """Confirma que se ve la pantalla de dibujo antes de tocar nada."""
    fr = [fraccion_circulo(ryu, img, k) for k in range(len(PALETA))]
    reconocidos = sum(f >= 0.95 for f in fr)
    return reconocidos >= len(PALETA) - 1, fr


# --------------------------------------------------------------------------------------
# Dibujo
# --------------------------------------------------------------------------------------
class Mano:
    def __init__(self, ryu, pausa):
        self.ryu = ryu
        self.t_mover, self.t_presion, self.t_arrastre, self.t_soltar = pausa
        self.ultima = None
        self.presionado = False
        self.trazos = 0
        self.factor = 1.0
        self.geom = (ryu.wx, ryu.wy, ryu.ww, ryu.wh)

    def _control(self):
        if self.ultima is not None:
            x, y = self.ryu.puntero()
            if abs(x - self.ultima[0]) > 1 or abs(y - self.ultima[1]) > 1:
                raise Interrumpido("Detecté movimiento del mouse. Me detuve para no dibujar donde no es.")

    def _activa(self):
        if not self.ryu.activa():
            raise Interrumpido("La ventana de Ryujinx dejó de estar activa.")

    def _seguridad(self):
        self._activa()
        if self.ryu.geometria() != self.geom:
            raise Interrumpido("La ventana de Ryujinx cambió de posición o tamaño.")

    def mover(self, x, y):
        self._control()
        self.ryu.mover(x, y)
        self.ultima = (x, y)

    def soltar(self):
        if self.presionado:
            self.ryu.boton(False)
            self.presionado = False

    def tocar(self, x, y):
        self._activa()
        self.mover(x, y); time.sleep(self.t_mover)
        self.ryu.boton(True); self.presionado = True
        time.sleep(self.t_presion)
        self.soltar(); time.sleep(self.t_soltar)

    def trazo(self, q, p0, p1, rematar=True):
        """Tramo horizontal p0..p1 en la fila q. Los toques sueltos son exactos; en un arrastre el
        juego a veces no pinta el último píxel. Con rematar=True el extremo final se asegura con
        un toque (se usa en las rondas de corrección; en la primera ronda se omite por velocidad)."""
        self._activa()
        if self.trazos % 40 == 0:
            self._seguridad()
        y = self.ryu.toque_y[q]
        if p1 - p0 <= 1:
            for p in range(p0, p1 + 1):
                self.tocar(self.ryu.toque_x[p], y)
        else:
            self.mover(self.ryu.toque_x[p0], y); time.sleep(self.t_mover)
            self.ryu.boton(True); self.presionado = True
            time.sleep(self.t_presion)
            self.mover(self.ryu.toque_x[p1], y); time.sleep(self.t_arrastre)
            self.soltar(); time.sleep(self.t_soltar)
            if rematar:
                self.tocar(self.ryu.toque_x[p1], y)
        self.trazos += 1

    def escalar_pausas(self, factor):
        self.t_mover, self.t_presion, self.t_arrastre, self.t_soltar = (
            t * factor for t in (self.t_mover, self.t_presion, self.t_arrastre, self.t_soltar))

    def apartar(self):
        self.mover(*self.ryu.zona_neutra())
        time.sleep(0.15)


def capturar_limpio(mano):
    mano.apartar()
    return mano.ryu.capturar()


def seleccionar(mano, modo, color=None, intentos=3):
    """modo 'lapiz' (con color) o 'borrador'. Verifica con captura."""
    ryu = mano.ryu
    for _ in range(intentos):
        img = capturar_limpio(mano)
        ok_h = herramienta(ryu, img) == modo
        ok_c = modo == "borrador" or color_seleccionado(ryu, img) == color
        if ok_h and ok_c:
            return
        if not ok_h:
            mano.tocar(*ryu.juego_a_pantalla(*(BOTON_LAPIZ_1 if modo == "lapiz" else BOTON_BORRADOR_1)))
            time.sleep(0.2)
        if modo == "lapiz":
            img = capturar_limpio(mano)
            if color_seleccionado(ryu, img) != color:
                mano.tocar(*ryu.juego_a_pantalla(*PALETA[color][2]))
                time.sleep(0.2)
    img = capturar_limpio(mano)
    if herramienta(ryu, img) == modo and (modo == "borrador" or color_seleccionado(ryu, img) == color):
        return
    raise Interrumpido(f"No pude seleccionar {modo}{' ' + NOMBRES[color] if color is not None else ''}.")


def segmentos(objetivo, actual, valor):
    """Tramos horizontales máximos donde objetivo == valor y al menos un píxel no coincide."""
    out = []
    for q in range(LIENZO_H):
        fila_o, fila_a = objetivo[q], actual[q]
        p = 0
        while p < LIENZO_W:
            if fila_o[p] != valor:
                p += 1
                continue
            p0 = p
            while p < LIENZO_W and fila_o[p] == valor:
                p += 1
            if np.any(fila_a[p0:p] != valor):
                out.append((q, p0, p - 1))
    return out


def _segmentos_capas(propio, falta, pasable):
    """Tramos que empiezan y terminan en píxeles de este color, pueden cruzar píxeles 'pasables'
    (de un color que se pinta después en esta misma ronda) y contienen algo por pintar."""
    out = []
    for q in range(LIENZO_H):
        pr, fa, pa = propio[q], falta[q], pasable[q]
        p = 0
        while p < LIENZO_W:
            if not pr[p]:
                p += 1
                continue
            a = ult = p
            hay_falta = False
            while p < LIENZO_W and (pr[p] or pa[p]):
                if pr[p]:
                    ult = p
                    hay_falta |= bool(fa[p])
                p += 1
            if hay_falta:
                out.append((q, a, ult))
            p = ult + 1
    return out


def plan(objetivo, actual, pintar_blanco, capas=True):
    """Borrador primero (tramos exactos). Luego los colores de mayor a menor área: un tramo puede
    pasar por encima de píxeles que todavía faltan y que se pintan después con otro color, así una
    zona grande sale en un solo trazo aunque tenga detalles encima. Nunca cruza píxeles ya correctos."""
    tareas = []
    if not pintar_blanco:
        s = segmentos(objetivo, actual, BLANCO)
        if s:
            tareas.append(("borrador", None, s))
    pendiente = actual != objetivo
    colores = [k for k in range(len(PALETA)) if (k != BLANCO or pintar_blanco)
               and ((objetivo == k) & pendiente).any()]
    orden = sorted(colores, key=lambda k: -int((objetivo == k).sum()))
    for i, k in enumerate(orden):
        if capas:
            pasable = np.isin(objetivo, orden[i + 1:]) & pendiente
        else:
            pasable = np.zeros_like(pendiente)
        s = _segmentos_capas(objetivo == k, pendiente, pasable)
        if s:
            tareas.append(("lapiz", k, s))
    return tareas


def _uniforme(objetivo, radio=1):
    """Máscara de píxeles cuyo vecindario (radio x radio) tiene el mismo color objetivo."""
    ok = np.ones((LIENZO_H, LIENZO_W), dtype=bool)
    for dq in range(-radio, radio + 1):
        for dp in range(-radio, radio + 1):
            if dq == 0 and dp == 0:
                continue
            igual = np.ones_like(ok)  # los vecinos fuera del lienzo no cuentan
            q0, q1 = max(0, -dq), min(LIENZO_H, LIENZO_H - dq)
            p0, p1 = max(0, -dp), min(LIENZO_W, LIENZO_W - dp)
            igual[q0:q1, p0:p1] = (objetivo[q0:q1, p0:p1] ==
                                   objetivo[q0 + dq:q1 + dq, p0 + dp:p1 + dp])
            ok &= igual
    return ok


def mover_cursor_juego(mano, objetivo, actual, pintar_blanco, desconocidos):
    """Toca un píxel ya correcto, lejos del cursor del juego, para que el cursor deje de tapar.
    Usa el lápiz fino (1 píxel) con el color que el píxel ya tiene, así no cambia el dibujo.
    No sirve el borrador: su goma pinta un bloque de 4x4 que el propio cursor taparía."""
    ys, xs = np.nonzero(desconocidos)
    y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
    correcto = (actual == objetivo)
    qq, pp = np.mgrid[0:LIENZO_H, 0:LIENZO_W]
    dist = np.maximum(np.maximum(y0 - qq, qq - y1), np.maximum(x0 - pp, pp - x1))
    base = correcto & (dist >= 15)
    cand = base & _uniforme(objetivo, 1)
    if not cand.any():
        cand = base
    if not cand.any():
        return False
    # preferir píxeles blancos si no se pinta el blanco, y cercanos al centro
    pref = cand & (objetivo == BLANCO) if not pintar_blanco else cand
    if pref.any():
        cand = pref
    cq, cp = np.nonzero(cand)
    i = int(np.argmin((cq - 90) ** 2 + (cp - 160) ** 2))
    q, p = int(cq[i]), int(cp[i])
    k = int(objetivo[q, p])
    seleccionar(mano, "lapiz", k)
    mano.tocar(mano.ryu.toque_x[p], mano.ryu.toque_y[q])
    return True


def leer_estado(mano, objetivo, pintar_blanco):
    """Lee el lienzo; si el cursor del juego tapa algo, lo aparta y completa la lectura."""
    img = capturar_limpio(mano)
    actual = leer_lienzo(mano.ryu, img)
    desconocidos = actual < 0
    if desconocidos.any() and mover_cursor_juego(mano, objetivo, actual, pintar_blanco, desconocidos):
        img2 = capturar_limpio(mano)
        actual2 = leer_lienzo(mano.ryu, img2)
        combinado = np.where(actual2 >= 0, actual2, actual)
        return combinado, img2
    return actual, img


def _zona_blanca(actual, alto, ancho, cerca):
    """Esquina (q, p) del bloque blanco alto x ancho más cercano a 'cerca', o None."""
    b = np.pad((actual == BLANCO).astype(np.int32), ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    suma = b[alto:, ancho:] - b[:-alto, ancho:] - b[alto:, :-ancho] + b[:-alto, :-ancho]
    qs, ps = np.nonzero(suma == alto * ancho)
    if len(qs) == 0:
        return None
    i = int(np.argmin((qs - cerca[0]) ** 2 + (ps - cerca[1]) ** 2))
    return int(qs[i]), int(ps[i])


def calibrar(mano):
    """Dibuja puntos en píxeles de pantalla consecutivos (en zonas blancas de los extremos del
    lienzo), mide en qué píxel cae cada uno y ajusta la relación toque -> píxel."""
    ryu = mano.ryu
    N = 12
    actual, _ = leer_estado(mano, np.full((LIENZO_H, LIENZO_W), BLANCO), False)
    seleccionar(mano, "lapiz", NOMBRES.index("negro"))
    pendientes = []  # (eje, s_rel, fila/columna fija de búsqueda, zona)
    # zonas disjuntas entre sí (si se cruzan, los puntos de una ensucian la lectura de la otra)
    zonas = (("x", (150, 8)), ("x", (150, 160)), ("x", (150, 302)),
             ("y", (2, 140)), ("y", (90, 270)), ("y", (174, 60)))
    for eje, cerca in zonas:
        alto, ancho = (3 * N + 2, 10) if eje == "x" else (10, 3 * N + 2)
        z = _zona_blanca(actual, alto, ancho, cerca)
        if z is None:
            raise Interrumpido("No encontré zonas blancas para calibrar. Limpia el lienzo (--limpiar).")
        q0, p0 = z
        for k in range(N):
            if eje == "x":
                s = int(ryu.toque_x[p0 + 3]) - ryu.wx + k - N // 2 + 3
                q = q0 + 1 + 3 * k
                mano.tocar(ryu.wx + s, ryu.toque_y[q])
                pendientes.append(("x", s, q, z))
            else:
                s = int(ryu.toque_y[q0 + 3]) - ryu.wy + k - N // 2 + 3
                p = p0 + 1 + 3 * k
                mano.tocar(ryu.toque_x[p], ryu.wy + s)
                pendientes.append(("y", s, p, z))
    img = capturar_limpio(mano)
    leido = leer_lienzo(ryu, img)
    negro = NOMBRES.index("negro")
    obs = {"x": [], "y": []}
    for eje, s, fijo, (q0, p0) in pendientes:
        if eje == "x":
            zona = leido[fijo - 1:fijo + 2, p0:p0 + 10]
            hits = [p0 + j for j in range(zona.shape[1]) if (zona[:, j] == negro).any()]
        else:
            zona = leido[q0:q0 + 10, fijo - 1:fijo + 2]
            hits = [q0 + i for i in range(zona.shape[0]) if (zona[i, :] == negro).any()]
        if len(hits) == 1:
            obs[eje].append((s, hits[0]))
    res = {}
    for eje in ("x", "y"):
        if len(obs[eje]) < 3 * N - 2:
            raise Interrumpido(f"Calibración incompleta en {eje}: solo leí {len(obs[eje])} de {3 * N} puntos.")
        # bordes: donde el píxel cambia de v a v+1 entre dos posiciones de pantalla consecutivas
        o = sorted(obs[eje])
        bordes = [(b[1], a[0] + 0.5) for a, b in zip(o, o[1:]) if b[0] == a[0] + 1 and b[1] == a[1] + 1]
        if len(bordes) < 6:
            raise Interrumpido(f"Muy pocos bordes medidos en {eje}: {o}")
        v = np.array([b[0] for b in bordes], dtype=np.float64)
        s = np.array([b[1] for b in bordes], dtype=np.float64)
        k, c = np.polyfit(v, s, 1)  # inicio del píxel v = c + k*v
        err = np.abs(s - (c + k * v)).max()
        res[eje] = [float(c), float(k)]
        print(f"  calibración {eje}: inicio {c:.3f}, escala {k:.5f} px/píxel, "
              f"desvío máx {err:.2f} px ({len(bordes)} bordes)", flush=True)
    ryu.lineal = res
    ryu.geometria()
    ryu.guardar_calibracion()


def aprender(ryu, objetivo, actual, intentados):
    """Ajusta el punto de toque de filas y columnas según lo que quedó mal en la ronda anterior.
    intentados: (fila, p0, p1, valor) con valor = color pintado (BLANCO para el borrador).

    1. Culpable en una fila vecina: si en (q, p) aparece el color c sin corresponder y la fila
       q±1 tenía un trazo de c que cubría p, ese trazo cayó corrido: se mueve hacia el otro lado.
    2. Un tramo que falta casi entero y sin pista de dónde cayó: se prueba otro punto.
    3. Extremo que falla dos rondas seguidas: se prueba otro punto para esa columna."""
    if not hasattr(ryu, "fallos_col"):
        ryu.fallos_col = {}
    conocido = actual >= 0
    mal = conocido & (actual != objetivo)
    cubre = {}
    for q, p0, p1, v in intentados:
        cubre.setdefault((q, v), []).append((p0, p1))
    # Un trazo corrido deja casi todo su largo en la fila vecina; un trazo unido por error al
    # siguiente (diagonal) deja solo unos pocos píxeles por fila y no debe mover la fila.
    mover_y = {}
    for (q2, c), tramos in cubre.items():
        for a, b in tramos:
            largo = b - a + 1
            if largo < 3:
                continue
            for q in (q2 - 1, q2 + 1):
                if not 0 <= q < LIENZO_H:
                    continue
                n = int((mal[q, a:b + 1] & (actual[q, a:b + 1] == c)).sum())
                if n >= max(3, 0.6 * largo):
                    mover_y[q2] = -1 if q > q2 else 1   # cayó más abajo -> subir; arriba -> bajar
    cols = set()
    for q, p0, p1, v in intentados:
        tramo_mal = mal[q, p0:p1 + 1]
        if not tramo_mal.any():
            continue
        con = conocido[q, p0:p1 + 1]
        interior = tramo_mal[1:-1][con[1:-1]] if p1 - p0 >= 2 else np.array([])
        if len(interior) >= 3 and interior.mean() > 0.5:
            mover_y.setdefault(q, 0)          # dirección desconocida
        elif p1 > p0:
            if tramo_mal[0]:
                cols.add(p0)
            if tramo_mal[-1]:
                cols.add(p1)
    ciclo = {0: -1, -1: 1, 1: 0}
    for q, d in mover_y.items():
        ryu.iy[q] = ciclo.get(int(ryu.iy[q]), 0) if d == 0 else int(np.clip(ryu.iy[q] + d, -1, 1))
    cambios_c = 0
    for p in list(ryu.fallos_col):
        if p not in cols:
            del ryu.fallos_col[p]
    for p in cols:
        ryu.fallos_col[p] = ryu.fallos_col.get(p, 0) + 1
        if ryu.fallos_col[p] >= 2:
            ryu.ix[p] = ciclo.get(int(ryu.ix[p]), 0); ryu.fallos_col[p] = 0; cambios_c += 1
    ryu.actualizar_toques()
    return len(mover_y), cambios_c


def dibujar(mano, objetivo, args):
    t0 = time.time()
    intentados = []
    for ronda in range(1, args.rondas + 1):
        actual, img = leer_estado(mano, objetivo, args.pintar_blanco)
        dif = (actual != objetivo)
        print(f"[ronda {ronda}] píxeles por corregir: {int(dif.sum())} "
              f"(sin leer: {int((actual < 0).sum())})", flush=True)
        if not dif.any():
            return True, actual
        if intentados:
            nf, nc = aprender(mano.ryu, objetivo, actual, intentados)
            if nf or nc:
                print(f"  ajusto el punto de toque en {nf} filas y {nc} columnas", flush=True)
        if ronda > 1 and intentados:
            # si muchos trazos de la ronda anterior quedaron mal, el juego no alcanza: ir más lento
            malos = sum(bool((actual[q, a:b + 1] != objetivo[q, a:b + 1]).any()) for q, a, b, _ in intentados)
            tasa = malos / len(intentados)
            if len(intentados) >= 20 and tasa > 0.08 and mano.factor < 3.0:
                mano.escalar_pausas(1.5); mano.factor *= 1.5
                print(f"  {tasa:.0%} de trazos con fallas: subo las pausas (x{mano.factor:.2f})", flush=True)
        rematar = ronda > 1 or args.rematar
        tareas = plan(objetivo, actual, args.pintar_blanco, capas=not args.sin_capas)
        intentados = [(q, a, b, BLANCO if modo == "borrador" else color)
                      for modo, color, segs in tareas for q, a, b in segs]
        total = sum(len(s) for _, _, s in tareas)
        hechos = 0
        for modo, color, segs in tareas:
            seleccionar(mano, modo, color)
            etiqueta = "borrador" if modo == "borrador" else NOMBRES[color]
            print(f"  {etiqueta}: {len(segs)} trazos", flush=True)
            for q, p0, p1 in segs:
                mano.trazo(q, p0, p1, rematar)
                hechos += 1
                if hechos % 200 == 0:
                    print(f"    {hechos}/{total} trazos ({time.time() - t0:.0f} s)", flush=True)
    actual, img = leer_estado(mano, objetivo, args.pintar_blanco)
    return not (actual != objetivo).any(), actual


# --------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Dibuja una imagen en el lienzo de comentarios de SMM2 (Ryujinx).")
    ap.add_argument("imagen", nargs="?", help="imagen a dibujar (PNG, JPG, ...)")
    ap.add_argument("--limpiar", action="store_true", help="borra todo el lienzo (no requiere imagen)")
    ap.add_argument("--ancho", type=int, help="ancho máximo en píxeles del lienzo (por defecto 320)")
    ap.add_argument("--alto", type=int, help="alto máximo en píxeles del lienzo (por defecto 180)")
    ap.add_argument("--x", type=int, help="columna de la esquina superior izquierda (por defecto centrada)")
    ap.add_argument("--y", type=int, help="fila de la esquina superior izquierda (por defecto centrada)")
    ap.add_argument("--ajuste", choices=["contener", "cubrir", "estirar"], default="contener",
                    help="cómo encajar la imagen en el área (por defecto: contener)")
    ap.add_argument("--fondo", choices=NOMBRES, default="blanco",
                    help="color para el área sin imagen y la transparencia (por defecto: blanco)")
    ap.add_argument("--colores", help="lista de colores permitidos separados por coma (por defecto todos)")
    ap.add_argument("--mapa", help="tonos extra que deben ir a un color, p. ej. "
                                   "\"250,200,170=crema;0,120,200=cian\" (en --tramado bayer no se aplica)")
    ap.add_argument("--tramado", nargs="?", const="floyd", default=None,
                    choices=["floyd", "atkinson", "bayer"],
                    help="tramado para degradados y fotos (más trazos): floyd (Floyd-Steinberg, "
                         "por defecto si se usa --tramado), atkinson (más limpio y con menos "
                         "trazos) o bayer (trama ordenada)")
    ap.add_argument("--sin-limpiar-bordes", action="store_true",
                    help="no corregir los píxeles de mezcla en los bordes (antialiasing)")
    ap.add_argument("--pixelado", action="store_true", help="escalar con vecino más cercano (pixel art)")
    ap.add_argument("--pintar-blanco", action="store_true",
                    help="pinta el blanco con el lápiz en vez de dejar el lienzo sin pintar")
    ap.add_argument("--vista-previa", help="guarda la conversión en este PNG")
    ap.add_argument("--no-dibujar", action="store_true", help="solo convierte (útil con --vista-previa)")
    ap.add_argument("--solo-verificar", action="store_true", help="compara el lienzo con la imagen sin dibujar")
    ap.add_argument("--diagnostico", action="store_true", help="muestra lo que el script ve en pantalla")
    ap.add_argument("--calibrar", action="store_true",
                    help="fuerza la calibración (se hace sola la primera vez para cada tamaño de ventana)")
    ap.add_argument("--sin-capas", action="store_true", help="no pintar por capas (más trazos)")
    ap.add_argument("--rematar", action="store_true",
                    help="asegurar el último píxel de cada trazo también en la primera ronda (más lento)")
    ap.add_argument("--rondas", type=int, default=10, help="rondas de dibujo y corrección (por defecto 10)")
    ap.add_argument("--lento", type=float, default=1.0, help="multiplica las pausas (p. ej. 2 si se salta muchos trazos; el script también las sube solo)")
    ap.add_argument("--volver", action="store_true", help="regresa al workspace anterior al terminar")
    ap.add_argument("--si", action="store_true", help="no pedir confirmación antes de dibujar")
    ap.add_argument("--titulo", default=("Ryujinx" if ES_WINDOWS else "Ryujinx.*MARIO MAKER 2"),
                    help="regex del título de la ventana (por defecto 'Ryujinx' en Windows, "
                         "'Ryujinx.*MARIO MAKER 2' en Linux)")
    args = ap.parse_args()

    if not args.diagnostico and not args.limpiar and not args.imagen and not args.calibrar:
        ap.error("falta la imagen (o usa --limpiar)")

    objetivo = None
    if not args.diagnostico and (args.imagen or args.limpiar):
        objetivo = preparar_objetivo(args)
        usados = {NOMBRES[k]: int((objetivo == k).sum()) for k in np.unique(objetivo)}
        print("Colores (píxeles):", ", ".join(f"{k} {v}" for k, v in sorted(usados.items(), key=lambda t: -t[1])))
        if args.vista_previa:
            guardar_png(objetivo, args.vista_previa)
            print("Vista previa:", args.vista_previa)
        if args.no_dibujar:
            return 0

    ryu = Ryujinx(args.titulo)
    ws_previo = ryu.so.workspace_actual()
    enfocar(ryu)
    ryu.geometria()
    pausa = tuple(t * args.lento for t in PAUSAS_BASE)
    mano = Mano(ryu, pausa)
    try:
        img = capturar_limpio(mano)
        ok, fr = verificar_pantalla(ryu, img)
        if args.diagnostico:
            print(f"ventana {ryu.wx},{ryu.wy} {ryu.ww}x{ryu.wh}  render x0={ryu.SX0} y0={ryu.SY0} {ryu.SW}x{ryu.SH}")
            print("círculos de la paleta (fracción reconocida):")
            for k, f in enumerate(fr):
                print(f"  {NOMBRES[k]:13s} {f:.2f}")
            print("color seleccionado:", NOMBRES[color_seleccionado(ryu, img)] if color_seleccionado(ryu, img) is not None else "?")
            print("herramienta:", herramienta(ryu, img),
                  "| fondo lápiz1", fondo_boton(ryu, img, BOTON_LAPIZ_1).round(),
                  "| fondo borrador1", fondo_boton(ryu, img, BOTON_BORRADOR_1).round())
            actual = leer_lienzo(ryu, img)
            print("lienzo: píxeles no blancos", int(((actual != BLANCO) & (actual >= 0)).sum()),
                  "| sin reconocer", int((actual < 0).sum()))
            print("pantalla de dibujo reconocida:", ok)
            return 0
        if not ok:
            raise Interrumpido("No reconozco la pantalla de dibujo (la paleta no está donde espero).")

        if args.calibrar or not ryu.cargar_calibracion():
            print("Calibrando toque -> píxel para", ryu.clave(), flush=True)
            calibrar(mano)
            if args.calibrar and not args.imagen and not args.limpiar:
                return 0
            img = capturar_limpio(mano)

        if args.solo_verificar:
            actual, img = leer_estado(mano, objetivo, args.pintar_blanco)
            dif = (actual != objetivo)
            print(f"Píxeles distintos: {int(dif.sum())} | sin leer: {int((actual < 0).sum())}")
            guardar_png(actual, "lienzo_leido.png")
            return 0 if not dif.any() else 1

        actual = leer_lienzo(ryu, img)
        tareas = plan(objetivo, actual, args.pintar_blanco, capas=not args.sin_capas)
        n = sum(len(s) for _, _, s in tareas)
        print(f"Trazos estimados: {n} (~{n * (sum(pausa) + 0.01) / 60:.1f} min la primera ronda)")
        if not args.si:
            ryu.so.volver_workspace(ws_previo)
            input("Enter para empezar (no muevas el mouse mientras dibuja), Ctrl+C para cancelar: ")
            enfocar(ryu)
            mano.ultima = None
        listo, actual = dibujar(mano, objetivo, args)
        mano.apartar()
        guardar_png(actual, "lienzo_leido.png")
        dif = int((actual != objetivo).sum())
        if listo:
            if ryu.ix.any() or ryu.iy.any():
                ryu.guardar_calibracion()  # recordar los puntos de toque corregidos
            print(f"Listo: el lienzo coincide píxel por píxel con la imagen ({mano.trazos} trazos).")
        else:
            print(f"Terminé con {dif} píxeles distintos. Revisa lienzo_leido.png o vuelve a ejecutar con --lento 1.5.")
        return 0 if listo else 1
    except Interrumpido as e:
        print("Detenido:", e)
        return 2
    except KeyboardInterrupt:
        print("Cancelado.")
        return 130
    finally:
        mano.soltar()
        if args.volver:
            ryu.so.volver_workspace(ws_previo)


if __name__ == "__main__":
    sys.exit(main())
