"""USB printer bridge: the only piece of awb that touches USB, and the only one running as root.

The Helett H30C Lite shows up in the LXC only as a raw usbfs node (/dev/bus/usb/<bus>/<addr>,
root-only, renumbered on every replug, no usblp driver), so it is driven with libusb (pyusb).
awb (uid/gid 1002) hands finished TSPL jobs to this daemon over a Unix socket.

Protocol, one job per connection:
  request:  one JSON line, then the payload
              {"op": "print", "bytes": N}\\n  followed by exactly N raw bytes
              {"op": "status"}\\n
  reply:    one JSON line
              print ok:   {"ok": true, "bytes": N}
              status:     {"ok": true, "ready": bool, "printing": bool, "code": n, "message": "..."}
              any error:  {"ok": false, "error": "readable message", ...}

Env (all optional):
  BRIDGE_SOCKET      /run/awb-printer/print.sock
  BRIDGE_SOCKET_GID  1002     group that may connect (socket is root:<gid> 0660)
  PRINTER_VID        0x353d
  PRINTER_PID        0x1232
  BRIDGE_DEADLINE    30       seconds for a whole job (status check + all data)
  BRIDGE_MAX_JOB     67108864 bytes
"""
import errno
import json
import logging
import math
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time

import usb.core
import usb.util

log = logging.getLogger('printer-bridge')

SOCKET = os.environ.get('BRIDGE_SOCKET', '/run/awb-printer/print.sock')
SOCKET_GID = int(os.environ.get('BRIDGE_SOCKET_GID', '1002'))
VID = int(os.environ.get('PRINTER_VID', '0x353d'), 0)
PID = int(os.environ.get('PRINTER_PID', '0x1232'), 0)
DEADLINE = float(os.environ.get('BRIDGE_DEADLINE', '30'))
MAX_JOB = int(os.environ.get('BRIDGE_MAX_JOB', str(64 * 1024 * 1024)))
READ_TIMEOUT = 10      # seconds per socket read from a client
MAX_HEADER = 1024      # bytes, the JSON request line
LOCK_WAIT = 1          # seconds to wait for a job already on the printer
STATUS_TIMEOUT = 2     # seconds for each half of the <ESC>!? status query
CHUNK = 16 * 1024      # bytes per USB bulk write

STATUS_QUERY = b'\x1b!?'
# TSPL <ESC>!? status bits
HEAD_OPEN, PAPER_JAM, NO_PAPER, NO_RIBBON, PAUSED, PRINTING, OTHER_ERROR = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x80
PROBLEMS = [(HEAD_OPEN, 'printer head is open'), (PAPER_JAM, 'paper jam'), (NO_PAPER, 'out of labels'),
            (NO_RIBBON, 'out of ribbon'), (PAUSED, 'printer is paused'), (OTHER_ERROR, 'printer reports an error')]
BLOCKING = HEAD_OPEN | PAPER_JAM | NO_PAPER | NO_RIBBON | PAUSED  # never start a job with these set

job_lock = threading.Lock()  # one printer, one job at a time


class PrintError(Exception):
    """A failure with a message fit to show the person printing."""

    def __init__(self, message, sent=0):
        super().__init__(message)
        self.sent = sent


def decode_status(code):
    """TSPL status byte -> dict with ready / printing / problems / message."""
    problems = [text for bit, text in PROBLEMS if code & bit]
    printing = bool(code & PRINTING)
    message = ', '.join(problems) or ('printing' if printing else 'ready')
    return {'code': code, 'ready': not code & BLOCKING, 'printing': printing,
            'problems': problems, 'message': message}


def find_device(vid=VID, pid=PID):
    """The printer by vendor/product id. Runs in a fresh worker process per job (run_usb),
    so libusb rescans the bus each time and a replugged printer with a new address is found."""
    return usb.core.find(idVendor=vid, idProduct=pid)


