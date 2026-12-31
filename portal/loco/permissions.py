"""Catalogue fermé de droits, profils persistants et politique de chaque route du portail.

Les profils sont partagés entre comptes. Aucun droit inconnu n'accorde d'accès ; les prérequis sont
explicites. Le profil admin reste protégé et reçoit les futurs droits d'administration.
"""
import json
import unicodedata
from .i18n import L_, N_, _, gettext

# clé, libellé, description, prérequis, droit sensible
GROUPS = [
    (L_("Vue d'ensemble"), [
        ("dashboard.view", L_("Consulter la vue d'ensemble"), L_("Indicateurs globaux des caches, dépôts et services."), (), False),
    ]),
    (L_("Parc et accès distant"), [
        ("fleet.view", L_("Consulter les appareils"), L_("Inventaires, logiciels remontés et historique des actions."), (), False),
        ("fleet.enroll", L_("Inscrire des appareils"), L_("Afficher la clé et les commandes d'installation de l'agent."), ("fleet.view",), True),
        ("fleet.scan", L_("Demander un inventaire"), L_("Actualiser les informations d'un appareil."), ("fleet.view",), False),
        ("fleet.rename", L_("Nommer les appareils"), L_("Donner un nom personnalisé à un appareil, affiché à la place de son nom d'hôte."), ("fleet.view",), False),
        ("fleet.update", L_("Mettre à jour un appareil"), L_("Système, Flatpak et logiciels installés (catalogue de loco, et winget sous Windows)."), ("fleet.view",), True),
        ("fleet.bulk_update", L_("Mettre à jour tout le parc"), L_("Lancer les mises à jour sur tous les appareils concernés."), ("fleet.update",), True),
        ("fleet.install", L_("Déployer un logiciel"), L_("Installer ou mettre à jour un logiciel du catalogue sur un appareil."), ("fleet.view", "windows.view"), True),
        ("fleet.bulk_install", L_("Déployer sur des groupes ou plusieurs postes"), L_("Déploiements de logiciels sur plusieurs appareils ou sur un groupe."), ("fleet.install",), True),
        ("fleet.groups", L_("Gérer les groupes de machines"), L_("Créer les groupes et organiser leurs membres, sans déployer de logiciel."), ("fleet.view",), False),
        ("deployments.view", L_("Consulter les déploiements"), L_("Versions, cibles confirmées, avancement et résultats par poste."), ("fleet.view", "windows.view"), False),
        ("fleet.reboot", L_("Redémarrer les appareils"), L_("Redémarrage direct ou après une mise à jour."), ("fleet.view",), True),
        ("fleet.block", L_("Bloquer des mises à jour"), L_("Empêcher l'installation d'une mise à jour sur tout le parc ou un groupe, et lever ce blocage."), ("fleet.view",), True),
        ("fleet.wake", L_("Réveiller les appareils"), L_("Allumer à distance un poste éteint, branché en Ethernet sur un réseau joignable (Wake-on-LAN)."), ("fleet.view",), False),
        ("fleet.remove", L_("Désinstaller des logiciels et retirer des agents"), L_("Désinstaller un logiciel d'un appareil (paquet, programme, application), retirer l'agent loco ou oublier un appareil."), ("fleet.view",), True),
        ("fleet.addresses", L_("Gérer le plan d'adressage"), L_("Analyser les réseaux du serveur loco (appareils présents, adresse MAC, nom DNS) et noter une adresse IP (réservée, imprimante…) sur la page Adresses IP."), ("fleet.view",), False),
        ("fleet.settings", L_("Configurer le parc"), L_("Seuil des pastilles, clé d'inscription et adresses du serveur annoncées aux agents."), ("fleet.view",), True),
        ("remote.terminal", L_("Ouvrir un terminal distant"), L_("Shell root ou PowerShell SYSTEM : contrôle privilégié du poste."), ("fleet.view",), True),
        ("remote.desktop", L_("Ouvrir le bureau noVNC"), L_("Contrôler le bureau, y compris l’UAC et l’écran verrouillé sous Windows (SYSTEM)."), ("fleet.view",), True),
        ("remote.consent", L_("Régler l'accord avant le bureau distant"), L_("Exiger ou non que la personne devant le poste accepte chaque ouverture du bureau distant."), ("fleet.view",), True),
        ("remote.adb", L_("Ouvrir un terminal adb"), L_("Shell adb d'un appareil Android (utilisateur « shell » d'Android : applications, réglages, journaux) et son appairage."), ("fleet.view",), True),
        ("remote.files", L_("Gérer les fichiers du poste"), L_("Parcourir, téléverser, modifier et supprimer les fichiers du poste (accès complet, en root ou SYSTEM)."), ("fleet.view",), True),
        ("remote.events", L_("Consulter l'observateur d'événements"), L_("Lire les journaux d'événements des postes Windows (Système, Application, Sécurité…), sans rien y modifier."), ("fleet.view",), True),
        ("remote.services", L_("Consulter les services Windows"), L_("Voir les services d'un poste Windows, leur état, leur type de démarrage et leurs dépendances, sans rien y modifier."), ("fleet.view",), True),
        ("remote.services_manage", L_("Gérer les services Windows"), L_("Démarrer, arrêter ou redémarrer un service d'un poste Windows et changer son type de démarrage."), ("fleet.view", "remote.services"), True),
        ("fleet.reserve", L_("Se réserver un appareil"), L_("Se réserver un appareil avec un mot de passe : les autres comptes doivent le saisir pour ouvrir son terminal, son bureau à distance ou ses fichiers, ou pour le redémarrer. Le reste (mises à jour sans redémarrage, scripts, retrait de l'agent…) leur reste ouvert selon leurs droits."), ("fleet.view",), True),
    ]),
    (L_("Paquets APT"), [
        ("linux.view", L_("Consulter les dépôts APT"), L_("Paquets et commandes de branchement."), (), False),
        ("linux.create", L_("Créer un dépôt APT"), L_("Ajouter une distribution ou une version."), ("linux.view",), False),
        ("linux.upload", L_("Importer des paquets APT"), L_("Ajouter des fichiers .deb."), ("linux.view",), True),
        ("linux.copy", L_("Copier des paquets APT"), L_("Copier entre les dépôts locaux."), ("linux.view",), True),
        ("linux.delete", L_("Supprimer des paquets APT"), L_("Retirer des paquets du dépôt."), ("linux.view",), True),
    ]),
    (L_("Paquets RPM"), [
        ("rpm.view", L_("Consulter les dépôts RPM"), L_("Paquets et commandes de branchement."), (), False),
        ("rpm.create", L_("Créer un dépôt RPM"), L_("Ajouter une version majeure."), ("rpm.view",), False),
        ("rpm.upload", L_("Importer des paquets RPM"), L_("Ajouter des fichiers .rpm."), ("rpm.view",), True),
        ("rpm.delete", L_("Supprimer des paquets RPM"), L_("Retirer des paquets du dépôt."), ("rpm.view",), True),
    ]),
    (L_("Flatpak"), [
        ("flatpak.view", L_("Consulter Flatpak"), L_("Cache, dépôt local et commandes de branchement."), (), False),
        ("flatpak.upload", L_("Importer une application Flatpak"), L_("Ajouter un bundle au dépôt local."), ("flatpak.view",), True),
        ("flatpak.delete", L_("Supprimer une application Flatpak"), L_("Retirer une référence du dépôt local."), ("flatpak.view",), True),
    ]),
    (L_("Logiciels Windows et centre de logiciels"), [
        ("windows.view", L_("Consulter le catalogue local"), L_("Logiciels Windows et installeurs disponibles."), (), False),
        ("windows.groups", L_("Gérer les groupes de logiciels"), L_("Regrouper les logiciels du catalogue pour les déployer ensemble."), ("windows.view",), False),
        ("windows.add", L_("Ajouter un logiciel au catalogue"), L_("Téléverser un installeur ou le télécharger depuis une URL."), ("windows.view",), True),
        ("windows.edit", L_("Modifier un logiciel"), L_("Version, détection et arguments d'installation silencieuse."), ("windows.view",), True),
        ("windows.refresh", L_("Actualiser les installeurs"), L_("Retélécharger et rechercher les nouvelles versions WinGet."), ("windows.view",), True),
        ("windows.delete", L_("Supprimer un logiciel"), L_("Retirer son installeur du catalogue local."), ("windows.view",), True),
        ("store.view", L_("Parcourir le centre de logiciels"), L_("Rechercher et consulter les fiches publiques WinGet."), (), False),
        ("store.refresh", L_("Actualiser l'index du centre de logiciels"), L_("Télécharger à nouveau l'index WinGet."), ("store.view",), False),
        ("store.import", L_("Importer depuis le centre de logiciels"), L_("Ajouter un installeur vérifié au catalogue local."), ("store.view", "windows.add"), True),
    ]),
    (L_("Applications Android"), [
        ("android.view", L_("Consulter les applications Android"), L_("Catalogue, dépôts F-Droid et sources des applications Android."), (), False),
        ("android.manage", L_("Gérer les applications et les sources Android"),
         L_("Ajouter ou retirer des applications du catalogue et des dépôts F-Droid (une source est une clé de confiance)."), ("android.view",), True),
    ]),
    (L_("Home Assistant"), [
        ("homeassistant.view", L_("Consulter Home Assistant"), L_("Versions, mises à jour disponibles, modules, sauvegardes, santé et journal des instances reliées."), (), False),
        ("homeassistant.update", L_("Mettre à jour Home Assistant"), L_("Lancer les mises à jour du cœur, du système, du Supervisor et des modules complémentaires."), ("homeassistant.view",), True),
        ("homeassistant.backup", L_("Sauvegarder Home Assistant"), L_("Lancer une sauvegarde complète de l'instance."), ("homeassistant.view",), False),
        ("homeassistant.restart", L_("Redémarrer Home Assistant"), L_("Redémarrer Home Assistant ou le système qui l'héberge."), ("homeassistant.view",), True),
        ("homeassistant.shell", L_("Ouvrir un terminal Home Assistant"), L_("Shell du module SSH de Home Assistant : accès complet à sa configuration et à la commande ha."), ("homeassistant.view",), True),
        ("homeassistant.manage", L_("Relier des instances Home Assistant"), L_("Ajouter ou retirer une instance, voir la clé publique de loco et confirmer la clé d'hôte de Home Assistant."), ("homeassistant.view",), True),
    ]),
    (L_("Proxmox VE"), [
        ("proxmox.view", L_("Consulter Proxmox"), L_("Machines et conteneurs des serveurs Proxmox reliés, leurs sauvegardes et l'historique des tâches."), (), False),
        ("proxmox.backup", L_("Sauvegarder les machines Proxmox"), L_("Lancer, planifier ou annuler la sauvegarde de machines, avec la conservation choisie."), ("proxmox.view",), True),
        ("proxmox.update", L_("Mettre à jour Proxmox"), L_("Rechercher et installer les mises à jour du système d'un serveur relié par SSH (apt-get dist-upgrade)."), ("proxmox.view",), True),
        ("proxmox.lxc_agent", L_("Gérer les conteneurs Proxmox"), L_("Choisir les conteneurs LXC que loco gère : il y pose son agent (chacun devient un poste de Mon parc) ou l'en retire, automatiquement, par la liaison SSH du nœud."), ("proxmox.view", "fleet.enroll", "fleet.remove"), True),
        ("proxmox.restart", L_("Redémarrer Proxmox"), L_("Redémarrer un serveur relié par SSH : ses machines virtuelles et conteneurs s'arrêtent le temps du redémarrage."), ("proxmox.view",), True),
        ("proxmox.shell", L_("Ouvrir un terminal Proxmox"), L_("Shell root d'un serveur relié par SSH : accès complet au système et à toutes ses machines."), ("proxmox.view",), True),
        ("proxmox.manage", L_("Relier des serveurs Proxmox"), L_("Ajouter ou retirer un serveur et son jeton d'API, confirmer son certificat, déclarer un NAS comme stockage, relier ou délier son accès SSH."), ("proxmox.view",), True),
    ]),
    (L_("Équipements réseau"), [
        ("network.view", L_("Consulter les équipements réseau"), L_("Switchs et pare-feu reliés : modèle, version, ports, état, historique des tâches et des sauvegardes."), (), False),
        ("network.backup", L_("Sauvegarder et lire les configurations"), L_("Lancer une sauvegarde de la configuration, la consulter, la comparer et la télécharger (elle peut contenir des secrets de l'équipement)."), ("network.view",), True),
        ("network.firmware", L_("Installer un firmware"), L_("Déposer un firmware dans la bibliothèque et l'installer sur un équipement."), ("network.view",), True),
        ("network.restart", L_("Redémarrer un équipement réseau"), L_("Redémarrer un switch ou un pare-feu : le trafic qui le traverse est coupé le temps du redémarrage."), ("network.view",), True),
        ("network.shell", L_("Ouvrir un terminal sur un équipement"), L_("Ligne de commande de l'équipement avec le compte enregistré : accès complet à sa configuration."), ("network.view",), True),
        ("network.manage", L_("Relier des équipements réseau"), L_("Ajouter ou retirer un équipement, son compte et son mot de passe, confirmer sa clé d'hôte ou son certificat."), ("network.view",), True),
    ]),
    (L_("Partages de fichiers"), [
        ("samba.view", L_("Consulter les partages de fichiers"), L_("Partages du serveur loco : partitions, place occupée et son historique, utilisateurs Samba et leurs droits, connexions en cours."), (), False),
        ("samba.manage", L_("Gérer les partages de fichiers"), L_("Installer Samba, créer, modifier ou retirer un partage et sa taille limite, ajouter les utilisateurs Samba (comptes loco ou non), choisir leur mot de passe et leurs droits."), ("samba.view",), True),
        ("samba.files", L_("Ouvrir les partages dans le navigateur"), L_("Parcourir, téléverser, télécharger, renommer, déplacer et supprimer les fichiers des partages depuis loco : tous les partages avec le droit « Gérer les partages de fichiers », sinon ceux de l'utilisateur Samba lié au compte, avec ses droits sur le réseau (lecture, ou lecture et écriture)."), (), True),
    ]),
    (L_("Tailscale"), [
        ("tailscale.view", L_("Consulter Tailscale"), L_("Appareils du tailnet : adresses Tailscale, connexion, version du client, expiration des clés et routes de sous-réseau ; relire le tailnet."), (), False),
        ("tailscale.manage", L_("Relier Tailscale"), L_("Enregistrer ou retirer le client OAuth ou la clé d'API avec lesquels loco lit le tailnet."), ("tailscale.view",), True),
    ]),
    (L_("Wazuh"), [
        ("wazuh.view", L_("Consulter Wazuh"), L_("État de l'agent Wazuh sur les postes du parc."), ("fleet.view",), False),
        ("wazuh.install", L_("Installer et retirer l'agent Wazuh"), L_("Poser l'agent Wazuh sur des postes, le mettre à jour ou le retirer (en root ou SYSTEM)."), ("wazuh.view",), True),
        ("wazuh.manage", L_("Régler Wazuh"), L_("Adresse du manager, mot de passe d'enrôlement, groupe et version de l'agent."), ("wazuh.view",), True),
    ]),
    (L_("Cache Windows Update"), [
        ("wu.view", L_("Consulter le cache Windows Update"), L_("Statistiques, domaines et commandes DNS."), (), False),
        ("wu.configure", L_("Modifier les domaines du cache"), L_("Changer les destinations relayées par le serveur."), ("wu.view",), True),
    ]),
    (L_("Serveur loco"), [
        ("system.view", L_("Consulter le système"), L_("Services, certificats, versions et état des sauvegardes."), (), False),
        ("system.configure", L_("Configurer le serveur"), L_("Réseaux autorisés, fonctions, proxy et stockage de l'appliance."), ("system.view",), True),
        ("system.update", L_("Mettre à jour le serveur"), L_("Paquets du système (noyau, correctifs de sécurité) et, sur l'appliance, loco."), ("system.view",), True),
        ("system.reboot", L_("Redémarrer le serveur"), L_("Demander un redémarrage du serveur loco."), ("system.view",), True),
        ("alerts.view", L_("Consulter les alertes"), L_("Voir la configuration des notifications et leur état."), (), False),
        ("alerts.configure", L_("Configurer les alertes"), L_("Canaux (e-mail, webhook), règles et seuils des notifications."), ("alerts.view",), True),
    ]),
    (L_("Scripts"), [
        ("scripts.view", L_("Consulter les scripts"), L_("Bibliothèque de scripts et résultats de leurs exécutions."), (), False),
        ("scripts.edit", L_("Gérer les scripts"), L_("Créer, modifier et supprimer des scripts PowerShell ou shell."), ("scripts.view",), True),
        ("scripts.run", L_("Exécuter un script sur des postes"), L_("Lancer un script en SYSTEM (Windows) ou root (Linux) sur des appareils ou groupes."),
         ("scripts.view", "fleet.view"), True),
    ]),
    (L_("Utilisateurs, profils et audit"), [
        ("users.view", L_("Consulter les comptes"), L_("Identifiants, profils, état et dernière connexion."), (), False),
        ("users.approve", L_("Approuver les comptes d'annuaire"), L_("Attribuer un profil à une nouvelle identité LDAP ou RADIUS et l'autoriser à accéder à loco."), ("users.view",), True),
        ("sso.manage", L_("Gérer les annuaires"), L_("Ajouter, tester et configurer les annuaires LDAP et RADIUS ; révoquer leurs connexions."), ("users.view",), True),
        ("users.create", L_("Créer des comptes"), L_("Attribuer uniquement des profils dont vous possédez tous les droits."), ("users.view",), True),
        ("users.edit", L_("Modifier les comptes"), L_("Changer le profil, activer ou désactiver les comptes que vous pouvez gérer."), ("users.view",), True),
        ("users.reset", L_("Réinitialiser les mots de passe"), L_("Comptes que vous pouvez gérer ; leurs sessions sont fermées."), ("users.view",), True),
        ("users.delete", L_("Supprimer des comptes"), L_("Comptes que vous pouvez gérer, sauf votre propre compte."), ("users.view",), True),
        ("roles.view", L_("Consulter les profils d'accès"), L_("Voir les droits accordés par chaque profil."), (), False),
        ("roles.manage", L_("Gérer les profils d'accès"), L_("Créer, modifier ou supprimer des profils dans la limite de vos droits."), ("roles.view", "users.view"), True),
        ("audit.view", L_("Consulter le journal"), L_("Historique des connexions et actions d'administration."), (), False),
        ("audit.export", L_("Exporter le journal"), L_("Télécharger le journal en JSON, sur une période ou en entier."), ("audit.view",), True),
        ("audit.configure", L_("Configurer la conservation du journal"), L_("Durée de conservation des événements."), ("audit.view",), True),
        ("syslog.configure", L_("Envoyer les journaux vers un serveur syslog"), L_("Choisir le serveur syslog et ce qui lui est envoyé : le journal de loco, les journaux des postes, ou les deux."), ("audit.view",), True),
    ]),
    (L_("MCP et API"), [
        ("mcp.manage", L_("Créer des clés MCP et API"),
         L_("Créer des clés limitées à ses propres droits, pour un client MCP ou l'API REST, et révoquer celles des comptes que "
            "l'on peut gérer. Sans ce droit, un compte voit et révoque quand même ses propres clés."), (), True),
    ]),
]
PERMISSIONS = {item[0]: {"key": item[0], "label": item[1], "description": item[2],
                        "requires": item[3], "sensitive": item[4]}
               for _, items in GROUPS for item in items}
