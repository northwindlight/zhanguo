"""Distribution-level tool layer: one table for every player-facing toolcall.

Modules expose a player API through a capability; this layer owns names, schemas,
argument adapters, ownership/groups, and the prose rendered for each call.
It never contains rule logic or domain state.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from engine.runtime import ModError, Tool

from . import army, bank, buildings, commands, diplomacy, economy, government, intelligence, manuals, nations, query, quote, territory, vision
from .aliases import CONTENT_ALIASES
from .arguments import DEFAULT_NORMALIZERS

OPTIONAL_TOOLS={
    'construction_queue':('queue_build','construction_queue','cancel_build_order'),
    'march_orders':('queue_orders','march_orders','cancel_orders'),
}


def _merge(target, source, label):
    for key, value in source.items():
        if key in target:
            raise ModError(f'tool 层 {label} 重复：{key}')
        target[key] = value


def _catalogs(runtime=None):
    directory = Path(__file__).with_name('locales')
    result = {}
    for language in ('zh-CN', 'en-US'):
        path = directory / f'{language}.json'
        if path.exists():
            result[language] = json.loads(path.read_text(encoding='utf-8'))
            if runtime is not None and not runtime.feature_enabled('march_orders'):
                key='tools.military.parameters.properties.action.description'
                if key in result[language]:result[language][key]=result[language][key].split('\nqueue_orders:',1)[0]
            if language=='en-US' and runtime is not None and not runtime.feature_enabled('construction_queue'):
                result[language]['tools.demolish.description']='Demolish an owned building from building_sites. In-progress work refunds 50%; completed buildings refund 0%. Remove castle levels from highest down. Losing the last town hall may eliminate the nation.'
            bank_unit=runtime.units.get(runtime.capabilities.get('economy:bank')) if runtime is not None else None
            if bank_unit:
                key='tools.economy.parameters.properties.action.description'
                if key in result[language]:
                    fee=getattr(getattr(bank_unit.mod,'policy',None),'report_fee','see current bank rules')
                    result[language][key]=result[language][key].replace('{report_fee}',str(fee))
            intel_unit=runtime.units.get(runtime.capabilities.get('native:intelligence')) if runtime is not None else None
            if intel_unit:
                key='tools.intelligence.parameters.properties.action.description'
                settings=intel_unit.mod.declaration.get('Intelligence',{})
                if key in result[language]:
                    result[language][key]=result[language][key].replace('{spy_fee}',str(settings.get('SpyFee','see current rules'))).replace('{spy_delay}',str(settings.get('SpyDelay','see current rules')))
    return result


class ToolLayer:
    def __init__(self, runtime, tools, receipts, captions, panels, catalogs, commands=None,
                 actions=()):
        self.runtime = runtime
        self._tools = tuple(tools)
        self._actions = tuple(actions)
        self._receipts = receipts
        self._captions = captions
        self._panels = panels
        self._catalogs = catalogs
        self._commands = dict(commands or {})

    def tools(self):
        return self._tools

    def actions(self):
        return self._actions

    def catalogs(self):
        return self._catalogs

    def extend(self, *, tools=(), actions=(), receipts=None, captions=None, panels=None, commands=None):
        merged_receipts = dict(self._receipts)
        merged_captions = dict(self._captions)
        merged_panels = dict(self._panels)
        merged_commands = dict(self._commands)
        _merge(merged_receipts, receipts or {}, '回执')
        _merge(merged_captions, captions or {}, '抬头')
        _merge(merged_panels, panels or {}, '面板')
        _merge(merged_commands, commands or {}, '命令')
        return ToolLayer(self.runtime, (*self._tools, *tools),
                         merged_receipts, merged_captions, merged_panels, self._catalogs,
                         merged_commands, (*self._actions, *actions))

    def _canonical(self, action):
        tool = self.runtime.tools.get(action) if isinstance(action, str) else None
        return tool.name if tool is not None else action

    def action_name(self, action, args):
        """Resolve the chosen umbrella action for presentation consumers."""
        canonical = self._canonical(action)
        if canonical=='query' and isinstance((args or {}).get('panel'),str):
            panel=args['panel']
            return self._canonical('view' if panel=='map' else panel)
        inner = (args or {}).get('action') if canonical in self._commands else None
        target = self._commands.get(canonical, {}).get(inner) if isinstance(inner, str) else None
        return self._canonical(target) if target else canonical

    def caption(self, action, args, actor, receipt, ctx):
        name = self.action_name(action, args)
        render = self._captions.get(name)
        if render is None:
            return None
        # Audit arguments preserve the player's spelling; captions use the same
        # declared content aliases as execution (e.g. equip -> equipment).
        args = dict(args or {})
        spec = next((spec for spec in (*self._actions, *self._tools) if spec.name == name), None)
        for key in spec.content_parameters if spec is not None else ():
            if key in args:
                try:args[key] = self.runtime.content.resolve(args[key])
                except ValueError:pass  # Failed calls still show the original input.
        try:
            return render(args, actor, receipt or {}, ctx)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            return None

    def receipt(self, action, args, receipt, actor, ctx):
        render = self._receipts.get(self.action_name(action, args))
        if render is None:
            return None
        try:
            return render(args or {}, receipt or {}, actor, ctx)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            return None

    def panel(self, panel, data, args, actor, ctx):
        render = self._panels.get(panel)
        if render is None:
            return None
        try:
            return render(data, args or {}, actor, ctx)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            return None


def build(runtime):
    runtime.content.register_aliases('native:tools', CONTENT_ALIASES)
    tools, receipts, captions, panels = [], {}, {}, {}
    disabled={name for key,names in OPTIONAL_TOOLS.items() if not runtime.feature_enabled(key) for name in names}
    for module in (nations, government, army, territory, vision, buildings, economy, bank, diplomacy, intelligence, manuals, quote):
        for spec in module.tools(runtime):
            if spec.owner in runtime.capabilities and spec.name not in disabled:
                tools.append(replace(spec, normalizers={**DEFAULT_NORMALIZERS, **spec.normalizers}))
        _merge(receipts, module.RECEIPTS, '回执')
        _merge(captions, module.CAPTIONS, '抬头')
        _merge(panels, module.PANELS, '面板')
    if 'native:diplomats' in runtime.capabilities:
        from mods.dlc.diplomats import office, presentation
        if runtime.dlc_enabled('franchise'):
            from mods.dlc.franchise import mod as office
            _merge(panels, presentation.INDUSTRY_PANELS, '面板')
        tools.extend(office.tools(runtime))
        _merge(captions, presentation.CAPTIONS, '抬头')
        _merge(receipts, presentation.RECEIPTS, '回执')
        _merge(panels, presentation.PANELS, '面板')
    if 'native:query' in runtime.capabilities:
        tools.append(query.build(runtime, [tool for tool in tools if isinstance(tool, Tool)]))
    tools, actions, command_map = commands.wrap(runtime, tools)
    return ToolLayer(runtime, tools, receipts, captions, panels, _catalogs(runtime), command_map, actions)
