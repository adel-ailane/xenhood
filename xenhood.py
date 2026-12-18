#!/usr/bin/env python3
"""xenhood - Xbox 360 Neighbourhood for Linux.

A clean reimplementation of the client side of the XBDM protocol that the
Windows shell extension (xeshlext.dll, XDK 2.0.21256.3) speaks to a devkit or
a JTAG/RGH console running the xbdm plugin.  Standard library only, except
for `mount`, which needs pyfuse3.

Protocol summary (TCP and UDP port 730, text lines end with CRLF):
  server greets with "201- connected"
  2xx- ok        200 single line, 202 multiline (ends with "."),
                 203 binary follows, 204 send binary data
  4xx- error
"""

import argparse
import errno
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib

__version__ = '0.1.0'

PORT = 730
MAX_UPLOAD = 0xFFFFC000          # limit enforced by the original client
FILETIME_EPOCH = 11644473600     # seconds between 1601 and 1970

# XBDM status code -> errno
ERRNO = {
    402: errno.ENOENT, 410: errno.EEXIST, 411: errno.ENOTEMPTY,
    412: errno.EINVAL, 413: errno.EACCES, 414: errno.EACCES,
    415: errno.ENOSPC, 407: errno.ENOSYS,
}


class XbdmError(OSError):
    def __init__(self, code, text):
        super().__init__(ERRNO.get(code, errno.EIO), text)
        self.code = code
        self.text = text

    def __str__(self):
        return self.text


# ---------------------------------------------------------------- helpers

_PAIR = re.compile(r'(\w+)(?:=("[^"]*"|\S+))?')


def parse_line(line):
    """'name="a b" sizelo=0x10 directory' -> {'name': 'a b', 'sizelo': 16, 'directory': True}"""
    out = {}
    for key, val in _PAIR.findall(line):
        key = key.lower()
        if val == '':
            out[key] = True
        elif val.startswith('"'):
            out[key] = val[1:-1]
        else:
            val = val.rstrip(',')       # tolerate "offsety=0x0, framebuffersize=..."
            try:
                out[key] = int(val, 0)
            except ValueError:
                out[key] = val
    return out


def ft_to_unix(hi, lo):
    ft = (hi << 32) | lo
    return max(0.0, ft / 1e7 - FILETIME_EPOCH) if ft else 0.0


def unix_to_ft(t):
    ft = int((t + FILETIME_EPOCH) * 1e7)
    return ft >> 32, ft & 0xFFFFFFFF


def xpath(p):
    """Accept 'HDD:/a/b', 'HDD:\\a\\b' or '/HDD/a/b' and return 'HDD:\\a\\b'."""
    p = p.replace('/', '\\')
    if p.startswith('\\'):
        parts = [x for x in p.split('\\') if x]
        if not parts:
            raise ValueError('no drive in path')
        p = parts[0] + ':\\' + '\\'.join(parts[1:])
    if ':' not in p:
        raise ValueError('path needs a drive, e.g. HDD:/Games (got %r)' % p)
    drive, rest = p.split(':', 1)
    rest = '\\'.join(x for x in rest.split('\\') if x)
    return drive + ':\\' + rest


def xjoin(d, name):
    return d + name if d.endswith('\\') else d + '\\' + name


def _dec(b):
    try:
        return b.decode('utf-8')
    except UnicodeDecodeError:
        return b.decode('cp1252', 'replace')


# ---------------------------------------------------------------- discovery

