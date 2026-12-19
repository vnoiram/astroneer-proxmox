ARG BASE_IMAGE=debian:trixie-slim
FROM ${BASE_IMAGE}
ARG WINE_VERSION=
ARG STEAMCMD_SHA256=
ARG WINE_KEY_FPR=D43F640145369C51D786DDEA76F1A20FF987672F
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# WineHQ recommends are installed deliberately (Wine runtime dependencies).
# hadolint ignore=DL3015
RUN set -eu; test "$(dpkg --print-architecture)" = amd64; grep -qx 'ID=debian' /etc/os-release; grep -qx 'VERSION_CODENAME=trixie' /etc/os-release; \
    dpkg --add-architecture i386; apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl gpg python3 tini util-linux lib32gcc-s1 lib32stdc++6 xvfb xauth libgnutls30t64 fonts-liberation tzdata; \
    install -d -m 0755 /etc/apt/keyrings; \
    curl --fail --show-error --silent --location --connect-timeout 20 --max-time 300 --proto-redir '=https' --proto '=https' https://dl.winehq.org/wine-builds/winehq.key -o /tmp/winehq.key; \
    gpg --batch --no-autostart --show-keys --with-colons /tmp/winehq.key | awk -F: '$1=="fpr" && !found {print $10; found=1}' | grep -Fx "$WINE_KEY_FPR"; \
    mkdir -m 0700 /tmp/wine-keyring; \
    gpg --batch --no-autostart --homedir /tmp/wine-keyring --import /tmp/winehq.key; \
    gpg --batch --no-autostart --homedir /tmp/wine-keyring --export "$WINE_KEY_FPR" > /etc/apt/keyrings/winehq.gpg; \
    chmod 0644 /etc/apt/keyrings/winehq.gpg; test -s /etc/apt/keyrings/winehq.gpg; \
    printf 'deb [signed-by=/etc/apt/keyrings/winehq.gpg] https://dl.winehq.org/wine-builds/debian/ trixie main\n' > /etc/apt/sources.list.d/winehq.list; \
    apt-get update; \
    apt-get install -y --install-recommends "winehq-stable${WINE_VERSION:+=$WINE_VERSION}"; \
    wine --version; dpkg --compare-versions "$(wine --version | sed 's/^wine-//')" ge 10.6; \
    dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libgnutls30t64:amd64)" ge 3.8.3; \
    dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libgnutls30t64:i386)" ge 3.8.3; \
    mkdir -p /opt/steam-bootstrap /opt/astro; \
    curl --fail --show-error --silent --location --connect-timeout 20 --max-time 300 --proto-redir '=https' --proto '=https' https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz -o /tmp/steamcmd.tar.gz; \
    sha256sum /tmp/steamcmd.tar.gz | tee /opt/astro/steamcmd.sha256; \
    if [ -n "$STEAMCMD_SHA256" ]; then [[ "$STEAMCMD_SHA256" =~ ^[a-fA-F0-9]{64}$ ]]; printf '%s  /tmp/steamcmd.tar.gz\n' "$STEAMCMD_SHA256" | sha256sum -c -; fi; \
    python3 -c 'import tarfile; tarfile.open("/tmp/steamcmd.tar.gz").extractall("/opt/steam-bootstrap",filter="data")'; \
    chmod -R a+rX /opt/steam-bootstrap; \
    dpkg-query -W > /opt/astro/packages.tsv; \
    rm -rf /var/lib/apt/lists/* /tmp/winehq.key /tmp/wine-keyring /tmp/steamcmd.tar.gz; \
    groupadd -g 10000 astro; useradd -u 10000 -g 10000 -d /data/home -s /bin/bash astro; \
    install -d -o astro -g astro -m 0700 /data; \
    install -d -o root -g root -m 1777 /tmp/.X11-unix
# The kit's own launcher: Python standard library only, no pip packages.
COPY local/ /opt/astro/launcher/
RUN set -eu; test -f /opt/astro/launcher/astro_launcher.py; test -f /opt/astro/launcher/run.py; \
    python3 -m compileall -q /opt/astro/launcher; \
    chown -R root:root /opt/astro; chmod -R a+rX,a-w /opt/astro/launcher; \
    printf '#!/bin/sh\nunset PYTHONPATH PYTHONHOME LD_PRELOAD LD_LIBRARY_PATH\nexport PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin ASTRO_DATA=/data STEAMCMD=/data/steamcmd/steamcmd.sh HOME=/data/home WINEPREFIX=/data/wine WINEDEBUG=-all WINEDLLOVERRIDES=mscoree,mshtml= LANG=C.UTF-8 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1\nexec /usr/bin/python3 -s /opt/astro/launcher/run.py "$@"\n' > /usr/local/bin/astro-local; chmod 0755 /usr/local/bin/astro-local
ENV LANG=C.UTF-8 HOME=/data/home WINEPREFIX=/data/wine WINEDEBUG=-all WINEDLLOVERRIDES=mscoree,mshtml= PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10000:10000
WORKDIR /
EXPOSE 7777/udp
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/astro-local"]
CMD ["run"]
