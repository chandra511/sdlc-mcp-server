// The screen types of the UX design, driven by src/screens.meta.json and the entity metadata.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent, type ReactNode } from "react";

import { ApiError } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { FieldInput } from "../components/FieldInput";
import { RelatedValue } from "../components/RelatedValue";
import { ErrorBanner, Pagination, RequireAuth, Spinner } from "../components/ui";
import { entityByName } from "../entities";
import {
  availableTransitions,
  canDo,
  canWrite,
  formatValue,
  initialValues,
  toPayload,
  type Entity,
  type FieldMeta,
  type FormValues,
  type Row,
} from "../meta";
import { AppLink, useGo } from "../nav";
import { createPath, queryPrefill, SCREEN_PAGE, screenEntity, screensFor, type ScreenMeta, type WidgetMeta } from "../screens";

const LIST_PAGE = 20;

/** The screen, behind sign-in when visitors may not use it, and only for the roles it is designed for. */
export function GuardedScreen({ screen }: { screen: ScreenMeta }) {
  const page = <ScreenAccess screen={screen} />;
  return screen.roles.includes("visitor") ? page : <RequireAuth>{page}</RequireAuth>;
}

function ScreenAccess({ screen }: { screen: ScreenMeta }) {
  const { user } = useAuth();
  if (!screensFor(user).some((s) => s.name === screen.name)) {
    return (
      <section>
        <h1>{screen.title}</h1>
        <p className="muted">This page is not available for your account.</p>
      </section>
    );
  }
  return <ScreenPage screen={screen} />;
}

export function ScreenPage({ screen }: { screen: ScreenMeta }) {
  const entity = screenEntity(screen);
  if (screen.type === "dashboard") return <DashboardView screen={screen} />;
  if (!entity) return <ErrorBanner error={new Error(`Unknown entity ${screen.entity ?? ""}`)} />;
  switch (screen.type) {
    case "catalogue":
      return <CatalogueView screen={screen} entity={entity} />;
    case "board":
      return <BoardView screen={screen} entity={entity} />;
    case "calendar":
      return <CalendarView screen={screen} entity={entity} />;
    case "form":
    case "wizard":
      return <WizardForm screen={screen} entity={entity} />;
    default:
      return <ListView screen={screen} entity={entity} />;
  }
}

function fieldsOf(screen: ScreenMeta, entity: Entity): FieldMeta[] {
  if (!screen.fields || screen.fields.length === 0) return entity.listFields;
  return screen.fields.map((name) => entity.detailFields.find((f) => f.name === name)).filter((f): f is FieldMeta => f !== undefined);
}

export function titleOf(entity: Entity, row: Row): string {
  if (entity.titleField === "id") return `#${String(row.id)}`;
  return String(row[entity.titleField] ?? `#${String(row.id)}`);
}

function slug(value: unknown): string {
  return String(value).toLowerCase().replace(/[^a-z0-9]+/g, "-");
}

/** One value as shown on a screen: linked records by name, states as badges. */
export function Value({ field, row }: { field: FieldMeta; row: Row }) {
  const value = row[field.name];
  if (field.reference) return <RelatedValue field={field} value={value} />;
  if (field.type === "enum" && value !== null && value !== undefined && value !== "") {
    return <span className={`badge badge-${slug(value)}`}>{formatValue(field, value)}</span>;
  }
  return <>{formatValue(field, value)}</>;
}

function Header({ screen, entity, children }: { screen: ScreenMeta; entity?: Entity; children?: ReactNode }) {
  const { user } = useAuth();
  return (
    <header className="page-header">
      <div>
        <h1>{screen.title}</h1>
        {screen.description && <p className="muted lead">{screen.description}</p>}
      </div>
      <div className="toolbar">
        {children}
        {entity?.api.create && canDo(entity, "create", user) && screen.type !== "catalogue" && (
          <AppLink className="button primary" to={createPath(entity, user)}>
            New {entity.label.toLowerCase()}
          </AppLink>
        )}
      </div>
    </header>
  );
}

