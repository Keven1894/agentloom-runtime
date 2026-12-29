# An empty Ubuntu, as a new cloud machine has it. MySQL, Caddy and everything of ours must come from the kit.
ARG UBUNTU=24.04
FROM ubuntu:$UBUNTU
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    systemd systemd-sysv dbus sudo curl ca-certificates python3 iproute2 >/dev/null
RUN systemctl mask systemd-resolved systemd-networkd getty.target console-getty.service >/dev/null 2>&1 || true
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
