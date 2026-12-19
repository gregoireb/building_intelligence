FROM node:20-alpine AS build

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .

ARG VITE_API_URL=http://backend:8000
ARG VITE_AUTH_ENABLED=false
ARG VITE_AUTH_MODE=
ARG VITE_OIDC_AUTHORITY=
ARG VITE_OIDC_CLIENT_ID=
ARG VITE_OIDC_SCOPE="openid profile email offline_access"
ENV VITE_API_URL=${VITE_API_URL} \
    VITE_AUTH_ENABLED=${VITE_AUTH_ENABLED} \
    VITE_AUTH_MODE=${VITE_AUTH_MODE} \
    VITE_OIDC_AUTHORITY=${VITE_OIDC_AUTHORITY} \
    VITE_OIDC_CLIENT_ID=${VITE_OIDC_CLIENT_ID} \
    VITE_OIDC_SCOPE=${VITE_OIDC_SCOPE}

RUN npm run build

# Runs as the unprivileged `nginx` user (uid 101) and listens on 8080: no root, no capability
# needed to bind a port below 1024. Pid and temp files live in /tmp.
FROM nginxinc/nginx-unprivileged:alpine

# Rendered to /etc/nginx/conf.d/default.conf by envsubst at container start (CSP origins).
COPY nginx.conf /etc/nginx/templates/default.conf.template
ENV CSP_API_ORIGIN=http://localhost:8000 \
    CSP_OIDC_ORIGIN=
COPY --from=build /app/dist /usr/share/nginx/html

USER 101

EXPOSE 8080

CMD ["nginx", "-g", "daemon off;"]
