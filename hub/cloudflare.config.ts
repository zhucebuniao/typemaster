import { bindings, defineConfig } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

export default defineConfig({
	worker: {
		name: "hybrid-hub",
		compatibilityDate: "2026-10-06",
		entrypoint,
		env: {
			DB: bindings.d1({ name: "hybrid-hub-db" }),
			// Enable R2 in Cloudflare Dashboard, then uncomment to switch /api/files from D1 fallback to R2:
			// ARTIFACTS: bindings.r2({ name: "hybrid-hub-artifacts" }),
			API_TOKEN: bindings.text(""),
		},
	},
});
