# Discover ESO-targeted Secrets

DCH lists existing Secrets targeted by External Secrets Operator (ESO) without requiring any DCH connections. For a tenant namespace:

```sh
curl -H "Authorization: Bearer $USER_TOKEN" \
  -H "x-tenant-id: dch-tenant-a" \
  "$DCH_URL/api/v1alpha1/data/managed-secrets?source=eso"
```

Example response (values vary with the live cluster):

```json
{
  "items": [
    {
      "secret_name": "eso-postgres-creds",
      "verified": true,
      "provider": "vault",
      "credential_keys": ["CA_CERT", "CLIENT_CERT", "CLIENT_KEY", "URI"],
      "refresh_interval": "30s",
      "last_refresh_time": "2026-12-22T19:51:44Z"
    }
  ],
  "next_cursor": null
}
```

The caller needs DCH read access in the namespace and `get` permission on each Secret returned. Secrets the caller cannot read are omitted, without a total count. No Secret values, remote paths, ESO templates or store credentials are returned. The key names include *all* keys in the target Secret; with a `Merge` policy, some keys may have been written by other controllers.

`verified: true` means one ExternalSecret with `Owner` creationPolicy targets the Secret and its controller owner reference matches the ExternalSecret UID. For `Orphan`, `Merge`, `CreateOrMerge`, mismatched owner references or multiple ExternalSecrets targeting the same Secret, `verified` is false. False means *unverified candidate*, not necessarily an ordinary Secret. A `None` policy or non-Secret target is not listed. ESO must still have a live ExternalSecret and target Secret; orphaned Secrets left after their ExternalSecret is deleted cannot be discovered through this endpoint.

The provider name is taken from the `SecretStore` or `ClusterSecretStore` referenced by the ExternalSecret, regardless of whether that provider is Vault, AWS or another ESO provider. When the store is unavailable, or multiple ExternalSecrets target one Secret, `provider` is omitted. In the ambiguous case refresh metadata is also omitted. `refresh_interval` and `last_refresh_time` describe ESO synchronization; they do not guarantee that credentials are valid or that a connection type has been identified.

For additional pages, request `?source=eso&limit=50&cursor=<next_cursor>`. The default page size is 50 and the maximum is 100. A cursor is for the same user and tenant and should be treated as an opaque resume token. Listings are live rather than a fixed snapshot, so changes while paging can affect later pages. If ESO cannot be queried, the API returns an error, not an empty list. This API does not create connections, export Secrets or manage credential rotation.
