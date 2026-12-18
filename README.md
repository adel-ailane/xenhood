# xenhood

Xbox 360 Neighbourhood for Linux.

Browse the drives of an Xbox 360 devkit (or a JTAG/RGH console running the
`xbdm` plugin), copy files both ways, launch `.xex` files, reboot, take
screenshots, and mount the console as a normal directory so any file manager
can use it.

It is an independent implementation of the client side of the XBDM protocol
(TCP/UDP port 730), the same one the Windows "Xbox 360 Neighborhood" shell
extension speaks. No Microsoft code or binaries are included or needed on the
PC.

## Console setup

* Devkit: nothing to do, XBDM is part of the system.
* JTAG/RGH: copy an `xbdm.xex` plugin to the console and load it as a
  DashLaunch plugin, then reboot.

## Install

Arch Linux:

    ./install-arch.sh
    sudo pacman -S --asdeps python-pyfuse3   # optional, for `xenhood mount`

Anywhere else:

    pip install .            # CLI only
    pip install '.[mount]'   # plus the FUSE mount (pyfuse3, needs libfuse3)

Or just run `./xenhood.py`; the CLI has no dependencies beyond Python 3.8+.

## Use

    xenhood discover                       # find consoles on the LAN
    xenhood add 192.168.1.50 [name]        # remember a console discovery cannot reach
    xenhood consoles                       # saved and discovered consoles
    xenhood remove <name-or-address>
    xenhood default MyDevkit               # console used when none is named; --unset to clear
    export X360_HOST=192.168.1.50          # or pass -H; a debug name works too

    xenhood info
    xenhood drives
    xenhood ls HDD:/Games
    xenhood get HDD:/Games/MyGame ./MyGame # files or whole directories
    xenhood put ./build HDD:/Games/MyGame
    xenhood mv HDD:/a.txt HDD:/b.txt
    xenhood rm -r HDD:/Games/Old
    xenhood launch HDD:/Games/MyGame/default.xex
    xenhood reboot [--warm]
    xenhood screenshot shot.png

    xenhood open                           # mount and show in the file manager
    xenhood mount -b                       # mount at $XDG_RUNTIME_DIR/xenhood/<name>
    xenhood mount ~/xbox                   # or anywhere you like (foreground; -b to detach)
    xenhood mounts
    xenhood umount                         # all consoles, or pass a mount point

Paths can be written `HDD:/dir/file`, `HDD:\dir\file` or `/HDD/dir/file`.
The console is chosen in this order: `-H`, `$X360_HOST`, the default console
(`xenhood default`), the mounted console if exactly one is mounted, then the
first console that answers discovery.

## Desktop integration

The mount is an ordinary directory, so Dolphin, Nautilus, Thunar and the rest
can browse it, drag files in and out, and open files in place.

Locations come from the freedesktop.org specifications, never fixed paths:

| What | Where |
|------|-------|
| default mount point | `$XDG_RUNTIME_DIR/xenhood/<console name>` |
| default screenshot file | `<XDG pictures dir>/Screenshots/<console>-<time>.png` |

Installed files:

* `xenhood.desktop`: an "Xbox 360 Neighbourhood" launcher that mounts the
  console and opens it. Its right-click menu has Take Screenshot, Soft Reboot,
  Cold Reboot and Unmount.
* A MIME type for `.xex` files (`application/x-xbox360-executable`).
* A Dolphin service menu: right-click an `.xex` inside the mount and choose
  "Launch on Xbox 360".

Optional, not installed by default because Dolphin would then show it on
every folder: `xenhood-console-servicemenu.desktop` adds an "Xbox 360"
submenu (screenshot, reboots, unmount) to folders. To enable it:

    install -Dm755 /usr/share/doc/xenhood/xenhood-console-servicemenu.desktop \
        -t "${XDG_DATA_HOME:-$HOME/.local/share}/kio/servicemenus/"

`--at PATH` selects the console whose mount contains `PATH`, and `--notify`
reports the result as a desktop notification; the menu entries use both.

## KDE: native `xbdm://` access (xenhood-kio)

`kio/` is a KIO worker, the same kind of plugin KDE uses for FTP and WebDAV.
With it installed, Dolphin, the file dialogs and every other KDE application
can open consoles directly, with no mount:

| URL | Shows |
|-----|-------|
| `xbdm:/` | consoles found on the network; also listed as "Xbox 360 Consoles" under Network in Dolphin |
| `xbdm://host/` | the drives of one console; `host` is an IP, a DNS name or the console's debug name |
| `xbdm://host/HDD/Games` | `HDD:\Games` |

