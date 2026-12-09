// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/**
 * ApexOevSolver (OEV spec item C1 / PR P8): an OEV auction solver that fronts a DEDICATED deployment of the unchanged
 * ApexAtomicFlashExecutorV3 (V3 operator = V3 treasury = this contract), so V3 and its seal stay untouched.
 *   atlasSolverCall      Chainlink SVR via Atlas (Base / Arbitrum). Interface and settlement follow Atlas v1.6.4,
 *                        github.com/FastLane-Labs/atlas at commit 083dccd05a2c92e0e9cae90ac404504f741bc493,
 *                        src/contracts/solver/SolverBase.sol and src/contracts/interfaces/ISolverContract.sol:
 *                        msg.sender == ATLAS, run the V3 plan, pay bidAmount to the execution environment, then
 *                        IAtlas.shortfall() -> reconcile(gasLiability) (gas comes from the signer's bonded atlETH).
 *   executeWithCoinbase  Ethereum builder bid (SVR via MEV-Share backrun): run the V3 plan, pay block.coinbase.
 * Both entries pay the bid only out of the profit the V3 plan realised in this call and revert unless
 * profit >= bid + minNetProfit; the rest is swept to the cold treasury in the same transaction (nothing rests here).
 * Roles: owner (cold) sets operator, treasury, solver signers, bid caps, unpause; operator (hot EOA) may only call
 * executeWithCoinbase and pause; an Atlas solverOp is accepted only when its signer (solverOpFrom, verified by Atlas
 * against the EIP-712 solverOp signature) is an owner-allowlisted hot EOA, never the owner.
 * Invariants (any failure reverts the whole transaction):
 *   S1 the only external calls are: EXECUTOR with one of four V3 execute* selectors, WETH.withdraw, ATLAS
 *      shortfall/reconcile, and value / bid-token transfers to the execution environment, coinbase or treasury
 *   S2 bid <= perTx cap and spentToday + bid <= daily cap of that bid asset; caps default 0 (= no bids)
 *   S3 minNetProfit >= the owner's per-asset floor > 0; profit >= bid + minNetProfit
 *   S4 no approvals are ever granted; non-reentrant; ATLAS, WETH and EXECUTOR are immutable
 *   S5 pause blocks both entries and never blocks emergencyWithdraw (always to the treasury)
 * No front-running or sandwich surface: it cannot reorder or wrap anyone's transaction; it only executes the plan.
 */
interface IAtlasSettlement {
    function shortfall() external view returns (uint256 gasLiability, uint256 borrowLiability);
    function reconcile(uint256 maxApprovedGasSpend) external payable returns (uint256 owed);
}

interface IWethLike {
    function balanceOf(address account) external view returns (uint256);
    function withdraw(uint256 amount) external;
}

contract ApexOevSolver {
    struct BidCap {
        uint256 perTx;          // max bid per call, bid-asset units; 0 = asset not allowed
        uint256 daily;          // max bids per UTC day
        uint256 minNetFloor;    // minNetProfit must be >= this (> 0)
        uint256 day;            // UTC day index of `spent`
        uint256 spent;
    }

    // ApexAtomicFlashExecutorV3 entry points; Step = (address,address,address,uint8,uint256,uint256,bytes)
    bytes4 public constant SEL_FLASH = bytes4(keccak256(
        "executeFlashSteps(uint8,address,address,uint256,(address,address,address,uint8,uint256,uint256,bytes)[],address,uint256)"));
    bytes4 public constant SEL_PRELIQ = bytes4(keccak256(
        "executeMorphoPreLiq(address,bytes,(address,address,address,uint8,uint256,uint256,bytes)[],address,uint256)"));
    bytes4 public constant SEL_BATCH = bytes4(keccak256(
        "executeBatchSteps((address,address,address,uint8,uint256,uint256,bytes)[],address,uint256)"));
    bytes4 public constant SEL_V4 = bytes4(keccak256("executeUniV4Unlock(address,bytes,address,uint256)"));

    address public immutable ATLAS;     // 0 = no Atlas entry on this deployment (e.g. Ethereum coinbase-only)
    address public immutable WETH;      // a native-bid plan may end in WETH; its gain is unwrapped before settlement
    address public immutable EXECUTOR;  // dedicated ApexAtomicFlashExecutorV3 (operator = treasury = this)

    address public owner;
    address public pendingOwner;
    address public operator;
    address public treasury;
    bool public paused;
    mapping(address => bool) public allowedSolverFrom;
    mapping(address => BidCap) public bidCap;           // key = bid asset; address(0) = native (Atlas and coinbase)
    uint256 private _lock = 1;

    error Unauthorized(); error IsPaused(); error Reentrancy(); error ZeroAddress(); error NotContract(address account);
    error SelectorNotAllowed(bytes4 selector); error AssetNotAllowed(address asset); error BidOverCap(uint256 bid, uint256 cap);
    error MinNetBelowFloor(uint256 minNetProfit, uint256 floor); error InsufficientProfit(uint256 profit, uint256 required);
    error Expired(uint256 deadlineBlock); error TransferFailed(address token, address to);

    event Solved(address indexed bidAsset, address indexed bidRecipient, uint256 bid, uint256 profit, uint256 swept, bool atlas);
    event OperatorUpdated(address operator);
    event TreasuryUpdated(address treasury);
    event SolverFromUpdated(address indexed solverFrom, bool allowed);
    event BidCapUpdated(address indexed asset, uint256 perTx, uint256 daily, uint256 minNetFloor);
    event Paused(address indexed by, bool paused);
    event OwnershipTransferStarted(address indexed owner, address indexed pendingOwner);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);
    event EmergencyWithdraw(address indexed token, uint256 amount);

    modifier onlyOwner() { if (msg.sender != owner) revert Unauthorized(); _; }
    modifier whenNotPaused() { if (paused) revert IsPaused(); _; }
    modifier nonReentrant() { if (_lock != 1) revert Reentrancy(); _lock = 2; _; _lock = 1; }

    constructor(address atlas_, address weth_, address executor_, address owner_, address operator_, address treasury_) {
        if (owner_ == address(0) || treasury_ == address(0)) revert ZeroAddress();
        if (executor_.code.length == 0) revert NotContract(executor_);
        if (weth_.code.length == 0) revert NotContract(weth_);
        if (atlas_ != address(0) && atlas_.code.length == 0) revert NotContract(atlas_);
        (ATLAS, WETH, EXECUTOR) = (atlas_, weth_, executor_);
        (owner, operator, treasury) = (owner_, operator_, treasury_);
        emit OwnershipTransferred(address(0), owner_);
    }

    // ---------------------------------------------------------------- governance (owner = cold key)
    function setOperator(address operator_) external onlyOwner { operator = operator_; emit OperatorUpdated(operator_); }

    function setTreasury(address treasury_) external onlyOwner {
        if (treasury_ == address(0)) revert ZeroAddress();
        treasury = treasury_;
        emit TreasuryUpdated(treasury_);
    }

    /// The bonded Atlas signer EOA(s). Never the owner: a hot key must not be able to govern.
    function setSolverFrom(address solverFrom, bool allowed) external onlyOwner {
        if (solverFrom == address(0) || solverFrom == owner) revert Unauthorized();
        allowedSolverFrom[solverFrom] = allowed;
        emit SolverFromUpdated(solverFrom, allowed);
    }

    /// asset 0 = native. perTx 0 disables the asset; enabling it needs a positive net-profit floor.
    function setBidCap(address asset, uint256 perTx, uint256 daily, uint256 minNetFloor) external onlyOwner {
        if (perTx != 0 && minNetFloor == 0) revert MinNetBelowFloor(0, 1);
        if (perTx != 0 && asset != address(0) && asset.code.length == 0) revert NotContract(asset);
        BidCap storage c = bidCap[asset];
        (c.perTx, c.daily, c.minNetFloor) = (perTx, daily, minNetFloor);
        emit BidCapUpdated(asset, perTx, daily, minNetFloor);
    }

    /// The hot operator may pause (risk reduction); only the owner unpauses.
    function setPaused(bool p) external {
        if (msg.sender != owner && (msg.sender != operator || !p)) revert Unauthorized();
        paused = p;
        emit Paused(msg.sender, p);
    }

    function transferOwnership(address newOwner) external onlyOwner {
        pendingOwner = newOwner;
        emit OwnershipTransferStarted(owner, newOwner);
    }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner || msg.sender == address(0) || allowedSolverFrom[msg.sender]) revert Unauthorized();
        emit OwnershipTransferred(owner, msg.sender);
        (owner, pendingOwner) = (msg.sender, address(0));
    }

    /// Always to the treasury (token 0 = native); never blocked by pause.
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner nonReentrant {
        _send(token, treasury, amount);
        emit EmergencyWithdraw(token, amount);
    }

    /// Native arrives only as the V3 profit sweep or a WETH unwrap.
    receive() external payable {
        if (msg.sender != EXECUTOR && msg.sender != WETH) revert Unauthorized();
    }

    // ---------------------------------------------------------------- execution
    /// solverOpData = abi.encode(bytes executorCalldata, uint256 minNetProfit). Non-payable: this solver never borrows
    /// from Atlas (solverOp.value must be 0), so borrowLiability stays 0 and reconcile only approves bonded gas.
    function atlasSolverCall(
        address solverOpFrom, address executionEnvironment, address bidToken, uint256 bidAmount,
        bytes calldata solverOpData, bytes calldata
    ) external whenNotPaused nonReentrant {
        if (ATLAS == address(0) || msg.sender != ATLAS || !allowedSolverFrom[solverOpFrom]) revert Unauthorized();
        (bytes memory execData, uint256 minNet) = abi.decode(solverOpData, (bytes, uint256));
        uint256 profit = _execute(execData, bidToken, bidAmount, minNet);
        _send(bidToken, executionEnvironment, bidAmount);
        (uint256 gasLiability,) = IAtlasSettlement(ATLAS).shortfall();
        IAtlasSettlement(ATLAS).reconcile(gasLiability);
        _settle(bidToken, executionEnvironment, bidAmount, profit, true);
    }

    function executeWithCoinbase(bytes calldata executorCalldata, uint256 bidWei, uint256 minNetProfit, uint256 deadlineBlock)
        external whenNotPaused nonReentrant
    {
        if (msg.sender != operator) revert Unauthorized();
        if (block.number > deadlineBlock) revert Expired(deadlineBlock);
        uint256 profit = _execute(executorCalldata, address(0), bidWei, minNetProfit);
        _send(address(0), block.coinbase, bidWei);
        _settle(address(0), block.coinbase, bidWei, profit, false);
    }

    // ---------------------------------------------------------------- internals
    /// Checks caps, runs the V3 plan, returns the realised profit in the bid asset (>= bid + minNet or revert).
    function _execute(bytes memory execData, address asset, uint256 bid, uint256 minNet) internal returns (uint256 profit) {
        bytes4 sel = bytes4(execData);
        if (execData.length < 4 || (sel != SEL_FLASH && sel != SEL_PRELIQ && sel != SEL_BATCH && sel != SEL_V4)) revert SelectorNotAllowed(sel);
        BidCap storage c = bidCap[asset];
        if (c.perTx == 0) revert AssetNotAllowed(asset);
        if (minNet < c.minNetFloor) revert MinNetBelowFloor(minNet, c.minNetFloor);
        if (bid > c.perTx) revert BidOverCap(bid, c.perTx);
        uint256 day = block.timestamp / 1 days;
        if (day != c.day) (c.day, c.spent) = (day, 0);
        if (c.spent + bid > c.daily) revert BidOverCap(c.spent + bid, c.daily);
        c.spent += bid;

        uint256 before = _bal(asset);
        uint256 wethBefore = asset == address(0) ? IWethLike(WETH).balanceOf(address(this)) : 0;
        (bool ok, bytes memory ret) = EXECUTOR.call(execData);           // V3: minProfit > 0, sweeps its gain to us
        if (!ok) assembly { revert(add(ret, 32), mload(ret)) }
        if (asset == address(0)) {
            uint256 wethNow = IWethLike(WETH).balanceOf(address(this));
            if (wethNow > wethBefore) IWethLike(WETH).withdraw(wethNow - wethBefore);
        }
        uint256 afterBal = _bal(asset);
        profit = afterBal > before ? afterBal - before : 0;
        if (profit < bid + minNet) revert InsufficientProfit(profit, bid + minNet);
    }

    function _settle(address asset, address bidTo, uint256 bid, uint256 profit, bool atlas) internal {
        _send(asset, treasury, profit - bid);
        emit Solved(asset, bidTo, bid, profit, profit - bid, atlas);
    }

    function _bal(address token) internal view returns (uint256) {
        return token == address(0) ? address(this).balance : IWethLike(token).balanceOf(address(this));
    }

    /// token 0 = native; ERC-20 transfer tolerates tokens that return nothing, refuses addresses without code.
    function _send(address token, address to, uint256 amount) internal {
        if (amount == 0) return;
        (bool ok, bytes memory ret) = token == address(0)
            ? to.call{value: amount}("")
            : token.call(abi.encodeWithSelector(0xa9059cbb, to, amount));
        if (!ok || (token != address(0) && (token.code.length == 0 || (ret.length != 0 && (ret.length != 32 || abi.decode(ret, (uint256)) != 1))))) {
            revert TransferFailed(token, to);
        }
    }
}
