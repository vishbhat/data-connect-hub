//! Discover Secrets targeted by External Secrets Operator in one tenant namespace.
//! Only allowlisted metadata and Secret key *names* leave this module.
use async_trait::async_trait;
use k8s_openapi::api::core::v1::Secret;
use kube::api::ListParams;
use kube::core::{ApiResource, DynamicObject, GroupVersionKind};
use kube::{Api, Client};
use serde::Serialize;
use serde_json::Value;
use std::collections::BTreeMap;

const MAX_EXTERNAL_SECRETS: usize = 1000;
const KUBE_PAGE_SIZE: u32 = 100;

#[derive(Clone, Debug)]
pub struct EsoTarget {
    pub external_secret_name: String,
    pub uid: String,
    pub secret_name: String,
    pub creation_policy: String,
    pub binding_name: Option<String>,
    pub store_kind: String,
    pub store_name: Option<String>,
    pub refresh_interval: Option<String>,
    pub last_refresh_time: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ManagedSecret {
    pub secret_name: String,
    pub verified: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    pub credential_keys: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refresh_interval: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_refresh_time: Option<String>,
}

#[derive(Debug, thiserror::Error)]
pub enum EsoDiscoveryError {
    #[error("ExternalSecret discovery is unavailable")]
    Unavailable,
    #[error("ExternalSecret discovery exceeds the namespace limit")]
    TooManyExternalSecrets,
}

#[async_trait]
pub trait EsoSecretResolver: Send + Sync {
    /// List targets, not Secrets. The caller MUST check requester access to
    /// each Secret before calling inspect_target or returning any metadata.
    async fn list_targets(&self, namespace: &str) -> Result<BTreeMap<String, Vec<EsoTarget>>, EsoDiscoveryError>;
    async fn inspect_target(
        &self,
        namespace: &str,
        secret_name: &str,
        targets: &[EsoTarget],
    ) -> Result<Option<ManagedSecret>, EsoDiscoveryError>;
}

pub struct KubeEsoSecretResolver {
    client: Client,
}

impl KubeEsoSecretResolver {
    pub fn new(client: Client) -> Self {
        Self { client }
    }

    pub async fn try_default() -> Result<Self, kube::Error> {
        Ok(Self::new(Client::try_default().await?))
    }
}

fn resource(version: &str, kind: &str, plural: &str) -> ApiResource {
    ApiResource::from_gvk_with_plural(&GroupVersionKind::gvk("external-secrets.io", version, kind), plural)
}

fn string_at<'a>(object: &'a Value, path: &str) -> Option<&'a str> {
    object.pointer(path).and_then(Value::as_str).filter(|s| !s.is_empty())
}

fn target_from_external_secret(es: &Value) -> Option<EsoTarget> {
    let name = string_at(es, "/metadata/name")?;
    let uid = string_at(es, "/metadata/uid")?;
    // None does not create a Secret; manifest targets may not be Secrets.
    if string_at(es, "/spec/target/creationPolicy") == Some("None") || es.pointer("/spec/target/manifest").is_some() {
        return None;
    }
    let secret_name = string_at(es, "/spec/target/name").unwrap_or(name);
    let store_kind = string_at(es, "/spec/secretStoreRef/kind").unwrap_or("SecretStore");
    if !matches!(store_kind, "SecretStore" | "ClusterSecretStore") {
        return None;
    }
    Some(EsoTarget {
        external_secret_name: name.to_string(),
        uid: uid.to_string(),
        secret_name: secret_name.to_string(),
        creation_policy: string_at(es, "/spec/target/creationPolicy")
            .unwrap_or("Owner")
            .to_string(),
        binding_name: string_at(es, "/status/binding/name").map(str::to_string),
        store_kind: store_kind.to_string(),
        store_name: string_at(es, "/spec/secretStoreRef/name").map(str::to_string),
        refresh_interval: string_at(es, "/spec/refreshInterval").map(str::to_string),
        last_refresh_time: string_at(es, "/status/refreshTime").map(str::to_string),
    })
}

