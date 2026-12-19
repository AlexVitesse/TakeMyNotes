# Pruebas

Sin frameworks ni fixtures: dos scripts que fallan en el primer `assert` roto.

```bash
python takemynotes.py --selftest   # backend, widget y API de la ventana
node check_ui.js                   # lógica de ui/index.html
```

Regla: **cada arreglo deja un `assert`**. Sin check no está terminado.

## `python takemynotes.py --selftest`

Tarda unos 20 s. Trabaja en una carpeta temporal (`LIB`, `NOTAS` y `SETTINGS_PATH` se redirigen),
así que no toca tus notas. Hace una captura real del escritorio, pasa una imagen por el OCR de
Windows (necesita el idioma es-MX, que viene instalado) y levanta un servidor de medios en
loopback. No llama a Groq ni a Gemini: los clientes son falsos (`SimpleNamespace`), y `Groq` y
`_env_key` se reemplazan durante la prueba de punta a punta.

Qué cubre, por área:

| Área | Checks |
|------|--------|
| Modelos | relevo ante 404; 429 del día vs 429 del minuto vs 503; `humano()` por código |
| `chat()` | `content=None` con corte → aviso; vacío o `choices=[]` → error; `temperature`, tope de salida y `reasoning_effort` que se mandan |
| Resumen | tramos con notas y `HASTA AHORA`; fecha en el acta; `split_title`; `store_summary` no pisa el nombre y borra los tildes; `cuando()`; `con_relevo` |
| Acciones | `acciones()` sobre la misma acta que `check_ui.js`; `toggle_done`; `pending()` |
| Chat de la sesión | `dialog_timed` con y sin tiempos; `_ask` de una pieza con `ASK_SYS` y solo 3 del historial recortados; por tramos con `SIN DATOS`, unificación y sin aciertos (`NO_HABLO`); `Api.ask` y `clear_chat` |
| Minuta | un solo request, con el acta y la duración calculada; error guardado en `min_error` |
| Audio | `rms`, `has_voice`, `canal_mudo`, `cleanup`; **25 min reales en 3 trozos** con su tiempo base; mezcla en streaming de 25 + 12 min; trozo mudo no se sube |
| Transcripción de punta a punta | Groq falso: estado `done`, nombre desde el acta, `.wav` escrito, canales borrados; y el caso en que la sesión se borra en medio (1.3); y una sesión que ya no existe (3.1) |
| Diálogo | `dialog_turns`, `format_dialog`, tope de turno, eco (`drop_echo`) con casos reales |
| Concurrencia | ver [concurrencia.md](concurrencia.md#cómo-se-prueba) |
| Persistencia | DPAPI ida y vuelta; key nunca en claro; `_plain` sin bucle de escritura |
| Índice | FTS5: AND, prefijo, título, notas, borrado |
| API de la ventana | lista (con caché y `nosum`), búsqueda, notas, renombrar sesión y hablante, favoritos, reintentos, rutas, servidor de medios con Range y sus rechazos (token, `..`, extensiones) |
| Grabación (1.0002) | seguir al dispositivo por defecto con un `soundcard` falso; hueco sin dispositivo rellenado con ceros; mute con ceros; bandeja (despacho sin el hilo); «¿grabo?» |
| Bóveda (1.0003) | migración a `.app/`; publicar, renombrar, mover de proyecto, importar, borrar sin resucitar; fuente inmutable salvo el hablante; minuta con imágenes; proyecto saneado; minuto en la búsqueda |
| Proyecto (1.0004) | `proyecto.md` con solo las actas nuevas; bugs nuevos, actualizados e inventados; `TEMAS:` y antecedentes en la minuta |
| Pantalla (1.0005) | `meeting_name` (Zoom, Meet, Teams); el «¿grabo?» al abrirse la reunión; OCR real de una imagen; OCR de capturas → búsqueda con minuto, minuta y `capturas.json`; `names_in`; participantes al acta; captura de una sola ventana |
| Widget | geometría del notch; clics; arrastre; mute y pausa; niveles en vivo; aviso de canal mudo; tooltips; atajo global (con `toggle` falso); protocolo de cierre; plegado, _peek_, ocupado y fijado; los cuatro bordes; `edge` en `save_settings` |

## `node check_ui.js`

Evalúa el `<script>` real de `ui/index.html` con un DOM de mentira (objetos memorizados por
selector) y un `pywebview.api` falso.

| Área | Checks |
|------|--------|
| Resaltado | tokens del buscador y tu nombre en una pasada, a prueba de RegExp y de HTML |
| Transcripción | filas con minuto y `seek`; sesiones viejas sin tiempos; etiqueta renombrable; notas con hora intercaladas (`noteMarks`) |
| Markdown | subconjunto, escapado; listas numeradas con `value`; títulos del acta; **7 títulos de la Minuta**; checkboxes solo en ACCIONES y con el estado de `done` |
| Lista | skeleton en sesiones en curso; punto de «sin acta»; grupos por fecha |
| Confirmaciones | eliminar, borrar audio y sincronizar no llaman al backend sin confirmar; si eliminar falla, la sesión sigue |
| Poll | el último tramo llega al detalle; **escribiendo no se repinta** y no se pierden las notas sin guardar |
| Chat | el input se apaga en vuelo y una segunda pregunta se ignora; puntos en vuelo; si falla, la pregunta vuelve al input y no queda en el chat; copiar y borrar; `cites` (dentro y fuera de la duración, sin tiempos); `chips` con temas |
| Varios | renombrar título (normalización), `jsarg` con rutas de Windows, «+ Nueva nota», widget, Configuración (incluida la posición del widget: Cancelar y Guardar) |

## Lo que hay que probar a mano

Lo que depende de layout, de hardware o de servicios reales:

- **3.5**: pestaña Transcripción con audio → ⚙. El reproductor tiene que quedar velado.
- **Nivel en vivo y Probar audio**: hablar y poner algo a sonar.
- **Ctrl+Shift+R** desde otra app.
- **Notch** en los cuatro bordes: abrir al acercar el mouse, plegar al irse, arrastrar, clic
  derecho para fijar, tooltips y bloc del lado de adentro.
- **Instalador**: instalar, usar cada acceso del menú Inicio, actualizar con la app abierta,
  desinstalar y comprobar que `notas\` sigue.
- **Calidad del acta y de la minuta**: con 3 reuniones reales (una corta, una con eco, una larga),
  comparando contra las actas anteriores. Ningún test automático dice si el acta es buena.

## Lectura de pantalla: prueba de concepto (F4.0)

La corre la app sola (`uia_probe`, punto 5.0 de `docs/plan-2026-10-21.md`): con «Leer la pantalla»
y el modo diagnóstico activados, una vez por grabación, al minuto de detectar la reunión. Lista lo
que la ventana expone por UI Automation (lo mismo que lee un lector de pantalla) en muestras cada
0,5 s durante hasta 30 s; lo que cambia entre muestras es el candidato a «quién habla». Va al log
como líneas `uia: …`.

| App | Participantes (UIA) | Quién habla (UIA) | OCR de la ventana | Subtítulos en vivo |
|---|---|---|---|---|
| Zoom (05/10, panel cerrado) | **No**: 4 paneles sin nombres («Video content», «Meeting tools»…) | **No** | **Sí**: lee los nombres de los mosaicos («Eric Vazqu», «… 's screen») en ~2 s por imagen | Sin medir |
| Teams | Sin medir | Sin medir | Sin medir | Sin medir |
| Meet | Sin medir | Sin medir | Sin medir | Sin medir |

OCR de Windows (`Windows.Media.Ocr`) disponible en esta PC: es-MX, es-ES, en-US. Desde Python va
por Windows PowerShell 5.1 (`ocr_png`), ~2 s por imagen contando el arranque.

Por UIA, Zoom no dice quién habla. **Por imagen sí** (5.3, 21/10): el mosaico del que habla tiene un
borde verde `(0, 255, 145)`. En las 61 capturas reales se encontró en 28, y el OCR del mosaico
ampliado dio el nombre bien en todas, salvo una letra («Albertd»), que se corrige contra los nombres
ya vistos. Teams y Meet: falta una captura con alguien hablando para medir su color.

Preguntas en vivo (F4.5 → 5.5) ya no dependen de esto: van con Whisper sobre el audio que se graba.
A mano: grabar con un video de YouTube sonando, Ctrl+Alt+P, «¿de qué hablaron hace un minuto?».
