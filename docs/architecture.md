# IC2IS2 architecture

IC2IS2 assesses cyber-physical systems using evidence from the process,
model-based residuals, and communications. Fault diagnosis, cybersecurity
monitoring, and quality of service (QoS) use the same evidence pipeline.
DecentraLabs provides a federated testbed and governs remote experimental
access when a reservation applies.

## Observation and experiments

| Path | Lifecycle | Authorization | Evidence |
| --- | --- | --- | --- |
| Continuous observation | Runs for enrolled sources across idle, local operation, maintenance, and booked periods. Applies a defined cadence or expects events from each source. | Provider-managed service identity scoped to read or publish specific feeds. | Plant and controller signals, software and equipment health, network measurements, and access decisions. |
| Controlled experiment | Starts on demand with a versioned protocol and an explicit end condition. | Local fixture isolation or an authorized session for the selected resource. | Inputs, outputs, model time, and link measurements from the experiment. |
| Replay | Reads a closed artifact using recorded timestamps and a pinned processing configuration. | Read access to the approved dataset. | Reproduces alignment, metrics, residuals, and detector decisions for review. |

The observation pipeline identifies evidence by provider, subject, and source
stream. A reservation or session can enrich a record when an authorized source
provides it. An absent reference is valid for local operation, provider
maintenance, and infrastructure events. The access decision comes from the
authority that observed it. A denied attempt can therefore be recorded even
when the attempt never established a session.

For a physical plant, a provider can expose telemetry through an approved
read interface, such as OPC UA, or an existing export. The observer uses
the reference, the applied command when available, and measured response.
For a simulated lab, measurements of the process exist while a model is
running. Outside those periods the observer can still track the runtime,
network, and access boundary, and account for expected inactivity in the
process stream. A nominal model can run independently for prediction if the
provider configures one.

## Components and data flow

The diagram shows the observation and experimental access paths. The local
collector and evidence buffer support TShark and Telegraf. Configured offline
replay evaluates closed observation windows. Live windows, the experiment
importer, and downstream services are planned.

```mermaid
flowchart LR
    subgraph Provider["Provider site"]
        P["Plant, controller, or FMU"]
        N["Network sensors and infrastructure"]
        A["Gateway, Station, and access events"]
        C["IC2IS2 collector"]
        B["Local evidence buffer"]
        W["Alignment and evaluation windows"]
        D["Metrics, residuals, and detectors"]
        G["Lab Gateway access API"]
        P --> C
        N --> C
        A --> C
        C --> B --> W --> D
        D --> O["Operator and incident response"]
        G --> P
    end
    R["Approved replay dataset"] --> W
    D --> V["Reports and MCP diagnostics"]
    D --> H["Approved summaries for federation and audit"]
    M["Marketplace reservation"] --> E["IC2IS2 experiment client"]
    E -->|"Authorized experiment"| G
    E --> F["Experiment artifacts"]
    F -.->|"Future importer"| B
```

1. **Sources and adapters.** Providers register the subjects, signals, streams,
   expected operating modes, and collection cadence that they can observe.
   Adapters normalize only approved fields to the
   [observation contract](observations.md). Both the subject under observation
   and the producer of the evidence are explicit. A network link is a subject
   in its own right.
2. **Collection and storage.** The provider assigns source identities and
   stream permissions. Its collector validates records at ingress and writes
   them to bounded local storage. A publisher or transport that falls behind
   surfaces its backlog, delivery gaps, or dropped observations. Telemetry
   delivery is asynchronous to the control loop and access decisions.
3. **Alignment and coverage.** Processors identify clock domains, reorder
   within a defined lateness budget, and deduplicate by provider, source,
   stream, epoch, and sequence. Each result records the expected and
   available streams, timing uncertainty, and gaps. A planned shutdown, a
   quiet event source, and a missing heartbeat require different
   interpretations. Calculate Age of Information (AoI) only when source
   and evaluation times are comparable. A WebSocket RTT measures the
   stated link and cannot supply one-way delay or end-to-end AoI by itself.
4. **Analysis.** Window processors have versioned signal mappings, models,
   calibration, and thresholds. They calculate control KPIs, network
   indicators, and residuals at plant and component level. IODA nodes can
   call the same processors used in replay. For reproducibility a result
   refers to its input window, evidence digests, configuration and model
   versions, and data coverage.
5. **Alerts, diagnostics, and audit.** Detectors report evidence, scope,
   confidence, and coverage to the provider. Results allow an
   insufficient-evidence outcome. MCP can expose buffered windows and
   approved diagnostic routines with scoped read access and bounded execution.
   The provider handles the operational response. Later auditing can publish
   digests of closed windows and approved SLA outcomes asynchronously.
   Providers retain raw series and detailed events within their authorized
   evidence stores.

## Deployment and authority

