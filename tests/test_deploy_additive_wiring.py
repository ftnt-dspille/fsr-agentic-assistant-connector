"""The working-tree deploy paths (dev-push, ship-dev sync) take the additive guard.

The merge itself is tested in the widgets root repo (fortisoar-widget-harness/tests/boxRecord.test.js, the
helper lives in scripts/box_record.sh there). Here: the wiring that makes every working-tree deploy go through
it, and that status / restore and dev-ship's own children do not."""
from __future__ import annotations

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
    for src in (PUSH, SHIP):
        assert "additive deploy guard NOT run" in src
