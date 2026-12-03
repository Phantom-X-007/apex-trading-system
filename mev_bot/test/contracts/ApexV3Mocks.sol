// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

// Test-only mocks for ApexAtomicFlashExecutorV3. Never deployed to a live chain.

interface IERC20M {
    function balanceOf(address) external view returns (uint256);
    function transfer(address, uint256) external returns (bool);
    function transferFrom(address, address, uint256) external returns (bool);
}

library SafeM {
    function transfer(address t, address to, uint256 a) internal {
        (bool ok, bytes memory d) = t.call(abi.encodeWithSelector(IERC20M.transfer.selector, to, a));
        require(ok && (d.length == 0 || abi.decode(d, (bool))), "transfer");
    }

    function transferFrom(address t, address f, address to, uint256 a) internal {
        (bool ok, bytes memory d) = t.call(abi.encodeWithSelector(IERC20M.transferFrom.selector, f, to, a));
        require(ok && (d.length == 0 || abi.decode(d, (bool))), "transferFrom");
    }

    function bal(address t) internal view returns (uint256) {
        return IERC20M(t).balanceOf(address(this));
    }
}

contract V3Token {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    function mint(address to, uint256 a) external {
        balanceOf[to] += a;
    }

    function transfer(address to, uint256 a) external returns (bool) {
        _move(msg.sender, to, a);
        return true;
    }

    function approve(address s, uint256 a) external returns (bool) {
        allowance[msg.sender][s] = a;
        return true;
    }

    function transferFrom(address f, address t, uint256 a) external returns (bool) {
        require(allowance[f][msg.sender] >= a, "allowance");
        allowance[f][msg.sender] -= a;
        _move(f, t, a);
        return true;
    }

    function _move(address f, address t, uint256 a) internal {
        require(balanceOf[f] >= a, "balance");
        balanceOf[f] -= a;
        balanceOf[t] += a;
    }
}

/// USDT-style: no bool returns, and approve must go through zero first.
contract V3Usdt {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    uint256 public approveCalls;

    function mint(address to, uint256 a) external {
        balanceOf[to] += a;
    }

    function transfer(address to, uint256 a) external {
        require(balanceOf[msg.sender] >= a, "balance");
        balanceOf[msg.sender] -= a;
        balanceOf[to] += a;
    }

    function approve(address s, uint256 a) external {
        require(a == 0 || allowance[msg.sender][s] == 0, "approve from zero");
        allowance[msg.sender][s] = a;
        approveCalls++;
    }

    function transferFrom(address f, address t, uint256 a) external {
        require(allowance[f][msg.sender] >= a && balanceOf[f] >= a, "allowance");
        allowance[f][msg.sender] -= a;
        balanceOf[f] -= a;
        balanceOf[t] += a;
    }
}

/// WETH / WHYPE style wrapper.
contract V3Weth is V3Token {
    function deposit() external payable {
        balanceOf[msg.sender] += msg.value;
    }

    function withdraw(uint256 a) external {
        _move(msg.sender, address(this), a);
        balanceOf[address(this)] -= a;
        (bool ok, ) = msg.sender.call{value: a}("");
        require(ok, "native");
    }
}

/// Fixed-rate router: swap(tokenIn, tokenOut, amountIn, minOut); amountIn sits at calldata byte offset 68.
contract V3Router {
    mapping(address => mapping(address => uint256)) public rateX18;
    uint256 public lastAmountIn;

    function setRate(address tin, address tout, uint256 r) external {
        rateX18[tin][tout] = r;
    }

    function swap(address tin, address tout, uint256 amountIn, uint256 minOut) external returns (uint256 out) {
        SafeM.transferFrom(tin, msg.sender, address(this), amountIn);
        out = (amountIn * rateX18[tin][tout]) / 1e18;
        require(out >= minOut && out > 0, "slippage");
        lastAmountIn = amountIn;
        SafeM.transfer(tout, msg.sender, out);
    }
}

contract V3Forwarder {
    bytes public lastRevert;

    /// Records the revert data instead of bubbling it, so a test can read why a nested call was refused.
    function tryForward(address to, bytes calldata cd) external {
        (bool ok, bytes memory r) = to.call(cd);
        lastRevert = ok ? bytes("") : r;
    }

    function forward(address to, bytes calldata cd) external {
        (bool ok, bytes memory r) = to.call(cd);
        if (!ok) assembly { revert(add(r, 32), mload(r)) }
    }

    // Re-entrant treasury model: on receiving native coin, try a call (e.g. back into the executor) and record why
    // it was refused.
    address public reenterTarget;
    bytes public reenterData;

    function setReenter(address to, bytes calldata cd) external {
        (reenterTarget, reenterData) = (to, cd);
    }

    receive() external payable {
        if (reenterTarget == address(0)) return;
        (bool ok, bytes memory r) = reenterTarget.call(reenterData);
        lastRevert = ok ? bytes("") : r;
    }
}

/// Attack switches shared by every callback-issuing mock:
/// 1 double callback, 2 replace the callback data, 3 skip the callback, 4 relay it through a forwarder.
abstract contract V3Attackable {
    uint8 public attack;
    bytes public overrideData;
    address public forwarder;

    function setAttack(uint8 mode, bytes calldata d, address fwd) external {
        (attack, overrideData, forwarder) = (mode, d, fwd);
    }

    function _data(bytes memory d) internal view returns (bytes memory) {
        return attack == 2 ? overrideData : d;
    }

    function _cb(address to, bytes memory cd) internal {
        if (attack == 3) return;
        if (attack == 4) {
            V3Forwarder(payable(forwarder)).forward(to, cd);
            return;
        }
        _call(to, cd);
        if (attack == 1) _call(to, cd);
    }

    function _call(address to, bytes memory cd) private {
        (bool ok, bytes memory r) = to.call(cd);
        if (!ok) assembly { revert(add(r, 32), mload(r)) }
    }
}

