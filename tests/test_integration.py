"""Tests der Home-Assistant-Integration (Config Flow, Entities, Ventilansteuerung)."""

from __future__ import annotations

from datetime import timedelta
import importlib
import logging
import math
import time
from unittest.mock import MagicMock, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.lernende_heizung import trv as trv_mod
from custom_components.lernende_heizung.const import (
    CONF_AREA,
    CONF_AWAY,
    CONF_COMFORT,
    CONF_ECO_DELTA,
    CONF_RAD_KW,
    CONF_OUTDOOR,
    CONF_SCHEDULE,
    CONF_SOFI,
    CONF_SUN,
    CONF_SUPPLY,
    CONF_SUPPLY_ZONE,
    CONF_TEMP,
    CONF_TRVS,
    CONF_WINDOWS,
    CONF_ZONE_ID,
    CONF_ZONE_NAME,
    CONF_ZONES,
    DOMAIN,
    SENSOR_STALE_S,
)
from custom_components.lernende_heizung.coordinator import _num
from custom_components.lernende_heizung.core.controller import Decision
from custom_components.lernende_heizung.diagnostics import async_get_config_entry_diagnostics

ZONE = {
    CONF_ZONE_ID: "bad", CONF_ZONE_NAME: "Bad", CONF_TEMP: "sensor.bad_temp", CONF_TRVS: ["climate.bad"],
    CONF_WINDOWS: ["binary_sensor.fenster_bad"], CONF_COMFORT: 23.5, CONF_ECO_DELTA: 2.0, CONF_AWAY: 17.0,
    CONF_SCHEDULE: "immer", CONF_RAD_KW: 0.65, CONF_AREA: 7.3,
}


def _trv(hass: HomeAssistant, name: str) -> None:
    """Sonoff-TRVZB-Gerät wie von Zigbee2MQTT angelegt."""
    mqtt = MockConfigEntry(domain="mqtt")
    mqtt.add_to_hass(hass)
    dev = dr.async_get(hass).async_get_or_create(config_entry_id=mqtt.entry_id, identifiers={("mqtt", name)}, name=name)
    reg = er.async_get(hass)
    reg.async_get_or_create("climate", "mqtt", f"{name}_climate", device_id=dev.id, suggested_object_id=name, config_entry=mqtt)
    for key in ("valve_opening_degree", "valve_closing_degree", "external_temperature_input"):
        reg.async_get_or_create("number", "mqtt", f"{name}_{key}", device_id=dev.id, suggested_object_id=f"{name}_{key}", config_entry=mqtt)
        hass.states.async_set(f"number.{name}_{key}", "50")
    reg.async_get_or_create("select", "mqtt", f"{name}_temperature_sensor_select", device_id=dev.id,
                            suggested_object_id=f"{name}_temperature_sensor_select", config_entry=mqtt)
    hass.states.async_set(f"select.{name}_temperature_sensor_select", "internal", {"options": ["internal", "external"]})
    hass.states.async_set(f"climate.{name}", "heat", {"min_temp": 4, "max_temp": 35})


def _eid(hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_{key}")


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    _trv(hass, "bad")
    hass.states.async_set("sensor.bad_temp", "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={CONF_ZONES: [ZONE]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


# ----------------------------------------------------------------------------- Config Flow
async def test_config_flow_creates_entry(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.sonnensensor_illuminance", "1000", {"device_class": "illuminance"})
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "user"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["step_id"] == "zone"
    zone_in = {k: v for k, v in ZONE.items() if k != CONF_ZONE_ID}
    bad = await hass.config_entries.flow.async_configure(r["flow_id"], {**zone_in, CONF_SCHEDULE: "Montag früh"})
    assert bad["errors"] == {CONF_SCHEDULE: "invalid_schedule"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], zone_in)
    assert r["type"] is FlowResultType.MENU
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "finish"})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"][CONF_ZONES][0][CONF_ZONE_ID] == "bad"


async def test_options_add_and_remove_zone(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    _trv(hass, "schlafzimmer")
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "add_zone"})
    new = {**{k: v for k, v in ZONE.items() if k != CONF_ZONE_ID}, CONF_ZONE_NAME: "Schlafen", CONF_TRVS: ["climate.schlafzimmer"]}
    r = await hass.config_entries.options.async_configure(r["flow_id"], new)
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert [z[CONF_ZONE_ID] for z in entry.options[CONF_ZONES]] == ["bad", "schlafen"]
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "remove_zone"})
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"zone": "bad"})
    await hass.async_block_till_done()
    assert [z[CONF_ZONE_ID] for z in entry.options[CONF_ZONES]] == ["schlafen"]


