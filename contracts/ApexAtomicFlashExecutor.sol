// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/**
 * @title ApexAtomicFlashExecutor (v2)
 * @notice Zero-principal atomic flashloan / flash-swap arbitrage and liquidation executor for HyperEVM (chain 999).
 *
 * Roles
 *   owner     cold wallet. Whitelist, operator, treasury, unpause, rescue, two-step ownership transfer.
 *   operator  hot wallet on the bot host. May only call execute* and pause(). Can never move funds out.
 *   treasury  cold address that receives every captured profit at the end of the transaction that made it
 *             (and every rescue). With a treasury set the contract holds nothing between trades, so a stolen
 *             operator key can waste gas but cannot take money.
 *
 * Invariants (each execute* reverts as a whole unless all hold after the lender/pool is repaid)
 *   I1  profit token balance >= before + minProfit, with minProfit > 0
 *   I2  no other token the plan touches (step tokens, collateral) ends below its starting balance
 *   I3  callbacks are accepted only from the exact lender/pool this call invoked, only for the callback kind it
 *       expects, and only with byte-identical data (keccak256 match); a callback can run at most once; a
 *       lender callback must name exactly the asset and amount this call requested, and every approval granted to a
 *       lender is reset to zero before the transaction ends
 *   I4  a swap-step callback pays only the step's own input token and never more than the step's input amount
 *   I5  swap steps form a chain: first tokenIn = start asset, each tokenIn = previous tokenOut, last tokenOut = end asset
 *
 * Simulation: pass minProfit = type(uint256).max to any execute* through eth_call. It always reverts with
 *   InsufficientProfit(actualProfit, minProfit), which tells the bot the exact profit at that size for free.
 *
 * Paths
 *   A  executeMorphoFlashArb       Morpho Blue flashLoan (0 fee) -> swap steps -> repay
 *   B  executeAaveFlashArb         Aave V3 / HyperLend flashLoanSimple (premium) -> swap steps -> repay
 *   C  executeAaveLiquidation      flash (Morpho or Aave) debt -> liquidationCall -> swap seized collateral -> repay
 *   D  executeV3FlashArb           Uniswap V3 / Algebra exact-output flash swap -> swap steps -> pay the pool
 *   E  executeMorphoLiquidation    Morpho Blue liquidate with onMorphoLiquidate callback (no flash loan at all)
 */

interface IERC20Minimal {
    function balanceOf(address account) external view returns (uint256);
    function approve(address spender, uint256 value) external returns (bool);
    function transfer(address to, uint256 value) external returns (bool);
}

struct MorphoMarketParams {
    address loanToken;
    address collateralToken;
    address oracle;
    address irm;
    uint256 lltv;
}

interface IMorphoBlue {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;

    function liquidate(
        MorphoMarketParams memory marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        bytes memory data
    ) external returns (uint256, uint256);
}

interface IAaveV3Pool {
    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes calldata params,
        uint16 referralCode
    ) external;

    function liquidationCall(
        address collateralAsset,
        address debtAsset,
        address user,
        uint256 debtToCover,
        bool receiveAToken
    ) external;
}

