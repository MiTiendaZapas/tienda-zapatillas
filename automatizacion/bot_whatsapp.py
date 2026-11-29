"""Bot de WhatsApp: manda el stock del catálogo a un grupo, todos los días a una hora al azar.

Lee el catálogo que ya mantiene el piloto (catalogo/productos.json de
mitiendazapas.github.io): no scrapea al proveedor.

Modos:
    python bot_whatsapp.py                    programado: cada día a una hora al azar (HORA_DESDE..HORA_HASTA)
    python bot_whatsapp.py --prueba           manda 3 modelos + el mensaje de precios al GRUPO DE PRUEBA
    python bot_whatsapp.py --prueba --limite 10
    python bot_whatsapp.py --prueba-programador   prueba larga del programa completo (todo el catálogo, hora sorteada en 1-3 min) al GRUPO DE PRUEBA
    python bot_whatsapp.py --ahora            manda ya mismo al grupo real (y cuenta como el envío de hoy)
    python bot_whatsapp.py --dry-run          arma los mensajes y los muestra, sin abrir WhatsApp
    python bot_whatsapp.py --diagnostico      abre WhatsApp y el grupo de prueba, saca una captura; NO manda nada
    (--paso-manual: vuelve al paso viejo de mandar a mano la primera foto)
"""
import argparse
import json
import os
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image
import win32clipboard
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

# Fuerza UTF-8 en la salida: en Windows la consola suele usar cp1252, que no
# sabe representar los emojis y haría crashear el script.
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


def _deshabilitar_quickedit_windows():
    # Un clic en la consola activa "QuickEdit Mode" y CONGELA el script hasta
    # apretar Enter. Como este bot corre solo, se desactiva. Todo lo que se
    # imprime queda también en automatizacion/logs/bot_whatsapp.log.
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)
        modo = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(modo)):
            kernel32.SetConsoleMode(handle, (modo.value & ~0x0040) | 0x0080)
    except Exception:
        pass


_deshabilitar_quickedit_windows()

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

# --- LOG A ARCHIVO -----------------------------------------------------------
import logging
from logging.handlers import RotatingFileHandler


