//! Matching-engine prototype for Intafaced's own exchange: one market, one writer, price-time priority, driven by a sequenced
//! command log. A research prototype: nothing in APEX calls it, and it connects to no venue.
//!
//! Contract:
//!   - Commands are applied strictly in log order; a command whose seq is not the last + 1 is refused and changes nothing.
//!   - Integers only: prices, sizes and balances are units of 10^-8, fees are parts per million. There is no wall clock: time
//!     priority is arrival order in the log, so one log always gives one state.
//!   - Order types: Limit (rests), Market (never rests), IOC, FOK (all or nothing, decided before anything changes), PostOnly
//!     (refused if it would take).
//!   - Self-trade prevention, chosen per order: CancelResting cancels our own resting order and keeps matching; CancelAggressing
//!     cancels what is left of the incoming order. Two orders of one account never trade.
//!   - Tick and lot are checked at ingress. Every notional is a whole number of units because tick * lot is a multiple of 10^8.
//!   - Funds: a buy locks notional at its limit plus the larger fee; a sell locks its size. Fees are in the quote asset, rounded
//!     down to the unit (at most one unit per fill in the trader's favour), which is what keeps the lock always sufficient.
//!   - Idempotency: an order's (account, client id), and a transfer's (account, transfer id), are remembered with their result; a
//!     repeat returns that result and changes nothing.
//! Invariants (checked after every event in audit mode, and by the property tests):
//!   sum of balances + fees == deposits - withdrawals, per asset; no negative balance; each account's locked balance equals what
//!   its open orders hold; the book is never crossed; every resting order is on tick and lot and holds at least its lock.

use std::collections::{BTreeMap, VecDeque};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// Units per whole (10^8).
pub const UNIT: i128 = 100_000_000;
/// Fee denominator: parts per million.
pub const PPM: i128 = 1_000_000;

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
#[serde(rename_all = "snake_case")]
pub enum Asset {
    Base,
    Quote,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Side {
    Buy,
    Sell,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum OrderType {
    Limit,
    Market,
    Ioc,
    Fok,
    PostOnly,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq, Default)]
#[serde(rename_all = "snake_case")]
pub enum Stp {
    #[default]
    CancelResting,
    CancelAggressing,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct MarketSpec {
    /// price step, units
    pub tick: i64,
    /// size step, units
    pub lot: i64,
    pub min_qty: i64,
    pub max_qty: i64,
    pub max_price: i64,
    pub maker_fee_ppm: i64,
    pub taker_fee_ppm: i64,
}

impl MarketSpec {
    pub fn validate(&self) -> Result<(), String> {
        if self.tick <= 0 || self.lot <= 0 {
            return Err("tick and lot must be positive".into());
        }
        if (self.tick as i128 * self.lot as i128) % UNIT != 0 {
            return Err("tick * lot must be a multiple of 10^8 units, so every notional is exact".into());
        }
        if self.min_qty < self.lot || self.min_qty % self.lot != 0 || self.max_qty < self.min_qty || self.max_qty % self.lot != 0 {
            return Err("min_qty and max_qty must be whole lots, min_qty >= lot".into());
        }
        if self.max_price <= 0 || self.max_price % self.tick != 0 {
            return Err("max_price must be a positive whole number of ticks".into());
        }
        if !(0..=100_000).contains(&self.maker_fee_ppm) || !(0..=100_000).contains(&self.taker_fee_ppm) {
            return Err("fees must be between 0 and 10 % (no rebates in this prototype)".into());
        }
        Ok(())
    }

