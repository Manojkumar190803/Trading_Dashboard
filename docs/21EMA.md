# Functional Requirements Document: 21 EMA Strategy

## 1. Document Control

| Field | Value |
|---|---|
| Document status | Buy-first implementation specification |
| Version | 1.0 |
| Strategy name | 21 EMA Strategy |
| Market timezone | Asia/Kolkata (IST) |
| Signal timeframe | 3-minute candles |
| Signal instrument | Nifty ATM CE and ATM PE option premiums |
| Execution instrument | Nifty ATM CE and ATM PE options for the current weekly expiry; next weekly expiry when today is expiry day |
| Initial implementation scope | Buy setup |
| Deferred scope | Sell setup is documented in Section 11 but is not part of the first implementation |
| Maximum filled trades | 3 per trading day, with trading also locked after 3 stop-loss exits |
| Default position size | 2 lots = 130 quantity |

This document is the behavioral contract for backtesting, paper trading, and
live trading. Any behavior not defined here must be made configurable and
recorded before release.

## 2. Executive Summary

The strategy calculates a separate 21-period Exponential Moving Average (EMA)
from the close of each completed 3-minute ATM CE and ATM PE option candle. A
buy setup begins independently for each option when its price crosses from
below the EMA and a candle closes above it. That first candle is the setup
candle. After the first red confirmation candle triggers entry, the low of the
setup candle that broke above EMA-21 defines the initial stop-loss with no
additional buffer.

The next three completed candles are confirmation candles. Every one must close
above the 21 EMA, and at least one must be red (`close < open`). The first red
confirmation candle creates a pending BUY stop-limit order at that red candle's
high, with the setup candle low as the initial stop. The red candle may be the
first, second, or third confirmation candle. A position is created only after
the broker confirms that the stop-limit order has filled. If a later confirmation candle
closes at or below the EMA, any pending order is cancelled and any already-filled
position is exited. The setup is discarded when the resulting initial risk
exceeds 20 option-premium points.

After entry, the position remains open through the first 1R milestone. At 1R,
the stop moves to entry price. Thereafter, the stop advances by 0.5R for every
additional 0.5R milestone. When partial booking is enabled, the configured
number of lots (one by default) is booked at the configured RR milestone (2R by
default), and the remaining quantity continues trailing. The position exits
when its stop is hit, when a 3-minute option candle closes below its EMA, or at
the mandatory 15:10 IST square-off. Stop, milestone, and trailing triggers use
live option-premium ticks.

Dashboard breakeven and trailing-step settings override these defaults.
After a restart, recorded local trailing levels and existing broker stops are
preserved. An unconfirmed broker update is retried and reported as a risk;
the local level alone does not confirm broker protection.

Live orders are reconciled against the broker, not the order acknowledgement:

- New entries are blocked while the broker position book is unavailable.
- A part-filled entry keeps the filled units; the unfilled remainder is
  cancelled and the protective stop is placed for the filled quantity.
- A cancelled entry is cleared only once the broker confirms it is closed with
  nothing filled; a fill that raced the cancellation is reconciled instead.
- If the fill risk exceeds the maximum, the emergency market SELL is tracked
  until the broker confirms it, and a rejected exit re-places the stop.
- If the broker quantity falls below the tracked quantity (for example after a
  manual partial exit), the protective stop is resized to match.
- A stop that fills at the broker is booked as an exit, so realized P&L and the
  daily losing-trade cap include it. The cap is counted per instrument.
- If the broker omits the average fill price, the engine waits 30 seconds and
  then protects the position using the entry trigger as an estimate and raises
  a risk alert to verify the fill.

## 3. Scope and Assumptions

1. All timestamps are interpreted in IST. Candle timestamps represent the
   candle close time used by the strategy.
2. EMA-21 is calculated independently from the closing prices of the ATM CE and
   ATM PE option contracts.
3. A buy cross for either option requires its previous completed candle close to
   be at or below its EMA-21 and its setup candle close to be strictly above its
   EMA-21.
4. The setup candle is excluded from the three-candle confirmation window.
5. “Red candle” means `close < open`. Doji candles are not red candles.
6. The first red candle in the confirmation window is the trigger candle. Its
   high is the exact stop-limit entry trigger. If more than one red candle forms,
   later red candles do not replace the first valid trigger.