The default placement for live collection and time-sensitive analysis is
near the source. A provider can use Lab Station, a separate host on an
approved segment, or a service next to Lab Gateway when that service has
access to the required feeds. A federated or cloud service can receive
approved data over outbound connections from the provider. Provider
collection and local alerts can continue while that connection is down.
The central service reports each feed's freshness and coverage. Sources on
separate equipment can preserve some visibility during a Gateway outage.
Choose their location according to the links and equipment they need to
observe. This placement follows the OT principles of ongoing monitoring and
network segmentation. [NIST SP 800-82 Rev. 3](https://csrc.nist.gov/pubs/sp/800/82/r3/final)

| Owner | Responsibility |
| --- | --- |
| Plant, controller, and safety systems | Deterministic control, interlocks, and safe state. |
| Provider network and access services | Network policy and enforcement, authentication, authorization, and response to incidents. |
| Lab Gateway and Lab Station | Serve and enforce authorized lab access, execute the FMU on the configured backend, and supply approved operational events or metrics when instrumented. |
| Marketplace and reservation authority | User consent, booking, and access credentials for the experiment. Gateway Full normally uses its embedded authority. Gateway Lite can use an external Full or provider backend. The Gateway supplying operational evidence and the ticket authority may differ. |
| IC2IS2 | Collect observations, assess behavior and coverage, and produce advisory alerts, reports, and evidence. |

A telemetry identity is scoped to a provider and its permitted subjects and
streams. The ingestion service must enforce those scopes using the
authenticated identity and source registration. Identifiers in the
observation record support indexing and correlation. Use provider-issued
pseudonyms for session or reservation references that leave the private
reconciliation store. Access tokens, user attributes, raw request data, and
packet contents stay out of this format. Gateway, Station, and the
controller independently apply their policies and protective actions.

Reserved experiments share the Marketplace device authorization flow under
`/api/ic2is2/device`. The requested capability selects its own checks and
credential issuer. The first capability, `gateway_fmu_session`, checks the
registered resource type and the matching FMU reservation context before
issuing a Gateway ticket. A future reserved experiment on physical equipment
can use the same consent and redemption flow with a provider-approved
capability. Continuous observation uses the telemetry identity above.

## Use in the scientific work plan

The scope comes from the IC2IS2 scientific and technical proposal,
*Integrated Control and Communication Indicators for Secure Cyber-Physical
Systems*, PID2025-168488OB-I00, sections 3.1–3.3.

| Use | Evidence and result | Proposal |
| --- | --- | --- |
| Fault detection and isolation | Compare the measured response and applied commands to an expected model for the operating regime. Identify which plant, sensor, or actuator residuals contribute to the finding. | S.O.1, S.O.3, T2–T4, T7–T8 |
| Cybersecurity monitoring | Combine access or security events with evidence about the process, residuals, and communications. Record suspicious activity even without a lab session. A residual alone supports an anomaly finding. Attribution requires corroborating evidence. | S.O.2–S.O.3, T5–T8, T10 |
| Communication degradation and QoS | Track latency, jitter, loss, availability, and freshness at named points. Assess their effect on control KPIs and residuals. Use repeatable experiments for comparisons and apply an SLA when one exists. | S.O.1–S.O.4, T2–T6, T8, T11 |
| Federated assurance | Compare equivalent windows and provenance across providers and mobile assets, share approved aggregates and anonymized datasets, and anchor compact evidence when required. | S.O.4, T9–T11, T13 |
| Explainable diagnosis | Give operators and authorized AI clients access through MCP to supporting indicators, coverage, and safe diagnostic routines. Compare explanations with measured evidence and model results. IODA supports shared computation across sites. The diagnostic interface has no actuation authority. | S.O.5, T1, T12 |

The detector and score design comes after instrumenting and characterizing the
sources. Each validation case defines its expected state, the ground truth
available, what constitutes a false alarm, and how detection delay or QoS will
be measured. Start with fixtures or replay for controlled cases, then use an
approved testbed for claims about a real deployment.

## Repository and implementation order

| Status | Location or next deliverable |
| --- | --- |
| In the repository | [Common evidence validation](../ic2is2/evidence.py), the [observation schema](../ic2is2/schemas/observation-v1.schema.json), and offline `verify-observations`. |
| In the repository | [Provider collection](provider-collection.md) from TShark and Telegraf, with approved field mappings and bounded local JSONL files. Synthetic fixtures exercise the acquisition path. |
| In the repository | FMU experiments in `capture.py`, `gateway.py`, and `marketplace.py`. `store.py`, `analyzer.py`, and `report.py` handle the current experiment artifacts. The reservation path awaits a real run and provider correlation. See the [pilot status](pilot-lab-selection.md). |
| In the repository | [Offline replay](replay.md) evaluates tracking snapshots and producer-to-consumer relationships with configurable clocks and source selection. |
| First continuous integration | Enroll one provider source with a read or publish identity. Capture outside a reservation and record expected availability, missing data, and reconnects. Evaluate the first closed physical window with replay. |
| Use cases and validation | Add plant, network, and access sources according to the cases chosen. Establish baselines, cases, and validation tests for control faults, access and communication events, and QoS. Import current experiment artifacts into the shared analysis when implementing the QoS case. |
| Subsequent proposal phases | Extend the processors to hybrid detection and fused indicators. Validate across providers, extend the initial IODA and MCP interfaces from T1, and add audit integrations according to the phase goals. |

The first provider deployment must establish read permissions at the source
and measure capture overhead, coverage and recovery. Closed evidence files are
the input for offline replay.
