"""The working-tree deploy paths (dev-push, ship-dev sync) take the additive guard.

The merge itself is tested in the widgets root repo (fortisoar-widget-harness/tests/boxRecord.test.js, the
helper lives in scripts/box_record.sh there). Here: the wiring that makes every working-tree deploy go through
it, and that status / restore and dev-ship's own children do not."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
PUSH = (SCRIPTS / "dev_push.sh").read_text()
SHIP = (SCRIPTS / "ship_dev.sh").read_text()


def test_dev_push_prepares_both_trees_under_the_lock_and_records_after_it_landed():
    for needle in ("br_lock_take", "br_prepare framework", 'br_prepare connector "$ROOT"', "br_commit connector", "br_commit framework"):
        assert needle in PUSH, needle
    # the deploy then runs from the prepared (possibly merged) connector tree, framework via FSR_SRC
    assert 'bash "$_conn_tree/scripts/dev_push.sh"' in PUSH
    assert 'export FSR_SRC="$_fw_tree"' in PUSH
    # the record is written only once the box runs the tree (finish() drops the marker), never on a failed push
    assert '[[ -f "$BR_LANDED" ]]' in PUSH and ': > "$BR_LANDED"' in PUSH


def test_dev_push_skips_the_guard_for_its_own_child_and_for_dev_ship():
    assert '-z "${BR_PREPARED:-}" && -z "${BR_SKIP:-}"' in PUSH


def test_ship_dev_guards_the_sync_only_status_and_restore_are_untouched():
    assert '"$MODE" == sync && -z "${BR_PREPARED:-}" && -z "${BR_SKIP:-}"' in SHIP
    guard = SHIP.index("br_prepare framework")
    # the status and restore branches exit before the guard is reached
    assert SHIP.index('if [[ "$MODE" == "status" ]]') < guard
    assert SHIP.index('if [[ "$MODE" == "restore" ]]') < guard
    assert 'bash "$ROOT/scripts/ship_dev.sh" "$@"' in SHIP and 'br_commit framework "$_orig_fw"' in SHIP


def test_a_missing_helper_warns_loudly_instead_of_blocking_the_deploy():
    MAIN = (SCRIPTS / "box_record_main.sh").read_text()
    for src in (PUSH, SHIP):
        assert "br_main_load" in src
    assert MAIN.count("additive deploy guard NOT run") >= 2


def test_both_deploy_paths_load_the_guard_from_main_never_from_the_tree():
    # No path built from the deployer's own tree or the checkout's working files may name the guard.
    for src in (PUSH, SHIP):
        assert "box_record_main.sh" in src
        assert "scripts/box_record.sh" not in src.replace("(the widgets root repo's scripts/box_record.sh)", "")
        assert "BR_SH" not in src


def _git(d, *a, env=None):
    return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", **(env or {})}).stdout.strip()


def test_the_guard_comes_from_remote_main_even_when_the_roots_branch_lacks_it(tmp_path):
    """A root checkout on a branch cut before the guard landed has no scripts/box_record.sh (or an old one):
    the loaded guard is still remote main's."""
    remote, seed, root = tmp_path / "remote.git", tmp_path / "seed", tmp_path / "root"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    seed.mkdir(); _git(seed, "init", "-q", "-b", "main")
    (seed / "README").write_text("base\n"); _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "base")
    _git(seed, "remote", "add", "origin", str(remote)); _git(seed, "push", "-q", "origin", "main")
    _git(tmp_path, "clone", "-q", str(remote), str(root))
    _git(root, "checkout", "-q", "-b", "old-branch")          # cut BEFORE the guard landed: no box_record.sh here
    # the guard lands on main afterwards (pushed from the seed clone); the root's own main ref is stale
    (seed / "scripts").mkdir(); (seed / "scripts" / "box_record.sh").write_text('br_init() { echo "MAIN_GUARD_LOADED $1"; }\n')
    _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "guard"); _git(seed, "push", "-q", "origin", "main")
    assert not (root / "scripts" / "box_record.sh").exists()
    r = subprocess.run(["bash", "-c", f'source "{SCRIPTS}/box_record_main.sh" && br_main_load && br_init box1'],
                       capture_output=True, text=True, env={**os.environ, "FSR_ALL_WIDGETS": str(root), "GIT_CONFIG_GLOBAL": os.devnull,
                                                           "BOX_RECORD_SH": ""})
    assert r.returncode == 0, r.stderr
    assert "MAIN_GUARD_LOADED box1" in r.stdout
    assert "from origin/main" in r.stdout
    assert not (root / "scripts" / "box_record.sh").exists()   # the checkout was not touched


def test_a_root_whose_main_has_no_guard_warns_and_returns_1(tmp_path):
    remote, root = tmp_path / "remote.git", tmp_path / "root"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    seed = tmp_path / "seed"; seed.mkdir(); _git(seed, "init", "-q", "-b", "main")
    (seed / "README").write_text("x\n"); _git(seed, "add", "-A"); _git(seed, "commit", "-qm", "base")
    _git(seed, "remote", "add", "origin", str(remote)); _git(seed, "push", "-q", "origin", "main")
    _git(tmp_path, "clone", "-q", str(remote), str(root))
    r = subprocess.run(["bash", "-c", f'source "{SCRIPTS}/box_record_main.sh"; br_main_load; echo rc=$?'],
                       capture_output=True, text=True, env={**os.environ, "FSR_ALL_WIDGETS": str(root), "BOX_RECORD_SH": ""})
    assert "rc=1" in r.stdout and "additive deploy guard NOT run" in r.stderr