# ----------------------------------------------------------------------------- Laufzeit
async def test_observe_then_control_window_and_master(hass: HomeAssistant, freezer) -> None:
    calls = async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        # Dienste der Fremd-Plattformen erst nach dem Setup ersetzen (Setup lädt climate/select selbst)
        async_mock_service(hass, "climate", "set_hvac_mode")
        temp_calls = async_mock_service(hass, "climate", "set_temperature")
        sel_calls = async_mock_service(hass, "select", "select_option")
        # Beobachtungsmodus: nichts wird geschrieben
        assert calls == []
        status = hass.states.get(_eid(hass, entry, "sensor", "bad_status"))
        assert status.state == "beobachten"
        climate = hass.states.get(_eid(hass, entry, "climate", "bad_climate"))
        assert climate.attributes["temperature"] == 23.5
        assert climate.attributes["current_temperature"] == 20.0

        # Zone aktiv schalten → Ventil wird gestellt (20 °C bei Ziel 23,5 → öffnen)
        await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
        await hass.async_block_till_done()
        opened = {c.data["entity_id"]: c.data["value"] for c in calls}
        assert opened["number.bad_valve_opening_degree"] > 0
        assert opened["number.bad_valve_opening_degree"] + opened["number.bad_valve_closing_degree"] == 100
        assert any(c.data["option"] == "external" for c in sel_calls)
        assert coord.zones["bad"].controlled

        # Fenster auf → nach 1 min zu
        calls.clear()
        hass.states.async_set("binary_sensor.fenster_bad", "on")
        freezer.tick(timedelta(seconds=61))
        await coord.async_refresh()
        await hass.async_block_till_done()
        last = {c.data["entity_id"]: c.data["value"] for c in calls}
        assert last["number.bad_valve_opening_degree"] == 0
        assert hass.states.get(_eid(hass, entry, "sensor", "bad_status")).state == "fenster"

        # Hauptschalter aus → TRV bekommt die Kontrolle zurück (mit eigenem Fühler)
        calls.clear()
        hass.states.async_set("select.bad_temperature_sensor_select", "external", {"options": ["internal", "external"]})
        await hass.services.async_call("switch", "turn_off", {"entity_id": _eid(hass, entry, "switch", "master")}, blocking=True)
        await hass.async_block_till_done()
        last = {c.data["entity_id"]: c.data["value"] for c in calls}
        assert last["number.bad_valve_opening_degree"] == 100 and last["number.bad_valve_closing_degree"] == 100
        assert temp_calls and not coord.zones["bad"].controlled
        assert sel_calls[-1].data["option"] == "internal"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def _activate(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
    await hass.async_block_till_done()


async def _tick(hass: HomeAssistant, freezer, coord, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    hass.states.async_set("sensor.bad_temp", "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"},
                          force_update=True)
    await coord.async_refresh()
    await hass.async_block_till_done()


async def test_doors_open_pauses_learning(hass: HomeAssistant, freezer) -> None:
    """Schalter „Türen offen“ (nur von Hand): Lernen pausiert bis 1 h nach dem Ausschalten, geregelt wird normal
    weiter. Er geht nicht von selbst aus; nach 12 h steht ein Hinweis in der Problemliste."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    await _activate(hass, entry)
    doors = {"entity_id": "switch.tueren_offen_lh"}

    def pause() -> str | None:
        return hass.states.get("sensor.bad_erklaerung_lh").attributes["lernpause"]

    async def call(service: str) -> None:
        await hass.services.async_call("switch", service, doors, blocking=True)
        await hass.async_block_till_done()

    assert hass.states.get("switch.tueren_offen_lh").state == "off" and pause() is None
    await call("turn_on")
    assert "Türen" in pause()
    assert hass.states.get("sensor.bad_status_lh").state == "komfort"  # heizt weiter (kein Fenster-Betrieb)
    assert coord.zones["bad"].valve_pct > 0
    assert hass.states.get("switch.tueren_offen_lh").attributes["seit"]
    frozen: list[bool] = []
    ctl = coord.zones["bad"].controller
    orig_observe = ctl.observe

    def observe(*a, freeze_d=False, **kw):
        frozen.append(freeze_d)
        return orig_observe(*a, freeze_d=freeze_d, **kw)

    ctl.observe = observe
    await _tick(hass, freezer, coord, 300)
    assert frozen and not frozen[-1]  # Türen offen: Störgröße führt nach (Modell stimmt dann nicht)
    await call("turn_off")
    await _tick(hass, freezer, coord, 30 * 60)
    assert "Türen" in pause()  # Luft braucht nach dem Schließen noch eine Weile
    assert frozen[-1]  # … und so lange ist die Störgröße eingefroren (klingt ab)
    await _tick(hass, freezer, coord, 31 * 60)
    assert "Türen" not in (pause() or "")  # (Test-TRV übernimmt Stellungen nicht → „Ventil unsicher“ ist hier normal)
    # übersteht einen Neustart
    await call("turn_on")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    assert hass.states.get("switch.tueren_offen_lh").state == "on"
    # vergessen: bleibt an, aber nach 12 h ein Hinweis
    assert not hass.states.get("binary_sensor.bad_problem_lh").attributes["probleme"]
    await _tick(hass, freezer, coord, 12 * 3600)
    assert hass.states.get("switch.tueren_offen_lh").state == "on"
    assert any("Türen offen" in p for p in hass.states.get("binary_sensor.bad_problem_lh").attributes["probleme"])
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["tueren_offen"]["schalter"] is True
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_window_counts_only_after_one_minute(hass: HomeAssistant, freezer) -> None:
    """Kurz rausgehen (Tür < 1 min offen): Ventil bleibt, Lernen läuft weiter. Erst ab 1 min gilt sie als offen."""
    calls = async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        async_mock_service(hass, "climate", "set_hvac_mode")
        async_mock_service(hass, "select", "select_option")
        await _activate(hass, entry)
        z = coord.zones["bad"]
        opened = z.valve_pct
        assert opened > 0
        calls.clear()
        hass.states.async_set("binary_sensor.fenster_bad", "on")
        await _tick(hass, freezer, coord, 20)
        assert not z.window_open and z.valve_pct == opened
        assert not any(c.data["value"] == 0 and "opening" in c.data["entity_id"] for c in calls)
        hass.states.async_set("binary_sensor.fenster_bad", "off")
        await _tick(hass, freezer, coord, 20)
        assert z.learner.blocked_until < dt_util.utcnow().timestamp()  # kein Lernstopp
        # diesmal länger offen: nach 1 min (Timer, kein Regeltakt nötig) → zu
        hass.states.async_set("binary_sensor.fenster_bad", "on")
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=65))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert z.window_open and z.valve_pct == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_valve_stays_closed_15_min_after_window(hass: HomeAssistant, freezer) -> None:
    """Nach dem Lüften wärmt sich die Luft aus Wänden und Möbeln selbst wieder auf – sofort heizen
    überheizt. Deshalb 15 min zu lassen, danach sofort wieder regeln (nicht auf den Ventil-Takt warten)."""
    async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        async_mock_service(hass, "climate", "set_hvac_mode")
        async_mock_service(hass, "select", "select_option")
        await _activate(hass, entry)
        z = coord.zones["bad"]
        hass.states.async_set("binary_sensor.fenster_bad", "on")
        await _tick(hass, freezer, coord, 120)
        assert z.valve_pct == 0
        hass.states.async_set("binary_sensor.fenster_bad", "off")
        await _tick(hass, freezer, coord, 5)
        for _ in range(2):  # 10 min nach dem Schließen: noch zu
            await _tick(hass, freezer, coord, 300)
            assert z.valve_pct == 0 and z.decision.reason == "fenster"
        assert "Nach dem Lüften" in hass.states.get("sensor.bad_erklaerung_lh").state
        await _tick(hass, freezer, coord, 360)  # > 15 min
        assert z.decision.reason != "fenster" and z.valve_pct > 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def _air(hass: HomeAssistant, freezer, coord, seconds: float, temp: float) -> None:
    """Regeltakt mit vorgegebener Raumtemperatur."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    hass.states.async_set("sensor.bad_temp", f"{temp:.2f}", {"unit_of_measurement": "°C", "device_class": "temperature"},
                          force_update=True)
    await coord.async_refresh()
    await hass.async_block_till_done()


async def _aired(hass: HomeAssistant, freezer, coord) -> None:
    """Bad bei 23,0 °C, dann 7 min kräftig gelüftet (Luft fällt auf 19,0 °C)."""
    for _ in range(3):
        await _air(hass, freezer, coord, 300, 23.0)
    hass.states.async_set("binary_sensor.fenster_bad", "on")
    await _air(hass, freezer, coord, 120, 22.0)
    await _air(hass, freezer, coord, 300, 19.0)
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    await _air(hass, freezer, coord, 5, 19.0)


def _spy_freeze(ctl) -> list[bool]:
    frozen: list[bool] = []
    orig_observe = ctl.observe

    def observe(*a, freeze_d=False, **kw):
        frozen.append(freeze_d)
        return orig_observe(*a, freeze_d=freeze_d, **kw)

    ctl.observe = observe
    return frozen


async def test_disturbance_frozen_until_air_recovered(hass: HomeAssistant, freezer) -> None:
    """Nach kräftigem Lüften wärmt sich die Luft über 1–2 h aus Wänden und Möbeln wieder auf. Das ist keine
    Zusatzwärme: Die Störgröße bleibt eingefroren und das Lernen pausiert, bis die Luft fast wieder so warm ist
    wie vor dem Öffnen (live 05.11.: nach 30 min lief d auf +0,6, Ventil nachts gedrosselt). Übersteht einen
    Neustart."""
    async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        async_mock_service(hass, "climate", "set_hvac_mode")
        async_mock_service(hass, "select", "select_option")
        await _activate(hass, entry)
        await _aired(hass, freezer, coord)
        z = coord.zones["bad"]
        z.controller.d = 0.0  # vor dem Lüften keine Zusatzwärme
        frozen = _spy_freeze(z.controller)
        rebound = lambda m: 23.0 - 4.0 * math.exp(-m / 25)  # noqa: E731 – Minuten nach dem Schließen
        for m in range(5, 65, 5):
            await _air(hass, freezer, coord, 300, rebound(m))
        assert frozen[-1]  # 1 h danach, Luft noch 0,4 K kälter als vorher
        assert abs(z.controller.d) < 0.05  # Aufwärmen ist keine Zusatzwärme
        assert "Fenster" in hass.states.get("sensor.bad_erklaerung_lh").attributes["lernpause"]
        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["zonen"]["bad"]["lueften_erholt_bis"] == pytest.approx(23.0, abs=0.05)
        # Neustart mitten in der Erholung
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coord = entry.runtime_data
        z = coord.zones["bad"]
        frozen = _spy_freeze(z.controller)
        await _air(hass, freezer, coord, 300, rebound(65))
        assert frozen[-1]
        for m in range(70, 95, 5):  # ab ~75 min weniger als 0,2 K unter vorher → wieder normal
            await _air(hass, freezer, coord, 300, rebound(m))
        assert not frozen[-1]
        assert "Fenster" not in (hass.states.get("sensor.bad_erklaerung_lh").attributes["lernpause"] or "")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_air_recovery_waits_at_most_two_hours(hass: HomeAssistant, freezer) -> None:
    """Wird die Luft nach dem Lüften nicht mehr so warm wie vorher (z. B. war es vorher von der Sonne zu warm),
    endet das Einfrieren spätestens 2 h nach dem Schließen."""
    async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        async_mock_service(hass, "climate", "set_hvac_mode")
        async_mock_service(hass, "select", "select_option")
        await _activate(hass, entry)
        await _aired(hass, freezer, coord)
        frozen = _spy_freeze(coord.zones["bad"].controller)
        for _ in range(23):  # bleibt bei 21,5 – bis 1 h 55 min eingefroren
            await _air(hass, freezer, coord, 300, 21.5)
        assert frozen[-1]
        await _air(hass, freezer, coord, 600, 21.5)
        assert not frozen[-1]
    assert await hass.config_entries.async_unload(entry.entry_id)


def test_climate_without_deprecated_temperature_api(caplog) -> None:
    """HA 2026.11 meldet die alten Namen (temperature_unit, current_temperature, target_temperature) als veraltet –
    ab 2027.11 gehen sie nicht mehr. Ältere HA-Versionen kennen nur die alten (dort ist der Test immer grün)."""
    from custom_components.lernende_heizung import climate as climate_mod

    with caplog.at_level(logging.WARNING):
        importlib.reload(climate_mod)  # die Warnung kommt beim Anlegen der Klasse
    assert not [r.getMessage() for r in caplog.records if "deprecated" in r.getMessage()]