contract V3Morpho is V3Attackable {
    function flashLoan(address token, uint256 assets, bytes calldata data) external {
        SafeM.transfer(token, msg.sender, assets);
        _cb(msg.sender, abi.encodeWithSignature("onMorphoFlashLoan(uint256,bytes)", assets, _data(data)));
        SafeM.transferFrom(token, msg.sender, address(this), assets);
    }
}

contract V3Balancer is V3Attackable {
    function flashLoan(address recipient, address[] memory tokens, uint256[] memory amounts, bytes memory data) external {
        uint256 before = SafeM.bal(tokens[0]);
        SafeM.transfer(tokens[0], recipient, amounts[0]);
        uint256[] memory fees = new uint256[](1);
        _cb(recipient, abi.encodeWithSignature(
            "receiveFlashLoan(address[],uint256[],uint256[],bytes)", tokens, amounts, fees, _data(data)));
        require(SafeM.bal(tokens[0]) >= before, "BAL#602");
    }
}

contract V3Aave is V3Attackable {
    uint256 public constant PREMIUM_BPS = 5;

    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16) external {
        uint256 premium = (amount * PREMIUM_BPS) / 10000;
        SafeM.transfer(asset, receiver, amount);
        _cb(receiver, abi.encodeWithSignature(
            "executeOperation(address,uint256,uint256,address,bytes)", asset, amount, premium, msg.sender, _data(params)));
        SafeM.transferFrom(asset, receiver, address(this), amount + premium);
    }
}

/// Uniswap V4 PoolManager model: unlock -> unlockCallback; take / sync / settle with per-currency deltas that must
/// net to zero before unlock returns.
contract V3PoolManager is V3Attackable {
    bool public unlocked;
    mapping(address => int256) public delta;
    address[] internal touched;
    address internal synced;
    uint256 internal reserves;

    function unlock(bytes calldata data) external returns (bytes memory) {
        require(!unlocked, "AlreadyUnlocked");
        unlocked = true;
        _cb(msg.sender, abi.encodeWithSignature("unlockCallback(bytes)", _data(data)));
        for (uint256 i = 0; i < touched.length; i++) require(delta[touched[i]] == 0, "CurrencyNotSettled");
        delete touched;
        unlocked = false;
        return "";
    }

    function take(address currency, address to, uint256 amount) external {
        require(unlocked, "ManagerLocked");
        _account(currency, -int256(amount));
        SafeM.transfer(currency, to, amount);
    }

    function sync(address currency) external {
        (synced, reserves) = (currency, SafeM.bal(currency));
    }

    function settle() external payable returns (uint256 paid) {
        require(unlocked, "ManagerLocked");
        paid = SafeM.bal(synced) - reserves;
        _account(synced, int256(paid));
        synced = address(0);
    }

    function _account(address c, int256 d) internal {
        if (delta[c] == 0) touched.push(c);
        delta[c] += d;
    }
}

/// Morpho PreLiquidation model: seize collateral, call onPreLiquidate, pull repaidAssets (= repaidShares here).
contract V3PreLiquidation is V3Attackable {
    address public collateral;
    address public loan;

    constructor(address c, address l) {
        (collateral, loan) = (c, l);
    }

    function preLiquidate(address, uint256 seized, uint256 repaidShares, bytes calldata data)
        external
        returns (uint256, uint256)
    {
        SafeM.transfer(collateral, msg.sender, seized);
        if (data.length > 0) {
            _cb(msg.sender, abi.encodeWithSignature("onPreLiquidate(uint256,bytes)", repaidShares, _data(data)));
        }
        SafeM.transferFrom(loan, msg.sender, address(this), repaidShares);
        return (seized, repaidShares);
    }
}

/// Euler V2 EVK vault flash loan model (EVault.flashLoan): lends its own asset, calls onFlashLoan(data) on the
/// caller, then requires its asset balance to be restored (push repayment, no approval).
contract V3EulerVault is V3Attackable {
    address public asset;

    constructor(address a) {
        asset = a;
    }

    function flashLoan(uint256 amount, bytes calldata data) external {
        uint256 orig = SafeM.bal(asset);
        SafeM.transfer(asset, msg.sender, amount);
        _cb(msg.sender, abi.encodeWithSignature("onFlashLoan(bytes)", _data(data)));
        require(SafeM.bal(asset) >= orig, "E_FlashLoanNotRepaid");
    }
}

/// Generic same-batch credit line (test model for a direct, callback-free chain): borrow now, repay in the same
/// batch, and the closing check fails on open debt. Not a model of Euler's EVC, which must never be allowlisted.
contract V3DeferredVault {
    address public asset;
    mapping(address => uint256) public debt;

    constructor(address a) {
        asset = a;
    }

    function borrow(uint256 amount) external {
        debt[msg.sender] += amount;
        SafeM.transfer(asset, msg.sender, amount);
    }

    function repay(uint256 amount) external {
        SafeM.transferFrom(asset, msg.sender, address(this), amount);
        debt[msg.sender] -= amount;
    }

    function checkAccountStatus() external view {
        require(debt[msg.sender] == 0, "E_AccountLiquidity");
    }
}
