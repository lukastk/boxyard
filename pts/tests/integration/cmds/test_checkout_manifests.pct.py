# ---
# jupyter:
#   kernelspec:
#     display_name: Python 3
#     language: python
#     name: python3
# ---

# %% [markdown]
# # Checkout manifests: where every machine has each box
#
# Each machine publishes `{store_path}/machines/{machine_name}.json` after every
# command that changes a placement and on every `sync-missing-meta` pass.
# `sync-missing-meta` fetches the other machines' manifests, and
# `boxyard list -o json` reports `checked_out_on` and `checkouts` for every box.

# %%
#|default_exp integration.cmds.test_checkout_manifests

# %%
#|hide
from nblite import nbl_export, show_doc; nbl_export();

# %%
#|export
import asyncio
import json
import shutil
import subprocess
import threading
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import tomli_w
from typer.testing import CliRunner

import boxyard._checkout_manifest as cm
from boxyard._checkout import PlacementState, set_box_placement
from boxyard._cli.app import app
from boxyard._models import BoxMeta, get_boxyard_meta
from boxyard.cmds import (
    claim_box,
    delete_box,
    exclude_box,
    include_box,
    new_box,
    relocate_box,
    rename_box,
    run_doctor,
    sync_box,
    sync_missing_boxmetas,
)
from boxyard.config import get_config

from tests.integration.conftest import create_boxyards

A = "test-machine-1"
B = "test-machine-2"


def run(coro):
    return asyncio.run(coro)


def _edit_config(path, edit):
    dump = tomllib.loads(path.read_text())
    edit(dump)
    path.write_text(tomli_w.dumps(dump))


@pytest.fixture
def two():
    """Machines A and B on one remote. A has a second checkout root, `alt`."""
    sl, remote, [(ca, pa, da), (cb, pb, db)] = create_boxyards(num_boxyards=2)
    alt = da.parent / "alt-boxes"
    _edit_config(pa, lambda d: d.setdefault("checkout_roots", {}).update(
        {"alt": {"path": str(alt)}}
    ))
    yield SimpleNamespace(
        sl=sl, remote=remote / "boxyard", pa=pa, pb=pb, da=da, db=db, alt=alt,
    )
    for path in (remote, da.parent, db.parent):
        shutil.rmtree(path)


def _new_on_a(two, name="shared", claim=False):
    """A box made, included and synced on A, and known to B."""
    index_name = new_box(
        config_path=two.pa, box_name=name, storage_location=two.sl, claim=claim
    )
    run(sync_box(config_path=two.pa, box_index_name=index_name))
    run(sync_missing_boxmetas(config_path=two.pb))
    return index_name


def _list(config_path):
    result = CliRunner().invoke(
        app, ["--config", str(config_path), "list", "-o", "json"]
    )
    assert result.exit_code == 0, result.output
    # A record carries no index name; its local path ends in one.
    return {
        Path(record["local_path"]).name: record
        for record in json.loads(result.stdout)
    }


def _by_id(config_path, box_id):
    matches = [r for n, r in _list(config_path).items() if _box_id(n) == box_id]
    assert len(matches) == 1, matches
    return matches[0]


def _remote_manifest(two, machine):
    path = two.remote / "machines" / f"{machine}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _box_id(index_name):
    return BoxMeta.extract_box_id(index_name)

# %% [markdown]
# ## Include on A, read on B

# %%
#|export
@pytest.mark.integration
def test_a_checkout_on_a_shows_on_b_after_one_pass(two):
    index_name = _new_on_a(two)
    box_id = _box_id(index_name)
    a_path = str(get_config(two.pa).user_boxes_path / index_name)

    record = _by_id(two.pb, box_id)
    assert record["checked_out_on"] == [A]
    [entry] = record["checkouts"]
    assert entry["machine"] == A
    assert entry["local_path"] == a_path
    assert entry["checkout_root"] == "default"
    assert entry["state"] == "included"
    assert entry["root_available"] is True
    datetime.fromisoformat(entry["published_at_utc"].replace("Z", "+00:00"))

    manifest = _remote_manifest(two, A)
    assert manifest["schema_version"] == 1
    assert manifest["machine_name"] == A
    assert [b["box_id"] for b in manifest["boxes"]] == [box_id]

    # B includes it too: B's own entry is live, before any pass anywhere.
    run(include_box(config_path=two.pb, box_index_name=index_name))
    record = _by_id(two.pb, box_id)
    assert record["checked_out_on"] == [A, B]
    own = next(c for c in record["checkouts"] if c["machine"] == B)
    assert own["published_at_utc"] is None
    assert own["local_path"] == str(get_config(two.pb).user_boxes_path / index_name)

    # ...and A sees B after one pass on A.
    run(sync_missing_boxmetas(config_path=two.pa))
    assert _by_id(two.pa, box_id)["checked_out_on"] == [A, B]