async def test_new_zigbee2mqtt_sensor_names(hass: HomeAssistant) -> None:
    """Zigbee2MQTT nennt die Fühlerwahl inzwischen local_temperature/remote_temperature."""
    async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        opts = {"options": ["local_temperature", "remote_temperature", "remote_source_offline"]}
        hass.states.async_set("select.bad_temperature_sensor_select", "local_temperature", opts)
        async_mock_service(hass, "climate", "set_hvac_mode")
        async_mock_service(hass, "climate", "set_temperature")
        sel_calls = async_mock_service(hass, "select", "select_option")
        await _activate(hass, entry)
        assert [c.data["option"] for c in sel_calls] == ["remote_temperature"]
        hass.states.async_set("select.bad_temperature_sensor_select", "remote_temperature", opts)
        await hass.services.async_call("switch", "turn_off", {"entity_id": _eid(hass, entry, "switch", "master")}, blocking=True)
        await hass.async_block_till_done()
        assert sel_calls[-1].data["option"] == "local_temperature"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_room_temperature_resent_every_30_min(hass: HomeAssistant, freezer) -> None:
    """Der Kopf soll den externen Fühler nicht für ausgefallen halten, nur weil die Temperatur gleich bleibt."""
    calls = async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        async_mock_service(hass, "climate", "set_hvac_mode")
        async_mock_service(hass, "select", "select_option")
        await _activate(hass, entry)
        ext = "number.bad_external_temperature_input"
        hass.states.async_set(ext, "20.0")  # Kopf hat den Wert übernommen
        calls.clear()
        await _tick(hass, freezer, coord, 600)
        assert not [c for c in calls if c.data["entity_id"] == ext]
        for _ in range(4):
            await _tick(hass, freezer, coord, 300)
        assert [c for c in calls if c.data["entity_id"] == ext]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_explanation_shows_commanded_valve(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        async_mock_service(hass, "climate", "set_hvac_mode")
        async_mock_service(hass, "select", "select_option")
        await _activate(hass, entry)
        z = entry.runtime_data.zones["bad"]
        assert f"Ventil {z.valve_pct} %" in hass.states.get("sensor.bad_erklaerung_lh").state
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_learning_pause_names_real_reason(hass: HomeAssistant) -> None:
    """Nach Sommer → Winter stand „Fenster war gerade offen“, obwohl kein Fenster offen war."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    season = {"entity_id": _eid(hass, entry, "select", "season")}
    await hass.services.async_call("select", "select_option", {**season, "option": "sommer"}, blocking=True)
    await hass.services.async_call("select", "select_option", {**season, "option": "winter"}, blocking=True)
    await hass.async_block_till_done()
    assert coord.heating_season
    pause = hass.states.get("sensor.bad_erklaerung_lh").attributes["lernpause"]
    assert pause and "Fenster" not in pause
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cold_pipe_pauses_learning(hass: HomeAssistant, freezer) -> None:
    """Ventil offen, Rohrfühler bleibt kalt → unklar, ob Wärme ankommt → nicht lernen (sonst hielte das
    Modell die Heizkörper für schwach). Ein Fühler, der nie Vorlauf gezeigt hat, meldet keinen kalten Kessel."""
    async_mock_service(hass, "number", "set_value")
    _trv(hass, "bad")
    hass.states.async_set("climate.bad", "heat", {"hvac_action": "heating", "min_temp": 4, "max_temp": 35})
    hass.states.async_set("number.bad_valve_opening_degree", "80")
    hass.states.async_set("sensor.bad_temp", "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    hass.states.async_set("sensor.rohr", "20.5", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.aussen", "2.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN,
                            data={CONF_ZONES: [ZONE], CONF_SUPPLY: "sensor.rohr", CONF_SUPPLY_ZONE: "bad",
                                  CONF_OUTDOOR: "sensor.aussen"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    for _ in range(12):  # 60 min
        freezer.tick(timedelta(minutes=5))
        for eid, val in (("sensor.rohr", "20.5"), ("sensor.bad_temp", "20.0")):
            hass.states.async_set(eid, val, {"unit_of_measurement": "°C", "device_class": "temperature"}, force_update=True)
        await coord.async_refresh()
        await hass.async_block_till_done()
    assert coord.zones["bad"].learner.samples <= 1  # nur die Viertelstunde, bevor das Rohr als kalt gilt
    # pausiert, aber Speichermasse/Heizkörper laufen weiter (sonst stimmen sie nach der Pause nicht)
    assert coord.zones["bad"].learner.last_ts == dt_util.utcnow().timestamp()
    expl = hass.states.get("sensor.bad_erklaerung_lh")
    assert "Rohr" in expl.attributes["lernpause"]
    assert not coord.supply.heat_missing(dt_util.utcnow().timestamp())
    assert "Fühler" in hass.states.get("sensor.vorlauf_lh").attributes["rohrfuehler_status"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_broken_outdoor_sensor_is_ignored_and_shown(hass: HomeAssistant, freezer) -> None:
    """Live Dez. 2026: Außenfühler −5,7 °C, Wetterdienst +5,6 °C – der Versatz hatte −10 K gelernt."""
    async_mock_service(hass, "number", "set_value")
    _trv(hass, "bad")
    hass.states.async_set("sensor.bad_temp", "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    hass.states.async_set("sensor.garten", "-5.7", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("weather.dwd", "cloudy", {"temperature": 5.6})
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={
        CONF_ZONES: [ZONE], "outdoor_sensor": "sensor.garten", "weather_entity": "weather.dwd"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    coord.fusion.restore({"bias": [-9.7] * 24, "count": [1150] * 24})  # Stand aus 0.12.3
    freezer.tick(timedelta(minutes=5))
    await coord.async_refresh()
    await hass.async_block_till_done()
    st = hass.states.get("sensor.aussentemperatur_lh")
    assert float(st.state) == 5.6
    assert st.attributes["aussenfuehler"] == -5.7
    assert st.attributes["aussenfuehler_status"].startswith("zählt nicht")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_preset_ends_manual_heat_mode(hass: HomeAssistant) -> None:
    """Im Modus „Heizen“ hatte die Wahl Komfort/Eco/Weg keine Wirkung – jetzt geht es zurück auf Automatik."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    cid = _eid(hass, entry, "climate", "bad_climate")
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": cid, "hvac_mode": "heat"}, blocking=True)
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 20.0}, blocking=True)
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "eco"}, blocking=True)
    await hass.async_block_till_done()
    st = hass.states.get(cid)
    assert st.state == "auto" and st.attributes["temperature"] == 21.5
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_temperature_change_lasts_without_schedule_change(hass: HomeAssistant, freezer) -> None:
    """Zeitplan „immer“: Es gibt keinen Wechsel, an dem die Änderung enden könnte – vorher fiel sie nach
    4 h stillschweigend zurück. Jetzt bleibt sie (auch über einen Neustart) bis Preset/Modus/Anwesenheit."""
    freezer.move_to(dt_util.start_of_local_day() + timedelta(hours=9))  # die Änderung gilt bis 0 Uhr – abends gestartet
    # lief der Test über Mitternacht und schlug fehl (je nach Uhrzeit des Testlaufs)
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    cid = _eid(hass, entry, "climate", "bad_climate")
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 22.0}, blocking=True)
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=5))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 22.0
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 22.0
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "none"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 23.5
    assert await hass.config_entries.async_unload(entry.entry_id)


SCHLAFEN = {
    CONF_ZONE_ID: "schlafen", CONF_ZONE_NAME: "Schlafen", CONF_TEMP: "sensor.schlafen_temp", CONF_TRVS: ["climate.schlafzimmer"],
    CONF_WINDOWS: [], CONF_COMFORT: 21.0, CONF_ECO_DELTA: 2.0, CONF_AWAY: 17.0, CONF_SCHEDULE: "immer",
    CONF_RAD_KW: 1.35, CONF_AREA: 18.5,
}


