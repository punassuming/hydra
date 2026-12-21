# Signing in through a login proxy (stopgap)

Hydra's own access control is tokens: an admin token and one token per domain. There are no user accounts yet. Until
there are, the Helm chart can put [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) in front of the UI and
the API so that:

- only people your identity provider signs in (and, optionally, members of given groups) can reach Hydra at all;
- Hydra records who did what: the signed-in user's email is logged on every change and stored on manual runs,
  ad hoc runs, backfills and pipeline runs (`requested_by`) and on job edits (`changed_by_user` in the job's
  version history).

The tokens still decide what someone may do. The proxy decides who can get to the page. Hydra accepts tokens in
`X-API-Key` or `Authorization: Bearer` headers, including for streaming; query-string credentials are no longer
accepted. Update the API and UI together. The UI holds credentials only in the current page's memory, so a reload
requires signing in again. Rotate any long-lived token known to have appeared in old access logs.

## How it fits together

```
browser ──https──> ingress (UI host) ──> oauth2-proxy ──/──────> hydra-ui
                                                     └──/api/*──> hydra-scheduler (path without /api)
```

oauth2-proxy serves the UI at `/` and the API at `/api` on the same host, so the browser keeps the sign-in cookie for
both. It sets `X-Forwarded-Email` to the signed-in user and drops any value the browser sent. The scheduler reads that
header only when `HYDRA_TRUSTED_USER_HEADER` names it, which the chart sets when the proxy is on.

## Setting it up

1. Register an OpenID Connect app with your identity provider (Google, Microsoft Entra ID, Okta, Keycloak, GitHub via
   Dex, ...). Its redirect URL is `https://<ui host>/oauth2/callback`.
2. Make a Secret with the app's client secret and a cookie secret:

   ```bash
   kubectl create secret generic hydra-oauth \
     --from-literal=client-secret='<from your identity provider>' \
     --from-literal=cookie-secret="$(openssl rand -base64 32 | tr -- '+/' '-_')"
   ```

3. Turn it on:

   ```yaml
   authProxy:
     enabled: true
     issuerUrl: https://login.microsoftonline.com/<tenant>/v2.0
     clientId: <client id>
     existingSecret: hydra-oauth
     emailDomains: ["example.com"]
     allowedGroups: []          # e.g. ["hydra-users"], if your provider sends a groups claim
   ingress:
     enabled: true
     ui:
       host: hydra.example.com
       tls: [{ secretName: hydra-tls, hosts: [hydra.example.com] }]
     scheduler:
       enabled: false           # the UI reaches the API through the proxy
   ```

   The sign-in cookie is only sent over HTTPS, so the UI host needs TLS.

`ui.apiBaseUrl` defaults to `/api` when the proxy is on; leave it empty.

## What it does not cover

- **Other ways in.** With the proxy enabled the chart suppresses the scheduler ingress, requires a ClusterIP Service,
  and restricts in-cluster ingress to the same release's proxy and domain-seeding pods. Use a CNI that enforces
  NetworkPolicy and verify it on the deployed cluster. Allow any trusted Prometheus/KEDA peers explicitly via
  `networkPolicy.schedulerExtraIngress`. Those peers, Kubernetes administrators with port-forward rights, and
  other cluster-level access can still reach the API directly: the forwarded identity is an audit label, not
  authentication. Don't permit public scheduler access or trust it as proof of a human identity.
- **Per-user permissions.** Everyone who signs in still needs a token, and a token's rights are the same whoever
  holds it.
- **`hydra-ctl` from outside the cluster.** It can't do a browser sign-in. An authorized operator can use an
  RBAC-restricted port-forward; use a scoped API token and don't treat headers from that route as a human identity.
- **Lite.** Lite listens on localhost and has no proxy setup.

Settings that change oauth2-proxy itself (cookie lifetime, extra providers) go in `authProxy.extraArgs`; see
oauth2-proxy's own documentation. The chart pins its image (`authProxy.image.tag`); check its release notes before
moving to a new major version.
