# People: sign-in, roles and the audit log

Until now the layer knew two kinds of caller: the operator (the token in `CAF_API_TOKEN`) and a customer (a key,
`cxn_...`). Both are credentials of a system. This adds people:

* **Sign-in** through your organisation's identity provider (OpenID Connect). The layer keeps no passwords.
* **Roles** inside an account: who may look, who may start runs, who may decide a held action, who manages the people.
* **Decisions recorded by name.** Who approved or rejected a held action is on the run, in the approvals ledger and in
  the audit log.
* **An audit log** of every administrative change, sign-in and decision, chained so that an entry that was changed or
  removed shows.
* **A signed A2A agent card**, so a client can check that a card it holds came from this server.

Nothing changes until an identity provider is configured: keys and the operator token work exactly as before, and they
keep working afterwards. Software (an assistant over MCP, an orchestrator over A2A, a script over REST) goes on using
a key; a person uses their sign-in.

## Set it up

1. **Register an application with your identity provider.** A web application using the authorization code flow, with
   this redirect URI:

   ```
   <CAF_PUBLIC_URL>/auth/callback        e.g. https://cxnova2.centralindia.cloudapp.azure.com/agentshop/auth/callback
   ```

   Scopes `openid email profile`. Create a client secret (without one the layer signs in as a public client, with
   PKCE alone, if your provider allows that).

2. **Tell the server**, in `.env`:

   ```bash
   CAF_PUBLIC_URL=https://cxnova2.centralindia.cloudapp.azure.com/agentshop   # the address people use; the redirect URI is built from it
   CAF_OIDC_ISSUER=https://login.microsoftonline.com/<tenant id>/v2.0
   CAF_OIDC_CLIENT_ID=<application (client) id>
   CAF_OIDC_CLIENT_SECRET=<client secret>
   CAF_OIDC_NAME=Coforge                         # the button reads "Sign in with Coforge"
   CAF_OIDC_ADMINS=you@your-company.com          # let in as operator admins on their first sign-in (comma-separated)
   CAF_SECRET_KEY=<a long passphrase>            # already there if customers bring credentials; it also seals the card's signing key
   ```

3. **Restart** (`.\deploy\windows\service.ps1 -Restart` on the VM, or `caf serve`). `caf serve` says what is on as
   it starts, and so does `service.ps1 -Status`:

   ```
   Sign-in:         single sign-on with Coforge, customer keys and the operator token
   Agent card:      signed (ES256)
   ```

4. **Sign in** at `/shop/admin` with the new button. Whoever is named in `CAF_OIDC_ADMINS` becomes an operator admin on
   their first sign-in. Everyone else has to be added before their sign-in is accepted: there is no self-registration.

5. **Add people.** Your own staff under Admin → **Operators**; a customer's first owner under Admin → the customer →
   **People**. That owner adds their colleagues themselves, from the portal (My account → People).

   ```bash
   caf shop users --add asha@your-company.com --as viewer        # the operator's own staff
   caf shop users acme --add rina@acme.example --as owner         # a customer's person
   caf shop users acme                                            # who is on the account, their role, their last sign-in
   caf shop users acme --change sam@acme.example --as approver
   caf shop users acme --suspend sam@acme.example                 # --restore, --remove
   ```

| Provider | `CAF_OIDC_ISSUER` | Notes |
|---|---|---|
| Microsoft Entra ID | `https://login.microsoftonline.com/<tenant id>/v2.0` | Your own tenant's id, never `common` or `organizations` (the layer refuses an issuer that answers as another). Redirect URI under the **Web** platform. With the `email` scope the token carries the person's address when the account has one; otherwise the layer reads `preferred_username`. Add the optional claim `xms_edov` if you want an address whose domain Microsoft has not verified to be refused |
| Okta | `https://<org>.okta.com` or `https://<org>.okta.com/oauth2/default` | |
| Google Workspace | `https://accounts.google.com` | Add people by the address of their Google account |
| Keycloak | `https://<host>/realms/<realm>` | A realm on your own machine may be plain `http://localhost` while you set things up; any other address has to be https |
| Auth0 | `https://<tenant>.auth0.com/` | |

One provider serves the whole server, the operator's staff and every customer's people alike. A customer's people
therefore have to be able to sign in at that provider: as guests in your directory, or through a provider that
federates theirs. A provider per customer is not built.

If the first sign-in fails, the reason is said in words: on the sign-in card when it is this server's to say (the
provider could not be reached, it answers as a different issuer, there is no account for this e-mail address), and by
the provider's own page when it is the provider's (the redirect URI is not the one registered).

