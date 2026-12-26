"""Native parliament expansion. Only selected games replace the government API."""


def install(distribution):
    members = distribution['Members']
    members[members.index('government/mod.toml')] = '../experimental/government.toml'
    distribution['Tools']['Entry'] = 'mods.experimental.tools:build'
    distribution['ClientFactories']['llm']['Entry'] = 'mods.experimental.client:ParliamentClient'
    distribution['Session'].setdefault('Services', {})['council'] = {
        'Clients': ['llm', 'rule'],
        'Configuration': 'mods.experimental.config:normalize',
        'Entry': 'mods.experimental.council:CouncilService',
        'Services': {'government': {'Capability': 'native:government', 'Methods': ['enroll', 'decide', 'replace']}},
    }
