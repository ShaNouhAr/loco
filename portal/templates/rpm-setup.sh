#!/bin/sh
# loco : poste de la famille Red Hat (Rocky Linux, AlmaLinux, RHEL, CentOS Stream, Oracle Linux).
#   curl -fsSL {{ base }}/rpm/setup.sh | sudo sh
#   ... | sudo sh -s -- --trust-ca   importe l'autorité de certification loco et passe en HTTPS
#   ... | sudo sh -s -- --epel       installe EPEL et le fait passer par le cache
#   ... | sudo sh -s -- --no-cache   dépôt local seulement (dépôts du système en accès direct)
#   ... | sudo sh -s -- --no-local   cache seulement, sans le dépôt local
#   ... | sudo sh -s -- --remove     annule la configuration et rétablit les dépôts du système
#   --from-package : lancé par le paquet loco-client (agent et dépôts) : aucun appel à dnf, occupé par
#                    l'installation ; dnf rafraîchit ses métadonnées de lui-même à la prochaine utilisation.
# Rocky Linux et AlmaLinux : BaseOS, AppStream, CRB/PowerTools et extras passent par le cache, avec les
# clés GPG d'origine. RHEL : ses dépôts exigent un abonnement et restent en direct ; seuls EPEL et le
# dépôt local passent par ce serveur.
set -eu
# Langue du poste : français si LANG/LC_* commence par « fr », espagnol par « es », sinon anglais (sudo conserve LANG).
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in fr*) LOCO_LANG=fr ;; es*) LOCO_LANG=es ;; *) LOCO_LANG=en ;; esac
t() { case "$LOCO_LANG" in fr) printf '%s' "$1" ;; es) printf '%s' "$3" ;; *) printf '%s' "$2" ;; esac; }
[ "$(id -u)" -eq 0 ] || { echo "{{ sh_t('Lancez ce script en root (sudo).') }}" >&2; exit 1; }

BASE="{{ base }}"
HTTPS_BASE="{{ https_url }}"
LOCAL=/etc/yum.repos.d/loco.repo
CACHE=/etc/yum.repos.d/loco-cache.repo
STATE=/etc/loco-rpm.state
CA=/etc/pki/ca-trust/source/anchors/loco.crt

USE_CACHE=1 USE_LOCAL=1 TRUST_CA=0 EPEL=0 REMOVE=0 FROM_PACKAGE=0
for arg in "$@"; do
    case "$arg" in
        --trust-ca) TRUST_CA=1 ;;
        --epel) EPEL=1 ;;
        --no-cache) USE_CACHE=0 ;;
        --no-local) USE_LOCAL=0 ;;
        --remove) REMOVE=1 ;;
        --from-package) FROM_PACKAGE=1 ;;
        *) echo "{{ sh_t('Option inconnue : %(opt)s', opt='$arg') }}" >&2; exit 1 ;;
    esac
done
command -v dnf >/dev/null 2>&1 || { echo "{{ sh_t('Ce poste doit utiliser dnf (famille Red Hat 8 ou plus).') }}" >&2; exit 1; }