    fn max_fee(&self) -> i128 {
        self.maker_fee_ppm.max(self.taker_fee_ppm) as i128
    }
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum Command {
    Deposit { account: u64, asset: Asset, amount: i64, transfer_id: u64 },
    Withdraw { account: u64, asset: Asset, amount: i64, transfer_id: u64 },
    Place {
        account: u64,
        client_id: u64,
        side: Side,
        kind: OrderType,
        #[serde(default)]
        price: Option<i64>,
        qty: i64,
        #[serde(default)]
        stp: Stp,
    },
    Cancel { account: u64, client_id: u64 },
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct Sequenced {
    pub seq: u64,
    #[serde(flatten)]
    pub cmd: Command,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Reject {
    BadAmount,
    InsufficientFunds,
    BadQty,
    BadLot,
    BelowMinQty,
    QtyTooLarge,
    BadPrice,
    BadTick,
    PriceTooHigh,
    MissingPrice,
    UnexpectedPrice,
    PostOnlyWouldTake,
    FokUnfillable,
    UnknownOrder,
}

#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum CancelReason {
    User,
    SelfTradeResting,
    SelfTradeAggressing,
    /// what an IOC, FOK or market order could not fill
    Unfilled,
    /// a market buy that ran out of quote
    NoFunds,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(tag = "ev", rename_all = "snake_case")]
pub enum Event {
    Deposited { account: u64, asset: Asset, amount: i64 },
    Withdrawn { account: u64, asset: Asset, amount: i64 },
    Rejected { account: u64, id: u64, reason: Reject },
    Accepted { order_id: u64, account: u64, client_id: u64, side: Side, kind: OrderType, price: Option<i64>, qty: i64 },
    Trade { taker_order: u64, maker_order: u64, taker_account: u64, maker_account: u64, taker_side: Side, price: i64, qty: i64, taker_fee: i64, maker_fee: i64 },
    Rested { order_id: u64, price: i64, qty: i64 },
    Cancelled { order_id: u64, account: u64, client_id: u64, remaining: i64, reason: CancelReason },
    /// Market data: the new total size at a level (0: gone), numbered for an L2 consumer (book.rs, Sequencing::Strict).
    Level { md_seq: u64, side: Side, price: i64, qty: i64 },
}

#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
pub struct Outcome {
    pub seq: u64,
    /// true: a repeat of an order or transfer id; `events` is the first result, and nothing changed.
    pub duplicate: bool,
    pub events: Vec<Event>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EngineError {
    SequenceGap { expected: u64, got: u64 },
}

impl std::fmt::Display for EngineError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            EngineError::SequenceGap { expected, got } => write!(f, "sequence gap: expected {expected}, got {got}"),
        }
    }
}

impl std::error::Error for EngineError {}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Balance {
    pub available: i128,
    pub locked: i128,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Order {
    id: u64,
    account: u64,
    client_id: u64,
    side: Side,
    kind: OrderType,
    /// 0 for a market order
    price: i64,
    remaining: i64,
    /// what this order still holds of its account's locked balance
    locked: i128,
    stp: Stp,
}

#[derive(Clone, Debug)]
pub struct Engine {
    spec: MarketSpec,
    last_seq: u64,
    next_order_id: u64,
    md_seq: u64,
    balances: BTreeMap<(u64, Asset), Balance>,
    orders: BTreeMap<u64, Order>,
    bids: BTreeMap<i64, VecDeque<u64>>,
    asks: BTreeMap<i64, VecDeque<u64>>,
    open_by_client: BTreeMap<(u64, u64), u64>,
    order_results: BTreeMap<(u64, u64), Vec<Event>>,
    transfer_results: BTreeMap<(u64, u64), Vec<Event>>,
    fees: BTreeMap<Asset, i128>,
    deposits: BTreeMap<Asset, i128>,
    withdrawals: BTreeMap<Asset, i128>,
    audit: bool,
    /// audit mode only: the incoming order while it matches (it holds a lock but is not on the book)
    in_flight: Option<Order>,
}

fn notional(price: i64, qty: i64) -> i128 {
    price as i128 * qty as i128 / UNIT // exact: tick * lot is a multiple of UNIT
}

fn fee(n: i128, ppm: i128) -> i128 {
    n * ppm / PPM // rounded down
}

impl Engine {
    pub fn new(spec: MarketSpec) -> Result<Engine, String> {
        spec.validate()?;
        Ok(Engine {
            spec,
            last_seq: 0,
            next_order_id: 1,
            md_seq: 0,
            balances: BTreeMap::new(),
            orders: BTreeMap::new(),
            bids: BTreeMap::new(),
            asks: BTreeMap::new(),
            open_by_client: BTreeMap::new(),
            order_results: BTreeMap::new(),
            transfer_results: BTreeMap::new(),
            fees: BTreeMap::new(),
            deposits: BTreeMap::new(),
            withdrawals: BTreeMap::new(),
            audit: false,
            in_flight: None,
        })
    }

    /// Check every invariant after every event (slow; tests and replays use it). A violation panics: it is a bug, not an input.
    pub fn with_audit(mut self, on: bool) -> Engine {
        self.audit = on;
        self
    }

    pub fn spec(&self) -> &MarketSpec {
        &self.spec
    }

    pub fn last_seq(&self) -> u64 {
        self.last_seq
    }

    pub fn balance(&self, account: u64, asset: Asset) -> Balance {
        self.balances.get(&(account, asset)).copied().unwrap_or_default()
    }

    pub fn fees_collected(&self, asset: Asset) -> i128 {
        self.fees.get(&asset).copied().unwrap_or(0)
    }

    pub fn best_bid(&self) -> Option<i64> {
        self.bids.keys().next_back().copied()
    }

    pub fn best_ask(&self) -> Option<i64> {
        self.asks.keys().next().copied()
    }

    /// Aggregated depth, best first: (price, total size).
    pub fn depth(&self, side: Side) -> Vec<(i64, i64)> {
        let sum = |q: &VecDeque<u64>| q.iter().map(|id| self.orders[id].remaining).sum::<i64>();
        match side {
            Side::Buy => self.bids.iter().rev().map(|(p, q)| (*p, sum(q))).collect(),
            Side::Sell => self.asks.iter().map(|(p, q)| (*p, sum(q))).collect(),
        }
    }

    pub fn open_orders(&self) -> usize {
        self.orders.len()
    }

