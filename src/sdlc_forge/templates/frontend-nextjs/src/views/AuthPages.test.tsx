import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useRouter as recordingRouter } from "next/navigation";
import { describe, expect, it, vi } from "vitest";

import { authApi } from "../api/auth";
import { AUTH_ENABLED } from "../app.config";
import { AuthProvider } from "../auth/AuthContext";
import { LoginPage, safeNext } from "./AuthPages";

const router = recordingRouter(); // the recording router from src/test/setup.ts (not a hook there)

describe("sign-in redirect", () => {
  it("follows only same-site paths", () => {
    expect(safeNext("/orders/3")).toBe("/orders/3");
    expect(safeNext("//evil.example")).toBe("/");
    expect(safeNext("https://evil.example")).toBe("/");
    expect(safeNext(null)).toBe("/");
  });
});

describe.runIf(AUTH_ENABLED)("login page", () => {
  it("signs in and returns to the page that asked for it", async () => {
    window.history.pushState({}, "", "/login?next=%2Forders");
    const login = vi.spyOn(authApi, "login").mockResolvedValue({ access_token: "a", refresh_token: "r" });
    const me = vi.spyOn(authApi, "me").mockResolvedValue({ id: 1, email: "a@example.com" });
    render(
      <AuthProvider>
        <LoginPage />
      </AuthProvider>,
    );
    await userEvent.type(screen.getByLabelText(/^Email/), "a@example.com");
    await userEvent.type(screen.getByLabelText(/^Password/), "secret-password");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/orders"));
    expect(login).toHaveBeenCalledWith("a@example.com", "secret-password");
    login.mockRestore();
    me.mockRestore();
  });

  it("shows the API's error", async () => {
    const login = vi.spyOn(authApi, "login").mockRejectedValue(new Error("Incorrect email or password"));
    render(
      <AuthProvider>
        <LoginPage />
      </AuthProvider>,
    );
    await userEvent.type(screen.getByLabelText(/^Email/), "a@example.com");
    await userEvent.type(screen.getByLabelText(/^Password/), "wrong-password");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Incorrect email or password");
    expect(router.replace).not.toHaveBeenCalled();
    login.mockRestore();
  });
});