# Valeur de « clé » dans la section [id] d'un fichier .repo (première ligne seulement).
get_opt() {
    awk -v sec="[$2]" -v key="$3" '
        /^\[/ { insec = ($0 == sec); next }
        insec { line = $0; sub(/^[ \t]+/, "", line)
                if (line ~ "^" key "[ \t]*=") { sub(/^[^=]*=[ \t]*/, "", line); print line; exit } }' "$1"
}

# Fixe enabled=VALEUR dans la section [id] d'un fichier .repo, sans toucher au reste.
set_enabled() {
    tmp=$(mktemp)
    awk -v sec="[$2]" -v val="$3" '
        function finish() { if (insec && !done) print "enabled=" val }
        /^\[/ { finish(); insec = ($0 == sec); done = 0; print; next }
        insec && /^[ \t]*enabled[ \t]*=/ { print "enabled=" val; done = 1; next }
        { print }
        END { finish() }' "$1" > "$tmp"
    cat "$tmp" > "$1"
    rm -f "$tmp"
}

# Fichier .repo du système qui définit [id] (hors fichiers de loco).
repo_file() {
    for f in /etc/yum.repos.d/*.repo; do
        case "$f" in "$LOCAL"|"$CACHE") continue ;; esac
        if grep -qx "\[$1\]" "$f" 2>/dev/null; then echo "$f"; return 0; fi
    done
    return 1
}

restore_system() {
    if [ -f "$STATE" ]; then
        while read -r file id enabled; do
            if [ -f "$file" ]; then set_enabled "$file" "$id" "$enabled"; fi
        done < "$STATE"
        rm -f "$STATE"
    fi
    rm -f "$CACHE"
}

# Greffon DNF : une seule attente (5 s au plus) quand loco ne répond pas, au lieu d'une par dépôt. Sans lui (dnf 5),
# DNF essaie quand même les adresses dans l'ordre.
plugin_file() {
    python=$(sed -n '1s/^#! *\([^ ]*\).*/\1/p' /usr/bin/dnf 2>/dev/null)
    case "$python" in */python*|*/platform-python*) "$python" -c 'import dnf, os; print(os.path.join(os.path.dirname(os.path.dirname(dnf.__file__)), "dnf-plugins", "loco.py"))' 2>/dev/null ;; esac
}
PLUGIN=$(plugin_file || true)
case "$PLUGIN" in /*/dnf-plugins/loco.py) ;; *) PLUGIN="" ;; esac

if [ "$REMOVE" = 1 ]; then
    restore_system
    rm -f "$LOCAL"
    if [ -n "$PLUGIN" ]; then rm -f "$PLUGIN"; fi
    if [ -f "$CA" ]; then rm -f "$CA"; update-ca-trust extract; fi
    [ "$FROM_PACKAGE" = 1 ] || dnf clean all >/dev/null 2>&1 || true
    echo "{{ sh_t('Configuration loco retirée ; dépôts du système rétablis.') }}"
    exit 0
fi

[ -r /etc/os-release ] || { echo "{{ sh_t('Distribution inconnue (/etc/os-release absent).') }}" >&2; exit 1; }
# shellcheck disable=SC1091
. /etc/os-release
MAJOR=${VERSION_ID%%.*}
case "$MAJOR" in ''|*[!0-9]*) echo "{{ sh_t('Version de la distribution illisible : %(v)s', v='$VERSION_ID') }}" >&2; exit 1 ;; esac
[ "$MAJOR" -ge 8 ] || { echo "{{ sh_t('Famille Red Hat 8 ou plus requise.') }}" >&2; exit 1; }
EL="el$MAJOR"
case "$ID" in
    rocky|almalinux) VENDOR=$ID ;;
    *) VENDOR="" ;;   # RHEL, CentOS Stream, Oracle Linux : dépôts du système en direct
esac

if command -v curl >/dev/null 2>&1; then GET="curl -fsSL"; else GET="wget -qO-"; fi
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

if [ "$TRUST_CA" = 1 ]; then
    $GET "$BASE/ca.crt" > "$WORK/ca"
    install -m 644 "$WORK/ca" "$CA"
    update-ca-trust extract
    if command -v openssl >/dev/null 2>&1; then
        echo "{{ sh_t('Autorité importée, empreinte SHA-256 : %(fp)s', fp='$(openssl x509 -in \"$CA\" -noout -fingerprint -sha256 | cut -d= -f2)') }}"
        echo "{{ sh_t('Comparez-la à celle de la page Système du portail.') }}"
    fi
    BASE=$HTTPS_BASE
fi

# Dépôt local : vérifié avant toute modification du poste.
if [ "$USE_LOCAL" = 1 ]; then
    if ! $GET "$BASE/rpm/$EL/repodata/repomd.xml" > /dev/null; then
        echo "{{ sh_t('Dépôt %(el)s indisponible : créez-le dans Linux › Paquets, ou utilisez --no-local.', el='$EL') }}" >&2
        exit 1
    fi
    cat > "$WORK/local" <<EOF
[loco]
name=loco ($EL)
baseurl=$BASE/rpm/$EL/
enabled=1
gpgcheck=0
repo_gpgcheck=1
gpgkey=$BASE/rpm/loco.asc
metadata_expire=5m
timeout=5
skip_if_unavailable=1
EOF
    install -m 644 "$WORK/local" "$LOCAL"
else
    rm -f "$LOCAL"
fi

# Redirige un dépôt du système vers le cache : copie de ses clés GPG, original désactivé et noté.
# Deux adresses, essayées dans l'ordre : loco, puis le miroir officiel (poste hors du réseau de loco).
redirect() {   # id adresse-loco adresse-officielle
    file=$(repo_file "$1") || return 0
    prev=$(awk -v id="$1" '$2 == id { print $3 }' "$STATE" 2>/dev/null || true)
    if [ -z "$prev" ]; then
        prev=$(get_opt "$file" "$1" enabled)
        case "$prev" in 0|false|False|no) prev=0 ;; *) prev=1 ;; esac
        echo "$file $1 $prev" >> "$STATE"
    fi
    key=$(get_opt "$file" "$1" gpgkey)
    name=$(get_opt "$file" "$1" name)
    {
        echo "[loco-$1]"
        echo "name=${name:-$1} (via loco)"
        echo "baseurl=$2 $3"
        echo "enabled=$prev"
        echo "gpgcheck=1"
        if [ -n "$key" ]; then echo "gpgkey=$key"; fi
        echo
    } >> "$WORK/cache"
    set_enabled "$file" "$1" 0
}

if [ "$USE_CACHE" = 1 ]; then
    if [ "$EPEL" = 1 ] && ! rpm -q epel-release >/dev/null 2>&1; then
        if [ -n "$VENDOR" ]; then
            dnf -y -q install epel-release
        else
            dnf -y -q install "$BASE/rpmcache/epel/epel-release-latest-$MAJOR.noarch.rpm"
            echo "{{ sh_t('RHEL : activez aussi CodeReady Builder (subscription-manager repos --enable codeready-builder-for-rhel-%(major)s-$(arch)-rpms).', major='$MAJOR') }}"
        fi
    fi
    restore_system
    : > "$WORK/cache"
    echo "# Géré par loco (rpm/setup.sh) ; « --remove » rétablit les dépôts d'origine." > "$WORK/cache.head"
    if [ -n "$VENDOR" ]; then
        U="$BASE/rpmcache/$VENDOR/\$releasever"
        case "$VENDOR" in rocky) O="{{ upstreams.rocky[1] }}\$releasever" ;; *) O="{{ upstreams.almalinux[1] }}\$releasever" ;; esac
        redirect baseos "$U/BaseOS/\$basearch/os/" "$O/BaseOS/\$basearch/os/"
        redirect appstream "$U/AppStream/\$basearch/os/" "$O/AppStream/\$basearch/os/"
        redirect extras "$U/extras/\$basearch/os/" "$O/extras/\$basearch/os/"
        redirect crb "$U/CRB/\$basearch/os/" "$O/CRB/\$basearch/os/"
        redirect powertools "$U/PowerTools/\$basearch/os/" "$O/PowerTools/\$basearch/os/"
    fi
    redirect epel "$BASE/rpmcache/epel/\$releasever/Everything/\$basearch/" "{{ upstreams.epel[1] }}\$releasever/Everything/\$basearch/"
    if [ -s "$WORK/cache" ]; then
        cat "$WORK/cache.head" "$WORK/cache" > "$CACHE"
        chmod 644 "$CACHE"
    fi
else
    restore_system
fi

if [ -n "$PLUGIN" ] && { [ -f "$CACHE" ] || [ -f "$LOCAL" ]; }; then
    mkdir -p "$(dirname "$PLUGIN")"
    cat > "$PLUGIN" <<'LOCO_PLUGIN'
{% include "dnf-loco.py" %}
LOCO_PLUGIN
    chmod 644 "$PLUGIN"
fi

if [ "$FROM_PACKAGE" = 1 ]; then
    echo "{{ sh_t('Poste configuré pour loco (%(base)s).', base='$BASE') }}"
else
    dnf -y -q makecache
    echo "{{ sh_t('Poste configuré pour loco (%(base)s) :', base='$BASE') }}"
    dnf repolist --enabled
fi