def _configurar_log_a_archivo(nombre_archivo):
    carpeta = SCRIPT_DIR / "logs"
    carpeta.mkdir(exist_ok=True)
    handler = RotatingFileHandler(carpeta / nombre_archivo, maxBytes=5_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger = logging.getLogger(nombre_archivo)
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.propagate = False
    return logger


class _CopiarSalidaALog:
    def __init__(self, flujo, logger):
        self._flujo, self._logger, self._pendiente = flujo, logger, ""

    def write(self, texto):
        self._flujo.write(texto)
        self._pendiente += texto
        while "\n" in self._pendiente:
            linea, self._pendiente = self._pendiente.split("\n", 1)
            if linea.strip():
                self._logger.info(linea)
        return len(texto)

    def flush(self):
        self._flujo.flush()

    def __getattr__(self, nombre):
        return getattr(self._flujo, nombre)


try:
    _logger_bot = _configurar_log_a_archivo("bot_whatsapp.log")
    sys.stdout = _CopiarSalidaALog(sys.stdout, _logger_bot)
    sys.stderr = _CopiarSalidaALog(sys.stderr, _logger_bot)
except Exception:
    pass

# --- CONFIGURACIÓN -------------------------------------------------------------
GRUPO_PRUEBA = "Notas Whassap"
GRUPO_REAL = None                 # se completa cuando la prueba salga bien

# Los nombres de los grupos de ESTA laptop se guardan en bot_config.json (junto a este archivo, fuera de
# git): {"grupo_real": "...", "grupo_prueba": "..."}. Si existe, pisa los valores de arriba.
CONFIG_LOCAL = SCRIPT_DIR / "bot_config.json"
try:
    _config = json.loads(CONFIG_LOCAL.read_text(encoding="utf-8"))
    GRUPO_REAL = _config.get("grupo_real", GRUPO_REAL)
    GRUPO_PRUEBA = _config.get("grupo_prueba", GRUPO_PRUEBA)
except FileNotFoundError:
    pass
except Exception as _error:
    print(f"⚠️ No pude leer {CONFIG_LOCAL.name}: {_error}")

HORA_DESDE = (5, 45)              # cada día se sortea una hora entre estas dos
HORA_HASTA = (6, 10)
PRECALENTAR_MIN = 12              # WhatsApp Web se abre esta cantidad de minutos ANTES de la hora sorteada
ESPERA_TRAS_CARGAR_SEG = 90      # pausa tras cargar la lista de chats, antes del primer envío
DIAS_SIN_ENVIO = ()              # días en que NO se manda stock (0 = lunes ... 6 = domingo); vacío = todos los días, domingos incluidos (29/11/2026)
TOLERANCIA_TARDE_MIN = 120        # si la laptop estaba apagada a esa hora, se manda igual hasta 2 h después
MAX_INTENTOS_DIA = 4
ESPERA_ENTRE_INTENTOS_MIN = 15
ESPERA_TRAS_COLGARSE_MIN = 3      # si WhatsApp se cuelga a mitad del envío, se reintenta con sesión nueva a los 3 min
BUSQUEDA_VACIA_SEG = 15           # una búsqueda del grupo sin resultados no cuenta como "no existe" antes de esto
LIMITE_CARGA_MIN = 20             # tiempo máximo que se espera a que WhatsApp Web termine de sincronizar
ESPERA_CATALOGO_FRESCO_MIN = 10   # minutos máximos que espera el catálogo del día (el piloto arranca a las 5:15); 0 = no espera
CATALOGO_FRESCO_DESDE = (5, 15)   # el catálogo cuenta como 'del día' si se generó desde esta hora

# Donde el piloto publica el catálogo y las fotos: SOLO Cloudflare. Desde el 19/11/2026 (T-001) el piloto ya no sube
# a GitHub: esa copia queda congelada y usarla, aunque fuera de respaldo, mandaría stock viejo. Si Cloudflare falla,
# el bot usa la copia local que mantiene el piloto en esta laptop (CATALOGO_LOCAL), nunca GitHub.
FUENTES_CATALOGO = [
    ("Cloudflare", "https://catalogo.mitiendastock.com/"),
]
CATALOGO_LOCAL = REPO_ROOT.parent / "mitiendazapas.github.io" / "catalogo"   # copia que mantiene el piloto en esta laptop
CACHE_FOTOS = SCRIPT_DIR / "_cache_fotos"
ARCHIVO_ESTADO = SCRIPT_DIR / "estado_bot.json"
OJOTAS_DE_CASA = SCRIPT_DIR / "ojotas_de_casa.json"   # memoria: ojotas que alguna vez tuvieron pares de casa
# Desde el 02/11 las tiendas suman proveedor + casa en las ojotas ("solo casa" quedó solo para Fabri), así que el
# bot manda el stock COMPLETO. Con True volvería la regla del 31/10 (solo los pares de casa).
OJOTAS_SOLO_CASA = False
PAUSA_ENTRE_ENVIOS = (5, 15)      # segundos, al azar
PAUSA_ANTES_SEPARADOR_G5 = (20, 35)   # más larga que entre fotos, para que el separador quede aparte
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

# Mensaje de precios que se manda como texto, UNA vez, después de las fotos.
# Es texto fijo: si cambian los precios hay que actualizarlo acá a mano.
MENSAJE_FINAL_PRECIOS = (
    "Zapatillas calidad Brasil 🇧🇷 (primera línea,luxo)\n"
    "Talles de adulto $44.000 por unidad ‼️\n"
    "🔥 A PARTIR DE 5 unidades te quedan en $38.000/$40.000/$43.000 🔥\n"
    "🚨OJOTAS $36.000c/u🚨\n"
    "Por mayor $32.000c/u‼️\n"
    "🚨 OJOTAS  MIND  $38.000c/u🚨\n"
    "Por mayor $36.000c/u ‼️\n"
    "🚨 OJOTAS JORDAN $25.500c/u 🚨\n"
    "Por mayor $23.500c/u ‼️"
)   # 18/11: sin talle niño ni Jordan 11 / Retro 11 Panda. Precios = los que muestra la tienda de revendedores:
#     precios-mayorista.json + el ajuste del panel "Cambiar precios" (+$1.000 en Brasil, ajustes.json de la tienda;
#     ver motor/js/pricing.js) + las ojotas Jordan nuevas (precio propio del panel). Si cambian, editarlos acá.

# Primer mensaje del día, antes de las fotos.
SALUDO_INICIAL = (
    "Buen día gente\n"
    "Les dejo el stock de hoy 👇👇👇"
)

# Indumentaria (tienda de Beto, la misma de las G5): va al final de todo, con su separador y su lista de precios.
URL_CATALOGO_INDUMENTARIA = "https://app-beto-seven.vercel.app/api/catalogo"
SEPARADOR_INDUMENTARIA = (
    "━━━━━━━━━━━━━━\n"
    "⬇️ INDUMENTARIA ⬇️\n"
    "━━━━━━━━━━━━━━"
)
MENSAJE_PRECIOS_INDUMENTARIA = (
    "PRECIOS INDUMENTARIA‼️\n"
    "\n"
    "Rompevientos $60.000\n"
    "\n"
    "Sst $72.000\n"
    "\n"
    "Conjuntos $70.000\n"
    "\n"
    "Conjunto short.remera $32.000\n"
    "\n"
    "Remeras arg blanca $37.000\n"
    "\n"
    "Remera algodón $20.000 unidad\n"
    "$18.000 x mayor de 5\n"
    "\n"
    "Chomba arg línea $39.000"
)   # texto tomado tal cual del mensaje que dejó el usuario en «Notas Whassap» el 18/11
ORDEN_TALLES_ROPA = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL", "3XL", "4XL", "ÚNICO", "UNICO"]

# Último mensaje de la tanda, después de todo el stock: la oferta de armar una tienda propia.
MENSAJE_PROMO_TIENDA = (
    "🛍️ *Recuerden que si quieren tener una tienda como la nuestra*\n"
    "\n"
    "Beneficios:\n"
    "✅ Su nombre y su logo\n"
    "✅ Sus propios precios\n"
    "✅ El mismo stock de zapatillas BR y G5, que se actualiza solo todos los días\n"
    "✅ Pueden agregar sus propios productos\n"
    "✅ Los pedidos les llegan directo a su WhatsApp\n"
    "\n"
    "💰 *Todo por solo $25.000 por mes*\n"
    "\n"
    "📲 Si están interesados, escríbanme al *11 5377-3771*"
)

# Zapatillas calidad G5 (otro proveedor): van aparte de las BR, después de un separador bien visible.
SEPARADOR_G5 = (
    "━━━━━━━━━━━━━━\n"
    "⬇️ ZAPATILLAS CALIDAD G5 ⬇️\n"
    "(talles europeos)\n"
    "━━━━━━━━━━━━━━"
)
MENSAJE_PRECIOS_G5 = (
    "Zapas g5\n"
    "💰Adulto $83.000c/u💰\n"
    "\n"
    "🚨 A partir de 5 las de adulto $78.000c/u🚨"
)

# Zapatillas BR de la segunda tienda ("Brasil 2", tienda de Beto): solo se mandan a pedido (--solo-br2).
SEPARADOR_BR2 = (
    "━━━━━━━━━━━━━━\n"
    "⬇️ ZAPATILLAS BR - SEGUNDA TIENDA ⬇️\n"
    "(talles BR)\n"
    "━━━━━━━━━━━━━━"
)

# Neceser / carteras (17/11): salen del panel de L.A IMP (categoría "nesecer", así está escrita en el panel).
# Van al final de todo el stock, antes del mensaje final de la tienda.
URL_PANEL_NECESER = "https://mitiendastock.com/api/tienda/laimp/productos.json"
URL_FOTOS_PANEL_NECESER = "https://catalogo.mitiendastock.com/tiendas/laimp/"
CATEGORIA_NECESER = "nesecer"
SEPARADOR_NECESER = (
    "━━━━━━━━━━━━━━\n"
    "⬇️ NECESER ⬇️\n"
    "━━━━━━━━━━━━━━"
)
# Precios del neceser (panel de L.A IMP, lista de revendedores: $15.000 y por mayor $12.000). Van después de todas las fotos.
MENSAJE_PRECIOS_NECESER = (
    "🚨 NECESER $15.000c/u 🚨\n"
    "Por mayor $12.000c/u ‼️"
)


# 26/11: la foto de portada de cada modelo es la que tiene la tienda de L.A IMP (si cargó una propia); si no, la del proveedor.
# Se lee del mismo panel que el neceser (URL_PANEL_NECESER, fotos en URL_FOTOS_PANEL_NECESER).
# Links que se mandan al final de todo (después del mensaje de la tienda propia), cada uno en su mensaje:
LINK_TIENDA_PEDIDOS = "https://mitiendastock.com/laimp/mayorista/"   # tienda para revendedores (modelo, talle, pedido por WhatsApp)
LINK_CATALOGO_COMPARTIR = "https://mitiendastock.com/catalogo/"      # catálogo para compartir: solo fotos, sin precios
MENSAJE_LINK_TIENDA = (
    "🛒 *Para hacer sus pedidos* 👇\n"
    f"{LINK_TIENDA_PEDIDOS}"
)
MENSAJE_LINK_CATALOGO = (
    "📸 *Catálogo para compartir con sus clientes* (solo fotos, sin precios) 👇\n"
    f"{LINK_CATALOGO_COMPARTIR}"
)


class SesionVencida(Exception):
    """WhatsApp Web pide vincular de nuevo (código QR)."""


class GrupoNoEncontrado(Exception):
    """No se pudo abrir el grupo, o el chat abierto no es el que corresponde."""


class GrupoAmbiguo(GrupoNoEncontrado):
    """Hay varios chats con ese nombre: es un problema de configuración, reintentar no lo arregla."""


class NavegadorColgado(Exception):
    """WhatsApp Web dejó de responder a mitad del envío (buscador vacío, caja que no contesta...).
    A diferencia de un grupo mal configurado, se arregla abriendo una sesión nueva: se reintenta."""


class EnvioBloqueado(Exception):
    """WhatsApp no está aceptando los envíos automáticos."""


def avisar(titulo, texto):
    """Deja constancia visible de un problema que necesita atención."""
    print(f"🚨 {titulo}: {texto}")
    try:
        (SCRIPT_DIR / "logs" / "ATENCION_bot.txt").write_text(
            f"{datetime.now():%Y-%m-%d %H:%M} {titulo}\n{texto}\n", encoding="utf-8")
        import ctypes
        threading.Thread(target=lambda: ctypes.windll.user32.MessageBoxW(0, texto, titulo, 0x10 | 0x40000),
                         daemon=True).start()
    except Exception:
        pass


# --- Una sola copia del bot a la vez (evita mandar todo duplicado) -------------
def tomar_candado_unico():
    import ctypes
    ctypes.windll.kernel32.SetLastError(0)
    candado = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\BotWhatsAppTiendaZapatillas")
    if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
        return None
    return candado


# --- Catálogo ------------------------------------------------------------------
def _descargar(url, timeout=30, reintentos=3):
    for intento in range(1, reintentos + 1):
        try:
            pedido = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(pedido, timeout=timeout) as respuesta:
                return respuesta.read()
        except Exception:
            if intento == reintentos:
                raise
            time.sleep(5 * intento)


def _leer_catalogo_web(nombre, reintentos=2):
    """Lee `nombre` (productos.json o productos-g5.json) de Cloudflare y de GitHub y devuelve (datos, origen)
    con el más reciente (si empatan, Cloudflare). Mirar los dos evita mandar stock viejo si una de las
    publicaciones se atrasa o falla. Si ninguna responde, lanza el último error."""
    leidos, ultimo_error = [], None
    for origen, base in FUENTES_CATALOGO:
        try:
            datos = json.loads(_descargar(f"{base}{nombre}?t={int(time.time())}", reintentos=reintentos).decode("utf-8"))
            datetime.fromisoformat(datos["generatedAt"])
            leidos.append((datos, origen))
        except Exception as error:
            ultimo_error = error
            print(f"⚠️ {nombre}: no pude leerlo de {origen} ({type(error).__name__}: {error}).")
    if not leidos:
        raise ultimo_error
    mejor = max(leidos, key=lambda x: datetime.fromisoformat(x[0]["generatedAt"]))   # max() deja el primero si empatan
    if len(leidos) > 1 and len({d["generatedAt"] for d, _ in leidos}) > 1:
        partes = ", ".join(o + "=" + d["generatedAt"] for d, o in leidos)
        print(f"ℹ️ {nombre}: las dos copias no coinciden ({partes}): uso la de {mejor[1]}.")
    return mejor


def cargar_catalogo():
    """Devuelve (catalogo, origen). Primero lo publicado (Cloudflare/GitHub); si falla, la copia local del piloto."""
    try:
        datos, origen = _leer_catalogo_web("productos.json")
    except Exception as error:
        local = CATALOGO_LOCAL / "productos.json"
        if not local.exists():
            raise RuntimeError(f"No pude leer el catálogo de la web ({error}) y tampoco hay copia local.")
        print(f"⚠️ Catálogo de la web no disponible ({error}); uso la copia local.")
        datos = json.loads(local.read_text(encoding="utf-8"))
        origen = "copia local"
    if not datos.get("products"):
        raise RuntimeError("El catálogo está vacío: no se manda nada.")
    return datos, origen


def _edad_catalogo(catalogo):
    return datetime.now().astimezone() - datetime.fromisoformat(catalogo["generatedAt"])


def esperar_catalogo_fresco():
    """Si el piloto todavía no publicó su primera vuelta del día, se espera un rato (si ESPERA_CATALOGO_FRESCO_MIN > 0)."""
    if ESPERA_CATALOGO_FRESCO_MIN <= 0:
        catalogo, origen = cargar_catalogo()
        print(f"ℹ️ Mando con el último catálogo publicado ({catalogo['generatedAt']}); no espero el del día.")
        return catalogo, origen
    limite = time.time() + ESPERA_CATALOGO_FRESCO_MIN * 60
    desde = datetime.now().astimezone().replace(hour=CATALOGO_FRESCO_DESDE[0], minute=CATALOGO_FRESCO_DESDE[1],
                                                second=0, microsecond=0)
    while True:
        catalogo, origen = cargar_catalogo()
        if datetime.fromisoformat(catalogo["generatedAt"]) >= desde:
            return catalogo, origen
        if time.time() >= limite:
            print(f"⚠️ El catálogo es de {catalogo['generatedAt']} (el piloto no publicó la vuelta de hoy): "
                  "se manda con ese stock.")
            return catalogo, origen
        print("⏳ Esperando que el piloto publique el catálogo de hoy...")
        time.sleep(120)


def formatear_talles(sizes):
    """Solo talles con stock. Si hay 4 o más seguidos se resumen ("34 al 38"); los pares de ojotas ("39/40") van tal cual."""
    con_stock = [s["size"] for s in sizes if s["stock"] > 0]
    if not con_stock:
        return None
    numericos = sorted({int(t) for t in con_stock if t.isdigit()})
    otros = sorted((t for t in con_stock if not t.isdigit()),
                   key=lambda t: float(re.findall(r"\d+", t)[0]) if re.findall(r"\d+", t) else 999)
    partes, grupo = [], []
    for numero in numericos + [None]:
        if grupo and (numero is None or numero != grupo[-1] + 1):
            partes.extend([f"{grupo[0]} al {grupo[-1]}"] if len(grupo) >= 4 else [str(n) for n in grupo])
            grupo = []
        if numero is not None:
            grupo.append(numero)
    return ", ".join(partes + otros)


def cargar_productos_g5():
    """Productos G5 listos para mandar. Si el archivo no existe o falla, devuelve [] (se manda solo BR):
    las G5 nunca deben cortar ni demorar la tanda de siempre."""
    try:
        try:
            datos, origen = _leer_catalogo_web("productos-g5.json")
        except Exception as error:
            local = CATALOGO_LOCAL / "productos-g5.json"
            if not local.exists():
                print(f"ℹ️ No hay catálogo G5 ({error}): se manda solo lo de BR.")
                return []
            print(f"⚠️ Catálogo G5 de la web no disponible ({error}); uso la copia local.")
            datos = json.loads(local.read_text(encoding="utf-8"))
            origen = "copia local"
        if not datos.get("products"):
            print("ℹ️ El catálogo G5 está vacío: se manda solo lo de BR.")
            return []
        productos = armar_productos(datos, g5=True)
        edad = _edad_catalogo(datos)
        print(f"⭐ Catálogo G5 de {origen} ({datos['generatedAt']}, hace {str(edad).split('.')[0]}): "
              f"{len(productos)} modelos G5 para mandar.")
        return productos
    except Exception as error:
        print(f"⚠️ No pude preparar las G5 ({type(error).__name__}: {error}): se manda solo lo de BR.")
        return []


def cargar_productos_neceser():
    """Neceser/carteras con stock del panel de L.A IMP, listos para mandar (una foto por producto, la primera).
    Si algo falla devuelve [] (se manda el resto): el neceser nunca debe cortar ni demorar la tanda."""
    try:
        datos = json.loads(_descargar(f"{URL_PANEL_NECESER}?t={int(time.time())}", reintentos=2).decode("utf-8"))
        productos, sin_foto = [], []
        for item in datos.get("products", []):
            if str(item.get("category") or "").strip().lower() != CATEGORIA_NECESER or item.get("hidden"):
                continue
            unidades = sum(int(t.get("stock") or 0) for t in item.get("sizes", []))
            if unidades <= 0:
                continue
            nombre = re.sub(r"(?i)nesecer", "Neceser", str(item.get("name") or "Neceser").strip())
            nombre = re.sub(r"(?i)premiun", "premium", nombre)
            nombre = nombre[:1].upper() + nombre[1:].lower()
            imagenes = item.get("images") or []
            if not imagenes or not imagenes[0].get("lg"):
                sin_foto.append(nombre)
                continue
            numero = len(productos) + 1
            lg = imagenes[0]["lg"]
            productos.append({"id": f"nec-{item['id']}", "name": f"{nombre} {numero}",
                              # el número distingue los textos (los modelos se llaman igual) y evita confundir uno con otro
                              "texto": f"{nombre} - modelo {numero}\nStock: {unidades}",
                              "foto_url": lg if lg.startswith("http") else URL_FOTOS_PANEL_NECESER + lg})
        if sin_foto:
            print(f"⚠️ {len(sin_foto)} neceser con stock pero SIN foto, no se mandan.")
        print(f"👜 Neceser del panel de L.A IMP: {len(productos)} para mandar.")
        return productos
    except Exception as error:
        print(f"⚠️ No pude leer el neceser ({type(error).__name__}: {error}): se manda sin él.")
        return []


def cargar_productos_br2():
    """Zapatillas BR de la segunda tienda (productos-br2.json, tienda de Beto) listas para mandar, con los talles
    aclarados como BR. Las chinelas (ojotas) no entran: ya van, sumadas, en las ojotas de la tanda de siempre."""
    try:
        datos, origen = _leer_catalogo_web("productos-br2.json")
    except Exception as error:
        local = CATALOGO_LOCAL / "productos-br2.json"
        if not local.exists():
            print(f"❌ No hay catálogo BR de la segunda tienda ({error}).")
            return []
        print(f"⚠️ Catálogo BR2 de la web no disponible ({error}); uso la copia local.")
        datos = json.loads(local.read_text(encoding="utf-8"))
        origen = "copia local"
    productos, sin_foto = [], []
    for producto in datos.get("products", []):
        nombre = producto["name"].replace("�", "ñ").strip()
        if nombre.lower().startswith("chinela"):
            continue
        talles = formatear_talles(producto["sizes"])
        if talles is None:
            continue
        if not producto.get("images"):
            sin_foto.append(nombre)
            continue
        productos.append({"id": producto["id"], "name": nombre,
                          "texto": f"{nombre}\nTalles BR: {talles}", "foto": producto["images"][0]["lg"]})
    if sin_foto:
        print(f"⚠️ {len(sin_foto)} modelo(s) BR2 con stock pero SIN foto, no se mandan: {', '.join(sin_foto)}")
    print(f"🇧🇷 Catálogo BR2 de {origen} ({datos.get('generatedAt')}): {len(productos)} modelos para mandar.")
    return productos


def formatear_talles_ropa(talles):
    """Talles de ropa con stock, en orden de menor a mayor: "M, L, XL, XXL"."""
    con_stock = [str(t["talle"]).strip() for t in talles if int(t.get("cantidad") or 0) > 0 and str(t.get("talle") or "").strip()]
    if not con_stock:
        return None
    def orden(t):
        mayus = t.upper()
        return (ORDEN_TALLES_ROPA.index(mayus) if mayus in ORDEN_TALLES_ROPA else 99, mayus)
    return ", ".join(sorted(dict.fromkeys(con_stock), key=orden))


def cargar_productos_indumentaria():
    """Indumentaria de la tienda de Beto lista para mandar. Si algo falla devuelve [] (se manda el resto):
    la indumentaria nunca debe cortar ni demorar la tanda."""
    try:
        datos = json.loads(_descargar(f"{URL_CATALOGO_INDUMENTARIA}?t={int(time.time())}", reintentos=2).decode("utf-8"))
        productos, sin_foto = [], []
        for item in datos["productos"]:
            if str(item.get("categoria") or "").strip().lower() != "indumentaria":
                continue
            talles = formatear_talles_ropa(item.get("talles") or [])
            if talles is None:
                continue
            foto = item.get("fotoGrande") or item.get("foto")
            if not foto:
                sin_foto.append(item["nombre"])
                continue
            productos.append({"id": f"ind-{item['id']}", "name": item["nombre"].strip(),
                              "texto": f"{item['nombre'].strip()}\nTalles: {talles}", "foto_url": foto})
        if sin_foto:
            print(f"⚠️ {len(sin_foto)} prenda(s) con stock pero SIN foto, no se mandan: {', '.join(sin_foto)}")
        print(f"👕 Indumentaria de la tienda de Beto: {len(productos)} prendas para mandar.")
        return productos
    except Exception as error:
        print(f"⚠️ No pude leer la indumentaria ({type(error).__name__}: {error}): se manda sin ella.")
        return []


def obtener_foto_url(url):
    """Ruta local de una foto que está en internet (se guarda una vez; los nombres de Beto no se reutilizan)."""
    nombre = re.sub(r"[^A-Za-z0-9._-]+", "_", url.split("/storage/v1/object/public/", 1)[-1])[-150:]
    destino = CACHE_FOTOS / f"url__{nombre}"
    if not destino.exists():
        CACHE_FOTOS.mkdir(exist_ok=True)
        temporal = destino.with_name(destino.name + f".{os.getpid()}.part")
        temporal.write_bytes(_descargar(url))
        os.replace(temporal, destino)
    return destino


def _ojotas_de_casa(catalogo):
    """Ids de las ojotas "de casa": las que tienen o alguna vez tuvieron pares de casa. Regla del 26/10 de las
    tiendas: esas ojotas se venden SOLO con los pares de casa, sin sumar los del proveedor, y si los pares
    llegan a 0 quedan agotadas (no vuelven al proveedor). Por eso se recuerdan en un archivo."""
    try:
        conocidas = set(json.loads(OJOTAS_DE_CASA.read_text(encoding="utf-8")))
    except Exception:
        conocidas = set()
    con_pares = {p["id"] for p in catalogo["products"]
                 if p.get("category") == "ojotas" and any((s.get("casa") or 0) > 0 for s in p["sizes"])}
    if con_pares - conocidas:
        try:
            OJOTAS_DE_CASA.write_text(json.dumps(sorted(conocidas | con_pares), indent=1), encoding="utf-8")
        except OSError as error:
            print(f"⚠️ No pude guardar la memoria de ojotas de casa ({error}).")
    return conocidas | con_pares


def cargar_portadas_laimp():
    """Portadas PROPIAS de la tienda de L.A IMP: ({id: url}, {nombre normalizado: url}). Solo entran las fotos que L.A IMP
    cargó él (rutas relativas del panel); si la portada es la del proveedor no hace falta. Si algo falla devuelve vacío:
    el bot sigue con las fotos del proveedor (la portada nueva nunca debe cortar ni demorar la tanda)."""
    por_id, por_nombre = {}, {}
    try:
        datos = json.loads(_descargar(f"{URL_PANEL_NECESER}?t={int(time.time())}", reintentos=2).decode("utf-8"))
        for item in datos.get("products", []):
            imagenes = item.get("images") or []
            lg = imagenes[0].get("lg") if imagenes else None
            if not lg or lg.startswith("http") or item.get("hidden"):
                continue
            por_id[item["id"]] = URL_FOTOS_PANEL_NECESER + lg
            if str(item["id"]).startswith("m-"):      # los de casa del catálogo ("casa-...") se reconocen por nombre
                por_nombre[_solo_alfanumerico(item.get("name"))] = URL_FOTOS_PANEL_NECESER + lg
        print(f"🖼️ Portadas propias de la tienda de L.A IMP: {len(por_id)} modelos.")
    except Exception as error:
        print(f"⚠️ No pude leer las portadas de la tienda ({type(error).__name__}: {error}): se mandan las fotos del proveedor.")
        return {}, {}
    return por_id, por_nombre


def armar_productos(catalogo, g5=False):
    """Lista de {id, name, texto, foto} en el orden del catálogo (stock de casa primero).
    Con g5=True el texto lleva arriba la calidad y los talles se aclaran como europeos.
    En BR/ojotas, si la tienda de L.A IMP tiene portada propia para el modelo, se agrega foto_url (se usa esa; la del
    proveedor queda en foto como respaldo). Los de stock de casa (id "casa-...") se buscan por nombre."""
    productos, sin_foto = [], []
    de_casa = _ojotas_de_casa(catalogo) if (OJOTAS_SOLO_CASA and not g5) else set()
    portadas_id, portadas_nombre = ({}, {}) if g5 else cargar_portadas_laimp()
    con_portada_propia = 0
    for producto in catalogo["products"]:
        talles_del_modelo = producto["sizes"]
        if producto["id"] in de_casa:
            # Ojota de casa: solo los pares de casa (columna "casa"), no el stock total con el del proveedor.
            talles_del_modelo = [{"size": t["size"], "stock": int(t.get("casa") or 0)} for t in talles_del_modelo]
        talles = formatear_talles(talles_del_modelo)
        if talles is None:
            continue
        if not producto.get("images"):
            sin_foto.append(producto["name"])
            continue
        texto = (f"⭐ CALIDAD G5\n{producto['name']}\nTalles europeos: {talles}" if g5
                 else f"{producto['name']}\n{talles}")
        item = {
            "id": producto["id"], "name": producto["name"],
            "texto": texto, "foto": producto["images"][0]["lg"],
        }
        portada = portadas_id.get(producto["id"])
        if not portada and str(producto["id"]).startswith("casa-"):
            portada = portadas_nombre.get(_solo_alfanumerico(producto["name"]))
        if portada:
            item["foto_url"] = portada
            con_portada_propia += 1
        productos.append(item)
    if sin_foto:
        print(f"⚠️ {len(sin_foto)} modelo(s) con stock pero SIN foto en el catálogo, no se mandan: {', '.join(sin_foto)}")
    if not g5:
        print(f"🖼️ {con_portada_propia} de {len(productos)} modelos van con la portada de la tienda de L.A IMP.")
    return productos


def obtener_foto(ruta_relativa):
    """Ruta local de la foto: la copia del piloto si existe (los nombres llevan hash, no cambian), si no se baja."""
    local = CATALOGO_LOCAL / ruta_relativa
    if local.exists():
        return local
    destino = CACHE_FOTOS / ruta_relativa.replace("/", "__")
    if not destino.exists():
        CACHE_FOTOS.mkdir(exist_ok=True)
        temporal = destino.with_name(destino.name + f".{os.getpid()}.part")
        for numero, (_, base) in enumerate(FUENTES_CATALOGO):
            try:
                temporal.write_bytes(_descargar(base + ruta_relativa, reintentos=2))
                break
            except Exception:
                if numero == len(FUENTES_CATALOGO) - 1:
                    raise
        os.replace(temporal, destino)
    return destino


def copiar_imagen_al_portapapeles(ruta_imagen):
    imagen = Image.open(ruta_imagen)
    salida = BytesIO()
    imagen.convert("RGB").save(salida, "BMP")
    datos = salida.getvalue()[14:]
    for intento in range(1, 6):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32clipboard.CF_DIB, datos)
            finally:
                win32clipboard.CloseClipboard()
            return
        except Exception:
            if intento == 5:
                raise
            time.sleep(0.5)


