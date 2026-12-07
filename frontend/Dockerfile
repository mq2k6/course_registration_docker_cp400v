# Presentation tier: static UI + reverse proxy / load balancer.
# Official NGINX "unprivileged" image: runs as a non-root user and listens on 8080.
FROM nginxinc/nginx-unprivileged:1.28-alpine

COPY --chown=101:101 nginx.conf /etc/nginx/conf.d/default.conf
COPY --chown=101:101 proxy_params.inc /etc/nginx/conf.d/proxy_params.inc
COPY --chown=101:101 public/ /usr/share/nginx/html/

USER 101
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --retries=3 CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
