import { useQuery } from "@tanstack/react-query";

import { useAuth } from "../auth/AuthContext";
import { entityByName } from "../entities";
import { canDo, dateBounds, type FieldMeta, type FormValue } from "../meta";

interface Props {
  field: FieldMeta;
  value: FormValue;
  error?: string;
  onChange: (value: FormValue) => void;
}

const INPUT_TYPES: Partial<Record<FieldMeta["type"], string>> = {
  email: "email",
  url: "url",
  integer: "number",
  bigint: "number",
  float: "number",
  date: "date",
  datetime: "datetime-local",
  time: "time",
  password: "password",
};

export function FieldInput({ field, value, error, onChange }: Props) {
  const id = `field-${field.name}`;
  const errorId = `${id}-error`;
  const common = {
    id,
    name: field.name,
    "aria-invalid": error ? true : undefined,
    "aria-describedby": error ? errorId : undefined,
    required: field.required,
  };
  let control;
  if (field.type === "boolean") {
    return (
      <div className="field field-check">
        <input {...common} required={false} type="checkbox" checked={Boolean(value)} onChange={(e) => onChange(e.target.checked)} />
        <label htmlFor={id}>{field.label}</label>
        {error && <p id={errorId} className="field-error">{error}</p>}
      </div>
    );
  }
  if (field.type === "enum") {
    control = (
      <select {...common} value={String(value)} onChange={(e) => onChange(e.target.value)}>
        {!field.required && <option value="">—</option>}
        {field.required && value === "" && <option value="">Choose…</option>}
        {(field.enumValues ?? []).map((v) => (
          <option key={v} value={v}>
            {v}
          </option>
        ))}
      </select>
    );
  } else if (field.type === "reference") {
    control = <ReferenceSelect field={field} common={common} value={String(value)} onChange={onChange} />;
  } else if (field.type === "references") {
    control = <MultiReferenceSelect field={field} common={common} value={Array.isArray(value) ? value : []} onChange={onChange} />;
  } else if (field.type === "text" || field.type === "json") {
    control = (
      <textarea {...common} rows={field.type === "json" ? 6 : 4} maxLength={field.maxLength} value={String(value)} onChange={(e) => onChange(e.target.value)} />
    );
  } else {
    control = (
      <input
        {...common}
        type={INPUT_TYPES[field.type] ?? "text"}
        inputMode={field.type === "decimal" ? "decimal" : undefined}
        step={field.type === "float" ? "any" : undefined}
        maxLength={field.maxLength}
        minLength={field.minLength}
        pattern={field.pattern}
        min={field.type === "date" || field.type === "datetime" ? dateBounds(field).min : field.min}
        max={field.type === "date" || field.type === "datetime" ? dateBounds(field).max : field.max}
        autoComplete={field.type === "password" ? "new-password" : field.type === "email" ? "email" : undefined}
        value={String(value)}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  }
  return (
    <div className="field">
      <label htmlFor={id}>
        {field.label}
        {field.required && <span aria-hidden="true"> *</span>}
      </label>
      {control}
      {error && (
        <p id={errorId} className="field-error">
          {error}
        </p>
      )}
    </div>
  );
}

function ReferenceSelect({
  field,
  common,
  value,
  onChange,
}: {
  field: FieldMeta;
  common: Record<string, unknown>;
  value: string;
  onChange: (value: string) => void;
}) {
  const { user } = useAuth();
  const target = field.reference ? entityByName(field.reference.entity) : undefined;
  const canList = Boolean(target?.api.list && canDo(target, "list", user));
  const options = useQuery({
    queryKey: [target?.name, "options"],
    queryFn: () => target!.api.list!({ limit: 200, sort: target!.titleField }),
    enabled: canList,
  });
  if (!canList || !target) {
    return <input {...common} type="text" inputMode="numeric" value={value} onChange={(e) => onChange(e.target.value)} />;
  }
  return (
    <select {...common} value={value} onChange={(e) => onChange(e.target.value)}>
      <option value="">{options.isLoading ? "Loading…" : "Choose…"}</option>
      {(options.data?.items ?? []).map((row) => (
        <option key={String(row.id)} value={String(row.id)}>
          {String(row[target.titleField] ?? row.id)}
        </option>
      ))}
    </select>
  );
}

/** Many-to-many: a multi-select of the target's records, or comma-separated ids if the user can't list them. */
function MultiReferenceSelect({
  field,
  common,
  value,
  onChange,
}: {
  field: FieldMeta;
  common: Record<string, unknown>;
  value: string[];
  onChange: (value: string[]) => void;
}) {
  const { user } = useAuth();
  const target = field.reference ? entityByName(field.reference.entity) : undefined;
  const canList = Boolean(target?.api.list && canDo(target, "list", user));
  const options = useQuery({
    queryKey: [target?.name, "options"],
    queryFn: () => target!.api.list!({ limit: 200, sort: target!.titleField }),
    enabled: canList,
  });
  if (!canList || !target) {
    return (
      <input
        {...common}
        type="text"
        placeholder="Ids, separated by commas"
        value={value.join(",")}
        onChange={(e) => onChange(e.target.value.split(","))}
      />
    );
  }
  const rows = options.data?.items ?? [];
  const known = new Set(rows.map((row) => String(row.id)));
  return (
    <select
      {...common}
      multiple
      size={Math.min(8, Math.max(3, rows.length))}
      value={value}
      onChange={(e) => onChange(Array.from(e.target.selectedOptions, (o) => o.value))}
    >
      {rows.map((row) => (
        <option key={String(row.id)} value={String(row.id)}>
          {String(row[target.titleField] ?? row.id)}
        </option>
      ))}
      {/* linked records beyond the first page of options stay selected */}
      {value
        .filter((id) => !known.has(id))
        .map((id) => (
          <option key={id} value={id}>
            #{id}
          </option>
        ))}
    </select>
  );
}
