kind: Added

- **AI-name guard.** `scripts/ai_name_guard.py` refuses AI-assistant names in
  this public repository: the pre-commit hook scans staged files, the
  commit-msg hook refuses such a commit message, and the `address-guard` CI
  job scans every tracked file plus each PR's title, body and commit messages
  (the merge queue squashes commit messages into `main`, so they are as public
  as the code). The tracked tree was scrubbed to zero first: neutral model ids
  in test fixtures, a scratch path and two design-mock meta tags removed from
  docs, and the attribution-marker lists assembled from fragments so the
  guards never spell the names they refuse.
