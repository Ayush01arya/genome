#!/usr/bin/env bash
# Writes .env for compose.yaml on a server that already runs Traefik. Starts and changes nothing else.
#   bash deploy/setup.sh app.example.com [traefik-container] [cert-resolver]
set -euo pipefail
cd "$(dirname "$0")/.."
host=${1:?usage: bash deploy/setup.sh HOSTNAME [TRAEFIK_CONTAINER] [CERT_RESOLVER]}
traefik=${2:-n8n-traefik-1}
resolver=${3:-mytlschallenge}

[ ! -e .env ] || { echo "STOP: .env already exists. Delete it first if you want to start again."; exit 1; }

# The certificate request fails if the name does not point here yet, and failed requests are rate-limited.
ip=$(getent ahostsv4 "$host" | awk 'NR==1 {print $1}') || true
[ -n "$ip" ] || { echo "STOP: $host is not in DNS yet. Add the A record, wait a few minutes and run this again."; exit 1; }
hostname -I | tr ' ' '\n' | grep -qxF "$ip" || { echo "STOP: $host points to $ip, which is not this server."; exit 1; }

network=$(docker inspect "$traefik" --format '{{range $k, $v := .NetworkSettings.Networks}}{{println $k}}{{end}}' | awk 'NF {print; exit}')
[ -n "$network" ] || { echo "STOP: found no Docker network for $traefik."; exit 1; }

read -rsp "Paste your OpenAI API key and press Enter (nothing will show): " key; echo
key=$(printf '%s' "$key" | tr -d '[:space:]')
[[ $key == sk-* ]] || { echo "STOP: that does not look like an OpenAI key (it should start with sk-)."; exit 1; }
password=$(openssl rand -hex 12)
hash=$(printf '%s\n' "$password" | openssl passwd -apr1 -stdin)

umask 077
{
  tr -d '\r' < .env.example | grep -vE '^#|^[[:space:]]*$|^OPENAI_API_KEY='
  echo "OPENAI_API_KEY=$key"
  echo "APP_HOST=$host"
  echo "TRAEFIK_NETWORK=$network"
  echo "CERT_RESOLVER=$resolver"
  echo "BASIC_AUTH_USERS='panel:$hash'"   # quoted: the hash contains $ signs
} > .env

echo
echo "Saved .env (only root can read it). Network: $network. Certificates: $resolver."
echo "Address:   https://$host"
echo "User:      panel"
echo "Password:  $password     <- save this now, it is not stored anywhere"
