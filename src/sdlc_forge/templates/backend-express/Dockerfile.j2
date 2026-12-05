# syntax=docker/dockerfile:1
# Multi-stage build: TypeScript is compiled once; the runtime image has production dependencies only and
# runs as the non-root node user. Native dev tools (better-sqlite3) are never built: --ignore-scripts.
FROM node:22-slim AS build
WORKDIR /src
COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci --ignore-scripts --no-audit --no-fund; \
    else npm install --ignore-scripts --no-audit --no-fund; fi
COPY tsconfig.json tsconfig.build.json ./
COPY src ./src
RUN npm run build

FROM node:22-slim AS runtime
ENV NODE_ENV=production ENVIRONMENT=prod PORT=8000
WORKDIR /app
COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci --omit=dev --ignore-scripts --no-audit --no-fund; \
    else npm install --omit=dev --ignore-scripts --no-audit --no-fund; fi \
    && npm cache clean --force
COPY --from=build /src/dist ./dist
COPY src/db/schema.json ./dist/db/schema.json
COPY migrations ./migrations
USER node
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD ["node", "-e", "fetch('http://127.0.0.1:8000/healthz').then((r) => process.exit(r.ok ? 0 : 1), () => process.exit(1))"]
CMD ["node", "dist/server.js", "--host", "0.0.0.0", "--port", "8000"]
