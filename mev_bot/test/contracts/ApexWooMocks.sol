// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

// Test-only WOOFi mocks for the kit's PR-M2 tests (the WooRouterV2 / WooPPV2 call shapes the keeper uses). Never
// deployed to a live chain. The executor under test is the sealed contracts/ApexAtomicFlashExecutor.sol, unchanged.

interface IERC20W {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
    function transferFrom(address, address, uint256) external returns (bool);
}

library SafeW {
    function transfer(address t, address to, uint256 a) internal {
        (bool ok, bytes memory d) = t.call(abi.encodeWithSelector(IERC20W.transfer.selector, to, a));
        require(ok && (d.length == 0 || abi.decode(d, (bool))), "transfer");
    }

    function transferFrom(address t, address f, address to, uint256 a) internal {
        (bool ok, bytes memory d) = t.call(abi.encodeWithSelector(IERC20W.transferFrom.selector, f, to, a));
        require(ok && (d.length == 0 || abi.decode(d, (bool))), "transferFrom");
    }
}

/// WooPPV2-shaped pool: a fixed quote per direction (raw out per raw in, 1e18-scaled) less a fee, booked reserves
/// (poolSize), and a pause switch. Like WooPPV2, swap() expects the input to have been sent in already and checks the
/// balance above the booked reserve.
contract MockWooPPV2 {
    bool public paused;
    uint256 public feePpm;
    mapping(address => mapping(address => uint256)) public rateX18;
    mapping(address => uint256) public reserve;

    function setPaused(bool p) external {
        paused = p;
    }

    function setFee(uint256 f) external {
        feePpm = f;
    }

    function setRate(address fromToken, address toToken, uint256 r) external {
        rateX18[fromToken][toToken] = r;
    }

    function sync(address token) external {
        reserve[token] = IERC20W(token).balanceOf(address(this));
    }

    function poolSize(address token) public view returns (uint256) {
        return reserve[token];
    }

    function query(address fromToken, address toToken, uint256 fromAmount) public view returns (uint256 toAmount) {
        uint256 r = rateX18[fromToken][toToken];
        require(r > 0, "WooPPV2: !pair");
        toAmount = fromAmount * r / 1e18 * (1e6 - feePpm) / 1e6;
        require(toAmount <= reserve[toToken], "WooPPV2: !QUOTE");
    }

    function swap(address fromToken, address toToken, uint256 fromAmount, uint256 minToAmount, address to, address)
        external
        returns (uint256 realToAmount)
    {
        require(!paused, "Pausable: paused");
        require(IERC20W(fromToken).balanceOf(address(this)) >= reserve[fromToken] + fromAmount, "WooPPV2: !BASE_BALANCE");
        realToAmount = query(fromToken, toToken, fromAmount);
        require(realToAmount >= minToAmount, "WooPPV2: slippage");
        reserve[fromToken] += fromAmount;
        reserve[toToken] -= realToAmount;
        SafeW.transfer(toToken, to, realToAmount);
    }
}

/// WooRouterV2-shaped router: swap() pulls fromAmount from the caller (by its approval) straight into the pool, then
/// has the pool pay `to`.
contract MockWooRouterV2 {
    address public wooPool;

    constructor(address pool) {
        wooPool = pool;
    }

    function querySwap(address fromToken, address toToken, uint256 fromAmount) external view returns (uint256) {
        return MockWooPPV2(wooPool).query(fromToken, toToken, fromAmount);
    }

    function swap(
        address fromToken,
        address toToken,
        uint256 fromAmount,
        uint256 minToAmount,
        address payable to,
        address rebateTo
    ) external payable returns (uint256 realToAmount) {
        SafeW.transferFrom(fromToken, msg.sender, wooPool, fromAmount);
        realToAmount = MockWooPPV2(wooPool).swap(fromToken, toToken, fromAmount, minToAmount, to, rebateTo);
    }
}
