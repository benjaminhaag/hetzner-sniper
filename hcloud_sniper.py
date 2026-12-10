#!/usr/bin/env python3
"""
hcloud_sniper – versucht periodisch, eine Hetzner Cloud Instanz (Cost-Optimized:
CX / CAX) anzulegen, bis sie verfügbar ist.

Nur Python-Standardbibliothek, keine Abhängigkeiten.

  python3 hcloud_sniper.py            # Loop starten (liest .env): sichern, dann upgraden
  python3 hcloud_sniper.py --list     # Cost-Optimized Typen + aktuelle Verfügbarkeit
  python3 hcloud_sniper.py --once     # genau ein Versuch
"""

import argparse
import email.utils
import json
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = "https://api.hetzner.cloud/v1"
USER_AGENT = "hcloud-sniper/1.0"

# Fehlercodes laut https://docs.hetzner.cloud/reference/cloud#errors
# -> "noch nicht verfügbar, später nochmal probieren"
RETRY_CODES = {
    "resource_unavailable",  # Server-Typ am Standort aktuell nicht verfügbar
    "placement_error",       # keine Kapazität für die Platzierung
    "conflict",
    "locked",
    "unavailable",
    "server_error",
    "timeout",
    "service_error",
    "maintenance",
}
# -> sinnloses Weiterprobieren, Konfiguration/Account prüfen
FATAL_CODES = {
    "unauthorized",
    "forbidden",
    "token_readonly",
    "invalid_input",
    "json_error",
    "not_found",
    "uniqueness_error",          # Servername existiert bereits
    "resource_limit_exceeded",   # Account-Limit (z.B. max. Server) erreicht
    "protected",
    "invalid_server_type",
    "deprecated_api_endpoint",
}

MAX_BACKOFF = 15 * 60  # Obergrenze für exponentielles Backoff (Sekunden)

_stop = False


def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _handle_sigint(signum, frame):
    global _stop
    if _stop:
        sys.exit(130)
    _stop = True
    log("Abbruch angefordert – beende nach aktuellem Schritt (nochmal Strg+C = sofort).")


def sleep_interruptible(seconds):
    end = time.monotonic() + max(0.0, seconds)
    while not _stop and time.monotonic() < end:
        time.sleep(min(1.0, end - time.monotonic()))


# --------------------------------------------------------------------------- .env

def load_env(path):
    if not os.path.exists(path):
        return False
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:]
            key, val = line.split("=", 1)
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
                val = val[1:-1]
            elif " #" in val:
                val = val.split(" #", 1)[0].rstrip()
            os.environ.setdefault(key, val)
    return True


def env_list(name, default=""):
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


def env_bool(name, default):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "ja")


def env_int(name, default):
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


# --------------------------------------------------------------------------- API

class RateLimiter:
    """Wertet die RateLimit-* Header von Hetzner aus.

    RateLimit-Limit:     Bucket-Größe (Standard 3600/h pro Projekt)
    RateLimit-Remaining: verbleibende Requests
    RateLimit-Reset:     UNIX-Zeitstempel, zu dem der Bucket wieder voll ist
    Der Bucket füllt sich mit 1 Request/Sekunde wieder auf.
    """

    def __init__(self):
        self.remaining = None
        self.reset = None

    def update(self, headers):
        try:
            if headers.get("RateLimit-Remaining") is not None:
                self.remaining = int(headers["RateLimit-Remaining"])
            if headers.get("RateLimit-Reset") is not None:
                self.reset = int(headers["RateLimit-Reset"])
        except ValueError:
            pass

    def wait_if_needed(self):
        if self.remaining is not None and self.remaining <= 1:
            # Bucket refillt mit 1/s – ein paar Sekunden reichen für einen Request,
            # aber wir halten uns konservativ an den Reset-Zeitpunkt, wenn er nah ist.
            wait = 5
            if self.reset:
                wait = max(wait, min(self.reset - time.time(), 60))
            log(f"Rate-Limit fast erschöpft (Remaining={self.remaining}), warte {wait:.0f}s.")
            sleep_interruptible(wait)


class ApiError(Exception):
    def __init__(self, status, code, message, headers=None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}


