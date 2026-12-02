"""Minimal RHOAI DataScienceCluster lifecycle and functional coverage."""

from __future__ import annotations

import contextlib
import uuid

import httpx
import pytest

from data_connect_hub import CredentialField, DataConnectClient, InlineCredentials
from data_connect_hub.client import _build_urls

from .conftest import RHOAIState

pytestmark = pytest.mark.rhoai


def test_01_dsc_enable_creates_ready_dch(rhoai_state: RHOAIState) -> None:
    """DSC Managed installs dc-controller and a ready DCH application."""
    rhoai_state.ensure_managed()


def test_02_basic_functional_smoke(rhoai_state: RHOAIState) -> None:
    """REST health, inline credentials, and Flight-backed readiness work."""
    rhoai_state.ensure_managed()
    postgres_url = rhoai_state.postgres_url()

    token = rhoai_state.setup_test_identity()
    rhoai_state.grant_flight_secret_access()
    endpoint = rhoai_state.gateway_endpoint()
    verify: str | bool = not rhoai_state.config.insecure
    if rhoai_state.config.ca_cert:
        verify = rhoai_state.config.ca_cert

    rest_url, _ = _build_urls(endpoint)
    with httpx.Client(base_url=rest_url, verify=verify, timeout=15.0) as http_client:
        response = http_client.get("/health", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200, response.text

    client = DataConnectClient(
        endpoint,
        token=token,
        tenant_id=rhoai_state.config.tenant_namespace,
        ca_cert=rhoai_state.config.ca_cert,
        insecure=rhoai_state.config.insecure,
        max_retries=3,
        rest_timeout=30.0,
    )
    suffix = uuid.uuid4().hex[:8]
    connection_type = None
    connection = None
    secret_name = f"dch-rhoai-inline-{suffix}"
    try:
        connection_type = client.create_connection_type(
            name=f"rhoai-postgres-{suffix}",
            provider="postgres",
            description="RHOAI DSC integration smoke test",
            credentials_fields=[CredentialField(name="URI", label="URI", required=True, type="string")],
        )
        connection = client.create_connection(
            name=f"rhoai-postgres-{suffix}",
            connection_type_id=connection_type.id,
            data_format="tabular",
            credentials=InlineCredentials(
                secret=secret_name,
                properties={"URI": postgres_url},
            ),
        )

        stored = client.get_connection(connection.id)
        assert stored.credentials_ref.secret == secret_name
        secret = rhoai_state.kube.get("secret", secret_name, namespace=rhoai_state.config.tenant_namespace)
        assert secret is not None, "inline credentials did not create a Kubernetes Secret"
        assert "URI" in secret.get("data", {}), "inline credential Secret does not contain URI"

        client.test_credentials(connection_type.id, {"URI": postgres_url})
        client.check_connection_readiness(connection.id)
        assert client.get_connection(connection.id).status.state == "ready"
    finally:
        if connection is not None:
            with contextlib.suppress(Exception):
                client.delete_connection(connection.id)
        if connection_type is not None:
            with contextlib.suppress(Exception):
                client.delete_connection_type(connection_type.id)
        client.close()
        rhoai_state.kube.delete("secret", secret_name, namespace=rhoai_state.config.tenant_namespace)


def test_03_dsc_disable_follows_cleanup_contract(rhoai_state: RHOAIState) -> None:
    """DSC Removed disables the DCS and removes REST, Flight, and dc-controller."""
    rhoai_state.ensure_managed()
    rhoai_state.disable_and_assert()
