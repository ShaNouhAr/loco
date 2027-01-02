# Le script de détection d'abord, le réglage d'APT ensuite : APT refuse tout dépôt si le script manque.
install -d -m 755 "$(dirname "$DETECT")"
cat > "$DETECT.new" <<'LOCO_DETECT'
{{ apt_detect() }}LOCO_DETECT
chmod 755 "$DETECT.new"
mv -f "$DETECT.new" "$DETECT"
install -d -m 755 -o _apt -g root /var/cache/loco-cache 2>/dev/null || true
cat > "$PROXY" <<'CONF'
// loco : cache APT http://{{ host }}:{{ acng_port }} quand il répond, accès direct sinon (script ci-dessous).
Acquire::http::Proxy-Auto-Detect "/usr/local/lib/loco-cache/apt-proxy";
Acquire::https::Proxy-Auto-Detect "/usr/local/lib/loco-cache/apt-proxy";
CONF
chmod 644 "$PROXY"
