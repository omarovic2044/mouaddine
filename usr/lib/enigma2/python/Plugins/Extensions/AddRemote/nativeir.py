"""rc-core evdev fallback for receivers without LIRC; no kernel module changes."""
import fcntl
import glob
import hashlib
import json
import os
import struct
import tempfile

STATE = '/etc/enigma2/addremote/native-keymap-session.json'
EVENT = struct.Struct('@llHHi')
GET = 0x80084504
SET = 0x40084504


def receivers():
    result = {}
    for rc in sorted(glob.glob('/sys/class/rc/rc[0-9]*')):
        if glob.glob(rc + '/lirc[0-9]*'):
            continue
        paths = glob.glob(rc + '/input[0-9]*/event[0-9]*')
        if len(paths) == 1:
            rid = hashlib.sha256(os.path.realpath(rc).encode()).hexdigest()[:16]
            result[rid] = '/dev/input/' + os.path.basename(paths[0])
    return result


def get_key(fd, scan):
    item = bytearray(struct.pack('=II', scan, 0))
    fcntl.ioctl(fd, GET, item, True)
    return struct.unpack('=II', item)[1]


def set_key(fd, scan, key):
    fcntl.ioctl(fd, SET, struct.pack('=II', scan, key))
    if get_key(fd, scan) != key:
        raise OSError('IR keymap verification failed')


def parse_token(token):
    parts = token.split(':')
    if len(parts) != 3 or parts[0] != 'scan' or len(parts[1]) != 16:
        raise ValueError('Invalid native IR token')
    int(parts[1], 16)
    scan = int(parts[2], 16)
    if not 0 <= scan <= 0xffffffff:
        raise ValueError('Invalid IR scancode')
    return parts[1], scan


def write_state(entries):
    directory = os.path.dirname(STATE)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix='.native-', dir=directory)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(entries, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path, STATE)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def recover():
    try:
        with open(STATE) as f:
            entries = json.load(f)
    except FileNotFoundError:
        return
    paths = receivers()
    pending = []
    for item in entries:
        try:
            rid, scan = parse_token(item['token'])
            old, key = item['old'], item['key']
            if old != 0 or not isinstance(key, int) or not 0 < key <= 0x2ff:
                raise ValueError('Invalid keymap journal')
            # Missing hardware may return later; keep its recovery entry.
            if rid not in paths:
                pending.append(item)
                continue
            fd = os.open(paths[rid], os.O_RDONLY | os.O_NONBLOCK)
            try:
                current = get_key(fd, scan)
                if current == key:
                    set_key(fd, scan, old)
                # A different mapping belongs to another owner; never overwrite it.
            finally:
                os.close(fd)
        except OSError:
            pending.append(item)
    write_state(pending)
    if pending:
        raise OSError('Native IR mapping recovery pending')


class NativeMappings:
    def __init__(self):
        self.active = False

    def apply(self, mappings, keyids):
        recover()
        paths = receivers()
        entries = []
        try:
            for token, target in mappings.items():
                if not token.startswith('scan:'):
                    continue
                rid, scan = parse_token(token)
                if rid not in paths:
                    raise OSError('Saved IR receiver unavailable')
                key = keyids.get(target)
                if not isinstance(key, int) or not 0 < key <= 0x2ff:
                    raise ValueError('Unsupported native target')
                fd = os.open(paths[rid], os.O_RDONLY | os.O_NONBLOCK)
                try:
                    if get_key(fd, scan) != 0:
                        raise OSError('IR code already belongs to the original keymap')
                    entries.append({'token': token, 'old': 0, 'key': key})
                    write_state(entries)  # recover even if the process exits during ioctl
                    set_key(fd, scan, key)
                    self.active = True
                finally:
                    os.close(fd)
        except Exception:
            recover()
            self.active = False
            raise

    def close(self):
        if self.active:
            recover()
            self.active = False


class ScanDecoder:
    def __init__(self, fd, rid):
        self.fd, self.rid = fd, rid
        self.scan = None
        self.native = 0

    def feed(self, data):
        if len(data) % EVENT.size:
            raise OSError('Incomplete native input event')
        result = []
        for sec, usec, typ, code, value in EVENT.iter_unpack(data):
            if typ == 4 and code == 4:
                self.scan = value & 0xffffffff
            elif typ == 0 and code == 3:
                self.scan = None
            elif typ == 0 and code == 0 and self.scan is not None:
                scan, self.scan = self.scan, None
                if get_key(self.fd, scan):
                    self.native += 1
                else:
                    result.append(('scan:%s:%x' % (self.rid, scan), 1))
        return result


class NativeCapture:
    def __init__(self):
        from enigma import eRCInput
        self.control = eRCInput.getInstance()
        self.devices = []
        self.locked = False
        try:
            if self.control.islocked():
                raise OSError('Input is locked by another screen')
            paths = receivers()
            if not paths:
                raise OSError('No native rc-core receiver')
            self.control.lock()  # releases Enigma2 EVIOCGRAB, UI remains displayed
            self.locked = True
            for rid, path in paths.items():
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    # Verify the image actually released its exclusive grab.
                    fcntl.ioctl(fd, 0x40044590, 1)
                    fcntl.ioctl(fd, 0x40044590, 0)
                    self.devices.append((fd, ScanDecoder(fd, rid)))
                except Exception:
                    os.close(fd)
                    raise
        except Exception:
            self.close()
            raise

    def poll(self):
        result = []
        for fd, decoder in self.devices:
            try:
                data = os.read(fd, EVENT.size * 128)
                if not data:
                    raise OSError('Native IR receiver disconnected')
                result.extend(decoder.feed(data))
            except BlockingIOError:
                pass
        return result

    @property
    def native(self):
        return sum(decoder.native for fd, decoder in self.devices)

    def close(self):
        try:
            for fd, decoder in self.devices:
                os.close(fd)
        finally:
            self.devices = []
            if self.locked:
                self.control.unlock()
                self.locked = False