async def _setup_sofi(hass: HomeAssistant) -> MockConfigEntry:
    """Bad mit Sofi-Temperatur 25 °C, Schlafen ohne (bleibt wie immer)."""
    _trv(hass, "bad")
    _trv(hass, "schlafzimmer")
    for eid in ("sensor.bad_temp", "sensor.schlafen_temp"):
        hass.states.async_set(eid, "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={CONF_ZONES: [{**ZONE, CONF_SOFI: 25.0}, SCHLAFEN]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_sofi_mode(hass: HomeAssistant) -> None:
    """Sofi-Modus an: gewählte Räume auf ihre Sofi-Temperatur (Absenkung im gleichen Abstand), andere bleiben.
    Sofi gewinnt über Abwesend/Urlaub (sie ist ja da); „Heizen“ (feste Temperatur) bleibt. Aus → wie vorher."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup_sofi(hass)
    bad, schlafen = "climate.bad_lh", "climate.schlafen_lh"
    sofi = {"entity_id": "switch.sofi_lh"}

    def soll(eid: str) -> float:
        return hass.states.get(eid).attributes["temperature"]

    async def call(domain: str, service: str, data: dict) -> None:
        await hass.services.async_call(domain, service, data, blocking=True)
        await hass.async_block_till_done()

    assert (soll(bad), soll(schlafen)) == (23.5, 21.0)
    await call("switch", "turn_on", sofi)
    assert hass.states.get("switch.sofi_lh").state == "on"
    assert (soll(bad), soll(schlafen)) == (25.0, 21.0)
    assert hass.states.get(bad).attributes["sofi"] is True and "sofi" not in hass.states.get(schlafen).attributes
    assert "Sofi" in hass.states.get("sensor.bad_erklaerung_lh").state
    await call("climate", "set_preset_mode", {"entity_id": bad, "preset_mode": "eco"})
    assert soll(bad) == 23.0
    await call("climate", "set_preset_mode", {"entity_id": bad, "preset_mode": "none"})
    # Abwesend: Sofi-Räume bleiben warm, die anderen senken ab
    await call("select", "select_option", {"entity_id": "select.anwesenheit_lh", "option": "abwesend"})
    assert (soll(bad), soll(schlafen)) == (25.0, 17.0)
    await call("switch", "turn_off", sofi)
    assert (soll(bad), soll(schlafen)) == (17.0, 17.0)
    await call("select", "select_option", {"entity_id": "select.anwesenheit_lh", "option": "zuhause"})
    # von Hand verstellte Temperatur endet mit dem Umschalten (neue Situation), „Heizen“ bleibt
    await call("climate", "set_temperature", {"entity_id": bad, "temperature": 24.0})
    await call("switch", "turn_on", sofi)
    assert soll(bad) == 25.0
    await call("climate", "set_hvac_mode", {"entity_id": bad, "hvac_mode": "heat"})
    await call("climate", "set_temperature", {"entity_id": bad, "temperature": 20.0})
    await call("switch", "turn_off", sofi)
    await call("switch", "turn_on", sofi)
    assert soll(bad) == 20.0
    # übersteht einen Neustart
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("switch.sofi_lh").state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_sofi_temperature_in_zone_settings(hass: HomeAssistant) -> None:
    """Sofi-Temperatur wird je Zone unter „Zone bearbeiten“ eingestellt; leer = Raum bleibt wie immer."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "edit_zone"})
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"zone": "bad"})
    assert CONF_SOFI in r["data_schema"].schema
    form = {k: v for k, v in ZONE.items() if k != CONF_ZONE_ID}
    r = await hass.config_entries.options.async_configure(r["flow_id"], {**form, CONF_SOFI: 24.5})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_ZONES][0][CONF_SOFI] == 24.5
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_climate_modes_and_override(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    cid = _eid(hass, entry, "climate", "bad_climate")
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 22.0}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 22.0
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "eco"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 21.5
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": cid, "hvac_mode": "off"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).state == "off"
    # Anwesenheit „abwesend" → Abwesenheitstemperatur
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": cid, "hvac_mode": "auto"}, blocking=True)
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "none"}, blocking=True)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": _eid(hass, entry, "select", "presence"), "option": "abwesend"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 17.0


async def test_hand_settings_end_at_midnight(hass: HomeAssistant, freezer) -> None:
    """Felix: Nur eine in Automatik verstellte Temperatur geht um 0 Uhr zurück – man sieht es. Preset, „Heizen“ und
    „Aus“ bleiben, wie eingestellt."""
    freezer.move_to(dt_util.as_utc(dt_util.now().replace(hour=19, minute=0, second=0, microsecond=0)))
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    cid = _eid(hass, entry, "climate", "bad_climate")
    sid = "sensor.bad_status_lh"
    expl = "sensor.bad_erklaerung_lh"
    await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
    await hass.async_block_till_done()
    auto_temp = hass.states.get(cid).attributes["temperature"]
    assert hass.states.get(cid).attributes["manuell"] is False

    async def midnight(hours: float = 5.1) -> None:
        freezer.tick(timedelta(hours=hours))
        hass.states.async_set("sensor.bad_temp", "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"})  # frisch
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    # Temperatur in Automatik verstellt → bis 0 Uhr, dann wieder Zeitplan
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 25.0}, blocking=True)
    await hass.async_block_till_done()
    a = hass.states.get(cid).attributes
    assert a["temperature"] == 25.0 and a["manuell"] is True and a["manuell_bis"] == "00:00"
    assert hass.states.get(sid).state == "manuell"
    assert hass.states.get(expl).state.startswith("Von Hand bis 0 Uhr")
    await midnight()  # 00:05
    a = hass.states.get(cid).attributes
    assert a["temperature"] == auto_temp and a["manuell"] is False and "manuell_bis" not in a
    assert hass.states.get(sid).state != "manuell" and coord.zones["bad"].override is None
    # „Heizen“ (feste Temperatur) bleibt über Mitternacht und HA-Neustart, bis man auf Automatik zurückstellt
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": cid, "hvac_mode": "heat"}, blocking=True)
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 22.5}, blocking=True)
    await hass.async_block_till_done()
    a = hass.states.get(cid).attributes
    assert hass.states.get(cid).state == "heat" and a["manuell"] is True and "manuell_bis" not in a
    assert hass.states.get(sid).state == "manuell"
    assert hass.states.get(expl).state.startswith("Von Hand bis auf Weiteres")
    await midnight(24)
    assert hass.states.get(cid).state == "heat" and hass.states.get(cid).attributes["temperature"] == 22.5
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    assert hass.states.get(cid).state == "heat" and hass.states.get(cid).attributes["temperature"] == 22.5
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": cid, "hvac_mode": "auto"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).state == "auto" and hass.states.get(cid).attributes["manuell"] is False
    # Preset („Weg“) bleibt ebenfalls, auch über Mitternacht und Neustart – bis „Plan“
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "away"}, blocking=True)
    await hass.async_block_till_done()
    a = hass.states.get(cid).attributes
    assert a["temperature"] == 17.0 and a["manuell"] is True and "manuell_bis" not in a
    await midnight(24)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    a = hass.states.get(cid).attributes
    assert a["preset_mode"] == "away" and a["temperature"] == 17.0 and a["manuell"] is True
    # … eine Temperatur obendrauf (Automatik) endet um 0 Uhr, das Preset danach weiter
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 19.5}, blocking=True)
    await hass.async_block_till_done()
    a = hass.states.get(cid).attributes
    assert a["temperature"] == 19.5 and a["manuell_bis"] == "00:00"
    await midnight(24)
    a = hass.states.get(cid).attributes
    assert a["preset_mode"] == "away" and a["temperature"] == 17.0 and a["manuell"] is True and "manuell_bis" not in a
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "none"}, blocking=True)
    await hass.async_block_till_done()
    a = hass.states.get(cid).attributes
    assert a["temperature"] == auto_temp and a["manuell"] is False
    # „Aus“ bleibt auch
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": cid, "hvac_mode": "off"}, blocking=True)
    await midnight(24)
    assert hass.states.get(cid).state == "off"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_presence_beats_lasting_hand_settings(hass: HomeAssistant) -> None:
    """Preset/„Heizen“ bleiben jetzt dauerhaft – „Abwesend“ muss trotzdem gewinnen (sonst hebelt ein vergessenes
    „Komfort“ den Urlaub aus), und der Status behauptet dann nicht „Von Hand“."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    cid = _eid(hass, entry, "climate", "bad_climate")
    presence = _eid(hass, entry, "select", "presence")
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "comfort"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 23.5 and hass.states.get(cid).attributes["manuell"] is True
    await hass.services.async_call("select", "select_option", {"entity_id": presence, "option": "abwesend"}, blocking=True)
    await hass.async_block_till_done()
    a = hass.states.get(cid).attributes
    assert a["temperature"] == 17.0 and a["manuell"] is False and hass.states.get("sensor.bad_status_lh").state != "manuell"
    assert not hass.states.get("sensor.bad_erklaerung_lh").state.startswith("Von Hand")
    await hass.services.async_call("select", "select_option", {"entity_id": presence, "option": "zuhause"}, blocking=True)
    await hass.async_block_till_done()
    a = hass.states.get(cid).attributes
    assert a["preset_mode"] == "comfort" and a["temperature"] == 23.5 and a["manuell"] is True
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_vacation_force_switch_survives_restart(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    force = _eid(hass, entry, "switch", "vac_force")
    assert hass.states.get(force).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": force}, blocking=True)
    await hass.async_block_till_done()
    await entry.runtime_data.store.async_save(entry.runtime_data._export())
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(force).state == "on" and entry.runtime_data.vac_force
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_emergency_valve_while_sensors_start(hass: HomeAssistant, freezer) -> None:
    """Live 10.10.: nach dem HA-Neustart war der Raumsensor noch nicht da → alle Ventile sofort auf 12 %."""
    calls = async_mock_service(hass, "number", "set_value")
    _trv(hass, "bad")
    hass.states.async_set("sensor.bad_temp", "unavailable")
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={CONF_ZONES: [ZONE]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
    await hass.async_block_till_done()
    valve = lambda: [c for c in calls if "valve_opening" in c.data["entity_id"]]  # noqa: E731
    assert valve() == []
    # bleibt der Sensor weg, gilt nach der Anlaufzeit die Notöffnung
    freezer.tick(timedelta(minutes=11))
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert valve() and hass.states.get("sensor.bad_status_lh").state == "kein_sensor"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_state_survives_restart(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    coord.zones["bad"].active = True
    coord.zones["bad"].energy_kwh = 12.5
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    z = entry.runtime_data.zones["bad"]
    assert z.active and z.energy_kwh >= 12.5

async def test_learned_state_saved_while_running(hass: HomeAssistant, hass_storage, freezer) -> None:
    """Bisher wurde im 5-min-Takt „verzögert gespeichert“ – HA verschob den Termin jedes Mal, geschrieben
    wurde nur beim Beenden. Jetzt landet der Stand auch ohne Neustart regelmäßig auf der Platte."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    key = f"{DOMAIN}.{entry.entry_id}"
    coord.zones["bad"].energy_kwh = 4.2
    for _ in range(4):  # 20 min Regeltakt
        freezer.tick(timedelta(minutes=5))
        await coord.async_refresh()
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
    assert hass_storage[key]["data"]["zones"]["bad"]["energy_kwh"] >= 4.2
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_trv_switched_off_is_taken_back(hass: HomeAssistant) -> None:
    """Kopf wird während der Regelung ausgeschaltet → sofort wieder Heizen, Problem, Lernpause."""
    async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        hvac_calls = async_mock_service(hass, "climate", "set_hvac_mode")
        hass.states.async_set("select.bad_temperature_sensor_select", "external", {"options": ["internal", "external"]})
        await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
        await hass.async_block_till_done()
        assert hvac_calls == []  # stand schon auf Heizen
        hass.states.async_set("climate.bad", "off", {"min_temp": 4, "max_temp": 35})
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert [c.data["hvac_mode"] for c in hvac_calls] == ["heat"]
        probs = hass.states.get("binary_sensor.bad_problem_lh").attributes["probleme"]
        assert any("Aus" in p for p in probs)
        assert coord.zones["bad"].valve_frac is None  # Stellung unsicher → nicht lernen
        # übernimmt der Kopf nicht, wird nicht bei jedem Takt erneut geschrieben
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert len(hvac_calls) == 1
        # wieder an → Meldung bleibt eine Weile als Hinweis, Lernen läuft weiter
        hass.states.async_set("climate.bad", "heat", {"min_temp": 4, "max_temp": 35})
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert coord.zones["bad"].valve_frac is not None
        assert any("wieder eingeschaltet" in p for p in hass.states.get("binary_sensor.bad_problem_lh").attributes["probleme"])
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_temperature_change_works_with_preset_and_presence(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    cid = _eid(hass, entry, "climate", "bad_climate")
    await hass.services.async_call("climate", "set_preset_mode", {"entity_id": cid, "preset_mode": "eco"}, blocking=True)
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 24.0}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 24.0  # vorher: blieb auf Eco (21,5)
    # Anwesenheitswechsel beendet die Übersteuerung
    await hass.services.async_call(
        "select", "select_option", {"entity_id": _eid(hass, entry, "select", "presence"), "option": "abwesend"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 17.0
    # Handbetrieb: neue Temperatur gilt sofort
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 22.0}, blocking=True)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": _eid(hass, entry, "select", "presence"), "option": "zuhause"}, blocking=True
    )
    await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": cid, "hvac_mode": "heat"}, blocking=True)
    await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 20.5}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(cid).attributes["temperature"] == 20.5
    assert await hass.config_entries.async_unload(entry.entry_id)


