"""Publications that outlive the request that asked for them.

Minting a DOI is UVLHub waiting on Zenodo, and a new version is six Zenodo
calls in a row. That takes minutes on a slow day, which is longer than a
developer's HTTP client waits and longer than a web worker should be held. So a
client that asks for it (``Prefer: respond-async``) gets the reservation back at
once and the relay carries on here, in a thread of its own with an application
context of its own.

What happens to that thread if the worker dies under it, on a deploy or a
crash, is the case the release row was always written first for. The row stays
reserved, and once it has been reserved for longer than any call could take,
the registry goes and looks for the DOI on UVLHub. See
``SplRegistryService.reconcile``.

The thread is not a daemon. A worker that is shut down gracefully waits for it,
which is the one shutdown in which finishing is still possible.
"""

from __future__ import annotations

import logging
import threading

from flask import current_app

logger = logging.getLogger(__name__)


def start(target, *args) -> threading.Thread:
    """Run ``target(*args)`` in a thread with its own application context.

    Its own context means its own database session, so nothing loaded by the
    request that started it may be handed over: pass ids, not rows.
    """
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            try:
                target(*args)
            except Exception:  # noqa: BLE001 - nobody else is left to report it
                logger.exception("A background publication failed unexpectedly.")

    thread = threading.Thread(target=run, name="spl-registry-publish", daemon=False)
    thread.start()
    return thread
