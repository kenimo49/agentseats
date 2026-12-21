# Contributing to agentseats

Thanks for helping. This file covers what to know before opening a pull request.
Security problems go through [SECURITY.md](SECURITY.md), not public issues.
Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Supported platforms: Linux and WSL2 only

agentseats reads `/proc`, `/sys` and `statvfs`, so it targets **Linux and WSL2 only**.
macOS and native Windows are out of scope.
On WSL2 it looks only inside the VM, not at the Windows side.

It needs Python 3.10 or later. CI runs the tests on 3.10 to 3.13.

## Running the tests

From the repository root, with nothing installed:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
```

Please add or update tests for any change in behavior, and make sure this command passes before opening a pull request.

## No dependencies

agentseats uses **the Python standard library only**, and we promise to keep it that way.
Do not add dependencies: `dependencies = []` in `pyproject.toml` stays empty, and the tests use `unittest` (no pytest or other test packages).
Installing agentseats pulls in nothing else.

## `/proc` fixtures

The tests never read the real `/proc` and `/sys`.
They pass a fixture directory as `root` (`read_metrics(root=...)`, `read_procs(root=...)`),
and the code reads `<root>/proc/...` and `<root>/sys/...` from there.
Fixtures live in `tests/fixtures/<name>/` and mirror the real paths, for example:

```
tests/fixtures/linux/proc/meminfo
tests/fixtures/linux/proc/pressure/memory
tests/fixtures/procs/proc/100/stat
tests/fixtures/procs/proc/100/status
tests/fixtures/procs/proc/100/cmdline
tests/fixtures/procs/proc/100/cwd -> /home/user/repos/site
```

To make a new one:

1. **Copy the files from a real machine** where the case actually happens. Copy only the files the code reads, and only the processes the test needs.

   ```sh
   mkdir -p tests/fixtures/<name>/proc/pressure
   cat /proc/meminfo > tests/fixtures/<name>/proc/meminfo
   cat /proc/pressure/memory > tests/fixtures/<name>/proc/pressure/memory
   mkdir -p tests/fixtures/<name>/proc/<pid>
   for f in stat status cmdline; do cat /proc/<pid>/$f > tests/fixtures/<name>/proc/<pid>/$f; done
   ```

   `cwd` is a symlink; recreate it with `ln -s` instead of copying it.
   Never copy `environ`; it can hold tokens and keys.

2. **Anonymize** before committing. Replace user names, paths and the contents of `cmdline` with neutral values:
   - user names and home directories → `user` and `/home/user` (`/home/<you>/repos/x` → `/home/user/repos/x`)
   - `cwd` targets → the same kind of path, e.g. `ln -s /home/user/repos/site tests/fixtures/<name>/proc/<pid>/cwd`
   - `cmdline` → keep the program and the words the classifier looks at, and replace prompts, file names, URLs and anything personal.
     `cmdline` is NUL-separated, so write it with `printf`, e.g. `printf 'claude\0-p\0Review the plan\0' > cmdline`.
     Note that `claude -p` carries the whole prompt in `cmdline`.
   - host names, repository names and other identifying strings in any file
   - if you renumber PIDs, change the directory name and the pid / ppid fields in `stat` and `status` together

3. **Check** that nothing personal is left:

   ```sh
   grep -rn -e "$USER" -e "$(hostname)" tests/fixtures/<name>
   find tests/fixtures/<name> -type l -printf '%p -> %l\n'
   ```

## Pull requests

Keep each pull request to one change, and fill in the checklist in the pull request template.
