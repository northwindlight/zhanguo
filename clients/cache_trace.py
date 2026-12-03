"""Track serialized request structure without exposing private prompts in model usage."""
import json
from hashlib import blake2b
from itertools import takewhile
from secrets import token_bytes
from time import monotonic


def _json_value(value):
    if isinstance(value, bytes):
        return {'bytes': value.hex()}
    raise TypeError(f'Unserializable request field: {type(value).__name__}')


class CacheTrace:
    def __init__(self):
        self._key = token_bytes(32)
        self._previous = {}

    def _fingerprint(self, value):
        data = json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=_json_value).encode('utf-8')
        return blake2b(data, key=self._key, digest_size=16).hexdigest()

    def observe(self, mode, config, body, message_key):
        now = monotonic()
        fields = {name: value for name, value in body.items()
                  if name not in (message_key, 'stream', 'stream_options', 'max_tokens', 'max_output_tokens')}
        route = config.get('base_url'), config.get('provider'), config.get('opencode_session'), message_key
        header = self._fingerprint([route, fields])
        messages = tuple(self._fingerprint(message) for message in body[message_key])
        previous = self._previous.get(mode)
        self._previous[mode] = (now, header, messages)
        same_header = header == previous[1] if previous else None
        matched = sum(1 for _ in takewhile(lambda pair: pair[0] == pair[1],
                                          zip(messages, previous[2]))) if same_header else 0
        return {
            'mode': mode,
            'fingerprint': self._fingerprint([header, messages]),
            'same_header': same_header,
            'common_messages': matched if previous else None,
            'messages': len(messages),
            'previous_messages': len(previous[2]) if previous else None,
            'seconds_since_previous': round(now - previous[0], 3) if previous else None,
        }
