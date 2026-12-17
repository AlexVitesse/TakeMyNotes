# Auditoría de los cambios del 21/10/2026 (fase 5, versión 1.0006)

Resultado: los cinco commits de hoy son coherentes con `docs/plan-2026-10-21.md`, el selftest y
`check_ui.js` pasan, y la documentación quedó alineada. Hubo **una corrección necesaria**
(memoria en la primera pregunta en vivo de una reunión larga), **ya aplicada**, y una nota menor
también aplicada. La segunda parte mide lo que la fase 5 le cuesta a una PC Windows modesta
(8 GB, con Zoom o Teams abiertos) y deja tres mejoras concretas, sin aplicar: se prueban después
de la reunión de hoy.

## Alcance y evidencia

- Rama `fase-5-quien-habla`, commits `debf124` → `7247f2c` (5 commits, todos del 21/10).
- Diff completo de `takemynotes.py` (+590 / −60), más `CHANGELOG.md`, `README.md`, `installer.iss`,
  `docs/plan-2026-10-21.md`, `docs/pipeline.md`, `docs/pruebas.md`.
- `.venv\Scripts\python takemynotes.py --selftest`: `selftest ok`, antes y después de las
  correcciones.
- `node check_ui.js`: `check ui ok`.
- Reproducción del hallazgo 1 con un `.wav` sintético de 60 min y `tracemalloc`; mediciones de
  rendimiento sobre una captura real de 1920×1080 en esta PC. Todo en carpetas temporales, sin
  tocar `notas/` ni llamar a Groq.

Lo que se verificó y está bien:

- **OCR antes del WebP**: `publish` devuelve `None` si la sesión no está `done`, y en
  `_do_transcription` `ocr_events` corre antes de `republish`. La única conversión a WebP pasa
  después de leer el PNG, como dice el docstring de `to_webp`.
- **Rutas `.png` fijas**: ninguna fuera de las capturas sin publicar (`<sid>_shotNN.png`), que
  siguen siendo PNG a propósito. `MIMES` ya sirve `.webp`; `ui/` no filtra por extensión.
- **Pregunta en vivo no gasta Gemini**: `live_question` arma el cliente con `gemini_key=""`, así
  que siempre va a Groq (`relevo` queda `None`, cubierto por el selftest).
- **Nombre de la reunión (5.1)**: la antesala de Teams y el código de Meet no pisan un nombre
  real; la letra de orden de las salas de Zoom se quita.
- **Atajos**: `Ctrl+Shift+R` y `Ctrl+Alt+P` se registran por separado; si uno está tomado, el
  otro sigue funcionando.
- **Versión y docs**: `installer.iss` y `CHANGELOG.md` dicen 1.0006; README, `pipeline.md` y
  `pruebas.md` ya hablan de WebP, de Ctrl+Alt+P y de la sonda de UIA. No quedan referencias a
  `Ctrl+Shift+P` ni a `tools/poc_pantalla.ps1` fuera del historial.

## Hallazgos de corrección (aplicados)

### 1. [P2] La primera pregunta en vivo cargaba en memoria el canal entero desde el inicio

Ubicación: `takemynotes.py`, `LiveTranscript.update` (sección «preguntas en vivo (5.5)»).

`wav_tail(path, start)` lee desde `start` hasta el final del archivo y lo convierte entero a
`float32`; `update` recién después recortaba `raw[-LIVE_SECS * SR:]`. En la primera pregunta
`self.pos` vale 0, así que se leía toda la grabación para quedarse con los últimos 10 min. Es la
misma situación que `wav_chunks` documenta como causa del `MemoryError` de la reunión de 1 h 45
en una máquina de 8 GB con Teams abierto.

Medido (60 min de audio, un canal):

| Lectura | Pico de memoria | Audio útil |
|---------|-----------------|------------|
| Desde 0 (antes) | 549 MB | 36 MB |
| Solo la cola de 10 min (ahora) | 91 MB | 36 MB |

