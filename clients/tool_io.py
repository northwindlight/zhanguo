"""Decode model tool arguments without guessing the requested action."""
import json
import math
import re


FENCED_JSON = re.compile(r'```(?:json)?\s*\n(.*?)\n\s*```', re.IGNORECASE | re.DOTALL)
ARGUMENT_KEY = re.compile(r'(?P<name>[A-Za-z_]\w*)</arg_value:(?P<tag>[A-Fa-f0-9]+)><arg_key:(?P=tag)>(?P=name)')
TRAILING_COMMA = re.compile(r'"(?:[^"\\]|\\.)*"|(,)(?=\s*[}\]])', re.DOTALL)


def _finite(number):
    value = float(number)
    if not math.isfinite(value):
        raise ValueError('数字必须有限')
    return value


def _object(pairs):
    result = {}
    for key, value in pairs:
        decorated = ARGUMENT_KEY.fullmatch(key)
        if decorated:
            key = decorated['name']
        elif '</arg_value:' in key or '<arg_key:' in key:
            raise ValueError('参数名混入协议标记，请按工具表重发')
        if key in result:
            raise ValueError(f'参数 {key} 重复，请只提交一个值')
        result[key] = value
    return result


def _decode(text):
    # Match quoted strings before trailing commas, so prose is left byte-for-byte.
    text = TRAILING_COMMA.sub(lambda match: '' if match[1] else match[0], text)
    return json.loads(text, object_pairs_hook=_object, parse_constant=_finite, parse_float=_finite)


def tool_arguments(raw):
    """Accept a JSON object, with one optional formatting wrapper."""
    if raw is None or raw == '':
        return {}
    if isinstance(raw, dict):
        # SDKs that expose already-decoded objects still use the same checks.
        try:
            raw = json.dumps(raw, ensure_ascii=False, separators=(',', ':'))
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValueError('工具参数须为 JSON 对象') from exc
    if not isinstance(raw, str):
        raise ValueError('工具参数须为 JSON 对象')
    text = raw.lstrip('\ufeff').strip()
    wrapper = FENCED_JSON.fullmatch(text)
    try:
        value = _decode(wrapper[1] if wrapper else text)
        if isinstance(value, str) and wrapper is None:
            value = _decode(value)
    except json.JSONDecodeError as exc:
        raise ValueError('工具参数不是完整 JSON，请重发参数对象') from exc
    except RecursionError as exc:
        raise ValueError('工具参数嵌套过深') from exc
    if not isinstance(value, dict):
        raise ValueError('工具参数须为 JSON 对象')
    return value
