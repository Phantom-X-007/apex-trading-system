// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/**
 * @title ApexAtomicFlashExecutor
 * @notice Institutional zero-principal-risk atomic flashloan & MEV arbitrage/liquidation receiver
 *         for HyperEVM (Chain ID 999), Base, Arbitrum, and Ethereum.
 *
 * Constitutional Safety Invariants
 * --------------------------------
 * 1. Atomic Profit Conservation (Zero Principal Loss Guarantee):
 *    Every execution path measures `balanceBefore` and enforces
 *    `balanceAfter >= balanceBefore + minProfit` AFTER full flashloan repayment.
 *    If front-run, sandwiched, or slipped by even 1 wei, the entire transaction
 *    atomically reverts (costing only chain gas: ~$0.002 on HyperEVM at 0.1 gwei).
 * 2. Strict Access Control:
 *    Only `owner` (two-step ownership transfer) can initiate flashloans, modify
 *    whitelists, pause/unpause, or sweep profits. Callbacks strictly authenticate
 *    both `msg.sender` (active lender/pool) and transient execution context.
 * 3. Supported Zero-Collateral / 0-bp Capital Sources:
 *    - Path A: Morpho Blue `flashLoan` (`0 bp` protocol fee; $139M+ TVL live on HyperEVM)
 *    - Path B: HyperLend / Aave V3 `flashLoanSimple` (`5 bp` fee; $351M+ TVL on HyperEVM)
 *    - Path C: HyperLend / Aave V3 Atomic Flash-Liquidation (`liquidationCall` + V3 swap)
 *    - Path D: Uniswap V3 / ProjectX / HyperSwap / Algebra Direct Flash-Swap (zero external lender)
 * 4. Zero Hardcoded Unverified Addresses:
 *    All lender pools, DEX pools, and routers are injected by owner after on-chain
 *    `eth_getCode` and fee-tier verification.
 */

interface IERC20Minimal {
    function balanceOf(address account) external view returns (uint256);
    function approve(address spender, uint256 value) external returns (bool);
    function transfer(address to, uint256 value) external returns (bool);
}

interface IMorpho {
    function flashLoan(address token, uint256 assets, bytes calldata data) external;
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

interface IUniswapV3PoolMinimal {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

interface IAlgebraPoolMinimal {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 limitSqrtPrice,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

contract ApexAtomicFlashExecutor {
    // ---------------------------------------------------------------------
    // Constants & Custom Errors
    // ---------------------------------------------------------------------
    uint160 internal constant MIN_SQRT_RATIO_PLUS_ONE = 4295128740;
    uint160 internal constant MAX_SQRT_RATIO_MINUS_ONE =
        1461446703485210103287273052203988822378723970341;

    uint8 public constant STEP_UNIV3_SWAP = 1;
    uint8 public constant STEP_ALGEBRA_SWAP = 2;
    uint8 public constant STEP_ROUTER_CALL = 3;

    error Unauthorized();
    error Paused();
    error Reentrancy();
    error ZeroAddress();
    error TargetNotWhitelisted(address target);
    error InvalidCallbackCaller(address caller);
    error InsufficientProfit(uint256 actualProfit, uint256 minProfit);
    error SwapStepFailed(uint256 stepIndex);
    error SafeTransferFailed(address token);

    // ---------------------------------------------------------------------
    // Events
    // ---------------------------------------------------------------------
    event OwnershipTransferStarted(address indexed previousOwner, address indexed pendingOwner);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);
    event PauseUpdated(bool paused);
    event WhitelistUpdated(address indexed target, bool allowed);
    event AtomicProfitCaptured(
        bytes32 indexed mode,
        address indexed asset,
        uint256 borrowed,
        uint256 netProfit,
        uint256 blockNumber
    );
    event ProfitRescued(address indexed token, address indexed to, uint256 amount);

    // ---------------------------------------------------------------------
    // Storage
    // ---------------------------------------------------------------------
    address public owner;
    address public pendingOwner;
    bool public paused;
    uint256 private _lockStatus = 1;

