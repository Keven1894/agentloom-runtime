#!/bin/bash
# Installs the team server on an empty Ubuntu by the steps of the manual, with the committed code of this checkout, and uses
# it: two members, a public certificate, a second install, a restore, an upgrade. Needs Docker; about two minutes.
#   run.sh [24.04 | 26.04]
# Pebble stands in for Let's Encrypt and mailbox.py for the mail server; only those two real ones are not tried here.
set -euo pipefail
cd "$(dirname "$0")"
UBUNTU=${1:-24.04} ME=from-zero-$$ DOMAIN=team.from-zero.test KIT=/opt/agentloom-team/versions WORK=$(mktemp -d)
V=$(sed -n 's/^version = "\(.*\)"/\1/p' ../../pyproject.toml)

step() { echo "== $* ($((SECONDS / 60))m$((SECONDS % 60))s)"; }
on() { docker exec "$ME" bash -euo pipefail -c "$1"; }
finish() {
  code=$?
  if [ $code != 0 ]; then
    echo "== it failed; the last lines of the logs"
    docker exec "$ME" journalctl --no-pager -n 60 -u "agentloom-team-*" -u caddy -u mysql || true
  fi
  docker rm -f "$ME" "$ME-ca" >/dev/null 2>&1 || true
  docker network rm "$ME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap finish EXIT

step "an empty machine, Ubuntu $UBUNTU"
docker build -q --build-arg UBUNTU="$UBUNTU" -t "agentloom-from-zero:$UBUNTU" . >/dev/null
docker network create "$ME" >/dev/null
docker run -d --name "$ME" --network "$ME" --network-alias $DOMAIN --privileged --cgroupns=private --tmpfs /run --tmpfs /tmp \
  "agentloom-from-zero:$UBUNTU" >/dev/null
git -C ../.. archive --format=tar --prefix=kit/ HEAD | tar x -C "$WORK"
package() { COPYFILE_DISABLE=1 tar czf "$WORK/$1.tar.gz" -C "$WORK" kit && docker cp -q "$WORK/$1.tar.gz" "$ME:/root/"; }
package "$V"
sed "s/^version = .*/version = \"99.0.0\"/" ../../pyproject.toml >"$WORK/kit/pyproject.toml"
package 99.0.0
docker cp -q mailbox.py "$ME:/root/"
docker cp -q member.py "$ME:/root/"
docker exec -d "$ME" python3 /root/mailbox.py

step "install, as in the manual"
on "apt-get update -qq && apt-get install -y -qq python3-venv >/dev/null 2>&1
python3 -m venv $KIT/$V
$KIT/$V/bin/pip install -q --disable-pip-version-check 'agentloom-runtime[server] @ file:///root/$V.tar.gz'
$KIT/$V/bin/agentloom-team-server init
cat >/etc/agentloom-team/team.toml <<'TOML'
[team]
id = \"acme\"
name = \"Acme Services\"
contact = \"ana\"
[server]
domain = \"$DOMAIN\"
tls = \"internal\"
[mail]
account = \"robot@example.com\"
server = \"127.0.0.1\"
port = 2525
security = \"none\"
[[member]]
id = \"ana\"
name = \"Ana Example\"
email = \"ana@example.com\"
[[member]]
id = \"ben\"
name = \"Ben Example\"
email = \"ben@example.com\"
TOML
$KIT/$V/bin/agentloom-team-server install
agentloom-team-server test-mail"

step "again: nothing changes"
on "agentloom-team-server install | grep 'nothing had changed'"

step "a public certificate"
cat >"$WORK/ca.json" <<'EOF_CA'
{"pebble": {"listenAddress": "0.0.0.0:14000", "managementListenAddress": "0.0.0.0:15000", "httpPort": 80, "tlsPort": 443,
 "certificate": "test/certs/localhost/cert.pem", "privateKey": "test/certs/localhost/key.pem"}}
EOF_CA
docker create --name "$ME-ca" --network "$ME" --network-alias pebble ghcr.io/letsencrypt/pebble:2.8.0 -config /ca.json >/dev/null
docker cp -q "$WORK/ca.json" "$ME-ca:/ca.json"
docker cp -q "$ME-ca:/test/certs/pebble.minica.pem" "$WORK/ca.pem"
docker cp -q "$WORK/ca.pem" "$ME:/etc/caddy/ca.pem"
docker start "$ME-ca" >/dev/null
on "chmod 644 /etc/caddy/ca.pem
curl -sk --retry 5 --retry-connrefused https://pebble:15000/roots/0 -o /usr/local/share/ca-certificates/pebble.crt
update-ca-certificates >/dev/null 2>&1
(printf '{\n\tacme_ca https://pebble:14000/dir\n\tacme_ca_root /etc/caddy/ca.pem\n}\n'; cat /etc/caddy/Caddyfile) >/root/Caddyfile
cat /root/Caddyfile >/etc/caddy/Caddyfile
sed -i '/^tls = /d' /etc/agentloom-team/team.toml
agentloom-team-server install | grep -E 'waiting for the certificate|domain|problem|Ready'"

step "two members"
on "python3 /root/member.py https://$DOMAIN"

step "a backup can be restored"
on "agentloom-team-server backup && agentloom-team-server restore-test"

step "an upgrade"
on "agentloom-team-server upgrade 99.0.0 --source /root/99.0.0.tar.gz | grep -E '^\[|switched|problem|Ready'
[ \"\$(readlink $KIT/../current)\" = $KIT/99.0.0 ]"
step "done"
