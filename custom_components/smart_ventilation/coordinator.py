from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import *
from . import notify_util
from .extras import RoomExtrasMixin
from .sensor_utils import (
    _absolute_humidity,
    _angle_diff,
    _dew_point,
    _float_state,
    _has_risk,
    _is_on,
    _is_raining,
    _num,
    _relative_humidity_at_surface,
    _relative_humidity_from_absolute,
    _wind_kmh,
)
from .heating import HeatingMixin
from .history import HistoryMixin, month_name
from .forecast_engine import ForecastWindow, build_forecast_windows, score_forecast_window
from .mold_engine import assess_mold_risk
from .decision_engine import (
    ventilation_utility_score,
    forecast_season_signal,
    robust_ach_update,
    robust_global_update,
    stale_adjusted_ach,
)
# adaptive_ventilation_score/context_bucket sind vorbereitete, eigenständig getestete Bausteine
# (siehe tests/test_decision_engine.py, tests/test_forecast_engine.py) für ein per-Kontext
# gebündeltes Lernmodell - hier noch nicht verdrahtet, DIESES Modul nutzt stattdessen
# ventilation_utility_score. Nicht versehentlich als Ersatz für Letzteres einsetzen: andere
# Gewichtung, andere Signatur.

_LOGGER = logging.getLogger(__name__)

def _duration_text(minutes):
    """"45 Minuten", "2 Stunden", "1 Stunde" - für Erinnerungen bei langem Lüften."""
    if minutes < 60:
        return f"{minutes:.0f} Minuten"
    hours = round(minutes / 60)
    return "1 Stunde" if hours == 1 else f"{hours} Stunden"


# " – ca. 12 Min." bzw. " (ca. 12 Min.)" in den selbst erzeugten Empfehlungstexten
_MINUTES_IN_TEXT = re.compile(r" – ca\. \d+ Min\.| \(ca\. \d+ Min\.\)")