    /// Apply the next command of the log.
    pub fn apply(&mut self, seq: u64, cmd: &Command) -> Result<Outcome, EngineError> {
        if seq != self.last_seq + 1 {
            return Err(EngineError::SequenceGap { expected: self.last_seq + 1, got: seq });
        }
        self.last_seq = seq;
        let (duplicate, events) = match cmd {
            Command::Deposit { account, asset, amount, transfer_id } | Command::Withdraw { account, asset, amount, transfer_id } => {
                let key = (*account, *transfer_id);
                if let Some(prev) = self.transfer_results.get(&key) {
                    (true, prev.clone())
                } else {
                    let deposit = matches!(cmd, Command::Deposit { .. });
                    let ev = self.transfer(*account, *asset, *amount, *transfer_id, deposit);
                    self.transfer_results.insert(key, ev.clone());
                    (false, ev)
                }
            }
            Command::Place { account, client_id, side, kind, price, qty, stp } => {
                let key = (*account, *client_id);
                if let Some(prev) = self.order_results.get(&key) {
                    (true, prev.clone())
                } else {
                    let ev = self.place(*account, *client_id, *side, *kind, *price, *qty, *stp);
                    self.order_results.insert(key, ev.clone());
                    (false, ev)
                }
            }
            Command::Cancel { account, client_id } => (false, self.cancel_by_client(*account, *client_id)),
        };
        Ok(Outcome { seq, duplicate, events })
    }

    fn bal(&mut self, account: u64, asset: Asset) -> &mut Balance {
        self.balances.entry((account, asset)).or_default()
    }

    fn track(&mut self, t: Option<&Order>) {
        if self.audit {
            self.in_flight = t.cloned();
        }
    }

    fn emit(&mut self, out: &mut Vec<Event>, e: Event) {
        out.push(e);
        if self.audit {
            let f = self.in_flight.clone();
            if let Err(msg) = self.check_invariants_with(f.as_ref()) {
                panic!("invariant broken after {:?}: {msg}", out.last());
            }
        }
    }

    fn transfer(&mut self, account: u64, asset: Asset, amount: i64, transfer_id: u64, deposit: bool) -> Vec<Event> {
        let mut out = Vec::new();
        if amount <= 0 {
            self.emit(&mut out, Event::Rejected { account, id: transfer_id, reason: Reject::BadAmount });
            return out;
        }
        let a = amount as i128;
        if deposit {
            self.bal(account, asset).available += a;
            *self.deposits.entry(asset).or_default() += a;
            self.emit(&mut out, Event::Deposited { account, asset, amount });
        } else if self.balance(account, asset).available < a {
            self.emit(&mut out, Event::Rejected { account, id: transfer_id, reason: Reject::InsufficientFunds });
        } else {
            self.bal(account, asset).available -= a;
            *self.withdrawals.entry(asset).or_default() += a;
            self.emit(&mut out, Event::Withdrawn { account, asset, amount });
        }
        out
    }

    fn ingress(&self, kind: OrderType, price: Option<i64>, qty: i64) -> Result<(), Reject> {
        let s = &self.spec;
        if qty <= 0 {
            return Err(Reject::BadQty);
        }
        if qty % s.lot != 0 {
            return Err(Reject::BadLot);
        }
        if qty < s.min_qty {
            return Err(Reject::BelowMinQty);
        }
        if qty > s.max_qty {
            return Err(Reject::QtyTooLarge);
        }
        match (kind, price) {
            (OrderType::Market, Some(_)) => Err(Reject::UnexpectedPrice),
            (OrderType::Market, None) => Ok(()),
            (_, None) => Err(Reject::MissingPrice),
            (_, Some(p)) if p <= 0 => Err(Reject::BadPrice),
            (_, Some(p)) if p % s.tick != 0 => Err(Reject::BadTick),
            (_, Some(p)) if p > s.max_price => Err(Reject::PriceTooHigh),
            _ => Ok(()),
        }
    }

    /// A buy's lock: notional at the limit plus the larger fee on it.
    fn buy_lock(&self, price: i64, qty: i64) -> i128 {
        let n = notional(price, qty);
        n + fee(n, self.spec.max_fee())
    }

    fn crosses(side: Side, limit: Option<i64>, px: i64) -> bool {
        match (side, limit) {
            (_, None) => true,
            (Side::Buy, Some(l)) => px <= l,
            (Side::Sell, Some(l)) => px >= l,
        }
    }

    /// Opposite levels in priority order.
    fn opposite(&self, side: Side) -> Vec<(i64, Vec<u64>)> {
        match side {
            Side::Buy => self.asks.iter().map(|(p, q)| (*p, q.iter().copied().collect())).collect(),
            Side::Sell => self.bids.iter().rev().map(|(p, q)| (*p, q.iter().copied().collect())).collect(),
        }
    }