def discover(name=None, timeout=1.5, addr='255.255.255.255'):
    """Find consoles on the LAN. Returns [(name, ip)].

    Request:  type(1) len(1) name   type 1 = lookup by name, 3 = wildcard
    Reply:    0x02    len(1) name
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    if name:
        nb = name.encode('ascii', 'replace')[:255]
        pkt = bytes([1, len(nb)]) + nb
    else:
        pkt = bytes([3, 0])
    found = {}
    deadline = time.time() + timeout
    next_send = 0.0
    try:
        while time.time() < deadline:
            if time.time() >= next_send:
                try:
                    s.sendto(pkt, (addr, PORT))
                except OSError:
                    pass
                next_send = time.time() + 0.5
            s.settimeout(max(0.01, min(next_send, deadline) - time.time()))
            try:
                data, src = s.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                continue
            if len(data) >= 2 and data[0] == 2 and data[1] != 0xFF:
                found[src[0]] = _dec(data[2:2 + data[1]])
                if name:
                    break
    finally:
        s.close()
    if not name:
        for ip, n in found.items():
            if not n:                   # consoles answer the wildcard without their name
                found[ip] = console_name(ip)
    return [(n, ip) for ip, n in found.items()]


def console_name(host, port=PORT, timeout=3.0):
    """Ask a console for its debug name; '' if it does not answer."""
    xb = Xbdm(host, port, timeout)
    try:
        return xb.dbgname()
    except OSError:
        return ''
    finally:
        xb.close()


# ---------------------------------------------------------------- client

class Xbdm:
    def __init__(self, host, port=PORT, timeout=30.0):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock = None
        self.buf = b''
        self.lock = threading.RLock()

    # -- transport
    def connect(self):
        self.close()
        self.sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.buf = b''
        code, text = self._status()
        if code != 201:
            raise XbdmError(code, 'unexpected greeting: ' + text)

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.buf = b''

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError('console closed the connection')
        self.buf += chunk

    def _readline(self):
        while b'\r\n' not in self.buf:
            self._fill()
        line, self.buf = self.buf.split(b'\r\n', 1)
        return _dec(line)

    def _read_into(self, n, sink):
        """Read exactly n bytes, passing chunks to sink(bytes)."""
        while n:
            if not self.buf:
                self._fill()
            chunk, self.buf = self.buf[:n], self.buf[n:]
            sink(chunk)
            n -= len(chunk)

    def _readexact(self, n):
        parts = []
        self._read_into(n, parts.append)
        return b''.join(parts)

    def _status(self):
        line = self._readline()
        if len(line) < 4 or not line[:3].isdigit() or line[3] != '-':
            raise XbdmError(0, 'malformed response: %r' % line)
        return int(line[:3]), line[4:].strip()

    def _command(self, cmd):
        """Send a command, return (code, text). Raises on 4xx."""
        if self.sock is None:
            self.connect()
        try:
            self.sock.sendall(cmd.encode('utf-8') + b'\r\n')
            code, text = self._status()
        except (ConnectionError, socket.timeout, OSError) as e:
            if isinstance(e, XbdmError):
                raise
            # idle connections get dropped by the console: retry once
            self.connect()
            self.sock.sendall(cmd.encode('utf-8') + b'\r\n')
            code, text = self._status()
        if code >= 400:
            raise XbdmError(code, '%d- %s' % (code, text))
        return code, text

    def _abort(self):
        """Protocol is out of sync; drop the socket so the next call reconnects."""
        self.close()

    def simple(self, cmd):
        with self.lock:
            code, text = self._command(cmd)
            if code != 200:
                self._abort()
                raise XbdmError(code, 'unexpected response to %s: %d- %s' % (cmd.split()[0], code, text))
            return text

    def multiline(self, cmd):
        with self.lock:
            code, text = self._command(cmd)
            if code != 202:
                self._abort()
                raise XbdmError(code, 'unexpected response to %s: %d- %s' % (cmd.split()[0], code, text))
            lines = []
            while True:
                line = self._readline()
                if line == '.':
                    return lines
                lines.append(line)

    # -- console info
    def dbgname(self):
        return self.simple('DBGNAME')

    def systeminfo(self):
        info = {}
        for line in self.multiline('systeminfo'):
            info.update(parse_line(line))
        return info

    def systeminfo_raw(self):
        return self.multiline('systeminfo')

    # -- filesystem
    def drives(self):
        out = []
        for line in self.multiline('DRIVELIST'):
            d = parse_line(line).get('drivename')
            if d:
                out.append(str(d))
        return out

    def freespace(self, drive):
        vals = {}
        for line in self.multiline('DRIVEFREESPACE NAME="%s"' % drive):
            vals.update(parse_line(line))

        def q(n):
            return (int(vals.get(n + 'hi', 0)) << 32) | int(vals.get(n + 'lo', 0))
        return {'free_to_caller': q('freetocaller'), 'total': q('totalbytes'),
                'total_free': q('totalfreebytes')}

    @staticmethod
    def _entry(d):
        return {
            'name': str(d.get('name', '')),
            'size': (int(d.get('sizehi', 0)) << 32) | int(d.get('sizelo', 0)),
            'ctime': ft_to_unix(int(d.get('createhi', 0)), int(d.get('createlo', 0))),
            'mtime': ft_to_unix(int(d.get('changehi', 0)), int(d.get('changelo', 0))),
            'dir': bool(d.get('directory')),
            'readonly': bool(d.get('readonly')),
            'hidden': bool(d.get('hidden')),
        }

    def listdir(self, path):
        out = []
        for line in self.multiline('DIRLIST NAME="%s"' % path):
            e = self._entry(parse_line(line))
            if e['name']:
                out.append(e)
        return out

    def stat(self, path):
        d = {}
        for line in self.multiline('GETFILEATTRIBUTES NAME="%s"' % path):
            d.update(parse_line(line))
        e = self._entry(d)
        e['name'] = path.rstrip('\\').rsplit('\\', 1)[-1]
        return e

    def exists(self, path):
        try:
            self.stat(path)
            return True
        except XbdmError:
            return False

    def mkdir(self, path):
        self.simple('MKDIR NAME="%s"' % path)

    def delete(self, path, is_dir=False):
        self.simple('DELETE NAME="%s" %s' % (path, 'DIR' if is_dir else ''))

    def rename(self, old, new):
        self.simple('RENAME NAME="%s" NEWNAME="%s"' % (old, new))

    def set_times(self, path, ctime, mtime):
        ch, cl = unix_to_ft(ctime)
        mh, ml = unix_to_ft(mtime)
        self.simple('SETFILEATTRIBUTES NAME="%s" CREATEHI=0x%08x CREATELO=0x%08x '
                    'CHANGEHI=0x%08x CHANGELO=0x%08x' % (path, ch, cl, mh, ml))

    def getfile(self, path, fobj, progress=None):
        """Download path into the writable file object. Returns the size."""
        with self.lock:
            code, text = self._command('GETFILE NAME="%s"' % path)
            if code != 203:
                self._abort()
                raise XbdmError(code, 'unexpected response to GETFILE: %d- %s' % (code, text))
            try:
                size = struct.unpack('<I', self._readexact(4))[0]
                done = [0]

                def sink(chunk):
                    fobj.write(chunk)
                    done[0] += len(chunk)
                    if progress:
                        progress(done[0], size)
                self._read_into(size, sink)
                return size
            except BaseException:
                self._abort()
                raise

    def sendfile(self, path, fobj, size, progress=None):
        """Upload size bytes read from fobj to path (overwrites)."""
        if size > MAX_UPLOAD:
            raise XbdmError(0, 'file too large for XBDM (max %d bytes)' % MAX_UPLOAD)
        with self.lock:
            code, text = self._command('SENDFILE NAME="%s" LENGTH=0x%x' % (path, size))
            if code != 204:
                self._abort()
                raise XbdmError(code, 'unexpected response to SENDFILE: %d- %s' % (code, text))
            if size == 0:
                # The console has created the file and will not answer again on
                # this connection, so drop it; the next command reconnects.
                self._abort()
                return
            try:
                left = size
                while left:
                    chunk = fobj.read(min(left, 1 << 16))
                    if not chunk:
                        raise XbdmError(0, 'local file shorter than expected')
                    self.sock.sendall(chunk)
                    left -= len(chunk)
                    if progress:
                        progress(size - left, size)
                code, text = self._status()
            except BaseException:
                self._abort()
                raise
            if code >= 400:
                raise XbdmError(code, '%d- %s' % (code, text))

    # -- control
    def launch(self, xex):
        directory = xex.rsplit('\\', 1)[0]
        if directory.endswith(':'):
            directory += '\\'
        self.simple('magicboot title="%s" directory="%s"' % (xex, directory))

    def reboot(self, cold=True):
        self.simple('magicboot' + (' COLD' if cold else ''))

    def running_title(self):
        """Path of the title that is running, as the console names it, or ''."""
        info = {}
        for line in self.multiline('XBEINFO RUNNING'):
            info.update(parse_line(line))
        return str(info.get('name', ''))

    def restart_title(self):
        """Reboot into the title that is running now."""
        title = self.running_title()
        if not title:
            raise XbdmError(0, 'no title is running')
        directory = title.rsplit('\\', 1)[0]
        self.simple('magicboot title="%s" directory="%s"' % (title, directory))
        return title

    def title_address(self):
        """IP address used by the running title (the console has two), or ''."""
        addr = parse_line(self.simple('ALTADDR')).get('addr')
        return socket.inet_ntoa(struct.pack('>I', addr)) if isinstance(addr, int) and addr else ''

    def console_type(self):
        return self.simple('consoletype')

    def features(self):
        return self.simple('consolefeatures').split()

    def sync_time(self, when=None):
        """Set the console clock (UTC) to the given Unix time, default now."""
        hi, lo = unix_to_ft(time.time() if when is None else when)
        self.simple('setsystime clockhi=0x%08x clocklo=0x%08x tz=1' % (hi, lo))

    def ram_1gb(self):
        """True/False for consoles whose memory can be switched between 512 MB and 1 GB."""
        return 'enabled' in self.simple('advmem status').lower()

    def set_ram_1gb(self, enabled):
        self.simple('advmem on' if enabled else 'advmem off')

    def set_flags(self, path, readonly=None, hidden=None):
        """Change the read-only and hidden attributes; None leaves one as it is."""
        e = self.stat(path)
        ro = e['readonly'] if readonly is None else readonly
        hid = e['hidden'] if hidden is None else hidden
        ch, cl = unix_to_ft(e['ctime'] or e['mtime'] or time.time())
        mh, ml = unix_to_ft(e['mtime'] or time.time())
        self.simple('SETFILEATTRIBUTES NAME="%s" CREATEHI=0x%08x CREATELO=0x%08x CHANGEHI=0x%08x '
                    'CHANGELO=0x%08x READONLY=%d HIDDEN=%d' % (path, ch, cl, mh, ml, ro, hid))

    def screenshot(self):
        """Returns (width, height, rgb_bytes)."""
        with self.lock:
            code, text = self._command('screenshot')
            if code != 203:
                self._abort()
                raise XbdmError(code, 'unexpected response to screenshot: %d- %s' % (code, text))
            try:
                hdr = parse_line(self._readline())
                data = self._readexact(int(hdr['framebuffersize']))
            except BaseException:
                self._abort()
                raise
        return decode_screenshot(hdr, data)


# ---------------------------------------------------------------- screenshot

def _tiled_index(x, y, width):
    """Xbox 360 32bpp tiled surface: pixel (x, y) -> pixel index."""
    aligned = (width + 31) & ~31
    macro = ((x >> 5) + (y >> 5) * (aligned >> 5)) << 9
    micro = ((x & 7) + ((y & 6) << 2)) << 2
    off = macro + ((micro & ~15) << 1) + (micro & 15) + ((y & 8) << 5) + ((y & 1) << 4)
    return (((off & ~511) << 3) + ((off & 448) << 2) + (off & 63) +
            ((y & 16) << 7) + ((((y & 8) >> 2) + (x >> 3)) & 3) * 64) >> 2


def decode_screenshot(hdr, data):
    w, h = int(hdr['width']), int(hdr['height'])
    pitch = int(hdr['pitch'])
    ox, oy = int(hdr.get('offsetx', 0)), int(hdr.get('offsety', 0))
    fmt = int(hdr['format']) & 0x7FFFFFFF
    colorspace = int(hdr.get('colorspace', 0))
    tiled = bool(fmt & 0x100)
    ten_bit = (fmt & 0x3F) == 0x36
    if (fmt & 0x3F) not in (0x06, 0x36):
        raise XbdmError(0, 'unsupported framebuffer format 0x%08x' % fmt)
    px = memoryview(data).cast('I') if sys.byteorder == 'little' else None
    if px is None:
        px = struct.unpack('<%dI' % (len(data) // 4), data[:len(data) // 4 * 4])
    # BT.601 (colorspace 1) or BT.709 YCbCr -> RGB, as the original client does
    k = (1.164, 1.596, -0.813, -0.392, 2.017) if colorspace == 1 else \
        (1.164, 1.793, -0.533, -0.213, 2.112)
    sw = w + ox
    out = bytearray(w * h * 3)
    o = 0
    for y in range(h):
        sy = y + oy
        for x in range(w):
            i = _tiled_index(x + ox, sy, sw) if tiled else sy * (pitch // 4) + x + ox
            v = px[i] if i < len(px) else 0
            if ten_bit:
                r, g, b = (v >> 22) & 0xFF, (v >> 12) & 0xFF, (v >> 2) & 0xFF
            else:
                r, g, b = (v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF
            if colorspace:
                yy, cr, cb = k[0] * (g - 16), r - 128, b - 128
                r = min(255, max(0, int(yy + k[1] * cr)))
                g = min(255, max(0, int(yy + k[2] * cr + k[3] * cb)))
                b = min(255, max(0, int(yy + k[4] * cb)))
            out[o] = r
            out[o + 1] = g
            out[o + 2] = b
            o += 3
    return w, h, bytes(out)


def draw_safe_area(w, h, rgb, fraction=0.9):
    """Outline the title-safe area (the centre 90% of the picture) in red."""
    out = bytearray(rgb)
    x0, y0 = int(w * (1 - fraction) / 2), int(h * (1 - fraction) / 2)
    x1, y1 = w - 1 - x0, h - 1 - y0

    def dot(x, y):
        out[(y * w + x) * 3:(y * w + x) * 3 + 3] = b'\xff\x00\x00'
    for t in range(2):
        for x in range(x0, x1 + 1):
            dot(x, y0 + t)
            dot(x, y1 - t)
        for y in range(y0, y1 + 1):
            dot(x0 + t, y)
            dot(x1 - t, y)
    return bytes(out)


def write_png(path, w, h, rgb):
    def chunk(tag, body):
        return struct.pack('>I', len(body)) + tag + body + \
            struct.pack('>I', zlib.crc32(tag + body) & 0xFFFFFFFF)
    raw = b''.join(b'\0' + rgb[y * w * 3:(y + 1) * w * 3] for y in range(h))
    with open(path, 'wb') as f:
        f.write(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) +
                chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b''))


# ---------------------------------------------------------------- FUSE

def mount(xb, mountpoint, foreground=True, allow_other=False, cache_ttl=3.0, remove_dir=False):
    try:
        import pyfuse3
        import trio
    except ImportError:
        sys.exit('mount needs pyfuse3 (package python-pyfuse3 / python3-pyfuse3, or pip install pyfuse3)')

    uid, gid = os.getuid(), os.getgid()
    ROOT = pyfuse3.ROOT_INODE

    def fail(code):
        return pyfuse3.FUSEError(code)

    class Handle:
        def __init__(self, path):
            self.path = path
            self.tmp = tempfile.TemporaryFile(buffering=0)   # unbuffered: we mix file and fd I/O
            self.loaded = False
            self.dirty = False

    class Fs(pyfuse3.Operations):
        """Files are fetched whole on first read and sent whole on close,
        because that is all the protocol the original client uses offers.
        Console calls block the event loop, so requests are served one at a
        time; XBDM handles one command per connection anyway."""

        def __init__(self):
            super().__init__()
            self.dirs = {}          # xpath -> (expiry, {lower name: entry})
            self.drive_list = (0, [])
            self.space = (0, None)
            self.handles = {}
            self.next_fh = 1
            self.ino2path = {}      # inode -> xpath ('HDD:\\' for a drive)
            self.path2ino = {}      # lower-case xpath -> inode
            self.next_ino = ROOT + 1

        # -- helpers
        def _wrap(self, fn, *a):
            try:
                return fn(*a)
            except XbdmError as e:
                raise fail(e.errno or errno.EIO)
            except (OSError, ValueError):
                raise fail(errno.EIO)

        def _ino(self, xp):
            key = xp.lower()
            ino = self.path2ino.get(key)
            if ino is None:
                ino = self.next_ino
                self.next_ino += 1
                self.path2ino[key] = ino
                self.ino2path[ino] = xp
            return ino

        def _path(self, ino):
            try:
                return self.ino2path[ino]
            except KeyError:
                raise fail(errno.ENOENT)

        def _child(self, parent, name):
            """xpath of `name` inside directory inode `parent`; drives are not writable entries."""
            if parent == ROOT:
                raise fail(errno.EACCES)
            return xjoin(self._path(parent), os.fsdecode(name))

        def _drives(self):
            exp, lst = self.drive_list
            if time.time() > exp:
                lst = self._wrap(xb.drives)
                self.drive_list = (time.time() + 30, lst)
            return lst

        def _list(self, xp):
            hit = self.dirs.get(xp.lower())
            if hit and hit[0] > time.time():
                return hit[1]
            ents = {e['name'].lower(): e for e in self._wrap(xb.listdir, xp)}
            self.dirs[xp.lower()] = (time.time() + cache_ttl, ents)
            return ents

        def _invalidate(self, xp):
            parent = xp.rsplit('\\', 1)[0]
            for k in (xp, parent, parent + '\\'):
                self.dirs.pop(k.lower(), None)

        def _lookup(self, xp):
            parent, name = xp.rsplit('\\', 1)
            if parent.endswith(':'):
                parent += '\\'
            e = self._list(parent).get(name.lower())
            if not e:
                raise fail(errno.ENOENT)
            return e

        def _load(self, h):
            if not h.loaded:
                h.tmp.seek(0)
                h.tmp.truncate()
                self._wrap(xb.getfile, h.path, h.tmp)
                h.loaded = True

        def _store(self, h):
            if h.dirty:
                size = h.tmp.seek(0, 2)
                h.tmp.seek(0)
                self._wrap(xb.sendfile, h.path, h.tmp, size)
                h.dirty = False
                self._invalidate(h.path)

        def _new(self, xp):
            fh = self.next_fh
            self.next_fh += 1
            self.handles[fh] = Handle(xp)
            return fh

        def _attr(self, ino, entry=None):
            a = pyfuse3.EntryAttributes()
            a.st_ino = ino
            a.generation = 0
            a.entry_timeout = a.attr_timeout = 1
            a.st_uid, a.st_gid = uid, gid
            a.st_blksize = 65536
            xp = None if ino == ROOT else self._path(ino)
            if xp is not None and not xp.endswith(':\\'):
                e = entry or self._lookup(xp)
            elif xp is not None and xp[:-2].lower() not in [d.lower() for d in self._drives()]:
                raise fail(errno.ENOENT)
            else:
                e = None
            if e is None or e['dir']:
                a.st_mode = stat.S_IFDIR | 0o755
                a.st_nlink = 2
                a.st_size = 0
                mtime = e['mtime'] if e else 0
                ctime = mtime
            else:
                size = e['size']
                for h in self.handles.values():
                    if h.path.lower() == xp.lower() and h.loaded and h.dirty:
                        size = os.fstat(h.tmp.fileno()).st_size
                a.st_mode = stat.S_IFREG | (0o444 if e['readonly'] else 0o644)
                a.st_nlink = 1
                a.st_size = size
                a.st_blocks = (size + 511) // 512
                mtime, ctime = e['mtime'], e['ctime']
            a.st_mtime_ns = a.st_atime_ns = int(mtime * 1e9)
            a.st_ctime_ns = int(ctime * 1e9)
            return a

        # -- metadata
        async def getattr(self, inode, ctx=None):
            return self._attr(inode)

        async def lookup(self, parent_inode, name, ctx=None):
            name = os.fsdecode(name)
            if name in ('.', '..'):
                raise fail(errno.ENOENT)
            if parent_inode == ROOT:
                for d in self._drives():
                    if d.lower() == name.lower():
                        return self._attr(self._ino(d + ':\\'))
                raise fail(errno.ENOENT)
            xp = xjoin(self._path(parent_inode), name)
            e = self._lookup(xp)
            return self._attr(self._ino(xp), e)

        async def opendir(self, inode, ctx):
            if inode != ROOT:
                self._path(inode)
            return inode

        async def readdir(self, fh, start_id, token):
            if fh == ROOT:
                items = [(d, d + ':\\', None) for d in self._drives()]
            else:
                xp = self._path(fh)
                if start_id == 0:
                    self.dirs.pop(xp.lower(), None)
                items = [(e['name'], xjoin(xp, e['name']), e)
                         for e in sorted(self._list(xp).values(), key=lambda e: e['name'].lower())]
            for i in range(start_id, len(items)):
                name, path, e = items[i]
                try:
                    attr = self._attr(self._ino(path), e)
                except pyfuse3.FUSEError:
                    continue
                if not pyfuse3.readdir_reply(token, os.fsencode(name), attr, i + 1):
                    break

        async def statfs(self, ctx):
            exp, tot = self.space
            if time.time() > exp:
                tot = [0, 0, 0]                 # no per-path statfs: report all drives together
                for d in self._drives():
                    try:
                        fs = xb.freespace(d + ':\\')
                    except OSError:
                        continue
                    tot[0] += fs['total']
                    tot[1] += fs['total_free']
                    tot[2] += fs['free_to_caller']
                self.space = (time.time() + 15, tot)
            s = pyfuse3.StatvfsData()
            s.f_bsize = s.f_frsize = 4096
            s.f_blocks, s.f_bfree, s.f_bavail = (v // 4096 for v in tot)
            s.f_files = s.f_ffree = s.f_favail = 0
            s.f_namemax = 255
            return s

        async def setattr(self, inode, attr, fields, fh, ctx):
            xp = self._path(inode) if inode != ROOT else None
            if xp is None or xp.endswith(':\\'):
                return self._attr(inode)
            if fields.update_size:
                self._truncate(xp, attr.st_size, fh)
            if fields.update_mtime:
                t = attr.st_mtime_ns / 1e9
                try:
                    xb.set_times(xp, t, t)
                    self._invalidate(xp)
                except OSError:
                    pass                        # best effort: not every xbdm build supports it
            return self._attr(inode)

        def _truncate(self, xp, length, fh):
            hs = [self.handles[fh]] if fh in self.handles else \
                [h for h in self.handles.values() if h.path.lower() == xp.lower()]
            temp = not hs
            if temp:
                hs = [Handle(xp)]
            for h in hs:
                if length == 0:
                    h.loaded = True
                else:
                    self._load(h)
                os.ftruncate(h.tmp.fileno(), length)
                h.dirty = True
            if temp:
                try:
                    self._store(hs[0])
                finally:
                    hs[0].tmp.close()

        # -- namespace
        async def mkdir(self, parent_inode, name, mode, ctx):
            xp = self._child(parent_inode, name)
            self._wrap(xb.mkdir, xp)
            self._invalidate(xp)
            return self._attr(self._ino(xp))

        async def rmdir(self, parent_inode, name, ctx):
            xp = self._child(parent_inode, name)
            try:
                xb.delete(xp, True)
            except XbdmError as e:
                self.dirs.pop(xp.lower(), None)
                if e.code == 414 and self._list(xp):     # the console's answer for a non-empty directory
                    raise fail(errno.ENOTEMPTY)
                raise fail(e.errno or errno.EIO)
            except OSError:
                raise fail(errno.EIO)
            self._invalidate(xp)

        async def unlink(self, parent_inode, name, ctx):
            xp = self._child(parent_inode, name)
            self._wrap(xb.delete, xp, False)
            self._invalidate(xp)

        async def rename(self, parent_inode_old, name_old, parent_inode_new, name_new, flags, ctx):
            xo = self._child(parent_inode_old, name_old)
            xn = self._child(parent_inode_new, name_new)
            if flags & pyfuse3.RENAME_EXCHANGE:
                raise fail(errno.EINVAL)
            try:
                xb.rename(xo, xn)
            except XbdmError as e:
                if e.code != 410 or flags & pyfuse3.RENAME_NOREPLACE:
                    raise fail(e.errno or errno.EIO)
                # POSIX rename replaces the target; XBDM refuses to
                self._wrap(xb.delete, xn, False)
                self._wrap(xb.rename, xo, xn)
            except OSError:
                raise fail(errno.EIO)
            # keep inodes (and open handles) of the moved entry and its children valid
            lo = xo.lower()
            self.path2ino.pop(xn.lower(), None)
            for key in [k for k in self.path2ino if k == lo or k.startswith(lo + '\\')]:
                ino = self.path2ino.pop(key)
                moved = xn + self.ino2path[ino][len(xo):]
                self.ino2path[ino] = moved
                self.path2ino[moved.lower()] = ino
            for h in self.handles.values():
                hl = h.path.lower()
                if hl == lo or hl.startswith(lo + '\\'):
                    h.path = xn + h.path[len(xo):]
            self._invalidate(xo)
            self._invalidate(xn)
            self.dirs.pop(lo, None)

        # -- file I/O
        async def create(self, parent_inode, name, mode, flags, ctx):
            xp = self._child(parent_inode, name)
            fh = self._new(xp)
            h = self.handles[fh]
            h.loaded = True
            try:
                self._wrap(xb.sendfile, xp, h.tmp, 0)     # make it exist right away
                self._invalidate(xp)
                return pyfuse3.FileInfo(fh=fh), self._attr(self._ino(xp))
            except BaseException:
                self.handles.pop(fh).tmp.close()
                raise

        async def open(self, inode, flags, ctx):
            if inode == ROOT:
                raise fail(errno.EISDIR)
            xp = self._path(inode)
            if xp.endswith(':\\') or self._lookup(xp)['dir']:
                raise fail(errno.EISDIR)
            fh = self._new(xp)
            if flags & os.O_TRUNC:
                h = self.handles[fh]
                h.loaded = h.dirty = True
            return pyfuse3.FileInfo(fh=fh)

        async def read(self, fh, off, size):
            h = self.handles[fh]
            self._load(h)
            return os.pread(h.tmp.fileno(), size, off)

        async def write(self, fh, off, buf):
            h = self.handles[fh]
            self._load(h)
            h.dirty = True
            return os.pwrite(h.tmp.fileno(), buf, off)

        async def flush(self, fh):
            h = self.handles.get(fh)
            if h:
                self._store(h)

        async def fsync(self, fh, datasync):
            await self.flush(fh)

        async def release(self, fh):
            h = self.handles.pop(fh, None)
            if h:
                try:
                    self._store(h)
                finally:
                    h.tmp.close()

    options = set(pyfuse3.default_options)
    source = 'xbdm:' + xb.host + ('' if xb.port == PORT else ':%d' % xb.port)
    options.update(('fsname=' + source, 'subtype=xenhood', 'default_permissions'))
    if allow_other:
        options.add('allow_other')
    pyfuse3.init(Fs(), mountpoint, options)
    if not foreground:
        if os.fork():
            os._exit(0)             # parent: the child keeps the mount alive
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
    try:
        trio.run(pyfuse3.main)
    except KeyboardInterrupt:
        pass
    finally:
        pyfuse3.close(unmount=True)
        if remove_dir:
            try:
                os.rmdir(mountpoint)
            except OSError:
                pass


# ---------------------------------------------------------------- transfers

def human(n):
    for unit in ('B', 'K', 'M', 'G', 'T'):
        if n < 1024 or unit == 'T':
            return ('%d%s' % (n, unit)) if unit == 'B' else ('%.1f%s' % (n, unit))
        n /= 1024.0


def _progress(label):
    if not sys.stderr.isatty():
        return None
    last = [0.0]

    def cb(done, total):
        now = time.time()
        if done == total or now - last[0] > 0.1:
            last[0] = now
            pct = 100.0 * done / total if total else 100.0
            sys.stderr.write('\r%-40.40s %6.1f%% %9s' % (label, pct, human(done)))
            if done == total:
                sys.stderr.write('\n')
            sys.stderr.flush()
    return cb


def get_tree(xb, src, dst):
    e = xb.stat(src) if not src.endswith(':\\') else {'dir': True}
    if e['dir']:
        os.makedirs(dst, exist_ok=True)
        for c in xb.listdir(src):
            get_tree(xb, xjoin(src, c['name']), os.path.join(dst, c['name']))
    else:
        with open(dst, 'wb') as f:
            xb.getfile(src, f, _progress(os.path.basename(dst)))
        if e.get('mtime'):
            os.utime(dst, (e['mtime'], e['mtime']))


def put_tree(xb, src, dst):
    if os.path.isdir(src):
        try:
            xb.mkdir(dst)
        except XbdmError as e:
            if e.code != 410:
                raise
        for name in sorted(os.listdir(src)):
            put_tree(xb, os.path.join(src, name), xjoin(dst, name))
    else:
        with open(src, 'rb') as f:
            xb.sendfile(dst, f, os.fstat(f.fileno()).st_size, _progress(os.path.basename(src)))


def rm_tree(xb, path):
    for c in xb.listdir(path):
        p = xjoin(path, c['name'])
        if c['dir']:
            rm_tree(xb, p)
        else:
            xb.delete(p)
    xb.delete(path, True)


# ---------------------------------------------------------------- desktop integration
# Locations follow the freedesktop.org specifications; nothing is hardcoded.

def runtime_dir():
    """$XDG_RUNTIME_DIR/xenhood: per-user, cleared at logout, where FUSE mounts belong."""
    base = os.environ.get('XDG_RUNTIME_DIR')
    if not base or not os.path.isabs(base):
        base = os.path.join(tempfile.gettempdir(), 'xenhood-%d' % os.getuid())   # spec fallback
        os.makedirs(base, mode=0o700, exist_ok=True)
    return os.path.join(base, 'xenhood')


def pictures_dir():
    """The user's XDG pictures directory (xdg-user-dirs), falling back to $HOME."""
    exe = shutil.which('xdg-user-dir')
    if exe:
        try:
            out = subprocess.run([exe, 'PICTURES'], capture_output=True, text=True, timeout=5).stdout.strip()
            if out and os.path.isabs(out):
                return out
        except (OSError, subprocess.SubprocessError):
            pass
    home = os.path.expanduser('~')
    cfg = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.join(home, '.config'), 'user-dirs.dirs')
    try:
        with open(cfg) as f:
            for line in f:
                m = re.match(r'\s*XDG_PICTURES_DIR="(.*)"', line)
                if m:
                    return m.group(1).replace('$HOME', home)
    except OSError:
        pass
    return home