# %% [markdown]
# ## Changes on A reach B after one pass on B

# %%
#|export
@pytest.mark.integration
def test_exclude_on_a_reaches_b(two):
    index_name = _new_on_a(two)
    run(exclude_box(config_path=two.pa, box_index_name=index_name))
    run(sync_missing_boxmetas(config_path=two.pb))
    record = _by_id(two.pb, _box_id(index_name))
    assert record["checked_out_on"] == []
    assert record["checkouts"] == []


@pytest.mark.integration
def test_relocate_on_a_reaches_b(two):
    index_name = _new_on_a(two)
    relocate_box(config_path=two.pa, box_index_name=index_name, destination_root="alt")
    run(sync_missing_boxmetas(config_path=two.pb))
    [entry] = _by_id(two.pb, _box_id(index_name))["checkouts"]
    assert entry["checkout_root"] == "alt"
    assert entry["local_path"] == str(two.alt / index_name)


@pytest.mark.integration
def test_rename_on_a_reaches_b(two):
    index_name = _new_on_a(two)
    renamed = run(rename_box(
        config_path=two.pa, box_index_name=index_name, new_name="renamed"
    ))
    run(sync_missing_boxmetas(config_path=two.pb))
    record = _list(two.pb)[renamed]  # B adopted the new name in the same pass
    [entry] = record["checkouts"]
    assert entry["local_path"] == str(get_config(two.pa).user_boxes_path / renamed)
    assert [b["index_name"] for b in _remote_manifest(two, A)["boxes"]] == [renamed]


@pytest.mark.integration
def test_delete_on_a_reaches_b(two):
    keep = _new_on_a(two, name="keep")
    doomed = _new_on_a(two, name="doomed")
    run(delete_box(config_path=two.pa, box_index_name=doomed))
    assert [b["index_name"] for b in _remote_manifest(two, A)["boxes"]] == [keep]
    run(sync_missing_boxmetas(config_path=two.pb))
    listed = _list(two.pb)
    assert doomed not in listed  # dropped by the same pass: no files here
    assert listed[keep]["checked_out_on"] == [A]

# %% [markdown]
# ## No write ownership needed

# %%
#|export
@pytest.mark.integration
def test_a_box_owned_by_b_appears_in_as_manifest(two):
    index_name = new_box(
        config_path=two.pb, box_name="bs-box", storage_location=two.sl, claim=True
    )
    run(sync_box(config_path=two.pb, box_index_name=index_name))
    run(sync_missing_boxmetas(config_path=two.pa))
    assert BoxMeta.load(get_config(two.pa), two.sl, index_name).write_owner == B

    run(include_box(config_path=two.pa, box_index_name=index_name))

    assert [b["box_id"] for b in _remote_manifest(two, A)["boxes"]] == [_box_id(index_name)]
    run(sync_missing_boxmetas(config_path=two.pb))
    assert _by_id(two.pb, _box_id(index_name))["checked_out_on"] == [A, B]

# %% [markdown]
# ## A failed publish: the command succeeds, warns, doctor reports, a pass repairs

# %%
#|export
def _failing_uploads(monkeypatch):
    real = cm._rclone

    def fake(config, *args):
        if args and args[0] == "copyto":
            return subprocess.CompletedProcess(
                ["rclone", *args], 1, "", "Failed to copy: connection refused"
            )
        return real(config, *args)

    monkeypatch.setattr(cm, "_rclone", fake)


@pytest.mark.integration
def test_a_failed_publish_warns_and_is_repaired_by_the_next_pass(two, monkeypatch, capsys):
    index_name = _new_on_a(two)
    run(exclude_box(config_path=two.pa, box_index_name=index_name))
    capsys.readouterr()

    _failing_uploads(monkeypatch)
    run(include_box(config_path=two.pa, box_index_name=index_name))  # does not raise
    err = capsys.readouterr().err
    assert "WARNING" in err and f"'{two.sl}'" in err and "connection refused" in err
    config_a = get_config(two.pa)
    assert BoxMeta.load(config_a, two.sl, index_name).check_included(config_a)
    assert _remote_manifest(two, A)["boxes"] == []

    report = run(run_doctor(config_path=two.pa, check_remote=False))
    [finding] = report["checks"]["checkout-manifest"]["findings"]
    assert "sync-missing-meta" in finding["hint"]

    # Still failing: the pass warns but completes its catalog work.
    run(sync_missing_boxmetas(config_path=two.pa))
    assert "connection refused" in capsys.readouterr().err

    monkeypatch.undo()
    run(sync_missing_boxmetas(config_path=two.pa))
    assert [b["box_id"] for b in _remote_manifest(two, A)["boxes"]] == [_box_id(index_name)]
    report = run(run_doctor(config_path=two.pa, check_remote=False))
    assert report["checks"]["checkout-manifest"]["findings"] == []