def _usb_error(e, what='printer'):
    no = getattr(e, 'errno', None) or getattr(e, 'backend_error_code', None)
    if no in (errno.EACCES, errno.EPERM):
        return 'no permission to use the printer\'s USB device (the bridge must run as root)'
    if no in (errno.ENODEV, errno.ENOENT, errno.ENXIO):
        return 'printer disconnected'
    if no == errno.EBUSY:
        return 'printer is in use by another program'
    return f'{what} USB error ({getattr(e, "strerror", None) or e})'


class Printer:
    """The printer's interface 0 claimed, with its bulk OUT and IN endpoints. Use as a context
    manager: leaving it always releases the interface and frees libusb's handles."""

    def __init__(self, dev):
        self.dev, self.claimed = dev, False

    def __enter__(self):
        dev = self.dev
        try:
            try:
                if dev.is_kernel_driver_active(0):
                    dev.detach_kernel_driver(0)
            except NotImplementedError:
                pass
            try:
                cfg = dev.get_active_configuration()
            except usb.core.USBError:
                dev.set_configuration()  # not configured yet
                cfg = dev.get_active_configuration()
            intf = cfg[(0, 0)]
            usb.util.claim_interface(dev, intf.bInterfaceNumber)
            self.claimed = True
            bulk = lambda direction: usb.util.find_descriptor(intf, custom_match=lambda e: (
                usb.util.endpoint_direction(e.bEndpointAddress) == direction
                and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK))
            self.out, self.inp = bulk(usb.util.ENDPOINT_OUT), bulk(usb.util.ENDPOINT_IN)
            if self.out is None or self.inp is None:
                raise PrintError('printer has no bulk OUT/IN endpoints on interface 0 (wrong device?)')
        except usb.core.USBError as e:
            self.__exit__()
            raise PrintError(_usb_error(e))
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.claimed:
                usb.util.release_interface(self.dev, 0)
        except usb.core.USBError:
            pass  # unplugged meanwhile: nothing left to release
        finally:
            self.claimed = False
            try:
                usb.util.dispose_resources(self.dev)
            except usb.core.USBError:
                pass

    def query_status(self, deadline):
        """Send <ESC>!? and read the one status byte back."""
        ms = lambda: max(1, min(STATUS_TIMEOUT * 1000, int((deadline - time.monotonic()) * 1000)))
        try:
            self.dev.write(self.out.bEndpointAddress, STATUS_QUERY, ms())
            reply = self.dev.read(self.inp.bEndpointAddress, 64, ms())
        except usb.core.USBTimeoutError:
            raise PrintError('printer did not answer the status check (switched off or busy?)')
        except usb.core.USBError as e:
            raise PrintError(_usb_error(e))
        if not len(reply):
            raise PrintError('printer did not answer the status check')
        return decode_status(reply[0])

    def write(self, data, deadline):
        """Write data in chunks against one deadline. When it passes, stop at once: the job
        is reported as failed, so nothing more of it may reach the printer later."""
        view, sent = memoryview(data), 0
        while sent < len(view):
            left = deadline - time.monotonic()
            if left <= 0:
                raise PrintError(_timeout_message(sent, len(view)), sent)
            chunk = view[sent:sent + CHUNK]
            try:
                # pyusb: timeout 0 means "wait forever", so never pass less than 1 ms.
                # On a timeout with some bytes through it returns the partial count.
                n = self.dev.write(self.out.bEndpointAddress, chunk, max(1, math.ceil(left * 1000)))
            except usb.core.USBTimeoutError:
                raise PrintError(_timeout_message(sent, len(view)), sent)
            except usb.core.USBError as e:
                raise PrintError(_usb_error(e) + _partly(sent, len(view)), sent)
            sent += n
        return sent


def _partly(sent, total):
    return (f' after {sent} of {total} bytes: check for a partly printed label before printing again'
            if sent else '; nothing was printed')


def _timeout_message(sent, total):
    return 'printer not responding (out of labels, lid open or switched off?)' + _partly(sent, total)