7. A candle that closes exactly on the EMA fails the above-EMA requirement.
8. The initial stop is the low of the setup candle that broke above EMA-21. The
   first red candle high is the exact stop-limit trigger; no entry buffer is
   applied.
9. EMA21 entries use a BUY stop-limit order at the red candle high. The limit
   price uses the configured entry limit buffer. Exits use market orders. P&L
   uses the broker-confirmed average fill price.
10. The strategy shall use both ATM CE and ATM PE contracts for the current
   weekly expiry. If the trading day is the expiry day, it shall use the next
   available weekly expiry. The selected expiry shall be locked and recorded
   for the session.
11. A filled stop-limit entry consumes one daily trade allowance. A rejected or
   cancelled pending entry does not consume an allowance.

## 4. Configuration Parameters

| Parameter | Default | Requirement |
|---|---:|---|
| `timeframe_minutes` | 3 | Signal candle interval |
| `ema_period` | 21 | EMA period, calculated on close |
| `atm_lock_time` | 09:20 IST | Time when the ATM strike and CE/PE contracts are calculated and locked |
| `expiry_policy` | Current weekly | Use current weekly expiry; use the immediately following weekly expiry when today is expiry day |
| `entry_start` | 09:20 IST | Earliest time the strategy may scan for a new setup or trigger an entry |
| `entry_cutoff` | 14:40 IST | No new entry may be accepted at or after this time |
| `force_square_off` | 15:10 IST | Mandatory exit time for every open position |
| `entry_buffer_points` | 0.0 | No EMA21 entry buffer; retained for legacy strategies |
| `stop_buffer_points` | 0.0 | EMA21 uses the setup candle low directly; legacy strategies may configure a buffer |
| `entry_limit_buffer_points` | 0.5 | Retained for legacy stop-limit strategies |
| `max_initial_risk_points` | 20.0 | Discard setup when initial risk is greater than this value |
| `breakeven_rr` | 1.0 | Move stop to cost at 1R |
| `trail_step_rr` | 0.5 | Advance stop at each additional 0.5R |
| `partial_booking_enabled` | true | Book a configured portion at the partial-booking milestone |
| `partial_booking_rr` | 2.0 | Initial RR milestone for the first partial booking |
| `partial_booking_interval_rr` | 0.5 | RR increment between later one-lot booking milestones |
| `partial_booking_lots` | 1 | Lots to book at each milestone, retaining at least one lot to trail |
| `max_trades_per_day` | 3 | Maximum filled entries per trading day |
| `lots` | 2 | Initial lot count |
| `option_lot_size` | 65 | Quantity per Nifty lot |
| `quantity` | 130 | `lots * option_lot_size` per filled CE or PE entry |

## 5. Functional Requirements

### 5.1 Session and Data Initialization

| ID | Requirement | Priority |
|---|---|---|
| FR-01 | The system shall create one strategy session per Nifty trading day and reset the filled-trade counter at session start. | Must |
| FR-02 | The system shall use completed 3-minute candles and shall not evaluate a partially formed candle as a signal candle. | Must |
| FR-03 | The system shall calculate EMA-21 from candle closes in chronological order. | Must |
| FR-04 | The system shall block new entries when the signal data is missing, malformed, stale, or not sufficiently initialized to calculate EMA-21. | Must |
| FR-05 | At `atm_lock_time` (09:20 IST), the system shall calculate and lock the Nifty ATM strike and resolve the ATM CE and ATM PE contracts for the current weekly expiry. If today is expiry day, it shall select the immediately following tradable weekly expiry. Missing expiry or contract metadata shall prevent live order placement. | Must |

### 5.2 Buy Setup Detection

