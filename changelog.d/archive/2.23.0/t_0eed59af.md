kind: Fixed
task: t_0eed59af

- **The gateway-leak drain was blind from poll #0.**
  `_enum_boards_ok` was the only consumer of
  `autodown._enum_board_names` that did not unpack its
  `(boards, multi)` tuple: the `list()` wrap yielded the two-item
  poison list `[<all slugs>, True]`, both "boards" of which fail
  every per-board read, so the running-count answered UNKNOWN on
  every poll and the hold dispatch inventoried nothing — the
  09:43:31Z blind kickstart (t_c5a05226 forensics). Unpacked at
  source; the legacy single-board `[None]` answer now resolves to
  hermes' own default-board slug instead of reaching argv as `None`.
---
kind: Verified
order: 1

- `hscc_daemon/tests/test_gateway_leak.py`: 60 -> **66** cases, green;
  the 5 repro tests failed first on the incident shape (WARN pair
  naming a stringified board list and a bare `True`), and the
  per-board read-error guard stays green through the real enum.
