"""The gate that makes the quotas mean something under concurrency.

A quota is a COUNT followed, some lines later, by the write that would have
made the next COUNT larger. Counting in SQL rather than in memory fixes the
multi worker fan out and does nothing at all about the gap between the two:
twenty concurrent publications all read 99 of 100, all pass, and 119 permanent
DOIs are minted on one shared credential against a ceiling of 100.

Nothing about that is visible from a single threaded test, which is why these
run real threads against the real database.
"""

import io
import threading

import pytest
from werkzeug.datastructures import FileStorage, MultiDict

from splent_io.splent_feature_spl_registry.gate import GateBusy, publishing_gate
from splent_io.splent_feature_spl_registry.services import (
    RegistryError,
    SplRegistryService,
)
from splent_framework.db import db

WORKERS = 8
CEILING = 3


def _upload(content: str, filename: str) -> MultiDict:
    data = MultiDict()
    data.add(
        "file",
        FileStorage(stream=io.BytesIO(content.encode("utf-8")), filename=filename),
    )
    return data


def test_the_gate_admits_one_holder_at_a_time(test_client):
    """Held on its own connection, so a second worker really does wait.

    The lock cannot live on the ORM session: ``Session.commit()`` returns that
    connection to the pool, and MySQL scopes GET_LOCK to a connection, so the
    gate would be released by whoever checked that connection out next.
    """
    app = test_client.application
    holding = threading.Event()
    let_go = threading.Event()
    failures = []

    def hold():
        try:
            with app.app_context():
                with publishing_gate(db.session, timeout_seconds=5):
                    holding.set()
                    let_go.wait(10)
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            failures.append(exc)
            holding.set()

    worker = threading.Thread(target=hold, daemon=True)
    worker.start()
    try:
        assert holding.wait(10), "the first worker never took the gate"
        assert failures == []
        with app.app_context():
            with pytest.raises(GateBusy):
                with publishing_gate(db.session, timeout_seconds=1):
                    raise AssertionError("two workers were inside the gate at once")
    finally:
        let_go.set()
        worker.join(10)

    assert failures == []


def test_the_gate_is_free_again_once_its_holder_leaves(test_client):
    app = test_client.application
    with app.app_context():
        with publishing_gate(db.session, timeout_seconds=5):
            pass
        with publishing_gate(db.session, timeout_seconds=5):
            pass


def test_concurrent_publications_never_overshoot_the_global_ceiling(
    test_client, owner, valid_uvl, uvlhub_accepts
):
    """The answer to "is the one shared key bounded under concurrency".

    Eight developers publishing at once against a ceiling of three. Without the
    gate every one of them reads the same zero, every one of them passes, and
    eight calls are made on a credential that was allowed three.
    """
    app = test_client.application
    app.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = CEILING
    app.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = WORKERS
    outcomes: list[str] = []
    lock = threading.Lock()

    def publish(index: int):
        name = f"race_{index}_spl"
        model = valid_uvl.replace("demo_spl", name)
        try:
            with app.app_context():
                SplRegistryService().publish_release(
                    name,
                    _upload(model, f"{name}.uvl"),
                    db.session.get(_user(), owner.id),
                )
            result = "published"
        except RegistryError as exc:
            result = exc.code
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            result = f"unexpected: {exc!r}"
        with lock:
            outcomes.append(result)

    try:
        threads = [
            threading.Thread(target=publish, args=(index,), daemon=True)
            for index in range(WORKERS)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        with app.app_context():
            spent = SplRegistryService().key_calls.count_recent(24)
    finally:
        app.config["SPL_REGISTRY_MAX_RELEASES_TOTAL"] = 100
        app.config["SPL_REGISTRY_MAX_SPLS_PER_USER"] = 0

    unexpected = [o for o in outcomes if o.startswith("unexpected")]
    assert unexpected == []
    assert len(outcomes) == WORKERS
    assert spent <= CEILING, f"the key was spent {spent} times against {CEILING}"
    assert outcomes.count("published") == spent
    assert set(outcomes) <= {"published", "quota_exceeded", "registry_busy"}


def _user():
    from splent_io.splent_feature_auth.models import User

    return User
