# Free Market Intelligence Sources for BULLIONYX

## Policy

The autonomous XAUUSD runner is designed to operate without paid newswire, paid economic-calendar or paid market-data subscriptions. Public access is not the same as a guarantee of uptime, low latency, or unrestricted republication rights.

Execution price and broker specifications come from the configured MetaTrader 5 XAUUSD account. External feeds provide context, not execution quotes. No public-data vendor is allowed to override the broker bid/ask used for order validation.

BULLIONYX stores feed metadata, publication timestamps, source URLs and normalized macro observations. It does not copy full publisher article bodies into the trading pipeline. A headline is discovery metadata; the linked primary source must be opened and checked before its claims are represented as established facts.

## Enabled free sources

| Publisher / service | Public endpoint | Authentication and cost | BULLIONYX use | Important limitation |
|---|---|---|---|---|
| Federal Reserve Board | https://www.federalreserve.gov/feeds/press_all.xml and https://www.federalreserve.gov/feeds/press_monetary.xml | Public RSS, no key | FOMC, policy statements, speeches and press-release discovery | Not a market consensus calendar or a live quote |
| U.S. Bureau of Labor Statistics | https://www.bls.gov/feed/cpi.rss | Public RSS, no key | CPI release discovery | Actual release is published at release time |
| U.S. Bureau of Labor Statistics | https://www.bls.gov/feed/empsit.rss | Public RSS, no key | Employment Situation / payrolls discovery | Does not provide market consensus |
| U.S. Bureau of Labor Statistics | https://www.bls.gov/feed/ppi.rss | Public RSS, no key | Producer-price release discovery | Monthly reference data |
| U.S. Bureau of Labor Statistics | https://www.bls.gov/feed/jolts.rss | Public RSS, no key | JOLTS release discovery | Monthly reference data |
| U.S. Bureau of Economic Analysis | https://apps.bea.gov/rss/rss.xml | Public RSS, no key | GDP, PCE and national-account release discovery | RSS headline is not a full series observation |
| European Central Bank | https://mid.ecb.europa.eu/rss/mid.xml | Public RSS | Monetary-policy, market-operation and statistical release discovery | Euro-area context, not an XAUUSD execution source |
| Bank of Japan | https://www.boj.or.jp/en/rss/whatsnew.xml | Public RSS | Policy, statistics and Governor communication discovery | No live JPY order-book data |
| Bank of England | https://www.bankofengland.co.uk/rss/publications | Public RSS | Policy, financial-stability and research publication discovery | Not an intraday GBP quote |
| BLS Public Data API | https://www.bls.gov/developers/ | V1 public endpoint without a key; V2 uses a free registration key | CPI, PPI, payrolls, unemployment and JOLTS series | Monthly observations can be revised; no consensus forecasts |
| FRED | https://api.stlouisfed.org/fred/series/observations | Free API key | DFII10 real yields, DGS10 nominal yields, broad USD index, DFF, CPI, PCE, unemployment, payrolls, VIX and WTI | Daily/monthly cadence; DTWEXBGS is not ICE DXY |
| CFTC Public Reporting | https://publicreporting.cftc.gov/resource/6dca-aqww.json | Public Socrata dataset, no paid key | Weekly COMEX gold Legacy Futures Only positioning | Weekly and delayed; futures positioning is not spot order flow |
| GDELT DOC API | https://api.gdeltproject.org/api/v2/doc/doc | Public discovery API | International headline metadata for geopolitical and macro search | Noisy, periodically updated, not a verified low-latency newswire |

The RSS collector validates HTTPS links, publisher hosts, publication timestamps and age bounds. Each feed is isolated so that one publisher outage does not discard other publishers' records.

## BLS Public Data API

BULLIONYX retrieves a small group of macro series in one low-frequency API request. Without BLS_API_KEY it uses the unregistered V1 endpoint, which has lower public quotas. With a BLS_API_KEY it uses V2. BLS registration is free; no subscription is required.

The current BLS integration requests CPI-U, PPI final demand, total nonfarm payrolls, unemployment and JOLTS job openings. The official BLS documentation currently lists V1 at 25 queries/day and 25 series/query; registered V2 at 500 queries/day and 50 series/query; both allow 50 requests per 10 seconds. It is scheduled daily, not polled on every market tick. Its values are stored with series identifier, period, observation date, units and provenance.

