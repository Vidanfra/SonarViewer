# Variables del datagrama SonarViewer

Dec 1, 2026 · @Vicente · actualizado el 16/12/2026 (detección propia y modo dinámico)

Cada fila del datagrama CSV es un ping del sonar Ping1D, unido a la navegación de ControlUSV interpolada al instante de ese ping. Las columnas de navegación se omiten si se desactiva «Log navigation», y `profile_data` si se desactiva «Water column».

## Tiempo y sincronización

Estas columnas permiten comprobar que cada ping se ha asociado a la posición correcta del barco. A 1,5 m/s, un error de 50 ms equivale a 7,5 cm de error de posición.

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `utc_ping` | ISO UTC | Instante en que el perfil del ping empezó a llegar al PC, con el reloj del PC (fin de la recepción menos el tiempo de transmisión serie del mensaje, ~20 ms a 115200 baudios). Desde el 16/12/2026; antes era el fin de la recepción. | Referencia temporal de la fila; ordena los sondeos. |
| `utc_nav` | ISO UTC | Instante del ping traducido al reloj del barco (utc\_ping + desfase de reloj PC–barco). Es el instante al que se interpola la navegación. | Permite auditar la sincronización; la diferencia con utc\_ping es el desfase de reloj. |
| `utc_state` | ISO UTC | Época de la solución de navegación (EKF) más cercana al ping. | Indica la edad de la solución usada; las fijas se ordenan por este tiempo. |
| `match_gap_s` | s | Separación entre las dos soluciones de navegación entre las que se interpoló el ping (o tiempo de extrapolación si no había una posterior). | Valores altos indican navegación entrecortada; por encima del límite configurado el ping se rechaza (`nav_gap`). A 10 Hz lo normal es ≈ 0,1 s. |

## Medida del sonar

Es la medida principal del levantamiento y los parámetros con los que el Ping1D la obtuvo. La profundidad se calcula con la distancia que indica `depth_source`: `depth_m = distance_mm / 1000 + waterline_sonar_z` en modo Default y `depth_m = bottom_mm / 1000 + waterline_sonar_z` en modo dinámico (ver «Detección propia y control de adquisición»).

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `ping_number` | — | Contador de pings del propio sonar. | Detecta pings perdidos (saltos en la numeración). Desde el 16/12/2026 la adquisición es en modo continuo y no debería haber saltos; hasta entonces se perdía ~1 de cada 2 pings y había un hueco cada ~5 s. |
| `distance_mm` | mm | Distancia oblicua que da el firmware del sonar desde el transductor hasta el fondo. En modo auto está filtrada (~1,5 s de retraso) y cae 0,5–0,9 m por detrás del inicio del eco. | Medida del sensor; base de la profundidad en modo sensor. |
| `depth_m` | m | Profundidad desde la superficie del agua: distancia de la fuente `depth_source` + offset línea de flotación–sonar. Vacía si no hay fondo detectado. | Valor que se usa en el mapa, el grid y la exportación XYZ. |
| `confidence_pct` | % | Confianza del firmware del sonar en que el eco detectado es el fondo (0–100). | Filtro de calidad en modo Default: por debajo del mínimo configurado el sondeo se rechaza. |
| `transmit_duration_us` | µs | Duración del pulso emitido. | Más largo = más alcance pero peor resolución vertical. |
| `scan_start_mm` | mm | Inicio de la ventana de búsqueda del fondo. | Junto con scan\_length define dónde puede detectarse el fondo y la escala de `profile_data`. |
| `scan_length_mm` | mm | Longitud de esa ventana. | Si el fondo queda fuera, la medida no es válida. |
| `gain_setting` | 0–6 | Ganancia del receptor (0,6× a 144×). | Explica cambios de intensidad en la columna de agua y en la confianza. |
| `sound_speed_mms` | mm/s | Velocidad del sonido usada para convertir tiempo de ida y vuelta en distancia. | Un error del 1 % en este valor produce un error del 1 % en la profundidad. |
| `ping_interval_ms` | ms | Intervalo pedido al sonar entre pings (en modo dinámico, el que fija el control). El firmware lo alarga si el rango no le permite más. | Determina la densidad de sondeos a lo largo de la línea. |

## Detección propia y control de adquisición

Desde el 16/12/2026 SonarViewer detecta el fondo por su cuenta en cada ping, en los dos modos, a partir de `profile_data`. La detección se hace ping a ping, sin filtrar entre pings, así que no tiene el retraso del firmware. El fondo es la **primera llegada significativa** dentro de la zona de búsqueda y su distancia es el **inicio del eco** (*onset*): la recta que pasa por los cruces del 20 % y el 80 % del flanco de subida, prolongada hasta el nivel de ruido. No depende de la ganancia ni de si el eco satura.

