"""External diplomat calls use the national seat's CLI session and MCP transport."""
from hashlib import sha256
import json
from time import monotonic
from uuid import uuid4

from clients.external_agent import ExternalAgentClient
from clients.external_agent_cli import executable_path
from clients.provider import EndpointError


class ExternalDiplomatAgent(ExternalAgentClient):
    def __init__(self, cfg, *, record=None):
        super().__init__(cfg, record=record)
        settings = {key: self.cfg.get(key) for key in
                    ('agent', 'model', 'agent_executable', 'reasoning_effort', 'max_steps', 'private_persona')}
        # Older provider transcripts may contain national plans from regular activity.
        settings['court_policy_visibility'] = 1
        self.settings_key = sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()

    def request(self, period, instruction, context, actions, submit):
        turn = (period, 0, self.settings_key)
        if self._saved_turn is not None:
            self._resume_checkpoint(turn, allow_gap=True)
        if self._next_turn is not None and not (
                self._next_turn[0] <= period and self._next_turn[1:] == turn[1:]):
            self._reset_conversation()
        if self._workspace is None:
            self._open_workspace(uuid4())
        prompt = instruction + '\n\n' + json.dumps(context, ensure_ascii=False)
        exchanges = []
        started = monotonic()
        try:
            result = self._exchange(executable_path(self.cfg), prompt, lambda: actions, submit,
                                    exchanges=exchanges)
        except (OSError, RuntimeError, KeyboardInterrupt) as exc:
            self._reset_conversation()
            if isinstance(exc, (TimeoutError, KeyboardInterrupt)):
                raise
            raise EndpointError(f'{self.cfg["agent"]} CLI 纵横家调用失败') from exc
        self._conversation, checkpoint = self._checkpoint(result, self.settings_key)
        self._next_turn = turn if self._conversation else None
        usage = result.get('usage')
        usage = usage if isinstance(usage, dict) else {}
        response = result.get('response')
        response = response if isinstance(response, str) else ''
        self.history.append({
            'checkpoint': checkpoint, 'period': period, 'generation': 0,
            'agent': self.cfg['agent'], 'model': self.cfg['model'], 'conversation_id': self._conversation,
            'prompt': prompt, 'exchanges': exchanges, 'response': response, 'usage': usage,
        })
        cached = int(usage.get('cache_read_tokens') or 0)
        total = int(usage.get('input_tokens') or 0)
        stats = {'hit': cached, 'miss': max(0, total-cached),
                 'out_tokens': int(usage.get('output_tokens') or 0),
                 'usage_reported': bool(usage), 'stop_reason': 'stop', 'wall': monotonic()-started}
        return response, stats
