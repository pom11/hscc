kind: Fixed
task: t_0f9ce3ca

- **`hscc bootstrap` now updates orchpad where your chats really load it.**
  Before, a Hermes install that had once run its own tests was skipped, so only
  the command line got the new version while bootstrap said it was present
  everywhere. The line now says how many environments are current and which
  version was updated; running chats use it after the next gateway restart.
- **`hscc doctor` warns when a chat environment has an old orchpad**, and its
  memori row now checks the environment the gateway runs instead of reporting
  "all 0 managed env(s)" as healthy.
