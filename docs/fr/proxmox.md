[English](../proxmox.md) · **Français** · [Español](../es/proxmox.md)

# Proxmox VE : système, mises à jour, terminal

Un serveur Proxmox relié à loco pour ses [sauvegardes](backups.md#proxmox-ve) peut l'être aussi pour son
**système** : il apparaît alors dans **Mon parc**, comme un Home Assistant, avec ses mises à jour, ses ressources
et un bouton *Mettre à jour*, et il a sa propre page (le nom du serveur dans Mon parc, ou *Système et mises à jour*
sur sa carte de la page Sauvegardes).

## Pourquoi une liaison SSH en plus du jeton

L'API de Proxmox sait dire quelles mises à jour attendent, mais **pas les installer** : le bouton *Upgrade* de son
interface ouvre un shell réservé à `root@pam` connecté, refusé à tout jeton d'API. loco entre donc par **SSH**,
avec une clé qui lui est propre — la même démarche que pour Home Assistant. Le jeton reste celui des sauvegardes ;
il donne aussi les ressources du serveur (processeur, mémoire, disque système) montrées dans Mon parc.

## Relier le système

Sur la page du serveur, *Gérer aussi le système de ce Proxmox* (l'onglet **Proxmox VE** de **Mon parc › Enrôlement**
y mène, *Relier par SSH*, pour chaque serveur relié par son jeton mais pas encore par SSH) :

1. **Autoriser la clé de loco** : ouvrez le shell du nœud (interface de Proxmox › le nœud › *Shell*) et lancez la
   commande proposée, qui ajoute la clé publique de loco à `/root/.ssh/authorized_keys`. La clé privée ne quitte
   jamais le serveur loco ; elle est distincte de celle de Home Assistant.
2. **Relever la clé d'hôte** : d'ordinaire la même adresse que l'API, le port 22 et `root`. loco montre l'empreinte
   de la clé d'hôte de Proxmox ; comparez-la à celle que donne, dans le shell du nœud,
   `for f in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$f"; done`, puis confirmez. Rien n'est échangé avant.

*Retirer la liaison SSH* (menu *Plus*) arrête la gestion du système sans toucher aux sauvegardes ; retirez aussi la
clé de loco de `authorized_keys`.

## Ce que montre la page

- la version de Proxmox VE, le nœud, le **noyau** en marche — et *redémarrage requis* quand un noyau plus récent
  est déjà installé ;
- les **mises à jour** disponibles, celles de sécurité en tête, les nouveaux paquets et ceux qu'une mise à jour
  retirerait, d'après la simulation de `apt-get dist-upgrade` (rien n'est changé pour la lire) ;
- les machines, le processeur, la mémoire, le disque système et la durée d'allumage ;
- l'**activité** : chaque tâche avec son journal, en direct pendant une mise à jour.

Si loco tourne lui-même sur ce Proxmox, la page le dit (il se reconnaît à ses adresses MAC dans la configuration
des machines).

## Mettre à jour

*Mettre à jour* relit les dépôts puis installe tout avec `apt-get dist-upgrade` — ce que fait le bouton *Upgrade*
de Proxmox ; jamais `apt-get upgrade`, que Proxmox déconseille. Les fichiers de configuration modifiés sur le
serveur sont gardés. La mise à jour tourne **sur le serveur lui-même** (unité `systemd-run`, journal dans
`/var/lib/loco-upgrade/`) : elle va au bout même si la liaison tombe ou si loco redémarre, et loco reprend son
suivi. Les machines virtuelles continuent de tourner ; l'interface web de Proxmox peut se recharger.

Cochez *Redémarrer le serveur ensuite* pour enchaîner un redémarrage — seulement si la mise à jour a réussi.
loco refuse de lancer une mise à jour qui retirerait le paquet `proxmox-ve` (dépôts mal réglés).

Comme pour un poste Debian, loco relit seul ses dépôts (`apt-get update`) toutes les 6 heures — sauf si Proxmox vient de le faire lui-même, comme chaque jour — puis relève les mises à jour : inutile de cliquer pour les voir. *Rechercher les mises à jour* le fait tout de suite (aussi depuis Mon parc, sur les serveurs cochés).

