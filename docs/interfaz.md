# Interfaz: widget y ventana

## Widget (`class Widget`, Tkinter)

Un notch estilo [codenotch](https://github.com/vinzdg/codenotch) pegado al centro de un borde de
la pantalla, siempre encima. El borde se elige en Configuración → «Posición del widget» (`edge` en
`settings.json`): arriba, abajo (sobre la barra de tareas), izquierda o derecha. En los lados va en
columna, con reloj, barritas y estado apilados. Detalle y por qué de cada decisión en
[notch-2026-09-30.md](notch-2026-09-30.md).

- **Plegado:** una pestañita de 79 × 10 con un punto de estado (rojo grabando, ámbar aviso, nada
  parado).
- **Desplegado:** 400 × 54, plano del lado del borde, esquinas de 20 px del otro y orejas cóncavas
  donde toca el borde.
- **Se abre** al acercar el mouse, o solo durante 2,5 s cuando hay algo nuevo (`_peek`).
- **No se pliega** mientras `_busy()`: aviso, sin señal, mensaje, pausa o bloc abierto. Clic
  derecho lo deja fijo abierto. Transcribiendo sí se pliega (desde el 23/10): se asoma al
  empezar y al terminar.
- **El asa** lo arrastra a lo largo de su borde; pasado el final del monitor, sigue en el mismo
  borde del monitor de al lado (`_move` → `_place(at=…)`, `monitor_rects`). Al soltarlo se
  guarda dónde quedó (`pos` = `[x, y, borde]` en `settings.json`) y la próxima vez arranca ahí.
  Si se cambia de borde en Configuración, va al centro del borde nuevo del mismo monitor.
- **Pantalla completa** se mira por monitor (`screen_area(x, y)`): si la app de adelante ocupa
  todo ese monitor, el notch se apoya en el borde real y no en el de la barra de tareas.
- Tooltips y bloc de notas salen del lado de adentro de la pantalla.
- **Íconos** (`widget_icon`): dibujados con Pillow a 4× y reducidos con LANCZOS, en caché
  (`lru_cache`); los `PhotoImage` viven en `_icon_images`. Al pasar el mouse el ícono se anima
  en 4 pasos de 28 ms (`_set_hover`, `_hover_step`); no confundir con `_hover`, que pliega y
  despliega el notch.
- **En los costados** el estado va una palabra por línea (`_fit`) y lo que no entra en 48 px se
  abrevia con punto; con el `width=` de Tk, «transcribiendo» se partía a la mitad.
- **Bordes sin suavizar** a propósito: la ventana usa `-transparentcolor` y un borde suavizado
  deja un halo del color llave. Suavizarlo pide una ventana en capas (`UpdateLayeredWindow`).

La distribución es fija: los botones de sesión se dibujan siempre y se apagan cuando no se graba
(el notch no cambia de forma). Las coordenadas de cada control están en la clase (`MIC`, `REC`,
`LVL`…) medidas **a lo largo** del notch; `_at` / `_pt` las llevan al borde que toque, y
`selftest` comprueba que ningún halo se pise con otro ni se salga del cuerpo.

| Control | Qué hace |
|---------|----------|
| Reloj | Tiempo grabado (sin contar pausas) |
| Barritas ▮▮ (`LVL`) | Nivel del último bloque del micro y de la PC; verdes cuando hay voz. Solo grabando |
| Segunda línea | Estado, por prioridad: «¿seguir grabando?» → «en pausa» → mensaje efímero → **«sin audio de la PC» / «micrófono sin señal»** en ámbar (tras 60 s sin voz desde el arranque) → «transcribiendo N» |
| 🎤 📷 ⏸ ? | Cortar micro, captura de pantalla, pausar, **preguntar** sobre lo que se dijo (Ctrl+Alt+P). Sin grabar dicen «dale grabar primero» |
| ✎ ⚙ ⤡ | Bloc de notas, Configuración, abrir la ventana |
| ● / ■ | Grabar / detener. Global: **Ctrl+Shift+R** |
| ✕ | Cerrar (pregunta si graba o transcribe) |

**Tooltips** (`_tip_at`, `_set_tip`, `_show_tip`): aparecen a los 600 ms. Se calculan por
coordenadas del mouse y no con `<Enter>` en los items, porque grabando `_draw()` borra y recrea
todo cada 500 ms y el tooltip parpadearía. Los textos están en `TIPS`.

**Atajo global** (`_hotkey`): `RegisterHotKey` manda `WM_HOTKEY` a la cola del hilo que lo
registró, y el `mainloop` de Tk la descartaría. Por eso corre en un hilo propio con su bucle de
mensajes, que solo levanta `_hot`; `_loop` lo atiende en el hilo de Tk (hasta 500 ms de demora).
Si otra app ya tiene el atajo, no hay atajo y queda un warning en el log.

**Cerrar desde afuera**: `root.protocol("WM_DELETE_WINDOW")` lleva a `_quit`, así el
`WM_CLOSE` de `--quit` (menú Inicio, instalador) pregunta igual que el ✕. `_quit` destruye la
ventana con `after_idle`: hacerlo dentro del clic del ✕ corrompía la memoria de Tcl y el proceso
moría al cerrar.

## Ventana (`ui/index.html`, pywebview)

### Barra superior

⚙ Configuración · 🎙 volver a mostrar el widget · ☑ **Pendientes**. Los íconos de toda la
ventana son SVG en línea (`ico(name)`), sin emojis ni archivos externos.

### Aspecto

Los colores, el fondo «aurora» (`body::before`) y las superficies de vidrio vienen de DevFlow
(`frontend/src/index.css`), con los nombres de variable de antes (`--page`, `--canvas`,
`--parchment`, `--glass`…). El tema oscuro es el predeterminado; el claro es el
`[data-theme=light]`. Sin `backdrop-filter`: el vidrio es un degradé con borde, que no cuesta
GPU. `check_ui.js` comprueba que el CSS no tenga `backdrop-filter`, `@import` ni URLs externas y
que pese menos de 25 KB. Texto de los botones principales: oscuro sobre el azul del tema oscuro y
blanco sobre un azul más fuerte en el claro (contraste ≥ 4,5:1).

### Lista de sesiones

- **Jerarquía Empresa › Proyecto › sesiones**, con una línea guía a la izquierda. Las empresas
  arrancan **plegadas** y se recuerdan las abiertas (`localStorage['opened']`); los proyectos
  arrancan abiertos y se pliegan uno por uno (`localStorage['shut']`). Las cabeceras se operan
  con Tab y Enter o Espacio (`role="button"`, `aria-expanded`).
- **Bandeja** al final, siempre abierta: las sesiones sin proyecto, agrupadas por fecha (Hoy,
  Ayer, Esta semana, y por mes: `groupOf`).
- Al seleccionar una sesión (con ↑/↓ o desde un enlace) se despliegan su empresa y su proyecto.
- Al buscar: orden por relevancia, contador de resultados y ✕ para limpiar.
- Punto ámbar en las sesiones **sin acta** (falló el resumen): campo `nosum` de `Api._meta`.
- Menú ⋯: favorito, renombrar, eliminar.

### Pestañas

| # | Pestaña | Contenido |
|---|---------|-----------|
| 1 | Resumen | El acta con acciones tildables; ⧉ Copiar acta; ↻ Rehacer. Mientras resume, avisa que la transcripción ya se puede leer |
| 2 | Minuta | Vacía hasta que se pide: ▶ Generar minuta; después ⧉ Copiar y ↻ Rehacer |
| 3 | Transcripción | Reproductor fijo arriba, en una tarjeta de vidrio (la píldora nativa del `<audio>` queda transparente); filas por turno con su minuto; clic = salta el audio. Las notas con hora aparecen en su minuto. Clic en la etiqueta de un hablante = renombrarlo en la sesión |
| 4 | Media | Capturas de pantalla |
| 5 | Notas | «+ Nueva nota» agrega `— hh:mm —`; se guarda sola |
| 6 | Chat | Preguntas y respuestas en burbujas: respuesta directa y citas **Quien** [mm:ss]; clic en el minuto = Transcripción y audio desde ahí. Recuerda las 3 preguntas anteriores. Copiar, «Borrar conversación», sugerencias con los temas del acta cuando está vacío. El input se apaga mientras responde y, si falla, la pregunta vuelve a él |
| 7 | Info | Empresa / Proyecto y tags, rutas en disco, 📂 Abrir carpeta, escuchar o borrar el audio |

### Teclado

| Tecla | Acción |
|-------|--------|
| `Ctrl+F` | Ir al buscador |
| `Esc` | Cierra el modal abierto; en el buscador, lo vacía; si no, cierra el menú |
| `↑` / `↓` | Sesión anterior / siguiente |
| `Ctrl+1` … `Ctrl+7` | Pestaña por número |
| `Supr` | Eliminar la sesión (con confirmación) |
| `Espacio` | Reproducir / pausar el audio de la transcripción |

Las teclas sueltas no actúan si el foco está en un campo, un botón o el reproductor.

### Pendientes

Todas las acciones sin tildar de todas las sesiones, agrupadas por responsable, cada una con el
enlace a su sesión. Tildarla acá la marca en el acta de su sesión.

### Notas con hora (`noteMarks`)

Una entrada `— 10:32 —` (o `— 10:32:15 —`) de las notas se convierte en segundo de la sesión
restando la hora de inicio, que es el id. Si cae dentro de la reunión, se intercala en la
transcripción como una fila «Nota», clickeable. No se guarda nada nuevo. Una pausa en la
grabación corre las notas posteriores lo que duró la pausa.

### Renombrar un hablante (`renameWho`, `Api.rename_speaker`)

Cambia la etiqueta en `turns` y en los inicios de párrafo de `transcript`, nunca dentro de lo que
se dijo. El próximo resumen ya usa el nombre; el acta existente no cambia hasta rehacerla.

### Detalles que evitan bugs

- **El poll no repinta mientras escribes** (`typing`, `freshCur`): con el foco en las notas, el
  chat o el título, trae los datos nuevos a `cur` pero no reemplaza el DOM. Las notas que todavía
  no se guardaron (hay 600 ms de espera) se conservan.
- **El poll no se solapa** consigo mismo (`polling`).
- **Nada irreversible sin confirmación**: el modal propio (`askConfirm`) y no `confirm()`.
  `askPrompt` es el mismo modal con un campo de texto.
- **Si eliminar falla**, la sesión sigue seleccionada y aparece el aviso.
- **Toast** abajo a la derecha para confirmaciones y errores (`toast`).

### Configuración

Una **página** con secciones en una columna a la izquierda (desde el 17/12; antes era un modal):

- **Grabación**: guardar audio, identificar hablantes, avisar si hay una reunión sin grabar,
  leer la pantalla de la reunión, tu nombre y **Probar micro y audio de la PC**
  (`Api.test_audio`: 5 s de cada canal, sin guardar nada; muestra el nivel y si hubo voz).
- **Apariencia**: tema y **posición del widget** (arriba, abajo, izquierda, derecha).
- **Inteligencia artificial**: key de Groq, key de Gemini (con una línea de privacidad visible y
  el detalle plegado en «¿Por qué opcional?»), y modelo para los resúmenes.
- **Sistema**: iniciar con Windows, carpeta `notas/` y modo diagnóstico.

Al abrirla el foco va a «Tu nombre» y la lista de atrás queda `inert` (Tab no se escapa); al
cerrarla, el foco vuelve a donde estaba. Se abre sola en el primer arranque, cuando falta la key
de Groq. El ⚙ del widget y `--settings` la abren en ≤ 2,5 s aunque la ventana ya esté abierta
(el pedido va por el archivo `.action`, que el poll mira en cada vuelta).

### Accesibilidad

Foco visible en botones, interruptores, checkboxes, campos de texto y cabeceras de la lista;
cada campo de Configuración con su `<label for>`; los diálogos ponen el foco en su botón y lo
devuelven al cerrar; `aria-label` en los botones de glifo;
interruptores con `role="switch"` operables con Espacio o Enter; pestañas con `role="tab"`;
contraste del gris secundario de 4.6:1.
