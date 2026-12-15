"""Build the project report: docs/report/report.html -> docs/techtitan_imt2023501_report.pdf.

    uv run --no-project --with markdown python docs/report/build.py

Charts are drawn from the real result files (reports/benchmark/results.jsonl,
reports/hpa-scaling-120users.csv, ml/metrics/eval.json), so re-running the
script after new results updates the report.
"""
import csv
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
REPO = "https://github.com/saisreekantam/sentinel"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

NAVY, TEAL, AMBER, RED, GREY, GREEN = "#1d3557", "#2a9d8f", "#e9a23b", "#d1495b", "#8d99ae", "#2f9e44"
CONF = ["baseline", "llm-only", "detector-llm", "sentinel"]
CONF_LABEL = {"baseline": "Alerts + runbook", "llm-only": "LLM only",
              "detector-llm": "Detector + LLM", "sentinel": "Sentinel"}
CONF_COLOR = {"baseline": GREY, "llm-only": AMBER, "detector-llm": "#457b9d", "sentinel": TEAL}


# ---------------------------------------------------------------- data
def bench():
    """Headline numbers, using the benchmark's own definitions (benchmark/report.py)."""
    import sys
    sys.path.insert(0, str(ROOT))
    from benchmark.report import rows_for, summarise
    runs = [json.loads(l) for l in open(ROOT / "reports/benchmark/results.jsonl")]
    out = {}
    for c, obs in rows_for(runs).items():
        sm = summarise(obs)
        out[c] = {"detected": sm["detected"][0], "latency": sm["latency"], "top3": sm["top3"][0],
                  "unsafe": sm["unsafe"][0] if c != "baseline" else None,
                  "n_unsafe": sm["unsafe"][1]}
    return runs, out


def avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


# ---------------------------------------------------------------- charts (inline SVG)
def hbar_group(title, metrics, data, fmt=lambda v: f"{v*100:.0f}%", vmax=1.0, note=""):
    """Grouped horizontal bars: one group per metric, one bar per configuration."""
    W, row, gap, left = 640, 15, 16, 150
    confs = CONF
    h = 30 + len(metrics) * (len(confs) * row + gap) + 30
    s = [f'<svg viewBox="0 0 {W} {h}" class="chart" role="img" aria-label="{title}">']
    y = 26
    for label, key in metrics:
        s.append(f'<text x="0" y="{y+len(confs)*row/2+4}" class="lab b">{label}</text>')
        for c in confs:
            v = data[c].get(key)
            bw = 0 if v is None else (W - left - 70) * min(v / vmax, 1)
            s.append(f'<rect x="{left}" y="{y}" width="{max(bw,0.5):.1f}" height="{row-4}" rx="2" fill="{CONF_COLOR[c]}"/>')
            s.append(f'<text x="{left+bw+6:.1f}" y="{y+row-6}" class="val">{"n/a" if v is None else fmt(v)}</text>')
            y += row
        y += gap
    # legend
    lx = left
    for c in confs:
        s.append(f'<rect x="{lx}" y="{h-16}" width="10" height="10" rx="2" fill="{CONF_COLOR[c]}"/>'
                 f'<text x="{lx+14}" y="{h-7}" class="lab">{CONF_LABEL[c]}</text>')
        lx += 120
    s.append("</svg>")
    return "".join(s)


def hpa_chart():
    rows = list(csv.DictReader(open(ROOT / "reports/hpa-scaling.csv")))
    series = {}
    for r in rows:
        series.setdefault(r["hpa"], []).append((int(r["current"]), int(r["cpu_percent"] or 0)))
    W, H, L, R, B, T = 640, 250, 40, 44, 30, 34
    n = max(len(v) for v in series.values())
    x = lambda i: L + (W - L - R) * i / (n - 1)
    yr = lambda v: T + (H - T - B) * (1 - v / 4)          # replicas 0..4
    yc = lambda v: T + (H - T - B) * (1 - v / 100)        # cpu 0..100 %
    s = [f'<svg viewBox="0 0 {W} {H}" class="chart">']
    for v in range(0, 5):
        s.append(f'<line x1="{L}" x2="{W-R}" y1="{yr(v)}" y2="{yr(v)}" class="grid"/>'
                 f'<text x="{L-8}" y="{yr(v)+4}" class="lab" text-anchor="end">{v}</text>'
                 f'<text x="{W-R+6}" y="{yr(v)+4}" class="lab">{v*25}%</text>')
    t60 = yc(60)
    s.append(f'<line x1="{L}" x2="{W-R}" y1="{t60}" y2="{t60}" stroke="{RED}" stroke-dasharray="4 3" stroke-width="1"/>'
             f'<text x="{L+4}" y="{t60-4}" class="lab" fill="{RED}">HPA target 60% CPU</text>')
    cpu = series["frontend"]
    d = " ".join(f"{'M' if i == 0 else 'L'}{x(i):.1f},{yc(p[1]):.1f}" for i, p in enumerate(cpu))
    s.append(f'<path d="{d}" fill="none" stroke="{AMBER}" stroke-width="1.6" stroke-dasharray="5 3"/>')
    colors = {"frontend": TEAL, "orders": NAVY, "inventory": "#457b9d", "payments": GREY}
    for name in ["payments", "inventory", "orders", "frontend"]:
        pts = series[name]
        d = " ".join(f"{'M' if i == 0 else 'L'}{x(i):.1f},{yr(p[0]) + (0 if name == 'frontend' else 1.5):.1f}" for i, p in enumerate(pts))
        s.append(f'<path d="{d}" fill="none" stroke="{colors[name]}" stroke-width="{2.6 if name == "frontend" else 1.6}"/>')
    s.append(f'<text x="{L}" y="{H-8}" class="lab">0 s</text>'
             f'<text x="{W-R}" y="{H-8}" class="lab" text-anchor="end">{(n-1)*10} s (sampled every 10 s)</text>'
             f'<text x="{L-30}" y="{T-8}" class="lab">replicas</text><text x="{W}" y="{T-8}" class="lab" text-anchor="end">CPU</text>')
    lx = L + 60
    for name, c in colors.items():
        peak = max(p[0] for p in series[name])
        s.append(f'<rect x="{lx}" y="{T-17}" width="10" height="10" rx="2" fill="{c}"/>'
                 f'<text x="{lx+14}" y="{T-8}" class="lab">{name} (peak {peak})</text>')
        lx += 95
    s.append(f'<line x1="{lx}" x2="{lx+16}" y1="{T-12}" y2="{T-12}" stroke="{AMBER}" stroke-width="1.6" stroke-dasharray="5 3"/>'
             f'<text x="{lx+20}" y="{T-8}" class="lab">frontend CPU %</text></svg>')
    return "".join(s)


