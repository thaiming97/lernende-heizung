"""Vorausschauender Zonenregler (MPC) mit Zustands- und Störgrößenschätzung.

Ablauf je Regeltakt (typisch 5 min):
1. Messwert glätten, Masse- und Heizkörperzustand mit der gemessenen Temperatur fortschreiben,
   kurzfristige Störgröße (Kochen, Besuch, Modellfehler) aus der Vorhersageabweichung schätzen.
   Dauerhafte Grundwärme steckt im Modell (g0); die Störgröße klingt im Plan deshalb ab.
   Bei offenem Fenster bleibt sie eingefroren (sonst heizt der Regler danach gegen ein
   Phantom-Auskühlen an).
2. Alle 15 min: Ventilverlauf für die nächsten 12 h optimieren. Der Horizont reicht bis zum nächsten
   Komfortbeginn → rechtzeitiges Vorheizen ergibt sich von selbst; ebenso das frühe Abschalten vor
   einer Absenkung oder vor erwarteter Sonne.
3. Sicherheitsschicht: Fenster offen → zu; Frostschutz; Rückfall auf einfachen PI-Regler, wenn das
   Modell unzuverlässig ist (Störgröße lange am Anschlag oder Aufrufer meldet großen Modellfehler).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import math

import numpy as np

from .model import (
    HeatingCurve,
    Inputs,
    ZoneParams,
    ZoneState,
    anchor_weights,
    effective_valve,
    radiator_factor,
    step,
    valve_from_effective,
)

# Gründe (für Statussensor / Übersetzung)
REASON_COMFORT = "komfort"
REASON_SETBACK = "absenkung"
REASON_PREHEAT = "vorheizen"
REASON_WINDOW = "fenster"
REASON_FROST = "frostschutz"
REASON_OFF = "aus"
REASON_FALLBACK = "rueckfall"
REASON_NO_SENSOR = "kein_sensor"


@dataclass
class Target:
    """Sollwert zu einem Zeitpunkt: untere Komfortgrenze und ob Komfortzeit ist."""

    setpoint: float
    comfort: bool


@dataclass
class ControllerConfig:
    step_h: float = 0.25
    horizon_h: float = 12.0
    # Stellgrößen-Blöcke: 16×15 min, dann 30-min-Blöcke
    fine_steps: int = 16
    w_low: float = 30.0  # Strafe je K² Unterschreitung und Schritt
    w_high: float = 20.0  # Strafe je K² Überschwingen in Komfortzeit (0.12.3: 6 → 20)
    w_energy: float = 0.05  # je K/h Heizwirkung und Schritt
    w_smooth: float = 4.0  # Ventilruhe (schont Batterie/Motor; 0.12.4: 1 → 4, live pendelten die Ventile zwischen 0 und 100 %)
    w_warm: float = 0.0  # je K über Soll außerhalb der Komfortzeit; >0 heizt später/kräftiger (spart ~3 %, mehr Überschwingen)
    band_low: float = 0.1  # K unter Soll noch ok
    band_high: float = 0.1  # K über Soll noch ok (Komfortzeit; 0.12.3: 0,3 → 0,1, sonst blieb Wohnen bei +0,3 K und Ventil 15–25 %)
    obs_gain: float = 0.6  # 1/h: Anpassgeschwindigkeit der Störgröße
    obs_limit: float = 0.6  # K/h
    d_tau_h: float = 2.0  # h: so schnell klingt die kurzfristige Störgröße im Plan ab
    sat_fallback_h: float = 2.0  # h Störgröße am Anschlag → Modell unzuverlässig, PI-Rückfall
    meas_alpha: float = 0.35  # Glättung Messwert je 5-min-Takt
    frost_c: float = 7.0
    iters: int = 250
    # Raumsensor fehlt: so lange die bisherige Öffnung halten (Funkaussetzer, Box wird neu geflasht), danach die
    # mittlere Öffnung der letzten Zeit – mit Reserve, weil niemand nachmisst, und nie ganz zu. (Nicht der
    # Dauer-Wärmebedarf des Modells: live 11.10. ergab der fürs Bad 2 %, während es nachts 100 % brauchte.)
    sensor_hold_h: float = 1.0
    u_avg_h: float = 24.0  # Zeitkonstante der mittleren Öffnung
    u_avg_min_w: float = 0.2  # erst ab ~5 h Verlauf gilt das Mittel, vorher feste Notöffnung
    no_sensor_margin: float = 1.2
    no_sensor_u_min: float = 0.15


@dataclass
class Plan:
    u: np.ndarray
    t_pred: np.ndarray
    times_h: np.ndarray
    preheat_start_h: float | None
    reach_target_h: float | None


@dataclass
class Decision:
    u_eff: float
    valve: float
    reason: str
    plan: Plan | None = None
    disturbance: float = 0.0


@dataclass
class ZoneController:
    """Regler einer Zone. Zustand ist serialisierbar (für Neustarts)."""

    params: ZoneParams
    curve: HeatingCurve = field(default_factory=HeatingCurve)
    cfg: ControllerConfig = field(default_factory=ControllerConfig)
    state: ZoneState | None = None
    t_filt: float | None = None
    d: float = 0.0
    u_eff: float = 0.0
    last_plan_ts: float | None = None
    last_pred: float | None = None
    last_ts: float | None = None
    fallback_i: float = 0.0
    fallback_ts: float | None = None
    sat_since: float | None = None
    u_prev: np.ndarray | None = None  # letzter Plan (je 15-min-Schritt) für den Warmstart
    u_prev_ts: float | None = None
    plan: Plan | None = None
    hour_of: Callable[[float], int] | None = None  # Zeitstempel → lokale Stunde (für die Heizkurve)
    sensor_mode: str | None = None  # Raumsensor fehlt: "halten" / "mittel" / "fest" (None = Sensor da)
    u_sum: float = 0.0  # gleitendes Mittel der wirksamen Öffnung (Summe/Gewicht, normiert)
    u_w: float = 0.0

    # ------------------------------------------------------------------ Zustand
    def observe(self, ts: float, t_meas: float, x: Inputs, u_applied: float, freeze_d: bool = False) -> None:
        """Messwert einarbeiten. ts in Sekunden, u_applied = wirksame Öffnung seit dem letzten Takt.

        freeze_d: Störgröße nicht nachführen (Fenster offen bzw. kurz danach), sondern wie im Plan abklingen lassen –
        gehalten bliebe z. B. Duschwärme stundenlang stehen und hielte das Ventil zu (live 20.10.)."""
        if self.state is None or self.last_ts is None or ts - self.last_ts > 6 * 3600:
            self.state = ZoneState(t_meas, t_meas - 0.2, [0.0, 0.0, 0.0])
            self.t_filt = t_meas
            self.last_ts = ts
            self.last_pred = None
            return
        dt = (ts - self.last_ts) / 3600.0
        if dt <= 0:
            return
        f = math.exp(-dt / self.cfg.u_avg_h)  # mittlere Öffnung (für den Ausfall des Raumsensors)
        self.u_sum = f * self.u_sum + (1.0 - f) * u_applied
        self.u_w = f * self.u_w + (1.0 - f)
        a = 1.0 - (1.0 - self.cfg.meas_alpha) ** (dt / (5 / 60))
        self.t_filt += a * (t_meas - self.t_filt)
        if self.last_pred is not None and not freeze_d:
            innov = self.t_filt - self.last_pred
            k = 1.0 - math.exp(-self.cfg.obs_gain * dt)
            self.d += k * innov / max(dt, 1e-3)
            self.d = max(-self.cfg.obs_limit, min(self.cfg.obs_limit, self.d))
        elif freeze_d:
            self.d *= math.exp(-dt / max(self.cfg.d_tau_h, 1e-3))
        # Masse/Heizkörper mit gemessener Temperatur fortschreiben
        self.state = step(self.params, self.state, x, u_applied, dt, self.curve, self.d, t_measured=self.t_filt)
        # Vorhersage für den nächsten Takt (gleiche Taktlänge angenommen)
        nxt = step(self.params, self.state, x, u_applied, dt, self.curve, self.d)
        self.last_pred = nxt.t
        self.last_ts = ts

    # ------------------------------------------------------------------ Planung
    def _blocks(self, n: int) -> np.ndarray:
        """Abbildung Stellgrößen-Blöcke → Zeitschritte (n × m)."""
        idx = []
        b = 0
        for k in range(n):
            if k < self.cfg.fine_steps:
                b = k
            else:
                b = self.cfg.fine_steps + (k - self.cfg.fine_steps) // 2
            idx.append(b)
        m = max(idx) + 1
        M = np.zeros((n, m))
        for k, j in enumerate(idx):
            M[k, j] = 1.0
        return M

    def _warm_start(self, ts: float, M: np.ndarray, n: int) -> np.ndarray:
        """Startwert der Optimierung: letzter Plan, um die vergangene Zeit verschoben und auf die
        Blöcke gemittelt (die 30-min-Blöcke verrutschen sonst bei jeder Neuplanung um 15 min)."""
        m = M.shape[1]
        if self.u_prev is None or self.u_prev_ts is None or len(self.u_prev) != n:
            return np.full(m, self.u_eff)
        k = int(round((ts - self.u_prev_ts) / (self.cfg.step_h * 3600.0)))
        if k < 0 or k >= n:
            return np.full(m, self.u_eff)
        u = np.concatenate([self.u_prev[k:], np.full(k, self.u_prev[-1])])
        return (M.T @ u) / M.sum(axis=0)

    def open_loop(
        self,
        ts: float,
        x_now: Inputs,
        t_out_at: Callable[[float], float],
        sun_at: Callable[[float], float],
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Vorhersage für die nächsten horizon_h: (Zeitpunkte, freie Antwort bei u = 0, Antwortmatrix G,
        Heizwirkung b je Schritt). T[k] = free[k] + (G @ u)[k] für wirksame Öffnungen u je 15-min-Schritt."""
        cfg, p, s = self.cfg, self.params, self.state
        dt = cfg.step_h
        n = int(round(cfg.horizon_h / dt))
        times = ts + np.arange(1, n + 1) * dt * 3600.0
        t_out = np.array([t_out_at(ts + k * dt * 3600.0) for k in range(n)])
        sun = np.array([sun_at(ts + k * dt * 3600.0) for k in range(n)]) @ np.asarray(p.g_sun)
        tn = s.t if x_now.t_nbr is None else x_now.t_nbr
        # Heizwirkung je Schritt bei u=1 (φ bei aktueller Raumtemperatur eingefroren). Vorlauf aus der
        # Heizkurve je Stunde (Nachtabsenkung); eine gemessene Abweichung jetzt klingt in ~2 h ab.
        hour_of = self.hour_of or _utc_hour
        corr = 0.0 if x_now.t_supply is None else x_now.t_supply - self.curve.supply(t_out[0], hour_of(ts))
        c_fade = math.exp(-dt / 2.0)
        b = np.empty(n)
        for k in range(n):
            tsup = self.curve.supply(t_out[k], hour_of(ts + k * dt * 3600.0)) + corr * c_fade**k
            phi = radiator_factor(tsup, s.t)
            w = anchor_weights(t_out[k])
            b[k] = phi * sum(wi * hi for wi, hi in zip(w, p.h))
        a_rad = 1.0 - math.exp(-dt / max(p.tau_rad, 1e-3))
        q0 = sum(h * qi for h, qi in zip(p.h, s.q))

        # Freie Antwort (u = 0); kurzfristige Störgröße klingt ab, Grundwärme g0 bleibt
        free = np.empty(n)
        T, Tm, q = s.t, s.tm, q0
        d_fade = math.exp(-dt / max(cfg.d_tau_h, 1e-3))
        d = self.d
        for k in range(n):
            if k:
                d *= d_fade  # Schritt k: d·exp(−k·dt/τ)
            dT = p.k_am * (Tm - T) + p.k_n * (tn - T) + p.k_o * (t_out[k] - T) + sun[k] + p.g0 + q + d
            dTm = p.k_ma * (T - Tm) + p.k_mb * (p.t_b - Tm)
            q = q + (0.0 - q) * a_rad
            T, Tm = T + dT * dt, Tm + dTm * dt
            free[k] = T
        # Impulsantwort auf einen Schritt „u·b = 1"
        g = np.empty(n)
        T, Tm, q = 0.0, 0.0, 0.0
        for k in range(n):
            dT = p.k_am * (Tm - T) - (p.k_n + p.k_o) * T + q
            dTm = p.k_ma * (T - Tm) - p.k_mb * Tm
            q = q + ((1.0 if k == 0 else 0.0) - q) * a_rad
            T, Tm = T + dT * dt, Tm + dTm * dt
            g[k] = T
        # T[k] (Ende Schritt k) hängt von u_j (j ≤ k) ab; g[0] = 0 bildet die Heizkörper-Verzögerung ab
        G = np.zeros((n, n))
        for k in range(n):
            G[k, : k + 1] = g[k::-1] * b[: k + 1]
        return times, free, G, b

    def make_plan(
        self,
        ts: float,
        x_now: Inputs,
        target_at: Callable[[float], Target],
        t_out_at: Callable[[float], float],
        sun_at: Callable[[float], float],
    ) -> Plan:
        cfg = self.cfg
        dt = cfg.step_h
        times, free, G, b = self.open_loop(ts, x_now, t_out_at, sun_at)
        n = len(times)
        M = self._blocks(n)
        Ge = G @ M

        targets = [target_at(float(t)) for t in times]
        low = np.array([tg.setpoint - cfg.band_low for tg in targets])
        high = np.array([tg.setpoint + cfg.band_high if tg.comfort else 1e3 for tg in targets])
        eco = np.array([0.0 if tg.comfort else 1.0 for tg in targets])
        warm_grad = cfg.w_warm * (Ge.T @ eco)  # konstanter Gradient des linearen „wärmer als nötig"-Terms (vereinfacht)
        bm = M.T @ b  # Energie je Block

        m = M.shape[1]
        z = np.clip(self._warm_start(ts, M, n), 0, 1)
        # Lipschitz-Schätzung
        L = 2 * (cfg.w_low + cfg.w_high) * float(np.sum(Ge * Ge)) + 8 * cfg.w_smooth + 1e-6
        eta = 1.0 / L
        y, z_old, tk = z.copy(), z.copy(), 1.0
        D = np.eye(m) - np.eye(m, k=-1)
        # Ventilruhe nur für die nächsten Schritte wichtig (Batterie); später darf der Plan kräftig heizen
        ws = np.full(m, cfg.w_smooth)  # gleichmäßig: sanfte Heizrampen, weniger Überschwingen (Simulation)
        for _ in range(cfg.iters):
            T_pred = free + Ge @ y
            r = -2 * cfg.w_low * np.maximum(0.0, low - T_pred) + 2 * cfg.w_high * np.maximum(0.0, T_pred - high)
            grad = Ge.T @ r + cfg.w_energy * bm + warm_grad
            du = D @ y
            du[0] = y[0] - self.u_eff
            grad += 2 * (D.T @ (ws * du))
            z_new = np.clip(y - eta * grad, 0.0, 1.0)
            tk1 = (1 + math.sqrt(1 + 4 * tk * tk)) / 2
            y = z_new + ((tk - 1) / tk1) * (z_new - z_old)
            z_old, tk = z_new, tk1
        z = z_old
        u_steps = M @ z
        T_pred = free + G @ u_steps
        self.u_prev, self.u_prev_ts = u_steps.copy(), ts

        # Diagnose: Vorheizstart = erster Heizschritt vor einem Komfortbeginn in Absenkzeit
        preheat = None
        now_t = target_at(ts)
        if not now_t.comfort and any(tg.comfort for tg in targets):
            for k in range(n):
                if u_steps[k] > 0.05:
                    preheat = k * dt
                    break
                if targets[k].comfort:
                    break
        reach = None
        for k in range(n):
            if T_pred[k] >= targets[k].setpoint - cfg.band_low:
                reach = (k + 1) * dt
                break
        return Plan(u_steps, T_pred, (times - ts) / 3600.0, preheat, reach)

    # ------------------------------------------------------------------ Entscheidung
    def decide(
        self,
        ts: float,
        t_meas: float | None,
        x_now: Inputs,
        target_at: Callable[[float], Target],
        t_out_at: Callable[[float], float],
        sun_at: Callable[[float], float],
        *,
        window_open: bool = False,
        enabled: bool = True,
        use_fallback: bool = False,
        replan_s: float = 900.0,
    ) -> Decision:
        cfg = self.cfg
        if not enabled:
            self.u_eff = 0.0
            return Decision(0.0, 0.0, REASON_OFF)
        if t_meas is None or not math.isfinite(t_meas):
            return self._no_sensor(ts, x_now)
        self.sensor_mode = None
        if t_meas < cfg.frost_c:
            self.u_eff = 1.0
            return Decision(1.0, 1.0, REASON_FROST)
        if window_open:
            self.u_eff = 0.0
            self.u_prev = None
            self.last_plan_ts = None  # danach sofort neu planen, nicht mit 0 % bis zur nächsten Viertelstunde
            return Decision(0.0, 0.0, REASON_WINDOW, disturbance=self.d)

        tg = target_at(ts)
        if self._model_suspect(ts) or use_fallback:
            return self._fallback(ts, t_meas, tg)
        self.fallback_ts = None

        if self.last_plan_ts is None or ts - self.last_plan_ts >= replan_s - 1 or self.plan is None:
            self.plan = self.make_plan(ts, x_now, target_at, t_out_at, sun_at)
            self.last_plan_ts = ts
            self.u_eff = float(self.plan.u[0])
        u = self.u_eff
        if tg.comfort:
            reason = REASON_COMFORT
        elif u > 0.05 and self.plan and self.plan.preheat_start_h is not None:
            reason = REASON_PREHEAT
        else:
            reason = REASON_SETBACK
        return Decision(u, valve_from_effective(u, self.params.valve_exp), reason, self.plan, self.d)

    def u_mean(self) -> float | None:
        """Mittlere wirksame Öffnung der letzten Zeit (Zeitkonstante u_avg_h); None, solange zu wenig Verlauf."""
        return self.u_sum / self.u_w if self.u_w >= self.cfg.u_avg_min_w else None

    def _no_sensor(self, ts: float, x_now: Inputs) -> Decision:
        """Kein Raumwert. Bis 0.8 sofort feste 35/50 % Wirkung – auch beim kurzen Aussetzer und egal, was der
        Raum braucht. Jetzt erst die bisherige Öffnung halten, danach die mittlere der letzten Zeit (mit
        Reserve); nur ohne Verlauf (frisch eingerichtet) der feste Wert."""
        mean = self.u_mean()
        if self.last_ts is not None and ts - self.last_ts < self.cfg.sensor_hold_h * 3600:
            self.sensor_mode, u = "halten", self.u_eff
        elif mean is not None:
            self.sensor_mode = "mittel"
            u = min(1.0, max(self.cfg.no_sensor_u_min, self.cfg.no_sensor_margin * mean))
        else:
            self.sensor_mode = "fest"
            u = 0.35 if x_now.t_out > 0 else 0.5
        self.u_eff = u
        self.plan, self.last_plan_ts, self.u_prev = None, None, None  # mit Raumwert sofort neu planen
        return Decision(u, valve_from_effective(u, self.params.valve_exp), REASON_NO_SENSOR)

    def _model_suspect(self, ts: float) -> bool:
        """Störgröße lange am Anschlag → das Modell erklärt die Messung nicht (Hysterese bis 50 %)."""
        lim = self.cfg.obs_limit
        if abs(self.d) >= 0.95 * lim:
            if self.sat_since is None:
                self.sat_since = ts
        elif abs(self.d) < 0.5 * lim:
            self.sat_since = None
        return self.sat_since is not None and ts - self.sat_since >= self.cfg.sat_fallback_h * 3600

    def _fallback(self, ts: float, t_meas: float, tg: Target) -> Decision:
        """Einfacher PI-Regler auf den aktuellen Sollwert (ohne Vorheizen)."""
        t = self.t_filt if self.t_filt is not None else t_meas
        e = tg.setpoint - t
        if self.fallback_ts is None:
            # stoßfreier Übergang: Integral so setzen, dass die bisherige Öffnung erhalten bleibt
            self.fallback_i = max(-0.5, min(1.0, self.u_eff - 0.6 * e))
            dt = 0.0
        else:
            dt = min(0.25, max(0.0, (ts - self.fallback_ts) / 3600.0))
        self.fallback_ts = ts
        self.fallback_i = max(-0.5, min(1.0, self.fallback_i + 0.3 * e * dt))
        u = max(0.0, min(1.0, 0.6 * e + self.fallback_i))
        self.u_eff = u
        self.plan, self.last_plan_ts, self.u_prev = None, None, None  # nach dem Rückfall sofort neu planen
        return Decision(u, valve_from_effective(u, self.params.valve_exp), REASON_FALLBACK, disturbance=self.d)

    # ------------------------------------------------------------------ Persistenz
    def export(self) -> dict:
        return {
            "state": None if self.state is None else {"t": self.state.t, "tm": self.state.tm, "q": list(self.state.q)},
            "t_filt": self.t_filt,
            "d": self.d,
            "u_eff": self.u_eff,
            "last_ts": self.last_ts,
            "fallback_i": self.fallback_i,
            "u_sum": self.u_sum,
            "u_w": self.u_w,
        }

    def restore(self, raw: dict) -> None:
        try:
            st = raw.get("state")
            vals = [st["t"], st["tm"], *st["q"]] if st else []
            if st and all(math.isfinite(float(v)) for v in vals) and len(st["q"]) == 3:
                self.state = ZoneState(float(st["t"]), float(st["tm"]), [float(v) for v in st["q"]])
            for k in ("t_filt", "d", "u_eff", "last_ts", "fallback_i", "u_sum", "u_w"):
                v = raw.get(k)
                if v is not None and math.isfinite(float(v)):
                    setattr(self, k, float(v))
        except (TypeError, ValueError, KeyError):
            self.state = None


def _utc_hour(ts: float) -> int:
    return int(ts // 3600) % 24


def valve_percent(u_eff: float, params: ZoneParams) -> int:
    return int(round(100 * valve_from_effective(u_eff, params.valve_exp)))


__all__ = [
    "ControllerConfig",
    "Decision",
    "Plan",
    "Target",
    "ZoneController",
    "effective_valve",
    "valve_percent",
]