    // Transient callback authentication state (cleared before tx ends)
    address private _activeLender;
    uint8 private _activeCallbackKind; // 1=Morpho, 2=AaveArb, 3=AaveLiq, 4=V3FlashSwap, 5=V3DirectSwap

    mapping(address => bool) public whitelistedTarget;

    struct SwapStep {
        uint8 kind;          // 1=UniV3Pool, 2=AlgebraPool, 3=WhitelistedRouterCall
        address target;      // Pool or Router address (must be whitelisted)
        address tokenIn;     // ERC-20 input token
        address tokenOut;    // ERC-20 output token
        bool zeroForOne;     // Used for V3 / Algebra direct pool swaps
        uint160 sqrtPriceLimitX96; // 0 uses safe min/max bound
        bytes callData;      // Used only for STEP_ROUTER_CALL
    }

    struct ArbPlan {
        address profitAsset;
        uint256 minProfit;
        SwapStep[] steps;
    }

    struct LiquidationPlan {
        address aavePool;
        address collateralAsset;
        address debtAsset;
        address borrower;
        uint256 debtToCover;
        uint256 minProfit;
        SwapStep[] swapBackSteps;
    }

    struct V3FlashPlan {
        address poolA;
        address poolB;
        address repayToken;
        address intermediateToken;
        bool zeroForOneA;
        bool zeroForOneB;
        bool poolBIsAlgebra;
        uint256 minProfit;
    }

    // ---------------------------------------------------------------------
    // Modifiers
    // ---------------------------------------------------------------------
    modifier onlyOwner() {
        if (msg.sender != owner) revert Unauthorized();
        _;
    }

    modifier whenNotPaused() {
        if (paused) revert Paused();
        _;
    }

    modifier nonReentrant() {
        if (_lockStatus == 2) revert Reentrancy();
        _lockStatus = 2;
        _;
        _lockStatus = 1;
    }

    constructor(address initialOwner, address[] memory initialWhitelist) {
        if (initialOwner == address(0)) revert ZeroAddress();
        owner = initialOwner;
        emit OwnershipTransferred(address(0), initialOwner);
        for (uint256 i = 0; i < initialWhitelist.length; i++) {
            address t = initialWhitelist[i];
            if (t != address(0)) {
                whitelistedTarget[t] = true;
                emit WhitelistUpdated(t, true);
            }
        }
    }

    receive() external payable {}

    // ---------------------------------------------------------------------
    // Governance & Safety Controls
    // ---------------------------------------------------------------------
    function setPaused(bool isPaused) external onlyOwner {
        paused = isPaused;
        emit PauseUpdated(isPaused);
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

    function transferOwnership(address newOwner) external onlyOwner {
        if (newOwner == address(0)) revert ZeroAddress();
        pendingOwner = newOwner;
        emit OwnershipTransferStarted(owner, newOwner);
    }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner) revert Unauthorized();
        address prev = owner;
        owner = pendingOwner;
        pendingOwner = address(0);
        emit OwnershipTransferred(prev, owner);
    }

    function rescueToken(address token, address to, uint256 amount) external onlyOwner nonReentrant {
        if (to == address(0)) revert ZeroAddress();
        uint256 bal = IERC20Minimal(token).balanceOf(address(this));
        uint256 sendAmt = amount == 0 ? bal : amount;
        _safeTransfer(token, to, sendAmt);
        emit ProfitRescued(token, to, sendAmt);
    }

    function rescueNative(address payable to, uint256 amount) external onlyOwner nonReentrant {
        if (to == address(0)) revert ZeroAddress();
        uint256 sendAmt = amount == 0 ? address(this).balance : amount;
        (bool ok, ) = to.call{value: sendAmt}("");
        require(ok, "NATIVE_TRANSFER_FAILED");
        emit ProfitRescued(address(0), to, sendAmt);
    }

