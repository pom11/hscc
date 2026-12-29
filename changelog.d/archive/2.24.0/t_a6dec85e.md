kind: Added
task: t_a6dec85e

* `hscc project tree add NAME --kind umbrella|effort|repo [--parent P]
  [--uses a,b] [--brief PATH]` creates a node — the first umbrella no longer
  needs a hand-written `tree.yaml`, so `tree link` works on a fresh install.
  Whole-document validation before any write, backup + atomic save, and the
  registry file stays read-only, same law as `tree link`.
* `hscc project tree remove NAME` drops a node; refused while children or
  `parents` rows still point at it, naming each one.
* `hscc project remove`/`remove --purge` gained `--drop-tree-links`: drop
  the entry's `parents` rows and effort `uses` from the tree first
  (re-validated as a whole document, saved atomically), then remove.

---

kind: Changed
task: t_a6dec85e

* `hscc project remove --apply` of a registry entry the tree points at — a
  `parents` key or an effort's `uses` — used to succeed and leave the whole
  `tree.yaml` unreadable on the next load. It now names every such link and
  refuses (exit 2) until `--drop-tree-links` is passed; the dry run lists
  the links without touching anything. An unreadable tree fails the remove
  closed rather than working around it.
