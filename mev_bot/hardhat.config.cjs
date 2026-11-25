// Test-only EVM for the kit's node:test suites (hardhat is a devDependency; the VPS installs with --omit=dev).
// The executor and mocks are compiled by compile_contract.mjs with the pinned solc, not by hardhat, so the tests
// exercise the exact bytecode that the launch lock seals.
//
// Forking HyperEVM (chain 999, not in hardhat's built-in list) has one limitation on hardhat 2.28 / EDR:
//   - Cancun rules make EDR apply the EIP-4788 beacon-root storage override on a forked block, which it does not
//     support (EDR issue 911), so the fork runs SHANGHAI rules.
//   - Under Shanghai, MCOPY (EIP-5656) is an invalid opcode that burns all gas. HyperLend's pool implementation uses
//     MCOPY, so HyperLend paths cannot be tested on this fork (they look like out-of-gas). They are verified instead
//     against the real HyperEVM node with eth_call state overrides (test/live/, npm run test:live).
//   - The executor itself is compiled for paris, so its own behaviour is identical under either rule set.
module.exports = {
  networks: {
    hardhat: {
      hardfork: "shanghai",
      allowUnlimitedContractSize: false,        // keep EIP-170 enforced, as on HyperEVM
      blockGasLimit: 30_000_000,
      chains: { 999: { hardforkHistory: { shanghai: 0 } } },
    },
  },
};
