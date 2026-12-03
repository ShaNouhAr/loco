#!/bin/bash
# CI locale (devzone), dans des conteneurs jetables : ce que font ci.yml et integration.yml, sur un commit précis.
# Usage : ci-local.sh COMMIT   (dépôt lu dans ~/loco-ci.bundle), ou ci-local.sh ARCHIVE.tar.gz (arbre de travail pas
# encore commité, pour valider avant de commiter). Résultats dans ~/ci-local/logs :
#   status.txt  une ligne « étape=code durée » par étape (code = vrai code de sortie), puis « fin » ;
#   resume.txt  le bilan lisible (réussi / ÉCHEC) et les lignes FAIL/ERROR des tests.
# Rapide : images préparées une fois par semaine (plus de paquets téléchargés à chaque passage, ni de miroir capricieux),
# tests lancés en parallèle (tests/run_parallel.py) dans les 5 distributions à la fois, MSI à côté, puis l'ISO avec
# ses installations BIOS et UEFI en même temps quand la mémoire le permet.
# Les journaux sont écrits par l'utilisateur, pas par root : la redirection hors de sudo est voulue.
# shellcheck disable=SC2024
set -u
C=${1:?commit attendu}
W=$HOME/ci-local
JOBS=${CI_JOBS:-2}                 # processus de test par distribution (5 distributions en même temps)
MAX_AGE=$((7 * 86400))             # images préparées : refaites au-delà d'une semaine
sudo -n rm -rf "$W"                # les conteneurs écrivent en root (test-results, __pycache__)
mkdir -p "$W/logs"
if [ -f "$C" ]; then                # arbre de travail : archive extraite telle quelle
    if ! { mkdir -p "$W/src" && tar -xzf "$C" -C "$W/src"; }; then
        printf 'clone=2 0s\nfin\n' > "$W/logs/status.txt"
        exit 2
    fi
    git -C "$W/src" init -q && git -C "$W/src" add -A && git -C "$W/src" -c user.name=ci -c user.email=ci@localhost commit -qm "arbre de travail"
    echo "arbre de travail du $(date '+%d/%m %H:%M')" > "$W/logs/commit.txt"
elif ! { git clone -q "$HOME/loco-ci.bundle" "$W/src" && git -C "$W/src" checkout -q "$C"; }; then
    printf 'clone=2 0s\nfin\n' > "$W/logs/status.txt"
    exit 2
fi
cd "$W/src" || exit 2
[ -s "$W/logs/commit.txt" ] || git log --oneline -1 | cut -c1-70 > "$W/logs/commit.txt"
START=$(date +%s)

step() {                           # step NOM CODE DÉBUT : ligne de status.txt
    echo "$1=$2 $(( $(date +%s) - $3 ))s" >> "$W/logs/status.txt"
}

image() {                          # image NOM BASE OPTIONS PAQUETS… : image préparée, refaite si absente, trop vieille
    local name=$1 base=$2 options=$3; shift 3      # ou si sa liste de paquets a changé (empreinte dans l'étiquette)
    local tag created age
    tag="loco-ci:$name-$(echo "$base $options $*" | md5sum | cut -c1-8)"
    created=$(sudo -n docker image inspect -f '{{.Created}}' "$tag" 2>/dev/null) && age=$(( $(date +%s) - $(date -d "$created" +%s) )) || age=$((MAX_AGE + 1))
    if [ "$age" -gt "$MAX_AGE" ]; then
        printf 'FROM %s\nENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8\nRUN for i in 1 2 3 4; do apt-get update -q && apt-get install -y -q %s %s && break; sleep 20; done && rm -rf /var/lib/apt/lists/* && (id ci >/dev/null 2>&1 || useradd -m ci)\n' "$base" "$options" "$*" \
            | sudo -n docker build --pull -q -t "$tag" - >> "$W/logs/images.log" 2>&1 || return 1
    fi
    # Les versions précédentes de cette image (autre liste de paquets, ancienne CI sans empreinte) ne servent plus.
    sudo -n docker images --format '{{.Repository}}:{{.Tag}}' | grep -E "^loco-ci:$name(-[0-9a-f]{8})?\$" | grep -vxF "$tag" \
        | xargs -r sudo -n docker rmi -f >> "$W/logs/images.log" 2>&1
    echo "$tag" > "$W/logs/image-$name"
}

tag_of() { cat "$W/logs/image-$1"; }

t=$(date +%s)
{ sudo -n docker compose -f linux/docker/docker-compose.yml config -q && sudo -n docker compose -f linux/docker/docker-compose.yml -f linux/docker/docker-compose.build.yml config -q; } > "$W/logs/compose.log" 2>&1
step compose $? "$t"

t=$(date +%s)
rc=0
# Mêmes paquets que l'ancienne CI : recommandés compris pour les tests (python3-cryptography arrive ainsi), sans pour
# les paquets Windows et l'ISO (comme integration.yml).
for base in debian:12 debian:13 ubuntu:22.04 ubuntu:24.04 ubuntu:26.04; do
    image "${base/:/-}" "$base" "" python3-flask apt-utils gnupg createrepo-c rpm git ca-certificates || rc=1
