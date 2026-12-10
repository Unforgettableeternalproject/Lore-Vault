// Worker 的 bindings、vars 與 secrets 型別。
interface Env {
	OAUTH_KV: KVNamespace;
	// vars
	UPSTREAM_MCP_URL: string;
	ALLOWED_EMAILS: string;
	MCP_RESOURCE: string;
	// secrets：上游（Lore Vault + Cloudflare Access service token）
	LORE_VAULT_API_TOKEN: string;
	CF_ACCESS_CLIENT_ID: string;
	CF_ACCESS_CLIENT_SECRET: string;
	// secrets：OAuth 流程
	COOKIE_ENCRYPTION_KEY: string;
	ACCESS_CLIENT_ID: string;
	ACCESS_CLIENT_SECRET: string;
	ACCESS_TOKEN_URL: string;
	ACCESS_AUTHORIZATION_URL: string;
	ACCESS_JWKS_URL: string;
}