    fn best_opposite(&self, side: Side) -> Option<(i64, u64)> {
        let lvl = match side {
            Side::Buy => self.asks.iter().next(),
            Side::Sell => self.bids.iter().next_back(),
        };
        lvl.map(|(p, q)| (*p, *q.front().expect("no empty level is kept")))
    }

    /// Would a FOK fill completely, matching as it will (own orders skipped under CancelResting, a stop under CancelAggressing)?
    fn fok_fillable(&self, account: u64, side: Side, limit: i64, qty: i64, stp: Stp) -> bool {
        let mut got = 0i64;
        for (px, ids) in self.opposite(side) {
            if !Self::crosses(side, Some(limit), px) {
                break;
            }
            for id in ids {
                let o = &self.orders[&id];
                if o.account == account {
                    match stp {
                        Stp::CancelResting => continue,
                        Stp::CancelAggressing => return got >= qty,
                    }
                }
                got += o.remaining;
                if got >= qty {
                    return true;
                }
            }
        }
        got >= qty
    }

    /// Lots a market buy can still pay for at `px`, fee included.
    fn affordable(&self, account: u64, px: i64) -> i64 {
        let avail = self.balance(account, Asset::Quote).available;
        let n1 = notional(px, self.spec.lot);
        let t = self.spec.taker_fee_ppm as i128;
        let cost = |k: i128| k * n1 + fee(k * n1, t);
        if n1 <= 0 || avail <= 0 {
            return 0;
        }
        let mut k = avail * PPM / (n1 * (PPM + t));
        while cost(k + 1) <= avail {
            k += 1;
        }
        while k > 0 && cost(k) > avail {
            k -= 1;
        }
        let cap = (self.spec.max_qty / self.spec.lot) as i128;
        (k.min(cap) as i64) * self.spec.lot
    }

    fn level_event(&mut self, out: &mut Vec<Event>, side: Side, price: i64) {
        let q = match side {
            Side::Buy => self.bids.get(&price),
            Side::Sell => self.asks.get(&price),
        };
        let qty = q.map(|q| q.iter().map(|id| self.orders[id].remaining).sum::<i64>()).unwrap_or(0);
        self.md_seq += 1;
        let md_seq = self.md_seq;
        self.emit(out, Event::Level { md_seq, side, price, qty });
    }

    fn lock_asset(side: Side) -> Asset {
        match side {
            Side::Buy => Asset::Quote,
            Side::Sell => Asset::Base,
        }
    }

    /// Remove a resting order, give back what it holds.
    fn cancel_resting(&mut self, id: u64, reason: CancelReason, out: &mut Vec<Event>) {
        let o = self.orders.remove(&id).expect("resting order");
        let book = match o.side {
            Side::Buy => &mut self.bids,
            Side::Sell => &mut self.asks,
        };
        if let Some(q) = book.get_mut(&o.price) {
            q.retain(|x| *x != id);
            if q.is_empty() {
                book.remove(&o.price);
            }
        }
        self.open_by_client.remove(&(o.account, o.client_id));
        let b = self.bal(o.account, Self::lock_asset(o.side));
        b.locked -= o.locked;
        b.available += o.locked;
        self.emit(out, Event::Cancelled { order_id: id, account: o.account, client_id: o.client_id, remaining: o.remaining, reason });
        self.level_event(out, o.side, o.price);
    }

    fn cancel_by_client(&mut self, account: u64, client_id: u64) -> Vec<Event> {
        let mut out = Vec::new();
        match self.open_by_client.get(&(account, client_id)).copied() {
            Some(id) => self.cancel_resting(id, CancelReason::User, &mut out),
            None => self.emit(&mut out, Event::Rejected { account, id: client_id, reason: Reject::UnknownOrder }),
        }
        out
    }