Un seguidor (filtro de Kalman de distancia y velocidad de cambio) predice dónde estará el fondo en el ping siguiente. La predicción solo se usa para limitar la zona de búsqueda y colocar la ventana; nunca sustituye a la medida.

En **modo Default** el sonar trabaja con sus propios ajustes y `depth_m` sale de `distance_mm`. En **modo dinámico** SonarViewer controla la ventana de escaneo (estrecha, alrededor del fondo), la ganancia (para que el eco no sature) y el ping rate, y `depth_m` sale de `bottom_mm`.

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `ctrl_mode` | texto | Modo de control del ping: `default` o `dynamic` (`sensor` en datagramas del 16–18/12/2026 equivale a `default`). | Indica quién fijaba ventana, ganancia e intervalo. |
| `depth_source` | texto | Distancia usada para `depth_m`: `sensor` (`distance_mm`) u `own` (`bottom_mm`). | Permite reprocesar con la otra fuente. |
| `bottom_mm` | mm | Distancia transductor–fondo de nuestra detección (inicio del eco). Vacía si no se detectó fondo. | Medida sin retraso; se registra también en modo Default para comparar. |
| `bottom_conf_pct` | % | Confianza de nuestra detección (0–100): relación señal/ruido, ambigüedad de la primera llegada y coherencia con la predicción del seguidor. Limitada a 40 mientras el seguidor no está enganchado. | Filtro de calidad en modo dinámico. |
| `bottom_accepted` | 0/1 | 1 si el seguidor aceptó la detección (dentro de la zona esperada). | Una detección no aceptada no es válida en modo dinámico. |
| `bottom_peak` | 0–255 | Valor máximo del eco de fondo elegido. | Lo usa el control de ganancia (objetivo 100–220 por defecto). |
| `bottom_sat_n` | muestras | Número de muestras saturadas (≥ 250) en el eco de fondo. | 0 indica que el eco conserva su forma; en modo auto suele haber decenas. |
| `track_state` | texto | Estado del seguidor: `LOCK` (fondo enganchado) o `SEARCH` (buscando). | En modo dinámico, `SEARCH` significa que la ventana se está abriendo para recuperar el fondo. |

## Navegación del CRP

Solución de navegación de ControlUSV (EKF) en el punto de referencia del barco (CRP), interpolada al instante del ping. Las magnitudes continuas se interpolan linealmente; los ángulos, por el arco más corto.

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `crp_lat`, `crp_lon` | grados | Latitud y longitud del CRP. | Origen para calcular la posición del sonar. |
| `heading_deg` | grados | Rumbo de la proa (hacia dónde apunta el barco). | Orienta el brazo de palanca: sin él la posición del sonar se desplaza. |
| `course_deg` | grados | Rumbo sobre el fondo (hacia dónde se mueve). | Su diferencia con heading indica deriva por corriente o viento. |
| `speed` | m/s | Velocidad sobre el fondo. | Relaciona errores de tiempo con errores de posición. |
| `altitude_crp` | m | Altura del CRP sobre el nivel medio del mar (MSL). | Referencia vertical ortométrica. |
| `ellipsoidal_height_crp` | m | Altura del CRP sobre el elipsoide (ETRS89/GRS80, marco de las correcciones RTK). | Referencia vertical para alturas elipsoidales del fondo. |
| `roll_deg`, `pitch_deg` | grados | Balance y cabeceo del barco. | Corrigen la posición del sonar y su altura; inclinaciones grandes desvían el haz. |
| `nav_source` | texto | Origen de la solución (`state_source`, p. ej. `sensor`). | Distingue datos reales de simulados. |

## Calidad de la navegación

Indican cuánto fiarse de la posición de cada sondeo. Se toman de la solución más cercana en el tiempo, sin interpolar.

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `heading_status` | texto | Estado del rumbo publicado por ControlUSV. | Un rumbo no válido invalida la corrección del brazo de palanca. |
| `fix_type` | código | Calidad GGA del GNSS: 0 sin fix, 1 GPS, 2 DGPS, 4 RTK fijo, 5 RTK flotante. | Para batimetría de precisión se esperan sondeos con 4 (RTK fijo). |
| `ins_active` | 0/1 | 1 cuando la solución inercial (MEKF) está activa. | Señala tramos navegados con INS, por ejemplo durante una pérdida de GNSS. |
| `position_source` | texto | Clase de calidad GNSS, o INS durante una pérdida de señal. | Permite filtrar o marcar los tramos sin GNSS. |
| `h_accuracy_m` | m | Precisión horizontal estimada (1σ). | Incertidumbre horizontal de cada sondeo. |
| `v_accuracy_m` | m | Precisión vertical estimada (1σ). | Incertidumbre de las alturas y, por tanto, de la altura elipsoidal del fondo. |

## Posición y alturas del sonar