done
image msi debian:13 --no-install-recommends rpm mono-devel wixl msitools python3 || rc=1
image iso debian:13 --no-install-recommends qemu-system-x86 qemu-utils genisoimage xorriso ovmf python3 jq openssh-client curl ca-certificates git sudo xz-utils tar gzip file || rc=1
step images "$rc" "$t"

unit() {                           # tests de la distribution, en parallèle à l'intérieur du conteneur
    local base=$1 name=${1/:/-} t
    t=$(date +%s)
    sudo -n docker run --rm -v "$W/src:/ro:ro" -e LANG=C.UTF-8 "$(tag_of "$name")" sh -c '
        cp -a /ro /home/ci/src && chown -R ci /home/ci/src && cd /home/ci/src
        exec runuser -u ci -- python3 tests/run_parallel.py -j '"$JOBS" > "$W/logs/unit-$name.log" 2>&1
    step "unit-$name" $? "$t"
}

msi() {                            # paquets Windows : mêmes commandes que integration.yml
    local t version
    t=$(date +%s)
    version=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' portal/loco/config.py)
    sudo -n docker run --rm -v "$PWD:/src" -w /src -e VERSION="$version" "$(tag_of msi)" sh -euc '
      tests/windows-fixtures.sh test-results/packages
      python3 -m unittest discover -s tests -p test_desktop_encoding.py 2>&1 | tail -1
      python3 -m unittest discover -s tests -p test_windows_hardware.py 2>&1 | tail -1
      windows/client/build.sh "$VERSION" test-results/windows-client
      msiinfo export test-results/windows-client/loco-client.msi File | tr -d "\r" | grep -P "^ClientExe\tService\t[^\t]+\t[0-9]+\t$VERSION"
      msiinfo export test-results/windows-client/loco-client.msi File | tr -d "\r" | grep -P "^TrayExe\tService\t[^\t]+\t[0-9]+\t$VERSION"
      msiinfo export test-results/windows-client/loco-client.msi File | tr -d "\r" | grep -P "^DesktopExe\tService\t[^\t]+\t[0-9]+\t$VERSION"
      windows/client/build.sh "$VERSION" test-results/windows-client/reinstall
      msiinfo export test-results/windows-client/loco-client.msi Property | tr -d "\r" | grep -qxP "ProductVersion\t$VERSION"
      msiinfo export test-results/windows-client/loco-client.msi ServiceInstall | grep -q loco-client
      chmod -R a+rwX test-results' > "$W/logs/msi.log" 2>&1
    step msi $? "$t"
}

for base in debian:12 debian:13 ubuntu:22.04 ubuntu:24.04 ubuntu:26.04; do unit "$base" & done
msi &
wait

# ISO : construction, puis installation réelle en BIOS et en UEFI — en même temps si ~5 Go de mémoire sont libres.
# CI_SKIP_ISO=1 : sans l'ISO (essais rapides du reste ; jamais pour une publication).
t=$(date +%s)
if [ "${CI_SKIP_ISO:-0}" = 1 ]; then
    step iso-sautee 0 "$t"
else
free_mb=$(awk '/MemAvailable/ {print int($2 / 1024)}' /proc/meminfo)
parallel=0; [ "$free_mb" -ge 5000 ] && parallel=1
echo "mémoire libre avant l'ISO : ${free_mb} Mo (BIOS et UEFI en parallèle : $parallel)" > "$W/logs/iso.log"
sudo -n docker run --rm --device /dev/kvm -v "$PWD:/src" -w /src -e LOCO_ISO_PARALLEL="$parallel" "$(tag_of iso)" sh -euc '
  chmod 666 /dev/kvm
  git config --global --add safe.directory /src
  tests/vm-alpine-iso-build.sh
  chmod -R a+rwX test-results' >> "$W/logs/iso.log" 2>&1
step iso $? "$t"
fi

# Bilan : le vrai code de chaque étape, et ce qui a échoué.
{
    echo "commit : $(cat "$W/logs/commit.txt")"
    while IFS= read -r line; do
        name=${line%%=*}; rest=${line#*=}; code=${rest%% *}; secs=${rest#* }
        if [ "$code" = 0 ]; then echo "  réussi  $name ($secs)"; else echo "  ÉCHEC   $name ($secs, code $code)"; fi
    done < "$W/logs/status.txt"
    for f in "$W"/logs/unit-*.log; do
        grep -E "^(FAIL|ERROR):|^INSTABLE|^Ran [0-9]+ tests in [0-9.]+s \(|^OK$|^FAILED \(modules" "$f" | sed "s|^|  $(basename "$f" .log) : |"
    done
    echo "durée totale : $(( ($(date +%s) - START) / 60 )) min"
} > "$W/logs/resume.txt"
echo fin >> "$W/logs/status.txt"