VIEWER = {"dashboard.view", "fleet.view", "linux.view", "rpm.view", "flatpak.view", "windows.view", "wu.view", "deployments.view",
          "android.view"}
DEFAULTS = {
    "pending": (N_("Sans accès"), N_("Aucun droit. Les nouvelles identités d'annuaire attendent une approbation administrative."), set()),
    "admin": (N_("Administrateur"), N_("Accès complet, y compris aux futurs droits. Profil protégé."), set(PERMISSIONS)),
    "viewer": (N_("Lecture seule"), N_("Consultation des appareils, caches et catalogues locaux."), VIEWER),
    "operator": (N_("Opérateur"), N_("Inventaire, mises à jour individuelles et déploiement. Sans terminal, bureau ni redémarrage."),
                 VIEWER | {"fleet.scan", "fleet.update", "fleet.install", "fleet.wake", "fleet.rename", "remote.events", "remote.services"}),
    "repository_manager": (N_("Gestionnaire des dépôts"), N_("Gestion des paquets et installeurs. Aucun déploiement sur les postes."),
                           {k for k in PERMISSIONS if k.split('.')[0] in {"linux", "rpm", "flatpak", "windows", "store", "android"}} | {"dashboard.view"}),
    "auditor": (N_("Auditeur"), N_("Consultation, journal et son export, comptes et profils. Aucune modification."),
                VIEWER | {"store.view", "system.view", "users.view", "roles.view", "audit.view", "audit.export", "alerts.view", "remote.events", "remote.services"}),
}