def _open_printer():
    try:
        dev = find_device()
    except usb.core.NoBackendError:
        raise PrintError('libusb is not available in the bridge image')
    except usb.core.USBError as e:
        raise PrintError(_usb_error(e))
    if dev is None:
        raise PrintError('printer not connected')
    return Printer(dev)


def print_job(data, deadline_s=DEADLINE):
    """Check the printer's status, then send data. Returns bytes sent; raises PrintError."""
    deadline = time.monotonic() + deadline_s
    with _open_printer() as p:
        st = p.query_status(deadline)
        if not st['ready']:
            raise PrintError(f'{st["message"]}; nothing was printed')
        return p.write(data, deadline)


def printer_status():
    deadline = time.monotonic() + STATUS_TIMEOUT * 2
    with _open_printer() as p:
        return p.query_status(deadline)


def usb_reply(op, data=b''):
    """Do one USB operation in this process; returns the JSON-able reply."""
    try:
        if op == 'print':
            return {'ok': True, 'bytes': print_job(data)}
        st = printer_status()
        return {'ok': True, **{k: st[k] for k in ('ready', 'printing', 'code', 'message')}}
    except PrintError as e:
        return {'ok': False, 'error': str(e), 'sent': e.sent}


# The USB work runs in a short-lived child process, one per job:
# - libusb gets no hotplug events in the LXC/container (no udev; uevents stay in the host's
#   network namespace), so a long-lived libusb context would keep a stale device list after a
#   replug, and pyusb cannot safely throw a context away (its devices then crash on cleanup);
# - a stuck libusb call can be killed, so the bridge itself never hangs.
WORKER = [sys.executable, os.path.abspath(__file__), '--usb']
WORKER_GRACE = 5  # seconds on top of the job deadline before the worker is killed


def run_usb(op, data=b''):
    """usb_reply() in a worker process. Raises PrintError if the worker fails."""
    try:
        r = subprocess.run(WORKER + [op], input=data, stdout=subprocess.PIPE,
                           timeout=DEADLINE + WORKER_GRACE)
    except subprocess.TimeoutExpired:  # killed, which also stops any USB transfer
        raise PrintError('printer USB worker hung and was stopped: check for a partly printed label'
                         ' before printing again' if op == 'print' else 'printer status check hung')
    try:
        reply = json.loads(r.stdout)
        if isinstance(reply, dict) and 'ok' in reply:
            return reply
    except ValueError:
        pass
    raise PrintError(f'printer USB worker failed (exit {r.returncode})'
                     + (': check whether the labels printed before printing again' if op == 'print' else ''))


def _worker(op):
    """Child side of run_usb: payload on stdin, one JSON reply on stdout."""
    data = sys.stdin.buffer.read() if op == 'print' else b''
    try:
        reply = usb_reply(op, data)
    except Exception as e:
        log.exception('unexpected USB error')
        reply = {'ok': False, 'error': f'printer bridge error ({type(e).__name__})', 'sent': 0}
    sys.stdout.write(json.dumps(reply))
    sys.stdout.flush()
    os._exit(0)  # skip interpreter teardown: pyusb's finalizers are not needed in a dying process


# ---------- socket server ----------

def _recv_header(conn):
    """The JSON request line, plus whatever payload bytes arrived with it."""
    buf = b''
    while b'\n' not in buf:
        if len(buf) > MAX_HEADER:
            raise PrintError('malformed request: header too long')
        chunk = conn.recv(4096)
        if not chunk:
            raise PrintError('malformed request: connection closed before the header')
        buf += chunk
    line, rest = buf.split(b'\n', 1)
    if len(line) > MAX_HEADER:
        raise PrintError('malformed request: header too long')
    return line, rest


def _recv_exact(conn, n, head=b''):
    if len(head) > n:
        raise PrintError('malformed request: more data than "bytes" says')
    buf, got = bytearray(n), len(head)
    buf[:got] = head
    view = memoryview(buf)
    while got < n:
        k = conn.recv_into(view[got:], min(n - got, 1 << 20))
        if not k:
            raise PrintError(f'job cut short: got {got} of {n} bytes; nothing was printed')
        got += k
    return bytes(buf)