fn owner_matches(secret: &Secret, target: &EsoTarget) -> bool {
    target.creation_policy == "Owner"
        && target
            .binding_name
            .as_deref()
            .is_none_or(|name| name == target.secret_name)
        && secret.metadata.owner_references.as_ref().is_some_and(|owners| {
            owners.iter().any(|owner| {
                matches!(
                    owner.api_version.as_str(),
                    "external-secrets.io/v1" | "external-secrets.io/v1beta1"
                ) && owner.kind == "ExternalSecret"
                    && owner.controller == Some(true)
                    && owner.name == target.external_secret_name
                    && owner.uid == target.uid
            })
        })
}

fn credential_keys(secret: &Secret) -> Vec<String> {
    // Secret data values are deliberately not deserialized to strings, logged,
    // cached or returned. BTreeMap provides stable ordering for consumers.
    secret
        .data
        .as_ref()
        .map(|data| data.keys().cloned().collect())
        .unwrap_or_default()
}

fn managed_secret(secret: &Secret, secret_name: &str, targets: &[EsoTarget]) -> ManagedSecret {
    let mut result = ManagedSecret {
        secret_name: secret_name.to_string(),
        verified: false,
        provider: None,
        credential_keys: credential_keys(secret),
        refresh_interval: None,
        last_refresh_time: None,
    };
    // A single matching ExternalSecret can attribute refresh metadata. A
    // shared Merge target is intentionally ambiguous even if one owner matches.
    if let [target] = targets
        && target.binding_name.as_deref().is_none_or(|name| name == secret_name)
    {
        result.verified = owner_matches(secret, target);
        result.refresh_interval = target.refresh_interval.clone();
        result.last_refresh_time = target.last_refresh_time.clone();
    }
    result
}

fn provider(store: &Value) -> Option<String> {
    let providers = store.pointer("/spec/provider")?.as_object()?;
    (providers.len() == 1)
        .then(|| providers.keys().next().cloned())
        .flatten()
}

#[async_trait]
impl EsoSecretResolver for KubeEsoSecretResolver {
    async fn list_targets(&self, namespace: &str) -> Result<BTreeMap<String, Vec<EsoTarget>>, EsoDiscoveryError> {
        let mut result: BTreeMap<String, Vec<EsoTarget>> = BTreeMap::new();
        // v1 lists resources stored through either served version. Fall back
        // to v1beta1 only when v1 is not served; never combine both lists.
        for version in ["v1", "v1beta1"] {
            let api: Api<DynamicObject> = Api::namespaced_with(
                self.client.clone(),
                namespace,
                &resource(version, "ExternalSecret", "externalsecrets"),
            );
            let mut continuation: Option<String> = None;
            let mut count = 0;
            loop {
                let params = ListParams::default().limit(KUBE_PAGE_SIZE);
                let params = continuation
                    .as_ref()
                    .map_or(params.clone(), |token| params.continue_token(token));
                let page = match api.list(&params).await {
                    Ok(page) => page,
                    Err(err)
                        if version == "v1"
                            && continuation.is_none()
                            && matches!(&err, kube::Error::Api(response) if response.code == 404) =>
                    {
                        break;
                    },
                    Err(_) => {
                        tracing::warn!(namespace, "cannot list tenant ExternalSecrets");
                        return Err(EsoDiscoveryError::Unavailable);
                    },
                };
                count += page.items.len();
                if count > MAX_EXTERNAL_SECRETS {
                    return Err(EsoDiscoveryError::TooManyExternalSecrets);
                }
                for es in page.items {
                    let es = serde_json::to_value(es).map_err(|_| EsoDiscoveryError::Unavailable)?;
                    if let Some(target) = target_from_external_secret(&es) {
                        result.entry(target.secret_name.clone()).or_default().push(target);
                    }
                }
                continuation = page.metadata.continue_.filter(|token| !token.is_empty());
                if continuation.is_none() {
                    return Ok(result);
                }
            }
        }
        Err(EsoDiscoveryError::Unavailable)
    }

