# UniFi Protect air quality

Use one local UniFi Protect console per exporter deployment. The worker reads the console's sensor inventory
once per poll and serves all matching `UP-AirQuality` devices on `/metrics/unifi-air-quality`.

## Configuration

Create a dedicated local account with Protect Viewer permissions. A Viewer may see other Protect devices.
Set `UNIFI_PROTECT_USERNAME` and `UNIFI_PROTECT_PASSWORD` in the process environment or your secret manager.

```yaml
exporters:
  tapo:
    enabled: false  # Set true to keep collecting plug readings.
  unifi_air:
    enabled: true
    host: protect.example.net
    port: 443
    refresh_interval: 30
    request_timeout: 10
    # ca_file: /etc/ssl/protect-ca.pem
    # username_env_key: UNIFI_PROTECT_USERNAME
    # password_env_key: UNIFI_PROTECT_PASSWORD
```

Use the console's DNS name or IP address and a certificate valid for that address.
For a private CA, mount its public certificate read-only in the container and set `ca_file` to the container path.
Use `prom-exporter --config config.yaml --no-write-config` with a mounted configuration.

The worker logs into UniFi OS over HTTPS and reads the Protect bootstrap using a session cookie.
The public Protect 7.4.102 sensor schema exposes light, humidity and temperature. The bootstrap also provides
continuous particulate, gas and index readings. This private interface can change with console and firmware updates.
[Protect integration schema](https://apidoc-cdn.ui.com/protect/v7.4.102/integration.json)
and [reference exporter](https://github.com/jgrig472/unifi_air_monitor_prometheus_exporter).

## Troubleshooting a poll

Check the exporter log for the poll failure reason. For authentication failures, verify the two credential references.
For permission failures, confirm the local account has Protect Viewer access. For TLS errors, check the controller
hostname against the certificate and supply the issuing CA. Each bootstrap is limited to 4 MiB on the wire and after
decoding. An oversized console inventory produces a size-limit diagnostic. After a failed poll the worker backs off
with jitter and continues trying. The other endpoint stays available while it recovers.

## Interpreting readings

Measurements include carbon dioxide (ppm), PM1, PM2.5, PM4 and PM10 (µg/m³), temperature (°C), relative humidity (%),
and AQI, VOC, NOx and vape indices where available. Gauges retain valid zeroes. Gaps indicate unavailable readings.
TVOC is deferred pending verification of its unit. Sensor IDs identify time series across renames, and
`unifi_air_sensor_info` carries the display name.
[Sensor specifications](https://techspecs.ui.com/unifi/accessories/up-airquality).

Prometheus `up` describes the scrape endpoint. `unifi_air_controller_up` records the controller poll result.
A successful poll with zero matching sensors has inventory zero. Check the last successful poll timestamp, failure
counters and inventory when readings disappear. The timestamp measures receipt by the exporter.
A private sensor record may lack a reliable physical observation time.

## Local verification before release

Save the example configuration under `scratch/unifi-validation.yaml`, set the two credential variables, and run:

```sh
uv run --locked prom-exporter --config scratch/unifi-validation.yaml --no-write-config
# In a second terminal
curl --fail --silent http://localhost:8090/metrics/unifi-air-quality
```

Record the Protect application and sensor firmware versions. With the Viewer account, compare one sensor's CO₂,
temperature, humidity, particulate readings and indices against the Protect UI over at least two polls.
Confirm expected gaps for unavailable fields and verify device connectivity where the firmware reports it.
Retain only an anonymized sensor record if contributing a fixture. Remove session details, console addresses,
usernames, MAC addresses, site and device names, and unrelated inventory.