    #[allow(clippy::too_many_arguments)]
    fn place(&mut self, account: u64, client_id: u64, side: Side, kind: OrderType, price: Option<i64>, qty: i64, stp: Stp) -> Vec<Event> {
        let mut out = Vec::new();
        let reject = |me: &mut Engine, out: &mut Vec<Event>, reason| me.emit(out, Event::Rejected { account, id: client_id, reason });
        if let Err(r) = self.ingress(kind, price, qty) {
            reject(self, &mut out, r);
            return out;
        }
        if kind == OrderType::PostOnly {
            if let Some((px, _)) = self.best_opposite(side) {
                if Self::crosses(side, price, px) {
                    reject(self, &mut out, Reject::PostOnlyWouldTake);
                    return out;
                }
            }
        }
        let lock = match (side, kind) {
            (Side::Buy, OrderType::Market) => 0,
            (Side::Buy, _) => self.buy_lock(price.unwrap_or(0), qty),
            (Side::Sell, _) => qty as i128,
        };
        let asset = Self::lock_asset(side);
        if self.balance(account, asset).available < lock {
            reject(self, &mut out, Reject::InsufficientFunds);
            return out;
        }
        if kind == OrderType::Fok && !self.fok_fillable(account, side, price.unwrap_or(0), qty, stp) {
            reject(self, &mut out, Reject::FokUnfillable);
            return out;
        }
        let id = self.next_order_id;
        self.next_order_id += 1;
        {
            let b = self.bal(account, asset);
            b.available -= lock;
            b.locked += lock;
        }
        let mut t = Order { id, account, client_id, side, kind, price: price.unwrap_or(0), remaining: qty, locked: lock, stp };
        self.track(Some(&t));
        self.emit(&mut out, Event::Accepted { order_id: id, account, client_id, side, kind, price, qty });
        let mut stopped: Option<CancelReason> = None;
        while t.remaining > 0 {
            let Some((px, maker_id)) = self.best_opposite(side) else { break };
            if !Self::crosses(side, price, px) {
                break;
            }
            let maker_account = self.orders[&maker_id].account;
            if maker_account == account {
                match stp {
                    Stp::CancelResting => {
                        self.cancel_resting(maker_id, CancelReason::SelfTradeResting, &mut out);
                        continue;
                    }
                    Stp::CancelAggressing => {
                        stopped = Some(CancelReason::SelfTradeAggressing);
                        break;
                    }
                }
            }
            let mut q = t.remaining.min(self.orders[&maker_id].remaining);
            if kind == OrderType::Market && side == Side::Buy {
                q = q.min(self.affordable(account, px));
                if q == 0 {
                    stopped = Some(CancelReason::NoFunds);
                    break;
                }
            }
            self.execute(&mut t, maker_id, px, q, &mut out);
        }
        self.track(None);
        if t.remaining == 0 {
            // filled: whatever the lock held beyond the cost (price improvement, the fee margin) goes back
            let b = self.bal(account, asset);
            b.locked -= t.locked;
            b.available += t.locked;
        } else if stopped.is_none() && matches!(kind, OrderType::Limit | OrderType::PostOnly) {
            let p = t.price;
            let book = match side {
                Side::Buy => &mut self.bids,
                Side::Sell => &mut self.asks,
            };
            book.entry(p).or_default().push_back(id);
            self.open_by_client.insert((account, client_id), id);
            let rem = t.remaining;
            self.orders.insert(id, t);
            self.emit(&mut out, Event::Rested { order_id: id, price: p, qty: rem });
            self.level_event(&mut out, side, p);
        } else {
            let b = self.bal(account, asset);
            b.locked -= t.locked;
            b.available += t.locked;
            let reason = stopped.unwrap_or(CancelReason::Unfilled);
            self.emit(&mut out, Event::Cancelled { order_id: id, account, client_id, remaining: t.remaining, reason });
        }
        out
    }

    /// One fill of `q` at the maker's price, settled in full before its event is emitted.
    fn execute(&mut self, t: &mut Order, maker_id: u64, px: i64, q: i64, out: &mut Vec<Event>) {
        let n = notional(px, q);
        let fm = fee(n, self.spec.maker_fee_ppm as i128);
        let ft = fee(n, self.spec.taker_fee_ppm as i128);
        let (m_account, m_side) = {
            let m = &self.orders[&maker_id];
            (m.account, m.side)
        };
        match t.side {
            Side::Buy => {
                let pay = n + ft;
                if t.kind == OrderType::Market {
                    self.bal(t.account, Asset::Quote).available -= pay;
                } else {
                    t.locked -= pay;
                    self.bal(t.account, Asset::Quote).locked -= pay;
                }
                self.bal(t.account, Asset::Base).available += q as i128;
                self.orders.get_mut(&maker_id).expect("maker").locked -= q as i128;
                self.bal(m_account, Asset::Base).locked -= q as i128;
                self.bal(m_account, Asset::Quote).available += n - fm;
            }
            Side::Sell => {
                t.locked -= q as i128;
                self.bal(t.account, Asset::Base).locked -= q as i128;
                self.bal(t.account, Asset::Quote).available += n - ft;
                self.orders.get_mut(&maker_id).expect("maker").locked -= n + fm;
                self.bal(m_account, Asset::Quote).locked -= n + fm;
                self.bal(m_account, Asset::Base).available += q as i128;
            }
        }
        *self.fees.entry(Asset::Quote).or_default() += fm + ft;
        t.remaining -= q;
        let done = {
            let m = self.orders.get_mut(&maker_id).expect("maker");
            m.remaining -= q;
            m.remaining == 0
        };
        if done {
            let m = self.orders.remove(&maker_id).expect("maker");
            let book = match m.side {
                Side::Buy => &mut self.bids,
                Side::Sell => &mut self.asks,
            };
            if let Some(qd) = book.get_mut(&px) {
                qd.pop_front();
                if qd.is_empty() {
                    book.remove(&px);
                }
            }
            self.open_by_client.remove(&(m.account, m.client_id));
            let b = self.bal(m.account, Self::lock_asset(m.side));
            b.locked -= m.locked;
            b.available += m.locked;
        }
        let ev = Event::Trade {
            taker_order: t.id,
            maker_order: maker_id,
            taker_account: t.account,
            maker_account: m_account,
            taker_side: t.side,
            price: px,
            qty: q,
            taker_fee: ft as i64,
            maker_fee: fm as i64,
        };
        self.track(Some(t));
        self.emit(out, ev);
        self.level_event(out, m_side, px);
    }

