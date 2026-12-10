# Lore Vault Connector（Cloudflare Worker）

讓 claude.ai 的自訂 connector（只支援 OAuth 或不認證）使用 Lore Vault 的 MCP。

```
claude.ai ──OAuth──> Worker（OAuthProvider）──反向代理──> Lore Vault /mcp（Cloudflare Access + Bearer）
                       │
                       └─ 登入委派給 Cloudflare Access for SaaS（OIDC），並以 ALLOWED_EMAILS 白名單限制
```

- `/authorize`、`/callback`：導向 Access for SaaS 登入，驗證 id_token（簽章、exp、aud），檢查 email 在白名單內。
- `/register`、`/token`、`/.well-known/*`：由 `@cloudflare/workers-oauth-provider` 提供（含 DCR）。
- `/mcp`：驗證 OAuth token 後，純反向代理到 `UPSTREAM_MCP_URL`；移除呼叫端的 Authorization 與 cookie，換成上游所需的三個 header 與 `User-Agent`。

## 部署資訊

- Worker：`lore-vault-connector`，網址 `https://lore-vault-connector.ptyc4076.workers.dev`
- claude.ai 新增 connector 的 URL：`https://lore-vault-connector.ptyc4076.workers.dev/mcp`

## 建立 Access for SaaS 應用（OIDC）

在 Cloudflare Zero Trust：Access > Applications > Add an application > SaaS，選 OIDC。

1. Application name 自訂；Redirect URLs 填 `https://lore-vault-connector.ptyc4076.workers.dev/callback`。
2. Scopes 保留 `openid`、`email`、`profile`。
3. Access policy 只允許你自己的帳號（Worker 端還會再用 `ALLOWED_EMAILS` 檢查一次）。
4. 建立後取得下列值，用 `wrangler secret put <NAME>` 設定：

| Secret | 來源 |
| --- | --- |
| `ACCESS_CLIENT_ID` | Client ID |
| `ACCESS_CLIENT_SECRET` | Client secret |
| `ACCESS_TOKEN_URL` | Token endpoint |
| `ACCESS_AUTHORIZATION_URL` | Authorization endpoint |
| `ACCESS_JWKS_URL` | Key endpoint（JWKS） |

5. 以 secret 設定允許的 email（逗號分隔）：`npx wrangler secret put ALLOWED_EMAILS`。不放進 `wrangler.jsonc`，避免 email 進版控；未設時沒有人能完成授權。

## 其他 Secrets（已設定）

`LORE_VAULT_API_TOKEN`、`CF_ACCESS_CLIENT_ID`、`CF_ACCESS_CLIENT_SECRET`（上游認證）、`COOKIE_ENCRYPTION_KEY`（簽章用隨機金鑰）。
值不寫進 repo；本機開發可放在 `.dev.vars`（已被 gitignore）。

## 指令

```
npm install
npm run type-check
npm run deploy
```

## claude.ai 設定

Settings > Connectors > Add custom connector，URL 填 `https://lore-vault-connector.ptyc4076.workers.dev/mcp`，其餘留空，連線時會跳到 Access 登入。

## 偏離範本之處

- 不使用 agents SDK / Durable Object，`/mcp` 為純反向代理。
- 白名單改為 `ALLOWED_EMAILS` secret，登入階段即拒絕，不在 props 保存 Access access token。
- id_token 額外驗證 `aud`，JWKS 找不到 key 時明確報錯。