Official developer documentation:
https://www.bls.gov/developers/api_faqs.htm

The API returns current observations and may include revisions. It does not create a historical snapshot of exactly what the market knew on each past release date. A proper event backtest must archive first-print values at release time before attempting to trade actual-versus-consensus surprises.

## Free sources available for later extensions

These are suitable public resources, but they are not falsely represented as fully integrated execution triggers today.

| Source | Endpoint | Access | Potential use |
|---|---|---|---|
| BEA Data API | https://apps.bea.gov/api/data | Free UserID | PCE, GDP and personal-income series; the current implementation uses BEA RSS discovery |
| U.S. Treasury Fiscal Data | https://api.fiscaldata.treasury.gov/services/api/fiscal_service | Public API | Treasury issuance, debt and fiscal context; not a live real-yield feed |
| U.S. Census API | https://api.census.gov/data/ | Free API key for many endpoints | Retail sales, housing starts and trade statistics |
| ECB SDMX API | https://data-api.ecb.europa.eu/service | Public API | Euro-area monetary and statistical series |
| World Gold Council Goldhub | https://www.gold.org/goldhub/data | Public reports and datasets, subject to each dataset's terms | Central-bank reserves, ETF flows, demand and market structure |
| LBMA market data | https://www.lbma.org.uk/prices-and-data | Public information pages and reports; access and reuse terms vary | Auction methodology, benchmark context and market structure |

## Autonomous refresh schedule

| Provider group | Current refresh schedule | Failure policy |
|---|---:|---|
| Official Fed, BLS, BEA, ECB, BoJ and BoE RSS | At least every 15 minutes | Feed-level isolation, bounded retry, explicit degraded status |
| BLS API | Daily | Bounded request; RSS remains the release-discovery fallback |
| FRED | Every 2 hours | Existing observations remain available; missing key is reported as skipped |
| CFTC COT | Every 4 hours | Weekly publication timestamp is retained |
| GDELT | Every 6 hours | Optional discovery only; errors do not replace primary sources |
| MT5 XAUUSD quote and candles | Persistent runner polling and timeframe-specific refresh | Stale, malformed or missing broker data suppresses new candidate signals |

The autonomous runner does not poll Twelve Data for quotes or candles. MT5 remains the only price source used for execution. The optional Twelve Data integration remains outside the free-source autonomous path and is not required.

## What free sources cannot reliably provide

No single unrestricted free endpoint reliably provides millisecond breaking-news headlines, a complete global economic calendar with consensus forecasts, first-print revision history, live ICE DXY, live GVZ option-implied volatility, live LBMA auction benchmarks and public redistribution rights.

Therefore:

1. Consensus forecasts are not invented. Government publishers provide their own releases and calendars, not the market's forecast consensus.
2. Post-CPI and post-NFP second-wave trading requires verified event timestamps, actuals, consensus and first-print data. The headline alone is insufficient.
3. FRED's broad-dollar index is not ICE DXY and is not used as an intraday DXY trigger.
4. The strategy brain uses an explicitly labelled XAUUSD realized-ATR percentile as a volatility proxy. It is not GVZ and must never be labelled GVZ.
5. XAU/XAG confirmation and pairs trading remain disabled until a permitted silver reference series and statistical validation are added. BULLIONYX trade execution remains XAUUSD-only.
6. LBMA auction anomaly detection remains disabled without the official benchmark values. Broker spot candles alone cannot identify the auction benchmark.
7. A headline cannot directly place an order. It can add context or a verification task; broker prices, strategy rules, AI analysis and deterministic risk gates remain separate.

## Licensing and public dashboard display

A free API key or publicly readable webpage does not automatically grant a right to republish full third-party article text. BULLIONYX stores short metadata and links to the original publisher. The dashboard should link to original sources rather than copy article bodies. Check each provider's attribution, display and redistribution terms before publishing derived data to third parties. Some FRED series can contain data originating from third parties with separate conditions.

Groq inference is a separate service from market-data access. Its account quotas and pricing depend on the configured model entitlement; no paid newswire or paid economic-calendar product is required by the free source integrations described here.
