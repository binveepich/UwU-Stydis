"""Checks the vendored discum/ folder against discum/MANIFEST.sha256 (P4.2).

    python tools/verify_discum.py            check: print every changed, missing and extra file and exit 1 if there is
                                             any; otherwise print "discum OK (<n> files)" and exit 0
    python tools/verify_discum.py --write    write discum/MANIFEST.sha256 from the files as they are now. Run it only
                                             after an intentional change to discum/.

The manifest has one line per discum/**/*.py file: "<sha256>  <path relative to the project folder>", sorted by path,
with forward slashes. __pycache__ folders are skipped.

What this detects: accidental edits, a partly copied update, a file that was added or removed.
What it does NOT detect: a deliberate change. The manifest sits in the same folder and can be rewritten with --write.
"""
import argparse
import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = "discum"
MANIFEST_REL = "discum/MANIFEST.sha256"
CHUNK = 64 * 1024


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def package_files(root):
    """Sorted discum/**/*.py paths, relative to `root`, with forward slashes."""
    found = []
    for dirpath, dirnames, filenames in os.walk(os.path.join(root, PACKAGE)):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for name in filenames:
            if name.endswith(".py"):
                rel = os.path.relpath(os.path.join(dirpath, name), root)
                found.append(rel.replace(os.sep, "/"))
    return sorted(found)


def current_hashes(root):
    return {rel: sha256_of(os.path.join(root, rel)) for rel in package_files(root)}


def write_manifest(root):
    """Writes the manifest from the current files; returns how many files it lists."""
    hashes = current_hashes(root)
    with open(os.path.join(root, MANIFEST_REL), "w", encoding="utf-8", newline="\n") as f:
        for rel in sorted(hashes):
            f.write("%s  %s\n" % (hashes[rel], rel))
    return len(hashes)


def read_manifest(root):
    """{relative path: sha256} from the manifest. Raises ValueError for a line that is not '<sha256>  <path>'."""
    recorded = {}
    with open(os.path.join(root, MANIFEST_REL), encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            line = line.rstrip("\r\n")
            if not line:
                continue
            digest, sep, rel = line.partition("  ")
            if not sep or len(digest) != 64 or not rel:
                raise ValueError("%s line %d is not '<sha256>  <path>'" % (MANIFEST_REL, number))
            recorded[rel] = digest
    return recorded


def compare(root):
    """(changed, missing, extra) as sorted path lists. changed = listed with another hash; missing = listed but not on
    disk; extra = on disk but not listed."""
    recorded = read_manifest(root)
    current = current_hashes(root)
    changed = sorted(rel for rel in recorded if rel in current and current[rel] != recorded[rel])
    missing = sorted(rel for rel in recorded if rel not in current)
    extra = sorted(rel for rel in current if rel not in recorded)
    return changed, missing, extra


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description="Check discum/ against discum/MANIFEST.sha256.")
    parser.add_argument("--write", action="store_true",
                        help="write the manifest from the current files (only after an intentional change)")
    args = parser.parse_args(argv)

    if not os.path.isdir(os.path.join(root, PACKAGE)):
        print("discum folder not found: %s" % os.path.join(root, PACKAGE))
        return 1
    if args.write:
        print("wrote %s (%d files)" % (MANIFEST_REL, write_manifest(root)))
        return 0
    if not os.path.exists(os.path.join(root, MANIFEST_REL)):
        print("no %s: run python tools/verify_discum.py --write once" % MANIFEST_REL)
        return 1
    try:
        changed, missing, extra = compare(root)
    except ValueError as exc:
        print(exc)
        return 1
    for rel in changed:
        print("changed  %s" % rel)
    for rel in missing:
        print("missing  %s" % rel)
    for rel in extra:
        print("extra    %s" % rel)
    if changed or missing or extra:
        print("discum MISMATCH: %d changed, %d missing, %d extra (run --write only after an intentional change)"
              % (len(changed), len(missing), len(extra)))
        return 1
    print("discum OK (%d files)" % len(package_files(root)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
