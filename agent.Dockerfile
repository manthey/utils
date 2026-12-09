FROM ubuntu:26.04

ARG PYTHON_VERSIONS="3.14 3.11 3.12 3.13 3.15"

# The CFLAGS is mainly so numcodecs compiles on python 3.14
ENV DEBIAN_FRONTEND=noninteractive \
    LANG=en_US.UTF-8 \
    PI_OFFLINE=1 \
    PI_SKIP_VERSION_CHECK=1 \
    PYENV_ROOT="/.pyenv" \
    CFLAGS="-std=gnu17 -march=native" \
    NPM_CONFIG_ALLOW_GIT=all \
    PATH="/.pyenv/bin:/.pyenv/shims:$PATH"

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      gir1.2-glib-2.0 \
      gpg \
      iso-codes \
      lsb-release \
      # as specified by \
      # https://github.com/pyenv/pyenv/wiki#suggested-build-environment \
      build-essential \
      cmake \
      curl \
      libffi-dev \
      liblzma-dev \
      libreadline-dev \
      libsqlite3-dev \
      tk-dev \
      wget \
      xz-utils \
      zlib1g-dev \
      # for curl \
      ca-certificates \
      # girder convenience \
      fuse3 \
      libfuse-dev \
      libfuse3-dev \
      libldap2-dev \
      libsasl2-dev \
      pandoc \
      # geojs convenience \
      imagemagick \
      mesa-utils \
      xvfb \
      # developer convenience \
      bash-completion \
      bsdmainutils \
      bzip2 \
      dirmngr \
      git \
      jq \
      less \
      locales \
      openssh-server \
      shellcheck \
      telnet \
      tmux \
      unzip \
      vim \
      # agent use \
      bc \
      fd-find \
      file \
      gdb \
      hyperfine \
      parallel \
      ripgrep \
      sqlite3 \
      strace \
      tree \
      xxd \
      zip \
      zstd \
      # testing convenience \
      fonts-dejavu \
      libmagic-dev \
      # testing \
      docker-cli \
      lsof \
      memcached \
      openjdk-17-jdk \
      optipng \
      rabbitmq-server \
      redis \
      xmlstarlet \
      # shrink docker image \
      rdfind \
      && \
    curl -fsSL https://pgp.mongodb.com/server-8.0.asc | gpg -o /usr/share/keyrings/mongodb-server-8.0.gpg --dearmor && \
    # change to "resolute" for 26.04 \
    echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-8.0.gpg ] https://repo.mongodb.org/apt/ubuntu noble/mongodb-org/8.0 multiverse" | tee /etc/apt/sources.list.d/mongodb-org-8.0.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends mongodb-org && \
    locale-gen en_US.UTF-8 && \
    find /usr/share/X11/locale -mindepth 1 -maxdepth 1 ! -name 'en_US*' ! -name 'C' ! -name 'en' -type d -exec rm -rf {} + && \
    find /usr/share/i18n -mindepth 1 ! -name 'en_US*' ! -name 'C' -type f -exec rm -f {} + && \
    rm -rf /usr/bin/pebble && \
    # ubuntu names fd fdfind \
    ln -s /usr/bin/fdfind /usr/local/bin/fd && \
    curl -L https://github.com/pyenv/pyenv-installer/raw/master/bin/pyenv-installer | bash && \
    find / -xdev -name __pycache__ -type d -exec rm -r {} \+ && \
    rm -rf /etc/ssh/ssh_host* && \
    rm -rf /usr/share/vim/vim91/doc/* /usr/share/vim/vim91/tutor/* /usr/share/doc && \
    UCTAGS_TAG=$(curl -fsSIL --retry 5 -o /dev/null -w '%{url_effective}' https://github.com/universal-ctags/ctags-nightly-build/releases/latest | sed 's#.*/tag/##') && \
    test -n "$UCTAGS_TAG" && \
    curl -fsSL --retry 5 --retry-all-errors "https://github.com/universal-ctags/ctags-nightly-build/releases/download/${UCTAGS_TAG}/uctags-${UCTAGS_TAG%%+*}-$(uname -m | sed 's/x86_64/linux-x86_64/;s/aarch64/linux-aarch64/').deb" -o /tmp/uctags.deb && \
    dpkg-deb --info /tmp/uctags.deb >/dev/null && \
    dpkg --force-architecture -i /tmp/uctags.deb && \
    rm /tmp/uctags.deb && \
    mkdir -p /usr/libexec/docker/cli-plugins && \
    BUILDX_LATEST=$(curl -fsSIL --retry 5 -o /dev/null -w '%{url_effective}' https://github.com/docker/buildx/releases/latest | sed 's#.*/tag/##') && \
    test -n "$BUILDX_LATEST" && \
    curl -fsSL --retry 5 --retry-all-errors "https://github.com/docker/buildx/releases/download/${BUILDX_LATEST}/buildx-${BUILDX_LATEST}.linux-$(dpkg --print-architecture)" -o /usr/libexec/docker/cli-plugins/docker-buildx && \
    chmod +x /usr/libexec/docker/cli-plugins/docker-buildx && \
    curl -fsSL "https://github.com/hadolint/hadolint/releases/latest/download/hadolint-Linux-$(uname -m | sed 's/aarch64/arm64/')" -o /usr/local/bin/hadolint && \
    chmod +x /usr/local/bin/hadolint && \
    hadolint --version && \
    apt-get clean && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* /var/cache/* && \
    rdfind -minsize 8192 -makehardlinks true -makeresultsfile false /usr && \
    rdfind -minsize 8192 -makehardlinks true -makeresultsfile false /var

RUN pyenv update && \
    pyenv install --list && \
    echo $PYTHON_VERSIONS | xargs -P `nproc` -n 1 pyenv install && \
    # ensure newest pip and setuptools for all python versions \
    echo $PYTHON_VERSIONS | xargs -n 1 bash -c 'pyenv global "${0}" && pip install -U setuptools pip' && \
    pyenv global $(pyenv versions --bare) && \
    find $PYENV_ROOT/versions -type d '(' -name '__pycache__' -o -name 'test' -o -name 'tests' ')' -exec rm -rfv '{}' + >/dev/null && \
    find $PYENV_ROOT/versions -type f '(' -name '*.py[co]' -o -name '*.exe' ')' -exec rm -fv '{}' + >/dev/null && \
    echo $PYTHON_VERSIONS | tr " " "\n" > $PYENV_ROOT/version && \
    find / -xdev -name __pycache__ -type d -exec rm -r {} \+ && \
    rm -rf /tmp/* /var/tmp/* /root/.cache/* && \
    find /.pyenv '(' -name '*.so' -o -name '*.a' -o -name '*.so.*' ')' -exec strip --strip-unneeded -p -D {} \; && \
    find /.pyenv -name 'libpython*.a' -delete && \
    chmod a+w /.pyenv/shims && \
    # This makes duplicate python library files hardlinks of each other \
    rdfind -minsize 8192 -makehardlinks true -makeresultsfile false /.pyenv

RUN for ver in $PYTHON_VERSIONS; do \
    pyenv local $ver && \
    python -m pip install --no-cache-dir -U pip && \
    python -m pip install --no-cache-dir tox wheel && \
    python -m pip install --no-cache-dir coverage && \
    pyenv local --unset; \
    done && \
    pyenv rehash && \
    find / -xdev -name __pycache__ -type d -exec rm -r {} \+ && \
    rm -rf /tmp/* /var/tmp/* && \
    rdfind -minsize 8192 -makehardlinks true -makeresultsfile false /.pyenv

# ENV PLAYWRIGHT_HOST_PLATFORM_OVERRIDE=ubuntu24.04-x64
RUN curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.4/install.sh | bash && \
    . ~/.nvm/nvm.sh && \
    nvm install 22 && \
    nvm alias default 22 && \
    npm install -g npm@latest && \
    npx playwright install-deps && \
    npx playwright install chromium --with-deps && \
    npx playwright install firefox --with-deps && \
    npx playwright install --with-deps && \
    apt-get clean && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/* /var/cache/* && \
    rdfind -minsize 8192 -makehardlinks true -makeresultsfile false /usr && \
    rdfind -minsize 8192 -makehardlinks true -makeresultsfile false /var

RUN usermod -aG rabbitmq ubuntu && \
    chmod -R 777 /var/lib/rabbitmq/mnesia && \
    chmod -R 777 /var/log/rabbitmq
COPY .vimrc /home/ubuntu/.vimrc
COPY cover.py /home/ubuntu/.local/bin/cover.py
RUN mkdir -p /run/sshd /home/ubuntu/.ssh && \
    chmod 700 /run/sshd /home/ubuntu/.ssh  && \
    sed -i 's/^#Port 22$/Port 2222/' /etc/ssh/sshd_config && \
    sed -i 's/^#PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config && \
    sed -i 's/^PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config && \
    /usr/bin/ssh-keygen -A
RUN chown -R ubuntu:ubuntu /home/ubuntu

# hadolint ignore=DL3066
USER ubuntu
WORKDIR /home/ubuntu
# hadolint ignore=SC2016
RUN curl -LsSf https://astral.sh/uv/install.sh | sh
ENV PATH="/home/ubuntu/.local/bin:/home/ubuntu/.nvm:/home/ubuntu/.env:$PATH:/home/ubuntu/.nvm/current" \
    NVM_DIR="/home/ubuntu/.nvm"
RUN curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.4/install.sh | bash && \
    . ~/.nvm/nvm.sh && \
    nvm install 22 && \
    nvm alias default 22 && \
    npm install -g npm@latest && \
    ln -s $(dirname $(which npm)) "$NVM_DIR/current"
# Put playwright's browsers on PATH under their usual names; chromium needs
# --no-sandbox because user namespaces are blocked in the container.
RUN cd /tmp && npx playwright install && \
    for f in ~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome; do chrome="$f"; done && \
    for f in ~/.cache/ms-playwright/firefox-*/firefox/firefox; do firefox="$f"; done && \
    test -x "$chrome" && test -x "$firefox" && \
    for name in chromium chromium-browser google-chrome; do \
      printf '#!/bin/sh\nexec "%s" --no-sandbox "$@"\n' "$chrome" > ~/.local/bin/$name && \
      chmod +x ~/.local/bin/$name; \
    done && \
    ln -sf "$firefox" ~/.local/bin/firefox && \
    chromium --headless --dump-dom 'data:text/html,ok' >/dev/null && \
    firefox --version
RUN uv venv --seed --no-project --python=python3.13 .env
RUN cat <<'EOF' > /home/ubuntu/.local/bin/start_services.sh
pkill redis-server
pkill mongod
pkill rabbitmq-server
pkill memcached
while ss -tuln | grep -q ":6379 "; do sleep 1; done
while ss -tuln | grep -q ":27017 "; do sleep 1; done
while ss -tuln | grep -q ":5672 "; do sleep 1; done
while ss -tuln | grep -q ":11211 "; do sleep 1; done
TMP="${TMPDIR:-/tmp}"
nohup redis-server --bind 0.0.0.0 --dir "$TMP" >"$TMP/redis.log" 2>&1 &
rm -rf "$TMP/db"
mkdir -p "$TMP/db"
nohup mongod --noauth --bind_ip_all --dbpath="$TMP/db" >"$TMP/mongo.log" 2>&1 &
nohup rabbitmq-server >"$TMP/rabbitmq.log" 2>&1 &
nohup memcached -d >"$TMP/memcached.log" 2>&1 &
EOF

RUN chmod a+x /home/ubuntu/.local/bin/start_services.sh
RUN uv tool install tox && \
    uv tool install pre-commit
RUN git config --global user.name "Container" && \
    git config --global user.email "container@example.com"
RUN uvx mini-swe-agent --help

RUN find /home/ubuntu -xdev -name mini_textbased.yaml -exec cp {} /home/ubuntu/.config/mini-swe-agent/mini.yaml \;
RUN cat <<'EOF' > /home/ubuntu/.config/mini-swe-agent/.env
MSWEA_CONFIGURED="true"
MSWEA_MODEL_NAME="ollama/qwen3.6:35b"
MSWEA_COST_TRACKING="ignore_errors"
MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT="10"
LITELLM_REQUEST_TIMEOUT="300000"
OLLAMA_API_BASE=http://host.docker.internal:11434
OPENAI_API_BASE=http://host.docker.internal:11434/v1
OPENAI_API_KEY=ollama
EOF

RUN cat <<'EOF' > /home/ubuntu/.local/bin/mswea.sh
#!/usr/bin/env bash
uvx --offline mini-swe-agent --model-class litellm_textbased -c ~/.config/mini-swe-agent/mini.yaml -c model.model_kwargs.timeout=300 -c environment.timeout=300 -c agent.max_consecutive_format_errors=7 -y -m openai/"$1" -t "$2" "${@:3}"
EOF

RUN chmod a+x /home/ubuntu/.local/bin/mswea.sh && \
    mswea.sh x x --help

RUN pip install --no-cache-dir pyyaml

COPY install_pi.sh /usr/local/bin/install_pi.sh

RUN . /usr/local/bin/install_pi.sh

RUN cat <<'EOF' >> /home/ubuntu/.bashrc
function truncate_current_directory () {
  echo -n "${PWD/#$HOME/\~}" | awk -F "/" '{
    if (length($0) > 32) {
    if (NF>4 && length($(NF-1)$NF) < 28) print $1 "/" $2 "/…/" $(NF-1) "/" $NF;
    else if (NF>3) print $1 "/" $2 "/…/" $NF;
    else print $1 "/…/" $NF; }
    else print $0;}'
}
function parse_git_branch () {
  git branch 2> /dev/null | sed -e '/^[^*]/d' -e 's/* \(.*\)/ (\1)/'
}
PS1='\h:$(truncate_current_directory)$(parse_git_branch)$ '
export LANG=en_US.UTF-8
export PI_OFFLINE=1
export PI_SKIP_VERSION_CHECK=1
export DISABLE_TELEMETRY=1
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
export PYENV_ROOT="/.pyenv"
export CFLAGS="-std=gnu17 -march=native"
export PATH="$HOME/.local/bin:$HOME/.nvm:$HOME/.env:$HOME/.env:/.pyenv/bin:/.pyenv/shims:$PATH"
set_node() { nvm use "$1" && ln -sfn "$(dirname "$(nvm which "$1")")" "$NVM_DIR/current" && hash -r; }
EOF

RUN cat <<'EOF' > /home/ubuntu/.tmux.conf
set -ga terminal-overrides ',xterm*:smcup@:rmcup@'

set -ga terminal-overrides ",*:Tc"
set -g default-terminal "$TERM"
set -ga update-environment "TERM"
EOF

# USER root
# Run like `docker exec -t model_card_docker bash -c "cd some_repo && uvx mini-swe-agent --model-class litellm_textbased -c ~/.config/mini-swe-agent/mini.yaml -c model.model_kwargs.timeout=300 -c environment.local.timeout=300 -t \"some requires\" -m openai/{model} -y < /dev/null | tee /tmp/agent.log"`
# docker build --force-rm -t manthey/agent -f agent.Dockerfile .
