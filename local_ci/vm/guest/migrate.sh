#!/bin/bash
# 重建虛擬機時搬資料。以 root 執行。ci-run 的檔案與程序可能被 PR 程式動過，所以：
# 不搬它的鏡像、action 與工作資料夾；不靠它的程序判斷能不能重建；讀它的檔案時用它自己的身分。
set -euo pipefail
cd /
ctl=/var/lib/gsci
run=/home/ci-run/gs-ci
token=/home/ci-ctl/github-token
box=/home/ciadm/rebuild
uid=$(id -u ci-run)
manual() {   # 管理者手動啟動的執行。ci-run 自己的程序都在 user-<uid>.slice，無法移到別處冒充。
  local p g
  for p in $(pgrep -u ci-run || true); do
    g=$(cat "/proc/$p/cgroup" 2>/dev/null) || continue
    case "$g" in */user-"$uid".slice*|*/gsci-dispatcher.service*) ;; *) return 0 ;; esac
  done
  return 1
}
queue() {
  if [ -e $ctl/private/queue.db ]; then
    sudo -u ci-ctl sqlite3 $ctl/private/queue.db 'PRAGMA integrity_check; SELECT COUNT(*) FROM jobs; SELECT COUNT(*) FROM meta' | tr '\n' ,
  else echo -n none; fi
}
case "$1" in
  state)
    echo "enabled=$(systemctl is-enabled gsci-dispatcher 2>/dev/null || true)"
    echo "hold=$(local-ci status | jq -r .hold)" ;;
  same-config) cmp -s - <(tr -d '\r' < /etc/gs-ci/config.toml) ;;
  busy)
    n=0
    if [ "$(systemctl is-active gsci-dispatcher || true)" = active ]; then n=$(local-ci status | jq -e .running); fi
    if [ "$n" != 0 ] || manual; then echo yes; else echo no; fi ;;
  freeze)   # 停掉服務與 ci-run 的所有程序，之後的資料不會再變
    systemctl stop gsci-dispatcher
    systemctl stop "user@$uid.service" "user-$uid.slice"
    for _ in $(seq 20); do pkill -KILL -u ci-run || exit 0; sleep 0.5; done
    echo "ci-run 的程序停不下來" >&2; exit 1 ;;
  thaw) systemctl start "user@$uid.service"; ! systemctl is-enabled -q gsci-dispatcher || systemctl start gsci-dispatcher ;;
  export)
    ! pgrep -u ci-run >/dev/null || { echo "ci-run 還有程序在執行" >&2; exit 1; }
    rm -rf $box; install -d -m 0700 $box
    tar -C $ctl -cf $box/ctl.tar private log mirror.git
    # 只收真的資料夾與一般檔案；被換成符號連結的不搬。
    runuser -u ci-run -- bash -c 'cd "$1" && for d in results logs events; do [ ! -d $d ] || [ -L $d ] || find $d \( -type d -o -type f \) -readable -print0; done |
      tar --null --no-recursion -T - -cf -' _ $run > $box/run.tar
    if [ -e $token ]; then install -m 0600 $token $box/token; else : > $box/token; fi
    chown -R ciadm:ciadm $box
    echo "queue=$(queue) files=$(tar -tf $box/run.tar | grep -vc '/$' || true) token=$([ -s $box/token ] && echo yes || echo no)" ;;
  import)
    # 用各自的帳號解開，壓縮檔內容有問題也只影響那個帳號。
    (umask 0027; runuser -u ci-ctl -- tar -C $ctl -xf - private log mirror.git < $box/ctl.tar)
    chown -R ci-ctl:ci-run $ctl/mirror.git; chmod -R u=rwX,g=rX,o= $ctl/mirror.git; find $ctl/mirror.git -type d -exec chmod g+s {} +
    runuser -u ci-run -- mkdir -p $run
    runuser -u ci-run -- tar -C $run -xf - < $box/run.tar
    if [ -s $box/token ]; then install -o ci-ctl -g ci-ctl -m 0600 $box/token $token; fi
    n=0; for d in results logs events; do [ ! -d $run/$d ] || n=$((n + $(find $run/$d -type f | wc -l))); done
    echo "queue=$(queue) files=$n token=$([ -s $token ] && echo yes || echo no)" ;;
  clean) rm -rf $box ;;
  *) echo "不認得的指令" >&2; exit 2 ;;
esac
