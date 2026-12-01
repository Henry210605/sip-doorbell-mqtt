# sip-doorbell-mqtt

Verbindet eine **Türsprechstelle an einer SIP-Telefonanlage** (z. B. FRITZ!Box) über **MQTT** mit **Home Assistant**.

- 🔔 **Klingeln erkennen, ohne abzunehmen:** Der Dienst meldet sich als IP-Telefon an. Ruft die Tür an, klingelt er nur mit und nimmt **nie** selbst ab, damit alle anderen Telefone weiterklingeln. Das Klingeln landet als MQTT-Ereignis in Home Assistant.
- 🚪 **Tür öffnen per Knopf:** Ein Druck auf den Home-Assistant-Knopf ruft die Tür an, wartet, bis sie abnimmt, sendet den DTMF-Code (z. B. `#0`) und legt sofort wieder auf.
- 🔁 **Öffnen, während es klingelt:** Klingelt die Tür gerade, wird statt eines neuen Anrufs (der „besetzt“ wäre) der laufende Klingel-Anruf angenommen, der Code gesendet und aufgelegt.
- 🏠 **Home-Assistant-Autodiscovery:** Knopf, Klingel-Ereignis und Status-Sensoren erscheinen automatisch.
- 🐳 Ein schlanker Docker-Container, Konfiguration komplett über Umgebungsvariablen, nur eine Abhängigkeit (`paho-mqtt`).

> English summary: Small SIP user agent that registers with your PBX as an IP phone, reports doorbell calls to MQTT **without answering them**, and opens the door from Home Assistant by calling the intercom and sending a DTMF code.

---

## Funktionsweise

```
Türklingel ──(ruft alle Telefone)──> Telefonanlage ──SIP──> sip-doorbell ──MQTT──> Home Assistant
                                         ▲                       │
                                         └────── Anruf + DTMF ───┘  (Knopf „Open door“)
```

**Klingeln:** Die Tür ruft die Telefone an → das IP-Telefon `sip-doorbell` antwortet nur mit „klingelt“ (180 Ringing) → Ist der Anrufer die Tür (`DOOR_CALLER_IDS`), wird auf `sip-doorbell/ring` ein Ereignis veröffentlicht und `sip-doorbell/ringing` steht auf `ON`, bis jemand abnimmt oder das Klingeln endet.

**Öffnen:** `OPEN` auf `sip-doorbell/open/set` → Anruf an `DOOR_NUMBER` → warten bis die Tür abnimmt (max. `ANSWER_TIMEOUT`) → `DTMF_DELAY` Pause → Code `DOOR_OPEN_CODE` senden → `HANGUP_DELAY` Pause → Auflegen. Das Ergebnis steht in `sip-doorbell/open/result`.

---

## Schnellstart

### 1. IP-Telefon in der Telefonanlage anlegen (Beispiel FRITZ!Box)

1. *Telefonie → Telefoniegeräte → Neues Gerät einrichten → Telefon → LAN/WLAN (IP-Telefon)*.
2. Benutzername und ein **langes, zufälliges Passwort** vergeben → das sind `SIP_USER` und `SIP_PASSWORD`.
3. Dem Gerät keine externe Rufnummer für ausgehende Gespräche geben (es muss nur intern telefonieren).
4. Prüfen, dass die Türsprechstelle beim Klingeln auch dieses neue Telefon anruft.
5. Interne Rufnummer der Türsprechstelle notieren → `DOOR_NUMBER` (z. B. `**11`).
6. Dem Docker-Host eine feste IP geben.

### 2. Konfigurieren

```bash
git clone <dieses-repo> sip-doorbell-mqtt
cd sip-doorbell-mqtt
cp .env.example .env
nano .env    # Werte eintragen
```

### 3. Starten

```bash
docker compose up -d --build
docker compose logs -f
```

Im Log sollte `SIP registration active` und `MQTT connected` erscheinen. In Home Assistant taucht unter *Einstellungen → Geräte & Dienste → MQTT* das Gerät **Doorbell** auf.

---

## Konfiguration

Alle Werte werden als Umgebungsvariablen gesetzt (am einfachsten über `.env`, siehe [`.env.example`](.env.example)).

### Telefonanlage

