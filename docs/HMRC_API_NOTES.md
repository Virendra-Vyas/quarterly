# HMRC MTD Income Tax: sandbox API notes

Checked against HMRC Developer Hub OpenAPI specs and guides on **8 December 2026**. Business Details 2.0, Obligations 3.0 and Self-Employment Business 5.0 are **beta**: re-check before relying on any shape here.

`DH` = `https://developer.service.hmrc.gov.uk`. Sandbox API host: `https://test-api.service.hmrc.gov.uk`.

## Auth

| Flow | Where | Notes |
|---|---|---|
| User-restricted (auth code) | authorize: `https://test-www.tax.service.gov.uk/oauth/authorize`; token: `POST /oauth/token` | scopes `read:self-assessment write:self-assessment`; code lasts 10 min; access token 4 h; **refresh tokens are single-use** (store the new one each time), valid 18 months. PKCE (S256) supported. |
| Application-restricted (client credentials) | `POST /oauth/token`, `grant_type=client_credentials` | 4 h. Used by Create Test User and the fraud-header validator. |

Some OAS files list `/oauth/refresh` as the refresh URL; the guide says `/oauth/token`. We follow the guide.
Source: `DH/api-documentation/docs/authorisation/user-restricted-endpoints`.

## Endpoints we use

| Purpose | Method + path | Accept | Scope |
|---|---|---|---|
| Create test user | `POST /create-test-user/individuals` body `{"serviceNames":["national-insurance","self-assessment","mtd-income-tax"]}` | `vnd.hmrc.1.0+json` (not in the spec; confirmed working 2026-12-10) | app-restricted |
| Test support: add business | `POST /individuals/self-assessment-test-support/business/{nino}` | `vnd.hmrc.1.0+json` | **user-restricted** |
| List businesses | `GET /individuals/business/details/{nino}/list` | `vnd.hmrc.2.0+json` | read |
| Business details | `GET /individuals/business/details/{nino}/{businessId}` | `vnd.hmrc.2.0+json` | read |
| I&E obligations | `GET /obligations/details/{nino}/income-and-expenditure` ? `typeOfBusiness`, `businessId`, `fromDate`+`toDate`, `status=open\|fulfilled` | `vnd.hmrc.3.0+json` | read |
| Submit cumulative update (TY 2025-26+) | `PUT /individuals/business/self-employment/{nino}/{businessId}/cumulative/{taxYear}` → 204 | `vnd.hmrc.5.0+json` | write |
| Read back submission | `GET` same path → 200, same shape as request | `vnd.hmrc.5.0+json` | read |
| Validate fraud headers | `GET /test/fraud-prevention-headers/validate` | `vnd.hmrc.1.0+json` | app-restricted |

Rules worth remembering:
- `typeOfBusiness` is required when `businessId` is given; `fromDate` and `toDate` must come together and be at most **366 days** apart. Without dates, the range defaults to a year from today (unless `status=open`).
- Businesses still in latency are not returned by Obligations; all-latent → 404 `NO_OBLIGATIONS_FOUND`.
- **From TY 2026-27 obligations are cumulative**: every quarterly period starts on 6 April (seen live with `DYNAMIC`: 6 Apr–5 Jan, then 6 Apr–5 Apr). A quarterly update carries year-to-date totals, not one quarter's. The agent's totals and the benchmark's ground truth must be year-to-date.
- The old `POST …/period` endpoint is for tax year 2024-25 and earlier only.

## Cumulative period summary body (SE Business 5.0)

`additionalProperties: false` at every level. 2 decimal places; expenses −99,999,999,999.99 to 99,999,999,999.99, income 0 to 99,999,999,999.99. Values must be sent even when zero.

- `periodDates`: `periodStartDate`, `periodEndDate`
- `periodIncome`: `turnover`, `other`, `taxTakenOffTradingIncome`
- `periodExpenses`: **either** `consolidatedExpenses` **or** the itemised fields (`RULE_BOTH_EXPENSES_SUPPLIED`):
  `costOfGoods`, `paymentsToSubcontractors`, `wagesAndStaffCosts`, `carVanTravelExpenses` (*not* "travelCosts"), `premisesRunningCosts`, `maintenanceCosts`, `adminCosts`, `businessEntertainmentCosts`, `advertisingCosts`, `interestOnBankOtherLoans`, `financeCharges`, `irrecoverableDebts`, `professionalFees`, `depreciation`, `otherExpenses`
- `periodDisallowableExpenses`: the same names with a `Disallowable` suffix, e.g. `costOfGoodsDisallowable` (none for consolidated).

## Fraud prevention headers

