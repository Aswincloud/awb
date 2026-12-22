"""bridge/printer_bridge.py with a fake pyusb device: no real USB anywhere."""
import errno
import json
import logging
import os
import socket
import stat
import threading
import time

import pytest
import usb.core

import printer_bridge as bridge

OUT, IN = 0x02, 0x81


class Endpoint:
    def __init__(self, addr):
        self.bEndpointAddress, self.bmAttributes = addr, 0x02  # bulk


class Interface(list):
    bInterfaceNumber = 0


class Ctx:
    """Stands in for pyusb's device._ctx, which usb.util's claim/release/dispose call."""

    def __init__(self, events):
        self.events = events

    def managed_claim_interface(self, dev, n):
        self.events.append(('claim', n))

    def managed_release_interface(self, dev, n):
        self.events.append(('release', n))

    def dispose(self, dev):
        self.events.append(('dispose',))


def timeout_error():
    return usb.core.USBTimeoutError('Operation timed out', -7, errno.ETIMEDOUT)


class FakeDevice:
    """A pyusb-shaped Helett: answers <ESC>!? with `status` and takes data via `on_data`."""

    def __init__(self, status=0, kernel_driver=False, on_data=None, configured=True):
        self.events, self.status, self.kernel_driver, self.configured = [], status, kernel_driver, configured
        self._ctx = Ctx(self.events)
        self.data, self.timeouts, self.pending = bytearray(), [], None
        self.on_data = on_data or (lambda dev, chunk, timeout: len(chunk))
        self.cfg = {(0, 0): Interface([Endpoint(IN), Endpoint(OUT)])}

    def is_kernel_driver_active(self, n):
        return self.kernel_driver

    def detach_kernel_driver(self, n):
        self.events.append(('detach', n))
        self.kernel_driver = False

    def get_active_configuration(self):
        if not self.configured:
            raise usb.core.USBError('not configured', -5, errno.EIO)
        return self.cfg

    def set_configuration(self):
        self.events.append(('set_configuration',))
        self.configured = True

    def write(self, ep, data, timeout):
        assert ep == OUT and timeout >= 1  # pyusb treats 0 as "wait forever"
        assert ('claim', 0) in self.events
        data = bytes(data)
        if data == bridge.STATUS_QUERY:
            self.events.append(('status?',))
            self.pending = self.status
            return len(data)
        self.timeouts.append(timeout)
        n = self.on_data(self, data, timeout)
        self.data += data[:n]
        return n

    def read(self, ep, size, timeout):
        assert ep == IN and timeout >= 1
        if self.pending is None:
            raise timeout_error()
        r, self.pending = [self.pending], None
        return r


@pytest.fixture
def device(monkeypatch):
    """Patch device lookup; set .dev to the FakeDevice (or None = unplugged)."""
    holder = type('H', (), {'dev': FakeDevice()})()
    monkeypatch.setattr(bridge, 'find_device', lambda *a: holder.dev)
    return holder


# ---------- status ----------

@pytest.mark.parametrize('code, ready, printing, message', [
    (0x00, True, False, 'ready'),
    (0x20, True, True, 'printing'),
    (0x01, False, False, 'printer head is open'),
    (0x02, False, False, 'paper jam'),
    (0x04, False, False, 'out of labels'),
    (0x08, False, False, 'out of ribbon'),
    (0x10, False, False, 'printer is paused'),
    (0x05, False, False, 'printer head is open, out of labels'),
    (0x80, True, False, 'printer reports an error'),
])
def test_decode_status(code, ready, printing, message):
    st = bridge.decode_status(code)
    assert (st['ready'], st['printing'], st['message']) == (ready, printing, message)


def test_status_query(device):
    device.dev.status = 0x04
    st = bridge.printer_status()
    assert st['message'] == 'out of labels' and not st['ready']
    assert device.dev.events[-2:] == [('release', 0), ('dispose',)]


# ---------- print ----------

def test_print_success_in_chunks(device, monkeypatch):
    monkeypatch.setattr(bridge, 'CHUNK', 1000)
    data = bytes(range(256)) * 20  # 5120 bytes -> 6 chunks
    assert bridge.print_job(data) == len(data)
    dev = device.dev
    assert bytes(dev.data) == data
    assert len(dev.timeouts) == 6 and all(1 <= t <= 30_000 for t in dev.timeouts)
    assert dev.events == [('claim', 0), ('status?',), ('release', 0), ('dispose',)]  # status first


