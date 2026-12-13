"""Generates the Kibana saved-objects bundle for the shop log dashboard.

    python3 scripts/gen_kibana_dashboard.py > ansible/roles/elk/files/kibana/shop-dashboard.ndjson

Writing Lens JSON by hand is error-prone, so panels are built from small helpers.
The Ansible elk role imports the generated file through Kibana's saved-objects API.
"""

import json
import sys

DV = "shop-logs"  # data view id


def date_col():
    return {
        "label": "@timestamp", "dataType": "date", "operationType": "date_histogram",
        "sourceField": "@timestamp", "isBucketed": True, "scale": "interval",
        "params": {"interval": "auto", "includeEmptyRows": True, "dropPartials": False},
    }


def terms_col(field, order_by, size=6, label=None):
    return {
        "label": label or f"Top values of {field}", "dataType": "string", "operationType": "terms",
        "sourceField": field, "isBucketed": True, "scale": "ordinal",
        "params": {"size": size, "orderBy": {"type": "column", "columnId": order_by},
                   "orderDirection": "desc", "otherBucket": False, "missingBucket": False,
                   "parentFormat": {"id": "terms"}},
    }


def count_col(label="Requests"):
    return {"label": label, "customLabel": True, "dataType": "number", "operationType": "count",
            "isBucketed": False, "scale": "ratio", "sourceField": "___records___", "params": {"emptyAsNull": True}}


def pct_col(field, p, label):
    return {"label": label, "customLabel": True, "dataType": "number", "operationType": "percentile",
            "sourceField": field, "isBucketed": False, "scale": "ratio", "params": {"percentile": p}}


def max_date_col(label):
    return {"label": label, "customLabel": True, "dataType": "date", "operationType": "max",
            "sourceField": "@timestamp", "isBucketed": False, "scale": "ratio", "params": {"emptyAsNull": True}}


def lens(id_, title, vis_type, columns, order, visualization, query=""):
    return {
        "type": "lens", "id": id_,
        "attributes": {
            "title": title, "description": "", "visualizationType": vis_type,
            "state": {
                "datasourceStates": {"formBased": {"layers": {"l1": {
                    "columns": columns, "columnOrder": order, "incompleteColumns": {}}}}},
                "visualization": visualization,
                "query": {"query": query, "language": "kuery"},
                "filters": [], "adHocDataViews": {}, "internalReferences": [],
            },
        },
        "references": [{"type": "index-pattern", "id": DV, "name": "indexpattern-datasource-layer-l1"}],
    }


def xy(series, x, y, split=None):
    layer = {"layerId": "l1", "accessors": [y], "position": "top", "seriesType": series,
             "showGridlines": False, "layerType": "data", "xAccessor": x}
    if split:
        layer["splitAccessor"] = split
    return {"legend": {"isVisible": True, "position": "right"}, "valueLabels": "hide",
            "preferredSeriesType": series, "layers": [layer]}


def table(cols):
    return {"layerId": "l1", "layerType": "data", "columns": [{"columnId": c} for c in cols]}


