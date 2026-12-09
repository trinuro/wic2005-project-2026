# C4 Safe Change Pipeline

## Goal

Implement a command-driven Python workflow:

`load intent -> validate with existing YANG logic -> observe network -> plan -> optional approval -> apply through Docker/pyroute2 APIs -> verify live state`

No background file watcher is required. Invalid intent must cause zero network changes. Repeating an apply with unchanged intent must produce an empty plan and zero API mutations. A deliberate manual runtime change must be reported as drift.

## Existing behavior and boundaries

- `main.py` is the CLI/lifecycle entry point. Its `--verify` currently initializes `Network` and returns; it does not inspect the live topology.
- `Network.__init__()` calls `read_config()`, which parses YAML and calls `config_verification.verify()`. That `verify()` currently calls the YANG validator only. `_verify_connections()` is commented out.
- `network.py` bulk builder methods create Docker containers, veths, bridges, VXLAN/FDB entries, and routes. They are not safe to call again blindly. `dump_running_config()` writes the in-memory config and is not an observation of actual kernel/network state.
- `Network.shutdown()` removes containers held in the current instance; the network exists while the process remains alive.
- Reuse C1 validation; do not make a second schema validator. Runtime verification is a separate C4 operation.

## Proposed files and function contracts

### `config_verification.py`

- Keep `verify(config, path_to_venv) -> bool` as the existing YANG-backed intent check. Do not put runtime network inspection here.
- Ensure failure is surfaced to the caller; no apply function may run when it returns false.

### `network.py`

- Refine `read_config(file, path_to_venv) -> dict` to return validated intent or raise `InvalidConfigError`; do not return `None` after a read/parse failure.
- Change `Network` initialization to accept already-validated config (or provide an equivalent constructor) so the validation runs once and before Docker/Netlink apply work.
- Add `observe_state() -> NetworkSnapshot`: use Docker SDK and pyroute2 to read the running, Teras-managed containers and relevant links, addresses, bridge/VXLAN membership, FDB entries, and routes. Return normalized plain data, not live Docker/Netlink objects.
- Add a narrow API-backed operation such as `apply_change(change: Change) -> None` for supported plan actions. It must not invoke a blind full build for a no-op plan. Fail explicitly on an unsupported or failed operation.
- Keep cleanup available, and do not call it between plan/apply/verify/repeat-apply steps.

### New `change_pipeline.py`

Use small data classes (or equivalently clear typed records):

- `Change`: `action`, `resource`, `before`, `after`; one proposed operation.
- `ChangePlan`: ordered `changes`; empty list means no network operation is needed.
- `VerificationResult`: `matches` plus a list of expected/actual differences.
- `ApplyResult`: successfully applied changes; empty list for an empty plan.

Functions/class methods:

1. `build_desired_state(intent: dict) -> NetworkSnapshot`
   - Pure function deriving canonical desired resource descriptions from validated intent.
   - Does not call Docker/pyroute2 or mutate the input.
2. `create_plan(desired: NetworkSnapshot, actual: NetworkSnapshot) -> ChangePlan`
   - Pure, deterministic diff. Same inputs always yield the same plan.
   - Identical state gives `ChangePlan(changes=[])`.
3. `format_plan(plan: ChangePlan) -> str`
   - Human-readable preview; prints “No changes” for an empty plan.
4. `apply_plan(network: Network, plan: ChangePlan) -> ApplyResult`
   - Calls the API-backed network operation for each supported action.
   - Empty plan makes zero API calls. Propagates failures; never claims success after a failed action.
5. `verify_network(network: Network, desired: NetworkSnapshot) -> VerificationResult`
   - Calls `network.observe_state()` again and compares the fresh result with desired state.
   - Reports drift with resource names and expected/actual values.
6. `ChangePipeline`:
   - `__init__(intent_file, path_to_venv, network_factory)` loads intent through `read_config()` first (therefore invoking existing YANG validation once), then creates the network interface.
   - `plan() -> ChangePlan` builds desired state, observes actual state, creates/prints the plan; it makes no mutations.
   - `apply(plan, approved: bool) -> ApplyResult` returns without mutation if not approved; otherwise applies the plan. Empty plans remain no-ops.
   - `verify() -> VerificationResult` checks a fresh runtime observation against the validated intent.

### `main.py`

- Add a plan/apply CLI flow or an interactive plan-then-confirm flow.
- Construct the pipeline; call `plan`; show the result; only call `apply` after explicit approval; then call `verify`.
- Keep CLI parsing/output here, not topology diff logic.
- Keep the network alive through plan/apply/verify and repeat-apply tests; clean up only when the operator exits.
- Do not call `Network.build_static()` directly for every C4 apply. Refactor/reuse lower-level operations through the plan so a no-op is truly a no-op.

## Step-by-step implementation and verification

1. **Make existing validation an explicit first gate.**
   - Refine `read_config` to return validated intent or raise a clear `InvalidConfigError`.
   - Ensure `ChangePipeline` loads/validates before initializing the network API.
   - Test valid intent passes; malformed YAML and YANG-invalid intent fail; invalid intent causes zero network API calls.
2. **Define canonical state and plan records.**
   - Implement `NetworkSnapshot`, `Change`, `ChangePlan`, `build_desired_state`, `create_plan`, and `format_plan`.
   - Unit-test equal state -> empty plan; one changed resource -> one deterministic plan entry; repeated planning has identical output.
3. **Observe actual network state.**
   - Implement `Network.observe_state()` through Docker/pyroute2 and normalize only resources the project owns.
   - Test empty network and expected live-resource snapshots with API mocks; ensure unrelated resources are not treated as Teras resources.
4. **Apply only planned changes.**
   - Implement API-backed handlers for the selected reconciliation strategy.
   - Test empty plan triggers zero API calls; non-empty plan invokes the expected API operations; failures are surfaced and do not claim success.
5. **Verify after apply and on demand.**
   - Implement `verify_network`; test matching state passes and a deliberately altered/missing resource reports drift.
6. **Wire CLI and prove end-to-end behavior.**
   - Run on a Linux host with Docker and the required privileges.
   - Keep one emulated network instance alive: apply once, apply the same intent again (zero actions), deliberately alter one runtime resource, then verify reports drift; clean up at the end.
7. **Write the C4 ADR.**
   - Compare at least two apply strategies, use the test evidence, document downtime/complexity costs and when the team would reconsider.

## Selected apply strategy: incremental resource-level reconciliation

The user selected incremental apply. Plan and apply only resources that differ; do not tear down the whole network when an intent change can be applied to the affected resource. This minimizes tenant disruption and makes the plan's operations clear, at the cost of refactoring the current bulk builder into safe, repeatable API-backed operations.

The alternative, plan-approved full rebuild, is simpler but disconnects every tenant for each real change; it is not the selected approach.

Example: if `csnet-PC1` is currently attached to `S1` but intent says `S2`, the plan should identify the old attachment and desired attachment, then apply those operations via the API. On a second run with the same intent and matching live state, the plan must be empty. Do not silently rebuild or apply unsupported plan actions.

## Notes

- The schema’s `key "src dst"` constrains duplicate ordered entries in each connection list. It does not by itself prove runtime connectivity or detect hand-edited live resources.
- The project documents Linux, Docker, and privileged network-namespace operations. Unit tests can run with mocks elsewhere, but live C4 evidence needs the supported Linux/Docker environment.
- No repository code is changed by this plan.
