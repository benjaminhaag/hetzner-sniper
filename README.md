# hcloud_sniper

Sichert sich eine **Hetzner Cloud Cost-Optimized Instanz** (CX oder CAX), sobald die API eine hergibt.
Danach versucht es, sie Schritt für Schritt auf einen größeren Typ hochzustufen, bis zum „Jackpot“, z. B. `cx53`.
Es braucht nur Python 3.8+ und keine weiteren Pakete.

## Schnellstart

```bash
cp .env.example .env
chmod 600 .env
$EDITOR .env                      # mindestens HCLOUD_TOKEN eintragen

python3 hcloud_sniper.py --list   # Typen, Preise, Verfügbarkeits-Indikator (live aus der API)
python3 hcloud_sniper.py --once   # genau ein Versuchszyklus
python3 hcloud_sniper.py          # Dauerschleife, ein Zyklus pro Minute
```

Für längeres Laufen, z. B. in `tmux`/`screen` oder so:

```bash
nohup python3 hcloud_sniper.py >> sniper.log 2>&1 &
tail -f sniper.log
```

Den Token bekommst du in der Hetzner Console unter **Projekt → Sicherheit → API-Tokens**.
Er braucht **Lesen & Schreiben**. Der Server landet in dem Projekt, zu dem der Token gehört.

> ⚠️ Sobald ein Server gesichert ist, kostet er Geld, auch ausgeschaltet.

## Ablauf: erst sichern, dann upgraden

`SERVER_TYPES` ist eine Leiter. Das Tool sortiert die Typen nach Größe, die Reihenfolge in der `.env` ist also egal.
Mit `SERVER_TYPES=cx23,cx33,cx43,cx53`:

1. **Sichern:** Jede Minute probiert das Tool `cx53 → cx43 → cx33 → cx23`, jeweils an allen Standorten.
   Ist der Standort egal, lass `LOCATIONS` leer. Der erste Treffer wird angelegt, standardmäßig **ausgeschaltet**
   (`START_AFTER_CREATE=false`). Hast du Glück, ist es direkt ein großer Typ.
2. **Upgraden:** Danach versucht das Tool jede Minute per `change_type`, den Server auf einen größeren Typ zu bringen.
   Der größte Typ kommt zuerst dran. Server-ID, IPs und Standort bleiben dabei gleich.
3. **Fertig**, sobald der größte Typ erreicht ist (Exit-Code `0`). Den Server schaltest du dann selbst ein.

Hinweise:
- `change_type` geht nur, solange der Server **ausgeschaltet** ist. Schaltest du ihn zwischendurch ein,
  meldet das Tool das und versucht es einfach weiter, bis er wieder aus ist. Es schaltet ihn nie selbst ab.
- Mit `UPGRADE_DISK=true` wächst beim Upgrade auch die Disk. Danach kann man nicht mehr herunterstufen.
  Mit `false` bleibt die Disk klein, aber ein Downgrade bleibt möglich.
- Ein Upgrade bleibt am Standort des gesicherten Servers.
- CX (x86) und CAX (ARM) lassen sich nicht in einer Leiter mischen, weil `change_type` die Architektur nicht wechseln kann.
- **Fortsetzen:** Existiert schon ein Server mit `SERVER_NAME`, übernimmt ihn das Tool und upgradet weiter.
  Du kannst also jederzeit abbrechen und neu starten, ohne dass ein Duplikat entsteht.
- Mit `UPGRADE=false` sichert das Tool nur den größten gerade verfügbaren Typ und hört dann auf.

Die API-Antwort mit IP, ID und ggf. Root-Passwort landet in `created-<name>.json` (Rechte `600`).
Nach jedem Upgrade wird die Datei aktualisiert.

### SSH-Keys

Die Markierung „Standard“ aus der Hetzner Console **ignoriert die API**. Deshalb gilt:
- Ist `SSH_KEYS` leer, nimmt das Tool **alle** SSH-Keys des Projekts und gibt ihre Namen beim Start aus.
- Mit `SSH_KEYS=Name` (oder einer ID) wird nur dieser Key eingetragen.

### Umgang mit Hetzner-Limits und Fehlern

| Situation | Verhalten |
|---|---|
| `resource_unavailable`, `placement_error` (keine Kapazität) | nächste Kombination, dann nächste Minute |
| HTTP 429 / `rate_limit_exceeded` | wartet laut `Retry-After`, ersatzweise bis `RateLimit-Reset` |
| `RateLimit-Remaining` fast 0 | pausiert vorsorglich vor dem nächsten Request |
| 5xx, `unavailable`, `maintenance`, `timeout`, Netzwerkfehler | exponentielles Backoff 60 s → … → max. 15 min, ein `Retry-After` hat Vorrang |
| `server_not_stopped` beim Upgrade | Hinweis im Log, nächste Minute erneut |
| `resource_limit_exceeded` (z. B. Account-Limit für shared vCPUs) | dieser Typ wird übersprungen, kleinere Typen werden weiter probiert. Abbruch erst, wenn kein Typ mehr passt |
| `unauthorized`, `forbidden`, `invalid_input` usw. | **Abbruch** mit Exit-Code 2 |

