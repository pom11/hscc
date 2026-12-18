kind: Fixed

- **`project_skill` module docstring published its example skill names.**
  The three backtick-quoted ``<project>-project`` example names on line 6
  (shipped by PR 1027) were live project-lane profile names in a public
  repo. All three are replaced in place with neutral examples
  `alpha-project` / `bravo-project` / `charlie-project`. Forward fix only;
  `main` history untouched — the old blob stays reachable from GitHub's
  managed PR refs regardless.
