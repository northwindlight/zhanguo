"""Compatibility entry point for existing Antigravity seats and saves."""
from clients.external_agent import ExternalAgentClient
from clients.external_agent import normalize as normalize_external
from engine.config import Field, Schema


SCHEMA = Schema({
    'agy_executable': Field((str,)),
    'agy_timeout': Field((int,), minimum=1),
    'model': Field((str,)),
    'max_steps': Field((int,), minimum=1),
})


def normalize(cfg, *, defaults=None, overrides=None, path='config', runtime=None):
    result = SCHEMA.normalize(cfg, defaults=defaults, overrides=overrides, path=path)
    result['agent'] = 'agy'
    result['agent_executable'] = result.get('agy_executable', 'agy')
    result['agent_timeout'] = result.get('agy_timeout', 300)
    return normalize_external(result, path=path)


normalize.fields = SCHEMA.fields


class AgyClient(ExternalAgentClient):
    kind = 'agy'
    version = 'agy/2'

    def __init__(self, cfg, *, record=None, services=None):
        super().__init__(normalize(cfg), record=record, services=services)
