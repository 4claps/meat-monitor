#!/usr/bin/env python3
"""Build + push the Louisiana Grills LG1200BL Grafana dashboard.

Reads the Grafana API key from stdin at runtime (never inline): run
with the key file redirected into stdin. Validates every PromQL expr
against Prometheus before pushing. Set GRAFANA_URL and PROMETHEUS_URL to point
at your servers (both default to localhost).
Re-runnable: backs up any existing dashboard first, then overwrites.
"""
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

GRAFANA = os.environ.get("GRAFANA_URL", "http://localhost:3000").rstrip("/")
PROM = os.environ.get("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
_bearer = sys.stdin.read().strip()
DS = {"type": "prometheus", "uid": "efwyvfn9xfrwgd"}
JOB = 'job="lg-grill-monitor"'
UID = "lg1200bl"

VALIDATE = []  # (panel_title, expr, allow_empty)


def api(path, method="GET", payload=None):
    req = urllib.request.Request(
        GRAFANA + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {_bearer}", "Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


# --- backup existing dashboard (if any) ---
try:
    cur = api(f"/api/dashboards/uid/{UID}")
    bak = (
        "%s-backup-%s.json"
        % (UID, datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    )
    open(bak, "w").write(json.dumps(cur, indent=2))
    print("BACKUP:", bak, "version", cur.get("dashboard", {}).get("version"))
except urllib.error.HTTPError as e:
    if e.code != 404:
        raise
    print("BACKUP: none (new dashboard)")

_id = [100]


def nid():
    _id[0] += 1
    return _id[0]


OK = [{"color": "green", "value": None}]
TEMP_THRESHOLDS = [
    {"color": "green", "value": None},
    {"color": "yellow", "value": 450},
    {"color": "red", "value": 500},
]


def stat(title, expr, x, w, unit, thresholds, mapping=None, allow_empty=False):
    VALIDATE.append((title, expr, allow_empty))
    return {
        "id": nid(), "type": "stat", "title": title,
        "gridPos": {"h": 4, "w": w, "x": x, "y": 0},
        "datasource": DS,
        "targets": [{"refId": "A", "expr": expr, "datasource": DS}],
        "fieldConfig": {
            "defaults": {
                "unit": unit, "decimals": 0,
                "mappings": mapping or [],
                "thresholds": {"mode": "absolute", "steps": thresholds},
            },
            "overrides": [],
        },
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"]},
            "colorMode": "value", "graphMode": "area", "textMode": "auto",
        },
    }


def ts_panel(title, targets, x, y, w, h, unit, overrides=None):
    """targets: list of (expr, legendFormat, allow_empty)."""
    for expr, legend, allow_empty in targets:
        VALIDATE.append((title, expr, allow_empty))
    return {
        "id": nid(), "type": "timeseries", "title": title,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "datasource": DS,
        "targets": [
            {"refId": chr(65 + i), "expr": e, "legendFormat": lf, "datasource": DS}
            for i, (e, lf, _ae) in enumerate(targets)
        ],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "custom": {
                    "drawStyle": "line", "lineWidth": 2, "fillOpacity": 0,
                    "showPoints": "never",
                    "spanNulls": True,
                },
                "thresholds": {"mode": "absolute", "steps": OK},
            },
            "overrides": overrides or [],
        },
        "options": {
            "legend": {
                "displayMode": "table", "placement": "bottom",
                "calcs": ["mean", "max", "lastNotNull"],
            },
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def row(title, y):
    return {
        "id": nid(), "type": "row", "title": title, "collapsed": False,
        "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": [],
    }


panels = []

# ---------- stat row ----------
panels.append(stat("Grill Temp", f"grill_temp_fahrenheit{{{JOB}}}", 0, 5, "fahrenheit", TEMP_THRESHOLDS))
panels.append(stat("Setpoint", f"grill_set_temp_fahrenheit{{{JOB}}}", 5, 5, "fahrenheit", TEMP_THRESHOLDS))
panels.append(stat("Probe 1", f'grill_probe_temp_fahrenheit{{{JOB},probe="1"}}', 10, 5, "fahrenheit", OK))
panels.append(stat("Probe 2", f'grill_probe_temp_fahrenheit{{{JOB},probe="2"}}', 15, 5, "fahrenheit", OK))
panels.append(stat(
    "Relay", f"grill_connected{{{JOB}}}", 20, 4, "none", OK,
    mapping=[{"type": "value", "options": {
        "0": {"text": "OFFLINE", "color": "red"},
        "1": {"text": "LIVE", "color": "green"},
    }}],
))

# ---------- temps chart ----------
panels.append(row("Temperatures", 4))
dashed_targets = [{"matcher": {"id": "byRegexp", "options": "/^target/"},
                   "properties": [{"id": "custom.lineStyle",
                                   "value": {"fill": "dash", "dash": [8, 8]}}]}]
panels.append(ts_panel(
    "Grill / Setpoint / Probes / Targets (°F)",
    [
        (f"grill_temp_fahrenheit{{{JOB}}}", "grill", False),
        (f"grill_set_temp_fahrenheit{{{JOB}}}", "setpoint", False),
        (f'grill_probe_temp_fahrenheit{{{JOB},probe="1"}}', "probe 1", False),
        (f'grill_probe_temp_fahrenheit{{{JOB},probe="2"}}', "probe 2", False),
        (f'grill_probe_target_fahrenheit{{{JOB},probe="1"}} > 0', "target 1", True),
        (f'grill_probe_target_fahrenheit{{{JOB},probe="2"}} > 0', "target 2", True),
    ],
    0, 5, 24, 10, "fahrenheit", overrides=dashed_targets,
))

dashboard = {
    "uid": UID,
    "title": "Louisiana Grills LG1200BL",
    "tags": ["grill", "lg1200bl"],
    "timezone": "browser",
    "schemaVersion": 39,
    "version": 1,
    "refresh": "15s",
    "time": {"from": "now-6h", "to": "now"},
    "panels": panels,
}

# ---------- validate every expr against Prometheus ----------
def prom_q(expr):
    data = urllib.parse.urlencode({"query": expr}).encode()
    with urllib.request.urlopen(f"{PROM}/api/v1/query", data=data, timeout=15) as r:
        return json.load(r)["data"]["result"]


bad = []
for title, expr, allow_empty in VALIDATE:
    try:
        res = prom_q(expr)
        if not res and not allow_empty:
            bad.append((title, expr, "EMPTY"))
    except Exception as e:  # noqa: BLE001
        bad.append((title, expr, str(e)))

print("EXPR CHECK:", "ALL OK" if not bad else f"{len(bad)} problems")
for b in bad:
    print("  !", b[0], "|", b[1][:90], "|", b[2])
if bad:
    raise SystemExit("validation failed; not pushing")

# ---------- push ----------
res = api("/api/dashboards/db", "POST", {"dashboard": dashboard, "overwrite": True})
print("PUSH:", json.dumps(res))

# ---------- verify readback ----------
back = api(f"/api/dashboards/uid/{UID}")
d = back["dashboard"]
print("VERIFY: uid=%s title=%r version=%s panels=%d" % (
    d["uid"], d["title"], d.get("version"), len(d["panels"])))

# ---------- datasource round-trip (best effort) ----------
try:
    now_ms = int(datetime.datetime.now().timestamp() * 1000)
    r = api("/api/ds/query", "POST", {
        "queries": [{"refId": "A", "datasource": DS,
                     "expr": "grill_temp_fahrenheit", "instant": True, "range": False}],
        "from": str(now_ms - 300000), "to": str(now_ms),
    })
    frames = r.get("results", {}).get("A", {}).get("frames", [])
    print("DS QUERY OK:", len(frames), "frame(s)")
except Exception as e:  # noqa: BLE001
    print("DS QUERY (best effort) failed:", e)

print("URL: %s/d/%s" % (GRAFANA, UID))