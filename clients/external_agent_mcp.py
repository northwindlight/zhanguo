"""Forward newline-delimited MCP requests to the current player's private turn."""
import json
import socket
import sys


def run(address):
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(request, dict) or 'id' not in request:
            continue
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as turn:
                turn.settimeout(180)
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


if __name__ == '__main__':
    run(sys.argv[1])