| Variable | Pflicht | Standard | Beschreibung |
|---|---|---|---|
| `SIP_SERVER` | ✅ | | IP oder Hostname der Telefonanlage |
| `SIP_USER` | ✅ | | Benutzername des IP-Telefons |
| `SIP_PASSWORD` | ✅ | | Passwort des IP-Telefons |
| `SIP_PORT` | | `5060` | SIP-Port der Telefonanlage |
| `SIP_DOMAIN` | | = `SIP_SERVER` | SIP-Domain/Realm, falls abweichend (z. B. `fritz.box`) |
| `SIP_LOCAL_PORT` | | `5062` | Lokaler SIP-Port des Containers |
| `SIP_LOCAL_IP` | | automatisch | IP des Docker-Hosts, die der Anlage mitgeteilt wird |
| `SIP_REGISTER_EXPIRES` | | `300` | Gültigkeit der Registrierung in Sekunden |
| `RTP_PORT` | | `40000` | Lokaler UDP-Port für Audio/DTMF |

### Tür

| Variable | Pflicht | Standard | Beschreibung |
|---|---|---|---|
| `DOOR_NUMBER` | ✅ | | Interne Rufnummer der Türsprechstelle |
| `DOOR_OPEN_CODE` | | `#0` | DTMF-Code zum Öffnen (in `.env` in Anführungszeichen: `"#0"`) |
| `DOOR_CALLER_IDS` | | = `DOOR_NUMBER` | Anrufernummer(n), die als Klingeln gelten, kommagetrennt. `*` = jeder Anruf |
| `ANSWER_TIMEOUT` | | `20` | Sekunden, die auf das Abnehmen der Tür gewartet wird |
| `DTMF_MODE` | | `auto` | `auto` (RFC 2833 wenn möglich, sonst In-Band), `rfc2833` oder `inband` |
| `DTMF_DELAY` | | `1.0` | Pause zwischen Abnehmen und Code |
| `DTMF_TONE_MS` / `DTMF_GAP_MS` | | `160` / `100` | Tonlänge und Pause pro Ziffer |
| `HANGUP_DELAY` | | `2.0` | Pause zwischen Code und Auflegen |
| `OPEN_WHILE_RINGING` | | `answer` | `answer`: laufenden Klingel-Anruf annehmen · `dial`: immer neu anrufen |
| `RING_COOLDOWN` | | `10` | Mindestabstand (s) zwischen zwei Klingel-Ereignissen |
| `RING_MAX_DURATION` | | `120` | Sicherheits-Timeout, nach dem `ringing` wieder `OFF` wird |

### MQTT / Home Assistant

| Variable | Pflicht | Standard | Beschreibung |
|---|---|---|---|
| `MQTT_HOST` | ✅ | | Adresse des MQTT-Brokers |
| `MQTT_PORT` | | `1883` | |
| `MQTT_USER` / `MQTT_PASSWORD` | | | Zugangsdaten des Brokers |
| `MQTT_TLS` | | `false` | TLS zum Broker |
| `MQTT_CLIENT_ID` | | `sip-doorbell` | |
| `MQTT_TOPIC_PREFIX` | | `sip-doorbell` | Präfix aller Topics |
| `HA_DISCOVERY` | | `true` | Home-Assistant-Autodiscovery veröffentlichen |
| `HA_DISCOVERY_PREFIX` | | `homeassistant` | |
| `DEVICE_NAME` / `DEVICE_ID` | | `Doorbell` / `sip_doorbell` | Name und ID des Geräts in Home Assistant |
| `LOG_LEVEL` | | `INFO` | `DEBUG` zeigt alle SIP-Nachrichten |

---

## MQTT-Topics

| Topic | Richtung | Inhalt |
|---|---|---|
| `sip-doorbell/open/set` | → Dienst | `OPEN` öffnet die Tür (retained Nachrichten werden ignoriert) |
| `sip-doorbell/ring` | Dienst → | `{"event_type":"ring","caller":"**11","caller_name":"…","timestamp":"…"}` |
| `sip-doorbell/ringing` | Dienst → | `ON` / `OFF` (retained) |
| `sip-doorbell/open/result` | Dienst → | `{"result":"code_sent","method":"dial","duration":3.1,"timestamp":"…"}` (retained) |
| `sip-doorbell/call` | Dienst → | Jeder eingehende Anruf mit `caller` und `is_door` (hilfreich zum Einrichten) |
| `sip-doorbell/sip/registered` | Dienst → | `ON` / `OFF` (retained) |
| `sip-doorbell/availability` | Dienst → | `online` / `offline` (retained, Last Will) |

