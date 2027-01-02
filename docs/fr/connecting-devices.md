[English](../connecting-devices.md) · **Français** · [Español](../es/connecting-devices.md)

# Brancher les postes

Dépôts, caches et logiciels : une commande par poste, ou une stratégie de groupe pour tout le domaine. Pour gérer les postes eux-mêmes (inventaire, mises à jour, prise en main), voir [Mon parc](fleet.md).

Dans **Linux › Paquets**, créez d'abord les dépôts nécessaires : distribution, numéro de version
facultatif et nom de code (par exemple `debian/trixie` ou `ubuntu/noble`). Une future version s'ajoute
depuis cette page, sans modifier le code. Chaque dépôt a ses propres fichiers et index signés.

Les postes font confiance à l'autorité locale (`ca.crt`, déployée par GPO ou depuis la page
*Administration › Système*), puis :

```bash
# Debian / Ubuntu : dépôt local + cache APT
curl -fsSL https://<ip>:8443/linux/setup.sh | sudo sh
# … premier branchement, autorité pas encore importée (affiche son empreinte)
curl -fsSL http://<ip>:8088/linux/setup.sh | sudo sh -s -- --trust-ca
# Cache seul, sans dépôt local
curl -fsSL https://<ip>:8443/linux/setup.sh | sudo sh -s -- --cache-only

# Rocky Linux, AlmaLinux, RHEL 8+ : dépôt local elN + dépôts officiels via le cache (--epel : EPEL aussi)
curl -fsSL https://<ip>:8443/rpm/setup.sh | sudo sh

# Flatpak : Flathub via le cache + dépôt local « loco »
curl -fsSL https://<ip>:8443/flatpak/setup.sh | sudo sh
```

**Hors du réseau de loco**

Si loco ne répond pas, APT et DNF 4 peuvent joindre directement les dépôts publics. Le test de connexion peut prendre jusqu’à cinq secondes par adresse. APT peut encore signaler que le dépôt local est inaccessible. Avec DNF 5 ou sans greffon, DNF choisit lui-même parmi les adresses disponibles.

Pour Flatpak, l’agent passe Flathub en direct et désactive temporairement le dépôt local lorsqu’il détecte la coupure. Il rétablit les dépôts au prochain contact réussi. La bascule peut donc attendre le prochain passage de l’agent.

L’agent 2.237.0 adapte les postes déjà configurés. Sans agent, relancez le script APT ou RPM pour bénéficier du repli. Les dépôts publics doivent être accessibles depuis le poste.

```powershell
# Windows, PowerShell administrateur : installe un ou plusieurs logiciels du catalogue
irm 'https://<ip>:8443/win/i/7-zip,vlc' | iex
```

Le script Windows vérifie le SHA-256 de chaque installeur, laisse 30 minutes à chacun (`$env:LOCO_TIMEOUT`)
et reconnaît les codes « redémarrage requis », « déjà installé » et « non applicable ».

Pour Windows Update, deux façons d'envoyer les téléchargements des postes vers loco, au choix sur la page
*Windows Update* : **par DNS** (le DNS du réseau renvoie l'IP du serveur pour les domaines de mise à jour ; un
script pour un DNS Active Directory est fourni) ou **par proxy, sans DNS** — loco embarque un proxy-cache (Squid) et
l'agent règle le proxy WinHTTP des postes Windows gérés vers loco (par poste, réversible, retiré si loco devient
injoignable). Les deux mettent en cache les mêmes fichiers immuables et relaient le HTTPS sans le déchiffrer. La
commande manuelle `netsh winhttp set proxy` est aussi proposée (pages *Windows Update* et *Enrôlement*).

Sous Windows 11, Windows Update cherche ses services (`tas02.sls.update.microsoft.com`) par le proxy
*automatique* de Windows et ignore le proxy WinHTTP : derrière un pare-feu qui coupe Windows Update en direct, toute
recherche échouait en 0x80072EFE. L'agent pose donc aussi, au niveau de la machine, une configuration automatique (PAC)
servie par loco en HTTP (`/agent/wu.pac`, demande l'*accès HTTP des postes*) : seuls les domaines de Windows Update
passent par loco, avec repli direct si le proxy ne répond pas ; tout le reste, navigation comprise, part en direct.
L'agent n'y touche pas quand le proxy de la machine est déjà réglé par quelqu'un d'autre (stratégie de groupe) ou
qu'un compte a son propre proxy, et le dit dans le rapport de Windows Update. **Portables** : dès qu'un contact échoue
et que le proxy de loco ne répond pas (autre réseau), l'agent retire le proxy et le PAC — Windows Update part en direct
chez Microsoft — et les repose au premier contact sur le réseau de loco ; un changement de réseau déclenche un contact
tout de suite.

Le proxy est global pour le poste : tous les services et logiciels WinHTTP passent par loco, pas seulement
Windows Update. *Ce que le proxy relaie*, sur la page *Windows Update*, décide ce qu'il accepte :

| Choix | Ce qui sort par loco |
| --- | --- |
| *Tout le trafic* (par défaut) | tout ce que les postes demandent, mais seul Windows Update est mis en cache. Leurs autres logiciels échappent alors au filtrage de votre pare-feu, qui ne voit que loco. |
| *Windows Update* | seulement les domaines du cache et les services Microsoft dont les mises à jour ont besoin. Le reste reçoit un refus, y compris les mises à jour de logiciels et les installeurs des éditeurs : le proxy de Windows vaut pour tout le poste, sans pouvoir viser quelques domaines. Les refus sont listés par poste et par domaine sur la page. |
| *Aucun proxy* | rien : les agents retirent le réglage à leur prochain contact et les postes sortent en direct. Windows Update passe quand même par loco si le DNS y redirige les domaines. |

Le script Linux lit `/etc/os-release` et sélectionne le dépôt correspondant au poste. Si ce dépôt
n'existe pas, il s'arrête avant de remplacer la configuration. Les dérivées peuvent choisir explicitement
`--distribution ubuntu --suite noble`. Les sources APT sont au format deb822 (`loco.sources`).

**Mise à jour depuis 1.0.0** : l'ancien dépôt `/apt/` et les postes déjà branchés restent fonctionnels.
L'action *Copier vers un autre dépôt* conserve les originaux. Vérifiez la compatibilité de chaque paquet,
puis relancez le script sur les postes. `--legacy` permet de conserver explicitement l'ancien dépôt partagé.

---

[← Retour à la présentation](../../README.fr.md) · [Toute la documentation](README.md)