    pub fn check_invariants(&self) -> Result<(), String> {
        self.check_invariants_with(None)
    }

    /// `in_flight`: an incoming order part way through matching, which holds a lock but is not on the book.
    fn check_invariants_with(&self, in_flight: Option<&Order>) -> Result<(), String> {
        for asset in [Asset::Base, Asset::Quote] {
            let held: i128 = self.balances.iter().filter(|((_, a), _)| *a == asset).map(|(_, b)| b.available + b.locked).sum();
            let fees = self.fees.get(&asset).copied().unwrap_or(0);
            let net = self.deposits.get(&asset).copied().unwrap_or(0) - self.withdrawals.get(&asset).copied().unwrap_or(0);
            if held + fees != net {
                return Err(format!("{asset:?}: balances {held} + fees {fees} != deposits - withdrawals {net}"));
            }
        }
        let mut want: BTreeMap<(u64, Asset), i128> = BTreeMap::new();
        for o in self.orders.values().chain(in_flight) {
            *want.entry((o.account, Self::lock_asset(o.side))).or_default() += o.locked;
            if o.remaining % self.spec.lot != 0 || (o.remaining <= 0 && in_flight.map(|f| f.id) != Some(o.id)) {
                return Err(format!("order {} has remaining {}", o.id, o.remaining));
            }
            if in_flight.map(|f| f.id) != Some(o.id) {
                if o.price % self.spec.tick != 0 {
                    return Err(format!("order {} off tick", o.id));
                }
                let need = match o.side {
                    Side::Buy => self.buy_lock(o.price, o.remaining),
                    Side::Sell => o.remaining as i128,
                };
                if o.locked < need {
                    return Err(format!("order {} holds {} < {}", o.id, o.locked, need));
                }
            } else if o.locked < 0 {
                return Err(format!("incoming order {} lock went negative", o.id));
            }
        }
        for ((acct, asset), b) in &self.balances {
            if b.available < 0 || b.locked < 0 {
                return Err(format!("account {acct} {asset:?} negative: {b:?}"));
            }
            if want.get(&(*acct, *asset)).copied().unwrap_or(0) != b.locked {
                return Err(format!("account {acct} {asset:?} locked {} but its orders hold {}", b.locked, want.get(&(*acct, *asset)).copied().unwrap_or(0)));
            }
        }
        for (k, v) in &want {
            if *v != 0 && !self.balances.contains_key(k) {
                return Err(format!("orders hold {v} for {k:?} with no balance"));
            }
        }
        if let (Some(b), Some(a)) = (self.best_bid(), self.best_ask()) {
            if b >= a {
                return Err(format!("crossed book: bid {b} >= ask {a}"));
            }
        }
        let queued: usize = self.bids.values().chain(self.asks.values()).map(|q| q.len()).sum();
        if queued != self.orders.len() || self.open_by_client.len() != self.orders.len() {
            return Err("book queues and open orders disagree".into());
        }
        Ok(())
    }

    /// SHA-256 of the business state: balances, orders and their queue places, fees, totals and the remembered results.
    /// The log position (last_seq) is left out, so a duplicate can be shown to change nothing.
    pub fn state_hash(&self) -> [u8; 32] {
        let mut h = Sha256::new();
        h.update(b"apex.engine.v1\0");
        h.update(serde_json::to_vec(&self.spec).expect("spec"));
        h.update(self.next_order_id.to_le_bytes());
        h.update(self.md_seq.to_le_bytes());
        let asset_code = |a: Asset| if a == Asset::Base { 0u8 } else { 1u8 };
        h.update((self.balances.len() as u64).to_le_bytes());
        for ((acct, asset), b) in &self.balances {
            h.update(acct.to_le_bytes());
            h.update([asset_code(*asset)]);
            h.update(b.available.to_le_bytes());
            h.update(b.locked.to_le_bytes());
        }
        h.update((self.orders.len() as u64).to_le_bytes());
        for o in self.orders.values() {
            h.update(o.id.to_le_bytes());
            h.update(o.account.to_le_bytes());
            h.update(o.client_id.to_le_bytes());
            h.update([(o.side == Side::Buy) as u8, o.kind as u8, o.stp as u8]);
            h.update(o.price.to_le_bytes());
            h.update(o.remaining.to_le_bytes());
            h.update(o.locked.to_le_bytes());
        }
        for (tag, book) in [(b'B', &self.bids), (b'A', &self.asks)] {
            h.update([tag]);
            h.update((book.len() as u64).to_le_bytes());
            for (p, q) in book {
                h.update(p.to_le_bytes());
                h.update((q.len() as u64).to_le_bytes());
                for id in q {
                    h.update(id.to_le_bytes());
                }
            }
        }
        for m in [&self.fees, &self.deposits, &self.withdrawals] {
            for asset in [Asset::Base, Asset::Quote] {
                h.update(m.get(&asset).copied().unwrap_or(0).to_le_bytes());
            }
        }
        for (tag, cache) in [(b'O', &self.order_results), (b'T', &self.transfer_results)] {
            h.update([tag]);
            h.update((cache.len() as u64).to_le_bytes());
            for ((a, c), ev) in cache {
                h.update(a.to_le_bytes());
                h.update(c.to_le_bytes());
                h.update(serde_json::to_vec(ev).expect("events"));
            }
        }
        h.finalize().into()
    }
}

/// Replay a whole log; stops at the first sequence gap.
pub fn replay(spec: MarketSpec, log: &[Sequenced], audit: bool) -> Result<(Engine, Vec<Outcome>), String> {
    let mut e = Engine::new(spec)?.with_audit(audit);
    let mut out = Vec::with_capacity(log.len());
    for s in log {
        out.push(e.apply(s.seq, &s.cmd).map_err(|x| x.to_string())?);
    }
    Ok((e, out))
}

#[cfg(test)]
mod tests {
    use super::*;

