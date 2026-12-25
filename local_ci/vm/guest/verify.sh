#!/bin/bash
# 虛擬機內的隔離檢查。以 root 執行。逐項印出 PASS／FAIL，任何一項失敗就以 1 結束。
# 要被擋下的目標由標準輸入逐行傳入（位址:埠），不放在參數，避免內網資訊進入 log 與程序清單。
set -uo pipefail
cpu= mem= disk= image= act_sha= blocked=()
while [ $# -gt 0 ]; do
  case "$1" in
    --cpu) cpu=$2 ;; --mem-gb) mem=$2 ;; --disk-gb) disk=$2 ;; --image) image=$2 ;;
    --act-sha256) act_sha=$2 ;;
    *) echo "不認得的參數：$1" >&2; exit 2 ;;
  esac
  shift 2
done
while IFS= read -r t; do t=${t//[$'\r ']/}; [ -z "$t" ] || blocked+=("$t"); done
[ -n "$cpu" ] && [ -n "$mem" ] && [ -n "$disk" ] && [ -n "$image" ] && [ -n "$act_sha" ] && [ ${#blocked[@]} -gt 0 ] \
  || { echo "參數不足" >&2; exit 2; }

act_tgz="$(dirname "$(readlink -f "$0")")/act.tar.gz"
fails=0
check() { # check <說明> <指令...>
  local name=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $name"; else echo "FAIL $name"; fails=$((fails + 1)); fi
}
not() { ! "$@"; }

uid=$(id -u ci-run)
token=$(mktemp /home/ci-ctl/probe.XXXXXX)
log=$(mktemp)
work=/home/ci-run
as_run() {
  (cd "$work" && runuser -u ci-run -- env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/home/ci-run \
    XDG_RUNTIME_DIR="/run/user/$uid" DOCKER_HOST="unix:///run/user/$uid/docker.sock" "$@")
}
# 這個資料夾歸 ci-run 所有，root 不在裡面建檔或 chown，否則可被換成符號連結來提權。
work=$(as_run mktemp -d /home/ci-run/probe.XXXXXX) || { echo "無法建立測試資料夾" >&2; exit 2; }
if [ -n "$(as_run docker ps -q)" ]; then echo "ci-run 還有容器在執行；檢查會暫時放寬防火牆，請先暫停工作" >&2; exit 2; fi
cleanup() {
  [ -n "${act_pid:-}" ] && kill "$act_pid" 2>/dev/null && wait "$act_pid" 2>/dev/null
  as_run docker network rm gsci-probe >/dev/null 2>&1
  as_run rm -rf "$work"
  rm -f "$token" "$log"
  nft -f /etc/nftables.conf || echo "FAIL 虛擬機防火牆沒有還原，請立即關閉虛擬機"
}
trap cleanup EXIT

# --- 虛擬機規格 ---
check "處理器數為 $cpu" test "$(nproc)" -eq "$cpu"
check "記憶體約 $mem GB" test "$(awk '/MemTotal/{print int($2/1048576)}' /proc/meminfo)" -ge $((mem - 3))
check "根磁碟約 $disk GB" test "$(df -BG --output=size / | tail -1 | tr -dc 0-9)" -ge $((disk * 9 / 10))
check "沒有掛載 Windows 資料夾" not grep -qE ' (9p|drvfs|cifs|virtiofs) ' /proc/mounts
check "IPv6 已關閉" test -z "$(ip -6 addr show scope global; ip -6 addr show scope link)"

# --- 帳號 ---
chown ci-ctl:ci-ctl "$token"; chmod 600 "$token"
check "ci-run 讀不到 ci-ctl 的檔案" not runuser -u ci-run -- cat "$token"
check "ci-run 不能使用 sudo" not runuser -u ci-run -- sudo -n true

# --- Docker ---
check "root 的 Docker 沒有執行" not systemctl is-active --quiet docker.service docker.socket
info=$(as_run docker info --format '{{json .}}' 2>/dev/null)
check "Docker 是 rootless 模式" jq -e '.SecurityOptions | any(test("rootless"))' <<<"$info"
check "cgroup v2 與 systemd" jq -e '.CgroupVersion == "2" and .CgroupDriver == "systemd"' <<<"$info"
check "取得測試映像" as_run docker pull -q "$image"
limits=$(as_run docker run --rm --cpus 1.5 --memory 256m "$image" cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max 2>/dev/null | tr '\n' ' ')
check "處理器與記憶體上限真的生效" test "$limits" = "150000 100000 268435456 "

# --- 容器網路：先證明能連外，再證明連不到內網 ---
check "建立專用網路" as_run docker network create gsci-probe
# 只有真的試過並連不上才印 BLOCKED；Docker 或指令本身出錯時兩者都沒有，不會被當成「已擋下」。
try='if timeout 6 bash -c "exec 3<>/dev/tcp/$0/$1" 2>/dev/null; then echo OPEN; else echo BLOCKED; fi'
tcp() { test "$(as_run docker run --rm --network gsci-probe "$image" bash -c "$try" "$2" "$3" 2>/dev/null)" = "$1"; }
direct() { test "$(bash -c "$try" "$2" "$3")" = "$1"; }
check "容器連得到 registry.npmjs.org" tcp OPEN registry.npmjs.org 443
check "容器連得到 github.com" tcp OPEN github.com 443
i=0
for t in "${blocked[@]}"; do
  i=$((i + 1))
  check "容器連不到內網目標 $i" tcp BLOCKED "${t%:*}" "${t##*:}"
  check "虛擬機連不到內網目標 $i" direct BLOCKED "${t%:*}" "${t##*:}"
done
self=$(ip -4 -o addr show scope global | awk '{sub("/.*", "", $4); print $4; exit}')
check "虛擬機的 SSH 有在監聽" direct OPEN "$self" 22
check "容器連不到虛擬機自己" tcp BLOCKED "$self" 22
check "封鎖測試後容器仍能連外" tcp OPEN github.com 443

# --- 主機端那一層：暫時清空虛擬機內的對外規則，只剩 Hyper-V 規則與主機防火牆 ---
# 這段期間沒有 PR 程式碼在執行；結束或中斷都會還原。
if nft flush chain inet gsci output; then
  check "只靠主機端規則時仍能連外" direct OPEN github.com 443
  i=0
  for t in "${blocked[@]}"; do
    i=$((i + 1))
    check "只靠主機端規則也連不到內網目標 $i" direct BLOCKED "${t%:*}" "${t##*:}"
  done
else
  check "能單獨測試主機端規則" false
fi
check "虛擬機防火牆已還原" nft -f /etc/nftables.conf
check "虛擬機防火牆規則存在" bash -c 'nft list chain inet gsci output | grep -q private4'

# --- act：用正式參數跑一個探測工作，檢查實際建立的容器 ---
check "act 雜湊正確" sha256sum -c --status <<<"$act_sha  $act_tgz"
if sha256sum -c --status <<<"$act_sha  $act_tgz"; then
  tar -xzf "$act_tgz" --no-same-owner -C /usr/local/bin act && chmod 755 /usr/local/bin/act
fi
as_run mkdir -p .github/workflows
as_run tee .github/workflows/probe.yml >/dev/null <<'YML'
on: pull_request
jobs:
  probe:
    runs-on: ubuntu-latest
    steps:
      - run: |
          test ! -e /var/run/docker.sock
          test ! -e /mnt/c
          test "$HEAD_EXPECTED" = "${{ github.event.pull_request.base.sha }}"
          sleep 15
        env:
          HEAD_EXPECTED: probe-base
YML
echo '{"pull_request":{"number":1,"base":{"sha":"probe-base"}}}' | as_run tee event.json >/dev/null
as_run git init -q
as_run git -c user.name=probe -c user.email=probe@example.invalid commit -q --allow-empty -m probe
act_args=(pull_request -W .github/workflows/probe.yml -e event.json -P "ubuntu-latest=$image"
  --container-daemon-socket - --network gsci-probe --container-options-policy restrict
  --pull=false --no-cache-server --rm)
as_run act "${act_args[@]}" > "$log" 2>&1 &
act_pid=$!
cid=
for _ in $(seq 30); do
  cid=$(as_run docker ps -q --filter network=gsci-probe | head -1)
  [ -n "$cid" ] && break
  kill -0 "$act_pid" 2>/dev/null || break
  sleep 1
done
check "act 有建立容器" test -n "$cid"
ins=$(as_run docker inspect "$cid" 2>/dev/null)
check "act 容器不是特權模式" jq -e '.[0].HostConfig.Privileged == false' <<<"$ins"
check "act 容器不使用主機網路" jq -e '.[0].HostConfig.NetworkMode == "gsci-probe"' <<<"$ins"
check "act 容器沒有掛 Docker socket" jq -e '.[0] | has("Mounts") and ([.Mounts[] | (.Source // ""), .Destination] | any(test("docker\\.sock")) | not)' <<<"$ins"
if wait "$act_pid"; then act_rc=0; else act_rc=$?; fi
act_pid=
check "act 探測工作成功" test "$act_rc" -eq 0
check "act 結束後沒有殘留容器" test -z "$(as_run docker ps -aq --filter network=gsci-probe)"
[ "$act_rc" -eq 0 ] || tail -15 "$log"

# --- 重開機後仍會生效 ---
check "防火牆開機自動載入" systemctl is-enabled --quiet nftables
check "ci-run 服務開機自動啟動" test -e /var/lib/systemd/linger/ci-run

echo "---"
if [ "$fails" -eq 0 ]; then echo "全部通過"; else echo "$fails 項失敗，停止並回報，不要放寬檢查"; exit 1; fi
