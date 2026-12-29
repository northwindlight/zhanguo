"""Forward newline-delimited MCP requests to the current player's private turn."""
import json
import socket
import sys


def run(address, timeout=180):
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(request, dict) or 'id' not in request:
            continue
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as turn:
                turn.settimeout(timeout)
                turn.connect(address)
                turn.sendall(line)
                with turn.makefile('rb') as stream:
                    reply = stream.readline()
                if not reply:
                    raise ConnectionError('战国回合不可用')
        except OSError:
            reply = (json.dumps({
                'jsonrpc': '2.0', 'id': request['id'],
                'error': {'code': -32000, 'message': '战国回合连接已关闭或超时'},
            }) + '\n').encode('utf-8')
        sys.stdout.buffer.write(reply)
        sys.stdout.buffer.flush()


def stage(schema_file):
    """Advertise this request's tools without executing anything in the CLI.

    The host validates the entire model batch and submits it through LLMClient.
    """
    with open(schema_file, encoding='utf-8') as stream:
        tools = json.load(stream)
    allowed = {tool['name'] for tool in tools}
    for line in sys.stdin.buffer:
        request = json.loads(line)
        if 'id' not in request:
            continue
        method = request.get('method')
        params = request.get('params') or {}
        reply = {'jsonrpc': '2.0', 'id': request['id']}
        if method == 'initialize':
            reply['result'] = {'protocolVersion': params['protocolVersion'], 'capabilities': {'tools': {}},
                               'serverInfo': {'name': 'zhanguo_turn', 'version': '1.0'}}
        elif method == 'tools/list':
            reply['result'] = {'tools': tools}
        elif method == 'tools/call' and params.get('name') in allowed:
            reply['result'] = {'content': [{'type': 'text', 'text': '待战国校验并执行'}]}
        elif method == 'ping':
            reply['result'] = {}
        else:
            reply['error'] = {'code': -32601, 'message': '未开放的工具或方法'}
        print(json.dumps(reply), flush=True)


if __name__ == '__main__':
    if sys.argv[1] == '--stage':
        stage(sys.argv[2])
    elif sys.argv[1] == '--live':
        # A minister can be waiting for an entire monarch phase. The game owns the deadline.
        run(sys.argv[2], timeout=None)
    else:
        run(sys.argv[1])
