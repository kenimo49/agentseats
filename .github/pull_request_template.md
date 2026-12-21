## What changed

<!-- What does this change, and why? Link the issue if there is one (e.g. Fixes #123). -->

## Checklist

- [ ] I added or updated tests for this change, and `PYTHONPATH=src python3 -m unittest discover -s tests` passes
- [ ] I did not add any dependencies (standard library only; `dependencies = []` in `pyproject.toml` stays empty)
- [ ] New `/proc` fixtures, if any, are anonymized (user names, paths and `cmdline` replaced, see CONTRIBUTING.md)