# --- WhatsApp Web ----------------------------------------------------------------
def _norm(texto):
    texto = unicodedata.normalize("NFKD", texto or "").casefold()
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return " ".join(texto.split())


def _solo_alfanumerico(texto):
    return " ".join(re.sub(r"[\W_]+", " ", _norm(texto)).split())


def _linea_clave(texto):
    """Línea con la que se reconoce un mensaje ya enviado: la primera con letras o números, salteando el
    encabezado '⭐ CALIDAD G5' (igual en todas las G5) y los renglones de pura decoración (━━━)."""
    for linea in texto.split("\n"):
        if linea.lstrip().startswith("⭐"):
            continue
        clave = _solo_alfanumerico(linea)
        if clave:
            return clave
    return _solo_alfanumerico(texto)


def _clave_exacta(texto):
    """Nombre de un chat CON sus emojis, sin marcas invisibles ni diferencias de espacios. Distingue mayúsculas de minúsculas."""
    limpio = re.sub("[️‍‎‏‪-‮]", "", texto or "")
    return " ".join(limpio.split())      # SIN pasar a minúsculas: «equipo de trabajo» y «Equipo de trabajo» son grupos distintos


def _clave_chat(texto):
    """Nombre de un chat para compararlo: solo letras y números. Los emojis del nombre aparecen en la
    lista de chats pero no en el título del chat abierto (WhatsApp los dibuja como imágenes), así que
    comparar con ellos hacía fallar la verificación. Si el nombre es solo emojis, se usa tal cual."""
    return _solo_alfanumerico(texto) or _norm(texto)


def _goto_con_reintentos(page, url, intentos=3, espera_seg=15, **kwargs):
    for intento in range(1, intentos + 1):
        try:
            return page.goto(url, **kwargs)
        except Exception as error:
            if intento == intentos:
                raise
            print(f"  ⚠️ No se pudo abrir {url} (intento {intento}/{intentos}): {error}. Reintento en {espera_seg}s...")
            time.sleep(espera_seg)


def abrir_whatsapp(p):
    try:
        contexto = p.chromium.launch_persistent_context(user_data_dir=str(SCRIPT_DIR / "sesion_wsp"), headless=False)
    except Exception as error:
        raise RuntimeError(f"No pude abrir el perfil de WhatsApp ({error}). ¿Quedó otra ventana del bot abierta?")
    page = contexto.pages[0] if contexto.pages else contexto.new_page()
    try:
        print("Abriendo WhatsApp Web...")
        _goto_con_reintentos(page, "https://web.whatsapp.com/")
        _esperar_lista_de_chats(page)
        # Con la lista ya visible WhatsApp sigue sincronizando un rato y va lento: los primeros envíos
        # tardaban en aparecer y se reintentaban (foto repetida). Se le da tiempo a asentarse.
        print(f"⏳ Dejo que WhatsApp termine de sincronizar ({ESPERA_TRAS_CARGAR_SEG}s)...")
        page.wait_for_timeout(ESPERA_TRAS_CARGAR_SEG * 1000)
    except Exception:
        contexto.close()
        raise
    return contexto, page


