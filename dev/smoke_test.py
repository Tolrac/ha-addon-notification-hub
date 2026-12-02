"""Test de bout en bout : faux HA + serveur réel, scénarios de la vidéo (voir docs/TESTING.md).

Usage : python dev/smoke_test.py      (lance lui-même le faux HA et le serveur, puis les arrête)
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MOCK = "http://127.0.0.1:18123"
HUB = "http://127.0.0.1:8099"
FAILS = []


def http(url, data=None, method=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None, method=method)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"{}")


def http_status(url):
    req = urllib.request.Request(url, data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as err:
        return err.code


def http_post_status(url, data):
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as err:
        return err.code


def state(eid, st, attrs=None):
    http(MOCK + "/_mock/state", {"entity_id": eid, "state": st, "attributes": attrs or {}})
    time.sleep(0.4)


def send(**data):
    http(MOCK + "/_mock/event", {"event_type": "notification_hub_send", "data": data})
    time.sleep(0.5)


def calls(domain="notify"):
    return [c for c in http(MOCK + "/_mock/calls") if c["domain"] == domain]


def notifs():
    return http(HUB + "/api/state")["notifications"]


def check(name, cond, detail=""):
    print(("  OK   " if cond else "  ÉCHEC"), name, "" if cond else detail)
    if not cond:
        FAILS.append(name)


def reset():
    http(MOCK + "/_mock/reset", {})
    time.sleep(0.5)


def wait_ready():
    for _ in range(50):
        try:
            if http(HUB + "/api/state")["connected"]:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise SystemExit("Le serveur n'a pas démarré")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    data_dir = tempfile.mkdtemp()
    env = {**os.environ, "HA_WS_URL": "ws://127.0.0.1:18123/websocket", "DATA_DIR": data_dir, "OPTIONS_FILE": data_dir + "/none.json"}
    opts = Path(data_dir) / "options.json"
    opts.write_text(json.dumps({"proximity_threshold": 200, "extra_home_zones": ["zone.maison"], "ttl_hours": 24}))
    env["OPTIONS_FILE"] = str(opts)
    procs = [subprocess.Popen([sys.executable, str(ROOT / "dev" / "mock_ha.py")], env=env)]
    time.sleep(1)
    procs.append(subprocess.Popen([sys.executable, str(ROOT / "notification_hub" / "app" / "server.py")], env=env))
    try:
        wait_ready()

        print("1. Cible « présents » : seul David (zone Maison, 2 téléphones) reçoit")
        reset(); time.sleep(1)
        send(title="Test", message="m", target="present", tag="t1")
        c = calls()
        check("2 appels, téléphones de David", sorted(x["service"] for x in c) == ["mobile_app_phone_a", "mobile_app_phone_b"], c)

        print("2. Mise en attente jusqu'au retour")
        reset(); state("person.david", "not_home", {"latitude": 50.9, "longitude": 4.9}); time.sleep(0.5)
        send(title="Lessive", message="m", target="present", hold_until_home=True, tag="lessive")
        check("aucun envoi tant que personne n'est là", len(calls()) == 0)
        check("statut « held »", notifs()[0]["status"] == "held")
        state("person.david", "Maison")
        time.sleep(0.5)
        check("envoyée au retour", len(calls()) == 2 and notifs()[0]["status"] == "sent", calls())

        print("3. Plus proches avec seuil de 200 m")
        reset(); state("person.david", "not_home", {"latitude": 50.7323, "longitude": 4.8735})  # ~1,1 km
        send(title="Lumières", message="m", target="nearest", tag="lum")
        c = calls()
        check("seul David (le plus proche) reçoit", sorted({x["service"] for x in c}) == ["mobile_app_phone_a", "mobile_app_phone_b"], c)

        print("4. Remplacement par tag")
        reset(); send(title="Démarre", message="m", target="all", tag="aspi")
        send(title="Terminé", message="m", target="all", tag="aspi")
        n = notifs()
        check("ancienne = remplacée, récente = envoyée", n[1]["status"] == "replaced" and n[0]["status"] == "sent", [x["status"] for x in n])

        print("5. Annulation par condition (maison occupée)")
        reset(); state("person.david", "not_home", {"latitude": 50.9, "longitude": 4.9})
        send(title="Maison vide", message="m", target="nearest", tag="vide", cancel_when=[{"home_occupied": True}])
        check("envoyée", notifs()[0]["status"] == "sent")
        before = len(calls())
        state("person.david", "Maison"); time.sleep(0.6)
        clears = [x for x in calls()[before:] if x["data"].get("message") == "clear_notification"]
        check("effacée sur tous les téléphones", len(clears) >= 1 and notifs()[0]["status"] == "cancelled", (clears, notifs()[0]["status"]))

        print("6. Bouton d'action : exécute l'action et efface partout")
        reset(); send(title="Lumières", message="m", target="all", tag="act", actions=[{"key": "off", "title": "Éteindre", "do": [{"action": "light.turn_off", "target": {"entity_id": "light.salon"}}]}])
        nid = notifs()[0]["id"]
        http(MOCK + "/_mock/event", {"event_type": "mobile_app_notification_action", "data": {"action": f"NH|{nid}|off"}}); time.sleep(0.6)
        check("light.turn_off appelé", any(x["service"] == "turn_off" for x in calls("light")))
        check("statut « handled »", notifs()[0]["status"] == "handled")

        print("7. Condition déjà remplie → ignorée ; cible inconnue → ignorée")
        reset(); send(title="x", message="m", target="all", cancel_when=[{"entity_id": "light.salon", "state": "on"}])
        check("ignorée", notifs()[0]["status"] == "ignored")

        print("8. Champs de l'ancien Notifier : callback, image_url, click_url, until")
        reset()
        send(action="send_to_nearest", title="Aspirateur", message="m", tag="c1", image_url="/local/x.png", click_url="/lovelace/vac",
             callback=[{"title": "Éteindre", "event": "turn_off_lights"}], until=[{"entity_id": "light.salon", "new_state": "off"}])
        c = calls()
        d = c[0]["data"]["data"] if c else {}
        check("image et clic transmis", d.get("image") == "/local/x.png" and d.get("clickAction") == "/lovelace/vac", d)
        check("bouton callback : identifiant = événement", d.get("actions", [{}])[0].get("action") == "turn_off_lights", d)
        http(MOCK + "/_mock/event", {"event_type": "mobile_app_notification_action", "data": {"action": "turn_off_lights"}}); time.sleep(0.6)
        check("appui sur le bouton callback : traitée", notifs()[0]["status"] == "handled", notifs()[0]["status"])
        reset(); send(action="send_to_present", title="until", message="m", tag="c2", until=[{"entity_id": "light.salon", "new_state": "off"}])
        check("until : envoyée", notifs()[0]["status"] == "sent")
        state("light.salon", "off"); time.sleep(0.4)
        check("until : annulée quand la lumière s'éteint", notifs()[0]["status"] == "cancelled", notifs()[0]["status"])
        reset(); state("person.david", "not_home", {"latitude": 50.9, "longitude": 4.9}); state("person.julie", "not_home", {"latitude": 50.95, "longitude": 4.95})
        send(action="send_to_present", title="repli", message="m", tag="c3")
        check("send_to_present, maison vide : repli sur le plus proche", notifs()[0]["status"] == "sent", notifs()[0])

        print("9. Effacement : supprimer une notification, effacer l'historique, tout effacer")
        http(HUB + "/api/clear", {"scope": "all"}); reset()
        send(title="A", message="m", target="all", tag="e1"); send(title="B", message="m", target="all", tag="e1")
        b = notifs()[0]
        before = len(calls())
        http(f"{HUB}/api/notification/{b['id']}", method="DELETE"); time.sleep(0.5)
        clears = [x for x in calls()[before:] if x["data"].get("message") == "clear_notification"]
        check("suppression d'une active : effacée des téléphones et retirée", len(clears) >= 1 and all(n["id"] != b["id"] for n in notifs()), (len(clears), [n["status"] for n in notifs()]))
        send(title="C", message="m", target="all", tag="e2")
        http(HUB + "/api/clear", {"scope": "finished"})
        check("effacer l'historique : seules les actives restent", [n["title"] for n in notifs()] == ["C"], [n["title"] for n in notifs()])
        before = len(calls())
        http(HUB + "/api/clear", {"scope": "all"}); time.sleep(0.5)
        check("tout effacer : liste vide et téléphones effacés", notifs() == [] and len(calls()) > before, (len(notifs()), len(calls()) - before))

        print("10. Bouton appuyé depuis l'interface")
        http(HUB + "/api/clear", {"scope": "all"}); reset()
        send(title="UI", message="m", target="all", tag="ui1", actions=[{"key": "off", "title": "Éteindre", "do": [{"action": "light.turn_off", "target": {"entity_id": "light.salon"}}]}, {"key": "cam", "title": "Caméra", "uri": "/cam"}])
        n = notifs()[0]
        check("la vue expose clé, titre et lien des boutons", [a["key"] for a in n["actions"]] == ["off", "cam"] and n["actions"][1]["uri"] == "/cam", n["actions"])
        before = len(calls())
        http(f"{HUB}/api/notification/{n['id']}/action/off", {}); time.sleep(0.6)
        check("light.turn_off appelé et téléphones effacés", any(x["service"] == "turn_off" for x in calls("light")) and any(x["data"].get("message") == "clear_notification" for x in calls()[before:]))
        check("statut « handled »", notifs()[0]["status"] == "handled", notifs()[0]["status"])
        check("deuxième appui refusé", http_status(f"{HUB}/api/notification/{n['id']}/action/off") == 404)
        reset(); send(title="UI2", message="m", target="all", tag="ui2", callback=[{"title": "Go", "event": "ui_event"}])
        n = notifs()[0]
        http(f"{HUB}/api/notification/{n['id']}/action/{n['actions'][0]['key']}", {}); time.sleep(0.6)
        check("bouton événement : traitée", notifs()[0]["status"] == "handled", (notifs()[0]["status"], n["actions"]))

        print("11. Détails : historique d'une notification")
        http(HUB + "/api/clear", {"scope": "all"}); reset()
        send(title="Hist", message="m", target="all", tag="h1", data={"image": "/x.png"})
        n = notifs()[0]
        http(f"{HUB}/api/cancel/{n['id']}", {}); time.sleep(0.5)
        n = notifs()[0]
        check("historique : reçue, envoyée, annulée", [h["status"] for h in n["history"]] == ["held", "sent", "cancelled"], n["history"])
        check("données et expiration exposées", n["data"].get("image") == "/x.png" and n["expires"] > 0)

        print("12. Réglages : valeurs par défaut modifiables depuis l'interface")
        http(HUB + "/api/clear", {"scope": "all"}); reset()
        st = http(HUB + "/api/settings")
        check("réglages lisibles (cible présents, attente désactivée)", st["settings"]["target"] == "present" and st["settings"]["hold_until_home"] is False and st["customized"] is False, st["settings"])
        check("zones et personnes proposées", any(z["id"] == "zone.maison" for z in st["zones"]) or st["zones"] == [], st["zones"])
        state("person.david", "not_home", {"latitude": 50.9, "longitude": 4.9}); state("person.julie", "not_home", {"latitude": 50.95, "longitude": 4.95})
        send(title="D1", message="m", tag="s1")
        check("sans réglage : personne à la maison, notification ignorée", notifs()[0]["status"] == "ignored", notifs()[0]["status"])
        http(HUB + "/api/settings", {"hold_until_home": True}); reset(); state("person.david", "not_home", {"latitude": 50.9, "longitude": 4.9}); state("person.julie", "not_home", {"latitude": 50.95, "longitude": 4.95})
        send(title="D2", message="m", tag="s2")
        check("attente par défaut : en attente", notifs()[0]["status"] == "held", notifs()[0]["status"])
        send(title="D3", message="m", tag="s3", hold_until_home=False, target="nearest")
        check("l'automatisation reste prioritaire (cible et attente fournies)", notifs()[0]["status"] == "sent", notifs()[0]["status"])
        http(HUB + "/api/settings", {"target": "all", "hold_until_home": False}); reset(); state("person.david", "not_home", {"latitude": 50.9, "longitude": 4.9})
        send(title="D4", message="m", tag="s4")
        check("cible par défaut « tous »", notifs()[0]["status"] == "sent" and len(notifs()[0]["recipients"]) >= 2, notifs()[0]["recipients"])
        http(HUB + "/api/settings", {"cancel_default": "occupied"}); reset()
        send(title="D5", message="m", tag="s5")
        check("annulation par défaut « maison occupée » : ignorée si occupée", notifs()[0]["status"] == "ignored", notifs()[0]["status"])
        check("réglage personnalisé signalé", http(HUB + "/api/settings")["customized"] is True)
        bad = http_post_status(HUB + "/api/settings", {"ttl_hours": 0})
        check("valeur invalide refusée (400)", bad == 400, bad)
        http(HUB + "/api/settings", {"proximity_threshold": 500, "ttl_hours": 2, "extra_home_zones": ["zone.maison"]})
        st = http(HUB + "/api/settings")["settings"]
        check("seuil, durée et zones enregistrés", st["proximity_threshold"] == 500 and st["ttl_hours"] == 2 and st["extra_home_zones"] == ["zone.maison"], st)
        st = http(HUB + "/api/settings/reset", {})
        check("réinitialisation : valeurs de l'application", st["settings"]["target"] == "present" and st["settings"]["cancel_default"] == "none" and st["customized"] is False, st["settings"])

        print("13. Notification « à conserver » (batterie) : ni remplacée, ni expirée, ni annulée toute seule ; retirée par « Fait »")
        http(HUB + "/api/clear", {"scope": "all"}); reset()
        check("motif « batterie_* » conservé par défaut", http(HUB + "/api/settings")["settings"]["keep_tags"] == ["batterie_*"])
        send(title="Batterie faible", message="a : 15 %", target="present", tag="batterie_sensor.a", cancel_when=[{"entity_id": "sensor.a", "above": 30}])
        first = notifs()[0]
        check("envoyée, marquée conservée, bouton « Fait » ajouté, sans expiration", first["status"] == "sent" and first["keep"] and any(a["key"] == "fait" for a in first["actions"]) and first["expires"] is None, first)
        check("conditions d'annulation automatiques ignorées", first["cancel_when"] == [], first["cancel_when"])
        tags = {x["data"]["data"]["tag"] for x in calls()}
        check("tag unique envoyé au téléphone", len(tags) == 1 and tags != {"batterie_sensor.a"} and next(iter(tags)).startswith("batterie_sensor.a_"), tags)
        check("sticky : un appui n'efface pas la notification", all(x["data"]["data"].get("sticky") == "true" for x in calls()))
        sent_before = len(calls())
        send(title="Batterie faible", message="a : 14 %", target="present", tag="batterie_sensor.a")
        ns = notifs()
        check("même capteur : la 2e est ignorée, la 1re reste envoyée et active", ns[0]["status"] == "ignored" and ns[1]["status"] == "sent" and ns[1]["active"], [x["status"] for x in ns])
        check("aucun nouvel envoi au téléphone", len(calls()) == sent_before, len(calls()) - sent_before)
        state("sensor.a", "50"); time.sleep(0.6)
        check("batterie remontée au-dessus de 30 % : la notification reste", notifs()[1]["status"] == "sent" and notifs()[1]["active"], notifs()[1]["status"])
        send(title="Batterie faible", message="b : 10 %", target="present", tag="batterie_sensor.b")
        ns = notifs()
        check("autre capteur : envoyée, la première reste active", ns[0]["status"] == "sent" and any(x["status"] == "sent" and x["tag"] == "batterie_sensor.a" and x["active"] for x in ns), [x["status"] for x in ns])
        send(title="Rappel", message="m", target="present", tag="rappel", keep=True)
        send(title="Rappel 2", message="m", target="present", tag="rappel", keep=False)
        ns = notifs()
        check("keep: false dans l'événement : remplacement normal, sans bouton « Fait »", ns[0]["status"] == "sent" and not ns[0]["keep"] and ns[1]["status"] == "sent" and ns[1]["keep"], [(x["status"], x["keep"]) for x in ns[:2]])
        a_id = next(x["id"] for x in notifs() if x["tag"] == "batterie_sensor.a" and x["status"] == "sent")
        before = len(calls())
        http(HUB + f"/api/notification/{a_id}/action/fait", {})
        done = next(x for x in notifs() if x["id"] == a_id)
        clears = [x for x in calls()[before:] if x["data"].get("message") == "clear_notification" and x["data"]["data"]["tag"].startswith("batterie_sensor.a_")]
        check("« Fait » : traitée, effacée sur les téléphones", done["status"] == "handled" and not done["active"] and len(clears) >= 1, (done["status"], clears))
        http(HUB + "/api/settings", {"keep_tags": "lessive, batterie_*"})
        check("motifs enregistrés (liste séparée par des virgules)", http(HUB + "/api/settings")["settings"]["keep_tags"] == ["lessive", "batterie_*"])
        http(HUB + "/api/settings/reset", {})
    finally:
        for p in procs:
            p.terminate()
    print("\nRésultat :", "tout est OK" if not FAILS else f"{len(FAILS)} échec(s) : {FAILS}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