**Aplicado:** `update` calcula el punto de partida por tamaño de archivo
(`max(pos, frames - LIVE_SECS * SR)`) antes de leer; `wav_tail` no cambió. Selftest: assert
nuevo que falla si la primera pregunta vuelve a leer más que la cola
(`leidos == [6 * SR, 6 * SR]`).

### 2. [P3] `name_speakers` descarta a quien comparta nombre de pila con quien graba

Se compara solo la primera palabra. Es una simplificación razonable (el mosaico propio puede
marcarse por retraso del borde) pero era un techo sin anotar. **Aplicado:** comentario
`ponytail:` en `name_speakers`, sin cambiar el comportamiento.

## Rendimiento en una PC Windows modesta

Lo que corre en el proceso del widget **mientras se graba** con «Leer la pantalla» activada,
que es el modo normal de uso. Medido en esta PC sobre una captura real de 1920×1080; en una
máquina más lenta los milisegundos crecen pero las proporciones se mantienen.

| Trabajo | Cada | Costo medido | Memoria pico | Quién |
|---------|------|--------------|--------------|-------|
| `_speakers`: captura + `speaking_rect` | 1 s | 119 ms (33 captura + 64 numpy + conversiones) | 94 MB | nuevo (5.3) |
| `tile_name`: PNG a disco + PowerShell OCR | cuando el borde cambia de mosaico (caché 60 s) | ~2 s de CPU | — | nuevo (5.3) |
| `_people`: captura + PNG + PowerShell OCR | 60 s | ~2 s de CPU | — | F4.4 |
| `uia_probe` (solo `debug`) | 1 vez, 90 s seguidos | 2 consultas/s al árbol de UIA de Zoom | — | nuevo (5.0) |
| `meeting_now()` | 1 s (en `_speakers`) y 5 s | 0,2 ms | — | — |
| `_loop` de Tk | 0,5 s | despreciable; repinta solo si cambió | — | — |
| Pregunta en vivo | a pedido | Whisper + chat en red | 91 MB (corregido) | nuevo (5.5) |

En números: `_speakers` ocupa **~12% de un núcleo todo el tiempo** que dura la reunión, y
reserva y libera ~100 MB por segundo (el `int16` de 1920×1080×3 para la máscara de color y sus
temporales). En una PC de 8 GB con Zoom, Chrome y Teams abiertos eso es lo que separa «el
ventilador no se nota» de «la llamada se entrecorta». El resto es puntual.

Lo que **no** vale la pena tocar: la captura por `bbox` de PIL no ahorra nada (PIL captura el
escritorio virtual entero y recorta, medido igual: 33 ms), `meeting_now` es gratis, y el `_loop`
de Tk ya repinta solo si cambió algo.

### R1. [P2] `_speakers`: analizar a media resolución y cada 2 s

Ubicación: `Widget._speakers` y `speaking_rect`.

Medido con la misma captura:

| Variante | Por ciclo | Memoria pico |
|----------|-----------|--------------|
| Hoy (1920×1080, cada 1 s) | 119 ms | 94 MB |
| A 1/2 (`a[::2, ::2]`) | 53 ms | 23 MB |
| A 1/2 y cada 2 s | 53 ms cada 2 s | 23 MB |

De ~12% de un núcleo a ~2,5%, y de 100 MB/s de temporales a 12 MB/s. El borde de Zoom tiene
3 px: a la mitad queda 1-2 px y la búsqueda de dos rectas largas con costados del color sigue
funcionando; `TILE_MIN = (60, 40)` a media escala exige mosaicos de 120×80 px reales, que es lo
que mide cualquier mosaico legible. Cada 2 s alcanza: `name_speakers` atribuye por solape de
≥30% del segmento, y un segmento de Whisper dura más que eso.

**Cambio** (dos líneas en `_speakers`, nada en `speaking_rect`):

```python
            time.sleep(2)                     # cada 2 s: name_speakers mira solapes, no instantes
            ...
                im = grab_image(m[0]).convert("RGB")
                r = speaking_rect(np.asarray(im)[::2, ::2])   # a 1/2: 4 veces menos numpy
                r = tuple(v * 2 for v in r) if r else None    # de vuelta a píxeles reales
```

