#!/bin/bash
# 在虛擬機內以 root 執行：建立映像、匯出唯讀工具快取、驗證版本，最後寫出 /srv/gs-ci/image.json。
# 任何一步失敗就停下，不更新 image.json。
# build.sh --load <檔案> <映像 ID>：重建虛擬機時載入先前存好的同一份映像，不重新建立。
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
tag=gs-ci-runner:latest
out=/srv/gs-ci
uid=$(id -u ci-run)
run() {
  (cd /home/ci-run && runuser -u ci-run -- env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/home/ci-run \
    XDG_RUNTIME_DIR="/run/user/$uid" DOCKER_HOST="unix:///run/user/$uid/docker.sock" "$@")
}
install -d -m 0755 "$out"

if [ "${1:-}" = --load ]; then
  run docker load -q < "$2"
  id=$(run docker image inspect -f '{{.Id}}' "$tag")
  [ "$id" = "$3" ] || { echo "載入的映像和紀錄不同，停止" >&2; exit 1; }
else
  # 用標準輸入傳 Dockerfile，不需要讓 ci-run 讀這個資料夾。
  run docker build --progress=plain -t "$tag" - < "$here/Dockerfile"
  id=$(run docker image inspect -f '{{.Id}}' "$tag")
fi

# act 固定把名為 act-toolcache 的 volume 掛成可寫，而且所有工作共用；一個 PR 就能影響下一個。
# 改成 root 擁有的資料夾加唯讀掛載。工作執行中換掉它會壞，所以有容器時不做。
[ -z "$(run docker ps -q)" ] || { echo "還有工作在執行，請先暫停再重建映像" >&2; exit 1; }
new=$(mktemp -d "$out/toolcache.XXXXXX")
trap 'rm -rf "$new"' EXIT
run docker run --rm --network none "$id" tar -C /opt/hostedtoolcache -cf - . | tar -xf - -C "$new" --no-same-owner
chmod 0755 "$new"
run docker volume rm -f act-toolcache >/dev/null
rm -rf "$out/toolcache"
mv "$new" "$out/toolcache"
run docker volume create --driver local --opt type=none --opt "device=$out/toolcache" --opt o=bind,ro act-toolcache >/dev/null

probe() { run docker run --rm --network none -v act-toolcache:/opt/hostedtoolcache "$id" bash -c "$1"; }
if probe 'sudo touch /opt/hostedtoolcache/x' 2>/dev/null || [ -e "$out/toolcache/x" ]; then
  echo "工具快取可以被寫入，停止" >&2; exit 1
fi
probe 'set -e
  test "$(id -un)" = runner; sudo -n true
  t=/opt/hostedtoolcache
  jq -n --arg rustc "$(rustc --version)" --arg cargo "$(cargo --version)" --arg node "$(node --version)" --arg npm "$(npm --version)" \
    --arg python "$(python3 --version)" --arg python312 "$($t/Python/3.12.*/x64/bin/python --version)" --arg git "$(git --version)" --arg git_lfs "$(git lfs version)" \
    --arg webkit "$(pkg-config --modversion webkit2gtk-4.1)" "\$ARGS.named"' > "$out/tools.tmp"
jq --arg id "$id" --arg df "$(sha256sum "$here/Dockerfile" | cut -d' ' -f1)" \
  '{schema: "gs-ci-image/1", image_id: $id, dockerfile_sha256: $df, tools: .}' "$out/tools.tmp" > "$out/image.tmp"
rm "$out/tools.tmp"
chmod 0644 "$out/image.tmp"
mv "$out/image.tmp" "$out/image.json"
cat "$out/image.json"
