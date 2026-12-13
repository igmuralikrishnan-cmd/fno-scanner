# F&O momentum scanner

End-of-day scanner for the NSE F&O stock universe. It finds F&O stocks in an
uptrend with a high RS rating that sit close to their 52-week high without
being stretched, and prints entry, stop and target levels for the top ten.

## Run it

```
pip install -r requirements.txt
python fno_scanner.py --open
```

On Windows, double-click `run_scanner.bat`.

Output goes to `docs/`:

| File | Contents |
| --- | --- |
| `index.html` | The page: Tier A table plus the full uptrend list |
| `tier_a.csv` | Today's Tier A table |
| `history/tier_a_YYYY-MM-DD.csv` | One dated copy per scan, for tracking results later |
| `scan.json` | Everything above, plus the settings used |

## What it does

1. **Load prices.** Two years of daily OHLCV from Yahoo Finance for every F&O
   stock and every Nifty 500 constituent, plus the Nifty 500 index (`^CRSLDX`).
2. **Liquidity filter.** Close >= Rs 50 and 20-day average traded value >= Rs 5 crore.
3. **Uptrend template.** Close above the 150- and 200-day SMAs, both SMAs higher
   than 21 sessions ago, and close within 25% of the 52-week high.
4. **RS rating.** `0.40 x 3M + 0.20 x 6M + 0.20 x 9M + 0.20 x 12M` return, ranked
   as a 1-99 percentile against the Nifty 500 constituents.
5. **Tier A.** RS >= 80, within 5% of the 52-week high, no more than 5% above
   the 20-day EMA. Sorted by RS, top ten kept.
6. **Trade levels.**
   - Buy above: highest high of the last 10 sessions + 0.1%
   - Stop: entry - 1.5 x ATR(14)
   - Risk %: (entry - stop) / entry
   - T1 and T2: entry + 1.5x and 3x the risk
7. **Publish.** Writes the files above.

Every number is a constant in the `SETTINGS` block at the top of `fno_scanner.py`.

## The F&O list

The scanner reads NSE's current lot-size file on every run, so additions and
exclusions are picked up automatically. If NSE cannot be reached it uses the
last list it saved in `data/`, and failing that a built-in snapshot dated
9 Dec 2026. The page footer says which one was used.

To scan your own list instead, put one NSE symbol per line in a text file:

```
python fno_scanner.py --universe-file my_list.txt
```

## Run it every day after the close

### GitHub Actions + GitHub Pages

1. Create a repository and push this folder to it (including `.github/`).
2. Repository **Settings > Pages**: deploy from branch `main`, folder `/docs`.
3. Repository **Actions** tab: open "Daily F&O scan" and press **Run workflow**
   once to produce the first page.

The workflow then runs Monday to Friday at 18:17 IST, commits the new results,
and the page updates at `https://<your-username>.github.io/<repository>/`.
On the free GitHub plan, Pages needs the repository to be public.

### Windows Task Scheduler

```
schtasks /Create /TN "FNO Scanner" /TR "C:\path\to\fno-scanner\run_scanner.bat" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 18:15
```

## Notes

- A run before 15:45 IST ignores the day's unfinished bar and scans the
  previous close.
- Stocks with under a year of history cannot get an RS rating and are listed
  on the page as not scanned.
- If prices load for fewer than 60% of the F&O stocks, the run stops with an
  error and leaves the previous page in place.
- Prices are adjusted for splits and dividends.
