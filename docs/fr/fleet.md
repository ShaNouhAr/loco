[English](../fleet.md) · **Français** · [Español](../es/fleet.md)

# Mon parc : agent des postes

![Mon parc : voyants, mises à jour et ressources de chaque poste](../media/parc.webp)

L'agent `loco-client` (Windows et Linux) remonte l'inventaire des postes et exécute les actions reçues de loco —
mises à jour, logiciels, scripts, redémarrage. Un poste reste rattaché même quand son adresse IP change.

La page **Mon parc** liste les postes équipés de l'agent `loco-client`. Pour en ajouter un, ouvrez **Enrôlement**
(barre de navigation, ou *Ajouter un poste* dans Mon parc) : un onglet par système (Windows ; Debian, Ubuntu ;
Rocky, AlmaLinux, RHEL) avec l'installeur de l'agent à télécharger — **MSI**, paquet **.deb** ou **.rpm** — et sa
commande d'installation, puis la configuration des dépôts et caches (APT, DNF, Flatpak) et, sous Windows, les
logiciels du catalogue. Les fichiers et commandes de l'agent contiennent la clé d'inscription du serveur. Sans
paquet, la commande reste disponible :

```powershell
# Windows 10/11, Windows Server 2016+ (PowerShell administrateur) : installe le MSI, service « loco-client »
irm 'https://<ip>:8443/agent/windows.ps1?key=<clé>' | iex
```

Sur un poste qui n'a pas encore l'autorité de loco, cette commande échoue (« Impossible d'établir une relation de
confiance pour le canal sécurisé SSL/TLS »). Celle de la page *Enrôlement* la précède donc d'un contrôle qui reconnaît
le certificat de loco par son empreinte SHA-256 : elle fonctionne sans rien importer avant, et refuse tout autre
certificat (interception). À lancer dans **Windows PowerShell** (pas PowerShell 7).

```bash
# Debian, Ubuntu, Rocky Linux, AlmaLinux, RHEL (systemd) : agent Python et minuterie systemd
curl -fsSL 'https://<ip>:8443/agent/linux.sh?key=<clé>' | sudo sh
```

**Nom DNS, puis IP.** Quand loco a un nom DNS — l'adresse du portail, ou à défaut le nom de son certificat
d'entreprise —, les commandes, le script Linux, les paquets, le MSI et l'APK préconfigurés essaient ce nom d'abord,
puis l'IP du serveur. Un nom DNS présente souvent le certificat d'une autorité d'entreprise, que tous les postes ne
reconnaissent pas (poste neuf ou hors domaine, faisceau des agents sans cette autorité) ; l'IP présente le certificat
de loco, reconnu par l'empreinte de son autorité. Le poste s'inscrit par la première adresse qui répond, et l'agent
garde l'autre en secours. La page *Enrôlement* indique les adresses et leur ordre. Pour un MSI déployé à la main ou
par GPO, `SERVER` (ou la valeur `Server` du registre) accepte de même plusieurs adresses séparées par des virgules :
`SERVER=https://loco.entreprise.lan:8443,https://192.168.1.10:8443`.

**Inscrire directement dans un groupe** : en haut de la page Enrôlement, *Inscrire les postes dans le groupe* bascule
le MSI, les paquets .deb/.rpm, les commandes et la commande de déploiement en masse (GPO, Intune) sur la **clé du
groupe** (`g<id>-…`) : un poste inscrit avec eux rejoint ce groupe (un poste déjà inscrit le rejoint aussi, sans
quitter les siens). Aucun agent à mettre à jour : la clé de groupe prend la place de la clé du serveur. Par défaut,
aucun groupe ; *Enrôler des postes dans ce groupe* (menu ⋯ d'un groupe) ouvre la page sur lui. Un compte limité à
une partie du parc n'inscrit que dans les groupes attribués à son profil (jamais sans groupe : le poste sortirait de
son parc). *Changer la clé de ce groupe* (droit *Configurer le parc*) rend caducs ses fichiers et commandes déjà
distribués ; supprimer le groupe aussi.

- L'agent contacte loco toutes les deux minutes au repos — et toutes les dix secondes tant qu'une action est en
  attente ou vient de s'exécuter, pour qu'elle parte presque tout de suite — et envoie l'inventaire des mises à jour
  (Windows Update avec les correctifs de sécurité, APT, DNF, Flatpak), recherchées de nouveau toutes les 6 heures et
  après chaque action ; *Rechercher les mises à jour* (fiche du poste, ou postes cochés de Mon parc) le fait faire tout de suite.
  Dès qu'un poste déclare une version que personne n'avait encore vue, loco fait aussi refaire la recherche aux postes
  qu'elle peut concerner (tous les Windows pour Windows Update ; ceux qui ont le logiciel ou le paquet en version plus
  ancienne pour winget, APT et DNF) ; chacun confirme avec ses propres sources. L'inventaire des logiciels installés est aussi
  remonté, sous Windows (logiciels installés) comme sous Linux (paquets APT/RPM avec version, architecture et taille,
  applications Flatpak) ; il s'affiche sur la fiche du poste dans Mon parc. Sous Linux comme sous Windows, la section
  *Caractéristiques* (onglet *Détails*) montre aussi le processeur (cœurs physiques et processeurs logiques), la
  mémoire, le disque système, la version du noyau ou de Windows, la virtualisation, et la configuration matérielle :
  machine et numéro de série, carte mère, BIOS, barrettes de mémoire (emplacement, taille, type, vitesse, fabricant)
  et disques physiques (modèle, taille, SSD ou disque mécanique — « — » quand le poste ne le sait pas, sur une machine
  virtuelle par exemple), cartes graphiques (nom, mémoire vidéo, version du pilote).
