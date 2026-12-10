import OAuthProvider from "@cloudflare/workers-oauth-provider";
import { handleAccessRequest } from "./access-handler";
import { handleMcpProxy } from "./proxy";

const apiHandler = {
	fetch(request: Request, env: Env) {
		return handleMcpProxy(request, env);
	},
} satisfies ExportedHandler<Env>;

// 動態取得 resource（MCP_RESOURCE var），避免在 module 載入時讀取 env。
export default {
	fetch(request: Request, env: Env, ctx: ExecutionContext) {
		const provider = new OAuthProvider<Env>({
			apiHandler,
			apiRoute: "/mcp",
			authorizeEndpoint: "/authorize",
			clientRegistrationEndpoint: "/register",
			defaultHandler: { fetch: handleAccessRequest as any },
			tokenEndpoint: "/token",
			resourceMetadata: { resource: env.MCP_RESOURCE },
		});
		return provider.fetch(request, env, ctx);
	},
} satisfies ExportedHandler<Env>;
