"""Short-lived REQ sockets: a timeout cannot poison the next request."""
import ctypes as c

from .i18n import t

try:
    import zmq
except ImportError:
    zmq = None
    lib = c.CDLL('libzmq.so.5')
    ptr, integer = c.c_void_p, c.c_int
    for name, result, args in (
        ('ctx_new', ptr, []), ('ctx_term', integer, [ptr]),
        ('socket', ptr, [ptr, integer]), ('close', integer, [ptr]),
        ('setsockopt', integer, [ptr, integer, ptr, c.c_size_t]),
        ('connect', integer, [ptr, c.c_char_p]),
        ('send', integer, [ptr, ptr, c.c_size_t, integer]),
        ('recv', integer, [ptr, ptr, c.c_size_t, integer]),
    ):
        fn = getattr(lib, 'zmq_' + name)
        fn.argtypes, fn.restype = args, result


def checked(result):
    if result is None or result == -1:
        raise OSError(t('zmq_error'))
    return result


def request(endpoint, command, timeout=650):
    if zmq:
        try:
            with zmq.Context.instance().socket(zmq.REQ) as sock:
                sock.linger = 0
                sock.rcvtimeo = sock.sndtimeo = timeout
                sock.connect(endpoint)
                sock.send_string(command)
                return sock.recv()
        except zmq.ZMQError as exc:
            raise OSError(t('zmq_error')) from exc
    context = checked(lib.zmq_ctx_new())
    sock = None
    try:
        sock = checked(lib.zmq_socket(context, 3))  # ZMQ_REQ
        for option, value in ((17, 0), (27, timeout), (28, timeout)):  # LINGER, RCVTIMEO, SNDTIMEO
            arg = integer(value)
            checked(lib.zmq_setsockopt(sock, option, c.byref(arg), c.sizeof(arg)))
        checked(lib.zmq_connect(sock, endpoint.encode()))
        data = command.encode()
        checked(lib.zmq_send(sock, data, len(data), 0))
        buf = c.create_string_buffer(1024)
        n = checked(lib.zmq_recv(sock, buf, len(buf), 0))
        return buf.raw[:n]
    finally:
        if sock:
            lib.zmq_close(sock)
        lib.zmq_ctx_term(context)


class Control:
    def __init__(self, workdir):
        self.endpoint = f'ipc://{workdir}/control'

    def change(self, name, enabled):
        command = {'brb': 'overlay@brb enable', 'stamp': 'drawtext@stamp enable'}[name]
        reply = request(self.endpoint, f'{command} {int(enabled)}')
        if reply.split()[:1] != [b'0']:
            raise OSError(t('control_error'))
