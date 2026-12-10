// 純反向代理：把通過 OAuth 驗證的 /mcp 請求轉發到 Lore Vault 的 Streamable HTTP MCP 端點。

// 轉發給上游的請求標頭白名單（其餘一律丟棄，含呼叫端的 Authorization 與 cookie）。
const FORWARD_REQUEST_HEADERS = [
	"content-type",
	"accept",
	"mcp-session-id",
	"mcp-protocol-version",
	"last-event-id",
];

export async function handleMcpProxy(request: Request, env: Env): Promise<Response> {
	const headers = new Headers();
	for (const name of FORWARD_REQUEST_HEADERS) {
		const value = request.headers.get(name);
		if (value) headers.set(name, value);
	}
	// 換成上游所需的認證與 UA（Cloudflare 會擋預設 UA）
	headers.set("Authorization", `Bearer ${env.LORE_VAULT_API_TOKEN}`);
	headers.set("CF-Access-Client-Id", env.CF_ACCESS_CLIENT_ID);
	headers.set("CF-Access-Client-Secret", env.CF_ACCESS_CLIENT_SECRET);
	headers.set("User-Agent", "lore-vault-connector/0.1");

	const hasBody = request.method !== "GET" && request.method !== "HEAD";
	const upstream = await fetch(env.UPSTREAM_MCP_URL, {
		method: request.method,
		headers,
		body: hasBody ? request.body : undefined,
		redirect: "manual",
	});

	// 回應串流原樣回傳（保留 Mcp-Session-Id 等標頭）
	// 移除 Cloudflare Access 的 Set-Cookie，不外洩給呼叫端
	const responseHeaders = new Headers(upstream.headers);
	responseHeaders.delete("set-cookie");
	return new Response(upstream.body, {
		status: upstream.status,
		statusText: upstream.statusText,
		headers: responseHeaders,
	});
}
