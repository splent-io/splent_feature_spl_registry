"""The public page reads the line's feature model from the marketplace index.

The marketplace feature fetches that index over the network, so every test at
this level answers it from a fixture instead: by default an index that knows
no line at all, and the tests about the model swap in one that does, or take
the service away to show the page still works without it.
"""

import pytest

from splent_framework.services.service_locator import (
    get_all_services,
    register_service,
)

EMPTY_INDEX = {"schema": 1, "features": [], "spls": [], "collisions": []}


class FixtureMarketplace:
    """Stands in for the marketplace feature's service."""

    index_document = EMPTY_INDEX

    def index(self):
        return self.index_document


@pytest.fixture(autouse=True)
def offline_marketplace(test_app):
    """Swap the marketplace service for the fixture, and put it back after."""
    services = test_app.splent_services
    before = dict(get_all_services(test_app))
    FixtureMarketplace.index_document = EMPTY_INDEX
    register_service(test_app, "MarketplaceService", FixtureMarketplace)
    yield FixtureMarketplace
    services.clear()
    services.update(before)
