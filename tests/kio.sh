#!/usr/bin/env bash
# End-to-end test of the KIO worker through kioclient, against the mock console.
# usage: tests/kio.sh BUILD_DIR      (the cmake build directory of kio/)
set -u
BUILD=$(cd "${1:?usage: tests/kio.sh BUILD_DIR}" && pwd)
HERE=$(cd "$(dirname "$0")" && pwd)
W=$(mktemp -d)
PORT=7310
U="xbdm://127.0.0.1:$PORT"
export QT_PLUGIN_PATH="$BUILD/bin${QT_PLUGIN_PATH:+:$QT_PLUGIN_PATH}"
export QT_QPA_PLATFORM=offscreen XENHOOD_DISCOVERY_PORT=$PORT
export XDG_CONFIG_HOME="$W/config"
fail=0
ok()  { echo "ok   $1"; }
bad() { echo "FAIL $1"; fail=1; }
check() { local n=$1; shift; if "$@" >/dev/null 2>&1; then ok "$n"; else bad "$n"; fi; }
refuse() { local n=$1; shift; if "$@" >/dev/null 2>&1; then bad "$n"; else ok "$n"; fi; }
K() { kioclient --noninteractive "$@"; }

cd "$W"
mkdir -p root/HDD/Games root/DEVKIT
echo hello > root/HDD/hello.txt
head -c 3000000 /dev/urandom > root/HDD/Games/big.bin
touch -d '2020-05-06 07:08:09' root/HDD/Games/big.bin
python3 "$HERE/mock_xbdm.py" "$W/root" $PORT & MOCK=$!
trap 'kill $MOCK 2>/dev/null; rm -rf "$W"' EXIT
sleep 0.7

check discover      bash -c "kioclient --noninteractive ls xbdm:/ | grep -q MockBox"
check drives        bash -c "kioclient --noninteractive ls $U/ | grep -qx HDD"
check ls            bash -c "kioclient --noninteractive ls $U/HDD/Games | grep -qx big.bin"
check stat-file     bash -c "kioclient --noninteractive stat $U/HDD/Games/big.bin | grep -q 3000000"
check stat-dir      bash -c "kioclient --noninteractive stat $U/HDD/Games | grep -qi directory"
refuse stat-missing K stat $U/HDD/nope
check cat           bash -c "[ \"\$(kioclient --noninteractive cat $U/HDD/hello.txt)\" = hello ]"
K cat $U/HDD/Games/big.bin > cat.bin 2>/dev/null;       check get-stream    cmp cat.bin root/HDD/Games/big.bin
K copy $U/HDD/Games/big.bin "file://$W/dl.bin";         check copy-to-local cmp dl.bin root/HDD/Games/big.bin
check keeps-mtime   bash -c '[ "$(date -r dl.bin +%Y-%m-%d)" = 2020-05-06 ]'
K copy "file://$W/dl.bin" $U/HDD/Games/up.bin;          check copy-from-local cmp dl.bin root/HDD/Games/up.bin
refuse no-overwrite K copy "file://$W/dl.bin" $U/HDD/Games/up.bin
K mkdir $U/HDD/New;                                     check mkdir         test -d root/HDD/New
refuse mkdir-exists K mkdir $U/HDD/New
K move $U/HDD/hello.txt $U/HDD/New/hi.txt;              check rename        test -f root/HDD/New/hi.txt
K copy $U/HDD/New/hi.txt $U/DEVKIT/hi2.txt;             check remote-copy   cmp root/HDD/New/hi.txt root/DEVKIT/hi2.txt
mkdir -p tree/sub; echo a > tree/a.txt; echo b > tree/sub/b.txt
K copy "file://$W/tree" $U/DEVKIT/tree;                 check copy-tree     diff -r tree root/DEVKIT/tree
K copy $U/DEVKIT/tree "file://$W/back";                 check fetch-tree    diff -r tree back
K remove $U/DEVKIT/tree;                                check remove-tree   test ! -e root/DEVKIT/tree
K remove $U/HDD/Games/up.bin;                           check remove        test ! -e root/HDD/Games/up.bin
: > empty.txt; timeout 20 kioclient --noninteractive copy "file://$W/empty.txt" $U/HDD/New/empty.txt
check put-empty     test -f root/HDD/New/empty.txt -a ! -s root/HDD/New/empty.txt
refuse ls-missing   K ls $U/HDD/nope
refuse cat-dir      K cat $U/HDD/New
refuse get-missing  K cat $U/HDD/nope
refuse bad-host     K ls xbdm://127.0.0.1:1/
# consoles added by hand
mkdir -p "$XDG_CONFIG_HOME/xenhood"
printf 'LabKit=127.0.0.1:%s\nOffline=10.255.255.1\n' $PORT > "$XDG_CONFIG_HOME/xenhood/consoles.conf"
K ls xbdm:/ > list.txt 2>/dev/null
check saved-listed  bash -c 'grep -qx LabKit list.txt && grep -qx Offline list.txt'
check saved-name    bash -c "kioclient --noninteractive ls xbdm://labkit/ | grep -qx HDD"
refuse root-mkdir   K mkdir xbdm:/NewFolder
refuse drives-mkdir K mkdir $U/NewDrive
K remove xbdm://10.255.255.1/;                          check forget        bash -c '! grep -q Offline "$XDG_CONFIG_HOME/xenhood/consoles.conf" && grep -q LabKit "$XDG_CONFIG_HOME/xenhood/consoles.conf"'
exit $fail