class HCloud:
    def __init__(self, token):
        self.token = token
        self.rl = RateLimiter()

    def request(self, method, path, body=None):
        self.rl.wait_if_needed()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            API + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                self.rl.update(resp.headers)
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            self.rl.update(e.headers)
            code, message = "http_error", e.reason
            try:
                err = json.loads(e.read()).get("error", {})
                code = err.get("code", code)
                message = err.get("message", message)
                if err.get("details"):
                    message += f" {json.dumps(err['details'])}"
            except Exception:
                pass
            if e.code == 429:
                code = "rate_limit_exceeded"
            raise ApiError(e.code, code, message, dict(e.headers)) from None

    def get_all(self, path, key):
        out, page = [], 1
        sep = "&" if "?" in path else "?"
        while page:
            res = self.request("GET", f"{path}{sep}per_page=50&page={page}")
            out.extend(res.get(key, []))
            page = (res.get("meta") or {}).get("pagination", {}).get("next_page")
        return out


def retry_after_seconds(err: ApiError):
    """Wartezeit aus Retry-After bzw. RateLimit-Reset ableiten."""
    h = {k.lower(): v for k, v in err.headers.items()}
    ra = h.get("retry-after")
    if ra:
        try:
            return max(0.0, float(ra))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(ra)
                return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
            except Exception:
                pass
    reset = h.get("ratelimit-reset")
    if reset:
        try:
            return max(0.0, int(reset) - time.time())
        except ValueError:
            pass
    return None


# --------------------------------------------------------------------------- --list

def is_cost_optimized(st):
    cat = (st.get("category") or "").lower()
    if cat:
        return "cost" in cat
    name = st["name"].lower()
    return name.startswith("cx") or name.startswith("cax")


def cmd_list(api):
    types = [t for t in api.get_all("/server_types", "server_types") if is_cost_optimized(t)]

    types.sort(key=lambda t: (t["architecture"], t["cores"], t["name"]))
    print(f"{'TYP':<8} {'ARCH':<5} {'vCPU':>4} {'RAM':>6} {'DISK':>6}  {'€/Monat brutto (je Standort)':<44} VERFÜGBAR LT. API")
    print("-" * 110)
    for t in types:
        prices = ", ".join(
            f"{p['location']} {float(p['price_monthly']['gross']):.2f}"
            for p in sorted(t.get("prices", []), key=lambda p: p["location"])
        )
        av = ",".join(l["name"] for l in t.get("locations", []) if l.get("available")) or "-"
        dep = " (DEPRECATED)" if t.get("deprecation") else ""
        print(
            f"{t['name']:<8} {t['architecture']:<5} {t['cores']:>4} {t['memory']:>4.0f}GB "
            f"{t['disk']:>4}GB  {prices:<44} {av}{dep}"
        )
    print()
    print("Hinweis: 'VERFÜGBAR' (server_types.locations[].available) ist nur ein Indikator –")
    print("ein tatsächlicher Create-Versuch kann trotzdem klappen oder scheitern.")


# --------------------------------------------------------------------------- config

def parse_labels(s):
    labels = {}
    for part in s.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            labels[k.strip()] = v.strip()
    return labels


def load_config():
    token = os.environ.get("HCLOUD_TOKEN", "").strip()
    if not token:
        sys.exit("HCLOUD_TOKEN fehlt (in .env eintragen).")

    types = env_list("SERVER_TYPES") or env_list("SERVER_TYPE")
    if not types:
        sys.exit("SERVER_TYPES fehlt (z.B. SERVER_TYPES=cx23,cx33,cx43,cx53).")
    for t in types:
        if not t.lower().startswith(("cx", "cax")):
            log(f"WARNUNG: '{t}' ist kein CX/CAX-Typ (nicht Cost-Optimized).")

    user_data = None
    udf = os.environ.get("USER_DATA_FILE", "").strip()
    if udf:
        with open(udf, encoding="utf-8") as fh:
            user_data = fh.read()

    return {
        "token": token,
        "name": os.environ.get("SERVER_NAME", "sniped-server").strip(),
        "types": [t.lower() for t in types],
        "locations": [l.lower() for l in env_list("LOCATIONS") or env_list("LOCATION")],
        "image": os.environ.get("IMAGE", "ubuntu-24.04").strip(),
        "ssh_keys": env_list("SSH_KEYS"),
        "firewalls": env_list("FIREWALLS"),
        "networks": env_list("NETWORKS"),
        "labels": parse_labels(os.environ.get("LABELS", "")),
        "user_data": user_data,
        "enable_ipv4": env_bool("ENABLE_IPV4", True),
        "enable_ipv6": env_bool("ENABLE_IPV6", True),
        "start_after_create": env_bool("START_AFTER_CREATE", False),
        "upgrade": env_bool("UPGRADE", True),
        "upgrade_disk": env_bool("UPGRADE_DISK", True),
        "interval": max(60, env_int("INTERVAL_SECONDS", 60)),
        "result_dir": os.environ.get("RESULT_DIR", ".").strip() or ".",
    }


