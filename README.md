# DSE AI Stock Bot (temporary demo copy)

A standalone static copy of the DSE AI Stock Bot site: daily Buy / Hold /
Sell signals for the whole Dhaka Stock Exchange board, a stock checker,
and a My Portfolio tracker. This is a temporary demo deployment for a few
hours.

- Data: real DSE day-end prices, 17 Nov 2024 to 26 Nov 2026, for every
  listed symbol (about 686 symbols, roughly 330,000 bars), from the Dhaka
  Stock Exchange day-end archive. The data is a snapshot and does not
  update itself. Only symbols with enough history and a recent trade get
  a signal; matured bonds and long-suspended stocks are left unscored.
- Scores (0-100) are computed in the browser from trend (SMA 20/50),
  momentum (RSI 14), MACD, volume and fundamentals (P/E and dividend
  yield from DSE Intelligence, 15 Nov 2026, where published; otherwise
  scored neutrally).
- Portfolios are stored in the visitor's own browser only (localStorage).
  No BO or trading ID can pull holdings from any public source.

This is research, not investment advice. Prices can fall as well as rise,
and past prices do not predict future prices.