def _esperar_lista_de_chats(page):
    """Espera a que WhatsApp Web muestre los chats. Distingue tres situaciones:
    - cargó la lista de chats: listo;
    - muestra el código QR: la sesión venció, hay que volver a vincular (aviso inmediato);
    - "Cargando tus chats" (re-sincroniza el historial, lento en esta laptop): se espera hasta
      LIMITE_CARGA_MIN, sin cerrar la ventana, porque cerrarla corta la sincronización."""
    inicio = time.time()
    ultima_carga = inicio       # última vez que se vio la pantalla de carga (o el inicio)
    ultimo_aviso = 0
    while True:
        if page.locator("#pane-side").count():
            return
        cargando = page.locator('[data-testid="wa-web-loading-screen"]').count() > 0
        if cargando:
            ultima_carga = time.time()
        if not cargando and page.locator("canvas").count() and time.time() - inicio > 15:
            raise SesionVencida("WhatsApp Web pide el código QR: la sesión venció. "
                                "Hay que volver a vincular el teléfono abriendo el bot a mano.")
        # Hay un instante entre que desaparece "Cargando tus chats" y aparecen los chats: los 90 s de "no se
        # ve nada" se cuentan desde que se dejó de ver la carga, no desde el inicio (antes fallaba justo ahí).
        if cargando and time.time() - inicio > LIMITE_CARGA_MIN * 60:
            raise RuntimeError(f"WhatsApp Web no terminó de cargar en {LIMITE_CARGA_MIN} min (sigue sincronizando).")
        if not cargando and time.time() - ultima_carga > 90:
            raise RuntimeError("WhatsApp Web no mostró ni chats ni QR en 90 s.")
        if time.time() - ultimo_aviso > 60:
            ultimo_aviso = time.time()
            texto = ""
            try:
                texto = page.locator('[data-testid="wa-web-loading-screen"]').first.inner_text(timeout=1000).replace("\n", " ")
            except Exception:
                pass
            print(f"⏳ WhatsApp Web cargando... {texto[:60]}")
        page.wait_for_timeout(2000)


def _chat_abierto(page):
    """Nombre normalizado del chat abierto (o None)."""
    try:
        titulo = page.locator('#main header [data-testid="conversation-info-header-chat-title"]').first.inner_text(timeout=2000)
        return _clave_chat(titulo)
    except Exception:
        return None


_JS_TITULO_CON_EMOJIS = """() => {
    const h = document.querySelector('#main header [data-testid="conversation-info-header-chat-title"]');
    if (!h) return null;
    const partes = [];
    const rec = n => { if (n.nodeType === 3) partes.push(n.textContent); else if (n.tagName === 'IMG') partes.push(n.alt || ''); else n.childNodes.forEach(rec); };
    rec(h);
    return partes.join('');
}"""


def _chat_abierto_exacto(page):
    """Nombre del chat abierto CON sus emojis (WhatsApp los dibuja como <img alt=...>), normalizado como
    _clave_exacta; None si no se puede leer. Distingue «⚡️Equipo de trabajo ⚡️» de «Equipo de trabajo 🤝🏽»."""
    try:
        titulo = page.evaluate(_JS_TITULO_CON_EMOJIS)
    except Exception:
        return None
    return _clave_exacta(titulo) if titulo else None


# Carteles de WhatsApp Web que tapan la página y hacen fallar los clics (26/11: «Recibe notificaciones de WhatsApp» frenó
# un envío ~3 min). Solo se tocan los que el nombre del cartel identifica como aviso/novedad.
_SELECTOR_CARTELES = ('[role="dialog"][aria-label*="notific" i], [role="dialog"][aria-label*="novedad" i], '
                      '[role="dialog"][aria-label*="what\'s new" i], [role="dialog"][aria-label*="what’s new" i]')
_BOTON_DESCARTAR = re.compile(r"^\s*(Ahora no|Más tarde|Mas tarde|No,? gracias|Descartar|Omitir|Cerrar|Not now|Later|"
                              r"No thanks|Dismiss|Close)\s*$", re.I)


def _cerrar_carteles(page):
    """Cierra un cartel de aviso de WhatsApp Web que tape la pantalla: primero el botón de 'ahora no / cerrar' (NUNCA
    'Activar' ni nada que acepte), después la X, y si no hay nada, Escape. No envía ni borra nada, y nunca lanza error."""
    try:
        for _ in range(3):
            carteles = page.locator(_SELECTOR_CARTELES)
            if carteles.count() == 0:
                return
            cartel = carteles.first
            nombre = (cartel.get_attribute("aria-label") or "").strip()
            boton = cartel.locator("button, [role='button']").filter(has_text=_BOTON_DESCARTAR)
            equis = cartel.locator('[aria-label="Cerrar"], [aria-label="Close"], [data-icon="x"], [data-icon="close"]')
            if boton.count():
                boton.first.click(timeout=3000)
                como = "botón"
            elif equis.count():
                equis.first.click(timeout=3000)
                como = "X"
            else:
                como = "Escape"
                page.keyboard.press("Escape")
            page.wait_for_timeout(800)
            if page.locator(_SELECTOR_CARTELES).count() == 0:
                print(f"  ℹ️ Cerré el cartel de WhatsApp «{nombre}» ({como}).")
                return
            if como == "Escape":
                texto = " ".join((cartel.inner_text(timeout=2000) or "").split())[:200]
                print(f"  ⚠️ No pude cerrar el cartel de WhatsApp «{nombre}». Dice: {texto}")
                return
    except Exception as error:
        print(f"  ⚠️ No pude revisar los carteles de WhatsApp ({type(error).__name__}).")


def abrir_grupo(page, nombre):
    """Abre el grupo buscándolo por nombre y comprueba que el chat abierto sea ESE grupo."""
    exacto = _clave_exacta(nombre)
    _cerrar_carteles(page)
    if _chat_abierto_exacto(page) == exacto:
        return
    page.keyboard.press("Control+Alt+/")               # atajo de WhatsApp Web: foco en el buscador
    page.wait_for_timeout(600)
    page.keyboard.press("Control+A")                     # el buscador conserva la búsqueda anterior: se borra antes de escribir
    page.keyboard.press("Backspace")
    page.wait_for_timeout(300)
    page.keyboard.insert_text(" ".join(re.sub(r"[^\w\s]", " ", nombre).split()) or nombre)   # se busca sin emojis

    # La búsqueda muestra primero una fila "Cargando…" y los resultados llegan después, a veces más
    # tarde de lo que parece. Se espera hasta que dejen de cargar y el resultado esté estable; recién
    # ahí se decide si el grupo existe y si es único. La lista puede reacomodarse justo antes del
    # clic, así que si falla se vuelve a leer y se reintenta.
    selector = page.locator("#pane-side span[title]")
    for intento in range(1, 4):
        inicio, estables, indices = time.time(), 0, []
        while time.time() - inicio < BUSQUEDA_VACIA_SEG + 12:
            titulos = selector.evaluate_all("elementos => elementos.map(e => e.getAttribute('title'))")
            cargando = any(_clave_chat(t) == "cargando" for t in titulos)
            # Solo cuenta el chat cuyo nombre coincide EXACTO, con emojis. Antes se aceptaba cualquiera con el mismo
            # nombre sin emojis: el 05/11, con la lista a medio cargar tras recargar, el único resultado visible era
            # «Equipo de trabajo 🤝🏽» (otro grupo) y se mandaron ~54 modelos ahí. Mientras no aparezca el exacto, se espera.
            indices = [i for i, t in enumerate(titulos) if _clave_exacta(t) == exacto]
            # Una búsqueda vacía recién cuenta como "no existe" tras BUSQUEDA_VACIA_SEG: con WhatsApp lento los
            # resultados tardan (el 04/11 se dio por perdido el grupo a los 4 s y se cortó el día entero).
            estables = estables + 1 if (not cargando and (indices or time.time() - inicio > BUSQUEDA_VACIA_SEG)) else 0
            if estables >= 2:
                break
            page.wait_for_timeout(500)
        if not indices:
            page.keyboard.press("Escape")
            raise GrupoNoEncontrado(f"No encontré ningún chat llamado exactamente «{nombre}».")
        # Si el mismo título aparece varias veces (la fila del chat y filas de "Mensajes" que lo mencionan), la
        # primera es la del chat: la sección "Chats" va antes que "Mensajes".
        try:
            selector.nth(indices[0]).click(timeout=4000)
            break
        except PlaywrightTimeout:
            if intento == 3:
                raise GrupoNoEncontrado(f"Encontré «{nombre}» pero no pude abrirlo (la lista cambiaba).")
            page.wait_for_timeout(1000)
    page.wait_for_timeout(1500)
    for _ in range(16):             # con WhatsApp lento la cabecera tarda en actualizarse: hasta ~8 s más
        if _chat_abierto_exacto(page) == exacto:
            break
        page.wait_for_timeout(500)
    if _chat_abierto_exacto(page) != exacto:
        raise GrupoNoEncontrado(f"Abrí un chat distinto de «{nombre}»: no mando nada.")


def abrir_grupo_robusto(page, nombre):
    """abrir_grupo, pero si WhatsApp está colgado o lento (buscador vacío, lista que no responde) recarga la
    página y reintenta una vez. Si sigue mal levanta NavegadorColgado (se reintenta con una sesión nueva);
    un grupo ambiguo (varios con ese nombre) sí es un error de configuración y se propaga tal cual."""
    try:
        abrir_grupo(page, nombre)
        return
    except GrupoAmbiguo:
        raise
    except (GrupoNoEncontrado, PlaywrightTimeout) as error:
        print(f"  ⚠️ No pude abrir el grupo ({error}). Recargo WhatsApp Web y reintento...")
    try:
        _goto_con_reintentos(page, "https://web.whatsapp.com/")
        _esperar_lista_de_chats(page)
        page.wait_for_timeout(30 * 1000)                 # que termine de asentarse tras recargar
        abrir_grupo(page, nombre)
    except SesionVencida:
        raise
    except GrupoAmbiguo:
        raise
    except Exception as error:
        raise NavegadorColgado(f"WhatsApp Web no responde ({type(error).__name__}: {error})")


def _esta_en_las_ultimas_filas(page, texto, cuantas=15):
    """True si alguno de los últimos mensajes del chat ya tiene este texto (un envío dudoso que sí salió)."""
    esperado = _linea_clave(texto)
    try:
        filas = page.evaluate(
            "(n) => [...document.querySelectorAll('#main [data-id]')].slice(-n).map(f => f.innerText || '')", cuantas)
    except Exception:
        return False
    return any(esperado in _solo_alfanumerico(t) for t in filas)


def _ultima_fila(page):
    """(data-id, texto) del último mensaje visible del chat abierto; (None, '') si no se puede leer."""
    # Con WhatsApp lento 1,5 s no alcanzaba: sin esta referencia no se puede saber si un envío salió, y se
    # reintentaba (mensaje repetido). Se da más margen y un segundo intento.
    for intento in (1, 2):
        try:
            datos = page.locator("#main [data-id]").last.evaluate(
                "f => [f.dataset.id, f.innerText || '']", timeout=6000)
            return datos[0], datos[1]
        except Exception:
            page.wait_for_timeout(1500)
    return None, ""


def _ultima_fila_enviada(page):
    """True si el último mensaje del chat ya no está 'Pendiente' (WhatsApp lo marca Enviado/Entregado/Leído)."""
    try:
        etiquetas = page.locator("#main [data-id]").last.evaluate(
            "fila => [...fila.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label') || '')",
            timeout=1500)
    except Exception:
        return False
    return any(x.strip() in ("Enviado", "Entregado", "Leído") for x in etiquetas)


def esperar_envio_nuevo(page, id_anterior, texto_esperado, timeout_seg=40):
    """True cuando aparece una fila nueva al final del chat con el texto que mandamos Y WhatsApp ya la
    marca como enviada (antes pasa por 'Pendiente': si se cierra el navegador en ese momento se pierde)."""
    # Se comparan solo letras y números: WhatsApp dibuja los emojis como imágenes y no
    # aparecen en el texto leído de la página (el mensaje salía bien pero no se reconocía).
    esperado = _linea_clave(texto_esperado)
    fin = time.time() + timeout_seg
    while time.time() < fin:
        id_actual, texto = _ultima_fila(page)
        if (id_actual and id_actual != id_anterior and esperado in _solo_alfanumerico(texto)
                and _ultima_fila_enviada(page)):
            return True
        page.wait_for_timeout(500)
    return False


def esperar_envios_pendientes(page, timeout_seg=120):
    """Antes de cerrar el navegador, espera a que ningún mensaje del chat siga 'Pendiente'."""
    fin = time.time() + timeout_seg
    while time.time() < fin:
        if page.locator('#main [aria-label="Pendiente"], #main [aria-label=" Pendiente "]').count() == 0:
            return True
        page.wait_for_timeout(1000)
    print("⚠️ Quedaron mensajes todavía 'enviándose' al cerrar.")
    return False


