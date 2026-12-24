"""Ein Raum im echten Home Assistant: Entitäten, Lüftung, Heizung, Warnungen, Reparaturen."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.smart_ventilation.const import DOMAIN, PARTY_MODE_HOURS, PARTY_MODE_TARGET_REDUCTION

from .conftest import eid, setup_entry, setup_room, set_room_states, ROOM_DATA


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, minutes: float) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_entities_and_recommendation(hass: HomeAssistant, berlin) -> None:
    entry = await setup_room(hass)
    rec = hass.states.get(eid(hass, "sensor", entry, "recommendation"))
    assert rec is not None
    assert "Stoßlüften" in rec.state and "Querlüften" in rec.state  # Winter + 2 Fenster
    assert "karte" in rec.attributes
    assert hass.states.get(eid(hass, "binary_sensor", entry, "recommended")).state == "on"
    assert hass.states.get(eid(hass, "sensor", entry, "season")).state == "winter"
    wall = float(hass.states.get(eid(hass, "sensor", entry, "wall_temperature")).state)
    assert 10 < wall < 20.5
    assert hass.states.get(eid(hass, "button", entry, "reset_learning")) is not None


async def test_party_mode_activates_and_auto_expires(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Party-Modus (button.py::PartyModeButton -> coordinator.async_toggle_party_mode): Aktivierung
    ist als binary_sensor mit "aktiv_bis"-Zeitstempel sichtbar, erneutes "Drücken" beendet ihn
    vorzeitig, und ohne erneuten Tastendruck schaltet er sich nach PARTY_MODE_HOURS selbst ab."""
    entry = await setup_room(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    party = eid(hass, "binary_sensor", entry, "party_mode")
    assert hass.states.get(party).state == "off"

    await coordinator.async_toggle_party_mode()
    await hass.async_block_till_done()
    state = hass.states.get(party)
    assert state.state == "on"
    assert state.attributes["aktiv_bis"] is not None

    # Erneutes "Drücken" beendet ihn vorzeitig.
    await coordinator.async_toggle_party_mode()
    await hass.async_block_till_done()
    assert hass.states.get(party).state == "off"

    # Jetzt bis zum automatischen Ablauf laufen lassen, ohne erneut zu "drücken".
    await coordinator.async_toggle_party_mode()
    await hass.async_block_till_done()
    assert hass.states.get(party).state == "on"
    await _tick(hass, freezer, PARTY_MODE_HOURS * 60 + 1)
    assert hass.states.get(party).state == "off"


async def test_party_mode_lowers_humidity_target(hass: HomeAssistant, berlin) -> None:
    """Party-Modus senkt das Tagesziel vorübergehend um PARTY_MODE_TARGET_REDUCTION ("aggressiver:
    früher als 'zu feucht' gelten", siehe coordinator.py::_humidity_need) - Raumluft zwischen dem
    normalen und dem abgesenkten Ziel muss ohne Party-Modus als "nicht zu feucht", mit
    Party-Modus als "zu feucht" gelten."""
    entry = await setup_room(hass, target_absolute_humidity=12.0)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    indoor = 12.0 - PARTY_MODE_TARGET_REDUCTION / 2  # zwischen Normal- und Party-Ziel

    assert coordinator._humidity_need(indoor, diff=5.0) is False

    await coordinator.async_toggle_party_mode()
    assert coordinator._humidity_need(indoor, diff=5.0) is True


async def _restart_with_running_session(hass: HomeAssistant, entry):
    """Eine echte, laufende Sitzung erzeugen (Fenster auf) und dann so tun, als wäre HA neu
    gestartet: Listener abmelden (die reale Zustandsänderungen sonst sofort selbst verarbeiten
    würden) und die Sitzung als "restored" markieren, wie es async_setup() nach einem echten
    Neustart tut. Die drei _resume_session()-Fälle (Fenster noch offen/sicher zu/unbekannt)
    unterscheiden sich danach nur noch in den Fensterzuständen, die der jeweilige Test setzt."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    assert coordinator.session is not None
    coordinator.async_unload()
    coordinator.session["restored"] = True
    return coordinator


async def test_resume_session_keeps_running_if_window_still_open(hass: HomeAssistant, berlin) -> None:
    """_resume_session(): Fenster nach dem Neustart weiterhin offen -> Sitzung läuft unverändert
    weiter, das nächste reale Schließen entscheidet (bisher ungetestet)."""
    entry = await setup_room(hass)
    coordinator = await _restart_with_running_session(hass, entry)
    started = coordinator.session["started"]
    # fenster_1 bleibt "on" (siehe _restart_with_running_session), fenster_2 "off" wie beim Setup -
    # EIN offenes Fenster reicht laut _resume_session, um die Sitzung weiterlaufen zu lassen.

    await coordinator._resume_session()

    assert coordinator.session is not None
    assert coordinator.session["started"] == started


async def test_resume_session_finishes_if_all_windows_safely_closed(hass: HomeAssistant, berlin) -> None:
    """_resume_session(): alle Fensterzustände nach dem Neustart bekannt und zu -> die Sitzung
    wird sauber abgeschlossen (Haupt-/Erfolgsfall, als Kontrast zu den beiden Lücken daneben)."""
    entry = await setup_room(hass)
    coordinator = await _restart_with_running_session(hass, entry)
    hass.states.async_set("binary_sensor.fenster_1", "off")
    hass.states.async_set("binary_sensor.fenster_2", "off")

    await coordinator._resume_session()

    assert coordinator.session is None


async def test_resume_session_waits_if_window_state_unknown(hass: HomeAssistant, berlin) -> None:
    """_resume_session(): Fensterzustand nach dem Neustart noch unbekannt (Sensor meldet sich
    noch nicht) -> weder weiterlaufen noch abschließen, das nächste reale Ereignis entscheidet
    (bisher ungetestet)."""
    entry = await setup_room(hass)
    coordinator = await _restart_with_running_session(hass, entry)
    started = coordinator.session["started"]
    hass.states.async_remove("binary_sensor.fenster_1")
    hass.states.async_remove("binary_sensor.fenster_2")

    await coordinator._resume_session()

    assert coordinator.session is not None
    assert coordinator.session["started"] == started


async def test_finish_session_race_guard_does_not_cut_short_newer_session(
    hass: HomeAssistant, berlin
) -> None:
    """Regression für den in _state_changed() dokumentierten Race-Schutz: die beim
    Fenster-Schließen zum Abschließen anstehende Sitzung wird synchron als Parameter mitgegeben
    (siehe `session=self.session` dort) statt sie bei der späteren Ausführung des Tasks erst aus
    self.session neu zu lesen - und _finish_session() räumt self.session nur, wenn es wirklich
    noch dieselbe (hier: die längst abgeschlossene, ursprüngliche) Sitzung ist. Ohne diesen Schutz
    würde ein schnelles Wieder-Öffnen zwischen Planen und Ausführen des Abschluss-Tasks eine
    bereits neu gestartete Sitzung kappen, statt nur die ursprüngliche zu beenden."""
    entry = await setup_room(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    old_session = coordinator.session
    assert old_session is not None

    hass.states.async_set("binary_sensor.fenster_1", "off")
    await hass.async_block_till_done()
    assert coordinator.session is None  # alte Sitzung regulär beendet

    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    new_session = coordinator.session
    assert new_session is not None and new_session is not old_session

    # Den (verspäteten) Abschluss-Task für die ALTE Sitzung nachholen, wie er bei einem schnellen
    # Doppel-Toggle erst nach dem Start der neuen Sitzung ausgeführt worden wäre.
    await coordinator._finish_session(session=old_session)

    assert coordinator.session is new_session  # unverändert, NICHT auf None gekappt


async def test_auto_season_uses_calendar_month(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Automatik-Modus: Dezember-Februar/Juni-August gelten fest, unabhängig von der
    Außentemperatur. Nur in den Übergangsmonaten entscheidet die Temperatur - und zwar erst,
    wenn sie mehrere Stunden ununterbrochen deutlich über/unter der Schwelle liegt (sonst
    würde z. B. eine kalte Nacht gefolgt von einem warmen Nachmittag den Modus am selben Tag
    mehrfach hin- und herspringen lassen)."""
    freezer.move_to("2026-07-15 12:00:00+02:00")  # Juli -> fester Sommer
    entry = await setup_room(hass, season_mode="auto")
    season = eid(hass, "sensor", entry, "season")
    hass.states.async_set("sensor.aussen_t", 5.0)  # kalt - würde ohne Monat "Winter" ergeben
    await hass.async_block_till_done()
    assert hass.states.get(season).state == "summer"

    freezer.move_to("2026-12-15 12:00:00+01:00")  # Dezember -> fester Winter
    hass.states.async_set("sensor.aussen_t", 22.0)  # warm - würde ohne Monat "Sommer" ergeben
    await hass.async_block_till_done()
    assert hass.states.get(season).state == "winter"

    freezer.move_to("2026-04-15 06:00:00+02:00")  # April -> Übergangsmonat, Temperatur entscheidet
    hass.states.async_set("sensor.aussen_t", 20.0)  # deutlich über der Schwelle (15 °C)
    await hass.async_block_till_done()
    assert hass.states.get(season).state == "winter"  # noch nicht lange genug warm -> bleibt zunächst

    await _tick(hass, freezer, 7 * 60)  # 7 h ununterbrochen warm -> Wechsel wird bestätigt
    assert hass.states.get(season).state == "summer"

    hass.states.async_set("sensor.aussen_t", 5.0)  # deutlich darunter
    await hass.async_block_till_done()
    assert hass.states.get(season).state == "summer"  # noch nicht lange genug kalt

    await _tick(hass, freezer, 7 * 60)  # 7 h ununterbrochen kalt -> Wechsel wird bestätigt
    assert hass.states.get(season).state == "winter"


async def test_season_does_not_flap_within_a_single_day(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Regression: ein Tag mit kalter Nacht und warmem Nachmittag (typisch im Herbst/Frühling)
    durfte den Automatik-Modus nicht kurzzeitig auf Sommer springen lassen, nur um Stunden
    später wieder auf Winter zurückzufallen - dafür reicht ein paar Stunden Wärme nicht."""
    freezer.move_to("2026-04-10 06:00:00+02:00")  # April -> Übergangsmonat
    entry = await setup_room(hass, season_mode="auto")
    season = eid(hass, "sensor", entry, "season")

    hass.states.async_set("sensor.aussen_t", 9.0)  # kalter Morgen
    await hass.async_block_till_done()
    assert hass.states.get(season).state == "winter"

    hass.states.async_set("sensor.aussen_t", 20.0)  # warmer Nachmittag, nur ein paar Stunden
    await hass.async_block_till_done()
    assert hass.states.get(season).state == "winter"  # kurze Wärmephase reicht nicht
    await _tick(hass, freezer, 3 * 60)
    assert hass.states.get(season).state == "winter"

    hass.states.async_set("sensor.aussen_t", 10.0)  # kühlt abends wieder ab, bevor bestätigt wurde
    await _tick(hass, freezer, 12 * 60)
    assert hass.states.get(season).state == "winter"  # nie wirklich auf Sommer gesprungen


async def test_forecast_missing_rain_data_is_conservative(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    freezer.move_to("2026-09-27 10:00:00+02:00")
    async def _handle_get_forecasts(call):
        return {"weather.home": {"forecast": [
            {"datetime": (dt_util.now() + timedelta(hours=2)).isoformat(),
             "temperature": 12.0, "humidity": 70.0, "wind_speed": 10.0}
        ]}}
    hass.services.async_register("weather", "get_forecasts", _handle_get_forecasts,
                                supports_response=SupportsResponse.ONLY)
    entry = await setup_room(hass, season_mode="auto", weather_entity="weather.home")
    room = hass.data[DOMAIN][entry.entry_id]
    await room._update_forecast()
    assert room.best_time is not None
    assert room.best_info["regen_daten_verfügbar"] is False


async def test_season_uses_daily_forecast_trend_without_waiting(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Zeigt die mehrtägige Vorhersage schon einen eindeutigen Trend (Hoch UND Tief mehrere
    Tage am Stück klar unter der Heizgrenze), wird das sofort als Winter übernommen - ohne
    erst SEASON_CONFIRM_HOURS auf lokale Bestätigung zu warten. Das ist ein verlässlicheres
    Signal, gerade für die längerfristige Einordnung."""
    freezer.move_to("2026-09-27 12:00:00+02:00")  # Übergangsmonat
    forecast_holder: dict = {"daily": []}

    async def _handle_get_forecasts(call):
        if call.data.get("type") == "daily":
            return {"weather.home": {"forecast": forecast_holder["daily"]}}
        return {"weather.home": {"forecast": []}}

    hass.services.async_register(
        "weather", "get_forecasts", _handle_get_forecasts,
        supports_response=SupportsResponse.ONLY,
    )
    # Warme Außentemperatur schon beim Start (und noch keine eindeutige Tagesvorhersage), damit
    # die Automatik ganz regulär auf "Sommer" einschwingt - genau die Ausgangslage, die vorher
    # per direktem Setzen der privaten Attribute simuliert wurde.
    set_room_states(hass, **{"sensor.aussen_t": 20.0})
    entry = await setup_entry(
        hass, {**ROOM_DATA, "season_mode": "auto", "weather_entity": "weather.home"},
        "schlafzimmer", "Schlafzimmer",
    )
    room = hass.data[DOMAIN][entry.entry_id]
    assert hass.states.get(eid(hass, "sensor", entry, "season")).state == "summer"

    now = dt_util.now()
    forecast_holder["daily"] = [
        {"datetime": (now + timedelta(days=d)).isoformat(), "temperature": high, "templow": low}
        for d, (high, low) in enumerate([(12.0, 4.0), (11.0, 3.0), (13.0, 5.0)])
    ]
    await _tick(hass, freezer, 6)  # über die Retry-Zeit hinaus -> neue Vorhersage wird geholt

    # Trotz aktuell warmer Außenluft (würde sonst Richtung Sommer bleiben bzw. erst nach
    # Stunden umschalten) übernimmt der eindeutige mehrtägige Vorhersage-Trend sofort "Winter".
    assert hass.states.get(eid(hass, "sensor", entry, "season")).state == "winter"


async def test_no_venting_when_warmer_outside_even_in_winter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Auch im Winter nicht lüften, wenn es draußen deutlich wärmer ist als drinnen (z. B.
    milder Herbsttag) - vorher wurde die Wärme-Sperre im Winter komplett übersprungen und
    trotz feuchter Raumluft trotzdem „Lüften“ empfohlen."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    entry = await setup_room(hass)  # season_mode="winter" per ROOM_DATA-Fixture
    rec = eid(hass, "sensor", entry, "recommendation")
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0  # Ausgangslage: feucht genug

    hass.states.async_set("sensor.aussen_t", 24.0)  # > 3 °C wärmer als innen (20,5 °C)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    state = hass.states.get(rec)
    assert state.state == "Nicht lüften – draußen zu warm"
    assert state.attributes["karte"]["minuten"] == 0
    assert "wärmer" in state.attributes["karte"]["blockiert"]

    # Ist trotzdem schon gelüftet worden (Fenster offen) und wird es dabei wärmer,
    # kommt zusätzlich der Hinweis zum Schließen - auch im Winter.
    hass.states.async_set("sensor.aussen_t", 20.5)
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.aussen_t", 24.0)
    await _tick(hass, freezer, 1)
    assert any(t.startswith("Fenster schließen") for t in [c.data["title"] for c in pushes])


async def test_ventilation_session(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    freezer.move_to("2026-12-05 10:00:00+01:00")
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    hvac = async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("climate.wz", "heat", {"hvac_modes": ["heat", "off"], "temperature": 21})
    entry = await setup_room(hass, climate_entities=["climate.wz"])

    # Fenster auf -> nach 1 Min. Heizung aus
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 2)
    assert [c.data["hvac_mode"] for c in hvac] == ["off"]
    assert hass.states.get(eid(hass, "sensor", entry, "ventilation_running")).state == "running"

    # Feuchte sinkt deutlich -> "Lüften fertig"
    hass.states.async_set("sensor.innen_ah", 5.5)
    await _tick(hass, freezer, 1)
    assert any("fertig" in c.data["title"] for c in pushes)

    # Fenster zu -> Heizung zurück, Statistik zählt eine erfolgreiche Lüftung
    hass.states.async_set("binary_sensor.fenster_1", "off")
    await hass.async_block_till_done()
    assert [c.data["hvac_mode"] for c in hvac] == ["off", "heat"]
    today = hass.states.get(eid(hass, "sensor", entry, "stats_day"))
    assert today.state == "1"
    assert today.attributes["erfolgreich"] == 1
    assert today.attributes["waermeverlust_kwh"] > 0
    assert hass.states.get(eid(hass, "binary_sensor", entry, "ventilated_today")).state == "on"


async def test_ventilation_priority_blocks_dehumidifier_during_active_session(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    freezer.move_to("2026-12-05 10:00:00+01:00")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.entfeuchter", "off")
    entry = await setup_room(hass, dehumidifier_entity="switch.entfeuchter")
    room = hass.data[DOMAIN][entry.entry_id]

    # Aktive Lüftungssitzung herstellen.
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await _tick(hass, freezer, 1)

    assert room.session is not None
    assert room._ventilation_priority_active(dt_util.now()) is True
    assert not turn_on




async def test_learning_is_blocked_after_humidity_sensor_gap(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass)
    room = hass.data[DOMAIN][entry.entry_id]

    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)

    # Eine Messlücke während der Session darf später nicht als echter Luftwechsel gelernt werden.
    hass.states.async_set("sensor.innen_ah", "unavailable")
    await _tick(hass, freezer, 1)
    assert room.session["learning_blocked"] is True

    # Sensor kommt zurück: Session darf normal weiterlaufen, Lernen bleibt aber gesperrt.
    hass.states.async_set("sensor.innen_ah", 5.5)
    await _tick(hass, freezer, 1)
    hass.states.async_set("binary_sensor.fenster_1", "off")
    await hass.async_block_till_done()

    assert room.samples == 0
    assert room.models == {}
    assert room.ach_observations == []


async def test_cooling_warning(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    freezer.move_to("2026-12-05 10:00:00+01:00")
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    entry = await setup_room(hass)
    hass.states.async_set("binary_sensor.fenster_1", "on")
    hass.states.async_set("sensor.innen_t", 17.2)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    await _tick(hass, freezer, 1)
    warnings = [c for c in pushes if "kühlt aus" in c.data["title"]]
    assert len(warnings) == 1
    assert hass.states.get(eid(hass, "binary_sensor", entry, "cooling_down")).state == "on"


async def test_humid_outdoor_warning_when_window_opened_anyway(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Öffnet man trotz „Raumluft feucht – Außenluft aktuell nicht trockener" das Fenster
    (Lüften hilft hier ja gerade nicht, weil draußen nicht trockener ist), soll einmalig eine
    Erinnerung kommen, es wieder zu schließen - sonst bleibt es unbemerkt offen und die Feuchte
    verschlechtert sich eher, statt sich zu verbessern."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    entry = await setup_room(hass)
    rec = eid(hass, "sensor", entry, "recommendation")

    # Innen (10,5) über dem Zielwert (10,0), aber draußen (9,9) nicht trockener genug -> Karte
    # zeigt "nicht in Ordnung, aber Lüften hilft gerade nicht" statt "Lüften".
    hass.states.async_set("sensor.aussen_ah", 9.9)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    assert hass.states.get(rec).attributes["karte"]["minuten"] == 0
    assert hass.states.get(rec).state == "Raumluft feucht – Außenluft aktuell nicht trockener"

    # Trotzdem geöffnet -> einmalige Erinnerung, wieder zu schließen.
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    await _tick(hass, freezer, 1)
    warnings = [c for c in pushes if "Außenluft nicht trockener" in c.data["title"]]
    assert len(warnings) == 1


async def test_thunderstorm_blocks_venting(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    """Ein Text-Enum-Sensor (z. B. KachelmannWetter "Gewitter erwartet") mit einem Wert außerhalb
    von LOW_RISK_STATES (hier "Sicher") soll das Lüften genauso blockieren wie Regen."""
    freezer.move_to("2026-09-27 10:00:00+02:00")
    hass.states.async_set("sensor.gewitter", "Unwahrscheinlich")
    entry = await setup_room(
        hass, season_mode="summer", thunderstorm_entity="sensor.gewitter"
    )
    rec = eid(hass, "sensor", entry, "recommendation")
    hass.states.async_set("sensor.innen_ah", 12.5)  # eigentlich klarer Lüftungsbedarf
    await _tick(hass, freezer, 1)
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0

    hass.states.async_set("sensor.gewitter", "Sicher")
    await _tick(hass, freezer, 1)
    assert hass.states.get(rec).attributes["karte"]["minuten"] == 0
    assert hass.states.get(rec).state == "Nicht lüften – Gewitter erwartet"
    assert hass.states.get(rec).attributes["karte"]["blockiert"] == "Gewitter erwartet"


async def test_wind_gust_warning_when_window_open(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Windböen-Vorhersage über der Schwelle (50 km/h) und offenes Fenster -> einmalige Warnung,
    das Kippfenster zu sichern/schließen."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    await setup_room(hass, wind_gust_entity="sensor.boeen")
    hass.states.async_set("sensor.boeen", 65)
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    await _tick(hass, freezer, 1)
    warnings = [c for c in pushes if "Windböen" in c.data["title"]]
    assert len(warnings) == 1


async def test_frost_warning_when_window_open(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Frost-Sensor auf einem Risiko-Wert (nicht in LOW_RISK_STATES) und offenes Fenster ->
    einmalige Erinnerung, es nicht offen zu vergessen."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    await setup_room(hass, frost_entity="sensor.frost")
    hass.states.async_set("sensor.frost", "Erhöht")
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    await _tick(hass, freezer, 1)
    warnings = [c for c in pushes if "Frost" in c.data["title"]]
    assert len(warnings) == 1


async def test_reminder_has_buttons_and_quiet_hours(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    freezer.move_to("2026-12-05 23:00:00+01:00")
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    await setup_room(hass)
    await _tick(hass, freezer, 1)
    assert not [c for c in pushes if c.data["title"].startswith("Lüften:")]  # Ruhezeit

    freezer.move_to("2026-12-06 08:00:00+01:00")
    await _tick(hass, freezer, 1)
    reminders = [c for c in pushes if c.data["title"].startswith("Lüften:")]
    assert len(reminders) == 1
    assert len(reminders[0].data["data"]["actions"]) == 2


async def test_best_time_from_forecast(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    freezer.move_to("2026-12-05 08:10:00+01:00")
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    forecast = [
        {"datetime": (now + timedelta(hours=h)).isoformat(), "temperature": t, "humidity": rh,
         "precipitation": rain, "precipitation_probability": prob, "wind_speed": 10}
        for h, t, rh, rain, prob in [(1, 1, 92, 0, 0), (6, 6, 70, 0, 10), (7, 7, 65, 2, 80)]
    ]
    async_mock_service(
        hass, "weather", "get_forecasts",
        response={"weather.home": {"forecast": forecast}},
        supports_response=SupportsResponse.ONLY,
    )
    entry = await setup_room(hass, weather_entity="weather.home")
    await _tick(hass, freezer, 0.5)
    best = hass.states.get(eid(hass, "sensor", entry, "best_time"))
    assert best.attributes["text"] == "Heute 14:00 Uhr"  # 14 Uhr mild & trocken, 15 Uhr Regen


async def test_repair_issue_for_missing_sensor(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    entry = await setup_room(hass)
    issue_id = f"unavailable_{entry.entry_id}_sensor_innen_ah"
    hass.states.async_set("sensor.innen_ah", "unavailable")
    await _tick(hass, freezer, 0.5)
    await _tick(hass, freezer, 11)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    hass.states.async_set("sensor.innen_ah", 9.0)
    await _tick(hass, freezer, 0.5)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_legacy_entry_still_loads(hass: HomeAssistant, berlin) -> None:
    """Einträge aus älteren Versionen: ein Fenster als Text, altes notify-Feld, kein entry_type."""
    set_room_states(hass)
    legacy = {k: v for k, v in ROOM_DATA.items() if k not in (
        "entry_type", "notify_services", "persons", "co2_sensor", "climate_entities", "building_standard")}
    legacy.update(window="binary_sensor.fenster_1", notify_service="notify.mobile_app_test")
    entry = await setup_entry(hass, legacy, "alt", "Alt")
    assert hass.states.get(eid(hass, "sensor", entry, "recommendation")) is not None


async def test_overview_most_urgent(hass: HomeAssistant, berlin) -> None:
    await setup_room(hass)
    overview = await setup_entry(
        hass, {"entry_type": "overview", "name": "Lüften Übersicht", "combine_notifications": True,
               "notify_services": [], "persons": []}, "overview", "Lüften Übersicht")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()
    urgent = hass.states.get(eid(hass, "sensor", overview, "most_urgent"))
    assert urgent.state == "Schlafzimmer"
    assert urgent.attributes["raeume"][0]["lueften"] is True


async def test_overview_room_list_includes_dehumidifier_shutter_and_air_quality(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """room_list() (Grundlage der Übersichtskarte) soll Entfeuchter-Status, Rollo-Empfehlung und
    CO2-Luftqualität pro Raum liefern - sonst müsste man dafür jede Raumkarte einzeln öffnen,
    statt es auf der Übersicht auf einen Blick zu sehen."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    async_mock_service(hass, "switch", "turn_on")  # sonst schlägt der Service-Call fehl (kein "switch" geladen)
    hass.states.async_set("switch.entfeuchter", "off")
    hass.states.async_set("sensor.co2", 1500)
    await setup_room(
        hass, use_sun=True, season_mode="summer",
        dehumidifier_entity="switch.entfeuchter", co2_sensor="sensor.co2",
    )
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 40, "azimuth": 106})  # = Fensterausrichtung
    hass.states.async_set("sensor.regen", 1.2)     # Regen -> Lüften blockiert -> Entfeuchter darf ran
    hass.states.async_set("sensor.innen_ah", 12.5)  # feucht genug für den Entfeuchter
    await _tick(hass, freezer, 0.5)

    overview = await setup_entry(
        hass, {"entry_type": "overview", "name": "Lüften Übersicht", "combine_notifications": True,
               "notify_services": [], "persons": []}, "overview", "Lüften Übersicht")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()
    urgent = hass.states.get(eid(hass, "sensor", overview, "most_urgent"))
    room = urgent.attributes["raeume"][0]
    assert room["entfeuchter"] is True
    assert room["rollo_empfehlung"] is True
    assert room["rollo_geschlossen"] is False  # kein Rollo-Entity konfiguriert -> nie "von uns" zu
    assert room["luft"] == "schlecht"


async def test_shutter_recommendation_ignores_heavy_clouds(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Bei bedecktem Himmel darf ein passender Sonnenwinkel allein kein Rollo-Schließen auslösen."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    entry = await setup_room(hass, use_sun=True, season_mode="summer", weather_entity="weather.home")
    hass.states.async_set(
        "weather.home", "cloudy", {"cloud_coverage": 90, "temperature": 22}
    )
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 40, "azimuth": 106})
    await hass.async_block_till_done()

    room = hass.data[DOMAIN][entry.entry_id]
    assert room.shutter_recommended is False


async def test_shutter_recommendation_reacts_to_weather_entity_changes(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Ein Wechsel der Wetterlage muss die Rollo-Empfehlung sofort neu berechnen."""
    freezer.move_to("2026-06-15 12:00:00+02:00")
    entry = await setup_room(hass, use_sun=True, season_mode="summer", weather_entity="weather.home")
    hass.states.async_set(
        "weather.home", "sunny", {"cloud_coverage": 5, "temperature": 24}
    )
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 40, "azimuth": 106})
    await hass.async_block_till_done()
    room = hass.data[DOMAIN][entry.entry_id]
    assert room.shutter_recommended is True

    hass.states.async_set(
        "weather.home", "overcast", {"cloud_coverage": 95, "temperature": 22}
    )
    await hass.async_block_till_done()
    assert room.shutter_recommended is False


async def test_unload(hass: HomeAssistant, berlin) -> None:
    entry = await setup_room(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_unload_keeps_coordinator_when_platform_unload_fails(hass: HomeAssistant, berlin) -> None:
    """Schlägt das Entladen der Plattformen fehl, darf der Coordinator nicht trotzdem abgeräumt
    werden - sonst hängen noch geladene Entities an einem bereits abgeschalteten Coordinator
    (Listener abgemeldet, Storage geschlossen), was beim nächsten Zugriff oder Reload crasht."""
    entry = await setup_room(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
    ):
        result = await hass.config_entries.async_unload(entry.entry_id)
    assert result is False
    assert hass.data[DOMAIN].get(entry.entry_id) is coordinator

    # Aufräumen: der (absichtlich) überlebende Coordinator läuft noch mit seinem 30-s-Timer -
    # ohne diesen manuellen Unload würde pytest-homeassistant-custom-component das Testende als
    # hängengebliebenen Timer melden, obwohl genau dieses Weiterlaufen hier erwünscht geprüft wird.
    coordinator.async_unload()


async def test_restored_session_does_not_use_stale_sensor_values(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Fenster öffnet sich, HA startet neu (Fenster schließt währenddessen, unbemerkt),
    und beim Wiederhochfahren liegen Stunden dazwischen. Die Erfolgsprüfung darf dann NICHT
    die aktuellen (längst nicht mehr aussagekräftigen) Sensorwerte heranziehen - sonst zählt
    eine tatsächlich wirkungslose Lüftung fälschlich als „Ziel erreicht“, nur weil der Raum
    Stunden später zufällig trocken ist."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass)  # innen 10,5 / außen 4,0 g/m³, Tagesziel 10,0

    hass.states.async_set("binary_sensor.fenster_1", "on")  # Lüftung beginnt
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)  # "HA fährt runter"

    # Während der Auszeit: Fenster schließt sich nach 3 Minuten (echte Lüftungsdauer,
    # Feuchte damals unverändert hoch - das Ziel wurde nie erreicht).
    freezer.tick(timedelta(minutes=3))
    hass.states.async_set("binary_sensor.fenster_1", "off")

    # Erst Stunden später kommt HA wieder hoch. Der Raum ist inzwischen aus anderen Gründen
    # trocken (z. B. Heizung lief durch) - das darf nicht rückwirkend als Erfolg gewertet werden.
    freezer.tick(timedelta(hours=4))
    hass.states.async_set("sensor.innen_ah", 9.0)  # jetzt unter dem Tagesziel (10,0)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    today = hass.states.get(eid(hass, "sensor", entry, "stats_day"))
    assert today.state == "1"
    assert today.attributes["erfolgreich"] == 0
    assert today.attributes["ohne_ziel"] == 1


def _heating_setup(hass, bt_window=False, cgh_window=False):
    """Wie beim Nutzer: 2 Thermostate -> Climate Group Helper -> Better Thermostat."""
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    reg = er.async_get(hass)
    cgh_entry = MockConfigEntry(
        domain="climate_group_helper",
        options={"window_mode": "enabled", "room_sensor": "binary_sensor.fenster_1"} if cgh_window else {},
    )
    cgh_entry.add_to_hass(hass)
    reg.async_get_or_create("climate", "climate_group_helper", "g1", config_entry=cgh_entry, suggested_object_id="gr_bad")
    bt_entry = MockConfigEntry(
        domain="better_thermostat",
        data={"thermostat": [{"trv": "climate.gr_bad"}], "window_sensors": "binary_sensor.fenster_1" if bt_window else None},
    )
    bt_entry.add_to_hass(hass)
    reg.async_get_or_create("climate", "better_thermostat", "bt1", config_entry=bt_entry, suggested_object_id="bad_bt")
    modes = {"hvac_modes": ["heat", "off"], "temperature": 21}
    hass.states.async_set("climate.trv_1", "heat", modes)
    hass.states.async_set("climate.trv_2", "heat", modes)
    hass.states.async_set("climate.gr_bad", "heat", {**modes, "entity_id": ["climate.trv_1", "climate.trv_2"]})
    hass.states.async_set("climate.bad_bt", "heat", modes)


async def _open_window(hass, freezer):
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 2)


async def test_heating_switches_better_thermostat_on_top(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    """Gruppe oder einzelnes Thermostat gewählt -> geschaltet wird das Better Thermostat darüber."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    hvac = async_mock_service(hass, "climate", "set_hvac_mode")
    _heating_setup(hass)
    await setup_room(hass, climate_entities=["climate.gr_bad", "climate.trv_1"])
    await _open_window(hass, freezer)
    assert [(c.data["entity_id"], c.data["hvac_mode"]) for c in hvac] == [("climate.bad_bt", "off")]
    hass.states.async_set("binary_sensor.fenster_1", "off")
    await hass.async_block_till_done()
    assert [(c.data["entity_id"], c.data["hvac_mode"]) for c in hvac][-1] == ("climate.bad_bt", "heat")


async def test_heating_left_to_better_thermostat_window(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    freezer.move_to("2026-12-05 10:00:00+01:00")
    hvac = async_mock_service(hass, "climate", "set_hvac_mode")
    _heating_setup(hass, bt_window=True)
    entry = await setup_room(hass, climate_entities=["climate.bad_bt"])
    await _open_window(hass, freezer)
    await _tick(hass, freezer, 1)
    assert not hvac
    running = hass.states.get(eid(hass, "sensor", entry, "ventilation_running"))
    assert running.attributes["heizung_selbst_geregelt"] == {"climate.bad_bt": "Better Thermostat"}


async def test_heating_left_to_climate_group_helper_window(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    freezer.move_to("2026-12-05 10:00:00+01:00")
    hvac = async_mock_service(hass, "climate", "set_hvac_mode")
    _heating_setup(hass, cgh_window=True)
    entry = await setup_room(hass, climate_entities=["climate.bad_bt"])
    await _open_window(hass, freezer)
    await _tick(hass, freezer, 1)
    assert not hvac
    running = hass.states.get(eid(hass, "sensor", entry, "ventilation_running"))
    assert running.attributes["heizung_selbst_geregelt"] == {"climate.bad_bt": "Climate Group Helper"}


async def test_card_shows_pause_after_ventilation(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    """Nach dem Lüften: Karte zeigt „Pausiert“ statt erneut „Lüften“ – wie bei den Benachrichtigungen."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass)
    rec = eid(hass, "sensor", entry, "recommendation")
    # Kalte Außenluft + 12.5 g/m³ innen erzeugen nach dem neuen Wandmodell
    # weiterhin ein relevantes Wandfeuchte-Risiko nach der Lüftung.
    hass.states.async_set("sensor.aussen_t", -5.0)
    hass.states.async_set("sensor.innen_ah", 12.5)
    await hass.async_block_till_done()
    assert hass.states.get(rec).attributes["karte"]["pausiert"] is None
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 3)
    hass.states.async_set("binary_sensor.fenster_1", "off")
    # Feuchte nach dem Lüften realistisch gesunken, aber Schimmelrisiko noch nicht "niedrig"
    # (bleibt "erhöht", nicht "hoch") – die Pause soll normal gelten, siehe Extrem-Test unten.
    hass.states.async_set("sensor.innen_ah", 10.5)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    karte = hass.states.get(rec).attributes["karte"]
    assert karte["minuten"] > 0
    assert karte["schimmel"] == "erhöht"
    assert karte["pausiert"].startswith("Pause nach dem Lüften bis 11:0")
    await _tick(hass, freezer, 61)
    assert hass.states.get(rec).attributes["karte"]["pausiert"] is None


async def test_card_shows_heating_lowered(hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin) -> None:
    """Die Karte zeigt, wenn beim Lüften die Heizung abgesenkt wird."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    hass.states.async_set(
        "climate.wz", "heat",
        {"hvac_modes": ["heat", "off"], "temperature": 21, "friendly_name": "Wohnzimmer Heizung"},
    )
    async_mock_service(hass, "climate", "set_hvac_mode")
    entry = await setup_room(hass, climate_entities=["climate.wz"])
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 2)
    karte = hass.states.get(eid(hass, "sensor", entry, "recommendation")).attributes["karte"]
    assert karte["heizung_ab"] == ["Wohnzimmer Heizung"]
    assert karte["heizung_extern"] == []


async def test_humidity_recommendation_has_hysteresis(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Die Feuchte-Empfehlung darf nicht bei jeder kleinen Sensorschwankung um die Schwelle
    kippen (siehe Logbuch: ständiger Wechsel „Kippfenster …“ / „Keine Lüftung erforderlich“
    im Minutentakt). Direkt an/knapp unter der Einstiegsschwelle muss die Empfehlung im
    Hysterese-Puffer aktiv bleiben, erst deutlich darunter darf sie ausgehen."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass)
    rec = eid(hass, "sensor", entry, "recommendation")

    # Ausgangslage (Standard-Fixture): Feuchteunterschied deutlich über der Schwelle -> aktiv
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0

    # Knapp unter der reinen Einstiegsschwelle (diff <= START_DIFF = 1,0), aber noch im
    # Hysterese-Puffer (> START_DIFF - HUMID_HYSTERESIS = 0,9) -> darf NICHT sofort ausgehen.
    # Genau dieser knappe Bereich hat vorher zum Flackern im Logbuch geführt.
    hass.states.async_set("sensor.aussen_ah", 9.55)  # diff = 10,5 - 9,55 = 0,95
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    karte = hass.states.get(rec).attributes["karte"]
    assert karte["minuten"] > 0, "Empfehlung sollte im Hysterese-Puffer aktiv bleiben"

    # Jetzt klar unter dem Puffer (diff <= 0,9) -> darf jetzt ausgehen.
    hass.states.async_set("sensor.aussen_ah", 9.9)  # diff = 0,6
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    karte = hass.states.get(rec).attributes["karte"]
    assert karte["minuten"] == 0
    # Innen (10,5) liegt weiter über dem Zielwert (10,0) - nur die Außenluft ist nicht trocken
    # genug, damit sich Lüften lohnt. Die Statusmeldung soll das jetzt widerspiegeln statt
    # pauschal "in Ordnung" zu melden.
    assert hass.states.get(rec).state == "Raumluft feucht – Außenluft aktuell nicht trockener"

    # Bleibt aus bei minimaler Schwankung knapp darunter - kein erneutes Flackern, da für einen
    # Neueinstieg wieder diff > START_DIFF (1,0) nötig wäre.
    hass.states.async_set("sensor.aussen_ah", 9.85)  # diff = 0,65
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    assert hass.states.get(rec).attributes["karte"]["minuten"] == 0


async def test_humidity_hysteresis_is_configurable(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Der Feuchte-Puffer (humidity_hysteresis) ist kein fester Wert im Code, sondern pro Raum
    einstellbar - Standard 0,1 g/m³, hier auf 0 gestellt (kein Puffer, wie vor 2.3.12)."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass, humidity_hysteresis=0.0)
    rec = eid(hass, "sensor", entry, "recommendation")
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0

    # Mit Puffer 0 schaltet die Empfehlung schon bei diff <= START_DIFF (1,0) sofort ab -
    # ohne den in test_humidity_recommendation_has_hysteresis geprüften Nachlauf.
    hass.states.async_set("sensor.aussen_ah", 9.55)  # diff = 0,95, sonst (Standardpuffer) noch aktiv
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)
    assert hass.states.get(rec).attributes["karte"]["minuten"] == 0


async def test_post_vent_pause_uses_forecast_and_extreme_override(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Pause nach dem Lüften: nutzt den nächsten günstigen Zeitpunkt statt fix 60 Minuten,
    aber nicht mehr als 4 Std. voraus, und bei Schimmelalarm gilt sie gar nicht."""
    freezer.move_to("2026-12-05 08:00:00+01:00")
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    forecast = [
        {"datetime": (now + timedelta(hours=h)).isoformat(), "temperature": 5, "humidity": rh,
         "precipitation": 0, "precipitation_probability": 0, "wind_speed": 10}
        for h, rh in [(2, 20), (7, 60)]           # günstigster Punkt (trockenste Luft): in 2 Std.
    ]
    async_mock_service(
        hass, "weather", "get_forecasts",
        response={"weather.home": {"forecast": forecast}},
        supports_response=SupportsResponse.ONLY,
    )
    pushes = async_mock_service(hass, "notify", "mobile_app_test")
    entry = await setup_room(hass, weather_entity="weather.home")
    rec = eid(hass, "sensor", entry, "recommendation")
    # Gleiches reproduzierbares Wandfeuchte-Szenario wie im Pause-Test.
    hass.states.async_set("sensor.aussen_t", -5.0)
    hass.states.async_set("sensor.innen_ah", 12.5)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 0.5)                # Vorhersage laden

    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 3)
    hass.states.async_set("binary_sensor.fenster_1", "off")
    # Feuchte nach dem Lüften gesunken, aber noch nicht "niedrig" (erhöht, nicht hoch) –
    # sonst würde die neue Extrem-Ausnahme schon hier statt erst unten greifen.
    hass.states.async_set("sensor.innen_ah", 10.5)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1)

    karte = hass.states.get(rec).attributes["karte"]
    assert karte["schimmel"] == "erhöht"
    assert "nächster günstiger Zeitpunkt" in karte["pausiert"]
    assert karte["pausiert"].startswith("Pause nach dem Lüften bis 10:0")   # in ca. 2 Std., nicht 60 Min.

    # nach 61 Minuten wäre die alte feste Pause vorbei, die Wetter-Pause aber noch nicht
    before = len([c for c in pushes if c.data["title"].startswith("Lüften:")])
    await _tick(hass, freezer, 61)
    assert hass.states.get(rec).attributes["karte"]["pausiert"] is not None
    assert len([c for c in pushes if c.data["title"].startswith("Lüften:")]) == before

    # jetzt wird es extrem (Schimmelrisiko kritisch) -> Pause gilt nicht mehr, auch wenn die Zeit noch nicht da ist
    hass.states.async_set("sensor.innen_ah", 13.0)
    hass.states.async_set("sensor.aussen_ah", 4.0)
    await _tick(hass, freezer, 1)
    karte = hass.states.get(rec).attributes["karte"]
    assert karte["schimmel"] == "kritisch"
    assert karte["pausiert"] is None


async def test_humidity_need_stays_active_during_critical_mold_risk(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Der Feuchte-Austritt (Hysterese) prüfte bisher nur auf "erhöht"/"hoch", nicht "kritisch" -
    sank der reine Feuchteunterschied dadurch unter die anderen Schwellen (Innenfeuchte, rel.
    Feuchte innen), konnte "kein Lüften nötig" gemeldet werden, obwohl weiterhin akutes
    Schimmelrisiko besteht. Reproduziert mit demselben Wandfeuchte-Mechanismus wie
    test_post_vent_pause_uses_forecast_and_extreme_override (sehr kalte Außentemperatur -> kalte
    geschätzte Wandoberfläche -> hohe Wandfeuchte trotz moderater Raumluftfeuchte)."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass, building_standard="old")
    rec = eid(hass, "sensor", entry, "recommendation")
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0  # Feuchte-Bedarf zu Beginn aktiv

    # Reine Raumluftfeuchte jetzt klar unter den Austritts-Schwellen (Innenfeuchte <= Zielwert -
    # Hysterese-Puffer, rel. Feuchte < 62 %) - aber eine sehr kalte Außentemperatur treibt die
    # geschätzte Wandoberflächenfeuchte weiterhin über 90 % ("kritisch").
    hass.states.async_set("sensor.aussen_t", -25.0)
    hass.states.async_set("sensor.innen_ah", 9.8)
    await _tick(hass, freezer, 1)
    karte = hass.states.get(rec).attributes["karte"]
    assert karte["schimmel"] == "kritisch"
    assert karte["minuten"] > 0


async def test_missing_rain_sensor_is_a_hard_safety_block(
    hass: HomeAssistant, berlin
) -> None:
    """Ein konfigurierter, aber ausgefallener Regensensor darf nicht als trocken gelten."""
    entry = await setup_room(hass)
    rec = eid(hass, "sensor", entry, "recommendation")

    hass.states.async_set("sensor.regen", "unavailable")
    await hass.async_block_till_done()

    state = hass.states.get(rec)
    assert state.state == "Nicht lüften – Regensensor nicht verfügbar"
    assert state.attributes["karte"]["minuten"] == 0
    assert state.attributes["karte"]["blockiert"] == "Regensensor nicht verfügbar"

    hass.states.async_set("sensor.regen", 0)
    await hass.async_block_till_done()
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0


async def test_missing_thunderstorm_sensor_is_a_hard_safety_block(
    hass: HomeAssistant, berlin
) -> None:
    """Ein konfigurierter, aber ausgefallener Gewittersensor muss sicher blockieren und sauber recovern."""
    hass.states.async_set("binary_sensor.gewitter_erwartet", "unavailable")
    entry = await setup_room(
        hass, thunderstorm_entity="binary_sensor.gewitter_erwartet"
    )
    rec = eid(hass, "sensor", entry, "recommendation")

    state = hass.states.get(rec)
    assert state.state == "Nicht lüften – Gewittersensor nicht verfügbar"
    assert state.attributes["karte"]["minuten"] == 0
    assert state.attributes["karte"]["blockiert"] == "Gewittersensor nicht verfügbar"

    hass.states.async_set("binary_sensor.gewitter_erwartet", "off")
    await hass.async_block_till_done()
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0

    hass.states.async_set("binary_sensor.gewitter_erwartet", "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(rec).attributes["karte"]["minuten"] == 0
    assert hass.states.get(rec).attributes["karte"]["blockiert"] == "Gewittersensor nicht verfügbar"

    hass.states.async_set("binary_sensor.gewitter_erwartet", "off")
    await hass.async_block_till_done()
    assert hass.states.get(rec).attributes["karte"]["minuten"] > 0


async def test_context_model_shared_across_sensors_but_not_stale(hass: HomeAssistant) -> None:
    """context_model (Wind-/Winkel-/Temperatur-Luftwechselschätzung) wird seit der
    Performance-Optimierung pro Benachrichtigungsrunde einmal berechnet statt separat von jeder
    einzelnen Sensor-Entity - zwei verschiedene Entities müssen innerhalb derselben Runde
    denselben Wert sehen (Cache greift), und nach einer echten Windänderung muss der nächste
    Wert trotzdem aktuell sein (Cache bleibt nicht fälschlich an einem alten Wert hängen)."""
    entry = await setup_room(hass)
    ach_entity = eid(hass, "sensor", entry, "context_model_ach")
    rec_entity = eid(hass, "sensor", entry, "recommendation")

    ach_before = float(hass.states.get(ach_entity).state)
    assert hass.states.get(rec_entity).attributes["context_model_ach"] == ach_before

    # Deutlich stärkerer Wind -> ein anderer Bucket/Luftwechsel-Wert.
    hass.states.async_set("sensor.wind", 40)
    await hass.async_block_till_done()

    ach_after = float(hass.states.get(ach_entity).state)
    assert ach_after != ach_before  # Cache wurde nicht übersehen - der neue Wert kommt an
    assert hass.states.get(rec_entity).attributes["context_model_ach"] == ach_after  # beide Entities konsistent


async def test_wall_values_shared_across_sensors_but_not_stale(hass: HomeAssistant) -> None:
    """wall_rh/wall_temperature/indoor_rh (u. a. von mold_assessment, card_data UND eigenen
    Sensor-Entities genutzt) werden seit der Performance-Optimierung ebenfalls pro Durchlauf
    gecacht - müssen also innerhalb einer Runde konsistent sein (Karte und eigene Entity zeigen
    denselben Wert), dürfen nach einer echten Temperaturänderung aber nicht hängen bleiben."""
    entry = await setup_room(hass)
    wall_t_entity = eid(hass, "sensor", entry, "wall_temperature")
    wall_rh_entity = eid(hass, "sensor", entry, "wall_humidity")
    rec_entity = eid(hass, "sensor", entry, "recommendation")

    wall_t_before = float(hass.states.get(wall_t_entity).state)
    wall_rh_before = float(hass.states.get(wall_rh_entity).state)
    karte_before = hass.states.get(rec_entity).attributes["karte"]
    assert karte_before["wand_t"] == wall_t_before  # beide auf 1 Nachkommastelle gerundet
    assert karte_before["wand_rh"] == round(wall_rh_before)  # Karte rundet "wand_rh" auf 0 Stellen

    # Deutlich kälter draußen -> niedrigere Wandtemperatur, höhere Wandfeuchte.
    hass.states.async_set("sensor.aussen_t", -15.0)
    await hass.async_block_till_done()

    wall_t_after = float(hass.states.get(wall_t_entity).state)
    wall_rh_after = float(hass.states.get(wall_rh_entity).state)
    assert wall_t_after != wall_t_before  # Cache wurde nicht übersehen - der neue Wert kommt an
    karte_after = hass.states.get(rec_entity).attributes["karte"]
    assert karte_after["wand_t"] == wall_t_after  # beide Entities konsistent
    assert karte_after["wand_rh"] == round(wall_rh_after)


async def test_own_rh_entity_as_source_is_ignored_and_reported(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Live beobachtet: Als "indoor_relative_humidity" war die eigene "Relative Luftfeuchte"-Entität
    des Raums gewählt. Sie las sich selbst zurück und fror nach jedem Neustart auf dem ersten Wert
    ein - rel. Feuchte, Schimmelrisiko und Feuchte-Empfehlung liefen tagelang mit einem alten Wert.
    Jetzt wird sie ignoriert (Berechnung aus AH + Temperatur) und ein Reparatur-Hinweis erstellt."""
    entry = await setup_room(hass)
    own_rh = eid(hass, "sensor", entry, "indoor_rh")
    hass.config_entries.async_update_entry(entry, options={"indoor_relative_humidity": own_rh})
    await hass.async_block_till_done()
    await _tick(hass, freezer, 0.5)

    issue_id = f"own_sensor_{entry.entry_id}_indoor_relative_humidity"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    first = float(hass.states.get(own_rh).state)
    hass.states.async_set("sensor.innen_ah", 13.0)  # deutlich feuchter -> rel. Feuchte muss steigen
    await _tick(hass, freezer, 0.5)
    assert float(hass.states.get(own_rh).state) > first + 5

    hass.config_entries.async_update_entry(entry, options={"indoor_relative_humidity": ""})
    await hass.async_block_till_done()
    await _tick(hass, freezer, 0.5)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_repair_issue_for_missing_climate_entity(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Live beobachtet: Die gekoppelten Better-Thermostat-Entitäten wurden entfernt, die Heizungs-
    absenkung bei offenem Fenster lief danach tagelang still ins Leere. Ein fehlendes optionales
    Gerät erzeugt jetzt einen Reparatur-Hinweis, der wieder verschwindet, sobald es da ist."""
    entry = await setup_room(hass, climate_entities=["climate.weg"])
    issue_id = f"unavailable_{entry.entry_id}_climate_weg"
    await _tick(hass, freezer, 0.5)
    await _tick(hass, freezer, 11)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "optional_entity_unavailable"

    hass.states.async_set("climate.weg", "heat")
    await _tick(hass, freezer, 0.5)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def _open_close(hass, freezer, entity_id, minutes):
    hass.states.async_set(entity_id, "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, minutes)
    hass.states.async_set(entity_id, "off")
    await hass.async_block_till_done()


async def test_passage_door_short_opening_not_counted(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Durchgangstür (z. B. Balkontür): kurzes Durchgehen (1,5 Min.) zählt nicht als Lüftung,
    ein normales Fenster mit derselben Dauer schon. Ab PASSAGE_MIN_SECONDS (5 Min.) zählt auch die Tür."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass, passage_doors=["binary_sensor.fenster_2"])
    coordinator = hass.data[DOMAIN][entry.entry_id]

    await _open_close(hass, freezer, "binary_sensor.fenster_2", 1.5)
    assert coordinator.stats["day"]["count"] == 0

    await _open_close(hass, freezer, "binary_sensor.fenster_1", 1.5)
    assert coordinator.stats["day"]["count"] == 1

    await _open_close(hass, freezer, "binary_sensor.fenster_2", 6)
    assert coordinator.stats["day"]["count"] == 2


async def test_passage_door_with_real_window_counts_normally(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Geht während des Durchgehens zusätzlich ein echtes Fenster auf, gilt wieder die normale
    Mindestdauer - auch wenn das Fenster vor der Tür wieder zugeht."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    entry = await setup_room(hass, passage_doors=["binary_sensor.fenster_2"])
    coordinator = hass.data[DOMAIN][entry.entry_id]

    hass.states.async_set("binary_sensor.fenster_2", "on")
    await hass.async_block_till_done()
    assert coordinator.session["only_doors"] is True
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    assert coordinator.session["only_doors"] is False
    hass.states.async_set("binary_sensor.fenster_1", "off")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 1.5)
    hass.states.async_set("binary_sensor.fenster_2", "off")
    await hass.async_block_till_done()
    assert coordinator.stats["day"]["count"] == 1


async def test_passage_door_delays_heating(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Heizung wird beim Durchgehen nicht schon nach 1 Minute abgesenkt, sondern erst nach
    PASSAGE_MIN_SECONDS."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    hvac = async_mock_service(hass, "climate", "set_hvac_mode")
    _heating_setup(hass)
    await setup_room(
        hass, climate_entities=["climate.bad_bt"], passage_doors=["binary_sensor.fenster_1"]
    )
    await _open_window(hass, freezer)  # 2 Minuten offen
    assert not hvac
    await _tick(hass, freezer, 2)
    assert not hvac
    await _tick(hass, freezer, 1.5)
    assert [(c.data["entity_id"], c.data["hvac_mode"]) for c in hvac] == [("climate.bad_bt", "off")]


async def test_passage_doors_ignore_contacts_not_in_window_list(hass: HomeAssistant, berlin) -> None:
    entry = await setup_room(hass, passage_doors=["binary_sensor.fremd", "binary_sensor.fenster_2"])
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.passage_doors == ["binary_sensor.fenster_2"]


async def test_finished_notification_only_when_humidity_dropped(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """„Lüftung abgeschlossen“ nur, wenn der Feuchteunterschied spürbar gesunken ist - nicht
    für „2,0 → 2,0 g/m³ (2 % reduziert)“ nach kurzem Türöffnen."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    await setup_room(hass)

    def finished():
        return [c for c in calls if c.data.get("title", "").startswith("Lüftung abgeschlossen")]

    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 3)
    hass.states.async_set("sensor.innen_ah", 10.3)  # 6,5 -> 6,3 g/m³, nur 3 %
    hass.states.async_set("binary_sensor.fenster_1", "off")
    await hass.async_block_till_done()
    assert finished() == []

    await _tick(hass, freezer, 10)
    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 3)
    hass.states.async_set("sensor.innen_ah", 8.0)  # 6,3 -> 4,0 g/m³
    hass.states.async_set("binary_sensor.fenster_1", "off")
    await hass.async_block_till_done()
    assert len(finished()) == 1


async def test_passage_door_no_instant_warnings(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, berlin
) -> None:
    """Böen-Warnung nicht schon beim kurzen Rausgehen auf den Balkon, sondern erst, wenn die
    Durchgangstür länger als PASSAGE_MIN_SECONDS offen ist."""
    freezer.move_to("2026-12-05 10:00:00+01:00")
    calls = async_mock_service(hass, "notify", "mobile_app_test")
    hass.states.async_set("sensor.boeen", 70)
    await setup_room(
        hass, wind_gust_entity="sensor.boeen", passage_doors=["binary_sensor.fenster_1"]
    )
    hass.states.async_set("sensor.boeen", 70)

    def gusts():
        return [c for c in calls if c.data.get("title", "").startswith("Windböen")]

    hass.states.async_set("binary_sensor.fenster_1", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 2)
    assert gusts() == []
    await _tick(hass, freezer, 4)
    assert len(gusts()) == 1