@pytest.mark.integration
def test_a_lost_remote_manifest_is_replaced_by_the_next_pass(two):
    index_name = _new_on_a(two)
    (two.remote / "machines" / f"{A}.json").unlink()
    run(sync_missing_boxmetas(config_path=two.pa))
    assert [b["index_name"] for b in _remote_manifest(two, A)["boxes"]] == [index_name]

# %% [markdown]
# ## An unchanged pass does not upload

# %%
#|export
@pytest.mark.integration
def test_an_unchanged_pass_does_not_upload(two, monkeypatch):
    _new_on_a(two)
    run(sync_missing_boxmetas(config_path=two.pa))
    calls = []
    real = cm._rclone

    def counting(config, *args):
        calls.append(args[0])
        return real(config, *args)

    monkeypatch.setattr(cm, "_rclone", counting)
    before = _remote_manifest(two, A)
    run(sync_missing_boxmetas(config_path=two.pa))
    assert "copyto" not in calls
    assert calls.count("sync") == 1  # the fetch
    assert _remote_manifest(two, A) == before

# %% [markdown]
# ## Concurrent publishes never leave an older snapshot

# %%
#|export
@pytest.mark.integration
def test_concurrent_publishes_leave_the_newest_snapshot(two, monkeypatch):
    first = _new_on_a(two, name="first")
    second = _new_on_a(two, name="second")
    config = get_config(two.pa)
    real_upload = cm._upload_manifest
    upload_started = threading.Event()
    release_first = threading.Event()
    uploads = []

    def slow_upload(config, sl, manifest):
        uploads.append([b.index_name for b in manifest.boxes])
        if len(uploads) == 1:
            upload_started.set()
            assert release_first.wait(30)
        real_upload(config, sl, manifest)

    monkeypatch.setattr(cm, "_upload_manifest", slow_upload)
    # The first publish snapshots both boxes, then stalls mid-upload.
    set_box_placement(config, BoxMeta.load(config, two.sl, second), "default", PlacementState.EXCLUDED)
    (config.user_boxes_path / second).rename(two.da.parent / "parked")
    older = threading.Thread(target=cm.publish_checkout_manifests, args=(config,))
    older.start()
    assert upload_started.wait(30)

    # Meanwhile the placement changes again and a second publish starts.
    (two.da.parent / "parked").rename(config.user_boxes_path / second)
    set_box_placement(config, BoxMeta.load(config, two.sl, second), "default", PlacementState.INCLUDED)
    newer = threading.Thread(target=cm.publish_checkout_manifests, args=(config,))
    newer.start()
    newer.join(0.5)
    assert newer.is_alive(), "the second publish must wait for the first"

    release_first.set()
    older.join(30)
    newer.join(30)
    # Entries are ordered by box id, whose random half orders the two either way.
    assert [sorted(u) for u in uploads] == [[first], sorted([first, second])]
    assert sorted(b["index_name"] for b in _remote_manifest(two, A)["boxes"]) == sorted([first, second])

# %% [markdown]
# ## A guarded root that is not mounted

# %%
#|export
@pytest.mark.integration
def test_an_unmounted_guarded_root_is_listed_unavailable(two):
    index_name = _new_on_a(two)
    mount = two.db.parent / "not-mounted"
    _edit_config(two.pb, lambda d: d.setdefault("checkout_roots", {}).update({
        "external": {
            "path": str(mount / "boxes"),
            "mount_target": str(mount),
            "filesystem_uuid": "0000-0000",
        }
    }))
    config_b = get_config(two.pb)
    set_box_placement(config_b, BoxMeta.load(config_b, two.sl, index_name), "external", PlacementState.INCLUDED)
    run(sync_missing_boxmetas(config_path=two.pb))  # publishes B's manifest

    [entry] = _remote_manifest(two, B)["boxes"]
    assert entry["checkout_root"] == "external"
    assert entry["root_available"] is False
    assert entry["local_path"] == str(mount / "boxes" / index_name)

    run(sync_missing_boxmetas(config_path=two.pa))
    record = _by_id(two.pa, _box_id(index_name))
    assert record["checked_out_on"] == [A, B]
    b_entry = next(c for c in record["checkouts"] if c["machine"] == B)
    assert b_entry["root_available"] is False
    own = next(c for c in _by_id(two.pb, _box_id(index_name))["checkouts"] if c["machine"] == B)
    assert own["root_available"] is False