def parse_header(line):
    try:
        req = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        raise PrintError('malformed request: header is not JSON')
    if not isinstance(req, dict) or req.get('op') not in ('print', 'status'):
        raise PrintError('malformed request: op must be "print" or "status"')
    if req['op'] == 'print':
        n = req.get('bytes')
        if type(n) is not int or n <= 0:
            raise PrintError('malformed request: "bytes" must be a positive integer')
        if n > MAX_JOB:
            raise PrintError(f'job too large ({n} bytes, max {MAX_JOB})')
    return req


def handle(conn):
    """Serve one request on a connected socket; returns the reply dict (also sent)."""
    t0, op, size, sent = time.monotonic(), '?', 0, 0
    try:
        conn.settimeout(READ_TIMEOUT)
        line, rest = _recv_header(conn)
        req = parse_header(line)
        op = req['op']
        if op == 'status':
            if not job_lock.acquire(timeout=LOCK_WAIT):
                reply = {'ok': True, 'ready': False, 'printing': True, 'code': None,
                         'message': 'busy printing another job'}
            else:
                try:
                    reply = run_usb('status')
                finally:
                    job_lock.release()
        else:
            size = req['bytes']
            data = _recv_exact(conn, size, rest)
            if not job_lock.acquire(timeout=LOCK_WAIT):
                raise PrintError('printer is busy with another job; nothing was printed, try again')
            try:
                reply = run_usb('print', data)
            finally:
                job_lock.release()
            sent = reply.get('bytes', reply.get('sent', 0)) or 0
    except PrintError as e:
        sent = e.sent
        reply = {'ok': False, 'error': str(e), 'sent': sent}
    except socket.timeout:
        reply = {'ok': False, 'error': 'request timed out while reading the job; nothing was printed', 'sent': 0}
    except Exception as e:  # never let one bad job take the bridge down
        log.exception('unexpected error')
        reply = {'ok': False, 'error': f'printer bridge error ({type(e).__name__})', 'sent': sent}
    log.info('job op=%s bytes=%d sent=%d result=%s duration=%.2fs', op, size, sent,
             'ok' if reply['ok'] else json.dumps(reply['error']), time.monotonic() - t0)
    try:
        conn.sendall((json.dumps(reply) + '\n').encode())
    except OSError:
        pass  # client gone
    return reply


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        handle(self.request)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def server_bind(self):
        """Bind under a temporary name, set owner and mode, then move it into place,
        so the socket is never reachable with looser permissions."""
        path = self.server_address
        tmp = f'{path}.{os.getpid()}.tmp'
        if os.path.exists(tmp):
            os.unlink(tmp)
        old = os.umask(0o177)
        try:
            self.socket.bind(tmp)
        finally:
            os.umask(old)
        os.chown(tmp, -1, SOCKET_GID)
        os.chmod(tmp, 0o660)
        os.replace(tmp, path)
        self.server_address = path


def serve(path=SOCKET):
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    return Server(path, Handler)


def main():
    if sys.argv[1:2] == ['--usb'] and len(sys.argv) == 3 and sys.argv[2] in ('print', 'status'):
        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format='%(asctime)s %(levelname)s %(message)s')
        _worker(sys.argv[2])
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format='%(asctime)s %(levelname)s %(message)s')
    srv = serve()
    log.info('listening on %s (gid %d), printer %04x:%04x, deadline %ss', SOCKET, SOCKET_GID, VID, PID, DEADLINE)

    def stop(*_):
        threading.Thread(target=srv.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    srv.serve_forever()
    # let a job already on the printer finish (compose gives the bridge time for this)
    if job_lock.acquire(timeout=DEADLINE + 5):
        job_lock.release()
    srv.server_close()
    log.info('stopped')


if __name__ == '__main__':
    main()