/// Uniswap V3, Algebra (V1.9 / Integral) and PancakeSwap V3 pools share this swap selector (0x128acb08).
interface IConcentratedPool {
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

contract ApexAtomicFlashExecutor {
    // ---------------------------------------------------------------------------------------------------------
    // Constants
    // ---------------------------------------------------------------------------------------------------------
    uint160 internal constant MIN_SQRT_RATIO_PLUS_ONE = 4295128740;
    uint160 internal constant MAX_SQRT_RATIO_MINUS_ONE = 1461446703485210103287273052203988822378723970341;

    uint8 public constant STEP_V3_POOL = 1;       // Uniswap V3 / PancakeSwap V3 style pool
    uint8 public constant STEP_ALGEBRA_POOL = 2;  // Algebra pool (same swap selector; kept separate for telemetry)
    uint8 public constant STEP_ROUTER_CALL = 3;   // whitelisted router, exact approval, approval reset after

    uint8 public constant FLASH_MORPHO = 1;
    uint8 public constant FLASH_AAVE = 2;

    uint8 internal constant CTX_NONE = 0;
    uint8 internal constant CTX_MORPHO_FLASH = 1;
    uint8 internal constant CTX_AAVE_FLASH = 2;
    uint8 internal constant CTX_POOL_FLASH = 3;
    uint8 internal constant CTX_STEP_SWAP = 4;
    uint8 internal constant CTX_MORPHO_LIQ = 5;
    uint8 internal constant CTX_BUSY = 6;          // inside a callback: no second callback of any flash kind

    uint8 internal constant PURPOSE_ARB = 1;
    uint8 internal constant PURPOSE_AAVE_LIQ = 2;

    // ---------------------------------------------------------------------------------------------------------
    // Errors
    // ---------------------------------------------------------------------------------------------------------
    error Unauthorized();
    error IsPaused();
    error Reentrancy();
    error ZeroAddress();
    error NoTreasury();
    error ZeroMinProfit();
    error TargetNotWhitelisted(address target);
    error InvalidCallback(address caller);
    error OverPayRequested(uint256 requested, uint256 maxPay);
    error InsufficientProfit(uint256 actualProfit, uint256 minProfit);
    error BalanceDecreased(address token, uint256 beforeBal, uint256 afterBal);
    error BadStepChain(uint256 stepIndex);
    error SwapStepFailed(uint256 stepIndex);
    error NothingSeized();
    error UnknownFlashKind(uint8 kind);
    error SafeTransferFailed(address token);
    error NativeTransferFailed();
    error BadAmount();

    // ---------------------------------------------------------------------------------------------------------
    // Events
    // ---------------------------------------------------------------------------------------------------------
    event OwnershipTransferStarted(address indexed previousOwner, address indexed pendingOwner);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);
    event OperatorUpdated(address indexed previousOperator, address indexed newOperator);
    event TreasuryUpdated(address indexed previousTreasury, address indexed newTreasury);
    event Paused(address indexed by);
    event Unpaused(address indexed by);
    event WhitelistUpdated(address indexed target, bool allowed);
    event AtomicProfitCaptured(
        bytes32 indexed mode,
        address indexed asset,
        uint256 borrowed,
        uint256 netProfit,
        bool sweptToTreasury,
        uint256 blockNumber
    );
    event Rescued(address indexed token, address indexed to, uint256 amount);

    // ---------------------------------------------------------------------------------------------------------
    // Storage
    // ---------------------------------------------------------------------------------------------------------
    address public owner;
    address public pendingOwner;
    address public operator;
    address public treasury;
    bool public paused;
    uint256 private _lockStatus = 1;

    mapping(address => bool) public whitelistedTarget;

    // Callback context. Set right before the external call that triggers a callback, cleared right after.
    uint8 private _ctxKind;
    address private _ctxCaller;
    bytes32 private _ctxDataHash;
    address private _ctxPayToken;
    uint256 private _ctxMaxPay;

    struct SwapStep {
        uint8 kind;                 // STEP_V3_POOL, STEP_ALGEBRA_POOL or STEP_ROUTER_CALL
        address target;             // pool or router (must be whitelisted)
        address tokenIn;
        address tokenOut;
        bool zeroForOne;            // pool steps only
        uint160 sqrtPriceLimitX96;  // pool steps only; 0 = no per-step limit (the profit invariant still binds)
        bytes callData;             // router steps only
    }

    struct ArbPlan {
        uint256 minProfit;          // in units of the path's profit asset; type(uint256).max = simulate
        SwapStep[] steps;
    }

    struct AaveLiquidationPlan {
        uint8 flashKind;            // FLASH_MORPHO (0 fee) or FLASH_AAVE (premium)
        address flashLender;
        address aavePool;           // the Aave V3 / HyperLend pool holding the position
        address collateralAsset;
        address debtAsset;
        address borrower;
        uint256 debtToCover;
        uint256 minProfit;          // in debtAsset units
        SwapStep[] swapBackSteps;   // collateralAsset -> debtAsset (empty when they are the same asset)
    }

