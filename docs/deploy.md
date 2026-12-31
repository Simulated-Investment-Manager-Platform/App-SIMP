# Put SIMP online

```
visitor ──▶ Vercel (the website) ──/api/*──▶ Oracle server: Caddy ▶ API ▶ Postgres, Redis, worker
                                                              └─ data lake on disk, copied from
your computer ──▶ Cloudflare R2 (the data lake) ─────────────────┘
```

**Who can do what**

| | Look at every page | Download, start runs, change settings |
|---|---|---|
| Visitor | yes | no |
| GitHub user in `SIMP_ALLOWED_USERS` | yes | by role: viewer (download), researcher (runs, reviews, policy), admin (users, delete) |

The API enforces this, not only the website. Turning downloads off removes the export feature for
visitors; it cannot stop someone from copying figures that a page shows them.

Free limits (checked December 2026): Oracle gives 2 ARM cores, 12 GB RAM and 200 GB of disk;
R2 gives 10 GB of storage. Vercel's free plan is for non-commercial use.

## 1. Create the Oracle server

1. Sign up at [oracle.com/cloud/free](https://www.oracle.com/cloud/free/). The home region cannot be
   changed later, and free storage only works there. Pick one close to your visitors.
2. **Compute → Instances → Create instance**:
    - Image: **Ubuntu 24.04** (the ARM / aarch64 build)
    - Shape: **Ampere → VM.Standard.A1.Flex**, **2 OCPU**, **12 GB** memory
    - Networking: create a new virtual cloud network, and assign a public IPv4 address
    - SSH keys: upload your public key (`~/.ssh/id_ed25519.pub`)
    - Boot volume: custom size, **150 GB**
   "Out of capacity" means the region has no free machines at that moment. Try another
   availability domain, or again later.
3. Open the web ports. On the instance page open its subnet, then the default security list, and add
   two ingress rules: source `0.0.0.0/0`, protocol TCP, destination ports `80` and `443`.
4. On your computer, add the server to `~/.ssh/config`:

    ```
    Host simp-server
      HostName <public IP>
      User ubuntu
      IdentityFile ~/.ssh/id_ed25519
    ```

## 2. Create the R2 bucket

1. In the Cloudflare dashboard open **R2**, and create a bucket named `simp-lake`. Leave public access off.
2. Create an API token with **Object Read & Write**, limited to that bucket.
3. On your computer run `rclone config` and add a remote named `r2`: type `s3`, provider `Cloudflare`,
   then the access key, secret and endpoint that Cloudflare showed. When asked about advanced options,
   set `no_check_bucket = true`, because this token may not create buckets.
4. Upload the lake: `bash deploy/lake.sh push`

For the server, create a second token with **Object Read only**, and configure the same remote name there.

## 3. Create the website on Vercel

1. Sign in at vercel.com with GitHub and import the repository.
2. Set **Root Directory** to `frontend`.
3. Add the environment variable `SIMP_API_URL` = `https://<API host>`. With no domain of your own, the
   API host is the server's IP with dashes plus `.sslip.io`, for example `https://203-0-113-7.sslip.io`.
4. Deploy, and note the address Vercel gives you.

`SIMP_API_URL` is read when the site is built, so redeploy after changing it.

## 4. Create the GitHub sign-in app

GitHub → **Settings → Developer settings → OAuth Apps → New OAuth App**:

- Homepage URL: the Vercel address
- Authorization callback URL: `<Vercel address>/api/auth/callback`

## 5. Set up the server

```bash
git clone <repository URL> simp && cd simp
bash deploy/server-setup.sh     # then log out and back in
nano deploy/.env                # addresses, your GitHub username, the OAuth ID and secret
rclone config                   # the read-only R2 token, remote name r2
bash deploy/update.sh           # build and start
bash deploy/lake.sh pull        # download the lake and check every file
```

## 6. Copy the runs

```bash
# on your computer
bash deploy/db.sh dump
scp deploy/simp.dump simp-server:/srv/simp/backup/

# on the server
bash deploy/db.sh restore /srv/simp/backup/simp.dump
```

The copy leaves out the rows of `ledger_entry` (13 GB that no page reads) and `users`.

## Later

| To | Do this |
|---|---|
| Ship new code | push to GitHub (Vercel rebuilds the site), then `bash deploy/update.sh` on the server |
| Publish new data | `simp data pull` and `bash deploy/lake.sh push` on your computer, `bash deploy/lake.sh pull` on the server |
| Publish new runs | repeat step 6. This **replaces** the server's runs, including any started online |
| See what is wrong | `docker compose logs --tail 100 api` in `deploy/` on the server |

- Do large multi-PM runs on your computer and publish them. The server runs one job at a time and has
  12 GB of memory for everything.
- The server has no WRDS or BMLL credentials, so it cannot pull data. T2 runs work only for days whose
  minute bars are already in the lake.
- Oracle may reclaim a free machine that stays almost idle for seven days. Nothing is lost that is not
  also on your computer, except runs started online.
