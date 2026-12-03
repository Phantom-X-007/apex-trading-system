// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/**
 * @title ApexAtomicFlashExecutorV3
 * @notice Additive zero-principal atomic executor. It does not replace or modify the sealed v2 ApexAtomicFlashExecutor.
 *   Path 1 executeUniV4Unlock   Uniswap V4 PoolManager.unlock -> unlockCallback -> steps (take / swap / sync / settle)
 *   Path 2 executeFlashSteps    Morpho (0 bp) / Balancer vault (0 bp) / Aave V3 / Euler V2 EVK vault (0 bp) flash loan
 *   Path 3 executeMorphoPreLiq  Morpho PreLiquidation.preLiquidate -> onPreLiquidate -> unwind steps -> repay
 *   Path 4 executeBatchSteps    plain atomic batch of direct, callback-free calls (Sky PSM / Curve / Fluid direct)
 * NEVER allowlist an arbitrary-call forwarder (Euler EVC, Multicall, a generic router "execute"): it would let a step
 *   reach any contract with any selector and bypass allowedTargets and the forbidden-selector list.
 * Roles: owner (cold) governs allowlists, operator, treasury, unpause, emergencyWithdraw; operator (hot) may only
 *   execute and pause; treasury (cold) receives every profit in the transaction that made it (nothing rests here).
 * Invariants (any failure reverts the whole transaction, so no principal can be lost):
 *   I1 profitToken balance after >= before + minProfit, minProfit > 0; the whole gain is swept to treasury
 *   I2 NATIVE and every other token the plan names (loan token, step tokenIn / tokenOut) ends >= its start balance
 *   I3 step targets and callback providers are owner-allowlisted contracts with code; no delegatecall
 *   I4 a callback is accepted only from the provider this call invoked, in the phase it expects, with byte-identical
 *      data (keccak256), at most once; every entry point refuses while a phase is active
 *   I5 every ERC-20 approval granted is reset to zero before the transaction ends (USDT-safe 0 -> amount -> 0);
 *      approval-granting calldata (ERC-20 / ERC-721 / ERC-6909 / Permit2 / permit / EVC operator) is refused
 * Live amounts: a step's output (tokenOut balance delta) is the next step's amount; patchOffset != 0 writes it into
 *   callData at that byte offset so routers consume the exact live output of the previous hop. tokenIn NATIVE sends
 *   it as msg.value (WETH / WHYPE deposit); tokenOut NATIVE measures the native balance (withdraw).
 * Simulation: eth_call with minProfit = type(uint256).max reverts InsufficientProfit(actualProfit, minProfit).
 */
interface IERC20V3 {
    function balanceOf(address account) external view returns (uint256);
    function approve(address spender, uint256 value) external returns (bool);
    function transfer(address to, uint256 value) external returns (bool);
}
interface IMorphoFlashV3 {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
}
interface IBalancerVaultV3 {
    function flashLoan(address recipient, address[] memory tokens, uint256[] memory amounts, bytes memory data) external;
}
interface IAaveFlashV3 {
    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16 ref) external;
}
interface IEulerVaultV3 {
    function flashLoan(uint256 amount, bytes calldata data) external;
}
interface IPoolManagerV4 {
    function unlock(bytes calldata data) external returns (bytes memory);
}
interface IMorphoPreLiquidation {
    function preLiquidate(address borrower, uint256 seized, uint256 repaidShares, bytes calldata data) external returns (uint256, uint256);
}

