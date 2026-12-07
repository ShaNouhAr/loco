[English](../tailscale.md) · **Français** · [Español](../es/tailscale.md)

# Tailscale

**Facultatif** — à activer dans *Administration › Fonctionnalités › Facultatif*.

Vous utilisez [Tailscale](https://tailscale.com) : loco lit votre tailnet par l'API de Tailscale, **en lecture seule**, et
montre ses appareils à côté de votre parc. Il ne change rien dans le tailnet et n'installe rien.

**Sommaire** —
[Relier le tailnet](#relier-le-tailnet) ·
[Ce que loco montre](#ce-que-loco-montre) ·
[Routeurs de sous-réseau](#routeurs-de-sous-réseau) ·
[Droits](#droits) ·
[Si ça ne marche pas](#si-ça-ne-marche-pas)

---

## Relier le tailnet

*Mon parc › Tailscale*, bloc **Accès à l'API de Tailscale** :

| Accès | Comment le créer | À savoir |
|---|---|---|
| **Client OAuth** (recommandé) | console d'administration de Tailscale › *Settings › Trust credentials* › client OAuth, avec la seule portée `devices:core:read` | son accès ne périme pas : loco en tire un jeton d'une heure à chaque lecture |
| **Clé d'API** | console d'administration de Tailscale › *Settings › Keys › Generate access token* | vaut tous les droits de son créateur et expire au bout de 90 jours au plus |

**Tailnet** : laissez `-` pour celui de l'accès. loco vérifie l'accès en lisant le tailnet avant de l'enregistrer ; le
secret est chiffré avec la clé du serveur et n'est plus jamais affiché. loco joint `api.tailscale.com` en HTTPS, par le
proxy du serveur s'il en a un. **Délier** efface l'accès et la liste des appareils de loco — révoquez ensuite le client
ou la clé dans la console de Tailscale.

## Ce que loco montre

loco relit le tailnet toutes les 5 minutes (**Relire** pour le faire tout de suite). Pour chaque appareil :

- ses **adresses Tailscale** (100.x et `fd7a:115c:a1e0::`) et son nom **MagicDNS** ;
- **connecté** au serveur de coordination de Tailscale, ou quand il a été vu ;
- la **version du client**, et *mise à jour disponible* quand Tailscale le dit ;
- sa **clé** : *n'expire pas*, *expire dans N jours* (signalée sous 14 jours) ou *expirée* ;
- ses **routes** : routes de sous-réseau approuvées, routes *à approuver* dans la console, *nœud de sortie* ;
- étiquettes, *partagé* (appareil d'un autre tailnet), *éphémère*, *à autoriser*, *même clé sur plusieurs machines* ;
- le **poste du parc** qu'il est : même adresse Tailscale déclarée par l'agent loco, sinon même nom.

Le haut de la page résume ce qui demande votre attention : clés expirées ou qui expirent bientôt, clients à mettre à
jour, routes en attente d'approbation, appareils à autoriser. La fiche d'un poste montre son entrée dans le tailnet, la
page [Adresses IP](fleet.md#adresses-ip) liste les adresses du tailnet, et l'outil MCP / REST `get_device` la rend dans
`network.tailscale`.

## Routeurs de sous-réseau

Un poste qui joint loco par un **routeur de sous-réseau** Tailscale (un téléphone Android avec *Utiliser les sous-réseaux
Tailscale*, par exemple) est vu par loco depuis l'adresse locale du routeur, pas la sienne. loco le reconnaît : l'adresse
locale du routeur figure parmi les points d'accès que Tailscale annonce, et Mon parc affiche *via Tailscale · nom du
routeur*, la fiche *routeur de sous-réseau Tailscale « nom du routeur » : le poste joint loco par Tailscale*. Même sans
l'intégration, l'adresse principale reste l'adresse du poste sur le réseau local.

## Droits

| Droit | Ce qu'il permet |
|---|---|
| **Consulter Tailscale** | la page Tailscale, relire le tailnet |
| **Relier Tailscale** (sensible) | enregistrer ou retirer le client OAuth ou la clé d'API |

## Si ça ne marche pas

| Message | À vérifier |
|---|---|
| *Tailscale refuse l'accès (HTTP 401/403)* | l'identifiant et le secret du client, ou la clé ; la portée du client OAuth doit permettre de lire les appareils |
| *Tailnet introuvable (HTTP 404)* | laissez `-`, ou donnez le nom exact du tailnet |
| *API Tailscale injoignable depuis ce serveur* | le DNS et l'accès HTTPS sortant du serveur, ou son proxy (*Administration › Configuration*) |

La dernière lecture reste affichée quand une nouvelle échoue, avec l'erreur au-dessus de la liste.

---

[← Retour à la présentation](../../README.fr.md) · [Toute la documentation](README.md)
