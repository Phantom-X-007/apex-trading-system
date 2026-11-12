# APEX forward evidence

Data only: a daily copy of the trading checkout's git-ignored `state/` folder, made by
`scripts/evidence_backup.py`. No code, no testnet account files, no keys. Verify the ledger with
`python -m apex.fund.ledger_verify <this folder>/state/ledger --online` from the code branch.