def _escribir_y_enviar(page, texto, seguir=None):
    """Escribe el texto y aprieta Enter. Si se pasa `seguir`, se consulta justo antes del Enter y,
    si devuelve False, NO se envía (devuelve False)."""
    lineas = texto.split("\n")
    for i, linea in enumerate(lineas):
        page.keyboard.insert_text(linea)
        if i < len(lineas) - 1:
            page.keyboard.press("Shift+Enter")
    page.wait_for_timeout(1000)
    if seguir is not None and not seguir():
        return False
    page.keyboard.press("Enter")
    return True


_JS_FILAS_NUEVAS = """(idBase) => {
    const filas = [...document.querySelectorAll('#main [data-id]')];
    const desde = filas.findIndex(f => f.dataset.id === idBase);
    return filas.slice(desde + 1).map(f => ({
        txt: f.innerText || '',
        etiquetas: [...f.querySelectorAll('[aria-label]')].map(x => (x.getAttribute('aria-label') || '').trim())
    }));
}"""


def _envios_nuevos(page, id_base, texto):
    """(mensajes con ese texto que hay DESPUÉS del último mensaje que había antes de mandar, cuántos de
    ellos ya figuran Enviado). Sin id_base no se puede saber: (0, 0)."""
    if not id_base:
        return 0, 0
    try:
        filas = page.evaluate(_JS_FILAS_NUEVAS, id_base)
    except Exception:
        return 0, 0
    esperado = _linea_clave(texto)
    coinciden = [f for f in filas if esperado in _solo_alfanumerico(f["txt"])]
    enviados = [f for f in coinciden if any(e in ("Enviado", "Entregado", "Leído") for e in f["etiquetas"])]
    return len(coinciden), len(enviados)


def _cerrar_vista_previa(page):
    """Si quedó abierta la vista previa de una foto (sin enviar), la descarta. Escape solo no alcanza:
    WhatsApp pregunta '¿Quieres descartar la selección?' y hay que apretar Descartar."""
    for _ in range(3):
        if page.locator('[aria-label="Añadir archivo"]').count() == 0:
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(800)
        boton = page.get_by_text("Descartar", exact=True)
        if boton.count():
            boton.first.click()
            page.wait_for_timeout(800)


def _esperar_rastro_del_envio(page, texto, id_base, sin_rastro_seg=120, previa_seg=60, total_seg=300):
    """Tras un envío sin confirmar, espera MUCHO antes de darlo por perdido (WhatsApp, recién cargado, puede
    tardar más de un minuto en mostrar un mensaje que sí sale: reintentar antes duplica la foto).
    True = el mensaje salió o sigue saliendo (NO reintentar); False = sin rastro, se puede reintentar."""
    inicio = time.time()
    sin_rastro = None
    while time.time() - inicio < total_seg:
        total, enviados = _envios_nuevos(page, id_base, texto)
        if enviados:
            return True
        if total:                                  # está, pero todavía 'Pendiente': esperar
            sin_rastro = None
        elif page.locator('[aria-label="Añadir archivo"]').count():
            sin_rastro = None                      # la vista previa sigue abierta: el Enter no se registró
            if time.time() - inicio > previa_seg:
                break
        else:
            sin_rastro = sin_rastro or time.time()
            if time.time() - sin_rastro > sin_rastro_seg:
                break
        page.wait_for_timeout(1000)
    if _envios_nuevos(page, id_base, texto)[0]:
        print("  ⚠️ El mensaje sigue 'Pendiente': no lo reintento para no duplicarlo.")
        return True
    return False


def _limpiar_antes_de_reintentar(page, texto, id_base):
    """Tras un envío sin confirmar: True si en realidad salió (no se repite); si no, cierra la vista
    previa y vacía la caja para que el reintento arranque limpio."""
    if _esperar_rastro_del_envio(page, texto, id_base):
        return True
    _cerrar_vista_previa(page)
    try:
        page.locator('div[contenteditable="true"]').last.click()
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
    except Exception:
        pass
    page.wait_for_timeout(500)
    return False


def enviar_foto_con_texto(page, producto, id_base=None):
    """id_base: id del último mensaje del chat ANTES de empezar con este modelo (se mantiene igual entre
    el intento 1 y el 2, para saber si algo de este modelo ya salió)."""
    if producto.get("foto_url"):
        try:
            foto = obtener_foto_url(producto["foto_url"])
        except Exception as error:
            if not producto.get("foto"):
                raise
            print(f"  ⚠️ {producto['name']}: no pude bajar la portada de la tienda ({error}); mando la del proveedor.")
            foto = obtener_foto(producto["foto"])
    else:
        foto = obtener_foto(producto["foto"])
    copiar_imagen_al_portapapeles(foto)
    _cerrar_carteles(page)                  # un cartel de aviso tapaba la caja de texto (26/11)
    _cerrar_vista_previa(page)              # una vista previa colgada taparía la caja de texto
    if id_base is None:
        id_base, _ = _ultima_fila(page)
    caja = page.locator('div[contenteditable="true"]').last
    caja.click()
    page.wait_for_timeout(500)
    page.keyboard.press("Control+V")
    # Se espera a que la vista previa de la foto esté realmente abierta antes de escribir: con WhatsApp lento
    # tardaba más de 3,5 s, el texto no entraba como pie de foto y salía la foto sola (y luego otra con texto).
    fin_previa = time.time() + 45
    while time.time() < fin_previa and page.locator('[aria-label="Añadir archivo"]').count() == 0:
        page.wait_for_timeout(500)
    if page.locator('[aria-label="Añadir archivo"]').count() == 0:
        raise RuntimeError("La vista previa de la foto no se abrió en 45 s (WhatsApp lento): no escribo el texto.")
    page.wait_for_timeout(1500)
    page.keyboard.press("Control+A")        # por si quedó texto de un intento anterior: no duplicarlo
    page.keyboard.press("Delete")
    # Última barrera contra duplicados: si justo ahora ya apareció este modelo (salió tarde), no mandarlo otra vez.
    if not _escribir_y_enviar(page, producto["texto"], lambda: _envios_nuevos(page, id_base, producto["texto"])[0] == 0):
        print(f"  ⚠️ {producto['name']} ya había salido: no lo mando de nuevo.")
        _cerrar_vista_previa(page)
    return esperar_envio_nuevo(page, id_base, producto["texto"])


def enviar_texto(page, texto, id_base=None):
    _cerrar_carteles(page)
    if id_base is None:
        id_base, _ = _ultima_fila(page)
    page.locator('div[contenteditable="true"]').last.click()
    page.wait_for_timeout(500)
    if not _escribir_y_enviar(page, texto, lambda: _envios_nuevos(page, id_base, texto)[0] == 0):
        print("  ⚠️ El mensaje ya había salido: no lo mando de nuevo.")
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
    return esperar_envio_nuevo(page, id_base, texto)


