"""p17 (P4.2): tools/verify_discum.py - the discum/ hash manifest.

Every test works on a copy of discum/ in tmp_path, so the real discum/ folder is never changed.
"""
import importlib.util
import re
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_tool():
    spec = importlib.util.spec_from_file_location("verify_discum", ROOT / "tools" / "verify_discum.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = load_tool()


@pytest.fixture
def tree(tmp_path):
    """A temp project folder: a copy of discum/ (no __pycache__, no old manifest) with a manifest written for it."""
    shutil.copytree(ROOT / "discum", tmp_path / "discum",
                    ignore=shutil.ignore_patterns("__pycache__", "MANIFEST.sha256"))
    verify.write_manifest(str(tmp_path))
    return tmp_path


def test_clean_copy_passes(tree, capsys):
    assert verify.main([], root=str(tree)) == 0
    count = len(verify.package_files(str(tree)))
    assert count > 0
    assert "discum OK (%d files)" % count in capsys.readouterr().out


def test_one_character_edit_fails(tree, capsys):
    target = tree / "discum" / "discum.py"
    data = bytearray(target.read_bytes())
    data[-1] ^= 0x01                                   # one byte of the file changed
    target.write_bytes(bytes(data))
    assert verify.main([], root=str(tree)) == 1
    assert verify.compare(str(tree)) == (["discum/discum.py"], [], [])
    assert "changed  discum/discum.py" in capsys.readouterr().out


def test_new_file_fails(tree, capsys):
    (tree / "discum" / "zz_new_module.py").write_text("x = 1\n", encoding="utf-8")
    assert verify.main([], root=str(tree)) == 1
    assert "extra    discum/zz_new_module.py" in capsys.readouterr().out


def test_removed_file_fails(tree, capsys):
    (tree / "discum" / "RESTapiwrap.py").unlink()
    assert verify.main([], root=str(tree)) == 1
    assert "missing  discum/RESTapiwrap.py" in capsys.readouterr().out


def test_pycache_is_not_counted(tree):
    cache = tree / "discum" / "__pycache__"
    cache.mkdir()
    (cache / "stray.py").write_text("y = 2\n", encoding="utf-8")
    assert verify.main([], root=str(tree)) == 0


def test_write_after_an_intentional_change_passes_again(tree):
    (tree / "discum" / "RESTapiwrap.py").write_text("# changed on purpose\n", encoding="utf-8")
    assert verify.main([], root=str(tree)) == 1
    assert verify.main(["--write"], root=str(tree)) == 0
    assert verify.main([], root=str(tree)) == 0


def test_missing_manifest_fails(tree):
    (tree / "discum" / "MANIFEST.sha256").unlink()
    assert verify.main([], root=str(tree)) == 1


def test_manifest_lines_are_sorted_with_forward_slashes(tree):
    lines = (tree / "discum" / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()
    paths = [line.split("  ", 1)[1] for line in lines]
    assert paths == sorted(paths)
    assert all("\\" not in path and path.startswith("discum/") and path.endswith(".py") for path in paths)
    assert all(re.fullmatch(r"[0-9a-f]{64}  discum/\S+\.py", line) for line in lines)