# --------------------------------------------------------------------------- helpers

def build_payload(server_type, location, cfg):
    body = {
        "name": cfg["name"],
        "server_type": server_type,
        "image": cfg["image"],
        "location": location,
        "start_after_create": cfg["start_after_create"],
        "public_net": {
            "enable_ipv4": cfg["enable_ipv4"],
            "enable_ipv6": cfg["enable_ipv6"],
        },
    }
    if cfg["ssh_keys"]:
        body["ssh_keys"] = [int(k) if k.isdigit() else k for k in cfg["ssh_keys"]]
    if cfg["firewalls"]:
        body["firewalls"] = [{"firewall": int(f)} for f in cfg["firewalls"]]
    if cfg["networks"]:
        body["networks"] = [int(n) for n in cfg["networks"]]
    if cfg["labels"]:
        body["labels"] = cfg["labels"]
    if cfg["user_data"]:
        body["user_data"] = cfg["user_data"]
    return body


def save_result(data, cfg):
    os.makedirs(cfg["result_dir"], exist_ok=True)
    path = os.path.join(cfg["result_dir"], f"created-{cfg['name']}.json")
    old = {}
    if os.path.exists(path):
        try:
            with open(path) as fh:
                old = json.load(fh)
        except Exception:
            pass
    if old.get("root_password") and not data.get("root_password"):
        data["root_password"] = old["root_password"]   # Passwort nicht überschreiben
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    return path


def wait_action(api, action, timeout=900):
    """Wartet, bis eine Server-Action fertig ist. Gibt (ok, error_dict) zurück."""
    if not action:
        return True, None
    deadline = time.monotonic() + timeout
    while action.get("status") == "running":
        if time.monotonic() > deadline:
            return False, {"code": "timeout", "message": "Action läuft zu lange"}
        sleep_interruptible(3)
        try:
            action = api.request("GET", f"/servers/actions/{action['id']}")["action"]
        except ApiError as e:
            if e.code == "rate_limit_exceeded":
                sleep_interruptible(retry_after_seconds(e) or 30)
                continue
            raise
    if action.get("status") == "success":
        return True, None
    return False, action.get("error") or {"code": "unknown", "message": str(action)}


class Outcome:
    """Klassifizierung eines API-Fehlers: weiter probieren, warten oder abbrechen."""
    def __init__(self):
        self.backoff = 0.0

    def classify(self, e):
        if isinstance(e, ApiError):
            if e.code == "rate_limit_exceeded":
                return "wait", retry_after_seconds(e) or 60
            if e.code in FATAL_CODES or (400 <= e.status < 500 and e.code not in RETRY_CODES
                                         and e.code != "server_not_stopped"):
                return "fatal", 0
            if e.status >= 500 or e.code in ("server_error", "timeout", "unavailable",
                                             "service_error", "maintenance"):
                self.backoff = min(MAX_BACKOFF, max(60.0, self.backoff * 2))
                return "wait", retry_after_seconds(e) or self.backoff
            return "next", 0
        # Netzwerkfehler
        self.backoff = min(MAX_BACKOFF, max(60.0, self.backoff * 2))
        return "wait", self.backoff


def describe(srv):
    pn = srv.get("public_net") or {}
    ipv4 = (pn.get("ipv4") or {}).get("ip")
    ipv6 = (pn.get("ipv6") or {}).get("ip")
    loc = server_location(srv)
    return (f"ID {srv.get('id')}, Typ {srv['server_type']['name']}, Standort {loc}, "
            f"Status {srv.get('status')}, IPv4 {ipv4}, IPv6 {ipv6}")


# --------------------------------------------------------------------------- preflight

def preflight(api, cfg):
    all_types = {t["name"]: t for t in api.get_all("/server_types", "server_types")}
    ladder = []
    for t in cfg["types"]:
        st = all_types.get(t)
        if not st:
            sys.exit(f"Unbekannter Server-Typ '{t}'. 'python3 hcloud_sniper.py --list' zeigt gültige Typen.")
        if st.get("deprecation"):
            log(f"WARNUNG: '{t}' ist deprecated: {st['deprecation']}")
        ladder.append(st)
    archs = {st["architecture"] for st in ladder}
    if cfg["upgrade"] and len(archs) > 1:
        sys.exit("Upgrade per change_type geht nur innerhalb einer Architektur – "
                 "SERVER_TYPES nicht aus CX (x86) und CAX (arm) mischen.")
    # aufsteigend nach Größe: Index 0 = kleinster, letzter = Jackpot
    ladder.sort(key=lambda s: (s["cores"], s["memory"], s["disk"]))
    cfg["ladder"] = [s["name"] for s in ladder]
    cfg["type_locs"] = {s["name"]: supported_locations(s) for s in ladder}

    if not cfg["ssh_keys"]:
        keys = api.get_all("/ssh_keys", "ssh_keys")
        if keys:
            cfg["ssh_keys"] = [str(k["id"]) for k in keys]
            log(f"SSH_KEYS leer – verwende alle SSH-Keys des Projekts: "
                f"{', '.join(k['name'] for k in keys)}")
        else:
            log("WARNUNG: Keine SSH-Keys im Projekt – Root-Passwort kommt in die Ergebnisdatei.")

    res = api.request("GET", f"/servers?name={urllib.request.quote(cfg['name'])}")
    servers = res.get("servers", [])
    return servers[0] if servers else None