def consoles_file():
    """Consoles added by hand, shared with the KIO worker: one "name=address[:port]" per line."""
    base = os.environ.get('XDG_CONFIG_HOME')
    if not base or not os.path.isabs(base):
        base = os.path.join(os.path.expanduser('~'), '.config')
    return os.path.join(base, 'xenhood', 'consoles.conf')


def saved_consoles():
    out = []
    try:
        with open(consoles_file(), encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                name, eq, address = line.rpartition('=')
                if eq and not line.startswith('#') and name.strip() and address.strip():
                    out.append((name.strip(), address.strip()))
    except OSError:
        pass
    return out


def write_saved_consoles(consoles):
    path = consoles_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        for name, address in consoles:
            f.write('%s=%s\n' % (name, address))
    os.replace(tmp, path)


def default_file():
    return os.path.join(os.path.dirname(consoles_file()), 'default')


def default_console():
    """Address (host[:port]) of the console used when none is named, or ''."""
    try:
        with open(default_file(), encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return ''


def set_default_console(address):
    path = default_file()
    if not address:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.tmp', 'w', encoding='utf-8') as f:
        f.write(address + '\n')
    os.replace(path + '.tmp', path)


def split_address(address):
    host, _, port = address.partition(':')
    return host, (int(port) if port.isdigit() else PORT)


def ask_address():
    """Ask for a console address with the desktop's own dialog tool."""
    text = 'IP address or host name of the console:'
    for cmd in (['kdialog', '--title', 'Add Xbox 360 Console', '--inputbox', text],
                ['zenity', '--entry', '--title', 'Add Xbox 360 Console', '--text', text]):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True, text=True)
            return r.stdout.strip() if r.returncode == 0 else ''
    raise Fail('no dialog tool found (kdialog or zenity); run: xenhood add ADDRESS')


def refresh_file_managers():
    """Tell KDE file managers that the console list changed (best effort)."""
    exe = shutil.which('dbus-send')
    if exe:
        try:
            subprocess.run([exe, '--session', '--type=signal', '/KDirNotify',
                            'org.kde.KDirNotify.FilesAdded', 'string:xbdm:/'], timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


def default_screenshot_path(name):
    d = os.path.join(pictures_dir(), 'Screenshots')
    os.makedirs(d, exist_ok=True)
    safe = re.sub(r'[^\w.-]+', '_', name or 'xbox360')
    return os.path.join(d, '%s-%s.png' % (safe, time.strftime('%Y%m%d-%H%M%S')))


def xenhood_mounts():
    """[(mountpoint, host, port)] for every mounted console, from the kernel's mount table."""
    out = []
    try:
        with open('/proc/self/mountinfo') as f:
            lines = f.readlines()
    except OSError:
        return out
    unesc = lambda s: re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), s)
    for line in lines:
        left, _, right = line.partition(' - ')
        lf, rf = left.split(), right.split()
        if len(lf) < 5 or len(rf) < 2 or not rf[1].startswith('xbdm:'):
            continue
        host, _, port = rf[1][5:].partition(':')
        out.append((unesc(lf[4]), host, int(port) if port.isdigit() else PORT))
    return out