def test_print_detaches_kernel_driver_and_configures(device):
    device.dev = FakeDevice(kernel_driver=True, configured=False)
    bridge.print_job(b'PRINT 1,1\r\n')
    assert device.dev.events[:3] == [('detach', 0), ('set_configuration',), ('claim', 0)]


def test_print_while_printing_is_allowed(device):
    device.dev.status = 0x20
    assert bridge.print_job(b'abc') == 3


@pytest.mark.parametrize('code, message', [
    (0x04, 'out of labels'), (0x01, 'printer head is open'), (0x02, 'paper jam'),
    (0x08, 'out of ribbon'), (0x10, 'printer is paused'),
])
def test_print_refused_when_printer_not_ready(device, code, message):
    device.dev.status = code
    with pytest.raises(bridge.PrintError, match=f'^{message}; nothing was printed') as e:
        bridge.print_job(b'SIZE ...')
    assert e.value.sent == 0 and device.dev.data == b'' and device.dev.timeouts == []
    assert device.dev.events[-2:] == [('release', 0), ('dispose',)]


def test_print_refused_when_status_unanswered(device):
    device.dev.read = lambda *a: (_ for _ in ()).throw(timeout_error())
    with pytest.raises(bridge.PrintError, match='did not answer the status check'):
        bridge.print_job(b'x')
    assert device.dev.data == b''


def test_printer_not_connected(device):
    device.dev = None
    with pytest.raises(bridge.PrintError, match='^printer not connected$'):
        bridge.print_job(b'x')
    with pytest.raises(bridge.PrintError, match='^printer not connected$'):
        bridge.printer_status()


def test_permission_error_is_readable(device):
    def denied(n):
        raise usb.core.USBError('Access denied (insufficient permissions)', -3, errno.EACCES)
    device.dev.is_kernel_driver_active = denied
    with pytest.raises(bridge.PrintError, match='no permission'):
        bridge.print_job(b'x')
    assert ('dispose',) in device.dev.events


def test_unplugged_mid_job(device, monkeypatch):
    monkeypatch.setattr(bridge, 'CHUNK', 10)

    def gone(dev, chunk, timeout):
        if dev.data:
            raise usb.core.USBError('No such device', -4, errno.ENODEV)
        return len(chunk)
    device.dev.on_data = gone
    with pytest.raises(bridge.PrintError, match='printer disconnected after 10 of 30 bytes.*partly printed') as e:
        bridge.print_job(b'x' * 30)
    assert e.value.sent == 10
    assert device.dev.events[-2:] == [('release', 0), ('dispose',)]


def test_deadline_stops_and_reports_partial(device, monkeypatch):
    """Printer takes two chunks, then stops accepting (out of labels mid-job). The bridge gives
    up at the one overall deadline and sends nothing more afterwards."""
    monkeypatch.setattr(bridge, 'CHUNK', 100)

    def stuck(dev, chunk, timeout):
        if len(dev.data) < 200:
            return len(chunk)
        time.sleep(timeout / 1000)
        raise timeout_error()
    device.dev.on_data = stuck
    t0 = time.monotonic()
    with pytest.raises(bridge.PrintError, match=r'printer not responding.*after 200 of 1000 bytes: check for a '
                                                r'partly printed label') as e:
        bridge.print_job(b'x' * 1000, deadline_s=0.4)
    took = time.monotonic() - t0
    assert e.value.sent == 200 and 0.35 < took < 1.5
    dev = device.dev
    assert len(dev.timeouts) == 3  # two good chunks, one that timed out, then nothing
    assert dev.timeouts[-1] <= 400  # pyusb got the *remaining* time, not a fresh 30 s
    assert dev.events[-2:] == [('release', 0), ('dispose',)]


def test_deadline_with_partial_transfer(device, monkeypatch):
    """pyusb returns a short count (instead of raising) when a timeout hits after some bytes."""
    monkeypatch.setattr(bridge, 'CHUNK', 100)

    def slow(dev, chunk, timeout):
        time.sleep(timeout / 1000)
        return 30
    device.dev.on_data = slow
    with pytest.raises(bridge.PrintError, match='after 30 of 1000 bytes') as e:
        bridge.print_job(b'x' * 1000, deadline_s=0.2)
    assert e.value.sent == 30 and len(device.dev.timeouts) == 1


def test_deadline_with_nothing_sent(device):
    def stuck(dev, chunk, timeout):
        time.sleep(timeout / 1000)
        raise timeout_error()
    device.dev.on_data = stuck
    with pytest.raises(bridge.PrintError, match=r'printer not responding .*; nothing was printed$'):
        bridge.print_job(b'x' * 10, deadline_s=0.2)


