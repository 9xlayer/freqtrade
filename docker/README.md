# Docker / Coolify deploy (MTF Sniper)

## How strategy loading works

| Layer | Role |
|---|---|
| Image build (`Dockerfile.custom`) | Copies `strategies/` + `config.mtf_sniper.json` |
| Volume `/data/freqtrade/user_data` | Secrets, pairs, SQLite, logs only |
| Compose `command` / image `CMD` | Forces `--strategy-path` + overlay config |

Overlay `/freqtrade/config.mtf_sniper.json` **overrides** a stale `strategy_path` in the mounted `user_data/config.json` (e.g. old `strategies/active`).

`PYTHONPATH=/freqtrade` is required so `from strategies.mtf_sniper…` imports resolve.

## Coolify checklist

1. Build from repo root with `docker-compose.yml` (or Dockerfile `docker/Dockerfile.custom`).
   Base image: `freqtradeorg/freqtrade:stable` on DockerHub (GHCR `:latest` / `:develop` digests occasionally go missing during rotation).
2. Keep volume mount: `/data/freqtrade/user_data` → `/freqtrade/user_data`.
3. Do **not** replace the compose `command` unless you keep:
   - `--config /freqtrade/config.mtf_sniper.json`
   - `--strategy-path /freqtrade/strategies/mtf_sniper`
   - `--strategy StrategyMTFSniper`
4. Set env in Coolify (same keys as compose): `JEV_*`, `ENABLE_JEV_*`, proxies.
5. After first deploy, optionally update host `config.json` to `strategy_path: strategies/mtf_sniper` (local template already does).

## Verify inside container

```bash
docker exec freqtrade freqtrade list-strategies \
  --strategy-path /freqtrade/strategies/mtf_sniper
# expect: StrategyMTFSniper

ls /freqtrade/strategies/mtf_sniper/strategy_mtf_sniper.py
ls /freqtrade/config.mtf_sniper.json
echo "$PYTHONPATH"   # /freqtrade
```

## Entry outcome alerts

Set `MTF_SIGNAL_ALERTS=1` in Compose or Coolify for BTC and ETH futures entry outcome
notifications in live and dry-run mode. Alerts use the bot's existing Telegram
configuration. Keep `telegram.enabled` set to `true` and
`telegram.notification_settings.strategy_msg` set to `"on"` in the mounted config.
Allow strategy messages in Compose or Coolify by setting
`FREQTRADE__TELEGRAM__ALLOW_CUSTOM_MESSAGES=true` as a runtime variable. Compose uses
`false` when the variable is unset or empty, so Freqtrade still receives a boolean.

Use `MTF_SIGNAL_ALERTS=watch` to add BTC/ETH **Watching** messages to the same entry
outcome alerts. Long Sniper and Short Sniper watches use the live sensor masks on the
closed 15-minute candle and name the remaining condition when three of the four required
setup conditions pass. A same-side entry signal takes precedence. Waterfall watches use
the existing Radar conditions. A bearish surge watch identifies which of the volume and ATR
conditions remains unmet. A 24-hour breakout watch identifies insufficient volume below
the floor or a wick through the floor that still needs a close below it. A complete
Radar trigger can report the remaining short cooldown. An evaluated Waterfall candidate
or active short entry skips the watch and proceeds through the usual decision path.
Each pair and setup has a 3-hour watch window that suppresses repeat alerts while the bot runs.

- **Entry approved** reports the internal quality score after risk approval. With a scored
  JEV confirmation, the score is the lower of the policy score and JEV confidence,
  scaled to 100. With JEV disabled, the score uses the policy alone. A bypass or a
  missing JEV confidence leaves the composite unavailable. Order fills have their own
  notification.
- **Entry filled** reports the first entry fill, its direction, setup, and fill price.
- **Entry rejected** reports the setup, the rejecting stage, and its reasons. A policy
  score is shown when available. JEV confidence is labeled separately on a scored veto.
  The alert covers evaluated policy candidates on the latest closed candle, signal
  cooldown or conflict, risk-budget sizing below the minimum stake, and risk or JEV
  refusals in the strategy's confirmation callback.

Rejections are deduplicated per pair, direction, setup, stage, and 15-minute bucket while
the bot runs. The feature emits strategy decisions and recorded fills. Exchange and
Freqtrade core events continue through the standard notification settings.