Posición real del transductor, calculada desde el CRP con el brazo de palanca, el rumbo, el balance y el cabeceo. Los offsets guardados en cada fila permiten reprocesar el datagrama sin la configuración original. La altura elipsoidal del fondo se obtiene como `sonar_ellipsoidal_height − distancia / 1000`, con la distancia de la fuente `depth_source` (`distance_mm` o `bottom_mm`).

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `sonar_lat`, `sonar_lon` | grados | Posición horizontal del transductor. | Posición que se usa en el mapa, el grid y la exportación. |
| `sonar_altitude` | m | Altura del transductor sobre MSL: altitude\_crp menos la componente vertical del brazo de palanca. | Referencia ortométrica. En datagramas anteriores al 27/11/2026 esta columna ya era MSL, aunque el código la llamara elipsoidal. |
| `sonar_ellipsoidal_height` | m | Altura del transductor sobre el elipsoide. | Base para la altura elipsoidal del fondo. |
| `waterline_sonar_z` | m | Distancia vertical fija de la línea de flotación al transductor (positiva hacia abajo). | Se suma a la distancia medida para obtener la profundidad. |
| `lever_x_m` | m | Offset CRP → sonar hacia proa. | Corrige la posición horizontal del sonar. |
| `lever_y_m` | m | Offset CRP → sonar hacia estribor. | Corrige la posición horizontal del sonar. |
| `lever_z_m` | m | Offset CRP → sonar hacia abajo. | Corrige las alturas del sonar; no interviene en la profundidad. |

## Validez del sondeo

Solo los sondeos con `valid = 1` entran en el grid, el mapa y la exportación; los demás se guardan para poder revisarlos.

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `valid` | 0/1 | 1 si el ping tiene navegación asociada, hay fondo y su confianza (la de la fuente `depth_source`) supera el mínimo. | Filtro principal al procesar. |
| `reject_reason` | texto | Motivo del rechazo: `low_confidence` (confianza baja), `no_bottom` (no se detectó fondo, solo en modo dinámico), `nav_gap` (hueco de navegación demasiado largo) o `no_nav` (sin navegación). Vacío si es válido. | Distingue problemas del sonar de problemas de navegación. |

## GNSS bruto del receptor

Valores tal como los da el receptor GNSS, en la antena y no en el CRP. Se toman de la solución más cercana al ping, sin interpolar. Sirven para auditar la solución fusionada y para reprocesar con otro modelo.

| Variable | Unidad | Significado | Importancia |
| --- | --- | --- | --- |
| `gnss_utc_epoch` | ISO UTC | Época de la medida según el reloj del receptor. | Tiempo GNSS de la medida; referencia para reprocesar. |
| `gnss_timestamp` | ISO UTC | Instante en que el ordenador del barco recibió la medida. | Su diferencia con gnss\_utc\_epoch es la latencia del receptor. |
| `gnss_lat`, `gnss_lon` | grados | Posición de la antena. | Comparación con la solución fusionada del CRP. |
| `gnss_alt` | m | Altura de la antena sobre MSL. | Referencia ortométrica bruta. |
| `gnss_ellipsoidal_height` | m | Altura elipsoidal de la antena (gnss\_alt + gnss\_geoid\_sep). | Referencia elipsoidal bruta. |
| `gnss_geoid_sep` | m | Ondulación del geoide N del modelo del receptor. | Convierte entre MSL y elipsoide. |
| `gnss_heading` | grados | Rumbo de la doble antena (THS). | Fuente del rumbo del barco. |
| `gnss_heading_status` | texto | Estado de ese rumbo. | Valida el rumbo bruto. |
| `gnss_sog_knots` | nudos | Velocidad sobre el fondo. | Contraste con `speed`. |
| `gnss_cog` | grados | Rumbo sobre el fondo. | Contraste con `course_deg`. |
| `gnss_fix_type` | código | Calidad GGA del receptor (mismos códigos que fix\_type). | Calidad de la medida bruta. |
| `gnss_h_accuracy` | m | Precisión horizontal del receptor (1σ). | Incertidumbre horizontal bruta. |
| `gnss_v_accuracy` | m | Precisión vertical del receptor (1σ). | Incertidumbre vertical bruta. |

## Columna de agua

`profile_data` guarda el perfil completo del eco de cada ping: una lista de intensidades de 0 a 255 separadas por espacios, del extremo cercano al lejano de la ventana de escaneo. Cada muestra corresponde a una distancia entre `scan_start_mm` y `scan_start_mm + scan_length_mm`.

Es la columna que más ocupa, pero es la única que permite redibujar el ecograma, detectar de nuevo el fondo o identificar vegetación, peces o capas en suspensión después del levantamiento.

Para recalcular la detección propia sobre un datagrama ya grabado (también los anteriores al 16/12/2026): `python tools/redetect_datagram.py datagrama.csv --use-own`. Genera `datagrama_own.csv` con las columnas de detección rellenas y `depth_m` calculada con `bottom_mm`.