    // ---------------------------------------------------------------------
    // PATH A: 0-bp Morpho Blue Atomic Flashloan Arbitrage
    // ---------------------------------------------------------------------
    function executeMorphoArb(
        address morpho,
        address asset,
        uint256 borrowAmount,
        ArbPlan calldata plan
    ) external onlyOwner whenNotPaused nonReentrant {
        if (!whitelistedTarget[morpho]) revert TargetNotWhitelisted(morpho);
        uint256 balBefore = IERC20Minimal(asset).balanceOf(address(this));

        _activeLender = morpho;
        _activeCallbackKind = 1;
        IMorpho(morpho).flashLoan(asset, borrowAmount, abi.encode(asset, plan));
        _activeLender = address(0);
        _activeCallbackKind = 0;

        uint256 balAfter = IERC20Minimal(asset).balanceOf(address(this));
        if (balAfter < balBefore + plan.minProfit) {
            revert InsufficientProfit(balAfter > balBefore ? balAfter - balBefore : 0, plan.minProfit);
        }
        emit AtomicProfitCaptured("MORPHO_0BP_ARB", asset, borrowAmount, balAfter - balBefore, block.number);
    }

    function onMorphoFlashLoan(uint256 assets, bytes calldata data) external {
        if (_activeCallbackKind != 1 || msg.sender != _activeLender) {
            revert InvalidCallbackCaller(msg.sender);
        }
        (address asset, ArbPlan memory plan) = abi.decode(data, (address, ArbPlan));
        _executeSteps(plan.steps, assets);
        // Morpho pulls `assets` back via transferFrom after callback returns
        _safeApprove(asset, msg.sender, assets);
    }

    // ---------------------------------------------------------------------
    // PATH B: HyperLend / Aave V3 Atomic Flashloan Arbitrage
    // ---------------------------------------------------------------------
    function executeAaveArb(
        address aavePool,
        address asset,
        uint256 borrowAmount,
        ArbPlan calldata plan
    ) external onlyOwner whenNotPaused nonReentrant {
        if (!whitelistedTarget[aavePool]) revert TargetNotWhitelisted(aavePool);
        uint256 balBefore = IERC20Minimal(asset).balanceOf(address(this));

        _activeLender = aavePool;
        _activeCallbackKind = 2;
        IAaveV3Pool(aavePool).flashLoanSimple(address(this), asset, borrowAmount, abi.encode(plan), 0);
        _activeLender = address(0);
        _activeCallbackKind = 0;

        uint256 balAfter = IERC20Minimal(asset).balanceOf(address(this));
        if (balAfter < balBefore + plan.minProfit) {
            revert InsufficientProfit(balAfter > balBefore ? balAfter - balBefore : 0, plan.minProfit);
        }
        emit AtomicProfitCaptured("AAVE_HYPERLEND_ARB", asset, borrowAmount, balAfter - balBefore, block.number);
    }

    // ---------------------------------------------------------------------
    // PATH C: Zero-Capital HyperLend / Aave V3 Flash-Liquidation Keeper
    // ---------------------------------------------------------------------
    function executeAaveLiquidation(
        LiquidationPlan calldata plan
    ) external onlyOwner whenNotPaused nonReentrant {
        if (!whitelistedTarget[plan.aavePool]) revert TargetNotWhitelisted(plan.aavePool);
        uint256 balBefore = IERC20Minimal(plan.debtAsset).balanceOf(address(this));

        _activeLender = plan.aavePool;
        _activeCallbackKind = 3;
        IAaveV3Pool(plan.aavePool).flashLoanSimple(
            address(this),
            plan.debtAsset,
            plan.debtToCover,
            abi.encode(plan),
            0
        );
        _activeLender = address(0);
        _activeCallbackKind = 0;

        uint256 balAfter = IERC20Minimal(plan.debtAsset).balanceOf(address(this));
        if (balAfter < balBefore + plan.minProfit) {
            revert InsufficientProfit(balAfter > balBefore ? balAfter - balBefore : 0, plan.minProfit);
        }
        emit AtomicProfitCaptured(
            "AAVE_HYPERLEND_LIQ",
            plan.debtAsset,
            plan.debtToCover,
            balAfter - balBefore,
            block.number
        );
    }

    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes calldata params
    ) external returns (bool) {
        if (initiator != address(this) || msg.sender != _activeLender) {
            revert InvalidCallbackCaller(msg.sender);
        }
        if (_activeCallbackKind == 2) {
            ArbPlan memory plan = abi.decode(params, (ArbPlan));
            _executeSteps(plan.steps, amount);
        } else if (_activeCallbackKind == 3) {
            LiquidationPlan memory lp = abi.decode(params, (LiquidationPlan));
            _safeApprove(lp.debtAsset, lp.aavePool, lp.debtToCover);
            uint256 colBefore = IERC20Minimal(lp.collateralAsset).balanceOf(address(this));
            IAaveV3Pool(lp.aavePool).liquidationCall(
                lp.collateralAsset,
                lp.debtAsset,
                lp.borrower,
                lp.debtToCover,
                false
            );
            uint256 seized = IERC20Minimal(lp.collateralAsset).balanceOf(address(this)) - colBefore;
            if (seized > 0) {
                _executeSteps(lp.swapBackSteps, seized);
            }
        } else {
            revert InvalidCallbackCaller(msg.sender);
        }
        uint256 totalOwed = amount + premium;
        _safeApprove(asset, msg.sender, totalOwed);
        return true;
    }

