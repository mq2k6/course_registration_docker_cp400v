proxy_http_version 1.1;
proxy_set_header Connection "";
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_connect_timeout 2s;
proxy_read_timeout 15s;
# If a replica is down, retry the request on another one. nginx never retries POST/PATCH/DELETE
# (non-idempotent) here, so an enrollment is never submitted twice by the proxy.
proxy_next_upstream error timeout http_502;
proxy_next_upstream_tries 3;
