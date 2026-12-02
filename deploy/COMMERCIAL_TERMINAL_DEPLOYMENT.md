# Deploy the commercial APEX TERMINAL

Run Caddy on the APEX Control Center host. Public customers use the Caddy HTTPS hostname. The owner and team viewers continue to use loopback or private Tailscale Serve. Keep Python bound to `127.0.0.1:8765` and keep Tailscale Funnel off.

## 1. Check the origin

1. Deploy a Control Center release containing the Wave 42-A licensed wire firewall (PR #398) and an owner-only seat issuance endpoint. On the private origin, the Seat Manager needs `POST /api/viewer/add` to accept `{name, role, edition}` and return `ok`, the seat ID, and the saved role or edition. It also uses the existing owner-only `GET /api/phone` to list seats and resolve link URLs, and the `phone` remove action for revocation. The phone list must include the role or edition for commercial seats. Legacy records without either field display as team viewers.
2. Confirm issuance on staging before publishing the public hostname. PR #398 provides the read firewall and revocation behavior. `POST /api/viewer/add` is live on `apex/app/server.py` since Wave 44-E (PR #410): owner-only (a team or licensed link gets 403, and a licensed link's POSTs are refused), it takes `{name, role, edition}` and returns `ok`, the seat ID and the saved role or edition. Deploy a release that includes PR #410 before issuing seats; an older origin still answers that issuance is unavailable.
3. In the private Control Center, open **System → Phones and alerts** and turn on phone access through Tailscale Serve. Record the exact DNS hostname shown there. Restrict access with the tailnet's device and user policy. Keep the owner link and owner cookie on the private hostname.

## 2. Start the dedicated public Caddy service

1. Point the public Terminal hostname's DNS at the Caddy machine. Publish each address family only where Caddy is reachable. Open inbound TCP 80 and 443 to Caddy, and keep port 8765 private. Install the official Caddy package and preserve its service data directory for automatic certificate renewal. [Caddy installation](https://caddyserver.com/docs/install) · [Automatic HTTPS](https://caddyserver.com/docs/automatic-https)
2. On a Linux host with the official dedicated `caddy.service`, run the following in Bash from the repo root. Enter bare DNS hostnames at the prompts. Use the exact private Tailscale hostname shown in step 1 for the origin Host header so APEX accepts it and issues Secure, host-scoped cookies at the public edge.

   ```bash
   read -r -p 'Public Terminal DNS hostname: ' APEX_TERMINAL_DOMAIN
   read -r -p 'Private APEX Tailscale DNS hostname: ' APEX_TERMINAL_ORIGIN_HOST
   export APEX_TERMINAL_DOMAIN APEX_TERMINAL_ORIGIN_HOST
   export APEX_TERMINAL_UPSTREAM=127.0.0.1:8765

   curl --fail --silent --show-error -H "Host: ${APEX_TERMINAL_ORIGIN_HOST}" \
     "http://${APEX_TERMINAL_UPSTREAM}/api/ping"
   caddy validate --config deploy/caddy_apex_terminal.Caddyfile --adapter caddyfile
   ```

3. Install the validated config and service environment. These variables contain routing information only.

   ```bash
   sudo install -m 0644 deploy/caddy_apex_terminal.Caddyfile /etc/caddy/Caddyfile
   sudo install -d /etc/systemd/system/caddy.service.d
   sudo tee /etc/systemd/system/caddy.service.d/apex-terminal.conf >/dev/null <<EOF
   [Service]
   Environment="APEX_TERMINAL_DOMAIN=${APEX_TERMINAL_DOMAIN}"
   Environment="APEX_TERMINAL_ORIGIN_HOST=${APEX_TERMINAL_ORIGIN_HOST}"
   Environment="APEX_TERMINAL_UPSTREAM=${APEX_TERMINAL_UPSTREAM}"
   EOF
   sudo systemctl daemon-reload
   sudo systemctl enable caddy
   sudo systemctl restart caddy
   ```

   The template disables Caddy's admin API. For updates, validate with the same environment and restart Caddy in a maintenance window. Keep request logging disabled or strip full request URIs, cookies, and auth headers at every layer. Seat redemption puts a credential in the URL query string.

### Docker Compose quickstart (`commercial-terminal` profile)

On a Docker host, the `commercial-terminal` profile starts **both** the loopback `app` container and `caddy-terminal` together (deriving `APEX_TERMINAL_UPSTREAM` automatically from `${APEX_APP_PORT:-8766}`). Open inbound ports 80 and 443 **only** for this profile (all other APEX profiles require zero inbound ports):

```bash
sudo ufw allow 80,443/tcp
```

Set the host identity, loopback port, public Terminal domain, and **non-loopback** private Tailscale DNS hostname in `deploy/.env` (`caddy-terminal` refuses to start with exit `2` if `APEX_TERMINAL_DOMAIN` is empty or if `APEX_TERMINAL_ORIGIN_HOST` is empty, `127.0.0.1*`, or `localhost*`):

```bash
cat >> deploy/.env <<'EOF'
APEX_HOST_ID=tokyo-1
APEX_APP_PORT=8766
APEX_TERMINAL_DOMAIN=terminal.example.com
APEX_TERMINAL_ORIGIN_HOST=tokyo-1.tailnet.ts.net
EOF

docker compose -f deploy/compose.yml --profile commercial-terminal up -d app caddy-terminal
```

4. From outside the tailnet, set `APEX_TERMINAL_DOMAIN` to the same public hostname and run these probes after the certificate is issued.

   ```bash
   base="https://${APEX_TERMINAL_DOMAIN}"
   curl --fail --silent --show-error --dump-header - "${base}/api/ping"
   for path in /api/admin/control-plane /api/controls /api/control /api/phone /api/viewer/add \
       /api/mainnet /api/account/raw /api/logs /api/audit /api/services /api/shutdown \
       /reports/ /tearsheet.html /api/not-allowlisted; do
     printf '%s %s\n' "$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' "${base}${path}")" "$path"
   done
   curl --silent --show-error --output /dev/null --write-out '%{http_code}\n' \
     --request POST "${base}/api/ping"
   ```

   Expect `200` and HSTS, CSP, `nosniff`, and `DENY` headers on ping. Each denied path and the POST should return `403`. Test that private Admin access still works from an owner session on the tailnet. A public `421` indicates an upstream Host mismatch or private Serve is off.

The public API allowlist is exactly `/api/ping`, `/api/candles`, `/api/depth`, `/api/options`, `/api/stream`, `/api/apex2`, and `/api/overview`. Ping is unauthenticated. All other API requests require a valid credential and return the Terminal keep-list projection. Caddy forces the Terminal edition, downgrades owner HTML to viewer, and forwards live SSE without buffering. Browser links use `/v2/`. The classic shell, root service worker, and legacy `/static/` icon paths are outside the public allowlist, so use a regular browser tab or bookmark for commercial access.

## 3. Issue and revoke seats

1. Open **Admin → Commercial APEX TERMINAL Seat Manager** from the private owner session. Enter a unique name per recipient. Keep the default **APEX TERMINAL** role for commercial customers or select **Team Read-Only** for private team members.
2. For commercial seats, enter the public Caddy DNS hostname in **Public Terminal hostname** and click **Issue Commercial Terminal Seat**. Use **Copy seat URL** after the server confirms the role and returns a usable link. Check that it opens the public hostname in a separate browser profile. In a browser that opens with the Prime edition selected, choose **APEX TERMINAL** in the edition switcher. For team viewers, distribute the private Tailscale link.
3. Treat each link as a bearer credential. Deliver it privately to its recipient and keep it out of tickets, logs, shared documents, and analytics. Each seat has its own credential and can be revoked independently. The public API serves the same public market projection to every tenant.
4. Click **Revoke** on the corresponding seat on the private Admin page. The next new authenticated request is denied after a successful revoke. PR #398 checks each credential and its role in a single registry snapshot, so removal cannot downgrade a licensed credential to a team credential mid-check. Existing SSE connections close on their next authorization check. Previously received data stays on the recipient's device.

## 4. Check SDK health with a test seat

Run this from an unprivileged terminal outside the tailnet. Enter only the test seat's `t` value at the prompt. Passing the token via `getpass` keeps it out of shell history and uses the SDK's request header authentication.

```bash
python - <<'PY'
from getpass import getpass
from os import environ
from apex.app.client_sdk import ApexClientConfig, TerminalEditionClient

base_url = "https://" + environ["APEX_TERMINAL_DOMAIN"]
client = TerminalEditionClient(ApexClientConfig(base_url=base_url, token=getpass("Test seat credential: ")))
print("Public ping:", client.ping()["version"])
movers = client.get_market_movers()
print("Authenticated market snapshot:", movers["of"], "markets")
PY
```

After revoking the test seat, repeat the check. Public ping should succeed and the authenticated snapshot should fail with HTTP `401`. If the public checks fail during rollout, stop the dedicated Caddy service to close commercial ingress and verify the private tailnet still works.

## 5. OpenAPI 3.1 Contract & Zero-Leakage Commercial Verification

- Verify the OpenAPI 3.1 contract (`docs/api/apex_terminal_openapi_3_1.json`) matches the exact 7-endpoint public read-only Terminal surface using `apex.app.client_sdk.verify_openapi_contract(...)` (Python) or `verifyOpenApiContract(...)` in `sdks/apex-terminal-js/index.mjs` (Node/TS).
- Validate any commercial white-label theme overrides with `apex.app.licensing.validate_white_label_theme(...)` (strict CSP `'self'`, hex-only CSS variables, rejecting `url(http...)`, `<script>`, `javascript:`, and CSS injection).
- Generate deterministic SHA-256 sealed DDQ packs (`apex.app.ddq_packager`) and zero-leakage Monthly LP statements (`apex.app.lp_monthly_report`) offline without opening secret files.