- **Pilote NVIDIA (Windows)** : l'onglet *Mises à jour* d'un poste équipé d'une carte NVIDIA compare son pilote au
  dernier *Game Ready* publié par NVIDIA pour cette carte ; *Mettre à jour le pilote* le fait télécharger par l'agent
  depuis download.nvidia.com (1 Go environ), vérifier (signature NVIDIA) et installer sans fenêtre ni redémarrage —
  l'écran clignote quelques secondes. Jamais compris dans *Mettre à jour* ni *Tout mettre à jour*. Droit : *Mettre à
  jour un appareil*. Sous Linux, le pilote est un paquet du système. À l'inscription d'un poste Linux, ses logiciels et caractéristiques
  s'affichent dès le premier contact, le décompte des mises à jour suivant une fois le premier scan réseau terminé.
- **Voyants** : vert, aucune mise à jour ; orange, 1 à 9 mises à jour ; rouge, 10 mises à jour ou plus.
  Le total additionne système, Flatpak et logiciels (catalogue de loco, et winget sous Windows). Le seuil rouge est
  réglable dans Mon parc, ainsi que ce que compte la pastille : *Système seulement* garde vert un poste à jour de
  Windows Update (ou de ses paquets) même si un logiciel ne se met pas à jour ; les logiciels en retard restent
  signalés à part (pastille Logiciels de la liste, fiche du poste). Le même choix existe par poste (*Pastille d'état*,
  onglet *Mises à jour*) et par groupe (menu du groupe) : le réglage du poste l'emporte, puis celui de ses groupes
  (s'ils se contredisent : système et logiciels), puis celui du parc. Quand seuls des logiciels sont en retard, la
  liste dit *système à jour* à côté ; le filtre *Situation* propose *Système à mettre à jour* et *Logiciels à mettre
  à jour*. Un logiciel que le réseau du poste ne laisse pas télécharger (voir plus bas) est montré *en attente du
  réseau* et ne compte pas dans la pastille.
  Un inventaire manquant, incomplet ou un poste sans contact récent est gris, sans fausser le comptage.
- **Actions** : *Mettre à jour* (un poste) ou *Tout mettre à jour* (tout le parc, tous systèmes), avec redémarrage
  facultatif ; installer ou mettre à jour un logiciel du catalogue ; inventaire ; redémarrage ; retrait de l'agent.
  Une action déjà lancée s'affiche au-dessus des boutons de sa ligne ; seul le bouton de cette action disparaît (une
  mise à jour de l'agent ou un inventaire en cours laissent *Mettre à jour*).
  Ces actions utilisent une liste fermée ; les administrateurs disposent aussi du terminal interactif décrit ci-dessous.
- **Postes cochés dans Mon parc** : une barre dit combien de postes sont sélectionnés (sur toutes les pages) et propose
  *Redémarrer*, *Mettre à jour système*, *Mettre à jour logiciels* et *Tout mettre à jour* ; le menu *Plus* ajoute *Mettre à jour puis redémarrer si nécessaire* et
  *Activer le réveil à distance*. Un poste qui redémarre déjà, change de version du système, ou un appareil Android, est
  laissé de côté et compté. Droits : ceux de chaque action sur un poste. Un poste hors ligne n'affiche pas
  « redémarrage nécessaire » et n'est pas compté parmi les redémarrages à faire : éteint, il redémarre en se
  rallumant ; s'il n'était que injoignable, son agent le redit à son retour.
- **Home Assistant et Proxmox** (fonctionnalités facultatives, une fois reliés) : leurs lignes se comportent comme
  celles des postes. *Tout mettre à jour* et la planification de tout le parc les mettent à jour aussi (Home
  Assistant avec une sauvegarde avant) et le nombre du bouton les compte ; *Mettre à jour ce groupe* ne les touche
  pas, ils ne sont membres d'aucun groupe. Ils se cochent, suivent les filtres (*État*, *Système › Home Assistant* ou
  *Proxmox VE*, *Situation*), la recherche (Ctrl K compris) et l'actualisation en direct, comptent dans les nombres
  de la page et dans l'anneau de la vue d'ensemble, et leurs tâches apparaissent dans *Mises à jour*. Un serveur
  Proxmox redémarre aussi avec une sélection, *Mettre à jour puis redémarrer si nécessaire* ou le bouton de sa ligne
  quand un redémarrage est requis — mais seulement après la fin des mises à jour en cours sur les postes du parc (une
  heure au plus), puisque toutes ses machines s'arrêtent avec lui. Droits : ceux de Home Assistant et de Proxmox.
- **Nom personnalisé** : la fiche d'un poste (menu *Plus → Nom personnalisé…*) permet de lui donner un nom plus
  parlant, affiché à la place de son nom d'hôte dans Mon parc et dans la recherche ; le nom d'hôte reste visible.
  Droit *Nommer les appareils* (Administrateur et Opérateur).
