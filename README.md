# IC2IS2 · FMU control experiments

[![CI](https://github.com/DecentraLabsCom/IC2IS2/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/DecentraLabsCom/IC2IS2/actions/workflows/ci.yml)
[![Dependency audit](https://github.com/DecentraLabsCom/IC2IS2/actions/workflows/dependency-audit.yml/badge.svg?branch=main)](https://github.com/DecentraLabsCom/IC2IS2/actions/workflows/dependency-audit.yml)

IC2IS2 captures and analyzes synthetic control experiments using FMU-Executor.
An experiment profile selects the FMU, maps its signals, and defines the
controller, simulation timing, and optional predictor. The same acquisition,
verification, and reporting code runs each profile.

## Run

Install Python 3.12 or later, Git, and Docker with Linux containers. Keep a
FMU-Executor checkout next to this repository; it must contain the commit
recorded in [`SOURCE.lock.json`](ic2is2/fmu-executor/SOURCE.lock.json). By
default, IC2IS2 verifies that lock and builds its fixture image from an archive
of that exact commit, regardless of edits in the checkout. From `IC2IS2/`,
install the analysis dependencies and choose a profile.

```powershell
python -m pip install -e .
python -m ic2is2 profiles
python -m ic2is2 compare --profile statespace
python -m ic2is2 compare --profile statespace-me
python -m ic2is2 compare --profile mass-spring-me --use-local-executor-source
python -m ic2is2 compare --profile smart-warehouse
```

`compare` captures a nominal run and a delayed run using the same fixture
image, FMU bytes, and experiment settings. It produces a report for each run
and a comparison. The default delay is three model steps. Set another delay
with `--delay-steps`. Use `python -m ic2is2 run --profile smart-warehouse` for
a single nominal run. StateSpace is the default profile. Capture uses an
isolated container and analysis runs on the host.

Use `--use-local-executor-source` on `run` or `compare` to deliberately build
from the current Executor working tree. Runs then record its commit, dirty
state, whether it exactly matches the canonical release lock, and the complete
release lock. The fixture's Docker image ID is recorded separately from the
upstream OCI image digest in that lock: they identify different images. Local
demo FMUs that are not part of the pinned release can be supplied with
`--fmu`; building from a checkout containing those FMUs is another reason to
use `--use-local-executor-source`.

## Continuous integration

GitHub Actions runs the test suite on Python 3.12, 3.13, and 3.14 on Ubuntu,
Windows, and macOS. The test job compiles the package, validates all bundled
profiles, and enforces at least 90% statement coverage. Separate jobs lint the
source with Ruff, build and install the source and wheel distributions, and
validate the workflow files with actionlint.

The Docker integration job reads its FMU-Executor checkout commit from the
canonical source lock and captures and compares `statespace`, `statespace-me`,
`feedthrough`, and `smart-warehouse` using the versioned FMUs. It uploads
synthetic raw data, processed metrics, and
reports as short-lived workflow artifacts. Profiles whose FMUs are local demo
builds are schema-validated in CI; those binaries are not available in the
Executor checkout used by the integration job. A weekly dependency audit scans
the runtime, test, lint, and CI tool dependencies, and Dependabot checks Python
and GitHub Actions dependencies weekly.

Run the main local checks with:

```powershell
python -m pip install -e ".[test,lint]"
python -m ruff check ic2is2 tests
python -m pytest -q --cov=ic2is2 --cov-report=term-missing --cov-fail-under=90
```

## Example profiles

| Profile | FMI interface | Control input | Measured output | Asset |
| --- | --- | --- | --- | --- |
| `statespace` | 3.0 Co-Simulation | `u[0]` | `y[0]` | Executor reference FMU |
| `statespace-me` | 3.0 Model Exchange | `u[0]` | `y[0]` | Executor reference FMU |
| `mass-spring-me` | 3.0 Model Exchange ODE | `x_reference` (m) | `x` (m) | Local mass-spring oscillator FMU, DAE mode disabled |
| `smart-warehouse` | 2.0 Co-Simulation | `robotSpeed` (m/s) | `agvPosition` (m) | Executor Smart Warehouse Linux FMU |
| `feedthrough` | 2.0 Co-Simulation | `Float64_continuous_input` | `Float64_continuous_output` | Executor reference FMU for checking signal exchange |
| `water-tank` | 2.0 Co-Simulation | `valvecontrol` | `level` (model level units) | Local INTO-CPS demo build |
| `qfmu` | 2.0 Co-Simulation | `u1` | `y1` | Local qFMU Linux build |
| `qfmu-me` | 2.0 Model Exchange | `u1` | `y1` | Local qFMU Linux build |

**Smart Warehouse** follows a position reference during the outbound movement
of the vehicle. **Water Tank** uses reverse control action because opening the
outlet lowers the level. **Feedthrough** provides an exact signal check.
The mass-spring profile sets its FMI-LS-DAE selector to false and uses the
standard Model Exchange ODE path.

Water Tank, qFMU, and the mass-spring profile require their local demo FMUs at
the paths shown by `profiles`. The default pinned release archive does not
include those local demo builds. Use `--fmu` to point to an existing copy, or
use `--use-local-executor-source` when the selected FMU is in the current
Executor checkout. For a new model, copy a bundled
[profile](ic2is2/profiles/statespace.json), change its settings, and pass the
JSON file to `--profile`. In a profile, `fmuPath` is relative to the Executor
source tree. The [profile schema](ic2is2/schemas/experiment-profile.schema.json)
defines the permitted fields.

The adapter supports FMI 2 and 3 Co-Simulation or Model Exchange with one
real-valued input and output, selected as scalars or one-element vectors.
Bundled profiles declare `executionInterface`; a supplied profile without it
defaults to Co-Simulation. The selected mode is passed to the Executor and
recorded from its initialization response in the run manifest and report. The Executor
integrates Model Exchange ODE models internally. It checks causality, type,
configured shape, declared units, and available input limits against
`model.describe`, then reads the initial output after model initialization.
Example FMUs with no controllable input or with other execution interfaces
require a different experiment.

## Verify or regenerate reports

```powershell
python -m ic2is2 verify <runId>
python -m ic2is2 report <runId>
```

`verify` checks the schema, horizon, sample sequence, command bounds,
feedback alignment, and SHA-256 hashes. `report` regenerates a report from the
same captured data. Both commands work without Docker and can read the
archived 0.1.0 StateSpace runs. Set `--executor-root` or `--data-root` before
the subcommand to use another checkout or data directory.

## Evidence

| Path under `data/` | Contents |
| --- | --- |
| `raw/<runId>/manifest.json` | Schema 0.3.0, full experiment profile, observed initial output, custom fixture image ID, FMU-Executor release lock and source match, and FMU SHA-256 |
| `raw/<runId>/control.csv` | Setpoint, requested and applied input, plant output, and the feedback sample used by the PI controller |
| `raw/<runId>/network.csv` | WebSocket loopback ping/pong RTT, sampled every ten advances |
| `raw/<runId>/checksums.txt` | SHA-256 hashes for the three raw files |
| `processed/<runId>/` | JSON metrics, residual series when a predictor is configured, and their hashes |
| `reports/<runId>/report.html` | Per-run plots and report |
| `reports/comparison-*/report.html` | Comparison of trajectories, metrics, and sample age |

The applied input is the command accepted at the FMU interface, confirmed by
`inputEventsApplied=1`. `command_model_time` is the start of its interval.
`model_time` is the end of the advance at which the output is sampled.
Capture records UTC and monotonic receive times. The FMI samples use model
time, so the source UTC timestamp is null.

The delayed profile gives the PI controller the latest feedback sample eligible
at that FMU model time. During startup the controller uses `y(0)` until an
eligible sample arrives. Feedback age is measured when each command is
computed. Transport RTT is measured separately. The elapsed time for
`sim.advance` spans the request/response round trip and the Executor's work;
`computeMs` is recorded separately. One-way delay and packet loss are left
unmeasured.

The predictor can be an exact first-order update with a held input or a
static gain. The residual compares the prediction and output at the same
model time. A profile with no predictor has tracking and timing metrics and
a null residual field. Comparisons use the same profile and FMU hash so the
trajectories and metrics have matching units and meaning.

Every run has `SYNTHETIC_FIXTURE` provenance. Its manifest has null reservation
and session-anchor fields. The [pilot status](docs/pilot-lab-selection.md)
records the Gateway preflight and the requirements for a reservation-backed run.

## License

IC2IS2 is distributed under the GNU General Public License, version 3. See
[LICENSE.txt](LICENSE.txt).
