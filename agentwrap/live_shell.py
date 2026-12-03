"""One local shell connection inside an already-running Bubblewrap session."""

from contextlib import ExitStack
import fcntl
import json
import os
import pty
import select
import signal
import socket
import subprocess
import termios
import tty

ENDPOINT = "/run/agentwrap/live/shell.sock"


def serve():
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    listener.bind(ENDPOINT)
    listener.listen()
    if os.fork() != 0:
        listener.close()
        return
    with open("/dev/null", "rb+") as null:
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    while True:
        connection, _ = listener.accept()
        if os.fork() == 0:
            listener.close()
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            try:
                handle(connection)
            finally:
                os._exit(0)
        connection.close()


def handle(connection):
    data, fds, flags, _ = socket.recv_fds(connection, 131072, 3)
    if len(fds) != 3 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        return
    argv = json.loads(data)

    def terminal():
        if os.isatty(0):
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    try:
        proc = subprocess.Popen(argv, stdin=fds[0], stdout=fds[1], stderr=fds[2],
                                start_new_session=True, preexec_fn=terminal)
    except OSError as exc:
        os.write(fds[2], f"agentwrap shell: {exc}\n".encode())
        connection.send(b"127")
        return
    for fd in fds:
        os.close(fd)
    while proc.poll() is None:
        if select.select([connection], [], [], .1)[0]:
            os.killpg(proc.pid, signal.SIGHUP)
            return
    status = proc.returncode
    connection.send(str(status if status >= 0 else 128 - status).encode())


def interact(connection, master):
    old = termios.tcgetattr(0)

    def resize(*_):
        termios.tcsetwinsize(master, termios.tcgetwinsize(0))

    resize()
    previous = signal.signal(signal.SIGWINCH, resize)
    try:
        tty.setraw(0)
        while True:
            ready = select.select([0, master, connection], [], [])[0]
            if master in ready:
                try:
                    output = os.read(master, 16384)
                except OSError:
                    break
                if not output:
                    break
                view = memoryview(output)
                while view:
                    view = view[os.write(1, view):]
            if 0 in ready:
                data = os.read(0, 4096)
                if data:
                    os.write(master, data)
            if connection in ready and master not in ready:
                break
    finally:
        signal.signal(signal.SIGWINCH, previous)
        termios.tcsetattr(0, termios.TCSADRAIN, old)


def client(connection, argv):
    with connection, ExitStack() as stack:
        interactive = all(os.isatty(fd) for fd in (0, 1, 2))
        if interactive:
            master, slave = pty.openpty()
            stack.callback(os.close, master)
            try:
                socket.send_fds(connection, [json.dumps(argv).encode()], [slave] * 3)
            finally:
                os.close(slave)
            interact(connection, master)
        else:
            # Give the sandbox only data pipes, even if host stdin or stdout is
            # a real file. Drain stdout and stderr independently through EOF.
            source = subprocess.Popen(["/bin/cat"], stdout=subprocess.PIPE)
            stack.callback(source.wait)
            stack.callback(source.kill)
            outputs = [subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=fd) for fd in (1, 2)]
            for proc in outputs:
                stack.callback(proc.wait)
            streams = [source.stdout, *(proc.stdin for proc in outputs)]
            try:
                socket.send_fds(connection, [json.dumps(argv).encode()], [stream.fileno() for stream in streams])
            finally:
                for stream in streams:
                    stream.close()
        result = connection.recv(16)
        if not result:
            raise ValueError("the active session closed")
        return int(result)
