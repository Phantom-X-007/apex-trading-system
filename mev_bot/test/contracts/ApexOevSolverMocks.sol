// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

// Test-only mocks for contracts/ApexOevSolver.sol. Never deployed to a live chain. They are used together with the
// unchanged ApexAtomicFlashExecutorV3 and the mocks in ApexV3Mocks.sol (token, WETH, router, Morpho flash, forwarder).

interface IERC20O {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
    function transferFrom(address, address, uint256) external returns (bool);
}

/// Aave-style liquidation: pulls debtToCover of the debt token, pays collateral at colPerDebtX18 (price x bonus).
contract OevLendingPool {
    uint256 public colPerDebtX18;
    uint256 public liquidations;

    function setColPerDebt(uint256 r) external {
        colPerDebtX18 = r;
    }

    function liquidationCall(address collateral, address debt, address, uint256 debtToCover, bool) external {
        require(IERC20O(debt).transferFrom(msg.sender, address(this), debtToCover), "debt");
        require(IERC20O(collateral).transfer(msg.sender, (debtToCover * colPerDebtX18) / 1e18), "collateral");
        liquidations += 1;
    }
}

/// Models the solver phase of Atlas v1.6.4 (FastLane-Labs/atlas at commit 083dccd05a2c92e0e9cae90ac404504f741bc493,
/// Escrow.solverCall + GasAccounting.reconcile/shortfall): Atlas itself calls atlasSolverCall, the solver must call
/// reconcile() during the call, and the execution environment must end up holding the bid.
contract OevAtlasModel {
    address public currentSolver;
    bool public inSolverPhase;
    bool public calledBack;
    uint256 public gasLiability;
    uint256 public lastApprovedGasSpend;
    uint256 public lastBidReceived;

    function shortfall() external view returns (uint256, uint256) {
        return (gasLiability, 0);
    }

    function reconcile(uint256 maxApprovedGasSpend) external payable returns (uint256 owed) {
        require(inSolverPhase, "WrongPhase");
        require(msg.sender == currentSolver, "InvalidAccess");
        require(msg.value == 0, "no borrow to repay");
        lastApprovedGasSpend = maxApprovedGasSpend;
        calledBack = true;
        return maxApprovedGasSpend >= gasLiability ? 0 : gasLiability - maxApprovedGasSpend;
    }

    function solve(
        address solver, address from, address ee, address bidToken, uint256 bid, bytes calldata data, uint256 gasLiab
    ) external payable {
        (currentSolver, inSolverPhase, calledBack, gasLiability) = (solver, true, false, gasLiab);
        uint256 before = _bal(bidToken, ee);
        (bool ok, bytes memory r) = solver.call{value: msg.value}(abi.encodeWithSignature(
            "atlasSolverCall(address,address,address,uint256,bytes,bytes)", from, ee, bidToken, bid, data, bytes("")));
        if (!ok) assembly { revert(add(r, 32), mload(r)) }
        require(calledBack, "CallbackNotCalled");
        require(lastApprovedGasSpend >= gasLiab, "BalanceNotReconciled");
        lastBidReceived = _bal(bidToken, ee) - before;
        require(lastBidReceived >= bid, "BidNotPaid");
        (currentSolver, inSolverPhase) = (address(0), false);
    }

    function _bal(address t, address who) internal view returns (uint256) {
        return t == address(0) ? who.balance : IERC20O(t).balanceOf(who);
    }
}

/// Codex round-2 reproduction: a contract that self-bundles from its own (counterfactual, code-less) address while its
/// constructor runs, so solverOpFrom == the bundler and Atlas v1.6.4 would skip the solverOp signature
/// (AtlasVerification.sol L237). Here the Atlas model is called from the constructor with solverOpFrom = address(this).
contract OevCtorSelfBundler {
    constructor(OevAtlasModel atlas, address solver, address ee, uint256 bid, bytes memory data) {
        atlas.solve(solver, address(this), ee, address(0), bid, data, 0);
    }
}
