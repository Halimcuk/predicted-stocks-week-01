# predicted-stocks-week-01

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Halimcuk/predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Halimcuk/predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Kapuas Week Conviction is a live paper-trading bot for predicted.gg that each NYSE session holds only the three strongest positive momentum names from SPY, QQQ, AAPL, NVDA, MSFT and AMZN, scored by return since the open plus the last 60 minutes divided by intraday volatility, sized to at most 60% of equity with two-tranche entries, a pyramid add, per-symbol and daily stops, and a full flatten 15 minutes before the close so nothing is held overnight. Long-only, no leverage, Python 3 standard library only; the live bot shells out to a vault helper for the API key and tags every stock order mf1.<commit8>.<n>.

## Run it

```sh
python3 -P -s main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=jcrs26fr&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
