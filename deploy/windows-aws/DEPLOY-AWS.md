# Deploying plaid-mcp on AWS (Windows + ALB)

A step-by-step walkthrough for exposing your Plaid accounts to Claude as a
remote MCP connector, using **the same AWS Windows instance and Application
Load Balancer (ALB) as the MSSQL MCP server**. It follows the same pattern as
that deployment's `DEPLOY-AWS.md`:

- the MCP server runs as a Windows Service (NSSM) on the instance,
- the ALB is the public HTTPS front door, restricted to Anthropic's IP ranges,
- Claude authenticates with a **secret in the URL path** and the connector is
  registered as **"No authentication"**.

Each step says *where* you do it (your laptop, the instance, the AWS console,
the Plaid dashboard or Claude) and *what you should see* when it worked. Allow
about 1½–2 hours for a first run, most of it in the AWS console.

> **Security up front.** This server is **read-only**: it has no tools that move
> money or change bank accounts. But it can read every account you link, and it
> can unlink them (`remove_institution_tool`). The path secret is the only
> credential between the internet and that data, so treat it like a banking
> password. See §16.

---

## Contents

1. [How it fits together](#1-how-it-fits-together)
2. [What you need before you start](#2-what-you-need-before-you-start)
3. [Step 1 — Plaid dashboard: keys and access](#3-step-1--plaid-dashboard-keys-and-access)
4. [Step 2 — Put the patched code in your GitHub fork](#4-step-2--put-the-patched-code-in-your-github-fork)
5. [Step 3 — Install the tools on the instance](#5-step-3--install-the-tools-on-the-instance)
6. [Step 4 — Get the code onto the instance](#6-step-4--get-the-code-onto-the-instance)
7. [Step 5 — Generate the path secret](#7-step-5--generate-the-path-secret)
8. [Step 6 — Install the Windows Service (Sandbox)](#8-step-6--install-the-windows-service-sandbox)
9. [Step 7 — AWS: security group, target group, listener rule](#9-step-7--aws-security-group-target-group-listener-rule)
10. [Step 8 — Certificate and DNS](#10-step-8--certificate-and-dns)
11. [Step 9 — Test from outside, then register in Claude](#11-step-9--test-from-outside-then-register-in-claude)
12. [Step 10 — Sandbox test: link a fake bank](#12-step-10--sandbox-test-link-a-fake-bank)
13. [Step 11 — Switch to Production and link the Amex US Gold](#13-step-11--switch-to-production-and-link-the-amex-us-gold)
14. [Operations](#14-operations)
15. [Troubleshooting](#15-troubleshooting)
16. [Security notes](#16-security-notes)

---

## 1. How it fits together

```
Claude  (Anthropic's cloud)
   │
   │  HTTPS 443   POST https://plaid.yourdomain.com/mcp/<secret>
   ▼
 ALB  (existing; public subnets, Anthropic-IP allowlist, TLS 1.3)       sg-alb
   │
   ├── Host: mcp.yourdomain.com    → target group :3000 → MssqlMcpServer  (unchanged)
   │
   └── Host: plaid.yourdomain.com  → target group :3001 → PlaidMcpServer  (new)
                                                    │
 Windows instance (existing, private subnet)        │                     sg-mcp
   └── PlaidMcpServer  Python service, port 3001 ◄──┘
          │   C:\plaid-mcp            code + Python environment
          │   C:\plaid-mcp-data\…     plaid.db  (Plaid access tokens, cached transactions)
          │
          └── HTTPS outbound → Plaid API (production.plaid.com / sandbox.plaid.com)
```

What's new compared with the SQL deployment:

| Item | SQL server (existing) | Plaid server (new) |
|---|---|---|
| Service name | `MssqlMcpServer` | `PlaidMcpServer` |
| Port | 3000 | **3001** |
| Hostname | `mcp.yourdomain.com` | **`plaid.yourdomain.com`** |
| Target group | existing | **new**, port 3001 |
| ALB | existing | **same ALB**, one new listener rule |
| Anthropic IP allowlist | on `sg-alb` | **nothing to change**, same ALB |
| Path secret | its own | **a new, different one** |
| Runtime | Node.js | Python (installed by `uv`, kept inside the repo folder) |

How authentication works: the server only answers on `/mcp/<secret>`. Any
other path, including `/mcp` and `/mcp/<wrong secret>`, gets **404**. It never
answers 401, because a 401 makes Claude's connector try OAuth and fail with
"Couldn't reach the MCP server". `/health` is open (it returns
`{"status": "ok"}` and nothing else) so the ALB can check the service.

---

## 2. What you need before you start

**Already in place from the SQL deployment** (check each one):

- [ ] The Windows instance, reachable over RDP.
- [ ] NSSM installed on it (`nssm version` works in PowerShell).
- [ ] The ALB with an HTTPS :443 listener, security group `sg-alb`, Anthropic
      IP allowlist, idle timeout 300 s, access logs to S3.
- [ ] The instance's security group `sg-mcp`.
- [ ] Your domain's DNS (Route 53 or elsewhere).

**New:**

- [ ] A Plaid account with a **client ID**, a **Sandbox secret** and a
      **Production secret** (§3).
- [ ] A GitHub account (for the fork, §4).
- [ ] The patch file `plaid-mcp-hardening.patch`
      (it also contains this guide and `install-service.ps1`).

**Write these down as you go** (in your password manager):

| What | Example | Where it's used |
|---|---|---|
| Plaid client ID | `64f…` | §8, §13 |
| Plaid Sandbox secret | `a1b…` | §8 |
| Plaid Production secret | `c2d…` | §13 |
| Plaid path secret (new) | 64 hex characters | §8, §11, §13 |
| Hostname | `plaid.yourdomain.com` | §10, §11 |
| VPC CIDR | `10.0.0.0/16` | §8 |

---

## 3. Step 1 — Plaid dashboard: keys and access

*Where: your browser, at <https://dashboard.plaid.com>.*

1. Sign in.
2. Go to **Developers → Keys**.
3. Copy the **client_id**.
4. Copy the **Sandbox** secret.
5. Copy the **Production** secret. If there's no Production secret yet, your
   account doesn't have Production access: use the dashboard's
   **Get production access** (or "Request access") flow. You can do §4–§12
   with Sandbox while you wait.

Things to check in the dashboard before you link a real card:

- **Products.** This deployment needs **Transactions**, and optionally
  **Liabilities** (card balance, statement and payment details). Both should
  show as enabled for Production.
- **American Express uses OAuth in Plaid.** For OAuth institutions, Plaid
  normally requires your **Application profile** and **Company profile** to be
  completed in the dashboard before Production linking works, and some
  institutions also need a registration step that can take a few days. If the
  dashboard shows an "OAuth institutions" or "Institution registration"
  page, check that American Express is listed as enabled. If linking the Amex
  fails in §13, this is the first thing to check.
- **Limits.** New Plaid accounts often get a limited number of Production
  Items (linked logins). One Amex login is one Item.

> Plaid changes its dashboard from time to time, so the menu names above may
> differ slightly. The things you need are the same: client ID, two secrets,
> Transactions enabled, and Amex allowed in Production.

---

## 4. Step 2 — Put the patched code in your GitHub fork

*Where: your browser, then PowerShell on **your laptop** (the XPS).*

The original project (`t-rhex/plaid-mcp`) doesn't have the security fixes, so
you make your own copy (a "fork") and apply the patch to it. The instance will
then download your fork.

### 4.1 Fork the project

1. Go to <https://github.com/t-rhex/plaid-mcp> and sign in.
2. Click **Fork** (top right) → **Create fork**.
3. Your copy is now at `https://github.com/<your-username>/plaid-mcp`.
4. **Make it private** (recommended): in your fork, **Settings → General →**
   scroll to **Danger Zone → Change repository visibility → Make private**.
   (If GitHub doesn't allow a private fork, see the note at the end of §4.)

### 4.2 Check Git on your laptop

Open PowerShell and run:

```powershell
git --version
```

If it says "not recognized", install Git, then **close and reopen PowerShell**:

```powershell
winget install --id Git.Git -e
```

If you've never used Git on this laptop, tell it who you are (`git am` needs
this):

```powershell
git config --global user.name  "Michael Kraftman"
git config --global user.email "you@example.com"
```

### 4.3 Download your fork and apply the patch

1. Save the patch file to your **Downloads** folder.
2. In PowerShell (replace `<your-username>`):

   ```powershell
   cd $HOME
   git clone https://github.com/<your-username>/plaid-mcp.git
   cd plaid-mcp
   git log -1 --oneline
   ```

   The last command must show **`a601da9`**, the version the patch was written
   against. If it shows something else, the author has changed the code since:
   stop and ask before going on.

3. Create a branch called `hardening` and apply the patch to it:

   ```powershell
   git checkout -b hardening
   git am "$HOME\Downloads\plaid-mcp-hardening.patch"
   ```

   The patch file holds two changes, so you should see two lines:

   ```
   Applying: Enforce auth in HTTP mode; request 2 years of history; return richer Plaid fields
   Applying: Add Windows/AWS deployment guide and service installer
   ```

   If you see `patch does not apply`, run `git am --abort` and ask.

4. Upload the branch to your fork:

   ```powershell
   git push -u origin hardening
   ```

   A browser window may ask you to sign in to GitHub. Afterwards your fork
   on GitHub has a `hardening` branch.

5. Optional but tidy: make `hardening` the default branch. In your fork:
   **Settings → General → Default branch → switch to `hardening`**.

> **If the fork can't be private:** that's fine for the code: it contains no
> secrets. All secrets are passed to the service at install time and stored
> only on the instance.

---

## 5. Step 3 — Install the tools on the instance

*Where: RDP into the Windows instance, then PowerShell.*

You need **Git** (to download the code) and **uv** (which installs Python and
the project's libraries). NSSM is already there from the SQL deployment.

```powershell
winget install --id Git.Git -e
winget install --id astral-sh.uv -e
```

Then **close PowerShell and open a new elevated one** (right-click
PowerShell → **Run as administrator**), so the new programs are on the PATH.
Check:

```powershell
git --version     # git version 2.x
uv --version      # uv 0.x
nssm version      # NSSM 2.24 …
```

> You don't need to install Python yourself. `install-service.ps1 -Build`
> has uv download Python 3.12 into `C:\plaid-mcp\.uv-python`, inside the
> project folder. That way the service (which runs as LocalSystem) never
> depends on anything in your user profile.

---

## 6. Step 4 — Get the code onto the instance

*Where: the same elevated PowerShell on the instance.*

```powershell
cd C:\
git clone --branch hardening https://github.com/<your-username>/plaid-mcp.git C:\plaid-mcp
cd C:\plaid-mcp
git log -1 --oneline
```

The last line should show `Add Windows/AWS deployment guide and service
installer`, not `a601da9`. If your fork is private, `git clone` will ask you to sign in
to GitHub in a browser window first.

> ⚠️ **Use a plain local folder** such as `C:\plaid-mcp`, **not** a
> Dropbox-synced folder. A sync client rewriting files under a running service
> causes file-lock errors, the same problem you hit with the SQL server.

Allow the install script to run. Files that came from the internet are marked
as downloaded, and PowerShell blocks unsigned scripts by default:

```powershell
Get-ChildItem C:\plaid-mcp\deploy\windows-aws\*.ps1 | Unblock-File
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned   # answer Y
```

(If you already did `Set-ExecutionPolicy` for the SQL deployment, that part is
already done.)

---

## 7. Step 5 — Generate the path secret

*Where: PowerShell on the instance.*

```powershell
$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
-join ($bytes | ForEach-Object { '{0:x2}' -f $_ })
```

This uses Windows' cryptographic random generator. The result is 64
characters of 0–9 and a–f. (Node gives the same with
`node -e "console.log(require('crypto').randomBytes(32).toString('hex'))"`.)

**Save it in your password manager as "Plaid MCP path secret".** It must be
**different** from the SQL server's secret, so that leaking one doesn't expose
the other. It becomes part of your connector URL:
`https://plaid.yourdomain.com/mcp/<secret>`.

---

## 8. Step 6 — Install the Windows Service (Sandbox)

*Where: elevated PowerShell on the instance.*

Start with **Sandbox** (fake banks, fake data). You'll switch to Production
in §13, once everything works end to end.

```powershell
cd C:\plaid-mcp\deploy\windows-aws

.\install-service.ps1 -Build `
    -AuthToken     "<your 64-char path secret>" `
    -PlaidClientId "<your Plaid client_id>" `
    -PlaidSecret   "<your Plaid SANDBOX secret>" `
    -PlaidEnv      sandbox `
    -DataDir       "C:\plaid-mcp-data\sandbox" `
    -VpcCidr       "<your VPC CIDR, e.g. 10.0.0.0/16>"
```

What each part means:

| Parameter | Meaning |
|---|---|
| `-Build` | Download Python and the libraries into `C:\plaid-mcp\.venv`. Needed the first time and after every code update. Takes 1–3 minutes. |
| `-AuthToken` | The path secret from §7. |
| `-PlaidClientId`, `-PlaidSecret` | From the Plaid dashboard (§3). The secret must match `-PlaidEnv`. |
| `-PlaidEnv` | `sandbox` now; `production` in §13. |
| `-DataDir` | Where `plaid.db` lives. A separate folder for Sandbox keeps test data away from your real data. The script locks it to SYSTEM and Administrators. |
| `-VpcCidr` | Opens Windows Firewall port 3001 to your VPC only. **Leave it out and the ALB health check will fail**, because Windows blocks inbound connections by default. Find your VPC CIDR in the AWS console under **VPC → Your VPCs → IPv4 CIDR**. |

Optional parameters (defaults are fine): `-Port 3001`,
`-ServiceName PlaidMcpServer`, `-CountryCodes US`,
`-Products transactions`, `-OptionalProducts liabilities`,
`-DaysRequested 730`.

**What you should see** at the end:

```
==> Starting and verifying
  OK  GET /health -> 200
  OK  POST /mcp/<wrong secret> -> 404 (rejected, as it should be)
  OK  POST /mcp/<your secret> -> 200 (MCP handshake works)

Status:   Running
Listens:  0.0.0.0:3001
Data:     C:\plaid-mcp-data\sandbox\plaid.db
Logs:     C:\plaid-mcp\logs
Connector URL: https://<your hostname>/mcp/<the AuthToken you passed in>

Done.
```

The script tests the authentication itself: if a wrong secret were accepted,
it would stop with an error instead of finishing.

> **Where are the secrets stored?** In the service's registry key
> (`HKLM\SYSTEM\CurrentControlSet\Services\PlaidMcpServer\Parameters`),
> readable only by administrators. That's the same as the SQL server.

> **Domain controller note.** As with the SQL server, the service runs as
> LocalSystem by default. To run it under a constrained domain account
> instead, add `-ServiceUser "KRAFTMAN\svc_plaid" -ServicePassword "<pw>"`.
> That account needs only "log on as a service" (NSSM grants it) and is given
> access to the data folder automatically.

---

## 9. Step 7 — AWS: security group, target group, listener rule

*Where: the AWS console, in the same region as the ALB.*

### 9.1 Allow the ALB to reach port 3001

1. **EC2 → Security Groups** → select **`sg-mcp`** (the instance's group).
2. **Inbound rules → Edit inbound rules → Add rule**:
   - Type: **Custom TCP**
   - Port range: **3001**
   - Source: **Custom** → start typing `sg-` and choose **`sg-alb`** (the
     load balancer's security group itself, **not** an IP range)
   - Description: `Plaid MCP from ALB`
3. **Save rules.**

Leave the existing 3000 rule alone. Don't add anything to `sg-alb`: the
Anthropic IP allowlist on its 443 rule already covers the new hostname.

### 9.2 Create the target group

1. **EC2 → Target Groups → Create target group**.
2. **Basic configuration:**
   - Target type: **Instances**
   - Target group name: `plaid-mcp-3001`
   - Protocol: **HTTP**, Port: **3001**
   - IP address type: IPv4
   - VPC: the same VPC as the instance
   - Protocol version: **HTTP1**
3. **Health checks:**
   - Health check protocol: **HTTP**
   - Health check path: **`/health`**
   - Expand **Advanced health check settings**:
     - Port: **Traffic port**
     - Healthy threshold: **2**
     - Interval: **30** seconds
     - Success codes: **200**
4. **Next**. On **Register targets**: tick your Windows instance, check the port
   says **3001**, click **Include as pending below**, then **Create target group**.
5. Open the new target group → **Targets** tab. Within a minute or two the
   instance should show **healthy**. If it says **unhealthy**, see §15 (it's
   almost always the Windows Firewall or the `sg-mcp` rule).

### 9.3 Add a listener rule on the ALB

1. **EC2 → Load Balancers** → select your ALB → **Listeners and rules** tab.
2. Click the **HTTPS:443** listener → **Manage rules → Add rule**
   (in the older console: **View/edit rules → +**).
3. **Name:** `plaid-mcp`.
4. **Condition → Add condition → Host header**: `plaid.yourdomain.com`
   → **Confirm**.
5. **Action: Forward to target groups** → choose **`plaid-mcp-3001`**.
6. **Priority:** any number not already used, e.g. **10**.
7. **Create.**

Check the listener's rules list now shows:

| Priority | Condition | Action |
|---|---|---|
| 10 | Host is `plaid.yourdomain.com` | Forward to `plaid-mcp-3001` |
| Default | — | Forward to the SQL target group (unchanged) |

The ALB attributes you set for SQL (idle timeout 300 s, access logs to S3) are
per load balancer, so they already apply. Nothing to change.

---

## 10. Step 8 — Certificate and DNS

*Where: the AWS console (ACM and Route 53).*

### 10.1 Certificate

Check whether your existing certificate already covers the new name:

1. **Certificate Manager (ACM)** (same region as the ALB) → open the
   certificate the ALB uses.
2. Look at **Domains**. If it lists **`*.yourdomain.com`**, you're covered:
   skip to §10.2.

If not, request one for the new name:

1. **ACM → Request → Request a public certificate → Next.**
2. Fully qualified domain name: **`plaid.yourdomain.com`**.
3. Validation method: **DNS validation** (it renews automatically, unlike email).
4. **Request.** Open the new certificate. If your domain is in Route 53, click
   **Create records in Route 53 → Create records**. Otherwise, add the CNAME
   shown to your DNS provider.
5. Wait for **Status: Issued** (usually a few minutes).
6. Attach it to the ALB: **EC2 → Load Balancers → your ALB → Listeners and
   rules → HTTPS:443 → Certificates** tab → **Add certificate** → tick the
   new one → **Include as pending below → Add pending certificates**.

The ALB picks the right certificate for each hostname automatically (SNI), so
the SQL hostname keeps working with its existing certificate.

### 10.2 DNS record

**If your domain is in Route 53:**

1. **Route 53 → Hosted zones** → your domain → **Create record**.
2. Record name: `plaid`.
3. Record type: **A**.
4. Turn **Alias** on → Route traffic to: **Alias to Application and Classic
   Load Balancer** → your region → your ALB.
5. **Create records.**

**If your DNS is elsewhere:** create a **CNAME** for `plaid` pointing to the
ALB's DNS name (shown on the ALB's **Details** tab, like
`my-alb-123456.eu-west-2.elb.amazonaws.com`).

Check it resolves (from your laptop):

```powershell
Resolve-DnsName plaid.yourdomain.com
```

---

## 11. Step 9 — Test from outside, then register in Claude

### 11.1 Test from your laptop

The Anthropic IP allowlist blocks your own laptop, which is correct. To test,
**temporarily** add your IP:

1. Find your public IP: <https://checkip.amazonaws.com>.
2. **EC2 → Security Groups → `sg-alb` → Edit inbound rules → Add rule**:
   HTTPS, source `<your IP>/32`, description `TEMP Michael test`. Save.

Then, from your laptop:

```powershell
curl.exe https://plaid.yourdomain.com/health
# {"status": "ok"}

curl.exe -s -o NUL -w "%{http_code}`n" -X POST https://plaid.yourdomain.com/mcp/wrong `
    -H "Content-Type: application/json" -d "{}"
# 404
```

What the results mean:

| Result | Meaning |
|---|---|
| `{"status": "ok"}` and `404` | The ALB, certificate, DNS and authentication all work. |
| Hangs, then times out | Security group: check your temporary rule on `sg-alb`. |
| TLS or certificate error | The certificate doesn't cover `plaid.yourdomain.com` (§10.1). |
| `502` / `503` | Target unhealthy (§9.2, §15). |
| You get the SQL server's response | The listener rule's host header is wrong (§9.3). |

### 11.2 Test with the MCP Inspector

On your laptop:

```powershell
npx @modelcontextprotocol/inspector
```

In the browser window that opens:

1. **Transport Type: Streamable HTTP**.
2. **URL:** `https://plaid.yourdomain.com/mcp/<your path secret>`.
3. No authentication or headers.
4. **Connect → List Tools.** You should see 24 tools, including
   `link_account`, `complete_linking`, `sync_transactions_tool`,
   `get_transactions_tool` and `get_liabilities_tool`.

**Now remove the temporary `sg-alb` rule** for your IP.

### 11.3 Register in Claude

In Claude (web or desktop): **Customize → Connectors → `+` → Add custom
connector**, the same place you added the SQL connector.

| Field | Value |
|---|---|
| Name | `Plaid US` |
| URL | `https://plaid.yourdomain.com/mcp/<your path secret>` |
| Authentication | **No authentication** |

Don't look for a headers field: the secret is in the URL. Then enable the
connector in a chat with the **`+` → Connectors** menu.

---

## 12. Step 10 — Sandbox test: link a fake bank

*Where: a new Claude chat with the Plaid US connector enabled.*

1. Ask: **"Use Plaid to link a new account."**
   Claude calls `link_account` and gives you a Plaid link.
2. Open the link. Pick any test bank (e.g. "First Platypus Bank") and sign in
   with **username `user_good`, password `pass_good`**. If asked for a code,
   use `1234`.
3. When Plaid says you're done, tell Claude **"I've finished linking."**
   Claude calls `complete_linking` with the link token.
4. Ask: **"Sync my Plaid transactions, then show me 5 recent ones with all
   fields."** The first sync can take up to a minute while Plaid prepares
   the history.
5. Check the results include the richer fields from the patch:
   `transaction_id`, `authorized_date`, `merchant_name`,
   `original_description`, `merchant_entity_id`, `category` /
   `subcategory`, `category_confidence`, `counterparties`, `location`.
   (Sandbox data doesn't fill every field.)

If this all works, the whole chain works: Claude → ALB → service → Plaid.

---

## 13. Step 11 — Switch to Production and link the Amex US Gold

*Where: elevated PowerShell on the instance, then Claude.*

> ⚠️ **Important: history length is fixed when you link.** Plaid sets how far
> back it fetches when an account is first linked, and you can't change it
> afterwards. This patched version asks for **730 days (2 years)**. Only link
> the Amex **after** the patched service is running in Production.

1. Re-run the installer with your **Production** secret and a **separate**
   data folder (no `-Build` needed, since the code hasn't changed):

   ```powershell
   cd C:\plaid-mcp\deploy\windows-aws

   .\install-service.ps1 `
       -AuthToken     "<the same path secret>" `
       -PlaidClientId "<your Plaid client_id>" `
       -PlaidSecret   "<your Plaid PRODUCTION secret>" `
       -PlaidEnv      production `
       -DataDir       "C:\plaid-mcp-data\production" `
       -VpcCidr       "<your VPC CIDR>"
   ```

   Using the same path secret means the connector URL in Claude doesn't change.
   The separate data folder means the fake Sandbox accounts don't appear in
   Production (Sandbox links don't work against Production anyway).

2. In Claude: **"Use Plaid to link a new account."** Open the link, search for
   **American Express**, and sign in with your Amex US login. Amex will show its
   own consent screen: approve access to the Gold card.

3. Tell Claude you've finished, then: **"Sync my Plaid transactions."**
   The first Production sync can take several minutes while Plaid fetches 2
   years of history. If Claude says it's still in progress, wait a few minutes
   and ask it to sync again.

4. Check how far back it goes: **"What's the earliest Amex transaction you can
   see?"** You should get about 2 years, subject to what Amex provides. If you
   only get about 90 days, the account was linked without the patch
   (see §15).

5. When you're happy with Production, delete the Sandbox data:

   ```powershell
   Remove-Item -Recurse C:\plaid-mcp-data\sandbox
   ```

---

## 14. Operations

**Service commands** (elevated PowerShell):

```powershell
nssm status  PlaidMcpServer
nssm restart PlaidMcpServer
nssm stop    PlaidMcpServer
nssm edit    PlaidMcpServer      # GUI: environment variables, account, restart policy

Get-Content C:\plaid-mcp\logs\plaid-mcp-err.log -Tail 50 -Wait   # live log (Ctrl+C to stop)
```

The logs are rotated at 10 MB. Start-up messages and errors go to
`plaid-mcp-err.log`; one line per request goes to `plaid-mcp-out.log`.

**Keeping transactions up to date.** The server pulls from Plaid when asked
(`sync_transactions_tool`); it doesn't receive updates automatically. Ask
Claude to sync before you work with recent transactions, or include a sync
step in any scheduled task.

**Update the code** (after you change your fork):

```powershell
cd C:\plaid-mcp
git pull
cd deploy\windows-aws
.\install-service.ps1 -Build -AuthToken "<secret>" -PlaidClientId "<id>" `
    -PlaidSecret "<production secret>" -PlaidEnv production `
    -DataDir "C:\plaid-mcp-data\production" -VpcCidr "<cidr>"
```

`-Build` stops the service, rebuilds, reinstalls and checks it. Your linked
accounts are kept: they're in the data folder, which the script never deletes.

**Rotate the path secret** (do this immediately if it's ever exposed):

1. Generate a new one (§7).
2. Re-run `install-service.ps1` with the new `-AuthToken` (other parameters
   unchanged).
3. In Claude, **remove** the connector and **add it again** with the new URL.
   Custom connectors can't be edited in place.

**Rotate the Plaid secret:** in the Plaid dashboard, **Developers → Keys →
Rotate** the Production secret, then re-run `install-service.ps1` with the new
`-PlaidSecret`. Linked accounts keep working.

**Back up `plaid.db`.** It holds your Plaid access tokens, so if you lose it,
you'd have to link the Amex again (and Plaid would fetch history afresh). If you
back it up, keep the backup encrypted: anyone who has the file **and** your
Plaid secret can read your accounts.

```powershell
nssm stop PlaidMcpServer
Copy-Item C:\plaid-mcp-data\production\plaid.db "D:\Backups\plaid-$(Get-Date -f yyyyMMdd).db"
nssm start PlaidMcpServer
```

**Unlink an account:** ask Claude to list linked institutions, then remove the
one you want (`remove_institution_tool`). This tells Plaid to revoke access and
deletes the local data for it.

---

## 15. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `install-service.ps1` won't run: "not digitally signed" | Run the `Unblock-File` and `Set-ExecutionPolicy` lines in §6. |
| "This script requires to be run as Administrator" | Open PowerShell with **Run as administrator**. |
| `NSSM not found` / `uv not found` | Install it (§5), then open a **new** elevated PowerShell. |
| `src\plaid_mcp\auth.py is missing` | The instance has the original code, not your patched branch. `cd C:\plaid-mcp; git checkout hardening`, then re-run with `-Build`. |
| `uv sync failed` | Read the lines above the error. Usually a network problem reaching `pypi.org` or `github.com`. Retry. `--frozen` means it never changes library versions, so it won't fail because of an upstream update. |
| Script stops at `/health` within 30 seconds | The service crashed on start. The script prints the last lines of the log. Common causes: `PLAID_ENV must be one of…` (typo), or port 3001 already used (`netstat -ano | findstr :3001`). |
| Script says a wrong secret wasn't rejected | Don't expose the service. The patch isn't applied correctly; re-check §4 and §6. |
| Target **unhealthy** in the target group, but the script succeeded | Reachability. In order: (1) Windows Firewall: re-run the installer with `-VpcCidr`; (2) `sg-mcp` must allow 3001 from `sg-alb`; (3) health check path `/health`, port 3001, protocol HTTP. In CloudShell, `aws elbv2 describe-target-health --target-group-arn <arn>` shows the reason: `Target.Timeout` = firewall or security group, `[404]` = wrong path. |
| `curl` from your laptop hangs | The Anthropic allowlist is blocking you, which is expected. Add your IP temporarily (§11.1). |
| You get the SQL server instead of Plaid | Listener rule host header doesn't match exactly, or DNS points somewhere else. |
| TLS/certificate error | Certificate doesn't cover `plaid.yourdomain.com`, or it isn't attached to the listener (§10.1). |
| Claude: **"Couldn't reach the MCP server"** with an `ofid_…` reference | The connector was registered with an authentication type, or the URL is missing the secret. Register as **No authentication** with the full `/mcp/<secret>` URL. Test the URL with the MCP Inspector (§11.2). |
| Connector worked, then silently "disconnected"; 403s in the ALB access logs | Anthropic changed its outbound IP ranges. Update the allowlist on `sg-alb` (see the SQL deployment's §9). |
| `link_account` fails with an error mentioning Hosted Link | Hosted Link isn't enabled for your Plaid account. Check the Plaid dashboard or ask Plaid support to enable it. |
| Amex doesn't appear in Plaid's bank list, or fails after the Amex login screen | Production OAuth access for Amex isn't enabled yet (§3). Check the dashboard's OAuth/institution registration page. |
| `INVALID_API_KEYS` or similar from Plaid | The secret doesn't match `-PlaidEnv` (a Sandbox secret with `production`, or the reverse). |
| First sync returns nothing | Plaid is still fetching history after linking. Wait a few minutes and sync again. |
| Only ~90 days of history after linking | The account was linked by an unpatched version, or `-DaysRequested` was lower. Remove the institution and link it again with the patched service. |
| Sporadic 502s on long requests | ALB idle timeout is still 60 s; set it to 300 s (ALB → Attributes). |

---

## 16. Security notes

**What someone with your connector URL could do:** read balances, transactions,
liabilities and identity details for every linked account; link additional
accounts; and unlink accounts. They **could not** move money: the server never
calls Plaid's payment or transfer endpoints.

**Layers in place:**

- **Path secret** (64 hex characters), compared in constant time. A wrong or
  missing secret gets 404. The server refuses to start without a secret of at
  least 32 characters.
- **Anthropic IP allowlist** on `sg-alb`: only Anthropic's infrastructure can
  reach the endpoint at all. (Anthropic's outbound range is shared by all its
  customers, which is why the secret is still needed.)
- **Port 3001 reachable only from `sg-alb`**, and Windows Firewall limited to
  your VPC.
- **TLS 1.3** at the ALB.
- **Data folder locked** to SYSTEM and Administrators.

**Where the secrets are, and who can read them:**

| Secret | Stored in | Readable by |
|---|---|---|
| Path secret | Service registry key; **also in the ALB access logs** (it's in the URL) | Instance administrators; anyone with access to the S3 log bucket |
| Plaid client ID + secret | Service registry key | Instance administrators |
| Plaid access tokens | `plaid.db` (unencrypted SQLite) | SYSTEM and Administrators |

Keep the ALB log bucket private, and rotate the path secret if the logs are
ever exposed (§14).

**This runs on a domain controller.** A compromise of this service is a
foothold on the DC, as with the SQL server. The allowlist and path secret are
the main protection; running the service under a constrained domain account
(§8) reduces the damage if it's ever compromised. If this ever becomes more
than a personal network, move both MCP services to a member server.

**Plaid's own controls:** you can see and revoke every linked Item in the Plaid
dashboard, and revoke the connection from Amex's website (security/connected
apps settings). Either cuts off access even if the instance were compromised.
