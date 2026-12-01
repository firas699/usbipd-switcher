# USBIPD Switcher

Schaltet physisch verbundene USB-/COM-Geräte per Klick zwischen **Windows** und **Linux (WSL2)** um. Die App ist ein schlanker Wrapper um [`usbipd-win`](https://github.com/dorssel/usbipd-win) – mit GUI (tkinter) und CLI, ganz ohne Fremdpakete.

Typischer Einsatz: Mikrocontroller-Boards (Raspberry Pi Pico, ESP32, Arduino) mal unter Windows (Terminal, Flash-Tool), mal in WSL (`arduino-cli`, `minicom`, …) verwenden, ohne jedes Mal Kommandozeilen-Befehle einzutippen.

## Funktionen

- Anzeige aller verbundenen USB-Geräte mit aktuellem Standort (Windows / Linux), BusID, VID:PID und Status
- Umschalten per Klick, auch für mehrere Geräte gleichzeitig
- **Echter Windows-COM-Port** direkt von Windows (PnP) – bleibt korrekt, wenn Windows nach dem Zurückholen eine neue COM-Nummer vergibt
- Nach dem Umschalten wird der neue Port geloggt (`COMx` bzw. `/dev/ttyACMx`)
- Einmalige Freigabe (`bind`) mit gezielter UAC-Abfrage – die App muss **nicht** dauerhaft als Administrator laufen
- Auto-Aktualisierung (3 s), Filter, Favoriten (★) für zuletzt umgeschaltete Geräte
- Doppelklick auf eine Zeile kopiert den Port in die Zwischenablage
- WSL wird auf Wunsch im Hintergrund wachgehalten, damit `attach` zuverlässig funktioniert
- Einstellungen werden gespeichert

## Voraussetzungen

- Windows 10/11 mit WSL2
- [`usbipd-win`](https://github.com/dorssel/usbipd-win) ≥ 4.0:
  ```powershell
  winget install usbipd
  ```
- Python ≥ 3.9 (nur Standardbibliothek, inkl. tkinter)

> **Wichtig:** Normales Windows-Python verwenden (python.org / Microsoft Store), **nicht** das MSYS2-Python aus Git-Bash.

## Start

**GUI:** Doppelklick auf `usbipd_switcher.pyw`. Die Endung `.pyw` startet das Programm mit `pythonw.exe`, es erscheint nur das Fenster und kein Konsolenfenster. Optional kann eine Verknüpfung auf den Desktop gelegt werden.

**CLI** (im Terminal, `python` statt `pythonw`, damit die Ausgabe sichtbar ist):

```powershell
python usbipd_switcher.pyw                      # GUI (mit Konsole)
python usbipd_switcher.pyw --list               # verbundene Geräte anzeigen
python usbipd_switcher.pyw --to-linux 2e8a:f00f # Gerät nach WSL schalten
python usbipd_switcher.pyw --to-windows 1-11    # Gerät zurück nach Windows
```

> Beim Doppelklick gibt es keine Konsole. Startfehler und unbehandelte Fehler werden deshalb in
> `%LOCALAPPDATA%\USBIPD Switcher\usbipd_switcher.log` protokolliert – erscheint das Fenster nicht,
> steht der Grund dort. Alternativ die GUI einmal mit `python usbipd_switcher.pyw` im Terminal starten.

`usbipd_switcher.pyw` ist eine einzelne Datei ohne weitere Programmdateien. Sie kann daher auch als
**Kopie allein auf dem Desktop** liegen und funktioniert dort genauso.

Geräte werden per **BusID** (z. B. `1-11`) oder **VID:PID** (z. B. `2e8a:f00f`) angegeben. Die Optionen `--to-linux` und `--to-windows` können mehrfach verwendet werden. Exit-Code `0` bei Erfolg, `1` bei Fehlern, `2` bei fehlendem usbipd-win bzw. falscher Plattform.

## Bedienung der GUI

| Element | Funktion |
|---|---|
| **Zu Linux (WSL)** / **Zu Windows** | Ausgewählte Geräte umschalten (Mehrfachauswahl möglich) |
| **Aktualisieren** / **Auto (3 s)** | Liste manuell oder automatisch neu einlesen |
| **Nur serielle/COM-Geräte** | Blendet andere USB-Geräte aus |
| **Filter** | Sucht in BusID, VID:PID, Beschreibung und COM-Port |
| **WSL im Hintergrund wachhalten** | Startet eine unsichtbare WSL-Instanz, damit `attach` funktioniert |
| **Hängende Auto-Attach-Prozesse beenden** | Beendet `usbipd`-Clients der Benutzersitzung, die sonst sofort wieder attachen |
| Doppelklick auf Zeile | Kopiert den (ersten) COM-Port |

Zeilen mit blauem Hintergrund sind aktuell in Linux. Zuletzt umgeschaltete Geräte werden mit ★ markiert und oben einsortiert.

## So funktioniert es

1. `usbipd list` wird geparst; der COM-Port kommt separat per `Get-PnpDevice` direkt von Windows.
2. **Zu Linux:** `bind` (nur falls noch nicht freigegeben, mit UAC) → WSL starten → `attach --wsl` → Prüfung, ob ein neuer `/dev/ttyACM*` bzw. `/dev/ttyUSB*` erscheint.
3. **Zu Windows:** optional hängende Clients beenden → `detach` → Prüfung, welcher COM-Port Windows vergeben hat.

## Konfiguration

Die Einstellungen (Filter, Auto-Refresh, Keepalive, Favoriten) liegen in `~/.usbipd_switcher.json` und werden beim Schließen des Fensters gespeichert.

## Fehlerbehebung

| Problem | Lösung |
|---|---|
| „usbipd-win wurde nicht gefunden“ | `winget install usbipd`, danach Terminal neu starten |
| `attach` meldet, keine WSL-Distribution laufe | Option „WSL im Hintergrund wachhalten“ aktivieren |
| Kein `/dev/ttyACM0` in WSL | Etwas warten und aktualisieren; ggf. Kernel-Unterstützung für USB-Seriell in WSL prüfen |
| `Permission denied` auf `/dev/ttyACM0` | In WSL: `sudo usermod -aG dialout $USER`, danach WSL neu starten (`wsl --shutdown`) |
| Gerät springt sofort zurück nach Linux | Option „Hängende Auto-Attach-Prozesse beenden“ aktivieren |
| UAC-Abfrage abgelehnt | Aktion wiederholen und bestätigen, oder App einmalig als Administrator starten |
| Doppelklick auf `.pyw` tut nichts | Logdatei `%LOCALAPPDATA%\USBIPD Switcher\usbipd_switcher.log` lesen oder mit `python usbipd_switcher.pyw` im Terminal starten; prüfen, dass `.pyw` mit dem Windows-Python (`pythonw.exe`) verknüpft ist, nicht mit MSYS2 |
| `ModuleNotFoundError: tkinter` | Python mit tkinter installieren (bei python.org im Installer enthalten) |

## Bekannte Grenzen

- Mehrere identische Geräte (gleiche VID:PID) zeigen jeweils dieselbe COM-Liste, da Windows die BusID nicht mitliefert.
- Beim Schließen der GUI wird das Wachhalten von WSL beendet; nach dem Leerlauf-Timeout von WSL gehen Linux-Geräte dann zurück an Windows.
- Die Auto-Aktualisierung startet alle 3 s PowerShell – bei Bedarf abschalten.

## Änderungen

**1.1.1** – FTDI-Ports werden erkannt; Warten auf startbereite WSL-Instanz statt fester Pause; robuste GUI-Event-Schleife; kein Hochspringen der Liste beim Auto-Refresh; saubere CLI-Fehlermeldungen und Unicode-sichere Ausgabe.

**1.1** – COM-Port direkt von Windows (PnP), Port-Anzeige nach dem Umschalten, Zwischenablage per Doppelklick, keine überlappenden Aktualisierungen.