class _Planner:
    """Feste Vorgabe der Reglerplanung (der echte Regler liefert im Test-Aufbau nur 0 % oder 100 %). Filter, Handeingriff
    und Ventilbefehle bleiben echt – getestet wird die Verdrahtung zwischen Entscheidung und Ventil."""

    def __init__(self, valve: float) -> None:
        self.valve = valve

    def __call__(self, *args, **kwargs) -> Decision:
        return Decision(self.valve, self.valve, "komfort")


async def _planned_zone(hass: HomeAssistant, valve: float, temp: str = "23.5"):
    """Zone „Bad“ (Komfort 23,5 °C) im Regelbetrieb mit fester Planung; Ventil steht auf ``valve``."""
    calls = async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)  # setzt den Fühler selbst auf 20,0 °C → erst danach den gewünschten Wert
    hass.states.async_set("sensor.bad_temp", temp, {"unit_of_measurement": "°C", "device_class": "temperature"},
                          force_update=True)
    coord = entry.runtime_data
    plan = _Planner(valve)
    coord.zones["bad"].controller.decide = plan
    await _activate(hass, entry)

    def opening() -> list[float]:
        return [c.data["value"] for c in calls if c.data["entity_id"] == "number.bad_valve_opening_degree"]

    assert opening()[-1] == round(100 * valve)
    calls.clear()
    return entry, coord, plan, opening


