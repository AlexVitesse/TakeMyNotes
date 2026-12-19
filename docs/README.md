# Documentación de TakeMyNotes

El [README](../README.md) explica qué hace la app y cómo usarla. Estos documentos explican **cómo
está hecha por dentro** y **por qué**, para quien vaya a tocar el código.

| Documento | De qué trata |
|-----------|--------------|
| [revision-2026-09-30.md](revision-2026-09-30.md) | Qué se hizo a partir de la revisión del 30/09: cada ítem del plan, dónde quedó en el código, cómo se prueba y qué quedó pendiente |
| [notch-2026-09-30.md](notch-2026-09-30.md) | El widget como notch y en cualquier borde, el arreglo del cierre con la ✕, cómo se prueba, pendientes y la retro sobre la organización de las sesiones |
| [concurrencia.md](concurrencia.md) | Dos procesos sobre los mismos JSON: mutex, `_patch`, `claim`, borrado y reintentos de disco |
| [pipeline.md](pipeline.md) | De la grabación al acta: audio por trozos, Whisper, eco, resumen por tramos, título, Minuta y acciones |
| [interfaz.md](interfaz.md) | Widget y ventana: controles, pestañas, atajos de teclado, vista Pendientes |
| [instalador.md](instalador.md) | `build.bat`, el instalador de Inno Setup, el menú Inicio y los argumentos del `.exe` |
| [pruebas.md](pruebas.md) | Qué cubre `--selftest` y qué cubre `check_ui.js`, y lo que hay que probar a mano |
| [rendimiento.md](rendimiento.md) | Cuánto pesa la app (`tools/medir.py`), qué se arregló (captura de audio, acta) y por qué no hace falta Rust por ahora |
| [sesion-2026-12-19.md](sesion-2026-12-19.md) | Registro de la sesión del 18–19/12: 4 GB de audios viejos borrados y el Chat de la sesión como preguntas y respuestas con citas [mm:ss] |
| [plan-2026-12-19-chat.md](plan-2026-12-19-chat.md) | El Chat de la sesión: prompt con formato, minutos clicables, historial de 3 preguntas, burbujas y sugerencias. Hecho |
| [sesion-2026-12-17.md](sesion-2026-12-17.md) | Registro de la sesión del 17–18/12: acta con Gemini Flash-Lite, captura de audio a un cuarto de CPU, fuera el AEC, la ventana con el aspecto de DevFlow, quién habla en Zoom y Meet, instalador 1.0007, dos revisiones de Codex, el notch en varios monitores y la reunión real del 18/12 (Zoom cambió el color del borde) |
| [plan-2026-12-17.md](plan-2026-12-17.md) | Todo gratis con Gemini y Groq, la ventana con el aspecto de DevFlow, medir antes de Rust y estandarizar para Windows. Hecho: el acta con Gemini Flash-Lite en cadena y 26 actas rehechas |
| [plan-2026-11-10.md](plan-2026-11-10.md) | Todo lo pendiente al 10/11 y lo que dejaron 20 reuniones sin documentar: el acta casi siempre cae en gpt-oss, el AEC no baja el eco del 10 %, Meet por UIA, 3,9 GB de canales. Hecho: acta provisoria rehecha sola (P2) y el 413. Investigado: Cloudflare como relevo gratis de gpt-oss (P10, sin hacer) |
| [plan-2026-10-23-tramos.md](plan-2026-10-23-tramos.md) | Transcribir de 5 en 5 min durante la reunión, para que al detener falte solo el último tramo (plan, sin hacer) |
| [plan-2026-10-23.md](plan-2026-10-23.md) | La reunión del 23/10: la lectura de pantalla no corría (arreglado), quién habla con pantalla compartida, otra ventana encima, el micro cortado, el AEC sin medir y la reunión real de las 17:30 (vista de orador, UIA sin chat, acta con 413) |
| [plan-2026-10-22.md](plan-2026-10-22.md) | El eco con auriculares: qué se midió, por qué Windows no lo cancela, canales guardados en diagnóstico, AEC3 antes de Whisper y `tools/eco.py` (hecho, falta medirlo en una reunión) |
| [plan-2026-10-21.md](plan-2026-10-21.md) | Fase 5: quién habla, preguntas en vivo, capturas en WebP, y el registro de la sesión del 21/10 |
| [plan-2026-10-02.md](plan-2026-10-02.md) | Fases 1 a 4 (grabación, proyectos, documentos, lectura de pantalla) |
| [reunion-2026-10-22.md](reunion-2026-10-22.md) | La primera reunión real de Zoom con la fase 5: audio roto al cerrar el widget (corregido), quién habla perdido con pantalla compartida, eco con auriculares |
| [auditoria-2026-10-21.md](auditoria-2026-10-21.md) | Auditoría de la fase 5: memoria en la pregunta en vivo (corregido) y qué le cuesta «quién habla» a una PC modesta, con tres mejoras |
| [auditoria-2026-10-08.md](auditoria-2026-10-08.md) | Auditoría de las fases 1 a 4 y sus tres hallazgos (ya corregidos en `7c2d193`) |
| [plan-2026-09-30.md](plan-2026-09-30.md) | El plan original de la revisión, tal como se escribió (registro histórico) |
| [plan-notch.md](plan-notch.md) | El plan original del notch (registro histórico) |

Regla del proyecto, que vale para cualquier cambio: **cada arreglo deja un `assert`** en
`selftest()` o en `check_ui.js`. Sin check no está terminado.