contract ApexAtomicFlashExecutorV3 {
    address public constant NATIVE = 0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE;
    uint8 public constant FLASH_MORPHO = 0;
    uint8 public constant FLASH_BALANCER = 1;
    uint8 public constant FLASH_AAVE = 2;
    uint8 public constant FLASH_EULER = 3; // Euler V2 EVK vault: flashLoan(amount, data) -> onFlashLoan(data), push repay
    uint8 public constant MODE_CALL = 0; // approve the step amount of tokenIn to target, call, reset approval to 0
    uint8 public constant MODE_PAY = 1; // transfer the step amount of tokenIn to target, then call (V4 settle)
    // callback phase: NONE idle; MORPHO..PRELIQ armed for one callback; BATCH accepts none; BUSY inside it; DONE ran
    enum Phase { NONE, MORPHO, BALANCER, AAVE, EULER, V4, PRELIQ, BATCH, BUSY, DONE }

    struct Step {
        address target; // owner-allowlisted contract
        address tokenIn; // token this step spends; address(0) = none; NATIVE = sent as msg.value
        address tokenOut; // its balance delta becomes the next live amount; address(0) = keep the amount
        uint8 mode; // MODE_CALL or MODE_PAY
        uint256 amountIn; // 0 = live amount; otherwise this fixed amount (e.g. a known V4 debt)
        uint256 patchOffset; // 0 = static callData; otherwise byte offset (>= 4) overwritten with the step amount
        bytes callData;
    }

    error Unauthorized();
    error IsPaused();
    error Reentrancy();
    error ZeroAddress();
    error ZeroMinProfit();
    error ProviderNotAllowed(address provider);
    error TargetNotAllowed(address target);
    error NoCode(address account);
    error InvalidCallback(address caller);
    error CallbackMissing();
    error UnknownFlashKind(uint8 kind);
    error ForbiddenSelector(uint256 stepIndex);
    error BadPatch(uint256 stepIndex);
    error StepFailed(uint256 stepIndex);
    error NothingSeized();
    error BadAmount();
    error BalanceDecreased(address token, uint256 beforeBal, uint256 afterBal);
    error InsufficientProfit(uint256 actualProfit, uint256 minProfit);
    error TokenCallFailed(address token);

    event OwnershipTransferStarted(address indexed previousOwner, address indexed pendingOwner);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);
    event OperatorUpdated(address indexed previousOperator, address indexed newOperator);
    event TreasuryUpdated(address indexed previousTreasury, address indexed newTreasury);
    event PausedSet(bool paused, address indexed by);
    event AllowlistUpdated(address indexed account, bool indexed provider, bool allowed);
    event ProfitSwept(bytes32 indexed path, address indexed token, uint256 profit, address indexed treasury);
    event EmergencyWithdrawn(address indexed token, uint256 amount, address indexed treasury);

    address public owner;
    address public pendingOwner;
    address public operator;
    address public treasury;
    bool public paused;
    mapping(address => bool) public allowedFlashProviders;
    mapping(address => bool) public allowedTargets;
    address private _activeCallbackTarget;
    Phase private _activePhase;
    bytes32 private _activeCallbackHash;

    modifier onlyOwner() {
        if (msg.sender != owner) revert Unauthorized();
        _;
    }

    modifier onlyExecutor() {
        if (msg.sender != operator && msg.sender != owner) revert Unauthorized();
        _;
    }

    constructor(address owner_, address operator_, address treasury_) {
        if (owner_ == address(0) || treasury_ == address(0)) revert ZeroAddress();
        (owner, operator, treasury) = (owner_, operator_, treasury_);
        emit OwnershipTransferred(address(0), owner_);
        emit OperatorUpdated(address(0), operator_);
        emit TreasuryUpdated(address(0), treasury_);
    }

    receive() external payable {}

    // ----- governance -------------------------------------------------------------------------------------------------
    function pause() external onlyExecutor {
        paused = true;
        emit PausedSet(true, msg.sender);
    }

    function unpause() external onlyOwner {
        paused = false;
        emit PausedSet(false, msg.sender);
    }

    function setOperator(address newOperator) external onlyOwner {
        emit OperatorUpdated(operator, newOperator);
        operator = newOperator; // address(0) disables the hot key
    }

    function setTreasury(address newTreasury) external onlyOwner {
        if (newTreasury == address(0)) revert ZeroAddress();
        emit TreasuryUpdated(treasury, newTreasury);
        treasury = newTreasury;
    }

    /// provider = true edits allowedFlashProviders (callback sources), false edits allowedTargets (step targets).
    function setAllowlist(address[] calldata accounts, bool provider, bool allowed) external onlyOwner {
        for (uint256 i = 0; i < accounts.length; i++) {
            address a = accounts[i];
            if (a == address(0) || a == address(this)) revert ZeroAddress();
            if (allowed && a.code.length == 0) revert NoCode(a); // an EOA / undeployed target would "succeed" silently
            if (provider) allowedFlashProviders[a] = allowed;
            else allowedTargets[a] = allowed;
            emit AllowlistUpdated(a, provider, allowed);
        }
    }

    function transferOwnership(address newOwner) external onlyOwner {
        pendingOwner = newOwner; // address(0) cancels
        emit OwnershipTransferStarted(owner, newOwner);
    }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner || msg.sender == address(0)) revert Unauthorized();
        emit OwnershipTransferred(owner, msg.sender);
        (owner, pendingOwner) = (msg.sender, address(0));
    }

    /// Always to the treasury; amount 0 = the whole balance; token NATIVE = native coin.
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (_activePhase != Phase.NONE) revert Reentrancy();
        uint256 amt = amount == 0 ? _bal(token) : amount;
        _activePhase = Phase.BUSY; // a re-entrant treasury / token cannot start a trade or a callback meanwhile
        _send(token, treasury, amt);
        _activePhase = Phase.NONE;
        emit EmergencyWithdrawn(token, amt, treasury);
    }

    // ----- Path 1: Uniswap V4 PoolManager.unlock; unlockData = abi.encode(Step[]) -----------------------------------------
    function executeUniV4Unlock(address poolManager, bytes calldata unlockData, address profitToken, uint256 minProfit) external onlyExecutor {
        _beginProvider(minProfit, poolManager);
        (address[] memory toks, uint256[] memory bals) = _snapshot(abi.decode(unlockData, (Step[])), address(0));
        uint256 before = _bal(profitToken);
        _arm(Phase.V4, poolManager, keccak256(unlockData));
        IPoolManagerV4(poolManager).unlock(unlockData);
        _checkNoLoss(toks, bals, profitToken);
        _settle("UNIV4_UNLOCK", profitToken, before, minProfit);
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        _enter(Phase.V4, data);
        _runSteps(abi.decode(data, (Step[])), 0);
        _activePhase = Phase.DONE;
        return "";
    }

    // ----- Path 2: Morpho / Balancer / Aave V3 / Euler V2 EVK flash loan -------------------------------------------------
    function executeFlashSteps(
        uint8 flashKind, address provider, address loanToken, uint256 amount, Step[] calldata steps, address profitToken, uint256 minProfit
    ) external onlyExecutor {
        _beginProvider(minProfit, provider);
        if (amount == 0 || loanToken == address(0) || loanToken == NATIVE) revert BadAmount();
        (address[] memory toks, uint256[] memory bals) = _snapshot(steps, loanToken);
        uint256 before = _bal(profitToken);
        bytes memory data = abi.encode(loanToken, amount, steps);
        if (flashKind == FLASH_MORPHO) {
            _arm(Phase.MORPHO, provider, keccak256(data));
            IMorphoFlashV3(provider).flashLoan(loanToken, amount, data);
        } else if (flashKind == FLASH_BALANCER) {
            _arm(Phase.BALANCER, provider, keccak256(data));
            (address[] memory t, uint256[] memory a) = (new address[](1), new uint256[](1));
            (t[0], a[0]) = (loanToken, amount);
            IBalancerVaultV3(provider).flashLoan(address(this), t, a, data);
        } else if (flashKind == FLASH_AAVE) {
            _arm(Phase.AAVE, provider, keccak256(data));
            IAaveFlashV3(provider).flashLoanSimple(address(this), loanToken, amount, data, 0);
        } else if (flashKind == FLASH_EULER) {
            _arm(Phase.EULER, provider, keccak256(data));
            IEulerVaultV3(provider).flashLoan(amount, data);
        } else {
            revert UnknownFlashKind(flashKind);
        }
        if (flashKind == FLASH_MORPHO || flashKind == FLASH_AAVE) _approve(loanToken, provider, 0); // pull-repaid kinds
        _checkNoLoss(toks, bals, profitToken);
        _settle("FLASH_STEPS", profitToken, before, minProfit);
    }

    /// Euler V2 EVK: the vault lends its own asset; the loan token and amount are bound by the data hash, and the
    /// vault itself refuses to return unless its balance is restored, so it is repaid by transfer.
    function onFlashLoan(bytes calldata data) external {
        (address token, uint256 amount, Step[] memory steps) = _enterFlash(Phase.EULER, data);
        _runSteps(steps, amount);
        _send(token, msg.sender, amount);
        _activePhase = Phase.DONE;
    }

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        (address token, uint256 amount, Step[] memory steps) = _enterFlash(Phase.MORPHO, data);
        if (assets != amount) revert InvalidCallback(msg.sender);
        _runSteps(steps, amount);
        _forceApprove(token, msg.sender, amount); // Morpho pulls exactly `amount` after this returns
        _activePhase = Phase.DONE;
    }

    function receiveFlashLoan(address[] calldata tokens, uint256[] calldata amounts, uint256[] calldata fees, bytes calldata data) external {
        (address token, uint256 amount, Step[] memory steps) = _enterFlash(Phase.BALANCER, data);
        if (tokens.length != 1 || amounts.length != 1 || fees.length != 1 || tokens[0] != token || amounts[0] != amount) {
            revert InvalidCallback(msg.sender);
        }
        _runSteps(steps, amount);
        _send(token, msg.sender, amount + fees[0]); // the vault is repaid by transfer
        _activePhase = Phase.DONE;
    }

    function executeOperation(address asset, uint256 amount, uint256 premium, address initiator, bytes calldata params) external returns (bool) {
        (address token, uint256 expect, Step[] memory steps) = _enterFlash(Phase.AAVE, params);
        if (initiator != address(this) || asset != token || amount != expect) revert InvalidCallback(msg.sender);
        _runSteps(steps, amount);
        _forceApprove(token, msg.sender, amount + premium); // the pool pulls amount + premium after this returns
        _activePhase = Phase.DONE;
        return true;
    }

    // ----- Path 3: Morpho PreLiquidation; preLiqCalldata = abi.encode(borrower, seizedAssets, repaidShares) ---------------
    function executeMorphoPreLiq(
        address preLiqContract, bytes calldata preLiqCalldata, Step[] calldata unwindSteps, address loanToken, uint256 minProfit
    ) external onlyExecutor {
        _beginProvider(minProfit, preLiqContract);
        if (unwindSteps.length == 0) revert BadAmount();
        (address borrower, uint256 seized, uint256 shares) = abi.decode(preLiqCalldata, (address, uint256, uint256));
        (address[] memory toks, uint256[] memory bals) = _snapshot(unwindSteps, loanToken); // collateral = steps[0].tokenIn
        uint256 before = _bal(loanToken);
        bytes memory data = abi.encode(loanToken, _bal(unwindSteps[0].tokenIn), unwindSteps);
        _arm(Phase.PRELIQ, preLiqContract, keccak256(data));
        IMorphoPreLiquidation(preLiqContract).preLiquidate(borrower, seized, shares, data);
        _approve(loanToken, preLiqContract, 0);
        _checkNoLoss(toks, bals, loanToken);
        _settle("MORPHO_PRELIQ", loanToken, before, minProfit);
    }

    function onPreLiquidate(uint256 repaidAssets, bytes calldata data) external {
        _enter(Phase.PRELIQ, data);
        (address loanToken, uint256 colBefore, Step[] memory steps) = abi.decode(data, (address, uint256, Step[]));
        uint256 colNow = _bal(steps[0].tokenIn);
        if (colNow <= colBefore) revert NothingSeized();
        _runSteps(steps, colNow - colBefore);
        _forceApprove(loanToken, msg.sender, repaidAssets); // PreLiquidation pulls repaidAssets after this returns
        _activePhase = Phase.DONE;
    }

    // ----- Path 4: plain atomic batch of direct calls (no callbacks accepted; never via an arbitrary forwarder) ---------
    function executeBatchSteps(Step[] calldata steps, address profitToken, uint256 minProfit) external onlyExecutor {
        _begin(minProfit);
        _activePhase = Phase.BATCH;
        (address[] memory toks, uint256[] memory bals) = _snapshot(steps, address(0));
        uint256 before = _bal(profitToken);
        _runSteps(steps, 0);
        _checkNoLoss(toks, bals, profitToken);
        _settle("BATCH_STEPS", profitToken, before, minProfit);
    }

    // ----- internals ---------------------------------------------------------------------------------------------------
    function _runSteps(Step[] memory steps, uint256 amt) internal {
        for (uint256 i = 0; i < steps.length; i++) {
            Step memory s = steps[i];
            if (!allowedTargets[s.target] || s.target.code.length == 0) revert TargetNotAllowed(s.target);
            if (s.mode > MODE_PAY) revert StepFailed(i);
            bytes memory cd = s.callData;
            if (cd.length >= 4 && _isForbiddenSelector(bytes4(cd))) revert ForbiddenSelector(i);
            uint256 use = s.amountIn != 0 ? s.amountIn : amt;
            uint256 off = s.patchOffset;
            if (off != 0) {
                if (off < 4 || cd.length < 36 || off > cd.length - 32 || use == 0) revert BadPatch(i);
                assembly ("memory-safe") {
                    mstore(add(add(cd, 32), off), use)
                }
            }
            uint256 outBefore = _bal(s.tokenOut);
            bool erc20In = s.tokenIn != address(0) && s.tokenIn != NATIVE;
            if (erc20In && s.mode == MODE_PAY) _send(s.tokenIn, s.target, use);
            else if (erc20In) _forceApprove(s.tokenIn, s.target, use);
            uint256 value = s.tokenIn == NATIVE ? use : 0;
            if (cd.length != 0 || value != 0) {
                (bool ok, ) = s.target.call{value: value}(cd);
                if (!ok) revert StepFailed(i);
            }
            if (erc20In && s.mode == MODE_CALL) _approve(s.tokenIn, s.target, 0);
            if (s.tokenOut != address(0)) {
                uint256 outAfter = _bal(s.tokenOut);
                if (outAfter <= outBefore) revert StepFailed(i);
                amt = outAfter - outBefore;
            }
        }
    }

    /// Exact-profit settlement: balAfter >= balBefore + minProfit, sweep balAfter - balBefore to treasury, clear phase.
    function _settle(bytes32 path, address token, uint256 balBefore, uint256 minProfit) internal {
        if (_activePhase != Phase.DONE && _activePhase != Phase.BATCH) revert CallbackMissing();
        uint256 balAfter = _bal(token);
        uint256 profit = balAfter > balBefore ? balAfter - balBefore : 0;
        if (profit < minProfit) revert InsufficientProfit(profit, minProfit);
        address to = treasury;
        _send(token, to, profit);
        (_activeCallbackTarget, _activePhase, _activeCallbackHash) = (address(0), Phase.NONE, bytes32(0));
        emit ProfitSwept(path, token, profit, to);
    }

    /// Calldata that would leave a standing approval / operator grant behind the trade.
    function _isForbiddenSelector(bytes4 sel) internal pure returns (bool) {
        return sel == 0x095ea7b3 // approve(address,uint256)
            || sel == 0x39509351 // increaseAllowance(address,uint256)
            || sel == 0xd73dd623 // increaseApproval(address,uint256)
            || sel == 0xa22cb465 // setApprovalForAll(address,bool)
            || sel == 0x426a8493 // ERC-6909 approve(address,uint256,uint256) (Uniswap V4 PoolManager)
            || sel == 0x558a7297 // ERC-6909 setOperator(address,bool) (Uniswap V4 PoolManager)
            || sel == 0x87517c45 // Permit2 approve(address,address,uint160,uint48)
            || sel == 0x9f5c462a // EVC setAccountOperator(address,address,bool)
            || sel == 0xd505accf // EIP-2612 permit(address,address,uint256,uint256,uint8,bytes32,bytes32)
            || sel == 0x8fcbaf0c; // DAI permit(address,address,uint256,uint256,bool,uint8,bytes32,bytes32)
    }

    /// NATIVE plus every distinct non-zero `extra`, tokenIn and tokenOut, with their balances before execution.
    function _snapshot(Step[] memory steps, address extra) internal view returns (address[] memory toks, uint256[] memory bals) {
        toks = new address[](2 + 2 * steps.length);
        uint256 n = _push(toks, _push(toks, 0, NATIVE), extra);
        for (uint256 i = 0; i < steps.length; i++) n = _push(toks, _push(toks, n, steps[i].tokenIn), steps[i].tokenOut);
        bals = new uint256[](toks.length);
        for (uint256 i = 0; i < n; i++) bals[i] = _bal(toks[i]);
    }

    function _push(address[] memory toks, uint256 n, address t) internal pure returns (uint256) {
        if (t == address(0)) return n;
        for (uint256 i = 0; i < n; i++) if (toks[i] == t) return n;
        toks[n] = t;
        return n + 1;
    }

    /// Every snapshotted token except the profit token (checked by _settle) must end >= its start balance.
    function _checkNoLoss(address[] memory toks, uint256[] memory bals, address profitToken) internal view {
        for (uint256 i = 0; i < toks.length; i++) {
            if (toks[i] == address(0) || toks[i] == profitToken) continue;
            uint256 balAfter = _bal(toks[i]);
            if (balAfter < bals[i]) revert BalanceDecreased(toks[i], bals[i], balAfter);
        }
    }

    function _begin(uint256 minProfit) internal view {
        if (paused) revert IsPaused();
        if (_activePhase != Phase.NONE) revert Reentrancy();
        if (minProfit == 0) revert ZeroMinProfit();
    }

    function _beginProvider(uint256 minProfit, address provider) internal view {
        _begin(minProfit);
        if (!allowedFlashProviders[provider]) revert ProviderNotAllowed(provider);
    }

    function _arm(Phase phase, address target, bytes32 dataHash) internal {
        (_activeCallbackTarget, _activePhase, _activeCallbackHash) = (target, phase, dataHash);
    }

    function _enter(Phase phase, bytes calldata data) internal {
        if (_activePhase != phase || msg.sender != _activeCallbackTarget || keccak256(data) != _activeCallbackHash) {
            revert InvalidCallback(msg.sender);
        }
        _activePhase = Phase.BUSY; // a second callback of any kind now fails the phase check
    }

    function _enterFlash(Phase phase, bytes calldata data) internal returns (address, uint256, Step[] memory) {
        _enter(phase, data);
        return abi.decode(data, (address, uint256, Step[]));
    }

    function _bal(address token) internal view returns (uint256) {
        if (token == address(0)) return 0;
        return token == NATIVE ? address(this).balance : IERC20V3(token).balanceOf(address(this));
    }

    function _send(address token, address to, uint256 amount) internal {
        if (token != NATIVE) return _tokenCall(token, abi.encodeWithSelector(IERC20V3.transfer.selector, to, amount));
        (bool sent, ) = payable(to).call{value: amount}("");
        if (!sent) revert TokenCallFailed(token);
    }

    /// USDT-safe: approve(0) then approve(amount); every caller resets the approval to 0 once the spender has pulled.
    function _forceApprove(address token, address spender, uint256 amount) internal {
        _approve(token, spender, 0);
        _approve(token, spender, amount);
    }

    function _approve(address token, address spender, uint256 amount) internal {
        _tokenCall(token, abi.encodeWithSelector(IERC20V3.approve.selector, spender, amount));
    }

    /// Accepts tokens that return nothing (USDT) or exactly `true`; refuses calls to addresses without code.
    function _tokenCall(address token, bytes memory cd) internal {
        (bool ok, bytes memory ret) = token.call(cd);
        if (!ok || token.code.length == 0 || (ret.length != 0 && (ret.length != 32 || abi.decode(ret, (uint256)) != 1))) {
            revert TokenCallFailed(token);
        }
    }
}
