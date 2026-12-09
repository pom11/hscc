kind: Added
task: t_70b6a0be

New `Orchpad next due` Home Screen widget (systemSmall): the configured pad's
single most imminent OPEN item — a `DUE` header with a today/tomorrow/overdue
word, the due weekday as the hero with its `d MMM · P3` line, the item title
(2 lines), the item id and its first two wire tags as pills. Same single
`GET /v1/orchpad` read, the same projected rows and the same
gate/offline/clear panes as the other two orchpad surfaces; the selection and
every string are derived by `OrchpadNextDue` and executed by
`model_decode_check` (earliest open parseable due, wire order as tie-break,
calendar-day deltas). The mockup's progress bar and "0/7 steps" are not
drawn: the stored rows deliberately drop `subtasks`/`parent`, so no step
count exists at render time.
