# Signing in through a login proxy (stopgap)

Hydra's own access control is tokens: an admin token and one token per domain. There are no user accounts yet. Until
there are, the Helm chart can put [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) in front of the UI and
the API so that:

- only people your identity provider signs in (and, optionally, members of given groups) can reach Hydra at all;
- Hydra records who did what: the signed-in user's email is logged on every change and stored on manual runs,
  ad hoc runs, backfills and pipeline runs (`requested_by`) and on job edits (`changed_by_user` in the job's
  version history).

The tokens still decide what someone may do. The proxy decides who can get to the page.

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

- **Other ways in.** Anyone who reaches the scheduler without going through the proxy (the API host if you keep
  `ingress.scheduler.enabled`, a port-forward, another pod) can send any `X-Forwarded-Email` they like, and Hydra will
  log it. Treat the user as an audit label, not proof. Keep the API host off, or limit who can reach it, when the
  label matters. NetworkPolicies that let only the proxy, the workers and the orchestrator reach the scheduler close
  this inside the cluster.
- **Per-user permissions.** Everyone who signs in still needs a token, and a token's rights are the same whoever
  holds it.
- **`hydra-ctl` from outside the cluster.** It can't do a browser sign-in. Use a port-forward, or keep the API host
  for it and accept the point above.
- **Lite.** Lite listens on localhost and has no proxy setup.

Settings that change oauth2-proxy itself (cookie lifetime, extra providers) go in `authProxy.extraArgs`; see
oauth2-proxy's own documentation. The chart pins its image (`authProxy.image.tag`); check its release notes before
moving to a new major version.
