"""Every generated playbook owns its collection.

A push replaces the whole collection it names, so runners that shared the
default collection deleted each other (and the auto-triage trigger) on every
save. The compiled collection uuids must differ per runner and per module."""
import ops_autonomy
import ops_hunts
import ops_scheduling


def _coll(compiled):
    assert compiled["ok"], compiled["errors"]
    d = compiled["workflow_json"]["data"][0]
    return d["uuid"], [w["uuid"] for w in d["workflows"]]


def test_generated_playbooks_do_not_share_a_collection():
    got = [
        _coll(ops_hunts._compile_hunt_runner("EDR endpoint sweep", "c")),
        _coll(ops_hunts._compile_hunt_runner("Other hunt", "c")),
        _coll(ops_scheduling._compile_runner_playbook("daily", "i", "p", "c")),
        _coll(ops_scheduling._compile_shift_runner_playbook("shift-digest", 8, "c")),
        _coll(ops_autonomy._compile_auto_triage_playbook("alerts", "c", ["High"], [], True)),
    ]
    colls = [c for c, _ in got]
    assert len(set(colls)) == len(colls), colls
