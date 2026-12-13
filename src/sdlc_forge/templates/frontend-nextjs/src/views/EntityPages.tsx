"use client";
// Generic list / detail / form pages, driven by the entity metadata generated from the design.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";

import { ApiError } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { FieldInput } from "../components/FieldInput";
import { RelatedValue } from "../components/RelatedValue";
import { ErrorBanner, Pagination, Spinner } from "../components/ui";
import { availableTransitions, canDo, canWrite, formatValue, initialValues, toPayload, type Entity, type FieldMeta, type FormValues, type Row } from "../meta";
import { queryPrefill } from "../screens";

const PAGE_SIZE = 20;

export function EntityListPage({ entity }: { entity: Entity }) {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [offset, setOffset] = useState(0);
  const [sort, setSort] = useState<string>("-id");
  const list = useQuery({
    queryKey: [entity.name, "list", { offset, sort }],
    queryFn: () => entity.api.list!({ limit: PAGE_SIZE, offset, sort }),
  });
  const remove = useMutation({
    mutationFn: (id: string) => entity.api.remove!(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [entity.name] }),
  });
  const toggleSort = (name: string) => setSort((s) => (s === name ? `-${name}` : name));
  const showDetail = Boolean(entity.api.get && canDo(entity, "get", user));
  const showDelete = Boolean(entity.api.remove && canDo(entity, "delete", user));

  return (
    <section>
      <header className="page-header">
        <h1>{entity.plural}</h1>
        {entity.api.create && canDo(entity, "create", user) && (
          <Link className="button primary" href={`${entity.route}/new`}>
            New {entity.label.toLowerCase()}
          </Link>
        )}
      </header>
      <ErrorBanner error={list.error ?? remove.error} />
      {list.isLoading && <Spinner />}
      {list.data && list.data.items.length === 0 && <p className="muted">No {entity.plural.toLowerCase()} yet.</p>}
      {list.data && list.data.items.length > 0 && (
        <div className="table-wrap">
          <table>
            <caption className="sr-only">{entity.plural}</caption>
            <thead>
              <tr>
                {entity.listFields.map((f) => (
                  <th key={f.name} scope="col" aria-sort={sort === f.name ? "ascending" : sort === `-${f.name}` ? "descending" : "none"}>
                    <button type="button" className="link" onClick={() => toggleSort(f.name)}>
                      {f.label}
                      {sort === f.name ? " ▲" : sort === `-${f.name}` ? " ▼" : ""}
                    </button>
                  </th>
                ))}
                {(showDetail || showDelete) && <th scope="col"><span className="sr-only">Actions</span></th>}
              </tr>
            </thead>
            <tbody>
              {list.data.items.map((row) => (
                <tr key={String(row.id)}>
                  {entity.listFields.map((f) => (
                    <td key={f.name}>{formatValue(f, row[f.name])}</td>
                  ))}
                  {(showDetail || showDelete) && (
                    <td className="actions">
                      {showDetail && <Link href={`${entity.route}/${row.id}`}>View</Link>}
                      {showDelete && (
                        <button
                          type="button"
                          className="link danger"
                          onClick={() => {
                            if (window.confirm(`Delete ${entity.label.toLowerCase()} ${titleOf(entity, row)}?`)) remove.mutate(String(row.id));
                          }}
                        >
                          Delete
                        </button>
                      )}
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {list.data && <Pagination total={list.data.total} limit={PAGE_SIZE} offset={offset} onChange={setOffset} />}
    </section>
  );
}

function titleOf(entity: Entity, row: Row): string {
  if (entity.titleField === "id") return `#${String(row.id)}`;
  return String(row[entity.titleField] ?? `#${String(row.id)}`);
}

export function EntityDetailPage({ entity, id }: { entity: Entity; id: string }) {
  const { user } = useAuth();
  const router = useRouter();
  const queryClient = useQueryClient();
  const item = useQuery({ queryKey: [entity.name, "get", id], queryFn: () => entity.api.get!(id) });
  const remove = useMutation({
    mutationFn: () => entity.api.remove!(id),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: [entity.name] });
      router.push(entity.route);
    },
  });
  const act = useMutation({
    mutationFn: (name: string) => entity.api.transition!(id, name),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [entity.name] }),
  });
  if (item.isLoading) return <Spinner />;
  if (item.error) return <ErrorBanner error={item.error} />;
  const row = item.data!;
  const actions = entity.api.transition ? availableTransitions(entity, row, user) : [];
  return (
    <section>
      <header className="page-header">
        <h1>
          {entity.label}: {titleOf(entity, row)}
        </h1>
        <div className="toolbar">
          {entity.api.update && canDo(entity, "update", user) && (
            <Link className="button" href={`${entity.route}/${id}/edit`}>
              Edit
            </Link>
          )}
          {entity.api.remove && canDo(entity, "delete", user) && (
            <button type="button" className="button danger" onClick={() => window.confirm("Delete this item?") && remove.mutate()}>
              Delete
            </button>
          )}
        </div>
      </header>
      <ErrorBanner error={remove.error ?? act.error} />
      {actions.length > 0 && (
        <div className="toolbar workflow" role="group" aria-label="Actions">
          {actions.map((t) => (
            <button key={t.name} type="button" className="button primary" disabled={act.isPending} onClick={() => act.mutate(t.name)}>
              {t.label}
            </button>
          ))}
        </div>
      )}
      <dl className="details">
        {entity.detailFields.map((f) => (
          <div key={f.name}>
            <dt>{f.label}</dt>
            <dd>{f.reference ? <RelatedValue field={f} value={row[f.name]} /> : formatValue(f, row[f.name])}</dd>
          </div>
        ))}
      </dl>
      {entity.api.list && <Link href={entity.route}>Back to {entity.plural.toLowerCase()}</Link>}
    </section>
  );
}

export function EntityFormPage({ entity, mode, id = "" }: { entity: Entity; mode: "create" | "edit"; id?: string }) {
  const existing = useQuery({
    queryKey: [entity.name, "get", id],
    queryFn: () => entity.api.get!(id),
    enabled: mode === "edit" && Boolean(entity.api.get),
  });
  if (mode === "edit" && existing.isLoading) return <Spinner />;
  if (mode === "edit" && existing.error) return <ErrorBanner error={existing.error} />;
  return <EntityForm key={id || "new"} entity={entity} mode={mode} id={id} row={existing.data ?? null} />;
}

function EntityForm({ entity, mode, id, row }: { entity: Entity; mode: "create" | "edit"; id: string; row: Row | null }) {
  const { user } = useAuth();
  const router = useRouter();
  const queryClient = useQueryClient();
  const fields: FieldMeta[] = (mode === "create" ? entity.createFields : entity.updateFields).filter((f) =>
    canWrite(f, user),
  );
  const visible = fields.filter((f) => !f.reference?.currentUser);
  const [original] = useState<FormValues>(() => initialValues(fields, row));
  const [values, setValues] = useState<FormValues>(original);
  const [errors, setErrors] = useState<Record<string, string>>({});

  useEffect(() => {
    // values from the link that opened the form, e.g. ?product_id=3
    if (mode !== "create") return;
    const known = Object.entries(queryPrefill()).filter(([k]) => fields.some((f) => f.name === k));
    if (known.length > 0) setValues((prev) => ({ ...prev, ...Object.fromEntries(known) }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const save = useMutation({
    mutationFn: (payload: Record<string, unknown>) =>
      mode === "create" ? entity.api.create!(payload) : entity.api.update!(id, payload),
    onSuccess: async (saved) => {
      await queryClient.invalidateQueries({ queryKey: [entity.name] });
      router.push(entity.api.get ? `${entity.route}/${saved.id}` : entity.route);
    },
    onError: (err) => {
      if (err instanceof ApiError) setErrors(err.fieldErrors);
    },
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    const filled = { ...values };
    for (const f of fields) {
      if (f.reference?.currentUser && mode === "create" && user) filled[f.name] = String(user.id);
    }
    const { payload, errors: found } = toPayload(fields, filled, mode === "edit", original);
    setErrors(found);
    if (Object.keys(found).length === 0) save.mutate(payload);
  };

  return (
    <section>
      <header className="page-header">
        <h1>{mode === "create" ? `New ${entity.label.toLowerCase()}` : `Edit ${entity.label.toLowerCase()}`}</h1>
      </header>
      <form onSubmit={onSubmit} noValidate className="form">
        <ErrorBanner error={save.error} />
        {visible.map((f) => (
          <FieldInput
            key={f.name}
            field={f}
            value={values[f.name] ?? ""}
            error={errors[f.name]}
            onChange={(v) => setValues((prev) => ({ ...prev, [f.name]: v }))}
          />
        ))}
        <div className="toolbar">
          <button type="submit" className="button primary" disabled={save.isPending}>
            {save.isPending ? "Saving…" : mode === "create" ? "Create" : "Save"}
          </button>
          <Link href={mode === "edit" && entity.api.get ? `${entity.route}/${id}` : entity.route}>Cancel</Link>
        </div>
      </form>
    </section>
  );
}