def supported_locations(st):
    """Standorte, an denen der Typ (nicht deprecated) angeboten wird."""
    if st.get("locations"):
        return [l["name"] for l in st["locations"] if not l.get("deprecation")]
    return [p["location"] for p in st.get("prices", [])]


def server_location(srv):
    loc = srv.get("location")
    if isinstance(loc, dict):
        return loc.get("name")
    if isinstance(loc, str):
        return loc
    return ((srv.get("datacenter") or {}).get("location") or {}).get("name")


def combos_for(cfg, server_type):
    offered = cfg["type_locs"].get(server_type, [])
    if cfg["locations"]:
        return [l for l in cfg["locations"] if not offered or l in offered]
    return offered


# --------------------------------------------------------------------------- main loop

def try_create(api, cfg, out, attempt):
    """Probiert vom größten zum kleinsten Typ an allen Standorten.
    Rückgabe: (server|None, wait_seconds, fatal)"""
    too_big = cfg.setdefault("too_big", set())
    for stype in reversed(cfg["ladder"]):
        if stype in too_big:
            continue
        for loc in combos_for(cfg, stype):
            if _stop:
                return None, 0, False
            try:
                res = api.request("POST", "/servers", build_payload(stype, loc, cfg))
            except Exception as e:
                if getattr(e, "code", None) == "resource_limit_exceeded":
                    too_big.add(stype)
                    log(f"#{attempt} create {stype}: Account-Limit überschritten ({e.message}) "
                        f"– Typ wird ab jetzt übersprungen.")
                    if too_big >= set(cfg["ladder"]):
                        log("Kein Typ der Leiter passt ins Account-Limit – Abbruch.")
                        return None, 0, True
                    break
                kind, w = out.classify(e)
                if kind == "fatal":
                    log(f"#{attempt} create {stype}@{loc}: FATAL {e}")
                    return None, 0, True
                if kind == "wait":
                    log(f"#{attempt} create {stype}@{loc}: {e} – warte {w:.0f}s.")
                    return None, w, False
                log(f"#{attempt} create {stype}@{loc}: nicht verfügbar ({getattr(e, 'code', e)}).")
                continue
            out.backoff = 0.0
            srv = res["server"]
            path = save_result(res, cfg)
            log("=" * 70)
            log(f"GESICHERT: '{cfg['name']}' als {stype} in {loc} – {describe(srv)}")
            log(f"Antwort gespeichert in {path} (chmod 600)")
            log("=" * 70)
            ok, err = wait_action(api, res.get("action"))
            if not ok:
                log(f"WARNUNG: create-Action meldet Fehler: {err}")
            return srv, 0, False
    return None, 0, False


def try_upgrade(api, cfg, srv, out, attempt):
    """Versucht change_type auf alle größeren Typen (größter zuerst).
    Rückgabe: (server, wait_seconds, fatal)"""
    cur = srv["server_type"]["name"]
    idx = cfg["ladder"].index(cur)
    loc = server_location(srv)
    for stype in reversed(cfg["ladder"][idx + 1:]):
        if _stop:
            break
        if loc and cfg["type_locs"].get(stype) and loc not in cfg["type_locs"][stype]:
            continue
        if stype in cfg.setdefault("too_big", set()):
            continue
        try:
            res = api.request("POST", f"/servers/{srv['id']}/actions/change_type",
                              {"server_type": stype, "upgrade_disk": cfg["upgrade_disk"]})
            ok, err = wait_action(api, res.get("action"))
            if not ok:
                raise ApiError(0, err.get("code", "unknown"), err.get("message", ""))
        except Exception as e:
            code = getattr(e, "code", None)
            if code == "resource_limit_exceeded":
                cfg["too_big"].add(stype)
                log(f"#{attempt} upgrade {cur}->{stype}: Account-Limit überschritten – Typ wird übersprungen.")
                continue
            if code == "server_not_stopped":
                log(f"#{attempt} upgrade: Server läuft – change_type nur im ausgeschalteten "
                    f"Zustand möglich. Ausschalten, dann geht's weiter.")
                return srv, 0, False
            kind, w = out.classify(e)
            if kind == "fatal":
                log(f"#{attempt} upgrade {cur}->{stype}@{loc}: FATAL {e}")
                return srv, 0, True
            if kind == "wait":
                log(f"#{attempt} upgrade {cur}->{stype}@{loc}: {e} – warte {w:.0f}s.")
                return srv, w, False
            log(f"#{attempt} upgrade {cur}->{stype}@{loc}: nicht verfügbar ({code or e}).")
            continue
        out.backoff = 0.0
        srv = api.request("GET", f"/servers/{srv['id']}")["server"]
        path = save_result({"server": srv}, cfg)
        log("=" * 70)
        log(f"UPGRADE: {cur} -> {stype} – {describe(srv)}")
        log(f"Ergebnisdatei aktualisiert: {path}")
        log("=" * 70)
        return srv, 0, False
    return srv, 0, False


