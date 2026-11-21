//! Fuzz/property tests of the matching engine: random command streams, every invariant after every event (audit mode panics on a
//! broken one), conservation and an uncrossed book after every command, replay determinism, duplicates that change nothing, and the
//! L2 book rebuilt from the engine's level events.
use apex_core::book::{BookSide, L2Book, Sequencing};
use apex_core::engine::{replay, Asset, Command, Engine, Event, MarketSpec, OrderType, Sequenced, Side, Stp};
use apex_core::fixed::{Price, Qty};
use proptest::prelude::*;

const TICK: i64 = 1_000_000; // 0.01
const LOT: i64 = 100_000; // 0.001

fn spec() -> MarketSpec {
    MarketSpec { tick: TICK, lot: LOT, min_qty: LOT, max_qty: 1_000_000 * LOT, max_price: 1_000_000 * TICK, maker_fee_ppm: 150, taker_fee_ppm: 450 }
}

fn command() -> impl Strategy<Value = Command> {
    let acct = 1u64..=4;
    let asset = prop_oneof![Just(Asset::Base), Just(Asset::Quote)];
    let side = prop_oneof![Just(Side::Buy), Just(Side::Sell)];
    let kind = prop_oneof![3 => Just(OrderType::Limit), 1 => Just(OrderType::Market), 1 => Just(OrderType::Ioc), 1 => Just(OrderType::Fok), 1 => Just(OrderType::PostOnly)];
    let stp = prop_oneof![Just(Stp::CancelResting), Just(Stp::CancelAggressing)];
    // mostly on the grid around 100.00, sometimes off tick or off lot, so ingress refusals are exercised
    let price = prop_oneof![8 => (9_950i64..10_050).prop_map(|t| t * TICK), 1 => (1i64..2_000_000_000).prop_map(|p| p), 1 => Just(0i64)];
    let qty = prop_oneof![8 => (1i64..400).prop_map(|l| l * LOT), 1 => (-5i64..1_000_000).prop_map(|q| q)];
    prop_oneof![
        2 => (acct.clone(), asset.clone(), 1i64..50_000_000_000, 0u64..40).prop_map(|(account, asset, amount, transfer_id)| Command::Deposit { account, asset, amount, transfer_id }),
        1 => (acct.clone(), asset, 1i64..20_000_000_000, 40u64..80).prop_map(|(account, asset, amount, transfer_id)| Command::Withdraw { account, asset, amount, transfer_id }),
        8 => (acct.clone(), 0u64..60, side, kind, price, qty, stp).prop_map(|(account, client_id, side, kind, p, qty, stp)| Command::Place {
            account, client_id, side, kind, price: if kind == OrderType::Market { None } else { Some(p) }, qty, stp }),
        2 => (acct, 0u64..60).prop_map(|(account, client_id)| Command::Cancel { account, client_id }),
    ]
}

