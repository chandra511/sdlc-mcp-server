// A reference or many-to-many field on a detail page: the linked records by name (their title field),
// looked up by id. Ids the user may not read (another user's record, a role-restricted entity) stay "#id".
import { useQueries } from "@tanstack/react-query";

import { useAuth } from "../auth/AuthContext";
import { entityByName } from "../entities";
import { canDo, formatValue, type FieldMeta } from "../meta";

/** At most this many linked records are looked up; the rest are counted. */
export const MAX_NAMED = 25;

export function RelatedValue({ field, value }: { field: FieldMeta; value: unknown }) {
  const { user } = useAuth();
  const target = field.reference ? entityByName(field.reference.entity) : undefined;
  const ids = value === null || value === undefined || value === "" ? [] : Array.isArray(value) ? value.map(String) : [String(value)];
  const canGet = Boolean(target?.api.get && canDo(target, "get", user));
  const shown = canGet ? ids.slice(0, MAX_NAMED) : [];
  const rows = useQueries({
    queries: shown.map((id) => ({
      queryKey: [target?.name, "get", id],
      queryFn: () => target!.api.get!(id),
      retry: false,
      staleTime: 60_000,
    })),
  });
  if (target?.name === "User" && user && ids.length === 1 && ids[0] === String(user.id)) return <>You</>;
  if (!target || !canGet || ids.length === 0) return <>{formatValue(field, value)}</>;
  const names = shown.map((id, i) => {
    const row = rows[i]?.data;
    return row ? String(row[target.titleField] ?? `#${id}`) : `#${id}`;
  });
  const more = ids.length - shown.length;
  return <>{names.join(", ") + (more > 0 ? ` and ${more} more` : "")}</>;
}
