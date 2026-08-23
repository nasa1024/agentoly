# syntax=docker/dockerfile:1.7
FROM node:24-bookworm-slim AS deps
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

FROM node:24-bookworm-slim AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN npm run build

FROM node:24-bookworm-slim AS runner
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3820 \
    HOSTNAME=0.0.0.0
RUN groupadd --gid 10001 agentpoly \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin agentpoly
COPY --from=builder --chown=agentpoly:agentpoly /app/.next/standalone ./
COPY --from=builder --chown=agentpoly:agentpoly /app/.next/static ./.next/static
USER 10001:10001
EXPOSE 3820
CMD ["node", "server.js"]