## Who gets in, and as whom

A person is added by e-mail address and belongs to one account: the operator's staff, or one customer. On their first
sign-in the layer ties them to the identifier the provider has for them (`sub`, which a provider does not reassign).
From then on that identifier is the person: an address that changes at the provider does not lock them out, and the
same address arriving from another identity is refused. So the address matters once, and the provider has to be one
where a person cannot give themselves somebody else's address: your own directory is; a public provider is when it
verifies addresses, and a token that says its address is not verified (`email_verified: false`) is refused.

What is checked on every sign-in: that the answer belongs to a sign-in this server started less than ten minutes ago
and in this same browser, that the provider's token is signed with one of the keys the provider publishes (RS, PS or
ES; never an unsigned token or a shared secret), that it was issued by the configured provider for this application
and this sign-in, and that it is in date.

A sign-in lasts a working day (`CAF_SESSION_HOURS`, default 12). It ends at once on sign-out, when the person's role
changes and when they are suspended or removed, and it is refused for as long as their organisation's account is
suspended. The server stores a hash of the session, never the session itself.

## Roles

| In a customer's account | Sees runs and results | Starts runs | Decides held actions | Manages the account's people |
|---|---|---|---|---|
| `owner` | yes | yes | yes | yes |
| `approver` | yes | yes | yes | |
| `member` | yes | yes | | |
| `viewer` | yes | | | |

| The operator's staff | |
|---|---|
| `admin` | Everything the operator token can do, on every account |
| `viewer` | Sees everything (accounts, policies with credentials masked, usage, the audit log) and changes nothing |

An account's workspace (its estate and its own versions of the skills: [CUSTOMER_INTEGRATION.md](CUSTOMER_INTEGRATION.md))
is read by all of its people and changed by its owners, or with its key.

A customer's key acts as the account itself, as before: it sees, runs and decides, and manages nobody. An account's
own owners cannot leave it without an owner (the operator can). A person sees their own account only, exactly as its
key does: the same subscription, the same policy, the same runs.

Two routes that spend this server's own model are the operator's alone, whoever else is signed in: a free prompt from
the console (`POST /console/llm`) and a live probe of every agent (`GET /health/agents?offline=false`). Before this
they answered any valid key. A customer runs agents through their subscription and their policy.

## Decisions on held actions

Who decided is recorded where the decision is taken, on every surface (REST, MCP, A2A): on the run (each action shows
`decided_by` and `decided_at`, and the portal prints the name under the action's status), in the approvals ledger, and
in the audit log. A person is recorded by address, a key by its public prefix (`key:cxn_1a2b3c4d (acme)`), the
operator's token as the operator's token.

By default the account's key decides too. That is what lets an assistant or an orchestrator carry a person's "approve"
back over MCP or A2A, since it holds a key, not a sign-in. A policy can leave decisions to named people instead:

```yaml
actions:
  need_approval: [cms.publish, email.send]
  approvers: [rina@acme.example, sam@acme.example]
  approvers_only: true        # only these people, signed in, decide; the key cannot, nor can anyone else on the account
```

`approvers_only` is accepted only when it can work: single sign-on is set up, somebody is named, and each name is a
person of the account whose role decides (add them under People first). The operator can decide on any run, and that
is recorded as the operator. A refused decision is in the audit log with its reason.

## The audit log

Written for every change to an account (created, renamed, suspended, run mode), a policy (which parts changed, by
name and never by value, since a policy holds credentials), a connected system, a key (issued, revoked: its public
prefix), a subscription, a person (added, role or status changed, removed), a flow (saved, published, unpublished,
deleted), an access request, a made agent, a workspace, an agent check, an evaluation on the live model (what it
spent); for every sign-in, refused sign-in and sign-out; and for every decision on a held action, taken or refused.
Each entry says when, who, from which address, on which account and what. Reading is not recorded, and runs are not
repeated here: they have their own records under Runs.

Where to read it:

* the operator: Admin → **Audit log** (everything), or a customer → People → Activity on this account
* an account's owners: portal → My account → **Activity** (their account's entries, without network addresses)
* the command line and the API:

```bash
caf shop audit                                   # the last 50 entries
caf shop audit --customer acme --action policy   # --action starts-with: policy, user, key, approval, signin, flow ...
caf shop audit --actor user:rina@ --since 2026-11-01 --json
caf shop audit --verify                          # exit code 1 when the log does not hold together
```

