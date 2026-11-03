"""Optional online proof: install into a temporary directory without using system Git."""
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/ZERO/Resources"))
import zero_task_runtime as TR

with tempfile.TemporaryDirectory(prefix="ZERO-PortableGit-Proof-") as temp:
    root = Path(temp).resolve()
    usable = TR._usable
    def isolated_usable(exe):
        try:
            path = Path(str(exe)).resolve()
            return path.is_relative_to(root) and usable(path)
        except OSError:
            return False
    TR._usable = isolated_usable
    TR.shutil.which = lambda _: None
    work = root / "work"
    work.mkdir()
    (work / "proof.txt").write_text("local task without Git login", encoding="utf-8")
    exe, repo, commit, _ = TR.prepare_snapshot(work, "PROOF", runtime=root)
    assert Path(exe).resolve().is_relative_to(root)
    assert TR.git(exe, repo, ["remote"]).stdout == b""
    assert TR.git(exe, repo, ["show", commit + ":proof.txt"]).stdout == b"local task without Git login"
    print("PASS: official portable Git download, SHA256 validation, execution, repository initialization and file snapshot; no system Git or remote login")
