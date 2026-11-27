# Pilot candidate

**Status: `PILOT_PENDING`.** The candidate for the first reservation-backed
validation is a simulated plant using `StateSpace.fmu` with an external PI
controller. It keeps the same experiment as the local fixture and provides a
simple signal map. The PI controller supplies the setpoint, the plant consumes
`u[0]`, and the Executor returns `y[0]` with simulation time and sequence.
All three signals are dimensionless.

## Local preflight

The following observations were recorded during the local preflight on
2026-11-27:

- The local Docker Lab Gateway at `https://localhost:8443` was configured in
  Full mode. OpenResty was healthy and `GET /health` returned HTTP 200.
- An HTTP request to `/fmu/api/v1/fmu/sessions` returned 426, indicating that
  the endpoint requires a WebSocket upgrade. A reservation-backed run also
  requires the lab's session ticket.
- `GET /auth/jwks` returned both 200 and 502 in successive checks while the
  `blockchain-services` container restarted. The local Full-mode authority
  must be stable for the reservation-backed run.
- `fmu-data/StateSpace.fmu` has the same SHA-256 hash as the fixture FMU
  (`b4465e989e4f0c321d068e7484ec8fae4b6e100fef6bb85751655f812f349fcd`).
  This copy is in the Gateway's local development storage. The published
  resource, the Executor serving it, write access to `u`, and an active
  authorized reservation still need confirmation.

## First reservation-backed run

The provider must confirm the `labId`, `accessURI`, `accessKey`, Executor
location, and Executor revision. The resource policy must allow plant
initialization parameters, writes to `u`, and reads from `y`. An active
reservation window must be available. For a Lite deployment, identify the
authority from `ISSUER` and the reservation.

1. Obtain Marketplace's temporary grant for the authorized reservation. Use
   its WSS URL and ticket to open the session. Keep the ticket in memory during
   the run.
2. Call `model.describe`, initialize the model, and capture a nominal run
   with the reference, confirmed input, output, sequence numbers, and
   timestamps. Close the session through the normal flow.
3. Obtain the provider's authorized audit extract. Correlate `runId`,
   `reservationKey`, the generation when available, and the observed session.
   Record the observed time and session hash. Pseudonymize reservation
   references in shared reports.

Set the `DECENTRALABS_VALIDATED` label only after a reservation-backed session
completes and its session anchor is observed. Local schema 0.2.0 covers
`SYNTHETIC_FIXTURE` capture with the selected experiment profile.
Reservation-backed acquisition uses the Gateway
flow documented in the [FMU session contract](https://github.com/DecentraLabsCom/Lab-Gateway/blob/16219de7e9c2697d03efe1e83705fe834caa5b4b/docs/fmi-fmu-support.md).