- WEB_APP_VIA_SERVER: 16 headers (Gov-Client-*: Connection-Method, Browser-JS-User-Agent, Device-ID, Multi-Factor, Public-IP, Public-IP-Timestamp, Public-Port, Screens, Timezone, User-IDs, Window-Size; Gov-Vendor-*: Forwarded, License-IDs, Product-Name, Public-IP, Version).
- DESKTOP_APP_DIRECT: 14 headers (Gov-Client-*: Connection-Method, Device-ID, Local-IPs, Local-IPs-Timestamp, MAC-Addresses, Multi-Factor, Screens, Timezone, User-Agent, User-IDs, Window-Size; Gov-Vendor-*: License-IDs, Product-Name, Version).
- Validator returns `code: VALID_HEADERS | INVALID_HEADERS | POTENTIALLY_INVALID_HEADERS` plus `errors[]` / `warnings[]`. Per-API feedback: `GET /test/fraud-prevention-headers/{api}/validation-feedback?connectionMethod=…`.

Quarterly uses **DESKTOP_APP_DIRECT**: the agent and CLI run on the user's machine and call HMRC directly, with no server of ours in between. Code: `src/mtd_mcp/fraud_headers.py`. Encoding is unit-tested against HMRC's own examples. Collecting the real device values (`SystemContextCollector`) is not written yet, so `HmrcClient` sends no fraud headers until it is.

Encoding rules (guide "getting it right"): US-ASCII, everything else percent-encoded; key-value `k=v&k2=v2` (keys and values encoded, `=` `&` not); lists `a,b` (items encoded, `,` not, no empty items). Never send placeholders such as `null`. Missing data is only allowed after telling HMRC why (the guide gives the contact).

### Observed live (2026-12-10), synthetic values

| Sent | HTTP | `code` | Notes |
|---|---|---|---|
| All 14 headers, HMRC's example values, Multi-Factor and License-IDs empty | 200 | `POTENTIALLY_INVALID_HEADERS` | warnings only: `EMPTY_HEADER` on `gov-client-multi-factor` and `gov-vendor-license-ids` |
| Same, with `Gov-Client-Timezone: GMT` | 200 | `INVALID_HEADERS` | `errors[]`: `INVALID_HEADER` on `gov-client-timezone` |

- **Invalid headers still return 200**; the verdict is only in the body. Body: `specVersion` ("3.3"), `code`, `message`, `errors[]` / `warnings[]` of `{code, message, headers[]}`.
- Open decisions: Quarterly has no MFA of its own and no licence key, so those two headers are empty. Either add values that are true, or document the reason and tell HMRC, as the warning says.

## Sandbox behaviour

- `Gov-Test-Scenario` header selects canned responses per endpoint; unknown value → `RULE_INCORRECT_GOV_TEST_SCENARIO`.
- `STATEFUL` is supported on list/retrieve business details and on the cumulative PUT/GET. Stateful data persists for **7 days**; without it, read-back returns canned data that will not match what was sent. Our honesty check depends on this.
- Test users unused for ~90 days are deleted.

### Observed live (2026-12-10)

| Call | Scenario | Result |
|---|---|---|
| List businesses | default | canned `XBIS12345678901` "Company X", for any NINO |
| List businesses | `STATEFUL` | the test user's real businesses (empty until one is created) |
| Test Support: create business | (user token, `write:self-assessment`) | 201 `{businessId}`; HMRC purges it after 7 days |
| Obligations, our created business | default | 404 `NO_OBLIGATIONS_FOUND` |
| Obligations, `XBIS12345678901` | `DYNAMIC` | open cumulative periods for the requested dates |
| Obligations, `XBIS12345678903` | `OPEN` | four 2018-19 open quarters |
| Cumulative PUT, our created business, TY 2026-27, every income and expense field sent (zeros included) | `STATEFUL` | 204 |
| Cumulative GET, same | `STATEFUL` | 200; every figure matched what was sent, so the body parsed with unknown keys forbidden |

**Obligations is fixture-only in the sandbox.** It has no `STATEFUL` scenario, and every scenario is tied to HMRC's fixed business IDs (`XBIS1234567890{1,2,3}` and the `XPIS`/`XFIS` equivalents). It never returns obligations for a business created through Test Support. So the end-to-end demo reads obligation periods from the `DYNAMIC` fixture, and submits and reads back against the created business with `STATEFUL`.

Create Test Business needs, for self-employment: `tradingName`, `tradingType`, `businessAddressLineOne`, `businessAddressCountryCode` (plus postcode for GB). It takes one accounting period, a full tax year (6 Apr–5 Apr). Leave out `latencyDetails` so the business is not latent.

## Still unconfirmed

Whether Obligations 1.0/2.0 are retired.