**Assert:** en el selftest ya existe `assert speaking_rect(np.asarray(pant)) == (100, 60, 301, 171)`;
agregar a su lado:

```python
    r2 = speaking_rect(np.asarray(pant)[::2, ::2])
    assert r2 and all(abs(a * 2 - b) <= 2 for a, b in zip(r2, (100, 60, 301, 171))), r2
```

y en la prueba del hilo `_speakers` (la que espera «Sophia Martínez») el tiempo de espera
`for _ in range(100): … time.sleep(0.1)` pasa a `range(150)` por el `sleep(2)`.

Validar en la reunión de Zoom de hoy: que el log siga diciendo `hablando: '…'` con el nombre
bien. Si a 1/2 el borde se pierde (lo sabremos porque deja de aparecer), volver a resolución
completa y quedarse solo con el `sleep(2)`, que es la mitad del ahorro.

### R2. [P3] `tile_name`: recordar el nombre por posición 5 min, no 60 s

Ubicación: `Widget._speakers`, `cache[k][1] > 60`.

Cada vez que el borde vuelve a un mosaico que no se leyó en el último minuto, se escribe un
PNG y se levanta PowerShell (~2 s de CPU, el arranque de PowerShell). En una conversación de
cuatro personas que se alternan, son hasta 4 OCR por minuto, además del de `_people`. Zoom
reordena los mosaicos solo cuando alguien entra o sale; 300 s es un compromiso mejor que 60 s.

**Cambio:** `60` → `300` en esa línea y en el comentario `ponytail:` del docstring. Sin assert
nuevo: la prueba del hilo ya cubre la caché.

### R3. [P3] `uia_probe`: 30 s en vez de 90 s, y apagarla después de las pruebas

Ubicación: `uia_probe(hwnd, muestras=120, tope=90)` y `_screen_tick`.

Las consultas a UI Automation las atiende el proceso de **Zoom**, no el nuestro: durante los 90 s
de sonda, Zoom responde 2 veces por segundo a un `FindAll(Descendants)` de toda su ventana. En
una PC justa, ese es el minuto en que la llamada puede trabarse. Como `settings.json` tiene
`"debug": true`, hoy corre en todas las grabaciones.

**Cambio en dos tiempos:**

1. Ahora: `muestras=60, tope=30`. Treinta segundos muestran igual lo que cambia cuando alguien
   habla, que es lo que se busca.
2. Después de las reuniones de Teams y Meet del 22/10, cuando ya se sepa qué expone cada app:
   quitar la sonda de `_screen_tick` (o condicionarla a una clave `"uia_probe": true` en
   `settings.json`, que nadie tiene puesta). `debug` tiene que poder quedarse encendido sin
   costarle nada a la reunión.

### Lo que queda igual, con el porqué

- `_people` cada 60 s (~2 s de CPU por el arranque de PowerShell): ya está anotado como
  `ponytail:` en `OCR_PS`; el paso a los paquetes `winrt` ahorra ese arranque y es el cambio
  correcto si alguna vez molesta. No hoy.
- Las conversiones a WebP al publicar: una vez por sesión, en el hilo de fondo, ~15 s para 61
  capturas. No compite con nada.
- La transcripción final: trozos de 10 min, dos canales a la vez, ~200 MB de pico. Igual que
  antes de hoy.
- La ventana grande (pywebview/WebView2) es lo más pesado de la app en memoria, pero se abre a
  demanda y se cierra; no cambió hoy.

## ¿Rust para alguna de las librerías?

Respuesta corta: **ninguna hoy lo justifica**. Lo pesado ya corre en C (numpy, Pillow,
SQLite/FTS5, WASAPI vía soundcard) o espera a la red (Groq, Gemini). El único cuello que es
nuestro y no de una librería es levantar PowerShell.

