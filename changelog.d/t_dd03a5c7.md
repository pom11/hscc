kind: Fixed
task: t_dd03a5c7

- **A fresh `hscc-bootstrap --yes` wired the named 30/10 footgun into every
  new home's `config.yaml`.** The fleet dispatch answer (caps 10/3,
  `delegation.max_concurrent_children` 2) lived only as gateway-plist env —
  a bootstrap CLI run never carries it — so the loose code defaults
  (30 / 10 / 9) were what a bare bootstrap filled, and
  `config_wiring` stayed green because it checks presence, not value.
  The `enable_plugins.py` defaults now ARE the fleet answer 10/3 + 2
  (the same pair `preserve_gateway_env.hscc_gateway_env()` re-asserts
  into the plist and the live config carries). The env-override path and
  fill-if-absent preservation of any operator-set cap are unchanged —
  only the value a never-touched home gets moved.
---
kind: Verified
order: 1

- Red-before-green: the new default-pin test fails on the pre-fix code
  (`assert 30 == 10`) and passes after.
- `hscc-bootstrap/tests/test_enable_plugins.py`: 99 -> **101** cases
  (literal default pins — deliberately NOT symbolic, a symbolic assert
  re-greens itself on a revert — plus env-override and preserve-semantics
  cases re-tuned for the new defaults).
- Full `hscc-bootstrap` leg + the cap-adjacent suites
  (`test_doctor.py`, `test_preserve_gateway_env.py`,
  `test_ensure_gateway_plist.py`,
  `test_doctor_hermes_runtime_t_ca46414d.py`;
  `hscc-cluster` declaration/caps tripwires) green under hermes' venv.
