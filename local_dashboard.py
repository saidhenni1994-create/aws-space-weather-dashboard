"""Serve a local dashboard backed by the production handlers and Moto."""
import html
import json
import os
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import boto3
from moto import mock_aws

from backend import weather
from backend.operations import NAMESPACE, dispatch
from local_services import ARCHIVE, create_services


def dashboard_html(items, solar_wind):
    archived = boto3.client("s3").list_objects_v2(Bucket=ARCHIVE)["KeyCount"]
    metrics = boto3.client("cloudwatch").list_metrics(Namespace=NAMESPACE)["Metrics"]
    rows = "".join(
        f'<tr><td><time datetime="{html.escape(row["observed_at"])}">'
        f'{datetime.fromisoformat(row["observed_at"]):%b %d, %H:%M} UTC</time></td>'
        f'<td>{html.escape(row["source"])}</td><td>{row["kp"]:.2f}</td>'
        f'<td><span class="{"storm" if row["kp"] >= 5 else "normal"}">'
        f'{"Storm threshold" if row["kp"] >= 5 else "Below threshold"}</span></td></tr>'
        for row in items
    )
    wind_rows = "".join(
        f'<tr><td>{datetime.fromisoformat(row["observed_at"]):%b %d, %H:%M} UTC</td>'
        f'<td>{row["speed_km_s"]:.0f}</td><td>{row["density_cm3"]:.1f}</td>'
        f'<td>{row["temperature_k"]:,.0f}</td></tr>'
        for row in solar_wind
    )
    peak = max((row["kp"] for row in items), default=0)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Space Weather Dashboard</title><style>
:root{{color-scheme:dark;--bg:#091320;--panel:#111f31;--line:#2c3d54;--text:#eaf2ff;--muted:#b0c1d7;--accent:#78ead5}}
*{{box-sizing:border-box}}
body{{margin:0;background:radial-gradient(ellipse at 80% 0%,#172e44,var(--bg) 60%);color:var(--text);font:1rem/1.5 system-ui,sans-serif}}
main{{max-width:1080px;margin:auto;padding:3rem 1.5rem}}
h1{{font-size:clamp(2.2rem,5vw,4rem);line-height:1.08;letter-spacing:-.045em;margin:.4rem 0}}
h2{{margin:0;font-size:1.25rem}}
header p,.subtle{{color:var(--muted)}}
.label{{color:var(--accent);font:.85rem ui-monospace,monospace}}
.cards{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1rem;margin:2rem 0}}
.cards div,section{{background:var(--panel);border:1px solid var(--line);border-radius:.85rem;padding:1.15rem}}
dt{{color:var(--muted)}}dd{{font-size:2.1rem;font-weight:700;margin:0}}
table{{width:100%;border-collapse:collapse;text-align:left;font-variant-numeric:tabular-nums;font-size:.95rem;margin-top:.6rem}}
th,td{{padding:.65rem .35rem;border-bottom:1px solid var(--line)}}
th{{color:var(--muted)}} .storm{{color:#ffd483;font-weight:650}} .normal{{color:var(--accent)}}
section + section{{margin-top:1rem}} a{{color:var(--accent)}} footer{{margin-top:1rem}}
@media(max-width:550px){{main{{padding:1.5rem .9rem}}.cards{{gap:.45rem;margin:1.2rem 0}}
.cards div,section{{padding:.65rem}}dt,table{{font-size:.77rem}}dd{{font-size:1.55rem}}}}
</style></head><body><main>
<header><span class="label">LOCAL DEMO · SYNTHETIC OBSERVATIONS</span>
<h1>Space Weather Dashboard</h1>
<p>Track planetary Kp and solar wind plasma readings. Kp values at or above 5 qualify for a geomagnetic storm alert.</p></header>
<dl class="cards"><div><dt>Peak Kp</dt><dd>{peak:.2f}</dd></div>
<div><dt>Archived readings</dt><dd>{archived}</dd></div>
<div><dt>Metric series</dt><dd>{len(metrics)}</dd></div></dl>
<section aria-labelledby="reading-title"><h2 id="reading-title">Recent observations</h2>
<table><thead><tr><th scope="col">Observed</th><th scope="col">Feed format</th>
<th scope="col">Kp</th><th scope="col">Alert threshold</th></tr></thead><tbody>{rows}</tbody></table></section>
<section aria-labelledby="wind-title"><h2 id="wind-title">Solar wind plasma</h2>
<table><thead><tr><th scope="col">Observed</th><th scope="col">Speed (km/s)</th>
<th scope="col">Density (cm⁻³)</th><th scope="col">Temperature (K)</th></tr></thead><tbody>{wind_rows}</tbody></table></section>
<footer class="subtle"><a href="/observations">Kp JSON</a> · <a href="/solar-wind">Solar wind JSON</a> · AWS service calls are simulated with Moto.</footer>
</main></body></html>"""


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in {"/", "/observations", "/solar-wind"}:
            self.send_error(404)
            return
        read = weather.latest_solar_wind if self.path == "/solar-wind" else weather.latest
        payload = read({}, None)["body"]
        content_type = "application/json"
        if self.path == "/":
            wind = json.loads(weather.latest_solar_wind({}, None)["body"])
            payload = dashboard_html(json.loads(payload), wind)
            content_type = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(payload.encode())


if __name__ == "__main__":
    os.environ.update(AWS_DEFAULT_REGION="us-east-1", AWS_EC2_METADATA_DISABLED="true")
    with mock_aws():
        settings, _ = create_services()
        now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        feed = [{"time_tag": (now - timedelta(hours=index * 3)).isoformat(), "Kp": value}
                for index, value in enumerate(("5.33", "4.00", "3.33", "2.67"))]
        with patch.dict(os.environ, {**settings, "NASA_API_KEY": ""}):
            with patch.object(weather, "fetch_json", return_value=feed):
                weather.ingest({}, None)
            plasma = [
                {"time_tag": (now - timedelta(minutes=index * 15)).isoformat(), "active": True,
                 "proton_density": str(5.1 + index), "proton_speed": str(485 - index * 17),
                 "proton_temperature": str(59100 - index * 3200)} for index in range(3)
            ]
            with patch.object(weather, "fetch_json", return_value=plasma):
                weather.ingest_solar_wind({}, None)
            dispatch({}, None)
            with HTTPServer(("127.0.0.1", 3001), Dashboard) as server:
                server.serve_forever()