- **Pages suivies en direct** : Mon parc, la fiche d'un poste, le déroulé d'un script, d'un déploiement, les équipements
  réseau, Home Assistant, Proxmox, Wazuh, les sauvegardes, les partages de fichiers et le catalogue Android suivent le
  parc sans se recharger. Le serveur prévient une page ouverte dès que ce qu'elle montre change (canal WebSocket du
  relais, `/live/ws`, servi par nginx avec les règles d'accès du portail), puis n'envoie que les parties de la page qui
  ont changé, fusionnées en place : pas de clignotement, le défilement, les menus ouverts, les journaux dépliés et
  l'onglet choisi restent. Sans ce canal (onglet caché, relais coupé), la page relève seule son état comme avant. Une page réaffichée par les boutons Précédent ou Suivant se remet à jour aussitôt. La
  partie où vous agissez (saisie, cases cochées, texte sélectionné, menu ouvert) attend que vous ayez fini, et
  seulement elle : une pastille *Actualisation en pause* le signale, avec *Mettre à jour* pour ne pas attendre.
  « Vu il y a 3 min » avance seul dans le navigateur, et le dernier contact de chaque poste arrive avec chaque relevé.
  Une erreur passagère (loco qui redémarre) est réessayée un peu plus tard, jamais en rechargeant sur une page d'erreur.
- **Actions sans rechargement** : les formulaires de ces pages (annuler une action, mettre à jour, renommer, réglages
  du poste…) partent en arrière-plan : la page se met à jour en place, le message s'affiche en notification et la page
  reste où elle était. Les onglets lourds de la fiche (*Paquets*, *Logiciels installés*) sont envoyés à leur ouverture.
  Le survol d'un lien du portail précharge sa page (jamais un téléchargement ni une action), et le passage d'une page à
  l'autre se fait en fondu enchaîné au lieu d'un écran blanc (navigateurs qui le savent).
- **Mises à jour une par une, en direct** : sur la fiche d'un poste, l'onglet *Mises à jour* permet de cocher
  certaines mises à jour du système (paquets APT/RPM, applications Flatpak, ou mises à jour Windows) et de lancer
  *Mettre à jour la sélection* ; *Mettre à jour* fait toujours tout. Pendant l'exécution, la fiche suit l'avancement
  sans se recharger : étape (préparation, téléchargement, installation), paquet ou mise à jour en cours, barre de
  progression, et dans le tableau les éléments terminés (✓) et celui en cours. Sous Windows, les mises à jour
  s'installent une par une (pile de maintenance d'abord) et une erreur n'arrête plus les suivantes. Agents 2.120.0 et
  plus (ils se mettent à jour seuls) ; l'outil MCP `update_device` accepte la même sélection (`updates`, `flatpak`).