def run(api, cfg, once=False):
    try:
        srv = preflight(api, cfg)
    except ApiError as e:
        sys.exit(f"Preflight fehlgeschlagen: {e}")

    ladder = cfg["ladder"]
    top = ladder[-1]
    log(f"Leiter (klein -> groß): {' < '.join(ladder)}   Jackpot: {top}")
    log(f"Standorte: {', '.join(cfg['locations']) or 'alle, die der Typ anbietet'}   "
        f"Upgrade: {'an' if cfg['upgrade'] else 'aus'}   Intervall {cfg['interval']}s")

    if srv:
        cur = srv["server_type"]["name"]
        log(f"Server '{cfg['name']}' existiert bereits: {describe(srv)}")
        if cur not in ladder:
            log(f"Sein Typ '{cur}' steht nicht in SERVER_TYPES – nichts zu tun.")
            return 1
        if not cfg["upgrade"]:
            log("UPGRADE=false – fertig.")
            return 0

    out = Outcome()
    attempt = 0
    while not _stop:
        if srv and (srv["server_type"]["name"] == top or not cfg["upgrade"]):
            break
        attempt += 1
        cycle_start = time.monotonic()
        if srv is None:
            srv, wait, fatal = try_create(api, cfg, out, attempt)
        else:
            srv, wait, fatal = try_upgrade(api, cfg, srv, out, attempt)
        if fatal:
            return 2
        if srv and (srv["server_type"]["name"] == top or not cfg["upgrade"]):
            break
        if once:
            break
        elapsed = time.monotonic() - cycle_start
        sleep_interruptible(max(cfg["interval"] - elapsed, wait) + random.uniform(0, 5))

    if srv is None:
        log("Beendet, ohne einen Server zu bekommen.")
        return 1
    if srv["server_type"]["name"] == top:
        log(f"JACKPOT: '{cfg['name']}' ist ein {top}. Fertig – Server ist "
            f"{'an' if srv.get('status') == 'running' else 'aus, bei Bedarf einschalten'}.")
        return 0
    if not cfg["upgrade"]:
        log("Server gesichert, UPGRADE=false – fertig.")
        return 0
    log(f"Beendet. Server '{cfg['name']}' bleibt als {srv['server_type']['name']} bestehen "
        f"(kostet weiter!). Neustart des Tools setzt das Upgraden fort.")
    return 1


def main():
    ap = argparse.ArgumentParser(description="Hetzner Cloud Cost-Optimized Instanz-Sniper")
    ap.add_argument("--env", default=".env", help="Pfad zur .env (Default: .env)")
    ap.add_argument("--list", action="store_true", help="Cost-Optimized Typen, Preise und Verfügbarkeit anzeigen")
    ap.add_argument("--once", action="store_true", help="Nur einen Versuchszyklus ausführen")
    args = ap.parse_args()

    if not load_env(args.env):
        log(f"Hinweis: {args.env} nicht gefunden, nutze nur Umgebungsvariablen.")

    signal.signal(signal.SIGINT, _handle_sigint)
    signal.signal(signal.SIGTERM, _handle_sigint)

    if args.list:
        token = os.environ.get("HCLOUD_TOKEN", "").strip()
        if not token:
            sys.exit("HCLOUD_TOKEN fehlt (in .env eintragen).")
        try:
            cmd_list(HCloud(token))
        except ApiError as e:
            sys.exit(str(e))
        return 0

    cfg = load_config()
    return run(HCloud(cfg["token"]), cfg, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
