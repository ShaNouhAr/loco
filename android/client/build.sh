#!/bin/bash
# Construit les deux applications Android de loco : l'agent des appareils (app/, loco-agent-VERSION.apk) et le portail
# d'administration en application (admin/, loco-admin-VERSION.apk). Signées par la même clé (release), sinon debug.
# Prérequis : SDK Android (ANDROID_SDK_ROOT, build-tools + platforms;android-34) et Java 17+.
# usage : build.sh [DOSSIER_SORTIE] [VERSION] [release|debug]
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:-$HERE/out}
# Version = celle de loco (l'agent Android évolue avec loco). Lue depuis config.py si présent, sinon argument.
VERSION=${2:-${LOCO_VERSION:-}}
if [ -z "$VERSION" ]; then
    for f in "$HERE/../../portal/loco/config.py" "$HERE/config-version.txt"; do
        [ -f "$f" ] && VERSION=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$f" | head -1) && [ -n "$VERSION" ] && break
    done
fi
VERSION=${VERSION:-0.0.1}
: "${ANDROID_SDK_ROOT:=$HOME/android-sdk}"
export ANDROID_SDK_ROOT ANDROID_HOME="$ANDROID_SDK_ROOT"

GRADLE_VERSION=8.9
GRADLE_HOME=$HOME/gradle-$GRADLE_VERSION
if [ ! -x "$GRADLE_HOME/bin/gradle" ]; then
    echo "téléchargement de Gradle $GRADLE_VERSION..."
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/g.zip" "https://services.gradle.org/distributions/gradle-$GRADLE_VERSION-bin.zip"
    unzip -q "$tmp/g.zip" -d "$HOME"
    rm -rf "$tmp"
fi

# Mode de build : release signé (par défaut si un keystore est présent), sinon debug (essais).
MODE=${3:-${LOCO_BUILD_MODE:-auto}}
export LOCO_KEYSTORE_DIR=${LOCO_KEYSTORE_DIR:-$HOME/android-keystore}
if [ "$MODE" = auto ]; then
    [ -f "$LOCO_KEYSTORE_DIR/keystore.properties" ] && MODE=release || MODE=debug
fi

cd "$HERE"
echo "version des applications Android : $VERSION ($MODE)"
# Enregistrement auprès de Google (vérification des développeurs Android) : le jeton donné par l'Android Developer
# Console pour prouver la possession de la clé est embarqué dans l'APK, dans assets/adi-registration.properties. Il
# accompagne la clé de signature (même dossier) : présent, il entre dans chaque APK de release ; absent, rien ne change.
# Le jeton vaut pour un identifiant d'application : celui de l'agent (adi-registration.properties) et celui de
# l'application d'administration (adi-registration-admin.properties), chacun s'il est présent.
ADI_FILES=()
embed_adi() {   # embed_adi MODULE FICHIER_DU_TROUSSEAU
    local dst="$HERE/$1/src/main/assets/adi-registration.properties"
    rm -f "$dst"
    if [ "$MODE" = release ] && [ -f "$LOCO_KEYSTORE_DIR/$2" ]; then
        mkdir -p "$(dirname "$dst")"
        cp "$LOCO_KEYSTORE_DIR/$2" "$dst"
        ADI_FILES+=("$dst")
        echo "jeton d'enregistrement Google embarqué ($1/src/main/assets/adi-registration.properties)"
    fi
}
embed_adi app adi-registration.properties
embed_adi admin adi-registration-admin.properties
trap 'rm -f "${ADI_FILES[@]}"' EXIT
mkdir -p "$OUT"
APKSIGNER=$(find "$ANDROID_SDK_ROOT/build-tools" -name apksigner 2>/dev/null | sort | tail -1 || true)
if [ "$MODE" = release ]; then
    "$GRADLE_HOME/bin/gradle" --no-daemon --console=plain -PappVersion="$VERSION" :app:assembleRelease :admin:assembleRelease
else
    "$GRADLE_HOME/bin/gradle" --no-daemon --console=plain -PappVersion="$VERSION" :app:assembleDebug :admin:assembleDebug
fi
for pair in "app:loco-agent" "admin:loco-admin"; do
    module=${pair%%:*} name=${pair#*:}
    if [ "$MODE" = release ]; then
        SRC=$module/build/outputs/apk/release/$module-release.apk
        [ -f "$SRC" ] || SRC=$module/build/outputs/apk/release/$module-release-unsigned.apk
        DST="$OUT/$name-$VERSION.apk"
    else
        SRC=$module/build/outputs/apk/debug/$module-debug.apk
        DST="$OUT/$name.apk"
    fi
    cp "$SRC" "$DST"
    # Vérifie la signature si l'outil est là (ne bloque pas un build debug local).
    if [ -n "$APKSIGNER" ] && [ "$MODE" = release ]; then
        "$APKSIGNER" verify --print-certs "$DST" | grep -i "SHA-256" | head -1 || { echo "APK non signé : $DST" >&2; exit 1; }
    fi
    echo "APK : $DST ($(wc -c < "$DST") octets)"
done
