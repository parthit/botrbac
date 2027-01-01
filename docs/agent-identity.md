# Agent identity (Workload Authorization Grants)

**Status: experimental.** It follows an early IETF draft and a beta feature of Claude, so it may change.

Agents that run with nobody present, like Claude Managed Agents, can connect to Bot RBAC with their own
identity. They don't use a shared API token, and they don't use a sign-in that someone approved and that
ends after 30 days. You trust the platform's **issuer** once on **Connections**. Its agents then trade a
short-lived grant, signed by the platform, for a five-minute access token.

This follows the [Workload Authorization Grant draft](https://datatracker.ietf.org/doc/draft-carleton-workload-authz-grant/)
(an [RFC 7523](https://www.rfc-editor.org/rfc/rfc7523) JWT bearer grant) and [Anthropic's
guide for servers that accept it](https://platform.claude.com/docs/en/managed-agents/accept-workload-authorization-grants).

## What changes, compared with an app that signs in

|                         | An app that signs in (Allow)                   | Agents with their own identity                                     |
| ----------------------- | ---------------------------------------------- | ------------------------------------------------------------------ |
| How it is approved      | You click Allow on the consent page            | You trust the issuer once on Connections                           |
| What the agent keeps    | A 1-hour access token and a 30-day refresh token | Nothing long-lived: a grant that lives ~45 s, then a 5-minute token |
| When it ends            | 30 days after you approved it                  | When you disconnect it                                             |
| Who shows in Activity   | The app                                        | The connection, and each call names the agent (`agent`)            |
| Role, switches, Rename, Disconnect | On its card                         | The same, on its card                                              |

Everything else is unchanged: the allowlist, roles and file lists, the switches (Mailbox, Shared with me,
X, Gmail, Google Calendar, Outlook), rate limits and the activity log all treat it like any other connection.

## Set it up (Claude Managed Agents)

1. In Claude, add a workload authorization grant credential to the agent's vault and copy its **issuer URL**.
   It starts with `https://identity.anthropic.com/issuers/`. Claude's own steps:
   [Workload authorization grants](https://platform.claude.com/docs/en/managed-agents/accept-workload-authorization-grants).
2. In Bot RBAC, open **Connections → Assistants → Agents that run without you → Trust an issuer** (at the end of the tab).
   Paste the issuer URL and choose:
   - what the agents can do (**Read only** by default);
   - optionally a file list, to limit them to that role's files. The agent then uses the role's
     address, `/mcp/role/<role>`;
   - optionally **only these agents**: agent ids (`agent_…`) or full `sub` values, one per line.
     A line matches a grant's `agent_id` or its whole `sub`. Empty lets every agent of that issuer in,
     including agents created later, so list them when only some should get in. Activity shows each
     call's `agent_id` (or `sub`, when there is none).
3. The new card shows an **aud_tenant**. Set it on the Claude credential. Bot RBAC refuses grants without
   it, which keeps one issuer's agents to the account that trusted it.
4. Point the agent's MCP server at your `/mcp` address (or the role's address). Claude finds the token
   endpoint through the server's metadata.

To stop the agents, use **Disconnect** on the card. Tokens already handed out stop working at once.

## What the server checks

For `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer` at `/oauth/token`, in this order:

1. `aud_tenant` names a trusted issuer of yours, and the grant's `iss` is exactly that issuer's URL. The
   owner must still have Drive connected. Otherwise the answer is `invalid_grant`, the same whatever the
   reason, and **no keys are fetched**.
2. `resource` is the address the connection is for (`/mcp`, or the role's). `scope`, if sent, is `drive`.
3. The JOSE header has `typ` `oauth-wag+jwt`, an asymmetric `alg` (ES256, ES384, RS256 or PS256; never
   `none` or HMAC) and a `kid`.
4. The signature checks out under the issuer's key with that `kid`. Keys come only from
   `<issuer>/.well-known/openid-configuration` (whose `issuer` must match) and its `jwks_uri`, never from
   the grant. They are kept for 10 minutes. They are fetched at most once a minute per issuer, so an
   unknown `kid` right after a fetch, or a fetch that failed, waits for the next minute. A request
   that arrives while another is fetching waits up to three seconds for those keys; right after a
   fetch failed it is refused at once. So a newly rotated key can be refused for up to a minute.
5. `aud` is exactly this server's issuer (`APP_BASE_URL`) or its token endpoint: a string, or a list of
   one. `exp`, `nbf` and `iat` hold, with 30 seconds of clock skew. The grant lives no longer than 10 minutes.
6. When the card lists agents, `sub` or `agent_id` is one of them.
7. The `jti` was not used before. A grant presented twice is refused.

The answer is a bearer token for five minutes, with no refresh token: the platform signs a new grant to
renew it. `nickname` is never used to decide anything.

## Running your own copy

`WAG_ISSUER_HOSTS` lists the hosts whose issuers owners may trust, comma separated. The default is
`identity.anthropic.com`. Set it to an empty value to turn the feature off: the metadata then stops
advertising the grant, and the Connections page hides the form.

The server fetches keys only from those hosts, over HTTPS on port 443, from public addresses (the same
checks as wake-ups), with a 5-second timeout and a 64 KB limit, and follows no redirects.

## Limits

- Claude Tag signs a different kind of token, which this does not accept yet.
- All agents of one trusted issuer share one connection: one role, one set of switches, one mailbox
  address. Trust the issuer twice (each gets its own aud_tenant) to give two groups of agents different
  access.
- The draft is early and may change. Proof of possession (tying a token to the agent that asked for it)
  is not part of it yet, so the access token is a bearer token, like any other here.
