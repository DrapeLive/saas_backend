
## Subscription and push rollout

The backend, Celery worker, and Celery Beat should run the same release. Set
`FIREBASE_CREDENTIALS_JSON` or supply a mounted
`FIREBASE_CREDENTIALS_PATH` using the service account for the Lable app's
Firebase project. Push delivery and the subscription deadline job use the
existing Redis broker. The Compose web container serves REST and the agent
order WebSocket through the ASGI server.

Apply the Django migrations against a database copy first. Back up the database
before production rollout. The Tally removal migrations remove integration
tables and obsolete fields while retaining company orders, invoices, and
payments. The subscription migration assigns existing active companies without
a subscription to Free. Review companies that are already above the Free plan's
limits before rollout.

Provide `GSTIN_API_KEY` to the backend if GST lookup is enabled. Both mobile
apps call the backend lookup endpoint. Deploy the mobile and web clients with
the backend so their plan, invoice, and payment displays match the API.

## Mobile sync rollout

Apply the PostgreSQL migrations and roll out the API, Celery worker, and Celery
Beat from the same release. Enable `MOBILE_SYNC_ENABLED=True` for those services
after verifying the migration. Redis brokers the publication and thumbnail jobs
and deduplicates thumbnail requests. The change journal and cursors are durable
in PostgreSQL. With the flag off, mobile builds continue using the existing REST
endpoints.

After the initial download, both mobile apps update their saved records on app
resume, pull-to-refresh, successful writes, and approximately once a minute while
foregrounded. Open orders and the last 90 days of completed orders are available
locally. The offline access window lasts seven days from the last successful
sync. Draft submission, business writes, older history, and live reports use the
server. The media cache stores thumbnails as they appear on screen and full-size
files as users open them, up to 256 MiB per app.
