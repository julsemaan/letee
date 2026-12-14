"""One SSH control stream per cockpit and resolved master, leased by relays."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from uuid import uuid4

from .paste_paths import KEY_RE, private_directory

_LIMIT = 65536
_MAX_PENDING = 32


def _encode(frame: dict) -> bytes:
    try:
        data = json.dumps({**frame, 'v': 1}, separators=(',', ':'), allow_nan=False).encode() + b'\n'
    except (TypeError, RecursionError) as exc:
        raise ValueError('Invalid control message') from exc
    if len(data) > _LIMIT:
        raise ValueError('Oversized control message')
    return data


def _decode(data: bytes) -> dict:
    if not data:
        raise OSError('Control channel closed')
    if len(data) > _LIMIT or not data.endswith(b'\n'):
        raise ValueError('Invalid control frame')
    try:
        frame = json.loads(data)
    except RecursionError as exc:
        raise ValueError('Invalid control message') from exc
    if not isinstance(frame, dict) or frame.get('v') != 1:
        raise ValueError('Invalid control version')
    return frame


def _identity(message: dict) -> tuple[str, str]:
    if not isinstance(message, dict) or not isinstance(message.get('op'), str) or not message['op']:
        raise ValueError('Invalid control operation')
    for field in ('attachment', 'launch'):
        if not isinstance(message.get(field), str) or not KEY_RE.fullmatch(message[field]):
            raise ValueError('Invalid control identity')
    return message['attachment'], message['launch']


def serve() -> int:
    """Remote end of warm-control. Drain accepted work before releasing ownership."""
    from . import warm_remote

    output = threading.Lock()
    slots = threading.BoundedSemaphore(_MAX_PENDING)

    def dispatch(header, message):
        try:
            try:
                result = warm_remote.handle(message)
                data = _encode({**header, 'result': result})
            except Exception:
                # Neither exception strings nor request payloads belong in errors.
                data = _encode({**header, 'result': None})
            with output:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
        finally:
            slots.release()

    try:
        with ThreadPoolExecutor(max_workers=_MAX_PENDING) as pool:
            while line := sys.stdin.buffer.readline(_LIMIT + 1):
                frame = _decode(line)
                message = frame.get('message')
                attachment, launch = _identity(message)
                key = frame.get('id')
                if not isinstance(key, str) or not KEY_RE.fullmatch(key):
                    return 1
                slots.acquire()
                pool.submit(dispatch, {'id': key, 'attachment': attachment, 'launch': launch}, message)
        return 0
    except (ValueError, OSError):
        return 1
    finally:
        warm_remote.close()


def _path(scope: str, master: str) -> Path:
    root = private_directory(Path(f'/tmp/letee-control-{os.getuid()}'))
    return root / hashlib.sha256(json.dumps([scope, master]).encode()).hexdigest()[:32]


def _start(path: Path, host: str, master: str) -> None:
    from . import sessions

    command = sessions.ssh_command('-T', '-o', 'BatchMode=yes', '-S', master, '--', host,
                                   'exec ' + sessions.remote_letee_command('warm-control'),
                                   persistent_ssh=True, interactive=True)
    with socket.socket(socket.AF_UNIX) as listener:
        path.unlink(missing_ok=True)
        listener.bind(str(path))
        listener.listen()
        fd = listener.fileno()
        process = subprocess.Popen(
            [sys.executable, '-m', 'letee.broker', str(fd), *command], pass_fds=(fd,),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        threading.Thread(target=process.wait, daemon=True).start()


def _exchange(client: socket.socket, data: bytes) -> dict:
    client.sendall(data)
    with client.makefile('rb') as stream:
        reply = _decode(stream.readline(_LIMIT + 1))
    if not isinstance(reply.get('result'), dict):
        raise OSError('Control request failed')
    return reply['result']


@contextmanager
def lease(scope: str, host: str, master: str, attachment: str):
    """Keep the broker alive until the relay closes this socket or dies."""
    message = {'op': 'lease', 'attachment': attachment, 'launch': attachment}
    _identity(message)
    path = _path(scope, master)
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        # Serialize cold starts only. The listening fd is live before spawning.
        lock = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                client.connect(str(path))
            except (FileNotFoundError, ConnectionRefusedError):
                _start(path, host, master)
                client.connect(str(path))
        finally:
            os.close(lock)
        _exchange(client, _encode({'message': message}))
        yield client


def request(scope: str, host: str, master: str, message: dict, timeout: float = 5) -> dict:
    """Send one operation for a live lease. Never restart or replay on failure."""
    _identity(message)
    if message['op'] == 'lease':
        raise ValueError('Reserved operation')
    data = _encode({'message': message})
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(timeout)
        client.connect(str(_path(scope, master)))
        return _exchange(client, data)


class _Broker:
    def __init__(self, ssh):
        self.ssh = ssh
        self.leases = set()
        self.pending = {}
        self.clients = 0
        self.done = asyncio.Event()
        self.idle = asyncio.get_running_loop().call_later(5, self.done.set)

    async def replies(self):
        try:
            while line := await self.ssh.stdout.readline():
                reply = _decode(line)
                attachment, launch, future = self.pending[reply['id']]
                if (reply.get('attachment'), reply.get('launch')) != (attachment, launch):
                    return
                del self.pending[reply['id']]
                future.set_result(reply.get('result'))
        finally:
            self.done.set()
            for _, _, future in self.pending.values():
                future.cancel()

    async def forward(self, message):
        # Lease cleanup must still get through when ordinary requests fill the queue.
        if len(self.pending) >= _MAX_PENDING and message['op'] != 'drop':
            raise OSError('Control channel busy')
        key = uuid4().hex
        data = _encode({'id': key, 'message': message})
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = (*_identity(message), future)
        self.ssh.stdin.write(data)
        try:
            return await asyncio.wait_for(future, 15)
        except TimeoutError:
            self.done.set()
            raise

    async def client(self, reader, writer):
        self.idle.cancel()
        self.clients += 1
        try:
            if self.clients > 256:
                return
            frame = _decode(await asyncio.wait_for(reader.readline(), 5))
            message = frame.get('message')
            attachment, _ = _identity(message)
            if message['op'] == 'lease':
                if attachment in self.leases:
                    return
                self.leases.add(attachment)
                try:
                    writer.write(_encode({'result': {}}))
                    await reader.read(1)
                finally:
                    self.leases.remove(attachment)
                    if not self.done.is_set():
                        # No late publication after drop, even if a caller timed out.
                        outstanding = [f for a, _, f in self.pending.values() if a == attachment]
                        await asyncio.gather(*outstanding)
                        await self.forward({'op': 'drop', 'attachment': attachment, 'launch': attachment})
            elif attachment in self.leases and not self.done.is_set():
                result = await self.forward(message)
                writer.write(_encode({'result': result}))
                await writer.drain()
        except (OSError, ValueError):
            pass
        finally:
            writer.close()
            self.clients -= 1
            if not self.clients:
                self.idle = asyncio.get_running_loop().call_later(.25, self.done.set)


async def _run(listener, command):
    path = Path(listener.getsockname())
    inode = path.stat().st_ino
    try:
        ssh = await asyncio.create_subprocess_exec(*command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, limit=_LIMIT)
        broker = _Broker(ssh)
        replies = asyncio.create_task(broker.replies())
        try:
            async with await asyncio.start_unix_server(broker.client, sock=listener, limit=_LIMIT):
                await broker.done.wait()
        finally:
            ssh.stdin.close()
            try:
                await asyncio.wait_for(ssh.wait(), 3)
            except TimeoutError:
                ssh.kill()
                await ssh.wait()
            replies.cancel()
            await asyncio.gather(replies, return_exceptions=True)
    finally:
        with suppress(FileNotFoundError):
            if path.stat().st_ino == inode:
                path.unlink()


if __name__ == '__main__':
    with socket.socket(fileno=int(sys.argv[1])) as listener:
        asyncio.run(_run(listener, sys.argv[2:]))