async def test_hand_change_moves_valve_at_once(hass: HomeAssistant, freezer) -> None:
    """Live 12.11.2026: Felix stellt den Wohnzimmer-Sollwert von Hand herunter, das Ventil blieb bei 50 %, weil der
    Abstand von 20 min zwischen zwei Ventilbefehlen auch für Handeingriffe galt (nur ganz zu / ganz auf gingen sofort)."""
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry, coord, plan, opening = await _planned_zone(hass, 0.60)
        cid = _eid(hass, entry, "climate", "bad_climate")
        freezer.tick(timedelta(seconds=60))  # weit unter dem Mindestabstand von 20 min
        plan.valve = 0.37
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert opening() == []  # automatisch: Batterieschutz hält das Ventil (unverändert)
        await hass.services.async_call("climate", "set_temperature", {"entity_id": cid, "temperature": 22.0}, blocking=True)
        await hass.async_block_till_done()
        assert opening()[-1] == 37  # von Hand: sofort (beim Schließen erst kurz weiter auf, dann Ziel)
        # gilt nur für diesen einen Takt: danach schützt der Abstand wieder die Batterie
        opened = len(opening())
        freezer.tick(timedelta(seconds=60))
        plan.valve = 0.20
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert len(opening()) == opened
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("near", "far", "valve"),
    [
        # Soll 23,5 °C, Komfortband 23,4 … 23,8 °C. Anstiege über ~0,45 K je 6 min hält der Fühlerfilter als Sonnenspitze
        # fest → oben in zwei Schritten steigen lassen.
        ("23.9", "24.3", 0.37),  # 0,4 K über Soll: nah am Band – 0,8 K über Soll: weit außerhalb (> 0,3 K über 23,8)
        ("23.2", "23.0", 0.80),  # 0,3 K unter Soll: nah am Band – 0,5 K unter Soll: weit außerhalb (> 0,3 K unter 23,4)
    ],
)
async def test_valve_follows_after_5_min_when_room_far_off_band(
    hass: HomeAssistant, freezer, near: str, far: str, valve: float
) -> None:
    """Raum weit außerhalb des Komfortbands (mehr als 0,3 K jenseits der Grenzen): Ventil nach 5 statt 20 min nachführen."""
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry, coord, plan, opening = await _planned_zone(hass, 0.60)

        async def later(temp: str) -> None:
            plan.valve = valve
            freezer.tick(timedelta(seconds=360))  # mehr als 5, weniger als 20 min
            hass.states.async_set("sensor.bad_temp", temp, {"unit_of_measurement": "°C", "device_class": "temperature"},
                                  force_update=True)
            await coord.async_refresh()
            await hass.async_block_till_done()

        await later(near)  # nah am Band → wartet auf die 20 min
        assert opening() == []
        await later(far)
        assert opening()[-1] == round(100 * valve)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_vacation_with_and_without_return(hass: HomeAssistant, freezer) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    cid = _eid(hass, entry, "climate", "bad_climate")
    presence = _eid(hass, entry, "select", "presence")
    ret_eid = _eid(hass, entry, "datetime", "return_at")

    async def choose(option: str) -> None:
        await hass.services.async_call("select", "select_option", {"entity_id": presence, "option": option}, blocking=True)
        await hass.async_block_till_done()

    # alte Rückkehrzeit vom letzten Urlaub steht noch drin → darf nicht sofort auf „Zuhause“ springen
    coord.return_at = dt_util.utcnow() - timedelta(days=10)
    await choose("urlaub")
    assert coord.presence == "urlaub" and coord.return_at is None
    assert hass.states.get(cid).attributes["temperature"] == 17.0  # Urlaub ohne Rückkehr: abgesenkt
    # Rückkehr in 12 h: Absenken spart in der trägen Wohnung kaum etwas → bleibt warm, die Erklärung sagt warum
    async def set_return(back) -> None:
        await hass.services.async_call("datetime", "set_value", {"entity_id": ret_eid, "datetime": back}, blocking=True)
        await hass.async_block_till_done()

    await set_return(dt_util.utcnow() + timedelta(hours=12))
    assert coord.vac_setback is False
    assert hass.states.get(cid).attributes["temperature"] == 23.5
    assert hass.states.get(presence).attributes["urlaub_absenken"] is False
    explain = hass.states.get(_eid(hass, entry, "sensor", "bad_explain")).state
    assert "Absenken lohnt sich nicht (spart nur " in explain and "~" not in explain  # echter Wert, kein gerundetes „~5 %“
    assert coord.vac_frac < 0.05  # unter der Schwelle, sonst hieße es nicht „lohnt sich nicht“
    # Freigabe: auch bei wenig Ersparnis absenken – sofort, ohne neue Rückkehrzeit; wieder aus → warm halten
    force = _eid(hass, entry, "switch", "vac_force")
    await hass.services.async_call("switch", "turn_on", {"entity_id": force}, blocking=True)
    await hass.async_block_till_done()
    assert coord.vac_force and coord.vac_setback is True
    assert hass.states.get(cid).attributes["temperature"] == 17.0
    assert hass.states.get(presence).attributes["urlaub_absenken"] is True
    assert hass.states.get(presence).attributes["urlaub_freigegeben"] is True
    zone0 = coord.zones["bad"]
    assert zone0.vac_preheat_ts is not None and time.time() < zone0.vac_preheat_ts <= coord.return_at.timestamp()
    await hass.services.async_call("switch", "turn_off", {"entity_id": force}, blocking=True)
    await hass.async_block_till_done()
    assert coord.vac_setback is False and hass.states.get(cid).attributes["temperature"] == 23.5
    # eine neue Rückkehrzeit mit eingeschalteter Freigabe: gleich abgesenkt
    await hass.services.async_call("switch", "turn_on", {"entity_id": force}, blocking=True)
    await set_return(dt_util.utcnow() + timedelta(hours=14))
    assert coord.vac_setback is True and coord.vac_frac < 0.05
    await hass.services.async_call("switch", "turn_off", {"entity_id": force}, blocking=True)
    await hass.async_block_till_done()
    assert coord.vac_setback is False
    # Rückkehrzeit wieder weg → unbegrenzt abgesenkt, die alte Entscheidung „warm halten“ gilt nicht mehr
    coord.return_at = None
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.vac_setback is None and hass.states.get(cid).attributes["temperature"] == 17.0
    # Rückkehr in 6 Wochen: lohnt sich → abgesenkt, spätester Vorheizstart vor der Rückkehr
    back = dt_util.utcnow() + timedelta(days=42)
    await set_return(back)
    zone = coord.zones["bad"]
    assert coord.vac_setback is True and coord.vac_frac >= 0.1
    assert hass.states.get(cid).attributes["temperature"] == 17.0
    assert zone.vac_preheat_ts is not None and time.time() < zone.vac_preheat_ts < back.timestamp()
    assert coord.target_at(zone, back.timestamp() + 60).setpoint == 23.5
    # Vorheizstart erreicht: ab jetzt gilt der Zeitplan (volle Leistung bis warm), Status „vorheizen“
    await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
    zone.vac_preheat_ts = time.time()
    freezer.tick(timedelta(minutes=5))
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert zone.vac_preheating
    assert hass.states.get(cid).attributes["temperature"] == 23.5
    assert hass.states.get(_eid(hass, entry, "sensor", "bad_status")).state == "vorheizen"
    assert hass.states.get(_eid(hass, entry, "sensor", "bad_explain")).state.startswith("Heizt vor: 23,5 °C ab ")
    # Vorheizen zielt auf das, was zur Rückkehr gilt – auch wenn jetzt laut Zeitplan Eco-Zeit ist
    with patch.object(zone, "schedule", MagicMock(is_comfort=lambda local: local.timestamp() >= back.timestamp())):
        now_target = coord.target_at(zone, time.time())
    assert (now_target.setpoint, now_target.comfort) == (23.5, True)
    # Rückkehr eine Woche später (Flug verschoben): Vorheizen abgebrochen, wieder abgesenkt, neu geplant
    back += timedelta(days=7)
    await set_return(back)
    assert not zone.vac_preheating and hass.states.get(cid).attributes["temperature"] == 17.0
    assert zone.vac_preheat_ts is not None and time.time() < zone.vac_preheat_ts < back.timestamp()
    # eine Stunde nach der Rückkehr automatisch wieder „Zuhause“, Urlaubsentscheidung vergessen
    freezer.move_to(back + timedelta(hours=1, minutes=5))
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.presence == "zuhause" and coord.vac_setback is None and not zone.vac_preheating
    assert hass.states.get(cid).attributes["temperature"] == 23.5
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_vacation_goal_stays_when_room_has_cooled(hass: HomeAssistant, freezer) -> None:
    """Das Ziel fürs Vorheizen wird beim Eintragen der Rückkehr festgelegt und gilt beim stündlichen Nachrechnen
    weiter. Vorher leitete jede Nachrechnung es neu aus „ab jetzt durchheizen“ ab: Im ausgekühlten Raum sank es mit,
    und der Start rutschte nach hinten (live 10.11.2026). Schafft der Raum das Ziel nicht mehr rechtzeitig → sofort."""
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    zone = coord.zones["bad"]
    for _ in range(2):  # Bad ist warm
        await _air(hass, freezer, coord, 1800, 23.5)
    await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "vac_force")}, blocking=True)
    await hass.services.async_call("select", "select_option",
                                   {"entity_id": _eid(hass, entry, "select", "presence"), "option": "urlaub"}, blocking=True)
    await hass.services.async_call("datetime", "set_value", {"entity_id": _eid(hass, entry, "datetime", "return_at"),
                                                             "datetime": dt_util.utcnow() + timedelta(hours=8)}, blocking=True)
    await hass.async_block_till_done()
    assert coord.vac_setback is True and not zone.vac_preheating
    assert zone.vac_preheat_ts is not None and zone.vac_preheat_ts > time.time()
    # Das Bad kühlt aus. Nachgerechnet wird stündlich und vor dem Einlesen der Raumtemperatur, der Messwert aus _air
    # zählt erst im Takt danach – die ersten beiden Nachrechnungen sehen also noch den warmen Raum.
    for _ in range(2):
        await _air(hass, freezer, coord, 3700, 18.0)
        assert not zone.vac_preheating
    await _air(hass, freezer, coord, 3700, 18.0)
    assert zone.vac_preheating  # schafft das Ziel bis zur Rückkehr nicht mehr → heizt sofort, statt das Ziel zu senken
    assert zone.vac_goal is not None and zone.vac_goal > 22.0
    assert coord._export()["zones"]["bad"]["vac_goal"] == zone.vac_goal  # übersteht einen Neustart
    # neue Rückkehrzeit: neues Ziel
    await hass.services.async_call("datetime", "set_value", {"entity_id": _eid(hass, entry, "datetime", "return_at"),
                                                             "datetime": dt_util.utcnow() + timedelta(days=30)}, blocking=True)
    await hass.async_block_till_done()
    assert not zone.vac_preheating and zone.vac_goal == pytest.approx(23.4)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_heating_limit_has_hysteresis(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    for mean, winter in ((16.3, True), (16.6, False), (16.0, False), (15.6, False), (15.4, True), (16.4, True)):
        coord.t_out_mean24 = mean
        with patch.object(coord.fusion, "update", return_value=None):  # kein Außenwert → Mittel bleibt stehen
            await coord.async_refresh()
        assert coord.heating_season is winter, mean
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_stale_room_sensor_counts_as_missing(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set("sensor.raum", "21.0")
    assert _num(hass, "sensor.raum", SENSOR_STALE_S) == 21.0
    freezer.tick(timedelta(seconds=SENSOR_STALE_S + 60))  # Batterie leer: keine Meldung mehr
    assert _num(hass, "sensor.raum", SENSOR_STALE_S) is None
    assert _num(hass, "sensor.raum") == 21.0  # ohne Altersgrenze (z. B. Außenfühler) weiter nutzbar


async def test_season_switch_closes_valves_and_pauses_learning(hass: HomeAssistant) -> None:
    calls = async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        async_mock_service(hass, "climate", "set_hvac_mode")
        # TRV steht schon auf externem Fühler → kein Aufruf des (hier echten) select-Dienstes nötig
        hass.states.async_set("select.bad_temperature_sensor_select", "external", {"options": ["internal", "external"]})
        await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get(_eid(hass, entry, "binary_sensor", "heating_season")).state == "on"

        # Sommer: Ventil zu, Lernen pausiert
        calls.clear()
        await hass.services.async_call(
            "select", "select_option", {"entity_id": _eid(hass, entry, "select", "season"), "option": "sommer"}, blocking=True
        )
        await hass.async_block_till_done()
        last = {c.data["entity_id"]: c.data["value"] for c in calls}
        assert last["number.bad_valve_opening_degree"] == 0
        assert hass.states.get(_eid(hass, entry, "sensor", "bad_status")).state == "sommer"
        assert hass.states.get(_eid(hass, entry, "binary_sensor", "heating_season")).state == "off"
        z = coord.zones["bad"]
        assert z.learner.blocked_until > 0
        n = z.learner.samples
        for _ in range(5):
            coord._last_ts = None
            await coord.async_refresh()
        assert z.learner.samples == n

        # Winter erzwingt Heizen, auch wenn es draußen warm ist
        coord.t_out_mean24 = 25.0
        await hass.services.async_call(
            "select", "select_option", {"entity_id": _eid(hass, entry, "select", "season"), "option": "winter"}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(_eid(hass, entry, "sensor", "bad_status")).state != "sommer"
        assert coord.heating_season
        # Automatisch: Heizgrenze (16 °C) entscheidet → bei 25 °C Sommer
        await hass.services.async_call(
            "select", "select_option", {"entity_id": _eid(hass, entry, "select", "season"), "option": "auto"}, blocking=True
        )
        await hass.async_block_till_done()
        assert not coord.heating_season
        assert coord._export()["season"] == "auto"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_explanation_problems_and_diagnostics(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    expl = hass.states.get("sensor.bad_erklaerung_lh")
    assert expl is not None and expl.state.startswith("Nur beobachten")
    assert len(expl.attributes["plan"]) == 48 and {"zeit", "soll", "prognose", "ventil"} <= set(expl.attributes["plan"][0])
    assert expl.attributes["lernt"] is True
    assert hass.states.get("binary_sensor.bad_problem_lh").state == "off"

    # Thermostat weg → Problem, Lernen pausiert (Ventilstellung unbekannt)
    hass.states.async_set("climate.bad", "unavailable")
    await coord.async_refresh()
    await hass.async_block_till_done()
    prob = hass.states.get("binary_sensor.bad_problem_lh")
    assert prob.state == "on" and "nicht erreichbar" in prob.attributes["probleme"][0]
    assert hass.states.get("sensor.bad_erklaerung_lh").attributes["lernt"] is False

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["zonen"]["bad"]["probleme"] and "modell" in diag["zonen"]["bad"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_supply_sensor_learns_in_observe_mode(hass: HomeAssistant, freezer) -> None:
    """Rohrfühler zählt auch, wenn die Zone nur beobachtet (Ventil vom TRV selbst geöffnet)."""
    async_mock_service(hass, "number", "set_value")
    _trv(hass, "bad")
    hass.states.async_set("climate.bad", "heat", {"hvac_action": "heating", "min_temp": 4, "max_temp": 35})
    hass.states.async_set("number.bad_valve_opening_degree", "80")
    hass.states.async_set("sensor.bad_temp", "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    hass.states.async_set("sensor.rohr", "45.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.aussen", "2.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN,
                            data={CONF_ZONES: [ZONE], CONF_SUPPLY: "sensor.rohr", CONF_SUPPLY_ZONE: "bad",
                                  CONF_OUTDOOR: "sensor.aussen"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    for _ in range(8):  # 40 min
        freezer.tick(timedelta(minutes=5))
        for eid, val in (("sensor.rohr", "45.0"), ("sensor.bad_temp", "20.0")):
            hass.states.async_set(eid, val, {"unit_of_measurement": "°C", "device_class": "temperature"}, force_update=True)
        await coord.async_refresh()
        await hass.async_block_till_done()
    assert coord.supply.n > 0
    sup = hass.states.get("sensor.vorlauf_lh")
    assert sup.attributes["quelle"] == "gemessen" and float(sup.state) == 47.0  # Rohr + 2 K
    assert sup.attributes["rohrfuehler"] == 45.0 and sup.attributes["rohrfuehler_status"].startswith("zählt –")
    assert "gemessen" in hass.states.get("sensor.bad_erklaerung_lh").attributes["vorlauf_quelle"]
    # Kopf aus → Ventil zu → Rohrwert wird angezeigt, zählt aber nicht (mit Grund)
    hass.states.async_set("climate.bad", "off", {"min_temp": 4, "max_temp": 35})
    for _ in range(4):
        freezer.tick(timedelta(minutes=5))
        for eid, val in (("sensor.rohr", "30.0"), ("sensor.bad_temp", "20.0")):
            hass.states.async_set(eid, val, {"unit_of_measurement": "°C", "device_class": "temperature"}, force_update=True)
        await coord.async_refresh()
        await hass.async_block_till_done()
    sup = hass.states.get("sensor.vorlauf_lh")
    assert sup.attributes["quelle"] == "Heizkurve" and sup.attributes["rohrfuehler"] == 30.0
    assert sup.attributes["rohrfuehler_status"] == "zählt nicht – Ventil Bad zu"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_model_uses_measured_supply_once_curve_learned(hass: HomeAssistant, freezer) -> None:
    """Die Startwerte der Heizwirkung passen zur angenommenen Heizkurve. Vor dem Lernen der Kurve ließe ein
    Messwert (z. B. 31 statt 37 °C) die Heizkörper viel zu schwach erscheinen – das Modell nimmt den
    gemessenen Vorlauf deshalb erst, wenn die Kurve gelernt (und die Heizwirkung umgerechnet) ist."""
    async_mock_service(hass, "number", "set_value")
    _trv(hass, "bad")
    hass.states.async_set("climate.bad", "heat", {"hvac_action": "heating", "min_temp": 4, "max_temp": 35})
    hass.states.async_set("number.bad_valve_opening_degree", "80")
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN,
                            data={CONF_ZONES: [ZONE], CONF_SUPPLY: "sensor.rohr", CONF_SUPPLY_ZONE: "bad",
                                  CONF_OUTDOOR: "sensor.aussen"})

    def feed() -> None:
        for eid, val in (("sensor.rohr", "29.0"), ("sensor.bad_temp", "20.0"), ("sensor.aussen", "13.0")):
            hass.states.async_set(eid, val, {"unit_of_measurement": "°C", "device_class": "temperature"}, force_update=True)

    feed()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    for _ in range(10):
        freezer.tick(timedelta(minutes=5))
        feed()
        await coord.async_refresh()
    assert 0 < coord.supply.n < 30
    assert not coord.zones["bad"].learner.coupled  # Heizwirkung je Außentemperatur, solange die Kurve angenommen ist
    assert coord.supply.measured(dt_util.utcnow().timestamp()) == 31.0
    assert coord.t_supply == coord.curve.supply(13.0, dt_util.now().hour)  # Modell: noch Heizkurve
    sup = hass.states.get("sensor.vorlauf_lh")
    assert float(sup.state) == 31.0 and "/30" in sup.attributes["rohrfuehler_status"]  # Anzeige: Messwert
    for _ in range(30):
        freezer.tick(timedelta(minutes=5))
        feed()
        await coord.async_refresh()
    assert coord.supply.curve_params() is not None and coord.t_supply == 31.0
    lz = coord.zones["bad"].learner
    hs = lz.params().h
    assert lz.coupled and max(hs) - min(hs) < 0.01 * max(hs), hs  # Vorlauf gemessen → ein h
    ch = coord.zones["bad"].controller.params.h  # Regler bekam beim Umschalten sofort die gekoppelten Werte
    assert max(ch) - min(ch) < 0.01 * max(ch), ch
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reset_learning_button(hass: HomeAssistant) -> None:
    async_mock_service(hass, "number", "set_value")
    entry = await _setup(hass)
    coord = entry.runtime_data
    z = coord.zones["bad"]
    z.learner.samples = 500
    z.controller.d = 0.4
    coord.fusion.bias[3] = 1.5  # Sensorabgleich bleibt
    press = {"entity_id": "button.lernen_zuruecksetzen_lh"}
    # erster Druck: nur Warnung, nichts passiert
    await hass.services.async_call("button", "press", press, blocking=True)
    await hass.async_block_till_done()
    assert coord.zones["bad"].learner.samples == 500
    assert hass.states.get("button.lernen_zuruecksetzen_lh").attributes["wartet_auf_bestaetigung"] is True
    # zweiter Druck innerhalb von 60 s: zurücksetzen
    await hass.services.async_call("button", "press", press, blocking=True)
    await hass.async_block_till_done()
    z = coord.zones["bad"]
    assert z.learner.samples == 0 and z.controller.d == 0.0 and z.learner.progress() == 0
    assert coord.fusion.bias[3] == 1.5
    assert coord._export()["zones"]["bad"]["learner"]["samples"] == 0
    # danach ist die Sicherung wieder scharf: ein einzelner Druck setzt nicht zurück
    z.learner.samples = 7
    await hass.services.async_call("button", "press", press, blocking=True)
    await hass.async_block_till_done()
    assert coord.zones["bad"].learner.samples == 7
    assert await hass.config_entries.async_unload(entry.entry_id)


# ----------------------------------------------------------------------------- 0.9.0
SZ_ZONE = {**ZONE, CONF_ZONE_ID: "schlafen", CONF_ZONE_NAME: "Schlafen", CONF_TEMP: "sensor.sz_temp",
           CONF_TRVS: ["climate.schlafzimmer"], CONF_WINDOWS: ["binary_sensor.fenster_sz"], CONF_COMFORT: 21.0}
TEMP_ATTR = {"unit_of_measurement": "°C", "device_class": "temperature"}


async def test_supply_counts_when_any_zone_on_the_branch_heats(hass: HomeAssistant, freezer) -> None:
    """Live 11.10.: nachts nur das Bad offen, Rohr zeigte echten Vorlauf – bis 0.8 verworfen, weil nur eine
    (andere) Zone eingetragen war. Jetzt zählt der Fühler, sobald irgendein Ventil am Strang offen ist."""
    async_mock_service(hass, "number", "set_value")
    _trv(hass, "bad")
    _trv(hass, "schlafzimmer")
    hass.states.async_set("climate.bad", "heat", {"hvac_action": "heating", "min_temp": 4, "max_temp": 35})
    hass.states.async_set("number.bad_valve_opening_degree", "100")
    hass.states.async_set("climate.schlafzimmer", "off", {"min_temp": 4, "max_temp": 35})
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    hass.states.async_set("binary_sensor.fenster_sz", "off")
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN,
                            data={CONF_ZONES: [ZONE, SZ_ZONE], CONF_SUPPLY: "sensor.rohr",
                                  CONF_SUPPLY_ZONE: ["schlafen", "bad"], CONF_OUTDOOR: "sensor.aussen"})

    def feed(pipe: str) -> None:
        # Fühler hängt im Schlafzimmer (21 °C): 26 °C Rohr sind dort 5 K mehr → Heizwasser fließt; gegen das
        # Bad (23 °C) gemessen wären es nur 3 K
        for eid, val in (("sensor.rohr", pipe), ("sensor.bad_temp", "23.0"), ("sensor.sz_temp", "21.0"),
                         ("sensor.aussen", "8.0")):
            hass.states.async_set(eid, val, TEMP_ATTR, force_update=True)

    feed("26.0")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    for _ in range(6):  # 30 min
        freezer.tick(timedelta(minutes=5))
        feed("26.0")
        await coord.async_refresh()
        await hass.async_block_till_done()
    assert coord.supply.n > 0 and not coord.supply.pipe_cold(dt_util.utcnow().timestamp())
    assert hass.states.get("sensor.vorlauf_lh").attributes["rohrfuehler_status"].startswith("zählt –")
    # alle Ventile am Strang zu → zählt nicht (der letzte Messwert gilt noch 15 min)
    hass.states.async_set("climate.bad", "off", {"min_temp": 4, "max_temp": 35})
    for _ in range(4):
        freezer.tick(timedelta(minutes=5))
        feed("24.0")
        await coord.async_refresh()
        await hass.async_block_till_done()
    assert hass.states.get("sensor.vorlauf_lh").attributes["rohrfuehler_status"] == "zählt nicht – alle Ventile am Strang zu"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_supply_accepts_several_zones(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.states.async_set("sensor.rohr", "30.0", TEMP_ATTR)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "supply"})
    assert r["step_id"] == "supply"
    r = await hass.config_entries.options.async_configure(r["flow_id"], {CONF_SUPPLY: "sensor.rohr", CONF_SUPPLY_ZONE: ["bad"]})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_SUPPLY_ZONE] == ["bad"]
    assert [z.zid for z in entry.runtime_data._supply_zones()] == ["bad"]


async def test_room_sensor_dropout_holds_first(hass: HomeAssistant, freezer) -> None:
    """Bis 0.8: Raumsensor kurz weg (z. B. Box wird geflasht) → sofort feste Notöffnung. Jetzt erst halten."""
    calls = async_mock_service(hass, "number", "set_value")
    with patch.object(trv_mod, "BUMP_DELAY_S", 0):
        entry = await _setup(hass)
        coord = entry.runtime_data
        async_mock_service(hass, "climate", "set_hvac_mode")
        hass.states.async_set("select.bad_temperature_sensor_select", "external", {"options": ["internal", "external"]})
        await hass.services.async_call("switch", "turn_on", {"entity_id": _eid(hass, entry, "switch", "bad_active")}, blocking=True)
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=11))  # Anlaufzeit vorbei
        hass.states.async_set("sensor.bad_temp", "23.3", TEMP_ATTR, force_update=True)
        await coord.async_refresh()
        await hass.async_block_till_done()
        before = coord.zones["bad"].valve_pct
        calls.clear()
        hass.states.async_set("sensor.bad_temp", "unavailable")
        for _ in range(6):  # 30 min ohne Raumwert: nichts verstellen
            freezer.tick(timedelta(minutes=5))
            await coord.async_refresh()
            await hass.async_block_till_done()
        assert hass.states.get("sensor.bad_status_lh").state == "kein_sensor"
        assert coord.zones["bad"].valve_pct == before
        # (der Mock-TRV bestätigt nie → gleicher Wert wird wiederholt, aber kein anderer gestellt)
        assert {c.data["value"] for c in calls if "valve_opening" in c.data["entity_id"]} <= {before}
        assert "bleibt vorerst" in hass.states.get("sensor.bad_erklaerung_lh").state
        for _ in range(8):  # nach über 1 h: mittlere Öffnung der letzten Zeit (bzw. fest, ohne Verlauf)
            freezer.tick(timedelta(minutes=5))
            await coord.async_refresh()
            await hass.async_block_till_done()
        assert "feste Öffnung" in hass.states.get("sensor.bad_erklaerung_lh").state  # erst 11 min Verlauf
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_offline_contact_hint_stale_lux_and_decision_log(hass: HomeAssistant, freezer) -> None:
    async_mock_service(hass, "number", "set_value")
    freezer.move_to("2026-01-15 01:00:00+00:00")  # Nacht
    hass.states.async_set("sensor.lux", "5458", {"device_class": "illuminance"})
    _trv(hass, "bad")
    hass.states.async_set("sensor.bad_temp", "20.0", TEMP_ATTR)
    hass.states.async_set("binary_sensor.fenster_bad", "off")
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={CONF_ZONES: [ZONE], CONF_SUN: "sensor.lux"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    assert coord.sun_ghi > 0.04  # frischer (hängender) Wert wird noch geglaubt
    hass.states.async_set("binary_sensor.fenster_bad", "unavailable")
    freezer.tick(timedelta(minutes=61))
    hass.states.async_set("sensor.bad_temp", "20.0", TEMP_ATTR, force_update=True)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.sun_ghi == 0.0  # Lux-Wert über 1 h alt → Sonnenstand: nachts keine Sonne (live: „50“ bis 23 Uhr)
    assert hass.states.get("sensor.sonne_lh").state == "0"
    prob = hass.states.get("binary_sensor.bad_problem_lh")
    assert prob.state == "on" and any("zählt als geschlossen" in p for p in prob.attributes["probleme"])
    assert not coord.zones["bad"].window_open
    diag = await async_get_config_entry_diagnostics(hass, entry)
    log = diag["zonen"]["bad"]["verlauf"]
    assert len(log) >= 2 and {"zeit", "grund", "ist", "soll", "ventil", "aussen", "probleme"} <= set(log[-1])
    assert await hass.config_entries.async_unload(entry.entry_id)
