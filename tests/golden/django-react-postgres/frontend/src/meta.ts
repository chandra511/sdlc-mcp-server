// Types and helpers for the entity metadata generated from the design (src/entities.meta.json).
export type FieldType =
  | "string" | "text" | "email" | "url" | "integer" | "bigint" | "float" | "decimal" | "boolean"
  | "date" | "datetime" | "time" | "uuid" | "json" | "enum" | "password" | "reference"
  // a many-to-many relation: the ids of the linked records
  | "references";

export interface FieldMeta {
  name: string;
  label: string;
  type: FieldType;
  required: boolean;
  nullable: boolean;
  maxLength?: number;
  enumValues?: string[];
  defaultValue?: string | number | boolean | null;
  reference?: { entity: string; currentUser?: boolean };
  unique?: boolean;
  // business rules from the design (the server enforces them too)
  min?: number | string;
  max?: number | string;
  minLength?: number;
  pattern?: string;
  dateRule?: "future" | "today_or_future" | "past" | "today_or_past";
  /** roles allowed to set the field; the form hides it from everyone else */
  writeRoles?: string[];
  /** a realistic sample value from the design */
  example?: string | number | boolean | null;
}

export interface TransitionMeta {
  name: string;
  label: string;
  from: string[];
  to: string;
  roles: string[];
}

export interface WorkflowMeta {
  field: string;
  transitions: TransitionMeta[];
}

export interface OpMeta {
  auth: boolean;
  roles: string[];
}

export type OpName = "list" | "get" | "create" | "update" | "delete";

export interface EntityMeta {
  name: string;
  label: string;
  plural: string;
  route: string;
  idType: "integer" | "uuid";
  titleField: string;
  listFields: FieldMeta[];
  detailFields: FieldMeta[];
  createFields: FieldMeta[];
  updateFields: FieldMeta[];
  ops: Partial<Record<OpName, OpMeta>>;
  workflow?: WorkflowMeta;
}

export interface Page<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

export type Row = Record<string, unknown> & { id: string | number };

export interface EntityApi {
  list?: (query: { limit?: number; offset?: number; sort?: string }) => Promise<Page<Row>>;
  get?: (id: string) => Promise<Row>;
  create?: (body: Record<string, unknown>) => Promise<Row>;
  update?: (id: string, body: Record<string, unknown>) => Promise<Row>;
  remove?: (id: string) => Promise<void>;
  transition?: (id: string, name: string) => Promise<Row>;
}

export interface Entity extends EntityMeta {
  api: EntityApi;
}

export interface CurrentUser {
  id: string | number;
  email?: string;
  role?: string;
  [key: string]: unknown;
}

/** Whether the signed-in user (or an anonymous visitor) may use an operation. The server enforces it too. */
export function canDo(entity: EntityMeta, op: OpName, user: CurrentUser | null): boolean {
  const meta = entity.ops[op];
  if (!meta) return false;
  if ((meta.auth || meta.roles.length > 0) && !user) return false;
  if (meta.roles.length > 0 && !meta.roles.includes(String(user?.role ?? ""))) return false;
  return true;
}

/** Whether the user may set a field (fields with writeRoles are only for those roles). */
export function canWrite(field: FieldMeta, user: CurrentUser | null): boolean {
  if (!field.writeRoles || field.writeRoles.length === 0) return true;
  return Boolean(user && field.writeRoles.includes(String(user.role ?? "")));
}

/** The workflow actions the user may run on a record in its current state. */
export function availableTransitions(entity: EntityMeta, row: Row, user: CurrentUser | null): TransitionMeta[] {
  const wf = entity.workflow;
  if (!wf || !user) return [];
  const state = String(row[wf.field] ?? "");
  return wf.transitions.filter(
    (t) => t.from.includes(state) && (t.roles.length === 0 || t.roles.includes(String(user.role ?? ""))),
  );
}

