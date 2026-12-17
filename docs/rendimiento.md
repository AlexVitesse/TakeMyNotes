# Rendimiento: cuánto pesa TakeMyNotes y si hace falta Rust

Medido el 17/12/2026 con `tools/medir.py` (y `py-spy` en el `.venv` de desarrollo), en la PC del
usuario (12 núcleos). No hay una PC modesta para comparar: los umbrales del plan van con margen.

    .venv\Scripts\python tools\medir.py            # con la app abierta en el estado a medir
    .venv\Scripts\python tools\medir.py --check    # sale con 1 si algo pasa su umbral

## Números

**Widget.** 84 MB. Con una ventana de reunión en pantalla, abre el micro y el loopback para medir
el nivel (el «¿grabo?»):

- Antes: 1,2 % de la PC (15 % de un núcleo).
- Con el arreglo de `afa5e9f`: 0,3 %.

**Ventana.** 540 MB y 0,2-1,3 % de CPU, en 8 procesos. Casi todo es WebView2 (Edge): el proceso de
Python ronda los 130 MB.

**Arranque.** `import takemynotes` tarda 0,3 s.

**`.exe`.** 31 MB, pero es de julio y hay que reconstruirlo (bloque E).

**Del log**, unas 50 transcripciones del 23/10 al 17/12:

| Paso | Mediana | Máximo |
|---|---|---|
| AEC | 1,4 s por minuto de audio | 17 s/min (1024 s en una reunión de 60 min) |
| Whisper | 10 s por pedazo | |
| Acta con Gemini 3.7-flash | 3 s si contesta | 248 s y 503/429 si no: era el grueso de los 771 s de algunas transcripciones |
| Transcribir entera | 227 s | 1519 s |

## Lo que se arregló

1. **El acta.** El mayor tiempo perdido no era cálculo, era esperar a Gemini Flash saturado. Con
   Flash-Lite y la cadena de relevos (`cb44bb7`, `aeb7b5b`) un acta tarda de 3 a 7 s.
2. **La captura de audio.**
   - `soundcard` dormía ~0,75 ms entre lecturas y en cada vuelta pedía el período del dispositivo
     por COM: el 95 % de las muestras de `py-spy` en el widget.
   - Con 20 ms de espera mínima baja de 14-20 % de un núcleo a 2-6 %, sin pérdidas (`afa5e9f`).
   - Vale grabando y en el «¿grabo?».

## Lo que queda

- **AEC** (1,4 s/min; el umbral era 1). Los picos de 15-17 s/min son cuando corre a la vez que una
  grabación nueva (N3 del plan del 10/11). Se decide en P3: si el AEC no ayuda, se va entero. Si se
  queda, P6 (transcribir por tramos) lo reparte durante la reunión y deja de notarse al detener.
- **Ventana, 540 MB.** Es el costo de WebView2, no del código. Tauri usa el mismo WebView2, así que
  cambiar de stack no lo baja. Lo que sí ayuda es cerrarla cuando no se usa: es un proceso aparte
  y el widget no la necesita.

## ¿Rust?

**No, por ahora.**

- Lo que pesaba era esperar a la red, que no cambia con el lenguaje, y una espera mal calibrada en
  una librería, que se arregló con una línea.
- Ninguna función propia pasa del 20 % de CPU.
- El AEC ya es C++ (`pywebrtc-audio`), Whisper y el acta van por red, el OCR es de Windows, y la
  ventana es WebView2.

Se revisa si en una grabación larga `py-spy` muestra una función nuestra (`speaking_rect`,
`wav_chunks`, `drop_echo`) por encima del 20 % y numpy no la baja. En ese caso, un módulo `pyo3`
chico, no reescribir la app.
