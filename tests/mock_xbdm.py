#!/usr/bin/env python3
"""Minimal fake XBDM console backed by a local directory, for testing.

usage: mock_xbdm.py ROOT [PORT]
Each sub-directory of ROOT is exposed as a drive.
"""
import os
import re
import shutil
import socket
import socketserver
import struct
import sys
import threading

ROOT = None
EPOCH = 11644473600


def ft(t):
    v = int((t + EPOCH) * 1e7)
    return v >> 32, v & 0xFFFFFFFF


def local(xp):
    drive, rest = xp.split(':', 1)
    p = os.path.join(ROOT, drive, *[x for x in rest.split('\\') if x])
    if not os.path.realpath(p).startswith(os.path.realpath(ROOT)):
        raise FileNotFoundError
    return p


def attrs(p):
    st = os.stat(p)
    ch, cl = ft(st.st_ctime)
    mh, ml = ft(st.st_mtime)
    size = 0 if os.path.isdir(p) else st.st_size
    s = 'sizehi=0x%x sizelo=0x%x createhi=0x%08x createlo=0x%08x changehi=0x%08x changelo=0x%08x' % (
        size >> 32, size & 0xFFFFFFFF, ch, cl, mh, ml)
    s += ' directory' if os.path.isdir(p) else ''
    flags = FLAGS.get(os.path.realpath(p), (0, 0))
    return s + (' readonly' if flags[0] else '') + (' hidden' if flags[1] else '')


FLAGS = {}      # real path -> (readonly, hidden)
STATE = {'ram': 'disabled'}