- **Logiciels hors catalogue (Windows)** : les logiciels installés que winget sait suivre (7-Zip, Notepad++, VLC,
  Remote Desktop Manager…) s'affichent dans l'onglet *Mises à jour*, à côté des mises à jour Windows, avec leur
  version installée et la nouvelle (« 25.01 → 26.06 »), sans entrer dans le catalogue de loco. L'agent relève les
  logiciels installés par `winget export` (compte SYSTEM, avec le winget du paquet App Installer de Microsoft) ; loco
  compare leurs versions à son index winget, renouvelé chaque jour. Ils se cochent comme les mises à jour Windows, et
  *Mettre à jour* (un poste, tout le parc, planifications) les met tous à jour ; l'agent lance `winget upgrade` pour
  chacun, en silence, et le téléchargement vient de l'éditeur, comme avec winget. Un logiciel aussi présent dans le
  catalogue de loco suit la voie du catalogue. Un logiciel publié seulement en anglais se met à jour aussi sur un Windows
  en français (l'agent refait l'essai en acceptant l'installeur anglais). Ce que winget ne sait pas mettre à jour sur un
  poste est mis de côté, avec sa raison, tant que sa version ne change pas ; les composants que Windows ou leur éditeur
  tiennent à jour (App Installer, Edge, WebView2, Teams, OneDrive, Terminal) ne sont jamais proposés. Limites : les
  logiciels installés pour un seul utilisateur (dans son profil) ne sont pas vus par le compte SYSTEM ; sans App Installer (certaines éditions de Windows Server), la fiche le
  dit et seules les mises à jour Windows restent. Agents 2.175.0 et plus.
- **Logiciels qui ne se téléchargent pas (Windows)** : loco lit chaque échec de logiciel dans le compte rendu de
  l'agent et le classe : réseau (téléchargement refusé, nom introuvable, connexion réinitialisée), droits ou poste
  occupé (accès refusé, fichier verrouillé, Windows Installer occupé), installeur. Un échec réseau est retenté de plus
  en plus rarement (1 h, puis 2, 4… jusqu'à 24 h ; la fiche du poste dit quand), ne compte plus dans la pastille du
  poste, et loco va chercher lui-même l'installeur du manifeste winget (somme SHA-256 du manifeste vérifiée), le garde
  dans son cache (6 Go au plus, 30 jours sans servir) et le sert au poste : l'agent 2.225.0 et plus le télécharge
  depuis loco, avec l'autorité de loco, vérifie la même somme et l'installe en silence, sans sortir sur Internet.
  Coché à la main sur la fiche du poste, le logiciel est toujours tenté.
- **Google Play Games (Windows)** : le catalogue winget porte la version de l'installeur de Google (159.x), pas celle
  de l'application (26.x), et son installeur ne fait que réinstaller la version de base : winget le croit toujours en
  retard et ne le met jamais à jour. L'agent interroge **Google Updater**, présent sur le poste, qui connaît le canal
  et la cohorte du poste (Google déploie progressivement) : *Mises à jour* montre la version que Google propose à ce
  poste, et *Mettre à jour* la fait installer par Google Updater (agents 2.218.0 et plus).
- **Logiciels mis de côté, et leur réparation (Windows)** : ce que winget ne sait pas mettre à jour sur un poste
  quitte les mises à jour en attente, mais la fiche du poste le garde dans *Logiciels mis de côté*, avec la raison
  et deux boutons : *Réinstaller* (loco télécharge le dernier installeur, désinstalle le logiciel puis le pose — le
  téléchargement d'abord, pour qu'un poste ne perde jamais un logiciel qu'on ne saurait pas reposer ; une
  installation interrompue par un arrêt du poste est reprise à la mise à jour suivante) et *Réessayer* (le logiciel
  revient simplement dans la liste). Quand winget refuse la mise à niveau parce que la technologie d'installation a
  changé (0x8A15008E), loco répare de lui-même, une fois par version. Droit : *Mettre à jour un appareil*.
  Agents 2.214.0 et plus.
- **Mettre à jour vers une nouvelle version du système** : quand la version majeure suivante est publiée, la fiche du
  poste le dit (« Mettre à jour vers Debian 13 (trixie) », à côté du nom du système et en tête de l'onglet *Mises à
  jour*), comme Mon parc, qui a aussi le filtre *Situation › Mise à jour vers une nouvelle version*. Le voyant ne
  change pas : c'est une information. Le bouton lance le passage, qui finit toujours par un redémarrage :
  - **Debian** : la version suivante, dès que l'archive du poste la publie comme version stable. L'agent met d'abord à
    jour la version actuelle, refuse de commencer s'il reste des paquets retenus (dont les blocages de loco) ou des
    paquets incohérents, puis passe les dépôts à la nouvelle version (`bookworm`, `-updates`, `-security`,
    `-backports` → `trixie`…, y compris le dépôt de loco) et garde une copie des anciens fichiers. Un dépôt tiers qui ne
    publie pas encore la nouvelle version est désactivé (commenté, jamais supprimé), et le compte rendu le nomme. La place
    disque est vérifiée avant de rien installer ; si les nouveaux dépôts sont illisibles ou la place manque, les dépôts
    sont remis comme avant. Ensuite `apt-get upgrade` puis `full-upgrade`, sans question (fichiers de configuration
    modifiés gardés), et redémarrage.
  - **Ubuntu** : la version que propose `do-release-upgrade` selon le réglage du poste (LTS seulement par défaut). La
    version actuelle est d'abord mise à jour ; si elle demande un redémarrage, le poste redémarre et la mise à jour
    reprend seule. L'outil officiel d'Ubuntu fait le reste, sans question, puis le dépôt de loco est remis pour la
    nouvelle version.
  - **Fedora** : la version suivante dès sa publication ; `dnf system-upgrade` la télécharge, puis le poste redémarre
    pour l'installer hors ligne, et loco vérifie la version au retour.
  - **Windows** : la nouvelle version que propose Windows Update (Windows 11 depuis Windows 10, 24H2 → 25H2…). Elle ne
    part plus avec *Mettre à jour* : seulement par ce bouton, puis Windows la termine au redémarrage. Mon parc
    montre la version actuelle à côté du système (« Windows 11 Professionnel 25H2 ») : on voit d'où le poste part.
    Windows Server, nommé par son année, montre son build et sa révision (« Windows Server 2025 Standard ·
    26100.4349 »), Debian sa version mineure (13.2) ; le filtre *Système* propose chaque version (Windows 11 25H2 et
    26H2, Debian 12 et 13, Android 16 et 17). Dans la colonne *Ressources*, un poste hors ligne montre son dernier
    relevé en gris, avec sa date ; le processeur d'un appareil Android est « n/d » (Android ne le laisse plus lire à
    une application), ou lu par adb quand l'appareil est appairé.
  - Rocky Linux, AlmaLinux et RHEL ne sont pas concernés : le passage d'une version majeure à l'autre y demande Leapp
    ou ELevate et des vérifications à la main.

  Sous Linux, la mise à jour tourne dans son propre service, hors de l'agent : elle survit à une relance de l'agent et
  n'a pas de limite de durée (loco la dit en échec sans résultat après 24 h). Son avancement s'affiche en direct
  (étape, paquets) et son journal complet reste sur le poste (`/var/lib/loco-client/os-upgrade/upgrade.log`). Pendant ce
  temps, loco n'envoie rien d'autre au poste. Droits : *Mettre à jour un appareil* et *Redémarrer les appareils*. Agents
  2.171.0 et plus.
- **Suivi des mises à jour** (*Mon parc → Mises à jour*) : les mises à jour et redémarrages de votre parc, en direct. **En cours** :
  étape, barre et paquets ou mises à jour Windows un par un (installé, en cours, en échec). **En attente** : ce que chaque ligne
  attend vraiment (prochain contact, planification, poste hors ligne) ; une action en attente n'expire pas, elle part au retour du
  poste, et *Annuler* la retire. **Terminées** : 24 heures sur cette page, échecs d'abord avec leur motif, puis dans l'historique du poste.
- **Planifications** (*Mon parc → Planifications*) : mises à jour, redémarrages et scripts lancés **une fois, chaque jour, chaque
  semaine** (jours au choix) **ou chaque mois** (jour fixe ou dernier jour), à l'heure du serveur, sur tout le parc, des
  groupes (membres résolus à chaque exécution) ou des appareils. On planifie aussi en contexte : bouton calendrier à
  côté de *Mettre à jour* et de *Redémarrer* sur la fiche d'un poste, *Planifier…* à côté de *Tout mettre à jour*, et choix « Maintenant /
  Planifier » à l'exécution d'un script. Un résumé en clair (« Chaque mardi et jeudi à 02:00 · prochaine exécution… »)
  accompagne la saisie ; la fiche d'un poste liste les planifications qui le concernent. Une planification due devient
  une action envoyée au prochain contact des agents ; une occurrence manquée n'est pas rattrapée. Pause, reprise et
  suppression depuis la liste. Un script modifié après sa planification la met en pause (on n'exécute que ce qui a été
  relu) ; une action encore en file s'annule depuis la fiche du poste. Droits : ceux de l'action planifiée (mettre à
  jour, tout le parc, redémarrer, exécuter des scripts), revérifiés à l'envoi aux postes ; redémarrer un groupe ou tout
  le parc demande aussi le droit « tout le parc ». Les appareils Android ne redémarrent pas sur planification.
- **Identité** : chaque poste a un identifiant et un jeton propres, indépendants de son adresse. Un poste qui change
  d'IP (DHCP, autre site, VPN) reste dans le parc ; seul *Retirer l'agent*, poussé depuis loco, le détache. Réinstaller
  l'agent garde la fiche du poste : l'agent prouve qu'il détient son jeton, sans le présenter. La clé d'inscription
  seule ne permet donc pas de reprendre un poste : qui présente l'identifiant d'un poste déjà inscrit sans cette preuve
  (disque restauré, clone, poste retiré) est inscrit comme un nouveau poste, et le journal le note.
- **Sécurité** : l'autorité HTTPS de loco est épinglée par l'agent (empreinte SHA-256) sans modifier le magasin de
  certificats du poste ; installeurs vérifiés par SHA-256 ; jetons stockés hachés côté serveur.
- **Paquets .deb et .rpm** : produits par loco pour ce serveur (adresse, autorité épinglée et clé incluses), ils
  s'installent par `sudo apt install ./loco-client_<version>+depots_all.deb` ou
  `sudo dnf install ./loco-client-<version>-1.depots.noarch.rpm` et inscrivent le poste aussitôt. Cette variante
  recommandée configure aussi les dépôts et le cache de loco (autorité confiée au système) ; la variante
  « agent seul » (`loco-client_<version>_all.deb`, `loco-client-<version>-1.noarch.rpm`) ne touche pas aux dépôts.
  Passer de l'agent seul au paquet complet est une mise à jour qui garde l'inscription ; désinstaller le paquet
  retire l'agent (et, pour le paquet complet, la configuration des dépôts). Le paquet ne contient que les scripts
  d'installation : l'agent se met ensuite à jour seul. Ils se téléchargent aussi depuis le poste, en HTTPS ou par
  le port HTTP d'amorçage (`/agent/loco-client.deb?key=…`, `&depots=1` pour la variante complète).
- **Windows, MSI téléchargé** : la page *Enrôlement* propose le MSI en téléchargement direct (lien public, également
  ouvrable depuis le navigateur du poste) et la commande `msiexec` à lancer en administrateur avec l'adresse, la clé
  et l'empreinte du serveur ; un simple double-clic installe le service sans l'inscrire.
- **Windows en masse** : distribuer `loco-client.msi` (GPO, Intune, SCCM) et définir `Server`, `Key` et `CaSha256`
  sous `HKLM\SOFTWARE\Policies\loco\Client`, ou `msiexec /i loco-client.msi SERVER=… KEY=… CA_SHA256=… /qn`.
  Le MSI est publié avec chaque version ; le serveur le télécharge depuis GitHub à la première installation
  (empreinte vérifiée) ou utilise celui déposé dans `portal/agents/`. Il n'est pas signé (pas de certificat de
  signature de code) : SmartScreen peut avertir lors d'une installation manuelle.
