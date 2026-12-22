import { bindings, defineConfig } from "cf/config";
import * as entrypoint from "./server/index.ts" with { type: "cf-worker" };

export default defineConfig({
	worker: {
		name: "hybrid-hub",
		compatibilityDate: "2026-10-06",
		entrypoint,
		assets: {
			notFoundHandling: "single-page-application",
			runWorkerFirst: ["/api/*", "/mcp"],
		},
		env: {
			DB: bindings.d1({ name: "hybrid-hub-db" }),
			AI: bindings.ai(),
			API_TOKEN: bindings.secret(),
		},
	},
});
