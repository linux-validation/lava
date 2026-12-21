# Prometheus

LAVA exposes the state of the lab in the
[Prometheus text exposition format][prometheus-format]. This allows admins to
graph and alert on the number of devices, workers and jobs using
[Prometheus][prometheus] and [Grafana][grafana].

## Endpoint

The metrics are served by `lava-server` at:

```text
https://<lava-server>/v1/prometheus/
```

If the instance is served under a sub-path (`MOUNT_POINT` setting), the path is
relative to that mount point.

The endpoint only needs `GET` requests and answers with the
`text/plain; version=0.0.4` content type.

!!! note "Health endpoint"
    The sibling endpoint `/v1/healthz/` can be used for simple liveness checks.
    It does not expose any metrics.

## Authentication

The endpoint can be queried anonymously. In this case, only the device types
that are visible to anonymous users are reported in the `device_type` metrics.

To also see the [hidden device types](../../introduction/glossary.md#hidden-device-type),
authenticate with HTTP Basic authentication:

* the **username** is the LAVA username
* the **password** is an authentication token created for that user

The reported device types are then the ones visible to that user. Using an
unknown username or token returns `400 Bad Request`. Only the `Basic` scheme is
supported and tokens of inactive users are rejected.

```shell
curl --user <username>:<token> https://<lava-server>/v1/prometheus/
```

!!! warning "Use https"
    Basic authentication does not encrypt the token. Always use `https` when
    sending credentials.

## Metrics

!!! info "Retired devices and workers"
    Retired devices and retired workers are never counted.

### Devices

| Metric                           | Description                                                                                                 |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `devices_not_retired`            | Number of devices that are not retired                                                                      |
| `devices_online`                 | Number of devices with a `Good` or `Unknown` health, attached to an online worker (devices that can run jobs) |
| `devices_running`                | Number of devices in the `Reserved` or `Running` state                                                      |
| `jobs_running`                   | Number of running jobs that have a device assigned                                                          |
| `devices_health_check_total`     | Number of devices that have a last health-check job                                                         |
| `devices_health_check_complete`  | Number of devices whose last health-check job is `Finished`                                                 |

### Device types

The `device_type` metric has two labels: `name` (the device-type name) and
`state`.

| `state`       | Description                                                                                                                          |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `idle`        | Idle devices with a `Good` or `Unknown` health, attached to an online worker. Jobs can start right now                               |
| `busy`        | Devices that are `Reserved` or `Running`                                                                                             |
| `offline`     | Idle devices that can't take jobs: the worker is offline or the health is not `Good` or `Unknown`. Devices in maintenance are not counted here |
| `maintenance` | Devices with the `Maintenance` health                                                                                                |
| `queue`       | Number of jobs in the `Submitted` state that request this device type                                                                |

### Workers

| Metric                | Description                                        |
| --------------------- | -------------------------------------------------- |
| `workers_not_retired` | Number of workers that are not retired             |
| `workers_online`      | Number of workers in the `Online` state            |
| `workers_offline`     | Number of workers in the `Offline` state           |
| `workers_maintenance` | Number of workers with the `Maintenance` health    |
| `workers_active`      | Number of workers with the `Active` health         |

### Example output

```text
# TYPE devices_online counter
devices_online 12
# TYPE devices_not_retired counter
devices_not_retired 15
# TYPE devices_running counter
devices_running 4
# TYPE jobs_running counter
jobs_running 4
# TYPE devices_health_check_total counter
devices_health_check_total 15
# TYPE devices_health_check_complete counter
devices_health_check_complete 13
# TYPE device_type counter
device_type{name="qemu",state="idle"} 3
device_type{name="qemu",state="busy"} 2
device_type{name="qemu",state="offline"} 0
device_type{name="qemu",state="maintenance"} 0
device_type{name="qemu",state="queue"} 5
# TYPE workers_not_retired counter
workers_not_retired 3
# TYPE workers_online counter
workers_online 3
# TYPE workers_offline counter
workers_offline 0
# TYPE workers_maintenance counter
workers_maintenance 0
# TYPE workers_active counter
workers_active 3
```

!!! note "Counters or gauges"
    All the metrics are declared with the `counter` type but they are
    point-in-time values that can go up and down. Treat them as gauges in
    queries and dashboards: do not use `rate()` or `increase()` on them.

## Configure Prometheus

Add a scrape job to `prometheus.yml`. The metrics path has to be set explicitly
as it is not `/metrics`:

```yaml
scrape_configs:
  - job_name: lava
    metrics_path: /v1/prometheus/
    scheme: https
    scrape_interval: 1m
    static_configs:
      - targets: ["lava.example.com"]
    # Optional: only needed to see hidden device types
    basic_auth:
      username: prometheus
      password_file: /etc/prometheus/lava-token
```

Each scrape runs a few database queries: a scrape interval of one minute is a
good default.

## Queries and alerts

Jobs waiting for a device, per device type:

```text
device_type{state="queue"} > 0
```

Device types with queued jobs and no idle device:

```text
device_type{state="queue"} > 0 and on(name) device_type{state="idle"} == 0
```

Alert when a worker is offline:

```yaml
groups:
  - name: lava
    rules:
      - alert: LavaWorkerOffline
        expr: workers_offline > 0
        for: 10m
        annotations:
          summary: "{{ $value }} LAVA worker(s) offline"
```