    struct Ctx {
        uint8 kind;
        address caller;
        bytes32 dataHash;
        address payToken;
        uint256 maxPay;
    }

    // ---------------------------------------------------------------------------------------------------------
    // Modifiers
    // ---------------------------------------------------------------------------------------------------------
    modifier onlyOwner() {
        if (msg.sender != owner) revert Unauthorized();
        _;
    }

    modifier onlyExecutor() {
        if (msg.sender != operator && msg.sender != owner) revert Unauthorized();
        _;
    }

    modifier whenNotPaused() {
        if (paused) revert IsPaused();
        _;
    }

    modifier nonReentrant() {
        if (_lockStatus == 2) revert Reentrancy();
        _lockStatus = 2;
        _;
        _lockStatus = 1;
    }

    constructor(address initialOwner, address initialOperator, address initialTreasury, address[] memory initialWhitelist) {
        if (initialOwner == address(0) || initialTreasury == address(0)) revert ZeroAddress();
        owner = initialOwner;
        operator = initialOperator;
        treasury = initialTreasury;
        emit OwnershipTransferred(address(0), initialOwner);
        emit OperatorUpdated(address(0), initialOperator);
        emit TreasuryUpdated(address(0), initialTreasury);
        for (uint256 i = 0; i < initialWhitelist.length; i++) {
            address t = initialWhitelist[i];
            if (t != address(0)) {
                whitelistedTarget[t] = true;
                emit WhitelistUpdated(t, true);
            }
        }
    }

    receive() external payable {}

    // ---------------------------------------------------------------------------------------------------------
    // Governance
    // ---------------------------------------------------------------------------------------------------------
    function pause() external onlyExecutor {
        paused = true;
        emit Paused(msg.sender);
    }

    function unpause() external onlyOwner {
        paused = false;
        emit Unpaused(msg.sender);
    }

    function setOperator(address newOperator) external onlyOwner {
        emit OperatorUpdated(operator, newOperator);
        operator = newOperator;                       // address(0) disables the hot key entirely
    }

    function setTreasury(address newTreasury) external onlyOwner {
        if (newTreasury == address(0)) revert ZeroAddress();
        emit TreasuryUpdated(treasury, newTreasury);
        treasury = newTreasury;
    }

    function setWhitelisted(address target, bool allowed) external onlyOwner {
        if (target == address(0)) revert ZeroAddress();
        whitelistedTarget[target] = allowed;
        emit WhitelistUpdated(target, allowed);
    }

    function setWhitelistedBatch(address[] calldata targets, bool allowed) external onlyOwner {
        for (uint256 i = 0; i < targets.length; i++) {
            if (targets[i] == address(0)) revert ZeroAddress();
            whitelistedTarget[targets[i]] = allowed;
            emit WhitelistUpdated(targets[i], allowed);
        }
    }

