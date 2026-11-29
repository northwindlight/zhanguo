"""Diagnostic output for operators, separate from actions and saved game state."""
import traceback


def _credentials(config):
    if isinstance(config, dict):
        for key, value in config.items():
            if key in ('api_key', 'opencode_session') and isinstance(value, str) and value:
                yield value
            elif isinstance(value, (dict, list)):
                yield from _credentials(value)
    elif isinstance(config, list):
        for item in config:
            yield from _credentials(item)


def exception_info(exc, config, detail=None):
    message = str(exc)
    if detail is None:
        detail = ''.join(traceback.format_exception(exc))
    for secret in sorted(set(_credentials(config)), key=len, reverse=True):
        message = message.replace(secret, '[REDACTED]')
        detail = detail.replace(secret, '[REDACTED]')
    row = {'type': type(exc).__name__, 'message': message, 'detail': detail}
    status = getattr(exc, 'status_code', None)
    if type(status) is int:
        row['status'] = status
    return row


def format_fault(ui, row, names):
    actor = row.get('actor')
    location = ' · '.join(str(value) for value in
                        (names.get(actor, actor), row['action'], row.get('stage')) if value)
    kind = row['type']
    if 'status' in row:
        kind += f' (HTTP {row["status"]})'
    return ui.text('console.fault_detail', period=row['period'], location=location,
                   kind=kind, error=row['message'], detail=row['detail'])
