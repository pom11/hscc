kind: Fixed
task: t_0f9ce3ca

- **`hscc bootstrap` now updates orchpad inside every Hermes environment,
  so a fixed orchpad actually reaches your chats after an upgrade.** Before,
  only the command-line venv got the new pinned orchpad; the environments
  the gateway and chats really load kept the old one while bootstrap still
  printed that the package was present everywhere. The stage line now says
  what it did (`N/M environment(s) current; K updated from <version>`), and
  after an update tells you the running chats pick the new version up on the
  next gateway restart — nothing is restarted for you. `hscc doctor`'s
  orchpad row now also warns when an environment is older than the pin, and
  an environment whose version cannot be read is reported, never installed
  over.
