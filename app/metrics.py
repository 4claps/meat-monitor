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
grill_on = Gauge(
    "grill_on",
    "1 when the grill is fired on, 0 when off (decoded from the FE0B power "
    "byte). Distinct from grill_connected, which is only the relay link.",
)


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

    # Only push the power flag once it is actually known; before the first
    # successful FE0B decode the gauge stays unset rather than lying "off".
    if "moduleIsOn" in state:
        grill_on.set(1 if state["moduleIsOn"] else 0)