objects = [
    {"type": "index-pattern", "id": DV,
     "attributes": {"title": "shop-logs-*", "timeFieldName": "@timestamp", "name": "Shop application logs"}},
    {"type": "index-pattern", "id": "k8s-logs",
     "attributes": {"title": "k8s-logs-*", "timeFieldName": "@timestamp", "name": "Other cluster logs"}},

    lens("shop-requests-by-service", "Requests per service", "lnsXY",
         {"c1": date_col(), "c2": terms_col("app.service.keyword", "c3"), "c3": count_col()},
         ["c1", "c2", "c3"], xy("bar_stacked", "c1", "c3", "c2"),
         query='app.message : "request handled"'),

    lens("shop-errors-by-service", "Errors per service", "lnsXY",
         {"c1": date_col(), "c2": terms_col("app.service.keyword", "c3"), "c3": count_col("Errors")},
         ["c1", "c2", "c3"], xy("bar_stacked", "c1", "c3", "c2"),
         query="app.level : ERROR"),

    lens("shop-p95-latency", "p95 latency per service (ms)", "lnsXY",
         {"c1": date_col(), "c2": terms_col("app.service.keyword", "c3"),
          "c3": pct_col("app.latency_ms", 95, "p95 latency (ms)")},
         ["c1", "c2", "c3"], xy("line", "c1", "c3", "c2"),
         query='app.message : "request handled"'),

    lens("shop-status-codes", "HTTP status codes", "lnsPie",
         {"c1": terms_col("app.status", "c2", size=8, label="Status"), "c2": count_col()},
         ["c1", "c2"],
         {"shape": "donut", "layers": [{"layerId": "l1", "primaryGroups": ["c1"], "metrics": ["c2"],
                                        "numberDisplay": "percent", "categoryDisplay": "default",
                                        "legendDisplay": "default", "nestedLegend": False, "layerType": "data"}]},
         query='app.message : "request handled"'),

    lens("shop-top-errors", "Top error messages", "lnsDatatable",
         {"c1": terms_col("app.service.keyword", "c3", label="Service"),
          "c2": terms_col("app.message.keyword", "c3", size=10, label="Message"),
          "c3": count_col("Count")},
         ["c1", "c2", "c3"], table(["c1", "c2", "c3"]), query="app.level : ERROR"),

    lens("shop-deploys", "Running versions (commit per service)", "lnsDatatable",
         {"c1": terms_col("app.service.keyword", "c3", label="Service"),
          "c2": terms_col("app.git_sha.keyword", "c3", size=5, label="Commit"),
          "c3": max_date_col("Last seen")},
         ["c1", "c2", "c3"], table(["c1", "c2", "c3"])),

    lens("shop-orders", "Order outcomes", "lnsXY",
         {"c1": date_col(), "c2": terms_col("app.order_status.keyword", "c3", label="Outcome"), "c3": count_col("Orders")},
         ["c1", "c2", "c3"], xy("bar_stacked", "c1", "c3", "c2"),
         query="app.order_status : *"),

    {"type": "search", "id": "shop-error-logs",
     "attributes": {
         "title": "Error log lines",
         "columns": ["app.service", "app.message", "app.path", "app.status", "app.git_sha", "app.request_id"],
         "sort": [["@timestamp", "desc"]],
         "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({
             "query": {"query": "app.level : ERROR", "language": "kuery"}, "filter": [],
             "indexRefName": "kibanaSavedObjectMeta.searchSourceJSON.index"})},
     },
     "references": [{"name": "kibanaSavedObjectMeta.searchSourceJSON.index", "type": "index-pattern", "id": DV}]},
]

layout = [  # (id, type, x, y, w, h)
    ("shop-requests-by-service", "lens", 0, 0, 24, 13),
    ("shop-errors-by-service", "lens", 24, 0, 24, 13),
    ("shop-p95-latency", "lens", 0, 13, 24, 13),
    ("shop-status-codes", "lens", 24, 13, 12, 13),
    ("shop-orders", "lens", 36, 13, 12, 13),
    ("shop-top-errors", "lens", 0, 26, 24, 13),
    ("shop-deploys", "lens", 24, 26, 24, 13),
    ("shop-error-logs", "search", 0, 39, 48, 15),
]
panels, refs = [], []
for i, (oid, otype, x, y, w, h) in enumerate(layout):
    pid = f"p{i}"
    panels.append({"type": otype, "gridData": {"x": x, "y": y, "w": w, "h": h, "i": pid},
                   "panelIndex": pid, "embeddableConfig": {}, "panelRefName": f"panel_{pid}"})
    refs.append({"name": f"panel_{pid}", "type": otype, "id": oid})

objects.append({
    "type": "dashboard", "id": "sentinel-shop-overview",
    "attributes": {
        "title": "Sentinel Shop — Application Logs",
        "description": "Traffic, errors, latency and running versions of the shop microservices",
        "panelsJSON": json.dumps(panels),
        "optionsJSON": json.dumps({"useMargins": True, "hidePanelTitles": False}),
        "timeRestore": True, "timeFrom": "now-30m", "timeTo": "now",
        "refreshInterval": {"pause": False, "value": 10000},
        "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps({"query": {"query": "", "language": "kuery"}, "filter": []})},
    },
    "references": refs,
})

# Without migration versions Kibana replays every legacy migration on import,
# and the oldest Lens migrations expect a pre-7.x format. Stamp current ones.
MIGRATION = {"lens": "8.9.0", "dashboard": "8.9.0", "search": "8.0.0", "index-pattern": "8.0.0"}
for o in objects:
    o["coreMigrationVersion"] = "8.8.0"
    o["typeMigrationVersion"] = MIGRATION[o["type"]]
    sys.stdout.write(json.dumps(o) + "\n")