    pub fn spec() -> MarketSpec {
        // tick 0.01, lot 0.001: tick * lot = 10^6 * 10^5 = 10^11 units^2, a multiple of 10^8
        MarketSpec { tick: 1_000_000, lot: 100_000, min_qty: 100_000, max_qty: 100_000_000_000, max_price: 1_000_000 * 1_000_000, maker_fee_ppm: 150, taker_fee_ppm: 450 }
    }

    fn px(x: i64) -> Option<i64> {
        Some(x * 1_000_000) // in ticks of 0.01
    }

    fn place(e: &mut Engine, seq: &mut u64, account: u64, client_id: u64, side: Side, kind: OrderType, price: Option<i64>, lots: i64, stp: Stp) -> Outcome {
        *seq += 1;
        e.apply(*seq, &Command::Place { account, client_id, side, kind, price, qty: lots * 100_000, stp }).unwrap()
    }

    fn fund(e: &mut Engine, seq: &mut u64, account: u64) {
        for (i, asset) in [Asset::Base, Asset::Quote].into_iter().enumerate() {
            *seq += 1;
            e.apply(*seq, &Command::Deposit { account, asset, amount: 1_000_000 * 100_000_000, transfer_id: 1000 + i as u64 }).unwrap();
        }
    }

    #[test]
    fn price_time_priority_and_fees() {
        let mut e = Engine::new(spec()).unwrap().with_audit(true);
        let mut s = 0;
        for a in 1..=3 {
            fund(&mut e, &mut s, a);
        }
        place(&mut e, &mut s, 1, 1, Side::Sell, OrderType::Limit, px(10_000), 5, Stp::CancelResting);
        place(&mut e, &mut s, 2, 1, Side::Sell, OrderType::Limit, px(10_000), 5, Stp::CancelResting);
        let o = place(&mut e, &mut s, 3, 1, Side::Buy, OrderType::Limit, px(10_100), 7, Stp::CancelResting);
        let trades: Vec<(u64, i64)> = o.events.iter().filter_map(|x| if let Event::Trade { maker_account, qty, .. } = x { Some((*maker_account, *qty)) } else { None }).collect();
        assert_eq!(trades, vec![(1, 500_000), (2, 200_000)]); // first in, first filled, at the maker's price
        // 0.005 and 0.002 at 100.00: taker fee 4.5 bp and maker 1.5 bp on each fill, rounded down
        let (n1, n2) = (notional(10_000 * 1_000_000, 500_000), notional(10_000 * 1_000_000, 200_000));
        assert_eq!(n1, UNIT / 2);
        assert_eq!(e.fees_collected(Asset::Quote), fee(n1, 450) + fee(n2, 450) + fee(n1, 150) + fee(n2, 150));
        assert_eq!(e.depth(Side::Sell), vec![(10_000 * 1_000_000, 300_000)]);
        e.check_invariants().unwrap();
    }