def enviar_tanda(p, grupo, productos, estado=None, guardar=None, paso_manual=False, productos_g5=None,
                 productos_indumentaria=None, incluir_br=True, sesion=None,
                 texto_separador_ind=SEPARADOR_INDUMENTARIA, texto_precios_ind=MENSAJE_PRECIOS_INDUMENTARIA,
                 etiqueta_ind="IND ", productos_neceser=None):
    """Manda, en este orden: saludo, fotos BR, precios BR, separador G5, fotos G5, precios G5, separador
    indumentaria, fotos de indumentaria, precios de indumentaria (lo que falte, si hay estado). Un problema
    con las G5 o la indumentaria nunca corta lo ya mandado antes. Con incluir_br=False se saltean el saludo,
    las BR y sus precios (y no se mandan las G5): sirve para mandar solo la indumentaria. Devuelve un resumen."""
    productos_g5 = productos_g5 or []
    productos_indumentaria = productos_indumentaria or []
    productos_neceser = productos_neceser or []
    ya = set(estado["enviados"]) if estado else set()
    pendientes = [x for x in productos if x["id"] not in ya]
    pendientes_g5 = [x for x in productos_g5 if x["id"] not in ya]
    pendientes_ind = [x for x in productos_indumentaria if x["id"] not in ya]
    pendientes_nec = [x for x in productos_neceser if x["id"] not in ya]
    marcas = estado if estado is not None else {}   # sin estado (modo prueba) las marcas viven solo en esta tanda
    cuenta = {"enviados": 0, "fallidos": 0, "seguidas": 0}
    g5_cortado = False
    print(f"📨 Grupo «{grupo}»: {len(pendientes)} por mandar ({len(ya)} ya enviados antes)"
          + (f", más {len(pendientes_g5)} G5" if productos_g5 else "")
          + (f", más {len(pendientes_ind)} de indumentaria" if productos_indumentaria else "")
          + (f", más {len(pendientes_nec)} de neceser." if productos_neceser else "."))

    contexto, page = sesion if sesion else abrir_whatsapp(p)   # sesion: WhatsApp ya abierto y asentado de antemano
    try:
        abrir_grupo_robusto(page, grupo)
        if estado is not None:
            # Reanudación tras un corte: el último modelo que falló pudo haber salido igual (WhatsApp lo muestra
            # tarde). Si ya está en el chat se da por enviado en vez de mandarlo repetido.
            for x in list(productos) + list(productos_g5) + list(productos_indumentaria) + list(productos_neceser):
                if x["id"] in estado.get("dudosos", []) and x["id"] not in ya:
                    if _esta_en_las_ultimas_filas(page, x["texto"]):
                        print(f"  ℹ️ {x['name']} figuraba como fallido pero ya está en el chat: no lo repito.")
                        estado["enviados"].append(x["id"])
                        ya.add(x["id"])
                        guardar()
            pendientes = [x for x in productos if x["id"] not in ya]
            pendientes_g5 = [x for x in productos_g5 if x["id"] not in ya]
            pendientes_ind = [x for x in productos_indumentaria if x["id"] not in ya]
            pendientes_nec = [x for x in productos_neceser if x["id"] not in ya]

        def enviar_lista(lista, etiqueta="", tolerante=False):
            """False solo si, en una sección tolerante (G5, indumentaria), fallaron 3 seguidas y se dejó de
            intentar (en BR eso corta todo)."""
            for numero, producto in enumerate(lista, 1):
                abrir_grupo_robusto(page, grupo)               # vuelve a comprobar que sea el grupo correcto
                if paso_manual and cuenta["enviados"] == 0 and not ya:
                    print(f"\n🛑 PASO MANUAL: mandá a mano la foto de «{producto['name']}» con este texto:\n{producto['texto']}")
                    input("👉 Cuando esté ENVIADA, apretá ENTER acá: ")
                    ok = True
                else:
                    ok = False
                    id_base, _ = _ultima_fila(page)     # el mismo para los dos intentos de este modelo
                    for intento in (1, 2):
                        try:
                            ok = enviar_foto_con_texto(page, producto, id_base)
                        except Exception as error:
                            print(f"  ⚠️ {producto['name']} (intento {intento}): {error}")
                        if ok:
                            break
                        if intento == 1:
                            print(f"  ⚠️ {producto['name']}: el intento 1 no se confirmó, espero y reviso antes de reintentar.")
                            ok = _limpiar_antes_de_reintentar(page, producto["texto"], id_base)
                            if ok:
                                break
                    if not ok:
                        # Última mirada: con WhatsApp muy lento un mensaje puede aparecer minutos después. Si llegó, se
                        # da por enviado (si no, figuraría fallido y una reanudación lo mandaría repetido).
                        ok = _esperar_rastro_del_envio(page, producto["texto"], id_base,
                                                       sin_rastro_seg=45, previa_seg=30, total_seg=120)
                    if ok:
                        repetidos = _envios_nuevos(page, id_base, producto["texto"])[0]
                        if repetidos > 1:
                            avisar("Bot de WhatsApp: mensaje repetido",
                                   f"«{producto['name']}» salió {repetidos} veces en el grupo. Borrá la repetida a mano.")
                if ok:
                    cuenta["enviados"] += 1
                    cuenta["seguidas"] = 0
                    if estado is not None:
                        estado["enviados"].append(producto["id"])
                        # Un fallo seguido de envíos buenos casi siempre es un mensaje que llegó tarde: ya no es
                        # "dudoso" (si no, una reanudación lo mandaría repetido). Queda en el aviso final.
                        estado["dudosos"] = []
                        guardar()
                    pausa = random.uniform(*PAUSA_ENTRE_ENVIOS)
                    print(f"✅ [{etiqueta}{numero}/{len(lista)}] {producto['name']}. Pausa de {pausa:.0f}s...")
                    time.sleep(pausa)
                else:
                    cuenta["fallidos"] += 1
                    cuenta["seguidas"] += 1
                    print(f"❌ [{etiqueta}{numero}/{len(lista)}] {producto['name']}: no salió.")
                    if estado is not None:
                        estado.setdefault("dudosos", []).append(producto["id"])
                        guardar()
                    if tolerante:
                        if cuenta["seguidas"] >= 3:
                            avisar("Bot de WhatsApp", f"Fallaron 3 fotos seguidas en la sección {etiqueta.strip()}: "
                                                      "la dejo (lo anterior ya salió).")
                            return False
                        continue
                    if cuenta["enviados"] == 0 and cuenta["seguidas"] >= 2:
                        raise EnvioBloqueado("WhatsApp no aceptó el primer envío automático. "
                                             "Puede hacer falta el paso manual (--paso-manual).")
                    if cuenta["seguidas"] >= 3:
                        # Ya salieron envíos antes, así que WhatsApp sí acepta mensajes: lo más probable es que la
                        # página se haya colgado. Se corta para no seguir a ciegas y se reintenta con sesión nueva.
                        raise NavegadorColgado("Fallaron 3 envíos seguidos: se corta para no seguir a ciegas.")
            return True

        def enviar_mensaje(marca, texto, nombre):
            """Manda un texto suelto una sola vez por día (la marca queda en el estado)."""
            if marcas.get(marca):
                return True
            abrir_grupo_robusto(page, grupo)
            print(f"Mandando {nombre}...")
            id_base, _ = _ultima_fila(page)
            ok = False
            for intento in (1, 2):
                try:
                    ok = enviar_texto(page, texto, id_base)
                except Exception as error:
                    print(f"  ⚠️ {nombre} (intento {intento}): {error}")
                    page.keyboard.press("Escape")
                if not ok and intento == 1:
                    # Antes de reintentar, esperar bien por si el primero salió tarde (no duplicar).
                    ok = _esperar_rastro_del_envio(page, texto, id_base)
                if ok:
                    break
            if not ok:
                ok = _esperar_rastro_del_envio(page, texto, id_base, sin_rastro_seg=45, previa_seg=30, total_seg=120)
            if ok:
                marcas[marca] = True
                if estado is not None:
                    guardar()
                print(f"✅ {nombre[0].upper() + nombre[1:]}: enviado.")
            else:
                print(f"❌ {nombre[0].upper() + nombre[1:]}: no salió.")
            return ok

        precios = precios_g5 = precios_ind = None
        if incluir_br:
            if pendientes and not marcas.get("saludo_enviado"):
                if enviar_mensaje("saludo_enviado", SALUDO_INICIAL, "el saludo inicial"):
                    time.sleep(random.uniform(*PAUSA_ENTRE_ENVIOS))
            enviar_lista(pendientes)
            precios = enviar_mensaje("precios_enviados", MENSAJE_FINAL_PRECIOS, "el mensaje final de precios BR")

        if productos_g5 and incluir_br:
            try:
                if not marcas.get("separador_g5_enviado"):
                    pausa = random.uniform(*PAUSA_ANTES_SEPARADOR_G5)
                    print(f"Pausa de {pausa:.0f}s antes del separador G5...")
                    time.sleep(pausa)
                    enviar_mensaje("separador_g5_enviado", SEPARADOR_G5, "el separador G5")
                g5_cortado = not enviar_lista(pendientes_g5, "G5 ", True)
                if not g5_cortado:
                    precios_g5 = enviar_mensaje("precios_g5_enviados", MENSAJE_PRECIOS_G5, "el mensaje de precios G5")
                else:
                    precios_g5 = False
            except EnvioBloqueado as error:
                avisar("Bot de WhatsApp", f"Las G5 no se pudieron mandar: {error}")
                precios_g5 = False

        if productos_indumentaria:
            try:
                if not marcas.get("separador_indumentaria_enviado"):
                    pausa = random.uniform(*PAUSA_ANTES_SEPARADOR_G5)
                    print(f"Pausa de {pausa:.0f}s antes del separador de indumentaria...")
                    time.sleep(pausa)
                    enviar_mensaje("separador_indumentaria_enviado", texto_separador_ind, "el separador de indumentaria")
                if enviar_lista(pendientes_ind, etiqueta_ind, True):
                    # texto_precios_ind=None: sección sin mensaje de precios (por ejemplo --solo-br2)
                    precios_ind = (enviar_mensaje("precios_indumentaria_enviados", texto_precios_ind,
                                                  "el mensaje de precios de indumentaria")
                                   if texto_precios_ind else True)
                else:
                    precios_ind = False
            except EnvioBloqueado as error:
                avisar("Bot de WhatsApp", f"La indumentaria no se pudo mandar: {error}")
                precios_ind = False

        neceser = None
        if productos_neceser:
            try:
                if not marcas.get("separador_neceser_enviado"):
                    pausa = random.uniform(*PAUSA_ANTES_SEPARADOR_G5)
                    print(f"Pausa de {pausa:.0f}s antes del separador de neceser...")
                    time.sleep(pausa)
                    enviar_mensaje("separador_neceser_enviado", SEPARADOR_NECESER, "el separador de neceser")
                neceser = enviar_lista(pendientes_nec, "NEC ", True)
                if neceser:     # el mensaje de precios va después de TODAS las fotos
                    neceser = enviar_mensaje("precios_neceser_enviados", MENSAJE_PRECIOS_NECESER,
                                             "el mensaje de precios de neceser")
            except EnvioBloqueado as error:
                avisar("Bot de WhatsApp", f"El neceser no se pudo mandar: {error}")
                neceser = False

        promo = None
        if incluir_br:
            # Cierre del día: la oferta de tienda propia, después de todo el stock.
            if not marcas.get("promo_enviada"):
                pausa = random.uniform(*PAUSA_ANTES_SEPARADOR_G5)
                print(f"Pausa de {pausa:.0f}s antes del mensaje final de la tienda...")
                time.sleep(pausa)
            promo = enviar_mensaje("promo_enviada", MENSAJE_PROMO_TIENDA, "el mensaje final de la tienda")
        links = None
        if incluir_br:
            # Lo último de todo (26/11): el link de la tienda para pedir y el del catálogo para compartir (solo fotos).
            resultados = []
            for marca, texto, nombre in (("link_tienda_enviado", MENSAJE_LINK_TIENDA, "el link de la tienda para pedidos"),
                                         ("link_catalogo_enviado", MENSAJE_LINK_CATALOGO, "el link del catálogo para compartir")):
                if not marcas.get(marca):
                    time.sleep(random.uniform(*PAUSA_ENTRE_ENVIOS))
                resultados.append(enviar_mensaje(marca, texto, nombre))
            links = all(resultados)
        esperar_envios_pendientes(page)
    finally:
        contexto.close()
    return {"enviados": cuenta["enviados"], "fallidos": cuenta["fallidos"], "precios": precios,
            "precios_g5": precios_g5, "precios_indumentaria": precios_ind, "promo": promo, "neceser": neceser,
            "links": links}


# --- Estado diario -----------------------------------------------------------------
def cargar_estado():
    try:
        return json.loads(ARCHIVO_ESTADO.read_text(encoding="utf-8"))
    except Exception:
        return {}


def guardar_estado(estado):
    temporal = ARCHIVO_ESTADO.with_suffix(".tmp")
    temporal.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporal, ARCHIVO_ESTADO)


def sortear_hora():
    inicio = HORA_DESDE[0] * 3600 + HORA_DESDE[1] * 60
    fin = HORA_HASTA[0] * 3600 + HORA_HASTA[1] * 60
    segundos = random.randint(inicio, fin)
    return f"{segundos // 3600:02d}:{segundos % 3600 // 60:02d}:{segundos % 60:02d}"


def estado_de_hoy(forzar_ahora=False):
    hoy = datetime.now().date().isoformat()
    estado = cargar_estado()
    if estado.get("dia") != hoy:
        # La hora de hoy ya pudo sortearse (y anunciarse) al terminar el último envío.
        proxima = estado.get("proxima") or {}
        hora = proxima["hora"] if proxima.get("dia") == hoy else sortear_hora()
        estado = {"dia": hoy, "hora": hora, "enviados": [], "precios_enviados": False,
                  "saludo_enviado": False, "separador_g5_enviado": False, "precios_g5_enviados": False,
                  "separador_indumentaria_enviado": False, "precios_indumentaria_enviados": False,
                  "promo_enviada": False,
                  "terminado": False, "intentos": 0, "resultado": None}
        if proxima.get("dia", "") > hoy:
            estado["proxima"] = proxima         # lo ya anunciado para un día futuro (ej. el lunes) se conserva
        h, m, s = map(int, estado["hora"].split(":"))
        limite = datetime.now().replace(hour=h, minute=m, second=s, microsecond=0) + timedelta(minutes=TOLERANCIA_TARDE_MIN)
        if not forzar_ahora and datetime.now().weekday() in DIAS_SIN_ENVIO:
            estado["terminado"] = True
            estado["resultado"] = "Hoy no se envía stock (domingo)."
            print(f"📅 Hoy ({hoy}) no se envía stock.")
        elif not forzar_ahora and datetime.now() > limite:
            # El bot se abrió después de la hora de hoy (por ejemplo de noche): no es un error ni
            # hace falta avisar, simplemente el primer envío es mañana.
            estado["terminado"] = True
            estado["resultado"] = "El bot arrancó después de la hora de hoy: el primer envío es mañana."
            print(f"📅 Hoy ({hoy}) ya pasó la hora de envío: el primer envío es mañana.")
        else:
            print(f"📅 Hoy ({hoy}) el bot manda a las {estado['hora']}.")
    if forzar_ahora and not estado["terminado"]:
        estado["hora"] = datetime.now().strftime("%H:%M:%S")
    guardar_estado(estado)
    return estado


def proximo_dia_de_envio(desde=None):
    """Primer día después de `desde` (hoy por defecto) en que se manda stock; salta los DIAS_SIN_ENVIO."""
    dia = (desde or datetime.now().date()) + timedelta(days=1)
    while dia.weekday() in DIAS_SIN_ENVIO:
        dia += timedelta(days=1)
    return dia


def anunciar_proximo_envio(estado):
    """Sortea (una sola vez) la hora del próximo día de envío, la guarda para que sea la que se use, y la muestra."""
    dia = proximo_dia_de_envio()
    proxima = estado.get("proxima") or {}
    if proxima.get("dia") != dia.isoformat():
        proxima = {"dia": dia.isoformat(), "hora": sortear_hora()}
        estado["proxima"] = proxima
        guardar_estado(estado)
    nombre = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")[dia.weekday()]
    cuando = "mañana" if dia == datetime.now().date() + timedelta(days=1) else "el"
    print(f"📅 PRÓXIMO ENVÍO: {cuando} {nombre} {dia.strftime('%d/%m')} a las {proxima['hora']} "
          f"(el bot lo hace solo; dejá esta ventana abierta).")


def _precalentar_whatsapp(p, hora_objetivo):
    """Abre WhatsApp Web de antemano (tarda ~5 min en cargar y otro rato en asentarse) y lo deja esperando
    hasta la hora sorteada, así el primer mensaje sale a esa hora. Devuelve (contexto, page), o None si
    algo falla (entonces se abre a la hora, como antes). Una sesión vencida (QR) sí se informa ya."""
    contexto = None
    try:
        print(f"🔥 Abro WhatsApp Web ahora para que esté listo a las {hora_objetivo:%H:%M:%S}...")
        contexto, page = abrir_whatsapp(p)
        try:
            abrir_grupo(page, GRUPO_REAL)               # si hay un problema con el grupo, se ve con tiempo
        except GrupoNoEncontrado as error:
            print(f"  ⚠️ {error} (se vuelve a intentar a la hora de enviar)")
        ultima_revision = time.time()
        while datetime.now() < hora_objetivo:
            restante = (hora_objetivo - datetime.now()).total_seconds()
            page.wait_for_timeout(int(max(0.2, min(restante, 5)) * 1000))
            if time.time() - ultima_revision > 60:
                ultima_revision = time.time()
                if not page.locator("#pane-side").count():
                    raise RuntimeError("WhatsApp Web dejó de mostrar los chats mientras esperaba")
        print("✅ WhatsApp Web listo: empiezo a enviar.")
        return contexto, page
    except SesionVencida:
        if contexto:
            contexto.close()
        raise
    except Exception as error:
        print(f"⚠️ No pude dejar WhatsApp listo de antemano ({type(error).__name__}: {error}): lo abro a la hora.")
        try:
            if contexto:
                contexto.close()
        except Exception:
            pass
        return None