Das Limit der API liegt bei 3600 Requests pro Stunde und Projekt. Beim Sichern mit 4 Typen × 3 Standorten
gehen höchstens 12 Requests pro Minute raus, also etwa 720 pro Stunde.
Beim Upgraden sind es höchstens 3 pro Minute. Das Intervall lässt sich nicht unter 60 s setzen.

`Strg+C` bzw. `SIGTERM` beendet das Tool sauber. Ein zweites `Strg+C` beendet es sofort.
Exit-Codes: `0` Ziel erreicht, `1` vorzeitig beendet, `2` fataler API-Fehler.

## Konfiguration (`.env`)

| Variable | Default | Beschreibung |
|---|---|---|
| `HCLOUD_TOKEN` | – | **Pflicht.** API-Token mit Lese- und Schreibrechten |
| `SERVER_TYPES` | – | **Pflicht.** Typen der Leiter, kommagetrennt, z. B. `cx23,cx33,cx43,cx53` |
| `LOCATIONS` | *(alle)* | Standorte einschränken oder ihre Reihenfolge festlegen, z. B. `nbg1,fsn1` |
| `SERVER_NAME` | `sniped-server` | Servername, dient auch zum Fortsetzen |
| `IMAGE` | `ubuntu-24.04` | Image-Name oder -ID. Bei CAX wählt Hetzner automatisch die ARM-Variante |
| `SSH_KEYS` | *(alle Keys des Projekts)* | Namen oder IDs, kommagetrennt |
| `FIREWALLS` | – | Firewall-IDs, kommagetrennt |
| `NETWORKS` | – | Private-Network-IDs, kommagetrennt |
| `LABELS` | – | `key=value,key2=value2` |
| `USER_DATA_FILE` | – | Pfad zu einer cloud-init-Datei |
| `ENABLE_IPV4` | `true` | öffentliche IPv4 (kostet extra) |
| `ENABLE_IPV6` | `true` | öffentliche IPv6 |
| `START_AFTER_CREATE` | `false` | Server direkt starten. Muss `false` bleiben, damit Upgrades klappen |
| `UPGRADE` | `true` | nach dem Sichern weiter hochstufen |
| `UPGRADE_DISK` | `true` | Disk beim Upgrade mitvergrößern |
| `INTERVAL_SECONDS` | `60` | Abstand der Zyklen (min. 60) |
| `RESULT_DIR` | `.` | Ordner für `created-<name>.json` |

## Mögliche Server-Typen (nur Cost-Optimized)

Stand 2026-12-10 laut API, Preise brutto pro Monat, in allen Standorten gleich.

**CX – Shared vCPU, Intel/AMD (x86)**

| Typ | vCPU | RAM | SSD | €/Monat | Standorte |
|---|---|---|---|---|---|
| `cx23` | 2 | 4 GB | 40 GB | 6,53 | `fsn1`, `nbg1`, `hel1` |
| `cx33` | 4 | 8 GB | 80 GB | 10,10 | `fsn1`, `nbg1`, `hel1` |
| `cx43` | 8 | 16 GB | 160 GB | 19,03 | `fsn1`, `nbg1`, `hel1` |
| `cx53` | 16 | 32 GB | 320 GB | 35,09 | `fsn1`, `nbg1`, `hel1` |

**CAX – Shared vCPU, Ampere (ARM64)**

| Typ | vCPU | RAM | SSD | €/Monat | Standorte |
|---|---|---|---|---|---|
| `cax11` | 2 | 4 GB | 40 GB | 7,13 | `fsn1`, `nbg1`, `hel1` |
| `cax21` | 4 | 8 GB | 80 GB | 12,48 | `fsn1`, `nbg1`, `hel1` |
| `cax31` | 8 | 16 GB | 160 GB | 24,98 | `fsn1`, `nbg1`, `hel1` |
| `cax41` | 16 | 32 GB | 320 GB | 48,78 | `fsn1`, `nbg1`, `hel1` |

Standorte: `fsn1` = Falkenstein, `nbg1` = Nürnberg, `hel1` = Helsinki.
Die IPv4 kostet extra, und die Preise können sich ändern. Den aktuellen Stand zeigt immer `python3 hcloud_sniper.py --list`.
Die alten Typen `cx22` bis `cx52` sind nicht mehr bestellbar.