    #[test]
    fn order_types_and_stp() {
        let mut e = Engine::new(spec()).unwrap().with_audit(true);
        let mut s = 0;
        fund(&mut e, &mut s, 1);
        fund(&mut e, &mut s, 2);
        place(&mut e, &mut s, 1, 1, Side::Sell, OrderType::Limit, px(10_000), 2, Stp::CancelResting);
        // post-only that would take is refused
        let o = place(&mut e, &mut s, 2, 1, Side::Buy, OrderType::PostOnly, px(10_000), 1, Stp::CancelResting);
        assert!(matches!(o.events[0], Event::Rejected { reason: Reject::PostOnlyWouldTake, .. }));
        // FOK for more than the book holds: refused, nothing changes
        let before = e.state_hash();
        let o = place(&mut e, &mut s, 2, 2, Side::Buy, OrderType::Fok, px(10_000), 3, Stp::CancelResting);
        assert!(matches!(o.events[0], Event::Rejected { reason: Reject::FokUnfillable, .. }));
        let after = e.state_hash();
        assert_ne!(before, after); // the rejection is remembered for idempotency...
        assert_eq!(e.depth(Side::Sell), vec![(10_000 * 1_000_000, 200_000)]); // ...but the book is untouched
        // IOC takes what there is and cancels the rest
        let o = place(&mut e, &mut s, 2, 3, Side::Buy, OrderType::Ioc, px(10_000), 3, Stp::CancelResting);
        assert!(matches!(o.events.last().unwrap(), Event::Cancelled { reason: CancelReason::Unfilled, remaining: 100_000, .. }));
        // self-trade: cancel-aggressing stops the incoming order; cancel-resting removes our own order and goes on
        place(&mut e, &mut s, 1, 2, Side::Sell, OrderType::Limit, px(10_001), 1, Stp::CancelResting);
        let o = place(&mut e, &mut s, 1, 3, Side::Buy, OrderType::Limit, px(10_001), 1, Stp::CancelAggressing);
        assert!(matches!(o.events.last().unwrap(), Event::Cancelled { reason: CancelReason::SelfTradeAggressing, .. }));
        let o = place(&mut e, &mut s, 1, 4, Side::Buy, OrderType::Limit, px(10_001), 1, Stp::CancelResting);
        assert!(o.events.iter().any(|x| matches!(x, Event::Cancelled { reason: CancelReason::SelfTradeResting, .. })));
        assert!(matches!(o.events.iter().find(|x| matches!(x, Event::Rested { .. })), Some(_)));
        assert!(!o.events.iter().any(|x| matches!(x, Event::Trade { .. })));
        // a market order never rests
        let o = place(&mut e, &mut s, 2, 4, Side::Sell, OrderType::Market, None, 5, Stp::CancelResting);
        assert!(matches!(o.events.last().unwrap(), Event::Cancelled { reason: CancelReason::Unfilled, .. }));
        assert_eq!(e.best_bid(), None);
        e.check_invariants().unwrap();
    }

    #[test]
    fn ingress_duplicates_and_sequence() {
        let mut e = Engine::new(spec()).unwrap();
        let mut s = 0;
        fund(&mut e, &mut s, 1);
        let bad_tick = Command::Place { account: 1, client_id: 9, side: Side::Buy, kind: OrderType::Limit, price: Some(1_500_000), qty: 100_000, stp: Stp::CancelResting };
        let o = e.apply(s + 1, &bad_tick).unwrap();
        s += 1;
        assert!(matches!(o.events[0], Event::Rejected { reason: Reject::BadTick, .. }));
        let good = Command::Place { account: 1, client_id: 10, side: Side::Buy, kind: OrderType::Limit, price: px(100), qty: 150_000, stp: Stp::CancelResting };
        let o = e.apply(s + 1, &good).unwrap();
        s += 1;
        assert!(matches!(o.events[0], Event::Rejected { reason: Reject::BadLot, .. }));
        let good = Command::Place { account: 1, client_id: 11, side: Side::Buy, kind: OrderType::Limit, price: px(100), qty: 200_000, stp: Stp::CancelResting };
        let first = e.apply(s + 1, &good).unwrap();
        s += 1;
        let h = e.state_hash();
        let again = e.apply(s + 1, &good).unwrap();
        s += 1;
        assert!(again.duplicate);
        assert_eq!(again.events, first.events);
        assert_eq!(e.state_hash(), h);
        assert_eq!(e.apply(s + 5, &good), Err(EngineError::SequenceGap { expected: s + 1, got: s + 5 }));
        assert_eq!(e.state_hash(), h);
        let no = e.apply(s + 1, &Command::Withdraw { account: 7, asset: Asset::Quote, amount: 1, transfer_id: 1 }).unwrap();
        assert!(matches!(no.events[0], Event::Rejected { reason: Reject::InsufficientFunds, .. }));
    }

    #[test]
    fn market_buy_spends_only_what_it_has() {
        let mut e = Engine::new(spec()).unwrap().with_audit(true);
        let mut s = 0;
        fund(&mut e, &mut s, 1);
        s += 1;
        e.apply(s, &Command::Deposit { account: 2, asset: Asset::Quote, amount: 250 * 100_000_000, transfer_id: 1 }).unwrap();
        place(&mut e, &mut s, 1, 1, Side::Sell, OrderType::Limit, px(10_000), 5000, Stp::CancelResting);
        let o = place(&mut e, &mut s, 2, 1, Side::Buy, OrderType::Market, None, 5000, Stp::CancelResting);
        assert!(matches!(o.events.last().unwrap(), Event::Cancelled { reason: CancelReason::NoFunds, .. }));
        let b = e.balance(2, Asset::Quote);
        assert!(b.available >= 0 && b.available < notional(10_000 * 1_000_000, 100_000) * 2);
        e.check_invariants().unwrap();
    }
}