function useRows(entity: Entity, sort: string) {
  return useQuery({
    queryKey: [entity.name, "list", { limit: SCREEN_PAGE, offset: 0, sort }],
    queryFn: () => entity.api.list!({ limit: SCREEN_PAGE, offset: 0, sort }),
  });
}

// ---- list ---------------------------------------------------------------------------------------

function ListView({ screen, entity }: { screen: ScreenMeta; entity: Entity }) {
  const { user } = useAuth();
  const [offset, setOffset] = useState(0);
  const fields = fieldsOf(screen, entity);
  const list = useQuery({
    queryKey: [entity.name, "list", { limit: LIST_PAGE, offset, sort: "-id" }],
    queryFn: () => entity.api.list!({ limit: LIST_PAGE, offset, sort: "-id" }),
  });
  const showDetail = Boolean(entity.api.get && canDo(entity, "get", user));
  return (
    <section>
      <Header screen={screen} entity={entity} />
      <ErrorBanner error={list.error} />
      {list.isLoading && <Spinner />}
      {list.data && list.data.items.length === 0 && <p className="empty">Nothing here yet.</p>}
      {list.data && list.data.items.length > 0 && (
        <div className="table-wrap">
          <table>
            <caption className="sr-only">{screen.title}</caption>
            <thead>
              <tr>
                {fields.map((f) => (
                  <th key={f.name} scope="col">
                    {f.label}
                  </th>
                ))}
                {showDetail && (
                  <th scope="col">
                    <span className="sr-only">Actions</span>
                  </th>
                )}
              </tr>
            </thead>
            <tbody>
              {list.data.items.map((row) => (
                <tr key={String(row.id)}>
                  {fields.map((f) => (
                    <td key={f.name}>
                      <Value field={f} row={row} />
                    </td>
                  ))}
                  {showDetail && (
                    <td className="actions">
                      <AppLink to={`${entity.route}/${String(row.id)}`} aria-label={`View ${titleOf(entity, row)}`}>
                        View
                      </AppLink>
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {list.data && <Pagination total={list.data.total} limit={LIST_PAGE} offset={offset} onChange={setOffset} />}
    </section>
  );
}

// ---- catalogue ----------------------------------------------------------------------------------

function CatalogueView({ screen, entity }: { screen: ScreenMeta; entity: Entity }) {
  const { user } = useAuth();
  const fields = fieldsOf(screen, entity);
  const [first, ...rest] = fields;
  const list = useRows(entity, entity.titleField === "id" ? "-id" : entity.titleField);
  const target = screen.action ? entityByName(screen.action.entity) : undefined;
  const canAct = Boolean(target?.api.create && canDo(target, "create", user));
  const showDetail = Boolean(entity.api.get && canDo(entity, "get", user));
  return (
    <section>
      <Header screen={screen} entity={entity} />
      <ErrorBanner error={list.error} />
      {list.isLoading && <Spinner />}
      {list.data && list.data.items.length === 0 && <p className="empty">Nothing to show yet.</p>}
      <ul className="catalogue">
        {(list.data?.items ?? []).map((row) => {
          const name = first ? <Value field={first} row={row} /> : titleOf(entity, row);
          const unavailable = Object.entries(row).some(([k, v]) => (k === "available" || k === "is_active") && v === false);
          return (
            <li key={String(row.id)} className={`product-card${unavailable ? " unavailable" : ""}`}>
              <h2 className="card-title">{showDetail ? <AppLink to={`${entity.route}/${String(row.id)}`}>{name}</AppLink> : name}</h2>
              {rest.map((f) => (
                <p key={f.name} className={["decimal", "float"].includes(f.type) ? "price" : "muted"}>
                  <span className="sr-only">{f.label}: </span>
                  <Value field={f} row={row} />
                </p>
              ))}
              {screen.action && target && (
                <div className="card-actions">
                  {unavailable ? (
                    <span className="muted">Not available</span>
                  ) : canAct ? (
                    <AppLink
                      className="button primary"
                      to={createPath(target, user, screen.action.field ? { [screen.action.field]: String(row.id) } : undefined)}
                    >
                      {screen.action.label}
                    </AppLink>
                  ) : !user ? (
                    <AppLink className="button" to="/login">
                      Sign in to {screen.action.label.toLowerCase()}
                    </AppLink>
                  ) : null}
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

// ---- board --------------------------------------------------------------------------------------

function BoardView({ screen, entity }: { screen: ScreenMeta; entity: Entity }) {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const list = useRows(entity, "-id");
  const act = useMutation({
    mutationFn: ({ id, name }: { id: string; name: string }) => entity.api.transition!(id, name),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: [entity.name] }),
  });
  const fields = fieldsOf(screen, entity);
  const [lead, ...rest] = fields;
  const group = screen.groupBy ?? "";
  const groupField = entity.detailFields.find((f) => f.name === group);
  const columns = screen.columns ?? groupField?.enumValues ?? [];
  const showDetail = Boolean(entity.api.get && canDo(entity, "get", user));
  return (
    <section>
      <Header screen={screen} entity={entity} />
      <ErrorBanner error={list.error ?? act.error} />
      {list.isLoading && <Spinner />}
      {list.data && (
        <div className="board">
          {columns.map((state) => {
            const rows = list.data.items.filter((r) => String(r[group]) === state);
            const headingId = `col-${slug(state)}`;
            return (
              <section key={state} className="board-column" aria-labelledby={headingId}>
                <h2 id={headingId}>
                  <span className={`badge badge-${slug(state)}`}>{state}</span> <span className="count">{rows.length}</span>
                </h2>
                <ul>
                  {rows.map((row) => {
                    const actions = entity.api.transition ? availableTransitions(entity, row, user) : [];
                    return (
                      <li key={String(row.id)} className="board-card">
                        <p className="card-title">
                          {showDetail ? (
                            <AppLink to={`${entity.route}/${String(row.id)}`}>{lead ? <Value field={lead} row={row} /> : titleOf(entity, row)}</AppLink>
                          ) : lead ? (
                            <Value field={lead} row={row} />
                          ) : (
                            titleOf(entity, row)
                          )}
                        </p>
                        {rest.map((f) => (
                          <p key={f.name} className="muted small">
                            {f.label}: <Value field={f} row={row} />
                          </p>
                        ))}
                        {actions.length > 0 && (
                          <div className="card-actions">
                            {actions.map((t) => (
                              <button
                                key={t.name}
                                type="button"
                                className="button small"
                                disabled={act.isPending}
                                onClick={() => act.mutate({ id: String(row.id), name: t.name })}
                              >
                                {t.label}
                              </button>
                            ))}
                          </div>
                        )}
                      </li>
                    );
                  })}
                  {rows.length === 0 && <li className="muted small">None</li>}
                </ul>
              </section>
            );
          })}
        </div>
      )}
    </section>
  );
}

// ---- calendar -----------------------------------------------------------------------------------

const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function isoDate(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function monthWeeks(month: Date): Date[][] {
  const first = new Date(month.getFullYear(), month.getMonth(), 1);
  const start = new Date(first);
  start.setDate(first.getDate() - ((first.getDay() + 6) % 7));
  const weeks: Date[][] = [];
  const day = new Date(start);
  while (weeks.length < 6) {
    const week: Date[] = [];
    for (let i = 0; i < 7; i++) {
      week.push(new Date(day));
      day.setDate(day.getDate() + 1);
    }
    weeks.push(week);
    if (day.getMonth() !== month.getMonth() && day > first) break;
  }
  return weeks;
}

function CalendarView({ screen, entity }: { screen: ScreenMeta; entity: Entity }) {
  const { user } = useAuth();
  const [month, setMonth] = useState(() => {
    const now = new Date();
    return new Date(now.getFullYear(), now.getMonth(), 1);
  });
  const dateField = screen.dateField ?? "";
  const list = useRows(entity, `-${dateField}`);
  const [lead] = fieldsOf(screen, entity);
  const showDetail = Boolean(entity.api.get && canDo(entity, "get", user));
  const byDay = new Map<string, Row[]>();
  for (const row of list.data?.items ?? []) {
    const day = String(row[dateField] ?? "").slice(0, 10);
    byDay.set(day, [...(byDay.get(day) ?? []), row]);
  }
  const label = month.toLocaleDateString(undefined, { month: "long", year: "numeric" });
  const today = isoDate(new Date());
  const shift = (n: number) => setMonth((m) => new Date(m.getFullYear(), m.getMonth() + n, 1));
  return (
    <section>
      <Header screen={screen} entity={entity}>
        <button type="button" className="button" onClick={() => shift(-1)} aria-label="Previous month">
          ‹
        </button>
        <strong aria-live="polite">{label}</strong>
        <button type="button" className="button" onClick={() => shift(1)} aria-label="Next month">
          ›
        </button>
      </Header>
      <ErrorBanner error={list.error} />
      {list.isLoading && <Spinner />}
      <div className="table-wrap">
        <table className="calendar">
          <caption className="sr-only">
            {screen.title}, {label}
          </caption>
          <thead>
            <tr>
              {WEEKDAYS.map((d) => (
                <th key={d} scope="col">
                  {d}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {monthWeeks(month).map((week) => (
              <tr key={isoDate(week[0]!)}>
                {week.map((day) => {
                  const key = isoDate(day);
                  const rows = byDay.get(key) ?? [];
                  const outside = day.getMonth() !== month.getMonth();
                  return (
                    <td key={key} className={`${outside ? "outside" : ""}${key === today ? " today" : ""}`.trim() || undefined}>
                      <span className="day-number">{day.getDate()}</span>
                      {rows.map((row) => {
                        const text = lead ? <Value field={lead} row={row} /> : titleOf(entity, row);
                        return (
                          <span key={String(row.id)} className="event">
                            {showDetail ? <AppLink to={`${entity.route}/${String(row.id)}`}>{text}</AppLink> : text}
                          </span>
                        );
                      })}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

// ---- dashboard ----------------------------------------------------------------------------------

function DashboardView({ screen }: { screen: ScreenMeta }) {
  return (
    <section>
      <Header screen={screen} />
      <ul className="tiles">
        {(screen.widgets ?? []).map((w, i) => (
          <Widget key={`${w.entity}-${w.kind}-${i}`} widget={w} />
        ))}
      </ul>
    </section>
  );
}

function Widget({ widget }: { widget: WidgetMeta }) {
  const { user } = useAuth();
  const entity = entityByName(widget.entity);
  const allowed = Boolean(entity?.api.list && canDo(entity, "list", user));
  const limit = widget.kind === "count" ? 1 : SCREEN_PAGE;
  const data = useQuery({
    queryKey: [widget.entity, "list", { limit, offset: 0, sort: "-id" }],
    queryFn: () => entity!.api.list!({ limit, offset: 0, sort: "-id" }),
    enabled: allowed,
  });
  if (!entity || !allowed) return null;
  const field = entity.detailFields.find((f) => f.name === widget.field);
  let body: ReactNode = <Spinner />;
  if (data.error) body = <ErrorBanner error={data.error} />;
  else if (data.data) {
    const items = data.data.items;
    const partial = data.data.total > items.length && widget.kind !== "count";
    if (widget.kind === "count") body = <p className="figure">{data.data.total}</p>;
    else if (widget.kind === "sum") {
      const sum = items.reduce((acc, r) => acc + Number(r[widget.field ?? ""] ?? 0), 0);
      const digits = field?.type === "decimal" ? 2 : 0;
      body = <p className="figure">{sum.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: 2 })}</p>;
    } else {
      const values = field?.enumValues ?? [];
      const max = Math.max(1, ...values.map((v) => items.filter((r) => String(r[widget.field ?? ""]) === v).length));
      body = (
        <ul className="bars">
          {values.map((v) => {
            const n = items.filter((r) => String(r[widget.field ?? ""]) === v).length;
            return (
              <li key={v}>
                <span className={`badge badge-${slug(v)}`}>{v}</span>
                <span className="bar" style={{ width: `${Math.round((n / max) * 100)}%` }} aria-hidden="true" />
                <span className="count">{n}</span>
              </li>
            );
          })}
        </ul>
      );
    }
    if (partial) body = <>{body}<p className="muted small">Latest {items.length} of {data.data.total}</p></>;
  }
  return (
    <li className="tile">
      <h2>{widget.title}</h2>
      {body}
      <AppLink className="small" to={entity.route}>
        See {entity.plural.toLowerCase()}
      </AppLink>
    </li>
  );
}

// ---- form and wizard ----------------------------------------------------------------------------

function WizardForm({ screen, entity }: { screen: ScreenMeta; entity: Entity }) {
  const { user } = useAuth();
  const go = useGo();
  const queryClient = useQueryClient();
  const all = entity.createFields.filter((f) => canWrite(f, user));
  const auto = all.filter((f) => f.reference?.currentUser);
  const steps =
    screen.type === "wizard" && screen.steps && screen.steps.length > 0
      ? screen.steps
      : [{ title: screen.title, fields: screen.fields && screen.fields.length > 0 ? screen.fields : all.filter((f) => !f.reference?.currentUser).map((f) => f.name) }];
  const stepFields = steps.map((st) => st.fields.map((n) => all.find((f) => f.name === n)).filter((f): f is FieldMeta => f !== undefined && !f.reference?.currentUser));
  const shown = stepFields.flat();
  const [step, setStep] = useState(0);
  const [values, setValues] = useState<FormValues>(() => initialValues(all));
  const [errors, setErrors] = useState<Record<string, string>>({});

  useEffect(() => {
    // values from the link that opened the form, e.g. ?product_id=3 from a catalogue card
    const prefill = queryPrefill();
    const known = Object.entries(prefill).filter(([k]) => all.some((f) => f.name === k));
    if (known.length > 0) setValues((prev) => ({ ...prev, ...Object.fromEntries(known) }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const save = useMutation({
    mutationFn: (payload: Record<string, unknown>) => entity.api.create!(payload),
    onSuccess: async (saved) => {
      await queryClient.invalidateQueries({ queryKey: [entity.name] });
      go(entity.api.get && canDo(entity, "get", user) ? `${entity.route}/${String(saved.id)}` : entity.route);
    },
    onError: (err) => {
      if (!(err instanceof ApiError)) return;
      setErrors(err.fieldErrors);
      const at = stepFields.findIndex((fs) => fs.some((f) => err.fieldErrors[f.name]));
      if (at >= 0) setStep(at);
    },
  });

  const last = step === steps.length - 1;
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    const current = stepFields[step] ?? [];
    const { errors: found } = toPayload(current, values);
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    if (!last) {
      setStep(step + 1);
      return;
    }
    const filled = { ...values };
    for (const f of auto) if (user) filled[f.name] = String(user.id);
    const { payload, errors: allErrors } = toPayload([...shown, ...auto], filled);
    setErrors(allErrors);
    if (Object.keys(allErrors).length === 0) save.mutate(payload);
  };

  return (
    <section>
      <header className="page-header">
        <div>
          <h1>{screen.title}</h1>
          {screen.description && <p className="muted lead">{screen.description}</p>}
        </div>
      </header>
      {steps.length > 1 && (
        <ol className="steps" aria-label="Progress">
          {steps.map((st, i) => (
            <li key={st.title} className={i === step ? "current" : i < step ? "done" : undefined} aria-current={i === step ? "step" : undefined}>
              {st.title}
            </li>
          ))}
        </ol>
      )}
      <form onSubmit={onSubmit} noValidate className="form" aria-label={steps[step]?.title ?? screen.title}>
        <ErrorBanner error={save.error} />
        {(stepFields[step] ?? []).map((f) => (
          <FieldInput key={f.name} field={f} value={values[f.name] ?? ""} error={errors[f.name]} onChange={(v) => setValues((prev) => ({ ...prev, [f.name]: v }))} />
        ))}
        <div className="toolbar">
          {step > 0 && (
            <button type="button" className="button" onClick={() => setStep(step - 1)}>
              Back
            </button>
          )}
          <button type="submit" className="button primary" disabled={save.isPending}>
            {last ? (save.isPending ? "Saving…" : "Create") : "Next"}
          </button>
        </div>
      </form>
    </section>
  );
}
