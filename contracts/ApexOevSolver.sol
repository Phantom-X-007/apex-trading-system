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
 * executeWithCoinbase and pause; an Atlas solverOp runs only for an owner-allowlisted hot EOA signer (never the owner).
 * Solver authorization (does NOT rely on Atlas alone). Atlas v1.6.4 (commit above) authenticates solverOp.from in
 * src/contracts/atlas/AtlasVerification.sol L237 `if (bundler == solverOp.from || _verifySolverSignature(solverOp))`,
 * with bundler = msg.sender of metacall (src/contracts/atlas/Atlas.sol L73) and the signature check an ECDSA tryRecover
 * (AtlasVerification.sol L378-381). A SELF-BUNDLED op therefore carries no solver signature at all: any address that
 * can make msg.sender == solverOp.from (a contract, a contract still in its constructor, an EIP-7702 delegate) passes.
 * So atlasSolverCall itself requires, for solverOpFrom:
 *   A1 allowlisted by the owner, and code-less both at registration and at call time (no contract, no CREATE2 code
 *      deployed later, no EIP-7702 delegation designator 0xef0100||addr: a delegated hot key is refused until the
 *      delegation is cleared, because its delegate code can make Atlas see msg.sender == solverOpFrom), and
 *   A2 an EIP-712 SolverAuth signature, ECDSA-recovered in this contract (65 bytes, low-s, v 27/28, no ERC-1271), by
 *      solverOpFrom over (executionEnvironment, bidToken, maxBid, execData, minNetProfit, validUntil); bidAmount <=
 *      maxBid, block.timestamp <= validUntil, and each authorization executes at most once. A2 alone proves a private
 *      key for solverOpFrom signed this exact plan, whoever bundled it; A1 is defence in depth (a constructor has no
 *      code yet, so A1 alone could not stop a counterfactual address the owner registered by mistake).
 * Invariants (any failure reverts the whole transaction):
 *   S1 the only external calls are: EXECUTOR with one of four V3 execute* selectors, WETH.withdraw, ATLAS
 *      shortfall/reconcile, the ecrecover precompile, and value / bid-token transfers to the execution environment,
 *      coinbase or treasury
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

    // EIP-712 solver authorization (A2); signed by solverOpFrom and carried inside solverOp.data
    bytes32 public constant SOLVER_AUTH_TYPEHASH = keccak256(
        "SolverAuth(address executionEnvironment,address bidToken,uint256 maxBid,bytes execData,uint256 minNetProfit,uint256 validUntil)");
    bytes32 private constant DOMAIN_TYPEHASH =
        keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)");
    // secp256k1 order / 2 (EIP-2 low-s bound), in decimal
    uint256 private constant HALF_N = 57896044618658097711785492504343953926418782139537452191302581570759080747168;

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
    mapping(bytes32 => bool) public usedAuth;           // EIP-712 SolverAuth digests already executed (one-shot)
    uint256 private _lock = 1;

    error Unauthorized(); error IsPaused(); error Reentrancy(); error ZeroAddress(); error NotContract(address account);
    error SelectorNotAllowed(bytes4 selector); error AssetNotAllowed(address asset); error BidOverCap(uint256 bid, uint256 cap);
    error MinNetBelowFloor(uint256 minNetProfit, uint256 floor); error InsufficientProfit(uint256 profit, uint256 required);
    error Expired(uint256 deadlineBlock); error TransferFailed(address token, address to);
    error NotEoa(address account); error BadSolverAuth(); error AuthUsed(bytes32 digest);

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

    /// The bonded Atlas signer EOA(s). Never the owner: a hot key must not be able to govern. Enabling refuses any
    /// address with code (contract or EIP-7702 delegation); removing is never blocked.
    function setSolverFrom(address solverFrom, bool allowed) external onlyOwner {
        if (solverFrom == address(0) || solverFrom == owner) revert Unauthorized();
        if (allowed && solverFrom.code.length != 0) revert NotEoa(solverFrom);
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
    /// solverOpData = abi.encode(bytes executorCalldata, uint256 minNetProfit, uint256 maxBid, uint256 validUntil,
    /// bytes solverAuthSignature) (A1, A2 in the header). Non-payable: this solver never borrows from Atlas
    /// (solverOp.value must be 0), so borrowLiability stays 0 and reconcile only approves bonded gas.
    function atlasSolverCall(
        address solverOpFrom, address executionEnvironment, address bidToken, uint256 bidAmount,
        bytes calldata solverOpData, bytes calldata
    ) external whenNotPaused nonReentrant {
        if (ATLAS == address(0) || msg.sender != ATLAS || !allowedSolverFrom[solverOpFrom]) revert Unauthorized();
        if (solverOpFrom.code.length != 0) revert NotEoa(solverOpFrom);
        (bytes memory execData, uint256 minNet) = _authorize(solverOpFrom, executionEnvironment, bidToken, bidAmount, solverOpData);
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
    /// A2: decodes solverOpData and requires solverOpFrom's one-shot EIP-712 SolverAuth signature over it.
    function _authorize(address from, address ee, address bidToken, uint256 bidAmount, bytes calldata solverOpData)
        internal returns (bytes memory execData, uint256 minNet)
    {
        uint256 maxBid; uint256 validUntil; bytes memory sig;
        (execData, minNet, maxBid, validUntil, sig) = abi.decode(solverOpData, (bytes, uint256, uint256, uint256, bytes));
        if (block.timestamp > validUntil) revert Expired(validUntil);
        if (bidAmount > maxBid) revert BidOverCap(bidAmount, maxBid);
        bytes32 digest = keccak256(abi.encodePacked("\x19\x01", domainSeparator(), keccak256(abi.encode(
            SOLVER_AUTH_TYPEHASH, ee, bidToken, maxBid, keccak256(execData), minNet, validUntil))));
        if (_recover(digest, sig) != from) revert BadSolverAuth();
        if (usedAuth[digest]) revert AuthUsed(digest);
        usedAuth[digest] = true;
    }

    function domainSeparator() public view returns (bytes32) {
        return keccak256(abi.encode(DOMAIN_TYPEHASH, keccak256("ApexOevSolver"), keccak256("1"), block.chainid, address(this)));
    }

    /// Plain ECDSA (no ERC-1271): 65-byte r||s||v, v in {27, 28}, s in the lower half order; 0 on any malformed input.
    function _recover(bytes32 digest, bytes memory sig) internal pure returns (address) {
        if (sig.length != 65) return address(0);
        bytes32 r; bytes32 s; uint8 v;
        assembly { r := mload(add(sig, 32)) s := mload(add(sig, 64)) v := byte(0, mload(add(sig, 96))) }
        if (uint256(s) > HALF_N || (v != 27 && v != 28)) return address(0);
        return ecrecover(digest, v, r, s);
    }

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
