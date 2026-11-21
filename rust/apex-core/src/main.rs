//! apex-core command line: deterministic replays, to compare hashes between machines.
//!
//!   apex-core book <hour.csv.gz>...          replay book tape hours in order; prints the JSON summary and tape hash
//!   apex-core engine <spec.json> <log.jsonl> replay a matching-engine command log; prints the state hash
use std::path::PathBuf;
use std::process::ExitCode;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.first().map(String::as_str) {
        Some("book") if args.len() > 1 => {
            let paths: Vec<PathBuf> = args[1..].iter().map(PathBuf::from).collect();
            match apex_core::tape::replay_files(&paths, apex_core::tape::DEFAULT_MAX_GAP_MS) {
                Ok(s) => {
                    println!("{}", serde_json::to_string_pretty(&s).expect("json"));
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("{e}");
                    ExitCode::FAILURE
                }
            }
        }
        Some("engine") if args.len() == 3 => {
            let run = || -> Result<String, String> {
                let spec = serde_json::from_str(&std::fs::read_to_string(&args[1]).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
                let text = std::fs::read_to_string(&args[2]).map_err(|e| e.to_string())?;
                let log: Vec<apex_core::engine::Sequenced> =
                    text.lines().filter(|l| !l.trim().is_empty()).map(serde_json::from_str).collect::<Result<_, _>>().map_err(|e| e.to_string())?;
                let (e, out) = apex_core::engine::replay(spec, &log, false)?;
                Ok(format!("{{\"commands\": {}, \"last_seq\": {}, \"state_hash\": \"{}\"}}", out.len(), e.last_seq(), apex_core::book::hex(&e.state_hash())))
            };
            match run() {
                Ok(s) => {
                    println!("{s}");
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("{e}");
                    ExitCode::FAILURE
                }
            }
        }
        _ => {
            eprintln!("usage: apex-core book <hour.csv.gz>... | apex-core engine <spec.json> <log.jsonl>   (version {})", apex_core::VERSION);
            ExitCode::from(2)
        }
    }
}