Each entry carries the hash of the one before it. `--verify` (or **Check the log** on the page) walks the chain and
names the first entry that was changed, or after which one was removed. What that proves and what it does not: a
change made to the database by hand shows, and so does a deleted entry; someone who can write the database file and
recomputes every hash from the change onward can still rewrite it. To rule that out, note the hash of the newest entry
somewhere the server cannot write (a ticket, a mail to yourself) whenever it matters, or ship the log to your SIEM
with `caf shop audit --json`.

## The signed agent card

A 1.0 agent card carries a signature (`signatures`, a detached JSON Web Signature, ES256) over the card in canonical
JSON (RFC 8785), in the form the A2A SDKs rebuild before they verify. The key's public half is at
`/.well-known/jwks.json`. The public card, a customer's own card and a single agent's card are all signed; a 0.3
reader gets the card it always got.

The key is generated on first use and kept sealed with `CAF_SECRET_KEY` (no `CAF_SECRET_KEY`, no signature: the
start-up lines say so). To sign with a key of your own, put an EC P-256 private key in `CAF_CARD_SIGNING_KEY`.

A card fetched from this server over TLS needs no signature to be trusted. The signature is for a card that reached
the client some other way: from a registry, a catalogue, another agent. The client verifies it against the key set of
the server the card names, and should take that key set from the origin it already trusts rather than from whatever
address a card's `jku` header gives. With the official Python SDK:

```python
import httpx                                  # pip install "a2a-sdk[signing]"
from a2a.client import A2ACardResolver
from a2a.utils import signing
from jwt.api_jwk import PyJWK

LAYER = "https://cxnova2.centralindia.cloudapp.azure.com/agentshop"

def key_for(kid, jku):
    keys = httpx.get(LAYER + "/.well-known/jwks.json").json()["keys"]      # this origin, whatever the card says
    return PyJWK(next(k for k in keys if k["kid"] == kid))

verify = signing.create_signature_verifier(key_for, ["ES256"])
async with httpx.AsyncClient(headers={"A2A-Version": "1.0", "Authorization": "Bearer <your key>"}) as http:
    card = await A2ACardResolver(http, LAYER).get_agent_card(signature_verifier=verify)   # raises when no signature is valid
```

## The API

```http
GET    /auth/config                          is single sign-on set up, and under what name          (public)
GET    /auth/login?next=/portal              start a sign-in                                        (public, a browser)
GET    /auth/callback                        the provider's answer                                  (public, a browser)
GET    /auth/me                              who the caller is, and what that lets them do
POST   /auth/logout                          end the session the request was sent with

GET    /shop/admin/api/customers/{id}/users          POST {email, role, name}                       the operator
PATCH  /shop/admin/api/customers/{id}/users/{uid}    {role | status | name}       DELETE            the operator
GET    /shop/admin/api/operators                     POST, PATCH /{uid}, DELETE /{uid}              the operator
GET    /shop/me/users                                POST, PATCH /{uid}, DELETE /{uid}              an owner, signed in
GET    /shop/admin/api/audit?customer=&action=&actor=&since=&limit=&before=                         the operator
GET    /shop/admin/api/audit/verify                                                                 the operator
GET    /shop/me/audit?action=&limit=&before=                                                        an owner, signed in
GET    /shop/workspace                               PUT {text}, DELETE                             an owner signed in, or the key
GET    /.well-known/jwks.json                the key the agent card is signed with                  (public)
```

A session is sent like a key: `Authorization: Bearer cxs_...`. The pages keep it in the browser where they keep a key.

## What this does not do

* **No provisioning from the directory.** People are added here by hand, the CLI or the API. There is no SCIM, and
  directory groups do not map to roles. A person removed at the provider cannot start a new sign-in, but a session
  they already have lasts until it expires (twelve hours at most) unless you suspend or remove them here.
* **One provider per server**, as said above.
* **Keys for software.** MCP and A2A clients authenticate with a customer key. The layer is not an OAuth resource
  server for MCP clients that expect to sign a person in.
* **No second factor of its own.** Multi-factor and conditional access are your provider's.
* **Tested against a stand-in provider.** The sign-in is exercised end to end, in tests and in a browser, against a
  local provider that speaks the protocol (discovery, keys, PKCE, signed ID tokens). It has not been run here against a
  live Entra ID, Okta or Google tenant, so plan the first sign-in with someone who can read the provider's sign-in
  log. The card's signature is verified with the official A2A Python SDK.
