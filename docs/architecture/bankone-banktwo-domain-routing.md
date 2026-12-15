# Bankone and Banktwo domain routing

## Public API routes

| Consumer setting | Public base URL | VPS worker base URL | Service repository |
| --- | --- | --- | --- |
| `BANKONE_BASE_URL` | `https://cars.tk/bankone` | `http://127.0.0.1:3101` | [lucronn/bankone](https://github.com/lucronn/bankone) |
| `BANKTWO_BASE_URL` | `https://cars.tk/banktwo` | `http://127.0.0.1:3102` | [lucronn/banktwo](https://github.com/lucronn/banktwo) |

AutoData uses the public defaults in `.env.example`, `infra/compose/compose.yaml`,
and `infra/k8s/base.yaml`. Each setting can be overridden separately. The VPS
workers use the loopback URLs to reach the same services directly.

Nginx forwards each public prefix to its corresponding VPS service. Append
`/v1` routes to the full base URL, for example
`https://cars.tk/bankone/v1/capabilities`. Each connector requires its own
API key for these requests. The AutoData client rejects redirects.

Each base URL also serves Swagger UI at `/docs`, the OpenAPI contract at
`/openapi.json`, and the health checks at `/healthz` and `/readyz`.
[Bankone docs](https://cars.tk/bankone/docs) · [Banktwo docs](https://cars.tk/banktwo/docs)

The legacy bank subdomains still resolve to Vercel. Update clients configured
with those hosts to use the public base URLs above.

## Local references

- [API contract and connector key settings](source-connector-api-compatibility.md)
- Component ownership and persistence boundary:
  [`independent-bank-connectors.md`](independent-bank-connectors.md).
- Accepted design and deployment sequence:
  [`2026-10-08-independent-bank-connectors-design.md`](../superpowers/specs/2026-10-08-independent-bank-connectors-design.md)
  and [`2026-10-08-independent-bank-connectors.md`](../superpowers/plans/2026-10-08-independent-bank-connectors.md).
