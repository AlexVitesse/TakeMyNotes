# Auditoría del plan y las ramas — 08/10/2026

Resultado: hay avances coherentes con el plan, pero no se recomienda dar por cerrada la implementación. Se reprodujeron tres defectos y siguen pendientes comprobaciones manuales.

## Alcance y evidencia

- Plan de referencia: `docs/plan-2026-10-02.md`, contrastado con documentación, historial y código.
- Rama examinada: `diagnostico-logs`, commit `25ce51b`. Incluye las fases 1 a 4 y los ajustes posteriores de diagnóstico. La revisión de código se concentró en grabación, publicación/importación, documentos de proyecto y cambios posteriores a la fase 4; no es una certificación exhaustiva de cada ruta del programa.
- `python takemynotes.py --selftest`: terminó con `selftest ok`.
- `node check_ui.js`: terminó con `check ui ok`.
- El selftest registró `ModuleNotFoundError: No module named 'pystray'` y que el atajo global ya estaba ocupado. El resultado verde no verifica el icono real de bandeja ni la disponibilidad real del atajo. `pystray` sí figura en `requirements.txt`; falta en el intérprete usado para esta auditoría.
- Reproducciones adicionales ejecutadas con sesiones sintéticas en una carpeta temporal, sin solicitudes a servicios de IA ni modificación de las notas reales.

## Hallazgos reproducidos

### 1. [P1] Las actas truncadas se consideran completamente procesadas

Ubicación: `takemynotes.py`, `_lote` (líneas 1723–1739), utilizado por `Api.project_summary` y `Api.project_bugs`.

Si la primera acta pendiente supera el presupuesto `cabe`, `_lote` envía `bloque[:cabe]` y devuelve el identificador de la sesión como procesado. Los métodos de proyecto guardan ese identificador en `.estado.json`; las siguientes ejecuciones omiten el resto del acta. Cuando el documento previo consume el presupuesto, este puede ser cero o negativo y el recorte tampoco representa una tanda válida.

Reproducción: acta de más de 100 caracteres, presupuesto 30. La salida contiene solo el encabezado `### S003 … Sin título`, devuelve el identificador de la sesión y no contiene el final del acta.

Corrección necesaria: registrar avance por fragmento o procesar íntegramente cada acta antes de marcarla terminada; tratar explícitamente el presupuesto agotado. Añadir un assert que compruebe que el final de una acta larga llega al documento en una ejecución posterior.

### 2. [P2] Mover una sesión deja referencias e imágenes incorrectas en la minuta

Ubicación: `takemynotes.py`, `publish` (desde línea 2126) y `minuta_md` (línea 2202).

Al mover entre proyectos se asigna un código nuevo, pero `s['minuta']` conserva el anterior. `minuta_md` busca referencias con el código nuevo y deja de insertar las imágenes. También permanecen incorrectas la identificación de la sesión y las referencias a eventos.

Reproducción: publicar una sesión como `A/P/S001` con captura `E001` y minuta `Evidencia S001/E001`; publicar previamente otra sesión en `B/P`; mover la primera a `B/P`. La fuente pasa a `S002`, pero la minuta sigue diciendo `Sesión: S001` y `S001/E001`, sin imagen insertada.

Corrección necesaria: actualizar las referencias de esa sesión al cambiar su código, antes de regenerar el markdown. Añadir un assert con dos proyectos y un código de destino distinto.

### 3. [P2] Renombrar un hablante publica texto y segmentos contradictorios

Ubicación: `takemynotes.py`, preservación de `transcription` en `publish` (líneas 2172–2180), y `Api.rename_speaker` (línea 3973).

`rename_speaker` cambia el texto interno y los segmentos. Al republicar, se conserva el texto anterior de la fuente y solo se actualiza `speaker` en sus segmentos. Al importar esa fuente en otra instalación, el texto que recibe el modelo y los turnos visibles pueden identificar al mismo hablante de dos maneras.

Reproducción: publicar `Los demás: hola`; renombrar a `Cliente`. La fuente queda con `transcription.text == 'Los demás: hola'` y `segments[0].speaker == 'Cliente'`.

Corrección necesaria: mantener coherentes las etiquetas en el texto y los segmentos sin alterar las palabras transcritas. Añadir un assert sobre el texto publicado y sobre su importación, además del check existente del segmento.

## Cumplimiento y cierre del plan

| Área | Estado observado |
|---|---|
| Fase 1 — grabación y widget | Código incluido y comprobaciones automáticas en verde. El plan documenta pruebas reales de cambio de dispositivo. Portable congelado y accesos siguen sin validación registrada. |
| Fase 2 — proyectos y publicación | Código incluido. El plan documenta migración y publicación reales. Hallazgos 2 y 3 afectan esta fase. Persisten checks manuales de clasificación, capturas y Obsidian. |
| Fase 3 — documentos del proyecto | Código incluido y pruebas con chat falso. Hallazgo 1 afecta resumen y bugs. Falta la validación real con varias actas documentada en el plan. |
| Fase 4 — lectura de pantalla | F4.0, F4.1, F4.2 y F4.4 incluidos. F4.3 y F4.5 están explícitamente aplazados; no se consideran defectos ocultos, pero la fase no cubre el alcance original completo. Teams, Meet y subtítulos siguen sin medición registrada. |
| Diagnóstico y ajustes del 08/10 | Incluidos en la rama actual y cubiertos parcialmente por los checks generales. No se ejecutaron reuniones reales ni pruebas del instalador durante esta auditoría. |

El historial local muestra fases encadenadas: fase 2 incorpora fase 1, fase 3 parte de fase 2, fase 4 de fase 3 y diagnóstico de fase 4. Las dependencias están presentes en la rama actual. Sin embargo, `main` sigue en `a0f6ede`: no se siguió el cierre previsto de integrar cada fase a main antes de comenzar la siguiente. Esto deja integración y validación pendientes; por sí solo no demuestra pérdida de cambios.

Las referencias remotas locales muestran `origin/main` en `a3387a4` y no muestran las ramas de fase. No se hizo fetch ni se consultaron PR remotos: esa evidencia no permite asegurar el estado actual de GitHub. El propio plan declara pendiente el push y los PR.

## Pendientes antes de aprobar el conjunto

1. Corregir los tres hallazgos y agregar asserts de regresión conforme a la regla de `docs/README.md`.
2. Repetir los dos checks automáticos después de las correcciones.
3. Validar bandeja y atajo con dependencias instaladas y sin conflicto; ejecutar build e instalación limpia, actualización y accesos del portable.
4. Completar los checks manuales de las fases 2 y 3 y la medición de pantalla pendiente, o aprobar formalmente un alcance reducido para la fase 4.
5. Actualizar el estado del plan y preparar la integración de las ramas con evidencia de validación.

Esta auditoría agrega únicamente el informe; no corrige código ni mezcla ramas.
