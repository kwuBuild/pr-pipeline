FROM golang:1.23-bookworm AS go
FROM node:22-bookworm-slim AS node
FROM ghcr.io/astral-sh/uv:0.9.18 AS uv

FROM python:3.13-slim-bookworm
COPY --from=go /usr/local/go /usr/local/go
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=uv /uv /usr/local/bin/uv
RUN ln -s /usr/local/go/bin/go /usr/local/bin/go \
    && ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install --global pnpm@10.26.2 yarn@1.22.22
WORKDIR /app