- **Logiciels** : dans *Logiciels Windows*, renseigner le nom affiché dans Windows et la version permet de repérer les
  postes à mettre à jour. Le *Centre de logiciels* importe un logiciel avec ces informations ; *Chercher des mises à jour WinGet*
  met à jour les logiciels issus de winget, puis les postes concernés passent en orange.
  Un installeur qui ouvre une fenêtre ne peut pas aboutir depuis un service : loco repère celui qui ne dit plus rien
  et ne fait plus rien pendant dix minutes, l'arrête avec tout ce qu'il a lancé — sinon il garderait le verrou de
  Windows Installer et bloquerait toutes les autres installations — et le rejoue dans la session de l'utilisateur
  connecté. S'il reste bloqué même là, le logiciel est mis de côté avec sa raison jusqu'au changement de version.

L'agent se met à jour automatiquement avec loco. Sous Windows, l'installateur pose la nouvelle version en entier avant
de retirer l'ancienne : un poste éteint brutalement en pleine mise à jour garde un agent qui fonctionne (l'ancien ou le
nouveau) et la reprend plus tard. Seul l'installeur de la version en marche reste en cache
(`C:\ProgramData\loco-client`), et le journal de la mise à jour (`update.log`) y est écrit ligne à ligne.

Un installeur arrêté par loco peut laisser son installation ouverte *dans* Windows Installer (une action
personnalisée qui attend encore) : toute installation MSI du poste est alors refusée en 1618, mise à jour de
l'agent comprise, bien que le verrou paraisse libre. loco referme tout de suite ce qu'il laisse derrière lui. Une
installation qui occupe Windows Installer quand loco doit installer est **attendue** tant qu'elle est récente (dix
minutes au plus, puis la suite de la série est reportée) : ce peut être la désinstallation d'une ancienne version
lancée par l'installeur précédent, et l'arrêter peut laisser Windows Installer inutilisable (1601) jusqu'au
redémarrage — comme Intune, ConfigMgr ou Winget-AutoUpdate, loco ne l'arrête jamais. Seule une installation **figée
depuis plus de 30 minutes** est arrêtée (Windows l'annule proprement), puis le service Windows Installer en dernier
recours. Un refus « occupé » (1618) ne compte pas comme un échec de la mise à jour de l'agent (reprise deux minutes
plus tard), et un redémarrage du poste remet à zéro ses essais. Pour un poste déjà bloqué, le script intégré
*Libérer Windows Installer* (Scripts) le libère, sinon redémarrez le poste.

