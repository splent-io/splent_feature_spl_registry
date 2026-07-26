# splent_feature_spl_registry

The marketplace's registry of software product lines. It owns which SPLs exist,
who owns each one, the DOI pointer to the published UVL model, and the relay
that publishes a model to UVLHub.

It subsumes `splent_catalog`, the git repository that used to hold a
`metadata.toml` per product line. Everything those files carried (name,
description and the `{mirror, doi, file}` pointer) now lives in the `spl`
table, and `GET /api/v1/spls` serves it to the splent CLI and the index
builder.

## The model

```
developer --(splent CLI with a splent token)--> MARKETPLACE --(one server-side key)--> UVLHub
```

A developer authenticates to the marketplace with a token from
`splent_feature_apikeys` and sends a `.uvl` file. They never hold UVLHub
credentials, never name a UVLHub dataset and never learn UVLHub is involved.
The marketplace validates the model, relays it with its single key, and stores
the DOI pointer. The UVL content itself is never stored here.

Publishing a FEATURE is unchanged: `splent feature:release`, no account, no
token, the git tag is the publication. This feature is only about product
lines.

## Ordering

A release row is written **before** the irreversible call to UVLHub, then
updated with the outcome. This is the point of the design. If the publish call
times out and nothing was written down first, the marketplace cannot tell
whether a DOI was minted, and the honest answer ("I do not know") gets replaced
by the tempting one ("try again"), which mints a second permanent DOI for the
same model.

A release therefore settles into one of three states, and only one of them is
safe to retry:

| state       | meaning                                    | retry |
|-------------|--------------------------------------------|-------|
| `published` | UVLHub minted a DOI, recorded here         | not needed, republishing the same bytes is idempotent |
| `failed`    | UVLHub refused. Nothing was minted         | yes   |
| `unknown`   | No answer after the irreversible call      | **no**, an administrator settles it first |

`splent feature:spl_registry stuck` lists the undetermined ones and
`... settle <spl> <version> [--doi ...]` records what was found.

## Endpoints

| method | path                            | auth               |
|--------|---------------------------------|--------------------|
| GET    | `/api/v1/spls`                  | public             |
| GET    | `/api/v1/spls/<name>`           | public             |
| POST   | `/api/v1/spls/<name>/releases`  | Bearer, `write_spl` |
| GET    | `/marketplace/spls/<name>`      | public page        |

```bash
curl -X POST https://<marketplace>/api/v1/spls/my_line/releases \
     -H "Authorization: Bearer splent_..." \
     -F "file=@my_line.uvl"
```

## Configuration

Every variable has a working default; the feature runs with no `.env` entry.

| variable                             | default                  | what it does |
|--------------------------------------|--------------------------|--------------|
| `UVLHUB_API_KEY`                     | (none)                   | the single server-side key. Without it the write path answers 503 |
| `UVLHUB_URL`                         | `https://www.uvlhub.io`  | which instance to relay to |
| `SPL_REGISTRY_PUBLISHING_ENABLED`    | `true`                   | kill switch. `false` closes publishing and leaves every read path up |
| `SPL_REGISTRY_VERIFY_PUBLISHED`      | `true`                   | download the published file and compare it byte for byte |
| `SPL_REGISTRY_UVLHUB_TIMEOUT`        | `60`                     | seconds per UVLHub call |
| `SPL_REGISTRY_QUOTA_WINDOW_HOURS`    | `24`                     | the rolling window every quota is counted over |
| `SPL_REGISTRY_MAX_RELEASES_PER_USER` | `10`                     | per developer, per window |
| `SPL_REGISTRY_MAX_RELEASES_PER_SPL`  | `5`                      | per product line, per window |
| `SPL_REGISTRY_MAX_RELEASES_TOTAL`    | `100`                    | the ceiling that bounds the single key |
| `SPL_REGISTRY_MAX_SPLS_PER_USER`     | `5`                      | product lines one developer may own |

`UVLHUB_API_KEY` is deliberately never copied into `app.config`: that mapping
is dumped by `splent product:config`, by the settings screens and by Flask's
debug pages. It is read from the environment at call time in exactly one place,
`uvlhub.api_key()`, which is the only place in the whole workspace that reads
it server side.

Quotas are counted with SQL `COUNT`s, never in-process counters, because
several workers run in parallel and a per-process counter would multiply every
allowance by the number of them.

## Commands

```bash
splent feature:spl_registry import-catalog [--path ...] [--owner email] [--dry-run]
splent feature:spl_registry list
splent feature:spl_registry stuck [--hours 1]
splent feature:spl_registry settle <spl> <version> [--doi ...] [--note ...]
splent feature:spl_registry set-owner <spl> <email>
```

`import-catalog` reads the `metadata.toml` files of `splent_catalog` into the
registry so nothing is lost when that directory is deleted. It is idempotent.
Imported lines arrive with **no owner**, which is what stops any authenticated
developer from publishing to them; `set-owner` hands one over.

## Requires

`auth` (the User the owner and publisher point at), `apikeys` (the `write_spl`
Bearer token) and `profile` (the author attached to a publication, taken server
side, never from a request field). Without a profile name the author is
`SPLENT MARKETPLACE`.
