# Runtime control review

Review in progress, 2026-11-12. Scope: release identity, fail-closed audit and
supervision, and deployment configuration validation. Owned files:
`tests/test_runtime_controls.py` and this document. No live state, processes,
network calls, containers or production files are changed by this review.

Confirmed findings and fixes requested from the root agent:

- Empty or incomplete release module inventories can be labelled `recorded`;
  schema versions and function proof failures were not checked.
- A list or null module inventory raises `AttributeError`, aborting the audit.
- Keepalive could inherit ambient testnet settings when its identity file was
  absent or invalid. Loading credentials before public feed startup also leaked
  the key into those children. The root agent now scopes validated identity to
  watch/testnet launches and clears all three ambient settings.
- Keepalive process matching does not identify the checkout.
- The audit expects a separate testnet process although Compose delegates that
  work to the hourly tick.

`python -m pytest -q tests/test_runtime_controls.py` initially produced **10
failed, 12 passed in 1.87s** while the root agent was implementing fixes. The
failures reproduced malformed/empty manifests, omitted sources, ignored schema
and function proof fields, and publication of empty records. The PowerShell
inheritance cases passed after the root agent's environment fix.

The PowerShell harness copies keepalive into a temporary checkout and replaces
`Get-CimInstance` and `Start-Process` with fixture functions. It captures only
synthetic test identities; it never launches service children or inspects live
processes. Startup storage-failure tests replace runner passes with spies and
prove no pass is attempted after release recording fails.

Release fingerprints compare source-defined function code available in module
globals and direct class methods. They do not attest module constants,
configuration, default argument values, class data/dataclass defaults, property
descriptors, nested classes, decorators' wrappers, post-start mutations, or
whole-process identity. For example, changing `def f(limit=10)` to use a default
of `99` changes the module's source hash but not `f.__code__`; a previously
imported function retains its old default. No tracked execution/risk
modules currently define property getters. The `scope` field should remain
explicit about this evidence boundary.

After the root agent added strict versioned inventory validation, required source
coverage, source-path containment and empty-inventory rejection, a fresh run of
`python -m pytest -q tests/test_runtime_controls.py tests/test_runtime_release.py tests/test_ops_audit.py tests/test_service_topology.py`
passed **37 tests in 2.50s**. This includes 27 control tests owned by this review.
The meaningful cases cover malformed proof data without audit crashes, process
identity and version mismatches, source edits with restored mtimes, omitted
required sources, identical source from a different checkout, publication
failure cleanup, startup rejection before a runner pass, and real PowerShell
environment inheritance under mocked launches. This is focused offline
validation in a concurrently edited checkout, not whole-repository validation
or proof that existing services have loaded the new source.

Recommendations passed to the root agent:

- Require risk, stack execution and testnet endpoint-check sources in both
  service inventories, plus stack-testnet source in watch, matching the actual
  startup module lists.
- Bind keepalive's process recognition to the checkout and report ambiguity
  conservatively; substring matching can mistake another checkout for this one.
- Select audit topology explicitly for deployment. A separate testnet loop is
  required in the Windows session model; the Compose tick owns that work.
- Preserve the limited function-code evidence claim. No operational reload,
  container launch or deployment was performed by this reviewer.

No child usage or cost counters were exposed to this agent. Test counts and
pytest times above are observed tool output, not estimates of agent usage.