Right-clicking a folder on a console offers an "Xbox 360" submenu with Take
Screenshot, Soft Reboot and Cold Reboot, and `.xex` files offer "Launch on
Xbox 360". These entries only appear on `xbdm://` locations and call the
`xenhood` command.

Consoles that discovery cannot reach (another subnet, a VPN, some Wi-Fi
networks) can be added by address: right-click in `xbdm:/` and choose
Xbox 360 → Add Console by Address…, or run `xenhood add <address>`. The same
menu has Set as Default Console; the default is marked with a star in the list.

KDE's own "Add Network Folder" wizard cannot be extended (its protocol list
is fixed in `plasma-desktop`), which is why consoles are added from the
context menu. They are
stored in `$XDG_CONFIG_HOME/xenhood/consoles.conf` and listed even while
switched off; deleting one from the list forgets it. The console list and a
console's drive list are read-only, so nothing can be created or pasted there.

How it behaves:

* One control connection per console is kept open and reused; a connection the
  console dropped while idle is reopened transparently.
* Downloads and copies from local files are streamed with progress; nothing is
  held in memory. Downloads to local files are written atomically.
* Uploads that KIO streams without a known size (saving from an application)
  are spooled to a temporary file first, because the console must be told the
  length up front.
* Existing files are only replaced when the application asks to overwrite, and
  a failed upload is removed rather than left half-written. No `.part` suffix
  is used: FATX limits names to 42 characters.
* Modification times are preserved in both directions; free space is reported
  per drive.
* The file type is taken from the name, never by downloading the file.

Build it on its own with:

    cmake -S kio -B build-kio -DCMAKE_INSTALL_PREFIX=/usr
    cmake --build build-kio && sudo cmake --install build-kio

It needs Qt 6, KIO and KI18n (KDE Frameworks 6) and extra-cmake-modules.
`install-arch.sh` builds and installs it as the separate `xenhood-kio` package.

## Limits

* XBDM as used here has no partial reads or writes. The mount downloads a file
  in full the first time it is read and uploads it in full when it is closed,
  so opening a 4 GB file to look at its header is slow.
* `df` on the mount shows all drives added together.
* One file cannot exceed 4 GB (32-bit length on the wire).
* No authentication (locked devkits with `AUTHUSER`/`KEYXCHG` are not
  supported).
* Screenshot decoding of tiled and 10-bit framebuffers follows the original
  client's logic but has only been tested against synthetic data.

## Tests

    tests/run.sh [python-with-pyfuse3]

runs the CLI and the mount against `tests/mock_xbdm.py`, a small fake console
backed by a temporary directory.

    tests/kio.sh build-kio

runs the KIO worker through `kioclient` against the same fake console.

## Protocol notes

Lines end in CRLF. The console greets with `201- connected`.

| Code | Meaning |
|------|---------|
| 200  | OK, single line |
| 202  | multiline response, terminated by a line containing `.` |
| 203  | binary response follows |
| 204  | send binary data now |
| 4xx  | error (402 not found, 410 exists, 411 not empty, 414 access denied) |

| Command | Notes |
|---------|-------|
| `DBGNAME`, `systeminfo` | console name and hardware info |
| `DRIVELIST` | `drivename="HDD"` per line |
| `DRIVEFREESPACE NAME="HDD:\"` | `freetocaller`, `totalbytes`, `totalfreebytes` as hi/lo pairs |
| `DIRLIST NAME="..."` | `name="..." sizehi= sizelo= createhi= createlo= changehi= changelo= [directory] [readonly] [hidden]`, times are FILETIME |
| `GETFILEATTRIBUTES NAME="..."` | same fields for one entry |
| `GETFILE NAME="..."` | 203, then u32 little-endian length, then the data |
| `SENDFILE NAME="..." LENGTH=0x...` | 204, send the data, then a final status line |
| `MKDIR`, `DELETE NAME="..." [DIR]`, `RENAME NAME= NEWNAME=`, `SETFILEATTRIBUTES` | |
| `magicboot title="..." directory="..."` | launch; bare `magicboot [COLD]` reboots |
| `screenshot` | 203, a header line (`pitch width height format offsetx offsety framebuffersize sw sh colorspace`), then the framebuffer |

Discovery is UDP broadcast to port 730: `03 00` asks every console,
`01 <len> <name>` asks for one by name; replies are `02 <len> <name>`.
