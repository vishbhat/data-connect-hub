# RHOAI DSC integration tests

These tests validate Data Connect Hub through the RHOAI `DataScienceCluster.spec.components.data.dataConnectHub` integration. They are separate from the default E2E suite because they patch the cluster DSC and need cluster-admin-level permissions.

The suite is opt-in: collecting the normal `e2e/tests/` tree skips this folder unless `--rhoai` is provided.

## Prerequisites

- RHOAI installed with the DCH DSC API available.
- A `DataScienceCluster` named `default-dsc`, unless overridden.
- `dch-database-config` provisioned in `redhat-dch-infra`.
- `kubectl` configured with permission to patch the DSC and create test RBAC.

## Run

```bash
./e2e/run-rhoai-e2e.sh \
  --html reports/rhoai.html --self-contained-html
```

The runner uses the current Kubernetes context. By default, the suite discovers the gateway Route. For a local override, add `RHOAI_DCH_GATEWAY_ENDPOINT=...` to the shared, Git-ignored `e2e/.env` file.

Common overrides:

```text
--rhoai-kubeconfig PATH
--rhoai-dsc-name default-dsc
--rhoai-applications-namespace redhat-ods-applications
--rhoai-dch-namespace redhat-dch-infra
--rhoai-tenant-namespace dch-rhoai-e2e
--rhoai-gateway-endpoint https://gateway.example.com
--rhoai-token-audience AUDIENCE
--rhoai-timeout 600
```

Equivalent environment variables include `KUBECONFIG`, `RHOAI_DSC_NAME`, `RHOAI_APPLICATIONS_NAMESPACE`, `RHOAI_DCH_NAMESPACE`, `RHOAI_DCH_TENANT_NAMESPACE`, `RHOAI_DCH_GATEWAY_ENDPOINT`, `DCH_INSECURE`, and `DCH_CA_CERT`. If no RHOAI gateway override is provided, the suite discovers the current `data-science-gateway` Route.

## Coverage

1. Patch `dataConnectHub.managementState` to `Managed`.
2. Verify dc-controller becomes available.
3. Verify the Feast module creates `DataConnectService/default-dataconnectservice`.
4. Verify the DCS, REST, and Flight workloads become ready.
5. Read `[database].url` from `dch-database-config`, then exercise REST health, connection creation, inline credential Secret creation, credential validation, and Flight-backed connection readiness against that PostgreSQL instance. Certificate paths in the URL remain valid because Flight mounts the same Secret at `/secrets`.
6. Patch `dataConnectHub.managementState` to `Removed`, verify the DCS reaches `Disabled`, and verify operand teardown.
7. Verify the DCH CRD, database Secret, and Feature Store configuration remain.
8. Restore the original DSC configuration during fixture teardown.

## Disable behavior

The suite follows the current lifecycle contract: removing DCH from the DSC retains the DCS with phase `Disabled` and deletes the REST and Flight operands and dc-controller. The DCH CRD, database Secret, and unrelated Data capabilities are retained.

Test identity resources are always cleaned up and the original DSC state is always restored during fixture teardown.
