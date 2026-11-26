FROM frolvlad/alpine-glibc:alpine-3.22_glibc-2.42

# Build context is the repository root (see docker-compose.yml), so paths
# below are relative to it: vulpes/... for the image sources, applications/,
# icons/ and vulpkg/ for the defaults baked into the image.

# Installing required packages for minimal functioning
RUN apk add --no-cache curl sudo xvfb dbus-x11 xfce4 lxterminal bash screen python3 python3-dev py3-pip pwgen websockify bind-tools xfce4-terminal openssh shadow wireshark nginx

# Copying scripts to the container
COPY vulpes/run.sh /run.sh
RUN chmod +x /run.sh
COPY vulpes/setup /etc/setup
#RUN cp /etc/setup/xinitrc /etc/xinitrc

## User creation
RUN addgroup -S vulpes
RUN adduser -S vulpes -G vulpes -s /bin/bash
RUN usermod -aG wireshark vulpes
RUN echo '%wheel ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/wheel
RUN adduser vulpes wheel
RUN echo "vulpes:vulpes" | chpasswd

# Copying config files
COPY vulpes/setup/bashrc /home/vulpes/.bashrc

# Installing additional packages
RUN apk add $(cat /etc/setup/.defaultpackages)
RUN curl -s https://ohmyposh.dev/install.sh | bash -s
RUN cp /root/.local/bin/oh-my-posh /bin/
#RUN oh-my-posh font install 0xProto

## User home permissions
RUN chown -R "vulpes:vulpes" "/home/vulpes"

# WebOS Setup
# libnotify: Firefox (and other GTK apps) send desktop notifications through it;
# apps.py receives them on D-Bus and shows them in the web UI.
RUN apk add --no-cache xclip musl-dev openssl-dev openssl py3-virtualenv git libnotify nss-tools

# caido-trust-ca: trusts the Caido CA in every Firefox profile (certutil is in nss-tools)
COPY vulpes/bin/caido-trust-ca /usr/local/bin/caido-trust-ca
RUN chmod 755 /usr/local/bin/caido-trust-ca

# Defaults baked into the image. They live outside every mount point, so an
# empty or missing ./applications, ./icons or ./vulpkg on the host only ADDS
# (or overrides) entries, it never hides these.
COPY applications /usr/share/vulpes/applications
COPY icons /usr/share/vulpes/icons
COPY vulpkg /usr/share/vulpes/repo

# The Python env lives in the image, not in /home/vulpes: home is a persistent
# volume, and an env inside it would stay frozen at its first build.
RUN mkdir -p /opt/vulpes-env && chown vulpes:vulpes /opt/vulpes-env
RUN ln -s /opt/vulpes-env/bin/vulpkg /usr/bin/vulpkg

#RUN chmod -R 777 /var/lib/vulpkg/ && chmod -R 777 /opt/vulpkg/

# SSHD setup
RUN ssh-keygen -A

# NGINX setup
COPY vulpes/nginx.conf /etc/nginx/nginx.conf

# I would like to do this as vulpes but it is not possible with docker as of today, COPY is made as root
COPY vulpes/WebOS /opt/webos

COPY vulpes/WebOS/xterm_rs /opt/webos/xterm_rs

RUN chown -R vulpes:vulpes /opt/webos

USER vulpes

# Setting up bash as default shell in tmux
RUN echo -e 'set -g default-terminal "screen-256color"\nset-option -g default-shell /bin/bash' >> ~/.tmux.conf

# Setting up global user Python env
# WebX11 is vendored in ./webx11 (fbdir capture, dirty-rect streaming, stuck-key fixes)
# VulPKG is vendored in ./vulpkg-src (install requires root; list/available do not)
COPY --chown=vulpes:vulpes vulpes/webx11 /opt/webx11-src
COPY --chown=vulpes:vulpes vulpes/vulpkg-src /opt/vulpkg-src
RUN virtualenv /opt/vulpes-env && source /opt/vulpes-env/bin/activate && pip install websockets Pillow python-xlib /opt/webx11-src /opt/vulpkg-src fastapi uvicorn httpx dbus-next

# Adding .profile file
COPY vulpes/profile ~/.profile

# Vulpkg binary setup (tools install into /usr/local/bin, already on the login PATH)
RUN mkdir -p ~/.local/bin ~/.local/share/applications ~/.local/share/icons && echo -e "\nPATH=$PATH:$HOME/.local/bin/:/shared/bin/:/opt/vulpes-env/bin/:/usr/local/bin" >> ~/.bashrc

# Snapshot of the default home. /home/vulpes is a volume: run.sh copies into it
# whatever is missing from this snapshot (a fresh bind mount starts empty) and
# never overwrites the user's files.
USER root
RUN cp -a /home/vulpes /opt/vulpes-home-skel
# Desktop session bus started by run.sh; shells opened over SSH join it too, so
# notify-send and apps launched from there reach the web UI as well.
RUN echo '[ -S /tmp/vulpes-dbus/bus ] && export DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/vulpes-dbus/bus' > /etc/profile.d/vulpes-dbus.sh
USER vulpes

WORKDIR /home/vulpes/

CMD ["/run.sh"]
