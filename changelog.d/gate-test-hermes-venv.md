kind: Fixed
- **Two dispatch-gate tests failed when run with the Hermes Python.** They
  stood in for an unpatched Hermes, but the editable install still found the
  real, patched module. The local merge queue went red on them.