Mögliche Werte für `result`: `in_progress`, `code_sent`, `no_answer`, `busy`, `rejected`, `hung_up_early`, `auth_failed`, `timeout`, `error`.
`code_sent` heißt: Die Tür hat abgenommen und der Code wurde gesendet. Ob der Summer wirklich ausgelöst hat, kann der Dienst nicht prüfen.

## Home Assistant

Per Autodiscovery entstehen:

| Entität | Zweck |
|---|---|
| `button.doorbell_open_door` | Tür öffnen |
| `event.doorbell_doorbell` | Klingel-Ereignis (für Automationen) |
| `binary_sensor.doorbell_ringing` | Klingelt gerade |
| `sensor.doorbell_last_open_result` | Ergebnis des letzten Öffnens |
| `binary_sensor.doorbell_sip_registered` | IP-Telefon angemeldet (Diagnose) |

Beispiel-Automationen für eine Push-Nachricht mit „Tür öffnen“-Aktion: [`examples/homeassistant-automations.yaml`](examples/homeassistant-automations.yaml).
Tipp: Den Knopf im Dashboard mit Bestätigungsdialog anlegen (`tap_action: confirmation: true`).

---

## Fehlersuche

- **Klingeln wird nicht erkannt:** Im Log (`Incoming call from '…'`) oder auf `sip-doorbell/call` nachsehen, welche Nummer als Anrufer ankommt, und diese in `DOOR_CALLER_IDS` eintragen. Bei der FRITZ!Box ist die Absender-Nummer der Klingeltaste oft eine andere als die Nummer, unter der man die Tür anruft (z. B. Tür `**2`, Klingeltaste `**21`). Kommt dort gar nichts an, ruft die Türsprechstelle das IP-Telefon nicht an (Einstellungen der Anlage prüfen).
- **Tür nimmt ab, öffnet aber nicht:** `DTMF_MODE=inband` bzw. `rfc2833` ausprobieren, `DTMF_DELAY` erhöhen (z. B. `2`), `DTMF_TONE_MS` erhöhen (z. B. `250`).
- **`SIP registration failed`:** Zugangsdaten prüfen, ggf. `SIP_DOMAIN` setzen (FRITZ!Box: `fritz.box`).
- **Port belegt:** `SIP_LOCAL_PORT` / `RTP_PORT` ändern.
- **Änderung an der `.env` wirkt nicht:** Mit `docker compose config` prüfen, was Compose liest (auskommentierte Zeilen zählen nicht), dann `docker compose up -d`. Ein `docker compose restart` liest die `.env` nicht neu ein.
- `LOG_LEVEL=DEBUG` zeigt den kompletten SIP-Verkehr.

## Sicherheit

Der Dienst kann deine Haustür öffnen. Bitte:

- eigenes IP-Telefon mit langem Passwort nur für diesen Dienst verwenden, ohne externe Rufnummer,
- den MQTT-Broker mit Benutzer/Passwort absichern und nicht ins Internet freigeben (idealerweise ACL: nur Home Assistant darf auf `…/open/set` schreiben),
- Home Assistant mit 2-Faktor-Anmeldung betreiben und nur per VPN bzw. Nabu Casa von außen erreichbar machen,
- `.env` niemals einchecken (steht in `.gitignore`).

## Entwicklung

```bash
pip install paho-mqtt pytest
python -m pytest
```

Die Tests simulieren eine Telefonanlage auf `localhost` (Registrierung mit Digest-Auth, Klingeln mit/ohne Abbruch, Öffnen per RFC 2833 und In-Band-DTMF, besetzt, keine Annahme, Öffnen während des Klingelns).

## Credits

Erstellt mit [Claude](https://claude.ai) (Anthropic) über [Claude Code](https://claude.com/claude-code).

## Lizenz

[MIT](LICENSE)
