kind: Fixed

- **The release check removes its own folder.** `scripts/release_check.py`
  left about 1 GB in `/tmp` after every run. A run where every row passed now
  removes the folder it made. Any other result keeps it and prints the path,
  and `--keep` keeps it always.