def ejecutar_envio_real(estado, hora_objetivo=None):
    """Un intento de envío al grupo real. Actualiza el estado según resultado. Con hora_objetivo (todavía
    en el futuro) abre WhatsApp antes y lo deja esperando hasta esa hora."""
    estado["intentos"] += 1
    guardar_estado(estado)
    try:
        with sync_playwright() as p:
            sesion = None
            if hora_objetivo and datetime.now() < hora_objetivo:
                for _ in range(3):      # si no sale a la primera, se reintenta mientras quede tiempo
                    if (hora_objetivo - datetime.now()).total_seconds() < 150:
                        break
                    sesion = _precalentar_whatsapp(p, hora_objetivo)
                    if sesion:
                        break
                    time.sleep(20)
                faltan = (hora_objetivo - datetime.now()).total_seconds()
                if not sesion and faltan > 0:
                    print(f"⏳ Espero hasta las {hora_objetivo:%H:%M:%S} (la hora sorteada) para enviar.")
                    time.sleep(faltan)
            try:
                # El catálogo se lee DESPUÉS de la espera: así el stock es el más fresco al momento de enviar.
                catalogo, origen = esperar_catalogo_fresco()
                productos = armar_productos(catalogo)
                print(f"📚 Catálogo de {origen} ({catalogo['generatedAt']}): {len(productos)} modelos para mandar.")
                productos_g5 = cargar_productos_g5()
                productos_ind = cargar_productos_indumentaria()
                productos_nec = cargar_productos_neceser()
            except Exception:
                if sesion:
                    sesion[0].close()
                raise
            resumen = enviar_tanda(p, GRUPO_REAL, productos, estado, lambda: guardar_estado(estado),
                                   productos_g5=productos_g5, productos_indumentaria=productos_ind, sesion=sesion,
                                   productos_neceser=productos_nec)
        estado["terminado"] = True
        estado["resultado"] = f"OK: {resumen['enviados']} enviados, {resumen['fallidos']} fallidos, precios={resumen['precios']}"
        if resumen["precios_g5"] is not None:
            estado["resultado"] += f", precios G5={resumen['precios_g5']}"
        if resumen["precios_indumentaria"] is not None:
            estado["resultado"] += f", precios indumentaria={resumen['precios_indumentaria']}"
        if resumen.get("neceser") is not None:
            estado["resultado"] += f", neceser={resumen['neceser']}"
        if resumen.get("promo") is not None:
            estado["resultado"] += f", mensaje final={resumen['promo']}"
        if resumen.get("links") is not None:
            estado["resultado"] += f", links={resumen['links']}"
        if resumen["fallidos"]:
            avisar("Bot de WhatsApp", f"Terminó, pero {resumen['fallidos']} modelo(s) no salieron. Revisá el log.")
        if not resumen["precios"]:
            avisar("Bot de WhatsApp", "El mensaje final de precios NO salió: mandalo a mano en el grupo.")
        if resumen["precios_g5"] is False:
            avisar("Bot de WhatsApp", "El mensaje de precios G5 NO salió: revisá el grupo y mandalo a mano si falta.")
        if resumen["precios_indumentaria"] is False:
            avisar("Bot de WhatsApp", "El mensaje de precios de INDUMENTARIA NO salió: revisá el grupo y mandalo a mano si falta.")
        if resumen.get("neceser") is False:
            avisar("Bot de WhatsApp", "El NECESER no se mandó completo: revisá el grupo.")
        if resumen.get("promo") is False:
            avisar("Bot de WhatsApp", "El mensaje final de la tienda NO salió: revisá el grupo y mandalo a mano si falta.")
        if resumen.get("links") is False:
            avisar("Bot de WhatsApp", "Los links de la tienda y del catálogo NO salieron completos: revisá el grupo y mandalos a mano si faltan.")
        print(f"🏁 {estado['resultado']}")
        anunciar_proximo_envio(estado)
    except (SesionVencida, GrupoNoEncontrado, EnvioBloqueado) as error:
        estado["terminado"] = True
        estado["resultado"] = f"ERROR: {error}"
        avisar("Bot de WhatsApp: necesita atención", str(error))
    except Exception as error:
        print(f"❌ Intento {estado['intentos']}/{MAX_INTENTOS_DIA} falló: {type(error).__name__}: {error}")
        if estado["intentos"] >= MAX_INTENTOS_DIA:
            estado["terminado"] = True
            estado["resultado"] = f"ERROR tras {MAX_INTENTOS_DIA} intentos: {error}"
            avisar("Bot de WhatsApp: no pudo mandar hoy", str(error))
        else:
            # Si WhatsApp se colgó a mitad del envío, una sesión nueva suele bastar: se reintenta enseguida.
            espera = ESPERA_TRAS_COLGARSE_MIN if isinstance(error, NavegadorColgado) else ESPERA_ENTRE_INTENTOS_MIN
            print(f"Reintento en {espera} min con una sesión nueva (lo ya enviado no se repite).")
            guardar_estado(estado)
            time.sleep(espera * 60)
    guardar_estado(estado)


_anunciado = []     # para repetir el aviso del próximo envío solo al arrancar el bot


