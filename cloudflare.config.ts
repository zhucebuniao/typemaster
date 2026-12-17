import { bindings, defineConfig } from "cf/config";
import * as entrypoint from "./server/index.ts" with { type: "cf-worker" };

export default defineConfig({
	worker: {
		name: "hybrid-hub",
		compatibilityDate: "2026-10-06",
		entrypoint,
		assets: {
			notFoundHandling: "single-page-application",
			runWorkerFirst: ["/api/*"],
		},
		env: {
			DB: bindings.d1({ name: "hybrid-hub-db" }),
			// Enable R2 in Cloudflare Dashboard, then uncomment to switch /api/files from D1 fallback to R2:
			// ARTIFACTS: bindings.r2({ name: "hybrid-hub-artifacts" }),
			API_TOKEN: bindings.secret(),
		},
	},
});
