"""Fixtures for RHOAI DataScienceCluster integration tests.

The suite is opt-in because it patches the cluster's DataScienceCluster. Run it
through ``e2e/run-rhoai-e2e.sh`` or pass ``--rhoai`` explicitly.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import subprocess
import time
import tomllib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

DSC_RESOURCE = "datascienceclusters.datasciencecluster.opendatahub.io"
DCS_RESOURCE = "dataconnectservices.dataconnecthub.opendatahub.io"
DCS_CRD = "dataconnectservices.dataconnecthub.opendatahub.io"
TENANT_LABEL = "dataconnecthub.opendatahub.io/tenant"
TEST_MANAGED_LABEL = "dch-e2e.opendatahub.io/managed"
REST_SECRET_BINDING = "dch-rest-service-secret-access"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("rhoai", "RHOAI DSC integration")
    group.addoption("--rhoai", action="store_true", help="Run tests that patch the RHOAI DataScienceCluster")
    group.addoption("--rhoai-kubectl", default=os.environ.get("RHOAI_KUBECTL", "kubectl"))
    group.addoption("--rhoai-kubeconfig", default=os.environ.get("KUBECONFIG", ""))
    group.addoption("--rhoai-dsc-name", default=os.environ.get("RHOAI_DSC_NAME", "default-dsc"))
    group.addoption(
        "--rhoai-applications-namespace",
        default=os.environ.get("RHOAI_APPLICATIONS_NAMESPACE", "redhat-ods-applications"),
    )
    group.addoption(
        "--rhoai-dch-namespace",
        default=os.environ.get("RHOAI_DCH_NAMESPACE", "redhat-dch-infra"),
    )
    group.addoption(
        "--rhoai-tenant-namespace",
        default=os.environ.get("RHOAI_DCH_TENANT_NAMESPACE", "dch-rhoai-e2e"),
    )
    group.addoption(
        "--rhoai-controller-selector",
        default=os.environ.get("RHOAI_DCH_CONTROLLER_SELECTOR", "app.kubernetes.io/name=dc-controller"),
    )
    group.addoption(
        "--rhoai-gateway-endpoint",
        default=os.environ.get("RHOAI_DCH_GATEWAY_ENDPOINT", ""),
    )
    group.addoption(
        "--rhoai-token-audience",
        default=os.environ.get("RHOAI_DCH_TOKEN_AUDIENCE", ""),
    )
    group.addoption(
        "--rhoai-timeout",
        type=int,
        default=int(os.environ.get("RHOAI_DCH_TIMEOUT", "600")),
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--rhoai"):
        return
    marker = pytest.mark.skip(reason="RHOAI DSC tests require the explicit --rhoai option")
    for item in items:
        if Path(str(item.path)).parent.name == "rhoai":
            item.add_marker(marker)


@dataclass(frozen=True)
class RHOAIConfig:
    dsc_name: str
    applications_namespace: str
    dch_namespace: str
    tenant_namespace: str
    controller_selector: str
    gateway_endpoint: str
    token_audience: str
    timeout: int
    insecure: bool
    ca_cert: str | None


class Kubectl:
    """Small JSON-oriented kubectl wrapper used by the platform tests."""

    def __init__(self, binary: str, kubeconfig: str = "") -> None:
        self.command = [binary]
        if kubeconfig:
            self.command.extend(["--kubeconfig", kubeconfig])

    def run(
        self,
        *args: str,
        check: bool = True,
        input_text: str | None = None,
        timeout: int = 60,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [*self.command, *args],
            check=False,
            capture_output=True,
            text=True,
            input=input_text,
            timeout=timeout,
        )
        if check and result.returncode != 0:
            command = " ".join([*self.command, *args])
            raise AssertionError(f"command failed ({command}): {result.stderr.strip() or result.stdout.strip()}")
        return result

    def get(
        self,
        resource: str,
        name: str | None = None,
        *,
        namespace: str | None = None,
        selector: str | None = None,
    ) -> dict[str, Any] | None:
        args = ["get", resource]
        if name:
            args.append(name)
        if namespace:
            args.extend(["--namespace", namespace])
        if selector:
            args.extend(["--selector", selector])
        args.extend(["--output", "json", "--request-timeout=30s"])
        result = self.run(*args, check=False)
        if result.returncode != 0:
            if "NotFound" in result.stderr or "not found" in result.stderr.lower():
                return None
            raise AssertionError(result.stderr.strip() or result.stdout.strip())
        return json.loads(result.stdout)

    def patch(
        self,
        resource: str,
        name: str,
        patch: dict[str, Any],
        *,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        args = ["patch", resource, name]
        if namespace:
            args.extend(["--namespace", namespace])
        args.extend(["--type", "merge", "--patch", json.dumps(patch), "--output", "json"])
        return json.loads(self.run(*args).stdout)

    def delete(self, resource: str, name: str, *, namespace: str | None = None) -> None:
        args = ["delete", resource, name, "--ignore-not-found", "--wait=false"]
        if namespace:
            args.extend(["--namespace", namespace])
        self.run(*args, check=False)

    def label(self, resource: str, name: str, key: str, value: str | None) -> None:
        label = f"{key}={value}" if value is not None else f"{key}-"
        self.run("label", resource, name, label, "--overwrite")

    def wait_for(self, description: str, predicate: Callable[[], bool], timeout: int) -> None:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return
            except (AssertionError, json.JSONDecodeError) as exc:
                last_error = exc
            time.sleep(3)
        suffix = f"; last error: {last_error}" if last_error else ""
        raise AssertionError(f"timed out after {timeout}s waiting for {description}{suffix}")


def _condition_true(obj: dict[str, Any], condition_type: str) -> bool:
    return any(
        condition.get("type") == condition_type and condition.get("status") == "True"
        for condition in obj.get("status", {}).get("conditions", [])
    )


def _condition_false_with_reason(obj: dict[str, Any], condition_type: str, reason: str) -> bool:
    return any(
        condition.get("type") == condition_type
        and condition.get("status") == "False"
        and condition.get("reason") == reason
        for condition in obj.get("status", {}).get("conditions", [])
    )


def _deployment_available(deployment: dict[str, Any]) -> bool:
    desired = deployment.get("spec", {}).get("replicas", 1)
    status = deployment.get("status", {})
    generation = deployment.get("metadata", {}).get("generation", 0)
    return (
        status.get("observedGeneration", 0) >= generation
        and status.get("availableReplicas", 0) >= desired
        and status.get("readyReplicas", 0) >= desired
    )


@dataclass
class RHOAIState:
    config: RHOAIConfig
    kube: Kubectl
    original_dch: dict[str, Any] | None
    original_feature_store: dict[str, Any] | None
    identity_initialized: bool = False
    tenant_existed: bool = False
    original_tenant_label: str | None = None
    original_managed_label: str | None = None
    service_account: str = ""
    role_bindings: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)

    @property
    def dcs_name(self) -> str:
        return "default-dataconnectservice"

    @property
    def flight_selector(self) -> str:
        return f"app.kubernetes.io/name={self.dcs_name}-flight"

    def _dsc(self) -> dict[str, Any]:
        dsc = self.kube.get(DSC_RESOURCE, self.config.dsc_name)
        assert dsc is not None, f"DataScienceCluster/{self.config.dsc_name} does not exist"
        return dsc

    def _patch_management_state(self, state: str) -> int:
        patched = self.kube.patch(
            DSC_RESOURCE,
            self.config.dsc_name,
            {"spec": {"components": {"data": {"dataConnectHub": {"managementState": state}}}}},
        )
        return patched["metadata"]["generation"]

    def _wait_dsc_observed(self, generation: int) -> None:
        self.kube.wait_for(
            f"DataScienceCluster generation {generation} to be observed",
            lambda: self._dsc().get("status", {}).get("observedGeneration", 0) >= generation,
            self.config.timeout,
        )

    def _deployments(self, namespace: str, selector: str) -> list[dict[str, Any]]:
        result = self.kube.get("deployments.apps", namespace=namespace, selector=selector)
        return [] if result is None else result.get("items", [])

    def _wait_deployments_available(self, namespace: str, selector: str, description: str) -> None:
        self.kube.wait_for(
            description,
            lambda: (
                bool(deployments := self._deployments(namespace, selector))
                and all(_deployment_available(deployment) for deployment in deployments)
            ),
            self.config.timeout,
        )

    def _wait_deployments_absent(self, namespace: str, selector: str, description: str) -> None:
        self.kube.wait_for(
            description,
            lambda: not self._deployments(namespace, selector),
            self.config.timeout,
        )

    def ensure_managed(self) -> dict[str, Any]:
        assert self.kube.get("secret", "dch-database-config", namespace=self.config.dch_namespace) is not None, (
            f"required Secret {self.config.dch_namespace}/dch-database-config does not exist"
        )
        generation = self._patch_management_state("Managed")
        self._wait_dsc_observed(generation)

        self.kube.wait_for(
            f"CRD/{DCS_CRD}",
            lambda: self.kube.get("customresourcedefinition.apiextensions.k8s.io", DCS_CRD) is not None,
            self.config.timeout,
        )
        self._wait_deployments_available(
            self.config.applications_namespace,
            self.config.controller_selector,
            "dc-controller Deployment to become available",
        )

        def dcs_ready() -> bool:
            dcs = self.kube.get(DCS_RESOURCE, self.dcs_name, namespace=self.config.dch_namespace)
            if dcs is None:
                return False
            metadata = dcs.get("metadata", {})
            status = dcs.get("status", {})
            return (
                status.get("observedGeneration", 0) >= metadata.get("generation", 0)
                and _condition_true(dcs, "Ready")
                and _condition_true(dcs, "ProvisioningSucceeded")
            )

        self.kube.wait_for("DataConnectService to become Ready", dcs_ready, self.config.timeout)
        self._wait_deployments_available(
            self.config.dch_namespace,
            "app.kubernetes.io/name=rest-service",
            "REST Deployment to become available",
        )
        self._wait_deployments_available(
            self.config.dch_namespace,
            self.flight_selector,
            "Flight Deployment to become available",
        )
        dcs = self.kube.get(DCS_RESOURCE, self.dcs_name, namespace=self.config.dch_namespace)
        assert dcs is not None
        return dcs

    def gateway_endpoint(self) -> str:
        if self.config.gateway_endpoint:
            return self.config.gateway_endpoint
        route = self.kube.get("routes.route.openshift.io", "data-science-gateway", namespace="openshift-ingress")
        assert route is not None, "Route openshift-ingress/data-science-gateway does not exist"
        host = route.get("spec", {}).get("host")
        assert host, "data-science-gateway Route has no host"
        return f"https://{host}"

    def postgres_url(self) -> str:
        secret = self.kube.get("secret", "dch-database-config", namespace=self.config.dch_namespace)
        assert secret is not None, f"required Secret {self.config.dch_namespace}/dch-database-config does not exist"
        encoded = secret.get("data", {}).get("secret-config.toml")
        assert encoded, "dch-database-config does not contain secret-config.toml"
        database = tomllib.loads(base64.b64decode(encoded).decode("utf-8")).get("database", {})
        url = database.get("url")
        assert isinstance(url, str) and url, "dch-database-config secret-config.toml does not contain database.url"
        return url

    def setup_test_identity(self) -> str:
        assert not self.identity_initialized, "RHOAI test identity was already initialized"
        namespace = self.kube.get("namespace", self.config.tenant_namespace)
        self.tenant_existed = namespace is not None
        if namespace is None:
            self.kube.run("create", "namespace", self.config.tenant_namespace)
            namespace = self.kube.get("namespace", self.config.tenant_namespace)
        assert namespace is not None
        labels = namespace.get("metadata", {}).get("labels", {})
        self.original_tenant_label = labels.get(TENANT_LABEL)
        self.original_managed_label = labels.get(TEST_MANAGED_LABEL)
        self.identity_initialized = True
        self.kube.label("namespace", self.config.tenant_namespace, TENANT_LABEL, "true")
        self.kube.label("namespace", self.config.tenant_namespace, TEST_MANAGED_LABEL, "true")

        self.kube.wait_for(
            f"RoleBinding {self.config.tenant_namespace}/{REST_SECRET_BINDING}",
            lambda: (
                self.kube.get("rolebinding", REST_SECRET_BINDING, namespace=self.config.tenant_namespace) is not None
            ),
            self.config.timeout,
        )

        suffix = uuid.uuid4().hex[:8]
        self.service_account = f"dch-rhoai-e2e-{suffix}"
        binding = f"{self.service_account}-read-write"
        self.kube.run("create", "serviceaccount", self.service_account, "--namespace", self.config.tenant_namespace)
        self.kube.run(
            "create",
            "rolebinding",
            binding,
            "--namespace",
            self.config.tenant_namespace,
            "--clusterrole=dch-read-write",
            f"--serviceaccount={self.config.tenant_namespace}:{self.service_account}",
        )
        self.role_bindings.append(binding)

        token_args = [
            "create",
            "token",
            self.service_account,
            "--namespace",
            self.config.tenant_namespace,
            "--duration=1h",
        ]
        if self.config.token_audience:
            token_args.append(f"--audience={self.config.token_audience}")
        return self.kube.run(*token_args).stdout.strip()

    def grant_flight_secret_access(self) -> None:
        suffix = self.service_account.rsplit("-", maxsplit=1)[-1]
        role = f"dch-rhoai-e2e-flight-secret-read-{suffix}"
        binding = f"{role}-binding"
        flight_service_account = f"dch-{self.dcs_name}-flight-sa"
        self.kube.run(
            "create",
            "role",
            role,
            "--namespace",
            self.config.tenant_namespace,
            "--verb=get",
            "--resource=secrets",
        )
        self.kube.run(
            "create",
            "rolebinding",
            binding,
            "--namespace",
            self.config.tenant_namespace,
            f"--role={role}",
            f"--serviceaccount={self.config.dch_namespace}:{flight_service_account}",
        )
        self.roles.append(role)
        self.role_bindings.append(binding)

    def disable_and_assert(self) -> None:
        generation = self._patch_management_state("Removed")
        self._wait_dsc_observed(generation)

        def dcs_disabled() -> bool:
            dcs = self.kube.get(DCS_RESOURCE, self.dcs_name, namespace=self.config.dch_namespace)
            if dcs is None:
                return False
            metadata = dcs.get("metadata", {})
            status = dcs.get("status", {})
            return (
                status.get("observedGeneration", 0) >= metadata.get("generation", 0)
                and status.get("phase") == "Disabled"
                and _condition_false_with_reason(dcs, "Ready", "CapabilityDisabled")
                and _condition_false_with_reason(dcs, "ProvisioningSucceeded", "CapabilityDisabled")
            )

        self.kube.wait_for("DataConnectService to become Disabled", dcs_disabled, self.config.timeout)
        self._wait_deployments_absent(
            self.config.dch_namespace,
            "app.kubernetes.io/name=rest-service",
            "REST Deployment removal",
        )
        self._wait_deployments_absent(
            self.config.dch_namespace,
            self.flight_selector,
            "Flight Deployment removal",
        )
        self._wait_deployments_absent(
            self.config.applications_namespace,
            self.config.controller_selector,
            "dc-controller Deployment removal",
        )

        assert self.kube.get("customresourcedefinition.apiextensions.k8s.io", DCS_CRD) is not None
        assert self.kube.get("secret", "dch-database-config", namespace=self.config.dch_namespace) is not None
        current_feature_store = self._dsc().get("spec", {}).get("components", {}).get("data", {}).get("featureStore")
        assert current_feature_store == self.original_feature_store, (
            "DSC removal changed the Feature Store configuration"
        )

    def cleanup_test_identity(self) -> None:
        if not self.identity_initialized:
            return
        for binding in reversed(self.role_bindings):
            self.kube.delete("rolebinding", binding, namespace=self.config.tenant_namespace)
        for role in reversed(self.roles):
            self.kube.delete("role", role, namespace=self.config.tenant_namespace)
        if self.service_account:
            self.kube.delete("serviceaccount", self.service_account, namespace=self.config.tenant_namespace)

        if self.tenant_existed:
            self.kube.label(
                "namespace",
                self.config.tenant_namespace,
                TENANT_LABEL,
                self.original_tenant_label,
            )
            self.kube.label(
                "namespace",
                self.config.tenant_namespace,
                TEST_MANAGED_LABEL,
                self.original_managed_label,
            )
        else:
            self.kube.delete("namespace", self.config.tenant_namespace)
        self.identity_initialized = False

    def restore_original_dsc(self) -> None:
        patched = self.kube.patch(
            DSC_RESOURCE,
            self.config.dsc_name,
            {"spec": {"components": {"data": {"dataConnectHub": copy.deepcopy(self.original_dch)}}}},
        )
        self._wait_dsc_observed(patched["metadata"]["generation"])
        original_state = (self.original_dch or {}).get("managementState", "Removed")
        if original_state == "Managed":
            self.ensure_managed()


@pytest.fixture(scope="session")
def rhoai_config(request: pytest.FixtureRequest) -> RHOAIConfig:
    return RHOAIConfig(
        dsc_name=request.config.getoption("--rhoai-dsc-name"),
        applications_namespace=request.config.getoption("--rhoai-applications-namespace"),
        dch_namespace=request.config.getoption("--rhoai-dch-namespace"),
        tenant_namespace=request.config.getoption("--rhoai-tenant-namespace"),
        controller_selector=request.config.getoption("--rhoai-controller-selector"),
        gateway_endpoint=request.config.getoption("--rhoai-gateway-endpoint"),
        token_audience=request.config.getoption("--rhoai-token-audience"),
        timeout=request.config.getoption("--rhoai-timeout"),
        insecure=os.environ.get("DCH_INSECURE", "true").lower() in {"1", "true", "yes"},
        ca_cert=os.environ.get("DCH_CA_CERT") or None,
    )


@pytest.fixture(scope="session")
def rhoai_state(request: pytest.FixtureRequest, rhoai_config: RHOAIConfig) -> RHOAIState:
    kube = Kubectl(
        request.config.getoption("--rhoai-kubectl"),
        request.config.getoption("--rhoai-kubeconfig"),
    )
    kube.run("cluster-info", "--request-timeout=10s")
    dsc = kube.get(DSC_RESOURCE, rhoai_config.dsc_name)
    assert dsc is not None, f"DataScienceCluster/{rhoai_config.dsc_name} does not exist"
    data = dsc.get("spec", {}).get("components", {}).get("data", {})
    state = RHOAIState(
        config=rhoai_config,
        kube=kube,
        original_dch=copy.deepcopy(data.get("dataConnectHub")),
        original_feature_store=copy.deepcopy(data.get("featureStore")),
    )
    try:
        yield state
    finally:
        errors: list[str] = []
        try:
            state.cleanup_test_identity()
        except Exception as exc:
            errors.append(f"test identity cleanup failed: {exc}")
        try:
            state.restore_original_dsc()
        except Exception as exc:
            errors.append(f"DSC restoration failed: {exc}")
        if errors:
            raise AssertionError("; ".join(errors))