    async fn inspect_target(
        &self,
        namespace: &str,
        secret_name: &str,
        targets: &[EsoTarget],
    ) -> Result<Option<ManagedSecret>, EsoDiscoveryError> {
        let secrets: Api<Secret> = Api::namespaced(self.client.clone(), namespace);
        let secret = match secrets.get(secret_name).await {
            Ok(secret) => secret,
            Err(kube::Error::Api(response)) if response.code == 404 => return Ok(None),
            Err(_) => {
                tracing::warn!(namespace, "cannot inspect tenant Secret");
                return Err(EsoDiscoveryError::Unavailable);
            },
        };
        let mut result = managed_secret(&secret, secret_name, targets);
        // More than one ExternalSecret may target the same Secret (Merge).
        // Never pick an arbitrary provider in that case.
        if let [target] = targets
            && target.binding_name.as_deref().is_none_or(|name| name == secret_name)
            && let Some(store_name) = target.store_name.as_deref()
        {
            let kind = &target.store_kind;
            let res = resource(
                "v1",
                kind,
                if kind == "SecretStore" {
                    "secretstores"
                } else {
                    "clustersecretstores"
                },
            );
            let store: Api<DynamicObject> = if kind == "SecretStore" {
                Api::namespaced_with(self.client.clone(), namespace, &res)
            } else {
                Api::all_with(self.client.clone(), &res)
            };
            let store = match store.get(store_name).await {
                Ok(store) => Some(store),
                Err(kube::Error::Api(response)) if response.code == 404 => {
                    // A v1beta1-only ESO installation may not serve v1.
                    let fallback = resource(
                        "v1beta1",
                        kind,
                        if kind == "SecretStore" {
                            "secretstores"
                        } else {
                            "clustersecretstores"
                        },
                    );
                    let api: Api<DynamicObject> = if kind == "SecretStore" {
                        Api::namespaced_with(self.client.clone(), namespace, &fallback)
                    } else {
                        Api::all_with(self.client.clone(), &fallback)
                    };
                    api.get(store_name).await.ok()
                },
                Err(_) => None,
            };
            if let Some(store) = store {
                result.provider = serde_json::to_value(store).ok().and_then(|v| provider(&v));
            } else {
                tracing::warn!(namespace, "cannot resolve ESO provider");
            }
        }
        Ok(Some(result))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use k8s_openapi::apimachinery::pkg::apis::meta::v1::{ObjectMeta, OwnerReference};
    use serde_json::json;

    fn target(policy: &str) -> EsoTarget {
        target_from_external_secret(&json!({
            "metadata": {"name":"eso-postgres", "uid":"uid"},
            "spec": {"target":{"name":"eso-postgres-creds","creationPolicy":policy},
                     "secretStoreRef":{"kind":"SecretStore","name":"vault-store"}, "refreshInterval":"30s"},
            "status": {"binding":{"name":"eso-postgres-creds"},"refreshTime":"2026-01-01T00:00:00Z"}
        }))
        .unwrap()
    }

    #[test]
    fn target_defaults_and_filters_non_secrets() {
        let es = json!({"metadata":{"name":"default","uid":"uid"},"spec":{}});
        assert_eq!(target_from_external_secret(&es).unwrap().secret_name, "default");
        assert!(
            target_from_external_secret(
                &json!({"metadata":{"name":"es","uid":"uid"},"spec":{"target":{"creationPolicy":"None"}}})
            )
            .is_none()
        );
        assert!(
            target_from_external_secret(
                &json!({"metadata":{"name":"es","uid":"uid"},"spec":{"target":{"manifest":{}}}})
            )
            .is_none()
        );
    }

    #[test]
    fn owner_uid_target_and_policy_must_match() {
        let mut secret = Secret {
            metadata: ObjectMeta {
                owner_references: Some(vec![OwnerReference {
                    api_version: "external-secrets.io/v1".into(),
                    kind: "ExternalSecret".into(),
                    name: "eso-postgres".into(),
                    uid: "uid".into(),
                    controller: Some(true),
                    block_owner_deletion: None,
                }]),
                ..Default::default()
            },
            ..Default::default()
        };
        assert!(owner_matches(&secret, &target("Owner")));
        assert!(!owner_matches(&secret, &target("Orphan")));
        assert!(!owner_matches(&secret, &target("Merge")));
        secret.metadata.owner_references.as_mut().unwrap()[0].uid = "different".into();
        assert!(!owner_matches(&secret, &target("Owner")));
        secret.metadata.owner_references.as_mut().unwrap()[0].uid = "uid".into();
        secret.metadata.owner_references.as_mut().unwrap()[0].api_version = "external-secrets.io/v1beta1".into();
        assert!(owner_matches(&secret, &target("Owner")));
    }

    #[test]
    fn ownerless_and_ambiguous_targets_are_unverified() {
        let secret = Secret {
            metadata: ObjectMeta {
                owner_references: Some(vec![OwnerReference {
                    api_version: "external-secrets.io/v1".into(),
                    kind: "ExternalSecret".into(),
                    name: "eso-postgres".into(),
                    uid: "uid".into(),
                    controller: Some(true),
                    block_owner_deletion: None,
                }]),
                ..Default::default()
            },
            data: Some([("URI".into(), k8s_openapi::ByteString(vec![42]))].into()),
            ..Default::default()
        };
        let owned = managed_secret(&secret, "eso-postgres-creds", &[target("Owner")]);
        assert!(owned.verified);
        assert_eq!(owned.credential_keys, ["URI"]);
        assert_eq!(owned.refresh_interval.as_deref(), Some("30s"));
        let orphan = managed_secret(&secret, "eso-postgres-creds", &[target("Orphan")]);
        assert!(!orphan.verified);
        assert_eq!(orphan.refresh_interval.as_deref(), Some("30s"));
        let ambiguous = managed_secret(&secret, "eso-postgres-creds", &[target("Owner"), target("Merge")]);
        assert!(!ambiguous.verified);
        assert!(ambiguous.refresh_interval.is_none());
        assert!(ambiguous.last_refresh_time.is_none());
        assert!(!serde_json::to_string(&ambiguous).unwrap().contains("42"));
    }

    #[tokio::test]
    async fn live_eso_vault_example_when_requested() {
        let Ok(namespace) = std::env::var("DCH_ESO_TEST_NAMESPACE") else {
            return;
        };
        let _ = rustls::crypto::CryptoProvider::install_default(rustls_ossl::default_provider());
        let resolver = KubeEsoSecretResolver::try_default().await.unwrap();
        let targets = resolver.list_targets(&namespace).await.unwrap();
        let matches = targets.get("eso-postgres-creds").expect("ESO target not found");
        let secret = resolver
            .inspect_target(&namespace, "eso-postgres-creds", matches)
            .await
            .unwrap()
            .unwrap();
        assert!(secret.verified);
        assert_eq!(secret.provider.as_deref(), Some("vault"));
        assert_eq!(secret.refresh_interval.as_deref(), Some("30s"));
        assert!(secret.credential_keys.contains(&"URI".into()));
        assert!(secret.last_refresh_time.is_some());
    }

    #[test]
    fn provider_is_generic_and_never_exposes_store_auth() {
        assert_eq!(
            provider(&json!({"spec":{"provider":{"vault":{"auth":{"token":"private"}}}}})),
            Some("vault".into())
        );
        assert_eq!(provider(&json!({"spec":{"provider":{"aws":{}}}})), Some("aws".into()));
        assert_eq!(provider(&json!({"spec":{"provider":{"vault":{},"aws":{}}}})), None);
    }
}
