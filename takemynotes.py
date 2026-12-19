"""TakeMyNotes
- Sin argumentos: widget flotante NATIVO (Tkinter, transparente, ligero). Graba y transcribe.
- --window: ventana grande estilo Apple (pywebview). Lee la carpeta notas/. Se abre a demanda.
Los dos procesos se comunican por archivos en notas/ (nada de llamadas entre hilos)."""
import os, re, sys, json, difflib, time, types, wave, base64, ctypes, socket, logging, sqlite3, threading, datetime, subprocess
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from contextlib import contextmanager
from functools import lru_cache
import numpy as np
from itertools import zip_longest
# groq se importa donde se usa: arrastra httpx, pydantic y anyio (~0,5-1 s y ~40 MB) y el widget,
# que es el proceso que vive siempre, no lo necesita hasta que termina una reunión.


def Groq(**kw):
    from groq import Groq as G
    return G(**kw)

VERSION = "1.0007"        # la única: build.bat se la pasa a installer.iss; selftest la compara
                          # con el primer título de CHANGELOG.md
SR = 16000
BLOCK = 2048
CHUNK_SECS = 600
# Umbrales de RMS, no de pico: ver rms(). Salen de medir las 14 sesiones grabadas hasta hoy.
SILENCE = 0.004           # rms por debajo de esto => el tramo es silencio (ver has_voice)
VOICE = 0.01              # rms por encima de esto => alguien habló (ver idle_state)
VOICE_FRAC = 0.15         # fracción de bloques con voz por debajo de la cual el canal está mudo:
                          # en las 13 sesiones con audio bueno el mínimo fue 39%, en la muda 4.7%
TURN_CHARS = 700          # tope de un turno. Sin esto, una sesión donde TODOS los segmentos
                          # llevan la misma etiqueta (colapso de eco, o un solo canal con audio)
                          # se juntaba en un único turno de 42 KB: un muro sin párrafos, con un
                          # solo t=0.0, sin puntos de salto y sin resaltado al reproducir.
                          # En las sesiones que salen bien el turno medio son ~170 chars, así que
                          # esto no las toca.
IDLE_WARN = 300           # segundos sin voz en ningún canal => preguntar si seguimos
IDLE_STOP = 120           # segundos más sin respuesta => detener y procesar lo grabado
WHISPER = "whisper-large-v3-turbo"
CHAT = "openai/gpt-oss-120b"   # Groq retiró llama-3.3-70b-versatile (404 model_not_found).
                              # Razona en un campo aparte, así content llega limpio (qwen3.6
                              # mete su <think> dentro del texto). Si cae, ver switch_chat()
CHAT_ALT = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "groq/compound"]   # relevos, en orden
ECHO_JIT = 2.0            # los timestamps de los dos canales derivan unos segundos entre sí
ECHO_SPAN = 40.0          # ningún segmento de Whisper dura más: hasta ahí se busca hacia atrás
ECHO_SIM = 0.5            # solape de palabras por encima del cual son la misma frase
ECHO_DUP = 0.6            # eco en más de esta fracción de las palabras del micro => micro sucio
ECHO_MIN = 0.15           # y aportando menos que esto => no hay nada que separar, texto plano
# El tier gratis da 8000 tokens por minuto y Groq cuenta la ENTRADA MÁS el tope de salida que
# pidas: los dos números de acá abajo tienen que sumar menos que eso o el request ni sale (413).
CHAT_CHARS = 12000        # ~3.2k tokens de entrada por request
CHAT_OUT = 4096           # tope de salida. Sin pedirlo, Groq pone 3072 y el texto sale cortado a
                          # media palabra: el "pensar" de gpt-oss gasta de este mismo balde.
                          # Probado darle al tramo 20k de entrada a cambio de 2k de salida: se
                          # queda sin sitio donde escribir y devuelve secciones vacías. Manda la
                          # salida, no la entrada.
# Gemini, opcional y solo para resumir/chatear (la transcripción sigue en Groq, que es quien
# tiene Whisper). Expone un endpoint con la misma forma que el de OpenAI, así que el SDK de Groq
# le habla tal cual cambiándole la base_url: cero dependencias nuevas.
TRAMO_OUT = 3072          # los tramos salen en 400-800 tokens: pedir 4096 era pagar 7,2k de TPM por
                          # request y esperar ~55 s entre tramos. 2048 se quedaba corto en una
                          # reunión densa (SPRINT 09/10: tramo cortado, se perdía su final);
                          # 3072 son ~6,3k de TPM. Solo Groq: Gemini no tiene TPM.
TEMP = 0.3                # esto es extracción: el 1.0 por defecto da actas distintas en cada
                          # corrida e inventa más
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_CHAT = "gemini-3.1-flash-lite"   # 17/12: Lite da ~500 por día (Flash, 20) y contesta en
                          # 2-7 s; probado con dos reuniones reales, el acta sale tan buena como
                          # la de Flash. Los Flash grandes daban 503 a cada rato (17 en 8 días).
GEMINI_ALT = [GEMINI_CHAT, "gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.8-flash"]
                          # relevos de Gemini en orden, antes de caer a Groq: la cuota es por
                          # modelo. Los dos grandes son gratis pero el 17/12 tardaban 1-3 min.
GEMINI_CHARS = 400000     # ~100k tokens: la reunión entera en un request, sin trocear
GEMINI_OUT = 32768        # los flash de Gemini razonan largo y el "pensar" sale de este mismo
                          # balde: con 8192 (el número que venía de Groq, donde lo limita el TPM)
                          # gemini-3.5-flash truncaba el acta en 4 de 6 llamadas. Acá no hay TPM
                          # que lo pague, así que ser tacaño solo corta resúmenes.

AUTO_RETRY = 120          # s entre barridos de sesiones en error
AUTO_RETRIES = 5          # intentos automáticos por sesión: una key mala no reintenta para siempre

BASE = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__)))
# notas/ es la bóveda (se abre en Obsidian): Empresa/Proyecto/… con lo publicado. Lo interno de
# la app (JSON de trabajo, audio, capturas sin publicar, índice, logs) vive en notas/.app, que
# Obsidian no muestra por empezar con punto. Las rutas de los eventos van relativas a LIB.
LIB = os.path.join(BASE, "notas")
NOTAS = os.path.join(LIB, ".app")
SETTINGS_PATH = os.path.join(BASE, "settings.json")
ACTION = os.path.join(BASE, ".action")     # el widget le pide algo a la ventana (abrir ⚙)
SHOW_WIDGET = os.path.join(BASE, ".show-widget")   # y la ventana al widget: «mostrate»


def res(rel):
    root = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, rel)


log = logging.getLogger("tmn")


# Códigos de Windows que llegan crudos («Error 0x88890004») desde soundcard/COM, en palabras.
HRESULTS = {
    0x88890004: "se desconectó o cambió el dispositivo de audio (audífonos, USB, Bluetooth)",
    0x8889000A: "otra app tiene el dispositivo de audio en modo exclusivo",
    0x88890008: "el dispositivo de audio no acepta el formato pedido",
    0x80070005: "Windows negó el acceso: revisa Privacidad > Micrófono",
    0x80070490: "no hay dispositivo de audio predeterminado (¿nada conectado?)",
    0x800401F0: "COM sin inicializar en este hilo (falla interna, ver com_mta)",
    0x100000001: "soundcard encontró COM ya inicializado al importarse (falla interna)",
}


def causa(e):
    """La causa probable de una excepción, en palabras, o '' si no se sabe. La pone el log
    debajo de cada traceback: «Error 0x88890004» solo se entiende sabiéndolo de memoria."""
    if e is None:
        return ""
    m = re.search(r"0x([0-9a-fA-F]{8,9})", str(e))
    if m and int(m.group(1), 16) in HRESULTS:
        return HRESULTS[int(m.group(1), 16)]
    win, no = getattr(e, "winerror", None), getattr(e, "errno", None)
    if win in (32, 33) or (isinstance(e, PermissionError) and win == 5):
        return "el archivo lo tiene abierto otro proceso (la otra ventana de la app, OneDrive o un antivirus)"
    if win == 112 or no == 28:
        return "disco lleno"
    if isinstance(e, FileNotFoundError) and len(str(getattr(e, "filename", "") or "")) > 240:
        return "ruta de más de 260 caracteres: nombre de carpeta demasiado largo"
    if isinstance(e, (TimeoutError, ConnectionError, socket.gaierror)):
        return "sin red o el servicio no contesta"
    if getattr(e, "status_code", None) or e.__class__.__name__ in ("APIConnectionError",
                                                                   "APITimeoutError"):
        return humano(e)
    return ""


class _Formato(logging.Formatter):
    """Como el de siempre, más una línea «Causa probable: …» debajo del traceback."""
    def formatException(self, ei):
        txt = super().formatException(ei)
        c = causa(ei[1])
        return f"{txt}\nCausa probable: {c}" if c else txt


def apply_debug(st):
    """Modo diagnóstico (Configuración): el log de la app pasa a DEBUG y anota cada paso con
    cuánto tardó. Apagado, solo lo importante y los errores."""
    log.setLevel(logging.DEBUG if st.get("debug") else logging.INFO)


@contextmanager
def timed(label, min_s=0.0):
    """En modo diagnóstico, «label: 3.2 s» al terminar (o «falló a los …»). min_s: solo si tardó
    más que eso, para lo que corre a cada rato (la lista de la ventana cada 2,5 s)."""
    if not log.isEnabledFor(logging.DEBUG):
        yield
        return
    t = time.time()
    try:
        yield
    except BaseException:
        log.debug("%s: falló a los %.1f s", label, time.time() - t)
        raise
    if time.time() - t >= min_s:
        log.debug("%s: %.1f s", label, time.time() - t)


def setup_log(who):
    """Log rotativo en notas/: sin consola (el .exe es --noconsole) es lo único que queda
    para diagnosticar la máquina de otra persona. Un archivo por proceso, porque rotar el
    mismo archivo desde dos procesos falla en Windows (el rename choca con el lock).
    # ponytail: si algún día hay >1 widget a la vez, meter el pid en el nombre."""
    from logging.handlers import RotatingFileHandler
    os.makedirs(NOTAS, exist_ok=True)
    h = RotatingFileHandler(os.path.join(NOTAS, f"takemynotes-{who}.log"), maxBytes=1_000_000,
                            backupCount=3, encoding="utf-8")
    h.setFormatter(_Formato("%(asctime)s pid%(process)d %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[h])
    apply_debug(load_settings())


# ---------- audio ----------
def _to_i16(x):
    return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()


def rms(a):
    """Volumen del tramo. NO el pico, que es lo que había acá y por lo que la sesión
    20260831_120332 pasó las tres guardas de silencio (canal mudo, auto-stop por inactividad y
    has_voice) con 38 minutos de silencio digital: el chasquido de arranque marcaba pico 0.72 y
    ya nada volvía a mirar. Un click tiene pico alto y rms ~0; la voz tiene crest factor ~4."""
    return float(np.sqrt(np.mean(np.square(a, dtype=np.float64)))) if len(a) else 0.0


def canal_mudo(voz, total):
    """Un canal está mudo si casi ningún bloque tuvo volumen de voz. Fracción y no cuenta
    absoluta: en una reunión de una hora, 20 bloques con ruido son nada, y en una de dos minutos
    son la reunión entera."""
    return voz < VOICE_FRAC * total if total else True


def _open_wav(path):
    w = wave.open(path, "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
    return w


def wav_chunks(paths, secs=CHUNK_SECS):
    """Los WAV de `paths` en trozos crudos de `secs`, leídos de a uno. Antes se cargaba el canal
    entero en float32 y se duplicaba normalizado: una hora son 230 MB por array, y la reunión de
    1 h 45 llegaba a ~2,5 GB de pico (MemoryError en una máquina de 8 GB con Teams abierto). Un
    trozo de 10 min son 38 MB. Con dos rutas los mezcla trozo a trozo, alineados por tiempo."""
    ws = [wave.open(p, "rb") for p in paths if os.path.exists(p)]
    try:
        while True:
            parts = []
            for w in ws:
                x = np.frombuffer(w.readframes(SR * secs), "<i2").astype("float32")
                x /= 32767.0
                parts.append(x)
            if not any(len(x) for x in parts):
                return
            yield parts[0] if len(parts) == 1 else mix_arrays(*parts)
    finally:
        for w in ws:
            w.close()


def write_mix(dst, paths):
    """El .wav de auditoría, mezclado en streaming: nunca tiene la reunión entera en memoria."""
    w = _open_wav(dst)
    try:
        for x in wav_chunks(paths):
            w.writeframes(_to_i16(x))
    finally:
        w.close()


def wav_frames(path):
    if not os.path.exists(path):
        return 0
    with wave.open(path, "rb") as w:
        return w.getnframes()


def write_mono(path, samples):
    w = _open_wav(path)
    w.writeframes(_to_i16(samples))
    w.close()


def cleanup(x):
    """Quita DC y normaliza el pico, EN SITIO (cada copia de un trozo son 38 MB). Se aplica por
    trozo: normalizar por tramo es igual o mejor para Whisper que por sesión entera.
    # ponytail: sin denoise espectral; subir si hace falta."""
    if len(x) == 0:
        return x
    x -= x.mean()
    peak = float(np.abs(x).max())
    if peak > 0:
        x *= 0.9 / peak
    return x


def mix_arrays(mic, loop):
    n = max(len(mic), len(loop))
    if n == 0:
        return np.zeros(0, "float32")
    mic = np.pad(mic, (0, n - len(mic)))
    loop = np.pad(loop, (0, n - len(loop)))
    return np.clip(mic * 0.8 + loop * 0.8, -1, 1)


def chan_path(sid, which):
    return os.path.join(NOTAS, f"_{sid}_{which}.wav")


CANALES = ("mic", "loop", "micaec")   # micaec: el micro del AEC, quitado el 17/12 (no bajaba el
                                      # eco: 48 % -> 48 %). Queda para limpiar sesiones viejas


APP_FILE = re.compile(r"(\d{8}_\d{6}(_shot\d+\.png|\.json|\.json\.bak|\.wav|\.md)|_.+\.wav|\.search\.db"
                      r"|takemynotes-\w+\.log(\.\d+)?)$")


def migrate_app_dir():
    """Hasta la 1.0002 todo vivía suelto en notas/: lo pasa a notas/.app. Las capturas viejas
    quedan como eventos sin offset (no se sabe en qué minuto se tomaron) y con la hora del
    archivo. Idempotente: sin nada en la raíz no hace nada. Bajo el mutex de _patch para que el
    widget y la ventana no la corran a la vez. Un log abierto por el otro proceso no se puede
    mover: queda, y lo mueve la próxima."""
    if not os.path.isdir(LIB):
        return
    with _patch_lock():
        os.makedirs(NOTAS, exist_ok=True)
        for f in os.listdir(LIB):
            if APP_FILE.match(f) and os.path.isfile(os.path.join(LIB, f)):
                try:
                    _replace(os.path.join(LIB, f), os.path.join(NOTAS, f))
                except OSError:
                    pass
        for s in iter_sessions():
            if "events" in s:
                continue
            s["events"] = [
                {"id": f"E{i:03d}", "type": "capture", "offset": None,
                 "captured_at": datetime.datetime.fromtimestamp(os.path.getmtime(p)).astimezone()
                                .isoformat(timespec="seconds"),
                 "during_session": True, "file": ".app/" + os.path.basename(p)}
                for i, p in enumerate(sorted(
                    os.path.join(NOTAS, f) for f in os.listdir(NOTAS)
                    if f.startswith(s["id"] + "_shot") and f.endswith(".png")), 1)]
            store_session(s)


def grab_png(path, hwnd=None):
    """Captura de todo el escritorio a PNG (o solo de la ventana `hwnd`)."""
    grab_image(hwnd).save(path)


@contextmanager
def dpi_aware():
    """El contexto de DPI se pone y se saca en este mismo hilo porque el proceso del widget a
    propósito NO es DPI-aware (ver set_dpi_aware): sin esto Windows le miente el tamaño de la
    pantalla, y la captura sale escalada y borrosa, o los puntos de la pantalla corridos."""
    u, old = ctypes.windll.user32, None
    try:
        u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        u.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        old = u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))   # PER_MONITOR_AWARE_V2
    except Exception:            # Windows < 1703: sale a la resolución virtualizada y listo
        log.warning("captura sin DPI awareness", exc_info=True)
    try:
        yield
    finally:
        if old:
            u.SetThreadDpiAwarenessContext(old)


def covered(hwnd, rect):
    """¿Otra app tapa el centro de `rect` (x, y, w, h, en píxeles de la ventana `hwnd`)? Se compara
    el proceso y no la ventana: Zoom pinta en ventanas hijas y paneles propios, que no tapan."""
    u = ctypes.windll.user32
    u.WindowFromPoint.argtypes, u.WindowFromPoint.restype = [wintypes.POINT], wintypes.HWND
    with dpi_aware():
        r = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        x, y, w, h = rect
        top = u.WindowFromPoint(wintypes.POINT(r.left + x + w // 2, r.top + y + h // 2))
    pids = []
    for h_ in (hwnd, top):
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(h_, ctypes.byref(pid))
        pids.append(pid.value)
    return pids[0] != pids[1]


def print_window(hwnd):
    """La ventana `hwnd` pintada por ella misma (PrintWindow con PW_RENDERFULLCONTENT): sale
    aunque otra la tape. Probado con Zoom el 23/10, tapado por el navegador: entera en 0,1 s.
    -> Image (con info["pw"]) o None si no se pudo o salió negra (lo que dibuja con la GPU)."""
    from PIL import Image
    u, g = ctypes.windll.user32, ctypes.windll.gdi32
    vp = ctypes.c_void_p
    for f, a in ((u.GetWindowDC, [wintypes.HWND]), (g.CreateCompatibleDC, [vp]),
                 (g.CreateCompatibleBitmap, [vp, ctypes.c_int, ctypes.c_int]),
                 (g.SelectObject, [vp, vp])):
        f.argtypes, f.restype = a, vp
    u.PrintWindow.argtypes = [wintypes.HWND, vp, ctypes.c_uint]
    u.ReleaseDC.argtypes = [wintypes.HWND, vp]
    g.GetBitmapBits.argtypes = [vp, ctypes.c_long, vp]
    g.DeleteObject.argtypes = g.DeleteDC.argtypes = [vp]
    with dpi_aware():
        r = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        if r.left <= -30000 or w <= 0 or h <= 0:          # minimizada
            return None
        wdc = u.GetWindowDC(hwnd)
        dc, bm = g.CreateCompatibleDC(wdc), g.CreateCompatibleBitmap(wdc, w, h)
        try:
            g.SelectObject(dc, bm)
            ok = u.PrintWindow(hwnd, dc, 2)               # 2 = PW_RENDERFULLCONTENT
            buf = ctypes.create_string_buffer(w * h * 4)
            g.GetBitmapBits(bm, len(buf), buf)
        finally:
            g.DeleteObject(bm); g.DeleteDC(dc); u.ReleaseDC(hwnd, wdc)
    if not ok:
        return None
    im = Image.frombuffer("RGB", (w, h), buf.raw, "raw", "BGRX", 0, 1)
    if max(b[1] for b in im.getextrema()) < 10:
        return None
    im.info["pw"] = True
    return im


def grab_image(hwnd=None):
    """Captura de todo el escritorio (o solo de la ventana `hwnd`), en memoria. all_screens: con dos
    monitores el default agarra solo el primario. La ventana sale con print_window, aunque esté
    tapada; si no se pudo, recortada del escritorio (y entonces lo que la tape sale encima)."""
    from PIL import ImageGrab
    u = ctypes.windll.user32
    im = hwnd and print_window(hwnd)
    if im:
        return im
    with dpi_aware():
        im = ImageGrab.grab(all_screens=True)
        if hwnd:
            r = wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            if r.left <= -30000 or r.right <= r.left:      # minimizada: no hay nada que ver
                raise ValueError("ventana minimizada")
            vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)   # origen del escritorio
            im = im.crop((r.left - vx, r.top - vy, r.right - vx, r.bottom - vy))
        return im


# ---------- lectura de pantalla (fase 4; opcional, «Leer la pantalla de la reunión») ----------
# Títulos de las ventanas de reunión. Zoom y Meet medidos; Teams es la mejor apuesta hasta la
# sonda de UIA (uia_probe) en una reunión real de Teams.
# ponytail: por título. Una app que cambie su título deja de detectarse; agregar su patrón acá.
MEETING_TITLES = (
    re.compile(r"^(?:Zoom Meeting|Reunión de Zoom)(?: - (?P<n>.+))?$"),
    re.compile(r"^Meet - (?P<n>.+?)(?: - [^-]+)?$"),          # pestaña de Meet en el navegador
    re.compile(r"^(?P<n>.+?) \| (?:Reunión|Meeting|Llamada|Call)\b.*Microsoft Teams"),
)


def meeting_name(title):
    """Título de una ventana -> nombre de la reunión ('' si no lo dice), o None si no es una.
    Las salas de Zoom de la oficina llevan una letra para ordenarlas («m) OFICINA FAS»): fuera."""
    for rx in MEETING_TITLES:
        m = rx.match(title or "")
        if m:
            return clean_name(re.sub(r"^[a-z]\)\s+", "", m.group("n") or ""))
    return None


# La antesala de Teams y el código de Meet no son el nombre de la reunión: mientras se graba,
# cualquier otro nombre les gana (ver _screen_tick)
LOBBY_NAMES = {"unión a la reunión", "unirse a la reunión", "join meeting", "lobby",
               "sala de espera"}


def generic_meeting(n):
    return not n or n.lower() in LOBBY_NAMES or bool(re.fullmatch(r"[a-z]{3}-[a-z]{4}-[a-z]{3}", n))


def window_titles():
    """[(hwnd, título)] de las ventanas visibles. Solo títulos: no hace falta UIA para esto."""
    u, out = ctypes.windll.user32, []

    def cb(hwnd, _):
        n = u.GetWindowTextLengthW(hwnd)
        if n and u.IsWindowVisible(hwnd):
            b = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, b, n + 1)
            out.append((hwnd, b.value))
        return True
    u.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(cb), 0)
    return out


def meeting_now():
    """(hwnd, nombre) de la reunión abierta (Zoom, Meet, Teams), o None."""
    for hwnd, t in window_titles():
        n = meeting_name(t)
        if n is not None:
            return hwnd, n
    return None


# Windows PowerShell 5.1 y no pwsh 7: el 7 no carga los tipos WinRT. Medido: ~2 s por imagen,
# casi todo el arranque de PowerShell.
# ponytail: un proceso por imagen. Si molesta, pasar a los paquetes winrt-Windows.Media.Ocr.
OCR_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(); $t.Result }
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('es-MX'))
if (-not $eng) { $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
$res = Await ($eng.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
$stream.Dispose()
$res.Lines | ForEach-Object { $_.Text }
"""


def run_ps(script, what, timeout=60):
    """Windows PowerShell 5.1 con `script`, sin ventana -> [líneas de la salida]; [] si falló
    (el porqué queda en el log como «what: …»)."""
    try:
        with timed(what):
            r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                                base64.b64encode(script.encode("utf-16-le")).decode()],
                               capture_output=True, timeout=timeout, creationflags=0x08000000)
    except (OSError, subprocess.TimeoutExpired):
        log.warning("%s", what, exc_info=True)
        return []
    if r.returncode:
        log.warning("%s: %s", what, r.stderr.decode("utf-8", "replace")[-300:])
        return []
    return [x.rstrip() for x in r.stdout.decode("utf-8", "replace").splitlines() if x.strip()]


def to_webp(src, dst):
    """La captura publicada en WebP calidad 90: un cuarto del PNG (61 capturas reales: 28 MB ->
    7 MB) y a la vista igual. Con pérdida: el OCR de un WebP lee 10-30% menos palabras, por eso
    se convierte al publicar, cuando ocr_events ya leyó el PNG original. Borra el PNG.
    -> True si quedó convertida."""
    from PIL import Image
    try:
        with Image.open(src) as im:
            im.convert("RGB").save(dst + ".tmp", "WEBP", quality=90, method=4)
        os.replace(dst + ".tmp", dst)
        os.remove(src)
        return True
    except Exception:
        log.warning("no se pudo pasar %s a WebP", src, exc_info=True)
        try:
            os.remove(dst + ".tmp")
        except OSError:
            pass
        return False


def ocr_png(path):
    """Las líneas de texto de una imagen con el OCR de Windows (Windows.Media.Ocr, es-MX). Local,
    sin cuota. -> [líneas]; [] si no se pudo."""
    script = f"$path = '{os.path.abspath(path).replace(chr(39), chr(39) * 2)}'\n" + OCR_PS
    return [x.strip() for x in run_ps(script, f"OCR de {os.path.basename(path)}")]


# 5.0 (docs/plan-2026-10-21.md): lo que era tools/poc_pantalla.ps1, contra UNA ventana. Muestras
# cada 0,5 s del árbol de UI Automation; lo que cambia entre una y otra es el candidato a «quién
# habla». Solo nombres y tipos de controles, lo mismo que lee un lector de pantalla.
UIA_PS = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$TS = [System.Windows.Automation.TreeScope]
$TODO = [System.Windows.Automation.Condition]::TrueCondition
$w = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$hwnd)
"=== $($w.Current.Name) [$($w.Current.ClassName)]"
$prev = @{}
$reloj = [Diagnostics.Stopwatch]::StartNew()
for ($i = 1; $i -le $muestras -and $reloj.Elapsed.TotalSeconds -lt $tope; $i++) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $now = @{}
    foreach ($e in $w.FindAll($TS::Descendants, $TODO)) {
        $c = $e.Current
        if ($c.Name) { $now["$($c.ControlType.ProgrammaticName) | $($c.Name) | $($c.ItemStatus) | $($c.HelpText)"] = 1 }
    }
    "-- muestra ${i}: $($now.Count) con nombre, $($sw.ElapsedMilliseconds) ms"
    if ($i -eq 1) { $now.Keys | Sort-Object | Select-Object -First 300 | ForEach-Object { "   $_" } }
    else {
        $now.Keys | Where-Object { -not $prev.ContainsKey($_) } | ForEach-Object { " + $_" }
        $prev.Keys | Where-Object { -not $now.ContainsKey($_) } | ForEach-Object { " - $_" }
    }
    $prev = $now
    Start-Sleep -Milliseconds 500
}
"""
UIA_MAX_LINES = 3000      # un chat que se mueve puede dar miles de cambios: el log no es para eso


def uia_probe(hwnd, muestras=60, tope=30):
    """5.0: la sonda de UIA sobre la ventana de la reunión, al log («uia: …»). Solo en modo
    diagnóstico (ver _screen_tick). Devuelve las líneas, para el selftest."""
    out = run_ps(f"$hwnd = {int(hwnd)}; $muestras = {muestras}; $tope = {tope}\n" + UIA_PS,
                 "sonda UIA", timeout=tope + 60)[:UIA_MAX_LINES]
    for x in out:
        log.debug("uia: %s", x)
    return out


# P5 (17/12): Meet expone los nombres de los mosaicos por UIA como ControlType.Text (sesión
# 20261110_120309: los 8 participantes, en 65 ms). Una sola foto del árbol, sin captura ni OCR.
UIA_TEXT_PS = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$w = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$hwnd)
$c = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Text)
foreach ($e in $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $c)) {
    if ($e.Current.Name) { $e.Current.Name }
}
"""


def uia_texts(hwnd):
    """Los textos de la ventana según UI Automation -> [str]; [] si falla."""
    return run_ps(f"$hwnd = {int(hwnd)}\n" + UIA_TEXT_PS, "UIA de participantes", timeout=30)


def title_of(hwnd):
    u = ctypes.windll.user32
    b = ctypes.create_unicode_buffer(512)
    u.GetWindowTextW(hwnd, b, 512)
    return b.value


# Palabras de la interfaz de Zoom/Meet/Teams que el OCR lee junto a los nombres
UI_WORDS = set("""mute unmute share screen participants chat reactions record recording more leave
end view gallery speaker video audio security apps whiteboards notes zoom workplace meeting host
co-host guest me you raise hand join breakout rooms captions settings present presenting stop
silenciar activar compartir pantalla participantes reacciones grabar grabando más salir finalizar
vista galería orador seguridad aplicaciones notas reunión anfitrión invitado yo tú levantar mano
unirse salas subtítulos configuración presentar presentando detener cámara micrófono""".split())


def names_in(lines):
    """Líneas de OCR de una reunión -> las que parecen nombres de persona: 2 a 4 palabras con
    mayúscula inicial y el resto en minúscula («YouTube» o «INSTRUCCIONES», de una pantalla
    compartida, no), solo letras, sin palabras de la interfaz. «Eric's screen» y «(Host)» se limpian.
    # ponytail: heurística. Un nombre de una sola palabra («Jesús») o en minúsculas no entra;
    # un título de pestaña con pinta de nombre sí. Por eso el acta los recibe como pista."""
    out = []
    for x in lines:
        x = re.sub(r"[’']s\s+scre.*$|\(.*?\)", "", x).strip(" -·|")
        ws = x.split()
        if (2 <= len(ws) <= 4 and all(w[0].isupper() and w[1:].replace("-", "").islower()
                                      and w.replace("-", "").isalpha() for w in ws)
                and not {w.lower() for w in ws} & UI_WORDS):
            out.append(" ".join(ws))
    return out


# 5.3: el borde con que la app de reunión marca al que habla. Zoom medido el 21/10: verde puro,
# en 28 de 61 capturas reales, todas con el nombre bien.
# ponytail: por color. Teams y Meet sin medir: una captura con alguien hablando alcanza para
# agregar el suyo. Si una app cambia de tema, agregar el color nuevo.
SPEAKING_RGB = [(0, 255, 145),            # Zoom hasta noviembre
                (68, 208, 88),            # Zoom Workplace, 18/12: el verde cambió y no se
                                          # detectó ningún borde en una reunión de 1 h
                (89, 204, 240)]           # Meet, medido el 17/12 en 20261110_120309 (3 de 5)
SPEAKING_TOL = 60                         # suma de las diferencias por canal
TILE_MIN = (60, 40)                       # un mosaico más chico que esto no es un mosaico


def _longest_run(row):
    """(inicio, largo) de la racha de True más larga de una fila."""
    d = np.diff(np.concatenate(([0], row.astype(np.int8), [0])))
    s, e = np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]
    if not len(s):
        return 0, 0
    i = (e - s).argmax()
    return int(s[i]), int(e[i] - s[i])


def speaking_rect(a):
    """El mosaico con el borde de «hablando» en la imagen `a` (array RGB) -> (x, y, w, h) o None.
    Busca dos líneas horizontales largas del color, una arriba de la otra y del mismo ancho, con
    los costados también del color: así el escudo verde de seguridad de Zoom no cuenta."""
    for color in SPEAKING_RGB:
        m = np.abs(a.astype(np.int16) - color).sum(2) < SPEAKING_TOL
        rows = [(int(y), *_longest_run(m[y])) for y in np.nonzero(m.sum(1) >= TILE_MIN[0])[0]]
        rows = [r for r in rows if r[2] >= TILE_MIN[0]]
        for i, (y0, x0, n0) in enumerate(rows):
            for y1, x1, n1 in reversed(rows[i + 1:]):
                if (y1 - y0 >= TILE_MIN[1] and abs(x1 - x0) <= 4 and abs(n1 - n0) <= 8
                        # costados con margen hacia afuera: Zoom redondea las esquinas, la
                        # línea de arriba arranca ~7 px adentro del costado (17/12: por eso no
                        # se encontraba ninguno de los 21 bordes de las capturas reales)
                        and m[y0:y1, max(0, x0 - 10):x0 + 5].any(1).mean() > .8
                        and m[y0:y1, x0 + n0 - 5:x0 + n0 + 10].any(1).mean() > .8
                        and m[y0 + 6:y1 - 6, x0 + 6:x0 + n0 - 6].mean() < .5):   # borde, no bloque
                    return x0, y0, n0, y1 - y0 + 1
    return None


def tile_name(im, rect):
    """El nombre escrito en el mosaico: OCR del tercio de abajo, ampliado al doble (entero, el
    OCR de la pantalla completa se saltaba nombres). -> '' si no se pudo leer."""
    x, y, w, h = rect
    crop = im.crop((x, y + h * 2 // 3, x + w, y + h))
    p = os.path.join(NOTAS, f"_tile_{os.getpid()}.png")
    try:
        crop.resize((crop.width * 2, crop.height * 2)).save(p)
        lines = ocr_png(p)
    finally:
        try:
            os.remove(p)
        except OSError:
            pass
    return clean_tile_name(lines)


# P4 (17/12): en la vista de orador de Zoom (42 de 61 capturas reales sin borde) el que habla
# ocupa el mosaico grande y su nombre va en una etiqueta abajo a la izquierda. En las cuatro
# variantes medidas (con o sin barra, con chat, pantalla completa) cae en esta franja.
ORADOR = (0, .80, .55, 1.0)               # fracciones de la ventana: x0, y0, x1, y1


def orador_crop(im):
    w, h = im.size
    x0, y0, x1, y1 = ORADOR
    return im.crop((int(w * x0), int(h * y0), int(w * x1), int(h * y1)))


ORADOR_CADA = 10                          # s mínimos entre dos OCR de la etiqueta


def orador_name(im, vistos=None):
    """El nombre de la etiqueta del mosaico grande (vista de orador) -> '' si no se lee.
    names_in deja afuera los botones de la barra («Audio», «Video»: una sola palabra).
    vistos: Counter de los nombres que el OCR de participantes leyó en la ventana. Solo vale un
    nombre visto ahí al menos 2 veces: con pantalla compartida la franja cae sobre la
    diapositiva, y el 18/12 «Demo Pinsa» (texto de una lámina) quedó como hablante."""
    crop = orador_crop(im)
    p = os.path.join(NOTAS, f"_orador_{os.getpid()}.png")
    try:
        crop.resize((crop.width * 2, crop.height * 2)).save(p)
        for n in names_in(ocr_png(p)):
            if vistos is None:
                return n
            ok = [v for v, c in list(vistos.items()) if c >= 2]   # list: otro hilo lo llena
            hit = difflib.get_close_matches(n, ok, 1, .85)  # el OCR erra una letra
            if hit:
                return hit[0]
        return ""
    finally:
        try:
            os.remove(p)
        except OSError:
            pass


def clean_tile_name(lines):
    """Líneas de OCR de la etiqueta de un mosaico -> el nombre. El icono de micrófono cortado
    se lee como «%»; «Felipe's screen» es la pantalla compartida, no el mosaico."""
    out = []
    for x in lines:
        x = re.sub(r"^\W+|[’']s\s+scre.*$|\(.*?\)", "", x).strip()
        if 2 <= len(x) <= 40 and sum(c.isalpha() for c in x) >= 2:
            out.append(x)
    return max(out, key=lambda x: sum(c.isalpha() for c in x), default="")


def name_speakers(segs, speakers, me, participants=None):
    """5.4: cada segmento de «Los demás» toma el nombre que más se solapa con él en la línea de
    tiempo `speakers` [(offset, nombre)], si cubre al menos el 30% del segmento. Quien graba no:
    su voz no sale por la PC, y si su mosaico se marcó es un retraso del borde.
    17/12: si en pantalla hay UNA persona además de quien graba, «Los demás» es ella. Zoom en
    vista de orador no pinta el borde (20261217_134025, Eric y Angel) y la reunión entera
    quedaba como «Los demás». -> segmentos"""
    yo = _fold(me).split()[:1]
    otros = [n for n in participants or [] if n and _fold(n).split()[:1] != yo]
    # ponytail: participants es lo que el OCR vio en pantalla; si se le escapa un tercero con la
    # cámara apagada, su voz queda con el nombre del otro. Contrastar con el «Participants N».
    solo = otros[0] if len(otros) == 1 else ""
    pts = sorted((float(t), n) for t, n in speakers or [])
    if not pts and not solo:
        return segs
    spans = [(t, pts[i + 1][0] if i + 1 < len(pts) else float("inf"), n)
             for i, (t, n) in enumerate(pts) if n]
    # ponytail: por nombre de pila. Otro «Eric» en la reunión queda como «Los demás»; comparar
    # el nombre completo cuando el OCR del mosaico lo traiga entero y estable.
    out = []
    for t, lbl, x, *e in segs:
        if lbl == THEM_LABEL:
            fin = max(e[0] if e else t, t + 0.1)
            tot = {}
            for a, b, n in spans:
                o = min(fin, b) - max(t, a)
                if o > 0:
                    tot[n] = tot.get(n, 0) + o
            n = max(tot, key=tot.get, default="")
            if n and tot[n] >= 0.3 * (fin - t) and _fold(n).split()[:1] != yo:
                lbl = n
            elif solo:
                lbl = solo
        out.append((t, lbl, x, *e))
    return out


def ocr_events(sid):
    """F4.2: el texto de cada captura de la sesión, en su evento ("ocr"). Corre al terminar de
    transcribir, en el mismo hilo de fondo: ni traba el widget ni compite con la captura. Solo
    con «Leer la pantalla de la reunión». -> cuántas leyó."""
    s = load_session(sid)
    texts = {e["id"]: " ".join(ocr_png(lib_path(e["file"])))
             for e in s.get("events") or []
             if e.get("type") == "capture" and e.get("file") and "ocr" not in e
             and os.path.exists(lib_path(e["file"]))}
    if texts:
        def fn(s):
            for e in s.get("events") or []:
                if e["id"] in texts:
                    e["ocr"] = texts[e["id"]][:4000]
        _patch(sid, fn)
    return len(texts)


CHECK_BLOCKS = 16         # cada cuántos bloques (~128 ms c/u, ~2 s) se mira si cambió el default


# soundcard, mientras espera audio, duerme un cuarto del período mínimo del dispositivo (~0,75 ms)
# y en cada vuelta pide ese período por COM: unas mil vueltas por segundo y por canal, el 15 % de
# un núcleo solo por tener los dos canales abiertos (medido el 17/12 con py-spy y tools/medir.py).
# Con 20 ms como mínimo: 2-6 %, sin muestras perdidas ni discontinuidades (el búfer es de 128 ms).
# Se le cambia el `time` a su módulo, no el de todos.
_SC_TIME = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
_SC_TIME.sleep = lambda s: time.sleep(max(s, 0.02))


@contextmanager
def com_mta():
    """soundcard inicializa COM solo en el hilo que lo importa: otro hilo que lo use tiene que
    hacerlo él, o falla con 0x800401f0 apenas muere el hilo del import (la 2.ª grabación).
    El import va antes: si encuentra COM ya inicializado (S_FALSE) lo toma como error."""
    import soundcard.mediafoundation as mf
    mf.time = _SC_TIME
    ole = ctypes.windll.ole32
    hr = ole.CoInitializeEx(None, 0)          # COINIT_MULTITHREADED
    try:
        yield
    finally:
        if hr >= 0:
            ole.CoUninitialize()


def default_device(is_mic):
    """El micrófono por defecto, o el loopback del parlante por defecto. Por id y no por nombre:
    dos dispositivos pueden llamarse igual."""
    import soundcard as sc
    if is_mic:
        return sc.default_microphone()
    return sc.get_microphone(id=sc.default_speaker().id, include_loopback=True)


def default_id(is_mic):
    import soundcard as sc
    return (sc.default_microphone() if is_mic else sc.default_speaker()).id


class Recorder:
    """Escribe micro y loopback a WAV en disco en vivo (a prueba de crash)."""
    def __init__(self, mic_path, loop_path):
        self.stop_evt = threading.Event()
        self.pause_evt = threading.Event()    # pausado: se sigue leyendo, no se escribe
        self.mute_evt = threading.Event()     # micro cortado: se escriben ceros en ese canal
        self.mic_off = False                  # se cortó el micro en algún momento (para el aviso)
        self.mic_path, self.loop_path = mic_path, loop_path
        self.errors = []
        self.devices = []                     # (t, is_mic, nombre) cada vez que se abre uno
        self.lost = {}                        # is_mic -> desde cuándo no hay dispositivo
        # bloques con voz y bloques escritos, por canal: el pico de toda la sesión no sirve
        # de guarda, un solo chasquido lo deja alto para siempre (ver rms)
        self.mic_voice = self.mic_blocks = self.loop_voice = self.loop_blocks = 0
        self.last_sound = time.time()     # el más reciente de los dos canales
        # rms del último bloque de cada canal: el widget lo dibuja en vivo. "¿Está entrando el
        # audio?" se contestaba al terminar la reunión, con una hora grabada del canal equivocado
        self.mic_level = self.loop_level = 0.0

    def _count(self, is_mic, b):
        lv = rms(b)
        voz = lv > VOICE
        if voz:
            self.last_sound = time.time()   # dos hilos, un float: gana el reciente
        if is_mic:
            self.mic_blocks += 1
            self.mic_voice += voz
            self.mic_level = lv
        else:
            self.loop_blocks += 1
            self.loop_voice += voz
            self.loop_level = lv

    def _cap(self, is_mic, path):
        """Graba el dispositivo POR DEFECTO de Windows, no el que lo era al empezar: al conectar
        unos audífonos, Windows (y Zoom) se pasan a ellos y el viejo queda en ceros sin dar error
        (soundcard devuelve silencio si no llegan frames: sesión 20261002_170608, 22 min
        perdidos). Cada CHECK_BLOCKS se compara el default y si cambió se reabre. Si el
        dispositivo desaparece (USB/Bluetooth fuera) también se reabre, rellenando con ceros el
        hueco: el WAV tiene que durar lo mismo que el reloj, o los minutos de las capturas y de
        la transcripción dejan de coincidir."""
        with com_mta():
            self._cap_com(is_mic, path)

    def _cap_com(self, is_mic, path):
        w, lost = path and _open_wav(path), None     # sin path: solo mide (el «¿grabo?»)

        def gap():                            # tiempo sin dispositivo -> silencio
            if w and not self.pause_evt.is_set():
                w.writeframes(bytes(2 * int((time.time() - lost) * SR)))
        try:
            while not self.stop_evt.is_set():
                try:
                    dev = default_device(is_mic)
                    name = dev.name
                    with dev.recorder(samplerate=SR, channels=1, blocksize=BLOCK) as r:
                        if lost:
                            gap()
                            lost = None
                            self.lost.pop(is_mic, None)
                        self.devices.append((time.time(), is_mic, name))
                        log.info("grabando %s: %s", "micro" if is_mic else "PC", name)
                        n = 0
                        while not self.stop_evt.is_set():
                            b = r.record(numframes=BLOCK)   # hay que drenar siempre: si no, se atrasa
                            if self.pause_evt.is_set():
                                pass
                            elif is_mic and self.mute_evt.is_set():
                                if w:                 # ceros: el micro no se desalinea
                                    w.writeframes(bytes(2 * len(b)))
                            elif len(b):
                                self._count(is_mic, b)
                                if w:
                                    w.writeframes(_to_i16(b))
                            n += 1
                            if n % CHECK_BLOCKS == 0 and default_id(is_mic) != dev.id:
                                break                 # cambió el default: reabrir
                except Exception as e:
                    if not lost:
                        lost = self.lost[is_mic] = time.time()
                        self.errors.append(str(e))   # el str: el traceback retiene el frame
                        log.exception("captura de audio (%s, %s); reintento cada 1 s",
                                      "micro" if is_mic else "PC",
                                      os.path.basename(path) if path else "monitor del ¿grabo?")
                    self.stop_evt.wait(1)             # sin dispositivo: probar cada segundo
            if lost:
                gap()
        finally:
            if w:
                w.close()                 # finaliza cabecera WAV aunque el loop falle

    def start(self):
        self.t1 = threading.Thread(target=self._cap, args=(True, self.mic_path), daemon=True)
        self.t2 = threading.Thread(target=self._cap, args=(False, self.loop_path), daemon=True)
        self.t1.start(); self.t2.start()

    def finish(self):
        self.stop_evt.set()
        self.t1.join(); self.t2.join()

    def switches(self):
        """'PC: Altavoces → Audífonos X' por cada canal que cambió de dispositivo, o ''."""
        out = []
        for is_mic, k in ((True, "micro"), (False, "PC")):
            names = [n for _, m, n in self.devices if m == is_mic]
            names = [n for i, n in enumerate(names) if not i or n != names[i - 1]]
            if len(names) > 1:
                out.append(f"{k}: " + " → ".join(names))
        return "; ".join(out)


ASK_WINDOW = 30           # s de audio que mira el «¿grabo?»
ASK_AGAIN = 600           # s antes de volver a preguntar si se sigue hablando sin grabar
ASK_MSG = "¿Grabo? clic en ● o Ctrl+Shift+R"


def meeting_hint(mic_s, loop_s):
    """¿Parece una reunión sin grabar? Segundos de voz de cada canal en los últimos ASK_WINDOW.
    Hablas tú (presencial, o una llamada donde hablas) o hablan los dos lados. Voz solo en la
    PC (un video, música) no.
    # ponytail: umbral por volumen. Cantar con música, o un video con el micro abierto y
    # parlantes, también avisa; si molesta, subir los segundos o pedir alternancia."""
    return mic_s >= 20 or (min(mic_s, loop_s) >= 3 and mic_s + loop_s >= 15)


def idle_state(idle):
    """Segundos sin voz -> '' normal · 'warn' preguntar si seguimos · 'stop' detener.
    # ponytail: umbral VOICE fijo; con un micro ruidoso el aviso no dispara, subirlo."""
    return ("stop" if idle > IDLE_WARN + IDLE_STOP else
            "warn" if idle > IDLE_WARN else "")


# ---------- API key: cifrada con DPAPI ----------
class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(fn, data):
    """CryptProtectData / CryptUnprotectData: cifrado ligado a la cuenta de Windows.
    Solo ctypes: cero dependencias nuevas y cero hiddenimports que arreglar en PyInstaller."""
    c32 = ctypes.WinDLL("crypt32", use_last_error=True)
    buf = ctypes.create_string_buffer(data, len(data))
    src = _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _BLOB()
    if not getattr(c32, fn)(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        k = _k32(); k.LocalFree.argtypes = [ctypes.c_void_p]
        k.LocalFree(out.pbData)


def _protect(text):
    return base64.b64encode(_dpapi("CryptProtectData", text.encode())).decode()


def _unprotect(b64):
    return _dpapi("CryptUnprotectData", base64.b64decode(b64)).decode()


# ---------- settings / persistencia ----------
# Las dos keys se guardan cifradas con DPAPI en el campo <nombre>_enc, y se pueden dar también
# por .env. "key" es la de Groq (transcripción y, por defecto, resumen); "gemini_key" es
# opcional y solo cambia con qué se resume.
KEYS = {"key": "GROQ_API_KEY", "gemini_key": "GEMINI_API_KEY"}


def load_settings():
    # keep_audio arranca en True: el audio es la única forma de auditar si la separación de
    # hablantes acertó, y se borra por sesión desde la pestaña Info de la ventana.
    # theme "dark" desde el 17/12: el aspecto de DevFlow es oscuro; "auto" sigue en ⚙
    d = {"keep_audio": True, "label_speakers": True, "theme": "dark", "edge": "top",
         "ask_record": True, "screen_read": False, "debug": False, "key": "",
         "gemini_key": "", "chat_model": "", "name": ""}
    raw = {}
    if os.path.exists(SETTINGS_PATH):
        try:
            raw = load_json(SETTINGS_PATH)
            d.update(raw)
        except Exception:
            log.warning("settings.json ilegible, usando defaults", exc_info=True)
    for k in KEYS:
        enc = d.pop(k + "_enc", "")
        if enc and not d.get(k):
            try:
                d[k] = _unprotect(enc)
            except Exception:   # blob de otra cuenta o máquina: hay que pegar la key otra vez
                log.warning("no se pudo descifrar %s", k, exc_info=True)
    # legado en claro: reescribirlo cifrado y quitar el plano. Salvo que esté en claro PORQUE
    # DPAPI falló (_plain): reintentar reescribiría el archivo en cada lectura, y el widget lo
    # relee cada vez que cambia el mtime.
    if any(raw.get(k) for k in KEYS) and not raw.get("_plain"):
        try:
            save_settings(d)
        except Exception:   # carpeta de solo lectura: leer settings nunca debe romper la app
            log.warning("no se pudo migrar la key a cifrado", exc_info=True)
    for k, env in KEYS.items():
        if not d.get(k):
            d[k] = _env_key(env)
    return d


def _env_key(name):
    """Alternativa a pegarla en la ventana: una línea NOMBRE=... en .env, o la variable de
    entorno del mismo nombre."""
    p = os.path.join(BASE, ".env")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get(name, "")


def save_settings(d):
    out = {k: v for k, v in d.items()
           if k not in KEYS and not k.endswith("_enc") and k != "_plain"}
    for k in KEYS:
        if not d.get(k):
            continue
        try:
            out[k + "_enc"] = _protect(d[k])
        except Exception:
            log.exception("DPAPI no disponible: %s se guarda en claro", k)
            out[k], out["_plain"] = d[k], True
    tmp = SETTINGS_PATH + ".tmp"      # atómico como store_session: el widget lo relee cada
    with open(tmp, "w", encoding="utf-8") as f:      # 500 ms y no puede ver un JSON a medias
        json.dump(out, f)
    _replace(tmp, SETTINGS_PATH)


def _aguanta(op, *args, tries=10):
    """os.replace / os.remove que aguantan a un lector. En Windows, si el otro proceso tiene el
    archivo abierto (la ventana relee los JSON en cada poll, OneDrive los bloquea al subirlos)
    dan PermissionError [WinError 5]: Python abre sin FILE_SHARE_DELETE. Esas lecturas duran
    milisegundos, así que esperar un poco alcanza."""
    for i in range(tries):
        try:
            return op(*args)
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.02)


def _replace(tmp, dst):
    return _aguanta(os.replace, tmp, dst)


def spath(sid):
    return os.path.join(NOTAS, f"{sid}.json")


def load_json(path):
    return json.load(open(path, encoding="utf-8"))


def load_session(sid):
    return load_json(spath(sid))


def session_start(sid):
    """El id de una sesión ES el instante en que se apretó grabar. Si algún día deja de serlo,
    guardar la reunión no puede romperse por eso: se cae a ahora y la hora sale aproximada."""
    try:
        return datetime.datetime.strptime(sid, "%Y%m%d_%H%M%S")
    except (ValueError, TypeError):
        return datetime.datetime.now()


def store_session(s):
    os.makedirs(NOTAS, exist_ok=True)
    tmp = spath(s["id"]) + ".tmp"       # escritura atómica: el otro proceso nunca ve un JSON a medias
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False)
    _replace(tmp, spath(s["id"]))


PATCH_MUTEX = "Local\\TakeMyNotes.patch"


@contextmanager
def _patch_lock():
    """Mutex NOMBRADO y no un threading.Lock: el widget y la ventana son dos procesos que
    escriben el mismo JSON, y un lock de hilos solo vale dentro de uno. Sirve también entre
    hilos del mismo proceso (el dueño de un mutex de Windows es el hilo). Si alguien lo retiene
    más de 5 s se sigue sin él: mejor una carrera improbable que la app colgada."""
    k = _k32()
    h = k.CreateMutexW(None, False, PATCH_MUTEX)
    got = h and k.WaitForSingleObject(h, 5000) in (0, 0x80)    # WAIT_OBJECT_0 / ABANDONED
    if h and not got:
        log.warning("mutex de sesiones ocupado, sigo sin él")
    try:
        yield
    finally:
        if got:
            k.ReleaseMutex(h)
        if h:
            k.CloseHandle(h)


def _patch(sid, fn=None, **kw):
    """Cambia campos sueltos sobre lo que hay EN DISCO, no sobre una copia vieja en memoria:
    transcribir tarda minutos y en ese rato la ventana puede guardar notas o el nombre. Un
    valor None borra el campo. `fn(s)` modifica a partir de lo leído (alternar favorito, sumar
    al chat) dentro del mismo lock; si devuelve False, no se escribe nada y _patch devuelve None
    (comprobar y reclamar de una vez, ver claim). Si la sesión ya no está, no la resucita."""
    with _patch_lock():
        if not os.path.exists(spath(sid)):
            return None
        s = load_session(sid)
        if fn and fn(s) is False:
            return None
        s.update(kw)
        for k, v in kw.items():
            if v is None:
                s.pop(k, None)
        store_session(s)
        return s


def claim(sid, manual=False):
    """Pasa una sesión a 'pending' con este proceso de dueño, solo si nadie la está
    transcribiendo ya. Comprobar y reclamar van dentro del mismo lock: con la comprobación
    afuera, el reintento automático del widget y un Reintentar de la ventana en el mismo segundo
    arrancaban los dos, subían el audio dos veces y el último en terminar pisaba al otro.
    El automático además solo toma lo que sigue en error y con intentos disponibles; el manual
    devuelve todos los intentos. -> la sesión reclamada, o None."""
    def fn(s):
        if s.get("status") == "pending" and not _stale(s):
            return False                          # la está transcribiendo otro proceso vivo
        if not manual and (_view(s).get("status") != "error"
                           or (s.get("retries") or 0) >= AUTO_RETRIES):
            return False                          # ya no hace falta (o se agotaron los intentos)
        s.pop("error", None)
        s.update(status="pending", pid=os.getpid())
        if manual:
            s["retries"] = 0
    return _patch(sid, fn)


def remove_session(sid):
    """Borra el JSON bajo el mismo mutex que _patch. Afuera, un _patch que ya había comprobado
    que existía la escribía de vuelta después del borrado y la sesión resucitaba.
    -> True si ya no está."""
    with _patch_lock():
        try:
            _aguanta(os.remove, spath(sid))
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("no se pudo borrar %s", sid, exc_info=True)
    return not os.path.exists(spath(sid))


def set_stage(sid, text):
    """Progreso visible para la ventana. Mismo canal que todo: el JSON de la sesión."""
    return _patch(sid, stage=text or None)


def _stale(s):
    """Trabajo en curso cuyo proceso ya murió: se fue con la app y nadie lo va a terminar."""
    pid = s.get("pid")
    busy = s.get("status") == "pending" or bool(s.get("stage"))
    return busy and bool(pid) and not _pid_alive(pid)


def _view(s):
    """Vista de lectura de una sesión: una 'pending' huérfana se presenta como error
    reintentable, y un resumen huérfano deja de decir "Resumiendo…" para siempre.
    Un solo sitio, para que la lista y el detalle nunca se contradigan."""
    if _stale(s):
        if s.get("status") == "pending":
            return dict(s, stage="", status="error",
                        error="Transcripción interrumpida (se cerró la app).")
        return dict(s, stage="")
    return s


def iter_sessions():
    if os.path.isdir(NOTAS):
        for f in os.listdir(NOTAS):
            if f.endswith(".json"):
                try:
                    s = load_json(os.path.join(NOTAS, f))
                except Exception:
                    log.warning("sesión ilegible: %s", f, exc_info=True)
                    continue
                if s.get("id"):       # un .json cualquiera en notas/ no puede tumbar la lista
                    yield s


# ---------- índice de búsqueda (SQLite FTS5: viene en la stdlib) ----------
def _db():
    os.makedirs(NOTAS, exist_ok=True)
    c = sqlite3.connect(os.path.join(NOTAS, ".search.db"))   # derivado de NOTAS, no un global aparte
    # remove_diacritics: "reunion" encuentra "reunión"
    c.execute("create virtual table if not exists notes using fts5("
              "sid unindexed, name, body, tokenize='unicode61 remove_diacritics 2')")
    c.execute("create table if not exists stamp(sid text primary key, mtime real)")
    return c


def _drop(c, sid):
    c.execute("delete from notes where sid=?", (sid,))
    c.execute("delete from stamp where sid=?", (sid,))


def drop_from_index(sid):
    c = _db()
    try:
        _drop(c, sid); c.commit()
    finally:
        c.close()


def sync_index():
    """Reindexa solo las sesiones cuyo JSON cambió (compara mtime). # ponytail: escaneo
    completo del directorio en cada búsqueda; con >5k sesiones, indexar en store_session()."""
    c = _db()
    try:
        have = dict(c.execute("select sid, mtime from stamp"))
        disk = {f[:-5]: os.path.getmtime(os.path.join(NOTAS, f))
                for f in os.listdir(NOTAS) if f.endswith(".json")}
        for sid in have.keys() - disk.keys():       # sesión borrada fuera de la app
            _drop(c, sid)
        for sid, mt in disk.items():
            if have.get(sid) == mt:
                continue
            try:
                s = load_session(sid)
            except Exception:
                continue                            # JSON a medio escribir: al próximo sync
            if not s.get("id"):
                continue                            # un .json que no es sesión: no se indexa
            _drop(c, sid)
            body = "\n".join(x for x in (s.get("transcript"), s.get("notes"),
                                         s.get("summary"), s.get("minuta"),
                                         s.get("project"), " ".join(s.get("tags") or []),
                                         *(e.get("ocr") for e in s.get("events") or [])) if x)
            c.execute("insert into notes(sid, name, body) values(?,?,?)",
                      (sid, s.get("name") or "", body))
            c.execute("insert into stamp values(?,?)", (sid, mt))
        c.commit()
    finally:
        c.close()


def fts_query(q):
    """Palabras -> consulta FTS5 segura: todas deben aparecer, con prefijo.
    Citar cada token evita que ':', '"' o '*' del usuario rompan la sintaxis."""
    return " ".join('"%s"*' % t for t in re.findall(r"\w+", q or "", re.UNICODE))


_SYNONYMS = {}      # consulta -> términos. En memoria: el proceso vive mientras se busca, y
                    # así notas/ sigue teniendo solo sesiones (ver iter_sessions)


def expand_query(client, q):
    """Términos relacionados con la consulta, pedidos al modelo de chat: Groq no expone
    embeddings, así que el "semántico" lo pone el LLM y FTS5 sigue haciendo la búsqueda."""
    key = " ".join((q or "").lower().split())
    if key not in _SYNONYMS:
        txt = chat(client,
                   "Devuelve SOLO de 4 a 8 sinónimos o términos muy relacionados en español, "
                   "separados por comas. Sin explicar, sin numerar, sin comillas.", key)
        _SYNONYMS[key] = [t for t in (x.strip(" .-•\"'") for x in re.split(r"[,\n]", txt))
                          if 2 < len(t) < 40][:8]
    return _SYNONYMS[key]


def _match(fq):
    """[(sid, fragmento)] por relevancia para una consulta FTS5 ya armada."""
    if not fq:
        return []
    sync_index()
    c = _db()
    try:
        return c.execute("select sid, snippet(notes, 2, '', '', '…', 14) from notes "
                         "where notes match ? order by rank limit 200", (fq,)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        c.close()


def related_index(terms, exclude=()):
    """FTS5 con OR entre los términos sugeridos (cada uno sigue siendo AND por dentro),
    quitando lo que ya salió en la búsqueda literal."""
    fq = " OR ".join(f"({x})" for x in map(fts_query, terms) if x)
    return [r for r in _match(fq) if r[0] not in exclude]


def _fold(t):
    import unicodedata
    return unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()


def hit_at(s, q):
    """Segundo del primer segmento (o turno, en las sesiones viejas) que tiene TODAS las palabras
    de la consulta; si ninguno, el primero con la primera. Sin acentos ni mayúsculas, como FTS5.
    Solo se recorren las sesiones que ya devolvió el índice. -> segundos, o None."""
    words = re.findall(r"\w+", _fold(q))
    rows = [(g["start"], _fold(g["text"])) for g in s.get("segments") or []] or \
           [(x.get("t"), _fold(x.get("text"))) for x in s.get("turns") or [] if x.get("t") is not None]
    rows = sorted(rows + [(e["offset"], _fold(e["ocr"])) for e in s.get("events") or []
                          if e.get("ocr") and e.get("offset") is not None])   # lo que se vio
    for need in (words, words[:1]):
        for t, txt in rows:
            if need and all(w in txt for w in need):
                return t
    return None


def search_index(q):
    """Busca en título, transcripción, notas y resumen."""
    return _match(fts_query(q))


# ---------- Groq ----------
def _segments(r):
    segs = getattr(r, "segments", None)
    if segs is None and isinstance(r, dict):
        segs = r.get("segments")
    out = []
    for s in segs or []:
        g = s.get if isinstance(s, dict) else (lambda k, d, s=s: getattr(s, k, d))
        out.append((float(g("start", 0)), float(g("end", 0)), (g("text", "") or "").strip()))
    return out


def has_voice(raw, t0, t1):
    """¿El tramo [t0, t1) del canal tiene voz? Whisper ALUCINA sobre el
    silencio: en cada ventana de 30 s muda devuelve una muletilla ("Gracias.", "¡Suscríbete al
    canal!") y lo hace con no_speech_prob 0 y avg_logprob normal, así que el modelo no lo delata
    y la única señal fiable es el audio. Se mira el canal CRUDO y no el de cleanup(): ese
    normaliza el pico del canal entero, o sea que le sube el volumen al ruido justo donde no hay
    voz. Sin `raw` (sesión vieja, o quien llame sin pasarlo) no se filtra nada.
    Medido sobre las 14 sesiones grabadas: con el pico dejaba pasar el 98% de las ventanas de la
    sesión muda (por eso llegó a resumirse un acta vacía); con rms deja pasar el 27%, y a las
    buenas les quita entre 0% y 4% de ventanas, que son las que de verdad son silencio.
    # ponytail: umbral absoluto. Con un micro muy flojo (todo por debajo de SILENCE) se llevaría
    # frases reales; ahí hay que subir la ganancia de entrada o SILENCE."""
    if raw is None or not len(raw):
        return True
    a = int(max(0.0, t0) * SR)
    part = raw[a:max(int(t1 * SR), a + 1)]
    return not len(part) or rms(part) > SILENCE


def n_chunks(frames):
    """Trozos de CHUNK_SECS en que se va a partir un canal de `frames` muestras: el total
    para el progreso."""
    return max(1, -(-frames // (SR * CHUNK_SECS)))


def tramo_mudo(raw, win=30):
    """¿Ninguna ventana de `win` s pasa de SILENCE? Un canal que no es mudo en total puede tener
    trozos enteros de silencio (la presentación de 40 min donde solo habla el otro). Subirlo
    son 19 MB y cuota de audio por hora — que con dos canales se gasta el doble — para que
    Whisper alucine sobre el silencio y has_voice lo tire igual."""
    step = SR * win
    return all(rms(raw[i:i + step]) <= SILENCE for i in range(0, len(raw), step))


def transcribe_channel(client, chunks, label, done=None):
    """`chunks`: trozos CRUDOS de CHUNK_SECS (ver wav_chunks). Devuelve [(t, label, texto, fin)]
    con timestamps absolutos. Se sube la copia normalizada; con la cruda se tira lo que el
    modelo alucina en los tramos mudos (ver has_voice)."""
    segs, base = [], 0.0
    tmp = os.path.join(NOTAS, f"_seg_{os.getpid()}_{threading.get_ident()}.wav")
    try:
        for raw in chunks:
            if not tramo_mudo(raw):
                write_mono(tmp, cleanup(raw.copy()))
                with open(tmp, "rb") as f, timed(f"whisper {label or 'mezcla'} desde "
                                                  f"{base / 60:.0f} min"):
                    r = client.audio.transcriptions.create(
                        file=("c.wav", f.read()), model=WHISPER, language="es",
                        response_format="verbose_json")
                for t, end, txt in _segments(r):
                    if txt and has_voice(raw, t, end):
                        segs.append((base + t, label, txt, base + end))
            base += len(raw) / SR
            if done:
                done()
    finally:
        if os.path.exists(tmp):           # no dejar el temporal si Groq/red falla
            os.remove(tmp)
    return segs


def dialog_turns(segs):
    """[(t, etiqueta, texto)] -> [{t, who, text}] juntando los segmentos seguidos del mismo
    hablante, hasta TURN_CHARS. Conserva el segundo en que arranca cada turno, que es lo que le
    permite a la ventana saltar el audio a una línea de la transcripción y resaltar la que suena.
    El tope importa cuando NO hay alternancia de hablantes: ahí la etiqueta no corta nunca y sin
    él sale un turno único con toda la reunión adentro."""
    out = []
    for t, who, text, *_ in sorted((s for s in segs if s[2]), key=lambda x: x[0]):
        if out and out[-1]["who"] == who and len(out[-1]["text"]) + len(text) <= TURN_CHARS:
            out[-1]["text"] += " " + text
        else:
            out.append({"t": round(t, 1), "who": who, "text": text})
    return out


def seg_dicts(segs):
    """Los segmentos de Whisper tal cual, para la fuente original (sesiones/*.json). Los turnos
    los agrupan y pierden el inicio y el fin de cada frase; esto no. `speaker` no está en el
    formato de Dani pero es lo único que dice quién habló."""
    return [{"id": i, "start": round(t, 1), "end": round(e[0] if e else t, 1), "speaker": who,
             "text": x}
            for i, (t, who, x, *e) in enumerate(sorted((s for s in segs if s[2]),
                                                       key=lambda s: s[0]))]


ASR = {"language": "es", "provider": "groq", "model": WHISPER}


def format_dialog(segs):
    """La misma conversación en texto plano ("Etiqueta: lo que dijo"): es lo que se indexa en
    FTS5, lo que se le manda a Groq para resumir y lo que leen las sesiones viejas, que se
    guardaron antes de que existieran los turnos con tiempo."""
    return "\n\n".join(f"{x['who']}: {x['text']}" if x["who"] else x["text"]
                       for x in dialog_turns(segs)).strip()


def _bag(t):
    return set(re.findall(r"[^\W_]+", (t or "").lower()))


def drop_echo(segs, mic_label, jit=ECHO_JIT, sim=ECHO_SIM):
    """Si el micro capta los parlantes, la voz de los demás sale en LOS DOS canales y
    format_dialog las intercala como si fueran dos personas hablando por turnos. Se descarta
    la copia del micro (el loopback es un tap digital de la salida: ese no tiene eco).
    Devuelve (segmentos, eco, aporte) contando PALABRAS y no segmentos, que son de tamaños
    muy distintos: `eco` = cuánto del micro era copia del loopback, `aporte` = cuánto del
    texto que queda viene solo del micro. Con eco alto y aporte mínimo no hay dos hablantes
    que separar: es el mismo audio dos veces.
    # ponytail: bolsa de palabras contra solape de intervalos. Lo correcto sería cancelación de
    # eco real (el DSP de WASAPI) o un duck por energía entre canales; pide COM o calibrar
    # niveles. Los segmentos sin fin (sesión vieja, tests) valen como instante."""
    other = sorted((t, e[0] if e else t, _bag(x), x) for t, l, x, *e in segs if l != mic_label)
    times = [o[0] for o in other]
    out, mic_w, echo_w = [], 0, 0
    for seg in segs:
        t, label, text, *e = seg
        if label != mic_label:
            out.append(seg); continue
        w, n, end = _bag(text), len(text.split()), (e[0] if e else t)
        mic_w += n
        # Se comparan los dos INTERVALOS, no la distancia entre arranques: el eco suena a la
        # vez que el audio que lo produce, pero Whisper devuelve segmentos de hasta media
        # minuto y el timestamp es el del principio, así que el eco de la última frase de un
        # segmento largo cae 10-15 s después de su t. Con la ventana de ±6 s sobre el arranque
        # se escapaba ~1 de cada 4 turnos del micro, y esos restos quedan dichos por quien
        # graba: el resumen le pone en la boca lo que dijo el otro.
        lo = bisect_left(times, t - ECHO_SPAN)      # cota del barrido, el filtro real es el solape
        hi = bisect_right(times, end + jit)
        # >=4 palabras: basta el solape. Corto (1-3): solo se descarta si TODO el fragmento es
        # subconjunto de lo que el otro canal dijo cerca — un "sí" o un "ok" que nadie dijo se
        # queda, pero el eco corto ("entonces", "por allá") deja de duplicar frases enteras.
        par = next((o for o in other[lo:hi] if o[2] and o[1] + jit >= t and
                    ((len(w) >= 4 and len(w & o[2]) / min(len(w), len(o[2])) >= sim) or
                     (len(w) < 4 and w and w <= o[2]))), None)
        if par:
            # modo diagnóstico: qué se tiró y contra qué, para saber si era eco de verdad
            log.debug("eco: %.0fs %r <- %.0fs %r", t, text[:60], par[0], par[3][:60])
            echo_w += n; continue
        out.append(seg)
    total = sum(len(x[2].split()) for x in out)
    return out, (echo_w / mic_w if mic_w else 0.0), ((mic_w - echo_w) / total if total else 0.0)


def _agotado_el_dia(e):
    """El 429 por cuota DIARIA no se parece en nada al 429 por minuto aunque traiga el mismo
    número: no se rellena esperando un rato (Groq dice "try again in 47m", Gemini directamente
    no vuelve hasta medianoche). Esperar ahí son seis minutos tirados por proveedor antes de
    llegar al relevo, que es lo único que puede salvar el acta. Se mira el texto porque es lo
    único que distingue uno de otro: Groq escribe "tokens per day (TPD)" y Gemini nombra la
    cuota "GenerateRequestsPerDayPerProjectPerModel"."""
    t = str(e).lower()
    return "per day" in t or "perday" in t


def _retryable(e):
    """429 = pasaste los tokens por minuto: esperar sirve. 5xx = el proveedor está saturado o
    caído un rato ("model is currently overloaded", el 503 con el que Gemini contesta a cada
    rato): esperar también sirve, y sin esto el relevo se disparaba por un bache de un minuto.
    413 = este request solo ya no cabe: esperar no cambia nada, hay que mandar menos texto.
    Los cortes de red los reintentamos acá porque a los clientes de chat les sacamos los
    reintentos del SDK (ver chat_client)."""
    if e.__class__.__name__ in ("APIConnectionError", "APITimeoutError"):
        return True
    if getattr(e, "status_code", None) == 429 and _agotado_el_dia(e):
        return False
    return getattr(e, "status_code", None) in (429, 500, 502, 503, 504)


def humano(e):
    """El error de una API como lo lee una persona. Sin esto la ventana mostraba
    "Error code: 429 - {'error': {'message': 'Rate limit reached..." como error del acta."""
    code = getattr(e, "status_code", None)
    if e.__class__.__name__ in ("APIConnectionError", "APITimeoutError"):
        return "Sin conexión con el servicio de IA."
    if code == 401:
        return "API key inválida: revísala en ⚙."
    if code == 429 and _agotado_el_dia(e):
        return "Cuota del día agotada: cambia el modelo en ⚙ o espera a mañana."
    if code == 429:
        return "Demasiadas peticiones seguidas: prueba de nuevo en un minuto."
    if code == 413:
        return "La reunión no cabe en un request."
    if code == 404:
        return "Ese modelo no existe: cámbialo en ⚙."
    return str(e)[:200]


def switch_chat(client):
    """Groq retira modelos cada pocos meses sin avisar: llama-3.3-70b-versatile se fue con un 404
    y dejó todas las sesiones en error hasta tocar el código. Ante un 404 saltamos al primer
    relevo que la key SÍ vea (models.list() es la única verdad: qué modelos hay depende de la
    cuenta). El relevo dura lo que dure el proceso; el arreglo de verdad es editar CHAT."""
    global CHAT
    try:
        ids = {m.id for m in client.models.list().data}
    except Exception:
        return False
    for m in CHAT_ALT:
        if m in ids and m != CHAT:
            log.warning("El modelo %s ya no existe en Groq, uso %s", CHAT, m)
            CHAT = m
            return True
    return False


def chat_client(st=None):
    """El cliente con el que se RESUME, que no es el de Whisper. Si hay key de Gemini se prefiere
    esa por su ventana: la reunión entra entera en un request y el acta deja de armarse por
    tramos, que es de donde salen los descartes sin referente y los participantes mal atribuidos.
    No hay que elegir proveedor: con las dos keys puestas, la de Groq queda de `relevo` y entra
    sola si Gemini no puede. Los dos planes gratuitos tienen tope diario, y el día que uno se
    agota es justo el día que no querés quedarte sin acta.
    El modelo, el tamaño de tramo y el tope de salida viajan pegados al cliente: así los ocho
    sitios que llaman a chat() no tienen que enterarse de con quién están hablando."""
    st = st if st is not None else load_settings()
    # El modelo se puede fijar a mano en Configuración: los catálogos cambian sin avisar (Groq
    # retiró llama-3.3 de un día para otro) y así no hay que tocar código para seguirlos.
    # Aplica al preferido; el relevo entra siempre con su modelo por defecto, que es el que se
    # sabe que existe.
    # max_retries=0 en los dos: el SDK reintenta 4 veces solo, y con chat() reintentando otras
    # 4 encima, un resumen que falla se lleva 20 requests. La cuota gratis de Gemini son 20 por
    # día y por modelo: un solo 429 al mediodía dejaba el día entero sin resúmenes. Los
    # reintentos que sirven (con esperas de verdad) los hace chat().
    elegido = (st.get("chat_model") or "").strip()
    c = Groq(api_key=st.get("key", ""), max_retries=0)
    c.modelo, c.trozo, c.tope, c.relevo, c.tramo_out = CHAT, CHAT_CHARS, CHAT_OUT, None, TRAMO_OUT
    if st.get("gemini_key") and es_de_groq(elegido) and st.get("key"):
        # eligió un modelo de Groq (openai/gpt-oss-120b) teniendo las dos keys: Groq resume y
        # Gemini queda de relevo, con su modelo por defecto
        c.modelo, c.relevo = elegido, _gemini(st, GEMINI_CHAT)
        return c
    if st.get("gemini_key"):
        # Una cadena: el elegido (o Lite), los demás de GEMINI_ALT, y Groq al final. Cada
        # eslabón tiene su propia cuota diaria, así que un 429 o un 503 pasa al siguiente.
        # ponytail: con los cuatro saturados por timeout son hasta 4×2×240 s antes de Groq; si
        # pasa, timeout más corto para los grandes.
        primero = elegido or GEMINI_CHAT
        g = c if st.get("key") else None
        for m in reversed([primero] + [m for m in GEMINI_ALT if m != primero]):
            x = _gemini(st, m)
            x.relevo, g = g, x
        return g
    c.modelo = elegido or CHAT
    return c


def _gemini(st, modelo):
    """Cliente de Gemini sin relevo. El SDK de Groq NO sirve acá aunque el endpoint sea
    compatible: pega "/openai/v1/chat/completions" a la base_url y Gemini espera
    "/chat/completions". Importado dentro para que quien no use Gemini no necesite el paquete.
    timeout: sin él, un 503 de «demanda alta» tardó 5 minutos en llegar (08/10). 240 y no 180:
    un acta buena de Flash tardó 166 s (23/10) y varias se cortaron a los 180 (N1 del 10/11).
    Con los cuatro colgados: 90+90+240+240 s, sin reintentar ninguno, y Groq."""
    from openai import OpenAI
    # Lite resume una reunión de una hora en ~7 s: 90 le sobra y no deja la cadena colgada
    g = OpenAI(api_key=st["gemini_key"], base_url=GEMINI_URL, max_retries=0,
               timeout=90 if "lite" in modelo else 240)
    g.modelo, g.trozo, g.tope, g.tramo_out, g.relevo = modelo, GEMINI_CHARS, GEMINI_OUT, None, None
    return g


def es_de_groq(modelo):
    """¿El modelo elegido en ⚙ es de Groq? Los de Gemini se llaman gemini-…: cualquier otro
    nombre (openai/gpt-oss-120b, llama-…) decide que resume Groq aunque haya key de Gemini."""
    return bool(modelo) and not modelo.lower().startswith("gemini")


def chat(client, system, user, tries=4, out=None, effort=None):
    # getattr y no client.modelo: el cliente de Whisper y los de los tests no pasan por
    # chat_client() y tienen que seguir funcionando contra Groq.
    model = getattr(client, "modelo", CHAT)
    out = out or getattr(client, "tope", CHAT_OUT)
    if not es_de_groq(model):
        # Gemini: un reintento y al siguiente de la cadena. 20+40+60 s de esperas más el 503
        # hacían 10 minutos sin acta (SENTINEL, 08/10). También el último de la cadena, que en
        # rehacer_acta queda sin relevo: con 4 intentos de 240 s eran 43 min (auditoría 17/12).
        # Groq no: su 429 es el balde POR MINUTO entre tramos, se espera y pasa; cortar a los 2
        # mandaba el acta a Gemini (SPRINT, 09/10)
        tries = min(tries, 2)
    i = 0
    while i < tries:
        i += 1
        # reasoning_effort solo a gpt-oss: el "pensar" sale del mismo balde de tokens por minuto
        # y otro modelo podría rechazar un parámetro que no conoce
        extra = {"reasoning_effort": effort} if effort and "gpt-oss" in model else None
        try:
            with timed(f"chat {model} ({len(system) + len(user)} caracteres, intento {i})"):
                r = client.chat.completions.create(model=model, max_completion_tokens=out,
                    temperature=TEMP, extra_body=extra,
                    messages=[{"role": "system", "content": system},
                              {"role": "user", "content": user}])
            if not r.choices:     # Gemini, cuando bloquea por seguridad: lista vacía
                raise RuntimeError(f"{model} no devolvió texto")
            c = r.choices[0]
            # Sin tope explícito Groq pone 3072, y en un modelo de razonamiento el "pensar"
            # gasta de ese mismo presupuesto: el acta salía cortada a media palabra, distinto
            # en cada corrida. Si aun así se corta, se avisa en el texto: un resumen truncado
            # que no lo dice se lee como si la reunión hubiera terminado ahí.
            # content=None pasa (gpt-oss o Gemini que agotaron el tope pensando, o un bloqueo):
            # sin texto y sin corte es un fallo, y con_relevo se lo pasa al otro proveedor.
            t = (c.message.content or "").strip()
            if c.finish_reason == "length":
                log.warning("respuesta truncada (%s tokens)", out)
                t += "\n\n[…cortado: el modelo llegó a su límite de salida]"
            elif not t:
                raise RuntimeError(f"{model} no devolvió texto")
            return t
        except Exception as e:
            # el relevo de modelo es cosa de Groq: CHAT_ALT son modelos suyos y models.list()
            # contra Gemini devuelve otro catálogo. Con Gemini, un 404 se reporta tal cual.
            if getattr(e, "status_code", None) == 404 and model == CHAT and switch_chat(client):
                model = CHAT
                if hasattr(client, "modelo"):
                    client.modelo = model     # con_relevo anota quién escribió el acta
                i -= 1    # el reemplazo tiene sus intentos: antes, un 404 en el último salía sin texto
                continue          # con otro modelo, y sin gastar la espera del rate limit
            if i == tries or not _retryable(e):
                raise
            if e.__class__.__name__ == "APITimeoutError" and not es_de_groq(model):
                raise             # Gemini colgado: el que no contestó en 240 s no contesta al 2º
                                  # (N1 del 10/11); el siguiente de la cadena sí
            # el balde de tokens del tier gratis se rellena por minuto: los reintentos cortos
            # del SDK (~8 s) no alcanzan, hay que esperar de verdad
            wait = 20.0 * i
            try:
                wait = min(60.0, float(e.response.headers.get("retry-after")) + 1)
            except Exception:
                pass
            log.warning("%s: rate limit, espero %.0fs (intento %d/%d)", model, wait, i, tries)
            time.sleep(wait)


def split_text(t, limit=CHAT_CHARS):
    """Trozos de <= limit chars cortando por párrafo, que es por donde cambia el hablante.
    Un párrafo más largo que el límite (transcripción sin etiquetar, todo seguido) se corta duro."""
    blocks = []
    for b in (t or "").split("\n\n"):
        blocks += [b[i:i + limit] for i in range(0, len(b), limit)]
    out, cur = [], ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > limit:
            out.append(cur); cur = b
        else:
            cur = f"{cur}\n\n{b}" if cur else b
    return out + ([cur] if cur.strip() else [])


SUM_SYS = """Sos el acta de una reunión: en español, combinando las NOTAS del usuario con la
TRANSCRIPCIÓN. La va a leer alguien que no estuvo, en un minuto: lo importante arriba, frases
cortas, nada de relleno. Formato: párrafos y bullets de un solo nivel, con los títulos de sección
en una línea suelta y en mayúsculas. Negrita con **así** sí se ve. Nada de tablas, ni encabezados
de markdown, ni líneas de guiones: la ventana no las renderiza y salen como texto crudo.
La PRIMERA línea es "TÍTULO: " y un título de 3 a 6 palabras para la reunión, sin comillas ni
punto. Después, el acta. La ÚLTIMA línea es "TEMAS: " y de 3 a 6 temas concretos que se trataron,
separados por coma: sustantivos que alguien buscaría ("sensores LoRa", "reporte diario"), no frases.

PRECISIÓN ANTE TODO. Cada línea del acta tiene que poder señalarse en la transcripción. Ante la
duda, dejala afuera: un acta corta y cierta vale más que una completa con una cosa inventada.
No cambies el sentido: si alguien dice que algo está atrasado, que falta o que no funciona, no
lo escribas como listo; un "podríamos" no es un plan; una restricción del cliente no es tarea
propia; lo que se está vendiendo no es lo que ya existe. No escribas ningún nombre propio, marca
ni tecnología que no aparezca literal en el texto; si viene mal transcrito, copialo igual y
agregá [sic?]. No expandas siglas. Si una frase quedó incomprensible, tirala en vez de adivinar.
Nunca copies contraseñas, claves ni tokens aunque se digan en voz alta: escribí [contraseña].

SECCIONES, en este orden. Una sección sin contenido NO SE ESCRIBE: nada de "(ninguno)", "no se
asignaron acciones", "sin motivo dicho" ni "no se indica".
EN RESUMEN: de 2 a 4 frases, sin bullets: de qué fue la reunión y cómo quedó (lo decidido más
importante, lo que sigue y lo que está trabado).
DECIDIDO: solo lo que quedó zanjado (se elige, se aprueba, se descarta para siempre). Un elogio,
una opinión o una descripción de cómo funciona algo no es una decisión, y lo que alguien va a
hacer tampoco: eso va solo en ACCIONES. Que algo SE PUEDE hacer ("sí se puede", "sí lo podemos
incluir") no es una decisión: es la respuesta a un pedido, y va en PEDIDOS. Un ejemplo o una
anécdota ("tiene que acudir seguridad" cuando hubo un incidente) tampoco. Las reglas que fija
quien dirige ("tiene que ir comentado", "los IDs van de la 50 en adelante") son DECIDIDO, juntas
en un solo bullet por tema; no son Propuesto.
PEDIDOS: lo que alguien (sobre todo el cliente) pidió o preguntó si se puede, un bullet por
pedido con la respuesta que recibió: "Alerta cuando usen el bypass - sí se puede, por correo o
mensaje". Si la respuesta tuvo un pero ("hay que meter un sensor", "es una modificación más
grande"), va el pero. Lo que alguien ya tomó como tarea va además en ACCIONES.
CIFRAS: precios, cantidades, plazos y fechas que se dijeron, con su contexto, tal cual:
"Implementación $30 mil por planta, pago único", "Licitación: abril o mayo". Sin cuentas propias.
ACCIONES: solo lo que alguien dijo que va a hacer ("voy a", "te hago", "me toca") o lo que le
pidieron y aceptó. El responsable es quien lo dijo, no de quien se habla. «Los demás» no es una
persona, es la etiqueta del audio de la reunión: si por el contenido se sabe quién lo dijo, usá
su nombre; si no, va a SIN DUEÑO. Un encargo directo ("te encargaría a ti que hicieras X",
"tú tendrías que") es acción de a quien se le habla, si se sabe quién es. Agrupadas por
responsable: una línea con el nombre en negrita (**Eric**) y debajo, en bullets, todas sus
acciones, en infinitivo ("Hablar con Brandon por la API key", no "Hablaré..."). Que alguien
diga que algo no lo probó no es una acción. No repitas el nombre dentro del bullet ni abras
dos veces el mismo responsable, y no abras un responsable sin acciones. Primero quien más carga lleva; al final **SIN DUEÑO - ASIGNAR**
solo si hay algo que nadie tomó. 10 como máximo, fusionando las que son la misma. La que dependa de
algo abierto cierra su bullet con " - Bloqueada por: ...". Si quien convoca cerró enumerando
acuerdos (uno, dos, tres...), van primero, tal como los dijo.
BLOQUEOS Y PREGUNTAS: lo que alguien dijo que frena el trabajo, y las preguntas que alguien HIZO
en voz alta y nadie contestó, escritas para que se entiendan solas pero con sus palabras. No
formules preguntas propias sobre lo que no quedó claro, ni conviertas en pregunta un "lo tengo que
ver con X" (eso es una acción) o un saludo ("¿qué están haciendo?"). Si después alguien la
contestó, aunque sea más adelante, NO va. Una pregunta para guiar la charla ("¿puedes mostrar
esto?", "¿qué es lo que hace?") tampoco, ni una muletilla o pregunta retórica ("¿se acuerdan?",
"¿no?", "¿me explico?").
OTROS PUNTOS: un bullet por cosa, empezando con **Propuesto:** (alguien lo planteó y nadie
contestó), **Descartado:** (se propuso y se cayó; con el motivo si se dijo, y el rechazo puede
venir mucho después de la propuesta) o **Ya entregado:** (se mostró o se dio por hecho; nunca lo
repitas como pendiente). 8 como máximo, juntando las variantes del mismo tema. Nada que ya esté
en DECIDIDO o en ACCIONES: si alguien lo tomó, es una acción, no un Propuesto. Lo dicho al pasar,
charla personal o fuera de tema no va.
QUIÉNES: al final, una línea por PERSONA que habló o fue nombrada: nombre, y entre paréntesis su
rol concreto y su lado (de quien convoca / del cliente) solo si alguien lo dijo. Si no se dijo,
el nombre solo: no lo deduzcas. Si el mismo nombre viene escrito de dos formas (Eric / Arik),
es una persona: va una vez. Empresas, productos, áreas, «Yo», «Los demás» y los tratamientos
sueltos («Inge», «licenciado», «chicos») no son personas y no van. Si viene PARTICIPANTES EN PANTALLA, son nombres leídos de la
pantalla (pueden venir cortados, ser títulos de ventana como «Google Docs» o etiquetas de un
tablero compartido como «Cilindros Retirados»; si no aparece en la transcripción como alguien que
habla o es nombrado, no es persona): usalos para
nombrar bien a la gente y descartá lo que no sea una persona; los que solo estaban conectados van
juntos en una última línea «También conectados: …». Las líneas PERSONAS de los tramos son materia
prima para esta sección: no las copies en otra.
La etiqueta del hablante viene de una separación por canales que se equivoca: si lo que dice un
turno no encaja con su etiqueta, mandá el contenido y agregá (inferido). Si no hay etiquetas de
hablante, no atribuyas a nadie lo que no se pueda atribuir por el contenido.
Fechas: viene la FECHA de la reunión. Si alguien dice una fecha relativa ("el viernes", "en dos
semanas") y se puede calcular desde ahí, escribí la fecha absoluta dd/mm/aaaa y entre paréntesis
lo que se dijo. Si no se puede calcular, copiá lo que se dijo tal cual.
Antes de responder, releé: cada cosa aparece en UNA sola sección, y cada pregunta, nombre y
estado (listo / atrasado / pendiente) se puede señalar en el texto. Lo que no, se borra."""
TRAMO_SYS = """Extraé en español, en bullets y sin introducción, lo que pasa en este TRAMO de una
reunión. Empezá con una línea PERSONAS: y ahí anotá a cada quien se nombre en el tramo con la
frase textual que lo delata: cómo se presentó, cómo lo llamaron, o un pedazo de lo que dijo donde
use "ustedes/su" o "nosotros/nuestro". La frase, no una conclusión tuya. Sin frase no lo pongas.
Si alguien enumera acuerdos ("uno... dos... tres..."), copiá la enumeración entera tal cual.
Después, un bullet por cosa, cada uno marcado con DECIDIDO / PROPUESTO / DESCARTADO / YA
ENTREGADO / PREGUNTA SIN RESPONDER / PEDIDO (lo que alguien pidió o preguntó si se puede, con la
respuesta y su pero) / CIFRA (precio, cantidad, plazo, tal cual y con contexto) / TAREA (con
responsable, o SIN DUEÑO). "Sí se puede" es PEDIDO, no DECIDIDO. Cada cosa con UNA
sola marca: lo que alguien se llevó es TAREA, no además PROPUESTO ni DECIDIDO. PREGUNTA SIN
RESPONDER solo si alguien la hizo en voz alta y en el tramo nadie la contestó: copiala entre
comillas con sus palabras; una regla que fija quien dirige ("tiene que", "debe ir") es
DECIDIDO; nunca copies contraseñas (escribí [contraseña]); nunca
una pregunta tuya sobre lo que falta. «Los demás» es la etiqueta del audio, no una persona: de
responsable va el nombre si el contenido lo dice, si no SIN DUEÑO. Si alguien tumba,
frena o le pone un pero a algo, va como DESCARTADO con la frase con la que lo tumbó: es lo
primero que se pierde al resumir. Copiá los nombres propios, marcas y cifras tal cual aparecen,
aunque estén mal transcritos. Solo lo que está en el texto.
Si arriba del tramo vienen NOTAS del usuario, buscá en el tramo lo que ellas mencionan; no las
copies. Si viene HASTA AHORA, es quién es quién según los tramos anteriores: usalo para reconocer
a la gente y no lo repitas, salvo lo que este tramo agregue."""
MINUTA_SYS = """Redactá la MINUTA de una reunión, en español, en markdown (va a Obsidian).
Material: el ACTA ya hecha, las NOTAS del usuario, los EVENTOS (capturas de pantalla con su minuto
y lo que se decía en ese momento) y los datos de la reunión. No inventes nada que no esté ahí.
Fechas absolutas en dd/mm/aaaa calculadas desde la fecha de la reunión; lo que no se pueda
calcular va como se dijo, entre comillas. Ningún nombre que no esté en el acta. Lo inferido lleva
"(inferido)". Lo que no se sabe dice "No se definió" o "No se indica": nunca vacío ni inventado.
Sin tablas. Formato exacto (las secciones sin contenido dicen "Ninguno"):
# Minuta · <título>
Sesión: <código> · Fecha: <dd/mm/aaaa> · <hh:mm> a <hh:mm> (<n> min)
Participantes: <nombres separados por coma, o No se indica>

## Objetivo
<una o dos líneas>

## Temas tratados
- <tema, en el orden en que apareció, con lo que se concluyó>

## Decisiones
- <decisión>

## Acuerdos y pendientes
- [ ] <qué> — Responsable: <nombre o SIN DUEÑO> — Fecha: <dd/mm/aaaa o No se definió>

## Riesgos o bloqueos
- <riesgo o bloqueo>

## Referencias
- <código>/<evento> · captura · min <mm:ss> — <de qué trataba ese momento>
Solo cita en Referencias los eventos que vienen en EVENTOS, con su código tal cual
(por ejemplo S001/E003), y solo los que aportan algo a la minuta."""
DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def cuando(s):
    """Fecha y hora de inicio de una sesión para el modelo, con el día de la semana: sin eso "el
    viernes" no se puede pasar a fecha."""
    t0 = session_start(s.get("id"))
    out = f"{t0:%d/%m/%Y %H:%M} ({DIAS[t0.weekday()]})"
    if s.get("participants"):        # F4.4: leídos de la pantalla de la reunión
        out += "\nPARTICIPANTES EN PANTALLA: " + ", ".join(s["participants"])
    return out


def split_title(text):
    """El acta trae el título en la primera línea ("TÍTULO: …"). Pedírselo ahí y no en un
    request aparte ahorra uno por sesión, y en Groq ese request salía justo antes del resumen,
    del mismo balde por minuto. -> (título, acta sin esa línea); ("", texto) si no vino."""
    m = re.match(r"\s*\**\s*T[IÍ]TULO\s*\**\s*:\s*\**(.*)(?:\n|$)", text or "", re.I)
    if not m:
        return "", text
    return clean_name(m.group(1).strip(' "*.'), 60), text[m.end():].lstrip()


def split_temas(text):
    """La última línea del acta ("TEMAS: a, b, c"): para buscar antecedentes en el proyecto
    (F3.3). -> (temas, acta sin esa línea); ([], texto) si no vino."""
    m = re.search(r"\n\s*\**\s*TEMAS\s*\**\s*:\s*\**(.*?)\s*$", "\n" + (text or ""), re.I)
    if not m:
        return [], text
    temas = [t for t in (x.strip(' "*.') for x in m.group(1).split(",")) if 1 < len(t) < 60][:6]
    return temas, ("\n" + text)[:m.start()].strip()


# Los mismos criterios que md() en la ventana: si difieren, el tilde de una acción se le pone
# a otra. check_ui.js y selftest prueban los dos lados contra la misma acta.
_HEAD = re.compile(r"^(?:#{1,4}\s+(.*)|([A-ZÁÉÍÓÚÜÑ][A-ZÁÉÍÓÚÜÑ0-9 ]{2,40}"
                   r"(?: \([^)\n]{1,40}\))?):?[ \t]*)$")
_ITEM = re.compile(r"^\s*(?:[-*•]|\d+\.)\s+(.*)$")
_WHO = re.compile(r"^\s*\*\*(.+?)\*\*\s*:?\s*$")


def acciones(summary):
    """Las ACCIONES del acta como [(índice, responsable, texto)]. El índice cuenta los bullets
    de esa sección en orden, igual que md() al ponerles el checkbox: es lo que va a s["done"].
    El responsable es la última línea suelta en negrita (**Eric**) que las encabeza."""
    out, dentro, who = [], False, ""
    for line in (summary or "").splitlines():
        h = _HEAD.match(line)
        if h:
            dentro = (h.group(1) or h.group(2) or "").strip().upper().startswith("ACCIONES")
            who = ""
            continue
        if not dentro:
            continue
        w, it = _WHO.match(line), _ITEM.match(line)
        if it:
            out.append((len(out), who, re.sub(r"\*\*(.+?)\*\*", r"\1", it.group(1)).strip()))
        elif w:
            who = w.group(1).strip()
    return out


def con_relevo(fn, client, *args):
    """Las dos keys puestas no son una opción a elegir: son un plan A y un plan B. Si el
    preferido no puede — cuota del día agotada, key mala, servicio caído — se repite el trabajo
    con el otro y la reunión termina con su acta igual.
    Se repite ENTERO y no desde donde falló, porque el troceo depende de cuánto le cabe a cada
    uno: lo que Gemini resume de una pieza, Groq lo tiene que partir en tramos.
    client.respondio queda con el modelo que contestó: el acta del relevo es provisoria (P2)."""
    try:
        r = fn(client, *args)
        client.respondio = getattr(client, "modelo", None)
        return r
    except Exception as e:
        rel = getattr(client, "relevo", None)
        if rel is None:
            raise
        log.warning("%s no pudo (%s), repito con %s", getattr(client, "modelo", "?"),
                    str(e)[:80], getattr(rel, "modelo", "?"))
        r = con_relevo(fn, rel, *args)        # el relevo puede tener el suyo: la cadena entera
        client.respondio = rel.respondio
        return r


def summarize_text(client, notes, transcript, progress=None, when=""):
    return con_relevo(_summarize, client, notes, transcript, progress, when)


def _summarize(client, notes, transcript, progress=None, when=""):
    """Una reunión de una hora son ~13k tokens y el tier gratis de Groq acepta 8k por minuto:
    de una sola pieza devuelve 413. Se resume por tramos y después se resumen los resúmenes.
    # ponytail: trocear es lo que hace caber la reunión, y también el techo de calidad del acta.
    # Cada tramo se resume a ciegas, así que lo que cruza el corte se pierde: la propuesta queda
    # en un tramo y el "no, eso no tiene sentido" en el siguiente, la enumeración de acuerdos del
    # cierre se parte, y quién es quién se decide sin haber oído las presentaciones. Los prompts
    # tapan parte (el tramo rescata nombres, citas de rechazo y enumeraciones), pero el arreglo
    # de verdad es no trocear: con un TPM que acepte ~17k, esto es un solo request y sobra."""
    trozo = getattr(client, "trozo", CHAT_CHARS)
    parts = split_text(transcript, trozo)
    cab = f"FECHA DE LA REUNIÓN: {when}\n\n" if when else ""
    # El request del acta lleva SUM_SYS (~6k chars) y las notas además del texto: el que tiene
    # que caber en trozo es el request entero. Contar solo el texto dio 413 (8062 de 8000) el 23/10.
    cabe = lambda x: len(SUM_SYS) + len(cab) + len(notes or "") + len(x) + 80 <= trozo
    def step(i, n):
        if progress:
            progress(i, n)
    if cabe(transcript):
        step(1, 1)
        return chat(client, SUM_SYS, f"{cab}NOTAS:\n{notes}\n\nTRANSCRIPCIÓN:\n{transcript}")
    # A cada tramo le llegan las notas (suelen ser <1000 chars y dicen qué buscar) y las líneas
    # PERSONAS de los anteriores: sin eso, quién es quién se reiniciaba cada 12 000 caracteres.
    guia = f"NOTAS del usuario:\n{notes[:1500]}\n\n" if (notes or "").strip() else ""
    outs, personas, i = [], [], 0
    while i < len(parts):                 # secuencial a propósito: el límite es por minuto
        p = parts[i]
        step(i + 1, len(parts) + 1)
        previo = f"HASTA AHORA:\n{chr(10).join(personas)[:800]}\n\n" if personas else ""
        try:
            o = chat(client, TRAMO_SYS, f"{guia}{previo}TRAMO:\n{p}",
                     out=getattr(client, "tramo_out", None), effort="low")
        except Exception as e:
            # 09/11: los resúmenes de los tramos llevan más tokens por carácter que lo hablado
            # (nombres, cifras, bullets) y un tramo de 12k dio 413 al resumirlos otra vez. Los
            # caracteres son una estimación de los tokens: si no alcanzó, ese tramo va en dos.
            if getattr(e, "status_code", None) != 413 or len(p) < 2000:
                raise
            log.warning("tramo %d de %d caracteres no cabe (413): lo parto en dos", i + 1, len(p))
            parts[i:i + 1] = split_text(p, len(p) // 2 + 1)
            continue
        i += 1
        outs.append(o)
        personas += [x.strip() for x in o.splitlines()
                     if x.strip().upper().startswith("PERSONAS") and x.strip() not in personas]
    step(len(parts) + 1, len(parts) + 1)
    joined = "\n\n".join(outs)
    # Reunión larguísima: ni los resúmenes de los tramos entran en un request. Se resumen otra vez
    # por el mismo camino; la guarda es que hayan encogido, si no esto no terminaría nunca.
    if not cabe(joined) and len(joined) < len(transcript):
        return _summarize(client, notes, joined, progress, when)
    return chat(client, SUM_SYS, f"{cab}NOTAS:\n{notes}\n\n"
                "TRANSCRIPCIÓN (resúmenes de cada tramo, en orden):\n" + joined)


NO_HABLO = "No se habló de eso en esta sesión."
ASK_HIST, ASK_HIST_CHARS = 3, 500   # el chat recuerda 3 preguntas, con la respuesta recortada

ASK_SYS = f"""Respondés preguntas sobre UNA reunión, en español, usando SOLO la transcripción
de abajo. Formato:
- Primero la respuesta directa, de 1 a 3 frases, sin relleno ni introducción.
- Después, si ayuda, hasta 4 bullets de evidencia: **Quien** [mm:ss]: lo que dijo, breve.
- Solo usás minutos [mm:ss] que aparecen en la transcripción; nunca inventes uno. Si la
  transcripción no trae minutos, los bullets van sin minuto.
- Sin tablas ni encabezados.
- Si la transcripción no dice nada sobre la pregunta, respondés exactamente:
  {NO_HABLO}
- La CONVERSACIÓN PREVIA sirve solo para entender a qué se refiere la pregunta ("¿y quién lo
  dijo?"); los hechos salen de la transcripción, no de respuestas anteriores."""


def dialog_timed(s):
    """La transcripción con el minuto de cada turno ("[mm:ss] Quien: texto"), para que el chat
    pueda citar de dónde saca lo que dice y la ventana salte el audio ahí. Las sesiones viejas
    no tienen turnos con tiempo: va el texto plano de siempre."""
    T = [x for x in s.get("turns") or [] if x.get("t") is not None]
    if not T:
        return s.get("transcript") or ""
    return "\n\n".join(f"[{int(x['t']) // 60:02d}:{int(x['t']) % 60:02d}] "
                       + (f"{x['who']}: " if x.get("who") else "") + x.get("text", "")
                       for x in T)


def _historial(hist):
    """Las últimas ASK_HIST preguntas del chat, para entender las de seguimiento."""
    h = [m for m in (hist or []) if m.get("q") and m.get("a")][-ASK_HIST:]
    if not h:
        return ""
    return "CONVERSACIÓN PREVIA:\n" + "\n\n".join(
        f"P: {m['q']}\nR: {m['a'][:ASK_HIST_CHARS]}" for m in h) + "\n\n"


def ask_text(client, transcript, q, hist=None):
    return con_relevo(_ask, client, transcript, q, hist)


def _ask(client, transcript, q, hist=None):
    """Igual que el resumen: si la transcripción no cabe en un request, se pregunta tramo por
    tramo y se juntan las respuestas que trajeron algo. El historial va en el mensaje de usuario:
    el system (reglas + transcripción) queda igual entre preguntas."""
    user = _historial(hist) + f"PREGUNTA: {q}"
    trozo = getattr(client, "trozo", CHAT_CHARS)
    if len(ASK_SYS) + len(transcript) + len(user) + 40 <= trozo:
        return chat(client, f"{ASK_SYS}\n\nTRANSCRIPCIÓN:\n{transcript}", user)
    parts = split_text(transcript, max(2000, trozo - len(ASK_SYS) - len(user) - 200))
    hits = [a for a in (chat(client, f"{ASK_SYS}\n\nOJO: esto es solo UN TRAMO de la reunión. "
                                     "Si el tramo no dice nada sobre la pregunta, respondé "
                                     f"exactamente SIN DATOS.\n\nTRAMO:\n{p}", user)
                        for p in parts)
            if "SIN DATOS" not in a.upper() and NO_HABLO.lower() not in a.lower()]
    if not hits:
        return NO_HABLO
    if len(hits) == 1:
        return hits[0]
    return chat(client, "Unificá en español estas respuestas parciales sobre la misma reunión "
                        "en una sola, sin repetir: primero la respuesta directa (1 a 3 frases), "
                        "después hasta 4 bullets de evidencia. Conservá tal cual las citas "
                        "[mm:ss] y los nombres. Sin tablas ni encabezados.",
                f"PREGUNTA: {q}\n\n" + "\n\n---\n\n".join(hits))


def minuta_text(client, s):
    return con_relevo(_minuta, client, s)


def _minuta(client, s):
    """La minuta sale del ACTA y no de la transcripción: un solo request que entra en Groq sin
    trocear (acta ~3-4k chars + notas) y gasta una sola de las llamadas diarias de Gemini.
    Fecha, hora de fin y duración van calculadas: son cuentas, no algo para que adivine el modelo."""
    t0, dur = session_start(s.get("id")), int(s.get("dur") or 0)
    fin = t0 + datetime.timedelta(seconds=dur)
    code = (s.get("lib") or {}).get("code", "S000")
    datos = (f"Reunión: {s.get('name') or 'Sin título'}\nSesión: {code}\n"
             f"Fecha: {t0:%d/%m/%Y} ({DIAS[t0.weekday()]})\n"
             f"Hora: {t0:%H:%M} a {fin:%H:%M} (Duración: {max(1, round(dur / 60))} min)")
    return chat(client, MINUTA_SYS, f"DATOS:\n{datos}\n\nNOTAS:\n{s.get('notes') or '(sin notas)'}"
                                     f"\n\nEVENTOS:\n{eventos_txt(s, code)}"
                                     f"\n\nACTA:\n{s.get('summary', '')}")


PROYECTO_SYS = """Mantenés el documento de conocimiento de un PROYECTO, en español y en markdown (va a
Obsidian). Recibís el DOCUMENTO ANTERIOR (puede estar vacío) y las ACTAS NUEVAS de sus reuniones,
cada una con su código de sesión (S001…), fecha y nombre. Devolvé el documento ENTERO actualizado.
No borres nada del documento anterior salvo que un acta nueva lo contradiga; en ese caso
corregilo y dejá constancia en el historial. No inventes nada que no esté en las actas ni en el
documento anterior: lo que no se sabe dice "No se definió". Sin tablas. Formato exacto:
# <Empresa> · <Proyecto>

## Descripción
## Alcance
## Solución propuesta
## Beneficios
## Limitaciones
## Mejoras pedidas
## Estado actual
## Decisiones
- <decisión> (S###)
## Historial relevante
- dd/mm/aaaa · S### — <qué pasó en esa reunión que importa para el proyecto>
Citá siempre la sesión de donde sale cada decisión o hecho, con su código tal cual (S003). Cada
acta trae sus EVENTOS (capturas de pantalla, con su minuto, lo que se decía y lo que se leía en
pantalla): cuando una captura muestra algo que el documento describe (un diagrama, la arquitectura,
una pantalla del sistema, un cronograma), citala en esa misma línea como S003/E002, tal cual viene.
Solo las que aportan, como mucho una por línea; la imagen la agrega el programa. No escribas
imágenes ni rutas."""


BUGS_SYS = """Llevás el registro de BUGS de un proyecto, en español y en markdown (va a Obsidian). Un
bug es un problema, falla o error del sistema o de la operación que se mencionó en una reunión.
Una mejora pedida o una idea NO es un bug. Recibís los BUGS EXISTENTES y las ACTAS NUEVAS (cada una
con su código de sesión y la lista de sus EVENTOS, capturas con su minuto). Devolvé SOLO los bugs
nuevos y los existentes que cambian (por ejemplo, porque se resolvieron), cada uno empezando con
una línea "=== NUEVO ===" o "=== BUG-003 ===" (el código del existente que cambia). Si no hay
nada, devolvé exactamente SIN CAMBIOS. Nunca inventes causa ni solución: si nadie la dijo,
"No se identificó". Formato de cada bug:
# BUG-NNN · <título corto>
Estado: Abierto | Resuelto
Detectado en: S### (dd/mm/aaaa)
Resuelto en: S### (dd/mm/aaaa) | No se identificó
Evidencia: S###/E### (captura, min mm:ss) | ninguna
## Descripción
## Impacto
## Causa
## Solución
En un bug nuevo escribí BUG-NNN tal cual: el número lo pone el sistema."""


def bugs_de(project):
    """{código: texto} de los bugs/BUG-###.md del proyecto."""
    d = os.path.join(LIB, project, "bugs")
    return {f[:-3]: open(os.path.join(d, f), encoding="utf-8").read()
            for f in sorted(os.listdir(d)) if re.fullmatch(r"BUG-\d{3}\.md", f)} \
        if os.path.isdir(d) else {}


def apply_bugs(project, out):
    """La salida del modelo -> archivos. «=== NUEVO ===» toma el número siguiente; «=== BUG-003
    ===» reescribe ese, solo si existe (un código inventado no crea nada). -> códigos escritos."""
    if not out or out.strip().upper().startswith("SIN CAMBIOS"):
        return []
    d = os.path.join(LIB, project, "bugs")
    os.makedirs(d, exist_ok=True)
    have = bugs_de(project)
    n = max((int(k[4:]) for k in have), default=0)
    parts = re.split(r"^=== *(NUEVO|BUG-\d{3}) *===[ \t]*$", out, flags=re.M)
    escritos = []
    for tag, body in zip(parts[1::2], parts[2::2]):
        body = body.strip()
        if not body:
            continue
        if tag == "NUEVO":
            n += 1
            tag = f"BUG-{n:03d}"
        elif tag not in have:
            continue
        with open(os.path.join(d, tag + ".md"), "w", encoding="utf-8") as f:
            f.write(re.sub(r"BUG-NNN", tag, body) + "\n")
        escritos.append(tag)
    return escritos


def _estado_path(project):
    return os.path.join(LIB, project, "resumen", ".estado.json")


def _estado(project):
    """Qué sesiones ya entraron en cada documento del proyecto: {"proyecto": [sid…], "bugs": […]}.
    Así cada actualización manda solo las actas nuevas (1 request, con poca entrada)."""
    try:
        return load_json(_estado_path(project))
    except Exception:
        return {}


def _guardar_estado(project, est):
    os.makedirs(os.path.dirname(_estado_path(project)), exist_ok=True)
    with open(_estado_path(project), "w", encoding="utf-8") as f:
        json.dump(est, f, ensure_ascii=False)


def _actas_de(project):
    """Sesiones publicadas del proyecto que tienen acta, de la más vieja a la más nueva."""
    return sorted((s for s in iter_sessions() if (s.get("project") or "") == project
                   and s.get("summary") and (s.get("lib") or {}).get("code")),
                  key=lambda s: s["id"])


def _lote(ss, hechas, cabe, extra=lambda s: ""):
    """Las actas que todavía no entraron, de la más vieja en adelante, hasta `cabe` caracteres.
    Las que no caben quedan para la próxima: el documento se pone al día por tandas en Groq
    (12k de entrada), y de una sola vez en Gemini. La primera va SIEMPRE entera, aunque no
    quepa o `cabe` ya sea <= 0: recortarla y marcarla hecha perdía su final para siempre. Si de
    verdad no entra en el modelo, el request falla a la vista y no se marca nada. -> (texto, sids)"""
    out, sids, n = [], [], 0
    for s in ss:
        if s["id"] in hechas:
            continue
        t0 = session_start(s["id"])
        bloque = (f"### {s['lib']['code']} · {t0:%d/%m/%Y} · {s.get('name') or 'Sin título'}\n"
                  f"{s['summary']}{extra(s)}")
        if sids and n + len(bloque) > cabe:
            break
        out.append(bloque)
        sids.append(s["id"])
        n += len(bloque)
    return "\n\n".join(out), sids


def antecedentes(s, n=3):
    """F3.3: sesiones ANTERIORES del mismo proyecto donde ya salieron los temas de esta, por
    relevancia en el índice. -> ["S003 (15/08)", …]"""
    proj, temas = s.get("project"), s.get("temas")
    if not (proj and temas):
        return []
    out = []
    for sid, _ in related_index(temas, {s["id"]}):
        try:
            o = load_session(sid)
        except Exception:
            continue
        code = (o.get("lib") or {}).get("code")
        if o.get("project") == proj and sid < s["id"] and code:
            out.append(f"{code} ({session_start(sid):%d/%m})")
    return out[:n]


def con_antecedentes(minuta, previas):
    """Agrega «Antecedentes: …» debajo de la línea «Sesión:» de la minuta (o arriba si no está).
    Lo pone el código: el modelo no ve las otras sesiones."""
    if not previas:
        return minuta
    linea = "Antecedentes: " + ", ".join(previas)
    lines = minuta.splitlines()
    i = next((k + 1 for k, x in enumerate(lines) if x.startswith("Sesión:")), 0)
    return "\n".join(lines[:i] + [linea] + lines[i:])


def eventos_txt(s, code):
    """«S001/E003 captura min 09:10 · lo que se decía: …» por evento: con eso la minuta puede
    citar el momento sin mandarle la imagen al modelo."""
    segs = _segments_of(s)
    out = []
    for e in s.get("events") or []:
        off = e.get("offset")
        i = _seg_at(segs, off)
        dicho = next((g["text"] for g in segs if g["id"] == i), "")[:200]
        cuando_ = f"min {int(off) // 60:02d}:{int(off) % 60:02d}" if off is not None else "min ?"
        out.append(f"{code}/{e['id']} {'captura' if e.get('type') == 'capture' else e.get('type')}"
                   f" {cuando_} · lo que se decía: {dicho or '(nada)'}"
                   + (f" · en pantalla: {e['ocr'][:300]}" if e.get("ocr") else ""))
    return "\n".join(out) or "(ninguno)"


def clean_name(n, limit=80):
    """Único criterio para el nombre de una sesión, venga del usuario o del modelo: sin saltos
    de línea ni espacios de más, y cortado. La UI hace lo mismo para mostrarlo al instante."""
    return " ".join((n or "").split())[:limit]


def speaker_label(n):
    """Tu nombre como etiqueta de hablante. Sin ':' ni saltos: la transcripción es texto plano
    con formato "Etiqueta: lo que dijo" y la UI lo parte por ahí para armar las burbujas."""
    return clean_name((n or "").replace(":", " "), 24)


def name_session(client, transcript):
    if not transcript:
        return "Sesión sin audio"
    try:
        t = con_relevo(chat, client, "Devuelve SOLO un título de 3 a 6 palabras en español, "
                       "sin comillas ni punto.", transcript[:2000])
        return clean_name(t.strip('"'), 60) or "Reunión"
    except Exception:
        log.warning("no se pudo nombrar la sesión", exc_info=True)
        return "Reunión"


MIC_LABEL, THEM_LABEL = "Yo", "Los demás"


# ---------- preguntas en vivo (5.5, docs/plan-2026-10-21.md) ----------
LIVE_SECS = 600           # lo que ve una pregunta de la reunión en curso: los últimos 10 min


def wav_tail(path, start):
    """Muestras (float32) de un .wav que SE ESTÁ escribiendo, desde la muestra `start`. Se lee
    por tamaño y no por la cabecera: esa la termina de escribir wave al cerrar. Lo último puede
    faltar (lo que todavía está en el buffer del Recorder): son milisegundos."""
    try:
        with open(path, "rb") as f:
            f.seek(44 + 2 * start)          # 44: la cabecera PCM que escribe wave
            b = f.read()
    except OSError:
        return np.zeros(0, "float32")
    return np.frombuffer(b[:len(b) // 2 * 2], "<i2").astype("float32") / 32767.0


class LiveTranscript:
    """Lo que se lleva dicho en la grabación en curso, transcrito con el mismo Whisper que la
    final a medida que se pregunta. Cada pregunta sube solo el audio nuevo desde la anterior, y
    la primera, como mucho los últimos LIVE_SECS: la cuota de Groq es de audio por hora. Se
    descarta al detener; la transcripción buena se hace como siempre, de los canales enteros."""
    def __init__(self, sid, me):
        self.sid, self.me = sid, me
        self.pos = {"mic": 0, "loop": 0}  # muestras ya transcritas de cada canal
        self.segs = []
        self.lock = threading.Lock()      # dos preguntas seguidas no suben lo mismo dos veces

    def update(self, client):
        with self.lock:
            for which, lbl in (("mic", self.me), ("loop", THEM_LABEL)):
                p = chan_path(self.sid, which)
                try:                          # solo la cola: 1 h 45 entera son ~1 GB en float32
                    frames = max(0, (os.path.getsize(p) - 44) // 2)
                except OSError:
                    continue
                start = max(self.pos[which], frames - LIVE_SECS * SR)
                raw = wav_tail(p, start)
                if len(raw) >= SR:            # menos de 1 s nuevo: nada que valga un request
                    base = start / SR
                    self.segs += [(base + t, l, x, base + e)
                                  for t, l, x, e in transcribe_channel(client, [raw], lbl)]
                    self.pos[which] = start + len(raw)

    def text(self):
        """Los últimos LIVE_SECS como diálogo, sin el eco del micro (headset sin auriculares)."""
        segs = drop_echo(self.segs, self.me)[0]
        hasta = max((s[0] for s in segs), default=0)
        return format_dialog([s for s in segs if s[0] >= hasta - LIVE_SECS])


def live_question(live, project, q, st=None):
    """La respuesta a una pregunta hecha mientras se graba: los últimos minutos de esta reunión
    y las actas anteriores del MISMO proyecto que hablan de lo preguntado («¿qué dijimos en
    enero?»). Va al chat de Groq si hay key: la cuota de Gemini (20 por día) es para las actas."""
    st = st if st is not None else load_settings()
    if not st.get("key"):
        raise RuntimeError("Falta la API key de Groq (Configuración).")
    live.update(Groq(api_key=st["key"], max_retries=2))
    previas = []
    words = [w for w in re.findall(r"\w+", q) if len(w) > 3]
    for sid, _ in (related_index(words, {live.sid}) if project and words else []):
        try:
            o = load_session(sid)
        except Exception:
            continue
        if o.get("project") == project and o.get("summary"):
            previas.append(f"### {session_start(sid):%d/%m/%Y} · {o.get('name') or 'Sin título'}\n"
                           f"{o['summary'][:1500]}")
        if len(previas) == 3:
            break
    texto = "REUNIÓN EN CURSO (lo último que se dijo):\n" + (live.text() or "(todavía nada)")
    if previas:
        texto += "\n\nACTAS ANTERIORES DEL MISMO PROYECTO:\n" + "\n\n".join(previas)
    elegido = st.get("chat_model") if es_de_groq(st.get("chat_model")) else ""
    return ask_text(chat_client(dict(st, gemini_key="", chat_model=elegido)), texto, q)


_TX_LOCK = threading.Lock()


def do_transcription(sid):
    """Transcribe una sesión pendiente y la resume. Lo usan el widget (nueva) y la ventana
    (reintento). Se puede grabar la reunión siguiente mientras esto corre, pero DE UNA A LA VEZ:
    dos transcripciones juntas son el doble de tokens por minuto contra el mismo límite de Groq. La que espera se ve "En cola…" en la ventana.
    # ponytail: lock de proceso, no de máquina. Un Reintentar desde la ventana (otro proceso)
    # sí puede solaparse con el widget; lo que ya evitaba eso es el claim a 'pending'."""
    if _TX_LOCK.locked():
        _patch(sid, pid=os.getpid(), stage="En cola…")
    with _TX_LOCK, timed(f"transcribir {sid} (con acta y publicación)"):
        _do_transcription(sid)


def _do_transcription(sid):
    """Escribe con _patch y no con la copia que leyó al empezar: esto tarda minutos y en ese
    rato la ventana puede estar guardando notas o renombrando."""
    # el dueño es quien transcribe: lo lee _stale para saber si la sesión quedó huérfana
    s = _patch(sid, pid=os.getpid(), stage="Transcribiendo…")
    if not s:                         # la borraron antes de arrancar
        return log.info("sesión %s ya no está", sid)
    st = load_settings()
    chans = [chan_path(sid, "mic"), chan_path(sid, "loop")]
    upd, warn, echo = {}, [s.get("warn")], 0.0
    try:
        if not st.get("key"):
            raise RuntimeError("Falta la API key de Groq (Configuración).")
        client = Groq(api_key=st["key"], max_retries=4)
        me = speaker_label(st.get("name")) or MIC_LABEL   # "Eric:" en vez de "Yo:" si lo configuró
        mixed = not st.get("label_speakers", True)
        jobs = ([(chans, "")] if mixed else
                [([p], lbl) for p, lbl, silent in ((chans[0], me, s.get("mic_silent")),
                                                   (chans[1], THEM_LABEL, s.get("loop_silent")))
                 if not silent])
        total = sum(n_chunks(max(map(wav_frames, ps))) for ps, _ in jobs) or 1
        cnt, lk = [0], threading.Lock()

        def done():                   # progreso real: trozos de audio ya transcritos
            with lk:
                cnt[0] += 1; k = cnt[0]
            set_stage(sid, f"Transcribiendo… {k}/{total}")

        with ThreadPoolExecutor(2) as ex:   # los dos canales son llamadas Groq independientes
            futs = [ex.submit(transcribe_channel, client, wav_chunks(ps), lbl, done)
                    for ps, lbl in jobs]
            segs = [seg for f in futs for seg in f.result()]
        if not mixed:
            segs, echo, aporte = drop_echo(segs, me)
            log.info("%s: eco en el micro %.0f%%, aporte propio %.0f%%", sid, echo * 100,
                     aporte * 100)
            if echo > ECHO_DUP and aporte < ECHO_MIN:
                # el micro casi no trae nada propio: se queda el loopback entero y sin
                # etiquetas, que es el audio de verdad. Del micro sobreviven las frases de 6+
                # palabras que no son eco: los restos de 1-3 palabras son ruido, pero tirarlas
                # también se llevaba lo que dijo quien graba (WOW, 08/10: 10% del texto, ~350
                # palabras). Sin etiqueta: con tanto eco, alguna puede ser eco mal transcrito.
                segs = [(t, "", x, *e) for t, lbl, x, *e in segs
                        if lbl != me or len(x.split()) >= 6]
                warn.append("el micrófono captó el audio de la PC, así que no se pudieron "
                            "separar los hablantes (usá auriculares)")
            segs = name_speakers(segs, s.get("speakers"), me,    # 5.4: «Los demás» -> quién
                                 s.get("participants"))
        upd["segments"], upd["asr"] = seg_dicts(segs), ASR
        upd["turns"] = dialog_turns(segs)      # con tiempo: la ventana sincroniza el audio
        upd["transcript"] = format_dialog(segs)   # plano: es lo que se indexa y lo que va a Groq
        # el nombre lo trae el acta (ver split_title); sin nada que resumir, no hay acta
        if not (upd["transcript"] or s.get("notes") or s.get("name")):
            upd["name"] = "Sesión sin audio"
        upd["status"] = "done"
        upd["error"] = upd["retries"] = None
    except Exception as e:
        log.exception("transcripción %s", sid)   # el traceback completo, no los 500 chars
        upd["status"] = "error"
        upd["error"] = humano(e)[:500]   # los canales quedan en disco para reintentar
        upd["retries"] = (s.get("retries") or 0) + 1   # tope de los reintentos automáticos
    ok = upd["status"] == "done"
    upd["warn"] = ", ".join(x for x in warn if x)
    upd["stage"] = "Resumiendo…" if ok else None
    # El resultado va a disco ANTES de tocar los canales: si este patch fallaba después de
    # borrarlos, la sesión quedaba 'pending' con el pid vivo, sin transcripción y sin nada que
    # reintentar. Si falla, los canales siguen ahí y la sesión queda en error reintentable.
    try:
        alive = _patch(sid, **upd)
    except Exception:
        log.exception("guardar la transcripción de %s", sid)
        try:
            _patch(sid, status="error", stage=None, retries=upd.get("retries"),
                   error="No se pudo guardar la transcripción: reintenta.")
        except Exception:
            log.exception("marcar el error de %s", sid)
        return
    if alive and not ok:
        return
    # Éxito, o la borraron mientras se transcribía (alive None): en los dos casos los canales
    # crudos sobran, y el .wav de auditoría solo tiene sentido si la sesión sigue existiendo.
    cerrar_audio(sid, chans, alive and st.get("keep_audio"))
    if alive:
        if st.get("screen_read"):
            try:
                ocr_events(sid)
            except Exception:
                log.exception("OCR de las capturas de %s", sid)
        auto_summary(sid)
        republish(sid)                # haya salido o no el acta: la fuente es la transcripción


def cerrar_audio(sid, chans, keep):
    """El .wav de auditoría (si keep) mezclando `chans`, y fuera todos los canales de la sesión
    (CANALES). En modo diagnóstico no se borran: se renombran a `{sid}_mic.wav` y `_loop.wav`
    (`_micaec.wav` solo en sesiones de antes del 17/12, sin AEC ya no se genera) para medir el eco (plan-2026-10-22, E2). Sin el guion bajo adelante no
    los ve _audio_huerfano ni el barrido.
    # ponytail: el doble de disco por reunión; se borran a mano al apagar debug."""
    guardar = log.isEnabledFor(logging.DEBUG) and os.path.exists(spath(sid))
    if keep:
        try:                          # guardar el .wav nunca puede tumbar una transcripción buena
            write_mix(os.path.join(NOTAS, f"{sid}.wav"), chans)
        except Exception:
            log.exception("guardar el wav de %s", sid)
            _patch(sid, lambda s: s.update(warn=", ".join(
                x for x in (s.get("warn"), "no se pudo guardar el audio") if x)))
    for p in map(lambda w: chan_path(sid, w), CANALES):
        if not os.path.exists(p):
            continue
        try:
            if guardar:
                _replace(p, p.replace(f"_{sid}_", f"{sid}_"))
            else:
                os.remove(p)
        except OSError:               # otra corrida concurrente pudo borrarlo ya
            pass


GUARDANDO = "Guardando el audio…"


def _audio_huerfano(s):
    """Transcrita, sin nadie trabajándola, y con los canales crudos todavía en disco: el proceso
    murió entre guardar la transcripción y mezclar el .wav (22/10: se cerró el widget justo ahí,
    quedó un .wav de 0 bytes y 95 MB de canales que nadie borraba). Con stage puesto la está
    resumiendo alguien, o es un acta huérfana: esa se retoma primero y al terminar cae acá.
    La excepción es GUARDANDO con el pid muerto: murió también el que la rescataba. Solo esa:
    con cualquier stage viejo se reclamaría un acta huérfana y, al dejar el stage vacío,
    _acta_huerfana ya no la vería nunca."""
    st = s.get("stage")
    return (s.get("status") == "done" and (not st or (st == GUARDANDO and _stale(s)))
            and any(os.path.exists(chan_path(s["id"], w)) for w in CANALES))


def net_up(host="api.groq.com", port=443, timeout=2):
    """¿Volvió la red? Un TCP contra Groq: es lo único que necesitamos que conteste, y
    responde al instante (un reintento a ciegas sube el audio entero para nada)."""
    try:
        socket.create_connection((host, port), timeout).close()
        return True
    except OSError:
        return False


def retryable_sessions():
    """En error, con el audio crudo todavía en disco y sin agotar los intentos automáticos.
    El tope existe porque no todo error es de red: una key inválida falla igual siempre.
    Se filtra por _view() y no por el status crudo: una sesión que quedó en 'pending' porque se
    cerró la app en medio de la transcripción ahí se ve como error, y ES lo que hay que
    reintentar. Sin esto quedaba en el disco marcada 'pending' para siempre — la ventana la
    mostraba interrumpida, pero el barrido automático nunca la tocaba y había que ir a apretar
    Reintentar a mano (o no darse cuenta y perderla)."""
    for s in iter_sessions():
        if (_view(s).get("status") == "error" and (s.get("retries") or 0) < AUTO_RETRIES
                and any(os.path.exists(chan_path(s["id"], w)) for w in ("mic", "loop"))):
            yield s["id"]


def _acta_huerfana(s):
    """Transcrita, sin acta, y el proceso que la estaba resumiendo murió (se cerró el widget a
    mitad del acta). retryable_sessions no la ve: ya no está en error y los canales se borraron."""
    return (s.get("status") == "done" and not s.get("summary") and _stale(s)
            and bool(s.get("transcript") or s.get("notes")))


# P2 (10/11): Gemini da 503 por minutos y el acta caía en gpt-oss para siempre. Ahora la del
# relevo queda marcada (acta_relevo) y el barrido la rehace con Gemini solo, a estas esperas
# desde el acta o el último intento. Tres y se deja: los 20 requests por día son de todos.
# ponytail: una por barrido; con muchas marcadas y Gemini caído todo el día se gastan hasta 3
# intentos cada una. Si eso pasa, un tope por día.
REHACER = (600, 1800, 7200)
REHACIENDO = "Rehaciendo el acta con Gemini…"


def marca_relevo(c):
    """{modelo, n, t} si el acta la escribió Groq y el preferido era Gemini; si no, None.
    Con un modelo de Groq elegido a propósito, gpt-oss no es provisorio: es la elección. Otro
    Gemini de la cadena (Lite agotado, contestó el 3.5) tampoco: el acta ya es de Gemini."""
    r = getattr(c, "respondio", None)
    if r and es_de_groq(r) and not es_de_groq(getattr(c, "modelo", CHAT)):
        return {"modelo": r, "n": 0, "t": time.time()}
    return None


def _acta_mejorable(s, now=None):
    """Acta provisoria que toca rehacer. No si el usuario ya trabajó sobre ella: las acciones
    tildadas son índices de esta acta, y la minuta cita lo que dice."""
    r = s.get("acta_relevo") or {}
    n = r.get("n", 0)
    return (bool(r) and bool(s.get("summary")) and not s.get("done") and not s.get("minuta")
            and (not s.get("stage") or _stale(s)) and n < len(REHACER)
            and (now or time.time()) - r.get("t", 0) >= REHACER[n])


def rehacer_acta(sid):
    """El acta provisoria otra vez, con Gemini solo: si sigue sin poder, no se gasta Groq en
    otra de gpt-oss. Queda la provisoria y se anota el intento. -> True si salió."""
    s = load_session(sid) or {}
    try:
        c = chat_client()
        if es_de_groq(c.modelo):      # sacaron la key de Gemini: ya no hay con qué mejorarla
            _patch(sid, acta_relevo=None, stage=None)
            return False
        x = c                             # la cadena de Gemini sí, Groq al final no
        while x.relevo is not None and not es_de_groq(x.relevo.modelo):
            x = x.relevo
        x.relevo = None
        text = summarize_text(c, s.get("notes", ""), s.get("transcript", ""), None, cuando(s))
    except Exception as e:
        log.warning("acta de %s: Gemini sigue sin poder (%s)", sid, str(e)[:80])
        r = dict(s.get("acta_relevo") or {})
        r.update(n=r.get("n", 0) + 1, t=time.time())
        _patch(sid, acta_relevo=r, stage=None)
        return False
    store_summary(sid, text)          # sin relevo: borra la marca
    return True


def auto_retry(owner=None):
    """Sesiones que fallaron por red, o que quedaron a medias porque se cerró el proceso que las
    transcribía: se reintentan solas. Corre en el widget y en la ventana, así que cerrar el
    widget con transcripciones en curso no las deja paradas si la ventana sigue abierta. Los dos
    reclaman con claim(): el que llega segundo ve la sesión ya 'pending' y no arranca.
    owner: el widget, que cuenta el trabajo en su pill (jobs)."""
    while True:
        time.sleep(AUTO_RETRY)
        try:
            for sid in [s["id"] for s in iter_sessions() if _audio_huerfano(s)]:   # no pide red
                if _patch(sid, lambda s: False if not _audio_huerfano(s)
                          else s.update(pid=os.getpid(), stage=GUARDANDO)):
                    log.info("termino el audio de %s", sid)
                    try:      # write_mix salta los canales que no están
                        cerrar_audio(sid, [chan_path(sid, "mic"), chan_path(sid, "loop")],
                                     load_settings().get("keep_audio"))
                    finally:
                        set_stage(sid, "")
            sids = list(retryable_sessions())
            actas = [s["id"] for s in iter_sessions() if _acta_huerfana(s)]
            if not (sids or actas or any(_acta_mejorable(s) for s in iter_sessions()))                     or not net_up():
                continue
            for sid in [s["id"] for s in iter_sessions() if _acta_mejorable(s)][:1]:
                # una por barrido: si Gemini sigue caído, las demás esperan a la próxima
                if _patch(sid, lambda s: False if not _acta_mejorable(s)
                          else s.update(pid=os.getpid(), stage=REHACIENDO)):
                    log.info("rehago con Gemini el acta provisoria de %s", sid)
                    if rehacer_acta(sid):
                        republish(sid)
            for sid in actas:
                # se reclama como una transcripción: el otro proceso ve el pid vivo y no entra
                if _patch(sid, lambda s: False if not _acta_huerfana(s)
                          else s.update(pid=os.getpid(), stage="Resumiendo…")):
                    log.info("retomo el acta de %s", sid)
                    auto_summary(sid)
                    republish(sid)
            for sid in sids:
                if claim(sid):
                    log.info("reintento automático de %s", sid)
                    if owner:
                        owner.jobs += 1       # el pill lo cuenta igual que una recién grabada
                    try:
                        do_transcription(sid)
                    finally:
                        if owner:
                            owner.jobs -= 1   # el tick de _loop lo repinta
        except Exception:
            log.exception("reintento automático")


def auto_summary(sid):
    """Resumir es lo primero que uno quiere ver al terminar, así que no espera un clic. Va
    aparte de la transcripción: que Groq falle acá no puede tirar una transcripción buena."""
    try:
        s = load_session(sid)
        if s.get("summary") or not (s.get("transcript") or s.get("notes")):
            return set_stage(sid, "")
        log.debug("acta de %s: %d caracteres de transcripción", sid, len(s.get("transcript") or ""))
        c = chat_client()
        store_summary(sid, summarize_text(c, s.get("notes", ""), s.get("transcript", ""),
                                          lambda i, n: set_stage(sid, f"Resumiendo… {i}/{n}"),
                                          cuando(s)), marca_relevo(c))
    except Exception as e:
        log.exception("resumen automático de %s", sid)
        # queda el botón para reintentar. Sin acta tampoco hay título: se pide aparte, que es
        # lo que se hacía siempre antes de sacarlo del acta
        kw = {}
        try:
            s = load_session(sid)
            if not s.get("name"):
                kw["name"] = name_session(chat_client(), s.get("transcript"))
        except Exception:             # borrada, o sin key: el nombre no vale otro traceback
            log.warning("sin nombre para %s", sid, exc_info=True)
        _patch(sid, stage=None, sum_error=humano(e), **kw)


def store_summary(sid, text, relevo=None):
    """Guarda un acta nueva. El título que trae va a la sesión solo si no tenía nombre: el que
    puso el usuario (o una corrida anterior) no se pisa. Las acciones tildadas eran índices del
    acta vieja: con otra acta no significan nada. relevo: marca_relevo() si es provisoria."""
    title, text = split_title(text)
    temas, text = split_temas(text)
    def fn(s):
        if not s.get("name"):         # el de la ventana de la reunión, si el acta no trajo
            s["name"] = title or s.get("meeting") or ""
    return _patch(sid, fn, summary=text, temas=temas or None, stage=None, sum_error=None,
                  done=None, acta_relevo=relevo)


# ---------- la bóveda: Empresa/Proyecto/{sesiones,media,minutas,resumen,bugs} ----------
INBOX = "_Bandeja"                 # sesiones sin proyecto: mismo árbol por dentro
SUBDIRS = ("sesiones", "media", "minutas", "resumen", "bugs")


def slug(name):
    """'Reunión inicial: ADM' -> 'reunion-inicial-adm'. Para los nombres de archivo."""
    import unicodedata
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:40].strip("-") or "sin-titulo"


def clean_project(p):
    """'Empresa/Proyecto' sin lo que Windows no deja en un nombre de carpeta, sin espacios a los
    lados ni puntos al final. Dos niveles de 40 caracteres como máximo: la ruta del .json.tmp de
    una sesión no puede pasar de los 260 de Windows. '' = la Bandeja."""
    parts = [re.sub(r'[\\/:*?"<>|]', "", x).strip()[:40].rstrip(". ")
             for x in (p or "").split("/")]
    return "/".join([x for x in parts if x and x != INBOX][:2])


def list_projects():
    """'Empresa/Proyecto' (o 'Empresa' a secas) de las carpetas con sesiones/, el último tocado
    primero. La Bandeja no: es la ausencia de proyecto."""
    out = []
    if os.path.isdir(LIB):
        for co in os.listdir(LIB):
            dco = os.path.join(LIB, co)
            if co.startswith(".") or co == INBOX or not os.path.isdir(dco):
                continue
            for rel, d in [(co, dco)] + [(f"{co}/{p}", os.path.join(dco, p)) for p in os.listdir(dco)
                                         if p not in SUBDIRS and not p.startswith(".")]:
                if os.path.isdir(os.path.join(d, "sesiones")):
                    out.append((os.path.getmtime(d), rel))
    return [p for _, p in sorted(out, reverse=True)]


def active_project():
    """Donde caen las sesiones nuevas: se elige en la bandeja ANTES de grabar ('' = Bandeja)."""
    return load_settings().get("active_project") or ""


def set_active_project(p):
    st = load_settings()
    st["active_project"] = clean_project(p)
    save_settings(st)


def _seg_at(segs, offset):
    """Id del último segmento que empezó antes del evento, o None."""
    if offset is None or not segs:
        return None
    i = bisect_right([g["start"] for g in segs], offset)
    return segs[i - 1]["id"] if i else None


def _next_code(d):
    nums = [int(m.group(1)) for f in os.listdir(os.path.join(d, "sesiones"))
            if (m := re.match(r"S(\d+)_", f))]
    return f"S{max(nums, default=0) + 1:03d}"


def _prune(d):
    """Si al proyecto no le queda ni un archivo, se borra entero (y la empresa si se quedó sin
    proyectos). Con algo adentro no se toca: resumen/ y bugs/ vacíos son parte del árbol."""
    if not os.path.isdir(d) or any(f for _, _, f in os.walk(d)):
        return
    import shutil
    shutil.rmtree(d, ignore_errors=True)
    parent = os.path.dirname(d)
    if os.path.abspath(parent) != os.path.abspath(LIB) and os.path.isdir(parent) \
            and not os.listdir(parent):
        os.rmdir(parent)


def _segments_of(s):
    """Los segmentos, o (sesiones de antes del 3a) los turnos haciendo de segmentos."""
    return s.get("segments") or [{"id": i, "start": x.get("t", 0), "end": x.get("t", 0),
                                  "speaker": x.get("who", ""), "text": x.get("text", "")}
                                 for i, x in enumerate(s.get("turns") or [])]


def _source_paths(rel, code, base):
    d = os.path.join(LIB, rel)
    return (os.path.join(d, "sesiones", base + ".json"), os.path.join(d, "minutas", base + ".md"),
            os.path.join(d, "media", code))


def publish(sid):
    """Publica la sesión en LIB/<proyecto o _Bandeja>/: la fuente original
    sesiones/S###_<fecha>_<slug>.json (transcripción, notas, eventos; nada generado por IA), las
    capturas en media/S###/ y la minuta en minutas/. Se llama al terminar el acta y cada vez que
    cambia algo que se publica (nombre, proyecto, notas, minuta, hablantes). Mover o renombrar
    mueve los archivos; al cambiar de proyecto cambia el código. Todo bajo el mutex de _patch:
    dos procesos calculando «el máximo S### más uno» a la vez sacarían el mismo código.
    -> la sesión interna actualizada, o None si no hay nada que publicar."""
    with _patch_lock(), timed(f"publicar {sid}"):
        if not os.path.exists(spath(sid)):
            return None
        s = load_session(sid)
        if s.get("status") != "done":
            return None                       # sin transcripción no hay fuente
        rel = clean_project(s.get("project")) or INBOX
        d = os.path.join(LIB, rel)
        for x in SUBDIRS:
            os.makedirs(os.path.join(d, x), exist_ok=True)
        old = s.get("lib") or {}
        code = old["code"] if old.get("dir") == rel and old.get("code") else _next_code(d)
        base = f"{code}_{s.get('date') or ''}_{slug(s.get('name'))}"
        src, md, media = _source_paths(rel, code, base)
        if old.get("base") and (old["dir"], old["base"]) != (rel, base):   # renombrar o mover
            osrc, omd, _ = _source_paths(old["dir"], old["code"], old["base"])
            for a, b in ((osrc, src), (omd, md)):
                if os.path.exists(a):
                    _replace(a, b)
        # capturas: de donde estén (.app/ o la carpeta vieja) a media/S###/captura-NNN.webp.
        # Las ya publicadas como .png se quedan .png: el resumen del proyecto las cita así
        segs = _segments_of(s)
        caps = [e for e in s.get("events") or [] if e.get("type") == "capture" and e.get("file")]
        if caps:                              # sin capturas no hay carpeta media/S###
            os.makedirs(media, exist_ok=True)
        for n, e in enumerate(caps, 1):
            cur = lib_path(e["file"])
            nueva = e["file"].startswith(".app/") and cur.endswith(".png")
            dst = os.path.join(media, f"captura-{n:03d}" +
                               (".webp" if nueva else os.path.splitext(cur)[1] or ".png"))
            if os.path.abspath(cur) != os.path.abspath(dst) and os.path.exists(cur):
                if not (nueva and to_webp(cur, dst)):
                    if nueva:                 # no se pudo convertir: se publica el .png
                        dst = os.path.splitext(dst)[0] + ".png"
                    _replace(cur, dst)
            if os.path.exists(dst):
                e["file"] = os.path.relpath(dst, LIB).replace("\\", "/")
        if caps:
            with open(os.path.join(media, "capturas.json"), "w", encoding="utf-8") as f:
                json.dump([dict({"file": os.path.basename(e["file"]), "session_id": code,
                                 "event_id": e["id"]},
                                **({"description": e["ocr"][:300]} if e.get("ocr") else {}))
                           for e in caps], f, ensure_ascii=False, indent=1)
        if old.get("dir") and old["dir"] != rel:          # se movió de proyecto
            om = _source_paths(old["dir"], old["code"], "")[2]
            for p in (os.path.join(om, "capturas.json"), om):
                try:
                    os.remove(p) if p.endswith(".json") else os.rmdir(p)
                except OSError:
                    pass
            _prune(os.path.join(LIB, old["dir"]))
        if old.get("code") and old["code"] != code and s.get("minuta"):
            # «Sesión: S001» y «S001/E003» son de esta sesión (el código es único en su
            # proyecto): con el viejo, la minuta citaba un código que ya no es el suyo
            s["minuta"] = re.sub(rf"\b{old['code']}\b", code, s["minuta"])
        # Los archivos ya se movieron: el estado interno lo sabe YA. Si escribir la fuente falla,
        # la próxima publicación sigue desde acá en vez de sacar otro código y dejar huérfanos.
        s["lib"] = {"dir": rel, "code": code, "base": base}
        store_session(s)
        # la fuente: inmutable en lo que transcribió Whisper
        pub = {"id": code, "app_id": sid, "date": s.get("date"),
               "start_time": session_start(sid).astimezone().isoformat(timespec="seconds"),
               "duration": s.get("dur"), "description": s.get("name") or "",
               "tags": s.get("tags") or [],
               "transcription": {**(s.get("asr") or ASR), "text": s.get("transcript") or "",
                                 "segments": segs},
               "notes": s.get("notes") or "",
               "events": [dict(e, segment_id=_seg_at(segs, e.get("offset")),
                               file=f"../media/{code}/{os.path.basename(e['file'])}"
                               if e.get("file") else None)
                          for e in s.get("events") or []]}
        if os.path.exists(src):
            try:
                prev = load_json(src)["transcription"]
                who = {g["id"]: g.get("speaker") for g in segs}
                renames = set()
                for g in prev.get("segments") or []:   # el hablante es una etiqueta del usuario
                    nuevo = who.get(g["id"], g.get("speaker"))
                    if g.get("speaker") and nuevo and nuevo != g["speaker"]:
                        renames.add((g["speaker"], nuevo))
                    g["speaker"] = nuevo
                # y en el texto: si no, la fuente decía «Los demás: hola» con el segmento en
                # «Acme», y otra instalación que la importa le pasaba al modelo el nombre viejo
                for a, b in renames:
                    prev["text"] = relabel(prev.get("text") or "", a, b)
                pub["transcription"] = prev
            except Exception:
                log.warning("fuente ilegible, se reescribe: %s", src, exc_info=True)
        tmp = src + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(pub, f, ensure_ascii=False, indent=1)
        _replace(tmp, src)
        if s.get("minuta"):
            with open(md, "w", encoding="utf-8") as f:
                f.write(minuta_md(s, code))
        return s


def relabel(text, old, new):
    """El hablante `old` pasa a `new` en el texto plano («Los demás: hola» -> «Acme: hola»): solo
    la etiqueta al principio de cada turno, nunca las palabras transcritas."""
    return re.sub(r"(^|\n\n)" + re.escape(old) + ": ", lambda m: m.group(1) + new + ": ", text)


def republish(sid):
    """publish() que no tumba a quien la llama: publicar es un efecto, no el trabajo pedido."""
    try:
        return publish(sid)
    except Exception:
        log.exception("publicar %s", sid)


def capturas_de(s):
    """{"S001/E003": "S001/captura-003.png"} de una sesión publicada: lo que un .md puede citar."""
    code = (s.get("lib") or {}).get("code")
    return {f"{code}/{e['id']}": f"{code}/{os.path.basename(e['file'])}"
            for e in s.get("events") or []
            if code and e.get("type") == "capture" and e.get("file")}


def con_capturas(text, files):
    """Debajo de la primera línea que cita cada captura (S001/E003), su imagen, para que Obsidian
    la muestre. La pone el código, no el modelo (que no sabe las rutas). Una vez por captura."""
    out, vistas = [], set()
    for line in sin_capturas(text).rstrip().splitlines():
        out.append(line)
        for ref in re.findall(r"\b(S\d+/E\d+)\b", line):
            if ref in files and ref not in vistas:
                vistas.add(ref)
                out.append(f"![](../media/{files[ref]})")
    return "\n".join(out) + "\n"


def sin_capturas(text):
    """El .md sin las líneas de imagen: así vuelve al modelo, que si no las copiaba y se duplicaban."""
    return re.sub(r"(?m)^!\[\]\(\.\./media/[^)]*\)\n?", "", text)


def minuta_md(s, code):
    """La minuta tal como va a minutas/: solo texto. Cita las capturas (S001/E003) pero no las
    muestra; las fotos van en el resumen del proyecto (pedido del usuario, 08/10)."""
    return sin_capturas(s.get("minuta", "")).rstrip() + "\n"


def unpublish(s):
    """Borra lo publicado de una sesión: si no, import_library la resucita al abrir la ventana."""
    lib = s.get("lib") or {}
    if not lib.get("base"):
        return
    import shutil
    src, md, media = _source_paths(lib["dir"], lib["code"], lib["base"])
    for p in (src, md):
        try:
            os.remove(p)
        except OSError:
            pass
    shutil.rmtree(media, ignore_errors=True)
    _prune(os.path.join(LIB, lib["dir"]))


def import_library():
    """Portable: sesiones publicadas (copiadas de otra instalación) que no tienen estado interno
    se vuelven a crear desde la fuente, con su minuta si está. El acta queda vacía: se pide con
    el botón (1 request); sola quemaría la cuota al importar 50 sesiones. -> cuántas importó."""
    n = 0
    for root, dirs, files in os.walk(LIB):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        if os.path.basename(root) != "sesiones":
            continue
        rel = os.path.relpath(os.path.dirname(root), LIB).replace("\\", "/")
        for f in files:
            if not f.endswith(".json"):
                continue
            try:
                src = load_json(os.path.join(root, f))
                sid = src["app_id"]
                if os.path.exists(spath(sid)):
                    continue
                code, base, tr = src["id"], f[:-5], src.get("transcription") or {}
                segs = tr.get("segments") or []
                t0 = datetime.datetime.fromisoformat(src["start_time"]) if src.get("start_time") \
                    else session_start(sid)
                md = os.path.join(LIB, rel, "minutas", base + ".md")
                s = {"id": sid, "name": src.get("description") or "", "date": src.get("date"),
                     "time": t0.strftime("%H:%M"), "dur": src.get("duration") or 0,
                     "status": "done", "transcript": tr.get("text") or "", "segments": segs,
                     "asr": {k: v for k, v in tr.items() if k not in ("text", "segments")},
                     "turns": dialog_turns([(g["start"], g.get("speaker", ""), g["text"], g["end"])
                                            for g in segs]),
                     "notes": src.get("notes") or "", "summary": "", "chat": [],
                     "tags": src.get("tags") or [], "project": "" if rel == INBOX else rel,
                     "events": [dict({k: v for k, v in e.items() if k != "segment_id"},
                                     file=f"{rel}/media/{code}/{os.path.basename(e['file'])}"
                                     if e.get("file") else None)
                                for e in src.get("events") or []],
                     "lib": {"dir": rel, "code": code, "base": base}}
                if os.path.exists(md):
                    s["minuta"] = "\n".join(x for x in open(md, encoding="utf-8").read().splitlines()
                                            if not x.startswith("![](")).strip()
                store_session(s)
                n += 1
            except Exception:
                log.warning("no se pudo importar %s", f, exc_info=True)
    return n


# ---------- servidor de medios de notas/ (solo en el proceso de la ventana) ----------
MEDIA_BASE = ""        # "http://127.0.0.1:<puerto>/<token>/" — lo pone window_main()
MIMES = {".wav": "audio/wav", ".png": "image/png", ".webp": "image/webp"}


def byte_range(header, size):
    """Cabecera Range -> (desde, hasta, es_parcial). `hasta` es inclusive, como manda HTTP.
    Un solo rango simple, que es lo único que pide un <audio> al mover la aguja; cualquier otra
    cosa (multi-rango, basura, fuera de tamaño) cae a "el archivo entero", que nunca es incorrecto."""
    m = re.match(r"bytes=(\d*)-(\d*)$", (header or "").strip())
    whole = (0, max(0, size - 1), False)
    if not m or not (m.group(1) or m.group(2)) or size <= 0:
        return whole
    a, b = m.group(1), m.group(2)
    if a:
        start = min(int(a), size - 1)
        end = min(int(b), size - 1) if b else size - 1
    else:
        start, end = max(0, size - int(b)), size - 1     # sufijo: los últimos N bytes
    if end < start:
        return whole
    return start, end, (start, end) != (0, size - 1)


def start_media_server():
    """Sirve los archivos de notas/ por HTTP para el <audio> y las capturas de la ventana.
    Hace falta uno propio: pywebview sirve ui/ con su bottle y no expone la app para colgarle una
    ruta, y un src="file:///…" lo rechaza Chromium por cross-scheme. **Range no es opcional**: sin
    él, mover la aguja obliga a bajar los ~128 MB del WAV antes de oír nada.
    Solo loopback, puerto efímero y un token aleatorio en la ruta: cualquier proceso (o cualquier
    página web) puede llegar a un puerto de 127.0.0.1, así que adivinar el puerto no alcanza.
    Sin cabeceras CORS a propósito: el <audio> reproduce igual y nadie puede leer los bytes."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import unquote
    import secrets
    token = secrets.token_urlsafe(16)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass                  # el .exe no tiene consola; lo que importa ya va al log de la app

        def _resolve(self):
            """Ruta pedida -> archivo real, o None. Solo audio e imágenes que estén dentro de
            notas/ (LIB): descarta el token que no coincide, los .., las absolutas y cualquier
            otra extensión (un settings.json o un JSON de sesión no se sirven)."""
            tok, _, rel = self.path.lstrip("/").split("?")[0].partition("/")
            if not secrets.compare_digest(tok.encode("utf-8", "replace"), token.encode()):
                return None                 # .encode: la URL puede no ser ASCII
            p = os.path.abspath(os.path.join(LIB, unquote(rel)))
            if (not in_lib(p) or os.path.splitext(p)[1].lower() not in MIMES):
                return None
            return p if os.path.isfile(p) else None

        def _serve(self, body):
            p = self._resolve()
            if not p:
                self.send_error(404)
                return
            size = os.path.getsize(p)
            start, end, partial = byte_range(self.headers.get("Range"), size)
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type",
                             MIMES.get(os.path.splitext(p)[1].lower(), "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if not body:
                return
            try:
                with open(p, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        b = f.read(min(262144, left))
                        if not b:
                            break
                        self.wfile.write(b)
                        left -= len(b)
            except OSError:
                pass              # el navegador corta la conexión en cada salto de la aguja

        def do_GET(self):
            self._serve(True)

        def do_HEAD(self):        # Chromium lo pide antes de decidir si puede hacer Range
            self._serve(False)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("servidor de medios en el puerto %d", srv.server_port)
    return f"http://127.0.0.1:{srv.server_port}/{token}/"


def lib_path(rel):
    """Ruta relativa a notas/ (con /, como va en los JSON) -> ruta del sistema."""
    return os.path.normpath(os.path.join(LIB, rel))


def in_lib(p):
    """¿p está dentro de notas/? Lo único que la ventana puede servir o abrir."""
    try:
        return os.path.commonpath([os.path.abspath(p), os.path.abspath(LIB)]) == \
            os.path.abspath(LIB)
    except ValueError:              # otra unidad
        return False


def media_url(path):
    """URL para un archivo de notas/, o "" si no hay servidor (proceso del widget) o no existe."""
    from urllib.parse import quote
    if not MEDIA_BASE or not path or not os.path.exists(path) or not in_lib(path):
        return ""
    return MEDIA_BASE + quote(os.path.relpath(path, LIB).replace("\\", "/"))


# ---------- procesos: liveness y una sola instancia de cada uno ----------
WINDOW_MUTEX = "Local\\TakeMyNotes.window"
WIDGET_MUTEX = "Local\\TakeMyNotes.widget"


@lru_cache(maxsize=1)
def _k32():
    """kernel32 con el restype de HANDLE puesto (el c_int por defecto trunca en 64 bits)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = k.OpenMutexW.restype = k.OpenProcess.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = k.ReleaseMutex.argtypes = [ctypes.c_void_p]
    k.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    return k


def _pid_alive(pid):
    # ponytail: Windows recicla PIDs, así que un PID reusado se ve "vivo". Solo afecta al
    # aviso de sesión interrumpida (se vería "transcribiendo…" de más), no a la ventana única.
    k = _k32()
    h = k.OpenProcess(0x1000, False, pid)                 # PROCESS_QUERY_LIMITED_INFORMATION
    if h:
        k.CloseHandle(h)
    return bool(h)


def lock_held(name=WINDOW_MUTEX):
    """¿Hay un proceso vivo con este mutex (la ventana, el widget)? Basta con poder abrirlo."""
    k = _k32()
    h = k.OpenMutexW(0x00100000, False, name)             # SYNCHRONIZE
    if h:
        k.CloseHandle(h)
    return bool(h)


def take_lock(name=WINDOW_MUTEX):
    """Mutex nombrado en vez de un lockfile con PID: el SO destruye el objeto al morir el
    proceso, así que no existen locks huérfanos. Devuelve el handle, o None si ya hay uno."""
    k = _k32()
    h = k.CreateMutexW(None, True, name)
    if h and ctypes.get_last_error() == 183:              # ERROR_ALREADY_EXISTS
        k.CloseHandle(h)
        return None
    return h


def _app_windows(classes=("WindowsForms",)):
    """hwnds de la app en OTROS procesos, por clase de ventana. Por defecto la ventana grande. El título no alcanza para identificarla: el widget se llama
    igual, y una ventana del Explorador abierta en esta carpeta también (se llevaba el foco).
    Se pide además que sea WinForms, que es lo que monta pywebview con WebView2 — el widget es
    TkTopLevel y el Explorador CabinetWClass. Si algún día cambia el backend, el ⤡ deja de
    traerla al frente pero no rompe nada más."""
    u = ctypes.windll.user32
    me, found = os.getpid(), []

    def name_of(fn, hwnd):
        b = ctypes.create_unicode_buffer(256)
        fn(hwnd, b, 256)
        return b.value.strip()

    def cb(hwnd, _):
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if (pid.value != me and u.IsWindowVisible(hwnd)
                and name_of(u.GetWindowTextW, hwnd) == "TakeMyNotes"
                and name_of(u.GetClassNameW, hwnd).startswith(classes)):
            found.append(hwnd)
        return True

    u.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(cb), 0)
    return found


def _other_window():
    found = _app_windows()
    return found[0] if found else None


def quit_all(wait=15):
    """Cierra el widget y la ventana como si se apretara su ✕: lo usan el acceso «Cerrar
    TakeMyNotes» del menú Inicio y el instalador antes de reemplazar el .exe. WM_CLOSE y no matar
    el proceso: el widget pregunta si está grabando o transcribiendo, igual que con su ✕.
    Espera a que los dos mutex se suelten (el SO los suelta al morir cada proceso)."""
    u = ctypes.windll.user32
    for h in _app_windows(("WindowsForms", "TkTopLevel")):
        u.PostMessageW(h, 0x0010, 0, 0)                             # WM_CLOSE
    t = time.time() + wait
    while time.time() < t and (lock_held(WINDOW_MUTEX) or lock_held(WIDGET_MUTEX)):
        time.sleep(0.2)
    return not (lock_held(WINDOW_MUTEX) or lock_held(WIDGET_MUTEX))


def focus_window():
    """Trae al frente la ventana ya abierta. Sin esto, ⤡ y ⚙ no hacían NADA cuando la
    ventana existía pero estaba detrás de otra: launch_window() salía temprano y listo."""
    h = _other_window()
    if not h:
        return False
    u = ctypes.windll.user32
    u.ShowWindow(h, 9)                                              # SW_RESTORE
    u.SetForegroundWindow(h)                                        # permitido: el clic nos dio foco
    return True


def set_action(a):
    """Deja una acción para la ventana (mismo canal que todo: un archivo)."""
    with open(ACTION, "w", encoding="utf-8") as f:
        f.write(a)


def take_action():
    """La consume quien la lee. Si la ventana ya estaba abierta la ve en el próximo poll."""
    try:
        with open(ACTION, encoding="utf-8") as f:
            a = f.read().strip()
        os.remove(ACTION)
        return a
    except OSError:
        return ""


def launch(*args):
    """Arranca otro proceso de la app: la ventana grande, o el widget de vuelta."""
    cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    subprocess.Popen(cmd + list(args), creationflags=0x08000000)     # CREATE_NO_WINDOW


def launch_window(action=""):
    if action:
        set_action(action)
    if lock_held():
        focus_window()
        return
    launch("--window")


def startup_lnk():
    """El acceso de la carpeta Inicio: el mismo que crea el instalador ({userstartup})."""
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu",
                        "Programs", "Startup", "TakeMyNotes.lnk")


def make_lnk(*where):
    """Accesos directos a la app en carpetas especiales de Windows ('Desktop', 'Startup'): el
    Escritorio puede estar en OneDrive, por eso GetFolderPath. PowerShell + WScript.Shell: sin
    dependencias."""
    q = lambda s: s.replace("'", "''")
    args = "" if getattr(sys, "frozen", False) else f'"{os.path.abspath(__file__)}"'
    ps = "$w=New-Object -COM WScript.Shell;" + "".join(
        f"$s=$w.CreateShortcut([Environment]::GetFolderPath('{d}')+'\\TakeMyNotes.lnk');"
        f"$s.TargetPath='{q(sys.executable)}';$s.Arguments='{q(args)}';"
        f"$s.WorkingDirectory='{q(BASE)}';$s.Save();" for d in where)
    subprocess.run(["powershell", "-NoProfile", "-c", ps], creationflags=0x08000000, timeout=60)


def portable_first_run():
    """El instalador ofrece los accesos del Escritorio y de Inicio; el portable los crea solo la
    primera vez. Portable = sin unins000.exe al lado. La marca va en settings.json: el .lnk no
    sirve, porque si lo quitas en Configuración volvería a aparecer al arrancar."""
    st = load_settings()
    if (not getattr(sys, "frozen", False) or st.get("portable_lnk")
            or os.path.exists(os.path.join(BASE, "unins000.exe"))):
        return
    try:
        make_lnk("Desktop", "Startup")
    except Exception:
        log.warning("no se pudieron crear los accesos directos", exc_info=True)
    st["portable_lnk"] = True
    save_settings(st)


# ---------- WIDGET nativo (Tkinter, transparente) ----------
KEYCOLOR = "#0b0c0e"   # color-llave: se vuelve transparente
LIGHT = {"pill": "#f5f5f7", "edge": "#d2d2d7", "ink": "#1d1d1f", "dim": "#7a7a7a",
         "icon": "#333333", "warn": "#b46b00"}
DARK = {"pill": "#000000", "edge": "#2e2e2e", "ink": "#f5f5f7", "dim": "#a1a1a6",
        "icon": "#e5e5ea", "warn": "#ff9f0a"}
NOSIGNAL = 60             # s grabando sin voz en un canal desde el arranque => avisar en vivo
HOTKEY = (0x0002 | 0x0004 | 0x4000, ord("R"))   # Ctrl+Shift+R (MOD_CONTROL|SHIFT|NOREPEAT)
HOTKEY_ASK = (0x0002 | 0x0001 | 0x4000, ord("P"))  # Ctrl+Alt+P: pregunta en vivo (5.5). Ctrl+Shift+P
#                                                 no: es la paleta de VS Code y la ventana privada
TIPS = {"rec": "Grabar / detener (Ctrl+Shift+R)", "mic": "Cortar mi micrófono",
        "shot": "Captura de pantalla", "pause": "Pausar", "note": "Notas de la sesión",
        "ask": "Preguntar sobre lo que se dijo (Ctrl+Alt+P)",
        "gear": "Configuración", "expand": "Abrir la ventana", "quit": "Cerrar",
        "lvl": "Nivel: micrófono · audio de la PC"}


EDGES = ("top", "bottom", "left", "right")   # dónde va el notch (settings.json: "edge")


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


def monitor_rects(x=0, y=0):
    """(monitor, trabajo) del monitor más cercano a (x, y), cada uno (izq, arriba, der, abajo).
    El trabajo es sin la barra de tareas: abajo, el notch se apoya encima y no la tapa.
    (0, 0) es siempre el principal."""
    u, mi = ctypes.windll.user32, _MONITORINFO()
    mi.cbSize = ctypes.sizeof(mi)
    hm = u.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2)     # MONITOR_DEFAULTTONEAREST
    u.GetMonitorInfoW(hm, ctypes.byref(mi))
    m, w = mi.rcMonitor, mi.rcWork
    return (m.left, m.top, m.right, m.bottom), (w.left, w.top, w.right, w.bottom)


def screen_area(x=0, y=0):
    """El área donde va el notch, en el monitor de (x, y): la de trabajo (sin la barra de
    tareas), salvo que la app de adelante esté en pantalla completa EN ESE monitor. Ahí la
    barra no se ve y el notch quedaba flotando a su altura, tapando el video o la
    presentación: se apoya en el borde real de la pantalla."""
    u = ctypes.windll.user32
    (ml, mt, mr, mb), work = monitor_rects(x, y)
    h = u.GetForegroundWindow()
    if h:
        cls = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(h, cls, 64)
        r = wintypes.RECT()
        # el escritorio (Progman/WorkerW) también mide la pantalla entera y no es pantalla completa
        if (cls.value not in ("Progman", "WorkerW", "Shell_TrayWnd", "TkTopLevel")
                and u.GetWindowRect(h, ctypes.byref(r))
                and r.left <= ml and r.top <= mt and r.right >= mr and r.bottom >= mb):
            return ml, mt, mr, mb
    return work


WDA_EXCLUDEFROMCAPTURE = 0x11


def hide_from_capture(win):
    """Que la ventana no salga al compartir pantalla ni en grabaciones (Windows 10 2004+). Se
    ve igual en el monitor propio. El HWND real del toplevel es el padre del que da Tk."""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        if not ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
            log.warning("SetWindowDisplayAffinity falló: el widget se ve al compartir pantalla")
    except Exception:
        log.warning("no se pudo ocultar de capturas", exc_info=True)


def in_pill(x, y, w, h, r):
    """¿(x, y) cae dentro del pill redondeado? Lo usa selftest para verificar que ningún halo de
    botón se salga por una esquina: el ✕ apretado se salía 2 px y se veía como un mordisco.
    Es un notch: plano arriba (las esquinas de arriba quedan en y<0, fuera de la ventana)."""
    x1, y1, x2, y2 = 0, -r, w, h - 1
    cx, cy = min(max(x, x1 + r), x2 - r), min(max(y, y1 + r), y2 - r)
    if cx != x and cy != y:                  # zona de esquina: distancia al centro del arco
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    return x1 <= x <= x2 and y1 <= y <= y2


def shade(color, f):
    """Aclara (f>1) u oscurece (f<1) un #rrggbb. Para el feedback de presionado: en tema
    oscuro hay que aclarar, oscurecer un icono ya oscuro no se ve."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "#%02x%02x%02x" % tuple(min(255, int(v * f)) for v in (r, g, b))


def dark_mode(theme):
    """'auto' se lo pregunta a Windows (AppsUseLightTheme); claro si el registro no contesta."""
    if theme in ("dark", "light"):
        return theme == "dark"
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return not winreg.QueryValueEx(k, "AppsUseLightTheme")[0]
    except OSError:
        return False


@lru_cache(maxsize=256)
def widget_icon(name, color, size=24, dpi_scale=1.0):
    """Los íconos del widget (17/12, hechos con Codex): trazo redondeado de 1,7 px sobre una
    grilla de 24, dibujados a 4× con Pillow y reducidos con LANCZOS. El Canvas de Tk no suaviza
    óvalos ni líneas, y los glifos ✎ ⚙ ⤡ ✕ dependían de la fuente: por eso se veían toscos.
    Tk trabaja en píxeles lógicos; Windows escala el widget según los DPI del monitor."""
    from PIL import Image, ImageDraw
    import math
    n = max(1, round(size * dpi_scale))
    k = n * 4 / 24
    im = Image.new("RGBA", (n*4, n*4))
    d = ImageDraw.Draw(im)
    w = max(1, round(1.7*k))

    def line(points):
        pts = [(round(x*k), round(y*k)) for x, y in points]
        d.line(pts, fill=color, width=w, joint="curve")
        for x, y in pts:
            d.ellipse((x-w/2, y-w/2, x+w/2, y+w/2), fill=color)

    def arc(box, start=0, end=360):
        a, b, c, e = box
        line([((a+c)/2+(c-a)/2*math.cos(math.radians(t)),
               (b+e)/2+(e-b)/2*math.sin(math.radians(t)))
              for t in range(start, end+1, 5)])

    def rect(box, radius=2, fill=None, ink=color):
        d.rounded_rectangle(tuple(round(v*k) for v in box), radius=round(radius*k),
                            fill=fill, outline=ink, width=w)

    if name in ("mic", "mic_off"):
        rect((9, 3, 15, 14), 3)
        arc((6, 7, 18, 18), 0, 180)
        line([(12, 18), (12, 21)]); line([(9, 21), (15, 21)])
        if name == "mic_off":
            line([(3, 21), (21, 3)])
    elif name == "shot":
        line([(4, 8), (8, 8), (10, 5), (14, 5), (16, 8), (20, 8),
              (21, 9), (21, 19), (20, 20), (4, 20), (3, 19), (3, 9), (4, 8)])
        arc((8, 10, 16, 18))
    elif name == "pause":
        rect((6, 5, 9, 19), 1, color); rect((15, 5, 18, 19), 1, color)
    elif name == "play":
        line([(8, 5), (19, 12), (8, 19), (8, 5)])
    elif name == "ask":                   # globo de diálogo con un «?»
        rect((3, 4, 21, 17), 4)
        line([(8, 17), (7, 21), (12, 17)])
        line([(10, 9), (10.6, 7.6), (12, 7.1), (13.4, 7.6), (14, 9), (12, 11), (12, 12.4)])
        line([(12, 14.6), (12, 14.7)])
    elif name == "note":
        line([(14, 4), (5, 4), (4, 5), (4, 19), (5, 20), (19, 20), (20, 19), (20, 14)])
        line([(10, 14), (11, 10), (18, 3), (21, 6), (14, 13), (10, 14)])
    elif name == "gear":
        pts = []
        for i in range(48):
            a = math.radians(i*7.5)
            r = 9 if i % 8 in (0, 1, 6, 7) else 7
            pts.append((12+r*math.cos(a), 12+r*math.sin(a)))
        line(pts+[pts[0]]); arc((9, 9, 15, 15))
    elif name == "expand":
        for v in (-1, 1):
            line([(12+3*v, 12+9*v), (12+9*v, 12+9*v), (12+9*v, 12+3*v)])
            line([(12+2*v, 12+2*v), (12+9*v, 12+9*v)])
    elif name == "quit":
        line([(6, 6), (18, 18)]); line([(18, 6), (6, 18)])
    elif name in ("record", "stop"):
        d.ellipse((0, 0, n*4-1, n*4-1), fill=color)
        if name == "stop":
            rect((8, 8, 16, 16), 1, "white", "white")
        else:
            d.ellipse(tuple(round(v*k) for v in (8, 8, 16, 16)), fill="white")
    else:
        raise ValueError(f"Unknown widget icon: {name}")
    return im.resize((n, n), Image.Resampling.LANCZOS)


class Widget:
    """Pill flotante. Distribución fija a propósito: los botones de sesión (micro, cámara, pausa)
    se dibujan SIEMPRE y solo se apagan cuando no se está grabando. Antes aparecían y
    desaparecían, y el pill quedaba con un hueco de 78 px que se veía disparejo."""
    W, H, R = 426, 54, 20               # R: radio de las esquinas de abajo, lo usa in_pill()
    EAR = 12                            # radio de la oreja cóncava a cada lado, fuera del cuerpo
    TAB_W, TAB_H = 79, 10               # plegado: la pestañita (codenotch: #rest)
    ANIM = 360                          # ms del plegado/desplegado
    PEEK = 2500                         # ms que queda abierto solo cuando hay algo nuevo
    FOLD_DELAY = 700                    # ms sin el mouse encima antes de plegarse

    NEEDS_REC = ("mic", "shot", "pause", "ask")    # inertes sin grabación en curso (ver _hit)
    # x de cada control. Un solo sitio: el dibujo y los tests salen de acá, y selftest verifica
    # que ningún halo se pise con otro ni se salga del pill redondeado.
    GRIP, DOT, CLOCK = 18, 34, 46
    LVL = 116                           # barritas de nivel (micro, PC), a la derecha del reloj
    MIC, SHOT, PAUSE, ASK = 162, 188, 214, 240   # controles de la sesión. ASK (17/12, P7): el
                                        # Ctrl+Alt+P sin acordarse del atajo; el pill creció 26 px
    SEP = 260                           # separador, centrado entre los dos grupos de halos
    NOTE, GEAR, EXPAND = 280, 306, 332  # controles de la app
    REC, QUIT = 366, 402
    HALO, RECR = 13, 15                 # radios: halo de un botón chico, y el círculo de grabar
    # En los lados el notch es vertical (54 de ancho): los controles van en columna en las
    # mismas posiciones, pero el reloj, las barritas y el estado se apilan en vez de ir en fila.
    VCLOCK, VLVL, VSUB = 52, 66, 78

    def __init__(self):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title("TakeMyNotes")
        self.root.protocol("WM_DELETE_WINDOW", lambda: self._quit())   # WM_CLOSE de quit_all
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", KEYCOLOR)
        self.root.config(bg=KEYCOLOR)
        # La ventana es SIEMPRE del tamaño abierto (más las orejas): plegado solo cambia lo
        # dibujado, y el color-llave es click-through. Tamaño y lugar los pone _place().
        self.c = tk.Canvas(self.root, bg=KEYCOLOR, highlightthickness=0)
        self.c.pack()
        self.edge = None              # borde de la pantalla: lo lee _read_theme de settings.json
        self._area, self._ticks = None, 0
        self._open = 0.0              # 0 plegado … 1 abierto (fracción, para la animación)
        self._anim = None             # job de after() de la animación en curso
        self._fold_job = None         # job de after() que va a plegar
        self._pinned = False          # clic derecho: no se pliega («Keep open» de codenotch)
        self._news = None             # lo último que hubo que mostrar: si cambia, _peek()
        self.recording = False
        self.rec = self.rec_id = None
        self._ndev = 0                # dispositivos de audio ya vistos (ver _dev_change)
        self.t0 = 0
        self.pause_t0 = 0             # instante en que se pausó (0 = grabando normal)
        self.events = []              # capturas de la grabación en curso, con su momento
        self.jobs = 0                 # transcripciones en curso o en cola en este proceso
        self._dragging = False        # arrastrando: no se repinta (ver _loop)
        self.label = self.idle = ""
        self.notes_win = self.notes_box = None
        self._st_mtime = -1           # mtime de settings.json: -1 fuerza leer el tema al arrancar
        self._pal = LIGHT
        self._shown = None            # lo último dibujado, para repintar solo si cambió
        self._pressed = None          # tag apretado: se dibuja hundido hasta que suelten
        self._hot = False             # se apretó el atajo global (lo levanta otro hilo)
        self._hot_ask = False         # Ctrl+Alt+P: abrir «Pregunta…» (5.5)
        self.live = None              # LiveTranscript de la grabación en curso
        self.ask_win = self.ask_box = self.ask_out = None
        self._ask_reply = None        # la respuesta que dejó el hilo; la escribe _loop
        self._tray_ask = None         # pedido del icono de la bandeja (lo deja su hilo)
        self._tray_rec = None         # recording que muestra el menú de la bandeja (ver _loop)
        self._active = None           # proyecto activo (settings.json), lo lee _read_theme
        self.rec_project = ""         # el proyecto activo cuando se apretó grabar
        self.mon = None               # Recorder sin WAV que escucha sin grabar (ver _monitor)
        self._ask_on = True           # «Avisarme si detecto una reunión sin grabar»
        self._hist = __import__("collections").deque()   # (t, voz micro, voz PC) del monitor
        self._asked = 0               # cuándo se preguntó «¿grabo?» por última vez
        self._screen = False          # «Leer la pantalla de la reunión» (settings.json)
        self._ticks = 0
        self._meeting = None          # la reunión abierta que ya se vio (para avisar una vez)
        self.rec_meeting = ""         # nombre de la reunión que se estaba grabando
        self.rec_people = __import__("collections").Counter()   # nombre -> muestras donde salió
        self.rec_samples = 0
        self._sampling = False
        self._probed = False          # ya se corrió la sonda de UIA en esta grabación (5.0)
        self.rec_speakers = []        # [(offset, nombre)] cada vez que cambia quién habla (5.3)
        self._tip = self._tip_tag = self._tip_job = None
        self._hov, self._hover_k, self._hover_job = None, 0, None   # animación al pasar el mouse
        self._read_theme()
        self._draw()
        hide_from_capture(self.root)
        self._btn("rec", self.toggle)
        self._btn("pause", self._pause)
        self._btn("mic", self._mute)
        self._btn("shot", self._shot)
        self._btn("keep", self._keep)
        self._btn("ask", self._open_ask)
        self._btn("note", self._open_notes)
        self._btn("gear", lambda: launch_window("settings"))
        self._btn("expand", launch_window)
        self._btn("quit", self._quit)
        for t in ("drag", "pill"):
            self.c.tag_bind(t, "<ButtonPress-1>", self._press)
            self.c.tag_bind(t, "<B1-Motion>", self._move)
            self.c.tag_bind(t, "<Button-3>", self._pin)
        self.root.bind("<ButtonRelease-1>", self._drop)
        self.c.bind("<Motion>", self._motion)
        self.c.bind("<Enter>", lambda e: self._unfold())
        self.c.bind("<Leave>", lambda e: (self._set_tip(None), self._set_hover(None)))
        threading.Thread(target=auto_retry, args=(self,), daemon=True).start()
        threading.Thread(target=self._hotkey, daemon=True).start()
        self.tray = self._tray()
        if self.tray:
            threading.Thread(target=self.tray.run, daemon=True).start()
        # soundcard tarda ~1 s en importarse: dentro de _cap ese segundo faltaría al principio
        # del WAV de la primera grabación y los minutos quedarían corridos
        threading.Thread(target=lambda: __import__("soundcard"), daemon=True).start()
        self._loop()                  # el primer tick hace _peek(): se ve que arrancó
        self._hover()

    # --- atajo global ---
    def _hotkey(self):
        """Ctrl+Shift+R graba/detiene desde cualquier app. RegisterHotKey manda WM_HOTKEY a la
        cola del hilo que lo registró, y el mainloop de Tk la descartaría: por eso un hilo propio
        con su bucle de mensajes, que solo levanta un flag; _loop lo atiende en el hilo de Tk.
        # ponytail: atajo fijo. Si otra app lo tiene tomado, no hay atajo (queda en el log);
        # hacerlo configurable cuando alguien lo pida."""
        u = ctypes.windll.user32
        ok = [u.RegisterHotKey(None, i, *k) for i, k in ((1, HOTKEY), (2, HOTKEY_ASK))]
        for k, bien in zip(("Ctrl+Shift+R", "Ctrl+Alt+P"), ok):
            if not bien:
                log.warning("el atajo global %s ya lo usa otra app", k)
        if not any(ok):
            return
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:                           # WM_HOTKEY; wParam = cuál
                if msg.wParam == 2:
                    self._hot_ask = True
                else:
                    self._hot = True

    # --- bandeja ---
    def _tray(self):
        """Icono en la bandeja: el widget no tiene botón en la barra de tareas (overrideredirect)
        y sin esto no hay de dónde abrirlo si se escondió. Los clics llegan en el hilo de pystray:
        solo dejan un pedido, lo atiende _loop."""
        try:
            import pystray
            from PIL import Image
        except Exception:
            log.warning("sin icono en la bandeja", exc_info=True)
            return None
        ask = lambda a: (lambda *_: setattr(self, "_tray_ask", a))
        projs = lambda: [pystray.MenuItem(p or "Bandeja", ask(("proj", p)), radio=True,
                                          checked=lambda _, p=p: self._active == p)
                         for p in [""] + list_projects()[:8]]
        menu = pystray.Menu(
            pystray.MenuItem("Mostrar / ocultar", ask("vis"), default=True),   # clic izquierdo
            pystray.MenuItem(lambda _: "Detener" if self.recording else "Grabar", ask("rec")),
            # se elige ANTES de grabar; cambiarlo a mitad no mueve la sesión en curso
            pystray.MenuItem("Proyecto activo", pystray.Menu(projs)),
            pystray.MenuItem("Preguntar… (Ctrl+Alt+P)", ask("ask")),
            pystray.MenuItem("Abrir sesiones", lambda *_: launch_window()),
            pystray.MenuItem("Salir", ask("quit")))
        return pystray.Icon("TakeMyNotes", Image.open(res("ui/icon.ico")), "TakeMyNotes", menu)

    def _tray_tick(self):
        """Atiende el pedido de la bandeja, y le avisa si cambió grabar/detener: pystray arma el
        menú una vez y lo guarda, así que el texto no se entera solo (el atajo, el botón)."""
        a, self._tray_ask = self._tray_ask, None
        if a == "vis":
            self.root.withdraw() if self.root.winfo_viewable() else self._show()
        elif a == "rec":
            self.toggle()
        elif a == "ask":
            self._open_ask()
        elif a == "quit":
            self._quit()
        elif isinstance(a, tuple) and a[0] == "proj":
            set_active_project(a[1])
            self._active = a[1]
            if self.tray:
                self.tray.update_menu()   # pystray guarda el menú armado: la marca no se mueve sola
        if self.tray and self._tray_rec != self.recording:
            self._tray_rec = self.recording
            self.tray.title = (f"TakeMyNotes · grabando · {self.rec_project or 'Bandeja'}"
                               if self.recording else "TakeMyNotes")
            self.tray.update_menu()       # también trae los proyectos nuevos

    # --- «¿grabo?» (punto 9b) ---
    def _monitor(self, on):
        """Escucha sin grabar para avisar si hay una reunión. Reusa Recorder sin WAV: hereda el
        seguir al dispositivo por defecto. Mientras se graba no: ahí manda el de la sesión. El
        micro queda abierto (Windows muestra «micrófono en uso»): por eso se puede apagar."""
        if on and not self.mon:
            self.mon = Recorder(None, None)
            self.mon.start()
            self._hist.clear()
        elif not on and self.mon:
            self.mon.stop_evt.set()       # sin join: no trabar el clic de grabar
            self.mon = None

    def _screen_tick(self):
        """Cada 5 s, con la opción de leer la pantalla: si se abrió una reunión y no se está
        grabando, el «¿grabo?» sale apenas empieza, sin esperar 20 s de voz (F4.1)."""
        self._ticks += 1
        if not self._screen or self._ticks % 10:
            return
        m = meeting_now()
        # 5.1: el nombre se sigue mirando mientras se graba. Teams arranca en la antesala
        # («Unión a la reunión») y el nombre real llega al entrar
        if m and self.recording and m[1] and (not generic_meeting(m[1])
                                             or generic_meeting(self.rec_meeting)):
            self.rec_meeting = m[1]
        if m and self.recording and not self._probed and self._elapsed() >= 60 \
                and log.isEnabledFor(logging.DEBUG):
            self._probed = True                # 5.0: una sonda de UIA por grabación
            threading.Thread(target=uia_probe, args=(m[0],), daemon=True).start()
        if m and self.recording and self._ticks % 120 == 0 and not self._sampling:
            self._sampling = True             # una muestra de quiénes están cada 60 s (F4.4)
            threading.Thread(target=self._people, args=(m[0],), daemon=True).start()
        if m and not self._meeting and not self.recording \
                and time.time() - self._asked > ASK_AGAIN:
            self._asked = time.time()
            self._flash(ASK_MSG, 8000)
            if self.tray:
                self.tray.title = "TakeMyNotes · ¿grabo? · " + (m[1] or "reunión")
        if (m and m[1]) != (self._meeting and self._meeting[1]):
            log.debug("reunión en pantalla: %r", m[1] if m else None)
        self._meeting = m

    def _people(self, hwnd):
        """OCR de la ventana de la reunión: los nombres de los mosaicos. La imagen se borra al
        leerla; queda solo el texto. En un hilo: el OCR tarda ~2 s."""
        p = os.path.join(NOTAS, f"_people_{os.getpid()}.png")
        try:
            # Meet: los nombres por UIA, exactos y sin captura. Zoom y Teams no los exponen
            # (23/10): OCR. Si UIA no trae ninguno (Meet cambió), también OCR.
            gente = set(names_in(uia_texts(hwnd))) if title_of(hwnd).startswith("Meet") else set()
            if not gente:
                grab_png(p, hwnd)
                gente = set(names_in(ocr_png(p)))
            self.rec_people.update(gente)
            self.rec_samples += 1
            log.debug("participantes en pantalla (muestra %d): %s", self.rec_samples,
                      ", ".join(sorted(gente)) or "ninguno")
        except Exception:
            log.warning("participantes por OCR", exc_info=True)
        finally:
            self._sampling = False
            try:
                os.remove(p)
            except OSError:
                pass

    def _ask_tick(self):
        """Voz de los últimos ASK_WINDOW s: si parece reunión, pregunta (una vez cada ASK_AGAIN)."""
        m, now, h = self.mon, time.time(), self._hist
        h.append((now, m.mic_voice, m.loop_voice))
        while now - h[0][0] > ASK_WINDOW:
            h.popleft()
        k = BLOCK / SR
        if now - self._asked > ASK_AGAIN and meeting_hint((m.mic_voice - h[0][1]) * k,
                                                           (m.loop_voice - h[0][2]) * k):
            self._asked = now
            self._flash(ASK_MSG, 8000)    # el label nuevo abre el notch (ver news en _loop)
            if self.tray:
                self.tray.title = "TakeMyNotes · ¿grabo?"

    def _show(self):
        self.root.deiconify()
        self.root.attributes("-topmost", True)
        self._place()

    # --- tooltips ---
    def _tip_at(self, a, d):
        """Qué control hay en (a, d) —a lo largo del notch, distancia al borde; ver _at—. Por
        coordenadas y no por <Enter> en los items: grabando, _draw() los borra y recrea cada
        500 ms y el tooltip parpadearía. Plegado o animando no hay controles."""
        if self._dragging or self._open < 1:
            return None
        if abs(a - self.REC) <= self.RECR:
            return "rec"
        if 14 <= d <= 40:
            for tag in ("mic", "shot", "pause", "ask", "note", "gear", "expand", "quit"):
                if abs(a - getattr(self, tag.upper())) <= self.HALO:
                    return tag
        lvl = self._ax("lvl")
        if self.recording and lvl - 6 <= a <= lvl + 6:
            return "lvl"
        return None

    def _motion(self, e):
        tag = self._tip_at(*self._from(e.x, e.y))
        self._set_tip(tag)
        self._set_hover(tag)

    # 17/12: al pasar el mouse, el halo crece y el ícono sube un poco, en HOVER_STEPS cuadros.
    # Solo transforma lo que ya se dibuja; _draw borra y repinta todo, así que cada cuadro es un
    # _draw (unos 40 items: barato) y no hay estado que deshacer.
    HOVER_STEPS, HOVER_MS = 4, 28

    def _set_hover(self, tag):
        if tag == "lvl" or tag in self.NEEDS_REC and not self.recording:
            tag = None                    # las barritas y los apagados no se animan
        if tag == self._hov:
            return
        self._hov, self._hover_k = tag, 0
        if self._hover_job:
            self.root.after_cancel(self._hover_job)
            self._hover_job = None
        self._hover_step()

    def _hover_step(self):
        self._hover_job = None
        self._draw()
        if self._hov and self._hover_k < self.HOVER_STEPS:
            self._hover_k += 1
            self._hover_job = self.root.after(self.HOVER_MS, self._hover_step)

    def _set_tip(self, tag):
        """Cambia el tooltip pendiente o visible. Aparece a los 600 ms de quedarse encima."""
        if tag == self._tip_tag:
            return
        if self._tip_job:
            self.root.after_cancel(self._tip_job)
        if self._tip:
            self._tip.destroy()
        self._tip = self._tip_job = None
        self._tip_tag = tag
        if tag:
            self._tip_job = self.root.after(600, self._show_tip)

    def _show_tip(self):
        tk, p, tag = self.tk, self._pal, self._tip_tag
        self._tip_job = None
        if not tag:                       # el temporizador sobrevivió a un _set_tip(None)
            return
        w = self._tip = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        tk.Label(w, text=TIPS[tag], bg=p["ink"], fg=p["pill"], font=("Segoe UI", 8),
                 padx=6, pady=2).pack()
        w.update_idletasks()
        x, y = self._beside(self._ax(tag), w.winfo_reqwidth(), w.winfo_reqheight(), 4)
        w.geometry(f"+{x}+{y}")
        hide_from_capture(w)

    # --- botones ---
    def _btn(self, tag, fn):
        """El clic actúa en el PRESS a propósito: si se redibuja ahí y se espera el
        <ButtonRelease>, el item que recibió el press ya fue borrado por _draw() y Tk nunca
        entrega el release al nuevo, así que el clic se perdía. El feedback se quita solo."""
        self.c.tag_bind(tag, "<Button-1>", lambda e: self._hit(tag, fn))

    def _hit(self, tag, fn):
        self._set_tip(None)
        if tag in self.NEEDS_REC and not self.recording:
            # el botón está dibujado pero apagado: decir por qué es mejor que no pasar nada
            return self._flash("dale grabar primero")
        self._pressed = tag
        self._draw()                        # hundido: se ve que el clic entró
        self.root.after(140, self._unpress)
        fn()

    def _flash(self, msg, ms=2000):
        """Mensaje efímero en la segunda línea del pill, que se borra solo."""
        self.label = msg
        self.root.after(ms, lambda: self._clear(msg))
        self._draw()

    def _unpress(self):
        self._pressed = None
        self._draw()

    # --- tema ---
    def _read_theme(self):
        """Relee el tema si settings.json cambió (un stat por tick, gratis) para que cambiarlo
        en la ventana se vea en el widget sin reiniciarlo."""
        try:
            mt = os.path.getmtime(SETTINGS_PATH)
        except OSError:
            mt = 0
        if mt == self._st_mtime:
            return
        self._st_mtime = mt
        st = load_settings()
        self._pal = DARK if dark_mode(st.get("theme", "dark")) else LIGHT
        self._ask_on = st.get("ask_record", True)
        self._screen = bool(st.get("screen_read"))
        apply_debug(st)
        if st.get("active_project", "") != self._active:
            self._active = st.get("active_project", "")
            if getattr(self, "tray", None):
                self.tray.update_menu()
        edge = st.get("edge") if st.get("edge") in EDGES else "top"
        # pos = [x, y, borde]: dónde se soltó el notch. Si después se cambió de borde en ⚙, de
        # ese lugar solo vale el monitor: va al centro de su borde nuevo
        pos, self._pos = st.get("pos"), None
        if isinstance(pos, list) and len(pos) == 3:
            l, t, r, b = monitor_rects(pos[0], pos[1])[1]
            self._pos = tuple(pos[:2]) if pos[2] == edge else ((l + r) // 2, (t + b) // 2)
        if edge != self.edge:
            self.edge = edge
            self._place()

    # --- geometría: en qué borde está el notch ---
    def _vertical(self):
        return self.edge in ("left", "right")

    def _size(self):
        """Ventana (ancho, alto): el notch abierto más una oreja a cada lado."""
        n = self.W + 2 * self.EAR
        return (self.H, n) if self._vertical() else (n, self.H)

    def _center(self):
        """El centro del notch en pantalla. De lo último que puso _place y no de winfo_x,
        que hasta el próximo update de Tk sigue dando la posición anterior."""
        (w, h), (x, y) = self._size(), self._xy
        return x + w // 2, y + h // 2

    def _place(self, keep=False, at=None):
        """En el borde elegido del monitor donde está (o donde lo dejó el usuario la última vez,
        `pos` en settings.json; si no, al centro del principal), dentro del área de trabajo.
        keep: se reacomoda sin perder dónde está a lo largo del borde. at: (x, y) de pantalla
        hacia donde se arrastra: el monitor que toque y el punto a lo largo de su borde."""
        (w, h), E = self._size(), self.EAR
        c = at or (self._center() if keep else self._pos)
        (l, t, r, b) = self._area = screen_area(*c) if c else screen_area()
        x = {"left": l, "right": r - w}.get(self.edge, (l + r - self.W) // 2 - E)
        y = {"top": t, "bottom": b - h}.get(self.edge, (t + b - self.W) // 2 - E)
        if c and self._vertical():
            y = min(max(c[1] - h // 2, t - E), b - self.W - E)
        elif c:
            x = min(max(c[0] - w // 2, l - E), r - self.W - E)
        self._xy = (x, y)
        self.c.config(width=w, height=h)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _at(self, a, d, shape=True):
        """(a, d) del notch → (x, y) del canvas. `a` corre a lo largo del borde (0…W: son las x
        de los controles, GRIP…QUIT) y `d` se aleja de él (0…H). Las orejas caen en a<0 y a>W,
        por eso el +EAR. shape=True refleja d abajo y a la derecha, para la forma; los
        controles no se reflejan (el reloj queda arriba del estado en los cuatro bordes)."""
        a += self.EAR
        if shape and self.edge in ("bottom", "right"):
            d = self.H - d
        return (d, a) if self._vertical() else (a, d)

    def _pt(self, a, d):
        return self._at(a, d, shape=False)

    def _from(self, x, y):
        """Inversa de _pt: de un evento del canvas a (a, d)."""
        a, d = (y, x) if self._vertical() else (x, y)
        return a - self.EAR, d

    def _ax(self, tag):
        """`a` del centro de un control (las barritas cambian de lugar en vertical)."""
        if tag == "lvl":
            return self.VLVL if self._vertical() else self.LVL + 3
        return getattr(self, tag.upper())

    def _beside(self, a, w, h, gap):
        """Pantalla (x, y) para una ventana w×h pegada al notch del lado de adentro (hacia el
        centro de la pantalla), centrada en el punto `a` del notch."""
        wx, wy, E = self.root.winfo_x(), self.root.winfo_y(), self.EAR
        if self._vertical():
            x = wx + self.H + gap if self.edge == "left" else wx - w - gap
            y = wy + E + a - h // 2
        else:
            x = wx + E + a - w // 2
            y = wy + self.H + gap if self.edge == "top" else wy - h - gap
        return max(0, x), max(0, y)

    # --- notas escritas ---
    def _open_notes(self):
        """Bloc de notas: lo que escribas se guarda en la sesión que estés grabando (o en la
        próxima). Es una ventana Tk aparte, no toca la ventana grande."""
        tk = self.tk
        if self.notes_win and self.notes_win.winfo_exists():
            self.notes_win.deiconify(); self.notes_win.lift(); self.notes_box.focus_set()
            return
        p = self._pal
        w = self.notes_win = tk.Toplevel(self.root)
        w.title("Notas de la sesión")
        w.iconbitmap(res("ui/icon.ico"))
        w.attributes("-topmost", True)
        # 280 de alto con la barra de título: abajo no se mete debajo del notch
        x, y = self._beside(140 if self._vertical() else 170, 340, 280, 10)
        w.geometry(f"340x240+{x}+{y}")
        w.config(bg=p["pill"])
        tk.Label(w, text="Se guardan en la sesión al detener la grabación.", bg=p["pill"],
                 fg=p["dim"], font=("Segoe UI", 8)).pack(pady=(8, 0))
        self.notes_box = tk.Text(w, wrap="word", font=("Segoe UI", 10), bd=0, padx=10, pady=8,
                                 bg=p["pill"], fg=p["ink"], insertbackground=p["ink"])
        self.notes_box.pack(fill="both", expand=True)
        self.notes_box.focus_set()
        w.protocol("WM_DELETE_WINDOW", lambda: w.withdraw())   # withdraw, no destroy: el texto vive
        hide_from_capture(w)

    # --- preguntas en vivo (5.5) ---
    def _open_ask(self):
        """«Pregunta…» sobre la reunión que se está grabando. Ventana Tk aparte como el bloc, y
        tampoco sale al compartir pantalla."""
        if not (self.recording and self.live):
            return self._flash("Pregunta en vivo: solo grabando", 3000)
        tk, p = self.tk, self._pal
        if self.ask_win and self.ask_win.winfo_exists():
            self.ask_win.deiconify(); self.ask_win.lift(); self.ask_box.focus_set()
            return
        w = self.ask_win = tk.Toplevel(self.root)
        w.title("Preguntar sobre la reunión")
        w.iconbitmap(res("ui/icon.ico"))
        w.attributes("-topmost", True)
        x, y = self._beside(140 if self._vertical() else 170, 380, 300, 10)
        w.geometry(f"380x260+{x}+{y}")
        w.config(bg=p["pill"])
        self.ask_box = tk.Entry(w, font=("Segoe UI", 10), bd=0, bg=p["pill"], fg=p["ink"],
                                insertbackground=p["ink"])
        self.ask_box.pack(fill="x", padx=10, pady=(10, 4))
        self.ask_box.bind("<Return>", lambda _e: self._ask())
        self.ask_out = tk.Text(w, wrap="word", font=("Segoe UI", 10), bd=0, padx=10, pady=6,
                               bg=p["pill"], fg=p["ink"], state="disabled")
        self.ask_out.pack(fill="both", expand=True)
        self._show_reply("Escribí la pregunta y Enter. Mira los últimos 10 minutos y las actas "
                         "anteriores del proyecto.")
        self.ask_box.focus_set()
        w.protocol("WM_DELETE_WINDOW", lambda: w.withdraw())
        hide_from_capture(w)

    def _ask(self):
        q = self.ask_box.get().strip()
        if not q or not self.live:
            return
        self._show_reply("Transcribiendo lo último y pensando…")
        threading.Thread(target=self._ask_worker, args=(self.live, self.rec_project, q),
                         daemon=True).start()

    def _ask_worker(self, live, project, q):
        """En un hilo: Whisper + chat tardan segundos. Solo deja el texto; lo escribe _loop."""
        try:
            a = live_question(live, project, q)
        except Exception as e:
            log.exception("pregunta en vivo")
            a = "No se pudo: " + humano(e)
        self._ask_reply = q + "\n\n" + a

    def _show_reply(self, txt):
        if not (self.ask_out and self.ask_win.winfo_exists()):
            return
        self.ask_out.config(state="normal")
        self.ask_out.delete("1.0", "end")
        self.ask_out.insert("1.0", txt)
        self.ask_out.config(state="disabled")

    def _take_notes(self):
        """Texto actual y vacía el bloc: se va con la sesión. Solo desde el hilo de UI (Tk)."""
        if not (self.notes_box and self.notes_win.winfo_exists()):
            return ""
        t = self.notes_box.get("1.0", "end").strip()
        self.notes_box.delete("1.0", "end")
        return t

    def _quit(self):
        if self.recording:
            from tkinter import messagebox
            if not messagebox.askyesno("TakeMyNotes", "Estás grabando.\n¿Detener, guardar y cerrar?\n\n"
                                       "La sesión queda sin transcribir: se reintenta desde la ventana."):
                return
            rec, sid, self.rec = self.rec, self.rec_id, None
            self.recording = False
            self._save_session(rec, sid, self._take_notes(), events=self.events,
                               project=self.rec_project, extra=self._extra())   # síncrono
        if self.jobs and lock_held(WINDOW_MUTEX):
            log.info("cierro con %d transcripción(es) a medias: las retoma la ventana", self.jobs)
        elif self.jobs:
            from tkinter import messagebox
            if not messagebox.askyesno("TakeMyNotes", f"Faltan {self.jobs} transcripción(es) por "
                                       "terminar.\n¿Cerrar igual?\n\nEl audio queda en disco: se "
                                       "reintentan solas la próxima vez que abras la app."):
                return
        # after_idle y no destroy() directo: _quit corre dentro del <Button-1> de un item del
        # canvas, y destruir el canvas mientras Tk despacha ese evento corrompe la memoria de
        # Tcl ("alloc: invalid block", la app se cae con código 3 al cerrar con la ✕).
        if self.tray:
            self.tray.stop()          # si no, el icono queda huérfano en la bandeja
        if self._hover_job:
            self.root.after_cancel(self._hover_job)
            self._hover_job = None
        self.root.after_idle(self.root.destroy)

    def _round(self, x1, y1, x2, y2, r, **kw):
        p = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
             x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.c.create_polygon(p, smooth=True, **kw)

    def _fmt(self):
        s = int((self.pause_t0 or time.time()) - self.t0) if self.recording else 0
        return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"

    def _elapsed(self):
        """Segundos grabados: las pausas no cuentan, igual que en el audio. Así el offset de un
        evento coincide con el start de los segmentos."""
        return round((self.pause_t0 or time.time()) - self.t0, 1)

    def _event(self, type_, **kw):
        """Captura con su momento exacto: offset (lo que manda, no cambia si se vuelve a
        transcribir) y captured_at (hora real, para cruzar con logs y alarmas)."""
        n = len(self.events) + 1
        self.events.append(dict(id=f"E{n:03d}", type=type_, offset=self._elapsed(),
                                captured_at=datetime.datetime.now().astimezone()
                                            .isoformat(timespec="seconds"),
                                during_session=True, **kw))

    def _muted(self):
        return bool(self.rec and self.rec.mute_evt.is_set())

    def _levels(self):
        """(micro, PC): ¿el último bloque de cada canal tuvo voz? Las barritas junto al reloj."""
        r = self.rec if self.recording else None
        return (bool(r and r.mic_level > VOICE and not r.mute_evt.is_set()),
                bool(r and r.loop_level > VOICE))

    def _no_signal(self):
        """Aviso en vivo de canal mudo: NOSIGNAL s grabando sin UN bloque con voz desde el
        arranque. Antes esto se sabía al terminar, con la reunión ya perdida."""
        r = self.rec
        if not (self.recording and r) or self.pause_t0:
            return ""
        if any(time.time() - t > 5 for t in list(r.lost.values())):
            return "sin dispositivo de audio"
        if time.time() - self.t0 < NOSIGNAL:
            return ""
        if not r.loop_voice:
            return "sin audio de la PC"
        if not r.mic_voice and not r.mic_off:
            return "micrófono sin señal"
        return ""

    def _state(self):
        """Lo que se ve. Si dos valores iguales, no hace falta repintar (lo mira _loop)."""
        return (self.recording, self.label, self.idle, self._pal is DARK, self._pressed,
                bool(self.pause_t0), self.jobs, self._muted(), self._levels(), self._no_signal(),
                round(self._open, 2), self._pinned, self.edge)

    # --- notch: plegar y desplegar ---
    def _body(self, dot):
        """Plano del lado del borde (esas esquinas caen fuera de la ventana) y redondeado del
        otro. Plegado es la pestañita con el punto de estado; animando, un cuerpo interpolado;
        abierto suma las orejas cóncavas donde toca el borde de la pantalla. Se dibuja en
        (a, d) y _at lo lleva al borde que toque. Devuelve True solo abierto del todo."""
        c, p, at = self.c, self._pal, self._at

        def box(a1, d1, a2, d2):
            (x1, y1), (x2, y2) = at(a1, d1), at(a2, d2)
            return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)

        t = 1 - (1 - self._open) ** 3                   # ease-out
        w = self.TAB_W + (self.W - self.TAB_W) * t
        h = self.TAB_H + (self.H - self.TAB_H) * t
        r = 6 + (self.R - 6) * t
        a1 = (self.W - w) / 2
        self._round(*box(a1, -r, a1 + w, h - 1), r, fill=p["pill"], outline=p["edge"],
                    tags="pill")
        if self._open == 0:
            if dot != "#9a9aa0":                        # parado: sin punto
                c.create_oval(*box(self.W / 2 - 2, 2, self.W / 2 + 3, 7), fill=dot, outline="",
                              tags="pill")
            return False
        if self._open < 1:
            return False
        E = self.EAR
        # Oreja: un cuadrado del color del pill tapa el borde lateral del cuerpo, y un cuarto
        # de círculo color-llave le recorta la curva cóncava; el arco pinta el borde encima.
        for a, ca, side in ((-E, -E, 1), (self.W, self.W + E, -1)):
            c.create_rectangle(*box(a, 0, a + E + 1, E), fill=p["pill"], outline="", tags="pill")
            (cx, cy), (bx, by), (ex, ey) = at(ca, E), at(ca + side, E), at(ca, E - 1)
            # el cuarto que mira hacia el cuerpo y hacia el borde (ángulos de Tk: y para arriba)
            q = {(1, -1): 0, (-1, -1): 90, (-1, 1): 180, (1, 1): 270}[
                (bx - cx + ex - cx, by - cy + ey - cy)]
            oval = (cx - E, cy - E, cx + E, cy + E)
            c.create_arc(*oval, start=q, extent=90, style="pieslice", fill=KEYCOLOR, outline="")
            c.create_arc(*oval, start=q, extent=90, style="arc", outline=p["edge"])
        return True

    def _busy(self):
        """Hay algo que el usuario tiene que ver: no se pliega. Transcribir no cuenta: tarda
        minutos y estorbaba encima de la reunión siguiente (23/10). Se asoma al empezar y al
        terminar, porque `jobs` está en las novedades de _loop."""
        return bool(self.idle == "warn" or self._no_signal() or self.label or self._pressed
                    or self.pause_t0
                    or (self.notes_win and self.notes_win.winfo_viewable()))

    def _unfold(self):
        """Abre (si no está abierto) y cancela un plegado pendiente."""
        self._cancel_fold()
        if self._open < 1:
            self._animate(1)

    def _fold(self):
        """Cierra, salvo que esté fijado, ocupado o en medio de un arrastre."""
        self._fold_job = None
        if self._pinned or self._busy() or self._dragging:
            return
        if self._open > 0:
            self._animate(0)

    def _peek(self):
        """Algo nuevo que mostrar: abre y programa el plegado a los PEEK ms."""
        self._unfold()
        self._arm_fold(self.PEEK)

    def _arm_fold(self, ms):
        self._cancel_fold()
        self._fold_job = self.root.after(ms, self._fold)

    def _cancel_fold(self):
        if self._fold_job:
            self.root.after_cancel(self._fold_job)
            self._fold_job = None

    def _animate(self, target, instant=False):
        """Pasos de 16 ms hasta target (0 o 1). instant=True salta al final (selftest).
        Arrastrando no se repinta (ver _loop): espera a que suelten."""
        if self._anim:
            self.root.after_cancel(self._anim)
            self._anim = None
        if instant:
            self._open = target
        elif not self._dragging:
            step = 16 / self.ANIM
            self._open = min(self._open + step, 1) if target else max(self._open - step, 0)
        if self._open != target:
            self._anim = self.root.after(16, lambda: self._animate(target))
        if not self._dragging:
            self._draw()

    def _hover(self):
        """Sondea el puntero (GetCursorPos) en vez de fiarse de <Leave>: con color-llave el
        mouse «sale» de la ventana en cada píxel transparente. Diez lecturas por segundo."""
        x, y = self.root.winfo_pointerxy()
        wx, wy = self.root.winfo_x(), self.root.winfo_y()
        if self._open:
            x1, y1, (x2, y2) = 0, 0, self._size()
        else:                                           # la pestañita ± 24 px: «al acercarse»
            (ax, ay), (bx, by) = (self._at((self.W - self.TAB_W) / 2, 0),
                                  self._at((self.W + self.TAB_W) / 2, self.TAB_H))
            x1, y1 = min(ax, bx) - 24, min(ay, by) - 24
            x2, y2 = max(ax, bx) + 24, max(ay, by) + 24
        if wx + x1 <= x <= wx + x2 and wy + y1 <= y <= wy + y2:
            self._unfold()
        elif self._open and not self._fold_job:
            self._arm_fold(self.FOLD_DELAY)
        self.root.after(100, self._hover)

    def _draw(self):
        c, p = self.c, self._pal
        c.delete("all")
        dot = (p["warn"] if self.idle == "warn" else
               "#ff3b30" if self.recording and not self.pause_t0 else "#9a9aa0")
        if not self._body(dot):
            self._shown = self._state()
            return
        if self._pinned and dot == "#9a9aa0":
            dot = p["ink"]                              # fijado: que se note
        V, P = self._vertical(), self._pt

        def base(a):
            """(bx, by) tal que el icono del control `a` va en (bx + dx, by + y): en fila y es
            la de siempre (14…40); en columna el icono se corre para centrarse en su lugar."""
            x, y = P(a, 27)
            return x, y - 27

        # Asa de arrastre: dos columnas de puntitos. Sin algo explícito, el único sitio para
        # agarrar el pill era el hueco entre los iconos, que grabando casi no existe.
        for ga in (self.GRIP, self.GRIP + 4):
            for gd in (21, 27, 33):
                x, y = P(ga, gd)
                c.create_oval(x - 1, y - 1, x + 1, y + 1, fill=p["dim"], outline="", tags="drag")
        # El estado va en una segunda línea debajo del reloj (al lado le quedaban 47 px y
        # "transcribiendo 2" no entraba). Cuando NO hay estado —lo normal— el reloj se centra
        # con los botones en vez de quedarse flotando arriba con un hueco vacío abajo.
        # En vertical va todo apilado y centrado: reloj, barritas y el estado en letra chica.
        mudo = self._no_signal()
        sub = ("¿seguir grabando?" if self.idle == "warn" else
               "en pausa" if self.pause_t0 else
               self.label or mudo or (f"transcribiendo {self.jobs}" if self.jobs else ""))
        cy = 27 if V or not sub else 20
        x, y = P(self.DOT, cy)
        c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=dot, outline="", tags="drag")
        if V:
            c.create_text(*P(self.VCLOCK, 27), text=self._fmt(), font=("Segoe UI", 9, "bold"),
                          fill=p["ink"], tags="drag")
        else:
            c.create_text(*P(self.CLOCK, cy), anchor="w", text=self._fmt(),
                          font=("Segoe UI", 12, "bold"), fill=p["ink"], tags="drag")
        if self.recording:            # nivel en vivo: micro y PC, verdes cuando entra voz
            for dx, on in zip((0, 5), self._levels()):
                x, y = P(self.VLVL, 24 + dx) if V else P(self.LVL + dx, cy)
                c.create_rectangle(x, y - 6, x + 3, y + 6,
                                   fill="#34c759" if on else p["edge"], outline="", tags="drag")
        if sub:                       # 46..149 de ancho: el halo del micro arranca en 149
            warn = self.idle == "warn"
            font = ("Segoe UI", 7 if V else 9 if warn else 8, "bold" if warn else "normal")
            kw = dict(anchor="n", justify="center") if V else dict(anchor="w")
            c.create_text(*(P(self.VSUB, 27) if V else P(self.CLOCK, 38)),
                          text=self._fit(sub, font) if V else sub, font=font,
                          fill=p["warn"] if warn or sub == mudo else p["dim"],
                          tags="keep" if warn else "drag", **kw)
        press = 1.35 if p is DARK else 0.75          # apretado: aclarar en oscuro, oscurecer en claro

        def halo(a, tag, col=None):
            """Fondo hundido del botón (se ve que el clic entró) y el color del icono resuelto.
            Un tag de NEEDS_REC sin grabación en curso sale apagado: el boton se sigue viendo
            —el pill no cambia de forma— pero se lee que ahora no hace nada.
            Devuelve (icono, fondo): el lente de la cámara es un agujero y hay que pintarlo del
            fondo que quedó, hundido o no."""
            col = col or p["icon"]
            if tag in self.NEEDS_REC and not self.recording:
                return p["edge"], p["pill"]              # apagado: ni halo ni acción
            if self._pressed != tag and self._hov == tag:
                k = self._hover_k / self.HOVER_STEPS     # 0 → 1 mientras entra el mouse
                h, (x, y) = self.HALO * (0.55 + 0.45 * k), base(a)
                bg = shade(p["pill"], 1 + (press - 1) * 0.6 * k)
                c.create_oval(x - h, y + 27 - h, x + h, y + 27 + h, fill=bg, outline="", tags=tag)
                return shade(col, 1 + (press - 1) * 0.25 * k), bg
            if self._pressed != tag:
                return col, p["pill"]
            bg = shade(p["pill"], press)
            x, y = base(a)
            c.create_oval(x - self.HALO, y + 14, x + self.HALO, y + 40, fill=bg, outline="",
                          tags=tag)
            return shade(col, press), bg

        def icon(a, name, color, tag, size=24, cy=27):
            from PIL import ImageTk
            # Tk borra la imagen si nadie guarda el PhotoImage: se quedan acá entre redibujos
            if not hasattr(self, "_icon_images"):
                self._icon_images = {}
            key = (name, color, size, 1.0)
            if key not in self._icon_images:
                self._icon_images[key] = ImageTk.PhotoImage(widget_icon(*key), master=self.root)
            x, y = base(a)
            if self._hov == tag and self._pressed != tag:       # sube 1,5 px al pasar encima
                cy -= 1.5 * self._hover_k / self.HOVER_STEPS
            c.create_image(x, y + cy, image=self._icon_images[key], tags=tag)

        mc, _ = halo(self.MIC, "mic")
        muted = self._muted()
        icon(self.MIC, "mic_off" if muted else "mic", "#ff3b30" if muted else mc, "mic")
        icon(self.SHOT, "shot", halo(self.SHOT, "shot")[0], "shot")
        icon(self.PAUSE, "play" if self.pause_t0 else "pause",
             halo(self.PAUSE, "pause")[0], "pause")
        icon(self.ASK, "ask", halo(self.ASK, "ask")[0], "ask")
        # separador: a la izquierda los controles de la sesión, a la derecha los de la app.
        # Sin él son seis iconos seguidos y no se lee que son dos grupos distintos.
        c.create_line(*P(self.SEP, 19), *P(self.SEP, 35), fill=p["edge"], tags="drag")
        for a, tag, col in ((self.NOTE, "note", p["icon"]),
                            (self.GEAR, "gear", p["icon"]),
                            (self.EXPAND, "expand", p["icon"]),
                            (self.QUIT, "quit", p["dim"])):
            icon(a, tag, halo(a, tag, col)[0], tag, cy=26 if tag == "quit" else 27)
        rc = "#ff3b30" if self.recording else "#0066cc"
        if self._pressed == "rec":
            rc = shade(rc, 0.78)
        r = (self.RECR - 2 if self._pressed == "rec" else
             self.RECR + (1 if self._hov == "rec" and self._hover_k else 0))   # crece 1 px
        icon(self.REC, "stop" if self.recording else "record", rc, "rec", size=2*r, cy=26)
        self._shown = self._state()

    def _press(self, e):
        self._dragging = True
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _move(self, e):
        """Se desliza a lo largo de su borde; pasado el final del monitor, sigue en el borde del
        de al lado (el monitor más cercano al punto, a media altura del actual)."""
        (l, t, r, b), (w, h) = self._area, self._size()
        if self._vertical():
            at = ((l + r) // 2, e.y_root - self._dy + h // 2)
        else:
            at = (e.x_root - self._dx + w // 2, (t + b) // 2)
        self._place(at=at)
        self._moved = True

    def _fit(self, txt, font, w=48):
        """El estado en el notch vertical (54 de ancho): una palabra por línea, o dos si
        entran, y la que no entra se abrevia con punto. Con width= de Tk, «transcribiendo»
        se partía en «transcribie / ndo»."""
        import tkinter.font as tkfont
        f = tkfont.Font(root=self.root, font=font)
        out = []
        for p in txt.split():
            while len(p) > 2 and f.measure(p) > w:
                p = p.rstrip(".")[:-1] + "."
            if out and f.measure(out[-1] + " " + p) <= w:
                out[-1] += " " + p
            else:
                out.append(p)
        return "\n".join(out)

    def _pin(self, _e=None):
        """Clic derecho: queda fijo abierto (o lo suelta)."""
        self._pinned = not self._pinned
        self._unfold()
        self._draw()

    def _drop(self, _e=None):
        """El release se escucha en la ventana y no en un tag del canvas: mientras se arrastra
        no se repinta, pero si igual se perdiera el item, el flag tiene que soltarse.
        Si se movió, la próxima vez arranca ahí (`pos` en settings.json)."""
        self._dragging = False
        if getattr(self, "_moved", False):
            self._moved = False
            self._pos = self._center()
            try:
                st = load_settings()
                st["pos"] = [*self._pos, self.edge]
                save_settings(st)
            except Exception:
                log.warning("no se pudo guardar la posición del notch", exc_info=True)

    def _keep(self):
        """Clic en "¿seguir?": la reunión sigue viva aunque nadie hable."""
        if self.rec:
            self.rec.last_sound = time.time()
        self.idle = ""; self._draw()

    def _mute(self):
        """Corta TU micro sin parar la reunión (los demás se siguen grabando por el loopback).
        El canal se sigue leyendo y se escriben ceros: el WAV del micro dura lo mismo que el
        del loopback (si no, los minutos de lo que se diga después quedan adelantados)."""
        if not (self.recording and self.rec):
            return
        if self.rec.mute_evt.is_set():
            self.rec.mute_evt.clear()
        else:
            self.rec.mute_evt.set()
            self.rec.mic_off = True      # para que el aviso diga "desactivado" y no "mudo"
        self._draw()

    def _clear(self, msg):
        """Borra un mensaje efímero solo si sigue siendo el que se puso (no pisa uno más nuevo)."""
        if self.label == msg:
            self.label = ""

    def _shot(self):
        """Captura del escritorio a notas/<sid>_shotNN.png. Solo grabando: fuera de una sesión no
        hay dónde colgarla. El widget no sale en ella (hide_from_capture): no hace falta
        esconderlo, y así no parpadea ni se pliega al capturar."""
        if not (self.recording and self.rec_id):
            return
        sid = self.rec_id
        n = sum(e["type"] == "capture" for e in self.events) + 1
        name = f"{sid}_shot{n:02d}.png"
        try:
            with timed(f"captura {name}"):
                grab_png(os.path.join(NOTAS, name))
            self._event("capture", file=".app/" + name)   # relativo a LIB, como al publicarse
            log.debug("captura %s en el segundo %.1f", name, self.events[-1]["offset"])
            msg = f"captura {n} ✓"
        except Exception:
            log.exception("captura de pantalla")
            msg = "error en la captura"
        self._flash(msg, 2500)

    def _pause(self):
        """Pausa la captura: los dos canales dejan de escribir al WAV y el cronómetro se
        congela, así que el silencio de la pausa no entra en el audio ni en la duración.
        Al reanudar se resetea last_sound: la pausa no cuenta para el aviso de inactividad."""
        if not (self.recording and self.rec):
            return
        if self.pause_t0:
            self.t0 += time.time() - self.pause_t0    # el reloj no cuenta lo pausado
            self.pause_t0 = 0
            self.rec.last_sound = time.time()
            self.rec.pause_evt.clear()
        else:
            self.pause_t0 = time.time()
            self.rec.pause_evt.set()
        self.idle = ""
        self._draw()

    def toggle(self, idle_stop=False):
        if not self.recording:
            self._monitor(False)              # los dispositivos son de la sesión
            os.makedirs(NOTAS, exist_ok=True)
            self.rec_id = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            self.rec = Recorder(chan_path(self.rec_id, "mic"), chan_path(self.rec_id, "loop"))
            try:
                self.rec.start()
            except Exception:
                log.exception("no se pudo abrir el audio")
                self.rec = None; self.label = "error audio"; self._draw(); return
            self.recording = True; self.t0 = time.time(); self.pause_t0 = 0; self._ndev = 0
            self.events = []
            self.live = LiveTranscript(self.rec_id, speaker_label(load_settings().get("name"))
                                       or MIC_LABEL)
            self.rec_project = active_project()
            m = meeting_now() if self._screen else None
            self.rec_meeting = m[1] if m else ""
            self.rec_people.clear(); self.rec_samples = 0; self._probed = False
            self.rec_speakers = []
            if self._screen:
                threading.Thread(target=self._speakers, args=(self.rec_id,), daemon=True).start()
            log.debug("grabar %s · proyecto %r · reunión %r", self.rec_id,
                      self.rec_project or "Bandeja", self.rec_meeting)
            self.label = self.idle = ""; self._draw()
        else:
            self.recording = False; self.idle = ""; self.pause_t0 = 0
            rec, sid, self.rec = self.rec, self.rec_id, None
            self.live = None                  # 5.5: lo en vivo no se guarda
            notes = self._take_notes()        # leer el bloc acá: Tk solo desde su hilo
            log.debug("detener %s: %.0f s, %d captura(s), %d caracteres de notas", sid,
                      self._elapsed(), len(self.events), len(notes))
            # jobs se sube ACÁ y no dentro del hilo: entre el start() y la primera línea del
            # hilo el pill diría "listo" durante un tick, justo cuando el usuario mira
            self.jobs += 1
            self.label = ""; self._draw()
            # los eventos viajan como argumento, igual que las notas: toggle vacía self.events
            # al arrancar la siguiente, y leerlo desde el hilo de _finish sería una carrera
            threading.Thread(target=self._finish, args=(rec, sid, notes, idle_stop, self.events,
                                                        self.rec_project, self._extra()),
                             daemon=True).start()

    def _extra(self):
        """Lo que la lectura de pantalla supo de la reunión: va a la sesión al guardarla."""
        out = {"meeting": self.rec_meeting} if self.rec_meeting else {}
        # un nombre que salió en pocas muestras de muchas suele ser ruido del OCR: un título de
        # la pantalla compartida («Tablero Principal») sale un rato, un mosaico toda la reunión
        gente = [n for n, c in self.rec_people.most_common(20)
                 if c >= max(2, self.rec_samples / 4) or self.rec_samples <= 2]
        # el OCR corta el final según el ancho del mosaico: «Eric Vaiqu» es «Eric Vaiquez»
        gente = [n for n in gente if not any(m != n and m.startswith(n) for m in gente)]
        # los que hablaron se leyeron de cerca (tile_name): estuvieron, y bien escritos
        hablaron = list(dict.fromkeys(n for _, n in self.rec_speakers if n))
        gente = hablaron + [n for n in gente if not any(_fold(h).startswith(_fold(n))
                                                        for h in hablaron)]
        if gente:
            out["participants"] = gente
        if hablaron:
            out["speakers"] = [[round(t, 1), n] for t, n in self.rec_speakers]
        return out

    def _speakers(self, sid, sin_borde_s=60):
        """5.3: mientras se graba `sid`, cada ~2 s, qué mosaico tiene el borde de «hablando» en
        la ventana de la reunión. Solo se pasa OCR cuando el borde está en un lugar nuevo, así
        que casi siempre son ~100 ms de numpy. Anota un punto solo cuando cambia quién habla.
        Con `debug`, `sin_borde_s` seguidos sin borde dejan una captura de la ventana en
        notas/.app/<sid>_spkNN.png: es la evidencia para la pantalla compartida (H3a, 23/10).
        # ponytail: el nombre se recuerda por posición del mosaico 5 min; si la app reordena los
        # mosaicos en ese rato, el nombre puede salir corrido hasta el siguiente OCR."""
        cache, last = {}, None
        sin_borde, n_spk, ult_spk = 0, 0, 0
        orador = (None, "", 0)                # (huella de la etiqueta, nombre, cuándo se leyó)
        while self.recording and self.rec_id == sid:
            time.sleep(2)                     # cada 2 s: name_speakers mira solapes, no instantes
            m = meeting_now()
            if self.pause_t0:
                continue
            t, r, im = self._elapsed(), None, None
            try:
                if m:
                    im = grab_image(m[0])
                    pw, im = im.info.get("pw"), im.convert("RGB")
                    r = speaking_rect(np.asarray(im)[::2, ::2])   # a 1/2: 4 veces menos numpy
                    r = tuple(v * 2 for v in r) if r else None    # de vuelta a píxeles reales
                    # recortada del escritorio, otra app encima: su verde no es un mosaico
                    if r and not pw and covered(m[0], r):
                        r = None
                    if r or not log.isEnabledFor(logging.DEBUG):
                        sin_borde = 0
                    elif not sin_borde:
                        sin_borde = time.time()
                    elif (time.time() - sin_borde >= sin_borde_s and n_spk < 6
                          and time.time() - ult_spk > 300
                          and (pw or not covered(m[0], (0, 0, *im.size)))):
                        n_spk, ult_spk = n_spk + 1, time.time()
                        p = os.path.join(NOTAS, f"{sid}_spk{n_spk:02d}.png")
                        im.resize((im.width // 2, im.height // 2)).save(p)
                        log.debug("sin borde %.0f s: %s", sin_borde_s, os.path.basename(p))
            except Exception:                 # minimizada, o se cerró justo ahora
                pass
            # sin reunión a la vista se anota «nadie» (una vez): antes se seguía de largo y el
            # último que hablaba se quedaba con todo lo que venía (hallazgo 5 del 22/10)
            name = ""
            if r:
                k = tuple(v // 8 for v in r)
                if k not in cache or time.time() - cache[k][1] > 300:
                    n = tile_name(im, r)
                    vistos = [v for v, _ in cache.values() if v]
                    # el OCR a veces erra una letra («Juan Albertd Ruiz»): es el mismo de antes
                    n = (difflib.get_close_matches(n, vistos, 1, .85) or [n])[0] if n else n
                    cache[k] = (n, time.time())
                name = cache[k][0]
            elif im is not None and "zoom" in title_of(m[0]).lower():
                # P4: sin borde en Zoom, la vista de orador. El OCR (~2 s) solo cuando cambia la
                # etiqueta: una huella de 48×12 en grises, que cuesta microsegundos
                huella = np.asarray(orador_crop(im).convert("L").resize((48, 12)), np.int16)
                # el 18/12 la huella cambiaba cada 3 s (la franja agarra video o la lámina):
                # 195 OCR en una hora. Con ORADOR_CADA, una vez cada 10 s como mucho
                if time.time() - orador[2] >= ORADOR_CADA and (
                        orador[0] is None or np.abs(huella - orador[0]).mean() > 8
                        or time.time() - orador[2] > 300):
                    orador = (huella, orador_name(im, self.rec_people), time.time())
                name = orador[1]
            if name != last and self.rec_id == sid:
                last = name
                self.rec_speakers.append((t, name))
                log.debug("hablando: %r (%.0f s)", name, t)

    def _finish(self, rec, sid, notes="", idle_stop=False, events=(), project="", extra=None):
        """En un hilo de fondo: el botón de grabar queda libre desde ya, así que se puede arrancar
        la reunión siguiente mientras esta se transcribe (do_transcription las hace de a una)."""
        try:
            self._save_session(rec, sid, notes, idle_stop, events, project, extra)
            # en la Bandeja: la ventana la abre con el selector de proyecto en foco
            launch_window("" if project else f"classify:{sid}")
            do_transcription(sid)
        finally:
            self.jobs -= 1                    # el tick de _loop lo repinta

    def _save_session(self, rec, sid, notes="", idle_stop=False, events=(), project="",
                      extra=None):
        rec.finish()
        mic_silent = canal_mudo(rec.mic_voice, rec.mic_blocks)
        loop_silent = canal_mudo(rec.loop_voice, rec.loop_blocks)
        warn = [m for m, silent in
                (("micrófono desactivado" if rec.mic_off else "micrófono mudo", mic_silent),
                 ("audio de la PC mudo", loop_silent)) if silent]
        if rec.lost:                      # un canal sin dispositivo hasta el final; si se
            warn.append("se perdió el dispositivo de audio")   # recuperó, lo dice switches()
        if rec.switches():
            # 17/12: solo al log. Conectar o quitar los audífonos a mitad es lo normal y la
            # grabación ya sigue al dispositivo nuevo; en la ventana se leía como un error
            log.info("%s: cambió el audio a mitad (%s)", sid, rec.switches())
        if idle_stop:
            warn.append("detenida por inactividad")
        # La hora de la sesión es la de INICIO, que es justo lo que ya lleva el sid. Esto se
        # guarda al parar, así que con now() una junta de una hora salía listada una hora tarde.
        t0 = session_start(sid)
        dur = max(wav_frames(chan_path(sid, "mic")), wav_frames(chan_path(sid, "loop"))) // SR
        store_session({"id": sid, "name": "", "date": t0.strftime("%Y-%m-%d"),
                       "time": t0.strftime("%H:%M"), "dur": dur, "status": "pending",
                       "pid": os.getpid(),   # si este proceso muere, la sesión se ve interrumpida
                       "transcript": "", "notes": notes, "summary": "", "chat": [],
                       "events": list(events), "project": project,
                       "warn": ", ".join(warn),
                       "mic_silent": mic_silent, "loop_silent": loop_silent, **(extra or {})})

    def _dev_change(self):
        """Grabar siguió al audio nuevo (punto 0 del plan del 02/10): que se vea."""
        devs, seen = self.rec.devices, self._ndev
        self._ndev = len(devs)
        for _, m, name in devs[seen:]:
            if any(x[1] == m for x in devs[:seen]):
                self._flash(f"audio → {name.split(' (')[0][:24]}", 4000)

    def _loop(self):
        """Único sitio que dibuja fuera de los clics: Tk no es thread-safe, así que los hilos
        de fondo solo cambian self.label y este tick lo repinta."""
        self._read_theme()
        # Mientras se arrastra NO se repinta. _draw() hace delete("all"), y Tk entrega los
        # <B1-Motion> al item que recibió el press: si ese item se borra, el arrastre se corta en
        # seco. Grabando, el cronómetro repintaba cada 500 ms, y de ahí que casi no se pudiera
        # mover el pill mientras grababa (parado no se repinta y por eso ahí sí andaba).
        if self._dragging:
            return self.root.after(500, self._loop)
        self._tray_tick()
        self._monitor(self._ask_on and not self.recording)
        if self.mon:
            self._ask_tick()
        self._screen_tick()
        self._keep_visible()
        if self._hot:                 # el atajo global, atendido acá: Tk solo desde su hilo
            self._hot = False
            self.toggle()
        if self._hot_ask:
            self._hot_ask = False
            self._open_ask()
        if self._ask_reply is not None:
            self._show_reply(self._ask_reply)
            self._ask_reply = None
        if self.recording and self.rec:
            self._dev_change()
            # en pausa nadie habla por definición: no dispara el aviso ni el auto-stop
            self.idle = "" if self.pause_t0 else idle_state(time.time() - self.rec.last_sound)
            if self.idle == "stop":       # nadie contestó al aviso: cerrar y transcribir lo grabado
                self.toggle(idle_stop=True)
            else:
                self._draw()              # el cronómetro corre
        elif self._shown != self._state():
            self._draw()                  # cambió el tema, o terminó de transcribir
        # Algo nuevo que ver (arrancó/paró, mensaje, aviso, terminó de transcribir): se abre
        # solo. Sin el reloj ni las barritas de nivel, que grabando cambian a cada tick.
        news = (self.recording, self.label, self.idle, bool(self.pause_t0), self.jobs,
                self._muted(), self._no_signal())
        if news != self._news:
            self._news = news
            self._peek()
        self.root.after(500, self._loop)

    def _keep_visible(self):
        """Que no se pierda: la ventana pidió mostrarlo (⤢ «Abrir widget» decía «ya está
        abierto» y no aparecía), o cambió el área — pantalla completa, otra resolución, un
        monitor que se fue, la barra que se movió — y quedó afuera o flotando. Cada ~2 s se
        reafirma además el «siempre encima», que Windows le quita al salir de una app en
        pantalla completa."""
        if os.path.exists(SHOW_WIDGET):
            try:
                os.remove(SHOW_WIDGET)
            except OSError:
                pass
            return self._show()
        # sin sumar: _ticks lo sube _screen_tick en el mismo loop. Con los dos sumando, el
        # `% 10` de _screen_tick caía siempre en impar y la lectura de pantalla no corría
        if self._ticks % 4 or not self.root.winfo_viewable():
            return
        if screen_area(*self._center()) != self._area:
            self._place(keep=True)
        self.root.attributes("-topmost", True)

    def run(self):
        self.root.mainloop()


# ---------- API de la ventana (pywebview) ----------
class Api:
    def _client(self):
        """El de Whisper: transcribir es siempre Groq. Para resumir o chatear va _chat()."""
        st = load_settings()
        if not st.get("key"):
            raise RuntimeError("Falta la API key de Groq (Configuración).")
        return Groq(api_key=st["key"], max_retries=4)

    def _chat(self):
        st = load_settings()
        if not (st.get("gemini_key") or st.get("key")):
            raise RuntimeError("Falta la API key (Configuración).")
        return chat_client(st)

    def take_action(self):
        return take_action()

    def open_widget(self):
        """El ✕ del widget lo cierra del todo y el widget es el único sitio desde donde se graba:
        sin esto había que volver a abrir la app a mano. El mutex dice si sigue vivo, así que un
        segundo clic no deja dos pills flotando."""
        if lock_held(WIDGET_MUTEX):
            open(SHOW_WIDGET, "w").close()    # vivo pero oculto o perdido: que se muestre
            return {"ok": True, "msg": "Widget al frente ✓"}
        launch()
        return {"ok": True, "msg": "Widget abierto ✓"}

    def is_dark(self, theme="auto"):
        return dark_mode(theme)     # una sola función traduce tema -> oscuro, para los 2 procesos

    def get_settings(self):
        st = load_settings()
        theme = st.get("theme", "dark")
        return {"keep_audio": st.get("keep_audio", False),
                "label_speakers": st.get("label_speakers", True),
                "theme": theme, "dark": dark_mode(theme),   # resuelto acá: la UI no espera otra llamada
                "edge": st.get("edge", "top"),
                "startup": os.path.exists(startup_lnk()),
                "ask_record": st.get("ask_record", True),
                "screen_read": st.get("screen_read", False),
                "debug": st.get("debug", False),
                "name": st.get("name", ""), "key_set": bool(st.get("key")),
                "gemini_set": bool(st.get("gemini_key")),
                "chat_model": st.get("chat_model", ""),
                "chat_model_def": GEMINI_CHAT if st.get("gemini_key") else CHAT}

    def save_settings(self, keep_audio, label_speakers, key, theme="auto", name=None,
                      gemini_key=None, chat_model=None, edge=None, startup=None,
                      ask_record=None, screen_read=None, debug=None):
        st = load_settings()
        if debug is not None:
            st["debug"] = bool(debug)
            apply_debug(st)                   # la ventana: ya mismo; el widget lo relee solo
        if screen_read is not None:
            st["screen_read"] = bool(screen_read)
        if ask_record is not None:
            st["ask_record"] = bool(ask_record)
        if startup is not None and bool(startup) != os.path.exists(startup_lnk()):
            try:
                make_lnk("Startup") if startup else os.remove(startup_lnk())
            except Exception:
                log.warning("iniciar con Windows", exc_info=True)
        st["keep_audio"] = bool(keep_audio)
        st["label_speakers"] = bool(label_speakers)
        st["theme"] = theme if theme in ("auto", "light", "dark") else "dark"
        if edge in EDGES:                 # None = la UI no lo manda (quitar Gemini): no se toca
            st["edge"] = edge
        if name is not None:              # None = la UI no lo manda; "" = borrarlo a propósito
            st["name"] = speaker_label(name)
        if key:
            st["key"] = key.strip()
        # Un campo vacío NO borra la key: el diálogo se abre siempre vacío y guardar cualquier
        # otro ajuste la tiraría. Para quitarla está el botón, que manda "-".
        if chat_model is not None:        # "" = volver al modelo por defecto del proveedor
            st["chat_model"] = " ".join(str(chat_model).split())[:64]
        if gemini_key == "-":
            st["gemini_key"] = ""
        elif gemini_key:
            st["gemini_key"] = gemini_key.strip()
        save_settings(st)
        return self.get_settings()

    def test_key(self, key, gemini_key="", chat_model=None):
        st = load_settings()
        if chat_model is not None:
            st["chat_model"] = chat_model
        elegido = (st.get("chat_model") or "").strip()
        g = gemini_key or st.get("gemini_key")
        # Sin Gemini, el modelo elegido es de Groq y es el que hay que probar: la UI promete
        # que Probar valida que exista. Con Gemini, a Groq le toca el suyo por defecto (relevo).
        gm = elegido if es_de_groq(elegido) else CHAT if g else (elegido or CHAT)
        c = Groq(api_key=(key or st.get("key")), max_retries=0)
        for _ in range(2):        # el segundo intento va con el relevo si CHAT ya no existe
            try:
                c.chat.completions.create(model=gm, max_tokens=1,
                                          messages=[{"role": "user", "content": "hi"}])
                break
            except Exception as e:
                # solo se salta de modelo si el que falta es el nuestro: si falta el que eligió
                # el usuario, eso es justo lo que Probar tiene que decirle
                if getattr(e, "status_code", None) == 404 and gm == CHAT and switch_chat(c):
                    gm = CHAT
                    continue
                return {"ok": False, "msg": f"Groq ({gm}): " + humano(e)[:150]}
        # La de Gemini se prueba aparte porque es la que va a resumir: si está mal, el error no
        # aparecería hasta terminar una reunión entera.
        if not g:
            return {"ok": True, "msg": f"Groq válida ✓ resume {gm}"}
        m = GEMINI_CHAT if es_de_groq(elegido) else (elegido or GEMINI_CHAT)
        try:
            from openai import OpenAI
            OpenAI(api_key=g, base_url=GEMINI_URL, max_retries=0).chat.completions.create(
                model=m, max_completion_tokens=1,
                messages=[{"role": "user", "content": "hi"}])
        except Exception as e:
            return {"ok": False, "msg": f"Gemini ({m}): " + humano(e)[:130]}
        if es_de_groq(elegido):
            return {"ok": True, "msg": f"Las dos válidas ✓ resume {gm}, Gemini de respaldo"}
        return {"ok": True, "msg": f"Las dos válidas ✓ resume {m}, Groq de respaldo"}

    def __init__(self):
        self._cache = {}          # archivo -> (mtime, _slim(sesión)), ver list_sessions

    @staticmethod
    def _slim(s):
        """Lo que la lista necesita de una sesión, sin la transcripción de 70k chars."""
        d = {k: s.get(k) for k in ("id", "name", "date", "time", "dur", "status", "stage",
                                   "fav", "pid", "sum_error", "project", "tags")}
        d["summary"], d["transcript"] = bool(s.get("summary")), bool(s.get("transcript"))
        return d

    def _meta(self, s):
        s = _view(s)
        m = {k: s.get(k) for k in ("id", "name", "date", "time", "dur", "status", "stage")}
        m["project"], m["tags"] = s.get("project") or "", s.get("tags") or []
        m["fav"] = bool(s.get("fav"))
        # sin acta: falló el resumen. La lista lo marca con un punto, antes solo se veía al abrirla
        m["nosum"] = bool(s.get("sum_error")) or (s.get("status") == "done" and not s.get("stage")
                                                  and bool(s.get("transcript"))
                                                  and not s.get("summary"))
        return m

    def list_sessions(self):
        with timed("lista de sesiones", 0.3):
            return self._list_sessions()

    def _list_sessions(self):
        """Solo relee los JSON cuyo mtime cambió (misma idea que sync_index). Durante una
        transcripción cada _patch cambia el mtime de notas/ y esto parseaba TODOS los JSON
        completos cada 2,5 s: ~4 MB por tick con 40 sesiones, 20 MB con 200. _view se aplica
        igual en cada llamada: que el proceso dueño muera no cambia el archivo."""
        out, seen = [], set()
        for f in (os.listdir(NOTAS) if os.path.isdir(NOTAS) else []):
            if not f.endswith(".json"):
                continue
            p = os.path.join(NOTAS, f)
            try:          # con el tamaño: dos escrituras en el mismo tick del reloj de archivos
                st = os.stat(p)
                mt = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
            seen.add(f)
            hit = self._cache.get(f)
            if not hit or hit[0] != mt:
                try:
                    s = load_json(p)
                except Exception:
                    log.warning("sesión ilegible: %s", f, exc_info=True)
                    continue
                # un .json cualquiera en notas/ no puede tumbar la lista
                hit = self._cache[f] = (mt, self._slim(s) if s.get("id") else None)
            if hit[1]:
                out.append(self._meta(hit[1]))
        for f in set(self._cache) - seen:
            del self._cache[f]
        return sorted(out, key=lambda x: x["id"], reverse=True)

    def _hits(self, rows, q=""):
        """[(sid, fragmento)] -> metadatos para la lista. Ya vienen por relevancia (rank). Con
        la consulta literal, `at` es el segundo donde aparece (ver hit_at)."""
        out = []
        for sid, snip in rows:
            try:
                s = load_session(sid)
                m = self._meta(s)
            except Exception:
                continue
            m["snip"] = snip
            if q:
                m["at"] = hit_at(s, q)
            out.append(m)
        return out

    def search(self, q):
        if not (q or "").strip():
            return self.list_sessions()
        with timed(f"buscar {q!r}", 0.3):
            return self._hits(search_index(q), q)

    def open_logs(self):
        """Configuración → «Abrir logs»: la carpeta notas/.app, donde están los .log."""
        return self.open_path(NOTAS)

    def search_related(self, q, seen=()):
        """Sugerencias para cuando uno recuerda la idea pero no la palabra ("engaño" cuando
        en la reunión se dijo "fraude"). {terms, hits}: la UI las muestra aparte, marcadas.
        `seen` son los ids que la UI ya tiene de la búsqueda literal, para no repetirlos ni
        volver a correr esa consulta."""
        if not (q or "").strip():
            return {"terms": [], "hits": []}
        try:
            terms = expand_query(self._chat(), q)
        except Exception as e:
            log.warning("sin sinónimos", exc_info=True)
            return {"terms": [], "hits": [], "msg": humano(e)[:120]}
        return {"terms": terms, "hits": self._hits(related_index(terms, set(seen)))}

    def _paths(self, sid):
        """Dónde vive en disco todo lo de la sesión, más las URLs con las que la ventana puede
        reproducirlo. Las dos cosas: la pestaña Info muestra la ruta real (cuando algo se hace
        raro es lo primero que uno quiere ver) y el reproductor necesita la URL."""
        wav = os.path.join(NOTAS, f"{sid}.wav")
        sh = [p for p in (lib_path(e["file"]) for e in load_session(sid).get("events") or []
                          if e.get("type") == "capture" and e.get("file")) if os.path.exists(p)]
        return {"json": spath(sid), "audio": wav if os.path.exists(wav) else "",
                "audio_url": media_url(wav), "shots": sh,
                "shot_urls": [media_url(p) for p in sh], "dir": NOTAS}

    def notas_stamp(self):
        """mtime de la carpeta notas/: cambia al crear o borrar un archivo, así que delata una
        sesión nueva (o borrada desde afuera) con un solo stat. Lo llama el poll de la ventana;
        listar y parsear todos los JSON cada 2,5 s sería el mismo resultado pagando mucho más."""
        try:
            return os.path.getmtime(NOTAS)
        except OSError:
            return 0

    def get_session(self, sid):
        with timed(f"abrir sesión {sid}", 0.3):
            return self._get_session(sid)

    def _get_session(self, sid):
        return dict(_view(load_session(sid)), paths=self._paths(sid), projects=list_projects())

    def set_project(self, sid, project, tags=None):
        """Pestaña Info: Empresa/Proyecto y tags. Publica, y eso mueve los archivos."""
        kw = {"project": clean_project(project)}
        if tags is not None:
            kw["tags"] = [t for t in (x.strip() for x in re.split(r"[,#]", tags)) if t][:20]
        s = _patch(sid, **kw)
        republish(sid)
        return {"ok": bool(s), "project": kw["project"], "tags": (s or {}).get("tags", [])}

    def copy_text(self, text=""):
        """Copia texto al portapapeles (CF_UNICODETEXT). pywebview no expone clipboard y
        navigator.clipboard no está garantizado en WebView2 con file://, así que se va por
        las API de Win32 directamente."""
        if not text:
            return {"ok": False}
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.OpenClipboard.restype = wintypes.BOOL
        u.EmptyClipboard.restype = wintypes.BOOL
        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = wintypes.HGLOBAL
        k.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k.GlobalUnlock.restype = wintypes.BOOL
        k.GlobalFree.argtypes = [wintypes.HGLOBAL]
        u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u.SetClipboardData.restype = wintypes.HANDLE
        u.CloseClipboard.restype = wintypes.BOOL
        try:
            if not u.OpenClipboard(None):
                return {"ok": False}
            try:
                u.EmptyClipboard()
                data = (text + "\0").encode("utf-16-le")
                h = k.GlobalAlloc(0x0042, len(data))        # GMEM_MOVEABLE | GMEM_ZEROINIT
                if not h:
                    return {"ok": False}
                try:
                    p = k.GlobalLock(h)
                    if not p:
                        return {"ok": False}
                    ctypes.memmove(p, data, len(data))
                    k.GlobalUnlock(h)
                    if not u.SetClipboardData(13, h):        # CF_UNICODETEXT
                        return {"ok": False}
                    h = None                                  # el portapapeles toma posesión
                finally:
                    if h:
                        k.GlobalFree(h)
            finally:
                u.CloseClipboard()
        except Exception as e:
            log.warning("no se pudo copiar al portapapeles", exc_info=True)
            return {"ok": False, "msg": str(e)[:120]}
        return {"ok": True}

    def delete_audio(self, sid):
        """Borra el .wav de auditoría y deja el resto. Un .wav de una hora son ~110 MB."""
        try:
            os.remove(os.path.join(NOTAS, f"{sid}.wav"))
        except OSError:
            pass
        return {"ok": True, "paths": self._paths(sid)}

    def open_path(self, p, select=False):
        """Abre un archivo con el programa del sistema, o lo muestra en el Explorador.
        Solo lo que esté dentro de notas/: la vista es local y de confianza, pero un startfile
        con ruta libre es un agujero gratis y no cuesta nada no dejarlo abierto."""
        p = os.path.abspath(p or "")
        if not in_lib(p) or not os.path.exists(p):
            return {"ok": False}
        if select:
            subprocess.Popen(f'explorer /select,"{p}"')   # explorer devuelve 1 aunque funcione
        else:
            os.startfile(p)
        return {"ok": True}

    # Todo lo que escribe pasa por _patch: leer-modificar-escribir con load/store completos
    # pisaba lo que el widget guardara en el medio (el patch final de una transcripción).
    def save_notes(self, sid, notes):
        ok = bool(_patch(sid, notes=notes))
        republish(sid)
        return {"ok": ok}

    def toggle_fav(self, sid):
        s = _patch(sid, lambda s: s.update(fav=not s.get("fav")))
        return {"ok": bool(s), "fav": bool(s and s.get("fav"))}

    def rename_session(self, sid, name):
        n = clean_name(name)
        s = _patch(sid, name=n) if n else load_session(sid)
        if n:
            republish(sid)                # el slug del archivo sale del nombre
        return {"ok": bool(s), "name": (s or {}).get("name", "")}

    def rename_speaker(self, sid, old, new):
        """«Los demás» -> «Acme» en esta sesión: en los turnos y en el texto plano, que es lo
        que va al modelo, así que el acta siguiente ya sale con el nombre real."""
        new = speaker_label(new)
        if not (old and new) or new == old:
            return {"ok": False}

        def fn(s):
            for t in s.get("turns") or []:
                if t.get("who") == old:
                    t["who"] = new
            for g in s.get("segments") or []:
                if g.get("speaker") == old:
                    g["speaker"] = new
            s["transcript"] = relabel(s.get("transcript") or "", old, new)
        ok = bool(_patch(sid, fn))
        republish(sid)                    # el speaker de los segmentos publicados lo sigue
        return {"ok": ok, "who": new}

    def toggle_done(self, sid, i):
        """Tilde de una acción del acta. Se guarda el índice del bullet en s["done"] y el texto
        del acta no se toca (ver acciones())."""
        def fn(s):
            s["done"] = sorted(set(s.get("done") or []) ^ {int(i)})
        s = _patch(sid, fn)
        return {"ok": bool(s), "done": (s or {}).get("done", [])}

    def pending(self):
        """Las acciones sin tildar de todas las sesiones, para la vista Pendientes. Lee todos
        los JSON, pero solo cuando se abre esa vista."""
        out = []
        for s in iter_sessions():
            done = set(s.get("done") or [])
            out += [{"sid": s["id"], "name": s.get("name") or "Sesión", "date": s.get("date"),
                     "i": i, "who": who, "text": text}
                    for i, who, text in acciones(s.get("summary")) if i not in done]
        return sorted(out, key=lambda x: x["sid"], reverse=True)

    def open_folder(self, sid):
        """La carpeta del proyecto en el Explorador, con la fuente de la sesión seleccionada."""
        s = republish(sid) or load_session(sid)
        lib = s.get("lib") or {}
        if not lib.get("base"):
            return {"ok": False, "msg": "Todavía no está publicada (falta la transcripción)."}
        return self.open_path(_source_paths(lib["dir"], lib["code"], lib["base"])[0], True)

    def test_audio(self, secs=5):
        """¿Entra audio por los dos canales? Unos segundos de cada uno, sin guardar nada: el
        aviso de canal mudo llega al terminar la reunión, y esto lo adelanta a antes de grabar."""
        out = {}

        def cap(k):
            try:
                with com_mta(), default_device(k == "mic").recorder(samplerate=SR, channels=1, blocksize=BLOCK) as r:
                    lv = max(rms(r.record(numframes=BLOCK)) for _ in range(SR * secs // BLOCK))
                out[k] = {"level": round(lv, 4), "ok": lv > VOICE}
            except Exception as e:
                log.warning("prueba de audio %s", k, exc_info=True)
                out[k] = {"level": 0, "ok": False, "msg": str(e)[:120]}
        ts = [threading.Thread(target=cap, args=(k,)) for k in ("mic", "loop")]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        return out

    def delete_session(self, sid):
        # Primero el JSON, que ES la sesión: si no se pudo borrar, no se toca nada más y se dice.
        # Antes el error se tragaba y la UI decía "eliminada" con la sesión todavía en disco.
        try:
            s = load_session(sid)
        except Exception:
            s = {}
        if not remove_session(sid):
            return {"ok": False, "msg": "No se pudo eliminar: el archivo está en uso. "
                                        "Prueba de nuevo en unos segundos."}
        unpublish(s)                      # si no, import_library la resucita
        caps = [lib_path(e["file"]) for e in s.get("events") or [] if e.get("file")]
        for p in [os.path.join(NOTAS, f"{sid}.wav"), os.path.join(NOTAS, f"{sid}.md"),
                  *(chan_path(sid, w) for w in CANALES),
                  *(os.path.join(NOTAS, f"{sid}_{w}.wav") for w in CANALES),          # debug
                  *(os.path.join(NOTAS, f) for f in os.listdir(NOTAS)
                    if f.startswith(f"{sid}_spk"))] + caps:                          # debug
            try:
                _aguanta(os.remove, p)    # la ventana pudo estar sirviéndola recién
            except OSError:   # no existe, o lo está leyendo la transcripción: esa los borra al
                pass          # terminar, porque su _patch final ve que la sesión ya no está
        drop_from_index(sid)
        return {"ok": True}

    def open_project(self, project):
        """El resumen del proyecto con el programa de los .md, o la carpeta si todavía no hay."""
        d = os.path.join(LIB, clean_project(project) or INBOX)
        md = os.path.join(d, "resumen", "proyecto.md")
        return self.open_path(md if os.path.exists(md) else d)

    def project_summary(self, project):
        """F3.1: notas/<proyecto>/resumen/proyecto.md con las actas nuevas desde la última vez.
        A pedido (botón por proyecto), no solo: cada actualización es 1 request de la cuota."""
        project = clean_project(project)
        if not project:
            return {"ok": False, "msg": "La sesión no tiene proyecto (está en la Bandeja)."}
        md = os.path.join(LIB, project, "resumen", "proyecto.md")
        prev = sin_capturas(open(md, encoding="utf-8").read()) if os.path.exists(md) else ""
        est, ss = _estado(project), _actas_de(project)
        hechas = set(est.get("proyecto") or [])

        def fn(c):
            texto, sids = _lote(ss, hechas, getattr(c, "trozo", CHAT_CHARS) - len(prev) - 1500,
                                lambda s: "\nEVENTOS:\n" + eventos_txt(s, s["lib"]["code"]))
            if not sids:
                return None, []
            return chat(c, PROYECTO_SYS, f"PROYECTO: {project}\n\nDOCUMENTO ANTERIOR:\n"
                                         f"{prev or '(vacío)'}\n\nACTAS NUEVAS:\n{texto}"), sids
        try:
            out, sids = con_relevo(fn, self._chat())
        except Exception as e:
            log.exception("resumen del proyecto %s", project)
            return {"ok": False, "msg": humano(e)}
        if not sids:
            return {"ok": True, "msg": "El resumen ya está al día.", "path": md}
        os.makedirs(os.path.dirname(md), exist_ok=True)
        files = {}
        for s in ss:
            files.update(capturas_de(s))
        with open(md, "w", encoding="utf-8") as f:
            f.write(con_capturas(out.strip(), files))
        est["proyecto"] = sorted(hechas | set(sids))
        _guardar_estado(project, est)
        quedan = sum(s["id"] not in est["proyecto"] for s in ss)
        return {"ok": True, "path": md,
                "msg": f"Resumen del proyecto con {len(sids)} acta(s) nueva(s) ✓"
                       + (f" Quedan {quedan}: vuelve a apretarlo." if quedan else "")}

    def project_bugs(self, project):
        """F3.2: bugs/BUG-###.md del proyecto a partir de las actas nuevas (1 request)."""
        project = clean_project(project)
        if not project:
            return {"ok": False, "msg": "La sesión no tiene proyecto (está en la Bandeja)."}
        est, ss = _estado(project), _actas_de(project)
        hechas = set(est.get("bugs") or [])
        prev = "\n\n".join(t[:800] for t in bugs_de(project).values()) or "(ninguno)"

        def fn(c):
            texto, sids = _lote(ss, hechas, getattr(c, "trozo", CHAT_CHARS) - len(prev) - 1500,
                                lambda s: "\nEVENTOS:\n" + eventos_txt(s, s["lib"]["code"]))
            if not sids:
                return None, []
            return chat(c, BUGS_SYS, f"BUGS EXISTENTES:\n{prev}\n\nACTAS NUEVAS:\n{texto}"), sids
        try:
            out, sids = con_relevo(fn, self._chat())
        except Exception as e:
            log.exception("bugs del proyecto %s", project)
            return {"ok": False, "msg": humano(e)}
        if not sids:
            return {"ok": True, "msg": "Los bugs ya están al día."}
        escritos = apply_bugs(project, out)
        est["bugs"] = sorted(hechas | set(sids))
        _guardar_estado(project, est)
        quedan = sum(s["id"] not in est["bugs"] for s in ss)
        return {"ok": True, "bugs": escritos,
                "msg": (f"{len(escritos)} bug(s) nuevos o actualizados ✓" if escritos
                        else "Sin bugs nuevos en esas actas ✓")
                       + (f" Quedan {quedan} actas: vuelve a apretarlo." if quedan else "")}

    def publish_all(self):
        """Configuración → «Publicar todas las sesiones»: las de antes del árbol van a la
        Bandeja, y de ahí se clasifican."""
        n = sum(bool(republish(s["id"])) for s in list(iter_sessions()))
        return {"ok": True, "msg": f"{n} sesiones publicadas en notas/ ✓"}

    def retry_transcription(self, sid):
        if not (os.path.exists(chan_path(sid, "mic")) or os.path.exists(chan_path(sid, "loop"))):
            return {"ok": False, "msg": "El audio ya no está disponible."}
        # pedido a mano: vuelve a tener todos los automáticos
        if not claim(sid, manual=True):
            return {"ok": False, "msg": "Ya se está transcribiendo." if os.path.exists(spath(sid))
                    else "La sesión ya no está."}
        threading.Thread(target=do_transcription, args=(sid,), daemon=True).start()
        return {"ok": True}

    def resync(self, sid):
        """Le pone tiempos a una sesión vieja volviendo a transcribir el .wav guardado.
        Hasta esta versión la transcripción se guardaba como texto plano y los tiempos que
        devolvía Whisper se tiraban, así que esas sesiones no pueden seguir el audio y no hay
        forma de recuperar los tiempos salvo preguntando de nuevo.
        El .wav es la MEZCLA de los dos canales: esto NO separa hablantes, y por eso la UI avisa
        que la separación se pierde antes de dejarte confirmar. No toca notas, resumen ni chat."""
        wav = os.path.join(NOTAS, f"{sid}.wav")
        if not os.path.exists(wav):
            return {"ok": False, "msg": "Esta sesión no tiene audio guardado."}
        if not _patch(sid, pid=os.getpid(), stage="Sincronizando…"):
            return {"ok": False, "msg": "La sesión ya no está."}
        try:
            total, cnt = n_chunks(wav_frames(wav)), [0]

            def done():
                cnt[0] += 1
                set_stage(sid, f"Sincronizando… {cnt[0]}/{total}")

            segs = transcribe_channel(self._client(), wav_chunks([wav]), "", done)
        except Exception as e:
            log.exception("sincronizar %s", sid)
            _patch(sid, stage=None)
            return {"ok": False, "msg": humano(e)}
        _patch(sid, turns=dialog_turns(segs), transcript=format_dialog(segs), stage=None,
               segments=seg_dicts(segs), asr=ASR)
        return {"ok": True}

    def summarize(self, sid):
        """Reintento manual: lo normal es que el resumen ya esté (auto_summary al transcribir)."""
        s = load_session(sid)
        if not s.get("transcript") and not s.get("notes"):
            return {"ok": False, "msg": "Nada que resumir."}
        _patch(sid, pid=os.getpid())       # el dueño del trabajo en curso es este proceso
        try:
            c = self._chat()
            text = summarize_text(c, s.get("notes", ""), s.get("transcript", ""),
                                  lambda i, n: set_stage(sid, f"Resumiendo… {i}/{n}"), cuando(s))
        except Exception as e:
            log.exception("resumen de %s", sid)
            _patch(sid, stage=None, sum_error=humano(e))
            return {"ok": False, "msg": humano(e)}
        s = store_summary(sid, text, marca_relevo(c)) or {}
        return {"ok": True, "summary": s.get("summary", ""), "name": s.get("name", "")}

    def minuta(self, sid):
        """La minuta formal para enviar. A mano y no automática: se pide cuando se va a mandar,
        y así no gasta cuota en reuniones donde no hace falta. Sale del acta: sin acta, primero
        el acta."""
        s = load_session(sid)
        if not s.get("summary"):
            r = self.summarize(sid)
            if not r["ok"]:
                return r
            s = load_session(sid)
        s = republish(sid) or s           # la minuta cita el S### de la sesión publicada
        _patch(sid, pid=os.getpid(), stage="Redactando minuta…")
        try:
            text = minuta_text(self._chat(), s)
        except Exception as e:
            log.exception("minuta de %s", sid)
            _patch(sid, stage=None, min_error=humano(e))
            return {"ok": False, "msg": humano(e)}
        text = con_antecedentes(text, antecedentes(s))
        _patch(sid, minuta=text, stage=None, min_error=None)
        republish(sid)
        return {"ok": True, "minuta": text}

    def ask(self, sid, q):
        s = load_session(sid)
        if not s.get("transcript"):
            return {"ok": False, "msg": "Esta sesión no tiene transcripción."}
        try:
            a = ask_text(self._chat(), dialog_timed(s), q, s.get("chat"))
        except Exception as e:
            log.exception("chat de %s", sid)
            return {"ok": False, "msg": humano(e)}
        # la lista se relee dentro del lock: la leída ANTES de la llamada al LLM perdía la
        # respuesta de otra pregunta que terminara en el medio
        _patch(sid, lambda s: s.update(chat=(s.get("chat") or []) + [{"q": q, "a": a}]))
        return {"ok": True, "a": a}

    def clear_chat(self, sid):
        """«Borrar conversación»: el chat vuelve a empezar, sin historial."""
        _patch(sid, chat=[])
        return {"ok": True}


def set_dpi_aware():
    """Solo en el proceso de la ventana: sin esto Windows virtualiza el tamaño (le miente al
    proceso) y WebView2 igual renderiza a la escala del monitor, así que el viewport CSS queda
    a 1/escala y la UI se corta. El widget Tk se deja sin tocar: sus coordenadas son fijas y
    virtualizado se ve del tamaño correcto."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)               # PER_MONITOR_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            log.warning("sin DPI awareness", exc_info=True)


def window_size():
    """Con set_dpi_aware() puesta, WinForms ya escala lo que se le pide: se le pasan px
    LÓGICOS. Solo hay que acotarlos al escritorio lógico (físico / escala) para no pedir
    una ventana más grande que la pantalla."""
    u = ctypes.windll.user32
    s = (u.GetDpiForSystem() or 96) / 96.0
    lw, lh = u.GetSystemMetrics(0) / s, u.GetSystemMetrics(1) / s
    w, h = min(1040, int(lw * .94)), min(680, int(lh * .92))
    return w, h, (min(760, w), min(520, h))


def window_main():
    global MEDIA_BASE
    h = take_lock()           # dos procesos --window pueden llegar aquí; solo uno gana el mutex
    if not h:
        focus_window()        # ya estaba abierta (acceso del menú Inicio): traerla al frente
        return
    set_dpi_aware()
    try:
        n = import_library()          # notas/ copiada de otra instalación: que aparezca
        if n:
            log.info("importadas %d sesiones de notas/", n)
    except Exception:
        log.exception("importar notas/")
    try:
        MEDIA_BASE = start_media_server()
    except OSError:           # sin servidor la ventana funciona igual, sin audio ni capturas
        log.exception("no se pudo abrir el servidor de medios")
    threading.Thread(target=auto_retry, daemon=True).start()   # lo que el widget dejó a medias
    import webview
    w, ht, mn = window_size()
    webview.create_window("TakeMyNotes", res("ui/index.html"), js_api=Api(),
                          width=w, height=ht, min_size=mn)
    try:
        webview.start()
    finally:
        _k32().CloseHandle(h)


def selftest():
    # bloque E (17/12): una sola versión, la de CHANGELOG.md (desde el repo: el .exe no lo lleva)
    if not getattr(sys, "frozen", False):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "CHANGELOG.md"),
                  encoding="utf-8") as f_:
            cl_ = re.search(r"^## \[(\d[\d.]*)\]", f_.read(), re.M)
        assert cl_ and cl_.group(1) == VERSION, (VERSION, cl_ and cl_.group(1))
    # íconos del widget: del tamaño pedido en cada escala, y el mismo objeto la segunda vez
    for name in ("mic", "mic_off", "shot", "pause", "play", "ask", "note", "gear",
                 "expand", "quit", "record", "stop"):
        for scale in (1.0, 1.5, 2.0):
            image = widget_icon(name, "#123456", 24, scale)
            assert image.size == (round(24*scale), round(24*scale))
            assert image is widget_icon(name, "#123456", 24, scale)

    # diagnóstico: la causa de un error en palabras, debajo del traceback
    assert "desconectó" in causa(RuntimeError("Error 0x88890004"))
    assert "Privacidad" in causa(RuntimeError("Error 0x80070005"))
    e_ = PermissionError(13, "x"); e_.winerror = 32
    assert "otro proceso" in causa(e_)
    e_ = OSError(28, "No space left on device")
    assert causa(e_) == "disco lleno" and causa(ValueError("raro")) == "" and causa(None) == ""
    assert "260" in causa(FileNotFoundError(2, "x", "C:\\" + "a" * 250))
    try:
        raise RuntimeError("Error 0x88890004")
    except RuntimeError:
        rec_ = logging.LogRecord("tmn", logging.ERROR, "", 0, "captura", None, sys.exc_info())
    assert "Causa probable: se desconectó" in _Formato("%(message)s").format(rec_)
    # modo diagnóstico: cada paso con su tiempo, solo si está prendido
    vistos = []
    h_ = logging.Handler(); h_.emit = lambda r: vistos.append(r.getMessage()); log.addHandler(h_)
    apply_debug({"debug": False})
    with timed("paso"):
        pass
    assert vistos == [], "apagado no anota"
    apply_debug({"debug": True})
    with timed("paso"):
        pass
    with timed("rápido", 5):
        pass
    try:
        with timed("roto"):
            1 / 0
    except ZeroDivisionError:
        pass
    assert vistos[0].startswith("paso: 0.") and len(vistos) == 2 and "roto: falló" in vistos[1]
    apply_debug({}); log.removeHandler(h_)
    # relevo de modelo: solo salta a uno que la cuenta ve de verdad, y no da vueltas en círculo
    global CHAT
    ns = __import__("types").SimpleNamespace
    fake = ns(models=ns(list=lambda: ns(data=[ns(id=CHAT_ALT[-1])])))
    prev = CHAT
    logging.disable(logging.WARNING)  # si no, el test avisa de un relevo que no ha pasado
    # 429 por minuto vs 429 del día: el primero se espera, el segundo va derecho al relevo
    tpd = Exception("Error code: 429 - {'message': 'Rate limit reached ... on tokens per day "
                    "(TPD): Limit 200000, Used 199327'}")
    tpd.status_code = 429
    dia_gemini = Exception("429 RESOURCE_EXHAUSTED quota_metric "
                           "GenerateRequestsPerDayPerProjectPerModel")
    dia_gemini.status_code = 429
    minuto = Exception("Error code: 429 - rate limit on tokens per minute (TPM)")
    minuto.status_code = 429
    assert not _retryable(tpd) and not _retryable(dia_gemini)
    assert _retryable(minuto)
    caido = Exception("boom"); caido.status_code = 503
    assert _retryable(caido)
    # Groq preferido con relevo: el 429 por minuto se espera las 4 veces, no se va a Gemini a la 2ª
    n_ = []
    def _crea(**k):
        n_.append(1)
        if len(n_) < 4:
            raise minuto
        return ns(choices=[ns(finish_reason="stop", message=ns(content="ok"))])
    gq = ns(modelo="openai/gpt-oss-120b", relevo=object(), chat=ns(completions=ns(create=_crea)))
    zz, time.sleep = time.sleep, lambda s: None
    try:
        assert chat(gq, "s", "u") == "ok" and len(n_) == 4
    finally:
        time.sleep = zz

    # 404 en el único intento: el reemplazo tiene el suyo, y el cliente anota quién escribió
    class E404(Exception):
        status_code = 404
    ida = []
    def _crea404(model, **kw):
        ida.append(model)
        if len(ida) == 1:
            raise E404()
        return ns(choices=[ns(finish_reason="stop", message=ns(content="ok"))])
    CHAT = "retirado"
    g4 = ns(modelo=CHAT, models=ns(list=lambda: ns(data=[ns(id=CHAT_ALT[-1])])),
            chat=ns(completions=ns(create=_crea404)))
    assert chat(g4, "s", "u", tries=1) == "ok" and ida == ["retirado", CHAT_ALT[-1]]
    assert g4.modelo == CHAT_ALT[-1]
    CHAT = prev

    assert switch_chat(fake) and CHAT == CHAT_ALT[-1]
    assert not switch_chat(fake)      # ya estamos en el único que existe: no hay a dónde saltar
    assert not switch_chat(ns(models=ns(list=lambda: 1 / 0)))   # sin lista de modelos, no inventa
    logging.disable(logging.NOTSET)
    CHAT = prev

    a = np.array([0.5, -0.5, 0.5], "float32")
    assert abs(np.abs(cleanup(a)).max() - 0.9) < 1e-4
    assert len(mix_arrays(np.zeros(0, "float32"), np.zeros(0, "float32"))) == 0
    d = format_dialog([(2.0, "Los demás", "hola"), (0.5, "Yo", "buenas"), (1.0, "Yo", "qué tal")])
    assert d == "Yo: buenas qué tal\n\nLos demás: hola", d
    assert format_dialog([(1.0, "", "hola"), (2.0, "", "qué tal")]) == "hola qué tal"

    # turnos con tiempo: es lo que le deja a la ventana saltar el audio a una línea
    t = dialog_turns([(2.0, "Los demás", "hola"), (0.5, "Yo", "buenas"), (1.04, "Yo", "qué tal")])
    assert t == [{"t": 0.5, "who": "Yo", "text": "buenas qué tal"},
                 {"t": 2.0, "who": "Los demás", "text": "hola"}], t
    assert dialog_turns([]) == [] and dialog_turns([(1.0, "Yo", "")]) == []
    # el tiempo de un turno es el del PRIMER segmento, no el del último que se le pegó
    assert dialog_turns([(9.0, "Yo", "a"), (11.0, "Yo", "b")])[0]["t"] == 9.0

    # Range del <audio>: sin esto, mover la aguja baja los 128 MB del WAV antes de sonar
    assert byte_range(None, 100) == (0, 99, False)
    assert byte_range("bytes=0-", 100) == (0, 99, False)     # todo el archivo: no es parcial
    assert byte_range("bytes=10-19", 100) == (10, 19, True)
    assert byte_range("bytes=90-999", 100) == (90, 99, True)  # se recorta al tamaño real
    assert byte_range("bytes=-20", 100) == (80, 99, True)     # sufijo: los últimos N
    assert byte_range("bytes=50-10", 100) == (0, 99, False)   # al revés: el archivo entero
    assert byte_range("bytes=abc", 100) == (0, 99, False)     # basura: el archivo entero
    assert byte_range("bytes=0-0", 100) == (0, 0, True)       # un solo byte, es válido
    assert byte_range("bytes=0-99", 0) == (0, 0, False)       # archivo vacío
    assert n_chunks(0) == 1                                       # el total del progreso
    assert n_chunks(SR * CHUNK_SECS + 1) == 2

    # eco: el micro captó los parlantes, así que la misma frase salió en los dos canales
    segs = [(0.0, "Yo", "esperemos que nos lo resuelvan pronto porque están amarradas"),
            (1.2, "Los demás", "que nos lo resuelvan pronto porque están amarradas allá"),
            (30.0, "Yo", "esto lo dije yo solo y nadie más lo dijo"),
            (60.0, "Yo", "ok")]                                  # corto: se deja siempre
    vistos = []
    h_ = logging.Handler(); h_.emit = lambda r: vistos.append(r.getMessage()); log.addHandler(h_)
    apply_debug({"debug": True})
    kept, echo, aporte = drop_echo(segs, "Yo")
    apply_debug({}); log.removeHandler(h_)
    assert [t for t, _, _ in kept] == [1.2, 30.0, 60.0], kept    # se queda la copia del loopback
    assert vistos == ["eco: 0s 'esperemos que nos lo resuelvan pronto porque están amarradas' "
                      "<- 1s 'que nos lo resuelvan pronto porque están amarradas allá'"], vistos
    assert 0.4 < echo < 0.5 and aporte > ECHO_MIN, (echo, aporte)  # hablás: se separa
    twins = [(t, l, "los dos canales dicen exactamente lo mismo") for t, l in
             ((0.0, "Yo"), (0.5, "Los demás"), (10.0, "Yo"), (10.4, "Los demás"))]
    _, echo, aporte = drop_echo(twins, "Yo")
    assert echo == 1.0 and aporte == 0.0, (echo, aporte)         # gemelos: nada que separar
    # micro sucio pero con algo propio (el otro habla el 80% y vos poco): sigue separando
    mostly = []
    for i in range(3):
        frase = f"frase numero {i} que dijo el otro y el micro también captó de los parlantes"
        mostly += [(i * 20.0, "Los demás", frase), (i * 20.0 + 0.4, "Yo", frase)]
    mostly.append((70.0, "Yo", "esto lo dije yo solo y nadie más lo dijo en toda la reunión"))
    _, echo, aporte = drop_echo(mostly, "Yo")
    assert echo > ECHO_DUP and aporte > ECHO_MIN, (echo, aporte)
    # eco tardío (caso real, sesión 20260819_103448): el loopback trae UN segmento de 149 a 158
    # y el eco de su última frase se transcribe en el micro a los 159.2. Mirando solo el
    # arranque quedan a 10.2 s y con ±6 s se colaba, atribuido a quien graba.
    tarde = [(149.0, "Los demás", "bueno no lo manejamos así pero si es que lo queremos manejar",
              158.0),
             (159.2, "Yo", "bueno no lo manejamos así pero sí así lo queremos así debería", 164.0),
             (200.0, "Yo", "eso lo dije yo y no lo había dicho nadie antes en la reunión", 205.0)]
    kept, _, _ = drop_echo(tarde, "Yo")
    assert [x[0] for x in kept] == [149.0, 200.0], kept
    lejos = [(10.0, "Yo", "esto lo digo yo antes de que el otro abra la boca", 15.0),
             (40.0, "Los demás", "esto lo digo yo antes de que el otro abra la boca", 45.0)]
    assert drop_echo(lejos, "Yo")[0][0][1] == "Yo"   # intervalos que no se tocan: no es eco

    parts = split_text("a\n\n" + "b" * 30, limit=20)             # el resumen va por tramos
    assert all(len(p) <= 20 for p in parts), parts               # ninguno excede el request
    assert "".join(p.replace("\n", "") for p in parts) == "a" + "b" * 30, parts
    assert split_text("") == [] and split_text("corto") == ["corto"]

    # la hora que se lista es la del INICIO (el sid), no la del stop, que llega hasta 1 h después
    assert session_start("20260819_120427").strftime("%Y-%m-%d %H:%M") == "2026-08-19 12:04"
    assert session_start("basura").year >= 2024          # y un id raro no puede tumbar el guardado

    assert _unprotect(_protect("gsk_prueba_ñ")) == "gsk_prueba_ñ"   # DPAPI ida y vuelta

    # sin alternancia de hablantes la etiqueta no corta nunca: sin tope, toda la reunión salía
    # en UN turno (sesiones 20260820_110443 y 20260821_091700, 42 KB y 30 KB de un solo bloque)
    uno = [(float(i), "", "x" * 100, float(i) + 1) for i in range(20)]
    t = dialog_turns(uno)
    assert len(t) > 1 and all(len(x["text"]) <= TURN_CHARS for x in t), [len(x["text"]) for x in t]
    assert [x["t"] for x in t] == sorted(x["t"] for x in t)      # cada corte con su tiempo real
    assert "".join(x["text"] for x in t).replace(" ", "") == "x" * 2000   # no se pierde texto
    # y la alternancia normal sigue juntando: dos segmentos seguidos del mismo son un turno
    dos = [(0.0, "Yo", "hola", 1.0), (1.0, "Yo", "que tal", 2.0), (2.0, "Otro", "bien", 3.0)]
    assert [(x["who"], x["text"]) for x in dialog_turns(dos)] == [("Yo", "hola que tal"),
                                                                 ("Otro", "bien")]

    assert idle_state(0) == "" and idle_state(IDLE_WARN - 1) == ""
    assert idle_state(IDLE_WARN + 1) == "warn"
    assert idle_state(IDLE_WARN + IDLE_STOP + 1) == "stop"

    assert fts_query('presu*puesto "mkt:') == '"presu"* "puesto"* "mkt"*'
    assert fts_query("  ") == ""
    if lock_held():                          # la app está corriendo: nadie más puede tomarlo
        assert take_lock() is None
    else:
        h = take_lock()
        assert h and lock_held() and take_lock() is None
        _k32().CloseHandle(h)
        assert not lock_held()               # el SO lo destruye al cerrar el handle
    assert lock_held(WIDGET_MUTEX) == lock_held(WIDGET_MUTEX)   # ventana y widget, mutex distintos

    # el modelo alucina sobre el silencio ("Gracias." en cada ventana de 30 s muda) y no lo avisa
    # por ningún campo de la respuesta: lo que lo delata es que ahí el canal no tiene señal
    voz = np.zeros(SR * 60, "float32")
    voz[SR * 10:SR * 12] = 0.4                       # habla entre el segundo 10 y el 12
    voz[SR * 30:] = 0.002                            # y de ahí en adelante, ruido de sala
    assert has_voice(voz, 10, 12) and not has_voice(voz, 30, 59.98)
    assert not has_voice(voz, 0, 2) and has_voice(voz, 9, 13)   # el tramo que roza la voz se queda
    assert has_voice(None, 0, 30) and has_voice(np.zeros(0, "float32"), 0, 30)   # sin canal, no filtra
    assert has_voice(voz, 11, 11)                    # tramo de duración 0: mira al menos 1 muestra
    assert has_voice(voz, 1e9, 1e9 + 30)             # fuera del audio: nada que juzgar, no filtra
    segs = _segments({"segments": [{"start": 30, "end": 59.9, "text": " Gracias."}]})
    assert segs == [(30.0, 59.9, "Gracias.")], segs  # y el end es lo que se compara con el audio

    # el caso 20260831_120332: 38 min de silencio digital con un chasquido al arrancar. Con el
    # pico, ese click daba por buenas las tres guardas y el acta salió vacía.
    click = np.zeros(SR * 60, "float32")
    click[SR // 2] = 0.72                            # un solo sample, como el pop de arranque
    assert float(np.abs(click).max()) > VOICE        # el pico decía "hay voz"...
    assert rms(click[:BLOCK]) < VOICE                # ...y el rms del bloque no
    assert not has_voice(click, 0, 30)               # el tramo con el click sigue siendo silencio
    assert rms(np.zeros(0, "float32")) == 0.0        # canal vacío: no revienta

    # un canal mudo lo dice la FRACCIÓN de bloques con voz, no cuántos: 20 bloques con ruido son
    # nada en una hora y son la reunión entera en dos minutos
    assert canal_mudo(20, 18000) and not canal_mudo(20, 60)
    assert canal_mudo(0, 0)                          # sin bloques escritos: mudo, no división por 0
    assert not canal_mudo(int(0.39 * 1000), 1000)    # 39%: el peor de las 13 sesiones buenas
    assert canal_mudo(int(0.047 * 1000), 1000)       # 4.7%: la sesión muda

    assert shade("#808080", .5) == "#404040" and shade("#ffffff", 2) == "#ffffff"   # clampea

    # Distribución del pill: los botones no se pisan y ningún halo se sale por una esquina.
    # A ojo no se nota (el halo solo aparece 140 ms al tocar), así que va acá: es geometría pura.
    W, H, R, V = Widget.W, Widget.H, Widget.R, vars(Widget)
    areas = {k: (V[k] - Widget.HALO, V[k] + Widget.HALO)
             for k in ("MIC", "SHOT", "PAUSE", "ASK", "NOTE", "GEAR", "EXPAND", "QUIT")}
    areas["REC"] = (Widget.REC - Widget.RECR, Widget.REC + Widget.RECR)
    for a, b in ((a, b) for a in areas for b in areas if a < b):
        gap = max(areas[a][0], areas[b][0]) - min(areas[a][1], areas[b][1])
        assert gap >= 0, f"{a} y {b} se pisan {-gap} px"
    for k, (lo, hi) in areas.items():
        for x in (lo, hi):
            for y in (14, 40):               # alto del halo, y del círculo de grabar
                assert in_pill(x, y, W, H, R), f"el halo de {k} se sale del pill en ({x},{y})"
    # y el bloque del reloj no puede llegar a meterse debajo del primer botón
    assert Widget.CLOCK + 103 <= min(areas["MIC"]), "el estado se solapa con el micro"
    assert Widget.SEP == (areas["ASK"][1] + areas["NOTE"][0]) // 2, \
        "el separador tiene que quedar centrado entre los dos grupos, no pegado a uno"
    assert in_pill(Widget.GRIP - 2, 21, W, H, R), "el asa de arrastre se sale por la izquierda"
    assert Widget.TAB_W < Widget.W and Widget.EAR <= Widget.R

    assert not _stale({"status": "pending", "pid": os.getpid()})
    dead = {"status": "pending", "pid": 999999999}    # no es múltiplo de 4: PID imposible
    assert _stale(dead) and _view(dead)["status"] == "error"
    assert not _stale({"status": "done", "pid": 999999999})
    busy = {"status": "done", "stage": "Resumiendo… 2/4", "pid": 999999999}
    assert _stale(busy) and _view(busy)["stage"] == ""   # un resumen huérfano no gira para siempre
    assert not _stale({"status": "done", "stage": "", "pid": 999999999})
    assert _acta_huerfana(dict(busy, transcript="hola")), "se cerró resumiendo: se retoma"
    assert not _acta_huerfana(dict(busy, transcript="hola", summary="ACTA"))
    assert not _acta_huerfana({"status": "done", "stage": "Resumiendo…", "pid": os.getpid(),
                               "transcript": "hola"}), "la está resumiendo un proceso vivo"
    # capturas en los .md: una imagen por captura citada, y el modelo no las ve ni las duplica
    fl = {"S001/E001": "S001/captura-001.png", "S002/E003": "S002/captura-003.png"}
    doc = con_capturas("## Decisiones\n- prefijo IoT (S001, S001/E001)\n- otra S001/E001 y S009/E1"
                       "\n- diagrama S002/E003", fl)
    assert doc == ("## Decisiones\n- prefijo IoT (S001, S001/E001)\n![](../media/S001/captura-001.png)"
                   "\n- otra S001/E001 y S009/E1\n- diagrama S002/E003\n"
                   "![](../media/S002/captura-003.png)\n"), doc
    assert "![](" not in sin_capturas(doc) and con_capturas(doc, fl) == doc, "rehacerlo no duplica"

    global LIB, NOTAS, SETTINGS_PATH         # todo de juguete, no toca las notas reales
    import tempfile

    # 4: lo que estaba suelto en notas/ pasa a notas/.app y las capturas viejas a eventos
    LIB = tempfile.mkdtemp(); NOTAS = os.path.join(LIB, ".app")
    store_session({"id": "20260101_100000", "name": "vieja"})
    for f in ("20260101_100000.json", "20260101_100000.wav", "20260101_100000_shot01.png",
              "20260101_100000_shot02.png", "takemynotes-widget.log", "mio.txt"):
        src = os.path.join(NOTAS, f)
        if not os.path.exists(src):
            open(src, "w").close()
        os.replace(src, os.path.join(LIB, f))
    migrate_app_dir()
    assert sorted(os.listdir(LIB)) == [".app", "mio.txt"], os.listdir(LIB)
    s_ = load_session("20260101_100000")
    assert [(e["id"], e["offset"], e["file"]) for e in s_["events"]] == [
        ("E001", None, ".app/20260101_100000_shot01.png"),
        ("E002", None, ".app/20260101_100000_shot02.png")], s_["events"]
    assert os.path.exists(os.path.join(LIB, s_["events"][1]["file"]))
    antes = {f: os.path.getmtime(os.path.join(NOTAS, f)) for f in os.listdir(NOTAS)}
    migrate_app_dir()                                   # otra vez: no cambia nada
    assert antes == {f: os.path.getmtime(os.path.join(NOTAS, f)) for f in os.listdir(NOTAS)}

    LIB = tempfile.mkdtemp(); NOTAS = os.path.join(LIB, ".app")
    os.makedirs(NOTAS)
    SETTINGS_PATH = os.path.join(LIB, "settings.json")

    save_settings({"keep_audio": True, "label_speakers": False, "theme": "light", "key": "gsk_x",
                   "ask_record": False})   # el widget del test no abre el micro real
    st = load_settings()                     # ida y vuelta por disco, con la key cifrada
    assert st["key"] == "gsk_x" and st["keep_audio"] and not st["label_speakers"]
    assert dark_mode("dark") and not dark_mode("light")
    assert isinstance(dark_mode("auto"), bool)          # lo dice el registro de Windows
    assert speaker_label(" Eric  Vaz ") == "Eric Vaz"      # etiqueta de hablante para la UI
    assert ":" not in speaker_label("Eric: jefe"), "un ':' rompería el parseo de la burbuja"
    assert speaker_label("x" * 40) == "x" * 24 and speaker_label(None) == ""
    assert clean_name("  Junta\nde   ventas ") == "Junta de ventas"   # misma regla que la UI
    assert clean_name("x" * 120) == "x" * 80 and clean_name(None) == ""
    assert "key" not in load_json(SETTINGS_PATH), "la key nunca va en claro al disco"

    # Gemini opcional: solo cambia con qué se RESUME, y la de Groq sigue igual para Whisper
    c = chat_client({"key": "gsk_x"})
    assert (c.modelo, c.trozo) == (CHAT, CHAT_CHARS)
    assert c.relevo is None                  # con una sola key no hay a quién pasarle el trabajo
    c = chat_client({"key": "gsk_x", "gemini_key": "AIza_x"})
    assert (c.modelo, c.trozo, c.tope) == (GEMINI_CHAT, GEMINI_CHARS, GEMINI_OUT)
    assert str(c.base_url).startswith(GEMINI_URL[:40]), c.base_url
    cadena, x = [], c
    while x is not None:
        cadena.append(x.modelo); x = x.relevo
    assert cadena == GEMINI_ALT + [CHAT], cadena      # los Gemini en orden, y Groq al final
    x = chat_client({"gemini_key": "AIza_x"})    # sin key de Groq: la cadena termina en Gemini
    while x.relevo is not None:
        x = x.relevo
    assert x.modelo == GEMINI_ALT[-1]
    # modelo fijado a mano: manda sobre el preferido, pero el relevo entra con el suyo, que es
    # el único que se sabe que existe (si el nombre elegido está mal, el relevo tiene que salvar)
    c2 = chat_client({"key": "gsk_x", "gemini_key": "AIza_x", "chat_model": "gemini-otro"})
    assert c2.modelo == "gemini-otro" and c2.relevo.modelo == GEMINI_ALT[0]
    assert chat_client({"key": "gsk_x", "chat_model": "  otro  "}).modelo == "otro"
    # un modelo de Groq elegido con las dos keys: resume Groq, Gemini de relevo
    c3 = chat_client({"key": "gsk_x", "gemini_key": "AIza_x", "chat_model": "openai/gpt-oss-120b"})
    assert (c3.modelo, c3.trozo, c3.relevo.modelo) == ("openai/gpt-oss-120b", CHAT_CHARS, GEMINI_CHAT)
    assert c3.relevo.relevo is None, "el relevo no tiene relevo: no da vueltas en círculo"

    # el relevo repite el trabajo entero con el otro proveedor, no lo continúa a medias
    vistos = []
    def falla_con_gemini(cl, *a):
        vistos.append(cl.modelo)
        if cl.modelo.startswith("gemini"):
            raise RuntimeError("cuota diaria agotada")
        return "acta"
    assert con_relevo(falla_con_gemini, c, "notas", "texto", None) == "acta"
    assert vistos == GEMINI_ALT + [CHAT] and c.respondio == CHAT, vistos
    vistos.clear()                           # Lite con 503: contesta el segundo, no se va a Groq
    def solo_lite_falla(cl, *a):
        vistos.append(cl.modelo)
        if cl.modelo == GEMINI_CHAT:
            raise RuntimeError("503")
        return "acta"
    assert con_relevo(solo_lite_falla, c, "n", "t", None) == "acta"
    assert vistos == GEMINI_ALT[:2] and c.respondio == GEMINI_ALT[1], vistos
    # 17/12: soundcard espera audio de a 20 ms como mínimo, no de a 0,75 (15 % de un núcleo)
    with com_mta():
        import soundcard.mediafoundation as mf
    t0 = time.perf_counter()
    mf.time.sleep(0.0007)
    assert mf.time is _SC_TIME and time.perf_counter() - t0 >= 0.018 and mf.time.time is time.time
    # auditoría 17/12: Gemini colgado no se reintenta (ni el último, sin relevo), y el título
    # también pasa por la cadena
    class APITimeoutError(Exception):
        pass
    llamadas = []
    def colgado(**kw):
        llamadas.append(kw["model"])
        raise APITimeoutError("timed out")
    def responde(**kw):
        llamadas.append(kw["model"])
        return ns(choices=[ns(message=ns(content="Junta de ventas"), finish_reason="stop")])
    solo = ns(chat=ns(completions=ns(create=colgado)), modelo=GEMINI_CHAT, relevo=None)
    try:
        chat(solo, "s", "u")
        raise AssertionError("tenía que propagar")
    except APITimeoutError:
        pass
    assert llamadas == [GEMINI_CHAT], llamadas
    llamadas.clear()
    solo.relevo = ns(chat=ns(completions=ns(create=responde)), modelo=GEMINI_ALT[1], relevo=None)
    assert name_session(solo, "Yo: hola") == "Junta de ventas" and llamadas == GEMINI_ALT[:2]
    def siempre_falla(cl, *a):
        raise RuntimeError("los dos caídos")
    try:                                     # sin relevo, el error sube: no se traga en silencio
        con_relevo(siempre_falla, c.relevo, "n", "t", None)
        raise AssertionError("tenía que propagar")
    except RuntimeError:
        pass
    save_settings({"keep_audio": True, "label_speakers": False, "theme": "light",
                   "key": "gsk_x", "gemini_key": "AIza_x"})   # el theme lo lee un assert de abajo
    raw = load_json(SETTINGS_PATH)
    assert "gemini_key" not in raw and raw.get("gemini_key_enc"), "la de Gemini también cifrada"
    assert load_settings()["gemini_key"] == "AIza_x"
    # una reunión de una hora cabe entera en Gemini: sin trocear no hay contexto que se pierda
    assert len(split_text("x" * 50000, GEMINI_CHARS)) == 1

    store_session({"id": "s0", "name": "Café ñandú", "transcript": "acción"})
    assert load_session("s0")["name"] == "Café ñandú"
    assert not [f for f in os.listdir(NOTAS) if f.endswith(".tmp")]   # sin temporales sueltos
    os.remove(spath("s0"))
    store_session({"id": "s1", "name": "Junta de ventas",
                   "transcript": "hay que subir el presupuesto de marketing"})
    store_session({"id": "s2", "name": "Otra cosa", "transcript": "el clima estuvo raro"})
    hits = search_index("presupuesto marketing")          # 2 palabras separadas en el texto
    assert [h[0] for h in hits] == ["s1"], hits
    assert "presupuesto" in hits[0][1]                    # el fragmento trae la palabra
    assert [h[0] for h in search_index("junta")] == ["s1"]        # busca en el título
    assert [h[0] for h in search_index("Presu")] == ["s1"]        # prefijo, sin importar mayúsculas
    assert search_index("presupuesto clima") == []                # AND, no OR

    api = Api()                                                   # la capa que consume la UI
    th = load_settings()["theme"]                                 # posición del widget:
    api.save_settings(True, True, "", "raro")                     # 17/12: el tema por defecto
    assert load_settings()["theme"] == "dark"                     # es oscuro (aspecto DevFlow)
    assert api.save_settings(True, True, "", th, edge="left")["edge"] == "left"
    assert api.save_settings(True, True, "", th, edge="arriba")["edge"] == "left"   # inválido: no toca
    assert api.save_settings(True, True, "", th)["edge"] == "left"                  # None: no toca
    api.save_settings(True, True, "", th, edge="top")
    assert [m["id"] for m in api.list_sessions()] == ["s2", "s1"]  # más nueva primero
    assert api.search("presupuesto")[0]["id"] == "s1"
    assert api.search("  ")[0]["id"] == "s2"                       # búsqueda vacía = listado
    api.save_notes("s1", "ojo con el gasto")
    assert load_session("s1")["notes"] == "ojo con el gasto"
    api.rename_session("s1", "  Junta Q3  ")
    assert load_session("s1")["name"] == "Junta Q3"
    assert api.search("gasto")[0]["id"] == "s1"                    # las notas también se indexan
    assert api.retry_transcription("s1")["ok"] is False            # ya no queda audio crudo
    assert api.resync("s1")["ok"] is False, "sin .wav no hay de dónde sacar los tiempos"
    assert api.resync("noexiste")["ok"] is False
    assert api.toggle_fav("s1")["fav"] is True                     # favoritos
    assert api._meta(load_session("s1"))["fav"] is True
    assert api.toggle_fav("s1")["fav"] is False

    store_session({"id": "s3", "name": "En curso", "notes": "", "status": "pending"})
    set_stage("s3", "Transcribiendo… 1/2")                         # progreso para la ventana
    assert load_session("s3")["stage"] == "Transcribiendo… 1/2"
    assert api._meta(load_session("s3"))["stage"] == "Transcribiendo… 1/2"
    api.save_notes("s3", "escritas mientras transcribía")          # el otro proceso, en paralelo
    _patch("s3", transcript="listo", stage=None, error=None)
    s3 = load_session("s3")
    assert s3["notes"] == "escritas mientras transcribía", "_patch pisó lo del otro proceso"
    assert s3["transcript"] == "listo" and "stage" not in s3
    assert _patch("noexiste", stage="x") is None                   # borrada: no se resucita

    # reintento automático: solo lo que falló y todavía tiene el audio crudo
    store_session({"id": "s4", "name": "Falló", "status": "error", "error": "conexión"})
    assert list(retryable_sessions()) == []          # sin audio no hay nada que reintentar
    with open(chan_path("s4", "mic"), "wb"):
        pass
    assert list(retryable_sessions()) == ["s4"], list(retryable_sessions())
    _patch("s4", retries=AUTO_RETRIES)
    assert list(retryable_sessions()) == []          # agotó los automáticos: queda el botón
    # se cerró la app en medio de la transcripción: quedó 'pending' con un pid muerto. Esto es lo
    # que se veía como transcripción perdida: hay que barrerla igual que un error de red.
    store_session({"id": "s5", "status": "pending", "pid": 999999999})
    with open(chan_path("s5", "loop"), "wb"):
        pass
    assert list(retryable_sessions()) == ["s5"], list(retryable_sessions())
    _patch("s5", pid=os.getpid())                    # viva: la está transcribiendo este proceso
    assert list(retryable_sessions()) == []
    os.remove(spath("s5")); os.remove(chan_path("s5", "loop"))
    # 22/10: se cerró el widget entre la transcripción y el .wav; quedaron los canales
    store_session({"id": "s5b", "status": "done", "stage": "Resumiendo…", "pid": os.getpid()})
    write_mono(chan_path("s5b", "mic"), np.zeros(SR, "float32"))
    assert not _audio_huerfano(load_session("s5b")), "la está resumiendo: no se toca"
    _patch("s5b", stage=None)
    assert _audio_huerfano(load_session("s5b"))
    _patch("s5b", stage=GUARDANDO, pid=999999999)   # murió también el que la rescataba
    assert _audio_huerfano(load_session("s5b"))
    _patch("s5b", pid=os.getpid())
    assert not _audio_huerfano(load_session("s5b")), "la está rescatando este proceso"
    _patch("s5b", stage="Resumiendo…", pid=999999999, transcript="hola")
    assert not _audio_huerfano(load_session("s5b")), "primero el acta, si no se pierde"
    assert _acta_huerfana(load_session("s5b"))
    _patch("s5b", stage=None)
    cerrar_audio("s5b", [chan_path("s5b", "mic")], True)
    assert wav_frames(os.path.join(NOTAS, "s5b.wav")) == SR and not _audio_huerfano(load_session("s5b"))
    # modo diagnóstico: los canales se renombran en vez de borrarse, y el barrido no los ve
    write_mono(chan_path("s5b", "mic"), np.zeros(SR, "float32"))
    apply_debug({"debug": True})
    cerrar_audio("s5b", [chan_path("s5b", "mic")], False)
    apply_debug({})
    dbg = os.path.join(NOTAS, "s5b_mic.wav")
    assert os.path.exists(dbg) and not os.path.exists(chan_path("s5b", "mic"))
    assert not _audio_huerfano(load_session("s5b"))
    spk = os.path.join(NOTAS, "s5b_spk01.png"); open(spk, "wb").close()   # H3a, 23/10
    assert api.delete_session("s5b")["ok"] and not os.path.exists(dbg), "borrar se lo lleva"
    assert not os.path.exists(spk), "y las capturas sin borde"
    assert not os.path.exists(os.path.join(NOTAS, "s5b.wav"))
    logging.disable(logging.CRITICAL)     # el hilo que arranca falla (wav de juguete) y logea
    assert api.retry_transcription("s4")["ok"] is True           # a mano siempre se puede
    assert load_session("s4")["retries"] == 0                    # y le devuelve los intentos
    assert isinstance(net_up(timeout=0.5), bool)
    assert not net_up("127.0.0.1", 9, 0.3)           # puerto muerto: no hay red que valga

    # pestaña Info: rutas en disco, audio de auditoría y capturas
    store_session({"id": "s6", "name": "Con audio"})
    assert api.get_session("s6")["paths"]["json"] == spath("s6")
    assert api.get_session("s6")["paths"]["audio"] == ""           # sin .wav todavía
    wav = os.path.join(NOTAS, "s6.wav")
    write_mono(wav, np.zeros(SR // 10, "float32"))
    assert api.get_session("s6")["paths"]["audio"] == wav
    assert not api.open_path(os.path.join(BASE, "takemynotes.py"))["ok"], "solo notas/"
    assert not api.open_path(os.path.join(NOTAS, "no-existe.wav"))["ok"]
    assert api.delete_audio("s6")["paths"]["audio"] == ""          # se borra solo el .wav
    assert not os.path.exists(wav) and os.path.exists(spath("s6"))
    assert api.get_session("s6")["paths"]["shots"] == []
    grab_png(os.path.join(NOTAS, "s6_shot01.png"))                 # captura real del escritorio
    _patch("s6", events=[{"id": "E001", "type": "capture", "offset": 1.0,
                          "file": ".app/s6_shot01.png"}])
    assert api.get_session("s6")["paths"]["shots"] == [os.path.join(NOTAS, "s6_shot01.png")]
    # las URLs solo existen con el servidor de medios levantado (la ventana, no el widget)
    assert api.get_session("s6")["paths"]["shot_urls"] == [""]
    global MEDIA_BASE
    MEDIA_BASE = "http://127.0.0.1:1/tok/"
    P = api.get_session("s6")["paths"]
    assert P["shot_urls"] == ["http://127.0.0.1:1/tok/.app/s6_shot01.png"], P["shot_urls"]
    assert P["audio_url"] == "", "sin .wav no hay URL de audio"
    write_mono(wav, np.zeros(SR // 10, "float32"))
    assert api.get_session("s6")["paths"]["audio_url"].endswith("/s6.wav")

    # el servidor de medios de verdad: es lo que alimenta el <audio> de la transcripción
    from urllib.request import urlopen, Request
    from urllib.error import HTTPError
    MEDIA_BASE = start_media_server()
    url = api.get_session("s6")["paths"]["audio_url"]
    assert url.startswith(MEDIA_BASE) and url.endswith("s6.wav"), url
    with urlopen(url) as r:
        entero = r.read()
        assert r.status == 200 and r.headers["Accept-Ranges"] == "bytes"
    assert len(entero) == os.path.getsize(wav)
    with urlopen(Request(url, headers={"Range": "bytes=10-19"})) as r:   # el salto de la aguja
        assert r.status == 206 and r.read() == entero[10:20]
        assert r.headers["Content-Range"] == f"bytes 10-19/{len(entero)}"
    otro_token = re.sub(r"/[^/]+/$", "/tokenmalo/", MEDIA_BASE)
    for bad, why in ((MEDIA_BASE + "no-existe.wav", "un archivo que no está"),
                     # %2F y no "/": si no, urllib normaliza el .. antes de mandarlo y el guard
                     # de _resolve() (el que importa) nunca se ejerce
                     (MEDIA_BASE + "..%2Fsettings.json", "salir de notas/ con .."),
                     (MEDIA_BASE + "settings.json", "algo que no es audio ni imagen"),
                     (otro_token + "s6.wav", "un token que no es")):
        try:
            urlopen(bad).read()
            assert False, "el servidor de medios aceptó " + why
        except HTTPError as e:
            assert e.code == 404, (why, e.code)
    with urlopen(api.get_session("s6")["paths"]["shot_urls"][0]) as r:   # captura en subcarpeta
        assert r.status == 200 and r.headers["Content-Type"] == "image/png"
    MEDIA_BASE = ""
    api.delete_session("s6")                                       # y se lleva las capturas
    assert not os.path.exists(spath("s6"))
    assert not os.path.exists(os.path.join(NOTAS, "s6_shot01.png"))

    # 5: publicar al árbol Empresa/Proyecto, e importar (portable)
    import shutil
    pid_ = "20261002_130652"
    for n in (1, 2):
        grab_png(os.path.join(NOTAS, f"{pid_}_shot{n:02d}.png"))
    store_session({"id": pid_, "name": "Reunión inicial", "date": "2026-10-02", "time": "13:06",
                   "dur": 120, "status": "done", "notes": "ojo con el SKU",
                   "transcript": "Yo: hola\n\nLos demás: el presupuesto", "summary": "ACTA",
                   "chat": [{"q": "x", "a": "y"}], "minuta": "# Minuta · Reunión inicial",
                   "segments": [{"id": 0, "start": 0.0, "end": 5.0, "speaker": "Yo", "text": "hola"},
                                {"id": 1, "start": 90.0, "end": 95.0, "speaker": "Los demás",
                                 "text": "el presupuesto"}],
                   "events": [{"id": "E001", "type": "capture", "offset": 3.0,
                               "file": f".app/{pid_}_shot01.png"},
                              {"id": "E002", "type": "capture", "offset": 92.5,
                               "file": f".app/{pid_}_shot02.png"}]})
    publish(pid_)
    B = os.path.join(LIB, INBOX)
    src = os.path.join(B, "sesiones", "S001_2026-10-02_reunion-inicial.json")
    assert os.path.exists(src) and os.path.exists(os.path.join(B, "media", "S001", "captura-002.webp"))
    assert all(os.path.isdir(os.path.join(B, x)) for x in SUBDIRS)
    assert not os.path.exists(os.path.join(NOTAS, f"{pid_}_shot01.png")), "las capturas se mueven"
    from PIL import Image as _I
    with _I.open(os.path.join(B, "media", "S001", "captura-001.webp")) as im_:
        assert im_.format == "WEBP" and im_.size[0] > 100, "WebP de verdad"
    pub = load_json(src)
    assert not {"summary", "minuta", "chat"} & set(pub), "la fuente no lleva nada de la IA"
    assert [e["segment_id"] for e in pub["events"]] == [0, 1]
    assert pub["events"][0]["file"] == "../media/S001/captura-001.webp"
    assert load_json(os.path.join(B, "media", "S001", "capturas.json"))[1] == {
        "file": "captura-002.webp", "session_id": "S001", "event_id": "E002"}
    assert open(os.path.join(B, "minutas", "S001_2026-10-02_reunion-inicial.md"),
                encoding="utf-8").read().startswith("# Minuta")
    MEDIA_BASE = start_media_server()                   # 5a.9: la ventana no queda ciega
    P = api.get_session(pid_)["paths"]
    assert P["shots"][0].endswith(os.path.join("media", "S001", "captura-001.webp")), P["shots"]
    with urlopen(P["shot_urls"][1]) as r:
        assert r.status == 200
    MEDIA_BASE = ""
    api.rename_session(pid_, "Kickoff ADM")             # mismo S001, otro slug, sin duplicados
    assert sorted(os.listdir(os.path.join(B, "sesiones"))) == ["S001_2026-10-02_kickoff-adm.json"]
    src = os.path.join(B, "sesiones", "S001_2026-10-02_kickoff-adm.json")
    tr = load_json(src)["transcription"]
    _patch(pid_, segments=[dict(g, text="otro") for g in load_session(pid_)["segments"]])
    publish(pid_)                                       # publicar dos veces no cambia lo transcrito
    assert load_json(src)["transcription"] == tr
    _patch(pid_, segments=tr["segments"])
    api.rename_speaker(pid_, "Los demás", "Acme")       # el hablante sí sigue al usuario
    g1 = load_json(src)["transcription"]["segments"][1]
    assert g1["speaker"] == "Acme" and g1["text"] == "el presupuesto", g1
    assert load_json(src)["transcription"]["text"] == "Yo: hola\n\nAcme: el presupuesto", \
        "el texto publicado sigue al hablante, igual que los segmentos"
    _patch(pid_, project="B/C"); publish(pid_)          # mover: S001 en la carpeta nueva
    C = os.path.join(LIB, "B", "C")
    assert os.path.exists(os.path.join(C, "sesiones", "S001_2026-10-02_kickoff-adm.json"))
    assert os.path.exists(os.path.join(C, "media", "S001", "captura-001.webp"))
    assert not os.path.exists(B), "la Bandeja vacía se borra"
    os.replace(NOTAS, NOTAS + "_bak"); os.makedirs(NOTAS)   # otra instalación: solo la bóveda
    assert import_library() == 1 and import_library() == 0
    s_ = load_session(pid_)
    assert s_["project"] == "B/C" and s_["name"] == "Kickoff ADM" and s_["notes"] == "ojo con el SKU"
    assert s_["minuta"] == "# Minuta · Reunión inicial" and s_["summary"] == ""
    assert [e["file"] for e in s_["events"]] == ["B/C/media/S001/captura-001.webp",
                                                 "B/C/media/S001/captura-002.webp"]
    assert s_["turns"][1]["who"] == "Acme" and "Acme: el presupuesto" in s_["transcript"]
    # una captura que ya estaba publicada como .png se queda .png (el resumen la cita así)
    viejo = os.path.join(LIB, "Z", "Y", "media", "S001")
    os.makedirs(viejo); grab_png(os.path.join(viejo, "captura-001.png"))
    store_session({"id": "20260901_090000", "status": "done", "transcript": "x", "project": "Z/Y",
                   "events": [{"id": "E001", "type": "capture", "offset": 1.0,
                               "file": "Z/Y/media/S001/captura-001.png"}]})
    publish("20260901_090000")
    assert sorted(os.listdir(viejo)) == ["captura-001.png", "capturas.json"], os.listdir(viejo)
    shutil.rmtree(os.path.join(LIB, "Z")); os.remove(spath("20260901_090000"))
    # mover a un proyecto donde ya hay un S001: pasa a S002, y la minuta con él
    store_session({"id": "20261001_080000", "name": "Otra", "date": "2026-10-01",
                   "status": "done", "transcript": "x", "project": "B/E"})
    publish("20261001_080000")
    _patch(pid_, minuta="Sesión: S001\n- Evidencia S001/E001", project="B/E"); publish(pid_)
    E_ = os.path.join(LIB, "B", "E")
    mm = open(os.path.join(E_, "minutas", "S002_2026-10-02_kickoff-adm.md"), encoding="utf-8").read()
    assert "Sesión: S002" in mm and "S002/E001" in mm and "S001" not in mm, mm
    assert "![](" not in mm, "la minuta no lleva fotos"
    api.delete_session("20261001_080000")
    api.delete_session(pid_)                            # borrada no resucita al importar
    assert import_library() == 0 and not os.path.exists(spath(pid_))
    assert not os.path.exists(os.path.join(LIB, "B")), "proyecto vacío: se borra"
    shutil.rmtree(NOTAS); os.replace(NOTAS + "_bak", NOTAS)
    os.remove(spath(pid_))                              # la copia apartada todavía la tenía

    # 7: proyecto desde la pestaña Info (saneado), y la lista lo trae
    store_session({"id": "20261003_090000", "name": "Con proyecto", "date": "2026-10-03",
                   "status": "done", "transcript": "Yo: hola Melaza"})
    r = api.set_project("20261003_090000", " A/B:C. ", "scada, medidor virtual")
    assert r["project"] == "A/BC" and r["tags"] == ["scada", "medidor virtual"], r
    assert clean_project("x" * 50 + "/y") == "x" * 40 + "/y"
    assert os.path.isdir(os.path.join(LIB, "A", "BC", "sesiones"))
    assert list_projects() == ["A/BC"] and api.get_session("20261003_090000")["projects"] == ["A/BC"]
    m = {x["id"]: x for x in api.list_sessions()}["20261003_090000"]
    assert m["project"] == "A/BC" and m["tags"] == ["scada", "medidor virtual"], m
    assert search_index("BC")[0][0] == "20261003_090000", "el proyecto se busca"
    # 8: la búsqueda dice en qué minuto
    _patch("20261003_090000", segments=[{"id": 0, "start": 0, "end": 5, "speaker": "Yo", "text": "hola"},
                                        {"id": 1, "start": 90, "end": 99, "speaker": "Yo",
                                         "text": "el Presupuesto de zanahorias"}],
           transcript="Yo: hola\n\nYo: el Presupuesto de zanahorias")
    assert api.search("zanahorias")[0]["at"] == 90
    assert hit_at(load_session("20261003_090000"), "zanahorias ventas") == 90, "cae a la primera"
    assert hit_at({"turns": [{"t": 12.0, "who": "Yo", "text": "Reunión"}]}, "reunion") == 12.0
    # F4.2: el texto de las capturas se busca y lleva al minuto de la captura
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (900, 220), "white")
    ImageDraw.Draw(im).text((30, 70), "Buscar por SKU 4711", fill="black",
                            font=ImageFont.truetype("arial.ttf", 64))
    im.save(os.path.join(NOTAS, "ocr_shot01.png"))
    assert any("SKU" in x for x in ocr_png(os.path.join(NOTAS, "ocr_shot01.png"))), "OCR de Windows"
    _patch("20261003_090000", events=[{"id": "E001", "type": "capture", "offset": 42.0,
                                       "file": ".app/ocr_shot01.png"}])
    assert ocr_events("20261003_090000") == 1 and ocr_events("20261003_090000") == 0
    s_ = load_session("20261003_090000")
    assert "SKU" in s_["events"][0]["ocr"], s_["events"]
    assert api.search("sku")[0]["at"] == 42.0, "lo que solo se vio en pantalla lleva a la captura"
    assert "en pantalla: Buscar por SKU" in eventos_txt(s_, "S001")
    publish("20261003_090000")
    lib_ = load_session("20261003_090000")["lib"]
    caps_ = load_json(os.path.join(LIB, lib_["dir"], "media", lib_["code"], "capturas.json"))
    assert "SKU" in caps_[0]["description"], caps_
    assert ocr_png(os.path.join(NOTAS, "no-existe.png")) == []
    api.delete_session("20261003_090000")

    api.delete_session("s1")                                       # borra JSON + fila del índice
    assert not os.path.exists(spath("s1"))
    assert search_index("presupuesto") == []

    # --- integridad: dos procesos sobre el mismo JSON ---
    # 1.1: con el archivo abierto por otro (la ventana leyendo), os.replace da WinError 5
    import threading as th
    abierto = th.Event()

    def lector_de(sid):
        def lector():
            abierto.clear()
            with open(spath(sid), encoding="utf-8"):
                abierto.set(); time.sleep(0.1)
        return lector
    t = th.Thread(target=lector_de("s2")); t.start(); abierto.wait()
    store_session(load_session("s2"))               # sin _replace esto revienta
    t.join()
    # 1.2: dos escritores sobre la misma sesión: no se pisan
    store_session({"id": "s8", "notes": "", "n": 0})

    def spam():
        for i in range(200):
            _patch("s8", n=i + 1)
    t = th.Thread(target=spam); t.start()
    for i in range(50):
        api.save_notes("s8", f"nota {i}")
    t.join()
    s8 = load_session("s8")
    assert s8["n"] == 200 and s8["notes"] == "nota 49", s8
    os.remove(spath("s8"))

    # claim: comprobar y reclamar en el mismo lock. Dos reintentos a la vez -> uno solo arranca
    store_session({"id": "s12", "status": "error", "retries": 0})
    ganadores = []
    hilos = [th.Thread(target=lambda m=m: ganadores.append(bool(claim("s12", manual=m))))
             for m in (False, True, False, True)]
    for t in hilos:
        t.start()
    for t in hilos:
        t.join()
    assert sorted(ganadores) == [False, False, False, True], ganadores
    assert load_session("s12")["status"] == "pending"
    _patch("s12", status="error", retries=AUTO_RETRIES)
    assert not claim("s12"), "sin intentos automáticos no lo toma el barrido"
    assert claim("s12", manual=True)["retries"] == 0, "a mano sí, y devuelve los intentos"
    assert _patch("s12", lambda s: False) is None and load_session("s12")["status"] == "pending"
    # borrar va bajo el mismo lock; con el JSON abierto por otro, reintenta en vez de fallar
    t = th.Thread(target=lector_de("s12")); t.start(); abierto.wait()
    assert remove_session("s12") and not os.path.exists(spath("s12"))
    t.join()
    assert remove_session("s12"), "ya borrada: no es un error"
    assert claim("s12") is None and _patch("s12", x=1) is None, "y nada la resucita"

    # 3.2: sin DPAPI la key va en claro, y leer no puede reescribir settings.json cada vez
    prot, guardar, n = _protect, save_settings, []
    globals()["_protect"] = lambda t: 1 / 0
    save_settings({"key": "gsk_plano", "theme": "light", "keep_audio": True,
                   "label_speakers": False})
    globals()["save_settings"] = lambda d: n.append(1)
    assert load_settings()["key"] == "gsk_plano" and n == [], "bucle de escritura"
    globals()["_protect"], globals()["save_settings"] = prot, guardar
    save_settings({"key": "gsk_x", "theme": "light", "keep_audio": True, "label_speakers": False})
    assert "_plain" not in load_json(SETTINGS_PATH)

    # 2.1: content None / choices vacío no pueden llegar como 'NoneType' has no attribute 'strip'
    def fake_chat(texto, calls=None, fin="stop"):
        def create(**kw):
            if calls is not None:
                calls.append(kw)
            t = texto.pop(0) if isinstance(texto, list) else texto
            return ns(choices=[ns(message=ns(content=t), finish_reason=fin)])
        return ns(chat=ns(completions=ns(create=create)))
    assert "cortado" in chat(fake_chat(None, fin="length"), "s", "u")
    for vacio in (fake_chat(None), ns(chat=ns(completions=ns(create=lambda **k: ns(choices=[]))))):
        try:
            chat(vacio, "s", "u")
            raise AssertionError("sin texto tiene que fallar, así entra el relevo")
        except RuntimeError:
            pass
    # 2.4: el error como lo lee una persona
    e401 = Exception("x"); e401.status_code = 401
    assert "inválida" in humano(e401) and "Cuota del día" in humano(tpd)
    assert "minuto" in humano(minuto) and humano(Exception("raro")) == "raro"
    assert "Sin conexión" in humano(type("APIConnectionError", (Exception,), {})())

    # Chat de la sesión: minutos en la transcripción, historial corto y por tramos
    assert dialog_timed({"turns": [{"t": 75.4, "who": "Ana", "text": "hola"},
                                   {"t": 3600, "who": "", "text": "x"}]}) == \
        "[01:15] Ana: hola\n\n[60:00] x"
    assert dialog_timed({"turns": [{"who": "Yo", "text": "a"}], "transcript": "Yo: a"}) == "Yo: a"
    calls = []
    hist = [{"q": f"p{i}", "a": "r" * 900} for i in range(5)]
    assert _ask(fake_chat("ok", calls), "[00:12] Ana: el viernes", "¿y quién?", hist) == "ok"
    assert len(calls) == 1
    sys_, usr = (m["content"] for m in calls[0]["messages"])
    assert sys_.startswith(ASK_SYS) and "[00:12] Ana" in sys_
    assert "p1" not in usr and "p2" in usr and "p4" in usr and usr.endswith("PREGUNTA: ¿y quién?")
    assert "r" * ASK_HIST_CHARS in usr and "r" * (ASK_HIST_CHARS + 1) not in usr
    calls = []                                    # por tramos: lo que no dice nada se descarta
    fc = fake_chat(["SIN DATOS", "- **Ana** [00:12]: sí", "SIN DATOS"], calls)
    fc.trozo = len(ASK_SYS) + 2300
    largo = "\n\n".join(c * 1500 for c in "abc")
    assert _ask(fc, largo, "¿qué?") == "- **Ana** [00:12]: sí" and len(calls) == 3
    calls = []
    fc = fake_chat(["- uno", "SIN DATOS", "- dos", "SIN DATOS", "junto"], calls)
    fc.trozo = len(ASK_SYS) + 2300
    assert _ask(fc, "\n\n".join(c * 1500 for c in "abc") + "\n\n" + "d" * 1500, "¿qué?") == "junto"
    assert "[mm:ss]" in calls[-1]["messages"][0]["content"] and "- uno" in calls[-1]["messages"][1]["content"]
    fc = fake_chat("SIN DATOS")
    fc.trozo = len(ASK_SYS) + 2300
    assert _ask(fc, largo, "¿qué?") == NO_HABLO
    store_session({"id": "sq", "transcript": "Ana: hola", "turns": [{"t": 5, "who": "Ana",
                   "text": "hola"}], "chat": [{"q": "antes", "a": "algo"}]})
    calls, chat_real = [], api._chat
    api._chat = lambda: fake_chat("- **Ana** [00:05]: hola", calls)
    assert api.ask("sq", "¿quién saludó?") == {"ok": True, "a": "- **Ana** [00:05]: hola"}
    assert "[00:05] Ana: hola" in calls[0]["messages"][0]["content"]
    assert "P: antes" in calls[0]["messages"][1]["content"]
    assert len(load_session("sq")["chat"]) == 2
    assert api.clear_chat("sq")["ok"] and load_session("sq")["chat"] == []
    api._chat = chat_real

    # 7.2 y 6.3: los tramos ven las notas y quién es quién hasta ahora, piden menos salida y
    # piensan en low; el acta recibe la fecha
    calls = []
    fc = fake_chat(["PERSONAS: Eric = \"yo los convoqué\"\n- DECIDIDO x",
                    "PERSONAS: Ana = \"nuestro local\"\n- y", "TÍTULO: T\n\nacta"], calls)
    fc.trozo, fc.tramo_out, fc.modelo = 30, TRAMO_OUT, CHAT
    assert _summarize(fc, "ver la fecha", "a" * 25 + "\n\n" + "b" * 25, None, "30/09/2026 10:15")
    tramo1, tramo2, final = (c["messages"][1]["content"] for c in calls)
    assert "NOTAS del usuario:\nver la fecha" in tramo1 and "HASTA AHORA" not in tramo1
    assert "HASTA AHORA" in tramo2 and "yo los convoqué" in tramo2
    assert calls[0]["max_completion_tokens"] == TRAMO_OUT and calls[-1]["max_completion_tokens"] == CHAT_OUT
    assert calls[0]["extra_body"] == {"reasoning_effort": "low"} and calls[-1]["extra_body"] is None
    assert final.startswith("FECHA DE LA REUNIÓN: 30/09/2026") and calls[0]["temperature"] == TEMP
    # 23/10: lo que cabe en el acta se mide con SUM_SYS y las notas adentro, no solo el texto
    for largo, n in ((60, 1), (100, 2)):
        calls = []
        fc = fake_chat(["- a", "TÍTULO: T\n\nacta"] if n == 2 else "TÍTULO: T\n\nacta", calls)
        fc.trozo, fc.tramo_out, fc.modelo = len(SUM_SYS) + 150, TRAMO_OUT, CHAT
        _summarize(fc, "", "x" * largo)
        assert len(calls) == n, (largo, len(calls))
        assert sum(len(m["content"]) for m in calls[-1]["messages"]) <= fc.trozo
    # 09/11: un tramo que da 413 se parte en dos y sigue; uno chico que da 413 no se parte más
    calls, e413 = [], Exception("413"); e413.status_code = 413
    def create(**kw):
        calls.append(len(kw["messages"][1]["content"]))
        if len(calls) == 1:
            raise e413
        return ns(choices=[ns(message=ns(content="- ok"), finish_reason="stop")])
    fc = ns(chat=ns(completions=ns(create=create)))
    fc.trozo, fc.tramo_out, fc.modelo = len(SUM_SYS) + 3000, TRAMO_OUT, CHAT
    assert _summarize(fc, "", "\n\n".join(["y" * 1400] * 4)) == "- ok"
    assert len(calls) == 4 and calls[1] < calls[0], calls     # 413, dos mitades, acta
    calls.clear()
    fc.trozo = len(SUM_SYS) + 1500
    try:
        _summarize(fc, "", "\n\n".join(["y" * 400] * 4))
        raise AssertionError("un tramo chico con 413 tiene que fallar, no partirse sin fin")
    except Exception as e:
        assert e is e413
    # 10/11: lo que se pidió (con su respuesta) y las cifras tienen sección propia; «sí se
    # puede» no es DECIDIDO, y las muletillas no son preguntas abiertas
    assert all(k in SUM_SYS for k in ("PEDIDOS:", "CIFRAS:", "no es una decisión", "¿se acuerdan?"))
    # el título viene en la primera línea del acta: un request menos
    assert split_title("TÍTULO: Junta de ventas\n\nQUIÉNES\n- x") == ("Junta de ventas", "QUIÉNES\n- x")
    assert split_title('**Título:** "Plan Q3".\nDECIDIDO') == ("Plan Q3", "DECIDIDO")
    assert split_title("QUIÉNES\n- x") == ("", "QUIÉNES\n- x")
    store_session({"id": "s10", "name": ""})
    store_summary("s10", "TÍTULO: Nuevo\n\nacta")
    assert (load_session("s10")["name"], load_session("s10")["summary"]) == ("Nuevo", "acta")
    _patch("s10", done=[1])
    store_summary("s10", "TÍTULO: Otro\n\nacta2")
    s10 = load_session("s10")
    assert s10["name"] == "Nuevo", "no pisa el nombre que ya tenía"
    assert "done" not in s10, "los tildes eran de otra acta"
    assert cuando({"id": "20260930_101500"}) == "30/09/2026 10:15 (miércoles)"

    # 4.7: las acciones del acta, contadas igual que md() en la ventana
    acta = ("QUIÉNES\n- Eric, convoca\nACCIONES\n**Eric**\n- mandar la **propuesta**\n"
            "- llamar a Ana\n**SIN DUEÑO - ASIGNAR**\n- definir fecha\nMENCIONADO\n- nada")
    assert acciones(acta) == [(0, "Eric", "mandar la propuesta"), (1, "Eric", "llamar a Ana"),
                              (2, "SIN DUEÑO - ASIGNAR", "definir fecha")], acciones(acta)
    assert acciones("### Acciones\n1. uno") == [(0, "", "uno")] and acciones(None) == []
    _patch("s10", summary=acta, name="Con acciones")
    assert api.toggle_done("s10", 1)["done"] == [1]
    assert [x["text"] for x in api.pending() if x["sid"] == "s10"] == ["mandar la propuesta",
                                                                        "definir fecha"]
    assert api.toggle_done("s10", 1)["done"] == []

    # P2 (10/11): el acta del relevo es provisoria y el barrido la rehace con Gemini
    g = chat_client({"key": "gsk_x", "gemini_key": "AIza_x"})
    g.respondio = CHAT
    marca = marca_relevo(g)
    assert marca and marca["modelo"] == CHAT and marca["n"] == 0
    g.respondio = GEMINI_CHAT
    assert marca_relevo(g) is None, "contestó Gemini: no es provisoria"
    g.respondio = GEMINI_ALT[1]
    assert marca_relevo(g) is None, "otro Gemini de la cadena tampoco"
    gq = chat_client({"key": "gsk_x", "gemini_key": "AIza_x", "chat_model": "openai/gpt-oss-120b"})
    gq.respondio = "openai/gpt-oss-120b"
    assert marca_relevo(gq) is None, "gpt-oss elegido a propósito no es provisorio"
    store_session({"id": "s8", "status": "done", "transcript": "Yo: hola"})
    store_summary("s8", "TÍTULO: T\n\nDECIDIDO\n- de gpt-oss", dict(marca, t=0))
    assert _acta_mejorable(load_session("s8")), "pasaron las esperas: toca rehacer"
    assert not _acta_mejorable(dict(load_session("s8"), done=[0])), "tildó acciones: no se toca"
    assert not _acta_mejorable(dict(load_session("s8"), minuta="M")), "hay minuta: no se toca"
    assert not _acta_mejorable(load_session("s8"), now=REHACER[0] - 1), "todavía no"
    cc, respuestas = chat_client, [RuntimeError("503"), "TÍTULO: T\n\nDECIDIDO\n- de Gemini"]
    def gemini_falso(st=None):
        def create(**kw):
            r = respuestas.pop(0)
            if isinstance(r, Exception):
                raise r
            return ns(choices=[ns(message=ns(content=r), finish_reason="stop")])
        f = ns(chat=ns(completions=ns(create=create)), relevo=None, modelo=GEMINI_CHAT,
               trozo=GEMINI_CHARS, tope=GEMINI_OUT, tramo_out=None)
        return f
    globals()["chat_client"] = gemini_falso
    try:
        assert not rehacer_acta("s8"), "Gemini sigue con 503"
        s8 = load_session("s8")
        assert "de gpt-oss" in s8["summary"] and s8["acta_relevo"]["n"] == 1, s8
        assert not _acta_mejorable(s8), "recién intentó: espera la segunda pausa"
        assert _acta_mejorable(s8, now=time.time() + REHACER[1])
        assert rehacer_acta("s8")
        s8 = load_session("s8")
        assert "de Gemini" in s8["summary"] and "acta_relevo" not in s8, "mejorada y sin marca"
        _patch("s8", acta_relevo=dict(marca, n=len(REHACER), t=0))
        assert not _acta_mejorable(load_session("s8")), "tres intentos y se deja"
    finally:
        globals()["chat_client"] = cc

    # 4.9: "Los demás" -> "Acme" solo en la etiqueta, nunca dentro de lo que se dijo
    store_session({"id": "s9", "turns": [{"t": 0, "who": "Los demás", "text": "hola"},
                                         {"t": 1, "who": "Yo", "text": "Los demás: no"}],
                   "transcript": "Los demás: hola\n\nYo: Los demás: no"})
    assert api.rename_speaker("s9", "Los demás", " Acme: SA ")["who"] == "Acme SA"
    s9 = load_session("s9")
    assert [t["who"] for t in s9["turns"]] == ["Acme SA", "Yo"]
    assert s9["transcript"] == "Acme SA: hola\n\nYo: Los demás: no", s9["transcript"]
    assert not api.rename_speaker("s9", "Yo", "  ")["ok"]

    # 7.3: la minuta sale del acta en un request y se guarda aparte; 6a: va a minutas/ con las
    # capturas que cita
    grab_png(os.path.join(NOTAS, "s9_shot01.png"))
    _patch("s9", summary="DECIDIDO\n- x", name="Junta", dur=1800, status="done",
           date="2026-10-02", segments=[{"id": 0, "start": 0, "end": 9, "speaker": "Yo",
                                         "text": "miren el buscador por SKU"}],
           events=[{"id": "E001", "type": "capture", "offset": 4.0, "file": ".app/s9_shot01.png"}])
    calls = []
    api._chat = lambda: fake_chat("# Minuta · Junta\n## Referencias\n- S001/E001 · captura · "
                                  "min 00:04 — el buscador", calls)
    r = api.minuta("s9")
    s9 = load_session("s9")
    assert r["ok"] and s9["minuta"].startswith("# Minuta") and "stage" not in s9
    pedido = calls[0]["messages"][1]["content"]
    assert "ACTA:\nDECIDIDO" in pedido and len(calls) == 1 and "(Duración: 30 min)" in pedido
    assert "S001/E001 captura min 00:04 · lo que se decía: miren el buscador por SKU" in pedido
    mdp = os.path.join(LIB, INBOX, "minutas", "S001_2026-10-02_junta.md")
    mtxt = open(mdp, encoding="utf-8").read()
    assert "S001/E001" in mtxt and "![](" not in mtxt, "cita la captura, sin la foto"
    api._chat = lambda: fake_chat(None)                  # falla: se reporta, no se traga
    assert not api.minuta("s9")["ok"] and load_session("s9")["min_error"]
    del api._chat
    # un acta que no cabe va entera, nunca recortada (y marcada hecha con su final perdido)
    largo = [{"id": "20260801_100000", "lib": {"code": "S003"}, "summary": "A" * 100 + " FIN"},
             {"id": "20260802_100000", "lib": {"code": "S004"}, "summary": "B"}]
    for cabe_ in (30, -5):
        t_, s_ids = _lote(largo, set(), cabe_)
        assert t_.endswith("A FIN") and s_ids == ["20260801_100000"], (cabe_, t_[-20:], s_ids)
    # F3.1: resumen del proyecto, solo con las actas nuevas y citando S###
    for i, (sid_, acta) in enumerate((("20260801_100000", "DECIDIDO\n- usar sensores LoRa"),
                                      ("20260815_100000", "DECIDIDO\n- piloto en cámara 3")), 1):
        store_session({"id": sid_, "name": f"Junta {i}", "date": sid_[:4] + "-08-" + sid_[6:8],
                       "status": "done", "transcript": "x", "summary": acta, "project": "ADM/Melaza"})
        publish(sid_)
    calls = []
    api._chat = lambda: fake_chat("# ADM · Melaza\n## Decisiones\n- LoRa (S001)", calls)
    r = api.project_summary("ADM/Melaza")
    pmd = os.path.join(LIB, "ADM", "Melaza", "resumen", "proyecto.md")
    assert r["ok"] and open(pmd, encoding="utf-8").read().startswith("# ADM · Melaza"), r
    pedido = calls[0]["messages"][1]["content"]
    assert "### S001 · 01/08/2026 · Junta 1" in pedido and "### S002 · 15/08/2026" in pedido
    assert "DOCUMENTO ANTERIOR:\n(vacío)" in pedido
    assert api.project_summary("ADM/Melaza")["msg"] == "El resumen ya está al día." and len(calls) == 1
    store_session({"id": "20260901_100000", "name": "Junta 3", "date": "2026-09-01", "status": "done",
                   "transcript": "x", "summary": "DECIDIDO\n- ampliar", "project": "ADM/Melaza"})
    publish("20260901_100000")
    api.project_summary("ADM/Melaza")                   # la siguiente: el anterior + solo la nueva
    pedido = calls[1]["messages"][1]["content"]
    assert "- LoRa (S001)" in pedido and "S003" in pedido and "### S001" not in pedido
    assert not api.project_summary("")["ok"], "la Bandeja no tiene resumen de proyecto"
    # F3.2: bugs nuevos con número propio, el existente se actualiza, uno inventado no se crea
    api._chat = lambda: fake_chat("=== NUEVO ===\n# BUG-NNN · Sensor sin señal\nEstado: Abierto"
                                  "\n=== NUEVO ===\n# BUG-NNN · Lectura duplicada", calls)
    r = api.project_bugs("ADM/Melaza")
    assert r["bugs"] == ["BUG-001", "BUG-002"], r
    assert bugs_de("ADM/Melaza")["BUG-001"].startswith("# BUG-001 · Sensor sin señal")
    assert "EVENTOS:" in calls[-1]["messages"][1]["content"]
    assert api.project_bugs("ADM/Melaza")["msg"] == "Los bugs ya están al día."
    assert apply_bugs("ADM/Melaza", "=== BUG-001 ===\n# BUG-001 · Sensor sin señal\nEstado: "
                      "Resuelto\n=== BUG-099 ===\n# inventado") == ["BUG-001"]
    assert "Resuelto" in bugs_de("ADM/Melaza")["BUG-001"] and "BUG-099" not in bugs_de("ADM/Melaza")
    assert apply_bugs("ADM/Melaza", "SIN CAMBIOS") == []
    # F3.3: el acta trae sus temas y la minuta cita la reunión anterior donde ya salieron
    assert split_temas("DECIDIDO\n- x\n\nTEMAS: sensores LoRa, reporte diario.") == (
        ["sensores LoRa", "reporte diario"], "DECIDIDO\n- x")
    assert split_temas("sin temas") == ([], "sin temas")
    store_session({"id": "20260920_100000", "name": "Junta 4", "date": "2026-09-20", "status": "done",
                   "transcript": "x", "project": "ADM/Melaza"})
    store_summary("20260920_100000", "TÍTULO: Junta 4\n\nDECIDIDO\n- y\nTEMAS: sensores LoRa")
    s_ = load_session("20260920_100000")
    assert s_["temas"] == ["sensores LoRa"] and "TEMAS" not in s_["summary"]
    store_session({"id": "20260921_100000", "status": "done", "meeting": "OFICINA EAVG"})
    store_summary("20260921_100000", "DECIDIDO\n- z")           # F4.1: sin TÍTULO, el de la ventana
    assert load_session("20260921_100000")["name"] == "OFICINA EAVG"
    api.delete_session("20260921_100000")
    assert antecedentes(s_) == ["S001 (01/08)"], antecedentes(s_)
    api._chat = lambda: fake_chat("# Minuta · Junta 4\nSesión: S004 · Fecha: 20/09/2026\n## Objetivo")
    m_ = api.minuta("20260920_100000")["minuta"].splitlines()
    assert m_[1:3] == ["Sesión: S004 · Fecha: 20/09/2026", "Antecedentes: S001 (01/08)"], m_
    del api._chat

    api.delete_session("s9")
    assert not os.path.exists(mdp), "borrar la sesión se lleva la minuta publicada"

    # 6.5: la lista cachea por archivo y relee solo el que cambió
    api2 = Api()
    antes = {m["id"]: m["name"] for m in api2.list_sessions()}
    _patch("s2", name="Renombrada desde el otro proceso")
    assert {m["id"]: m["name"] for m in api2.list_sessions()}["s2"] != antes["s2"]
    store_session({"id": "s11", "status": "done", "transcript": "x", "sum_error": "429"})
    assert [m["nosum"] for m in api2.list_sessions() if m["id"] == "s11"] == [True]
    os.remove(spath("s11"))
    assert "s11" not in [m["id"] for m in api2.list_sessions()]

    # 6.1: el audio se lee de a trozos; 25 min = 3 trozos con su tiempo base, y el .wav de
    # auditoría se mezcla en streaming con la duración del canal más largo
    tono = (0.3 * np.sin(2 * np.pi * 220 * np.arange(SR * 60) / SR)).astype("float32")
    largo, corto, mezcla = (os.path.join(NOTAS, f) for f in ("_l.wav", "_c.wav", "_m.wav"))
    for path, mins in ((largo, 25), (corto, 12)):
        w_ = _open_wav(path)
        for _ in range(mins):
            w_.writeframes(_to_i16(tono))
        w_.close()
    subidas, prog = [], []
    fw = ns(audio=ns(transcriptions=ns(create=lambda **k: subidas.append(1) or
                                        {"segments": [{"start": 1.0, "end": 2.0, "text": "hola"}]})))
    segs = transcribe_channel(fw, wav_chunks([largo]), "Yo", lambda: prog.append(1))
    assert len(subidas) == 3 and len(prog) == 3 == n_chunks(wav_frames(largo))
    assert [x[0] for x in segs] == [1.0, 601.0, 1201.0], segs
    write_mix(mezcla, [largo, corto])
    assert wav_frames(mezcla) == SR * 60 * 25
    for f in (largo, corto, mezcla):
        os.remove(f)
    # 6.2: un trozo mudo no se sube (cuota y alucinaciones), pero el progreso avanza igual
    subidas.clear(); prog.clear()
    assert transcribe_channel(fw, iter([np.zeros(SR * 30, "float32")]), "Yo",
                              lambda: prog.append(1)) == []
    assert subidas == [] and prog == [1]

    # de punta a punta con un Groq de mentira: la transcripción se guarda ANTES de tocar los
    # canales, el título sale del acta, y el .wav se escribe al final
    groq_real, env_real = Groq, _env_key
    globals()["_env_key"] = lambda name: ""              # que un GEMINI_API_KEY real no se cuele
    borrar = []

    def whisper(**k):
        for x in borrar:
            os.remove(spath(x))                           # la borran mientras se transcribe
        return {"segments": [{"start": 0.5, "end": 2.0, "text": "hola equipo"}]}
    fg = ns(audio=ns(transcriptions=ns(create=whisper)), chat=fake_chat("TÍTULO: Junta de prueba"
                                                                        "\n\nDECIDIDO\n- algo").chat)
    globals()["Groq"] = lambda **kw: fg
    for sid, quitar in (("20260930_101500", False), ("20260930_111500", True)):
        store_session({"id": sid, "name": "", "status": "pending", "notes": "", "dur": 3})
        for ch in ("mic", "loop"):
            write_mono(chan_path(sid, ch), tono[:SR * 3])
        borrar[:] = [sid] if quitar else []
        do_transcription(sid)
        assert not any(os.path.exists(chan_path(sid, ch)) for ch in CANALES)
        if quitar:                                        # 1.3: ni sesión resucitada ni .wav huérfano
            assert not os.path.exists(spath(sid))
            assert not os.path.exists(os.path.join(NOTAS, f"{sid}.wav"))
            continue
        s_ = load_session(sid)
        assert s_["status"] == "done" and "stage" not in s_, s_
        assert s_["name"] == "Junta de prueba" and s_["summary"] == "DECIDIDO\n- algo"
        assert "hola equipo" in s_["transcript"]
        assert s_["asr"]["model"] == WHISPER and s_["segments"][0]["id"] == 0   # 3a
        assert any("hola equipo" in g["text"] for g in s_["segments"])
        assert wav_frames(os.path.join(NOTAS, f"{sid}.wav")) == SR * 3
        api.delete_session(sid)
    do_transcription("noexiste")                          # 3.1: borrada antes de arrancar
    globals()["Groq"], globals()["_env_key"] = groq_real, env_real

    # punto 0 (02/10): grabar sigue al dispositivo POR DEFECTO, sin dispositivo rellena ceros y
    # el mute escribe ceros (el micro no se desalinea del loopback)
    fsc = __import__("types").ModuleType("soundcard")

    class Dev:
        def __init__(s, id, tone):
            s.id = s.name = id
            s.tone = tone

        def recorder(s, **kw):
            return s

        def __enter__(s):
            return s

        def __exit__(s, *a):
            pass

        def record(s, numframes):
            fsc.blocks += 1
            if fsc.blocks == fsc.boom:
                fsc.down = time.time() + 0.5           # y medio segundo sin dispositivo
                raise RuntimeError("AUDCLNT_E_DEVICE_INVALIDATED")
            if fsc.blocks == fsc.mute:
                rec.mute_evt.set()
            if fsc.blocks == fsc.mute + 3:
                rec.mute_evt.clear()
            if fsc.blocks >= fsc.stop:
                rec.stop_evt.set()
            return np.full((numframes, 1), s.tone, "float32")

    A, B = Dev("Altavoces", 0.1), Dev("Audífonos X (Bluetooth)", 0.3)

    def spk():
        fsc.calls += 1
        if time.time() < fsc.down:
            raise RuntimeError("no hay parlante")
        return B if fsc.calls > fsc.switch else A
    fsc.default_speaker, fsc.default_microphone = spk, lambda: A
    fsc.get_microphone = lambda id, include_loopback=False: {A.id: A, B.id: B}[id]
    sc_real = sys.modules.get("soundcard")
    sys.modules["soundcard"] = fsc

    def grabar(is_mic, stop, switch=99, boom=0, mute=0):
        nonlocal rec
        fsc.blocks = fsc.calls = fsc.down = 0
        fsc.stop, fsc.switch, fsc.boom, fsc.mute = stop, switch, boom, mute
        p = os.path.join(NOTAS, "_cap.wav")
        rec = Recorder(p, p)
        rec._cap(is_mic, p)
        with wave.open(p, "rb") as f:
            return np.frombuffer(f.readframes(f.getnframes()), "<i2")
    rec = None
    x = grabar(False, 64, switch=2)                    # A hasta el bloque 32, después B
    assert len(x) == 64 * BLOCK
    assert abs(x[:32 * BLOCK] - 3277).max() < 2 and abs(x[32 * BLOCK:] - 9830).max() < 2
    assert [d[2] for d in rec.devices] == ["Altavoces", "Audífonos X (Bluetooth)"]
    assert rec.switches() == "PC: Altavoces → Audífonos X (Bluetooth)"
    logging.disable(logging.CRITICAL)                  # el log.exception es parte de la prueba
    x = grabar(False, 10, boom=3)                      # se cae en el 3, vuelve al ~1 s
    logging.disable(logging.NOTSET)
    hueco = len(x) - 9 * BLOCK                         # 2 bloques antes + 7 después
    assert 0.8 * SR < hueco < 1.5 * SR, hueco / SR
    assert not x[2 * BLOCK:2 * BLOCK + hueco].any() and len(rec.errors) == 1
    assert len(rec.devices) == 2 and rec.switches() == ""
    assert not rec.lost, "se recuperó: no avisa «se perdió el dispositivo»"
    x = grabar(True, 10, mute=4)                       # micro cortado en los bloques 4 a 6
    assert len(x) == 10 * BLOCK, "con mute el micro tiene que medir lo mismo"
    assert not x[3 * BLOCK:6 * BLOCK].any() and x[:3 * BLOCK].all() and x[6 * BLOCK:].all()
    if sc_real:
        sys.modules["soundcard"] = sc_real
    else:
        del sys.modules["soundcard"]

    w = Widget(); w.root.withdraw()                # oculto: sin parpadeo en pantalla
    hide_from_capture(w.root)                      # punto 1: no lanza (ya lo llamó __init__)
    assert w._pal is LIGHT                         # el tema sale de settings.json (light arriba)
    w.label = "captura 1 ✓"                        # mensaje efímero de una captura
    w._loop(); assert w._shown[:10] == (False, "captura 1 ✓", "", False, None, False, 0, False,
                                        (False, False), "") and w._shown[11] is False
    w._clear("otro"); assert w.label == "captura 1 ✓", "no pisa un mensaje más nuevo"
    w._clear("captura 1 ✓")                        # y el suyo sí lo limpia
    w._loop(); assert w._shown[:8] == (False, "", "", False, None, False, 0, False), "repintar"
    w.jobs = 2                                     # grabar la próxima mientras estas transcriben
    w._loop(); assert w._shown[6] == 2
    w.jobs = 0
    w._animate(1, instant=True)                    # los controles solo existen abierto
    hits = []                                      # el clic dispara la acción y marca hundido
    w._hit("rec", lambda: hits.append(1))
    assert hits == [1] and w._shown[4] == "rec"
    w._unpress(); assert w._shown[4] is None
    assert not w.c.find_withtag("keep")
    w.idle = "warn"; w._loop()                     # el chip ¿seguir? existe y es clickable
    assert w.c.find_withtag("keep") and w.c.tag_bind("keep", "<Button-1>")
    # TODOS los botones están siempre dibujados y ligados: el pill no cambia de forma al grabar
    for tag in ("note", "gear", "expand", "quit", "rec", "mic", "shot", "pause", "drag"):
        assert w.c.find_withtag(tag) and (tag == "drag" or w.c.tag_bind(tag, "<Button-1>")), tag
    w._pal = DARK; w._loop(); assert w._shown[3] is True       # cambiar el tema repinta

    tocado = []                                    # parado, los de sesión están apagados: inertes
    for tag in Widget.NEEDS_REC:
        w._hit(tag, lambda t=tag: tocado.append(t))
        assert tocado == [] and w._pressed is None, tag
        assert w.label == "dale grabar primero", "y tiene que decir por qué"
    w._clear("dale grabar primero")

    # arrastrar: mientras se arrastra NO se puede repintar, o Tk corta el <B1-Motion>
    w._press(type("E", (), {"x_root": 500, "y_root": 300})())
    assert w._dragging
    antes = w.c.find_withtag("rec")
    w._loop(); assert w.c.find_withtag("rec") == antes, "repintó en medio del arrastre"
    w._drop(); assert not w._dragging
    w._loop(); assert w.c.find_withtag("rec") != antes, "al soltar tiene que volver a repintar"

    w.recording, w.rec, w.t0 = True, Recorder("m.wav", "l.wav"), time.time() - 5.5
    w._loop()
    # cambió el dispositivo: se avisa; sin dispositivo más de 5 s, también
    w.rec.devices += [(0, True, "Mic"), (0, False, "Altavoces")]
    w._loop(); assert w.label == ""
    w.rec.devices.append((0, False, "Audífonos X (Bluetooth)"))
    w._loop(); assert w.label == "audio → Audífonos X", w.label
    w._clear(w.label)
    w.rec.lost[False] = time.time() - 6
    assert w._no_signal() == "sin dispositivo de audio"
    w.rec.lost.clear()
    w._mute()                                      # micro cortado: solo ese canal deja de escribir
    assert w.rec.mute_evt.is_set() and w.rec.mic_off and w._muted()
    w._loop(); assert w._shown[7] is True          # y el tachado se ve
    w._mute(); assert not w.rec.mute_evt.is_set() and w.rec.mic_off   # mic_off no se deshace:
    w._loop(); assert w._shown[7] is False         # el aviso debe decir "desactivado", no "mudo"
    w.rec.last_sound = 0                           # como si nadie hablara hace horas
    w._pause()                                     # pausado: el reloj y el aviso se congelan
    assert w.pause_t0 and w.rec.pause_evt.is_set() and w._fmt() == "00:00:05"
    w._loop()                                      # sin la pausa, este tick autodetendría
    assert w.recording and w.idle == "" and w._shown[5] is True
    w._pause()                                     # reanudar: sigue donde estaba
    assert not w.pause_t0 and not w.rec.pause_evt.is_set() and w._fmt() == "00:00:05"
    assert idle_state(time.time() - w.rec.last_sound) == ""    # la pausa no cuenta como silencio
    # nivel en vivo: la barrita del canal que tiene voz se enciende
    w.rec.loop_level = 0.05
    w._loop(); assert w._shown[8] == (False, True), w._shown
    w.rec.mic_level = 0.05; w.rec.mute_evt.set()
    w._loop(); assert w._shown[8] == (False, True), "micro cortado: su barrita no se enciende"
    w.rec.mute_evt.clear()
    w._loop(); assert w._shown[8] == (True, True)
    # canal sin un solo bloque con voz tras NOSIGNAL s: se avisa en vivo, no al terminar
    assert w._no_signal() == "", "antes de NOSIGNAL no se avisa"
    w.t0 = time.time() - NOSIGNAL - 1
    w._loop(); assert w._shown[9] == "sin audio de la PC"
    w.rec.loop_voice = 1
    assert w._no_signal() == "", "micro cortado a propósito: no es falta de señal"
    w.rec.mic_off = False
    assert w._no_signal() == "micrófono sin señal"
    w.rec.mic_voice = 1
    assert w._no_signal() == ""
    # 3b: el offset de un evento no cuenta las pausas, y captured_at lleva zona horaria
    w.events, w.pause_t0, w.t0 = [], 0, time.time() - 100
    w._pause(); w.pause_t0 -= 20; w.t0 -= 20       # 20 s en pausa
    w._pause(); w._event("capture", file="x.png")
    e = w.events[0]
    assert e["id"] == "E001" and abs(e["offset"] - 100) < 1, e
    assert datetime.datetime.fromisoformat(e["captured_at"]).tzinfo, e
    w.events = []
    # tooltips: por coordenadas, así que sobreviven al repintado de cada tick
    assert w._tip_at(Widget.REC, 26) == "rec" and w._tip_at(Widget.GEAR, 27) == "gear"
    assert w._tip_at(Widget.ASK, 27) == "ask" and "ask" in Widget.NEEDS_REC   # P7, 17/12
    # 17/12: al pasar el mouse el halo crece en HOVER_STEPS cuadros; los apagados no se animan
    w._set_hover("gear")
    while w._hover_job:
        w.root.after_cancel(w._hover_job); w._hover_step()
    assert w._hov == "gear" and w._hover_k == Widget.HOVER_STEPS
    assert len(w.c.find_withtag("gear")) == 2, "halo + ícono"
    w._set_hover(None)
    assert w._hov is None and w._hover_job is None and len(w.c.find_withtag("gear")) == 1
    rec_ = w.recording; w.recording = False
    w._set_hover("mic"); assert w._hov is None, "sin grabar, el micro no se anima"
    w.recording = rec_
    # P5 (17/12): en Meet los participantes salen de UIA (fixture: los textos de la sesión del
    # 10/11, anonimizados), sin captura; en Zoom, OCR como siempre
    meet = ["Alvaro Cerpa", "Rosales Piñon", "Se ha quitado el botón Volver a Meet de la pantalla",
            "compras", "meet.google.com", "Patricia Marín"]
    g_ = {k: globals()[k] for k in ("uia_texts", "title_of", "grab_png", "ocr_png")}
    vistos_ = []
    globals().update(uia_texts=lambda h: meet, title_of=lambda h: "Meet - ksx-khyw-wxh",
                     grab_png=lambda *a: vistos_.append("captura"),
                     ocr_png=lambda p: ["Ana Ruiz"])
    try:
        gente_ = (w.rec_people, w.rec_samples)
        w.rec_people, w.rec_samples = type(w.rec_people)(), 0
        w._people(1)
        assert set(w.rec_people) == {"Alvaro Cerpa", "Rosales Piñon", "Patricia Marín"}, w.rec_people
        assert not vistos_, "Meet no captura ni hace OCR"
        globals()["title_of"] = lambda h: "Zoom Meeting"
        w._people(1)
        assert "Ana Ruiz" in w.rec_people and vistos_ == ["captura"], "Zoom: OCR"
    finally:
        globals().update(g_)
        w.rec_people, w.rec_samples = gente_
    rec_, live_ = w.recording, w.live
    w.recording = False
    w._hit("ask", w._open_ask)
    assert w.label == "dale grabar primero", w.label
    w.recording, w.live = True, rec_ or object()      # grabando: abre «Preguntar sobre la reunión»
    w._hit("ask", w._open_ask)
    assert w.ask_win and w.ask_win.winfo_exists()
    w.ask_win.destroy()
    w.recording, w.live = rec_, live_
    assert w._tip_at(Widget.LVL + 2, 20) == "lvl" and w._tip_at(Widget.GRIP, 27) is None
    assert all(hasattr(Widget, k.upper()) for k in TIPS), "cada tooltip necesita su x"
    w._set_tip("gear"); w._show_tip()
    assert w._tip.winfo_exists() and "Configuración" in TIPS["gear"]
    w._set_tip(None); assert w._tip is None and w._tip_job is None
    toggles = []                                   # el atajo global llega a toggle() en el hilo de Tk
    w.toggle = lambda: toggles.append(1)
    w._hot = True; w._loop()
    assert not w._hot and toggles == [1]
    w._tray_ask = ("proj", "A/B"); w._loop()       # 7: proyecto activo desde la bandeja
    assert active_project() == "A/B" and w._active == "A/B"
    w._tray_ask = ("proj", ""); w._loop(); assert active_project() == ""
    w._tray_ask = "rec"; w._loop()                 # punto 2: la bandeja llega a toggle()
    assert w._tray_ask is None and toggles == [1, 1]
    del w.toggle
    # F4.1: la reunión por el título de la ventana, y el «¿grabo?» apenas se abre
    assert meeting_name("Zoom Meeting - l) OFICINA EAVG") == "OFICINA EAVG"
    assert meeting_name("Zoom Meeting - Innovación 2026") == "Innovación 2026"
    assert [generic_meeting(n) for n in ("", "fyh-wzom-fyr", "Unión a la reunión",
                                         "OFICINA FAS", "S.Purepecha")] == [1, 1, 1, 0, 0]
    assert meeting_name("Zoom Meeting") == "" and meeting_name("Reunión de Zoom") == ""
    assert meeting_name("Meet - abc-defg-hij - Google Chrome") == "abc-defg-hij"
    assert meeting_name("Sync semanal | Reunión | Microsoft Teams") == "Sync semanal"
    assert meeting_name("Chat | Microsoft Teams") is None
    assert meeting_name("3 líneas vs 30 - YouTube - Google Chrome") is None
    assert isinstance(window_titles(), list)
    real_now = globals()["meeting_now"]
    globals()["meeting_now"] = lambda: (1, "OFICINA")
    grabando = w.recording
    w.recording = True; w._screen, w._ticks, w._meeting, w._asked, w.label = True, 9, None, 0, ""
    w._screen_tick(); assert w.label == "", "grabando no pregunta"
    # 5.1: de la antesala al nombre real, y un nombre real no vuelve a la antesala
    for visto, queda in (("Unión a la reunión", "Unión a la reunión"), ("OFICINA", "OFICINA"),
                         ("fyh-wzom-fyr", "OFICINA"), ("", "OFICINA")):
        globals()["meeting_now"] = lambda v=visto: (1, v)
        w.rec_meeting = "" if visto == "Unión a la reunión" else w.rec_meeting
        w._ticks = 9; w._screen_tick(); assert w.rec_meeting == queda, (visto, w.rec_meeting)
    # 5.0: la sonda de UIA, una vez por grabación, al minuto y solo en modo diagnóstico
    real_probe, sondas = globals()["uia_probe"], []
    globals()["uia_probe"] = lambda h: sondas.append(h)
    t0_, w.t0, w._probed = w.t0, time.time() - 61, False
    w._ticks = 9; w._screen_tick(); time.sleep(0.1); assert sondas == [], "sin debug no hay sonda"
    apply_debug({"debug": True})
    for _ in range(2):
        w._ticks = 9; w._screen_tick()
    time.sleep(0.1); assert sondas == [1], sondas
    apply_debug({}); globals()["uia_probe"], w.t0 = real_probe, t0_
    globals()["meeting_now"] = lambda: (1, "OFICINA")
    w.recording, w._ticks, w._meeting = False, 9, None
    w._screen_tick(); assert w.label == ASK_MSG and w._meeting == (1, "OFICINA")
    w._clear(ASK_MSG); w._asked = 0; w._ticks = 9
    w._screen_tick(); assert w.label == "", "la misma reunión no vuelve a preguntar"
    w._ticks, w._meeting = 0, None                     # como en _loop: los dos ticks juntos
    for _ in range(10):
        w._screen_tick(); w._keep_visible()
    assert w._meeting == (1, "OFICINA"), "en el loop, _screen_tick no llega a mirar"
    w._clear(ASK_MSG)
    w._screen, w.recording = False, grabando; globals()["meeting_now"] = real_now
    # F4.4: los nombres de los mosaicos, sin la interfaz ni el ruido de una sola muestra
    assert names_in(["Zoom", "Workplace", "Meeting", "Jonathan Renteria Quintos's scree",
                     "Eric Vazqu", "Mute", "Share Screen", "M Recibidos - jom X Resultados",
                     "JonathãtVRenteriáVQuintos", "Ana Ruiz (Host)", "YouTube Spotify",
                     "INSTRUCCIONES VS DECLARACIONEs"]) == [
        "Jonathan Renteria Quintos", "Eric Vazqu", "Ana Ruiz"]
    w.rec_people.clear(); w.rec_meeting = "OFICINA"
    w.rec_people.update(["Eric Vazqu", "Ana Ruiz"]); w.rec_people.update(["Eric Vazqu", "Ruido Raro"])
    w.rec_people.update(["Eric Vazqu", "Ana Ruiz"]); w.rec_samples = 3
    assert w._extra() == {"meeting": "OFICINA", "participants": ["Eric Vazqu", "Ana Ruiz"]}
    w.rec_people.update(["Eric Vazquez", "Eric Vazquez"])    # el mismo, leído entero
    assert w._extra()["participants"] == ["Ana Ruiz", "Eric Vazquez"]
    w.rec_people.clear(); w.rec_meeting = ""; assert w._extra() == {}
    w.rec_people.update(["Tablero Principal"] * 2 + ["Ana Ruiz"] * 9); w.rec_samples = 10
    assert w._extra()["participants"] == ["Ana Ruiz"], "2 de 10 muestras es una pantalla compartida"
    w.rec_people.clear()
    # 5.3: el mosaico con el borde de «hablando» (verde de Zoom), y su nombre
    from PIL import Image as _I, ImageDraw as _D, ImageFont as _F
    pant = _I.new("RGB", (800, 450), (20, 20, 22)); dib = _D.Draw(pant)
    dib.rectangle((700, 10, 720, 30), fill=SPEAKING_RGB[0])          # el escudo de seguridad
    dib.rectangle((100, 60, 400, 230), outline=SPEAKING_RGB[0], width=3)
    dib.rectangle((110, 190, 330, 222), fill=(40, 40, 44))
    dib.text((114, 190), "% Sophia Martínez", fill="white", font=_F.truetype("segoeui.ttf", 22))
    assert speaking_rect(np.asarray(pant)) == (100, 60, 301, 171), speaking_rect(np.asarray(pant))
    assert tile_name(pant, (100, 60, 301, 171)) == "Sophia Martínez"
    r2 = speaking_rect(np.asarray(pant)[::2, ::2])
    assert r2 and all(abs(a * 2 - b) <= 2 for a, b in zip(r2, (100, 60, 301, 171))), r2
    lleno = _I.new("RGB", (400, 300)); _D.Draw(lleno).rectangle((50, 50, 300, 200), fill=SPEAKING_RGB[0])
    assert speaking_rect(np.asarray(lleno)) is None, "un bloque verde no es un mosaico"
    assert speaking_rect(np.zeros((300, 400, 3), np.uint8)) is None
    # 17/12: Zoom redondea las esquinas: la línea de arriba arranca 7 px adentro del costado
    red = np.zeros((300, 400, 3), np.uint8)
    red[50, 107:213] = red[117, 104:216] = SPEAKING_RGB[0]       # arriba y abajo, recortadas
    red[57:111, 100] = red[57:111, 219] = SPEAKING_RGB[0]        # costados, más afuera
    assert speaking_rect(red), "miniatura con esquinas redondeadas"
    # 18/12: el verde nuevo de Zoom Workplace, en sus dos tonos (borde y brillo de adentro)
    for col in ((67, 207, 85), (74, 233, 95)):
        nuevo = np.zeros((300, 400, 3), np.uint8)
        nuevo[50, 107:213] = nuevo[117, 104:216] = col
        nuevo[57:111, 100] = nuevo[57:111, 219] = col
        assert speaking_rect(nuevo), col
    # P4: la etiqueta del mosaico grande en la vista de orador; los botones no son nombres
    o_ = globals()["ocr_png"]
    globals()["ocr_png"] = lambda p: ["Audio", "Video", "Angel Maldonado", "Participants"]
    try:
        assert orador_name(_I.new("RGB", (971, 515))) == "Angel Maldonado"
        # 18/12: solo si el OCR de participantes lo vio (2+ veces): no el texto de una lámina
        C_ = __import__("collections").Counter
        assert orador_name(_I.new("RGB", (971, 515)), C_({"Angel Maldonado": 1})) == ""
        assert orador_name(_I.new("RGB", (971, 515)), C_({"Angel Maldonad": 3})) == "Angel Maldonad"
    finally:
        globals()["ocr_png"] = o_
    assert clean_tile_name(["Ox", "Felipe Antonio's screen", "Juan Alberto Ruiz"]) == "Juan Alberto Ruiz"
    assert clean_tile_name(["%", ""]) == ""
    # 5.4: «Los demás» toma el nombre del que hablaba; quien graba y lo poco solapado no
    hab = [(0, "Ana Ruiz"), (10, ""), (20, "Eric Vazquez"), (30, "Juan Ruiz")]
    out = name_speakers([(1, THEM_LABEL, "a", 8), (2, "Eric", "b", 3), (12, THEM_LABEL, "c", 15),
                         (21, THEM_LABEL, "d", 25), (28, THEM_LABEL, "e", 40), (9, THEM_LABEL, "f", 19)],
                        hab, "Eric")
    assert [x[1] for x in out] == ["Ana Ruiz", "Eric", THEM_LABEL, THEM_LABEL, "Juan Ruiz",
                                   THEM_LABEL], out
    assert name_speakers([(1, THEM_LABEL, "a")], [], "Yo") == [(1, THEM_LABEL, "a")]
    # 17/12: reunión de dos, sin borde (Zoom en vista de orador): «Los demás» es el otro
    dos = name_speakers([(1, THEM_LABEL, "a", 3), (4, "Eric", "b", 6)], [], "Eric",
                        ["Eric Vazquez", "Angel Maldonado"])
    assert [x[1] for x in dos] == ["Angel Maldonado", "Eric"], dos
    assert name_speakers([(1, THEM_LABEL, "a")], [], "Eric", ["Eric V", "Ana", "Luis"]) \
        == [(1, THEM_LABEL, "a")], "con dos o más otros no se adivina"
    w.rec_speakers = [(3.0, "Ana Ruiz"), (9.0, ""), (12.0, "Juan Alberto Ruiz")]
    w.rec_people.update(["Juan Alberto", "Juan Alberto", "Pedro Paz", "Pedro Paz"]); w.rec_samples = 2
    assert w._extra() == {"participants": ["Ana Ruiz", "Juan Alberto Ruiz", "Pedro Paz"],
                          "speakers": [[3.0, "Ana Ruiz"], [9.0, ""], [12.0, "Juan Alberto Ruiz"]]}
    w.rec_speakers = []; w.rec_people.clear(); w.rec_samples = 0
    real_grab, real_mn, real_cov = (globals()[k] for k in ("grab_image", "meeting_now", "covered"))
    tapada = [False]
    globals()["grab_image"], globals()["meeting_now"] = (lambda h=None: pant), (lambda: (1, "z"))
    globals()["covered"] = lambda h, r: tapada[0]
    rec_, rid_, t0_ = w.recording, w.rec_id, w.t0
    w.recording, w.rec_id, w.t0, w.pause_t0 = True, "spk", time.time() - 5, 0
    hilo = threading.Thread(target=w._speakers, args=("spk",)); hilo.start()

    def hasta(n):
        for _ in range(150):
            if len(w.rec_speakers) >= n:
                return
            time.sleep(0.1)
    hasta(1)
    globals()["meeting_now"] = lambda: None            # Zoom minimizado: no se arrastra a Sophia
    hasta(2)
    globals()["meeting_now"] = lambda: (1, "z"); hasta(3)
    tapada[0] = True; hasta(4)                         # otra app encima con el mismo verde: nadie
    w.recording = False; hilo.join(10)
    assert [n for _, n in w.rec_speakers] == ["Sophia Martínez", "", "Sophia Martínez", ""] \
        and w.rec_speakers[0][0] >= 5, w.rec_speakers
    # H3a: con debug, sin borde un rato, queda la captura de la ventana (con print_window no hace
    # falta que no esté tapada)
    vacia = _I.new("RGB", (800, 450), (20, 20, 22)); vacia.info["pw"] = True
    globals()["grab_image"] = lambda h=None: vacia
    apply_debug({"debug": True})
    w.recording = True
    hilo = threading.Thread(target=w._speakers, args=("spk", 0)); hilo.start()
    spk = os.path.join(NOTAS, "spk_spk01.png")
    for _ in range(80):
        if os.path.exists(spk):
            break
        time.sleep(0.1)
    w.recording = False; hilo.join(10); apply_debug({})
    assert os.path.exists(spk), "sin borde: la captura"
    with _I.open(spk) as f_:
        assert f_.size == (400, 225), f_.size
    os.remove(spk)
    globals()["grab_image"], globals()["meeting_now"], globals()["covered"] = \
        real_grab, real_mn, real_cov
    w.recording, w.rec_id, w.t0, w.rec_speakers = rec_, rid_, t0_, []
    assert "PARTICIPANTES EN PANTALLA: Eric Vazqu, Ana Ruiz" in cuando(
        {"id": "20260930_101500", "participants": ["Eric Vazqu", "Ana Ruiz"]})
    # 5.5: preguntas en vivo. El .wav a medio escribir se lee, y cada pregunta sube solo lo nuevo
    ruido = lambda s_: (np.random.default_rng(1).standard_normal(int(SR * s_)) * .3).astype("float32")
    vivos = {k: _open_wav(chan_path("vivo", k)) for k in ("mic", "loop")}
    for w_ in vivos.values():
        w_.writeframes(_to_i16(ruido(5)))
    assert len(wav_tail(chan_path("vivo", "mic"), 0)) == 5 * SR, "sin cerrar el .wav"
    assert len(wav_tail(chan_path("vivo", "mic"), 2 * SR)) == 3 * SR
    assert len(wav_tail(os.path.join(NOTAS, "no-esta.wav"), 0)) == 0

    class _Whisper:
        def __init__(s_):
            s_.subido, s_.audio = [], s_
            s_.transcriptions = s_
        def create(s_, file, **kw):
            dur = (len(file[1]) - 44) / 2 / SR
            s_.subido.append(dur)
            return {"segments": [{"start": 0, "end": dur, "text": f"frase {len(s_.subido)}"}]}
    wh, lv = _Whisper(), LiveTranscript("vivo", "Eric")
    lv.update(wh)
    assert [round(x) for x in wh.subido] == [5, 5], wh.subido
    for w_ in vivos.values():
        w_.writeframes(_to_i16(ruido(3)))
    lv.update(wh); lv.update(wh)                  # la tercera no tiene nada nuevo
    assert [round(x) for x in wh.subido] == [5, 5, 3, 3], wh.subido
    assert lv.segs[-1][0] == 5.0 and lv.segs[-1][1] == THEM_LABEL, lv.segs[-1]
    assert "Eric: frase 3" in lv.text() and "Los demás: frase 4" in lv.text(), lv.text()
    for w_ in vivos.values():
        w_.close()
    real_live = globals()["LIVE_SECS"]            # la primera pregunta: solo los últimos minutos
    globals()["LIVE_SECS"] = 2
    real_tail, leidos = globals()["wav_tail"], []
    globals()["wav_tail"] = lambda p, s: leidos.append(s) or real_tail(p, s)
    wh2, lv2 = _Whisper(), LiveTranscript("vivo", "Eric")
    lv2.update(wh2)
    globals()["wav_tail"] = real_tail
    assert leidos == [6 * SR, 6 * SR], ("la primera pregunta lee solo la cola", leidos)
    assert [round(x) for x in wh2.subido] == [2, 2] and lv2.segs[0][0] == 6.0, (wh2.subido, lv2.segs)
    globals()["LIVE_SECS"] = real_live
    real_ask, real_groq, vistos = globals()["ask_text"], globals()["Groq"], []
    globals()["ask_text"] = lambda c, t, q: vistos.append((c, t, q)) or "ok"
    globals()["Groq"] = lambda **kw: wh
    assert live_question(lv, "", "¿qué dijo?", {"key": "k", "gemini_key": "g"}) == "ok"
    c_, t_, q_ = vistos[0]
    assert "Eric: frase 3" in t_ and "ACTAS ANTERIORES" not in t_ and getattr(c_, "relevo", 1) is None
    globals()["ask_text"], globals()["Groq"] = real_ask, real_groq
    for k in ("mic", "loop"):
        os.remove(chan_path("vivo", k))
    w.recording, w.live = False, None
    w._open_ask(); assert w.label == "Pregunta en vivo: solo grabando"
    w._clear("Pregunta en vivo: solo grabando")
    w.recording, w.live = True, lv
    w._open_ask(); assert w.ask_out.get("1.0", "end").startswith("Escribí la pregunta")
    w._show_reply("¿qué dijo?\n\nok"); assert w.ask_out.get("1.0", "end").strip().endswith("ok")
    w.ask_win.destroy(); w.ask_win = w.ask_box = w.ask_out = None
    w.recording, w.live = grabando, None
    p_ = os.path.join(NOTAS, "ventana.png")           # captura de una sola ventana
    grab_png(p_, ctypes.windll.user32.GetDesktopWindow())
    from PIL import Image as _I
    assert _I.open(p_).size[0] > 100; os.remove(p_)
    barra = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)   # la sonda, de verdad
    if barra:
        sal = uia_probe(barra, muestras=2, tope=10)
        assert sal[:1] and sal[0].startswith("===") and any("muestra 2" in x for x in sal), sal[:5]
        # H4: las llamadas de Win32 de verdad, sobre la barra de tareas. Si está tapada o no
        # depende de lo que haya en pantalla (un aviso encima): solo que respondan
        im_ = print_window(barra)
        assert im_ is None or (im_.info["pw"] and im_.width > 0)
        assert covered(barra, (5, 5, 0, 0)) in (True, False)
    # 9b: «¿grabo?» con contadores falsos (bloques con voz del monitor)
    assert not meeting_hint(0, 30), "voz solo en la PC (un video) no avisa"
    assert meeting_hint(20, 0) and not meeting_hint(19, 0)
    assert meeting_hint(8, 8) and not meeting_hint(1, 25)
    blk = SR / BLOCK                               # bloques por segundo
    w.mon, w._asked = ns(mic_voice=0, loop_voice=0), 0
    w._hist.clear(); w._ask_tick(); assert w.label == ""
    w.mon.mic_voice = int(20 * blk) + 1
    w._ask_tick(); assert w.label == ASK_MSG, "20 s hablando sin grabar"
    w._clear(ASK_MSG); w.mon.mic_voice += int(25 * blk)
    w._ask_tick(); assert w.label == "", "no repite antes de ASK_AGAIN"
    w._asked -= ASK_AGAIN + 1
    w._ask_tick(); assert w.label == ASK_MSG, "pasado ASK_AGAIN, sí"
    w._clear(ASK_MSG); w.mon = None
    w.root.deiconify(); w.root.update()
    w._tray_ask = "vis"; w._loop(); w.root.update()
    assert not w.root.winfo_viewable(), "vis oculta"
    w._tray_ask = "vis"; w._loop(); w.root.update()
    assert w.root.winfo_viewable(), "y vuelve a mostrar"
    w.root.withdraw()
    w.recording, w.rec, w.jobs = False, None, 0
    assert w._take_notes() == ""                   # sin bloc abierto, no hay notas
    w._open_notes(); w.notes_win.withdraw()        # el bloc alimenta la sesión y queda vacío
    w.notes_box.insert("1.0", "ojo con el gasto")
    assert w._take_notes() == "ojo con el gasto" and w._take_notes() == ""
    # notch: plegado no hay controles, solo la pestañita
    w._animate(0, instant=True)
    assert w.c.find_withtag("pill") and not w.c.find_withtag("rec")
    assert w._tip_at(Widget.REC, 26) is None, "plegado no hay tooltips"
    w._peek(); assert w._anim and w._fold_job      # algo nuevo que ver: abre y arma el plegado
    w._animate(1, instant=True); w._cancel_fold()
    w.idle = "warn"; w._fold(); assert w._open == 1 and not w._anim, "ocupado no se pliega"
    w.idle = ""; w._fold(); assert w._anim, "limpio sí"
    w._animate(0, instant=True); assert w._open == 0
    w.jobs = 1; w._animate(1, instant=True); w._fold()
    assert w._anim, "transcribiendo también se pliega"
    w.jobs = 0; w._animate(0, instant=True)
    w._animate(1, instant=True); w._pinned = True
    w._fold(); assert w._open == 1 and not w._anim, "fijado nunca"
    w._pinned = False
    # 18/12: el estado vertical no parte palabras; lo que no entra se abrevia con punto
    import tkinter.font as tkfont
    f7 = ("Segoe UI", 7, "normal")
    for txt in ("transcribiendo 2", "¿seguir grabando?", "en pausa", "sin audio de la PC"):
        lin = w._fit(txt, f7).split("\n")
        assert all(tkfont.Font(root=w.root, font=f7).measure(x) <= 48 for x in lin), lin
        assert all(a.rstrip(".") in txt for x in lin for a in x.split()), lin
    # 18/12: dónde se soltó el notch, en su monitor; cambiado el borde, al centro del nuevo
    mon, work = monitor_rects()
    assert work[0] >= mon[0] and work[2] <= mon[2] and screen_area() in (mon, work)
    w.edge = "top"; w._place(at=(work[0] + 300, work[1] + 5))
    assert abs(w._center()[0] - (work[0] + 300)) <= 1 and w._area in (mon, work)
    w._moved = True; w._drop()
    assert load_settings()["pos"] == [w._center()[0], w._center()[1], "top"]
    w.edge = None; w._st_mtime = -1; w._read_theme()
    assert w._pos == (w._center()[0], w._center()[1])
    st = load_settings(); st["edge"] = "left"; save_settings(st); w._st_mtime = -1; w._read_theme()
    assert w._pos == ((work[0] + work[2]) // 2, (work[1] + work[3]) // 2)
    st["edge"] = "top"; st.pop("pos"); save_settings(st); w._st_mtime = -1; w._read_theme(); w._place()
    # los cuatro bordes: cada control cae dentro de la ventana y el tooltip lo encuentra
    w.recording = True
    for e in EDGES:
        w.edge = e; w._place(); w._animate(1, instant=True)
        cw, ch = w._size()
        assert (cw < ch) == (e in ("left", "right")), e
        for tag in ("rec", "mic", "shot", "pause", "ask", "note", "gear", "expand", "quit", "drag"):
            x1, y1, x2, y2 = w.c.bbox(tag)
            assert -1 <= x1 and x2 <= cw + 1 and -1 <= y1 and y2 <= ch + 1, (e, tag, w.c.bbox(tag))
        for tag in ("rec", "gear", "lvl"):
            assert w._tip_at(*w._from(*w._pt(w._ax(tag), 26))) == tag, (e, tag)
    w.recording = False
    w.edge = "top"; w._place()
    # «Cerrar TakeMyNotes» manda WM_CLOSE: tiene que pasar por _quit, no destruir a lo bruto
    assert w.root.protocol("WM_DELETE_WINDOW"), "sin protocolo, WM_CLOSE cerraría grabando"
    if w.tray:
        w.tray.stop()
    w.root.destroy()
    logging.disable(logging.NOTSET)
    print("selftest ok")


if __name__ == "__main__":
    # Accesos del menú Inicio (ver installer.iss): TakeMyNotes = el widget, --window = sesiones,
    # --settings = Configuración, --quit = cerrar todo
    if "--selftest" in sys.argv:
        selftest()
    elif "--quit" in sys.argv:
        sys.exit(0 if quit_all() else 1)
    elif "--settings" in sys.argv:
        launch_window("settings")
    else:
        win = "--window" in sys.argv
        try:
            migrate_app_dir()       # antes del log: el log nuevo ya se abre en notas/.app
        except Exception:
            pass                    # sin log todavía; la próxima vez lo vuelve a intentar
        setup_log("window" if win else "widget")
        log.info("inicio")
        try:
            if win:
                window_main()
            elif take_lock(WIDGET_MUTEX):   # el handle vive lo que vive el proceso: lo suelta el SO
                threading.Thread(target=portable_first_run, daemon=True).start()
                Widget().run()
            else:
                log.info("ya hay un widget abierto")   # abrir la app dos veces no da dos pills
        except Exception:
            log.exception("crash")    # sin consola, morir en silencio no es opción
            raise