| Qué usamos | Dónde duele | ¿Rust ayudaría? | Alternativa más barata |
|------------|-------------|-----------------|------------------------|
| PowerShell + `Windows.Media.Ocr` (capturas, mosaicos, participantes) | ~2 s por llamada, casi todo arranque de PowerShell | Sí: un sidecar con `windows-rs` que viva todo el proceso y reciba imágenes por stdin | Los paquetes `winrt-Windows.Media.Ocr` de Python: mismo motor, sin proceso nuevo, sin toolchain |
| PowerShell + UI Automation (`uia_probe`) | Igual, y la carga la paga Zoom | El mismo sidecar (`uiautomation` crate) | Es diagnóstico: se apaga después de las pruebas del 22/10 (R3) |
| numpy en `speaking_rect` | 64 ms y ~90 MB de temporales por captura | Sí: una pasada en Rust (pyo3) sería ~5 ms sin temporales | R1 deja 17 ms y 23 MB con dos líneas |
| Pillow (`ImageGrab`, WebP) | 33 ms la captura; WebP solo al publicar | No: ya es C | — |
| soundcard (WASAPI por CFFI) | Nada medible | No; `cpal` obligaría a reimplementar el loopback | — |
| SQLite FTS5, `wave`, DPAPI y mutex por ctypes | Nada | No | — |
| Tkinter (widget) + pywebview/WebView2 (ventana) | Memoria de WebView2 con la ventana abierta | No: Tauri usa el mismo WebView2, y el notch transparente seguiría siendo nativo | La ventana es a pedido |
| PyInstaller `.exe` | Arranque en frío de 2-4 s | No lo arregla un lanzador en Rust: el costo es cargar Python | Arranca con Windows, que es lo que ya hace |

Lo único con sentido, si algún día el OCR molesta: reemplazar PowerShell por **un** proceso que
atienda OCR y UIA. Rust es una forma, pero cuesta toolchain, firmar otro `.exe` y mantenerlo.
Los paquetes `winrt` de Python consiguen lo mismo en ~20 líneas, y es la salida que ya deja
anotada el `ponytail:` de `OCR_PS`. Orden: R1 a R3, medir, y recién `winrt` si el OCR sigue
pesando. Rust queda para cuando haya algo que medir que no sea arranque de PowerShell.

## Instrucciones, en orden

Estado al 21/10, 20:45.

1. ~~Hallazgos 1 y 2~~: **hecho** en `4a5b628` («Pregunta en vivo: leer solo la cola del .wav»),
   junto con esta auditoría. No hace falta subir la versión: 1.0006 todavía no se publicó.
2. ~~Probar en la reunión de Zoom de hoy (17:00) tal como está~~: no se sabe si se hizo antes
   de aplicar R1. Si no hay línea base, la prueba del paso 4 la reemplaza.
3. ~~R1, R2 y R3 (paso 1)~~: **hecho** en `146fff0` («Quién habla: a media resolución y cada
   2 s»), con `--selftest` y `check_ui.js` en verde:
   - R1: `_speakers` duerme 2 s y pasa `speaking_rect` sobre `[::2, ::2]`, y luego escala el
     rectángulo ×2. Selftest: el assert a 1/2 y `range(150)` en la prueba del hilo.
   - R2: caché de `tile_name` a 300 s (y el comentario `ponytail:` dice 5 min).
   - R3 (paso 1): `uia_probe(muestras=60, tope=30)`; README y `pruebas.md` dicen ~30 s.
   - Nada subido a GitHub.
4. **Falta. Probar en una reunión real el 22/10** (Zoom, Meet o Teams) con esto puesto:
   - En el log tiene que seguir apareciendo `hablando: '…'` con el nombre bien. Si deja de
     aparecer, el borde se pierde a 1/2: volver a resolución completa en `_speakers` y quedarse
     solo con el `sleep(2)`.
   - En Meet y Teams, anotar el color del borde de cada app y lo que expone UIA (`uia: …`).
5. **Falta. R3 (paso 2)**, después del punto 4: quitar `uia_probe` de `_screen_tick`, o
   condicionarla a `"uia_probe": true` en `settings.json`, para que `debug` no le cueste nada a
   la reunión.
6. **Falta.** Seguir con «Lo que falta» del plan: la tabla F4.0 de `docs/pruebas.md` y la PR
   a `main`.
7. Rust: no. Si el OCR pesa después de R1 a R3, pasar a los paquetes `winrt` de Python.