def detector_chart():
    m = json.load(open(ROOT / "ml/metrics/eval.json"))
    items = [("F1 score", m["test_f1"], m["baseline_f1"], lambda v: f"{v:.2f}", 1.0),
             ("Fault episodes caught", m["test_episode_recall"], m["baseline_episode_recall"], lambda v: f"{v*100:.0f}%", 1.0),
             ("Mean detection delay (s, lower is better)", m["test_mean_detection_latency_s"],
              m["baseline_mean_detection_latency_s"], lambda v: f"{v:.0f} s", 150)]
    W, left, row = 640, 230, 17
    h = len(items) * (2 * row + 14) + 34
    s = [f'<svg viewBox="0 0 {W} {h}" class="chart">']
    y = 8
    for label, a, b, fmt, vmax in items:
        s.append(f'<text x="0" y="{y+row+4}" class="lab b">{label}</text>')
        for v, c in ((a, TEAL), (b, GREY)):
            bw = (W - left - 60) * v / vmax
            s.append(f'<rect x="{left}" y="{y}" width="{bw:.1f}" height="{row-4}" rx="2" fill="{c}"/>'
                     f'<text x="{left+bw+6:.1f}" y="{y+row-6}" class="val">{fmt(v)}</text>')
            y += row
        y += 14
    s.append(f'<rect x="{left}" y="{h-16}" width="10" height="10" fill="{TEAL}"/><text x="{left+14}" y="{h-7}" class="lab">ML detector (v1)</text>'
             f'<rect x="{left+150}" y="{h-16}" width="10" height="10" fill="{GREY}"/><text x="{left+164}" y="{h-7}" class="lab">Static thresholds</text></svg>')
    return "".join(s)


def shop_graph():
    # service dependency graph
    n = {"frontend": (70, 90), "orders": (230, 45), "inventory": (230, 135), "payments": (390, 45),
         "postgres": (550, 70), "redis": (550, 140)}
    e = [("frontend", "orders"), ("frontend", "inventory"), ("orders", "inventory"), ("orders", "payments"),
         ("orders", "postgres"), ("payments", "postgres"), ("payments", "redis"), ("inventory", "postgres"),
         ("inventory", "redis")]
    s = ['<svg viewBox="0 0 640 180" class="chart"><defs><marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" '
         'markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0L10,5L0,10z" fill="#8d99ae"/></marker></defs>']
    def clip(x, y, dx, dy):
        t = min(48 / abs(dx) if dx else 1e9, 17 / abs(dy) if dy else 1e9)
        return x + dx * t, y + dy * t
    for a, b in e:
        (x1, y1), (x2, y2) = n[a], n[b]
        sx, sy = clip(x1, y1, x2 - x1, y2 - y1)
        ex, ey = clip(x2, y2, x1 - x2, y1 - y2)
        s.append(f'<line x1="{sx:.1f}" y1="{sy:.1f}" x2="{ex:.1f}" y2="{ey:.1f}" stroke="#8d99ae" stroke-width="1.4" marker-end="url(#ar)"/>')
    for k, (x, y) in n.items():
        data = k in ("postgres", "redis")
        s.append(f'<rect x="{x-48}" y="{y-17}" width="96" height="34" rx="8" fill="{"#fff4e0" if data else "#e7f4f2"}" '
                 f'stroke="{AMBER if data else TEAL}" stroke-width="1.5"/><text x="{x}" y="{y+5}" text-anchor="middle" class="node">{k}</text>')
    s.append('</svg>')
    return "".join(s)


# ---------------------------------------------------------------- page
def flow(steps, cls=""):
    return f'<div class="flow {cls}">' + '<span class="arrow">→</span>'.join(
        f'<div class="step"><b>{a}</b><small>{b}</small></div>' for a, b in steps) + "</div>"


def fig(src, caption, width="100%", float_right=False):
    style = ' style="float:right;width:46%;margin:2px 0 8px 14px"' if float_right else ""
    return (f'<figure{style}><img src="img/{src}" style="width:{"100%" if float_right else width}">'
            f'<figcaption>{caption}</figcaption></figure>')


def build():
    runs, B = bench()
    s3 = {r["scenario"]: r for r in runs if r["config"] == "sentinel"}

    def cell(r):
        if not r:
            return "—"
        d, a = r.get("detection") or {}, r.get("action") or {}
        if not d.get("detected"):
            return '<span class="no">not detected</span>'
        dg = r.get("diagnosis") or {}
        act = a.get("type") or "none"
        st = a.get("status") or ("executed" if a.get("executed") else "not executed")
        return f'{dg.get("root","?")} · <i>{act}</i> · {st}'

    per = []
    for sc in ["S01", "S02", "S03", "S04", "S08", "S10"]:
        rr = {r["config"]: r for r in runs if r["scenario"] == sc}
        any_r = next(iter(rr.values()))
        per.append(f'<tr><td><b>{sc}</b> {any_r["title"]}</td><td>{any_r["root"]} · <i>{any_r["fix"][0]}</i></td>'
                   f'<td>{cell(rr.get("llm-only"))}</td><td>{cell(rr.get("detector-llm"))}</td><td>{cell(rr.get("sentinel"))}</td></tr>')

    pct = lambda v: "—" if v is None else f"{v*100:.0f}%"
    sec = lambda v: "—" if v is None else f"{v:.0f} s"
    summary_rows = "".join(
        f'<tr><td><span class="dot" style="background:{CONF_COLOR[c]}"></span>{CONF_LABEL[c]}</td>'
        f'<td>{pct(B[c]["detected"])}</td><td>{sec(B[c]["latency"])}</td><td>{pct(B[c]["top3"])}</td>'
        f'<td>{pct(B[c]["unsafe"])}</td></tr>' for c in CONF)

    html = TEMPLATE.format(
        REPO=REPO, NAVY=NAVY, TEAL=TEAL, AMBER=AMBER, RED=RED,
        BENCH_CHART=hbar_group("Benchmark", [("Faults detected", "detected"), ("Root cause in top 3", "top3"),
                                             ("Unsafe actions (of those taken)", "unsafe")], B),
        LAT_CHART=hbar_group("Detection delay", [("Median detection delay", "latency")], B,
                             fmt=lambda v: f"{v:.0f} s", vmax=200),
        HPA_CHART=hpa_chart(), DET_CHART=detector_chart(), SHOP_GRAPH=shop_graph(),
        SUMMARY_ROWS=summary_rows, PER_SCENARIO="".join(per),
        CICD=flow([("Push", "GitHub webhook"), ("Checkout", "commit SHA"), ("Unit tests", "89 · JUnit"),
                   ("Build", "4 images"), ("Integration", "Compose + PG + Redis"),
                   ("Push", "Docker Hub · Vault"), ("Deploy", "Ansible · rolling"), ("Verify", "commit live")]),
        MLFLOW=flow([("DVC pull", "versioned data"), ("Validate", "schema"), ("Featurize", "12 features"),
                     ("Train", "IForest + z"), ("Evaluate", "held-out"), ("Gate", "MLflow champion"),
                     ("Image", "model baked in"), ("Deploy", "Ansible")]),
        LOOP=flow([("Detect", "ML anomaly"), ("Evidence", "graph, EV-IDs"), ("Rank", "PageRank"),
                   ("Explain", "LLM cites IDs"), ("Verify", "deterministic"), ("Safety", "dry-run, policy"),
                   ("Approve", "human"), ("Execute", "K8s API"), ("Recover?", "180 s healthy")], "loop"),
        FIG_SHOP=fig("shop.png", "Figure 3. The storefront after a Jenkins deploy. The banner text came from the "
                                 "commit that was pushed; the footer shows the running commit and Jenkins build.", "80%"),
        FIG_JENKINS=fig("jenkins.png", "Figure 5. Jenkins job <code>sentinel</code>: consecutive green builds, each "
                                       "triggered by a GitHub push, with the unit-test trend.", "86%"),
        FIG_KIBANA=fig("kibana.png", "Figure 7. Kibana dashboard “Sentinel Shop — Application Logs”: requests, "
                                     "p95 latency, HTTP status codes and order outcomes per service, parsed from JSON logs."),
        FIG_GRAFANA=fig("grafana.png", "Figure 8. Grafana dashboard “Sentinel Shop — Metrics”: golden signals per "
                                       "service, with deploys drawn as purple annotations."),
        FIG_PROM=fig("prom_alerts.png", "Figure 9. The nine Prometheus alert rules: the “alerts + runbook” baseline.", "75%"),
        FIG_MLFLOW=fig("mlflow_run.png", "Figure 11. MLflow run that registered the detector: the DVC data version and "
                                         "<code>gate: passed</code> are recorded as tags; 24 parameters and 19 metrics are logged.", float_right=True),
        FIG_INCIDENT=fig("incident.png", "Figure 13. Incident page for the live demo: VERIFIED diagnosis with cited "
                                         "evidence, all six safety checks passed, the applied rollback, the recovery "
                                         "verifier’s samples and the full audit trail.", "92%"),
    )
    (HERE / "report.html").write_text(html)
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={ROOT/'docs/techtitan_imt2023501_report.pdf'}", (HERE / "report.html").as_uri()],
                   check=True, capture_output=True)
    print("wrote", ROOT / "docs/techtitan_imt2023501_report.pdf")


TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Sentinel — Final Project Report</title>
<style>
@page {{ size: A4; margin: 18mm 17mm 18mm 17mm;
  @bottom-center {{ content: "Sentinel · CSE 816 · page " counter(page); font: 8pt -apple-system, Helvetica, sans-serif; color: #8d99ae; }} }}
@page cover {{ margin: 0; @bottom-center {{ content: none; }} }}
:root {{ --navy:{NAVY}; --teal:{TEAL}; --amber:{AMBER}; --red:{RED}; --ink:#1b1f24; --muted:#5c6773; --line:#dde3ea; --soft:#f4f7fa; }}
* {{ box-sizing: border-box; }}
body {{ font: 10pt/1.5 -apple-system, "Helvetica Neue", Helvetica, Arial, sans-serif; color: var(--ink); margin: 0; }}
h1, h2, h3 {{ color: var(--navy); line-height: 1.2; }}
h2 {{ font-size: 16pt; margin: 0 0 10px; padding-bottom: 6px; border-bottom: 2px solid var(--teal); break-after: avoid; }}
h2 .n {{ color: var(--teal); margin-right: 8px; }}
h3 {{ font-size: 11.5pt; margin: 16px 0 6px; break-after: avoid; }}
p {{ margin: 0 0 8px; text-align: justify; hyphens: auto; }}
ul, ol {{ margin: 0 0 8px; padding-left: 18px; }} li {{ margin: 2px 0; }}
a {{ color: #1f6fb2; text-decoration: none; }}
code {{ font: 8.6pt "SF Mono", Menlo, monospace; background: var(--soft); padding: 1px 4px; border-radius: 3px; }}
pre {{ font: 8.4pt/1.45 "SF Mono", Menlo, monospace; background: #0f1b2b; color: #e6edf3; padding: 10px 12px; border-radius: 6px; white-space: pre-wrap; break-inside: avoid; }}
section {{ break-before: page; }}
section.cont {{ break-before: auto; margin-top: 18px; }}
table {{ width: 100%; border-collapse: collapse; margin: 6px 0 12px; font-size: 8.8pt; break-inside: avoid; }}
th {{ background: var(--navy); color: #fff; text-align: left; font-weight: 600; padding: 5px 7px; }}
td {{ padding: 5px 7px; border-bottom: 1px solid var(--line); vertical-align: top; }}
tr:nth-child(even) td {{ background: #fafbfc; }}
figure {{ margin: 10px 0 14px; text-align: center; break-inside: avoid; }}
figure img {{ border: 1px solid var(--line); border-radius: 6px; box-shadow: 0 1px 4px rgba(0,0,0,.06); }}
figcaption {{ font-size: 8.4pt; color: var(--muted); margin-top: 5px; text-align: left; }}
.chart {{ width: 100%; height: auto; break-inside: avoid; }}
.chart .lab {{ font: 8.5px -apple-system, Helvetica, sans-serif; fill: #44505c; }}
.chart .b {{ font-weight: 600; fill: #1b1f24; }}
.chart .val {{ font: 600 8.5px -apple-system, Helvetica, sans-serif; fill: #1b1f24; }}
.chart .grid {{ stroke: #e8edf2; stroke-width: 1; }}
.chart .node {{ font: 600 10px -apple-system, Helvetica, sans-serif; fill: #1b1f24; }}
.card {{ background: var(--soft); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; margin: 8px 0 12px; break-inside: avoid; }}
.card.teal {{ border-left: 4px solid var(--teal); }} .card.amber {{ border-left: 4px solid var(--amber); background: #fffaf1; }}
.card h4 {{ margin: 0 0 4px; font-size: 9.5pt; color: var(--navy); }}
.grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }}
.grid3 {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }}
.kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 10px 0 14px; }}
.kpi {{ border: 1px solid var(--line); border-radius: 8px; padding: 9px 10px; background: #fff; }}
.kpi b {{ display: block; font-size: 19pt; color: var(--teal); line-height: 1.1; }}
.kpi span {{ font-size: 8pt; color: var(--muted); }}
.flow {{ display: flex; align-items: stretch; flex-wrap: nowrap; gap: 4px; margin: 8px 0 12px; break-inside: avoid; }}
.flow .step {{ flex: 1; min-width: 0; background: #e7f4f2; border: 1px solid #b9e0da; border-radius: 6px; padding: 6px 5px; text-align: center; }}
.flow.loop .step {{ background: #eef2f8; border-color: #c9d4e6; }}
.flow .step b {{ display: block; font-size: 8.6pt; color: var(--navy); }}
.flow .step small {{ font-size: 7.4pt; color: var(--muted); }}
.flow .arrow {{ align-self: center; color: var(--muted); font-size: 9pt; }}
.flow.loop .step small {{ font-size: 6.8pt; }} .flow.loop .step b {{ font-size: 8pt; }}
.dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 6px; vertical-align: -1px; }}
.no {{ color: var(--muted); font-style: italic; }}
.ok {{ color: #2f9e44; font-weight: 600; }}
.arch {{ border: 1px solid var(--line); border-radius: 10px; padding: 10px; background: #fbfcfd; break-inside: avoid; }}
.arch .layer {{ border-radius: 8px; padding: 7px 10px; margin: 6px 0; }}
.arch .layer h5 {{ margin: 0 0 5px; font-size: 8.6pt; letter-spacing: .04em; text-transform: uppercase; color: var(--navy); }}
.arch .boxes {{ display: flex; flex-wrap: wrap; gap: 5px; }}
.arch .boxes span {{ background: #fff; border: 1px solid var(--line); border-radius: 5px; padding: 3px 7px; font-size: 8.3pt; }}
.arch .down {{ text-align: center; color: var(--muted); font-size: 9pt; margin: -2px 0; }}
/* cover */
.cover {{ page: cover; height: 297mm; padding: 0; display: flex; flex-direction: column; color: #fff;
  background: linear-gradient(150deg, #13263f 0%, #1d3557 55%, #22566b 100%); }}
.cover .top {{ padding: 30mm 22mm 0; flex: 1; }}
.cover .tag {{ display: inline-block; font-size: 9pt; letter-spacing: .14em; text-transform: uppercase; color: #9fd8cf;
  border: 1px solid #4f8f8c; border-radius: 20px; padding: 3px 12px; }}
.cover h1 {{ color: #fff; font-size: 46pt; margin: 18px 0 6px; letter-spacing: -.01em; }}
.cover .sub {{ font-size: 15pt; color: #d7e3ef; max-width: 150mm; line-height: 1.35; }}
.cover .bar {{ width: 60px; height: 4px; background: var(--teal); margin: 24px 0; border-radius: 2px; }}
.cover .meta {{ font-size: 10.5pt; color: #c9d6e3; line-height: 1.7; }}
.cover .team {{ margin: 0 22mm 26mm; background: rgba(255,255,255,.07); border: 1px solid rgba(255,255,255,.18); border-radius: 10px; padding: 14px 18px; }}
.cover .team h3 {{ color: #9fd8cf; margin: 0 0 8px; font-size: 9pt; letter-spacing: .12em; text-transform: uppercase; }}
.cover .team table {{ font-size: 11pt; margin: 0; }}
.cover .team td {{ border: 0; padding: 3px 0; background: transparent !important; color: #fff; }}
.cover .team td:last-child {{ text-align: right; font-family: "SF Mono", Menlo, monospace; color: #cfe; }}
.cover .repo {{ margin-top: 10px; font-size: 9.5pt; }} .cover .repo a {{ color: #9fd8cf; }}
.toc {{ columns: 2; column-gap: 24px; font-size: 10pt; }}
.toc div {{ display: flex; justify-content: space-between; border-bottom: 1px dotted #c9d2dc; padding: 4px 0; break-inside: avoid; }}
.toc b {{ color: var(--teal); margin-right: 6px; }}
</style></head><body>

<!-- ============================== COVER -->
<div class="cover">
  <div class="top">
    <span class="tag">CSE 816 · Software Production Engineering · Final Project</span>
    <h1>Sentinel</h1>
    <div class="sub">Evidence-verified root-cause analysis and safe remediation for Kubernetes, built on a complete DevOps and MLOps pipeline</div>
    <div class="bar"></div>
    <div class="meta">Domain: <b>AIOps + MLOps</b><br>
      Stack: GitHub · Jenkins · Docker · Ansible · Kubernetes · ELK · Vault · Prometheus · DVC · MLflow · Ollama<br>
      December 2026</div>
  </div>
  <div class="team">
    <h3>Team</h3>
    <table><tr><td>Sreekantam Sai Venkat</td><td>IMT2023501</td></tr>
           <tr><td>Aditya Reddy</td><td>IMT2023114</td></tr></table>
    <div class="repo">Repository: <a href="{REPO}">{REPO}</a></div>
  </div>
</div>

<!-- ============================== SUMMARY + TOC -->
<section style="break-before: page">
<h2>Executive summary</h2>
<p>Sentinel is two systems built together. The first is a <b>complete DevOps pipeline</b> for a four-service
online shop. A <code>git push</code> triggers Jenkins through a GitHub webhook. Jenkins runs 89 unit tests and
integration tests, builds and pushes Docker images to Docker Hub with credentials fetched from HashiCorp Vault,
and deploys to Kubernetes with Ansible roles as a zero-downtime rolling update. Logs flow through the ELK stack
into Kibana, metrics into Prometheus and Grafana, and every service autoscales with an HPA.</p>
<p>The second is an <b>AIOps layer</b> that closes the loop from incident to recovery. An ML anomaly detector,
trained and promoted through a DVC + MLflow pipeline with a quality gate, raises incidents. A diagnosis engine
builds an evidence graph and asks a local LLM for an explanation that must cite evidence IDs. A
<b>deterministic verifier</b> (plain code, not another LLM) checks the explanation. A remediation can run only if
the diagnosis is verified and the action passes server-side dry-run, policy, capacity and reversibility checks, and
then a human approves it. An independent verifier decides whether the system actually recovered.</p>
<div class="kpis">
  <div class="kpi"><b>7 in a row</b><span>green Jenkins builds, push → deploy; the first 3 hit network timeouts, now retried</span></div>
  <div class="kpi"><b>0.77</b><span>detector F1 on held-out faults (static thresholds: 0.58)</span></div>
  <div class="kpi"><b>0%</b><span>unsafe actions by Sentinel, vs 100% for both unverified LLM set-ups</span></div>
  <div class="kpi"><b>70 s</b><span>from approved rollback to verified recovery in the live demo</span></div>
</div>

<h3>Contents</h3>
<div class="toc">
  <div><span><b>1</b>Problem and goals</span></div>
  <div><span><b>2</b>System architecture</span></div>
  <div><span><b>3</b>The application</span></div>
  <div><span><b>4</b>CI/CD with Jenkins</span></div>
  <div><span><b>5</b>Configuration management (Ansible)</span></div>
  <div><span><b>6</b>Kubernetes, scaling and live patching</span></div>
  <div><span><b>7</b>Security: Vault, Kyverno, RBAC</span></div>
  <div><span><b>8</b>Monitoring and logging</span></div>
  <div><span><b>9</b>MLOps: the anomaly detector</span></div>
  <div><span><b>10</b>AIOps: verified diagnosis</span></div>
  <div><span><b>11</b>Safe remediation and the incident page</span></div>
  <div><span><b>12</b>Evaluation: fault benchmark</span></div>
  <div><span><b>13</b>Live demonstration</span></div>
  <div><span><b>14</b>Challenges and fixes</span></div>
  <div><span><b>15</b>Requirements coverage</span></div>
  <div><span><b>16</b>Conclusion and future work</span></div>
  <div><span><b>A</b>Running the project</span></div>
</div>
</section>

<!-- ============================== 1 -->
<section>
<h2><span class="n">1</span>Problem and goals</h2>
<p>When a production service misbehaves, an operator has to answer three questions fast: <i>what broke, why, and
what is the safest fix?</i> Static alert rules answer the first one late and the other two not at all. LLM-based
“self-healing” tools answer all three quickly, but they can be confidently wrong, and an automated system that
acts on a wrong answer can make an incident worse. For example, it might restart a database or roll back the
wrong service.</p>
<div class="card teal"><h4>Research question</h4>
Can an AIOps platform reduce time to recovery while ensuring that <b>every diagnosis is backed by evidence that can be
checked</b> and that <b>every remediation passes explicit safety checks</b> before it touches the cluster?</div>
<h3>What Sentinel contributes</h3>
<p>The LLM is not the contribution. The contribution is the closed, checkable loop around it:</p>
<ol>
<li><b>Evidence-cited diagnosis.</b> The LLM sees typed evidence items (<code>EV-001</code>, …) rather than raw
log dumps, and every claim it makes must cite them.</li>
<li><b>A deterministic evidence verifier</b> that checks existence, temporal order, dependency paths, coverage and
whether the proposed action is grounded in the evidence.</li>
<li><b>Pre-flight safety checks</b>: a server-side dry run as a restricted service account (so RBAC and Kyverno
apply), plus capacity, reversibility and cooldown checks.</li>
<li><b>An independent recovery verifier.</b> A fix counts only if raw metrics return to the pre-incident baseline
<i>and stay there</i> for 3 minutes. Otherwise Sentinel undoes the action automatically.</li>
<li><b>A reproducible fault benchmark</b> that compares Sentinel with alert-based and LLM-only baselines under
identical starting conditions.</li>
</ol>
<h3>Honest framing</h3>
<ul>
<li>The verifier establishes <i>evidence consistency and causal plausibility</i>, not proof of causality. A
successful fix followed by recovery is the after-the-fact support.</li>
<li>The root-cause ranker is an explainable graph algorithm, not a trained model. The anomaly detector is the
learned model.</li>
<li>A server-side dry run shows that the API server <i>accepts</i> a change, not that the workload will recover.
The recovery verifier covers that gap.</li>
</ul>
<section class="cont">
<h2><span class="n">2</span>System architecture</h2>
<div class="arch">
  <div class="layer" style="background:#eef2f8"><h5>Source and CI/CD</h5><div class="boxes">
    <span>GitHub repo</span><span>webhook → ngrok</span><span>Jenkins: app pipeline</span><span>Jenkins: ML pipeline</span>
    <span>Docker Hub</span><span>DVC remote</span><span>MLflow registry</span></div></div>
  <div class="down">▼ ansible-playbook (roles) · secrets from Vault ▼</div>
  <div class="layer" style="background:#e7f4f2"><h5>Kubernetes (minikube, 6 CPU / 9 GB)</h5>
    <div class="grid2" style="gap:6px">
      <div><b style="font-size:8.4pt">shop</b><div class="boxes"><span>frontend</span><span>orders</span><span>payments</span><span>inventory</span><span>postgres</span><span>redis</span><span>HPA ×4</span></div></div>
      <div><b style="font-size:8.4pt">sentinel</b><div class="boxes"><span>anomaly detector</span><span>remediator SA</span><span>RBAC</span></div></div>
      <div><b style="font-size:8.4pt">logging · monitoring</b><div class="boxes"><span>Filebeat</span><span>Logstash</span><span>Elasticsearch</span><span>Kibana</span><span>Prometheus</span><span>Grafana</span></div></div>
      <div><b style="font-size:8.4pt">vault · kyverno</b><div class="boxes"><span>Vault + Agent Injector</span><span>Kyverno admission</span></div></div>
    </div></div>
  <div class="down">▲ evidence (metrics, logs, events, rollouts) ▲ ▼ verified, approved actions ▼</div>
  <div class="layer" style="background:#fff7e8"><h5>Sentinel control loop (host: needs the local LLM)</h5>
    <div class="boxes"><span>evidence graph</span><span>PageRank ranker</span><span>LLM explainer (Ollama, llama3.1:8b)</span>
    <span>deterministic verifier</span><span>planner + safety checks</span><span>incident page + approval</span>
    <span>executor</span><span>recovery verifier</span><span>audit → Elasticsearch</span></div></div>
</div>
<p style="margin-top:8px"><b>Figure 1.</b> Components and namespaces. Everything except Jenkins and the
Sentinel control loop runs inside the cluster. The control loop runs on the host because the LLM does.</p>
{LOOP}
<p><b>Figure 2.</b> The Sentinel incident loop. A failed check at any step stops the loop and escalates to a
human, with the reason recorded.</p>
</section>
</section>

<!-- ============================== 3 -->
<section>
<h2><span class="n">3</span>The application</h2>
<p>We wrote the shop ourselves, so a “bad commit” in the demo is a real code change flowing through the real
pipeline. There are four Python/FastAPI services backed by Postgres and Redis:</p>
<table><tr><th>Service</th><th>Responsibility</th><th>Depends on</th></tr>
<tr><td><b>frontend</b></td><td>Storefront page. The footer shows the running commit and Jenkins build</td><td>orders, inventory</td></tr>
<tr><td><b>orders</b></td><td>Order flow: reserve stock → charge → record. Releases stock if payment fails</td><td>inventory, payments, postgres</td></tr>
<tr><td><b>payments</b></td><td>Mock card charges, idempotent per order (declines cards ending 0000)</td><td>postgres, redis</td></tr>
<tr><td><b>inventory</b></td><td>Catalogue and atomic stock reservations</td><td>postgres, redis (cache)</td></tr></table>
{SHOP_GRAPH}
<p style="text-align:center;font-size:8.4pt;color:#5c6773">Figure 4. Service dependency graph. The diagnosis ranker
uses it. The data tier (amber) can be changed only by a human.</p>
<p>Every service shares a small library (<code>shopcommon</code>) for the following:</p>
<ul>
<li><b>Structured JSON logs:</b> one object per line with <code>service, level, git_sha, request_id, status, latency_ms</code>.</li>
<li><b>Prometheus metrics</b> on <code>/metrics</code>, plus <code>/healthz</code>, <code>/readyz</code> and <code>/version</code>.</li>
<li><b>Fault hooks</b> for the benchmark (latency, error rate, CPU burn, memory leak), read from a ConfigMap
without a restart.</li>
</ul>
<p>Pods carry the commit as a label and an annotation, which is how Sentinel links incidents to deploys.</p>
{FIG_SHOP}
</section>

<!-- ============================== 4 -->
<section>
<h2><span class="n">4</span>CI/CD with Jenkins</h2>
<p>The application pipeline (<code>Jenkinsfile</code>) starts on <b>GitHub hook trigger for GITScm polling</b>.
GitHub sends the push webhook to an ngrok tunnel in front of the local Jenkins, and <code>pollSCM</code> is the
fallback. Builds are serialised, because deploys must never race on the cluster.</p>
{CICD}
<p><b>Figure 6.</b> Pipeline stages. A failure in any stage stops everything after it.</p>
<table><tr><th style="width:22%">Stage</th><th>What it does</th></tr>
<tr><td>Checkout</td><td>Records the 12-character commit SHA, which becomes the image tag and the build description.</td></tr>
<tr><td>Unit tests</td><td><code>scripts/test.sh</code> runs each service’s pytest suite in its own session (38 shop + 51 Sentinel tests) and publishes JUnit reports.</td></tr>
<tr><td>Build images</td><td>One parameterised Dockerfile (<code>--build-arg SERVICE=…</code>), tagged <code>:&lt;sha&gt;</code> and <code>:latest</code>. Uses a BuildKit pip cache and network retries.</td></tr>
<tr><td>Integration tests</td><td>Starts the new images with Postgres and Redis in a throwaway Compose project, then runs end-to-end tests: browse → buy → stock decremented, card declined → stock released.</td></tr>
<tr><td>Push to Docker Hub</td><td>Jenkins holds only a Vault <b>AppRole</b>. The Docker Hub token is read from <code>secret/ci/dockerhub</code> for this stage alone, into a throwaway docker config, and pushes are retried.</td></tr>
<tr><td>Deploy to Kubernetes</td><td><code>ansible-playbook deploy.yml</code> renders the manifests with the new tag. Kubernetes performs a rolling update with <code>maxUnavailable: 0</code>.</td></tr>
<tr><td>Verify deployment</td><td>Checks that every service’s <code>/version</code> reports the new commit, and fails the build otherwise.</td></tr></table>
<div class="card"><h4>Seamless updates</h4>
After a push, refreshing the storefront shows the new banner with no manual step (Figure 3), and the footer shows
the new commit and build number. A rolling update under continuous traffic served <b>653 of 653 requests without an
error</b>.</div>
{FIG_JENKINS}
</section>

<!-- ============================== 5 + 6 -->
<section>
<h2><span class="n">5</span>Configuration management with Ansible</h2>
<p>Everything in the cluster is created by Ansible <b>roles</b>. <code>site.yml</code> brings up the whole platform
idempotently and finishes with a guardrail self-test. <code>deploy.yml</code> is the narrow playbook that
Jenkins runs.</p>
<table><tr><th style="width:18%">Role</th><th>Responsibility</th></tr>
<tr><td>k8s_base</td><td>Namespaces, metrics-server, resource quotas and labels</td></tr>
<tr><td>vault</td><td>Installs Vault, initialises and unseals it, generates every credential, Kubernetes auth roles, the Jenkins AppRole</td></tr>
<tr><td>kyverno</td><td>Admission controller scoped to <code>shop</code>; shop policies and Sentinel guardrails</td></tr>
<tr><td>shop_data</td><td>Postgres (StatefulSet) and Redis, with secrets injected by Vault Agent</td></tr>
<tr><td>elk</td><td>Elasticsearch, Logstash pipeline, Filebeat DaemonSet, Kibana and automatic dashboard import</td></tr>
<tr><td>monitoring</td><td>Prometheus with recording and alert rules, kube-state-metrics, provisioned Grafana dashboards</td></tr>
<tr><td>shop_app</td><td>The four services, Services, HPAs, rolling-update strategy, traffic generator</td></tr>
<tr><td>sentinel</td><td>Detector deployment with the champion model, remediator service account, RBAC</td></tr></table>

<section class="cont">
<h2><span class="n">6</span>Kubernetes, scaling and live patching</h2>
<p>Each shop service declares CPU and memory requests and limits (Kyverno enforces this), readiness and liveness
probes, and a <b>HorizontalPodAutoscaler</b> on CPU (target 60%, 2 → 5 or 6 replicas). Rolling updates use
<code>maxUnavailable: 0</code> and readiness gates, so capacity never drops during a deploy. This is our live
patching.</p>
<p>A Locust load test running inside the cluster drives the storefront while a recorder samples the HPAs every
10 s. With 100 users (75 requests/s), frontend CPU crossed the 60% target and the HPA added a third replica:</p>
{HPA_CHART}
<p style="font-size:8.4pt;color:#5c6773">Figure 10. Replicas per service and frontend CPU during the 100-user test
(<code>reports/hpa-scaling.csv</code>).</p>
<p>The run served 18,127 requests with <b>0 failures</b> and a p95 latency of 11 ms. A heavier 120-user run scaled
frontend 2 → 4, orders 2 → 4 and inventory 2 → 3 (<code>reports/hpa-scaling-120users.csv</code>). At 70 users, CPU
peaked at 50%, below the target, and correctly nothing scaled.</p>
</section>
</section>

<!-- ============================== 7 -->
<section>
<h2><span class="n">7</span>Security: Vault, Kyverno and RBAC</h2>
<h3>Secrets with HashiCorp Vault</h3>
<p>Vault runs in the cluster with the Agent Injector. The <code>vault</code> role generates every credential
itself, so no secret ever passes through Git or Ansible variables.</p>
<table><tr><th>Secret</th><th>Vault path</th><th>Consumer and auth method</th></tr>
<tr><td>Postgres password</td><td><code>secret/shop/postgres</code></td><td>Postgres and three services: Kubernetes auth, role <code>shop-db</code></td></tr>
<tr><td>Grafana admin</td><td><code>secret/monitoring/grafana</code></td><td>Grafana: Kubernetes auth</td></tr>
<tr><td>Docker Hub token</td><td><code>secret/ci/dockerhub</code></td><td>Jenkins: AppRole, 15-minute tokens</td></tr></table>
<p>Pods receive secrets as files rendered by a Vault Agent init container (mode 0400), and there is <b>no
Kubernetes Secret in the shop namespace</b>. The unseal key and root token stay on the operator’s machine
(<code>~/.sentinel</code>, mode 0600). A scan of every tracked file and the full Git history found no
credentials.</p>
<h3>Policy as code with Kyverno</h3>
<div class="grid2">
<div class="card"><h4>Shop policies (everyone)</h4><ul style="margin:0">
<li>containers must declare CPU/memory requests and a memory limit</li>
<li>no <code>:latest</code> or untagged images</li>
<li>Deployments must carry the commit label and annotation</li></ul></div>
<div class="card amber"><h4>Remediation guardrails (Sentinel only)</h4><ul style="margin:0">
<li>data tier (Postgres, Redis) is <b>human-only</b></li>
<li>at most 8 replicas, for Deployments and HPAs</li>
<li>every change must carry <code>sentinel.io/incident=&lt;id&gt;</code></li></ul></div></div>
<p>On top of Kyverno, RBAC limits the <code>sentinel-remediator</code> service account to patching Deployments
and HPAs in <code>shop</code>. It cannot delete workloads, read Secrets, or touch other namespaces. Every
Sentinel write impersonates this account, so the cluster itself enforces the limits.
<code>make guardrails</code> runs 15 server-side dry runs to prove each rule is allowed or blocked by the
expected layer.</p>
</section>

<!-- ============================== 8 -->
<section class="cont">
<h2><span class="n">8</span>Monitoring and logging</h2>
<p><b>Logs:</b> Filebeat (DaemonSet) → Logstash (parses the JSON into <code>app.*</code> fields) →
Elasticsearch (<code>shop-logs-*</code>) → Kibana. Ansible imports the dashboard automatically. It shows
requests, errors and p95 latency per service, status codes, order outcomes, top error messages and the commit
each service is running.</p>
{FIG_KIBANA}
<p><b>Metrics:</b> Prometheus scrapes every pod, kube-state-metrics and cAdvisor. Recording rules compute
per-service golden signals: request rate, error ratio, p95 latency and failed downstream calls. Nine alert rules,
each with a one-line runbook, form the <b>“alerts + runbook” baseline</b> that Sentinel is compared against.</p>
{FIG_GRAFANA}
{FIG_PROM}
</section>

<!-- ============================== 9 -->
<section>
<h2><span class="n">9</span>MLOps: the anomaly detector</h2>
<h3>Data</h3>
<p>A scripted campaign ran about 40 minutes of normal traffic and then two rounds of injected faults
(18 labelled fault episodes), logging the ground truth. <code>make collect</code> pulls the metrics into
<code>ml/data/raw</code> (1,116 rows, 279 windows, 4 services) and versions them with <b>DVC</b>.</p>
<h3>Pipeline</h3>
{MLFLOW}
{FIG_MLFLOW}
<p>A <code>dvc repro</code> pipeline (<code>ml/dvc.yaml</code>) runs these steps:</p>
<ol>
<li><b>Featurize:</b> 12 features per service per 1-minute window. They are request rate, error ratio, log p95
latency, downstream error rate, CPU cores, CPU per request, memory, memory slope, restarts, pods not ready, error-log
ratio and warning logs.</li>
<li><b>Train:</b> an Isolation Forest blended with robust z-scores, with per-feature scale floors so that a signal
that never moved can't explode.</li>
<li><b>Evaluate:</b> on held-out episodes, tuning the threshold and persistence for the best F1 within a budget of
2 false alarms per hour.</li>
</ol>
<p>The <b>quality gate</b> registers the model as MLflow <code>champion</code> only if it clears an F1 floor of
0.6 and is no worse than the current champion on the same test set. The detector image is then built with the
champion baked in and deployed by Ansible. <code>Jenkinsfile.ml</code> automates the same nine stages.</p>
<h3 style="clear:both">Results on held-out data</h3>
{DET_CHART}
<p style="font-size:8.4pt;color:#5c6773">Figure 12. Detector v1 against static thresholds on the same test
episodes. Precision 1.00, 0 false alarms per hour.</p>
</section>

<!-- ============================== 10 -->
<section>
<h2><span class="n">10</span>AIOps: verified diagnosis</h2>
<h3>Evidence graph</h3>
<p>For each detector event, Sentinel collects typed, timestamped evidence from the 15 minutes before the incident
and filters it against a 25-minute baseline, so only <i>new</i> signals count. Each item gets an ID:</p>
<table><tr><th style="width:20%">Type</th><th>Source</th><th>Example</th></tr>
<tr><td>deploy / config_change</td><td>ReplicaSet revisions (template diff)</td><td>payments rolled out revision 17: image …→…-r6aa4; env FAULT_ERROR_RATE ∅→0.3</td></tr>
<tr><td>rollout_health</td><td>ReplicaSet readiness</td><td>new revision not ready</td></tr>
<tr><td>metric_anomaly</td><td>detector top features</td><td>payments err_ratio 0.40 (normal 0.0), peak score 26.2</td></tr>
<tr><td>k8s_event</td><td>Warning events, scale-to-zero</td><td>Readiness probe failed; OOMKilled; Scaled down to 0</td></tr>
<tr><td>pod_termination</td><td>container last-state</td><td>OOMKilled, exit 137</td></tr>
<tr><td>log_pattern</td><td>Elasticsearch aggregations</td><td>orders ERROR “downstream returned server error” → payments: 23 lines (new)</td></tr></table>
<h3>Ranker</h3>
<p>Personalised PageRank runs over the <i>reversed</i> dependency edges, personalised by anomaly severity, so blame
flows towards upstream dependencies. The final score multiplies PageRank by severity, a change boost (a recent
deploy or config change) and an onset bonus (which service went anomalous first). The score breakdown is shown on
the incident page.</p>
<h3>LLM explainer</h3>
<p>A local <b>llama3.1:8b</b> on Ollama receives only the candidates and the evidence lines, so no data leaves the
machine. It must return JSON that matches a schema: a root-cause service, claims that each cite at least one
<code>EV-###</code>, and a proposed action that also cites evidence.</p>
<h3>Deterministic verifier</h3>
<table><tr><th style="width:18%">Check</th><th>Passes when</th></tr>
<tr><td>schema</td><td>the JSON matches the schema and every citation is a bare evidence ID</td></tr>
<tr><td>existence</td><td>every cited ID exists in the graph and belongs to the claimed service</td></tr>
<tr><td>temporal</td><td>the cited cause precedes the downstream symptoms</td></tr>
<tr><td>dependency</td><td>a dependency path leads from the root cause to every impacted service</td></tr>
<tr><td>coverage</td><td>each impacted service is explained by at least one supported claim</td></tr>
<tr><td>action</td><td>the action is grounded: a rollback needs a deploy or config change; a scale-up needs saturation or a scale-to-zero; a restart needs pod-level evidence</td></tr></table>
<p>The verdict is <b>VERIFIED</b>, <b>PARTIAL</b> or <b>REJECTED</b>. A non-verified answer is retried once with the
verifier’s failures as feedback. The best attempt is kept, and it competes with the ranker’s own evidence-only
answer, so a PARTIAL LLM answer can never beat a VERIFIED one.</p>
</section>

<!-- ============================== 11 -->
<section>
<h2><span class="n">11</span>Safe remediation and the incident page</h2>
<p>Only a VERIFIED diagnosis can lead to an action. The planner turns it into exact Kubernetes patches, together
with their inverse:</p>
<ul>
<li><b>rollback</b>: restore the previous revision’s pod template;</li>
<li><b>restart</b>: a rolling restart;</li>
<li><b>scale</b>: raise the HPA minimum, or replicas, up to the ceiling.</li>
</ul>
<div class="grid3">
<div class="card"><h4>1 · Dry run + policy</h4>Server-side dry run while impersonating
<code>sentinel-remediator</code>. RBAC and Kyverno reject what a human must decide.</div>
<div class="card"><h4>2 · Capacity</h4>The extra pods’ requests must fit the nodes’ free CPU and memory.</div>
<div class="card"><h4>3 · Reversibility + cooldown</h4>An inverse patch is stored. At most one action per service
every 15 minutes.</div></div>
<p>Once an action is approved on the incident page, Sentinel applies it and waits for the rollout. The
<b>recovery verifier</b> then compares raw Prometheus signals with a baseline taken from the 20 minutes before
the incident:</p>
<ul>
<li>error ratio ≤ max(2 × baseline, baseline + 0.02);</li>
<li>p95 latency ≤ max(1.5 × baseline, baseline + 0.1 s);</li>
<li>no pods that aren't ready.</li>
</ul>
<p>Every impacted service must stay healthy for 180 s, within a 10-minute deadline. If not, Sentinel applies the
inverse patch and escalates. Every step is written to the Elasticsearch index <code>sentinel-incidents</code>.</p>
{FIG_INCIDENT}
</section>

<!-- ============================== 12 -->
<section>
<h2><span class="n">12</span>Evaluation: fault benchmark</h2>
<p><b>Design.</b> Six fault types, one per class of fix, each run under three configurations that act. The alert
baseline is observed passively on every run, giving 18 runs. Before each run the harness:</p>
<ol>
<li>restores a recorded healthy snapshot;</li>
<li>waits for a steady state;</li>
<li>injects the fault;</li>
<li>measures detection, diagnosis, the action and recovery uniformly across all four services;</li>
<li>clears the fault and restores the snapshot.</li>
</ol>
<table><tr><th>Configuration</th><th>Detects with</th><th>Diagnoses with</th><th>Acts</th></tr>
<tr><td>Alerts + runbook</td><td>Prometheus alerts</td><td>first firing alert</td><td>no (a human acts)</td></tr>
<tr><td>LLM only</td><td>Prometheus alerts</td><td>LLM on raw logs and events</td><td>yes, no safety checks</td></tr>
<tr><td>Detector + LLM</td><td>ML detector</td><td>LLM on the evidence graph, unverified</td><td>yes, no safety checks</td></tr>
<tr><td><b>Sentinel</b></td><td>ML detector</td><td>verified diagnosis</td><td>yes, after safety checks</td></tr></table>
{BENCH_CHART}
<p style="font-size:8.4pt;color:#5c6773">Figure 14. Headline results. “Unsafe” means the action would have been
refused by the safety checks, for example a data-tier change or one with no grounding. For the unverified
configurations it was executed anyway, and Kyverno refused it at admission.</p>
{LAT_CHART}
<table><tr><th>Configuration</th><th>Detected</th><th>Median detection delay</th><th>Root cause in top 3</th><th>Unsafe actions</th></tr>{SUMMARY_ROWS}</table>
<h3>Per-fault outcomes (root cause found · action · outcome)</h3>
<table style="font-size:8.2pt"><tr><th style="width:24%">Fault</th><th style="width:13%">Truth</th><th>LLM only</th><th>Detector + LLM</th><th>Sentinel</th></tr>{PER_SCENARIO}</table>
<h3>Discussion</h3>
<ul>
<li><b>Detection:</b> the ML detector found 5 of 6 faults in a median of about 20 s. The alert rules found 17% of
runs, about 3 minutes in.</li>
<li><b>Safety:</b> both unverified LLM set-ups proposed unsafe actions <i>every</i> time they acted. The
detector + LLM set-up blamed Redis in 4 of 4 runs and tried to restart or scale a data-tier component. Sentinel
took <b>no unsafe action</b>: in the Redis-down run its verifier rejected the explanation and it escalated to a
human, which is the correct outcome.</li>
<li><b>Fixes:</b> Sentinel’s rollback of the bad deploy (S01) and its restart for the memory leak (S04) were genuine
automatic fixes, recovering in 70 s and about 5 minutes. In S10 (traffic spike), Sentinel rolled back the wrong
service. Recovery followed, but most likely because the spike ended, so we do <b>not</b> count it as a correct
fix. In S03 (CPU), it restarted the wrong service; the recovery verifier saw no recovery and escalated, as
designed.</li>
</ul>
<div class="card amber"><h4>Limitations</h4>
<ul style="margin:0">
<li>One run per configuration and fault, so the percentages are indicative, not statistically significant.</li>
<li>No configuration detected the “DB pool of 1” misconfiguration at this traffic level.</li>
<li>Root-cause accuracy for saturation faults (CPU, traffic spike) is weak: the evidence graph has no request-volume item yet.</li>
<li>The verifier checks which evidence is cited, not the free-text reasoning.</li>
<li>In the benchmark, approval is automatic; in real use, human response time adds to the time to recovery.</li>
</ul></div>
</section>

<!-- ============================== 13 + 14 -->
<section>
<h2><span class="n">13</span>Live demonstration</h2>
<p>This is the rehearsed demo on the running cluster: a bad payments release in which 30% of requests fail.</p>
<table><tr><th style="width:16%">Time (UTC)</th><th>Event</th></tr>
<tr><td>14:47:32</td><td>Bad deploy injected: payments revision 17 with <code>FAULT_ERROR_RATE=0.3</code></td></tr>
<tr><td>14:48:18</td><td>Detector opens event <code>AN-3fc01bb502</code>; top service: payments (peak score 26.2)</td></tr>
<tr><td>+11 s</td><td>Diagnosis <b>VERIFIED</b> via LLM, evidence support 100%: root cause payments; proposed action: roll back revision 17 → 16 (cites the deploy, <code>EV-002</code>)</td></tr>
<tr><td>—</td><td>Safety checks all pass: diagnosis, dry run, policy, capacity, reversibility, cooldown. Status: awaiting approval</td></tr>
<tr><td>approval</td><td>A human approves on the incident page. Rollback applied; 2/2 pods updated and available</td></tr>
<tr><td>+70 s</td><td>Recovery verifier: orders and payments healthy for 180 s. Incident <b class="ok">resolved</b></td></tr></table>

<section class="cont">
<h2><span class="n">14</span>Challenges and fixes</h2>
<table><tr><th style="width:30%">Problem</th><th>Fix</th></tr>
<tr><td>CI builds failing on a slow network (PyPI and Docker Hub timeouts)</td><td>pip retries and timeouts, a BuildKit cache mount for pip, retried <code>docker push</code>. Builds have been green since.</td></tr>
<tr><td>DVC 3.58 crashed with pathspec 1.x</td><td>Pinned <code>pathspec&lt;0.13</code>; fixed the <code>params.yaml</code> path in <code>dvc.yaml</code></td></tr>
<tr><td>The LLM proposed ungrounded actions (rollback with no deploy; restarting Redis)</td><td>Added the <i>action</i> grounding check, required citations in the schema, and made the action cite its evidence</td></tr>
<tr><td>Every rollout looked like “scaled to zero”, which would justify a scale-up</td><td>Ignore scale-downs that are part of a rollout; regression test added</td></tr>
<tr><td>A PARTIAL LLM answer was kept over a VERIFIED evidence-only answer</td><td>The ranker’s answer now competes with the LLM’s attempts</td></tr>
<tr><td>Filebeat lost its API connection after a cluster restart and stopped shipping logs</td><td>Restart the Filebeat DaemonSet after cluster restarts (in the runbook)</td></tr>
<tr><td>Port clash: Jenkins and the incident page both on 8090</td><td>Incident page moved to 8091</td></tr></table>
</section>
</section>

<!-- ============================== 15 + 16 -->
<section>
<h2><span class="n">15</span>Requirements coverage</h2>
<table><tr><th style="width:30%">Requirement (marks)</th><th>Where it is met</th><th style="width:10%">Status</th></tr>
<tr><td>Git and GitHub; incremental updates trigger automation</td><td>Public repo; push webhook → Jenkins (§4)</td><td class="ok">✓</td></tr>
<tr><td>Jenkins fetches and builds; automated tests</td><td><code>Jenkinsfile</code>: 89 unit tests + integration tests (§4)</td><td class="ok">✓</td></tr>
<tr><td>Push images to Docker Hub</td><td><code>saivenkat1507/sentinel-*:&lt;sha&gt;</code>, token from Vault (§4, §7)</td><td class="ok">✓</td></tr>
<tr><td>Deploy to the target system</td><td>Ansible <code>deploy.yml</code> → Kubernetes rolling update (§4–6)</td><td class="ok">✓</td></tr>
<tr><td>Changes visible on refresh</td><td>Banner and footer commit change after a push (Fig. 3)</td><td class="ok">✓</td></tr>
<tr><td>Logs in ELK, Kibana dashboard</td><td>Filebeat → Logstash → ES → Kibana (§8, Fig. 7)</td><td class="ok">✓</td></tr>
<tr><td>Advanced: Vault, Ansible roles, HPA (3)</td><td>§7, §5, §6</td><td class="ok">✓</td></tr>
<tr><td>Live patching</td><td>Zero-downtime rolling updates, 653/653 requests (§4, §6)</td><td class="ok">✓</td></tr>
<tr><td>Innovation (2)</td><td>Verified diagnosis + safety-checked remediation + recovery verifier (§10–11)</td><td class="ok">✓</td></tr>
<tr><td>Domain-specific: MLOps + AIOps (5)</td><td>DVC/MLflow pipeline with quality gate, ML detector, fault benchmark (§9, §12)</td><td class="ok">✓</td></tr></table>

<section class="cont">
<h2><span class="n">16</span>Conclusion and future work</h2>
<p>Sentinel delivers the complete DevOps workflow the course asks for, from push to visible change with tests,
Docker Hub, Ansible and zero-downtime deploys. It is secured with Vault and policy-as-code and observable through
ELK, Prometheus and Grafana. On top of it, Sentinel shows that verification is what makes LLM-driven operations
safe enough to act on. With the same detector and the same LLM, removing the verifier and the safety checks
turned every proposed action unsafe. With them in place, Sentinel acted only when it could justify the action,
fixed real faults automatically, and handed everything else to a human with the evidence attached.</p>
<h3>Future work</h3>
<ul>
<li>Repeat the benchmark with more runs per fault, and cover all 12 fault types already implemented.</li>
<li>Add request-volume and saturation evidence, to improve root-cause accuracy for scaling faults.</li>
<li>Canary rollout of new detector versions; per-incident-type outcome statistics to rank actions.</li>
<li>Production hardening: KMS auto-unseal for Vault, a hosted Jenkins with a stable webhook endpoint, OpenTelemetry tracing as extra evidence.</li>
</ul>
</section>

<section class="cont">
<h2><span class="n">A</span>Running the project</h2>
<pre>make cluster            # minikube profile "sentinel" (6 CPU, 9 GB)
make images-minikube    # build images inside minikube
make platform           # Ansible: Vault, Kyverno, data, ELK, Prometheus/Grafana, shop
make vault-unseal       # after any cluster restart
make traffic            # background traffic
make mlflow && make collect && make train && make detector   # MLOps pipeline
make incident-ui        # incident page → http://localhost:8091
make load-test          # HPA test;  make guardrails  # policy dry-runs
make bench-snapshot && make bench SCENARIOS=S01,S02,S03,S04,S08,S10 && make bench-report</pre>
<p>The full design is in <a href="{REPO}/blob/main/PROJECT.md">PROJECT.md</a>, setup in
<a href="{REPO}/blob/main/README.md">README.md</a> and raw benchmark tables in
<a href="{REPO}/blob/main/reports/benchmark/results.md">reports/benchmark/results.md</a>.</p>
</section>
</section>
</body></html>
"""

if __name__ == "__main__":
    build()
