kind: Changed

- **Landing page brought to 2.25.0.** The template table lists all 26 templates,
  with the image and video ones marked as prepared only. New cards for the
  quiet-failure guards and the project playbooks, and a line on `--take-node`.
  `site/llms-full.txt` is rebuilt from `site/COPY.md`, which it had drifted from.
- **A forgotten template now fails a test.** The page table is compared with the
  template files in the repo, not with a fixed number.