    // ---------------------------------------------------------------------
    // PATH D: Zero-External-Lender Direct V3 / ProjectX / HyperSwap Flash-Swap
    // ---------------------------------------------------------------------
    function executeV3FlashSwap(
        V3FlashPlan calldata plan,
        uint256 borrowIntermediateOut
    ) external onlyOwner whenNotPaused nonReentrant {
        if (!whitelistedTarget[plan.poolA]) revert TargetNotWhitelisted(plan.poolA);
        if (!whitelistedTarget[plan.poolB]) revert TargetNotWhitelisted(plan.poolB);
        uint256 balBefore = IERC20Minimal(plan.repayToken).balanceOf(address(this));

        _activeLender = plan.poolA;
        _activeCallbackKind = 4;
        uint160 limitA = plan.zeroForOneA ? MIN_SQRT_RATIO_PLUS_ONE : MAX_SQRT_RATIO_MINUS_ONE;
        // Negative amountSpecified = exactOutput of `intermediateToken` borrowed optimistically from Pool A
        IUniswapV3PoolMinimal(plan.poolA).swap(
            address(this),
            plan.zeroForOneA,
            -int256(borrowIntermediateOut),
            limitA,
            abi.encode(plan)
        );
        _activeLender = address(0);
        _activeCallbackKind = 0;

        uint256 balAfter = IERC20Minimal(plan.repayToken).balanceOf(address(this));
        if (balAfter < balBefore + plan.minProfit) {
            revert InsufficientProfit(balAfter > balBefore ? balAfter - balBefore : 0, plan.minProfit);
        }
        emit AtomicProfitCaptured(
            "V3_DIRECT_FLASHSWAP",
            plan.repayToken,
            borrowIntermediateOut,
            balAfter - balBefore,
            block.number
        );
    }

    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _handlePoolSwapCallback(amount0Delta, amount1Delta, data);
    }

    function algebraSwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _handlePoolSwapCallback(amount0Delta, amount1Delta, data);
    }

    function _handlePoolSwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        uint256 amtToPay = amount0Delta > 0 ? uint256(amount0Delta) : uint256(amount1Delta);
        if (_activeCallbackKind == 4 && msg.sender == _activeLender) {
            V3FlashPlan memory plan = abi.decode(data, (V3FlashPlan));
            uint256 receivedIntermediate = IERC20Minimal(plan.intermediateToken).balanceOf(address(this));
            // Swap borrowed intermediate token on Pool B back into `repayToken`
            address prevLender = _activeLender;
            _activeLender = plan.poolB;
            _activeCallbackKind = 5;
            uint160 limitB = plan.zeroForOneB ? MIN_SQRT_RATIO_PLUS_ONE : MAX_SQRT_RATIO_MINUS_ONE;
            bytes memory stepPayData = abi.encode(plan.intermediateToken);
            if (plan.poolBIsAlgebra) {
                IAlgebraPoolMinimal(plan.poolB).swap(
                    address(this),
                    plan.zeroForOneB,
                    int256(receivedIntermediate),
                    limitB,
                    stepPayData
                );
            } else {
                IUniswapV3PoolMinimal(plan.poolB).swap(
                    address(this),
                    plan.zeroForOneB,
                    int256(receivedIntermediate),
                    limitB,
                    stepPayData
                );
            }
            _activeLender = prevLender;
            _activeCallbackKind = 4;
            // Repay Pool A directly (surplus stays in this contract and is verified by minProfit check)
            _safeTransfer(plan.repayToken, msg.sender, amtToPay);
        } else if (_activeCallbackKind == 5 && msg.sender == _activeLender) {
            address payToken = abi.decode(data, (address));
            _safeTransfer(payToken, msg.sender, amtToPay);
        } else {
            revert InvalidCallbackCaller(msg.sender);
        }
    }

    // ---------------------------------------------------------------------
    // Internal Multi-Hop Swap Engine
    // ---------------------------------------------------------------------
    function _executeSteps(SwapStep[] memory steps, uint256 initialAmountIn) internal {
        uint256 amtIn = initialAmountIn;
        for (uint256 i = 0; i < steps.length; i++) {
            SwapStep memory st = steps[i];
            if (!whitelistedTarget[st.target]) revert TargetNotWhitelisted(st.target);
            uint256 outBefore = IERC20Minimal(st.tokenOut).balanceOf(address(this));

            if (st.kind == STEP_UNIV3_SWAP || st.kind == STEP_ALGEBRA_SWAP) {
                address prevLender = _activeLender;
                uint8 prevKind = _activeCallbackKind;
                _activeLender = st.target;
                _activeCallbackKind = 5;
                uint160 lim = st.sqrtPriceLimitX96 != 0
                    ? st.sqrtPriceLimitX96
                    : (st.zeroForOne ? MIN_SQRT_RATIO_PLUS_ONE : MAX_SQRT_RATIO_MINUS_ONE);
                if (st.kind == STEP_UNIV3_SWAP) {
                    IUniswapV3PoolMinimal(st.target).swap(
                        address(this),
                        st.zeroForOne,
                        int256(amtIn),
                        lim,
                        abi.encode(st.tokenIn)
                    );
                } else {
                    IAlgebraPoolMinimal(st.target).swap(
                        address(this),
                        st.zeroForOne,
                        int256(amtIn),
                        lim,
                        abi.encode(st.tokenIn)
                    );
                }
                _activeLender = prevLender;
                _activeCallbackKind = prevKind;
            } else if (st.kind == STEP_ROUTER_CALL) {
                _safeApprove(st.tokenIn, st.target, amtIn);
                (bool ok, ) = st.target.call(st.callData);
                if (!ok) revert SwapStepFailed(i);
                _safeApprove(st.tokenIn, st.target, 0);
            } else {
                revert SwapStepFailed(i);
            }

            uint256 outAfter = IERC20Minimal(st.tokenOut).balanceOf(address(this));
            amtIn = outAfter > outBefore ? outAfter - outBefore : 0;
            if (amtIn == 0) revert SwapStepFailed(i);
        }
    }

    // ---------------------------------------------------------------------
    // Low-Level Safe ERC-20 Wrappers
    // ---------------------------------------------------------------------
    function _safeTransfer(address token, address to, uint256 value) internal {
        (bool ok, bytes memory data) = token.call(abi.encodeWithSelector(IERC20Minimal.transfer.selector, to, value));
        if (!ok || (data.length > 0 && !abi.decode(data, (bool)))) {
            revert SafeTransferFailed(token);
        }
    }

    function _safeApprove(address token, address spender, uint256 value) internal {
        (bool ok, bytes memory data) = token.call(abi.encodeWithSelector(IERC20Minimal.approve.selector, spender, value));
        if (!ok || (data.length > 0 && !abi.decode(data, (bool)))) {
            // Handle USDT-style approve-from-zero requirement
            (bool ok0, ) = token.call(abi.encodeWithSelector(IERC20Minimal.approve.selector, spender, 0));
            (bool ok1, bytes memory data1) = token.call(abi.encodeWithSelector(IERC20Minimal.approve.selector, spender, value));
            if (!ok0 || !ok1 || (data1.length > 0 && !abi.decode(data1, (bool)))) {
                revert SafeTransferFailed(token);
            }
        }
    }
}