def resolve_local(path):
    """Local path inside a mounted console -> (host, port, xpath or None for the mount root)."""
    path = os.path.realpath(path)
    best = None
    for mp, host, port in xenhood_mounts():
        if (path == mp or path.startswith(mp.rstrip('/') + '/')) and (best is None or len(mp) > len(best[0])):
            best = (mp, host, port)
    if not best:
        return None
    rel = os.path.relpath(path, best[0])
    return best[1], best[2], (None if rel == '.' else xpath('/' + rel))


def resolve_target(ref):
    """A local path, file:// URL or xbdm:// URL -> (host, port, xpath or None), or None."""
    if ref.startswith('xbdm:'):
        u = urllib.parse.urlsplit(ref)
        if not u.hostname:
            return None
        path = urllib.parse.unquote(u.path)
        return u.hostname, u.port or PORT, (xpath(path) if path.strip('/') else None)
    if ref.startswith('file:'):
        ref = urllib.parse.unquote(urllib.parse.urlsplit(ref).path)
    return resolve_local(ref)


def notify(title, body=''):
    exe = shutil.which('notify-send')
    if exe:
        try:
            subprocess.run([exe, '-a', 'xenhood', '-i', 'input-gaming', title, body], timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


def unmount(mountpoint):
    exe = shutil.which('fusermount3') or shutil.which('fusermount')
    cmd = [exe, '-u', mountpoint] if exe else ['umount', mountpoint]
    return subprocess.run(cmd).returncode == 0


# ---------------------------------------------------------------- CLI

class Fail(Exception):
    pass


def build_parser():
    ap = argparse.ArgumentParser(prog='xenhood', description='Xbox 360 Neighbourhood for Linux (XBDM client)')
    ap.add_argument('-H', '--host', default=os.environ.get('X360_HOST'),
                    help='console IP or debug name (default: $X360_HOST, else auto-discover)')
    ap.add_argument('--at', metavar='PATH',
                    help='pick the console from a path inside a mount, or from an xbdm:// URL')
    ap.add_argument('--notify', action='store_true',
                    help='report the result as a desktop notification (for menu actions)')
    ap.add_argument('-p', '--port', type=int, default=None, help=argparse.SUPPRESS)
    ap.add_argument('-V', '--version', action='version', version='xenhood ' + __version__)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('discover', help='find consoles on the LAN')
    sub.add_parser('consoles', help='list saved consoles and those found on the LAN')
    p = sub.add_parser('add', help='remember a console by address (for networks where discovery does not reach it)')
    p.add_argument('address', nargs='?', help='IP or host name, optionally :port')
    p.add_argument('name', nargs='?', help='display name (default: the console\'s own name)')
    p.add_argument('--ask', action='store_true', help='ask for the address in a dialog')
    p = sub.add_parser('remove', help='forget a saved console'); p.add_argument('console', help='name or address')
    p = sub.add_parser('default', help='show or set the console used when none is named')
    p.add_argument('console', nargs='?', help='saved name, address or xbdm:// URL')
    p.add_argument('--unset', action='store_true', help='go back to automatic selection')
    sub.add_parser('info', help='console name and system info')
    sub.add_parser('drives', help='list drives with free space')
    p = sub.add_parser('ls', help='list a directory'); p.add_argument('path')
    p = sub.add_parser('get', help='download a file or directory'); p.add_argument('remote'); p.add_argument('local', nargs='?')
    p = sub.add_parser('put', help='upload a file or directory'); p.add_argument('local'); p.add_argument('remote')
    p = sub.add_parser('rm', help='delete a file or directory'); p.add_argument('-r', action='store_true'); p.add_argument('path')
    p = sub.add_parser('mkdir', help='create a directory'); p.add_argument('path')
    p = sub.add_parser('mv', help='rename'); p.add_argument('old'); p.add_argument('new')
    p = sub.add_parser('launch', help='run an .xex (console path, file inside a mount, or xbdm:// URL)'); p.add_argument('xex')
    p = sub.add_parser('reboot', help='reboot the console (cold by default)')
    g = p.add_mutually_exclusive_group()
    g.add_argument('--warm', action='store_true', help='soft reboot')
    g.add_argument('--title', action='store_true', help='restart the title that is running')
    p = sub.add_parser('screenshot', help='save a screenshot as PNG (default: <Pictures>/Screenshots)')
    p.add_argument('file', nargs='?')
    p.add_argument('--safe-area', action='store_true', help='outline the title-safe area on the picture')
    sub.add_parser('synctime', help='set the console clock to this computer\'s time')
    # No option prefix here, so that -r and -h are attribute changes, not flags.
    p = sub.add_parser('attrib', prefix_chars='@', add_help=False,
                       help='show or change the read-only and hidden attributes of a file or folder')
    p.add_argument('path')
    p.add_argument('changes', nargs='*', metavar='+r|-r|+h|-h', help='attributes to set or clear')
    p = sub.add_parser('ram', help='show or set the memory size of a 1 GB development kit (takes effect after a cold reboot)')
    p.add_argument('size', nargs='?', choices=['512', '1024'])
    p = sub.add_parser('mount', help='mount the console as a filesystem (needs pyfuse3)')
    p.add_argument('mountpoint', nargs='?', help='default: $XDG_RUNTIME_DIR/xenhood/<console name>')
    p.add_argument('-b', '--background', action='store_true')
    p.add_argument('--allow-other', action='store_true')
    p = sub.add_parser('umount', help='unmount one console, or all of them'); p.add_argument('mountpoint', nargs='?')
    sub.add_parser('mounts', help='list mounted consoles')
    sub.add_parser('open', help='mount the console if needed and open it in the file manager')
    return ap


def pick_console(a):
    """Decide which console to talk to. Returns (host, port, xpath-from---at or None)."""
    port = a.port
    if a.at:
        hit = resolve_target(a.at)
        if not hit:
            raise Fail('%s is not a console location' % a.at)
        return hit[0], port or hit[1], hit[2]
    if a.cmd == 'launch' and (a.xex.startswith(('xbdm:', 'file:')) or os.path.exists(a.xex)):
        hit = resolve_target(a.xex)
        if hit and hit[2]:
            a.xex = hit[2]
            return hit[0], port or hit[1], None
    port = port or PORT
    host = a.host
    if not host and default_console():
        host, saved_port = split_address(default_console())
        return host, a.port or saved_port, None
    if not host:
        mounted = xenhood_mounts()
        if len(mounted) == 1:                   # exactly one console mounted: that one
            return mounted[0][1], a.port or mounted[0][2], None
        found = discover()
        if not found:
            raise Fail('no console found; pass --host or set X360_HOST')
        host = found[0][1]
        sys.stderr.write('using %s (%s)\n' % found[0])
    else:
        for name, address in saved_consoles():  # a name given with `xenhood add`
            if name.lower() == host.lower():
                host, saved_port = split_address(address)
                return host, a.port or saved_port, None
        try:
            socket.inet_aton(host)
        except OSError:
            found = discover(host)              # debug name: ask the LAN, fall back to DNS
            if found:
                host = found[0][1]
    return host, port, None


def console_mountpoint(xb):
    for mp, host, port in xenhood_mounts():
        if host == xb.host and port == xb.port:
            return mp, True
    try:
        name = xb.dbgname()
    except OSError:
        name = ''
    name = re.sub(r'[^\w.-]+', '_', name).strip('._') or xb.host
    return os.path.join(runtime_dir(), name), False


def run(a):
    if a.cmd == 'discover':
        for name, ip in discover():
            print('%-20s %s' % (name, ip))
        return None
    if a.cmd == 'consoles':
        saved = saved_consoles()
        preferred = split_address(default_console())[0].lower()
        for name, address in saved:
            mark = ', default' if preferred and split_address(address)[0].lower() == preferred else ''
            print('%-20s %-22s saved%s' % (name, address, mark))
        known = {split_address(address)[0] for _, address in saved}
        for name, ip in discover():
            if ip not in known:
                print('%-20s %-22s found%s' % (name, ip, ', default' if ip == preferred else ''))
        return None
    if a.cmd == 'add':
        address = a.address or (ask_address() if a.ask else '')
        if not address:
            if a.ask:
                return None                     # dialog cancelled
            raise Fail('give an address, or use --ask')
        address = address.strip()
        if address.startswith('xbdm://'):
            address = urllib.parse.urlsplit(address).netloc
        host, port = split_address(address)
        if not host or any(c in address for c in ' /=\\"'):
            raise Fail('%r is not a valid address' % address)
        name, reachable = a.name, True
        xb = Xbdm(host, port, timeout=5)
        try:
            detected = xb.dbgname()
        except OSError:
            detected, reachable = '', False
        finally:
            xb.close()
        name = (name or detected or host).strip().replace('=', '_')
        consoles = [(n, ad) for n, ad in saved_consoles()
                    if split_address(ad)[0].lower() != host.lower() and n.lower() != name.lower()]
        consoles.append((name, address))
        write_saved_consoles(consoles)
        refresh_file_managers()
        msg = 'Added %s (%s)' % (name, address)
        if not reachable:
            msg += '; it did not answer just now'
        print(msg)
        return msg
    if a.cmd == 'default':
        if a.unset:
            set_default_console('')
            refresh_file_managers()
            return 'No default console'
        if not a.console:
            current = default_console()
            names = {split_address(ad)[0].lower(): n for n, ad in saved_consoles()}
            if current:
                host = split_address(current)[0]
                print('%s (%s)' % (names[host.lower()], current) if host.lower() in names else current)
            else:
                print('no default console; the mounted or first discovered console is used')
            return None
        address = a.console.strip()
        if address.startswith('xbdm://'):
            address = urllib.parse.urlsplit(address).netloc
        label = address
        for n, ad in saved_consoles():
            if n.lower() == address.lower() or split_address(ad)[0].lower() == split_address(address)[0].lower():
                label, address = n, ad
        if not address or any(c in address for c in ' /=\\"'):
            raise Fail('%r is not a console name or address' % a.console)
        set_default_console(address)
        refresh_file_managers()
        return 'Default console: %s' % label
    if a.cmd == 'remove':
        key = a.console.lower()
        saved = saved_consoles()
        kept = [(n, ad) for n, ad in saved if n.lower() != key and ad.lower() != key and split_address(ad)[0].lower() != key]
        if len(kept) == len(saved):
            raise Fail('no saved console called %s' % a.console)
        write_saved_consoles(kept)
        current = split_address(default_console())[0].lower()
        if current and current not in {split_address(ad)[0].lower() for _, ad in kept}:
            if any(split_address(ad)[0].lower() == current for _, ad in saved):
                set_default_console('')
        refresh_file_managers()
        return 'Removed %s' % a.console
    if a.cmd == 'mounts':
        for mp, host, port in xenhood_mounts():
            print('%-16s %s' % (host if port == PORT else '%s:%d' % (host, port), mp))
        return None
    if a.cmd == 'umount':
        targets = [a.mountpoint] if a.mountpoint else [m[0] for m in xenhood_mounts()]
        if not targets:
            raise Fail('nothing is mounted')
        for mp in targets:
            if not unmount(mp):
                raise Fail('could not unmount %s' % mp)
        return 'Unmounted'

    host, port, _ = pick_console(a)
    xb = Xbdm(host, port)
    try:
        if a.cmd == 'mount':
            xb.connect()
            mp, created = a.mountpoint, False
            if not mp:
                mp, mounted = console_mountpoint(xb)
                if mounted:
                    raise Fail('already mounted at %s' % mp)
                created = not os.path.isdir(mp)
                os.makedirs(mp, mode=0o700, exist_ok=True)
                print(mp)
                sys.stdout.flush()
            mount(xb, mp, foreground=not a.background, allow_other=a.allow_other, remove_dir=created)
        elif a.cmd == 'open':
            mp, mounted = console_mountpoint(xb)
            if not mounted:
                xb.close()
                cmd = [sys.executable, os.path.abspath(__file__), '-H', host, '-p', str(port), 'mount', '-b']
                if subprocess.run(cmd, stdout=subprocess.DEVNULL).returncode != 0:
                    raise Fail('could not mount %s' % host)
                mp, mounted = console_mountpoint(xb)
            opener = shutil.which('xdg-open')
            if not opener:
                raise Fail('mounted at %s (xdg-open not found)' % mp)
            subprocess.Popen([opener, mp], start_new_session=True)
        elif a.cmd == 'info':
            print('Name:          %s' % xb.dbgname())
            print('Address:       %s' % xb.host)
            for label, query in (('Title address', xb.title_address), ('Console type', xb.console_type),
                                 ('Features', lambda: ' '.join(xb.features())),
                                 ('Running title', xb.running_title)):
                try:
                    value = query()
                except OSError:
                    continue                    # not every console supports every query
                if value:
                    print('%-14s %s' % (label + ':', value))
            for line in xb.systeminfo_raw():
                for key, value in re.findall(r'(\w+)=(\S+)', line):
                    print('%-14s %s' % (key + ':', value))
        elif a.cmd == 'drives':
            for d in xb.drives():
                try:
                    fs = xb.freespace(d + ':\\')
                    print('%-12s %9s free of %9s' % (d + ':', human(fs['total_free']), human(fs['total'])))
                except XbdmError:
                    print('%-12s' % (d + ':'))
        elif a.cmd == 'ls':
            try:
                entries = xb.listdir(xpath(a.path))
            except XbdmError as e:
                if e.code == 414 and not xpath(a.path).endswith(':\\') and not xb.exists(xpath(a.path)):
                    raise Fail('%s does not exist' % a.path)     # consoles report a missing directory as 414
                raise
            for e in sorted(entries, key=lambda e: (not e['dir'], e['name'].lower())):
                when = time.strftime('%Y-%m-%d %H:%M', time.localtime(e['mtime'])) if e['mtime'] else ' ' * 16
                flags = ('d' if e['dir'] else '-') + ('r' if e['readonly'] else '-') + ('h' if e['hidden'] else '-')
                print('%s %12s  %s  %s%s' % (flags, '' if e['dir'] else e['size'],
                                             when, e['name'], '/' if e['dir'] else ''))
        elif a.cmd == 'get':
            src = xpath(a.remote)
            get_tree(xb, src, a.local or src.rstrip('\\').rsplit('\\', 1)[-1].rstrip(':') or 'download')
        elif a.cmd == 'put':
            dst = xpath(a.remote)
            if a.remote.endswith(('/', '\\')) or dst.endswith(':\\'):
                dst = xjoin(dst, os.path.basename(os.path.abspath(a.local)))
            put_tree(xb, a.local, dst)
        elif a.cmd == 'rm':
            path = xpath(a.path)
            if path.endswith(':\\'):
                raise Fail('refusing to delete a drive root')
            if xb.stat(path)['dir']:
                rm_tree(xb, path) if a.r else xb.delete(path, True)
            else:
                xb.delete(path)
        elif a.cmd == 'mkdir':
            xb.mkdir(xpath(a.path))
        elif a.cmd == 'mv':
            xb.rename(xpath(a.old), xpath(a.new))
        elif a.cmd == 'launch':
            target = xpath(a.xex)
            xb.launch(target)
            return 'Launched %s' % target
        elif a.cmd == 'reboot':
            if a.title:
                return 'Restarting %s' % xb.restart_title()
            xb.reboot(cold=not a.warm)
            return 'Soft reboot sent' if a.warm else 'Cold reboot sent'
        elif a.cmd == 'synctime':
            xb.sync_time()
            return 'Console clock set to %s' % time.strftime('%Y-%m-%d %H:%M:%S')
        elif a.cmd == 'attrib':
            path = xpath(a.path)
            want = {'r': None, 'h': None}
            for change in a.changes:
                if len(change) != 2 or change[0] not in '+-' or change[1] not in 'rh':
                    raise Fail('unknown attribute change %r (use +r, -r, +h or -h)' % change)
                want[change[1]] = change[0] == '+'
            if a.changes:
                xb.set_flags(path, readonly=want['r'], hidden=want['h'])
            e = xb.stat(path)
            print('%s%s  %s' % ('r' if e['readonly'] else '-', 'h' if e['hidden'] else '-', a.path))
        elif a.cmd == 'ram':
            if '1GB_RAM' not in xb.features():
                raise Fail('this console does not have switchable memory')
            if a.size:
                xb.set_ram_1gb(a.size == '1024')
                return 'Memory set to %s MB; cold reboot the console to apply' % a.size
            print('%d MB' % (1024 if xb.ram_1gb() else 512))
        elif a.cmd == 'screenshot':
            path = a.file
            if not path:
                try:
                    name = xb.dbgname()
                except OSError:
                    name = ''
                path = default_screenshot_path(name)
            w, h, rgb = xb.screenshot()
            if a.safe_area:
                rgb = draw_safe_area(w, h, rgb)
            write_png(path, w, h, rgb)
            print('%s (%dx%d)' % (path, w, h))
            return 'Screenshot saved to %s' % path
    finally:
        xb.close()
    return None


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        msg = run(a)
    except (Fail, XbdmError, ConnectionError, socket.timeout, ValueError, OSError) as e:
        if a.notify:
            notify('Xbox 360: %s failed' % a.cmd, str(e))
        sys.exit('error: %s' % e)
    if msg and a.cmd in ('default', 'remove', 'umount', 'reboot', 'synctime', 'ram', 'launch'):
        print(msg)
    if a.notify and msg:
        notify('Xbox 360', msg)
    return 0


if __name__ == '__main__':
    sys.exit(main())