function isoDay(offsetDays: number): string {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/** The earliest and latest day a date field accepts (for the date picker), from min/max and dateRule. */
export function dateBounds(field: FieldMeta): { min?: string; max?: string } {
  let min = field.min !== undefined ? String(field.min).slice(0, 10) : undefined;
  let max = field.max !== undefined ? String(field.max).slice(0, 10) : undefined;
  const later = (a: string | undefined, b: string) => (a === undefined || b > a ? b : a);
  const earlier = (a: string | undefined, b: string) => (a === undefined || b < a ? b : a);
  if (field.dateRule === "future") min = later(min, isoDay(1));
  if (field.dateRule === "today_or_future") min = later(min, isoDay(0));
  if (field.dateRule === "past") max = earlier(max, isoDay(-1));
  if (field.dateRule === "today_or_past") max = earlier(max, isoDay(0));
  return { min, max };
}

/** The message for a value that breaks the field's rules, or null. */
export function ruleError(field: FieldMeta, value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  if (field.type === "date" || field.type === "datetime") {
    const day = String(value).slice(0, 10);
    const { min, max } = dateBounds(field);
    if (min !== undefined && day < min) return field.dateRule?.includes("future") ? "Must be a future date" : `On or after ${min}`;
    if (max !== undefined && day > max) return field.dateRule?.includes("past") ? "Must be a past date" : `On or before ${max}`;
    return null;
  }
  if (["integer", "bigint", "float", "decimal"].includes(field.type)) {
    const n = Number(value);
    if (field.min !== undefined && n < Number(field.min)) return `At least ${field.min}`;
    if (field.max !== undefined && n > Number(field.max)) return `At most ${field.max}`;
    return null;
  }
  const text = String(value);
  if (field.minLength !== undefined && text.length < field.minLength) return `At least ${field.minLength} characters`;
  // The pattern comes from the app's data model, where the design tools reject patterns that can backtrack
  // exponentially; it never comes from a user (see the exception in eslint.security.mjs).
  if (field.pattern && !new RegExp(`^(?:${field.pattern})$`).test(text)) return "Wrong format";
  return null;
}

export function formatValue(field: FieldMeta, value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (Array.isArray(value)) return value.length === 0 ? "—" : value.map(String).join(", ");
  switch (field.type) {
    case "boolean":
      return value ? "Yes" : "No";
    case "datetime":
      return new Date(String(value)).toLocaleString();
    case "date":
      return new Date(`${String(value)}T00:00:00`).toLocaleDateString();
    case "json":
      return JSON.stringify(value);
    default:
      return String(value);
  }
}

export type FormValue = string | boolean | string[];
export type FormValues = Record<string, FormValue>;

function sameValue(a: FormValue | undefined, b: FormValue | undefined): boolean {
  if (Array.isArray(a) || Array.isArray(b)) {
    const x = Array.isArray(a) ? [...a].sort() : [];
    const y = Array.isArray(b) ? [...b].sort() : [];
    return x.length === y.length && x.every((v, i) => v === y[i]);
  }
  return a === b;
}

/** An id as the API expects it: a number for integer ids, the text for uuids. */
/** name@domain.tld without spaces: a linear check (the usual regex backtracks on long input). */
export function isEmail(text: string): boolean {
  const at = text.indexOf("@");
  const domain = text.slice(at + 1);
  const dot = domain.lastIndexOf(".");
  return at > 0 && !/\s/.test(text) && !domain.includes("@") && dot > 0 && dot < domain.length - 1;
}

function toId(text: string): string | number {
  return /^-?\d+$/.test(text) ? Number(text) : text;
}

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

function toLocalInput(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function initialValues(fields: FieldMeta[], row?: Row | null): FormValues {
  const values: FormValues = {};
  for (const f of fields) {
    const raw = row ? row[f.name] : f.defaultValue;
    if (f.type === "references") values[f.name] = Array.isArray(raw) ? raw.map(String) : [];
    else if (f.type === "boolean") values[f.name] = Boolean(raw ?? false);
    else if (raw === null || raw === undefined) values[f.name] = "";
    else if (f.type === "datetime") values[f.name] = toLocalInput(String(raw));
    else if (f.type === "json") values[f.name] = JSON.stringify(raw, null, 2);
    else if (f.type === "time") values[f.name] = String(raw).slice(0, 5);
    else values[f.name] = String(raw);
  }
  return values;
}

export interface PayloadResult {
  payload: Record<string, unknown>;
  errors: Record<string, string>;
}

/** Validate form values and convert them to the API's types. `partial` (edit) sends only changed fields. */
export function toPayload(fields: FieldMeta[], values: FormValues, partial = false, original?: FormValues): PayloadResult {
  const payload: Record<string, unknown> = {};
  const errors: Record<string, string> = {};
  for (const f of fields) {
    const value = values[f.name];
    if (partial && original && sameValue(value, original[f.name])) continue;
    if (f.type === "references") {
      const ids = Array.isArray(value) ? value : typeof value === "string" ? value.split(",") : [];
      const cleaned = ids.map((v) => v.trim()).filter((v) => v !== "");
      if (f.required && cleaned.length === 0) errors[f.name] = "Choose at least one";
      else payload[f.name] = [...new Set(cleaned)].map(toId);
      continue;
    }
    if (f.type === "boolean") {
      payload[f.name] = Boolean(value);
      continue;
    }
    const text = typeof value === "string" ? value.trim() : "";
    if (text === "") {
      if (f.required && !partial) errors[f.name] = "Required";
      else if (partial && f.required) errors[f.name] = "Required";
      else if (f.nullable) payload[f.name] = null;
      continue;
    }
    if (f.maxLength && text.length > f.maxLength) {
      errors[f.name] = `At most ${f.maxLength} characters`;
      continue;
    }
    switch (f.type) {
      case "integer":
      case "bigint":
      case "reference": {
        if (f.type === "reference" && !/^-?\d+$/.test(text)) {
          payload[f.name] = text; // uuid reference
          break;
        }
        const n = Number(text);
        if (!Number.isInteger(n)) errors[f.name] = "Must be a whole number";
        else payload[f.name] = n;
        break;
      }
      case "float": {
        const n = Number(text);
        if (Number.isNaN(n)) errors[f.name] = "Must be a number";
        else payload[f.name] = n;
        break;
      }
      case "decimal":
        if (!/^-?\d+$|^-?\d+\.\d+$/.test(text)) errors[f.name] = "Must be a number like 12.50";
        else payload[f.name] = text;
        break;
      case "datetime": {
        const d = new Date(text);
        if (Number.isNaN(d.getTime())) errors[f.name] = "Must be a date and time";
        else payload[f.name] = d.toISOString();
        break;
      }
      case "time":
        payload[f.name] = text.length === 5 ? `${text}:00` : text;
        break;
      case "json":
        try {
          payload[f.name] = JSON.parse(text);
        } catch {
          errors[f.name] = "Must be valid JSON";
        }
        break;
      case "password":
        if (text.length < 8) errors[f.name] = "At least 8 characters";
        else payload[f.name] = text;
        break;
      case "email":
        if (!isEmail(text)) errors[f.name] = "Must be an email address";
        else payload[f.name] = text;
        break;
      default:
        payload[f.name] = text;
    }
    if (!errors[f.name]) {
      const broken = ruleError(f, payload[f.name]);
      if (broken) errors[f.name] = broken;
    }
  }
  return { payload, errors };
}