def ciclo_diario():
    ahora = datetime.now()
    estado = estado_de_hoy()
    if estado["terminado"]:
        if estado.get("proxima", {}).get("dia") != proximo_dia_de_envio().isoformat() or not _anunciado:
            _anunciado.append(True)
            anunciar_proximo_envio(estado)
        manana = (ahora + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        time.sleep(max(60, min((manana - ahora).total_seconds(), 3600)))
        return
    h, m, s = map(int, estado["hora"].split(":"))
    objetivo = ahora.replace(hour=h, minute=m, second=s, microsecond=0)
    if ahora < objetivo:
        falta = (objetivo - ahora).total_seconds()
        if falta > PRECALENTAR_MIN * 60 + 5:
            # Todavía falta: se duerme hasta el momento de abrir WhatsApp de antemano (o 10 min como máximo).
            time.sleep(max(1, min(falta - PRECALENTAR_MIN * 60, 600)))
            return
        ejecutar_envio_real(estado, hora_objetivo=objetivo)   # abre WhatsApp ya y espera la hora
        return
    if ahora > objetivo + timedelta(minutes=TOLERANCIA_TARDE_MIN) and estado["intentos"] == 0:
        estado["terminado"] = True
        estado["resultado"] = "Omitido: la laptop estaba apagada o dormida a la hora programada."
        guardar_estado(estado)
        avisar("Bot de WhatsApp", estado["resultado"])
        return
    ejecutar_envio_real(estado)


# --- Modos ----------------------------------------------------------------------------
def modo_programado(ahora=False):
    if not GRUPO_REAL:
        print("❌ Falta configurar GRUPO_REAL en bot_whatsapp.py (todavía solo está el grupo de prueba).")
        return 2
    print(f"🤖 Bot de WhatsApp programado: manda a «{GRUPO_REAL}» cada día entre "
          f"{HORA_DESDE[0]:02d}:{HORA_DESDE[1]:02d} y {HORA_HASTA[0]:02d}:{HORA_HASTA[1]:02d}.")
    if ahora:
        ejecutar_envio_real(estado_de_hoy(forzar_ahora=True))
        return 0
    while True:
        try:
            ciclo_diario()
        except KeyboardInterrupt:
            raise
        except Exception as error:
            print(f"❌ Error inesperado en el ciclo diario: {type(error).__name__}: {error}")
            time.sleep(300)


def modo_prueba_programador():
    """Prueba larga del programa COMPLETO (hora sorteada, espera, catálogo del día, envío de todo el
    catálogo, estado y reintentos) pero comprimida: la hora se sortea entre 1 y 3 minutos desde ahora.
    Usa su propio archivo de estado y SIEMPRE manda al grupo de prueba, así que no toca el envío real
    de mañana ni hay nada que revertir después."""
    global ARCHIVO_ESTADO, GRUPO_REAL, HORA_DESDE, HORA_HASTA, DIAS_SIN_ENVIO
    DIAS_SIN_ENVIO = ()        # la prueba corre cualquier día
    ahora = datetime.now()
    desde, hasta = ahora + timedelta(minutes=1), ahora + timedelta(minutes=3)
    HORA_DESDE, HORA_HASTA = (desde.hour, desde.minute), (hasta.hour, hasta.minute)
    ARCHIVO_ESTADO = SCRIPT_DIR / "estado_bot_prueba.json"
    ARCHIVO_ESTADO.unlink(missing_ok=True)
    GRUPO_REAL = GRUPO_PRUEBA
    print(f"🧪 PRUEBA DEL PROGRAMADOR: manda TODO el catálogo a «{GRUPO_PRUEBA}» entre las "
          f"{desde:%H:%M} y las {hasta:%H:%M}. No toca el envío real.")
    while True:
        ciclo_diario()
        estado = cargar_estado()
        if estado.get("terminado"):
            print(f"🏁 Prueba del programador terminada: {estado.get('resultado')}")
            return 0 if str(estado.get("resultado", "")).startswith("OK") else 1


def modo_prueba(limite, paso_manual):
    catalogo, origen = cargar_catalogo()
    productos = armar_productos(catalogo)
    productos_g5 = cargar_productos_g5()
    productos_ind = cargar_productos_indumentaria()
    productos_nec = cargar_productos_neceser()
    if limite:
        productos, productos_g5, productos_ind, productos_nec = (productos[:limite], productos_g5[:limite],
                                                                 productos_ind[:limite], productos_nec[:limite])
    print(f"🧪 PRUEBA en «{GRUPO_PRUEBA}»: {len(productos)} modelos BR + {len(productos_g5)} G5 + "
          f"{len(productos_ind)} de indumentaria + {len(productos_nec)} de neceser "
          f"(catálogo de {origen}, {catalogo['generatedAt']}).")
    with sync_playwright() as p:
        resumen = enviar_tanda(p, GRUPO_PRUEBA, productos, paso_manual=paso_manual, productos_g5=productos_g5,
                               productos_indumentaria=productos_ind, productos_neceser=productos_nec)
    print(f"🏁 Prueba terminada: {resumen}")
    bien = (not resumen["fallidos"] and resumen["precios"] and resumen["precios_g5"] is not False
            and resumen["precios_indumentaria"] is not False and resumen.get("promo") is not False
            and resumen.get("links") is not False)
    return 0 if bien else 1


def modo_solo_indumentaria(en_prueba, limite):
    """Manda SOLO la indumentaria (separador, prendas y precios), sin saludo ni BR ni G5. Sirve para ponerse al día
    cuando un día se mandó todo menos la indumentaria. En el grupo real lleva su propio estado del día, así
    que si se corta y se vuelve a correr no repite lo ya enviado."""
    productos_ind = cargar_productos_indumentaria()
    if not productos_ind:
        print("❌ No hay indumentaria para mandar (sin stock o no se pudo leer): no mando nada.")
        return 1
    if limite:
        productos_ind = productos_ind[:limite]
    grupo = GRUPO_PRUEBA if en_prueba else GRUPO_REAL
    if not grupo:
        print("❌ Falta el grupo real en bot_config.json.")
        return 2
    global ARCHIVO_ESTADO
    estado = None
    if not en_prueba:
        ARCHIVO_ESTADO = SCRIPT_DIR / "estado_bot_indumentaria.json"
        estado = cargar_estado()
        if estado.get("dia") != datetime.now().date().isoformat():
            estado = {"dia": datetime.now().date().isoformat(), "enviados": []}
    print(f"👕 SOLO INDUMENTARIA a «{grupo}»: {len(productos_ind)} prendas" + (" (PRUEBA)." if en_prueba else "."))
    with sync_playwright() as p:
        resumen = enviar_tanda(p, grupo, [], estado, (lambda: guardar_estado(estado)) if estado is not None else None,
                               productos_indumentaria=productos_ind, incluir_br=False)
    print(f"🏁 Indumentaria terminada: {resumen}")
    return 0 if not resumen["fallidos"] and resumen["precios_indumentaria"] else 1


def modo_textos_prueba(cuales=None):
    """Manda a «Notas Whassap» (grupo de PRUEBA) los textos de precios que usa el bot, para revisarlos: BR, indumentaria
    y neceser (o solo los de `cuales`, por ejemplo ["br"]). No toca el grupo real."""
    textos = [("br", "precios BR", MENSAJE_FINAL_PRECIOS),
              ("indumentaria", "precios de indumentaria", MENSAJE_PRECIOS_INDUMENTARIA),
              ("neceser", "precios de neceser", MENSAJE_PRECIOS_NECESER),
              ("links", "link de la tienda para pedidos", MENSAJE_LINK_TIENDA),
              ("links", "link del catálogo para compartir", MENSAJE_LINK_CATALOGO)]
    if cuales:
        textos = [t for t in textos if t[0] in [c.lower() for c in cuales]]
    textos = [(nombre, texto) for _, nombre, texto in textos]
    if not textos:
        print("❌ Elegí al menos uno de: br, indumentaria, neceser, links.")
        return 2
    with sync_playwright() as p:
        contexto, page = abrir_whatsapp(p)
        try:
            abrir_grupo_robusto(page, GRUPO_PRUEBA)
            for nombre, texto in textos:
                id_base, _ = _ultima_fila(page)
                ok = False
                for intento in (1, 2):
                    try:
                        ok = enviar_texto(page, texto, id_base)
                    except Exception as error:
                        print(f"  ⚠️ {nombre} (intento {intento}): {error}")
                        page.keyboard.press("Escape")
                    if not ok and intento == 1:
                        ok = _esperar_rastro_del_envio(page, texto, id_base)
                    if ok:
                        break
                print(f"{'✅' if ok else '❌'} Texto de {nombre} en «{GRUPO_PRUEBA}»: {'enviado' if ok else 'NO salió'}.")
                time.sleep(random.uniform(*PAUSA_ENTRE_ENVIOS))
            esperar_envios_pendientes(page)
        finally:
            contexto.close()
    return 0


def modo_solo_neceser(en_prueba, limite):
    """Manda SOLO el neceser (separador + fotos con su stock), sin saludo, BR, G5, indumentaria ni precios. En el
    grupo real lleva su propio estado del día (estado_bot_neceser.json): si se corta, no repite lo ya enviado."""
    productos_nec = cargar_productos_neceser()
    if not productos_nec:
        print("❌ No hay neceser para mandar (sin stock o no se pudo leer): no mando nada.")
        return 1
    if limite:
        productos_nec = productos_nec[:limite]
    grupo = GRUPO_PRUEBA if en_prueba else GRUPO_REAL
    if not grupo:
        print("❌ Falta el grupo real en bot_config.json.")
        return 2
    global ARCHIVO_ESTADO
    estado = None
    if not en_prueba:
        ARCHIVO_ESTADO = SCRIPT_DIR / "estado_bot_neceser.json"
        estado = cargar_estado()
        if estado.get("dia") != datetime.now().date().isoformat():
            estado = {"dia": datetime.now().date().isoformat(), "enviados": []}
    print(f"👜 SOLO NECESER a «{grupo}»: {len(productos_nec)} productos" + (" (PRUEBA)." if en_prueba else "."))
    with sync_playwright() as p:
        resumen = enviar_tanda(p, grupo, [], estado, (lambda: guardar_estado(estado)) if estado is not None else None,
                               productos_neceser=productos_nec, incluir_br=False)
    print(f"🏁 Neceser terminado: {resumen}")
    return 0 if not resumen["fallidos"] and resumen["neceser"] is not False else 1


def modo_solo_br2(en_prueba, limite):
    """Manda SOLO las zapatillas BR de la segunda tienda (separador que aclara «talles BR» + fotos con sus talles),
    sin saludo, precios ni mensaje final. En el grupo real lleva su propio estado del día: si se corta y se vuelve a
    correr, no repite lo ya enviado."""
    productos_br2 = cargar_productos_br2()
    if not productos_br2:
        print("❌ No hay zapatillas BR2 para mandar (sin stock o no se pudo leer): no mando nada.")
        return 1
    if limite:
        productos_br2 = productos_br2[:limite]
    grupo = GRUPO_PRUEBA if en_prueba else GRUPO_REAL
    if not grupo:
        print("❌ Falta el grupo real en bot_config.json.")
        return 2
    global ARCHIVO_ESTADO
    estado = None
    if not en_prueba:
        ARCHIVO_ESTADO = SCRIPT_DIR / "estado_bot_br2.json"
        estado = cargar_estado()
        if estado.get("dia") != datetime.now().date().isoformat():
            estado = {"dia": datetime.now().date().isoformat(), "enviados": []}
    print(f"🇧🇷 SOLO BR2 a «{grupo}»: {len(productos_br2)} modelos" + (" (PRUEBA)." if en_prueba else "."))
    with sync_playwright() as p:
        resumen = enviar_tanda(p, grupo, [], estado, (lambda: guardar_estado(estado)) if estado is not None else None,
                               productos_indumentaria=productos_br2, incluir_br=False,
                               texto_separador_ind=SEPARADOR_BR2, texto_precios_ind=None, etiqueta_ind="BR2 ")
    print(f"🏁 BR2 terminado: {resumen}")
    return 0 if not resumen["fallidos"] else 1


def modo_dry_run():
    catalogo, origen = cargar_catalogo()
    productos = armar_productos(catalogo)
    print(f"Catálogo de {origen} ({catalogo['generatedAt']}, hace {_edad_catalogo(catalogo)}): "
          f"{len(catalogo['products'])} productos, {len(productos)} para mandar.")
    productos_g5 = cargar_productos_g5()
    productos_ind = cargar_productos_indumentaria()
    print("=" * 40)
    print(f"ORDEN DE LA TANDA: 0) saludo  1) {len(productos)} fotos BR  2) precios BR  "
          + (f"3) separador G5  4) {len(productos_g5)} fotos G5  5) precios G5  " if productos_g5 else "(sin G5 hoy)  ")
          + (f"6) separador indumentaria  7) {len(productos_ind)} prendas  8) precios indumentaria  "
             if productos_ind else "(sin indumentaria hoy)  ")
          + "9) mensaje final de la tienda")
    print("=" * 40)
    print("[0] SALUDO INICIAL:\n" + SALUDO_INICIAL)
    print("-" * 40)
    print("[1] FOTOS BR (las 3 primeras):")
    for producto in productos[:3]:
        print(producto["texto"])
        print("foto:", obtener_foto(producto["foto"]))
        print("-" * 40)
    if len(productos) > 3:
        print(f"... ({len(productos) - 3} modelos BR más)")
    print("[2] MENSAJE DE PRECIOS BR:\n" + MENSAJE_FINAL_PRECIOS)
    if productos_g5:
        print("-" * 40)
        print("[3] SEPARADOR (se manda con una pausa más larga antes):\n" + SEPARADOR_G5)
        print("-" * 40)
        print("[4] FOTOS G5 (las 3 primeras):")
        for producto in productos_g5[:3]:
            print(producto["texto"])
            print("foto:", obtener_foto(producto["foto"]))
            print("-" * 40)
        if len(productos_g5) > 3:
            print(f"... ({len(productos_g5) - 3} modelos G5 más)")
        print("[5] MENSAJE DE PRECIOS G5:\n" + MENSAJE_PRECIOS_G5)
    if productos_ind:
        print("-" * 40)
        print("[6] SEPARADOR DE INDUMENTARIA:" + chr(10) + SEPARADOR_INDUMENTARIA)
        print("-" * 40)
        print("[7] PRENDAS (las 3 primeras):")
        for producto in productos_ind[:3]:
            print(producto["texto"])
            print("foto:", producto["foto_url"])
            print("-" * 40)
        if len(productos_ind) > 3:
            print(f"... ({len(productos_ind) - 3} prendas más)")
        print("[8] MENSAJE DE PRECIOS DE INDUMENTARIA:" + chr(10) + MENSAJE_PRECIOS_INDUMENTARIA)
    print("-" * 40)
    print("[9] MENSAJE FINAL DE LA TIENDA:" + chr(10) + MENSAJE_PROMO_TIENDA)
    print("-" * 40)
    print("[10] LINKS (lo último de todo, cada uno en su mensaje):" + chr(10) + MENSAJE_LINK_TIENDA + chr(10) + "···" + chr(10) + MENSAJE_LINK_CATALOGO)
    print("-" * 40)
    print(f"Grupo de prueba: «{GRUPO_PRUEBA}» | grupo real: {GRUPO_REAL!r} | "
          f"ventana diaria {HORA_DESDE[0]:02d}:{HORA_DESDE[1]:02d}-{HORA_HASTA[0]:02d}:{HORA_HASTA[1]:02d}")
    return 0


def modo_diagnostico():
    """Abre WhatsApp y comprueba que cada grupo configurado se encuentre y se abra bien. NO manda nada."""
    with sync_playwright() as p:
        contexto, page = abrir_whatsapp(p)
        try:
            print("✅ WhatsApp Web cargó la lista de chats (la sesión está vinculada).")
            for etiqueta, grupo in (("de prueba", GRUPO_PRUEBA), ("real", GRUPO_REAL)):
                if not grupo:
                    print(f"— Grupo {etiqueta}: sin configurar.")
                    continue
                abrir_grupo(page, grupo)
                print(f"✅ Grupo {etiqueta} «{grupo}»: encontrado una sola vez, abierto y verificado por el título.")
        finally:
            contexto.close()
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--prueba", action="store_true")
    parser.add_argument("--prueba-programador", action="store_true")
    parser.add_argument("--limite", type=int, default=None)
    parser.add_argument("--ahora", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--diagnostico", action="store_true")
    parser.add_argument("--paso-manual", action="store_true")
    parser.add_argument("--solo-indumentaria", action="store_true",
                        help="manda solo la indumentaria al grupo real (con --prueba, al grupo de prueba)")
    parser.add_argument("--solo-br2", action="store_true",
                        help="manda solo las zapatillas BR de la segunda tienda (talles BR) al grupo real (con --prueba, al de prueba)")
    parser.add_argument("--ver-br2", action="store_true",
                        help="muestra cómo saldrían las zapatillas BR2 (sin abrir WhatsApp ni mandar nada)")
    parser.add_argument("--solo-neceser", action="store_true",
                        help="manda solo el neceser al grupo real (con --prueba, al grupo de prueba)")
    parser.add_argument("--ver-neceser", action="store_true",
                        help="muestra cómo saldría el neceser y baja las fotos (sin abrir WhatsApp ni mandar nada)")
    parser.add_argument("--textos-prueba", nargs="*", default=None, metavar="CUALES",
                        help="manda a «Notas Whassap» (solo prueba) los textos de precios: sin más, BR, indumentaria y "
                             "neceser; o solo los que digas (br indumentaria neceser)")
    args = parser.parse_args()

    if args.ver_neceser:
        productos = cargar_productos_neceser()
        print(SEPARADOR_NECESER)
        for x in productos:
            print("-" * 30)
            print(x["texto"])
            foto = obtener_foto_url(x["foto_url"])
            print("foto:", foto, f"({foto.stat().st_size // 1024} KB)")
        return 0
    if args.ver_br2:
        productos = cargar_productos_br2()
        print(SEPARADOR_BR2)
        for x in productos:
            print("-" * 30)
            print(x["texto"])
        return 0
    if args.dry_run:
        return modo_dry_run()
    candado = tomar_candado_unico()
    if candado is None:
        print("❌ Ya hay otro bot de WhatsApp abierto en esta laptop: cierro este para no mandar todo duplicado.")
        return 3
    if args.diagnostico:
        return modo_diagnostico()
    if args.prueba_programador:
        return modo_prueba_programador()
    if args.solo_indumentaria:
        return modo_solo_indumentaria(args.prueba, args.limite)
    if args.solo_br2:
        return modo_solo_br2(args.prueba, args.limite)
    if args.solo_neceser:
        return modo_solo_neceser(args.prueba, args.limite)
    if args.textos_prueba is not None:
        return modo_textos_prueba(args.textos_prueba)
    if args.prueba:
        return modo_prueba(3 if args.limite is None else args.limite, args.paso_manual)
    return modo_programado(ahora=args.ahora)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Bot detenido.")
