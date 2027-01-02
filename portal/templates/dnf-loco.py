# loco : greffon DNF. Tout passe par loco ; s'il ne répond pas en 5 secondes, ses dépôts sont lus à leur adresse officielle
# et le dépôt local est laissé de côté : les mises à jour continuent hors du réseau de loco.
# Géré par loco, réécrit par l'agent : ne pas modifier à la main.
import logging
import os
import socket
import threading
from urllib.parse import urlsplit

import dnf

WAIT = 5
logger = logging.getLogger("dnf.plugin")
LOCAL = ("remove", "erase", "autoremove", "mark", "history", "rpm")    # commandes qui ne lisent aucun dépôt


def answers(url):
    """Connexion établie en 5 secondes au plus, recherche du nom et adresses multiples comprises."""
    parts, joined = urlsplit(url), []

    def connect():
        try:
            socket.create_connection((parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)), WAIT).close()
            joined.append(True)
        except (OSError, ValueError):
            pass
    attempt = threading.Thread(target=connect, daemon=True)
    attempt.start()
    attempt.join(WAIT)
    return bool(joined)


def message(place):
    lang = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or ""
    if lang.startswith("fr"):
        return "loco (%s) ne répond pas : dépôts officiels lus en direct." % place
    if lang.startswith("es"):
        return "loco (%s) no responde: los repositorios oficiales se leen directamente." % place
    return "loco (%s) does not answer: official repositories are read directly." % place


class Loco(dnf.Plugin):
    name = "loco"

    def __init__(self, base, cli):
        super().__init__(base, cli)
        self.base, self.cli = base, cli

    def config(self):
        if self.base.conf.cacheonly or getattr(getattr(self.cli, "command", None), "_basecmd", "") in LOCAL:
            return
        seen = {}
        for repo in self.base.repos.iter_enabled():
            urls = list(repo.baseurl)
            if not (repo.id == "loco" or repo.id.startswith("loco-")) or not urls:
                continue
            place = urlsplit(urls[0]).netloc
            if place not in seen:
                seen[place] = answers(urls[0])
                if not seen[place]:
                    logger.warning(message(place))
            if seen[place]:
                repo.baseurl = urls[:1]     # avec deux adresses, DNF y répartirait les téléchargements : tout par loco
            elif len(urls) > 1:
                repo.baseurl = urls[1:]
            else:
                repo.disable()