class SmartVentilationCoordinator(RoomExtrasMixin, HistoryMixin, HeatingMixin):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.hass = hass
        self.entry = entry
        # Optionen überschreiben die Ersteinrichtung
        self.data = {**entry.data, **entry.options}
        self._remove_listener = None
        self._feedback_remove = None
        self._target_notified = False
        self._session_start_diff = None

        self.store = Store(
            hass, STORE_VERSION,
            f"{STORE_KEY}_{entry.entry_id}",
        )

        self.learned_ach = 8.0
        self.samples = 0
        self.models = {}
        self.ach_observations = []
        self.session = None

        self.recommendation = "Keine Lüftung erforderlich"
        self.recommended_minutes = 0
        self.recommended_mode = "Keine Lüftung"
        self.recommend_reason = ""
        self.block_reason = ""
        self.adaptive_score = 0
        self.adaptive_reason = "Noch keine Entscheidung"
        self.last_notification_key = None
        self.last_notification_at = None
        self._notification_guard = {}
        self._listeners = []
        self.stats = {}
        self._auto_season = None
        self._season_pending = None
        self._season_pending_since = None
        self.best_time = None
        self.best_info = {}
        self.best_reason = "Keine Wetter-Entität gewählt"
        self.forecast_windows = []
        self.ventilation_utility = 0
        self._forecast_checked = None
        self._action_remove = None
        self._snooze_until = None
        self._skip_date = None
        self._last_session_end = None
        self._humidity_active = False
        self._humidity_reasons_met = False
        self._night_low = None       # läuft gerade mit (innerhalb des Nachtfensters)
        self._last_night_low = None  # zuletzt abgeschlossene Nacht - fürs Vorheizen
        self._unavailable_since = {}
        self.cool_plan = None
        self.preheat_plan_text = None
        self._rain_soon = False
        self._forecast_season = None
        self._forecast_season_checked = False
        self._party_until = None
        self._mold_assessment_cache_key = None
        self._mold_assessment_cache = None
        self._mold_level_shown = None
        self._mold_lower_since = None
        self._thunder_unavailable_since = None
        self._thunder_fallback = False
        # Mehrere abgeleitete Werte (context_model, _sun_info/_sun_effect, wall_rh/wall_temperature/
        # indoor_rh/... - siehe _per_round()) werden pro Durchlauf von mehreren Sensor-Entities
        # bzw. mehreren Properties unabhängig voneinander gelesen - ohne Cache würden dieselben
        # hass.states.get-Abfragen dabei unnötig wiederholt. _notify_round zählt den Durchlauf
        # hoch - am Anfang von _update_recommendation() (nicht in _notify_listeners(), siehe
        # dort) sowie an jeder anderen Stelle, die Cache-relevante Werte wie self.models ändert,
        # ohne vorher _update_recommendation() aufzurufen (siehe Lernaktualisierung in
        # _finish_session()). Der erste Lesezugriff pro Runde berechnet neu, alle weiteren
        # bekommen den Cache - unproblematisch, da innerhalb der synchronen
        # Benachrichtigungsschleife kein await stattfindet und sich die zugrunde liegenden
        # Sensorwerte währenddessen nicht ändern können (gleiches Prinzip wie beim bereits
        # bestehenden mold_assessment-Cache).
        self._notify_round = 0
        self._round_cache = {}
        self._own_entity_cache = {}
        self._init_extras()
        self._init_history()

    # ------------------------------------------------------------------
    # Statistik
    # ------------------------------------------------------------------
    @staticmethod
    def _period_keys(now):
        iso = now.isocalendar()
        return {
            "day": now.strftime("%Y-%m-%d"),
            "week": f"{iso[0]}-W{iso[1]:02d}",
            "month": now.strftime("%Y-%m"),
            "total": "total",
        }

    @staticmethod
    def _empty_period(key):
        return {"key": key, "count": 0, "ok": 0, "short": 0, "seconds": 0.0}

    @staticmethod
    def _stored_float(value, default, minimum=None, maximum=None):
        """Liest gespeicherte Zahlen defensiv, ohne einen Neustart zu blockieren."""
        try:
            result = float(value)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(result):
            return default
        if minimum is not None and result < minimum:
            return default
        if maximum is not None and result > maximum:
            return default
        return result

    @staticmethod
    def _stored_int(value, default, minimum=None, maximum=None):
        """Liest gespeicherte Integer defensiv."""
        try:
            result = int(value)
        except (TypeError, ValueError):
            return default
        if minimum is not None and result < minimum:
            return default
        if maximum is not None and result > maximum:
            return default
        return result

    @staticmethod
    def _stored_datetime(value):
        """Parst gespeicherte Zeitstempel defensiv."""
        if not isinstance(value, str):
            return None
        try:
            return dt_util.parse_datetime(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _stored_observations(value):
        """Filtert beschädigte oder veraltete ACH-Beobachtungen."""
        if not isinstance(value, (list, tuple)):
            return []
        result = []
        for item in value:
            parsed = SmartVentilationCoordinator._stored_float(item, None, 0.2, 40)
            if parsed is not None:
                result.append(parsed)
        return result

    @classmethod
    def _stored_models(cls, value, fallback):
        """Bereinigt gelernte Buckets, damit beschädigte Daten keinen Neustart verhindern."""
        if not isinstance(value, dict):
            return {}
        result = {}
        for key, model in value.items():
            if not isinstance(key, str) or not isinstance(model, dict):
                continue
            samples = cls._stored_int(model.get("samples", 0), 0, 0)
            ach = cls._stored_float(model.get("ach", fallback), fallback, 0.2, 40)
            history = cls._stored_observations(model.get("history", []))
            clean = dict(model)
            clean["ach"] = ach
            clean["samples"] = samples
            clean["history"] = history
            if "last_observed_ach" in model:
                clean["last_observed_ach"] = cls._stored_float(
                    model.get("last_observed_ach"), ach, 0.2, 40
                )
            result[key] = clean
        return result

    @classmethod
    def _stored_stats(cls, value):
        """Normalisiert persistierte Statistik-Daten auf sichere Grundtypen."""
        if not isinstance(value, dict):
            return {}
        result = {}
        for period in ("day", "week", "month", "total"):
            source = value.get(period)
            if not isinstance(source, dict):
                continue
            clean = dict(source)
            clean["key"] = source.get("key")
            for field in ("count", "ok", "short"):
                clean[field] = cls._stored_int(source.get(field, 0), 0, 0)
            for field in ("seconds", "kwh", "need_minutes", "kwh_gespart"):
                clean[field] = cls._stored_float(source.get(field, 0.0), 0.0, 0)
            mold_days = source.get("mold_days", [])
            clean["mold_days"] = (
                [item for item in mold_days if isinstance(item, str)]
                if isinstance(mold_days, list) else []
            )
            result[period] = clean
        result["max_seconds"] = cls._stored_float(value.get("max_seconds", 0.0), 0.0, 0)
        return result

    def _roll_periods(self):
        """Setzt Tag/Woche/Monat zurück, wenn ein neuer Zeitraum begonnen hat."""
        changed = False
        for period, key in self._period_keys(dt_util.now()).items():
            if self.stats.get(period, {}).get("key") != key:
                if period == "month" and self.stats.get("month"):
                    self._archive_month(self.stats["month"])
                if period == "day" and self.stats.get("day"):
                    self._archive_day(self.stats["day"])
                self.stats[period] = self._empty_period(key)
                changed = True
        self.stats.setdefault("max_seconds", 0.0)
        return changed

    def period_stats(self, period):
        self._roll_periods()
        p = self.stats[period]
        count = p["count"]
        return {
            "count": count,
            "ok": p["ok"],
            "short": p["short"],
            "minutes": round(p["seconds"] / 60, 1),
            "avg_minutes": round(p["seconds"] / count / 60, 1) if count else 0.0,
            "kwh": round(p.get("kwh", 0.0), 2),
            "need_hours": round(p.get("need_minutes", 0.0) / 60, 1),
            "cost": round(p.get("kwh", 0.0) * self.energy_price, 2),
            "kwh_gespart": round(p.get("kwh_gespart", 0.0), 2),
            "kosten_gespart": round(p.get("kwh_gespart", 0.0) * self.energy_price, 2),
        }

    @property
    def energy_price(self):
        return self._stored_float(
            self.data.get(CONF_ENERGY_PRICE, DEFAULT_ENERGY_PRICE),
            DEFAULT_ENERGY_PRICE, 0.0, 100.0,
        )

    @property
    def ventilated_today(self):
        self._roll_periods()
        return self.stats["day"]["ok"] > 0

    @property
    def remaining_minutes(self):
        """Dynamisch geschätzte verbleibende Lüftungsdauer für die laufende Sitzung."""
        if not self.session:
            return 0
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
        if indoor is None or outdoor is None:
            return self.recommended_minutes
        diff = indoor - outdoor
        if diff <= DEFAULT_TARGET_DIFF:
            return 0
        wind, angle, temp_diff = self._context()
        ach, _ = self._model_ach(wind, angle, temp_diff, bool(self.session.get("cross")))
        ratio = DEFAULT_TARGET_DIFF / max(diff, DEFAULT_TARGET_DIFF + 0.01)
        remaining = max(1.0, self._minutes_for_ratio(ach, ratio))
        return round(min(60.0, remaining))

    @property
    def max_duration_minutes(self):
        return round(self.stats.get("max_seconds", 0.0) / 60, 1)

    @property
    def current_duration_seconds(self):
        if not self.session:
            return 0
        return int((dt_util.now() - self.session["started"]).total_seconds())

    # ------------------------------------------------------------------
    # Fenster
    # ------------------------------------------------------------------
    @property
    def windows(self):
        """Ein oder mehrere Fensterkontakte (ältere Einträge: einzelner String)."""
        value = self.data.get(CONF_WINDOW)
        if isinstance(value, str):
            return [value] if value else []
        return [w for w in (value or []) if w]

    def open_windows(self):
        return [w for w in self.windows if _is_on(self.hass, w)]

    @property
    def passage_doors(self):
        """Kontakte, die eher Durchgangstüren als Lüftungsfenster sind (z. B. Balkontür)."""
        value = self.data.get(CONF_PASSAGE_DOORS) or []
        if isinstance(value, str):
            value = [value]
        return [d for d in value if d in self.windows]

    def _only_passage_doors_open(self):
        doors = set(self.passage_doors)
        open_now = self.open_windows()
        return bool(doors) and bool(open_now) and all(w in doors for w in open_now)

    def session_min_seconds(self, session=None, default=30):
        """Mindestdauer, ab der eine Öffnung zählt: bei reinem Durchgehen (nur Durchgangstüren
        offen) PASSAGE_MIN_SECONDS, sonst `default`."""
        session = self.session if session is None else session
        if session and session.get("only_doors"):
            return max(default, PASSAGE_MIN_SECONDS)
        return default

    def _windows_status(self):
        """Status je einzelnem Fenster (für die Karte, statt nur der zusammengefassten Anzahl) -
        nur bei mehr als einem Fensterkontakt interessant, deshalb bei genau einem leer."""
        if len(self.windows) < 2:
            return []
        return [
            {"name": self._friendly_name(w), "offen": _is_on(self.hass, w)}
            for w in self.windows
        ]

    @property
    def climates(self):
        return [c for c in (self.data.get(CONF_CLIMATES) or []) if c]

    def _serialize_session(self):
        if not self.session:
            return None
        data = dict(self.session)
        data["started"] = self.session["started"].isoformat()
        return data

    async def async_reset_learning(self):
        """Lerndaten verwerfen (z. B. nach Umbau oder falschen Messungen)."""
        self.learned_ach = 8.0
        self.samples = 0
        self.models = {}
        self.ach_observations = []
        await self._save()
        self._update_recommendation()
        self._notify_listeners()

    @callback
    def async_add_listener(self, update_callback):
        self._listeners.append(update_callback)

        @callback
        def remove():
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)
        return remove

    @callback
    def _notify_listeners(self):
        # _notify_round selbst wird NICHT hier erhöht, sondern am Anfang von
        # _update_recommendation() (siehe dort) - sonst würde der direkt davor frisch berechnete
        # context_model/_sun_effect-Cache hier sofort wieder ungültig, und jede Sensor-Entity
        # müsste in dieser Schleife erneut rechnen statt den gemeinsamen Wert zu nutzen. Pfade,
        # die ohne vorheriges _update_recommendation() etwas Cache-Relevantes ändern (siehe
        # Lernaktualisierung in _finish_session()), erhöhen die Runde selbst, direkt an der
        # Änderungsstelle.
        for update_callback in list(self._listeners):
            update_callback()

    def _per_round(self, key, compute):
        """Ergebnis von `compute` für den aktuellen Durchlauf (siehe _notify_round)
        zwischenspeichern - mehrere unabhängige Properties/Sensor-Entities lesen denselben
        abgeleiteten Wert sonst pro Durchlauf mehrfach neu (gleiches Prinzip wie der schon
        länger bestehende mold_assessment-Cache)."""
        cached = self._round_cache.get(key)
        if cached is not None and cached[0] == self._notify_round:
            return cached[1]
        value = compute()
        self._round_cache[key] = (self._notify_round, value)
        return value

    async def async_setup(self):
        stored = await self.store.async_load() or {}
        if not isinstance(stored, dict):
            stored = {}

        self.learned_ach = self._stored_float(stored.get("learned_ach", 8.0), 8.0, 0.2, 40)
        self.samples = self._stored_int(stored.get("samples", 0), 0, 0)
        self.models = self._stored_models(stored.get("models", {}), self.learned_ach)
        self.ach_observations = self._stored_observations(stored.get("ach_observations", []))
        self.stats = self._stored_stats(stored.get("stats", {}))
        self._notification_guard = notify_util.load_notification_guard(stored.get("notification_guard", {}))
        self._roll_periods()

        if stored.get("skip_date"):
            try:
                self._skip_date = datetime.fromisoformat(stored["skip_date"]).date()
            except (TypeError, ValueError):
                self._skip_date = None
        if stored.get("last_session_end"):
            self._last_session_end = self._stored_datetime(stored["last_session_end"])
        if stored.get("party_until"):
            self._party_until = self._stored_datetime(stored["party_until"])
        if stored.get("snooze_until"):
            # Ohne das würde ein Neustart während der "In 30 Min. erinnern"-Frist die bewusst
            # gewählte Pause verwerfen und sofort wieder eine Erinnerung senden.
            self._snooze_until = self._stored_datetime(stored["snooze_until"])
        self._last_night_low = self._stored_float(
            stored.get("last_night_low"), None, -50, 60
        )
        self._extras_load(stored)
        self._history_load(stored)

        # Laufende Lüftung aus der Zeit vor dem Neustart übernehmen
        saved = stored.get("session")
        if isinstance(saved, dict) and saved.get("started"):
            started = self._stored_datetime(saved["started"])
            if started is not None:
                self.session = {**saved, "started": started, "restored": True}
                self._target_notified = bool(saved.get("notified"))

        entities = [
            *self.windows,
            self.data[CONF_INDOOR_HUMIDITY],
            self.data[CONF_OUTDOOR_HUMIDITY],
            self.data[CONF_INDOOR_TEMP],
            self.data[CONF_OUTDOOR_TEMP],
            self.data[CONF_WIND_SPEED],
            self.data[CONF_WIND_DIRECTION],
            self.data[CONF_RAIN],
        ]
        if self.data.get(CONF_WEATHER):
            entities.append(self.data[CONF_WEATHER])
        if self.data.get(CONF_USE_SUN, True):
            entities.append(self.data.get(CONF_SUN_ENTITY, DEFAULT_SUN_ENTITY))
        if self.data.get(CONF_CO2):
            entities.append(self.data[CONF_CO2])
        if self.data.get(CONF_THUNDERSTORM):
            entities.append(self.data[CONF_THUNDERSTORM])
        entities.extend(self.persons)
        entities.extend(self._extras_entities())

        self._remove_listener = async_track_state_change_event(
            self.hass, entities, self._state_changed
        )
        # Reihenfolge laut HA-API: (hass, action, interval)
        self._feedback_remove = async_track_time_interval(
            self.hass, self._feedback_tick, timedelta(seconds=30)
        )
        self._action_remove = self.hass.bus.async_listen(
            "mobile_app_notification_action", self._handle_action
        )
        if self.session:
            await self._resume_session()
        self._update_recommendation()
        if self.data.get(CONF_WEATHER):
            self.hass.async_create_task(self._update_forecast())

    async def _save(self):
        await self.store.async_save({
            "learned_ach": self.learned_ach,
            "samples": self.samples,
            "models": self.models,
            "ach_observations": self.ach_observations,
            "stats": self.stats,
            "session": self._serialize_session(),
            "skip_date": self._skip_date.isoformat() if self._skip_date else None,
            "last_session_end": self._last_session_end.isoformat() if self._last_session_end else None,
            "party_until": self._party_until.isoformat() if self._party_until else None,
            "snooze_until": self._snooze_until.isoformat() if self._snooze_until else None,
            "notification_guard": self._notification_guard,
            "last_night_low": self._last_night_low,
            **self._extras_store(),
            **self._history_store(),
        })

    def async_unload(self):
        if self._remove_listener:
            self._remove_listener()
            self._remove_listener = None
        if self._feedback_remove:
            self._feedback_remove()
            self._feedback_remove = None
        if self._action_remove:
            self._action_remove()
            self._action_remove = None
        self._clear_issues()

    async def _resume_session(self):
        """Nach Neustart: Fenster noch offen -> weiterlaufen; sicher zu -> abschließen."""
        states = [self.hass.states.get(w) for w in self.windows]
        if any(st is not None and st.state in ON_STATES for st in states):
            return
        known = [st for st in states if st is not None and st.state in OFF_STATES]
        if states and len(known) == len(states):
            ended = max(st.last_changed for st in known)
            await self._finish_session(ended=ended)
        # sonst: Fensterzustand noch unbekannt -> das nächste Ereignis entscheidet

    @callback
    def _handle_action(self, event):
        """Buttons aus der Push-Nachricht."""
        action = event.data.get("action", "")
        if action == f"{ACTION_SNOOZE}{self.entry.entry_id}":
            self._snooze_until = dt_util.now() + timedelta(minutes=SNOOZE_MINUTES)
            self.hass.async_create_task(self._save())
        elif action == f"{ACTION_SKIP}{self.entry.entry_id}":
            self._skip_date = dt_util.now().date()
            self.hass.async_create_task(self._save())

    async def async_snooze(self):
        """Erinnerung für SNOOZE_MINUTES aussetzen - gleiche Wirkung wie der Button in der
        Push-Nachricht, aber auch als eigene Button-Entität nutzbar (z. B. von der Karte aus)."""
        self._snooze_until = dt_util.now() + timedelta(minutes=SNOOZE_MINUTES)
        await self._save()
        self._update_recommendation()
        self._notify_listeners()

    async def async_skip_today(self):
        """Heute keine weiteren Erinnerungen mehr - siehe async_snooze()."""
        self._skip_date = dt_util.now().date()
        await self._save()
        self._update_recommendation()
        self._notify_listeners()

    @property
    def party_active(self) -> bool:
        """An, während der Party-Modus läuft (schaltet sich nach PARTY_MODE_HOURS von selbst ab)."""
        return self._party_until is not None and dt_util.now() < self._party_until

    async def async_toggle_party_mode(self):
        """Party-Modus: für ein paar Stunden aggressiver lüften (niedrigeres Tagesziel, kürzere
        Erinnerungsabstände) - z. B. wenn viele Leute zu Besuch sind und mehr Feuchte/CO₂
        anfällt als sonst. Erneutes Drücken beendet ihn vorzeitig; sonst schaltet er sich nach
        PARTY_MODE_HOURS automatisch wieder ab."""
        self._party_until = (
            None if self.party_active else dt_util.now() + timedelta(hours=PARTY_MODE_HOURS)
        )
        await self._save()
        self._update_recommendation()
        self._notify_listeners()

    @callback
    def _state_changed(self, event):
        entity_id = event.data["entity_id"]
        new_state = event.data.get("new_state")

        if entity_id in self.persons and new_state is not None:
            old_state = event.data.get("old_state")
            if new_state.state == "home" and (old_state is None or old_state.state != "home"):
                self.hass.async_create_task(self._welcome_home(entity_id))
            elif new_state.state != "home" and old_state is not None and old_state.state == "home":
                self.hass.async_create_task(self._left_with_window_open())

        if entity_id == self.data.get(CONF_SHOWER) and new_state is not None:
            self._shower_sensor_changed(event.data.get("old_state"), new_state)

        if entity_id in self.windows and new_state is not None:
            old_state = event.data.get("old_state")
            # Attribut-Änderungen (z. B. Batterie) ändern nichts an der Lüftung
            if old_state is None or old_state.state != new_state.state:
                open_now = self.open_windows()
                if open_now and not self.session:
                    self._start_session()
                elif not open_now and self.session and new_state.state in OFF_STATES:
                    # Lüftung endet erst, wenn ALLE Fenster zu sind. Die zu schließende Session wird
                    # HIER (synchron) festgehalten und in den Task gereicht: würde stattdessen die
                    # Coroutine erst später self.session neu auslesen, könnte ein schnelles
                    # Wieder-Öffnen zwischen Planen und Ausführen des Tasks (_start_session läuft
                    # synchron dazwischen) eine bereits neu gestartete Session kappen, statt die
                    # ursprüngliche abzuschließen.
                    self.hass.async_create_task(self._finish_session(session=self.session))
                if (
                    self.session and self.session.get("only_doors")
                    and not self._only_passage_doors_open() and open_now
                ):
                    self.session["only_doors"] = False
                    self.hass.async_create_task(self._save())
                if self.session and len(open_now) >= 2 and not self.session.get("cross"):
                    self.session["cross"] = True
                    self.hass.async_create_task(self._save())

        self._update_recommendation()
        self._notify_listeners()

    def _context(self):
        wind = _wind_kmh(self.hass, self.data[CONF_WIND_SPEED])
        wind_dir = _float_state(self.hass, self.data[CONF_WIND_DIRECTION])
        indoor_t = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        outdoor_t = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])

        angle = None
        if wind_dir is not None:
            source_dir = (
                wind_dir
                if self.data.get(CONF_WIND_IS_FROM, True)
                else (wind_dir + 180) % 360
            )
            angle = _angle_diff(
                float(self.data[CONF_WINDOW_DIRECTION]), source_dir
            )

        temp_diff = (
            abs(indoor_t - outdoor_t)
            if indoor_t is not None and outdoor_t is not None
            else None
        )

        return wind, angle, temp_diff

    def _forecast_wind_factor(self, item):
        """0..1 – wie günstig die Windrichtung einer Vorhersage-Stunde fürs Fenster steht.

        Manche Wetter-Integrationen liefern pro Stunde eine Windrichtung (wind_bearing). Steht der
        Wind ungünstig (bläst vom Fenster weg), bringt auch viel Windgeschwindigkeit keinen
        zusätzlichen Luftwechsel - andersherum hilft günstiger Wind besonders. Ohne Richtungsangabe
        in der Vorhersage (nicht jede Integration liefert das) bleibt es wie bisher beim reinen
        Geschwindigkeits-Bonus (Faktor 1)."""
        bearing = _num(item.get("wind_bearing"))
        if bearing is None:
            return 1.0
        source_dir = (
            bearing if self.data.get(CONF_WIND_IS_FROM, True) else (bearing + 180) % 360
        )
        angle = _angle_diff(float(self.data[CONF_WINDOW_DIRECTION]), source_dir)
        return max(0.0, 1 - angle / 180)

    def _bucket(self, wind, angle, temp_diff, cross=False):
        if wind is None:
            wb = "unknown"
        elif wind < 5:
            wb = "0-5"
        elif wind < 15:
            wb = "5-15"
        elif wind < 30:
            wb = "15-30"
        else:
            wb = "30+"

        if angle is None:
            ab = "unknown"
        elif angle <= 30:
            ab = "0-30"
        elif angle <= 60:
            ab = "30-60"
        else:
            ab = "60+"

        if temp_diff is None:
            tb = "unknown"
        elif temp_diff < 5:
            tb = "0-5"
        elif temp_diff < 10:
            tb = "5-10"
        else:
            tb = "10+"

        key = f"wind:{wb}|angle:{ab}|temp:{tb}"
        # Querlüften getrennt lernen – bisherige Modelle bleiben gültig
        return f"{key}|cross" if cross else key

    def _model_ach(self, wind, angle, temp_diff, cross=False):
        """Geschätzter Luftwechsel pro Stunde für die aktuellen Bedingungen.

        Gibt es für genau diese Wind-/Winkel-/Temperatur-Kombination (siehe _bucket()) schon
        mindestens BUCKET_TRUST_SAMPLES gelernte Sitzungen, wird deren beobachteter Wert direkt übernommen - der
        steckt bereits drin, wie stark Wind und Winkel bei GENAU dieser Kombination tatsächlich
        wirken. Der generische Wind-/Winkel-Bonus unten darf dann NICHT zusätzlich angewendet
        werden, sonst würde derselbe Effekt doppelt gezählt - und das umso stärker, je mehr die
        Buckets über die Zeit tatsächlich "lernen" (siehe CHANGELOG 2.8.4: das führte dazu, dass
        gut gelernte, windgünstige Kombinationen mit der Zeit systematisch zu kurze
        Lüftungsempfehlungen bekamen). Der Bonus gilt deshalb nur als Schätzung für Buckets, zu
        denen noch keine ausreichende eigene Erfahrung vorliegt (Rückgriff auf den globalen
        Schnitt `learned_ach`).
        """
        key = self._bucket(wind, angle, temp_diff, cross)
        model = self.models.get(key)
        legacy_key = key.split("|ctx:", 1)[0]
        if model is None:
            model = self.models.get(legacy_key)
        if model and model.get("samples", 0) >= BUCKET_TRUST_SAMPLES:
            return max(0.5, stale_adjusted_ach(model, self.learned_ach, stale_days=LEARNING_STALE_DAYS)), key

        ach = self.learned_ach
        if wind is not None:
            ach *= 1 + min(wind / 60, 0.5)
            if angle is not None:
                if angle <= 30:
                    ach *= 1.25
                elif angle <= 60:
                    ach *= 1.10
                else:
                    ach *= 0.9
        return max(0.5, ach), key

    @staticmethod
    def _minutes_for_ratio(ach, ratio):
        """Minuten, um bei gegebenem Luftwechsel `ach` [1/h] ein Verhältnis `ratio` (Zielabstand
        zu aktuellem Abstand, z. B. Feuchte-, Temperatur- oder CO₂-Differenz) zu erreichen.

        Herleitung aus dem exponentiellen Abklingen einer Konzentrations-/Temperaturdifferenz bei
        konstantem Luftwechsel: diff(t) = diff(0) * e^(-ach/60 * t) -> nach t minuten umgestellt.
        Dieselbe Formel wird für Feuchte-, CO₂-, Kühl- und Vorheiz-Minuten gebraucht - hier
        gebündelt, damit sie nicht an mehreren Stellen leicht abweichend gepflegt wird.
        """
        return -60 / ach * math.log(ratio)

    def _start_session(self):
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
        diff = (indoor - outdoor) if indoor is not None and outdoor is not None else None

        wind, angle, temp_diff = self._context()

        # Jede Öffnung wird gezählt; gelernt wird nur, wenn innen feuchter war als außen
        self.session = {
            "started": dt_util.now(),
            "initial_diff": diff,
            "initial_indoor": indoor,
            "initial_co2": self.co2,
            "dT": self._signed_temp_diff(),
            "wind": wind,
            "angle": angle,
            "temp_diff": temp_diff,
            "target_reached": False,
            "cross": len(self.open_windows()) >= 2,
            # Nur Durchgangstüren offen (z. B. Balkontür) - wird False, sobald ein echtes
            # Fenster dazukommt. Steuert die längere Mindestdauer, siehe session_min_seconds().
            "only_doors": self._only_passage_doors_open(),
            "notified": False,
            "cool_warned": False,
            "overtime_warned": False,
            "heating": None,
            "cooling": self.cooling_minutes() > 0 and (diff is None or diff <= DEFAULT_TARGET_DIFF),
            "preheat": self.preheat_minutes() > 0 and (diff is None or diff <= DEFAULT_TARGET_DIFF),
            # Nach dem Duschen verdunstet noch Restfeuchte von Wänden/Spiegel/Boden weiter, auch
            # bei offenem Fenster - der gemessene Feuchteabfall wäre dann NICHT allein durch den
            # Luftaustausch erklärt, sondern durch die anhaltende Verdunstung gebremst. Ein daraus
            # gelernter Luftwechsel würde systematisch zu niedrig ausfallen. Deshalb hier merken
            # und in _finish_session() vom Lernen ausnehmen (die Lüftung selbst läuft normal weiter).
            "after_shower": self.after_shower,
            "learning_blocked": False,
            "trace": [[0, indoor, _float_state(self.hass, self.data[CONF_INDOOR_TEMP])]],
        }
        self._reset_warm_warned()
        self._session_start_diff = diff
        self._target_notified = False
        self.hass.async_create_task(self._save())

    def _target_reached_now(self):
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
        if indoor is None or outdoor is None:
            return False, None
        current_diff = indoor - outdoor
        session = self.session or {}
        if session and self.current_duration_seconds < TARGET_MIN_SECONDS:
            return False, current_diff

        target_abs = float(self.data.get(CONF_TARGET_ABS, DEFAULT_TARGET_ABS))
        start_indoor = session.get("initial_indoor")
        start_diff = session.get("initial_diff")

        # 1) Feuchteunterschied fast ausgeglichen
        if current_diff <= DEFAULT_TARGET_DIFF:
            return True, current_diff
        # 2) Tagesziel unterschritten – aber nur, wenn es beim Öffnen noch darüber lag
        if indoor <= target_abs and (start_indoor is None or start_indoor > target_abs):
            return True, current_diff
        # 3) Großteil des Unterschieds abgebaut (wichtig im Winter, wo außen sehr trocken ist)
        if start_diff and start_diff > 0 and current_diff <= start_diff * (1 - TARGET_PROGRESS):
            return True, current_diff
        # 4) Zum Kühlen gelüftet und Wohlfühltemperatur erreicht
        if session.get("cooling"):
            temp = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
            if temp is not None and temp <= self.comfort_temp:
                return True, current_diff
        # 4b) Zum Vorheizen gelüftet und Vorheiz-Schwelle erreicht
        if session.get("preheat"):
            temp = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
            if temp is not None and temp >= self.preheat_temp:
                return True, current_diff
        # 5) Lüftung wegen CO₂ gestartet und Luft wieder gut
        co2 = self.co2
        start_co2 = session.get("initial_co2")
        if (
            start_co2 is not None and start_co2 >= CO2_ELEVATED
            and (start_diff is None or start_diff <= DEFAULT_TARGET_DIFF)
            and co2 is not None and co2 <= CO2_TARGET
        ):
            return True, current_diff
        return False, current_diff

    async def _feedback_tick(self, _now=None):
        try:
            await self._feedback_tick_inner()
        finally:
            # Immer zuletzt, egal an welcher Stelle oben zurückgesprungen wird –
            # sonst zeigt die Karte einen veralteten Stand (z. B. Heizung noch nicht als
            # abgesenkt), bis die nächste Runde in 30 s läuft.
            self._notify_listeners()

    async def _feedback_tick_inner(self, _now=None):
        self._check_sensor_health()
        if self._track_night_low(dt_util.now()):
            await self._save()
        if self._roll_periods():
            await self._save()
        if self._forecast_due():
            await self._update_forecast()
        # Zusatzsteuerungen (z. B. Entfeuchter/Rollo) benötigen die aktuelle Empfehlung und
        # Blockierungsgründe. Daher zuerst neu berechnen und nicht den Zustand des vorherigen
        # 30-s-Ticks verwenden.
        self._update_recommendation()
        await self._extras_tick()
        await self._history_tick(dt_util.now())
        self._update_recommendation()
        if not self.session:
            return
        learning_indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        learning_outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
        if learning_indoor is None or learning_outdoor is None:
            # Eine Unterbrechung der Feuchtemessung macht den späteren ACH-Wert unbrauchbar:
            # der aktuelle Endwert würde dann eine unbekannte Messlücke als Luftwechsel
            # interpretieren. Die Session darf weiterlaufen, aber sie darf daraus nicht lernen.
            self.session["learning_blocked"] = True

        if self._sensor_unavailable(self.data.get(CONF_RAIN)) or self._sensor_unavailable(self.data.get(CONF_THUNDERSTORM)):
            # Auch ein temporär ausgefallenes Safety-Signal darf keine Lernprobe erzeugen.
            self.session["learning_blocked"] = True

        if _is_raining(self.hass, self.data[CONF_RAIN]):
            # Für _finish_session() merken: hat es IRGENDWANN während der Sitzung geregnet (nicht
            # nur exakt im Moment des Fensterschließens), soll daraus nichts gelernt werden - Regen
            # verfälscht den gemessenen Feuchteabfall unabhängig davon, wann genau er auftrat.
            self.session["rained"] = True
        if not self.open_windows():
            return

        await self._check_heating()
        await self._check_warnings()

        reached, current_diff = self._target_reached_now()
        if not reached:
            return
        self.session["target_reached"] = True

        if self._target_notified:
            return
        self._target_notified = True
        self.session["notified"] = True
        await self._save()

        minutes = max(1, round(self.current_duration_seconds / 60))
        await self._send(
            f"Lüften fertig: {self.data[CONF_NAME]}",
            (
                f"Das Lüftungsziel ist erreicht. "
                f"Feuchteunterschied nur noch {current_diff:.1f} g/m³. "
                f"Gelüftet seit ca. {minutes} Minuten. Fenster kann zu."
            ),
            f"smart_ventilation_{self.entry.entry_id}",
            category=CAT_FINISHED,
        )

    # ------------------------------------------------------------------
    # Reparatur-Hinweise bei ausgefallenen Sensoren
    # ------------------------------------------------------------------
    def _required_sensors(self):
        sensors = {
            self.data[CONF_INDOOR_HUMIDITY]: "Absolute Feuchte innen",
            self.data[CONF_OUTDOOR_HUMIDITY]: "Absolute Feuchte außen",
            self.data[CONF_INDOOR_TEMP]: "Temperatur innen",
            self.data[CONF_OUTDOOR_TEMP]: "Temperatur außen",
            **{w: "Fensterkontakt" for w in self.windows},
        }
        # Regen/Gewitter sind harte Sicherheitsgates. Wenn sie konfiguriert sind,
        # müssen sie für eine automatische Empfehlung ebenfalls verfügbar sein.
        if self.data.get(CONF_RAIN):
            sensors[self.data[CONF_RAIN]] = "Regensensor"
        if self.data.get(CONF_THUNDERSTORM):
            sensors[self.data[CONF_THUNDERSTORM]] = "Gewittersensor"
        return sensors

    def _sensor_unavailable(self, entity_id):
        """True bei fehlender/ungültiger HA-Entität für ein Sicherheits-Gate."""
        if not entity_id:
            return False
        state = self.hass.states.get(entity_id)
        return state is None or state.state in ("unknown", "unavailable", "")

    def _track_thunderstorm_availability(self):
        """Merkt sich, seit wann der Gewittersensor fehlt - unabhängig davon, ob gerade
        Lüftungsbedarf besteht, damit die Karenzzeit ab dem echten Ausfall zählt."""
        if self._sensor_unavailable(self.data.get(CONF_THUNDERSTORM)):
            if self._thunder_unavailable_since is None:
                self._thunder_unavailable_since = dt_util.now()
        else:
            self._thunder_unavailable_since = None

    def _thunderstorm_fallback_allowed(self):
        """True, wenn der Gewittersensor schon länger als die Karenzzeit fehlt und ein
        Regensensor als Ersatz-Sicherheitssignal konfiguriert ist (und verfügbar - das prüft
        _update_recommendation() vorher). Ohne Regensensor bleibt es bei der harten Sperre."""
        if not self.data.get(CONF_RAIN) or self._thunder_unavailable_since is None:
            return False
        grace = timedelta(minutes=THUNDERSTORM_UNAVAILABLE_GRACE_MINUTES)
        return dt_util.now() - self._thunder_unavailable_since >= grace

    def _issue_id(self, entity_id):
        return f"unavailable_{self.entry.entry_id}_{entity_id.replace('.', '_')}"

    def _check_sensor_health(self):
        now = dt_util.now()
        for entity_id, role in self._required_sensors().items():
            state = self.hass.states.get(entity_id)
            broken = state is None or state.state in ("unavailable", "unknown")
            issue_id = self._issue_id(entity_id)
            if not broken:
                if self._unavailable_since.pop(entity_id, None) is not None:
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            since = self._unavailable_since.setdefault(entity_id, now)
            if (now - since).total_seconds() >= ISSUE_AFTER_MINUTES * 60:
                ir.async_create_issue(
                    self.hass, DOMAIN, issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="sensor_unavailable",
                    translation_placeholders={
                        "room": str(self.data.get(CONF_NAME)),
                        "role": role,
                        "entity": entity_id,
                        "minutes": str(ISSUE_AFTER_MINUTES),
                    },
                )

        self._check_optional_entities(now)
        self._check_own_rh_sources()

    def _optional_entities(self):
        """Optionale Geräte, die die Integration steuert. Fehlen sie, läuft die Empfehlung weiter,
        aber die Funktion (Heizung absenken, Entfeuchter) fällt still aus - live beobachtet, als
        die Better-Thermostat-Entitäten entfernt wurden und die Absenkung tagelang ins Leere lief."""
        entities = {c: "Thermostat (Heizung bei offenem Fenster absenken)" for c in self.climates}
        if self.data.get(CONF_DEHUMIDIFIER):
            entities[self.data[CONF_DEHUMIDIFIER]] = "Luftentfeuchter"
        return entities

    def _check_optional_entities(self, now):
        for entity_id, role in self._optional_entities().items():
            state = self.hass.states.get(entity_id)
            broken = state is None or state.state in ("unavailable", "unknown")
            issue_id = self._issue_id(entity_id)
            if not broken:
                if self._unavailable_since.pop(entity_id, None) is not None:
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            since = self._unavailable_since.setdefault(entity_id, now)
            if (now - since).total_seconds() >= ISSUE_AFTER_MINUTES * 60:
                ir.async_create_issue(
                    self.hass, DOMAIN, issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="optional_entity_unavailable",
                    translation_placeholders={
                        "room": str(self.data.get(CONF_NAME)),
                        "role": role,
                        "entity": entity_id,
                        "minutes": str(ISSUE_AFTER_MINUTES),
                    },
                )

    def _own_rh_issue_id(self, key):
        return f"own_sensor_{self.entry.entry_id}_{key}"

    def _check_own_rh_sources(self):
        for key, role in ((CONF_INDOOR_RH, "Relative Feuchte innen"), (CONF_OUTDOOR_RH, "Relative Feuchte außen")):
            entity_id = self.data.get(key)
            issue_id = self._own_rh_issue_id(key)
            if not self._is_own_entity(entity_id):
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="own_sensor_selected",
                translation_placeholders={
                    "room": str(self.data.get(CONF_NAME)),
                    "role": role,
                    "entity": entity_id,
                },
            )

    def _clear_issues(self):
        for entity_id in (*self._required_sensors(), *self._optional_entities()):
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(entity_id))
        for key in (CONF_INDOOR_RH, CONF_OUTDOOR_RH):
            ir.async_delete_issue(self.hass, DOMAIN, self._own_rh_issue_id(key))

    # ------------------------------------------------------------------
    # Warnungen während des Lüftens
    # ------------------------------------------------------------------
    @property
    def cooling_down(self):
        """Fenster offen und Raum unter der Auskühl-Grenze."""
        if not self.session or not self.open_windows():
            return False
        limit = float(self.data.get(CONF_COOL_LIMIT, DEFAULT_COOL_LIMIT) or 0)
        temp = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        return limit > 0 and temp is not None and temp < limit

    async def _send_warning_once(self, key, title, message, *, notification_key=None):
        """Letzter, bei allen Warnungen identischer Teil des 'einmalig pro Sitzung warnen'-
        Musters in _check_warnings(): merkt sich, dass gewarnt wurde, verschickt die
        Nachricht und speichert. Die eigentliche Bedingungsprüfung (wann gewarnt werden soll)
        bleibt bewusst am jeweiligen Aufrufort, da sie sich pro Warnung unterscheidet."""
        tag = f"smart_ventilation_{self.entry.entry_id}_warn"
        self.session[key] = True
        await self._send(title, message, tag, category=CAT_WARNING, notification_key=notification_key)
        await self._save()

    async def _check_warnings(self):
        name = self.data[CONF_NAME]
        # Nur Durchgangstür kurz offen (z. B. auf den Balkon gehen): noch nicht warnen.
        if self.current_duration_seconds < self.session_min_seconds(default=0):
            return

        # Fenster wurde geöffnet, obwohl die Außenluft gerade nicht trockener ist als die
        # Raumluft (siehe _update_recommendation: "Raumluft feucht – Außenluft aktuell nicht
        # trockener") - Lüften bringt in diesem Fall eher zusätzliche Feuchte rein, statt welche
        # loszuwerden. Einmalig pro Sitzung darauf hinweisen, damit das Fenster nicht versehentlich
        # zu lange offen bleibt.
        if not self.session.get("humid_outdoor_warned"):
            indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
            outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
            if (
                indoor is not None and outdoor is not None
                and (indoor - outdoor) <= START_DIFF
                and self._humidity_reasons_met
            ):
                await self._send_warning_once(
                    "humid_outdoor_warned",
                    f"Außenluft nicht trockener: {name}",
                    (
                        "Die Luft draußen ist gerade nicht trockener als drinnen – Lüften bringt "
                        "hier eher zusätzliche Feuchte rein, statt welche loszuwerden. Am besten "
                        "das Fenster wieder schließen."
                    ),
                )

        # Windböen-Vorhersage: Kippfenster können bei starken Böen beschädigt werden oder
        # aufschlagen - einmalig pro Sitzung warnen, sobald die Vorhersage die Schwelle
        # überschreitet, statt es dem Zufall zu überlassen.
        if not self.session.get("gust_warned"):
            gust = _float_state(self.hass, self.data.get(CONF_WIND_GUST))
            if gust is not None and gust >= WIND_GUST_WARN_KMH:
                await self._send_warning_once(
                    "gust_warned",
                    f"Windböen erwartet: {name}",
                    f"Bis zu {gust:.0f} km/h laut Vorhersage – Fenster besser sichern oder schließen.",
                )

        # Frost heute Nacht: offenes Fenster nicht vergessen, sonst frieren Rohre/Pflanzen am
        # Fensterbrett - einmalig pro Sitzung.
        if not self.session.get("frost_warned") and _has_risk(self.hass, self.data.get(CONF_FROST)):
            await self._send_warning_once(
                "frost_warned",
                f"Frost erwartet: {name}",
                "Heute Nacht ist Frost angesagt – Fenster nicht offen vergessen.",
            )

        if self.cooling_down and not self.session.get("cool_warned"):
            temp = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
            await self._send_warning_once(
                "cool_warned",
                f"Raum kühlt aus: {name}",
                f"Nur noch {temp:.1f} °C bei offenem Fenster – bitte schließen.",
            )

        if self.season == SEASON_WINTER:
            await self._check_winter_overtime(name)

    async def _check_winter_overtime(self, name):
        """Fenster im Winter weit über die Stoßlüftzeit hinaus offen: erst nach Stoßlüftzeit
        + 5 Minuten warnen, danach nach 1, 2 und 4 Stunden erneut. Fenster blieben trotz der
        einen Warnung teils über 30 Stunden offen. Zusätzlich eine lokale HA-Benachrichtigung,
        die auch ohne Internet (Push/Alexa) ankommt und beim Schließen wieder verschwindet."""
        limit = self._winter_max_minutes()
        minutes = self.current_duration_seconds / 60
        stages = [limit + WINTER_OVERTIME_MINUTES] + [
            m for m in WINTER_OVERTIME_REPEAT_MINUTES if m > limit + WINTER_OVERTIME_MINUTES
        ]
        # Alte Sitzungen (vor dieser Version gespeichert) kennen nur "overtime_warned".
        done = self.session.get("overtime_stage", 1 if self.session.get("overtime_warned") else 0)
        due = sum(1 for m in stages if minutes >= m)
        if due <= done:
            return
        if done == 0:
            message = (
                f"Seit {minutes:.0f} Minuten gelüftet – bei diesen Temperaturen "
                f"reichen {limit} Minuten Stoßlüften."
            )
        else:
            message = (
                f"Das Fenster ist seit {_duration_text(minutes)} offen – der Raum kühlt aus und "
                f"die Wände werden kalt. Bitte schließen."
            )
        self.session["overtime_stage"] = due
        persistent_notification.async_create(
            self.hass, message, f"Fenster noch offen: {name}",
            notification_id=self._overtime_notification_id,
        )
        if done > 0 and self.in_quiet_hours():
            # Nachts (z. B. Bad bewusst gekippt) keine Push-/Sprachnachricht für die
            # Wiederholungen - die HA-Benachrichtigung oben reicht dann.
            self.session["overtime_warned"] = True
            await self._save()
            return
        await self._send_warning_once(
            "overtime_warned", f"Fenster noch offen: {name}", message,
            notification_key=f"overtime_{due}",
        )

    @property
    def _overtime_notification_id(self):
        return f"smart_ventilation_{self.entry.entry_id}_overtime"

    # ------------------------------------------------------------------
    # Service-Aufrufe (u. a. von HeatingMixin und RoomExtrasMixin genutzt)
    # ------------------------------------------------------------------
    async def _call(self, domain, service, data):
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
            return True
        except Exception:  # noqa: BLE001 – ein Thermostat offline darf nichts blockieren
            _LOGGER.debug(
                "Serviceaufruf %s.%s mit %s fehlgeschlagen", domain, service, data, exc_info=True
            )
            return False

    # ------------------------------------------------------------------
    # Bester Lüftungszeitpunkt aus der stündlichen Wettervorhersage
    # ------------------------------------------------------------------
    def _forecast_due(self):
        if not self.data.get(CONF_WEATHER):
            return False
        if self._forecast_checked is None:
            return True
        wait = FORECAST_REFRESH_MINUTES if self.best_info.get("ok") else FORECAST_RETRY_MINUTES
        return (dt_util.now() - self._forecast_checked).total_seconds() >= wait * 60

    async def _fetch_hourly_forecast(self, entity_id):
        response = await self.hass.services.async_call(
            "weather",
            "get_forecasts",
            {"entity_id": entity_id, "type": "hourly"},
            blocking=True,
            return_response=True,
        )
        return (response or {}).get(entity_id, {}).get("forecast", [])

    async def _fetch_daily_forecast(self, entity_id):
        response = await self.hass.services.async_call(
            "weather",
            "get_forecasts",
            {"entity_id": entity_id, "type": "daily"},
            blocking=True,
            return_response=True,
        )
        return (response or {}).get(entity_id, {}).get("forecast", [])

    async def _update_forecast(self):
        self._forecast_checked = dt_util.now()
        entity_id = self.data.get(CONF_WEATHER)
        try:
            forecast = await self._fetch_hourly_forecast(entity_id)
        except Exception:  # noqa: BLE001 – z. B. Dienst ohne Stundenvorhersage
            _LOGGER.debug(
                "Stündliche Vorhersage für %s nicht verfügbar", entity_id, exc_info=True
            )
            self._set_best(None, "Wetterdaten nicht verfügbar (stündliche Vorhersage?)", {})
            return
        try:
            daily = await self._fetch_daily_forecast(entity_id)
        except Exception:  # noqa: BLE001 – Tagesvorhersage optional
            _LOGGER.debug("Tagesvorhersage für %s nicht verfügbar", entity_id, exc_info=True)
            daily = []
        self._forecast_season = forecast_season_signal(
            forecast,
            daily,
            threshold=float(self.data.get(CONF_SEASON_THRESHOLD, DEFAULT_SEASON_THRESHOLD)),
            hysteresis=SEASON_HYSTERESIS,
            now=dt_util.now(),
        )
        self._forecast_season_checked = True
        self._evaluate_forecast(forecast)
        self.cool_plan = self.cooling_plan(forecast)
        self.preheat_plan_text = self.preheat_plan(forecast)
        self._rain_soon = self._forecast_rain_soon(forecast)
        self._notify_listeners()

    def _forecast_season_trend(self, forecast):
        """Aus der Tages-Vorhersage: 'summer'/'winter', wenn Hoch UND Tief an mehreren Tagen
        am Stück eindeutig auf einer Seite der Heizgrenze liegen - ein einzelner Ausreißertag
        reicht nicht. Sonst None (kein verlässlicher Trend, dann entscheidet weiter die lokale
        Messung mit Bestätigungszeit, siehe SEASON_CONFIRM_HOURS)."""
        threshold = float(self.data.get(CONF_SEASON_THRESHOLD, DEFAULT_SEASON_THRESHOLD))
        now = dt_util.now()
        days = []
        for item in forecast:
            when = dt_util.parse_datetime(str(item.get("datetime", "")))
            high = _num(item.get("temperature"))
            low = _num(item.get("templow"))
            if when is None or high is None or low is None:
                continue
            when = dt_util.as_local(when)
            if when < now - timedelta(hours=12) or when > now + timedelta(days=SEASON_FORECAST_DAYS):
                continue
            days.append((high, low))
        if len(days) < 2:
            return None
        if all(low > threshold + SEASON_HYSTERESIS for _, low in days):
            return SEASON_SUMMER
        if all(high < threshold - SEASON_HYSTERESIS for high, _ in days):
            return SEASON_WINTER
        return None

    def _forecast_rain_soon(self, forecast):
        """True, wenn laut Vorhersage in den nächsten Stunden Regen droht - auch wenn es
        gerade noch trocken ist. Verhindert, dass zum Vorheizen geöffnet wird, kurz bevor
        es zu regnen anfängt."""
        now = dt_util.now()
        for item in forecast:
            when = dt_util.parse_datetime(str(item.get("datetime", "")))
            if when is None:
                continue
            when = dt_util.as_local(when)
            hours_ahead = (when - now).total_seconds() / 3600
            if hours_ahead < -0.25 or hours_ahead > PREHEAT_RAIN_LOOKAHEAD_HOURS:
                continue
            rain_raw = _num(item.get("precipitation"))
            rain_prob_raw = _num(item.get("precipitation_probability"))
            rain = rain_raw or 0.0
            rain_prob = rain_prob_raw or 0.0
            if rain > FORECAST_MAX_RAIN_MM or rain_prob >= FORECAST_MAX_RAIN_PROB:
                return True
        return False

    def _set_best(self, when, reason, info):
        self.best_time = when
        self.best_reason = reason
        self.best_info = info

    def _evaluate_forecast(self, forecast):
        """Bewertet jede Stunde: Feuchtegewinn + Wind, abzüglich Regen/Hitze, Bonus für Wärme im Winter."""
        indoor_ah = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        indoor_t = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        if indoor_ah is None:
            self._set_best(None, "Innenwerte fehlen", {})
            return
        if not forecast:
            self._set_best(None, "Warte auf Wetterdaten", {})
            return

        now = dt_util.now()
        season = self.season
        max_warmer = float(self.data.get(CONF_MAX_TEMP_DIFF, DEFAULT_MAX_TEMP_DIFF))
        best = None
        candidates = []
        has_humidity = False
        has_rain_data = False

        for item in forecast:
            when = dt_util.parse_datetime(str(item.get("datetime", "")))
            if when is None:
                continue
            when = dt_util.as_local(when)
            if item.get("humidity") is not None or item.get("dew_point") is not None:
                has_humidity = True
            hours_ahead = (when - now).total_seconds() / 3600
            if hours_ahead < -0.5 or hours_ahead > FORECAST_HOURS:
                continue
            if not FORECAST_DAY_START <= when.hour < FORECAST_DAY_END:
                continue

            temp = _num(item.get("temperature"))
            outdoor_ah = _absolute_humidity(
                temp, _num(item.get("humidity")), _num(item.get("dew_point"))
            )
            if outdoor_ah is None:
                continue

            rain_raw = _num(item.get("precipitation"))
            rain_prob_raw = _num(item.get("precipitation_probability"))
            if rain_raw is not None or rain_prob_raw is not None:
                has_rain_data = True
            rain = rain_raw or 0.0
            rain_prob = rain_prob_raw or 0.0
            if rain > FORECAST_MAX_RAIN_MM or rain_prob >= FORECAST_MAX_RAIN_PROB:
                continue
            if (
                season == SEASON_SUMMER
                and indoor_t is not None
                and temp - indoor_t > max_warmer
            ):
                continue

            gain = indoor_ah - outdoor_ah
            if gain < FORECAST_MIN_GAIN:
                continue

            wind = _num(item.get("wind_speed")) or 0.0
            wind_factor = self._forecast_wind_factor(item)
            cloud = _num(item.get("cloud_coverage"))
            radiation = _num(item.get("solar_radiation")) or _num(item.get("global_radiation"))
            forecast_score = score_forecast_window(
                humidity_gain=gain,
                wind=wind,
                temperature_delta=(indoor_t - temp) if indoor_t is not None else 0.0,
                rain_probability=rain_prob,
                rain_amount=rain,
                min_gain=FORECAST_MIN_GAIN,
                max_rain_probability=FORECAST_MAX_RAIN_PROB,
                max_rain_amount=FORECAST_MAX_RAIN_MM,
            ) * wind_factor
            score, _ = ventilation_utility_score(
                humidity_gain=gain,
                wind=wind,
                wind_factor=wind_factor,
                temperature_delta=(indoor_t - temp) if indoor_t is not None else 0.0,
                cloud_cover=cloud,
                solar_radiation=radiation,
                mold_risk=self.mold_risk,
                wall_rh=self.wall_rh,
                dewpoint_margin=self.mold_assessment.dew_point_margin,
                forecast_score=forecast_score,
            )

            # Fehlt die Niederschlagsinformation komplett, darf die Stunde nicht so
            # bewertet werden, als wäre sicher kein Regen zu erwarten. Es bleibt eine
            # nutzbare Empfehlung, wird aber konservativ abgewertet.
            if rain_raw is None and rain_prob_raw is None:
                score -= 0.5

            if season == SEASON_WINTER:
                score += 0.15 * temp  # wärmere Stunde = weniger Wärmeverlust
            elif indoor_t is not None:
                score -= 0.3 * max(0.0, temp - indoor_t)

            candidate = ForecastWindow(
                timestamp=when.isoformat(),
                gain=gain,
                wind=wind,
                rain_probability=rain_prob,
                rain_amount=rain,
                temperature_delta=(indoor_t - temp) if indoor_t is not None else 0.0,
                score=float(score),
            )
            candidates.append(candidate)
            if best is None or score > best[0]:
                best = (score, when, temp, outdoor_ah, gain, rain_prob)

        self.forecast_windows = build_forecast_windows(candidates)
        if not has_humidity:
            self._set_best(None, "Vorhersage enthält keine Luftfeuchte", {"ok": True})
            return
        if best is None:
            self._set_best(None, "Heute kein geeigneter Zeitpunkt", {"ok": True})
            return

        _, when, temp, outdoor_ah, gain, rain_prob = best
        day = "Heute" if when.date() == now.date() else "Morgen"
        self._set_best(
            when,
            f"{day} {when.strftime('%H:%M')} Uhr",
            {
                "ok": True,
                "aussen_temperatur": round(temp, 1),
                "aussen_feuchte_abs": round(outdoor_ah, 1),
                "feuchte_gewinn": round(gain, 1),
                "regenwahrscheinlichkeit": round(rain_prob),
                "regen_daten_verfügbar": has_rain_data,
                "nutzen": round(float(best[0]), 0),
            },
        )

    @property
    def notify_targets(self):
        """Gewählte notify-Dienste; ältere Einträge nutzen noch das Textfeld."""
        targets = self.data.get(CONF_NOTIFY_SERVICES)
        if targets is None:
            legacy = (self.data.get(CONF_NOTIFY_SERVICE) or "").strip()
            targets = [legacy] if legacy else []
        return [t for t in targets if isinstance(t, str) and t.startswith("notify.")]

    async def _send(self, title, message, tag, actions=None, targets=None, category=None, *, guard=True, cooldown_minutes=None, notification_key=None, priority=0):
        targets = self.notify_targets if targets is None else targets
        targets = notify_util.targets_for_category(self.data, category, targets)
        if not targets:
            return False

        key = notification_key or notify_util.notification_guard_key(category, title)
        reserved = False
        if guard:
            minutes = cooldown_minutes
            if minutes is None:
                minutes = int(self.data.get(CONF_NOTIFICATION_COOLDOWN, DEFAULT_NOTIFICATION_COOLDOWN))
            reserved = notify_util.reserve_notification(
                self._notification_guard,
                key,
                dt_util.now(),
                max(0, int(minutes * 60)),
                priority,
            )
            if not reserved:
                return False
            if category == CAT_REMINDER:
                self.last_notification_key = key
                self.last_notification_at = dt_util.now()
            await self._save()

        sent = await notify_util.send(self.hass, targets, title, message, tag, actions)
        if not sent and reserved:
            notify_util.release_notification(self._notification_guard, key)
            if category == CAT_REMINDER:
                self.last_notification_at = None
                self.last_notification_key = None
            await self._save()
        return sent

    def _session_energy_kwh(self, session, elapsed):
        """Wärmeverlust durch Luftaustausch: 0,34 Wh/(m³K) · V · ΔT · (1 − e^(−n·t))."""
        d_t = session.get("dT")
        if d_t is None or d_t <= 0:
            return 0.0
        n, _ = self._model_ach(
            session.get("wind"), session.get("angle"), session.get("temp_diff"),
            session.get("cross", False),
        )
        volume = float(self.data.get(CONF_VOLUME, DEFAULT_VOLUME))
        exchanged = 1 - math.exp(-n * elapsed / 3600)
        return AIR_HEAT_CAPACITY_WH * volume * d_t * exchanged / 1000

    def _session_preheat_savings_kwh(self, session, elapsed):
        """Eingesparte Heizenergie durchs Vorheizen: die wärmere Außenluft erwärmt den Raum,
        ohne dass dafür geheizt werden muss – spiegelbildlich zu _session_energy_kwh (dort:
        Wärmeverlust durch Lüften). Nur für als "preheat" markierte Sitzungen, und nur, wenn es
        zum Sitzungsstart draußen tatsächlich wärmer war als drinnen (dT < 0)."""
        if not session.get("preheat"):
            return 0.0
        d_t = session.get("dT")
        if d_t is None or d_t >= 0:
            return 0.0
        n, _ = self._model_ach(
            session.get("wind"), session.get("angle"), session.get("temp_diff"),
            session.get("cross", False),
        )
        volume = float(self.data.get(CONF_VOLUME, DEFAULT_VOLUME))
        exchanged = 1 - math.exp(-n * elapsed / 3600)
        return AIR_HEAT_CAPACITY_WH * volume * abs(d_t) * exchanged / 1000

    def _record_stats(self, elapsed, success, kwh=0.0, saved_kwh=0.0):
        self._roll_periods()
        for period in ("day", "week", "month", "total"):
            p = self.stats[period]
            p["count"] += 1
            p["seconds"] += elapsed
            p["kwh"] = p.get("kwh", 0.0) + kwh
            p["kwh_gespart"] = p.get("kwh_gespart", 0.0) + saved_kwh
            if success:
                p["ok"] += 1
            else:
                p["short"] += 1
        self.stats["max_seconds"] = max(self.stats.get("max_seconds", 0.0), elapsed)

    async def _finish_session(self, ended=None, session=None):
        # `session` erlaubt es dem Aufrufer, die zu schließende Session synchron festzuhalten,
        # statt sich auf `self.session` zum (späteren) Ausführungszeitpunkt der Coroutine zu
        # verlassen - siehe Kommentar am Aufruf in `_state_changed`.
        if session is None:
            session = self.session
        if not session:
            return
        # Nur die eigene Session aus self.session entfernen, wenn zwischenzeitlich keine neue
        # gestartet wurde (Fenster kurz wieder geöffnet, bevor dieser Task lief) - sonst würde
        # hier die neue Session gekappt statt der alten abgeschlossen zu werden.
        if self.session is session:
            self.session = None
            self._session_start_diff = None

        await self._restore_heating(session.get("heating"))
        self._trace_finish(session)
        if session.get("overtime_stage") or session.get("overtime_warned"):
            persistent_notification.async_dismiss(self.hass, self._overtime_notification_id)

        elapsed = ((ended or dt_util.now()) - session["started"]).total_seconds()
        restored = session.get("restored", False)

        # Kurzes Auf/Zu (< 30 s, bei Durchgangstüren < PASSAGE_MIN_SECONDS) zählt nicht; nach
        # Neustart nur plausible Dauer zählen
        min_count = self.session_min_seconds(session, 30)
        min_learn = self.session_min_seconds(session, DEFAULT_MIN_SESSION)
        if elapsed >= min_count and not (restored and elapsed > DEFAULT_MAX_SESSION):
            if restored:
                # Über einen Neustart hinweg können zwischen dem tatsächlichen Fensterschluss
                # und diesem Abschluss hier Stunden liegen - die AKTUELLEN Sensorwerte sagen
                # dann nichts mehr darüber aus, ob damals das Ziel erreicht wurde. Nur zählen,
                # was schon vor dem Neustart als erreicht gespeichert war.
                reached = False
            else:
                # Zwischenzeitlich (z.B. während des obigen `await self._restore_heating(...)`)
                # könnte bereits eine neue Session laufen - die muss danach wiederhergestellt
                # werden, statt sie hier unbedingt auf None zu setzen.
                current_session = self.session
                self.session = session  # Startwerte für die Zielprüfung bereitstellen
                reached, _ = self._target_reached_now()
                self.session = current_session
            success = (
                elapsed >= DEFAULT_MIN_SESSION
                and (session["target_reached"] or reached)
            )
            self._record_stats(
                elapsed,
                success,
                self._session_energy_kwh(session, elapsed),
                self._session_preheat_savings_kwh(session, elapsed),
            )
            self._last_session_end = ended or dt_util.now()
        await self._save()
        self._notify_listeners()

        # Über einen Neustart hinweg ist der Feuchteverlauf unbekannt -> nicht lernen
        if restored or elapsed < min_learn or elapsed > DEFAULT_MAX_SESSION:
            return

        indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
        initial_diff = session["initial_diff"]
        if indoor is None or outdoor is None or initial_diff is None:
            return

        raw_final = indoor - outdoor
        # Bis unter Außenniveau gelüftet: nicht verwerfen, sondern konservativ begrenzen
        final_diff = max(raw_final, MIN_FINAL_DIFF)

        if initial_diff <= MIN_FINAL_DIFF or final_diff >= initial_diff:
            return

        duration_min = elapsed / 60
        reduction = max(0.0, 1 - (raw_final / initial_diff))
        # Kaum etwas abgebaut (z. B. Tür nur kurz offen): keine Meldung, gelernt wird trotzdem.
        notify_result = reduction >= FINISHED_MIN_REDUCTION or raw_final <= DEFAULT_TARGET_DIFF
        status = "Ziel erreicht" if raw_final <= DEFAULT_TARGET_DIFF else "vor Ziel beendet"
        if notify_result:
            await self._send(
                f"Lüftung abgeschlossen: {self.data[CONF_NAME]}",
                (
                    f"{status}. Dauer: {duration_min:.1f} Minuten. "
                    f"Feuchteunterschied: {initial_diff:.1f} → "
                    f"{raw_final:.1f} g/m³ ({min(reduction, 1) * 100:.0f}% reduziert)."
                ),
                f"smart_ventilation_{self.entry.entry_id}_result",
                category=CAT_FINISHED,
            )

        if session.get("learning_blocked") or session.get("rained") or _is_raining(self.hass, self.data[CONF_RAIN]):
            return
        if session.get("after_shower"):
            # Siehe Kommentar in _start_session(): anhaltende Verdunstung nach dem Duschen würde
            # den gelernten Luftwechsel verfälschen (zu niedrig).
            return

        # Luftwechsel pro STUNDE (elapsed in Sekunden)
        ach = -(3600 / elapsed) * math.log(final_diff / initial_diff)
        if not 0.2 <= ach <= 40:
            return

        key = self._bucket(
            session["wind"], session["angle"], session["temp_diff"],
            session.get("cross", False),
        )
        old = self.models.get(key, {"ach": self.learned_ach, "samples": 0})
        updated_model, accepted = robust_ach_update(
            old, ach, now=dt_util.now(), trust_samples=BUCKET_TRUST_SAMPLES, max_history=LEARNING_HISTORY_MAX,
        )
        if not accepted:
            return

        self.models[key] = updated_model
        self.ach_observations, robust_mean = robust_global_update(
            self.ach_observations, ach,
        )
        self.learned_ach = self.learned_ach * 0.7 + robust_mean * 0.3
        self.samples += 1

        # self.models/learned_ach gerade geändert, aber kein _update_recommendation() davor in
        # diesem Durchlauf (das würde den context_model-Cache ungültig machen) - ohne diesen
        # expliziten Bump würden die Sensoren beim folgenden _notify_listeners() noch den
        # Luftwechsel von VOR dieser Lernaktualisierung zeigen.
        self._notify_round += 1
        await self._save()
        self._notify_listeners()

    @property
    def season(self):
        """'summer' oder 'winter' – manuell gesetzt oder automatisch per Kalendermonat/Außentemperatur.

        Dezember–Februar und Juni–August gelten fest als Winter bzw. Sommer, ein einzelner
        milder Wintertag oder kühler Sommertag soll den Modus nicht umschalten. Nur in den
        Übergangsmonaten (März–Mai, September–November) entscheidet es sich sonst:

        1. Zeigt die mehrtägige Wettervorhersage (falls eine Wetter-Entität gewählt ist) schon
           einen eindeutigen Trend – Hoch UND Tief mehrere Tage am Stück klar auf einer Seite
           der Heizgrenze –, wird das sofort übernommen. Das ist ein verlässlicheres Signal als
           ein paar Stunden lokale Messwerte.
        2. Sonst entscheidet die aktuelle Außentemperatur – und zwar erst, wenn sie deutlich
           über/unter der Schwelle liegt (Hysterese) UND das schon einige Stunden ununterbrochen
           so ist (SEASON_CONFIRM_HOURS). Sonst würde an Tagen mit großer Tag/Nacht-Schwankung
           (kalte Nacht, warmer Nachmittag) der Modus mehrmals täglich hin- und herspringen,
           obwohl sich an der eigentlichen Jahreszeit nichts geändert hat.
        """
        mode = self.data.get(CONF_SEASON_MODE, DEFAULT_SEASON_MODE)
        if mode in (SEASON_SUMMER, SEASON_WINTER):
            return mode
        return (
            self._season_from_fixed_month()
            or self._season_from_forecast_trend()
            or self._season_from_live_temperature()
        )

    def _season_from_fixed_month(self):
        """Dezember-Februar/Juni-August gelten fest als Winter/Sommer - ein einzelner milder
        Wintertag oder kühler Sommertag soll den Modus hier nicht umschalten. None, wenn der
        aktuelle Monat in keinen der beiden Blöcke fällt (Übergangsmonat)."""
        month = dt_util.now().month
        if month in SEASON_FIXED_WINTER_MONTHS:
            self._auto_season = SEASON_WINTER
            self._season_pending = None
            return SEASON_WINTER
        if month in SEASON_FIXED_SUMMER_MONTHS:
            self._auto_season = SEASON_SUMMER
            self._season_pending = None
            return SEASON_SUMMER
        return None

    def _season_from_forecast_trend(self):
        """In den Übergangsmonaten: zeigt die mehrtägige Wettervorhersage schon einen eindeutigen
        Trend (Hoch UND Tief mehrere Tage klar auf einer Seite der Heizgrenze), wird das sofort
        übernommen - ein verlässlicheres Signal als ein paar Stunden lokale Messwerte. None, wenn
        kein (neuer) eindeutiger Trend vorliegt."""
        if (
            self.data.get(CONF_WEATHER)
            and self._forecast_season in (SEASON_SUMMER, SEASON_WINTER)
            and self._forecast_season != self._auto_season
        ):
            self._auto_season = self._forecast_season
            self._season_pending = None
            self._season_pending_since = None
            return self._auto_season
        return None

    def _season_from_live_temperature(self):
        """Letzte Stufe, wenn weder ein fester Monat noch ein eindeutiger Forecast-Trend
        entscheidet: aktuelle Außentemperatur mit Hysterese + Bestätigungsdauer, siehe
        _confirm_season_candidate(). Liefert immer einen definitiven Wert (nie None)."""
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        threshold = float(self.data.get(CONF_SEASON_THRESHOLD, DEFAULT_SEASON_THRESHOLD))

        # Nach erfolgreicher Forecast-Prüfung darf eine einzelne Live-Temperatur
        # keinen Saisonwechsel mehr auslösen. Bei einem unklaren Forecast bleibt
        # der bisherige Modus erhalten.
        if self.data.get(CONF_WEATHER) and self._forecast_season_checked:
            if self._forecast_season in (SEASON_SUMMER, SEASON_WINTER):
                self._auto_season = self._forecast_season
                self._season_pending = None
                self._season_pending_since = None
                return self._auto_season
            if self._auto_season is not None:
                return self._auto_season
            return SEASON_WINTER
        if outdoor is None:
            return self._auto_season or SEASON_WINTER

        # Hysterese: im Bereich Schwelle ± 1 °C ändert sich der Kandidat nicht.
        if outdoor < threshold - SEASON_HYSTERESIS:
            candidate = SEASON_WINTER
        elif outdoor > threshold + SEASON_HYSTERESIS:
            candidate = SEASON_SUMMER
        else:
            candidate = None

        if self._auto_season is None:
            # Erststart: sofort einordnen, nicht erst stundenlang abwarten.
            self._auto_season = candidate or (SEASON_WINTER if outdoor < threshold else SEASON_SUMMER)
            self._season_pending = None
            return self._auto_season

        return self._confirm_season_candidate(candidate)

    def _confirm_season_candidate(self, candidate):
        """Ein Kandidatenwechsel (siehe _season_from_live_temperature) wird erst übernommen,
        wenn er SEASON_CONFIRM_HOURS lang ununterbrochen anliegt - sonst würde der Modus an
        Tagen mit großer Tag/Nacht-Schwankung mehrmals täglich hin- und herspringen."""
        now = dt_util.now()
        if candidate is None or candidate == self._auto_season:
            # Zurück in die Mitte oder wieder wie bisher -> ein evtl. laufender Wechsel zählt nicht mehr.
            self._season_pending = None
            self._season_pending_since = None
        elif candidate != self._season_pending:
            self._season_pending = candidate
            self._season_pending_since = now
        elif now - self._season_pending_since >= timedelta(hours=SEASON_CONFIRM_HOURS):
            self._auto_season = candidate
            self._season_pending = None
            self._season_pending_since = None
        return self._auto_season

    def _track_night_low(self, now):
        """Nacht-Tiefsttemperatur (22–9 Uhr) merken - Grundlage fürs Vorheizen: hat es in der
        letzten Nacht schon nach Heizsaison ausgesehen? Gibt True zurück, wenn eine Nacht gerade
        abgeschlossen wurde (dann muss gespeichert werden)."""
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        in_night = now.hour >= NIGHT_LOW_START_HOUR or now.hour < NIGHT_LOW_END_HOUR
        if in_night:
            if outdoor is not None:
                self._night_low = outdoor if self._night_low is None else min(self._night_low, outdoor)
            return False
        if self._night_low is not None:
            self._last_night_low = self._night_low
            self._night_low = None
            return True
        return False

    def _temperature_block(self):
        """Sperren, wenn es draußen deutlich wärmer ist als drinnen – unabhängig von der
        Jahreszeit. Das gilt nicht nur im Sommer (Kühleffekt verpufft), sondern auch an
        milden Tagen im Winter: Lüften heizt den Raum dann unnötig auf, statt ihn zu kühlen
        oder zu trocknen."""
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        if indoor is None or outdoor is None:
            return False, ""

        warmer = outdoor - indoor
        maximum = float(self.data.get(CONF_MAX_TEMP_DIFF, DEFAULT_MAX_TEMP_DIFF))
        if warmer > maximum:
            return True, f"Draußen {warmer:.1f} °C wärmer als drinnen"
        return False, ""

    def _winter_max_minutes(self):
        """Stoßlüften: je kälter, desto kürzer (Richtwerte Verbraucherzentrale)."""
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        if outdoor is None or outdoor < 5:
            return 5
        if outdoor < 10:
            return 10
        return 15

    def _sun_info(self):
        # Wird pro Runde von mehreren Stellen gelesen (sun_data - zwei eigene Sensor-Entities -
        # und _sun_effect()) - siehe _notify_round-Kommentar in __init__.
        return self._per_round("sun_info", self._compute_sun_info)

    def _compute_sun_info(self):
        if not self.data.get(CONF_USE_SUN, True):
            return None

        state = self.hass.states.get(
            self.data.get(CONF_SUN_ENTITY, DEFAULT_SUN_ENTITY)
        )
        if state is None:
            return None

        try:
            elevation = float(state.attributes.get("elevation", 0))
            azimuth = float(state.attributes.get("azimuth", 0))
        except (TypeError, ValueError):
            return None

        return elevation, azimuth

    def _sun_effect(self):
        # Wird pro Runde von shutter_recommended (Karte + Rollo-Steuerung) UND
        # _update_recommendation() unabhängig voneinander aufgerufen - ebenfalls pro Runde
        # gecacht statt die (potenziell mehrere Sensor-/Wetter-Abfragen umfassende) Berechnung
        # mehrfach zu wiederholen.
        return self._per_round("sun_effect", self._compute_sun_effect)

    def _compute_sun_effect(self):
        info = self._sun_info()
        if info is None:
            return False, False, ""

        elevation, azimuth = info
        minimum = float(
            self.data.get(CONF_MIN_SUN_ELEVATION, DEFAULT_MIN_SUN_ELEVATION)
        )

        if elevation < minimum:
            return False, False, ""

        angle = _angle_diff(
            float(self.data[CONF_WINDOW_DIRECTION]), azimuth
        )

        if angle <= 35:
            # Geometrisch passt es (Winkel + Höhe), aber ohne echte Einstrahlung (z. B. bedeckter
            # Himmel) bringt das Fenster trotzdem keine Wärme - falls ein Globalstrahlungssensor
            # hinterlegt ist, hier zusätzlich prüfen statt blind der reinen Geometrie zu vertrauen.
            weather_entity = self.data.get(CONF_WEATHER)
            weather_state = self.hass.states.get(weather_entity) if weather_entity else None
            cloud_cover = None
            weather_condition = ""
            if weather_state is not None:
                weather_condition = str(weather_state.state).lower()
                try:
                    cloud_cover = float(weather_state.attributes.get("cloud_coverage"))
                except (TypeError, ValueError):
                    cloud_cover = None

            radiation = _float_state(self.hass, self.data.get(CONF_SOLAR_RADIATION))

            # Wolken und echte Einstrahlung gemeinsam bewerten. Die Wetter-Entität allein
            # ist oft zu grob; Globalstrahlung kann dagegen kurze sonnige Durchbrüche trotz
            # hoher Bewölkung erkennen.
            if radiation is not None:
                if not self._confirm_radiation_high(radiation >= SOLAR_RADIATION_MIN):
                    return True, False, ""
                if cloud_cover is not None:
                    if cloud_cover >= CLOUD_COVER_BLOCK:
                        return True, False, ""
                    if cloud_cover >= CLOUD_COVER_RADIATION_CHECK and radiation < CLOUD_COVER_RADIATION_MIN:
                        return True, False, ""
                return True, True, (
                    f"Direkte Sonne am Fenster "
                    f"(Azimut {azimuth:.0f}°, Höhe {elevation:.0f}°)"
                )

            if cloud_cover is not None and cloud_cover >= CLOUD_COVER_BLOCK:
                return True, False, ""
            if weather_condition in CLOUDY_WEATHER_STATES:
                return True, False, ""
            return True, True, (
                f"Direkte Sonne am Fenster "
                f"(Azimut {azimuth:.0f}°, Höhe {elevation:.0f}°)"
            )

        return True, False, ""

    def _confirm_radiation_high(self, candidate):
        """Ein echter Globalstrahlungssensor kann binnen Sekunden um mehrere hundert W/m² springen
        (vorbeiziehende Wolken, Bäume, Reflexionen) - ohne Dämpfung würde jeder einzelne Messwert
        sofort eine neue Rollo-Empfehlung (und damit eine Push-Benachrichtigung) auslösen. Ein
        Wechsel zählt deshalb erst, wenn er SHUTTER_RADIATION_CONFIRM_MINUTES lang ununterbrochen
        anliegt - analog zu _confirm_season_candidate(), nur im Minuten- statt Stundenfenster."""
        now = dt_util.now()
        if candidate == self._radiation_high:
            self._radiation_pending = None
            self._radiation_pending_since = None
        elif candidate != self._radiation_pending:
            self._radiation_pending = candidate
            self._radiation_pending_since = now
        elif now - self._radiation_pending_since >= timedelta(minutes=SHUTTER_RADIATION_CONFIRM_MINUTES):
            self._radiation_high = candidate
            self._radiation_pending = None
            self._radiation_pending_since = None
        return self._radiation_high

    @property
    def shutter_recommended(self):
        """Empfehlung, Rollo/Jalousie zu schließen: direkte Sonne am Fenster im Sommer - dort ist
        zusätzliche Wärme unerwünscht. Im Winter nie, da die Sonnenwärme dort erwünscht ist (siehe
        Vorheizen) - ein geschlossenes Rollo würde genau das verhindern."""
        if self.season != SEASON_SUMMER:
            return False
        _, direct_sun, _ = self._sun_effect()
        return direct_sun

    async def _welcome_home(self, person):
        """Beim Heimkommen einmal erinnern, falls Lüften fällig ist."""
        self._update_recommendation()
        now = dt_util.now()
        if not self.reminder_allowed(now) or self._combined_by_overview():
            return
        if self.in_quiet_hours(now) or self._skip_date == now.date():
            return
        targets = notify_util.filter_targets(
            self.hass, self.notify_targets, self.persons, only_person=person
        )
        if not targets:
            return
        await self._send(
            f"Willkommen zu Hause – {self.data[CONF_NAME]}",
            f"{self.data[CONF_NAME]} sollte gelüftet werden: {self.recommendation}",
            f"smart_ventilation_{self.entry.entry_id}",
            targets=targets,
            category=CAT_WELCOME,
        )

    def pause_reason(self, now=None):
        """Warum gerade nicht zum Lüften aufgefordert wird (gleiche Regeln wie bei Benachrichtigungen)."""
        now = now or dt_util.now()
        if self.recommended_minutes <= 0 or self.session or self.open_windows():
            return None
        if self.on_vacation:
            return "Urlaub"
        if not self._extreme_now():
            until = self._post_vent_pause_until()
            if until is not None and now < until:
                from_forecast = until != dt_util.as_local(self._last_session_end) + timedelta(minutes=POST_VENT_PAUSE_MINUTES)
                suffix = " (nächster günstiger Zeitpunkt)" if from_forecast else ""
                return f"Pause nach dem Lüften bis {until.strftime('%H:%M')} Uhr{suffix}"
        skip, snooze = self._skip_date, self._snooze_until
        for other in self.hass.data.get(DOMAIN, {}).values():
            if getattr(other, "is_overview", False) and other.combine:
                skip = skip or getattr(other, "_skip_date", None)
                snooze = snooze or getattr(other, "_snooze_until", None)
        if skip == now.date():
            return "Heute nicht mehr erinnern"
        if snooze is not None and now < snooze:
            return f"Erinnerung um {dt_util.as_local(snooze).strftime('%H:%M')} Uhr"
        if self.in_quiet_hours(now):
            _, quiet_end = notify_util.quiet_hours_range(now, self.data)
            end = str(quiet_end or DEFAULT_QUIET_END)[:5]
            return f"Ruhezeit bis {end} Uhr"
        if not self.anyone_home:
            return "Niemand zu Hause"
        return None

    def in_quiet_hours(self, now=None):
        return notify_util.in_quiet_hours(
            now or dt_util.now(), self.data, DEFAULT_QUIET_START, DEFAULT_QUIET_END,
        )

    @property
    def persons(self):
        return [p for p in (self.data.get(CONF_PERSONS) or []) if p]

    @property
    def anyone_home(self):
        return notify_util.anyone_home(self.hass, self.persons)

    def _combined_by_overview(self):
        """Übersicht mit Sammel-Benachrichtigung vorhanden -> Raum schickt keine eigenen Erinnerungen."""
        for other in self.hass.data.get(DOMAIN, {}).values():
            if getattr(other, "is_overview", False) and other.combine:
                return True
        return False

    def _extreme_now(self):
        """Lage so ernst, dass auch eine laufende Pause nicht mehr gilt (Schimmel oder CO₂ hoch)."""
        return self.mold_alarm or (self.co2 is not None and self.co2 >= CO2_HIGH)

    def _post_vent_pause_until(self):
        """Bis wann nach dem Lüften nicht erneut erinnert wird.

        Normalerweise POST_VENT_PAUSE_MINUTES nach Sessionende. Ist eine Wetter-Entität
        eingerichtet und die Vorhersage nennt einen späteren guten Lüftungszeitpunkt
        (max. POST_VENT_FORECAST_MAX_HOURS Stunden voraus), gilt stattdessen dieser –
        dann wird nicht schon nach 60 Minuten wieder erinnert, obwohl es draußen
        gerade ungünstig ist (z. B. Regen, Hitze). Bei Schimmel- oder CO₂-Alarm greift
        die Pause ohnehin nicht, siehe _extreme_now().
        """
        if self._last_session_end is None:
            return None
        end = dt_util.as_local(self._last_session_end)
        fallback = end + timedelta(minutes=POST_VENT_PAUSE_MINUTES)
        if not self.data.get(CONF_WEATHER) or self.best_time is None:
            return fallback
        best = dt_util.as_local(self.best_time)
        if end < best <= end + timedelta(hours=POST_VENT_FORECAST_MAX_HOURS):
            return best
        return fallback

    def reminder_allowed(self, now=None):
        """Darf dieser Raum gerade an Lüften erinnern? (auch von der Übersicht genutzt)"""
        now = now or dt_util.now()
        if self.recommended_minutes <= 0 or self.session or self.open_windows():
            return False
        if self.on_vacation:
            return False
        if self.block_reason and "Sonne" not in self.block_reason and "CO₂" not in self.block_reason:
            return False
        if not self._extreme_now():
            pause_until = self._post_vent_pause_until()
            if pause_until is not None and now < pause_until:
                return False
        return True

    def _notification_key(self):
        if self.recommended_minutes <= 0:
            return None
        return f"{self.recommended_mode}|{self.block_reason}"

    async def _send_notification_if_needed(self):
        if not self.notify_targets or not self.reminder_allowed():
            return
        if self.in_quiet_hours():
            return
        if self._combined_by_overview():
            return
        # Niemand zu Hause -> keine Erinnerung (Hinweis kommt beim Heimkommen)
        if not self.anyone_home:
            return

        now = dt_util.now()
        snooze_over = False
        if self._snooze_until is not None:
            if now < self._snooze_until:
                return
            self._snooze_until = None
            snooze_over = True
            self.hass.async_create_task(self._save())

        cooldown_s = int(
            self.data.get(CONF_NOTIFICATION_COOLDOWN, DEFAULT_NOTIFICATION_COOLDOWN)
        ) * 60
        if self._rain_soon:
            cooldown_s = min(cooldown_s, RAIN_SOON_COOLDOWN_MINUTES * 60)
        if self.party_active:
            cooldown_s = min(cooldown_s, PARTY_MODE_COOLDOWN_MINUTES * 60)

        sent = await self._send(
            f"Lüften: {self.data[CONF_NAME]}",
            (
                f"Jetzt wäre ein guter Zeitpunkt zum Lüften – "
                f"{self.recommended_mode}, voraussichtlich "
                f"{self.recommended_minutes} Minuten."
            ),
            f"smart_ventilation_{self.entry.entry_id}",
            targets=notify_util.filter_targets(
                self.hass, self.notify_targets, self.persons, only_home=True
            ),
            actions=[
                {"action": f"{ACTION_SNOOZE}{self.entry.entry_id}",
                 "title": f"In {SNOOZE_MINUTES} Min. erinnern"},
                {"action": f"{ACTION_SKIP}{self.entry.entry_id}",
                 "title": "Heute nicht mehr"},
            ],
            category=CAT_REMINDER,
            guard=True,
            cooldown_minutes=0 if snooze_over else cooldown_s / 60,
            notification_key=f"reminder|{self._notification_key()}",
        )
    def _humidity_need(self, indoor, diff):
        """Wegen Feuchte lüften nur, wenn es sich lohnt UND die Raumluft zu feucht ist.

        - draußen deutlich trockener (ab START_DIFF g/m³)
        - und innen über dem Tagesziel, relative Feuchte hoch oder Schimmelrisiko an der Wand

        Mit Hysterese: Ist die Empfehlung schon aktiv, bleibt sie es, bis entweder der
        Feuchteunterschied ODER alle Einzelgründe (Zielwert, rel. Feuchte, Schimmel) klar
        unter ihrer jeweiligen Schwelle liegen (Puffer einstellbar, siehe CONF_HUMID_HYSTERESIS)
        – genau die Umkehrung der Bedingung oben, nur mit etwas Abstand zur Schwelle. Ohne
        diesen Puffer kippt die Empfehlung bei jeder kleinen Sensorschwankung genau an der
        Schwelle hin und her – sichtbar als ständiger Wechsel zwischen „Kippfenster …“ und
        „Keine Lüftung erforderlich“ im Verlauf.
        """
        target_abs = float(self.data.get(CONF_TARGET_ABS, DEFAULT_TARGET_ABS))
        if self.party_active:
            target_abs -= PARTY_MODE_TARGET_REDUCTION  # aggressiver: früher als „zu feucht“ gelten
        rh = self.indoor_rh
        mold = self.mold_risk

        # Getrennt von "enter" gehalten (das braucht zusätzlich den Außenluft-Unterschied) - nur
        # für eine ehrlichere Statusmeldung, wenn die Raumluft für sich genommen zu feucht wäre,
        # aber gerade nicht gelüftet werden kann, weil die Außenluft nicht trockener ist (siehe
        # _update_recommendation: sonst würde "Raumklima in Ordnung" angezeigt, obwohl der
        # Zielwert/die rel. Feuchte/das Schimmelrisiko gerade tatsächlich überschritten ist).
        self._humidity_reasons_met = (
            indoor > target_abs
            or (rh is not None and rh >= HUMID_RH)
            or mold in ("erhöht", "hoch", "kritisch")
        )
        enter = diff > START_DIFF and self._humidity_reasons_met
        if not self._humidity_active:
            self._humidity_active = enter
            return enter

        # aktiv -> aus, sobald der Feuchteunterschied allein klar unter der Schwelle liegt,
        # oder (wenn er das noch nicht tut) alle anderen Gründe klar unter ihrer Schwelle
        # liegen. Nur eines von beidem reicht - so bleibt es beim gleichen Entweder-oder wie
        # bei der Einstiegsbedingung, nur mit Puffer statt einer scharfen Kante.
        hysteresis = float(self.data.get(CONF_HUMID_HYSTERESIS, DEFAULT_HUMID_HYSTERESIS))
        # (1e-6 Toleranz gegen Fließkomma-Rundung, z. B. 10,1 - 9,2 = 0,9000000000000004.)
        diff_clearly_below = diff <= START_DIFF - hysteresis + 1e-6
        reasons_clearly_below = (
            indoor <= target_abs - hysteresis + 1e-6
            and (rh is None or rh < HUMID_RH - hysteresis * HUMID_RH_HYSTERESIS_RATIO)
            # "kritisch" fehlte hier bisher, obwohl der Einstieg oben (enter) es mit berück-
            # sichtigt - dadurch konnte "kein Lüften nötig" gemeldet werden, obwohl weiterhin
            # akutes Schimmelrisiko besteht, sobald nur der Feuchteunterschied abklingt.
            and mold not in ("erhöht", "hoch", "kritisch")
        )
        self._humidity_active = not (diff_clearly_below or reasons_clearly_below)
        return self._humidity_active

    def _set_blocked(self, recommendation, adaptive_reason, *, mode="Geschlossen", block_reason=None, minutes=0):
        """Gemeinsamer Teil der früh zurückkehrenden "diese Runde nicht/nicht mehr lüften"-Zweige
        in _update_recommendation() (Regen/Gewitter-Sicherheit, Hitzesperre, kein Lüftungsbedarf).
        `block_reason` ist optional, da manche dieser Zweige (z. B. "kein Bedarf") den am Anfang
        der Runde zurückgesetzten Wert "" bewusst unverändert lassen."""
        self.recommendation = recommendation
        self.recommended_minutes = minutes
        self.recommended_mode = mode
        if block_reason is not None:
            self.block_reason = block_reason
        self.adaptive_reason = adaptive_reason

    def _update_recommendation(self):
        # Macht die Pro-Runde-Caches (context_model, _sun_info/_sun_effect, siehe __init__) für
        # diesen Durchlauf ungültig, BEVOR irgendetwas unten sie liest (u. a. _sun_effect() hier
        # in dieser Methode selbst) - ganz am Anfang und vor jedem früh zurückkehrenden Zweig,
        # damit die Entscheidung in diesem Durchlauf nie auf einem veralteten Cache-Treffer aus
        # dem letzten Durchlauf basiert. Das anschließende _notify_listeners() erhöht die Runde
        # bewusst NICHT nochmal, sonst würde der hier frisch berechnete Wert sofort wieder
        # verworfen, bevor die Sensor-Entities ihn lesen können.
        self._notify_round += 1
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])

        self.block_reason = ""
        self._thunder_fallback = False
        self._track_thunderstorm_availability()
        # Diagnostics must always describe the current decision, never a previous cycle.
        self.adaptive_score = 0
        self.adaptive_reason = "Keine aktuelle Lüftungsentscheidung"

        if indoor is None or outdoor is None:
            self.recommendation = "Sensordaten fehlen"
            self.recommended_minutes = 0
            self.adaptive_reason = "Sensordaten fehlen"
            return

        diff = indoor - outdoor
        co2 = self.co2
        need_humidity = self._humidity_need(indoor, diff)
        need_co2 = co2 is not None and co2 >= CO2_ELEVATED
        cool_minutes = self.cooling_minutes()
        need_cool = cool_minutes > 0
        preheat_minutes = self.preheat_minutes()
        need_preheat = preheat_minutes > 0
        self._preheat_active = need_preheat
        reasons = [
            r for r, on in (
                ("Feuchte", need_humidity), ("CO₂", need_co2),
                ("Kühlen", need_cool), ("Vorheizen", need_preheat),
            ) if on
        ]
        self.recommend_reason = " + ".join(reasons)

        if not need_humidity and not need_co2 and not need_cool and not need_preheat:
            if self._humidity_reasons_met and diff <= START_DIFF:
                # Zielwert/rel. Feuchte/Schimmelrisiko wären für sich genommen ein Grund zum
                # Lüften - nur die Außenluft ist gerade nicht (mehr) trockener, Lüften würde die
                # Lage also nicht verbessern. "Raumklima in Ordnung" wäre hier irreführend: das
                # Klima ist NICHT in Ordnung, es lässt sich nur gerade nichts dagegen tun.
                self._set_blocked(
                    "Raumluft feucht – Außenluft aktuell nicht trockener",
                    "Außenluft nicht trockener",
                    mode="Keine Lüftung", block_reason="Außenluft nicht trockener",
                )
                return
            self._set_blocked(
                "Keine Lüftung erforderlich", "Keine Lüftung erforderlich", mode="Keine Lüftung",
            )
            return

        # Regen/Gewitter sind harte Sicherheitsregeln: Ein konfiguriertes,
        # aber nicht verfügbares Sicherheitssignal darf nicht als "trocken/sicher"
        # interpretiert werden. Einzige Ausnahme: ein länger ausgefallener Gewittersensor,
        # solange der Regensensor verfügbar ist (siehe _thunderstorm_fallback_allowed()).
        if self._sensor_unavailable(self.data.get(CONF_RAIN)):
            self._set_blocked(
                "Nicht lüften – Regensensor nicht verfügbar",
                "Regensensor nicht verfügbar – Lüftung blockiert",
                block_reason="Regensensor nicht verfügbar",
            )
            return

        if self._sensor_unavailable(self.data.get(CONF_THUNDERSTORM)):
            if not self._thunderstorm_fallback_allowed():
                self._set_blocked(
                    "Nicht lüften – Gewittersensor nicht verfügbar",
                    "Gewittersensor nicht verfügbar – Lüftung blockiert",
                    block_reason="Gewittersensor nicht verfügbar",
                )
                return
            # Länger ausgefallen (z. B. Internetstörung beim Wetterdienst): eine tagelange
            # Sperre schadet mehr als sie schützt. Der lokale Regensensor ist oben schon als
            # verfügbar geprüft und entscheidet weiter; der Ausfall steht in der Empfehlung.
            self._thunder_fallback = True

        if _is_raining(self.hass, self.data[CONF_RAIN]):
            self._set_blocked("Nicht lüften – Regen", "Regen blockiert", block_reason="Regen")
            return

        if _has_risk(self.hass, self.data.get(CONF_THUNDERSTORM)):
            self._set_blocked(
                "Nicht lüften – Gewitter erwartet", "Gewitter erwartet – Lüftung blockiert",
                block_reason="Gewitter erwartet",
            )
            return

        temp_block, temp_reason = self._temperature_block()
        # Sehr schlechte Luft: trotz Hitze kurz lüften
        co2_override = temp_block and co2 is not None and co2 >= CO2_HIGH
        # Vorheizen setzt gerade voraus, dass es draußen wärmer ist - das ist hier der Grund
        # fürs Lüften, keine Sperre.
        preheat_override = temp_block and need_preheat
        if temp_block and not co2_override and not preheat_override:
            self._set_blocked("Nicht lüften – draußen zu warm", temp_reason, block_reason=temp_reason)
            return

        sun_active, direct_sun, sun_reason = self._sun_effect()

        wind, angle, temp_diff = self._context()
        cross = len(self.windows) >= 2
        # Wind-/Winkel-Bonus steckt für bereits gut gelernte Kombinationen schon in effective_ach
        # (siehe _model_ach) - hier nicht zusätzlich anwenden, sonst würde derselbe Effekt doppelt
        # gezählt.
        effective_ach, bucket = self._model_ach(wind, angle, temp_diff, cross)
        cloud_cover = None
        radiation = _float_state(self.hass, self.data.get(CONF_SOLAR_RADIATION))
        weather_entity = self.data.get(CONF_WEATHER)
        weather_state = self.hass.states.get(weather_entity) if weather_entity else None
        if weather_state is not None:
            try:
                cloud_cover = float(weather_state.attributes.get("cloud_coverage"))
            except (TypeError, ValueError):
                cloud_cover = None
        utility_score, utility_reason = ventilation_utility_score(
            humidity_gain=diff,
            wind=wind,
            wind_factor=1.0,
            temperature_delta=temp_diff,
            cloud_cover=cloud_cover,
            solar_radiation=radiation,
            co2=co2,
            mold_risk=self.mold_risk,
            wall_rh=self.wall_rh,
            dewpoint_margin=self.mold_assessment.dew_point_margin,
        )
        self.adaptive_score = utility_score
        self.ventilation_utility = utility_score
        self.adaptive_reason = utility_reason

        minutes = 0.0
        if need_humidity:
            ratio = DEFAULT_TARGET_DIFF / max(diff, DEFAULT_TARGET_DIFF + 0.01)
            minutes = self._minutes_for_ratio(effective_ach, ratio)
        if need_co2:
            co2_ratio = (CO2_TARGET - CO2_OUTDOOR) / max(co2 - CO2_OUTDOOR, 1)
            minutes = max(minutes, self._minutes_for_ratio(effective_ach, co2_ratio))
        if need_cool:
            minutes = max(minutes, cool_minutes)
        if need_preheat:
            minutes = max(minutes, preheat_minutes)
        minutes = max(2, min(60, minutes))
        if co2_override:
            minutes = min(minutes, 5)
            self.block_reason = f"{temp_reason} – aber CO₂ {co2:.0f} ppm"

        if self.season == SEASON_WINTER:
            # Winter: nie kippen (kühlt Wände aus), kurz und komplett öffnen
            minutes = min(minutes, self._winter_max_minutes())
            mode = "Stoßlüften"
        elif direct_sun:
            minutes = min(minutes, 5)
            mode = "Kurz komplett öffnen"
            # Bei gleichzeitigem CO₂-Override (Zeile oben) nicht überschreiben, sonst geht die
            # CO₂-Information verloren, nur weil zusätzlich auch noch direkte Sonne anliegt.
            self.block_reason = f"{self.block_reason} + {sun_reason}" if co2_override else sun_reason
        elif self.adaptive_score >= ADAPTIVE_SCORE_FULL_OPEN or (minutes <= 12 and (wind is None or wind >= 5)):
            mode = "Komplett öffnen"
        else:
            mode = "Kippfenster"

        if cross and mode != "Kippfenster":
            mode = f"{mode} (Querlüften)"

        self.recommended_minutes = round(minutes)
        self.recommended_mode = mode
        # recommend_reason ist "Feuchte + Vorheizen" & Co. (siehe " + ".join(reasons) oben), kein
        # einzelnes Wort - ein exakter "=="-Vergleich traf daher nur noch, wenn das jeweils EINZIGE
        # aktive Kriterium war, und fiel bei jeder Kombination (z. B. gleichzeitig zu feucht UND
        # vorzuheizen) auf den generischen Text im else-Zweig zurück.
        reason_parts = self.recommend_reason.split(" + ") if self.recommend_reason else []
        if "Kühlen" in reason_parts:
            self.recommended_mode = "Kühlen – Fenster auf"
            self.recommendation = (
                f"Kühlen – Fenster auf bis ca. {self.comfort_temp:.0f} °C "
                f"(ca. {self.recommended_minutes} Min.)"
            )
        elif "Vorheizen" in reason_parts:
            self.recommended_mode = "Vorheizen – Fenster auf"
            self.recommendation = (
                f"Vorheizen – warme Luft reinlassen bis ca. {self.preheat_temp:.0f} °C "
                f"(ca. {self.recommended_minutes} Min.)"
            )
        else:
            suffix = " (CO₂)" if "CO₂" in reason_parts else ""
            if self._rain_soon:
                suffix += " – bald Regen, lieber jetzt lüften"
            if self.party_active:
                suffix += " (Party-Modus)"
            self.recommendation = f"{mode} – ca. {self.recommended_minutes} Min.{suffix}"
        if self._thunder_fallback:
            self.recommendation += f" – {THUNDERSTORM_FALLBACK_NOTE}"
        self.hass.async_create_task(self._send_notification_if_needed())

    @property
    def progress(self):
        """Lüftungsfortschritt in % (Abbau des Feuchteunterschieds seit dem Öffnen)."""
        if not self.session:
            return 0
        initial = self.session.get("initial_diff")
        current = self.humidity_difference
        if initial is None or current is None or initial <= 0:
            return 0
        return round(max(0, min(100, (1 - current / initial) * 100)))

    def _friendly_name(self, entity_id):
        state = self.hass.states.get(entity_id)
        return (state.name if state is not None else None) or entity_id

    def own_entity(self, platform, key):
        """Entity-ID einer eigenen Entität (für Klick-Ziele in der Karte).

        Das Ergebnis ändert sich für eine gegebene (platform, key)-Kombination nie wieder,
        sobald die Entität einmal registriert ist (feste unique_id) - card_data() ruft das
        pro Durchlauf mehrfach auf, daher nach dem ersten erfolgreichen Lookup zwischenspeichern
        statt die Entity-Registry erneut zu befragen. Vor der Registrierung (z. B. ganz am
        Anfang von async_setup) liefert die Registry None - das bewusst NICHT cachen, sonst
        bliebe die Karte dauerhaft ohne Klick-Ziel.
        """
        cache_key = (platform, key)
        cached = self._own_entity_cache.get(cache_key)
        if cached is not None:
            return cached
        entity_id = er.async_get(self.hass).async_get_entity_id(
            platform, DOMAIN, f"{self.entry.entry_id}_{key}"
        )
        if entity_id is not None:
            self._own_entity_cache[cache_key] = entity_id
        return entity_id

    def card_data(self):
        """Alles, was die Dashboard-Karte braucht, in einem Attribut."""
        r = lambda v, n=1: round(v, n) if v is not None else None  # noqa: E731
        today = self.period_stats("day")
        return {
            "name": self.data.get(CONF_NAME),
            "status": self.recommendation,
            "modus": self.recommended_mode,
            "minuten": self.recommended_minutes,
            "grund": self.recommend_reason,
            "blockiert": self.block_reason,
            "entscheidungsgrund": self.adaptive_reason,
            "entscheidungs_score": self.adaptive_score,
            "lueftungsnutzen": self.ventilation_utility,
            "laeuft": self.session is not None,
            "dauer_s": self.current_duration_seconds,
            "fortschritt": self.progress,
            "fenster_offen": len(self.open_windows()),
            "querlueften": bool((self.session or {}).get("cross")),
            "innen_t": r(_float_state(self.hass, self.data[CONF_INDOOR_TEMP])),
            "innen_ah": r(_float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])),
            "innen_rh": r(self.indoor_rh, 0),
            "aussen_t": r(_float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])),
            "aussen_ah": r(_float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])),
            "wand_t": r(self.wall_temperature),
            "wand_rh": r(self.wall_rh, 0),
            "wand_taupunkt_abstand": r(self.wall_dewpoint_margin, 1),
            "wand_kondensation": self.wall_condensation_risk,
            "schimmel": self.mold_risk,
            "schimmel_grund": self.mold_assessment.reason,
            "schimmel_massnahme": self.mold_assessment.action,
            "schimmel_taupunkt_abstand": r(self.mold_assessment.dew_point_margin, 1),
            "schimmel_trend": r(self.mold_rh_trend, 2),
            "schimmel_score": self.mold_assessment.score,
            "schimmel_datenqualitaet": self.mold_data_quality,
            "schimmel_h_heute": self.mold_hours_today,
            "schimmel_h_erhoeht_heute": self.mold_elevated_hours_today,
            "co2": r(self.co2, 0),
            "luft": self.air_quality,
            "saison": self.season,
            "bester_zeitpunkt": self.best_reason if self.data.get(CONF_WEATHER) else None,
            "lueftungsfenster": self.forecast_windows,
            "heute_anzahl": today["count"],
            "heute_ok": today["ok"],
            "heute_min": today["minutes"],
            "heute_kwh": today["kwh"],
            "heute_eur": today["cost"],
            "heute_kwh_gespart": today["kwh_gespart"],
            "heute_eur_gespart": today["kosten_gespart"],
            "heute_kwh_netto": round(today["kwh"] - today["kwh_gespart"], 2),
            "heute_eur_netto": round(today["cost"] - today["kosten_gespart"], 2),
            "gelueftet": self.ventilated_today,
            "kuehlt_aus": self.cooling_down,
            "ruhezeit": self.in_quiet_hours(),
            "pausiert": self.pause_reason(),
            "verlauf": self.trace_for_card(),
            "trend_tage": self.day_trend(7),
            # Jahresvergleich: Lüftungsbedarf/kWh der letzten 12 abgeschlossenen Monate für ein
            # kleines Balkendiagramm auf der Karte (ergänzt den bisherigen Text-Monatsvergleich).
            "monatsverlauf": [
                {"monat": month_name(k), "bedarf_h": v.get("bedarf_h", 0), "kwh": v.get("kwh", 0)}
                for k, v in sorted(self.history.items())[-12:]
            ],
            # Für die aufklappbare Statistik auf der Karte (Klick auf den "heute"-Chip) -
            # dieselben Werte wie die stats_*/cost_month-Sensoren, hier gebündelt.
            "statistik": {
                "woche": self.period_stats("week"),
                "monat": self.period_stats("month"),
                "gesamt": self.period_stats("total"),
            },
            "kuehlen_plan": self.cool_plan,
            "vorheizen_plan": self.preheat_plan_text,
            "nach_dusche": self.after_shower,
            "urlaub": self.on_vacation,
            "entfeuchter": self.dehumidifier_active,
            "rollo_empfehlung": self.shutter_recommended,
            "rollo_geschlossen": self.shutter_closed,
            "schimmel_tage": self.mold_streak_current()[0],
            "fenster_anzahl": len(self.windows),
            "party_modus": self.party_active,
            "party_bis": self._party_until.isoformat() if self.party_active else None,
            "rest_minuten": self.remaining_minutes,
            "regen_bald": self._rain_soon,
            "fenster_status": self._windows_status(),
            "entitaeten": {
                "innen": self.data[CONF_INDOOR_TEMP],
                "aussen": self.data[CONF_OUTDOOR_TEMP],
                "wand": self.own_entity("sensor", "wall_humidity"),
                "co2": self.data.get(CONF_CO2) or None,
                "heute": self.own_entity("sensor", "stats_day"),
                "bester": self.own_entity("sensor", "best_time"),
                "kosten": self.own_entity("sensor", "cost_month"),
                "snooze": self.own_entity("button", "snooze"),
                "skip": self.own_entity("button", "skip_today"),
                "party_mode": self.own_entity("button", "party_mode"),
            },
            "heizung_ab": [self._friendly_name(e) for e in (self.session or {}).get("heating") or {}],
            "heizung_extern": [self._friendly_name(e) for e in (self.session or {}).get("heating_external") or {}],
        }

    @property
    def humidity_difference(self):
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
        if indoor is None or outdoor is None:
            return None
        return round(indoor - outdoor, 2)

    @property
    def temperature_difference(self):
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        if indoor is None or outdoor is None:
            return None
        return round(abs(indoor - outdoor), 1)

    def _is_own_entity(self, entity_id):
        """True, wenn entity_id eine Entität dieser Integration ist (z. B. die eigene
        "Relative Luftfeuchte"). Als RH-Quelle gewählt, würde sie sich selbst zurücklesen und nach
        dem ersten Wert nach einem Neustart einfrieren - live beobachtet: rel. Feuchte, Schimmel-
        risiko und Feuchte-Empfehlung liefen tagelang mit dem Wert vom letzten Neustart."""
        if not entity_id:
            return False
        entry = er.async_get(self.hass).async_get(entity_id)
        return entry is not None and entry.platform == DOMAIN

    def _external_rh_entity(self, key):
        entity_id = self.data.get(key)
        return None if self._is_own_entity(entity_id) else entity_id

    def _compute_indoor_rh(self):
        # Falls ein echter RH-Sensor konfiguriert ist: direkt verwenden statt aus AH+Temperatur
        # zurückzurechnen (spart eine Umrechnung samt deren Rundungsfehler). Ohne Sensor oder wenn
        # er gerade keinen Wert liefert (z. B. "unavailable"), wie bisher aus AH ableiten. Eine
        # eigene Entität dieser Integration zählt nicht als Sensor (siehe _is_own_entity()).
        rh_entity = self._external_rh_entity(CONF_INDOOR_RH)
        direct = _float_state(self.hass, rh_entity) if rh_entity else None
        if direct is not None:
            return direct
        ah = _float_state(self.hass, self.data[CONF_INDOOR_HUMIDITY])
        temp = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        return _relative_humidity_from_absolute(ah, temp)

    @property
    def indoor_rh(self):
        # Wird pro Durchlauf von mehreren Stellen gelesen (card_data, mold_assessment,
        # wall_rh/indoor_dew_point, eigene Sensor-Entity, Entfeuchter-Steuerung in extras.py) -
        # pro Durchlauf gecacht statt jedes Mal neu von hass.states.get abzuleiten.
        return self._per_round("indoor_rh", self._compute_indoor_rh)

    def _compute_outdoor_rh(self):
        rh_entity = self._external_rh_entity(CONF_OUTDOOR_RH)
        direct = _float_state(self.hass, rh_entity) if rh_entity else None
        if direct is not None:
            return direct
        ah = _float_state(self.hass, self.data[CONF_OUTDOOR_HUMIDITY])
        temp = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        return _relative_humidity_from_absolute(ah, temp)

    @property
    def outdoor_rh(self):
        return self._per_round("outdoor_rh", self._compute_outdoor_rh)

    @property
    def indoor_dew_point(self):
        def compute():
            temp = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
            return _dew_point(temp, self.indoor_rh)
        return self._per_round("indoor_dew_point", compute)

    @property
    def outdoor_dew_point(self):
        def compute():
            temp = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
            return _dew_point(temp, self.outdoor_rh)
        return self._per_round("outdoor_dew_point", compute)

    def _signed_temp_diff(self):
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        if indoor is None or outdoor is None:
            return None
        return indoor - outdoor

    @property
    def co2(self):
        entity_id = self.data.get(CONF_CO2)
        return _float_state(self.hass, entity_id) if entity_id else None

    @property
    def air_quality(self):
        co2 = self.co2
        if co2 is None:
            return None
        if co2 >= CO2_HIGH:
            return "schlecht"
        if co2 >= CO2_ELEVATED:
            return "mäßig"
        return "gut"

    @property
    def u_value(self):
        return U_VALUES.get(self.data.get(CONF_BUILDING, DEFAULT_BUILDING), 1.0)

    def _compute_wall_temperature(self):
        indoor = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
        outdoor = _float_state(self.hass, self.data[CONF_OUTDOOR_TEMP])
        if indoor is None or outdoor is None:
            return None
        if outdoor >= indoor:
            return indoor

        # 1D-Wärmeübergang mit Rsi; f_Rsi wird konservativ bei 0.70 begrenzt.
        temperature_factor = max(
            MIN_WALL_SURFACE_TEMPERATURE_FACTOR,
            1.0 - R_SI * self.u_value,
        )
        return outdoor + temperature_factor * (indoor - outdoor)

    @property
    def wall_temperature(self):
        """Konservative Schätzung der inneren Wandoberflächentemperatur.

        Wird pro Durchlauf von mehreren Stellen gelesen (card_data, mold_assessment,
        wall_rh/wall_dewpoint_margin, eigene Sensor-Entity) - pro Durchlauf gecacht.
        """
        return self._per_round("wall_temperature", self._compute_wall_temperature)

    @property
    def wall_rh(self):
        """Geschätzte relative Feuchte an der kalten Wandoberfläche."""
        def compute():
            indoor_temperature = _float_state(self.hass, self.data[CONF_INDOOR_TEMP])
            return _relative_humidity_at_surface(
                indoor_temperature,
                self.indoor_rh,
                self.wall_temperature,
            )
        return self._per_round("wall_rh", compute)

    @property
    def wall_dewpoint_margin(self):
        """Estimated temperature distance between wall surface and indoor dew point."""
        wall_t = self.wall_temperature
        dew = self.indoor_dew_point
        if wall_t is None or dew is None:
            return None
        return wall_t - dew

    @property
    def wall_condensation_risk(self):
        margin = self.wall_dewpoint_margin
        if margin is None:
            return "unbekannt"
        if margin <= 0:
            return "kondensation"
        if margin <= MOLD_DEWPOINT_MARGIN_CRITICAL:
            return "kritisch_nah"
        if margin <= 2:
            return "nah"
        return "sicher"

    @property
    def mold_assessment(self):
        """Aktuelle Schimmelbewertung; identische Werte werden nur einmal berechnet."""
        values = (
            self.wall_rh, self.wall_temperature, self.indoor_rh, self.indoor_dew_point,
            self.mold_minutes_today, self.mold_elevated_minutes_today, self.mold_rh_trend,
        )
        if values == self._mold_assessment_cache_key and self._mold_assessment_cache is not None:
            return self._mold_assessment_cache
        self._mold_assessment_cache_key = values
        self._mold_assessment_cache = assess_mold_risk(
            *values[:4], duration_high_minutes=values[4],
            duration_elevated_minutes=values[5], trend_rh_per_hour=values[6],
        )
        return self._mold_assessment_cache

    @property
    def mold_data_quality(self):
        a = self.mold_assessment
        if a.level == "unbekannt": return "unavailable"
        if a.wall_rh is None or a.wall_temperature is None or a.dew_point_margin is None: return "degraded"
        return "good"

    @property
    def recommendation_state(self):
        """Empfehlung ohne Minutenangabe - für den Zustand des Empfehlungssensors. Die Dauer
        schwankt beim Lüften oft minütlich um 1-2 Minuten; im Zustand erzeugte das hunderte
        Zustandswechsel pro Tag. Die Minuten stehen im Sensor "Empfohlene Dauer" und in den
        Benachrichtigungen (die weiter self.recommendation verwenden)."""
        return _MINUTES_IN_TEXT.sub("", self.recommendation)

    @property
    def mold_risk(self):
        return self.mold_assessment.level

    @property
    def mold_risk_display(self):
        """Schimmelstufe für den Sensor "Schimmelrisiko", mit Abwärts-Hysterese: eine höhere
        Stufe gilt sofort, eine niedrigere erst, wenn sie MOLD_LEVEL_DOWNGRADE_MINUTES lang
        ununterbrochen anliegt. Ohne das sprang die Anzeige an einer Stufengrenze teils
        minütlich hin und her. Die Lüftungsentscheidung nutzt weiter mold_risk (ungeglättet),
        damit z. B. die Pause nach erfolgreichem Lüften nicht künstlich verzögert wird."""
        raw = self.mold_risk
        shown = self._mold_level_shown
        rank = MOLD_LEVEL_RANK
        if shown is None or raw not in rank or shown not in rank or rank[raw] >= rank[shown]:
            self._mold_level_shown = raw
            self._mold_lower_since = None
            return raw
        now = dt_util.now()
        if self._mold_lower_since is None:
            self._mold_lower_since = now
        if now - self._mold_lower_since >= timedelta(minutes=MOLD_LEVEL_DOWNGRADE_MINUTES):
            self._mold_level_shown = raw
            self._mold_lower_since = None
            return raw
        return shown

    @property
    def sun_data(self):
        info = self._sun_info()
        if info is None:
            return None
        return {"elevation": info[0], "azimuth": info[1]}

    def _compute_context_model(self):
        wind, angle, temp_diff = self._context()
        ach, key = self._model_ach(wind, angle, temp_diff)
        return {"ach": round(ach, 2), "bucket": key}

    @property
    def context_model(self):
        """Geschätzter Luftwechsel für die aktuelle Wind-/Winkel-/Temperatur-Kombination.

        Pro Durchlauf (siehe _notify_round) nur einmal berechnet, nicht pro Sensor-Entity neu -
        jede Raum-Sensor-Entity liest diesen Wert sonst einzeln.
        """
        return self._per_round("context_model", self._compute_context_model)