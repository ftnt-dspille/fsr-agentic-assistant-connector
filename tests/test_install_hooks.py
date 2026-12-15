"""`make hooks` installs copies into the clone's own hooks dir, never a hooksPath.

The installer used to `git config --local core.hooksPath scripts/hooks`. A
repo-level hooksPath replaces the machine's global hook dir entirely, so the
developer's global guard hooks (the commit-msg scanner, the pre-push chain)
silently stopped running in every clone of this repo. The recipe the other
repos moved to: copy scripts/hooks/* into the COMMON git dir's hooks folder
(one copy shared by every worktree), refuse to write into the global
core.hooksPath, and never write the setting at all.

Every test here runs the real installer in a throwaway `git init` repo under a
temporary GIT_CONFIG_GLOBAL: the developer's real global config is never read
for state and never written, and no real clone is touched.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _throwaway(tmp_path: Path, name: str = "clone") -> Path:
    """A git repo carrying this repo's installer and hooks, nothing else."""
    repo = tmp_path / name
    (repo / "scripts" / "hooks").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "install_hooks.sh", repo / "scripts" / "install_hooks.sh")
    for f in sorted((ROOT / "scripts" / "hooks").iterdir()):
        shutil.copy(f, repo / "scripts" / "hooks" / f.name)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    return repo


def _global_cfg(base: Path, hooks_path: str | None = None) -> str:
    """A temporary global git config; the real one is never read or written."""
    base.mkdir(parents=True, exist_ok=True)
    cfg = base / "global.gitconfig"
    cfg.write_text("" if hooks_path is None else "[core]\n\thooksPath = %s\n" % hooks_path)
    return str(cfg)


def _install(repo: Path, global_cfg: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": global_cfg}
    return subprocess.run(["bash", "scripts/install_hooks.sh"], cwd=repo,
                          env=env, capture_output=True, text=True)


def _local_hookspath(repo: Path) -> str:
    r = subprocess.run(["git", "config", "--local", "--get", "core.hooksPath"],
                       cwd=repo, capture_output=True, text=True)
    return r.stdout.strip()


def _tracked_hooks() -> list[Path]:
    return sorted((ROOT / "scripts" / "hooks").iterdir())


def test_hooks_are_copied_into_the_common_git_dir_not_a_hookspath(tmp_path):
    repo = _throwaway(tmp_path)
    r = _install(repo, _global_cfg(tmp_path))
    assert r.returncode == 0, r.stderr
    hooks = repo / ".git" / "hooks"
    for src in _tracked_hooks():
        installed = hooks / src.name
        assert installed.is_file(), f"{src.name} was not installed into {hooks}"
        assert installed.read_bytes() == src.read_bytes(), f"{src.name} installed stale"
        assert os.access(installed, os.X_OK), f"{src.name} is not executable"
    assert _local_hookspath(repo) == "", (
        "the installer set local core.hooksPath -- that replaces the machine's "
        "global hook dir and bypasses its guard hooks")


def test_a_rerun_is_idempotent_and_leaves_no_previous(tmp_path):
    repo = _throwaway(tmp_path)
    cfg = _global_cfg(tmp_path)
    assert _install(repo, cfg).returncode == 0
    r = _install(repo, cfg)
    assert r.returncode == 0, r.stderr
    assert not list((repo / ".git" / "hooks").glob("*.previous")), \
        "a rerun churned .previous files"
    assert (repo / ".git" / "hooks" / "pre-push").read_bytes() == \
        (ROOT / "scripts" / "hooks" / "pre-push").read_bytes()


def test_a_differing_existing_hook_is_kept_as_previous(tmp_path):
    repo = _throwaway(tmp_path)
    cfg = _global_cfg(tmp_path)
    assert _install(repo, cfg).returncode == 0
    first = (repo / ".git" / "hooks" / "pre-push").read_bytes()

    tracked = repo / "scripts" / "hooks" / "pre-push"
    tracked.write_text(tracked.read_text() + "\n# edited upstream\n")
    r = _install(repo, cfg)
    assert r.returncode == 0, r.stderr

    hooks = repo / ".git" / "hooks"
    assert (hooks / "pre-push.previous").read_bytes() == first, \
        "the previous hook was not kept"
    assert (hooks / "pre-push").read_bytes() == tracked.read_bytes(), \
        "the new hook was not installed"


def test_refuses_when_the_target_is_the_global_hooks_path(tmp_path):
    repo = _throwaway(tmp_path)
    assert _install(repo, _global_cfg(tmp_path)).returncode == 0
    before = (repo / ".git" / "hooks" / "pre-push").read_bytes()

    tracked = repo / "scripts" / "hooks" / "pre-push"
    tracked.write_text(tracked.read_text() + "\n# edited upstream\n")
    # The global hooksPath IS the dir the installer is about to write.
    refusing = _global_cfg(tmp_path / "refusing", str((repo / ".git" / "hooks").resolve()))
    r = _install(repo, refusing)
    assert r.returncode != 0, "the installer wrote into the global core.hooksPath"
    assert "refusing" in r.stderr, r.stderr
    assert (repo / ".git" / "hooks" / "pre-push").read_bytes() == before, \
        "the refused run still replaced the hook"
    assert not (repo / ".git" / "hooks" / "pre-push.previous").exists(), \
        "the refused run still moved the hook aside"


def test_the_stale_hookspath_the_old_installer_set_is_cleared(tmp_path):
    repo = _throwaway(tmp_path)
    subprocess.run(["git", "config", "--local", "core.hooksPath", "scripts/hooks"],
                   cwd=repo, check=True)
    r = _install(repo, _global_cfg(tmp_path))
    assert r.returncode == 0, r.stderr
    assert _local_hookspath(repo) == "", (
        "the old installer's core.hooksPath survives -- the copies in the git "
        "dir stay dead and the global guard stays bypassed on existing clones")
    assert (repo / ".git" / "hooks" / "pre-push").is_file()


def test_a_foreign_local_hookspath_is_never_touched(tmp_path):
    repo = _throwaway(tmp_path)
    theirs = tmp_path / "their-hooks"
    theirs.mkdir()
    subprocess.run(["git", "config", "--local", "core.hooksPath", str(theirs)],
                   cwd=repo, check=True)
    r = _install(repo, _global_cfg(tmp_path))
    assert r.returncode == 0, r.stderr
    assert _local_hookspath(repo) == str(theirs), \
        "the installer unset a hooksPath it did not write"
    assert "WARNING" in r.stderr, \
        "a foreign hooksPath left the installed hooks dead without saying so"