Dans Mon parc, le bouton de la ligne, la sélection, *Tout mettre à jour* et la planification de tout le parc lancent
la même mise à jour. Un Proxmox **redémarre aussi depuis Mon parc** — sélection, *Mettre à jour puis redémarrer si
nécessaire* (seulement si la mise à jour installe un noyau à charger), bouton *Redémarrer* de sa ligne quand un
redémarrage est requis —, comme un poste, à une différence près : loco attend d'abord la fin des mises à jour en
cours sur les postes du parc, une heure au plus, pour ne couper aucune installation dans une machine virtuelle. La
tâche dit ce qu'elle attend (« En attente de la fin des mises à jour du parc : 2 postes en cours. »). Le bouton
*Redémarrer* de sa page, lui, redémarre aussitôt.

## Redémarrer

*Redémarrer* arrête toutes les machines virtuelles et les conteneurs du serveur le temps du redémarrage ; ceux
réglés pour démarrer avec lui repartent ensuite. loco attend que le serveur réponde de nouveau, redémarré (autre
identifiant de démarrage). Si loco tourne sur ce Proxmox, il s'arrête aussi quelques minutes et reprend le suivi à
son retour.

## Conteneurs LXC

La section *Conteneurs LXC* de la page du serveur liste ses conteneurs et dit lesquels **loco gère** : un interrupteur par
conteneur, et *Installer l'agent automatiquement dans les conteneurs* pour tous, nouveaux compris, sauf ceux que vous
décochez — **allumé par défaut**, serveurs déjà reliés compris. Un conteneur qui a déjà l'agent loco reste géré.

- **Coché :** loco pose son agent dans le conteneur par la liaison SSH du nœud (`pct push`, puis `pct exec` ; python3 est
  ajouté s'il manque) et l'inscrit avec la clé du serveur. Le conteneur devient **un poste comme les autres** dans Mon
  parc : ses mises à jour sont recherchées seules et comptées, et *Tout mettre à jour*, les planifications, les groupes,
  les filtres, le terminal, les fichiers et les scripts s'y appliquent ; sa ligne dit quel conteneur il est
  (*LXC 106 · Proxmox (pve)*), et *Démarrer* (à la place de *Réveiller*) le démarre par son nœud quand il est arrêté.
  L'installeur, qui porte la clé d'inscription, est écrit sur le nœud pour root seul et effacé aussitôt.
- **Décoché :** loco désinstalle l'agent du conteneur et le poste quitte Mon parc, avec son historique. *Retirer
  l'agent* ou *Oublier* sur la fiche du poste le décochent aussi, pour que loco ne le réinstalle pas.
- **Recoché :** loco réinstalle l'agent (un nouveau poste).

loco aligne les conteneurs sur ces choix à chaque relevé du nœud (toutes les 10 minutes tant que des conteneurs sont
gérés), pour ceux qui tournent sur le nœud relié par SSH ; un conteneur arrêté est traité à son démarrage. Un essai en
échec attend avant le suivant (1 heure, puis 2, 4… jusqu'à 24 heures) — *Réessayer* le lance tout de suite. Un conteneur
où tourne l'agent d'un autre serveur loco n'est repris que si vous le cochez vous-même. Un agent installé à la main est
reconnu au relevé suivant. Les conteneurs gérés qui n'ont pas encore l'agent apparaissent dans Mon parc avec l'état de
leur installation ; les autres n'y sont pas. Le conteneur doit avoir systemd (Debian, Ubuntu, Rocky Linux, AlmaLinux…).

## Terminal

*Terminal* ouvre un shell **root** sur le nœud, tenu par loco comme celui de Home Assistant (session journalisée).

## Droits

*Consulter Proxmox*, *Mettre à jour Proxmox* (rechercher et installer), *Redémarrer Proxmox*, *Ouvrir un terminal
Proxmox*, *Gérer les conteneurs Proxmox*, *Relier des serveurs Proxmox* (aussi la liaison SSH). Aucun profil livré ne les donne, sauf
Administrateur.

---

[← Retour à la présentation](../../README.fr.md) · [Toute la documentation](README.md)
