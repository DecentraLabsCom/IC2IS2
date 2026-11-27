# IC2IS2 · fixture StateSpace

Este proyecto registra y analiza un experimento de control sintético sobre
FMU-Executor. El PI externo sigue una consigna de 0,6 con `Kp=1`, `Ki=0,2`,
paso de simulación de 0,1 s y horizonte de 10 s. La planta SISO, el PI y las
llamadas FMI se comparten con el ejemplo `digital-shadow-pi` de FMU-Executor.

## Ejecutar

Requiere Python 3.12 o posterior, Git, Docker con contenedores Linux y el
checkout de FMU-Executor que contiene el ejemplo junto a este repositorio.
Desde `IC2IS2/` se instalan una vez las dependencias del analizador.

```powershell
python -m pip install -e .
python -m ic2is2 compare
```

`compare` construye la imagen del ejemplo y ejecuta dos corridas con el mismo
identificador de imagen. Deja un informe nominal, uno con retardo y una
comparación. El retardo por defecto es de tres muestras. Para otra condición
se puede indicar `--delay-steps`. `python -m ic2is2 run` ejecuta solo el nominal.
La captura se hace en un contenedor aislado y el análisis se hace en el host.

```powershell
python -m ic2is2 verify <runId>
python -m ic2is2 report <runId>
```

`verify` comprueba el esquema, el horizonte, la continuidad de las muestras y
los SHA-256. `report` reconstruye el informe con esos mismos datos. Ambas
operaciones funcionan con Docker apagado. Cuando el checkout o los datos están
en otra ubicación se puede indicar `--executor-root` o `--data-root` antes
del subcomando.

## Evidencia

| Ruta bajo `data/` | Contenido |
| --- | --- |
| `raw/<runId>/manifest.json` | Esquema 0.1.0, procedencia, configuración, versión, imagen, revisión del Executor y SHA-256 de la FMU |
| `raw/<runId>/control.csv` | Referencia, mando pedido y aplicado, salida real y muestra que recibió el PI |
| `raw/<runId>/network.csv` | RTT por ping/pong WebSocket de loopback cada diez avances |
| `raw/<runId>/checksums.txt` | SHA-256 de los tres archivos brutos |
| `processed/<runId>/` | Métricas JSON, serie de residuos y sus hashes |
| `reports/<runId>/report.html` | Informe con las curvas de la ejecución |
| `reports/comparison-*/report.html` | Comparación de las curvas, métricas y edad de la señal |

El mando aplicado corresponde al `u[0]` aceptado por el Executor cuando
`inputEventsApplied=1`. El mando se indexa por `command_model_time` y
`y[0]` por el `model_time` al final del avance. Las señales son adimensionales.
La recepción tiene UTC y reloj monotónico. El timestamp UTC de origen se deja
vacío porque la muestra FMI aporta tiempo de modelo.

El perfil con retardo entrega al PI la última muestra elegible según el
reloj de la FMU. El PI usa `y(0)` durante el arranque hasta disponer de una
muestra elegible. La edad resultante se mide al calcular cada mando. El RTT
de transporte se mide por separado. El tiempo total de un `sim.advance`
incluye el viaje y el cálculo. Retardo unidireccional y pérdida de paquetes
figuran como datos sin medición.

El residuo se obtiene con la solución discreta del modelo nominal bajo
retención del mando aplicado, alineada con cada salida de la planta.
Los perfiles cambian la información que recibe el PI. Como el predictor
usa la dinámica nominal y el mando confirmado, se espera un residuo cercano
al error numérico en ambos perfiles.

Cada corrida es `SYNTHETIC_FIXTURE`. El manifiesto deja vacíos los campos de
reserva y ancla de sesión. El [estado del piloto](docs/pilot-lab-selection.md)
recoge la comprobación por Gateway y qué falta para una ejecución reservada.
