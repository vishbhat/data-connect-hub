# FIPS support in the Python SDK

The Python SDK can use the host's FIPS-enabled OpenSSL for REST and Flight SQL connections. The SDK itself does not implement cryptography.

## What changed for REST

REST uses `httpx` and Python's `ssl` module. No REST-specific changes were required. REST uses the host's FIPS OpenSSL when it runs with a RHEL-based system Python on a FIPS-enabled host.

## What changed for Flight SQL

1. Flight SQL previously used the ADBC Flight SQL driver, whose Go-based TLS implementation could not use the host's FIPS provider.
2. ADBC was replaced with `pyarrow.flight`.
3. FIPS-enabled Flight SQL requires `pyarrow` from the Red Hat AI Python index. The PyPI `pyarrow` wheel includes its own OpenSSL and does not use the host's FIPS provider.
4. Flight SQL must run in a Python 3.12 RHOAI workbench or AIPCC image.

## FIPS features

- `fips_status()` reports the FIPS configuration of the current Python process. 
- `require_fips=True` prevents the client from running when the host is not FIPS-compliant.
- `DCH_REQUIRE_FIPS=1` enables the same check through an environment variable.

Check the environment with:

```python
from data_connect_hub import fips_status

print(fips_status())
```

Example response in a Flight-enabled environment:

```text
FipsStatus(host_fips=True, rest_tls='fips', flight_system_openssl=True, pyarrow_version='25.0.1', pyarrow_error=None)
```

A REST-only environment reports `flight_system_openssl=None` and `pyarrow_version=None`. Both environments should report `host_fips=True` and `rest_tls='fips'`. A Flight SQL environment should also report `flight_system_openssl=True`.

Enforce FIPS with:

```python
from data_connect_hub import DataConnectClient

client = DataConnectClient(
    endpoint="gateway.example.com:443",
    token="TOKEN",
    tenant_id="TENANT",
    require_fips=True,
)
```

If the checks fail, the client raises `DCHConfigError` before making a request. For example, on a host that is not running in FIPS mode:

```text
DCHConfigError: require_fips is set but the environment is not FIPS-compliant: the host is not in FIPS mode (/proc/sys/crypto/fips_enabled is not 1). Run in a FIPS-enabled RHEL-based environment such as an RHOAI workbench on a FIPS cluster.
```

## Guides

- [REST on a FIPS cluster](../user-guide/fips-rest-only.md)
- [REST and Flight SQL on a FIPS-enabled OpenShift AI cluster](../user-guide/fips-rest-flight.md)
