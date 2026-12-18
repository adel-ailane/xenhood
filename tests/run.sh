#!/usr/bin/env bash
# End-to-end test against the mock console.
# usage: tests/run.sh [python]     (python needs pyfuse3 for the mount part)
set -u
PY=${1:-python3}
HERE=$(cd "$(dirname "$0")" && pwd)
W=$(mktemp -d)
PORT=7300
fail=0
ok()  { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
check() { local n=$1; shift; if "$@" >/dev/null 2>&1; then ok "$n"; else bad "$n"; fi; }
X() { "$PY" "$HERE/../xenhood.py" -H 127.0.0.1 -p $PORT "$@"; }

cd "$W"
export XDG_RUNTIME_DIR="$W/run" XDG_CONFIG_HOME="$W/config"
mkdir -p -m 700 "$XDG_RUNTIME_DIR"; mkdir -p "$XDG_CONFIG_HOME" "$W/Pics"
echo "XDG_PICTURES_DIR=\"$W/Pics\"" > "$XDG_CONFIG_HOME/user-dirs.dirs"
mkdir -p root/HDD/Games root/DEVKIT mnt
echo hello > root/HDD/hello.txt
head -c 3000000 /dev/urandom > root/HDD/Games/big.bin
python3 "$HERE/mock_xbdm.py" "$W/root" $PORT & MOCK=$!
trap 'fusermount3 -u "$W/mnt" 2>/dev/null; kill $MOCK 2>/dev/null; rm -rf "$W"' EXIT
sleep 0.7

check info        bash -c "$(declare -f X); PY=$PY HERE=$HERE PORT=$PORT; X info | grep -q MockBox"
check drives      bash -c "$(declare -f X); PY=$PY HERE=$HERE PORT=$PORT; X drives | grep -q HDD"
check ls          bash -c "$(declare -f X); PY=$PY HERE=$HERE PORT=$PORT; X ls /HDD/Games | grep -q '3000000.*big.bin'"
"$PY" "$HERE/../xenhood.py" add 127.0.0.1:$PORT >/dev/null
check add         grep -qx "MockBox=127.0.0.1:$PORT" "$XDG_CONFIG_HOME/xenhood/consoles.conf"
check consoles    bash -c "'$PY' '$HERE/../xenhood.py' consoles | grep -q 'MockBox.*saved'"
check saved-name  bash -c "'$PY' '$HERE/../xenhood.py' -H mockbox drives | grep -q HDD"
"$PY" "$HERE/../xenhood.py" default mockbox >/dev/null
check default-set bash -c "'$PY' '$HERE/../xenhood.py' default | grep -q 'MockBox (127.0.0.1:$PORT)'"
check default-use bash -c "'$PY' '$HERE/../xenhood.py' drives | grep -q HDD"
check default-url bash -c "'$PY' '$HERE/../xenhood.py' default xbdm://127.0.0.1:$PORT/HDD >/dev/null && grep -qx 127.0.0.1:$PORT '$XDG_CONFIG_HOME/xenhood/default'"
"$PY" "$HERE/../xenhood.py" add 10.255.255.1 Offline >/dev/null 2>&1
"$PY" "$HERE/../xenhood.py" remove offline; "$PY" "$HERE/../xenhood.py" remove 127.0.0.1
check remove      test ! -s "$XDG_CONFIG_HOME/xenhood/consoles.conf"
check default-gone test ! -e "$XDG_CONFIG_HOME/xenhood/default"
X get HDD:/Games/big.bin dl.bin;      check get         cmp dl.bin root/HDD/Games/big.bin
X put dl.bin HDD:/Games/up.bin;       check put         cmp dl.bin root/HDD/Games/up.bin
X mkdir HDD:/New;                     check mkdir       test -d root/HDD/New
: > empty.txt; timeout 10 "$PY" "$HERE/../xenhood.py" -H 127.0.0.1 -p $PORT put empty.txt HDD:/New/empty.txt
check put-empty   test -f root/HDD/New/empty.txt -a ! -s root/HDD/New/empty.txt
check ls-missing  bash -c "'$PY' '$HERE/../xenhood.py' -H 127.0.0.1 -p $PORT ls HDD:/nope 2>&1 | grep -q 'does not exist'"
rm -f root/HDD/New/empty.txt
X mv HDD:/hello.txt HDD:/New/hi.txt;  check mv          test -f root/HDD/New/hi.txt
X get HDD:/ dl;                       check get-tree    cmp dl/Games/big.bin root/HDD/Games/big.bin
X put dl DEVKIT:/copy;                check put-tree    diff -r dl root/DEVKIT/copy
X rm -r DEVKIT:/copy;                 check rm-tree     test ! -e root/DEVKIT/copy
if X rm HDD:/nope 2>/dev/null; then bad rm-missing; else ok rm-missing; fi
X launch HDD:/Games/default.xex; X reboot
check launch      grep -q 'magicboot title="HDD:\\Games\\default.xex" directory="HDD:\\Games"' magicboot.log
"$PY" "$HERE/../xenhood.py" launch "xbdm://127.0.0.1:$PORT/HDD/Games/url%20test.xex"
check launch-url  grep -q 'magicboot title="HDD:\\Games\\url test.xex" directory="HDD:\\Games"' magicboot.log
"$PY" "$HERE/../xenhood.py" --at "xbdm://127.0.0.1:$PORT/HDD" reboot --warm
check reboot-url  grep -qx 'magicboot' magicboot.log
check reboot      grep -qx 'magicboot COLD' magicboot.log
X reboot --title >/dev/null
check reboot-title grep -q 'magicboot title="\\Device\\Harddisk0\\Partition1\\Apps\\Dash\\dash.xex" directory="\\Device\\Harddisk0\\Partition1\\Apps\\Dash"' magicboot.log
check info        bash -c "$(declare -f X); PY=$PY HERE=$HERE PORT=$PORT; X info | grep -q 'Title address: *127.0.0.2' && X info | grep -q 'Running title:.*dash.xex'"
X synctime >/dev/null;                check synctime    grep -q 'setsystime clockhi=0x01d.* clocklo=0x.* tz=1' systime.log
X attrib HDD:/Games/big.bin +r +h >/dev/null
check attrib-set  bash -c "$(declare -f X); PY=$PY HERE=$HERE PORT=$PORT; X ls HDD:/Games | grep -q '^-rh .*big.bin'"
X attrib HDD:/Games/big.bin -r -h >/dev/null
check attrib-clear bash -c "$(declare -f X); PY=$PY HERE=$HERE PORT=$PORT; X attrib HDD:/Games/big.bin | grep -q '^--  '"
X ram 1024 >/dev/null;                check ram         bash -c "$(declare -f X); PY=$PY HERE=$HERE PORT=$PORT; X ram | grep -qx '1024 MB'"
X screenshot --safe-area safe.png >/dev/null; check safe-area bash -c '! cmp -s safe.png shot.png 2>/dev/null; file safe.png | grep -q "64 x 48"'
X screenshot >/dev/null;                check screenshot-xdg bash -c 'file "$0"/Pics/Screenshots/MockBox-*.png | grep -q "64 x 48"' "$W"
X screenshot shot.png >/dev/null;     check screenshot  bash -c 'file shot.png | grep -q "PNG image data, 64 x 48"'

if "$PY" -c 'import pyfuse3' 2>/dev/null; then
  X mount "$W/mnt" -b; sleep 1
  check fuse-ls       bash -c 'ls mnt | grep -q HDD && ls mnt/HDD/Games | grep -q big.bin'
  check fuse-read     cmp mnt/HDD/Games/big.bin root/HDD/Games/big.bin
  cp dl.bin mnt/HDD/New/copied.bin;  check fuse-write    cmp dl.bin root/HDD/New/copied.bin
  echo text > mnt/HDD/New/a.txt; echo more >> mnt/HDD/New/a.txt
  check fuse-append   bash -c '[ "$(cat root/HDD/New/a.txt)" = "$(printf "text\nmore")" ]'
  mv mnt/HDD/New/a.txt mnt/HDD/New/b.txt; check fuse-rename test -f root/HDD/New/b.txt
  echo new > mnt/HDD/New/c.txt; mv mnt/HDD/New/c.txt mnt/HDD/New/b.txt
  check fuse-replace  bash -c '[ "$(cat root/HDD/New/b.txt)" = new ]'
  mkdir mnt/HDD/d1 && rmdir mnt/HDD/d1; check fuse-mkdir-rmdir test ! -e root/HDD/d1
  check fuse-touch    timeout 10 touch mnt/HDD/New/touched.txt
  check fuse-notempty bash -c 'rmdir mnt/HDD/New 2>&1 | grep -qi "not empty"'
  rm -f mnt/HDD/New/touched.txt
  rm mnt/HDD/New/copied.bin;         check fuse-unlink   test ! -e root/HDD/New/copied.bin
  truncate -s 5 mnt/HDD/Games/up.bin; check fuse-truncate bash -c '[ $(stat -c %s root/HDD/Games/up.bin) = 5 ]'
  if cat mnt/HDD/missing 2>/dev/null; then bad fuse-enoent; else ok fuse-enoent; fi
  check fuse-statfs   bash -c 'df mnt/HDD | tail -1 | grep -q xbdm'
  fusermount3 -u mnt
  # default mount point under $XDG_RUNTIME_DIR, console picked from the mount
  printf 'XEX2....' > root/HDD/Games/default.xex
  X mount -b >/dev/null; sleep 1; D="$XDG_RUNTIME_DIR/xenhood/MockBox"
  check xdg-mount     test -f "$D/HDD/Games/big.bin"
  check mounts        bash -c "$PY '$HERE/../xenhood.py' mounts | grep -q '127.0.0.1:$PORT.*MockBox'"
  : > magicboot.log
  "$PY" "$HERE/../xenhood.py" launch "$D/HDD/Games/default.xex"
  check launch-local  grep -q 'magicboot title="HDD:\\Games\\default.xex"' magicboot.log
  "$PY" "$HERE/../xenhood.py" --at "$D/HDD" reboot --warm
  check reboot-at     grep -qx 'magicboot' magicboot.log
  "$PY" "$HERE/../xenhood.py" umount; sleep 1
  check xdg-umount    test ! -e "$D"
else
  echo "skip fuse tests (no pyfuse3 for $PY)"
fi
exit $fail