def test_missing_endpoints(device):
    device.dev.cfg = {(0, 0): Interface([Endpoint(OUT)])}
    with pytest.raises(bridge.PrintError, match='no bulk OUT/IN endpoints'):
        bridge.print_job(b'x')
    assert device.dev.events[-2:] == [('release', 0), ('dispose',)]


# ---------- socket protocol ----------

@pytest.fixture
def server(tmp_path, monkeypatch, device):
    monkeypatch.setattr(bridge, 'SOCKET_GID', os.getgid())
    monkeypatch.setattr(bridge, 'READ_TIMEOUT', 2)
    monkeypatch.setattr(bridge, 'run_usb', bridge.usb_reply)  # in-process, so the fake device is used
    path = str(tmp_path / 'run' / 'print.sock')
    srv = bridge.serve(path)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    srv.path = path
    yield srv
    srv.shutdown()
    srv.server_close()


def ask(path, raw, shut=True):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(path)
        try:
            s.sendall(raw)
            if shut:
                s.shutdown(socket.SHUT_WR)
        except (BrokenPipeError, ConnectionResetError):
            pass
        buf = b''
        while not buf.endswith(b'\n'):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf)


def test_socket_permissions(server):
    st = os.stat(server.path)
    assert stat.S_ISSOCK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o660
    assert st.st_gid == os.getgid()
    assert os.listdir(os.path.dirname(server.path)) == ['print.sock']  # no temp name left behind


def test_socket_print(server, device, caplog):
    data = b'SIZE 101.6 mm\r\nSECRET-LABEL-CONTENT' + bytes(range(256)) * 400
    with caplog.at_level(logging.INFO, logger='printer-bridge'):
        r = ask(server.path, json.dumps({'op': 'print', 'bytes': len(data)}).encode() + b'\n' + data)
    assert r == {'ok': True, 'bytes': len(data)}
    assert bytes(device.dev.data) == data
    [line] = [m for m in caplog.messages if m.startswith('job ')]
    assert f'op=print bytes={len(data)} sent={len(data)} result=ok' in line and 'duration=' in line
    assert 'SECRET' not in caplog.text


def test_socket_status(server, device):
    device.dev.status = 0x01
    assert ask(server.path, b'{"op":"status"}\n') == {
        'ok': True, 'ready': False, 'printing': False, 'code': 1, 'message': 'printer head is open'}


def test_socket_refusal_and_not_connected(server, device):
    device.dev.status = 0x04
    r = ask(server.path, b'{"op":"print","bytes":3}\nabc')
    assert r == {'ok': False, 'error': 'out of labels; nothing was printed', 'sent': 0}
    device.dev = None
    assert ask(server.path, b'{"op":"status"}\n')['error'] == 'printer not connected'


def test_socket_job_size_cap(server, device, monkeypatch):
    monkeypatch.setattr(bridge, 'MAX_JOB', 1000)
    r = ask(server.path, b'{"op":"print","bytes":1001}\n' + b'x' * 1001)
    assert r['ok'] is False and r['error'] == 'job too large (1001 bytes, max 1000)'
    assert device.dev.events == []  # USB never touched
    assert ask(server.path, b'{"op":"print","bytes":1000}\n' + b'x' * 1000) == {'ok': True, 'bytes': 1000}


@pytest.mark.parametrize('raw, error', [
    (b'not json\n', 'header is not JSON'),
    (b'[1,2]\n', 'op must be'),
    (b'{"op":"format-disk"}\n', 'op must be'),
    (b'{"op":"print"}\n', '"bytes" must be a positive integer'),
    (b'{"op":"print","bytes":"10"}\n', '"bytes" must be a positive integer'),
    (b'{"op":"print","bytes":0}\n', '"bytes" must be a positive integer'),
    (b'{"op":"print","bytes":true}\n', '"bytes" must be a positive integer'),
    (b'{"op":"print","bytes":2}\nabc', 'more data than "bytes" says'),
    (b'x' * 5000, 'header too long'),
    (b'', 'connection closed before the header'),
    (b'{"op":"print","bytes":10}\nabc', 'job cut short: got 3 of 10 bytes'),
])
def test_socket_malformed(server, device, raw, error):
    r = ask(server.path, raw)
    assert r['ok'] is False and error in r['error']
    assert device.dev.data == b''


