# gs-ci-runner：對齊 GitHub 的 ubuntu-26.04 映像 20261214.36.1（目標 repo 最後一次成功執行所用的版本）。
# 只裝三個 workflow 用得到的東西。改版本時一起更新雜湊，並重跑重播集。
FROM ubuntu@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

ARG NODE_VERSION=24.24.0
ARG NODE_SHA256=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
ARG PYTHON_VERSION=3.12.16
ARG PYTHON_BUILD=40260402378
ARG PYTHON_SHA256=635e1e2c9914bf144c977d6d14d8b6aaee2e3edcd7681d171e314016c73168f7
ARG RUSTUP_VERSION=1.29.3
ARG RUSTUP_SHA256=b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55
ARG RUST_VERSION=1.100.1

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
ENV LANG=C.UTF-8 RUNNER_TOOL_CACHE=/opt/hostedtoolcache AGENT_TOOLSDIRECTORY=/opt/hostedtoolcache

RUN export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -q; \
    apt-get install -y -q --no-install-recommends \
      7zip acl aria2 autoconf automake bind9-dnsutils binutils bison brotli build-essential bzip2 ca-certificates \
      coreutils curl dbus dpkg-dev fakeroot file findutils flex fonts-noto-color-emoji g++ gcc git gnupg2 iproute2 \
      iputils-ping jq libcrypt-dev libicu-dev libnss3-tools libsqlite3-dev libssl-dev libtool libyaml-dev locales lsb-release \
      lz4 m4 make net-tools netcat-openbsd openssh-client parallel patchelf pigz pkg-config procps python3 python3-dev \
      python3-pip python3-venv python-is-python3 rsync shellcheck sqlite3 sudo tar time tree tzdata unzip wget xvfb \
      xz-utils zip zstd \
      libwebkit2gtk-4.1-dev libgtk-3-dev libayatana-appindicator3-dev librsvg2-dev libdbus-1-dev; \
    rm -rf /var/lib/apt/lists/*; \
    printf '[global]\nbreak-system-packages = true\n' > /etc/pip.conf

# Ubuntu 伺服器映像（GitHub 的映像以它為底）自帶的 Python 函式庫。測試會依有沒有安裝而走不同的路，例如 jsonschema。
RUN export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -q; \
    apt-get install -y -q --no-install-recommends \
      python3-attr python3-autocommand python3-automat python3-babel python3-bcrypt python3-blinker python3-boto3 \
      python3-botocore python3-certifi python3-chardet python3-click python3-configobj python3-constantly \
      python3-cryptography python3-dateutil python3-hamcrest python3-httplib2 python3-hyperlink python3-idna \
      python3-incremental python3-inflect python3-jaraco.context python3-jaraco.functools python3-jaraco.text \
      python3-jinja2 python3-jmespath python3-json-pointer python3-jsonpatch python3-jsonschema \
      python3-jsonschema-specifications python3-jwt python3-linkify-it python3-magic python3-markdown-it \
      python3-markupsafe python3-mdurl python3-more-itertools python3-netaddr python3-netifaces python3-oauthlib \
      python3-openssl python3-packaging python3-passlib python3-pexpect python3-pkg-resources python3-ptyprocess \
      python3-pyasn1 python3-pyasn1-modules python3-pygments python3-pyparsing python3-referencing python3-requests \
      python3-rich python3-rpds-py python3-s3transfer python3-serial python3-service-identity python3-setuptools \
      python3-six python3-twisted python3-typeguard python3-typing-extensions python3-uc-micro python3-urllib3 \
      python3-yaml python3-zipp python3-zope.interface; \
    rm -rf /var/lib/apt/lists/*

# GitHub 的映像有裝 Git LFS 並設成全系統生效；少了它，LFS 檔取不出來的錯誤在本地會測不到。
RUN export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -q; \
    apt-get install -y -q --no-install-recommends git-lfs; \
    git lfs install --system --skip-repo; \
    test "$(git config --system filter.lfs.required)" = true; \
    rm -rf /var/lib/apt/lists/*

# GitHub 的工作以一般使用者 runner（可免密碼 sudo）執行；用 root 跑會讓檔案權限類的測試結果不同。
RUN useradd -m -u 1001 -s /bin/bash runner; \
    echo 'runner ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/runner; chmod 0440 /etc/sudoers.d/runner

# setup-node、setup-python 會先在這裡找，找到就不下載。
RUN cd /tmp; \
    curl -fsSLo node.tar.xz "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz"; \
    echo "${NODE_SHA256}  node.tar.xz" | sha256sum -c -; \
    d="$RUNNER_TOOL_CACHE/node/${NODE_VERSION}/x64"; mkdir -p "$d"; \
    tar -xJf node.tar.xz -C "$d" --strip-components=1 --no-same-owner; touch "$d.complete"; \
    for b in node npm npx corepack; do [ ! -e "$d/bin/$b" ] || ln -s "$d/bin/$b" "/usr/local/bin/$b"; done; \
    curl -fsSLo python.tar.gz "https://github.com/actions/python-versions/releases/download/${PYTHON_VERSION}-${PYTHON_BUILD}/python-${PYTHON_VERSION}-linux-26.04-x64.tar.gz"; \
    echo "${PYTHON_SHA256}  python.tar.gz" | sha256sum -c -; \
    mkdir py; tar -xzf python.tar.gz -C py --no-same-owner; (cd py && bash ./setup.sh); \
    test -e "$RUNNER_TOOL_CACHE/Python/${PYTHON_VERSION}/x64.complete"; \
    rm -rf /tmp/*; chmod -R go+rX,go-w "$RUNNER_TOOL_CACHE"

USER runner
WORKDIR /home/runner
ENV PATH=/home/runner/.cargo/bin:/home/runner/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN curl -fsSLo /tmp/rustup-init "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/x86_64-unknown-linux-gnu/rustup-init"; \
    echo "${RUSTUP_SHA256}  /tmp/rustup-init" | sha256sum -c -; \
    chmod +x /tmp/rustup-init; \
    /tmp/rustup-init -y --no-modify-path --profile minimal --component rustfmt --default-toolchain "${RUST_VERSION}"; \
    rm /tmp/rustup-init