# Chaque route privée est déclarée. Une nouvelle route oubliée est refusée par défaut.
# Plusieurs droits représentent des alternatives pour une même page de consultation.
ENDPOINTS = {
    "index": "dashboard.view", "api_status": "dashboard.view", "api_network": "dashboard.view",
    "enrollment": ("fleet.enroll", "linux.view", "rpm.view", "flatpak.view", "windows.view", "wu.view",
                   "proxmox.manage", "homeassistant.manage"),
    "agent_enroll_msi": "fleet.enroll", "agent_enroll_apk": "fleet.enroll",
    "linux": "linux.view", "linux_repository_create": "linux.create", "linux_upload": "linux.upload",
    "linux_copy": "linux.copy", "linux_delete": "linux.delete",
    "rpm": "rpm.view", "rpm_repository_create": "rpm.create", "rpm_upload": "rpm.upload", "rpm_delete": "rpm.delete",
    "flatpak": "flatpak.view", "flatpak_upload": "flatpak.upload", "flatpak_delete": "flatpak.delete",
    "windows_apps": "windows.view", "api_apps": "windows.view", "windows_apps_add": "windows.add",
    "windows_apps_edit": "windows.edit", "windows_apps_refresh": "windows.refresh", "windows_apps_delete": "windows.delete", "windows_apps_delete_selected": "windows.delete",
    "windows_apps_trust_source": "windows.refresh",
    "software_store": "store.view", "software_store_detail": "store.view", "software_store_refresh": "store.refresh",
    "winget_search": "store.view", "winget_add": "store.import", "winget_update": "windows.refresh",
    "software_detail": "windows.view",
    "software_groups": "windows.view", "software_group_editor": "windows.view",
    "software_group_save": "windows.groups", "software_group_delete": "windows.groups", "software_group_rename": "windows.groups",
    "software_group_attach": "windows.groups", "store_group_attach": "windows.groups",
    "fleet_groups": "fleet.view", "fleet_group_editor": "fleet.view",
    "fleet_group_save": "fleet.groups", "fleet_group_delete": "fleet.groups", "fleet_group_rename": "fleet.groups", "fleet_group_membership": "fleet.groups",
    "fleet_host_group_membership": "fleet.groups",
    "deployments": ("deployments.view", "fleet.install"), "deployment_detail": ("deployments.view", "fleet.install"),
    "deployment_compose": "fleet.install", "deployment_preview": "fleet.install",
    "deployment_compose_linux": "fleet.install", "deployment_preview_linux": "fleet.install",
    "deployment_compose_android": "fleet.install", "deployment_preview_android": "fleet.install",
    "android_apps": "android.view", "android_store": "android.view", "android_store_detail": "android.view",
    "android_icon": "android.view", "android_sources": "android.view",
    "android_source_add_known": "android.manage", "android_source_check": "android.manage", "android_source_add": "android.manage",
    "android_source_toggle": "android.manage", "android_source_delete": "android.manage", "android_sources_refresh": "android.manage",
    "android_app_add": "android.manage", "android_app_delete": "android.manage",
    "fleet_adb_pair": "remote.adb", "fleet_adb_connect": "remote.adb", "fleet_adb_forget": "remote.adb",
    "fleet_adb_permissions": "remote.adb",
    "fleet_adb_wake": "remote.adb", "fleet_adb_lockstate": "remote.adb", "fleet_adb_unlock": "remote.adb",
    "fleet_adb_calibrate": "remote.adb", "fleet_adb_screen": "remote.adb", "fleet_adb_input": "remote.adb",
    "fleet_adb_stream": "remote.adb",
    "deployment_confirm": "fleet.install", "deployment_cancel": ("fleet.install", "fleet.bulk_update"),
    "deployment_next_wave": ("fleet.install", "fleet.bulk_update"),
    "deployments_legacy": ("deployments.view", "fleet.install"),
    "software_icon": ("windows.view", "store.view", "fleet.view"),
    "windows_update": "wu.view", "api_wu": "wu.view", "windows_update_dns": "wu.view",
    "windows_update_domains": "wu.configure",
    "windows_update_proxy": "wu.configure",
    "cache_state": ("wu.view", "linux.view", "rpm.view", "flatpak.view"),
    "cache_purge": ("wu.configure", "linux.delete", "rpm.delete", "flatpak.delete"),
    "fleet": "fleet.view", "fleet_device": "fleet.view", "fleet_device_live": "fleet.view", "fleet_device_progress": "fleet.view", "fleet_action": "fleet.view",
    "fleet_rename": "fleet.rename",
    "fleet_updates": "fleet.view", "update_blocks": "fleet.view", "update_block_add": "fleet.block", "update_block_remove": "fleet.block",
    "syslog_settings": "syslog.configure", "syslog_save": "syslog.configure", "syslog_test": "syslog.configure",
    "fleet_cancel_command": "fleet.view", "fleet_search": "fleet.view", "fleet_windows_update": "fleet.update",
    "fleet_group_windows_update": "fleet.update",
    "schedules": "fleet.view", "schedule_editor": ("fleet.update", "fleet.reboot", "scripts.run"),
    "schedule_save": ("fleet.update", "fleet.reboot", "scripts.run"), "schedule_toggle": ("fleet.update", "fleet.reboot", "scripts.run"),
    "schedule_delete": ("fleet.update", "fleet.reboot", "scripts.run"),
    "fleet_update_all": "fleet.bulk_update", "fleet_update_selected": "fleet.update", "fleet_reboot_selected": "fleet.reboot", "fleet_scan_selected": "fleet.scan",
    "fleet_ip": "fleet.view", "fleet_ip_scan": "fleet.addresses", "fleet_ip_note": "fleet.addresses",
    "tailscale": "tailscale.view", "tailscale_refresh": "tailscale.view", "tailscale_settings": "tailscale.manage",
    "tailscale_unlink": "tailscale.manage",
    "fleet_rotate_key": "fleet.settings", "fleet_set_key": "fleet.settings", "fleet_group_rotate_key": "fleet.settings", "fleet_threshold": "fleet.settings",
    "fleet_status_scope": "fleet.settings", "fleet_group_status_scope": "fleet.settings",
    "fleet_server_address": "fleet.settings", "fleet_settings": "fleet.settings",
    "remote_open": ("remote.terminal", "remote.desktop", "remote.files", "remote.adb", "remote.events", "remote.services"),
    "remote_session": ("remote.terminal", "remote.desktop", "remote.files", "remote.adb", "homeassistant.shell", "proxmox.shell", "network.shell"),
    "remote_io": ("remote.terminal", "remote.desktop", "remote.files", "remote.adb", "remote.events", "remote.services", "homeassistant.shell", "proxmox.shell", "network.shell"),
    "remote_unlock_code": "remote.desktop",
    "wazuh": "wazuh.view", "wazuh_settings": "wazuh.manage", "wazuh_versions": "wazuh.manage",
    "wazuh_install": "wazuh.install", "wazuh_remove": "wazuh.install", "wazuh_access": "wazuh.manage",
    "wazuh_access_confirm": "wazuh.manage", "wazuh_access_test": "wazuh.manage", "wazuh_access_delete": "wazuh.manage",
    "homeassistant": "homeassistant.view", "homeassistant_host": "homeassistant.view", "homeassistant_refresh": "homeassistant.view", "homeassistant_log": "homeassistant.view",
    "homeassistant_update": "homeassistant.update", "homeassistant_fleet_update": "homeassistant.update", "homeassistant_backup": "homeassistant.backup",
    "homeassistant_restart": "homeassistant.restart", "homeassistant_shell": "homeassistant.shell",
    "homeassistant_link": "homeassistant.manage", "homeassistant_confirm": "homeassistant.manage",
    "homeassistant_hostkey": "homeassistant.manage", "homeassistant_delete": "homeassistant.manage",
    "backups": ("system.view", "homeassistant.view", "proxmox.view", "network.view"),
    "backup_plan_save": ("homeassistant.backup", "proxmox.backup"), "backup_plan_toggle": ("homeassistant.backup", "proxmox.backup"),
    "backup_plan_delete": ("homeassistant.backup", "proxmox.backup"),
    "backups_homeassistant_copy": "homeassistant.backup", "backups_homeassistant_keep": "homeassistant.backup",
    "proxmox_link": "proxmox.manage", "proxmox_confirm": "proxmox.manage", "proxmox_certificate": "proxmox.manage",
    "proxmox_delete": "proxmox.manage", "proxmox_storage_add": "proxmox.manage", "proxmox_refresh": "proxmox.view",
    "proxmox_backup": "proxmox.backup", "proxmox_cancel": "proxmox.backup",
    "proxmox_system_host": "proxmox.view", "proxmox_system_refresh": "proxmox.view",
    "proxmox_system_update": "proxmox.update", "proxmox_fleet_update": "proxmox.update", "proxmox_system_check": "proxmox.update",
    "proxmox_lxc_action": ("proxmox.lxc_agent", "fleet.wake"), "proxmox_lxc_managed": "proxmox.lxc_agent", "proxmox_lxc_auto": "proxmox.lxc_agent",
    "proxmox_system_reboot": "proxmox.restart", "proxmox_fleet_reboot": "proxmox.restart", "proxmox_shell": "proxmox.shell",
    "proxmox_ssh_link": "proxmox.manage", "proxmox_ssh_confirm": "proxmox.manage", "proxmox_ssh_unlink": "proxmox.manage",
    "network": "network.view", "network_device": "network.view", "network_refresh": "network.view",
    "network_add": "network.manage", "network_link": "network.manage", "network_confirm": "network.manage",
    "network_settings": "network.manage", "network_delete": "network.manage",
    "network_backup": "network.backup", "network_config": "network.backup", "network_config_download": "network.backup",
    "network_firmware": "network.firmware", "network_firmware_upload": "network.firmware", "network_firmware_delete": "network.firmware",
    "network_reboot": "network.restart", "network_shell": "network.shell",
    "shares": ("samba.view", "samba.files"), "shares_add": "samba.manage", "shares_edit": "samba.manage", "shares_delete": "samba.manage",
    "shares_install": "samba.manage", "shares_takeover": "samba.manage",
    "shares_user_add": "samba.manage", "shares_user_edit": "samba.manage", "shares_user_toggle": "samba.manage",
    "shares_user_delete": "samba.manage", "shares_session_cut": "samba.manage",
    "share_files": "samba.files", "share_files_list": "samba.files", "share_files_search": "samba.files",
    "share_files_usage": "samba.files", "share_files_size": "samba.files", "share_files_raw": "samba.files",
    "share_files_zip": "samba.files", "share_files_op": "samba.files", "share_files_job": "samba.files",
    "share_files_job_cancel": "samba.files", "share_files_upload": "samba.files", "share_files_upload_chunk": "samba.files",
    "share_files_upload_done": "samba.files", "share_files_upload_cancel": "samba.files",
    "fleet_remote_consent": "remote.consent", "fleet_group_remote_consent": "remote.consent",
    "fleet_reserve": "fleet.reserve", "fleet_reserve_release": "fleet.view", "fleet_reservation_lock": "fleet.view",
    "fleet_reservation_unlock": ("remote.terminal", "remote.desktop", "remote.files", "remote.adb", "fleet.reboot"),
    "system": "system.view", "system_time": "system.configure", "system_qemu_agent": "system.configure",
    "system_backup_download": "system.configure", "system_restore": "system.configure",
    "system_restore_upload": "system.configure", "system_backup_retention": "system.configure",
    "system_cert_renew": "system.configure", "system_cert_import": "system.configure", "system_cert_remove": "system.configure",
    "system_ca_import": "system.configure", "system_ca_remove": "system.configure", "system_csr": "system.configure",
    "system_csr_download": "system.configure", "system_enterprise_import": "system.configure",
    "system_tls_mode": "system.configure", "system_https_port": "system.configure", "system_portal_url": "system.configure", "system_internal_hosts": "system.configure", "fleet_wake_selected": "fleet.wake", "fleet_wake_policy": "fleet.wake", "fleet_wake_policy_selected": "fleet.wake",
    "system_backup_delete": "system.configure",
    "system_offsite": "system.configure", "system_offsite_test": "system.configure",
    "system_shell_enable": "system.configure", "system_shell_disable": "system.configure", "system_shell_open": "system.configure",
    "system_shell_io": "system.configure", "system_shell_home": "system.configure",
    "ha_page": "system.view", "ha_enable": "system.configure", "ha_join": "system.configure",
    "ha_failover": "system.configure", "ha_disable": "system.configure",
    "alerts": "alerts.view", "alerts_save": "alerts.configure", "alerts_test": "alerts.configure",
    "appliance_updates": "system.view", "appliance_job": "system.view",
    "appliance_operations_state": "system.view", "appliance_updates_post": "system.view",
    "appliance_settings": "system.configure", "appliance_settings_post": "system.configure",
    "appearance_logo_set": "system.configure", "appearance_logo_delete": "system.configure",
    "appearance_company_set": "system.configure", "appearance_company_delete": "system.configure",
    "instance_appearance": "system.configure", "instance_appearance_save": "system.configure",
    "instance_appearance_reset": "system.configure", "instance_appearance_login": "system.configure",
    "users": "users.view", "users_add": "users.create", "users_update": "users.edit",
    "users_approve": "users.approve",
    "sso_settings": "sso.manage", "directory_add": "sso.manage", "directory_update": "sso.manage", "directory_toggle": "sso.manage",
    "directory_delete": "sso.manage", "directory_move": "sso.manage", "directory_move_down": "sso.manage", "directory_test": "sso.manage", "directory_check": "sso.manage", "directory_authentik": "sso.manage", "sso_link": "sso.manage", "sso_unlink": "sso.manage",
    "users_reset": "users.reset", "users_mfa_reset": "users.reset", "users_passkeys_reset": "users.reset", "users_delete": "users.delete", "journal": "audit.view",
    "journal_export": "audit.export", "journal_retention": "audit.configure",
    "scripts": "scripts.view", "script_editor": "scripts.view", "script_save": "scripts.edit", "script_delete": "scripts.edit",
    "script_compose": "scripts.run", "script_run_start": "scripts.run", "script_run": "scripts.view",
    "script_run_cancel": "scripts.run", "script_runs_cancel_all": "scripts.run", "script_history_clear": "scripts.edit",
    "script_run_delete": "scripts.edit",
    # Réservé en plus au profil Administrateur (vérifié par la page).
    "features": "system.view", "features_save": "system.view",
    "roles": "roles.view", "roles_editor": "roles.view", "roles_add": "roles.manage",
    "roles_update": "roles.manage", "roles_delete": "roles.manage",
    "mcp_token_add": "mcp.manage", "mcp_token_update": "mcp.manage",
    "mcp_oauth_authorize": "mcp.manage", "mcp_installer": "mcp.manage",
}
ACCOUNT_ENDPOINTS = {"login", "login_mfa", "account", "logout", "set_language",
                     "account_mfa_setup", "account_mfa_codes", "account_mfa_disable", "account_mfa_recovery",
                     "account_appearance", "account_appearance_background", "account_appearance_background_delete",
                     "appearance_background", "account_appearance_logo", "account_appearance_logo_delete", "appearance_my_logo",
                     "account_avatar", "account_avatar_delete", "account_avatar_sso", "account_avatar_img", "account_dismiss_note",
                     "sso_start", "sso_callback",
                     "login_passkey_options", "login_passkey", "account_passkey_options", "account_passkey_add",
                     "account_passkey_rename", "account_passkey_delete",
                     # MCP et API : chaque compte voit et révoque ses propres clés (contrôles dans la vue).
                     "mcp_settings", "mcp_token_revoke"}