| ID | Requirement | Priority |
|---|---|---|
| FR-06 | A buy setup shall begin only when the previous candle close is at or below the previous EMA-21 and the current candle close is strictly above the current EMA-21. | Must |
| FR-07 | The current candle shall be recorded as the setup candle, including open, high, low, close, EMA-21, and timestamp. | Must |
| FR-08 | The initial stop level shall be the low of the setup candle that broke above EMA-21. No additional stop buffer shall be applied. | Must |
| FR-09 | The system shall evaluate only the next three completed candles after the setup candle as the confirmation window. | Must |
| FR-10 | Each confirmation candle shall close strictly above its EMA-21. A close at or below EMA-21 shall cancel the setup immediately. | Must |
| FR-11 | At least one confirmation candle shall be red (`close < open`). | Must |
| FR-12 | The first red confirmation candle shall define the exact stop-limit trigger as `red_candle_high`, without a trigger buffer; the red candle may be any of the next three confirmations. | Must |
| FR-13 | The setup shall be cancelled if no red candle occurs in the three-candle window. | Must |
| FR-14 | The system shall place one pending stop-limit entry at the first valid red candle high and activate the position only after broker fill confirmation. | Must |
| FR-15 | The system shall discard the setup when `entry_trigger - initial_stop > 20.0` option-premium points, where `initial_stop` is the low of the setup candle. | Must |
| FR-16 | A setup or pending entry shall be cancelled when its entry window reaches 14:40 IST without a confirmed fill. | Must |

### 5.3 Entry Execution

| ID | Requirement | Priority |
|---|---|---|
| FR-17 | The system shall scan for new 21 EMA setups and accept new entries only from 09:20:00 IST through 14:44:59 IST. | Must |
| FR-18 | The system shall submit a BUY stop-limit order for the relevant ATM CE or ATM PE option at the first red candle high, using `lots * 65` quantity by default. | Must |
| FR-19 | EMA21 entries shall use the exact red-high trigger and the configured limit buffer; exits shall use market orders. | Must |
| FR-20 | The system shall record the broker-confirmed average option-premium fill price as the actual execution price and use it for realized and unrealized P&L. | Must |
| FR-21 | The system shall calculate `R = actual_entry_price - initial_stop`. A non-positive R shall invalidate the trade and trigger protective cleanup. | Must |
| FR-22 | The system shall reserve and increment the daily trade count only for a broker-confirmed filled entry. | Must |
| FR-23 | The system shall permit no more than three filled entries per trading day, including entries that later exit during the same day. | Must |
| FR-24 | Only one position may be active globally at a time. If CE is active, any PE signal shall be rejected; if PE is active, any CE signal shall be rejected. A new setup may be considered after the prior position is confirmed closed, subject to the daily limit. | Must |
| FR-25 | The system shall reject an alert when its setup is invalidated, its entry cutoff is reached, or the opposite side has an active position. | Must |

### 5.4 Initial Risk and Stop Management

| ID | Requirement | Priority |
|---|---|---|
| FR-26 | Immediately after entry confirmation, the system shall place or maintain the already-calculated tick-rounded `initial_stop`, equal to the low of the setup candle. No stop buffer shall be applied. | Must |
| FR-27 | At 1R, where a live option-premium tick reaches `entry + R`, the system shall move the stop to the actual entry price, creating a loss-free trade before fees and slippage. | Must |
| FR-28 | At every additional 0.5R milestone based on live option-premium ticks, the system shall advance the stop by 0.5R. For example, at 1.5R the stop is `entry + 0.5R`; at 2R it is `entry + 1R`; at 2.5R it is `entry + 1.5R`. | Must |
| FR-29 | The stop shall never move backward. Repeated observations of the same milestone shall be idempotent. | Must |
| FR-30 | The position shall be exited when the active stop is hit. | Must |
| FR-31 | An already-filled position shall be exited when its completed 3-minute option-premium candle closes strictly below its EMA-21. | Must |
| FR-32 | Stop-loss, trailing-stop, and milestone conditions shall be evaluated from ticks. The EMA-close exit shall be evaluated when the completed 3-minute option candle closes. If a later confirmation candle closes at or below EMA before entry, the pending order shall be cancelled; if the entry has already filled, the position shall also be exited. If multiple tick events have the same timestamp, the engine shall process them in feed order and record that ordering. | Must |

### 5.5 Time-Based Exit and Cleanup