# %% [markdown]
# ## What a reader ignores

# %%
#|export
def _plant_manifest(two, machine, boxes):
    path = two.remote / "machines" / f"{machine}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": 1,
        "machine_name": machine,
        "published_at_utc": datetime.now(timezone.utc).isoformat(),
        "boxes": boxes,
    }))


def _entry(index_name, path="/elsewhere"):
    return {
        "box_id": _box_id(index_name), "index_name": index_name,
        "checkout_root": "default", "local_path": f"{path}/{index_name}",
        "state": "included", "root_available": True,
    }


@pytest.mark.integration
def test_unknown_machines_and_unknown_box_ids_are_ignored(two):
    index_name = _new_on_a(two)
    _edit_config(two.pb, lambda d: d.update(
        {"known_machines": [A, B, "test-machine-3"]}
    ))
    _plant_manifest(two, "retired", [_entry(index_name)])
    _plant_manifest(two, "test-machine-3", [
        _entry(index_name), _entry("20200101_zzzzzz__deleted-box"),
    ])
    run(sync_missing_boxmetas(config_path=two.pb))

    listed = _list(two.pb)
    assert listed[index_name]["checked_out_on"] == [A, "test-machine-3"]
    assert not any(_box_id(n) == "20200101_zzzzzz" for n in listed)

    report = run(run_doctor(config_path=two.pb, check_remote=False))
    [finding] = report["checks"]["checkout-manifest"]["findings"]
    assert finding["machine"] == "retired"
    assert "rclone deletefile" in finding["hint"]

    # Removing it by hand on the remote clears it everywhere on the next pass.
    (two.remote / "machines" / "retired.json").unlink()
    run(sync_missing_boxmetas(config_path=two.pb))
    report = run(run_doctor(config_path=two.pb, check_remote=False))
    assert report["checks"]["checkout-manifest"]["findings"] == []


@pytest.mark.integration
def test_a_malformed_manifest_is_skipped_with_a_warning(two):
    index_name = _new_on_a(two)
    path = two.remote / "machines" / "test-machine-3.json"
    path.write_text("{not json")
    run(sync_missing_boxmetas(config_path=two.pb))
    result = CliRunner().invoke(app, ["--config", str(two.pb), "list", "-o", "json"])
    assert result.exit_code == 0
    assert "test-machine-3.json" in result.stderr
    records = json.loads(result.stdout)
    assert [r["checked_out_on"] for r in records if r["local_path"].endswith(index_name)] == [[A]]

# %% [markdown]
# ## This machine's entry is live

# %%
#|export
@pytest.mark.integration
def test_own_entry_reflects_a_change_before_any_pass(two, monkeypatch):
    index_name = _new_on_a(two)
    # Even with publishing broken, the local view follows the placement.
    _failing_uploads(monkeypatch)
    run(exclude_box(config_path=two.pa, box_index_name=index_name))
    assert _by_id(two.pa, _box_id(index_name))["checked_out_on"] == []
    run(include_box(config_path=two.pa, box_index_name=index_name))
    assert _by_id(two.pa, _box_id(index_name))["checked_out_on"] == [A]

# %% [markdown]
# ## No machine name: nothing published, nothing breaks

# %%
#|export
@pytest.mark.integration
def test_no_machine_name_publishes_nothing(two, monkeypatch):
    monkeypatch.delenv("BOXYARD_MACHINE_NAME", raising=False)
    _edit_config(two.pa, lambda d: d.pop("machine_name"))
    index_name = new_box(
        config_path=two.pa, box_name="anon", storage_location=two.sl, claim=False
    )
    run(sync_box(config_path=two.pa, box_index_name=index_name))
    run(exclude_box(config_path=two.pa, box_index_name=index_name))
    run(include_box(config_path=two.pa, box_index_name=index_name))
    run(sync_missing_boxmetas(config_path=two.pa))
    assert not (two.remote / "machines").exists()
    assert (get_config(two.pa).machine_manifests_path / two.sl).is_dir()  # still fetched
    record = _list(two.pa)[index_name]
    assert record["checked_out_on"] == []
    report = run(run_doctor(config_path=two.pa, check_remote=False))
    assert report["checks"]["checkout-manifest"]["findings"] == []
