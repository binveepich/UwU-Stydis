# discum (vendored, patched)

This folder is a patched copy of discum 1.4.1. The version string shown by the bot is `1.4.1-stydis`. Every patch is
marked in the code with `# PATCH p01` or `# PATCH p02`.

## Checking the files against the manifest

`discum/MANIFEST.sha256` lists the SHA-256 hash of every `discum/**/*.py` file. Check them with:

    python tools/verify_discum.py

The check prints each changed, missing or extra file and exits with 1 if there is any. Otherwise it prints
`discum OK (<n> files)` and exits with 0. `tools/check.py` runs the same check.

After an intentional change to discum, run `python tools/verify_discum.py --write` to write a new manifest.

The manifest only catches accidental edits, a partly copied update, and files that were added or removed. It does not
catch a deliberate change: the manifest is in this folder, so whoever changes a file here can also rewrite the manifest.