    /// address(0) cancels a pending transfer.
    function transferOwnership(address newOwner) external onlyOwner {
        pendingOwner = newOwner;
        emit OwnershipTransferStarted(owner, newOwner);
    }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner || msg.sender == address(0)) revert Unauthorized();
        address prev = owner;
        owner = msg.sender;
        pendingOwner = address(0);
        emit OwnershipTransferred(prev, msg.sender);
    }

    /// Rescues always go to the treasury: a compromised owner session cannot redirect them elsewhere in one call.
    function rescueToken(address token, uint256 amount) external onlyOwner nonReentrant {
        address to = treasury;
        if (to == address(0)) revert NoTreasury();
        uint256 sendAmt = amount == 0 ? IERC20Minimal(token).balanceOf(address(this)) : amount;
        _safeTransfer(token, to, sendAmt);
        emit Rescued(token, to, sendAmt);
    }

    function rescueNative(uint256 amount) external onlyOwner nonReentrant {
        address to = treasury;
        if (to == address(0)) revert NoTreasury();
        uint256 sendAmt = amount == 0 ? address(this).balance : amount;
        (bool ok, ) = payable(to).call{value: sendAmt}("");
        if (!ok) revert NativeTransferFailed();
        emit Rescued(address(0), to, sendAmt);
    }

    // ---------------------------------------------------------------------------------------------------------
    // PATH A: Morpho Blue flash loan (0 fee) arbitrage
    // ---------------------------------------------------------------------------------------------------------
    function executeMorphoFlashArb(address morpho, address asset, uint256 amount, ArbPlan calldata plan)
        external
        onlyExecutor
        whenNotPaused
        nonReentrant
    {
        _requireWhitelisted(morpho);
        _requireMinProfit(plan.minProfit);
        _requireChain(plan.steps, asset, asset);
        (address[] memory toks, uint256[] memory before) = _snapshot(plan.steps, asset, address(0));

        bytes memory data = abi.encode(PURPOSE_ARB, abi.encode(asset, plan));
        _setCtx(Ctx(CTX_MORPHO_FLASH, morpho, keccak256(data), asset, amount));
        IMorphoBlue(morpho).flashLoan(asset, amount, data);
        _clearCtx();
        _safeApprove(asset, morpho, 0);

        _settle("MORPHO_FLASH_ARB", asset, amount, plan.minProfit, toks, before);
    }

    // ---------------------------------------------------------------------------------------------------------
    // PATH B: Aave V3 / HyperLend flash loan arbitrage
    // ---------------------------------------------------------------------------------------------------------
    function executeAaveFlashArb(address aavePool, address asset, uint256 amount, ArbPlan calldata plan)
        external
        onlyExecutor
        whenNotPaused
        nonReentrant
    {
        _requireWhitelisted(aavePool);
        _requireMinProfit(plan.minProfit);
        _requireChain(plan.steps, asset, asset);
        (address[] memory toks, uint256[] memory before) = _snapshot(plan.steps, asset, address(0));

        bytes memory data = abi.encode(PURPOSE_ARB, abi.encode(asset, plan));
        _setCtx(Ctx(CTX_AAVE_FLASH, aavePool, keccak256(data), asset, amount));
        IAaveV3Pool(aavePool).flashLoanSimple(address(this), asset, amount, data, 0);
        _clearCtx();
        _safeApprove(asset, aavePool, 0);

        _settle("AAVE_FLASH_ARB", asset, amount, plan.minProfit, toks, before);
    }

    // ---------------------------------------------------------------------------------------------------------
    // PATH C: zero-capital Aave V3 / HyperLend liquidation, funded by a Morpho (0 fee) or Aave flash loan
    // ---------------------------------------------------------------------------------------------------------
    function executeAaveLiquidation(AaveLiquidationPlan calldata plan) external onlyExecutor whenNotPaused nonReentrant {
        _requireWhitelisted(plan.flashLender);
        _requireWhitelisted(plan.aavePool);
        _requireMinProfit(plan.minProfit);
        if (plan.collateralAsset == plan.debtAsset) {
            if (plan.swapBackSteps.length != 0) revert BadStepChain(0);
        } else {
            _requireChain(plan.swapBackSteps, plan.collateralAsset, plan.debtAsset);
        }
        (address[] memory toks, uint256[] memory before) = _snapshot(plan.swapBackSteps, plan.debtAsset, plan.collateralAsset);

        bytes memory data = abi.encode(PURPOSE_AAVE_LIQ, abi.encode(plan));
        if (plan.flashKind == FLASH_MORPHO) {
            _setCtx(Ctx(CTX_MORPHO_FLASH, plan.flashLender, keccak256(data), plan.debtAsset, plan.debtToCover));
            IMorphoBlue(plan.flashLender).flashLoan(plan.debtAsset, plan.debtToCover, data);
        } else if (plan.flashKind == FLASH_AAVE) {
            _setCtx(Ctx(CTX_AAVE_FLASH, plan.flashLender, keccak256(data), plan.debtAsset, plan.debtToCover));
            IAaveV3Pool(plan.flashLender).flashLoanSimple(address(this), plan.debtAsset, plan.debtToCover, data, 0);
        } else {
            revert UnknownFlashKind(plan.flashKind);
        }
        _clearCtx();
        _safeApprove(plan.debtAsset, plan.flashLender, 0);

        _settle("AAVE_LIQUIDATION", plan.debtAsset, plan.debtToCover, plan.minProfit, toks, before);
    }

    // ---------------------------------------------------------------------------------------------------------
    // PATH D: Uniswap V3 / Algebra exact-output flash swap (no external lender)
    //   Borrow `amountOut` of `borrowToken` from `pool`, run the steps (borrowToken -> ... -> repayToken), then pay
    //   the pool what it asks in repayToken. Profit is measured in repayToken.
    // ---------------------------------------------------------------------------------------------------------
    function executeV3FlashArb(
        address pool,
        bool zeroForOne,
        uint256 amountOut,
        address borrowToken,
        address repayToken,
        ArbPlan calldata plan
    ) external onlyExecutor whenNotPaused nonReentrant {
        _requireWhitelisted(pool);
        _requireMinProfit(plan.minProfit);
        if (amountOut == 0 || amountOut > uint256(type(int256).max)) revert BadAmount();
        _requireChain(plan.steps, borrowToken, repayToken);
        (address[] memory toks, uint256[] memory before) = _snapshot(plan.steps, repayToken, borrowToken);

        bytes memory data = abi.encode(borrowToken, repayToken, plan);
        _setCtx(Ctx(CTX_POOL_FLASH, pool, keccak256(data), repayToken, 0));
        IConcentratedPool(pool).swap(
            address(this),
            zeroForOne,
            -int256(amountOut),
            zeroForOne ? MIN_SQRT_RATIO_PLUS_ONE : MAX_SQRT_RATIO_MINUS_ONE,
            data
        );
        _clearCtx();

        _settle("V3_FLASH_ARB", repayToken, amountOut, plan.minProfit, toks, before);
    }

    // ---------------------------------------------------------------------------------------------------------
    // PATH E: Morpho Blue liquidation through onMorphoLiquidate (no flash loan, no fee)
    //   Morpho sends the seized collateral first, calls back, then pulls `repaidAssets` of the loan token.
    // ---------------------------------------------------------------------------------------------------------
    function executeMorphoLiquidation(
        address morpho,
        MorphoMarketParams calldata marketParams,
        address borrower,
        uint256 seizedAssets,
        uint256 repaidShares,
        ArbPlan calldata plan
    ) external onlyExecutor whenNotPaused nonReentrant {
        _requireWhitelisted(morpho);
        _requireMinProfit(plan.minProfit);
        _requireChain(plan.steps, marketParams.collateralToken, marketParams.loanToken);
        (address[] memory toks, uint256[] memory before) =
            _snapshot(plan.steps, marketParams.loanToken, marketParams.collateralToken);

        uint256 colBefore = IERC20Minimal(marketParams.collateralToken).balanceOf(address(this));
        bytes memory data = abi.encode(marketParams.collateralToken, marketParams.loanToken, colBefore, plan);
        _setCtx(Ctx(CTX_MORPHO_LIQ, morpho, keccak256(data), marketParams.loanToken, 0));
        (, uint256 repaidAssets) = IMorphoBlue(morpho).liquidate(marketParams, borrower, seizedAssets, repaidShares, data);
        _clearCtx();
        _safeApprove(marketParams.loanToken, morpho, 0);

        _settle("MORPHO_LIQUIDATION", marketParams.loanToken, repaidAssets, plan.minProfit, toks, before);
    }

    // ---------------------------------------------------------------------------------------------------------
    // Callbacks
    // ---------------------------------------------------------------------------------------------------------
    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        _enterCallback(CTX_MORPHO_FLASH, data);
        address expectAsset = _ctxPayToken;
        if (assets != _ctxMaxPay) revert InvalidCallback(msg.sender);
        (uint8 purpose, bytes memory inner) = abi.decode(data, (uint8, bytes));
        address repayAsset = _runFlashPurpose(purpose, inner, assets);
        if (repayAsset != expectAsset) revert InvalidCallback(msg.sender);
        _safeApprove(repayAsset, msg.sender, assets);  // Morpho pulls exactly `assets` after this returns
    }

    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes calldata params
    ) external returns (bool) {
        if (initiator != address(this)) revert InvalidCallback(msg.sender);
        _enterCallback(CTX_AAVE_FLASH, params);
        // A rogue or upgraded lender cannot obtain an approval on any other token, or for another amount.
        if (asset != _ctxPayToken || amount != _ctxMaxPay) revert InvalidCallback(msg.sender);
        (uint8 purpose, bytes memory inner) = abi.decode(params, (uint8, bytes));
        address repayAsset = _runFlashPurpose(purpose, inner, amount);
        if (repayAsset != asset) revert InvalidCallback(msg.sender);
        _safeApprove(asset, msg.sender, amount + premium);  // the pool pulls amount + premium after this returns
        return true;
    }

    function onMorphoLiquidate(uint256 repaidAssets, bytes calldata data) external {
        _enterCallback(CTX_MORPHO_LIQ, data);
        (address collateral, address loanToken, uint256 colBefore, ArbPlan memory plan) =
            abi.decode(data, (address, address, uint256, ArbPlan));
        if (loanToken != _ctxPayToken) revert InvalidCallback(msg.sender);
        uint256 colNow = IERC20Minimal(collateral).balanceOf(address(this));
        if (colNow <= colBefore) revert NothingSeized();
        _executeSteps(plan.steps, colNow - colBefore);
        _safeApprove(loanToken, msg.sender, repaidAssets);  // Morpho pulls repaidAssets after this returns
    }

    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _onPoolCallback(amount0Delta, amount1Delta, data);
    }

    function algebraSwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _onPoolCallback(amount0Delta, amount1Delta, data);
    }

    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _onPoolCallback(amount0Delta, amount1Delta, data);
    }

    /// HyperSwap V3 pools on HyperEVM call this name (selector 0xfa85398b, read from the pool bytecode 2026-11-25).
    function hyperswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _onPoolCallback(amount0Delta, amount1Delta, data);
    }

    // ---------------------------------------------------------------------------------------------------------
    // Internals
    // ---------------------------------------------------------------------------------------------------------
    function _runFlashPurpose(uint8 purpose, bytes memory inner, uint256 amount) internal returns (address repayAsset) {
        if (purpose == PURPOSE_ARB) {
            (address asset, ArbPlan memory plan) = abi.decode(inner, (address, ArbPlan));
            _executeSteps(plan.steps, amount);
            return asset;
        }
        if (purpose == PURPOSE_AAVE_LIQ) {
            AaveLiquidationPlan memory lp = abi.decode(inner, (AaveLiquidationPlan));
            _safeApprove(lp.debtAsset, lp.aavePool, lp.debtToCover);
            uint256 colBefore = IERC20Minimal(lp.collateralAsset).balanceOf(address(this));
            IAaveV3Pool(lp.aavePool).liquidationCall(lp.collateralAsset, lp.debtAsset, lp.borrower, lp.debtToCover, false);
            _safeApprove(lp.debtAsset, lp.aavePool, 0);  // the pool may cover less than asked (close factor)
            if (lp.collateralAsset != lp.debtAsset) {
                uint256 colNow = IERC20Minimal(lp.collateralAsset).balanceOf(address(this));
                if (colNow <= colBefore) revert NothingSeized();
                _executeSteps(lp.swapBackSteps, colNow - colBefore);
            }
            return lp.debtAsset;
        }
        revert InvalidCallback(msg.sender);
    }

    function _onPoolCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        if (amount0Delta <= 0 && amount1Delta <= 0) revert InvalidCallback(msg.sender);
        uint256 owed = amount0Delta > 0 ? uint256(amount0Delta) : uint256(amount1Delta);
        uint8 kind = _ctxKind;
        if (kind == CTX_STEP_SWAP) {
            if (msg.sender != _ctxCaller || data.length != 0) revert InvalidCallback(msg.sender);
            uint256 maxPay = _ctxMaxPay;
            if (owed > maxPay) revert OverPayRequested(owed, maxPay);
            _ctxKind = CTX_BUSY;                     // one callback per step swap
            _safeTransfer(_ctxPayToken, msg.sender, owed);
        } else if (kind == CTX_POOL_FLASH) {
            address repayToken = _ctxPayToken;
            _enterCallback(CTX_POOL_FLASH, data);
            int256 recv = amount0Delta > 0 ? amount1Delta : amount0Delta;
            if (recv >= 0) revert InvalidCallback(msg.sender);
            (, , ArbPlan memory plan) = abi.decode(data, (address, address, ArbPlan));
            _executeSteps(plan.steps, uint256(-recv));
            _safeTransfer(repayToken, msg.sender, owed);
        } else {
            revert InvalidCallback(msg.sender);
        }
    }

    function _executeSteps(SwapStep[] memory steps, uint256 amountIn) internal returns (uint256 amt) {
        amt = amountIn;
        for (uint256 i = 0; i < steps.length; i++) {
            SwapStep memory st = steps[i];
            _requireWhitelisted(st.target);
            uint256 outBefore = IERC20Minimal(st.tokenOut).balanceOf(address(this));

            if (st.kind == STEP_V3_POOL || st.kind == STEP_ALGEBRA_POOL) {
                if (amt > uint256(type(int256).max)) revert BadAmount();
                Ctx memory saved = _getCtx();
                _setCtx(Ctx(CTX_STEP_SWAP, st.target, bytes32(0), st.tokenIn, amt));
                uint160 lim = st.sqrtPriceLimitX96 != 0
                    ? st.sqrtPriceLimitX96
                    : (st.zeroForOne ? MIN_SQRT_RATIO_PLUS_ONE : MAX_SQRT_RATIO_MINUS_ONE);
                IConcentratedPool(st.target).swap(address(this), st.zeroForOne, int256(amt), lim, "");
                _setCtx(saved);
            } else if (st.kind == STEP_ROUTER_CALL) {
                _safeApprove(st.tokenIn, st.target, amt);
                (bool ok, ) = st.target.call(st.callData);
                if (!ok) revert SwapStepFailed(i);
                _safeApprove(st.tokenIn, st.target, 0);
            } else {
                revert SwapStepFailed(i);
            }

            uint256 outAfter = IERC20Minimal(st.tokenOut).balanceOf(address(this));
            amt = outAfter > outBefore ? outAfter - outBefore : 0;
            if (amt == 0) revert SwapStepFailed(i);
        }
    }

    function _settle(
        bytes32 mode,
        address profitToken,
        uint256 borrowed,
        uint256 minProfit,
        address[] memory toks,
        uint256[] memory before
    ) internal {
        uint256 profit;
        uint256 profitIdx = type(uint256).max;
        for (uint256 i = 0; i < toks.length; i++) {
            uint256 nowBal = IERC20Minimal(toks[i]).balanceOf(address(this));
            if (toks[i] == profitToken) {
                profitIdx = i;
                profit = nowBal > before[i] ? nowBal - before[i] : 0;
                if (nowBal < before[i]) {
                    // A net loss in the profit token: report zero profit (a simulation shows it as unprofitable).
                    revert InsufficientProfit(0, minProfit);
                }
            } else if (nowBal < before[i]) {
                revert BalanceDecreased(toks[i], before[i], nowBal);
            }
        }
        if (profitIdx == type(uint256).max) revert BadStepChain(type(uint256).max);
        if (profit < minProfit) revert InsufficientProfit(profit, minProfit);

        address to = treasury;
        bool swept = false;
        if (to != address(0) && profit > 0) {
            _safeTransfer(profitToken, to, profit);
            swept = true;
        }
        emit AtomicProfitCaptured(mode, profitToken, borrowed, profit, swept, block.number);
    }

    /// Token set touched by a plan (profit token first, then `extra`, then every step token), and their balances.
    function _snapshot(SwapStep[] calldata steps, address profitToken, address extra)
        internal
        view
        returns (address[] memory toks, uint256[] memory bals)
    {
        address[] memory tmp = new address[](2 + steps.length * 2);
        uint256 n = 0;
        n = _pushUnique(tmp, n, profitToken);
        if (extra != address(0)) n = _pushUnique(tmp, n, extra);
        for (uint256 i = 0; i < steps.length; i++) {
            n = _pushUnique(tmp, n, steps[i].tokenIn);
            n = _pushUnique(tmp, n, steps[i].tokenOut);
        }
        toks = new address[](n);
        bals = new uint256[](n);
        for (uint256 i = 0; i < n; i++) {
            toks[i] = tmp[i];
            bals[i] = IERC20Minimal(tmp[i]).balanceOf(address(this));
        }
    }

    function _pushUnique(address[] memory arr, uint256 n, address t) internal pure returns (uint256) {
        if (t == address(0)) revert ZeroAddress();
        for (uint256 i = 0; i < n; i++) {
            if (arr[i] == t) return n;
        }
        arr[n] = t;
        return n + 1;
    }

    function _requireChain(SwapStep[] calldata steps, address startToken, address endToken) internal pure {
        if (steps.length == 0) revert BadStepChain(0);
        if (steps[0].tokenIn != startToken) revert BadStepChain(0);
        for (uint256 i = 1; i < steps.length; i++) {
            if (steps[i].tokenIn != steps[i - 1].tokenOut) revert BadStepChain(i);
        }
        if (steps[steps.length - 1].tokenOut != endToken) revert BadStepChain(steps.length - 1);
    }

    function _requireWhitelisted(address target) internal view {
        if (!whitelistedTarget[target]) revert TargetNotWhitelisted(target);
    }

    function _requireMinProfit(uint256 minProfit) internal pure {
        if (minProfit == 0) revert ZeroMinProfit();
    }

    function _enterCallback(uint8 kind, bytes calldata data) internal {
        if (_ctxKind != kind || msg.sender != _ctxCaller || keccak256(data) != _ctxDataHash) {
            revert InvalidCallback(msg.sender);
        }
        _ctxKind = CTX_BUSY;
    }

    function _getCtx() internal view returns (Ctx memory c) {
        c = Ctx(_ctxKind, _ctxCaller, _ctxDataHash, _ctxPayToken, _ctxMaxPay);
    }

    function _setCtx(Ctx memory c) internal {
        _ctxKind = c.kind;
        _ctxCaller = c.caller;
        _ctxDataHash = c.dataHash;
        _ctxPayToken = c.payToken;
        _ctxMaxPay = c.maxPay;
    }

    function _clearCtx() internal {
        _ctxKind = CTX_NONE;
        _ctxCaller = address(0);
        _ctxDataHash = bytes32(0);
        _ctxPayToken = address(0);
        _ctxMaxPay = 0;
    }

    function _safeTransfer(address token, address to, uint256 value) internal {
        (bool ok, bytes memory data) = token.call(abi.encodeWithSelector(IERC20Minimal.transfer.selector, to, value));
        if (!ok || (data.length > 0 && !abi.decode(data, (bool))) || (data.length == 0 && token.code.length == 0)) {
            revert SafeTransferFailed(token);
        }
    }

    function _safeApprove(address token, address spender, uint256 value) internal {
        (bool ok, bytes memory data) = token.call(abi.encodeWithSelector(IERC20Minimal.approve.selector, spender, value));
        if (ok && (data.length == 0 || abi.decode(data, (bool))) && token.code.length > 0) return;
        // USDT-style tokens: approve to zero first, then to the value.
        (bool ok0, bytes memory data0) = token.call(abi.encodeWithSelector(IERC20Minimal.approve.selector, spender, 0));
        if (!ok0 || (data0.length > 0 && !abi.decode(data0, (bool))) || token.code.length == 0) revert SafeTransferFailed(token);
        if (value == 0) return;
        (bool ok1, bytes memory data1) = token.call(abi.encodeWithSelector(IERC20Minimal.approve.selector, spender, value));
        if (!ok1 || (data1.length > 0 && !abi.decode(data1, (bool)))) {
            revert SafeTransferFailed(token);
        }
    }
}
