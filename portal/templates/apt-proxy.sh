#!/bin/bash
# loco : chemin pris par APT pour joindre un dépôt (Acquire::http::Proxy-Auto-Detect). loco d'abord ; s'il ne répond
# pas en 5 secondes, accès direct : les mises à jour continuent hors du réseau de loco.
# Géré par loco, réécrit par l'agent : ne pas modifier à la main. Appelé par APT avec l'adresse du dépôt.
CACHE="@CACHE@"
RELAY="@RELAY@"
RELAY_HOSTS="@RELAY_HOSTS@"
OWN="@OWN@"
ABSENT=/var/cache/loco-cache/absent      # un repère par port de loco resté muet

# Partie « hôte:port » d'une adresse, puis son hôte (sans crochets en IPv6) et son port.
split() {
    address=${1#*://}; address=${address%%/*}; address=${address##*@}
    case "$address" in
        \[*\]:*|[!\[]*:*) port=${address##*:}; host=${address%:*} ;;
        *) host=$address; case "$1" in https:*) port=443 ;; *) port=80 ;; esac ;;
    esac
    name=$host; host=${host#\[}; host=${host%\]}
}

# Port de loco resté muet il y a moins de 30 secondes ?
muted() {
    for mark in "$@"; do
        age=$(($(date +%s) - $(stat -c %Y "$mark" 2>/dev/null || echo 0)))
        if [ "$age" -ge 0 ] && [ "$age" -lt 30 ]; then return 0; fi
    done
    return 1
}

# loco répond-il à cette adresse ? Un silence est retenu : une seule attente pour tous les dépôts, et une seconde
# suffit sur un autre port de loco quand le premier vient de rester muet.
# shellcheck disable=SC2016  # $0 et $1 sont ceux du bash lancé
answers() {
    split "$1"
    if muted "$ABSENT-$port"; then return 1; fi
    wait=5; if muted "$ABSENT"-*; then wait=1; fi
    if [ "${2:-}" = tcp ]; then
        timeout -k 1 "$wait" bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$host" "$port" 2>/dev/null
    else
        timeout -k 1 "$wait" bash -c 'exec 3<>"/dev/tcp/$0/$1" && printf "GET / HTTP/1.0\r\nHost: %s\r\n\r\n" "$0" >&3 && read -r -n 5 -u 3 a && [ "$a" = HTTP/ ]' "$host" "$port" 2>/dev/null
    fi
    status=$?
    if [ "$status" -ge 124 ]; then ln -sfn absent "$ABSENT-$port" 2>/dev/null; fi
    return "$status"
}

split "$1"
case " $OWN " in
    *"://$name/ "*)
        # Dépôt de loco lui-même : hors de son réseau, il échoue tout de suite au lieu de retenir APT près d'une minute.
        if answers "$1" tcp; then echo DIRECT; else echo http://127.0.0.1:9; fi
        exit 0 ;;
esac
proxy=""
case "$1" in
    http:*) proxy=$CACHE ;;
    https:*) case " $RELAY_HOSTS " in *" $name "*) proxy=$RELAY ;; esac ;;
esac
if [ -n "$proxy" ] && answers "$proxy"; then echo "$proxy"; else echo DIRECT; fi
