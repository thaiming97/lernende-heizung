"""Aufbereitung der Eingangssignale: Außentemperatur-Fusion, Sonne, Raumsensor-Filter, Vorlauf.

- Außen: Wetterdienst (z. B. DWD) ist genau, aber träge/geglättet; ein lokaler Fühler reagiert
  schnell, misst aber oft zu warm (Hauswand, Dach, Sonne). Wir lernen den Versatz des lokalen
  Fühlers je Tagesstunde und mitteln beide.
- Sonne: Lux-Sensor → grobe Globalstrahlung (kW/m²); Vorhersage aus Sonnenstand × Bewölkung,
  auf den Sensor kalibriert.
- Raumsensor: kurze Sonnenspitzen direkt auf dem Sensor (Wohnzimmer, Dez–Feb bis 30 °C) werden
  per Zweitsensor oder Anstiegsbegrenzung ersetzt.
- Vorlauf: Fühler am Heizkörperanschluss zeigt nur bei offenem Ventil den Vorlauf → nur dann lernen.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import math
import statistics


# ----------------------------------------------------------------------------- Außen
@dataclass
class OutdoorFusion:
    """Mittel aus Wetterdienst und lokalem Fühler (um seinen üblichen Versatz je Tagesstunde korrigiert).

    Ein kaputter Fühler darf nicht mitreden: Im Dez. 2026 driftete er in zwei Wochen auf −11 K weg, und der Versatz
    lernte einfach mit. Nach Tausch oder Reparatur wäre die Außentemperatur dann tagelang mehrere K zu warm gewesen.
    Deshalb: weicht er im Mittel mehr als SUSPECT_K vom Wetterdienst ab, zählt er nicht, der gelernte Versatz wird
    verworfen – und erst wenn er wieder passt (OK_K), wird neu gelernt."""

    bias: list[float] = field(default_factory=lambda: [0.0] * 24)
    count: list[int] = field(default_factory=lambda: [0] * 24)
    alpha: float = 0.05
    last: float | None = None
    dev: float = 0.0  # mittlere Abweichung Fühler − Wetterdienst (Zeitkonstante ~12 h)
    dev_n: int = 0
    suspect: bool = False  # Fühler gilt als defekt

    SUSPECT_K = 5.0
    OK_K = 3.0
    OUTLIER_K = 6.0  # einzelner Messwert so weit daneben: zählt nicht
    DEV_N = 144  # Takte à 5 min

    def update(self, hour: int, weather: float | None, local: float | None) -> float | None:
        if weather is not None and local is not None:
            e = local - weather
            self._judge(e)
            if self.suspect or abs(e) > self.OUTLIER_K:
                self.last = weather
                return self.last
            c = self.count[hour]
            a = max(self.alpha, 1.0 / (c + 1))
            self.bias[hour] += a * (e - self.bias[hour])
            self.count[hour] = c + 1
            corr = local - self.bias[hour]
            if self.count[hour] >= 10:
                # Nie außerhalb dessen, was die beiden Quellen gerade tatsächlich anzeigen: Misst der Fühler
                # heute weniger zu warm als gelernt, landete der Mittelwert sonst unter beiden Werten.
                fused = 0.5 * weather + 0.5 * corr
                self.last = min(max(fused, min(weather, local)), max(weather, local))
            else:
                self.last = weather
        elif weather is not None:
            self.last = weather
        elif local is not None and not (self.suspect and self.last is not None):  # defekt: letzter Wert bleibt
            self.last = local - (self.bias[hour] if self.count[hour] >= 10 else 0.0)
        return self.last

    def _judge(self, e: float) -> None:
        self.dev_n += 1
        self.dev += max(1.0 / self.DEV_N, 1.0 / self.dev_n) * (max(-15.0, min(15.0, e)) - self.dev)
        if self.suspect:
            self.suspect = abs(self.dev) > self.OK_K
        elif abs(self.dev) > self.SUSPECT_K and self.dev_n >= 12:  # nicht aus den ersten Messwerten urteilen
            self._drop()

    def _drop(self) -> None:
        self.suspect = True
        self.bias, self.count = [0.0] * 24, [0] * 24

    def export(self) -> dict:
        return {"bias": self.bias, "count": self.count, "dev": self.dev, "dev_n": self.dev_n, "suspect": self.suspect}

    def restore(self, raw: dict) -> None:
        b, c = raw.get("bias"), raw.get("count")
        if isinstance(b, list) and isinstance(c, list) and len(b) == 24 == len(c):
            self.bias = [float(x) for x in b]
            self.count = [int(x) for x in c]
        dev, n = raw.get("dev"), raw.get("dev_n")
        if isinstance(dev, (int, float)) and math.isfinite(dev) and isinstance(n, int):
            self.dev, self.dev_n, self.suspect = float(dev), n, raw.get("suspect") is True
            return
        # Stand bis 0.12.3: Die mittlere Abweichung steckt im gelernten Versatz
        known = [x for x, k in zip(self.bias, self.count) if k >= 10]
        if known:
            self.dev, self.dev_n = sum(known) / len(known), self.DEV_N
            if abs(self.dev) > self.SUSPECT_K:
                self._drop()


# ----------------------------------------------------------------------------- Sonne
def sun_position(ts: float, lat: float, lon: float) -> tuple[float, float]:
    """(Elevation, Azimut) in Grad, NOAA-Näherung."""
    n = ts / 86400.0 + 2440587.5 - 2451545.0
    L = (280.46 + 0.9856474 * n) % 360
    g = math.radians((357.528 + 0.9856003 * n) % 360)
    lam = math.radians(L + 1.915 * math.sin(g) + 0.02 * math.sin(2 * g))
    eps = math.radians(23.439 - 4e-7 * n)
    dec = math.asin(math.sin(eps) * math.sin(lam))
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    gmst = (18.697374558 + 24.06570982441908 * n) % 24
    ha = math.radians(gmst * 15 + lon) - ra
    la = math.radians(lat)
    el = math.asin(math.sin(la) * math.sin(dec) + math.cos(la) * math.cos(dec) * math.cos(ha))
    az = math.atan2(-math.sin(ha), math.tan(dec) * math.cos(la) - math.sin(la) * math.cos(ha))
    return math.degrees(el), (math.degrees(az) + 360) % 360


def clear_sky_ghi(elev_deg: float) -> float:
    """Globalstrahlung bei klarem Himmel (kW/m², Haurwitz)."""
    if elev_deg <= 0:
        return 0.0
    s = math.sin(math.radians(elev_deg))
    return 1.098 * s * math.exp(-0.057 / s)


FACADES = (90.0, 180.0, 270.0)  # Ost, Süd, West


def beam_normal_clear(elev_deg: float) -> float:
    """Direktnormalstrahlung bei klarem Himmel (kW/m², Meinel)."""
    if elev_deg <= 1:
        return 0.0
    am = 1 / math.sin(math.radians(elev_deg))
    return 1.0 * 0.7 ** (am ** 0.678)


@dataclass
class SunModel:
    """Sonne auf Ost-/Süd-/Westfassade (kW/m²) aus Sonnenstand × Klarheit.

    Klarheit kommt vom Lux-Sensor (gemessen/klarer Himmel, obere Hüllkurve kalibriert) oder aus der
    Bewölkungsvorhersage. Die Fensterausrichtung muss niemand angeben – das Lernen gewichtet die
    drei Fassaden selbst.
    """

    lat: float
    lon: float
    lux_per_kw: float = 110000.0
    scale: float = 1.0  # obere Hüllkurve Sensor/klarer Himmel (Sensor evtl. verschattet/geneigt)
    n: int = 0

    def ghi_from_lux(self, lux: float | None) -> float | None:
        if lux is None or not math.isfinite(lux) or lux < 0:
            return None
        return min(1.3, lux / self.lux_per_kw)

    def clearness(self, ts: float, ghi_meas: float | None, cloud_pct: float | None) -> float:
        el, _ = sun_position(ts, self.lat, self.lon)
        cs = clear_sky_ghi(el)
        if ghi_meas is not None and cs > 0.05:
            ratio = ghi_meas / cs
            if el > 10:
                self.n += 1
                # obere Hüllkurve: schnell hoch, langsam runter
                self.scale += (0.05 if ratio > self.scale else 0.002) * (ratio - self.scale)
                self.scale = min(3.0, max(0.1, self.scale))
            return min(1.2, max(0.0, ratio / max(self.scale, 0.1)))
        cc = 0.6 if cloud_pct is None else min(1.0, max(0.0, cloud_pct / 100))
        return 1 - 0.75 * cc ** 3.4

    def facades(self, ts: float, clearness: float) -> tuple[float, float, float]:
        el, az = sun_position(ts, self.lat, self.lon)
        bn = beam_normal_clear(el) * min(1.0, max(0.0, (clearness - 0.25) / 0.75))
        ce = math.cos(math.radians(el))
        return tuple(bn * max(0.0, ce * math.cos(math.radians(az - f))) for f in FACADES)  # type: ignore[return-value]

    def ghi(self, ts: float, clearness: float) -> float:
        el, _ = sun_position(ts, self.lat, self.lon)
        return clear_sky_ghi(el) * clearness


# ----------------------------------------------------------------------------- Raumsensor
@dataclass
class RoomSensorFilter:
    """Ersetzt unplausible Spitzen des Hauptsensors (z. B. direkte Sonne).

    Beide Prüfungen gelten nur, wenn die Sonne scheinen kann und kein Fenster gerade offen war:
    Nach dem Lüften (oder beim Duschen) wird die Luft ganz echt schnell wieder warm – das darf
    nicht als Spitze festgehalten werden, sonst heizt der Regler gegen einen Phantom-Einbruch.
    Ohne Sonne ist ein großer Abstand zum Zweitsensor dessen Störung (Küche beim Kochen/Lüften),
    dann gilt der Hauptsensor, und der übliche Abstand lernt nur aus ruhigen Zeiten.

    Ein Sprung um mehr als max_jump gilt auch ohne Sonne erst, wenn er sich hält (live 23.12.2026: SEN54 für ~2 min
    auf 26,6 statt 21,9 °C – die Störgröße lief davon an den Anschlag und brauchte Stunden zurück)."""

    max_rise_kph: float = 1.5  # schneller kann der Raum nicht wärmer werden
    max_offset: float = 1.0  # K Abweichung zum Zweitsensor
    max_jump: float = 1.5  # K von einem Takt zum nächsten: Messfehler, solange es sich nicht bestätigt
    jump_hold_s: float = 720.0  # so lange (zwei Takte) wird auf die Bestätigung gewartet
    offset: float = 0.0  # gelernter üblicher Abstand Haupt − Zweitsensor
    n: int = 0
    last_ok: float | None = None
    last_ts: float | None = None
    disturbed: bool = False

    def update(
        self, ts: float, primary: float | None, secondary: float | None, *, sun: bool = True, settling: bool = False
    ) -> float | None:
        """sun: direkte Sonne möglich; settling: Fenster war gerade offen (Raum erholt sich)."""
        if primary is None:
            self.disturbed = False
            return None if secondary is None else secondary + self.offset
        spike = False
        if secondary is not None:
            d = primary - secondary
            if self.n >= 30 and abs(d - self.offset) > self.max_offset:
                spike = sun and not settling and d > self.offset
            elif not settling:  # nach dem Lüften erholen sich die Räume unterschiedlich schnell
                self.n += 1
                a = max(0.002, 1.0 / self.n)
                self.offset += a * (d - self.offset)
        if sun and not settling and self.last_ok is not None and self.last_ts is not None:
            dt = (ts - self.last_ts) / 3600.0
            if 0 < dt < 1 and primary - self.last_ok > self.max_rise_kph * dt + 0.3:
                spike = True
        if not settling and self.last_ok is not None and self.last_ts is not None:
            if 0 < ts - self.last_ts <= self.jump_hold_s and abs(primary - self.last_ok) > self.max_jump:
                spike = True
        self.disturbed = spike
        if spike:
            val = secondary + self.offset if secondary is not None else self.last_ok
        else:
            val = primary
            self.last_ok, self.last_ts = primary, ts
        return val


# ----------------------------------------------------------------------------- Vorlauf
@dataclass
class SupplyLearner:
    """Heizkurve aus einem Rohrfühler am Heizkörper: lernt Tvl = a + b·Tout bei offenem Ventil,
    dazu einen Versatz je Tagesstunde (Nachtabsenkung des Kessels).

    Der Fühler zeigt den Vorlauf nur, wenn Wasser fließt: ein Ventil am Strang ≥ 8 % seit 20 min und Rohr
    deutlich wärmer als der Raum. (Früher 30 % – in einer gut gedämmten Wohnung steht das Ventil
    laut Simulation nur 0,4 % der Zeit so weit offen, ≥ 8 % dagegen rund ein Drittel der Zeit.)
    Bleibt das Rohr trotz weit offenem Ventil (≥ 30 %, 30 min) kalt, liefert der Kessel gerade keine
    Wärme (``no_heat``); bei kleiner Öffnung wäre das nicht eindeutig (wenig Durchfluss)."""

    a: float = 47.0
    b: float = -0.8
    n: int = 0
    open_since: float | None = None
    wide_since: float | None = None
    _sxx: float = 0.0
    _sx: float = 0.0
    _sy: float = 0.0
    _sxy: float = 0.0
    _w: float = 0.0
    hour_off: list[float] = field(default_factory=lambda: [0.0] * 24)
    hour_n: list[int] = field(default_factory=lambda: [0] * 24)
    last_valid: float | None = None  # zuletzt gemessener Vorlauf (Rohr + Versatz)
    last_valid_ts: float | None = None
    no_heat: bool = False
    no_heat_ts: float = 0.0
    no_heat_since: float | None = None  # seit wann ohne Unterbrechung „Kessel kalt“
    cold_ts: float | None = None  # zuletzt: Ventil offen, Rohr aber kalt (unklar, ob Wärme ankommt)

    FLOW_MIN_K = 5.0  # Rohr so viel wärmer als der Raum → es fließt Heizwasser
    COLD_K = 3.0  # darunter trotz offenem Ventil: Kessel liefert nichts
    EXPECT_TOL_K = 3.0  # so weit unter dem üblichen Vorlauf der Stunde zählt das Rohr noch als Vorlauf
    ALARM_S = 3600  # „Kessel liefert keine Wärme“ erst melden, wenn es so lange anhält
    OPEN_MIN = 0.08  # ab dieser Ventilöffnung zählt der Rohrfühler als Vorlauf
    COLD_OPEN_MIN = 0.3  # „Kessel kalt“ nur bei weit offenem Ventil
    HOUR_MIN_N = 5
    LOW_K = 2.0  # so weit unter der üblichen Stunde: Absenkung → zählt nicht für die Gerade
    LINE_SET_N = 100  # ab so vielen Messungen gilt die Gerade als gelernt (live 11.10.: 407)
    B_PRIOR = -0.8  # Startwert Steigung: K Vorlauf je K Außentemperatur (55 °C bei −10, 35 °C bei +15)
    B_PRIOR_W = 60.0  # so viele Messungen bei ±4 K Spreizung wiegt der Startwert der Steigung
    B_MIN, B_MAX = -2.0, 0.0

    def measured(self, ts: float, max_age_s: float = 900.0) -> float | None:
        """Gemessener Vorlauf, wenn er aktuell ist (sonst None → Heizkurve verwenden)."""
        if self.last_valid is None or self.last_valid_ts is None or ts - self.last_valid_ts > max_age_s:
            return None
        return self.last_valid

    def heat_missing(self, ts: float) -> bool:
        """Kessel lieferte zuletzt (≤ 2 h) trotz offenem Ventil keine Wärme."""
        return self.no_heat and ts - self.no_heat_ts < 7200

    def heat_alarm(self, ts: float) -> bool:
        """Kessel liefert schon länger (ALARM_S) keine Wärme – erst das ist eine Meldung wert. Beim Übergang in
        die Nachtabsenkung bleibt das Rohr oft kurz kalt (live 15.10. und 18.10. je knapp 1 h)."""
        return self.heat_missing(ts) and self.no_heat_since is not None and ts - self.no_heat_since >= self.ALARM_S

    def expected(self, t_out: float, hour: int | None) -> float | None:
        """Üblicher Vorlauf zu dieser Stunde (gelernte Gerade + Stundenversatz) – None, solange unbekannt."""
        if hour is None or self.n < self.LINE_SET_N or self.hour_n[hour % 24] < self.HOUR_MIN_N:
            return None
        return self.a + self.b * t_out + self.hour_off[hour % 24]

    def pipe_cold(self, ts: float) -> bool:
        """Ventil seit 20 min offen, Rohr aber kaum wärmer als der Raum – ohne eindeutigen Befund
        (kleine Öffnung oder Fühler hat noch nie Vorlauf gezeigt). Dann nicht lernen."""
        return self.cold_ts is not None and ts - self.cold_ts < 900

    def curve_params(self) -> tuple[float, float, tuple[float, ...]] | None:
        """(Vorlauf bei −10 °C, bei +15 °C, Stundenversatz) – None, solange zu wenig gelernt."""
        if self.n < 30:
            return None
        offs = tuple(o if c >= self.HOUR_MIN_N else 0.0 for o, c in zip(self.hour_off, self.hour_n))
        return self.supply(-10), self.supply(15), offs

    def _usual_offset(self) -> float:
        """Versatz der üblichen Stunde (Median der gelernten Stunden)."""
        offs = [self.hour_off[h] for h in range(24) if self.hour_n[h] >= self.HOUR_MIN_N]
        return statistics.median(offs) if offs else 0.0

    def night_setback(self) -> tuple[int, int, float] | None:
        """Erkannte Absenkung: (erste Stunde, letzte Stunde, mittlerer Versatz in K) oder None.

        Bezug ist der übliche Stundenwert (Median), nicht die Gerade: Deren Niveau legen die zuerst gemessenen
        Stunden fest – lagen die in der Absenkung, haben die Tagesstunden einen Versatz nach oben."""
        hrs = [h for h in range(24) if self.hour_n[h] >= self.HOUR_MIN_N]
        if not hrs:
            return None
        ref = self._usual_offset()
        low = [h for h in hrs if self.hour_off[h] < ref - 4.0]
        if not low:
            return None
        # zusammenhängenden Block (über Mitternacht) finden
        start = next((h for h in low if (h - 1) % 24 not in low), low[0])
        hours = []
        h = start
        while h in low and len(hours) < 24:
            hours.append(h)
            h = (h + 1) % 24
        return hours[0], hours[-1], sum(self.hour_off[x] for x in hours) / len(hours) - ref

    def update(
        self, ts: float, pipe: float | None, t_out: float | None, valve: float, pipe_offset: float = 2.0,
        t_room: float | None = None, hour: int | None = None,
    ) -> None:
        if pipe is None or t_out is None:
            return
        if valve < self.OPEN_MIN:
            self.open_since = self.wide_since = self.cold_ts = None
            return
        if valve < self.COLD_OPEN_MIN:
            self.wide_since = None
        elif self.wide_since is None:
            self.wide_since = ts
        if self.open_since is None:
            self.open_since = ts
            return
        if ts - self.open_since < 20 * 60:
            return
        if t_room is None:
            return  # ohne Raumwert unklar, ob Heizwasser fließt
        wide_long = self.wide_since is not None and ts - self.wide_since >= 30 * 60
        # „Kessel kalt“ erst, wenn der Fühler schon einmal echten Vorlauf gezeigt hat – sonst sitzt
        # er womöglich gar nicht am Rohr, und das Modell bekäme Vorlauf ≈ Raumtemperatur
        if pipe - t_room < self.COLD_K and wide_long and self.n > 0:
            if not self.no_heat or self.no_heat_since is None:
                self.no_heat_since = ts
            self.no_heat, self.no_heat_ts = True, ts
            self.last_valid, self.last_valid_ts = pipe, ts  # tatsächlich kommt kaum Wärme an
            self.cold_ts = None
            return
        y = pipe + pipe_offset
        h = None if hour is None else hour % 24
        # In der Nachtabsenkung des Kessels liegt das Rohr nur gut 4 K über dem Raum (live: 25–26 °C bei 21 °C).
        # Passt es zum üblichen Vorlauf dieser Stunde, fließt trotzdem Heizwasser – bisher galt das als „Rohr kalt“,
        # und das Lernen pausierte ausgerechnet nachts, wenn die Ventile offen stehen.
        expected = self.expected(t_out, h)
        night_flow = expected is not None and pipe - t_room >= self.COLD_K and y >= expected - self.EXPECT_TOL_K
        if pipe - t_room < self.FLOW_MIN_K and not night_flow:
            self.cold_ts = ts
            return
        self.no_heat = False
        self.no_heat_since = None
        self.cold_ts = None
        self.last_valid, self.last_valid_ts = y, ts
        # Messungen aus der Absenkung zählen nicht für die Gerade (die steht für den Normalbetrieb), nur für den
        # Versatz ihrer Stunde. Sonst zieht jede Nachtmessung sie nach unten – mit dem Fühler über den ganzen
        # Strang gibt es nachts viele davon –, die Kurve wandert, und die Heizwirkung wird jedes Mal umgerechnet
        # (Simulation: bisher −0,9 K in 10 Tagen, so ±0,05 K). Maßstab ist die übliche Stunde, damit eine
        # dauerhaft andere Kesseleinstellung weiter in die Gerade geht. Für eine Stunde ohne gelernten Versatz
        # entscheidet die einzelne Messung, mit doppeltem Abstand. Erst ab LINE_SET_N Messungen: Vorher ist die
        # Steigung noch der Startwert, und bei fallender Außentemperatur läge schon der Normalbetrieb „unter
        # der Geraden“ – ausgerechnet die Messungen, aus denen sie die Steigung lernt (Test erster Abend).
        to_line = True
        if h is not None and self.n >= self.LINE_SET_N:
            usual = self._usual_offset()
            if self.hour_n[h] >= self.HOUR_MIN_N:
                to_line = self.hour_off[h] - usual >= -self.LOW_K
            else:
                to_line = y - (self.a + self.b * t_out) - usual >= -2 * self.LOW_K
        if to_line:
            lam = 0.999
            self._w = lam * self._w + 1
            self._sx = lam * self._sx + t_out
            self._sy = lam * self._sy + y
            self._sxx = lam * self._sxx + t_out * t_out
            self._sxy = lam * self._sxy + t_out * y
        self.n += 1
        self._fit()
        # Versatz je Tagesstunde erst, wenn das Niveau gemessen ist – vorher wäre die Abweichung von der
        # angenommenen Kurve fälschlich eine „Absenkung“ genau der Stunden, in denen zuerst gemessen wurde
        if h is not None and self.n >= 10:
            c = self.hour_n[h]
            a = max(0.05, 1.0 / (c + 1))
            self.hour_off[h] += a * ((y - (self.a + self.b * t_out)) - self.hour_off[h])
            self.hour_n[h] = c + 1

    def _fit(self) -> None:
        """Gerade Tvl = a + b·Tout. Die Steigung wird zum Startwert hingezogen (wie B_PRIOR_W Messungen bei
        ±4 K Spreizung) und muss ≤ 0 sein: Ein witterungsgeführter Kessel fährt bei Kälte nicht kälter.
        Vorher reichten 2 K Spreizung – am ersten Heizabend (08.10.: 13 → 5 °C außen, ab 22 Uhr Nachtabsenkung)
        kam b = +0,43 heraus, also bei −10 °C nur 25 °C Vorlauf; die Heizwirkung wurde darauf ×4,7 umgerechnet."""
        if self.n < 10 or self._w <= 0:
            return  # Startwerte, bis das Niveau gemessen ist
        mx, my = self._sx / self._w, self._sy / self._w
        sxx = max(0.0, self._sxx - self._sx * mx)  # Streuung um den Mittelwert
        sxy = self._sxy - self._sx * my
        k = self.B_PRIOR_W * 16.0
        b = (sxy + k * self.B_PRIOR) / (sxx + k)
        self.b = min(self.B_MAX, max(self.B_MIN, b))
        self.a = my - self.b * mx

    def supply(self, t_out: float) -> float:
        return min(75.0, max(25.0, self.a + self.b * t_out))

    VERSION = 2  # 2: Stundenversatz erst ab gemessenem Niveau (ältere Stände verwerfen ihn)

    def export(self) -> dict:
        d = {k: getattr(self, k) for k in ("a", "b", "n", "_sxx", "_sx", "_sy", "_sxy", "_w")}
        d["hour_off"], d["hour_n"] = list(self.hour_off), list(self.hour_n)
        d["version"] = self.VERSION
        return d

    def restore(self, raw: dict) -> None:
        old = raw.get("version", 1) != self.VERSION
        for k, v in raw.items():
            if k == "version":
                continue
            if k in ("hour_off", "hour_n"):
                if old:
                    continue
                if isinstance(v, list) and len(v) == 24 and all(isinstance(x, (int, float)) and math.isfinite(x) for x in v):
                    setattr(self, k, [float(x) if k == "hour_off" else int(x) for x in v])
            elif hasattr(self, k) and isinstance(v, (int, float)) and math.isfinite(v):
                setattr(self, k, type(getattr(self, k))(v))
        self._fit()  # gespeicherte Gerade kann aus einer älteren Version stammen (z. B. steigend)


def utc_hour(ts: float) -> int:
    return datetime.fromtimestamp(ts, UTC).hour