def test_socket_read_timeout(server, device, monkeypatch):
    monkeypatch.setattr(bridge, 'READ_TIMEOUT', 0.2)
    r = ask(server.path, b'{"op":"print","bytes":10}\nabc', shut=False)  # client stalls
    assert r == {'ok': False, 'error': 'request timed out while reading the job; nothing was printed', 'sent': 0}
    assert device.dev.data == b''


def test_socket_one_job_at_a_time(server, device, monkeypatch):
    monkeypatch.setattr(bridge, 'LOCK_WAIT', 0.1)
    with bridge.job_lock:  # a job is on the printer
        r = ask(server.path, b'{"op":"print","bytes":1}\nx')
        assert r['ok'] is False and 'busy with another job; nothing was printed' in r['error']
        r = ask(server.path, b'{"op":"status"}\n')
        assert r['ok'] is True and r['ready'] is False and r['message'] == 'busy printing another job'
    assert device.dev.data == b''
    assert ask(server.path, b'{"op":"print","bytes":1}\nx')['ok'] is True


def test_socket_unexpected_error_keeps_serving(server, device, monkeypatch):
    def boom(op, data=b''):
        raise ZeroDivisionError
    monkeypatch.setattr(bridge, 'run_usb', boom)
    assert ask(server.path, b'{"op":"print","bytes":1}\nx')['error'] == 'printer bridge error (ZeroDivisionError)'
    monkeypatch.setattr(bridge, 'run_usb', bridge.usb_reply)
    assert ask(server.path, b'{"op":"status"}\n')['ok'] is True
    assert not bridge.job_lock.locked()


def test_awb_client_through_real_bridge(server, device):
    """app/printer.py's unix:// client against this bridge (fake USB underneath)."""
    import printer
    uri = f'unix://{server.path}'
    data = b'SIZE 101.6 mm\r\n' + b'\xff' * 100_000
    assert printer.send(data, uri=uri) is None
    assert bytes(device.dev.data) == data
    assert printer.status(uri) == {'ready': True, 'printing': False, 'message': 'ready'}
    device.dev.status = 0x04
    with pytest.raises(RuntimeError, match='^out of labels; nothing was printed$'):
        printer.send(data, uri=uri)


# ---------- the per-job USB worker process (plumbing only: a stand-in script, no libusb) ----------

@pytest.fixture
def worker(tmp_path, monkeypatch):
    """Point WORKER at a script; .script(code) sets its body (sys, json, op, data available)."""
    import sys
    path = tmp_path / 'worker.py'

    def script(body):
        path.write_text('import json, sys, time\nop = sys.argv[-1]\n'
                        'data = sys.stdin.buffer.read()\n' + body)
    monkeypatch.setattr(bridge, 'WORKER', [sys.executable, str(path), '--usb'])
    return script


def test_worker_gets_payload_and_reply_passes_through(worker):
    worker('print(json.dumps({"ok": True, "bytes": len(data), "op": op}))')
    assert bridge.run_usb('print', b'x' * 300_000) == {'ok': True, 'bytes': 300_000, 'op': 'print'}
    assert bridge.run_usb('status')['op'] == 'status'


def test_worker_crash(worker):
    worker('sys.exit(3)')
    with pytest.raises(bridge.PrintError, match=r'worker failed \(exit 3\): check whether the labels printed'):
        bridge.run_usb('print', b'x')


def test_worker_hang_is_killed(worker, monkeypatch):
    monkeypatch.setattr(bridge, 'DEADLINE', 0.3)
    monkeypatch.setattr(bridge, 'WORKER_GRACE', 0.2)
    worker('time.sleep(30)')
    t0 = time.monotonic()
    with pytest.raises(bridge.PrintError, match='hung and was stopped'):
        bridge.run_usb('print', b'x')
    assert time.monotonic() - t0 < 5


def test_worker_mode_runs_usb_reply(monkeypatch, capsys):
    """The real child entry point: printer_bridge.py --usb print (fake device in-process)."""
    import io
    import sys
    dev = FakeDevice()
    monkeypatch.setattr(bridge, 'find_device', lambda *a: dev)
    monkeypatch.setattr(sys, 'argv', ['printer_bridge.py', '--usb', 'print'])
    monkeypatch.setattr(sys, 'stdin', type('S', (), {'buffer': io.BytesIO(b'PRINT 1,1')})())
    monkeypatch.setattr(bridge.os, '_exit', lambda code: (_ for _ in ()).throw(SystemExit(code)))
    with pytest.raises(SystemExit):
        bridge.main()
    assert json.loads(capsys.readouterr().out) == {'ok': True, 'bytes': 9}
    assert bytes(dev.data) == b'PRINT 1,1'
