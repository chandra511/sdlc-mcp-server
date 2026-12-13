import { Link, Navigate, NavLink, Route, Routes, useNavigate } from "react-router-dom";

import { APP_NAME, AUTH_ENABLED } from "./app.config";
import { useAuth } from "./auth/AuthContext";
import { RequireAuth, Spinner } from "./components/ui";
import { CUSTOM_ROUTES } from "./customRoutes";
import { ENTITIES } from "./entities";
import { LoginPage, RegisterPage } from "./pages/AuthPages";
import { EntityDetailPage, EntityFormPage, EntityListPage } from "./pages/EntityPages";
import { homeFor, navItems, SCREENS } from "./screens";
import { GuardedScreen } from "./screens/ScreenPage";

function guard(element: JSX.Element, needsAuth: boolean) {
  return needsAuth ? <RequireAuth>{element}</RequireAuth> : element;
}

function Home() {
  const { user, loading } = useAuth();
  if (loading) return <Spinner />;
  const home = homeFor(user);
  if (home) return <Navigate to={home} replace />;
  const visible = navItems(user);
  return (
    <section>
      <h1>{APP_NAME}</h1>
      {visible.length === 0 && AUTH_ENABLED && !user && (
        <p>
          <Link to="/login">Sign in</Link> to get started.
        </p>
      )}
      <ul className="cards">
        {visible.map((item) => (
          <li key={item.route}>
            <Link className="card" to={item.route}>
              {item.label}
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}

function NotFound() {
  return (
    <section>
      <h1>Page not found</h1>
      <Link to="/">Go home</Link>
    </section>
  );
}

export default function App() {
  const { enabled, user, logout } = useAuth();
  const navigate = useNavigate();
  return (
    <>
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <header className="topbar">
        <Link to="/" className="brand">
          {APP_NAME}
        </Link>
        <nav aria-label="Main">
          {navItems(user).map((item) => (
            <NavLink key={item.route} to={item.route}>
              {item.label}
            </NavLink>
          ))}
        </nav>
        {enabled && (
          <div className="account">
            {user ? (
              <>
                <span className="muted">{String(user.email ?? "")}</span>
                <button
                  type="button"
                  className="link"
                  onClick={() => {
                    logout();
                    navigate("/login");
                  }}
                >
                  Sign out
                </button>
              </>
            ) : (
              <NavLink to="/login">Sign in</NavLink>
            )}
          </div>
        )}
      </header>
      <main id="main">
        <Routes>
          <Route path="/" element={<Home />} />
          {AUTH_ENABLED && <Route path="/login" element={<LoginPage />} />}
          {AUTH_ENABLED && <Route path="/register" element={<RegisterPage />} />}
          {ENTITIES.flatMap((e) => {
            const routes = [];
            if (e.api.list) routes.push(<Route key={`${e.name}-list`} path={e.route} element={guard(<EntityListPage entity={e} />, Boolean(e.ops.list?.auth))} />);
            if (e.api.create) routes.push(<Route key={`${e.name}-new`} path={`${e.route}/new`} element={guard(<EntityFormPage entity={e} mode="create" />, Boolean(e.ops.create?.auth))} />);
            if (e.api.get) routes.push(<Route key={`${e.name}-get`} path={`${e.route}/:id`} element={guard(<EntityDetailPage entity={e} />, Boolean(e.ops.get?.auth))} />);
            if (e.api.update) routes.push(<Route key={`${e.name}-edit`} path={`${e.route}/:id/edit`} element={guard(<EntityFormPage entity={e} mode="edit" />, Boolean(e.ops.update?.auth))} />);
            return routes;
          })}
          {SCREENS.map((s) => (
            <Route key={`screen-${s.name}`} path={s.route} element={<GuardedScreen screen={s} />} />
          ))}
          {CUSTOM_ROUTES.map((r) => (
            <Route key={r.path} path={r.path} element={guard(r.element, r.auth)} />
          ))}
          <Route path="*" element={<NotFound />} />
        </Routes>
      </main>
    </>
  );
}
