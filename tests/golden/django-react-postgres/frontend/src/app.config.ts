// App settings generated from the design (src/app.config.json).
import config from "./app.config.json";
import type { FieldMeta } from "./meta";

export const APP_NAME: string = config.appName;
export const AUTH_ENABLED: boolean = config.authEnabled;
export const DEFAULT_ROLE: string | null = config.defaultRole;
export const REGISTER_FIELDS: FieldMeta[] = config.registerFields as FieldMeta[];
