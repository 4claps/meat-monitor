"""Prometheus exposition: latest grill state as gauges.

Metric names carry ``_fahrenheit`` because values are normalized to
Fahrenheit here (the grill can report Celsius; converting keeps the
metric names truthful for dashboards).
"""
from prometheus_client import Gauge

grill_temp = Gauge(
    "grill_temp_fahrenheit",
    "Grill temperature sensor reading, degrees F",
)
grill_set_temp = Gauge(
    "grill_set_temp_fahrenheit",
    "Grill setpoint, degrees F",
)
grill_probe_temp = Gauge(
    "grill_probe_temp_fahrenheit",
    "Meat probe temperature, degrees F",
    ["probe"],
)
grill_probe_target = Gauge(
    "grill_probe_target_fahrenheit",
    "Meat probe target, degrees F (0 = not set)",
    ["probe"],
)
grill_connected = Gauge(
    "grill_connected",
    "1 when the relay connection to the grill is up, else 0",
)

# grill_on is created lazily, on the first KNOWN power state. A plain
# module-level Gauge registers at import and exports its default 0.0, which is
# indistinguishable from "off" -- so until the state is known the metric would
# misreport. Creating it on the first real value keeps /metrics honest: grill_on
# is simply absent until there is something true to say.
_grill_on: "Gauge | None" = None


def _set_grill_on(value: int) -> None:
    global _grill_on
    if _grill_on is None:
        _grill_on = Gauge(
            "grill_on",
            "1 when the grill is fired on, 0 when off. Absent until the power "
            "state is known. Distinct from grill_connected, the relay link.",
        )
    _grill_on.set(value)


def _to_f(value, is_fahrenheit: bool):
    if value is None:
        return None
    value = float(value)
    if is_fahrenheit:
        return value
    return value * 9.0 / 5.0 + 32.0


def update_from_state(state: dict) -> None:
    """Push the latest polled state into the gauges."""
    is_f = bool(state.get("isFahrenheit", True))

    v = _to_f(state.get("grillTemp"), is_f)
    if v is not None:
        grill_temp.set(v)

    v = _to_f(state.get("grillSetTemp"), is_f)
    if v is not None:
        grill_set_temp.set(v)

    for probe in (1, 2):
        v = _to_f(state.get(f"p{probe}Temp"), is_f)
        if v is not None:
            grill_probe_temp.labels(probe=str(probe)).set(v)
        t = state.get(f"p{probe}Target")
        if t is not None:
            tv = _to_f(t, is_f)
            if tv is not None:
                grill_probe_target.labels(probe=str(probe)).set(tv)

    # Export the power flag only once it is actually known (see _set_grill_on):
    # before then grill_on is not registered, so /metrics never shows a bogus 0.
    if state.get("moduleIsOn") is not None:
        _set_grill_on(1 if state["moduleIsOn"] else 0)