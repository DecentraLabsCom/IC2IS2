# Candidato a piloto

**Estado `PILOT_PENDING`.** El candidato para la primera validación reservada
es una planta simulada `StateSpace.fmu` con PI externo. Mantiene el mismo
experimento que el fixture y ofrece un mapa de señales sencillo. El PI aporta
la consigna, la planta consume `u[0]` y el Executor devuelve `y[0]` con el
tiempo de simulación y secuencia. Las tres señales son adimensionales.

## Comprobación local

- El Lab Gateway de Docker en `https://localhost:8443` está en modo Full.
  OpenResty estaba sano y `GET /health` respondió 200.
- `GET /fmu/api/v1/fmu/sessions` por HTTP devolvió 426 y solicita un upgrade
  WebSocket. El ensayo con reserva requiere además el ticket del laboratorio.
- `GET /auth/jwks` devolvió 200 y 502 en comprobaciones sucesivas mientras
  el contenedor `blockchain-services` se reiniciaba. La autoridad Full local
  necesita estar disponible de forma estable para el ensayo.
- `fmu-data/StateSpace.fmu` coincide por SHA-256 con la FMU del fixture
  (`b4465e989e4f0c321d068e7484ec8fae4b6e100fef6bb85751655f812f349fcd`).
  La copia está en el almacenamiento de desarrollo del Gateway. Queda
  pendiente confirmar un recurso publicado, el Executor que lo sirve, el
  permiso de escritura sobre `u` y una reserva activa autorizada.

## Primera ejecución reservada

El proveedor confirma el `labId`, `accessURI`, `accessKey`, la ubicación del
Executor y su revisión. La política del recurso debe permitir los parámetros
de inicialización de la planta, el mando `u` y la lectura de `y`. Se necesita
una ventana activa disponible para el ensayo. Para un despliegue Lite se
identifica su autoridad a partir del `ISSUER` y de la reserva.

1. Obtener desde Marketplace el grant temporal de la reserva autorizada.
   Usar su URL WSS y ticket para abrir la sesión. El ticket se maneja en
   memoria durante la prueba.
2. Verificar `model.describe`, inicializar el modelo y capturar una
   ejecución nominal con referencia, mando confirmado, salida, secuencias y
   marcas temporales. Cerrar la sesión por el flujo normal.
3. Obtener del proveedor el extracto autorizado de auditoría. Correlacionar
   `runId`, `reservationKey`, generación cuando exista y sesión observada.
   Registrar el instante observado y el hash de sesión. Las referencias de
   reserva en un informe compartido se pseudonimizan.

La etiqueta `DECENTRALABS_VALIDATED` requiere una sesión reservada
completada y un ancla observada. El esquema local 0.1.0 cubre la captura
`SYNTHETIC_FIXTURE`. La adquisición con reserva se apoya en el flujo
ya documentado por el Gateway.

- [Contrato de sesiones FMU del Gateway](https://github.com/DecentraLabsCom/Lab-Gateway/blob/16219de7e9c2697d03efe1e83705fe834caa5b4b/docs/fmi-fmu-support.md)