ACTION_PERMISSIONS = {"scan": "fleet.scan", "update": "fleet.update", "install-app": "fleet.install", "install-package": "fleet.install",
                      "remove-package": "fleet.remove",
                      "gpu-driver": "fleet.update",
                      "run-script": "scripts.run", "reboot": "fleet.reboot", "uninstall": "fleet.remove", "forget": "fleet.remove",
                      "wake": "fleet.wake", "wake-relay": "fleet.wake",
                      "install-apk": "fleet.install", "agent-update": "fleet.update", "wazuh": "wazuh.install",
                      "os-upgrade": "fleet.update", "software-repair": "fleet.update"}


def expand(values):
    selected = set(values)
    if not selected <= PERMISSIONS.keys():
        raise ValueError(_('Droit inconnu.'))
    while True:
        complete = selected | {r for key in selected for r in PERMISSIONS[key]["requires"]}
        if complete == selected:
            return frozenset(selected)
        selected = complete


def role_key(label):
    return unicodedata.normalize("NFKC", label).casefold()


def seed_roles(conn):
    for key, (label, description, grants) in DEFAULTS.items():
        grants = json.dumps(sorted(expand(grants)))
        conn.execute("INSERT OR IGNORE INTO access_roles (id,label,label_key,description,permissions,builtin) VALUES (?,?,?,?,?,1)",
                     (key, label, role_key(label), description, grants))
        # Modèles intégrés (non modifiables) : alignés sur cette version, y compris ses nouveaux droits.
        conn.execute("UPDATE access_roles SET description=?, permissions=? WHERE id=? AND builtin=1", (description, grants, key))
        # Nom renommé entre deux versions : appliqué sauf si un profil personnalisé porte déjà ce nom.
        conn.execute("UPDATE access_roles SET label=?, label_key=? WHERE id=? AND builtin=1 AND label!=? AND NOT EXISTS "
                     "(SELECT 1 FROM access_roles WHERE label_key=? AND id!=?)", (label, role_key(label), key, label, role_key(label), key))


