# Deploying Catalog Verifier to Azure (App Service, container)

Everything on the code side is already prepared: `Dockerfile`, `.dockerignore`,
and the app reads its database path from an environment variable. This page is
the launch checklist for the person with Azure access. Budget: ~$15–30/month
(B1 plan + a few GB of storage).

## 0. Sanity check locally (optional, 5 min)

```
docker build -t catalog-verifier .
docker run --rm -p 8000:8000 --env-file .env catalog-verifier
# open http://localhost:8000 — the app should load
```

## 1. Create the resources (portal, once)

In one resource group (e.g. `rg-catalog-verifier`):

1. **Container Registry** (ACR), Basic tier — holds the app image.
2. **Storage account** → **File share** named `cvdata`, a few GB — holds
   `catalog_verifier.db` so it survives redeploys.
3. **Web App** → Publish: **Container**, OS: Linux, plan **B1**.

## 2. Build and push the image

From a machine with Docker and the repo checked out:

```
az acr login --name <registry>
docker build -t <registry>.azurecr.io/catalog-verifier:latest .
docker push <registry>.azurecr.io/catalog-verifier:latest
```

Point the Web App at this image (Deployment Center → Registry: your ACR).

## 3. Mount the file share

Web App → Configuration → **Path mappings** → New Azure Storage Mount:

- Storage account / share: the `cvdata` share from step 1
- Mount path: `/data`

## 4. App settings (environment variables)

Web App → Configuration → Application settings. Copy every variable the team's
`.env` has (names are in `.env.example`: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`AMZ_*`, `MONDAY_API_TOKEN`, …) and add these container-specific ones:

| Setting | Value | Why |
|---|---|---|
| `CATALOG_DB_PATH` | `/data/catalog_verifier.db` | DB lives on the mounted share, not inside the container |
| `CATALOG_DB_JOURNAL` | `DELETE` | SQLite WAL mode does not work on network storage |
| `WEBSITES_PORT` | `8000` | The container listens on 8000 |

## 5. Keep the existing history (optional)

To carry over the runs/verdicts accumulated so far, upload the current
`catalog_verifier.db` from the old host machine into the `cvdata` share
(portal → storage account → File shares → Upload) **before** first start.
Starting with no file is also fine — the app creates an empty database.

## 6. Lock it down and switch on

- **Authentication** → Add identity provider → **Microsoft** → require
  authentication. Only company accounts can open the app (same effect as the
  old Dev Tunnels login, no personal credentials involved).
- Scale: **1 instance, always**. Do not scale out — the app is single-process
  by design (SQLite + in-memory run state). Turn **Always On** = On.
- Health probe path, if asked: `/api/health`.

## 7. Day-2 basics

- **Logs:** Web App → Log stream (this replaces "the terminal window on
  someone's laptop").
- **New version:** build + push the image again, then Restart the Web App.
  (A GitHub Action can automate this later — merge to main → auto-deploy.)
- **Rollback:** push the previous image tag and Restart.
- **Backup:** the whole database is one file on the `cvdata` share; snapshot
  or copy it on whatever schedule feels right.
