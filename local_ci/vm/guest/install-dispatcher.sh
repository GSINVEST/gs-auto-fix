#!/bin/bash
# 以 root 執行。設定由標準輸入傳入，只在第一次安裝時寫入。任何一步失敗就停下。
set -euo pipefail
src=$(dirname "$(readlink -f "$0")")
settings=$(tr -d '\r')
state=$(systemctl is-active gsci-dispatcher || true)   # 等待自動重啟時是 activating，也不能裝
if [[ ! $state =~ ^(inactive|failed|unknown)$ ]] || pgrep -u ci-run -f 'gsci( |-exec)' >/dev/null; then
  echo "還有本地 CI 的工作在執行，請等它結束再安裝" >&2; exit 2
fi
visudo -cf "$src/gsci.sudoers" >/dev/null
python3 -B - "$src" <<'PY'
import pathlib, sys
for f in pathlib.Path(sys.argv[1], "gsci").glob("*.py"):   # 只檢查語法；不留 root 擁有的快取檔，否則下次安裝刪不掉
    compile(f.read_bytes(), f.name, "exec")
PY

# 先放好新版再換，中途失敗時舊版還在。
rm -rf /opt/gsci.new
install -d -m 0755 /opt/gsci.new /opt/gsci.new/gsci /opt/gsci.new/bin
install -m 0644 "$src"/gsci/*.py /opt/gsci.new/gsci/
install -m 0755 "$src/gsci-exec" /opt/gsci.new/bin/gsci-exec
rm -rf /opt/gsci.old
[ ! -e /opt/gsci ] || mv /opt/gsci /opt/gsci.old
mv /opt/gsci.new /opt/gsci
rm -rf /opt/gsci.old

install -d -m 0755 /etc/gs-ci
if [ -e /etc/gs-ci/config.toml ]; then
  echo "保留既有的 /etc/gs-ci/config.toml"
else
  (umask 022; printf '%s\n' "$settings" > /etc/gs-ci/config.toml.new)
  PYTHONPATH=/opt/gsci python3 -B -c 'from gsci import config; config.load("/etc/gs-ci/config.toml.new")'
  mv /etc/gs-ci/config.toml.new /etc/gs-ci/config.toml
fi
printf '[safe]\n\tdirectory = /var/lib/gsci/mirror.git\n' > /etc/gs-ci/gitconfig
chmod 0644 /etc/gs-ci/gitconfig

# mirror.git 的群組是 ci-run 並讓新檔沿用，ci-run 才能讀、但不能寫。
install -d -o ci-ctl -g ci-ctl -m 0755 /var/lib/gsci /var/lib/gsci/public
install -d -o ci-ctl -g ci-ctl -m 0700 /var/lib/gsci/private
install -d -o ci-ctl -g ci-ctl -m 0750 /var/lib/gsci/log
install -d -o ci-ctl -g ci-run -m 2750 /var/lib/gsci/mirror.git

install -m 0440 "$src/gsci.sudoers" /etc/sudoers.d/gsci
install -m 0755 "$src/local-ci" /usr/local/bin/local-ci
install -m 0644 "$src/gsci-dispatcher.service" /etc/systemd/system/gsci-dispatcher.service
systemctl daemon-reload
token=/home/ci-ctl/github-token
if [ -e "$token" ]; then chown ci-ctl:ci-ctl "$token"; chmod 0600 "$token"; else echo "還沒有 token，服務無法啟動：$token"; fi
echo "已安裝。服務狀態：$(systemctl is-enabled gsci-dispatcher 2>/dev/null || true)（預設不啟用）"