def role_permissions(conn, role):
    row = conn.execute("SELECT permissions FROM access_roles WHERE id=?", (role,)).fetchone()
    if row is None:
        return frozenset()
    if role == "admin":
        return frozenset(PERMISSIONS)
    try:
        values = json.loads(row[0])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            return frozenset()
        selected = set(values) & PERMISSIONS.keys()
        # Ne jamais accorder implicitement un prérequis manquant dans une définition corrompue.
        while True:
            valid = {k for k in selected if set(PERMISSIONS[k]["requires"]) <= selected}
            if valid == selected:
                return frozenset(valid)
            selected = valid
    except (ValueError, TypeError):
        return frozenset()


def role_labels(conn):
    # Profils intégrés : libellé enregistré en français, traduit à l'affichage ; les profils créés restent tels quels.
    return {r["id"]: gettext(r["label"]) if r["builtin"] else r["label"]
            for r in conn.execute("SELECT id,label,builtin FROM access_roles ORDER BY builtin DESC,label COLLATE NOCASE")}


def role_details(conn):
    """Profils avec leur description (traduites pour les profils intégrés), dans l'ordre de role_labels."""
    return [{"id": r["id"], "label": gettext(r["label"]) if r["builtin"] else r["label"],
             "description": (gettext(r["description"]) if r["builtin"] else r["description"]) if r["description"] else ""}
            for r in conn.execute("SELECT id,label,description,builtin FROM access_roles ORDER BY builtin DESC,label COLLATE NOCASE")]


def revoke(conn, user_id):
    """Révocation atomique des connexions, sessions distantes et frappes en attente."""
    row = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
    if row:
        conn.execute("UPDATE devices SET state='active' WHERE state='removing' AND id IN "
                     "(SELECT device_id FROM device_commands WHERE created_by=? AND action='uninstall' AND state='queued')", (row[0],))
        conn.execute("UPDATE device_commands SET state='cancelled',finished_at=datetime('now','localtime'),"
                     "output='Accès révoqué avant transmission à l’agent.' WHERE created_by=? AND state='queued'", (row[0],))
    conn.execute("UPDATE users SET pw_version=pw_version+1 WHERE id=?", (user_id,))
    conn.execute("DELETE FROM remote_packets WHERE session_id IN (SELECT id FROM remote_sessions WHERE user_id=?)", (user_id,))
    conn.execute("UPDATE remote_sessions SET state='closed',error='Droits modifiés : reconnectez-vous.' WHERE user_id=? AND state!='closed'", (user_id,))