fn total(e: &Engine, asset: Asset) -> i128 {
    (1..=4).map(|a| { let b = e.balance(a, asset); b.available + b.locked }).sum()
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(300))]

    #[test]
    fn random_streams_keep_every_invariant(cmds in prop::collection::vec(command(), 1..250)) {
        let log: Vec<Sequenced> = cmds.into_iter().enumerate().map(|(i, cmd)| Sequenced { seq: i as u64 + 1, cmd }).collect();
        let mut e = Engine::new(spec()).unwrap().with_audit(true);
        let (mut dep, mut wd) = ([0i128; 2], [0i128; 2]);
        let mut l2 = L2Book::new(Sequencing::Strict);
        l2.snapshot(0, 0, &[], &[]);
        let mut outcomes = Vec::new();
        for s in &log {
            let before = e.state_hash();
            let o = e.apply(s.seq, &s.cmd).unwrap();
            if o.duplicate {
                prop_assert_eq!(e.state_hash(), before, "a duplicate changed the state");
            }
            for ev in &o.events {
                match ev {
                    Event::Deposited { asset, amount, .. } if !o.duplicate => dep[*asset as usize] += *amount as i128,
                    Event::Withdrawn { asset, amount, .. } if !o.duplicate => wd[*asset as usize] += *amount as i128,
                    Event::Level { md_seq, side, price, qty } if !o.duplicate => {
                        let bs = if *side == Side::Buy { BookSide::Bid } else { BookSide::Ask };
                        l2.delta(*md_seq as i64, 0, bs, Price(*price), Qty(*qty));
                    }
                    _ => {}
                }
            }
            for (i, asset) in [Asset::Base, Asset::Quote].into_iter().enumerate() {
                prop_assert_eq!(total(&e, asset) + e.fees_collected(asset), dep[i] - wd[i]);
            }
            if let (Some(b), Some(a)) = (e.best_bid(), e.best_ask()) {
                prop_assert!(b < a, "crossed book");
            }
            e.check_invariants().map_err(TestCaseError::fail)?;
            outcomes.push(o);
        }
        // the L2 book fed only the engine's level events matches the engine's own depth, with no gap
        prop_assert!(l2.is_valid() && l2.marks.is_empty(), "{:?}", l2.marks);
        let got: Vec<(i64, i64)> = l2.levels(BookSide::Bid).into_iter().map(|(p, q)| (p.0, q.0)).collect();
        prop_assert_eq!(got, e.depth(Side::Buy));
        let got: Vec<(i64, i64)> = l2.levels(BookSide::Ask).into_iter().map(|(p, q)| (p.0, q.0)).collect();
        prop_assert_eq!(got, e.depth(Side::Sell));
        // the same log gives the same state and the same results
        let (again, out2) = replay(spec(), &log, false).unwrap();
        prop_assert_eq!(again.state_hash(), e.state_hash());
        prop_assert_eq!(out2, outcomes);
    }
}

/// A long stream from a fixed seed, for a stable cross-machine hash and a busy book.
#[test]
fn long_stream_is_deterministic() {
    let mut x: u64 = 0x9E37_79B9_7F4A_7C15;
    let mut next = move |n: u64| {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        x % n
    };
    let mut log = Vec::new();
    for a in 1..=6u64 {
        for asset in [Asset::Base, Asset::Quote] {
            log.push(Command::Deposit { account: a, asset, amount: 10_000_000 * 100_000_000, transfer_id: asset as u64 });
        }
    }
    let kinds = [OrderType::Limit, OrderType::Limit, OrderType::Limit, OrderType::Market, OrderType::Ioc, OrderType::Fok, OrderType::PostOnly];
    for i in 0..20_000u64 {
        let account = 1 + next(6);
        if next(10) == 0 {
            log.push(Command::Cancel { account, client_id: next(i + 1) });
            continue;
        }
        let kind = kinds[next(kinds.len() as u64) as usize];
        log.push(Command::Place {
            account,
            client_id: i,
            side: if next(2) == 0 { Side::Buy } else { Side::Sell },
            kind,
            price: if kind == OrderType::Market { None } else { Some((9_980 + next(40) as i64) * TICK) },
            qty: (1 + next(300) as i64) * LOT,
            stp: if next(2) == 0 { Stp::CancelResting } else { Stp::CancelAggressing },
        });
    }
    let log: Vec<Sequenced> = log.into_iter().enumerate().map(|(i, cmd)| Sequenced { seq: i as u64 + 1, cmd }).collect();
    let (a, oa) = replay(spec(), &log, false).unwrap();
    let (b, ob) = replay(spec(), &log, false).unwrap();
    assert_eq!(a.state_hash(), b.state_hash());
    assert_eq!(oa, ob);
    a.check_invariants().unwrap();
    let trades = oa.iter().flat_map(|o| o.events.iter()).filter(|e| matches!(e, Event::Trade { .. })).count();
    assert!(trades > 1000, "the stream should trade a lot, got {trades}");
}

/// "No floats and no wall clock inside matching", checked on the source.
#[test]
fn engine_source_has_no_floats_or_clock() {
    let src = include_str!("../src/engine.rs");
    for bad in ["f64", "f32", "SystemTime", "Instant", "chrono", "thread_rng", "HashMap"] {
        assert!(!src.contains(bad), "engine.rs mentions {bad}");
    }
}