class H(socketserver.StreamRequestHandler):
    def say(self, s):
        if os.environ.get('MOCK_XBDM_LOG'):
            sys.stderr.write('> %s\n' % s)
        self.wfile.write(s.encode() + b'\r\n')

    def handle(self):
        self.say('201- connected')
        while True:
            line = self.rfile.readline()
            if not line:
                return
            line = line.decode().rstrip('\r\n')
            if os.environ.get('MOCK_XBDM_LOG'):
                sys.stderr.write('< %s\n' % line)
            cmd = line.split(' ', 1)[0].upper()
            args = {k.upper(): v.strip('"') for k, v in re.findall(r'(\w+)=("[^"]*"|\S+)', line)}
            try:
                if self.dispatch(cmd, line, args) == 'bye':
                    return
            except FileNotFoundError:
                self.say('402- file not found')
            except FileExistsError:
                self.say('410- file already exists')
            except OSError as e:
                self.say('411- directory not empty' if e.errno == 39 else '414- access denied')

    def dispatch(self, cmd, line, a):
        if cmd == 'DBGNAME':
            self.say('200- MockBox')
        elif cmd == 'SYSTEMINFO':
            self.say('202- multiline response follows')
            self.say('HDD=Enabled')
            self.say('Type=DevKit')
            self.say('Platform=Waternoose System=Jasper')
            self.say('.')
        elif cmd == 'DRIVELIST':
            self.say('202- multiline response follows')
            for d in sorted(os.listdir(ROOT)):
                self.say('drivename="%s"' % d)
            self.say('.')
        elif cmd == 'DRIVEFREESPACE':
            st = os.statvfs(ROOT)
            free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
            self.say('202- multiline response follows')
            self.say('freetocallerlo=0x%08x freetocallerhi=0x%08x totalbyteslo=0x%08x totalbyteshi=0x%08x '
                     'totalfreebyteslo=0x%08x totalfreebyteshi=0x%08x' % (
                         free & 0xFFFFFFFF, free >> 32, total & 0xFFFFFFFF, total >> 32,
                         free & 0xFFFFFFFF, free >> 32))
            self.say('.')
        elif cmd == 'DIRLIST':
            p = local(a['NAME'])
            if not os.path.isdir(p):
                self.say('414- access denied')      # what a real console says for a missing directory
                return
            names = os.listdir(p)
            self.say('202- multiline response follows')
            for n in names:
                self.say('name="%s" %s' % (n, attrs(os.path.join(p, n))))
            self.say('.')
        elif cmd == 'GETFILEATTRIBUTES':
            s = attrs(local(a['NAME']))
            self.say('202- multiline response follows')
            self.say(s)
            self.say('.')
        elif cmd == 'GETFILE':
            p = local(a['NAME'])
            data = b'' if os.path.isdir(p) else open(p, 'rb').read()    # a directory reads as empty
            self.say('203- binary response follows')
            self.wfile.write(struct.pack('<I', len(data)) + data)
        elif cmd == 'SENDFILE':
            p = local(a['NAME'])
            if not os.path.isdir(os.path.dirname(p)):
                raise FileNotFoundError
            n = int(a['LENGTH'], 0)
            self.say('204- send binary data')
            data = self.rfile.read(n)
            with open(p, 'wb') as f:
                f.write(data)
            if n == 0:
                # A real console creates the file and then never answers.
                self.rfile.read()
                return 'bye'
            self.say('200- OK')
        elif cmd == 'MKDIR':
            os.mkdir(local(a['NAME']))
            self.say('200- OK')
        elif cmd == 'DELETE':
            p = local(a['NAME'])
            if line.rstrip().upper().endswith(' DIR'):
                if os.listdir(p):
                    self.say('414- access denied')  # a real console's answer for a non-empty directory
                    return
                os.rmdir(p)
            else:
                os.remove(p)
            self.say('200- OK')
        elif cmd == 'RENAME':
            dst = local(a['NEWNAME'])
            if os.path.exists(dst):
                raise FileExistsError
            os.rename(local(a['NAME']), dst)
            self.say('200- OK')
        elif cmd == 'SETFILEATTRIBUTES':
            p = local(a['NAME'])
            t = ((int(a['CHANGEHI'], 0) << 32) | int(a['CHANGELO'], 0)) / 1e7 - EPOCH
            os.utime(p, (t, t))
            if 'READONLY' in a or 'HIDDEN' in a:
                FLAGS[os.path.realpath(p)] = (int(a.get('READONLY', 0)), int(a.get('HIDDEN', 0)))
            self.say('200- OK')
        elif cmd == 'XBEINFO':
            self.say('202- multiline response follows')
            self.say('timestamp=0x00000000 checksum=0x00000000')
            self.say('name="\\Device\\Harddisk0\\Partition1\\Apps\\Dash\\dash.xex"')
            self.say('.')
        elif cmd == 'ALTADDR':
            self.say('200- addr=0x7f000002')
        elif cmd == 'CONSOLETYPE':
            self.say('200- devkit')
        elif cmd == 'CONSOLEFEATURES':
            self.say('200- DEBUGGING 1GB_RAM')
        elif cmd == 'SETSYSTIME':
            with open(os.path.join(ROOT, '..', 'systime.log'), 'a') as f:
                f.write(line + '\n')
            self.say('200- OK')
        elif cmd == 'ADVMEM':
            what = line.split()[-1].lower()
            if what == 'status':
                self.say('200- ' + STATE['ram'])
            else:
                STATE['ram'] = 'enabled' if what == 'on' else 'disabled'
                self.say('200- OK')
        elif cmd == 'MAGICBOOT':
            with open(os.path.join(ROOT, '..', 'magicboot.log'), 'a') as f:
                f.write(line + '\n')
            self.say('200- OK')
        elif cmd == 'SCREENSHOT':
            w, h = 64, 48                      # linear, RGB, pixel = 0x00RRGGBB little-endian
            px = b''.join(struct.pack('<I', (x * 4) << 16 | (y * 5) << 8 | 0x40)
                          for y in range(h) for x in range(w))
            self.say('203- binary response follows')
            self.say('pitch=0x%x width=0x%x height=0x%x format=0x18280086 offsetx=0x0 offsety=0x0, '
                     'framebuffersize=0x%x sw=0x%x sh=0x%x colorspace=0x0' % (w * 4, w, h, len(px), w, h))
            self.wfile.write(px)
        elif cmd == 'BYE':
            self.say('200- bye')
            return 'bye'
        else:
            self.say('407- unknown command')


def udp(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('0.0.0.0', port))
    while True:
        data, src = s.recvfrom(512)
        # Like a real console: the wildcard reply carries no name, a lookup by
        # name is answered only by the console of that name.
        if data[:1] == b'\x03':
            s.sendto(b'\x02\x00', src)
        elif data[:1] == b'\x01' and data[2:2 + data[1]].lower() == b'mockbox':
            s.sendto(b'\x02\x07MockBox', src)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == '__main__':
    ROOT = os.path.abspath(sys.argv[1])
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 730
    threading.Thread(target=udp, args=(port,), daemon=True).start()
    Server(('0.0.0.0', port), H).serve_forever()