**La mise à jour de l'agent passe d'abord**, comme chez Winget-AutoUpdate ou Tactical RMM : son code est ce qui change
le plus d'une version à l'autre (installeurs, Windows Installer, Windows Update). Sous Windows, une mise à jour ou une
installation de logiciel attend le nouvel agent (*après la mise à jour de l'agent* sur la fiche du poste), une heure
au plus ; un refus passager comme « Windows Installer occupé (1618) » ne lève pas l'attente, seul un vrai échec le
fait. Si loco est mis à jour *pendant* une longue série, l'agent le voit à son avancement suivant et s'arrête avant
l'élément suivant : ce qui est installé le reste, l'action repart en file, l'agent se met à jour, et le nouvel agent
reprend la suite.

**Windows Update coupé** (0x80072EFE, 0x80072F8F…) alors que le poste « a Internet » : un navigateur peut sortir quand
Windows Update — compte SYSTEM, proxy WinHTTP, certificats épinglés — ne le peut pas. L'agent teste alors le chemin
comme le font les outils de dépannage de Microsoft et nomme la panne dans le rapport : le proxy WinHTTP (lequel, qui
refuse ou se tait), le DNS qui envoie les serveurs de Windows Update vers une adresse privée ou vers loco, un pare-feu
qui coupe le HTTPS, ou une **inspection TLS** (certificat émis par le pare-feu au lieu de Microsoft — exemptez
`*.update.microsoft.com`, `*.delivery.mp.microsoft.com` et `*.windowsupdate.com`). Si c'est le proxy de loco qui coupe
Windows Update alors que le poste joint Microsoft en direct, Windows Update passe en direct pendant 24 heures et la
recherche est relancée. Le même examen se lance à la demande, sans rien changer : `"C:\Program Files\loco-client\loco-client.exe" wu-diagnose`
(invite administrateur). Quand le réseau va bien, le script intégré *Réinitialiser Windows Update* (Scripts) arrête ses
services, met de côté son cache (SoftwareDistribution, catroot2) et les relance.

![Fiche d'un poste : supervision en direct et sur 24 heures](../media/poste.webp)

![Mises à jour du parc, suivies en direct](../media/mises-a-jour-fixe.webp)

**Changer l'adresse du serveur** : annoncez d'abord la future adresse (*Mon parc › Adresse du serveur pour les agents*,
ou `sudo loco-fleet announce https://192.168.1.20:8443`), attendez que tous les postes soient prévenus
(`loco-fleet servers`), puis changez l'adresse (`install.sh --host`, ou `setup-loco` sur l'appliance qui fait l'annonce
lui-même). Les agents passent seuls à la nouvelle adresse, après vérification de l'autorité HTTPS de loco ; un poste
resté éteint pendant toute l'annonce se réinscrit avec la commande d'installation (même identité). Les agents Linux
mettent aussi à jour leur proxy APT et leurs dépôts ; un poste configuré par `setup.sh` sans agent doit le relancer.

![Planifications : mises à jour et scripts récurrents](../media/planifications.webp)

**Déployer par vagues** : dans *Tout mettre à jour* et à la confirmation d'un déploiement, choisissez *Par vagues*, le nombre
de postes par vague, l'attente entre deux vagues, le seuil d'échecs et, si besoin, un groupe pilote. Une vague ne part
que si la précédente compte au moins une réussite et moins d'échecs que le seuil ; sinon tout se met en pause, la vue
d'ensemble le signale, une notification part, et vous décidez de la suite. Un poste éteint ne bloque pas. Les
planifications et les actions sur des postes cochés partent toujours d'un coup.

**Accord de l'utilisateur avant le bureau distant** (désactivé par défaut) : exigé sur un poste (fiche, onglet *Détails*) ou sur tous
les postes d'un groupe (*Groupes de machines*, menu du groupe), ou demandé pour une session (menu *Plus* de la fiche). La personne devant le poste accepte ou refuse dans une fenêtre,
avant toute capture. Sans réponse en une minute, ou sur un écran verrouillé, c'est un refus. Si personne n'est connecté, le bureau
s'ouvre sans demande. Sous Linux, il faut zenity ou kdialog. Le terminal et les fichiers ne sont pas concernés.

![Mises à jour bloquées, sur tout le parc ou sur un groupe](../media/blocages.webp)

**Bloquer une mise à jour** : onglet *Blocages* de Mon parc, ou *Bloquer* sur sa ligne dans la fiche d'un poste. Un paquet (Linux)
ou un KB ou un titre (Windows), avec « * » comme joker, sur tout le parc, un groupe ou un seul poste. *Ignorer ici*, sur
un logiciel de la fiche d'un poste, le bloque sur ce poste seulement (comme un winget pin) : il ne compte plus dans sa pastille. loco ne l'installe plus, quel que soit le
chemin : poste, tout le parc, vagues, planifications, assistants IA. Sur le poste, Debian et Ubuntu retiennent le paquet
(`apt-mark hold`), ce qui vaut aussi pour leurs mises à jour automatiques, et Windows masque la mise à jour, sauf celles qu'il
impose. Avec DNF, seules les mises à jour lancées par loco sont concernées. Un logiciel mis à jour par winget (Windows) se bloque
par son nom ou son identifiant winget (« VLC* », « 7zip.* »). Flatpak et logiciels du catalogue de loco ne sont pas concernés.

**Système ou logiciels seulement** : dans Mon parc, chaque ligne et la barre des postes cochés proposent *Tout mettre à
jour*, *Mettre à jour système* (Windows Update, APT, DNF, Flatpak, sans les logiciels) et *Mettre à jour logiciels* (postes
Windows : catalogue de loco et winget, sans Windows Update). Une ligne n'affiche que le bouton utile quand un seul type de
mise à jour est en attente. La fenêtre *Tout mettre à jour* du haut de la page peut aussi se limiter au système ; les postes
qui n'ont que des logiciels en retard ne sont alors pas concernés.

**Actions interrompues** : les agents (2.225.0 et plus) gardent sur le disque l'action en cours et leurs comptes
rendus (`%ProgramData%\loco-client\current.json` et `results.json` sous Windows, `/var/lib/loco-client/` sous
Linux). Un compte rendu qui n'a pas pu partir (réseau coupé à ce moment-là) est remis au contact suivant. Une action
coupée par un redémarrage du poste ou de l'agent est rendue avec sa cause — sous Windows, le journal Système dit qui a
demandé le redémarrage (Windows Update, quelqu'un : événement 1074) ou que l'arrêt a été brutal (6008, 41) —, et une
mise à jour, une installation ou un inventaire coupés par un redémarrage prévu ou par une mise à jour de l'agent
repartent seuls, une fois. Avec un agent plus ancien, une action arrivée à sa dernière étape dit *Résultat perdu* (le
poste l'a terminée, son compte rendu n'est jamais arrivé ; l'inventaire qui suit dit ce qui reste). Une installation
longue dit depuis quand elle tourne ; l'agent arrête un installeur au bout de 30 minutes.

**Désinstaller n'importe quel logiciel** : une corbeille sur chaque ligne des logiciels d'un poste, confirmée avant
que rien ne parte :
- **Linux** : tous les paquets (dépendances comprises), Flatpak et Snap. loco simule d'abord le retrait : si d'autres
  paquets partiraient avec (ceux qui en dépendent), ou des paquets dont l'agent a besoin (python3, systemd), rien
  n'est retiré et la fiche dit ce qui partirait, avec *Désinstaller quand même*. apt et dnf gardent leurs propres
  protections (paquets essentiels).
- **Windows** : tous les programmes des *Applications installées*, installés pour la machine ou pour un compte
  connecté au poste (désinstallés dans la session de la personne), et les applications du Microsoft Store (pour tous
  les comptes, et plus reposées pour les nouveaux). loco choisit une façon silencieuse : Windows Installer, la
  commande silencieuse du programme, Inno Setup, NSIS, sinon winget ; un désinstalleur qui n'ouvrirait qu'une fenêtre
  est marqué *à la main* (lancez-le depuis le bureau à distance). Un désinstalleur qui attend une fenêtre est arrêté
  au bout de cinq minutes.
- **Android** : toutes les applications installées par une personne (les applications système restent). Un appareil
  appairé par adb est traité tout de suite, sans question sur l'appareil ; sinon l'application loco le demande à
  Android, qui affiche sa confirmation sur l'appareil.

L'agent loco lui-même se retire avec *Retirer l'agent*. L'outil MCP `uninstall_software` fait la même chose.

**Réveiller un poste éteint** (Wake-on-LAN) : bouton *Réveiller* sur la fiche du poste. Il n'apparaît que si
le poste a une carte Ethernet branchée à son dernier contact, jamais en Wi-Fi, et si le serveur ou un poste allumé est sur le
même réseau : un paquet de réveil ne traverse pas les routeurs. La fiche indique les cartes du poste et, sinon, pourquoi le
réveil n'est pas disponible. *Activer le réveil* (fiche du poste, ou sélection) demande à l'agent de l'activer sur ses cartes
Ethernet et de le maintenir : sous Linux, il le réapplique à chaque contact, car un redémarrage le remet souvent à zéro. Il doit
aussi être autorisé dans le BIOS, ce que l'agent ne peut pas faire.

**Changer le port de l'interface** : *Système › Réseau › Port de l'interface web*. Le nouveau port s'ouvre à côté de
l'ancien, donc rien n'est coupé. Les agents l'apprennent à leur prochain contact et la page compte ceux qui le
connaissent. Ouvrez ensuite l'interface sur le nouveau port et fermez l'ancien depuis celui-ci : les agents basculent
seuls, y compris leurs dépôts HTTPS. Pensez au pare-feu devant le serveur, aux favoris, aux clients MCP, à la supervision
et, avec le SSO, à l'adresse de retour déclarée chez le fournisseur d'identité. En ligne de commande : `install.sh
--https-port N --https-old-ports "ANCIEN"`, puis `--https-old-ports ""` pour fermer. Sous Docker (`LOCO_HTTPS_PORT`) et sur
un serveur Windows (`install.ps1 -HttpsPort`), annoncez d'abord la nouvelle adresse aux agents : il n'y a pas de double écoute.

**Ouvrir loco par son nom** : *Système › Réseau › Adresse du portail*. C'est l'adresse des navigateurs et du retour SSO ;
les agents et l'enrôlement gardent la leur, donc rien ne change pour le parc. Le certificat doit couvrir ce nom : pour un
certificat de loco, cochez *Ajouter ce nom au certificat de loco* ; pour un certificat d'entreprise, demandez-en un qui le
couvre. La page liste les URL de retour à redéclarer chez les fournisseurs SSO. En ligne de commande : `loco-config
portal-url https://loco.exemple.lan:8443 [--add-to-certificate]`, et `--default` pour revenir à l'adresse des agents. Sous
Docker : `LOCO_PORTAL_URL`. Sur un serveur Windows : `install.ps1 -PortalUrl`.

**Noms que le DNS du serveur ne résout pas** : *Système › Réseau › Noms internes*, ou directement depuis *Vérifier la
configuration* d'un fournisseur SSO. Ils vont dans un bloc dédié de `/etc/hosts`, refait après une mise à jour ou
`setup-loco`. Les DNS du cache Windows Update (`--resolvers`) ne changent pas. Sous Docker : `extra_hosts`.

Sur Windows, le MSI installe aussi **loco-tray.exe**, lancé dans chaque session utilisateur. Sa pastille reprend l'état de Mon parc : vert sans mise à jour, orange de 1 à 9 mises à jour, rouge à partir de 10 (seuil réglable). Un état indisponible ou ancien est gris. Le menu et le double-clic affichent uniquement des détails : **aucune action de mise à jour n'est accessible à l'utilisateur**. Le compagnon ne contacte pas le serveur et ne lit aucun jeton ; il consulte un fichier d'état public, accessible uniquement en lecture aux utilisateurs standards. Le service privilégié reste seul responsable des actions reçues de loco.

## Adresses IP

**Chaque adresse d'un poste, reconnue.** Les agents 2.220 et plus décrivent leurs cartes réseau (nom, type, adresses
avec leur préfixe, IPv6 temporaires de vie privée). La fiche du poste (onglet *Détails*) liste chaque adresse avec son
genre : *Réseau local*, *Tailscale*, *VPN*, *Données mobiles*, *Virtuelle* (ponts Docker, Hyper-V, WSL, VirtualBox),
*IPv6*, *Publique*. Avec un agent plus ancien, le genre est déduit de la plage en attendant sa mise à jour.

**Adresse principale** : celle qu'affiche Mon parc. C'est l'adresse depuis laquelle loco voit le poste quand le poste la
déclare (jamais un pont Docker), sinon la plus utile qu'il déclare : l'IPv4 du réseau local avant Tailscale, un VPN,
les données mobiles, puis l'IPv6 — jamais une IPv6 temporaire. Un téléphone dont le trafic passe par un routeur de
sous-réseau Tailscale n'affiche plus une adresse IPv6 au lieu de son adresse Wi-Fi.

**Vu depuis** : quand loco voit un poste depuis une adresse que celui-ci ne déclare pas, la fiche dit ce qui se trouve
entre les deux — un routeur de sous-réseau Tailscale (nommé quand l'[intégration Tailscale](tailscale.md) est reliée),
un autre poste du parc qui sert de routeur, ou un routeur / NAT.

**Plan d'adressage** : *Mon parc › Adresses IP* réunit les réseaux du parc et du serveur loco et, pour chacun, qui
occupe chaque adresse : postes (d'après leur agent ; une adresse déclarée par deux postes en ligne est signalée *en
double*, un poste hors ligne qui garde une ancienne adresse est seulement noté *ancienne adresse*), appareils trouvés
par une analyse, adresses notées. Les plages libres aident à choisir une adresse fixe. Les adresses Tailscale et les
autres adresses (VPN, données mobiles, IPv6) viennent ensuite.

- **Analyser le réseau** (droit *Gérer le plan d'adressage*) : seulement les réseaux du serveur loco lui-même (1 024
  adresses au plus). loco envoie un datagramme à chaque adresse, ce qui fait demander son adresse MAC par le système
  (ARP) : les appareils présents répondent, même quand leur pare-feu ignore le ping. Aucun privilège n'est nécessaire,
  rien n'est installé ni modifié sur le réseau. Chaque appareil trouvé est noté avec son adresse MAC et son nom DNS (et
  reconnu quand la MAC est celle d'un poste du parc) ; un appareil qu'on ne revoit pas pendant 30 jours est oublié.
- **Noter une adresse** (même droit) : *Imprimante du bureau*, *réservation DHCP*… Une note vide la retire. Une adresse
  notée ne compte plus comme libre.
- Un profil limité à une partie du parc ne voit que les adresses de ses postes, sans analyse ni notes.

L'outil `get_device` (MCP et API REST) rend les mêmes informations dans `network` : chaque adresse avec son genre, sa
carte et son préfixe, l'adresse principale, ce qui se trouve entre le poste et loco, et son entrée dans le tailnet.

## Scripts

![Bibliothèque de scripts et historique des exécutions](../media/scripts.webp)

**Mon parc → Scripts** regroupe une bibliothèque de scripts **PowerShell** (Windows) et **shell** (Linux) avec leur description, leur auteur et leur version : chaque changement de contenu ou de système crée une nouvelle version. **Exécuter** ouvre la sélection des appareils et des groupes de machines ; seuls les postes actifs du bon système sont retenus. La version relue doit être celle exécutée : un script modifié entre-temps impose de le revoir.

Le contenu envoyé est figé à l’exécution avec son empreinte SHA-256, vérifiée par l’agent avant de lancer le script en **SYSTEM** (PowerShell sans profil) ou **root** (`/bin/sh`, ou l’interpréteur de la première ligne `#!`), avec un délai de 30 minutes. La page de l’exécution suit chaque poste en direct : état, code de retour, sortie standard et erreurs. Les postes qui n’ont pas encore reçu le script peuvent être annulés ; un script déjà transmis se termine. Les résultats restent consultables après la suppression du script.

Les droits **Consulter les scripts**, **Gérer les scripts** et **Exécuter un script sur des postes** sont distincts ; les deux derniers sont sensibles et réservés par défaut aux administrateurs. Le droit d’exécution est revérifié avant la transmission à l’agent. Agents Windows et Linux 2.14 ou plus récents.

---

[← Retour à la présentation](../../README.fr.md) · [Toute la documentation](README.md)