| ID | Requirement | Priority |
|---|---|---|
| FR-33 | At or after 15:10 IST, the system shall cancel all outstanding CE and PE strategy orders and submit an exit for every remaining position quantity. | Must |
| FR-34 | The 15:10 IST exit shall apply regardless of profit, loss, EMA position, or trailing-stop state. | Must |
| FR-35 | The system shall not submit a new entry at or after 14:40 IST, including an entry trigger observed after the cutoff. | Must |
| FR-36 | The system shall persist the final option-premium exit price, exit timestamp, exit reason, realized P&L, order IDs, and cleanup result. | Must |
| FR-37 | The system shall record the broker-confirmed stop-limit fill price for execution audit and use that price for EMA21 P&L calculations. | Must |
| FR-38 | If an entry or exit order fails, the system shall record the failure and reconcile broker state before retrying. | Must |
| FR-39 | If actual fill risk, calculated as `actual_entry_price - initial_stop`, is greater than 20 option-premium points, the system shall exit the filled quantity immediately and record the risk breach. | Must |
| FR-40 | The system shall lock new trading for the day after three filled trades exit at their initial or active stop-loss, regardless of the remaining filled-entry allowance. | Must |
| FR-41 | When partial booking is enabled, the system shall book `partial_booking_lots` at `partial_booking_rr`, then repeat at each `partial_booking_interval_rr` while retaining at least one lot for trailing and normal strategy exits. | Must |

## 6. State Machine

The strategy shall track one global session state and one setup/position state:

| State | Meaning |
|---|---|
| `WAITING` | No active setup and no active position |
| `CONFIRMING` | Setup candle completed; evaluating the next three candles |
| `ENTRY_PENDING` | Valid red candle found; entry order is waiting for trigger/fill |
| `ACTIVE` | Entry filled and position is protected by an active stop |
| `BREAKEVEN` | 1R reached; stop moved to entry |
| `TRAILING` | One or more 0.5R trailing milestones reached |
| `CLOSED` | Position exited; may return to `WAITING` if daily limit remains |
| `CANCELLED` | Setup invalidated without a fill |
| `DAY_LOCKED` | Three filled entries recorded, three stop-loss exits recorded, or session is past the entry cutoff |
| `FORCE_EXIT` | Mandatory 15:10 cleanup is in progress |

## 7. Invalidation and Exception Handling

| Case | Required behavior |
|---|---|
| Setup candle does not close above EMA-21 | No setup is created |
| A confirmation candle closes at or below EMA-21 | Cancel the setup |
| No red candle in three confirmations | Cancel the setup |
| More than 20 points initial risk | Discard the setup without placing an entry |
| EMA21 alert is generated | Submit a BUY stop-limit entry at the red candle high and retain pending state |
| Entry or exit fails | Record the failure and reconcile broker state before retrying |
| Entry cutoff reached before alert | Cancel the setup |
| Entry order rejected or cancelled | Do not increment the filled-trade count; record the broker reason |
| Entry partially filled | Cancel the unfilled remainder and protect the filled quantity |
| Stop order placement fails after fill | Attempt immediate market exit and mark the trade operationally unresolved until broker quantity is zero |
| WebSocket or live price feed unavailable | Block new entries; retain broker-side protection and use fallback order/position reconciliation for active trades |
| Process restarts with an open position | Reconcile broker position and stop orders before accepting any new setup |
| Three filled entries reached | Cancel pending entries and lock new entries for the day |
| Three trades exit at their stop-loss | Cancel pending entries and lock new entries for the day |
| Actual fill risk exceeds 20 points | Exit the filled quantity immediately and record the risk breach |
| Later confirmation candle closes at or below EMA | Cancel setup; exit any already-filled position |
| Exit order fails at 15:10 | Retry and alert until the broker confirms zero remaining quantity |

## 8. Audit and Reporting Requirements

The system shall record:

- Trading date, strategy version, timezone, configuration, and execution symbol.
- Every completed candle's close, EMA-21, and signal-evaluation result.
- Setup candle OHLC, EMA-21, initial stop, confirmation candles, and cancellation reason.
- Red reference candle OHLC and calculated entry trigger.
- Initial risk in points and the reason for any 20-point risk rejection.
- Entry order request, acknowledgement, fill quantity, average fill price, and slippage.
- Every 1R and 0.5R milestone, including the resulting stop level.
- Stop modifications, EMA-close exits, force exits, order IDs, and final P&L.
- Filled-trade count and final session status: `NO_TRADE`, `CANCELLED`,
  `TRADE_CLOSED`, `DAY_LOCKED`, or `OPERATIONAL_FAILURE`.

