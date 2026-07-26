from splent_framework.blueprints.base_blueprint import create_blueprint
from splent_framework.services.service_locator import register_service

from splent_io.splent_feature_spl_registry.services import SplRegistryService

spl_registry_bp = create_blueprint(__name__)


def init_feature(app):
    register_service(app, "SplRegistryService", SplRegistryService)


def inject_context_vars(app):
    return {}
