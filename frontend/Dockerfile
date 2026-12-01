# Build stage: produce the optimized static bundle.
FROM node:24-alpine AS build
WORKDIR /app
COPY package*.json ./
RUN npm ci
COPY . .
# Bake unique placeholders for the runtime-config values; the entrypoint below
# replaces them with the real env at container start. Vite inlines VITE_* at
# BUILD time, so this is how one built image stays configurable per instance
# instead of needing a rebuild per operator.
#
# The defaults that actually apply in a running container are the shell
# defaults in docker-inject-env.sh, NOT the `|| 'Architecture Zero'` fallbacks
# in the TSX: esbuild constant-folds those away, because the placeholder it
# sees at build time is a truthy string. Change one, change the other.
ENV VITE_API_URL=__RT_VITE_API_URL__ \
    VITE_INSTANCE_NAME=__RT_VITE_INSTANCE_NAME__ \
    VITE_PRIMARY_COLOR=__RT_VITE_PRIMARY_COLOR__
RUN npm run build

# Runtime stage: serve the static bundle with nginx (no dev server).
# A STABLE nginx branch (an even minor), named by its branch, so a rebuild
# takes its patch releases and nothing else. A floating nginx:alpine is
# whatever image of that name the build host pulled last, and a host that
# never pulls again keeps building on it. A stable branch ends when the
# next is cut (about once a year): check nginx.org when you touch this.
# It runs as the nginx user (uid 101), never root (2026-11-30, trivy's
# DS-0002). The official image made unprivileged here, the way NGINX's own
# unprivileged build does it (the steps below): that build was used for a day
# and dropped, because its tag had not been rebuilt since 2026-10-19 (nginx
# 1.30.6) while the official stable shipped 1.30.7 and 1.30.8 with fixes
# (the weekly image scan, 2026-11-30). This server listens on 5173, which
# needs no privilege.
FROM nginx:1.30-alpine
# The build steps below run as root; the image runs as nginx after them.
USER root
# The base image's own packages, patched. The tag is rebuilt upstream on its
# own schedule, so an Alpine security fix released since its last rebuild is
# missing from it until the next one (the weekly image scan found libxml2's,
# 2026-11-21). The build stage above needs no such line: nothing from it but
# the bundle reaches this image.
RUN apk upgrade --no-cache
# Unprivileged, as nginxinc/nginx-unprivileged does it: no user directive (a
# non-root master cannot switch users), the pid and the temp files in /tmp,
# and the nginx user owns the cache and the config, which the image's
# entrypoint scripts write to.
RUN sed -i '/^user /d' /etc/nginx/nginx.conf \
    && sed -i -E 's,^pid[[:space:]]+[^;]+;,pid        /tmp/nginx.pid;,' /etc/nginx/nginx.conf \
    && printf '%s\n' 'proxy_temp_path /tmp/proxy_temp;' 'client_body_temp_path /tmp/client_temp;' \
       'fastcgi_temp_path /tmp/fastcgi_temp;' 'uwsgi_temp_path /tmp/uwsgi_temp;' 'scgi_temp_path /tmp/scgi_temp;' \
       > /etc/nginx/conf.d/00-unprivileged-temp.conf \
    && chown -R nginx:root /var/cache/nginx /etc/nginx \
    && chmod -R g+w /var/cache/nginx /etc/nginx
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
# The shared /api proxy directives, included by both API locations. Not a
# .conf, so nginx's conf.d glob never loads it on its own.
COPY api-proxy.inc /etc/nginx/conf.d/api-proxy.inc
# The image runs everything in /docker-entrypoint.d/ before starting nginx.
COPY docker-inject-env.sh /docker-entrypoint.d/40-inject-env.sh
# The start script rewrites the built files in place (sed -i writes a file
# beside each one), so the nginx user owns the whole tree.
RUN chmod +x /docker-entrypoint.d/40-inject-env.sh \
    && chown -R nginx:nginx /usr/share/nginx/html
USER nginx
EXPOSE 5173