## 9. Acceptance Test Scenarios

| ID | Scenario | Expected result |
|---|---|---|
| TC-01 | Previous close is below EMA-21 and setup candle closes above it | Buy setup begins and setup low is recorded for the initial stop |
| TC-02 | First confirmation candle is red and closes above EMA-21 | Stop-limit entry is placed at the red candle high; position waits for fill confirmation |
| TC-03 | All three confirmation candles close above EMA-21 and none is red | Setup is cancelled |
| TC-04 | A confirmation candle closes at EMA-21 | Setup is cancelled |
| TC-05 | Tick-rounded entry trigger minus tick-rounded initial stop is 20 points | Setup remains eligible |
| TC-06 | Initial risk is 20.01 points | Setup is discarded |
| TC-07 | Entry fills at 100 and initial stop is 80 | R is 20; 1R is 120 and initial stop remains 80 before milestone |
| TC-08 | Price reaches 1R | Stop moves to 100 |
| TC-09 | Price reaches 1.5R | Stop moves to 110 for the TC-07 example |
| TC-10 | A candle closes below EMA-21 while position is active | Position exits |
| TC-11 | Three filled trades have already occurred | No fourth entry is accepted |
| TC-12 | A pending trigger appears at 14:40 | It is rejected and no entry is placed |
| TC-13 | Position remains active at 15:10 | All remaining quantity is force-exited |
| TC-14 | Trading day is the current weekly expiry day | Next available weekly expiry is selected for both ATM options |
| TC-15 | First red candle closes with high 100 | Stop-limit trigger is exactly 100 and its configured limit buffer is applied |
| TC-16 | CE position is active and a PE signal is generated | PE signal/order is rejected and CE remains the only active position |
| TC-17 | PE position is active and a CE signal is generated | CE signal/order is rejected and PE remains the only active position |
| TC-18 | EMA21 alert is generated | BUY stop-limit order is submitted at the red candle high |
| TC-19 | Entry or exit fails | Failure is recorded and broker state is reconciled |
| TC-20 | Actual fill risk is greater than 20 points | Filled quantity is exited immediately |
| TC-21 | Later confirmation candle closes at or below EMA | Pending order is cancelled; any filled position is exited |
| TC-22 | Three filled trades exit at their stop-loss | All pending entries are cancelled and trading is locked for the day |

## 10. Implementation Notes

1. Backtests must define how intrabar trigger, stop, and milestone ordering is
   resolved when OHLC data alone cannot establish chronology.
2. The ATM strike, expiry, order type, and tick-size metadata remain
   configuration or broker inputs. They must not be silently changed after the
   CE and PE contracts are locked for the session.
3. The entry trigger and stop shall be rounded to the execution instrument's
   valid tick size before validating risk or submitting orders. No 1-point stop
   buffer is applied to the EMA21 entry candle low.
4. The requested 65 quantity per lot is the current Nifty lot-size assumption;
   broker metadata and configured fallback values must be reconciled before
   live orders.

## 11. Deferred Sell Setup

The sell setup is documented for future implementation and shall remain
disabled while buy behavior is validated.

The intended inverse is:

1. Price crosses from above to below EMA-21; the first candle closing below the
   EMA becomes the sell setup candle for the relevant ATM option premium.
2. The initial stop is the setup candle high plus a 1-point buffer.
3. Within the next three candles, every close must remain below EMA-21 and at
   least one candle must be green (`close > open`).
4. Entry is triggered 1 point below the first qualifying green candle's low.
5. Discard the setup when initial risk exceeds 20 points.
6. Apply the same 1R breakeven, 0.5R step-trailing, three-trade daily cap,
   entry window, EMA-close exit, and 15:10 force-exit rules in the inverse
   direction.

Sell implementation remains disabled until buy behavior is validated. Its
inverse rules use the corresponding ATM option premium, option-premium risk,
and live option-premium ticks.

**END OF FRD V1.0**